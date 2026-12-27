"""Validate user-supplied playback identities and manage explicit uploads.

Only paths are stored in config entries. No key material is logged or extracted
from other software. Managed generations remain immutable until removal of the
integration, so a reload cannot race an upload or an options update.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import stat
import tempfile
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

MAX_CERT_SIZE = 256 * 1024
MAX_KEY_SIZE = 64 * 1024
CERT_NAME = "client-cert.pem"
KEY_NAME = "client-key.pem"
_FILENAMES = {CERT_NAME, KEY_NAME}
_LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


@dataclass
class _UploadState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closing: bool = False


def _upload_state(hass: HomeAssistant, entry_id: str) -> _UploadState:
    states = hass.data.setdefault("playfi_credential_uploads", {})
    return states.setdefault(entry_id, _UploadState())


def mark_credentials_closing(hass: HomeAssistant, entry_id: str) -> None:
    """Fence new uploads before removal starts waiting for existing work."""
    _upload_state(hass, entry_id).closing = True


class CredentialError(ValueError):
    """Stable, translatable error; never contains credential contents or paths."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _read_file(path: Path, limit: int, kind: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise CredentialError(f"unreadable_{kind}")
            value = handle.read(limit + 1)
    except (OSError, ValueError):
        raise CredentialError(f"unreadable_{kind}") from None
    if len(value) > limit:
        raise CredentialError("credentials_too_large")
    return value


def _validate_pem(certificate: bytes, key: bytes) -> None:
    if b"\x00" in certificate or b"-----BEGIN CERTIFICATE-----" not in certificate:
        raise CredentialError("invalid_certificate")
    if b"\x00" in key:
        raise CredentialError("invalid_key")
    if b"ENCRYPTED PRIVATE KEY" in key or re.search(rb"Proc-Type:\s*4,ENCRYPTED", key):
        raise CredentialError("encrypted_key")
    if not any(
        marker in key
        for marker in (
            b"-----BEGIN PRIVATE KEY-----",
            b"-----BEGIN RSA PRIVATE KEY-----",
            b"-----BEGIN EC PRIVATE KEY-----",
        )
    ):
        raise CredentialError("invalid_key")


def playback_ssl_context(client_cert: tuple[str, str] | None) -> ssl.SSLContext:
    """Build the same speaker TLS context for playback and setup checks."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if client_cert is not None:
        # Scope legacy-certificate compatibility to this connection.
        context.set_ciphers("DEFAULT@SECLEVEL=0")
        # Prevent OpenSSL from prompting for an encrypted key.
        context.load_cert_chain(*client_cert, password=lambda: "")
    return context


def _context(cert: str, key: str) -> ssl.SSLContext:
    try:
        return playback_ssl_context((cert, key))
    except ssl.SSLError as error:
        code = "key_mismatch" if error.reason == "KEY_VALUES_MISMATCH" else "invalid_credentials"
        raise CredentialError(code) from None
    except (OSError, ValueError):
        raise CredentialError("invalid_credentials") from None


def validate_paths(cert: str, key: str) -> tuple[str, str]:
    """Validate existing files without copying them or contacting a speaker."""
    if not cert:
        raise CredentialError("missing_certificate")
    if not key:
        raise CredentialError("missing_key")
    if not Path(cert).is_absolute() or not Path(key).is_absolute():
        raise CredentialError("absolute_paths_required")
    _validate_pem(
        _read_file(Path(cert), MAX_CERT_SIZE, "certificate"),
        _read_file(Path(key), MAX_KEY_SIZE, "key"),
    )
    _context(cert, key)
    return cert, key


def _private_directory(path: Path, *, create: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            return False
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
        info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise CredentialError("storage_error")
    if create:
        path.chmod(0o700)
    elif stat.S_IMODE(info.st_mode) != 0o700:
        raise CredentialError("storage_error")
    return True


def _entry_directory(config_dir: str, entry_id: str, *, create: bool) -> Path | None:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", entry_id) is None:
        raise CredentialError("storage_error")
    root = Path(config_dir) / ".storage" / "playfi_credentials"
    if not _private_directory(root, create=create):
        return None
    entry = root / entry_id
    return entry if _private_directory(entry, create=create) else None


def _write_private(path: Path, value: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(value)
        handle.flush()
        os.fsync(handle.fileno())


def _uploaded_file(hass: HomeAssistant, file_id: str):
    # Import lazily: pure file-validation tests need no Home Assistant runtime.
    from homeassistant.components.file_upload import process_uploaded_file

    return process_uploaded_file(hass, file_id)


def _discard_uploads(hass: HomeAssistant, cert_file_id: str, key_file_id: str) -> None:
    """Submitted but cancelled uploads still need to leave HA's temporary store."""
    for file_id in dict.fromkeys((cert_file_id, key_file_id)):
        try:
            with _uploaded_file(hass, file_id):
                pass
        except (OSError, ValueError, KeyError):
            pass


def import_uploaded_pair(
    hass: HomeAssistant, entry_id: str, cert_file_id: str, key_file_id: str
) -> tuple[str, str]:
    """Consume temporary HA uploads in an executor; publish only a valid pair."""
    created: tuple[str, str] | None = None
    try:
        with ExitStack() as stack:
            uploads = {}
            missing = False
            for file_id in dict.fromkeys((cert_file_id, key_file_id)):
                try:
                    uploads[file_id] = stack.enter_context(_uploaded_file(hass, file_id))
                except ValueError:
                    missing = True
            if missing or cert_file_id == key_file_id:
                raise CredentialError("invalid_upload")
            certificate = _read_file(Path(uploads[cert_file_id]), MAX_CERT_SIZE, "certificate")
            key = _read_file(Path(uploads[key_file_id]), MAX_KEY_SIZE, "key")
            _validate_pem(certificate, key)
            directory = _entry_directory(hass.config.config_dir, entry_id, create=True)
            assert directory is not None
            pending = Path(tempfile.mkdtemp(prefix=".pending-", dir=directory))
            try:
                _write_private(pending / CERT_NAME, certificate)
                _write_private(pending / KEY_NAME, key)
                _context(str(pending / CERT_NAME), str(pending / KEY_NAME))
                generation = directory / uuid4().hex
                pending.rename(generation)
                created = str(generation / CERT_NAME), str(generation / KEY_NAME)
            finally:
                shutil.rmtree(pending, ignore_errors=True)
        return created
    except (CredentialError, OSError, KeyError, ValueError) as error:
        if created is not None:
            discard_managed_pair(hass.config.config_dir, entry_id, created)
        if isinstance(error, CredentialError):
            raise
        raise CredentialError("storage_error") from None


def _remove_generation(directory: Path) -> None:
    if re.fullmatch(r"[0-9a-f]{32}|\.pending-[A-Za-z0-9_-]+", directory.name) is None:
        return
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise CredentialError("storage_error")
    files = list(directory.iterdir())
    if any(
        item.name not in _FILENAMES
        or not stat.S_ISREG(item.lstat().st_mode)
        or item.lstat().st_uid != os.getuid()
        for item in files
    ):
        raise CredentialError("storage_error")
    for item in files:
        item.unlink()
    directory.rmdir()


def discard_managed_pair(config_dir: str, entry_id: str, paths: tuple[str, str]) -> None:
    directory = _entry_directory(config_dir, entry_id, create=False)
    if directory is None:
        return
    candidate = Path(paths[0]).parent
    if candidate.parent == directory and candidate == Path(paths[1]).parent:
        _remove_generation(candidate)


def cleanup_managed_credentials(
    config_dir: str, entry_id: str, keep_paths: tuple[str, str] | None
) -> None:
    """Clean retired managed generations only, when all old senders are stopped."""
    directory = _entry_directory(config_dir, entry_id, create=False)
    if directory is None:
        return
    keep = {Path(value).resolve().parent for value in keep_paths or () if value}
    for candidate in directory.iterdir():
        if candidate.resolve() not in keep:
            _remove_generation(candidate)
    if not any(directory.iterdir()):
        directory.rmdir()


async def _finish_executor(future: asyncio.Future) -> None:
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            continue


async def async_run_credential_job(
    hass: HomeAssistant,
    entry_id: str,
    function,
    *args,
    is_removed: Callable[[], bool] | None = None,
    before_start: Callable[[], None] | None = None,
):
    """Serialize read/test jobs with uploads and removal, including cancellation."""
    state = _upload_state(hass, entry_id)
    async with state.lock:
        if state.closing or (is_removed is not None and is_removed()):
            raise CredentialError("integration_not_ready")
        if before_start is not None:
            before_start()
        future = hass.async_add_executor_job(function, *args)
        try:
            result = await asyncio.shield(future)
            if state.closing or (is_removed is not None and is_removed()):
                raise CredentialError("integration_not_ready")
            return result
        except asyncio.CancelledError:
            await _finish_executor(future)
            if not future.cancelled():
                future.exception()
            raise


async def async_import_uploaded_pair(
    hass: HomeAssistant,
    entry_id: str,
    cert_file_id: str,
    key_file_id: str,
    *,
    is_removed: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    state = _upload_state(hass, entry_id)
    try:
        async with state.lock:
            if state.closing or (is_removed is not None and is_removed()):
                cleanup = hass.async_add_executor_job(
                    _discard_uploads, hass, cert_file_id, key_file_id
                )
                await _finish_executor(cleanup)
                cleanup.result()
                raise CredentialError("integration_not_ready")
            return await _async_import_locked(
                hass, entry_id, cert_file_id, key_file_id, state, is_removed
            )
    except asyncio.CancelledError:
        cleanup = hass.async_add_executor_job(_discard_uploads, hass, cert_file_id, key_file_id)
        await _finish_executor(cleanup)
        if not cleanup.cancelled():
            cleanup.exception()
        raise


async def _async_import_locked(
    hass: HomeAssistant,
    entry_id: str,
    cert_file_id: str,
    key_file_id: str,
    state: _UploadState,
    is_removed: Callable[[], bool] | None,
) -> tuple[str, str]:
    future = hass.async_add_executor_job(
        import_uploaded_pair, hass, entry_id, cert_file_id, key_file_id
    )
    try:
        result = await asyncio.shield(future)
        if state.closing or (is_removed is not None and is_removed()):
            cleanup = hass.async_add_executor_job(
                discard_managed_pair, hass.config.config_dir, entry_id, result
            )
            await _finish_executor(cleanup)
            cleanup.result()
            raise CredentialError("integration_not_ready")
        return result
    except asyncio.CancelledError:
        await _finish_executor(future)
        if not future.cancelled() and future.exception() is None:
            cleanup = hass.async_add_executor_job(
                discard_managed_pair, hass.config.config_dir, entry_id, future.result()
            )
            await _finish_executor(cleanup)
            # Retrieve cleanup exceptions without replacing the original cancellation.
            if not cleanup.cancelled():
                cleanup.exception()
        raise


async def async_remove_managed_credentials(hass: HomeAssistant, entry_id: str) -> None:
    """Called only after runtime playback is quiescent; join uploads before removal."""
    state = _upload_state(hass, entry_id)
    state.closing = True
    async with state.lock:
        future = hass.async_add_executor_job(
            cleanup_managed_credentials, hass.config.config_dir, entry_id, None
        )
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            await _finish_executor(future)
            if not future.cancelled():
                future.exception()
            raise


def check_tls_connection(host: str, cert: str, key: str) -> str:
    """Explicit UI check only: no application data, pairing or audio is sent."""
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        raise CredentialError("cannot_connect") from None
    if not any(address in network for network in _LAN_NETWORKS):
        raise CredentialError("cannot_connect")
    validate_paths(cert, key)
    context = _context(cert, key)
    try:
        with socket.create_connection((host, 10109), timeout=3) as raw:
            raw.settimeout(3)
            with context.wrap_socket(raw, do_handshake_on_connect=False) as stream:
                stream.do_handshake()
                stream.settimeout(2)
                try:
                    data = stream.recv(1)
                except TimeoutError:
                    pass  # No rejection observed; this does not verify audio playback.
                else:
                    if not data:
                        raise CredentialError("cannot_connect")
                return stream.version() or "TLS"
    except ssl.SSLError:
        raise CredentialError("authentication_failed") from None
    except (OSError, TimeoutError):
        raise CredentialError("cannot_connect") from None
