"""Tests for the synthetic PSG simulator."""

from __future__ import annotations

import time

import numpy as np
import pytest
from numpy.typing import NDArray

from acquisition import (
    BodyPosition,
    ChannelConfig,
    DeviceConfigurationError,
    DeviceTimeoutError,
    OximeterStatus,
    SampleBlock,
    create_device,
)
from acquisition.simulator.psg import SimulatedPSGAdapter
from device_contract import check_every_rate, check_lifecycle


def acquiring(rates: dict[int, int], impedance: bool = False, **options: object) -> SimulatedPSGAdapter:
    """Return a simulator that is acquiring channels at the given rates."""
    device = SimulatedPSGAdapter(**options)  # type: ignore[arg-type]
    device.connect()
    channels = device.capabilities.channels
    device.configure([ChannelConfig(cid, channels[cid].name, rate) for cid, rate in rates.items()])
    device.enable_impedance(impedance)
    device.start_acquisition()
    return device


def record(rates: dict[int, int], seconds: int, **options: object) -> dict[int, NDArray[np.float64]]:
    """Return ``seconds`` of the simulator's traces by channel ID."""
    blocks = list(acquiring(rates, **options).stream_blocks(max_blocks=16 * seconds, apply_dsp=False))
    return {cid: np.concatenate([block.channels[cid] for block in blocks]) for cid in rates}


def power(x: NDArray[np.float64], rate: int, low_hz: float, high_hz: float) -> float:
    """Return the power of ``x`` between two frequencies."""
    spectrum = np.abs(np.fft.rfft(x)) ** 2
    hz = np.fft.rfftfreq(len(x), 1 / rate)
    return float(spectrum[(hz >= low_hz) & (hz <= high_hz)].sum())


def test_simulator_passes_the_driver_contract() -> None:
    """The simulator behaves as every other driver should, with all of its channels."""
    blocks = check_lifecycle(create_device("simulator/psg"))
    assert blocks[0].sample_rate == 2048
    assert blocks[0].metadata == {"dropped_samples": 0, "dropped_samples_total": 0}


def test_every_advertised_rate_is_delivered() -> None:
    """Each channel really has as many samples per second as its list of rates says."""
    with create_device("simulator/psg") as device:
        check_every_rate(device)


@pytest.mark.parametrize(("rate", "master_rate"), [(16, 256), (256, 256), (512, 512), (1024, 1024)])
def test_master_rate_is_the_lowest_that_covers_the_fastest_channel(rate: int, master_rate: int) -> None:
    """A slow montage does not pretend to have been sampled fast."""
    block = acquiring({8: rate, 49: 16}).read_block()
    assert block.sample_rate == master_rate
    assert (len(block.channels[8]), len(block.channels[49])) == (rate // 16, 1)


def test_traces_repeat_exactly_for_the_same_seed() -> None:
    """Each start plays the same traces, and another seed gives other noise."""
    device = acquiring({8: 256}, seed=1)
    first = device.read_block().channels[8]
    device.stop_acquisition()
    device.start_acquisition()
    assert np.array_equal(device.read_block().channels[8], first)
    assert not np.array_equal(acquiring({8: 256}, seed=2).read_block().channels[8], first)


def test_eeg_changes_from_wake_to_sleep() -> None:
    """Alpha waves dominate the first 30 seconds, slow waves with spindles the rest."""
    x = record({8: 256}, 60)[8]
    wake, sleep = x[: 30 * 256], x[30 * 256 :]
    assert power(wake, 256, 8, 12) > power(wake, 256, 0.5, 4)
    assert power(sleep, 256, 0.5, 4) > 20 * power(sleep, 256, 8, 12)
    assert power(sleep, 256, 12.5, 14.5) > 20 * power(wake, 256, 12.5, 14.5)


def test_breathing_pauses_are_followed_by_desaturation() -> None:
    """Airflow nearly stops in the two apneas, and SpO2 falls by several points after them."""
    traces = record({50: 32, 49: 32, 53: 16, 54: 16}, 100)
    for cid in (49, 50):
        assert np.ptp(traces[cid][22 * 32 : 32 * 32]) < 0.4 < 1.5 < np.ptp(traces[cid][: 20 * 32])
    spo2 = traces[53]
    assert spo2[: 20 * 16].min() > 95
    assert spo2[36 * 16 : 40 * 16].mean() == pytest.approx(91, abs=1)
    assert spo2[80 * 16 : 84 * 16].mean() == pytest.approx(89, abs=1)
    assert 60 < traces[54].min() < traces[54].max() < 69


def test_heart_beats_64_times_a_minute() -> None:
    """The R peaks are 0.9375 s apart and 1.5 mV high."""
    ecg = record({57: 512}, 30)[57]
    peaks = np.flatnonzero((ecg[1:-1] > 1.2e-3) & (ecg[1:-1] >= ecg[:-2]) & (ecg[1:-1] > ecg[2:])) + 1
    beats = np.split(peaks, np.flatnonzero(np.diff(peaks) > 100) + 1)
    assert len(beats) == 32
    assert ecg.max() == pytest.approx(1.5e-3, rel=0.1)


def test_leg_movements_position_and_status() -> None:
    """Four bursts of leg EMG, one turn of the body, and a good oximeter signal throughout."""
    traces = record({59: 256, 52: 16, 55: 16, 58: 256}, 80)
    loud = np.abs(traces[59]).reshape(80, 256).max(axis=1) > 20e-6
    assert np.flatnonzero(loud).tolist() == [40, 41, 52, 53, 64, 65, 76, 77]
    position = traces[52]
    assert set(position[: 45 * 16]) == {BodyPosition.SUPINE}
    assert set(position[45 * 16 :]) == {BodyPosition.LEFT}
    assert set(traces[55]) == {OximeterStatus.GOOD}
    assert traces[58].std() == pytest.approx(1e-5, rel=0.05)


def test_trigger_and_button_happen_once() -> None:
    """The pulse on the trigger input comes with one event, and the button is pressed once."""
    device = acquiring({76: 256})
    pressed: list[float] = []
    device.on_patient_button = pressed.append
    blocks: list[SampleBlock] = list(device.stream_blocks(max_blocks=16 * 25))
    events = [(block.sequence, event) for block in blocks for event in block.triggers]
    assert [(sequence, event.sample_index, event.label) for sequence, event in events] == [
        (160, 0, "SyncPulse")
    ]
    pulse = np.concatenate([block.channels[76] for block in blocks])
    assert np.flatnonzero(np.diff(pulse)).tolist() == [2559, 2623]
    assert [block.sequence for block in blocks if block.patient_button] == [320]
    assert pressed == [blocks[320].timestamp_s]


def test_impedance_is_plausible_for_every_electrode() -> None:
    """Each electrode reports its own impedance; other channels report none."""
    device = SimulatedPSGAdapter()
    device.connect()
    channels = device.capabilities.channels
    device.configure([ChannelConfig(cid, channels[cid].name, 256) for cid in (0, 9, 57, 50)])
    ohms = device.measure_impedance()
    assert ohms == {
        "Fp1": pytest.approx(3500, rel=0.02),
        "Cz": pytest.approx(8000, rel=0.02),
        "ECG": pytest.approx(7000, rel=0.02),
    }


def test_input_range_clips_like_an_amplifier() -> None:
    """A signal beyond the selected range is cut off, and a range that does not exist is refused."""
    device = SimulatedPSGAdapter()
    device.connect()
    device.configure([ChannelConfig(8, "C3", 256, input_range=0.001)])
    device._synthesize = lambda cid, t: np.linspace(-0.002, 0.002, len(t))  # type: ignore[method-assign]
    device.start_acquisition()
    x = device.read_block().channels[8]
    assert (x.min(), x.max()) == (-0.001, 0.001)
    device.stop_acquisition()
    with pytest.raises(DeviceConfigurationError):
        device.configure([ChannelConfig(8, "C3", 256, input_range=0.003)])


def test_realtime_mode_keeps_the_pace_of_a_live_device() -> None:
    """Blocks come 16 times a second, also after the reader was busy; a short timeout costs nothing."""
    device = acquiring({8: 256}, realtime=True)
    began = time.monotonic()
    with pytest.raises(DeviceTimeoutError):
        device.read_block(timeout_s=0.01)
    assert time.monotonic() - began < 0.05
    first = device.read_block()
    assert first.sequence == 0
    time.sleep(0.2)
    for _ in range(4):
        last = device.read_block()
    assert 5 / 16 - 0.02 < time.monotonic() - began < 5 / 16 + 0.3
    assert last.timestamp_s - first.timestamp_s == pytest.approx(4 / 16)
