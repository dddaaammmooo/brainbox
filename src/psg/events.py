"""Assistive PSG event detectors: EEG arousals, cardiac ECG/HRV, and limb movements/PLM.

Algorithms follow AASM guidelines and compumedics-psg-studio conventions.
Intended for research/engineering prototyping and scoring assistance only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import percentile_filter, uniform_filter1d
from scipy.signal import butter, find_peaks, sosfiltfilt


def _find_runs(mask: NDArray[np.bool_]) -> list[tuple[int, int]]:
    """Return ``(start, end)`` index pairs for contiguous ``True`` runs in ``mask``."""
    m = np.asarray(mask, dtype=np.bool_)
    if m.size == 0:
        return []
    padded = np.concatenate(([False], m, [False]))
    diff = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(diff == 1)
    ends = np.flatnonzero(diff == -1)
    return [(int(s), int(e)) for s, e in zip(starts, ends)]


def _bridge_gaps(mask: NDArray[np.bool_], max_gap: int) -> NDArray[np.bool_]:
    """Fill ``False`` gaps of length ``<= max_gap`` between ``True`` runs."""
    out = np.asarray(mask, dtype=np.bool_).copy()
    if max_gap <= 0 or out.size == 0:
        return out
    runs = _find_runs(out)
    for (_, e1), (s2, _) in zip(runs, runs[1:]):
        if s2 - e1 <= max_gap:
            out[e1:s2] = True
    return out


# ============================================================================
# 1. EEG Cortical Arousal Detection (assistive)
# ============================================================================

@dataclass(frozen=True)
class ArousalEvent:
    """Candidate EEG cortical arousal event."""

    start_s: float
    duration_s: float
    baseline_index: float
    peak_index: float


def detect_arousals(
    eeg: NDArray[np.float64],
    sample_rate: float,
    hypnogram: Sequence[str] | None = None,
    epoch_s: float = 30.0,
    min_duration_s: float = 3.0,
    max_duration_s: float = 60.0,
    min_increase: float = 0.15,
    min_ratio: float = 1.5,
    preceding_sleep_s: float = 10.0,
) -> list[ArousalEvent]:
    """Detect candidate EEG arousals via short-time (theta+alpha+beta)/total power shift.

    Excludes sigma (12-15 Hz) so sleep spindles do not trigger false arousals.
    """
    x = np.nan_to_num(np.asarray(eeg, dtype=np.float64))
    fs = float(sample_rate)
    feat_rate = 2.0  # 2 Hz feature series (0.5 s hop, 2.0 s Hann window)
    win_n = int(round(2.0 * fs))
    hop_n = max(1, int(round(fs / feat_rate)))
    if x.size < win_n:
        return []

    win = np.hanning(win_n)
    freqs = np.fft.rfftfreq(win_n, d=1.0 / fs)
    total_mask = (freqs >= 0.5) & (freqs <= min(30.0, 0.5 * fs))
    fast_mask = ((freqs >= 4.0) & (freqs < 12.0)) | ((freqs >= 15.0) & (freqs <= min(30.0, 0.5 * fs)))

    n_frames = 1 + (x.size - win_n) // hop_n
    idx_series = np.zeros(n_frames, dtype=np.float64)
    for i in range(n_frames):
        seg = x[i * hop_n : i * hop_n + win_n]
        seg = (seg - np.mean(seg)) * win
        psd = np.abs(np.fft.rfft(seg)) ** 2
        tot = float(np.sum(psd[total_mask]))
        idx_series[i] = float(np.sum(psd[fast_mask]) / tot) if tot > 1e-20 else 0.0

    base_win = max(3, min(n_frames, int(60 * feat_rate)))
    base = percentile_filter(idx_series, 50.0, size=base_win, mode="nearest")
    mask = (idx_series - base >= min_increase) & (idx_series >= base * min_ratio)
    mask = _bridge_gaps(mask, int(round(1.0 * feat_rate)))

    hyp = list(hypnogram or [])

    def _wake_in(t0: float, t1: float) -> bool:
        """Return ``True`` if any epoch overlapping ``[t0, t1)`` is scored Wake."""
        if not hyp:
            return False
        e0 = max(0, int(np.floor(t0 / epoch_s)))
        e1 = min(len(hyp) - 1, int(np.floor(max(t1 - 1e-6, t0) / epoch_s)))
        return any(hyp[e] == "W" for e in range(e0, e1 + 1))

    events: list[ArousalEvent] = []
    last_end = -np.inf
    for s, e in _find_runs(mask):
        t0, t1 = s / feat_rate, e / feat_rate
        dur = t1 - t0
        if not (min_duration_s <= dur <= max_duration_s):
            continue
        if t0 < preceding_sleep_s or (t0 - last_end) < preceding_sleep_s:
            continue
        if _wake_in(t0 - preceding_sleep_s, t0):
            continue
        events.append(
            ArousalEvent(
                start_s=round(t0, 2),
                duration_s=round(dur, 2),
                baseline_index=round(float(base[s]), 3),
                peak_index=round(float(np.max(idx_series[s:e])), 3),
            )
        )
        last_end = t1
    return events


# ============================================================================
# 2. Cardiac / ECG Analysis (R-peaks, HR, HRV, Bradycardia / Tachycardia)
# ============================================================================

@dataclass(frozen=True)
class CardiacEvent:
    """Sustained bradycardia or tachycardia event."""

    kind: str  # "bradycardia" or "tachycardia"
    start_s: float
    duration_s: float
    mean_hr: float
    min_hr: float
    max_hr: float


@dataclass(frozen=True)
class CardiacSummary:
    """Whole-recording heart rate, HRV, and cardiac event summary."""

    mean_hr_bpm: float | None
    min_hr_bpm: float | None
    max_hr_bpm: float | None
    sdnn_ms: float | None
    rmssd_ms: float | None
    r_peak_count: int
    events: list[CardiacEvent]


def detect_r_peaks(ecg: NDArray[np.float64], sample_rate: float) -> NDArray[np.int64]:
    """Polarity-independent ECG R-peak detector (5-20 Hz bandpass + find_peaks)."""
    x = np.nan_to_num(np.asarray(ecg, dtype=np.float64))
    fs = float(sample_rate)
    if x.size < fs:
        return np.zeros(0, dtype=np.int64)
    hi = min(20.0, 0.45 * fs)
    sos = butter(3, (5.0, hi), btype="bandpass", fs=fs, output="sos")
    y = np.abs(sosfiltfilt(sos, x - np.mean(x)))
    ref = float(np.percentile(y, 99.0))
    if ref <= 0.0:
        return np.zeros(0, dtype=np.int64)
    peaks, _ = find_peaks(y, height=0.4 * ref, distance=max(1, int(0.25 * fs)))
    return peaks.astype(np.int64)


def analyze_cardiac(
    ecg: NDArray[np.float64] | None = None,
    ecg_rate: float | None = None,
    pulse: NDArray[np.float64] | None = None,
    pulse_rate: float | None = None,
    brady_bpm: float = 40.0,
    tachy_bpm: float = 90.0,
    sustained_s: float = 30.0,
) -> CardiacSummary:
    """Compute HR statistics, HRV (SDNN/RMSSD from ECG), and brady/tachycardia events."""
    hr_1hz = np.zeros(0, dtype=np.float64)
    r_count = 0
    sdnn_ms: float | None = None
    rmssd_ms: float | None = None

    if ecg is not None and ecg_rate and ecg.size >= ecg_rate:
        peaks = detect_r_peaks(ecg, ecg_rate)
        r_count = int(peaks.size)
        if peaks.size >= 3:
            t_peaks = peaks / float(ecg_rate)
            rr = np.diff(t_peaks)
            ok = (rr >= 60.0 / 250.0) & (rr <= 60.0 / 20.0)
            valid_rr = rr[ok]
            if valid_rr.size >= 2:
                sdnn_ms = round(float(np.std(valid_rr, ddof=1) * 1000.0), 1)
                rmssd_ms = round(float(np.sqrt(np.mean(np.diff(valid_rr) ** 2)) * 1000.0), 1)
                tm = (t_peaks[1:] + t_peaks[:-1])[ok] / 2.0
                n_sec = int(ecg.size // ecg_rate)
                grid = np.arange(n_sec, dtype=np.float64) + 0.5
                hr_1hz = np.interp(grid, tm, 60.0 / valid_rr, left=np.nan, right=np.nan)

    if hr_1hz.size == 0 and pulse is not None and pulse_rate and pulse.size > 0:
        p = np.asarray(pulse, dtype=np.float64).copy()
        p[(p < 20.0) | (p > 250.0)] = np.nan
        step = max(1, int(round(pulse_rate)))
        n_sec = p.size // step
        if n_sec > 0:
            hr_1hz = np.nanmean(p[: n_sec * step].reshape(n_sec, step), axis=1)

    valid_hr = hr_1hz[~np.isnan(hr_1hz)]
    if valid_hr.size == 0:
        return CardiacSummary(None, None, None, sdnn_ms, rmssd_ms, r_count, [])

    filled = np.nan_to_num(hr_1hz, nan=float(np.nanmedian(hr_1hz)))
    events: list[CardiacEvent] = []
    for kind, mask in (("bradycardia", filled < brady_bpm), ("tachycardia", filled > tachy_bpm)):
        for s, e in _find_runs(_bridge_gaps(mask, 2)):
            if (e - s) >= sustained_s:
                seg = hr_1hz[s:e]
                events.append(
                    CardiacEvent(
                        kind=kind,
                        start_s=float(s),
                        duration_s=float(e - s),
                        mean_hr=round(float(np.nanmean(seg)), 1),
                        min_hr=round(float(np.nanmin(seg)), 1),
                        max_hr=round(float(np.nanmax(seg)), 1),
                    )
                )
    events.sort(key=lambda ev: ev.start_s)

    return CardiacSummary(
        mean_hr_bpm=round(float(np.mean(valid_hr)), 1),
        min_hr_bpm=round(float(np.min(valid_hr)), 1),
        max_hr_bpm=round(float(np.max(valid_hr)), 1),
        sdnn_ms=sdnn_ms,
        rmssd_ms=rmssd_ms,
        r_peak_count=r_count,
        events=events,
    )


# ============================================================================
# 3. Limb Movement (LM) & Periodic Limb Movement (PLM) Detection
# ============================================================================

@dataclass(frozen=True)
class LimbMovementEvent:
    """Detected leg EMG limb movement, flagged as periodic (PLM) when in a series."""

    start_s: float
    duration_s: float
    is_plm: bool


def detect_limb_movements(
    leg_emg: NDArray[np.float64],
    sample_rate: float,
    unit: str = "V",
    resp_spans: Iterable[tuple[float, float]] = (),
    onset_uv: float = 8.0,
    offset_uv: float = 2.0,
) -> list[LimbMovementEvent]:
    """Detect AASM-style limb movements and PLM series (>=4 movements spaced 5-90s)."""
    scale = 1e6 if unit == "V" else (1e3 if unit == "mV" else 1.0)
    x = np.nan_to_num(np.asarray(leg_emg, dtype=np.float64)) * scale
    fs = float(sample_rate)
    if x.size < fs:
        return []

    hi = min(100.0, 0.45 * fs)
    sos = (
        butter(4, (10.0, hi), btype="bandpass", fs=fs, output="sos")
        if hi > 15.0
        else butter(4, min(10.0, 0.4 * fs), btype="highpass", fs=fs, output="sos")
    )
    y = sosfiltfilt(sos, x - np.mean(x))
    ms = uniform_filter1d(y * y, max(1, int(0.1 * fs)), mode="nearest")
    amp_uv = np.sqrt(np.maximum(ms, 0.0)) * np.sqrt(2.0)

    env_rate = 10
    step = max(1, int(round(fs / env_rate)))
    n_env = amp_uv.size // step
    if n_env < env_rate:
        return []
    env = amp_uv[: n_env * step].reshape(n_env, step).mean(axis=1)

    base_win = max(env_rate, min(env.size, 60 * env_rate))
    base = percentile_filter(env, 20.0, size=base_win, mode="nearest")

    above_off = _bridge_gaps(env > base + offset_uv, max(0, int(round(0.5 * env_rate)) - 1))
    onset = env > base + onset_uv

    raw_lms: list[tuple[float, float]] = []
    for s, e in _find_runs(above_off):
        on = np.flatnonzero(onset[s:e])
        if on.size == 0:
            continue
        start = s + int(on[0])
        dur = (e - start) / env_rate
        if 0.5 <= dur <= 10.0:
            raw_lms.append((start / env_rate, e / env_rate))

    if not raw_lms:
        return []

    resp = list(resp_spans)

    def _near_resp(s: float, e: float) -> bool:
        """Return ``True`` if limb movement ``[s, e]`` falls within 0.5 s of a respiratory event."""
        return any(s <= re + 0.5 and e >= rs - 0.5 for rs, re in resp)

    eligible = [i for i, (s, e) in enumerate(raw_lms) if not _near_resp(s, e)]
    plm_indices: set[int] = set()
    run: list[int] = []
    for idx in eligible:
        if not run:
            run = [idx]
        else:
            dt = raw_lms[idx][0] - raw_lms[run[-1]][0]
            if 5.0 <= dt <= 90.0:
                run.append(idx)
            else:
                if len(run) >= 4:
                    plm_indices.update(run)
                run = [idx]
    if len(run) >= 4:
        plm_indices.update(run)

    return [
        LimbMovementEvent(start_s=round(s, 2), duration_s=round(e - s, 2), is_plm=(i in plm_indices))
        for i, (s, e) in enumerate(raw_lms)
    ]
