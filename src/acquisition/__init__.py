"""Top-level vendor- and model-agnostic physiological hardware acquisition package.

Exposes:
  * :class:`AcquisitionDevice` & :class:`BaseAcquisitionDevice` abstract interfaces
  * :class:`DeviceRegistry` / :func:`create_device` / :func:`register_driver` plugin system
  * Strongly typed domain models (:class:`DeviceCapabilities`, :class:`ChannelInfo`,
    :class:`ChannelConfig`, :class:`SampleBlock`, :class:`TriggerEvent`)
"""

from ._builtin import register_builtin_drivers
from .interface import (
    AcquisitionDevice,
    BaseAcquisitionDevice,
    BlockFilter,
    CalibrationTransform,
)
from .registry import (
    DeviceRegistry,
    DriverFactory,
    DriverRegistration,
    create_device,
    default_registry,
    list_drivers,
    register_driver,
    unregister_driver,
)
from .types import (
    CHANNEL_KINDS,
    AcquisitionError,
    BodyPosition,
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceConnectionError,
    DeviceNotFoundError,
    DeviceStateError,
    DeviceTimeoutError,
    OximeterStatus,
    SampleBlock,
    TriggerEvent,
)

register_builtin_drivers(default_registry)

__all__ = [
    "AcquisitionDevice",
    "AcquisitionError",
    "BaseAcquisitionDevice",
    "BlockFilter",
    "BodyPosition",
    "CHANNEL_KINDS",
    "CalibrationTransform",
    "ChannelConfig",
    "ChannelInfo",
    "DeviceCapabilities",
    "DeviceConfigurationError",
    "DeviceConnectionError",
    "DeviceNotFoundError",
    "DeviceRegistry",
    "DeviceStateError",
    "DeviceTimeoutError",
    "DriverFactory",
    "DriverRegistration",
    "OximeterStatus",
    "SampleBlock",
    "TriggerEvent",
    "create_device",
    "default_registry",
    "list_drivers",
    "register_driver",
    "unregister_driver",
]
