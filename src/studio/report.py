"""Reports: a page with codes such as ``{{ahi}}``, which a laboratory can replace by its own."""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
import re
from typing import Any

from .scoring import EVENT_TYPES, RULES, Scoring, statistics
from .study import EPOCH_S

TEMPLATE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Sleep study {{patient.name}}</title>
<style>body{font:14px/1.45 "Segoe UI",sans-serif;color:#111;max-width:900px;margin:24px auto;padding:0 20px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:22px 0 6px;border-bottom:1px solid #bbb}
table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:3px 10px 3px 0;vertical-align:top}
.warn{background:#fff4d6;padding:8px 12px;border-radius:6px}svg{width:100%}@media print{body{margin:0}}</style></head><body>
<h1>Sleep study report</h1><p>{{patient.name}} &middot; ID {{patient.id}} &middot; born {{patient.born}} &middot; {{patient.sex}}<br>
Recorded {{start}} &middot; scored by {{scorer}} &middot; printed {{printed}}</p>{{warning}}
<h2>Sleep</h2>{{graph}}<table>
<tr><td>Time in bed</td><td>{{sleep.tib_min}} min</td><td>Total sleep time</td><td>{{sleep.tst_min}} min</td></tr>
<tr><td>Sleep efficiency</td><td>{{sleep.sleep_efficiency_pct}} %</td><td>Sleep latency</td><td>{{sleep.sleep_latency_min}} min</td></tr>
<tr><td>REM latency</td><td>{{sleep.rem_latency_min}} min</td><td>Wake after sleep onset</td><td>{{sleep.waso_min}} min</td></tr>
<tr><td>N1 / N2</td><td>{{sleep.stage_minutes.N1}} / {{sleep.stage_minutes.N2}} min</td><td>N3 / REM</td><td>{{sleep.stage_minutes.N3}} / {{sleep.stage_minutes.R}} min</td></tr></table>
<h2>Breathing</h2><p>Hypopnea rule: {{rule_text}}</p><table>
<tr><td>AHI</td><td><b>{{ahi}}</b> /h</td><td>RDI (with RERAs)</td><td>{{rdi}} /h</td></tr>
<tr><td>AHI in REM / NREM</td><td>{{ahi_rem}} / {{ahi_nrem}} /h</td><td>AHI supine (REM / NREM)</td><td>{{ahi_supine}} ({{ahi_supine_rem}} / {{ahi_supine_nrem}}) /h</td></tr>
<tr><td>Obstructive / central / mixed apneas</td><td>{{counts.obstructive}} / {{counts.central}} / {{counts.mixed}}</td><td>Hypopneas counted / scored</td><td>{{counts.hypopnea_counted}} / {{counts.hypopnea}}</td></tr>
<tr><td>Longest event</td><td>{{longest_event_s}} s</td><td>Hypoxic burden (simplified)</td><td>{{oxygen.hypoxic_burden}} % min/h</td></tr></table>
<h2>Oxygen</h2><table>
<tr><td>Mean / lowest SpO2</td><td>{{oxygen.mean}} / {{oxygen.low}} %</td><td>Time below 90 / 88 %</td><td>{{oxygen.below_90_min}} / {{oxygen.below_88_min}} min</td></tr>
<tr><td>ODI 3 %</td><td>{{odi3}} /h</td><td>ODI 4 %</td><td>{{odi4}} /h</td></tr></table>
<h2>Arousals and movements</h2><table><tr><td>Arousal index</td><td>{{arousal_index}} /h</td><td>Limb movement / PLM index</td><td>{{limb_index}} / {{plm_index}} /h</td></tr></table>
{{titration}}<h2>Observations</h2>{{notes}}
<p class="warn">Made with Brainbox Studio, which is not a medical device. Not for diagnosis or treatment decisions.</p></body></html>"""


def codes(scoring: Scoring, rule: str) -> dict[str, str]:
    """Return every report code with its value as HTML."""
    study, stats = scoring.study, statistics(scoring, rule)
    out: dict[str, str] = {}

    def flatten(prefix: str, value: Any) -> None:
        """Give nested values dotted names."""
        if isinstance(value, dict):
            for k, v in value.items():
                flatten(f"{prefix}.{k}" if prefix else k, v)
        elif isinstance(value, float):
            out[prefix] = f"{value:.1f}"
        elif not isinstance(value, list):
            out[prefix] = "&ndash;" if value is None or value == "" else html.escape(str(value))

    flatten("", stats)
    flatten("patient", {k: study.info["patient"].get(k, "") for k in ("name", "id", "born", "sex", "notes")})
    out.update(start=f"{study.start:%Y-%m-%d %H:%M}", printed=f"{dt.datetime.now():%Y-%m-%d %H:%M}",
               scorer=html.escape(scoring.scorer), graph=hypnogram_svg(scoring.hypnogram()))
    warnings = []
    if stats["unscored"]:
        warnings.append(f"{stats['unscored']} epochs between lights off and lights on have no sleep stage.")
    if any(e.get("auto") for e in scoring.data["events"]) or scoring.scorer == "Auto":
        warnings.append("Contains automatic draft scoring that needs to be checked by a person.")
    out["warning"] = f'<p class="warn">{" ".join(warnings)}</p>' if warnings else ""
    rows = "".join(f"<tr><td>{html.escape(str(t['pressure']))}</td><td>{t['sleep_min']:.1f}</td><td>{t['rem_min']:.1f}"
                   f"</td><td>{'&ndash;' if t['ahi'] is None else format(t['ahi'], '.1f')}</td></tr>"
                   for t in stats["titration"])
    out["titration"] = ("<h2>Treatment pressure</h2><table><tr><th>cmH2O</th><th>Sleep, min</th><th>REM, min</th>"
                        f"<th>AHI</th></tr>{rows}</table>") if rows else ""
    notes = [e for e in scoring.data["events"] if EVENT_TYPES[e["type"]][1] == "note"]
    out["notes"] = "<table>" + "".join(
        f"<tr><td>{study.start + dt.timedelta(seconds=e['start']):%H:%M:%S}</td><td>{html.escape(describe(e))}</td></tr>"
        for e in notes) + "</table>" if notes else "<p>None</p>"
    return out


def describe(e: dict[str, Any]) -> str:
    """One line for a note or observation."""
    parts = [f"{k} {e[k]}" for k in ("position", "pressure", "snoring") if e.get(k) not in (None, "")]
    return ": ".join(filter(None, [EVENT_TYPES[e["type"]][0], ", ".join(parts + [e["text"]] if e.get("text") else parts)]))


def render(scoring: Scoring, rule: str = "aasm", template: str = TEMPLATE) -> str:
    """Fill in a template; unknown codes stay visible, so that typing mistakes are noticed."""
    values = codes(scoring, rule)
    return re.sub(r"\{\{([\w.]+)\}\}", lambda m: values.get(m[1], m[0]), template)


def hypnogram_svg(stages: list[str]) -> str:
    """Draw the hypnogram."""
    levels, width = ("W", "R", "N1", "N2", "N3"), 860
    n = max(1, len(stages))
    path, pen = "", False
    for i, s in enumerate(stages):
        if s == "U":
            pen = False
            continue
        y = 12 + levels.index(s) * 22
        path += f"{'L' if pen else 'M'}{30 + i * width / n:.1f} {y}H{30 + (i + 1) * width / n:.1f}"
        pen = True
    labels = "".join(f'<text x="0" y="{16 + i * 22}" font-size="12">{s}</text>' for i, s in enumerate(levels))
    hours = "".join(f'<text x="{30 + h * 120 * width / n:.0f}" y="122" font-size="11" text-anchor="middle">{h} h</text>'
                    for h in range(n // 120 + 1))
    return (f'<svg viewBox="0 0 910 126" role="img" aria-label="Hypnogram">{labels}{hours}'
            f'<path d="{path}" fill="none" stroke="#2a78d6" stroke-width="1.5"/></svg>')


def events_csv(scoring: Scoring) -> str:
    """List stages and events for a spreadsheet; texts cannot start a formula."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["start_s", "clock", "duration_s", "type", "spo2_drop", "text"])
    rows = [(i * EPOCH_S, EPOCH_S, f"Stage {s}", "", "") for i, s in enumerate(scoring.hypnogram()) if s != "U"]
    rows += [(e["start"], e["duration"], EVENT_TYPES[e["type"]][0], e.get("drop", ""), describe(e)
              if EVENT_TYPES[e["type"]][1] == "note" else str(e.get("text", ""))) for e in scoring.data["events"]]
    for start, duration, kind, drop, text in sorted(rows, key=lambda row: row[0]):
        clock = scoring.study.start + dt.timedelta(seconds=start)
        w.writerow([start, f"{clock:%H:%M:%S}", duration, kind, drop, "'" + text if text[:1] in "=+-@" and text else text])
    return out.getvalue()


__all__ = ["RULES", "TEMPLATE", "codes", "describe", "events_csv", "hypnogram_svg", "render"]
