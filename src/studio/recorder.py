"""Recording from a Compumedics Grael into a study."""

from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np

from acquisition.compumedics.grael import GraelDevice
from acquisition.compumedics.grael.constants import CHANNELS, CONTROL_PORT, STREAM_PORT

from psg.dsp import compute_impedance_fft

from .study import Study

log = logging.getLogger(__name__)
RATE = 256
BLOCK = 16
CHECK_S = 8.0  # the test tone ends when nobody has asked for the state of the leads for this long
SETTLE_S = 2.0  # after the tone, until the signals are clean again
TONE_HZ = 16


class Recorder(threading.Thread):
    """Writes the stream of one amplifier to a study until :meth:`stop`; reconnects after errors.

    Lost samples and the time without a connection are filled with NaN, so later samples keep their time.
    """

    def __init__(self, root: Path, patient: dict[str, str], address: str, device_id: int,
                 spares: bool = False, control_port: int = CONTROL_PORT, stream_port: int = STREAM_PORT,
                 retry_s: float = 2.0, rate: int = RATE) -> None:
        """Create the study; :meth:`start` begins to record."""
        super().__init__(daemon=True)
        self._target = (address, device_id, control_port, stream_port)
        self._retry_s = retry_s
        self.rate = rate
        self._ids = [c.id for c in CHANNELS if spares or not c.name.startswith("Channel ")]
        self.study = Study.create(root, patient, [
            {"name": CHANNELS[i].name, "unit": CHANNELS[i].unit, "kind": CHANNELS[i].kind} for i in self._ids
        ], rate)
        self.state = "Connecting"
        self.lost = 0
        self._begun: float | None = None
        self._halt = threading.Event()
        self._leads = [k for k, i in enumerate(self._ids) if CHANNELS[i].kind in ("eeg", "bipolar")]
        self._check_until = 0.0
        self._muted = 0
        self.checking = False
        self.ohms: dict[str, float] = {}
        self.spo2: bool | None = None

    def check(self, on: bool) -> dict[str, Any]:
        """Keep the lead check going, or end it, and return the latest state of the leads."""
        fresh = on and time.monotonic() >= self._check_until
        if fresh:
            self.ohms, self.spo2 = {}, None
        self._check_until = time.monotonic() + CHECK_S if on else 0.0
        return {"on": on, "ohms": self.ohms, "spo2": self.spo2}

    def _tone(self, device: GraelDevice, on: bool) -> None:
        """Switch the test tone; what the leads record meanwhile is stored as missing."""
        self.checking = True  # until the amplifier has confirmed that the tone is off
        self._muted = int(SETTLE_S * self.rate)
        if on:
            device.impedance_signal()
            return
        device.test_signal_off()
        self.checking = False
        if self.ohms:
            self.study.info["impedance"] = self.ohms
            self.study.save_info()

    def _measure(self, recent: deque[list[float]]) -> None:
        """Work out the contact of each lead from the last second of the test tone."""
        x = np.array(recent)
        self.ohms = {CHANNELS[self._ids[k]].name: round(compute_impedance_fft(x[:, k], self.rate, TONE_HZ))
                     for k in self._leads}
        names = [CHANNELS[i].name for i in self._ids]
        self.spo2 = bool(0 < x[-1, names.index("SpO2")] <= 100)

    def stop(self) -> None:
        """Finish the recording and release the amplifier."""
        self._halt.set()
        self.join(timeout=15)

    def run(self) -> None:
        """Record until stopped."""
        while not self._halt.is_set():
            try:
                self._stream()
            except Exception as exc:
                log.warning("recording interrupted: %s", exc)
                self.state = (f"Reconnecting ({type(exc).__name__})" if self._begun is not None else
                              "No signal yet. Is another program using the amplifier?")
                self._halt.wait(self._retry_s)
        self.state = "Finished"

    def _pad(self, count: int) -> None:
        """Store missing samples."""
        if count > 0:
            self.lost += count
            self.study.append(np.full((count, len(self._ids)), np.nan))

    def _stream(self) -> None:
        """Copy frames to the study until stopped or disconnected."""
        with GraelDevice(*self._target) as device:
            device.test_signal_off()  # in case an earlier program ended without doing so
            self.checking = False
            client = device.start(self.rate)
            recent: deque[list[float]] = deque(maxlen=self.rate)
            rows: list[list[float]] = []
            last = None
            quiet, hidden = 0, set(self._leads)
            try:
                for frame in client.frames():
                    if self._begun is None:
                        self._begun = time.monotonic()
                        self.study.info["start"] = dt.datetime.now().isoformat(timespec="milliseconds")
                        self.study.save_info()
                    elif last is None:
                        self._pad(int((time.monotonic() - self._begun) * self.rate) - self.study.samples)
                    elif frame.seq != last + 1:
                        self.study.append(np.array(rows).reshape(-1, len(self._ids)))
                        rows = []
                        self._pad((frame.seq - last - 1) & 0xFFFFFFFF)
                    last = frame.seq
                    self.state = "Recording"
                    values = frame.floats + frame.ints
                    row = [values[i] for i in self._ids]
                    wanted = time.monotonic() < self._check_until
                    if wanted != self.checking:
                        self._tone(device, wanted)
                        recent.clear()
                        quiet = self.rate  # the tone needs a moment as well
                    if self.checking:
                        quiet -= 1
                        if quiet < 0:
                            recent.append(row)
                        if len(recent) == self.rate and quiet % (self.rate // 2) == 0:
                            self._measure(recent)
                    if self.checking or self._muted > 0:
                        self._muted -= not self.checking
                        row = [math.nan if k in hidden else v for k, v in enumerate(row)]
                    rows.append(row)
                    if len(rows) >= BLOCK:
                        self.study.append(np.array(rows))
                        rows = []
                    if self._halt.is_set():
                        break
                if rows:
                    self.study.append(np.array(rows))
            finally:
                if self.checking:
                    self._tone(device, False)
        if not self._halt.is_set():
            raise ConnectionError("the stream ended")
