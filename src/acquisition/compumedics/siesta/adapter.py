"""Compumedics Siesta wireless PSG/EEG acquisition adapter."""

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
)

BLOCKS_PER_SECOND: int = 16


class SiestaAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter for Compumedics Siesta wireless PSG/EEG devices."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        serial: int = 1,
        register_port: int = 9000,
        timeout: float = 5.0,
    ) -> None:
        """Configure connection parameters for a Compumedics Siesta unit."""
        super().__init__()
        self._host = host
        self._serial = serial
        self._register_port = register_port
        self._timeout = timeout
        self._device: Any = None
        self._stream_iter: Any = None
        self._seq: int = 0
        self._caps = DeviceCapabilities(
            vendor="Compumedics",
            model="Siesta",
            channels={},
            supported_rates=(128, 256, 512),
            supports_impedance=True,
            blocks_per_second=BLOCKS_PER_SECOND,
            serial=str(serial),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return the Siesta :class:`DeviceCapabilities` (populated after :meth:`connect`)."""
        return self._caps

    def connect(self) -> None:
        """Register with the Siesta device and populate capabilities from its montage."""
        from acquisition.compumedics.siesta.device import SiestaDevice

        try:
            dev = SiestaDevice(
                host=self._host,
                serial=self._serial,
                register_port=self._register_port,
                timeout=self._timeout,
            )
            dev.connect(read_montage=True)
            self._device = dev
            if dev.montage is not None:
                ch_map: dict[int, ChannelInfo] = {}
                for ch in dev.montage.channels:
                    ch_map[ch.input] = ChannelInfo(
                        id=ch.input,
                        name=ch.label or f"Ch{ch.input}",
                        kind="eeg",
                        unit="V",
                        supported_rates=(ch.rate,) if ch.rate else (256,),
                        supports_impedance=True,
                    )
                self._caps = DeviceCapabilities(
                    vendor="Compumedics",
                    model="Siesta",
                    channels=ch_map,
                    supported_rates=(128, 256, 512),
                    supports_impedance=True,
                    blocks_per_second=BLOCKS_PER_SECOND,
                    serial=str(self._serial),
                )
        except Exception as exc:
            self.disconnect()
            raise DeviceConnectionError(
                f"Failed to connect to Siesta {self._serial} at {self._host}: {exc}"
            ) from exc

    def disconnect(self) -> None:
        """Stop streaming and close the Siesta link."""
        self._stream_iter = None
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Siesta acquires according to its on-device montage loaded during connect."""

    def _start_hardware_stream(self) -> None:
        """Start the Siesta UDP data stream."""
        if self._device is None:
            raise DeviceConnectionError("Siesta device is not connected")
        self._stream_iter = self._device.stream()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Clear the active Siesta stream iterator."""
        self._stream_iter = None

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one Siesta stream frame and wrap it as a :class:`SampleBlock`."""
        if self._stream_iter is None:
            self._start_hardware_stream()
        assert self._stream_iter is not None
        frame = next(self._stream_iter)
        active = [c for c in self._configs if c.enabled and c.sample_rate > 0]
        ch_data = {c.channel_id: list(frame.values(c.channel_id)) for c in active}
        max_rate = max((c.sample_rate for c in active), default=256)
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=max_rate,
            channels=ch_data,
        )


