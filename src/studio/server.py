"""Web server of the application, reachable from this computer only."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import re
import shutil
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, quote, unquote, urlsplit

import numpy as np

from acquisition.compumedics.grael import GraelDevice, scan
from acquisition.compumedics.grael.adapter import GraelAdapter
from acquisition.types import ChannelConfig

from . import analysis, report
from .demo import make_demo
from .edfplus import export_edf, import_edf
from .eeg_api import EegApi
from .eeg_demo import make_eeg_demo
from .eeg_review import save_config
from .recorder import RATE, Recorder
from .scoring import EVENT_TYPES, RULES, Scoring, compare, statistics
from .study import Study, list_studies, write_json

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8"}
MAX_BODY = 2 << 30


class App:
    """The state shared by all requests."""

    def __init__(self, root: Path, scanner: Callable[..., Any] = scan) -> None:
        """Use ``root`` as the folder of studies."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.recorder: Recorder | None = None
        self.scanner = scanner
        self.lock = threading.RLock()
        self._studies: dict[str, Study] = {}
        self._scorings: dict[tuple[str, str], Scoring] = {}
        self._trends: dict[str, tuple[int, Any]] = {}
        self.eeg = EegApi(self.root, self.study, self.pack)

    def study(self, study_id: str) -> Study:
        """Return a study by the name of its folder."""
        with self.lock:
            if self.recorder and self.recorder.study.id == study_id:
                return self.recorder.study
            if study_id not in self._studies:
                if not re.fullmatch(r"[\w-]+", study_id) or not (self.root / study_id / "study.json").is_file():
                    raise KeyError("there is no such study")
                self._studies[study_id] = Study(self.root / study_id)
            return self._studies[study_id]

    def scoring(self, study_id: str, scorer: str) -> Scoring:
        """Return a scoring; it stays in memory, so that changes can be undone."""
        with self.lock:
            key = (study_id, scorer.lower())
            if key not in self._scorings:
                self._scorings[key] = Scoring(self.study(study_id), scorer)
            return self._scorings[key]

    @property
    def recording(self) -> bool:
        """Whether a recording is running."""
        return self.recorder is not None and self.recorder.is_alive()

    # --- requests that read --------------------------------------------------

    def summary(self, s: Study) -> dict[str, Any]:
        """Describe a study."""
        live = self.recorder if self.recording and self.recorder and self.recorder.study.id == s.id else None
        return {**s.info, "id": s.id, "seconds": s.seconds, "epochs": s.epochs,
                "scorers": sorted(p.stem for p in (s.path / "scorings").glob("*.json")),
                "recording": {"state": live.state, "lost": live.lost} if live else None}

    def get(self, parts: list[str], q: dict[str, str]) -> Any:
        """Answer a request for data."""
        if _fits(parts, "eeg/config"):
            return self.eeg.config()
        if _fits(parts, "studies/*/eeg") or _fits(parts, "studies/*/eeg/*"):
            return self.eeg.get(parts[1], "".join(parts[3:]), q)
        if _fits(parts, "config"):
            return {"events": EVENT_TYPES, "rules": RULES, "recording": self.recorder.study.id
                    if self.recording and self.recorder else None, "folder": str(self.root)}
        if _fits(parts, "studies"):
            return [self.summary(self.study(s.id)) for s in list_studies(self.root)]
        if _fits(parts, "devices"):
            return [{"address": b.address, "device_id": b.device_id, "name": b.name, "model": b.model_name}
                    for b in self.scanner(timeout=8)]
        if _fits(parts, "studies/*"):
            sid = parts[1]
            return self.summary(self.study(sid))
        if _fits(parts, "studies/*/signals"):
            sid = parts[1]
            return self.signals(self.study(sid), json.loads(q["traces"]), float(q["start"]), float(q["seconds"]))
        if _fits(parts, "studies/*/trends"):
            sid = parts[1]
            s = self.study(sid)
            if self._trends.get(sid, (-1,))[0] != s.epochs:
                self._trends[sid] = (s.epochs, analysis.trends(s))
            return self._trends[sid][1]
        if _fits(parts, "studies/*/scoring/*"):
            sid, scorer = parts[1], parts[3]
            return self.scoring(sid, scorer).data
        if _fits(parts, "studies/*/stats/*"):
            sid, scorer = parts[1], parts[3]
            return statistics(self.scoring(sid, scorer), q.get("rule", "aasm"))
        if _fits(parts, "studies/*/compare"):
            sid = parts[1]
            return compare(self.scoring(sid, q["a"]), self.scoring(sid, q["b"]))
        if _fits(parts, "studies/*/split/*"):
            sid, scorer = parts[1], parts[3]
            limits = {k: float(q[k]) for k in ("sleep_min", "rem_min", "ahi", "spo2_low") if q.get(k)}
            return analysis.split_advice(statistics(self.scoring(sid, scorer), q.get("rule", "aasm")), limits)
        raise KeyError("there is no such page")

    @staticmethod
    def signals(s: Study, traces: list[dict[str, Any]], start: float, seconds: float) -> dict[str, Any]:
        """Return display traces; long windows are reduced to the extremes of each short stretch."""
        if not (0 < seconds <= 3600 and len(traces) <= 64):
            raise ValueError("choose a window of at most one hour and 64 traces")
        return App.pack(s, [analysis.trace(s, spec, start, seconds) for spec in traces], seconds)

    @staticmethod
    def pack(s: Study, rows: Iterable[np.ndarray], seconds: float, most: int = 8192) -> dict[str, Any]:
        """Encode traces for the page, reduced to their extremes if they have more than ``most`` samples."""
        step = max(1, math.ceil(seconds * s.rate / most))
        out = []
        for x in rows:
            if step > 1:
                x = x[: len(x) // step * step].reshape(-1, step)
                gone = np.isnan(x).all(axis=1)
                lo, hi = np.where(np.isnan(x), np.inf, x).min(axis=1), np.where(np.isnan(x), -np.inf, x).max(axis=1)
                x = np.where(gone[:, None], np.nan, np.column_stack([lo, hi])).ravel()
            out.append(base64.b64encode(x.astype("<f4").tobytes()).decode())
        return {"rate": s.rate / step * (2 if step > 1 else 1), "traces": out, "available": s.seconds}

    def file(self, parts: list[str], q: dict[str, str]) -> tuple[str, str, bytes]:
        """Make a report or an export: name, content type, and content."""
        _, sid, scorer, name = parts
        if scorer == "eeg":
            return self.eeg.file(sid, name, q)
        scoring, rule = self.scoring(sid, scorer), q.get("rule", "aasm")
        if name == "report.html":
            own = self.root / "report_template.html"
            page = report.render(scoring, rule, own.read_text(encoding="utf-8") if own.exists() else report.TEMPLATE)
            return "", TYPES[".html"], page.encode()
        if name == "codes.json":
            return "", "application/json", json.dumps(report.codes(scoring, rule), indent=1).encode()
        if name == "events.csv":
            return f"{sid}-events.csv", "text/csv; charset=utf-8", report.events_csv(scoring).encode("utf-8-sig")
        if name == "study.edf":
            with tempfile.TemporaryDirectory() as folder:
                path, hidden = Path(folder) / "study.edf", q.get("anonymous") == "1"
                export_edf(scoring.study, path, scoring, hidden)
                return ("anonymous.edf" if hidden else f"{sid}.edf"), "application/octet-stream", path.read_bytes()
        raise KeyError("there is no such file")

    # --- requests that change something --------------------------------------

    def post(self, parts: list[str], body: bytes) -> Any:
        """Carry out a change."""
        if parts == ["import"]:
            return self.summary(import_edf(self.root, body))
        data = json.loads(body or b"{}")
        if _fits(parts, "demo"):
            return self.summary((make_eeg_demo if data.get("kind") == "eeg" else make_demo)(self.root))
        if _fits(parts, "eeg/config"):
            save_config(self.root, data)
            return self.eeg.config()
        if _fits(parts, "studies/*/eeg") or _fits(parts, "studies/*/eeg/*"):
            return self.eeg.post(parts[1], "".join(parts[3:]), data)
        if _fits(parts, "record"):
            with self.lock:
                if self.recording:
                    raise ValueError("a recording is already running")
                patient = {k: str(v)[:200] for k, v in data.get("patient", {}).items()}
                self.recorder = Recorder(self.root, patient, data["address"], int(data["device_id"]),
                                         bool(data.get("spares")), rate=int(data.get("rate") or RATE),
                                         **data.get("ports", {}))
                if data.get("impedance"):
                    self.recorder.study.info["impedance"] = data["impedance"]
                    self.recorder.study.save_info()
                self.recorder.start()
                return self.summary(self.recorder.study)
        if _fits(parts, "live"):
            return self.live(int(data.get("rate") or RATE), data.get("ports", {}))
        if _fits(parts, "studies/*/keep"):
            s = self.study(parts[1])
            s.info["patient"].update({k: str(v)[:200] for k, v in data.get("patient", {}).items() if v})
            s.info["live"] = False
            s.save_info()
            return self.summary(s)
        if _fits(parts, "studies/*/discard"):
            return self.discard(parts[1])
        if _fits(parts, "stop"):
            with self.lock:
                if self.recorder:
                    self.recorder.stop()
                    self._studies[self.recorder.study.id] = self.recorder.study
            return {}
        if _fits(parts, "studies/*/leads"):
            if not (self.recording and self.recorder and self.recorder.study.id == parts[1]):
                raise ValueError("leads can be checked only during a live session or a recording")
            return self.recorder.check(bool(data.get("on")))
        if _fits(parts, "impedance"):
            with self.lock:
                if self.recording:
                    raise ValueError("stop the recording before measuring impedance")
                return measure_impedance(data["address"], int(data["device_id"]), **data.get("ports", {}))
        if _fits(parts, "studies/*/scoring/*"):
            sid, scorer = parts[1], parts[3]
            scoring = self.scoring(sid, scorer)
            scoring.apply(data)
            return scoring.data
        if _fits(parts, "studies/*/analyze"):
            sid = parts[1]
            s = self.study(sid)
            stages, events = analysis.auto_score(s)
            scoring = self.scoring(sid, "Auto")
            scoring.apply({"op": "replace", "stages": stages, "events": events})
            return scoring.data
        if _fits(parts, "studies/*/copy"):
            sid = parts[1]
            source, target = self.scoring(sid, data["from"]), self.scoring(sid, data["to"])
            if target.data["events"] or target.data["stages"]:
                raise ValueError("the target scoring is not empty")
            target.apply({"op": "replace", "stages": source.hypnogram(), "events": source.data["events"]})
            target.apply({"op": "lights", "lights_off": source.data["lights_off"],
                          "lights_on": source.data["lights_on"]})
            return target.data
        raise KeyError("there is no such action")

    # --- live without setup --------------------------------------------------

    def find(self, ports: dict[str, int]) -> tuple[str, int]:
        """Return the amplifier used last if it answers, or else the first one heard."""
        memory = self.root / "last_amplifier.json"
        if memory.exists():
            last = json.loads(memory.read_text(encoding="utf-8"))
            device = GraelDevice(last["address"], last["device_id"], timeout=1.5, **ports)
            try:
                device.status()
                return last["address"], last["device_id"]
            except Exception as exc:
                log.info("the last amplifier does not answer: %s", exc)
            finally:
                device.close()
        for _ in range(6):
            for b in self.scanner(timeout=2):
                write_json(memory, {"address": b.address, "device_id": b.device_id})
                return b.address, b.device_id
        raise ValueError("No amplifier heard. Check that it is on and on this network.")

    def live(self, rate: int, ports: dict[str, int]) -> dict[str, Any]:
        """Show the amplifier at once; the session is stored, marked as live, until it is kept or discarded."""
        with self.lock:
            if not (self.recording and self.recorder):
                self.recorder = Recorder(self.root, {}, *self.find(ports), rate=rate, **ports)
                self.recorder.study.info["live"] = True
                self.recorder.study.save_info()
                self.recorder.start()
            return self.summary(self.recorder.study)

    def discard(self, study_id: str) -> dict[str, Any]:
        """Delete a live session that was not kept."""
        with self.lock:
            s = self.study(study_id)
            if not s.info.get("live"):
                raise ValueError("this study is kept and cannot be discarded")
            if self.recording and self.recorder and self.recorder.study is s:
                raise ValueError("stop the live session first")
            for attempt in range(10):
                try:
                    shutil.rmtree(s.path)
                    break
                except PermissionError:  # another request is still reading
                    if attempt == 9:
                        raise
                    time.sleep(0.2)
            if self.recorder and self.recorder.study is s:
                self.recorder = None
            self._studies.pop(study_id, None)
            self._trends.pop(study_id, None)
            self._scorings = {k: v for k, v in self._scorings.items() if k[0] != study_id}
            self.eeg.forget(study_id)
            return {}


def measure_impedance(address: str, device_id: int, **ports: int) -> dict[str, float | None]:
    """Measure the electrodes with the test tone of the amplifier, in ohms."""
    device = GraelAdapter(address, device_id, **ports)
    device.connect()
    try:
        device.configure([ChannelConfig(c.id, c.name, 512) for c in device.capabilities.channels.values()
                          if c.supports_impedance and not c.name.startswith("Channel ")])
        return {k: float(v) if math.isfinite(v) else None for k, v in device.measure_impedance().items()}
    finally:
        device.disconnect()


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    """Create the server for an application."""

    class Handler(BaseHTTPRequestHandler):
        """Answers requests of the page."""

        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            """Keep the terminal quiet."""

        def _send(self, code: int, kind: str, body: bytes, name: str = "") -> None:
            """Send a complete answer."""
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if name:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.end_headers()
            self.wfile.write(body)

        def _answer(self, work: Callable[[list[str], dict[str, str]], tuple[str, str, bytes]]) -> None:
            """Check where the request comes from, do the work, and turn errors into messages."""
            url = urlsplit(self.path)
            parts = [unquote(p) for p in url.path.split("/") if p]
            try:
                if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
                    raise PermissionError("open this program at 127.0.0.1")
                name, kind, body = work(parts, {k: v[0] for k, v in parse_qs(url.query).items()})
                self._send(200, kind, body, name)
            except ConnectionError:  # the page was closed before the answer was complete
                self.close_connection = True
            except Exception as exc:
                code = {KeyError: 404, ValueError: 400, PermissionError: 403}.get(type(exc), 500)
                if code == 500:
                    log.warning("request failed: %s", self.path, exc_info=exc)
                message = str(exc.args[0]) if exc.args else type(exc).__name__
                self._send(code, "application/json", json.dumps({"error": message}).encode())

        def do_GET(self) -> None:
            """Send the program itself, data, or a file."""
            def work(parts: list[str], q: dict[str, str]) -> tuple[str, str, bytes]:
                """Find what was asked for."""
                if parts[:1] == ["api"]:
                    return "", "application/json", _json(app.get(parts[1:], q))
                if parts[:1] == ["files"] and len(parts) == 4:
                    return app.file(parts, q)
                path = STATIC / (parts[0] if len(parts) == 1 else "index.html" if not parts else "?")
                if path.name not in {p.name for p in STATIC.iterdir()}:
                    raise KeyError("there is no such page")
                return "", TYPES[path.suffix], path.read_bytes()
            self._answer(work)

        def do_POST(self) -> None:
            """Carry out a change; the extra header keeps other web sites from sending one."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self.close_connection = True
                self._send(413, "application/json", b'{"error": "the file is too large"}')
                return
            body = self.rfile.read(length)

            def work(parts: list[str], q: dict[str, str]) -> tuple[str, str, bytes]:
                """Check the header and pass the request on."""
                if self.headers.get("X-Studio") != "1":
                    raise PermissionError("the request does not come from the program")
                return "", "application/json", _json(app.post(parts[1:], body))
            self._answer(work)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def _fits(parts: list[str], pattern: str) -> bool:
    """Whether the parts of an address match a pattern, in which ``*`` stands for anything."""
    wanted = pattern.split("/")
    return len(parts) == len(wanted) and all(w in ("*", p) for w, p in zip(wanted, parts))


def _json(data: Any) -> bytes:
    """Encode an answer."""
    return json.dumps(data, allow_nan=False).encode()


def main(argv: list[str] | None = None) -> None:
    """Start the program and open it in the browser."""
    p = argparse.ArgumentParser(prog="brainbox-studio", description="Record, review, score, and report sleep studies")
    p.add_argument("--folder", type=Path, default=Path.home() / "BrainboxStudies", help="where studies are kept")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)
    app = App(a.folder)
    server = make_server(app, a.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Brainbox Studio: {url}   studies: {app.root}   (Ctrl-C to stop)", flush=True)
    if not a.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.post(["stop"], b"")
        server.server_close()


if __name__ == "__main__":
    main()
