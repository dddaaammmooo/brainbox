# CMGrail.dll Dissection & Source Reconstruction

## 1. Binary Identity & Evidence
| Field | Value |
|---|---|
| **Target** | `CMGrail.dll` — Compumedics Grael acquisition device driver (v9.0.1.0, © 2022 Compumedics Limited) |
| **SHA-256** | `e9917edb3b1cd8c33798b4ae760bd0022bcf3dfe076fe61eac0f24f0518c784a` |
| **Format / Arch** | Native PE32+ (`x86_64`, `0x8664`), ImageBase `0x180000000`, `411,936` bytes |
| **PDB Reference** | `CMGrail.pdb` (RSDS, GUID `7051d5fc-d044-44ac-852d-20e81d03592f`, age `1`) |
| **Authenticode** | Present (`Compumedics Limited`, Victoria AU; Sectigo Public Code Signing CA R36) |
| **REA Evidence IDs** | `ev_7804ae0af0dfa0dd4557926ebf6e1b551352948aa69287d8ebe3808bf33ab059` (Ghidra 12.2 overview), `ev_0dbbccf808fee4a5ac07ee4b734f4856d28dad2aa956212624d183e24dc32d4d` (exports), `ev_a949e3fdd73a2ad29e6d907b01d9476e55d6a33a8639555a263ee953d7b8e260` (imports), `ev_1ff2bac4e68b33c7546d22d12ca42b9a67aed6cd43285f047a67896fdd380270` (resources), `ev_c082124c55e7c030be05856e2051c1d3df4e1b985e16904946873e9afce5228f` (load config) |

## 2. Architecture Overview
`CMGrail.dll` is an **ATL/COM in-process server** (1,334 recovered procedures, 677 strings) that bridges Compumedics Profusion acquisition software to a **Compumedics Grael PSG/EEG amplifier** over IP (plus optional external DC modules via **DataQ TCP** or **XLink**).

### Generated Reconstruction Files
* **`CMGrail.idl`** — Complete COM TypeLib reconstruction (`ICmpDevice`, `ICmpDeviceExtensions`, `IDeviceChannel`, `ICMDevCustomCtrl`, event interfaces, `STriggerResponse`, coclass CLSIDs).
* **`GraelProtocol.h`** — Reconstructed wire protocol header (ports `5705`/`5707`, 12-byte `GraelCmdHeader`, all 9 FourCC command packets, EEPROM magic headers, Win32 notification codes).
* **`CMGrailClasses.h`** — Complete 31-class C++ hierarchy recovered from MSVC RTTI and Ghidra vtables.
* **`capabilities.xml`** — Embedded 77-channel `<PSGCAPABILITIES version="1">` XML (IDs `0`–`76`: EEG `Fp1`–`ExtDC 16`, `Trigger`, `Position`, `Pulse`, `Pleth`, `Resp Imp`, `Pressure`, `Airflow`, `Light`, `Ox Status`).
* **`decompiled/decompiled_core.c`** — 129 decompiled core functions (all vtables, Winsock callers, protocol/DSP/calibration handlers).
* **`decompiled/decompiled_com.c`** — 271 decompiled ATL/COM methods (`CCmpDevice`, `CChannel`, `CCMDevCustomCtrl`).

## 3. Grael Hardware Wire Protocol (Observed via Ghidra 12.2)
* **Ports (`CGrailThread::Run @ 0x18002f5d0`):**
  * **Port `5705` (`0x1649`)**: Command/control channel (`CMultiSock`).
  * **Port `5707` (`0x164B`)**: Streaming sample data channel (`WSASocketW(AF_INET, SOCK_STREAM, IPPROTO_TCP)` in `FUN_180024d40`).
* **Command Framing (`CGrailCmd`):**
  Every command starts with `{ uint32_t protocolId = 0x12; uint32_t deviceId; uint32_t fourCC; }`:
  * `"DSts"` (`0x44537473`, 12 B) — `CGetStatusCmdPkt`
  * `"Rate"` (`0x52617465`, 12 B / 20 B) — `CGetDataRateCmdPkt` / `CSetDataRateCmdPkt` (256 / 512 / 1024 / 2048 Hz)
  * `"PROM"` (`0x50524F4D`, 16 B / 528 B) — `CNonVolatileReadCmdPkt` / `CNonVolatileWriteCmdPkt` (512-byte EEPROM pages; calibration pages start with `0xDEADFACE`, page 3 flags start with `0xDEADBEEF`)
  * `"LDac"` (`0x4C446163`, 268 B) — `CLoadDACCmdPkt` (256-byte DAC waveform lookup table)
  * `"SWav"` (`0x53576176`, 20 B) — `CSetWaveformCmdPkt` (`flags`: `0` off, `0x04` cal, `0x10` impedance)
  * `"ILed"` (`0x494C6564`, 20 B) — `CSetLEDCmdPkt` (electrode impedance LED indicators)
  * `"Name"` (`0x4E616D65`, dynamic) — `CSetNameCmdPkt` (up to 100-char device name)
* **External DC Modules:**
  * `CDataQTcp` (`0x180023fd0`–`0x180024510`): Connects over TCP to `DATAQIP`, sends ASCII commands `"T0"`, `"M0018"`, and `"L00E000...E00F"` (16-channel scan list for `ExtDC 1`–`16`).
  * `CXLink` (`0x180032ed0`–`0x180034190`): Alternate `CExternalDCBase` implementation.
* **Data Processing & Notifications (`FUN_18002e7c0`):**
  * Samples are filtered (`IIRFilter`), calibrated (`CLinearCal`, `CStepCal`, `CSpO2Cal`, `CPulseCal`, `COxStatCal`, `CXLinkCal`), and impedance is computed via `CFFT`.
  * `CGrailThread` posts `WM_USER + 0x4A` (`0x044A`) to `CCmpDevice`'s message window (`2` = data block ready, `10` = patient event button, `12` = analog trigger, `13` = heap-allocated `STriggerResponse`, `14` = external DC status).

## 4. Limitations & Unknowns
* All findings are derived from static analysis (PE headers, embedded TypeLib/resources, RTTI, and Ghidra 12.2 decompilation); no live Grael hardware or runtime network capture was observed.
* Original `CMGrail.pdb` is absent, so local variable names and non-exported internal helper names are inferred from RTTI, TypeLib, strings, and control flow.
