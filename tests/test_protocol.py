"""Protocol tests. Fixtures use example data only (RFC 5737 addresses).

Frame shapes here mirror the live-verified captures documented in the README:
group query 8/9 (name/oldname/channel/leader), zone query 13/14 (name/oldname/channel).
"""

from __future__ import annotations

from Crypto.Cipher import Blowfish

from custom_components.playfi.protocol import (
    GRANTED,
    KEY1,
    QUERY_GROUP_ADD,
    QUERY_GROUP_REMOVE,
    QUERY_HEADFI_INPUT,
    QUERY_HEADFI_NEGOTIATE,
    QUERY_ZONE_ADD,
    QUERY_ZONE_REMOVE,
    announce_pulse,
    decrypt_frame,
    dsp_delay_frame,
    encrypt_frame,
    group_frame,
    headfi_frame,
    parse_announce_reply,
    parse_reply,
    remote_close_frame,
    volume_frame,
    zone_frame,
)

EXAMPLE_DEVICE = "1122334455667788"
EXAMPLE_GROUP = "Example Group"


def test_roundtrip():
    wire = encrypt_frame("<api><query>3</query></api>")
    pt = decrypt_frame(wire)
    assert pt == b"<api><query>3</query></api>\n"


def test_wire_shape():
    wire = encrypt_frame("x" * 50)
    assert wire.endswith(b"\n")
    cipher = wire[:-1]
    assert len(cipher) % 8 == 0
    # Blowfish(KEY1, ECB) of the padded body round-trips to the plaintext.
    plain = Blowfish.new(KEY1, Blowfish.MODE_ECB).decrypt(cipher)
    assert plain.startswith(b"x" * 50)
    pad = plain[-1]
    assert 1 <= pad <= 8 and plain.endswith(bytes([pad]) * pad)


def test_group_frame_shape():
    add = group_frame(QUERY_GROUP_ADD, EXAMPLE_DEVICE, EXAMPLE_GROUP, channel="s")
    assert add == (
        f"<api><query>8</query><deviceid>{EXAMPLE_DEVICE}</deviceid><group>"
        f"<name>{EXAMPLE_GROUP}</name><oldname>{EXAMPLE_GROUP}</oldname>"
        f"<channel>s</channel><leader></leader></group></api>"
    )
    rm = group_frame(QUERY_GROUP_REMOVE, EXAMPLE_DEVICE, EXAMPLE_GROUP)
    assert "<query>9</query>" in rm
    assert "<channel></channel>" in rm


def test_zone_frame_shape():
    add = zone_frame(QUERY_ZONE_ADD, EXAMPLE_DEVICE, "example-zone", channel="l")
    assert add == (
        f"<api><query>13</query><deviceid>{EXAMPLE_DEVICE}</deviceid><multichannel>"
        f"<name>example-zone</name><oldname>example-zone</oldname>"
        f"<channel>l</channel></multichannel></api>"
    )
    rm = zone_frame(QUERY_ZONE_REMOVE, EXAMPLE_DEVICE, "example-zone", channel="l")
    assert "<query>14</query>" in rm


def test_volume_frame_shape():
    # Byte-identical to the live Android capture (query 17, volume == volumeinternal).
    frame = volume_frame(25)
    assert frame == (
        "<api><query>17</query><remotevolume>"
        "<volume>25</volume><volumeinternal>25</volumeinternal>"
        "</remotevolume></api>"
    )
    wire = encrypt_frame(frame)
    assert decrypt_frame(wire) == frame.encode() + b"\n"


def test_dsp_delay_frame_shape():
    # Shape of the decrypted Sync Helper capture (query 36, delay in ms).
    frame = dsp_delay_frame(140)
    assert frame == "<api><query>36</query><dspdelay><delayms>140</delayms></dspdelay></api>"
    assert decrypt_frame(encrypt_frame(frame)) == frame.encode() + b"\n"


def test_dsp_delay_property():
    from custom_components.playfi.protocol import PlayFiDevice

    assert PlayFiDevice("x", {"additionaldspdelay": "270"}).dsp_delay == 270
    assert PlayFiDevice("x", {}).dsp_delay is None


def test_headfi_frame_shape():
    # Frame shapes mirror the live-verified app capture (example device ids).
    inp = headfi_frame(QUERY_HEADFI_INPUT, EXAMPLE_DEVICE, "ExampleInput")
    assert inp == (
        f"<api><query>39</query><headfi><deviceid>{EXAMPLE_DEVICE}</deviceid>"
        "<input>ExampleInput</input><headphoneonly>0</headphoneonly></headfi></api>"
    )
    neg = headfi_frame(QUERY_HEADFI_NEGOTIATE, EXAMPLE_DEVICE)
    assert neg == (
        f"<api><query>34</query><headfi><deviceid>{EXAMPLE_DEVICE}</deviceid>"
        "<input></input><headphoneonly>0</headphoneonly></headfi></api>"
    )


def test_remote_close_frame():
    frame = remote_close_frame()
    assert "<query>3</query>" in frame
    assert "<source>remoteclose</source>" in frame
    # Neutral client identity (no app/device impersonation), no personal data.
    assert "homeassistant" in frame and "ha-playfi" in frame
    wire = encrypt_frame(frame)
    assert decrypt_frame(wire) == frame.encode() + b"\n"


def test_parse_reply():
    # Real replies carry trailing junk after the frame.
    junk = b"\x00a" + b"garbage\x00binary\x01junk" * 30
    tag, status = parse_reply(b"\n<api><group_add_device>granted</group_add_device></api>" + junk)
    assert (tag, status) == ("group_add_device", GRANTED)

    tag, status = parse_reply(b"<api><add_multichannel>granted</add_multichannel></api>")
    assert (tag, status) == ("add_multichannel", GRANTED)

    tag, status = parse_reply(b"\n<api><cancel>error</cancel></api>\n\x00\x00")
    assert (tag, status) == ("cancel", "error")

    assert parse_reply(b"") == (None, None)


def test_announce_pulse_shape():
    pulse = announce_pulse(10108)
    assert len(pulse) == 296
    assert len(pulse) % 8 == 0
    plain = Blowfish.new(KEY1, Blowfish.MODE_ECB).decrypt(pulse)
    assert b"phone-to-speaker-announce-broadcast-pulse" in plain
    assert b"<port>10108</port>" in plain


def test_parse_announce_reply_example_data():
    # Example data per RFC 5737 (192.0.2.x); shape mirrors real device replies.
    payload = (
        "<api><phoruslink><event><payload>"
        "<deviceid>1122334455667788</deviceid>"
        "<ipaddress>192.0.2.10</ipaddress><port>10113</port>"
        "<pair>1</pair><online>1</online>"
        "<devicemake>EXAMPLE</devicemake><devicemodel>MODEL-100</devicemodel>"
        "<name>Example Speaker</name>"
        "<group><id>99887766554433221100</id><channel>s</channel>"
        "<name>Example Group</name><leader>1122334455667788</leader></group>"
        "<multichannel><name>Example Zone</name><channel>l</channel></multichannel>"
        "<volume>42</volume>"
        "</payload></event></phoruslink></api>"
    )
    body = payload.encode()
    import binascii

    from Crypto.Cipher import Blowfish as _B

    pad = 8 - (len(body) % 8)
    ct = _B.new(KEY1, _B.MODE_ECB).encrypt(body + bytes([pad]) * pad)
    devices = parse_announce_reply(binascii.hexlify(ct))
    assert list(devices) == ["1122334455667788"]
    dev = devices["1122334455667788"]
    assert dev.ip == "192.0.2.10"
    assert dev.name == "Example Speaker"
    assert dev.group["name"] == "Example Group"
    assert dev.group["leader"] == "1122334455667788"
    assert dev.multichannel["channel"] == "l"
    assert dev.volume == 42


def test_parse_announce_reply_negatives():
    assert parse_announce_reply(b"not hex at all!!") == {}
    assert parse_announce_reply(b"") == {}
    import binascii

    from Crypto.Cipher import Blowfish as _B

    body = b"no api frame here"
    pad = 8 - (len(body) % 8)
    ct = _B.new(KEY1, _B.MODE_ECB).encrypt(body + bytes([pad]) * pad)
    assert parse_announce_reply(binascii.hexlify(ct)) == {}


def test_frames_escape_xml_special_characters():
    frame = group_frame(QUERY_GROUP_ADD, EXAMPLE_DEVICE, "Rock & <Roll>")
    assert "<name>Rock &amp; &lt;Roll&gt;</name>" in frame
    assert "<oldname>Rock &amp; &lt;Roll&gt;</oldname>" in frame
    # Plain names stay byte-identical to the captured app frames.
    assert "<name>Example Group</name>" in group_frame(
        QUERY_GROUP_ADD, EXAMPLE_DEVICE, EXAMPLE_GROUP
    )
    assert "<input>A&amp;B</input>" in headfi_frame(QUERY_HEADFI_INPUT, EXAMPLE_DEVICE, "A&B")


def test_zone_name_and_members():
    from custom_components.playfi.protocol import PlayFiDevice

    dev = PlayFiDevice(
        deviceid="aa",
        fields={"multichannel": {"name": "Example Pair$1122$3344", "channel": "r"}},
    )
    assert dev.zone_name == "Example Pair"
    assert dev.zone_member_ids == ["1122", "3344"]
    assert dev.zone_channel == "r"
    assert PlayFiDevice(deviceid="bb").zone_name == ""


def test_parse_status_broadcast_example_data():
    """Status broadcasts are raw (not hex) Blowfish of the same payload shape."""
    from custom_components.playfi.protocol import parse_status_broadcast

    body = (
        '<?xml version="1.0" encoding="UTF-8"?><api><phoruslink><event>'
        "<type>msg-phorus-broadcast-device-status</type><payload>"
        "<deviceid>1122334455667788</deviceid><ipaddress>192.0.2.10</ipaddress>"
        "<name>Example Speaker</name><volume>47</volume><extin>off</extin>"
        "</payload></event></phoruslink></api>"
    ).encode()
    data = Blowfish.new(KEY1, Blowfish.MODE_ECB).encrypt(body + b"\x00" * (-len(body) % 8))
    devices = parse_status_broadcast(data + b"\x01\x02")  # trailing non-block bytes ignored
    assert devices["1122334455667788"].volume == 47
    assert parse_status_broadcast(b"") == {}
    assert parse_status_broadcast(announce_pulse(10108)) == {}  # a controller pulse


def _broadcast_bytes(body: str) -> bytes:
    raw = (
        '<?xml version="1.0" encoding="UTF-8"?><api><phoruslink><event>'
        f"<type>msg-phorus-broadcast-device-status</type><payload>{body}"
        "</payload></event></phoruslink></api>"
    ).encode()
    return Blowfish.new(KEY1, Blowfish.MODE_ECB).encrypt(raw + b"\x00" * (-len(raw) % 8))


def test_metadata_and_transport_controls_are_parsed():
    from custom_components.playfi.protocol import parse_status_broadcast

    data = _broadcast_bytes(
        "<deviceid>1122334455667788</deviceid><ipaddress>192.0.2.10</ipaddress>"
        "<metadata><artist>Example Artist</artist><trackname>Example Track</trackname>"
        "<msource>spotify_media</msource><transportcontrols>"
        "<type>BUTTON</type><name>PLAY_PAUSE</name><enabled>1</enabled><selected>0</selected>"
        "<type>BUTTON</type><name>NEXT</name><enabled>1</enabled><selected>0</selected>"
        "<type>BUTTON</type><name>PREVIOUS</name><enabled>0</enabled><selected>0</selected>"
        "</transportcontrols></metadata>"
    )
    device = parse_status_broadcast(data)["1122334455667788"]
    assert device.meta("trackname") == "Example Track"
    assert device.meta("msource") == "spotify_media"
    assert device.transport_controls == {"PLAY_PAUSE": True, "NEXT": True, "PREVIOUS": False}


def test_transport_frames():
    from custom_components.playfi.protocol import (
        TRANSPORT_NEXT,
        TRANSPORT_SHUFFLE_ON,
        transport_frame,
    )

    assert transport_frame(TRANSPORT_NEXT) == "<api><query>31</query><transport>5</transport></api>"
    assert transport_frame(TRANSPORT_SHUFFLE_ON).endswith("<transport>0</transport></api>")


def test_mute_frame_and_muted_volume():
    from custom_components.playfi.protocol import PlayFiDevice, mute_frame

    assert mute_frame("1122334455667788") == (
        "<api><query>56</query><remotevolumes><deviceids>1122334455667788:</deviceids>"
        "<volumes>255:</volumes><internalvolumes>255:</internalvolumes></remotevolumes></api>"
    )
    muted = PlayFiDevice(deviceid="1", fields={"volume": "255"})
    assert muted.raw_volume == 255 and muted.volume is None
    assert PlayFiDevice(deviceid="1", fields={"volume": "25"}).volume == 25
    # Seen while the app adds a speaker to a Spotify group: not a volume.
    assert PlayFiDevice(deviceid="1", fields={"volume": "-1503419940"}).volume is None


def test_unknown_tag_from_the_app_is_empty():
    from custom_components.playfi.protocol import PlayFiDevice

    device = PlayFiDevice(
        deviceid="1", fields={"metadata": {"trackname": "Example", "artist": "<unknown>"}}
    )
    assert device.meta("trackname") == "Example"
    assert device.meta("artist") == ""


def test_status_listener_ignores_broadcasts_about_other_devices():
    """The key is public: a broadcast only counts for the device that sent it."""
    from custom_components.playfi.discovery import _StatusProtocol

    seen = []
    proto = _StatusProtocol(seen.append)
    data = _broadcast_bytes(
        "<deviceid>1122334455667788</deviceid><ipaddress>192.0.2.10</ipaddress><volume>5</volume>"
    )
    proto.datagram_received(data, ("192.0.2.99", 10102))
    assert seen == []
    proto.datagram_received(data, ("192.0.2.10", 10102))
    assert list(seen[0]) == ["1122334455667788"]


def test_hidden_source_is_not_an_aux_input():
    from custom_components.playfi.protocol import PlayFiDevice

    assert PlayFiDevice(deviceid="1", fields={"extin": "hide src:Presets"}).aux_input == ""
    assert PlayFiDevice(deviceid="1", fields={"extin": "AndroidTV"}).aux_input == "AndroidTV"


def test_remote_volumes_frame():
    from custom_components.playfi.protocol import remote_volumes_frame

    assert remote_volumes_frame({"aa": 20, "bb": 10}) == (
        "<api><query>56</query><remotevolumes><deviceids>aa:bb:</deviceids>"
        "<volumes>20:10:</volumes><internalvolumes>20:10:</internalvolumes></remotevolumes></api>"
    )


def test_service_group_frame_matches_the_app() -> None:
    from custom_components.playfi.protocol import service_group_frame

    assert service_group_frame(18, "aa", "Example Spotify", "aa", ["aa", "bb"]) == (
        "<api><query>18</query><deviceid>aa</deviceid><servicegroup>"
        "<name>Example Spotify</name><oldname></oldname>"
        "<servicetype>servicetype-spotify-connect</servicetype><leaderid>aa</leaderid>"
        "<deviceid-000>aa</deviceid-000><deviceid-001>bb</deviceid-001></servicegroup></api>"
    )


def test_service_group_ignores_a_removed_group() -> None:
    from custom_components.playfi.protocol import PlayFiDevice

    device = PlayFiDevice(
        "aa", {"servicegroup": {"name": "X", "servicetype": "no", "leaderid": "aa"}}
    )
    assert device.service_group == {}
