# Siesta / SynAmps Wireless – network and infra-red protocol

Status: **Not yet validated against hardware.**

The Siesta (and the 802.11 variant "Siesta 802") is a wireless PSG amplifier. It has two interfaces:

* **Network (802.11b, UDP):** registration, control commands and the sample stream (sections 1–9).
* **Infra-red (IrDA SIR over a serial dongle):** configuration of IP addresses, WLAN settings, option flags and clock (section 11).

Multi-byte fields are **little-endian** unless marked BE. The Python implementation is `compumedics.siesta` (`src/compumedics/siesta/`).

---

## 1. Network transport

Everything is UDP. The **host** owns the listening sockets and tells the device where they are.

| Socket | Host side | Device side | Purpose |
|---|---|---|---|
| register | ephemeral port | **UDP 5709** | 8-byte "rego" to the device; the reply carries the device's control port |
| keepalive | ephemeral port | – | device → host keepalives (payload unknown; hosts need only note their arrival) |
| control | ephemeral port | port from the rego reply | commands host → device, replies and events device → host |
| data | ephemeral port | – | sample stream device → host, 514-byte datagrams |

* All four host sockets are plain UDP sockets with `SO_REUSEADDR`, bound to `0.0.0.0:0`.
* The rego carries no IP address. The device most likely replies to, and streams to, the rego's source address. The infra-red "destination IP" setting (section 11) also points the unit at the host.
* There is no network discovery. The host must know the unit's IP address and serial number.

---

## 2. Registration

### Host → device:5709 (8 bytes)

| Off | Type | Field |
|---|---|---|
| 0 | u16 LE | serial number of the unit |
| 2 | u16 **BE** | host keepalive port |
| 4 | u16 **BE** | host control port |
| 6 | u16 **BE** | host data port |

The ports are in network byte order (as returned by `getsockname()`). The serial is little-endian.

### Device → host register socket (≤ 8 bytes)
The first two bytes are the device's control port (**BE**). The meaning of bytes 2–7 is unknown.

* After the reply, the host continues with `GS` (section 4).
* Without a reply, the host re-sends the rego every 5 s.
* A unit is expected to ignore a rego carrying a foreign serial.

---

## 3. Control packets

```
off size field
0   u16  serial       (same as in the rego)
2   u16  opcode       two-character constant, first character in the high byte,
                      e.g. 'GS' = 0x4753, sent LE -> bytes 53 47
4   ...  payload
```

Replies and events are at most 0x204 bytes. Montage replies are at most 0x108 bytes.

### 3.1 Opcode table

| Opcode | Value | Len | Payload (after the 4-byte header) | Reply |
|---|---|---|---|---|
| `GS` | 0x4753 | 4 | – (status request) | `GS` status block (§3.2) |
| `GS` | 0x4753 | 20 | full status block with a new CONFIGFLAGS word | `GS` |
| `DI` | 0x4449 | 4 | – | `DI`: `u32 flags`, bit 0 = flash card inserted |
| `RM` | 0x524D | 4 | – | series of montage chunks (§5.1) |
| `WM` | 0x574D | 264 | `u16 offset, u16 count, u16 words[128]` (zero padded) | `WM` echo of `offset, count` |
| `MF` | 0x4D46 | 2·n | `{u16 function, record}…` (≤ 256 words in total) | `MF` (§5.4) |
| `SR` | 0x5352 | 6 | `u16 flags`: 0x10 radio stream, 0x08 on-board (flash) recording | **`GS`** status block |
| `HB` | 0x4842 | 4 | – (heartbeat) | none (likely) |
| `DR` | 0x4452 | 6 | `u16 1` (switch the radio off) | not awaited |
| `CV` | 0x4356 | 8 | `u16 a, u16 b`: `(0x14,0x80)` before impedance mode, `(10,0x400)` before the calibration signal | `CV` |
| `IO` | 0x494F | 10 | `u32 electrode mask, u16 0x78` | `IO`: `u32` mask |
| `CO` | 0x434F | 8 | `u16 v, u16 v`: v = 0xFFFF on, 0 off | `CO` |
| `TD` | 0x5444 | 4 | – (read clock) | `TD`: `u16 year, month, day, hour, min, sec` |
| `TD` | 0x5444 | 16 | `u16 year, month, day, hour, min, sec` (local time) | `TD` |
| `TI` | 0x5449 | 14 | `u32 0, u16 0, u32 host millisecond tick` | `TI`: `u32, u16, u32` (meaning unknown) |
| `ST` | 0x5354 | 4 | – | `ST`: `u32` study time (units unknown) |
| `UE` | 0x5545 | var | device → host only: 8 bytes of unknown meaning, then UTF-16 NUL-terminated text, e.g. `"Button Event"` (patient event button) | – |

### 3.2 Global status block (20 bytes)

| Off | Type | Field |
|---|---|---|
| 0 | u16 | serial |
| 2 | u16 | `'GS'` |
| 4 | u16 | CONFIGFLAGS (bits unknown; can be written back with a 20-byte `GS`) |
| 6 | u16 | STATUSFLAGS: `0x08` on-board recording active, `0x10` radio streaming, `0x100` a study is stored on the unit; other bits unknown |
| 8 | u16 | battery raw value |
| 10 | f32 | battery scale: volts = raw × scale; treat values below 3.0 V as "no reading" |
| 14 | u16 | temperature raw value |
| 16 | f32 | temperature scale: °C = raw × scale when raw ≥ 0x80, otherwise no reading |

### 3.3 Recommended host timing

| What | Value |
|---|---|
| Command timeout | re-send the same packet 5 s after the last send if unanswered |
| Reply with an unexpected opcode (other than `UE`) | re-send the pending command at once |
| Heartbeat `HB` | every 5 s, in every state |
| `ST` | every 2 s while streaming with on-board recording |
| `GS` poll | every 5 min while streaming |
| Host loop granularity | about 35 ms |

---

## 4. Session sequence

Host states: START, REGISTER, MONTAGE_WRITE_WAIT, MONTAGE_READ_WAIT, IDLE, COMMAND, DATA_OFF_WAIT, DATA_ON_WAIT, DATA, IDLE_WAIT, FLASH_ON_WAIT, FLASH_OFF_WAIT, DEV_INFO_WAIT, DEV_INFO_UPDATE, GLOBAL_STATUS_WAIT.

```
host                                              device
 | create 4 UDP sockets on ephemeral ports           |
 |-- rego (serial, ka/ctl/data ports) -> :5709 ----->|   REGISTER
 |<- rego reply (control port, BE) ------------------|
 |-- GS ------------------------------------------->|   COMMAND
 |<- GS status ---------------------------------------|
 |-- DI ------------------------------------------->|
 |<- DI (bit0 flash inserted) -----------------------|
 |-- RM ------------------------------------------->|   MONTAGE_READ_WAIT
 |<- RM chunk off=0,n=128 ... RM chunk n<=128 -------|
 |<- RM off=<total>, n=0 ----------------------------|   -> IDLE: parse the montage,
 |                                                   |      build the stream decoder
 |-- SR 0x10 (|0x08 if already recording) ---------->|   DATA_ON_WAIT
 |<- GS status ---------------------------------------|   -> DATA
 |<= data datagrams on the data port ================|
 |<- keepalives on the keepalive port ---------------|
 |-- HB every 5 s ---------------------------------->|
 |-- SR 0x00 ---------------------------------------->|   DATA_OFF_WAIT
 |<- GS status ---------------------------------------|   -> IDLE
```

* A host may write its own montage with `WM` (section 5.2) before streaming, or use the montage stored on the unit as is.
* Decode samples only after the montage has been read.
* To toggle on-board recording while streaming, send `SR 0x18` (on) or `SR 0x10` (off).
* On shutdown:
  * if on-board recording is active, send `SR 0x08` (stop the radio, keep recording), and optionally `DR 1`;
  * otherwise send `SR 0x00`.
* `SR` flag combinations: 0x00 all off, 0x08 recording only, 0x10 stream only, 0x18 both.

---

## 5. Montage (device configuration)

The montage is an array of u16 words, at most **0xC00** words. It holds a sequence of tagged records:

```
record := u16 type, u16 length_in_bytes (incl. these 4), body...
```

* Strings are UTF-16LE and NUL-terminated.
* Parse by stepping `length/2` words until the montage length is reached, or the end record.

### 5.1 Read (`RM`)
1. The host sends one `RM`.
2. Each reply is `serial, 'RM', u16 offset, u16 count, u16 words[count]`, with count ≤ 128.
3. A reply with `count == 0` ends the transfer; its `offset` is the total length in words.

Ignore duplicate offsets. Accept the montage only if the chunks tile `0..total` exactly; otherwise send `RM` again.

### 5.2 Write (`WM`)
1. Send `WM offset=0, count=min(128,total)` with the data.
2. The device echoes `offset, count`:
   * If `count == 128`, send the next chunk at `offset+count` with `count = min(128, remaining)`, which may be 0.
   * If `0 < count < 128`, send an empty `WM` (`count = 0`) at `offset+count`.
   * If `count == 0`, the transfer is done. Read the montage back with `RM`.

Every `WM` datagram is 264 bytes regardless of `count`.

### 5.3 Record types

| Type | Name | Body layout (offsets from the start of the record) |
|---|---|---|
| 0x100 | device info | 4 u16 (usually 7) · 6 u16 (0) · 8 device name |
| 0x101 | patient info | 4 eight bytes · 12 three strings · then 20 bytes (fields unknown) |
| 0x102 | channel | 4 u16 input number · 6 u16 kind · 8 u16 gain (Q15) · 10 u16 delay (ms) · 12 u16 calibration id (0xFFFF = none) · 14 u16 group id · 16 label |
| 0x103 | group | 4 u16 id · 6 u16 kind · 8 u16 divisor · 10 u16 rate · 12 u16 unknown (≠ 0xFFFF) · 14 u16 unknown (0xFF00 = unset) · 16 u16 unknown · 18 label |
| 0x105 | calibration | 4 u16 id · 6 i16 kind · 8 f32 unknown · 12 f32 unknown · 16 label · then ≤ 8 points: `i16 raw` + (`label` if kind ∈ {0, −2}, else `f32 value`) |
| 0x106 | study info | 20 bytes + two strings |
| 0x10B | montage info | 4 u16 · 6 name · description |
| 0x10C | sleep-analysis settings | 0x74 bytes, 5 strings, optional extensions (content unknown) |
| 0x10E | encoding format | 4 u16 · 6 u16 0x10 (likely bits per sample) · 8 u16 0 |
| 0xFFFF | end | length 4 |

* **Recommended write order:** device info, encoding format, study info, montage info, patient info, sleep analysis, channels, groups, calibration records, end.
* **Links:** a channel's `group_id` matches a group's `id`; its `cal_id` matches a calibration record's `id`.

### 5.4 `MF` montage functions
The packet body is a list of `{u16 function, record}`. Replies set bit 15 of the function id.
* **Function 1** applies the following record(s). Uses: a channel record plus its calibration record (reconfigure one channel), or a device-info record (rename the unit).
* **Function 3** reads the device info. The request carries an empty device-info record; the reply is `0x8003` followed by a 0x100 record.

---

## 6. Sample stream

### 6.1 Datagram (514 bytes)

| Off | Type | Field |
|---|---|---|
| 0 | u16[256] | stream words |
| 512 | u16 | packet sequence number (+1 per datagram, wraps) |

### 6.2 Sequence handling (recommended)
* `seq == last` → duplicate, drop it.
* `seq == last+1` → decode it.
* A gap of 1..19 datagrams → replace each missing datagram with 256 virtual words. Words that fall on a frame header just advance the frame counter; sample words become 0.
* A gap of more than 19 datagrams → total resync (6.3).

The protocol has no retransmission. Lost datagrams can only be concealed.

### 6.3 Frames

```
word 0      0x005A                         frame sync
word 1..2   u32 frame counter (low word first), previous + 1
word 3..    N sample words, N = sum of all channel rates
```

* A bad sync word or a counter jump triggers a total resync.
* While out of sync, buffer contiguous datagrams (up to about 40000 words). Search for `0x5A` at word `i` and at `i+N+3` with consecutive low counter words, and restart decoding at `i`.
* A frame is likely one second, with group rates in Hz.

### 6.4 Interleaving
Take the montage channels in record order. Let `r_i` be each channel's rate (from its group; 0 = not sampled), `top = max r_i`, and `ratio_i = top / r_i`. Initialise `counter_i = ratio_i`. Then:
```
while emitted < N:
    for each channel i with r_i > 0:
        counter_i += 1
        if counter_i >= ratio_i: emit (input_i, sample_index_i++); counter_i = 0
```
The k-th sample word in the frame belongs to the k-th emitted entry (`Montage.sample_order()`).

### 6.5 Output slots
Each channel with a group gets one of 60 output slots:
* `input < 35` → slot = input;
* kind 5 (and other kinds) → slots 35, 36, … in record order;
* kind 4 → slots 50, 51, …;
* kind 6 → slot 59.

### 6.6 Scaling
Sample words are **signed 16-bit**. For each channel:

| Condition | Conversion |
|---|---|
| calibration record with kind 0 (slot not 32–34) | step table: index of the nearest point `raw` (thresholds at the midpoints) |
| calibration record with kind > 0 (slot not 32–34) | least-squares polynomial of order `kind` through the points `(raw, value)` |
| slot 32 | steps 0x80, 0x84, 0xA0, 0xC0 → 0..3 (likely body position) |
| slot 33 | raw value; 0 if > 500 (pulse rate) |
| slot 34 | raw value; 0 if > 120 (SpO2 %) |
| slots 51–58 | raw × 140/65536 (odd slots) or × 12/65536 (even slots) |
| otherwise | raw × gain_q15·2⁻¹⁵ × FS(kind)/divisor / 65536; negated for slot 59 |

FS(kind): kind 3 or 4 → 1.0, kind 5 → 20.0, otherwise 3.0. The values are likely volts.

Hosts may delay each channel by `(max_delay − delay_i)·rate` samples to align channels using the `delay` field. Kind-6 (pleth) channels may optionally be excluded from `max_delay`. The Python decoder exposes `delay_ms` but does not apply it.

---

## 7. Impedance and calibration signal

* **Entering impedance mode:** send `CV 0x14,0x80`. When the `CV` reply arrives, send `IO mask,0x78`. Later mask changes can send `IO` directly. The `IO` reply echoes the mask.
* **Measurement:** impedance is measured from the **data stream**, 8 electrodes at a time (masks 0xFF, 0xFF00, 0xFF0000, 0xFF000000).
  1. For each group, skip a settling period, then collect about 2 s of data.
  2. After the last group, estimate each channel's test-signal amplitude with an FFT.
  3. Impedance ≈ amplitude × 0.032 / gain × 7.0. The test frequency, the units and the exact gain term are unknown.

  Python: `SiestaDevice.impedance_mode()` sends the commands; the estimate itself is not implemented.
* **Calibration signal:** send `CV 10,0x400`. On the `CV` reply, send `CO 0xFFFF,0xFFFF` (on) or `CO 0,0` (off).

---

## 8. Wireless behaviour

* Lost datagrams are concealed (zero fill, §6.2); there is no retransmission.
* The device sends keepalives; the host's `HB` every 5 s is its liveness signal to the device.
* **On-board ("ambulatory") recording:** `SR` bit 0x08 records to the flash card independently of the radio stream. `ST` reports the study time. `DR` switches the radio off when the unit is left recording.
* Battery and temperature come from the `GS` block (§3.2). No signal-strength field is known.

---

## 9. Device attributes

Attributes a host typically presents:
* **From the protocol:** flash inserted (`DI` bit 0), study exists (`GS` bit 8), on-board recording, battery voltage, device clock, device name.
* **Settable:** channel map / montage, patient info, study type, radio disable, date/time, calibration signal, on-board recording.

---

## 10. Python implementation

| Module | Contents |
|---|---|
| `constants.py` | ports, timings, opcodes (`code2`), flags, states, record types, slot constants |
| `packets.py` | rego, all commands and replies, montage records, data datagrams (pure functions) |
| `montage.py` | `Montage`/`Channel`: links, slots, `sample_order()`, converters (step, polynomial, linear, clipped) |
| `stream.py` | `FrameDecoder` (sequence, duplicate, gap and resync handling of §6), `encode_frames` |
| `transport.py` | `SiestaLink`: 4 UDP sockets, rego, request/retry, heartbeat thread, keepalive drain |
| `device.py` | `SiestaDevice`: connect, status, disk, montage read/write, start/stop, frames/stream, time, MF device info/name, impedance, calibration signal |
| `simulator.py` | `SiestaSimulator`: device side including data and keepalives, with loss/duplicate injection |
| `ircfg.py` | infra-red configuration link (§11): SIR framing, CRC-16/X.25, packets, poll-paced `IrLink`, `SerialPort` (pyserial imported lazily, dongle programming) |
| `cli.py` | `compumedics siesta {scan,status,montage,time,stream,config,simulate,ir-info,ir-set-ip,ir-set-time,ir-set-options,ir-set-wlan}` |

`scan` sends a rego with a known serial to each address and lists those that answer.

---

## 11. Infra-red configuration link

IP addresses, WLAN settings, option flags and the clock are set over **IrDA SIR** through a serial IR dongle, an Actisys ACT-IR220L-compatible adapter. Operating-system IrDA drivers must not claim the port.

### 11.1 Serial port and dongle
* **Port settings:** 8N1, binary, DTR on, RTS controlled manually, no flow control.
* **Baud-rate indexes:** 0 = 9600, 1 = 19200, 2 = 38400, 3 = 115200. Use index 3 (115200).
* **Dongle programming:**
  1. RTS on, DTR on, wait 20 ms.
  2. DTR off, wait 20 ms.
  3. DTR on, wait 20 ms, then wait 40 ms more.
  4. N times: RTS off, wait 20 ms, RTS on, wait 20 ms. N = 0 for 9600, 1 for 19200, 3 for 115200. Index 2 (38400) is not supported this way.

  The DTR pulse resets the dongle; each RTS pulse steps its baud rate.

### 11.2 Framing
```
C0 | esc( u16 header LE | payload | fcs_lo fcs_hi ) | C1
```
* **Escaping:** inside the frame, 0x7D, 0xC0 and 0xC1 are sent as `7D, b^0x20`. A `C0` always starts a new frame and discards any partial one.
* **FCS:** CRC-16/X.25 (reflected polynomial 0x8408, init 0xFFFF, complemented), over the unescaped header and payload, sent low byte first.
* **Frame check:** a good frame leaves the residue 0xF0B8 when the CRC is run over header + payload + FCS. Also reject frames with a pending escape, frames longer than 600 bytes, and frames shorter than 4 bytes.
* **Header:**
  * `header >> 13` is the frame type: 0 = device beacon, 1 = command/response (hosts send 0x2000), 2 = ignore.
  * Bit 0 is the **poll bit**: the host may send one queued frame only after it receives a valid frame with this bit set. The link is half-duplex and paced by the device.

### 11.3 Packets
Type-1 payloads use the network control layout `u16 serial, u16 opcode` (two-character constant, sent LE). A 4-byte request `serial, opcode` asks the device to report that page; it answers with the full packet.

| Opcode (wire bytes) | Layout after the 4-byte header | Notes |
|---|---|---|
| beacon (type 0) | offsets from the payload start (no serial/opcode header): +0 u16 model (7 Siesta, 0x0B Safiro), +2 u16 serial, +4 u16 hardware version (BCD; major 2 = Siesta 802), +6 u16 firmware version (BCD, `major.minor`), +8..11 unknown, +12 UTF-16 name | sent periodically. Use the serial in every request |
| `'GS'` 0x4753 (`53 47`) | +4 u16 option flags: bit 0 auto-start flash recording, bit 1 disable the off switch, bit 2 enable the battery charger | write = 6 bytes; the reply (≤ 20 bytes) should match what was written |
| `'IP'` 0x4950 (`50 49`) | +4 unit IP, +8 destination IP (the PC that receives the data), +12 gateway (0.0.0.0 = none). Each is a u32 with the first octet as the most significant byte, stored LE: 192.168.1.10 → `0A 01 A8 C0` | Siesta 802 only; verify the readback |
| `'MA'` 0x4D41 (`41 4D`) | +4 six-byte MAC | firmware 3.11 or later |
| `'TD'` 0x5444 (`44 54`) | +4 six u16: year, month, day, hour, minute, second | valid for years 2000..2099. Write local time with seconds = 0; the echoed year..minute must match, otherwise retry |
| `'VS'` 0x5653 (`53 56`) | +4 UTF-16 version string, ≤ 100 characters | firmware 2.00 or later |
| `'WO'` 0x574F (`4F 57`) | see the field list below | Siesta 802 only; send length 0x1C + 2·len(SSID); verify the readback |

`'WO'` (802.11 options) fields, after the 4-byte header:
* +4 u16 flags: bit 0 ad-hoc, bit 1 WEP, bit 2 128-bit key, bit 3 open authentication (firmware 3.11 or later).
* +6 u16 power save, 0..5.
* +8 u16 channel, 1..14.
* +10 u16 transmit power, stored as 4 − level (0 = maximum).
* +12 seven u16 WEP key words: hex digit i goes into word i/4 at nibble shift 12, 8, 4, 0. A 40-bit key uses 10 digits; a 128-bit key uses 26.
* +26 SSID as UTF-16, up to 32 characters, NUL-terminated.

### 11.4 Session and timing
1. A beacon with a new serial starts a session. Read VS (then MA), GS, and on the Siesta 802 also IP and WO.
2. Keep one request outstanding at a time. Re-send it every 4 s until it is answered.
3. If no beacon arrives for 4 s, treat the unit as gone.
4. While a settings view is open, reading TD about once a second keeps the clock display current.

### 11.5 Operating notes
* The radio is 802.11b with WEP 40/128 only (no WPA). Shared-key authentication is the default; open authentication needs firmware 3.11.
* Infrastructure mode is recommended: the access point buffers frames while the unit is in power save. In ad-hoc mode such frames are lost.
* The battery is NiMH and charges only with the charger flag set.
* Auto-start recording uses the montage on the flash card, or the last montage stored in the unit.
* "Disable off switch" means the unit can only be turned off from the PC.

---

## 12. Open questions

1. Payload of the device keepalive datagrams. It is likely the same structure as the infra-red beacon.
2. Bytes 2–7 of the rego reply.
3. The device-side UDP source ports for data and keepalives. This doesn't matter to a host.
4. Meaning of the `TI` reply fields and the units of `ST`.
5. Group record words 12–16, CONFIGFLAGS bits, the other STATUSFLAGS bits, device-info words 4/6, and the two calibration-record floats.
6. Physical units of FS(kind)/divisor (likely volts, full scale).
7. Whether the device replies to `HB` (likely not).
8. Impedance test frequency and the conversion to kΩ.
9. Infra-red: beacon bytes 8–11, and bytes 6–19 of the GS packet.
10. Infra-red: confirm the dongle programming sequence on hardware.
