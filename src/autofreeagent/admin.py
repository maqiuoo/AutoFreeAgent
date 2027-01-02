"""Local administration for approvals, skills, provider review, and the vault."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from autofreeagent.api_catalog import ApiCandidate, ApiCatalog
from autofreeagent.approvals import ApprovalError, ApprovalLedger, ApprovalRequired
from autofreeagent.data_policy import Classification
from autofreeagent.reports import WeeklyReportService, build_weekly_snapshot
from autofreeagent.research import (
    CompositeResearchSearch,
    FileCorpusAdapter,
    ResearchService,
    SkillHistoryAdapter,
)
from autofreeagent.skills import SkillLibrary
from autofreeagent.usage_store import UsageStore
from autofreeagent.vault import PersonalVault, VaultError
from autofreeagent.preflight import run_preflight
from autofreeagent.provider_discovery import (
    DiscoveryError,
    discover_zero_price_candidates,
)
from autofreeagent.service_audit import (
    ServiceAuditStore,
    read_audit_json,
)


def main() -> None:
    load_dotenv()
    parser = _build_parser()
    args = parser.parse_args()
    if args.command == "preflight":
        if args.env_file:
            env_file = Path(args.env_file)
            if not env_file.is_file():
                print("BLOCKED Environment file: configured file was not found", file=sys.stderr)
                raise SystemExit(2)
            load_dotenv(env_file, override=True)
        if getattr(args, "groq_env_file", None):
            groq_env_file = Path(args.groq_env_file)
            if not groq_env_file.is_file():
                print("BLOCKED Groq environment file: configured file was not found", file=sys.stderr)
                raise SystemExit(2)
            load_dotenv(groq_env_file, override=True)
        raise SystemExit(
            run_preflight(
                probe_proxy=args.probe_proxy,
                check_docker=args.check_docker,
                probe_groq=args.probe_groq,
                probe_telegram_live=args.probe_telegram_live,
            )
        )
    if args.command == "discover-free":
        try:
            candidates = asyncio.run(discover_zero_price_candidates())
        except DiscoveryError as exc:
            print(f"Discovery unavailable: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
        if not candidates:
            print("No zero-listed-price models were found in the official directory.")
        else:
            print("Official public directory results; review required; no models are enabled:")
            for candidate in candidates:
                print(
                    f"- {candidate.model_id} | {candidate.name} | "
                    f"{candidate.directory_price} | account/key may be required | "
                    "data policy unverified | not routable"
                )
        print(
            "Discovery fetched public metadata only. It did not send prompts, register "
            "accounts, obtain keys, or verify current price, quota, region, or data policy."
        )
        raise SystemExit(0)
    database_path = os.getenv(
        "AUTO_FREE_AGENT_STATE_DB", "data/resource_usage.sqlite3"
    )
    if args.command == "groq-audit-record":
        audit_store = ServiceAuditStore(database_path)
        try:
            audit = read_audit_json(args.json_file)
            audit_id = audit_store.record(audit)
            print(f"Recorded local Groq audit: {audit_id}")
            raise SystemExit(0)
        finally:
            audit_store.close()
    if args.command == "groq-audit-list":
        audit_store = ServiceAuditStore(database_path)
        try:
            records = audit_store.list_records(provider_id="groq")
            if not records:
                print("No local Groq audit records.")
            else:
                print(
                    "\n".join(
                        (
                            f"{row['audit_id']} | account={row['account_tier']} "
                            f"| attested={bool(row['user_attested_read_acceptance'])} "
                            f"| date={row['attestation_date']} | ZDR={row['zdr_status']} "
                            f"| retention={row['retention_risk']} "
                            f"| price={row['price_status']} "
                            f"| region={row['region_status']} "
                            f"| model availability={row['model_availability_status']}"
                        )
                        for row in records
                    )
                )
            raise SystemExit(0)
        finally:
            audit_store.close()
    try:
        result = _dispatch(args, database_path)
    except (ValueError, KeyError, PermissionError, ApprovalError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    if result is not None:
        print(result)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m autofreeagent.admin")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("approvals", help="list pending approvals for the local administrator")
    decide = commands.add_parser("decide", help="approve or deny a pending request")
    decide.add_argument("request_id")
    decide.add_argument("decision", choices=("approve", "deny"))

    import_candidates = commands.add_parser(
        "candidate-import", help="import candidate metadata from a local JSON file (no network)"
    )
    import_candidates.add_argument("json_file")
    commands.add_parser("candidate-list", help="list local API candidates and policy status")
    commands.add_parser(
        "discover-free",
        help="list zero-listed-price candidates from the official public directory (read-only)",
    )
    candidate_approve = commands.add_parser(
        "candidate-approve", help="approve a reviewed API candidate for manual setup"
    )
    candidate_approve.add_argument("candidate_id")
    candidate_approve.add_argument("--approval-id")
    groq_record = commands.add_parser(
        "groq-audit-record",
        help="record a local, per-deployment Groq user-acceptance audit",
    )
    groq_record.add_argument("json_file")
    commands.add_parser(
        "groq-audit-list",
        help="list local Groq service audits without printing secrets",
    )

    skill_add = commands.add_parser("skill-add", help="create a versioned local skill")
    skill_add.add_argument("name")
    skill_add.add_argument("content_file")
    skill_add.add_argument("--sources-file")
    skill_research = commands.add_parser(
        "skill-research", help="record a locally gathered research summary and citations"
    )
    skill_research.add_argument("name")
    skill_research.add_argument("query")
    skill_research.add_argument("summary_file")
    skill_research.add_argument("sources_file")
    skill_research.add_argument("--refresh", action="store_true")
    local_research = commands.add_parser(
        "skill-research-local",
        help="search local corpora and saved skills, then record cited results",
    )
    local_research.add_argument("name")
    local_research.add_argument("query")
    local_research.add_argument(
        "--corpus",
        action="append",
        required=True,
        help="local text corpus directory; may be supplied more than once",
    )
    local_research.add_argument("--refresh", action="store_true")
    local_research.add_argument("--limit", type=int, default=10)
    commands.add_parser("skill-list", help="list current skill versions")
    feedback = commands.add_parser("skill-feedback", help="record +1 or -1 skill feedback")
    feedback.add_argument("name")
    feedback.add_argument("version", type=int)
    feedback.add_argument("rating", choices=("+", "-"))
    feedback.add_argument("--user", default="local-admin")
    undo = commands.add_parser("skill-undo", help="append a reversible restore version")
    undo.add_argument("name")
    undo.add_argument("version", type=int)
    proposal = commands.add_parser(
        "skill-propose", help="create a pending skill optimization proposal"
    )
    proposal.add_argument("name")
    proposal.add_argument("content_file")
    proposal.add_argument("reason")
    apply = commands.add_parser(
        "skill-apply", help="apply an optimization after a separate approval"
    )
    apply.add_argument("proposal_id")
    apply.add_argument("--approval-id")

    vault_put = commands.add_parser(
        "vault-put", help="encrypt a personal field; secret is entered without echo"
    )
    vault_put.add_argument("field_name")
    vault_put.add_argument("classification", choices=("L0", "L1", "L2"))
    vault_put.add_argument("--approval-id")
    vault_put.add_argument("--user", default="local-admin")
    vault_key = commands.add_parser(
        "vault-put-key", help="store an L3 credential after new-key approval"
    )
    vault_key.add_argument("field_name")
    vault_key.add_argument("--approval-id")
    vault_key.add_argument("--user", default="local-admin")
    vault_read = commands.add_parser(
        "vault-read", help="read a non-credential field to this local terminal"
    )
    vault_read.add_argument("field_name")
    vault_read.add_argument("--approval-id")
    vault_read.add_argument("--user", default="local-admin")
    vault_read.add_argument("--purpose", default="explicit local administrator read")

    commands.add_parser("weekly-report", help="print local aggregate metrics for the last week")
    commands.add_parser("weekly-report-latest", help="print the latest persisted local report")
    preflight = commands.add_parser(
        "preflight", help="validate configuration and local runtime prerequisites"
    )
    preflight.add_argument(
        "--probe-proxy",
        action="store_true",
        help="send authenticated GET /models to the configured proxy",
    )
    preflight.add_argument(
        "--check-docker",
        action="store_true",
        help="check the local Docker daemon and sandbox image",
    )
    preflight.add_argument(
        "--env-file",
        help="load a local dotenv file for readiness checks",
    )
    preflight.add_argument(
        "--groq-env-file",
        help="load a local Groq environment file only for secret-presence and optional probes",
    )
    preflight.add_argument(
        "--probe-groq",
        action="store_true",
        help="send a single harmless Groq connectivity prompt using GROQ_API_KEY",
    )
    preflight.add_argument(
        "--probe-telegram-live",
        action="store_true",
        help="call Telegram getMe and optionally send a harmless test message",
    )
    return parser


def _dispatch(args: argparse.Namespace, database_path: str) -> str | None:
    if args.command == "approvals":
        ledger = ApprovalLedger(database_path)
        try:
            requests = ledger.pending()
            return "\n".join(
                f"{item.request_id} | {item.requester} | {item.action} | {item.summary}"
                for item in requests
            ) or "No pending approvals."
        finally:
            ledger.close()
    if args.command == "decide":
        ledger = ApprovalLedger(database_path)
        try:
            request = ledger.decide(
                args.request_id, approved=args.decision == "approve"
            )
            return f"{request.status}: {request.request_id}"
        finally:
            ledger.close()
    if args.command.startswith("candidate-"):
        return _candidate_command(args, database_path)
    if args.command.startswith("skill-"):
        return _skill_command(args, database_path)
    if args.command.startswith("vault-"):
        return _vault_command(args, database_path)
    if args.command in {"weekly-report", "weekly-report-latest"}:
        usage = UsageStore(database_path)
        ledger = ApprovalLedger(database_path)
        skills = SkillLibrary(database_path, ledger)
        candidates = ApiCatalog(database_path)
        tasks = _TaskSummary(database_path)
        report_service = WeeklyReportService(
            database_path,
            lambda: build_weekly_snapshot(
                tasks,
                usage,
                ledger,
                skills,
                candidates,
            ),
            interval_seconds=int(
                os.getenv("AUTO_FREE_AGENT_REPORT_INTERVAL_SECONDS", "604800")
            ),
        )
        try:
            report = (
                report_service.generate_now()
                if args.command == "weekly-report"
                else report_service.latest()
            )
            return (
                json.dumps(report, ensure_ascii=False, sort_keys=True)
                if report is not None
                else "No persisted local report is available."
            )
        finally:
            report_service.close()
            tasks.close()
            candidates.close()
            skills.close()
            ledger.close()
            usage.close()
    raise ValueError("Unsupported administration command")


def _candidate_command(args: argparse.Namespace, database_path: str) -> str | None:
    catalog = ApiCatalog(database_path)
    approvals = ApprovalLedger(database_path)
    try:
        if args.command == "candidate-import":
            document = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
            if not isinstance(document, list):
                raise ValueError("Candidate import file must contain a JSON array")
            candidates = [
                ApiCandidate(
                    candidate_id=item["candidate_id"],
                    name=item["name"],
                    endpoint=item["endpoint"],
                    terms_url=item.get("terms_url"),
                    privacy_url=item.get("privacy_url"),
                    training_policy=item.get("training_policy", "unknown"),
                    policy_verified=item.get("policy_verified", False),
                    requires_api_key=item.get("requires_api_key", True),
                    declared_free=item.get("declared_free", False),
                    policy_reviewer=item.get("policy_reviewer"),
                    terms_reviewed_at=item.get("terms_reviewed_at"),
                    privacy_reviewed_at=item.get("privacy_reviewed_at"),
                    policy_evidence=item.get("policy_evidence"),
                )
                for item in document
            ]
            return f"Imported {catalog.import_candidates(candidates)} local candidate(s); no URLs were fetched."
        if args.command == "candidate-list":
            return json.dumps(catalog.list_candidates(), ensure_ascii=False, indent=2)
        result = catalog.approve_for_manual_setup(
            args.candidate_id,
            approvals=approvals,
            approval_id=args.approval_id,
        )
        return (
            f"{result['status']}: {result['candidate_id']}; no registration or API key was created."
        )
    finally:
        approvals.close()
        catalog.close()


def _skill_command(args: argparse.Namespace, database_path: str) -> str:
    approvals = ApprovalLedger(database_path)
    skills = SkillLibrary(database_path, approvals)
    try:
        if args.command == "skill-add":
            sources = _read_sources(args.sources_file)
            version = skills.create(
                args.name,
                Path(args.content_file).read_text(encoding="utf-8"),
                sources=sources,
            )
            return f"Created {version.name} v{version.version}."
        if args.command == "skill-research":
            existing = skills.find_research(args.query, skill_name=args.name)
            if existing is not None and not args.refresh:
                return (
                    f"Reused saved research {existing.name} v{existing.version}; "
                    "pass --refresh to create a new sourced version."
                )
            sources = _read_sources(args.sources_file)
            version = skills.record_research(
                args.name,
                args.query,
                Path(args.summary_file).read_text(encoding="utf-8"),
                sources=sources,
                refresh=args.refresh,
            )
            return f"Recorded local research as {version.name} v{version.version}."
        if args.command == "skill-research-local":
            adapters = [
                FileCorpusAdapter(f"local-{index}", root)
                for index, root in enumerate(args.corpus, start=1)
            ]
            adapters.append(SkillHistoryAdapter(skills))
            service = ResearchService(CompositeResearchSearch(adapters), skills)
            result = asyncio.run(
                service.research(
                    args.query,
                    skill_name=args.name,
                    refresh=args.refresh,
                    limit=args.limit,
                )
            )
            if result.reused:
                return (
                    f"Reused saved research {result.skill_name} "
                    f"v{result.skill_version}; no source search was repeated."
                )
            failures = ", ".join(
                item.source_id for item in (result.batch.failures if result.batch else ())
            ) or "none"
            return (
                f"Recorded research as {result.skill_name} v{result.skill_version}; "
                f"{len(result.batch.hits) if result.batch else 0} cited hit(s); "
                f"source failures: {failures}."
            )
        if args.command == "skill-list":
            return json.dumps(
                [
                    {
                        "name": item.name,
                        "version": item.version,
                        "content_hash": item.content_hash,
                        "change_reason": item.change_reason,
                    }
                    for item in skills.list_skills()
                ],
                ensure_ascii=False,
                indent=2,
            )
        if args.command == "skill-feedback":
            skills.feedback(
                args.name,
                args.version,
                user_id=args.user,
                rating=1 if args.rating == "+" else -1,
            )
            return "Feedback recorded."
        if args.command == "skill-undo":
            restored = skills.undo(args.name, args.version)
            return f"Restored as {restored.name} v{restored.version}."
        if args.command == "skill-propose":
            proposal_id = skills.propose_optimization(
                args.name,
                Path(args.content_file).read_text(encoding="utf-8"),
                reason=args.reason,
            )
            return f"Pending optimization proposal: {proposal_id}."
        restored = skills.apply_optimization(
            args.proposal_id, approval_id=args.approval_id
        )
        return f"Applied as {restored.name} v{restored.version}."
    finally:
        skills.close()
        approvals.close()


def _vault_command(args: argparse.Namespace, database_path: str) -> str:
    key = os.getenv("PERSONAL_VAULT_KEY", "").strip()
    if args.command == "vault-put" and not key:
        raise ValueError(
            "PERSONAL_VAULT_KEY is required to store ordinary L0-L2 vault fields"
        )
    approvals = ApprovalLedger(database_path)
    catalog = ApiCatalog(database_path)
    vault = PersonalVault(
        database_path,
        key,
        approvals,
        approved_domains=catalog.approved_domains(),
    )
    try:
        if args.command == "vault-put":
            if vault.field_exists(args.field_name) and not args.approval_id:
                approvals.require(
                    "overwrite",
                    args.field_name,
                    f"Replace an existing personal vault field '{args.field_name}'",
                    None,
                    requester=args.user,
                )
            value = getpass.getpass("Vault value (hidden): ")
            vault.put(
                args.field_name,
                value,
                Classification[args.classification],
                approval_id=args.approval_id,
                requester=args.user,
            )
            return f"Encrypted field saved: {args.field_name}."
        if args.command == "vault-put-key":
            if args.approval_id is None:
                approvals.require(
                    "new_api_key",
                    args.field_name,
                    "Store a new encrypted L3 credential in the local vault",
                    None,
                    requester=args.user,
                )
            value = getpass.getpass("API key (hidden; never use as a command argument): ")
            vault.put_credential(
                args.field_name,
                value,
                approval_id=args.approval_id,
                requester=args.user,
            )
            return f"Encrypted credential saved: {args.field_name}."
        value = vault.read(
            args.field_name,
            requester=args.user,
            purpose=args.purpose,
            approval_id=args.approval_id,
        )
        return value
    finally:
        vault.close()
        catalog.close()
        approvals.close()


def _read_sources(path: str | None) -> tuple[tuple[str, str, str], ...]:
    if path is None:
        return ()
    document: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, list):
        raise ValueError("Source file must contain a JSON array")
    return tuple(
        (item["url"], item["title"], item.get("policy_status", "unknown"))
        for item in document
    )


class _TaskSummary:
    def __init__(self, database_path: str) -> None:
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS task_runs (
                task_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                submitted_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                step_count INTEGER NOT NULL,
                completed_steps INTEGER NOT NULL,
                requires_gui INTEGER NOT NULL,
                error_category TEXT
            )
            """
        )
        self._connection.commit()

    def weekly_summary(self) -> dict[str, int]:
        from datetime import UTC, datetime, timedelta

        since = (datetime.now(UTC) - timedelta(days=7)).isoformat()
        rows = self._connection.execute(
            """
            SELECT status, COUNT(*) FROM task_runs
            WHERE julianday(submitted_at) >= julianday(?)
            GROUP BY status
            """,
            (since,),
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    def close(self) -> None:
        self._connection.close()


if __name__ == "__main__":
    main()
