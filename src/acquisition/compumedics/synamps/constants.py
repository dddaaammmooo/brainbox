"""SynAmps2 / SynAmps RT protocol constants.

See docs/protocols/synamps.md for the full specification.
"""

from enum import IntEnum
from typing import Dict, Tuple

# --- Windows access via the vendor driver --------------------------------------
DEVICE_PATH_FMT = "\\\\.\\SynAmps-{}"   # CreateFileW(GENERIC_READ|WRITE, share 0, OPEN_EXISTING)
MAX_AMPS = 8                             # device paths 0..7
MIN_PIPES = 4                            # fewer pipes = headbox on a full-speed (USB 1.1) port
PIPE_WRITE = 1                           # pipe index for commands
PIPE_READ = 3                            # pipe index for sample data and FIFO flush reads
PACKET_SIZE = 512                        # every command is a zero-padded 512-byte bulk OUT transfer
FLUSH_READ_SIZE = 0x800                  # bulk read size while flushing the FX2 FIFO
FLUSH_TIMEOUT_S = 10.0                   # give up flushing after 10 s
STREAM_READ_TIMEOUT_S = 3.0              # a block that does not arrive within 3 s is an error
SETUP_SETTLE_S = 0.1                     # pause between pre-setup and setup packet
VENDOR_SETTLE_S = 0.1                    # pause after every vendor request

# --- USB identity ------------------------------------------------------------------
SYNAMPS_VID = 0x0B6E
PID_LOADER = 0x0005                      # FX2 without firmware, waiting for the firmware download
PID_RUNNING = 0x0006                     # firmware running
INTERFACE_CLASS_GUID = "{36fc9e60-c465-11cf-8056-444553540000}"   # Windows USB device class

# High-speed configuration: interface 0 / alt 0, class 0xFF, 4 bulk endpoints in this order
# (pipe index = endpoint descriptor order). The full-speed configuration has no endpoints.
PIPE_ENDPOINTS = (0x01, 0x02, 0x81, 0x86)   # pipe 0: EP1 OUT 64, 1: EP2 OUT 512, 2: EP1 IN 64, 3: EP6 IN 512
EP_COMMAND_OUT = PIPE_ENDPOINTS[1]          # pipe 1
EP_DATA_IN = PIPE_ENDPOINTS[3]              # pipe 3

# --- firmware download (standard EZ-USB vendor requests) -------------------------------
ANCHOR_LOAD_INTERNAL = 0xA0
ANCHOR_LOAD_EXTERNAL = 0xA3
CPUCS_FX = 0x7F92                        # written first, then CPUCS_FX2, on every reset/release
CPUCS_FX2 = 0xE600
MAX_INTERNAL_ADDRESS = 0x1B3F
RECORD_SIZE = 22                         # INTEL_HEX_RECORD {u8 len, u8 0, u16 addr, u8 type, u8 data[16], u8 0}
SYN2LDR_MAIN_OFFSET = 0x980              # firmware record array in the vendor's Syn2ldr.sys
SYN2LDR_LOADER_OFFSET = 0x2EB8           # RAM loader record array in the same file

# --- stream ring of the vendor driver (STREAM_START input) -----------------------------
STREAM_PACKETS_MAX = 127                 # u32[0]: 512-byte packets per bulk IN transfer, clamped 1..127
STREAM_RING_DEFAULT = 0x800000           # u32[1] (optional): ring size, clamped 0x10000..0x2000000


def ctl_code(device_type: int, function: int, method: int, access: int = 0) -> int:
    """Build a Windows I/O control code."""
    return (device_type << 16) | (access << 14) | (function << 2) | method


def decode_ctl_code(code: int) -> Tuple[int, int, int, int]:
    """(DeviceType, Function, Method, Access)."""
    return code >> 16, (code >> 2) & 0xFFF, code & 3, (code >> 14) & 3


class Ioctl(IntEnum):
    """DeviceIoControl codes of the vendor driver. Functions 0x800..0x81D follow the
    Cypress EZ-USB general purpose driver numbering; 0x823..0x827 manage a driver-side
    ring buffer of the bulk IN stream."""
    GET_PIPE_INFO = 0x222000             # fn 0x800 BUFFERED   out 0x400 (USBD_INTERFACE_INFORMATION)
    RESET_PIPE = 0x222035                # fn 0x80D IN_DIRECT  in u32 pipe
    ABORT_PIPE = 0x22203D                # fn 0x80F IN_DIRECT  in u32 pipe
    GET_STRING_DESCRIPTOR = 0x222044     # fn 0x811 BUFFERED   (not needed for acquisition)
    BULK_READ = 0x22204E                 # fn 0x813 OUT_DIRECT in u32 pipe, out data
    BULK_WRITE = 0x222051                # fn 0x814 IN_DIRECT  in u32 pipe, "out" buffer = data
    VENDOR_OR_CLASS_REQUEST = 0x222059   # fn 0x816 IN_DIRECT  in 10-byte setup
    GET_DRIVER_VERSION = 0x222074        # fn 0x81D BUFFERED   out 6 bytes (not needed)
    STREAM_START = 0x22208C              # fn 0x823 BUFFERED   in u32 packets [, u32 ring bytes]
    STREAM_STOP = 0x222090               # fn 0x824 BUFFERED
    STREAM_READ = 0x222096               # fn 0x825 OUT_DIRECT out data
    STREAM_AVAILABLE = 0x222098          # fn 0x826 BUFFERED   out u32 bytes queued
    STREAM_READ_OVERLAPPED = 0x22209E    # fn 0x827 OUT_DIRECT overlapped variant (not needed)


# --- vendor requests on EP0 ------------------------------------------------------
class VendorRequest(IntEnum):
    """Vendor requests on the control pipe."""
    PORT_NUMBER = 0xAA                   # IN, 1 byte: amplifier/port position
    EEPROM = 0xA9                        # IN read / OUT write of the configuration EEPROM


VENDOR_INDEX = 0xBEEF                    # wIndex of every vendor request; wValue is always 0
VENDOR_RESERVED_BITS = 1                 # requestTypeReservedBits byte in the Windows setup struct (ignored)
BM_VENDOR_IN = 0xC0                      # device-to-host | vendor | device
BM_VENDOR_OUT = 0x40

# --- EEPROM image (vendor request 0xA9) --------------------------------------
EEPROM_IMAGE_SIZE = 0x52E                # 1326 bytes
EEPROM_READ_REQUEST = 0x56E              # recommended wLength for reads (image + 0x40)
EEPROM_ERASE_SIZE = 0x800                # erase = write 2048 zero bytes
EEPROM_READ_RETRIES = 10
EEPROM_READ_TIMEOUT_S = 3.0
EEPROM_HEADER = bytes.fromhex("c06e0b0500000000")   # first 8 bytes of a written image
DESCRIPTION_SIZE = 0x80
CALIBRATION_SLOTS = 70
OPTION_FULL_64 = 0xF1                    # EEPROM u32 @0x52A; anything else = 32-channel model

# --- channel model -----------------------------------------------------------
SLOTS_PER_HEADBOX = 70                   # global channel id = headbox * 70 + slot
NUM_UNIPOLAR = 64                        # slots 0..63  "1".."64"
BIPOLAR_SLOTS = range(64, 68)            # slots 64..67 "BP 1".."BP 4"
HIGH_LEVEL_SLOTS = (68, 69)              # slots 68..69 "HL 1","HL 2" (+/-5 V, isolated)
RESTRICTED_32CH_MAX_SLOT = 31            # 32-channel model: slots 0..31 only, no chaining


class ChannelType(IntEnum):
    """Kinds of inputs."""
    UNIPOLAR = 0
    BIPOLAR = 1
    HIGH_LEVEL = 2


def slot_type(slot: int) -> ChannelType:
    """Return the kind of input at a position of the headbox."""
    if slot in HIGH_LEVEL_SLOTS:
        return ChannelType.HIGH_LEVEL
    if slot in BIPOLAR_SLOTS:
        return ChannelType.BIPOLAR
    return ChannelType.UNIPOLAR


def slot_name(slot: int, headbox: int = 0) -> str:
    """Conventional channel labels: "1".."64" per headbox (continuing across headboxes),
    "BP 1".."BP 4", "HL 1", "HL 2"."""
    if slot in HIGH_LEVEL_SLOTS:
        return f"HL {slot - 67}"
    if slot in BIPOLAR_SLOTS:
        return f"BP {slot - 63}"
    return str(headbox * NUM_UNIPOLAR + slot + 1)


# --- sample rates --------------------------------------------------------------
# rate -> 16-bit code; only the low byte goes into the setup packet.
RATE_CODES: Dict[int, int] = {
    100: 0x001D, 200: 0x004F, 250: 0x0059, 500: 0x016D, 1000: 0x0377, 1250: 0x0479,
    2000: 0x077C, 2500: 0x097D, 5000: 0x137F, 10000: 0x2700, 20000: 0x4E80,
}
RATE_CODE_DEFAULT = 0x39
SAMPLE_RATES: Tuple[int, ...] = tuple(sorted(RATE_CODES))
HARDWARE_BASE_RATE = 10000               # rates < 10 kHz are acquired at 10 kHz and decimated on the host


class AmpMode(IntEnum):
    """Per-amp mode (setup struct +0x14). NORMAL is the mode for ordinary acquisition."""
    NORMAL = 1
    MODE_2 = 2
    DIRECT_RATE = 4      # rate code sent as-is even below 10 kHz
    MODE_5 = 5
    MODE_8 = 8           # status word disabled
    MODE_9 = 9


CUSTOM_MASK_MODES = (1, 2, 5, 9)          # modes that build the 20-byte block from excitation voltage

# --- control packets ("04 00 XX 00") -------------------------------------------
class ControlOp(IntEnum):
    """Operations of the control command."""
    STOP = 0x03          # stop / idle; also ends a waveform upload
    LOAD_WAVEFORM = 0x05  # precedes the 12 test-waveform packets
    START = 0x0A         # start acquisition; send to the first (master) amp only
    STOP_ALT = 0x0B      # alternative stop (not needed)
    FIFO_POLL = 0x0C     # sent before each 0x800-byte flush read


PRE_SETUP = bytes.fromhex("060a00000600")     # sent before every setup packet
FLUSH_BEGIN = bytes.fromhex("060006000a00")   # starts a FIFO flush
UNKNOWN_CMD_2 = bytes.fromhex("0202")         # purpose unknown
UNKNOWN_CMD_3 = bytes.fromhex("09 01 40 00 00 ff ff ff ff")  # purpose unknown

SETUP_LENGTH = 0x3A
MASK_LENGTH = 20
MASK_BYTE1_DEFAULT = 0xA4
EXCITATION_SCALE = 20.8                  # mask[0] = round(volts * 20.8)

# 20-byte switch masks (opcode 0x04). Byte b holds four 2-bit fields; slot s maps to byte 19 - s//4.
MASK_IMPEDANCE_ALL = bytes.fromhex("0000550055555555555555555555555555555555")
IMPEDANCE_GROUP_MASKS: Dict[int, bytes] = {
    0: bytes.fromhex("0000000099999999999999999999999999999999"),
    1: bytes.fromhex("0000000000000000000000005555555555555555"),  # slots 0..31
    2: bytes.fromhex("0000000055555555555555550000000000000000"),  # slots 32..63
    3: bytes.fromhex("0000aa0000000000000000000000000000000000"),  # bipolar electrodes, one pole
    4: bytes.fromhex("0000550000000000000000000000000000000000"),  # bipolar electrodes, other pole
}


class ImpedanceMode(IntEnum):
    """Which electrode groups an impedance measurement cycles through."""
    ALL = 0              # groups 1 -> 2 -> 3 -> 4
    UNIPOLAR = 1         # groups 1, 2
    BIPOLAR = 2          # groups 3, 4


# --- scaling --------------------------------------------------------------------
ADC_UV_PER_LSB = 0.2980232238769531       # 5e6 / 2**24 (uV at the ADC, +/-2.5 V)
DC_GAIN_RANGE = (10.0, 20.0)              # plausible headbox DC gain
AC_GAIN_RANGE = (1500.0, 4000.0)          # plausible headbox AC gain
NOMINAL_DC_GAIN = 10.0
NOMINAL_AC_GAIN = 2010.0
HIGH_LEVEL_GAIN_DIVISOR = 0.286           # HL slots use headbox_gain / 0.286
DC_RANGE_MV = 250                         # DC input range +/-250 mV

# --- impedance ------------------------------------------------------------------
IMPEDANCE_TONE_HZ = 30.0                  # test tone and DFT frequency
IMPEDANCE_TONE_STEP_HZ = 0.01430511474609375  # 15000 / 2**20; reg 0x0d/0x0e word = f / step
IMPEDANCE_THRESHOLDS_KOHM = (2.0, 2.5, 5.0, 10.0, 20.0, 50.0)  # headbox LED thresholds (manual lists 30 for the last)
IMPEDANCE_STD = (1.86e6, 10.0)            # Z[kOhm] = A_uVpp * 1e4 / 1.86e6 - 10
IMPEDANCE_RT = (3.9e6, 1.0)               # Z[kOhm] = A_uVpp * 1e4 / 3.9e6 - 1
RT_DIGITAL_BOARD_PN = "8548"              # digital board part number that selects the RT formula

# --- test waveform --------------------------------------------------------------
WAVEFORM_POINTS = 1024
WAVEFORM_PACKETS = 12
WAVEFORM_DEFAULT_AMPLITUDE = 2000         # setup struct +0x20
WAVEFORM_FULL_SCALE = 2047.0
WAVEFORM_SCALE = 0.9200000166893005
WAVEFORM_OFFSET = 0x800

# --- status word (last word of each point when enabled) ----------------------------
STATUS_DEBLOCK_BIT = 0x8000               # response bit 7 (deblocking line)


class HeadboxButton(IntEnum):
    """Status word bits 16..23 (headbox keys), meaningful during impedance tests."""
    NONE = 0
    THRESHOLD_UP = 1
    THRESHOLD_DOWN = 2
    START_STOP = 3


# Win32 error codes worth reporting with a hint
DRIVER_ERRORS = {
    5: "ERROR_ACCESS_DENIED - USB cable has probably been pulled out",
    100: "ERROR_NO_AMPLIFIERS_CONNECTED",
    0x65: "ERROR_NOT_ENOUGH_AMPLIFIERS",
    0x102: "WAIT_TIMEOUT",
    0x48F: "ERROR_DEVICE_NOT_CONNECTED",
}
