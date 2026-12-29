"""Compumedics NuAmps / ScanLT acquisition adapter implementing :class:`AcquisitionDevice`."""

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
from .constants import NUM_CHANNELS, SAMPLE_RATE, SAMPLES_PER_BLOCK
from .device import NuAmpsDevice


class NuAmpsAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter wrapping :class:`NuAmpsDevice` (USB 40-ch @ 1 kHz)."""

    def __init__(self, simulated: bool = False) -> None:
        """Configure a Compumedics NuAmps USB or simulated adapter."""
        super().__init__()
        self._simulated = simulated
        self._device: NuAmpsDevice | None = None
        self._stream_iter: Any = None
        self._seq = 0
        self._caps = DeviceCapabilities(
            vendor="Compumedics",
            model="NuAmps",
            channels={
                i: ChannelInfo(i, f"Ch{i + 1}", "eeg", "V", (SAMPLE_RATE,), supports_impedance=True)
                for i in range(NUM_CHANNELS)
            },
            supported_rates=(SAMPLE_RATE,),
            supports_impedance=True,
            blocks_per_second=max(1, SAMPLE_RATE // SAMPLES_PER_BLOCK),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return NuAmps :class:`DeviceCapabilities`."""
        return self._caps

    def _open_hardware(self) -> None:
        """Open the NuAmps USB or simulated device."""
        try:
            dev = NuAmpsDevice.simulated() if self._simulated else NuAmpsDevice.open_usb()
            dev.open()
            self._device = dev
            self._seq = 0
        except Exception as exc:
            raise DeviceConnectionError(f"Failed to open NuAmps device: {exc}") from exc

    def _close_hardware(self) -> None:
        """Stop streaming and close the NuAmps device."""
        self._stream_iter = None
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """NuAmps acquires all 40 channels at 1000 Hz."""

    def _start_hardware_stream(self) -> None:
        """Start the NuAmps sample stream."""
        if self._device is None:
            raise DeviceConnectionError("NuAmps device is not connected")
        self._stream_iter = self._device.stream()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Clear the active NuAmps stream iterator."""
        self._stream_iter = None

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Switch the 30 Hz test current."""
        assert self._device is not None
        if enable:
            self._device.start_impedance()
        else:
            self._device.stop_impedance()

    def _measure_hardware_impedance(self, num_blocks: int, tone_hz: float) -> dict[int, float]:
        """Use the method of the amplifier, for one second or longer."""
        assert self._device is not None
        seconds = max(1.0, num_blocks * SAMPLES_PER_BLOCK / SAMPLE_RATE)
        return dict(enumerate(self._device.impedance(seconds)))

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Aggregate ``SAMPLES_PER_BLOCK`` NuAmps samples into Volts."""
        if self._stream_iter is None:
            self._start_hardware_stream()
        assert self._stream_iter is not None
        active = [c for c in self._configs if c.enabled]
        collected: dict[int, list[float]] = {c.channel_id: [] for c in active}
        triggers: list[TriggerEvent] = []
        for _ in range(SAMPLES_PER_BLOCK):
            s = next(self._stream_iter)
            uv = s.microvolts
            for cfg in active:
                val = uv[cfg.channel_id] if cfg.channel_id < len(uv) else 0.0
                collected[cfg.channel_id].append(0.0 if val is None else float(val) * 1e-6)
            if s.trigger:
                triggers.append(TriggerEvent(timestamp_ms=int(time.monotonic() * 1000), value=int(s.trigger)))
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=SAMPLE_RATE,
            channels=collected,
            triggers=triggers,
        )
