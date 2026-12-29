"""Sample stream (device -> 234.6.<hi>.<lo>:3456) and per-channel processing.

Three layers:

* :class:`GapFiller` - sequence tracking: interpolate short gaps, zero-fill
  long ones, drop 1024 packets after a stall, and the START watchdog.
* :class:`ChannelPipeline` - pick each channel's word, low-pass (2nd-order
  Butterworth at 0.4 x rate for decimated channels), decimate 512 -> rate,
  decode oximetry, scale to units.
* :class:`StreamReceiver` - the socket loop gluing the two together.
"""

import logging
import math
import socket
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List, Optional, Tuple, Union

from .constants import (CLOCK_RATIO_LIMITS, CLOCK_WINDOW_MAX, CLOCK_WINDOW_START,
                        INTERPOLATE_MAX_MISSING, INTERPOLATE_MAX_MS, MASTER_RATE, NUM_CHANNELS,
                        SAMPLE_READ_SIZE, STALL_DROP_PACKETS, STALL_RESYNC_MS, WATCHDOG_MS,
                        WATCHDOG_PACKETS, channel_scale, hardware_word, range_index, CHANNELS)
from .packets import ProtocolError, SamplePacket, interpolate, parse_sample_packet
from .transport import open_receiver

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Gap:
    """``count`` master-rate samples were lost and are replaced by zeros
    (written straight into the output, bypassing filter and gain)."""
    count: int


StreamItem = Union[SamplePacket, Gap]


class ClockEstimator:
    """Device/host clock ratio. Counts packets over a window
    that starts at 30720 and doubles up to 122880; accepts ratios within
    0.998..1.002. Used only to size zero-fills."""

    def __init__(self):
        """Start with the nominal clock rate."""
        self.ratio = 1.0
        self.reset()
        self.window = CLOCK_WINDOW_START

    def reset(self) -> None:
        """Begin a new measuring window."""
        self.count = 0
        self.t0 = 0

    def update(self, now_ms: int) -> None:
        """Take the arrival time of one packet into account."""
        if self.count == 0:
            self.t0 = now_ms
        self.count += 1
        if self.count > self.window:
            dt = now_ms - self.t0
            if dt > 0:
                r = (self.window / MASTER_RATE) / dt * 1000.0
                if CLOCK_RATIO_LIMITS[0] < r < CLOCK_RATIO_LIMITS[1]:
                    self.ratio = r
            if self.window < CLOCK_WINDOW_MAX:
                self.window *= 2
            self.t0 = now_ms
            self.count = 1


class GapFiller:
    """Turn received packets into a gap-free item sequence.

    ``on_watchdog`` is called when 512 packets took longer than 1.5 s (hosts
    should re-send START then)."""

    def __init__(self, on_watchdog: Optional[Callable[[], None]] = None):
        """Set up; ``on_watchdog`` is called when the stream has stalled."""
        self.on_watchdog = on_watchdog
        self.prev: Optional[SamplePacket] = None
        self.last_ms = 0
        self.skip = 0
        self.block_count = 0
        self.block_start = 0
        self.clock = ClockEstimator()
        self.stats = {"received": 0, "interpolated": 0, "zero_filled": 0, "dropped": 0}

    def push(self, pkt: SamplePacket, now_ms: int) -> List[StreamItem]:
        """Accept one packet and return it, preceded by a gap if packets were lost."""
        self.stats["received"] += 1
        if self.skip > 0:
            self.skip -= 1
            self.stats["dropped"] += 1
            return []
        out: List[StreamItem] = []
        prev = self.prev
        dt = (now_ms - self.last_ms) & 0xFFFFFFFF
        expected = (prev.seq + 1) & 0xFFFF if prev else None
        if prev is None or self.last_ms == 0 or pkt.seq == expected:
            self.clock.update(now_ms)
            if prev is not None and dt > STALL_RESYNC_MS and pkt.seq == expected:
                self.skip = STALL_DROP_PACKETS
                self.clock.reset()
                self.stats["dropped"] += 1
                return []
            if self.block_count == WATCHDOG_PACKETS:
                if now_ms - self.block_start > WATCHDOG_MS and self.on_watchdog:
                    self.on_watchdog()
                self.block_count = 0
            out.append(pkt)
        else:
            missing = (pkt.seq - prev.seq) & 0xFFFF
            self.clock.reset()
            if missing < INTERPOLATE_MAX_MISSING and dt < INTERPOLATE_MAX_MS:
                fill = interpolate(prev, pkt, missing)
                self.stats["interpolated"] += len(fill)
                out.extend(fill)
            else:
                n = round(dt * MASTER_RATE / 1000.0 * self.clock.ratio) or 1
                if n > 1:
                    self.stats["zero_filled"] += n - 1
                    out.append(Gap(n - 1))
            out.append(pkt)
            self.block_count = 0
        if self.block_count == 0:
            self.block_start = now_ms
        self.block_count += 1
        self.prev = pkt
        self.last_ms = now_ms or 1
        return out


class Butterworth2:
    """2nd-order Butterworth low-pass, bilinear transform with pre-warping.
    Cutoff ``rate * 4 / 10`` Hz at fs = 512, i.e. ``rate * 4 / 10 / 512``
    cycles/sample."""

    def __init__(self, cutoff_hz: float, fs: float = MASTER_RATE):
        """Design a second-order low-pass filter for a cutoff in Hz."""
        k = math.tan(math.pi * cutoff_hz / fs)
        norm = 1.0 / (1.0 + math.sqrt(2.0) * k + k * k)
        self.b0 = k * k * norm
        self.b1 = 2.0 * self.b0
        self.b2 = self.b0
        self.a1 = 2.0 * (k * k - 1.0) * norm
        self.a2 = (1.0 - math.sqrt(2.0) * k + k * k) * norm
        self.z1 = self.z2 = 0.0

    def __call__(self, x: float) -> float:
        """Filter one sample."""
        y = self.b0 * x + self.z1
        self.z1 = self.b1 * x - self.a1 * y + self.z2
        self.z2 = self.b2 * x - self.a2 * y
        return y


@dataclass(frozen=True)
class ChannelConfig:
    """What the host asks of one channel: output rate (0 = off) and range
    (full-scale span from the capabilities list; ``None`` = widest)."""
    rate: int
    span: Optional[float] = None

    @property
    def range_index(self) -> Optional[int]:
        """Index of the selected input range, or ``None`` for the default."""
        return None if self.span is None else range_index(self.span)


class _ChannelState:
    """What the pipeline remembers about one channel."""

    def __init__(self, ch: int, cfg: ChannelConfig):
        """Look up the scale and set up the filters of the channel."""
        rng = cfg.range_index
        if rng is None and ch < 44:
            rng = CHANNELS[ch].default_range_index
        self.ch = ch
        self.word = hardware_word(ch, rng)
        self.scale = channel_scale(ch, rng)
        self.decim = MASTER_RATE // cfg.rate
        self.counter = 0
        self.filter = (Butterworth2(cfg.rate * 0.4)
                       if cfg.rate != MASTER_RATE and not 44 <= ch <= 46 else None)

    def due(self) -> bool:
        """Count one tick and tell whether the channel has a sample on it."""
        if self.counter == 0:
            self.counter = self.decim - 1
            return True
        self.counter -= 1
        return False


class ChannelPipeline:
    """Convert packets/gaps into per-channel samples in physical units."""

    def __init__(self, config: Dict[int, ChannelConfig]):
        """Check the configuration and prepare each channel."""
        for ch, cfg in config.items():
            if not 0 <= ch < NUM_CHANNELS:
                raise ValueError(f"channel {ch} out of range")
            if cfg.rate and cfg.rate not in CHANNELS[ch].rates:
                raise ValueError(f"channel {ch} does not support {cfg.rate} Hz")
        self.channels = [_ChannelState(ch, cfg) for ch, cfg in sorted(config.items()) if cfg.rate]

    def feed(self, item: StreamItem) -> Dict[int, List[float]]:
        """Return the samples that fall due with one packet, or zeros for a gap."""
        out: Dict[int, List[float]] = {}
        if isinstance(item, Gap):
            for _ in range(item.count):
                for st in self.channels:
                    if st.due():
                        out.setdefault(st.ch, []).append(0.0)
            return out
        for st in self.channels:
            x = float(item.words[st.word])
            if st.filter is not None:
                x = st.filter(x)
            if not st.due():
                continue
            if st.ch == 44:
                x = float(item.ox_status)
            elif st.ch == 45:
                x = float(item.pulse)
            elif st.ch == 46:
                x = float(item.spo2)
            out.setdefault(st.ch, []).append(x * st.scale)
        return out


class StreamReceiver:
    """Receive and order sample packets from the device's data group."""

    def __init__(self, addr: Tuple[str, int], interface: str = "0.0.0.0",
                 on_watchdog: Optional[Callable[[], None]] = None):
        """Join the data group of a device."""
        self.addr = addr
        self._sock = open_receiver(addr, interface)
        self.filler = GapFiller(on_watchdog)
        self.bad = 0

    def items(self, duration: Optional[float] = None, idle_timeout: float = 5.0) -> Iterator[StreamItem]:
        """Yield packets (and :class:`Gap` markers) until ``duration`` elapses.
        Raises ``TimeoutError`` after ``idle_timeout`` seconds without data."""
        end = None if duration is None else time.monotonic() + duration
        last_rx = time.monotonic()
        while end is None or time.monotonic() < end:
            wait = 0.2 if end is None else max(0.001, min(0.2, end - time.monotonic()))
            self._sock.settimeout(wait)
            try:
                data, src = self._sock.recvfrom(SAMPLE_READ_SIZE)
            except socket.timeout:
                if time.monotonic() - last_rx > idle_timeout:
                    raise TimeoutError(f"no sample packets on {self.addr} for {idle_timeout:.1f} s")
                continue
            last_rx = time.monotonic()
            try:
                pkt = parse_sample_packet(data)
            except ProtocolError as exc:
                self.bad += 1
                log.debug("ignoring datagram from %s: %s", src, exc)
                continue
            yield from self.filler.push(pkt, int(time.monotonic() * 1000) & 0xFFFFFFFF)

    def close(self) -> None:
        """Close the socket."""
        self._sock.close()
