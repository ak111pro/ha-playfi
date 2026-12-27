"""Home Assistant tests: config flow, setup/unload, entities, services, control channel.

Run with pytest-homeassistant-custom-component; skipped without Home Assistant.
"""

from __future__ import annotations

import asyncio
import socket
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.playfi.const import DOMAIN  # noqa: E402
from custom_components.playfi.coordinator import PlayFiError, pair_key  # noqa: E402
from custom_components.playfi.discovery import AnnounceDiscovery  # noqa: E402
from custom_components.playfi.protocol import (  # noqa: E402
    PlayFiDevice,
    dsp_delay_frame,
    volume_frame,
)
from homeassistant import config_entries  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402

from .common import (  # noqa: E402
    SOURCE,
    SPEAKER_A,
    SPEAKER_B,
    FakeControlPort,
    announce_reply,
    example_devices,
)

ENTRY_DATA = {"broadcast_targets": ["127.0.0.1"], "listen_port": 10108}


class FakeDiscovery:
    """Stands in for AnnounceDiscovery: returns whatever `devices` holds."""

    devices: dict = {}
    fail_start = False

    def __init__(self, targets, listen_port) -> None:
        self.started = False

    async def start(self) -> None:
        if FakeDiscovery.fail_start:
            raise OSError("port in use")
        self.started = True

    async def stop(self) -> None:
        self.started = False

    polls = 0

    async def poll(self, window):
        FakeDiscovery.polls += 1
        return dict(FakeDiscovery.devices)


class FakeStatusListener:
    def __init__(self, on_devices) -> None:
        self.on_devices = on_devices

    async def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


@pytest.fixture(autouse=True)
def no_status_listener():
    """The real listener binds UDP 10102; tests feed broadcasts via on_devices instead."""
    with patch("custom_components.playfi.coordinator.StatusListener", FakeStatusListener):
        yield


@pytest.fixture(autouse=True)
def no_refresh_delay():
    with patch("custom_components.playfi.coordinator.POST_OP_REFRESH_DELAY", 0):
        yield


@pytest.fixture(autouse=True)
def fake_discovery():
    FakeDiscovery.devices = example_devices()
    FakeDiscovery.fail_start = False
    FakeDiscovery.polls = 0
    with (
        patch("custom_components.playfi.AnnounceDiscovery", FakeDiscovery),
        patch("custom_components.playfi.config_flow.AnnounceDiscovery", FakeDiscovery),
    ):
        yield FakeDiscovery


@pytest.fixture
async def control(socket_enabled):
    """Every example device answers on 127.0.0.1:<fake port>."""
    fake = FakeControlPort()
    await fake.start()
    with patch("custom_components.playfi.coordinator.CONTROL_PORT", fake.port):
        yield fake
    await fake.stop()


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _dev(hass: HomeAssistant, ident: str) -> str:
    """Device registry id of a Play-Fi device (or stereo pair) by its Play-Fi id."""
    from homeassistant.helpers import device_registry as dr

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return next(
        d.id
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, ident) in d.identifiers
    )


def _entity(hass: HomeAssistant, deviceid: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{DOMAIN}-{deviceid}-group"
    )
    assert entity_id
    return entity_id


# --- config flow -------------------------------------------------------------


async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.playfi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"broadcast_targets": "127.0.0.1", "listen_port": 10108}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "broadcast_targets": ["127.0.0.1"],
        "listen_port": 10108,
        "vendor_cert": "",  # optional fields, empty until the play service needs them
        "vendor_key": "",
    }


def _ssdp_info():
    from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo

    return SsdpServiceInfo(
        ssdp_usn="uuid:00000000-0000-0000-0000-112233445566::upnp:rootdevice",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.0.2.10:49152/description.xml",
        upnp={"manufacturer": "Phorus", "friendlyName": "Example Speaker"},
    )


async def test_ssdp_discovery_offers_the_setup(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_ssdp_info()
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    flow = hass.config_entries.flow.async_get(result["flow_id"])
    assert flow["context"]["title_placeholders"] == {"name": "Example Speaker"}
    with patch("custom_components.playfi.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"broadcast_targets": "127.0.0.1", "listen_port": 10108}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # Set up once for the whole LAN: the next speaker found is not offered again.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=_ssdp_info()
    )
    assert result["type"] is FlowResultType.ABORT


async def test_config_flow_form_can_be_shown_in_the_ui(hass: HomeAssistant, hass_client) -> None:
    """Open the form over HTTP like the frontend (caught live: the schema did not serialize)."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "config", {})
    client = await hass_client()
    resp = await client.post("/api/config/config_entries/flow", json={"handler": DOMAIN})
    assert resp.status == 200
    body = await resp.json()
    assert [field["name"] for field in body["data_schema"]] == [
        "broadcast_targets",
        "listen_port",
        "vendor_cert",
        "vendor_key",
    ]


async def test_config_flow_rejects_invalid_targets(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"broadcast_targets": "not-an-ip", "listen_port": 10108}
    )
    assert result["errors"] == {"broadcast_targets": "invalid_targets"}


async def test_config_flow_no_devices(hass: HomeAssistant, fake_discovery) -> None:
    fake_discovery.devices = {}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_devices"}


async def test_config_flow_port_in_use(hass: HomeAssistant, fake_discovery) -> None:
    fake_discovery.fail_start = True
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "listen_port_unavailable"}


async def test_config_flow_single_instance(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=ENTRY_DATA).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT


# --- setup, entities, unload ---------------------------------------------------


async def test_setup_creates_group_selects_and_unloads(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    state = hass.states.get(_entity(hass, SPEAKER_A))
    assert state.state == "Example Group"
    assert state.attributes["options"] == ["None", "Example Group"]
    assert hass.states.get(_entity(hass, SPEAKER_B)).state == "None"

    discovery = entry.runtime_data.discovery
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert discovery.started is False


async def test_setup_retries_when_no_device_answers(hass: HomeAssistant, fake_discovery) -> None:
    fake_discovery.devices = {}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_new_device_adds_entity_and_missing_one_goes_unavailable(
    hass: HomeAssistant, fake_discovery
) -> None:
    entry = await _setup(hass)
    devices = example_devices()
    del devices[SPEAKER_B]
    devices["0102030405060708"] = PlayFiDevice(
        deviceid="0102030405060708", fields={"ipaddress": "127.0.0.1", "name": "Example New"}
    )
    fake_discovery.devices = devices
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(_entity(hass, "0102030405060708")).state == "None"
    assert hass.states.get(_entity(hass, SPEAKER_B)).state == "unavailable"


# --- control channel ----------------------------------------------------------


async def test_select_option_leaves_then_joins(
    hass: HomeAssistant, control, fake_discovery
) -> None:
    fake_discovery.devices = example_devices()
    fake_discovery.devices[SPEAKER_B].fields["group"] = {"name": "Other", "leader": SPEAKER_B}
    await _setup(hass)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _entity(hass, SPEAKER_A), "option": "Other"},
        blocking=True,
    )
    assert control.queries() == [9, 8]
    assert "<leader>" + SPEAKER_B + "</leader>" in control.received[1]


async def test_refused_op_raises_service_error(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {9}
    await _setup(hass)
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call(
            DOMAIN, "leave_group", {"device": _dev(hass, SPEAKER_A)}, blocking=True
        )


async def test_open_aux_zone_sends_verified_sequence(hass: HomeAssistant, control) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN,
        "open_aux_zone",
        {
            "source": _dev(hass, SOURCE),
            "members": [_dev(hass, SPEAKER_A), _dev(hass, SPEAKER_B)],
            "input": "AndroidTV",
        },
        blocking=True,
    )
    assert control.queries() == [39, 34, 34, 34]
    assert "<input>AndroidTV</input>" in control.received[0]
    members = [f.split("<deviceid>")[1].split("</deviceid>")[0] for f in control.received[1:]]
    assert members == [SPEAKER_A, SPEAKER_B, SOURCE]


async def test_open_aux_zone_rolls_back_on_failure(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {34}
    await _setup(hass)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "open_aux_zone",
            {
                "source": _dev(hass, SOURCE),
                "members": [_dev(hass, SPEAKER_A)],
                "input": "AndroidTV",
            },
            blocking=True,
        )
    assert control.queries() == [39, 34, 3]
    assert "<source>remoteclose</source>" in control.received[-1]


async def test_close_aux_zone(hass: HomeAssistant, control) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN, "close_aux_zone", {"source": _dev(hass, SOURCE)}, blocking=True
    )
    assert control.queries() == [3]


async def test_unreachable_device_fails_fast(hass: HomeAssistant, socket_enabled) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    coordinator._control_port = free_port()  # nothing listens there
    with pytest.raises(HomeAssistantError, match="Could not connect"):
        await coordinator.async_control(SPEAKER_A, "<api><query>3</query></api>")


async def test_service_rejects_unknown_device(hass: HomeAssistant) -> None:
    await _setup(hass)
    with pytest.raises(HomeAssistantError, match="not a Play-Fi device"):
        await hass.services.async_call(
            DOMAIN, "leave_group", {"device": "not-a-device-id"}, blocking=True
        )


# --- real discovery listener ------------------------------------------------------


async def test_discovery_collects_dial_back_only_while_polling(socket_enabled) -> None:
    port = free_port()
    discovery = AnnounceDiscovery(["127.0.0.1"], port)
    await discovery.start()
    try:
        # Outside a poll a dial-back is ignored.
        await _dial_back(port, announce_reply(SPEAKER_B, "Ignored", "192.0.2.20"))

        async def device() -> None:
            await asyncio.sleep(0.1)
            await _dial_back(port, announce_reply(SPEAKER_A, "Example Speaker A", "192.0.2.10"))

        task = asyncio.create_task(device())
        with patch("custom_components.playfi.discovery.PULSE_INTERVAL", 0.2):
            devices = await discovery.poll(0.6)
        await task
        assert list(devices) == [SPEAKER_A]
        assert devices[SPEAKER_A].ip == "192.0.2.10"
    finally:
        await discovery.stop()


async def _dial_back(port: int, payload: bytes) -> None:
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    writer.close()
    await writer.wait_closed()
    await asyncio.sleep(0.05)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- stereo pairs and re-sync --------------------------------------------------------


async def test_stereo_pair_sensor(hass: HomeAssistant, fake_discovery) -> None:
    devices = example_devices()
    pair = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    devices[SPEAKER_A].fields["multichannel"] = {"name": pair, "channel": "l"}
    devices[SPEAKER_B].fields["multichannel"] = {"name": pair, "channel": "r"}
    fake_discovery.devices = devices
    await _setup(hass)
    reg = er.async_get(hass)
    sensor_a = reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-stereo_pair")
    sensor_tv = reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SOURCE}-stereo_pair")
    state = hass.states.get(sensor_a)
    assert state.state == "Example Pair"
    assert state.attributes["channel"] == "left"
    assert state.attributes["members"] == ["Example Speaker A", "Example Speaker B"]
    assert hass.states.get(sensor_tv).state == "None"


async def test_resync_closes_waits_and_reopens(hass: HomeAssistant, control) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN,
        "resync_aux_zone",
        {
            "source": _dev(hass, SOURCE),
            "members": [_dev(hass, SPEAKER_A), _dev(hass, SPEAKER_B)],
            "input": "AndroidTV",
            "delay": 0,
        },
        blocking=True,
    )
    assert control.queries() == [3, 39, 34, 34, 34]


async def test_resync_reopens_even_if_close_is_refused(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {3}
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN,
        "resync_aux_zone",
        {
            "source": _dev(hass, SOURCE),
            "members": [_dev(hass, SPEAKER_A)],
            "input": "AndroidTV",
            "delay": 0,
        },
        blocking=True,
    )
    assert control.queries() == [3, 39, 34, 34]


async def test_device_info_from_announce(hass: HomeAssistant, fake_discovery) -> None:
    from homeassistant.helpers import device_registry as dr

    fake_discovery.devices[SPEAKER_A].fields.update(
        {
            "productname": "EXAMPLE-100",
            "partnerid": "Example",
            "capricaversion": "1.2.3",
            "mcuversion": "0.147",
            "hwrev": "0.018",
        }
    )
    # A device without an MCU (like the TV): "0.000" is left out, no hardware revision.
    fake_discovery.devices[SOURCE].fields.update({"capricaversion": "7.2.0", "mcuversion": "0.000"})
    entry = await _setup(hass)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)

    def by_id(deviceid: str):
        return next(d for d in devices if (DOMAIN, deviceid) in d.identifiers)

    speaker = by_id(SPEAKER_A)
    assert (speaker.manufacturer, speaker.model, speaker.sw_version, speaker.hw_version) == (
        "Example",
        "EXAMPLE-100",
        "1.2.3 (MCU 0.147)",
        "0.018",
    )
    source = by_id(SOURCE)
    assert (source.sw_version, source.hw_version) == ("7.2.0", None)


async def _setup_with_pair(hass: HomeAssistant, fake_discovery) -> MockConfigEntry:
    devices = example_devices()
    pair = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    devices[SPEAKER_A].fields["multichannel"] = {"name": pair, "channel": "l"}
    devices[SPEAKER_B].fields["multichannel"] = {"name": pair, "channel": "r"}
    fake_discovery.devices = devices
    return await _setup(hass)


PAIR = f"pair-{SPEAKER_A}-{SPEAKER_B}"


async def test_stereo_pair_is_its_own_device(hass: HomeAssistant, fake_discovery) -> None:
    await _setup_with_pair(hass, fake_discovery)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{PAIR}-speakers"
    )
    assert hass.states.get(entity_id).state == "Example Speaker A (left), Example Speaker B (right)"
    assert _dev(hass, PAIR)


async def test_aux_zone_with_pair_device_adds_both_speakers(
    hass: HomeAssistant, control, fake_discovery
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN,
        "open_aux_zone",
        {"source": _dev(hass, SOURCE), "members": [_dev(hass, PAIR)], "input": "AndroidTV"},
        blocking=True,
    )
    members = [f.split("<deviceid>")[1].split("</deviceid>")[0] for f in control.received[1:]]
    assert members == [SPEAKER_A, SPEAKER_B, SOURCE]


async def test_aux_zone_with_one_pair_speaker_adds_its_partner(
    hass: HomeAssistant, control, fake_discovery
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN,
        "open_aux_zone",
        {"source": _dev(hass, SOURCE), "members": [_dev(hass, SPEAKER_B)], "input": "AndroidTV"},
        blocking=True,
    )
    members = [f.split("<deviceid>")[1].split("</deviceid>")[0] for f in control.received[1:]]
    assert members == [SPEAKER_B, SPEAKER_A, SOURCE]


async def test_pair_cannot_be_a_source(hass: HomeAssistant, fake_discovery) -> None:
    await _setup_with_pair(hass, fake_discovery)
    with pytest.raises(HomeAssistantError, match="not a stereo pair"):
        await hass.services.async_call(
            DOMAIN, "close_aux_zone", {"source": _dev(hass, PAIR)}, blocking=True
        )


async def test_aux_zone_binary_sensor(hass: HomeAssistant, fake_discovery) -> None:
    devices = example_devices()
    devices[SOURCE].fields.update({"extin": "AndroidTV", "paired": "888.888.888.888"})
    devices[SOURCE].fields["ipaddress"] = "192.0.2.50"
    devices[SPEAKER_A].fields["paired"] = "192.0.2.50"
    devices[SPEAKER_B].fields["extin"] = "off"
    fake_discovery.devices = devices
    await _setup(hass)
    reg = er.async_get(hass)

    def state(ident):
        return hass.states.get(
            reg.async_get_entity_id("binary_sensor", DOMAIN, f"{DOMAIN}-{ident}-aux_zone")
        )

    src = state(SOURCE)
    assert src.state == "on"
    assert src.attributes["role"] == "source"
    assert src.attributes["input"] == "AndroidTV"
    assert src.attributes["members"] == ["Example Speaker A"]
    member = state(SPEAKER_A)
    assert (member.state, member.attributes["role"], member.attributes["source"]) == (
        "on",
        "member",
        "Example TV",
    )
    assert state(SPEAKER_B).state == "off"


async def test_open_retries_while_source_cleans_up(hass: HomeAssistant, control) -> None:
    """Live: right after a close the TV answers denied-cleanup for ~5-6 s."""
    control.refuse_times = {39: 2}
    control.refuse_status = "denied-cleanup"
    await _setup(hass)
    with patch("custom_components.playfi.coordinator.CLEANUP_RETRY_INTERVAL", 0):
        await hass.services.async_call(
            DOMAIN,
            "resync_aux_zone",
            {
                "source": _dev(hass, SOURCE),
                "members": [_dev(hass, SPEAKER_A)],
                "input": "AndroidTV",
                "delay": 0,
            },
            blocking=True,
        )
    # close, two refused opens (no rollback close in between), then the full open
    assert control.queries() == [3, 39, 39, 39, 34, 34]


async def test_refused_first_step_sends_no_rollback(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {39}
    await _setup(hass)
    with pytest.raises(HomeAssistantError, match="denied"):
        await hass.services.async_call(
            DOMAIN,
            "open_aux_zone",
            {
                "source": _dev(hass, SOURCE),
                "members": [_dev(hass, SPEAKER_A)],
                "input": "AndroidTV",
            },
            blocking=True,
        )
    assert control.queries() == [39]


@pytest.mark.parametrize(
    ("source_fields", "expected"),
    [
        ({"partnerid": "PhilipsTV"}, "AndroidTV"),
        ({"partnerid": "PhilipsTV", "extin": "HDMI1"}, "HDMI1"),
    ],
)
async def test_open_without_input_uses_current_or_known_input(
    hass: HomeAssistant, control, fake_discovery, source_fields, expected
) -> None:
    fake_discovery.devices[SOURCE].fields.update(source_fields)
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN,
        "open_aux_zone",
        {"source": _dev(hass, SOURCE), "members": [_dev(hass, SPEAKER_A)]},
        blocking=True,
    )
    assert f"<input>{expected}</input>" in control.received[0]


async def test_open_without_input_on_unknown_source_asks_for_it(
    hass: HomeAssistant, control
) -> None:
    await _setup(hass)
    with pytest.raises(HomeAssistantError, match="Enter the input"):
        await hass.services.async_call(
            DOMAIN,
            "open_aux_zone",
            {"source": _dev(hass, SOURCE), "members": [_dev(hass, SPEAKER_A)]},
            blocking=True,
        )
    assert control.received == []


# --- volume number (query 17) -------------------------------------------------------------


def _volume_number(hass: HomeAssistant, owner: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{DOMAIN}-{owner}-volume")
    assert entity_id
    return entity_id


async def _make_pair(hass: HomeAssistant, fake_discovery):
    devices = example_devices()
    pair = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    devices[SPEAKER_A].fields["multichannel"] = {"name": pair, "channel": "l"}
    devices[SPEAKER_B].fields["multichannel"] = {"name": pair, "channel": "r"}
    fake_discovery.devices = devices
    # The pair entities live on the pair key ("pair-<id>-<id>"), like the pair services.
    return await _setup(hass), pair_key(devices[SPEAKER_A])


async def test_speaker_volume_number(hass: HomeAssistant, control) -> None:
    entry = await _setup(hass)
    number_a = _volume_number(hass, SPEAKER_A)
    state = hass.states.get(number_a)
    assert state.state == "30"
    assert state.attributes["min"] == 0
    assert state.attributes["max"] == 100
    assert state.attributes["step"] == 1

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": number_a, "value": 40},
        blocking=True,
    )
    # Let the scheduled post-op refresh run first: it polls the old announced volume.
    await hass.async_block_till_done()
    # Exactly one frame, byte-identical to the app's captured query-17 frame.
    assert control.received == [volume_frame(40)]
    # No optimistic state: the number follows what the speaker announces.
    assert hass.states.get(number_a).state == "30"

    coordinator = entry.runtime_data
    updated = PlayFiDevice(deviceid=SPEAKER_A, fields=dict(coordinator.devices[SPEAKER_A].fields))
    updated.fields["volume"] = "40"
    coordinator.status_listener.on_devices({SPEAKER_A: updated})
    await hass.async_block_till_done()
    assert hass.states.get(number_a).state == "40"


async def test_volume_number_refused(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {17}
    await _setup(hass)
    number_a = _volume_number(hass, SPEAKER_A)
    with pytest.raises(HomeAssistantError, match="denied"):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": number_a, "value": 40},
            blocking=True,
        )
    assert hass.states.get(number_a).state == "30"


async def test_pair_volume_number(hass: HomeAssistant, fake_discovery, control) -> None:
    entry, pair = await _make_pair(hass, fake_discovery)
    number_pair = _volume_number(hass, pair)
    # The pair number shows the value announced by its left member.
    assert hass.states.get(number_pair).state == "30"

    coordinator = entry.runtime_data
    calls: list[tuple[str, str]] = []
    original = coordinator.async_control

    async def spy(deviceid: str, plaintext: str) -> str:
        calls.append((deviceid, plaintext))
        return await original(deviceid, plaintext)

    coordinator.async_control = spy
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": number_pair, "value": 40},
        blocking=True,
    )
    # One identical frame per member, left channel first (live pair: left first).
    assert calls == [(SPEAKER_A, volume_frame(40)), (SPEAKER_B, volume_frame(40))]


async def test_pair_volume_rollback_when_second_member_refused(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    entry, pair = await _make_pair(hass, fake_discovery)
    number_pair = _volume_number(hass, pair)
    coordinator = entry.runtime_data
    # Unbalanced pair: each member must get its own old value back.
    coordinator.devices[SPEAKER_B].fields["volume"] = "25"
    calls: list[tuple[str, str]] = []

    async def fake_control(deviceid: str, plaintext: str) -> str:
        calls.append((deviceid, plaintext))
        if deviceid == SPEAKER_B:
            raise PlayFiError("refused (status=denied)")
        return "granted"

    coordinator.async_control = fake_control
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": number_pair, "value": 40},
            blocking=True,
        )
    # Half-set pair is a broken state: each member is restored to its own old value.
    assert calls == [
        (SPEAKER_A, volume_frame(40)),
        (SPEAKER_B, volume_frame(40)),
        (SPEAKER_A, volume_frame(30)),
        (SPEAKER_B, volume_frame(25)),
    ]


# --- passive status broadcasts and volume ------------------------------------------------


async def test_status_broadcast_updates_entities_between_polls(
    hass: HomeAssistant, fake_discovery
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    volume = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-volume"
    )
    assert hass.states.get(volume).state == "30"

    updated = PlayFiDevice(deviceid=SPEAKER_A, fields=dict(coordinator.devices[SPEAKER_A].fields))
    updated.fields["volume"] = "47"
    coordinator.status_listener.on_devices({SPEAKER_A: updated})
    await hass.async_block_till_done()
    assert hass.states.get(volume).state == "47"


async def test_status_broadcast_noise_does_not_write_state(
    hass: HomeAssistant, fake_discovery
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    calls = []
    entry.async_on_unload(coordinator.async_add_listener(lambda: calls.append(1)))
    same = PlayFiDevice(deviceid=SPEAKER_A, fields=dict(coordinator.devices[SPEAKER_A].fields))
    same.fields["rssi"] = "2"
    coordinator.status_listener.on_devices({SPEAKER_A: same})
    assert calls == []


async def test_status_broadcast_from_new_device_adds_entities(
    hass: HomeAssistant, fake_discovery
) -> None:
    entry = await _setup(hass)
    new = PlayFiDevice(
        deviceid="0102030405060708", fields={"name": "Example New", "ipaddress": "127.0.0.1"}
    )
    entry.runtime_data.status_listener.on_devices({new.deviceid: new})
    await hass.async_block_till_done()
    assert hass.states.get(_entity(hass, "0102030405060708")).state == "None"


# --- telemetry -----------------------------------------------------------------------------


async def test_telemetry_sensors(hass: HomeAssistant, fake_discovery) -> None:
    devices = example_devices()
    devices[SPEAKER_A].fields.update(
        {
            "rssi": "4",
            "netif": "wireless-5g$ExampleNet",
            "pstate": "2",
            "paired": "192.0.2.50",
            "remoteport": "40000",
            "inupdate": "0",
        }
    )
    devices[SOURCE].fields.update(
        {"rssi": "0", "netif": "wired", "pstate": "1", "extin": "AndroidTV", "inupdate": "1"}
    )
    fake_discovery.devices = devices
    await _setup(hass)
    reg = er.async_get(hass)

    def state(platform: str, ident: str, key: str):
        return hass.states.get(reg.async_get_entity_id(platform, DOMAIN, f"{DOMAIN}-{ident}-{key}"))

    assert state("sensor", SPEAKER_A, "wifi_signal").state == "4"
    assert state("sensor", SPEAKER_A, "connection").state == "wireless-5g"  # no network name
    assert state("sensor", SPEAKER_A, "play_state").state == "playing"
    assert state("binary_sensor", SPEAKER_A, "update_running").state == "off"
    # A wired device gets no Wi-Fi signal entity at all.
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SOURCE}-wifi_signal") is None
    assert state("sensor", SOURCE, "connection").state == "wired"
    assert state("sensor", SOURCE, "play_state").state == "sharing"
    assert state("binary_sensor", SOURCE, "update_running").state == "on"
    # Diagnostic entities are created (enabled) so the values can be logged.
    assert (
        reg.async_get(
            reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-wifi_signal")
        ).entity_category
        == "diagnostic"
    )


async def test_regular_poll_keeps_its_interval(hass: HomeAssistant) -> None:
    """Regression: a method named like HA's _schedule_refresh replaced the 60-s poll timer,
    so polls ran ~25 s apart (and right after setup in tests)."""
    from datetime import timedelta

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from homeassistant.util import dt as dt_util

    await _setup(hass)
    assert FakeDiscovery.polls == 1  # the first refresh only
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert FakeDiscovery.polls == 1
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert FakeDiscovery.polls == 2


async def test_playback_ignores_unreliable_pstate(hass: HomeAssistant, fake_discovery) -> None:
    """Live: an idle speaker reported pstate 2; only stream signals mean playing."""
    devices = example_devices()
    devices[SPEAKER_A].fields.update({"pstate": "2", "paired": "", "remoteport": ""})
    devices[SPEAKER_B].fields.update({"pstate": "2", "paired": "192.0.2.50", "remoteport": "45020"})
    fake_discovery.devices = devices
    await _setup(hass)
    reg = er.async_get(hass)

    def state(ident):
        return hass.states.get(
            reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{ident}-play_state")
        )

    assert state(SPEAKER_A).state == "idle"
    assert state(SPEAKER_A).attributes["pstate"] == "2"
    assert state(SPEAKER_B).state == "playing"


# --- sync delay number (query 36) ---------------------------------------------------------


def _sync_delay_number(hass: HomeAssistant) -> str:
    unique_id = f"{DOMAIN}-{SPEAKER_A}-sync_delay"
    entity_id = er.async_get(hass).async_get_entity_id("number", DOMAIN, unique_id)
    assert entity_id
    return entity_id


async def test_sync_delay_number(hass: HomeAssistant, control) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    sync = _sync_delay_number(hass)
    assert sync
    # No announced value yet in the example data.
    assert hass.states.get(sync).state == "unknown"
    assert hass.states.get(sync).attributes["unit_of_measurement"] == "ms"

    await hass.services.async_call(
        "number", "set_value", {"entity_id": sync, "value": 140}, blocking=True
    )
    await hass.async_block_till_done()
    assert control.received == [dsp_delay_frame(140)]

    updated = PlayFiDevice(deviceid=SPEAKER_A, fields=dict(coordinator.devices[SPEAKER_A].fields))
    updated.fields["additionaldspdelay"] = "140"
    coordinator.status_listener.on_devices({SPEAKER_A: updated})
    await hass.async_block_till_done()
    assert hass.states.get(sync).state == "140"


async def test_sync_delay_refused(hass: HomeAssistant, control) -> None:
    control.refuse_queries = {36}
    await _setup(hass)
    sync = _sync_delay_number(hass)
    with pytest.raises(HomeAssistantError, match="denied"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": sync, "value": 140}, blocking=True
        )


# --- aux zone event --------------------------------------------------------------------------


def _aux_event(hass: HomeAssistant):
    entity_id = er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, f"{DOMAIN}-{SOURCE}-aux_zone_event"
    )
    assert entity_id
    return hass.states.get(entity_id)


def _broadcast(coordinator, deviceid: str, **fields) -> None:
    device = PlayFiDevice(deviceid=deviceid, fields=dict(coordinator.devices[deviceid].fields))
    device.fields.update(fields)
    coordinator.status_listener.on_devices({deviceid: device})


async def test_source_entities_for_every_device(hass: HomeAssistant, fake_discovery) -> None:
    """Every speaker can be a source: event + keep-ratio switch exist even while not sharing."""
    fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"
    await _setup(hass)
    reg = er.async_get(hass)
    assert _aux_event(hass).state == "unknown"
    for deviceid in (SOURCE, SPEAKER_A):
        assert reg.async_get_entity_id("event", DOMAIN, f"{DOMAIN}-{deviceid}-aux_zone_event")
        assert reg.async_get_entity_id("switch", DOMAIN, f"{DOMAIN}-{deviceid}-keep_zone_ratio")


async def test_aux_zone_event_opened_and_closed_elsewhere(
    hass: HomeAssistant, fake_discovery
) -> None:
    fake_discovery.devices[SOURCE].fields.update(
        {"partnerid": "PhilipsTV", "extin": "off", "ipaddress": "192.0.2.50"}
    )
    entry = await _setup(hass)
    coordinator = entry.runtime_data

    _broadcast(coordinator, SPEAKER_A, paired="192.0.2.50")
    _broadcast(coordinator, SOURCE, extin="AndroidTV")
    await hass.async_block_till_done()
    _broadcast(coordinator, SPEAKER_B, paired="192.0.2.50")
    await hass.async_block_till_done()
    state = _aux_event(hass)
    assert state.attributes["event_type"] == "opened"
    assert state.attributes["initiator"] == "external"
    assert state.attributes["input"] == "AndroidTV"
    assert state.attributes["members"] == ["Example Speaker A"]

    # The app closes the zone: the members leave one by one, then the source stops sharing.
    _broadcast(coordinator, SPEAKER_B, paired="")
    await hass.async_block_till_done()
    _broadcast(coordinator, SPEAKER_A, paired="")
    await hass.async_block_till_done()
    assert _aux_event(hass).attributes["event_type"] == "opened"  # no event for members alone
    _broadcast(coordinator, SOURCE, extin="off")
    await hass.async_block_till_done()
    state = _aux_event(hass)
    assert state.attributes["event_type"] == "closed"
    assert state.attributes["initiator"] == "external"
    assert state.attributes["input"] == "AndroidTV"
    assert state.attributes["members"] == ["Example Speaker A", "Example Speaker B"]


async def test_aux_zone_event_close_by_home_assistant(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    fake_discovery.devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV"})
    entry = await _setup(hass)
    await hass.services.async_call(
        DOMAIN, "close_aux_zone", {"source": _dev(hass, SOURCE)}, blocking=True
    )
    _broadcast(entry.runtime_data, SOURCE, extin="off")
    await hass.async_block_till_done()
    state = _aux_event(hass)
    assert state.attributes["event_type"] == "closed"
    assert state.attributes["initiator"] == "home_assistant"


async def test_aux_zone_event_ignores_missed_poll(hass: HomeAssistant, fake_discovery) -> None:
    fake_discovery.devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV"})
    entry = await _setup(hass)
    devices = dict(fake_discovery.devices)
    del devices[SOURCE]
    fake_discovery.devices = devices
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _aux_event(hass).state == "unavailable"  # like every entity of a missing device

    # Back with the zone still open: no event, it never closed.
    fake_discovery.devices = example_devices()
    fake_discovery.devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV"})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = _aux_event(hass)
    assert state.state == "unknown"
    assert state.attributes["event_type"] is None


# --- stereo pair tools -----------------------------------------------------------------------


def _pair_entity(hass: HomeAssistant, platform: str, suffix: str, key: str = PAIR) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{DOMAIN}-{key}-{suffix}")
    assert entity_id
    return entity_id


async def test_swap_keeps_the_same_pair_device(hass: HomeAssistant, fake_discovery) -> None:
    """A swap reverses the ids in the zone name; the pair must stay one HA device."""
    entry = await _setup_with_pair(hass, fake_discovery)
    coordinator = entry.runtime_data
    swapped = f"Example Pair${SPEAKER_B}${SPEAKER_A}"
    _broadcast(coordinator, SPEAKER_A, multichannel={"name": swapped, "channel": "r"})
    _broadcast(coordinator, SPEAKER_B, multichannel={"name": swapped, "channel": "l"})
    await hass.async_block_till_done()
    assert list(coordinator.stereo_pairs) == [PAIR]
    assert (
        hass.states.get(_pair_entity(hass, "sensor", "speakers")).state
        == "Example Speaker A (right), Example Speaker B (left)"
    )


async def test_half_pair_lists_only_real_members(hass: HomeAssistant, fake_discovery) -> None:
    entry = await _setup_with_pair(hass, fake_discovery)
    coordinator = entry.runtime_data
    _broadcast(coordinator, SPEAKER_B, multichannel={})
    await hass.async_block_till_done()
    state = hass.states.get(_pair_entity(hass, "sensor", "speakers"))
    assert state.state == "Example Speaker A (left)"
    assert state.attributes["missing"] == ["Example Speaker B"]
    member = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-stereo_pair"
    )
    assert hass.states.get(member).attributes["members"] == ["Example Speaker A"]
    assert hass.states.get(_pair_entity(hass, "button", "swap_channels")).state == "unavailable"


async def test_swap_button_sends_40_to_each_member_left_first(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": _pair_entity(hass, "button", "swap_channels")},
        blocking=True,
    )
    assert control.queries() == [40, 40]
    assert f"<deviceid>{SPEAKER_A}</deviceid>" in control.received[0]
    assert f"<deviceid>{SPEAKER_B}</deviceid>" in control.received[1]
    assert "<name></name>" in control.received[0]


async def test_swap_rolls_back_when_second_member_refuses(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    control.refuse_frames = {2}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": _pair_entity(hass, "button", "swap_channels")},
            blocking=True,
        )
    assert control.queries() == [40, 40, 40]  # left, refused right, left swapped back


async def test_create_pair_sends_13_left_then_right(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN,
        "create_stereo_pair",
        {"left": _dev(hass, SPEAKER_A), "right": _dev(hass, SPEAKER_B), "name": "Example Pair"},
        blocking=True,
    )
    name = f"<name>Example Pair${SPEAKER_A}${SPEAKER_B}</name>"
    assert control.queries() == [13, 13]
    assert name in control.received[0] and "<channel>l</channel>" in control.received[0]
    assert name in control.received[1] and "<channel>r</channel>" in control.received[1]
    assert f"<deviceid>{SPEAKER_B}</deviceid>" in control.received[1]


async def test_create_pair_rejects_bad_input(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup_with_pair(hass, fake_discovery)
    a, b, tv = _dev(hass, SPEAKER_A), _dev(hass, SPEAKER_B), _dev(hass, SOURCE)
    for data in (
        {"left": a, "right": tv, "name": "New"},  # A is already paired
        {"left": tv, "right": tv, "name": "New"},  # same speaker twice
        {"left": tv, "right": b, "name": "Bad$Name"},
    ):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "create_stereo_pair", data, blocking=True)
    assert control.received == []


async def test_create_pair_takes_left_out_again_when_right_refuses(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup(hass)
    control.refuse_frames = {2}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "create_stereo_pair",
            {"left": _dev(hass, SPEAKER_A), "right": _dev(hass, SPEAKER_B), "name": "P"},
            blocking=True,
        )
    assert control.queries() == [13, 13, 14]


async def test_disband_pair_sends_14_to_every_member(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN, "disband_stereo_pair", {"pair": _dev(hass, PAIR)}, blocking=True
    )
    assert control.queries() == [14, 14]
    assert "<channel>l</channel>" in control.received[0]
    assert "<channel>r</channel>" in control.received[1]


async def test_disband_rejects_a_single_speaker(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "disband_stereo_pair", {"pair": _dev(hass, SPEAKER_A)}, blocking=True
        )


async def test_rename_pair_sends_one_15_to_the_left_speaker(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    from homeassistant.helpers import device_registry as dr

    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN, "rename_stereo_pair", {"pair": _dev(hass, PAIR), "name": "New Pair"}, blocking=True
    )
    assert control.queries() == [15]
    frame = control.received[0]
    assert f"<deviceid>{SPEAKER_A}</deviceid>" in frame
    assert f"<name>New Pair${SPEAKER_A}${SPEAKER_B}</name>" in frame
    assert f"<oldname>Example Pair${SPEAKER_A}${SPEAKER_B}</oldname>" in frame
    assert "<channel>l</channel>" in frame
    assert dr.async_get(hass).async_get(_dev(hass, PAIR)).name == "New Pair"


async def test_rename_pair_rejects_bad_input(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup_with_pair(hass, fake_discovery)
    for data in (
        {"pair": _dev(hass, SPEAKER_A), "name": "New"},  # a single speaker
        {"pair": _dev(hass, PAIR), "name": "Bad$Name"},
        {"pair": _dev(hass, PAIR), "name": "  "},
    ):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "rename_stereo_pair", data, blocking=True)
    assert control.received == []


async def test_rename_pair_to_the_same_name_sends_nothing(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN,
        "rename_stereo_pair",
        {"pair": _dev(hass, PAIR), "name": "Example Pair"},
        blocking=True,
    )
    assert control.received == []


async def test_delete_group_sends_12_to_the_leader(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN, "delete_group", {"group": "Example Group"}, blocking=True
    )
    assert control.queries() == [12]
    frame = control.received[0]
    assert f"<deviceid>{SPEAKER_A}</deviceid>" in frame
    assert "<group><name>Example Group</name>" in frame
    assert f"<leader>{SPEAKER_A}</leader>" in frame


async def test_delete_unknown_group_fails(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup(hass)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "delete_group", {"group": "Nope"}, blocking=True)
    assert control.received == []


async def test_rename_group_sends_one_11(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup(hass)
    await hass.services.async_call(
        DOMAIN, "rename_group", {"group": "Example Group", "name": " New Room "}, blocking=True
    )
    assert control.queries() == [11]
    frame = control.received[0]
    assert f"<deviceid>{SPEAKER_A}</deviceid>" in frame
    assert "<group><name>New Room</name><oldname>Example Group</oldname>" in frame
    assert "<channel></channel><leader></leader>" in frame


async def test_rename_group_rejects_bad_input(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup(hass)
    for data in ({"group": "Nope", "name": "X"}, {"group": "Example Group", "name": "  "}):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "rename_group", data, blocking=True)
    await hass.services.async_call(
        DOMAIN, "rename_group", {"group": "Example Group", "name": "Example Group"}, blocking=True
    )
    assert control.received == []


async def test_stale_device_can_be_removed(hass: HomeAssistant, fake_discovery) -> None:
    from custom_components.playfi import async_remove_config_entry_device
    from homeassistant.helpers import device_registry as dr

    entry = await _setup_with_pair(hass, fake_discovery)
    reg = dr.async_get(hass)
    stale = reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "pair-old-key")}
    )
    assert await async_remove_config_entry_device(hass, entry, stale)
    assert not await async_remove_config_entry_device(hass, entry, reg.async_get(_dev(hass, PAIR)))


# --- media players ---------------------------------------------------------------------------


def _player(hass: HomeAssistant, ident: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "media_player", DOMAIN, f"{DOMAIN}-{ident}-player"
    )
    assert entity_id
    return entity_id


async def test_players_for_singles_and_pairs_only(hass: HomeAssistant, fake_discovery) -> None:
    await _setup_with_pair(hass, fake_discovery)
    reg = er.async_get(hass)
    assert hass.states.get(_player(hass, SOURCE))
    assert hass.states.get(_player(hass, PAIR))
    for member in (SPEAKER_A, SPEAKER_B):
        assert not reg.async_get_entity_id("media_player", DOMAIN, f"{DOMAIN}-{member}-player")


async def test_speaker_player_removed_when_paired_and_back_when_single(
    hass: HomeAssistant, fake_discovery
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    assert _player(hass, SPEAKER_A)
    pair = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    _broadcast(coordinator, SPEAKER_A, multichannel={"name": pair, "channel": "l"})
    _broadcast(coordinator, SPEAKER_B, multichannel={"name": pair, "channel": "r"})
    await hass.async_block_till_done()
    reg = er.async_get(hass)
    assert not reg.async_get_entity_id("media_player", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-player")
    assert _player(hass, PAIR)
    _broadcast(coordinator, SPEAKER_A, multichannel={})
    await hass.async_block_till_done()
    assert hass.states.get(_player(hass, SPEAKER_A))


async def test_player_shows_track_from_the_app(hass: HomeAssistant, fake_discovery) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    meta = {
        "trackname": "Example Track",
        "artist": "Example Artist",
        "album": "Example Album",
        "imageurl": "http://192.0.2.9:41129/1",
        "msource": "Local_Media",
        "station": "",
    }
    # While the app streams, `paired` holds the phone's IP (not a Play-Fi device).
    _broadcast(
        coordinator, SPEAKER_A, metadata=meta, pstate="1", paired="192.0.2.9", remoteport="40000"
    )
    await hass.async_block_till_done()
    state = hass.states.get(_player(hass, SPEAKER_A))
    assert state.state == "playing"
    assert state.attributes["media_title"] == "Example Track"
    assert state.attributes["media_artist"] == "Example Artist"
    assert state.attributes["media_album_name"] == "Example Album"
    assert state.attributes["source"] == "Play-Fi app"
    assert state.attributes.get("group_members") is None
    aux = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-aux_zone"
    )
    assert hass.states.get(aux).state == "off"  # the phone is not an aux source

    _broadcast(coordinator, SPEAKER_A, pstate="2")
    await hass.async_block_till_done()
    assert hass.states.get(_player(hass, SPEAKER_A)).state == "paused"
    playback = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-play_state"
    )
    assert hass.states.get(playback).state == "paused"


async def test_play_pause_send_31(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup_with_pair(hass, fake_discovery)
    for service in ("media_pause", "media_play"):
        await hass.services.async_call(
            "media_player", service, {"entity_id": _player(hass, PAIR)}, blocking=True
        )
    assert control.received == [
        "<api><query>31</query><transport>7</transport></api>",
        "<api><query>31</query><transport>6</transport></api>",
    ]


async def test_pair_volume_via_player(hass: HomeAssistant, fake_discovery, control) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        "media_player",
        "volume_set",
        {"entity_id": _player(hass, PAIR), "volume_level": 0.4},
        blocking=True,
    )
    assert control.queries() == [17, 17]
    assert all("<volume>40</volume>" in frame for frame in control.received)


async def test_aux_zone_shows_as_group(hass: HomeAssistant, fake_discovery) -> None:
    devices = example_devices()
    devices[SOURCE].fields.update(
        {"partnerid": "PhilipsTV", "extin": "AndroidTV", "ipaddress": "192.0.2.50"}
    )
    devices[SPEAKER_A].fields["paired"] = "192.0.2.50"
    fake_discovery.devices = devices
    await _setup(hass)
    tv = hass.states.get(_player(hass, SOURCE))
    assert tv.state == "playing"
    assert tv.attributes["group_members"] == [_player(hass, SOURCE), _player(hass, SPEAKER_A)]
    member = hass.states.get(_player(hass, SPEAKER_A))
    assert member.attributes["source"] == "Example TV"


async def test_zone_volume_uses_the_zone_shares(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    devices = example_devices()
    devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV", "volume": "30"})
    devices[SPEAKER_A].fields.update({"paired": "127.0.0.1", "volume": "30"})
    devices[SPEAKER_B].fields.update({"paired": "127.0.0.1", "volume": "15"})
    fake_discovery.devices = devices
    await _setup(hass)
    tv = _player(hass, SOURCE)
    state = hass.states.get(tv)
    assert state.attributes["volume_level"] == 0.3  # no level set yet: the loudest unit
    assert set(state.attributes["zone_shares"].values()) == {100}

    share_b = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{DOMAIN}-{SPEAKER_B}-zone_share"
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": share_b, "value": 50}, blocking=True
    )
    # No level set by HA yet: taken from the TV (30 / 100 %), applied at once.
    assert control.queries() == [56]
    assert f"<deviceids>{SPEAKER_B}:</deviceids><volumes>15:</volumes>" in control.received[0]

    async def zone(level):
        control.received.clear()
        await hass.services.async_call(
            "media_player", "volume_set", {"entity_id": tv, "volume_level": level}, blocking=True
        )
        return list(control.received)

    frames = await zone(0.2)
    assert frames[0] == (
        "<api><query>17</query><remotevolume><volume>20</volume>"
        "<volumeinternal>20</volumeinternal></remotevolume></api>"
    )
    assert "<query>56</query>" in frames[1]
    assert f"<deviceids>{SPEAKER_A}:{SPEAKER_B}:</deviceids><volumes>20:10:</volumes>" in frames[1]
    await zone(0.0)
    frames = await zone(0.3)  # back up from 0 with the same ratio
    assert "<volumes>30:15:</volumes>" in frames[1]
    assert hass.states.get(tv).attributes["volume_level"] == 0.3

    # Changing a share while the zone is open applies it right away (only that unit).
    control.received.clear()
    await hass.services.async_call(
        "number", "set_value", {"entity_id": share_b, "value": 100}, blocking=True
    )
    assert len(control.received) == 1
    assert f"<deviceids>{SPEAKER_B}:</deviceids><volumes>30:</volumes>" in control.received[0]


async def test_zone_follows_the_tv_remote(hass: HomeAssistant, fake_discovery, control) -> None:
    """The remote changes the TV (and pushes its own member volumes): HA re-applies the shares."""
    devices = example_devices()
    devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV", "volume": "15"})
    devices[SPEAKER_A].fields.update({"paired": "127.0.0.1", "volume": "25"})
    fake_discovery.devices = devices
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_set_unit_share(SOURCE, 60)  # the TV moves to 15 x 60 % = 9
    await hass.async_block_till_done()  # its refresh
    control.received.clear()
    with (
        patch("custom_components.playfi.coordinator.ZONE_FOLLOW_DELAY", 0),
        patch("custom_components.playfi.coordinator.ZONE_OPEN_DELAY", 0),
    ):
        # What a refresh now reports (a copy: the fake's objects are the coordinator's data).
        tv = fake_discovery.devices[SOURCE]
        fake_discovery.devices[SOURCE] = PlayFiDevice(
            deviceid=SOURCE, fields={**tv.fields, "volume": "30"}
        )
        _broadcast(coordinator, SOURCE, volume="30")  # remote: TV 15 -> 30
        await hass.async_block_till_done()
        await asyncio.sleep(0)
        await hass.async_block_till_done()
    assert control.queries() == [56]
    assert f"<deviceids>{SPEAKER_A}:</deviceids><volumes>50:</volumes>" in control.received[0]
    assert hass.states.get(_player(hass, SOURCE)).attributes["volume_level"] == 0.5


async def test_shares_are_applied_when_the_zone_opens(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    """Opening the zone, the TV pushes its own member volumes: HA applies the shares after."""
    devices = example_devices()
    devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "volume": "20"})
    devices[SPEAKER_A].fields.update({"volume": "33"})
    fake_discovery.devices = devices
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    coordinator.restore_unit_share(SPEAKER_A, 50)
    with patch("custom_components.playfi.coordinator.ZONE_OPEN_DELAY", 0):
        _broadcast(coordinator, SOURCE, extin="AndroidTV")
        _broadcast(coordinator, SPEAKER_A, paired="127.0.0.1")  # joins the zone
        await hass.async_block_till_done()
        await asyncio.sleep(0)
        await hass.async_block_till_done()
    assert control.queries() == [56]
    assert f"<deviceids>{SPEAKER_A}:</deviceids><volumes>10:</volumes>" in control.received[0]


async def test_keep_zone_ratio_off_leaves_the_remote_alone(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    devices = example_devices()
    devices[SOURCE].fields.update({"partnerid": "PhilipsTV", "extin": "AndroidTV", "volume": "15"})
    devices[SPEAKER_A].fields.update({"paired": "127.0.0.1", "volume": "25"})
    fake_discovery.devices = devices
    entry = await _setup(hass)
    switch = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{DOMAIN}-{SOURCE}-keep_zone_ratio"
    )
    assert hass.states.get(switch).state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    with patch("custom_components.playfi.coordinator.ZONE_FOLLOW_DELAY", 0):
        _broadcast(entry.runtime_data, SOURCE, volume="30")
        await hass.async_block_till_done()
        await asyncio.sleep(0)
        await hass.async_block_till_done()
    assert control.received == []


async def test_no_zone_slider_on_a_closed_source(hass: HomeAssistant, fake_discovery) -> None:
    from homeassistant.components.media_player import MediaPlayerEntityFeature as F

    fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"
    await _setup(hass)
    state = hass.states.get(_player(hass, SOURCE))
    assert not state.attributes["supported_features"] & F.VOLUME_SET
    assert "zone_volume_ratio" not in state.attributes


async def test_join_opens_aux_zone_on_the_tv(hass: HomeAssistant, fake_discovery, control) -> None:
    fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"
    await _setup(hass)
    await hass.services.async_call(
        "media_player",
        "join",
        {"entity_id": _player(hass, SOURCE), "group_members": [_player(hass, SPEAKER_A)]},
        blocking=True,
    )
    assert control.queries() == [39, 34, 34]


async def test_join_on_a_standalone_speaker_selects_an_idle_local_zone(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup(hass)
    leader, follower = _player(hass, SPEAKER_A), _player(hass, SPEAKER_B)
    await hass.services.async_call(
        "media_player", "join", {"entity_id": leader, "group_members": [follower]}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(leader).attributes["group_members"] == [leader, follower]
    assert hass.states.get(follower).attributes["group_members"] == [leader, follower]
    await hass.services.async_call("media_player", "unjoin", {"entity_id": follower}, blocking=True)
    await hass.async_block_till_done()
    assert not hass.states.get(leader).attributes.get("group_members")
    assert not hass.states.get(follower).attributes.get("group_members")
    assert control.received == []


async def test_unjoin_last_member_closes_the_zone(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    devices = example_devices()
    devices[SOURCE].fields.update(
        {"partnerid": "PhilipsTV", "extin": "AndroidTV", "ipaddress": "127.0.0.1"}
    )
    devices[SPEAKER_A].fields["paired"] = "127.0.0.1"
    devices[SPEAKER_A].fields["ipaddress"] = "127.0.0.2"
    devices[SPEAKER_B].fields["ipaddress"] = "127.0.0.3"  # only the TV answers on .1
    fake_discovery.devices = devices
    await _setup(hass)
    await hass.services.async_call(
        "media_player", "unjoin", {"entity_id": _player(hass, SPEAKER_A)}, blocking=True
    )
    assert control.queries() == [3]


async def test_join_with_only_current_members_does_nothing(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    """The join dialog calls join with the players that stay; that must not re-open."""
    devices = example_devices()
    devices[SOURCE].fields.update(
        {"partnerid": "PhilipsTV", "extin": "AndroidTV", "ipaddress": "127.0.0.1"}
    )
    devices[SPEAKER_A].fields.update({"paired": "127.0.0.1", "ipaddress": "127.0.0.2"})
    devices[SPEAKER_B].fields["ipaddress"] = "127.0.0.3"
    fake_discovery.devices = devices
    await _setup(hass)
    for members in ([_player(hass, SOURCE)], [_player(hass, SPEAKER_A)]):
        await hass.services.async_call(
            "media_player",
            "join",
            {"entity_id": _player(hass, SOURCE), "group_members": members},
            blocking=True,
        )
    assert control.received == []


async def test_track_info_survives_a_status_without_it(hass: HomeAssistant, fake_discovery) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _broadcast(coordinator, SPEAKER_A, metadata={"trackname": "Example Track"}, pstate="1")
    await hass.async_block_till_done()
    without = dict(coordinator.devices[SPEAKER_A].fields)
    del without["metadata"]
    coordinator.status_listener.on_devices(
        {SPEAKER_A: PlayFiDevice(deviceid=SPEAKER_A, fields=dict(without))}
    )
    await hass.async_block_till_done()
    assert hass.states.get(_player(hass, SPEAKER_A)).attributes["media_title"] == "Example Track"

    with patch("custom_components.playfi.coordinator.METADATA_HOLD", 0):  # hold is over
        coordinator.status_listener.on_devices(
            {SPEAKER_A: PlayFiDevice(deviceid=SPEAKER_A, fields=dict(without))}
        )
        await hass.async_block_till_done()
    assert "media_title" not in hass.states.get(_player(hass, SPEAKER_A)).attributes


async def test_skip_buttons_follow_the_announced_controls(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    from homeassistant.components.media_player import MediaPlayerEntityFeature as F

    entry = await _setup(hass)
    coordinator = entry.runtime_data
    player = _player(hass, SPEAKER_A)
    assert not hass.states.get(player).attributes["supported_features"] & F.NEXT_TRACK
    _broadcast(
        coordinator,
        SPEAKER_A,
        pstate="1",
        metadata={
            "trackname": "Example Track",
            "msource": "spotify_media",
            "transportcontrols": {"PLAY_PAUSE": True, "NEXT": True, "PREVIOUS": False},
        },
    )
    await hass.async_block_till_done()
    features = hass.states.get(player).attributes["supported_features"]
    assert features & F.NEXT_TRACK
    assert not features & F.PREVIOUS_TRACK
    assert features & F.SHUFFLE_SET and features & F.REPEAT_SET
    assert hass.states.get(player).attributes["source"] == "Spotify"

    await hass.services.async_call(
        "media_player", "media_next_track", {"entity_id": player}, blocking=True
    )
    await hass.services.async_call(
        "media_player", "shuffle_set", {"entity_id": player, "shuffle": True}, blocking=True
    )
    await hass.services.async_call(
        "media_player", "repeat_set", {"entity_id": player, "repeat": "one"}, blocking=True
    )
    assert [f.split("<transport>")[1][0] for f in control.received] == ["5", "0", "2"]
    state = hass.states.get(player)
    assert state.attributes["shuffle"] is True
    assert state.attributes["repeat"] == "all"


async def test_local_file_shuffle_and_repeat_use_the_cycle_codes(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    """The app's local player ignores 0-3; HA counts toggle (8) / cycle (9) presses."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    player = _player(hass, SPEAKER_A)
    _broadcast(
        coordinator,
        SPEAKER_A,
        pstate="1",
        metadata={"trackname": "Example Track", "msource": "Local_Media"},
    )
    await hass.async_block_till_done()

    async def call(service, **data):
        await hass.services.async_call(
            "media_player", service, {"entity_id": player, **data}, blocking=True
        )

    await call("shuffle_set", shuffle=True)
    await call("shuffle_set", shuffle=True)  # already on: nothing sent
    await call("repeat_set", repeat="one")  # off -> all -> one
    await call("repeat_set", repeat="off")  # one -> off
    await call("shuffle_set", shuffle=False)
    assert [f.split("<transport>")[1].split("<")[0] for f in control.received] == [
        "8",
        "9",
        "9",
        "9",
        "8",
    ]
    state = hass.states.get(player)
    assert state.attributes["shuffle"] is False
    assert state.attributes["repeat"] == "off"

    # Another source: HA forgets what it set (assumes "off" again).
    _broadcast(
        coordinator,
        SPEAKER_A,
        pstate="1",
        metadata={"trackname": "Example Track", "msource": "spotify_media"},
    )
    await hass.async_block_till_done()
    assert "shuffle" not in hass.states.get(player).attributes


async def test_source_that_is_off_gets_a_readable_error(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    entry = await _setup(hass)
    control.refuse_times = {39: 1}
    control.refuse_status = "denied-pairing-not-allowed"
    with pytest.raises(HomeAssistantError, match="switched off"):
        await entry.runtime_data.async_open_aux_zone(SOURCE, [SPEAKER_A], "AndroidTV")


async def test_airplay_sender_name_is_not_a_title(hass: HomeAssistant, fake_discovery) -> None:
    entry = await _setup(hass)
    _broadcast(
        entry.runtime_data,
        SPEAKER_A,
        pstate="1",
        metadata={"trackname": "cliairplay", "msource": "airplay_media"},
    )
    await hass.async_block_till_done()
    state = hass.states.get(_player(hass, SPEAKER_A))
    assert "media_title" not in state.attributes
    assert state.attributes["source"] == "AirPlay"


async def test_dlna_uses_the_cycle_codes(hass: HomeAssistant, fake_discovery, control) -> None:
    entry = await _setup(hass)
    _broadcast(
        entry.runtime_data,
        SPEAKER_A,
        pstate="1",
        metadata={"trackname": "Example Track", "msource": "Dlna_Media"},
    )
    await hass.async_block_till_done()
    player = _player(hass, SPEAKER_A)
    assert hass.states.get(player).attributes["source"] == "DLNA"
    await hass.services.async_call(
        "media_player", "repeat_set", {"entity_id": player, "repeat": "one"}, blocking=True
    )
    assert [f.split("<transport>")[1].split("<")[0] for f in control.received] == ["9", "9"]


async def test_denied_transport_is_retried_once(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    control.refuse_times = {31: 1}
    with patch("custom_components.playfi.coordinator.TRANSPORT_RETRY_DELAY", 0):
        await hass.services.async_call(
            "media_player", "media_pause", {"entity_id": _player(hass, PAIR)}, blocking=True
        )
    assert control.queries() == [31, 31]

    control.received.clear()
    control.refuse_times = {31: 2}
    with (
        patch("custom_components.playfi.coordinator.TRANSPORT_RETRY_DELAY", 0),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            "media_player", "media_pause", {"entity_id": _player(hass, PAIR)}, blocking=True
        )
    assert control.queries() == [31, 31]


async def test_mute_and_unmute(hass: HomeAssistant, fake_discovery, control) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    player = _player(hass, SPEAKER_A)
    _broadcast(coordinator, SPEAKER_A, volume="30")
    await hass.async_block_till_done()

    await hass.services.async_call(
        "media_player", "volume_mute", {"entity_id": player, "is_volume_muted": True}, blocking=True
    )
    assert control.received[-1].startswith("<api><query>56</query>")
    assert f"<deviceids>{SPEAKER_A}:</deviceids><volumes>255:</volumes>" in control.received[-1]
    await hass.async_block_till_done()  # the refresh after the command (immediate in tests)

    _broadcast(coordinator, SPEAKER_A, volume="255")  # a muted speaker announces 255
    await hass.async_block_till_done()
    state = hass.states.get(player)
    assert state.attributes["is_volume_muted"] is True
    assert state.attributes["volume_level"] == 0.3  # the volume it returns to
    number = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-volume"
    )
    assert hass.states.get(number).state == "30"

    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": player, "is_volume_muted": False},
        blocking=True,
    )
    assert control.received[-1] == (
        "<api><query>17</query><remotevolume><volume>30</volume>"
        "<volumeinternal>30</volumeinternal></remotevolume></api>"
    )


async def test_255_from_elsewhere_is_not_shown_as_muted(
    hass: HomeAssistant, fake_discovery
) -> None:
    """255 / garbage while the app builds a Spotify group (it played loud): keep the volume."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    player = _player(hass, SPEAKER_A)
    _broadcast(coordinator, SPEAKER_A, volume="20")
    await hass.async_block_till_done()
    for raw in ("-1503419940", "255"):
        _broadcast(coordinator, SPEAKER_A, volume=raw)
        await hass.async_block_till_done()
        state = hass.states.get(player)
        assert state.attributes["is_volume_muted"] is False
        assert state.attributes["volume_level"] == 0.2


def test_cover_type_is_taken_from_the_image() -> None:
    from custom_components.playfi.media_player import _image_type

    assert _image_type(b"\x89PNG\r\n\x1a\n...") == "image/png"
    assert _image_type(b"\xff\xd8\xff\xe0...") == "image/jpeg"
    assert _image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert _image_type(b"{}") is None


async def test_cover_url_only_from_trusted_hosts(hass: HomeAssistant, fake_discovery) -> None:
    from custom_components.playfi.media_player import _PlayFiPlayer

    entry = await _setup(hass)
    coordinator = entry.runtime_data
    device = coordinator.devices[SPEAKER_A]
    device.fields.update({"ipaddress": "192.0.2.10", "paired": "192.0.2.48"})

    class Probe(_PlayFiPlayer):
        _main = device

        def _volume_ids(self) -> list[str]:
            return [SPEAKER_A]

    probe = Probe()
    probe.coordinator = coordinator

    def url(value):
        device.fields["metadata"] = {"imageurl": value}
        return probe.media_image_url

    assert url("http://192.0.2.48:41129/1") == "http://192.0.2.48:41129/1"  # the phone
    assert url("/images/airplay_media/x.jpg") == "http://192.0.2.10:8081/images/airplay_media/x.jpg"
    assert url("http://10.9.9.9/admin") is None  # another private host
    device.fields["metadata"] = {
        "imageurl": "http://10.9.9.9:32469/art.jpg",
        "msource": "Dlna_Media",
    }
    assert probe.media_image_url == "http://10.9.9.9:32469/art.jpg"  # DLNA media server
    assert url("https://i.scdn.co/image/abc") == "https://i.scdn.co/image/abc"
    assert url("file:///etc/passwd") is None
    assert url("http://[::1/art.jpg") is None  # incomplete IPv6 address


# ---- Spotify groups ----

SPOTIFY = "Example Spotify"


def _spotify_frames(control: FakeControlPort) -> list[tuple[int, str, list[str]]]:
    """(query, recipient, member list) of every received servicegroup frame."""
    result = []
    for frame in control.received:
        if "<servicegroup>" not in frame:
            continue
        query = int(frame.split("<query>")[1].split("</query>")[0])
        recipient = frame.split("<deviceid>")[1].split("</deviceid>")[0]
        members = [part.split(">", 1)[1].split("<")[0] for part in frame.split("<deviceid-")[1:]]
        result.append((query, recipient, members))
    return result


async def _setup_with_spotify_group(hass: HomeAssistant, fake_discovery) -> MockConfigEntry:
    """Pair A+B leads a Spotify group; only the leader announces it (live 2026-11-05)."""
    devices = example_devices()
    pair = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    devices[SPEAKER_A].fields["multichannel"] = {"name": pair, "channel": "l"}
    devices[SPEAKER_B].fields["multichannel"] = {"name": pair, "channel": "r"}
    devices[SPEAKER_A].fields["servicegroup"] = {
        "name": SPOTIFY,
        "servicetype": "servicetype-spotify-connect",
        "leaderid": SPEAKER_A,
    }
    fake_discovery.devices = devices
    return await _setup(hass)


async def test_create_spotify_group_with_pair_leader(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_pair(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN,
        "create_spotify_group",
        {"leader": _dev(hass, PAIR), "members": [_dev(hass, SOURCE)], "name": SPOTIFY},
        blocking=True,
    )
    members = [SPEAKER_A, SPEAKER_B, SOURCE]
    assert _spotify_frames(control) == [(18, m, members) for m in members]
    frame = control.received[0]
    assert f"<name>{SPOTIFY}</name><oldname></oldname>" in frame
    assert "<servicetype>servicetype-spotify-connect</servicetype>" in frame
    assert f"<leaderid>{SPEAKER_A}</leaderid><deviceid-000>{SPEAKER_A}</deviceid-000>" in frame


async def test_create_spotify_group_refuses_a_member_of_another_group(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_spotify_group(hass, fake_discovery)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "create_spotify_group",
            {"leader": _dev(hass, SOURCE), "members": [_dev(hass, SPEAKER_A)], "name": "X"},
            blocking=True,
        )
    assert control.received == []


async def test_create_spotify_group_rolls_back_when_a_member_refuses(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup(hass)
    control.refuse_frames = {2}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "create_spotify_group",
            {"leader": _dev(hass, SPEAKER_A), "members": [_dev(hass, SOURCE)], "name": SPOTIFY},
            blocking=True,
        )
    assert control.queries() == [18, 18, 19, 19]


async def test_rename_and_delete_spotify_group_reach_both_pair_speakers(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    await _setup_with_spotify_group(hass, fake_discovery)
    # Picking the right speaker of the pair finds the group led by the left one.
    await hass.services.async_call(
        DOMAIN,
        "rename_spotify_group",
        {"group": _dev(hass, SPEAKER_B), "name": "New"},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, "delete_spotify_group", {"group": _dev(hass, PAIR)}, blocking=True
    )
    pair = [SPEAKER_A, SPEAKER_B]
    assert _spotify_frames(control) == [
        (21, SPEAKER_A, pair),
        (21, SPEAKER_B, pair),
        (19, SPEAKER_A, pair),
        (19, SPEAKER_B, pair),
    ]
    assert f"<name>New</name><oldname>{SPOTIFY}</oldname>" in control.received[0]
    assert f"<name>{SPOTIFY}</name><oldname></oldname>" in control.received[2]


async def test_add_to_spotify_group_rebuilds_it_and_guards_the_volume(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    entry = await _setup_with_spotify_group(hass, fake_discovery)
    await hass.services.async_call(
        DOMAIN,
        "add_to_spotify_group",
        {"group": _dev(hass, PAIR), "members": [_dev(hass, SOURCE)], "volume": 12},
        blocking=True,
    )
    old, new = [SPEAKER_A, SPEAKER_B], [SPEAKER_A, SPEAKER_B, SOURCE]
    assert _spotify_frames(control) == [(19, m, old) for m in old] + [(18, m, new) for m in new]

    # The new member blasts at full volume: HA sets it back to the guarded 12.
    coordinator = entry.runtime_data
    loud = example_devices()[SOURCE]
    loud.fields["volume"] = "100"
    control.received.clear()
    coordinator.async_handle_status({SOURCE: loud})
    await hass.async_block_till_done()
    assert control.received == [volume_frame(12)]
    # Within the resend interval nothing more is sent; at 12 the guard stays quiet.
    coordinator.async_handle_status({SOURCE: loud})
    quiet = example_devices()[SOURCE]
    quiet.fields["volume"] = "12"
    coordinator.async_handle_status({SOURCE: quiet})
    await hass.async_block_till_done()
    assert control.received == [volume_frame(12)]


async def test_remove_from_spotify_group_keeps_the_leader(
    hass: HomeAssistant, fake_discovery, control
) -> None:
    devices = example_devices()
    for deviceid in (SPEAKER_A, SOURCE):
        devices[deviceid].fields["servicegroup"] = {
            "name": SPOTIFY,
            "servicetype": "servicetype-spotify-connect",
            "leaderid": SPEAKER_A,
        }
    fake_discovery.devices = devices
    await _setup(hass)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "remove_from_spotify_group",
            {"group": _dev(hass, SOURCE), "members": [_dev(hass, SPEAKER_A)]},
            blocking=True,
        )
    assert control.received == []


async def test_spotify_group_sensor(hass: HomeAssistant, fake_discovery) -> None:
    await _setup_with_spotify_group(hass, fake_discovery)
    registry = er.async_get(hass)
    right = registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_B}-spotify_group")
    tv = registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{SOURCE}-spotify_group")
    state = hass.states.get(right)
    assert state.state == SPOTIFY
    assert state.attributes["leader"] == "Example Speaker A"
    assert state.attributes["members"] == ["Example Speaker A", "Example Speaker B"]
    assert hass.states.get(tv).state == "None"
