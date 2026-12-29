"""NuAmps / ScanLT protocol constants. See docs/protocols/nuamps.md."""

from enum import IntEnum
from typing import Tuple

# --- USB identity ------------------------------------------------------------
VENDOR_ID = 0x0B6E
PRODUCT_ID = 0x1B8B   # same ID for NuAmps and ScanLT; the model word in the info block tells them apart
# WinUSB device-interface GUID
INTERFACE_GUID = "{01526A39-CD51-4D92-A42F-0276B8511791}"
DEVICE_CLASS_GUID = "{4BA31B53-556E-4865-81F7-A6865AF63C84}"  # "Neuroscan USB Devices"
INTERFACE_NUMBER = 0  # interface 0, alternate setting 0

# Host read size for the data pipe: 0x4000 rounded down to a multiple of wMaxPacketSize
READ_CHUNK = 0x4000

# --- framing -------------------------------------------------------------------
SOF = 0xAA            # every packet starts with 0xAA
EOF = 0x55            # trailing byte (end token)
HEADER_LEN = 3        # SOF, type, payload length
OVERHEAD = 4          # SOF + type + len + EOF: total size = len + 4


class Cmd(IntEnum):
    """Host -> device packet types (bulk OUT). Names describe their likely purpose."""
    SET_RATE = 0x01          # payload: 1 byte; 0x03 then rate code 0x04 during start (likely sample rate)
    START = 0x02             # payload: none; sent last in the start sequence
    STOP = 0x03              # payload: none
    SET_TRIGGER_MODE = 0x05  # payload: 1 byte; 3 with trigger channel, 4 without
    LCD_TEXT = 0x08          # payload: 16 display bytes
    ANALOG_MODE = 0x0A       # payload: 2 bytes; acquisition 80 80 / impedance C9 8m / off 00 00
    UNKNOWN_0B = 0x0B        # purpose unknown; payload 1 byte 0x00, sent between the two SET_RATE packets
    READ_INFO = 0x0D         # payload: offset, count


class Rx(IntEnum):
    """Device -> host packet types (bulk IN)."""
    SAMPLES = 0x04           # 40 x 24-bit samples + status + counter
    TRIGGER = 0x06           # trigger-port bytes + counter
    LCD = 0x08               # length byte ignored, payload is always 1 byte
    INFO = 0x0D              # info/EEPROM block chunk
    ERROR = 0x14             # device error report; a run of them means the link should be reset
    UNKNOWN_16 = 0x16        # meaning unknown; safe to ignore


class Model(IntEnum):
    """Model word at info-block offset 0x11; also selects the channel map."""
    NUAMPS = 0x1C0D   # 7181 - default when the model is not known
    SCANLT = 0x1B9D   # 7069


class AnalogMode(IntEnum):
    """Selects the injected test signal (see packets.cmd_analog_mode)."""
    IMPEDANCE_9V = 0     # standard impedance mode
    IMPEDANCE_4V5 = 1
    IMPEDANCE_2V25 = 2
    NORMAL = 3           # "1 kHz" on the LCD


# Drive voltage U in the impedance formula, per AnalogMode
IMPEDANCE_DRIVE_V = {0: 9.0, 1: 4.5, 2: 2.25, 3: 9.0}
IMPEDANCE_SERIES_MOHM = 100.0     # R_u = 100 MOhm series resistance
IMPEDANCE_FREQ_HZ = 30.0          # injected sine
IMPEDANCE_INVALID_OHM = 250000.0  # value reported for unusable channels
IMPEDANCE_MAX_PP_UV = 1e7         # channels with peak-to-peak above this are ignored
IMPEDANCE_HISTORY_BLOCKS = 5      # rolling buffer of 5 x 200-sample blocks

# --- acquisition ---------------------------------------------------------------
NUM_CHANNELS = 40
TRIGGER_CHANNEL = 40       # index of the trigger channel after the 40 signal channels
SAMPLE_RATE = 1000         # fixed
RATE_CODE_1000HZ = 4       # the only known rate code
RATE_PRELUDE = 3           # first SET_RATE payload in the start sequence
TRIGGER_MODE_ON = 3        # SET_TRIGGER_MODE payload when the trigger channel is enabled
TRIGGER_MODE_OFF = 4       # forced when the trigger channel is disabled
SAMPLES_PER_BLOCK = 200    # block size used for impedance evaluation
SAMPLE_PAYLOAD_LEN = 0x7A  # 122 = 40*3 + status + counter
SAMPLE_INVALID = 0x7FFFFFFF  # stored for a sample whose bit 0 is set

UV_PER_LSB = 0.06274       # 6.274e-8 V; 2**22 LSB = 0.263 V full range
RANGE_V = 0.263            # peak-to-peak range (+-131.5 mV)

# Status byte (payload[120]) bits; active low. Mapped into the trigger word.
STATUS_SYNC1_N = 0x40      # clear -> trigger |= 1   (SYNC1 input)
STATUS_SYNC2_N = 0x10      # clear -> trigger |= 2   (SYNC2 input)

# Error-packet reconnect rule: more than 10 consecutive errors and >0.5 s since
# the last good packet.
ERROR_RECONNECT_COUNT = 10
ERROR_RECONNECT_S = 0.5

# Trigger restoration window: a lost stim code is re-applied if it reappears
# within 0x8f samples.
TRIGGER_RESTORE_WINDOW = 0x8F

# --- info block ----------------------------------------------------------------
INFO_BLOCK_SIZE = 0x100    # 256 bytes
INFO_CHUNK = 0x30          # bytes requested per READ_INFO
INFO_POLL_TRIES = 100      # reads attempted per request, 1 ms apart
INFO_OFF_MODEL = 0x11      # u16 LE, Model
INFO_OFF_SERIAL = 0x13     # u16 LE
INFO_OFF_PRODUCTION = 0x15  # u8, months since 2000-01 (year = 2000 + v // 12, month = v % 12)
INFO_OFF_CALIBRATION = 0x23  # LSB-first bitstream, 40 x (15-bit offset, 20-bit reference)
CAL_OFFSET_BITS = 15
CAL_REFERENCE_BITS = 20

# --- timing (milliseconds the host waits) ----------------------------------------
DELAY_AFTER_STOP_MS = 200
DELAY_AFTER_OPEN_MS = 200      # between stop and info read
DELAY_START_MS = (100, 100, 150, 150, 100, 250)  # after each packet of the start sequence
DELAY_ANALOG_MODE_MS = 200
DELAY_LCD_MS = 200
DRAIN_SLEEP_MS = 10            # pause before every drain read

# --- channel order -------------------------------------------------------------
# Logical channel i (electrode i+1) is wire slot MAP[i]; index 40 is the trigger channel.
CHANNEL_MAP_NUAMPS: Tuple[int, ...] = (
    39, 23, 1, 0, 38, 37, 13, 3, 18, 2, 12, 29, 25, 32, 24, 28, 15, 5, 19, 4,
    14, 31, 27, 33, 26, 30, 11, 17, 7, 20, 6, 16, 10, 9, 34, 8, 36, 35, 22, 21, 40)
CHANNEL_MAP_SCANLT: Tuple[int, ...] = (
    1, 0, 3, 2, 5, 4, 7, 6, 9, 8, 11, 10, 13, 12, 15, 14, 17, 16, 18, 19,
    20, 34, 22, 21, 25, 24, 27, 26, 29, 28, 31, 30, 32, 33, 23, 38, 39, 37, 36, 35, 40)


def channel_map(model: int) -> Tuple[int, ...]:
    """Return the position in the packet of each logical channel for a model."""
    return CHANNEL_MAP_NUAMPS if model == Model.NUAMPS else CHANNEL_MAP_SCANLT


# --- LCD -----------------------------------------------------------------------
LCD_WIDTH = 16
LCD_BLANK = 0x20
# ASCII -> display code for 0x00..0x7F. Printable ASCII
# maps to itself except '\\' and '{|}' (blank); 0x7E '~' -> 0xE9; 0x14/0x15/0x18/0x19 are glyphs.
LCD_CHARMAP = bytes.fromhex(
    "2020202020202020202020202020202020202020fefd2020d9da202020202020"
    "202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f"
    "404142434445464748494a4b4c4d4e4f505152535455565758595a5b205d5e5f"
    "606162636465666768696a6b6c6d6e6f707172737475767778797a202020e920")
LCD_TEXT_NORMAL = "1 kHz"
LCD_TEXT_IMPEDANCE = "Impedance Test"
