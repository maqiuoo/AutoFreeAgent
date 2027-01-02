# AutoFreeAgent

**An autonomous AI agent that runs free — local-first, model-agnostic, and
under your control.**

AutoFreeAgent is a design-stage project exploring a simple thesis: a capable
autonomous agent should not require a subscription, a cloud account, or
surrendering your data. It should run on your own machine, use whatever model
you choose — including free and local ones — and ask before it acts on the
outside world.

![Status](https://img.shields.io/badge/status-design%20stage-yellow)
![License](https://img.shields.io/badge/license-TBD-lightgrey)

> **Current status:** this repository currently contains the project design.
> No implementation has been published yet; the roadmap below tracks what is
> planned versus done, honestly and in the open.

## Motivation

Today's agent frameworks tend to assume a paid API key, a hosted runtime, and
broad, opaque permissions. That creates three problems:

1. **Cost lock-in** — autonomy is metered by the token, so experimentation
   is expensive and long-running tasks are discouraged.
2. **Privacy** — files, messages, and credentials leave the machine by
   default.
3. **Trust** — agents that can send mail, run shell commands, or spend money
   need a permission model designed in from the start, not bolted on.

AutoFreeAgent is designed around the opposite defaults: **free to run,
local-first, and permission-gated**.

## Design Goals

- **Model-agnostic** — one interface over local models (e.g. Ollama /
  llama.cpp), free tiers, and paid APIs; swap providers without rewriting
  tasks.
- **Local-first execution** — planning, memory, and tool execution happen on
  the user's machine; the network is used only when a tool requires it.
- **Explicit permissions** — every outward action (sending, publishing,
  purchasing, deleting) is classified by risk and gated by an approval
  policy the user controls.
- **Inspectable autonomy** — every plan, tool call, and decision is logged in
  a human-readable trace; nothing happens "inside the black box."
- **Small core, pluggable tools** — a minimal agent loop (plan → act →
  observe → reflect) with tools as isolated, individually permissioned
  modules.

## Planned Architecture

```
┌────────────────────────────────────────────────────────┐
│                        User                            │
│              goals · approvals · policy                │
└───────────────┬────────────────────────────────────────┘
                ▼
┌────────────────────────────────────────────────────────┐
│                     Agent Core                         │
│   planner ─► executor ─► observer ─► reflector         │
│        │            │             │                    │
│   memory (local)  trace log   budget / limits          │
└───────┬────────────┬───────────────────────────────────┘
        ▼            ▼
┌──────────────┐  ┌──────────────────────────────────────┐
│ Model Layer  │  │ Tool Layer (permission-gated)        │
│ local / free │  │ files · shell · web · mail · APIs    │
│ / paid APIs  │  │ each tool: risk class + approval     │
└──────────────┘  └──────────────────────────────────────┘
```

Key components, as designed:

- **Planner** — decomposes a goal into steps with explicit success criteria,
  so "done" is checkable rather than vibes-based.
- **Permission engine** — risk classes (read / write-local / send / spend /
  destructive) mapped to policies: allow, ask once, ask always, deny.
- **Memory** — local, file-backed, human-editable; the user can read, correct,
  or delete anything the agent remembers.
- **Trace** — an append-only log of plans, tool calls, results, and
  approvals, designed for audit and debugging.
- **Budget guard** — hard caps on steps, time, and (for paid models) spend,
  enforced outside the model so a confused agent cannot run away.

## Roadmap

- [x] Problem statement and design goals (this document)
- [ ] Core agent loop with a single local-model backend
- [ ] Permission engine with risk classes and approval prompts
- [ ] File and shell tools with sandboxed working directory
- [ ] Local memory and trace log
- [ ] Web research tool (search + fetch) with source citation
- [ ] Multi-provider model layer (local / free / paid)
- [ ] Task scheduling and long-running background jobs
- [ ] Plugin API for third-party tools

## Non-Goals

- Replacing human judgment on irreversible actions — approval gates are a
  feature, not friction to be removed.
- A hosted SaaS version; the point is that it runs on your machine.
- Chasing benchmark leaderboards at the expense of reliability and auditability.

## Contributing

The design is still being shaped, so the most valuable contributions right
now are critiques of the permission model and the agent-loop design. Please
open an issue to discuss before sending large pull requests.
