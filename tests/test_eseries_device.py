"""End-to-end: ESeriesDevice against ESeriesSimulator on localhost.

Unicast loopback endpoints are used by default (multicast loopback is often
unavailable in CI); one test exercises real multicast and skips when the
host cannot loop it back.
"""

import socket
import time
import unittest

from acquisition.compumedics.eseries import packets as P
from acquisition.compumedics.eseries.constants import Command
from acquisition.compumedics.eseries.device import ESeriesDevice
from acquisition.compumedics.eseries.discovery import scan
from acquisition.compumedics.eseries.simulator import ESeriesSimulator
from acquisition.compumedics.eseries.stream import ChannelConfig, Gap
from acquisition.compumedics.eseries.transport import Endpoints


def free_port():
    """Return a UDP port that is not in use."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def loopback():
    """Return endpoints on this computer with free ports."""
    return Endpoints.loopback(free_port(), free_port(), free_port())


def wait_until(cond, timeout=3.0):
    """Wait until a condition holds and return whether it did."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class SimulatorTests(unittest.TestCase):
    """The driver works with the simulated device."""

    def setUp(self):
        """Start a simulator and create a device for it."""
        self.ep = loopback()
        self.sim = ESeriesSimulator(42, self.ep, announce_interval=0.1).start()
        self.dev = ESeriesDevice(42, self.ep, command_delay=0, repeat_delay=0)

    def tearDown(self):
        """Close the device and stop the simulator."""
        self.dev.close()
        self.sim.stop()

    def test_scan(self):
        """A scan finds the device."""
        self.dev = ESeriesDevice(42, self.ep)   # nothing to close
        found = scan(0.5, self.ep)
        self.assertEqual([a.device_id for a in found], [42])

    def test_session_and_stream(self):
        """A session starts the device and yields scaled samples."""
        self.dev.connect(timeout=3)
        self.assertTrue(wait_until(lambda: self.sim.streaming))
        self.assertEqual(self.sim.commands[0], P.CommandPacket(42, Command.START, 512, 0xFFFF))
        self.dev.configure({0: ChannelConfig(256, 0.016), 32: ChannelConfig(128, 0.512),
                            45: ChannelConfig(16), 46: ChannelConfig(16), 47: ChannelConfig(64)})
        # SET_GAIN for channels 0 and 32 only (<44), each sent twice; ch 32 wide bank -> input 44
        self.assertTrue(wait_until(lambda: len(self.sim.commands) >= 5))
        gains = [(c.p1, c.p2) for c in self.sim.commands if c.command == Command.SET_GAIN]
        self.assertEqual(gains, [(0, 0), (44, 0), (0, 0), (44, 0)])
        counts = {}
        for tick in self.dev.stream(duration=1.0):
            for ch, vals in tick.items():
                counts[ch] = counts.get(ch, 0) + len(vals)
                if ch == 45:
                    self.assertEqual(vals, [62.0])
                if ch == 46:
                    self.assertEqual(vals, [97.0])
                if ch == 0:
                    for v in vals:
                        self.assertLessEqual(abs(v), 1000 * 5e-7 * 1.3)
        # ~1 s of data: 256/128/16/64 samples per second (allow scheduling slack)
        self.assertGreater(counts.get(0, 0), 150)
        self.assertAlmostEqual(counts[0] / counts[32], 2, delta=0.1)
        self.assertAlmostEqual(counts[0] / counts[47], 4, delta=0.2)
        self.assertGreaterEqual(counts[45], 8)

    def test_dropped_packets_are_interpolated(self):
        """Lost packets are filled in and counted."""
        self.sim.drop_seqs = {300, 301, 600}
        self.dev.connect(timeout=3)
        seqs = []
        interp = []
        for item in self.dev.packets(duration=1.6):
            if isinstance(item, Gap):
                continue
            seqs.append(item.seq)
            if item.interpolated:
                interp.append(item.seq)
        self.assertEqual(interp, [300, 301, 600])
        self.assertEqual(seqs, list(range(seqs[0], seqs[0] + len(seqs))))

    def test_cal_photic_impedance_commands(self):
        """The test signal commands reach the device."""
        self.dev.connect(timeout=3)
        self.dev.calibration_signal(True)
        self.dev.photic(8)
        self.assertTrue(wait_until(lambda: self.sim.cal_on and self.sim.photic_period == 32))
        self.dev.calibration_signal(False)
        self.assertTrue(wait_until(lambda: not self.sim.cal_on))
        self.dev.calibration_signal(True)
        self.dev.close()                       # cal is switched off on exit
        self.assertTrue(wait_until(lambda: not self.sim.cal_on))

    def test_measure_impedance(self):
        """The measured impedance is that of the simulator."""
        self.dev.connect(timeout=3)
        self.assertTrue(wait_until(lambda: self.sim.streaming))
        z = self.dev.measure_impedance(threshold=2.0e5, rate=512, leave_on=True)
        self.assertEqual(len(z), 62)
        self.assertEqual(z[40], -2.0)
        # p-p counts (100*(ch+1)) * 5e-7 V * (0.016/0.016) / 2.5e-7 A ~= 200*(ch+1) ohm
        self.assertAlmostEqual(z[0] / 200.0, 1.0, delta=0.05)
        self.assertAlmostEqual(z[9] / 2000.0, 1.0, delta=0.05)
        self.assertTrue(self.sim.impedance_on)
        self.assertTrue(wait_until(lambda: self.sim.leds == 0))   # nothing above 200 kOhm
        self.dev.impedance_mode(False)
        self.assertTrue(wait_until(lambda: not self.sim.impedance_on))


class MulticastTests(unittest.TestCase):
    """The driver works with multicast."""

    def test_real_groups_on_loopback(self):
        """Announcements and samples arrive through real multicast groups."""
        base = 47000 + (int(time.time()) % 1000)
        ep = Endpoints(("234.5.6.8", base), ("234.5.6.7", base + 1), ("234.6.0.9", base + 2),
                       interface="127.0.0.1")
        try:
            sim = ESeriesSimulator(9, ep, announce_interval=0.1).start()
        except OSError as exc:
            self.skipTest(f"multicast unavailable: {exc}")
        dev = ESeriesDevice(9, ep, command_delay=0, repeat_delay=0)
        try:
            try:
                dev.connect(timeout=1.5)
            except (TimeoutError, OSError) as exc:
                self.skipTest(f"multicast loopback not working here: {exc}")
            self.assertTrue(wait_until(lambda: sim.streaming))
            n = sum(1 for item in dev.packets(duration=0.3) if not isinstance(item, Gap))
            self.assertGreater(n, 50)
        finally:
            dev.close()
            sim.stop()


if __name__ == "__main__":
    unittest.main()
