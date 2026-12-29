"""Tests of the Siesta driver with the simulated device."""

import contextlib
import datetime as dt
import io
import time
import unittest

from acquisition.compumedics import cli as top_cli
from acquisition.compumedics.siesta import packets as P
from acquisition.compumedics.siesta.constants import DataRecordFlags, Opcode
from acquisition.compumedics.siesta.device import SiestaDevice
from acquisition.compumedics.siesta.montage import Montage
from acquisition.compumedics.siesta.simulator import SiestaSimulator, default_montage
from acquisition.compumedics.siesta.transport import SiestaTimeout

SERIAL = 4321


class SimulatorTestCase(unittest.TestCase):
    """Base class with a running simulator."""

    def setUp(self):
        """Start a simulator that stops after the test."""
        self.sim = SiestaSimulator(SERIAL, "127.0.0.1", register_port=0, realtime=False,
                                   keepalive_interval=0.05).start()
        self.addCleanup(self.sim.stop)

    def device(self, serial=SERIAL, **kw):
        """Return a device that talks to the simulator."""
        kw.setdefault("timeout", 1.0)
        dev = SiestaDevice("127.0.0.1", serial, register_port=self.sim.register_port,
                           bind="127.0.0.1", **kw)
        self.addCleanup(dev.close)
        return dev


class SessionTests(SimulatorTestCase):
    """Sessions and streams work."""

    def test_connect_reads_status_disk_and_montage(self):
        """Connecting reads the status and the montage."""
        dev = self.device().connect()
        self.assertEqual(dev.link.control_port, self.sim.control_port)
        self.assertFalse(dev.status.streaming)
        self.assertTrue(dev.disk.flash_inserted)
        self.assertEqual(dev.montage.to_words(), tuple(self.sim.montage_words))
        ops = [op for op, _ in self.sim.commands]
        self.assertEqual(ops[:3], [Opcode.GLOBAL_STATUS, Opcode.DISK_INFO, Opcode.REQUEST_MONTAGE])
        rego = self.sim.host[1]
        self.assertEqual((rego.keepalive_port, rego.control_port, rego.data_port), dev.link.ports)

    def test_wrong_serial_is_ignored(self):
        """A device with another serial number does not answer."""
        dev = self.device(serial=SERIAL + 1, timeout=0.3)
        with self.assertRaises(SiestaTimeout):
            dev.connect()

    def test_stream_frames(self):
        """Frames arrive with the expected samples."""
        dev = self.device().connect()
        frames = list(dev.stream(max_frames=4))
        self.assertEqual([f.counter for f in frames], [0, 1, 2, 3])
        c3 = dev.montage.channel("C3")
        self.assertEqual(len(frames[0].raw[c3.input]), c3.rate)
        self.assertEqual(frames[0].values(dev.montage.channel("SpO2").input)[0], 97.0)
        self.assertEqual(frames[0].values(dev.montage.channel("Pos").input)[0], 1.0)
        flags = [P.parse_control(P.build(0, op, pl)).payload for op, pl in self.sim.commands
                 if op == Opcode.DATA_RECORD]
        self.assertEqual(flags, [b"\x10\x00", b"\x00\x00"])
        self.assertEqual(self.sim.flags, 0)

    def test_stream_with_lost_and_duplicated_packets(self):
        """The stream survives lost and repeated packets."""
        # the decoder needs two frame headers to sync (~10 packets here); losing a
        # packet before that only delays sync, so drop later ones
        self.sim.drop_data = {14}
        self.sim.duplicate_data = {16}
        dev = self.device().connect()
        frames = list(dev.stream(max_frames=6))
        self.assertEqual([f.counter for f in frames], list(range(6)))
        self.assertEqual(dev.decoder.lost_packets, 1)
        self.assertEqual(dev.decoder.duplicates, 1)
        self.assertTrue(any(f.filled for f in frames))

    def test_ambulatory_start_and_keep_on_close(self):
        """A recording on the device goes on after the connection is closed."""
        dev = self.device().connect()
        st = dev.start(ambulatory=True)
        self.assertTrue(st.streaming and st.ambulatory_recording)
        dev.close()
        self.assertEqual(self.sim.flags, DataRecordFlags.AMBULATORY)

    def test_retry_after_lost_reply(self):
        """A command is repeated if its reply is lost."""
        dev = self.device(timeout=0.3).connect(read_montage=False)
        self.sim.drop_replies = 1
        self.assertIsNotNone(dev.global_status())
        self.assertEqual(sum(1 for op, _ in self.sim.commands if op == Opcode.GLOBAL_STATUS), 3)


class CommandTests(SimulatorTestCase):
    """Settings can be read and changed."""

    def test_write_montage_round_trip(self):
        """A written montage is read back unchanged."""
        dev = self.device().connect()
        m = default_montage(rate=128)
        m.records.append(P.ChannelInfo(13, group_id=1, label="EMG1"))
        back = dev.write_montage(m)
        self.assertEqual(back.to_words(), m.to_words())
        self.assertEqual(self.sim.montage.channel("EMG1").rate, 128)
        wm = [pl for op, pl in self.sim.commands if op == Opcode.WRITE_MONTAGE]
        self.assertTrue(all(len(pl) == 0x104 for pl in wm))
        self.assertEqual(P.parse_montage_chunk(P.parse_control(P.build(0, Opcode.WRITE_MONTAGE, wm[-1]))).count, 0)

    def test_time_and_info(self):
        """The clock and the names can be set."""
        dev = self.device().connect(read_montage=False)
        when = dt.datetime(2023, 4, 5, 6, 7, 8)
        dev.set_device_time(when)
        self.assertEqual(dev.device_time(), when)
        dev.set_device_name("Bedroom 2")
        self.assertEqual(dev.device_info().name, "Bedroom 2")
        self.assertEqual(dev.study_time(), 0)
        self.assertIsInstance(dev.time_sync(), P.TimeSyncReply)

    def test_impedance_and_cal_signal(self):
        """The test signals can be switched."""
        dev = self.device().connect(read_montage=False)
        self.assertEqual(dev.impedance_mode(0x0000FF00), 0x0000FF00)
        dev.calibration_signal(True)
        self.assertTrue(self.sim.cal_signal)
        ops = [op for op, _ in self.sim.commands]
        self.assertEqual(ops[-4:], [Opcode.CAL_VOLTAGE, Opcode.IMPEDANCE, Opcode.CAL_VOLTAGE, Opcode.CAL_SIGNAL])

    def test_events_and_heartbeat(self):
        """Events arrive and heartbeats are sent."""
        dev = self.device(heartbeat_interval=0.05).connect(read_montage=False)
        self.sim.send_event("Button Event")
        dev.global_status()
        deadline = time.monotonic() + 2
        while (not dev.link.events or self.sim.heartbeats == 0) and time.monotonic() < deadline:
            dev.link.recv(0.05)
        self.assertTrue(dev.link.events and dev.link.events[0].is_button)
        self.assertGreater(self.sim.heartbeats, 0)
        self.assertIsNotNone(dev.link.last_keepalive)


class CliTests(SimulatorTestCase):
    """The command line works."""

    def run_cli(self, *args):
        """Run a command and return its result and output."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = top_cli.main(["siesta", "--register-port", str(self.sim.register_port), "--bind", "127.0.0.1",
                               "--timeout", "1", *args])
        return rc, buf.getvalue()

    def test_status_and_montage(self):
        """The status and the montage are printed."""
        rc, out = self.run_cli("status", "127.0.0.1", str(SERIAL))
        self.assertEqual(rc, 0)
        self.assertIn("Battery:       6.0 V", out)
        rc, out = self.run_cli("montage", "127.0.0.1", str(SERIAL))
        self.assertIn("SpO2", out)

    def test_stream_csv(self):
        """Samples are written as CSV."""
        rc, out = self.run_cli("stream", "127.0.0.1", str(SERIAL), "-d", "1.5", "-c", "C3,SpO2")
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "frame,index,C3,SpO2")
        self.assertGreater(len(lines), 256)

    def test_scan(self):
        """A scan finds the device."""
        rc, out = self.run_cli("scan", "127.0.0.1", str(SERIAL), "-w", "0.5")
        self.assertIn(f"control port={self.sim.control_port}", out)


if __name__ == "__main__":
    unittest.main()
