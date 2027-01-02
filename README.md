# AutoFreeAgent

**A local-first, allowlisted Telegram agent with policy-gated model routing, a bounded Docker sandbox, and an encrypted credential vault.**

![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.14-3776AB?logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?logo=telegram&logoColor=white)
![Ollama](https://img.shields.io/badge/Ollama-local%20inference-black)
![Tests](https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white)
![Status](https://img.shields.io/badge/status-active%20development-blue)

## Overview

AutoFreeAgent is a personal AI agent you talk to through Telegram, designed
around one principle: **fail closed**. Only explicitly allowlisted users in
private chats can reach the bot. Inference runs on a local
[Ollama](https://ollama.com) model by default — no cloud API key required —
and optional cloud routing through a self-hosted
[LiteLLM](https://github.com/BerriAI/litellm) proxy is gated by a data-policy
engine that refuses to send prompts to any provider whose no-training terms,
privacy page, and pricing have not been explicitly verified by the operator.

Around that core sits a set of bounded, approval-gated capabilities: typed
workspace tasks executed in a network-isolated Docker sandbox, a versioned
skills/research ledger with citations, an encrypted vault for personal fields
and credentials, asyncio scheduling with per-resource rate limiting, and an
API-candidate catalog that never creates accounts or harvests keys on your
behalf.

## Features

- **Allowlisted Telegram interface** — private-chat-only access for configured
  numeric user IDs; ordinary questions, `/ask_sensitive` for higher-sensitivity
  requests, structured `/task` plans, pending-approval review, skills
  browsing, feedback, undo, and a local weekly aggregate report.
- **Sensitivity classification & approvals** — requests are classified
  (L0–L3); L2 content requires an expiring, requester-bound, one-use approval,
  and L3 credential-classified content is blocked from model context entirely.
- **Policy-gated model routing** — only verified no-training providers with
  HTTPS terms/privacy evidence can receive prompts; unknown or paid pricing
  requires explicit approval naming the risk. Local Ollama is the default path
  and cloud-tagged models are rejected.
- **Bounded Docker sandbox** — typed workspace operations only
  (`list_files`, `read_text`, `write_text`, `overwrite_text`, `delete_file`,
  `search_text`, constrained `ffmpeg_extract_audio`), executed with no
  network, a read-only root filesystem, a task-only writable mount, non-root
  UID, dropped capabilities, and CPU/memory/PID/time/step limits. No Docker
  means a hard failure — there is no host-execution fallback, and arbitrary
  shell or model-authored code is deliberately not exposed.
- **Skills & research ledger** — pluggable search adapters over a bounded
  local corpus plus saved skill history; results keep per-source citations,
  research is stored as append-only skill versions with query hashes, reuse
  history, feedback, approval-gated optimization proposals, and `/undo`.
- **Encrypted vault** — ordinary fields encrypted with Fernet
  (`PERSONAL_VAULT_KEY`); L3 credentials use Windows DPAPI or Linux Secret
  Service with no plaintext fallback. Values are substituted only in memory
  for an approved adapter call, and adapter output is redacted.
- **Scheduling & resource control** — configurable task concurrency (default
  3), per-task workspaces, cancellation, a GUI-task mutual-exclusion lock,
  per-resource async token buckets, circuit breaking for model resources, and
  research deduplication. Task plans and result bodies are never persisted;
  interrupted tasks are marked cancelled on restart, never resumed.
- **API-candidate catalog & free-tier discovery** — candidates require HTTPS
  endpoints, same-provider policy references, a recent reviewer attestation,
  and one-use approval before manual setup. `discover-free` lists zero-priced
  entries from OpenRouter's public directory as *unverified, unroutable*
  candidates — discovery is never treated as verification.
- **Operator tooling** — `preflight` readiness checks that report only secret
  presence, optional live probes (Groq connectivity, Telegram `getMe`) that
  never run in CI, a Groq service-audit ledger, systemd units with account
  isolation, and aggregate-only weekly reports stored in SQLite.

## Tech Stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.11–3.14 |
| Chat interface | `python-telegram-bot` (long polling) |
| Local inference | Ollama (OpenAI-compatible loopback API) |
| Optional cloud routing | Self-hosted LiteLLM Proxy |
| HTTP | `httpx` |
| Crypto | `cryptography` (Fernet), Windows DPAPI / Linux Secret Service |
| State | SQLite (local, gitignored) |
| Sandbox | Docker (locally built image, no network) |
| Tests / CI | `pytest`, `pytest-asyncio`, GitHub Actions |

## Architecture

```text
Telegram (allowlisted private chats)
        │
        ▼
┌────────────────────┐   classification    ┌─────────────────────┐
│  Bot & approvals   │ ──────────────────▶ │  Policy router      │
│  (bot.py,          │   L0–L3 + one-use   │  (data_policy.py,   │
│   approvals.py)    │   approvals         │   classification.py)│
└─────────┬──────────┘                     └──────────┬──────────┘
          │ typed task plans                          │ verified routes only
          ▼                                           ▼
┌────────────────────┐                     ┌─────────────────────┐
│  Scheduler         │                     │  Ollama (local)     │
│  (scheduler.py,    │                     │  or LiteLLM Proxy   │
│   resource_pool.py)│                     │  (optional cloud)   │
└─────────┬──────────┘                     └─────────────────────┘
          ▼
┌────────────────────┐   ┌──────────────────┐   ┌────────────────────┐
│  Docker sandbox    │   │  Skills/research │   │  Encrypted vault   │
│  (sandbox.py)      │   │  ledger          │   │  (vault.py)        │
└────────────────────┘   └──────────────────┘   └────────────────────┘
          └────────────── SQLite local state ──────────────┘
```

## Getting Started

```bash
git clone https://github.com/maqiuoo/AutoFreeAgent.git
cd AutoFreeAgent

python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"

cp .env.example .env        # then edit the two required values below
chmod 600 .env
ollama pull gemma3:1b       # any locally installed non-cloud model

python -m autofreeagent.admin preflight
python -m autofreeagent
```

On Windows, use `py -3.11 -m venv .venv` and `.\.venv\Scripts\Activate.ps1`;
the repository documentation contains the full Windows/Linux walkthrough,
including optional LiteLLM cloud mode and systemd deployment.

### Configuration

Only two values are required for the default local-inference setup:

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token issued by BotFather |
| `TELEGRAM_ALLOWED_USER_IDS` | Numeric Telegram user IDs allowed to use the bot |

Optional groups (see `.env.example`):
`MODEL_BACKEND` / `OLLAMA_BASE_URL` / `OLLAMA_MODEL` for inference;
`LITELLM_*` for optional cloud routing; `PERSONAL_VAULT_KEY` for the
encrypted vault; `AUTO_FREE_AGENT_*` for sandbox image, task root,
concurrency, step/time limits, report interval, and the SQLite state path.
Upstream provider keys belong only in a separate untracked `proxy.env` when
running your own LiteLLM proxy — never in `.env` or the repository.

For sandbox tasks, build the local image once Docker is available:

```bash
docker build -f sandbox/Dockerfile -t autofreeagent-sandbox:local .
```

## Project Structure

```text
.
├── src/autofreeagent/
│   ├── bot.py               # Telegram interface & commands
│   ├── classification.py    # L0–L3 sensitivity classification
│   ├── data_policy.py       # Provider policy verification & routing rules
│   ├── approvals.py         # Expiring one-use approval gates
│   ├── model_client.py      # Ollama / LiteLLM model access
│   ├── provider_discovery.py# Free-tier candidate discovery (unverified)
│   ├── scheduler.py         # Task scheduling, cancellation, dedup
│   ├── resource_pool.py     # Token buckets & circuit breaking
│   ├── sandbox.py           # Bounded Docker workspace operations
│   ├── skills.py            # Versioned skills ledger
│   ├── research.py          # Cited research over local corpus
│   ├── vault.py             # Fernet + DPAPI/Secret Service vault
│   ├── api_catalog.py       # API-candidate catalog & attestations
│   ├── service_audit.py     # Groq service-audit ledger
│   ├── reports.py           # Aggregate-only weekly reports
│   ├── preflight.py         # Operator readiness checks
│   └── admin.py             # Admin CLI (preflight, discover-free, …)
├── tests/                   # 18 pytest modules (mocked model/Telegram)
├── sandbox/Dockerfile       # Sandbox worker image
├── deploy/systemd/          # Hardened systemd units (LiteLLM mode)
├── ARCHITECTURE.md
├── SECURITY.md
└── CONTRIBUTING.md
```

## Testing

```bash
python -m pytest -q
python -m compileall -q src tests
python -m autofreeagent.admin preflight
```

Tests mock model calls and never contact Telegram or a real provider; live
probes are explicit operator actions and are excluded from CI.

## Status & Roadmap

Implemented and tested: the Telegram core, classification/approval gates,
local Ollama routing with optional LiteLLM cloud mode, the Docker sandbox,
skills/research ledger, encrypted vault, scheduling, API catalog, service
audit, and weekly reports.

Known boundaries, by design: no arbitrary shell or model-authored code
execution; no automatic account creation, CAPTCHA handling, or key
harvesting; the opt-in HTTP JSON search adapter is not wired into the bot;
no external credential adapter is enabled by default; a live bot still
requires operator setup (BotFather token, allowlist, local Ollama model).

Next steps under consideration: additional reviewed search/credential
adapters behind the same approval gates, and broader live-deployment
hardening.

## Contributing

See `CONTRIBUTING.md` and `SECURITY.md`. Never
commit secrets, paste them into chat, or pass them as command-line arguments.

## License

No license has been granted yet; all rights reserved.
