"""Neuvo network protocol constants (see docs/protocols/neuvo.md)."""

from dataclasses import dataclass
from enum import IntEnum, IntFlag
from typing import Optional, Tuple

# --- transport -------------------------------------------------------------
CONTROL_PORT = 4567            # TCP, commands + data
BEACON_GROUP = "234.0.0.1"     # multicast group for discovery/config
BEACON_PORT = 5813             # device -> host announcements
CONFIG_PORT = 5814             # host -> device network/option config
FTP_PORT = 21                  # firmware upgrade only

CONNECT_RETRY_S = 5.0          # host wait timeout / reconnect period
STREAM_IDLE_TIMEOUT_S = 10.0   # hosts drop + reconnect after this long without data
BEACON_TTL_S = 1.8             # forget a unit after this long without a beacon

HEADER_SIZE = 8                # <u32 type> <u32 length>, both directions

# --- host -> device commands (TCP) -----------------------------------------
class Command(IntEnum):
    """Word 0 of a host->device message. Word 1 is the number of u32 payload words."""
    ACQUIRE = 2            # [on]            start/stop streaming
    IMPEDANCE = 3          # [on]            impedance-test mode
    CAL_SIGNAL = 4         # [on]            calibration signal
    IMPEDANCE_LEDS = 5     # [amp, code, 9 x mask byte]  headbox LEDs
    PHOTIC_ENABLE = 6      # [on]            photic stimulator on/off
    PHOTIC_PARAMS = 7      # [freq, bright]  photic frequency / brightness
    GET_DESCRIPTIONS = 8   # [0]             sent after INFO when rev > 1.06; reply is type 8
    ACQUIRE_AT_RATE = 9    # [rate or 0]     start at master rate / stop, 1.06 < rev < 3.0
    TIME_SYNC = 12         # [host ms]       time synchronisation


class Message(IntEnum):
    """Word 0 of a device->host message."""
    INFO = 0               # 0x8d4 bytes, amplifier count + calibration
    DATA = 1               # sample packet, raw or delta-compressed
    DESCRIPTIONS = 8       # 0x170 bytes, 4 x amplifier part numbers + gains
    SHORT_INFO = 10        # 0x14 bytes, INFO header without calibration
    AUX = 11               # 100 bytes, oximeter / external DC / pressure
    TIME_SYNC = 12         # 0x10 bytes, reply to TIME_SYNC


INFO_SIZE = 0x8D4
SHORT_INFO_SIZE = 0x14
DESCRIPTIONS_SIZE = 0x170
AMP_DESCRIPTION_SIZE = 0x5C
AUX_SIZE = 100
TIME_SYNC_SIZE = 0x10
FIXED_SIZES = {
    Message.INFO: INFO_SIZE,
    Message.DESCRIPTIONS: DESCRIPTIONS_SIZE,
    Message.SHORT_INFO: SHORT_INFO_SIZE,
    Message.AUX: AUX_SIZE,
    Message.TIME_SYNC: TIME_SYNC_SIZE,
}

# --- firmware revision gates (the host must know the unit's firmware revision) ---
REV_RATE_COMMAND = 1.06     # rev > 1.06: GET_DESCRIPTIONS after INFO, ACQUIRE_AT_RATE
REV_COMPRESSED = 3.0        # rev >= 3.0: delta-compressed DATA, master rate fixed at 10 kHz
REV_FLAG_3_09 = 3.09        # a further revision boundary of unknown significance
DEFAULT_REVISION = 3.09

# --- data layout -----------------------------------------------------------
MAX_AMPLIFIERS = 4
CHANNELS_PER_AMP = 70        # 64 EEG + 4 bipolar + 2 high-level ("0x46")
BLOCK_WORDS = 72             # per amp per sample, raw format: counter, 70 channels, status
COMPRESSED_VALUES = 71       # per amp per sample, compressed format: 70 channels + status
AUX_CHANNELS = 28            # trigger + 16 DC + 8 pressure/flow + OxStatus + HR + SpO2 ("0x1c")
TOTAL_CHANNELS = MAX_AMPLIFIERS * CHANNELS_PER_AMP + AUX_CHANNELS   # 308 ("0x134")
DELTA_ESCAPE = -0x8000       # int16 marker: a full 32-bit value follows

SAMPLE_RATES = (100, 200, 250, 500, 1000, 1250, 2000, 2500, 5000, 10000)  # capabilities XML
MASTER_RATE_MIN = 5000
MASTER_RATE_MAX = 10000

# Volts per count = VPB_NUMERATOR_UV / DCGain / 1e6 once DESCRIPTIONS arrived
VPB_NUMERATOR_UV = 0.2980232238769531   # = 5 V / 2**24 expressed in uV
NEW_DIGITAL_BOARD_PN = "8548"           # DBPN that selects the second impedance formula


class AuxTag(IntEnum):
    """Tag byte of a 5-byte AUX sub-record."""
    DC = 0x01              # 4 bytes -> aux 1..4
    PRESSURE_FLOW = 0x82   # 2 x u16 -> aux 17, 18
    OXIMETER = 0x77        # status bits, u16 pulse, u8 SpO2 -> aux 25..27
    IDLE = 0x60            # ignored


class OxStatus(IntEnum):
    """Signal quality that the oximeter reports."""
    GOOD = 0
    MARGINAL = 1
    POOR = 2
    OFF = 3


class Button(IntEnum):
    """Byte 2 of an amplifier status word: headbox impedance buttons."""
    NONE = 0
    UP = 1        # in impedance mode: next threshold
    DOWN = 2      # in impedance mode: previous threshold, otherwise: enter impedance mode
    EXIT = 3      # leave impedance mode


IMPEDANCE_THRESHOLDS_KOHM = (2.0, 2.5, 5.0, 10.0, 20.0, 50.0)
IMPEDANCE_THRESHOLD_CODES = (0x02, 0x04, 0x08, 0x10, 0x20, 0x40)
DEFAULT_THRESHOLD_INDEX = 2                                      # 5 kOhm
IMPEDANCE_LED_PERIOD = 6                                         # LEDs refreshed every 6th packet

# --- discovery / IP configuration ------------------------------------------
BEACON_SIZE = 0xA8


class BeaconCommand(IntEnum):
    """Word 0 of a 0xa8-byte record sent to CONFIG_PORT."""
    SET_NETWORK = 1             # name, DHCP, IP, mask, gateway
    SET_NETWORK_AND_SERIAL = 3  # as 1, plus new serial number at +0x9c
    SET_OPTIONS = 4             # option flags at +0x10, PIN at +0x0c


class OptionFlags(IntFlag):
    """Beacon word +0x9c (low 16 bits = PIN) (device option settings)."""
    PIN_ENABLED = 0x10000
    DISPLAY_LOGGING = 0x20000
    SERVICE_LOGGING = 0x40000
    SATURATION_REDUCTION = 0x80000


FIRMWARE_OPTIONS_MIN = 0x107    # option changes (SET_OPTIONS) need beacon firmware word >= 0x107

# --- channel map --------------------------------------------------------------


@dataclass(frozen=True)
class Channel:
    """Fixed properties of one channel."""
    id: int                  # channel number 0..307
    name: str
    kind: str                # eeg, bipolar, highlevel, trigger, dc, pressure, flow, oxstatus, hr, spo2
    unit: str
    headbox: Optional[int]   # 1..4 for amplifier channels, None for aux
    range: Tuple[float, ...] = ()

    @property
    def amplifier(self) -> Optional[int]:
        """Index of the amplifier, or ``None`` for auxiliary channels."""
        return None if self.headbox is None else self.headbox - 1

    @property
    def is_aux(self) -> bool:
        """Whether the channel belongs to no amplifier."""
        return self.headbox is None

    @property
    def amp_channel(self) -> Optional[int]:
        """0..69 inside the amplifier block."""
        return None if self.is_aux else self.id % CHANNELS_PER_AMP

    @property
    def aux_index(self) -> Optional[int]:
        """Position among the auxiliary channels, or ``None``."""
        return self.id - MAX_AMPLIFIERS * CHANNELS_PER_AMP if self.is_aux else None


def _build_channels():
    """Build the table of all channels."""
    ch = []
    for hb in range(MAX_AMPLIFIERS):
        base = hb * CHANNELS_PER_AMP
        for i in range(64):
            ch.append(Channel(base + i, str(hb * 64 + i + 1), "eeg", "V", hb + 1, (0.4, 0.0019)))
        for i in range(4):
            ch.append(Channel(base + 64 + i, f"BP {hb * 4 + i + 1}", "bipolar", "V", hb + 1, (0.4, 0.0019)))
        for i in range(2):
            ch.append(Channel(base + 68 + i, f"HL {hb * 2 + i + 1}", "highlevel", "V", hb + 1, (5.0,)))
    a = MAX_AMPLIFIERS * CHANNELS_PER_AMP
    ch.append(Channel(a, "Trigger", "trigger", "", None))
    for i in range(16):
        ch.append(Channel(a + 1 + i, f"External DC {i + 1}", "dc", "V", None, (2.0, 20.0)))
    for i in range(4):
        ch.append(Channel(a + 17 + 2 * i, f"External Pressure {i + 1}", "pressure", "cmH2O", None, (128.0,)))
        ch.append(Channel(a + 18 + 2 * i, f"External Flow {i + 1}", "flow", "cmH2O", None, (16.0,)))
    ch.append(Channel(a + 25, "OxStatus", "oxstatus", "", None))
    ch.append(Channel(a + 26, "HR", "hr", "BPM", None))
    ch.append(Channel(a + 27, "SpO2", "spo2", "%", None))
    return tuple(ch)


CHANNELS: Tuple[Channel, ...] = _build_channels()
CHANNELS_BY_NAME = {c.name: c for c in CHANNELS}
assert len(CHANNELS) == TOTAL_CHANNELS
