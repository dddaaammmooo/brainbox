"""Tests of the Neuvo driver with the simulated amplifier."""

import socket
import threading
import time
import unittest

from acquisition.compumedics.neuvo import packets as P
from acquisition.compumedics.neuvo.constants import CHANNELS_BY_NAME, Command, OptionFlags
from acquisition.compumedics.neuvo.device import NeuvoDevice
from acquisition.compumedics.neuvo.discovery import scan, set_network, set_options
from acquisition.compumedics.neuvo.simulator import NeuvoSimulator
from acquisition.compumedics.neuvo.stream import SequenceError
from acquisition.compumedics.neuvo.transport import NeuvoLink


def free_port(kind=socket.SOCK_STREAM):
    """Return a port that is not in use."""
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class EndToEnd(unittest.TestCase):
    """The driver works with the simulated amplifier."""

    def _sim(self, **kw):
        """Start a simulator that stops after the test."""
        sim = NeuvoSimulator("127.0.0.1", free_port(), **kw)
        sim.start()
        self.addCleanup(sim.stop)
        return sim

    def test_compressed_stream(self):
        """Compressed samples arrive complete and scaled."""
        sim = self._sim(n_amplifiers=2, samples_per_packet=20)
        with NeuvoDevice("127.0.0.1", sim.port, revision=3.09) as dev:
            self.assertEqual(dev.info.n_amplifiers, 2)
            self.assertIsNotNone(dev.descriptions)
            self.assertEqual(dev.descriptions[1].db_pn, "8548")
            got = list(dev.samples(duration=5, max_samples=2000))
        self.assertEqual(len(got), 2000)
        self.assertEqual([s.index for s in got[:3]], [0, 1, 2])
        self.assertEqual(got[1].counter - got[0].counter, 1)
        self.assertTrue(sim.wait_for_command(Command.ACQUIRE, (0,)))
        cmds = [c for c, _ in sim.commands]
        self.assertEqual(cmds[0], Command.GET_DESCRIPTIONS)
        self.assertIn((Command.ACQUIRE, (1,)), sim.commands)
        # values decode to the simulator's waveform
        s = got[500]
        self.assertEqual(s.value(0), sim.channel_value(0, 0, s.counter))
        self.assertEqual(s.value(70 + 5), sim.channel_value(1, 5, s.counter))
        self.assertAlmostEqual(max(abs(x.volts(0)) for x in got), 50e-6, delta=2e-6)
        trig = CHANNELS_BY_NAME["Trigger"].id
        self.assertTrue(any(x.value(trig) & 0xFF for x in got))
        self.assertEqual(got[-1].value(CHANNELS_BY_NAME["SpO2"].id), 97)
        self.assertEqual(got[-1].value(CHANNELS_BY_NAME["HR"].id), 62)

    def test_raw_stream_with_rate_command(self):
        """Uncompressed samples arrive at the requested rate."""
        sim = self._sim(n_amplifiers=1, samples_per_packet=10, compressed=False)
        with NeuvoDevice("127.0.0.1", sim.port, revision=2.0) as dev:
            got = list(dev.samples(duration=5, max_samples=300, rates=[1000, 500]))
        self.assertEqual(len(got), 300)
        self.assertTrue(sim.wait_for_command(Command.ACQUIRE_AT_RATE, (0,)))
        self.assertIn((Command.ACQUIRE_AT_RATE, (5000,)), sim.commands)
        sim.rate = 5000                                   # cleared by the stop command
        self.assertEqual(got[42].value(3), sim.channel_value(0, 3, got[42].counter))

    def test_old_firmware_skips_descriptions(self):
        """Old firmware is not asked for descriptions."""
        sim = self._sim(compressed=False)
        with NeuvoDevice("127.0.0.1", sim.port, revision=1.0) as dev:
            self.assertIsNone(dev.descriptions)
            next(iter(dev.samples(duration=2)))
        self.assertTrue(sim.wait_for_command(Command.ACQUIRE, (0,)))
        self.assertNotIn(Command.GET_DESCRIPTIONS, [c for c, _ in sim.commands])
        self.assertIn((Command.ACQUIRE, (1,)), sim.commands)

    def test_sequence_gap_detected(self):
        """A lost packet is noticed."""
        sim = self._sim(samples_per_packet=10)
        sim.drop_packet_after = 3
        with NeuvoDevice("127.0.0.1", sim.port) as dev:
            with self.assertRaises(SequenceError):
                for _ in dev.samples(duration=3):
                    pass

    def test_impedance_and_leds(self):
        """The impedance is measured and the LEDs are set."""
        sim = self._sim(n_amplifiers=2, samples_per_packet=20)
        with NeuvoDevice("127.0.0.1", sim.port) as dev:
            z = dev.impedance(packets=60)   # early packets may predate the mode switch
        for amp in (0, 1):
            for ch in (0, 7, 15):
                self.assertAlmostEqual(z[amp * 70 + ch] / 1000.0, sim.simulated_kohm(ch), delta=0.05)
        self.assertTrue(sim.wait_for_command(Command.IMPEDANCE, (0,)))
        leds = [w for c, w in sim.commands if c == Command.IMPEDANCE_LEDS]
        self.assertEqual(len(leds), 20)                   # every 6th packet, both amps, 60 packets
        amp0 = [w for w in leds if w[0] == 0][-1]
        self.assertEqual(amp0[1], 0x08)                   # 5 kOhm threshold code
        mask = bytes(amp0[2:])
        self.assertEqual(mask[8] & 0x0F, 0)               # ch 0..3 = 1..4 kOhm are below 5 kOhm
        self.assertEqual(mask[8] & 0x10, 0x10)            # ch 4 = 5 kOhm -> lit
        self.assertIn((Command.IMPEDANCE, (1,)), sim.commands)
        self.assertIn((Command.IMPEDANCE, (0,)), sim.commands)

    def test_misc_commands_and_time_sync(self):
        """The other commands reach the amplifier."""
        sim = self._sim()
        with NeuvoDevice("127.0.0.1", sim.port) as dev:
            dev.set_cal_signal(True)
            dev.photic(frequency=10, brightness=3, enable=True)
            r = dev.time_sync()
        self.assertIsNotNone(r)
        self.assertTrue(sim.wait_for_command(Command.PHOTIC_ENABLE, (1,)))
        self.assertIn((Command.CAL_SIGNAL, (1,)), sim.commands)
        self.assertIn((Command.PHOTIC_PARAMS, (10, 3)), sim.commands)
        self.assertIn((Command.PHOTIC_ENABLE, (1,)), sim.commands)

    def test_second_client_rejected(self):
        """Only one client can connect at a time."""
        sim = self._sim()
        with NeuvoDevice("127.0.0.1", sim.port):
            link = NeuvoLink("127.0.0.1", sim.port, timeout=1.0)
            link.connect()
            with self.assertRaises(ConnectionError):
                link.receive(2.0)
            link.close()

    def test_discovery_and_ip_config(self):
        """An amplifier is found and its settings can be changed."""
        beacon_port = free_port(socket.SOCK_DGRAM)
        config_port = free_port(socket.SOCK_DGRAM)
        sim = self._sim(beacon_target=("127.0.0.1", beacon_port), config_port=config_port,
                        beacon_interval=0.1, serial=5150, name="Bench")
        found = scan(1.0, beacon_port, group=None)
        self.assertEqual([(b.serial, b.name, b.address) for b in found], [(5150, "Bench", "127.0.0.1")])
        set_network(found[0], "127.0.0.1", "255.0.0.0", "127.0.0.254", dhcp=False, name="Renamed",
                    group="127.0.0.1", port=config_port)
        set_options(found[0], OptionFlags.SERVICE_LOGGING, 0, group="127.0.0.1", port=config_port)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(sim.config_records) < 2:
            time.sleep(0.05)
        self.assertEqual(sim.beacon.name, "Renamed")
        self.assertEqual(sim.beacon.gateway, "127.0.0.254")
        self.assertEqual(sim.beacon.options, OptionFlags.SERVICE_LOGGING)
        again = scan(0.6, beacon_port, group=None)
        self.assertEqual(again[0].name, "Renamed")


class CliSmoke(unittest.TestCase):
    """The command line works with the simulated amplifier."""

    def test_status_and_stream(self):
        """The status and stream commands succeed."""
        import contextlib
        import io
        from acquisition.compumedics.cli import main
        sim = NeuvoSimulator("127.0.0.1", free_port())
        sim.start()
        self.addCleanup(sim.stop)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main(["neuvo", "--port", str(sim.port), "status", "127.0.0.1"]), 0)
            self.assertEqual(main(["neuvo", "--port", str(sim.port), "stream", "127.0.0.1", "-n", "5",
                                   "-c", "1,BP 1,Trigger,SpO2"]), 0)
        out = buf.getvalue()
        self.assertIn("Amplifiers:          1", out)
        self.assertIn("index,counter,1,BP 1,Trigger,SpO2", out)
        self.assertEqual(len([l for l in out.splitlines() if l[:1].isdigit() and "," in l]), 5)


if __name__ == "__main__":
    unittest.main()
