"""Tests of the EEG workspace in ``src/studio``."""

import base64
import datetime as dt
import http.client
import io
import json
import threading
import zipfile

import numpy as np
import pytest

from studio import eeg, eeg_demo, eeg_review
from studio.edfplus import import_edf
from studio.eeg_review import Review, load_config, render, save_config, subtract, union
from studio.scoring import Scoring
from studio.server import App, make_server
from studio.study import Study

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def head_study(root, data, rate=256, patient=None):
    """A study with the given microvolt signals by channel name."""
    study = Study.create(root, patient or {"name": "Ann <Example>"},
                         [{"name": n, "unit": "%" if n == "SpO2" else "V", "kind": "eeg"} for n in data], rate,
                         dt.datetime(2026, 1, 2, 9, 0))
    study.append(np.column_stack([x if n == "SpO2" else np.asarray(x) * 1e-6 for n, x in data.items()]))
    return study


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    """The simulated EEG."""
    return eeg_demo.make_eeg_demo(tmp_path_factory.mktemp("eeg"))


# --- montages ----------------------------------------------------------------

def test_names_from_other_systems_are_recognised():
    """Older electrode names and the additions of EDF files lead to the same electrode."""
    names = {"EEG T3-REF": "T7", "fp1": "Fp1", "A2": "M2", "EEG FZ": "Fz", "T6-LE": "P8", "Fp1-F7": None, "ECG": None}
    assert {n: eeg.canonical(n) for n in names} == names


def test_references_are_calculated(tmp_path):
    """Pairs, average, ears, Laplacian, and derived inputs give the expected voltages."""
    n = 1024
    study = head_study(tmp_path, {"Fp1": np.full(n, 10.0), "T3": np.full(n, 4.0), "Cz": np.full(n, 1.0),
                                  "M1": np.full(n, 2.0), "M2": np.full(n, 6.0), "ECG": np.full(n, 9.0)})
    rows = [("Fp1", "T7", 6), ("Fp1", "AVG", 5), ("Cz", "EARS", -3), ("Fp1", "", 10), ("T7", "mix", -3), ("ECG", "", 9)]
    traces = [{"a": a, "b": b} for a, b, _ in rows]
    x = eeg.page(study, traces, 0, 2, {"mix": {"Fp1": 0.5, "Cz": 2}})
    np.testing.assert_allclose(x[:, 100] * 1e6, [v for _, _, v in rows], atol=1e-3)
    assert abs(eeg.page(study, [{"a": "Cz", "b": "LAP"}], 0, 1)[0, 5] * 1e6 + 6) < 3
    assert np.isnan(eeg.page(study, [{"a": "O1", "b": ""}, {"a": "gap"}], 0, 1)).all()
    assert np.isnan(eeg.page(study, [{"a": "Fp1", "b": "nothing"}], 0, 1)).all()
    np.testing.assert_allclose(eeg.page(study, [{"a": "Fp1", "dc": True}], 0, 1), 0, atol=1e-9)


def test_filters_apply_to_each_trace(tmp_path):
    """Traces of one page may use different filters."""
    t = np.arange(20 * 256) / 256
    study = head_study(tmp_path, {"Cz": 50 * np.sin(2 * np.pi * 10 * t) + 50 * np.sin(2 * np.pi * 50 * t) + 1000})
    plain, clean, slow = eeg.page(study, [{"a": "Cz"}, {"a": "Cz", "hp": 0.5, "notch": 50}, {"a": "Cz", "hp": .5, "lp": 3}], 5, 5)
    assert plain.mean() > 900e-6 and abs(clean.mean()) < 1e-6
    assert abs(clean.std() * 1e6 - 50 / 2 ** .5) < 2 and slow.std() < 2e-6


def test_standard_montages_use_known_electrodes():
    """Every built-in montage can be shown with the electrodes of the Grael."""
    known = {*eeg.POSITIONS, "AVG", "EARS", "LAP", "", "ECG", "gap"}
    assert len(eeg.MONTAGES) >= 7
    for traces in eeg.MONTAGES.values():
        assert traces and all({t["a"], t.get("b", "")} <= known for t in traces)


# --- analysis ----------------------------------------------------------------

def test_maps_and_spectra_find_the_alpha_rhythm(recording):
    """The simulated alpha rhythm is strongest at the back of the head."""
    bands = eeg.band_maps(recording, 70, 10)
    alpha = {k: v["alpha1"] for k, v in bands["percent"].items()}
    assert alpha["O1"] > 80 and alpha["O1"] > alpha["Fp1"] and abs(sum(bands["percent"]["O1"].values()) - 100) < 0.1
    assert bands["ratio"]["O1"] < bands["ratio"]["Fp1"]
    maps = eeg.voltage_maps(recording, 70, 6, 0.25)
    assert len(maps["frames"]) == 6 and len(maps["frames"][0]) == len(maps["electrodes"]) == 19
    c = eeg.coherence(recording, "O1", "O2", 62, 20)
    at10 = min(range(len(c["f"])), key=lambda i: abs(c["f"][i] - 10))
    assert c["coherence"][at10] > 0.7 and c["bands"]["alpha1"]["O2"] > c["bands"]["alpha1"]["Fp1"]
    s = eeg.spectrum(recording, [{"a": "O1", "b": ""}], 70, 10)
    assert 9 < s["peak"][0] < 11
    d = eeg.overview(recording, "O1", 100)
    assert len(d["power"]) == 100 and len(d["power"][0]) == len(d["f"]) and d["amplitude"][30] > 0


def test_missing_data_does_not_break_the_analysis(tmp_path):
    """Electrodes without signal have no value, and very short stretches are refused."""
    gone = head_study(tmp_path, {"Cz": np.full(2560, np.nan), "Pz": np.sin(np.arange(2560))})
    assert eeg.voltage_maps(gone, 2, 1, 1)["frames"][0][0] is None
    assert eeg.band_maps(gone, 0, 4)["percent"]["Cz"] == {k: None for k in eeg.BANDS}
    assert eeg.overview(gone, "Cz", 5)["power"][0][0] is None
    assert eeg.coherence(gone, "Cz", "Pz", 0, 4)["coherence"][3] is None
    for bad in (lambda: eeg.band_maps(gone, 0, 0.1), lambda: eeg.page(gone, [{}] * 200, 0, 1),
                lambda: eeg.coherence(gone, "Cz", "F3", 0, 4), lambda: eeg.overview(gone, "F3", 5),
                lambda: eeg.voltage_maps(gone, 0, 1000, 1), lambda: eeg.page(gone, [], 0, 1e6)):
        with pytest.raises(ValueError):
            bad()


def test_similar_waveforms_are_found(tmp_path):
    """The search finds every copy of a waveform across blocks, but not other shapes or much larger copies."""
    n, r = 700 * 256, 256
    t = np.arange(int(0.3 * r)) / r
    wave = 80 * np.exp(-((t - 0.1) ** 2) / 0.0006) - 40 * np.exp(-((t - 0.2) ** 2) / 0.003)
    rng = np.random.default_rng(3)
    x, y = rng.standard_normal(n) * 2, rng.standard_normal(n) * 2
    copies = [20, 100.5, 299.9, 450, 650]
    for at, size in [*((c, 1) for c in copies), (200, 6), (500, -1)]:
        k = int(at * r)
        x[k:k + len(t)] += size * wave
        y[k:k + len(t)] -= size * wave / 2
    study = head_study(tmp_path, {"F7": x, "T7": y, "SpO2": np.full(n, 97.0)})
    traces = [{"a": "F7"}, {"a": "T7"}, {"a": "gap"}]
    found = eeg.find_similar(study, traces, 20, 0.3)
    assert [round(f["start"], 1) for f in found] == copies
    assert [round(f["start"], 1) for f in eeg.find_similar(study, traces, 20, 0.3, regions=[[440, 460], [5, 5.1]])] == [450]
    with pytest.raises(ValueError):
        eeg.find_similar(study, traces, 20, 60)
    with pytest.raises(ValueError):
        eeg.find_similar(study, [{"a": "gap"}], 20, 0.3)


def test_oximetry_events_use_hysteresis(tmp_path):
    """An event ends only when the saturation has recovered by the hysteresis."""
    spo2 = np.repeat([96, 87, 89, 86, 95, 85], 10 * 16).astype(float)
    study = head_study(tmp_path, {"Cz": np.zeros(len(spo2)), "SpO2": spo2}, 16)
    assert [(e["start"], e["duration"]) for e in eeg.oximetry_events(study, 88, 3)] == [(10, 30), (50, 10)]
    assert eeg.oximetry_events(head_study(tmp_path, {"Cz": np.zeros(99)}), 88, 3) == []


# --- review ------------------------------------------------------------------

def test_intervals():
    """Overlapping regions merge, and removing a part splits a region."""
    assert union([[5, 8], [1, 3], [2, 4], [4, 5]]) == [[1, 8]]
    assert subtract([[0, 10], [20, 30]], [[5, 7], [18, 22], [29, 40]]) == [[0, 5], [7, 10], [22, 29]]


def test_review_changes(recording):
    """Annotations and regions are checked, stored, logged, and undone."""
    r = Review(recording)
    n, total = len(r.data["events"]), recording.seconds
    r.apply({"op": "add", "event": {"kind": "annotation", "text": "Spike", "start": 100, "duration": 2, "channels": ["F7"]}})
    new = next(e for e in r.data["events"] if e["text"] == "Spike")
    r.apply({"op": "update", "id": new["id"], "event": {"start": 110}})
    assert next(e for e in Review(recording).data["events"] if e["id"] == new["id"])["start"] == 110
    r.apply({"op": "keep", "start": 10, "end": 50})
    r.apply({"op": "delete_region", "start": 40, "end": 60})
    assert (r.data["kept"], r.data["deleted"]) == ([[10, 40]], [[40, 60]])
    r.apply({"op": "invert"})
    assert r.data["kept"] == [[0, 10], [60, total]]
    r.apply({"op": "undo"})
    r.apply({"op": "delete_rest"})
    assert r.data["deleted"] == [[0, 10], [40, total]]
    r.apply({"op": "clear_region", "start": 0, "end": 5})
    assert r.data["deleted"][0] == [5, 10]
    r.apply({"op": "clear_all"})
    assert not r.data["kept"] and not r.data["deleted"]
    r.apply({"op": "auto_keep", "every": 300, "length": 10, "before": 5, "after": 5, "kinds": ["annotation"]})
    assert [0, 10] in r.data["kept"] and any(a <= 105 and b >= 115 for a, b in r.data["kept"])
    r.apply({"op": "remove", "ids": [new["id"]]})
    assert len(r.data["events"]) == n
    r.apply({"op": "analysis", "source": "Similar", "found": [{"start": 1, "duration": 1, "text": "x"}]})
    r.apply({"op": "analysis", "source": "Similar", "found": [{"start": 2, "duration": 1, "text": "x"}]})
    assert [e["start"] for e in r.data["events"] if e["kind"] == "analysis"] == [2]
    r.apply({"op": "texts", "texts": {"impression": "Normal"}})
    before = json.dumps(r.data)
    for bad in ({"op": "nonsense"}, {"op": "add", "event": {"kind": "annotation", "text": "", "start": 1}},
                {"op": "add", "event": {"kind": "no", "text": "a", "start": 1}}, {"op": "update", "id": 999, "event": {}},
                {"op": "add", "event": {"kind": "annotation", "text": "a", "start": 1e9}}, {"op": "keep", "start": 5, "end": 5}):
        with pytest.raises(ValueError):
            r.apply(bad)
    assert json.dumps(r.data) == before and "Spike" in (recording.path / "audit.jsonl").read_text()
    for _ in range(60):
        r.apply({"op": "undo"})


def test_notes_of_an_imported_file_become_annotations(tmp_path):
    """The first review of an imported study starts with the notes of the file."""
    study = head_study(tmp_path, {"Cz": np.zeros(2560)})
    Scoring(study, "Imported").apply({"op": "replace", "stages": [], "events": [
        {"type": "note", "start": 3, "duration": 1, "text": "Eyes open"}, {"type": "arousal", "start": 5, "duration": 3}]})
    assert [(e["text"], e["start"]) for e in Review(study).data["events"]] == [("Eyes open", 3)]


def test_settings(tmp_path):
    """Own montages, quick texts, and sequences are kept; built-in montages cannot be replaced."""
    c = load_config(tmp_path)
    assert c["quick"] and c["categories"]
    c["montages"]["Mine"] = [{"a": "Cz", "b": "AVG", "label": "Cz"}]
    c["sequences"]["Routine"] = [{"montage": "Mine", "seconds": 60}]
    save_config(tmp_path, c)
    assert load_config(tmp_path)["montages"]["Mine"][0]["a"] == "Cz"
    for bad in ({"montages": {"Average reference": []}}, {"montages": {"x": [{"b": "Cz"}]}}, {"quick": "no"}, {"what": 1}):
        with pytest.raises(ValueError):
            save_config(tmp_path, bad)


def test_report(recording, tmp_path):
    """The report holds texts, annotations, and figures; text cannot add markup, unknown codes stay visible."""
    r = Review(recording)
    r.apply({"op": "texts", "texts": {"impression": "<b>Fine</b>"}})
    r.figure("Page <1>", PNG, 12)
    page = render(r)
    assert "&lt;b&gt;Fine" in page and "data:image/png;base64," + base64.b64encode(PNG).decode() in page
    assert "Page &lt;1&gt;" in page and "Eyes closed" in page
    assert render(r, "{{impression}} {{wrong}} {{name}}") == "&lt;b&gt;Fine&lt;/b&gt; {{wrong}} Simulated EEG"
    with pytest.raises(ValueError):
        r.figure("no picture", b"GIF", 0)
    r.apply({"op": "remove_figure", "id": r.data["figures"][0]["id"]})
    assert "data:image" not in render(r)


# --- the program -------------------------------------------------------------

def test_program(tmp_path):
    """The page can load, review, analyse, and export an EEG over HTTP."""
    app = App(tmp_path)
    web = make_server(app, 0)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    c = http.client.HTTPConnection("127.0.0.1", web.server_address[1], timeout=60)

    def ask(path, data=None, ok=200):
        """Send a request."""
        c.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data), {"X-Studio": "1"})
        r = c.getresponse()
        body = r.read()
        assert r.status == ok, body
        return json.loads(body) if r.getheader("Content-Type") == "application/json" else body

    try:
        assert b"Brainbox EEG" in ask("/eeg.html") and b"use strict" in ask("/eeg.js")
        assert "Average reference" in ask("/api/eeg/config")["builtin"]
        assert ask("/api/eeg/config", {"derived": {"mix": {"Cz": 1}}})["derived"] == {"mix": {"Cz": 1}}
        sid = ask("/api/demo", {"kind": "eeg"})["id"]
        base = f"/api/studies/{sid}/eeg"
        page = ask(base + "/page", {"traces": [{"a": "O1", "b": "mix"}, {"a": "O1", "b": "AVG"}], "start": 0, "seconds": 10})
        assert len(np.frombuffer(base64.b64decode(page["traces"][1]), "<f4")) == 2560 == page["rate"] * 10
        assert ask(base + "/page", {"traces": [{"a": "O1"}], "start": 0, "seconds": 300})["rate"] < 256
        raw = ask(base + "/page", {"traces": [{"a": "O1"}], "start": 0, "seconds": 60, "full": True})
        assert raw["rate"] == 256 and raw["available"] == eeg_demo.SECONDS
        assert ask(base)["events"]
        assert ask(base, {"op": "keep", "start": 30, "end": 40})["kept"] == [[30, 40]]
        ask(base, {"op": "add", "event": {"kind": "annotation", "text": "Secret", "start": 32}})
        for path in ("bands?start=60&seconds=4", "maps?start=60&count=4&interval=0.1", "overview?channel=O1&columns=50",
                     "coherence?a=O1&b=O2&start=60&seconds=8"):
            assert ask(f"{base}/{path}")
        assert ask(base + "/spectrum", {"traces": [{"a": "O1"}], "start": 60, "seconds": 8})["peak"]
        found = ask(base + "/similar", {"traces": [{"a": "F7", "b": "T7"}], "start": eeg_demo.SPIKES[0] - .1, "seconds": .3})
        assert any(e["kind"] == "analysis" for e in found["events"])
        assert ask(base + "/oximetry", {"below": 90, "hysteresis": 2, "kept_only": True})
        assert ask(base + "/similar", {"traces": [{"a": "F7"}], "start": 60, "seconds": .3, "kept_only": True})
        assert ask(base + "/figure", {"name": "Map", "start": 3, "png": base64.b64encode(PNG).decode()})["figures"]
        assert ask(base + "/log")[-1]["who"] == "EEG review"
        ask(base + "/nothing", ok=404)
        ask(base + "/nothing", {}, 404)
        assert b"Secret" in ask(f"/files/{sid}/eeg/report.html")
        (tmp_path / "eeg_report_template.html").write_text("Own {{name}}", encoding="utf-8")
        assert ask(f"/files/{sid}/eeg/report.html") == b"Own Simulated EEG"
        assert b"Secret" in ask(f"/files/{sid}/eeg/annotations.csv")
        whole = ask(f"/files/{sid}/eeg/study.edf")
        assert b"Secret" in whole
        hidden = zipfile.ZipFile(io.BytesIO(ask(f"/files/{sid}/eeg/kept.zip?anonymous=1")))
        part = hidden.read(hidden.namelist()[0])
        assert b"Secret" not in part and b"Simulated" not in part and sid not in hidden.namelist()[0]
        assert import_edf(tmp_path / "back", part).seconds == 10
        ask(base, {"op": "clear_all"})
        ask(f"/files/{sid}/eeg/kept.zip", ok=400)
        ask(f"/files/{sid}/eeg/other", ok=404)
    finally:
        c.close()
        web.shutdown()
        web.server_close()


def test_empty_study_has_no_log(tmp_path):
    """A new study has an empty log and an empty review."""
    study = head_study(tmp_path, {"Cz": np.zeros(256)})
    assert eeg_review.read_log(study) == [] and Review(study).data["events"] == []
