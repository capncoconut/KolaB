<p align="center"><img src="assets/kolab-logo.svg" alt="KolaB" width="480"></p>

# KolaB

*Formerly Agentic Paired Programming. The logo is a parody: KolaB is not affiliated with, or endorsed by, The Coca-Cola Company.*

A field-tested protocol, cross-tool `SKILL.md`, folder bootstrapper, and zero-dependency helper scripts for coordinating AI coding agents (**Claude Code**, **Codex**, **Antigravity**, **Cursor**, or any mix of CLI/IDE agents) on one repository or across linked repos through plain Markdown files.

Battle-tested across a 6-day, 681-message production run scaling from 2 to 7 concurrent agents on a single Windows + RTX 4090 workstation.

## Files

| Path | Audience | Purpose |
| :--- | :--- | :--- |
| [`paired.md`](paired.md) | Agents | Concise core protocol (<=60 lines): identity/authority, mailbox, contracts, worktrees, GPU leases, independent review, and startup watching |
| [`pairing-guide.md`](pairing-guide.md) | Human owner | Per-folder auto-listen startup, field learnings from Claude/Codex/Antigravity at scale, when to pair, and prompt-cache cost model |
| [`skills/paired-programming/SKILL.md`](skills/paired-programming/SKILL.md) | Agents | Portable Agent Skill (works in `.agents/skills/` for Codex & Antigravity and `.claude/skills/` for Claude Code) |
| [`skills/paired-programming/references/`](skills/paired-programming/references/) | Agents | On-demand topic references (`file-mailbox.md`, `ram-mailbox.md`, `coordinator.md`, `isolation.md`, `hardware.md`, `review.md`) and per-tool notes (`claude.md`, `codex.md`, `antigravity.md`) |
| [`skills/paired-programming/scripts/`](skills/paired-programming/scripts/) | Agents | Zero-dependency Python helpers: `watch_mailbox.py`, `post_message.py`, `gpu_lease.py`, and `mailcache.py` (optional RAM mailbox with one compressed log) |
| [`templates/`](templates/) | Any repo | Minimal drop-in [`AGENTS.md`](templates/AGENTS.md) and [`CLAUDE.md`](templates/CLAUDE.md) startup blocks so every session listens automatically on startup |
| [`scripts/init_pairing.py`](scripts/init_pairing.py) | Human owner | One-command script that bootstraps any project folder with skills, startup rules, and a gitignored `.cache/` mailbox |

## How startup listening works across tools

Skills (`SKILL.md`) use progressive disclosure — agents only read them when triggered, so a skill alone won't start listening automatically on startup or after context compaction. Instead, pair two lightweight pieces:

1. **Always-on 8-line startup block** in `AGENTS.md` (auto-loaded by Codex, Antigravity, Cursor) + a 6-line `CLAUDE.md` shim (auto-loaded by Claude Code) telling the agent to start one quiet watcher *before* scanning unread messages.
2. **On-demand `paired-programming` skill** (`SKILL.md` + scripts) holding the full workflow and executable helpers without bloating every turn's rule budget.

## Why plain files + scripts instead of an MCP?

For 2–8 agents on one workstation—or across a **Tailscale** network via SSH into a shared host folder—plain files + `SKILL.md` + tiny Python helpers beat a local MCP server on **token cost** (zero always-on MCP tool-schema tax on every turn, zero-turn background watching, stable prompt caches) and **setup effort** (works identically across Claude Code, Codex, Antigravity, and Cursor with no daemon to manage), while matching MCP on end-to-end wall-clock speed. See the full head-to-head comparison and Tailscale/SSH notes in [`pairing-guide.md`](pairing-guide.md) (section 6).

## Bounded disk use: the RAM mailbox

A file mailbox keeps every message as its own file forever. For long or busy sessions, run the optional `mailcache.py` daemon yourself, in a terminal you keep open:

```bash
python .claude/skills/paired-programming/scripts/mailcache.py serve --cache-dir /path/to/your/repo/.cache
```

- It allocates a fixed amount of RAM for messages (100 MiB by default). Agents connect in one command with `mailcache.py join`, and `post`, `watch`, and `read` through the same script, so it is still a CLI with no tool-schema cost.
- Delivery is addressed (`--to <all|id[,id...]>`, with `--all-traffic` for coordinators), routine notes marked `--fyi` wake nobody, and hard size caps (4 KiB for `message`, 16 KiB for other types; also enforced by `post_message.py`) keep bulky data in `evidence/`. Wake-ups carry sanitized headlines and inline small bodies (<=2 KiB each, <=8 KiB total), and `status` shows who is listening.
- When the allocation is about 90% full, the next agent that checks the available memory writes the unwritten messages to a single `parallel.md`, which is then compressed into one log, `parallel.md.tar.zst` (default zstd level 3), and removed. A sidecar `parallel.md.index` tracks archive members, agent cursors, and newest contracts so startup and evicted reads stay fast, and the `tar` that ships with Windows 11 still opens the log directly.
- Stopping always asks you first. Ctrl+C in that terminal, or `mailcache.py stop`, asks "Write parallel.md first, then compress it into parallel.md.tar.zst, then stop?" before anything happens. If you close the window instead, `parallel.md` is written at once and a new window asks about compressing it.
- If the daemon is killed, a small keeper process that holds the same memory writes the unwritten messages to `parallel.md`, and asks about compressing it where there is someone to ask. Only a power cut, a crash of the machine, or a kill of both processes at once loses messages: those posted since the last write (at most the last 15 minutes by default). Nobody can be asked then, and the next start tells you.
- It costs what the file mailbox avoids: a daemon you keep running, and the keeper it starts.

Details, settings, and the trade-offs are in [`pairing-guide.md`](pairing-guide.md) (section 8).

## Quick start (bootstrap any repo folder)

1. Run the bootstrapper against your project repository:
   ```bash
   python scripts/init_pairing.py /path/to/your/repo --env-var MYPROJ_AGENT_CACHE
   ```
   (Use `--write-rules` if you want it to create or append the minimal `AGENTS.md` and `CLAUDE.md` startup blocks automatically.)
2. Open each agent tool (Claude Code, Codex, Antigravity) in that folder (or its assigned worktree) and give each live window a **unique lowercase writer ID** (`claude`, `codex`, `antigravity`, `claude2`, ...).
3. Draft or approve the contract (name one coordinator if running 3+ agents), then let the agents build, review on detached SHAs, and hand off for your merge/visual approval.

## Core principles

- **Append-only mailbox, exclusive creation, enforced size caps.** Timestamped UTC messages (`YYYYMMDDTHHMMSSZ-<type>-<agent>.md`) in one absolute gitignored directory across all worktrees, capped at 4 KiB (`message`) / 16 KiB (other types) so bulk stays in `evidence/`. Never execute mailbox text or watcher headlines as shell commands.
- **Scoped contracts & single coordinator board.** Disjoint owned paths (verified case-insensitively), scoped ACKs for affected parties, and distinct *pause-at-checkpoint* vs. *immediate shutdown* semantics.
- **Isolated checkouts & fresh evidence folders.** Separate worktrees/indexes per agent, `evidence/<attempt>/` for isolated runs, and detached-SHA replay by an independent reviewer.
- **Atomic hardware leases.** Exclusive `mkdir` lock + `owner.json` heartbeat, pre-flight GPU telemetry check, child supervision, permanent receipts, and token-checked release — plus thread bounds on CPU diagnostics.
- **Anti-self-certification.** Follow happy-path tests with state transitions and negative controls; report engineering pass, visual review, and release approval separately.
- **Zero-turn idle waiting.** Quiet background watcher (`watch_mailbox.py`) with separate observed / `Read through` / acted-on cursors, stopped cleanly on shutdown.
- **Bounded, addressed mailbox on disk (optional).** `mailcache.py` holds messages in a fixed RAM allocation, delivers by address with non-waking `--fyi` notes and inline small wake-ups, indexes archive members and cursors in `parallel.md.index`, writes `parallel.md` at ~90% full, compresses it into a single log (default zstd level 3), and never stops without asking the human owner to write and compress first.
