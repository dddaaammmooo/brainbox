"""Signal processing for the review window, and automatic draft scoring."""

from __future__ import annotations

from typing import Any

import numpy as np
from scipy import signal

from psg.dsp import compute_band_powers
from psg.events import detect_arousals, detect_limb_movements, detect_r_peaks

from .study import EPOCH_S, Study

SLOW = 8  # samples per second used for breathing and oximetry
MARGIN_S = 10  # extra signal on both sides, so that filters have settled inside the window


def fill(x: np.ndarray) -> np.ndarray:
    """Bridge missing samples by interpolation, because filters cannot handle NaN."""
    ok = np.isfinite(x)
    if ok.all():
        return x
    return np.interp(np.arange(len(x)), np.flatnonzero(ok), x[ok]) if ok.any() else np.zeros(len(x))


def filtered(x: np.ndarray, rate: float, hp: float = 0, lp: float = 0, notch: float = 0) -> np.ndarray:
    """Filter without phase shift; missing samples stay missing.

    The notch filter also removes the overtones of its frequency. It alone runs forward only: it needs no samples
    after the last one, so that mains hum does not ring at the newest edge of a live recording. It shifts only
    frequencies close to its own.
    """
    there = np.flatnonzero(np.isfinite(x))
    if len(there) < 30 or not (hp or lp or notch):
        return x
    part = slice(there[0], there[-1] + 1)
    y = fill(x[part])
    if notch and notch < rate / 2 - 5:
        tones = np.arange(notch, rate / 2 - 5, notch)  # mains hum has overtones; each notch is notch / 10 wide
        sos = np.vstack([signal.tf2sos(*signal.iirnotch(f, 10 * f / notch, rate)) for f in tones])
        y = signal.sosfilt(sos, y, zi=signal.sosfilt_zi(sos) * y[0])[0]
    parts = []
    if hp:
        parts.append(signal.butter(2, hp, "high", fs=rate, output="sos"))
    if lp and lp < rate / 2:
        parts.append(signal.butter(4, lp, fs=rate, output="sos"))
    if parts:
        y = signal.sosfiltfilt(np.vstack(parts), y, padtype="even", padlen=min(len(y) - 1, int(3 * rate)))
    out = np.full(len(x), np.nan)
    out[part] = np.where(np.isfinite(x[part]), y, np.nan)
    return out


def remove_ecg(x: np.ndarray, ecg: np.ndarray, rate: int) -> np.ndarray:
    """Subtract the average heartbeat artifact, found at the R peaks of the ECG, from a trace."""
    a, b = int(0.2 * rate), int(0.4 * rate)
    y = fill(x)
    peaks = [p for p in detect_r_peaks(fill(ecg), rate) if a <= p < len(y) - b]
    if len(peaks) < 5:
        return x
    beats = np.array([y[p - a:p + b] - y[p - a:p + b].mean() for p in peaks])
    shape = np.median(beats, axis=0) * signal.windows.tukey(a + b, 0.3)
    out = np.array(x)
    for p in peaks:
        out[p - a:p + b] -= shape
    return out


def phase_angle(thor: np.ndarray, abdo: np.ndarray, rate: int) -> np.ndarray:
    """Angle between chest and belly breathing: 0 degrees together, 180 degrees paradoxical."""
    pair = [signal.hilbert(filtered(fill(x), rate, 0.1, 1.0)) for x in (thor, abdo)]
    kernel = np.ones(4 * rate) / (4 * rate)
    cross = signal.fftconvolve(pair[0] * np.conj(pair[1]), kernel, mode="same")
    return np.abs(np.degrees(np.angle(cross)))


def trace(study: Study, spec: dict[str, Any], start: float, seconds: float) -> np.ndarray:
    """Return one display trace: a channel, a difference of two, or a derived signal."""
    r = study.rate
    lo, hi = int((start - MARGIN_S) * r), int((start + seconds + MARGIN_S) * r)
    kind, unit = spec.get("derive"), slice(MARGIN_S * r, MARGIN_S * r + int(seconds * r))
    if kind in ("sum", "phase"):
        if not {"Thor", "Abdo"} <= set(study.names):
            return np.full(int(seconds * r), np.nan)
        pair = study.read(["Thor", "Abdo"], lo, hi)
        x = pair.sum(axis=1) if kind == "sum" else phase_angle(pair[:, 0], pair[:, 1], r)
    else:
        if spec.get("channel") not in study.names or spec.get("ref") not in (None, "", *study.names):
            return np.full(int(seconds * r), np.nan)
        x = study.read([spec["channel"]], lo, hi)[:, 0]
        if spec.get("ref"):
            x = x - study.read([spec["ref"]], lo, hi)[:, 0]
        if spec.get("ecg_free") and "ECG" in study.names:
            x = remove_ecg(x, study.read(["ECG"], lo, hi)[:, 0], r)
    if kind != "phase":
        x = filtered(x, r, *(float(spec.get(k) or 0) for k in ("hp", "lp", "notch")))
    return x[unit]


def slow(study: Study, name: str) -> np.ndarray | None:
    """Whole recording of a channel at 8 samples per second, or ``None`` if it was not recorded."""
    if name not in study.names:
        return None
    step, parts, r = study.rate // SLOW, [], study.rate
    for a in range(0, study.samples, 600 * r):
        x = study.read([name], a, min(study.samples, a + 600 * r))[:, 0]
        x = x[: len(x) // step * step].reshape(-1, step)
        ok = np.isfinite(x)
        parts.append(np.where(ok.any(1), np.where(ok, x, 0).sum(1) / np.maximum(1, ok.sum(1)), np.nan))
    return np.concatenate(parts) if parts else np.zeros(0)


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Start and end of each stretch of true values."""
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(int), [0]])))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def envelope(x: np.ndarray) -> np.ndarray:
    """Size of the breaths of a slow trace."""
    y = filtered(fill(x), SLOW, 0.1, 1.0)
    return signal.fftconvolve(np.abs(signal.hilbert(y)), np.ones(3 * SLOW) / (3 * SLOW), mode="same")


def baseline(x: np.ndarray, seconds: int, percentile: float) -> np.ndarray:
    """Percentile of the preceding time, evaluated every 5 s."""
    hop, n = 5 * SLOW, seconds * SLOW
    points = np.arange(0, len(x), hop)
    values = [np.nanpercentile(x[max(0, p - n):p + hop], percentile) for p in points]
    return np.interp(np.arange(len(x)), points, values)


def breathing_events(flow: np.ndarray, efforts: list[np.ndarray]) -> list[dict[str, Any]]:
    """Find apneas (flow down 90 % for 10 s) and hypopneas (down 30 %) against the last two minutes.

    An apnea is central if breathing effort stops too, mixed if effort returns halfway.
    """
    size = envelope(flow)
    if not len(size) or size.max() <= 1e-12:
        return []
    ratio = size / np.maximum(baseline(size, 120, 75), size.max() * 1e-3)
    efforts = [e / np.maximum(baseline(e, 120, 75), max(e.max(), 1e-12) * 1e-3) for e in map(envelope, efforts)]
    found = []
    for a, b in runs(ratio < 0.7):
        if b - a < 10 * SLOW:
            continue
        deep = [q for q in runs(ratio[a:b] < 0.1) if q[1] - q[0] >= 8 * SLOW]
        kind = "hypopnea"
        if deep:
            kind = "obstructive"
            if efforts:
                p, q = a + deep[0][0], a + deep[-1][1]
                effort = np.max([e[p:q] for e in efforts], axis=0) < 0.2
                half = len(effort) // 2
                if effort.mean() > 0.7:
                    kind = "central"
                elif effort[:half].mean() > 0.6:
                    kind = "mixed"
        found.append({"type": kind, "start": a / SLOW, "duration": (b - a) / SLOW})
    return found


def desaturations(spo2: np.ndarray, drop: float = 3) -> list[dict[str, Any]]:
    """Find falls of SpO2 by at least ``drop`` points below the highest value of the last 90 s."""
    if not np.isfinite(spo2).any():
        return []
    x = fill(spo2)[::SLOW]
    top = np.array([x[max(0, i - 90):i + 1].max() for i in range(len(x))])
    found = []
    for a, b in runs(top - x >= drop):
        if b - a >= 3:
            begin = a
            while begin > 0 and x[begin] < top[a]:
                begin -= 1
            found.append({"type": "desaturation", "start": float(begin), "duration": float(b - begin)})
    return found


def draft_stages(study: Study, eeg: str, ref: str) -> list[str]:
    """Guess the stage of each epoch from fixed limits for brain, eye, and chin signals.

    Slow waves of 20 uV RMS or more make N3, alpha makes wake, spindles make N2; eye movements with a quiet
    chin make REM. The limits have only been tried on simulated signals.
    """
    hop, r, rows = 20 * EPOCH_S, study.rate, []
    total = study.epochs * EPOCH_S
    eyes = {"channel": "E1", "ref": "E2", "hp": 0.3, "lp": 5} if {"E1", "E2"} <= set(study.names) else None
    chin = {"channel": "EMG1", "hp": 10, "lp": 100, "notch": 50} if "EMG1" in study.names else None
    for a in range(0, total, hop):
        n = min(hop, total - a)
        brain, eye, muscle = (fill(trace(study, spec, a, n)).reshape(-1, EPOCH_S * r) if spec else [None] * (n // EPOCH_S)
                              for spec in ({"channel": eeg, "ref": ref, "hp": 0.3, "lp": 35}, eyes, chin))
        for b, e, m in zip(brain, eye, muscle):
            rows.append((compute_band_powers(b, r), float(np.std(b)), 0.0 if e is None else float(np.std(e)),
                         0.0 if m is None else float(np.std(m))))
    quiet = 2 * np.percentile([row[3] for row in rows], 10) if rows else 0
    stages = []
    for band, size, eye_size, muscle_size in rows:
        slow_wave = size * np.sqrt(band["delta"])
        if size < 1e-7:
            stages.append("U")
        elif slow_wave >= 20e-6 and band["delta"] > 0.75:
            stages.append("N3")
        elif band["alpha"] >= 0.4 or band["beta"] >= 0.35:
            stages.append("W")
        elif eye_size >= 25e-6 and muscle_size <= quiet and band["sigma"] < 0.05:
            stages.append("R")
        elif band["sigma"] >= 0.05 or band["delta"] >= 0.5:
            stages.append("N2")
        else:
            stages.append("N1")
    return stages


def auto_score(study: Study) -> tuple[list[str], list[dict[str, Any]]]:
    """Return draft stages and events for the whole recording."""
    r = study.rate
    eeg, ref = next(((a, b) for a, b in (("C4", "M1"), ("C3", "M2")) if {a, b} <= set(study.names)), (None, None))
    stages: list[str] = []
    events: list[dict[str, Any]] = []
    if eeg:
        stages, hop = draft_stages(study, eeg, ref), 20 * EPOCH_S
        for a in range(0, study.epochs * EPOCH_S, hop):
            x = trace(study, {"channel": eeg, "ref": ref, "hp": 0.3, "lp": 35}, a,
                      min(hop, study.epochs * EPOCH_S - a))
            x = fill(x)
            hyp = stages[a // EPOCH_S:(a + hop) // EPOCH_S]
            events += [{"type": "arousal", "start": a + e.start_s, "duration": e.duration_s}
                       for e in detect_arousals(x, r, hypnogram=hyp, epoch_s=EPOCH_S)]
    flow = next((x for x in (slow(study, n) for n in ("Pressure", "Airflow")) if x is not None and len(x)), None)
    if flow is not None:
        efforts = [x for x in (slow(study, n) for n in ("Thor", "Abdo")) if x is not None]
        events += breathing_events(flow, efforts)
    spo2 = slow(study, "SpO2")
    if spo2 is not None:
        events += desaturations(spo2)
    for name in ("Leg/L", "Leg/R"):
        if name in study.names and study.samples > r * 10:
            for a in range(0, int(study.seconds), 600):
                x = trace(study, {"channel": name, "hp": 10, "lp": 100, "notch": 50}, a,
                          min(600, int(study.seconds) - a))
                events += [{"type": "limb", "start": a + e.start_s, "duration": e.duration_s, "side": name}
                           for e in detect_limb_movements(fill(x), r, unit="V")]
    limit = study.seconds
    return stages, [dict(e, start=min(e["start"], limit), auto=True) for e in events]


def trends(study: Study) -> dict[str, list[float | None]]:
    """Mean and lowest SpO2, pulse, and breathing rate for each epoch, for the overview."""
    n, size, out = study.epochs, EPOCH_S * SLOW, {}

    def per_epoch(x: np.ndarray, how: Any) -> list[float | None]:
        """Summarize the valid samples of each epoch."""
        rows = (x[i * size:(i + 1) * size] for i in range(n))
        return [round(float(how(v[np.isfinite(v)])), 1) if np.isfinite(v).any() else None for v in rows]

    for key, name, how in (("spo2", "SpO2", np.mean), ("spo2_low", "SpO2", np.min), ("pulse", "Pulse", np.mean)):
        x = slow(study, name)
        if x is not None:
            out[key] = per_epoch(x, how)
    thor = slow(study, "Thor")
    if thor is not None and n:
        y = filtered(fill(thor), SLOW, 0.1, 1.0)
        out["breaths"] = per_epoch(y, lambda v: 2.0 * np.sum((v[:-1] < 0) & (v[1:] >= 0)))
    return out


def split_advice(stats: dict[str, Any], limits: dict[str, float]) -> dict[str, Any]:
    """Check the criteria for starting treatment in a split-night study."""
    values = {
        "sleep_min": stats["sleep"]["tst_min"], "rem_min": stats["sleep"]["stage_minutes"].get("R", 0.0),
        "ahi": stats["ahi"], "spo2_low": stats["oxygen"]["low"],
    }
    checks = {}
    for key, limit in limits.items():
        v = values[key]
        met = v is not None and (v <= limit if key == "spo2_low" else v >= limit)
        checks[key] = {"value": v, "limit": limit, "met": bool(met)}
    return {"checks": checks, "met": bool(checks) and all(c["met"] for c in checks.values())}
