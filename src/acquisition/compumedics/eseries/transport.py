"""UDP multicast plumbing.

Sockets use SO_REUSEADDR, IP_MULTICAST_IF set to the chosen interface and
IP_ADD_MEMBERSHIP on that interface. Receive sockets bind to ``("", port)``
(a socket bound to a unicast interface address does not receive multicast on
Linux/macOS).

Every address in :class:`Endpoints` may also be a unicast address. That is
not something the device does; it exists so the simulator and tests can run
on hosts where multicast loopback is unavailable.
"""

import ipaddress
import socket
import struct
from dataclasses import dataclass, replace
from typing import Optional, Tuple

from .constants import ANNOUNCE_GROUP, COMMAND_GROUP, PORT, RCVBUF, data_group


def is_multicast(addr: str) -> bool:
    """Tell whether an IPv4 address is a multicast address."""
    try:
        return ipaddress.IPv4Address(addr).is_multicast
    except ValueError:
        return False


@dataclass(frozen=True)
class Endpoints:
    """Where each logical channel lives. Defaults are the protocol's.

    ``data`` of ``None`` means "derive from the device id" (234.6.hi.lo).
    ``interface`` is the local IPv4 address used for IP_MULTICAST_IF and
    IP_ADD_MEMBERSHIP ("0.0.0.0" lets the kernel choose).
    """
    announce: Tuple[str, int] = (ANNOUNCE_GROUP, PORT)
    command: Tuple[str, int] = (COMMAND_GROUP, PORT)
    data: Optional[Tuple[str, int]] = None
    interface: str = "0.0.0.0"
    ttl: int = 1

    def data_for(self, device_id: int) -> Tuple[str, int]:
        """Return the address to which a device sends its samples."""
        return self.data if self.data is not None else (data_group(device_id), PORT)

    def with_interface(self, interface: str) -> "Endpoints":
        """Return a copy that uses another network interface."""
        return replace(self, interface=interface)

    @classmethod
    def loopback(cls, announce_port: int, command_port: int, data_port: int,
                 host: str = "127.0.0.1") -> "Endpoints":
        """Unicast endpoints on one host (simulator/tests)."""
        return cls((host, announce_port), (host, command_port), (host, data_port), host)


def open_receiver(addr: Tuple[str, int], interface: str = "0.0.0.0",
                  rcvbuf: int = RCVBUF) -> socket.socket:
    """Socket that receives datagrams sent to ``addr``. For a multicast
    group: SO_REUSEADDR(+PORT), bind ``("", port)``, IP_ADD_MEMBERSHIP."""
    group, port = addr
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    if rcvbuf:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    if is_multicast(group):
        s.bind(("", port))
        mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton(interface))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    else:
        s.bind((group, port))
    return s


def open_sender(interface: str = "0.0.0.0", ttl: int = 1, loop: bool = True) -> socket.socket:
    """Socket for sending to a group (IP_MULTICAST_IF/TTL/LOOP) or unicast."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, int(loop))
    if interface != "0.0.0.0":
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
    return s


def local_interfaces() -> Tuple[str, ...]:
    """Best-effort list of non-loopback IPv4 addresses (announcements should
    be awaited on every non-loopback interface)."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in found:
                found.append(ip)
    except OSError:
        pass
    try:  # the address used for the default route
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127.") and ip not in found:
            found.append(ip)
    except OSError:
        pass
    return tuple(found)
