"""The Siesta montage: the device-resident configuration that defines which
inputs are sampled, at which rate, and how raw words convert to units.

The montage is read with 'RM' and written with 'WM' as an image of u16 words
holding a sequence of tagged records (see :mod:`.packets`). The same montage
defines the interleaving of samples in the data stream and
the per-channel conversion.
"""

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .constants import (MONTAGE_MAX_WORDS, NUM_SLOTS, POSITION_STEPS, PULSE_MAX, SLOT_51_58_EVEN_SCALE,
                        SLOT_51_58_ODD_SCALE, SLOT_FIRST_KIND4, SLOT_FIRST_KIND5, SLOT_KIND6,
                        SLOT_POSITION, SLOT_PULSE, SLOT_SPO2, SPO2_MAX)
from . import packets as P

Converter = Callable[[int], float]


# --- converters ------------------------------------------------------------

def linear(factor: float) -> Converter:
    """Linear: value * factor."""
    return lambda raw: raw * factor


def step(levels: Sequence[int]) -> Converter:
    """Step table: returns the index (in the
    original order) of the level nearest to the raw value; thresholds are the
    integer midpoints between neighbouring sorted levels."""
    order = sorted(range(len(levels)), key=lambda i: levels[i])
    bounds = [(levels[order[k]] + levels[order[k + 1]]) // 2 for k in range(len(order) - 1)]

    def conv(raw: int) -> float:
        """Return the output of the step that ``raw`` falls into."""
        k = 0
        while k < len(bounds) and raw >= bounds[k]:
            k += 1
        return float(order[k]) if order else 0.0
    return conv


def clipped(limit: float) -> Converter:
    """Pulse / SpO2: out-of-range -> 0."""
    return lambda raw: float(raw) if raw <= limit else 0.0


def polyfit(points: Sequence[Tuple[float, float]], order: int) -> List[float]:
    """Least-squares polynomial through (x, y) points via the normal equations,
    Returns coefficients c0..c_order."""
    order = max(0, min(order, len(points) - 1, 4))
    n = order + 1
    a = [[0.0] * (n + 1) for _ in range(n)]
    for x, y in points:
        for i in range(n):
            for j in range(n):
                a[i][j] += x ** (i + j)
            a[i][n] += y * x ** i
    for col in range(n):                      # Gauss-Jordan with partial pivoting
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        a[col], a[piv] = a[piv], a[col]
        if a[col][col] == 0:
            continue
        for r in range(n):
            if r != col:
                f = a[r][col] / a[col][col]
                for c in range(col, n + 1):
                    a[r][c] -= f * a[col][c]
    return [a[i][n] / a[i][i] if a[i][i] else 0.0 for i in range(n)]


def polynomial(coeffs: Sequence[float]) -> Converter:
    """Evaluate a polynomial calibration."""
    return lambda raw: sum(c * raw ** i for i, c in enumerate(coeffs))


# --- montage -----------------------------------------------------------------

@dataclass
class Channel:
    """A montage channel resolved against its group and calibration record."""
    info: P.ChannelInfo
    group: Optional[P.GroupDef]
    cal: Optional[P.CalibrationRecord]
    slot: int = -1

    @property
    def input(self) -> int:
        """Number of the input."""
        return self.info.input

    @property
    def label(self) -> str:
        """Name of the channel."""
        return self.info.label

    @property
    def rate(self) -> int:
        """Samples per frame, from the group; 0 if unassigned."""
        return self.group.rate if self.group else 0

    @property
    def scale(self) -> float:
        """Units per raw count for plain analogue channels:
        gain_q15 * 2**-15 * full_scale / divisor / 65536."""
        rng = self.group.units_per_count_range if self.group else 1.0
        return self.info.gain * rng / 65536.0


@dataclass
class Montage:
    """The channels of a device with their rates, groups, and calibrations."""
    records: List[P.AnyRecord] = field(default_factory=list)

    # --- construction ---------------------------------------------------
    @classmethod
    def from_words(cls, words: Sequence[int]) -> "Montage":
        """Decode a montage as it is stored in the device."""
        return cls(P.decode_records(words))

    def to_words(self) -> Tuple[int, ...]:
        """Encode the montage as it is stored in the device."""
        words = P.encode_records(self.records)
        if len(words) > MONTAGE_MAX_WORDS:
            raise ValueError(f"montage is {len(words)} words; the device holds at most {MONTAGE_MAX_WORDS}")
        return words

    # --- views ----------------------------------------------------------
    def _of(self, cls):
        """Return the records of one kind."""
        return [r for r in self.records if isinstance(r, cls)]

    @property
    def channel_infos(self) -> List[P.ChannelInfo]:
        """Records of the channels."""
        return self._of(P.ChannelInfo)

    @property
    def groups(self) -> List[P.GroupDef]:
        """Records of the groups."""
        return self._of(P.GroupDef)

    @property
    def calibrations(self) -> List[P.CalibrationRecord]:
        """Records of the calibrations."""
        return self._of(P.CalibrationRecord)

    @property
    def device_info(self) -> Optional[P.DeviceInfo]:
        """Record with the name of the device, or ``None``."""
        d = self._of(P.DeviceInfo)
        return d[0] if d else None

    @property
    def channels(self) -> List[Channel]:
        """Channels in montage order with group/cal links and output slots."""
        groups = {g.id: g for g in self.groups}
        cals = {c.id: c for c in self.calibrations}
        out = []
        next5, next4 = SLOT_FIRST_KIND5, SLOT_FIRST_KIND4
        for info in self.channel_infos:
            ch = Channel(info, groups.get(info.group_id),
                         cals.get(info.cal_id) if info.cal_id != 0xFFFF else None)
            if ch.group is not None:
                if info.input < 0x23:
                    ch.slot = info.input
                elif info.kind == 4:
                    ch.slot, next4 = next4, next4 + 1
                elif info.kind == 6:
                    ch.slot = SLOT_KIND6
                else:
                    ch.slot, next5 = next5, next5 + 1
                if ch.slot >= NUM_SLOTS:
                    ch.slot = -1
            out.append(ch)
        return out

    def channel(self, key) -> Channel:
        """Look up by input number (int) or label (str)."""
        for ch in self.channels:
            if (isinstance(key, int) and ch.input == key) or ch.label == key:
                return ch
        raise KeyError(key)

    # --- stream layout --------------------------------------------------
    @property
    def words_per_frame(self) -> int:
        """Sum of all channel rates; a frame carries this many
        sample words after its 3-word header."""
        return sum(ch.rate for ch in self.channels)

    def sample_order(self) -> List[Tuple[int, int]]:
        """(input, sample index) for every sample word in a frame, using
        the interleaving rule: every tick each channel's
        counter advances and the channel emits when it reaches max_rate/rate;
        counters start "full" so all channels emit on the first tick."""
        chans = self.channels
        rates = [ch.rate for ch in chans]
        total = sum(rates)
        if total == 0:
            return []
        top = max(rates)
        ratio = [top // r if r > 0 else 0 for r in rates]
        counter = list(ratio)
        index = [0] * len(chans)
        order: List[Tuple[int, int]] = []
        while len(order) < total:
            for i, ch in enumerate(chans):
                if rates[i] <= 0:
                    continue
                counter[i] += 1
                if counter[i] >= ratio[i]:
                    order.append((ch.input, index[i]))
                    index[i] += 1
                    counter[i] = 0
        return order

    # --- conversion -----------------------------------------------------
    def converter(self, ch: Channel) -> Converter:
        """Raw signed word -> physical value, per the scaling rules of the spec."""
        slot = ch.slot
        cal = ch.cal
        if cal is not None and not (SLOT_POSITION <= slot <= SLOT_SPO2):
            if cal.kind == 0 and cal.points:
                return step([p.raw for p in cal.points])
            if cal.kind > 0 and cal.points:
                pts = [(float(p.raw), float(p.value or 0.0)) for p in cal.points]
                return polynomial(polyfit(pts, cal.kind))
            return linear(ch.scale)
        if slot == SLOT_POSITION:
            return step(POSITION_STEPS)
        if slot == SLOT_PULSE:
            return clipped(PULSE_MAX)
        if slot == SLOT_SPO2:
            return clipped(SPO2_MAX)
        if 51 <= slot <= 58:
            return linear(SLOT_51_58_ODD_SCALE if slot & 1 else SLOT_51_58_EVEN_SCALE)
        return linear(-ch.scale if slot == SLOT_KIND6 else ch.scale)

    def converters(self) -> Dict[int, Converter]:
        """Functions from raw to physical values for each input in use."""
        return {ch.input: self.converter(ch) for ch in self.channels if ch.rate > 0}
