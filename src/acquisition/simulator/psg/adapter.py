"""Vendor-agnostic synthetic PSG simulator implementing :class:`AcquisitionDevice`."""

from __future__ import annotations

import time

import numpy as np
from numpy.typing import NDArray

from ...interface import BaseAcquisitionDevice
from ...types import (
    BodyPosition,
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceTimeoutError,
    OximeterStatus,
    SampleBlock,
)

BLOCKS_PER_SECOND: int = 16  # so each block lasts 62.5 ms
MASTER_RATES: tuple[int, ...] = (256, 512, 1024, 2048)  # Hz
SYNC_PULSE_S: tuple[float, float] = (10.0, 10.25)  # start and end of the pulse on the trigger input
BUTTON_PRESS_S: float = 20.0  # start of the one block in which the patient button is down


def _build_simulator_capabilities() -> DeviceCapabilities:
    """Build the 36-channel synthetic PSG capability sheet."""
    eeg_rates = (0, 16, 32, 64, 128, 256, 512, 1024, 2048)
    eeg_ranges = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5)
    names_eeg = [
        "Fp1", "Fp2", "F7", "F3", "Fz", "F4", "F8",
        "T3", "C3", "Cz", "C4", "T4",
        "T5", "P3", "Pz", "P4", "T6",
        "O1", "O2", "A1", "A2", "E1", "E2",
    ]
    ch_map: dict[int, ChannelInfo] = {}
    for idx, name in enumerate(names_eeg):
        ch_map[idx] = ChannelInfo(
            id=idx,
            name=name,
            kind="eog" if name in ("E1", "E2") else "eeg",
            unit="V",
            supported_rates=eeg_rates,
            supports_impedance=True,
            ranges=eeg_ranges,
        )
    aux: list[tuple[int, str, str, str, tuple[int, ...], bool]] = [
        (48, "Resp Imp", "respiratory", "Ohm", (0, 16, 32, 64, 128, 256), False),
        (49, "Pressure", "respiratory", "cmH2O", (0, 16, 32, 64, 128, 256), False),
        (50, "Airflow", "respiratory", "V", (0, 16, 32, 64, 128, 256), False),
        (51, "Light", "dc", "lux", (0, 16, 32), False),
        (52, "Position", "discrete", "pos", (0, 16), False),
        (53, "SpO2", "oximetry", "%", (0, 16), False),
        (54, "Pulse", "oximetry", "bpm", (0, 16), False),
        (55, "Ox Status", "discrete", "state", (0, 16), False),
        (56, "Pleth", "oximetry", "V", (0, 16, 32, 64, 128, 256), False),
        (57, "ECG", "ecg", "V", eeg_rates, True),
        (58, "Chin EMG", "emg", "V", eeg_rates, True),
        (59, "Leg EMG", "emg", "V", eeg_rates, True),
        (76, "Trigger", "trigger", "N", eeg_rates, False),
    ]
    for cid, name, kind, unit, rates, imp in aux:
        ch_map[cid] = ChannelInfo(
            id=cid, name=name, kind=kind, unit=unit, supported_rates=rates, supports_impedance=imp
        )
    return DeviceCapabilities(
        vendor="Simulator",
        model="PSG-Synthetic",
        channels=ch_map,
        supported_rates=MASTER_RATES,
        supports_impedance=True,
        blocks_per_second=BLOCKS_PER_SECOND,
        serial="SIM-0001",
    )


class SimulatedPSGAdapter(BaseAcquisitionDevice):
    """Hardware-free synthetic PSG amplifier for development, demos, and CI.

    Synthesizes realistic multi-modal PSG traces:
      * EEG with Alpha-dominant wake (0-30 s) transitioning to Delta + sleep spindles (30+ s)
      * Airflow/Pressure breathing with two apnea windows and delayed SpO2 desaturations
      * ECG QRS complexes (~64 bpm), Leg EMG periodic limb movement bursts, and body position shifts
      * One pulse on the trigger input and one press of the patient button
      * 16 Hz excitation response on every electrode when impedance mode is active

    Every acquisition plays the same traces from the beginning.

    Attributes:
        realtime: Whether blocks are delivered at the pace of a live device instead of at once.
    """

    def __init__(self, realtime: bool = False, seed: int = 42) -> None:
        """Initialize the synthetic PSG simulator.

        Args:
            realtime: When ``True``, delivers 16 blocks per second to match live cadence.
            seed: Random number generator seed for deterministic test output.
        """
        super().__init__()
        self.realtime = realtime
        self._seed = seed
        self._rng = np.random.default_rng(seed)
        self._caps = _build_simulator_capabilities()
        self._started_s = 0.0
        self._t_cursor = 0.0

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return the simulator's :class:`DeviceCapabilities`."""
        return self._caps

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """No-op hardware configuration hook for the virtual simulator."""

    def _set_hardware_impedance(self, enable: bool) -> None:
        """No-op hook: :meth:`_synthesize` follows the state kept by the base class."""

    def _start_hardware_stream(self) -> None:
        """Rewind the synthetic traces to their beginning."""
        self._rng = np.random.default_rng(self._seed)
        self._t_cursor = 0.0
        self._started_s = time.monotonic()

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Generate the next 1/16th-second synthetic multi-channel :class:`SampleBlock`."""
        t0 = self._t_cursor
        t1 = t0 + 1.0 / BLOCKS_PER_SECOND
        if self.realtime:
            wait_s = self._started_s + t1 - time.monotonic()
            time.sleep(min(max(0.0, wait_s), timeout_s))
            if wait_s > timeout_s:
                raise DeviceTimeoutError("The next simulated block is not due yet")
        self._t_cursor = t1

        fastest = max(cfg.sample_rate for cfg in self._configs)
        master_rate = next(rate for rate in MASTER_RATES if rate >= fastest)
        channels = {}
        for cfg in self._configs:
            t = t0 + np.arange(cfg.sample_rate // BLOCKS_PER_SECOND) / cfg.sample_rate
            x = self._synthesize(cfg.channel_id, t)
            if cfg.input_range is not None:
                x = x.clip(-cfg.input_range, cfg.input_range)
            channels[cfg.channel_id] = x
        return self._make_block(
            channels,
            master_rate,
            master_rate // BLOCKS_PER_SECOND,
            dropped=0,
            markers=[(0, 1, "SyncPulse")] if t0 == SYNC_PULSE_S[0] else [],
            patient_button=t0 == BUTTON_PRESS_S,
            timestamp_s=self._started_s + t0,
        )

    def _synthesize(self, cid: int, t: NDArray[np.float64]) -> NDArray[np.float64]:
        """Synthesize physiological waveform values for channel ``cid`` at timestamps ``t``.

        Args:
            cid: Channel ID as in :attr:`capabilities`.
            t: Sample times in seconds since the start of acquisition.

        Returns:
            One value per time, in the unit of the channel.
        """
        noise = self._rng.normal(0.0, 1.0, size=t.size)
        if self._impedance_enabled and self._caps.channels[cid].supports_impedance:
            z_ohms = 3500.0 + (cid % 10) * 500.0
            v_peak = z_ohms * self.IMPEDANCE_TONE_CURRENT_A * np.sqrt(2.0)
            return v_peak * np.sin(2.0 * np.pi * self.IMPEDANCE_TONE_HZ * t) + 1e-6 * noise
        if cid <= 22:
            is_deep = (t >= 30.0).astype(np.float64)
            alpha = (1.0 - 0.7 * is_deep) * 35e-6 * np.sin(2.0 * np.pi * 10.0 * t + cid * 0.2)
            delta = (0.2 + 0.8 * is_deep) * 75e-6 * np.sin(2.0 * np.pi * 2.0 * t)
            spindle = is_deep * 18e-6 * np.sin(2.0 * np.pi * 13.5 * t)
            return alpha + delta + spindle + 5e-6 * noise
        if cid in (49, 50):
            breath = np.sin(2.0 * np.pi * 0.25 * t)
            apnea = ((t >= 20.0) & (t <= 34.0)) | ((t >= 65.0) & (t <= 78.0))
            return np.where(apnea, 0.05, 1.0) * breath + 0.03 * noise
        if cid == 53:
            d1 = 6.0 * np.exp(-0.5 * ((t - 38.0) / 4.5) ** 2)
            d2 = 8.0 * np.exp(-0.5 * ((t - 82.0) / 4.5) ** 2)
            return np.clip(97.0 - d1 - d2 + 0.15 * noise, 70.0, 100.0)
        if cid == 54:
            return 64.0 + 3.0 * np.sin(2.0 * np.pi * 0.25 * t) + 0.3 * noise
        if cid == 52:
            return np.where(t < 45.0, float(BodyPosition.SUPINE), float(BodyPosition.LEFT))
        if cid == 55:
            return np.full(t.size, float(OximeterStatus.GOOD))
        if cid == 76:
            return ((t >= SYNC_PULSE_S[0]) & (t < SYNC_PULSE_S[1])).astype(np.float64)
        if cid == 57:
            phase = np.mod(t, 0.9375)
            qrs = 1.5e-3 * np.exp(-0.5 * ((phase - 0.20) / 0.012) ** 2)
            t_wave = 0.3e-3 * np.exp(-0.5 * ((phase - 0.45) / 0.045) ** 2)
            return qrs + t_wave + 2e-5 * noise
        if cid == 59:
            plm_burst = (
                ((t >= 40.0) & (t <= 42.0))
                | ((t >= 52.0) & (t <= 54.0))
                | ((t >= 64.0) & (t <= 66.0))
                | ((t >= 76.0) & (t <= 78.0))
            )
            amp = np.where(plm_burst, 45e-6, 2e-6)
            return amp * np.sin(2.0 * np.pi * 35.0 * t) + 1.5e-6 * noise
        return 1e-5 * noise
