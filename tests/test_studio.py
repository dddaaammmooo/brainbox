"""Tests of the sleep study application in ``src/studio``."""

import datetime as dt
import http.client
import json
import socket
import threading
import time

import numpy as np
import pytest

from acquisition.compumedics.grael.simulator import GraelSimulator
from studio import analysis, demo, report
from studio.edfplus import export_edf, import_edf
from studio.recorder import Recorder
from studio.scoring import Scoring, compare, periodic, qualifies, statistics
from studio.server import App, make_server
from studio.study import Study, clean, list_studies

CHANNELS = [{"name": "C4", "unit": "V", "kind": "eeg"}, {"name": "SpO2", "unit": "%", "kind": "oximetry"}]


def small_study(root, epochs=20, rate=16):
    """A study with a sine and a constant SpO2 of 96 %."""
    study = Study.create(root, {"name": "Ann Example", "id": "A 1", "born": "1980-02-03", "sex": "female"},
                         CHANNELS, rate, dt.datetime(2026, 1, 2, 22, 30))
    t = np.arange(epochs * 30 * rate) / rate
    study.append(np.column_stack([50e-6 * np.sin(2 * np.pi * t), np.full(len(t), 96.0)]))
    return study


def add(scoring, kind, start, duration, **more):
    """Add an event."""
    scoring.apply({"op": "add", "event": {"type": kind, "start": start, "duration": duration, **more}})


@pytest.fixture(scope="module")
def night(tmp_path_factory):
    """The simulated night and its automatic scoring."""
    study = demo.make_demo(tmp_path_factory.mktemp("night"))
    return study, *analysis.auto_score(study)


# --- studies -----------------------------------------------------------------

def test_study_survives_reopening_and_reads_outside_the_recording(tmp_path):
    """Samples are found again, and time before and after the recording is missing, not zero."""
    study = small_study(tmp_path)
    again = Study(study.path)
    assert (again.seconds, again.epochs, again.start) == (600, 20, dt.datetime(2026, 1, 2, 22, 30))
    x = again.read(["SpO2"], -16, 32)[:, 0]
    assert np.isnan(x[:16]).all() and (x[16:] == 96).all()
    assert np.isnan(again.read(["SpO2"], again.samples - 1, again.samples + 3)[1:]).all()
    assert again.read(["C4"], again.samples + 5, again.samples + 9).shape == (4, 1)
    np.testing.assert_allclose(again.read(["C4"], -3, 40, 4)[:, 0][1:], again.read(["C4"], 1, 40, 4)[:, 0])
    second = small_study(tmp_path)
    assert second.path != study.path and len(list_studies(tmp_path)) == 2


def test_oximeter_codes_mean_no_reading():
    """The values seen on a real Grael without a finger in the probe are not shown as measurements."""
    assert np.isnan(clean("SpO2", np.array([32512.0, 127.0, 0.0]))).all()
    assert clean("SpO2", np.array([97.0, 97 * 256.0])).tolist() == [97, 97]
    assert np.isnan(clean("Pulse", np.array([511.0]))[0]) and clean("Pulse", np.array([60.0]))[0] == 60


# --- scoring -----------------------------------------------------------------

def test_changes_are_checked_saved_logged_and_undone(tmp_path):
    """A wrong change alters nothing; a right one survives reopening and can be taken back."""
    study = small_study(tmp_path)
    s = Scoring(study, "Kim")
    s.apply({"op": "stage", "epoch": 2, "stage": "N2"})
    add(s, "arousal", 70, 5)
    s.apply({"op": "update", "id": 1, "event": {"duration": 8}})
    for bad in ({"op": "stage", "epoch": 2, "stage": "N9"}, {"op": "stage", "epoch": 99, "stage": "W"}, {"op": "x"},
                {"op": "update", "id": 9, "event": {}}, {"op": "add", "event": {"type": "?", "start": 0, "duration": 1}},
                {"op": "add", "event": {"type": "arousal", "start": 1e6, "duration": 1}}):
        with pytest.raises(ValueError):
            s.apply(bad)
    again = Scoring(study, "Kim")
    assert again.hypnogram()[:3] == ["U", "U", "N2"] and again.data["events"][0]["duration"] == 8
    s.apply({"op": "delete", "id": 1})
    assert s.data["events"] == []
    s.apply({"op": "undo"})
    assert len(s.data["events"]) == 1
    Scoring(study, "Lee").apply({"op": "undo"})
    log = [json.loads(line) for line in (study.path / "audit.jsonl").read_text().splitlines()]
    assert [e["op"] for e in log] == ["stage", "add", "update", "delete", "undo", "undo"] and log[0]["who"] == "Kim"
    with pytest.raises(ValueError):
        Scoring(study, "../evil")


def test_hypopnea_rules():
    """The three rules differ exactly in what has to accompany a hypopnea."""
    h = {"type": "hypopnea", "start": 100, "duration": 20}
    fall = {"type": "desaturation", "start": 115, "duration": 20, "drop": 3.5}
    wake = {"type": "arousal", "start": 121, "duration": 5}
    assert [qualifies(h, [h], r) for r in ("aasm", "cms", "lab")] == [False, False, True]
    assert [qualifies(h, [h, fall], r) for r in ("aasm", "cms")] == [True, False]
    assert [qualifies(h, [h, wake], r) for r in ("aasm", "cms")] == [True, False]
    assert qualifies(h, [h, {**fall, "drop": 4}], "cms")
    assert not qualifies(h, [h, {**fall, "start": 160}, {**wake, "start": 130}], "aasm")


def test_periodic_limb_movements():
    """Only series of four or more with 5 to 90 s between onsets count."""
    def at(*starts):
        """Movements at these times."""
        return [{"start": s} for s in starts]
    assert periodic(at(0, 20, 40)) == 0
    assert periodic(at(0, 20, 40, 60)) == 4
    assert periodic(at(0, 20, 40, 60, 200, 220)) == 4
    assert periodic([]) == 0


def test_statistics_by_hand(tmp_path):
    """Ten minutes: 2 wake, then 4 N2 supine and 4 REM on the left, with events placed by hand."""
    study = small_study(tmp_path)
    s = Scoring(study, "Kim")
    for i in range(20):
        s.apply({"op": "stage", "epoch": i, "stage": "W" if i < 4 else "N2" if i < 12 else "R"})
    add(s, "chart", 0, 0, position="Supine", pressure=5)
    add(s, "chart", 360, 0, position="Left", pressure=8)
    add(s, "obstructive", 30, 15)     # awake: does not count
    add(s, "obstructive", 150, 30)    # N2, supine
    add(s, "hypopnea", 200, 20)       # N2, supine, with an arousal
    add(s, "arousal", 221, 5)
    add(s, "hypopnea", 400, 20)       # REM, nothing with it
    add(s, "rera", 500, 12)
    st = statistics(s)
    assert st["sleep"]["tst_min"] == 8 and st["sleep"]["sleep_latency_min"] == 2 and st["unscored"] == 0
    assert st["ahi"] == pytest.approx(2 / (8 / 60)) and st["rdi"] == pytest.approx(3 / (8 / 60))
    assert st["ahi_supine"] == pytest.approx(2 / (4 / 60)) and st["ahi_rem"] == 0 and st["ahi_supine_rem"] is None
    assert statistics(s, "cms")["ahi"] == pytest.approx(1 / (8 / 60))
    assert statistics(s, "lab")["ahi"] == pytest.approx(3 / (8 / 60))
    assert st["longest_event_s"] == 30 and st["oxygen"]["mean"] == 96 and st["oxygen"]["hypoxic_burden"] == 0
    assert [(t["pressure"], t["sleep_min"], t["rem_min"]) for t in st["titration"]] == [(5, 4, 0), (8, 4, 4)]
    s.apply({"op": "lights", "lights_off": 120, "lights_on": 360})
    limited = statistics(s)
    assert limited["sleep"]["tib_min"] == 4 and limited["sleep"]["sleep_latency_min"] == 0
    with pytest.raises(ValueError):
        statistics(s, "other")
    assert statistics(Scoring(study, "Nobody"))["ahi"] is None


def test_desaturation_depth_and_artifacts(tmp_path):
    """The fall is measured from the signal, and marked artifacts leave the oxygen figures."""
    study = Study.create(tmp_path, {}, CHANNELS, 16)
    spo2 = np.full(300 * 16, 96.0)
    spo2[100 * 16:120 * 16] = 91
    spo2[200 * 16:210 * 16] = 60
    study.append(np.column_stack([np.zeros(len(spo2)), spo2]))
    s = Scoring(study, "Kim")
    s.apply({"op": "replace", "stages": ["N2"] * 10, "events": []})
    add(s, "desaturation", 98, 20)
    add(s, "obstructive", 85, 15)
    assert (s.data["events"][1]["drop"], s.data["events"][1]["low"]) == (5, 91)
    assert statistics(s)["oxygen"]["low"] == 60
    add(s, "spo2_artifact", 199, 12)
    st = statistics(s)
    assert st["oxygen"]["low"] == 91 and st["odi4"] == pytest.approx(12)
    assert st["oxygen"]["hypoxic_burden"] == pytest.approx(5 * 20 / 60 / (5 / 60))


def test_comparison(tmp_path):
    """Agreement and kappa match a calculation by hand."""
    study = small_study(tmp_path)
    a, b = Scoring(study, "A"), Scoring(study, "B")
    a.apply({"op": "replace", "stages": ["W"] * 10 + ["N2"] * 10,
             "events": [{"type": "obstructive", "start": 400, "duration": 20}]})
    b.apply({"op": "replace", "stages": ["W"] * 5 + ["N2"] * 15,
             "events": [{"type": "hypopnea", "start": 410, "duration": 20}]})
    c = compare(a, b)
    assert c["agreement"] == 0.75 and c["kappa"] == pytest.approx(0.5)
    assert c["events"]["respiratory"] == {"a": 1, "b": 1, "matched": 1} and len(c["differences"]) == 5
    assert compare(a, Scoring(study, "Empty"))["kappa"] is None


# --- analysis ----------------------------------------------------------------

def test_automatic_scoring_finds_the_known_events(night):
    """Every simulated apnea is found with its type and time, and nothing is invented."""
    _, _, events = night
    found = [e for e in events if e["type"] in ("obstructive", "central", "mixed", "hypopnea")]
    assert [e["type"] for e in found] == [kind for kind, _, _ in demo.TRUTH]
    for e, (_, start, duration) in zip(found, demo.TRUTH):
        assert abs(e["start"] - start) < 4 and abs(e["duration"] - duration) < 6
    assert sum(e["type"] == "desaturation" for e in events) == 4
    assert sum(e["type"] == "limb" and e["side"] == "Leg/L" for e in events) == 6
    assert not [e for e in events if e.get("side") == "Leg/R"]


def test_automatic_stages_are_a_usable_draft(night):
    """Most epochs of the simulated night get their stage."""
    study, stages, _ = night
    truth = [next(s for e, s in reversed(demo.PLAN) if e <= i) for i in range(study.epochs)]
    assert len(stages) == study.epochs
    assert np.mean([a == b for a, b in zip(stages, truth)]) > 0.7


def test_traces(night, tmp_path):
    """Differences, filters, and derived signals; unknown channels are missing, not an error."""
    study, _, _ = night
    c4, m1 = (analysis.trace(study, {"channel": c}, 600, 30) for c in ("C4", "M1"))
    np.testing.assert_allclose(analysis.trace(study, {"channel": "C4", "ref": "M1"}, 600, 30), c4 - m1, atol=1e-12)
    ecg = analysis.trace(study, {"channel": "M1"}, 0, 30)
    freed = analysis.trace(study, {"channel": "M1", "ecg_free": True}, 0, 30)
    assert np.ptp(freed) < 0.6 * np.ptp(ecg)
    angle = analysis.trace(study, {"derive": "phase"}, 600, 30)
    assert np.median(angle) == pytest.approx(360 * 0.25 * 40 / 256, abs=3)
    assert np.isfinite(analysis.trace(study, {"derive": "sum", "lp": 5}, 600, 30)).all()
    assert np.isnan(analysis.trace(study, {"channel": "none"}, 0, 30)).all()
    other = small_study(tmp_path)
    assert np.isnan(analysis.trace(other, {"derive": "sum"}, 0, 30)).all()
    assert np.isnan(analysis.trace(other, {"channel": "C4"}, 590, 30)[-16 * 20:]).all()


def test_filter_bridges_gaps():
    """Hum disappears, the signal stays, and missing samples remain missing."""
    t = np.arange(2560) / 256
    x = np.sin(2 * np.pi * 5 * t) + 10 * np.sin(2 * np.pi * 50 * t)
    x[1000:1010] = np.nan
    y = analysis.filtered(x, 256, 0.5, 30, 50)
    assert np.isnan(y[1000:1010]).all() and np.nanmax(np.abs(y[300:900])) < 1.3
    assert np.isnan(analysis.filtered(np.full(100, np.nan), 256, 1)).all()


def test_trends_and_split_advice(night):
    """Trends show the falls of oxygen; treatment is advised only when all limits are met."""
    study, stages, events = night
    t = analysis.trends(study)
    assert t["pulse"][0] == 63 and min(t["spo2_low"]) == 90 and t["breaths"][5] == pytest.approx(15, abs=1)
    s = Scoring(study, "Split")
    s.apply({"op": "replace", "stages": stages, "events": events})
    st = statistics(s)
    assert analysis.split_advice(st, {"sleep_min": 20, "ahi": 2, "spo2_low": 92})["met"]
    assert not analysis.split_advice(st, {"sleep_min": 20, "ahi": 90})["met"]
    assert not analysis.split_advice(st, {})["met"]


# --- files -------------------------------------------------------------------

def test_edf_round_trip(tmp_path):
    """Signals, units, stages, events, and the patient come back; anonymous files do not name the patient."""
    study = small_study(tmp_path / "a")
    study.append(np.full((16, 2), np.nan))
    s = Scoring(study, "Kim")
    s.apply({"op": "stage", "epoch": 3, "stage": "R"})
    s.apply({"op": "lights", "lights_off": 5})
    add(s, "obstructive", 100.5, 12)
    add(s, "note", 50, 0, text="Ann Example coughs")
    export_edf(study, tmp_path / "x.edf", s)
    raw = (tmp_path / "x.edf").read_bytes()
    assert raw[8:88].decode().split() == ["A_1", "F", "03-FEB-1980", "Ann_Example"]
    assert b"Signal lost" in raw
    back = import_edf(tmp_path / "b", raw)
    assert back.names == study.names and back.start == study.start and back.info["patient"]["name"] == "Ann Example"
    np.testing.assert_allclose(back.read(["C4"], 0, 2000), study.read(["C4"], 0, 2000), atol=5e-9)
    np.testing.assert_allclose(back.read(["SpO2"], 0, 2000), 96, atol=0.01)
    scored = Scoring(back, "Imported")
    assert scored.hypnogram()[3] == "R"
    assert [(e["type"], e["start"]) for e in scored.data["events"] if e["start"] > 40][:2] == [
        ("note", 50), ("obstructive", 100.5)]
    export_edf(study, tmp_path / "y.edf", s, anonymous=True)
    assert b"Example" not in (tmp_path / "y.edf").read_bytes()
    for bad in (b"", b"hello" * 100, raw[:192] + b"EDF+D" + raw[197:]):
        with pytest.raises(ValueError):
            import_edf(tmp_path / "b", bad)
    with pytest.raises(ValueError):
        export_edf(Study.create(tmp_path, {}, CHANNELS, 16), tmp_path / "z.edf")


def test_report_escapes_text_and_marks_drafts(tmp_path):
    """Names cannot inject markup, own templates work, and automatic scoring is pointed out."""
    study = small_study(tmp_path)
    study.info["patient"]["name"] = "<script>x"
    s = Scoring(study, "Auto")
    add(s, "note", 10, 0, text="=1+1 <b>")
    add(s, "chart", 20, 0, position="Left", pressure=7)
    page = report.render(s)
    assert "<script>x" not in page and "&lt;script&gt;x" in page and "automatic draft" in page and "{{" not in page
    assert report.render(s, template="{{ahi}} {{typo}}") == "&ndash; {{typo}}"
    assert "'=1+1" not in report.events_csv(s) and "Note: =1+1" in report.events_csv(s)
    s.apply({"op": "stage", "epoch": 1, "stage": "N2"})
    add(s, "arousal", 40, 3, text="=evil")
    assert ",'=evil" in report.events_csv(s) and "M" in report.hypnogram_svg(["U", "N2", "R"])


# --- recording and server ----------------------------------------------------

def free_port(kind):
    """Return a port that is free at the moment."""
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(test, seconds=15):
    """Wait until a condition holds."""
    end = time.monotonic() + seconds
    while not test():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)


def test_recording_keeps_time_across_an_interruption(tmp_path):
    """The amplifier disappears for a moment; the gap is missing data and later samples keep their time."""
    control, stream, beacon = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)

    def simulator():
        """An amplifier at the same address."""
        return GraelSimulator(7, "Bench", "127.0.0.1", control, stream, ("127.0.0.1", beacon)).start()

    sim = simulator()
    rec = Recorder(tmp_path, {"id": "T"}, "127.0.0.1", 7, control_port=control, stream_port=stream, retry_s=0.1)
    begun = time.monotonic()
    rec.start()
    wait_for(lambda: rec.study.samples > 256)
    sim.stop()
    wait_for(lambda: rec.state.startswith("Reconnecting"))
    time.sleep(0.5)
    sim = simulator()
    before = rec.study.samples
    wait_for(lambda: rec.study.samples > before + 400)
    rec.stop()
    sim.stop()
    study = Study(rec.study.path)
    assert "Channel 23" not in study.names and "SpO2" in study.names
    assert rec.lost > 50 and rec.state == "Finished"
    assert abs(study.seconds - (time.monotonic() - begun)) < 4
    x = study.read(["SpO2"])[:, 0]
    assert np.isnan(x).sum() == rec.lost and np.nanmin(x) == 97


def test_the_program_from_recording_to_report(tmp_path):
    """Everything the page does, over HTTP, with a simulated amplifier."""
    control, stream, beacon = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)
    ports = {"control_port": control, "stream_port": stream}
    app = App(tmp_path, scanner=lambda timeout: [])
    server = make_server(app, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, data=None, headers=None, raw=None):
        """Send one request and return its status and content."""
        c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
        body = raw if raw is not None else json.dumps(data or {})
        c.request(method, path, body if method == "POST" else None, {"X-Studio": "1", **(headers or {})})
        r = c.getresponse()
        content = r.read()
        c.close()
        return r.status, json.loads(content) if "json" in r.headers["Content-Type"] else content

    sim = GraelSimulator(7, "Bench", "127.0.0.1", control, stream, ("127.0.0.1", beacon)).start()
    try:
        assert call("GET", "/")[0] == 200 and call("GET", "/../pyproject.toml")[0] == 404
        assert call("GET", "/", headers={"Host": "evil.example"})[0] == 403
        assert call("POST", "/api/stop", headers={"X-Studio": "0"})[0] == 403
        assert call("GET", "/api/devices") == (200, [])
        target = {"address": "127.0.0.1", "device_id": 7, "ports": ports}
        status, ohms = call("POST", "/api/impedance", target)
        assert status == 200 and "C4" in ohms
        _, made = call("POST", "/api/record", {**target, "patient": {"name": "Test"}, "impedance": ohms})
        sid = made["id"]
        assert call("POST", "/api/record", target)[0] == 400 and call("POST", "/api/impedance", target)[0] == 400
        wait_for(lambda: call("GET", f"/api/studies/{sid}")[1]["seconds"] > 2)
        assert call("GET", "/api/config")[1]["recording"] == sid
        assert call("GET", f"/api/studies/{sid}")[1]["recording"]["state"] == "Recording"
        note = {"op": "add", "event": {"type": "note", "start": 1, "duration": 0, "text": "hello"}}
        assert call("POST", f"/api/studies/{sid}/scoring/Kim", note)[1]["events"][0]["text"] == "hello"
        call("POST", "/api/stop")
        done = call("GET", f"/api/studies/{sid}")[1]
        assert done["recording"] is None and done["impedance"] == ohms and done["scorers"] == ["Kim"]

        _, night = call("POST", "/api/demo")
        base = f"/api/studies/{night['id']}"
        assert len(call("GET", "/api/studies")[1]) == 2
        traces = json.dumps([{"channel": "C4", "ref": "M1", "hp": 0.3, "lp": 35}, {"derive": "sum"}])
        for seconds, per_trace in ((30, 30 * 256), (3600, 2 * (3600 * 256 // 113))):
            path = f"{base}/signals?start=0&seconds={seconds}&traces=" + traces.replace('"', "%22").replace(" ", "")
            got = call("GET", path)[1]["traces"]
            assert len(got) == 2 and abs(len(got[0]) * 3 / 4 / 4 - per_trace) < 3
        assert call("GET", f"{base}/signals?start=0&seconds=99999&traces=[]")[0] == 400
        assert call("POST", f"{base}/analyze")[1]["events"]
        assert call("POST", f"{base}/copy", {"from": "Auto", "to": "Kim"})[0] == 200
        assert call("POST", f"{base}/copy", {"from": "Auto", "to": "Kim"})[0] == 400
        assert call("GET", f"{base}/compare?a=Auto&b=Kim")[1]["agreement"] == 1
        assert call("GET", f"{base}/stats/Kim?rule=cms")[1]["ahi"] > 0
        assert call("GET", f"{base}/split/Kim?sleep_min=10&ahi=1")[1]["met"]
        assert call("GET", f"{base}/trends")[1] == call("GET", f"{base}/trends")[1]
        assert call("GET", f"{base}/scoring/Kim")[1]["events"]
        files = f"/files/{night['id']}/Kim"
        assert b"Sleep study report" in call("GET", f"{files}/report.html")[1]
        (tmp_path / "report_template.html").write_text("Own {{counts.central}}")
        assert call("GET", f"{files}/report.html")[1] == b"Own 1"
        assert "ahi" in call("GET", f"{files}/codes.json")[1] and b"Stage N2" in call("GET", f"{files}/events.csv")[1]
        edf = call("GET", f"{files}/study.edf?anonymous=1")[1]
        status, imported = call("POST", "/api/import", raw=edf)
        assert status == 200 and imported["scorers"] == ["Imported"] and imported["seconds"] == 3600
        for path in ("/api/studies/none", "/api/x", f"{files}/x"):
            assert call("GET", path)[0] == 404
        assert call("POST", "/api/x")[0] == 404
    finally:
        app.post(["stop"], b"")
        server.shutdown()
        server.server_close()
        sim.stop()


# --- unusual input -----------------------------------------------------------

def test_studies_with_few_or_no_signals(tmp_path):
    """Automatic scoring and trends cope with missing channels, an empty study, and a dead signal."""
    empty = Study.create(tmp_path, {}, CHANNELS, 16)
    assert analysis.auto_score(empty) == ([], []) and analysis.trends(empty)["spo2"] == []
    names = ["C4", "M1", "Pressure", "Leg/L", "SpO2"]
    dead = Study.create(tmp_path, {}, [{"name": n, "unit": "V"} for n in names], 256)
    dead.append(np.zeros((61 * 256, 5)))
    assert analysis.auto_score(dead) == (["U", "U"], [])
    assert analysis.trends(dead)["spo2"] == [None, None]
    short = Study.create(tmp_path, {}, [{"name": n, "unit": "V"} for n in ("C3", "M2", "Pressure", "Leg/R")], 256)
    short.append(np.zeros((256, 4)))
    assert analysis.auto_score(short) == ([], [])


def test_small_analysis_cases():
    """Too few heartbeats change nothing, and the breathing detector tells mixed apneas and works without belts."""
    x = np.random.default_rng(1).standard_normal(2560)
    assert analysis.remove_ecg(x, np.zeros(2560), 256) is x
    assert analysis.filtered(x, 256, lp=500) is not None
    t = np.arange(600 * analysis.SLOW) / analysis.SLOW
    breath = np.sin(2 * np.pi * 0.25 * t)
    stop = (t > 300) & (t < 340)
    flow = np.where(stop, 0.01, 1) * breath
    effort = np.where(stop & (t < 320), 0.01, 1) * breath
    assert [e["type"] for e in analysis.breathing_events(flow, [effort])] == ["mixed"]
    assert [e["type"] for e in analysis.breathing_events(flow, [])] == ["obstructive"]
    blip = np.where((t > 300) & (t < 306), 0.4, 1) * breath
    assert analysis.breathing_events(blip, []) == []
    dip = np.full(300 * analysis.SLOW, 96.0)
    dip[800:808] = 90
    assert analysis.desaturations(dip) == []


def test_edf_details(tmp_path):
    """Many notes fit, odd headers are repaired or refused, and repeated names stay distinct."""
    study = Study.create(tmp_path / "a", {"born": "unknown"}, [
        {"name": "A", "unit": "V", "kind": "dc"}, {"name": "A2", "unit": "", "kind": "other"}], 16)
    study.append(np.ones((40, 2)))
    s = Scoring(study, "Kim")
    s.apply({"op": "replace", "stages": [], "events": [
        {"type": "note", "start": 1, "duration": 0, "text": "word " * 30} for _ in range(5)]})
    export_edf(study, tmp_path / "x.edf", s)
    raw = bytearray((tmp_path / "x.edf").read_bytes())
    export_edf(study, tmp_path / "plain.edf")
    assert Scoring(import_edf(tmp_path / "b", (tmp_path / "plain.edf").read_bytes()), "Imported").data["events"] == []
    raw[256 + 16:256 + 32] = b"A".ljust(16)
    back = import_edf(tmp_path / "b", bytes(raw))
    assert back.names == ["A", "A'"] and len(Scoring(back, "Imported").data["events"]) == 5
    for at, text, message in ((244, b"0       ", "readable"), (244, b"0.001   ", "rate")):
        bad = bytearray(raw)
        bad[at:at + 8] = text
        with pytest.raises(ValueError, match=message):
            import_edf(tmp_path / "b", bytes(bad))
    with pytest.raises(ValueError, match="no signals"):
        import_edf(tmp_path / "b", bytes(raw[:1024]))


def test_recorder_fills_lost_frames(tmp_path, monkeypatch):
    """Frames missing inside a connection are stored as missing samples."""
    from types import SimpleNamespace

    from studio import recorder

    class Device:
        """An amplifier that loses three frames and then ends the stream."""

        def __init__(self, *target):
            """Accept any target."""

        def __enter__(self):
            """Open."""
            return self

        def __exit__(self, *exc):
            """Close."""

        def test_signal_off(self):
            """Accept the command."""

        def start(self, rate):
            """Return the stream."""
            return self

        def frames(self):
            """Yield frames 0, 1, 5, and 6."""
            for seq in (0, 1, 5, 6):
                yield SimpleNamespace(seq=seq, floats=(1.0,) * 56, ints=(97, 60, 0, 0))

    monkeypatch.setattr(recorder, "GraelDevice", Device)
    rec = Recorder(tmp_path, {}, "x", 1, spares=True)
    with pytest.raises(ConnectionError):
        rec._stream()
    x = rec.study.read(["Fp1"])[:, 0]
    assert np.isnan(x).tolist() == [False, False, True, True, True, False, False] and len(rec.study.names) == 60


def test_server_edges(tmp_path, monkeypatch):
    """Too large and failing requests get an answer, and the command starts and stops the program."""
    from studio import server

    app = App(tmp_path)
    monkeypatch.setattr(app, "get", lambda parts, q: 1 / 0)
    web = make_server(app, 0)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    c = http.client.HTTPConnection("127.0.0.1", web.server_address[1], timeout=10)
    c.request("GET", "/api/config")
    r = c.getresponse()
    r.read()
    assert r.status == 500
    c.putrequest("POST", "/api/import")
    c.putheader("Content-Length", str(server.MAX_BODY + 1))
    c.endheaders()
    assert c.getresponse().status == 413
    c.close()
    web.shutdown()
    web.server_close()

    opened = []
    monkeypatch.setattr(server.webbrowser, "open", opened.append)

    def interrupt(self):
        """Press Ctrl-C at once."""
        raise KeyboardInterrupt

    monkeypatch.setattr(server.ThreadingHTTPServer, "serve_forever", interrupt)
    server.main(["--folder", str(tmp_path), "--port", "0"])
    server.main(["--folder", str(tmp_path), "--port", "0", "--no-browser"])
    assert len(opened) == 1


# --- live without setup ------------------------------------------------------

def test_live_needs_no_setup(tmp_path):
    """One request finds the amplifier and shows it; the session is kept or discarded afterwards."""
    from types import SimpleNamespace

    control, stream, beacon = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)
    ports = {"control_port": control, "stream_port": stream}
    heard = [[], [SimpleNamespace(address="127.0.0.1", device_id=7, name="Bench")]]
    app = App(tmp_path, scanner=lambda timeout: heard.pop(0))

    def post(path, **data):
        """Send a request to the application."""
        return app.post(path.split("/"), json.dumps(data).encode())

    with GraelSimulator(7, "Bench", "127.0.0.1", control, stream, ("127.0.0.1", beacon)):
        made = post("live", rate=512, ports=ports)
        assert made["live"] and made["rate"] == 512 and made["patient"] == {}
        assert post("live", ports=ports)["id"] == made["id"]
        wait_for(lambda: app.recorder.study.seconds > 1)
        with pytest.raises(ValueError, match="stop"):
            post(f"studies/{made['id']}/discard")
        post("stop")
        assert post(f"studies/{made['id']}/keep", patient={"name": "Ann"})["patient"]["name"] == "Ann"
        with pytest.raises(ValueError, match="kept"):
            post(f"studies/{made['id']}/discard")
        again = post("live", ports=ports)  # nothing left to hear: the last amplifier is remembered
        post("stop")
        app.get(["studies", again["id"], "eeg"], {})
        post(f"studies/{again['id']}/discard")
    assert [s.id for s in list_studies(tmp_path)] == [made["id"]] and not Study(tmp_path / made["id"]).info["live"]
    with pytest.raises(KeyError):
        app.get(["studies", again["id"]], {})


def test_live_without_an_amplifier(tmp_path):
    """A missing amplifier gives a message, also when the remembered one does not answer."""
    app = App(tmp_path, scanner=lambda timeout: [])
    (tmp_path / "last_amplifier.json").write_text('{"address": "127.0.0.1", "device_id": 7}')
    ports = {"control_port": free_port(socket.SOCK_DGRAM), "stream_port": 1}
    with pytest.raises(ValueError, match="No amplifier"):
        app.post(["live"], json.dumps({"ports": ports}).encode())
    rec = Recorder(tmp_path, {}, "127.0.0.1", 7, retry_s=0.1, **ports)
    rec._stream = lambda: 1 / 0
    rec.start()
    wait_for(lambda: "another program" in rec.state)
    rec.stop()


def test_discard_waits_for_readers(tmp_path, monkeypatch):
    """A file that is still being read is deleted a moment later; one that stays in use gives an error."""
    from studio import server

    app, remove, fails = App(tmp_path), server.shutil.rmtree, [1, 1]
    study = small_study(tmp_path, 1)
    study.info["live"] = True
    study.save_info()

    def busy(path):
        """Fail while there are readers."""
        if fails:
            fails.pop()
            raise PermissionError(13, "in use")
        remove(path)

    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server.shutil, "rmtree", busy)
    app.post(["studies", study.id, "discard"], b"")
    assert not study.path.exists()
    fails.extend([1] * 10)
    other = small_study(tmp_path, 1)
    other.info["live"] = True
    other.save_info()
    with pytest.raises(PermissionError):
        app.post(["studies", other.id, "discard"], b"")


def test_filters_are_calm_at_the_newest_sample():
    """Strong mains hum and an offset do not ring where a live recording ends."""
    r = 512
    t = np.arange(20 * r) / r
    for phase in np.linspace(0, np.pi, 7):
        wave = 20 * np.sin(2 * np.pi * 10 * t)
        hum = 1200 * np.sin(2 * np.pi * 50 * t + phase) + 300 * np.sin(2 * np.pi * 150 * t + 2 * phase)
        x = np.concatenate([wave + hum + 30000, np.full(10 * r, np.nan)])
        y = analysis.filtered(x, r, 0.5, 70, 50)
        assert np.isnan(y[20 * r:]).all()
        assert np.abs(y[10 * r:20 * r] - wave[10 * r:]).max() < 25
    assert np.isnan(analysis.filtered(np.full(99, np.nan), r, 1)).all()


# --- lead check --------------------------------------------------------------

def test_leads_are_checked_during_a_recording(tmp_path, monkeypatch):
    """The test tone shows the contact of each lead, never reaches the study, and always ends."""
    monkeypatch.setattr("studio.recorder.CHECK_S", 1.5)
    control, stream, beacon = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)
    app = App(tmp_path, scanner=lambda timeout: [])
    with GraelSimulator(7, "Bench", "127.0.0.1", control, stream, ("127.0.0.1", beacon)) as sim:
        sim.ohms.update({8: 1e9, 9: 40e3})
        made = app.post(["record"], json.dumps({"address": "127.0.0.1", "device_id": 7, "ports": {
            "control_port": control, "stream_port": stream}}).encode())
        path = ["studies", made["id"], "leads"]

        def check(on=True):
            """Ask for the state of the leads as the page does."""
            return app.post(path, json.dumps({"on": on}).encode())

        wait_for(lambda: app.recorder.study.seconds > 1)
        assert check() == {"on": True, "ohms": {}, "spo2": None}
        wait_for(lambda: check()["ohms"])
        got = check()
        assert got["spo2"] and got["ohms"]["Fp1"] == pytest.approx(5e3, rel=0.05)
        assert got["ohms"]["C3"] > 200e3 and got["ohms"]["Cz"] == pytest.approx(40e3, rel=0.05)
        assert "Thor" not in got["ohms"] and sim.waveform[0]
        wait_for(lambda: not sim.waveform[0])  # nobody asks any more
        assert not app.recorder.checking and app.recorder.study.info["impedance"]["Cz"] == got["ohms"]["Cz"]
        ended = app.recorder.study.seconds
        wait_for(lambda: app.recorder.study.seconds > ended + 3)
        check()
        wait_for(lambda: sim.waveform[0])
        assert not check(False)["on"]
        wait_for(lambda: not sim.waveform[0])
        check()
        wait_for(lambda: sim.waveform[0])
        app.post(["stop"], b"")
        assert not sim.waveform[0] and app.recorder.lost < 256
        with pytest.raises(ValueError, match="live"):
            check()
    x = app.study(made["id"]).read(["C3", "Thor"])
    assert np.isnan(x[:, 0]).sum() > 256 and np.nanmax(np.abs(x[:, 0])) < 60e-6
    assert np.isfinite(x[-256 * 3:, 1]).all()
