"""Vendor- and model-agnostic data models for physiological acquisition hardware.

This module defines the shared domain types, capability descriptors, channel
configuration objects, sample containers, and exception hierarchy used across
all hardware adapters and downstream PSG/EEG processing pipelines.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Sequence

#: Every value :attr:`ChannelInfo.kind` can take.
CHANNEL_KINDS: tuple[str, ...] = (
    "eeg",
    "eog",
    "emg",
    "ecg",
    "bipolar",
    "respiratory",
    "oximetry",
    "discrete",
    "dc",
    "trigger",
)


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


class DeviceStateError(AcquisitionError):
    """Raised when a method is called out of order, such as reading before acquisition starts."""


class BodyPosition(IntEnum):
    """Standardized discrete body position codes for polysomnography.

    Attributes:
        RIGHT: Lying on the right side.
        SUPINE: Lying on the back.
        LEFT: Lying on the left side.
        PRONE: Lying on the front.
        UPRIGHT: Sitting or standing.
    """

    RIGHT = 0
    SUPINE = 1
    LEFT = 2
    PRONE = 3
    UPRIGHT = 4


class OximeterStatus(IntEnum):
    """Standardized pulse oximeter signal quality states.

    Amplifiers use codes of their own, often with ``0`` for a good signal. Drivers translate them.

    Attributes:
        POOR: Signal present but unreliable.
        GOOD: Reliable signal.
        MARGINAL: Usable signal of reduced quality; not every oximeter reports it.
        OFF: Sensor disconnected or not on the patient.
    """

    POOR = 0
    GOOD = 1
    MARGINAL = 2
    OFF = 3


@dataclass(frozen=True)
class TriggerEvent:
    """Timestamped hardware trigger or digital marker event.

    A trigger line that stays at one code for many samples is a single event, at the first of them.

    Attributes:
        timestamp_ms: Time of the event in milliseconds, on the clock of :attr:`SampleBlock.timestamp_s`.
        value: Integer trigger code reported by the device.
        label: Optional human-readable event label.
        sample_index: Zero-based position in the block, in samples at
            :attr:`SampleBlock.sample_rate`; ``None`` if the device does not say.
    """

    timestamp_ms: int
    value: int
    label: str = ""
    sample_index: int | None = None


@dataclass(frozen=True)
class ChannelInfo:
    """Hardware capability metadata for a single channel on an acquisition device.

    Attributes:
        id: Zero-based hardware channel identifier.
        name: Canonical channel label (e.g., ``"C3"``, ``"Airflow"``, ``"SpO2"``), unique on the device.
        kind: Signal category, one of :data:`CHANNEL_KINDS`. ``"bipolar"`` is a general-purpose
            input whose signal depends on where its electrodes are placed.
        unit: Unit of the delivered samples (e.g., ``"V"``, ``"%"``, ``"bpm"``). EEG, EOG, EMG,
            and ECG are always in volts, never in microvolts.
        supported_rates: Sampling rates in Hz that :meth:`AcquisitionDevice.configure` accepts for this
            channel, as the device is set up now. ``0`` (disabled) is always accepted.
        supports_impedance: Whether :meth:`AcquisitionDevice.measure_impedance` covers this channel.
        ranges: Full-scale input ranges in units of ``unit`` that can be selected; empty if fixed.
    """

    id: int
    name: str
    kind: str
    unit: str = "V"
    supported_rates: tuple[float, ...] = (256,)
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
        supports_impedance: Whether :meth:`AcquisitionDevice.measure_impedance` works.
        blocks_per_second: Nominal block rate for the current configuration. Use it to pace a display;
            to measure time, count samples instead.
        serial: Optional device serial number or identifier string.
    """

    vendor: str
    model: str
    channels: dict[int, ChannelInfo]
    supported_rates: tuple[float, ...] = (256,)
    supports_impedance: bool = False
    blocks_per_second: float = 16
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
        sample_rate: Sampling rate in Hz, one of the channel's ``supported_rates`` (``0`` disables
            the channel).
        input_range: Full-scale input range, one of the channel's ``ranges``; ``None`` keeps the
            device's default.
        hp_filter: High-pass filter cutoff frequency in Hz (``0.0`` disables).
        lp_filter: Optional low-pass filter cutoff frequency in Hz.
        notch_hz: Optional mains notch filter frequency in Hz (e.g., ``50.0`` or ``60.0``).
        enabled: Whether this channel is actively streamed.
    """

    channel_id: int
    name: str
    sample_rate: float = 256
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

    Samples lost on the way keep their place in time: they are ``NaN``, so every channel always holds
    its sampling rate times the length of the block. Drivers that can detect a loss count it, in samples
    at ``sample_rate``, in ``metadata["dropped_samples"]`` (this block) and
    ``metadata["dropped_samples_total"]`` (since acquisition started). Without these keys the driver
    cannot tell whether anything was lost.

    Attributes:
        sequence: Number of this block, counted from 0 when acquisition starts.
        timestamp_s: Estimated host time of the first sample, on the clock of ``time.monotonic()``.
        sample_rate: Master hardware sampling rate in Hz. A channel's own rate is its
            :attr:`ChannelConfig.sample_rate`, which can be lower.
        channels: Mapping from channel ID to a 1D array of samples, for the enabled channels only.
        patient_button: True while the patient event button is pressed during this block.
        triggers: List of :class:`TriggerEvent` instances captured in this block.
        metadata: Loss counts as described above, and optional driver-specific diagnostics.
    """

    sequence: int
    timestamp_s: float
    sample_rate: float
    channels: dict[int, Sequence[float] | Any]
    patient_button: bool = False
    triggers: list[TriggerEvent] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
