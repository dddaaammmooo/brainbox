"""E-Series protocol constants.

Every transport is IPv4 UDP multicast on a single port; the three logical
channels are told apart by the multicast group.
"""

from dataclasses import dataclass
from enum import IntEnum
from typing import Optional, Tuple

# --- transport -------------------------------------------------------------
PORT = 3456                         # shared by all three groups
ANNOUNCE_GROUP = "234.5.6.8"        # device -> host "I am here"
COMMAND_GROUP = "234.5.6.7"         # host -> device commands
DATA_GROUP_FMT = "234.6.{hi}.{lo}"  # device -> host samples


def data_group(device_id: int) -> str:
    """Per-device sample group: ``234.6.<id >> 8>.<id & 0xFF>`` (16-bit id,
    high byte first)."""
    if not 0 <= device_id <= 0xFFFF:
        raise ValueError("E-Series device ids are 16-bit")
    return DATA_GROUP_FMT.format(hi=device_id >> 8, lo=device_id & 0xFF)


ANNOUNCE_READ_SIZE = 0x40           # announcements: read at most 64 bytes
SAMPLE_READ_SIZE = 0x200            # sample packets: 512-byte receive buffer
RCVBUF = 0x10000                    # recommended SO_RCVBUF on the data socket
MAX_INTERFACES = 20                 # listen for announcements on <= 20 interfaces
COMMAND_DELAY_S = 0.050             # pace commands 50 ms apart
COMMAND_REPEAT_S = 0.020            # re-send gain commands once, >= 20 ms later
UNUSED = 0xFFFF                     # filler for unused command parameters


class Command(IntEnum):
    """Word 1 of the 8-byte host->device command. Names describe what each
    command does; no command is ever acknowledged."""
    IMPEDANCE_MODE = 1   # p1 = 1 on / 0 off
    START = 3            # p1 = 512 (master rate)
    SET_GAIN = 4         # p1 = hardware input, p2 = gain code
    ELECTRODE_LEDS = 5   # p1 = bank (0: ch 0-15, 1: ch 16-31), p2 = mask
    PHOTIC = 6           # p1 = 512 // (2 * Hz), 0 = off
    CAL_SIGNAL = 8       # p1 = 2 on / 0 off


CAL_ON = 2
CAL_OFF = 0

# --- sample stream ---------------------------------------------------------
MASTER_RATE = 512                   # every packet carries one sample of every input
PACKET_WORDS = 79                   # int16 words 0..78 carry data
PACKET_MIN_SIZE = PACKET_WORDS * 2  # 158 bytes
WORD_DEVICE = 0                     # likely the device id
WORD_SEQ = 1                        # u16 sequence, +1 per packet
FIRST_ANALOG_WORD = 2
LAST_ANALOG_WORD = 75               # words 2..75 are analog (interpolated on loss)
WORD_STATUS0 = 76                   # meaning unknown
WORD_OXI_STATUS = 77                # bits 0-8 pulse, bits 10-13 oximeter status
WORD_SPO2 = 78                      # bits 0-7 SpO2, bit 9 event flag

INTERPOLATE_MAX_MISSING = 5         # gap < 5 packets and < 100 ms -> interpolate
INTERPOLATE_MAX_MS = 100
STALL_RESYNC_MS = 500               # consecutive seq but > 500 ms silence -> drop 1024 packets
STALL_DROP_PACKETS = 0x400
WATCHDOG_PACKETS = 0x200            # every 512 packets ...
WATCHDOG_MS = 1500                  # ... taking > 1.5 s, START is re-sent
EVENT_HOLDOFF_MS = 60               # event-flag notification rate limit
CLOCK_WINDOW_START = 0x7800         # clock-ratio estimator window
CLOCK_WINDOW_MAX = 0x1E000
CLOCK_RATIO_LIMITS = (0.998, 1.002)

# --- ranges and gains ------------------------------------------------------
# Global range table (index -> full-scale span). A channel's configured
# range is converted to an index into this table.
RANGE_TABLE: Tuple[float, ...] = (0.512, 0.256, 0.128, 0.064, 0.032, 0.016, 0.008,
                                  0.004, 0.002, 0.001, 140.0, 12.0, 20.0, 2.0)


def range_index(span: float) -> int:
    """Index of ``span`` in :data:`RANGE_TABLE` (-1, "no range", maps
    to 0); raises ``ValueError`` for anything else."""
    if span == -1:
        return 0
    for i, v in enumerate(RANGE_TABLE):
        if abs(v - span) <= v * 1e-6:
            return i
    raise ValueError(f"{span} is not an E-Series range")


def gain_code(index: int) -> int:
    """SET_GAIN parameter: (0,256,512,768,1024) twice,
    i.e. ``(index % 5) << 8``. Code 0 is the widest range of a bank."""
    if not 0 <= index < 10:
        raise ValueError("only range indices 0..9 have gain codes")
    return (index % 5) << 8


# V per count by range index (float32 values).
_GAIN_EEG = (0.0, 0.0, 0.0, 0.0, 0.0, 5e-07, 2.5e-07, 1.25e-07, 6.25e-08, 3.125e-08)
_GAIN_AC_BIPOLAR = (1.6083929949672893e-05, 8.041968612815253e-06, 4.020983851660276e-06,
                    2.010491925830138e-06, 1.005245962915069e-06, 4.965859261574224e-07,
                    2.482929062352923e-07, 1.241463962742273e-07, 6.20732407696778e-08,
                    3.10366203848389e-08)
_GAIN_DC_BIPOLAR = (1.609506034583319e-05, 8.047531082411297e-06, 4.0237650864582974e-06,
                    2.0118829979764996e-06, 1.005941044240899e-06, 0.0, 0.0, 0.0, 0.0, 0.0)

# Fixed scale for channels >= 47: (range / 2) / 32768.
SCALE_PRESSURE = 70.0 / 32768       # 0.00213623046875 cmH2O/count
SCALE_AIRFLOW = 6.0 / 32768         # 0.00018310546875
SCALE_DC = 1.0 / 32768              # 3.0517578125e-05 V/count

# --- oximetry ---------------------------------------------------------------
OX_STEPS = ("Good", "Marginal", "Poor", "Off")
PULSE_INVALID = 511
SPO2_INVALID = 127
EVENT_BIT = 0x0200                  # word 78; likely a patient/marker button

# --- impedance -------------------------------------------------------------
IMPEDANCE_CHANNELS = 32             # only channels 0..31 are measurable
IMPEDANCE_BLOCKS = 16               # result ready after 16 blocks of 32 packets
IMPEDANCE_REF_SPAN = 0.016          # reference span in the impedance formula
IMPEDANCE_CURRENT_A = 2.5e-7        # likely the test current in A
IMPEDANCE_NOT_MEASURED = -1.0       # rate 0
IMPEDANCE_UNSUPPORTED = -2.0        # channels 32..61


# --- channels ---------------------------------------------------------------
class Kind(IntEnum):
    """Channel type."""
    ANALOG = 0
    VALUE = 1
    STEPS = 2


@dataclass(frozen=True)
class Channel:
    """Fixed properties of one logical channel."""
    id: int
    name: str
    unit: str
    kind: int
    group: str
    rates: Tuple[int, ...]
    ranges: Tuple[float, ...] = ()
    hp_filter: float = 0.0
    impedance: bool = False

    @property
    def default_range_index(self) -> int:
        """Widest range (used when none is configured)."""
        return range_index(max(self.ranges)) if self.ranges else 0

    def word(self, span: Optional[float] = None) -> int:
        """Packet word that carries this channel."""
        return hardware_word(self.id, range_index(span) if span is not None else None)

    def scale(self, span: Optional[float] = None) -> float:
        """Return the factor from counts to physical units for an input range."""
        return channel_scale(self.id, range_index(span) if span is not None else None)


def hardware_word(ch: int, rng: Optional[int] = None) -> int:
    """Map a logical channel (0..61) to its int16 word index in a sample
    packet. ``rng`` is the
    range index; it only matters for channels 32..39, whose wide ranges
    (index < 5) come from a second input bank at words 46..53."""
    if not 0 <= ch < 62:
        raise ValueError("channel must be 0..61")
    if ch < 32:
        return ch + 2
    if ch < 40:
        return ch + 14 if (rng if rng is not None else 9) < 5 else ch + 2
    if ch < 44:
        return ch + 2
    if ch in (44, 45):
        return WORD_OXI_STATUS
    if ch == 46:
        return WORD_SPO2
    fixed = {47: 0x45, 48: 0x46, 49: 0x42, 50: 0x43, 51: 0x44}
    if ch in fixed:
        return fixed[ch]
    if ch <= 56:
        return ch + 0x13
    return ch - 2


def hardware_input(ch: int, rng: Optional[int] = None) -> Optional[int]:
    """SET_GAIN p1 for channel ``ch``: word - 2 for channels 0..43,
    ``None`` for channels that take no gain command."""
    if ch >= 44:
        return None
    return hardware_word(ch, rng) - 2


def channel_scale(ch: int, rng: Optional[int] = None) -> float:
    """Count -> physical unit factor."""
    if ch < 44 and rng is None:
        rng = CHANNELS[ch].default_range_index
    if ch < 32:
        return _GAIN_EEG[rng]
    if ch < 40:
        return _GAIN_AC_BIPOLAR[rng]
    if ch < 44:
        return _GAIN_DC_BIPOLAR[rng]
    if ch <= 46:
        return 1.0
    if ch == 47:
        return SCALE_PRESSURE
    if ch == 48:
        return SCALE_AIRFLOW
    return SCALE_DC


_FULL_RATES = (0, 16, 32, 64, 128, 256, 512)
_EEG_RANGES = (0.001, 0.002, 0.004, 0.008, 0.016)
_DC_BIP_RANGES = (0.032, 0.064, 0.128, 0.256, 0.512)


def _build_channels():
    """Build the table of all 62 channels."""
    ch = []
    for i in range(32):
        ch.append(Channel(i, f"Channel {i + 1}", "V", Kind.ANALOG, "AC Electrode (1-32)",
                              _FULL_RATES, _EEG_RANGES, 0.156, True))
    for i in range(32, 40):
        ch.append(Channel(i, f"Channel {i + 1}", "V", Kind.ANALOG, "AC BiPolar (33-40)",
                              _FULL_RATES, _EEG_RANGES + _DC_BIP_RANGES, 0.05))
    for i in range(40, 44):
        ch.append(Channel(i, f"Channel {i + 1}", "V", Kind.ANALOG, "DC BiPolar (41-44)",
                              _FULL_RATES, _DC_BIP_RANGES))
    ch += [
        Channel(44, "Ox Status", "", Kind.STEPS, "Oximeter", (0, 16)),
        Channel(45, "Pulse", "bpm", Kind.VALUE, "Oximeter", (0, 16)),
        Channel(46, "SpO2", "%", Kind.VALUE, "Oximeter", (0, 16)),
        Channel(47, "Pressure", "cmH2O", Kind.ANALOG, "Pressure", _FULL_RATES, (140.0,)),
        Channel(48, "Airflow", "cmH2O", Kind.ANALOG, "Pressure", _FULL_RATES, (12.0,)),
    ]
    for i in range(49, 57):
        ch.append(Channel(i, f"Channel {i + 1}", "V", Kind.ANALOG, "DC Non Isolated (50-57)",
                              _FULL_RATES, (2.0,)))
    ch.append(Channel(57, "Pleth", "", Kind.ANALOG, "Oximeter", _FULL_RATES, (2.0,)))
    for i in range(58, 62):
        ch.append(Channel(i, f"Channel {i + 1}", "V", Kind.ANALOG, "External DC (59-62)",
                              (0, 16, 32, 64), (2.0, 20.0)))
    return tuple(ch)


CHANNELS: Tuple[Channel, ...] = _build_channels()
CHANNELS_BY_NAME = {c.name: c for c in CHANNELS}
NUM_CHANNELS = len(CHANNELS)   # 62 (0x3e)
