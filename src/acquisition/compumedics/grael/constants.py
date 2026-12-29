"""Grael protocol constants."""

from dataclasses import dataclass
from enum import IntEnum, IntFlag
from typing import Optional, Tuple

from ..common.fourcc import fourcc

# --- transport -------------------------------------------------------------
CONTROL_PORT = 5705   # UDP, commands/replies
STREAM_PORT = 5707    # TCP, sample frames
BEACON_PORT = 5710    # UDP broadcast, discovery

MAGIC = 0x12          # word 0 of every host->device packet and every reply
RETRANSMIT_S = 1.5    # re-send an unanswered command every 1500 ms
STREAM_IDLE_TIMEOUT_S = 8.0  # drop/reconnect TCP after 8 s with no data


class DeviceModel(IntEnum):
    """Word 0 of a discovery beacon."""
    GRAEL_V2 = 0x12
    GRAEL_EEG_V2 = 0x16
    GRAEL_PSG = 0x17
    GRAEL_LT = 0x18

    @property
    def label(self) -> str:
        """Name of the model."""
        return {
            0x12: "Grael v2", 0x16: "Grael EEG v2", 0x17: "Grael PSG", 0x18: "Grael LT",
        }[int(self)]


class Opcode(IntEnum):
    """Commands of the control protocol."""
    GET_STATUS = fourcc("DSts")
    NONVOLATILE = fourcc("PROM")    # read vs write by length
    SET_DATA_RATE = fourcc("Rate")
    SET_WAVEFORM = fourcc("SWav")
    LOAD_DAC = fourcc("LDac")
    SET_LEDS = fourcc("ILed")
    SET_NAME = fourcc("Name")
    IP_ADDRESS = fourcc("IpAd")     # always broadcast
    FIRMWARE_UPGRADE = fourcc("FwUp")  # not implemented


class Result(IntEnum):
    """Reply word 3."""
    OK = 0
    BAD_COMMAND = 1
    RETRY = 2            # transient: re-send the command
    BAD_PARAMETER = 3
    DEVICE_BUSY = 4      # also: the device is streaming to another host
    NO_MEMORY = 5        # transient: re-send the command
    CAL_TABLE_INVALID = 6
    NO_STROBE = 7
    STROBE_TIMEOUT = 8

    @classmethod
    def describe(cls, code: int) -> str:
        """Return the name of a result code, also of an unknown one."""
        try:
            return cls(code).name
        except ValueError:
            return f"RESULT_{code}"


class StatusFlags(IntFlag):
    """Status reply word at +0x34."""
    STREAMING = 0x01        # bit0|bit1 == 0 -> idle
    TEST_MODE = 0x02        # bit1 without bit0
    RAW_MODE = 0x04         # with bit0: raw data mode, else cooked
    CAL_DATA_BAD = 0x08
    DHCP = 0x10
    OXIMETER_PRESENT = 0x20


class Waveform(IntEnum):
    """First word of the 'SWav' payload."""
    OFF = 0x00
    CALIBRATION = 0x04    # used with param 1 after loading the square table
    IMPEDANCE = 0x10      # used with param 2, 4 or 8 after loading the sine table


DATA_RATES = (256, 512, 1024, 2048)   # master rates (power of two >= max channel rate)

# --- sample frame ----------------------------------------------------------
FRAME_SIZE = 264          # 66 little-endian 32-bit words
FRAME_WORDS = FRAME_SIZE // 4
FRAME_SYNC = 0xFFFFFFFF
NUM_FLOAT_CHANNELS = 56   # ids 0..55 at word id+2 (float32)
NUM_HW_CHANNELS = 60      # ids 56..59 at word id+3 (int32)
STATUS_WORD = 58          # int32; meaning unknown


@dataclass(frozen=True)
class Channel:
    """Fixed properties of one channel."""
    id: int
    name: str
    unit: str
    kind: str                       # "eeg", "bipolar", "dc", "discrete", "oximetry"
    rates: Tuple[int, ...]
    ranges: Tuple[float, ...] = ()
    steps: Optional[Tuple[str, ...]] = None

    @property
    def word(self) -> int:
        """Index of this channel's 32-bit word inside a frame."""
        return self.id + 2 if self.id < NUM_FLOAT_CHANNELS else self.id + 3

    @property
    def is_float(self) -> bool:
        """Whether the channel is sent as a float in volts instead of as an integer."""
        return self.id < NUM_FLOAT_CHANNELS


_EEG_RATES = (16, 32, 64, 128, 256, 512, 1024, 2048)
_OX_RATES = (16, 32, 64, 128, 256)
_EEG_RANGES = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5)

_EEG_NAMES = [
    "Fp1", "Fp2", "F7", "F3", "Fz", "F4", "F8", "T7", "C3", "Cz", "C4", "T8", "M1", "P7", "P3",
    "Pz", "P4", "P8", "M2", "O1", "O2", "E1", "Channel 23", "Channel 24", "Channel 25",
    "Channel 26", "E2", "Channel 28", "EMG1", "EMG2", "EMG3", "Channel 32",
]


def _build_channels():
    """Build the table of all channels."""
    ch = [Channel(i, n, "V", "eeg", _EEG_RATES, _EEG_RANGES) for i, n in enumerate(_EEG_NAMES)]
    bip = ["ECG", "Leg/L", "Leg/R"] + [f"Channel {i + 1}" for i in range(35, 48)]
    ch += [Channel(32 + i, n, "V", "bipolar", _EEG_RATES, _EEG_RANGES) for i, n in enumerate(bip)]
    ch += [
        Channel(48, "Resp Imp", "V", "dc", _EEG_RATES, (2.0,)),
        Channel(49, "Thor", "V", "dc", _EEG_RATES, (2.0,)),
        Channel(50, "Abdo", "V", "dc", _EEG_RATES, (2.0,)),
        Channel(51, "Pressure", "cmH2O", "dc", _EEG_RATES, (200.0,)),
        Channel(52, "Airflow", "cmH2O", "dc", _EEG_RATES, (20.0,)),
        Channel(53, "Light", "", "discrete", _EEG_RATES, steps=("Off", "On")),
        Channel(54, "Position", "", "discrete", _EEG_RATES,
                steps=("Right", "Supine", "Left", "Prone", "Upright")),
        Channel(55, "Mic", "V", "dc", _EEG_RATES, (2.0,)),
        Channel(56, "SpO2", "%", "oximetry", _OX_RATES),
        Channel(57, "Pulse", "bpm", "oximetry", _OX_RATES),
        Channel(58, "Ox Status", "", "discrete", _OX_RATES, steps=("Good", "Poor", "Off")),
        Channel(59, "Pleth", "V", "oximetry", _EEG_RATES, (2.0,)),
    ]
    return tuple(ch)


CHANNELS: Tuple[Channel, ...] = _build_channels()
CHANNELS_BY_NAME = {c.name: c for c in CHANNELS}
