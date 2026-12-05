"""BioSemi ActiveTwo TCP streaming adapter (via ActiView TCP server).

Implements the documented BioSemi ActiView TCP/IP binary stream (default port
``778``): interleaved little-endian 24-bit (3-byte) or 32-bit (4-byte) signed
integer samples scaled by BioSemi's 31.25 nV/LSB (``0.03125e-6 V``) factor.
"""

from __future__ import annotations

import socket
import time

import numpy as np

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    DeviceTimeoutError,
    SampleBlock,
)

BIOSEMI_DEFAULT_PORT: int = 778
BIOSEMI_LSB_VOLTS: float = 0.03125e-6  # 31.25 nV per LSB (24-bit ActiveTwo)


def decode_biosemi_block(
    raw: bytes,
    n_channels: int,
    samples_per_block: int,
    bytes_per_sample: int = 3,
    lsb_volts: float = BIOSEMI_LSB_VOLTS,
) -> np.ndarray:
    """Decode an interleaved BioSemi ActiView TCP byte buffer into Volts ``(ch, pts)``.

    Args:
        raw: Raw TCP bytes of length ``n_channels * samples_per_block * bytes_per_sample``.
        n_channels: Number of streamed channels per sample.
        samples_per_block: Number of time points per TCP block.
        bytes_per_sample: ``3`` for standard 24-bit little-endian or ``4`` for 32-bit.
        lsb_volts: Conversion scale in Volts per integer count.

    Returns:
        Float64 array of shape ``(n_channels, samples_per_block)`` in Volts.
    """
    expected = n_channels * samples_per_block * bytes_per_sample
    if len(raw) < expected:
        raise DeviceConnectionError(f"Short BioSemi block: expected {expected} bytes, got {len(raw)}")

    if bytes_per_sample == 3:
        b = np.frombuffer(raw[:expected], dtype=np.uint8).reshape(-1, 3)
        # Sign-extend 24-bit little-endian integer into int32
        vals = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int32) << 16)
        )
        vals = np.where(vals >= 0x800000, vals - 0x1000000, vals)
    elif bytes_per_sample == 4:
        vals = np.frombuffer(raw[:expected], dtype="<i4")
    else:
        raise ValueError(f"bytes_per_sample must be 3 or 4, got {bytes_per_sample}")

    return vals.reshape(samples_per_block, n_channels).T.astype(np.float64) * lsb_volts


class BioSemiActiveTwoAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for BioSemi ActiveTwo via ActiView TCP server."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = BIOSEMI_DEFAULT_PORT,
        n_channels: int = 32,
        sample_rate: int = 512,
        samples_per_block: int = 32,
        bytes_per_sample: int = 3,
        channel_names: list[str] | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        """Configure a BioSemi ActiView TCP stream client."""
        super().__init__()
        self._host = host
        self._port = port
        self._n_channels = n_channels
        self._sample_rate = sample_rate
        self._samples_per_block = samples_per_block
        self._bytes_per_sample = bytes_per_sample
        self._timeout_s = timeout_s
        self._sock: socket.socket | None = None
        self._seq: int = 0

        names = channel_names or [f"A{i + 1}" for i in range(n_channels)]
        ch_map = {
            i: ChannelInfo(
                id=i,
                name=names[i] if i < len(names) else f"Ch{i + 1}",
                kind="eeg",
                unit="V",
                supported_rates=(sample_rate,),
            )
            for i in range(n_channels)
        }
        self._caps = DeviceCapabilities(
            vendor="BioSemi",
            model="ActiveTwo",
            channels=ch_map,
            supported_rates=(sample_rate,),
            supports_impedance=False,
            blocks_per_second=max(1, sample_rate // samples_per_block),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return BioSemi ActiveTwo :class:`DeviceCapabilities`."""
        return self._caps

    def connect(self) -> None:
        """Connect to the ActiView TCP server."""
        try:
            sock = socket.create_connection((self._host, self._port), timeout=self._timeout_s)
            sock.settimeout(self._timeout_s)
            self._sock = sock
            self._seq = 0
        except OSError as exc:
            self.disconnect()
            raise DeviceConnectionError(
                f"Failed to connect to BioSemi ActiView at {self._host}:{self._port}: {exc}"
            ) from exc

    def disconnect(self) -> None:
        """Close the ActiView TCP socket."""
        self._acquiring = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """BioSemi sample rate and channel subset are configured in ActiView."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one interleaved BioSemi TCP block and convert to Volts."""
        if self._sock is None:
            raise DeviceConnectionError("BioSemi ActiView socket is not connected")
        self._sock.settimeout(timeout_s)
        nbytes = self._n_channels * self._samples_per_block * self._bytes_per_sample
        buf = bytearray()
        while len(buf) < nbytes:
            try:
                chunk = self._sock.recv(nbytes - len(buf))
            except socket.timeout as exc:
                raise DeviceTimeoutError("Timed out reading BioSemi TCP stream") from exc
            except OSError as exc:
                raise DeviceConnectionError(f"BioSemi TCP read failed: {exc}") from exc
            if not chunk:
                raise DeviceConnectionError("BioSemi ActiView server closed connection")
            buf.extend(chunk)

        mat = decode_biosemi_block(
            bytes(buf),
            n_channels=self._n_channels,
            samples_per_block=self._samples_per_block,
            bytes_per_sample=self._bytes_per_sample,
        )
        active = [c for c in self._configs if c.enabled]
        ch_data = {c.channel_id: mat[c.channel_id] for c in active if c.channel_id < self._n_channels}
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels=ch_data,
        )
