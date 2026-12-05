#pragma once
#include <cstdint>

// Reconstructed Compumedics Grael hardware wire protocol from CMGrail.dll v9.0.1.0
// Evidence: Ghidra 12.2 decompilation of CGrailThread (0x18002f5d0, 0x180026fa0, 0x18002e7c0)
// and C*CmdPkt vtables (0x180047318 .. 0x180047430).

namespace CMGrail {

// Network Ports (CGrailThread::Run @ 0x18002f5d0)
constexpr uint16_t GRAEL_CMD_PORT  = 5705; // 0x1649 - Command socket (CMultiSock)
constexpr uint16_t GRAEL_DATA_PORT = 5707; // 0x164B - TCP streaming data socket (FUN_180024d40)

// Wire protocol identifier (offset +0x10 in every CGrailCmd packet)
constexpr uint32_t GRAEL_PROTO_ID  = 0x00000012;

// FourCC command tags (offset +0x18 in CGrailCmd)
constexpr uint32_t CMD_TAG_GET_STATUS  = 0x44537473; // "DSts" - CGetStatusCmdPkt (12 bytes)
constexpr uint32_t CMD_TAG_DATA_RATE   = 0x52617465; // "Rate" - CGetDataRateCmdPkt (12B) / CSetDataRateCmdPkt (20B)
constexpr uint32_t CMD_TAG_PROM        = 0x50524F4D; // "PROM" - CNonVolatileReadCmdPkt (16B) / CNonVolatileWriteCmdPkt (528B)
constexpr uint32_t CMD_TAG_LOAD_DAC    = 0x4C446163; // "LDac" - CLoadDACCmdPkt (268 bytes)
constexpr uint32_t CMD_TAG_SET_WAVE    = 0x53576176; // "SWav" - CSetWaveformCmdPkt (20 bytes)
constexpr uint32_t CMD_TAG_SET_LED     = 0x494C6564; // "ILed" - CSetLEDCmdPkt (20 bytes)
constexpr uint32_t CMD_TAG_SET_NAME    = 0x4E616D65; // "Name" - CSetNameCmdPkt (dynamic size)

// Non-volatile memory (EEPROM/PROM) page header magic values
constexpr uint32_t PROM_MAGIC_CAL_PAGE   = 0xDEADFACE; // Calibration records page
constexpr uint32_t PROM_MAGIC_FLAGS_PAGE = 0xDEADBEEF; // Page 3 device flags

// Internal Win32 notification message posted from CGrailThread to CCmpDevice window
constexpr uint32_t WM_GRAEL_NOTIFY = 0x044A; // WM_USER + 0x4A

enum class GraelNotifyEvent : uint32_t {
    DataReady          = 2,   // New sample block ready for ReadData()
    PatientEventButton = 10,  // Hardware patient event button (debounced 1000 ms)
    AnalogTrigger      = 12,  // Analog threshold state-machine trigger
    TriggerResponse    = 13,  // lParam = STriggerResponse* (heap-allocated; freed via "Free-STriggerResponse")
    ExternalDCStatus   = 14,  // DataQ TCP / XLink external DC connection event (0 = connected, 4 = update)
};

#pragma pack(push, 1)

struct GrailCmdHeader {
    uint32_t protocolId; // GRAEL_PROTO_ID (0x12)
    uint32_t deviceId;   // Target device ID
    uint32_t commandTag; // FourCC tag
};

struct GetStatusCmdPkt {        // 12 bytes (0x0C)
    GrailCmdHeader hdr;         // tag = "DSts"
};

struct GetDataRateCmdPkt {      // 12 bytes (0x0C)
    GrailCmdHeader hdr;         // tag = "Rate"
};

struct SetDataRateCmdPkt {      // 20 bytes (0x14)
    GrailCmdHeader hdr;         // tag = "Rate"
    uint32_t sampleRate;        // 256, 512, 1024, or 2048 Hz
    uint32_t mode;
};

struct NonVolatileReadCmdPkt {  // 16 bytes (0x10)
    GrailCmdHeader hdr;         // tag = "PROM"
    uint32_t pageIndex;
};

struct NonVolatileWriteCmdPkt { // 528 bytes (0x210)
    GrailCmdHeader hdr;         // tag = "PROM"
    uint32_t pageIndex;
    uint8_t  payload[512];      // Begins with 0xDEADFACE (cal) or 0xDEADBEEF (page 3 flags)
};

struct LoadDACCmdPkt {          // 268 bytes (0x10C)
    GrailCmdHeader hdr;         // tag = "LDac"
    uint8_t  waveformLut[256];  // Calibration / impedance DAC waveform table
};

struct SetWaveformCmdPkt {      // 20 bytes (0x14)
    GrailCmdHeader hdr;         // tag = "SWav"
    uint32_t flags;             // 0x00 = off, 0x04 = cal signal, 0x10 = impedance
    uint32_t mode;
};

struct SetLEDCmdPkt {           // 20 bytes (0x14)
    GrailCmdHeader hdr;         // tag = "ILed"
    uint32_t ledMaskLow;
    uint32_t ledMaskHigh;
};

#pragma pack(pop)

// DataQ TCP (CDataQTcp @ 0x180023fd0) ASCII commands observed in .rdata:
//   "T0"   - Stop / initialize stream
//   "M0018" - Mode/rate configuration
//   "L00E000E001E002E003E004E005E006E007E008E009E00AE00BE00CE00DE00EE00F" - 16-channel scan list

} // namespace CMGrail
