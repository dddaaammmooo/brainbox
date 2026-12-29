"""Shared base class for devices that deliver their samples in rows, with one value for each channel."""

from __future__ import annotations

import time
from abc import abstractmethod
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np

from .interface import BaseAcquisitionDevice
from .types import ChannelConfig, DeviceConfigurationError, SampleBlock


class RowStreamDevice(BaseAcquisitionDevice):
    """Base class for devices that sample all channels together, at one rate.

    It cuts the stream into blocks of equal length, whatever the size of the device's messages, puts
    ``NaN`` in the place of lost samples, and keeps what it has received when a read times out.

    Subclasses implement :meth:`_receive_rows`, and :meth:`_apply_hardware_config` if there is anything to
    set. Channel IDs must be the column numbers of the rows. A driver whose rate is not fixed changes
    ``_sample_rate`` and ``_samples_per_block`` while nothing is streaming, and one whose messages do not
    show that samples were lost sets ``_counts_losses`` to ``False``, so that blocks carry no loss counts.
    """

    def __init__(self, label: str, *, sample_rate: float, samples_per_block: int) -> None:
        """Store the block settings.

        Args:
            label: Human-readable device label for error messages.
            sample_rate: Rate in Hz at which the device samples.
            samples_per_block: Samples per channel in one :class:`SampleBlock`.

        Raises:
            DeviceConfigurationError: If ``samples_per_block`` or ``sample_rate`` is not positive.
        """
        super().__init__()
        if samples_per_block < 1 or sample_rate <= 0:
            raise DeviceConfigurationError(f"{label}: samples_per_block and sample_rate must be positive")
        self._label = label
        self._sample_rate = sample_rate
        self._samples_per_block = samples_per_block
        self._counts_losses = True
        # Received but not delivered yet: one row for each sample, None for a lost one, and the events as
        # (position in _rows, value, label).
        self._rows: list[Any] = []
        self._markers: list[tuple[int, int, str]] = []

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Do nothing, because most of these devices have fixed settings."""

    def _start_hardware_stream(self) -> None:
        """Forget what is left of the previous acquisition; extend this to start the device."""
        self._rows.clear()
        self._markers.clear()

    @abstractmethod
    def _receive_rows(self, deadline: float) -> None:
        """Wait for the next message from the device and pass its samples to :meth:`_add_rows`.

        It is called again until the block is complete, so a message without samples can be ignored.

        Args:
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Raises:
            TimeoutError: If no message arrives in time. :class:`DeviceTimeoutError` serves as well.
        """

    def _add_rows(
        self, rows: Iterable[Any], lost: int = 0, markers: Sequence[tuple[int, int, str]] = ()
    ) -> None:
        """Append received samples to the stream.

        Args:
            rows: One sequence for each sample, with one value for each channel of the device in the units
                of :attr:`ChannelInfo.unit`. An array of shape ``(samples, channels)`` serves as well.
            lost: Number of samples that were lost directly before ``rows``.
            markers: Events as ``(index in rows, value, label)``.
        """
        self._rows.extend([None] * lost)
        self._markers += [(len(self._rows) + index, value, label) for index, value, label in markers]
        self._rows.extend(rows)

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Receive until a block is complete, and return it with ``NaN`` in the place of lost samples."""
        deadline = time.monotonic() + timeout_s
        size = self._samples_per_block
        while len(self._rows) < size:
            self._receive_rows(deadline)
        rows, markers = self._rows[:size], [marker for marker in self._markers if marker[0] < size]
        del self._rows[:size]
        self._markers = [(at - size, value, label) for at, value, label in self._markers if at >= size]
        nothing = np.full(len(self.capabilities.channels), np.nan)
        matrix = np.array([nothing if row is None else row for row in rows], dtype=np.float64)
        return self._make_block(
            {cfg.channel_id: matrix[:, cfg.channel_id] for cfg in self._configs},
            self._sample_rate,
            size,
            dropped=sum(row is None for row in rows) if self._counts_losses else None,
            markers=markers,
        )
