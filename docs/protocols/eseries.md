# E-Series – network protocol

Status: Not yet validated against hardware.

## 1. Overview

* Everything is **IPv4 UDP multicast on port 3456** (`0x0D80`). The three logical
  channels use different groups:

  | Purpose | Direction | Group |
  |---|---|---|
  | Announcement / discovery | device → host | `234.5.6.8` |
  | Commands | host → device | `234.5.6.7` |
  | Samples | device → host | `234.6.<id>>8>.<id&0xFF>` |

* There is no TCP, no broadcast, no unicast and **no acknowledgement** of any command.
  Hosts never need to read from the command group.
* The device is identified by a **16-bit device number** that the host must already
  know. It is conventionally displayed as `"E-Series (<n>)"`.
* All integers are little-endian.
* Master sample rate is **512 Hz, one sample of every input per packet**.

## 2. Sockets

Recommended socket setup for each group:

1. UDP socket, `SO_REUSEADDR`.
2. Bind to port 3456 (on Linux/macOS bind to `0.0.0.0:3456`; a socket bound to a unicast
   interface address does not receive multicast there).
3. `IP_MULTICAST_IF` = the local interface address facing the device.
4. `IP_ADD_MEMBERSHIP {group, interface}`.

Multicast TTL is the default (1), so the device must be on the same L2 segment as the
host. Give the data socket `SO_RCVBUF` of at least 64 KiB.

## 3. Session sequence

1. **Listen for announcements**: join `234.5.6.8:3456` on every non-loopback interface
   (up to 20).
2. **Announcement**: read up to 64 bytes per datagram. Accept a datagram if it is
   non-empty and **its first u16 equals the device number**. Nothing else in the
   datagram has a known meaning.
3. On the interface that heard the announcement:
   * join the data group `234.6.hi.lo:3456`;
   * set up the command socket for `234.5.6.7:3456` (send only);
   * send **START** `(3, 0x0200, 0xFFFF)`;
   * stop listening for announcements.
4. **Configuration**: send a `SET_GAIN` for every enabled channel 0..43 (§5.2), each sent
   twice (§4.2).
5. **Streaming**: the device sends 512 packets/s to the data group (§6).
6. **Watchdog**: every 512 consecutive packets, if they took more than 1500 ms to arrive,
   re-send START.
7. **Shutdown**: if the host switched the calibration signal on, send `CAL_SIGNAL(0)`.
   **There is no stop/disconnect command**; whether the device stops streaming by itself
   is unknown.

## 4. Commands (host → `234.5.6.7:3456`)

### 4.1 Packet

8 bytes:

| Offset | Type | Field |
|---|---|---|
| 0 | u16 | device number |
| 2 | u16 | command |
| 4 | u16 | p1 |
| 6 | u16 | p2 (`0xFFFF` when unused) |

### 4.2 Timing / reliability

* Hosts should pace commands 50 ms apart.
* `SET_GAIN` commands should be sent twice: once immediately and once again ≥ 20 ms
  later (when configuring many channels, send all of them, then repeat the list).
* No reply is sent.

### 4.3 Opcode table

| Cmd | Name | p1 | p2 | Notes |
|---|---|---|---|---|
| 1 | IMPEDANCE_MODE | 1 = on, 0 = off | `0xFFFF` | impedance test signal |
| 3 | START | `0x0200` (512) | `0xFFFF` | likely "start streaming at the 512 Hz master rate" |
| 4 | SET_GAIN | hardware input = word − 2 (§5.2) | gain code `(range_index % 5) << 8` | |
| 5 | ELECTRODE_LEDS | bank: 0 → channels 0-15, 1 → channels 16-31 | 16-bit mask, bit n = electrode above threshold | likely headbox LEDs |
| 6 | PHOTIC | `512 / (2·f)` (integer division), 0 = off | `0xFFFF` | likely half period in 1/512 s units |
| 8 | CAL_SIGNAL | 2 = on, 0 = off | `0xFFFF` | calibration signal |
| 0, 2, 7, ≥ 9 | — | | | unknown |

Notes:
* ELECTRODE_LEDS is sent as two packets, bank 0 then bank 1. When leaving impedance mode,
  send both banks as zero.
* There is no command for photic brightness.

## 5. Channels, ranges and gains

### 5.1 Logical channels

| Ids | Group | Rates (Hz) | Ranges (full-scale span) |
|---|---|---|---|
| 0-31 | AC Electrode (1-32), HP 0.156 Hz, impedance measurable | 0,16..512 | 0.001 0.002 0.004 0.008 0.016 V |
| 32-39 | AC BiPolar (33-40), HP 0.05 Hz | 0,16..512 | 0.001 … 0.512 V (10) |
| 40-43 | DC BiPolar (41-44) | 0,16..512 | 0.032 … 0.512 V |
| 44 | Ox Status (steps Good/Marginal/Poor/Off) | 0,16 | — |
| 45 | Pulse, bpm, 0..255 | 0,16 | — |
| 46 | SpO2, %, 0..100 | 0,16 | — |
| 47 | Pressure, cmH2O, ±70 | 0,16..512 | 140 |
| 48 | Airflow, cmH2O, ±6 | 0,16..512 | 12 |
| 49-56 | DC Non Isolated (50-57) | 0,16..512 | 2.0 V |
| 57 | Pleth | 0,16..512 | 2.0 |
| 58-61 | External DC (59-62) | 0,16,32,64 | 2.0, 20.0 V |

The device is not ambulatory, has a calibration signal and a photic stimulator output.

### 5.2 Range index, packet word, gain command

A configured span is converted to an index into the global range table (−1, "no range",
maps to 0):

`[0.512, 0.256, 0.128, 0.064, 0.032, 0.016, 0.008, 0.004, 0.002, 0.001, 140, 12, 20, 2]`

Word index of each channel inside a sample packet:

| Channel | Word | SET_GAIN p1 (= word − 2) |
|---|---|---|
| 0-31 | ch + 2 (2..33) | 0..31 |
| 32-39, range index ≥ 5 (≤ 16 mV) | ch + 2 (34..41) | 32..39 |
| 32-39, range index < 5 (≥ 32 mV) | ch + 14 (46..53) | 44..51 |
| 40-43 | ch + 2 (42..45) | 40..43 |
| 44 Ox Status, 45 Pulse | 77 | none |
| 46 SpO2 | 78 | none |
| 47 / 48 | 69 / 70 | none |
| 49 / 50 / 51 | 66 / 67 / 68 | none |
| 52-56 | ch + 19 (71..75) | none |
| 57-61 | ch − 2 (55..59) | none |

Words 54 and 60-65 carry no known channel. `SET_GAIN` applies only to channels 0..43 with
a non-zero rate.

Gain code by range index = `0,256,512,768,1024,0,256,512,768,1024`, i.e.
`(index % 5) << 8`; code 0 is the widest range of a bank.

### 5.3 Scaling (counts → units)

`value = count × gain`, gain by range index:

| Channels | idx 0..4 (0.512..0.032 V) | idx 5..9 (0.016..0.001 V) |
|---|---|---|
| 0-31 | (not available) | 5.0e-7, 2.5e-7, 1.25e-7, 6.25e-8, 3.125e-8 |
| 32-39 | 1.6084e-5, 8.0420e-6, 4.0210e-6, 2.0105e-6, 1.0052e-6 | 4.9659e-7, 2.4829e-7, 1.2415e-7, 6.2073e-8, 3.1037e-8 |
| 40-43 | 1.6095e-5, 8.0475e-6, 4.0238e-6, 2.0119e-6, 1.0059e-6 | (not available) |

Fixed scales: ch 47 = 70/32768 cmH2O, ch 48 = 6/32768 cmH2O, ch 49-61 = 1/32768 V, i.e.
(span/2)/32768. The 20 V option of channels 58-61 uses the same 1/32768 factor.
Channels 44-46 are already in their units (gain 1.0).

Per-channel calibration (a polynomial or a step table replacing the gain) can be applied
on the host; it is not part of the wire protocol.

## 6. Sample packets (device → `234.6.hi.lo:3456`)

Use a 512-byte receive buffer. Packets carry 79 16-bit words (≥ 158 bytes); anything
after word 78 has no known meaning.

| Word | Offset | Type | Meaning |
|---|---|---|---|
| 0 | 0 | u16 | likely the device number (not needed for decoding) |
| 1 | 2 | u16 | sequence number, +1 per packet, wraps |
| 2..75 | 4..151 | i16 | analog inputs (mapping §5.2) |
| 76 | 152 | u16 | unknown |
| 77 | 154 | u16 | bits 0-8 pulse (511 = invalid → 0); bits 10-13 oximeter status |
| 78 | 156 | u16 | bits 0-7 SpO2 (127 = invalid → 0); bit 9 event flag |

Oximeter status (ch 44) from `s = word77 >> 7`:
`s & 0x40` (bit 13) → 3 Off; else `s & 0x08` (bit 10) → 1 Marginal;
else `s & 0x34` (bits 9, 11, 12) → 2 Poor; else 0 Good.

Event flag: word 78 bit 9, likely a patient/marker button. Treat a rising edge as an
event, at most once per 60 ms.

### 6.1 Per-channel processing (recommended host behaviour)

For every packet and every enabled channel:

1. `x = (int16) word[map[ch]]`.
2. If `rate ∉ {0, 512}` and ch ∉ 44..46: `x = LPF(x)`, a 2nd-order Butterworth low-pass
   with cutoff `0.4 × rate` Hz at fs = 512 Hz (bilinear transform with pre-warping), run
   at the full 512 Hz.
3. Decimation: a counter per channel; when it is 0 the sample is emitted and the counter
   reloaded with `512/rate − 1`, otherwise decremented (so the first packet is emitted).
4. Ch 44/45/46 replace `x` with ox-status / pulse / SpO2.
5. `value = x × gain` (§5.3).

### 6.2 Loss handling (recommended host behaviour)

Let `prev` be the last accepted packet and `dt` the milliseconds since it arrived.

* `seq == prev.seq + 1` (or first packet): accept. If additionally `dt > 500 ms`,
  discard this packet and the next **1024** received packets (resynchronisation after a
  stall), and reset the clock estimator.
* Otherwise `missing = (seq − prev.seq) mod 65536`:
  * `missing < 5 and dt < 100 ms`: create `missing − 1` packets: words 2..75 linearly
    interpolated (integer division truncating toward zero), word 0 from `prev`, sequence
    `prev+1…`, words 76..78 from the new packet.
  * else: insert `n − 1` zero samples (bypassing filter and gain) with
    `n = round(dt × 512 / 1000 × clockRatio)`, minimum 1.
* `clockRatio` (initially 1.0): count packets over a window of 30720 packets (doubling up
  to 122880); `ratio = (N/512 s) / dt`; accept only values within 0.998..1.002.

### 6.3 Impedance

* Switch on with `IMPEDANCE_MODE(1)`. Track min/max of the scaled samples of channels
  0..31 for 512 packets (1 s).
* `Z = (0.016 / span) × (max − min) / 2.5e-7` per channel (span = channel range). 2.5e-7
  is likely the test current in A, giving Z in Ω. Report −1 for disabled channels and −2
  for channels 32..61.
* After each 1 s window, set the bit of every channel with `Z > threshold` and send
  `ELECTRODE_LEDS` for both banks.
* Switch off with `IMPEDANCE_MODE(0)` and send both LED banks as zero.
* The shape and frequency of the device's test signal are unknown.

## 7. Discovery

Only the announcement on `234.5.6.8:3456` exists; the host cannot solicit it. Its rate,
length and content beyond the leading u16 device number are unknown. There is no IP
configuration, naming, firmware or status protocol.

## 8. Errors

The device sends no error replies. Failure modes a host must handle: no announcement
(keep waiting), packet loss (§6.2), slow stream (§3 step 6).

## 9. Python implementation (`compumedics.eseries`)

| Module | Contents |
|---|---|
| `constants.py` | groups/port, commands, timing, range/gain tables, channel table, word map |
| `packets.py` | 8-byte commands, announcement, 79-word sample packet, oximetry decode, interpolation |
| `transport.py` | `Endpoints` (configurable groups/ports, unicast allowed for tests), multicast socket helpers |
| `control.py` | `CommandChannel` (50 ms pacing, double-send for gains) |
| `stream.py` | `GapFiller` (§6.2), `Butterworth2`, `ChannelPipeline` (§6.1), `StreamReceiver` |
| `discovery.py` | `listen`, `scan`, `wait_for` |
| `device.py` | `ESeriesDevice`: connect, configure, stream, cal, photic, impedance |
| `simulator.py` | `ESeriesSimulator` (announces, obeys commands, streams 512 Hz) |
| `cli.py` | `compumedics eseries scan|stream|impedance|cal|photic|simulate` |

Implementation notes: impedance measurement discards a 0.25 s settling period after
switching the mode on; host-side calibration tables are not supported.

## 10. Open questions

1. Announcement contents beyond the first u16, and how often it is sent.
2. Meaning of sample word 0 (device number?) and word 76.
3. Exact semantics of START p1 = 512 (start streaming vs. set rate); whether other values work.
4. Whether the device stops streaming on its own (no stop command exists) or keeps
   multicasting until power-off; whether it needs START repeated as a keep-alive.
5. Commands 0, 2, 7 and ≥ 9.
6. Impedance test-signal frequency/current; correctness of the 2.5e-7 A interpretation.
7. Meaning of oximeter status bits 9, 11, 12 individually (all treated as "Poor").
8. How the device number is assigned/configured on the hardware.
9. Words 54 and 60-65: unused inputs or reserved.
10. Whether multiple hosts can control one device simultaneously (commands are multicast,
    so every host on the segment sees them).
