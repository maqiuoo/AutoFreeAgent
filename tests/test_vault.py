import base64
import os
import subprocess

import pytest
from cryptography.fernet import Fernet

from autofreeagent.approvals import ApprovalError, ApprovalLedger, ApprovalRequired
from autofreeagent import credential_store
from autofreeagent.credential_store import (
    CredentialStoreUnavailable,
    DPAPICredentialStore,
    SecretToolCredentialStore,
    system_credential_store,
)
from autofreeagent.data_policy import Classification
from autofreeagent.vault import PersonalVault, VaultError


class TestCredentialStore:
    backend_id = "dpapi_current_user"

    def protect(self, value):
        return b"test-dpapi:" + base64.urlsafe_b64encode(value.encode("utf-8"))

    def reveal(self, ciphertext):
        if not ciphertext.startswith(b"test-dpapi:"):
            raise CredentialStoreUnavailable("Mock credential ciphertext invalid")
        return base64.urlsafe_b64decode(
            ciphertext.removeprefix(b"test-dpapi:")
        ).decode("utf-8")


def test_l2_vault_reads_need_a_fresh_approval_and_are_audited(tmp_path):
    database = str(tmp_path / "vault.sqlite3")
    approvals = ApprovalLedger(database)
    vault = PersonalVault(database, Fernet.generate_key().decode(), approvals)
    vault.put("health.note", "private health detail", Classification.L2_SENSITIVE)

    with pytest.raises(ApprovalRequired) as required:
        vault.read(
            "health.note", requester="42", purpose="answer a private question"
        )
    approvals.decide(required.value.request_id, approved=True, requester="42")
    assert vault.read(
        "health.note",
        requester="42",
        purpose="answer a private question",
        approval_id=required.value.request_id,
    ) == "private health detail"

    audit = vault.audit_log()
    assert [(entry["outcome"], entry["access_kind"]) for entry in audit] == [
        ("allowed", "read"),
        ("denied", "read"),
    ]
    assert "private health detail" not in repr(audit)
    vault.close()
    approvals.close()


def test_l3_credentials_never_read_to_context_and_only_reach_approved_adapter(tmp_path):
    database = str(tmp_path / "vault.sqlite3")
    approvals = ApprovalLedger(database)
    vault = PersonalVault(
        database,
        "",
        approvals,
        approved_domains=frozenset({"api.example.test"}),
        credential_store=TestCredentialStore(),
    )
    with pytest.raises(ApprovalRequired) as storage_request:
        vault.put_credential("provider.key", "sk-private-secret-value")
    approvals.decide(storage_request.value.request_id, approved=True)
    vault.put_credential(
        "provider.key",
        "sk-private-secret-value",
        approval_id=storage_request.value.request_id,
    )

    with pytest.raises(VaultError):
        vault.read(
            "provider.key",
            requester="42",
            purpose="model context",
        )
    with pytest.raises(VaultError):
        vault.use_credential(
            "provider.key",
            requester="42",
            domain="unapproved.example.test",
            adapter=lambda secret: secret,
        )

    with pytest.raises(ApprovalRequired) as use_request:
        vault.use_credential(
            "provider.key",
            requester="42",
            domain="api.example.test",
            adapter=lambda secret: secret.endswith("value"),
        )
    approvals.decide(use_request.value.request_id, approved=True, requester="42")
    result = vault.use_credential(
        "provider.key",
        requester="42",
        domain="api.example.test",
        approval_id=use_request.value.request_id,
        adapter=lambda secret: secret.endswith("value"),
    )
    assert result is True
    assert "sk-private-secret-value" not in repr(vault.audit_log())
    stored = vault._connection.execute(
        "SELECT encrypted_value, encryption_backend FROM personal_fields WHERE field_name = ?",
        ("provider.key",),
    ).fetchone()
    assert b"sk-private-secret-value" not in stored[0]
    assert stored[1] == "dpapi_current_user"
    vault.close()
    approvals.close()


def test_vault_placeholders_are_resolved_only_for_approved_tool_calls_and_redacted(
    tmp_path, caplog
):
    database = str(tmp_path / "vault.sqlite3")
    approvals = ApprovalLedger(database)
    vault = PersonalVault(
        database,
        Fernet.generate_key().decode(),
        approvals,
        approved_domains=frozenset({"api.example.test"}),
        credential_store=TestCredentialStore(),
    )
    vault.put("profile.note", "sensitive-profile-value", Classification.L2_SENSITIVE)
    with pytest.raises(ApprovalRequired) as save_request:
        vault.put_credential("provider.key", "dummy-unit-test-token")
    approvals.decide(save_request.value.request_id, approved=True)
    vault.put_credential(
        "provider.key",
        "dummy-unit-test-token",
        approval_id=save_request.value.request_id,
    )
    arguments = {
        "headers": {"Authorization": "Bearer {{vault:provider.key}}"},
        "body": {"note": "{{vault:profile.note}}"},
    }

    with pytest.raises(ApprovalRequired) as send_request:
        vault.execute_with_vault_placeholders(
            arguments,
            requester="42",
            purpose="submit an approved form",
            domain="api.example.test",
            adapter=lambda payload: payload,
        )
    assert send_request.value.action == "external_sensitive_l2"
    approvals.decide(send_request.value.request_id, approved=True, requester="42")
    received = {}
    result = vault.execute_with_vault_placeholders(
        arguments,
        requester="42",
        purpose="submit an approved form",
        domain="api.example.test",
        approval_ids={"external_sensitive_l2": send_request.value.request_id},
        adapter=lambda payload: received.update(payload) or payload,
    )

    assert received["headers"]["Authorization"] == "Bearer dummy-unit-test-token"
    assert received["body"]["note"] == "sensitive-profile-value"
    assert result["headers"]["Authorization"] == "Bearer [redacted]"
    assert result["body"]["note"] == "[redacted]"
    assert "dummy-unit-test-token" not in repr(vault.audit_log())
    assert "sensitive-profile-value" not in repr(vault.audit_log())
    assert "dummy-unit-test-token" not in caplog.text
    with pytest.raises(ApprovalError):
        vault.execute_with_vault_placeholders(
            arguments,
            requester="42",
            purpose="submit again",
            domain="api.example.test",
            approval_ids={"external_sensitive_l2": send_request.value.request_id},
            adapter=lambda payload: payload,
        )
    with pytest.raises(ApprovalRequired) as retry_request:
        vault.execute_with_vault_placeholders(
            arguments,
            requester="42",
            purpose="submit after expired consent",
            domain="api.example.test",
            adapter=lambda payload: payload,
        )
    approvals.decide(retry_request.value.request_id, approved=True, requester="42")

    def failing_adapter(_payload):
        raise RuntimeError("unit-test adapter error included dummy-unit-test-token")

    with pytest.raises(VaultError) as adapter_error:
        vault.execute_with_vault_placeholders(
            arguments,
            requester="42",
            purpose="submit with a failing adapter",
            domain="api.example.test",
            approval_ids={"external_sensitive_l2": retry_request.value.request_id},
            adapter=failing_adapter,
        )
    assert "dummy-unit-test-token" not in str(adapter_error.value)
    assert "sensitive-profile-value" not in str(adapter_error.value)
    assert "dummy-unit-test-token" not in caplog.text
    vault.close()
    approvals.close()


def test_dpapi_uses_current_user_store_or_reports_unavailable_without_fallback(
    monkeypatch,
):
    store = DPAPICredentialStore()
    value = "unit-test-only-placeholder-secret"
    if os.name == "nt":
        encrypted = store.protect(value)
        assert value.encode("utf-8") not in encrypted
        assert store.reveal(encrypted) == value
    else:
        with pytest.raises(CredentialStoreUnavailable):
            store.protect(value)
    monkeypatch.setattr(credential_store.os, "name", "posix")
    with pytest.raises(CredentialStoreUnavailable, match="no plaintext fallback"):
        store.protect(value)


def test_linux_secret_tool_store_uses_a_random_reference_and_never_secret_argv(
    monkeypatch,
):
    value = "linux-unit-test-secret"
    captured = []
    monkeypatch.setattr("autofreeagent.credential_store.shutil.which", lambda _: "secret-tool")

    def run(arguments, **kwargs):
        captured.append((arguments, kwargs))
        if arguments[1] == "store":
            return subprocess.CompletedProcess(arguments, 0, stdout=b"")
        return subprocess.CompletedProcess(
            arguments, 0, stdout=captured[0][1]["input"]
        )

    monkeypatch.setattr("autofreeagent.credential_store.subprocess.run", run)
    store = SecretToolCredentialStore()
    reference = store.protect(value)

    assert reference.startswith(b"secret-tool:v1:")
    assert value not in repr(captured[0][0])
    assert captured[0][1]["input"] != value.encode("utf-8")
    assert store.reveal(reference) == value
    assert captured[1][0][1] == "lookup"
    assert captured[0][1]["stderr"] is subprocess.DEVNULL
    assert captured[1][1]["stderr"] is subprocess.DEVNULL


def test_linux_secret_tool_missing_keyring_fails_closed(monkeypatch):
    monkeypatch.setattr("autofreeagent.credential_store.shutil.which", lambda _: None)
    store = SecretToolCredentialStore()

    with pytest.raises(CredentialStoreUnavailable, match="active keyring"):
        store.protect("unit-test-secret")


def test_unsupported_platform_can_run_but_credential_use_fails_closed(monkeypatch):
    monkeypatch.setattr(credential_store.os, "name", "posix")
    monkeypatch.setattr(credential_store.sys, "platform", "darwin")
    store = system_credential_store()

    with pytest.raises(CredentialStoreUnavailable, match="No supported OS"):
        store.protect("unit-test-secret")


def test_fernet_key_is_required_for_noncredential_fields_and_invalid_key_fails_closed(
    tmp_path,
):
    ledger = ApprovalLedger(str(tmp_path / "state.sqlite3"))
    vault = PersonalVault(
        ":memory:", "", ledger, credential_store=TestCredentialStore()
    )
    with pytest.raises(VaultError, match="PERSONAL_VAULT_KEY"):
        vault.put("ordinary.note", "no key", Classification.L1_INTERNAL)
    vault.close()
    with pytest.raises(ValueError):
        PersonalVault(":memory:", "not-a-fernet-key", ledger)
    ledger.close()
