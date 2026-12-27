"""Config flow for DTS Play-Fi."""

from __future__ import annotations

import ipaddress
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_FRIENDLY_NAME, SsdpServiceInfo
from homeassistant.setup import async_setup_component

from .const import (
    CONF_BROADCAST_TARGETS,
    CONF_LISTEN_PORT,
    CONF_VENDOR_CERT,
    CONF_VENDOR_KEY,
    DEFAULT_BROADCAST_TARGETS,
    DEFAULT_LISTEN_PORT,
    DOMAIN,
    POLL_WINDOW,
)
from .credentials import (
    CredentialError,
    async_import_uploaded_pair,
    async_run_credential_job,
    check_tls_connection,
    validate_paths,
)
from .discovery import AnnounceDiscovery

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        # A plain text field (comma-separated): list validators cannot be shown as a UI form.
        vol.Optional(CONF_BROADCAST_TARGETS, default=", ".join(DEFAULT_BROADCAST_TARGETS)): str,
        vol.Optional(CONF_LISTEN_PORT, default=DEFAULT_LISTEN_PORT): cv.port,
        # Optional user-supplied file paths for speakers that require client authentication.
        vol.Optional(CONF_VENDOR_CERT, default=""): str,
        vol.Optional(CONF_VENDOR_KEY, default=""): str,
    }
)


class PlayFiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up Play-Fi (one entry per Home Assistant: discovery covers the whole LAN)."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PlayFiOptionsFlow()

    async def async_step_ssdp(self, discovery_info: SsdpServiceInfo) -> ConfigFlowResult:
        """A Play-Fi speaker (UPnP manufacturer "Phorus") was seen: offer the setup.

        The entry covers the whole LAN, so the found speaker only names the offer; the setup
        form (the same as the manual one) is the confirmation.
        """
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        name = discovery_info.upnp.get(ATTR_UPNP_FRIENDLY_NAME) or "Play-Fi"
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        errors: dict[str, str] = {}
        if user_input is not None:
            targets = _parse_targets(user_input[CONF_BROADCAST_TARGETS])
            port = user_input[CONF_LISTEN_PORT]
            if bool(user_input.get(CONF_VENDOR_CERT)) != bool(user_input.get(CONF_VENDOR_KEY)):
                errors["base"] = "incomplete_credentials"
            elif not targets:
                errors[CONF_BROADCAST_TARGETS] = "invalid_targets"
            else:
                errors = await _try_discovery(targets, port)
            if not errors and user_input.get(CONF_VENDOR_CERT):
                try:
                    await self.hass.async_add_executor_job(
                        validate_paths, user_input[CONF_VENDOR_CERT], user_input[CONF_VENDOR_KEY]
                    )
                except CredentialError as error:
                    errors["base"] = error.code
                except (OSError, ValueError):
                    errors["base"] = "invalid_credentials"
            if not errors:
                return self.async_create_entry(
                    title="DTS Play-Fi",
                    data={
                        CONF_BROADCAST_TARGETS: targets,
                        CONF_LISTEN_PORT: port,
                        CONF_VENDOR_CERT: user_input.get(CONF_VENDOR_CERT, ""),
                        CONF_VENDOR_KEY: user_input.get(CONF_VENDOR_KEY, ""),
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(STEP_USER_DATA_SCHEMA, user_input),
            errors=errors,
        )


class PlayFiOptionsFlow(OptionsFlow):
    """Optional playback credentials; basic controls remain independent."""

    _removed = False

    @callback
    def async_remove(self) -> None:
        self._removed = True
        super().async_remove()

    def _entry(self) -> ConfigEntry | None:
        return self.hass.config_entries.async_get_entry(self.handler)

    def _is_removed(self) -> bool:
        return self._removed or self._entry() is None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["upload", "paths", "test", "clear"]
        )

    def _current_paths(self) -> tuple[str, str]:
        entry = self._entry()
        if entry is None:
            return "", ""
        current = {**entry.data, **entry.options}
        return current.get(CONF_VENDOR_CERT, ""), current.get(CONF_VENDOR_KEY, "")

    def _save_paths(self, paths: tuple[str, str]) -> ConfigFlowResult:
        entry = self._entry()
        if entry is None or self._removed:
            return self.async_abort(reason="integration_not_ready")
        return self.async_create_entry(
            title="",
            data={
                **entry.options,
                CONF_VENDOR_CERT: paths[0],
                CONF_VENDOR_KEY: paths[1],
            },
        )

    async def async_step_upload(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        entry_id = self.handler
        if not await async_setup_component(self.hass, "file_upload", {}):
            return self.async_abort(reason="upload_unavailable")
        if user_input is not None:
            try:
                paths = await async_import_uploaded_pair(
                    self.hass,
                    entry_id,
                    user_input["certificate_file"],
                    user_input["private_key_file"],
                    is_removed=self._is_removed,
                )
            except CredentialError as error:
                if self._is_removed():
                    return self.async_abort(reason="integration_not_ready")
                errors["base"] = error.code
            else:
                return self._save_paths(paths)
        # Upload IDs are one-use temporary handles. Never repopulate stale IDs on errors.
        return self.async_show_form(
            step_id="upload",
            data_schema=vol.Schema(
                {
                    vol.Required("certificate_file"): selector.FileSelector(
                        selector.FileSelectorConfig(accept=".pem,.crt,.cer")
                    ),
                    vol.Required("private_key_file"): selector.FileSelector(
                        selector.FileSelectorConfig(accept=".pem,.key")
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_paths(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            try:
                paths = await async_run_credential_job(
                    self.hass,
                    self.handler,
                    validate_paths,
                    user_input.get(CONF_VENDOR_CERT, ""),
                    user_input.get(CONF_VENDOR_KEY, ""),
                    is_removed=self._is_removed,
                )
            except CredentialError as error:
                if self._is_removed():
                    return self.async_abort(reason="integration_not_ready")
                errors["base"] = error.code
            else:
                return self._save_paths(paths)
        cert, key = self._current_paths()
        schema = vol.Schema(
            {
                vol.Required(CONF_VENDOR_CERT, default=cert): str,
                vol.Required(CONF_VENDOR_KEY, default=key): str,
            }
        )
        return self.async_show_form(
            step_id="paths",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_clear(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            if user_input.get("confirm"):
                return self._save_paths(("", ""))
            errors["base"] = "confirmation_required"
        return self.async_show_form(
            step_id="clear",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            errors=errors,
        )

    async def async_step_test(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._entry()
        if entry is None or self._removed:
            return self.async_abort(reason="integration_not_ready")
        cert, key = self._current_paths()
        if not cert or not key:
            return self.async_abort(reason="credentials_not_configured")
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="integration_not_ready")
        errors = {}
        if user_input is not None:
            device = coordinator.devices.get(user_input["test_device"])
            if device is None or not coordinator.last_update_success:
                errors["base"] = "cannot_connect"
            elif (
                coordinator.local_media_busy(device.deviceid)
                or device.aux_input
                or device.paired_ip
                or device.pstate == "1"
                or device.meta("trackname")
            ):
                errors["base"] = "device_busy"
            else:

                def recheck_idle() -> None:
                    if self._current_paths() != (cert, key):
                        raise CredentialError("credentials_changed")
                    current_entry = self._entry()
                    current = coordinator.devices.get(device.deviceid)
                    if (
                        current_entry is None
                        or current_entry.state is not ConfigEntryState.LOADED
                        or getattr(current_entry, "runtime_data", None) is not coordinator
                        or not coordinator.last_update_success
                        or current is None
                        or current.ip != device.ip
                    ):
                        raise CredentialError("cannot_connect")
                    if (
                        coordinator.local_media_busy(device.deviceid)
                        or current.aux_input
                        or current.paired_ip
                        or current.pstate == "1"
                        or current.meta("trackname")
                    ):
                        raise CredentialError("device_busy")

                try:
                    self._tested_tls_version = await async_run_credential_job(
                        self.hass,
                        self.handler,
                        check_tls_connection,
                        device.ip,
                        cert,
                        key,
                        is_removed=self._is_removed,
                        before_start=recheck_idle,
                    )
                    if self._current_paths() != (cert, key):
                        raise CredentialError("credentials_changed")
                except CredentialError as error:
                    if self._is_removed():
                        return self.async_abort(reason="integration_not_ready")
                    errors["base"] = error.code
                else:
                    return await self.async_step_test_result()
        return self.async_show_form(
            step_id="test",
            data_schema=vol.Schema(
                {
                    vol.Required("test_device"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=device.deviceid, label=device.name)
                                for device in coordinator.devices.values()
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_test_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            entry = self._entry()
            if entry is None or self._removed:
                return self.async_abort(reason="integration_not_ready")
            return self.async_create_entry(title="", data=dict(entry.options))
        return self.async_show_form(
            step_id="test_result",
            data_schema=vol.Schema({}),
            description_placeholders={"tls_version": self._tested_tls_version},
        )


def _parse_targets(value: str) -> list[str]:
    """Comma-separated IPv4 addresses; an empty list if any of them is invalid."""
    targets = [t.strip() for t in str(value).split(",") if t.strip()]
    try:
        for target in targets:
            ipaddress.IPv4Address(target)
    except ValueError:
        return []
    return targets


async def _try_discovery(targets: list[str], port: int) -> dict[str, str]:
    discovery = AnnounceDiscovery(targets, port)
    try:
        await discovery.start()
        devices = await discovery.poll(POLL_WINDOW)
    except OSError:
        return {"base": "listen_port_unavailable"}
    finally:
        await discovery.stop()
    return {} if devices else {"base": "no_devices"}
