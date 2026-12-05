"""Vendor- and model-agnostic data models for physiological acquisition hardware.

This module defines the shared domain types, capability descriptors, channel
configuration objects, sample containers, and exception hierarchy used across
all hardware adapters and downstream PSG/EEG processing pipelines.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Sequence


class AcquisitionError(Exception):
    """Base exception for all vendor-agnostic hardware acquisition errors."""


class DeviceConnectionError(AcquisitionError):
    """Raised when opening or communicating with acquisition hardware fails."""


class DeviceTimeoutError(DeviceConnectionError):
    """Raised when a device command or stream read exceeds its timeout."""


class DeviceConfigurationError(AcquisitionError):
    """Raised when requested channel or device settings are invalid or unsupported."""


class DeviceNotFoundError(AcquisitionError):
    """Raised when a requested driver key or physical device cannot be located."""


class BodyPosition(IntEnum):
    """Standardized discrete body position codes for polysomnography."""

    RIGHT = 0
    SUPINE = 1
    LEFT = 2
    PRONE = 3
    UPRIGHT = 4


class OximeterStatus(IntEnum):
    """Standardized pulse oximeter signal quality states."""

    POOR = 0
    GOOD = 1


@dataclass(frozen=True)
class TriggerEvent:
    """Timestamped hardware trigger or digital marker event.

    Attributes:
        timestamp_ms: Hardware or host monotonic timestamp in milliseconds.
        value: Integer trigger code reported by the device.
        label: Optional human-readable event label.
    """

    timestamp_ms: int
    value: int
    label: str = ""


@dataclass(frozen=True)
class ChannelInfo:
    """Hardware capability metadata for a single channel on an acquisition device.

    Attributes:
        id: Zero-based hardware channel identifier.
        name: Canonical channel label (e.g., ``"C3"``, ``"Airflow"``, ``"SpO2"``).
        kind: Signal category (``"eeg"``, ``"eog"``, ``"emg"``, ``"ecg"``,
            ``"respiratory"``, ``"oximetry"``, ``"discrete"``, ``"dc"``, ``"trigger"``).
        unit: Physical engineering unit (e.g., ``"V"``, ``"%"``, ``"bpm"``).
        supported_rates: Tuple of supported sampling rates in Hz.
        supports_impedance: Whether electrode impedance measurement is supported.
        ranges: Tuple of supported full-scale input ranges in physical units.
    """

    id: int
    name: str
    kind: str
    unit: str = "V"
    supported_rates: tuple[int, ...] = (256,)
    supports_impedance: bool = False
    ranges: tuple[float, ...] = ()


@dataclass(frozen=True)
class DeviceCapabilities:
    """Self-describing capability sheet exposed by an :class:`AcquisitionDevice`.

    Attributes:
        vendor: Hardware manufacturer name (e.g., ``"Compumedics"``, ``"OpenBCI"``).
        model: Hardware model identifier (e.g., ``"Grael"``, ``"Cyton-8ch"``).
        channels: Mapping from channel ID to :class:`ChannelInfo`.
        supported_rates: Supported master sampling rates in Hz.
        supports_impedance: Whether the device supports impedance testing.
        blocks_per_second: Acquisition block delivery cadence in blocks/sec.
        serial: Optional device serial number or identifier string.
    """

    vendor: str
    model: str
    channels: dict[int, ChannelInfo]
    supported_rates: tuple[int, ...] = (256,)
    supports_impedance: bool = False
    blocks_per_second: int = 16
    serial: str = ""

    def find_channel(self, name: str) -> ChannelInfo | None:
        """Perform a case-insensitive lookup of a channel by canonical name.

        Args:
            name: Channel name to search for (whitespace-trimmed).

        Returns:
            The matching :class:`ChannelInfo`, or ``None`` if not present.
        """
        target = name.strip().lower()
        for ch in self.channels.values():
            if ch.name.strip().lower() == target:
                return ch
        return None


@dataclass
class ChannelConfig:
    """Vendor-agnostic acquisition and real-time DSP settings for one channel.

    Attributes:
        channel_id: Hardware channel ID matching :attr:`DeviceCapabilities.channels`.
        name: Logical channel label for display and recording metadata.
        sample_rate: Desired sampling rate in Hz (``0`` disables the channel).
        input_range: Optional full-scale input range in physical units.
        hp_filter: High-pass filter cutoff frequency in Hz (``0.0`` disables).
        lp_filter: Optional low-pass filter cutoff frequency in Hz.
        notch_hz: Optional mains notch filter frequency in Hz (e.g., ``50.0`` or ``60.0``).
        enabled: Whether this channel is actively streamed.
    """

    channel_id: int
    name: str
    sample_rate: int = 256
    input_range: float | None = None
    hp_filter: float = 0.0
    lp_filter: float | None = None
    notch_hz: float | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        """Validate channel ID and sampling rate bounds."""
        if self.channel_id < 0:
            raise DeviceConfigurationError(f"channel_id must be >= 0, got {self.channel_id}")
        if self.sample_rate < 0:
            raise DeviceConfigurationError(f"sample_rate must be >= 0, got {self.sample_rate}")


@dataclass
class SampleBlock:
    """One time-slice of multi-channel physiological data from any device.

    Attributes:
        sequence: Monotonically increasing block sequence number.
        timestamp_s: Acquisition timestamp in seconds.
        sample_rate: Master hardware sampling rate in Hz.
        channels: Mapping from channel ID to a 1D sequence or NumPy array of samples.
        patient_button: True if the patient event button was pressed during this block.
        triggers: List of :class:`TriggerEvent` instances captured in this block.
        metadata: Optional driver-specific diagnostic metadata.
    """

    sequence: int
    timestamp_s: float
    sample_rate: int
    channels: dict[int, Sequence[float] | Any]
    patient_button: bool = False
    triggers: list[TriggerEvent] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
