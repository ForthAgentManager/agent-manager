"""Windows DPAPI per-user API key store and secret redaction (Coordinator Spec §5, §11)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import tempfile
from typing import Iterable

KEYS_DIR_ENV_VAR = "FORTH_COORDINATOR_KEYS_DIR"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s\"',;}\]]+)"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{6,}|sk-[A-Za-z0-9._-]+)"
)


class KeyStoreError(RuntimeError):
    """Raised on keystore validation, I/O, or DPAPI failures without exposing secrets."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _load_dpapi_functions() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    if os.name != "nt":
        raise KeyStoreError("Windows DPAPI keystore is only supported on Windows")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    return crypt32, kernel32


def _make_blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array[ctypes.c_ubyte]]:
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return _DATA_BLOB(cbData=len(data), pbData=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt raw bytes using current-user Windows DPAPI with UI prompts disabled."""
    if not plaintext:
        raise KeyStoreError("Cannot encrypt empty secret")
    crypt32, kernel32 = _load_dpapi_functions()
    blob_in, _in_buf = _make_blob(plaintext)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    try:
        if not ok:
            err = ctypes.get_last_error()
            raise KeyStoreError(f"DPAPI CryptProtectData failed (win32_error={err})")
        if not blob_out.pbData or blob_out.cbData == 0:
            raise KeyStoreError("DPAPI CryptProtectData returned empty buffer")
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, wintypes.HLOCAL))


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt current-user Windows DPAPI bytes with UI prompts disabled."""
    if not ciphertext:
        raise KeyStoreError("Encrypted key payload is empty")
    crypt32, kernel32 = _load_dpapi_functions()
    blob_in, _in_buf = _make_blob(ciphertext)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    try:
        if not ok:
            err = ctypes.get_last_error()
            raise KeyStoreError(f"DPAPI CryptUnprotectData failed (win32_error={err})")
        if not blob_out.pbData or blob_out.cbData == 0:
            raise KeyStoreError("DPAPI CryptUnprotectData returned empty buffer")
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, wintypes.HLOCAL))


def is_valid_provider_id(provider: str) -> bool:
    """Return True if provider is a safe single-segment identifier without traversal."""
    if not isinstance(provider, str) or not provider:
        return False
    if provider in (".", "..") or ".." in provider:
        return False
    if provider.startswith(".") or provider.endswith("."):
        return False
    return bool(_PROVIDER_RE.fullmatch(provider))


def validate_provider_id(provider: str) -> str:
    """Validate and return a safe provider identifier, raising KeyStoreError otherwise."""
    if not is_valid_provider_id(provider):
        raise KeyStoreError(
            "Invalid provider identifier: must match [A-Za-z0-9._-]+ without path traversal"
        )
    return provider


def resolve_keys_dir(keys_dir: Path | str | None = None) -> Path:
    """Resolve the DPAPI keystore directory from argument, env override, or %APPDATA%."""
    if keys_dir is not None:
        return Path(keys_dir)
    env_override = (os.environ.get(KEYS_DIR_ENV_VAR) or "").strip()
    if env_override:
        return Path(env_override)
    appdata = (os.environ.get("APPDATA") or "").strip()
    base = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
    return base / "ForthCoordinator" / "keys"


def _key_path(provider: str, keys_dir: Path | str | None = None) -> Path:
    safe = validate_provider_id(provider)
    return resolve_keys_dir(keys_dir) / f"{safe}.dpapi"


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def set_key(
    provider: str,
    secret: str,
    *,
    keys_dir: Path | str | None = None,
) -> Path:
    """Encrypt and atomically store an API key for provider under <keys_dir>/<provider>.dpapi."""
    safe_provider = validate_provider_id(provider)
    if not isinstance(secret, str):
        raise KeyStoreError("API key secret must be a string")
    cleaned = secret.strip("\r\n")
    if not cleaned or not cleaned.strip():
        raise KeyStoreError(f"API key secret for provider {safe_provider!r} must not be empty")

    encrypted = dpapi_protect(cleaned.encode("utf-8"))
    dest = _key_path(safe_provider, keys_dir)
    try:
        _atomic_write_bytes(dest, encrypted)
    except OSError as exc:
        raise KeyStoreError(
            f"Failed writing encrypted key for provider {safe_provider!r}: {type(exc).__name__}"
        ) from None
    return dest


def get_key(
    provider: str,
    *,
    keys_dir: Path | str | None = None,
) -> str | None:
    """Return decrypted API key for provider if configured, else None."""
    safe_provider = validate_provider_id(provider)
    path = _key_path(safe_provider, keys_dir)
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise KeyStoreError(
            f"Failed reading encrypted key for provider {safe_provider!r}: {type(exc).__name__}"
        ) from None
    plaintext = dpapi_unprotect(raw)
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError:
        raise KeyStoreError(
            f"Decrypted key for provider {safe_provider!r} is not valid UTF-8"
        ) from None


def delete_key(
    provider: str,
    *,
    keys_dir: Path | str | None = None,
) -> bool:
    """Delete <provider>.dpapi if present and return whether it existed."""
    safe_provider = validate_provider_id(provider)
    path = _key_path(safe_provider, keys_dir)
    if not path.exists() and not path.is_symlink():
        return False
    try:
        path.unlink()
    except OSError as exc:
        raise KeyStoreError(
            f"Failed deleting key for provider {safe_provider!r}: {type(exc).__name__}"
        ) from None
    return True


def list_configured_providers(*, keys_dir: Path | str | None = None) -> list[str]:
    """Return sorted provider identifiers for configured .dpapi files (filenames only)."""
    target_dir = resolve_keys_dir(keys_dir)
    if not target_dir.is_dir():
        return []
    providers = [
        item.stem
        for item in target_dir.glob("*.dpapi")
        if item.is_file() and is_valid_provider_id(item.stem)
    ]
    return sorted(providers)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace exact secret values and Bearer authorization tokens in text with [REDACTED]."""
    if not text:
        return text
    result = text
    candidates: list[str] = []
    for raw in secrets:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip("\r\n")
        if cleaned:
            candidates.append(cleaned)
        if raw and raw != cleaned:
            candidates.append(raw)
    for secret_val in sorted(set(candidates), key=len, reverse=True):
        result = result.replace(secret_val, "[REDACTED]")
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", result)
    return result
