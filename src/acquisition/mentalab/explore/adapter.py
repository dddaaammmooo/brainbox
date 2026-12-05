"""Mentalab Explore acquisition adapter."""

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

# 3. Mentalab Explore (Fletcher-tailed 24-bit ExG packet protocol)
# ============================================================================

EXPLORE_TAIL: bytes = b"\xAF\xBE\xAD\xDE"
EXPLORE_SCALE_V: float = (2.4 / (6.0 * ((1 << 23) - 1)))


def decode_explore_packet(packet: bytes, n_channels: int = 8) -> tuple[int, np.ndarray]:
    """Decode one Mentalab Explore ExG packet into ``(timestamp_ms, samples[ch, pts])``."""
    if len(packet) < 12 or packet[-4:] != EXPLORE_TAIL:
        raise ValueError("Invalid Mentalab Explore packet tail (expected 0xAFBEADDE)")
    _pid, _cnt, payload_len, ts_ms = struct.unpack_from("<BBHI", packet, 0)
    payload = packet[8 : 8 + payload_len - 8]
    sample_bytes = (n_channels + 1) * 3  # status(3B) + n_channels * 3B
    n_pts = len(payload) // sample_bytes
    mat = np.zeros((n_channels, n_pts), dtype=np.float64)
    for pt in range(n_pts):
        base = pt * sample_bytes + 3  # skip 24-bit status word
        for ch in range(n_channels):
            off = base + ch * 3
            val = payload[off] | (payload[off + 1] << 8) | (payload[off + 2] << 16)
            if val & 0x800000:
                val -= 0x1000000
            mat[ch, pt] = val * EXPLORE_SCALE_V
    return int(ts_ms), mat


def encode_explore_packet(ts_ms: int, samples_ch_by_pt: np.ndarray, pid: int = 146) -> bytes:
    """Encode ``(n_channels, n_points)`` Volts array into a Mentalab Explore packet."""
    n_ch, n_pts = samples_ch_by_pt.shape
    payload = bytearray()
    for pt in range(n_pts):
        payload += b"\x00\x00\x00"  # 24-bit status
        for ch in range(n_ch):
            raw = max(-0x800000, min(0x7FFFFF, int(round(float(samples_ch_by_pt[ch, pt]) / EXPLORE_SCALE_V))))
            if raw < 0:
                raw += 0x1000000
            payload += bytes((raw & 0xFF, (raw >> 8) & 0xFF, (raw >> 16) & 0xFF))
    total_len = len(payload) + 8
    hdr = struct.pack("<BBHI", pid, 0, total_len, ts_ms & 0xFFFFFFFF)
    return hdr + bytes(payload) + EXPLORE_TAIL


class MentalabExploreAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for Mentalab Explore (4/8/32-channel ExG)."""

    def __init__(
        self,
        serial_port: str | None = None,
        tcp_host: str | None = None,
        tcp_port: int = 7003,
        n_channels: int = 8,
        sample_rate: int = 250,
        timeout_s: float = 2.0,
    ) -> None:
        """Configure a Mentalab Explore Bluetooth serial / TCP adapter."""
        super().__init__()
        self._serial_port = serial_port
        self._tcp_host = tcp_host
        self._tcp_port = tcp_port
        self._n_channels = n_channels
        self._sample_rate = sample_rate
        self._timeout_s = timeout_s
        self._io: Any = None
        self._is_socket = False
        self._seq = 0
        self._caps = DeviceCapabilities(
            vendor="Mentalab",
            model=f"Explore-{n_channels}ch",
            channels={
                i: ChannelInfo(i, f"ExG{i + 1}", "eeg", "V", (250, 500, 1000), supports_impedance=True)
                for i in range(n_channels)
            },
            supported_rates=(250, 500, 1000),
            supports_impedance=True,
            blocks_per_second=16,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return Mentalab Explore :class:`DeviceCapabilities`."""
        return self._caps

    def connect(self) -> None:
        """Open the serial/TCP link to Mentalab Explore."""
        self._io, self._is_socket = open_stream(
            self._serial_port, 115200, self._tcp_host, self._tcp_port, self._timeout_s, "Mentalab Explore"
        )
        self._seq = 0

    def disconnect(self) -> None:
        """Close the Mentalab Explore link."""
        self.stop_acquisition()
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Sampling rate is configured via Mentalab device settings."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one Explore packet framed by header length and 0xAFBEADDE tail."""
        hdr = read_exact(self._io, self._is_socket, 8, "Mentalab Explore")
        _, _, payload_len, _ = struct.unpack_from("<BBHI", hdr, 0)
        rest = read_exact(self._io, self._is_socket, max(4, payload_len - 4), "Mentalab Explore")
        ts_ms, mat = decode_explore_packet(hdr + rest, n_channels=self._n_channels)
        active = [c for c in self._configs if c.enabled]
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=ts_ms / 1000.0,
            sample_rate=self._sample_rate,
            channels={c.channel_id: mat[c.channel_id] for c in active if c.channel_id < self._n_channels},
        )


# ============================================================================
