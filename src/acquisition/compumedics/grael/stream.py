"""TCP sample stream (port 5707): 264-byte frames, one per master-rate tick.

Frame (66 little-endian words):
    w0       0xFFFFFFFF sync
    w1       sequence number, +1 per frame
    w2..w57  float32 channels 0..55
    w58      int32 status (meaning unknown)
    w59..w62 int32 channels 56..59 (SpO2, Pulse, Ox Status, Pleth)
    w63..w65 not used by the host
"""

import logging
import socket
import struct
import time
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence

from .constants import (CHANNELS, FRAME_SIZE, FRAME_SYNC, NUM_FLOAT_CHANNELS, NUM_HW_CHANNELS,
                        STATUS_WORD, STREAM_IDLE_TIMEOUT_S, STREAM_PORT)

log = logging.getLogger(__name__)

SYNC_BYTES = struct.pack("<I", FRAME_SYNC)
_FLOATS = struct.Struct(f"<{NUM_FLOAT_CHANNELS}f")
_TAIL = struct.Struct("<i4i")


@dataclass
class Frame:
    """One sample of all channels."""
    seq: int
    floats: tuple        # channels 0..55
    status: int          # word 58
    ints: tuple          # channels 56..59
    raw: bytes

    @classmethod
    def decode(cls, raw: bytes) -> "Frame":
        """Decode the bytes of one frame."""
        seq, = struct.unpack_from("<I", raw, 4)
        floats = _FLOATS.unpack_from(raw, 8)
        status, *ints = _TAIL.unpack_from(raw, STATUS_WORD * 4)
        return cls(seq, floats, status, tuple(ints), raw)

    def value(self, channel_id: int) -> float:
        """Return the value of one channel."""
        if channel_id < NUM_FLOAT_CHANNELS:
            return self.floats[channel_id]
        if channel_id < NUM_HW_CHANNELS:
            return float(self.ints[channel_id - NUM_FLOAT_CHANNELS])
        raise IndexError(channel_id)

    def as_dict(self, channel_ids: Optional[Sequence[int]] = None) -> Dict[str, float]:
        """Return the values by channel name."""
        ids = range(NUM_HW_CHANNELS) if channel_ids is None else channel_ids
        return {CHANNELS[i].name: self.value(i) for i in ids}


def encode_frame(seq: int, floats: Sequence[float], status: int = 1,
                 ints: Sequence[int] = (0, 0, 0, 0)) -> bytes:
    """Inverse of Frame.decode (used by the simulator and tests)."""
    body = struct.pack("<II", FRAME_SYNC, seq & 0xFFFFFFFF) + _FLOATS.pack(*floats)
    body += _TAIL.pack(status, *ints)
    return body.ljust(FRAME_SIZE, b"\0")


class FrameParser:
    """Incremental parser. A frame is accepted only when it starts with the
    sync word and the *next* frame also starts with sync and seq+1, so each
    frame is released one frame late."""

    def __init__(self):
        """Start with an empty buffer."""
        self._buf = bytearray()
        self.discarded_bytes = 0

    def feed(self, data: bytes) -> List[Frame]:
        """Accept received bytes and return the complete frames, skipping damaged data."""
        self._buf += data
        out: List[Frame] = []
        while True:
            start = self._buf.find(SYNC_BYTES)
            if start < 0:
                keep = len(SYNC_BYTES) - 1
                self.discarded_bytes += max(0, len(self._buf) - keep)
                del self._buf[:-keep or None]
                return out
            if start:
                self.discarded_bytes += start
                del self._buf[:start]
            if len(self._buf) < FRAME_SIZE + 8:
                return out
            seq, = struct.unpack_from("<I", self._buf, 4)
            nsync, nseq = struct.unpack_from("<II", self._buf, FRAME_SIZE)
            if nsync == FRAME_SYNC and nseq == (seq + 1) & 0xFFFFFFFF:
                out.append(Frame.decode(bytes(self._buf[:FRAME_SIZE])))
                del self._buf[:FRAME_SIZE]
            else:
                # false sync or corrupted frame: skip this sync word and rescan
                self.discarded_bytes += 4
                del self._buf[:4]


class StreamClient:
    """Connects to the device's TCP data port and yields frames, tracking gaps."""

    def __init__(self, address: str, port: int = STREAM_PORT,
                 idle_timeout: float = STREAM_IDLE_TIMEOUT_S):
        """Remember the address; :meth:`connect` opens the connection."""
        self.address = address
        self.port = port
        self.idle_timeout = idle_timeout
        self.parser = FrameParser()
        self.frames_received = 0
        self.frames_missing = 0
        self._last_seq: Optional[int] = None
        self._sock: Optional[socket.socket] = None

    def connect(self) -> None:
        """Connect to the device."""
        self._sock = socket.create_connection((self.address, self.port), timeout=self.idle_timeout)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)

    def frames(self, duration: Optional[float] = None) -> Iterator[Frame]:
        """Yield frames for ``duration`` seconds, or until the stream ends."""
        if self._sock is None:
            self.connect()
        end = None if duration is None else time.monotonic() + duration
        while end is None or time.monotonic() < end:
            try:
                data = self._sock.recv(65536)
            except socket.timeout:
                raise TimeoutError(f"no stream data for {self.idle_timeout} s") from None
            if not data:
                return
            for fr in self.parser.feed(data):
                if self._last_seq is not None:
                    gap = (fr.seq - self._last_seq - 1) & 0xFFFFFFFF
                    if gap:
                        self.frames_missing += gap
                        log.warning("stream gap: %d frame(s) missing before seq %d", gap, fr.seq)
                self._last_seq = fr.seq
                self.frames_received += 1
                yield fr

    def close(self) -> None:
        """Close the connection."""
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._sock.close()
            self._sock = None
