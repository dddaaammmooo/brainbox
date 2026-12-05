"""Discovery: every powered Grael periodically broadcasts a beacon to UDP 5710.
The listener binds 5710 with SO_BROADCAST and SO_REUSEADDR."""

import logging
import socket
import time
from typing import Dict, Iterator, List, Optional

from ..common.net import broadcast_udp_socket
from .constants import BEACON_PORT
from .packets import Beacon, ProtocolError, parse_beacon

log = logging.getLogger(__name__)


def listen(port: int = BEACON_PORT, timeout: Optional[float] = None) -> Iterator[Beacon]:
    """Yield every valid beacon heard until ``timeout`` seconds elapse."""
    sock = broadcast_udp_socket(port)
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
                log.debug("ignoring datagram from %s: %s", src, exc)
    finally:
        sock.close()


def scan(timeout: float = 5.0, port: int = BEACON_PORT) -> List[Beacon]:
    """Collect beacons for ``timeout`` seconds, one entry per device id.
    Units can take up to ~30 s after power-on before they start beaconing."""
    found: Dict[int, Beacon] = {}
    for b in listen(port, timeout):
        if b.device_id not in found:
            log.info("found %s '%s' id=0x%08X at %s", b.model_name, b.name, b.device_id, b.address)
        found[b.device_id] = b
    return list(found.values())
