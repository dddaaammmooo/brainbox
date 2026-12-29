"""High-level SynAmps2 / SynAmps RT API.

Typical use::

    from acquisition.compumedics.synamps import SynAmpsDevice
    with SynAmpsDevice.open() as dev:            # or SynAmpsDevice.simulated(2)
        print(dev.info())
        dev.configure(rate=1000)                 # all 70 slots of every headbox
        for block in dev.stream(duration=5):
            print(block.counters[0], block.column(0)[:3], block.triggers[:3])

Session order: open every headbox and sort by port number -> read EEPROM ->
reset all headboxes (STOP, flush FIFO, reset pipe, pre-setup + setup, START on the
first amp) -> start the stream ring -> read one block per headbox per cycle and
check counters.
"""

import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from .constants import (EEPROM_ERASE_SIZE, EEPROM_IMAGE_SIZE, EEPROM_READ_REQUEST, EEPROM_READ_RETRIES,
                        FLUSH_READ_SIZE, FLUSH_TIMEOUT_S, MASK_IMPEDANCE_ALL, MIN_PIPES, PIPE_READ,
                        RESTRICTED_32CH_MAX_SLOT, SAMPLE_RATES, SETUP_SETTLE_S, SLOTS_PER_HEADBOX,
                        STREAM_READ_TIMEOUT_S, VENDOR_SETTLE_S, AmpMode, ControlOp, ImpedanceMode,
                        VendorRequest, slot_name)
from . import packets as P
from .transport import MemoryTransport, SynAmpsTransport, TransportError

log = logging.getLogger(__name__)


@dataclass
class Headbox:
    """One headbox with its connection, EEPROM, and settings."""
    index: int
    transport: SynAmpsTransport
    port_number: int
    eeprom: P.EepromImage
    setup: Optional[P.AmpSetup] = None
    counter: P.CounterCheck = field(default_factory=P.CounterCheck)
    force_rt: bool = False

    @property
    def rt_board(self) -> bool:
        """Whether the headbox has the RT digital board."""
        return self.force_rt or self.eeprom.description.is_rt_board

    def info_string(self) -> str:
        """Return a line that describes the headbox."""
        return self.eeprom.description.info_string(self.index + 1)


@dataclass
class Block:
    """One acquisition block across all headboxes, at the output (decimated) rate."""
    rate: int
    channels: List[int]
    names: List[str]
    uv: List[Tuple[float, ...]]           # rows: points, columns: channels
    counts: List[Tuple[int, ...]]         # calibrated counts, same shape
    status: List[int]                     # status word of headbox 0 per point (0 if disabled)
    counters: List[int]                   # headbox 0 counter of the first hardware point per row

    def column(self, channel: int) -> List[float]:
        """Return the samples of one channel in microvolts."""
        i = self.channels.index(channel)
        return [row[i] for row in self.uv]

    @property
    def triggers(self) -> List[int]:
        """Trigger code at each sample."""
        return [s & 0xFFFF for s in self.status]

    def __len__(self) -> int:
        """Return the number of samples."""
        return len(self.uv)


class SynAmpsDevice:
    """One or more SynAmps headboxes that run in step."""

    def __init__(self, transports: Sequence[SynAmpsTransport], settle_s: float = VENDOR_SETTLE_S,
                 force_rt: bool = False):
        """Read the EEPROMs and put the headboxes in order."""
        if not transports:
            raise TransportError("ERROR_NO_AMPLIFIERS_CONNECTED")
        self.settle_s = settle_s
        hbs = []
        for t in transports:
            if t.pipe_count() < MIN_PIPES:
                raise TransportError(f"{t.name}: connected to a USB1 port, reconnect to USB2")
            port = t.vendor_in(VendorRequest.PORT_NUMBER, 1)
            self._sleep(settle_s)
            if len(port) != 1:
                raise TransportError(f"{t.name}: Error: Read port number.")
            hbs.append((port[0], t))
        hbs.sort(key=lambda x: x[0])               # ascending port number = headbox order
        self.headboxes: List[Headbox] = []
        for i, (port, t) in enumerate(hbs):
            self.headboxes.append(Headbox(i, t, port, self._read_eeprom(t), force_rt=force_rt))
        self.ac = False
        self.rate = 1000
        self.channels: List[int] = []
        self.blocks_per_second = 10
        self.running = False
        self._sim = None

    # --- construction ---------------------------------------------------------------
    @classmethod
    def open(cls, backend: str = "auto", vid: Optional[int] = None, pid: Optional[int] = None,
             **kw) -> "SynAmpsDevice":
        """Open all connected headboxes."""
        if backend == "auto":
            backend = "win" if sys.platform == "win32" else "usb"
        if backend == "win":
            from .transport import WinIoctlTransport
            return cls([WinIoctlTransport(s) for s in WinIoctlTransport.probe()], **kw)
        if backend == "usb":
            from .transport import PyUsbTransport, find_usb_devices
            devs = find_usb_devices(vid, pid)
            if any(d.needs_firmware for d in devs):
                raise TransportError("headbox enumerated as 0B6E:0005 without firmware; run "
                                     "'compumedics synamps load-firmware --driver Syn2ldr.sys' first")
            return cls([PyUsbTransport(d.bus, d.address, d.vendor_id, d.product_id) for d in devs], **kw)
        if backend == "sim":
            return cls.simulated(**kw)
        raise ValueError(f"unknown backend {backend!r}")

    @classmethod
    def simulated(cls, headboxes: int = 1, **kw) -> "SynAmpsDevice":
        """Return a device with simulated headboxes."""
        from .simulator import simulated_system
        sim_kw = {k: kw.pop(k) for k in list(kw) if k in ("rt_board", "realtime", "stale_fifo_bytes")}
        system = simulated_system(headboxes, **sim_kw)
        kw.setdefault("settle_s", 0.0)
        dev = cls([MemoryTransport(a) for a in system.amps], **kw)
        dev._sim = system
        return dev

    @staticmethod
    def _sleep(s: float) -> None:
        """Pause for some seconds."""
        if s > 0:
            time.sleep(s)

    def _read_eeprom(self, t: SynAmpsTransport) -> P.EepromImage:
        """Up to 10 attempts / 3 s until >= 0x52E bytes come back."""
        t0 = time.monotonic()
        for _ in range(EEPROM_READ_RETRIES):
            raw = t.vendor_in(VendorRequest.EEPROM, EEPROM_READ_REQUEST)
            self._sleep(self.settle_s)
            if len(raw) >= EEPROM_IMAGE_SIZE:
                return P.EepromImage.unpack(raw)
            if time.monotonic() - t0 > 3.0:
                break
        raise TransportError(f"{t.name}: Error: Cannot read requested size of data from EEPROM.")

    # --- information ----------------------------------------------------------------
    def info(self) -> List[str]:
        """Return a line for each headbox."""
        out = []
        for hb in self.headboxes:
            e = hb.eeprom
            out.append(f"{hb.info_string()} port={hb.port_number} gains AC={e.ac_gain:.2f} DC={e.dc_gain:.3f}"
                       f" {'64ch' if e.full_64 else '32ch'}{' RT' if hb.rt_board else ''}"
                       f"{'' if e.gains_plausible() else ' (INVALID GAIN)'}")
        return out

    def write_eeprom(self, headbox: int, image: P.EepromImage, confirm: bool = False) -> None:
        """Write the EEPROM image. Overwrites the factory calibration: pass confirm=True."""
        if not confirm:
            raise PermissionError("write_eeprom overwrites factory calibration; pass confirm=True")
        hb = self.headboxes[headbox]
        hb.transport.vendor_out(VendorRequest.EEPROM, image.pack_for_write())
        self._sleep(self.settle_s)
        hb.eeprom = self._read_eeprom(hb.transport)

    def erase_eeprom(self, headbox: int, confirm: bool = False) -> None:
        """Erase the EEPROM (2048 zero bytes)."""
        if not confirm:
            raise PermissionError("erase_eeprom destroys factory calibration; pass confirm=True")
        self.headboxes[headbox].transport.vendor_out(VendorRequest.EEPROM, bytes(EEPROM_ERASE_SIZE))

    # --- configuration -----------------------------------------------------------------
    def configure(self, channels: Optional[Sequence[int]] = None, rate: int = 1000, ac: bool = False,
                  excitation_volts: Optional[Sequence[float]] = None, mode: int = AmpMode.NORMAL,
                  blocks_per_second: int = 10, status_word: bool = True) -> None:
        """Select global channel ids (headbox*70 + slot); default = every slot of every headbox.

        Each headbox streams the contiguous slot range spanning its selected channels
        ; unselected slots inside the range are read and dropped."""
        if rate not in SAMPLE_RATES:
            raise ValueError(f"rate must be one of {SAMPLE_RATES}")
        n = len(self.headboxes)
        if channels is None:
            channels = list(range(n * SLOTS_PER_HEADBOX))
        channels = sorted(set(int(c) for c in channels))
        by_hb: Dict[int, List[int]] = {}
        for c in channels:
            hb, slot = P.split_channel(c)
            if hb >= n:
                raise ValueError(f"channel {c} needs headbox {hb + 1}, only {n} connected")
            by_hb.setdefault(hb, []).append(slot)
        restricted = any(not hb.eeprom.full_64 for hb in self.headboxes)
        if restricted and n > 1:
            raise ValueError("Cannot use a 32 channel amplifier in a multiple amplifier configuration!")
        for hb in self.headboxes:
            slots = by_hb.get(hb.index)
            if not slots:
                hb.setup = None
                continue
            if not hb.eeprom.full_64 and any(RESTRICTED_32CH_MAX_SLOT < s < 64 for s in slots):
                raise ValueError("Your amplifier is restricted to use channels 1 to 32 only.")
            exc = excitation_volts[hb.index] if excitation_volts else 0.0
            if not 0.0 < exc < 10.0:
                exc = 0.0                    # only 0 < V < 10 is meaningful
            hb.setup = P.AmpSetup(first_slot=min(slots), end_slot=max(slots) + 1, rate=rate, mode=mode,
                                  status_word=status_word, excitation_volts=exc)
        if all(hb.setup is None for hb in self.headboxes):
            raise ValueError("no channels selected")
        # amps are read 0..last in order; all must be configured up to the last used one
        last = max(hb.index for hb in self.headboxes if hb.setup is not None)
        for hb in self.headboxes[:last + 1]:
            if hb.setup is None:
                hb.setup = P.AmpSetup(0, 1, rate=rate, mode=mode, status_word=status_word)
        self.channels = channels
        self.rate = rate
        self.ac = ac
        self.blocks_per_second = blocks_per_second

    @property
    def active(self) -> List[Headbox]:
        """Headboxes with channels in use."""
        return [hb for hb in self.headboxes if hb.setup is not None]

    # --- acquisition --------------------------------------------------------------------
    def flush(self, hb: Headbox) -> None:
        """FLUSH_BEGIN, then FIFO_POLL + 0x800-byte bulk read until empty."""
        t = hb.transport
        t.write(P.cmd_flush_begin())
        t0 = time.monotonic()
        while time.monotonic() - t0 < FLUSH_TIMEOUT_S:
            t.write(P.cmd_control(ControlOp.FIFO_POLL))
            data = t.bulk_read(FLUSH_READ_SIZE, 0.5)
            self._sleep(self.settle_s)
            if not data:
                return
        log.warning("%s: Error: Timeout on flush FX2 fifo.", t.name)

    def reset_headboxes(self, load_waveform: bool = True) -> None:
        """Reset all headboxes: STOP, flush, reset pipe, LEDs off, test waveform, setup, START."""
        if not self.active:
            raise RuntimeError("call configure() first")
        for hb in self.active:
            hb.transport.write(P.cmd_control(ControlOp.STOP))
            self.flush(hb)
        for hb in self.active:
            hb.transport.reset_pipe(PIPE_READ)
        for hb in self.active:
            t, s = hb.transport, hb.setup
            t.write(P.cmd_leds(-1, bytes(9), s.opt_24))
            if load_waveform:
                for pkt in P.waveform_packets(s.test_amplitude):
                    t.write(pkt)
            t.write(P.cmd_pre_setup())
            self._sleep(min(self.settle_s, SETUP_SETTLE_S))
            t.write(P.encode_setup(s))
            hb.counter = P.CounterCheck(hb.index)
        self.active[0].transport.write(P.cmd_control(ControlOp.START))

    def start(self, load_waveform: bool = True) -> None:
        """Reset the headboxes and start acquisition."""
        self.reset_headboxes(load_waveform)
        for hb in reversed(self.active):            # last amp first
            s = hb.setup
            hb.transport.start_stream((s.nslots + int(s.status_word)) * 127 // 71)
        self.running = True

    def stop(self) -> None:
        """Stop acquisition."""
        for hb in reversed(self.active):
            try:
                hb.transport.stop_stream()
                hb.transport.write(P.cmd_control(ControlOp.STOP))
            except TransportError:
                log.debug("stop failed on %s", hb.transport.name, exc_info=True)
        self.running = False

    def _read_exact(self, hb: Headbox, nbytes: int) -> bytes:
        """Wait (<= 3 s) until the ring holds a whole block, then copy it out."""
        t = hb.transport
        t0 = time.monotonic()
        while t.stream_available() < nbytes:
            if time.monotonic() - t0 > STREAM_READ_TIMEOUT_S:
                raise TimeoutError(f"{t.name}: Error: Timeout on ReadBlockStream.")
            time.sleep(0.001)
        out = bytearray()
        while len(out) < nbytes:
            chunk = t.read_stream(nbytes - len(out))
            if not chunk:
                raise TransportError(f"{t.name}: Error: Read block stream data.")
            out += chunk
        return bytes(out)

    def read_raw(self, points: int) -> Dict[int, List[P.Point]]:
        """*points* hardware points from every active headbox, counter-checked."""
        out = {}
        for hb in self.active:
            s = hb.setup
            data = self._read_exact(hb, points * s.words_per_point * 4)
            pts = P.parse_points(data, s.nslots, s.status_word)
            hb.counter.check(pts)
            out[hb.index] = pts
        return out

    def read(self, points: Optional[int] = None, auto_recover: bool = True) -> Block:
        """One block (default rate / blocks_per_second output points)."""
        if not self.running:
            raise RuntimeError("call start() first")
        dec = self.active[0].setup.decimation
        n_out = points or max(1, self.rate // self.blocks_per_second)
        try:
            raw = self.read_raw(n_out * dec)
        except P.SequenceError as e:
            if not auto_recover:
                raise
            log.warning("%s; resetting all headboxes", e)   # recommended recovery
            self.start(load_waveform=False)
            raw = self.read_raw(n_out * dec)
        return self._to_block(raw, n_out, dec)

    def stream(self, duration: Optional[float] = None, blocks: Optional[int] = None) -> Iterator[Block]:
        """Yield blocks for some seconds or up to a number of blocks."""
        if not self.channels:
            self.configure()
        self.start()
        try:
            t0, n = time.monotonic(), 0
            while (duration is None or time.monotonic() - t0 < duration) and (blocks is None or n < blocks):
                yield self.read()
                n += 1
        finally:
            self.stop()

    def _column_map(self):
        """Return where each channel is found and how it is scaled."""
        cols = []
        for c in self.channels:
            hbi, slot = P.split_channel(c)
            hb = self.headboxes[hbi]
            off, gain = P.slot_coefficients(hb.eeprom, slot, self.ac)
            cols.append((hbi, slot - hb.setup.first_slot, off, gain, P.headbox_resolution_uv(hb.eeprom, self.ac)))
        return cols

    def _to_block(self, raw: Dict[int, List[P.Point]], n_out: int, dec: int) -> Block:
        """Decimate and scale the raw points of all headboxes."""
        cols = self._column_map()
        uv_rows, cnt_rows, status, counters = [], [], [], []
        first = raw[self.active[0].index]
        for k in range(n_out):
            lo, hi = k * dec, (k + 1) * dec
            cnt = []
            for hbi, pos, off, gain, _res in cols:
                vals = [P.calibrate(p.samples[pos], off, gain) for p in raw[hbi][lo:hi]]
                cnt.append(vals[0] if dec == 1 else int(sum(vals) / dec))   # boxcar decimation
            cnt_rows.append(tuple(cnt))
            uv_rows.append(tuple(v * c[4] for v, c in zip(cnt, cols)))
            sts = [p.status or 0 for p in first[lo:hi]]
            status.append(next((x for x in sts if x & 0xFFFF), sts[0]))
            counters.append(first[lo].counter)
        names = [slot_name(c % SLOTS_PER_HEADBOX, c // SLOTS_PER_HEADBOX) for c in self.channels]
        return Block(self.rate, list(self.channels), names, uv_rows, cnt_rows, status, counters)

    # --- impedance ------------------------------------------------------------------------
    def impedance(self, mode: int = ImpedanceMode.ALL, points: Optional[int] = None,
                  restart: bool = True) -> Dict[int, float]:
        """Electrode impedances in kOhm.

        Switches every electrode's test source on (MASK_IMPEDANCE_ALL) with the 30 Hz tone,
        then cycles the electrode groups, discarding 2 blocks (5 for bipolar groups) after
        each switch and evaluating one block per group. Ends with a full headbox reset."""
        was_running = self.running
        if not self.running:
            self.start()
        hw_rate = self.active[0].setup.hardware_rate
        n = points or hw_rate // 10
        groups = {ImpedanceMode.ALL: (1, 2, 3, 4), ImpedanceMode.UNIPOLAR: (1, 2),
                  ImpedanceMode.BIPOLAR: (3, 4)}[ImpedanceMode(mode)]
        result: Dict[int, float] = {}
        try:
            for hb in self.active:
                hb.transport.write(P.cmd_mask(MASK_IMPEDANCE_ALL))
                hb.transport.write(P.cmd_impedance_tone(hb.setup.impedance_tone_hz))
            for g in groups:
                for hb in self.active:
                    hb.transport.write(P.cmd_mask(P.impedance_mask(int(mode), g)))
                self.read_raw(n * (5 if g >= 3 else 2))
                raw = self.read_raw(n)
                for hb in self.active:
                    s, res = hb.setup, P.headbox_resolution_uv(hb.eeprom, False)
                    for pos in range(s.nslots):
                        slot = s.first_slot + pos
                        if not _in_group(slot, g):
                            continue
                        off, gain = P.slot_coefficients(hb.eeprom, slot, False)
                        xs = [P.calibrate(p.samples[pos], off, gain) for p in raw[hb.index]]
                        result[P.global_channel(hb.index, slot)] = P.impedance_kohm(xs, hw_rate, res, hb.rt_board)
        finally:
            for hb in self.active:
                hb.transport.write(P.cmd_mask(bytes(20)))
                hb.transport.write(P.cmd_leds(-1, bytes(9), hb.setup.opt_24))
            if restart and was_running:
                self.start(load_waveform=False)
            elif not was_running:
                self.stop()
        return {c: z for c, z in sorted(result.items()) if not self.channels or c in self.channels}

    # --- lifecycle --------------------------------------------------------------------------
    def close(self) -> None:
        """Stop acquisition and close all connections."""
        if self.running:
            self.stop()
        for hb in self.headboxes:
            hb.transport.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()


def _in_group(slot: int, group: int) -> bool:
    """Which slots each impedance group measures (HL slots never)."""
    if group == 1:
        return slot < 32
    if group == 2:
        return 32 <= slot < 64
    return 64 <= slot < 68
