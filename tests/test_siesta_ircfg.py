"""Tests of the infrared link of the Siesta driver."""

import datetime as dt
import struct
import unittest

from acquisition.compumedics.siesta import ircfg as I


class CrcTests(unittest.TestCase):
    """The checksum is calculated correctly."""

    def test_table_matches_binary(self):
        """The table starts with the known values."""
        self.assertEqual(I.CRC_TABLE[:2], (0x0000, 0x1189))

    def test_check_value(self):
        """The standard check value is right."""
        self.assertEqual(I.fcs16(b"123456789"), 0x906E)     # CRC-16/X.25 check

    def test_residue(self):
        """Data with its checksum always gives the same residue."""
        for data in (b"", b"\x00\x20SG", bytes(range(256))):
            framed = data + struct.pack("<H", I.fcs16(data))
            self.assertEqual(I.crc_update(I.CRC_INIT, framed), I.CRC_GOOD_RESIDUE)


class FramingTests(unittest.TestCase):
    """Frames are built and found correctly."""

    def test_layout_and_escaping(self):
        """Special bytes inside a frame are escaped."""
        payload = b"\xc0\xc1\x7d\x01"
        f = I.encode_frame(0x2000, payload)
        self.assertEqual(f[0], 0xC0)
        self.assertEqual(f[-1], 0xC1)
        self.assertEqual(f[1:3], b"\x00\x20")
        self.assertEqual(f[3:9], b"\x7d\xe0\x7d\xe1\x7d\x5d")
        self.assertNotIn(0xC0, f[1:-1])
        self.assertNotIn(0xC1, f[1:-1])

    def test_round_trip_and_garbage(self):
        """Frames are found between damaged data."""
        d = I.Deframer()
        payload = bytes(range(256))
        frames = d.feed(b"\x55\xaa" + I.encode_frame(0x2001, payload) + b"\x00" + I.encode_frame(0, b"abcd"))
        self.assertEqual([(f.header, f.payload) for f in frames], [(0x2001, payload), (0, b"abcd")])
        self.assertEqual((frames[0].type, frames[0].poll, frames[1].type), (1, True, 0))

    def test_bad_crc_and_restart(self):
        """A damaged frame is counted and the next one is found."""
        d = I.Deframer()
        good = I.encode_frame(0x2000, b"\x01\x02\x03\x04")
        bad = bytearray(good)
        bad[3] ^= 1
        self.assertEqual(d.feed(bytes(bad)), [])
        self.assertEqual(d.bad_frames, 1)
        # a new C0 discards a partial frame
        self.assertEqual(len(d.feed(good[:5] + good)), 1)

    def test_byte_at_a_time(self):
        """Frames may arrive byte by byte."""
        d = I.Deframer()
        out = []
        for b in I.encode_frame(0x2000, b"\x7d\x7d\xc0\xc0"):
            out += d.feed(bytes((b,)))
        self.assertEqual(out[0].payload, b"\x7d\x7d\xc0\xc0")


class PacketTests(unittest.TestCase):
    """Settings are encoded and decoded correctly."""

    def test_opcodes(self):
        """The commands have the right numbers."""
        self.assertEqual(int(I.IrOpcode.IP_ADDRESS), 0x4950)
        self.assertEqual(int(I.IrOpcode.MAC_ADDRESS), 0x4D41)
        self.assertEqual(int(I.IrOpcode.VERSION), 0x5653)
        self.assertEqual(int(I.IrOpcode.WLAN_OPTIONS), 0x574F)
        self.assertEqual(I.build_request(5, I.IrOpcode.GLOBAL_STATUS), b"\x05\x00SG")

    def test_beacon(self):
        """A beacon survives encoding and decoding."""
        b = I.Beacon(7, 1234, 0x0200, 0x0311, name="Siesta 1234")
        p = I.parse_beacon(b.encode())
        self.assertEqual(p, b)
        self.assertEqual((p.model_name, p.firmware_str, p.is_802), ("Siesta 802", "3.11", True))
        self.assertEqual(I.Beacon(0x0B, 1, 0x0100, 0x0200).model_name, "Safiro")

    def test_options(self):
        """Option flags survive encoding and decoding."""
        pkt = I.build_options(9, I.OptionFlags.ENABLE_BATTERY_CHARGER | I.OptionFlags.DISABLE_OFF_SWITCH)
        self.assertEqual(pkt, b"\x09\x00SG\x06\x00")
        self.assertEqual(int(I.parse_options(pkt)), 6)

    def test_ip_byte_order(self):
        """Addresses are sent in the right byte order."""
        cfg = I.IpConfig("192.168.1.10", "192.168.1.2", "0.0.0.0")
        pkt = cfg.encode(1)
        self.assertEqual(pkt[4:8], b"\x0a\x01\xa8\xc0")
        self.assertEqual(len(pkt), 0x10)
        self.assertEqual(I.parse_ip(pkt), cfg)

    def test_mac_time_version(self):
        """Hardware address, time, and version survive encoding and decoding."""
        self.assertEqual(I.parse_mac(I.build_mac(1, "00-0B-6B-01-02-03")), "00-0B-6B-01-02-03")
        when = dt.datetime(2024, 3, 4, 5, 6, 59)
        pkt = I.build_time(1, when)
        self.assertEqual(len(pkt), 0x10)
        self.assertEqual(I.parse_time(pkt), when.replace(second=0))
        self.assertIsNone(I.parse_time(I.build_time(1, dt.datetime(1999, 1, 1))))
        v = I.build_version(1, "3.12 B7")
        self.assertEqual(len(v), 2 * 7 + 6)
        self.assertEqual(I.parse_version(v), "3.12 B7")

    def test_wlan(self):
        """The wireless settings and the key survive encoding and decoding."""
        key = I.pack_wep_key("0123456789")
        self.assertEqual(key[:3], (0x0123, 0x4567, 0x8900))
        w = I.WlanOptions(I.WlanFlags.WEP | I.WlanFlags.OPEN_AUTH, 3, 6, 1, key, "Ward7")
        pkt = w.encode(1)
        self.assertEqual(len(pkt), 0x1C + 2 * 5)
        self.assertEqual(struct.unpack_from("<4H", pkt, 4), (0xA, 3, 6, 3))
        back = I.parse_wlan(pkt)
        self.assertEqual(back, w)
        self.assertEqual(back.key_hex, "0123456789")
        k128 = "00112233445566778899AABBCC"
        self.assertEqual(I.unpack_wep_key(I.pack_wep_key(k128), 26), k128)


class FakeDevice:
    """Serial-port stand-in: beacons with the poll bit, answers type-1 frames."""

    def __init__(self, drop_first=0):
        """Set up the settings; ``drop_first`` commands are ignored."""
        self.beacon = I.Beacon(7, 4321, 0x0200, 0x0312, name="Fake")
        self.ip = I.IpConfig("10.0.0.5", "10.0.0.1")
        self.flags = 0
        self.drop_first = drop_first
        self.rx = I.Deframer()
        self.out = b""
        self.writes = []
        self.ticks = 0

    def read(self, n):
        """Return the next bytes that the device sends."""
        self.ticks += 1
        if not self.out and self.ticks % 3 == 0:
            self.out = I.encode_frame(0x0001, self.beacon.encode())
        data, self.out = self.out[:n], self.out[n:]
        return data

    def write(self, data):
        """Receive commands and prepare the answers."""
        self.writes.append(data)
        for fr in self.rx.feed(data):
            if self.drop_first:
                self.drop_first -= 1
                continue
            serial, op, body = I.split(fr.payload)
            if op == I.IrOpcode.IP_ADDRESS:
                if body:
                    self.ip = I.parse_ip(fr.payload)
                rep = self.ip.encode(serial)
            elif op == I.IrOpcode.GLOBAL_STATUS:
                if body:
                    self.flags = struct.unpack_from("<H", body)[0]
                rep = I.build_options(serial, self.flags) + b"\0" * 14
            else:
                continue
            self.out += I.encode_frame(0x2001, rep)

    def close(self):
        """Do nothing."""
        pass


class LinkTests(unittest.TestCase):
    """The link works with a device in software."""

    def test_session(self):
        """All settings can be read and changed."""
        dev = FakeDevice()
        link = I.IrLink(dev)
        self.assertEqual(link.wait_beacon(2).serial, 4321)
        self.assertEqual(link.ip_config(), dev.ip)
        new = I.IpConfig("192.168.5.9", "192.168.5.1", "192.168.5.254")
        self.assertEqual(link.set_ip_config(new), new)
        self.assertEqual(dev.ip, new)
        self.assertEqual(int(link.set_options(5)), 5)
        self.assertTrue(all(w[1:3] == b"\x00\x20" for w in dev.writes))

    def test_retry(self):
        """A command is repeated if there is no answer."""
        dev = FakeDevice(drop_first=1)
        link = I.IrLink(dev, retry_s=0.1)
        link.wait_beacon(2)
        self.assertEqual(link.ip_config(), dev.ip)
        self.assertGreaterEqual(len(dev.writes), 2)

    def test_package_imports_without_pyserial(self):
        """The package can be imported without pyserial."""
        import importlib, sys
        saved = sys.modules.get("serial")
        sys.modules["serial"] = None          # make "import serial" fail
        try:
            mod = importlib.reload(I)
            with self.assertRaises(mod.IrError):
                mod.SerialPort("/dev/null")
        finally:
            if saved is None:
                del sys.modules["serial"]
            else:
                sys.modules["serial"] = saved


if __name__ == "__main__":
    unittest.main()
