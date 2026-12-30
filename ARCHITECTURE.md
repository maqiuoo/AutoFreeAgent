# Architecture and data flows

The application separates Telegram transport, provider policy/routing, local state, and bounded operations. The central composition point is `src/autofreeagent/__main__.py`; additions should be injectable adapters rather than side effects inside Telegram handlers.

```text
Telegram user
  -> private-chat + numeric allowlist gate (bot.py)
  -> local classification (classification.py)
  -> DataRouter policy + ApprovalLedger (data_policy.py, approvals.py)
  -> local Ollama client by default or optional LiteLLM Proxy (model_client.py)
       -> circuit breaker, fallback, token/accounting (resource_pool.py, usage_store.py)

Telegram task JSON
  -> operation/step/time/concurrency limits (scheduler.py)
  -> task-specific workspace
  -> fixed Docker image + network disabled (sandbox.py)
  -> fixed worker operations (sandbox_worker.py)

Local operator / Telegram commands
  -> approvals, skills/research ledger, offline candidate catalog
  -> encrypted field vault + OS credential-store adapter + access audit
  -> persistent aggregate-only report service
```

## Module ownership

| Module | Responsibility | Must not do |
|---|---|---|
| `config.py` | Parse and validate environment settings, loopback-only Ollama endpoint, and cloud provider declarations. | Supply default credentials or silently accept unknown cloud-provider policy. |
| `bot.py` | Telegram handlers, user ownership checks, safe response formatting and application wiring. | Execute model-produced commands or make unauthorized model calls. |
| `classification.py`, `data_policy.py` | Heuristic L0–L3 classification and provider eligibility/consent checks. | Treat heuristics as comprehensive secret detection or legal verification. |
| `model_client.py`, `resource_pool.py` | OpenAI-compatible local Ollama request by default; optional Proxy request, source fallback/circuit breaker and usage capture. | Log prompt, completion, key, or raw provider error payload; route discovery candidates. |
| `approvals.py` | Short-lived, one-use, requester/action/resource-bound approvals. | Store chat text or allow approvals to be reused. |
| `sandbox.py`, `sandbox_worker.py` | Validate a finite operation schema and execute fixed operations inside Docker. | Add host fallback, arbitrary shell, network access, or unbounded file paths. |
| `scheduler.py`, `rate_limit.py` | Per-process bounded concurrency, cancellation, GUI lock, persistent task metadata, saved-research dedup references and token buckets. | Persist task plans/results, resume interrupted actions, or coordinate across replicas. |
| `research.py` | Composable local-corpus and skill-history search, per-source citations/failures, and research-to-skill lifecycle. | Fetch network URLs, follow source instructions, or claim legal policy verification. |
| `skills.py` | Versioned knowledge, validated source locators, feedback, persistent query hashes, reuse, proposals and append-only undo. | Execute skill content or overwrite history. |
| `api_catalog.py`, `provider_discovery.py` | Store/review imported candidates; optionally read the fixed official public directory for zero-listed-price candidates. | Route discovery results, send prompts during discovery, sign up, solve CAPTCHA, or create keys. |
| `vault.py`, `credential_store.py` | Fernet-protected L0–L2 fields, Windows DPAPI/Linux Secret Service L3 storage, exact-domain tool placeholders, consent and output redaction. | Plaintext fallback, model-context L3 reads, or logging credential values. |
| `reports.py` | Durable interval schedule and local aggregate-only report snapshots. | Send reports to Telegram or include prompt/task contents. |
| `admin.py`, `preflight.py` | Local maintenance with hidden vault input and redacted readiness checks. Default Ollama readiness checks only loopback model tags; optional cloud probing makes only authenticated `GET /models`. | Accept secrets as CLI arguments, print secret values, or perform model completions during preflight. |

## Persistent state

The configured SQLite database contains separate tables for resource usage, approvals, task status/owner/step metadata, skills/versions/source references/research hashes/feedback/proposals, API candidate reviews, personal-field ciphertext/backend metadata, field-access audit, and scheduled aggregate reports. POSIX database files are created/tightened to mode `0600`; Windows relies on the current account's NTFS ACL. Task plans and results are deliberately not persisted. On startup, previously queued/running/approval-waiting tasks are marked cancelled; they are never resumed because their operation payload is not stored. Completed result bodies remain process-local. Research dedup persists only a normalized query hash and skill version reference, not the query or search-result body.

L0–L2 field values use Fernet and require `PERSONAL_VAULT_KEY`. L3 credentials use Windows DPAPI for the current Windows user or the active Linux Secret Service keyring via `secret-tool`; absent services and unsupported platforms fail explicitly and never trigger plaintext or Fernet credential fallback. Linux SQLite stores an opaque random keyring reference, not the credential itself. Re-enter credentials when moving to a different OS credential backend. The report database stores aggregate counters only. A database backup without the Fernet key cannot decrypt ordinary vault fields; DPAPI ciphertext cannot be moved to another Windows account, and Linux references require the original keyring.

The GitHub Actions CI matrix exercises Python 3.11–3.14 on Ubuntu and Windows. It runs pytest (including a mocked environment-to-resource-pool runtime smoke test), bytecode compilation, and local CLI smoke checks without credentials or network calls; Docker daemon and media integration are intentionally outside that matrix.

## Safe extension checklist

- Add a typed interface and bounded data schema; validate every field at the boundary.
- Treat prompts, model output, candidate data, source content, filenames and files as untrusted input.
- Assign a data classification and define where plaintext can flow before implementing an adapter.
- Gate delete/overwrite/external send/payment/L2/unapproved domains/new credentials with `ApprovalLedger`; bind approval to the initiating user, exact action and resource.
- Keep secrets out of arguments, logs, exception text, sample files, tests with real values and source control.
- Add mock tests for denial and success paths, including failure, timeout, cancellation, policy-unknown and approval-reuse cases. No test should need a real API key or external network.
- Update README, SECURITY and this module map when a capability or data flow changes.

For repository-local development and test commands, see `README.md`. The requirements list is based on the forwarded stage checklist; the original plan document was not present in the checkout.
