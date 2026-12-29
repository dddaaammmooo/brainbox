"""A software SynAmps RT for tests and demos.

:class:`SimulatedAmp` implements the amplifier side of the protocol: vendor requests 0xAA/0xA9, the 512-byte command packets, a FIFO that must
be flushed, and a counter/sample/status word stream once a setup has been
received and the master amp has been told to START. :class:`SimulatedSystem`
models the sync cable: START on the first amp starts every amp that has a setup.

Signals are synthetic raw ADC counts: a 10 Hz sine per slot plus a slot-dependent
offset, a stimulus code every half second in the status word, and a 30 Hz tone
on electrodes whose impedance switch bits are set.
"""

import math
import threading
import time
from typing import Callable, Dict, List, Optional

from .constants import (ADC_UV_PER_LSB, EEPROM_ERASE_SIZE, EEPROM_IMAGE_SIZE, IMPEDANCE_RT,
                        IMPEDANCE_STD, IMPEDANCE_TONE_HZ, PRE_SETUP, FLUSH_BEGIN, VENDOR_INDEX,
                        ControlOp, VendorRequest)
from . import packets as P


def default_eeprom(port: int, rt_board: bool = True) -> P.EepromImage:
    """Return an EEPROM with plausible content."""
    desc = P.Description(fw_rev="21", analog_pn="8547", analog_sn=f"A{port:03d}", analog_rev="C1",
                         digital_pn="8548" if rt_board else "7720", digital_sn=f"D{port:03d}",
                         digital_rev="B2", led_pn="8549", led_sn=f"L{port:03d}", led_rev="A0")
    cal = [P.CalEntry(dc_offset=float(s % 7), dc_gain=1.0 + s * 1e-4, ac_offset=-float(s % 5),
                      ac_gain=1.0 - s * 1e-4) for s in range(70)]
    return P.EepromImage(description=desc, calibration=cal, ac_gain=2012.5, dc_gain=10.05)


class SimulatedSystem:
    """Shared acquisition sync between amps (the 'acquisition synchronization cable')."""

    def __init__(self):
        """Start without headboxes."""
        self.amps: List["SimulatedAmp"] = []
        self.lock = threading.RLock()

    def add(self, amp: "SimulatedAmp") -> "SimulatedAmp":
        """Add a headbox."""
        amp.system = self
        self.amps.append(amp)
        return amp

    def start_all(self) -> None:
        """Start all configured headboxes at the same moment."""
        with self.lock:
            t0 = time.monotonic()
            for a in self.amps:
                if a.setup is not None:
                    a._begin(t0)


class SimulatedAmp:
    """A headbox in software."""

    def __init__(self, port_number: int = 0, eeprom: Optional[P.EepromImage] = None,
                 rt_board: bool = True, pipes: int = 4, stale_fifo_bytes: int = 3 * 0x800 + 100,
                 realtime: bool = False):
        """Set up the state and the EEPROM."""
        self.port_number = port_number
        self.eeprom_raw = (eeprom or default_eeprom(port_number, rt_board)).pack()
        self.pipes = pipes
        self.realtime = realtime
        self.system: Optional[SimulatedSystem] = None
        self.packets: List[bytes] = []          # every 512-byte command received
        self.setup: Optional[P.SetupPacket] = None
        self.mask: bytes = bytes(20)            # last "16 04" mask
        self.tone_word: Optional[int] = None
        self.leds: Optional[bytes] = None
        self.waveform: List[int] = []
        self._wave_chunks: List[bytes] = []
        self.acquiring = False
        self.ring_enabled = False
        self.stream_param: Optional[int] = None
        self.pipe_resets = 0
        self.fifo = bytearray(bytes(range(256)) * (stale_fifo_bytes // 256 + 1))[:stale_fifo_bytes]
        self.impedances_kohm: Dict[int, float] = {}
        self.trigger: Callable[[int, int], int] = self._default_trigger
        self.signal: Callable[[int, int, int], int] = self._default_signal
        self.drop_point_at: Optional[int] = None   # skip one counter value (tests resync)
        self._ring = bytearray()
        self._next = 1
        self._t0 = 0.0
        self._lock = threading.RLock()

    # --- EP0 ----------------------------------------------------------------
    def vendor_in(self, request: int, value: int, index: int, length: int) -> bytes:
        """Answer a vendor request that reads."""
        if index != VENDOR_INDEX:
            return b""
        if request == VendorRequest.PORT_NUMBER:
            return bytes([self.port_number])[:length]
        if request == VendorRequest.EEPROM:
            return self.eeprom_raw[:min(length, EEPROM_IMAGE_SIZE)]
        return b""

    def vendor_out(self, request: int, value: int, index: int, data: bytes) -> int:
        """Carry out a vendor request that writes."""
        if request == VendorRequest.EEPROM and index == VENDOR_INDEX:
            if len(data) == EEPROM_ERASE_SIZE and not any(data):
                self.eeprom_raw = bytes(EEPROM_IMAGE_SIZE)
            else:
                self.eeprom_raw = bytes(data[:EEPROM_IMAGE_SIZE]).ljust(EEPROM_IMAGE_SIZE, b"\0")
            return len(data)
        return 0

    @property
    def eeprom(self) -> P.EepromImage:
        """Decoded EEPROM."""
        return P.EepromImage.unpack(self.eeprom_raw)

    # --- bulk OUT -------------------------------------------------------------
    def handle_packet(self, pkt: bytes) -> None:
        """Carry out one command packet."""
        with self._lock:
            self.packets.append(bytes(pkt))
            if pkt[0] == 4 and pkt[1] == 0 and pkt[3] == 0:
                op = pkt[2]
                if op == ControlOp.STOP:
                    self.acquiring = False
                    if self._wave_chunks:
                        self.waveform = P.unpack12(b"".join(self._wave_chunks))
                        self._wave_chunks = []
                elif op == ControlOp.START:
                    if self.system is not None:
                        self.system.start_all()
                    elif self.setup is not None:
                        self._begin(time.monotonic())
                elif op == ControlOp.LOAD_WAVEFORM:
                    self._wave_chunks = []
            elif pkt[:6] == PRE_SETUP:
                self.acquiring = False
                self.setup = None
            elif pkt[:6] == FLUSH_BEGIN:
                self.acquiring = False
            elif P.is_setup(pkt):
                self.setup = P.decode_setup(pkt)
                self.mask = bytes(20)
                self.acquiring = False
            elif pkt[0] == 0x16 and pkt[1] == 0x04:
                self.mask = bytes(pkt[2:22])
            elif pkt[0] == 0x0A and pkt[2] == 0x0D and pkt[5] == 0x0E:
                self.tone_word = (pkt[3] << 8) | pkt[6]
            elif pkt[0] == 0x0C and pkt[1] == 0x05:
                self.leds = bytes(pkt[2:12])
            elif P.is_waveform_chunk(pkt):
                self._wave_chunks.append(P.waveform_chunk_data(pkt))

    # --- bulk IN (FIFO flush) ---------------------------------------------------
    def bulk_read(self, size: int) -> bytes:
        """Return bytes from the FIFO."""
        with self._lock:
            out = bytes(self.fifo[:size])
            del self.fifo[:size]
            return out

    # --- stream ring --------------------------------------------------------------
    def _begin(self, t0: float) -> None:
        """Begin to produce samples at the given time."""
        self.acquiring = True
        self._next = 1
        self._ring = bytearray()
        self._t0 = t0

    def _tone_on(self, slot: int) -> bool:
        """Tell whether the impedance tone reaches an input."""
        if not any(self.mask):
            return False
        if slot < 64:
            return bool(self.mask[19 - slot // 4] & (3 << (2 * (slot % 4))))
        if slot < 68:
            return bool(self.mask[2] & (3 << (2 * (slot - 64))))
        return False

    def _default_trigger(self, n: int, rate: int) -> int:
        """Return the trigger code at sample ``n``."""
        half = max(1, rate // 2)
        return (n // half) % 255 + 1 if n % half < 10 else 0

    def _default_signal(self, slot: int, n: int, rate: int) -> int:
        """Return the signal of an input at sample ``n`` in counts."""
        return int(1000 * math.sin(2 * math.pi * 10 * n / rate + slot * 0.1)) + slot * 10

    def _tone_counts(self, slot: int) -> float:
        """Raw peak amplitude that the impedance formula maps back to impedances_kohm[slot]."""
        z = self.impedances_kohm.get(slot, 5.0)
        k, c = IMPEDANCE_RT if self.eeprom.description.is_rt_board else IMPEDANCE_STD
        a_uvpp = (z + c) * k / 10000.0
        res = ADC_UV_PER_LSB / self.eeprom.dc_gain
        return a_uvpp / 2.0 / res

    def _generate(self, count: int) -> None:
        """Produce samples."""
        s = self.setup
        rate = s.hardware_rate or 10000
        tones = {slot: self._tone_counts(slot) for slot in range(s.first_slot, s.end_slot) if self._tone_on(slot)}
        out = bytearray()
        for _ in range(count):
            n = self._next
            self._next += 1
            if self.drop_point_at is not None and n == self.drop_point_at:
                self.drop_point_at = None
                n = self._next
                self._next += 1
            samples = []
            for slot in range(s.first_slot, s.end_slot):
                v = self.signal(slot, n, rate)
                if slot in tones:
                    v = int(round(tones[slot] * math.sin(2 * math.pi * IMPEDANCE_TONE_HZ * n / rate)))
                samples.append(v)
            status = self.trigger(n, rate) if s.status_word else None
            out += P.encode_point(n, samples, status)
        self._ring += out

    def stream_available(self) -> int:
        """Return the number of bytes that are ready, in real time if wanted."""
        with self._lock:
            if self.acquiring and self.ring_enabled and self.setup is not None:
                rate = self.setup.hardware_rate or 10000
                if self.realtime:
                    due = int((time.monotonic() - self._t0) * rate) - (self._next - 1)
                    if due > 0:
                        self._generate(due)
                elif len(self._ring) < self.setup.words_per_point * 4 * rate * 2:
                    self._generate(max(1, rate // 10))   # grows on every poll, capped at 2 s
            return len(self._ring)

    def read_stream(self, size: int) -> bytes:
        """Return stream data."""
        with self._lock:
            out = bytes(self._ring[:size])
            del self._ring[:size]
            return out

    # --- helpers for tests -----------------------------------------------------------
    def control_ops(self) -> List[int]:
        """Control operations received so far."""
        return [p[2] for p in self.packets if p[0] == 4 and p[1] == 0 and p[3] == 0]


def simulated_system(headboxes: int = 1, **kw) -> SimulatedSystem:
    """Amps are created with descending port numbers so the device has to sort them."""
    sysm = SimulatedSystem()
    for i in range(headboxes):
        sysm.add(SimulatedAmp(port_number=headboxes - i, **kw))
    return sysm
