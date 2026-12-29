"""Encrypted local personal-data vault with field-level access auditing."""

from __future__ import annotations

import re
import sqlite3
import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

from autofreeagent.approvals import ApprovalError, ApprovalLedger
from autofreeagent.credential_store import (
    CredentialStore,
    CredentialStoreUnavailable,
    system_credential_store,
)
from autofreeagent.data_policy import Classification
from autofreeagent.state_storage import prepare_database_file

_FIELD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_VAULT_PLACEHOLDER = re.compile(r"\{\{vault:([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\}\}")
_FERNET_BACKEND = "fernet"


class VaultError(PermissionError):
    """A safe vault-operation error."""


class PersonalVault:
    def __init__(
        self,
        database_path: str,
        encryption_key: str,
        approvals: ApprovalLedger,
        *,
        approved_domains: frozenset[str] = frozenset(),
        credential_store: CredentialStore | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if encryption_key:
            try:
                self._cipher: Fernet | None = Fernet(encryption_key.encode("ascii"))
            except (ValueError, UnicodeEncodeError) as exc:
                raise ValueError("PERSONAL_VAULT_KEY must be a valid Fernet key") from exc
        else:
            self._cipher = None
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS personal_fields (
                field_name TEXT PRIMARY KEY,
                classification INTEGER NOT NULL,
                encrypted_value BLOB NOT NULL,
                updated_at TEXT NOT NULL,
                encryption_backend TEXT NOT NULL DEFAULT 'fernet'
            )
            """
        )
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(personal_fields)")
        }
        if "encryption_backend" not in columns:
            self._connection.execute(
                "ALTER TABLE personal_fields ADD COLUMN encryption_backend TEXT NOT NULL DEFAULT 'fernet'"
            )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS field_access_audit (
                id INTEGER PRIMARY KEY,
                field_name TEXT NOT NULL,
                requester TEXT NOT NULL,
                purpose TEXT NOT NULL,
                classification INTEGER NOT NULL,
                access_kind TEXT NOT NULL,
                outcome TEXT NOT NULL,
                accessed_at TEXT NOT NULL
            )
            """
        )
        self._connection.commit()
        self._approvals = approvals
        self._approved_domains = frozenset(
            domain.strip().rstrip(".").casefold() for domain in approved_domains
        )
        self._credential_store = credential_store or system_credential_store()
        self._clock = clock

    def put(
        self,
        field_name: str,
        value: str,
        classification: Classification,
        *,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> None:
        _validate_field(field_name, value)
        if classification is Classification.L3_CREDENTIAL:
            raise VaultError("L3 values must be registered through the credential operation")
        existing = self._connection.execute(
            "SELECT classification FROM personal_fields WHERE field_name = ?",
            (field_name,),
        ).fetchone()
        if existing and Classification(existing[0]) is Classification.L3_CREDENTIAL:
            raise VaultError("L3 fields must be replaced through the credential operation")
        if existing:
            self._approvals.require(
                "overwrite",
                field_name,
                f"Replace an existing personal vault field '{field_name}'",
                approval_id,
                requester=requester,
            )
        encrypted = self._require_cipher().encrypt(value.encode("utf-8"))
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO personal_fields (
                    field_name, classification, encrypted_value, updated_at, encryption_backend
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(field_name) DO UPDATE SET
                    classification = excluded.classification,
                    encrypted_value = excluded.encrypted_value,
                    updated_at = excluded.updated_at,
                    encryption_backend = excluded.encryption_backend
                """,
                (
                    field_name,
                    int(classification),
                    encrypted,
                    self._clock().isoformat(),
                    _FERNET_BACKEND,
                ),
            )

    def put_credential(
        self,
        field_name: str,
        value: str,
        *,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> None:
        _validate_field(field_name, value)
        self._approvals.require(
            "new_api_key",
            field_name,
            "Store a new encrypted L3 credential in the local vault",
            approval_id,
            requester=requester,
        )
        try:
            encrypted = self._credential_store.protect(value)
        except CredentialStoreUnavailable as exc:
            self._audit(
                field_name,
                requester,
                "store L3 credential",
                Classification.L3_CREDENTIAL,
                "credential_store",
                "denied",
            )
            raise VaultError(str(exc)) from None
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO personal_fields (
                    field_name, classification, encrypted_value, updated_at, encryption_backend
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(field_name) DO UPDATE SET
                    classification = excluded.classification,
                    encrypted_value = excluded.encrypted_value,
                    updated_at = excluded.updated_at,
                    encryption_backend = excluded.encryption_backend
                """,
                (
                    field_name,
                    int(Classification.L3_CREDENTIAL),
                    encrypted,
                    self._clock().isoformat(),
                    self._credential_store.backend_id,
                ),
            )
        self._audit(
            field_name,
            requester,
            "store L3 credential",
            Classification.L3_CREDENTIAL,
            "credential_store",
            "allowed",
        )

    def read(
        self,
        field_name: str,
        *,
        requester: str,
        purpose: str,
        approval_id: str | None = None,
    ) -> str:
        row = self._field(field_name)
        classification = Classification(row[0])
        if classification is Classification.L3_CREDENTIAL:
            self._audit(
                field_name,
                requester,
                purpose,
                classification,
                "model_context",
                "denied",
            )
            raise VaultError("L3 credentials cannot be read into model or user context")
        try:
            if classification is Classification.L2_SENSITIVE:
                self._approvals.require(
                    "sensitive_l2",
                    field_name,
                    f"Read L2-sensitive vault field '{field_name}'",
                    approval_id,
                    requester=requester,
                )
            if row[2] != _FERNET_BACKEND:
                raise VaultError("Personal field has an unsupported encryption backend")
            value = self._require_cipher().decrypt(row[1]).decode("utf-8")
        except (ApprovalError, InvalidToken, UnicodeDecodeError, VaultError):
            self._audit(
                field_name,
                requester,
                purpose,
                classification,
                "read",
                "denied",
            )
            raise
        self._audit(field_name, requester, purpose, classification, "read", "allowed")
        return value

    def use_credential(
        self,
        field_name: str,
        *,
        requester: str,
        domain: str,
        adapter: Callable[[str], object],
        approval_id: str | None = None,
    ) -> object:
        row = self._field(field_name)
        classification = Classification(row[0])
        if classification is not Classification.L3_CREDENTIAL:
            raise VaultError("Only L3 credentials may use the controlled credential adapter")
        parsed_domain = urlsplit("//" + domain)
        normalized_domain = (parsed_domain.hostname or "").rstrip(".").casefold()
        try:
            has_port = parsed_domain.port is not None
        except ValueError:
            has_port = True
        if (
            not parsed_domain.netloc
            or parsed_domain.path
            or parsed_domain.query
            or parsed_domain.fragment
            or has_port
            or parsed_domain.username is not None
            or parsed_domain.password is not None
            or normalized_domain not in self._approved_domains
        ):
            self._audit(
                field_name,
                requester,
                f"controlled execution for {domain[:128]}",
                classification,
                "credential_proxy",
                "denied",
            )
            raise VaultError("Credential use is blocked for an unapproved provider domain")
        try:
            action_resource = hashlib.sha256(
                f"{normalized_domain}\0{field_name}".encode("utf-8")
            ).hexdigest()
            self._approvals.require(
                "external_send",
                action_resource,
                f"Use vault credential '{field_name}' with the approved execution adapter for {domain}",
                approval_id,
                requester=requester,
            )
        except ApprovalError:
            self._audit(
                field_name,
                requester,
                f"controlled execution for {domain}",
                classification,
                "credential_proxy",
                "denied",
            )
            raise
        self._audit(
            field_name,
            requester,
            f"controlled execution for {domain}",
            classification,
            "credential_proxy",
            "allowed",
        )
        try:
            if row[2] != self._credential_store.backend_id:
                raise CredentialStoreUnavailable(
                    "Stored credential belongs to another OS backend; re-enter it on this platform"
                )
            credential = self._credential_store.reveal(row[1])
        except CredentialStoreUnavailable as exc:
            self._audit(
                field_name,
                requester,
                f"controlled execution for {domain}",
                classification,
                "credential_proxy",
                "denied",
            )
            raise VaultError(str(exc)) from None
        try:
            result = adapter(credential)
        except Exception as exc:
            safe_message = _redact_text(str(exc), (credential,))
            raise VaultError(f"Credential adapter failed: {safe_message[:300]}") from None
        return _redact_output(result, (credential,))

    def execute_with_vault_placeholders(
        self,
        tool_arguments: object,
        *,
        requester: str,
        purpose: str,
        domain: str,
        adapter: Callable[[object], object],
        approval_ids: Mapping[str, str] | None = None,
    ) -> object:
        """Resolve vault fields only inside a single approved tool invocation."""
        normalized_domain = _validated_approved_domain(domain, self._approved_domains)
        approvals = approval_ids or {}
        field_names: list[str] = []

        def find_fields(value: object) -> None:
            if isinstance(value, str):
                if "{{vault:" in value:
                    field_names.extend(_VAULT_PLACEHOLDER.findall(value))
                    if re.sub(_VAULT_PLACEHOLDER, "", value).find("{{vault:") >= 0:
                        raise ValueError("Malformed vault placeholder in tool arguments")
                return
            if isinstance(value, dict):
                if any(not isinstance(key, str) for key in value):
                    raise ValueError("Tool arguments must use string keys")
                if any("{{vault:" in key for key in value):
                    raise ValueError("Vault placeholders are only supported in argument values")
                for child in value.values():
                    find_fields(child)
                return
            if isinstance(value, (list, tuple)):
                for child in value:
                    find_fields(child)
                return
            if value is not None and not isinstance(value, (bool, int, float)):
                raise ValueError("Tool arguments must contain only JSON-compatible values")

        find_fields(tool_arguments)
        if len(field_names) > 20:
            raise ValueError("A tool request may reference at most 20 vault fields")
        serialized = json.dumps(tool_arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        resource_id = hashlib.sha256(
            f"{normalized_domain}\0{serialized}".encode("utf-8")
        ).hexdigest()
        field_metadata = {name: self._field(name) for name in set(field_names)}
        contains_l2 = any(
            Classification(field[0]) is Classification.L2_SENSITIVE
            for field in field_metadata.values()
        )
        action = "external_sensitive_l2" if contains_l2 else "external_send"
        field_summary = ", ".join(sorted(set(field_names)))
        summary = (
            f"Send one tool request to {normalized_domain}; "
            f"vault fields: {field_summary or 'none'}"
        )[:1000]
        self._approvals.require(
            action,
            resource_id,
            summary,
            approvals.get(action),
            requester=requester,
        )
        secrets: list[str] = []

        def resolve(value: object) -> object:
            if isinstance(value, str):
                def replace(match: re.Match[str]) -> str:
                    field_name = match.group(1)
                    field = field_metadata[field_name]
                    classification = Classification(field[0])
                    try:
                        if classification is Classification.L3_CREDENTIAL:
                            if field[2] != self._credential_store.backend_id:
                                raise CredentialStoreUnavailable(
                                    "Stored credential belongs to another OS backend; re-enter it on this platform"
                                )
                            secret = self._credential_store.reveal(field[1])
                            self._audit(
                                field_name,
                                requester,
                                purpose,
                                classification,
                                "credential_proxy",
                                "allowed",
                            )
                        else:
                            if field[2] != _FERNET_BACKEND:
                                raise VaultError("Personal field has an unsupported encryption backend")
                            secret = self._require_cipher().decrypt(field[1]).decode("utf-8")
                            self._audit(
                                field_name,
                                requester,
                                purpose,
                                classification,
                                "tool_execution",
                                "allowed",
                            )
                    except (ApprovalError, InvalidToken, UnicodeDecodeError, VaultError, CredentialStoreUnavailable):
                        self._audit(
                            field_name,
                            requester,
                            purpose,
                            classification,
                            "tool_execution",
                            "denied",
                        )
                        raise
                    secrets.append(secret)
                    return secret

                return _VAULT_PLACEHOLDER.sub(replace, value)
            if isinstance(value, dict):
                if any(not isinstance(key, str) for key in value):
                    raise ValueError("Tool arguments must use string keys")
                return {key: resolve(child) for key, child in value.items()}
            if isinstance(value, list):
                return [resolve(child) for child in value]
            if isinstance(value, tuple):
                return tuple(resolve(child) for child in value)
            if value is None or isinstance(value, (bool, int, float)):
                return value
            raise ValueError("Tool arguments must contain only JSON-compatible values")

        resolved_arguments = resolve(tool_arguments)
        try:
            result = adapter(resolved_arguments)
        except Exception as exc:
            safe_message = _redact_text(str(exc), tuple(secrets))
            raise VaultError(f"Tool adapter failed: {safe_message[:300]}") from None
        return _redact_output(result, tuple(secrets))

    def audit_log(self, *, limit: int = 100) -> list[dict[str, object]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        rows = self._connection.execute(
            """
            SELECT field_name, requester, purpose, classification, access_kind, outcome, accessed_at
            FROM field_access_audit ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "field_name": row[0],
                "requester": row[1],
                "purpose": row[2],
                "classification": Classification(row[3]).name,
                "access_kind": row[4],
                "outcome": row[5],
                "accessed_at": row[6],
            }
            for row in rows
        ]

    def field_exists(self, field_name: str) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM personal_fields WHERE field_name = ?", (field_name,)
            ).fetchone()
            is not None
        )

    def close(self) -> None:
        self._connection.close()

    def _require_cipher(self) -> Fernet:
        if self._cipher is None:
            raise VaultError(
                "PERSONAL_VAULT_KEY is required for non-credential vault fields"
            )
        return self._cipher

    def _field(self, field_name: str) -> tuple[int, bytes, str]:
        row = self._connection.execute(
            """
            SELECT classification, encrypted_value, encryption_backend
            FROM personal_fields WHERE field_name = ?
            """,
            (field_name,),
        ).fetchone()
        if row is None:
            self._audit(
                field_name,
                "unknown",
                "attempted field read",
                Classification.L0_PUBLIC,
                "read",
                "not_found",
            )
            raise VaultError("Vault field was not found")
        return int(row[0]), bytes(row[1]), str(row[2])

    def _audit(
        self,
        field_name: str,
        requester: str,
        purpose: str,
        classification: Classification,
        access_kind: str,
        outcome: str,
    ) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO field_access_audit (
                    field_name, requester, purpose, classification,
                    access_kind, outcome, accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    field_name,
                    requester[:128],
                    purpose[:500],
                    int(classification),
                    access_kind,
                    outcome,
                    self._clock().isoformat(),
                ),
            )


def _validate_field(field_name: str, value: str) -> None:
    if not _FIELD_NAME.fullmatch(field_name):
        raise ValueError("Vault field name contains invalid characters")
    if not value:
        raise ValueError("Vault values must not be empty")


def _validated_approved_domain(domain: str, approved_domains: frozenset[str]) -> str:
    parsed_domain = urlsplit("//" + domain)
    normalized_domain = (parsed_domain.hostname or "").rstrip(".").casefold()
    try:
        has_port = parsed_domain.port is not None
    except ValueError:
        has_port = True
    if (
        not parsed_domain.netloc
        or parsed_domain.path
        or parsed_domain.query
        or parsed_domain.fragment
        or has_port
        or parsed_domain.username is not None
        or parsed_domain.password is not None
        or normalized_domain not in approved_domains
    ):
        raise VaultError("Credential use is blocked for an unapproved provider domain")
    return normalized_domain


def _redact_text(value: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[redacted]")
    return value


def _redact_output(value: object, secrets: tuple[str, ...]) -> object:
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, bytes):
        redacted = value
        for secret in secrets:
            if secret:
                redacted = redacted.replace(secret.encode("utf-8"), b"[redacted]")
        return redacted
    if isinstance(value, list):
        return [_redact_output(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_output(item, secrets) for item in value)
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            redacted_key = _redact_text(key, secrets) if isinstance(key, str) else key
            output[redacted_key] = _redact_output(item, secrets)
        return output
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise VaultError("Credential adapter returned an unsupported result type")
