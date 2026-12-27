"""Test helpers: example devices, encrypted announce replies and a fake control port.

Example data only (RFC 5737 addresses, made-up ids).
"""

from __future__ import annotations

import asyncio
import binascii
from dataclasses import dataclass, field

from Crypto.Cipher import Blowfish

from custom_components.playfi.protocol import KEY1, PlayFiDevice, decrypt_frame, encrypt_frame

SPEAKER_A = "1122334455667788"
SPEAKER_B = "8877665544332211"
SOURCE = "aabbccddeeff0011"


def make_device(deviceid: str, name: str, ip: str = "127.0.0.1", group: str = "") -> PlayFiDevice:
    fields: dict = {"ipaddress": ip, "name": name, "devicemodel": "MODEL-100", "volume": "30"}
    if group:
        fields["group"] = {"name": group, "channel": "s", "leader": deviceid}
    return PlayFiDevice(deviceid=deviceid, fields=fields)


def example_devices(group_a: str = "Example Group") -> dict[str, PlayFiDevice]:
    return {
        SPEAKER_A: make_device(SPEAKER_A, "Example Speaker A", group=group_a),
        SPEAKER_B: make_device(SPEAKER_B, "Example Speaker B"),
        SOURCE: make_device(SOURCE, "Example TV"),
    }


def announce_reply(deviceid: str, name: str, ip: str) -> bytes:
    """An announce reply as a device sends it on the dial-back connection."""
    body = (
        "<api><phoruslink><event><payload>"
        f"<deviceid>{deviceid}</deviceid><ipaddress>{ip}</ipaddress><name>{name}</name>"
        "</payload></event></phoruslink></api>"
    ).encode()
    pad = 8 - (len(body) % 8)
    return binascii.hexlify(
        Blowfish.new(KEY1, Blowfish.MODE_ECB).encrypt(body + bytes([pad]) * pad)
    )


@dataclass
class FakeControlPort:
    """Answers control frames like a speaker; status per query number can be overridden."""

    received: list[str] = field(default_factory=list)
    refuse_queries: set[int] = field(default_factory=set)
    # query -> number of times to answer `refuse_status` before granting
    refuse_times: dict[int, int] = field(default_factory=dict)
    refuse_status: str = "denied"
    # 1-based positions in `received` that are refused (e.g. {2}: the second frame)
    refuse_frames: set[int] = field(default_factory=set)
    server: asyncio.Server | None = None

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)

    async def stop(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = await reader.read(65536)
        frame = decrypt_frame(raw).decode().strip()
        self.received.append(frame)
        query = int(frame.split("<query>")[1].split("</query>")[0])
        status = "granted"
        if query in self.refuse_queries or len(self.received) in self.refuse_frames:
            status = "denied"
        elif self.refuse_times.get(query, 0) > 0:
            self.refuse_times[query] -= 1
            status = self.refuse_status
        writer.write(encrypt_frame(f"<api><headfi>{status}</headfi></api>"))
        await writer.drain()
        writer.close()

    def queries(self) -> list[int]:
        return [int(f.split("<query>")[1].split("</query>")[0]) for f in self.received]
