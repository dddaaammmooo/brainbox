"""Tests for :mod:`acquisition.registry`: driver lookup, options, and plugins."""

from __future__ import annotations

import importlib.metadata
from typing import Any

import pytest

from acquisition import (
    DeviceConfigurationError,
    DeviceNotFoundError,
    DeviceRegistry,
    create_device,
    list_drivers,
    register_driver,
    unregister_driver,
)
from acquisition.simulator.psg import SimulatedPSGAdapter


class Recorder:
    """Stand-in for a device that remembers how it was created."""

    def __init__(self, tcp_host: str = "", tcp_port: int = 0, gain: int = 1) -> None:
        """Store the options."""
        self.options = (tcp_host, tcp_port, gain)


@pytest.fixture
def registry() -> Any:
    """Return a registry with one driver and no plugins.

    It is not typed, because most drivers in these tests are no devices.
    """
    registry: Any = DeviceRegistry()
    registry._entrypoints_loaded = True
    registry.register(" Acme/One ", Recorder, vendor="Acme", model="One", description="First")
    return registry


def install_plugins(monkeypatch: pytest.MonkeyPatch, *entry_points: importlib.metadata.EntryPoint) -> None:
    """Pretend that packages with these entry points are installed."""
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group: tuple(ep for ep in entry_points if ep.group == group),
    )


# --- Lookup --------------------------------------------------------------------


def test_keys_ignore_case_and_blanks(registry: Any) -> None:
    """Keys are stored in lower case and found however they are written."""
    driver = registry.get("ACME/one ")
    assert (driver.key, driver.vendor, driver.model, driver.description) == (
        "acme/one",
        "Acme",
        "One",
        "First",
    )


def test_unknown_driver_lists_the_known_ones(registry: Any) -> None:
    """The message helps with a typing error, also when there are no drivers at all."""
    registry.register("acme/a", Recorder, vendor="Acme", model="A")
    with pytest.raises(DeviceNotFoundError, match=r"'acme/two'.*: acme/a, acme/one$"):
        registry.create("acme/two")
    registry.unregister("ACME/One")
    registry.unregister("acme/a")
    registry.unregister("acme/a")
    with pytest.raises(DeviceNotFoundError, match=r"\(none\)"):
        registry.get("acme/one")


def test_drivers_are_listed_in_order(registry: Any) -> None:
    """The list is sorted by key."""
    registry.register("acme/a", Recorder, vendor="Acme", model="A")
    assert [driver.key for driver in registry.list_drivers()] == ["acme/a", "acme/one"]


def test_registering_a_key_again(registry: Any) -> None:
    """A driver can be replaced, unless the caller asks for protection."""
    registry.register("acme/one", Recorder, vendor="Acme", model="Two")
    assert registry.get("acme/one").model == "Two"
    with pytest.raises(ValueError, match="'acme/one' is already registered"):
        registry.register("acme/one", Recorder, vendor="Acme", model="Three", replace=False)
    assert registry.get("acme/one").model == "Two"


def test_module_functions_use_the_global_registry() -> None:
    """register_driver(), create_device(), list_drivers(), and unregister_driver() belong together."""
    register_driver("acme/global", SimulatedPSGAdapter, vendor="Acme", model="Global", description="Test")
    try:
        assert isinstance(create_device("acme/global", seed=1), SimulatedPSGAdapter)
        assert "acme/global" in [driver.key for driver in list_drivers()]
        with pytest.raises(ValueError, match="already registered"):
            register_driver("acme/global", SimulatedPSGAdapter, vendor="Acme", model="Global", replace=False)
        register_driver("acme/global", SimulatedPSGAdapter, vendor="Acme", model="Replaced")
        assert "Replaced" in [driver.model for driver in list_drivers()]
    finally:
        unregister_driver("acme/global")
    assert "acme/global" not in [driver.key for driver in list_drivers()]


# --- Options ---------------------------------------------------------------------


def created_with(registry: Any, **options: Any) -> tuple[Any, ...]:
    """Return the options that arrive in the constructor of ``acme/one``."""
    return registry.create("acme/one", **options).options


def test_common_options_work_whatever_the_driver_calls_them(registry: Any) -> None:
    """Common options are translated; the driver's own names still work."""
    assert created_with(registry, host="10.0.0.2", port=99, gain=3) == ("10.0.0.2", 99, 3)
    assert created_with(registry, tcp_host="10.0.0.2", tcp_port=99) == ("10.0.0.2", 99, 1)
    registry.register("acme/slow", lambda timeout=1.0: timeout, vendor="Acme", model="Slow")
    assert registry.create("acme/slow", timeout_s=7.5) == 7.5


@pytest.mark.parametrize("options", [{"host": "a", "tcp_host": "b"}, {"tcp_host": "b", "host": "a"}])
def test_same_option_under_two_names_is_refused(registry: Any, options: dict[str, str]) -> None:
    """Nobody has to guess which of the two wins."""
    with pytest.raises(DeviceConfigurationError, match="are the same option"):
        registry.create("acme/one", **options)


def test_unknown_option_is_explained(registry: Any) -> None:
    """The message names the driver, the option, and what would have been accepted."""
    with pytest.raises(
        DeviceConfigurationError, match="'acme/one' has no option 'speed'.*tcp_host, tcp_port, gain"
    ):
        registry.create("acme/one", speed=1)
    registry.register("acme/plain", lambda: Recorder(), vendor="Acme", model="Plain")
    with pytest.raises(DeviceConfigurationError, match="Its options: none"):
        registry.create("acme/plain", port=1)


def test_factories_that_take_anything_get_the_options_as_they_are(registry: Any) -> None:
    """Options are only translated if the factory's signature can be read and is closed."""
    seen: dict[str, Any] = {}
    registry.register("acme/open", lambda **options: seen.update(options), vendor="Acme", model="Open")
    registry.create("acme/open", host="a", colour="red")
    assert seen == {"host": "a", "colour": "red"}
    registry.register("acme/c", dict, vendor="Acme", model="C")
    assert registry.create("acme/c", host="a") == {"host": "a"}


# --- Plugins ------------------------------------------------------------------------

#: Plugin that works.
GOOD = importlib.metadata.EntryPoint(
    "Acme/Good", "acquisition.simulator.psg:SimulatedPSGAdapter", "brainbox.drivers"
)
#: Plugin whose package is missing.
BROKEN = importlib.metadata.EntryPoint("broken", "no_such_package:Device", "compumedics.drivers")


def test_plugins_of_both_groups_are_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendor and model come from the key; a key without a slash is an external vendor's model."""
    install_plugins(monkeypatch, GOOD, BROKEN)
    drivers = {driver.key: driver for driver in DeviceRegistry().list_drivers()}
    assert (drivers["acme/good"].vendor, drivers["acme/good"].model) == ("acme", "good")
    assert "SimulatedPSGAdapter" in drivers["acme/good"].description
    assert (drivers["broken"].vendor, drivers["broken"].model) == ("broken", "broken")


def test_plugin_is_created_with_checked_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plugins get the same treatment as built-in drivers, also through their registration."""
    install_plugins(monkeypatch, GOOD)
    registry = DeviceRegistry()
    assert isinstance(registry.create("acme/good", seed=3), SimulatedPSGAdapter)
    assert isinstance(registry.get("acme/good").factory(seed=3), SimulatedPSGAdapter)
    with pytest.raises(DeviceConfigurationError, match="no option 'speed'"):
        registry.create("acme/good", speed=1)


def test_broken_plugin_harms_nobody_else(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only creating the broken driver fails, and the message says why."""
    install_plugins(monkeypatch, BROKEN, GOOD)
    registry = DeviceRegistry()
    assert len(registry.list_drivers()) == 2
    assert isinstance(registry.create("acme/good"), SimulatedPSGAdapter)
    with pytest.raises(
        DeviceNotFoundError, match="'broken' cannot be loaded from no_such_package:Device: No module"
    ):
        registry.create("broken")


def test_plugin_does_not_replace_a_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the program registered itself has priority; installed plugins are looked up only once."""
    install_plugins(monkeypatch, GOOD)
    registry = DeviceRegistry()
    registry.register("acme/good", Recorder, vendor="Acme", model="Good")
    assert isinstance(registry.create("acme/good"), Recorder)
    install_plugins(monkeypatch, GOOD, BROKEN)
    assert [driver.key for driver in registry.list_drivers()] == ["acme/good"]


def test_plugins_on_python_39(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.9 returns a dictionary and does not accept a group."""
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda: {"brainbox.drivers": (GOOD,)})
    assert [driver.key for driver in DeviceRegistry().list_drivers()] == ["acme/good"]
