"""Plugin registry for vendor- and model-agnostic hardware substitution.

External vendor packages can register drivers automatically by declaring Python
entry points under the ``brainbox.drivers`` (or ``compumedics.drivers``) group,
or programmatically via :func:`register_driver`.
"""

from __future__ import annotations

import importlib.metadata
from dataclasses import dataclass
from typing import Any, Callable

from .interface import AcquisitionDevice
from .types import DeviceNotFoundError

DriverFactory = Callable[..., AcquisitionDevice]
ENTRYPOINT_GROUPS: tuple[str, ...] = ("brainbox.drivers", "compumedics.drivers")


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
        """Discover external vendor drivers installed via Python entry points."""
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
                factory = ep.load()
                vendor, _, model = key.partition("/")
                self.register(
                    key,
                    factory,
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
            raise DeviceNotFoundError(
                f"Unknown hardware driver '{key}'. Available drivers: {available}"
            )
        return self._drivers[norm]

    def create(self, key: str, **kwargs: Any) -> AcquisitionDevice:
        """Instantiate an :class:`AcquisitionDevice` for ``key`` with ``kwargs``."""
        reg = self.get(key)
        return reg.factory(**kwargs)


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
    """Register a driver factory in the global :data:`default_registry`."""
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
    """Instantiate an :class:`AcquisitionDevice` from the global :data:`default_registry`."""
    return default_registry.create(key, **kwargs)
