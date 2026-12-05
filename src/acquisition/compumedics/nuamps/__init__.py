"""Compumedics Neuroscan NuAmps / ScanLT (40-channel EEG amplifier) over USB.

Transport: WinUSB-style vendor interface, VID 0x0B6E PID 0x1B8B, one bulk IN and one
bulk OUT pipe carrying ``AA <type> <len> <payload> 55`` packets. See docs/protocols/nuamps.md.
"""

from .constants import NUM_CHANNELS, PRODUCT_ID, SAMPLE_RATE, UV_PER_LSB, VENDOR_ID, AnalogMode, Cmd, Model, Rx
from .device import DeviceNotResponding, NuAmpsDevice, NuAmpsError, Sample, compute_impedances
from .packets import DeviceInfo, PacketParser, SamplePacket, TriggerDecoder
from .transport import MemoryTransport, PyUsbTransport, UsbTransport, list_devices

__all__ = ["NuAmpsDevice", "NuAmpsError", "DeviceNotResponding", "Sample", "compute_impedances",
           "DeviceInfo", "PacketParser", "SamplePacket", "TriggerDecoder",
           "UsbTransport", "PyUsbTransport", "MemoryTransport", "list_devices",
           "VENDOR_ID", "PRODUCT_ID", "NUM_CHANNELS", "SAMPLE_RATE", "UV_PER_LSB",
           "AnalogMode", "Cmd", "Model", "Rx"]

from .adapter import NuAmpsAdapter
