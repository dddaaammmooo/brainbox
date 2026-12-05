"""Compumedics Grael PSG / Grael EEG over Ethernet.

Transports: UDP 5710 discovery beacons, UDP 5705 commands, TCP 5707 samples.
See docs/protocols/grael.md.
"""

from .constants import CHANNELS, DeviceModel, Opcode, Result
from .device import GraelDevice
from .discovery import listen, scan
from .packets import Beacon, StatusInfo
from .stream import Frame, FrameParser

__all__ = ["GraelDevice", "scan", "listen", "Beacon", "StatusInfo", "Frame", "FrameParser",
           "CHANNELS", "DeviceModel", "Opcode", "Result", "GraelAdapter"]
from .adapter import GraelAdapter
