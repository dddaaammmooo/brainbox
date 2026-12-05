"""Self-contained HTML PSG summary report with inline SVG hypnogram."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from .dsp import PSGAnalysisReport

_STAGE_Y = {"W": 20, "R": 45, "N1": 70, "N2": 95, "N3": 120, "U": 140}


def _svg_hypnogram(hypnogram: list[str], width: int = 720, height: int = 155) -> str:
    """Render a step-line SVG hypnogram from a sequence of 30s stage labels."""
    if not hypnogram:
        return "<p><em>No hypnogram epochs available.</em></p>"
    pad_l, pad_r = 36, 12
    plot_w = width - pad_l - pad_r
    step = plot_w / max(1, len(hypnogram))

    pts: list[str] = []
    for i, st in enumerate(hypnogram):
        x0 = pad_l + i * step
        x1 = pad_l + (i + 1) * step
        y = _STAGE_Y.get(st, 140)
        pts.append(f"{x0:.1f},{y}")
        pts.append(f"{x1:.1f},{y}")

    labels = "".join(
        f'<text x="4" y="{y + 4}" font-size="11" fill="#475569">{lbl}</text>'
        f'<line x1="{pad_l}" y1="{y}" x2="{width - pad_r}" y2="{y}" stroke="#e2e8f0" stroke-width="1"/>'
        for lbl, y in (("W", 20), ("R", 45), ("N1", 70), ("N2", 95), ("N3", 120))
    )
    poly = f'<polyline fill="none" stroke="#2563eb" stroke-width="2" points="{" ".join(pts)}"/>'
    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        f'style="background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px">'
        f"{labels}{poly}</svg>"
    )


def export_report_html(
    report: PSGAnalysisReport,
    path: str | Path,
    metadata: dict[str, Any] | None = None,
) -> Path:
    """Render a self-contained clinical-style HTML PSG report."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = metadata or {}
    esc = html.escape

    sleep = report.sleep_stats
    cardiac = report.cardiac
    hyp_svg = _svg_hypnogram(sleep.hypnogram if sleep else [])

    epoch_rows = "\n".join(
        f"<tr><td>{ep.epoch_index}</td><td>{ep.start_s:.0f}s</td>"
        f"<td>{esc(sleep.hypnogram[ep.epoch_index] if sleep and ep.epoch_index < len(sleep.hypnogram) else 'U')}</td>"
        f"<td>{esc(ep.dominant_band)}</td>"
        f"<td>{ep.eeg_bands.get('delta', 0)*100:.1f}%</td>"
        f"<td>{ep.eeg_bands.get('alpha', 0)*100:.1f}%</td>"
        f"<td>{ep.eeg_bands.get('sigma', 0)*100:.1f}%</td>"
        f"<td>{'-' if ep.mean_spo2 is None else f'{ep.mean_spo2:.1f}%'}</td>"
        f"<td>{'-' if ep.mean_pulse_bpm is None else f'{ep.mean_pulse_bpm:.1f}'}</td>"
        f"<td>{esc(ep.body_position or '-')}</td></tr>"
        for ep in report.epochs
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Brainbox PSG Study Report</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 24px auto; max-width: 960px; color: #0f172a; line-height: 1.45; }}
  h1, h2 {{ margin-bottom: 8px; }}
  .meta {{ color: #475569; font-size: 0.9rem; margin-bottom: 18px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin: 16px 0; }}
  .card {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 12px; }}
  .card h3 {{ margin: 0 0 6px 0; font-size: 0.95rem; color: #334155; }}
  .val {{ font-size: 1.35rem; font-weight: 700; color: #0f172a; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 0.88rem; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 6px 8px; text-align: left; }}
  th {{ background: #f1f5f9; }}
  .note {{ font-size: 0.82rem; color: #64748b; margin-top: 20px; }}
</style>
</head>
<body>
  <h1>Brainbox — Polysomnography (PSG) Analysis Report</h1>
  <div class="meta">
    Device: <strong>{esc(str(meta.get("vendor", "Unknown")))} {esc(str(meta.get("model", "")))}</strong>
    ({esc(str(meta.get("driver", "N/A")))}) &bull; Duration: <strong>{report.duration_s:.1f} s</strong> ({report.epoch_count} epochs)
  </div>

  <div class="grid">
    <div class="card"><h3>Respiratory (AHI)</h3><div class="val">{report.estimated_ahi:.1f} /hr</div><div>{len(report.respiratory_events)} events</div></div>
    <div class="card"><h3>Oximetry (ODI 3% / 4%)</h3><div class="val">{report.estimated_odi:.1f} / {report.estimated_odi_4pct:.1f} /hr</div><div>Mean {report.mean_spo2 or 0:.1f}% &bull; Min {report.min_spo2 or 0:.1f}% &bull; T90 {report.pct_time_spo2_below_90 or 0:.1f}%</div></div>
    <div class="card"><h3>Cortical Arousals</h3><div class="val">{report.arousal_index:.1f} /hr</div><div>{len(report.arousals)} candidate arousals</div></div>
    <div class="card"><h3>Limb Movements (PLMI)</h3><div class="val">{report.plm_index:.1f} /hr</div><div>{sum(1 for m in report.limb_movements if m.is_plm)} PLM / {len(report.limb_movements)} total LM</div></div>
    <div class="card"><h3>Cardiac</h3><div class="val">{(cardiac.mean_hr_bpm if cardiac and cardiac.mean_hr_bpm else report.mean_pulse_bpm) or 0:.1f} bpm</div><div>HRV RMSSD: {'-' if not cardiac or cardiac.rmssd_ms is None else f'{cardiac.rmssd_ms:.1f} ms'} &bull; Events: {len(cardiac.events) if cardiac else 0}</div></div>
    <div class="card"><h3>Sleep Efficiency</h3><div class="val">{sleep.sleep_efficiency_pct if sleep else 0:.1f}%</div><div>TST {sleep.tst_min if sleep else 0:.1f}m / TIB {sleep.tib_min if sleep else 0:.1f}m</div></div>
  </div>

  <h2>Assistive Hypnogram</h2>
  {hyp_svg}

  <h2>30-Second Epoch Breakdown</h2>
  <table>
    <thead><tr><th>Epoch</th><th>Start</th><th>Stage</th><th>Dominant</th><th>Delta</th><th>Alpha</th><th>Sigma</th><th>SpO2</th><th>Pulse</th><th>Position</th></tr></thead>
    <tbody>
      {epoch_rows}
    </tbody>
  </table>

  <p class="note">Automated assistive metrics generated by <code>Brainbox</code> for engineering/research review; not a certified clinical diagnosis.</p>
</body>
</html>
"""
    out.write_text(doc, encoding="utf-8")
    return out
