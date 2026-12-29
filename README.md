# AutoFreeAgent — local-first Telegram agent core

The project keeps the Stage 0/1 Telegram allowlist and LiteLLM Proxy routing, and adds bounded local task operations, a versioned skills/research ledger, an encrypted local vault, approval gates, asyncio scheduling, and an offline API-candidate catalog. Components are separated so future contributors can add adapters without giving model output unrestricted host access.

## What works now

- **Telegram:** private-chat-only allowlisted users can ask ordinary L0/L1 questions, use `/ask_sensitive` for L2 requests, submit structured `/task` plans, list/approve pending actions, browse skills, give feedback, undo skill versions, and request a local weekly aggregate report.
- **Model policy:** only explicitly verified no-training providers with HTTPS terms/privacy pages can receive prompts. Unknown or non-compliant data policies are excluded. Unknown/paid pricing requires an expiring, requester-bound, one-use approval; L2 plus potentially paid services requires one approval that names both risks. L3 credential-classified requests are blocked from model context.
- **Stage 2 sandbox core:** only typed workspace operations (`list_files`, `read_text`, `write_text`, `overwrite_text`, `delete_file`, local `search_text`, and constrained `ffmpeg_extract_audio`) are implemented. They run in a locally built Docker image with no network, read-only root, a task-only writable mount, non-root UID, dropped capabilities, and CPU/memory/PID/time/step limits. Missing Docker is a hard failure; there is no host-execution fallback. Overwrite/delete need explicit approval. Arbitrary shell or model-authored code is deliberately not exposed.
- **Stage 3:** pluggable search adapters combine a bounded local text corpus with saved skill history; results retain per-source citations and adapter failures. Research is recorded as append-only skill versions with source references, query hashes, reuse history, 👍/👎 feedback, approval-gated optimization proposals, and `/undo`. A saved query is reused unless explicitly refreshed. An opt-in `HttpJsonSearchAdapter` supports a reviewed HTTPS JSON endpoint, but it is not wired into the bot or CLI. Direct use requires a current no-training policy, verified-free pricing, public-classified query, and a one-use approval for each send; redirects are disabled and response bodies are bounded.
- **Stage 4:** ordinary vault fields use Fernet and require `PERSONAL_VAULT_KEY`. L3 credentials use Windows current-user DPAPI or Linux Secret Service; absent platform services fail explicitly, with no plaintext/Fernet fallback. Fields are fetched only when referenced by `{{vault:field.name}}` in an approved tool invocation. L2 plus external-send confirmation is bound to the exact argument-template hash and domain. L3 values are substituted only in memory for the adapter call; returned adapter output/errors are redacted. No external credential adapter is enabled by default.
- **Stage 5:** task concurrency defaults to 3 and is configurable; tasks have separate workspaces, bounded steps/time, cancellation, a GUI-task mutual exclusion lock, per-resource async token buckets, and research deduplication backed by saved research references. Task status/owner/step counts persist. Task plans and result bodies are intentionally not stored; on restart queued/running/approval-waiting tasks are marked cancelled and never resumed. Completed result bodies are memory-only.
- **Stage 6 local core:** API candidates require HTTPS endpoints, same-provider terms/privacy references, a recent explicit reviewer attestation, and one-use approval before manual setup; unknown policy is excluded. Key-required candidates move to manual registration; no account creation, CAPTCHA handling, external discovery, or real API calls are performed. Aggregate-only weekly reports are generated locally on the configured interval while the bot runs and stored in SQLite; `/weekly_report` generates a current local snapshot. Reports are not sent automatically.

**This is not yet a complete end-to-end deployment of every original-plan capability.** The checkout contains no original plan document beyond the forwarded stage checklist; there are no configured services or credentials, and this host has no Docker/ffmpeg executable. Docker runner isolation and worker behavior have mock/unit coverage, but actual container startup, ffmpeg media conversion, and Telegram/LiteLLM integration could not be exercised here. Live web research/API discovery, browser/GUI automation, arbitrary shell commands, a working external credential egress adapter, automatic Telegram report delivery, and any post-Stage-6 features remain unimplemented. This local-first implementation intentionally fails closed instead of substituting unsafe host behavior.

## Windows and Linux setup

Use Python 3.11–3.14 and Docker with Linux containers enabled (Docker Desktop on Windows, Docker Engine on Linux). The test suite and CLI do not need Docker, Telegram credentials, or provider credentials. From the repository root:

**Windows PowerShell**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
docker build -f sandbox/Dockerfile -t autofreeagent-sandbox:local .
```

**Linux (bash)**

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
docker build -f sandbox/Dockerfile -t autofreeagent-sandbox:local .
```

Run the same offline smoke checks on either platform:

```text
python -m pytest -q
python -m compileall -q src tests
python -m autofreeagent.admin --help
python -m autofreeagent.admin weekly-report
```

The weekly report command creates/uses the local SQLite state file and verifies that the local report path starts without external services. Docker-backed tasks require the built image and a running Docker daemon; if either is missing, the task returns an explicit error and never runs on the host. The Docker worker runs as the invoking UID/GID on Linux so its task workspace remains writable; it remains a fixed non-root UID on Windows.

Replace placeholders in `.env` only with locally configured values; the checked-in sample is intentionally unapproved and will not route prompts. A `policy_verified: true` model resource must include its actual provider host, HTTPS terms/privacy URLs on that host, `training_policy: "no_training"`, reviewer, recent timezone-aware terms/privacy review dates (within one year), and `policy_evidence: "no_training_and_retention"`. These attestations are manual and do not replace legal review. Set `LITELLM_MASTER_KEY` and `LITELLM_PROXY_API_KEY` to the same locally generated proxy key. Upstream provider keys are read by the separate LiteLLM Proxy process, not by the bot.

Run LiteLLM Proxy in one terminal and the bot in another:

```powershell
python -m pip install "litellm[proxy]" "python-dotenv[cli]"
python -m dotenv run -- litellm --config litellm_config.example.yaml --port 4000
```

```powershell
.\.venv\Scripts\Activate.ps1
python -m autofreeagent
```

If PowerShell script activation is restricted, use `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"` and `.\.venv\Scripts\python.exe -m autofreeagent`, or `.venv\Scripts\activate.bat` from Command Prompt. On Linux, use the activated venv's `python -m autofreeagent`. Use HTTPS for a remote Proxy; HTTP is accepted only for loopback development.

To configure encrypted L0-L2 vault fields, generate a Fernet key locally with Python and provide it through a protected environment/secret manager as `PERSONAL_VAULT_KEY`; do not commit it or put it in a command argument. L3 credentials use Windows current-user DPAPI on Windows or Linux Secret Service (`secret-tool`) on Linux. On Linux, install the distribution's `libsecret` command-line tools and ensure a Secret Service keyring/DBus session is available to the running bot; without it, credential enrollment/use fails explicitly with no plaintext fallback. Credential references in SQLite are not portable across OS credential stores; re-enter credentials after migration to another platform.

## Telegram commands

All commands require a configured allowlisted user and a private chat. Sensitive command arguments are kept in process memory only while a confirmation is pending; approval records contain action/owner metadata, not request text.

| Command | Purpose |
|---|---|
| `/ask_internal <text>` | Explicitly route L1 internal content; detected L2 still needs confirmation. |
| `/ask_sensitive <text>` | Route L2 only after `/approve yes <request-id>`. |
| `/task {"steps":[...]}` | Submit up to `AUTO_FREE_AGENT_MAX_STEPS` typed workspace operations. |
| `/task_status <task-id>` / `/task_result <task-id> [step-index]` | Inspect only your own tasks and completed results. |
| `/task_cancel <task-id>` | Cancel your running task. |
| `/pending` / `/approve yes <id>` / `/approve no <id>` | Review, approve, or deny your expiring one-use requests. Read the full action summary before confirming. |
| `/skills` / `/skill_add <name> <text>` | List or add a versioned local skill. |
| `/skill_feedback <name> <version> +|-` | Record explicit feedback. |
| `/undo <name> <current-version>` | Append a new version restored from the preceding version. |
| `/api_candidates` / `/api_candidate_approve <id> [approval-id]` | Review local candidates; API key registration remains manual. |
| `/weekly_report` | Generate and display a persisted local aggregate snapshot; scheduled reports are not sent to Telegram. |

### Task plan example

```text
/task {"steps":[{"operation":"list_files"},{"operation":"search_text","query":"meeting"}]}
```

Use only files already placed inside the task-specific workspace. `write_text` creates a new file; `overwrite_text` and `delete_file` create approval requests. `ffmpeg_extract_audio` accepts common video inputs and a new `.mp3` output only. `search_text` searches local workspace files; it is not web search.

## Local administration

The `autofreeagent-admin` command (or `python -m autofreeagent.admin`) manages local artifacts without network access:

```powershell
python -m autofreeagent.admin approvals
python -m autofreeagent.admin decide <request-id> approve
python -m autofreeagent.admin candidate-import .\candidate-review.json
python -m autofreeagent.admin candidate-list
python -m autofreeagent.admin skill-research research-notes "query" .\summary.txt .\sources.json
python -m autofreeagent.admin skill-research-local research-notes "topic terms" --corpus .\data\research
python -m autofreeagent.admin skill-undo research-notes 3
python -m autofreeagent.admin vault-put health.note L2
python -m autofreeagent.admin vault-put-key provider.example
python -m autofreeagent.admin vault-read health.note
python -m autofreeagent.admin weekly-report
python -m autofreeagent.admin weekly-report-latest
```

Vault values are prompted with echo disabled, not accepted as command arguments. An L3 key must have a separate pending approval before entry and is stored in the platform credential service (Windows DPAPI or Linux Secret Service); reads show only non-L3 values in the local terminal and L2 reads require a fresh approval. Candidate import JSON is treated as untrusted metadata; no URL is fetched. Example source JSON:

`skill-research-local` searches each `--corpus` directory plus the saved skill history; repeat `--corpus` for independent local sources. It records source locators/citations and a normalized query hash, not the query text. Repeated queries reuse the previous skill version; pass `--refresh` to add a new version while retaining history. Stage only material intended for the local skills library.

Candidate `policy_verified: true` imports require `policy_reviewer`, `terms_reviewed_at`, and `privacy_reviewed_at` ISO timestamps no more than one year old, plus the fixed `policy_evidence: "no_training_and_retention"` attestation. The URLs are syntax/domain checked, not fetched. `/api_candidate_approve` or `candidate-approve` creates a one-use approval bound to the exact candidate policy metadata; review `/pending` or the admin approval list before confirming. This authorizes manual setup only, not registration or paid model use.

```json
[
  {
    "candidate_id": "sample-provider",
    "name": "Sample provider",
    "endpoint": "https://api.example.test/v1",
    "terms_url": "https://example.test/terms",
    "privacy_url": "https://example.test/privacy",
    "training_policy": "unknown",
    "policy_verified": false,
    "requires_api_key": true,
    "declared_free": false
  }
]
```

## Tests and contributor notes

```powershell
python -m pytest
python -m compileall -q src tests
git diff --check
```

Tests use mocks/local temporary SQLite and do not call Telegram, LiteLLM, provider, or candidate URLs. On Windows, the DPAPI test uses a throwaway test-only string and the OS current-user API; it does not store a real credential. See [CONTRIBUTING.md](CONTRIBUTING.md) for module boundaries and extension rules, and [SECURITY.md](SECURITY.md) for threat boundaries. The Docker image uses a moving upstream base tag; production deployments should pin and scan a trusted digest before building.
