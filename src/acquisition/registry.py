"""Plugin registry for vendor- and model-agnostic hardware substitution.

External vendor packages can register drivers automatically by declaring Python
entry points under the ``brainbox.drivers`` (or ``compumedics.drivers``) group,
or programmatically via :func:`register_driver`.
"""

from __future__ import annotations

import importlib.metadata
import inspect
from dataclasses import dataclass
from typing import Any, Callable

from .interface import AcquisitionDevice
from .types import DeviceConfigurationError, DeviceNotFoundError

#: Anything that returns a device when called with the driver's options, usually the adapter class.
DriverFactory = Callable[..., AcquisitionDevice]
#: Entry-point groups that are searched for plugins.
ENTRYPOINT_GROUPS: tuple[str, ...] = ("brainbox.drivers", "compumedics.drivers")
#: Options that mean the same for every driver, with the parameter names some constructors use instead.
OPTION_ALIASES: dict[str, tuple[str, ...]] = {
    "host": ("tcp_host", "ip_address"),
    "port": ("tcp_port", "ip_port", "control_port", "register_port"),
    "timeout_s": ("timeout",),
}


@dataclass(frozen=True)
class DriverRegistration:
    """Metadata describing a registered hardware driver.

    Attributes:
        key: Normalized ``vendor/model`` lookup key (lowercase).
        vendor: Human-readable vendor name.
        model: Human-readable hardware model name.
        factory: Callable returning an :class:`AcquisitionDevice` instance.
        description: Short description of the driver and transport.
    """

    key: str
    vendor: str
    model: str
    factory: DriverFactory
    description: str = ""


class _PluginFactory:
    """Driver factory that imports its plugin only when a device is created.

    Listing drivers therefore stays fast, and a plugin that cannot be imported harms no other driver.
    """

    def __init__(self, key: str, entry_point: Any) -> None:
        """Remember where the driver is.

        Args:
            key: Driver key for error messages.
            entry_point: ``importlib.metadata.EntryPoint`` of the plugin.
        """
        self._key = key
        self._entry_point = entry_point

    def load(self) -> DriverFactory:
        """Import the plugin and return its own factory.

        Raises:
            DeviceNotFoundError: If the import fails.
        """
        try:
            factory: DriverFactory = self._entry_point.load()
        except Exception as exc:
            raise DeviceNotFoundError(
                f"Driver '{self._key}' cannot be loaded from {self._entry_point.value}: {exc}"
            ) from exc
        return factory

    def __call__(self, **options: Any) -> AcquisitionDevice:
        """Import the plugin and create a device with ``options``."""
        return self.load()(**options)


def _match_options(key: str, factory: DriverFactory, options: dict[str, Any]) -> dict[str, Any]:
    """Translate the names in :data:`OPTION_ALIASES` to those of the driver.

    Args:
        key: Driver key for error messages.
        factory: Factory that will be called with the result.
        options: Options as given by the user.

    Raises:
        DeviceConfigurationError: If the driver does not have one of the options.
    """
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return options  # some callables written in C do not tell
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return options
    matched: dict[str, Any] = {}
    for name, value in options.items():
        candidates = [n for n in (name, *OPTION_ALIASES.get(name, ())) if n in parameters]
        if not candidates:
            accepted = ", ".join(parameters) or "none"
            raise DeviceConfigurationError(f"Driver '{key}' has no option '{name}'. Its options: {accepted}")
        if candidates[0] in matched:
            raise DeviceConfigurationError(
                f"Driver '{key}': '{name}' and '{candidates[0]}' are the same option"
            )
        matched[candidates[0]] = value
    return matched


class DeviceRegistry:
    """Registry mapping ``vendor/model`` keys to :class:`AcquisitionDevice` factories."""

    def __init__(self) -> None:
        """Initialize an empty driver registry."""
        self._drivers: dict[str, DriverRegistration] = {}
        self._entrypoints_loaded: bool = False

    def register(
        self,
        key: str,
        factory: DriverFactory,
        *,
        vendor: str,
        model: str,
        description: str = "",
        replace: bool = True,
    ) -> None:
        """Register a hardware driver factory under ``key``.

        Args:
            key: Lookup key, conventionally ``"<vendor>/<model>"``.
            factory: Callable producing an :class:`AcquisitionDevice`.
            vendor: Manufacturer name.
            model: Hardware model name.
            description: Optional human-readable description.
            replace: When ``False``, raises :class:`ValueError` if ``key`` exists.
        """
        norm = key.strip().lower()
        if not replace and norm in self._drivers:
            raise ValueError(f"Driver '{norm}' is already registered")
        self._drivers[norm] = DriverRegistration(
            key=norm,
            vendor=vendor,
            model=model,
            factory=factory,
            description=description,
        )

    def unregister(self, key: str) -> None:
        """Remove a previously registered driver key if present."""
        self._drivers.pop(key.strip().lower(), None)

    def load_entry_points(self) -> None:
        """Discover external vendor drivers installed via Python entry points.

        The plugins are not imported yet. A key that is already registered is left alone.
        """
        if self._entrypoints_loaded:
            return
        self._entrypoints_loaded = True
        for group in ENTRYPOINT_GROUPS:
            try:
                eps = importlib.metadata.entry_points(group=group)
            except TypeError:
                eps = importlib.metadata.entry_points().get(group, ())  # type: ignore[assignment]
            for ep in eps:
                key = ep.name.strip().lower()
                if key in self._drivers:
                    continue
                vendor, _, model = key.partition("/")
                self.register(
                    key,
                    _PluginFactory(key, ep),
                    vendor=vendor or "external",
                    model=model or key,
                    description=f"Entry-point driver ({ep.value})",
                    replace=False,
                )

    def list_drivers(self) -> list[DriverRegistration]:
        """Return all registered drivers sorted alphabetically by key."""
        self.load_entry_points()
        return sorted(self._drivers.values(), key=lambda d: d.key)

    def get(self, key: str) -> DriverRegistration:
        """Look up a :class:`DriverRegistration` by key.

        Raises:
            DeviceNotFoundError: If ``key`` is not registered.
        """
        self.load_entry_points()
        norm = key.strip().lower()
        if norm not in self._drivers:
            available = ", ".join(sorted(self._drivers)) or "(none)"
            raise DeviceNotFoundError(f"Unknown hardware driver '{key}'. Available drivers: {available}")
        return self._drivers[norm]

    def create(self, key: str, **kwargs: Any) -> AcquisitionDevice:
        """Instantiate an :class:`AcquisitionDevice` for ``key`` with ``kwargs``.

        Args:
            key: Driver key, not case-sensitive.
            **kwargs: Options of the driver. The names in :data:`OPTION_ALIASES` work for every driver that
                has such an option, whatever its constructor calls it.

        Raises:
            DeviceNotFoundError: If ``key`` is not registered or its plugin cannot be imported.
            DeviceConfigurationError: If the driver does not have one of the options.
        """
        reg = self.get(key)
        factory = reg.factory.load() if isinstance(reg.factory, _PluginFactory) else reg.factory
        return factory(**_match_options(reg.key, factory, kwargs))


#: Registry behind the functions below. It holds the built-in drivers and all installed plugins.
default_registry = DeviceRegistry()


def register_driver(
    key: str,
    factory: DriverFactory,
    *,
    vendor: str,
    model: str,
    description: str = "",
    replace: bool = True,
) -> None:
    """Register a driver factory in the global :data:`default_registry`.

    Args:
        key: Lookup key, conventionally ``"<vendor>/<model>"``.
        factory: Callable producing an :class:`AcquisitionDevice`.
        vendor: Manufacturer name.
        model: Hardware model name.
        description: Optional human-readable description.
        replace: When ``False``, raises :class:`ValueError` if ``key`` exists.
    """
    default_registry.register(
        key, factory, vendor=vendor, model=model, description=description, replace=replace
    )


def unregister_driver(key: str) -> None:
    """Remove a driver from the global :data:`default_registry`."""
    default_registry.unregister(key)


def list_drivers() -> list[DriverRegistration]:
    """List all drivers registered in the global :data:`default_registry`."""
    return default_registry.list_drivers()


def create_device(key: str, **kwargs: Any) -> AcquisitionDevice:
    """Instantiate an :class:`AcquisitionDevice` from the global :data:`default_registry`.

    Args:
        key: Driver key, not case-sensitive.
        **kwargs: Options of the driver, as for :meth:`DeviceRegistry.create`.

    Raises:
        DeviceNotFoundError: If ``key`` is not registered or its plugin cannot be imported.
        DeviceConfigurationError: If the driver does not have one of the options.
    """
    return default_registry.create(key, **kwargs)
