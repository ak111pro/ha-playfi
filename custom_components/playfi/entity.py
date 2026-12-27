"""Shared entity base for Play-Fi devices."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .protocol import PlayFiDevice


class PlayFiEntity(CoordinatorEntity[PlayFiCoordinator]):
    """Base entity bound to one discovered Play-Fi device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator)
        self._deviceid = deviceid
        device = coordinator.devices[deviceid]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, deviceid)},
            name=device.name or f"Play-Fi {deviceid[:8]}",
            manufacturer=str(device.fields.get("partnerid", "")) or "DTS Play-Fi",
            model=str(device.fields.get("productname", "")) or None,
            sw_version=_sw_version(device),
            hw_version=_field(device, "hwrev"),
        )

    @property
    def _device(self) -> PlayFiDevice | None:
        return self.coordinator.devices.get(self._deviceid)

    @property
    def available(self) -> bool:
        return super().available and self._device is not None


def _field(device: PlayFiDevice, key: str) -> str | None:
    value = device.fields.get(key)
    return value.strip() or None if isinstance(value, str) else None


def _sw_version(device: PlayFiDevice) -> str | None:
    """Firmware as the Play-Fi app's About page shows it: CAP version plus the MCU version.

    The MCU part is left out when the device has none (the TV announces "0.000").
    """
    cap = _field(device, "capricaversion")
    mcu = _field(device, "mcuversion")
    if mcu and mcu.strip("0.") == "":
        mcu = None
    if cap and mcu:
        return f"{cap} (MCU {mcu})"
    return cap or (f"MCU {mcu}" if mcu else None)


def pair_device_info(coordinator: PlayFiCoordinator, key: str) -> DeviceInfo:
    """Group all entities for this pair under the same device."""
    return DeviceInfo(
        identifiers={(DOMAIN, key)},
        name=coordinator.pair_name(key),
        manufacturer="DTS Play-Fi",
        model="Stereo pair",
    )


@callback
def async_add_per_pair(
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    *factories: Callable[[PlayFiCoordinator, str], Entity],
) -> None:
    """Register each pair once, including pairs discovered after setup."""
    coordinator: PlayFiCoordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_pairs() -> None:
        new = [key for key in coordinator.stereo_pairs if key not in added]
        added.update(new)
        if new:
            async_add_entities(factory(coordinator, key) for key in new for factory in factories)

    _add_new_pairs()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_pairs))


@callback
def async_add_per_device(
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[PlayFiCoordinator, str], PlayFiEntity],
    include: Callable[[PlayFiDevice], bool] | None = None,
) -> None:
    """Add one entity per device now, and for every device that shows up later.

    With `include`, a device only gets the entity once it qualifies (e.g. is on Wi-Fi).
    """
    coordinator: PlayFiCoordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_devices() -> None:
        new = [
            deviceid
            for deviceid, device in coordinator.devices.items()
            if deviceid not in added and (include is None or include(device))
        ]
        added.update(new)
        if new:
            async_add_entities(factory(coordinator, deviceid) for deviceid in new)

    _add_new_devices()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_devices))
