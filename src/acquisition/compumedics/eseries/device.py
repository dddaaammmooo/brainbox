"""High-level E-Series API.

Typical use::

    from acquisition.compumedics.eseries import ESeriesDevice, ChannelConfig
    with ESeriesDevice(7) as dev:                 # 16-bit device number
        dev.connect(timeout=30)                   # waits for the announcement
        dev.configure({0: ChannelConfig(256, 0.004), 47: ChannelConfig(32)})
        for samples in dev.stream(duration=5):
            print(samples.get(0))

Session order: join 234.5.6.8 -> announcement with our id -> join 234.6.hi.lo (data) and
234.5.6.7 (commands) on that interface -> START(512) -> SET_GAIN for every
enabled channel 0..43 (each sent twice) -> samples. On shutdown the
calibration signal is switched off if this session turned it on; there is
no stop command.
"""

import logging
from typing import Dict, Iterator, List, Optional, Sequence

from .constants import (IMPEDANCE_BLOCKS, IMPEDANCE_CHANNELS, IMPEDANCE_CURRENT_A,
                        IMPEDANCE_NOT_MEASURED, IMPEDANCE_REF_SPAN, IMPEDANCE_UNSUPPORTED,
                        NUM_CHANNELS, CHANNELS, gain_code, hardware_input)
from .control import CommandChannel
from .discovery import wait_for
from . import packets as P
from .stream import ChannelConfig, ChannelPipeline, Gap, StreamReceiver
from .transport import Endpoints

log = logging.getLogger(__name__)


class ESeriesDevice:
    """One E-Series amplifier: commands, configuration, and samples."""

    def __init__(self, device_id: int, endpoints: Endpoints = Endpoints(),
                 command_delay: Optional[float] = None, repeat_delay: Optional[float] = None):
        """Remember how to reach the device; :meth:`connect` opens the sockets."""
        if not 0 <= device_id <= 0xFFFF:
            raise ValueError("device id must fit in 16 bits")
        self.device_id = device_id
        self.endpoints = endpoints
        self._cmd_kw = {k: v for k, v in (("delay", command_delay), ("repeat_delay", repeat_delay))
                        if v is not None}
        self._cmd: Optional[CommandChannel] = None
        self._rx: Optional[StreamReceiver] = None
        self.config: Dict[int, ChannelConfig] = {}
        self.cal_on = False
        self.announcement: Optional[P.Announcement] = None

    @property
    def name(self) -> str:
        """Name of the device as the vendor's software shows it."""
        return f"E-Series ({self.device_id})"

    # --- session ----------------------------------------------------------
    def connect(self, timeout: Optional[float] = 30.0, interfaces: Sequence[str] = (),
                wait_announcement: bool = True) -> None:
        """Wait for the announcement, open the data and command sockets on
        the interface that heard it, and send START."""
        if wait_announcement:
            self.announcement = wait_for(self.device_id, timeout, self.endpoints, interfaces)
            if self.announcement.interface != "0.0.0.0":
                self.endpoints = self.endpoints.with_interface(self.announcement.interface)
            log.info("%s announced from %s", self.name, self.announcement.address)
        self._rx = StreamReceiver(self.endpoints.data_for(self.device_id), self.endpoints.interface,
                                  on_watchdog=self.start)
        self._cmd = CommandChannel(self.endpoints, **self._cmd_kw)
        self.start()

    def start(self) -> None:
        """START (3, 0x200, 0xFFFF). Also re-sent by the stall watchdog."""
        self._command().send(P.cmd_start(self.device_id))

    def _command(self) -> CommandChannel:
        """Return the command channel, or raise an error if not connected."""
        if self._cmd is None:
            raise RuntimeError("not connected")
        return self._cmd

    # --- configuration ----------------------------------------------------
    def configure(self, config: Dict[int, ChannelConfig]) -> None:
        """Set rate/range for channels; channels not listed are off. Sends
        SET_GAIN for every enabled channel below 44."""
        ChannelPipeline(config)                      # validates
        self.config = dict(config)
        pkts = []
        for ch, cfg in sorted(config.items()):
            if cfg.rate <= 0:
                continue
            rng = cfg.range_index if cfg.range_index is not None else CHANNELS[ch].default_range_index
            hw = hardware_input(ch, rng)
            if hw is not None:
                pkts.append(P.cmd_set_gain(self.device_id, hw, gain_code(rng)))
        if pkts:
            self._command().send_reliable(pkts)

    def configure_channel(self, ch: int, cfg: ChannelConfig) -> None:
        """Change one channel: one SET_GAIN if enabled."""
        new = dict(self.config)
        new[ch] = cfg
        ChannelPipeline(new)
        self.config = new
        rng = cfg.range_index if cfg.range_index is not None else CHANNELS[ch].default_range_index
        hw = hardware_input(ch, rng)
        if cfg.rate > 0 and hw is not None:
            self._command().send_reliable([P.cmd_set_gain(self.device_id, hw, gain_code(rng))])

    # --- stimulation / test signals --------------------------------------
    def calibration_signal(self, on: bool = True) -> None:
        """CalSignal property -> CAL_SIGNAL (8, 2|0)."""
        self._command().send(P.cmd_cal_signal(self.device_id, on))
        self.cal_on = on

    def photic(self, freq_hz: int) -> None:
        """PHOTIC (6, 512 // (2 f)); 0 = off."""
        self._command().send(P.cmd_photic(self.device_id, freq_hz))

    def impedance_mode(self, on: bool) -> None:
        """IMPEDANCE_MODE (1, 1|0). Leaving the mode also clears the LEDs
        (all-zero ELECTRODE_LEDS)."""
        self._command().send(P.cmd_impedance_mode(self.device_id, on))
        if not on:
            self.set_electrode_leds(0)

    def set_electrode_leds(self, mask: int) -> None:
        """Light the headbox LEDs of the electrodes in ``mask``."""
        for pkt in P.cmd_electrode_leds(self.device_id, mask):
            self._command().send(pkt)

    def measure_impedance(self, threshold: Optional[float] = None, rate: int = 256,
                          leave_on: bool = False, settle: float = 0.25) -> List[float]:
        """Impedance mode, one second of data, formula
        Z = (0.016 / span) * (max - min) / 2.5e-7 per channel
        0..31 over 16 blocks of 32 packets. Returns 62 values; -1 = channel
        off, -2 = not measurable. With ``threshold`` the headbox LEDs of
        electrodes above it are lit. The first ``settle`` seconds after
        switching the mode on are discarded."""
        spans = {}
        cfg = {}
        for ch in range(IMPEDANCE_CHANNELS):
            c = self.config.get(ch) or ChannelConfig(rate)
            if c.rate:
                cfg[ch] = c
                spans[ch] = c.span if c.span is not None else max(CHANNELS[ch].ranges)
        pipe = ChannelPipeline(cfg)
        lo = {ch: float("inf") for ch in cfg}
        hi = {ch: float("-inf") for ch in cfg}
        self.impedance_mode(True)
        try:
            for _ in self._receiver().items(settle):
                pass
            n = 0
            for item in self._receiver().items():
                for ch, vals in pipe.feed(item).items():
                    lo[ch] = min(lo[ch], *vals)
                    hi[ch] = max(hi[ch], *vals)
                if not isinstance(item, Gap):
                    n += 1
                if n >= IMPEDANCE_BLOCKS * 32:
                    break
        finally:
            if not leave_on:
                self.impedance_mode(False)
        out = [IMPEDANCE_NOT_MEASURED] * IMPEDANCE_CHANNELS + \
              [IMPEDANCE_UNSUPPORTED] * (NUM_CHANNELS - IMPEDANCE_CHANNELS)
        for ch in cfg:
            out[ch] = (IMPEDANCE_REF_SPAN / spans[ch]) * (hi[ch] - lo[ch]) / IMPEDANCE_CURRENT_A
        if threshold is not None and leave_on:
            self.set_electrode_leds(sum(1 << ch for ch in cfg if out[ch] > threshold))
        return out

    # --- acquisition ------------------------------------------------------
    def _receiver(self) -> StreamReceiver:
        """Return the receiver, or raise an error if not connected."""
        if self._rx is None:
            raise RuntimeError("not connected")
        return self._rx

    def packets(self, duration: Optional[float] = None):
        """Raw :class:`SamplePacket` / :class:`Gap` items in order."""
        yield from self._receiver().items(duration)

    def stream(self, duration: Optional[float] = None) -> Iterator[Dict[int, List[float]]]:
        """Per master-rate tick, the samples that fell due ({channel: [value]}),
        in volts / channel units. Ticks where no channel is due are skipped."""
        if not self.config:
            raise RuntimeError("call configure() first")
        pipe = ChannelPipeline(self.config)
        for item in self._receiver().items(duration):
            out = pipe.feed(item)
            if out:
                yield out

    @property
    def stats(self) -> Dict[str, int]:
        """Counts of received, dropped, and filled packets."""
        return dict(self._receiver().filler.stats)

    def close(self) -> None:
        """Switch the calibration signal off and close all sockets."""
        if self._cmd is not None:
            if self.cal_on:
                try:
                    self._cmd.send(P.cmd_cal_signal(self.device_id, False))
                except OSError:
                    pass
                self.cal_on = False
            self._cmd.close()
            self._cmd = None
        if self._rx is not None:
            self._rx.close()
            self._rx = None

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()
