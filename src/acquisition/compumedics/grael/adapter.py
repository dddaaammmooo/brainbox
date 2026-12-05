"""Compumedics Grael PSG/EEG acquisition adapter."""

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


def _build_grael_capabilities(device_id: int) -> DeviceCapabilities:
    """Construct a :class:`DeviceCapabilities` descriptor from Grael channel metadata."""
    from acquisition.compumedics.grael.constants import CHANNELS as GRAEL_CHANNELS, DATA_RATES

    ch_map: dict[int, ChannelInfo] = {}
    items = GRAEL_CHANNELS.values() if isinstance(GRAEL_CHANNELS, dict) else GRAEL_CHANNELS
    for ch in items:
        ch_map[ch.id] = ChannelInfo(
            id=ch.id,
            name=ch.name,
            kind=ch.kind,
            unit=ch.unit,
            supported_rates=tuple(ch.rates),
            supports_impedance=(ch.kind in ("eeg", "bipolar")),
            ranges=tuple(ch.ranges),
        )
    return DeviceCapabilities(
        vendor="Compumedics",
        model="Grael",
        channels=ch_map,
        supported_rates=DATA_RATES,
        supports_impedance=True,
        blocks_per_second=BLOCKS_PER_SECOND,
        serial=str(device_id),
    )


class GraelAdapter(BaseAcquisitionDevice):
    """Vendor-agnostic adapter for Compumedics Grael PSG/EEG amplifiers."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        device_id: int = 1,
        control_port: int = 5705,
        stream_port: int = 5707,
        timeout: float = 6.0,
        resp_impedance: bool = False,
    ) -> None:
        """Configure connection parameters for a Compumedics Grael amplifier.

        Args:
            host: Amplifier IPv4 address or hostname.
            device_id: Numeric Grael device identifier.
            control_port: UDP control port (default ``5705``).
            stream_port: TCP sample stream port (default ``5707``).
            timeout: Command response timeout in seconds.
            resp_impedance: Whether to enable respiratory impedance channel mode.
        """
        super().__init__()
        self._host = host
        self._device_id = device_id
        self._control_port = control_port
        self._stream_port = stream_port
        self._timeout = timeout
        self._resp_impedance = resp_impedance
        self._caps = _build_grael_capabilities(device_id)
        self._device: Any = None
        self._stream: Any = None
        self._frame_iter: Any = None
        self._master_rate: int = 256
        self._seq: int = 0

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return the Grael :class:`DeviceCapabilities`."""
        return self._caps

    @property
    def raw_device(self) -> Any:
        """Return the underlying ``compumedics.grael.GraelDevice`` when connected."""
        return self._device

    def connect(self) -> None:
        """Open the Grael UDP control channel and verify connectivity via status poll."""
        from acquisition.compumedics.grael.device import GraelDevice

        try:
            self._device = GraelDevice(
                address=self._host,
                device_id=self._device_id,
                control_port=self._control_port,
                stream_port=self._stream_port,
                timeout=self._timeout,
            )
            self._device.status()
        except Exception as exc:
            self.disconnect()
            raise DeviceConnectionError(
                f"Failed to connect to Grael {self._device_id} at {self._host}: {exc}"
            ) from exc

    def disconnect(self) -> None:
        """Close the Grael stream and control sockets."""
        self._stop_hardware_stream()
        if self._device is not None:
            try:
                self._device.close()
            finally:
                self._device = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Select the master hardware rate and send the Grael ``Rate`` command."""
        from acquisition.compumedics.grael.constants import DATA_RATES

        max_rate = max((c.sample_rate for c in channels if c.enabled), default=256)
        self._master_rate = next((r for r in DATA_RATES if r >= max_rate), DATA_RATES[-1])
        if self._device is not None:
            self._device.set_data_rate(self._master_rate, resp_impedance=self._resp_impedance)

    def _start_hardware_stream(self) -> None:
        """Open the Grael TCP sample stream on port 5707."""
        if self._device is None:
            raise DeviceConnectionError("Grael device is not connected")
        self._stream = self._device.start(rate=self._master_rate, resp_impedance=self._resp_impedance)
        self._frame_iter = self._stream.frames()
        self._seq = 0

    def _stop_hardware_stream(self) -> None:
        """Close the active Grael TCP stream."""
        self._frame_iter = None
        if self._device is not None:
            self._device.stop()
        self._stream = None

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Upload DAC sine LUT and toggle Grael ``SWav`` impedance excitation."""
        if self._device is None:
            raise DeviceConnectionError("Grael device is not connected")
        if enable:
            self._device.impedance_signal(param=4)
        else:
            self._device.test_signal_off()

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Assemble one 1/16th-second :class:`SampleBlock` from Grael TCP frames."""
        if self._frame_iter is None:
            self._start_hardware_stream()
        assert self._frame_iter is not None
        frames_per_block = max(1, self._master_rate // BLOCKS_PER_SECOND)
        active = [c for c in self._configs if c.enabled and c.sample_rate > 0]
        collected: dict[int, list[float]] = {c.channel_id: [] for c in active}

        for _ in range(frames_per_block):
            frame = next(self._frame_iter)
            for cfg in active:
                collected[cfg.channel_id].append(frame.value(cfg.channel_id))

        ch_out: dict[int, list[float]] = {}
        for cfg in active:
            step = max(1, self._master_rate // cfg.sample_rate)
            ch_out[cfg.channel_id] = collected[cfg.channel_id][::step]

        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._master_rate,
            channels=ch_out,
        )


