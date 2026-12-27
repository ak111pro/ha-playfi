"""Play-Fi wire protocol: Blowfish framing, control query frames, announce parsing.

Reverse engineered from the DTS Play-Fi PC app 3.10.28 and verified against real
speakers (see README). Everything here is static, device-independent protocol
data: KEY1 and the announce pulse are embedded in the Play-Fi SDK by DTS itself.

Verified control-channel flow (device port 10113):
- open TCP connection to the device,
- send Blowfish(KEY1, ECB, PKCS7) ciphertext of the plaintext frame + trailing b"\\n",
- read one ciphertext frame (terminated by b"\\n"), decrypt,
- replies look like <api><group_add_device>granted</group_add_device></api>
  (the decrypted reply can contain trailing junk after the frame -> extract the frame).

Verified query numbers on the control channel:
  3 cancel (probe; with <source>remoteclose</source> it closes an aux/headfi zone — live-verified)
  8 group_add_device    9 group_remove_device
  12 group_delete      13 add_multichannel   14 remove_multichannel
  15 rename_multichannel (static analysis only, not live-tested)
  17 set volume, absolute 0-100, affects only the device the frame is sent to
     (live-verified 2026-11-02, incl. on each half of a stereo pair)
  36 extra audio delay in ms ("Sync Helper" in the app; capture-verified 2026-11-03,
     mirrored in the announce as additionaldspdelay)
  34 headfi negotiate   39 headfi input switch
Aux-zone flow (live-verified 2026-10-31/11-01, TV aux-in audio heard on a speaker pair):
  open:  39 to the source device, then 34 to every member INCLUDING the source.
  close: 3 remoteclose to the source. No group or multichannel operations involved.
"""

from __future__ import annotations

import binascii
from dataclasses import dataclass, field
import re
from typing import Any
from xml.sax.saxutils import escape

from Crypto.Cipher import Blowfish

# Static Blowfish key embedded in the Play-Fi SDK (same for all devices/apps).
KEY1 = b"qAC3A4e26uDrpqUM"

ANNOUNCE_PORT = 10102
CONTROL_PORT = 10113

QUERY_CANCEL = 3
QUERY_GROUP_ADD = 8
QUERY_GROUP_REMOVE = 9
QUERY_GROUP_RENAME = 11  # live-verified 2026-11-08 (app capture: one frame to one member)
QUERY_GROUP_DELETE = 12
QUERY_ZONE_ADD = 13
QUERY_ZONE_REMOVE = 14
QUERY_ZONE_RENAME = 15
QUERY_SET_VOLUME = 17
QUERY_DSP_DELAY = 36
QUERY_ZONE_SWAP = 40
QUERY_TRANSPORT = 31
# Query 31 codes, all live-verified (6/7 by ear 2026-11-03; the rest 2026-11-04 with Spotify and
# a local file from the app). The speaker grants every code, whether the source acts or not:
# Spotify follows 0-5 and 8/9; the app's local player follows 4/5 and 8/9 only.
TRANSPORT_SHUFFLE_ON = 0
TRANSPORT_SHUFFLE_OFF = 1
TRANSPORT_REPEAT_ON = 2
TRANSPORT_REPEAT_OFF = 3
TRANSPORT_PREVIOUS = 4
TRANSPORT_NEXT = 5
TRANSPORT_PLAY = 6
TRANSPORT_PAUSE = 7
TRANSPORT_SHUFFLE_TOGGLE = 8
# Spotify: off <-> all. The app's local player: off -> all -> one -> off.
TRANSPORT_REPEAT_CYCLE = 9
QUERY_REMOTE_VOLUMES = 56
# Volume 255 in a query-56 write mutes the speaker; it then announces volume 255 (live 2026-11-04).
MUTED_VOLUME = 255
QUERY_HEADFI_NEGOTIATE = 34
QUERY_HEADFI_INPUT = 39
# Spotify (service) groups, wire-verified from the app (2026-11-04 pair captures, 2026-11-05 full
# create -> rename -> delete cycle): 18 add, 19 remove (permanent delete), 21 rename.
QUERY_SERVICE_GROUP_ADD = 18
QUERY_SERVICE_GROUP_REMOVE = 19
QUERY_SERVICE_GROUP_RENAME = 21
SERVICE_TYPE_SPOTIFY = "servicetype-spotify-connect"

GRANTED = "granted"

_ANNOUNCE_PULSE = (
    '<?xml version="1.0" encoding="UTF-8"?><api><phoruslink><event><type>'
    "phone-to-speaker-announce-broadcast-pulse</type><payload>"
    "<protocolversion>1.1</protocolversion><devicemake>deviceMake</devicemake>"
    "<devicemodel>deviceModel</devicemodel><port>{port}</port></payload></event>"
    "</phoruslink></api>"
)
_PULSE_PADDED_LEN = 296


def announce_pulse(listen_port: int) -> bytes:
    """Encrypted announce-broadcast pulse; devices dial back on listen_port."""
    pt = _ANNOUNCE_PULSE.format(port=listen_port).encode()
    pad = _PULSE_PADDED_LEN - len(pt)
    if pad < 0:
        raise ValueError("announce pulse template too long")
    return Blowfish.new(KEY1, Blowfish.MODE_ECB).encrypt(pt + b"\x00" * pad)


def encrypt_frame(plaintext: str) -> bytes:
    """Blowfish(KEY1, ECB, PKCS7) of the frame + trailing newline on the wire."""
    pt = plaintext.encode()
    if not pt.endswith(b"\n"):
        pt += b"\n"
    pad = 8 - (len(pt) % 8)
    return Blowfish.new(KEY1, Blowfish.MODE_ECB).encrypt(pt + bytes([pad]) * pad) + b"\n"


def decrypt_frame(ct: bytes) -> bytes:
    ct = ct.rstrip(b"\n")
    ct = ct[: (len(ct) // 8) * 8]
    pt = Blowfish.new(KEY1, Blowfish.MODE_ECB).decrypt(ct)
    pad = pt[-1]
    if 1 <= pad <= 8 and pt.endswith(bytes([pad]) * pad):
        pt = pt[:-pad]
    return pt


@dataclass
class PlayFiDevice:
    """One device record from the announce XML (raw fields kept as parsed)."""

    deviceid: str
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def ip(self) -> str:
        return str(self.fields.get("ipaddress", ""))

    @property
    def name(self) -> str:
        return str(self.fields.get("name", ""))

    @property
    def group(self) -> dict:
        g = self.fields.get("group")
        return g if isinstance(g, dict) else {}

    @property
    def multichannel(self) -> dict:
        m = self.fields.get("multichannel")
        return m if isinstance(m, dict) else {}

    @property
    def zone_name(self) -> str:
        """Display name of the zone / stereo pair ("Living Room$id$id" -> "Living Room")."""
        return self.multichannel.get("name", "").split("$", 1)[0]

    @property
    def zone_member_ids(self) -> list[str]:
        """Device ids encoded in the zone name after the display name (live data: 2 for a pair)."""
        return [part for part in self.multichannel.get("name", "").split("$")[1:] if part]

    @property
    def zone_channel(self) -> str:
        return self.multichannel.get("channel", "")

    @property
    def aux_input(self) -> str:
        """Input shared as an aux zone source ("" when none; live: extin=AndroidTV / off)."""
        value = str(self.fields.get("extin", "")).strip()
        # Live 2026-11-04: "hide src:Presets" for a moment after DLNA playback, not an input.
        if value.lower() in ("", "off") or value.lower().startswith("hide src"):
            return ""
        return value

    @property
    def paired_ip(self) -> str:
        """IP of the aux-zone source this device plays from ("" when none).

        Live data: members carry the source's IP; the source itself carries 888.888.888.888.
        """
        value = str(self.fields.get("paired", "")).strip()
        return "" if value in ("", "888.888.888.888") else value

    @property
    def volume(self) -> int | None:
        """Announced volume 0-100; None for anything else.

        Outside 0-100 the value is not a volume: 255 after HA's mute (silent), but also while
        the app adds a speaker to a Spotify group (then it played at full volume, live
        2026-11-04), and a garbage number (-1503419940) in the same moment.
        """
        raw = self.raw_volume
        return raw if raw is not None and 0 <= raw <= 100 else None

    @property
    def raw_volume(self) -> int | None:
        try:
            return int(self.fields.get("volume"))
        except (TypeError, ValueError):
            return None

    def meta(self, key: str) -> str:
        """A track-info tag (trackname, artist, album, imageurl, msource, station).

        Read from the payload itself or from one nested element that carries it, since the
        exact nesting has not been pinned down from a live capture yet.
        """
        value = self.fields.get(key)
        if not isinstance(value, str):
            value = next(
                (
                    nested[key]
                    for nested in self.fields.values()
                    if isinstance(nested, dict) and isinstance(nested.get(key), str)
                ),
                "",
            )
        value = value.strip()
        # The app sends "<unknown>" for a file without that tag.
        return "" if value.lower() == "<unknown>" else value

    @property
    def transport_controls(self) -> dict[str, bool] | None:
        """Buttons the current source offers ({"NEXT": True, ...}); None if not announced."""
        controls = self.fields.get("metadata", {})
        controls = controls.get("transportcontrols") if isinstance(controls, dict) else None
        return controls if isinstance(controls, dict) else None

    @property
    def pstate(self) -> str:
        """Raw play state: 1 = playing, 2 = paused, 0/missing = idle (announce correlation)."""
        return str(self.fields.get("pstate", "")).strip()

    @property
    def service_group(self) -> dict[str, str]:
        """The Spotify group this device announces ({} when none).

        Live data: <servicegroup><name/><servicetype/><leaderid/></servicegroup>; after a delete the
        block can stay with servicetype "no" for a moment.
        """
        sg = self.fields.get("servicegroup")
        if not isinstance(sg, dict) or not sg.get("name"):
            return {}
        if sg.get("servicetype", "") in ("", "no"):
            return {}
        return {k: str(v) for k, v in sg.items()}

    @property
    def dsp_delay(self) -> int | None:
        """Extra audio delay in ms that the app's Sync Helper sets (announce additionaldspdelay)."""
        try:
            return int(self.fields.get("additionaldspdelay"))
        except (TypeError, ValueError):
            return None


def parse_announce_reply(body: bytes) -> dict[str, PlayFiDevice]:
    """Decode one announce reply: ASCII-hex Blowfish(KEY1, ECB) device-list XML."""
    try:
        pt = Blowfish.new(KEY1, Blowfish.MODE_ECB).decrypt(binascii.unhexlify(body.strip()))
    except (binascii.Error, ValueError):
        return {}
    return _parse_device_xml(pt)


def parse_status_broadcast(data: bytes) -> dict[str, PlayFiDevice]:
    """Decode a device's own status broadcast (UDP 10102, every ~2.5 s; live-verified).

    Raw binary Blowfish(KEY1, ECB) of a msg-phorus-broadcast-device-status event whose
    payload has the same fields as the announce reply. Other datagrams on the port
    (e.g. controller pulses) decode to no device and are ignored.
    """
    ct = data[: (len(data) // 8) * 8]
    if not ct:
        return {}
    return _parse_device_xml(Blowfish.new(KEY1, Blowfish.MODE_ECB).decrypt(ct))


def _parse_device_xml(pt: bytes) -> dict[str, PlayFiDevice]:
    end = pt.rfind(b"</api>")
    if end < 0:
        return {}
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(pt[: end + 6].decode("utf-8", "replace"))
    except Exception:
        return {}
    payload = root.find("./phoruslink/event/payload")
    if payload is None:
        return {}
    devices: dict[str, PlayFiDevice] = {}
    cur: PlayFiDevice | None = None
    for el in payload:
        if el.tag == "deviceid":
            cur = PlayFiDevice(deviceid=(el.text or "").strip())
        elif cur is not None:
            if len(el):
                cur.fields[el.tag] = _element_dict(el)
            else:
                cur.fields[el.tag] = (el.text or "").strip()
        if cur and cur.deviceid and cur.deviceid not in devices:
            devices[cur.deviceid] = cur
    return devices


def _element_dict(el) -> dict:
    """One nested element as {tag: text}; inside it, `transportcontrols` (repeated
    name/enabled siblings, e.g. PLAY_PAUSE / NEXT / PREVIOUS) becomes {name: enabled}."""
    result: dict = {}
    for child in el:
        if child.tag == "transportcontrols":
            names = [(n.text or "").strip() for n in child.findall("name")]
            enabled = [(e.text or "").strip() for e in child.findall("enabled")]
            result[child.tag] = {n: e == "1" for n, e in zip(names, enabled) if n}
        else:
            result[child.tag] = (child.text or "").strip()
    return result


def _x(value: str) -> str:
    """Escape a text value for an XML element (plain names stay byte-identical)."""
    return escape(str(value))


def group_frame(
    query: int,
    deviceid: str,
    name: str,
    oldname: str | None = None,
    channel: str = "",
    leader: str = "",
) -> str:
    """Group control frame (verified: join with channel 's', leave with empty channel)."""
    oldname = name if oldname is None else oldname
    deviceid, name, oldname, channel, leader = map(_x, (deviceid, name, oldname, channel, leader))
    return (
        f"<api><query>{query}</query><deviceid>{deviceid}</deviceid><group>"
        f"<name>{name}</name><oldname>{oldname}</oldname><channel>{channel}</channel>"
        f"<leader>{leader}</leader></group></api>"
    )


def zone_frame(
    query: int, deviceid: str, name: str, oldname: str | None = None, channel: str = ""
) -> str:
    """Multichannel zone frame (13 add / 14 remove / 40 swap live-verified 2026-11-03)."""
    oldname = name if oldname is None else oldname
    deviceid, name, oldname, channel = map(_x, (deviceid, name, oldname, channel))
    return (
        f"<api><query>{query}</query><deviceid>{deviceid}</deviceid><multichannel>"
        f"<name>{name}</name><oldname>{oldname}</oldname><channel>{channel}</channel>"
        f"</multichannel></api>"
    )


def service_group_frame(
    query: int,
    deviceid: str,
    name: str,
    leader_id: str,
    member_ids: list[str],
    oldname: str = "",
    service_type: str = SERVICE_TYPE_SPOTIFY,
) -> str:
    """Spotify group frame (queries 18 / 19 / 21), shape verbatim from the app's captures.

    deviceid is the device the frame is sent to; members are listed as deviceid-000, -001, ...
    with the leader first. oldname is only set for a rename (21); add and remove send it empty.
    """
    members = "".join(
        f"<deviceid-{index:03d}>{_x(member)}</deviceid-{index:03d}>"
        for index, member in enumerate(member_ids)
    )
    return (
        f"<api><query>{query}</query><deviceid>{_x(deviceid)}</deviceid><servicegroup>"
        f"<name>{_x(name)}</name><oldname>{_x(oldname)}</oldname>"
        f"<servicetype>{_x(service_type)}</servicetype><leaderid>{_x(leader_id)}</leaderid>"
        f"{members}</servicegroup></api>"
    )


def headfi_frame(query: int, deviceid: str, input_name: str = "") -> str:
    """Headfi aux-zone frame (live-verified frame shape from the Play-Fi app).

    39 switches the source device's external input on (input_name, e.g. 'AndroidTV'),
    34 negotiates a zone member (empty input), including the source itself.
    """
    deviceid, input_name = _x(deviceid), _x(input_name)
    return (
        f"<api><query>{query}</query><headfi>"
        f"<deviceid>{deviceid}</deviceid><input>{input_name}</input>"
        f"<headphoneonly>0</headphoneonly></headfi></api>"
    )


def remote_close_frame() -> str:
    """Zone teardown frame (live-verified): query 3 + remoteclose to the source device.

    Neutral client identity is accepted by the devices (no app/device impersonation needed).
    """
    return (
        "<api><query>3</query><source>remoteclose</source><deviceid></deviceid>"
        "<devicemake>homeassistant</devicemake><devicemodel>ha-playfi</devicemodel>"
        "<devicename></devicename><deviceappalias></deviceappalias></api>"
    )


def transport_frame(code: int) -> str:
    """Transport frame (query 31, codes above); the target is the device it is sent to."""
    return f"<api><query>{QUERY_TRANSPORT}</query><transport>{int(code)}</transport></api>"


def remote_volumes_frame(volumes: dict[str, int]) -> str:
    """Query 56: set several devices' volumes in one frame (parallel lists, trailing `:`).

    Live-verified 2026-11-04: sent to an aux zone's source (the TV) with the members' ids, all
    members changed at once (the app's group slider does the same).
    """
    ids = "".join(f"{_x(deviceid)}:" for deviceid in volumes)
    values = "".join(f"{int(v)}:" for v in volumes.values())
    return (
        f"<api><query>{QUERY_REMOTE_VOLUMES}</query><remotevolumes>"
        f"<deviceids>{ids}</deviceids><volumes>{values}</volumes>"
        f"<internalvolumes>{values}</internalvolumes></remotevolumes></api>"
    )


def mute_frame(deviceid: str) -> str:
    """Mute one device: query 56 with volume 255, sent to that device (live-verified 2026-11-04).

    Unmuting is a normal volume write (query 17) with the volume to return to.
    """
    return remote_volumes_frame({deviceid: MUTED_VOLUME})


def volume_frame(volume: int) -> str:
    """Set-volume frame (live-verified 2026-11-02 against the Play-Fi app capture).

    Absolute 0-100 value; `volume` and `volumeinternal` carry the same number in every
    observed and sent frame. The frame selects its target by which device's control port
    it is sent to — it never names a device. Reply is a fixed `granted`, never the value.
    """
    return (
        f"<api><query>{QUERY_SET_VOLUME}</query><remotevolume>"
        f"<volume>{volume}</volume><volumeinternal>{volume}</volumeinternal>"
        f"</remotevolume></api>"
    )


def dsp_delay_frame(delay_ms: int) -> str:
    """Sync Helper frame: extra audio delay in ms for the device it is sent to.

    Shape from the decrypted app capture (2026-11-03: 140, 270 and back to 0 ms); the reply is a
    fixed `<api><dspdelay>granted</dspdelay></api>`, the new value shows up in the announce.
    """
    return (
        f"<api><query>{QUERY_DSP_DELAY}</query><dspdelay>"
        f"<delayms>{delay_ms}</delayms></dspdelay></api>"
    )


_FRAME_RE = re.compile(r"<api><(\w+)>(.*?)</\1></api>")


def parse_reply(plaintext: bytes) -> tuple[str | None, str | None]:
    """Return (reply_tag, status) from a control reply, ignoring trailing junk."""
    m = _FRAME_RE.search(plaintext.decode("latin-1"))
    if not m:
        return None, None
    return m.group(1), m.group(2)
