"""Siesta data-stream reassembly.

Each data datagram is 256 little-endian u16 words plus a u16 packet sequence
number. The words form one continuous stream of frames::

    0x005A, counter_lo, counter_hi, <words_per_frame sample words>

``counter`` (u32, low word first) increments by one per frame. Sample words are signed 16-bit and appear in the order given
by :meth:`Montage.sample_order`.

Packet handling (recommended host behaviour):

* duplicate sequence number -> dropped;
* gap of 1..19 packets -> each missing packet is replaced by 256 zero words so
  frame alignment survives;
* gap of more than 19 packets, a bad frame header, or a frame counter jump ->
  "total resync": packets are buffered and searched for two headers one frame
  apart with consecutive counters.
"""

import logging
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .constants import (DATA_WORDS, FRAME_HEADER_WORDS, FRAME_SYNC, MAX_LOST_PACKETS,
                        RESYNC_BUFFER_WORDS)
from .montage import Montage
from . import packets as P

log = logging.getLogger(__name__)


def _s16(w: int) -> int:
    """Convert a 16-bit word to a signed number."""
    return w - 0x10000 if w & 0x8000 else w


@dataclass
class Frame:
    """One frame (likely one second, with group rates in Hz)."""
    counter: int
    raw: Dict[int, List[int]]                 # input number -> signed samples
    filled: int = 0                           # words that were zero-filled for lost packets
    converters: Dict[int, object] = field(default_factory=dict, repr=False)

    def values(self, input_no: int) -> List[float]:
        """Return the samples of one input in physical units."""
        conv = self.converters.get(input_no)
        data = self.raw.get(input_no, [])
        return [conv(v) for v in data] if conv else [float(v) for v in data]


def encode_frames(montage: Montage, frames: Sequence[Tuple[int, Dict[int, Sequence[int]]]]) -> List[int]:
    """Inverse of the decoder, used by the simulator: (counter, {input: raw
    samples}) -> flat word list."""
    order = montage.sample_order()
    out: List[int] = []
    for counter, samples in frames:
        out += [FRAME_SYNC, counter & 0xFFFF, (counter >> 16) & 0xFFFF]
        out += [samples[inp][idx] & 0xFFFF for inp, idx in order]
    return out


class FrameDecoder:
    """Finds the frames in the data packets and unpacks their samples."""

    def __init__(self, montage: Montage):
        """Work out the layout of a frame from the montage."""
        self.montage = montage
        self.order = montage.sample_order()
        self.n = len(self.order)
        self.frame_words = self.n + FRAME_HEADER_WORDS
        self.converters = montage.converters()
        self.last_seq: Optional[int] = None
        self.in_sync = False
        self.lost_packets = 0
        self.duplicates = 0
        self.resyncs = 0
        self._buf: List[int] = []          # resync buffer (unsigned words)
        self._reset_frame()
        self._counter = -1

    # --- frame assembly -------------------------------------------------
    def _reset_frame(self) -> None:
        """Begin a new frame."""
        self._hdr: List[int] = []
        self._pos = 0
        self._filled = 0
        self._raw: Dict[int, List[int]] = {inp: [] for inp, _ in self.order}

    def _total_resync(self, why: str) -> None:
        """Give up the current position and search for the next frame."""
        log.debug("total resync: %s", why)
        self.resyncs += 1
        self.in_sync = False
        self.last_seq = 0xFFFF
        self._buf = []
        self._reset_frame()

    def _push(self, words: Sequence[int], out: List[Frame], fill: bool = False) -> bool:
        """Feed words through the frame state machine; returns False if the
        stream lost sync."""
        for w in words:
            if len(self._hdr) < FRAME_HEADER_WORDS:
                self._hdr.append(w)
                if len(self._hdr) == FRAME_HEADER_WORDS:
                    if fill:                      # lost packet: assume a header, bump the counter
                        self._counter += 1
                        continue
                    counter = self._hdr[1] | (self._hdr[2] << 16)
                    if self._hdr[0] != FRAME_SYNC or counter != (self._counter + 1) & 0xFFFFFFFF:
                        self._total_resync(f"header {self._hdr} after counter {self._counter}")
                        return False
                    self._counter = counter
                continue
            inp, _ = self.order[self._pos]
            self._raw[inp].append(0 if fill else _s16(w))
            if fill:
                self._filled += 1
            self._pos += 1
            if self._pos == self.n:
                out.append(Frame(self._counter, self._raw, self._filled, self.converters))
                self._reset_frame()
        return True

    def _try_sync(self, out: List[Frame]) -> None:
        """Search the buffer for the start of a frame."""
        b, L = self._buf, self.frame_words
        for i in range(0, len(b) - L - 1):
            if b[i] == FRAME_SYNC and b[i + L] == FRAME_SYNC and (b[i + 1] + 1) & 0xFFFF == b[i + L + 1]:
                self.in_sync = True
                self._counter = ((b[i + 1] | (b[i + 2] << 16)) - 1) & 0xFFFFFFFF
                self._reset_frame()
                rest, self._buf = b[i:], []
                self._push(rest, out)
                return
        if len(b) > RESYNC_BUFFER_WORDS:
            self._buf = b[-L - 1:]

    # --- packet entry point ---------------------------------------------
    def feed(self, data: bytes) -> List[Frame]:
        """Accept a data packet and return the complete frames."""
        words, seq = P.parse_data_packet(data)
        return self.feed_words(words, seq)

    def feed_words(self, words: Sequence[int], seq: int) -> List[Frame]:
        """Accept the words of a data packet and return the complete frames."""
        out: List[Frame] = []
        if self.n == 0:
            return out
        last = self.last_seq
        if not self.in_sync:
            if last is not None and seq == last:
                self.duplicates += 1
                return out
            if last is not None and seq != (last + 1) & 0xFFFF:
                self._buf = []                  # discontinuity while out of sync
            self.last_seq = seq
            self._buf.extend(words)
            self._try_sync(out)
            return out
        if seq == last:
            self.duplicates += 1
            return out
        if seq != (last + 1) & 0xFFFF:
            gap = (seq - last - 1) & 0xFFFF
            if gap > MAX_LOST_PACKETS:
                self._total_resync(f"{gap} packets lost")
                return out
            self.lost_packets += gap
            for _ in range(gap):
                if not self._push([0] * DATA_WORDS, out, fill=True):
                    return out
        self.last_seq = seq
        self._push(words, out)
        return out
