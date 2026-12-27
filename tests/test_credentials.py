"""Pure tests for user supplied Play-Fi client credential handling."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.playfi import credentials


def test_playback_never_prompts_for_an_encrypted_private_key(tmp_path, identity_pair):
    """A subsequently rotated manual key must fail, rather than request terminal input."""
    certificate, _key, _other, encrypted = identity_pair
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "encrypted.pem"
    cert_path.write_bytes(certificate)
    key_path.write_bytes(encrypted)
    code = """
import pathlib, ssl, sys, types
root = pathlib.Path(sys.argv[3])
for name, folder in (("custom_components", root), ("custom_components.playfi", root / "playfi")):
    package = types.ModuleType(name)
    package.__path__ = [str(folder)]
    sys.modules[name] = package
from custom_components.playfi.credentials import playback_ssl_context
try:
    playback_ssl_context((sys.argv[1], sys.argv[2]))
except ssl.SSLError:
    pass
else:
    raise SystemExit("An encrypted test key unexpectedly loaded")
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            str(cert_path),
            str(key_path),
            str(Path(__file__).resolve().parents[1] / "custom_components"),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=3,
        check=True,
    )
    assert b"pass phrase" not in result.stderr.lower()


@pytest.fixture
def identity_pair(tmp_path: Path) -> tuple[bytes, bytes, bytes, bytes]:
    """Generate disposable synthetic identities with the system OpenSSL CLI."""
    cert = tmp_path / "synthetic-cert.pem"
    key = tmp_path / "synthetic-key.pem"
    other_cert = tmp_path / "other-cert.pem"
    other_key = tmp_path / "other-key.pem"
    encrypted_key = tmp_path / "encrypted-key.pem"

    for cert_path, key_path in ((cert, key), (other_cert, other_key)):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=Synthetic test identity",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    subprocess.run(
        [
            "openssl",
            "pkey",
            "-in",
            str(key),
            "-aes-256-cbc",
            "-passout",
            "pass:synthetic-test-passphrase",
            "-out",
            str(encrypted_key),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return cert.read_bytes(), key.read_bytes(), other_key.read_bytes(), encrypted_key.read_bytes()


def _hass(config_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(config_dir=str(config_dir)), data={})


def _uploads(monkeypatch, uploads: dict[str, bytes]) -> None:
    @contextmanager
    def uploaded_file(_hass, file_id: str):
        if file_id not in uploads:
            raise ValueError("unknown upload")
        with tempfile.NamedTemporaryFile(delete=False) as stream:
            stream.write(uploads[file_id])
            upload_path = Path(stream.name)
        try:
            yield upload_path
        finally:
            upload_path.unlink(missing_ok=True)

    monkeypatch.setattr(credentials, "_uploaded_file", uploaded_file)


def _generation_paths(paths: tuple[str, str]) -> tuple[Path, Path]:
    cert, key = map(Path, paths)
    assert cert.name == "client-cert.pem"
    assert key.name == "client-key.pem"
    assert cert.parent == key.parent
    return cert, key


def test_validate_paths_accepts_matching_synthetic_pair(
    tmp_path: Path, identity_pair: tuple[bytes, bytes, bytes, bytes]
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    cert = tmp_path / "user-cert.pem"
    key = tmp_path / "user-key.pem"
    cert.write_bytes(cert_bytes)
    key.write_bytes(key_bytes)

    assert credentials.validate_paths(str(cert), str(key)) == (str(cert), str(key))


@pytest.mark.parametrize("bad_part", ["cert", "key"])
def test_validate_paths_rejects_malformed_pem(
    tmp_path: Path, identity_pair: tuple[bytes, bytes, bytes, bytes], bad_part: str
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    cert = tmp_path / "user-cert.pem"
    key = tmp_path / "user-key.pem"
    cert.write_bytes(b"not a certificate" if bad_part == "cert" else cert_bytes)
    key.write_bytes(b"not a private key" if bad_part == "key" else key_bytes)

    with pytest.raises(credentials.CredentialError):
        credentials.validate_paths(str(cert), str(key))


def test_validate_paths_rejects_mismatched_pair(
    tmp_path: Path, identity_pair: tuple[bytes, bytes, bytes, bytes]
) -> None:
    cert_bytes, _, other_key_bytes, _ = identity_pair
    cert = tmp_path / "user-cert.pem"
    key = tmp_path / "user-key.pem"
    cert.write_bytes(cert_bytes)
    key.write_bytes(other_key_bytes)

    with pytest.raises(credentials.CredentialError):
        credentials.validate_paths(str(cert), str(key))


def test_validate_paths_rejects_encrypted_key_without_prompt(
    tmp_path: Path, identity_pair: tuple[bytes, bytes, bytes, bytes]
) -> None:
    cert_bytes, _, _, encrypted_key = identity_pair
    cert = tmp_path / "user-cert.pem"
    key = tmp_path / "user-key.pem"
    cert.write_bytes(cert_bytes)
    key.write_bytes(encrypted_key)

    with pytest.raises(credentials.CredentialError):
        credentials.validate_paths(str(cert), str(key))


@pytest.mark.parametrize("bad_part", ["cert", "key"])
def test_validate_paths_rejects_nul_bytes(
    tmp_path: Path, identity_pair: tuple[bytes, bytes, bytes, bytes], bad_part: str
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    cert = tmp_path / "user-cert.pem"
    key = tmp_path / "user-key.pem"
    cert.write_bytes(cert_bytes + (b"\x00" if bad_part == "cert" else b""))
    key.write_bytes(key_bytes + (b"\x00" if bad_part == "key" else b""))

    with pytest.raises(credentials.CredentialError):
        credentials.validate_paths(str(cert), str(key))


def test_import_uploaded_pair_stores_only_paths_and_restricts_permissions(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})

    paths = credentials.import_uploaded_pair(_hass(tmp_path), "entry-1", "cert-id", "key-id")

    cert, key = _generation_paths(paths)
    assert cert.read_bytes() == cert_bytes
    assert key.read_bytes() == key_bytes
    assert cert.parent.parent.name == "entry-1"
    assert cert.parent.parent.parent == tmp_path / ".storage" / "playfi_credentials"
    assert cert.parent.stat().st_mode & 0o777 == 0o700
    assert cert.parent.parent.stat().st_mode & 0o777 == 0o700
    assert cert.stat().st_mode & 0o777 == 0o600
    assert key.stat().st_mode & 0o777 == 0o600
    assert cert_bytes.decode() not in paths
    assert key_bytes.decode() not in paths


@pytest.mark.parametrize(
    ("uploads", "cert_id", "key_id"),
    [
        ({"cert-id": b"bad cert", "key-id": b"bad key"}, "cert-id", "key-id"),
        ({}, "missing-cert", "missing-key"),
    ],
)
def test_import_invalid_or_missing_uploads_creates_no_generation(
    tmp_path: Path,
    monkeypatch,
    uploads: dict[str, bytes],
    cert_id: str,
    key_id: str,
) -> None:
    _uploads(monkeypatch, uploads)

    with pytest.raises(credentials.CredentialError):
        credentials.import_uploaded_pair(_hass(tmp_path), "entry-1", cert_id, key_id)

    root = tmp_path / ".storage" / "playfi_credentials" / "entry-1"
    assert not root.exists() or not list(root.iterdir())


def test_import_mismatched_uploaded_pair_preserves_existing_generation(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, other_key_bytes, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    hass = _hass(tmp_path)
    old_paths = credentials.import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
    old_cert, old_key = _generation_paths(old_paths)
    old_contents = (old_cert.read_bytes(), old_key.read_bytes())

    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": other_key_bytes})
    with pytest.raises(credentials.CredentialError):
        credentials.import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")

    assert (old_cert.read_bytes(), old_key.read_bytes()) == old_contents
    assert len(list(old_cert.parent.parent.iterdir())) == 1


@pytest.mark.parametrize("kind", ["cert", "key"])
def test_import_rejects_oversized_upload(tmp_path: Path, monkeypatch, kind: str) -> None:
    limit = 256 * 1024 if kind == "cert" else 64 * 1024
    uploads = {"cert-id": b"x", "key-id": b"y"}
    uploads[f"{kind}-id"] = b"x" * (limit + 1)
    _uploads(monkeypatch, uploads)

    with pytest.raises(credentials.CredentialError):
        credentials.import_uploaded_pair(_hass(tmp_path), "entry-1", "cert-id", "key-id")

    root = tmp_path / ".storage" / "playfi_credentials" / "entry-1"
    assert not root.exists() or not list(root.iterdir())


def test_cleanup_keeps_active_generation_and_removes_retired_owned_files(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    paths = credentials.import_uploaded_pair(_hass(tmp_path), "entry-1", "cert-id", "key-id")
    cert, key = _generation_paths(paths)
    unrelated = tmp_path / "outside-user-file.pem"
    unrelated.write_bytes(b"unrelated user supplied data")

    credentials.cleanup_managed_credentials(str(tmp_path), "entry-1", keep_paths=paths)
    assert cert.exists() and key.exists()
    credentials.cleanup_managed_credentials(str(tmp_path), "entry-1", keep_paths=None)
    assert not cert.parent.exists()
    assert unrelated.exists()
    assert unrelated.read_bytes() == b"unrelated user supplied data"


def test_cleanup_keeps_generation_when_config_dir_uses_symlink_alias(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    paths = credentials.import_uploaded_pair(_hass(tmp_path), "entry-1", "cert-id", "key-id")
    cert, key = _generation_paths(paths)
    alias = tmp_path.parent / f"{tmp_path.name}-alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    alias_paths = tuple(str(alias / Path(path).relative_to(tmp_path)) for path in paths)

    credentials.cleanup_managed_credentials(str(tmp_path), "entry-1", keep_paths=alias_paths)

    assert cert.exists() and key.exists()


def test_discard_removes_only_target_managed_generation(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    hass = _hass(tmp_path)
    first = credentials.import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
    second = credentials.import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
    first_cert, _ = _generation_paths(first)
    second_cert, second_key = _generation_paths(second)

    credentials.discard_managed_pair(str(tmp_path), "entry-1", first)

    assert not first_cert.parent.exists()
    assert second_cert.exists() and second_key.exists()


def test_cleanup_does_not_follow_symlinked_entry_root(
    tmp_path: Path, monkeypatch, identity_pair: tuple[bytes, bytes, bytes, bytes]
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    hass = _hass(tmp_path)
    paths = credentials.import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
    cert, _ = _generation_paths(paths)
    managed_root = tmp_path / ".storage" / "playfi_credentials"
    real_entry = managed_root / "entry-1"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_marker = outside / "keep.txt"
    outside_marker.write_text("keep", encoding="utf-8")
    real_entry.rename(managed_root / "entry-1-real")
    (managed_root / "entry-1").symlink_to(outside, target_is_directory=True)

    with pytest.raises(credentials.CredentialError):
        credentials.cleanup_managed_credentials(str(tmp_path), "entry-1", keep_paths=None)

    assert (managed_root / "entry-1-real" / cert.parent.name / cert.name).exists()
    assert outside_marker.read_text(encoding="utf-8") == "keep"


def test_cancelled_async_import_discards_completed_generation(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    started = threading.Event()
    release = threading.Event()
    result_paths: list[tuple[str, str]] = []
    original_import = credentials.import_uploaded_pair

    def slow_import(hass, entry_id, cert_file_id, key_file_id):
        paths = original_import(hass, entry_id, cert_file_id, key_file_id)
        result_paths.append(paths)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test worker release timed out")
        return paths

    monkeypatch.setattr(credentials, "import_uploaded_pair", slow_import)

    async def run_cancelled_import() -> None:
        loop = asyncio.get_running_loop()
        hass = _hass(tmp_path)
        hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
        task = asyncio.create_task(
            credentials.async_import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_cancelled_import())
    assert len(result_paths) == 1
    cert, key = _generation_paths(result_paths[0])
    assert not cert.exists()
    assert not key.exists()


@pytest.mark.parametrize(
    ("recv_result", "expected_code", "expected_result"),
    [
        (ssl.SSLError("synthetic late TLS alert"), "authentication_failed", None),
        (b"", "cannot_connect", None),
        (TimeoutError(), None, "TLSv1.2"),
    ],
)
def test_check_tls_connection_handles_late_alert_eof_and_timeout(
    monkeypatch, tmp_path: Path, recv_result, expected_code: str | None, expected_result: str | None
) -> None:
    closed = []

    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            closed.append(True)
            return False

        def do_handshake(self):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self, _size):
            if isinstance(recv_result, BaseException):
                raise recv_result
            return recv_result

        def version(self):
            return "TLSv1.2"

    class FakeRaw:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def settimeout(self, _timeout):
            pass

    class FakeContext:
        def wrap_socket(self, _raw, *, do_handshake_on_connect):
            assert do_handshake_on_connect is False
            return FakeStream()

    monkeypatch.setattr(credentials, "validate_paths", lambda cert, key: (cert, key))
    monkeypatch.setattr(credentials, "_context", lambda _cert, _key: FakeContext())

    with (
        patch.object(credentials.socket, "create_connection", return_value=FakeRaw()),
    ):
        if expected_code:
            with pytest.raises(credentials.CredentialError) as err:
                credentials.check_tls_connection(
                    "192.168.1.2", str(tmp_path / "cert"), str(tmp_path / "key")
                )
            assert err.value.code == expected_code
        else:
            assert (
                credentials.check_tls_connection(
                    "192.168.1.2", str(tmp_path / "cert"), str(tmp_path / "key")
                )
                == expected_result
            )
    assert closed == [True]


@pytest.mark.parametrize("host", ["127.0.0.1", "8.8.8.8", "224.0.0.1", "192.0.2.10"])
def test_check_tls_connection_rejects_hosts_outside_private_lan_before_socket(
    host: str,
) -> None:
    with patch.object(credentials.socket, "create_connection", side_effect=AssertionError):
        with pytest.raises(credentials.CredentialError) as err:
            credentials.check_tls_connection(host, "unused-cert", "unused-key")

    assert err.value.code == "cannot_connect"


def test_removal_waits_for_blocked_upload_and_discards_its_generation(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    started = threading.Event()
    release = threading.Event()
    result_paths: list[tuple[str, str]] = []
    original_import = credentials.import_uploaded_pair

    def slow_import(hass, entry_id, cert_file_id, key_file_id):
        paths = original_import(hass, entry_id, cert_file_id, key_file_id)
        result_paths.append(paths)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test worker release timed out")
        return paths

    monkeypatch.setattr(credentials, "import_uploaded_pair", slow_import)

    async def run_remove_during_upload() -> None:
        loop = asyncio.get_running_loop()
        hass = _hass(tmp_path)
        hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
        upload = asyncio.create_task(
            credentials.async_import_uploaded_pair(hass, "entry-1", "cert-id", "key-id")
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            remove = asyncio.create_task(
                credentials.async_remove_managed_credentials(hass, "entry-1")
            )
            await asyncio.sleep(0)
            assert credentials._upload_state(hass, "entry-1").closing
            assert not remove.done()
        finally:
            release.set()
        with pytest.raises(credentials.CredentialError) as err:
            await upload
        assert err.value.code == "integration_not_ready"
        await remove

    asyncio.run(run_remove_during_upload())
    assert len(result_paths) == 1
    cert, key = _generation_paths(result_paths[0])
    assert not cert.exists()
    assert not key.exists()


def test_removed_flow_discards_both_submitted_uploads_without_import(
    tmp_path: Path, monkeypatch
) -> None:
    consumed: list[str] = []
    live_uploads: dict[str, Path] = {}

    @contextmanager
    def uploaded_file(_hass, file_id: str):
        path = tmp_path / f"{file_id}.upload"
        path.write_bytes(b"synthetic upload")
        live_uploads[file_id] = path
        try:
            yield path
        finally:
            consumed.append(file_id)
            path.unlink(missing_ok=True)

    monkeypatch.setattr(credentials, "_uploaded_file", uploaded_file)
    monkeypatch.setattr(
        credentials,
        "import_uploaded_pair",
        lambda *_args: pytest.fail("removed flow must not invoke the import worker"),
    )

    async def run_removed_flow() -> None:
        loop = asyncio.get_running_loop()
        hass = _hass(tmp_path)
        hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
        with pytest.raises(credentials.CredentialError) as err:
            await credentials.async_import_uploaded_pair(
                hass, "entry-1", "cert-id", "key-id", is_removed=lambda: True
            )
        assert err.value.code == "integration_not_ready"

    asyncio.run(run_removed_flow())

    assert consumed == ["cert-id", "key-id"]
    assert all(not path.exists() for path in live_uploads.values())
    assert not (tmp_path / ".storage" / "playfi_credentials").exists()


def test_flow_removed_while_import_worker_runs_discards_new_generation(
    tmp_path: Path,
    monkeypatch,
    identity_pair: tuple[bytes, bytes, bytes, bytes],
) -> None:
    cert_bytes, key_bytes, _, _ = identity_pair
    _uploads(monkeypatch, {"cert-id": cert_bytes, "key-id": key_bytes})
    started = threading.Event()
    release = threading.Event()
    removed = [False]
    result_paths: list[tuple[str, str]] = []
    original_import = credentials.import_uploaded_pair

    def slow_import(hass, entry_id, cert_file_id, key_file_id):
        paths = original_import(hass, entry_id, cert_file_id, key_file_id)
        result_paths.append(paths)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test worker release timed out")
        return paths

    monkeypatch.setattr(credentials, "import_uploaded_pair", slow_import)

    async def run_removed_during_import() -> None:
        loop = asyncio.get_running_loop()
        hass = _hass(tmp_path)
        hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
        task = asyncio.create_task(
            credentials.async_import_uploaded_pair(
                hass,
                "entry-1",
                "cert-id",
                "key-id",
                is_removed=lambda: removed[0],
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            removed[0] = True
        finally:
            release.set()
        with pytest.raises(credentials.CredentialError) as err:
            await task
        assert err.value.code == "integration_not_ready"

    asyncio.run(run_removed_during_import())
    assert len(result_paths) == 1
    cert, key = _generation_paths(result_paths[0])
    assert not cert.exists()
    assert not key.exists()


def test_removal_waits_for_blocked_credential_check_job(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocked_check() -> str:
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test worker release timed out")
        return "synthetic result"

    async def run_check_and_remove() -> None:
        loop = asyncio.get_running_loop()
        hass = _hass(tmp_path)
        hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
        check = asyncio.create_task(
            credentials.async_run_credential_job(hass, "entry-1", blocked_check)
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            remove = asyncio.create_task(
                credentials.async_remove_managed_credentials(hass, "entry-1")
            )
            await asyncio.sleep(0)
            assert credentials._upload_state(hass, "entry-1").closing
            assert not remove.done()
        finally:
            release.set()
        with pytest.raises(credentials.CredentialError) as err:
            await check
        assert err.value.code == "integration_not_ready"
        await remove

    asyncio.run(run_check_and_remove())
