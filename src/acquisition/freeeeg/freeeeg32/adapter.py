"""FreeEEG32 open-source 32-channel EEG acquisition adapter."""

from __future__ import annotations

import struct
import time
from typing import Any, Callable

import numpy as np

from ..._io import open_stream, read_exact
from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    SampleBlock,
)

# 5. FreeEEG32 (32-channel open-source ADS1299 binary protocol)
# ============================================================================

FREEEEG32_FRAME_SIZE: int = 99  # 0xA0 + counter(1B) + 32*3B ADS1299 + 0xC0
FREEEEG32_SCALE_V: float = 4.5 / 24.0 / float((1 << 23) - 1)


def decode_freeeeg32_frame(frame: bytes) -> tuple[int, np.ndarray]:
    """Decode one 99-byte FreeEEG32 frame into ``(counter, eeg_32ch_volts)``."""
    if len(frame) != FREEEEG32_FRAME_SIZE or frame[0] != 0xA0 or frame[98] != 0xC0:
        raise ValueError("Invalid FreeEEG32 99-byte frame")
    counter = frame[1]
    eeg = np.empty(32, dtype=np.float64)
    for ch in range(32):
        off = 2 + ch * 3
        val = (frame[off] << 16) | (frame[off + 1] << 8) | frame[off + 2]
        if val & 0x800000:
            val -= 0x1000000
        eeg[ch] = val * FREEEEG32_SCALE_V
    return int(counter), eeg


def encode_freeeeg32_frame(counter: int, eeg_32_volts: np.ndarray) -> bytes:
    """Encode 32 EEG values (Volts) into a 99-byte FreeEEG32 binary frame."""
    buf = bytearray(FREEEEG32_FRAME_SIZE)
    buf[0] = 0xA0
    buf[1] = counter & 0xFF
    for ch in range(32):
        raw = max(-0x800000, min(0x7FFFFF, int(round(float(eeg_32_volts[ch]) / FREEEEG32_SCALE_V))))
        if raw < 0:
            raw += 0x1000000
        off = 2 + ch * 3
        buf[off] = (raw >> 16) & 0xFF
        buf[off + 1] = (raw >> 8) & 0xFF
        buf[off + 2] = raw & 0xFF
    buf[98] = 0xC0
    return bytes(buf)


class FreeEEG32Adapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for FreeEEG32 open-source 32-channel EEG hardware."""

    def __init__(
        self,
        serial_port: str | None = None,
        tcp_host: str | None = None,
        tcp_port: int = 7004,
        sample_rate: int = 512,
        samples_per_block: int = 32,
        timeout_s: float = 2.0,
    ) -> None:
        """Configure a FreeEEG32 USB serial or TCP bridge adapter."""
        super().__init__()
        self._serial_port = serial_port
        self._tcp_host = tcp_host
        self._tcp_port = tcp_port
        self._sample_rate = sample_rate
        self._samples_per_block = samples_per_block
        self._timeout_s = timeout_s
        self._io: Any = None
        self._is_socket = False
        self._seq = 0
        self._caps = DeviceCapabilities(
            vendor="FreeEEG",
            model="FreeEEG32",
            channels={
                i: ChannelInfo(i, f"EEG{i + 1}", "eeg", "V", (250, 500, 512, 1000), supports_impedance=True)
                for i in range(32)
            },
            supported_rates=(250, 500, 512, 1000),
            supports_impedance=True,
            blocks_per_second=max(1, sample_rate // samples_per_block),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return FreeEEG32 :class:`DeviceCapabilities`."""
        return self._caps

    def connect(self) -> None:
        """Open the USB serial or TCP link to FreeEEG32."""
        self._io, self._is_socket = open_stream(
            self._serial_port, 115200, self._tcp_host, self._tcp_port, self._timeout_s, "FreeEEG32"
        )
        self._seq = 0

    def disconnect(self) -> None:
        """Close the FreeEEG32 stream."""
        self.stop_acquisition()
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """FreeEEG32 streams all 32 channels at its configured firmware rate."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read ``samples_per_block`` 99-byte FreeEEG32 frames into a :class:`SampleBlock`."""
        mat = np.zeros((32, self._samples_per_block), dtype=np.float64)
        for pt in range(self._samples_per_block):
            frame = read_exact(self._io, self._is_socket, FREEEEG32_FRAME_SIZE, "FreeEEG32")
            _, eeg = decode_freeeeg32_frame(frame)
            mat[:, pt] = eeg
        active = [c for c in self._configs if c.enabled]
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels={c.channel_id: mat[c.channel_id] for c in active if c.channel_id < 32},
        )
