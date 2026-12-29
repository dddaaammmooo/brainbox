"""A made-up EEG with known sharp waves, to try the program and to test the analysis."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
from scipy import signal

from .eeg import POSITIONS
from .eeg_review import Review
from .study import Study

RATE = 256
SECONDS = 720
#: Times of the peaks of the simulated left temporal sharp waves.
SPIKES = [152.3, 161.8, 178.4, 195.1, 207.7, 231.2, 266.9, 283.5, 512.6, 540.4]
#: Eyes are closed in these stretches.
CLOSED = [(60, 120), (150, 300), (330, 700)]


def make_eeg_demo(root: Path) -> Study:
    """Create the study; the patient is called "Simulated EEG" so that nobody takes it for a real one."""
    names = [*POSITIONS, "ECG", "SpO2", "Pulse"]
    units = {"SpO2": "%", "Pulse": "bpm"}
    kinds = {"ECG": "bipolar", "SpO2": "oximetry", "Pulse": "oximetry"}
    study = Study.create(root, {"name": "Simulated EEG", "id": "DEMO-EEG"},
                         [{"name": n, "unit": units.get(n, "V"), "kind": kinds.get(n, "eeg")} for n in names], RATE,
                         dt.datetime.now() - dt.timedelta(seconds=SECONDS))
    rng = np.random.default_rng(2)
    n = SECONDS * RATE
    t = np.arange(n) / RATE

    def noise(low: float, high: float) -> np.ndarray:
        """Noise of unit size in one frequency band."""
        x = signal.sosfilt(signal.butter(2, (low, high), "band", fs=RATE, output="sos"), rng.standard_normal(n))
        return x / x.std()

    closed = np.zeros(n)
    for a, b in CLOSED:
        closed[(t >= a) & (t < b)] = 1
    closed = signal.fftconvolve(closed, np.ones(RATE // 2) / (RATE // 2), mode="same")
    alpha, slowing = noise(9.4, 10.6), noise(2.5, 4.5)
    breathing = np.interp(t, [360, 540, 600], [0, 1, 0])
    blink = np.zeros(n)
    for at in np.arange(3, SECONDS - 2, 4.3):
        if not any(a - 1 <= at < b + 1 for a, b in CLOSED):
            blink += np.exp(-((t - at) ** 2) / 0.012)
    sharp = np.zeros(n)
    for at in SPIKES:
        sharp += -np.exp(-((t - at) ** 2) / 0.0006) + 0.45 * np.exp(-((t - at - 0.11) ** 2) / 0.004)
    beat = np.exp(-(((t % 0.88) - 0.3) ** 2) / 0.0003)

    columns = []
    for name in names:
        if name == "SpO2":
            columns.append(np.full(n, 97.0))
        elif name == "Pulse":
            columns.append(np.full(n, 68.0))
        elif name == "ECG":
            columns.append(beat * 1e-3 + noise(1, 40) * 5e-6)
        else:
            x, y = POSITIONS[name]
            back, front = np.exp(-((y + 0.8) ** 2) / 0.35), np.exp(-((y - 0.95) ** 2) / 0.12)
            left = np.exp(-((x + 0.7) ** 2 + (y - 0.3) ** 2) / 0.12)
            ear = 0.3 if name in ("M1", "M2") else 1.0
            micro = (alpha * closed * 32 * back + slowing * breathing * 28 + blink * 140 * front + sharp * 95 * left) * ear
            micro = micro + noise(0.5, 4) * 6 * ear + noise(4, 8) * 4 * ear + noise(14, 30) * 3 * ear + rng.standard_normal(n)
            columns.append(micro * 1e-6)
    study.append(np.column_stack(columns))
    review = Review(study)
    notes = [(a, 0.0, "Eyes closed") for a, _ in CLOSED] + [(b, 0.0, "Eyes open") for _, b in CLOSED]
    for start, duration, text in [*notes, (360.0, 180.0, "Hyperventilation")]:
        review.apply({"op": "add", "event": {"kind": "annotation", "category": "Activation", "text": text, "start": start,
                                             "duration": duration}})
    return study
