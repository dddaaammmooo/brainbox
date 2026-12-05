"""Compumedics Neuroscan SynAmps2 / SynAmps RT over USB 2.0.

Each headbox is a Cypress FX2 USB device (0B6E:0006). Linux/macOS use pyusb; Windows
uses the vendor driver (``\\\\.\\SynAmps-N``). See docs/protocols/synamps.md.
"""

from .constants import AmpMode, ChannelType, ControlOp, ImpedanceMode, Ioctl, VendorRequest
from .device import Block, Headbox, SynAmpsDevice
from .packets import AmpSetup, Description, EepromImage, Point, StatusWord
from .simulator import SimulatedAmp, SimulatedSystem, simulated_system

__all__ = ["SynAmpsDevice", "Block", "Headbox", "AmpSetup", "Description", "EepromImage", "Point",
           "StatusWord", "SimulatedAmp", "SimulatedSystem", "simulated_system", "AmpMode", "ChannelType",
           "ControlOp", "ImpedanceMode", "Ioctl", "VendorRequest"]

from .adapter import SynAmpsAdapter
