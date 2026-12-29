"""High-level NuAmps / ScanLT API.

Typical use::

    from acquisition.compumedics.nuamps import NuAmpsDevice
    with NuAmpsDevice.open_usb() as amp:
        print(amp.info.describe())
        for s in amp.stream(duration=5):
            print(s.index, s.microvolts[18], s.trigger)   # electrode 19 = Cz on a Quik-Cap

Session order:

1. open: STOP, wait 200 ms, drain; probe READ_INFO(0,0) for hardware/firmware;
   read the 256-byte info block in 0x30-byte chunks; decode the calibration bitstream.
2. start: SET_RATE 3, UNKNOWN_0B 0, SET_RATE 4, SET_TRIGGER_MODE 3,
   ANALOG_MODE 80 80, start reading, START.
3. stream: type-0x04 packets (one per sample at 1 kHz) and type-0x06 trigger packets.
4. stop: STOP, wait 200 ms, drain.

Not yet validated against hardware.
"""

import collections
import logging
import math
import time
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Iterator, List, Optional, Sequence, Tuple

from . import packets as P
from .constants import (DELAY_AFTER_OPEN_MS, DELAY_AFTER_STOP_MS, DELAY_ANALOG_MODE_MS, DELAY_LCD_MS,
                        DELAY_START_MS, DRAIN_SLEEP_MS, ERROR_RECONNECT_COUNT, ERROR_RECONNECT_S,
                        IMPEDANCE_DRIVE_V, IMPEDANCE_HISTORY_BLOCKS, IMPEDANCE_INVALID_OHM,
                        IMPEDANCE_MAX_PP_UV, IMPEDANCE_SERIES_MOHM, INFO_BLOCK_SIZE, INFO_CHUNK,
                        INFO_POLL_TRIES, LCD_TEXT_IMPEDANCE, LCD_TEXT_NORMAL, NUM_CHANNELS,
                        RATE_CODE_1000HZ, RATE_PRELUDE, SAMPLE_INVALID, SAMPLE_RATE, SAMPLES_PER_BLOCK,
                        TRIGGER_MODE_OFF, TRIGGER_MODE_ON, UV_PER_LSB, AnalogMode, Rx, channel_map)
from .transport import UsbTransport

log = logging.getLogger(__name__)


class NuAmpsError(IOError):
    """The amplifier reported an error or cannot be used."""
    pass


class DeviceNotResponding(NuAmpsError):
    """The link should be reset: a run of error packets, or no data at all."""


@dataclass
class Sample:
    """One sample of all channels."""
    index: int                    # running sample number since start (1 kHz)
    counter: int                  # 8-bit counter from the packet
    counts: Tuple[int, ...]       # 40 corrected counts in logical order (electrode n -> counts[n-1])
    trigger: int                  # trigger channel: stim code bits 0..7, response 8..15, SYNC1/2 bits 0/1
    interpolated: bool = False    # True for a copy inserted for a lost packet

    @property
    def microvolts(self) -> List[Optional[float]]:
        """Values in microvolts; ``None`` where a sample is invalid."""
        return [None if c == SAMPLE_INVALID else c * UV_PER_LSB for c in self.counts]


class NuAmpsDevice:
    """One NuAmps or ScanLT amplifier: settings, impedance, and samples."""

    def __init__(self, transport: UsbTransport, model: Optional[int] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 trigger_latency: int = 64, idle_timeout: float = 3.0, lcd_status: bool = True):
        """*model* overrides the channel mapping; by default it comes from the info block. *trigger_latency* is how many samples are
        held back so late trigger packets can still be merged. *lcd_status* shows
        "1 kHz" / "Impedance Test" on the headbox display."""
        self.t = transport
        self._model_override = model
        self._sleep = sleep
        self._clock = clock
        self.trigger_latency = trigger_latency
        self.idle_timeout = idle_timeout
        self.lcd_status = lcd_status
        self.info: Optional[P.DeviceInfo] = None
        self.calibration = P.Calibration.identity()
        self._gains = self.calibration.gains
        self._parser = P.PacketParser()
        self.running = False
        self.trigger_enabled = True
        self.analog_mode = AnalogMode.NORMAL
        self.error_packets = 0
        self.lost_samples = 0
        self.late_triggers = 0
        self._reset_stream_state()

    # --- construction -------------------------------------------------------
    @classmethod
    def open_usb(cls, index: int = 0, **kw) -> "NuAmpsDevice":
        """Open an amplifier that is connected by USB."""
        from .transport import PyUsbTransport
        dev = cls(PyUsbTransport(index=index), **kw)
        dev.open()
        return dev

    @classmethod
    def simulated(cls, **kw) -> "NuAmpsDevice":
        """Return a device that talks to a simulated amplifier, without the pauses that hardware needs."""
        from .simulator import NuAmpsSimulator
        kw.setdefault("sleep", lambda s: None)
        return cls(NuAmpsSimulator(), **kw)

    @property
    def model(self) -> int:
        """Model number, as read from the device unless it was given."""
        if self._model_override is not None:
            return self._model_override
        return self.info.model if self.info else 0x1C0D

    @property
    def channel_map(self) -> Tuple[int, ...]:
        """Position in the packet of each logical channel."""
        return channel_map(self.model)

    # --- low level ------------------------------------------------------------
    def _ms(self, ms: int) -> None:
        """Pause for some milliseconds."""
        self._sleep(ms / 1000.0)

    def send(self, packet: bytes, drain: bool = False) -> None:
        """Bulk OUT write; *drain* empties the IN pipe afterwards."""
        self.t.bulk_write(packet)
        if drain:
            self.drain()

    def drain(self, max_reads: int = 1000) -> int:
        """Read and discard until a read returns nothing. Returns bytes dropped."""
        dropped = 0
        for _ in range(max_reads):
            self._ms(DRAIN_SLEEP_MS)
            data = self.t.bulk_read(self.t.read_size, timeout_ms=50)
            if not data:
                break
            dropped += len(data)
        self._parser.reset()
        return dropped

    def read_packets(self, timeout_ms: int = 100) -> List[P.Packet]:
        """Read once and return the complete packets."""
        data = self.t.bulk_read(self.t.read_size, timeout_ms)
        return self._parser.feed(data) if data else []

    # --- session --------------------------------------------------------------
    def open(self) -> P.DeviceInfo:
        """Stop any running acquisition and read identity + calibration."""
        self.stop()
        self._ms(DELAY_AFTER_OPEN_MS)
        self.info = self.read_info()
        self.calibration = self.info.calibration
        self._gains = self.calibration.gains
        log.info("%s", self.info.describe())
        return self.info

    def _poll_info(self, predicate) -> Optional[P.InfoReply]:
        """Wait for an info reply that satisfies ``predicate``."""
        for _ in range(INFO_POLL_TRIES):
            for pkt in self.read_packets(timeout_ms=10):
                if pkt.type == Rx.INFO and len(pkt.payload) >= 2:
                    rep = P.decode_info_reply(pkt.payload)
                    if predicate(rep):
                        return rep
            self._ms(1)
        return None

    def read_info(self) -> P.DeviceInfo:
        """READ_INFO(0,0) probe then 256 bytes in 0x30-byte chunks."""
        self.t.bulk_write(P.cmd_read_info(0, 0))
        probe = self._poll_info(lambda r: True)
        if probe is None:
            raise NuAmpsError("no reply to READ_INFO probe; is this a NuAmps?")
        if not probe.b0 or not probe.b1:
            log.warning("probe returned hardware=%d firmware=0x%02x; info block may be invalid",
                        probe.b0, probe.b1)
        block = bytearray(INFO_BLOCK_SIZE)
        for off in range(0, INFO_BLOCK_SIZE, INFO_CHUNK):
            cnt = min(INFO_CHUNK, INFO_BLOCK_SIZE - off)
            self.t.bulk_write(P.cmd_read_info(off, cnt))
            rep = self._poll_info(lambda r, o=off, c=cnt: r.b0 == o and r.b1 == c and len(r.data) == c)
            if rep is None:
                raise NuAmpsError(f"no reply for info chunk at 0x{off:02x}")
            block[off:off + cnt] = rep.data
        return P.DeviceInfo(probe.b0, probe.b1, bytes(block))

    def start(self, trigger: bool = True, rate_code: int = RATE_CODE_1000HZ) -> None:
        """Start sequence: rate prelude, 0x0B, rate, trigger mode, acquisition mode, START."""
        if self.running:
            self.stop()
        self.trigger_enabled = trigger
        trig_mode = TRIGGER_MODE_ON if trigger else TRIGGER_MODE_OFF
        d = DELAY_START_MS
        self.send(P.cmd_set_rate(RATE_PRELUDE)); self._ms(d[0])
        self.send(P.cmd_unknown_0b(0)); self._ms(d[1])
        self.send(P.cmd_set_rate(rate_code), drain=True); self._ms(d[2])
        self.send(P.cmd_set_trigger_mode(trig_mode), drain=True); self._ms(d[3])
        self.send(P.cmd_acquisition_mode(), drain=True); self._ms(d[4])
        self._reset_stream_state()
        self.send(P.cmd_start()); self._ms(d[5])
        self.running = True
        self.analog_mode = AnalogMode.NORMAL
        if self.lcd_status:
            self.set_lcd_text(LCD_TEXT_NORMAL)

    def stop(self) -> None:
        """STOP, wait, drain. Safe to call when idle."""
        self.t.bulk_write(P.cmd_stop())
        self._ms(DELAY_AFTER_STOP_MS)
        self.drain()
        self.running = False

    def set_lcd_text(self, text: str, center: bool = True) -> None:
        """Show up to 16 characters on the headbox display."""
        self.send(P.cmd_lcd_text(text, center))
        self._ms(DELAY_LCD_MS)

    def set_analog_mode(self, mode: int) -> None:
        """Select the normal mode or a test mode."""
        self.send(P.cmd_analog_mode(mode))
        self._ms(DELAY_ANALOG_MODE_MS)
        self.analog_mode = AnalogMode(mode)

    def start_impedance(self, mode: int = AnalogMode.IMPEDANCE_9V) -> None:
        """Inject the 30 Hz test current while acquisition keeps running."""
        if not self.running:
            self.start()
        self.set_analog_mode(mode)
        if self.lcd_status:
            self.set_lcd_text(LCD_TEXT_IMPEDANCE)

    def stop_impedance(self) -> None:
        """Fully re-open the device, send mode 3 (test signal off) and restart acquisition."""
        trig = self.trigger_enabled
        self.stop()
        self.open()
        self.set_analog_mode(AnalogMode.NORMAL)
        self._ms(200)
        self.start(trig)

    def close(self) -> None:
        """Stop acquisition and close the connection."""
        try:
            self.stop()
        finally:
            self.t.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()

    # --- streaming --------------------------------------------------------------
    def _reset_stream_state(self) -> None:
        """Forget everything about the previous stream."""
        self._parser.reset()
        self._pending: Deque[Sample] = collections.deque()
        self._future_trig: Dict[int, int] = {}
        self._decoder = P.TriggerDecoder()
        self._next_index = 0
        self._last_counter: Optional[int] = None
        self._last_counts: Optional[Tuple[int, ...]] = None
        self._consecutive_errors = 0
        self._last_good = self._clock()

    def _to_logical(self, wire: Sequence[int]) -> Tuple[int, ...]:
        """Reorder the values of a packet by logical channel."""
        m = self.channel_map
        return tuple(wire[m[i]] for i in range(NUM_CHANNELS))

    def _push(self, counter: int, counts: Tuple[int, ...], trig: int, interpolated: bool) -> None:
        """Queue one sample, together with triggers that arrived early."""
        idx = self._next_index
        self._next_index += 1
        trig |= self._future_trig.pop(idx, 0)
        self._pending.append(Sample(idx, counter, counts, trig, interpolated))

    def _on_samples(self, pkt: P.SamplePacket) -> None:
        """Handle a sample packet and fill in lost samples."""
        if self._last_counter is None:
            delta = 1
        else:
            delta = ((pkt.counter - self._last_counter - 1) & 0xFF) + 1     # 1..256; equal counters count as 256
        self._last_counter = pkt.counter
        if delta > 1:
            self.lost_samples += delta - 1
            if self.analog_mode == AnalogMode.NORMAL and self._last_counts is not None:
                # repeat the previous sample for each lost one
                for k in range(delta - 1, 0, -1):
                    self._push((pkt.counter - k) & 0xFF, self._last_counts, 0, True)
            else:
                log.warning("lost %d samples?", delta - 1)
        counts = self._to_logical(P.calibrate_sample(pkt, self.calibration, self._gains))
        self._last_counts = counts
        self._push(pkt.counter, counts, pkt.sync_trigger, False)

    def _index_for_counter(self, counter: int) -> Optional[int]:
        """Return the running number of the sample with this 8-bit counter."""
        if self._last_counter is None:
            return None
        last_idx = self._next_index - 1
        d = (counter - self._last_counter) & 0xFF
        return last_idx + d if d < 128 else last_idx - (256 - d)

    def _apply_trigger(self, idx: int, mask: int) -> None:
        """Add a trigger to its sample, or keep it until the sample arrives."""
        if self._pending and self._pending[0].index <= idx <= self._pending[-1].index:
            s = self._pending[idx - self._pending[0].index]
            s.trigger |= mask
        elif idx >= self._next_index:
            self._future_trig[idx] = self._future_trig.get(idx, 0) | mask
        else:
            self.late_triggers += 1
            log.warning("trigger 0x%04x for sample %d arrived after it was emitted", mask, idx)

    def _on_trigger(self, pkt: P.TriggerPacket) -> None:
        """Handle a trigger packet."""
        if not self.trigger_enabled:
            return
        idx = self._index_for_counter(pkt.counter)
        if idx is None:
            return
        for b in pkt.data:
            for at, mask in self._decoder.feed(b, idx):
                self._apply_trigger(at, mask)

    def _on_error(self, pkt: P.Packet) -> None:
        """Count an error packet, and give up after too many in a row."""
        self.error_packets += 1
        self._consecutive_errors += 1
        log.debug("NuAmps error packet %s", pkt.payload.hex())
        if (self._consecutive_errors > ERROR_RECONNECT_COUNT
                and self._clock() - self._last_good > ERROR_RECONNECT_S):
            raise DeviceNotResponding("NuAmps is not responding correctly (error packets)")

    def process(self, pkt: P.Packet) -> None:
        """Dispatch one received packet."""
        if pkt.type == Rx.SAMPLES:
            try:
                sp = P.decode_sample_packet(pkt.payload)
            except P.ProtocolError as e:
                log.debug("bad sample packet: %s", e)
                return
            self._on_samples(sp)
        elif pkt.type == Rx.TRIGGER:
            try:
                tp = P.decode_trigger_packet(pkt.payload)
            except P.ProtocolError:
                return
            if not pkt.terminated:
                log.debug("trigger packet lacks the trailing 0x55")
            self._on_trigger(tp)
        elif pkt.type == Rx.ERROR:
            self._on_error(pkt)
            return
        else:
            return
        self._consecutive_errors = 0
        self._last_good = self._clock()

    def _ready(self, flush: bool) -> Iterator[Sample]:
        """Yield the samples whose triggers must have arrived by now."""
        limit = self._next_index - (0 if flush else self.trigger_latency)
        while self._pending and self._pending[0].index < limit:
            yield self._pending.popleft()

    def samples(self, max_samples: Optional[int] = None) -> Iterator[Sample]:
        """Yield samples from a running acquisition. Stops after *max_samples* (if given)."""
        if not self.running:
            raise NuAmpsError("acquisition not started")
        emitted = 0
        last_data = self._clock()
        while max_samples is None or emitted < max_samples:
            pkts = self.read_packets()
            if pkts:
                last_data = self._clock()
            elif self._clock() - last_data > self.idle_timeout:
                raise DeviceNotResponding("NuAmps does not send data")
            else:
                self._ms(1)
            for pkt in pkts:
                self.process(pkt)
            for s in self._ready(flush=False):
                yield s
                emitted += 1
                if max_samples is not None and emitted >= max_samples:
                    return

    def flush(self) -> List[Sample]:
        """Samples still held back for trigger merging (e.g. after stop())."""
        return list(self._ready(flush=True))

    def stream(self, duration: Optional[float] = None, trigger: bool = True) -> Iterator[Sample]:
        """start() -> samples for *duration* seconds of signal (1000/s) -> stop()."""
        self.start(trigger)
        try:
            yield from self.samples(None if duration is None else int(round(duration * SAMPLE_RATE)))
        finally:
            self.stop()

    def impedance(self, seconds: float = 1.0, mode: int = AnalogMode.IMPEDANCE_9V,
                  restore: bool = True) -> List[float]:
        """Run an impedance test for *seconds* and return Ohms per logical channel."""
        self.start_impedance(mode)
        n_blocks = max(1, int(math.ceil(seconds * SAMPLE_RATE / SAMPLES_PER_BLOCK)))
        history: Deque[List[Sample]] = collections.deque(maxlen=IMPEDANCE_HISTORY_BLOCKS)
        block: List[Sample] = []
        result: List[float] = [IMPEDANCE_INVALID_OHM] * NUM_CHANNELS
        try:
            for s in self.samples(n_blocks * SAMPLES_PER_BLOCK):
                block.append(s)
                if len(block) == SAMPLES_PER_BLOCK:
                    history.append(block)
                    block = []
                    result = compute_impedances(history, IMPEDANCE_DRIVE_V[int(mode)])
        finally:
            if restore:
                self.stop_impedance()
        return result


def compute_impedances(blocks: Sequence[Sequence[Sample]], drive_v: float = 9.0) -> List[float]:
    """Impedance estimate in Ohms per logical channel.

    For each channel the 30 Hz amplitude is ``U_i = pi * mean|x - mean(x)|`` in microvolts
    over all samples in *blocks* (pi times the mean absolute deviation of a sine is its
    peak-to-peak value). ``Z_i = (100 MOhm / drive_v) * U_i``; the ground electrode is assumed
    to equal the best channel, ``R0 = min(Z) / (N + 1)``, and ``R_i = Z_i - N * R0`` with R0
    lowered to ``Z_i / N`` whenever that would go negative. Channels whose peak-to-peak
    exceeds 1e7 uV report 250 kOhm.
    """
    k = IMPEDANCE_SERIES_MOHM / drive_v
    z: List[Optional[float]] = []
    for ch in range(NUM_CHANNELS):
        vals = [s.counts[ch] * UV_PER_LSB for b in blocks for s in b]
        if not vals:
            z.append(None)
            continue
        mean = sum(vals) / len(vals)
        mad = sum(abs(v - mean) for v in vals) / len(vals)
        valid = (max(vals) - min(vals)) <= IMPEDANCE_MAX_PP_UV
        z.append(k * mad * math.pi if valid else None)
    valid_z = [v for v in z if v is not None]
    n = len(valid_z)
    zmin = 1e11
    for v in valid_z:
        if v < zmin:
            zmin = v
    r0 = zmin / (n + 1) if n else 0.0
    out: List[float] = []
    for _ in range(NUM_CHANNELS + 1):
        out = []
        retry = False
        for v in z:
            r = IMPEDANCE_INVALID_OHM if v is None else v - n * r0
            out.append(r)
            if v is not None and r < 0 and n:
                r0 = v / n
                retry = True
                break
        if not retry:
            break
    out += [IMPEDANCE_INVALID_OHM] * (NUM_CHANNELS - len(out))
    return out
