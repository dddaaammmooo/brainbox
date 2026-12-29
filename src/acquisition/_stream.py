"""Sample-stream helpers shared by drivers: timing, loss detection, trigger edges, and decimation."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Collection, Mapping
from typing import Any

import numpy as np
from numpy.typing import NDArray

logger = logging.getLogger(__name__)


class SampleClock:
    """Estimates on the host's clock when the samples of a stream were taken.

    Blocks arrive late by a varying amount, because of transmission, buffering, and pauses of the
    reader, but the device samples at a steady rate. The blocks that arrive with the least delay
    therefore show when the stream started, and every other time follows from the sample count.
    The times of one stream never run backwards.
    """

    #: How far the device's clock may run slow against the host's, as a fraction (100 ppm).
    MAX_DRIFT: float = 1e-4

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        """Create a clock that has seen no samples yet.

        Args:
            now: Source of the host time in seconds.
        """
        self._now = now
        self.reset()

    def reset(self) -> None:
        """Forget the previous stream."""
        self._elapsed_s = 0.0
        self._start_s: float | None = None
        self._last_stamp_s = -math.inf

    def stamp(self, duration_s: float, delay_s: float = 0.0) -> float:
        """Register a block that has just arrived and return the time of its first sample.

        Args:
            duration_s: Length of the block in seconds, lost samples included.
            delay_s: Known delay between the block's last sample and its arrival, such as the
                lookahead of a filter.

        Returns:
            Host time in seconds.
        """
        block_start_s = self._elapsed_s
        self._elapsed_s += duration_s
        start_s = self._now() - delay_s - self._elapsed_s
        if self._start_s is not None:
            start_s = min(start_s, self._start_s + self.MAX_DRIFT * duration_s)
        self._start_s = start_s
        self._last_stamp_s = max(self._last_stamp_s, start_s + block_start_s)
        return self._last_stamp_s


class SequenceCounter:
    """Counts lost samples from the sequence number that a device puts on each of them.

    A loss of ``modulus`` samples or more cannot be told from a shorter one, so it is under-reported by
    a multiple of ``modulus``.
    """

    def __init__(self, modulus: int, max_gap: int | None = None) -> None:
        """Create a counter that has seen no samples yet.

        Args:
            modulus: Number of distinct sequence numbers before they repeat, e.g. 256 for one byte.
            max_gap: Largest believable loss in samples. A larger jump means that the device restarted
                its numbering, so nothing is counted. Needed for wide counters, where such a jump
                would otherwise look like billions of lost samples.
        """
        self._modulus = modulus
        self._max_gap = modulus if max_gap is None else max_gap
        self._last: int | None = None

    def reset(self) -> None:
        """Forget the previous stream, so that any sequence number may come next."""
        self._last = None

    def advance(self, number: int) -> int:
        """Register the next received sample.

        Args:
            number: Its sequence number.

        Returns:
            How many samples were lost directly before it.
        """
        last, self._last = self._last, number
        if last is None:
            return 0
        lost = (number - last - 1) % self._modulus
        if lost > self._max_gap:
            logger.warning(
                "Sequence number jumped from %d to %d: the device restarted counting", last, number
            )
            return 0
        return lost


class TimedSequenceCounter:
    """Counts lost samples from a short sequence number together with the device's own clock.

    A number that starts again every second cannot tell how many whole seconds are missing, and a clock is
    often not exact enough to tell single samples apart. Together they show the exact place of every sample.
    The clock may be wrong by almost half a turn of the counter, and a sample may be late by as much.
    """

    def __init__(self, modulus: int, sample_rate: float, max_gap_s: float = 60.0) -> None:
        """Create a counter that has seen no samples yet.

        Args:
            modulus: Number of distinct sequence numbers before they repeat.
            sample_rate: Rate of the samples in Hz.
            max_gap_s: Largest believable loss in seconds. A larger jump of the clock means that it was
                set; then the sequence numbers alone decide.
        """
        self._modulus = modulus
        self._rate = sample_rate
        self._max_step = round(max_gap_s * sample_rate)
        self._last: tuple[int, float] | None = None

    def reset(self) -> None:
        """Forget the previous stream, so that any sample may come next."""
        self._last = None

    def advance(self, number: int, time_s: float) -> int | None:
        """Register the next received sample.

        Args:
            number: Its sequence number.
            time_s: Its time in seconds on the device's clock.

        Returns:
            How many samples were lost directly before it. ``None`` if it repeats the last sample or belongs
            before it, as can happen in networks; leave it out then.
        """
        if self._last is None:
            self._last = (number, time_s)
            return 0
        last_number, last_time_s = self._last
        turn = (number - last_number) % self._modulus
        elapsed = (time_s - last_time_s) * self._rate
        step = turn + self._modulus * round((elapsed - turn) / self._modulus)
        if -self._modulus / 2 < step <= 0:
            return None
        if not 0 < step <= self._max_step:
            logger.warning("The device's clock jumped by %.1f s", time_s - last_time_s)
            step = turn or self._modulus
        self._last = (number, time_s)
        return step - 1


class TriggerEdgeDetector:
    """Finds the moments at which a sampled trigger input changes to a new code."""

    def __init__(self) -> None:
        """Create a detector that has seen no samples yet."""
        self._level: int | None = None

    def reset(self) -> None:
        """Forget the previous stream."""
        self._level = None

    def process(self, codes: Any) -> list[tuple[int, int]]:
        """Find the events in the next samples of the input.

        A code that is already present at the first sample of a stream is not an event: open inputs
        often rest at a value other than zero.

        Args:
            codes: 1D integer array with the value of the input at each sample.

        Returns:
            ``(sample_index, code)`` for every change to a new non-zero code.
        """
        x = np.asarray(codes, dtype=np.int64)
        if x.size == 0:
            return []
        before = np.empty_like(x)
        before[0] = x[0] if self._level is None else self._level
        before[1:] = x[:-1]
        self._level = int(x[-1])
        return [(int(i), int(x[i])) for i in np.flatnonzero((x != before) & (x != 0))]


class RateReducer:
    """Delivers channels at their own rates from a device that samples all of them at one rate.

    Slower channels are low-pass filtered before samples are left out, so that nothing above half
    their rate, such as mains hum, folds back into the signal. The filter is flat up to 0.3 times the
    channel's rate, 6 dB down at 0.4 times, and at least 70 dB down from 0.5 times on.

    Every output sample stands for the moment of one input sample, so channels stay aligned with each
    other whatever their rates. This makes the output lag :attr:`lookahead` input samples behind.
    Without slower channels there is no filter and no lag.

    Lost samples (``NaN``) stay lost in the output. They do not spread to their neighbours: the filter
    bridges them with the last value before the gap.

    Attributes:
        lookahead: Input samples that must follow a sample before it can be delivered.
        stride: Output is released in multiples of this many input samples, so that every channel
            gets a whole number of samples. Blocks should be a multiple of it.
    """

    #: Half the filter length, in samples at the reduced rate.
    _HALF_LENGTH: int = 12
    #: Shape of the Kaiser window; gives the stop-band attenuation in the class description.
    _KAISER_BETA: float = 7.6

    def __init__(
        self,
        master_rate: float,
        rates: Mapping[int, float],
        coded: Collection[int] = (),
    ) -> None:
        """Design the filters for one set of channels.

        Args:
            master_rate: Rate of the input in Hz.
            rates: Output rate in Hz for each channel ID.
            coded: IDs of channels that carry codes instead of a signal, such as body position. They
                are never filtered, because an average of two codes is not a code.

        Raises:
            ValueError: If a rate does not divide ``master_rate``.
        """
        self._ids = list(rates)
        factors = []
        for cid, rate in rates.items():
            factor = round(master_rate / rate)
            if factor < 1 or not math.isclose(factor * rate, master_rate, rel_tol=1e-9):
                raise ValueError(
                    f"channel {cid}: {rate} Hz does not divide the master rate of {master_rate} Hz"
                )
            factors.append(factor)
        self.stride = math.lcm(*factors)

        groups: dict[tuple[int, bool], list[int]] = {}
        for row, (cid, factor) in enumerate(zip(self._ids, factors)):
            groups.setdefault((factor, factor > 1 and cid not in coded), []).append(row)
        self._groups = [
            (factor, rows, self._design_filter(factor) if filtered else None)
            for (factor, filtered), rows in groups.items()
        ]
        self.lookahead = max(
            (factor * self._HALF_LENGTH for factor, _, taps in self._groups if taps is not None), default=0
        )
        self.reset()

    @classmethod
    def _design_filter(cls, factor: int) -> NDArray[np.float64]:
        """Return the symmetric low-pass FIR filter, of odd length, for one decimation factor."""
        from scipy import signal  # takes over a second to import, and few drivers need it

        taps = signal.firwin(
            2 * cls._HALF_LENGTH * factor + 1, 0.8 / factor, window=("kaiser", cls._KAISER_BETA)
        )
        return np.asarray(taps, dtype=np.float64)

    def reset(self) -> None:
        """Forget the previous stream."""
        # The time before the stream. It is filled with the first value that arrives, so that an
        # electrode offset is not a step, and no output stands for it.
        self._buffer = np.full((len(self._ids), self.lookahead), np.nan)
        self._lost = np.zeros(self._buffer.shape, dtype=np.bool_)

    def process(self, samples: Mapping[int, Any]) -> dict[int, NDArray[np.float64]]:
        """Take in the next input samples and return the output that is now complete.

        The first call for a stream returns :attr:`lookahead` input samples less than it was given, which
        can be nothing. Every later call returns as much as it takes in, if that is a multiple of
        :attr:`stride`.

        Args:
            samples: 1D array for each channel ID, all of the same length, at the master rate.

        Returns:
            1D array for each channel ID, at the channel's own rate.
        """
        new = np.stack([np.asarray(samples[cid], dtype=np.float64) for cid in self._ids])
        x = np.concatenate((self._buffer, new), axis=1)
        lost = np.concatenate((self._lost, np.isnan(new)), axis=1)

        # The buffer always starts ``lookahead`` samples before the next one to deliver.
        ready = x.shape[1] - 2 * self.lookahead
        ready = max(0, ready - ready % self.stride)
        if self.lookahead and np.isnan(x).any():
            x = _hold_over_gaps(x)
        self._buffer, self._lost = x[:, ready:].copy(), lost[:, ready:].copy()

        out: dict[int, NDArray[np.float64]] = {}
        for factor, rows, taps in self._groups:
            if taps is None or not ready:
                due = slice(self.lookahead, self.lookahead + ready, factor)
                thinned = np.where(lost[rows, due], np.nan, x[rows, due])
            else:
                thinned = self._filter(x[rows], lost[rows], factor, taps, ready)
            for row, y in zip(rows, thinned):
                out[self._ids[row]] = y
        return {cid: out[cid].copy() for cid in self._ids}

    def _filter(
        self,
        x: NDArray[np.float64],
        lost: NDArray[np.bool_],
        factor: int,
        taps: NDArray[np.float64],
        ready: int,
    ) -> NDArray[np.float64]:
        """Filter and thin some rows of the buffer.

        Args:
            x: Array of shape ``(channels, samples)`` that starts like the buffer, with gaps filled.
            lost: Mask of the same shape that marks the filled gaps.
            factor: Decimation factor.
            taps: Filter for this factor.
            ready: Number of input samples to deliver.

        Returns:
            Array of shape ``(channels, ready // factor)``.
        """
        from scipy import signal

        half = len(taps) // 2
        x = x[:, self.lookahead - half : self.lookahead + ready + half]
        # Output k of the full convolution is centred on input k * factor - half.
        first = 2 * half // factor
        y = signal.upfirdn(taps, x, up=1, down=factor, axis=1)[:, first : first + ready // factor]
        if lost.any():
            # An output sample is lost if any input sample that is nearer to it than to the next one is.
            count = np.cumsum(np.pad(lost, ((0, 0), (1, 0))), axis=1)
            centres = self.lookahead + factor * np.arange(ready // factor)
            begin, end = centres - (factor - 1) // 2, centres + factor // 2 + 1
            y[(count[:, end] - count[:, begin]) > 0] = np.nan
        return np.asarray(y, dtype=np.float64)


def _hold_over_gaps(x: NDArray[np.float64]) -> NDArray[np.float64]:
    """Replace every ``NaN`` by the last value before it.

    Args:
        x: Array of shape ``(channels, samples)``.

    Returns:
        A new array. A ``NaN`` at the beginning of a row takes the first value after it, and a row without
        any value stays as it is.
    """
    lost = np.isnan(x)
    source = np.maximum.accumulate(np.where(lost, -1, np.arange(x.shape[1])), axis=1)
    first_valid = np.argmin(lost, axis=1)[:, np.newaxis]
    return np.take_along_axis(x, np.where(source < 0, first_valid, source), axis=1)
