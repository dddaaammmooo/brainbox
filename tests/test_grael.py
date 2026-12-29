"""Tests of the Grael driver: packets, frames, and the simulated device."""

import random
import socket
import struct
import unittest

from acquisition.compumedics.common.fourcc import fourcc, fourcc_str
from acquisition.compumedics.grael import packets as P
from acquisition.compumedics.grael.constants import FRAME_SIZE, Opcode, StatusFlags
from acquisition.compumedics.grael.discovery import scan
from acquisition.compumedics.grael.device import GraelDevice
from acquisition.compumedics.grael.simulator import GraelSimulator
from acquisition.compumedics.grael.stream import FrameParser, encode_frame


def free_port(kind=socket.SOCK_DGRAM):
    """Return a port that is not in use."""
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class PacketTests(unittest.TestCase):
    """Commands, replies, and beacons have the right bytes."""

    def test_fourcc_values(self):
        """Four-letter codes become the right numbers."""
        self.assertEqual(fourcc("DSts"), 0x44537473)
        self.assertEqual(fourcc("PROM"), 0x50524F4D)
        self.assertEqual(fourcc("IpAd"), 0x49704164)
        self.assertEqual(fourcc_str(0x52617465), "Rate")

    def test_command_lengths(self):
        """Commands have the right length."""
        dev = 0x1234
        self.assertEqual(len(P.cmd_get_status(dev)), 12)
        self.assertEqual(len(P.cmd_read_prom(dev, 0)), 16)
        self.assertEqual(len(P.cmd_write_prom(dev, 0, b"x")), 0x210)
        self.assertEqual(len(P.cmd_load_dac(dev, bytes(256))), 0x10C)
        self.assertEqual(len(P.cmd_set_data_rate(dev, 256)), 0x14)
        self.assertEqual(len(P.cmd_set_ip(dev, "10.0.0.2", "255.0.0.0")), 0x18)

    def test_wire_bytes(self):
        """Commands have the right bytes."""
        pkt = P.cmd_get_status(0xA1B2C3D4)
        self.assertEqual(pkt, bytes.fromhex("12000000d4c3b2a1") + b"stSD")

    def test_set_name_length_rule(self):
        """The length of the name command depends on the name as documented."""
        # 'abc' + NUL = 4 bytes -> floor(4/4)*4 + 0x14 = 24
        self.assertEqual(len(P.cmd_set_name(1, "abc")), 24)
        self.assertEqual(len(P.cmd_set_name(1, "abcd")), 24)   # 5 bytes -> 4 + 20

    def test_status_round_trip(self):
        """A status survives encoding and decoding."""
        info = P.StatusInfo((2, 1), "00:11:22:33:44:55", (3, 7), 99, "192.168.1.50",
                            "255.255.255.0", "192.168.1.1", "192.168.1.10",
                            StatusFlags.STREAMING | StatusFlags.DHCP, "Bedroom 3")
        got = P.parse_status(P.parse_reply(P.build_status_reply(7, info)))
        self.assertEqual(got, info)
        self.assertEqual(got.mode, "cooked")

    def test_beacon_round_trip(self):
        """A beacon survives encoding and decoding."""
        raw = P.build_beacon(0x17, 0x55, 0x20003, "10.1.2.3", "Lab")
        b = P.parse_beacon(raw, ("10.1.2.3", 5710))
        self.assertEqual((b.device_id, b.name, b.ip, b.model_name), (0x55, "Lab", "10.1.2.3", "Grael PSG"))

    # The layout and byte order below were captured from a v1 unit; its address,
    # id, MAC and name are replaced.
    CAPTURED_IP = bytes.fromhex("0302010a 00feffff 0102010a")

    def test_captured_beacon_address(self):
        """The address in a captured beacon is read in the right order."""
        raw = bytes.fromhex("12000000 55000000 00000100 01000100 17000000 0302010a 20000000") + b"Lab\0"
        b = P.parse_beacon(raw, ("10.1.2.3", 5710))
        self.assertEqual((b.ip, b.address), ("10.1.2.3", "10.1.2.3"))
        self.assertEqual(P.build_beacon(0x12, 0x55, 0x10000, "10.1.2.3", "Lab")[0x14:0x18], raw[0x14:0x18])

    def test_captured_ip_reply(self):
        """The addresses in a captured reply are read in the right order."""
        reply = P.parse_reply(P.build_reply(0x55, Opcode.IP_ADDRESS, 0, self.CAPTURED_IP))
        self.assertEqual(P.parse_ip_reply(reply), ("10.1.2.3", "255.255.254.0", "10.1.2.1"))

    def test_set_ip_uses_the_byte_order_the_device_reports(self):
        """Addresses are sent in the order in which the device reports them."""
        pkt = P.cmd_set_ip(0x55, "10.1.2.3", "255.255.254.0", "10.1.2.1")
        self.assertEqual(pkt[12:], self.CAPTURED_IP)

    def test_captured_status_addresses(self):
        """The addresses in a captured status are read in the right order."""
        raw = P.build_reply(0x55, Opcode.GET_STATUS, 0, bytes.fromhex(
            "00000100 001122334455 0000 01000100 17000000") + self.CAPTURED_IP
            + bytes.fromhex("00000000 20000000") + b"Lab\0")
        info = P.parse_status(P.parse_reply(raw))
        self.assertEqual((info.ip, info.netmask, info.gateway), ("10.1.2.3", "255.255.254.0", "10.1.2.1"))
        self.assertEqual(P.build_status_reply(0x55, info), raw)

    def test_dac_tables(self):
        """The waveforms of the test signals have the right length and values."""
        self.assertEqual(len(P.impedance_sine_table()), 256)
        self.assertEqual(P.impedance_sine_table()[:4], bytes([128, 131, 134, 137]))
        self.assertEqual(P.calibration_square_table().count(0xCB), 64)


class FrameParserTests(unittest.TestCase):
    """Frames are found in the received bytes."""

    def frames(self, n, start=0):
        """Return the bytes of ``n`` frames."""
        return b"".join(encode_frame(start + i, [float(i)] * 56, 1, (97, 60, 0, i)) for i in range(n))

    def test_parse_in_random_chunks_releases_all_but_last(self):
        """The size of the received chunks does not matter."""
        data = self.frames(20)
        p, out, i = FrameParser(), [], 0
        rnd = random.Random(1)
        while i < len(data):
            n = rnd.randint(1, 500)
            out += p.feed(data[i:i + n])
            i += n
        self.assertEqual([f.seq for f in out], list(range(19)))
        self.assertEqual(out[5].floats[0], 5.0)
        self.assertEqual(out[5].ints, (97, 60, 0, 5))

    def test_resync_after_garbage(self):
        """The parser finds the next frame after damaged data."""
        p = FrameParser()
        out = p.feed(b"\x01\x02garbage\xff\xff\xff\xff" + self.frames(3))
        self.assertEqual([f.seq for f in out], [0, 1])
        self.assertGreater(p.discarded_bytes, 0)

    def test_frame_size(self):
        """A frame has the documented size."""
        self.assertEqual(len(encode_frame(0, [0.0] * 56)), FRAME_SIZE)


class SimulatorEndToEnd(unittest.TestCase):
    """The driver works with the simulated device."""

    @classmethod
    def setUpClass(cls):
        """Start a simulator."""
        cls.cport, cls.sport, cls.bport = free_port(), free_port(socket.SOCK_STREAM), free_port()
        cls.sim = GraelSimulator(0xBEEF, "Test Grael", "127.0.0.1", cls.cport, cls.sport,
                                 ("127.0.0.1", cls.bport), beacon_interval=0.2).start()

    @classmethod
    def tearDownClass(cls):
        """Stop the simulator."""
        cls.sim.stop()

    def dev(self):
        """Return a device that talks to the simulator."""
        return GraelDevice("127.0.0.1", 0xBEEF, self.cport, self.sport, broadcast_addr="127.0.0.1", timeout=3)

    def test_scan(self):
        """A scan finds the device."""
        found = scan(1.0, self.bport)
        self.assertEqual([b.device_id for b in found], [0xBEEF])

    def test_status_name_ip(self):
        """Status, name, and addresses can be read and changed."""
        with self.dev() as d:
            self.assertEqual(d.status().name, "Test Grael")
            d.set_name("Renamed")
            self.assertEqual(d.status().name, "Renamed")
            self.assertEqual(d.get_ip_config()[0], "127.0.0.1")
            self.assertEqual(d.set_ip_config("127.0.0.1", "255.0.0.0")[1], "255.0.0.0")
            self.assertEqual(d.read_prom(3).flags, 1)

    def test_retransmit_on_lost_reply(self):
        """A command is repeated if its reply is lost."""
        self.sim.drop_replies = 1
        with GraelDevice("127.0.0.1", 0xBEEF, self.cport, self.sport, timeout=3) as d:
            d._ctl.retransmit = 0.2
            self.assertEqual(d.status().firmware_build, 42)

    def test_busy_retried_once_then_reported(self):
        """A busy device is asked once more before the error is raised."""
        from acquisition.compumedics.grael.control import CommandError
        with GraelDevice("127.0.0.1", 0xBEEF, self.cport, self.sport, timeout=3) as d:
            d._ctl.retransmit = 0.1
            self.sim.busy_replies = 1
            self.assertEqual(d.status().name in ("Test Grael", "Renamed"), True)
            self.sim.busy_replies = 2
            with self.assertRaises(CommandError):
                d.status()
            self.sim.busy_replies = 0

    def test_stream(self):
        """Frames arrive at the requested rate."""
        with self.dev() as d:
            frames = list(d.stream(rate=512, duration=0.6))
        self.assertGreater(len(frames), 100)
        seqs = [f.seq for f in frames]
        self.assertEqual(seqs, list(range(seqs[0], seqs[0] + len(seqs))))
        self.assertEqual(frames[0].ints[:2], (97, 62))
        self.assertEqual(self.sim.rate, 512)


if __name__ == "__main__":
    unittest.main()
