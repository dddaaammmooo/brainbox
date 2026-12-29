"""USB transports for NuAmps.

The amplifier is driven through **only two bulk pipes**; no vendor control requests
are used. The pipes are found by walking the endpoints of interface 0 / alt 0 and
taking the first bulk IN and bulk OUT endpoint, so no endpoint addresses are hard-coded.

:class:`UsbTransport` is the minimal interface the rest of the package needs.
:class:`PyUsbTransport` implements it with pyusb (``pip install compumedics[usb]``),
:class:`MemoryTransport` is a scripted in-memory fake for unit tests.
"""

import abc
import collections
import logging
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional

from .constants import INTERFACE_NUMBER, PRODUCT_ID, READ_CHUNK, VENDOR_ID

log = logging.getLogger(__name__)


class UsbTransport(abc.ABC):
    """Bulk-pipe transport. Reads return ``b""`` on timeout instead of raising."""

    #: wMaxPacketSize of the bulk IN endpoint (reads are sized as a multiple of it)
    max_packet_size: int = 64

    @abc.abstractmethod
    def bulk_write(self, data: bytes, timeout_ms: int = 1000) -> int:
        """Write to the bulk OUT pipe; returns bytes written."""

    @abc.abstractmethod
    def bulk_read(self, size: int, timeout_ms: int = 100) -> bytes:
        """Read up to *size* bytes from the bulk IN pipe; ``b""`` on timeout."""

    def control_transfer(self, bm_request_type: int, b_request: int, w_value: int = 0,
                         w_index: int = 0, data_or_length=0, timeout_ms: int = 1000):
        """Raw EP0 transfer. The NuAmps protocol never uses vendor requests; this exists
        for experimentation and descriptor reads."""
        raise NotImplementedError("this transport does not support control transfers")

    def close(self) -> None:
        """Close the connection."""
        pass

    @property
    def read_size(self) -> int:
        """Number of bytes to ask for, a multiple of the packet size."""
        mps = max(1, self.max_packet_size)
        return (READ_CHUNK // mps) * mps

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()


# --- pyusb ----------------------------------------------------------------------------

def _usb():
    """Import pyusb, which is optional."""
    try:
        import usb.core
        import usb.util
    except ImportError as e:  # pragma: no cover - depends on environment
        raise ImportError("pyusb is required for hardware access: pip install 'compumedics[usb]'") from e
    return usb


@dataclass
class UsbDeviceInfo:
    """A device found on the USB."""
    bus: int
    address: int
    vendor_id: int
    product_id: int
    serial_number: Optional[str]
    product: Optional[str]

    def __str__(self) -> str:
        """Return a line that describes the device."""
        extra = ", ".join(x for x in (self.product, self.serial_number and f"SN {self.serial_number}") if x)
        return f"bus {self.bus:03d} addr {self.address:03d}  {self.vendor_id:04x}:{self.product_id:04x}" + \
               (f"  {extra}" if extra else "")


def _string(dev, idx) -> Optional[str]:
    """Read a string descriptor, or return ``None``."""
    if not idx:
        return None
    try:
        return _usb().util.get_string(dev, idx)
    except Exception:
        return None


def list_devices(vendor_id: int = VENDOR_ID, product_id: int = PRODUCT_ID) -> List[UsbDeviceInfo]:
    """Enumerate attached amplifiers (equivalent of SetupDiGetClassDevs on the interface GUID)."""
    usb = _usb()
    out = []
    for dev in usb.core.find(find_all=True, idVendor=vendor_id, idProduct=product_id) or []:
        out.append(UsbDeviceInfo(dev.bus, dev.address, dev.idVendor, dev.idProduct,
                                 _string(dev, dev.iSerialNumber), _string(dev, dev.iProduct)))
    return out


class PyUsbTransport(UsbTransport):
    """pyusb implementation. Claims interface 0 and uses its first bulk IN/OUT endpoints.

    ``index`` selects among matching devices in pyusb enumeration order.
    """

    def __init__(self, vendor_id: int = VENDOR_ID, product_id: int = PRODUCT_ID, index: int = 0,
                 bus: Optional[int] = None, address: Optional[int] = None, device=None):
        """Find the device and claim its interface."""
        usb = _usb()
        if device is None:
            def match(d):
                """Tell whether this is the device that was asked for."""
                return (bus is None or d.bus == bus) and (address is None or d.address == address)
            devs = [d for d in (usb.core.find(find_all=True, idVendor=vendor_id, idProduct=product_id) or [])
                    if match(d)]
            if len(devs) <= index:
                raise LookupError(f"no NuAmps found ({vendor_id:04x}:{product_id:04x}, index {index})")
            device = devs[index]
        self.dev = device
        try:
            if self.dev.is_kernel_driver_active(INTERFACE_NUMBER):
                self.dev.detach_kernel_driver(INTERFACE_NUMBER)
        except (NotImplementedError, usb.core.USBError):
            pass
        try:
            self.dev.get_active_configuration()
        except usb.core.USBError:
            self.dev.set_configuration()
        cfg = self.dev.get_active_configuration()
        intf = cfg[(INTERFACE_NUMBER, 0)]
        usb.util.claim_interface(self.dev, INTERFACE_NUMBER)
        self.ep_in = self.ep_out = None
        for ep in intf:
            if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                continue
            if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                self.ep_in = self.ep_in or ep
            else:
                self.ep_out = self.ep_out or ep
        if self.ep_in is None or self.ep_out is None:
            raise IOError("interface 0 lacks a bulk IN and bulk OUT endpoint")
        self.max_packet_size = self.ep_in.wMaxPacketSize
        log.debug("NuAmps bulk IN 0x%02x (mps %d), OUT 0x%02x", self.ep_in.bEndpointAddress,
                  self.max_packet_size, self.ep_out.bEndpointAddress)

    def bulk_write(self, data: bytes, timeout_ms: int = 1000) -> int:
        """Send bytes and return how many were sent."""
        log.debug("OUT %s", bytes(data).hex(" "))
        return self.ep_out.write(data, timeout_ms)

    def bulk_read(self, size: int, timeout_ms: int = 100) -> bytes:
        """Return received bytes, or none after the timeout."""
        usb = _usb()
        try:
            return bytes(self.ep_in.read(size, timeout_ms))
        except usb.core.USBTimeoutError:
            return b""
        except usb.core.USBError as e:
            if getattr(e, "errno", None) in (110, 60):   # ETIMEDOUT on Linux / macOS
                return b""
            raise

    def control_transfer(self, bm_request_type, b_request, w_value=0, w_index=0, data_or_length=0,
                         timeout_ms=1000):
        """Carry out a control transfer."""
        return self.dev.ctrl_transfer(bm_request_type, b_request, w_value, w_index, data_or_length, timeout_ms)

    def close(self) -> None:
        """Release the interface."""
        usb = _usb()
        try:
            usb.util.release_interface(self.dev, INTERFACE_NUMBER)
        finally:
            usb.util.dispose_resources(self.dev)


# --- in-memory fake ---------------------------------------------------------------------

class MemoryTransport(UsbTransport):
    """Scripted fake: records writes and returns queued IN data.

    ``responder(data)`` (optional) is called for every write and may return bytes to queue
    for reading. Each queued item is returned by at most one read (split if the read is
    smaller), which lets tests reproduce packets fragmented across USB transfers.
    """

    def __init__(self, responder: Optional[Callable[[bytes], Optional[bytes]]] = None,
                 max_packet_size: int = 64):
        """Set up; ``responder`` returns the answer to each write."""
        self.max_packet_size = max_packet_size
        self.responder = responder
        self.written: List[bytes] = []
        self._in: Deque[bytes] = collections.deque()
        self.closed = False

    def queue(self, data: bytes) -> None:
        """Add bytes to be read."""
        if data:
            self._in.append(bytes(data))

    def bulk_write(self, data: bytes, timeout_ms: int = 1000) -> int:
        """Remember the bytes and queue the answer."""
        self.written.append(bytes(data))
        if self.responder:
            reply = self.responder(bytes(data))
            if reply:
                self.queue(reply)
        return len(data)

    def bulk_read(self, size: int, timeout_ms: int = 100) -> bytes:
        """Return queued bytes."""
        if not self._in:
            return b""
        item = self._in.popleft()
        if len(item) > size:
            self._in.appendleft(item[size:])
            item = item[:size]
        return item

    def close(self) -> None:
        """Remember that the connection was closed."""
        self.closed = True
