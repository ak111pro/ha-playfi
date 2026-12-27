"""The DTS Play-Fi integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_BROADCAST_TARGETS,
    CONF_LISTEN_PORT,
    DEFAULT_BROADCAST_TARGETS,
    DEFAULT_LISTEN_PORT,
    DOMAIN,
)
from .coordinator import PlayFiCoordinator
from .credentials import (
    async_remove_managed_credentials,
    mark_credentials_closing,
)
from .discovery import AnnounceDiscovery
from .services import async_setup_services

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type PlayFiConfigEntry = ConfigEntry[PlayFiCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services once (they look up the entry from the entity)."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PlayFiConfigEntry) -> bool:
    targets = entry.data.get(CONF_BROADCAST_TARGETS, DEFAULT_BROADCAST_TARGETS)
    port = entry.data.get(CONF_LISTEN_PORT, DEFAULT_LISTEN_PORT)
    discovery = AnnounceDiscovery(targets, port)
    try:
        await discovery.start()
    except OSError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = PlayFiCoordinator(hass, entry, discovery)
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        await discovery.stop()
        raise
    entry.runtime_data = coordinator
    try:
        await coordinator.status_listener.start()
    except OSError as err:
        # Still works without it: the announce poll every 60 s keeps the state current.
        _LOGGER.warning("Play-Fi status broadcasts unavailable (UDP %s): %s", 10102, err)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PlayFiConfigEntry) -> bool:
    # Setup may have failed before the coordinator was assigned.
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    unload_ok = False
    try:
        await coordinator.async_quiesce_local_media()
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    finally:
        if not unload_ok:
            coordinator.allow_local_media_requests()
    if unload_ok:
        await coordinator.async_shutdown()
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: PlayFiConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow deleting a device the speakers no longer announce (e.g. an old stereo pair)."""
    coordinator = entry.runtime_data
    known = set(coordinator.devices) | set(coordinator.stereo_pairs)
    return not any(
        domain == DOMAIN and ident in known for domain, ident in device_entry.identifiers
    )


async def async_remove_entry(hass: HomeAssistant, entry: PlayFiConfigEntry) -> None:
    """HA may call this even after unload failed; quiesce before removing uploads."""
    mark_credentials_closing(hass, entry.entry_id)
    try:
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is not None:
            await coordinator.async_quiesce_local_media()
        await async_remove_managed_credentials(hass, entry.entry_id)
    except Exception:  # Cleanup failure retains private files instead of breaking active senders.
        _LOGGER.warning("Uploaded playback credentials could not be removed")
