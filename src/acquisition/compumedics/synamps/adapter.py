"""Compumedics SynAmps2 / SynAmps RT acquisition adapter implementing :class:`AcquisitionDevice`."""

from __future__ import annotations

import time
from typing import Any

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    SampleBlock,
    TriggerEvent,
)
from .constants import SAMPLE_RATES, SLOTS_PER_HEADBOX, slot_name
from .device import SynAmpsDevice


class SynAmpsAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter wrapping :class:`SynAmpsDevice` (USB 70-slot headbox)."""

    def __init__(self, simulated: bool = False, n_headboxes: int = 1, rate: int = 1000) -> None:
        """Configure a Compumedics SynAmps2/RT USB or simulated adapter."""
        super().__init__()
        self._simulated = simulated
        self._n_headboxes = n_headboxes
        self._rate = rate
        self._device: SynAmpsDevice | None = None
        self._stream_iter: Any = None
        self._seq = 0
        total = n_headboxes * SLOTS_PER_HEADBOX
        self._caps = DeviceCapabilities(
            vendor="Compumedics",
            model="SynAmps",
            channels={
                i: ChannelInfo(
                    i,
                    slot_name(i % SLOTS_PER_HEADBOX),
                    "eeg",
                    "V",
                    tuple(SAMPLE_RATES),
                    supports_impedance=i % SLOTS_PER_HEADBOX < 68,  # not the high-level inputs
                )
                for i in range(total)
            },
            supported_rates=tuple(SAMPLE_RATES),
            supports_impedance=True,
            blocks_per_second=25,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return SynAmps :class:`DeviceCapabilities`."""
        return self._caps

    def _open_hardware(self) -> None:
        """Open the SynAmps USB or simulated headbox(es)."""
        try:
            dev = SynAmpsDevice.simulated(self._n_headboxes) if self._simulated else SynAmpsDevice.open()
            self._device = dev
            self._seq = 0
        except Exception as exc:
            raise DeviceConnectionError(f"Failed to open SynAmps device: {exc}") from exc

    def _close_hardware(self) -> None:
        """Close the SynAmps headbox transports."""
        self._stream_iter = None
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Configure SynAmps master sampling rate."""
        max_rate = max((c.sample_rate for c in channels if c.enabled), default=self._rate)
        self._rate = next((r for r in sorted(SAMPLE_RATES) if r >= max_rate), max(SAMPLE_RATES))
        if self._device is not None:
            self._device.configure(rate=self._rate)

    def _start_hardware_stream(self) -> None:
        """Start the SynAmps block stream."""
        if self._device is None:
            raise DeviceConnectionError("SynAmps device is not connected")
        self._stream_iter = self._device.stream()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Clear the active SynAmps stream iterator."""
        self._stream_iter = None

    def _measure_hardware_impedance(self, num_blocks: int, tone_hz: float) -> dict[int, float]:
        """Use the method of the headbox, which measures its electrodes in groups."""
        assert self._device is not None
        return {channel: kohm * 1000 for channel, kohm in self._device.impedance().items()}

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one SynAmps block and convert channel columns from uV to Volts."""
        if self._stream_iter is None:
            self._start_hardware_stream()
        assert self._stream_iter is not None
        blk = next(self._stream_iter)
        active = [c for c in self._configs if c.enabled]
        ch_data = {
            c.channel_id: [v * 1e-6 for v in blk.column(c.channel_id)]
            for c in active
            if c.channel_id < len(blk.channels)
        }
        triggers = [
            TriggerEvent(timestamp_ms=int(time.monotonic() * 1000), value=int(tr))
            for tr in getattr(blk, "triggers", ())
            if tr
        ]
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=blk.rate,
            channels=ch_data,
            triggers=triggers,
        )
