"""Checks that every built-in driver has to pass without its hardware or optional packages."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import acquisition
from acquisition import (
    AcquisitionDevice,
    BaseAcquisitionDevice,
    DeviceRegistry,
    DeviceStateError,
)
from acquisition._builtin import register_builtin_drivers
from device_contract import check_capabilities

#: The built-in drivers.
REGISTRY = DeviceRegistry()
REGISTRY._entrypoints_loaded = True  # plugins that happen to be installed are not our business
register_builtin_drivers(REGISTRY)
#: Key of every built-in driver.
KEYS = [driver.key for driver in REGISTRY.list_drivers()]

#: Packages that only some drivers need. Everything else has to work without them.
OPTIONAL_PACKAGES = ("bleak", "brainflow", "explorepy", "pylsl", "serial", "usb", "websockets")

#: Drivers that are reached through a network address.
NETWORK_DRIVERS = (
    "biosemi/activetwo",
    "brainflow/board",
    "brainvision/rda",
    "compumedics/grael",
    "compumedics/neuvo",
    "compumedics/siesta",
    "freeeeg/freeeeg32",
    "gtec/unicorn",
    "mentalab/explore",
    "openbci/cyton",
    "plux/bitalino",
)

#: Methods in which :class:`BaseAcquisitionDevice` guarantees the behaviour that all drivers share.
SHARED_METHODS = (
    "active_configs",
    "configure",
    "connect",
    "disconnect",
    "enable_impedance",
    "measure_impedance",
    "read_block",
    "start_acquisition",
    "stop_acquisition",
    "stream_blocks",
)


@pytest.fixture(params=KEYS)
def key(request: pytest.FixtureRequest) -> str:
    """Return the key of each built-in driver in turn."""
    return str(request.param)


@pytest.fixture
def device(key: str) -> AcquisitionDevice:
    """Return each driver with its default options, not connected."""
    return REGISTRY.create(key)


def test_core_works_without_optional_packages() -> None:
    """All drivers can be listed, created, and asked for their capabilities after a plain installation."""
    script = f"""
import sys
sys.modules.update(dict.fromkeys({OPTIONAL_PACKAGES}))
from acquisition import create_device, list_drivers
for driver in list_drivers():
    create_device(driver.key).capabilities
print("ok")
"""
    environment = {**os.environ, "PYTHONPATH": str(Path(acquisition.__file__).parents[1])}
    done = subprocess.run([sys.executable, "-c", script], env=environment, stdout=subprocess.PIPE, text=True)
    assert done.stdout.strip() == "ok"


def test_key_is_the_path_of_the_package(key: str) -> None:
    """``vendor/model`` is found in ``acquisition.vendor.model``, which exports the adapter."""
    driver = REGISTRY.get(key)
    package = importlib.import_module("acquisition." + key.replace("/", "."))
    assert driver.factory in vars(package).values()
    assert driver.description


def test_capabilities_are_complete(device: AcquisitionDevice) -> None:
    """What a driver says about itself before connecting is complete and free of contradictions."""
    check_capabilities(device.capabilities)


def test_drivers_leave_the_shared_behaviour_to_the_base_class(key: str) -> None:
    """Drivers fill in the hooks; they do not replace the methods that applications call."""
    factory = REGISTRY.get(key).factory
    assert isinstance(factory, type) and issubclass(factory, BaseAcquisitionDevice)
    own = [
        cls
        for cls in factory.__mro__
        if cls.__module__.startswith("acquisition.") and cls is not BaseAcquisitionDevice
    ]
    own = own[: own.index(AcquisitionDevice)]
    assert [name for cls in own for name in SHARED_METHODS if name in vars(cls)] == []


def test_use_before_connecting_is_refused(device: AcquisitionDevice) -> None:
    """Nothing touches the hardware before connect(), and stopping or disconnecting is always allowed."""
    for call in (device.start_acquisition, device.read_block, device.stream_blocks):
        with pytest.raises(DeviceStateError):
            call()
    supported = device.capabilities.supports_impedance
    for call in (device.measure_impedance, device.enable_impedance):
        with pytest.raises(DeviceStateError if supported else NotImplementedError):
            call()
    device.stop_acquisition()
    device.disconnect()


@pytest.mark.parametrize("key", NETWORK_DRIVERS)
def test_network_drivers_take_the_common_options(key: str) -> None:
    """The same options work for each of them, whatever the constructor calls its parameters."""
    REGISTRY.create(key, host="192.0.2.1", port=1234)
