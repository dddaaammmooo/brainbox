"""Tests for the timing, loss, trigger, and decimation helpers in :mod:`acquisition._stream`."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from acquisition._stream import (
    RateReducer,
    SampleClock,
    SequenceCounter,
    TimedSequenceCounter,
    TriggerEdgeDetector,
)

# --- SampleClock -------------------------------------------------------------


class ManualTime:
    """Host clock that only moves when the test says so.

    Attributes:
        now_s: Current time in seconds.
    """

    def __init__(self) -> None:
        """Start at an arbitrary time."""
        self.now_s = 0.0

    def __call__(self) -> float:
        """Return the current time in seconds."""
        return self.now_s


def stamps(arrivals: Any, duration_s: float = 0.1, delay_s: float = 0.0) -> list[float]:
    """Return the stamps of equally long blocks that arrive at the given times."""
    host = ManualTime()
    clock = SampleClock(host)
    result = []
    for arrival_s in arrivals:
        host.now_s = arrival_s
        result.append(clock.stamp(duration_s, delay_s))
    return result


def test_prompt_blocks_are_stamped_with_the_time_of_their_first_sample() -> None:
    """A block that arrives as soon as it is complete started one block length earlier."""
    assert stamps([100.1, 100.2, 100.3]) == pytest.approx([100.0, 100.1, 100.2])


def test_known_delay_is_subtracted() -> None:
    """A filter that holds samples back does not make them look younger."""
    assert stamps([100.1, 100.2], delay_s=0.03) == pytest.approx([99.97, 100.07])


def test_late_blocks_keep_the_steady_rate_of_the_device() -> None:
    """Jitter of the arrival does not reach the timestamps."""
    assert stamps([100.1, 100.25, 100.3, 100.49]) == pytest.approx([100.0, 100.1, 100.2, 100.3], abs=1e-4)


def test_first_block_arriving_late_is_corrected_by_later_ones() -> None:
    """Blocks that waited in a buffer arrive at once; time never runs backwards while it settles."""
    times = stamps([100.6] * 6 + [100.7, 100.8])
    assert times == sorted(times)
    assert times[-2:] == pytest.approx([100.6, 100.7], abs=1e-4)


@pytest.mark.parametrize("drift", [-5e-5, 5e-5])
def test_an_hour_of_clock_drift_is_followed(drift: float) -> None:
    """The device's clock may run 50 ppm fast or slow against the host's."""
    arrivals = np.arange(1, 36001) * 0.1 * (1 + drift)
    assert stamps(arrivals)[-1] == pytest.approx(arrivals[-2], abs=1e-3)


def test_clock_starts_afresh_after_a_reset() -> None:
    """The time of an earlier stream has no influence on the next one."""
    host = ManualTime()
    clock = SampleClock(host)
    host.now_s = 10.0
    clock.stamp(1.0)
    clock.reset()
    host.now_s = 500.0
    assert clock.stamp(1.0) == 499.0


# --- SequenceCounter -----------------------------------------------------------


@pytest.mark.parametrize(
    ("numbers", "lost"),
    [
        ([77, 78, 79], [0, 0, 0]),
        ([254, 255, 0, 1], [0, 0, 0, 0]),
        ([3, 6, 7], [0, 2, 0]),
        ([250, 4], [0, 9]),
        ([7, 7], [0, 255]),
    ],
)
def test_losses_follow_from_the_sequence_numbers(numbers: list[int], lost: list[int]) -> None:
    """Gaps are counted across the wrap of the counter; the first number may be any."""
    counter = SequenceCounter(256)
    assert [counter.advance(number) for number in numbers] == lost


def test_restarted_numbering_is_not_a_loss(caplog: pytest.LogCaptureFixture) -> None:
    """A jump beyond the believable gap counts nothing, is logged, and sets the new starting point."""
    counter = SequenceCounter(2**32, max_gap=100)
    assert [counter.advance(n) for n in (1000, 1101, 1203, 5, 6, 8)] == [0, 100, 0, 0, 0, 1]
    assert len(caplog.records) == 2


def test_counter_reset_accepts_any_number() -> None:
    """The first sample after a restart has no predecessor."""
    counter = SequenceCounter(256)
    counter.advance(10)
    counter.reset()
    assert counter.advance(200) == 0


# --- TimedSequenceCounter ----------------------------------------------------------


def timed(samples: Any, clock_error_s: float = 0.0, modulus: int = 128) -> list[int | None]:
    """Return what a counter reports for samples at 128 Hz.

    Args:
        samples: Position of each received sample in the device's stream.
        clock_error_s: Size of the error of the device's times, alternately early and late.
        modulus: Number of distinct sequence numbers.
    """
    counter = TimedSequenceCounter(modulus, 128.0)
    return [
        counter.advance(n % modulus, 1.7e9 + n / 128.0 + (clock_error_s if i % 2 else -clock_error_s))
        for i, n in enumerate(samples)
    ]


@pytest.mark.parametrize("clock_error_s", [0.0, 0.2])
def test_losses_of_any_length_are_counted_exactly(clock_error_s: float) -> None:
    """The time tells the whole turns of the counter and the number the rest, even with a jittery clock."""
    received = [300, 301, 302, 304, 431, 432, 560, 561, 561 + 128, 561 + 128 * 11 + 5]
    lost = [0, 0, 0, 1, 126, 0, 127, 0, 127, 128 * 10 + 4]
    assert timed(received, clock_error_s) == lost


def test_repeated_and_late_samples_are_recognized() -> None:
    """They are reported as such and do not disturb the count that follows."""
    assert timed([10, 11, 11, 12, 14, 13, 15, 14]) == [0, 0, None, 0, 1, None, 0, None]


def test_sample_can_be_late_by_less_than_half_a_turn() -> None:
    """From there on, a clock that was set back explains it better."""
    assert timed([200, 200 - 63]) == [0, None]
    assert timed([200, 200 - 64]) == [0, 63]


@pytest.mark.parametrize("jump_s", [-7200.0, -1.0, 61.0, 7200.0])
def test_clock_that_is_set_is_no_loss(jump_s: float, caplog: pytest.LogCaptureFixture) -> None:
    """Beyond a believable gap, or backwards, the numbers alone decide, and the event is logged."""
    counter = TimedSequenceCounter(128, 128.0)
    assert counter.advance(5, 1000.0) == 0
    assert counter.advance(8, 1000.0 + 3 / 128 + jump_s) == 2
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert f"jumped by {jump_s} s" in caplog.text
    assert counter.advance(9, 1000.0 + 4 / 128 + jump_s) == 0
    assert len(caplog.records) == 1


def test_longest_believable_gap_is_counted() -> None:
    """The limit itself still counts as a loss."""
    counter = TimedSequenceCounter(128, 128.0)
    counter.advance(0, 0.0)
    assert counter.advance(0, 60.0) == 60 * 128 - 1


def test_believable_gap_can_be_chosen() -> None:
    """What counts as a loss depends on the connection."""
    counter = TimedSequenceCounter(128, 128.0, max_gap_s=2.0)
    counter.advance(0, 0.0)
    assert counter.advance(0, 3.0) == 127
    assert counter.advance(0, 5.0) == 255


def test_timed_counter_starts_afresh_after_a_reset() -> None:
    """The first sample after a restart has no predecessor."""
    counter = TimedSequenceCounter(128, 128.0)
    counter.advance(3, 100.0)
    counter.reset()
    assert counter.advance(77, 50.0) == 0


# --- TriggerEdgeDetector ---------------------------------------------------------

CODES = [0, 4, 4, 0, 4, 7, 7, 0, 0, 1]  # samples of a trigger input
EVENTS = [(1, 4), (4, 4), (5, 7), (9, 1)]  # the events in them, as (sample index, code)


@pytest.mark.parametrize("size", [1, 2, 3, 10])
def test_trigger_events_do_not_depend_on_the_block_size(size: int) -> None:
    """Every change to a new non-zero code is found once, also at the border between two blocks."""
    detector = TriggerEdgeDetector()
    found = []
    for start in range(0, len(CODES), size):
        found += [(start + i, code) for i, code in detector.process(CODES[start : start + size])]
        assert detector.process([]) == []
    assert found == EVENTS


def test_resting_level_is_not_an_event() -> None:
    """Open inputs often read 255; only a later change counts, and a reset sets the level anew."""
    detector = TriggerEdgeDetector()
    assert detector.process([255, 255, 3]) == [(2, 3)]
    assert detector.process([255]) == [(0, 255)]
    detector.reset()
    assert detector.process([9, 9]) == []


# --- RateReducer ------------------------------------------------------------------


def run(reducer: RateReducer, x: Any, size: int | None = None) -> NDArray[np.float64]:
    """Feed one channel (ID 0) in blocks of ``size`` samples and return the whole output."""
    x = np.asarray(x, dtype=np.float64)
    size = size or len(x)
    return np.concatenate([reducer.process({0: x[i : i + size]})[0] for i in range(0, len(x), size)])


def gain_db(rate: float, tone_hz: float, master_rate: float = 1024.0) -> float:
    """Measure the gain in dB that a channel with the given rate has for a sine wave."""
    t = np.arange(int(8 * master_rate)) / master_rate
    y = run(RateReducer(master_rate, {0: rate}), np.sqrt(2) * np.sin(2 * np.pi * tone_hz * t))
    return float(10 * np.log10(np.mean(y[len(y) // 4 :] ** 2)))


def test_channels_at_the_master_rate_pass_unchanged_and_at_once() -> None:
    """Without slower channels there is neither a filter nor a delay."""
    reducer = RateReducer(1000, {3: 1000, 4: 1000.0})
    assert (reducer.lookahead, reducer.stride) == (0, 1)
    x = np.random.default_rng(1).normal(size=(2, 7))
    out = reducer.process({3: x[0], 4: x[1]})
    assert np.array_equal(out[3], x[0]) and np.array_equal(out[4], x[1])


@pytest.mark.parametrize("rate", [512, 256, 64])
def test_filter_has_the_documented_response(rate: int) -> None:
    """Flat to 0.3 times the rate, 6 dB down at 0.4 times, and at least 70 dB down from 0.5 times on."""
    assert gain_db(rate, 0.1 * rate) == pytest.approx(0, abs=0.01)
    assert gain_db(rate, 0.3 * rate) == pytest.approx(0, abs=0.01)
    assert gain_db(rate, 0.4 * rate) == pytest.approx(-6, abs=0.1)
    for ratio in (0.51, 0.7, 0.98):
        if ratio * rate < 512:
            assert gain_db(rate, ratio * rate) < -70


def test_channels_of_different_rates_stay_aligned() -> None:
    """Sample k of every channel belongs to the time k / rate, whatever the filter does in between."""
    rates = {0: 1024, 1: 512, 2: 128, 3: 64}
    reducer = RateReducer(1024, rates)
    t = np.arange(4096) / 1024
    slow = np.sin(2 * np.pi * 3.0 * t)
    out = reducer.process(dict.fromkeys(rates, slow))
    delivered_s = {cid: len(out[cid]) / rate for cid, rate in rates.items()}
    assert len(set(delivered_s.values())) == 1
    assert delivered_s[0] == (4096 - reducer.lookahead) / 1024
    for cid, rate in rates.items():
        settled = slice(rate // 2, None)
        assert out[cid][settled] == pytest.approx(slow[:: 1024 // rate][: len(out[cid])][settled], abs=1e-3)


def test_output_does_not_depend_on_the_block_size() -> None:
    """Splitting the input differently changes neither the values nor their number."""
    x = np.random.default_rng(2).normal(size=3000)
    x[:90] = x[700:705] = x[1500:1700] = np.nan
    expected = run(RateReducer(1000, {0: 200}), x)
    for size in (1, 7, 50, 333):
        assert run(RateReducer(1000, {0: 200}), x, size) == pytest.approx(expected, abs=1e-12, nan_ok=True)


def test_blocks_of_whole_strides_give_blocks_of_equal_length() -> None:
    """After the start, each block returns as much as it took in, in whole samples for every channel."""
    reducer = RateReducer(1000, {0: 500, 1: 200})
    assert reducer.stride == 10
    lengths = [
        [len(x) for x in reducer.process({0: np.zeros(100), 1: np.zeros(100)}).values()] for _ in range(4)
    ]
    assert lengths == [[20, 8], [50, 20], [50, 20], [50, 20]]


def test_lost_samples_stay_lost_without_spreading() -> None:
    """A gap marks the output samples next to it, and only disturbs the rest a little."""
    t = np.arange(2000) / 1000
    x = np.sin(2 * np.pi * 2.0 * t)
    whole = run(RateReducer(1000, {0: 250}), x)
    x[1000:1003] = np.nan
    y = run(RateReducer(1000, {0: 250}), x)
    assert np.flatnonzero(np.isnan(y)).tolist() == [250]
    valid = ~np.isnan(y)
    assert np.abs(y[valid] - whole[valid]).max() < 0.02


@pytest.mark.parametrize(
    ("factor", "lost_at", "marked"),
    [
        (4, 998, 249),
        (4, 999, 250),
        (4, 1000, 250),
        (4, 1002, 250),
        (4, 1003, 251),
        (5, 1002, 200),
        (5, 1003, 201),
    ],
)
def test_each_lost_input_sample_marks_the_nearest_output_sample(
    factor: int, lost_at: int, marked: int
) -> None:
    """One lost sample costs exactly one output sample, whatever the rate."""
    x = np.zeros(2000)
    x[lost_at] = np.nan
    y = run(RateReducer(1000, {0: 1000 // factor}), x)
    assert np.flatnonzero(np.isnan(y)).tolist() == [marked]


def test_gap_at_the_beginning_and_a_channel_without_any_sample() -> None:
    """Samples lost before the first valid one, and a dead channel, stay NaN and do no harm."""
    x = np.full(1000, 0.5)
    x[:8] = np.nan
    reducer = RateReducer(1000, {0: 250, 1: 250})
    out = reducer.process({0: x, 1: np.full(1000, np.nan)})
    assert np.isnan(out[0][:2]).all()
    assert out[0][3:] == pytest.approx(0.5)
    assert np.isnan(out[1]).all()


def test_electrode_offset_is_no_step_at_the_start() -> None:
    """A constant input gives a constant output from the very first sample."""
    assert run(RateReducer(1000, {0: 100}), np.full(500, 0.2)) == pytest.approx(0.2)


def test_codes_are_picked_and_never_averaged() -> None:
    """Channels that carry codes contain only values that were sent."""
    codes = np.repeat([1.0, 5.0, 2.0], 500)
    reducer = RateReducer(1000, {0: 100, 1: 100}, coded=[1])
    out = reducer.process({0: codes, 1: codes})
    assert np.array_equal(out[1], codes[::10][: len(out[1])])
    assert not set(out[0]) <= {1.0, 5.0, 2.0}


@pytest.mark.parametrize("rate", [300, 2000])
def test_rate_that_cannot_be_reached_is_refused(rate: int) -> None:
    """Rates that do not divide the master rate, or exceed it, are errors."""
    with pytest.raises(ValueError, match=f"channel 6: {rate} Hz does not divide"):
        RateReducer(1000, {6: rate})


def test_reducer_starts_afresh_after_a_reset() -> None:
    """Nothing of an earlier stream is delivered with the next; empty input is harmless at any time."""
    reducer = RateReducer(1000, {0: 100})
    assert len(reducer.process({0: []})[0]) == 0
    reducer.process({0: np.ones(500)})
    assert len(reducer.process({0: []})[0]) == 0
    reducer.reset()
    assert reducer.process({0: np.full(500, 3.0)})[0] == pytest.approx(3.0)
