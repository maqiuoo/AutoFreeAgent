"""Operating-system-backed storage for L3 credentials."""

from __future__ import annotations

import base64
import ctypes
import os
import shutil
import subprocess
import sys
import uuid
from ctypes import wintypes
from typing import Protocol


class CredentialStoreUnavailable(RuntimeError):
    """No supported operating-system credential store is available."""


class CredentialStore(Protocol):
    backend_id: str

    def protect(self, value: str) -> bytes: ...

    def reveal(self, ciphertext: bytes) -> str: ...


class UnavailableCredentialStore:
    backend_id = "unsupported_platform"

    def protect(self, value: str) -> bytes:
        raise CredentialStoreUnavailable(
            "No supported OS credential store is available on this platform"
        )

    def reveal(self, ciphertext: bytes) -> str:
        raise CredentialStoreUnavailable(
            "No supported OS credential store is available on this platform"
        )


class DPAPICredentialStore:
    """Protects credentials with Windows DPAPI for the current user profile."""

    backend_id = "dpapi_current_user"
    _UI_FORBIDDEN = 0x1

    def protect(self, value: str) -> bytes:
        if not value:
            raise ValueError("Credential values must not be empty")
        return self._transform(value.encode("utf-8"), protect=True)

    def reveal(self, ciphertext: bytes) -> str:
        try:
            return self._transform(ciphertext, protect=False).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CredentialStoreUnavailable(
                "Windows credential data could not be decoded"
            ) from exc

    @classmethod
    def _transform(cls, data: bytes, *, protect: bool) -> bytes:
        if os.name != "nt":
            raise CredentialStoreUnavailable(
                "Windows DPAPI is unavailable on this operating system; no plaintext fallback is used"
            )
        if not data:
            raise ValueError("Credential data must not be empty")

        class DataBlob(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
            ]

        source_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        source = DataBlob(
            len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte))
        )
        destination = DataBlob()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        if protect:
            transform = crypt32.CryptProtectData
            transform.argtypes = [
                ctypes.POINTER(DataBlob),
                wintypes.LPCWSTR,
                ctypes.POINTER(DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(DataBlob),
            ]
            transform.restype = wintypes.BOOL
            succeeded = transform(
                ctypes.byref(source),
                "AutoFreeAgent L3 credential",
                None,
                None,
                None,
                cls._UI_FORBIDDEN,
                ctypes.byref(destination),
            )
        else:
            transform = crypt32.CryptUnprotectData
            transform.argtypes = [
                ctypes.POINTER(DataBlob),
                ctypes.POINTER(wintypes.LPWSTR),
                ctypes.POINTER(DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(DataBlob),
            ]
            transform.restype = wintypes.BOOL
            succeeded = transform(
                ctypes.byref(source),
                None,
                None,
                None,
                None,
                cls._UI_FORBIDDEN,
                ctypes.byref(destination),
            )

        if not succeeded:
            raise CredentialStoreUnavailable(
                "Windows DPAPI credential operation failed; the secret was not stored or released"
            )
        try:
            return ctypes.string_at(destination.pbData, destination.cbData)
        finally:
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.LocalFree(ctypes.cast(destination.pbData, ctypes.c_void_p))


class SecretToolCredentialStore:
    """Stores Linux credentials in the active Secret Service via secret-tool."""

    backend_id = "linux_secret_service"
    _REFERENCE_PREFIX = b"secret-tool:v1:"
    _APP_ATTRIBUTE = "autofreeagent"
    _ID_ATTRIBUTE = "credential_id"

    def __init__(self, binary: str = "secret-tool", timeout_seconds: int = 10) -> None:
        self._binary = shutil.which(binary)
        self._timeout_seconds = timeout_seconds

    def protect(self, value: str) -> bytes:
        if not value:
            raise ValueError("Credential values must not be empty")
        credential_id = str(uuid.uuid4())
        secret = base64.b64encode(value.encode("utf-8")) + b"\n"
        result = self._run(
            [
                "store",
                "--label=AutoFreeAgent L3 credential",
                self._APP_ATTRIBUTE,
                self._APP_ATTRIBUTE,
                self._ID_ATTRIBUTE,
                credential_id,
            ],
            input=secret,
        )
        if result.returncode != 0:
            raise CredentialStoreUnavailable(
                "Linux Secret Service could not store the credential"
            )
        return self._REFERENCE_PREFIX + credential_id.encode("ascii")

    def reveal(self, ciphertext: bytes) -> str:
        if not ciphertext.startswith(self._REFERENCE_PREFIX):
            raise CredentialStoreUnavailable(
                "Linux credential reference is invalid; re-enter the credential"
            )
        try:
            credential_id = ciphertext[len(self._REFERENCE_PREFIX):].decode("ascii")
        except UnicodeDecodeError:
            raise CredentialStoreUnavailable(
                "Linux credential reference is invalid; re-enter the credential"
            ) from None
        try:
            if str(uuid.UUID(credential_id)) != credential_id:
                raise ValueError
        except ValueError:
            raise CredentialStoreUnavailable(
                "Linux credential reference is invalid; re-enter the credential"
            ) from None
        result = self._run(
            [
                "lookup",
                self._APP_ATTRIBUTE,
                self._APP_ATTRIBUTE,
                self._ID_ATTRIBUTE,
                credential_id,
            ]
        )
        if result.returncode != 0 or not result.stdout.endswith(b"\n"):
            raise CredentialStoreUnavailable(
                "Linux Secret Service could not retrieve the credential"
            )
        try:
            encoded = result.stdout[:-1]
            value = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise CredentialStoreUnavailable(
                "Linux Secret Service returned invalid credential data"
            ) from None
        if not value:
            raise CredentialStoreUnavailable(
                "Linux Secret Service returned an empty credential"
            )
        return value

    def _run(
        self, arguments: list[str], *, input: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        if self._binary is None:
            raise CredentialStoreUnavailable(
                "Linux Secret Service requires the secret-tool utility and an active keyring"
            )
        try:
            return subprocess.run(
                [self._binary, *arguments],
                input=input,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=self._timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise CredentialStoreUnavailable(
                "Linux Secret Service is unavailable; the credential was not exposed"
            ) from None


def system_credential_store() -> CredentialStore:
    if os.name == "nt":
        return DPAPICredentialStore()
    if sys_platform_is_linux():
        return SecretToolCredentialStore()
    return UnavailableCredentialStore()


def sys_platform_is_linux() -> bool:
    return os.name == "posix" and sys.platform.startswith("linux")
