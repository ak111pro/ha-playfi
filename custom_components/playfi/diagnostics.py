"""Diagnostics: the last announced fields of every Play-Fi device (addresses redacted)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import PlayFiConfigEntry

TO_REDACT = {
    # Track fields may also appear at the top level or inside a vendor element.
    "metadata",
    "imageurl",
    "trackname",
    "artist",
    "album",
    "station",
    "ipaddress",
    "paired",
    "bluetoothmac",
    "bluetoothconnectedmac",
    "macaddress",
    "ssid",
    "broadcast_targets",
    "vendor_cert",
    "vendor_key",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PlayFiConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "stereo_pairs": coordinator.stereo_pairs,
        "devices": {
            deviceid: async_redact_data(device.fields, TO_REDACT)
            for deviceid, device in coordinator.devices.items()
        },
    }
