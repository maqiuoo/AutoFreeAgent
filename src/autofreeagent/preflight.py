"""Local startup checks that never reveal configured secrets."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import httpx

from autofreeagent.config import ConfigurationError, ModelResource, Settings
from autofreeagent.credential_store import sys_platform_is_linux
from autofreeagent.data_policy import ProviderPolicy


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autofreeagent-admin preflight",
        description="Validate local bot configuration without displaying secrets.",
    )
    parser.add_argument(
        "--probe-proxy",
        action="store_true",
        help="send an authenticated GET /models request to the configured LiteLLM Proxy",
    )
    parser.add_argument(
        "--check-docker",
        action="store_true",
        help="check the local Docker daemon and configured sandbox image",
    )
    parser.add_argument(
        "--env-file",
        help="load this local dotenv file (for example a protected systemd bot.env)",
    )
    parser.add_argument(
        "--groq-env-file",
        help="load a local protected dotenv file containing optional Groq credentials",
    )
    parser.add_argument(
        "--probe-groq",
        action="store_true",
        help="send one harmless Groq connectivity prompt using GROQ_API_KEY",
    )
    parser.add_argument(
        "--probe-telegram-live",
        action="store_true",
        help="call Telegram getMe and optionally send a harmless message to TELEGRAM_TEST_CHAT_ID",
    )
    return parser


def run_preflight(
    *,
    probe_proxy: bool = False,
    check_docker: bool = False,
    probe_groq: bool = False,
    probe_telegram_live: bool = False,
    output: TextIO | None = None,
) -> int:
    if output is None:
        output = sys.stdout
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        print(f"BLOCKED Configuration: {exc}", file=output)
        print("No configured secret values were displayed.", file=output)
        return 1

    checks = [
        Check(
            "Configuration",
            "PASS",
            (
                f"required settings parsed; {len(settings.allowed_user_ids)} allowlisted user(s), "
                f"{len(settings.resources)} model resource(s); secret values withheld"
            ),
        ),
        _configured_secret_check("Telegram token", settings.telegram_bot_token),
        _writable_path_check("State database", settings.usage_db_path),
        _writable_path_check("Task workspace", settings.task_workspace_root),
    ]
    if settings.model_backend == "litellm":
        checks.append(
            _configured_secret_check("Proxy API key", settings.litellm_proxy_api_key)
        )
    else:
        checks.append(
            Check(
                "Model backend",
                "PASS",
                "local Ollama selected; no cloud Proxy/API key is configured",
            )
        )

    telegram_present = bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    allowlist_present = bool(os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip())
    groq_present = bool(os.getenv("GROQ_API_KEY", "").strip())
    checks.append(
        Check(
            "Secret presence",
            "PASS",
            (
                f"Telegram token={'present' if telegram_present else 'missing'}; "
                f"Telegram allowlist={'present' if allowlist_present else 'missing'}; "
                f"Groq key={'present' if groq_present else 'missing'}; values withheld"
            ),
        )
    )
    if groq_present:
        checks.append(
            Check(
                "Groq audit",
                "INFO",
                "Groq key is present, but no key-backed routing is enabled by presence alone",
            )
        )

    eligible = [
        resource
        for resource in settings.resources
        if _resource_policy(resource).eligible
    ]
    if eligible:
        checks.append(
            Check(
                "Model policy",
                "PASS",
                f"{len(eligible)} resource(s) have a current reviewed no-training policy",
            )
        )
    else:
        checks.append(
            Check(
                "Model policy",
                "BLOCKED",
                "no resource has a current reviewed no-training policy; model requests will be denied",
            )
        )

    if settings.model_backend == "ollama":
        checks.append(
            Check(
                "Model pricing",
                "INFO",
                "local inference has no cloud model API usage charge; hardware and electricity may cost",
            )
        )
    elif any(
        not resource.pricing_verified or resource.pricing_status != "verified_free"
        for resource in eligible
    ):
        checks.append(
            Check(
                "Model pricing",
                "INFO",
                "unverified or paid pricing requires one-use approval before model use",
            )
        )
    else:
        checks.append(
            Check("Model pricing", "PASS", "eligible resources are attested as verified free")
        )

    if probe_groq:
        groq_ok, detail = asyncio.run(probe_groq_api())
        checks.append(Check("Groq API", "PASS" if groq_ok else "BLOCKED", detail))

    if probe_telegram_live:
        telegram_ok, detail = asyncio.run(probe_telegram_live_api())
        checks.append(Check("Telegram live", "PASS" if telegram_ok else "BLOCKED", detail))

    if settings.model_backend == "ollama":
        ollama_ok, detail = asyncio.run(probe_ollama(settings))
        checks.append(Check("Local Ollama", "PASS" if ollama_ok else "BLOCKED", detail))
    elif probe_proxy:
        proxy_ok, detail = asyncio.run(probe_proxy_models(settings))
        checks.append(Check("LiteLLM Proxy", "PASS" if proxy_ok else "BLOCKED", detail))
    else:
        checks.append(
            Check(
                "LiteLLM Proxy",
                "INFO",
                "not contacted; use --probe-proxy to test authenticated GET /models",
            )
        )

    if check_docker:
        docker_ok, detail = _check_docker(settings.sandbox_image)
        checks.append(Check("Docker sandbox", "PASS" if docker_ok else "BLOCKED", detail))
    elif shutil.which("docker") is None:
        checks.append(
            Check(
                "Docker sandbox",
                "WARNING",
                "Docker CLI not found; task execution will fail closed until Docker and the image are available",
            )
        )
    else:
        checks.append(
            Check(
                "Docker sandbox",
                "INFO",
                "not checked; use --check-docker to inspect the local daemon and image",
            )
        )

    if sys_platform_is_linux() and shutil.which("secret-tool") is None:
        checks.append(
            Check(
                "Linux credential store",
                "WARNING",
                "secret-tool not found; L3 credential enrollment/use will fail closed",
            )
        )
    elif os.name == "nt":
        checks.append(
            Check(
                "Credential store",
                "INFO",
                "Windows current-user DPAPI is selected; credentials are not tested by preflight",
            )
        )

    print("AutoFreeAgent local preflight", file=output)
    for check in checks:
        print(f"{check.status} {check.name}: {check.detail}", file=output)
    print("Telegram authentication/polling is not tested by this command.", file=output)
    return 1 if any(check.status == "BLOCKED" for check in checks) else 0


async def probe_proxy_models(
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> tuple[bool, str]:
    endpoint = f"{settings.litellm_proxy_url}/models"
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=10.0) as http_client:
                response = await http_client.get(
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {settings.litellm_proxy_api_key}"
                    },
                )
        else:
            response = await client.get(
                endpoint,
                headers={
                    "Authorization": f"Bearer {settings.litellm_proxy_api_key}"
                },
            )
    except httpx.HTTPError:
        return False, "request failed; check the proxy process and configured URL"
    if response.status_code != 200:
        return False, f"proxy returned HTTP {response.status_code}; response body withheld"
    try:
        payload = response.json()
    except ValueError:
        return False, "proxy returned invalid JSON; response body withheld"
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return False, "proxy response was not an OpenAI-compatible model list"
    model_ids = {
        item.get("id")
        for item in payload["data"]
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    missing = sorted(
        resource.model_alias
        for resource in settings.resources
        if resource.model_alias not in model_ids
    )
    if missing:
        return False, (
            f"proxy model list is missing {len(missing)} configured alias(es)"
        )
    return True, f"authenticated model-list request succeeded ({len(payload['data'])} entries)"


async def probe_groq_api(
    client: httpx.AsyncClient | None = None,
) -> tuple[bool, str]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return False, "Groq key is missing; no live request was sent"
    model = os.getenv("GROQ_MODEL", "gpt-oss-20b").strip()
    if not model or any(character.isspace() for character in model):
        return False, "GROQ_MODEL is invalid; no live request was sent"
    endpoint = "https://api.groq.com/openai/v1/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": "Reply with exactly: Groq connectivity test succeeded.",
            }
        ],
        "max_tokens": 16,
        "temperature": 0,
    }
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as http_client:
                response = await http_client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=payload,
                )
        else:
            response = await client.post(
                endpoint,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
    except httpx.HTTPError:
        return False, "Groq request failed at transport; no response body or key was exposed"
    if response.status_code != 200:
        return False, f"Groq returned HTTP {response.status_code}; response body withheld"
    try:
        result = response.json()
        content = result["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return False, "Groq returned an unsupported response; response body withheld"
    if not isinstance(content, str) or not content.strip():
        return False, "Groq returned an empty response"
    return True, "Groq API returned a successful harmless connectivity response"


async def probe_telegram_live_api(
    client: httpx.AsyncClient | None = None,
) -> tuple[bool, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False, "Telegram bot token is missing; no live request was sent"
    chat_id = os.getenv("TELEGRAM_TEST_CHAT_ID", "").strip()
    base = f"https://api.telegram.org/bot{token}"
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as http_client:
                get_me = await http_client.get(f"{base}/getMe")
                if get_me.status_code != 200:
                    return False, f"Telegram getMe returned HTTP {get_me.status_code}; response withheld"
                try:
                    get_me_payload = get_me.json()
                except ValueError:
                    return False, "Telegram getMe returned invalid JSON; response withheld"
                if not isinstance(get_me_payload, dict) or get_me_payload.get("ok") is not True:
                    return False, "Telegram getMe returned a non-success result"
                if chat_id:
                    sent = await http_client.post(
                        f"{base}/sendMessage",
                        json={
                            "chat_id": chat_id,
                            "text": "Telegram connectivity test succeeded.",
                        },
                    )
                    if sent.status_code != 200:
                        return False, f"Telegram sendMessage returned HTTP {sent.status_code}; response withheld"
                    try:
                        sent_payload = sent.json()
                    except ValueError:
                        return False, "Telegram sendMessage returned invalid JSON; response withheld"
                    if not isinstance(sent_payload, dict) or sent_payload.get("ok") is not True:
                        return False, "Telegram sendMessage returned a non-success result"
                    return True, "Telegram getMe succeeded and a harmless test message was sent"
        else:
            get_me = await client.get(f"{base}/getMe")
            if get_me.status_code != 200:
                return False, f"Telegram getMe returned HTTP {get_me.status_code}; response withheld"
            try:
                get_me_payload = get_me.json()
            except ValueError:
                return False, "Telegram getMe returned invalid JSON; response withheld"
            if not isinstance(get_me_payload, dict) or get_me_payload.get("ok") is not True:
                return False, "Telegram getMe returned a non-success result"
            if chat_id:
                sent = await client.post(
                    f"{base}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": "Telegram connectivity test succeeded.",
                    },
                )
                if sent.status_code != 200:
                    return False, f"Telegram sendMessage returned HTTP {sent.status_code}; response withheld"
                try:
                    sent_payload = sent.json()
                except ValueError:
                    return False, "Telegram sendMessage returned invalid JSON; response withheld"
                if not isinstance(sent_payload, dict) or sent_payload.get("ok") is not True:
                    return False, "Telegram sendMessage returned a non-success result"
                return True, "Telegram getMe succeeded and a harmless test message was sent"
    except httpx.HTTPError:
        return False, "Telegram request failed at transport; no token or response body was exposed"
    return True, "Telegram getMe succeeded; no test message sent because TELEGRAM_TEST_CHAT_ID was not set"


def _writable_path_check(label: str, raw_path: str) -> Check:
    if raw_path == ":memory:":
        return Check(label, "PASS", "using in-memory SQLite")
    path = Path(raw_path)
    directory = path.parent if label == "State database" else path
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=directory):
            pass
    except (OSError, ValueError):
        return Check(label, "BLOCKED", "configured local path is not writable")
    return Check(label, "PASS", "configured local path is writable")


def _resource_policy(resource: ModelResource) -> ProviderPolicy:
    return ProviderPolicy(
        provider_id=resource.source_id,
        domain=resource.provider_domain or "",
        training_policy=resource.training_policy,
        verified=resource.policy_verified,
        terms_url=resource.terms_url,
        privacy_url=resource.privacy_url,
        pricing_status=resource.pricing_status,
        pricing_verified=resource.pricing_verified,
        policy_reviewer=resource.policy_reviewer,
        terms_reviewed_at=resource.terms_reviewed_at,
        privacy_reviewed_at=resource.privacy_reviewed_at,
        policy_evidence=resource.policy_evidence,
        local=resource.local,
    )


async def probe_ollama(
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> tuple[bool, str]:
    from urllib.parse import urlsplit

    parts = urlsplit(settings.ollama_base_url)
    endpoint = f"http://{parts.netloc}/api/tags"
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as http_client:
                response = await http_client.get(endpoint)
        else:
            response = await client.get(endpoint, follow_redirects=False)
    except httpx.HTTPError:
        return (
            False,
            "Ollama is not responding on loopback; install/start Ollama and pull the configured model",
        )
    if response.status_code != 200:
        return False, f"Ollama returned HTTP {response.status_code}; response body withheld"
    try:
        payload = response.json()
    except ValueError:
        return False, "Ollama returned invalid model-list JSON; response body withheld"
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return False, "Ollama model-list response had an unsupported shape"
    installed = {
        item.get("name")
        for item in models
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    if settings.resources[0].model_alias not in installed:
        return (
            False,
            "configured local model is not installed; run `ollama pull <OLLAMA_MODEL>`",
        )
    return True, "local Ollama responds and the configured model is installed"


def _configured_secret_check(name: str, value: str) -> Check:
    lowered = value.casefold()
    if any(marker in lowered for marker in ("replace-with", "change-me", "your-token")):
        return Check(
            name,
            "BLOCKED",
            "sample placeholder is still configured; replace it in the local env file",
        )
    return Check(name, "PASS", "configured; value withheld")


def _check_docker(image: str) -> tuple[bool, str]:
    docker = shutil.which("docker")
    if docker is None:
        return False, "Docker CLI is not installed; no host execution fallback is available"
    try:
        result = subprocess.run(
            [docker, "image", "inspect", image, "--format", "{{.Id}}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "Docker daemon could not be queried"
    if result.returncode != 0 or not result.stdout.strip():
        return False, "Docker daemon or configured sandbox image is unavailable"
    return True, "Docker daemon and configured sandbox image are available"


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    args = build_parser().parse_args()
    if args.groq_env_file:
        env_file = Path(args.groq_env_file)
        if not env_file.is_file():
            print("BLOCKED Groq environment file: configured file was not found", file=sys.stdout)
            raise SystemExit(2)
        load_dotenv(env_file, override=True)
    if args.env_file:
        env_file = Path(args.env_file)
        if not env_file.is_file():
            print("BLOCKED Environment file: configured file was not found", file=sys.stdout)
            raise SystemExit(2)
        load_dotenv(env_file, override=True)
    raise SystemExit(
        run_preflight(
            probe_proxy=args.probe_proxy,
            check_docker=args.check_docker,
            probe_groq=args.probe_groq,
            probe_telegram_live=args.probe_telegram_live,
        )
    )


if __name__ == "__main__":
    main()
