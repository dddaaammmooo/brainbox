"""Pure-Python standard EDF (European Data Format) writer for PSG recordings."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Mapping

import numpy as np
from numpy.typing import NDArray

from acquisition.types import ChannelConfig


def _pad(text: str, width: int) -> bytes:
    """Encode ``text`` as fixed-width space-padded ASCII bytes for EDF headers."""
    return text.encode("ascii", errors="replace")[:width].ljust(width, b" ")


def _fmt_num(value: float, width: int = 8) -> bytes:
    """Format a floating-point number to fit within an EDF fixed-width field."""
    s = f"{value:.6g}"
    if len(s) > width:
        s = f"{value:.2e}"
    return _pad(s, width)


def write_edf(
    path: str | Path,
    signals: Mapping[int, NDArray[np.float64]],
    configs: list[ChannelConfig],
    *,
    patient_id: str = "X X X X",
    recording_id: str = "Startdate X X X brainbox-psg",
    start_time: dt.datetime | None = None,
    record_duration_s: float = 1.0,
) -> Path:
    """Write multi-channel signals to a standard 16-bit EDF file.

    Readable by EDFbrowser, MNE-Python (``mne.io.read_raw_edf``), and clinical viewers.
    """
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    active = [c for c in configs if c.enabled and c.channel_id in signals and c.sample_rate > 0]
    if not active:
        raise ValueError("No active channels with signal data to write to EDF")

    ns = len(active)
    when = start_time or dt.datetime.now()

    samples_per_rec = [max(1, int(round(c.sample_rate * record_duration_s))) for c in active]
    n_records = min(len(signals[c.channel_id]) // spr for c, spr in zip(active, samples_per_rec))
    if n_records <= 0:
        raise ValueError("Recording is shorter than one EDF data record")

    phys_mins: list[float] = []
    phys_maxs: list[float] = []
    dig_min, dig_max = -32768, 32767

    for c in active:
        arr = np.asarray(signals[c.channel_id], dtype=np.float64)
        pmin = float(np.nanmin(arr))
        pmax = float(np.nanmax(arr))
        if pmax - pmin < 1e-12:
            pmin -= 1.0
            pmax += 1.0
        phys_mins.append(pmin)
        phys_maxs.append(pmax)

    header_bytes = 256 + ns * 256
    hdr = bytearray()
    hdr += _pad("0", 8)                                    # version
    hdr += _pad(patient_id, 80)                            # local patient id
    hdr += _pad(recording_id, 80)                          # local recording id
    hdr += _pad(when.strftime("%d.%m.%y"), 8)              # startdate
    hdr += _pad(when.strftime("%H.%M.%S"), 8)              # starttime
    hdr += _pad(str(header_bytes), 8)                      # header byte count
    hdr += _pad("", 44)                                    # reserved
    hdr += _pad(str(n_records), 8)                         # number of data records
    hdr += _fmt_num(record_duration_s, 8)                  # duration of a data record (s)
    hdr += _pad(str(ns), 4)                                # number of signals

    # Per-signal header fields (EDF stores each field contiguously across all ns signals)
    for c in active:
        hdr += _pad(c.name, 16)                            # label
    for _ in active:
        hdr += _pad("", 80)                                # transducer type
    for _ in active:
        hdr += _pad("uV", 8)                               # physical dimension
    for pmin in phys_mins:
        hdr += _fmt_num(pmin, 8)                           # physical minimum
    for pmax in phys_maxs:
        hdr += _fmt_num(pmax, 8)                           # physical maximum
    for _ in active:
        hdr += _pad(str(dig_min), 8)                       # digital minimum
    for _ in active:
        hdr += _pad(str(dig_max), 8)                       # digital maximum
    for c in active:
        filt = f"HP:{c.hp_filter:g}Hz LP:{c.lp_filter or 0:g}Hz"
        hdr += _pad(filt, 80)                              # prefiltering
    for spr in samples_per_rec:
        hdr += _pad(str(spr), 8)                           # nr of samples per record
    for _ in active:
        hdr += _pad("", 32)                                # reserved

    assert len(hdr) == header_bytes

    with out.open("wb") as fh:
        fh.write(hdr)
        for rec in range(n_records):
            for idx, c in enumerate(active):
                spr = samples_per_rec[idx]
                seg = np.nan_to_num(
                    np.asarray(signals[c.channel_id][rec * spr : (rec + 1) * spr], dtype=np.float64)
                )
                pmin, pmax = phys_mins[idx], phys_maxs[idx]
                scaled = (seg - pmin) / (pmax - pmin) * (dig_max - dig_min) + dig_min
                fh.write(np.clip(np.round(scaled), dig_min, dig_max).astype("<i2").tobytes())

    return out
