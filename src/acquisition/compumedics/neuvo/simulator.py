"""A software Neuvo for tests and demos.

Device side of the protocol: accept one TCP client on
the control port, push INFO immediately, answer GET_DESCRIPTIONS and
TIME_SYNC, stream DATA (raw or compressed) and AUX while acquiring, refuse a
second client, and multicast/unicast 0xa8-byte beacons while applying
received network/option records.

Signals: 10 Hz, 50 uV sine on EEG channels (phase shifted per channel), a
1 mV square on BP channels, trigger pulses (value 1, 10 samples) every 1000 samples, SpO2 97 %, HR 62.
In impedance mode the EEG amplitude encodes a channel-dependent impedance.
"""

import logging
import math
import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

from .constants import (BEACON_GROUP, BEACON_PORT, CHANNELS_PER_AMP, CONFIG_PORT, CONTROL_PORT,
                        MAX_AMPLIFIERS, VPB_NUMERATOR_UV, BeaconCommand, Command, Message)
from . import packets as P

log = logging.getLogger(__name__)


class NeuvoSimulator:
    """An amplifier in software with beacons, commands, and a sample stream."""

    def __init__(self, bind: str = "127.0.0.1", port: int = CONTROL_PORT, n_amplifiers: int = 1,
                 samples_per_packet: int = 20, compressed: bool = True, default_rate: int = 10000,
                 serial: int = 31337, name: str = "Sim Neuvo",
                 beacon_target: Optional[Tuple[str, int]] = None, config_port: Optional[int] = None,
                 beacon_interval: float = 0.5, realtime: bool = True):
        """Set up the state; :meth:`start` opens the sockets."""
        if not 0 <= n_amplifiers <= MAX_AMPLIFIERS:
            raise ValueError("n_amplifiers must be 0..4")
        self.bind = bind
        self.port = port
        self.compressed = compressed
        self.default_rate = default_rate
        self.realtime = realtime
        self.dc_gain = 1.0
        vpb = VPB_NUMERATOR_UV / self.dc_gain / 1e6
        self.info = P.DeviceInfo(n_amplifiers, vpb, n_amplifiers * samples_per_packet * 72, 0,
                                 samples_per_packet)
        self.descriptions = [P.AmplifierDescription("12", "8540", f"{serial % 100000:05d}"[:4], "A",
                                                    "8548" if a % 2 else "8541", f"D{a:03d}", "B",
                                                    "8542", f"L{a:03d}", "C", 1.0, self.dc_gain)
                             for a in range(n_amplifiers)]
        self.beacon = P.Beacon(0, 0, serial, 0, bind if bind != "0.0.0.0" else "127.0.0.1",
                               "255.255.255.0", "0.0.0.0", name, 0, 0x110, 0)
        self.beacon_target = beacon_target
        self.config_port = config_port
        self.beacon_interval = beacon_interval
        self.commands: List[Tuple[int, Tuple[int, ...]]] = []
        self.config_records: List[P.Beacon] = []
        self.rate: Optional[int] = None
        self.acquiring = False
        self.impedance_mode = False
        self.cal_signal = False
        self.drop_packet_after: Optional[int] = None   # tests: skip one DATA packet
        self.clients = 0
        self._counter = 1
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._client: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._tx_dead = False

    # --- lifecycle --------------------------------------------------------
    def start(self) -> "NeuvoSimulator":
        """Open the sockets and start the background threads."""
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.bind, self.port))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(2)
        self._srv.settimeout(0.2)
        self._spawn(self._accept_loop)
        if self.beacon_target:
            self._spawn(self._beacon_loop)
        if self.config_port is not None:
            self._cfg = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._cfg.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._cfg.bind(("", self.config_port))
            self.config_port = self._cfg.getsockname()[1]
            self._cfg.settimeout(0.2)
            self._spawn(self._config_loop)
        return self

    def stop(self) -> None:
        """Stop the threads and close the sockets."""
        self._stop.set()
        for t in self._threads:
            t.join(2)
        for s in (getattr(self, "_srv", None), getattr(self, "_cfg", None), self._client):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self.start()

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.stop()

    def _spawn(self, fn, *args):
        """Run a function in a background thread."""
        t = threading.Thread(target=fn, args=args, daemon=True)
        t.start()
        self._threads.append(t)

    # --- TCP --------------------------------------------------------------
    def _accept_loop(self):
        """Accept one client at a time and turn others away."""
        while not self._stop.is_set():
            try:
                conn, peer = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if self._client is not None:
                # The real unit refuses (WSAECONNREFUSED); we can only hang up.
                log.info("rejecting second client %s", peer)
                conn.close()
                continue
            self.clients += 1
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._client = conn
            self._spawn(self._client_loop, conn)

    def _send(self, conn: socket.socket, msg_type: int, payload: bytes) -> None:
        """Send one message, unless the client has gone."""
        if self._tx_dead:
            return
        with self._send_lock:
            try:
                conn.sendall(P.build_message(msg_type, payload))
            except OSError as exc:
                # keep reading so commands already in flight are still recorded
                log.debug("send failed: %s", exc)
                self._tx_dead = True

    def _client_loop(self, conn: socket.socket):
        """Carry out commands and send samples until the client leaves."""
        conn.settimeout(0.05)
        buf = bytearray()
        self._tx_dead = False
        try:
            self._send(conn, Message.INFO, self.info.encode())
            next_packet = time.monotonic()
            npkt = 0
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                except socket.timeout:
                    pass
                while len(buf) >= 8:
                    cmd, n = P.unpack_header(buf)
                    if len(buf) < 8 + 4 * n:
                        break
                    _, words = P.parse_command(bytes(buf[:8 + 4 * n]))
                    del buf[:8 + 4 * n]
                    self._handle(conn, cmd, words)
                    if self.acquiring and npkt == 0:
                        next_packet = time.monotonic()
                if self.acquiring and self.info.n_amplifiers:
                    period = self.info.samples_per_packet / float(self.rate or self.default_rate)
                    burst = 0
                    while time.monotonic() >= next_packet and burst < 20:
                        self._send_data(conn, npkt)
                        npkt += 1
                        burst += 1
                        next_packet = next_packet + period if self.realtime else time.monotonic()
                else:
                    npkt = 0
        except OSError as exc:
            log.debug("client loop ended: %s", exc)
        finally:
            self.acquiring = False
            try:
                conn.close()
            except OSError:
                pass
            self._client = None

    def _handle(self, conn, cmd: int, words: Tuple[int, ...]) -> None:
        """Carry out one command."""
        self.commands.append((cmd, words))
        arg = words[0] if words else 0
        if cmd == Command.ACQUIRE:
            self._set_acquire(bool(arg), self.default_rate)
        elif cmd == Command.ACQUIRE_AT_RATE:
            self._set_acquire(arg != 0, arg or None)
        elif cmd == Command.GET_DESCRIPTIONS:
            self._send(conn, Message.DESCRIPTIONS, P.encode_descriptions(self.descriptions))
        elif cmd == Command.IMPEDANCE:
            self.impedance_mode = bool(arg)
        elif cmd == Command.CAL_SIGNAL:
            self.cal_signal = bool(arg)
        elif cmd == Command.TIME_SYNC:
            dev_ns = int(self._counter * 1e9 / float(self.rate or self.default_rate))
            self._send(conn, Message.TIME_SYNC, P.TimeSyncReply(arg, 0, dev_ns).encode())
        else:
            log.debug("command %d %s recorded", cmd, words)

    def wait_for_command(self, cmd: int, words: Optional[Tuple[int, ...]] = None, count: int = 1,
                         timeout: float = 3.0) -> bool:
        """Tests: block until ``count`` matching commands have been received."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if sum(1 for c, w in self.commands if c == cmd and (words is None or w == words)) >= count:
                return True
            time.sleep(0.02)
        return False

    def _set_acquire(self, on: bool, rate: Optional[int]) -> None:
        """Start or stop the stream."""
        if on and not self.acquiring:
            self._counter = 1
        self.acquiring = on
        self.rate = rate if on else None

    # --- signal generation ------------------------------------------------
    def channel_value(self, amp: int, ch: int, n: int) -> int:
        """Calibrated count of channel ``ch`` of amplifier ``amp`` at sample ``n``."""
        rate = float(self.rate or self.default_rate)
        vpb = self.info.volts_per_bit
        if ch < 64:
            if self.impedance_mode:
                p2p_uv = self.impedance_p2p_uv(amp, ch)
                amp_uv = p2p_uv / 2.0
                return int(round(amp_uv * 1e-6 / vpb * (1 if (n // 5) % 2 else -1)))
            uv = 50.0 * math.sin(2 * math.pi * 10.0 * n / rate + ch * 0.1 + amp)
            if self.cal_signal:
                uv = 100.0 if (n * 4 // int(rate)) % 2 else -100.0
            return int(uv * 1e-6 / vpb)
        if ch < 68:
            return int((1000e-6 if (n * 2 // int(rate)) % 2 else -1000e-6) / vpb)
        return 0

    @staticmethod
    def simulated_kohm(ch: int) -> float:
        """Return the impedance that a channel pretends to have."""
        return 1.0 + (ch % 16)

    def impedance_p2p_uv(self, amp: int, ch: int) -> float:
        """Invert :func:`packets.impedance_kohm` for the simulated impedance."""
        if self.descriptions[amp].new_digital_board:
            k = self.simulated_kohm(ch) / 1.11 - 9.1
            return (43.6e6 + 4.36e6 * k) / (10010.0 + k)
        k = self.simulated_kohm(ch) / 1.1 - 0.4
        return (20.0e6 + 2.0e6 * k) / (10010.0 + k)

    def status_word(self, amp: int, n: int) -> int:
        """Return the triggers and digital inputs at sample ``n``."""
        trig = 1 if amp == 0 and n % 1000 < 10 else 0
        inputs_inverted = 0xFF          # no digital input active
        return trig | inputs_inverted << 8

    def _send_data(self, conn, npkt: int) -> None:
        """Send one packet of samples, and now and then auxiliary data."""
        ns = self.info.samples_per_packet
        n_amp = self.info.n_amplifiers
        base = self._counter
        self._counter = (self._counter + ns) & 0xFFFFFFFF
        if self.drop_packet_after is not None and npkt == self.drop_packet_after:
            return
        raw = [[[self.channel_value(a, c, base + s) for c in range(CHANNELS_PER_AMP)] for s in range(ns)]
               for a in range(n_amp)]
        status = [[self.status_word(a, base + s) for s in range(ns)] for a in range(n_amp)]
        if self.compressed:
            payload = P.encode_compressed(base, raw, status)
        else:
            payload = P.encode_raw(base, raw, status, self.info.words_per_packet)
        self._send(conn, Message.DATA, payload)
        if npkt % 10 == 0:
            ox = P.oximeter_record(0xF0, 62, 97)
            dc = (0x01, bytes([10, 20, 30, 40]))
            self._send(conn, Message.AUX, P.build_aux([[ox, dc]] * 5))

    # --- UDP discovery / config -------------------------------------------
    def _beacon_loop(self):
        """Send beacons at regular intervals."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            while not self._stop.is_set():
                try:
                    s.sendto(self.beacon.encode(), self.beacon_target)
                except OSError as exc:
                    log.debug("beacon send failed: %s", exc)
                self._stop.wait(self.beacon_interval)
        finally:
            s.close()

    def _config_loop(self):
        """Receive configuration records and apply them."""
        while not self._stop.is_set():
            try:
                data, src = self._cfg.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                rec = P.parse_beacon(data, src)
            except P.ProtocolError:
                continue
            self.config_records.append(rec)
            if rec.serial != self.beacon.serial:
                continue
            b = self.beacon
            if rec.command in (BeaconCommand.SET_NETWORK, BeaconCommand.SET_NETWORK_AND_SERIAL):
                b.name, b.dhcp, b.ip, b.netmask, b.gateway = rec.name, rec.dhcp, rec.ip, rec.netmask, rec.gateway
                if rec.command == BeaconCommand.SET_NETWORK_AND_SERIAL and rec.options:
                    b.serial = rec.options
            elif rec.command == BeaconCommand.SET_OPTIONS:
                flags = struct.unpack_from("<I", data, 0x10)[0] & 0xF0000
                pin = struct.unpack_from("<I", data, 0x0C)[0] & 0xFFFF
                b.options = flags | pin


def run_forever(sim: NeuvoSimulator) -> None:
    """Run a simulator until interrupted."""
    with sim:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
