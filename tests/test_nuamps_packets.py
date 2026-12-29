"""Tests of the packets of the NuAmps driver."""

import random
import struct
import unittest

from acquisition.compumedics.nuamps import packets as P
from acquisition.compumedics.nuamps.constants import (CHANNEL_MAP_NUAMPS, CHANNEL_MAP_SCANLT, LCD_CHARMAP, NUM_CHANNELS,
                                          SAMPLE_INVALID, UV_PER_LSB, AnalogMode, Cmd, Model, Rx)


class FramingTests(unittest.TestCase):
    """Packets are built and found correctly."""

    def test_command_bytes(self):
        """Commands have the right bytes."""
        self.assertEqual(P.cmd_stop(), bytes.fromhex("AA030055"))
        self.assertEqual(P.cmd_start(), bytes.fromhex("AA020055"))
        self.assertEqual(P.cmd_set_rate(3), bytes.fromhex("AA01010355"))
        self.assertEqual(P.cmd_unknown_0b(), bytes.fromhex("AA0B010055"))
        self.assertEqual(P.cmd_set_rate(), bytes.fromhex("AA01010455"))
        self.assertEqual(P.cmd_set_trigger_mode(3), bytes.fromhex("AA05010355"))
        self.assertEqual(P.cmd_acquisition_mode(), bytes.fromhex("AA0A02808055"))
        self.assertEqual(P.cmd_read_info(0, 0), bytes.fromhex("AA0D02000055"))
        self.assertEqual(P.cmd_read_info(0xF0, 0x10), bytes.fromhex("AA0D02F01055"))

    def test_analog_mode_encoding(self):
        """The analog modes are encoded as documented."""
        # byte3 = (mode != 3) ? 0xC9 : 0, byte4 = (mode != 3) ? mode | 0x80 : 0
        self.assertEqual(P.cmd_analog_mode(AnalogMode.IMPEDANCE_9V), bytes.fromhex("AA0A02C98055"))
        self.assertEqual(P.cmd_analog_mode(AnalogMode.IMPEDANCE_2V25), bytes.fromhex("AA0A02C98255"))
        self.assertEqual(P.cmd_analog_mode(AnalogMode.NORMAL), bytes.fromhex("AA0A02000055"))

    def test_lcd_text_is_20_bytes_and_centred(self):
        """Display texts are centred in 20 bytes."""
        pkt = P.cmd_lcd_text("1 kHz")
        self.assertEqual(len(pkt), 0x14)
        self.assertEqual(pkt[:3], bytes((0xAA, 0x08, 0x10)))
        self.assertEqual(pkt[-1], 0x55)
        self.assertEqual(pkt[3:19], b"     1 kHz      ")   # (16-5)//2 = 5 leading blanks
        self.assertEqual(P.encode_lcd_text("A~\\", center=False)[:3], bytes((0x41, 0xE9, 0x20)))
        self.assertEqual(P.encode_lcd_text("X" * 20), b"X" * 16)

    def test_charmap_identity_for_alnum(self):
        """Letters and digits need no translation for the display."""
        for c in b"0123456789ABCXYZabcxyz":
            self.assertEqual(LCD_CHARMAP[c], c)

    def test_parser_reassembles_fragments_and_skips_garbage(self):
        """The parser copes with fragments and damaged data."""
        stream = (b"\x00\x13" + P.encode_info_reply(1, 2, b"xyz") + P.cmd_stop()
                  + P.encode_sample_packet([0] * 40, 0xFF, 7))
        for chunk in (1, 2, 3, 7, 64, 1000):
            parser = P.PacketParser()
            got = []
            for i in range(0, len(stream), chunk):
                got += parser.feed(stream[i:i + chunk])
            self.assertEqual([p.type for p in got], [Rx.INFO, Cmd.STOP, Rx.SAMPLES], chunk)
            self.assertEqual(got[0].payload, b"\x01\x02xyz")
            self.assertEqual(parser.skipped, 2)
            self.assertEqual(parser.pending, 0)

    def test_type8_length_forced_to_one(self):
        """Packets of type 8 always have one byte of data."""
        # whatever the length byte says, a device type-8 packet carries one payload byte
        pkts = list(P.iter_packets(bytes.fromhex("AA081099 55") + P.cmd_stop()))
        self.assertEqual([(p.type, p.payload) for p in pkts], [(8, b"\x99"), (3, b"")])
        host = list(P.iter_packets(P.cmd_lcd_text("hi") + P.cmd_stop(), from_device=False))
        self.assertEqual([len(p.payload) for p in host], [16, 0])


class SampleTests(unittest.TestCase):
    """Sample packets are decoded correctly."""

    def test_raw24_big_endian_signed(self):
        """24-bit numbers are signed and big-endian."""
        self.assertEqual(P.decode_raw24(0x7F, 0xFF, 0xFF), 0x7FFFFF)
        self.assertEqual(P.decode_raw24(0xFF, 0xFF, 0xFC), -4)
        self.assertEqual(P.decode_raw24(0x80, 0x00, 0x00), -(1 << 23))
        for v in (-(1 << 23), -1, 0, 1, 12345, (1 << 23) - 1):
            self.assertEqual(P.decode_raw24(*P.encode_raw24(v)), v)

    def test_sample_packet_round_trip(self):
        """A sample packet survives encoding and decoding."""
        rnd = random.Random(1)
        raw = [P.make_raw24(rnd.randint(-(1 << 21), (1 << 21) - 1)) for _ in range(NUM_CHANNELS)]
        raw[5] |= 1
        wire = P.encode_sample_packet(raw, 0xAF, 0x42)
        self.assertEqual(len(wire), 0x7A + 4)
        self.assertEqual(wire[:3], bytes((0xAA, 0x04, 0x7A)))
        sp = P.decode_sample_packet(next(P.iter_packets(wire)).payload)
        self.assertEqual(list(sp.raw), raw)
        self.assertEqual((sp.status, sp.counter), (0xAF, 0x42))
        self.assertIsNone(sp.adc(5))
        self.assertEqual(sp.adc(0), raw[0] >> 2)
        self.assertEqual(sp.sync_trigger, 3)          # 0xAF: bits 0x40 and 0x10 both clear

    def test_sync_bits_active_low(self):
        """The sync inputs are active when their bit is zero."""
        mk = lambda st: P.SamplePacket((0,) * 40, st, 0).sync_trigger
        self.assertEqual(mk(0xFF), 0)
        self.assertEqual(mk(0xBF), 1)
        self.assertEqual(mk(0xEF), 2)
        self.assertEqual(mk(0x00), 3)

    def test_wrong_length_rejected(self):
        """A payload of the wrong length is an error."""
        with self.assertRaises(P.ProtocolError):
            P.decode_sample_packet(bytes(10))

    def test_calibration_math(self):
        """Offsets and gains are applied correctly."""
        cal = P.Calibration((0, 8, -4) + (0,) * 37, (400, 208, 196) + (4,) * 37)
        g = cal.gains
        self.assertAlmostEqual(g[0], 1.0)
        self.assertAlmostEqual(g[1], 2.0)   # 400 / (208 - 8)
        self.assertAlmostEqual(g[2], 2.0)   # 400 / (196 + 4)
        raw = [P.make_raw24(10)] + [P.make_raw24(13)] + [P.make_raw24(-3)] + [P.make_raw24(1) | 1] * 37
        out = P.calibrate_sample(P.SamplePacket(tuple(raw), 0xFF, 0), cal)
        self.assertEqual(out[:3], [10, 10, 2])
        self.assertEqual(out[3], SAMPLE_INVALID)
        self.assertEqual(P.round_half_away(-2.5), -3)
        self.assertEqual(P.round_half_away(2.5), 3)

    def test_scaling(self):
        """The full range in volts is as documented."""
        self.assertAlmostEqual((1 << 22) * UV_PER_LSB / 1e6, 0.263, places=3)


class InfoTests(unittest.TestCase):
    """The info block is decoded correctly."""

    def test_info_block_round_trip(self):
        """An info block survives encoding and decoding."""
        offs = [(-1) ** i * (i * 300) for i in range(NUM_CHANNELS)]          # 15-bit signed
        refs = [(-1) ** i * (100000 + i * 9000) for i in range(NUM_CHANNELS)]  # 20-bit signed
        block = P.build_info_block(Model.SCANLT, 4321, 12 * 9 + 6, offs, refs)
        info = P.DeviceInfo(5, 0x52, block)
        self.assertEqual(info.model, 0x1B9D)
        self.assertEqual(info.model_name, "ScanLT")
        self.assertEqual(info.serial, 4321)
        self.assertEqual(info.production, (6, 2009))
        self.assertEqual(info.firmware, (5, 2))
        cal = info.calibration
        self.assertEqual(list(cal.offsets), [o << 2 for o in offs])
        self.assertEqual(list(cal.references), [r << 2 for r in refs])
        self.assertEqual(info.describe(), "ScanLT(7069), SN: 4321, Production: 6-2009, Firmware: 5.2, Hardware: 5")

    def test_bitstream_is_lsb_first(self):
        """Bit fields start with the lowest bit."""
        block = bytearray(256)
        block[0x23] = 0x05          # channel 0 offset = 0b101 = 5
        cal = P.parse_calibration(bytes(block))
        self.assertEqual(cal.offsets[0], 5 << 2)
        block = bytearray(256)
        block[0x23 + 1] = 0x40      # bit 14 = sign bit of the 15-bit offset
        self.assertEqual(P.parse_calibration(bytes(block)).offsets[0], -(1 << 14) << 2)
        self.assertEqual(struct.unpack_from("<H", P.build_info_block(Model.NUAMPS), 0x11)[0], 7181)

    def test_info_reply(self):
        """An info reply survives encoding and decoding."""
        r = P.decode_info_reply(next(P.iter_packets(P.encode_info_reply(0x30, 3, b"abc"))).payload)
        self.assertEqual((r.b0, r.b1, r.data), (0x30, 3, b"abc"))


class TriggerTests(unittest.TestCase):
    """Trigger codes are assembled correctly."""

    def feed(self, dec, data, idx):
        """Feed several bytes and return all codes."""
        out = []
        for b in data:
            out += dec.feed(b, idx)
        return out

    def test_stim_code_round_trip_all_values(self):
        """Every stimulus code is recognised."""
        for code in range(1, 256):
            dec = P.TriggerDecoder()
            out = self.feed(dec, P.stim_bytes(code), 10)
            self.assertEqual(out, [(10, code)], code)

    def test_response_nibble(self):
        """Response codes are recognised."""
        dec = P.TriggerDecoder()
        out = self.feed(dec, P.stim_bytes(0x11, response_nibble=0b1010), 3)
        out += dec.feed(0x00, 4)    # next byte completes the 01xxxxxx byte -> response
        self.assertEqual(out, [(3, 0x11), (3, (0xF0 | 0b1010) << 8)])

    def test_idle_response_ignored_and_repeat_suppressed(self):
        """Idle and repeated bytes yield no codes."""
        dec = P.TriggerDecoder()
        out = self.feed(dec, P.stim_bytes(7) + P.stim_bytes(7) + P.stim_bytes(7) + b"\x00", 1)
        # 3rd identical code equals both of the last two codes -> not emitted again
        self.assertEqual(out, [(1, 7), (1, 7)])

    def test_trigger_packet_layout(self):
        """A trigger packet has the right layout."""
        wire = P.encode_trigger_packet(b"\x05\x40", 0x99)
        self.assertEqual(wire, bytes.fromhex("AA0603054099 55".replace(" ", "")))
        tp = P.decode_trigger_packet(next(P.iter_packets(wire)).payload)
        self.assertEqual((tp.data, tp.counter), (b"\x05\x40", 0x99))


class ChannelMapTests(unittest.TestCase):
    """The channel orders are valid."""

    def test_maps_are_permutations(self):
        """Each channel occurs exactly once."""
        for m in (CHANNEL_MAP_NUAMPS, CHANNEL_MAP_SCANLT):
            self.assertEqual(sorted(m), list(range(41)))
            self.assertEqual(m[40], 40)


if __name__ == "__main__":
    unittest.main()
