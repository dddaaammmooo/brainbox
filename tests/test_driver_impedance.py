"""Checks of what drivers say and do about electrode impedance, and of the units they deliver."""

from __future__ import annotations

import socket
import threading
from typing import Any

import numpy as np
import pytest

from acquisition import ChannelConfig, create_device
from acquisition.compumedics.eseries import ESeriesAdapter
from acquisition.compumedics.neuvo.constants import Command
from acquisition.compumedics.neuvo.simulator import NeuvoSimulator
from acquisition.compumedics.neuvo.transport import NeuvoLink
from acquisition.plux.bitalino import BITalinoAdapter, encode_bitalino_frame


def free_port() -> int:
    """Return a TCP port that nothing uses."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_neuvo_measures_with_its_own_method() -> None:
    """The adapter returns the ohms of the simulated electrodes."""
    sim = NeuvoSimulator("127.0.0.1", free_port(), samples_per_packet=20)
    sim.start()
    try:
        device = create_device("compumedics/neuvo", port=sim.port)
        device.connect()
        device.configure([ChannelConfig(0, "a", 1000), ChannelConfig(7, "b", 1000)])
        ohms = device.measure_impedance(num_blocks=30)
        assert list(ohms.values()) == pytest.approx([sim.simulated_kohm(0) * 1e3, sim.simulated_kohm(7) * 1e3], abs=60)
        device.enable_impedance()
        assert sim.wait_for_command(Command.IMPEDANCE, (1,), count=2)
        device.disconnect()
        assert sim.wait_for_command(Command.IMPEDANCE, (0,), count=2)
    finally:
        sim.stop()


@pytest.mark.parametrize("key", ["compumedics/nuamps", "compumedics/synamps"])
def test_usb_amplifiers_measure_with_their_own_method(key: str) -> None:
    """Simulated amplifiers give a plausible value for each channel that was asked for."""
    device = create_device(key, simulated=True)
    device.connect()
    try:
        device.configure([ChannelConfig(0, "a", 1000), ChannelConfig(5, "b", 1000)])
        ohms = device.measure_impedance()
        assert len(ohms) == 2 and all(100 < z < 300e3 for z in ohms.values())
    finally:
        device.disconnect()


def test_nuamps_switches_its_test_current() -> None:
    """The test current can also be left on, and ends with the connection."""
    device = create_device("compumedics/nuamps", simulated=True)
    device.connect()
    device.enable_impedance()
    device.enable_impedance(False)
    device.disconnect()


def test_eseries_marks_what_it_could_not_measure() -> None:
    """Negative codes of the device become NaN."""
    device: Any = ESeriesAdapter(1)
    device._device = type("Fake", (), {"measure_impedance": lambda self, rate: [5000.0, -2.0, -1.0]})()
    got = device._measure_hardware_impedance(16, 16.0)
    assert got[0] == 5000 and np.isnan(got[1]) and np.isnan(got[2])


@pytest.mark.parametrize("key", ["compumedics/siesta", "freeeeg/freeeeg32", "mentalab/explore"])
def test_drivers_do_not_promise_what_they_cannot_do(key: str) -> None:
    """Drivers without a way to measure impedance say so."""
    assert not create_device(key).capabilities.supports_impedance


def test_bitalino_delivers_volts() -> None:
    """EMG, ECG, and EEG are converted with the transfer functions of the BITalino data sheets."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        """Send frames with the full scale of the first four inputs."""
        conn, _ = server.accept()
        with conn:
            conn.sendall(b"".join(encode_bitalino_frame(i % 16, (1023, 1023, 700, 0, 40, 12)) for i in range(10)))
            conn.recv(1)

    threading.Thread(target=serve, daemon=True).start()
    device = BITalinoAdapter(tcp_host="127.0.0.1", tcp_port=server.getsockname()[1])
    device.connect()
    try:
        device.configure([ChannelConfig(i, str(i), 100) for i in range(6)])
        device.start_acquisition()
        got = {k: v[0] for k, v in device.read_block().channels.items()}
    finally:
        device.disconnect()
        server.close()
    assert got[0] == pytest.approx(1.635e-3, rel=0.01) and got[1] == pytest.approx(1.5e-3, rel=0.01)
    assert got[3] == pytest.approx(-39.49e-6, rel=0.01) and (got[2], got[4], got[5]) == (700, 40, 12)


def test_neuvo_commands_survive_closing() -> None:
    """A command sent just before closing arrives although data was left unread."""
    server = socket.create_server(("127.0.0.1", 0))
    got: list[bytes] = []
    sent = threading.Event()

    def serve() -> None:
        """Send unread data, and then read slowly."""
        conn, _ = server.accept()
        with conn:
            conn.sendall(bytes(50000))
            sent.set()
            threading.Event().wait(0.3)
            try:
                while chunk := conn.recv(100):
                    got.append(chunk)
            except ConnectionError:
                got.append(b"reset")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    link = NeuvoLink("127.0.0.1", server.getsockname()[1])
    link.connect()
    sent.wait(2)
    link.send(b"stop")
    link.close()
    link.close()
    thread.join(3)
    server.close()
    assert got == [b"stop"]
