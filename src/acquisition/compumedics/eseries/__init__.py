"""Compumedics E-Series EEG/PSG amplifier over Ethernet.

Transport: UDP multicast on port 3456 - announcements on 234.5.6.8,
commands to 234.5.6.7, samples on 234.6.<id_hi>.<id_lo>.
See docs/protocols/eseries.md.
"""

from .constants import CHANNELS, CHANNELS_BY_NAME, Command, data_group
from .device import ESeriesDevice
from .discovery import listen, scan, wait_for
from .packets import Announcement, CommandPacket, SamplePacket
from .stream import ChannelConfig, ChannelPipeline, Gap, GapFiller
from .transport import Endpoints

__all__ = ["ESeriesDevice", "Endpoints", "ChannelConfig", "ChannelPipeline", "Gap", "GapFiller",
           "Announcement", "CommandPacket", "SamplePacket", "scan", "listen", "wait_for",
           "CHANNELS", "CHANNELS_BY_NAME", "Command", "data_group", "ESeriesAdapter"]
from .adapter import ESeriesAdapter
