"""High-level Grael API.

Typical use::

    from acquisition.compumedics.grael import scan, GraelDevice
    beacon = scan(timeout=10)[0]
    with GraelDevice.from_beacon(beacon) as dev:
        print(dev.status())
        for frame in dev.stream(rate=256, duration=5):
            print(frame.seq, frame.value(0))

Session order: status -> PROM reads -> 'Rate' -> TCP connect to 5707 -> frames.
"""

import logging
from contextlib import contextmanager
from typing import Iterator, Optional, Tuple

from .constants import CONTROL_PORT, DATA_RATES, STREAM_PORT, Waveform
from .control import ControlChannel
from . import packets as P
from .stream import Frame, StreamClient

log = logging.getLogger(__name__)


class GraelDevice:
    """One Grael amplifier: status, settings, test signals, and samples."""

    def __init__(self, address: str, device_id: int, control_port: int = CONTROL_PORT,
                 stream_port: int = STREAM_PORT, broadcast_addr: str = "255.255.255.255",
                 timeout: float = 6.0):
        """Open the control sockets; nothing is sent yet."""
        self.address = address
        self.device_id = device_id
        self.stream_port = stream_port
        self._ctl = ControlChannel(address, device_id, control_port, timeout=timeout)
        self._bcast = ControlChannel(address, device_id, control_port, broadcast=True,
                                     broadcast_addr=broadcast_addr, timeout=timeout)
        self._stream: Optional[StreamClient] = None

    @classmethod
    def from_beacon(cls, beacon: P.Beacon, **kw) -> "GraelDevice":
        """Create a device from what :func:`scan` has found."""
        return cls(beacon.address, beacon.device_id, **kw)

    # --- information ------------------------------------------------------
    def status(self) -> P.StatusInfo:
        """Ask for the status."""
        return P.parse_status(self._ctl.request(P.cmd_get_status(self.device_id)))

    def read_prom(self, page: int):
        """Read one page of the non-volatile memory."""
        return P.parse_prom_reply(self._ctl.request(P.cmd_read_prom(self.device_id, page)))

    # --- configuration ----------------------------------------------------
    def set_name(self, name: str) -> None:
        """Rename the device."""
        self._ctl.request(P.cmd_set_name(self.device_id, name))

    def get_ip_config(self) -> Tuple[str, str, str]:
        """(ip, netmask, gateway). Uses broadcast, so works with a bad IP."""
        return P.parse_ip_reply(self._bcast.request(P.cmd_get_ip(self.device_id)))

    def set_ip_config(self, ip: str, netmask: str, gateway: str = "0.0.0.0") -> Tuple[str, str, str]:
        """Static address. Returns the settings the device echoes back."""
        if ip == "0.0.0.0" or netmask == "0.0.0.0":
            raise ValueError("IP and netmask must be non-zero (use use_dhcp() for DHCP)")
        return P.parse_ip_reply(self._bcast.request(P.cmd_set_ip(self.device_id, ip, netmask, gateway)))

    def use_dhcp(self) -> Tuple[str, str, str]:
        """Switch to DHCP (v2 hardware only): IpAd with an all-zero address."""
        return P.parse_ip_reply(self._bcast.request(P.cmd_set_ip(self.device_id, "0.0.0.0", "0.0.0.0", "0.0.0.0")))

    # --- signals ----------------------------------------------------------
    def set_data_rate(self, rate: int, resp_impedance: bool = False) -> None:
        """Set the master sampling rate in Hz."""
        if rate not in DATA_RATES:
            raise ValueError(f"rate must be one of {DATA_RATES}")
        reply = self._ctl.request(P.cmd_set_data_rate(self.device_id, rate, resp_impedance), check=False)
        # result 0 or 4 is acceptance; the reply echoes the rate
        if reply.result not in (0, 4):
            raise P.ProtocolError(f"'Rate' rejected with result {reply.result}")

    def calibration_signal(self) -> None:
        """Square-wave calibration signal into the inputs."""
        self._ctl.request(P.cmd_load_dac(self.device_id, P.calibration_square_table()))
        self._ctl.request(P.cmd_set_waveform(self.device_id, Waveform.CALIBRATION, 1))

    def impedance_signal(self, param: int = 4) -> None:
        """Inject the impedance test tone; cycle ``param`` through 4, 8 and 2."""
        self._ctl.request(P.cmd_load_dac(self.device_id, P.impedance_sine_table()))
        self._ctl.request(P.cmd_set_waveform(self.device_id, Waveform.IMPEDANCE, param))

    def test_signal_off(self) -> None:
        """Switch off the calibration signal and the impedance tone."""
        self._ctl.request(P.cmd_set_waveform(self.device_id, Waveform.OFF, 0))

    def set_impedance_leds(self, mask_lo: int, mask_hi: int = 0) -> None:
        """Light headbox LEDs: bit n of mask_lo = electrode n (0..27)."""
        self._ctl.request(P.cmd_set_leds(self.device_id, mask_lo, mask_hi))

    # --- acquisition ------------------------------------------------------
    def start(self, rate: int = 256, resp_impedance: bool = False) -> StreamClient:
        """Set the rate and open the sample stream."""
        self.set_data_rate(rate, resp_impedance)
        self._stream = StreamClient(self.address, self.stream_port)
        self._stream.connect()
        return self._stream

    def stop(self) -> None:
        """Close the sample stream."""
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def stream(self, rate: int = 256, duration: Optional[float] = None,
               resp_impedance: bool = False) -> Iterator[Frame]:
        """Yield frames for ``duration`` seconds, or without an end."""
        client = self.start(rate, resp_impedance)
        try:
            yield from client.frames(duration)
        finally:
            self.stop()

    def close(self) -> None:
        """Close the stream and the control sockets."""
        self.stop()
        self._ctl.close()
        self._bcast.close()

    def __enter__(self):
        """Open on entering a ``with`` block."""
        return self

    def __exit__(self, *exc):
        """Close on leaving the ``with`` block."""
        self.close()
