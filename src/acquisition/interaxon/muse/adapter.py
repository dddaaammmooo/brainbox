"""Interaxon Muse 2 / Muse S BLE EEG acquisition adapter."""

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

# 4. Interaxon Muse 2 / Muse S (20-byte BLE 12-bit packed EEG packet)
# ============================================================================

MUSE_PACKET_SIZE: int = 20
MUSE_LSB_VOLTS: float = 0.48828125e-6  # 0.48828125 uV per 12-bit count


def decode_muse_eeg_packet(packet: bytes) -> tuple[int, np.ndarray]:
    """Decode one 20-byte Muse BLE EEG GATT notification into ``(pkt_index, 12_samples_volts)``."""
    if len(packet) != MUSE_PACKET_SIZE:
        raise ValueError(f"Muse EEG packet must be 20 bytes, got {len(packet)}")
    pkt_idx = struct.unpack_from(">H", packet, 0)[0]
    samples = np.empty(12, dtype=np.float64)
    for i in range(6):
        b0, b1, b2 = packet[2 + i * 3], packet[3 + i * 3], packet[4 + i * 3]
        s0 = (b0 << 4) | (b1 >> 4)
        s1 = ((b1 & 0x0F) << 8) | b2
        samples[2 * i] = (s0 - 2048) * MUSE_LSB_VOLTS
        samples[2 * i + 1] = (s1 - 2048) * MUSE_LSB_VOLTS
    return int(pkt_idx), samples


def encode_muse_eeg_packet(pkt_idx: int, samples_12_volts: np.ndarray) -> bytes:
    """Encode 12 EEG samples (Volts) into a 20-byte Muse BLE packet."""
    buf = bytearray(MUSE_PACKET_SIZE)
    struct.pack_into(">H", buf, 0, pkt_idx & 0xFFFF)
    counts = np.clip(np.round(samples_12_volts / MUSE_LSB_VOLTS) + 2048, 0, 4095).astype(int)
    for i in range(6):
        s0, s1 = int(counts[2 * i]), int(counts[2 * i + 1])
        buf[2 + i * 3] = (s0 >> 4) & 0xFF
        buf[3 + i * 3] = ((s0 & 0x0F) << 4) | ((s1 >> 8) & 0x0F)
        buf[4 + i * 3] = s1 & 0xFF
    return bytes(buf)


class MuseAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for Interaxon Muse 2 / Muse S (4-ch EEG @ 256 Hz)."""

    def __init__(
        self,
        address: str = "",
        packet_source: Callable[[], dict[int, bytes]] | None = None,
    ) -> None:
        """Configure a Muse BLE adapter.

        Args:
            address: BLE MAC address or UUID (used with optional ``bleak``).
            packet_source: Optional injectable callable returning ``{ch_id: 20B_packet}``
                for hardware-free testing or external BLE bridges.
        """
        super().__init__()
        self._address = address
        self._packet_source = packet_source
        self._connected = False
        self._seq = 0
        names = ("TP9", "AF7", "AF8", "TP10")
        self._caps = DeviceCapabilities(
            vendor="Interaxon",
            model="Muse-2/S",
            channels={i: ChannelInfo(i, name, "eeg", "V", (256,)) for i, name in enumerate(names)},
            supported_rates=(256,),
            supports_impedance=False,
            blocks_per_second=21,
            serial=address,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return Muse :class:`DeviceCapabilities`."""
        return self._caps

    def connect(self) -> None:
        """Verify BLE backend or injectable packet source is available."""
        if self._packet_source is None:
            try:
                import bleak  # noqa: F401  # type: ignore[import-not-found]
            except ImportError as exc:
                raise DeviceConnectionError(
                    "bleak is required for live Muse BLE connections (pip install bleak)"
                ) from exc
        self._connected = True
        self._seq = 0

    def disconnect(self) -> None:
        """Disconnect from the Muse headset."""
        self.stop_acquisition()
        self._connected = False

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Muse streams at a fixed 256 Hz across its 4 EEG electrodes."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Decode one 12-sample Muse BLE packet per active EEG channel."""
        if not self._connected or self._packet_source is None:
            raise DeviceConnectionError("Muse packet_source is not active")
        raw_map = self._packet_source()
        ch_data: dict[int, np.ndarray] = {}
        for cfg in self._configs:
            if cfg.enabled and cfg.channel_id in raw_map:
                _, samples = decode_muse_eeg_packet(raw_map[cfg.channel_id])
                ch_data[cfg.channel_id] = samples
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=256,
            channels=ch_data,
        )


# ============================================================================
