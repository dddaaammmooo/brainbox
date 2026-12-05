# Compumedics Grael Network Protocol Specification

> **Source Binary:** `CMGrail.dll` v9.0.1.0 (`x86_64`, SHA-256 `e9917edb3b1cd8c33798b4ae760bd0022bcf3dfe076fe61eac0f24f0518c784a`)  
> **Analysis Basis:** Static reverse engineering via REA `7.0.0` (`ev_7804ae0a...`, `ev_a949e3fd...`) and Ghidra `12.2` decompilation of `CGrailThread`, `CMultiSock`, `CDataQTcp`, `CXLink`, and all 9 `C*CmdPkt` classes.  
> **Note:** All wire formats, port numbers, socket types, and state transitions below are observed from static decompilation of the host driver; no live packet capture against physical Grael hardware was performed.

---

## 1. System & Network Architecture

The Grael host driver (`CGrailThread::Run @ 0x18002f5d0`) maintains **two concurrent IPv4 network channels** to the Grael amplifier plus an **optional third TCP channel** to an external DC acquisition module (DataQ TCP or XLink):

```mermaid
flowchart LR
    subgraph Host["Host PC (CMGrail.dll)"]
        COM["CCmpDevice (COM / ATL)"]
        Q["Command Queue (CCommand)"]
        GT["CGrailThread (Event Loop)"]
        MS["CMultiSock (UDP Socket)"]
        SS["Stream Receiver (TCP 2.06 MiB Ring)"]
        EXT["CDataQTcp / CXLink (TCP Socket)"]
        DSP["Demuxer + IIRFilter + CFFT + Cal"]
    end

    subgraph Grael["Compumedics Grael Amplifier"]
        CMD_EP["Control Endpoint (UDP :5705)"]
        DATA_EP["Sample Streamer (TCP :5707)"]
        PROM["Non-Volatile EEPROM"]
        DAC["Calibration / Impedance DAC"]
    end

    subgraph ExtDC["Optional External DC Module"]
        DQ["DataQ TCP / XLink (ExtDC 1-16)"]
    end

    COM -- "Enqueue CCommand" --> Q
    Q -- "Wait Handle 0" --> GT
    GT <--> MS
    MS <-- "UDP :5705 (FourCC Commands)" --> CMD_EP
    CMD_EP <--> PROM
    CMD_EP --> DAC
    DATA_EP -- "TCP :5707 (272-byte Frames)" --> SS
    SS -- "Wait Handle 2" --> GT
    GT <--> EXT
    EXT <-- "TCP ASCII / Binary" --> DQ
    GT --> DSP
    DSP -- "WM_USER+0x4A (0x044A)" --> COM
```

### Summary of Network Channels

| Channel | Driver Class / Function | Transport | Remote Port | Direction | Purpose |
|---|---|---|---:|---|---|
| **Control / Command** | `CMultiSock` (`0x1800324c0`) | **UDP** (`AF_INET`, `SOCK_DGRAM`, connected) | `5705` (`0x1649`) | Bidirectional | Status, sample rate, EEPROM read/write, DAC LUT, waveform mode, impedance LEDs, device name |
| **Sample Stream** | Stream Receiver (`0x180024d40`, `0x180024f60`) | **TCP** (`AF_INET`, `SOCK_STREAM`, `IPPROTO_TCP`) | `5707` (`0x164B`) | Device → Host | Continuous `272`-byte (`0x110`) binary acquisition frames synced on `0xFFFFFFFF` |
| **External DC (Optional)** | `CDataQTcp` (`0x180023fd0`) / `CXLink` (`0x180033bf0`) | **TCP** (`AF_INET`, `SOCK_STREAM`) | Configured (`DATAQIP`) | Bidirectional | 16 auxiliary external DC channels (`ExtDC 1`–`ExtDC 16`, channel IDs `60`–`75`) |

---

## 2. Transport Layer Details

### 2.1 Control Channel — UDP Port `5705` (`CMultiSock`)
Observed in `CMultiSock::Connect` (`0x1800324c0`), `EnableReadEvent` (`0x1800325f0`), `Recv` (`0x180032630`), and `Send` (`0x180032700`):

1. **Socket creation:** `WSASocketW(AF_INET=2, SOCK_DGRAM=2, protocol=0, ...)`
2. **Socket options:** `setsockopt(s, SOL_SOCKET=0xFFFF, SO_REUSEADDR=4, &1, 4)`
3. **Local bind:** `bind(s, 0.0.0.0:0)`
4. **Connected UDP peer:** `WSAStringToAddressW(ipStr)` + `WSAHtons(5705)` + `connect(s, peerAddr)`
5. **Async notification:** `WSAEventSelect(s, hEvent, FD_READ=1)` — event handle is registered as handle `[1]` in `WaitForMultipleObjects(..., 1500 ms)`.
6. **Command Queueing (`CGrailThread`):** Outbound `CGrailCmd` packets are queued in a singly-linked list (max depth `15` / `0x0F`, count at `this+0x210100`) and transmitted synchronously via `WSASend`.

### 2.2 Streaming Data Channel — TCP Port `5707`
Observed in `FUN_180024d40`, `FUN_180024ec0`, `FUN_180024f60`, and `FUN_180024bc0`:

1. **Address format:** Formatted via `L"%s:%d"` with `<device_ip>` and `5707` (`0x164B`).
2. **Socket creation:** `WSASocketW(AF_INET=2, SOCK_STREAM=1, IPPROTO_TCP=6, ...)`, bound locally to `0.0.0.0:0`, paired with a `WSACreateEvent()` handle (Wait handle `[2]`).
3. **Receive Ring Buffer:** `0x210000` bytes (`2,162,688` bytes ≈ `2.06 MiB`) at `streamObj + 0x48`, with write offset at `+0x210048` and read offset at `+0x21004C`.
4. **Event Handling (`FUN_180024ec0`):**
   * `FD_READ` (`0x01`) → invokes `FUN_180024f60` to read from TCP into the ring buffer and frame complete packets.
   * `FD_CLOSE` (`0x20`) → marks stream disconnected (`+0x210054 = 0`).
5. **Graceful Close (`FUN_180024bc0`):** Calls `shutdown(s, SD_SEND=1)`, drains up to `50` (`0x32`) `recv(..., 500, 0)` calls (waiting `100 ms` on `WSAEWOULDBLOCK` `0x2733`), then calls `closesocket` and `CloseHandle`.

---

## 3. Control Protocol Wire Format (UDP Port `5705`)

Every control packet is little-endian and begins with a **12-byte header** (`CGrailCmd` at object offset `+0x10`):

```
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                   protocol_id = 0x00000012                    |  +0x00 (4 B)
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                          device_id                            |  +0x04 (4 B)
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                     command_tag (FourCC)                      |  +0x08 (4 B)
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                      command payload ...                      |  +0x0C (...)
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

### 3.1 Command Packet Catalog

| Packet Class | Wire Size | `command_tag` (uint32 LE) | ASCII | Payload Layout (starting at wire offset `+0x0C`) |
|---|---:|---|---|---|
| `CGetStatusCmdPkt` | `12 B` (`0x0C`) | `0x44537473` | `"DSts"` | *(none)* — Polls amplifier status & firmware/device state |
| `CGetDataRateCmdPkt` | `12 B` (`0x0C`) | `0x52617465` | `"Rate"` | *(none)* — Queries active acquisition rate |
| `CNonVolatileReadCmdPkt` | `16 B` (`0x10`) | `0x50524F4D` | `"PROM"` | `+0x0C`: `uint32 page_index` — Requests 512-byte EEPROM page |
| `CSetDataRateCmdPkt` | `20 B` (`0x14`) | `0x52617465` | `"Rate"` | `+0x0C`: `uint32 sample_rate` (`256`/`512`/`1024`/`2048`), `+0x10`: `uint32 mode` |
| `CSetWaveformCmdPkt` | `20 B` (`0x14`) | `0x53576176` | `"SWav"` | `+0x0C`: `uint32 flags` (`0x00` off, `0x04` cal, `0x10` impedance), `+0x10`: `uint32 mode` |
| `CSetLEDCmdPkt` | `20 B` (`0x14`) | `0x494C6564` | `"ILed"` | `+0x0C`: `uint32 led_mask_low`, `+0x10`: `uint32 led_mask_high` |
| `CLoadDACCmdPkt` | `268 B` (`0x10C`) | `0x4C446163` | `"LDac"` | `+0x0C`: `uint8 waveform_lut[256]` — 256-sample waveform lookup table |
| `CNonVolatileWriteCmdPkt` | `528 B` (`0x210`) | `0x50524F4D` | `"PROM"` | `+0x0C`: `uint32 page_index`, `+0x10`: `uint8 data[512]` |
| `CSetNameCmdPkt` | Dynamic | `0x4E616D65` | `"Name"` | `+0x0C`: Null-terminated device name (up to 100 chars; buffer `0x460` B) |

### 3.2 Non-Volatile EEPROM (`"PROM"`) Page Formats
Observed in `FUN_18002c290` / `CNonVolatileWriteCmdPkt` builders:
* **Calibration Pages (pages `0..2`, etc.):** First 4 bytes of the 512-byte payload contain magic `0xDEADFACE`, followed by packed per-channel calibration records serialized via `FUN_180025eb0`.
* **Device Flags Page (page `3`):** First 4 bytes contain magic `0xDEADBEEF`, followed by a 32-bit flags word (`+0x04`: `0` or `1`).

---

## 4. Streaming Data Protocol (TCP Port `5707`)

Observed in `FUN_180024f60` (ring-buffer framer) and `FUN_18002e7c0` (packet processor):

* Each incoming TCP stream packet is **`272` bytes (`0x110`)** long and begins with the 4-byte sync word **`0xFFFFFFFF`** (`-1` as `int32`).
* If a frame straddles the end of the `0x210000`-byte ring buffer (`read_offset + 0x110 > 0x210000`), `FUN_180024f60` shifts the wrapped tail bytes with `memmove` to keep each 272-byte frame contiguous in memory.
* Known fields observed inside the 272-byte frame:

| Frame Offset | Type | Field / Usage Observed in `FUN_18002e7c0` |
|---:|---|---|
| `+0x00` | `uint32` | Sync word: `0xFFFFFFFF` |
| `+0x04 .. +0xDF` | Channel samples | Raw digitized physiological channel samples (fed into channel demuxer `FUN_180021fd0`) |
| `+0xE0` | `float32` | Analog trigger / response voltage (evaluated against 5-state threshold machine and voltage lookup table `0x180059508..0x180059918`) |
| `+0xE8` | `int32` | Patient event button state (active-low `0` transition debounced by `1000 ms`) |
| `+0xFC` | `uint32` | Decoded trigger code (populated by host driver from debounced lookup table result) |

* Samples are accumulated by `FUN_180021fd0` into **16 blocks per second** (`ICmpDevice::get_BlocksPerSecond() == 16`). When a block completes, `CGrailThread` posts `WM_USER + 0x4A` (`0x044A`, `wParam = 2`) to `CCmpDevice`.

---

## 5. Protocol Sequence Diagrams

### 5.1 Connection, Handshake, Configuration & Acquisition

```mermaid
sequenceDiagram
    autonumber
    participant App as Host App (Profusion)
    participant Dev as CCmpDevice / CGrailThread
    participant UDP as Grael UDP :5705
    participant TCP as Grael TCP :5707

    App->>Dev: ICmpDevice::Connect(ip)
    Dev->>UDP: WSASocket(DGRAM) + connect(ip:5705)
    Dev->>TCP: WSASocket(STREAM) + connect(ip:5707)
    Dev->>UDP: CGetStatusCmdPkt ("DSts", 12B)
    UDP-->>Dev: Status response

    App->>Dev: ICmpDevice::put_Configuration(xml)
    Dev->>UDP: CNonVolatileReadCmdPkt ("PROM", page=0..N)
    UDP-->>Dev: EEPROM calibration & flags pages
    Dev->>UDP: CSetDataRateCmdPkt ("Rate", 256|512|1024|2048 Hz)
    UDP-->>Dev: Rate ack (reinitializes if mismatch)

    App->>Dev: ICmpDevice::EnableData(VARIANT_TRUE)
    loop 16 blocks / second
        TCP-->>Dev: 272-byte frames (sync 0xFFFFFFFF)
        Dev->>Dev: Demux + Calibration + IIRFilter
        Dev-->>App: _ICMDevEvents::Notify(event=2, 0)
        App->>Dev: ICmpDevice::ReadData()
        Dev-->>App: SAFEARRAY(float)
    end
```

### 5.2 Electrode Impedance Measurement Workflow

```mermaid
sequenceDiagram
    autonumber
    participant App as Host App
    participant Dev as CCmpDevice / CGrailThread
    participant UDP as Grael UDP :5705
    participant TCP as Grael TCP :5707

    App->>Dev: EnableImpedance(1)
    Dev->>UDP: CLoadDACCmdPkt ("LDac", 256B waveform LUT)
    Dev->>UDP: CSetWaveformCmdPkt ("SWav", flags=0x10, mode=4)
    loop While impedance enabled
        TCP-->>Dev: 272-byte sample frames under excitation
        Dev->>Dev: CFFT windowed magnitude -> electrode Ohms
        Dev->>UDP: CSetLEDCmdPkt ("ILed", ledMaskLow, ledMaskHigh)
        App->>Dev: ReadImpedance()
        Dev-->>App: SAFEARRAY(float) impedances
    end
    App->>Dev: EnableImpedance(0)
    Dev->>UDP: CSetWaveformCmdPkt ("SWav", flags=0x00, mode=0)
```

### 5.3 Calibration EEPROM Update (`"PROM"`)

```mermaid
sequenceDiagram
    autonumber
    participant App as Host App / CustomCtrl
    participant Dev as CGrailThread (FUN_18002c290)
    participant UDP as Grael UDP :5705

    App->>Dev: Update Calibration XML (CALIBRATION / DEVICEINFO)
    Dev->>Dev: Parse XML (MSXML) & pack 512B pages with 0xDEADFACE
    loop For each calibration page
        Dev->>UDP: CNonVolatileWriteCmdPkt ("PROM", pageIdx, 512B)
        UDP-->>Dev: Write ack
    end
    opt Device name or flags changed
        Dev->>UDP: CSetNameCmdPkt ("Name", name)
        Dev->>UDP: CNonVolatileWriteCmdPkt ("PROM", page=3, 0xDEADBEEF + flags)
    end
```

### 5.4 External DC (`CDataQTcp`) ASCII Protocol

```mermaid
sequenceDiagram
    autonumber
    participant GT as CGrailThread
    participant DQ as CDataQTcp (0x180023fd0)
    participant Mod as DataQ TCP Module (DATAQIP)

    GT->>DQ: Connect(DATAQIP)
    DQ->>Mod: TCP connect()
    Mod-->>DQ: FD_CONNECT (success)
    DQ->>Mod: "T0" (stop / reset stream)
    DQ->>Mod: "M0018" (set mode / rate)
    DQ->>Mod: "L00E000E001...E00F" (16-ch ExtDC scan list)
    loop Streaming
        Mod-->>DQ: TCP FD_READ sample chunks (up to 2000B)
        DQ->>DQ: Parse & drift-compensated resample (ExtDC 1-16)
    end
```

---

## 6. Analog Trigger & `STriggerResponse` State Machines

Inside `FUN_18002e7c0`, every 272-byte frame's analog trigger voltage (`*(float*)(frame + 0xE0)`) drives two parallel debounced state machines:

```mermaid
stateDiagram-v2
    [*] --> Idle0: state = 0 (low)
    Idle0 --> DebounceHigh3: voltage in mid band (uVar28 == 1)
    DebounceHigh3 --> Active1: count > threshold & mid band
    DebounceHigh3 --> Idle0: count > threshold & low
    Active1 --> DebounceLow4: voltage exits mid band
    DebounceLow4 --> Active1: count > threshold & mid band
    DebounceLow4 --> Idle0: count > threshold & low
    DebounceLow4 --> Latched2: count > threshold & high -> PostMessage(0x44A, 12, 0)
    Latched2 --> DebounceHigh3: voltage drops below high
```

In parallel, the same voltage is matched against a static lookup table (`0x180059508..0x180059918`) to decode discrete integer trigger codes (`DVar29`), debounced by `4` / `6` / `12` / `24` samples (for `256` / `512` / `1024` / `2048` Hz respectively). On a confirmed non-zero code transition, the driver allocates an 8-byte `STriggerResponse { DWORD dwTime; int iValue; }` and posts `WM_USER + 0x4A` (`wParam = 13`, `lParam = ptr`), which the host application later frees by writing the pointer to `ICmpDevice::put_Attribute("Free-STriggerResponse", ...)`.

---

## 7. Known Unknowns & Static-Analysis Boundaries

* **UDP Port `5705` response layouts:** Exact response struct layouts returned by the Grael firmware for `"DSts"` and `"Rate"` should be verified against a live capture or further decompilation of the `CMultiSock::Recv` caller.
* **Exact channel-offset mapping inside `+0x04..+0xDF` of the 272-byte TCP frame:** The exact per-channel byte/bit packing inside `FUN_180021fd0` (219 bytes of sample payload per 272-byte frame) was not expanded in this document and can be extracted by decompiling `FUN_180021fd0` if bit-exact live hardware decoding is needed.
* **Runtime verification:** No physical Grael amplifier was connected during this analysis; port numbers, FourCC tags, sizes, and state machines are directly observed from `CMGrail.dll` v9.0.1.0.
