"""Brain Products BrainVision Remote Data Access (RDA) TCP adapter.

Implements the publicly documented BrainVision Recorder RDA binary protocol over
TCP/IP (default port ``51234``) using only the Python standard library.

Wire format summary:
  * 24-byte header: 16-byte GUID (``8E455843-96C9-864C-AF4A-98BBF6C91450``) +
    ``uint32 nSize`` (total packet bytes including header) + ``uint32 nType``.
  * ``nType == 1`` (START): channel count, sampling interval (µs), per-channel
    resolutions (µV/bit), and null-terminated channel names.
  * ``nType == 2`` (DATA16) / ``nType == 4`` (DATA32): block number, point count,
    marker count, multiplexed samples, and marker structs.
  * ``nType == 3`` (STOP): end of recording stream.
"""

from __future__ import annotations

import socket
import struct
import time
from dataclasses import dataclass

import numpy as np

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    DeviceTimeoutError,
    SampleBlock,
    TriggerEvent,
)

RDA_DEFAULT_PORT: int = 51234
RDA_GUID: bytes = bytes.fromhex("8e45584396c9864caf4a98bbf6c91450")
RDA_HEADER_STRUCT = struct.Struct("<16sII")

RDA_TYPE_START: int = 1
RDA_TYPE_DATA16: int = 2
RDA_TYPE_STOP: int = 3
RDA_TYPE_DATA32: int = 4


@dataclass(frozen=True)
class RDAStartInfo:
    """Decoded BrainVision RDA START (``nType == 1``) metadata."""

    channel_count: int
    sampling_interval_us: float
    sample_rate_hz: int
    resolutions_uv: tuple[float, ...]
    channel_names: tuple[str, ...]


def encode_rda_start(
    channel_names: list[str],
    sample_rate_hz: int = 500,
    resolutions_uv: list[float] | None = None,
) -> bytes:
    """Encode a BrainVision RDA START packet (useful for simulators and tests)."""
    n_ch = len(channel_names)
    interval_us = 1_000_000.0 / float(sample_rate_hz)
    res = resolutions_uv if resolutions_uv is not None else [0.1] * n_ch
    body = bytearray(struct.pack("<Id", n_ch, interval_us))
    body += struct.pack(f"<{n_ch}d", *res)
    for name in channel_names:
        body += name.encode("latin-1", errors="replace") + b"\x00"
    total_size = RDA_HEADER_STRUCT.size + len(body)
    return RDA_HEADER_STRUCT.pack(RDA_GUID, total_size, RDA_TYPE_START) + bytes(body)


def parse_rda_start(body: bytes) -> RDAStartInfo:
    """Parse the payload of a BrainVision RDA START packet."""
    n_ch, interval_us = struct.unpack_from("<Id", body, 0)
    offset = 12
    resolutions = struct.unpack_from(f"<{n_ch}d", body, offset)
    offset += n_ch * 8
    raw_names = body[offset:].split(b"\x00")
    names = tuple(
        raw_names[i].decode("latin-1", errors="replace") if i < len(raw_names) and raw_names[i] else f"Ch{i + 1}"
        for i in range(n_ch)
    )
    rate_hz = max(1, int(round(1_000_000.0 / interval_us))) if interval_us > 0 else 500
    return RDAStartInfo(
        channel_count=n_ch,
        sampling_interval_us=interval_us,
        sample_rate_hz=rate_hz,
        resolutions_uv=tuple(float(r) for r in resolutions),
        channel_names=names,
    )


def encode_rda_data32(
    block_num: int,
    samples_ch_by_pt: np.ndarray,
    markers: list[tuple[int, int, str]] | None = None,
) -> bytes:
    """Encode a BrainVision RDA DATA32 (``nType == 4``) float32 packet."""
    arr = np.asarray(samples_ch_by_pt, dtype="<f4")
    n_ch, n_pts = arr.shape
    mk_list = markers or []
    body = bytearray(struct.pack("<III", block_num, n_pts, len(mk_list)))
    # RDA multiplexes samples as point-major: [pt0_ch0, pt0_ch1, ..., pt1_ch0, ...]
    body += arr.T.astype("<f4").tobytes()
    for pos, pts, desc in mk_list:
        desc_b = desc.encode("latin-1", errors="replace") + b"\x00"
        m_size = 16 + len(desc_b)
        body += struct.pack("<IIii", m_size, pos, pts, -1) + desc_b
    total_size = RDA_HEADER_STRUCT.size + len(body)
    return RDA_HEADER_STRUCT.pack(RDA_GUID, total_size, RDA_TYPE_DATA32) + bytes(body)


def parse_rda_data(
    body: bytes,
    n_channels: int,
    resolutions_uv: tuple[float, ...],
    is_float32: bool,
) -> tuple[int, np.ndarray, list[TriggerEvent]]:
    """Parse an RDA DATA16 or DATA32 payload into ``(block_num, samples[ch, pts], triggers)``."""
    block_num, n_points, n_markers = struct.unpack_from("<III", body, 0)
    offset = 12
    dtype = np.dtype("<f4") if is_float32 else np.dtype("<i2")
    n_bytes = n_points * n_channels * dtype.itemsize
    raw = np.frombuffer(body, dtype=dtype, count=n_points * n_channels, offset=offset)
    # Reshape to (n_channels, n_points) and convert from uV to Volts
    mat = raw.reshape(n_points, n_channels).T.astype(np.float64)
    scale = np.asarray(resolutions_uv[:n_channels], dtype=np.float64).reshape(-1, 1) * 1e-6
    mat *= scale
    offset += n_bytes

    triggers: list[TriggerEvent] = []
    for _ in range(n_markers):
        if offset + 16 > len(body):
            break
        m_size, pos, _pts, _ch = struct.unpack_from("<IIii", body, offset)
        desc = body[offset + 16 : offset + m_size].split(b"\x00", 1)[0].decode("latin-1", errors="replace")
        triggers.append(TriggerEvent(timestamp_ms=int(pos), value=1, label=desc))
        offset += max(16, m_size)

    return block_num, mat, triggers


class BrainVisionRDAAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for Brain Products amplifiers via BrainVision RDA TCP."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = RDA_DEFAULT_PORT,
        timeout_s: float = 5.0,
    ) -> None:
        """Configure a BrainVision RDA TCP client.

        Args:
            host: Host running BrainVision Recorder RDA server.
            port: RDA TCP port (default ``51234``).
            timeout_s: Socket connect and read timeout in seconds.
        """
        super().__init__()
        self._host = host
        self._port = port
        self._timeout_s = timeout_s
        self._sock: socket.socket | None = None
        self._start_info: RDAStartInfo | None = None
        self._caps = DeviceCapabilities(
            vendor="Brain Products",
            model="BrainVision-RDA",
            channels={},
            supported_rates=(500,),
            supports_impedance=False,
            blocks_per_second=20,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return capabilities populated from the RDA START packet."""
        return self._caps

    def _recv_exact(self, nbytes: int) -> bytes:
        """Read exactly ``nbytes`` from the TCP socket or raise on EOF/timeout."""
        if self._sock is None:
            raise DeviceConnectionError("BrainVision RDA socket is not connected")
        buf = bytearray()
        while len(buf) < nbytes:
            try:
                chunk = self._sock.recv(nbytes - len(buf))
            except socket.timeout as exc:
                raise DeviceTimeoutError("Timed out reading BrainVision RDA stream") from exc
            except OSError as exc:
                raise DeviceConnectionError(f"BrainVision RDA read failed: {exc}") from exc
            if not chunk:
                raise DeviceConnectionError("BrainVision RDA server closed connection")
            buf.extend(chunk)
        return bytes(buf)

    def _read_packet(self) -> tuple[int, bytes]:
        """Read and validate one framed RDA packet, returning ``(nType, body)``."""
        hdr = self._recv_exact(RDA_HEADER_STRUCT.size)
        guid, total_size, pkt_type = RDA_HEADER_STRUCT.unpack(hdr)
        if guid != RDA_GUID:
            raise DeviceConnectionError("Invalid BrainVision RDA packet GUID")
        body_len = max(0, total_size - RDA_HEADER_STRUCT.size)
        return pkt_type, self._recv_exact(body_len)

    def connect(self) -> None:
        """Connect to the RDA TCP server and read the initial START header packet."""
        try:
            sock = socket.create_connection((self._host, self._port), timeout=self._timeout_s)
            sock.settimeout(self._timeout_s)
            self._sock = sock
            pkt_type, body = self._read_packet()
            if pkt_type != RDA_TYPE_START:
                raise DeviceConnectionError(f"Expected RDA START packet (1), got {pkt_type}")
            info = parse_rda_start(body)
            self._start_info = info
            ch_map = {
                i: ChannelInfo(
                    id=i,
                    name=name,
                    kind="eeg",
                    unit="V",
                    supported_rates=(info.sample_rate_hz,),
                )
                for i, name in enumerate(info.channel_names)
            }
            self._caps = DeviceCapabilities(
                vendor="Brain Products",
                model="BrainVision-RDA",
                channels=ch_map,
                supported_rates=(info.sample_rate_hz,),
                supports_impedance=False,
                blocks_per_second=20,
            )
        except DeviceConnectionError:
            self.disconnect()
            raise
        except OSError as exc:
            self.disconnect()
            raise DeviceConnectionError(
                f"Failed to connect to BrainVision RDA at {self._host}:{self._port}: {exc}"
            ) from exc

    def disconnect(self) -> None:
        """Close the RDA TCP socket."""
        self._acquiring = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """RDA streams are configured server-side in BrainVision Recorder."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read the next RDA DATA16/DATA32 packet and return a :class:`SampleBlock`."""
        if self._sock is None or self._start_info is None:
            raise DeviceConnectionError("BrainVision RDA is not connected")
        self._sock.settimeout(timeout_s)
        while True:
            pkt_type, body = self._read_packet()
            if pkt_type in (RDA_TYPE_DATA16, RDA_TYPE_DATA32):
                block_num, mat, triggers = parse_rda_data(
                    body,
                    n_channels=self._start_info.channel_count,
                    resolutions_uv=self._start_info.resolutions_uv,
                    is_float32=(pkt_type == RDA_TYPE_DATA32),
                )
                active = [c for c in self._configs if c.enabled]
                ch_data = {c.channel_id: mat[c.channel_id] for c in active if c.channel_id < mat.shape[0]}
                return SampleBlock(
                    sequence=block_num,
                    timestamp_s=time.monotonic(),
                    sample_rate=self._start_info.sample_rate_hz,
                    channels=ch_data,
                    triggers=triggers,
                )
            if pkt_type == RDA_TYPE_STOP:
                raise DeviceConnectionError("BrainVision RDA stream ended (STOP packet)")
