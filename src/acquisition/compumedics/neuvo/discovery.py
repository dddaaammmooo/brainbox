"""Discovery and network configuration over IP multicast.

* Devices announce themselves with a 0xa8-byte record to 234.0.0.1:5813.
  Listeners bind 0.0.0.0:5813 with SO_REUSEADDR and join the group (ideally
  on every non-loopback interface).
* Changes are sent as the same record (command word 1, 3 or 4) to
  234.0.0.1:5814, once per interface with IP_MULTICAST_IF set.

Acquisition (TCP 4567) does not need these; it only needs the IP address.
"""

import logging
import socket
import struct
import time
from typing import Dict, Iterator, List, Optional

from .constants import BEACON_GROUP, BEACON_PORT, BEACON_SIZE, CONFIG_PORT
from .packets import Beacon, ProtocolError, build_network_request, build_options_request, parse_beacon

log = logging.getLogger(__name__)


def _is_multicast(addr: str) -> bool:
    """Tell whether an IPv4 address is a multicast address."""
    try:
        return 224 <= int(addr.split(".")[0]) <= 239
    except ValueError:
        return False


def open_listener(port: int = BEACON_PORT, group: Optional[str] = BEACON_GROUP,
                  interface: str = "0.0.0.0") -> socket.socket:
    """Open a socket that receives beacons."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    s.bind(("", port))
    if group and _is_multicast(group):
        mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton(interface))
        try:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError as exc:
            log.warning("could not join %s on %s: %s (unicast beacons still work)", group, interface, exc)
    return s


def listen(timeout: Optional[float] = None, port: int = BEACON_PORT, group: Optional[str] = BEACON_GROUP,
           interface: str = "0.0.0.0") -> Iterator[Beacon]:
    """Yield every beacon heard until ``timeout`` seconds elapse."""
    sock = open_listener(port, group, interface)
    end = None if timeout is None else time.monotonic() + timeout
    try:
        while end is None or time.monotonic() < end:
            sock.settimeout(1.0 if end is None else max(0.01, end - time.monotonic()))
            try:
                data, src = sock.recvfrom(2048)
            except socket.timeout:
                continue
            try:
                yield parse_beacon(data, src)
            except ProtocolError as exc:
                log.debug("ignoring %d-byte datagram from %s: %s", len(data), src, exc)
    finally:
        sock.close()


def scan(timeout: float = 5.0, port: int = BEACON_PORT, group: Optional[str] = BEACON_GROUP,
         interface: str = "0.0.0.0") -> List[Beacon]:
    """Collect beacons for ``timeout`` seconds, one per serial number (the
    record's identity key)."""
    found: Dict[int, Beacon] = {}
    for b in listen(timeout, port, group, interface):
        if b.serial not in found:
            log.info("found Neuvo '%s' serial %d at %s", b.name, b.serial, b.address)
        found[b.serial] = b
    return list(found.values())


def send_record(record: bytes, group: str = BEACON_GROUP, port: int = CONFIG_PORT,
                interface: str = "0.0.0.0", ttl: int = 1) -> None:
    """Send a configuration record to the group."""
    if len(record) != BEACON_SIZE:
        raise ValueError(f"config record must be {BEACON_SIZE} bytes")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        if _is_multicast(group):
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
            if interface != "0.0.0.0":
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
        s.sendto(record, (group, port))
    finally:
        s.close()


def set_network(beacon: Beacon, ip: Optional[str] = None, netmask: Optional[str] = None,
                gateway: Optional[str] = None, dhcp: Optional[bool] = None, name: Optional[str] = None,
                new_serial: Optional[int] = None, group: str = BEACON_GROUP, port: int = CONFIG_PORT,
                interface: str = "0.0.0.0") -> bytes:
    """Change name / IP settings of the device that sent ``beacon``. The device
    likely matches requests by serial number, and restarts. Returns the record sent."""
    rec = build_network_request(beacon, ip, netmask, gateway, dhcp, name, new_serial)
    send_record(rec, group, port, interface)
    return rec


def set_options(beacon: Beacon, flags: int, pin: int = 0, group: str = BEACON_GROUP,
                port: int = CONFIG_PORT, interface: str = "0.0.0.0") -> bytes:
    """Change the option flags and the access code of an amplifier."""
    rec = build_options_request(beacon, flags, pin)
    send_record(rec, group, port, interface)
    return rec
