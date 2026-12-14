# Pairing Guide (for the human owner)

How to bootstrap a project folder for multi-agent work, when pairing pays off, what we learned scaling from 2 to 7+ agents across Claude Code, Codex, and Antigravity, and what it costs. The rules agents follow live in [`paired.md`](paired.md).

---

## 1. Starting each session in a folder (auto-listen on startup)

The biggest operational lesson from multi-day runs: **pasting a manual prompt into every restarted or compacted session does not scale.** Context compactions, crashes, and new windows cause agents to forget the mailbox path or forget to start their listener.

### Why `AGENTS.md` + `CLAUDE.md` + `SKILL.md` work best together

Different agent tools auto-load different files on startup:

| Tool | Always loaded on startup / compaction | On-demand skill path (progressive disclosure) |
| :--- | :--- | :--- |
| **Codex** | `AGENTS.md` | `.agents/skills/<name>/SKILL.md` (or `.cursor/skills/`) |
| **Antigravity** | `AGENTS.md` and/or `GEMINI.md` | `.agents/skills/<name>/SKILL.md` |
| **Claude Code** | `CLAUDE.md` | `.claude/skills/<name>/SKILL.md` |
| **Cursor** | `AGENTS.md` / `.cursor/rules/` | `.cursor/skills/<name>/SKILL.md` |

A `SKILL.md` alone will **not** automatically start listening on startup, because all three tools use progressive disclosure for skills (only the skill's `name` and `description` are injected until invoked). Conversely, putting the entire protocol in `AGENTS.md` or `CLAUDE.md` wastes always-on rule budget on every turn (for example, Antigravity caps rule files at 24 KB each and 20k tokens aggregate).

**The clean pattern is two layers:**

1. **A tiny always-on startup block (6–10 lines)** in `AGENTS.md` plus a 6-line `CLAUDE.md` shim pointing to `AGENTS.md`. Every session automatically resolves the shared mailbox, checks stop state, starts one quiet background watcher *before* scanning unread messages, and loads the skill when pairing is active.
2. **One shared portable skill** (`skills/paired-programming/SKILL.md` + tool references + executable Python helper scripts) installed into `.agents/skills/paired-programming/` and `.claude/skills/paired-programming/`.

### One-command folder bootstrap

Run the included bootstrap script once in any project repository:

```powershell
# PowerShell (Windows)
python C:\Users\Public\Documents\Github\pair\scripts\init_pairing.py C:\path\to\your\repo --env-var MYPROJ_AGENT_CACHE
```

```bash
# bash (macOS / Linux / WSL)
python3 /path/to/agentic-paired-programming/scripts/init_pairing.py /path/to/your/repo --env-var MYPROJ_AGENT_CACHE
```

What `init_pairing.py` sets up in your target folder:
- Verifies `.cache/` is in `.gitignore` (never commits mailbox traffic).
- Copies `paired.md` into `<repo>/.cache/paired.md` so sandboxed agents can read it inside the repo.
- Installs `skills/paired-programming/` (including `SKILL.md`, per-tool references, `watch_mailbox.py`, `post_message.py`, and `gpu_lease.py`) into `.agents/skills/paired-programming/` and `.claude/skills/paired-programming/`.
- Creates (or prints the snippet to append to) `AGENTS.md` and `CLAUDE.md` so **Claude Code, Codex, and Antigravity all listen automatically on startup, resume, and compaction**.

### First-message onboarding prompt (still useful for assigning each window's ID)

Even with folder bootstrap in place, tell each window its unique writer ID and role on turn 1:

```text
Your agent ID for this session is `<agent-id>` (unique per window, e.g. claude, codex, antigravity, claude2).
The shared mailbox is `<absolute path to primary checkout>/.cache/`.
Start your background mailbox watcher first, read `paired.md` and the latest effective contract/board, check unread messages from your `Read through` cursor, and wait for or execute your assigned lane.
```

Your part as human owner:

1. Approve or write the initial contract and name a single coordinator if running 3+ agents.
2. Approve merges, pushes, branch deletions, dependency changes, public-API changes, visual signoffs, and scope changes directly in the acting agent's session.
3. Use distinct commands when scaling down: **pause / stop at checkpoint** (finish current step, stay idle) vs. **immediate shutdown** (stop now, release leases, kill watchers and timers).
4. Record usage at the end of a pairing in section 6.

---

## 2. Field learnings from Claude, Codex, and Antigravity at scale

These lessons come from a 6-day production marathon (`2026-12-08` to `2026-12-14`) spanning **681 append-only mailbox files** (`520` messages, `84` reviews, `39` handoffs, `31` studies, `6` contracts) across **Claude Code, Codex, and Antigravity** (scaling from 2 agents up to 7 concurrent agents + specialized sub-lanes on one RTX 4090 workstation).

### What worked extraordinarily well

1. **Cross-model peer review caught real defects that single-agent tests missed.**
   - *State-transition failures:* An implementation passed clean-start and direct-reverse unit tests (`16/16`), yet an independent reviewer's state-transition harness caught an HTTP 404 when reloading character count (`1 -> 2 -> 1`, `1 -> 0 -> 1`) and stale LOD UI buttons after switching heroes.
   - *Scalar-metric blind spots:* A hair transfer passed tiny scalar attachment-error tolerances while silently collapsing 125,000 strands onto only 4,092 sites; an independent audit caught the degeneracy immediately.
   - *Geometric/optical confounds:* Independent ray-tracing against evaluated Blender meshes proved a candidate geometry patch flattened 203/205 wet-pixel normals without changing key-light ray occlusion — preventing an invalid geometry change from shipping as a shader fix.
2. **Single coordinator with an automated, invariant-checked taskboard.**
   - Giving one agent (`codex`) sole write access to `taskboard.json` + `TASKBOARD.md` with atomic `os.replace` and timestamped `history/` snapshots eliminated "who owns what right now?" confusion across 7 agents.
   - Programmatically asserting `reviewer != agent` and **case-insensitive disjoint path reservations** caught Windows path collisions before edits started.
3. **Atomic `mkdir` GPU leases with heartbeats and receipts.**
   - One RTX 4090 served Blender Cycles OptiX renders, PyTorch runs, and real Chrome WebGPU hardware verification across multiple agents with zero OOM crashes or driver resets once every GPU job ran through an atomic `mkdir` lock (`owner.json` with token, PID, child PID, heartbeat, pre-flight `nvidia-smi` check, and permanent JSON receipt).
4. **Isolated `evidence/<attempt>/` folders + staged diffs before activation.**
   - Keeping unapproved prototypes and multi-gigabyte render outputs in fresh gitignored `evidence/<attempt>/` directories (and committing branch updates via temporary `GIT_INDEX_FILE` when sharing a tree) kept `main` and neighboring lanes clean.
5. **Append-only mailbox + quiet background watchers.**
   - Surviving OS restarts, server restarts, and multiple context compactions worked because every decision, SHA, and read cursor lived on disk in chronological UTC files rather than inside ephemeral chat memory.

### What broke or cost unnecessary overhead (fixed in protocol v2)

1. **Full-team ACKs stalled small amendments.** Requiring 7/7 agents to ACK a single-file reservation burned turns across unrelated lanes. *Fix:* require ACKs only from the parties affected by a change plus the coordinator.
2. **Missing distinction between "pause" and "shut down".** Ambiguous stop instructions left watchers running or caused agents to wonder whether an expired hold window meant "resume automatically." *Fix:* separate *stop-at-checkpoint* from *immediate shutdown*, require shutdown to kill watchers/timers, and state explicitly that an expired window never self-reassigns work.
3. **Same-second filename collisions & reused short IDs.** Two sessions using the same agent ID or posting inside the same UTC second could skip or overwrite files. *Fix:* enforce one unique session ID per live window and exclusive file creation (`open(..., "x")`).
4. **Conflating observed, read, and acted-on cursors.** A background watcher firing while an agent was mid-turn could advance the watcher cursor before the agent finished acting on the message. *Fix:* track observed vs. `Read through` vs. acted-on separately, and always reconcile with a directory scan.
5. **Unbounded CPU diagnostics on a shared host.** Even when obeying the GPU lease, multiple agents spawning full-core OpenCV/NumPy/BLAS threads starved interactive shells and GPU feeders. *Fix:* cap CPU diagnostics (`CUDA_VISIBLE_DEVICES=-1`, `OMP_NUM_THREADS=1`, `cv2.setNumThreads(1)`).
6. **Windows-specific git & shell traps.** Global `safe.directory`, long nested evidence paths, PowerShell 5.1 rejecting `&&`, and default CP1252 file I/O caused avoidable failures. *Fix:* explicit UTF-8, short paths, `.venv/Scripts/python.exe`, and per-command `-c safe.directory=<exact path>`.
7. **Self-certification creep.** High automated IoU or parity scores looked like "done" even when visual quality was not ready. *Fix:* report `engineering pass`, `visual review`, and `release signoff` as separate statuses everywhere.

---

## 3. When pairing pays off

1. **Producer and consumer across repos (highest return).** Agent A builds upstream library or exporter upgrades while Agent B builds runtime/viewer features against the contract.
2. **Split research with cross-audit.** Agent A investigates subsystem X while Agent B independently checks A's assumptions against raw source, meshes, or pixels.
3. **Builder and independent reviewer (different models).** Pair different model families (e.g., Codex reviewing Antigravity or Claude, and vice versa) so one model's blind spots are checked by another's detached replay.
4. **Specialization.** Combine a coordinator/auditor strong at strict verification harnesses with builders strong at rapid visual/shader iteration or deep systems refactors.

Use one agent instead when:

- two agents would edit the same one or two tightly coupled files
- the fix takes under ~20 minutes (mailbox overhead exceeds the work)
- the task is unscoped exploration with no contract
- one agent with a fresh-context subagent reviewer suffices (cross-tool pairing adds a second model family's perspective and a second quota).

Past two agents, overhead grows super-linearly unless **one coordinator** owns the board, path reservations are strictly disjoint, and workers stay in isolated worktrees with no cross-talk until handoff.

---

## 4. What you gain and what you pay

Gains:
- **Parallel wall-clock speedup** (~35–50% faster on decomposable tracks).
- **Independent bug discovery** (state-transition bugs, metric degeneracies, optical/geometry confounds caught before merge).
- **Smaller, healthier contexts** (each lane stays specialized and compacts less often).
- **Durable audit trail** (exact SHAs, input/output hashes, contracts, and receipts survive restarts).

Costs:
- **Coordination & review turns** (contracts, handoffs, detached replays).
- **Duplicate boundary reading** and occasional **contract drift** (caught by rebase + recheck).
- **Air-traffic control** (you still approve merges, pushes, scope changes, and visual quality).

---

## 5. Cost model

### How agent sessions are billed

Nearly all tokens in an agent session are input, because each tool call re-sends conversation history. Prompt caching makes this affordable (cached input is billed at a fraction of fresh input while the cache is warm — typically 5 minutes to 1 hour depending on provider/plan — while output tokens cost several times fresh input).

### Keeping the cache working

- **Keep each agent on one model and tool setup per session.** Mid-session model or MCP changes invalidate prompt cache.
- **Wait with a zero-turn background watcher (`watch_mailbox.py`).** Never poll in foreground turns.
- **Keep mailbox messages terse.** Every agent that reads a 3,000-word message carries it for the rest of its session; link files in `evidence/<attempt>/` instead.
- **Never ask agents to re-read old mailbox history.** The `Read through` cursor plus the coordinator board replace history replay.

### Estimates by task shape

| Scenario | One agent | Two agents paired | Token multiplier | Wall-clock time | Quality | Verdict |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Small or tightly coupled fix** (1–2 files, 5–10 turns) | 120k – 250k | 250k – 500k | 1.8× – 2.3× | 0.9× – 1.2× | Same | Use one agent |
| **Deep study with architecture audit** (15+ files, cross-check) | 600k – 1.1M | 850k – 1.6M | 1.3× – 1.6× | 0.55× – 0.65× | Significantly higher | Good fit |
| **Medium parallel feature build** (disjoint modules, 25–40 turns) | 1.2M – 2.2M | 1.5M – 2.9M | 1.15× – 1.35× | 0.50× – 0.60× | Higher | Sweet spot |
| **Large multi-repo marathon** (60+ turns, >150k context solo) | 4.0M – 8.0M | 3.8M – 7.5M | 0.95× – 1.15× | 0.50× – 0.60× | Much higher | Strongest return |

---

## 6. Measured sessions

Record completed pairings here using each tool's usage report:

| Date | Task shape | Agents (tool and model) | Usage / traffic | Wall-clock | Blocking review findings | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-12-08 – 2026-12-14 | Multi-repo 3D head, materials, rig, hair & WebGPU runtime marathon (`charbaby` + `Workbench`) | Codex (coordinator + identity/auditor), Claude Code (`claude`, `claude2`, `claude3`), Antigravity (`antigravity`, `antigravity2`), plus V7 hair lanes (`neon`, `neon2`) | 681 mailbox files (520 msg, 84 review, 39 handoff, 31 study, 6 contracts); 1 shared RTX 4090 | ~6 days (intermittent windows) | Multiple real blockers caught across models: LOD count-reload 404 & stale UI state (`1->2->1`, `1->0->1`), 125k-strand collapse onto 4,092 sites, flat-normal diagnostic control confound, non-translation-invariant camera anchors | Validated single-coordinator board, atomic `mkdir` GPU lease, detached SHA replay, scoped ACKs, and distinct pause vs. shutdown rules |
