"""Compumedics Neuvo EEG amplifier over Ethernet.

Transports: TCP 4567 (commands + data, one client at a time), multicast
234.0.0.1:5813 beacons and 234.0.0.1:5814 network configuration.
See docs/protocols/neuvo.md.
"""

from .constants import CHANNELS, CHANNELS_BY_NAME, Command, Message
from .device import NeuvoDevice
from .discovery import listen, scan, set_network, set_options
from .packets import AmplifierDescription, Beacon, DeviceInfo, ProtocolError
from .stream import Sample, SampleDecoder, SequenceError, StreamParser
from .transport import DeviceBusy, NeuvoLink

__all__ = ["NeuvoDevice", "NeuvoLink", "DeviceBusy", "scan", "listen", "set_network", "set_options",
           "Beacon", "DeviceInfo", "AmplifierDescription", "ProtocolError", "Sample", "SampleDecoder",
           "SequenceError", "StreamParser", "CHANNELS", "CHANNELS_BY_NAME", "Command", "Message"]

from .adapter import NeuvoAdapter
