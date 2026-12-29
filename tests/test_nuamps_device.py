"""Tests of the NuAmps driver with the simulated amplifier."""

import math
import unittest

from acquisition.compumedics.nuamps import packets as P
from acquisition.compumedics.nuamps.constants import (CHANNEL_MAP_SCANLT, IMPEDANCE_INVALID_OHM, NUM_CHANNELS, SAMPLE_INVALID,
                                          UV_PER_LSB, Cmd, Model, Rx)
from acquisition.compumedics.nuamps.device import DeviceNotResponding, NuAmpsDevice, NuAmpsError, Sample, compute_impedances
from acquisition.compumedics.nuamps.simulator import NuAmpsSimulator
from acquisition.compumedics.nuamps.transport import MemoryTransport


class FakeClock:
    """A clock that advances only when the driver sleeps."""

    def __init__(self):
        """Start at zero."""
        self.t = 0.0

    def __call__(self):
        """Return the time."""
        return self.t

    def sleep(self, s):
        """Advance the time."""
        self.t += s


def make(sim=None, **kw):
    """Return a simulator, a device, and its clock."""
    sim = sim or NuAmpsSimulator()
    clk = FakeClock()
    dev = NuAmpsDevice(sim, sleep=clk.sleep, clock=clk, **kw)
    return sim, dev, clk


class SessionTests(unittest.TestCase):
    """Sessions start correctly."""

    def test_open_reads_identity_and_calibration(self):
        """Opening reads the model, serial number, and calibration."""
        sim, dev, _ = make(NuAmpsSimulator(serial=777, production=12 * 14 + 2, hardware=2, firmware=0x34))
        info = dev.open()
        self.assertEqual(info.describe(), "NuAmps(7181), SN: 777, Production: 2-2014, Firmware: 3.4, Hardware: 2")
        self.assertEqual(info.block, sim.block)
        self.assertEqual(dev.calibration, sim.cal)
        types = [t for t, _ in sim.commands]
        # STOP, probe, then ceil(256 / 0x30) = 6 chunk requests
        self.assertEqual(types, [Cmd.STOP] + [Cmd.READ_INFO] * 7)
        chunks = [p for t, p in sim.commands if t == Cmd.READ_INFO]
        self.assertEqual(chunks[0], b"\x00\x00")
        self.assertEqual([tuple(c) for c in chunks[1:]],
                         [(0, 0x30), (0x30, 0x30), (0x60, 0x30), (0x90, 0x30), (0xC0, 0x30), (0xF0, 0x10)])

    def test_start_sequence(self):
        """Starting sends the right commands with the right pauses."""
        sim, dev, clk = make()
        dev.open()
        n = len(sim.commands)
        t0 = clk.t
        dev.start()
        seq = sim.commands[n:]
        self.assertEqual(seq[:6], [(Cmd.SET_RATE, b"\x03"), (Cmd.UNKNOWN_0B, b"\x00"), (Cmd.SET_RATE, b"\x04"),
                                   (Cmd.SET_TRIGGER_MODE, b"\x03"), (Cmd.ANALOG_MODE, b"\x80\x80"),
                                   (Cmd.START, b"")])
        self.assertEqual(seq[6][0], Cmd.LCD_TEXT)
        self.assertEqual(sim.lcd_text, "1 kHz")
        self.assertTrue(sim.streaming)
        self.assertGreaterEqual(clk.t - t0, 0.85)    # 100+100+150+150+100+250 ms of start-sequence waits
        dev.stop()
        self.assertFalse(sim.streaming)
        self.assertEqual(sim.commands[-1][0], Cmd.STOP)

    def test_trigger_disabled_uses_mode_4(self):
        """Acquisition without triggers uses its own mode."""
        sim, dev, _ = make()
        dev.open()
        dev.start(trigger=False)
        self.assertEqual(sim.trigger_mode, 4)

    def test_no_reply_raises(self):
        """A device that does not answer is an error."""
        dev = NuAmpsDevice(MemoryTransport(), sleep=lambda s: None)
        with self.assertRaises(NuAmpsError):
            dev.open()


class StreamTests(unittest.TestCase):
    """Samples and triggers are read correctly."""

    def test_signal_values_and_channel_order(self):
        """Values are calibrated and in the logical order."""
        sim, dev, _ = make()
        dev.open()
        got = list(dev.stream(duration=0.5))
        self.assertEqual(len(got), 500)
        self.assertEqual([s.index for s in got], list(range(500)))
        for s in got[::37]:
            for ch in range(NUM_CHANNELS):
                expect = sim.logical_uv(ch, s.index)
                self.assertAlmostEqual(s.microvolts[ch], expect, delta=2 * UV_PER_LSB, msg=(s.index, ch))
        self.assertFalse(sim.streaming)

    def test_scanlt_mapping(self):
        """The ScanLT has its own channel order."""
        sim, dev, _ = make(NuAmpsSimulator(model=Model.SCANLT))
        dev.open()
        self.assertEqual(dev.channel_map, CHANNEL_MAP_SCANLT)
        s = list(dev.stream(duration=0.01))[3]
        self.assertAlmostEqual(s.microvolts[20], sim.logical_uv(20, 3), delta=2 * UV_PER_LSB)

    def test_fragmented_transfers(self):
        """The size of the USB transfers does not matter."""
        sim, dev, _ = make(NuAmpsSimulator(transfer_size=7, samples_per_read=3))
        dev.open()
        got = list(dev.stream(duration=0.1))
        self.assertEqual(len(got), 100)
        self.assertAlmostEqual(got[50].microvolts[0], sim.logical_uv(0, 50), delta=2 * UV_PER_LSB)

    def test_stim_trigger_merged_into_trigger_channel(self):
        """A trigger appears at its sample."""
        sim, dev, _ = make()
        sim.schedule_stim(123, 0xC3, release_after=20)
        sim.schedule_stim(400, 0x3C, release_after=20, response_nibble=0b0110)
        dev.open()
        got = list(dev.stream(duration=0.6))
        trig = {s.index: s.trigger for s in got if s.trigger}
        self.assertEqual(trig[123], 0xC3)
        self.assertEqual(trig[400] & 0xFF, 0x3C)
        self.assertEqual(trig[400] >> 8, 0xF6)        # response pad nibble 0110
        self.assertEqual(dev.late_triggers, 0)

    def test_sync_inputs(self):
        """The sync inputs appear in the trigger channel."""
        sim, dev, _ = make()
        sim.sync = 1
        dev.open()
        got = list(dev.stream(duration=0.05))
        self.assertTrue(all(s.trigger & 3 == 1 for s in got))

    def test_lost_samples_are_repeated(self):
        """Lost samples are filled in and marked."""
        sim, dev, _ = make()
        sim.drop = {100, 101, 102}
        dev.open()
        got = list(dev.stream(duration=0.3))
        self.assertEqual(len(got), 300)
        self.assertEqual(dev.lost_samples, 3)
        self.assertEqual([s.index for s in got], list(range(300)))
        for i in (100, 101, 102):
            self.assertTrue(got[i].interpolated)
            self.assertEqual(got[i].counts, got[99].counts)
        self.assertFalse(got[103].interpolated)
        self.assertEqual(got[103].counter, 103)

    def test_invalid_flag(self):
        """Invalid samples have no value."""
        sim, dev, _ = make()
        sim.invalid = {10: {0, 39}}
        dev.open()
        s = list(dev.stream(duration=0.02))[10]
        self.assertEqual(s.counts[0], SAMPLE_INVALID)
        self.assertIsNone(s.microvolts[39])
        self.assertIsNotNone(s.microvolts[1])

    def test_error_packets_force_reconnect(self):
        """Too many error packets restart the acquisition."""
        sim, dev, clk = make()
        dev.open()
        dev.start()
        sim.streaming = False                      # amplifier stops sending samples...
        sim.pending_errors = 12                    # ...and reports errors instead
        clk.t += 1.0
        with self.assertRaises(DeviceNotResponding):
            list(dev.samples(10))

    def test_counter_wraps(self):
        """The 8-bit counter may wrap around."""
        sim, dev, _ = make()
        dev.open()
        got = list(dev.stream(duration=0.6))
        self.assertEqual(got[300].counter, 300 & 0xFF)
        self.assertEqual(dev.lost_samples, 0)


class ImpedanceTests(unittest.TestCase):
    """Impedances are measured correctly."""

    def test_impedance_end_to_end(self):
        """The measured impedances are those of the simulator."""
        sim, dev, _ = make()
        sim.impedances = [2000.0 + 750.0 * ((i * 7) % 40) for i in range(NUM_CHANNELS)]
        dev.open()
        dev.start()
        ohms = dev.impedance(seconds=1.0)
        for ch in range(NUM_CHANNELS):
            self.assertAlmostEqual(ohms[ch], sim.impedances[ch], delta=0.02 * sim.impedances[ch] + 50, msg=ch)
        modes = [p for t, p in sim.commands if t == Cmd.ANALOG_MODE]
        self.assertIn(b"\xC9\x80", modes)              # impedance on (9 V)
        self.assertEqual(modes[-2:], [b"\x00\x00", b"\x80\x80"])   # off, then restart sequence
        self.assertTrue(sim.streaming)
        dev.close()

    def test_compute_impedances_formula(self):
        """A known signal gives the expected impedance."""
        # one channel with a pure 30 Hz sine of 900 uV p-p and drive 9 V -> Z = 100/9 * 900 = 10 kOhm
        n = 1000
        k = 100 / 9
        amps = [900.0, 1800.0] + [None] * 38
        # the other channels swing by more than 1e7 uV, which marks them unusable (a flat
        # channel would count as a valid 0 Ohm electrode, by design)
        junk = lambda i: 0 if i % 2 else int(2e7 / UV_PER_LSB)
        blocks = [[Sample(i, i & 0xFF, tuple(
            int(round((a / 2 * math.sin(2 * math.pi * 30 * i / 1000)) / UV_PER_LSB)) if a else junk(i)
            for a in amps), 0) for i in range(n)]]
        r = compute_impedances(blocks, 9.0)
        z0, z1 = k * 900, k * 1800
        r0 = z0 / 3                                          # min(Z) / (N + 1), N = 2 valid channels
        self.assertAlmostEqual(r[0], z0 - 2 * r0, delta=30)
        self.assertAlmostEqual(r[1], z1 - 2 * r0, delta=30)
        self.assertEqual(r[2], IMPEDANCE_INVALID_OHM)

    def test_flat_channel_counts_as_zero_ohm(self):
        """A channel without a signal counts as zero ohm."""
        blocks = [[Sample(i, 0, (0,) * NUM_CHANNELS, 0) for i in range(10)]]
        self.assertEqual(compute_impedances(blocks), [0.0] * NUM_CHANNELS)


if __name__ == "__main__":
    unittest.main()
