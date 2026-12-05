"""Discovery: the device announces itself on 234.5.6.8:3456.

Hosts should join that group on every non-loopback interface (up to 20)
and wait; the first datagram whose first u16 equals the configured device id
selects the interface used for everything else. How often the device
announces is unknown.
"""

import logging
import socket
import time
from dataclasses import replace
from typing import Dict, Iterator, List, Optional, Sequence

from .constants import ANNOUNCE_READ_SIZE
from .packets import Announcement, ProtocolError, parse_announcement
from .transport import Endpoints, open_receiver

log = logging.getLogger(__name__)


def listen(endpoints: Endpoints = Endpoints(), timeout: Optional[float] = None,
           interfaces: Sequence[str] = ()) -> Iterator[Announcement]:
    """Yield every announcement heard until ``timeout`` seconds elapse.
    ``interfaces`` lists local addresses to join on (default: the
    endpoints' interface)."""
    ifcs = tuple(interfaces) or (endpoints.interface,)
    socks = [open_receiver(endpoints.announce, ifc, rcvbuf=0) for ifc in ifcs]
    end = None if timeout is None else time.monotonic() + timeout
    try:
        while end is None or time.monotonic() < end:
            for ifc, s in zip(ifcs, socks):
                s.settimeout(0.05)
                try:
                    data, src = s.recvfrom(ANNOUNCE_READ_SIZE)
                except socket.timeout:
                    continue
                try:
                    yield replace(parse_announcement(data, src), interface=ifc)
                except ProtocolError as exc:
                    log.debug("ignoring datagram from %s: %s", src, exc)
    finally:
        for s in socks:
            s.close()


def scan(timeout: float = 5.0, endpoints: Endpoints = Endpoints(),
         interfaces: Sequence[str] = ()) -> List[Announcement]:
    """Collect announcements for ``timeout`` seconds, one per device id."""
    found: Dict[int, Announcement] = {}
    for a in listen(endpoints, timeout, interfaces):
        if a.device_id not in found:
            log.info("found E-Series id=%d at %s", a.device_id, a.address)
        found[a.device_id] = a
    return list(found.values())


def wait_for(device_id: int, timeout: Optional[float] = None,
             endpoints: Endpoints = Endpoints(), interfaces: Sequence[str] = ()) -> Announcement:
    """Block until ``device_id`` announces itself."""
    for a in listen(endpoints, timeout, interfaces):
        if a.device_id == device_id:
            return a
    raise TimeoutError(f"E-Series {device_id} did not announce within {timeout} s")
