import json

from autofreeagent.service_audit import (
    OFFICIAL_GROQ_URLS,
    ServiceAudit,
    ServiceAuditStore,
)


def groq_audit(tmp_path):
    return ServiceAudit(
        provider_id="groq",
        provider_domain="groq.com",
        account_tier="free-tier",
        user_attested_read_acceptance=True,
        attestation_date="2026-12-31T00:31:32+09:00",
        zdr_status="unknown",
        retention_risk="No default inference retention claim; reliability/abuse logs may exist for up to 30 days.",
        price_status="Free-tier is user-attested; gpt-oss-20b example prices need Console verification.",
        region_status="Unknown; verify Console region.",
        model_availability_status="Unknown; verify Console model availability.",
        services_agreement_url=OFFICIAL_GROQ_URLS["services_agreement"],
        your_data_url=OFFICIAL_GROQ_URLS["your_data"],
        rate_limits_url=OFFICIAL_GROQ_URLS["rate_limits"],
        models_url=OFFICIAL_GROQ_URLS["models"],
        note="User-attested read and acceptance; not independent legal approval or paid-use permission.",
    )


def test_groq_audit_is_local_and_not_mapped_to_no_retention(tmp_path):
    database = str(tmp_path / "audit.sqlite3")
    store = ServiceAuditStore(database)
    audit_id = store.record(groq_audit(tmp_path))
    records = store.list_records(provider_id="groq")
    store.close()

    assert audit_id.startswith("groq:")
    assert records[0]["account_tier"] == "free-tier"
    assert records[0]["zdr_status"] == "unknown"
    assert "30 days" in records[0]["retention_risk"]
    assert records[0]["user_attested_read_acceptance"] == 1


def test_groq_audit_rejects_paid_or_false_acceptance(tmp_path):
    store = ServiceAuditStore(str(tmp_path / "audit.sqlite3"))
    paid = groq_audit(tmp_path)
    object_paid = ServiceAudit(
        **{**paid.__dict__, "account_tier": "paid"}
    )
    try:
        try:
            store.record(object_paid)
        except ValueError as error:
            assert "free-tier" in str(error)
        false_acceptance = ServiceAudit(
            **{
                **paid.__dict__,
                "user_attested_read_acceptance": False,
            }
        )
        try:
            store.record(false_acceptance)
        except ValueError as error:
            assert "explicitly attested" in str(error)
    finally:
        store.close()
