"""High-level Neuvo API.

Typical use::

    from acquisition.compumedics.neuvo import NeuvoDevice
    with NeuvoDevice("192.168.1.50") as dev:          # waits for INFO (+ DESCRIPTIONS)
        print(dev.info.n_amplifiers, dev.volts_per_bit)
        for s in dev.samples(duration=5):
            print(s.index, s.volts(0), s.trigger)

Session order:
TCP connect -> device sends INFO -> host sends GET_DESCRIPTIONS (rev > 1.06)
-> DESCRIPTIONS -> ACQUIRE / ACQUIRE_AT_RATE -> DATA (+AUX) -> stop.

The firmware revision is not reported over TCP. It selects the start command
and whether DATA is compressed, so pass the right ``revision`` for your unit.
"""

import logging
import time
from typing import Dict, Iterator, List, Optional, Sequence

from .constants import (CHANNELS_PER_AMP, CONTROL_PORT, DEFAULT_REVISION, DEFAULT_THRESHOLD_INDEX,
                        IMPEDANCE_LED_PERIOD, IMPEDANCE_THRESHOLDS_KOHM, MAX_AMPLIFIERS,
                        REV_COMPRESSED, REV_RATE_COMMAND, Message)
from . import packets as P
from .stream import Sample, SampleDecoder
from .transport import NeuvoLink

log = logging.getLogger(__name__)


class NeuvoDevice:
    """One Neuvo amplifier: settings, test signals, and samples."""

    def __init__(self, address: str, port: int = CONTROL_PORT, revision: float = DEFAULT_REVISION,
                 timeout: float = 5.0, strict_sequence: bool = True):
        """Remember how to reach the amplifier; :meth:`connect` opens the connection."""
        self.address = address
        self.port = port
        self.revision = revision
        self.compressed = revision >= REV_COMPRESSED
        self.timeout = timeout
        self.strict_sequence = strict_sequence
        self.link = NeuvoLink(address, port, self.compressed, timeout)
        self.info: Optional[P.DeviceInfo] = None
        self.descriptions: Optional[List[P.AmplifierDescription]] = None
        self.master_rate: Optional[int] = None
        self.acquiring = False
        self.impedance_mode = False
        self.threshold_index = DEFAULT_THRESHOLD_INDEX
        self.last_time_sync: Optional[P.TimeSyncReply] = None
        self._decoder: Optional[SampleDecoder] = None

    @classmethod
    def from_beacon(cls, beacon: P.Beacon, **kw) -> "NeuvoDevice":
        """Create a device from what :func:`scan` has found."""
        return cls(beacon.address, **kw)

    # --- session ------------------------------------------------------------
    def connect(self, want_descriptions: bool = True) -> P.DeviceInfo:
        """Connect, and read the description of the amplifier."""
        self.link.connect()
        m = self.link.wait_for(Message.INFO, self.timeout, keep_others=False)
        if m is None:
            self.link.close()
            raise TimeoutError("no INFO message after connecting")
        self._on_info(m.payload)
        if self.revision > REV_RATE_COMMAND:
            self.link.send(P.cmd_get_descriptions())
            if want_descriptions:
                d = self.link.wait_for(Message.DESCRIPTIONS, self.timeout)
                if d is not None:
                    self._on_descriptions(d.payload)
                else:
                    log.warning("no DESCRIPTIONS reply; using INFO volts-per-bit")
        return self.info

    def _on_info(self, payload: bytes) -> None:
        """Use a new description of the stream."""
        self.info = P.parse_info(payload)
        if self.info.n_amplifiers == 0:
            log.error("Neuvo is reporting no Amplifiers are present")
        self._decoder = SampleDecoder(self.info, self.compressed, self.descriptions, self.strict_sequence)
        log.info("INFO: %d amplifier(s), %d samples/packet, %d words/packet",
                 self.info.n_amplifiers, self.info.samples_per_packet, self.info.words_per_packet)

    def _on_descriptions(self, payload: bytes) -> None:
        """Use new descriptions of the amplifiers."""
        self.descriptions = P.parse_descriptions(payload)
        if self._decoder is not None:
            self._decoder.set_descriptions(self.descriptions)

    def close(self) -> None:
        """Stop streaming and close the connection."""
        try:
            if self.acquiring and self.link.connected:
                self.stop()
        except OSError:
            pass
        self.link.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        if not self.link.connected:
            self.connect()
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()

    @property
    def volts_per_bit(self) -> List[float]:
        """Factor from counts to volts for each channel."""
        return list(self._decoder.volts_per_bit) if self._decoder else []

    # --- commands -------------------------------------------------------------
    def start(self, rates: Sequence[int] = (), master_rate: Optional[int] = None) -> int:
        """Start streaming. The master rate is derived from the enabled channel
        rates (see :func:`packets.choose_master_rate`); compressed firmware
        always runs at 10 kHz and older firmware (<= 1.06) gets no rate at all."""
        if self.info is None:
            raise RuntimeError("connect() first")
        rate = master_rate or P.choose_master_rate(rates, self.compressed)
        self.master_rate = rate
        self.link.send(P.start_stop_command(True, rate, self.revision))
        self.acquiring = True
        self._decoder = SampleDecoder(self.info, self.compressed, self.descriptions, self.strict_sequence)
        return rate

    def stop(self) -> None:
        """Stop streaming."""
        self.link.send(P.start_stop_command(False, 0, self.revision))
        self.acquiring = False

    def set_impedance_mode(self, on: bool) -> None:
        """Switch the impedance test signal."""
        self.link.send(P.cmd_impedance(on))
        self.impedance_mode = bool(on)

    def set_cal_signal(self, on: bool) -> None:
        """Switch the calibration signal."""
        self.link.send(P.cmd_cal_signal(on))

    def photic(self, frequency: Optional[int] = None, brightness: Optional[int] = None,
               enable: Optional[bool] = None) -> None:
        """Set up or switch the photic stimulator."""
        if frequency is not None and brightness is not None:
            self.link.send(P.cmd_photic_params(frequency, brightness))
        if enable is not None:
            self.link.send(P.cmd_photic_enable(enable))

    def set_impedance_leds(self, amplifier: int, bad_channels, threshold_index: Optional[int] = None) -> None:
        """Light the LEDs of the electrodes with a poor contact."""
        idx = self.threshold_index if threshold_index is None else threshold_index
        self.link.send(P.cmd_impedance_leds(amplifier, P.threshold_code(idx), P.impedance_led_mask(bad_channels)))

    def time_sync(self, wait: bool = True) -> Optional[P.TimeSyncReply]:
        """Send the time of the host and return the time of the amplifier."""
        self.link.send(P.cmd_time_sync(int(time.monotonic() * 1000) & 0xFFFFFFFF))
        if not wait:
            return None
        m = self.link.wait_for(Message.TIME_SYNC, self.timeout)
        if m is not None:
            self.last_time_sync = P.parse_time_sync(m.payload)
        return self.last_time_sync

    # --- data -----------------------------------------------------------------
    def packets(self, duration: Optional[float] = None) -> Iterator[List[Sample]]:
        """Yield the samples of each DATA packet. AUX / DESCRIPTIONS / INFO /
        TIME_SYNC messages are absorbed on the way."""
        end = None if duration is None else time.monotonic() + duration
        idle = 0.0
        while end is None or time.monotonic() < end:
            m = self.link.receive(1.0)
            if m is None:
                idle += 1.0
                if self.acquiring and idle > 10.0:
                    raise TimeoutError("no data for 10 s (reconnect recommended)")
                continue
            idle = 0.0
            if m.type == Message.DATA:
                yield self._decoder.decode(m.payload)
            elif m.type == Message.AUX:
                self._decoder.add_aux(m.payload)
            elif m.type == Message.DESCRIPTIONS:
                self._on_descriptions(m.payload)
            elif m.type == Message.INFO:
                self._on_info(m.payload)
            elif m.type == Message.TIME_SYNC:
                self.last_time_sync = P.parse_time_sync(m.payload)

    def samples(self, duration: Optional[float] = None, max_samples: Optional[int] = None,
                rates: Sequence[int] = (), autostart: bool = True) -> Iterator[Sample]:
        """Yield samples; starts and stops the stream if necessary."""
        if autostart and not self.acquiring:
            self.start(rates)
        n = 0
        try:
            for pkt in self.packets(duration):
                for s in pkt:
                    yield s
                    n += 1
                    if max_samples is not None and n >= max_samples:
                        return
        finally:
            if autostart and self.acquiring:
                self.stop()

    def impedance(self, packets: int = 12, send_leds: bool = True) -> Dict[int, float]:
        """Run impedance mode and return ohms per channel id, computed from the
        peak-to-peak amplitude of the last packet (:func:`packets.impedance_kohm`)."""
        if self.info is None:
            raise RuntimeError("connect() first")
        started = False
        if not self.acquiring:
            self.start()
            started = True
        self.set_impedance_mode(True)
        result: Dict[int, float] = {}
        try:
            for i, pkt in enumerate(self.packets()):
                result = self._impedance_from_packet(pkt)
                if send_leds and (i + 1) % IMPEDANCE_LED_PERIOD == 0:
                    thr = IMPEDANCE_THRESHOLDS_KOHM[self.threshold_index] * 1000.0
                    for a in range(self.info.n_amplifiers):
                        bad = [c for c in range(CHANNELS_PER_AMP)
                               if result.get(a * CHANNELS_PER_AMP + c, 0.0) >= thr]
                        self.set_impedance_leds(a, bad)
                if i + 1 >= packets:
                    break
        finally:
            self.set_impedance_mode(False)
            if started:
                self.stop()
        return result

    def _impedance_from_packet(self, pkt: List[Sample]) -> Dict[int, float]:
        """Return ohms for each channel from one packet of the test signal."""
        out = {}
        vpb = self._decoder.volts_per_bit
        for a in range(self.info.n_amplifiers):
            new_board = bool(self.descriptions and self.descriptions[a].new_digital_board)
            for c in range(CHANNELS_PER_AMP):
                col = [s.values[a * CHANNELS_PER_AMP + c] for s in pkt]
                p2p_uv = (max(col) - min(col)) * vpb[a] * 1e6
                out[a * CHANNELS_PER_AMP + c] = P.impedance_kohm(p2p_uv, new_board) * 1000.0
        return out
