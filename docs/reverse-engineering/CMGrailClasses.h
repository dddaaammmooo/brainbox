#pragma once
#include <cstdint>
#include <winsock2.h>
#include <windows.h>

// Reconstructed C++ class hierarchy from MSVC RTTI & Ghidra 12.2 vtable analysis
// Binary: CMGrail.dll v9.0.1.0 (x86_64)

namespace CMGrail {

// ============================================================================
// Calibration hierarchy (vtable: 3 virtual methods: dtor, GetType/Flags, Apply)
// ============================================================================
class CCalAdjust {
public:
    virtual ~CCalAdjust();                         // 0x180001560
    virtual uint32_t GetCalType() const;           // 0x1800017f0 (returns 0)
    virtual float Apply(float sample) const;       // 0x180001fd0 (sample * m_scale)
protected:
    void* m_nameStr;  // +0x08 (ATL CStringW)
    float m_scale;    // +0x10
};

class CLinearCal : public CCalAdjust {
public:
    ~CLinearCal() override;                        // 0x1800015c0
    uint32_t GetCalType() const override;          // 0x180001800
    float Apply(float sample) const override;      // 0x180001fe0
};

class CStepCal : public CCalAdjust {
public:
    ~CStepCal() override;                          // 0x180001620
    uint32_t GetCalType() const override;          // 0x180001810
    float Apply(float sample) const override;      // 0x180002040
};

class CXLinkCal  : public CCalAdjust { /* vftable @ 0x180038bd0 */ };
class CSpO2Cal   : public CCalAdjust { /* vftable @ 0x180046fb8 */ };
class CPulseCal  : public CCalAdjust { /* vftable @ 0x180046fd8 */ };
class COxStatCal : public CCalAdjust { /* vftable @ 0x180046ff8 */ };

// ============================================================================
// DSP: FFT (impedance calculation) & IIR Digital Filter (HP/LP filtering)
// ============================================================================
class CFFT {
public:
    virtual ~CFFT();                               // 0x1800252b0
};

class IIRFilter {
public:
    virtual ~IIRFilter();                          // 0x180030040
};

// ============================================================================
// Networking & Threading
// ============================================================================
class CMultiSock {
public:
    CMultiSock();                                  // 0x180032370 (WSAStartup 2.2, CreateEventW)
    virtual ~CMultiSock();                         // 0x180032450 / 0x180032400 (WSACleanup)
    int  Connect(const wchar_t* ip, uint16_t port);// 0x1800324c0
    int  EnableReadEvent();                        // 0x1800325f0 (WSAEventSelect FD_READ)
    int  Recv(void* buf, uint32_t len, uint32_t flags); // 0x180032630 (WSARecv)
    int  Send(const void* buf, uint32_t len);      // 0x180032700 (WSASend)
protected:
    SOCKET      m_socket;     // +0x08
    HANDLE      m_hEvent;     // +0x10
    sockaddr_in m_addr;       // +0x18
    int         m_closing;    // +0x3C
    int         m_lastError;  // +0x40
};

class CTThread {
public:
    virtual ~CTThread();                           // 0x180032890
    virtual void Stop();                           // 0x180032ac0
    virtual uint32_t Run();                        // 0x180032a20
};

class CGrailThread : public CTThread {
public:
    ~CGrailThread() override;                      // 0x180026d80
    void Stop() override;                          // 0x18002fcb0 (enqueues CCommand{0})
    uint32_t Run() override;                       // 0x18002f5d0 (main event loop: ports 5705 & 5707)
};

// ============================================================================
// External DC Input Providers (16 ExtDC channels, IDs 60..75)
// ============================================================================
class CExternalDCBase {
public:
    virtual ~CExternalDCBase();                    // 0x180025220
    // 11 pure virtual methods (vftable @ 0x180047208)
    virtual int  OnNetworkEvent() = 0;             // slot 1
    virtual void Configure(void* cfg) = 0;         // slot 2
    virtual void ReadSamples(...) = 0;             // slot 3
    virtual void Connect(...) = 0;                 // slot 4
    virtual void Disconnect() = 0;                 // slot 5
};

class CDataQTcp : public CExternalDCBase {
    // vftable @ 0x1800470a0 (TCP client for DataQ external DC module)
};

class CXLink : public CExternalDCBase {
    // vftable @ 0x1800476c8 (XLink external DC interface)
};

// ============================================================================
// Internal Thread Command Queue & Hardware Command Packets
// ============================================================================
class CCommand        { public: virtual ~CCommand(); };        // vftable @ 0x180046c88
class CConfigCmd      : public CCommand { /* @ 0x180047350 */ };
class CUpdateCalCmd   : public CCommand { /* @ 0x180047360 */ };

class CGrailCmd {
public:
    virtual ~CGrailCmd();                          // 0x180026d50
    virtual uint32_t GetPacketSize() const;        // 0x1800017f0
};

class CGetStatusCmdPkt       : public CGrailCmd { /* size 0x00C, tag "DSts" */ };
class CGetDataRateCmdPkt     : public CGrailCmd { /* size 0x00C, tag "Rate" */ };
class CNonVolatileReadCmdPkt : public CGrailCmd { /* size 0x010, tag "PROM" */ };
class CSetDataRateCmdPkt     : public CGrailCmd { /* size 0x014, tag "Rate" */ };
class CSetWaveformCmdPkt     : public CGrailCmd { /* size 0x014, tag "SWav" */ };
class CSetLEDCmdPkt          : public CGrailCmd { /* size 0x014, tag "ILed" */ };
class CLoadDACCmdPkt         : public CGrailCmd { /* size 0x10C, tag "LDac" */ };
class CNonVolatileWriteCmdPkt: public CGrailCmd { /* size 0x210, tag "PROM" */ };
class CSetNameCmdPkt         : public CGrailCmd { /* dynamic,    tag "Name" */ };

// ============================================================================
// ATL COM Coclasses
// ============================================================================
class CCMGrailModule;   // ATL CAtlDllModuleT (vftable @ 0x18003bfc8)
class CCmpDevice;       // ICmpDevice + ICmpDeviceExtensions + _DICMDevEvents + _ICMDevEvents
class CChannel;         // IDeviceChannel
class CCMDevCustomCtrl; // ICMDevCustomCtrl + _ICMDevCustomCtrlEvents (ActiveX config UI)

} // namespace CMGrail
