"""Tests of the packets, gap filling, and channel pipeline of the E-Series driver."""

import struct
import unittest

from acquisition.compumedics.eseries import packets as P
from acquisition.compumedics.eseries.constants import (CHANNELS, NUM_CHANNELS, PACKET_MIN_SIZE, RANGE_TABLE,
                                           Command, channel_scale, data_group, gain_code,
                                           hardware_input, hardware_word, range_index)
from acquisition.compumedics.eseries.stream import (Butterworth2, ChannelConfig, ChannelPipeline, Gap,
                                        GapFiller)


class CommandTests(unittest.TestCase):
    """Commands have the documented layout."""

    def test_command_layout(self):
        """The fields are little-endian and in the right order."""
        # four u16 (device id, command, p1, p2), 8 bytes, little-endian
        self.assertEqual(P.cmd_start(0x0107), bytes.fromhex("0701" "0300" "0002" "ffff"))
        self.assertEqual(len(P.cmd_set_gain(1, 2, 3)), 8)

    def test_round_trip(self):
        """Commands survive decoding and encoding."""
        for raw in (P.cmd_start(7), P.cmd_set_gain(7, 44, 0x300), P.cmd_cal_signal(7, True),
                    P.cmd_impedance_mode(7, False), P.cmd_photic(7, 10)):
            self.assertEqual(P.parse_command(raw).encode(), raw)

    def test_parameters(self):
        """Each command puts its parameters in the right place."""
        self.assertEqual(P.parse_command(P.cmd_cal_signal(1, True)).p1, 2)
        self.assertEqual(P.parse_command(P.cmd_cal_signal(1, False)).p1, 0)
        self.assertEqual(P.photic_period(10), 25)      # 0x200 / 20
        self.assertEqual(P.photic_period(3), 85)
        self.assertEqual(P.photic_period(0), 0)
        lo, hi = (P.parse_command(p) for p in P.cmd_electrode_leds(1, 0xA5A51234))
        self.assertEqual((lo.command, lo.p1, lo.p2), (Command.ELECTRODE_LEDS, 0, 0x1234))
        self.assertEqual((hi.p1, hi.p2), (1, 0xA5A5))
        self.assertEqual(P.parse_command(P.cmd_start(1)).name, "START")

    def test_short_command_rejected(self):
        """A command that is too short is an error."""
        with self.assertRaises(P.ProtocolError):
            P.parse_command(b"\x01\x00")


class MappingTests(unittest.TestCase):
    """Channels map to groups, words, and scales."""

    def test_data_group(self):
        """The multicast group follows from the device number."""
        self.assertEqual(data_group(7), "234.6.0.7")
        self.assertEqual(data_group(0x1234), "234.6.18.52")
        with self.assertRaises(ValueError):
            data_group(0x10000)

    def test_ranges_and_gain_codes(self):
        """Input ranges have the right gain codes."""
        self.assertEqual(range_index(0.512), 0)
        self.assertEqual(range_index(0.001), 9)
        self.assertEqual(range_index(140.0), 10)
        self.assertEqual([gain_code(i) for i in range(10)], [0, 256, 512, 768, 1024] * 2)
        self.assertEqual(len(RANGE_TABLE), 14)

    def test_hardware_words(self):
        """Channels are found at the right words."""
        self.assertEqual(hardware_word(0), 2)
        self.assertEqual(hardware_word(31), 33)
        self.assertEqual(hardware_word(32, range_index(0.016)), 34)   # narrow range
        self.assertEqual(hardware_word(32, range_index(0.512)), 46)   # wide-range bank
        self.assertEqual(hardware_word(43), 45)
        self.assertEqual([hardware_word(c) for c in (44, 45, 46)], [77, 77, 78])
        self.assertEqual([hardware_word(c) for c in range(47, 52)], [69, 70, 66, 67, 68])
        self.assertEqual([hardware_word(c) for c in range(52, 57)], [71, 72, 73, 74, 75])
        self.assertEqual([hardware_word(c) for c in range(57, 62)], [55, 56, 57, 58, 59])
        self.assertEqual(hardware_input(32, range_index(0.512)), 44)
        self.assertIsNone(hardware_input(44))

    def test_every_channel_maps_inside_packet(self):
        """No channel lies outside of the packet."""
        self.assertEqual(NUM_CHANNELS, 62)
        for c in CHANNELS:
            self.assertLess(c.word(), 79)

    def test_scales(self):
        """The scales follow from the input ranges."""
        self.assertEqual(channel_scale(0, range_index(0.016)), 5e-7)
        self.assertAlmostEqual(channel_scale(47), 70 / 32768)
        self.assertAlmostEqual(channel_scale(60), 1 / 32768)
        self.assertEqual(channel_scale(45), 1.0)


class SamplePacketTests(unittest.TestCase):
    """Sample packets are decoded correctly."""

    def test_round_trip(self):
        """A built packet is decoded to the same values."""
        w77, w78 = P.encode_oximeter(72, 98, status=0, event=True)
        raw = P.build_sample_packet(9, 0xFFFE, list(range(-37, 37)), (5, w77, w78))
        self.assertEqual(len(raw), PACKET_MIN_SIZE)
        pkt = P.parse_sample_packet(raw + b"\0" * 10)
        self.assertEqual((pkt.device_id, pkt.seq), (9, 0xFFFE))
        self.assertEqual(pkt.words[2], -37)
        self.assertEqual((pkt.pulse, pkt.spo2, pkt.ox_status, pkt.event), (72, 98, 0, True))
        self.assertEqual(pkt.encode(), raw)

    def test_too_short(self):
        """A packet that is too short is an error."""
        with self.assertRaises(P.ProtocolError):
            P.parse_sample_packet(bytes(157))

    def test_oximeter_decoding(self):
        """Status, pulse, and saturation are decoded."""
        self.assertEqual(P.decode_ox_status(1 << 13), 3)
        self.assertEqual(P.decode_ox_status(1 << 10), 1)
        for b in (9, 11, 12):
            self.assertEqual(P.decode_ox_status(1 << b), 2)
        self.assertEqual(P.decode_ox_status(0x1FF), 0)
        self.assertEqual(P.decode_pulse(511), 0)
        self.assertEqual(P.decode_spo2(127), 0)
        for st in range(4):
            self.assertEqual(P.decode_ox_status(P.encode_oximeter(60, 95, st)[0]), st)

    def test_interpolation_matches_c_division(self):
        """Interpolation rounds toward zero, as in C."""
        a = P.parse_sample_packet(P.build_sample_packet(1, 10, [0, 10, -10], (1, 2, 3)))
        b = P.parse_sample_packet(P.build_sample_packet(1, 13, [3, 20, -21], (4, 5, 6)))
        mid = P.interpolate(a, b, 3)
        self.assertEqual([m.seq for m in mid], [11, 12])
        self.assertEqual([m.words[2:5] for m in mid], [(1, 13, -13), (2, 16, -17)])  # -11/3 -> -3, -22/3 -> -7
        self.assertEqual(mid[0].words[76:79], (4, 5, 6))
        self.assertTrue(all(m.interpolated for m in mid))

    def test_announcement(self):
        """An announcement is decoded."""
        a = P.parse_announcement(P.build_announcement(0x0102, b"xyz"), ("10.0.0.5", 3456))
        self.assertEqual((a.device_id, a.address), (0x0102, "10.0.0.5"))


def _pkt(seq, value=0):
    """Return a packet in which all channels have the same value."""
    return P.parse_sample_packet(P.build_sample_packet(1, seq, [value] * 74))


class GapFillerTests(unittest.TestCase):
    """Lost packets are replaced."""

    def test_in_order(self):
        """A complete stream passes unchanged."""
        g = GapFiller()
        out = [x for s in range(5) for x in g.push(_pkt(s), 1000 + 2 * s)]
        self.assertEqual([p.seq for p in out], list(range(5)))

    def test_short_gap_is_interpolated(self):
        """A short gap is interpolated."""
        g = GapFiller()
        g.push(_pkt(1, 0), 1000)
        out = g.push(_pkt(4, 30), 1006)
        self.assertEqual([p.seq for p in out], [2, 3, 4])
        self.assertEqual([p.words[2] for p in out], [10, 20, 30])

    def test_long_gap_is_zero_filled_by_time(self):
        """A long gap is filled with zeros according to the time that passed."""
        g = GapFiller()
        g.push(_pkt(1), 1000)
        out = g.push(_pkt(200), 1500)          # 500 ms -> 256 samples
        self.assertIsInstance(out[0], Gap)
        self.assertEqual(out[0].count, 255)
        self.assertEqual(out[1].seq, 200)

    def test_sequence_wraps(self):
        """The sequence number may wrap around."""
        g = GapFiller()
        g.push(_pkt(0xFFFF), 1000)
        self.assertEqual([p.seq for p in g.push(_pkt(0), 1002)], [0])

    def test_stall_drops_1024(self):
        """Packets are dropped after a stall."""
        g = GapFiller()
        g.push(_pkt(1), 1000)
        self.assertEqual(g.push(_pkt(2), 1600), [])
        self.assertEqual(g.skip, 1024)

    def test_watchdog(self):
        """The watchdog reports a stream that has stalled."""
        fired = []
        g = GapFiller(lambda: fired.append(1))
        for s in range(513):
            g.push(_pkt(s), 1000 + s * 4)      # 4 ms/packet -> 512 packets in 2 s
        self.assertEqual(fired, [1])


class PipelineTests(unittest.TestCase):
    """Channels are decimated and scaled."""

    def test_decimation_and_scale(self):
        """Each channel gets its own rate and scale."""
        pipe = ChannelPipeline({0: ChannelConfig(512, 0.016), 45: ChannelConfig(16),
                                46: ChannelConfig(16)})
        w77, w78 = P.encode_oximeter(61, 96)
        counts = {0: 0, 45: 0, 46: 0}
        for s in range(64):
            pkt = P.parse_sample_packet(P.build_sample_packet(1, s, [1000] * 74, (0, w77, w78)))
            for ch, vals in pipe.feed(pkt).items():
                counts[ch] += len(vals)
                if ch == 0:
                    self.assertAlmostEqual(vals[0], 1000 * 5e-7)
                elif ch == 45:
                    self.assertEqual(vals, [61.0])
                else:
                    self.assertEqual(vals, [96.0])
        self.assertEqual(counts, {0: 64, 45: 2, 46: 2})

    def test_gap_emits_zeros(self):
        """A gap yields zeros."""
        pipe = ChannelPipeline({1: ChannelConfig(256)})
        self.assertEqual(pipe.feed(Gap(4)), {1: [0.0, 0.0]})

    def test_rejects_bad_rate(self):
        """A rate that the channel does not support is an error."""
        with self.assertRaises(ValueError):
            ChannelPipeline({58: ChannelConfig(512)})

    def test_lowpass_dc_gain_and_attenuation(self):
        """The filter passes slow signals and attenuates fast ones."""
        f = Butterworth2(0.4 * 64)
        for _ in range(2000):
            y = f(1.0)
        self.assertAlmostEqual(y, 1.0, places=6)
        import math
        f = Butterworth2(0.4 * 64)
        peak = max(abs(f(math.sin(2 * math.pi * 200 * n / 512))) for n in range(2000))
        self.assertLess(peak, 0.05)


if __name__ == "__main__":
    unittest.main()
