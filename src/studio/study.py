"""Studies on disk: one folder with a description, one file of samples, and the scorings.

``signals.f32`` holds little-endian float32 rows, one value per channel and sample, and only ever grows, so
a crash loses at most the last block. Missing samples are stored as NaN and keep the time axis correct.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

EPOCH_S = 30


def write_json(path: Path, data: Any) -> None:
    """Replace a JSON file in one step, so that a crash cannot leave half a file."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def clean(name: str, x: np.ndarray) -> np.ndarray:
    """Turn the oximeter's "no reading" codes into NaN.

    A Grael without a finger in the probe sends SpO2 32512 (127 * 256) and pulse 511. SpO2 above 127 is
    therefore read as 1/256 %; that scale has not been confirmed with a real reading yet.
    """
    if name == "SpO2":
        x = np.where(x > 127, x / 256, x)
        return np.where((x >= 30) & (x <= 100), x, np.nan)
    if name == "Pulse":
        return np.where((x >= 20) & (x <= 300), x, np.nan)
    return x


class Study:
    """One study folder."""

    def __init__(self, path: Path) -> None:
        """Open an existing study."""
        self.path = Path(path)
        self.id = self.path.name
        self.lock = threading.RLock()
        self.info: dict[str, Any] = json.loads((self.path / "study.json").read_text(encoding="utf-8"))
        self.names: list[str] = [c["name"] for c in self.info["channels"]]
        self.rate: int = self.info["rate"]
        self._file = self.path / "signals.f32"

    @classmethod
    def create(cls, root: Path, patient: dict[str, str], channels: Sequence[dict[str, str]], rate: int,
               start: dt.datetime | None = None) -> Study:
        """Make a new, empty study folder below ``root``."""
        start = start or dt.datetime.now()
        label = re.sub(r"[^A-Za-z0-9]+", "-", patient.get("id") or patient.get("name") or "study").strip("-")
        base = f"{start:%Y%m%d-%H%M%S}-{label or 'study'}"
        path, n = Path(root) / base, 1
        while path.exists():
            n += 1
            path = Path(root) / f"{base}-{n}"
        (path / "scorings").mkdir(parents=True)
        (path / "signals.f32").touch()
        write_json(path / "study.json", {
            "format": "brainbox-study-v1", "patient": patient, "start": start.isoformat(timespec="milliseconds"),
            "rate": rate, "channels": list(channels), "impedance": {},
        })
        return cls(path)

    @property
    def start(self) -> dt.datetime:
        """Time of the first sample."""
        return dt.datetime.fromisoformat(self.info["start"])

    @property
    def samples(self) -> int:
        """Number of complete rows recorded so far."""
        return self._file.stat().st_size // (4 * len(self.names))

    @property
    def seconds(self) -> float:
        """Length of the recording."""
        return self.samples / self.rate

    @property
    def epochs(self) -> int:
        """Number of complete 30 s epochs."""
        return int(self.seconds // EPOCH_S)

    def save_info(self) -> None:
        """Write the description after a change to :attr:`info`."""
        with self.lock:
            write_json(self.path / "study.json", self.info)

    def append(self, rows: np.ndarray) -> None:
        """Add rows of samples at the end."""
        with self._file.open("ab") as f:
            f.write(np.asarray(rows, dtype="<f4").tobytes())

    def read(self, names: Iterable[str], start: int = 0, stop: int | None = None, step: int = 1) -> np.ndarray:
        """Return samples by channels; rows outside the recording are NaN."""
        names = list(names)
        columns = [self.names.index(n) for n in names]
        total = self.samples
        stop = total if stop is None else stop
        out = np.full((max(0, -(-(stop - start) // step)), len(names)), np.nan)
        first = max(0, -(start // step)) if start < 0 else 0
        a, b = start + first * step, min(stop, total)
        if b > a:
            data = np.memmap(self._file, "<f4", "r", shape=(total, len(self.names)))
            for i, c in enumerate(columns):
                x = np.array(data[a:b:step, c], dtype=float)
                out[first:first + len(x), i] = clean(names[i], x)
        return out

    def cut(self, root: Path, start: int, stop: int) -> Study:
        """Copy the seconds from ``start`` to ``stop`` into a new study below ``root``."""
        part = Study.create(root, self.info["patient"], self.info["channels"], self.rate,
                            self.start + dt.timedelta(seconds=start))
        for a in range(start, stop, 600):
            part.append(self.read(self.names, a * self.rate, min(stop, a + 600) * self.rate))
        return part

    def audit(self, who: str, what: dict[str, Any]) -> None:
        """Append one line to the log of changes."""
        entry = {"time": dt.datetime.now().isoformat(timespec="seconds"), "who": who, **what}
        with self.lock, (self.path / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def list_studies(root: Path) -> list[Study]:
    """Return every readable study below ``root``, newest first."""
    found = [Study(p.parent) for p in Path(root).glob("*/study.json")]
    return sorted(found, key=lambda s: s.info["start"], reverse=True)
