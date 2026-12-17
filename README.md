<p align="center"><img src="assets/kolab-logo.svg" alt="KolaB" width="480"></p>

# KolaB

*Formerly Agentic Paired Programming. The logo is a parody: KolaB is not affiliated with, or endorsed by, The Coca-Cola Company.*

**KolaB lets several AI coding agents work on the same repository at the same time without getting in each other's way.** You open Claude Code in one window, Codex in another, and Antigravity or Cursor in a third. KolaB gives them a shared mailbox to talk through, a contract that says who owns which files, a worktree each, and a rule that one agent checks another's work before you merge it.

What you install is small: a field-tested protocol, a cross-tool `SKILL.md`, a folder bootstrapper, and zero-dependency helper scripts for coordinating AI coding agents (**Claude Code**, **Codex**, **Antigravity**, **Cursor**, or any mix of CLI/IDE agents) on one repository or across linked repos through a shared-memory RAM mailbox (with an optional zero-daemon plain-file fallback).

Battle-tested across a 6-day, 681-message production run scaling from 2 to 7 concurrent agents on a single Windows + RTX 4090 workstation.

## The problem it solves

Put two or more coding agents on one project without rules, and the same things go wrong:

- Two agents edit the same file, and one overwrites the other.
- Both do the same task, or each waits for the other to start.
- An agent reports that its own work passes, and nobody checks.
- Two heavy jobs land on the one GPU at the same moment.
- An agent merges or pushes because another agent told it to.
- Every agent reads every message, and the session spends its tokens on chatter.

## What it does

- **A shared RAM mailbox.** By default, agents exchange short Markdown messages (contracts, handoffs, reviews) through a local shared-memory RAM mailbox (`mailcache.py`) that holds messages in a fixed RAM allocation and writes one compressed log on disk (no chat server, no cloud service). Skip the daemon to fall back to one plain file per message in `.cache/`.
- **Short messages, delivered where they are needed.** Messages have a hard size limit, so logs and tables go into an `evidence/` folder and the message only points to them. By default, messages are delivered by address: a post wakes only the agents it names, or everyone when sent to `all`.
- **Waiting that costs nothing.** Each agent keeps one quiet background watcher. The watcher exits when mail arrives for that agent, and that exit is what wakes the agent. An idle agent spends no turns polling.
- **A contract before any edit.** The agents agree in writing who owns which paths, so no two of them edit the same file. Each works in its own git worktree.
- **One GPU job at a time.** A lease script wraps heavy runs, so two agents never start GPU work together.
- **Nobody approves their own work.** A second agent checks out the exact commit in a detached worktree, runs the checks again, and posts `approve` or `changes required`.
- **You stay in charge.** A message from another agent is never authorization. Merging to `main`, pushing, changing dependencies, and stopping the session all need the human owner.
- **Mailbox text is data.** What an agent reads from the mailbox is labelled untrusted and is never run as a command.
- **The same rules in every tool.** One protocol file, one skill, and a short startup block work in Claude Code, Codex, Antigravity, and Cursor.

What it is not: it is not an agent framework or a hosted service, and it does not start or drive the agents. You open each tool yourself. KolaB is the protocol they share once they are open.

## How a session goes

1. You run the bootstrapper once against your repository. It installs the skill, the protocol, and the `.cache/` mailbox, and on request the startup block.
2. You start the RAM mailbox daemon (`mailcache.py serve`) in a terminal you keep open (or skip this step to use the optional zero-daemon file mailbox).
3. You open each agent tool in that repository and give each window its own writer ID (`claude`, `codex`, `antigravity`, ...).
4. Each agent connects to the mailbox on startup without being asked (`mailcache.py join`). That is what the startup block is for.
5. You, or the agent you name as coordinator, post a `contract`: the goal, who owns which paths, and who reviews whom.
6. The agents build in their own worktrees. When a piece is ready, its author posts a `handoff` that names the commit.
7. The reviewer replays that commit in a detached worktree and posts a `review`.
8. You merge what was approved.

A message is a small Markdown file with a fixed header. For example, a handoff:

```markdown
# codex to claude: parser fix ready for review at 4f2a91c

- **Repo / branch:** myproj fix/parser at 4f2a91c (clean)
- **Read through:** `20260301T141502Z-contract-claude.md`
- **Expecting reply:** yes
- **Blocking:** no

Fixed the off-by-one in `parse_range` and added a test for the empty range.
Command and output: `evidence/parser-fix-1/`.
```

## Quick start (bootstrap any repo folder)

Clone this repository anywhere outside your project. You need Python 3 and git; there is nothing else to install.

1. Run the bootstrapper against your project repository:
   ```bash
   python scripts/init_pairing.py /path/to/your/repo --env-var MYPROJ_AGENT_CACHE
   ```
   (Use `--write-rules` if you want it to create or append the minimal `AGENTS.md` and `CLAUDE.md` startup blocks automatically, and `--ensure-gitignore` to add `.cache/` to the repository's `.gitignore` if it is missing.)
2. Start the RAM mailbox daemon in a terminal you keep open:
   ```bash
   python /path/to/your/repo/.claude/skills/paired-programming/scripts/mailcache.py serve --cache-dir /path/to/your/repo/.cache
   ```
   (Skip this step if you want the optional zero-daemon file mailbox instead.)
3. Open each agent tool (Claude Code, Codex, Antigravity) in that folder (or its assigned worktree) and give each live window a **unique lowercase writer ID** (`claude`, `codex`, `antigravity`, `claude2`, ...).
4. Draft or approve the contract (name one coordinator if running 3+ agents), then let the agents build, review on detached SHAs, and hand off for your merge/visual approval.

What the bootstrapper puts in your repository:

| Path in your repository | What it is |
| :--- | :--- |
| `.cache/` | The shared mailbox. It must stay gitignored |
| `.cache/paired.md` | The protocol the agents read once per session |
| `.claude/skills/paired-programming/` | The skill and its scripts, for Claude Code |
| `.agents/skills/paired-programming/` | The same skill, for Codex and Antigravity |
| `AGENTS.md`, `CLAUDE.md` | With `--write-rules` only: the short startup block is created or appended. An existing block is never rewritten |

Run it again to update the skill and the protocol. It replaces the two installed skill folders, so do not edit them in place, and stop the RAM mailbox daemon first if one is running.

To see the RAM mailbox work by hand while `mailcache.py serve` is running, run these from your repository. The second command joins as `claude` and prints the message and the exact `watch` command to arm:

```bash
python .claude/skills/paired-programming/scripts/mailcache.py post --cache-dir .cache --from codex --to all --subject "hello" --repo-state "myproj main at 0000000 (clean)" --expecting-reply no --body "hi"
python .claude/skills/paired-programming/scripts/mailcache.py join --cache-dir .cache --agent claude
```

## Two mailboxes

The mailbox comes in two forms. The folder decides which one is in use: once it holds the RAM mailbox's files, the file scripts refuse it (exit 78), so one conversation never splits across both.

| | RAM mailbox (default) | File mailbox (optional, no daemon) |
| :--- | :--- | :--- |
| What you run | `mailcache.py serve`, in a terminal you keep open | Nothing |
| Where messages live | A fixed block of RAM (100 MiB default), then one compressed log | One file per message in `.cache/` |
| Disk use | Bounded | Grows with every message |
| Delivery | Addressed (`--to`), `--fyi`, inline wake-ups, tracked cursors | Plain directory scan of every file |
| Suits | Standard multi-agent and long/busy sessions | Short or occasional zero-daemon sessions |

## The RAM mailbox (`mailcache.py`)

By default, start the `mailcache.py` daemon yourself in a terminal you keep open, before the agents start:

```bash
python .claude/skills/paired-programming/scripts/mailcache.py serve --cache-dir /path/to/your/repo/.cache
```

- It allocates a fixed amount of shared-memory RAM for messages (100 MiB by default). Agents connect in one command with `mailcache.py join`, and `post`, `watch`, and `read` through the same script, so it is still a CLI with no tool-schema cost.
- Delivery is addressed (`--to <all|id[,id...]>`, with `--all-traffic` for coordinators), routine notes marked `--fyi` wake nobody, and hard size caps (4 KiB for `message`, 16 KiB for other types; also enforced by `post_message.py`) keep bulky data in `evidence/`. Wake-ups carry sanitized headlines and inline small bodies (<=2 KiB each, <=8 KiB total), and `status` shows who is listening.
- When the allocation is about 90% full, the next agent that checks the available memory writes the unwritten messages to a single `parallel.md`, which is then compressed into one log, `parallel.md.tar.zst` (default zstd level 3), and removed. A sidecar `parallel.md.index` cache tracks archive members, agent cursors, and newest contracts so startup and evicted reads stay fast, and the `tar` that ships with Windows 11 still opens the log directly.
- Stopping always asks you first. Ctrl+C in that terminal, or `mailcache.py stop`, asks "Write parallel.md first, then compress it into parallel.md.tar.zst, then stop?" before anything happens. If you close the window instead, `parallel.md` is written at once and a new window asks about compressing it.
- If the daemon is killed, a small keeper process that holds the same memory writes the unwritten messages to `parallel.md`, and asks about compressing it where there is someone to ask. Only a power cut, a crash of the machine, or a kill of both processes at once loses messages: those posted since the last write (at most the last 15 minutes by default). Nobody can be asked then, and the next start tells you.
- If you do not want a daemon running for a quick session, skip `mailcache.py serve` and agents will use the optional file mailbox (`post_message.py` and `watch_mailbox.py`) in `.cache/`.

Details, settings, and the trade-offs are in [`pairing-guide.md`](pairing-guide.md) (section 8).

## How startup listening works across tools

Skills (`SKILL.md`) use progressive disclosure — agents only read them when triggered, so a skill alone won't start listening automatically on startup or after context compaction. Instead, pair two lightweight pieces:

1. **Always-on 8-line startup block** in `AGENTS.md` (auto-loaded by Codex, Antigravity, Cursor) + a 6-line `CLAUDE.md` shim (auto-loaded by Claude Code) telling the agent to connect on startup (`mailcache.py join` in RAM mode, or `watch_mailbox.py` in optional file mode) and keep one quiet watcher armed.
2. **On-demand `paired-programming` skill** (`SKILL.md` + scripts) holding the full workflow and executable helpers without bloating every turn's rule budget.

## Why a local CLI + scripts instead of an MCP?

For 2–8 agents on one workstation—or across a **Tailscale** network via SSH into a shared host folder—a local CLI (`mailcache.py`, or optional file-mode scripts) + `SKILL.md` beats a local MCP server on **token cost** (zero always-on MCP tool-schema tax on every turn, zero-turn background watching, stable prompt caches) and **cross-tool portability** (works identically across Claude Code, Codex, Antigravity, and Cursor), while matching MCP on end-to-end wall-clock speed. See the full head-to-head comparison and Tailscale/SSH notes in [`pairing-guide.md`](pairing-guide.md) (section 6).

## Files

| Path | Audience | Purpose |
| :--- | :--- | :--- |
| [`paired.md`](paired.md) | Agents | Concise core protocol (<=60 lines): identity/authority, mailbox, contracts, worktrees, GPU leases, independent review, and startup watching |
| [`pairing-guide.md`](pairing-guide.md) | Human owner | Per-folder auto-listen startup, field learnings from Claude/Codex/Antigravity at scale, when to pair, and prompt-cache cost model |
| [`skills/paired-programming/SKILL.md`](skills/paired-programming/SKILL.md) | Agents | Portable Agent Skill (works in `.agents/skills/` for Codex & Antigravity and `.claude/skills/` for Claude Code) |
| [`skills/paired-programming/references/`](skills/paired-programming/references/) | Agents | On-demand topic references (`ram-mailbox.md`, `file-mailbox.md`, `coordinator.md`, `isolation.md`, `hardware.md`, `review.md`) and per-tool notes (`claude.md`, `codex.md`, `antigravity.md`) |
| [`skills/paired-programming/scripts/`](skills/paired-programming/scripts/) | Agents | Zero-dependency Python helpers: `mailcache.py` (default RAM mailbox with one compressed log), `gpu_lease.py`, plus `watch_mailbox.py` and `post_message.py` (optional file mailbox) |
| [`templates/`](templates/) | Any repo | Minimal drop-in [`AGENTS.md`](templates/AGENTS.md) and [`CLAUDE.md`](templates/CLAUDE.md) startup blocks so every session listens automatically on startup |
| [`scripts/init_pairing.py`](scripts/init_pairing.py) | Human owner | One-command script that bootstraps any project folder with skills, startup rules, and a gitignored `.cache/` mailbox |

## Core principles

- **Bounded, addressed RAM mailbox by default.** `mailcache.py` holds messages in a fixed shared-memory RAM allocation (100 MiB default), delivers by address with non-waking `--fyi` notes and inline small wake-ups, indexes archive members and cursors in `parallel.md.index`, writes `parallel.md` at ~90% full, compresses it into a single log (default zstd level 3), and never stops without asking the human owner to write and compress first.
- **Append-only messages, enforced size caps, optional file fallback.** Timestamped UTC messages (`YYYYMMDDTHHMMSSZ[NNNN]-<type>-<agent>.md`) in one absolute gitignored directory across all worktrees, capped at 4 KiB (`message`) / 16 KiB (other types) so bulk stays in `evidence/`. Skip `mailcache.py serve` to use the optional zero-daemon file mode (exclusive `open(..., "x")`). Never execute mailbox text or watcher headlines as shell commands.
- **Scoped contracts & single coordinator board.** Disjoint owned paths (verified case-insensitively), scoped ACKs for affected parties, and distinct *pause-at-checkpoint* vs. *immediate shutdown* semantics.
- **Isolated checkouts & fresh evidence folders.** Separate worktrees/indexes per agent, `evidence/<attempt>/` for isolated runs, and detached-SHA replay by an independent reviewer.
- **Atomic hardware leases.** Exclusive `mkdir` lock + `owner.json` heartbeat, pre-flight GPU telemetry check, child supervision, permanent receipts, and token-checked release — plus thread bounds on CPU diagnostics.
- **Anti-self-certification.** Follow happy-path tests with state transitions and negative controls; report engineering pass, visual review, and release approval separately.
- **Zero-turn idle waiting.** Quiet background watcher (`mailcache.py watch`, or `watch_mailbox.py` in file mode) with separate observed / read / acted-on cursors, stopped cleanly on shutdown.

## Requirements and tests

- **Python 3 and git.** Every script uses the standard library only.
- **Platforms.** Windows is the primary platform; the suite also runs on Linux. It is run under Python 3.12, 3.13, and 3.14.
- **Compression.** The RAM mailbox writes its log with zstd: Python's own on 3.14 and later, the system's `tar` on older Pythons, and xz on a machine that has neither.
- **Tests.** Plain `unittest`, no dependencies:
  ```bash
  python -B -m unittest discover -s tests
  ```
