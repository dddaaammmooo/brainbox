# Neuvo – network protocol

Status: not yet validated against hardware.

Device type GUID (used by host device lists): `{ABC50085-74F0-4600-9882-995E8DCC240D}`.

All structures are little-endian. IP addresses inside records are `inet_addr` values (network byte order in memory).
Statements marked "likely" are uncertain; anything not known is called "unknown".

---

## 1. Transport overview

| Channel | Proto | Address / port | Direction | Notes |
|---|---|---|---|---|
| Control + data | TCP | device IP : **4567** (0x11D7) | both | One connection carries commands and data. Hosts should set `TCP_NODELAY`. |
| Discovery beacons | UDP multicast | **234.0.0.1 : 5813** (0x16B5) | device → hosts | Listeners bind 0.0.0.0:5813 with `SO_REUSEADDR` and join the group on every non-loopback interface. |
| Network / option config | UDP multicast | **234.0.0.1 : 5814** (0x16B6) | host → device | The 0xA8-byte record is sent once per interface, with `IP_MULTICAST_IF` set for each. |
| Firmware upgrade | TCP (FTP) | device IP : 21 | host → device | The contents of an unpacked `.nfw` archive are uploaded over FTP, after which the unit reboots. The credentials are not covered by this specification. |

Acquisition needs only the device's IP address; the multicast channels serve discovery and configuration.

The unit accepts **one** TCP client. A second connection attempt is refused (`ECONNREFUSED`), which means
"Neuvo already in use".

---

## 2. Message framing (TCP 4567)

Every message in both directions starts with an 8-byte header:

```
off size field
0x00 u32  type     host→device: Command (§3); device→host: Message (§4)
0x04 u32  length   host→device: number of u32 payload words
                   device→host: payload size in bytes (only needed for compressed DATA)
0x08 ...  payload
```

* Host→device: the header and the payload may be written separately, for example `{7, 2}` followed by 8 bytes.
* Device→host: every message type except compressed DATA has a fixed payload size (§4). For compressed DATA, read
  `length` bytes. A host that receives an unknown type should close the connection and reconnect. Whether `length`
  is meaningful for the fixed-size types is unknown.

---

## 3. Commands (host → device)

| type | Name | Payload words | Use |
|---|---|---|---|
| 2 | ACQUIRE | `on` (0/1) | Start/stop streaming, for firmware rev ≤ 1.06 **or** ≥ 3.0 |
| 3 | IMPEDANCE | `on` | Impedance-test mode on/off. The headbox buttons can also toggle it (§6.4). |
| 4 | CAL_SIGNAL | `on` | Calibration signal on/off |
| 5 | IMPEDANCE_LEDS | `amp, code, m0..m8` (11 words) | Headbox impedance LEDs, one message per amplifier (§3.3) |
| 6 | PHOTIC_ENABLE | `on` | Photic stimulator on/off |
| 7 | PHOTIC_PARAMS | `frequency, brightness` | Photic parameters. Send them once both values are known. Units unknown. |
| 8 | GET_DESCRIPTIONS | `0` | Send right after INFO when rev > 1.06. The device replies with DESCRIPTIONS (type 8). |
| 9 | ACQUIRE_AT_RATE | `rate` Hz, or `0` = stop | Start/stop for firmware 1.06 < rev < 3.0 |
| 12 | TIME_SYNC | host time in ms | The device replies with TIME_SYNC (type 12). |

The device does not acknowledge commands. The only commands that get a reply are GET_DESCRIPTIONS and TIME_SYNC.

### 3.1 Start/stop selection

```
compressed = (rev >= 3.0)
if not compressed and rev > 1.06:   send {9,1}[ on ? master_rate : 0 ]
else:                               send {2,1}[ on ]
```

`rev` is the unit's firmware revision. It is **not** reported over TCP 4567, so the host must be configured with it.
The beacon firmware word (§7.1) is likely the same number. If the connection is lost while acquiring, hosts should
send the start command again after reconnecting.

### 3.2 Master rate

The supported channel rates are 100, 200, 250, 500, 1000, 1250, 2000, 2500, 5000 and 10000 Hz. Take the highest
enabled channel rate `r` and try `m = 5000, 5000+r, …`. The first `m ≤ 10000` that every enabled rate divides is the
master rate; if none does, use 10000. Compressed firmware always runs at 10000 Hz. The device streams at the master
rate, and the host decimates to each channel's rate with its own anti-alias filter.

### 3.3 Impedance LED command

```
word 0      amplifier index 0..3
word 1      threshold LED code = {0x02,0x04,0x08,0x10,0x20,0x40}[idx]   (default idx 2)
word 2..10  mask bytes m0..m8, one per word (zero-extended)
```

A channel `c` (0..69) whose impedance is at or above the threshold sets a bit in the mask:

* c < 64: bit `c%8` of `m[8 - c//8]`.
* c = 64..69: bit `(c%4)*2` of `m0`. Channels 68 and 69 therefore share bits with 64 and 65.

The thresholds for idx 0..5 are **2, 2.5, 5, 10, 20 and 50 kΩ**.

---

## 4. Messages (device → host)

| type | Name | Payload size |
|---|---|---|
| 0 | INFO | 0x8D4 |
| 1 | DATA | raw: `words_per_packet*4`; compressed: header `length` |
| 8 | DESCRIPTIONS | 0x170 |
| 10 | SHORT_INFO | 0x14 |
| 11 | AUX | 100 |
| 12 | TIME_SYNC | 0x10 |

### 4.1 INFO (type 0, 0x8D4 bytes)

```
off    type          field
0x000  u32           n_amplifiers       0 = no amplifiers present (error)
0x004  f32           volts_per_bit      default scale per count (until DESCRIPTIONS arrives)
0x008  u32           words_per_packet   raw DATA payload = this * 4 bytes
0x00C  u32           unknown
0x010  u32           samples_per_packet
0x014  f32[4][70]    gain[amp][ch]
0x474  f32[4][70]    offset[amp][ch]
```

The device sends INFO as soon as the TCP connection is up, before the host sends anything. A first receive buffer of
0x8DC bytes (8 + 0x8D4) is therefore enough. Afterwards, receive buffers need `words_per_packet*4 + 8` bytes (raw) or
`words_per_packet*6 + 8` bytes (compressed). The compressed figure is the worst case, where every value is escaped
and takes 6 bytes.

### 4.2 SHORT_INFO (type 10, 0x14 bytes)

The first five words of INFO, without calibration. A host needs only `n_amplifiers`, `words_per_packet` and
`samples_per_packet` from it. When the device sends SHORT_INFO instead of INFO is unknown.

### 4.3 DESCRIPTIONS (type 8, 0x170 = 4 × 0x5C bytes)

One record per amplifier slot. The strings are UTF-16LE, NUL-terminated within their fields:

```
+0x00 wchar[3] FWRev     +0x06 wchar[5] ABPN   +0x10 wchar[5] ABSN   +0x1A wchar[3] ABRev
+0x20 wchar[5] DBPN      +0x2A wchar[5] DBSN   +0x34 wchar[3] DBRev
+0x3A wchar[5] LBPN      +0x44 wchar[5] LBSN   +0x4E wchar[3] LBRev
+0x54 f32 ACGain (informational)               +0x58 f32 DCGain
```

The prefixes are part number (PN), serial number (SN) and revision (Rev) for three boards. AB and DB are likely the
analog and digital boards; the third board (LB) is unknown.

Once DESCRIPTIONS has arrived, each amplifier's volts per count is **`(0.2980232238769531 / DCGain) / 1e6`**.
0.298 µV is 5 V / 2²⁴, so the ADC is likely 24-bit with a 5 V span. An amplifier whose DBPN is `"8548"` uses the
second impedance formula (§6.3).

### 4.4 TIME_SYNC reply (type 12, 16 bytes)

```
+0x00 u32   word0     likely an echo of the host time; can be ignored
+0x04 u32   unknown
+0x08 u64   device_ns likely device time in ns, derived from the 32-bit sample counter;
                      hosts add counter_wraps * 2^32 * (1e9 / master_rate)
```

### 4.5 AUX (type 11, 100 bytes)

AUX carries the external, slow channels. It consists of 5 records of 20 bytes, each holding 4 sub-records of the
form `<u8 tag><4 data bytes>`. For each of the `samples_per_packet` samples, take the **tag from record 0** and the
**data from record `sample*5 // samples_per_packet`**.

| tag | data → aux channel (index within the 28 aux channels) |
|---|---|
| 0x01 | 4 bytes → aux 1..4 (External DC 1..4), raw byte values |
| 0x82 | `u16 b0|b1<<8` → aux 17 (External Pressure 1); `u16 b2|b3<<8` → aux 18 (External Flow 1) |
| 0x77 (`'w'`) | b0 → aux 25 OxStatus (see below); `u16 b1|b2<<8` → aux 26 HR, values > 510 → 0; `b3` → aux 27 SpO2, values > 126 → 0 |
| 0x60 | ignored |

OxStatus from the status bits in b0:

* all of 0x10, 0x20, 0x40 and 0x80 set → 0 Good
* otherwise, 0x10 set → 1 Marginal
* otherwise, 0x08 set → 2 Poor
* otherwise → 3 Off

AUX values persist: each one stays in force until a later AUX message overwrites it. The physical scaling of the DC,
pressure and flow values is unknown.

### 4.6 DATA (type 1)

#### Raw format (rev < 3.0)

`words_per_packet` int32 words, laid out as `[amp][sample][72]` (`index = amp*(nsamp*72) + sample*72 + k`):

```
k = 0       sample counter
k = 1..70   channels 0..69 (64 EEG, BP 1-4, HL 1-2)
k = 71      status word (byte 0 trigger, byte 1 inverted digital inputs, byte 2 headbox button)
```

#### Compressed format (rev ≥ 3.0)

```
u32 counter                                  (one per packet)
for amp in 0..n_amplifiers-1:
  for v in 0..70:                            (70 channels + status word)
    i32 first sample
    repeat samples_per_packet-1 times:
      i16 d;  if d == -32768:  i32 value follows (unaligned, 6 bytes total)
              else:            value = previous - d      (note: minus)
```

The compressed format has no per-sample counter word; sample `s` has counter `counter + s`.

#### Calibration (both formats)

`count = trunc((raw - offset[amp][ch]) * gain[amp][ch])`, truncating toward zero. The value in volts is
`count * volts_per_bit[amp]` (§4.3).

#### Recommended host frame layout

Represent each sample as `n_amplifiers*70 + 28` integers: the amplifier blocks for the amplifiers present, followed
by the 28 aux channels. Aux 0 (Trigger) is `(0xFF - status.byte1) << 8 | status.byte0`, taken from **amplifier 0**.

Channel ids 0..307 map onto this frame as follows: an id below 280 is amplifier `id // 70`, channel `id % 70`; an id
of 280 or above is aux `id - 280`. The names are in §8.

#### Sequence check

Track one expected counter: start from the first packet's counter, advance it by `samples_per_packet` each packet,
and allow it to wrap at 32 bits. If a later packet carries a different counter, the host should close the connection
and reconnect. The exception is a new counter of 1 or 2, which means the stream restarted.

---

## 5. Session sequence

1. Connect TCP to device:4567 with `TCP_NODELAY`. If the connection is refused, another host is connected.
2. The device sends INFO. If rev ≥ 3.0, expect compressed DATA and a master rate of 10000 Hz.
3. If rev > 1.06, send `GET_DESCRIPTIONS {8,1}[0]`. The device sends DESCRIPTIONS, which gives each amplifier's
   volts per count.
4. Choose the master rate from the enabled channel rates (§3.2).
5. Start with `{9,1}[rate]` or `{2,1}[1]` (§3.1). DATA packets follow, with AUX messages interleaved.
6. Optional commands while connected:
   * `{3,1}[1]` turns on impedance mode; send LED updates `{5,11}` every 6th DATA packet.
   * `{4,1}` sets the calibration signal.
   * `{6,1}` and `{7,2}` control the photic stimulator.
   * `{12,1}` requests a time sync.
7. Stop with `{9,1}[0]` or `{2,1}[0]`.

Recommended timeouts:

* While acquiring, a host should close and reconnect if no DATA has arrived for 10 s (counted from the last DATA
  packet or start command).
* After a disconnect, retry the connection every 5 s.

---

## 6. Status word, events and impedance

### 6.1 Status word (raw k=71 / compressed value 70)

* **Byte 0, trigger code.** A change to a non-zero value is a trigger event. Hosts can timestamp it by interpolating
  across the packet.
* **Byte 1, digital inputs (inverted).** `0xFF - byte1` gives bits 0..7 = inputs 1..8. Hosts should debounce: report
  a change only after it has been stable for 15 ms.
* **Byte 2, headbox button state** (per amplifier); see §6.4.

### 6.2 (reserved)

### 6.3 Impedance values

While impedance mode is on, compute the impedance from every DATA packet. For each channel, take
`p2p = (max - min of the calibrated counts over the packet) * volts_per_bit * 1e6` (µV), then:

```
default digital board:   Z_k = ((2.0e7  - p2p*10010) / (p2p - 2.0e6 ) + 0.4) * 1.1
DBPN == "8548":          Z_k = ((4.36e7 - p2p*10010) / (p2p - 4.36e6) + 9.1) * 1.11
impedance = max(0, Z_k) kOhm
```

Every 6th packet, compare the values with the current threshold and send §3.3 for each amplifier.

### 6.4 Headbox buttons (status byte 2)

* In impedance mode:
  * 1 → next threshold (wraps 5→0)
  * 2 → previous threshold (wraps 0→5)
  * 3 → leave impedance mode: the host sends `{3,1}[0]`
* Not in impedance mode: 2 → enter impedance mode: the host sends `{3,1}[1]`

---

## 7. Discovery & configuration (UDP multicast)

### 7.1 Record layout (0xA8 bytes; beacons and requests share it)

```
off   type        beacon meaning                       request meaning
0x00  u32         likely 0                             command: 1 SET_NETWORK, 3 SET_NETWORK_AND_SERIAL, 4 SET_OPTIONS
0x04  u32         unknown                              copied from the beacon
0x08  u32         serial number (identity key)         unchanged: identifies the target unit
0x0C  u32         DHCP assigned (0/1)                  new DHCP flag   | cmd 4: PIN (low 16 bits)
0x10  u32         IP address (inet_addr)               new IP          | cmd 4: option flags
0x14  u32         subnet mask                          new mask
0x18  u32         default gateway                      new gateway
0x1C  wchar[64]   device name (UTF-16LE)               new name
0x9C  u32         option flags | PIN (see below)       cmd 3: new serial number; 0 = unchanged
0xA0  u32         firmware version                     SET_OPTIONS needs >= 0x107
0xA4  u32         unknown
```

To change network settings, copy the beacon, edit the fields and send it with command 1. Use command 3 to also set a
new serial number in +0x9C. The unit restarts after applying a request.

Units beacon frequently. A host can forget a unit after about 1.8 s without a beacon.

Option flags:

| bit | Option |
|---|---|
| 0x10000 | Enable PIN on display |
| 0x20000 | Enable display logging |
| 0x40000 | Enable service logging |
| 0x80000 | Saturation reduction |
| 0x0000FFFF | PIN number; the packing of its four digits is unknown |

The bit values are reliable, but which bit belongs to which option is less certain.

For command 4, the flags go into the **+0x10** slot and the PIN into **+0x0C**. Beacons report both in +0x9C.

### 7.2 Ping / upgrade
A plain ICMP echo works as a reachability check. Firmware upgrade is described in §1.

---

## 8. Channel map

| ids | names | type | notes |
|---|---|---|---|
| 70·h + 0..63 (h = headbox 0..3) | `1`..`256` | EEG | range 0.4 V DC / 0.0019 V AC, impedance yes |
| 70·h + 64..67 | `BP 1`..`BP 16` | bipolar | |
| 70·h + 68..69 | `HL 1`..`HL 8` | high-level | range 5 V |
| 280 | Trigger | trigger | aux 0 |
| 281..296 | External DC 1..16 | DC | ranges 2 V / 20 V |
| 297..304 | External Pressure n / External Flow n (n = 1..4) | pressure/flow | cmH2O, ±64 / ±8 |
| 305 | OxStatus | discrete | Good / Marginal / Poor / Off |
| 306 | HR | | BPM 0..255 |
| 307 | SpO2 | | % 0..100 |

Configuration options: 1..4 headboxes, AC/DC coupling (AC: 0.0017 V range, 0.05 Hz high-pass), "Deblocking". No wire
command is known for the coupling or deblocking options, so they may be host-side only.

---

## 9. Firmware revision

The revision controls the start command (§3.1), whether DATA is compressed (rev ≥ 3.0) and whether DESCRIPTIONS is
requested (rev > 1.06). There is also a boundary at rev 3.09 whose significance is unknown. The Python client takes
the revision as a parameter (default 3.09).

---

## 10. Error conditions and recommended host behaviour

| Condition | Host behaviour |
|---|---|
| `connect` refused | Report "Neuvo already in use" |
| INFO / SHORT_INFO with 0 amplifiers | Report "no amplifiers present" |
| Unknown message type | Close the socket and reconnect |
| DATA counter jump (other than to 1 or 2) | Close the socket and reconnect |
| No DATA for 10 s while acquiring | Close the socket and reconnect |
| Connection closed by the device | Reconnect every 5 s |

The device sends no error or result codes on TCP 4567.

---

## 11. Python implementation (`compumedics.neuvo`)

| Module | Contents |
|---|---|
| `packets` | Encode and decode every structure above, plus `choose_master_rate`, `start_stop_command`, `impedance_kohm` and `impedance_led_mask` |
| `stream` | `StreamParser` splits the TCP stream into messages using the per-type size rules. `SampleDecoder` adds calibration, the sequence check, AUX merging and the frame layout. |
| `transport` | `NeuvoLink`, the TCP connection; raises `DeviceBusy` when refused |
| `device` | `NeuvoDevice`, the session API: connect → INFO → DESCRIPTIONS, start/stop, samples, impedance, photic, calibration signal, time sync |
| `discovery` | Beacon listening, and network and option change requests |
| `simulator` | `NeuvoSimulator`, a fake unit (TCP and UDP) used by `tests/test_neuvo_*.py` |

The `compumedics neuvo …` command line offers scan / status / stream / impedance / set-ip / set-options / simulate.

---

## 12. Open questions

1. INFO is assumed to arrive unsolicited on connect. This needs confirming on hardware.
2. The meaning of GET_DESCRIPTIONS' argument and of INFO +0x0C, and when SHORT_INFO is sent instead of INFO.
3. The meaning of the device→host header `length` for messages other than compressed DATA.
4. Real `samples_per_packet` / `words_per_packet` values, and whether raw DATA is padded beyond `nAmps*nsamp*72`
   words.
5. The units of the photic frequency and brightness, and what the calibration signal injects.
6. The physical scaling of the External DC, Pressure and Flow aux values. Only one 0x01 slot and one 0x82 slot are
   specified, so how DC 5..16 and Pressure/Flow 2..4 are carried is unknown.
7. TIME_SYNC reply words 0 and 1, and whether `device_ns` is derived from the counter.
8. The values real units send in beacon word 0, +0x04 and +0xA4, and how the PIN is packed in +0x9C (separate digits
   or binary).
9. Whether the beacon firmware word +0xA0 encodes the firmware revision (e.g. 0x135 ↔ 3.09).
10. What headbox "Deblocking" and AC/DC coupling change on the wire, if anything.
