"""Announce-based device discovery: UDP pulse on 10102, devices dial back on our TCP port."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging

from .const import PULSE_INTERVAL
from .protocol import (
    ANNOUNCE_PORT,
    PlayFiDevice,
    announce_pulse,
    parse_announce_reply,
    parse_status_broadcast,
)

_LOGGER = logging.getLogger(__name__)

MAX_REPLY_BYTES = 256 * 1024


class _PingProtocol(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
        # Device announce replies arrive on the TCP listener, not here.
        pass


class AnnounceDiscovery:
    """Sends announce pulses on demand and collects the device-list replies.

    The TCP listener stays open while the integration runs (devices dial back to it);
    pulses are only sent during poll(), so the speakers are not woken every few seconds.
    """

    def __init__(self, targets: list[str], listen_port: int) -> None:
        self._targets = targets
        self._listen_port = listen_port
        self._pulse = announce_pulse(listen_port)
        self._devices: dict[str, PlayFiDevice] = {}
        self._collecting = False
        self._transport: asyncio.DatagramTransport | None = None
        self._server: asyncio.Server | None = None
        self._poll_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._server is not None:
            return
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            _PingProtocol, local_addr=("0.0.0.0", 0), allow_broadcast=True
        )
        try:
            self._server = await asyncio.start_server(
                self._handle_client, "0.0.0.0", self._listen_port
            )
        except OSError as err:
            self._transport.close()
            self._transport = None
            raise OSError(f"announce listen port {self._listen_port} unavailable: {err}") from err

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._transport:
            self._transport.close()
            self._transport = None

    def send_pulses(self) -> None:
        if self._transport is None:
            return
        for target in self._targets:
            try:
                self._transport.sendto(self._pulse, (target, ANNOUNCE_PORT))
            except OSError as err:
                _LOGGER.debug("announce pulse to %s failed: %s", target, err)

    async def poll(self, window: float) -> dict[str, PlayFiDevice]:
        """Pulse every PULSE_INTERVAL for `window` seconds; return the devices that answered."""
        async with self._poll_lock:
            self._devices = {}
            self._collecting = True
            try:
                elapsed = 0.0
                while elapsed < window:
                    self.send_pulses()
                    step = min(PULSE_INTERVAL, window - elapsed)
                    await asyncio.sleep(step)
                    elapsed += step
            finally:
                self._collecting = False
            return dict(self._devices)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        total = b""
        try:
            while len(total) < MAX_REPLY_BYTES:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=6)
                if not chunk:
                    break
                total += chunk
        except (TimeoutError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
        if not self._collecting:
            return
        for deviceid, device in parse_announce_reply(total).items():
            # Keep the record with the most fields (replies vary in verbosity).
            if deviceid not in self._devices or len(device.fields) > len(
                self._devices[deviceid].fields
            ):
                self._devices[deviceid] = device


class _StatusProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_devices: Callable[[dict[str, PlayFiDevice]], None]) -> None:
        self._on_devices = on_devices

    def datagram_received(self, data: bytes, addr) -> None:
        # Only a device's own status counts: the key is public, so anything on the LAN
        # could send a well-formed broadcast about another device.
        devices = {
            deviceid: device
            for deviceid, device in parse_status_broadcast(data).items()
            if device.ip == addr[0]
        }
        if devices:
            self._on_devices(devices)


class StatusListener:
    """Listens to the status every device broadcasts on UDP 10102 (~every 2.5 s).

    Bound with SO_REUSEPORT, so other listeners on the same host (e.g. a second Home
    Assistant) still get the broadcasts too.
    """

    def __init__(self, on_devices: Callable[[dict[str, PlayFiDevice]], None]) -> None:
        self._on_devices = on_devices
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self) -> None:
        if self._transport is not None:
            return
        self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _StatusProtocol(self._on_devices),
            local_addr=("0.0.0.0", ANNOUNCE_PORT),
            reuse_port=True,
        )

    def stop(self) -> None:
        if self._transport:
            self._transport.close()
            self._transport = None
