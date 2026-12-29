"""Siesta / SynAmps Wireless protocol constants.

See docs/protocols/siesta.md for the protocol specification.
"""

from enum import IntEnum, IntFlag

# --- transport -------------------------------------------------------------
REGISTER_PORT = 5709     # UDP, device side; host sends its 8-byte "rego" here

# Host-side sockets are all bound to port 0 (ephemeral) and announced to the
# device in the rego packet.

CONTROL_PACKET_MAX = 0x204   # recv size for control replies
MONTAGE_REPLY_SIZE = 0x108   # recv size for RM/WM replies
DATA_PACKET_SIZE = 0x202     # recv size on the data socket
DATA_WORDS = 256             # 16-bit words of sample stream per data packet
DATA_SEQ_OFFSET = 0x200      # u16 packet sequence number after the 512 data bytes

# --- timing (recommended host behaviour) ------------------------------------
HEARTBEAT_INTERVAL_S = 5.0     # 'HB' every 5000 ms
COMMAND_TIMEOUT_S = 5.0        # unanswered command is re-sent after 5000 ms
STUDY_TIME_INTERVAL_S = 2.0    # 'ST' every 2000 ms while ambulatory-recording
STATUS_POLL_INTERVAL_S = 300.0  # 'GS' every 300 000 ms while streaming
LOOP_WAIT_S = 0.035            # host event-loop granularity

MAX_LOST_PACKETS = 19          # gaps > 0x13 packets force a total resync
RESYNC_BUFFER_WORDS = 40000    # words buffered while hunting for a frame header


def code2(name: str) -> int:
    """Opcode value of the two-character name ``'name'`` (first character in
    the high byte). Opcodes are sent as little-endian ``uint16``, so
    ``'GS'`` = 0x4753 appears on the wire as ``53 47``."""
    raw = name.encode("ascii")
    if len(raw) != 2:
        raise ValueError(f"opcode must be 2 ASCII characters, got {name!r}")
    return int.from_bytes(raw, "big")


def code2_str(value: int) -> str:
    """Return a two-letter code as text."""
    raw = (value & 0xFFFF).to_bytes(2, "big")
    return raw.decode("ascii") if all(32 <= b < 127 for b in raw) else f"0x{value & 0xFFFF:04X}"


class Opcode(IntEnum):
    """Second u16 of every control packet."""
    GLOBAL_STATUS = code2("GS")      # status request (4 B) / status block (20 B)
    DISK_INFO = code2("DI")          # disk (flash card) info
    REQUEST_MONTAGE = code2("RM")    # read montage
    WRITE_MONTAGE = code2("WM")      # write montage chunk (264 B)
    MONTAGE_FUNCTION = code2("MF")   # montage function (variable)
    DATA_RECORD = code2("SR")        # radio-stream / ambulatory-record switch
    HEARTBEAT = code2("HB")          # host heartbeat
    DISABLE_RADIO = code2("DR")      # switch the radio off
    CAL_VOLTAGE = code2("CV")        # calibration voltage
    IMPEDANCE = code2("IO")          # impedance mode
    CAL_SIGNAL = code2("CO")         # calibration signal on/off
    DEVICE_TIME = code2("TD")        # read clock (4 B) / set clock (16 B)
    TIME_SYNC = code2("TI")          # time sync (14 B)
    STUDY_TIME = code2("ST")         # study (recording) time
    EVENT = code2("UE")              # unsolicited device event (e.g. "Button Event"), device -> host


OPCODE_NAMES = {
    Opcode.GLOBAL_STATUS: "global status", Opcode.DISK_INFO: "disk info",
    Opcode.REQUEST_MONTAGE: "read montage", Opcode.WRITE_MONTAGE: "write montage",
    Opcode.MONTAGE_FUNCTION: "montage function", Opcode.DATA_RECORD: "data/record switch",
    Opcode.HEARTBEAT: "heartbeat", Opcode.DISABLE_RADIO: "disable radio",
    Opcode.CAL_VOLTAGE: "calibration voltage", Opcode.IMPEDANCE: "impedance mode",
    Opcode.CAL_SIGNAL: "calibration signal", Opcode.DEVICE_TIME: "device time",
    Opcode.TIME_SYNC: "time sync", Opcode.STUDY_TIME: "study time",
    Opcode.EVENT: "device event",
}


class DataRecordFlags(IntFlag):
    """Argument of 'SR'."""
    OFF = 0x00
    AMBULATORY = 0x08     # record to the on-board flash
    RADIO = 0x10          # stream samples to the host


class StatusFlags(IntFlag):
    """'GS' reply STATUSFLAGS word."""
    AMBULATORY_RECORDING = 0x0008   # on-board recording active
    STREAMING = 0x0010              # radio stream active
    STUDY_EXISTS = 0x0100           # a study is stored on the unit


class State(IntEnum):
    """Recommended host session states."""
    START = 0
    REGISTER = 1
    MONTAGE_WRITE_WAIT = 2
    MONTAGE_READ_WAIT = 3
    IDLE = 4
    COMMAND = 5
    DATA_OFF_WAIT = 6
    DATA_ON_WAIT = 7
    DATA = 8
    IDLE_WAIT = 9
    NCOMMAND = 10
    DCOMMAND = 11
    FLASH_ON_WAIT = 12
    FLASH_OFF_WAIT = 13
    DEV_INFO_WAIT = 14
    DEV_INFO_UPDATE = 15
    GLOBAL_STATUS_WAIT = 16


class RecordType(IntEnum):
    """Montage record tags."""
    DEVICE_INFO = 0x100       # device info (name)
    PATIENT_INFO = 0x101      # patient info
    CHANNEL = 0x102           # channel
    GROUP = 0x103             # rate/range group
    CALIBRATION = 0x105       # calibration table
    STUDY_INFO = 0x106        # study info
    MONTAGE_INFO = 0x10B      # montage name/description
    SLEEP_ANALYSIS = 0x10C    # sleep-analysis settings
    ENCODING_FORMAT = 0x10E   # sample encoding
    END = 0xFFFF              # end marker


class MontageFunction(IntEnum):
    """Function ids inside an 'MF' packet."""
    CONFIGURE = 1       # apply the records that follow (channel + calibration, device name)
    DEVICE_INFO = 3     # read device info; reply function id is 0x8003
    REPLY = 0x8000      # OR-ed into the function id of a reply


MONTAGE_MAX_WORDS = 0xC00      # largest montage image (3072 words)
MONTAGE_CHUNK_WORDS = 0x80     # 128 words per RM/WM chunk
MAX_MONTAGE_CHANNELS = 0x34    # channel records per montage
MAX_GROUPS = 0x3C
MAX_CAL_RECORDS = 0x3C

# --- sample stream ---------------------------------------------------------
FRAME_SYNC = 0x005A            # first header word of every frame
FRAME_HEADER_WORDS = 3         # sync + u32 frame counter (LE word pair)
BLOCKS_PER_FRAME = 16          # natural sub-frame block size for delivery
NUM_SLOTS = 60                 # output slots
SLOT_POSITION = 32             # step table 0x80/0x84/0xA0/0xC0 -> 0..3
SLOT_PULSE = 33                # pulse: values > 500 read as 0
SLOT_SPO2 = 34                 # SpO2: values > 120 read as 0
SLOT_FIRST_KIND5 = 35          # channels of kind 5 fill slots 35.. in montage order
SLOT_FIRST_KIND4 = 50          # channels of kind 4 fill slots 50..
SLOT_KIND6 = 59                # the single kind-6 channel (pleth); its sign is inverted
PULSE_MAX = 500.0
SPO2_MAX = 120.0
POSITION_STEPS = (0x80, 0x84, 0xA0, 0xC0)

# Group "kind" -> full-scale value
GROUP_FULL_SCALE = {3: 1.0, 4: 1.0, 5: 20.0}
GROUP_FULL_SCALE_DEFAULT = 3.0
SLOT_51_58_EVEN_SCALE = 12.0 / 65536.0    # slots 52,54,56,58
SLOT_51_58_ODD_SCALE = 140.0 / 65536.0    # slots 51,53,55,57

IMPEDANCE_TEST_PARAM = 0x78    # second field of 'IO'
CAL_VOLTAGE_IMPEDANCE = (0x14, 0x80)   # 'CV' sent before entering impedance mode
CAL_VOLTAGE_SIGNAL = (10, 0x400)       # 'CV' sent before the calibration signal
IMPEDANCE_GROUP_MASKS = (0x000000FF, 0x0000FF00, 0x00FF0000, 0xFF000000)  # 8 electrodes at a time
