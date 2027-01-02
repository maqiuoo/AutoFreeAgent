# Contributing

This repository is intended for incremental work by developers and AI coding assistants. Keep changes small, typed, testable without secrets, and consistent with the safety boundaries in `SECURITY.md`.

## Setup and checks

Follow the Windows or Linux setup in `README.md`. Python 3.11–3.14 is exercised in the Windows/Linux CI matrix. Run the focused tests for the module you change, then before proposing a change run:

```text
python -m pytest
python -m compileall -q src tests
python -m autofreeagent.admin --help
python -m autofreeagent.admin preflight
git diff --check
```

The project currently configures no separate linter or static type checker; CI runs the existing pytest suite, bytecode compilation, and CLI smoke check on both operating systems. Do not claim linter/type-check results unless such tooling is added and run.

Tests must use mocks or temporary local resources. `tests/test_runtime_smoke.py` exercises local Ollama and optional Proxy model routing through in-process mock transports; discovery tests mock the fixed directory endpoint. Do not call Telegram, Ollama, LiteLLM/provider URLs, candidate URLs or any other real service from the test suite.

## Change expectations

- Respect module ownership in `ARCHITECTURE.md`; dependency injection belongs at the composition boundary.
- Do not add a capability just because a model can describe it. Any action must have an explicit validated schema and a bounded adapter.
- Preserve fail-closed behavior: unknown data policy, missing approval, missing Docker, invalid paths, timeout, malformed input or unavailable adapters must return a visible error, never a weaker fallback.
- New provider declarations need a named source, exact declared domain, HTTPS policy URLs, explicit training-policy verification and pricing status. These flags are operator attestations, not inferred facts.
- Ollama is the no-cloud-key default. Keep its endpoint loopback-only; do not make silent fallback from a missing local model to a discovered cloud candidate.
- Public model-directory listings are untrusted metadata. Free price fields do not verify quota, region, account/key requirements, terms, retention or training policy; discovery must never make a candidate routable.
- A policy-reviewed model resource or API candidate must include a reviewer, the fixed `no_training_and_retention` evidence flag, and terms/privacy review timestamps no more than one year old. Candidate setup always requires a requester-bound, one-use approval; never fetch URLs during import or policy review.
- Never send L2 or credential values to logs, telemetry, tests, skills, approval summaries or model context. L2 needs fresh per-request approval; L3 is adapter-only and requires per-use approval.
- Store L3 values only through Windows current-user DPAPI or Linux Secret Service (`secret-tool`). A missing Linux keyring or unsupported host must raise an explicit error; do not add a plaintext or Fernet fallback for credentials. Any new placeholder resolver must keep secret values in-memory for a single controlled call and redact return values/errors.
- Destructive or external effects need approvals bound to requester/action/resource and tests for expired, reused and mismatched approval IDs.
- Never run free-form shell/code, use external search or create service accounts/API keys without an explicitly designed, reviewed boundary and human authorization.
- Local research adapters must return source IDs/citations and explicit per-source failures. Persistent deduplication may store only normalized query hashes and version references, not private queries or raw search bodies.
- Keep operational reports aggregate-only. Do not add conversation-body storage for debugging.
- Task plans and result bodies remain memory-only. Persisted in-flight task records are cancelled on restart; do not silently replay a partially completed side-effecting task.
- Update docs and safe configuration examples with each directly related behavior change. Examples contain placeholders only.

## Current supported scope

The current platform is a local core, not a fully deployed autonomous agent. Actual Docker and ffmpeg execution, live external search/credential egress, browser/GUI automation, distributed scheduling, remote candidate discovery, and automatic report delivery need separate implementation and security review. The weekly report scheduler stores aggregate snapshots locally while the bot process runs. Do not mark an adapter interface as a live integration.
