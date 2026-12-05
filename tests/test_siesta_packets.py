import datetime as dt
import struct
import unittest

from acquisition.compumedics.siesta import packets as P
from acquisition.compumedics.siesta.constants import (DataRecordFlags, Opcode, RecordType, code2, code2_str)
from acquisition.compumedics.siesta.montage import Montage, polyfit, polynomial, step
from acquisition.compumedics.siesta.simulator import default_montage
from acquisition.compumedics.siesta.stream import FrameDecoder, encode_frames


class OpcodeTests(unittest.TestCase):
    def test_two_char_constants_are_sent_little_endian(self):
        self.assertEqual(code2("GS"), 0x4753)
        self.assertEqual(P.cmd_global_status(0x1234), b"\x34\x12SG")
        self.assertEqual(code2_str(0x5545), "UE")

    def test_values_match_driver(self):
        expected = {"GLOBAL_STATUS": 0x4753, "DISK_INFO": 0x4449, "REQUEST_MONTAGE": 0x524D,
                    "WRITE_MONTAGE": 0x574D, "MONTAGE_FUNCTION": 0x4D46, "DATA_RECORD": 0x5352,
                    "HEARTBEAT": 0x4842, "DISABLE_RADIO": 0x4452, "CAL_VOLTAGE": 0x4356,
                    "IMPEDANCE": 0x494F, "CAL_SIGNAL": 0x434F, "DEVICE_TIME": 0x5444,
                    "TIME_SYNC": 0x5449, "STUDY_TIME": 0x5354, "EVENT": 0x5545}
        for name, value in expected.items():
            self.assertEqual(int(Opcode[name]), value, name)

    def test_command_lengths_match_getlength(self):
        s = 7
        cases = [(P.cmd_global_status(s), 4), (P.cmd_disk_info(s), 4), (P.cmd_request_montage(s), 4),
                 (P.cmd_heartbeat(s), 4), (P.cmd_study_time(s), 4), (P.cmd_get_device_time(s), 4),
                 (P.cmd_set_device_time(s, dt.datetime(2020, 5, 6, 7, 8, 9)), 16),
                 (P.cmd_time_sync(s, 1000), 14), (P.cmd_data_record(s, 0x18), 6),
                 (P.cmd_disable_radio(s), 6), (P.cmd_cal_voltage(s, 0x14, 0x80), 8),
                 (P.cmd_impedance(s, 0xFF), 10), (P.cmd_cal_signal(s, True), 8),
                 (P.cmd_write_montage(s, 0, [1, 2, 3]), 0x108),
                 (P.build_global_status(s, P.GlobalStatus(0, 0, 0, 0.0, 0, 0.0)), 0x14)]
        for pkt, n in cases:
            self.assertEqual(len(pkt), n, pkt[:4])

    def test_command_payloads(self):
        self.assertEqual(P.cmd_data_record(1, DataRecordFlags.RADIO | DataRecordFlags.AMBULATORY),
                         b"\x01\x00RS\x18\x00")
        self.assertEqual(P.cmd_impedance(1, 0xFF00), b"\x01\x00OI\x00\xff\x00\x00\x78\x00")
        self.assertEqual(P.cmd_cal_signal(1, True)[4:], b"\xff\xff\xff\xff")
        self.assertEqual(P.cmd_set_device_time(1, dt.datetime(2021, 2, 3, 4, 5, 6))[4:],
                         struct.pack("<6H", 2021, 2, 3, 4, 5, 6))
        self.assertEqual(P.cmd_time_sync(1, 0x01020304)[4:], b"\0" * 6 + b"\x04\x03\x02\x01")


class RegoTests(unittest.TestCase):
    def test_rego_layout(self):
        pkt = P.build_rego(0x0102, 0x1111, 0x2222, 0xABCD)
        self.assertEqual(pkt, b"\x02\x01\x11\x11\x22\x22\xab\xcd")
        r = P.parse_rego(pkt)
        self.assertEqual((r.serial, r.keepalive_port, r.control_port, r.data_port), (0x102, 0x1111, 0x2222, 0xABCD))

    def test_rego_reply_is_big_endian_port(self):
        self.assertEqual(P.build_rego_reply(5000), b"\x13\x88")
        self.assertEqual(P.parse_rego_reply(b"\x13\x88\0\0\0\0\0\0"), 5000)
        with self.assertRaises(P.ProtocolError):
            P.parse_rego_reply(b"\x01")


class ReplyTests(unittest.TestCase):
    def test_global_status_round_trip(self):
        st = P.GlobalStatus(3, 0x0118, 2400, 0.0025, 0x90, 0.25)
        back = P.parse_global_status(P.parse_control(P.build_global_status(9, st)))
        self.assertEqual(back.status_flags, 0x118)
        self.assertTrue(back.streaming and back.ambulatory_recording and back.study_exists)
        self.assertAlmostEqual(back.battery_volts, 6.0, places=4)
        self.assertAlmostEqual(back.temperature_c, 36.0)

    def test_status_thresholds(self):
        st = P.GlobalStatus(0, 0, 100, 0.01, 0x7F, 1.0)
        self.assertEqual(st.battery_volts, 0.0)
        self.assertEqual(st.temperature_c, 0.0)

    def test_montage_chunk(self):
        pkt = P.parse_control(P.build_montage_chunk(1, Opcode.REQUEST_MONTAGE, 128, list(range(5))))
        c = P.parse_montage_chunk(pkt)
        self.assertEqual((c.offset, c.count, c.words), (128, 5, (0, 1, 2, 3, 4)))
        end = P.parse_montage_chunk(P.parse_control(P.build_montage_chunk(1, Opcode.REQUEST_MONTAGE, 300)))
        self.assertEqual((end.offset, end.count), (300, 0))

    def test_device_time_validation(self):
        good = P.parse_control(P.build(1, Opcode.DEVICE_TIME, struct.pack("<6H", 2022, 12, 31, 23, 59, 58)))
        self.assertEqual(P.parse_device_time(good), dt.datetime(2022, 12, 31, 23, 59, 58))
        bad = P.parse_control(P.build(1, Opcode.DEVICE_TIME, struct.pack("<6H", 1800, 1, 1, 0, 0, 0)))
        self.assertIsNone(P.parse_device_time(bad))

    def test_event(self):
        ev = P.parse_event(P.parse_control(P.build_event(1, "Button Event")))
        self.assertTrue(ev.is_button)

    def test_disk_info(self):
        self.assertTrue(P.parse_disk_info(P.parse_control(P.build_disk_info(1, 1))).flash_inserted)

    def test_data_packet(self):
        words = list(range(256))
        w, seq = P.parse_data_packet(P.build_data_packet(words, 513))
        self.assertEqual((list(w), seq), (words, 513))
        self.assertEqual(len(P.build_data_packet(words, 0)), 0x202)


class RecordTests(unittest.TestCase):
    def test_channel_record_layout(self):
        rec = P.ChannelInfo(5, kind=0, gain_q15=0x7000, delay_ms=12, cal_id=0xFFFF, group_id=2, label="C3")
        raw = rec.encode()
        self.assertEqual(struct.unpack_from("<8H", raw), (0x102, 0x10 + 6, 5, 0, 0x7000, 12, 0xFFFF, 2))
        self.assertEqual(raw[16:], "C3".encode("utf-16-le") + b"\0\0")
        self.assertEqual(P.decode_record(raw)[0], rec)

    def test_group_and_calibration_round_trip(self):
        g = P.GroupDef(3, kind=5, divisor=4, rate=128, label="Flow")
        self.assertEqual(P.decode_record(g.encode())[0], g)
        self.assertAlmostEqual(g.units_per_count_range, 5.0)
        c = P.CalibrationRecord(9, kind=1, lo=0.0, hi=1.0, label="SpO2",
                                points=[P.CalPoint(-100, 0.5), P.CalPoint(100, 1.5)])
        back = P.decode_record(c.encode())[0]
        self.assertEqual((back.id, back.kind, [p.raw for p in back.points]), (9, 1, [-100, 100]))
        self.assertAlmostEqual(back.points[1].value, 1.5)
        s = P.CalibrationRecord(4, kind=0, label="Pos", points=[P.CalPoint(0x80, label="Right"),
                                                                P.CalPoint(0xA0, label="Left")])
        self.assertEqual(P.decode_record(s.encode())[0], s)

    def test_unknown_record_kept_verbatim(self):
        raw = struct.pack("<HH", 0x10C, 8) + b"\x01\x02\x03\x04"
        rec, size = P.decode_record(raw)
        self.assertEqual((rec.type, size, rec.encode()), (0x10C, 8, raw))

    def test_montage_round_trip(self):
        m = default_montage()
        words = m.to_words()
        self.assertEqual(words[-2:], (RecordType.END, 4))
        m2 = Montage.from_words(words)
        self.assertEqual(m2.to_words(), words)
        self.assertEqual([c.label for c in m2.channels], [c.label for c in m.channels])

    def test_montage_function_packet(self):
        pkt = P.cmd_montage_function(1, [(3, P.DeviceInfo(name="X").encode())])
        self.assertEqual(struct.unpack_from("<HHHHH", pkt), (1, 0x4D46, 3, 0x100, 12))
        items = P.parse_montage_function_reply(P.parse_control(pkt))
        self.assertEqual(items[0][0], 3)
        self.assertEqual(items[0][1].name, "X")


class MontageTests(unittest.TestCase):
    def test_sample_order_interleave(self):
        m = Montage([P.GroupDef(1, rate=4), P.GroupDef(2, rate=2),
                     P.ChannelInfo(0, group_id=1), P.ChannelInfo(1, group_id=2)])
        self.assertEqual(m.sample_order(), [(0, 0), (1, 0), (0, 1), (0, 2), (1, 1), (0, 3)])
        self.assertEqual(m.words_per_frame, 6)

    def test_slots(self):
        m = Montage([P.GroupDef(1, rate=16), P.ChannelInfo(40, kind=5, group_id=1),
                     P.ChannelInfo(41, kind=4, group_id=1), P.ChannelInfo(42, kind=6, group_id=1),
                     P.ChannelInfo(43, kind=5, group_id=1), P.ChannelInfo(44, group_id=9)])
        self.assertEqual([c.slot for c in m.channels], [35, 50, 59, 36, -1])

    def test_converters(self):
        conv = step([0x80, 0x84, 0xA0, 0xC0])
        self.assertEqual([conv(v) for v in (0x70, 0x83, 0x98, 0xB5, 0xFF)], [0, 1, 2, 3, 3])
        coeffs = polyfit([(0, 1.0), (10, 21.0), (20, 41.0)], 1)
        self.assertAlmostEqual(polynomial(coeffs)(5), 11.0, places=6)
        m = default_montage()
        self.assertEqual(m.converter(m.channel("SpO2"))(130), 0.0)
        self.assertEqual(m.converter(m.channel("Pulse"))(62), 62.0)
        self.assertAlmostEqual(m.converter(m.channel("C3"))(65536 // 2), 1.5e-3)


class DecoderTests(unittest.TestCase):
    def setUp(self):
        self.m = Montage([P.GroupDef(1, rate=40), P.GroupDef(2, rate=10),
                          P.ChannelInfo(1, group_id=1), P.ChannelInfo(2, group_id=2)])
        frames = [(c, {1: [c * 100 + k for k in range(40)], 2: [-(c * 10 + k) for k in range(10)]})
                  for c in range(50, 150)]
        self.words = encode_frames(self.m, frames)
        self.packets = [(self.words[i:i + 256], n) for n, i in enumerate(range(0, len(self.words) - 255, 256))]

    def feed(self, dec, packets):
        out = []
        for w, seq in packets:
            out += dec.feed_words(w, seq)
        return out

    def test_clean_stream(self):
        dec = FrameDecoder(self.m)
        frames = self.feed(dec, self.packets)
        self.assertGreater(len(frames), 20)
        counters = [f.counter for f in frames]
        self.assertEqual(counters, list(range(counters[0], counters[0] + len(counters))))
        f = frames[0]
        self.assertEqual(f.raw[1][:3], [f.counter * 100, f.counter * 100 + 1, f.counter * 100 + 2])
        self.assertEqual(f.raw[2][1], -(f.counter * 10 + 1))

    def test_small_gap_zero_fills_and_keeps_alignment(self):
        dec = FrameDecoder(self.m)
        pk = [p for p in self.packets if p[1] != 5]
        frames = self.feed(dec, pk)
        self.assertEqual(dec.lost_packets, 1)
        self.assertEqual(dec.resyncs, 0)
        self.assertTrue(any(f.filled for f in frames))
        last = frames[-1]
        self.assertEqual(last.raw[1][0], last.counter * 100)

    def test_duplicates_dropped(self):
        dec = FrameDecoder(self.m)
        pk = []
        for p in self.packets:
            pk += [p, p]
        frames = self.feed(dec, pk)
        self.assertEqual(len(frames), len(self.feed(FrameDecoder(self.m), self.packets)))
        self.assertGreater(dec.duplicates, 0)

    def test_large_gap_resyncs(self):
        dec = FrameDecoder(self.m)
        pk = self.packets[:3] + [(w, (s + 25) & 0xFFFF) for w, s in self.packets[3:]]
        frames = self.feed(dec, pk)
        self.assertEqual(dec.resyncs, 1)
        for f in frames:
            self.assertEqual(f.raw[1][5], f.counter * 100 + 5)


if __name__ == "__main__":
    unittest.main()
