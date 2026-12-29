"""A software E-Series for tests and demos.

Implements the device side of the protocol: periodic announcements
(first u16 = device id), a command listener, and once START arrives a
512 packet/s sample stream with an incrementing u16 sequence number.

Signals (counts, before scaling): 10 Hz sine on every analog word, a square
wave instead while the calibration signal is on, a 30 Hz sine with an
amplitude proportional to the simulated impedance in impedance mode,
pulse 62 bpm / SpO2 97 % in words 77/78.

Everything beyond "first u16 of the announcement" and the sample-word
layout is invented; the real announcement payload is unknown.
"""

import logging
import math
import socket
import threading
import time
from typing import List, Optional, Set

from .constants import (FIRST_ANALOG_WORD, LAST_ANALOG_WORD, MASTER_RATE, PACKET_WORDS, Command)
from . import packets as P
from .transport import Endpoints, open_receiver, open_sender

log = logging.getLogger(__name__)


class ESeriesSimulator:
    """A device in software that announces itself, obeys commands, and sends samples."""

    def __init__(self, device_id: int = 7, endpoints: Endpoints = Endpoints(),
                 announce_interval: float = 0.5, amplitude: int = 1000):
        """Set up the state; :meth:`start` opens the sockets."""
        self.device_id = device_id
        self.endpoints = endpoints
        self.announce_interval = announce_interval
        self.amplitude = amplitude
        self.commands: List[P.CommandPacket] = []   # log for tests
        self.streaming = False
        self.cal_on = False
        self.impedance_on = False
        self.photic_period = 0
        self.leds = 0
        self.gains = {}
        self.impedance_counts = {ch: 100 * (ch + 1) for ch in range(32)}  # p-p counts per input
        self.drop_seqs: Set[int] = set()            # sequence numbers never sent (gap tests)
        self.pause_after: Optional[int] = None      # stop sending after this many packets
        self.seq = 0
        self.sent = 0
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []

    # --- lifecycle --------------------------------------------------------
    def start(self) -> "ESeriesSimulator":
        """Open the sockets and start the background threads."""
        self._tx = open_sender(self.endpoints.interface, self.endpoints.ttl)
        self._rx = open_receiver(self.endpoints.command, self.endpoints.interface, rcvbuf=0)
        self._rx.settimeout(0.1)
        for fn in (self._announce_loop, self._command_loop, self._stream_loop):
            t = threading.Thread(target=fn, daemon=True, name=f"eseries-sim-{fn.__name__}")
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        """Stop the threads and close the sockets."""
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        self._rx.close()
        self._tx.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.start()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.stop()

    # --- loops ------------------------------------------------------------
    def _announce_loop(self) -> None:
        """Send announcements at regular intervals."""
        pkt = P.build_announcement(self.device_id, b"E-Series SIM".ljust(14, b"\0"))
        while not self._stop.is_set():
            try:
                self._tx.sendto(pkt, self.endpoints.announce)
            except OSError as exc:
                log.debug("announce failed: %s", exc)
            self._stop.wait(self.announce_interval)

    def _command_loop(self) -> None:
        """Receive commands and carry them out."""
        while not self._stop.is_set():
            try:
                data, src = self._rx.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                c = P.parse_command(data)
            except P.ProtocolError:
                continue
            if c.device_id != self.device_id:
                continue
            self.commands.append(c)
            log.debug("sim <- %s p1=%d p2=0x%04X", c.name, c.p1, c.p2)
            if c.command == Command.START:
                self.streaming = True
            elif c.command == Command.SET_GAIN:
                self.gains[c.p1] = c.p2
            elif c.command == Command.CAL_SIGNAL:
                self.cal_on = c.p1 != 0
            elif c.command == Command.IMPEDANCE_MODE:
                self.impedance_on = c.p1 != 0
            elif c.command == Command.PHOTIC:
                self.photic_period = c.p1
            elif c.command == Command.ELECTRODE_LEDS:
                shift = 16 * (c.p1 & 1)
                self.leds = (self.leds & ~(0xFFFF << shift)) | (c.p2 << shift)

    def sample_words(self, n: int) -> List[int]:
        """Words for absolute sample index ``n`` (also used by tests)."""
        t = n / MASTER_RATE
        if self.cal_on:
            v = self.amplitude if (n // (MASTER_RATE // 2)) % 2 == 0 else -self.amplitude
            analog = [v] * (LAST_ANALOG_WORD - FIRST_ANALOG_WORD + 1)
        elif self.impedance_on:
            s = math.sin(2 * math.pi * 30 * t)
            analog = [int(round(self.impedance_counts.get(i, 0) / 2 * s))
                      for i in range(LAST_ANALOG_WORD - FIRST_ANALOG_WORD + 1)]
        else:
            v = int(round(self.amplitude * math.sin(2 * math.pi * 10 * t)))
            analog = [v] * (LAST_ANALOG_WORD - FIRST_ANALOG_WORD + 1)
        w77, w78 = P.encode_oximeter(62, 97)
        words = [0] * PACKET_WORDS
        words[0] = self.device_id
        words[1] = n & 0xFFFF
        words[FIRST_ANALOG_WORD:LAST_ANALOG_WORD + 1] = analog
        words[77], words[78] = w77, w78
        return words

    def _stream_loop(self) -> None:
        """Send sample packets in real time while streaming is on."""
        t0 = None
        n = 0
        while not self._stop.is_set():
            if not self.streaming:
                self._stop.wait(0.01)
                continue
            if t0 is None:
                t0 = time.monotonic()
            due = int((time.monotonic() - t0) * MASTER_RATE)
            dest = self.endpoints.data_for(self.device_id)
            while n < due:
                if self.pause_after is not None and self.sent >= self.pause_after:
                    n = due
                    break
                words = self.sample_words(n)
                if (n & 0xFFFF) not in self.drop_seqs:
                    try:
                        self._tx.sendto(P.encode_sample_packet(words), dest)
                        self.sent += 1
                    except OSError as exc:
                        log.debug("send failed: %s", exc)
                n += 1
            self.seq = n & 0xFFFF
            self._stop.wait(0.005)
