"""Vendor-agnostic hardware acquisition interface and shared DSP base class.

Applications should depend only on :class:`AcquisitionDevice` (and the types in
:mod:`acquisition.types`) so that physical amplifiers, simulators, and
third-party hardware drivers can be substituted transparently.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from typing import Any, Protocol, runtime_checkable

from .types import (
    ChannelConfig,
    DeviceCapabilities,
    DeviceConfigurationError,
    SampleBlock,
    TriggerEvent,
)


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
    """

    on_patient_button: Callable[[float], None] | None = None
    on_trigger: Callable[[TriggerEvent], None] | None = None

    @property
    @abstractmethod
    def capabilities(self) -> DeviceCapabilities:
        """Return the device's :class:`DeviceCapabilities` descriptor."""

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
        """Establish a connection to the underlying hardware or simulator."""

    @abstractmethod
    def disconnect(self) -> None:
        """Stop streaming if active and release all underlying resources."""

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
        """

    @abstractmethod
    def start_acquisition(self) -> None:
        """Begin streaming physiological data blocks."""

    @abstractmethod
    def stop_acquisition(self) -> None:
        """Stop streaming physiological data blocks."""

    @abstractmethod
    def read_block(self, apply_dsp: bool = True, timeout_s: float = 1.5) -> SampleBlock:
        """Read a single :class:`SampleBlock` from the device.

        Args:
            apply_dsp: When ``True``, apply configured calibrations and real-time filters.
            timeout_s: Maximum seconds to wait before raising :class:`DeviceTimeoutError`.

        Returns:
            The next acquired :class:`SampleBlock`.
        """

    def stream_blocks(
        self,
        max_blocks: int | None = None,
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
        excitation_hz: float = 16.0,
    ) -> dict[str, float]:
        """Measure electrode impedance (Ohms) for each impedance-capable channel.

        Args:
            num_blocks: Number of blocks to collect under impedance excitation.
            excitation_hz: Excitation tone frequency in Hz.

        Returns:
            Mapping from channel name to estimated impedance in Ohms.

        Raises:
            NotImplementedError: If the device does not support impedance measurement.
        """
        raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance measurement")


class BaseAcquisitionDevice(AcquisitionDevice):
    """Reusable base class implementing shared DSP, calibration, and impedance logic.

    Vendor adapters subclassing :class:`BaseAcquisitionDevice` only need to implement:
      * :attr:`capabilities`
      * :meth:`connect` and :meth:`disconnect`
      * :meth:`_apply_hardware_config`
      * :meth:`_read_raw_block`
      * Optional: :meth:`_start_hardware_stream`, :meth:`_stop_hardware_stream`,
        and :meth:`_set_hardware_impedance`.
    """

    def __init__(self) -> None:
        """Initialize internal channel, filter, calibration, and callback state."""
        self._configs: list[ChannelConfig] = []
        self._calibrations: dict[int, CalibrationTransform] = {}
        self._filters: dict[int, BlockFilter] = {}
        self._acquiring: bool = False
        self._impedance_enabled: bool = False
        self.on_patient_button = None
        self.on_trigger = None

    @property
    def active_configs(self) -> list[ChannelConfig]:
        """Return a shallow copy of the currently configured :class:`ChannelConfig` list."""
        return list(self._configs)

    def configure(
        self,
        channels: list[ChannelConfig],
        calibrations: dict[int, CalibrationTransform] | None = None,
    ) -> None:
        """Validate channel settings, construct real-time IIR filters, and configure hardware.

        Args:
            channels: Non-empty list of channel configurations.
            calibrations: Optional mapping from channel ID to calibration transform.

        Raises:
            DeviceConfigurationError: If ``channels`` is empty or references an unknown channel.
        """
        if not channels:
            raise DeviceConfigurationError("At least one ChannelConfig is required")
        caps = self.capabilities
        for cfg in channels:
            if cfg.channel_id not in caps.channels:
                raise DeviceConfigurationError(
                    f"Channel {cfg.channel_id} ({cfg.name}) is not present on {caps.vendor}/{caps.model}"
                )
        self._configs = list(channels)
        self._calibrations = dict(calibrations or {})
        self._filters.clear()

        needs_filter = any(
            c.enabled
            and c.sample_rate > 0
            and (c.hp_filter > 0 or c.lp_filter is not None or c.notch_hz is not None)
            for c in self._configs
        )
        if needs_filter:
            from psg.dsp import RealtimeIIRFilter

            for cfg in self._configs:
                if (
                    cfg.enabled
                    and cfg.sample_rate > 0
                    and (cfg.hp_filter > 0 or cfg.lp_filter is not None or cfg.notch_hz is not None)
                ):
                    self._filters[cfg.channel_id] = RealtimeIIRFilter(
                        sample_rate=cfg.sample_rate,
                        hp_hz=cfg.hp_filter if cfg.hp_filter > 0 else None,
                        lp_hz=cfg.lp_filter,
                        notch_hz=cfg.notch_hz,
                    )

        self._apply_hardware_config(self._configs)

    def start_acquisition(self) -> None:
        """Reset all per-channel filter states and start the underlying hardware stream."""
        for flt in self._filters.values():
            flt.reset()
        self._start_hardware_stream()
        self._acquiring = True

    def stop_acquisition(self) -> None:
        """Stop the underlying hardware stream if acquisition is active."""
        if self._acquiring:
            self._stop_hardware_stream()
            self._acquiring = False

    def read_block(self, apply_dsp: bool = True, timeout_s: float = 1.5) -> SampleBlock:
        """Read one raw block, fire event callbacks, and optionally apply DSP.

        Args:
            apply_dsp: Apply configured calibrations and real-time IIR filters when ``True``.
            timeout_s: Per-block timeout in seconds.

        Returns:
            Processed :class:`SampleBlock`.
        """
        block = self._read_raw_block(timeout_s=timeout_s)
        if block.patient_button and self.on_patient_button is not None:
            self.on_patient_button(block.timestamp_s)
        if block.triggers and self.on_trigger is not None:
            for trig in block.triggers:
                self.on_trigger(trig)

        if apply_dsp and (self._calibrations or self._filters):
            import numpy as np

            processed: dict[int, Any] = {}
            for cid, arr in block.channels.items():
                x = np.asarray(arr, dtype=np.float64)
                if cid in self._calibrations:
                    x = self._calibrations[cid].apply(x)
                if cid in self._filters:
                    x = self._filters[cid].process(x)
                processed[cid] = x
            block.channels = processed
        return block

    def stream_blocks(
        self,
        max_blocks: int | None = None,
        apply_dsp: bool = True,
        timeout_s: float = 1.5,
    ) -> Iterator[SampleBlock]:
        """Yield :class:`SampleBlock` instances while acquisition is active."""
        count = 0
        while self._acquiring and (max_blocks is None or count < max_blocks):
            yield self.read_block(apply_dsp=apply_dsp, timeout_s=timeout_s)
            count += 1

    def enable_impedance(self, enable: bool = True) -> None:
        """Toggle hardware impedance excitation mode if supported by capabilities."""
        if not self.capabilities.supports_impedance:
            raise NotImplementedError(f"{self.vendor}/{self.model} does not support impedance mode")
        self._set_hardware_impedance(enable)
        self._impedance_enabled = enable

    def measure_impedance(
        self,
        num_blocks: int = 16,
        excitation_hz: float = 16.0,
    ) -> dict[str, float]:
        """Collect raw blocks under excitation and estimate impedance in Ohms via FFT."""
        import numpy as np
        from psg.dsp import compute_impedance_fft

        was_enabled = self._impedance_enabled
        if not was_enabled:
            self.enable_impedance(True)
        try:
            caps = self.capabilities
            rates = {
                c.channel_id: c.sample_rate
                for c in self._configs
                if c.enabled and c.sample_rate > 0 and caps.channels[c.channel_id].supports_impedance
            }
            buffers: dict[int, list[Any]] = {}
            for _ in range(num_blocks):
                raw_block = self._read_raw_block(timeout_s=2.0)
                for cid in rates:
                    if cid in raw_block.channels:
                        buffers.setdefault(cid, []).append(
                            np.asarray(raw_block.channels[cid], dtype=np.float64)
                        )
            return {
                caps.channels[cid].name: compute_impedance_fft(
                    np.concatenate(chunks), sample_rate=rates[cid], excitation_hz=excitation_hz
                )
                for cid, chunks in buffers.items()
            }
        finally:
            if not was_enabled:
                self.enable_impedance(False)

    # --- Subclass extension hooks ----------------------------------------

    @abstractmethod
    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Push validated channel and rate settings to the hardware."""

    def _start_hardware_stream(self) -> None:
        """Optional hook invoked when :meth:`start_acquisition` is called."""

    def _stop_hardware_stream(self) -> None:
        """Optional hook invoked when :meth:`stop_acquisition` is called."""

    @abstractmethod
    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read one unfiltered, uncalibrated :class:`SampleBlock` from hardware."""

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Optional hook invoked by :meth:`enable_impedance`."""
        raise NotImplementedError(f"{self.vendor}/{self.model} does not implement impedance control")
