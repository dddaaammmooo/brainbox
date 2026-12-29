"""EEG signals: electrode positions, montages, maps, spectra, and the search for similar waveforms."""

from __future__ import annotations

import math
import re
from typing import Any, Sequence

import numpy as np
from scipy import signal

from .analysis import MARGIN_S, fill, filtered, runs
from .study import Study

#: Electrodes of the 10-20 system seen from above: x to the right ear, y to the nose, head radius 1.
POSITIONS: dict[str, tuple[float, float]] = {
    "Fp1": (-0.25, 0.76), "Fp2": (0.25, 0.76), "F7": (-0.65, 0.47), "F3": (-0.36, 0.41), "Fz": (0, 0.4),
    "F4": (0.36, 0.41), "F8": (0.65, 0.47), "T7": (-0.8, 0), "C3": (-0.4, 0), "Cz": (0, 0), "C4": (0.4, 0),
    "T8": (0.8, 0), "P7": (-0.65, -0.47), "P3": (-0.36, -0.41), "Pz": (0, -0.4), "P4": (0.36, -0.41),
    "P8": (0.65, -0.47), "O1": (-0.25, -0.76), "O2": (0.25, -0.76), "M1": (-1.05, -0.2), "M2": (1.05, -0.2),
}
EARS = ("M1", "M2")
SCALP = tuple(n for n in POSITIONS if n not in EARS)
_OLD_NAMES = {"T3": "T7", "T4": "T8", "T5": "P7", "T6": "P8", "A1": "M1", "A2": "M2"}
BANDS = {"delta": (0.5, 4), "theta": (4, 8), "alpha1": (8, 11), "alpha2": (11, 14), "beta1": (14, 25), "beta2": (25, 35)}
MAX_TRACES = 128


def _chain(*names: str) -> list[dict[str, str]]:
    """Neighbouring pairs along a line of electrodes."""
    return [{"a": a, "b": b, "label": f"{a}-{b}"} for a, b in zip(names, names[1:])]


def _against(ref: str, text: str) -> list[dict[str, str]]:
    """All scalp electrodes against one reference."""
    order = "Fp1 F7 T7 P7 F3 C3 P3 O1 Fz Cz Pz Fp2 F8 T8 P8 F4 C4 P4 O2".split()
    return [{"a": n, "b": ref, "label": f"{n}-{text}"} for n in order if n != ref]


_GAP = [{"a": "gap", "label": ""}]
_HEART = _GAP + [{"a": "ECG", "b": "", "label": "ECG", "group": "ECG"}]
#: Standard montages, built from the definitions of the 10-20 system.
MONTAGES: dict[str, list[dict[str, str]]] = {
    "Longitudinal bipolar": _chain("Fp1", "F7", "T7", "P7", "O1") + _GAP + _chain("Fp1", "F3", "C3", "P3", "O1") + _GAP
    + _chain("Fz", "Cz", "Pz") + _GAP + _chain("Fp2", "F4", "C4", "P4", "O2") + _GAP
    + _chain("Fp2", "F8", "T8", "P8", "O2") + _HEART,
    "Transverse bipolar": _chain("F7", "Fp1", "Fp2", "F8") + _GAP + _chain("F7", "F3", "Fz", "F4", "F8") + _GAP
    + _chain("T7", "C3", "Cz", "C4", "T8") + _GAP + _chain("P7", "P3", "Pz", "P4", "P8") + _GAP
    + _chain("P7", "O1", "O2", "P8") + _HEART,
    "Circumferential bipolar": _chain("Fp1", "F7", "T7", "P7", "O1", "O2", "P8", "T8", "F8", "Fp2", "Fp1") + _HEART,
    "Average reference": _against("AVG", "Av") + _HEART,
    "Linked ears reference": _against("EARS", "Ears") + _HEART,
    "Cz reference": _against("Cz", "Cz") + _HEART,
    "Laplacian": _against("LAP", "Lap") + _HEART,
    "As recorded": _against("", "Ref") + [{"a": n, "b": "", "label": f"{n}-Ref"} for n in EARS] + _HEART,
}


def canonical(name: str) -> str | None:
    """Return the 10-20 name of a channel, also for older names and for names in EDF files."""
    short = re.sub(r"^EEG[ _]?|[- ](REF|LE|AVG?)$", "", name.strip(), flags=re.I).upper()
    short = _OLD_NAMES.get(short, short)
    return next((n for n in POSITIONS if n.upper() == short), None)


def electrodes(study: Study) -> dict[str, str]:
    """Map 10-20 names to the names of the channels that were recorded."""
    found: dict[str, str] = {}
    for name in study.names:
        known = canonical(name)
        if known:
            found.setdefault(known, name)
    return found


def _weights(study: Study, a: str, b: str, derived: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """Return the channels of a trace with their factors, or ``None`` if one is missing."""
    known = electrodes(study)
    scalp = [n for n in SCALP if n in known]

    def part(name: str) -> dict[str, float] | None:
        """Resolve one side of the difference."""
        if name == "":
            return {}
        if name == "AVG":
            return {known[n]: 1 / len(scalp) for n in scalp}
        if name == "EARS":
            return {known[n]: 0.5 for n in EARS} if set(EARS) <= set(known) else None
        if name == "LAP":
            near = sorted((math.dist(POSITIONS[a], POSITIONS[n]), n) for n in scalp if n != a)[:4] if a in SCALP else []
            total = sum(1 / d for d, _ in near)
            return {known[n]: 1 / d / total for d, n in near} or None
        if name in derived:
            mixed = [(known.get(n, n), float(w)) for n, w in derived[name].items()]
            return dict(mixed) if all(n in study.names for n, _ in mixed) else None
        channel = known.get(name, name)
        return {channel: 1.0} if channel in study.names else None

    plus, minus = part(a), part(b)
    if not plus or minus is None:
        return None
    return {n: plus.get(n, 0) - minus.get(n, 0) for n in {**plus, **minus}}


def page(study: Study, traces: Sequence[dict[str, Any]], start: float, seconds: float,
         derived: dict[str, dict[str, float]] | None = None) -> np.ndarray:
    """Return a stretch of a montage, one row per trace; what was not recorded is NaN."""
    if len(traces) > MAX_TRACES or not 0 < seconds <= 3600:
        raise ValueError(f"choose at most {MAX_TRACES} traces and one hour")
    r = study.rate
    mixes = [_weights(study, str(t.get("a", "")), str(t.get("b") or ""), derived or {}) for t in traces]
    names = sorted({n for m in mixes if m for n in m})
    n, first = int(seconds * r), int(start * r)
    raw = study.read(names, first - MARGIN_S * r, first + n + MARGIN_S * r)
    out = np.full((len(traces), n), np.nan)
    for i, (t, mix) in enumerate(zip(traces, mixes)):
        if mix is None:
            continue
        x = raw[:, [names.index(k) for k in mix]] @ np.array(list(mix.values()))
        x = filtered(x, r, *(float(t.get(k) or 0) for k in ("hp", "lp", "notch")))[MARGIN_S * r:MARGIN_S * r + n]
        if t.get("dc") and np.isfinite(x).any():
            x = x - np.nanmean(x)
        out[i] = x
    return out


def _number(v: float) -> float | None:
    """Turn a value into JSON, which has no NaN."""
    return float(f"{v:.6g}") if math.isfinite(v) else None


def _head(study: Study, start: float, seconds: float, hp: float = 0.5, lp: float = 70) -> tuple[list[str], np.ndarray]:
    """Return the scalp electrodes against their average."""
    names = [n for n in SCALP if n in electrodes(study)]
    return names, page(study, [{"a": n, "b": "AVG", "hp": hp, "lp": lp} for n in names], start, seconds)


def voltage_maps(study: Study, start: float, count: int, interval: float) -> dict[str, Any]:
    """Return the voltage at each electrode, in microvolts, for a series of moments."""
    if not (1 <= count <= 200 and 0 < interval <= 10):
        raise ValueError("choose 1 to 200 maps, at most 10 s apart")
    names, x = _head(study, start, count * interval + 1 / study.rate)
    spots = [int(i * interval * study.rate) for i in range(count)]
    return {"electrodes": names, "times": [start + i * interval for i in range(count)],
            "frames": [[_number(v * 1e6) for v in x[:, s]] for s in spots]}


def _power(x: np.ndarray, rate: int) -> tuple[np.ndarray, np.ndarray]:
    """Power spectrum in microvolts squared per hertz; rows with gaps give NaN."""
    if x.shape[1] < rate // 2:
        raise ValueError("choose at least half a second")
    return signal.welch(x * 1e6, rate, nperseg=min(x.shape[1], 2 * rate), axis=1)


def band_maps(study: Study, start: float, seconds: float) -> dict[str, Any]:
    """Return the share of each frequency band at each electrode, and slow against fast activity."""
    names, x = _head(study, start, seconds)
    f, p = _power(x, study.rate)
    parts = np.array([p[:, (f >= lo) & (f < hi)].sum(axis=1) for lo, hi in BANDS.values()])
    share = 100 * parts / parts.sum(axis=0)
    slow_fast = parts[:2].sum(axis=0) / parts[2:].sum(axis=0)
    return {"electrodes": names, "ratio": {n: _number(slow_fast[i]) for i, n in enumerate(names)},
            "percent": {n: {b: _number(share[k, i]) for k, b in enumerate(BANDS)} for i, n in enumerate(names)}}


def spectrum(study: Study, traces: Sequence[dict[str, Any]], start: float, seconds: float,
             derived: dict[str, dict[str, float]] | None = None) -> dict[str, Any]:
    """Return the power spectrum of traces up to 50 Hz and the strongest frequency above 1.5 Hz."""
    f, p = _power(page(study, traces, start, seconds, derived), study.rate)
    p, f = p[:, f <= 50], f[f <= 50]
    return {"f": f.tolist(), "power": [[_number(v) for v in row] for row in p],
            "peak": [_number(f[f > 1.5][np.argmax(row[f > 1.5])]) if np.isfinite(row).all() else None for row in p]}


def coherence(study: Study, a: str, b: str, start: float, seconds: float) -> dict[str, Any]:
    """Compare two electrodes, and electrode ``a`` with all others in each band.

    The electrodes are taken as recorded: an average reference would itself add coherence.
    """
    names = [n for n in SCALP if n in electrodes(study)]
    if a not in names or b not in names:
        raise ValueError("choose two recorded electrodes")
    r = study.rate
    x = page(study, [{"a": n, "hp": 0.5} for n in names], start, seconds)
    f, c = signal.coherence(x[names.index(a)][None], x, r, nperseg=max(16, min(r, x.shape[1] // 3)), axis=1)
    c, f = c[:, f <= 50], f[f <= 50]
    means = {k: c[:, (f >= lo) & (f < hi)].mean(axis=1) for k, (lo, hi) in BANDS.items()}
    return {"f": f.tolist(), "coherence": [_number(v) for v in c[names.index(b)]],
            "bands": {k: {n: _number(m[i]) for i, n in enumerate(names)} for k, m in means.items()}}


def overview(study: Study, channel: str, columns: int) -> dict[str, Any]:
    """Return the spectrum (decibel) and amplitude of a channel over the whole study.

    Each column shows up to 4 s from the middle of its stretch, so that long studies open quickly.
    """
    name = electrodes(study).get(channel, channel)
    if name not in study.names:
        raise ValueError("this channel was not recorded")
    r, columns = study.rate, max(1, min(columns, 2000))
    width = max(r, min(4 * r, int(study.samples / columns)))
    rows = []
    for i in range(columns):
        a = int((i + 0.5) * study.samples / columns - width / 2)
        rows.append(study.read([name], a, a + width)[:, 0])
    x = np.array(rows)
    x = x - x.mean(axis=1, keepdims=True)
    f, p = signal.welch(x * 1e6, r, nperseg=r, axis=1)
    keep = (f >= 1) & (f <= 30)
    band = 10 * np.log10(p[:, keep] + 1e-3)
    return {"f": f[keep].tolist(), "power": [[_number(v) for v in row] for row in band],
            "amplitude": [_number(v) for v in x.std(axis=1) * 1e6]}


def find_similar(study: Study, traces: Sequence[dict[str, Any]], start: float, seconds: float,
                 correlation: float = 0.8, amplitude: float = 0.5, regions: list[list[float]] | None = None,
                 derived: dict[str, dict[str, float]] | None = None) -> list[dict[str, Any]]:
    """Find stretches that look like the chosen one in all traces together.

    ``correlation`` is the least similarity of shape; ``amplitude`` 0.5 accepts half to double the size.
    """
    if not 0.03 <= seconds <= 10:
        raise ValueError("choose a waveform of 0.03 to 10 seconds")
    used = [{**t, "hp": 1, "lp": 35} for t in traces if _weights(study, str(t.get("a", "")), str(t.get("b") or ""), derived or {})]
    if not used:
        raise ValueError("none of these traces was recorded")
    r = study.rate
    shape = np.nan_to_num(page(study, used, start, seconds, derived))
    shape -= shape.mean(axis=1, keepdims=True)
    size, n = math.sqrt((shape ** 2).sum()), shape.shape[1]
    found: list[dict[str, Any]] = []
    for lo, hi in regions if regions is not None else [[0, study.seconds]]:
        for a in np.arange(lo, hi, 300):
            length = min(300 + seconds, hi - a)
            if length <= seconds:
                continue
            x = np.array([fill(row) for row in page(study, used, a, length, derived)])
            product = sum(signal.fftconvolve(row, s[::-1], mode="valid") for row, s in zip(x, shape))
            box = np.ones((1, n))
            energy = (signal.fftconvolve(x ** 2, box, mode="valid", axes=1)
                      - signal.fftconvolve(x, box, mode="valid", axes=1) ** 2 / n).sum(axis=0)
            energy = np.sqrt(np.maximum(energy, 1e-24))
            likeness = np.where((energy > amplitude * size) & (energy * amplitude < size), product / (energy * size), 0)
            peaks, info = signal.find_peaks(np.pad(likeness, 1), height=correlation, distance=max(1, n))
            found += [{"start": round(a + (p - 1) / r, 3), "duration": round(seconds, 3),
                       "text": f"Similar {100 * h:.0f} %"} for p, h in zip(peaks, info["peak_heights"])]
    return found[:2000]


def oximetry_events(study: Study, below: float, hysteresis: float) -> list[dict[str, Any]]:
    """Find stretches with a low SpO2, which end when it has risen by the hysteresis above the limit."""
    if "SpO2" not in study.names:
        return []
    x = study.read(["SpO2"], step=study.rate)[:, 0]
    low, state = np.zeros(len(x), bool), False
    for i, v in enumerate(x):
        state = v < below + hysteresis if state else v < below
        low[i] = state
    return [{"start": float(a), "duration": float(b - a), "text": f"SpO2 {np.nanmin(x[a:b]):.0f} %"} for a, b in runs(low)]
