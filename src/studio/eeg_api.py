"""Requests of the EEG page."""

from __future__ import annotations

import base64
import io
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable

from . import eeg
from .edfplus import export_edf
from .eeg_review import TEMPLATE, TEXTS, Review, annotations_csv, load_config, read_log, render, save_config
from .study import Study


class EegApi:
    """Answers the requests below ``/api/eeg`` and ``/api/studies/<id>/eeg``."""

    def __init__(self, root: Path, study: Callable[[str], Study], pack: Callable[..., dict[str, Any]]) -> None:
        """Use the studies and the signal encoding of the application."""
        self.root, self._study, self._pack = root, study, pack
        self._lock = threading.Lock()
        self._reviews: dict[str, Review] = {}

    def review(self, sid: str) -> Review:
        """Return a review; it stays in memory, so that changes can be undone."""
        with self._lock:
            if sid not in self._reviews:
                self._reviews[sid] = Review(self._study(sid))
            return self._reviews[sid]

    def forget(self, sid: str) -> None:
        """Drop the review of a deleted study."""
        with self._lock:
            self._reviews.pop(sid, None)

    def config(self) -> dict[str, Any]:
        """Return the settings and the fixed lists."""
        return {**load_config(self.root), "builtin": eeg.MONTAGES, "positions": eeg.POSITIONS, "bands": eeg.BANDS,
                "text_fields": TEXTS}

    def get(self, sid: str, what: str, q: dict[str, str]) -> Any:
        """Answer a request for data about a study."""
        s = self._study(sid)
        start, seconds = float(q.get("start", 0)), float(q.get("seconds", 4))
        if what == "":
            return {**self.review(sid).data, "electrodes": eeg.electrodes(s)}
        if what == "log":
            return read_log(s)[-500:]
        if what == "bands":
            return eeg.band_maps(s, start, seconds)
        if what == "maps":
            return eeg.voltage_maps(s, start, int(q["count"]), float(q["interval"]))
        if what == "coherence":
            return eeg.coherence(s, q["a"], q["b"], start, seconds)
        if what == "overview":
            return eeg.overview(s, q["channel"], int(q["columns"]))
        raise KeyError("there is no such page")

    def post(self, sid: str, what: str, c: dict[str, Any]) -> Any:
        """Carry out a change or an analysis."""
        s, derived = self._study(sid), load_config(self.root)["derived"]
        if what == "page":
            ready = s.seconds  # before reading: everything up to here is in the answer
            x = eeg.page(s, c["traces"], float(c["start"]), float(c["seconds"]), derived)
            most = 1 << 20 if c.get("full") else 8192
            return {**self._pack(s, x, float(c["seconds"]), most), "available": ready}
        if what == "spectrum":
            return eeg.spectrum(s, c["traces"], float(c["start"]), float(c["seconds"]), derived)
        review = self.review(sid)
        regions = review.data["kept"] if c.get("kept_only") else None
        if what == "":
            review.apply(c)
        elif what == "similar":
            found = eeg.find_similar(s, c["traces"], float(c["start"]), float(c["seconds"]), float(c.get("correlation", 0.8)),
                                     float(c.get("amplitude", 0.5)), regions, derived)
            review.apply({"op": "analysis", "source": "Similar waveform", "found": found})
        elif what == "oximetry":
            found = [e for e in eeg.oximetry_events(s, float(c["below"]), float(c["hysteresis"]))
                     if regions is None or any(a <= e["start"] < b for a, b in regions)]
            review.apply({"op": "analysis", "source": "Oximetry", "found": found})
        elif what == "figure":
            review.figure(c["name"], base64.b64decode(c["png"]), float(c["start"]))
        else:
            raise KeyError("there is no such action")
        return self.get(sid, "", {})

    def file(self, sid: str, name: str, q: dict[str, str]) -> tuple[str, str, bytes]:
        """Make a report or an export: name, content type, and content."""
        review, hidden = self.review(sid), q.get("anonymous") == "1"
        s, label = review.study, "anonymous" if hidden else sid
        if name == "report.html":
            own = self.root / "eeg_report_template.html"
            page = render(review, own.read_text(encoding="utf-8") if own.exists() else TEMPLATE)
            return "", "text/html; charset=utf-8", page.encode()
        if name == "annotations.csv":
            return f"{sid}-annotations.csv", "text/csv; charset=utf-8", annotations_csv(review).encode("utf-8-sig")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "part.edf"
            if name == "study.edf":
                export_edf(s, path, None, hidden, review.notes(hidden))
                return f"{label}.edf", "application/octet-stream", path.read_bytes()
            if name == "kept.zip":
                return f"{label}-kept.zip", "application/zip", self._kept(review, Path(folder), hidden, label)
        raise KeyError("there is no such file")

    @staticmethod
    def _kept(review: Review, folder: Path, hidden: bool, label: str) -> bytes:
        """Write each kept region of at least one second as its own EDF+ file."""
        s, out = review.study, io.BytesIO()
        regions = [(int(a), int(b)) for a, b in review.data["kept"] if int(b) > int(a)]
        if not regions:
            raise ValueError("no region is marked as kept")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for i, (a, b) in enumerate(regions, 1):
                part = s.cut(folder, a, b)
                export_edf(part, folder / "part.edf", None, hidden, review.notes(hidden, a, b))
                z.write(folder / "part.edf", f"{label}-part{i:02d}.edf")
        return out.getvalue()
