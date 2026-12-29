"""Compumedics E-Series multicast PSG/EEG acquisition adapter."""

from __future__ import annotations

import math
import time
from typing import Any

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    SampleBlock,
)

BLOCKS_PER_SECOND: int = 16


def _kind(channel: int, group: str) -> str:
    """Return the signal category of a channel from its number and its group in the vendor's table."""
    if channel < 44:
        return "eeg" if channel < 32 else "bipolar"
    return {"Oximeter": "oximetry", "Pressure": "respiratory"}.get(group, "dc")


def _build_eseries_capabilities(device_id: int) -> DeviceCapabilities:
    """Construct a :class:`DeviceCapabilities` descriptor from E-Series channel metadata."""
    from acquisition.compumedics.eseries.constants import CHANNELS as ESERIES_CHANNELS
    from acquisition.compumedics.eseries.constants import IMPEDANCE_CHANNELS

    ch_map: dict[int, ChannelInfo] = {}
    if isinstance(ESERIES_CHANNELS, dict):
        pairs = ESERIES_CHANNELS.items()
    else:
        pairs = ((getattr(ch, "id", idx), ch) for idx, ch in enumerate(ESERIES_CHANNELS))
    for cid, ch in pairs:
        ch_map[cid] = ChannelInfo(
            id=cid,
            name=ch.name,
            kind=_kind(cid, ch.group),
            unit=getattr(ch, "unit", "V"),
            supported_rates=tuple(getattr(ch, "rates", (256,))),
            supports_impedance=cid < IMPEDANCE_CHANNELS,
        )
    return DeviceCapabilities(
        vendor="Compumedics",
        model="E-Series",
        channels=ch_map,
        supported_rates=(32, 64, 128, 256, 512),
        supports_impedance=True,
        blocks_per_second=BLOCKS_PER_SECOND,
        serial=str(device_id),
    )


class ESeriesAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter for Compumedics E-Series multicast PSG/EEG amplifiers."""

    def __init__(self, device_id: int = 1, timeout: float = 30.0) -> None:
        """Configure connection parameters for an E-Series multicast amplifier."""
        super().__init__()
        self._device_id = device_id
        self._timeout = timeout
        self._caps = _build_eseries_capabilities(device_id)
        self._device: Any = None
        self._stream_iter: Any = None
        self._seq: int = 0

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return the E-Series :class:`DeviceCapabilities`."""
        return self._caps

    def _open_hardware(self) -> None:
        """Join E-Series multicast announcement/data groups and send START."""
        from acquisition.compumedics.eseries.device import ESeriesDevice

        try:
            dev = ESeriesDevice(self._device_id)
            dev.connect(timeout=self._timeout)
            self._device = dev
        except Exception as exc:
            raise DeviceConnectionError(f"Failed to connect to E-Series {self._device_id}: {exc}") from exc

    def _close_hardware(self) -> None:
        """Stop streaming and close E-Series multicast sockets."""
        self._stream_iter = None
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Push per-channel rates and gains to the E-Series amplifier."""
        if self._device is None:
            return
        from acquisition.compumedics.eseries.stream import ChannelConfig as ESeriesChannelConfig

        es_cfg = {
            c.channel_id: ESeriesChannelConfig(rate=c.sample_rate if c.enabled else 0)
            for c in channels
        }
        self._device.configure(es_cfg)

    def _start_hardware_stream(self) -> None:
        """Begin reading E-Series multicast sample blocks."""
        if self._device is None:
            raise DeviceConnectionError("E-Series device is not connected")
        self._stream_iter = self._device.stream()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Clear the active E-Series stream iterator."""
        self._stream_iter = None

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Toggle E-Series hardware impedance mode."""
        if self._device is None:
            raise DeviceConnectionError("E-Series device is not connected")
        self._device.impedance_mode(enable)

    def _measure_hardware_impedance(self, num_blocks: int, tone_hz: float) -> dict[int, float]:
        """Use the method of the amplifier; its negative codes stand for channels without a value."""
        if self._device is None:
            raise DeviceConnectionError("E-Series device is not connected")
        rate = max((c.sample_rate for c in self._configs), default=256)
        return {i: z if z >= 0 else math.nan for i, z in enumerate(self._device.measure_impedance(rate=rate))}

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one E-Series sample dict and wrap it as a :class:`SampleBlock`."""
        if self._stream_iter is None:
            self._start_hardware_stream()
        assert self._stream_iter is not None
        samples = next(self._stream_iter)
        active = [c for c in self._configs if c.enabled and c.sample_rate > 0]
        ch_data = {c.channel_id: list(samples.get(c.channel_id, ())) for c in active}
        max_rate = max((c.sample_rate for c in active), default=256)
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=max_rate,
            channels=ch_data,
        )
