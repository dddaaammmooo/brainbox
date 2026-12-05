"""Vendor-agnostic DSP filtering, FFT impedance calculation, and PSG epoch analysis."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy import signal

from acquisition.types import BodyPosition
from .events import (
    ArousalEvent,
    CardiacSummary,
    LimbMovementEvent,
    analyze_cardiac,
    detect_arousals,
    detect_limb_movements,
)
from .sleep import SleepStats, compute_sleep_stats, estimate_hypnogram_from_bands

EEG_BANDS: dict[str, tuple[float, float]] = {
    "delta": (0.5, 4.0),
    "theta": (4.0, 8.0),
    "alpha": (8.0, 12.0),
    "sigma": (12.0, 15.0),
    "beta": (15.0, 30.0),
}


class RealtimeIIRFilter:
    """Stateful second-order-section (SOS) Butterworth + optional notch filter."""

    def __init__(
        self,
        sample_rate: float,
        hp_hz: float | None = None,
        lp_hz: float | None = None,
        notch_hz: float | None = None,
        order: int = 4,
        notch_q: float = 30.0,
    ) -> None:
        """Design a cascaded SOS Butterworth and optional notch filter."""
        self.sample_rate = float(sample_rate)
        nyq = 0.5 * self.sample_rate
        sections: list[NDArray[np.float64]] = []

        valid_hp = hp_hz is not None and 0.0 < hp_hz < nyq
        valid_lp = lp_hz is not None and 0.0 < lp_hz < nyq

        if valid_hp and valid_lp and hp_hz < lp_hz:  # type: ignore[operator]
            sections.append(
                signal.butter(order, [hp_hz / nyq, lp_hz / nyq], btype="bandpass", output="sos")  # type: ignore[operator]
            )
        elif valid_hp:
            sections.append(signal.butter(order, hp_hz / nyq, btype="highpass", output="sos"))  # type: ignore[operator]
        elif valid_lp:
            sections.append(signal.butter(order, lp_hz / nyq, btype="lowpass", output="sos"))  # type: ignore[operator]

        if notch_hz is not None and 0.0 < notch_hz < nyq:
            b, a = signal.iirnotch(notch_hz, notch_q, fs=self.sample_rate)
            sections.append(signal.tf2sos(b, a))

        self._sos: NDArray[np.float64] | None = np.vstack(sections) if sections else None
        self._zi: NDArray[np.float64] | None = (
            signal.sosfilt_zi(self._sos) if self._sos is not None else None
        )
        self._initialized = False

    def process(self, block: NDArray[np.float64]) -> NDArray[np.float64]:
        """Filter a 1D block of samples while preserving filter delay state."""
        x = np.asarray(block, dtype=np.float64)
        if self._sos is None or x.size == 0:
            return x.copy()
        if not self._initialized:
            assert self._zi is not None
            self._zi = self._zi * x[0]
            self._initialized = True
        y, self._zi = signal.sosfilt(self._sos, x, zi=self._zi)
        return y

    def reset(self) -> None:
        """Reset internal SOS filter delay state for a fresh stream."""
        if self._sos is not None:
            self._zi = signal.sosfilt_zi(self._sos)
        self._initialized = False


def compute_impedance_fft(
    samples: NDArray[np.float64],
    sample_rate: float,
    excitation_hz: float = 16.0,
    excitation_current_a: float = 1.0e-6,
    window: str = "hann",
) -> float:
    """Estimate electrode impedance (Ohms) via windowed FFT magnitude at ``excitation_hz``."""
    x = np.asarray(samples, dtype=np.float64)
    n = x.size
    if n < 8 or excitation_current_a <= 0.0:
        return float("inf")
    x = x - np.mean(x)
    win = signal.get_window(window, n)
    coherent_gain = np.sum(win)
    spectrum = np.fft.rfft(x * win)
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    bin_idx = int(np.argmin(np.abs(freqs - excitation_hz)))
    v_peak = (2.0 * np.abs(spectrum[bin_idx])) / coherent_gain
    v_rms = v_peak / np.sqrt(2.0)
    return float(v_rms / excitation_current_a)


def compute_band_powers(
    eeg: NDArray[np.float64],
    sample_rate: float,
    bands: dict[str, tuple[float, float]] | None = None,
) -> dict[str, float]:
    """Compute relative EEG spectral band powers via Welch's method."""
    x = np.asarray(eeg, dtype=np.float64)
    active_bands = bands or EEG_BANDS
    if x.size < 16:
        return {name: 0.0 for name in active_bands}
    nperseg = min(x.size, int(sample_rate * 4))
    freqs, psd = signal.welch(x, fs=sample_rate, nperseg=nperseg)
    total_mask = (freqs >= 0.5) & (freqs <= min(30.0, 0.5 * sample_rate))
    total_power = float(np.trapezoid(psd[total_mask], freqs[total_mask])) if np.any(total_mask) else 0.0
    if total_power <= 1e-20:
        return {name: 0.0 for name in active_bands}
    result: dict[str, float] = {}
    for name, (f_lo, f_hi) in active_bands.items():
        mask = (freqs >= f_lo) & (freqs < f_hi)
        band_p = float(np.trapezoid(psd[mask], freqs[mask])) if np.any(mask) else 0.0
        result[name] = band_p / total_power
    return result


@dataclass(frozen=True)
class RespiratoryEvent:
    """Detected apnea or hypopnea candidate event."""

    start_s: float
    end_s: float
    duration_s: float
    kind: str
    amplitude_drop_pct: float


def detect_respiratory_events(
    airflow: NDArray[np.float64],
    sample_rate: float,
    min_duration_s: float = 10.0,
    hypopnea_drop: float = 0.30,
    apnea_drop: float = 0.90,
) -> list[RespiratoryEvent]:
    """Heuristic respiratory event detector on an airflow trace."""
    x = np.asarray(airflow, dtype=np.float64)
    if x.size < int(sample_rate * min_duration_s):
        return []
    win_samples = max(1, int(sample_rate * 2.0))
    kernel = np.ones(win_samples, dtype=np.float64) / win_samples
    envelope = np.sqrt(np.convolve(x * x, kernel, mode="same"))
    baseline = float(np.percentile(envelope, 80))
    if baseline <= 1e-12:
        return []

    drop_ratio = 1.0 - (envelope / baseline)
    below = drop_ratio >= hypopnea_drop

    events: list[RespiratoryEvent] = []
    idx = 0
    n = below.size
    while idx < n:
        if not below[idx]:
            idx += 1
            continue
        start = idx
        while idx < n and below[idx]:
            idx += 1
        end = idx
        dur = (end - start) / sample_rate
        if dur >= min_duration_s:
            peak_drop = float(np.max(drop_ratio[start:end]))
            kind = "apnea" if peak_drop >= apnea_drop else "hypopnea"
            events.append(
                RespiratoryEvent(
                    start_s=start / sample_rate,
                    end_s=end / sample_rate,
                    duration_s=dur,
                    kind=kind,
                    amplitude_drop_pct=min(100.0, peak_drop * 100.0),
                )
            )
    return events


def count_spo2_desaturations(
    spo2: NDArray[np.float64],
    sample_rate: float,
    drop_pct: float = 3.0,
    min_duration_s: float = 5.0,
) -> int:
    """Count sustained SpO2 desaturation events (>= ``drop_pct``% below baseline)."""
    x = np.asarray(spo2, dtype=np.float64)
    valid = x[(x >= 50.0) & (x <= 100.0)]
    if valid.size < int(sample_rate * min_duration_s):
        return 0
    baseline = float(np.percentile(valid, 90))
    desat = (x >= 50.0) & ((baseline - x) >= drop_pct)
    count = 0
    idx = 0
    n = desat.size
    min_samples = int(sample_rate * min_duration_s)
    while idx < n:
        if not desat[idx]:
            idx += 1
            continue
        start = idx
        while idx < n and desat[idx]:
            idx += 1
        if (idx - start) >= min_samples:
            count += 1
    return count


@dataclass(frozen=True)
class EpochSummary:
    """30-second PSG epoch summary."""

    epoch_index: int
    start_s: float
    duration_s: float
    eeg_bands: dict[str, float]
    dominant_band: str
    mean_spo2: float | None
    min_spo2: float | None
    mean_pulse_bpm: float | None
    body_position: str | None


@dataclass(frozen=True)
class PSGAnalysisReport:
    """Whole-recording PSG summary report."""

    duration_s: float
    epoch_count: int
    epochs: list[EpochSummary]
    respiratory_events: list[RespiratoryEvent]
    estimated_ahi: float
    desaturation_count: int
    estimated_odi: float
    desaturation_count_4pct: int
    estimated_odi_4pct: float
    mean_spo2: float | None
    min_spo2: float | None
    pct_time_spo2_below_90: float | None
    pct_time_spo2_below_88: float | None
    mean_pulse_bpm: float | None
    position_percentages: dict[str, float]
    sleep_stats: SleepStats | None = None
    arousals: list[ArousalEvent] = ()  # type: ignore[assignment]
    arousal_index: float = 0.0
    cardiac: CardiacSummary | None = None
    limb_movements: list[LimbMovementEvent] = ()  # type: ignore[assignment]
    plm_index: float = 0.0


def analyze_psg_recording(
    eeg: NDArray[np.float64],
    eeg_rate: float,
    airflow: NDArray[np.float64] | None = None,
    airflow_rate: float | None = None,
    spo2: NDArray[np.float64] | None = None,
    spo2_rate: float | None = None,
    pulse: NDArray[np.float64] | None = None,
    pulse_rate: float | None = None,
    position: NDArray[np.float64] | None = None,
    position_rate: float | None = None,
    ecg: NDArray[np.float64] | None = None,
    ecg_rate: float | None = None,
    leg_emg: NDArray[np.float64] | None = None,
    leg_emg_rate: float | None = None,
    epoch_duration_s: float = 30.0,
) -> PSGAnalysisReport:
    """Run essential PSG analysis across 30-second epochs and whole-recording metrics."""
    duration_s = float(eeg.size / eeg_rate) if eeg_rate > 0 else 0.0
    n_epochs = max(1, int(duration_s // epoch_duration_s)) if duration_s > 0 else 0
    epochs: list[EpochSummary] = []

    for ep in range(n_epochs):
        t0 = ep * epoch_duration_s
        t1 = min(duration_s, (ep + 1) * epoch_duration_s)
        e_seg = eeg[int(t0 * eeg_rate) : int(t1 * eeg_rate)]
        bands = compute_band_powers(e_seg, eeg_rate)
        dominant = max(bands, key=bands.get) if bands else "unknown"  # type: ignore[arg-type]

        ep_mean_spo2 = ep_min_spo2 = ep_mean_pulse = None
        ep_pos: str | None = None

        if spo2 is not None and spo2_rate:
            s_seg = spo2[int(t0 * spo2_rate) : int(t1 * spo2_rate)]
            s_valid = s_seg[(s_seg >= 50.0) & (s_seg <= 100.0)]
            if s_valid.size:
                ep_mean_spo2 = float(np.mean(s_valid))
                ep_min_spo2 = float(np.min(s_valid))

        if pulse is not None and pulse_rate:
            p_seg = pulse[int(t0 * pulse_rate) : int(t1 * pulse_rate)]
            p_valid = p_seg[(p_seg >= 30.0) & (p_seg <= 220.0)]
            if p_valid.size:
                ep_mean_pulse = float(np.mean(p_valid))

        if position is not None and position_rate:
            pos_seg = position[int(t0 * position_rate) : int(t1 * position_rate)]
            if pos_seg.size:
                mode_val = int(np.round(np.median(pos_seg)))
                try:
                    ep_pos = BodyPosition(mode_val).name.title()
                except ValueError:
                    ep_pos = f"Pos({mode_val})"

        epochs.append(
            EpochSummary(
                epoch_index=ep,
                start_s=t0,
                duration_s=t1 - t0,
                eeg_bands=bands,
                dominant_band=dominant,
                mean_spo2=ep_mean_spo2,
                min_spo2=ep_min_spo2,
                mean_pulse_bpm=ep_mean_pulse,
                body_position=ep_pos,
            )
        )

    hypnogram = estimate_hypnogram_from_bands([ep.eeg_bands for ep in epochs])
    sleep_stats = compute_sleep_stats(hypnogram, epoch_s=epoch_duration_s) if epochs else None

    resp_events = (
        detect_respiratory_events(airflow, airflow_rate)
        if airflow is not None and airflow_rate
        else []
    )
    hours = sleep_stats.denominator_hours if (sleep_stats and sleep_stats.denominator_hours > 0) else (duration_s / 3600.0 if duration_s > 0 else 0.0)
    estimated_ahi = (len(resp_events) / hours) if hours > 0 else 0.0

    desats_3 = (
        count_spo2_desaturations(spo2, spo2_rate, drop_pct=3.0)
        if spo2 is not None and spo2_rate
        else 0
    )
    desats_4 = (
        count_spo2_desaturations(spo2, spo2_rate, drop_pct=4.0)
        if spo2 is not None and spo2_rate
        else 0
    )
    estimated_odi = (desats_3 / hours) if hours > 0 else 0.0
    estimated_odi_4 = (desats_4 / hours) if hours > 0 else 0.0

    arousals = detect_arousals(eeg, eeg_rate, hypnogram=hypnogram, epoch_s=epoch_duration_s)
    arousal_index = (len(arousals) / hours) if hours > 0 else 0.0

    cardiac = analyze_cardiac(ecg=ecg, ecg_rate=ecg_rate, pulse=pulse, pulse_rate=pulse_rate)

    resp_spans = [(ev.start_s, ev.end_s) for ev in resp_events]
    limb_movements = (
        detect_limb_movements(leg_emg, leg_emg_rate, unit="V", resp_spans=resp_spans)
        if leg_emg is not None and leg_emg_rate
        else []
    )
    plm_count = sum(1 for m in limb_movements if m.is_plm)
    plm_index = (plm_count / hours) if hours > 0 else 0.0

    mean_spo2 = min_spo2 = pct_below_90 = pct_below_88 = None
    if spo2 is not None and spo2.size:
        s_valid = spo2[(spo2 >= 50.0) & (spo2 <= 100.0)]
        if s_valid.size:
            mean_spo2 = float(np.mean(s_valid))
            min_spo2 = float(np.min(s_valid))
            pct_below_90 = float(np.mean(s_valid < 90.0) * 100.0)
            pct_below_88 = float(np.mean(s_valid < 88.0) * 100.0)

    mean_pulse = None
    if pulse is not None and pulse.size:
        p_valid = pulse[(pulse >= 30.0) & (pulse <= 220.0)]
        if p_valid.size:
            mean_pulse = float(np.mean(p_valid))

    pos_pct: dict[str, float] = {}
    if position is not None and position.size:
        rounded = np.round(position).astype(int)
        for pos_enum in BodyPosition:
            frac = float(np.mean(rounded == int(pos_enum)) * 100.0)
            if frac > 0.0:
                pos_pct[pos_enum.name.title()] = round(frac, 1)

    return PSGAnalysisReport(
        duration_s=duration_s,
        epoch_count=len(epochs),
        epochs=epochs,
        respiratory_events=resp_events,
        estimated_ahi=estimated_ahi,
        desaturation_count=desats_3,
        estimated_odi=estimated_odi,
        desaturation_count_4pct=desats_4,
        estimated_odi_4pct=estimated_odi_4,
        mean_spo2=mean_spo2,
        min_spo2=min_spo2,
        pct_time_spo2_below_90=pct_below_90,
        pct_time_spo2_below_88=pct_below_88,
        mean_pulse_bpm=mean_pulse,
        position_percentages=pos_pct,
        sleep_stats=sleep_stats,
        arousals=arousals,
        arousal_index=arousal_index,
        cardiac=cardiac,
        limb_movements=limb_movements,
        plm_index=plm_index,
    )
