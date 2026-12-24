"""Checks that a driver keeps every promise of :class:`acquisition.AcquisitionDevice`.

Each driver's tests run :func:`check_lifecycle`, :func:`check_every_rate`, and :func:`check_silent_link`
against a simulator or a loopback server that behaves like the device.
"""

from __future__ import annotations

import time

import numpy as np
import pytest

from acquisition import (
    AcquisitionDevice,
    ChannelConfig,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceStateError,
    DeviceTimeoutError,
    SampleBlock,
)
from acquisition.types import CHANNEL_KINDS

#: Host timing slack in seconds, generous because test machines can be busy.
SLACK_S: float = 1.0


def check_capabilities(caps: DeviceCapabilities) -> None:
    """Check that a capability sheet is complete and does not contradict itself."""
    assert caps.vendor and caps.model
    assert caps.blocks_per_second > 0
    assert caps.supported_rates and all(rate > 0 for rate in caps.supported_rates)
    for cid, info in caps.channels.items():
        assert info.id == cid
        assert info.name.strip()
        assert info.kind in CHANNEL_KINDS, info
        assert any(rate > 0 for rate in info.supported_rates), info
        assert min(info.supported_rates) >= 0, info
        if info.kind in ("eeg", "eog", "emg", "ecg"):
            assert info.unit == "V", info
        if info.supports_impedance:
            assert caps.supports_impedance, info
    names = [info.name.strip().lower() for info in caps.channels.values()]
    assert len(set(names)) == len(names), "channel names must be unique"
    if caps.channels and caps.supports_impedance:
        assert any(info.supports_impedance for info in caps.channels.values())


def fastest_montage(caps: DeviceCapabilities) -> list[ChannelConfig]:
    """Return a configuration of every channel at its highest rate."""
    return [ChannelConfig(info.id, info.name, max(info.supported_rates)) for info in caps.channels.values()]


def check_block(
    block: SampleBlock, configs: list[ChannelConfig], sequence: int, blocks_per_second: float
) -> None:
    """Check that one block is consistent in itself and matches the configuration.

    Args:
        block: Block as returned by :meth:`AcquisitionDevice.read_block`.
        configs: The enabled channels.
        sequence: Expected block number.
        blocks_per_second: Block rate that the device announces for this configuration.
    """
    assert block.sequence == sequence
    assert set(block.channels) == {cfg.channel_id for cfg in configs}
    durations = set()
    for cfg in configs:
        x = block.channels[cfg.channel_id]
        assert isinstance(x, np.ndarray) and x.ndim == 1 and x.dtype == np.float64, cfg
        assert cfg.sample_rate <= block.sample_rate, "sample_rate must be the master rate"
        durations.add(round(len(x) / cfg.sample_rate, 9))
    assert len(durations) == 1, f"channels cover different lengths of time: {durations}"
    (duration_s,) = durations
    assert duration_s * blocks_per_second == pytest.approx(1, rel=1e-6), "blocks_per_second is wrong"
    for event in block.triggers:
        if event.sample_index is not None:
            assert 0 <= event.sample_index < duration_s * block.sample_rate
            expected_ms = (block.timestamp_s + event.sample_index / block.sample_rate) * 1000
            assert abs(event.timestamp_ms - expected_ms) <= 1
    counts = [block.metadata.get(key) for key in ("dropped_samples", "dropped_samples_total")]
    assert counts == [None, None] or all(isinstance(n, int) and n >= 0 for n in counts), counts


def check_lifecycle(
    device: AcquisitionDevice,
    configs: list[ChannelConfig] | None = None,
    *,
    blocks: int = 3,
    timeout_s: float = 5.0,
    reconnects: bool = True,
) -> list[SampleBlock]:
    """Take a device through its whole life and check every step.

    Args:
        device: Device that is not connected yet.
        configs: Enabled channels to use; by default every channel at its highest rate.
        blocks: Number of blocks to read in the first acquisition.
        timeout_s: Time in seconds that each block may take.
        reconnects: Whether the other end accepts a second connection.

    Returns:
        The blocks of the first acquisition.
    """
    with pytest.raises(DeviceStateError):
        device.start_acquisition()
    with pytest.raises(DeviceStateError):
        device.read_block()
    device.stop_acquisition()
    device.disconnect()

    device.connect()
    device.connect()
    caps = device.capabilities
    check_capabilities(caps)
    with pytest.raises(DeviceStateError):
        device.start_acquisition()

    configs = fastest_montage(caps) if configs is None else configs
    device.configure(configs)
    first = configs[0]
    impossible_hz = max(caps.channels[first.channel_id].supported_rates) + 1
    with pytest.raises(DeviceConfigurationError):
        device.configure([ChannelConfig(first.channel_id, first.name, impossible_hz)])
    with pytest.raises(DeviceStateError):
        device.read_block()

    block_rate = device.capabilities.blocks_per_second
    started_s = time.monotonic()
    device.start_acquisition()
    received = [device.read_block(apply_dsp=False, timeout_s=timeout_s) for _ in range(blocks)]
    device.start_acquisition()
    for sequence, block in enumerate(received):
        check_block(block, configs, sequence, block_rate)
    times = [block.timestamp_s for block in received]
    assert times == sorted(times)
    assert started_s - SLACK_S <= times[0], "timestamps must be on the clock of time.monotonic()"
    totals = [block.metadata.get("dropped_samples_total") for block in received]
    if totals[0] is not None:
        assert totals == list(np.cumsum([block.metadata["dropped_samples"] for block in received]))

    with pytest.raises(DeviceStateError):
        device.configure(configs)
    with pytest.raises(DeviceStateError if caps.supports_impedance else NotImplementedError):
        device.measure_impedance()
    device.stop_acquisition()
    device.stop_acquisition()
    with pytest.raises(DeviceStateError):
        device.read_block()
    with pytest.raises(DeviceStateError):
        device.stream_blocks()

    device.start_acquisition()
    check_block(device.read_block(apply_dsp=False, timeout_s=timeout_s), configs, 0, block_rate)
    device.disconnect()
    device.disconnect()
    with pytest.raises(DeviceStateError):
        device.read_block()
    if reconnects:
        device.connect()
        device.start_acquisition()
        check_block(device.read_block(apply_dsp=False, timeout_s=timeout_s), configs, 0, block_rate)
        device.disconnect()
    return received


def check_every_rate(device: AcquisitionDevice, timeout_s: float = 5.0) -> None:
    """Check that the device delivers every rate that it advertises, for every channel.

    Args:
        device: Connected device that is not acquiring. It is left like that.
        timeout_s: Time in seconds that each block may take.
    """
    channels = device.capabilities.channels.values()
    rates = sorted({rate for info in channels for rate in info.supported_rates if rate})
    assert rates
    for rate in rates:
        configs = [
            ChannelConfig(info.id, info.name, rate) for info in channels if rate in info.supported_rates
        ]
        device.configure(configs)
        device.start_acquisition()
        block = device.read_block(apply_dsp=False, timeout_s=timeout_s)
        check_block(block, configs, 0, device.capabilities.blocks_per_second)
        device.stop_acquisition()


def check_silent_link(device: AcquisitionDevice, timeout_s: float = 0.4) -> None:
    """Check that a read gives up in time while acquisition runs but the device sends nothing.

    Args:
        device: Device that is acquiring.
        timeout_s: Timeout to test with, in seconds.
    """
    for _ in range(2):
        began_s = time.monotonic()
        with pytest.raises(DeviceTimeoutError):
            device.read_block(timeout_s=timeout_s)
        waited_s = time.monotonic() - began_s
        assert timeout_s * 0.5 <= waited_s <= timeout_s + SLACK_S
