"""A software NuAmps behind the :class:`UsbTransport` interface, for tests and demos.

It answers the host packets as a real amplifier does (READ_INFO probe and chunks,
START/STOP) and, while started, produces one type-0x04 packet per sample. Time is
virtual: every ``bulk_read`` advances the stream by ``samples_per_read`` samples, so tests
run instantly and deterministically. Signals are defined per *logical* channel and placed
on the wire through the model's channel map and the inverse of the info-block calibration.

Normal mode: channel n (1-based) carries a 10 Hz sine of ``5 * n`` uV on a ``100 * n`` uV
offset. Impedance mode (ANALOG_MODE C9 xx): a 30 Hz sine whose peak-to-peak matches
``impedances`` through the impedance model in device.compute_impedances, with
R0 = min(impedances).
"""

import collections
import math
from typing import Deque, Dict, List, Optional, Sequence, Tuple

from . import packets as P
from .constants import (IMPEDANCE_DRIVE_V, IMPEDANCE_FREQ_HZ, IMPEDANCE_SERIES_MOHM, INFO_BLOCK_SIZE,
                        NUM_CHANNELS, SAMPLE_RATE, UV_PER_LSB, AnalogMode, Cmd, Model, Rx, channel_map)
from .transport import UsbTransport


class NuAmpsSimulator(UsbTransport):
    """An amplifier in software behind the USB interface."""

    def __init__(self, model: int = Model.NUAMPS, serial: int = 1234, production: int = 12 * 15 + 4,
                 hardware: int = 3, firmware: int = 0x41,
                 offsets: Optional[Sequence[int]] = None, references: Optional[Sequence[int]] = None,
                 samples_per_read: int = 20, transfer_size: int = 512, max_packet_size: int = 64):
        """Set up the state and the calibration."""
        self.model = int(model)
        self.hardware = hardware
        self.firmware = firmware
        if offsets is None:   # small per-channel offsets/gain errors to exercise calibration
            offsets = [((i * 37) % 61) - 30 for i in range(NUM_CHANNELS)]
        if references is None:
            references = [100000 + ((i * 53) % 101) * 10 for i in range(NUM_CHANNELS)]
        self.block = P.build_info_block(model, serial, production, offsets, references)
        self.cal = P.parse_calibration(self.block)
        self.gains = self.cal.gains
        self.samples_per_read = samples_per_read
        self.transfer_size = transfer_size
        self.max_packet_size = max_packet_size
        self.map = channel_map(self.model)

        self.streaming = False
        self.rate_code: Optional[int] = None
        self.trigger_mode: Optional[int] = None
        self.analog = (0x80, 0x80)
        self.lcd = b""
        self.commands: List[Tuple[int, bytes]] = []    # (type, payload) received, for tests
        self.sample_index = 0
        self.impedances = [5000.0 + 1000.0 * i for i in range(NUM_CHANNELS)]   # Ohm, logical order
        self.sync = 0                                   # SYNC1/2 bits currently asserted
        self.drop: set = set()                          # sample indices whose packet is lost
        self.invalid: Dict[int, set] = {}               # sample index -> logical channels flagged invalid
        self.pending_errors = 0                         # error packets to emit on the next read
        self._triggers: Dict[int, List[bytes]] = collections.defaultdict(list)
        self._parser = P.PacketParser(from_device=False)
        self._out = bytearray()
        self.closed = False

    # --- test hooks ------------------------------------------------------------
    def schedule_stim(self, index: int, code: int, release_after: int = 10, response_nibble: int = 0xF) -> None:
        """Stim code at sample *index*, released (code 0) *release_after* samples later."""
        self._triggers[index].append(P.stim_bytes(code, response_nibble))
        self._triggers[index + release_after].append(P.stim_bytes(0, 0xF))

    def schedule_trigger_bytes(self, index: int, data: bytes) -> None:
        """Send bytes of the trigger port along with a sample."""
        self._triggers[index].append(bytes(data))

    @property
    def impedance_mode(self) -> bool:
        """Whether the test current is on."""
        return self.analog[0] == 0xC9

    # --- signal model ------------------------------------------------------------
    def logical_uv(self, ch: int, n: int) -> float:
        """Return the signal of a channel at sample ``n`` in microvolts."""
        t = n / SAMPLE_RATE
        if self.impedance_mode:
            mode = self.analog[1] & 0x7F
            k = IMPEDANCE_SERIES_MOHM / IMPEDANCE_DRIVE_V.get(mode, 9.0)
            r0 = min(self.impedances)
            pp = (self.impedances[ch] + NUM_CHANNELS * r0) / k          # inverse of Z = k * U_pp
            return 0.5 * pp * math.sin(2 * math.pi * IMPEDANCE_FREQ_HZ * t)
        return 100.0 * (ch + 1) + 5.0 * (ch + 1) * math.sin(2 * math.pi * 10.0 * t)

    def raw_for(self, wire: int, uv: float) -> int:
        """Return the raw number that calibrates to the given microvolts."""
        counts = uv / UV_PER_LSB
        g = self.gains[wire]
        adc = int(round(counts / g)) + self.cal.offsets[wire] if g else 0
        return P.make_raw24(adc)

    def sample_packet(self, n: int) -> bytes:
        """Build the packet with sample ``n``."""
        raw = [0] * NUM_CHANNELS
        bad = self.invalid.get(n, set())
        for ch in range(NUM_CHANNELS):
            w = self.map[ch]
            raw[w] = self.raw_for(w, self.logical_uv(ch, n)) | (1 if ch in bad else 0)
        status = 0xFF & ~((0x40 if self.sync & 1 else 0) | (0x10 if self.sync & 2 else 0))
        return P.encode_sample_packet(raw, status, n & 0xFF)

    # --- UsbTransport ------------------------------------------------------------
    def bulk_write(self, data: bytes, timeout_ms: int = 1000) -> int:
        """Receive commands."""
        for pkt in self._parser.feed(bytes(data)):
            self._handle(pkt)
        return len(data)

    def _handle(self, pkt: P.Packet) -> None:
        """Carry out one command."""
        self.commands.append((pkt.type, pkt.payload))
        t, p = pkt.type, pkt.payload
        if t == Cmd.STOP:
            self.streaming = False
        elif t == Cmd.START:
            self.streaming = True
            self.sample_index = 0
        elif t == Cmd.SET_RATE:
            self.rate_code = p[0]
        elif t == Cmd.SET_TRIGGER_MODE:
            self.trigger_mode = p[0]
        elif t == Cmd.ANALOG_MODE:
            self.analog = (p[0], p[1])
        elif t == Cmd.LCD_TEXT:
            self.lcd = bytes(p)
        elif t == Cmd.READ_INFO:
            off, cnt = p[0], p[1]
            if off == 0 and cnt == 0:
                self._out += P.encode_info_reply(self.hardware, self.firmware)
            else:
                self._out += P.encode_info_reply(off, cnt, self.block[off:off + cnt])

    def _generate(self) -> None:
        """Produce the next packets of the stream."""
        for _ in range(self.pending_errors):
            self._out += P.build_packet(Rx.ERROR, b"\x01")
        self.pending_errors = 0
        for _ in range(self.samples_per_read if self.streaming else 0):
            n = self.sample_index
            if n not in self.drop:
                self._out += self.sample_packet(n)
            for data in self._triggers.pop(n, []):
                if self.trigger_mode == 3:
                    self._out += P.encode_trigger_packet(data, n & 0xFF)
            self.sample_index += 1

    def bulk_read(self, size: int, timeout_ms: int = 100) -> bytes:
        """Return what the device has sent."""
        if not self._out and (self.streaming or self.pending_errors):
            self._generate()
        n = min(size, self.transfer_size, len(self._out))
        data = bytes(self._out[:n])
        del self._out[:n]
        return data

    def close(self) -> None:
        """Remember that the connection was closed."""
        self.closed = True

    @property
    def lcd_text(self) -> str:
        """Text on the display."""
        inv = {v: k for k, v in enumerate(P.LCD_CHARMAP) if 0x21 <= k < 0x7F and v != 0x20}
        return "".join(chr(inv.get(b, 0x20)) for b in self.lcd).strip()
