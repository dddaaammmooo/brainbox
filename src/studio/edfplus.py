"""EDF+ files: export of a study with its scoring, and import of recordings made elsewhere.

Format: https://www.edfplus.info/specs/edfplus.html
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from .scoring import EVENT_TYPES, Scoring
from .study import EPOCH_S, Study

STAGE_TEXT = {"W": "Sleep stage W", "N1": "Sleep stage N1", "N2": "Sleep stage N2", "N3": "Sleep stage N3",
              "R": "Sleep stage R"}
_TEXT_STAGE = {v: k for k, v in STAGE_TEXT.items()} | {
    "Sleep stage 1": "N1", "Sleep stage 2": "N2", "Sleep stage 3": "N3", "Sleep stage 4": "N3"}
_VOLTS = {"uv": 1e-6, "µv": 1e-6, "mv": 1e-3, "v": 1.0}
_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def _word(text: str) -> str:
    """A header subfield: ASCII, without spaces, ``X`` if unknown."""
    return re.sub(r"[^!-~]+", "_", text.strip()) or "X"


def _number(value: float) -> str:
    """A number in at most 8 characters."""
    return next(t for t in (f"{value:.{p}g}" if p < 8 else f"{value:.0f}" for p in range(7, 0, -1)) if len(t) <= 8)


def _pack(notes: list[bytes], records: int) -> tuple[list[bytes], int]:
    """Spread annotations over the data records; return the bytes of each record and their size."""
    size = 120
    while True:
        out, rest = [], list(reversed(notes))
        for i in range(records):
            text = f"+{i}\x14\x14\0".encode()
            while rest and len(text) + len(rest[-1]) <= size:
                text += rest.pop()
            out.append(text.ljust(size, b"\0"))
        if not rest:
            return out, size
        size *= 2


def export_edf(study: Study, path: Path, scoring: Scoring | None = None, anonymous: bool = False,
               extra: Sequence[tuple[float, float, str]] = ()) -> None:
    """Write the study as EDF+ with one-second records and the scoring and ``extra`` notes as annotations."""
    records, r = int(study.seconds), study.rate
    if not records:
        raise ValueError("the recording is shorter than one second")
    scale, units = [], []
    for c in study.info["channels"]:
        volts = c["unit"] == "V"
        micro = volts and c.get("kind") in ("eeg", "bipolar")
        scale.append(1e6 if micro else 1e3 if volts else 1.0)
        units.append("uV" if micro else "mV" if volts else c["unit"])
    low, high = np.full(len(scale), np.inf), np.full(len(scale), -np.inf)
    lost = []
    for a in range(0, records, 600):
        x = study.read(study.names, a * r, min(records, a + 600) * r) * scale
        ok = np.isfinite(x)
        low = np.minimum(low, np.where(ok, x, np.inf).min(axis=0))
        high = np.maximum(high, np.where(ok, x, -np.inf).max(axis=0))
        gone = ~ok.any(axis=1)
        lost += [(a + i, 1) for i in np.flatnonzero(gone.reshape(-1, r).any(axis=1))]
    low, high = np.where(np.isfinite(low), low, 0), np.where(np.isfinite(high), high, 0)
    flat = high - low < 1e-9 + 1e-6 * np.abs(high)
    low, high = np.where(flat, low - 1, low), np.where(flat, high + 1, high)
    pad = (high - low) * 0.001 + 1e-6
    lows, highs = [_number(v) for v in low - pad], [_number(v) for v in high + pad]
    low, high = np.array(lows, float), np.array(highs, float)

    timed = [(float(t), d, "Signal lost") for t, d in lost] + list(extra)
    if scoring:
        timed += [(i * EPOCH_S, EPOCH_S, STAGE_TEXT[s]) for i, s in enumerate(scoring.hypnogram()) if s != "U"]
        for e in scoring.data["events"]:
            text = EVENT_TYPES[e["type"]][0] + (f": {e['text']}" if e.get("text") and not anonymous else "")
            timed.append((e["start"], e["duration"], text))
        timed += [(scoring.data[k], 0, t) for k, t in (("lights_off", "Lights off"), ("lights_on", "Lights on"))
                  if scoring.data[k] is not None]
    notes = [f"+{t:g}\x15{d:g}\x14".encode() + re.sub(r"[\x00-\x1f]", " ", text).encode() + b"\x14\0"
             for t, d, text in sorted(timed)]
    marks, size = _pack(notes, records)

    p, when = study.info["patient"], study.start
    day = f"{when.day:02d}-{_MONTHS[when.month - 1]}-{when.year}"
    who = "X X X X"
    if not anonymous:
        try:
            born = dt.date.fromisoformat(p.get("born", ""))
            birthday = f"{born.day:02d}-{_MONTHS[born.month - 1]}-{born.year}"
        except ValueError:
            birthday = "X"
        sex = {"female": "F", "male": "M"}.get(p.get("sex", "").lower(), "X")
        who = f"{_word(p.get('id', ''))} {sex} {birthday} {_word(p.get('name', ''))}"
    n = len(scale) + 1

    def fields(values: list[str], width: int) -> bytes:
        """One header field of all signals."""
        return b"".join(v.encode("ascii", "replace")[:width].ljust(width) for v in values)

    header = b"".join([
        fields(["0"], 8), fields([who, f"Startdate {day} X X Brainbox"], 80),
        fields([f"{when:%d.%m.%y}", f"{when:%H.%M.%S}", str(256 * (n + 1))], 8), fields(["EDF+C"], 44),
        fields([str(records), "1"], 8), fields([str(n)], 4),
        fields(study.names + ["EDF Annotations"], 16), fields([""] * n, 80), fields(units + [""], 8),
        fields(lows + ["-1"], 8), fields(highs + ["1"], 8),
        fields(["-32768"] * n, 8), fields(["32767"] * n, 8), fields([""] * n, 80),
        fields([str(r)] * (n - 1) + [str(size // 2)], 8), fields([""] * n, 32),
    ])
    with Path(path).open("wb") as f:
        f.write(header)
        for i in range(records):
            x = np.nan_to_num(study.read(study.names, i * r, (i + 1) * r) * scale)
            digital = np.round((x - low) / (high - low) * 65535 - 32768)
            f.write(np.clip(digital, -32768, 32767).astype("<i2").T.tobytes() + marks[i])


def import_edf(root: Path, data: bytes) -> Study:
    """Turn an EDF or EDF+ file into a study; sleep stages and notes become the scoring "Imported"."""
    try:
        n, records = int(data[252:256]), int(data[236:244])
        length = float(data[244:252])
        when = dt.datetime.strptime(data[168:184].decode("ascii"), "%d.%m.%y%H.%M.%S")
        at, table = 256, []
        for width in (16, 80, 8, 8, 8, 8, 8, 80, 8, 32):
            table.append([data[at + i * width:at + (i + 1) * width].decode("latin-1").strip() for i in range(n)])
            at += n * width
        counts = [int(v) for v in table[8]]
        if n < 1 or length <= 0 or sum(counts) <= 0:
            raise ValueError
    except (ValueError, IndexError, UnicodeDecodeError):
        raise ValueError("this is not a readable EDF file") from None
    if data[192:197] == b"EDF+D":
        raise ValueError("EDF+ files with interruptions (EDF+D) are not supported")
    body = np.frombuffer(data, "<i2", offset=at, count=(len(data) - at) // 2)
    records = len(body) // sum(counts) if records < 0 else min(records, len(body) // sum(counts))
    signals = [i for i in range(n) if table[0][i] != "EDF Annotations"]
    if not signals or not records:
        raise ValueError("the file has no signals")
    body = body[:records * sum(counts)].reshape(records, -1)
    edges = np.cumsum([0] + counts)
    rate = round(max(counts[i] for i in signals) / length)
    if not 1 <= rate <= 4096:
        raise ValueError("the sampling rate is not supported")
    total = int(records * length * rate)
    channels, columns = [], np.empty((total, len(signals)), "<f4")
    for k, i in enumerate(signals):
        lo, hi, dlo, dhi = (float(table[j][i]) for j in (3, 4, 5, 6))
        x = (body[:, edges[i]:edges[i + 1]].ravel() - dlo) * ((hi - lo) / ((dhi - dlo) or 1)) + lo
        volts = _VOLTS.get(table[2][i].lower())
        spots = np.minimum((np.arange(total) * (counts[i] / length / rate)).astype(int), len(x) - 1)
        columns[:, k] = x[spots] * (volts or 1)
        name = table[0][i] or f"Signal {i + 1}"
        while name in [c["name"] for c in channels]:
            name += "'"
        channels.append({"name": name, "unit": "V" if volts else table[2][i], "kind": "eeg" if volts else "other"})
    words = data[8:88].decode("latin-1").split()
    patient = {"id": words[0] if words else "", "name": words[3].replace("_", " ") if len(words) > 3 else ""}
    study = Study.create(root, {k: "" if v == "X" else v for k, v in patient.items()}, channels, rate, when)
    study.append(columns)
    scoring = Scoring(study, "Imported")
    stages, events = ["U"] * study.epochs, []
    labels = {label: key for key, (label, _, _) in EVENT_TYPES.items()}
    for i in (i for i in range(n) if table[0][i] == "EDF Annotations"):
        raw = b"".join(row[edges[i]:edges[i + 1]].tobytes() + b"\0" for row in body)
        for m in re.finditer(rb"([+-][\d.]+)(?:\x15([\d.]*))?\x14([^\0]*)\x14\0", raw):
            start, duration = float(m[1]), float(m[2] or 0)
            for text in filter(None, m[3].decode("utf-8", "replace").split("\x14")):
                if text in _TEXT_STAGE:
                    a = int(start // EPOCH_S)
                    for e in range(max(0, a), min(len(stages), a + max(1, round(duration / EPOCH_S)))):
                        stages[e] = _TEXT_STAGE[text]
                elif 0 <= start <= study.seconds:
                    event = {"start": start, "duration": min(duration, 3600)}
                    events.append({**event, "type": labels[text]} if text in labels
                                  else {**event, "type": "note", "text": text})
    if events or set(stages) - {"U"}:
        scoring.apply({"op": "replace", "stages": stages, "events": events}, "import")
    return study
