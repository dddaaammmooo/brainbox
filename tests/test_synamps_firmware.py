"""Tests of finding and loading the SynAmps firmware."""

import os
import random
import struct
import unittest

from acquisition.compumedics.synamps import firmware as F
from acquisition.compumedics.synamps.constants import (ANCHOR_LOAD_EXTERNAL, ANCHOR_LOAD_INTERNAL, CPUCS_FX, CPUCS_FX2,
                                           PIPE_ENDPOINTS, SYN2LDR_LOADER_OFFSET, SYN2LDR_MAIN_OFFSET)

# Path to a vendor firmware-loader file; the real-file tests are skipped unless set.
LOADER_FILE = os.environ.get("SYNAMPS_LOADER_FILE", "")


def inno_encode(data: bytes) -> bytes:
    """Forward Inno Setup CALL/JMP transform, for round-trip tests."""
    b = bytearray(data)
    i, n = 0, len(b)
    while i < n - 4:
        if b[i] in (0xE8, 0xE9):
            i += 1
            if b[i + 3] in (0x00, 0xFF):
                rel = b[i] | b[i + 1] << 8 | b[i + 2] << 16
                if rel & 0x800000:
                    b[i + 3] ^= 0xFF
                enc = (rel + ((i + 4) & 0xFFFFFF)) & 0xFFFFFF
                b[i], b[i + 1], b[i + 2] = enc & 0xFF, (enc >> 8) & 0xFF, enc >> 16
            i += 4
        else:
            i += 1
    return bytes(b)


def records_blob(records, end=True):
    """Encode firmware records, with an end record if wanted."""
    out = b""
    for addr, payload in records:
        out += struct.pack("<BBHB", len(payload), 0, addr, 0) + payload.ljust(16, b"\0") + b"\0"
    if end:
        out += struct.pack("<BBHB", 0, 0, 0, 1) + bytes(17)
    return out


def chunked(image: bytes, base: int = 0):
    """Split an image into records of 16 bytes."""
    return [(base + k, image[k:k + 16]) for k in range(0, len(image), 16)]


FAKE_DESCRIPTORS = (bytes.fromhex("12010002000000406e0b0600000001020001")
                    + bytes.fromhex("09022e00010100a032 090400000 4ff000000".replace(" ", ""))
                    + bytes.fromhex("07050102400000 07050202000200 07058102400000 07058602000200".replace(" ", ""))
                    + bytes.fromhex("0403 0904") + b"\x0a\x03" + "TEST".encode("utf-16-le"))


class FilterTests(unittest.TestCase):
    """The filter of the installer is reversed."""

    def test_round_trip(self):
        """Filtering and reversing gives the original data."""
        rnd = random.Random(1)
        data = bytearray(rnd.randrange(256) for _ in range(4096))
        for k in range(0, 4000, 37):
            data[k] = 0xE8
            data[k + 4] = rnd.choice((0x00, 0xFF))
        data = bytes(data)
        self.assertNotEqual(inno_encode(data), data)
        self.assertEqual(F.decode_inno_call_filter(inno_encode(data)), data)

    def test_non_pe_is_left_alone(self):
        """Data that is not a program is not changed."""
        blob = b"\xe8\x10\x00\x00\x00" * 4
        self.assertIs(F.normalise_driver(blob), blob)


class ExtractTests(unittest.TestCase):
    """Firmware is found inside a driver file."""

    def synthetic(self):
        """Return an artificial driver file and its two programs."""
        main_img = bytearray(0x400)
        main_img[0x90:0x90 + len(FAKE_DESCRIPTORS)] = FAKE_DESCRIPTORS
        main = chunked(bytes(main_img)) + [(0x2000, b"\xaa\xbb")]        # one external record
        loader = chunked(bytes(range(256)))
        blob = bytes(0x100) + records_blob(loader) + b"\0\0" + records_blob(main) + bytes(64)
        return blob, loader, main

    def test_extract_and_descriptors(self):
        """Both programs and the USB descriptors are found."""
        blob, loader, main = self.synthetic()
        fw = F.extract_firmware(blob)
        self.assertEqual(fw.loader_offset, 0x100)
        self.assertEqual(len(fw.loader), len(loader))
        self.assertEqual(len(fw.main), len(main))
        d = fw.descriptors
        self.assertEqual((d.vendor_id, d.product_id, d.bcd_usb), (0x0B6E, 0x0006, 0x0200))
        self.assertEqual([e.address for e in d.endpoints], list(PIPE_ENDPOINTS))
        self.assertEqual([e.max_packet for e in d.endpoints], [64, 512, 64, 512])
        self.assertIn("TEST", d.strings)

    def test_rejects_other_files(self):
        """A file without firmware is an error."""
        with self.assertRaises(F.FirmwareError):
            F.extract_firmware(bytes(1000))
        with self.assertRaises(F.FirmwareError):
            F.parse_records(bytes(50), 0)

    def test_load_sequence(self):
        """Loading sends the programs in the right order."""
        blob, loader, main = self.synthetic()
        fw = F.extract_firmware(blob)
        log = []
        F.load(lambda bm, req, val, idx, data: log.append((bm, req, val, idx, bytes(data))) or len(data), fw)
        self.assertTrue(all(e[0] == 0x40 and e[3] == 0 for e in log))
        resets = [(i, e[4][0]) for i, e in enumerate(log) if e[2] in (CPUCS_FX, CPUCS_FX2) and e[1] == ANCHOR_LOAD_INTERNAL]
        self.assertEqual(log[0][:3], (0x40, ANCHOR_LOAD_INTERNAL, CPUCS_FX))
        self.assertEqual(log[1][:3], (0x40, ANCHOR_LOAD_INTERNAL, CPUCS_FX2))
        self.assertEqual([v for _, v in resets], [1, 1, 1, 1, 0, 0, 1, 1, 1, 1, 0, 0])
        ext = [i for i, e in enumerate(log) if e[1] == ANCHOR_LOAD_EXTERNAL]
        self.assertEqual(len(ext), 1)
        self.assertEqual(log[ext[0]][2:], (0x2000, 0, b"\xaa\xbb"))
        # the external record goes out while the loader runs, before the main image's reset hold
        self.assertLess(resets[5][0], ext[0])
        self.assertLess(ext[0], resets[6][0])
        internal = [e for e in log if e[1] == ANCHOR_LOAD_INTERNAL and e[2] not in (CPUCS_FX, CPUCS_FX2)]
        self.assertEqual(len(internal), len(loader) + len(main) - 1)


@unittest.skipUnless(LOADER_FILE and os.path.exists(LOADER_FILE), "set SYNAMPS_LOADER_FILE to run")
class VendorLoaderFileTests(unittest.TestCase):
    """The firmware is found in the vendor's file, if there is one."""

    def test_vendor_loader_file(self):
        """The vendor's file contains usable firmware."""
        fw = F.load_driver_file(LOADER_FILE)
        self.assertTrue(fw.inno_filtered)                      # this copy came from the installer
        self.assertEqual((fw.main_offset, fw.loader_offset), (SYN2LDR_MAIN_OFFSET, SYN2LDR_LOADER_OFFSET))
        self.assertEqual((len(fw.main), len(fw.loader)), (432, 59))
        self.assertTrue(all(a <= 0x1B3F for a, _t, _p in fw.main + fw.loader))
        d = fw.descriptors
        self.assertEqual((d.vendor_id, d.product_id), (0x0B6E, 0x0006))
        self.assertEqual([e.address for e in d.endpoints], list(PIPE_ENDPOINTS))
        self.assertEqual([e.max_packet for e in d.endpoints], [64, 512, 64, 512])
        self.assertEqual(d.configurations[1], [[]])            # full-speed config: no endpoints
        self.assertEqual(d.strings[:2], ["SYNAMPS2 v01.00.01", "SYNAMPS2 HEADBOX"])
        # the filtered and the normalised file must give the same answer
        with open(LOADER_FILE, "rb") as f:
            norm = F.normalise_driver(f.read())
        self.assertIs(F.normalise_driver(norm), norm)


if __name__ == "__main__":
    unittest.main()
