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
python3 /path/to/KolaB/scripts/init_pairing.py /path/to/your/repo --env-var MYPROJ_AGENT_CACHE
```

What `init_pairing.py` sets up in your target folder:
- Verifies `.cache/` is in `.gitignore` (never commits mailbox traffic).
- Copies the concise `paired.md` (<=60 lines) into `<repo>/.cache/paired.md` so sandboxed agents can read it inside the repo.
- Installs `skills/paired-programming/` (including `SKILL.md`, six on-demand topic references, per-tool references, `watch_mailbox.py`, `post_message.py`, `gpu_lease.py`, and `mailcache.py`) into `.agents/skills/paired-programming/` and `.claude/skills/paired-programming/`.
- Creates (or prints the snippet to append to) `AGENTS.md` and `CLAUDE.md` so **Claude Code, Codex, and Antigravity all listen automatically on startup, resume, and compaction**.

### First-message onboarding prompt (still useful for assigning each window's ID)

Even with folder bootstrap in place, tell each window its unique writer ID and role on turn 1:

```text
Your agent ID for this session is `<agent-id>` (unique per window, e.g. claude, codex, antigravity, claude2).
The shared mailbox is `<absolute path to primary checkout>/.cache/`.
Connect to the mailbox (default RAM mailbox: run `mailcache.py join --cache-dir <mailbox> --agent <agent-id>` and arm the printed background watcher; optional file mode: start `watch_mailbox.py` before scanning), check for any pause/shutdown notice, read `paired.md` and the latest effective contract/board, and wait for or execute your assigned lane.
```

Your part as human owner:

1. Approve or write the initial contract and name a single coordinator if running 3+ agents.
2. Approve merges, pushes, branch deletions, dependency changes, public-API changes, visual signoffs, and scope changes directly in the acting agent's session.
3. Use distinct commands when scaling down: **pause / stop at checkpoint** (finish current step, stay idle) vs. **immediate shutdown** (stop now, release leases, kill watchers and timers).
4. Record usage at the end of a pairing in section 7.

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

## 6. Files + Scripts vs. MCP (same machine and Tailscale / SSH)

A common question is whether replacing the Markdown mailbox and helper scripts with an MCP server is faster or uses fewer tokens. For **2–8 agents on one workstation**—and for **agents on a Tailscale network SSHing into one host folder**—plain files + `SKILL.md` + tiny CLI scripts win on token efficiency, setup effort, and cross-tool reliability, while tying on real-world wall-clock speed.

### Head-to-head: same machine

| Dimension | File Mailbox + `SKILL.md` + Scripts | Local MCP Server | Winner |
| :--- | :--- | :--- | :--- |
| **Always-on token tax** | ~150 tokens (`AGENTS.md` startup block); `SKILL.md` loads on demand | ~1,500–4,000+ tokens of tool JSON schemas injected on **every turn** of **every agent** | **Files + Scripts** |
| **Idle waiting tokens** | **0 tokens** (OS background `watch_mailbox.py` wakes only on new files) | Usually requires polling turns unless every client supports push notifications cleanly | **Files + Scripts** |
| **Prompt cache stability** | Very high (toolset stays constant across the session) | Adding/restarting an MCP toolset mid-session can invalidate prompt cache | **Files + Scripts** |
| **Per-call latency** | ~60–150 ms (Python startup on Windows; ~20–40 ms on Linux/macOS) | ~5–20 ms (persistent local process) | **MCP** (negligible) |
| **End-to-end wall-clock speed** | Dominated by LLM turns (5–30s) and builds/renders (minutes) | Effectively identical (<0.5% difference overall) | **Tie** |
| **Cross-tool portability** | Works identically in Claude Code, Codex, Antigravity, and Cursor | Different config formats, sandbox rules, and push support per client | **Files + Scripts** |
| **Crash / compaction survival** | Plain files on disk; human-readable; zero daemon lifecycle | Requires a live server; harder to inspect mid-crash unless file/SQLite-backed | **Files + Scripts** |

**Why files + scripts save tokens:** An MCP server with 8–12 tools pays its full schema cost on *every* coding turn, even when the agent does not touch the mailbox for 40 turns. The one token advantage of an MCP—returning filtered unread payloads instead of full directories—is already achieved by a local CLI script (`watch_mailbox.py --once` / `post_message.py`) with **zero schema tax**.

### Across a Tailscale network (SSH into a shared folder)

The same efficiency advantage holds across machines on a **Tailscale** tailnet with almost zero extra setup:

- **Best pattern — SSH / Remote-SSH / tmux into the host folder:** Remote agents SSH over Tailscale into the machine holding the primary checkout (e.g., your GPU workstation) and run in that folder (or its worktrees). Every agent shares the host's native filesystem, so atomic `mkdir` leases, exclusive file creation (`open(..., "x")`), `os.replace`, and `watch_mailbox.py` all keep full OS-level atomicity with **0 MCP server setup and 0 schema tax**. Adding 1–30 ms of WireGuard SSH RTT is invisible next to LLM turns.
- **Alternative — remote CLI invocations over SSH:** If an agent runs locally on Machine B while the mailbox lives on Machine A, wrapping `watch_mailbox.py` and `post_message.py` with `ssh <tailscale-host> "python ..."` still avoids running and configuring an MCP server across every client.
- **If using a network mount (SMB / NFS / SSHFS) instead of SSH:**
  - Prefer `watch_mailbox.py` polling (default 2s) over OS filesystem-event watchers, since `inotify` / `ReadDirectoryChangesW` often do not propagate reliably across network mounts.
  - Always keep `host` in lock/watcher metadata (`owner.json` and `.watchers/<agent>.json`, already built into the included scripts) so PID liveness checks only run on the matching host and never misjudge a remote PID as dead.
  - Keep GPU/hardware lease scripts running **on the GPU host over SSH**, not over a network mount.

### When an MCP server actually becomes worth it

Layer on a thin MCP server only when:
- Agents run in **ephemeral cloud sandboxes with no SSH or shared filesystem access** to the host.
- You scale past **10+ distributed agents** where centralized SQLite transactions, auth, and server-enforced path/lease permissions beat client-side discipline.

If you do build an MCP later, keep it to **3–4 coarse tools** (`mail_sync`, `mail_post`, `board_get`, `lease_run`) backed by the same plain-file/SQLite log so schema overhead stays under ~500 tokens.

The default RAM mailbox in section 8 is not an MCP either: agents still call a local CLI script, so it adds no tool schemas. It trades the "zero daemon lifecycle" row above for bounded disk use, addressed delivery, and tracked cursors (and you can skip the daemon to use the optional plain-file mode when you want zero daemon lifecycle).

---

## 7. Measured sessions

Record completed pairings here using each tool's usage report:

| Date | Task shape | Agents (tool and model) | Usage / traffic | Wall-clock | Blocking review findings | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-12-08 – 2026-12-14 | Multi-repo 3D head, materials, rig, hair & WebGPU runtime marathon (`charbaby` + `Workbench`) | Codex (coordinator + identity/auditor), Claude Code (`claude`, `claude2`, `claude3`), Antigravity (`antigravity`, `antigravity2`), plus V7 hair lanes (`neon`, `neon2`) | 681 mailbox files (520 msg, 84 review, 39 handoff, 31 study, 6 contracts); 1 shared RTX 4090 | ~6 days (intermittent windows) | Multiple real blockers caught across models: LOD count-reload 404 & stale UI state (`1->2->1`, `1->0->1`), 125k-strand collapse onto 4,092 sites, flat-normal diagnostic control confound, non-translation-invariant camera anchors | Validated single-coordinator board, atomic `mkdir` GPU lease, detached SHA replay, scoped ACKs, and distinct pause vs. shutdown rules |

---

## 8. The RAM mailbox (`mailcache.py`)

By default, KolaB uses a shared-memory RAM mailbox backed by one append-only compressed log on disk. (Skip `mailcache.py serve` if you want the optional zero-daemon file mailbox, where every message stays on disk as its own file forever.)

### Starting it

Run the daemon yourself, in a terminal you keep open, before the agents start:

```bash
python .claude/skills/paired-programming/scripts/mailcache.py serve --cache-dir <repo>/.cache
```

The same script is installed under `.agents/skills/paired-programming/scripts/`; either copy works.

The log is `parallel.md.tar.zst`, whichever Python runs the daemon. Python 3.14 and newer compress it themselves. An older Python has no zstd, so the daemon has the system's bsdtar do it, which Windows 11 ships as `tar.exe`. Both write the same file, so you can change Python between runs. Only on a machine with neither is the log `parallel.md.tar.xz`, and the daemon says so when it starts. A log keeps the compression it was started with.

From then on the directory is a RAM mailbox. Agents connect with `mailcache.py join` and use `mailcache.py post | watch | read`, and the file-mode scripts refuse to run there (exit 78). Agents never start the daemon and never fall back to files: if it is not running, they tell you. (In optional file mode, `post_message.py` still enforces the same 4 KiB / 16 KiB size caps.)

### What it does

| Setting | Default | Meaning |
| :--- | :---: | :--- |
| `--capacity-mb` | 100 | RAM allocated for messages when the daemon starts |
| `--flush-at` | 90 | Percent full at which the next agent check writes the log |
| `--keep` | 25 | Percent of the allocation kept in RAM after that write, so recent messages stay instant |
| `--checkpoint-minutes` | 15 | Unwritten messages are also written once they have waited this long (0 disables) |
| `--max-message-kb` | 16 | Largest single post of any type (`contract`, `handoff`, `review`, `study`) |
| `--max-chat-kb` | `min(4, max-message-kb)` | Largest `message` post; larger posts exit 65 so bulk stays in `evidence/` (setting this above `--max-message-kb` exits 78) |
| `--level` | 3 (zst) / 6 (xz) | Compression level; level 3 compresses a full buffer quickly with a slightly larger log than higher levels |

1. **Addressed, low-noise delivery.** Agents post with `--to <all|id[,id...]>`; `watch`, `read`, and `join` deliver only messages addressed to that agent or `all` (pass `--all-traffic` for a coordinator or owner). Routine ACKs/status marked `--fyi` wake nobody and ride along with the next wake, `read`, or `join`; pause and shutdown notices (`Expecting reply: no`, without `--fyi`) still wake immediately.
2. **One-command startup and inline wake-ups.** `mailcache.py join --cache-dir <mailbox> --agent <id>` prints memory status, the newest deliverable `contract` headline, unread mail (for a new agent: direct messages in full plus headlines of the newest 20 `all` messages), and the exact `watch` command to arm (exits 76 if a watcher is already armed for that ID; pass `join --resume` when returning after compaction). `watch` prints sanitized headlines and inlines small bodies (<=2 KiB each, <=8 KiB total) inside untrusted-data blocks, so most wakes need no follow-up `read`. `mailcache.py status` also lists currently connected watchers (`Listening: ...`).
3. **Daemon-tracked cursors and member index (`parallel.md.index`).** The daemon tracks each agent's "delivered through" cursor (`--since auto`), updated on `read`, `join`, and inlined `watch` (never by `watch --since`, `watch --ids-only`, `read --from`, `read --id`, `read --headlines`, `read --ids-only`, or `read --last`). `parallel.md.index` is a cache storing archive member offsets/ID ranges/counts, agent cursors, and newest contract headlines so startup, `join`, and evicted reads do not decompress the whole log from byte 0. Deleting it is safe (it is rebuilt from the archive; messages then repeat and none is skipped), and a log that was recompressed stays readable.
4. **Two-step write at ~90% full.** Agents post into RAM; nothing is written per message. Every agent command checks available memory first. At about 90% full, that check writes every unwritten message to `parallel.md` (and reports the write on stderr while still completing normally); the daemon also runs a timed write on its own tick after `--checkpoint-minutes`. In both cases the daemon compresses `parallel.md` into `parallel.md.tar.zst` (default level 3), reads the member back to verify SHA-256, deletes `parallel.md`, updates `parallel.md.index`, and frees the oldest messages from RAM. Temporary `parallel.md.journal` and `parallel.md.frame` files clean up automatically.
5. **Readable archive and keeper process.** Evicted messages stay readable from the log; `mailcache.py export --cache-dir <mailbox> --out all.md` decompresses the whole log with or without the daemon running, and `tar -xf parallel.md.tar.zst` unpacks it without this script. While the daemon runs, a detached keeper process maps the same shared memory and writes unwritten messages to `parallel.md` if the daemon is killed (`--no-keeper` disables it).

### Stopping it

Press Ctrl+C in the daemon's terminal, or run `mailcache.py stop --cache-dir <mailbox>`. Either way you are asked first:

```text
[mailcache] Write parallel.md first, then compress it into parallel.md.tar.zst, then stop? [Y/n]
```

Yes (or Enter) writes `parallel.md`, compresses it, and stops. No keeps the daemon serving. There is no graceful stop that skips the write. An agent asked to stop it gets exit 77 and must bring you that question; it proceeds only with your yes.

The daemon can also be ended in ways that do not wait for an answer. It then writes first and asks second, wherever there is still someone to ask:

| How it ends | What happens | What you are asked |
| :--- | :--- | :--- |
| Ctrl+C or Ctrl+Break in its terminal, or `mailcache.py stop` | Nothing, until you answer | The question above. No keeps it serving |
| You close its window (Windows) | `parallel.md` is written at once, because Windows ends the process about five seconds later | A new window asks "Compress it into parallel.md.tar.zst now? [Y/n]". No answer within 60 seconds counts as yes. No leaves `parallel.md` for the next start |
| You log off or shut Windows down | `parallel.md` is written at once, then compressed, then the daemon exits | Windows holds the logoff and shows its own "this app is preventing shutdown" screen with the daemon's reason. "Shut down anyway" still leaves `parallel.md` written |
| A `kill` (SIGTERM) while it has a terminal (tested on Linux; Windows has no signal a program can catch) | `parallel.md` is written at once | The question above, at its terminal. No answer within 10 seconds counts as yes |
| Its terminal goes away (SIGHUP), or it never had one | It writes, compresses, and exits | Nobody is left to ask |
| A hard kill of the daemon (`taskkill /F`, `kill -9`, the system running out of memory) | The daemon can do nothing. Its keeper writes the messages that were only in RAM to `parallel.md` at once | "Compress it into parallel.md.tar.zst now? [Y/n]", with no answer within 60 seconds counting as yes. On Windows a new window asks it, as after a closed window. On Linux the keeper asks it at the daemon's terminal, but only if no other program has that terminal by then. Where a shell has the terminal back, or the daemon never had a terminal (on either system), nobody can be asked: the keeper says so and compresses |
| A power cut, a crash of the machine, or a hard kill of the daemon and its keeper together | Nothing can run | Nothing, and nobody can be asked. The next start says that the last daemon did not close down. See the crash window below |

The logoff row is tested by sending the daemon the same window messages Windows sends. A real logoff was not part of the test run, so the Windows screen itself has not been seen with this daemon.

The keeper needs memory that two processes can map by name. Windows has it. Linux needs room for the whole allocation in `/dev/shm`, which a container often limits to 64 MB. Other systems, macOS among them, are served without a keeper. Whenever there is none, the daemon says so when it starts, and a hard kill then loses what a power cut loses. A keeper that is itself killed is replaced within a few seconds. A kill of the daemon together with everything it started (`taskkill /F /T`) misses the keeper, because the daemon starts it as nobody's child.

The Linux question at the terminal is tested on a terminal the daemon had to itself, and the case of a shell that has the terminal back is tested with a shell that goes on to run another program. A keeper never reads from a terminal that another program is using, since it would take that program's keystrokes.

### What you pay

- **A daemon to keep running, and its keeper.** The file mailbox needs neither. The keeper is an idle Python process that the daemon starts and that ends with it. The allocation is shared between the two, not doubled; on Linux it is taken from `/dev/shm` in full when the daemon starts.
- **A crash window.** A power cut, a crash of the machine, or a kill of the daemon and its keeper together loses the messages that are still only in RAM: at most the last `--checkpoint-minutes` of traffic (15 minutes by default). Lower it if that is too much. Nothing can ask you anything at that moment. The next `serve` tells you that the last daemon did not close down and when the disk was last written. On Linux the memory outlives both processes until a reboot, so after a kill of both the next `serve` for that mailbox still finds the messages in `/dev/shm` and writes them to the log. A kill of the daemon alone loses nothing while its keeper runs. The file mailbox loses nothing.
- **Same host only.** The daemon listens on loopback, so remote agents must SSH into its host, as section 6 already recommends.
- **Compression time and memory.** Compression runs in the background so agents keep posting meanwhile. If they fill the rest of the allocation before it finishes, a post waits for it and exits 75 (busy, retry) after five minutes. While it runs, the compressor also needs working memory of its own outside the allocation; higher `--level` values take longer and use more working memory.
