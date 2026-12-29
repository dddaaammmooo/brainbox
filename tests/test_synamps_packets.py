"""Tests of the packets of the SynAmps driver."""

import math
import struct
import unittest

from acquisition.compumedics.synamps import packets as P
from acquisition.compumedics.synamps.constants import (EEPROM_IMAGE_SIZE, MASK_IMPEDANCE_ALL, RATE_CODES, AmpMode,
                                           ControlOp, Ioctl, decode_ctl_code, slot_name)


class IoctlTests(unittest.TestCase):
    """Requests to the Windows driver are correct."""

    def test_ioctl_function_indices_and_methods(self):
        """The control codes have the right functions and methods."""
        self.assertEqual(decode_ctl_code(Ioctl.GET_PIPE_INFO), (0x22, 0x800, 0, 0))
        self.assertEqual(decode_ctl_code(Ioctl.RESET_PIPE), (0x22, 0x80D, 1, 0))
        self.assertEqual(decode_ctl_code(Ioctl.ABORT_PIPE), (0x22, 0x80F, 1, 0))
        self.assertEqual(decode_ctl_code(Ioctl.BULK_READ), (0x22, 0x813, 2, 0))
        self.assertEqual(decode_ctl_code(Ioctl.BULK_WRITE), (0x22, 0x814, 1, 0))
        self.assertEqual(decode_ctl_code(Ioctl.VENDOR_OR_CLASS_REQUEST), (0x22, 0x816, 1, 0))
        self.assertEqual(decode_ctl_code(Ioctl.STREAM_START), (0x22, 0x823, 0, 0))
        self.assertEqual(decode_ctl_code(Ioctl.STREAM_READ), (0x22, 0x825, 2, 0))

    def test_vendor_request_struct(self):
        """A vendor request has the right bytes."""
        raw = P.pack_vendor_request(True, 0xAA)
        self.assertEqual(raw, bytes.fromhex("01020001aa000000efbe"))
        self.assertEqual(P.unpack_vendor_request(raw), (True, 0xAA, 0, 0xBEEF))
        self.assertEqual(P.pack_vendor_request(False, 0xA9)[0], 0)


class CommandTests(unittest.TestCase):
    """Commands have the right bytes."""

    def test_simple_commands(self):
        """Commands without settings have the right bytes."""
        self.assertEqual(P.cmd_control(ControlOp.START), bytes.fromhex("04000a00"))
        self.assertEqual(P.cmd_control(ControlOp.STOP), bytes.fromhex("04000300"))
        self.assertEqual(P.cmd_pre_setup(), bytes.fromhex("060a00000600"))
        self.assertEqual(P.cmd_flush_begin(), bytes.fromhex("060006000a00"))
        self.assertEqual(len(P.pad(P.cmd_control(3))), 512)

    def test_rate_codes(self):
        """Sampling rates have the right codes."""
        self.assertEqual(P.rate_code(1000), 0x77)
        self.assertEqual(P.rate_code(10000), 0x00)
        self.assertEqual(P.rate_code(20000), 0x80)
        self.assertEqual(P.rate_code(1234), 0x39)
        self.assertEqual(len({c & 0xFF for c in RATE_CODES.values()}), len(RATE_CODES))

    def test_setup_bytes_default(self):
        """The default setup has the right bytes."""
        s = P.AmpSetup(0, 70, rate=1000)
        pkt = P.encode_setup(s)
        expect = bytes.fromhex(
            "3a 00 06 00 0a 00 00 02 00 00 01 00 00 01 46 00 08 00 07 00 09 00 00"
            " 12 00 00 13 0a 00 14 ff 00 15 01 00 11 00 04"
            " 00 a4" + " 00" * 18)
        self.assertEqual(pkt, expect)
        self.assertEqual(s.hardware_rate, 10000)
        self.assertEqual(s.decimation, 10)
        self.assertEqual(s.words_per_point, 72)

    def test_setup_options(self):
        """Each option changes the right byte."""
        s = P.AmpSetup(3, 20, rate=20000, status_word=False, opt_24=1, opt_2ac=True, reg_43=1,
                       reg_47=0x0102, reg_4b=0x0304, excitation_volts=5.0)
        pkt = P.encode_setup(s)
        self.assertEqual(pkt[8], 0x80)
        self.assertEqual((pkt[11], pkt[14]), (3, 20))
        self.assertEqual((pkt[16], pkt[18], pkt[20], pkt[35]), (9, 6, 8, 0x10))
        self.assertEqual((pkt[24], pkt[27], pkt[30], pkt[33]), (0x03, 0x04, 0xFE, 0x02))
        self.assertEqual(pkt[38:40], bytes((104, 0xA4)))           # round(5.0 * 20.8)
        d = P.decode_setup(pkt)
        self.assertEqual((d.first_slot, d.end_slot, d.hardware_rate, d.status_word), (3, 20, 20000, False))
        self.assertEqual((d.reg_4b, d.reg_47, d.reg_43_set, d.opt_24, d.opt_2ac), (0x0304, 0x0102, True, True, True))
        self.assertEqual(d.words_per_point, 18)

    def test_setup_direct_rate_and_mask_modes(self):
        """Direct rates and mask modes are encoded."""
        s = P.AmpSetup(0, 8, rate=500, mode=AmpMode.DIRECT_RATE)
        self.assertEqual(P.encode_setup(s)[8], 0x6D)
        m = s.mask()
        self.assertEqual(m[1], 0xA4)
        self.assertEqual(m[2:], MASK_IMPEDANCE_ALL[2:])
        r = P.AmpSetup(0, 8, mode=AmpMode.DIRECT_RATE, reference_test=True).mask()
        self.assertEqual(r[:4], bytes((0, 0xA4, 0, 1)))
        with self.assertRaises(ValueError):
            P.AmpSetup(10, 10)
        self.assertFalse(P.is_setup(P.pad(P.cmd_control(3))))

    def test_masks_and_tone(self):
        """Masks and the impedance tone are encoded."""
        self.assertEqual(P.cmd_mask(bytes(20))[:2], b"\x16\x04")
        self.assertEqual(len(P.cmd_mask(bytes(20))), 0x16)
        self.assertEqual(P.impedance_mask(1, 1)[12:], b"\x55" * 8)
        self.assertEqual(P.impedance_mask(2, 3)[2], 0xAA)
        self.assertEqual(P.impedance_mask(2, 1), P.impedance_mask(2, 3))   # falls back to the mode's first group
        m = P.mask_slot_bit(bytes(20), 0, True)
        self.assertEqual(m[19], 0x02)
        m = P.mask_slot_bit(m, 5, True, low_bit=True)
        self.assertEqual(m[18], 0x04)
        self.assertEqual(P.mask_slot_bit(m, 0, False)[19], 0)
        self.assertEqual(P.impedance_tone_word(30.0), 2097)
        self.assertEqual(P.cmd_impedance_tone(), bytes.fromhex("0a000d08000e31000400"))

    def test_leds(self):
        """The LED command has the right bytes."""
        self.assertEqual(P.cmd_leds(), bytes.fromhex("0c0580") + bytes(9))
        self.assertEqual(P.cmd_leds(3, bytes(9), opt_24=1)[2], 0x10)
        b = P.led_bitmap(unipolar=[0, 63], bipolar_g3=[64], bipolar_g4=[65])
        self.assertEqual(b[8], 0x01)
        self.assertEqual(b[1], 0x80)
        self.assertEqual(b[0], 0x01 | 0x08)

    def test_headbox_page(self):
        """A page of the headbox is encoded."""
        pkt = P.cmd_headbox_page(0x1234, bytes(range(256)))
        self.assertEqual(pkt[:5], bytes.fromhex("0541123400"))
        self.assertEqual(len(pkt), 261)


class WaveformTests(unittest.TestCase):
    """The test waveform is correct."""

    def test_sine_scaling(self):
        """The sine has the right length and size."""
        w = P.test_waveform()
        self.assertEqual(len(w), 1024)
        self.assertEqual(w[0], 0x800)
        self.assertEqual(w[256], int(0.5 * 2047 * 0.9200000166893005) + 0x800)
        self.assertEqual(P.test_waveform(0, 2)[:2], [0x7FF, 0x7FF])
        self.assertEqual(P.test_waveform(0, 1)[300], (300 - 512) * -8 if 300 >= 512 else 0x800 - (300 * 8 - 0x800))

    def test_pack12_round_trip(self):
        """12-bit numbers survive packing."""
        w = P.test_waveform()
        packed = P.pack12(w)
        self.assertEqual(len(packed), 1536)
        self.assertEqual(P.unpack12(packed), w)
        self.assertEqual(P.pack12([0xABC, 0x123]), bytes((0xBC, 0x1A, 0x23)))

    def test_packets(self):
        """The waveform is split into the right packets."""
        pkts = P.waveform_packets()
        self.assertEqual(len(pkts), 14)
        self.assertEqual(pkts[0], bytes.fromhex("04000500"))
        self.assertEqual(pkts[-1], bytes.fromhex("04000300"))
        c = pkts[1]
        self.assertEqual(c[:4], bytes((0x81, 0x40, 0x0F, P.pack12(P.test_waveform())[0])))
        self.assertEqual(c[4], 0)
        self.assertEqual(b"".join(P.waveform_chunk_data(p) for p in pkts[1:13]), P.pack12(P.test_waveform()))


class EepromTests(unittest.TestCase):
    """The EEPROM is encoded correctly."""

    def test_layout(self):
        """The fields are in the right place."""
        img = P.EepromImage()
        img.description = P.Description(fw_rev="21", digital_pn="8548", digital_sn="1234")
        img.calibration[69] = P.CalEntry(1.5, 2.0, -3.0, 0.5)
        img.ac_gain, img.dc_gain, img.option = 2010.0, 10.0, 0xF1
        raw = img.pack()
        self.assertEqual(len(raw), EEPROM_IMAGE_SIZE)
        self.assertEqual(raw[0x0A:0x0C], b"21")
        self.assertEqual(raw[0x0A + 12:0x0A + 16], b"8548")
        self.assertEqual(struct.unpack_from("<4f", raw, 0x8A + 69 * 16), (1.5, 2.0, -3.0, 0.5))
        self.assertEqual(struct.unpack_from("<2f", raw, 0x4FA), (2010.0, 10.0))
        self.assertEqual(struct.unpack_from("<I", raw, 0x52A)[0], 0xF1)
        back = P.EepromImage.unpack(raw + bytes(0x40))
        self.assertEqual(back.pack(), raw)
        self.assertTrue(back.description.is_rt_board)
        self.assertEqual(back.description.serial_number, "1234")
        self.assertTrue(back.gains_plausible() and back.full_64)

    def test_write_image_header(self):
        """An image to be written gets a valid header."""
        img = P.EepromImage(header=b"XXXXXXXX", valid=0)
        raw = img.pack_for_write()
        self.assertEqual(raw[:8], bytes.fromhex("c06e0b0500000000"))
        self.assertEqual(raw[9], 1)
        with self.assertRaises(P.ProtocolError):
            P.EepromImage.unpack(bytes(100))


class StreamTests(unittest.TestCase):
    """The stream is decoded and scaled correctly."""

    def test_points_round_trip(self):
        """Samples survive encoding and decoding."""
        data = P.encode_point(1, [-5, 8388607], 0x00028001) + P.encode_point(2, [-8388608, 0], 0)
        pts = P.parse_points(data, 2, True)
        self.assertEqual(pts[0], P.Point(1, (-5, 8388607), 0x00028001))
        self.assertEqual(pts[1].samples, (-8388608, 0))
        st = P.StatusWord(pts[0].status)
        self.assertEqual((st.stimulus, st.response, st.button, st.deblock), (0x01, 0x80, 2, True))
        with self.assertRaises(P.ProtocolError):
            P.parse_points(data[:-4], 2, True)
        self.assertEqual(P.parse_points(P.encode_point(7, [1, 2, 3]), 3, False)[0].status, None)

    def test_counter_check(self):
        """A gap in the counter is an error."""
        chk = P.CounterCheck(2)
        chk.check([P.Point(1, ()), P.Point(2, ())])
        with self.assertRaises(P.SequenceError) as cm:
            chk.check([P.Point(4, ())])
        self.assertEqual((cm.exception.headbox, cm.exception.expected, cm.exception.received), (2, 3, 4))

    def test_scaling(self):
        """Counts are calibrated and scaled correctly."""
        self.assertEqual(P.calibrate(-7, 0.5, 1.0), -7)        # trunc toward zero, like _ftol
        self.assertEqual(P.calibrate(100, 10.0, 1.5), 135)
        img = P.EepromImage(dc_gain=10.0, ac_gain=2000.0)
        self.assertAlmostEqual(P.headbox_resolution_uv(img, False), 0.02980232, places=7)
        self.assertAlmostEqual(P.headbox_resolution_uv(img, True), 0.2980232238769531 / 2000.0)
        off, gain = P.slot_coefficients(img, 68, False)
        self.assertEqual(off, 0.0)
        self.assertAlmostEqual(gain * P.headbox_resolution_uv(img, False), 0.2980232 / 0.286, places=5)
        self.assertEqual(P.split_channel(145), (2, 5))
        self.assertEqual(slot_name(64), "BP 1")
        self.assertEqual(slot_name(5, 1), "70")

    def test_impedance_formula(self):
        """A known signal gives the expected impedance."""
        fs, res = 10000, 0.0298
        for rt, (k, c) in ((False, (1.86e6, 10.0)), (True, (3.9e6, 1.0))):
            z = 12.0
            peak = (z + c) * k / 1e4 / 2 / res
            xs = [peak * math.sin(2 * math.pi * 30 * n / fs) for n in range(1000)]
            self.assertAlmostEqual(P.impedance_kohm(xs, fs, res, rt), z, places=3)
        self.assertEqual(P.impedance_kohm([0] * 100, fs, res), 0.0)


if __name__ == "__main__":
    unittest.main()
