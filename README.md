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

**This is a runnable single-user application after local setup, not a fully hosted autonomous-agent deployment.** Its Telegram poller, LiteLLM client, policy router and task/safety core are wired together. A local mock end-to-end test exercises configuration through resource routing and usage accounting. Live Telegram/provider traffic, Docker task execution and ffmpeg media conversion still require the operator's own credentials/services and host; no real service credentials are included. Live web/API discovery, browser/GUI automation, arbitrary shell commands, a configured external credential adapter, automatic Telegram report delivery, and post-Stage-6 features remain unimplemented. The app fails closed instead of substituting unsafe host behavior.

## Windows and Linux setup

Use Python 3.11–3.14. Docker with Linux containers enabled is optional for bot chat and required only for sandbox tasks (Docker Desktop on Windows, Docker Engine on Linux). The test suite and CLI do not need Docker or real credentials. From the repository root:

**Windows PowerShell**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
Copy-Item proxy.env.example proxy.env
```

**Linux (bash)**

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
cp proxy.env.example proxy.env
chmod 600 .env proxy.env
```

For sandbox operations only, build the local image after Docker is installed:

```text
docker build -f sandbox/Dockerfile -t autofreeagent-sandbox:local .
```

Edit `.env` and `proxy.env` locally in a trusted editor. Put the Telegram token, numeric allowlist, proxy URL/key and reviewed resource policy metadata in `.env`; put `LITELLM_MASTER_KEY` and upstream provider keys only in `proxy.env`. The proxy master key and bot proxy API key must match. Never paste secrets into chat, pass them as command-line arguments, commit either local env file, or add credentials to CI. On Windows, keep the files in an account-protected NTFS folder. On Linux, retain mode `0600`. The sample resource entries are deliberately unverified and block model calls; configure a provider you chose, review its current terms/privacy/pricing yourself, and set its LiteLLM model alias and fresh policy attestation in `.env` before relying on model responses. Do not mark policy or pricing verified based only on the example.

Each `LITELLM_RESOURCES` model value must match a `model_name` in the LiteLLM YAML. If you have one configured model, remove the unused second resource from the JSON array. For each provider, only attest `policy_verified: true` and `training_policy: "no_training"` after your own current terms/privacy review; include same-provider HTTPS terms and privacy URLs, your reviewer label, timezone-aware review dates no older than a year, and `policy_evidence: "no_training_and_retention"`. To enable zero-cost routing, also verify the actual pricing and then set `pricing_status: "verified_free"` and `pricing_verified: true`; otherwise runtime requires per-use approval. The sample uses fake `.example` hosts and unknown policies and is not production-ready.

Run the same offline smoke checks on either platform:

```text
python -m pytest -q
python -m compileall -q src tests
python -m autofreeagent.admin --help
python -m autofreeagent.admin weekly-report
python -m autofreeagent.admin preflight
```

The weekly report command creates/uses the local SQLite state file. `preflight` validates required environment fields, policy readiness and local writable paths without printing secrets or contacting Telegram/provider services. It exits nonzero when configuration is invalid or all models are policy-blocked. After starting the local proxy, `preflight --probe-proxy` optionally makes an authenticated `GET /models` request to the configured proxy only; it does not request a completion. `preflight --check-docker` checks the local Docker daemon and image. Docker-backed tasks require the built image and a running Docker daemon; if either is missing, the task returns an explicit error and never runs on the host. The Docker worker runs as the invoking UID/GID on Linux so its task workspace remains writable; it remains a fixed non-root UID on Windows.

Generate a random local proxy key without putting it into shell history, for example `python -c "import secrets; print(secrets.token_urlsafe(48))"`, then place it locally in both env files. A `policy_verified: true` model resource must include its actual provider host, HTTPS terms/privacy URLs on that host, `training_policy: "no_training"`, reviewer, recent timezone-aware terms/privacy review dates (within one year), and `policy_evidence: "no_training_and_retention"`. Set `pricing_verified` only after independently checking the provider's actual pricing. These are operator attestations, not automatic legal verification. Upstream API keys belong only in `proxy.env` for the separate LiteLLM Proxy process.

Install LiteLLM in a separate environment so its dependencies and upstream keys stay separate from the bot:

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv-proxy
.\.venv-proxy\Scripts\python.exe -m pip install "litellm[proxy]" "python-dotenv[cli]"
.\.venv-proxy\Scripts\python.exe -m dotenv -f proxy.env run -- .\.venv-proxy\Scripts\litellm.exe --config litellm_config.example.yaml --host 127.0.0.1 --port 4000
```

**Linux (bash)**

```bash
python3.12 -m venv .venv-proxy
./.venv-proxy/bin/python -m pip install "litellm[proxy]" "python-dotenv[cli]"
./.venv-proxy/bin/python -m dotenv -f proxy.env run -- ./.venv-proxy/bin/litellm --config litellm_config.example.yaml --host 127.0.0.1 --port 4000
```

In another terminal, with the bot's `.venv` active, run `python -m autofreeagent.admin preflight --probe-proxy`. It confirms configuration and the proxy's authenticated `/models` response without sending a chat completion. Then start polling:

```powershell
.\.venv\Scripts\Activate.ps1
python -m autofreeagent
```

On Linux, use the activated bot environment's `python -m autofreeagent`. If PowerShell activation is restricted, use `.\.venv\Scripts\python.exe -m autofreeagent`. The polling bot needs outbound HTTPS access to Telegram; keep the local proxy bound to loopback. Use HTTPS for any remote proxy; HTTP is accepted only for loopback development.

### Linux systemd deployment

The sample units are in `deploy/systemd/`. They run the bot and proxy under separate restricted accounts, bind LiteLLM to `127.0.0.1`, use root-owned group-restricted environment files, and store bot state under `/var/lib/autofreeagent`. This keeps the upstream provider keys unreadable to the bot account. Adapt paths for your host; do not put real env files in the repository. Example outline from a Debian/Ubuntu-like host:

```bash
sudo useradd --system --home-dir /var/lib/autofreeagent --create-home --shell /usr/sbin/nologin autofreeagent
sudo useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin autofreeagent-proxy
sudo install -d -o root -g root -m 0755 /opt/autofreeagent
sudo install -d -o root -g root -m 0755 /etc/autofreeagent
sudo install -d -o autofreeagent -g autofreeagent -m 0700 /var/lib/autofreeagent
sudo git clone --branch maqiuoo-telegram-whitelist-mvp https://github.com/maqiuoo/AutoFreeAgent.git /opt/autofreeagent
sudo python3.12 -m venv /opt/autofreeagent/.venv
sudo /opt/autofreeagent/.venv/bin/pip install /opt/autofreeagent
sudo python3.12 -m venv /opt/autofreeagent-proxy
sudo /opt/autofreeagent-proxy/bin/pip install "litellm[proxy]" "python-dotenv[cli]"
sudo install -m 0644 litellm_config.example.yaml /etc/autofreeagent/litellm_config.yaml
sudo install -m 0644 deploy/systemd/autofreeagent.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/autofreeagent-litellm.service /etc/systemd/system/
sudo install -o root -g autofreeagent -m 0640 .env.example /etc/autofreeagent/bot.env
sudo install -o root -g autofreeagent-proxy -m 0640 proxy.env.example /etc/autofreeagent/proxy.env
sudoedit /etc/autofreeagent/bot.env
sudoedit /etc/autofreeagent/proxy.env
sudo systemctl daemon-reload
```

Before starting services, replace all placeholders and policy metadata in both env files, update the LiteLLM YAML model IDs/endpoints for your chosen provider, and set `AUTO_FREE_AGENT_STATE_DB=/var/lib/autofreeagent/state.sqlite3` and `AUTO_FREE_AGENT_TASK_ROOT=/var/lib/autofreeagent/tasks` in `bot.env`. The systemd units themselves do not include secrets. Start and check the local proxy, then validate the protected bot configuration as its service account:

```bash
sudo systemctl enable --now autofreeagent-litellm
sudo -u autofreeagent /opt/autofreeagent/.venv/bin/python -m autofreeagent.admin preflight --env-file /etc/autofreeagent/bot.env --probe-proxy
sudo systemctl enable --now autofreeagent
sudo systemctl status autofreeagent-litellm autofreeagent
```

`systemctl status` and `journalctl -u autofreeagent -f` show service health, not a Telegram account test. If the bot service should execute Docker tasks, granting it access to the Docker socket is effectively granting root-equivalent host control; do so only after reviewing that risk. Without Docker access, task execution remains unavailable and fail-closed. Headless systemd services often lack an unlocked Secret Service keyring; L3 credential use then fails explicitly while ordinary bot/model operation can still work.

To configure encrypted L0-L2 vault fields, generate a Fernet key locally with Python and provide it through a protected environment/secret manager as `PERSONAL_VAULT_KEY`; do not commit it or put it in a command argument. L3 credentials use Windows current-user DPAPI on Windows or Linux Secret Service (`secret-tool`) on Linux. On Linux, install the distribution's `libsecret` command-line tools and ensure a Secret Service keyring/DBus session is available to the running bot; without it, credential enrollment/use fails explicitly with no plaintext fallback. Credential references in SQLite are not portable across OS credential stores; re-enter credentials after migration to another platform. The systemd example isolates the bot and LiteLLM Proxy with separate Unix accounts; local Windows/Linux development runs both processes under the interactive user and does not provide that account-level isolation.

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
python -m autofreeagent.admin preflight
python -m autofreeagent.admin preflight --probe-proxy
python -m autofreeagent.admin preflight --check-docker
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
