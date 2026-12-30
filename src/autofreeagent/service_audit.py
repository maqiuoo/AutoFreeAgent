"""Local, per-deployment records of provider terms acceptance."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from autofreeagent.state_storage import prepare_database_file


@dataclass(frozen=True)
class ServiceAudit:
    provider_id: str
    provider_domain: str
    account_tier: str
    user_attested_read_acceptance: bool
    attestation_date: str
    zdr_status: str
    retention_risk: str
    price_status: str
    region_status: str
    model_availability_status: str
    services_agreement_url: str
    your_data_url: str
    rate_limits_url: str
    models_url: str
    note: str


OFFICIAL_GROQ_URLS = {
    "services_agreement": "https://console.groq.com/docs/legal/services-agreement",
    "your_data": "https://console.groq.com/docs/your-data",
    "rate_limits": "https://console.groq.com/docs/rate-limits",
    "models": "https://console.groq.com/docs/models",
}


class ServiceAuditStore:
    def __init__(self, database_path: str) -> None:
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS service_audits (
                audit_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL,
                provider_domain TEXT NOT NULL,
                account_tier TEXT NOT NULL,
                user_attested_read_acceptance INTEGER NOT NULL,
                attestation_date TEXT NOT NULL,
                zdr_status TEXT NOT NULL,
                retention_risk TEXT NOT NULL,
                price_status TEXT NOT NULL,
                region_status TEXT NOT NULL,
                model_availability_status TEXT NOT NULL,
                services_agreement_url TEXT NOT NULL,
                your_data_url TEXT NOT NULL,
                rate_limits_url TEXT NOT NULL,
                models_url TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self._connection.commit()

    def record(self, audit: ServiceAudit) -> str:
        _validate_audit(audit)
        audit_id = (
            f"{audit.provider_id}:{audit.attestation_date}:{datetime.now(UTC).isoformat()}"
        )
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO service_audits (
                    audit_id, provider_id, provider_domain, account_tier,
                    user_attested_read_acceptance, attestation_date, zdr_status,
                    retention_risk, price_status, region_status,
                    model_availability_status, services_agreement_url,
                    your_data_url, rate_limits_url, models_url, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    audit.provider_id,
                    audit.provider_domain,
                    audit.account_tier,
                    int(audit.user_attested_read_acceptance),
                    audit.attestation_date,
                    audit.zdr_status,
                    audit.retention_risk,
                    audit.price_status,
                    audit.region_status,
                    audit.model_availability_status,
                    audit.services_agreement_url,
                    audit.your_data_url,
                    audit.rate_limits_url,
                    audit.models_url,
                    audit.note,
                    datetime.now(UTC).isoformat(),
                ),
            )
        return audit_id

    def list_records(self, provider_id: str | None = None) -> list[dict[str, object]]:
        if provider_id:
            rows = self._connection.execute(
                "SELECT * FROM service_audits WHERE provider_id = ? ORDER BY created_at DESC",
                (provider_id,),
            ).fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM service_audits ORDER BY created_at DESC"
            ).fetchall()
        names = [
            row[1]
            for row in self._connection.execute(
                "PRAGMA table_info(service_audits)"
            ).fetchall()
        ]
        return [dict(zip(names, row)) for row in rows]

    def close(self) -> None:
        self._connection.close()


def read_audit_json(path: str) -> ServiceAudit:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("Groq audit JSON must be an object")
    return ServiceAudit(
        provider_id=str(document.get("provider_id", "")),
        provider_domain=str(document.get("provider_domain", "")),
        account_tier=str(document.get("account_tier", "")),
        user_attested_read_acceptance=document.get("user_attested_read_acceptance") is True,
        attestation_date=str(document.get("attestation_date", "")),
        zdr_status=str(document.get("zdr_status", "")),
        retention_risk=str(document.get("retention_risk", "")),
        price_status=str(document.get("price_status", "")),
        region_status=str(document.get("region_status", "")),
        model_availability_status=str(document.get("model_availability_status", "")),
        services_agreement_url=str(document.get("services_agreement_url", "")),
        your_data_url=str(document.get("your_data_url", "")),
        rate_limits_url=str(document.get("rate_limits_url", "")),
        models_url=str(document.get("models_url", "")),
        note=str(document.get("note", "")),
    )


def _validate_audit(audit: ServiceAudit) -> None:
    if audit.provider_id != "groq" or audit.provider_domain != "groq.com":
        raise ValueError("Only Groq audit records can be recorded with this provider-specific flow")
    if audit.account_tier != "free-tier":
        raise ValueError("Groq audit record must explicitly state account_tier=free-tier")
    if not audit.user_attested_read_acceptance:
        raise ValueError("User acceptance must be explicitly attested by the user")
    try:
        datetime.fromisoformat(audit.attestation_date)
    except ValueError as exc:
        raise ValueError("attestation_date must be an ISO-8601 timestamp") from exc
    if audit.zdr_status != "unknown":
        raise ValueError("This flow requires zdr_status=unknown until the Console is verified")
    for name, url in (
        ("services_agreement_url", audit.services_agreement_url),
        ("your_data_url", audit.your_data_url),
        ("rate_limits_url", audit.rate_limits_url),
        ("models_url", audit.models_url),
    ):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "console.groq.com":
            raise ValueError(f"{name} must use https://console.groq.com")
    if len(audit.note) > 4000:
        raise ValueError("Audit note exceeds 4000 characters")
