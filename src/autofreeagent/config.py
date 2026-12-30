"""Environment-backed application settings."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit


class ConfigurationError(ValueError):
    """Raised when required environment configuration is missing or invalid."""


@dataclass(frozen=True)
class ModelResource:
    source_id: str
    model_alias: str
    training_policy: str = "unknown"
    policy_verified: bool = False
    terms_url: str | None = None
    privacy_url: str | None = None
    provider_domain: str | None = None
    pricing_status: str = "unknown"
    pricing_verified: bool = False
    policy_reviewer: str | None = None
    terms_reviewed_at: str | None = None
    privacy_reviewed_at: str | None = None
    policy_evidence: str | None = None
    local: bool = False


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_ids: frozenset[int]
    litellm_proxy_url: str
    litellm_proxy_api_key: str
    resources: tuple[ModelResource, ...]
    failure_threshold: int
    circuit_cooldown_seconds: int
    usage_db_path: str
    max_concurrent_tasks: int = 3
    max_task_steps: int = 10
    task_timeout_seconds: int = 120
    sandbox_image: str = "autofreeagent-sandbox:local"
    task_workspace_root: str = "data/tasks"
    vault_encryption_key: str = ""
    token_bucket_capacity: int = 12000
    token_bucket_refill_per_second: int = 100
    report_interval_seconds: int = 604800
    model_backend: str = "litellm"
    ollama_base_url: str = "http://127.0.0.1:11434/v1"

    @classmethod
    def from_env(cls) -> Settings:
        token = _required("TELEGRAM_BOT_TOKEN")
        raw_ids = _required("TELEGRAM_ALLOWED_USER_IDS")
        backend = os.getenv("MODEL_BACKEND", "ollama").strip().casefold()
        if backend not in {"ollama", "litellm"}:
            raise ConfigurationError("MODEL_BACKEND must be 'ollama' or 'litellm'")
        if backend == "ollama":
            ollama_url = os.getenv(
                "OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"
            ).strip()
            _validate_loopback_url(ollama_url, "OLLAMA_BASE_URL")
            model_name = os.getenv("OLLAMA_MODEL", "gemma3:1b").strip()
            if (
                not model_name
                or any(character.isspace() for character in model_name)
                or re.search(r"(?:^|[-:])cloud(?:$|[-:])", model_name, re.IGNORECASE)
            ):
                raise ConfigurationError(
                    "OLLAMA_MODEL must be a local model name without whitespace or a cloud tag"
                )
            proxy_api_key = ""
            proxy_url = ""
            resources = (
                ModelResource(
                    source_id="ollama-local",
                    model_alias=model_name,
                    training_policy="no_training",
                    policy_verified=True,
                    pricing_status="verified_free",
                    pricing_verified=True,
                    policy_reviewer="local-runtime",
                    policy_evidence="local_only",
                    local=True,
                ),
            )
        else:
            proxy_api_key = _required("LITELLM_PROXY_API_KEY")
            proxy_url = os.getenv(
                "LITELLM_PROXY_URL", "http://127.0.0.1:4000/v1"
            ).strip()
            resources = _parse_resources(_required("LITELLM_RESOURCES"))
            ollama_url = os.getenv(
                "OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"
            ).strip()
        allowed_ids = _parse_user_ids(raw_ids)
        if backend == "litellm":
            _validate_proxy_url(proxy_url)

        failure_threshold = _positive_int(
            "LITELLM_FAILURE_THRESHOLD", os.getenv("LITELLM_FAILURE_THRESHOLD", "2")
        )
        cooldown = _positive_int(
            "LITELLM_CIRCUIT_COOLDOWN_SECONDS",
            os.getenv("LITELLM_CIRCUIT_COOLDOWN_SECONDS", "60"),
        )
        usage_db_path = os.getenv(
            "AUTO_FREE_AGENT_STATE_DB", "data/resource_usage.sqlite3"
        ).strip()
        if not usage_db_path:
            raise ConfigurationError("AUTO_FREE_AGENT_STATE_DB must not be empty")
        task_workspace_root = os.getenv(
            "AUTO_FREE_AGENT_TASK_ROOT", "data/tasks"
        ).strip()
        if not task_workspace_root:
            raise ConfigurationError("AUTO_FREE_AGENT_TASK_ROOT must not be empty")
        sandbox_image = os.getenv(
            "AUTO_FREE_AGENT_SANDBOX_IMAGE", "autofreeagent-sandbox:local"
        ).strip()
        if sandbox_image != "autofreeagent-sandbox:local":
            raise ConfigurationError(
                "AUTO_FREE_AGENT_SANDBOX_IMAGE must use the locally built project image"
            )

        return cls(
            telegram_bot_token=token,
            allowed_user_ids=allowed_ids,
            litellm_proxy_url=proxy_url.rstrip("/"),
            litellm_proxy_api_key=proxy_api_key,
            resources=resources,
            failure_threshold=failure_threshold,
            circuit_cooldown_seconds=cooldown,
            usage_db_path=usage_db_path,
            max_concurrent_tasks=_positive_int(
                "AUTO_FREE_AGENT_MAX_CONCURRENCY",
                os.getenv("AUTO_FREE_AGENT_MAX_CONCURRENCY", "3"),
            ),
            max_task_steps=_positive_int(
                "AUTO_FREE_AGENT_MAX_STEPS",
                os.getenv("AUTO_FREE_AGENT_MAX_STEPS", "10"),
            ),
            task_timeout_seconds=_positive_int(
                "AUTO_FREE_AGENT_TASK_TIMEOUT_SECONDS",
                os.getenv("AUTO_FREE_AGENT_TASK_TIMEOUT_SECONDS", "120"),
            ),
            sandbox_image=sandbox_image,
            task_workspace_root=task_workspace_root,
            vault_encryption_key=os.getenv("PERSONAL_VAULT_KEY", "").strip(),
            token_bucket_capacity=_positive_int(
                "LITELLM_BUCKET_CAPACITY",
                os.getenv("LITELLM_BUCKET_CAPACITY", "12000"),
            ),
            token_bucket_refill_per_second=_positive_int(
                "LITELLM_BUCKET_REFILL_PER_SECOND",
                os.getenv("LITELLM_BUCKET_REFILL_PER_SECOND", "100"),
            ),
            report_interval_seconds=_positive_int(
                "AUTO_FREE_AGENT_REPORT_INTERVAL_SECONDS",
                os.getenv("AUTO_FREE_AGENT_REPORT_INTERVAL_SECONDS", "604800"),
            ),
            model_backend=backend,
            ollama_base_url=ollama_url.rstrip("/"),
        )


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} must be set")
    return value


def _parse_user_ids(raw_ids: str) -> frozenset[int]:
    try:
        allowed_ids = frozenset(int(value.strip()) for value in raw_ids.split(","))
    except ValueError as exc:
        raise ConfigurationError(
            "TELEGRAM_ALLOWED_USER_IDS must be a comma-separated list of positive integers"
        ) from exc
    if not allowed_ids or any(user_id <= 0 for user_id in allowed_ids):
        raise ConfigurationError(
            "TELEGRAM_ALLOWED_USER_IDS must contain at least one positive integer"
        )
    return allowed_ids


def _parse_resources(raw_resources: str) -> tuple[ModelResource, ...]:
    try:
        entries = json.loads(raw_resources)
    except json.JSONDecodeError as exc:
        raise ConfigurationError("LITELLM_RESOURCES must be a JSON array") from exc

    if not isinstance(entries, list) or not entries:
        raise ConfigurationError("LITELLM_RESOURCES must contain at least one resource")

    resources: list[ModelResource] = []
    seen_sources: set[str] = set()
    seen_aliases: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigurationError("Each LITELLM_RESOURCES entry must be an object")
        source_id = entry.get("source")
        model_alias = entry.get("model")
        training_policy = entry.get("training_policy", "unknown")
        policy_verified = entry.get("policy_verified", False)
        terms_url = entry.get("terms_url")
        privacy_url = entry.get("privacy_url")
        provider_domain = entry.get("provider_domain")
        pricing_status = entry.get("pricing_status", "unknown")
        pricing_verified = entry.get("pricing_verified", False)
        policy_reviewer = entry.get("policy_reviewer")
        terms_reviewed_at = entry.get("terms_reviewed_at")
        privacy_reviewed_at = entry.get("privacy_reviewed_at")
        policy_evidence = entry.get("policy_evidence")
        if (
            not isinstance(source_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", source_id)
            or not isinstance(model_alias, str)
            or not model_alias.strip()
            or any(character.isspace() for character in model_alias)
            or not isinstance(training_policy, str)
            or training_policy not in {"unknown", "no_training", "training_allowed"}
            or not isinstance(policy_verified, bool)
            or (terms_url is not None and not isinstance(terms_url, str))
            or (privacy_url is not None and not isinstance(privacy_url, str))
            or (
                provider_domain is not None
                and (
                    not isinstance(provider_domain, str)
                    or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", provider_domain)
                )
            )
            or not isinstance(pricing_status, str)
            or pricing_status not in {"unknown", "verified_free", "paid"}
            or not isinstance(pricing_verified, bool)
            or (policy_reviewer is not None and not isinstance(policy_reviewer, str))
            or (terms_reviewed_at is not None and not isinstance(terms_reviewed_at, str))
            or (privacy_reviewed_at is not None and not isinstance(privacy_reviewed_at, str))
            or (policy_evidence is not None and not isinstance(policy_evidence, str))
        ):
            raise ConfigurationError(
                "Each resource requires a simple source ID and a non-empty LiteLLM model alias"
            )
        if policy_verified:
            _validate_model_policy_attestation(
                training_policy,
                terms_url,
                privacy_url,
                provider_domain,
                policy_reviewer,
                terms_reviewed_at,
                privacy_reviewed_at,
                policy_evidence,
            )
        model_alias = model_alias.strip()
        if source_id in seen_sources or model_alias in seen_aliases:
            raise ConfigurationError("LITELLM_RESOURCES source IDs and model aliases must be unique")
        seen_sources.add(source_id)
        seen_aliases.add(model_alias)
        resources.append(
            ModelResource(
                source_id=source_id,
                model_alias=model_alias,
                training_policy=training_policy,
                policy_verified=policy_verified,
                terms_url=terms_url,
                privacy_url=privacy_url,
                provider_domain=provider_domain,
                pricing_status=pricing_status,
                pricing_verified=pricing_verified,
                policy_reviewer=policy_reviewer,
                terms_reviewed_at=terms_reviewed_at,
                privacy_reviewed_at=privacy_reviewed_at,
                policy_evidence=policy_evidence,
            )
        )
    return tuple(resources)


def _positive_int(name: str, raw_value: str) -> int:
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")
    return value


def _validate_proxy_url(value: str) -> None:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ConfigurationError(
            "LITELLM_PROXY_URL must be an HTTP(S) base URL without credentials, query, or fragment"
        )
    if parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ConfigurationError(
            "LITELLM_PROXY_URL must use HTTPS except for a loopback development address"
        )


def _validate_loopback_url(value: str, setting_name: str) -> None:
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if (
        parts.scheme != "http"
        or parts.hostname not in {"localhost", "127.0.0.1", "::1"}
        or port == -1
        or (port is not None and not 1 <= port <= 65535)
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ConfigurationError(
            f"{setting_name} must be a loopback HTTP URL without credentials, query, or fragment"
        )


def _validate_model_policy_attestation(
    training_policy: str,
    terms_url: str | None,
    privacy_url: str | None,
    provider_domain: str | None,
    reviewer: str | None,
    terms_reviewed_at: str | None,
    privacy_reviewed_at: str | None,
    evidence: str | None,
) -> None:
    if (
        training_policy != "no_training"
        or not provider_domain
        or not reviewer
        or not reviewer.strip()
        or len(reviewer) > 128
        or evidence != "no_training_and_retention"
    ):
        raise ConfigurationError(
            "Verified providers require an exact domain, no-training policy, reviewer, and evidence attestation"
        )
    for policy_url in (terms_url, privacy_url):
        parts = urlsplit(policy_url or "")
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or not (
                parts.hostname.casefold() == provider_domain.casefold()
                or parts.hostname.casefold().endswith("." + provider_domain.casefold())
            )
        ):
            raise ConfigurationError(
                "Verified provider terms/privacy URLs must be HTTPS on the declared domain"
            )
    now = datetime.now(UTC)
    for raw_date in (terms_reviewed_at, privacy_reviewed_at):
        try:
            reviewed_at = datetime.fromisoformat(raw_date or "")
        except ValueError as exc:
            raise ConfigurationError(
                "Verified providers require recent timezone-aware terms/privacy review dates"
            ) from exc
        if reviewed_at.tzinfo is None:
            raise ConfigurationError(
                "Verified provider review dates must include a timezone"
            )
        reviewed_at = reviewed_at.astimezone(UTC)
        if (
            reviewed_at > now + timedelta(minutes=5)
            or reviewed_at < now - timedelta(days=365)
        ):
            raise ConfigurationError("Provider terms/privacy review dates must be within one year")
