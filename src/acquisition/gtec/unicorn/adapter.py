"""g.tec Unicorn Hybrid Black acquisition adapter."""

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

# 1. g.tec Unicorn Hybrid Black (45-byte binary frame, 8 ch @ 250 Hz)
# ============================================================================

UNICORN_FRAME_SIZE: int = 45
UNICORN_SCALE_V: float = (4_500_000.0 / 50_331_642.0) * 1e-6  # Volts per LSB


def decode_unicorn_frame(frame: bytes) -> tuple[int, np.ndarray, int]:
    """Decode one 45-byte g.tec Unicorn Hybrid Black binary frame.

    Returns:
        Tuple of ``(counter, eeg_8ch_volts, battery_pct)``.
    """
    if len(frame) != UNICORN_FRAME_SIZE or frame[0:2] != b"\xC0\x00" or frame[43:45] != b"\x0D\x0A":
        raise ValueError("Invalid g.tec Unicorn 45-byte frame framing")
    battery = (frame[2] & 0x0F) * 10
    eeg = np.empty(8, dtype=np.float64)
    for ch in range(8):
        off = 3 + ch * 3
        val = (frame[off] << 16) | (frame[off + 1] << 8) | frame[off + 2]
        if val & 0x800000:
            val -= 0x1000000
        eeg[ch] = val * UNICORN_SCALE_V
    counter = struct.unpack_from("<I", frame, 39)[0]
    return int(counter), eeg, battery


def encode_unicorn_frame(counter: int, eeg_volts: np.ndarray, battery_pct: int = 100) -> bytes:
    """Encode 8 EEG channel values (Volts) into a 45-byte Unicorn frame."""
    buf = bytearray(UNICORN_FRAME_SIZE)
    buf[0:2] = b"\xC0\x00"
    buf[2] = min(10, max(0, battery_pct // 10))
    for ch in range(8):
        raw = max(-0x800000, min(0x7FFFFF, int(round(float(eeg_volts[ch]) / UNICORN_SCALE_V))))
        if raw < 0:
            raw += 0x1000000
        off = 3 + ch * 3
        buf[off] = (raw >> 16) & 0xFF
        buf[off + 1] = (raw >> 8) & 0xFF
        buf[off + 2] = raw & 0xFF
    struct.pack_into("<I", buf, 39, counter & 0xFFFFFFFF)
    buf[43:45] = b"\x0D\x0A"
    return bytes(buf)


class UnicornAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for the g.tec Unicorn Hybrid Black (8 ch @ 250 Hz)."""

    def __init__(
        self,
        serial_port: str | None = None,
        tcp_host: str | None = None,
        tcp_port: int = 7001,
        samples_per_block: int = 25,
        timeout_s: float = 2.0,
    ) -> None:
        """Configure a g.tec Unicorn Hybrid Black serial/TCP adapter."""
        super().__init__()
        self._serial_port = serial_port
        self._tcp_host = tcp_host
        self._tcp_port = tcp_port
        self._samples_per_block = samples_per_block
        self._timeout_s = timeout_s
        self._io: Any = None
        self._is_socket = False
        self._seq = 0
        names = ("Fz", "C3", "Cz", "C4", "Pz", "PO7", "Oz", "PO8")
        self._caps = DeviceCapabilities(
            vendor="g.tec",
            model="Unicorn-Hybrid-Black",
            channels={
                i: ChannelInfo(i, name, "eeg", "V", (250,), supports_impedance=False)
                for i, name in enumerate(names)
            },
            supported_rates=(250,),
            supports_impedance=False,
            blocks_per_second=max(1, 250 // samples_per_block),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return Unicorn Hybrid Black :class:`DeviceCapabilities`."""
        return self._caps

    def connect(self) -> None:
        """Open the serial-over-Bluetooth or TCP stream to the Unicorn headset."""
        self._io, self._is_socket = open_stream(
            self._serial_port, 115200, self._tcp_host, self._tcp_port, self._timeout_s, "Unicorn"
        )
        self._seq = 0

    def disconnect(self) -> None:
        """Close the Unicorn stream."""
        self.stop_acquisition()
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Unicorn streams at a fixed 250 Hz across all 8 EEG channels."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read ``samples_per_block`` 45-byte Unicorn frames into a :class:`SampleBlock`."""
        mat = np.zeros((8, self._samples_per_block), dtype=np.float64)
        for pt in range(self._samples_per_block):
            frame = read_exact(self._io, self._is_socket, UNICORN_FRAME_SIZE, "Unicorn")
            _, eeg, _ = decode_unicorn_frame(frame)
            mat[:, pt] = eeg
        active = [c for c in self._configs if c.enabled]
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=250,
            channels={c.channel_id: mat[c.channel_id] for c in active if c.channel_id < 8},
        )


# ============================================================================
