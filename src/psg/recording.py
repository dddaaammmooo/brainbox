"""Storage of recordings as NPZ files with a JSON description."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from acquisition.types import ChannelConfig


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
