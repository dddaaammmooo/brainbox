"""Vendor-agnostic hardware acquisition interface and shared DSP base class.

Applications should depend only on :class:`AcquisitionDevice` (and the types in
:mod:`acquisition.types`) so that physical amplifiers, simulators, and
third-party hardware drivers can be substituted transparently.
"""

from __future__ import annotations

import logging
import socket
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, ClassVar, Protocol, runtime_checkable

import numpy as np

from ._stream import SampleClock, TriggerEdgeDetector
from .types import (
    AcquisitionError,
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceConnectionError,
    DeviceStateError,
    DeviceTimeoutError,
    SampleBlock,
    TriggerEvent,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class CalibrationTransform(Protocol):
    """Structural protocol for per-channel sample calibration transforms."""

    def apply(self, samples: Any) -> Any:
        """Transform a 1D array of raw samples into calibrated physical units."""
        ...


@runtime_checkable
class BlockFilter(Protocol):
    """Structural protocol for stateful per-channel real-time DSP filters."""

    def process(self, block: Any) -> Any:
        """Filter a 1D sample block while preserving internal filter state."""
        ...

    def reset(self) -> None:
        """Reset internal filter state prior to starting a new acquisition."""
        ...


class AcquisitionDevice(ABC):
    """Abstract interface for any PSG, EEG, or ExG acquisition device.

    Supports context-manager lifecycle management (``with device:``),
    capability discovery, channel configuration, impedance testing, and
    continuous block streaming.

    The order of calls is :meth:`connect`, :meth:`configure`, :meth:`start_acquisition`,
    :meth:`read_block` as often as needed, :meth:`stop_acquisition`, :meth:`disconnect`. Calls that
    make no sense in the current state raise :class:`DeviceStateError`.

    Attributes:
        on_patient_button: Called with the block's :attr:`SampleBlock.timestamp_s` when the patient event
            button goes down. An exception it raises is logged and does not disturb the recording.
        on_trigger: Called with every :class:`TriggerEvent`, under the same rules.
    """

    on_patient_button: Callable[[float], None] | None = None
    on_trigger: Callable[[TriggerEvent], None] | None = None

    @property
    @abstractmethod
    def capabilities(self) -> DeviceCapabilities:
        """Return the device's :class:`DeviceCapabilities` descriptor.

        Some drivers learn their channels from the device; until :meth:`connect` they report none.
        """

    @property
    def vendor(self) -> str:
        """Hardware vendor name reported by :attr:`capabilities`."""
        return self.capabilities.vendor

    @property
    def model(self) -> str:
        """Hardware model name reported by :attr:`capabilities`."""
        return self.capabilities.model

    def __enter__(self) -> AcquisitionDevice:
        """Connect to the device upon entering a context manager."""
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Disconnect cleanly upon exiting a context manager."""
        self.disconnect()

    @abstractmethod
    def connect(self) -> None:
        """Establish a connection to the underlying hardware or simulator.

        Does nothing if the device is already connected. A failed attempt leaves nothing open, so it can
        be repeated.

        Raises:
            DeviceConnectionError: If the device cannot be reached.
        """

    @abstractmethod
    def disconnect(self) -> None:
        """Stop streaming if active and release all underlying resources.

        Never raises, and does nothing if the device is not connected.
        """

    @abstractmethod
    def configure(
        self,
        channels: list[ChannelConfig],
        calibrations: dict[int, CalibrationTransform] | None = None,
    ) -> None:
        """Configure active channels, sampling rates, DSP filters, and calibrations.

        Args:
            channels: List of :class:`ChannelConfig` objects to activate.
            calibrations: Optional mapping from channel ID to calibration transform.

        Raises:
            DeviceConfigurationError: If the device cannot do exactly what is asked. The previous
                configuration then stays in force.
            DeviceStateError: If acquisition is running.
        """

    @abstractmethod
    def start_acquisition(self) -> None:
        """Begin streaming physiological data blocks.

        Data that arrived earlier is discarded, so the first block is live. Does nothing if acquisition is
        already running.

        Raises:
            DeviceStateError: If the device is not connected or no channel is configured.
            DeviceConnectionError: If the device does not start.
        """

    @abstractmethod
    def stop_acquisition(self) -> None:
        """Stop streaming physiological data blocks; does nothing if none are streaming."""

    @abstractmethod
    def read_block(self, apply_dsp: bool = True, timeout_s: float = 1.5) -> SampleBlock:
        """Read a single :class:`SampleBlock` from the device.

        Args:
            apply_dsp: When ``True``, apply configured calibrations and real-time filters.
            timeout_s: Maximum seconds to wait before raising :class:`DeviceTimeoutError`.

        Returns:
            The next acquired :class:`SampleBlock`.

        Raises:
            DeviceTimeoutError: If the block is not complete in time. Nothing is lost: call again to
                continue waiting.
            DeviceConnectionError: If the connection is lost or the stream has ended.
            DeviceStateError: If acquisition is not running.
        """

    def stream_blocks(
        self,
        max_blocks: float | None = None,
        apply_dsp: bool = True,
        timeout_s: float = 1.5,
    ) -> Iterator[SampleBlock]:
        """Yield :class:`SampleBlock` instances continuously or up to ``max_blocks``.

        Args:
            max_blocks: Optional upper limit on blocks yielded; ``None`` streams indefinitely.
            apply_dsp: When ``True``, apply configured calibrations and real-time filters.
            timeout_s: Per-block read timeout in seconds.

        Yields:
            Acquired :class:`SampleBlock` objects.
        """
        count = 0
        while max_blocks is None or count < max_blocks:
            yield self.read_block(apply_dsp=apply_dsp, timeout_s=timeout_s)
            count += 1

    def enable_impedance(self, enable: bool = True) -> None:
        """Toggle hardware electrode impedance excitation mode.

        Args:
            enable: ``True`` to enable excitation tone, ``False`` to disable.

        Raises:
            NotImplementedError: If the device does not support impedance mode.
        """
        raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance mode")

    def measure_impedance(
        self,
        num_blocks: int = 16,
        excitation_hz: float | None = None,
    ) -> dict[str, float]:
        """Measure electrode impedance (Ohms) for each impedance-capable channel.

        Args:
            num_blocks: Number of blocks to collect under impedance excitation.
            excitation_hz: Excitation tone frequency in Hz; ``None`` uses the device's own.

        Returns:
            Mapping from channel name to estimated impedance in Ohms. ``nan`` means that the electrode
            could not be measured, for example because the test signal did not come back.

        Raises:
            NotImplementedError: If the device does not support impedance measurement.
        """
        raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance measurement")


@contextmanager
def _device_errors(action: str) -> Iterator[None]:
    """Turn low-level I/O errors into the exceptions that :class:`AcquisitionDevice` documents.

    Args:
        action: What is being attempted, to begin the error message with.
    """
    try:
        yield
    except AcquisitionError:
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise DeviceTimeoutError(f"{action} timed out: {exc}") from exc
    except (OSError, EOFError) as exc:
        raise DeviceConnectionError(f"{action} failed: {exc}") from exc


class BaseAcquisitionDevice(AcquisitionDevice):
    """Reusable base class implementing the lifecycle, shared DSP, calibration, and impedance logic.

    Vendor adapters subclassing :class:`BaseAcquisitionDevice` only need to implement:
      * :attr:`capabilities`
      * :meth:`_open_hardware` and :meth:`_close_hardware`
      * :meth:`_apply_hardware_config`
      * :meth:`_read_raw_block`, which returns the result of :meth:`_make_block`
      * Optional: :meth:`_start_hardware_stream`, :meth:`_stop_hardware_stream`,
        :meth:`_set_hardware_impedance`, and :meth:`_measure_hardware_impedance`.

    The hooks are only called in a sensible state and order, and only with settings that
    :attr:`capabilities` allows. They can let ``TimeoutError`` and other ``OSError`` exceptions escape: the
    base class turns them into :class:`DeviceTimeoutError` and :class:`DeviceConnectionError`.
    """

    #: Frequency in Hz of the test tone that the device drives through the electrodes.
    IMPEDANCE_TONE_HZ: ClassVar[float] = 16.0
    #: RMS current of the test tone in amperes.
    IMPEDANCE_TONE_CURRENT_A: ClassVar[float] = 1.0e-6

    def __init__(self) -> None:
        """Initialize internal channel, filter, calibration, and callback state."""
        self._configs: list[ChannelConfig] = []
        self._calibrations: dict[int, CalibrationTransform] = {}
        self._filters: dict[int, BlockFilter] = {}
        self._connected: bool = False
        self._configured_hardware: bool = False
        self._acquiring: bool = False
        self._impedance_enabled: bool = False
        self._clock = SampleClock()
        self._trigger_edges = TriggerEdgeDetector()
        self._next_sequence: int = 0
        self._dropped_total: int = 0
        self._button_down: bool = False
        # The callbacks are described in AcquisitionDevice.
        self.on_patient_button = None
        self.on_trigger = None

    @property
    def active_configs(self) -> list[ChannelConfig]:
        """Return copies of the :class:`ChannelConfig` objects of all enabled channels."""
        return [replace(cfg) for cfg in self._configs]

    # --- Lifecycle ---------------------------------------------------------

    def connect(self) -> None:
        """Open the hardware and send it the configuration, if there already is one.

        Raises:
            DeviceConnectionError: If the device cannot be reached.
            DeviceConfigurationError: If a configuration made earlier does not suit this device. It is
                then forgotten, so that the next attempt can succeed.
        """
        if self._connected:
            return
        try:
            with _device_errors(f"Connecting to {self.vendor} {self.model}"):
                self._open_hardware()
                if self._configs:
                    self._check_configs(self._configs)
                    self._apply_hardware_config(self._configs)
        except BaseException as exc:
            if isinstance(exc, DeviceConfigurationError):
                self._configs, self._filters, self._calibrations = [], {}, {}
            self._release_hardware()
            raise
        self._connected = True
        self._configured_hardware = bool(self._configs)

    def disconnect(self) -> None:
        """Stop streaming, switch off the impedance test signal, and close the hardware."""
        for finish in (self.stop_acquisition, self._end_impedance):
            try:
                finish()
            except Exception as exc:
                logger.warning("%s %s did not stop cleanly: %s", self.vendor, self.model, exc)
        self._release_hardware()

    def _end_impedance(self) -> None:
        """Switch off the impedance test signal if it is on."""
        if self._impedance_enabled:
            self.enable_impedance(False)

    def _release_hardware(self) -> None:
        """Close the hardware whatever state it is in, and forget that state."""
        self._connected = self._configured_hardware = False
        self._acquiring = self._impedance_enabled = False
        try:
            self._close_hardware()
        except Exception as exc:
            logger.warning("%s %s did not close cleanly: %s", self.vendor, self.model, exc)

    def _require_connection(self) -> None:
        """Raise :class:`DeviceStateError` unless the device is connected."""
        # A plugin may override connect() itself instead of the hooks; then only it knows its state.
        if not self._connected and type(self).connect is BaseAcquisitionDevice.connect:
            raise DeviceStateError(f"{self.vendor} {self.model} is not connected: call connect() first")

    # --- Configuration -----------------------------------------------------

    def configure(
        self,
        channels: list[ChannelConfig],
        calibrations: dict[int, CalibrationTransform] | None = None,
    ) -> None:
        """Validate channel settings, construct real-time IIR filters, and configure hardware.

        Can be called before :meth:`connect` if the driver knows its channels by then. The configuration
        survives :meth:`disconnect` and is sent to the device again on the next :meth:`connect`.

        Args:
            channels: Channel configurations, at least one of them enabled.
            calibrations: Optional mapping from channel ID to calibration transform.

        Raises:
            DeviceConfigurationError: If a channel is unknown or listed twice, no channel is enabled, or
                a sampling rate, input range, or filter cutoff is not possible.
            DeviceStateError: If acquisition is running.
        """
        if self._acquiring:
            raise DeviceStateError("Call stop_acquisition() before changing the configuration")
        self._check_configs(channels)
        configs = [replace(cfg) for cfg in channels if cfg.enabled and cfg.sample_rate > 0]
        if not configs:
            raise DeviceConfigurationError("At least one enabled ChannelConfig is required")
        calibrations = dict(calibrations or {})
        for cid in calibrations:
            if cid not in self.capabilities.channels:
                raise DeviceConfigurationError(f"Calibration for channel {cid}, which does not exist")
        filters = self._design_filters(configs)
        if self._connected:
            # If the device fails halfway, start_acquisition() sends the previous configuration again.
            self._configured_hardware = False
            with _device_errors(f"Configuring {self.vendor} {self.model}"):
                self._apply_hardware_config(configs)
            self._configured_hardware = True
        self._configs, self._calibrations, self._filters = configs, calibrations, filters

    def _check_configs(self, channels: list[ChannelConfig]) -> None:
        """Raise :class:`DeviceConfigurationError` for anything the device or the filters cannot do."""
        caps = self.capabilities
        seen: set[int] = set()
        for cfg in channels:
            info = caps.channels.get(cfg.channel_id)
            if info is None:
                hint = "" if caps.channels else "; this driver learns its channels in connect()"
                raise DeviceConfigurationError(
                    f"Channel {cfg.channel_id} ({cfg.name}) is not present on {caps.vendor}/{caps.model}{hint}"
                )
            if cfg.channel_id in seen:
                raise DeviceConfigurationError(f"Channel {cfg.channel_id} ({cfg.name}) is configured twice")
            seen.add(cfg.channel_id)
            if cfg.enabled and cfg.sample_rate > 0:
                self._check_channel(cfg, info)

    @staticmethod
    def _check_channel(cfg: ChannelConfig, info: ChannelInfo) -> None:
        """Raise :class:`DeviceConfigurationError` for settings that one enabled channel cannot have."""
        where = f"Channel {cfg.channel_id} ({cfg.name})"
        if cfg.sample_rate not in info.supported_rates:
            rates = ", ".join(f"{rate:g}" for rate in info.supported_rates if rate > 0)
            raise DeviceConfigurationError(
                f"{where} cannot run at {cfg.sample_rate:g} Hz, only at {rates} Hz"
            )
        if cfg.input_range is not None and cfg.input_range not in info.ranges:
            ranges = ", ".join(f"{r:g}" for r in info.ranges) or "none, it is fixed"
            raise DeviceConfigurationError(
                f"{where} has no input range of {cfg.input_range:g} {info.unit}; available: {ranges}"
            )
        nyquist = cfg.sample_rate / 2
        if not 0 <= cfg.hp_filter < nyquist:
            raise DeviceConfigurationError(f"{where}: hp_filter must be from 0 to below {nyquist:g} Hz")
        for name, cutoff in (("lp_filter", cfg.lp_filter), ("notch_hz", cfg.notch_hz)):
            if cutoff is not None and not 0 < cutoff < nyquist:
                raise DeviceConfigurationError(f"{where}: {name} must be above 0 and below {nyquist:g} Hz")
        if cfg.lp_filter is not None and cfg.hp_filter >= cfg.lp_filter:
            raise DeviceConfigurationError(f"{where}: hp_filter must be lower than lp_filter")

    @staticmethod
    def _design_filters(configs: list[ChannelConfig]) -> dict[int, BlockFilter]:
        """Return a filter for each channel that asks for one."""
        wanted = [
            cfg
            for cfg in configs
            if cfg.hp_filter > 0 or cfg.lp_filter is not None or cfg.notch_hz is not None
        ]
        if not wanted:
            return {}
        from psg.dsp import RealtimeIIRFilter  # loads scipy, which takes over a second

        return {
            cfg.channel_id: RealtimeIIRFilter(
                sample_rate=cfg.sample_rate,
                hp_hz=cfg.hp_filter if cfg.hp_filter > 0 else None,
                lp_hz=cfg.lp_filter,
                notch_hz=cfg.notch_hz,
            )
            for cfg in wanted
        }

    # --- Streaming ---------------------------------------------------------

    def start_acquisition(self) -> None:
        """Reset all per-channel filter states and start the underlying hardware stream.

        Raises:
            DeviceStateError: If the device is not connected or no channel is configured.
            DeviceConnectionError: If the device does not start.
        """
        if self._acquiring:
            return
        self._require_connection()
        if not self._configs:
            raise DeviceStateError("Call configure() before start_acquisition()")
        for flt in self._filters.values():
            flt.reset()
        self._clock.reset()
        self._trigger_edges.reset()
        self._next_sequence = self._dropped_total = 0
        self._button_down = False
        try:
            with _device_errors(f"Starting {self.vendor} {self.model}"):
                if not self._configured_hardware:
                    self._apply_hardware_config(self._configs)
                    self._configured_hardware = True
                self._start_hardware_stream()
        except BaseException:
            try:
                self._stop_hardware_stream()
            except Exception as exc:
                logger.debug("Stopping after a failed start: %s", exc)
            raise
        self._acquiring = True

    def stop_acquisition(self) -> None:
        """Stop the underlying hardware stream if acquisition is active.

        Raises:
            DeviceConnectionError: If the device cannot be told to stop. Acquisition counts as stopped
                all the same.
        """
        if self._acquiring:
            self._acquiring = False
            with _device_errors(f"Stopping {self.vendor} {self.model}"):
                self._stop_hardware_stream()

    def read_block(self, apply_dsp: bool = True, timeout_s: float = 1.5) -> SampleBlock:
        """Read one block, optionally apply DSP, and call the event callbacks.

        Args:
            apply_dsp: Apply configured calibrations and real-time IIR filters when ``True``.
            timeout_s: Per-block timeout in seconds.

        Returns:
            Processed :class:`SampleBlock`.

        Raises:
            DeviceTimeoutError: If the block is not complete in time. Nothing is lost: call again to
                continue waiting.
            DeviceConnectionError: If the connection is lost, the stream has ended, or it cannot be decoded.
            DeviceStateError: If acquisition is not running.
        """
        if not self._acquiring:
            raise DeviceStateError("Call start_acquisition() before reading")
        block = self._read_device(timeout_s)
        channels: dict[int, Any] = {}
        for cfg in self._configs:
            if cfg.channel_id not in block.channels:
                continue
            x = np.asarray(block.channels[cfg.channel_id], dtype=np.float64)
            if apply_dsp and cfg.channel_id in self._calibrations:
                x = self._calibrations[cfg.channel_id].apply(x)
            if apply_dsp and cfg.channel_id in self._filters:
                x = self._filters[cfg.channel_id].process(x)
            channels[cfg.channel_id] = x
        block.channels = channels
        self._report_events(block)
        return block

    def _read_device(self, timeout_s: float) -> SampleBlock:
        """Call :meth:`_read_raw_block` and translate every way in which it can fail."""
        try:
            with _device_errors(f"Reading from {self.vendor} {self.model}"):
                return self._read_raw_block(timeout_s=timeout_s)
        except StopIteration as exc:
            raise DeviceConnectionError(f"{self.vendor} {self.model} ended the stream") from exc
        except ValueError as exc:
            raise DeviceConnectionError(f"{self.vendor} {self.model} sent invalid data: {exc}") from exc

    def _report_events(self, block: SampleBlock) -> None:
        """Call the callbacks for the events in ``block``."""
        pressed = block.patient_button and not self._button_down
        self._button_down = block.patient_button
        calls: list[tuple[Callable[[Any], None], Any]] = []
        if pressed and self.on_patient_button is not None:
            calls.append((self.on_patient_button, block.timestamp_s))
        if self.on_trigger is not None:
            calls.extend((self.on_trigger, event) for event in block.triggers)
        for callback, argument in calls:
            try:
                callback(argument)
            except Exception:
                logger.exception("Event callback failed; acquisition continues")

    def stream_blocks(
        self,
        max_blocks: float | None = None,
        apply_dsp: bool = True,
        timeout_s: float = 1.5,
    ) -> Iterator[SampleBlock]:
        """Return an iterator over :class:`SampleBlock` instances that ends when acquisition stops.

        Args:
            max_blocks: Optional upper limit on blocks yielded; ``None`` streams until
                :meth:`stop_acquisition` is called, for example from a callback.
            apply_dsp: Apply configured calibrations and real-time IIR filters when ``True``.
            timeout_s: Per-block read timeout in seconds.

        Raises:
            DeviceStateError: If acquisition is not running.
        """
        if not self._acquiring:
            raise DeviceStateError("Call start_acquisition() before streaming")
        return self._iterate_blocks(max_blocks, apply_dsp, timeout_s)

    def _iterate_blocks(
        self, max_blocks: float | None, apply_dsp: bool, timeout_s: float
    ) -> Iterator[SampleBlock]:
        """Yield the blocks for :meth:`stream_blocks`."""
        count = 0
        while self._acquiring and (max_blocks is None or count < max_blocks):
            yield self.read_block(apply_dsp=apply_dsp, timeout_s=timeout_s)
            count += 1

    # --- Impedance ---------------------------------------------------------

    def enable_impedance(self, enable: bool = True) -> None:
        """Toggle hardware impedance excitation mode if supported by capabilities.

        Args:
            enable: ``True`` to switch the test signal on, ``False`` to switch it off.

        Raises:
            NotImplementedError: If the device does not support impedance mode.
            DeviceStateError: If the device is not connected.
            DeviceConnectionError: If the device does not accept the command.
        """
        if not self.capabilities.supports_impedance:
            raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance mode")
        self._require_connection()
        with _device_errors(f"Switching the impedance mode of {self.vendor} {self.model}"):
            self._set_hardware_impedance(enable)
        self._impedance_enabled = enable

    def measure_impedance(
        self,
        num_blocks: int = 16,
        excitation_hz: float | None = None,
    ) -> dict[str, float]:
        """Measure the impedance of the configured electrodes, before or between acquisitions.

        Args:
            num_blocks: Number of blocks to record under excitation; more blocks reduce noise.
            excitation_hz: Frequency in Hz of the test tone to look for; ``None`` uses the frequency that
                the device generates. Drivers that measure by other means ignore it.

        Returns:
            Mapping from channel name to impedance in Ohms, for each configured channel that supports it.
            ``nan`` means that the electrode could not be measured.

        Raises:
            NotImplementedError: If the device does not support impedance measurement.
            DeviceStateError: If acquisition is running, or the device is not connected or configured.
            DeviceConnectionError: If the connection is lost during the measurement.
        """
        caps = self.capabilities
        if not caps.supports_impedance:
            raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance measurement")
        if self._acquiring:
            raise DeviceStateError("Call stop_acquisition() before measuring impedance")
        self._require_connection()
        if not self._configs:
            raise DeviceStateError("Call configure() before measure_impedance()")
        tone_hz = self.IMPEDANCE_TONE_HZ if excitation_hz is None else excitation_hz
        with _device_errors(f"Measuring impedance with {self.vendor} {self.model}"):
            ohms = self._measure_hardware_impedance(num_blocks, tone_hz)
        return {
            caps.channels[cfg.channel_id].name: float(ohms[cfg.channel_id])
            for cfg in self._configs
            if cfg.channel_id in ohms and caps.channels[cfg.channel_id].supports_impedance
        }

    # --- Subclass extension hooks ----------------------------------------

    def _open_hardware(self) -> None:
        """Hook that opens the connection; may leave things half open if it raises."""

    def _close_hardware(self) -> None:
        """Hook that releases everything :meth:`_open_hardware` has opened.

        It is also called after a failed :meth:`_open_hardware`, and when nothing is open.
        """

    @abstractmethod
    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Push validated channel and rate settings to the hardware.

        Args:
            channels: The enabled channels only. They are in ``self._configs`` once this has succeeded.
        """

    def _start_hardware_stream(self) -> None:
        """Optional hook that starts the stream and discards everything received before."""

    def _stop_hardware_stream(self) -> None:
        """Optional hook that stops the stream; it is also called after a failed start."""

    @abstractmethod
    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one unfiltered, uncalibrated :class:`SampleBlock` from hardware.

        Args:
            timeout_s: Longest time that the whole call may take in seconds.

        Raises:
            TimeoutError: If the block is not complete by then. What has been received must be kept for the
                next call. :class:`DeviceTimeoutError` serves as well.
        """

    def _make_block(
        self,
        channels: dict[int, Any],
        sample_rate: float,
        n_samples: int,
        *,
        dropped: int | None = None,
        trigger_codes: Any = None,
        markers: Sequence[tuple[int, int, str]] = (),
        patient_button: bool = False,
        timestamp_s: float | None = None,
        delay_s: float = 0.0,
        metadata: dict[str, Any] | None = None,
    ) -> SampleBlock:
        """Build the next block for :meth:`_read_raw_block`, with its number, time, and events.

        Args:
            channels: Samples for each channel ID, in the units of :attr:`ChannelInfo.unit`, with ``NaN`` in
                the place of lost samples.
            sample_rate: Master sampling rate of the device in Hz.
            n_samples: Length of the block in samples at ``sample_rate``, lost ones included.
            dropped: How many of these were lost; ``None`` if the driver cannot tell.
            trigger_codes: Value of the trigger input at each of the ``n_samples`` samples. Every change to a
                new non-zero code becomes an event.
            markers: Events that the device reports by itself, as ``(sample_index, value, label)``.
            patient_button: Whether the patient event button is pressed.
            timestamp_s: Time of the first sample if the driver knows better than the estimate from the
                arrival of the block, on the clock of ``time.monotonic()``.
            delay_s: Known delay in seconds between the last sample and now, such as a filter's lookahead.
            metadata: Driver-specific diagnostics to add.
        """
        estimate_s = self._clock.stamp(n_samples / sample_rate, delay_s)
        start_s = estimate_s if timestamp_s is None else timestamp_s
        events = list(markers)
        if trigger_codes is not None:
            events += [(index, code, "") for index, code in self._trigger_edges.process(trigger_codes)]
        details = dict(metadata or {})
        if dropped is not None:
            self._dropped_total += dropped
            details["dropped_samples"] = dropped
            details["dropped_samples_total"] = self._dropped_total
        block = SampleBlock(
            sequence=self._next_sequence,
            timestamp_s=start_s,
            sample_rate=sample_rate,
            channels=channels,
            patient_button=patient_button,
            triggers=[
                TriggerEvent(round((start_s + index / sample_rate) * 1000), value, label, index)
                for index, value, label in sorted(events, key=lambda event: event[0])
            ],
            metadata=details,
        )
        self._next_sequence += 1
        return block

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Optional hook that switches the impedance test signal on or off."""
        raise NotImplementedError(f"{self.vendor}/{self.model} does not implement impedance control")

    def _measure_hardware_impedance(self, num_blocks: int, tone_hz: float) -> dict[int, float]:
        """Optional hook that measures impedance; override it if the device has its own method.

        The default switches the test signal on with :meth:`_set_hardware_impedance`, records it, and
        passes the samples to :meth:`_impedance_from_tone`.

        Args:
            num_blocks: Number of blocks to record.
            tone_hz: Frequency of the test tone in Hz.

        Returns:
            Impedance in Ohms for each channel ID, ``nan`` where it could not be measured.
        """
        was_enabled = self._impedance_enabled
        if not was_enabled:
            self.enable_impedance(True)
        try:
            self.start_acquisition()
            try:
                blocks = [self._read_device(timeout_s=2.0) for _ in range(num_blocks)]
            finally:
                self.stop_acquisition()
        finally:
            if not was_enabled:
                self.enable_impedance(False)
        return {
            cfg.channel_id: self._impedance_from_tone(
                cfg.channel_id,
                np.concatenate([np.asarray(b.channels[cfg.channel_id], dtype=np.float64) for b in blocks]),
                cfg.sample_rate,
                tone_hz,
            )
            for cfg in self._configs
            if self.capabilities.channels[cfg.channel_id].supports_impedance
        }

    def _impedance_from_tone(
        self, channel_id: int, samples: Any, sample_rate: float, tone_hz: float
    ) -> float:
        """Optional hook that converts the recorded test tone of one channel to Ohms.

        The default divides its RMS voltage by :attr:`IMPEDANCE_TONE_CURRENT_A`.

        Args:
            channel_id: Channel that was recorded.
            samples: 1D array in volts.
            sample_rate: Rate of the samples in Hz.
            tone_hz: Frequency of the test tone in Hz.
        """
        from psg.dsp import compute_impedance_fft

        return compute_impedance_fft(samples, sample_rate, tone_hz, self.IMPEDANCE_TONE_CURRENT_A)
