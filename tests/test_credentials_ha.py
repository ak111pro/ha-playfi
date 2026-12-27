"""HA options, upload transport and optional playback-credential lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
import threading
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from aiohttp import FormData  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.playfi import async_remove_entry  # noqa: E402
from custom_components.playfi.const import DOMAIN  # noqa: E402
from custom_components.playfi.credentials import CredentialError  # noqa: E402
from custom_components.playfi.diagnostics import async_get_config_entry_diagnostics  # noqa: E402
from custom_components.playfi.localmedia import LocalMediaSender  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402

from .common import SPEAKER_A  # noqa: E402
from .test_credentials import identity_pair as _identity_pair  # noqa: E402,F401
from .test_integration import (  # noqa: E402
    ENTRY_DATA,
    _setup,
    fake_discovery,  # noqa: F401 -- fixture
    no_refresh_delay,  # noqa: F401 -- fixture
    no_status_listener,  # noqa: F401 -- fixture
)


@pytest.fixture
def identity_pair(_identity_pair):  # noqa: F811
    """Use only generated test files; never existing credentials."""
    return _identity_pair


def _entry(hass, *, paths=("", "")):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={**ENTRY_DATA, "vendor_cert": paths[0], "vendor_key": paths[1]},
        options={"hires": {"example-device": False}},
    )
    entry.add_to_hass(hass)
    return entry


async def _options(hass, entry, step):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_upload_http_round_trip_stores_validated_paths_only(hass, hass_client, identity_pair):
    """Use HA's actual multipart upload context and UUID selectors, not a copy stub."""
    certificate, key, _, _ = identity_pair
    entry = _entry(hass)
    assert await async_setup_component(hass, "file_upload", {})
    client = await hass_client()

    async def upload(value, name):
        form = FormData()
        form.add_field("file", value, filename=name, content_type="application/octet-stream")
        response = await client.post("/api/file_upload", data=form)
        assert response.status == 200
        return (await response.json())["file_id"]

    cert_id = await upload(certificate, "certificate.pem")
    key_id = await upload(key, "private-key.pem")
    flow = await _options(hass, entry, "upload")
    assert flow["step_id"] == "upload"
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"certificate_file": cert_id, "private_key_file": key_id}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["hires"] == {"example-device": False}
    assert set(entry.options) == {"vendor_cert", "vendor_key", "hires"}
    assert Path(entry.options["vendor_cert"]).read_bytes() == certificate
    assert Path(entry.options["vendor_key"]).read_bytes() == key
    # The one-use upload IDs were consumed. The persistent paths are different files.
    from homeassistant.components.file_upload import process_uploaded_file

    def consumed():
        with process_uploaded_file(hass, cert_id):
            pytest.fail("The temporary upload was not consumed")

    with pytest.raises(ValueError):
        await hass.async_add_executor_job(consumed)


async def test_invalid_upload_preserves_existing_options(hass):
    paths = ("/example/certificate.pem", "/example/private-key.pem")
    entry = _entry(hass, paths=paths)
    previous = dict(entry.options)
    with patch("custom_components.playfi.config_flow.async_setup_component", return_value=True):
        flow = await _options(hass, entry, "upload")
        with patch(
            "custom_components.playfi.config_flow.async_import_uploaded_pair",
            side_effect=CredentialError("key_mismatch"),
        ):
            result = await hass.config_entries.options.async_configure(
                flow["flow_id"],
                {"certificate_file": uuid4().hex, "private_key_file": uuid4().hex},
            )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "key_mismatch"}
    assert entry.options == previous
    assert entry.data["vendor_cert"] == paths[0]


async def test_existing_paths_validate_and_preserve_other_options(hass, tmp_path, identity_pair):
    certificate, key, _, _ = identity_pair
    cert_path, key_path = tmp_path / "external-cert.pem", tmp_path / "external-key.pem"
    cert_path.write_bytes(certificate)
    key_path.write_bytes(key)
    paths = str(cert_path), str(key_path)
    entry = _entry(hass, paths=paths)
    flow = await _options(hass, entry, "paths")
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"vendor_cert": paths[0], "vendor_key": paths[1]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "vendor_cert": paths[0],
        "vendor_key": paths[1],
        "hires": {"example-device": False},
    }
    await async_remove_entry(hass, entry)
    assert cert_path.read_bytes() == certificate and key_path.read_bytes() == key


async def test_clear_requires_confirmation_and_shadows_legacy_paths(hass):
    entry = _entry(hass, paths=("/example/cert.pem", "/example/key.pem"))
    flow = await _options(hass, entry, "clear")
    retry = await hass.config_entries.options.async_configure(flow["flow_id"], {"confirm": False})
    assert retry["errors"] == {"base": "confirmation_required"}
    assert "vendor_cert" not in entry.options
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["vendor_cert"] == entry.options["vendor_key"] == ""
    assert entry.data["vendor_cert"] == "/example/cert.pem"
    assert entry.options["hires"] == {"example-device": False}


async def test_connection_check_is_explicit_and_refuses_owned_session(hass):
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(
        entry, options={"vendor_cert": "/example/cert.pem", "vendor_key": "/example/key.pem"}
    )
    with patch("custom_components.playfi.config_flow.check_tls_connection") as check:
        flow = await _options(hass, entry, "test")
        check.assert_not_called()
        # Ownership is active even before a playing announce arrives.
        with patch.dict(
            entry.runtime_data.local_media_sessions,
            {SPEAKER_A: LocalMediaSender("192.168.1.2")},
        ):
            result = await hass.config_entries.options.async_configure(
                flow["flow_id"], {"test_device": SPEAKER_A}
            )
        assert result["errors"] == {"base": "device_busy"}
        check.assert_not_called()


async def test_connection_check_result_does_not_persist_test_data(hass):
    entry = await _setup(hass)
    options = {"vendor_cert": "/example/cert.pem", "vendor_key": "/example/key.pem"}
    hass.config_entries.async_update_entry(entry, options=options)
    flow = await _options(hass, entry, "test")
    with patch("custom_components.playfi.config_flow.check_tls_connection", return_value="TLSv1.3"):
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {"test_device": SPEAKER_A}
        )
    assert result["step_id"] == "test_result"
    assert entry.options == options
    final = await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert final["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == options


async def test_remove_quiesces_even_after_failed_unload_before_deleting(hass):
    entry = _entry(hass)
    order = []
    coordinator = type("Runtime", (), {})()

    async def quiesce():
        order.append("quiesce")

    coordinator.async_quiesce_local_media = AsyncMock(side_effect=quiesce)
    entry.runtime_data = coordinator

    async def remove(*_args):
        order.append("remove")

    with patch("custom_components.playfi.async_remove_managed_credentials", side_effect=remove):
        await async_remove_entry(hass, entry)
    assert order == ["quiesce", "remove"]


async def test_failed_quiesce_retains_uploaded_files(hass):
    entry = _entry(hass)
    coordinator = type("Runtime", (), {})()
    coordinator.async_quiesce_local_media = AsyncMock(side_effect=RuntimeError("synthetic failure"))
    entry.runtime_data = coordinator
    with patch("custom_components.playfi.async_remove_managed_credentials") as remove:
        await async_remove_entry(hass, entry)
    remove.assert_not_called()


async def test_aborted_options_flow_discards_upload_without_changing_settings(
    hass, tmp_path, identity_pair
):
    """HA abort removes the flow but does not cancel a normal awaited step."""
    from custom_components.playfi import credentials

    certificate, key, _, _ = identity_pair
    entry = _entry(hass, paths=("/example/old-cert.pem", "/example/old-key.pem"))
    previous = dict(entry.options)
    cert_id, key_id = uuid4().hex, uuid4().hex
    originals = {cert_id: tmp_path / "upload-cert.pem", key_id: tmp_path / "upload-key.pem"}
    originals[cert_id].write_bytes(certificate)
    originals[key_id].write_bytes(key)
    started, release = threading.Event(), threading.Event()
    saved = []
    importer = credentials.import_uploaded_pair

    @contextmanager
    def uploaded(_hass, file_id):
        try:
            yield originals[file_id]
        finally:
            originals[file_id].unlink(missing_ok=True)

    def slow_import(*args):
        paths = importer(*args)
        saved.append(paths)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("synthetic worker timeout")
        return paths

    loop = asyncio.get_running_loop()
    with (
        # HA's test harness runs executor jobs inline by default. This race needs
        # a real worker so abort can run while the upload is still in progress.
        patch.object(
            hass,
            "async_add_executor_job",
            side_effect=lambda func, *args: loop.run_in_executor(None, func, *args),
        ),
        patch("custom_components.playfi.config_flow.async_setup_component", return_value=True),
        patch.object(credentials, "_uploaded_file", uploaded),
        patch.object(credentials, "import_uploaded_pair", side_effect=slow_import),
    ):
        flow = await _options(hass, entry, "upload")
        task = asyncio.create_task(
            hass.config_entries.options.async_configure(
                flow["flow_id"], {"certificate_file": cert_id, "private_key_file": key_id}
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            hass.config_entries.options.async_abort(flow["flow_id"])
        finally:
            release.set()
        result = await task
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "integration_not_ready"
    assert entry.options == previous
    assert saved and not Path(saved[0][0]).parent.exists()
    assert not originals[cert_id].exists() and not originals[key_id].exists()


async def test_credentials_stay_out_of_diagnostics(hass):
    entry = _entry(hass, paths=("/example/private-cert.pem", "/example/private-key.pem"))
    from types import SimpleNamespace

    artwork = "https://example.invalid/cover?signature=example"
    device = SimpleNamespace(
        fields={
            "metadata": {"imageurl": artwork, "trackname": "Private track"},
            "imageurl": artwork,
            "vendor": {"artist": "Private artist"},
            "productname": "Example product",
        }
    )
    entry.runtime_data = SimpleNamespace(devices={"example": device}, stereo_pairs={})
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["entry"]["vendor_cert"] == "**REDACTED**"
    assert result["entry"]["vendor_key"] == "**REDACTED**"
    assert result["devices"]["example"]["productname"] == "Example product"
    assert "Private" not in str(result) and artwork not in str(result)
    assert device.fields["metadata"]["imageurl"] == artwork


async def test_queued_probe_refuses_a_replaced_credential_pair(hass):
    from custom_components.playfi import credentials

    entry = await _setup(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={"vendor_cert": "/example/old-cert.pem", "vendor_key": "/example/old-key.pem"},
    )
    flow = await _options(hass, entry, "test")
    lock = credentials._upload_state(hass, entry.entry_id).lock
    await lock.acquire()
    arrived = asyncio.Event()
    original = credentials.async_run_credential_job

    async def gated(*args, **kwargs):
        arrived.set()
        return await original(*args, **kwargs)

    with (
        patch("custom_components.playfi.config_flow.async_run_credential_job", side_effect=gated),
        patch("custom_components.playfi.config_flow.check_tls_connection") as check,
    ):
        task = asyncio.create_task(
            hass.config_entries.options.async_configure(flow["flow_id"], {"test_device": SPEAKER_A})
        )
        try:
            await asyncio.wait_for(arrived.wait(), timeout=3)
            hass.config_entries.async_update_entry(
                entry,
                options={
                    "vendor_cert": "/example/new-cert.pem",
                    "vendor_key": "/example/new-key.pem",
                },
            )
        finally:
            lock.release()
        result = await task
        check.assert_not_called()
    assert result["errors"] == {"base": "credentials_changed"}
