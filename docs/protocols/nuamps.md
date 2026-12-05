# NuAmps / ScanLT – USB protocol

Compumedics Neuroscan NuAmps and ScanLT: 40-channel monopolar EEG amplifiers with a trigger port, connected over USB 2.0.

**Status:** Not yet validated against hardware.

Implementation: `src/compumedics/nuamps/` (`constants.py`, `packets.py`, `transport.py`, `device.py`, `simulator.py`, `cli.py`). Tests: `tests/test_nuamps_*.py`.

---

## 1. Hardware summary

| Property | Value |
|---|---|
| Channels | 40 monopolar (referenced to the ground lead) + 1 trigger channel |
| Sample rate | 1000 Hz, fixed |
| ADC | 22-bit, 0.06274 µV/LSB, range ±131.5 mV (263 mV peak-to-peak) |
| Low-pass | 400 Hz, 2nd-order Butterworth; no hardware high-pass |
| Trigger inputs | 8-bit stim port, 4-bit response pad (active low, pulled up), SYNC1 / SYNC2 TTL jacks |
| Display | 16-character headbox LCD |
| Models | NuAmps (model word 7181 = 0x1C0D), ScanLT (7069 = 0x1B9D) |

---

## 2. USB identity

| Item | Value |
|---|---|
| VID / PID | **0x0B6E / 0x1B8B** (same for NuAmps and ScanLT; the model word in the info block tells them apart) |
| WinUSB device-interface GUID | `{01526A39-CD51-4D92-A42F-0276B8511791}` |
| Device setup class | `{4BA31B53-556E-4865-81F7-A6865AF63C84}` ("Neuroscan USB Devices") |
| Interface | 0, alternate setting 0 |

On Windows the device is bound to WinUSB. Older Windows installs used a different host driver with the same wire protocol. On Linux and macOS, libusb (pyusb) works directly; Linux needs a udev rule such as:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0b6e", ATTR{idProduct}=="1b8b", MODE="0660", GROUP="plugdev"
```

### 2.1 Endpoints

The protocol uses exactly **one bulk IN and one bulk OUT endpoint** on interface 0. Hosts should locate them by walking the interface's endpoints: take the first bulk endpoint with direction IN and the first with direction OUT, and require a non-zero `wMaxPacketSize` on both. The endpoint addresses are unknown; they are likely 0x81/0x01 or 0x82/0x02.

Hosts read the IN pipe in chunks of `floor(0x4000 / wMaxPacketSize) * wMaxPacketSize` bytes.

### 2.2 Control requests

None. The protocol uses no vendor or class control transfers. Every command goes over the bulk OUT pipe.

---

## 3. Packet framing (both directions)

```
off   size  field
0     1     0xAA          start of frame
1     1     type
2     1     len           payload length
3     len   payload
3+len 1     0x55          end token
```

Total size is `len + 4`. Receiver rules:

* Skip bytes before an `0xAA`.
* Device→host packets of type **0x08** always carry one payload byte; their length byte is ignored. Host→device type 0x08 (LCD text) uses the length byte normally.
* A frame may span several bulk reads, so keep a reassembly buffer.
* The trailing `0x55` need not be enforced. A trigger packet without it is worth logging but is normally harmless.

---

## 4. Host → device commands (bulk OUT)

"Drain" means: wait about 10 ms, read the IN pipe, and repeat until a read returns no data.

| Type | Name | Payload | Meaning |
|---|---|---|---|
| 0x01 | SET_RATE | 1 byte | First `03`, then `04`. Likely the sample-rate code, `4` = 1000 Hz. The purpose of the `03` prelude is unknown |
| 0x02 | START | – | Begin streaming |
| 0x03 | STOP | – | Stop streaming. Wait 200 ms, then drain |
| 0x05 | SET_TRIGGER_MODE | 1 byte | `03` with the trigger channel enabled, `04` without |
| 0x08 | LCD_TEXT | 16 bytes | Headbox display text (§4.2) |
| 0x0A | ANALOG_MODE | 2 bytes | `80 80` acquisition (start sequence). `C9 8m` impedance test current, m = 0/1/2. `00 00` test signal off |
| 0x0B | UNKNOWN_0B | 1 byte `00` | Unknown; part of the start sequence |
| 0x0D | READ_INFO | offset, count | Read the 256-byte info block (§6) |

### 4.1 Start sequence

```
AA 01 01 03 55                  wait 100 ms
AA 0B 01 00 55                  wait 100 ms
AA 01 01 04 55     + drain      wait 150 ms
AA 05 01 03 55     + drain      wait 150 ms     (04 when the trigger channel is off)
AA 0A 02 80 80 55  + drain      wait 100 ms
begin reading the IN pipe
AA 02 00 55                     wait 250 ms
optionally show "1 kHz" on the LCD
```

If acquisition is already running, send the STOP sequence first.

### 4.2 LCD text

`AA 08 10 <16 bytes> 55` (20 bytes). Each ASCII character is translated with a 128-entry table (`constants.LCD_CHARMAP`). It is the identity for printable ASCII except `\`, `{`, `|` and `}`, which become blank, and `~`, which becomes `0xE9`. Unused cells are `0x20`. Text shorter than 16 characters may be centred with `(16 - n) / 2` leading blanks. Wait 200 ms after sending. Conventional texts are "1 kHz" during acquisition and "Impedance Test" during an impedance check. It is unknown whether the device accepts LCD text while idle; hosts normally send it only while acquiring.

### 4.3 Analog / impedance mode

```
mode in 0..2 (impedance):  AA 0A 02 C9 (0x80|mode) 55
mode 3 (test signal off):  AA 0A 02 00 00 55
then wait 200 ms
```

Drive voltage per mode: 0 → 9 V, 1 → 4.5 V, 2 → 2.25 V. Mode 0 is the standard impedance mode.

---

## 5. Device → host packets (bulk IN)

| Type | Name | Payload | Notes |
|---|---|---|---|
| 0x04 | SAMPLES | 122 bytes (`len` = 0x7A) | One sample of all channels (§5.1) |
| 0x06 | TRIGGER | n ≥ 2 bytes | Trigger-port bytes (§5.2) |
| 0x08 | LCD | 1 byte (length byte ignored) | Meaning unknown; ignore |
| 0x0D | INFO | 2 + n bytes | Info block reply (§6) |
| 0x14 | ERROR | unknown | Error report. More than 10 in a row with more than 0.5 s since the last good packet means the link should be reset (close, re-open, restart) |
| 0x16 | – | unknown | Meaning unknown; ignore |

### 5.1 Sample packet (type 0x04)

```
payload off  size   field
0            3×40   channel samples in wire order 0..39, each 24-bit BIG-endian two's complement
120          1      status   bit 0x40 = SYNC1 (active low), bit 0x10 = SYNC2 (active low)
121          1      counter  increments by 1 per sample, mod 256
```

Per 24-bit word `r`:

* bit 0 set → the sample is invalid (likely out of range); store `0x7FFFFFFF`
* bit 1: meaning unknown
* `adc = r >> 2` (arithmetic shift, 22-bit signed)

Correction with the factory calibration (§6.1):

```
value    = round_half_away((adc - offset[ch]) * gain[ch])
gain[ch] = (ref[0] - off[0]) / (ref[ch] - off[ch])      (0 if ref == off)
```

All channels are normalised to channel 0's span.

**Scaling:** `µV = value × 0.06274` (6.274e-8 V per count; 2²² counts = 263 mV).

**Trigger bits from status:** `trigger |= 1` if bit 0x40 is clear (SYNC1), `trigger |= 2` if bit 0x10 is clear (SYNC2).

**Lost packets:** compute `delta = counter - last` in 1..256 (an equal counter counts as 256). During normal acquisition, hosts may repeat the previous sample for each of the `delta - 1` missing samples. During an impedance test, gaps are simply skipped.

**Channel order:** logical channel *i* (electrode *i+1*) is read from wire slot `MAP[i]`. Index 40 is the trigger channel.

```
NuAmps (0x1C0D): 39 23 1 0 38 37 13 3 18 2 12 29 25 32 24 28 15 5 19 4
                 14 31 27 33 26 30 11 17 7 20 6 16 10 9 34 8 36 35 22 21 | 40
ScanLT:          1 0 3 2 5 4 7 6 9 8 11 10 13 12 15 14 17 16 18 19
                 20 34 22 21 25 24 27 26 29 28 31 30 32 33 23 38 39 37 36 35 | 40
```

Select the table from the model word in the info block, or from user configuration. Use NuAmps when the model is unknown.

### 5.2 Trigger packet (type 0x06)

```
payload: <trigger bytes: len-1> <counter u8>      then 0x55
```

`counter` is the sample counter of the sample the trigger bytes belong to. It may refer to a sample in the recent past or slightly ahead of the newest sample. Trigger packets are only relevant when the trigger channel is enabled.

Decoding is a state machine in which each byte is evaluated once the next byte arrives:

* **Top bits `00`:** stim bits 0..5. If the next byte has top bits `01`, its bit 5 adds 0x40 and its bit 0 adds 0x80, giving an 8-bit stim code. OR the code into trigger bits 0..7 if it is non-zero and differs from at least one of the two previous codes.
* **Top bits ≠ `00`:** response pad value `r = 0xF0 | ((b >> 1) & 0x0F)`. OR `r` into trigger bits 8..15 unless it is 0xF0 or 0xFF. An idle (pulled-up) pad reads 0xFF.
* **Restoration:** if the code is 0 twice in a row, the code before that was non-zero, and that code is at most 0x8F samples away, re-apply that code 3 samples earlier. This recovers a code lost in transmission.

Because triggers can arrive after their sample, hosts should hold back a short window of samples (64 in the Python client) before emitting them.

---

## 6. Info block (READ_INFO 0x0D)

1. **Probe:** send `AA 0D 02 00 00 55`. Poll the IN pipe (up to 100 reads, about 1 ms apart) for a type-0x0D reply. Its first two payload bytes are `hardware` and `firmware`. If either is 0 the info block is likely not valid.
2. **Block:** for `offset = 0, 0x30, …, 0xF0`, send `AA 0D 02 <offset> <min(0x30, 0x100-offset)> 55`. Wait (up to 100 reads) for a reply whose `payload[0] == offset`, `payload[1] == count` and `count == len - 2`. Copy `payload[2:]` to `block[offset:]`.

Reply layout: `AA 0D <2+n> <offset|hw> <count|fw> <n data bytes> 55`.

| Offset | Size | Field |
|---|---|---|
| 0x11 | u16 LE | model: 0x1C0D = 7181 NuAmps, 0x1B9D = 7069 ScanLT |
| 0x13 | u16 LE | serial number |
| 0x15 | u8 | production date in months since 2000-01: month = `v % 12` (0-based), year = `2000 + v / 12` |
| 0x23 | 175 B | calibration bitstream (§6.1) |
| other | | unknown |

The firmware byte reads as `major = fw >> 4`, `minor = fw & 0xF`. A conventional identity string is `"NuAmps(7181), SN: 1234, Production: 4-2015, Firmware: 4.1, Hardware: 3"`.

### 6.1 Calibration bitstream

Starting at bit 0 of byte 0x23, bits are read **LSB-first** within each byte. For each of the 40 wire channels in order:

* 15 bits signed → `offset[ch]`, sign-extended from bit 14, then `<< 2`
* 20 bits signed → `ref[ch]`, sign-extended from bit 19, then `<< 2`

---

## 7. Impedance test

* **Start:** while acquisition keeps running, send `ANALOG_MODE(0)` = `AA 0A 02 C9 80 55`. The amplifier injects a 30 Hz sine into all channels. Optionally show "Impedance Test" on the LCD.
* **Stop:** stop, re-open (STOP, info read), send `ANALOG_MODE(3)` = `AA 0A 02 00 00 55`, wait 200 ms, run the start sequence.
* **Estimate:** after every 200-sample block, over the last 5 blocks, all channels are measured against ground:

```
x      = corrected counts × 0.06274                           (µV)
U_i    = π · mean|x − mean(x)|                                (π × mean absolute deviation = peak-to-peak of a sine)
valid  = (max − min) ≤ 1e7 µV
Z_i    = (100 / U_drive) · U_i         U_drive = 9 V (mode 0), i.e. R_u / U = 100 MΩ / 9 V
N      = number of valid channels
R0     = min(Z) / (N + 1)                                     ground-electrode estimate (assumed equal to the best electrode)
R_i    = Z_i − N·R0 ; if some R_i < 0: R0 = Z_i / N and repeat
invalid channel → 250 000 Ω
```

A completely flat channel counts as valid with Z = 0, which forces R0 = 0.

---

## 8. Session sequence

1. **Open:** find the device (VID/PID, or the device-interface GUID on Windows), claim interface 0, locate the bulk pipes. Send the STOP sequence (`AA 03 00 55`, wait 200 ms, drain), wait 200 ms, read the info block (§6) and decode the calibration.
2. **Start:** §4.1.
3. **Stream:** one type-0x04 packet per sample at 1 kHz, interleaved with type-0x06 trigger packets. If no data arrives for several seconds, reset the link.
4. **Stop:** `AA 03 00 55`, wait 200 ms, drain.
5. **Reset link:** close, open, start.

---

## 9. Python client

* `transport.UsbTransport`: `bulk_write`, `bulk_read` (returns `b""` on timeout), `control_transfer` (not needed by the protocol).
  * `PyUsbTransport` imports pyusb lazily (`pip install compumedics[usb]`). It claims interface 0 and picks its first bulk IN/OUT endpoints.
  * `MemoryTransport` is a scripted in-memory fake.
* `packets`: framing, all commands, sample/trigger/info codecs, calibration, `TriggerDecoder`, `DeviceInfo`.
* `device.NuAmpsDevice`: `open()` (stop + info + calibration), `start(trigger=True)`, `stop()`, `samples()`, `stream(duration)`, `set_lcd_text()`, `impedance()`, `start_impedance()`/`stop_impedance()`.
  * Samples carry `counts` (logical electrode order, corrected), `microvolts`, `trigger` and `interpolated` (a repeated sample standing in for a lost packet).
  * `compute_impedances()` implements §7.
* `simulator.NuAmpsSimulator`: a device-side implementation behind `UsbTransport` with virtual time.
* CLI: `compumedics nuamps [--simulate] {list,info,stream,impedance,lcd}`.

---

## 10. Open questions

1. Endpoint addresses and `wMaxPacketSize`; check with `lsusb -v -d 0b6e:1b8b`.
2. What the `SET_RATE 03` prelude and command `0x0B 00` do, and whether other rate codes (125/250/500 Hz) exist.
3. `SET_TRIGGER_MODE` values other than 3/4 (a 12-bit trigger mode may exist).
4. Payload of error packets (0x14) and of device packet types 0x08 / 0x16.
5. Bit 1 of each 24-bit sample word, and the other status-byte bits (0x80, 0x20, 0x0F).
6. Whether LCD text is accepted while idle.
7. Whether the device sends zero-length packets while idle (draining relies on reads returning no data).
8. The remaining info-block bytes (0x00–0x10, 0x17–0x22, 0xD2–0xFF), and whether a user-writable EEPROM area exists.
9. Synchronising several cascaded amplifiers (they likely need to share a USB hub).
