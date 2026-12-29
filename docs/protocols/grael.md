# Grael PSG / Grael EEG – network protocol

Status: not yet validated against hardware.

All multi-byte fields are **little-endian**.

---

## 1. Transports

| Channel | Protocol | Port | Direction |
|---|---|---|---|
| Discovery beacon | UDP broadcast | **5710** | device → LAN |
| Commands / replies | UDP unicast (broadcast for `IpAd`) | **5705** | host ↔ device |
| Sample stream | TCP | **5707** | device → host |

* The host's command socket is a UDP socket bound to an ephemeral port and connected to `device:5705`.
* The beacon listener binds UDP 5710 with `SO_BROADCAST` and `SO_REUSEADDR`.
* An optional external DC input box ("EX-Link") is a separate device on TCP 10001. It speaks its own ASCII protocol (`M0018`, `X00`, `L…`, `S1`) and is not part of the Grael protocol.

---

## 2. Packet header

Commands (host → device):

```
off  size  field
0x00 u32   magic       always 0x12
0x04 u32   device_id   unique per unit, taken from the unit's beacon
0x08 u32   opcode      four-character code (see §3)
0x0C …     payload
```

Replies (device → host) carry a fourth header word:

```
0x00 u32 magic (0x12)   0x04 u32 device_id (echo)   0x08 u32 opcode (echo)
0x0C u32 result         0x10 … payload
```

A reply is valid when it is at least 16 bytes long, its length is a multiple of 4, and words 0–2 echo the request.

### Four-character codes

Opcodes are four ASCII characters packed big-endian into a `u32` (`'DSts'` = `0x44537473`). The `u32` is then sent little-endian, so the bytes on the wire appear reversed (`73 74 53 44`, "stSD").

---

## 3. Commands (UDP 5705)

| Opcode | Value | Length | Payload after the header |
|---|---|---|---|
| `'DSts'` | 0x44537473 | 12 | none: get status (§4) |
| `'PROM'` | 0x50524F4D | 16 | read non-volatile page: `u32 page` (0 = calibration table, 3 = option flags) |
| `'PROM'` | 0x50524F4D | 528 | write page: `u32 page`, then a 512-byte block (`u32 0xDEADFACE, u32 count (≤ 70)`, calibration records…) |
| `'Rate'` | 0x52617465 | 20 | `u32 master_rate` (256 / 512 / 1024 / 2048), `u32 resp_impedance_enable` |
| `'SWav'` | 0x53576176 | 20 | `u32 mode, u32 param`: `(0,0)` off, `(4,1)` calibration signal, `(0x10, 2/4/8)` impedance test tone |
| `'LDac'` | 0x4C446163 | 268 | 256-byte DAC waveform (unsigned 8-bit): a sine for the impedance test, a 25 % duty square for calibration |
| `'ILed'` | 0x494C6564 | 20 | `u32 mask_lo` (electrodes 0–27), `u32 mask_hi` (higher channels): headbox impedance LEDs |
| `'Name'` | 0x4E616D65 | 20 + n | UTF-8 device name, ≤ 100 characters, NUL terminated. Packet length = `floor(len_with_nul / 4) * 4 + 20`, zero padded |
| `'IpAd'` | 0x49704164 | 12 / 24 | without a payload: read the IP settings. With `u32 ip, u32 netmask, u32 gateway`: set them; `ip = 0` selects DHCP (v2 hardware). **Always sent to 255.255.255.255:5705** so it works before the unit has a valid address |
| `'FwUp'` | 0x46775570 | – | firmware upgrade (`GRAELnnn.BIN`, transferred by offset, then validate / erase / write / verify). Not documented further and not implemented |

**Set-IP flow:** broadcast `IpAd` without a payload. The reply payload is the current `[ip, mask, gateway]`. Broadcast `IpAd` again with the new three words; the reply echoes the new settings. A static configuration must not use 0.0.0.0 for the IP or the netmask.

### Flow control

* Keep one command outstanding at a time and queue the rest.
* Re-send an unanswered command every **1.5 s**. Give up after about **6 s**.
* A reply matches when its opcode and device id equal the request's.

### Result codes (reply word 3)

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | bad (unknown or unsupported) command |
| 2 | transient; re-send the command |
| 3 | bad command parameter |
| 4 | device busy, for example while streaming to another host |
| 5 | insufficient memory; transient, re-send |
| 6 | calibration table invalid |
| 7 | no strobe present |
| 8 | no response from the strobe |

---

## 4. Status reply (`'DSts'`)

Offsets are from the start of the reply.

| Off | Type | Field |
|---|---|---|
| 0x10 | u32 | hardware version (high 16 bits major, low 16 bits minor) |
| 0x14 | u8[6] | MAC address (followed by 2 pad bytes) |
| 0x1C | u32 | firmware version (high.low) |
| 0x20 | u32 | firmware build |
| 0x24 | u32 | IP address |
| 0x28 | u32 | netmask |
| 0x2C | u32 | default gateway |
| 0x30 | u32 | current stream destination IP (valid when flags & 3) |
| 0x34 | u32 | flags |
| 0x38 | char[≤ 65] | UTF-8 device name, NUL terminated |

Flags: bits 0–1 give the mode (0 = idle; bit 0 set = streaming, raw if bit 2 is set, otherwise cooked; bit 1 alone = test mode). Bit 3 = calibration data bad, bit 4 = DHCP, bit 5 = oximeter present.

IPv4 fields are little-endian `u32` numbers like every other field, so the address bytes appear reversed on the wire: 10.1.2.3 is sent as `03 02 01 0A` (seen on a v1 unit in the beacon, `DSts` and `IpAd` replies).

Other replies:
* `'PROM'` page 0: `0x10 page`, `0x14 0xDEADFACE`, `0x18 count (≤ 70)`, then calibration records.
* `'PROM'` page 3: `0x10 page`, `0x14 0xDEADBEEF`, `0x18 flag byte` (bits 0–2 option flags), `0x1C u32`.
* `'Rate'`: accepted when `result ∈ {0, 4}` and the echoed word at 0x10 equals the requested rate.
* `'IpAd'`: payload is exactly `ip, netmask, gateway`.

---

## 5. Sample stream (TCP 5707)

A continuous byte stream of fixed **264-byte frames** (66 × u32), one per tick of the master rate:

| Word | Bytes | Content |
|---|---|---|
| 0 | 0x000 | `0xFFFFFFFF` sync |
| 1 | 0x004 | `u32` sequence number, +1 per frame |
| 2–57 | 0x008–0x0E7 | **float32** channels 0–55 (word = channel + 2) |
| 58 | 0x0E8 | `int32` status word (meaning unknown) |
| 59–62 | 0x0EC–0x0FB | **int32** channels 56–59 (word = channel + 3): SpO2, pulse, oximeter status, pleth |
| 63–65 | 0x0FC–0x107 | unused |

* **Resync:** accept a frame when it starts with the sync word and the next frame also starts with the sync word and `seq + 1`. Otherwise skip forward to the next `0xFFFFFFFF` word.
* **Gaps:** a jump in `seq` means frames were lost. Hosts should pad the missing samples.
* **Per-channel rates:** the device streams every channel at the master rate. The master rate is the smallest power of two that is ≥ the highest requested channel rate, with a minimum of 256. Hosts low-pass filter each channel at 0.4 × its target rate, then decimate.
* **Idle timeout:** if no stream data arrives for 8 s, close the TCP connection and reconnect.
* At 2048 Hz the stream is about 540 KB/s.

### Channel map

| Ids | Names | Notes |
|---|---|---|
| 0–31 | Fp1 Fp2 F7 F3 Fz F4 F8 T7 C3 Cz C4 T8 M1 P7 P3 Pz P4 P8 M2 O1 O2 E1 · 23–26 spare · E2 · 28 spare · EMG1–3 · 32 spare | EEG / EOG / EMG, ranges 1–500 mV |
| 32–47 | ECG, Leg/L, Leg/R, 36–48 spare | bipolar |
| 48 | Resp Imp | 2 V |
| 49 / 50 | Thor / Abdo | 2 V |
| 51 | Pressure | cmH2O, ±100 |
| 52 | Airflow | cmH2O, ±10 |
| 53 | Light | Off / On |
| 54 | Position | Right / Supine / Left / Prone / Upright |
| 55 | Mic | 2 V |
| 56 | SpO2 | % |
| 57 | Pulse | bpm |
| 58 | Ox Status | Good / Poor / Off |
| 59 | Pleth | |

Rates: 16–2048 Hz for EEG and respiratory channels; 16–256 Hz for oximetry.

---

## 6. Session sequence

1. Listen for a beacon on UDP 5710 to learn the unit's address and `device_id`.
2. `DSts`. The first reply confirms the unit is present.
3. `PROM` page 0 and page 3 (calibration and options).
4. `Rate` with the master rate.
5. Connect TCP 5707 and read frames.
6. Optional: `LDac` + `SWav` for the calibration signal or the impedance test, and `ILed` for the electrode LEDs. For impedance, cycle the `SWav` param through 4, 8 and 2 while measuring the tone amplitude on each channel.
7. Stop by closing the TCP connection. Send `SWav (0,0)` to switch off any test signal.

---

## 7. Discovery beacon (UDP broadcast → 5710)

Valid if at least 32 bytes long and the model code is known.

| Off | Type | Field |
|---|---|---|
| 0x00 | u32 | model: 0x12 Grael v2, 0x16 Grael EEG v2, 0x17 Grael PSG, 0x18 Grael LT |
| 0x04 | u32 | device_id |
| 0x08 | u32 | hardware version (high 16 bits > 1 means a v2 unit) |
| 0x14 | u32 | IPv4 address (0.0.0.0 while waiting for DHCP) |
| 0x1C | char[] | UTF-8 device name |

Units beacon periodically and take up to about 30 s after power-on to appear. Beacons are not routed, so the host must be on the same subnet.

---

## 8. Open questions

* `FwUp` packet sequence.
* Meaning of frame word 58 and words 63–65.
* Beacon fields 0x0C–0x13 and 0x18–0x1B.
* Layout of the individual calibration records on page 0.

---

## 9. Python implementation (`compumedics.grael`)

| Module | Contents |
|---|---|
| `constants.py` | ports, opcodes, result codes, flags, channel table |
| `packets.py` | command builders, reply/status/beacon parsers, DAC tables |
| `control.py` | `ControlChannel`: one command in flight, retransmit, retry policy |
| `discovery.py` | `listen`, `scan` |
| `stream.py` | `FrameParser` (resync rule above), `StreamClient` (gap tracking, idle timeout) |
| `device.py` | `GraelDevice`: status, name, IP/DHCP, rate, calibration/impedance signals, LEDs, streaming |
| `simulator.py` | `GraelSimulator`: beacons, control replies, TCP frame stream |
| `cli.py` | `compumedics grael scan / status / ip / name / stream / simulate` |
