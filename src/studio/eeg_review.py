"""The review of an EEG: annotations, kept regions, figures, settings, and the report."""

from __future__ import annotations

import base64
import copy
import csv
import datetime as dt
import html
import io
import json
import re
from pathlib import Path
from typing import Any

from .eeg import MONTAGES
from .study import Study, write_json

KINDS = ("annotation", "bookmark", "seizure", "analysis", "montage")
WHO = "EEG review"
CONFIG: dict[str, Any] = {
    "quick": [{"text": t, "category": c} for t, c in (
        ("Eyes open", "Activation"), ("Eyes closed", "Activation"), ("Movement", "Artifact"), ("Muscle", "Artifact"),
        ("Drowsy", "State"), ("Asleep", "State"), ("Sharp wave", "Finding"), ("Slowing", "Finding"), ("Talking", "Artifact"))],
    "categories": {"General": "#5a5954", "Activation": "#2a78d6", "State": "#1b8a5f", "Finding": "#b3261e", "Artifact": "#8a5200"},
    "montages": {}, "derived": {},
    "sequences": {"Routine": [{"montage": "Longitudinal bipolar", "seconds": 0}, {"montage": "Average reference", "seconds": 0},
                              {"montage": "Transverse bipolar", "seconds": 0}]},
    "phrases": ["The posterior rhythm is symmetrical and reacts to eye opening.",
                "No epileptiform activity was recorded.", "Hyperventilation produced no abnormality."],
}
TEXTS = {"history": "Clinical history", "description": "Description", "impression": "Impression"}
TEMPLATE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>EEG report</title><style>
body{font:15px/1.5 "Segoe UI",system-ui,sans-serif;max-width:1000px;margin:32px auto;padding:0 20px;color:#111;background:#fff}
h1{font-size:24px}h2{font-size:17px;margin-top:26px}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:4px 12px 4px 0;border-bottom:1px solid #ddd}img{max-width:100%;border:1px solid #ddd}
figure{margin:16px 0;break-inside:avoid}p.text{white-space:pre-wrap}</style></head><body>
<h1>EEG report</h1><table><tr><th>Name</th><td>{{name}}</td><th>ID</th><td>{{id}}</td></tr>
<tr><th>Born</th><td>{{born}}</td><th>Sex</th><td>{{sex}}</td></tr>
<tr><th>Recorded</th><td>{{start}}</td><th>Length</th><td>{{length}}</td></tr>
<tr><th>Sampling rate</th><td>{{rate}} Hz</td><th>Kept for review</th><td>{{kept}}</td></tr></table>
<h2>Clinical history</h2><p class="text">{{history}}</p><h2>Description</h2><p class="text">{{description}}</p>
<h2>Impression</h2><p class="text">{{impression}}</p><h2>Annotations</h2>{{annotations}}<h2>Figures</h2>{{figures}}
<p>Made with Brainbox EEG, which is not a medical device.</p></body></html>"""


def union(regions: list[list[float]]) -> list[list[float]]:
    """Merge regions that overlap or touch."""
    out: list[list[float]] = []
    for a, b in sorted(regions):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def subtract(regions: list[list[float]], holes: list[list[float]]) -> list[list[float]]:
    """Remove parts of regions."""
    for x, y in holes:
        regions = [[lo, hi] for a, b in regions for lo, hi in ((a, min(b, x)), (max(a, y), b)) if hi > lo]
    return regions


def load_config(root: Path) -> dict[str, Any]:
    """Return the settings shared by all studies."""
    path = Path(root) / "eeg_config.json"
    own = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {**copy.deepcopy(CONFIG), **own}


def save_config(root: Path, change: dict[str, Any]) -> dict[str, Any]:
    """Check and store settings; keys that are not given stay as they are."""
    for key, value in change.items():
        if key not in CONFIG or not isinstance(value, type(CONFIG[key])):
            raise ValueError(f"wrong setting {key!r}")
    for name, traces in change.get("montages", {}).items():
        if name in MONTAGES:
            raise ValueError("a built-in montage cannot be changed; choose another name")
        if not all(isinstance(t, dict) and t.get("a") for t in traces):
            raise ValueError("each trace needs an electrode")
    config = {**load_config(root), **change}
    write_json(Path(root) / "eeg_config.json", config)
    return config


def read_log(study: Study) -> list[dict[str, Any]]:
    """Return the log of changes."""
    path = study.path / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class Review:
    """The EEG review of one study; the recorded signals are never changed."""

    def __init__(self, study: Study) -> None:
        """Load the review, or start one with the notes of an imported file."""
        self.study = study
        self._folder = study.path / "eeg"
        self._path = self._folder / "review.json"
        self.data: dict[str, Any] = {"events": [], "kept": [], "deleted": [], "texts": {}, "figures": [], "next": 1}
        self._undo: list[dict[str, Any]] = []
        notes = study.path / "scorings" / "Imported.json"
        if self._path.exists():
            self.data = json.loads(self._path.read_text(encoding="utf-8"))
        elif notes.exists():
            for e in json.loads(notes.read_text(encoding="utf-8"))["events"]:
                if e["type"] == "note":
                    self._add({"kind": "annotation", "text": e["text"], "start": e["start"], "duration": e["duration"]})

    def apply(self, change: dict[str, Any]) -> None:
        """Carry out, save, and log one change; ``{"op": "undo"}`` takes back the last one."""
        with self.study.lock:
            if change.get("op") == "undo":
                if self._undo:
                    self.data = self._undo.pop()
            else:
                before = copy.deepcopy(self.data)
                try:
                    self._change(change)
                except Exception:
                    self.data = before
                    raise
                self._undo = self._undo[-49:] + [before]
            self._folder.mkdir(exist_ok=True)
            write_json(self._path, self.data)
            self.study.audit(WHO, change)

    def _region(self, c: dict[str, Any]) -> list[list[float]]:
        """Read a region and limit it to the recording."""
        a, b = max(0.0, float(c["start"])), min(self.study.seconds, float(c["end"]))
        if b <= a:
            raise ValueError("select a stretch of the recording first")
        return [[a, b]]

    def _change(self, c: dict[str, Any]) -> None:
        """Change the data in memory."""
        d, op, whole = self.data, c.get("op"), [[0.0, self.study.seconds]]
        if op == "add":
            self._add(c["event"])
        elif op == "update":
            i = next((i for i, e in enumerate(d["events"]) if e["id"] == c["id"]), None)
            if i is None:
                raise ValueError("there is no such annotation")
            d["events"][i] = self._event({**d["events"][i], **c["event"], "id": c["id"]})
        elif op == "remove":
            d["events"] = [e for e in d["events"] if e["id"] not in c["ids"]]
        elif op == "analysis":
            d["events"] = [e for e in d["events"] if not (e["kind"] == "analysis" and e["category"] == c["source"])]
            for e in c["found"]:
                self._add({**e, "kind": "analysis", "category": c["source"]})
        elif op == "keep":
            region = self._region(c)
            d["kept"], d["deleted"] = union(d["kept"] + region), subtract(d["deleted"], region)
        elif op == "delete_region":
            region = self._region(c)
            d["deleted"], d["kept"] = union(d["deleted"] + region), subtract(d["kept"], region)
        elif op == "clear_region":
            region = self._region(c)
            d["kept"], d["deleted"] = subtract(d["kept"], region), subtract(d["deleted"], region)
        elif op == "clear_all":
            d["kept"], d["deleted"] = [], []
        elif op == "invert":
            d["kept"] = subtract(subtract(whole, d["kept"]), d["deleted"])
        elif op == "delete_rest":
            d["deleted"] = subtract(whole, d["kept"])
        elif op == "auto_keep":
            self._auto_keep(c)
        elif op == "texts":
            d["texts"].update({str(k): str(v)[:20000] for k, v in c["texts"].items()})
        elif op == "add_figure":
            d["figures"].append(c["figure"])
        elif op == "remove_figure":
            d["figures"] = [f for f in d["figures"] if f["id"] != c["id"]]
        else:
            raise ValueError(f"unknown change {op!r}")
        d["events"].sort(key=lambda e: e["start"])

    def _auto_keep(self, c: dict[str, Any]) -> None:
        """Keep a stretch at regular intervals and around events."""
        end, regions = self.study.seconds, []
        every, length = float(c.get("every") or 0), float(c.get("length") or 0)
        if every >= 1 and length > 0:
            regions += [[k * every, k * every + length] for k in range(int(end / every) + 1)]
        before, after = float(c.get("before") or 0), float(c.get("after") or 0)
        regions += [[e["start"] - before, e["start"] + e["duration"] + after] for e in self.data["events"]
                    if e["kind"] in c.get("kinds", [])]
        regions = [[max(0.0, a), min(end, b)] for a, b in regions if min(end, b) > max(0.0, a)]
        self.data["kept"] = union(self.data["kept"] + subtract(regions, self.data["deleted"]))

    def _add(self, e: dict[str, Any]) -> None:
        """Add an event with a new number."""
        self.data["events"].append(self._event({**e, "id": self.data["next"]}))
        self.data["next"] += 1

    def _event(self, e: dict[str, Any]) -> dict[str, Any]:
        """Check an event."""
        start, duration, text = float(e["start"]), float(e.get("duration") or 0), str(e.get("text") or "").strip()
        if e.get("kind") not in KINDS or not text:
            raise ValueError("an annotation needs a text")
        if not (0 <= start <= self.study.seconds and 0 <= duration <= self.study.seconds):
            raise ValueError("the annotation is outside the recording")
        return {"id": e["id"], "kind": e["kind"], "text": text[:200], "detail": str(e.get("detail") or "")[:2000],
                "category": str(e.get("category") or "General")[:60], "start": round(start, 3), "duration": round(duration, 3),
                "channels": [str(n) for n in e.get("channels") or []]}

    def figure(self, name: str, png: bytes, start: float) -> None:
        """Store a picture for the report."""
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("this is not a PNG picture")
        with self.study.lock:
            number = 1 + max((int(p.stem) for p in self._folder.glob("*.png")), default=0)
            self._folder.mkdir(exist_ok=True)
            (self._folder / f"{number}.png").write_bytes(png)
            self.apply({"op": "add_figure", "figure": {"id": number, "name": str(name)[:200], "start": float(start)}})

    def picture(self, number: int) -> bytes:
        """Return a stored picture."""
        return (self._folder / f"{int(number)}.png").read_bytes()

    def notes(self, anonymous: bool = False, start: float = 0, end: float = float("inf")) -> list[tuple[float, float, str]]:
        """Return the annotations of a stretch for an EDF+ file, without texts if ``anonymous``."""
        return [(e["start"] - start, min(e["duration"], end - e["start"]), e["kind"].capitalize() if anonymous else e["text"])
                for e in self.data["events"] if start <= e["start"] < end]


def _clock(study: Study, t: float) -> str:
    """Time of day of a moment in the recording."""
    return f"{study.start + dt.timedelta(seconds=t):%H:%M:%S}"


def _length(seconds: float) -> str:
    """Write a duration."""
    return f"{int(seconds // 3600)} h {int(seconds // 60) % 60} min {int(seconds % 60)} s"


def render(review: Review, template: str = TEMPLATE) -> str:
    """Fill in the report; unknown codes stay visible, so that typing mistakes are noticed."""
    s, d = review.study, review.data
    plain = {**dict.fromkeys(TEXTS, ""), "born": "", "sex": "", "id": "", "name": "", **s.info["patient"], **d["texts"],
             "start": f"{s.start:%d %B %Y, %H:%M}", "length": _length(s.seconds), "rate": str(s.rate),
             "kept": _length(sum(b - a for a, b in d["kept"]))}
    values = {k: html.escape(str(v)) for k, v in plain.items()}
    rows = "".join(f"<tr><td>{_clock(s, e['start'])}</td><td>{e['duration']:g} s</td><td>{html.escape(e['text'])}</td>"
                   f"<td>{html.escape(', '.join(e['channels']))}</td><td>{html.escape(e['detail'])}</td></tr>"
                   for e in d["events"] if e["kind"] in ("annotation", "seizure"))
    values["annotations"] = ("<table><tr><th>Time</th><th>Duration</th><th>Text</th><th>Channels</th><th>Details</th></tr>"
                             f"{rows}</table>") if rows else "<p>None.</p>"
    values["figures"] = "".join(
        f'<figure><img alt="" src="data:image/png;base64,{base64.b64encode(review.picture(f["id"])).decode()}">'
        f"<figcaption>{html.escape(f['name'])} ({_clock(s, f['start'])})</figcaption></figure>" for f in d["figures"]) or "<p>None.</p>"
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m[1], m[0]), template)


def annotations_csv(review: Review) -> str:
    """List all events for a spreadsheet; texts cannot start a formula."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["start_s", "clock", "duration_s", "kind", "category", "text", "channels", "detail"])
    for e in review.data["events"]:
        texts = [e["category"], e["text"], " ".join(e["channels"]), e["detail"]]
        w.writerow([e["start"], _clock(review.study, e["start"]), e["duration"], e["kind"],
                    *("'" + t if t[:1] in ("=", "+", "-", "@") else t for t in texts)])
    return out.getvalue()
