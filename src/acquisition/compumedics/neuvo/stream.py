"""Neuvo TCP stream framing and sample decoding.

:class:`StreamParser` splits the device->host byte stream into messages with
the per-type size rules of the protocol. :class:`SampleDecoder` turns DATA
messages into calibrated :class:`Sample` frames, applies the sequence check
and merges the latest AUX values.
"""

import logging
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Sequence, Tuple

from .constants import (AUX_CHANNELS, CHANNELS_PER_AMP, FIXED_SIZES, HEADER_SIZE, MAX_AMPLIFIERS,
                        Message)
from . import packets as P

log = logging.getLogger(__name__)


class SequenceError(P.ProtocolError):
    """DATA counter jumped. Hosts should close and reopen the connection here
    unless the new counter is 1 or 2 (stream restart)."""


@dataclass
class StreamMessage:
    """One message from the amplifier."""
    type: int
    length: int
    payload: bytes


class StreamParser:
    """Incremental message splitter.

    The size of a DATA payload depends on the mode: raw packets are always
    ``words_per_packet * 4`` bytes (from INFO), compressed packets use the
    header length. INFO / SHORT_INFO update ``words_per_packet`` as they pass.
    Unknown types raise :class:`ProtocolError` (hosts should disconnect)."""

    def __init__(self, compressed: bool, words_per_packet: Optional[int] = None):
        """Start with an empty buffer."""
        self.compressed = compressed
        self.words_per_packet = words_per_packet
        self._buf = bytearray()

    def feed(self, data: bytes) -> List[StreamMessage]:
        """Accept received bytes and return the complete messages."""
        self._buf += data
        out = []
        while len(self._buf) >= HEADER_SIZE:
            mtype, length = P.unpack_header(self._buf)
            size = self._payload_size(mtype, length)
            if len(self._buf) < HEADER_SIZE + size:
                break
            payload = bytes(self._buf[HEADER_SIZE:HEADER_SIZE + size])
            del self._buf[:HEADER_SIZE + size]
            if mtype in (Message.INFO, Message.SHORT_INFO):
                self.words_per_packet = P.parse_short_info(payload[:20]).words_per_packet
            out.append(StreamMessage(mtype, length, payload))
        return out

    def _payload_size(self, mtype: int, length: int) -> int:
        """Return the size of the payload in bytes."""
        if mtype in FIXED_SIZES:
            return FIXED_SIZES[mtype]
        if mtype == Message.DATA:
            if self.compressed:
                return length
            if self.words_per_packet is None:
                raise P.ProtocolError("DATA before INFO")
            return self.words_per_packet * 4
        raise P.ProtocolError(f"unknown message type {mtype} (length {length})")

    @property
    def pending(self) -> int:
        """Number of bytes that wait for the rest of their message."""
        return len(self._buf)


@dataclass
class Sample:
    """One sample instant: ``n_amplifiers * 70`` calibrated amplifier
    channels followed by the 28 aux channels."""
    index: int                         # samples since start of this stream
    counter: int                       # device sample counter
    values: List[int]
    n_amplifiers: int
    volts_per_bit: Tuple[float, ...]   # per amplifier
    status: Tuple[int, ...] = ()       # raw status word per amplifier

    def _slot(self, channel_id: int) -> int:
        """Return the position of a channel in the sample."""
        amp_ch = MAX_AMPLIFIERS * CHANNELS_PER_AMP
        if channel_id >= amp_ch:
            return self.n_amplifiers * CHANNELS_PER_AMP + channel_id - amp_ch
        amp, ch = divmod(channel_id, CHANNELS_PER_AMP)
        if amp >= self.n_amplifiers:
            raise IndexError(f"channel {channel_id} is on amplifier {amp + 1}, which is not present")
        return amp * CHANNELS_PER_AMP + ch

    def value(self, channel_id: int) -> int:
        """Calibrated count for a channel number (0..307)."""
        return self.values[self._slot(channel_id)]

    def volts(self, channel_id: int) -> float:
        """Amplifier channels only: count x volts-per-bit of that amplifier."""
        if channel_id >= MAX_AMPLIFIERS * CHANNELS_PER_AMP:
            raise ValueError("aux channels have no volts-per-bit scaling (raw values only)")
        return self.value(channel_id) * self.volts_per_bit[channel_id // CHANNELS_PER_AMP]

    def amp(self, amplifier: int) -> List[int]:
        """Return the values of one amplifier."""
        return self.values[amplifier * CHANNELS_PER_AMP:(amplifier + 1) * CHANNELS_PER_AMP]

    @property
    def aux(self) -> List[int]:
        """Values of the auxiliary channels."""
        return self.values[self.n_amplifiers * CHANNELS_PER_AMP:]

    @property
    def trigger(self) -> int:
        """Trigger code."""
        return self.status[0] & 0xFF if self.status else 0

    @property
    def inputs(self) -> int:
        """Digital inputs."""
        return P.status_inputs(self.status[0]) if self.status else 0

    def buttons(self) -> List[int]:
        """Buttons of each amplifier."""
        return [P.status_button(s) for s in self.status]


class SampleDecoder:
    """Calibrates DATA packets and tracks the sample counter."""

    def __init__(self, info: P.DeviceInfo, compressed: bool,
                 descriptions: Optional[Sequence[P.AmplifierDescription]] = None,
                 strict: bool = True):
        """Prepare to decode a stream with the given description."""
        self.info = info
        self.compressed = compressed
        self.strict = strict
        self.descriptions = list(descriptions) if descriptions else None
        self._expected: Optional[int] = None
        self._index = 0
        self.gaps = 0
        self._aux: List[List[Optional[int]]] = [[None] * AUX_CHANNELS
                                                for _ in range(info.samples_per_packet)]

    @property
    def volts_per_bit(self) -> Tuple[float, ...]:
        """Per amplifier: from DESCRIPTIONS DCGain when known, else INFO."""
        n = self.info.n_amplifiers
        if self.descriptions:
            return tuple(d.volts_per_bit or self.info.volts_per_bit for d in self.descriptions[:n])
        return (self.info.volts_per_bit,) * n

    def set_descriptions(self, descriptions: Sequence[P.AmplifierDescription]) -> None:
        """Use the descriptions of the amplifiers for scaling."""
        self.descriptions = list(descriptions)

    def add_aux(self, payload: bytes) -> None:
        """Take auxiliary values into account from the next packet on."""
        for row, new in zip(self._aux, P.parse_aux(payload, self.info.samples_per_packet)):
            for i, v in enumerate(new):
                if v is not None:
                    row[i] = v

    def decode(self, payload: bytes) -> List[Sample]:
        """Return the samples of one packet."""
        n, ns = self.info.n_amplifiers, self.info.samples_per_packet
        pkt = (P.decode_compressed(payload, n, ns) if self.compressed else P.decode_raw(payload, n, ns))
        self._check_sequence(pkt)
        vpb = self.volts_per_bit
        gains, offsets = self.info.gains, self.info.offsets
        out = []
        for s in range(ns):
            vals: List[int] = []
            for a in range(n):
                g, o, r = gains[a], offsets[a], pkt.raw[a][s]
                vals.extend(int((r[c] - o[c]) * g[c]) for c in range(CHANNELS_PER_AMP))
            aux = [v if v is not None else 0 for v in self._aux[s]]
            aux[0] = P.trigger_word(pkt.status[0][s]) if n else 0
            vals.extend(aux)
            status = tuple(pkt.status[a][s] for a in range(n))
            out.append(Sample(self._index, pkt.counters[0][s] if n else 0, vals, n, vpb, status))
            self._index += 1
        return out

    def _check_sequence(self, pkt: P.RawPacket) -> None:
        """Check that no packet was lost."""
        # One expected counter, advanced by samples_per_packet each packet.
        counter = pkt.counters[0][0] if pkt.n_amplifiers else pkt.counter
        ns = self.info.samples_per_packet
        if self._expected is not None and counter != self._expected:
            if counter in (1, 2):
                log.info("stream restarted (counter %d)", counter)
            else:
                self.gaps += 1
                msg = f"DATA counter {counter}, expected {self._expected}"
                if self.strict:
                    self._expected = (counter + ns) & 0xFFFFFFFF
                    raise SequenceError(msg)
                log.warning(msg)
        self._expected = (counter + ns) & 0xFFFFFFFF


def iter_messages(parser: StreamParser, chunks) -> Iterator[StreamMessage]:
    """Yield the messages in a series of received chunks."""
    for chunk in chunks:
        yield from parser.feed(chunk)
