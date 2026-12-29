# Motivation Anchor

**Lightweight, zero-dependency Motivation & Goal-Drift Guardrails for AI Coding Agents (Antigravity + Codex CLI).**

**English** | [简体中文](README_CN.md)

Standard agent memory systems focus on recalling facts (`RAG` / episodic memory) or tracking checklists (`todo.md` / defensive constraints). Yet multi-turn agents still systematically betray the overarching **Motivation (Why / Soul)** in two recurring failure modes:

1. **Negative-Feedback Overcorrection (削足适履)** — After dozens of tool calls and multiple context compactions, a single local critique (*"the expression looks stiff"*, *"this check failed"*) causes the agent to "solve" the symptom by **deleting the core creative or product hook** so that every quantitative metric turns green.
2. **Low-Friction Engineering Echo Chamber** — Even in a fresh session with zero compaction and multiple frontier models reviewing together, models read the latest drifted repo snapshot and converge on the lowest-friction, lowest-risk engineering path (e.g., turning a visual consumer app into a safe CLI/config tool and stripping away what actually made users care).

**Motivation Anchor** fixes this with **zero external dependencies**, **zero vector databases**, and **zero token overhead on normal turns** by combining a pinned positive-intent ledger with deterministic lifecycle hooks.

---

## Three-Layer Architecture

| Layer | Scope | Storage | Role |
| :--- | :--- | :--- | :--- |
| **L1 · Project Soul** | Across all sessions, models & swarms | `<workspace>/.agent-state/ledger.md` (`M* [global]`) | Immutable product constitution & aesthetic baseline, rendered above all defensive constraints (`C*` / `X*` / `D*`) and injected first into subagent / Codex task specs. |
| **L2 · Task Anchor** | Single deliverable / feature / experiment across rework cycles | `ledger_cli.py add --kind motivation --scope space:<task>` | Locks the non-negotiable hook for the active deliverable; `close` when shipped to free the 500-token active budget. |
| **L3 · Session Anchor** | Long single conversation (even without a repo) | Antigravity: `<artifactDirectoryPath>/scratch/motivation_anchor.md`<br>Codex: `<tempdir>/motivation-anchor-codex-<uid>/anchor_<session_id>.md` | ≤120-token 4-line card (`Core Problem / Non-Negotiable Hook / Forbidden Shortcuts / Confirm Before Pivot`), isolated per session with zero repo pollution. |

---

## Deterministic Lifecycle Re-Anchoring Hooks

Both hooks are single-file Python 3 stdlib scripts (`fail-open`, `<5ms` fast exit, **0 tokens** when no anchor exists):

- **Antigravity** (`hooks/antigravity_motivation_reanchor.py` → `PreInvocation`):
  - `cold_start`: Surfaces Project/Task `M*` once on turn 1.
  - `compaction`: Incrementally scans `transcript.jsonl` for newly appended `type: "CHECKPOINT"` compaction events and immediately re-pins the Motivation anchor (even mid-turn, strictly once per compaction).
  - `critique_guard`: Detects localized rework / negative feedback (with cooldown + dedup) and appends an explicit anti-overcorrection reminder (*fix the implementation, do not delete the core hook*).
  - `horizon`: Gentle recitation after 55 steps.
  - `anchor_updated`: Syncs updated `M*` entries cleanly across turns.
- **Codex CLI** (`hooks/codex_motivation_reanchor.py` → `SessionStart`, `UserPromptSubmit`, `PreCompact`):
  - `SessionStart` (`startup|resume|compact`): Injects Project/Task `M*` + Session anchor via `hookSpecificOutput.additionalContext`.
  - `PreCompact`: Silently records a per-session compaction latch under `<tempdir>` (zero repo writes, no unsupported `additionalContext`).
  - `UserPromptSubmit`: Consumes any pending compaction latch, guards negative-feedback rework turns (`critique_guard`), and recites every 12 turns (`horizon`).

---

## Quickstart

### 1. Install / Sync into Antigravity & Codex CLI

```bash
# Preview changes safely
python3 scripts/install.py --all --dry-run

# Install/sync rules, hooks, and ledger CLI for both clients (idempotent, preserves existing hooks)
python3 scripts/install.py --all
```

> **Codex CLI Note:** If Codex prompts to trust newly added hooks, run `/hooks` once in an interactive Codex session to approve `~/.codex/hooks/motivation_reanchor.py`.

### 2. Add a Project or Task Motivation Anchor

```bash
# Initialize workspace working-state ledger (≤500 tokens active budget)
python3 ledger/ledger_cli.py init --workspace /path/to/repo --name "My Project"

# Pin Project-level Soul (always rendered at the very top, ahead of constraints)
python3 ledger/ledger_cli.py add --workspace /path/to/repo \
  --kind motivation --source "founder" \
  --text "Core product positioning & non-negotiable user hook; secondary utilities must never hijack the narrative."

# Pin a temporary Task-level Anchor for a multi-round deliverable
python3 ledger/ledger_cli.py add --workspace /path/to/repo \
  --kind motivation --scope space:launch-demo \
  --text "Keep the before/after visual contrast intact; fixing polish defects must not flatten the contrast."

# Export compact prompt block before delegating to subagents or multi-model reviews
python3 ledger/ledger_cli.py inject --workspace /path/to/repo --format codex --space launch-demo
```

### 3. Run Full Test Suite

```bash
python3 -m unittest discover -s tests -v
```

---

## Repository Layout

```text
motivation-anchor/
├── ledger/ledger_cli.py                         # <=500-token working-state ledger CLI with first-class M* motivations
├── hooks/
│   ├── antigravity_motivation_reanchor.py       # Self-contained Antigravity PreInvocation hook
│   └── codex_motivation_reanchor.py             # Self-contained Codex CLI SessionStart / UserPromptSubmit / PreCompact hook
├── rules/
│   ├── antigravity-motivation-anchor.md         # Always-on Antigravity global rule
│   └── codex-agents-snippet.md                  # Managed section synced into ~/.codex/AGENTS.md
├── scripts/install.py                           # Idempotent dual-client installer & hooks.json merger
└── tests/                                       # Stdlib unittest suite (ledger + AGY hook + Codex hook + installer)
```

## Fly-Pluche Agentic Coding Toolkit

Motivation Anchor is part of the **Fly-Pluche Agentic Coding Toolkit** — a suite of lightweight, zero-bloat open-source tools built for real multi-agent engineering & research workflows:

| Tool | Role in Matrix | One-Line Value Proposition | Repo |
| :--- | :--- | :--- | :--- |
| **[TokXray](https://github.com/Fly-Pluche/TokXray)** | Token & Cache Diagnostics | X-ray where tokens, cache hits, idle MCP schemas, and subagent loops burn quota | `Fly-Pluche/TokXray` |
| **[AgentInbox](https://github.com/Fly-Pluche/AgentInbox)** | Cross-Agent Session Triage | Unified macOS menu bar + TUI inbox showing which Claude/Codex/Antigravity session needs approval or failed | `Fly-Pluche/AgentInbox` |
| **[LabTree](https://github.com/Fly-Pluche/LabTree)** | Research Memory & Branch Tree | Zero-dependency experiment branch tree, counterfactual beliefs, and multi-session handoff cockpit | `Fly-Pluche/LabTree` |
| **[motivation-anchor](https://github.com/Fly-Pluche/motivation-anchor)** | Goal-Drift & Compaction Guardrail | Deterministic L1/L2/L3 intent pins surviving context compaction without deleting core hooks | `Fly-Pluche/motivation-anchor` |
| **[agent-bubbles](https://github.com/Fly-Pluche/agent-bubbles)** | AI Chat UI & Harness Focus HUD | Zero-dependency glassmorphism skins, interactive composer toys, and distraction-free Harness Focus HUD | `Fly-Pluche/agent-bubbles` |

---

## License

MIT
