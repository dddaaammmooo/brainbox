"""Compumedics Neuvo acquisition adapter implementing :class:`AcquisitionDevice`."""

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
from .constants import CHANNELS_PER_AMP, CONTROL_PORT, DEFAULT_REVISION
from .device import NeuvoDevice


class NeuvoAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter wrapping :class:`NeuvoDevice` (TCP port 4567)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = CONTROL_PORT,
        revision: float = DEFAULT_REVISION,
        samples_per_block: int = 32,
        timeout_s: float = 5.0,
    ) -> None:
        """Configure connection parameters for a Compumedics Neuvo amplifier."""
        super().__init__()
        self._host = host
        self._port = port
        self._revision = revision
        self._samples_per_block = samples_per_block
        self._timeout_s = timeout_s
        self._device: NeuvoDevice | None = None
        self._sample_iter: Any = None
        self._sample_rate = 500
        self._seq = 0
        self._caps = DeviceCapabilities(
            vendor="Compumedics",
            model="Neuvo",
            channels={},
            supported_rates=(500, 1000, 2000, 5000, 10000),
            supports_impedance=True,
            blocks_per_second=16,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return Neuvo :class:`DeviceCapabilities` (populated after :meth:`connect`)."""
        return self._caps

    def _open_hardware(self) -> None:
        """Connect over TCP to Neuvo and populate channel capabilities from INFO."""
        try:
            dev = NeuvoDevice(self._host, self._port, revision=self._revision, timeout=self._timeout_s)
            info = dev.connect()
            self._device = dev
            n_ch = int(info.n_amplifiers) * CHANNELS_PER_AMP
            self._caps = DeviceCapabilities(
                vendor="Compumedics",
                model="Neuvo",
                channels={
                    i: ChannelInfo(i, f"Ch{i + 1}", "eeg", "V", (500, 1000, 2000), supports_impedance=True)
                    for i in range(n_ch)
                },
                supported_rates=(500, 1000, 2000, 5000, 10000),
                supports_impedance=True,
                blocks_per_second=max(1, self._sample_rate // self._samples_per_block),
            )
            self._seq = 0
        except Exception as exc:
            raise DeviceConnectionError(f"Failed to connect to Neuvo at {self._host}:{self._port}: {exc}") from exc

    def _close_hardware(self) -> None:
        """Close the Neuvo TCP link."""
        self._sample_iter = None
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Record target master sample rate for Neuvo acquisition."""
        self._sample_rate = max((c.sample_rate for c in channels if c.enabled), default=500)

    def _start_hardware_stream(self) -> None:
        """Start the Neuvo sample iterator."""
        if self._device is None:
            raise DeviceConnectionError("Neuvo device is not connected")
        self._sample_iter = self._device.samples()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Clear the active Neuvo sample iterator."""
        self._sample_iter = None

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Switch the impedance mode of the amplifier."""
        assert self._device is not None
        self._device.set_impedance_mode(enable)

    def _measure_hardware_impedance(self, num_blocks: int, tone_hz: float) -> dict[int, float]:
        """Use the method of the amplifier, which needs some packets to settle."""
        assert self._device is not None
        return self._device.impedance(packets=max(12, num_blocks))

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Aggregate ``samples_per_block`` Neuvo samples into a :class:`SampleBlock`."""
        if self._sample_iter is None:
            self._start_hardware_stream()
        assert self._sample_iter is not None
        active = [c for c in self._configs if c.enabled]
        collected: dict[int, list[float]] = {c.channel_id: [] for c in active}
        triggers: list[TriggerEvent] = []
        for _ in range(self._samples_per_block):
            s = next(self._sample_iter)
            for cfg in active:
                collected[cfg.channel_id].append(float(s.volts(cfg.channel_id)))
            if getattr(s, "trigger", 0):
                triggers.append(TriggerEvent(timestamp_ms=int(time.monotonic() * 1000), value=int(s.trigger)))
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels=collected,
            triggers=triggers,
        )
