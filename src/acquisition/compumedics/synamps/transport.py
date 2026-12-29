"""Transports for SynAmps2 / SynAmps RT.

On Windows with the vendor's USB driver installed, each headbox is opened as
``\\\\.\\SynAmps-0`` .. ``\\\\.\\SynAmps-7`` and driven with DeviceIoControl; the
codes and buffer layouts follow the Cypress EZ-USB general purpose driver interface, plus
four calls that manage a driver-side ring buffer of the bulk IN stream.

:class:`SynAmpsTransport` is the operation set the protocol needs.
:class:`WinIoctlTransport` implements it through ctypes on the vendor driver.
:class:`PyUsbTransport` maps the same operations onto libusb (pyusb,
``pip install compumedics[usb]``); a headbox that still shows up as 0B6E:0005 needs its
firmware loaded first (:mod:`compumedics.synamps.firmware`). :class:`MemoryTransport`
connects to an in-process :class:`~compumedics.synamps.simulator.SimulatedAmp`.
"""

import abc
import logging
import struct
import sys
import threading
import time
from dataclasses import dataclass
from typing import List, Optional

from .constants import (BM_VENDOR_IN, BM_VENDOR_OUT, DEVICE_PATH_FMT, EP_COMMAND_OUT, EP_DATA_IN,
                        MAX_AMPS, PID_LOADER, PID_RUNNING, PIPE_ENDPOINTS, PIPE_READ, PIPE_WRITE, STREAM_PACKETS_MAX,
                        SYNAMPS_VID, VENDOR_INDEX, Ioctl)
from . import packets as P

log = logging.getLogger(__name__)


class TransportError(IOError):
    """The connection to the headbox failed."""
    pass


class SynAmpsTransport(abc.ABC):
    """One headbox. Pipe numbers are pipe indices (endpoint descriptor order)."""

    name: str = "?"

    @abc.abstractmethod
    def write(self, packet: bytes, timeout_s: float = 1.0) -> None:
        """BULK_WRITE on pipe 1, always 512 bytes."""

    @abc.abstractmethod
    def bulk_read(self, size: int, timeout_s: float = 1.0) -> bytes:
        """BULK_READ on pipe 3. Returns b"" when nothing arrives."""

    @abc.abstractmethod
    def vendor_in(self, request: int, length: int, value: int = 0, index: int = VENDOR_INDEX) -> bytes:
        """VENDOR_OR_CLASS_REQUEST, device-to-host."""

    @abc.abstractmethod
    def vendor_out(self, request: int, data: bytes, value: int = 0, index: int = VENDOR_INDEX) -> int:
        """VENDOR_OR_CLASS_REQUEST, host-to-device."""

    def pipe_count(self) -> int:
        """NumberOfPipes from GET_PIPE_INFO (USBD_INTERFACE_INFORMATION +0x0C)."""
        return 4

    def reset_pipe(self, pipe: int = PIPE_READ) -> None:
        """Reset a pipe after an error."""
        pass

    def abort_pipe(self, pipe: int = PIPE_READ) -> None:
        """Cancel the transfers on a pipe."""
        pass

    # stream ring (vendor driver ring-buffer IOCTLs)
    @abc.abstractmethod
    def start_stream(self, param: int) -> None:
        """STREAM_START with u32 param = 512-byte packets per transfer; hosts use (nslots + status) * 127 // 71."""

    @abc.abstractmethod
    def stop_stream(self) -> None:
        """STREAM_STOP."""

    @abc.abstractmethod
    def stream_available(self) -> int:
        """STREAM_AVAILABLE: bytes queued in the ring."""

    @abc.abstractmethod
    def read_stream(self, size: int) -> bytes:
        """STREAM_READ: copy up to *size* queued bytes out of the ring."""

    def close(self) -> None:
        """Close the connection."""
        pass

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()


# --- Windows: vendor driver interface ------------------------------------------------

class WinIoctlTransport(SynAmpsTransport):
    """Windows access via the vendor's installed USB driver."""

    def __init__(self, slot: int):
        """Open the vendor's driver for the headbox in a slot."""
        if sys.platform != "win32":
            raise TransportError("WinIoctlTransport needs Windows and the vendor SynAmps USB driver")
        import ctypes
        from ctypes import wintypes
        self._ct, self._wt = ctypes, wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.DeviceIoControl.restype = wintypes.BOOL
        k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                      ctypes.c_void_p]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k = k
        self.slot = slot
        self.name = DEVICE_PATH_FMT.format(slot)
        h = k.CreateFileW(self.name, 0xC0000000, 0, None, 3, 0, None)
        if h in (None, wintypes.HANDLE(-1).value):
            raise TransportError(f"cannot open {self.name} (error {ctypes.get_last_error()})")
        self._h = h

    def _ioctl(self, code: int, inbuf: Optional[bytes], outlen: int = 0, outdata: Optional[bytes] = None) -> bytes:
        """Call the driver and return its answer."""
        ct = self._ct
        ib = ct.create_string_buffer(inbuf, len(inbuf)) if inbuf else None
        if outdata is not None:
            ob = ct.create_string_buffer(outdata, len(outdata))
            olen = len(outdata)
        else:
            ob = ct.create_string_buffer(outlen) if outlen else None
            olen = outlen
        got = self._wt.DWORD(0)
        ok = self._k.DeviceIoControl(self._h, code, ib, len(inbuf) if inbuf else 0, ob, olen, ct.byref(got), None)
        if not ok:
            raise TransportError(f"DeviceIoControl(0x{code:06X}) failed, error {ct.get_last_error()}")
        return ob.raw[:got.value] if ob is not None and outdata is None else b""

    def write(self, packet: bytes, timeout_s: float = 1.0) -> None:
        """Send a command packet."""
        self._ioctl(Ioctl.BULK_WRITE, struct.pack("<I", PIPE_WRITE), outdata=P.pad(packet))

    def bulk_read(self, size: int, timeout_s: float = 1.0) -> bytes:
        """Return received bytes, or none after an error."""
        try:
            return self._ioctl(Ioctl.BULK_READ, struct.pack("<I", PIPE_READ), size)
        except TransportError:
            return b""

    def vendor_in(self, request: int, length: int, value: int = 0, index: int = VENDOR_INDEX) -> bytes:
        """Carry out a vendor request that reads."""
        return self._ioctl(Ioctl.VENDOR_OR_CLASS_REQUEST, P.pack_vendor_request(True, request, value, index), length)

    def vendor_out(self, request: int, data: bytes, value: int = 0, index: int = VENDOR_INDEX) -> int:
        """Carry out a vendor request that writes."""
        self._ioctl(Ioctl.VENDOR_OR_CLASS_REQUEST, P.pack_vendor_request(False, request, value, index),
                    outdata=bytes(data))
        return len(data)

    def pipe_count(self) -> int:
        """Return the number of pipes."""
        info = self._ioctl(Ioctl.GET_PIPE_INFO, None, 0x400)
        return struct.unpack_from("<I", info, 0x0C)[0] if len(info) >= 0x10 else 0

    def reset_pipe(self, pipe: int = PIPE_READ) -> None:
        """Reset a pipe after an error."""
        self._ioctl(Ioctl.RESET_PIPE, struct.pack("<I", pipe))

    def abort_pipe(self, pipe: int = PIPE_READ) -> None:
        """Cancel the transfers on a pipe."""
        self._ioctl(Ioctl.ABORT_PIPE, struct.pack("<I", pipe))

    def start_stream(self, param: int) -> None:
        """Let the driver collect stream data."""
        self._ioctl(Ioctl.STREAM_START, struct.pack("<I", param))

    def stop_stream(self) -> None:
        """Stop collecting stream data."""
        self._ioctl(Ioctl.STREAM_STOP, None)

    def stream_available(self) -> int:
        """Return the number of bytes that are ready."""
        out = self._ioctl(Ioctl.STREAM_AVAILABLE, None, 4)
        return struct.unpack("<I", out)[0] if len(out) == 4 else 0

    def read_stream(self, size: int) -> bytes:
        """Return stream data."""
        return self._ioctl(Ioctl.STREAM_READ, None, size)

    def close(self) -> None:
        """Close the driver."""
        if getattr(self, "_h", None):
            self._k.CloseHandle(self._h)
            self._h = None

    @staticmethod
    def probe() -> List[int]:
        """Device paths 0..7 that open."""
        found = []
        for slot in range(MAX_AMPS):
            try:
                WinIoctlTransport(slot).close()
                found.append(slot)
            except TransportError:
                pass
        return found


# --- pyusb ------------------------------------------------------------

def _usb():
    """Import pyusb, which is optional."""
    try:
        import usb.core
        import usb.util
    except ImportError as e:  # pragma: no cover - environment dependent
        raise ImportError("pyusb is required for direct USB access: pip install 'compumedics[usb]'") from e
    return usb


@dataclass
class UsbDeviceInfo:
    """A headbox found on the USB."""
    bus: int
    address: int
    vendor_id: int
    product_id: int
    manufacturer: Optional[str]
    product: Optional[str]
    serial_number: Optional[str]

    @property
    def needs_firmware(self) -> bool:
        """Whether the headbox still waits for its firmware."""
        return (self.vendor_id, self.product_id) == (SYNAMPS_VID, PID_LOADER)

    def __str__(self) -> str:
        """Return a line that describes the headbox."""
        note = "  (needs firmware: compumedics synamps load-firmware)" if self.needs_firmware else ""
        return (f"bus {self.bus:03d} addr {self.address:03d}  {self.vendor_id:04x}:{self.product_id:04x}  "
                f"{self.manufacturer or '?'} / {self.product or '?'}  sn={self.serial_number or '?'}{note}")


def _str(dev, idx):
    """Read a string descriptor, or return ``None``."""
    if not idx:
        return None
    try:
        return _usb().util.get_string(dev, idx)
    except Exception:  # noqa: BLE001 - permissions / stalled string descriptors
        return None


def find_usb_devices(vid: Optional[int] = None, pid: Optional[int] = None) -> List[UsbDeviceInfo]:
    """SynAmps headboxes: 0B6E:0006 (running) and 0B6E:0005 (needs firmware), or an explicit VID/PID."""
    usb = _usb()
    out = []
    for d in usb.core.find(find_all=True):
        if vid is not None:
            if d.idVendor != vid or (pid is not None and d.idProduct != pid):
                continue
        elif (d.idVendor, d.idProduct) not in ((SYNAMPS_VID, PID_RUNNING), (SYNAMPS_VID, PID_LOADER)):
            continue
        out.append(UsbDeviceInfo(d.bus, d.address, d.idVendor, d.idProduct, _str(d, d.iManufacturer),
                                 _str(d, d.iProduct), _str(d, d.iSerialNumber)))
    return out


class _StreamPump:
    """Ring buffer fed by a thread that keeps reading the bulk IN pipe."""

    def __init__(self, read, chunk: int):
        """Start to read in the background."""
        self._read, self._chunk = read, chunk
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="synamps-pump", daemon=True)
        self._thread.start()

    def _run(self):
        """Read until stopped."""
        while not self._stop.is_set():
            data = self._read(self._chunk, 0.2)
            if data:
                with self._lock:
                    self._buf += data

    def available(self) -> int:
        """Return the number of bytes that are ready."""
        with self._lock:
            return len(self._buf)

    def take(self, n: int) -> bytes:
        """Return and remove up to ``n`` bytes."""
        with self._lock:
            out = bytes(self._buf[:n])
            del self._buf[:n]
        return out

    def stop(self):
        """Stop reading."""
        self._stop.set()
        self._thread.join(1.0)


class PyUsbTransport(SynAmpsTransport):
    """libusb implementation for a 0B6E:0006 headbox.

    Pipes are the endpoint descriptors of interface 0 in order; the firmware declares
    EP1 OUT, EP2 OUT, EP1 IN, EP6 IN, so commands go to 0x02 and data comes from 0x86.
    The stream ring is a thread doing bulk reads of ``param * 512`` bytes, matching
    the transfer size of the Windows driver's ring."""

    def __init__(self, bus: Optional[int] = None, address: Optional[int] = None,
                 vid: int = SYNAMPS_VID, pid: int = PID_RUNNING):
        """Find the headbox and claim its interface."""
        usb = _usb()
        kw = {"idVendor": vid, "idProduct": pid}
        if bus is not None:
            kw.update(bus=bus, address=address)
        dev = usb.core.find(**kw)
        if dev is None:
            loader = usb.core.find(idVendor=SYNAMPS_VID, idProduct=PID_LOADER)
            hint = " (found 0B6E:0005: run 'compumedics synamps load-firmware')" if loader is not None else ""
            raise TransportError("SynAmps USB device not found" + hint)
        self.dev = dev
        self.name = f"usb:{dev.bus:03d}:{dev.address:03d}"
        try:
            dev.set_configuration()
        except usb.core.USBError:
            pass
        intf = dev.get_active_configuration()[(0, 0)]
        self._eps = list(intf)
        if len(self._eps) < 4:
            raise TransportError("interface 0 has fewer than 4 endpoints: headbox is on a USB1 (full-speed) port")
        by_addr = {e.bEndpointAddress: e for e in self._eps}
        self._ep_out = by_addr.get(EP_COMMAND_OUT, self._eps[1])
        self._ep_in = by_addr.get(EP_DATA_IN, self._eps[PIPE_READ])
        if [e.bEndpointAddress for e in self._eps] != list(PIPE_ENDPOINTS):
            log.warning("unexpected endpoint layout %s", [hex(e.bEndpointAddress) for e in self._eps])
        self._pump: Optional[_StreamPump] = None

    def write(self, packet: bytes, timeout_s: float = 1.0) -> None:
        """Send a command packet."""
        self._ep_out.write(P.pad(packet), int(timeout_s * 1000))

    def bulk_read(self, size: int, timeout_s: float = 1.0) -> bytes:
        """Return received bytes, or none after the timeout."""
        usb = _usb()
        try:
            return bytes(self._ep_in.read(size, int(timeout_s * 1000)))
        except usb.core.USBTimeoutError:
            return b""

    def vendor_in(self, request: int, length: int, value: int = 0, index: int = VENDOR_INDEX) -> bytes:
        """Carry out a vendor request that reads."""
        return bytes(self.dev.ctrl_transfer(BM_VENDOR_IN, request, value, index, length, 3000))

    def vendor_out(self, request: int, data: bytes, value: int = 0, index: int = VENDOR_INDEX) -> int:
        """Carry out a vendor request that writes."""
        return self.dev.ctrl_transfer(BM_VENDOR_OUT, request, value, index, bytes(data), 3000)

    def pipe_count(self) -> int:
        """Return the number of pipes."""
        return len(self._eps)

    def reset_pipe(self, pipe: int = PIPE_READ) -> None:
        """Reset a pipe after an error."""
        try:
            self.dev.clear_halt(self._eps[pipe])
        except Exception:  # noqa: BLE001
            log.debug("clear_halt failed", exc_info=True)

    def start_stream(self, param: int) -> None:
        """Start to read the stream in the background."""
        if self._pump is None:
            packets = min(max(param, 1), STREAM_PACKETS_MAX)
            self._pump = _StreamPump(self.bulk_read, packets * 512)

    def stop_stream(self) -> None:
        """Stop reading the stream."""
        if self._pump is not None:
            self._pump.stop()
            self._pump = None

    def stream_available(self) -> int:
        """Return the number of bytes that are ready."""
        return self._pump.available() if self._pump else 0

    def read_stream(self, size: int) -> bytes:
        """Return stream data."""
        return self._pump.take(size) if self._pump else b""

    def close(self) -> None:
        """Stop the stream and release the device."""
        self.stop_stream()
        try:
            _usb().util.dispose_resources(self.dev)
        except Exception:  # noqa: BLE001
            pass


# --- in-memory ------------------------------------------------------------------------------

class MemoryTransport(SynAmpsTransport):
    """Connects a :class:`SynAmpsDevice` to a :class:`SimulatedAmp` in the same process."""

    def __init__(self, amp):
        """Connect to a simulated headbox."""
        self.amp = amp
        self.name = f"sim:{amp.port_number}"
        self.closed = False

    def write(self, packet: bytes, timeout_s: float = 1.0) -> None:
        """Send a command packet."""
        self.amp.handle_packet(P.pad(packet))

    def bulk_read(self, size: int, timeout_s: float = 1.0) -> bytes:
        """Return bytes from the FIFO."""
        return self.amp.bulk_read(size)

    def vendor_in(self, request: int, length: int, value: int = 0, index: int = VENDOR_INDEX) -> bytes:
        """Carry out a vendor request that reads."""
        return self.amp.vendor_in(request, value, index, length)

    def vendor_out(self, request: int, data: bytes, value: int = 0, index: int = VENDOR_INDEX) -> int:
        """Carry out a vendor request that writes."""
        return self.amp.vendor_out(request, value, index, bytes(data))

    def pipe_count(self) -> int:
        """Return the number of pipes."""
        return self.amp.pipes

    def reset_pipe(self, pipe: int = PIPE_READ) -> None:
        """Count the reset."""
        self.amp.pipe_resets += 1

    def start_stream(self, param: int) -> None:
        """Start the stream."""
        self.amp.stream_param = param
        self.amp.ring_enabled = True

    def stop_stream(self) -> None:
        """Stop the stream."""
        self.amp.ring_enabled = False

    def stream_available(self) -> int:
        """Return the number of bytes that are ready."""
        return self.amp.stream_available()

    def read_stream(self, size: int) -> bytes:
        """Return stream data."""
        return self.amp.read_stream(size)

    def close(self) -> None:
        """Remember that the connection was closed."""
        self.closed = True


def wait_for(cond, timeout_s: float, poll_s: float = 0.001) -> bool:
    """Wait until a condition holds and tell whether it did in time."""
    t0 = time.monotonic()
    while not cond():
        if time.monotonic() - t0 > timeout_s:
            return False
        time.sleep(poll_s)
    return True
