"""Command channel (host -> 234.5.6.7:3456).

Commands are fire-and-forget: the device sends no replies. Recommended
host behaviour for reliability:

* pace datagrams 50 ms apart, and
* send every SET_GAIN command a second time, >= 20 ms after the first.
"""

import logging
import threading
import time
from typing import Iterable, List

from .constants import COMMAND_DELAY_S, COMMAND_REPEAT_S
from .packets import parse_command
from .transport import Endpoints, open_sender

log = logging.getLogger(__name__)


class CommandChannel:
    """Sends commands to the multicast command group, with the pauses that the device needs."""

    def __init__(self, endpoints: Endpoints = Endpoints(), delay: float = COMMAND_DELAY_S,
                 repeat_delay: float = COMMAND_REPEAT_S):
        """Open the sending socket."""
        self.endpoints = endpoints
        self.delay = delay
        self.repeat_delay = repeat_delay
        self.sent: List[bytes] = []      # every datagram, in order (handy for tests/logging)
        self._lock = threading.Lock()
        self._sock = open_sender(endpoints.interface, endpoints.ttl)

    def send(self, packet: bytes) -> None:
        """Send one packet after the usual pause, and remember it."""
        with self._lock:
            if self.delay:
                time.sleep(self.delay)
            self._sock.sendto(packet, self.endpoints.command)
            self.sent.append(packet)
        if log.isEnabledFor(logging.DEBUG):
            c = parse_command(packet)
            log.debug("-> %s %s p1=0x%04X p2=0x%04X", self.endpoints.command, c.name, c.p1, c.p2)

    def send_reliable(self, packets: Iterable[bytes]) -> None:
        """Send each packet, then send each one again (the
        recommended repeat), spacing the repeats by ``repeat_delay``."""
        packets = list(packets)
        for p in packets:
            self.send(p)
        for p in packets:
            if self.repeat_delay:
                time.sleep(self.repeat_delay)
            self.send(p)

    def close(self) -> None:
        """Close the socket."""
        self._sock.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()
