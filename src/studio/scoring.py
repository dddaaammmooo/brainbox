"""Scorings: sleep stages and events of one scorer, and the figures derived from them."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import numpy as np

from psg.sleep import SLEEP_STAGES, STAGES, compute_sleep_stats

from .study import EPOCH_S, Study, write_json

#: Event types: label, group, and keyboard shortcut in the review window.
EVENT_TYPES: dict[str, tuple[str, str, str]] = {
    "obstructive": ("Obstructive apnea", "respiratory", "o"),
    "central": ("Central apnea", "respiratory", "c"),
    "mixed": ("Mixed apnea", "respiratory", "m"),
    "hypopnea": ("Hypopnea", "respiratory", "h"),
    "rera": ("RERA", "respiratory", "e"),
    "desaturation": ("SpO2 desaturation", "oximetry", "d"),
    "spo2_artifact": ("SpO2 artifact", "oximetry", "x"),
    "arousal": ("Arousal", "arousal", "a"),
    "limb": ("Limb movement", "limb", "l"),
    "rwa": ("REM without atonia", "limb", "w"),
    "cap_a": ("CAP phase A", "arousal", "p"),
    "snore": ("Snore", "respiratory", "s"),
    "note": ("Note", "note", "n"),
    "chart": ("Observation", "note", ""),
    "biocal": ("Biocalibration", "note", ""),
}
APNEAS = ("obstructive", "central", "mixed")
RULES = {
    "aasm": "Hypopnea with 3 % desaturation or arousal",
    "cms": "Hypopnea with 4 % desaturation",
    "lab": "Every scored hypopnea",
}


class Scoring:
    """The scoring of one person (or of the automatic analysis) for a study."""

    def __init__(self, study: Study, scorer: str) -> None:
        """Load the scoring, or start an empty one."""
        if not re.fullmatch(r"[\w][\w .-]{0,40}", scorer):
            raise ValueError("a scorer name has 1 to 41 letters, digits, spaces, dots or hyphens")
        self.study, self.scorer = study, scorer
        self._path = study.path / "scorings" / f"{scorer}.json"
        self.data: dict[str, Any] = {"stages": {}, "events": [], "lights_off": None, "lights_on": None, "next": 1}
        if self._path.exists():
            self.data = json.loads(self._path.read_text(encoding="utf-8"))
        self._undo: list[dict[str, Any]] = []

    def apply(self, change: dict[str, Any], who: str | None = None) -> None:
        """Carry out, save, and log one change; ``{"op": "undo"}`` takes back the last one."""
        with self.study.lock:
            op = change.get("op")
            if op == "undo":
                if self._undo:
                    self.data = self._undo.pop()
            else:
                before = copy.deepcopy(self.data)
                try:
                    self._change(op, change)
                except Exception:
                    self.data = before
                    raise
                self._undo = self._undo[-49:] + [before]
            write_json(self._path, self.data)
            self.study.audit(who or self.scorer, {"scoring": self.scorer, **change})

    def _change(self, op: Any, c: dict[str, Any]) -> None:
        """Change the data in memory."""
        if op == "stage":
            if c["stage"] not in STAGES:
                raise ValueError(f"unknown stage {c['stage']!r}")
            if not 0 <= int(c["epoch"]) <= self.study.seconds // EPOCH_S:
                raise ValueError("the epoch is outside the recording")
            self.data["stages"][str(int(c["epoch"]))] = c["stage"]
        elif op == "add":
            self.data["events"].append(self._event(dict(c["event"], id=self.data["next"])))
            self.data["next"] += 1
        elif op == "update":
            events = self.data["events"]
            i = next((i for i, e in enumerate(events) if e["id"] == c["id"]), None)
            if i is None:
                raise ValueError("there is no such event")
            events[i] = self._event({**events[i], **c["event"], "id": c["id"]})
        elif op == "delete":
            self.data["events"] = [e for e in self.data["events"] if e["id"] != c["id"]]
        elif op == "lights":
            for key in ("lights_off", "lights_on"):
                if key in c:
                    self.data[key] = None if c[key] is None else float(c[key])
        elif op == "replace":
            self.data["stages"] = {str(i): s for i, s in enumerate(c["stages"])}
            self.data["events"] = [self._event(dict(e, id=i + 1)) for i, e in enumerate(c["events"])]
            self.data["next"] = len(c["events"]) + 1
        else:
            raise ValueError(f"unknown change {op!r}")
        self.data["events"].sort(key=lambda e: e["start"])

    def _event(self, e: dict[str, Any]) -> dict[str, Any]:
        """Check an event and measure the depth of a desaturation."""
        if e.get("type") not in EVENT_TYPES:
            raise ValueError(f"unknown event type {e.get('type')!r}")
        start, duration = float(e["start"]), float(e["duration"])
        if not (0 <= start <= self.study.seconds and 0 <= duration <= 3600):
            raise ValueError("the event is outside the recording")
        e.update(start=round(start, 2), duration=round(duration, 2))
        if e["type"] == "desaturation" and "SpO2" in self.study.names:
            r = self.study.rate
            x = self.study.read(["SpO2"], int(start * r), max(int(start * r) + 1, int((start + duration) * r)))[:, 0]
            x = x[np.isfinite(x)]
            e["low"] = float(x.min()) if len(x) else None
            e["drop"] = float(x[: max(1, r)].max() - x.min()) if len(x) else 0.0
        return e

    def hypnogram(self) -> list[str]:
        """Stage of each complete epoch, ``U`` where nothing is scored."""
        return [self.data["stages"].get(str(i), "U") for i in range(self.study.epochs)]


def qualifies(event: dict[str, Any], events: list[dict[str, Any]], rule: str) -> bool:
    """Whether a hypopnea counts under a rule.

    A desaturation belongs to it if it begins between the start of the hypopnea and 30 s after its end; an
    arousal, if it begins between the start and 5 s after the end.
    """
    if rule == "lab":
        return True
    start, end = event["start"], event["start"] + event["duration"]
    need = 4.0 if rule == "cms" else 3.0
    if any(e["type"] == "desaturation" and start <= e["start"] <= end + 30 and (e.get("drop") or 0) >= need
           for e in events):
        return True
    return rule == "aasm" and any(e["type"] == "arousal" and start <= e["start"] <= end + 5 for e in events)


def periodic(limbs: list[dict[str, Any]]) -> int:
    """Count limb movements in series of at least 4, whose onsets are 5 to 90 s apart."""
    total, run = 0, 0
    last = None
    for e in limbs + [None]:  # type: ignore[list-item]
        if e is not None and last is not None and 5 <= e["start"] - last <= 90:
            run += 1
        else:
            total += run if run >= 4 else 0
            run = 1
        last = e["start"] if e is not None else None
    return total


def statistics(scoring: Scoring, rule: str = "aasm") -> dict[str, Any]:
    """Compute the figures for the report from what the scorer has marked between lights off and lights on.

    Events count if they begin in an epoch scored as sleep. Indices are per hour of the matching sleep time.
    """
    if rule not in RULES:
        raise ValueError(f"unknown rule {rule!r}")
    study, data, hyp = scoring.study, scoring.data, scoring.hypnogram()
    first = 0 if data["lights_off"] is None else int(data["lights_off"] // EPOCH_S)
    last = len(hyp) if data["lights_on"] is None else min(len(hyp), int(-(-data["lights_on"] // EPOCH_S)))
    night = hyp[first:last]
    sleep = compute_sleep_stats(night, EPOCH_S)
    events = data["events"]
    observations = [e for e in events if e["type"] == "chart"]

    def observed(t: float, key: str) -> Any:
        """Most recent charted value at a time."""
        values = [e[key] for e in observations if e["start"] <= t and e.get(key) not in (None, "")]
        return values[-1] if values else None

    rows = [(hyp[i], observed(i * EPOCH_S, "position"), observed(i * EPOCH_S, "pressure"))
            if first <= i < last else ("U", None, None) for i in range(len(hyp))]

    def asleep(e: dict[str, Any]) -> bool:
        """Whether an event begins in a sleep epoch."""
        i = int(e["start"] // EPOCH_S)
        return i < len(rows) and rows[i][0] in SLEEP_STAGES

    counted = [e for e in events if asleep(e)]
    breathing = [e for e in counted if e["type"] in APNEAS
                 or (e["type"] == "hypopnea" and qualifies(e, events, rule))]
    reras = [e for e in counted if e["type"] == "rera"]

    def index(chosen: list[dict[str, Any]], test: Any = lambda row: True) -> float | None:
        """Events per hour of the sleep epochs that pass a test."""
        hours = sum(1 for row in rows if row[0] in SLEEP_STAGES and test(row)) * EPOCH_S / 3600
        n = sum(1 for e in chosen if test(rows[int(e["start"] // EPOCH_S)]))
        return n / hours if hours else None

    def rem(row: Any) -> bool:
        """Epoch in REM sleep."""
        return row[0] == "R"

    def supine(row: Any) -> bool:
        """Epoch charted as supine."""
        return row[1] == "Supine"

    of = {t: [e for e in counted if e["type"] == t] for t in EVENT_TYPES}
    longest = max((e["duration"] for e in breathing), default=None)
    oxygen: dict[str, Any] = {"mean": None, "low": None, "below_90_min": None, "below_88_min": None}
    if "SpO2" in study.names and last > first:
        r = study.rate
        x = study.read(["SpO2"], first * EPOCH_S * r, last * EPOCH_S * r, r)[:, 0]
        for e in events:
            if e["type"] == "spo2_artifact":
                a = int(e["start"]) - first * EPOCH_S
                x[max(0, a):max(0, a + int(e["duration"]) + 1)] = np.nan
        ok = x[np.isfinite(x)]
        if len(ok):
            oxygen = {"mean": float(ok.mean()), "low": float(ok.min()),
                      "below_90_min": float((ok < 90).sum() / 60), "below_88_min": float((ok < 88).sum() / 60)}
        oxygen["hypoxic_burden"] = _burden(x, breathing, first * EPOCH_S, sleep.tst_min / 60) if len(ok) else None
    pressures = sorted({row[2] for row in rows if row[2] is not None})
    return {
        "rule": rule, "rule_text": RULES[rule], "epochs": len(hyp),
        "unscored": sum(1 for s in night if s == "U"),
        "sleep": {k: getattr(sleep, k) for k in (
            "tib_min", "tst_min", "sleep_efficiency_pct", "sleep_latency_min", "rem_latency_min", "waso_min",
            "awakenings", "stage_minutes", "stage_percentages")},
        "counts": {t: len(v) for t, v in of.items()} | {"hypopnea_counted": sum(
            1 for e in breathing if e["type"] == "hypopnea")},
        "ahi": index(breathing), "rdi": index(breathing + reras),
        "ahi_rem": index(breathing, rem), "ahi_nrem": index(breathing, lambda row: not rem(row)),
        "ahi_supine": index(breathing, supine),
        "ahi_supine_rem": index(breathing, lambda row: rem(row) and supine(row)),
        "ahi_supine_nrem": index(breathing, lambda row: supine(row) and not rem(row)),
        "longest_event_s": longest,
        "odi3": index([e for e in of["desaturation"] if (e.get("drop") or 0) >= 3]),
        "odi4": index([e for e in of["desaturation"] if (e.get("drop") or 0) >= 4]),
        "arousal_index": index(of["arousal"]), "limb_index": index(of["limb"]),
        "plm_index": (periodic(of["limb"]) / (sleep.tst_min / 60)) if sleep.tst_min else None,
        "oxygen": oxygen,
        "titration": [{
            "pressure": p,
            "sleep_min": sum(1 for row in rows if row[2] == p and row[0] in SLEEP_STAGES) * EPOCH_S / 60,
            "rem_min": sum(1 for row in rows if row[2] == p and rem(row)) * EPOCH_S / 60,
            "ahi": index(breathing, lambda row, p=p: row[2] == p),
        } for p in pressures],
    }


def _burden(spo2: np.ndarray, breathing: list[dict[str, Any]], offset: int, hours: float) -> float | None:
    """Hypoxic burden in % min per hour of sleep, from SpO2 once per second.

    Simplified: the area below the highest value of the 100 s before the end of each respiratory event,
    from its start to 45 s after its end, with overlapping parts counted once.
    """
    if not hours:
        return None
    area = np.zeros(len(spo2))
    for e in breathing:
        a, b = int(e["start"]) - offset, int(e["start"] + e["duration"]) - offset
        before = spo2[max(0, b - 100):max(1, b)]
        if np.isfinite(before).any():
            part = slice(max(0, a), max(0, b + 45))
            area[part] = np.maximum(area[part], np.nan_to_num(np.nanmax(before) - spo2[part]))
    return float(area.sum() / 60 / hours)


def compare(a: Scoring, b: Scoring) -> dict[str, Any]:
    """Compare two scorings epoch by epoch, and their events by overlap."""
    pairs = [(i, x, y) for i, (x, y) in enumerate(zip(a.hypnogram(), b.hypnogram())) if x != "U" and y != "U"]
    n = len(pairs)
    table = {x: {y: 0 for y in STAGES[:5]} for x in STAGES[:5]}
    for _, x, y in pairs:
        table[x][y] += 1
    agree = sum(table[s][s] for s in table) / n if n else None
    chance = sum(sum(table[s].values()) * sum(table[x][s] for x in table) for s in table) / n**2 if n else 0
    kappa = None if agree is None or chance == 1 else (agree - chance) / (1 - chance)
    groups = {}
    for group in ("respiratory", "oximetry", "arousal", "limb"):
        mine, theirs = ([e for e in s.data["events"] if EVENT_TYPES[e["type"]][1] == group] for s in (a, b))
        free = list(theirs)
        matched = 0
        for e in mine:
            hit = next((f for f in free if f["start"] < e["start"] + e["duration"]
                        and e["start"] < f["start"] + f["duration"]), None)
            if hit:
                free.remove(hit)
                matched += 1
        groups[group] = {"a": len(mine), "b": len(theirs), "matched": matched}
    return {"epochs": n, "agreement": agree, "kappa": kappa, "table": table, "events": groups,
            "differences": [{"epoch": i, "a": x, "b": y} for i, x, y in pairs if x != y]}
