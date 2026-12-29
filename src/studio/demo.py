"""A made-up night with known events, to try the program and to test the automatic scoring."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
from scipy import signal

from .study import EPOCH_S, Study

RATE = 256
#: Known breathing events: type, start, and duration in seconds.
TRUTH = [("obstructive", 900, 20), ("central", 1100, 18), ("hypopnea", 1300, 25), ("obstructive", 1500, 30)]
#: Stage from each epoch on.
PLAN = [(0, "W"), (10, "N1"), (16, "N2"), (56, "N3"), (76, "N2"), (90, "R"), (110, "N2")]


def make_demo(root: Path, minutes: int = 60) -> Study:
    """Create the study; the patient is called "Simulated night" so that nobody takes it for a real one."""
    names = [("F4", "eeg"), ("C4", "eeg"), ("O2", "eeg"), ("C3", "eeg"), ("M1", "eeg"), ("M2", "eeg"), ("E1", "eeg"),
             ("E2", "eeg"), ("EMG1", "eeg"), ("ECG", "bipolar"), ("Leg/L", "bipolar"), ("Leg/R", "bipolar"),
             ("Thor", "dc"), ("Abdo", "dc"), ("Pressure", "dc"), ("SpO2", "oximetry"), ("Pulse", "oximetry")]
    units = {"Pressure": "cmH2O", "SpO2": "%", "Pulse": "bpm"}
    study = Study.create(root, {"name": "Simulated night", "id": "DEMO"},
                         [{"name": n, "unit": units.get(n, "V"), "kind": k} for n, k in names], RATE,
                         dt.datetime.now() - dt.timedelta(minutes=minutes))
    rng = np.random.default_rng(1)
    n = minutes * 60 * RATE
    t = np.arange(n) / RATE
    stage = np.empty(minutes * 60 // EPOCH_S, dtype=object)
    for epoch, s in PLAN:
        stage[epoch:] = s
    #                      delta theta alpha sigma beta, in microvolts
    size = {"W": (4, 5, 22, 1, 7), "N1": (9, 16, 5, 1, 3), "N2": (20, 12, 4, 8, 2), "N3": (55, 10, 3, 2, 1),
            "R": (6, 9, 6, 1, 4)}
    bands = ((0.5, 4), (4, 8), (8, 12), (12, 15), (15, 30))
    per_epoch = EPOCH_S * RATE

    def noise(low: float, high: float) -> np.ndarray:
        """Noise of unit size in one frequency band."""
        x = signal.sosfilt(signal.butter(3, (low, high), "band", fs=RATE, output="sos"), rng.standard_normal(n))
        return x / x.std()

    gains = np.array([size[s] for s in stage], float)
    brain = sum(noise(*b) * np.repeat(gains[:, i], per_epoch) for i, b in enumerate(bands)) * 1e-6
    awake = np.repeat([1.0 if s == "W" else 0.1 if s == "R" else 0.4 for s in stage], per_epoch)
    eyes = noise(0.3, 1) * np.repeat([60.0 if s in "WR" else 4.0 for s in stage], per_epoch) * 1e-6
    beat = np.exp(-(((t % 0.95) - 0.3) ** 2) / 0.0003) * 1e-3
    breath = np.sin(2 * np.pi * 0.25 * t)
    flow, effort = np.ones(n), np.ones(n)
    spo2 = np.full(n, 96.0)
    for kind, start, duration in TRUTH:
        part = (t >= start) & (t < start + duration)
        flow[part] = 0.5 if kind == "hypopnea" else 0.02
        if kind == "central":
            effort[part] = 0.02
        s = t - start - 12
        spo2 -= 6 * np.clip(np.minimum(s / duration, (duration + 20 - s) / 20), 0, 1)
    legs = np.zeros(n)
    for k in range(6):
        legs[(t >= 2000 + 25 * k) & (t < 2002 + 25 * k)] = 60e-6
    small = [rng.standard_normal(n) * 1e-6 for _ in range(4)]
    data = {
        "F4": brain * 0.9 + small[0], "C4": brain + small[1], "O2": brain * 0.8 + small[2], "C3": brain + small[3],
        "M1": small[0] + beat * 0.02, "M2": small[1] + beat * 0.02, "E1": eyes + brain * 0.2, "E2": -eyes + brain * 0.2,
        "EMG1": noise(20, 90) * awake * 15e-6, "ECG": beat + small[0], "Leg/L": noise(20, 90) * (legs + 1e-6),
        "Leg/R": noise(20, 90) * 1e-6, "Thor": breath * effort * 0.3, "Abdo": np.roll(breath, 40) * effort * 0.25,
        "Pressure": breath * flow + rng.standard_normal(n) * 0.005, "SpO2": np.round(spo2),
        "Pulse": np.full(n, 63.0),
    }
    study.append(np.column_stack([data[name] for name, _ in names]))
    return study
