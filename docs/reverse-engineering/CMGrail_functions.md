# CMGrail.dll — Function Reference & Operational Documentation

> **Target:** `CMGrail.dll` — Compumedics Grael acquisition device driver (v9.0.1.0, `x86_64`, ImageBase `0x180000000`)  
> **SHA-256:** `e9917edb3b1cd8c33798b4ae760bd0022bcf3dfe076fe61eac0f24f0518c784a`  
> **Basis:** Static analysis via REA `7.0.0` (`ev_7804ae0a...`, `ev_0dbbccf8...`, `ev_a949e3fd...`, `ev_1ff2bac4...`), embedded COM TypeLib (`CMGrailLib`), MSVC RTTI, and Ghidra `12.2` decompilation ([decompiled_core.c](decompiled/decompiled_core.c), [decompiled_com.c](decompiled/decompiled_com.c)).

---

## 1. DLL Entry Points (PE Exports)

Standard ATL in-process COM server exports (`ev_0dbbccf808fee4a5ac07ee4b734f4856d28dad2aa956212624d183e24dc32d4d`):

| Export | Address | Operation |
|---|---|---|
| `DllCanUnloadNow` | `0x18001d450` | Returns `S_OK` when `CCMGrailModule` lock count is `0`, `S_FALSE` otherwise. |
| `DllGetClassObject` | `0x18001d480` | Creates class factories for `CmpDevice`, `Channel`, and `CMDevCustomCtrl`. |
| `DllRegisterServer` | `0x18001d5f0` | Executes embedded `REGISTRY` scripts `#101`–`#104`, registers TypeLib `{8C16359E-C5B0-47EA-A557-AED87837473F}`, and registers the `Compumedics Device Drivers` component category `{AD174496-085B-41E5-AE38-3524BC815D69}`. |
| `DllUnregisterServer` | `0x18001d850` | Reverses COM/TypeLib/category registration. |

---

## 2. `CCmpDevice` — Primary Device COM Coclass

**CLSID:** `{BCF88033-3C9F-41DD-A4AF-CADCB639A9D3}` (`CMGrail.CmpDevice.1`)  
**Primary Vtable:** `ATL::CComObject<CCmpDevice>::vftable` (`0x180039a50`)

### 2.1 `ICmpDevice` Interface (`{1BD48253-2754-4AC6-96F5-48FA765B0D63}`)

| Vtbl Slot | Method | Address | Operation |
|---:|---|---|---|
| 7 | `Connect(bstrConnectStr)` | `0x18001d900` | Stores the connection string (device IP/ID) at `this+0x300`, allocates and initializes all **77** (`0x4D`) `CChannel` COM objects (`this+0x98[0..76]`), creates the hidden ATL notification window, and starts `CGrailThread` (`this+0x308`). |
| 8 | `get_TotalChannels(pVal)` | `0x18001dd60` | Writes constant **`77` (`0x4D`)** to `*pVal` and returns `S_OK`. |
| 9 | `get_Channel(nIndex, pVal)` | `0x18001dd70` | Validates `nIndex <= 76` (`0x4C`, otherwise returns `0x57`). Calls `QueryInterface(IID_IDeviceChannel)` on `m_channels[nIndex]`. |
| 10 | `ReadData(ppData)` | `0x18001ddb0` | Thin wrapper that forwards directly to `ICmpDeviceExtensions::ReadData(&dummyTicks, ppData)` (`0x18001e7b0`). |
| 11 | `EnableData(bEnable)` | `0x18001dde0` | Allocates a `CCommand` (type `3`, payload `(int)bEnable`) and pushes it onto `CGrailThread`'s command queue (`FUN_180032920`) to start or stop data streaming. Returns `S_FALSE` (`1`) if `CGrailThread` is not initialized. |
| 12 | `get_BlocksPerSecond(pVal)` | `0x18001de60` | Writes constant **`16` (`0x10`)** blocks/second to `*pVal` and returns `S_OK`. |
| 13 | `GetCapabilities(pbstrCaps)` | `0x18001de70` | Returns a newly allocated `BSTR` containing the embedded 77-channel `<PSGCAPABILITIES version="1">` XML ([capabilities.xml](capabilities.xml), `.rdata` at `0x18003c1f0`). |
| 14 | `GetStatus(bstrAttr)` | `0x1800017f0` | No-op stub returning `S_OK` (`0`). |
| 15 | `SetCalChannel(nID)` | `0x18001dee0` | Forwards channel index `nID` to `CGrailThread::SetCalChannel` (`0x18002d8e0`) if the thread is active. |
| 16 | `GetCalValue(pVal)` | `0x18001df00` | Returns the most recent calibration value cached at `*(float*)(this + 0x314)`. |
| 17 | `ExecuteCommand(bstrCommand)` | `0x1800017f0` | No-op stub returning `S_OK` (`0`). |
| 18 | `EnableImpedance(nEnable)` | `0x18001df10` | Calls `FUN_18002d6f0(m_thread, 0|1)` to disable or enable hardware impedance testing (enabling requires capability flag `this+0x338 != 0`), updating local flag `this+0x339`. |
| 19 | `ReadImpedance(ppImp)` | `0x18001df70` | Retrieves the latest FFT-computed electrode impedance values from `CGrailThread` as a `SAFEARRAY(float)`. |
| 20 | `get_Attribute(name, pVal)` | `0x18001dfb0` | Returns device/driver metadata `VARIANT`s for attribute names including `DriverName` (`"Grael PSG"`), `DeviceName` (`"Grael PSG (%d)"`), `Delay`, `HasCustomDialog`, `CustomSettings`, `DCCoupled`, `RangeInMilliVolts`, `CalSignal`, `ImpedanceThreshold`, and `CustomConfig`. |
| 21 | `put_Attribute(name, newVal)` | `0x18001e3a0` | Updates mutable attributes (`CalSignal`, `ImpedanceThreshold`, `CustomSettings`, `CustomConfig`, etc.). Also implements `"Free-STriggerResponse"`, which frees heap-allocated `STriggerResponse` structs posted via event `13`. |
| 22 | `get_Configuration(pVal)` | `0x180004470` | Returns `E_NOTIMPL` (`0x80004001`). |
| 23 | `put_Configuration(bstrXml)` | `0x18001e600` | Instantiates MSXML `DOMDocument` via `CoCreateInstance`, calls `loadXML(bstrXml)`, and parses `<DEVICE>` / `<CHANNELS>` / `<CHANNEL>` settings via `FUN_180020a90` (sample rate, range, HP filter, offset mode, steps, external DC config), pushing a `CConfigCmd` to `CGrailThread`. |

### 2.2 `ICmpDeviceExtensions` Interface (`{84387143-7E2C-4EB0-AE89-45B3AFEF3B9C}`)

**Vtable:** `ATL::CComContainedObject<CCmpDevice>::vftable` (`0x1800398e8`)

| Vtbl Slot | Method | Address | Operation |
|---:|---|---|---|
| 7 | `ReadData(ArrivalTicks, ppData)` | `0x18001e7b0` | Captures `GetTickCount()` into `*ArrivalTicks`. Checks `FUN_180027fd0` for queued data; pops the next block via `FUN_180029f80`. Lazily allocates a reusable 1-based `SAFEARRAY(VT_R4)` (`this+0x328`), copies `m_blockFloats * 4` bytes into it, records block metadata (`this+0x314`) and tick timestamp (`this+0x318`), and returns the array. |
| 8 | `ReadDataEx(ppData)` | `0x18001e8e0` | Same block dequeue and copy as `ReadData`, but allocates a **fresh** `SAFEARRAY(VT_R4)` (`lLbound = 1`) on every call instead of reusing an internal buffer. Returns `NULL` when no block is ready. |
| 9 | `ReadEEGEvent(...)` | `0x180004470` | Returns `E_NOTIMPL` (`0x80004001`). |

---

## 3. `CChannel` — Per-Channel Configuration Coclass

**CLSID:** `{C468778A-7245-489A-B721-C811C219E00F}` (`CMGrail.Channel.1`)  
**Interface:** `IDeviceChannel` (`{5BFCEDD7-9B74-4AC7-A91D-EA7EABE6FE48}`), `ATL::CComObject<CChannel>::vftable` (`0x1800396a8`)

| Vtbl Slots | Property | Addresses (get / put) | Operation |
|---:|---|---|---|
| 7 / 8 | `Type` | `0x180002270` / `0x1800022a0` | Gets/sets channel type enum (`0` = analog/EEG/DC, `3` = Trigger, etc.). |
| 9 / 10 | `SampleRate` | `0x1800022b0` / `0x1800022c0` | Gets/sets channel sampling rate in Hz (`0, 16, 32, 64, 128, 256, 512, 1024, 2048`). |
| 11 / 12 | `InputRange` | `0x1800023a0` / `0x1800023c0` | Gets/sets full-scale input range (in Volts, e.g., `0.001`–`0.5` for EEG, `2.0`–`20.0` for ExtDC). |
| 13 / 14 | `HPFilter` | `0x1800025f0` / `0x180002620` | Gets/sets high-pass filter cutoff frequency (Hz). |
| 15 | `LPFilter` | `0x180002660` | Read-only low-pass filter cutoff frequency. |
| 16 / 17 | `Attribute` | `0x180002670` / `0x180002670` | Stub / shared handler for per-channel extended attributes. |
| 18 / 19 | `Upper` | `0x180002680` / `0x1800026f0` | Gets/sets upper physical scaling bound. |
| 20 / 21 | `Lower` | `0x1800027c0` / `0x180002840` | Gets/sets lower physical scaling bound. |
| 22 / 23 | `Calibration` | `0x180002910` / `0x1800029e0` | Gets/sets XML `<CALIBRATION>` string (`<ORDER>`, `<POINT>`, `<VALUE>`) for this channel. |
| 24 / 25 | `Name` | `0x180002a20` / `0x180002ac0` | Gets/sets channel display name (`Fp1`, `Resp Imp`, `ExtDC 1`, `Trigger`, etc.). |
| 26 / 27 | `Steps` | `0x180002b00` / `0x180002bc0` | Gets/sets discrete step count (e.g., 5 body positions or 2 oximeter states). |
| 28 / 29 | `StepLabel(nIndex)` | `0x180002c40` / `0x180002c90` | Gets/sets label string for discrete step `nIndex` (`Right`, `Supine`, `Left`, `Prone`, `Upright`, `Poor`, `Good`). |
| 30 / 31 | `RawMode` | `0x1800017f0` / `0x1800017f0` | No-op stub returning `S_OK`. |
| 32 / 33 | `Unit` | `0x180002d10` / `0x180002da0` | Gets/sets physical unit string (`V`, `N`, `%`, `bpm`, etc.). |

---

## 4. `CCMDevCustomCtrl` — ActiveX Configuration Control

**CLSID:** `{5C1A1C07-4CE3-4FEB-AF86-1166473DEA25}` (`CMGrail.CMDevCustomCtrl.1`)  
**Interface:** `ICMDevCustomCtrl` (`{6C361DCD-4C8E-41AC-8359-87F6862071AE}`), Event: `_ICMDevCustomCtrlEvents::SettingChanged(nParam)`

* Hosts an ATL Composite Control dialog (resource `DIALOG #202`, string table `#7`: `Input ID`, `Type`, `Points`, `Upper`, `Lower`, `In Use`, `Step`, `Upper/Lower`).
* `get_Settings` / `put_Settings`: Serializes/deserializes `<DEVICEINFO>` (`NAME`, `FLAGS`, `DATAQIP`, `CALWAVETYPE`, `CALDELIDX`) and `<CALRECORDS>` (`CALRECORD`: `CHAN_ID`, `TYPE`, `POINTS`, `IN_USE`, `UPPER`, `LOWER`) XML.
* `Close()`: Tears down the hosted dialog and releases COM/window resources.

---

## 5. `CGrailThread` & `CTThread` — Acquisition Engine & Protocol Loop

| Class / Function | Address | Operation |
|---|---|---|
| `CTThread::~CTThread` | `0x180032890` | Base Win32 thread wrapper destructor. |
| `CTThread::Run` / `Stop` | `0x180032a20` / `0x180032ac0` | Base thread execution and termination signaling. |
| `CGrailThread::~CGrailThread` | `0x180026d80` | Destroys socket objects, critical sections, calibration tables, and thread state. |
| `CGrailThread::Stop` | `0x18002fcb0` | Allocates a `CCommand` with opcode `0` (shutdown) and enqueues it via `FUN_180032920`. |
| `CGrailThread::Run` | `0x18002f5d0` | **Main worker thread loop:**<br>1. Calls `CoInitialize(NULL)` and initializes two critical sections (`this+0x2105a0`, `this+0x2105c8`).<br>2. Connects `CMultiSock` (`this+0x50`) to `<host>:5705` (`0x1649`) and enables `FD_READ` events.<br>3. Opens the TCP streaming socket (`this+0xa8`) via `FUN_180024d40` to `<host>:5707` (`0x164B`).<br>4. Runs `WaitForMultipleObjects` (1500 ms timeout) across 3–4 handles: `[0]` internal command queue event, `[1]` port 5705 command socket event, `[2]` port 5707 data stream event, and optional `[3]` external DC (`CDataQTcp`/`CXLink`) socket event.<br>5. Dispatches queued commands (`0` = stop/disconnect external DC, `1` = apply `CConfigCmd` via `FUN_180026fa0`, `3` = enable/disable data, etc.) and incoming packets (`FUN_18002e7c0`). |
| `CGrailThread::ApplyConfig` (`FUN_180026fa0`) | `0x180026fa0` | Scans configured channels (`0..59` + trigger `76`) to determine the maximum hardware sample rate (`256`, `512`, `1024`, or `2048` Hz), computes debounce thresholds for analog/trigger channels, allocates the sample buffer/demuxer (`0x50B8` bytes via `FUN_180021980`), initializes the FFT/impedance engine (`FUN_180032050`), and queues `CNonVolatileReadCmdPkt` + `CSetDataRateCmdPkt` packets to the amplifier. |
| `CGrailThread::ParseCalXml` (`FUN_18002c290`) | `0x18002c290` | Uses MSXML (`CoCreateInstance`) to parse `<CALIBRATION>` XML (`ORDER`, `POINT`, `VALUE`) using `"German_Germany"` / locale-aware `_wcstod_l`, builds calibration records, and writes them to EEPROM via `CNonVolatileWriteCmdPkt` (`0xDEADFACE`). |
| `CGrailThread::ProcessDataPackets` (`FUN_18002e7c0`) | `0x18002e7c0` | Drains incoming sample frames from the port `5707` TCP stream (`FUN_180024e70`):<br>- Checks patient event button (`*(int*)(pkt+0xe8)`), debounced by `1000 ms`, posting `WM_USER+0x4A` (`0x044A`), `wParam=10`.<br>- Runs a 5-state analog threshold state machine on `*(float*)(pkt+0xe0)`, posting `wParam=12`.<br>- Matches `*(float*)(pkt+0xe0)` against the voltage-to-code lookup table (`0x180059508..0x180059918`), debounces transitions, allocates an 8-byte `STriggerResponse { dwTime, iValue }`, and posts `wParam=13, lParam=ptr`.<br>- Pushes samples into the channel demuxer (`FUN_180021fd0`); when a full 1/16th-second block is ready, posts `wParam=2` (`DataReady`). |
| `CGrailThread::EnableImpedance` (`FUN_18002d6f0`) | `0x18002d6f0` | Enqueues `CSetWaveformCmdPkt` (`"SWav"`, flags `0x10` for impedance or `0` for off) and `CLoadDACCmdPkt` (`"LDac"`) to drive the impedance test signal. |

---

## 6. Grael Wire Command Packet Classes (`CGrailCmd`)

All command packets inherit from `CGrailCmd` (`vftable @ 0x180047318`, destructor `0x180026d50`) and share a **12-byte wire header** at offset `+0x10`:  
`{ uint32_t protocolId = 0x12; uint32_t deviceId; uint32_t fourCC; }`.  
Slot `[1]` of each vtable is `GetPacketSize()`.

| Class | Vtable | `GetPacketSize()` | Wire Size | FourCC Tag | Payload & Purpose |
|---|---|---|---:|---|---|
| `CGetStatusCmdPkt` | `0x180047370` | `0x180029f20` | `12 B` (`0x0C`) | `"DSts"` (`0x44537473`) | Polls Grael device status. |
| `CGetDataRateCmdPkt` | `0x180047400` | `0x180029f20` | `12 B` (`0x0C`) | `"Rate"` (`0x52617465`) | Queries current acquisition sample rate. |
| `CNonVolatileReadCmdPkt` | `0x180047388` | `0x180029f40` | `16 B` (`0x10`) | `"PROM"` (`0x50524F4D`) | `+0x1C`: `uint32_t pageIndex`. Reads a 512-byte EEPROM page. |
| `CSetDataRateCmdPkt` | `0x1800473e8` | `0x180029f60` | `20 B` (`0x14`) | `"Rate"` (`0x52617465`) | `+0x1C`: `uint32_t rate`, `+0x20`: `uint32_t mode`. Configures sampling rate (logs `"Reinitialising Grael: expected rate=%d, Actual=%d.\n"` on mismatch). |
| `CSetWaveformCmdPkt` | `0x1800473d0` | `0x180029f60` | `20 B` (`0x14`) | `"SWav"` (`0x53576176`) | `+0x1C`: `uint32_t flags` (`0x00` off, `0x04` cal, `0x10` impedance), `+0x20`: `uint32_t mode`. Controls internal waveform generator. |
| `CSetLEDCmdPkt` | `0x180047418` | `0x180029f60` | `20 B` (`0x14`) | `"ILed"` (`0x494C6564`) | `+0x1C`, `+0x20`: two 32-bit LED bitmasks for headbox impedance LEDs. |
| `CLoadDACCmdPkt` | `0x1800473b8` | `0x180029f30` | `268 B` (`0x10C`) | `"LDac"` (`0x4C446163`) | `+0x1C`: 256-byte DAC waveform LUT (copied from `.data` table at `0x180059200`). |
| `CNonVolatileWriteCmdPkt` | `0x1800473a0` | `0x180029f50` | `528 B` (`0x210`) | `"PROM"` (`0x50524F4D`) | `+0x1C`: `uint32_t pageIndex`, `+0x20`: 512-byte page. Uses magic `0xDEADFACE` for calibration pages and `0xDEADBEEF` for page 3 device flags. |
| `CSetNameCmdPkt` | `0x180047430` | `0x180029f70` | Dynamic (`+0x480`) | `"Name"` (`0x4E616D65`) | `+0x1C`: zeroed `0x460`-byte buffer holding up to 100 chars of device name. |

---

## 7. Networking Layer (`CMultiSock` & Port `5707` Stream)

| Function | Address | Operation |
|---|---|---|
| `CMultiSock::CMultiSock` | `0x180032370` | Calls `WSAStartup(0x0202, &wsaData)`, initializes socket to `INVALID_SOCKET`, and creates an auto-reset Win32 event (`CreateEventW`). |
| `CMultiSock::~CMultiSock` | `0x180032400` / `0x180032450` | Marks closing flag, signals event, calls `WSACleanup()`, frees internal buffer, and closes event handle. |
| `CMultiSock::Connect` | `0x1800324c0` | Parses wide IP string via `WSAStringToAddressW`, converts port with `WSAHtons`, and connects the socket (`connect`). |
| `CMultiSock::EnableReadEvent` | `0x1800325f0` | Binds `FD_READ` (`1`) to the internal event handle via `WSAEventSelect`. |
| `CMultiSock::Recv` | `0x180032630` | Checks `WSAEnumNetworkEvents` for `FD_READ` and reads incoming bytes via `WSARecv` (handling `WSAEMSGSIZE` `0x2738`). |
| `CMultiSock::Send` | `0x180032700` | Sends a single `WSABUF` synchronously via `WSASend`, recording `WSAGetLastError()` at `this+0x40` on failure. |
| `StreamSock::Open` (`FUN_180024d40`) | `0x180024d40` | Creates a Winsock event (`WSACreateEvent`), parses `"<ip>:5707"` via `WSAStringToAddressW`, creates a TCP socket (`WSASocketW(AF_INET, SOCK_STREAM, IPPROTO_TCP)`), and binds an ephemeral local port (`INADDR_ANY:0`). |

---

## 8. External DC Providers (`CExternalDCBase`, `CDataQTcp`, `CXLink`)

Both `CDataQTcp` (`vftable @ 0x1800470a0`) and `CXLink` (`vftable @ 0x1800476c8`) implement the 12-slot abstract interface `CExternalDCBase` (`vftable @ 0x180047208`) to supply external DC channels (`ExtDC 1`–`ExtDC 16`, IDs `60`–`75`).

| Class / Function | Address | Operation |
|---|---|---|
| `CDataQTcp::OnNetworkEvent` | `0x180023fd0` | Handles `WSAEnumNetworkEvents`: on `FD_READ` (`0x01`), loops `recv(..., 2000, 0)` and feeds bytes to parser `FUN_180023a40`; on `FD_CLOSE` (`0x20`), marks disconnected (state `9`, returns `1`); on `FD_CONNECT` (`0x10`), sends `"T0"` via `FUN_180024940` and enters state `1` (returns `2`). |
| `CDataQTcp::Configure` | `0x180024140` | Iterates configured `ExtDC` channels (`id = i + 60`), calculates per-channel decimation ratios and gain range indices (`0..3`), selects the highest active sample rate channel, and initiates `"T0"` / `"M0018"` / `"L00E000...E00F"` (16-channel scan list) setup. |
| `CDataQTcp::ReadSamples` | `0x180024510` | Resamples/interpolates buffered DataQ TCP samples into the Grael acquisition block timeline using `GetTickCount()` drift compensation. |
| `CXLink::OnNetworkEvent` | `0x180033bf0` | Handles `WSAEnumNetworkEvents` (`FD_READ` / `FD_CLOSE` / `FD_CONNECT`) for XLink TCP sessions, copying received frames into its ring buffer (`FUN_180033f50`). |
| `CXLink::Configure` | `0x180033e00` | Iterates `ExtDC` channels (`id = i + 60`), computes samples-per-block (`sampleRate / 16`) and interpolation step sizes (`4 / samplesPerBlock`). |

---

## 9. Signal Processing & Calibration (`CFFT`, `IIRFilter`, `CCalAdjust` Hierarchy)

### 9.1 Calibration Classes (`Apply(float sample)`)

| Class | `Apply` Address | Operation |
|---|---|---|
| `CCalAdjust` | `0x180001fd0` | Base linear scaling: `return sample * m_scale;` (`*(float*)(this + 0x10)`). |
| `CLinearCal` | `0x180001fe0` | Polynomial evaluation: `c[0] + sum_{k=1..order} c[k] * sample^k` (order at `this+0x6C`, coefficients at `this+0xC0`). |
| `CStepCal` | `0x180002040` | Discrete step quantizer: scans sorted threshold array (`this+0x6C`, 4x-unrolled loop) to map continuous voltage to a discrete step index (e.g., Position / Ox Status). |
| `CXLinkCal` | `0x180002100` | Affine XLink scaling: `(sample - offset) * scale` (constants at `0x180038bf0`, `0x180038bf4`). |
| `CSpO2Cal` | `0x180023390` | Clamps out-of-range SpO2 readings (`> _DAT_18004707c`) to `0.0f`; otherwise scales by `_DAT_180047028`. |
| `CPulseCal` | `0x180023370` | Maps sentinel invalid pulse value (`_DAT_180047078`) to `0.0f`; passes valid readings through unchanged. |
| `COxStatCal` | `0x180023340` | Maps oximeter status value to discrete states (`<= _DAT_180047070`, `== _DAT_180047074` -> `0`, else `1.0f`). |

### 9.2 Digital Signal Processing (`CFFT` & `IIRFilter`)

| Class / Function | Address | Operation |
|---|---|---|
| `CFFT::~CFFT` | `0x1800252b0` | Frees FFT buffers. |
| `CFFT::ApplyWindow` (`FUN_180025310`) | `0x180025310` | Applies a selectable windowing function (`switch(windowType)`) over `N` double-precision samples using `cos` and `sqrt` (Hann/Hamming/Blackman-style cosine windows). |
| `CFFT::ComputeSpectrum` (`FUN_180025770`) | `0x180025770` | Allocates temporary working memory, computes the FFT and spectral magnitude (`sqrt`) used to extract electrode impedance at the excitation frequency. |
| `IIRFilter::~IIRFilter` | `0x180030040` | Frees filter state/coefficient buffers. |
| `IIRFilter::Design` (`FUN_1800300b0`) | `0x1800300b0` | Main digital filter design routine: pre-warps cutoff frequencies with `tan`, computes analog prototype poles (`FUN_180030630`), transforms to digital biquad sections (`FUN_180030ad0`), and normalizes gain with `_hypot`. |
| `IIRFilter::ComputePoles` (`FUN_180030630`) | `0x180030630` | Computes analog prototype poles (Butterworth / Chebyshev) using `sinh`, `cosh`, `asinh`, and `pow`. |
| `IIRFilter::BilinearTransform` (`FUN_180030ad0`) | `0x180030ad0` | Applies the bilinear transform and frequency transformation to produce cascaded second-order IIR filter coefficients. |
