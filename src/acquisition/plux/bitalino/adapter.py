"""PLUX BITalino acquisition adapter."""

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

# 2. PLUX BITalino (8-byte CRC4-checked 6-ch analog + 4-bit digital frame)
# ============================================================================

BITALINO_FRAME_SIZE: int = 8
SUPPLY_V: float = 3.3
#: Gains of the EMG, ECG, and EEG sensors from the data sheets of the BITalino (r)evolution. The other
#: inputs stay in counts, because their meaning depends on the sensor that is plugged in.
SENSOR_GAINS: dict[int, float] = {0: 1009.0, 1: 1100.0, 3: 41782.0}


def _bitalino_crc4(frame: bytes) -> int:
    """Compute BITalino 4-bit CRC over an 8-byte frame (excluding low nibble of byte 7)."""
    crc = 0
    for idx, b in enumerate(frame):
        val = (b & 0xF0) if idx == len(frame) - 1 else b
        for bit in range(7, -1, -1):
            crc <<= 1
            if crc & 0x10:
                crc ^= 0x03
            crc ^= (val >> bit) & 1
    return crc & 0x0F


def decode_bitalino_frame(frame: bytes) -> tuple[int, np.ndarray, int]:
    """Decode an 8-byte BITalino frame into ``(seq_4bit, analog_6ch, digital_4bit)``."""
    if len(frame) != BITALINO_FRAME_SIZE:
        raise ValueError(f"BITalino frame must be 8 bytes, got {len(frame)}")
    expected_crc = frame[7] & 0x0F
    if _bitalino_crc4(frame) != expected_crc:
        raise ValueError("BITalino CRC4 checksum mismatch")
    seq = (frame[7] >> 4) & 0x0F
    digital = (frame[6] >> 4) & 0x0F
    a1 = ((frame[6] & 0x0F) << 6) | (frame[5] >> 2)
    a2 = ((frame[5] & 0x03) << 8) | frame[4]
    a3 = (frame[3] << 2) | (frame[2] >> 6)
    a4 = ((frame[2] & 0x3F) << 4) | (frame[1] >> 4)
    a5 = ((frame[1] & 0x0F) << 2) | (frame[0] >> 6)
    a6 = frame[0] & 0x3F
    return seq, np.array([a1, a2, a3, a4, a5, a6], dtype=np.float64), digital


def encode_bitalino_frame(seq: int, analog_6ch: tuple[int, int, int, int, int, int], digital: int = 0) -> bytes:
    """Encode 6 BITalino analog channels (A1-A4 10-bit, A5-A6 6-bit) with CRC4."""
    a1, a2, a3, a4, a5, a6 = analog_6ch
    buf = bytearray(8)
    buf[0] = ((a5 & 0x03) << 6) | (a6 & 0x3F)
    buf[1] = ((a4 & 0x0F) << 4) | ((a5 >> 2) & 0x0F)
    buf[2] = ((a3 & 0x03) << 6) | ((a4 >> 4) & 0x3F)
    buf[3] = (a3 >> 2) & 0xFF
    buf[4] = a2 & 0xFF
    buf[5] = ((a1 & 0x3F) << 2) | ((a2 >> 8) & 0x03)
    buf[6] = ((digital & 0x0F) << 4) | ((a1 >> 6) & 0x0F)
    buf[7] = (seq & 0x0F) << 4
    buf[7] |= _bitalino_crc4(bytes(buf))
    return bytes(buf)


class BITalinoAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for PLUX BITalino (6 analog ExG/PSG channels)."""

    def __init__(
        self,
        serial_port: str | None = None,
        tcp_host: str | None = None,
        tcp_port: int = 7002,
        sample_rate: int = 100,
        samples_per_block: int = 10,
        timeout_s: float = 2.0,
    ) -> None:
        """Configure a PLUX BITalino adapter over Bluetooth serial or TCP bridge."""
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
        ch_specs = (
            (0, "EMG", "emg"), (1, "ECG", "ecg"), (2, "EDA", "dc"),
            (3, "EEG", "eeg"), (4, "Airflow", "respiratory"), (5, "Pulse", "oximetry"),
        )
        self._caps = DeviceCapabilities(
            vendor="PLUX",
            model="BITalino",
            channels={
                cid: ChannelInfo(cid, name, kind, "V" if cid in SENSOR_GAINS else "raw", (1, 10, 100, 1000))
                for cid, name, kind in ch_specs
            },
            supported_rates=(1, 10, 100, 1000),
            supports_impedance=False,
            blocks_per_second=max(1, sample_rate // samples_per_block),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return BITalino :class:`DeviceCapabilities`."""
        return self._caps

    def _open_hardware(self) -> None:
        """Open the Bluetooth serial or TCP bridge to BITalino."""
        self._io, self._is_socket = open_stream(
            self._serial_port, 115200, self._tcp_host, self._tcp_port, self._timeout_s, "BITalino"
        )
        self._seq = 0

    def _close_hardware(self) -> None:
        """Close the BITalino connection."""
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """BITalino channel mask is applied at acquisition start."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read ``samples_per_block`` 8-byte BITalino frames."""
        mat = np.zeros((6, self._samples_per_block), dtype=np.float64)
        for pt in range(self._samples_per_block):
            frame = read_exact(self._io, self._is_socket, BITALINO_FRAME_SIZE, "BITalino")
            _, vals, _ = decode_bitalino_frame(frame)
            mat[:, pt] = vals
        for channel, gain in SENSOR_GAINS.items():
            mat[channel] = (mat[channel] / 1024 - 0.5) * SUPPLY_V / gain
        active = [c for c in self._configs if c.enabled]
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels={c.channel_id: mat[c.channel_id] for c in active if c.channel_id < 6},
        )


# ============================================================================
