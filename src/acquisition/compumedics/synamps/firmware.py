"""FX2 firmware loading for SynAmps (no firmware bytes shipped).

A SynAmps headbox enumerates first as ``0B6E:0005`` (FX2 without firmware). The host
downloads two EZ-USB ``INTEL_HEX_RECORD`` arrays - a small RAM loader and the main
firmware - and the device re-enumerates as ``0B6E:0006``.

Both arrays are read at run time from the vendor's firmware-loader driver file
(``Syn2ldr.sys``) that the user supplies; nothing from it is stored in this package.
Record layout (22 bytes): ``u8 length, u8 0, u16 address, u8 type, u8 data[16], u8 0``;
an array ends with a type-1 record.

Load sequence:

    reset(1)  download(loader)  reset(0)  download(main)  reset(1)  reset(0)

``reset(v)`` writes one byte *v* with vendor request 0xA0 to 0x7F92 (FX CPUCS) and
then to 0xE600 (FX2 CPUCS). ``download(img)`` sends records above 0x1B3F with request
0xA3 (external RAM, needs the loader running), holds the CPU in reset, then sends
records <= 0x1B3F with request 0xA0. All requests use bmRequestType 0x40, wIndex 0.
"""

import logging
import struct
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .constants import (ANCHOR_LOAD_EXTERNAL, ANCHOR_LOAD_INTERNAL, BM_VENDOR_OUT, CPUCS_FX, CPUCS_FX2,
                        MAX_INTERNAL_ADDRESS, RECORD_SIZE, SYNAMPS_VID, PID_LOADER, PID_RUNNING)

log = logging.getLogger(__name__)

Record = Tuple[int, int, bytes]          # (address, type, data)
ControlWrite = Callable[[int, int, int, int, bytes], int]   # (bmRequestType, bRequest, wValue, wIndex, data)


class FirmwareError(ValueError):
    """The file does not contain usable firmware."""
    pass


# --- Inno Setup call filter -------------------------------------------------------------

def decode_inno_call_filter(data: bytes) -> bytes:
    """Undo Inno Setup's E8/E9 CALL/JMP address transform (5.3.9+ variant).

    Copies extracted directly from the vendor installer may still carry it; the copy
    Windows installs (``drivers\\Syn2ldr.sys``) does not. The transform also
    rewrites bytes inside the firmware records, so it must be undone first."""
    b = bytearray(data)
    i, n = 0, len(b)
    while i < n - 4:
        if b[i] in (0xE8, 0xE9):
            i += 1
            if b[i + 3] in (0x00, 0xFF):
                rel = ((b[i] | b[i + 1] << 8 | b[i + 2] << 16) - ((i + 4) & 0xFFFFFF)) & 0xFFFFFF
                b[i], b[i + 1], b[i + 2] = rel & 0xFF, (rel >> 8) & 0xFF, rel >> 16
                if rel & 0x800000:
                    b[i + 3] ^= 0xFF
            i += 4
        else:
            i += 1
    return bytes(b)


def _pe_text(data: bytes) -> Optional[Tuple[int, int, int]]:
    """(raw_offset, raw_size, rva) of the first code section, or None if not a PE."""
    if len(data) < 0x40 or data[:2] != b"MZ":
        return None
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        return None
    nsec, optsz = struct.unpack_from("<H", data, pe + 6)[0], struct.unpack_from("<H", data, pe + 20)[0]
    for k in range(nsec):
        _n, vsize, rva, rsize, raw, *_r, chars = struct.unpack_from("<8sIIIIIIHHI", data, pe + 24 + optsz + 40 * k)
        if chars & 0x20:
            return raw, min(vsize, rsize), rva
    return None


def _plausible_calls(data: bytes) -> int:
    """Count the calls whose targets lie inside the program code."""
    t = _pe_text(data)
    if t is None:
        return 0
    raw, size, rva = t
    good = 0
    for i in range(raw, raw + size - 5):
        if data[i] == 0xE8:
            target = rva + (i - raw) + 5 + struct.unpack_from("<i", data, i + 1)[0]
            good += rva <= target < rva + size
    return good


def normalise_driver(data: bytes) -> bytes:
    """Return the driver image with the Inno call filter removed if it was present
    (picks whichever version has more CALLs landing inside .text)."""
    dec = decode_inno_call_filter(data)
    return dec if _plausible_calls(dec) > _plausible_calls(data) else data


# --- record arrays ---------------------------------------------------------------------------

def _record_at(data: bytes, off: int) -> Optional[Tuple[int, int, int, bytes]]:
    """Decode the firmware record at a position, or return ``None``."""
    if off + RECORD_SIZE > len(data):
        return None
    ln, pad, addr, typ = struct.unpack_from("<BBHB", data, off)
    if pad or data[off + 21] or ln > 16 or typ not in (0, 1) or (typ == 0 and ln == 0):
        return None
    if any(data[off + 5 + ln:off + 21]):
        return None
    return ln, addr, typ, bytes(data[off + 5:off + 5 + ln])


def parse_records(data: bytes, offset: int) -> List[Record]:
    """Decode the records from a position up to the end record."""
    out: List[Record] = []
    off = offset
    while True:
        r = _record_at(data, off)
        if r is None:
            raise FirmwareError(f"invalid INTEL_HEX_RECORD at 0x{off:X}")
        ln, addr, typ, payload = r
        if typ == 1:
            return out
        out.append((addr, typ, payload))
        off += RECORD_SIZE


def find_record_arrays(data: bytes, min_records: int = 8) -> List[Tuple[int, List[Record]]]:
    """Scan for runs of valid records terminated by a type-1 record."""
    found = []
    off = 0
    while off + RECORD_SIZE <= len(data):
        r = _record_at(data, off)
        if r is None or r[2] != 0:
            off += 1
            continue
        try:
            recs = parse_records(data, off)
        except FirmwareError:
            off += 1
            continue
        if len(recs) >= min_records:
            found.append((off, recs))
            off += (len(recs) + 1) * RECORD_SIZE
        else:
            off += 1
    return found


def image_of(records: List[Record]) -> bytes:
    """Return the memory that the records describe."""
    mem: Dict[int, int] = {}
    for addr, _t, payload in records:
        for i, b in enumerate(payload):
            mem[addr + i] = b
    if not mem:
        return b""
    img = bytearray(max(mem) + 1)
    for a, b in mem.items():
        img[a] = b
    return bytes(img)


# --- USB descriptors inside the 8051 image ----------------------------------------------------

@dataclass
class Endpoint:
    """One USB endpoint."""
    address: int
    attributes: int
    max_packet: int

    @property
    def is_in(self) -> bool:
        """Whether the endpoint sends to the host."""
        return bool(self.address & 0x80)


@dataclass
class FirmwareDescriptors:
    """USB descriptors inside the firmware."""
    vendor_id: int
    product_id: int
    bcd_usb: int
    configurations: List[List[List[Endpoint]]]   # [config][interface][endpoint]
    strings: List[str]

    @property
    def endpoints(self) -> List[Endpoint]:
        """Endpoints of the first configuration with any, in descriptor (= pipe index) order."""
        for cfg in self.configurations:
            for intf in cfg:
                if intf:
                    return intf
        return []


def parse_descriptors(image: bytes) -> FirmwareDescriptors:
    """Find the USB descriptors in a memory image."""
    dev = None
    for i in range(len(image) - 18):
        if image[i] == 0x12 and image[i + 1] == 0x01 and image[i + 3] in (1, 2) and image[i + 7] in (8, 16, 32, 64):
            dev = i
            break
    if dev is None:
        raise FirmwareError("no USB device descriptor in firmware image")
    bcd, vid, pid = struct.unpack_from("<H", image, dev + 2)[0], *struct.unpack_from("<HH", image, dev + 8)
    configs = []
    i = dev + 18
    while i < len(image) - 9:
        if image[i] == 9 and image[i + 1] in (2, 7):
            total = struct.unpack_from("<H", image, i + 2)[0]
            if 9 <= total <= 512 and i + total <= len(image) and image[i + 9] == 9 and image[i + 10] == 4:
                cfg, j = [], i + 9
                while j < i + total:
                    ln, kind = image[j], image[j + 1]
                    if ln == 0:
                        break
                    if kind == 4:
                        cfg.append([])
                    elif kind == 5 and cfg:
                        cfg[-1].append(Endpoint(image[j + 2], image[j + 3], struct.unpack_from("<H", image, j + 4)[0]))
                    j += ln
                configs.append(cfg)
                i += total
                continue
        i += 1
    strings = []
    i = dev
    while i < len(image) - 2:
        ln = image[i]
        if image[i + 1] == 3 and 4 <= ln <= 128 and ln % 2 == 0 and i + ln <= len(image):
            raw = image[i + 2:i + ln]
            if all(32 <= raw[k] < 127 and raw[k + 1] == 0 for k in range(0, len(raw), 2)):
                strings.append(raw.decode("utf-16-le"))
                i += ln
                continue
        i += 1
    return FirmwareDescriptors(vid, pid, bcd, configs, strings)


# --- extraction from the loader file ---------------------------------------------------------------

@dataclass
class SynAmpsFirmware:
    """The two programs that a headbox needs."""
    loader: List[Record]
    main: List[Record]
    loader_offset: int
    main_offset: int
    inno_filtered: bool

    @property
    def descriptors(self) -> FirmwareDescriptors:
        """USB descriptors of the main program."""
        return parse_descriptors(image_of(self.main))


def extract_firmware(driver: bytes) -> SynAmpsFirmware:
    """Find the two record arrays in a Syn2ldr.sys image. The main image is the one
    holding a 0B6E:0006 device descriptor; the other is the RAM loader."""
    norm = normalise_driver(driver)
    arrays = find_record_arrays(norm)
    main = loader = None
    for off, recs in arrays:
        try:
            d = parse_descriptors(image_of(recs))
        except FirmwareError:
            d = None
        if d and d.vendor_id == SYNAMPS_VID and d.product_id == PID_RUNNING and main is None:
            main = (off, recs)
        elif loader is None:
            loader = (off, recs)
    if main is None:
        raise FirmwareError("no SynAmps (0B6E:0006) firmware image found; is this Syn2ldr.sys?")
    if loader is None:
        raise FirmwareError("loader record array not found")
    return SynAmpsFirmware(loader[1], main[1], loader[0], main[0], norm is not driver)


def load_driver_file(path: str) -> SynAmpsFirmware:
    """Read the firmware from a driver file of the vendor."""
    with open(path, "rb") as f:
        return extract_firmware(f.read())


# --- download -------------------------------------------------------------------------------------

def reset_cpu(ctrl: ControlWrite, hold: bool) -> None:
    """CPUCS byte to the FX address then the FX2 address."""
    v = bytes([1 if hold else 0])
    for addr in (CPUCS_FX, CPUCS_FX2):
        ctrl(BM_VENDOR_OUT, ANCHOR_LOAD_INTERNAL, addr, 0, v)


def download(ctrl: ControlWrite, records: List[Record]) -> None:
    """External records (0xA3), hold reset, internal records (0xA0)."""
    for addr, _t, payload in records:
        if addr > MAX_INTERNAL_ADDRESS:
            ctrl(BM_VENDOR_OUT, ANCHOR_LOAD_EXTERNAL, addr, 0, payload)
    reset_cpu(ctrl, True)
    for addr, _t, payload in records:
        if addr <= MAX_INTERNAL_ADDRESS:
            ctrl(BM_VENDOR_OUT, ANCHOR_LOAD_INTERNAL, addr, 0, payload)


def load(ctrl: ControlWrite, fw: SynAmpsFirmware) -> None:
    """Full load sequence: loader, then main firmware."""
    reset_cpu(ctrl, True)
    download(ctrl, fw.loader)
    reset_cpu(ctrl, False)
    download(ctrl, fw.main)
    reset_cpu(ctrl, True)
    reset_cpu(ctrl, False)


def load_usb(fw: SynAmpsFirmware, bus: Optional[int] = None, address: Optional[int] = None,
             wait_s: float = 10.0) -> int:
    """Program every (or one) 0B6E:0005 device with pyusb and wait for 0B6E:0006.
    Returns the number of devices programmed."""
    from .transport import _usb
    usb = _usb()
    devs = [d for d in usb.core.find(find_all=True, idVendor=SYNAMPS_VID, idProduct=PID_LOADER)
            if bus is None or (d.bus, d.address) == (bus, address)]
    before = len(list(usb.core.find(find_all=True, idVendor=SYNAMPS_VID, idProduct=PID_RUNNING)))
    for d in devs:
        log.info("loading firmware into %03d:%03d", d.bus, d.address)
        load(lambda bm, req, val, idx, data: d.ctrl_transfer(bm, req, val, idx, data, 1000), fw)
        usb.util.dispose_resources(d)
    t0 = time.monotonic()
    while devs and time.monotonic() - t0 < wait_s:
        now = len(list(usb.core.find(find_all=True, idVendor=SYNAMPS_VID, idProduct=PID_RUNNING)))
        if now >= before + len(devs):
            break
        time.sleep(0.2)
    else:
        if devs:
            log.warning("devices did not re-enumerate as 0B6E:0006 within %.0f s", wait_s)
    return len(devs)
