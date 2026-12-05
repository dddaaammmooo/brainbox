"""Vendor-agnostic PSG recording persistence (NPZ + JSON) and report export."""

from __future__ import annotations

import csv
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from acquisition.types import ChannelConfig
from .dsp import PSGAnalysisReport


def save_recording(
    output_prefix: str | Path,
    channel_arrays: dict[int, NDArray[np.float64]],
    configs: list[ChannelConfig],
    metadata: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Save captured channel signals to ``<prefix>.npz`` and metadata to ``<prefix>.json``."""
    prefix = Path(output_prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    npz_path = prefix.with_suffix(".npz")
    meta_path = prefix.with_suffix(".json")

    by_id = {c.channel_id: c for c in configs}
    named_arrays = {
        f"ch_{cid}_{by_id[cid].name.replace(' ', '_')}": arr.astype(np.float32)
        for cid, arr in channel_arrays.items()
        if cid in by_id
    }
    np.savez_compressed(npz_path, **named_arrays)

    meta = {
        "format": "brainbox-psg-recording-v1",
        "channels": [
            {
                "channel_id": c.channel_id,
                "name": c.name,
                "sample_rate": c.sample_rate,
                "input_range": c.input_range,
                "hp_filter": c.hp_filter,
                "lp_filter": c.lp_filter,
                "notch_hz": c.notch_hz,
            }
            for c in configs
            if c.enabled and c.channel_id in channel_arrays
        ],
        **(metadata or {}),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return npz_path, meta_path


def export_report_json(report: PSGAnalysisReport, path: str | Path) -> Path:
    """Write a PSGAnalysisReport to JSON."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    return out


def export_epochs_csv(report: PSGAnalysisReport, path: str | Path) -> Path:
    """Write per-epoch PSG summary metrics to CSV."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "epoch_index",
        "start_s",
        "duration_s",
        "dominant_band",
        "delta",
        "theta",
        "alpha",
        "sigma",
        "beta",
        "mean_spo2",
        "min_spo2",
        "mean_pulse_bpm",
        "body_position",
    ]
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for ep in report.epochs:
            writer.writerow(
                {
                    "epoch_index": ep.epoch_index,
                    "start_s": f"{ep.start_s:.1f}",
                    "duration_s": f"{ep.duration_s:.1f}",
                    "dominant_band": ep.dominant_band,
                    "delta": f"{ep.eeg_bands.get('delta', 0.0):.4f}",
                    "theta": f"{ep.eeg_bands.get('theta', 0.0):.4f}",
                    "alpha": f"{ep.eeg_bands.get('alpha', 0.0):.4f}",
                    "sigma": f"{ep.eeg_bands.get('sigma', 0.0):.4f}",
                    "beta": f"{ep.eeg_bands.get('beta', 0.0):.4f}",
                    "mean_spo2": "" if ep.mean_spo2 is None else f"{ep.mean_spo2:.2f}",
                    "min_spo2": "" if ep.min_spo2 is None else f"{ep.min_spo2:.2f}",
                    "mean_pulse_bpm": "" if ep.mean_pulse_bpm is None else f"{ep.mean_pulse_bpm:.1f}",
                    "body_position": ep.body_position or "",
                }
            )
    return out
