"""Tests of the live monitor page in ``examples/grael_monitor.py``."""

import base64
import http.client
import importlib.util
import json
import socket
import threading
from pathlib import Path

import numpy as np
import pytest

from acquisition.compumedics.grael.simulator import GraelSimulator

PATH = Path(__file__).parents[1] / "examples" / "grael_monitor.py"


@pytest.fixture(scope="module")
def monitor():
    """Import the example, which is not part of a package."""
    spec = importlib.util.spec_from_file_location("grael_monitor", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port(kind):
    """Return a port that is free at the moment."""
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_filter_removes_mains_hum_and_keeps_the_signal(monitor):
    """300 mV of hum disappears from C3 while a 50 uV rhythm at 10 Hz survives."""
    t = np.arange(10 * monitor.RATE) / monitor.RATE
    x = np.zeros((len(t), 60))
    x[:, 8] = 0.3 * np.sin(2 * np.pi * 50 * t) + 50e-6 * np.sin(2 * np.pi * 10 * t)
    bank = monitor.FilterBank(50)
    y = np.vstack([bank.process(block) for block in np.split(x, 160)])[-2 * monitor.RATE:, 8]
    assert np.abs(y).max() == pytest.approx(50e-6, rel=0.15)
    assert monitor.hum_amplitude(x[-monitor.RATE:], 50)[8] == pytest.approx(0.3, rel=0.01)


def test_page_and_live_data(monitor):
    """The page lists every input, streams blocks of all 60, and refuses foreign host names."""
    control, stream = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_STREAM)
    beacon = free_port(socket.SOCK_DGRAM)
    with GraelSimulator(0xBEEF, "Bench", "127.0.0.1", control, stream, ("127.0.0.1", beacon)):
        reader = monitor.Reader("127.0.0.1", 0xBEEF, 50, control, stream)
        server = monitor.make_server(reader, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        reader.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/")
            page = conn.getresponse().read().decode()
            assert '"Fp1"' in page and '"Pleth"' in page
            conn.request("GET", "/", headers={"Host": "evil.example"})
            refused = conn.getresponse()
            refused.read()
            assert refused.status == 403
            conn.request("GET", "/events")
            events = conn.getresponse()
            while True:
                line = events.readline()
                if line.startswith(b"data:"):
                    message = json.loads(line[5:])
                    if "raw" in message:
                        break
            for key in ("raw", "filtered"):
                assert len(base64.b64decode(message[key])) == monitor.BLOCK * 60 * 4
            assert len(message["hum"]) == 60
            conn.close()
        finally:
            reader.stop()
            server.shutdown()
            server.server_close()
