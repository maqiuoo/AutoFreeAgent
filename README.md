# AutoFreeAgent — local-first Telegram agent core

The project has an allowlisted Telegram bot, local Ollama inference by default, optional LiteLLM cloud routing, and bounded local task operations, a versioned skills/research ledger, an encrypted local vault, approval gates, asyncio scheduling, and an API-candidate catalog.

## What works now

- **Telegram:** private-chat-only allowlisted users can ask ordinary L0/L1 questions, use `/ask_sensitive` for L2 requests, submit structured `/task` plans, list/approve pending actions, browse skills, give feedback, undo skill versions, and request a local weekly aggregate report.
- **Model policy:** only explicitly verified no-training providers with HTTPS terms/privacy pages can receive prompts. Unknown or non-compliant data policies are excluded. Unknown/paid pricing requires an expiring, requester-bound, one-use approval; L2 plus potentially paid services requires one approval that names both risks. L3 credential-classified requests are blocked from model context.
- **Stage 2 sandbox core:** only typed workspace operations (`list_files`, `read_text`, `write_text`, `overwrite_text`, `delete_file`, local `search_text`, and constrained `ffmpeg_extract_audio`) are implemented. They run in a locally built Docker image with no network, read-only root, a task-only writable mount, non-root UID, dropped capabilities, and CPU/memory/PID/time/step limits. Missing Docker is a hard failure; there is no host-execution fallback. Overwrite/delete need explicit approval. Arbitrary shell or model-authored code is deliberately not exposed.
- **Stage 3:** pluggable search adapters combine a bounded local text corpus with saved skill history; results retain per-source citations and adapter failures. Research is recorded as append-only skill versions with source references, query hashes, reuse history, 👍/👎 feedback, approval-gated optimization proposals, and `/undo`. A saved query is reused unless explicitly refreshed. An opt-in `HttpJsonSearchAdapter` supports a reviewed HTTPS JSON endpoint, but it is not wired into the bot or CLI. Direct use requires a current no-training policy, verified-free pricing, public-classified query, and a one-use approval for each send; redirects are disabled and response bodies are bounded.
- **Stage 4:** ordinary vault fields use Fernet and require `PERSONAL_VAULT_KEY`. L3 credentials use Windows current-user DPAPI or Linux Secret Service; absent platform services fail explicitly, with no plaintext/Fernet fallback. Fields are fetched only when referenced by `{{vault:field.name}}` in an approved tool invocation. L2 plus external-send confirmation is bound to the exact argument-template hash and domain. L3 values are substituted only in memory for the adapter call; returned adapter output/errors are redacted. No external credential adapter is enabled by default.
- **Stage 5:** task concurrency defaults to 3 and is configurable; tasks have separate workspaces, bounded steps/time, cancellation, a GUI-task mutual exclusion lock, per-resource async token buckets, and research deduplication backed by saved research references. Task status/owner/step counts persist. Task plans and result bodies are intentionally not stored; on restart queued/running/approval-waiting tasks are marked cancelled and never resumed. Completed result bodies are memory-only.
- **Stage 6 local core:** API candidates require HTTPS endpoints, same-provider terms/privacy references, a recent explicit reviewer attestation, and one-use approval before manual setup; unknown policy is excluded. Key-required candidates move to manual registration; no account creation, CAPTCHA handling, or key harvesting is performed. The opt-in `discover-free` command reads only the official OpenRouter public model directory and lists zero-listed-price entries as unverified, unroutable candidates. Aggregate-only weekly reports are generated locally on the configured interval while the bot runs and stored in SQLite; `/weekly_report` generates a current local snapshot. Reports are not sent automatically.

**The default model path is local Ollama and requires no cloud model API key or LiteLLM Proxy.** The Telegram poller, local OpenAI-compatible Ollama client, policy router and task/safety core are wired together. Tests mock model calls; they do not contact Telegram or a real model provider. A live Telegram bot and installed local Ollama model still require operator setup. The app fails closed instead of silently switching to an unreviewed service.

## Windows and Linux setup

Use Python 3.11–3.14. Docker with Linux containers enabled is optional for bot chat and required only for sandbox tasks. Install Ollama from [ollama.com/download](https://ollama.com/download), start its local server/app, and download a model once. The sample uses `gemma3:1b`; hardware and model requirements vary.

**Windows PowerShell**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
ollama pull gemma3:1b
```

**Linux (bash)**

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
chmod 600 .env
ollama pull gemma3:1b
```

Edit only `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` in `.env` for default local inference. Create the bot with BotFather and keep its token private; get your numeric Telegram user ID from a trusted method. `OLLAMA_MODEL` must name a locally installed non-cloud model; model names tagged `cloud` are rejected. You do not need `proxy.env`, `LITELLM_PROXY_API_KEY`, `LITELLM_MASTER_KEY`, or an upstream model API key. Pulling a model contacts Ollama's model registry; inference with a local model uses the loopback server. Check readiness and start:

```text
python -m autofreeagent.admin preflight
python -m autofreeagent
```

In PowerShell, if venv activation is restricted, use `.\.venv\Scripts\python.exe` instead of `python`. On Linux use the activated venv's `python`. Preflight contacts only the loopback Ollama server in local mode. If it says the model is missing, run `ollama pull <OLLAMA_MODEL>` and ensure the Ollama app/server is running on `127.0.0.1:11434`.

### What the keys mean

- `TELEGRAM_BOT_TOKEN` authenticates the bot to Telegram; it is not an AI model key.
- `TELEGRAM_ALLOWED_USER_IDS` is the numeric allowlist; it is not a credential.
- With `MODEL_BACKEND=ollama`, a locally installed non-cloud model uses loopback; no cloud model API key or Proxy is used. This avoids cloud model API usage charges, not hardware/electricity or Telegram costs. `OLLAMA_MODEL` selects an installed model.
- LiteLLM Proxy is an optional routing gateway, not a model or a source of free usage. Only in `MODEL_BACKEND=litellm` mode does `LITELLM_PROXY_API_KEY` authenticate the bot to that gateway. For a self-hosted Proxy it matches `LITELLM_MASTER_KEY` in `proxy.env`; upstream provider keys there authenticate the Proxy to cloud services. You must personally choose/register with a provider and supply its key.

### Discovering cloud free-tier candidates

`python -m autofreeagent.admin discover-free` reads only the official OpenRouter public model directory and lists entries whose current directory price fields are both zero. This is **discovery, not verification or activation**. OpenRouter may require an account/API key; pricing, limits, regions, availability, upstream terms and training/retention policies can change or vary. The command sends no prompt, creates no account, gets no key, does not bypass CAPTCHA, and never enables a result for model routing.

Do not route personal, internal or sensitive content to a listed candidate based on its zero price. Before opting into cloud, personally review current terms, privacy/retention/training policy, quotas, regions and actual pricing, register yourself if required, and configure credentials locally. Missing evidence leaves candidates unroutable. No automatic no-key cloud provider is certified by this project; a free listing does not guarantee lasting price or availability.

### Optional cloud LiteLLM Proxy

Only follow this section if you intentionally want cloud routing. Set `MODEL_BACKEND=litellm`, configure a reachable Proxy URL, matching bot-side Proxy key, and `LITELLM_RESOURCES` with aliases from the Proxy YAML. Review each provider and configure its current policy attestation. Keep upstream keys in local `proxy.env` only when running your own Proxy. That sample file is a template, not a model subscription.

If running your own Proxy, copy `proxy.env.example` to `proxy.env` locally and replace the placeholders. Do not copy upstream keys into `.env`; configure the matching gateway master key plus provider-specific keys only in `proxy.env`.

### Local Groq acceptance audit

The repository includes a reusable no-secret template at `config/groq-service-audit.template.json` and a local SQLite command:

```text
python -m autofreeagent.admin groq-audit-record config/groq-service-audit.template.json
python -m autofreeagent.admin groq-audit-list
```

The template records user-attested acceptance of Groq's supplied policy sources only. It is deployment-local, should not be committed after editing, and is not independent legal approval or a global no-training/no-retention policy. The record explicitly leaves ZDR status unknown, warns that reliability/suspected-abuse logs may retain inputs/outputs temporarily for up to 30 days, and requires current Console verification of free-tier quotas, region, model availability, prices and billing. The example `gpt-oss-20b` prices are informational only: input $0.17/M and output $0.36/M from the supplied official model page; they are not proof of your account price or that use remains free.

Unknown or unverified Groq pricing/policy remains blocked or requires the existing approval gate. The template alone does not permit routing or paid use. Do not enable Groq model routing until the provider policy and free-tier conditions are verified in the user's own account and current Console.

Preflight reports only secret presence:

```text
python -m autofreeagent.admin preflight
python -m autofreeagent.admin preflight --groq-env-file proxy.env --probe-groq
python -m autofreeagent.admin preflight --env-file .env --probe-telegram-live
```

These probes do not print secret values. `--probe-groq` sends only one harmless connectivity prompt and requires `GROQ_API_KEY`; it does not inspect a free-tier balance or promise live price/region availability. `--probe-telegram-live` calls Telegram `getMe`; set `TELEGRAM_TEST_CHAT_ID` only if you additionally authorize sending the exact harmless message “Telegram connectivity test succeeded.” Both live probes are local operator actions and never run in CI.

For sandbox operations only, build the local image after Docker is installed:

```text
docker build -f sandbox/Dockerfile -t autofreeagent-sandbox:local .
```

The default `.env.example` selects local Ollama. `proxy.env` is only needed if you deliberately set `MODEL_BACKEND=litellm` and run your own LiteLLM Proxy. Never paste secrets into chat, pass them as command-line arguments, commit local env files, or add credentials to CI. On Windows, keep them in an account-protected NTFS folder; on Linux, retain mode `0600`.

Each cloud `LITELLM_RESOURCES` model value must match a `model_name` in the LiteLLM YAML. For each provider, attest `policy_verified: true` and `training_policy: "no_training"` only after reviewing current terms/privacy; include same-provider HTTPS links, reviewer, timezone-aware review dates no older than a year, and `policy_evidence: "no_training_and_retention"`. Set `pricing_verified=true` and `pricing_status="verified_free"` only after independently checking actual pricing. Directory discoveries do not provide these attestations.

Run the same offline smoke checks on either platform:

```text
python -m pytest -q
python -m compileall -q src tests
python -m autofreeagent.admin --help
python -m autofreeagent.admin weekly-report
python -m autofreeagent.admin preflight
```

The weekly report command creates/uses the local SQLite state file. `preflight` validates required settings, local paths and policy without printing secrets. In default Ollama mode it probes only loopback and confirms the configured model is installed. `preflight --probe-proxy` in cloud mode makes an authenticated `GET /models` to the configured Proxy only; it never sends a completion. `preflight --check-docker` checks the local Docker daemon and image. Docker tasks fail closed if Docker is unavailable and never fall back to host execution.

Only for self-hosted LiteLLM, create a strong random gateway key locally and set it as `LITELLM_PROXY_API_KEY` in `.env` and `LITELLM_MASTER_KEY` in `proxy.env`. They are matching gateway credentials, not model API keys. Provider-specific keys belong only in `proxy.env`.

Install LiteLLM in a separate environment only if you chose cloud mode, so its dependencies and upstream keys stay separate from the bot:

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

The sample units in `deploy/systemd/` are for optional self-hosted LiteLLM cloud mode, not needed for local Ollama. They run the bot and proxy under separate restricted accounts, bind LiteLLM to `127.0.0.1`, and keep upstream keys unreadable to the bot account. Use them only after setting `MODEL_BACKEND=litellm` and configuring a provider yourself. The sample env files contain placeholders. Adapt paths for your host; do not put real env files in the repository. Example outline from a Debian/Ubuntu-like host:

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

Before starting services, set `MODEL_BACKEND=litellm`, replace all placeholders and policy metadata in both env files, update the LiteLLM YAML model IDs/endpoints for your chosen provider, and set `AUTO_FREE_AGENT_STATE_DB=/var/lib/autofreeagent/state.sqlite3` and `AUTO_FREE_AGENT_TASK_ROOT=/var/lib/autofreeagent/tasks` in `bot.env`. The systemd units themselves do not include secrets. Start and check the local proxy, then validate the protected bot configuration as its service account:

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
