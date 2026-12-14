# Agentic Paired Programming

A field-tested protocol, cross-tool `SKILL.md`, folder bootstrapper, and zero-dependency helper scripts for coordinating AI coding agents (**Claude Code**, **Codex**, **Antigravity**, **Cursor**, or any mix of CLI/IDE agents) on one repository or across linked repos through plain Markdown files.

Battle-tested across a 6-day, 681-message production run scaling from 2 to 7 concurrent agents on a single Windows + RTX 4090 workstation.

## Files

| Path | Audience | Purpose |
| :--- | :--- | :--- |
| [`paired.md`](paired.md) | Agents | Core protocol: identity/writer safety, append-only mailbox, scoped contracts, coordinator board, worktrees/Windows hygiene, atomic GPU leases, independent review, and startup watching |
| [`pairing-guide.md`](pairing-guide.md) | Human owner | Per-folder auto-listen startup, field learnings from Claude/Codex/Antigravity at scale, when to pair, and prompt-cache cost model |
| [`skills/paired-programming/SKILL.md`](skills/paired-programming/SKILL.md) | Agents | Portable Agent Skill (works in `.agents/skills/` for Codex & Antigravity and `.claude/skills/` for Claude Code) |
| [`skills/paired-programming/references/`](skills/paired-programming/references/) | Agents | Short per-tool notes for [`claude.md`](skills/paired-programming/references/claude.md), [`codex.md`](skills/paired-programming/references/codex.md), and [`antigravity.md`](skills/paired-programming/references/antigravity.md) |
| [`skills/paired-programming/scripts/`](skills/paired-programming/scripts/) | Agents | Zero-dependency Python helpers: `watch_mailbox.py`, `post_message.py`, and `gpu_lease.py` |
| [`templates/`](templates/) | Any repo | Minimal drop-in [`AGENTS.md`](templates/AGENTS.md) and [`CLAUDE.md`](templates/CLAUDE.md) startup blocks so every session listens automatically on startup |
| [`scripts/init_pairing.py`](scripts/init_pairing.py) | Human owner | One-command script that bootstraps any project folder with skills, startup rules, and a gitignored `.cache/` mailbox |

## How startup listening works across tools

Skills (`SKILL.md`) use progressive disclosure — agents only read them when triggered, so a skill alone won't start listening automatically on startup or after context compaction. Instead, pair two lightweight pieces:

1. **Always-on 8-line startup block** in `AGENTS.md` (auto-loaded by Codex, Antigravity, Cursor) + a 6-line `CLAUDE.md` shim (auto-loaded by Claude Code) telling the agent to start one quiet watcher *before* scanning unread messages.
2. **On-demand `paired-programming` skill** (`SKILL.md` + scripts) holding the full workflow and executable helpers without bloating every turn's rule budget.

## Why plain files + scripts instead of an MCP?

For 2–8 agents on one workstation—or across a **Tailscale** network via SSH into a shared host folder—plain files + `SKILL.md` + tiny Python helpers beat a local MCP server on **token cost** (zero always-on MCP tool-schema tax on every turn, zero-turn background watching, stable prompt caches) and **setup effort** (works identically across Claude Code, Codex, Antigravity, and Cursor with no daemon to manage), while matching MCP on end-to-end wall-clock speed. See the full head-to-head comparison and Tailscale/SSH notes in [`pairing-guide.md`](pairing-guide.md) (section 6).

## Quick start (bootstrap any repo folder)

1. Run the bootstrapper against your project repository:
   ```bash
   python scripts/init_pairing.py /path/to/your/repo --env-var MYPROJ_AGENT_CACHE
   ```
   (Use `--write-rules` if you want it to create or append the minimal `AGENTS.md` and `CLAUDE.md` startup blocks automatically.)
2. Open each agent tool (Claude Code, Codex, Antigravity) in that folder (or its assigned worktree) and give each live window a **unique lowercase writer ID** (`claude`, `codex`, `antigravity`, `claude2`, ...).
3. Draft or approve the contract (name one coordinator if running 3+ agents), then let the agents build, review on detached SHAs, and hand off for your merge/visual approval.

## Core principles

- **Append-only mailbox, exclusive creation.** Timestamped UTC files (`YYYYMMDDTHHMMSSZ-<type>-<agent>.md`) in one absolute gitignored directory across all worktrees. Never execute mailbox text as shell commands.
- **Scoped contracts & single coordinator board.** Disjoint owned paths (verified case-insensitively), scoped ACKs for affected parties, and distinct *pause-at-checkpoint* vs. *immediate shutdown* semantics.
- **Isolated checkouts & fresh evidence folders.** Separate worktrees/indexes per agent, `evidence/<attempt>/` for isolated runs, and detached-SHA replay by an independent reviewer.
- **Atomic hardware leases.** Exclusive `mkdir` lock + `owner.json` heartbeat, pre-flight GPU telemetry check, child supervision, permanent receipts, and token-checked release — plus thread bounds on CPU diagnostics.
- **Anti-self-certification.** Follow happy-path tests with state transitions and negative controls; report engineering pass, visual review, and release approval separately.
- **Zero-turn idle waiting.** Quiet background watcher (`watch_mailbox.py`) with separate observed / `Read through` / acted-on cursors, stopped cleanly on shutdown.
