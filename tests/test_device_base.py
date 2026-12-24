"""Tests for the lifecycle, checks, and block handling in :mod:`acquisition.interface`."""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import acquisition
from acquisition import (
    AcquisitionDevice,
    BaseAcquisitionDevice,
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceConnectionError,
    DeviceStateError,
    DeviceTimeoutError,
    SampleBlock,
)
from device_contract import check_lifecycle, check_silent_link

RATE = 256  # Hz, of the scripted device
BLOCK = 16  # samples per block of the scripted device


class ScriptedDevice(BaseAcquisitionDevice):
    """In-memory device that records every hook call and fails on demand.

    Attributes:
        caps: Capabilities, which tests may change.
        calls: Names of the hooks in the order in which they were called.
        applied: Channel IDs and rates of each configuration sent to the "hardware".
        failures: Exceptions to raise from hooks, by hook name; each is raised once.
        block_options: Extra arguments for ``_make_block`` for each block, first block first.
    """

    # Different from the defaults, to see whether they are used.
    IMPEDANCE_TONE_HZ = 32.0
    IMPEDANCE_TONE_CURRENT_A = 1e-8

    def __init__(self) -> None:
        """Create the device with three EEG channels, one of them without impedance support."""
        super().__init__()
        self.calls: list[str] = []
        self.applied: list[dict[int, float]] = []
        self.failures: dict[str, BaseException] = {}
        self.block_options: list[dict[str, Any]] = []
        self.caps = DeviceCapabilities(
            vendor="Test",
            model="Scripted",
            channels={
                i: ChannelInfo(
                    i, f"Ch{i}", "eeg", "V", (64, RATE), supports_impedance=i < 2, ranges=(0.001, 0.01)
                )
                for i in range(3)
            },
            supports_impedance=True,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return the scripted capabilities."""
        return self.caps

    def _hook(self, name: str) -> None:
        """Record a hook call and raise the failure scripted for it."""
        self.calls.append(name)
        if name in self.failures:
            raise self.failures.pop(name)

    def _open_hardware(self) -> None:
        """Record the call."""
        self._hook("open")

    def _close_hardware(self) -> None:
        """Record the call."""
        self._hook("close")

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Record the call and the settings."""
        self._hook("apply")
        self.applied.append({cfg.channel_id: cfg.sample_rate for cfg in channels})

    def _start_hardware_stream(self) -> None:
        """Record the call and restart the ramp."""
        self._hook("start")
        self.position = 0

    def _stop_hardware_stream(self) -> None:
        """Record the call."""
        self._hook("stop")

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Record the call."""
        self._hook("tone on" if enable else "tone off")

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Return a ramp that counts samples, or a tone of 1 kOhm per channel number in impedance mode."""
        self._hook("read")
        channels = {}
        for cfg in self._configs:
            t = self.position / RATE + np.arange(BLOCK * cfg.sample_rate // RATE) / cfg.sample_rate
            channels[cfg.channel_id] = t * RATE
            if self._impedance_enabled:
                volts = (cfg.channel_id + 1) * 1000 * self.IMPEDANCE_TONE_CURRENT_A * np.sqrt(2)
                channels[cfg.channel_id] = volts * np.sin(2 * np.pi * self.IMPEDANCE_TONE_HZ * t)
        self.position += BLOCK
        options = self.block_options.pop(0) if self.block_options else {}
        return self._make_block(channels, RATE, BLOCK, **options)


def config(channel_id: int = 0, rate: float = RATE, **options: Any) -> ChannelConfig:
    """Return a configuration for one channel of the scripted device."""
    return ChannelConfig(channel_id, f"Ch{channel_id}", rate, **options)


@pytest.fixture
def device() -> ScriptedDevice:
    """Return a scripted device that is not connected."""
    return ScriptedDevice()


@pytest.fixture
def running(device: ScriptedDevice) -> ScriptedDevice:
    """Return a scripted device that is acquiring channel 0."""
    device.connect()
    device.configure([config()])
    device.start_acquisition()
    return device


# --- Lifecycle -------------------------------------------------------------


def test_scripted_device_passes_the_driver_contract(device: ScriptedDevice) -> None:
    """The contract checks that every driver has to pass accept a well-behaved device."""
    blocks = check_lifecycle(device, [config(0), config(1, 64)])
    assert [len(blocks[0].channels[i]) for i in (0, 1)] == [16, 4]


def test_connect_twice_opens_one_session(device: ScriptedDevice) -> None:
    """A second connect() on a connected device does nothing."""
    device.connect()
    device.connect()
    assert device.calls == ["open"]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OSError("unplugged"), DeviceConnectionError),
        (TimeoutError("silent"), DeviceTimeoutError),
        (socket.timeout("silent"), DeviceTimeoutError),
        (DeviceConnectionError("driver missing"), DeviceConnectionError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_failed_connect_releases_everything_and_can_be_repeated(
    device: ScriptedDevice, failure: BaseException, expected: type[BaseException]
) -> None:
    """Whatever ends connect() early, the hardware is closed and the next attempt works."""
    device.failures["open"] = failure
    with pytest.raises(expected):
        device.connect()
    assert device.calls == ["open", "close"]
    device.connect()
    device.configure([config()])
    device.start_acquisition()


def test_context_manager_connects_and_disconnects(device: ScriptedDevice) -> None:
    """``with device`` opens the hardware on entry and closes it on exit, even after an error."""
    with pytest.raises(ZeroDivisionError), device as entered:
        assert entered is device
        raise ZeroDivisionError
    assert device.calls == ["open", "close"]


def test_disconnect_stops_the_stream_and_the_test_tone(running: ScriptedDevice) -> None:
    """disconnect() leaves neither a running stream nor a test current behind."""
    running.enable_impedance(True)
    running.calls.clear()
    running.disconnect()
    assert running.calls == ["stop", "tone off", "close"]


def test_disconnect_never_raises(running: ScriptedDevice, caplog: pytest.LogCaptureFixture) -> None:
    """Errors on the way out are logged, and do not keep later steps from running."""
    running.enable_impedance(True)
    running.failures = {"stop": OSError("gone"), "tone off": OSError("gone"), "close": ValueError("odd")}
    with caplog.at_level(logging.WARNING):
        running.disconnect()
    assert running.calls[-3:] == ["stop", "tone off", "close"]
    assert len(caplog.records) == 3
    running.calls.clear()
    running.disconnect()
    assert running.calls == ["close"]


# --- Configuration ----------------------------------------------------------


def test_configuration_made_before_connect_is_applied_by_connect(device: ScriptedDevice) -> None:
    """configure() works before connect(), and the settings survive a reconnect."""
    device.configure([config(0), config(1, 64)])
    assert device.applied == []
    device.connect()
    assert device.applied == [{0: 256, 1: 64}]
    device.start_acquisition()
    assert len(device.applied) == 1
    device.disconnect()
    device.connect()
    assert device.applied == [{0: 256, 1: 64}] * 2


def test_stored_configuration_that_does_not_suit_the_device_is_forgotten(device: ScriptedDevice) -> None:
    """If the connected unit has other channels, connect() says so once and then works."""
    device.configure([config(2)])
    del device.caps.channels[2]
    with pytest.raises(DeviceConfigurationError):
        device.connect()
    assert device.calls == ["open", "close"]
    device.connect()
    assert device.active_configs == []


def test_unknown_channels_hint_at_connect_when_the_driver_learns_them_there(device: ScriptedDevice) -> None:
    """The error for an unknown channel explains why there are none yet."""
    device.caps.channels.clear()
    with pytest.raises(DeviceConfigurationError, match=r"learns its channels in connect\(\)"):
        device.configure([config()])


@pytest.mark.parametrize(
    ("configs", "message"),
    [
        ([], "At least one"),
        ([config(enabled=False), config(1, 0)], "At least one"),
        ([config(7)], "not present"),
        ([config(7, enabled=False)], "not present"),
        ([config(), config(rate=64)], "twice"),
        ([config(rate=250)], "only at 64, 256 Hz"),
        ([config(input_range=0.5)], "available: 0.001, 0.01"),
        ([config(hp_filter=-1.0)], "hp_filter"),
        ([config(hp_filter=128.0)], "hp_filter"),
        ([config(lp_filter=0.0)], "lp_filter"),
        ([config(lp_filter=128.0)], "lp_filter"),
        ([config(notch_hz=0.0)], "notch_hz"),
        ([config(rate=64, notch_hz=50.0)], "notch_hz"),
        ([config(hp_filter=40.0, lp_filter=35.0)], "lower than lp_filter"),
        ([config(hp_filter=35.0, lp_filter=35.0)], "lower than lp_filter"),
    ],
)
def test_impossible_settings_are_refused_and_change_nothing(
    device: ScriptedDevice, configs: list[ChannelConfig], message: str
) -> None:
    """configure() refuses what cannot be done exactly, and keeps the previous configuration."""
    device.connect()
    device.configure([config(1)])
    with pytest.raises(DeviceConfigurationError, match=message):
        device.configure(configs)
    assert [cfg.channel_id for cfg in device.active_configs] == [1]
    assert device.applied == [{1: 256}]


def test_range_error_for_a_channel_with_a_fixed_range(device: ScriptedDevice) -> None:
    """The error says that the range is fixed instead of listing nothing."""
    device.caps.channels[0] = ChannelInfo(0, "Ch0", "eeg")
    with pytest.raises(DeviceConfigurationError, match="fixed"):
        device.configure([config(input_range=0.01)])


def test_calibration_for_an_unknown_channel_is_refused(device: ScriptedDevice) -> None:
    """A calibration that could never be used is reported instead of ignored."""
    with pytest.raises(DeviceConfigurationError, match="Calibration for channel 9"):
        device.configure([config()], calibrations={9: Offset(1.0)})


def test_disabled_channels_never_reach_the_driver_or_the_blocks(device: ScriptedDevice) -> None:
    """Channels with ``enabled=False`` or a rate of 0 are left out everywhere."""
    device.connect()
    device.configure([config(0), config(1, enabled=False), config(2, 0)])
    assert device.applied == [{0: 256}]
    assert [cfg.channel_id for cfg in device.active_configs] == [0]
    device.start_acquisition()
    assert set(device.read_block().channels) == {0}


def test_configuration_cannot_be_changed_from_outside(device: ScriptedDevice) -> None:
    """Later changes to the caller's objects do not alter the device's settings."""
    mine = config()
    device.configure([mine])
    mine.sample_rate = 64
    device.active_configs[0].sample_rate = 64
    assert device.active_configs[0].sample_rate == 256


def test_rejected_configuration_is_replaced_by_the_previous_one_at_the_next_start(
    device: ScriptedDevice,
) -> None:
    """If the hardware fails halfway through configure(), it is set up again before it starts."""
    device.connect()
    device.configure([config(0)])
    device.failures["apply"] = OSError("no reply")
    with pytest.raises(DeviceConnectionError):
        device.configure([config(1)])
    assert [cfg.channel_id for cfg in device.active_configs] == [0]
    device.start_acquisition()
    assert device.applied == [{0: 256}, {0: 256}]


# --- Starting and stopping ---------------------------------------------------


def test_failed_start_stops_the_hardware(device: ScriptedDevice) -> None:
    """A device that half started is told to stop, and acquisition can be started again."""
    device.connect()
    device.configure([config()])
    device.failures = {"start": OSError("no reply"), "stop": OSError("still no reply")}
    with pytest.raises(DeviceConnectionError, match="Starting Test Scripted failed: no reply"):
        device.start_acquisition()
    assert device.calls[-2:] == ["start", "stop"]
    with pytest.raises(DeviceStateError):
        device.read_block()
    device.start_acquisition()
    assert device.read_block().sequence == 0


def test_stop_counts_even_if_the_device_does_not_answer(running: ScriptedDevice) -> None:
    """stop_acquisition() reports a failure but does not leave the device in the running state."""
    running.failures["stop"] = OSError("no reply")
    with pytest.raises(DeviceConnectionError):
        running.stop_acquisition()
    with pytest.raises(DeviceStateError):
        running.read_block()


# --- Reading ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (TimeoutError(), DeviceTimeoutError),
        (socket.timeout(), DeviceTimeoutError),
        (DeviceTimeoutError(), DeviceTimeoutError),
        (ConnectionResetError(), DeviceConnectionError),
        (EOFError(), DeviceConnectionError),
        (StopIteration(), DeviceConnectionError),
        (ValueError("bad checksum"), DeviceConnectionError),
    ],
)
def test_read_errors_become_documented_exceptions(
    running: ScriptedDevice, failure: BaseException, expected: type[Exception]
) -> None:
    """Low-level errors never escape read_block(), and a later read can succeed."""
    running.failures["read"] = failure
    with pytest.raises(expected) as caught:
        running.read_block()
    assert type(caught.value) is expected
    assert running.read_block().sequence == 0


def test_programming_errors_are_not_disguised(running: ScriptedDevice) -> None:
    """A bug in a driver surfaces as what it is, not as a connection problem."""
    running.failures["read"] = TypeError("bug")
    with pytest.raises(TypeError):
        running.read_block()


class Offset:
    """Calibration that adds a constant.

    Attributes:
        offset: The constant.
    """

    def __init__(self, offset: float) -> None:
        """Remember the constant."""
        self.offset = offset

    def apply(self, samples: Any) -> Any:
        """Return ``samples`` plus the constant."""
        return samples + self.offset


def test_calibration_and_filter_are_applied_on_request(device: ScriptedDevice) -> None:
    """``apply_dsp`` switches both; calibration comes before the filter, which removes the offset."""
    device.connect()
    device.configure(
        [config(0), config(1, hp_filter=10.0), config(2, lp_filter=20.0)],
        calibrations={0: Offset(1e6), 1: Offset(1e6)},
    )
    device.start_acquisition()
    processed = device.read_block()
    raw = device.read_block(apply_dsp=False)
    assert np.allclose(processed.channels[0], 1e6 + np.arange(16))
    assert np.abs(processed.channels[1]).max() < 20
    assert not np.allclose(processed.channels[2], np.arange(16))
    for cid in range(3):
        assert np.array_equal(raw.channels[cid], np.arange(16, 32))


def test_filters_start_afresh_with_every_acquisition(device: ScriptedDevice) -> None:
    """The first block after a restart does not depend on what was recorded before."""
    device.connect()
    device.configure([config(hp_filter=1.0, lp_filter=30.0, notch_hz=50.0)])
    first = []
    for _ in range(2):
        device.start_acquisition()
        first.append(device.read_block().channels[0])
        device.read_block()
        device.stop_acquisition()
    assert np.array_equal(first[0], first[1])


def test_silent_device_times_out_within_the_limit(running: ScriptedDevice) -> None:
    """The contract check for silent links accepts a device that waits as long as it should."""

    def wait(timeout_s: float) -> SampleBlock:
        """Send nothing."""
        time.sleep(timeout_s)
        raise TimeoutError

    running._read_raw_block = wait  # type: ignore[method-assign]
    check_silent_link(running, timeout_s=0.1)


# --- Events -----------------------------------------------------------------


def test_button_callback_fires_once_per_press(running: ScriptedDevice) -> None:
    """A button held over several blocks is one press; the block itself shows the level."""
    pressed: list[float] = []
    running.on_patient_button = pressed.append
    levels = [False, True, True, False, True]
    running.block_options = [
        {"patient_button": level, "timestamp_s": float(i)} for i, level in enumerate(levels)
    ]
    blocks = [running.read_block() for _ in levels]
    assert pressed == [1.0, 4.0]
    assert [block.patient_button for block in blocks] == levels


def test_button_held_during_a_restart_counts_again(running: ScriptedDevice) -> None:
    """Each acquisition reports its own presses."""
    pressed: list[float] = []
    running.on_patient_button = pressed.append
    running.block_options = [{"patient_button": True}] * 2
    running.read_block()
    running.stop_acquisition()
    running.start_acquisition()
    running.read_block()
    assert len(pressed) == 2


def test_failing_callback_does_not_cost_data(
    running: ScriptedDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """An exception in a callback is logged; the block and the other callbacks are unaffected."""
    seen: list[int] = []

    def on_trigger(event: Any) -> None:
        """Record the code, then fail."""
        seen.append(event.value)
        raise RuntimeError("bug in the application")

    running.on_trigger = on_trigger
    running.block_options = [{"markers": [(0, 1, ""), (1, 2, "")]}]
    assert len(running.read_block().channels[0]) == 16
    assert seen == [1, 2]
    assert len(caplog.records) == 2
    assert running.read_block().sequence == 1


def test_trigger_events_have_sample_positions_and_times(running: ScriptedDevice) -> None:
    """Codes on a trigger line become one event per change; markers are merged in order of time."""
    codes = [0, 0, 5, 5, 5, 0, 0, 5, 9, 9, 0, 0, 0, 0, 0, 3]
    running.block_options = [
        {"trigger_codes": codes, "markers": [(6, 77, "S 77")], "timestamp_s": 100.0},
        {"trigger_codes": [3] * 16},
    ]
    first, second = running.read_block(), running.read_block()
    assert [(e.sample_index, e.value, e.label) for e in first.triggers] == [
        (2, 5, ""),
        (6, 77, "S 77"),
        (7, 5, ""),
        (8, 9, ""),
        (15, 3, ""),
    ]
    assert first.triggers[1].timestamp_ms == round((100.0 + 6 / 256) * 1000)
    assert second.triggers == []


def test_simultaneous_events_keep_the_order_of_the_device(running: ScriptedDevice) -> None:
    """Neither the value nor the label changes the order in which markers were set."""
    markers = [(3, 9, "last sample"), (1, 5, "stimulus"), (1, 0, "eyes: closed"), (1, 5, "answer")]
    running.block_options = [{"markers": markers}]
    labels = [event.label for event in running.read_block().triggers]
    assert labels == ["stimulus", "eyes: closed", "answer", "last sample"]


def test_trigger_line_that_rests_at_a_code_is_no_event_in_any_acquisition(running: ScriptedDevice) -> None:
    """The first sample of every acquisition sets the resting level anew."""
    running.block_options = [{"trigger_codes": [0] * 16}, {"trigger_codes": [255] * 16}]
    assert running.read_block().triggers == []
    running.stop_acquisition()
    running.start_acquisition()
    assert running.read_block().triggers == []


def test_losses_are_counted_per_block_and_in_total(running: ScriptedDevice) -> None:
    """The metadata holds both counts, next to the driver's own entries, and restarts with acquisition."""
    running.block_options = [{"dropped": 2, "metadata": {"battery": 80}}, {"dropped": 3}, {}, {"dropped": 1}]
    assert running.read_block().metadata == {"battery": 80, "dropped_samples": 2, "dropped_samples_total": 2}
    assert running.read_block().metadata == {"dropped_samples": 3, "dropped_samples_total": 5}
    assert running.read_block().metadata == {}
    running.stop_acquisition()
    running.start_acquisition()
    assert running.read_block().metadata["dropped_samples_total"] == 1


# --- Streaming ---------------------------------------------------------------


def test_stream_blocks_ends_after_max_blocks_or_when_stopped(running: ScriptedDevice) -> None:
    """The iterator honours a limit, also a fractional one, and ends when a callback stops acquisition."""
    assert [block.sequence for block in running.stream_blocks(max_blocks=2)] == [0, 1]
    assert [block.sequence for block in running.stream_blocks(max_blocks=1.5)] == [2, 3]
    running.on_trigger = lambda event: running.stop_acquisition()
    running.block_options = [{}, {"markers": [(0, 1, "stop")]}]
    assert [block.sequence for block in running.stream_blocks()] == [4, 5]


# --- Impedance ----------------------------------------------------------------


def test_impedance_uses_the_tone_of_the_device(device: ScriptedDevice) -> None:
    """Frequency and current come from the driver; channels without support are left out."""
    device.connect()
    device.configure([config(0), config(1), config(2)])
    ohms = device.measure_impedance(num_blocks=16)
    assert ohms == {"Ch0": pytest.approx(1000, rel=0.01), "Ch1": pytest.approx(2000, rel=0.01)}
    assert device.calls[2:4] == ["tone on", "start"]
    assert device.calls[-2:] == ["stop", "tone off"]
    device.start_acquisition()
    assert device.read_block().sequence == 0


def test_impedance_looks_for_a_tone_of_another_frequency_on_request(device: ScriptedDevice) -> None:
    """``excitation_hz`` overrides the driver's frequency, so a device that sends 32 Hz has no 64 Hz tone."""
    device.connect()
    device.configure([config()])
    assert not device.measure_impedance(excitation_hz=64.0)["Ch0"] > 100


def test_impedance_failure_switches_the_tone_off(device: ScriptedDevice) -> None:
    """A lost connection during the measurement does not leave the test current on."""
    device.connect()
    device.configure([config()])
    device.failures["read"] = OSError("gone")
    with pytest.raises(DeviceConnectionError):
        device.measure_impedance()
    assert device.calls[-2:] == ["stop", "tone off"]
    device.start_acquisition()


def test_impedance_mode_switched_on_by_the_caller_stays_on(device: ScriptedDevice) -> None:
    """measure_impedance() leaves the mode as it found it."""
    device.connect()
    device.configure([config()])
    device.enable_impedance()
    device.measure_impedance()
    assert device.calls.count("tone on") == 1 and "tone off" not in device.calls


def test_impedance_needs_a_connected_configured_and_idle_device(device: ScriptedDevice) -> None:
    """Every wrong state is reported as such."""
    with pytest.raises(DeviceStateError, match="connect"):
        device.enable_impedance()
    with pytest.raises(DeviceStateError, match="connect"):
        device.measure_impedance()
    device.connect()
    with pytest.raises(DeviceStateError, match="configure"):
        device.measure_impedance()
    device.configure([config()])
    device.start_acquisition()
    with pytest.raises(DeviceStateError, match="stop_acquisition"):
        device.measure_impedance()


def test_driver_with_its_own_impedance_method(device: ScriptedDevice) -> None:
    """Results of a native measurement are mapped to names; unconfigured and unmeasurable channels are not."""
    device._measure_hardware_impedance = lambda num_blocks, tone_hz: {  # type: ignore[method-assign]
        0: 4200,
        1: float("nan"),
        2: 1.0,
    }
    device.connect()
    device.configure([config(0), config(2)])
    assert device.measure_impedance() == {"Ch0": 4200.0}


def test_impedance_of_a_device_that_does_not_support_it() -> None:
    """Unsupported impedance raises NotImplementedError, whether or not a driver uses the base class."""
    device = PluginDevice()
    for call in (device.enable_impedance, device.measure_impedance):
        with pytest.raises(NotImplementedError):
            call()
    minimal = MinimalDevice()
    for call in (minimal.enable_impedance, minimal.measure_impedance):
        with pytest.raises(NotImplementedError, match="Acme/Plugin"):
            call()
    with pytest.raises(NotImplementedError):
        device._set_hardware_impedance(True)


# --- Drivers written against the interface without the hooks -------------------


class PluginDevice(BaseAcquisitionDevice):
    """Plugin that overrides connect() and disconnect() itself, as the first version of the API asked.

    Attributes:
        applied: How often a configuration was sent to the "hardware".
    """

    def __init__(self) -> None:
        """Create the device with one channel."""
        super().__init__()
        self.applied = 0

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return a single EEG channel."""
        return DeviceCapabilities("Acme", "Plugin", {0: ChannelInfo(0, "Cz", "eeg")})

    def connect(self) -> None:
        """Do without the hook."""

    def disconnect(self) -> None:
        """Do without the hook."""
        self.stop_acquisition()

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Count the calls."""
        self.applied += 1

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Return a block that also holds a channel nobody asked for, as a list."""
        return SampleBlock(7, 1.0, 256, {0: [1.0, 2.0], 5: [0.0, 0.0]})


class MinimalDevice(AcquisitionDevice):
    """Device that implements the abstract interface without the base class."""

    capabilities = PluginDevice().capabilities  # the same as the other plugin's

    def connect(self) -> None:
        """Do nothing."""

    def disconnect(self) -> None:
        """Do nothing."""

    def configure(self, channels: Any, calibrations: Any = None) -> None:
        """Do nothing."""

    def start_acquisition(self) -> None:
        """Do nothing."""

    def stop_acquisition(self) -> None:
        """Do nothing."""

    def read_block(self, apply_dsp: bool = True, timeout_s: float = 1.5) -> SampleBlock:
        """Return an empty block that remembers the arguments."""
        return SampleBlock(0, timeout_s, 256, {}, metadata={"apply_dsp": apply_dsp})


def test_plugin_with_its_own_connect_still_works() -> None:
    """Older plugins get their configuration, start, and deliver the configured channels."""
    with PluginDevice() as device:
        device.configure([ChannelConfig(0, "Cz", 256)])
        device.start_acquisition()
        assert device.applied == 1
        block = device.read_block()
    assert set(block.channels) == {0}
    assert np.array_equal(block.channels[0], [1.0, 2.0])
    device.start_acquisition()
    assert device.applied == 1


def test_channel_missing_from_a_block_is_left_out() -> None:
    """A driver that has nothing for a channel does not break the others."""
    device = PluginDevice()
    device.configure([ChannelConfig(0, "Cz", 256)])
    device._read_raw_block = lambda timeout_s: SampleBlock(0, 0.0, 256, {})  # type: ignore[method-assign]
    device.start_acquisition()
    assert device.read_block().channels == {}


def test_default_stream_blocks_of_the_abstract_interface() -> None:
    """Devices without the base class get an iterator that passes the options on."""
    blocks = list(MinimalDevice().stream_blocks(max_blocks=2, apply_dsp=False, timeout_s=0.5))
    assert [(b.timestamp_s, b.metadata["apply_dsp"]) for b in blocks] == [(0.5, False)] * 2


@pytest.mark.parametrize("values", [{"channel_id": -1}, {"sample_rate": -1}])
def test_channel_config_rejects_negative_numbers(values: dict[str, int]) -> None:
    """A negative channel ID or rate is refused when the configuration is created."""
    with pytest.raises(DeviceConfigurationError):
        ChannelConfig(**{"channel_id": 0, "name": "x", **values})


def test_channels_are_found_by_name_whatever_the_case() -> None:
    """find_channel() ignores case and surrounding blanks, and returns None for unknown names."""
    caps = PluginDevice().capabilities
    assert caps.find_channel(" cZ ") is caps.channels[0]
    assert caps.find_channel("C3") is None


def test_scipy_is_loaded_only_when_a_filter_is_wanted() -> None:
    """Importing scipy takes seconds, so listing drivers and recording raw data must do without it."""
    script = """
import sys
from acquisition import ChannelConfig, create_device, list_drivers
list_drivers()
with create_device("simulator/psg") as device:
    device.configure([ChannelConfig(8, "C3", 256)])
    device.start_acquisition()
    device.read_block()
print("scipy" in sys.modules)
"""
    source = str(Path(acquisition.__file__).parents[1])
    done = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": source},
        stdout=subprocess.PIPE,
        text=True,
    )
    assert done.stdout.strip() == "False"
