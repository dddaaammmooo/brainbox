"""Sleep architecture statistics and assistive hypnogram estimation (30s epochs).

Definitions aligned with AASM and compumedics-psg-studio:
  * TIB: Time in Bed (lights off -> lights on, or full recording).
  * TST: Total Sleep Time (N1 + N2 + N3 + R epochs inside TIB).
  * Sleep Efficiency: TST / TIB * 100.
  * Sleep Latency: lights off -> first sleep epoch.
  * REM Latency: first sleep epoch -> first R epoch.
  * WASO: Wake after sleep onset inside TIB.
  * Awakenings: transitions from sleep to W inside TIB.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

STAGES = ("W", "N1", "N2", "N3", "R", "U")
SLEEP_STAGES = frozenset({"N1", "N2", "N3", "R"})


@dataclass(frozen=True)
class SleepStats:
    """Standard PSG sleep architecture summary."""

    tib_min: float
    tst_min: float
    sleep_efficiency_pct: float
    sleep_latency_min: float | None
    rem_latency_min: float | None
    waso_min: float
    awakenings: int
    stage_minutes: dict[str, float]
    stage_percentages: dict[str, float]
    hypnogram: list[str]

    @property
    def denominator_hours(self) -> float:
        """TST in hours when sleep is scored, otherwise TIB in hours."""
        mins = self.tst_min if self.tst_min > 0 else self.tib_min
        return mins / 60.0


def estimate_hypnogram_from_bands(
    epoch_bands: Sequence[dict[str, float]],
) -> list[str]:
    """Assistive heuristic stage classifier from 30s relative EEG band powers.

    Intended as a scoring assistant / demo heuristic, not a clinical scorer.
    """
    hyp: list[str] = []
    for bands in epoch_bands:
        delta = bands.get("delta", 0.0)
        theta = bands.get("theta", 0.0)
        alpha = bands.get("alpha", 0.0)
        sigma = bands.get("sigma", 0.0)
        beta = bands.get("beta", 0.0)
        total = delta + theta + alpha + sigma + beta
        if total <= 1e-9:
            hyp.append("U")
        elif alpha >= 0.45 or beta >= 0.35:
            hyp.append("W")
        elif delta >= 0.50:
            hyp.append("N3")
        elif sigma >= 0.04 or delta >= 0.25:
            hyp.append("N2")
        elif theta >= 0.25:
            hyp.append("N1")
        else:
            hyp.append("R")
    return hyp


def compute_sleep_stats(
    hypnogram: Sequence[str],
    epoch_s: float = 30.0,
) -> SleepStats:
    """Compute TIB, TST, efficiency, latencies, WASO, awakenings, and stage breakdown."""
    hyp = [s if s in STAGES else "U" for s in hypnogram]
    n = len(hyp)
    ep_min = epoch_s / 60.0
    tib_min = n * ep_min

    stage_counts = {s: 0 for s in STAGES}
    for s in hyp:
        stage_counts[s] += 1

    sleep_indices = [i for i, s in enumerate(hyp) if s in SLEEP_STAGES]
    rem_indices = [i for i, s in enumerate(hyp) if s == "R"]

    tst_min = len(sleep_indices) * ep_min
    eff = (tst_min / tib_min * 100.0) if tib_min > 0 else 0.0

    sleep_latency: float | None = None
    rem_latency: float | None = None
    waso_min = 0.0
    awakenings = 0

    if sleep_indices:
        first_sleep = sleep_indices[0]
        sleep_latency = first_sleep * ep_min
        if rem_indices:
            rem_latency = max(0.0, (rem_indices[0] - first_sleep) * ep_min)
        waso_epochs = sum(1 for s in hyp[first_sleep:] if s == "W")
        waso_min = waso_epochs * ep_min
        for i in range(first_sleep + 1, n):
            if hyp[i] == "W" and hyp[i - 1] in SLEEP_STAGES:
                awakenings += 1

    stage_minutes = {s: round(stage_counts[s] * ep_min, 2) for s in STAGES}
    stage_pct: dict[str, float] = {}
    for s in STAGES:
        denom = tst_min if s in SLEEP_STAGES else tib_min
        stage_pct[s] = round((stage_minutes[s] / denom * 100.0) if denom > 0 else 0.0, 1)

    return SleepStats(
        tib_min=round(tib_min, 2),
        tst_min=round(tst_min, 2),
        sleep_efficiency_pct=round(eff, 1),
        sleep_latency_min=None if sleep_latency is None else round(sleep_latency, 2),
        rem_latency_min=None if rem_latency is None else round(rem_latency, 2),
        waso_min=round(waso_min, 2),
        awakenings=awakenings,
        stage_minutes=stage_minutes,
        stage_percentages=stage_pct,
        hypnogram=hyp,
    )
