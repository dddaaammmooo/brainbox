# SynAmps2 / SynAmps RT – USB protocol

Status: not yet validated against hardware.

Everything is little-endian.

---

## 1. Overview

```
Host ──USB 2.0 (high speed)──> Cypress FX2, one per headbox (0B6E:0006)
                               System Units power up to 4 headboxes each and link to each
                               other with a synchronisation cable
```

* Each headbox is a Cypress EZ-USB FX2. It first enumerates as `0B6E:0005` without firmware.
  The host downloads the firmware (§11), and the headbox re-enumerates as `0B6E:0006`.
* The firmware strings are manufacturer "SYNAMPS2 v01.00.01" and product "SYNAMPS2 HEADBOX". Each
  headbox is therefore most likely its own USB device, with the System Units acting as hubs.
* On Windows the vendor's USB driver claims both IDs (USB device class
  `{36fc9e60-c465-11cf-8056-444553540000}`). It loads the firmware itself and exposes each running
  headbox as `\\.\SynAmps-N` (§3). On other platforms the host talks to the endpoints directly.

## 2. USB device

| Item | Value |
|---|---|
| IDs | `0B6E:0006` firmware running, `0B6E:0005` firmware not loaded |
| Device descriptor | USB 2.00, class 0, EP0 max packet 64, one configuration |
| High-speed configuration | interface 0 / alt 0, class 0xFF, four bulk endpoints |
| Pipe 0 | EP1 OUT `0x01`, 64 bytes (unused) |
| **Pipe 1** | **EP2 OUT `0x02`, 512 bytes – commands** |
| Pipe 2 | EP1 IN `0x81`, 64 bytes (unused) |
| **Pipe 3** | **EP6 IN `0x86`, 512 bytes – sample data / FIFO flush** |
| Full-speed configuration | interface without endpoints. On a USB 1.1 port the headbox is unusable; hosts should report "connect to a USB 2.0 port". |

"Pipe n" means the n-th endpoint descriptor of interface 0. The Windows interface (§3) uses the
same numbering.

## 3. Windows access via the vendor driver

With the vendor's USB driver installed, open `\\.\SynAmps-0` … `\\.\SynAmps-7` with `CreateFileW`
(`GENERIC_READ|GENERIC_WRITE`, share 0, `OPEN_EXISTING`). Each successful open is one headbox. Then
use `DeviceIoControl`. All codes are
`CTL_CODE(0x22 FILE_DEVICE_UNKNOWN, Function, Method, FILE_ANY_ACCESS)`. Functions 0x800–0x81D
use the standard Cypress EZ-USB IOCTL layout.

| Code | Fn | Method | Name | In | Out |
|---|---|---|---|---|---|
| `0x222000` | 0x800 | BUFFERED | GET_PIPE_INFO | – | 0x400 (USBD_INTERFACE_INFORMATION; NumberOfPipes at +0x0C) |
| `0x222035` | 0x80D | IN_DIRECT | RESET_PIPE | u32 pipe | – |
| `0x22203D` | 0x80F | IN_DIRECT | ABORT_PIPE | u32 pipe | – |
| `0x222044` | 0x811 | BUFFERED | GET_STRING_DESCRIPTOR | {index, language} | descriptor |
| `0x22204E` | 0x813 | OUT_DIRECT | BULK_READ | u32 pipe (3) | data |
| `0x222051` | 0x814 | IN_DIRECT | BULK_WRITE | u32 pipe (1) | output buffer = data to send (512 B) |
| `0x222059` | 0x816 | IN_DIRECT | VENDOR_OR_CLASS_REQUEST | 10-byte setup (below) | data |
| `0x222074` | 0x81D | BUFFERED | GET_DRIVER_VERSION | u32 | 6 bytes |
| `0x222088` | 0x822 | BUFFERED | driver value (version, likely) | – | u32 |
| `0x22208C` | 0x823 | BUFFERED | STREAM_START | `u32 packets` [, `u32 ring_bytes`] | – |
| `0x222090` | 0x824 | BUFFERED | STREAM_STOP | – | – |
| `0x222096` | 0x825 | OUT_DIRECT | STREAM_READ | – | queued bytes |
| `0x222098` | 0x826 | BUFFERED | STREAM_AVAILABLE | – | u32 bytes queued |
| `0x22209E` | 0x827 | OUT_DIRECT | overlapped stream read | – | data |

* STREAM_START makes the driver read pipe 3 continuously into a ring buffer, using bulk transfers of
  `packets × 512` bytes. `packets` is clamped to 1..127 (0 → 1, missing → 127). `ring_bytes` is
  clamped to 0x10000..0x2000000 and defaults to 8 MiB. STREAM_AVAILABLE and STREAM_READ drain the
  ring. A recommended `packets` value is `(nslots + status_word) × 127 / 71` (integer division).
* VENDOR_OR_CLASS_REQUEST input, 10 bytes: `direction(1=IN) requestType(2=vendor) recipient(0=device)
  reservedBits pad value(u16) index(u16)`. The reserved-bits byte is ignored; setting it to 1 is fine.

## 4. Vendor requests (EP0)

`bmRequestType` 0xC0 (IN) / 0x40 (OUT), wValue 0, **wIndex 0xBEEF**. Wait about 100 ms after each
request.

| bRequest | Dir | Length | Meaning |
|---|---|---|---|
| 0xAA | IN | 1 | port / position number. Sort headboxes by it, ascending, to get headbox order. |
| 0xA9 | IN | ask 0x56E, ≥ 0x52E returned | read the EEPROM image. Retry up to 10 times within 3 s. |
| 0xA9 | OUT | 0x52E | write the EEPROM image |
| 0xA9 | OUT | 0x800 zero bytes | erase the EEPROM |

## 5. EEPROM image (0x52E bytes)

| Off | Size | Field | Notes |
|---|---|---|---|
| 0x000 | 8 | header | write `c0 6e 0b 05 00 00 00 00` |
| 0x008 | 1 | flag | purpose unknown |
| 0x009 | 1 | valid | write 1 |
| 0x00A | 128 | description (ASCII) | see below |
| 0x08A | 1120 | calibration: 70 × `{f32 dc_offset, dc_gain, ac_offset, ac_gain}` | neutral values 0, 1, 0, 1 |
| 0x4EA | 16 | unknown | |
| 0x4FA | 8 | headbox gains `{f32 ac_gain, f32 dc_gain}` | nominal 2010 / 10; plausible AC ∈ [1500,4000], DC ∈ [10,20], else the amplifier is probably not programmed correctly |
| 0x502 | 40 | unknown | |
| 0x52A | 4 | option | 0xF1 = full 64-channel model. Anything else is the 32-channel model: slots 0–31 only, cannot be chained. |

Description block (one byte per character):
`FWRev[0:2] ABPN[2:6] ABSN[6:10] ABRev[10:12] DBPN[12:16] DBSN[16:20] DBRev[20:22] LBPN[22:26]
LBSN[26:30] LBRev[30:32]`. The rest is unused. AB = analog board, DB = digital board, LB = a third
board (probably LED). Use DBSN as the serial number, FWRev as the firmware version and DBRev as the
hardware version. DBPN `"8548"` identifies an RT digital board, which uses the RT impedance formula (§10).

## 6. Command packets (bulk OUT, pipe 1)

Send every command as one **512-byte** bulk transfer, zero padded. For register-style commands, byte 0
is the number of meaningful bytes. The grammar resembles a token stream, but positions matter, so
treat the packets below as fixed byte strings.

| Bytes | Meaning |
|---|---|
| `04 00 03 00` | STOP / idle; also ends a waveform upload |
| `04 00 0a 00` | START acquisition. Send to the **first headbox only**; the others start through the sync cable. |
| `04 00 05 00` | begin a test-waveform upload |
| `04 00 0c 00` | FIFO poll, sent before each flush read |
| `04 00 0b 00` | alternative stop (not needed) |
| `06 00 06 00 0a 00` | begin a FIFO flush |
| `06 0a 00 00 06 00` | pre-setup; follow after ~100 ms with the 58-byte setup packet (§7) |
| `16 04 <20-byte mask>` | electrode switch mask (impedance groups) |
| `0a 00 0d HI 00 0e LO 00 04 00` | impedance tone. Word = trunc(f / (15000/2²⁰)); 30 Hz → 0x0831. |
| `0c 05 FLAGS <9 LED bytes>` | headbox impedance LEDs. FLAGS = 2^(threshold+1), plus 0x80 unless setup option +0x24 is 1; `0c 05 80 …` clears them. |
| `81 40` + 128 × `0f DD 00` | one of 12 test-waveform chunks |
| `05 41 AH AL 00 <256 bytes>` | page write, purpose unknown, not needed |
| `02 02` | unknown |
| `09 01 40 00 00 ff ff ff ff` | unknown |

LED bitmap (9 bytes): unipolar slot *s* → byte `8 − s/8`, bit `s%8`. Byte 0 holds the bipolar LEDs:
bit `2·(s&3)` for impedance group 3, `+1` for group 4. LED threshold index 0–5 →
2.0, 2.5, 5.0, 10, 20, 50 kΩ (the user guide lists 30 kΩ for the last).

### Test waveform

1024 samples:
* shape 0 sine: `trunc(sin(i·π/512)·2047)`
* shape 1 triangle
* shape 2 square: ±0x7FF

With amplitude parameter `amp` (default 2000) ≠ 0, each sample becomes
`trunc(f32(amp/1000)/4 · s · 0.92) + 0x800`. Pack two samples per 3 bytes,
`lo(a), hi4(a) | hi4(b)<<4, lo(b)`, giving 1536 bytes. Send them as 12 chunks of 128: `81 40`, then
for j = 1..128, byte 3j−1 = 0x0F and byte 3j = data. Frame the upload with `04 00 05 00` …
`04 00 03 00`. Upload it to every headbox before START. It is likely the headbox's calibration/test
signal generator.

## 7. Setup packet (58 bytes)

```
00: 3a 00 06 00 0a 00 00 02 RR 00 01 F0 00 01 F1 00 S8 00 S6 00 S9 00 00
23: 12 Bh 00 13 Bl 00 14 ~Ah 00 15 Al 00 X1 00 04 <mask[20]>
```

| Byte | Field | Values |
|---|---|---|
| 8 `RR` | low byte of the rate code | 100→0x1D 200→0x4F 250→0x59 500→0x6D 1000→0x77 1250→0x79 2000→0x7C 2500→0x7D 5000→0x7F 10000→0x00 20000→0x80, other→0x39 |
| 11 `F0` | first slot of the streamed range | |
| 14 `F1` | last slot + 1 | |
| 16 `S8` | 8 = append status word, 9 = none | |
| 18 `S6` | 7 normally, 6 when option +0x24 ≠ 0 | |
| 20 `S9` | 9 normally, 8 when option flag set | meaning unknown |
| 24/27 | `B` hi/lo, default 10 → `00`,`0a` | meaning unknown |
| 30/33 | `~hi(A)`, `lo(A)`, default A = 1 → `ff`,`01` | meaning unknown |
| 35 `X1` | 0x11 normally, 0x10 when option +0x43 ≠ 0 | |
| 38–57 | 20-byte mask | below |

**Rate rule:** for rates below 10 000 Hz (except mode 4), send the code for **10 000** and decimate
on the host with an anti-alias filter. The hardware therefore streams at 10 kHz or 20 kHz.

**Mask:** in modes 1, 2, 5 and 9 (normal acquisition), the mask is all zero except
`mask[0] = round(V_excitation · 20.8)` (when non-zero) and `mask[1] = 0xA4`. V_excitation is the
high-level sensor supply voltage, 0 < V < 10. In other modes the mask is `00 a4 55 00 55 55 …`
(all electrode bits set); in reference-test mode it is zeros with `mask[3] = 1`. Mask byte *b* holds
four 2-bit electrode switches; slot *s* ↔ byte `19 − s/4`. Impedance group masks:

| Group | Mask |
|---|---|
| all | `0000550055555555555555555555555555555555` |
| 1 (slots 0–31) | bytes 12–19 = `0x55` |
| 2 (slots 32–63) | bytes 4–11 = `0x55` |
| 3 (bipolar electrodes) | byte 2 = `0xAA` |
| 4 (bipolar electrodes) | byte 2 = `0x55` |

**Mode:** 1 = normal acquisition (recommended). Mode 4 sends the requested rate directly. Mode 8
disables the status word. Other modes are unknown.

**AC vs DC:** no setup byte depends on it. AC selects the high-gain headbox gain and the `ac_*`
calibration pair on the host (§9). The user guide describes AC as a 0.05 Hz high-pass. How (or
whether) the hardware switches gain is unknown.

## 8. Channel model

* 70 slots per headbox. Global channel id = `headbox·70 + slot`.
* Slots 0–63 unipolar "1".."64", 64–67 bipolar "BP 1".."BP 4", 68–69 high-level "HL 1", "HL 2"
  (±5 V, isolated).
* A headbox streams the **contiguous** slot range from the lowest to the highest selected slot.
  Unselected slots in between are transferred and dropped. A headbox with no selected channel,
  before the last used one, should be set up with range 0..1.
* Up to 8 headboxes. Rates 100…20000 Hz. Gain 10 (DC) / 2010 (AC). Range ±0.4 V nominal DC,
  ±1.9 mV AC, ±5 V HL.

## 9. Data stream (bulk IN, pipe 3)

Per headbox, per sample point, 32-bit little-endian words:

```
word 0              counter  (1 after every setup, +1 per point)
word 1 .. n         slot F0 .. F1-1, signed int32 raw ADC counts
word n+1 (optional) status word (present when setup byte 16 = 8)
```

* Read blocks of `(nslots + 1 + status) × points × 4` bytes. A block that does not arrive within 3 s
  is an error. A convenient block is hardware rate / 10 points.
* Check every counter. On any discontinuity, reset all headboxes (§11 step 3) and start counting
  from 1 again.
* Status word:
  * bits 0–15: trigger value. Likely bits 0–7 = stimulus (positive logic) and bits 8–15 = response
    pad.
  * bit 15 (response bit 7): the deblocking line.
  * bits 16–23: headbox key code (1 threshold up, 2 down, 3 start/stop impedance test), acted on
    when it changes.
* In normal mode every headbox carries a status word.
* In reference-test mode the stream is `{counter, value}` pairs, used to measure peak-to-peak noise.

### Scaling

```
counts = trunc((raw − offset[slot]) × gain[slot])        # truncate toward zero
uV     = counts × 0.2980232238769531 / headbox_gain      # 5e6 / 2^24 / gain
```

* **Coefficients:** `offset/gain` come from the EEPROM `dc_*` pair (DC) or `ac_*` pair (AC).
  `headbox_gain` is the EEPROM DC gain (~10) or AC gain (~2010).
* **DC:** 0.0298 µV/count, ±250 mV full scale.
* **AC:** ≈0.148 nV/count, ±1.24 mV.
* **HL slots:** gain = headbox_gain / 0.286, offset 0 → ≈1.04 µV/count.
* **Width:** raw words are int32; the scale suggests sign-extended 24-bit samples.

## 10. Impedance

1. All headboxes: send mask "all" (§7) and the 30 Hz tone packet.
2. Cycle the electrode groups: mode 0 = 1→2→3→4, mode 1 = 1/2, mode 2 = 3/4. For each group, send
   its mask, discard 2 blocks (5 for groups 3/4), then evaluate up to 6 blocks.
3. For each electrode (group 1 = slots 0–31, 2 = 32–63, 3/4 = 64–67; HL never), compute a
   single-bin DFT at 30 Hz on the calibrated counts. Use ω = 2π·30/fs, where fs = 20000 if the
   hardware rate is 20 kHz, else 10000:
   `A = sqrt((Σ x·sin)² + (Σ x·cos)²) · 4 / N · (0.298/dc_gain)` µV peak-to-peak.
   If the sum is 0, fall back to (max − min).
4. `Z[kΩ] = A·10⁴/1.86e6 − 10` (standard), or `A·10⁴/3.9e6 − 1` (RT digital board, DBPN 8548).
   Clamp at ≥ 0.
5. Light the LEDs (`0c 05 …`) for electrodes above the selected threshold.
6. Finish with a zero mask, LEDs off and a full reset (§11 step 3).

## 11. Session sequence (recommended host behaviour)

1. Find the headboxes: USB `0B6E:0006` (load firmware first for any `0B6E:0005`, §12), or
   `\\.\SynAmps-0..7` on Windows. Require 4 pipes (high speed). Read vendor 0xAA from each and sort
   ascending. Read the EEPROM (0xA9) from each.
2. Per headbox: STOP and flush.
3. Reset all headboxes:
   1. per headbox: STOP; flush = `06 00 06 00 0a 00`, then repeat {`04 00 0c 00`, bulk read 0x800
      on pipe 3, ~100 ms pause} until a read returns nothing (give up after 10 s; abort the pipe on
      error);
   2. per headbox: reset pipe 3;
   3. per headbox: LEDs off (`0c 05 80 …`), test-waveform upload, `06 0a 00 00 06 00`, ~100 ms,
      setup packet; expected counter := 1;
   4. first headbox only: `04 00 0a 00` (START).
4. Start streaming on each headbox, last to first. On Windows that is STREAM_START; with libusb,
   continuous bulk reads of `packets × 512` bytes from EP 0x86.
5. Loop: for each headbox in order, read one block, check counters, scale.
6. Stop: stop streaming on each headbox, then send STOP.

Win32 errors worth reporting on Windows: 5 ACCESS_DENIED (USB cable probably pulled out),
0x48F DEVICE_NOT_CONNECTED, 0x102 WAIT_TIMEOUT. Re-enumerate after any of them.

## 12. Firmware loading

The firmware is not part of this package. It is read at run time from the vendor's firmware-loader
driver file `Syn2ldr.sys`, which the user supplies. That file contains two EZ-USB `INTEL_HEX_RECORD`
arrays. Each record is 22 bytes (`u8 len, u8 0, u16 addr, u8 type, u8 data[16], u8 0`), and each
array ends with a type-1 record:

| File offset | Records | 8051 range | Role |
|---|---|---|---|
| 0x2EB8 | 59 + end | 0x0000–0x0403 | RAM loader (provides request 0xA3) |
| 0x0980 | 432 + end | 0x0000–0x15D3 | SynAmps firmware: device descriptor at 0x90, HS configuration at 0xAC, FS configuration at 0xDA, strings at 0xF0 |

Copies extracted directly from the vendor installer may still carry Inno Setup's CALL/JMP address
filter, which also alters a few firmware bytes. The loader detects and undoes it.

Load sequence (all requests `bmRequestType 0x40`, wIndex 0):

```
reset(1)  download(loader)  reset(0)  download(main)  reset(1)  reset(0)
reset(v):      request 0xA0, wValue 0x7F92 (FX CPUCS), 1 byte v; then the same to 0xE600 (FX2 CPUCS)
download(img): records with addr > 0x1B3F via 0xA3 (external RAM), then reset(1),
               then records with addr <= 0x1B3F via 0xA0
```

No record lies above 0x1B3F, so in practice everything is written with 0xA0. After the final
reset(0), the headbox re-enumerates as `0B6E:0006`.

## 13. Python implementation (`compumedics.synamps`)

* `constants.py`, `packets.py` – everything above as pure functions and dataclasses: byte-exact setup
  packet, EEPROM pack/unpack, stream parsing, scaling, impedance formula, test waveform.
* `transport.py`:
  * `WinIoctlTransport` – ctypes on the vendor driver, Windows.
  * `PyUsbTransport` – pyusb on `0B6E:0006`: commands to EP 0x02, data from EP 0x86, vendor
    requests 0xC0/0x40, and a reader thread doing `packets × 512`-byte bulk reads as the ring
    buffer.
  * `MemoryTransport` – connects to the simulator.
  * `find_usb_devices` lists 0006 devices and flags 0005 as needing firmware.
* `firmware.py` – reads the record arrays from a user-supplied `Syn2ldr.sys` (offset scan,
  installer filter detected and undone), parses the USB descriptors in the image, and runs the load
  sequence over pyusb. No firmware bytes are shipped.
* `device.py` – `SynAmpsDevice`: open/sort/EEPROM, `configure`, `start`, `read` (counter check with
  reset-on-error recovery), `stream`, `impedance`, and guarded `write_eeprom`/`erase_eeprom`.
  Decimation below 10 kHz is a simple boxcar mean.
* `simulator.py` – headbox-side model, including sync START, FIFO flush and impedance tone.
* `cli.py` – `compumedics synamps [--backend auto|win|usb|sim]` with the commands
  `list|info|eeprom|stream|impedance|firmware-info --driver Syn2ldr.sys|load-firmware --driver Syn2ldr.sys`.

## 14. Open questions

1. Whether the firmware download over libusb behaves exactly like the Windows loader on real
   hardware (for example the delay before re-enumeration), and whether writing the FX CPUCS address
   0x7F92 on an FX2 is harmless.
2. Meaning of setup bytes 20 and 24–33, mask bytes 0/1 (`0xA4`), and modes other than 1, 4 and 8.
3. How AC mode is realised in hardware.
4. One USB device per headbox is strongly suggested but not confirmed.
5. Raw sample width (int32 words; probably sign-extended 24-bit).
6. Purpose of the `05 41`, `02 02` and `09 01 40 …` commands and of EEPROM bytes 0x008, 0x4EA and
   0x502.
