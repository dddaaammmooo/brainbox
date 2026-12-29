"""Tests of the messages and the stream decoder of the Neuvo driver."""

import random
import struct
import unittest

from acquisition.compumedics.neuvo import packets as P
from acquisition.compumedics.neuvo.constants import (AUX_SIZE, BEACON_SIZE, CHANNELS, CHANNELS_BY_NAME, DESCRIPTIONS_SIZE,
                                         INFO_SIZE, TOTAL_CHANNELS, BeaconCommand, Command, Message,
                                         OptionFlags, OxStatus)
from acquisition.compumedics.neuvo.stream import SampleDecoder, SequenceError, StreamParser


class CommandTests(unittest.TestCase):
    """Commands have the right bytes."""

    def test_header_is_type_then_word_count(self):
        """The header holds the type and the number of words."""
        self.assertEqual(P.cmd_acquire(True).hex(), "02000000" "01000000" "01000000")
        self.assertEqual(P.cmd_get_descriptions().hex(), "08000000" "01000000" "00000000")
        self.assertEqual(len(P.cmd_photic_params(10, 3)), 16)           # 8 + 8
        self.assertEqual(len(P.cmd_impedance_leds(0, 8, bytes(9))), 8 + 0x2C)

    def test_parse_command_roundtrip(self):
        """Commands survive encoding and decoding."""
        for pkt, cmd in ((P.cmd_impedance(True), Command.IMPEDANCE), (P.cmd_time_sync(1234), Command.TIME_SYNC),
                         (P.cmd_photic_params(7, 2), Command.PHOTIC_PARAMS)):
            c, words = P.parse_command(pkt)
            self.assertEqual(c, cmd)
            self.assertEqual(P.build_command(c, *words), pkt)

    def test_start_command_selection_by_revision(self):
        """The start command depends on the firmware revision."""
        self.assertEqual(P.parse_command(P.start_stop_command(True, 5000, 1.0))[0], Command.ACQUIRE)
        self.assertEqual(P.parse_command(P.start_stop_command(True, 5000, 2.0)), (Command.ACQUIRE_AT_RATE, (5000,)))
        self.assertEqual(P.parse_command(P.start_stop_command(False, 5000, 2.0)), (Command.ACQUIRE_AT_RATE, (0,)))
        self.assertEqual(P.parse_command(P.start_stop_command(True, 10000, 3.09)), (Command.ACQUIRE, (1,)))

    def test_master_rate(self):
        """The master rate suits all requested rates."""
        self.assertEqual(P.choose_master_rate([1000, 250]), 5000)
        self.assertEqual(P.choose_master_rate([2000]), 10000)     # 5000, 7000, 9000 fail -> give up
        self.assertEqual(P.choose_master_rate([1000], compressed=True), 10000)


class StructTests(unittest.TestCase):
    """Descriptions, auxiliary data, and beacons are decoded correctly."""

    def test_info_roundtrip_and_size(self):
        """The stream description survives encoding and has the right size."""
        info = P.DeviceInfo(2, 2.98e-7, 2 * 20 * 72, 7, 20)
        info.gains[1][5] = 1.25
        info.offsets[0][69] = -3.5
        raw = info.encode()
        self.assertEqual(len(raw), INFO_SIZE)
        back = P.parse_info(raw)
        self.assertEqual((back.n_amplifiers, back.words_per_packet, back.unknown_0c, back.samples_per_packet),
                         (2, 2880, 7, 20))
        self.assertAlmostEqual(back.gains[1][5], 1.25)
        self.assertAlmostEqual(back.offsets[0][69], -3.5)
        self.assertEqual(P.parse_short_info(P.encode_short_info(info)).words_per_packet, 2880)

    def test_descriptions_roundtrip(self):
        """Amplifier descriptions survive encoding and decoding."""
        d = P.AmplifierDescription("12", "8540", "1234", "A", "8548", "D001", "B", "8542", "L001", "C", 2.0, 4.0)
        raw = P.encode_descriptions([d])
        self.assertEqual(len(raw), DESCRIPTIONS_SIZE)
        back = P.parse_descriptions(raw)
        self.assertEqual(back[0], d)
        self.assertFalse(back[1].present)
        self.assertTrue(back[0].new_digital_board)
        self.assertAlmostEqual(back[0].volts_per_bit, 0.2980232238769531 / 4.0 / 1e6)
        # field offsets: DBPN at +0x20, DCGain at +0x58
        self.assertEqual(raw[0x20:0x28].decode("utf-16le"), "8548")
        self.assertEqual(struct.unpack_from("<f", raw, 0x58)[0], 4.0)

    def test_time_sync(self):
        """A time reply survives encoding and decoding."""
        r = P.TimeSyncReply(1, 2, 3 << 40)
        self.assertEqual(P.parse_time_sync(r.encode()), r)

    def test_aux_decoding(self):
        """Auxiliary records are assigned to their channels."""
        payload = P.build_aux([[P.oximeter_record(0xF0, 62, 97), (0x01, bytes([1, 2, 3, 4])),
                                (0x82, bytes([0x34, 0x12, 0x78, 0x56]))]] * 5)
        self.assertEqual(len(payload), AUX_SIZE)
        rows = P.parse_aux(payload, 10)
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[3][25:28], [OxStatus.GOOD, 62, 97])
        self.assertEqual(rows[3][1:5], [1, 2, 3, 4])
        self.assertEqual(rows[3][17:19], [0x1234, 0x5678])
        bad = P.parse_aux(P.build_aux([[P.oximeter_record(0x08, 600, 200)]] * 5), 5)
        self.assertEqual(bad[0][25:28], [OxStatus.POOR, 0, 0])

    def test_beacon_and_requests(self):
        """Beacons and configuration requests have the right content."""
        b = P.Beacon(0, 0, 4242, 1, "10.1.2.3", "255.255.0.0", "10.1.0.1", "Neuvo Lab 2", 0x12345, 0x110, 0)
        raw = b.encode()
        self.assertEqual(len(raw), BEACON_SIZE)
        back = P.parse_beacon(raw, ("10.1.2.3", 5813))
        self.assertEqual((back.serial, back.ip, back.netmask, back.gateway, back.name, back.dhcp),
                         (4242, "10.1.2.3", "255.255.0.0", "10.1.0.1", "Neuvo Lab 2", 1))
        self.assertEqual(back.option_flags, OptionFlags.PIN_ENABLED)
        self.assertEqual(back.pin, 0x2345)
        # IPs are inet_addr values: bytes on the wire in dotted order
        self.assertEqual(raw[0x10:0x14], bytes([10, 1, 2, 3]))
        req = P.parse_beacon(P.build_network_request(back, ip="10.1.2.9", dhcp=False))
        self.assertEqual((req.command, req.ip, req.dhcp, req.options), (BeaconCommand.SET_NETWORK, "10.1.2.9", 0, 0))
        req = P.parse_beacon(P.build_network_request(back, new_serial=99))
        self.assertEqual((req.command, req.options, req.serial), (BeaconCommand.SET_NETWORK_AND_SERIAL, 99, 4242))
        opt = P.build_options_request(back, OptionFlags.SERVICE_LOGGING | OptionFlags.PIN_ENABLED, 1234)
        self.assertEqual(struct.unpack_from("<III", opt, 0)[0], BeaconCommand.SET_OPTIONS)
        self.assertEqual(struct.unpack_from("<I", opt, 0x0C)[0], 1234)
        self.assertEqual(struct.unpack_from("<I", opt, 0x10)[0], 0x50000)


class DataTests(unittest.TestCase):
    """Sample data is decoded correctly."""

    def _random_packet(self, n_amp, ns, smooth=True):
        """Return random samples and status words."""
        rnd = random.Random(n_amp * 100 + ns)
        raw, status = [], []
        for a in range(n_amp):
            v = [rnd.randint(-10 ** 6, 10 ** 6) for _ in range(70)]
            amp = []
            for s in range(ns):
                v = [x + (rnd.randint(-300, 300) if smooth or rnd.random() < 0.8 else rnd.randint(-2 ** 31, 2 ** 31 - 1) - x)
                     for x in v]
                v = [((x + 2 ** 31) % 2 ** 32) - 2 ** 31 for x in v]
                amp.append(v)
            raw.append(amp)
            status.append([rnd.randint(0, 0xFFFFFF) for _ in range(ns)])
        return raw, status

    def test_compressed_roundtrip_with_escapes(self):
        """Compressed data survives, also with large steps."""
        for smooth in (True, False):
            raw, status = self._random_packet(2, 9, smooth)
            blob = P.encode_compressed(777, raw, status)
            pkt = P.decode_compressed(blob, 2, 9)
            self.assertEqual(pkt.counter, 777)
            self.assertEqual(pkt.raw, raw)
            self.assertEqual(pkt.status, status)
            self.assertEqual(pkt.counters[1][8], 785)

    def test_compressed_layout_by_hand(self):
        """Compressed data has the layout of an example made by hand."""
        # one amp, 2 samples: counter, then per value u32 first + int16 delta (prev - next)
        raw = [[[100] * 70, [90] * 70]]
        status = [[0x00FF01, 0x00FF00]]
        blob = P.encode_compressed(5, raw, status)
        self.assertEqual(len(blob), 4 + 71 * 6)
        self.assertEqual(struct.unpack_from("<Ih", blob, 4), (100, 10))
        escaped = P.encode_compressed(5, [[[0] * 70, [100000] * 70]], [[0, 0]])
        self.assertEqual(struct.unpack_from("<ihi", escaped, 4), (0, -0x8000, 100000))

    def test_raw_roundtrip(self):
        """Uncompressed data survives encoding and decoding."""
        raw, status = self._random_packet(3, 4)
        blob = P.encode_raw(10, raw, status)
        self.assertEqual(len(blob), 3 * 4 * 72 * 4)
        pkt = P.decode_raw(blob, 3, 4)
        self.assertEqual(pkt.raw, raw)
        self.assertEqual(pkt.status, status)
        self.assertEqual(pkt.counters[2], [10, 11, 12, 13])
        # word layout [amp][sample][72]: channel 0 of amp 1 sample 2 at word (1*4+2)*72+1
        self.assertEqual(struct.unpack_from("<i", blob, ((1 * 4 + 2) * 72 + 1) * 4)[0], raw[1][2][0])

    def test_status_helpers(self):
        """Trigger, inputs, and buttons are read from the status word."""
        st = 0x02FE05      # button 2, input 1 active (inverted byte 0xFE), trigger 5
        self.assertEqual(P.status_trigger(st), 5)
        self.assertEqual(P.status_inputs(st), 1)
        self.assertEqual(P.status_button(st), 2)
        self.assertEqual(P.trigger_word(st), 0x0105)

    def test_impedance_formula_and_mask(self):
        """Impedances and the LED mask are calculated correctly."""
        self.assertEqual(P.impedance_kohm(100.0), 0.0)                    # clamped
        self.assertAlmostEqual(P.impedance_kohm(2500.0), (5.025e6 / 1.9975e6 + 0.4) * 1.1, places=6)
        m = P.impedance_led_mask([0, 9, 63, 64, 67])
        self.assertEqual(m[8], 0x01)
        self.assertEqual(m[7], 0x02)
        self.assertEqual(m[1], 0x80)
        self.assertEqual(m[0], 0x01 | 0x40)
        self.assertEqual(P.threshold_code(2), 0x08)


class StreamTests(unittest.TestCase):
    """Messages are found and decoded in the stream."""

    def test_parser_handles_fragments(self):
        """The size of the received chunks does not matter."""
        info = P.DeviceInfo(1, 3e-7, 72 * 4, 0, 4)
        raw = [[[s * 10 + c for c in range(70)] for s in range(4)]]
        status = [[0xFF00] * 4]
        stream = (P.build_message(Message.INFO, info.encode())
                  + P.build_message(Message.DATA, P.encode_raw(1, raw, status), length=1234)
                  + P.build_message(Message.AUX, bytes(AUX_SIZE)))
        p = StreamParser(compressed=False)
        msgs = []
        for i in range(0, len(stream), 7):
            msgs += p.feed(stream[i:i + 7])
        self.assertEqual([m.type for m in msgs], [Message.INFO, Message.DATA, Message.AUX])
        self.assertEqual(p.words_per_packet, 288)
        self.assertEqual(p.pending, 0)

    def test_parser_rejects_unknown_type(self):
        """An unknown message type is an error."""
        with self.assertRaises(P.ProtocolError):
            StreamParser(True).feed(P.pack_header(5, 0))

    def test_decoder_calibration_sequence_and_channel_map(self):
        """Samples are calibrated, checked for gaps, and assigned to channels."""
        info = P.DeviceInfo(1, 1e-6, 0, 0, 2)
        info.gains[0][3] = 2.0
        info.offsets[0][3] = 10.0
        dec = SampleDecoder(info, compressed=True)
        raw = [[[0] * 70, [0] * 70]]
        raw[0][1][3] = 15
        status = [[0xFF01, 0xFF00]]
        samples = dec.decode(P.encode_compressed(1, raw, status))
        self.assertEqual(samples[1].value(3), 10)               # (15 - 10) * 2
        self.assertAlmostEqual(samples[1].volts(3), 10e-6)
        self.assertEqual(samples[0].value(CHANNELS_BY_NAME["Trigger"].id), 1)
        self.assertEqual(len(samples[0].values), 70 + 28)
        dec.decode(P.encode_compressed(3, raw, status))         # expected 3
        with self.assertRaises(SequenceError):
            dec.decode(P.encode_compressed(9, raw, status))
        dec.decode(P.encode_compressed(1, raw, status))         # restart accepted

    def test_channel_table(self):
        """The channel table is complete."""
        self.assertEqual(len(CHANNELS), TOTAL_CHANNELS)
        self.assertEqual(CHANNELS[64].name, "BP 1")
        self.assertEqual(CHANNELS[70].name, "65")
        self.assertEqual(CHANNELS[279].name, "HL 8")
        self.assertEqual(CHANNELS[280].name, "Trigger")
        self.assertEqual(CHANNELS[297].name, "External Pressure 1")
        self.assertEqual(CHANNELS[307].name, "SpO2")


if __name__ == "__main__":
    unittest.main()
