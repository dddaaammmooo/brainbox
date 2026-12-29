"""Tests of the SynAmps driver with simulated headboxes."""

import contextlib
import io
import os
import tempfile
import unittest

from acquisition.compumedics.cli import main
from acquisition.compumedics.synamps import SynAmpsDevice, packets as P
from acquisition.compumedics.synamps.constants import EEPROM_IMAGE_SIZE, ControlOp
from acquisition.compumedics.synamps.simulator import SimulatedAmp, SimulatedSystem
from acquisition.compumedics.synamps.transport import MemoryTransport, TransportError


def amps_of(dev):
    """Simulated amps in headbox order."""
    return [hb.transport.amp for hb in dev.headboxes]


class OpenTests(unittest.TestCase):
    """Headboxes are opened correctly."""

    def test_sorted_by_port_and_eeprom_read(self):
        """Headboxes are sorted by port and their EEPROM is read."""
        dev = SynAmpsDevice.simulated(3)
        self.assertEqual([hb.port_number for hb in dev.headboxes], [1, 2, 3])
        self.assertEqual(dev.headboxes[0].eeprom.description.digital_sn, "D001")
        self.assertTrue(all("64ch RT" in line for line in dev.info()))

    def test_usb1_rejected(self):
        """A slow USB connection is an error."""
        with self.assertRaises(TransportError):
            SynAmpsDevice([MemoryTransport(SimulatedAmp(pipes=2))], settle_s=0)
        with self.assertRaises(TransportError):
            SynAmpsDevice([], settle_s=0)

    def test_eeprom_write_needs_confirm(self):
        """The EEPROM is written only after confirmation."""
        dev = SynAmpsDevice.simulated(1)
        img = dev.headboxes[0].eeprom
        img.dc_gain = 11.0
        with self.assertRaises(PermissionError):
            dev.write_eeprom(0, img)
        dev.write_eeprom(0, img, confirm=True)
        self.assertEqual(dev.headboxes[0].eeprom.dc_gain, 11.0)
        self.assertEqual(amps_of(dev)[0].eeprom_raw[:8], bytes.fromhex("c06e0b0500000000"))
        dev.erase_eeprom(0, confirm=True)
        self.assertEqual(amps_of(dev)[0].eeprom_raw, bytes(EEPROM_IMAGE_SIZE))


class SessionTests(unittest.TestCase):
    """Acquisition works."""

    def test_start_sequence_matches_driver(self):
        """Starting sends the documented commands."""
        dev = SynAmpsDevice.simulated(2)
        dev.configure(rate=1000)
        dev.start()
        a0, a1 = amps_of(dev)
        ops0 = a0.control_ops()
        self.assertEqual(ops0[0], ControlOp.STOP)
        self.assertIn(ControlOp.FIFO_POLL, ops0)
        self.assertEqual(ops0[-1], ControlOp.START)              # master only
        self.assertNotIn(ControlOp.START, a1.control_ops())
        self.assertEqual(len(a0.fifo), 0)                         # stale FIFO drained
        self.assertEqual(a0.pipe_resets, 1)
        kinds = [p[:2] for p in a0.packets]
        self.assertLess(kinds.index(bytes((0x0C, 0x05))), kinds.index(bytes((0x06, 0x0A))))
        self.assertEqual(a0.packets[-2][:0x3A], P.encode_setup(dev.headboxes[0].setup))
        self.assertEqual(a0.waveform, P.test_waveform())
        self.assertEqual(a0.stream_param, 71 * 127 // 71)
        self.assertTrue(all(len(p) == 512 for p in a0.packets))
        dev.stop()
        self.assertFalse(a0.ring_enabled)

    def test_block_values_and_decimation(self):
        """Samples are decimated and scaled."""
        dev = SynAmpsDevice.simulated(1)
        dev.configure([0, 5, 64, 68], rate=1000)
        dev.start()
        blk = dev.read()
        self.assertEqual(len(blk), 100)
        self.assertEqual(blk.counters[:3], [1, 11, 21])
        self.assertEqual(blk.names, ["1", "6", "BP 1", "HL 1"])
        amp, hb = amps_of(dev)[0], dev.headboxes[0]
        res = P.headbox_resolution_uv(hb.eeprom, False)
        off, gain = P.slot_coefficients(hb.eeprom, 5, False)
        raw = [amp.signal(5, n, 10000) for n in range(1, 11)]
        expect = int(sum(P.calibrate(r, off, gain) for r in raw) / 10)
        self.assertEqual(blk.counts[0][1], expect)
        self.assertAlmostEqual(blk.column(5)[0], expect * res)
        self.assertEqual(blk.triggers[0], 1)
        self.assertEqual(hb.setup.first_slot, 0)
        self.assertEqual(hb.setup.end_slot, 69)
        dev.stop()

    def test_full_rate_and_ac(self):
        """The full rate and AC coupling work."""
        dev = SynAmpsDevice.simulated(1)
        dev.configure([3], rate=20000, ac=True)
        dev.start()
        blk = dev.read(points=50)
        self.assertEqual(blk.counters[:2], [1, 2])
        hb = dev.headboxes[0]
        off, gain = P.slot_coefficients(hb.eeprom, 3, True)
        self.assertEqual(blk.counts[0][0], P.calibrate(amps_of(dev)[0].signal(3, 1, 20000), off, gain))
        self.assertEqual(hb.setup.nslots, 1)
        dev.stop()

    def test_multi_headbox_ranges(self):
        """Channels of several headboxes can be combined."""
        dev = SynAmpsDevice.simulated(3)
        dev.configure([150, 160], rate=500)                        # headbox 3 only
        self.assertEqual((dev.headboxes[0].setup.first_slot, dev.headboxes[0].setup.end_slot), (0, 1))
        self.assertEqual((dev.headboxes[2].setup.first_slot, dev.headboxes[2].setup.end_slot), (10, 21))
        dev.start()
        blk = dev.read()
        self.assertEqual(len(blk), 50)
        self.assertEqual(blk.channels, [150, 160])
        dev.stop()
        with self.assertRaises(ValueError):
            dev.configure([300])
        with self.assertRaises(ValueError):
            dev.configure([0], rate=123)

    def test_32_channel_restrictions(self):
        """Headboxes with 32 channels do not offer the others."""
        system = SimulatedSystem()
        img = P.EepromImage(option=0)
        amp = system.add(SimulatedAmp(1, eeprom=img))
        dev = SynAmpsDevice([MemoryTransport(amp)], settle_s=0)
        dev.configure(list(range(32)))
        with self.assertRaises(ValueError):
            dev.configure([40])
        amp2 = system.add(SimulatedAmp(2))
        dev2 = SynAmpsDevice([MemoryTransport(amp), MemoryTransport(amp2)], settle_s=0)
        with self.assertRaises(ValueError):
            dev2.configure([0])

    def test_counter_error_recovers(self):
        """Acquisition restarts after lost samples."""
        dev = SynAmpsDevice.simulated(1)
        dev.configure([0, 1], rate=10000)
        dev.start()
        dev.read()
        amps_of(dev)[0].drop_point_at = 1500
        with self.assertLogs("acquisition.compumedics.synamps.device", "WARNING"):
            blk = dev.read()
        self.assertEqual(blk.counters[0], 1)                       # re-synchronised after reset
        amps_of(dev)[0].drop_point_at = 1100
        with self.assertRaises(P.SequenceError):
            dev.read(auto_recover=False)
        dev.stop()

    def test_stream_generator(self):
        """The generator yields the requested number of blocks."""
        dev = SynAmpsDevice.simulated(1)
        blocks = list(dev.stream(blocks=3))
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[2].counters[0], 2001)
        self.assertFalse(dev.running)


class ImpedanceTests(unittest.TestCase):
    """Impedances are measured correctly."""

    def test_impedance_groups(self):
        """The measured impedances are those of the simulator."""
        dev = SynAmpsDevice.simulated(2, rt_board=False)
        dev.configure([0, 33, 65, 68, 70], rate=10000)
        a0, a1 = amps_of(dev)
        a0.impedances_kohm = {0: 12.0, 33: 40.0, 65: 3.0}
        a1.impedances_kohm = {0: 7.5}
        z = dev.impedance()
        self.assertEqual(sorted(z), [0, 33, 65, 70])               # HL never measured
        self.assertAlmostEqual(z[0], 12.0, places=2)
        self.assertAlmostEqual(z[33], 40.0 * (1 + 33e-4) + 10.0 * 33e-4, delta=0.2)
        self.assertAlmostEqual(z[65], 3.0, delta=0.2)
        self.assertAlmostEqual(z[70], 7.5, places=2)
        self.assertEqual(a0.tone_word, 2097)
        self.assertEqual([p[:3] for p in a0.packets[-3:]],
                         [bytes.fromhex("160400"), bytes.fromhex("0c0580"), bytes.fromhex("040003")])
        self.assertFalse(dev.running)

    def test_unipolar_mode_only(self):
        """One mode measures only the unipolar inputs."""
        dev = SynAmpsDevice.simulated(1)
        dev.configure([1, 64], rate=10000)
        z = dev.impedance(mode=1)
        self.assertEqual(list(z), [1])


class CliTests(unittest.TestCase):
    """The command line works."""

    def run_cli(self, *argv):
        """Run a command and return its result and output."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["synamps", "--backend", "sim", *argv])
        return rc, out.getvalue()

    def test_info_and_list(self):
        """The headboxes are listed and described."""
        rc, text = self.run_cli("--headboxes", "2", "info")
        self.assertEqual(rc, 0)
        self.assertIn("Headbox 2: Digital(PN:8548", text)
        self.assertEqual(self.run_cli("list")[0], 0)

    def test_stream_csv_and_eeprom(self):
        """Samples and the EEPROM are written to files."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out.csv")
            rc, _ = self.run_cli("stream", "-d", "0.25", "-c", "0-2,68", "-o", path)
            self.assertEqual(rc, 0)
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines[0], "counter,trigger,1,2,3,HL 1")
            self.assertGreater(len(lines), 20)
            ee = os.path.join(d, "ee.bin")
            self.assertEqual(self.run_cli("eeprom", "-o", ee)[0], 0)
            self.assertEqual(os.path.getsize(ee), EEPROM_IMAGE_SIZE)


if __name__ == "__main__":
    unittest.main()
