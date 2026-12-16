# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A protocol-and-tooling repo, not an application. It ships a multi-agent pairing protocol (Markdown) plus five stdlib-only Python scripts, all of which exist to be **installed into other repositories** by `scripts/init_pairing.py`. There is no package manifest, build, linter, or CI. Tests are plain `unittest` under `tests/`.

The project is named KolaB (the GitHub repository too). The skill, the scripts, the install paths, and the environment variables keep the name `paired-programming`: target repos depend on them. `assets/kolab-logo.svg` is the logo that `README.md` shows, a parody wordmark drawn from the outlines of the open-licensed typeface Molle. Keep the not-affiliated line under the README title next to it.

This checkout is the *source* of the pairing kit and, since 2026-12-16, also a pairing target, bootstrapped with its own installer so that the kit is used on itself. `AGENTS.md` and the `## Shared Mailbox (Auto-Listen on Startup)` block at the end of this file are that bootstrap, and they do apply here. `.cache/` (a RAM mailbox), `.agents/skills/paired-programming/`, and `.claude/skills/paired-programming/` are generated and gitignored. They are a snapshot of the kit, so that an edit to the source cannot break a running session: edit the source, and refresh the snapshot by running the installer again only while the mailbox daemon is stopped (a running daemon starts its keeper from that copy).

Claude Code auto-loads `templates/CLAUDE.md` as nested memory when you work in `templates/`, and on case-insensitive filesystems (Windows, macOS) it also loads `skills/paired-programming/references/claude.md` the same way. Both are shipped content to edit, not instructions for this repo.

## Commands

Bootstrap a target repo (the one user-facing entry point):

```bash
python scripts/init_pairing.py <target-repo> --env-var MYPROJ_AGENT_CACHE [--ensure-gitignore] [--write-rules]
```

Run the tests (no dependencies):

```bash
python -B -m unittest discover -s tests                 # everything, six to seven minutes
python -B -m unittest tests.test_mailcache -v           # in-process only: store, log format, codecs, Daemon object
wsl -d <distro> -- bash -lc 'cd /mnt/c/<path-to-repo> && python3 -B -m unittest discover -s tests'   # the POSIX-only tests
python -B -m unittest tests.test_mailcache_daemon.Shutdown.test_stop_without_the_owners_answer_does_not_stop   # one test
PAIRING_SCRIPTS_DIR=<tmp>/.claude/skills/paired-programming/scripts python -B -m unittest discover -s tests   # an installed copy
```

- Run the suite under Python 3.14+, under an older Python, and under Linux. zstd has two engines: Python's own `compression.zstd` (3.14+) and the system's bsdtar (`ToolZstCodec`, used by older Pythons). Only a 3.14 run on Windows covers both and checks that each continues a log the other started. The pseudo-terminal tests (SIGTERM, SIGHUP, the keeper's question after a `kill -9`), the owner-only file modes, and the `.tar.xz` fallback with GNU tar run only on Linux.
- `tests/test_mailcache_daemon.py` and `tests/test_delivery_cli.py` start real daemon subprocesses and drive the real CLI (`tests/test_delivery.py` covers delivery, caps, cursors, headlines, and `join` in-process; `tests/test_mailcache_index.py` covers level 3 and `parallel.md.index`). `tests/test_windows_console.py` starts the daemon in a hidden console and sends a real Ctrl+C, key presses, a window close, and the logoff window message through `tests/win_console.py`; it is skipped off Windows. A unit test must never open a real console window: `tests/test_mailcache.py` and `tests/test_delivery.py` replace `_open_console_window` with a function that fails, so pass `follow_up=` to any `Daemon` whose `window_closed()` a test calls.
- Every daemon these tests start also starts its keeper process. A test that kills a daemon it is done with stops the keeper first (`stop_keeper_of`), or the keeper would write into a folder that is being removed, and deletes the daemon's `/dev/shm` name (`forget_memory`); `_reap` does both. After a Linux run, `ls /dev/shm | grep mailcache` must print nothing, and no `mailcache.py` process may be left on either system.
- The suite covers `mailcache.py`, the file-mode guard, `init_pairing.py`, and the shipped protocol/template/skill docs (`tests/test_docs_and_init.py`). `gpu_lease.py` and the file-mode happy path have no tests, so after changing any script or template also run this smoke sequence against a throwaway `git init` directory (`<tmp>`), never against a real repo:

```bash
python -B scripts/init_pairing.py <tmp> --env-var SMOKE_AGENT_CACHE --ensure-gitignore --write-rules
python -B scripts/init_pairing.py <tmp> --env-var SMOKE_AGENT_CACHE --ensure-gitignore --write-rules   # second run must report "unchanged"

# run the INSTALLED copies, which is what agents actually execute
python -B <tmp>/.claude/skills/paired-programming/scripts/post_message.py --cache-dir <tmp>/.cache --from codex --to all --subject "smoke" --repo-state "smoke main at 0000000 (clean)" --read-through none --expecting-reply no --body "hi"
python -B <tmp>/.claude/skills/paired-programming/scripts/watch_mailbox.py --cache-dir <tmp>/.cache --agent claude --once   # exit 0, lists the file
python -B <tmp>/.claude/skills/paired-programming/scripts/watch_mailbox.py --cache-dir <tmp>/.cache --agent codex --once    # exit 1, own files are ignored
python -B <tmp>/.claude/skills/paired-programming/scripts/gpu_lease.py --lock-dir <tmp>/.cache/locks/gpu --receipt-dir <tmp>/.cache/receipts/gpu --owner claude --task smoke --no-gpu-check -- python -c "print('ok')"
git -C <tmp> status --short   # nothing under .cache/ may appear
```

Posting twice in the same second exercises the collision path (the second file gets a +1s timestamp). After the lease run, `locks/gpu` must be gone and one receipt JSON must exist.

`python -B tests/measure_delivery.py` is a measurement, not a test, and `unittest` does not collect it. It replays 30 fixed posts among three agents as the mailbox delivered them before and as it delivers them now (wake-ups and bytes printed per agent), then fills a 100 MiB mailbox to the 90% line and times the write at zstd level 19 and at the default (`--skip-write` leaves that part out). Run it after a change to delivery or to the write, and report the figures to the owner: they never go into `README.md` or `pairing-guide.md`.

Use `python -B` so no `__pycache__` lands in `skills/`: the installer copies that directory wholesale, and this repo's `.gitignore` names only the generated pairing folders. The test modules set `sys.dont_write_bytecode` for the same reason.

## Architecture: one protocol, restated at five levels of detail

The same rules appear in several files on purpose, because each agent tool loads a different file at a different time. A rule change is not done until every layer that restates it agrees.

| Layer | File | Loaded when | Constraint |
| :--- | :--- | :--- | :--- |
| Canonical rules | `paired.md` | Once per session, by agents | Concise source of truth (<=60 lines). Other files cite sections 1–7 and 2.1–2.4 by number, so never renumber |
| Always-on startup block | `templates/AGENTS.md`, `templates/CLAUDE.md` | Every turn, in the target repo | Must stay lean (no larger than baseline). Checks mode first and names `mailcache.py join` for RAM mode |
| On-demand procedure | `skills/paired-programming/SKILL.md` | When the skill triggers | Commands, exit codes, and links to references; must stay <=7,531 bytes. Trigger conditions live in frontmatter `description` |
| Topic & per-tool notes | `skills/paired-programming/references/*.md` | Loaded only when needed | Six topic references (`file-mailbox`, `ram-mailbox`, `coordinator`, `isolation`, `hardware`, `review`) plus per-tool notes (`claude`, `codex`, `antigravity`) |
| Human owner guide | `pairing-guide.md`, `README.md` | By the human | Rationale, field learnings, cost model, measured sessions |

The split between the tiny always-on block and the on-demand skill is the central design decision (skills use progressive disclosure, so a skill alone cannot make a session listen on startup). Keep procedure out of the templates and keep startup triggers out of the skill body.

Figures in `README.md` and `pairing-guide.md` (message counts, token ranges, the measured-sessions table) are the owner's field measurements. Do not adjust, extend, or invent them.

## Two mailbox transports

The mailbox directory itself decides which transport is in use, and every layer above repeats that rule (`paired.md` section 2.4 is the canonical text):

- **RAM mailbox (default)** (`mailcache.py`): the human owner runs `mailcache.py serve`; agents connect with `mailcache.py join` and use `mailcache.py post | watch | read`. A directory containing `mailcache.json`, `parallel.md`, `parallel.md.tar.zst`, `parallel.md.tar.xz`, `parallel.md.next`, or `parallel.md.index` is a RAM mailbox, and the file-mode scripts refuse it with exit 78 so the conversation cannot split. The mode is sticky: the compressed log and index outlive the daemon.
- **File mailbox (optional, no daemon)** (`post_message.py`, `watch_mailbox.py`): one file per message, no process to run, grows without bound; `post_message.py` enforces fixed 4 KiB (`message`) / 16 KiB (other types) size caps (exit 65).

How `mailcache.py` works (one file holds the store, the log, the daemon, and the client):

- **`Store` and parsed headers (`Store.metas`)**: one buffer allocated up front (100 MiB by default) plus `ids`, `_spans`, and `metas` (parsed recipients, `reply` flag `blocking|yes|no|fyi`, and sanitized 80-char subject). A first line counts as a header only when its sender matches the real writer (`parse_meta`); bare text or another sender's heading goes to `all` and is never refused. Each message stands in the buffer as the record the log holds for it and is charged its bytes plus `RECORD_OVERHEAD`, which the record's framing has to fit in (hence `MAX_AGENT_ID`). IDs are `YYYYMMDDTHHMMSSZ[NNNN]-<type>-<agent>.md`; the counter keeps plain string order equal to arrival order, which cursors rely on. `serve` defaults to 4 KiB for `message` (`--max-chat-kb`) and 16 KiB for other types (`--max-message-kb`), and prints the `join` connect line at startup.
- **Delivery, headlines, cursors, and `join`**: `watch`, `read`, and `join` filter by recipient (`to` contains `<agent>` or `all`; `--all-traffic` overrides and belongs on every command of a session or on none). `--fyi` posts wake nobody and arrive with the next wake/`read`/`join`; pause/shutdown notices (`Expecting reply: no`, not `fyi`) still wake. `watch` prints sanitized headlines inside an `UNTRUSTED DATA` block, inlines bodies when each is <=2 KiB, total <=8 KiB, every message after the cursor is still in RAM, and `--since <= cursor` (moving the cursor after sending, which `watch` waits for before exiting), and prints `[mailcache] NEXT:` commands; `watch --print-body` reads from `--since auto`; `watch --ids-only` lists from its own `--since` and moves no cursor. The daemon tracks one "delivered through" cursor per agent (`--since auto`), moved by `read`, `join`, and inlined `watch` (never by `watch --since`, `watch --ids-only`, `read --from`, `read --id`, `read --headlines`, `read --ids-only`, or `read --last`). `join` exits 76 if a watcher is armed without `--resume` (a truncated new-agent `join` stops the cursor at the newest delivered message so `read --since auto` delivers the rest); `status` lists connected watchers (`Listening: ...`).
- **`parallel.md.index`**: owner-only JSON cache written atomically under one lock. Stores archive member offsets/ID ranges/counts, agent cursors, seen agents, and newest contract headlines so startup (`Daemon.open`), `join`, and `_from_log` avoid decompressing the whole log from byte 0. On startup, if the archive grew (keeper/`closed`), only the tail is indexed; if missing, corrupt, longer than the archive, or its offsets do not match the archive, the member list is rebuilt while preserving any readable cursors (clamped to `self._newest()`). Member offsets are verified against codec frame magic on disk (`_offsets_valid`); a recompressed log whose member names do not fit independent frames collapses to one member, and a failed indexed read rebuilds or falls back to byte 0 so any log that reads without the index still reads with it. A failed index write (`OSError`) unlinks `.tmp`, warns the owner once, sets `_write_atomic(..., retry_seconds=0.0)` until a write succeeds again, and never fails a delivery or interrupts `_finish_persist` / eviction.
- **`SharedBuffer`**: under `serve` the buffer is named shared memory (a tagged `mmap` on Windows, an owner-only file in `/dev/shm` on Linux), so that a second process can map it. In front of the records it keeps four numbers: where the records end, where those that are in no file yet begin, and the distance and progress of a compaction. They are kept twice; every change goes into the copy not in use and one byte switches to it. `Store.evict` moves the records down in pieces no longer than the distance moved. Together this makes the unwritten records readable after a kill at any instant. A `Daemon` built in a test uses a private `bytearray` unless it is given `shared=True`, and starts no keeper unless `serve_forever` runs.
- **Writing is two steps.** Step 1 writes every unwritten message to `parallel.md` (temp file, fsync, `os.replace`) under the lock. Step 2 runs in a thread: append `parallel.md` to `parallel.md.tar.<zst|xz>` as one more tar member (default zstd level 3, xz level 6), read the member back and compare SHA-256, then delete `parallel.md`, update `parallel.md.index`, and evict the oldest logged messages. `parallel.md.journal` records the log offset so an interrupted step 2 is truncated and redone on the next start.
- **The log is an append-only tar archive.** Each member is compressed on its own and named after its offset (`parallel-<offset>.md`), and no end-of-archive blocks are written, so appending never rewrites anything and `tar -xf` unpacks the result. `ZstCodec` writes a member as one zstd frame. `ToolZstCodec` has bsdtar compress `parallel.md` to a temporary `parallel.md.frame` (to a file, because bsdtar pads what it writes to a pipe) and adds the tar header and padding as stored zstd frames. `zstd_tar()` tries each candidate tar instead of trusting its name, and on Windows looks in `System32` first because Git puts a GNU tar ahead of it on `PATH`. Codecs are chosen lazily: nothing may run a subprocess at import, because every agent command imports this file.
- **Triggers.** At 90% full, the write is started by the next agent command (`_check_memory` runs first in `post`, `read`, `watch`, `status --agent`, `flush`): this is the owner's requirement, so do not move it to a timer. The timed write (`--checkpoint-minutes`) is the daemon's own tick and exists to bound what a power cut loses, or a kill that takes the keeper too.
- **Stopping.** No graceful path skips the write, and every path with someone to ask asks. `stop` needs the owner's yes (exit 77 without a terminal). Ctrl+C and Ctrl+Break in the daemon's terminal ask the same question before anything is written. Where the cause will not wait, the daemon writes first and asks second: a kill signal at a terminal starts the write and then asks with a 10-second default of yes (`confirm_after_signal`); a closed console window gets step 1 (`window_closed`, Windows allows about five seconds) and the question is asked by `mailcache.py closed` in a new console window; a Windows logoff or shutdown reaches the hidden window of `_SessionWatch`, which registers a shutdown block reason, writes, and lets the main loop compress and exit. That window exists because a process with `user32.dll` loaded, which `ctypes` loads, gets no console event for logoff or shutdown. The logoff path is tested with the window messages only, never with a real logoff. A hard kill leaves the daemon nothing to run: that case belongs to the keeper.
- **The keeper.** `serve_forever` starts `mailcache.py keep` before it publishes the port. It goes through `keep --detach`, a process that starts the real keeper and exits, so the keeper is nobody's child and `taskkill /F /T` on the daemon misses it (it also asks for `CREATE_BREAKAWAY_FROM_JOB`). The keeper blocks on a pipe whose other end the daemon holds, so the end of the pipe is the end of the daemon. A clean flag in the shared memory, set by `shutdown`, `window_closed`, and `drop_memory`, tells it that nothing is left to do. Otherwise `_take_over` claims the mailbox with `role: finishing` and has `recover_memory` write the unwritten records to `parallel.md` (to `parallel.md.next` if one is waiting, and never a record that a pending file already holds). Then it asks: on Windows through `mailcache.py closed --reason killed` in a new console window; on Linux at the daemon's terminal, but only if `_terminal_in_use` finds no other program on it; otherwise it says that nobody can be asked and compresses. `_check_keeper`, run from `tick`, replaces a keeper that is gone. When nobody was left to do any of this, the next `serve` finds the stale `mailcache.json` (`claim` keeps it as `left_behind`), `recover_left_behind` takes what Linux still has in `/dev/shm`, and `cmd_serve` says what is lost. A power cut, a crash of the machine, or a kill of both processes cannot be asked about by anything: keep the docs saying so.
- **Transport.** Loopback TCP on an ephemeral port; port, pid, host, a random token, the name of the shared memory, and the `role` are in `<mailbox>/mailcache.json`. Frames are a length-prefixed JSON header plus a raw payload.

## Source-to-target mapping (`scripts/init_pairing.py`)

- `paired.md` is copied to `<target>/.cache/paired.md`. Relative links in `paired.md` do not resolve from there.
- `skills/paired-programming/` is installed to both `.agents/skills/paired-programming/` (Codex, Antigravity) and `.claude/skills/paired-programming/` (Claude Code) by `rmtree` then `copytree`. Every file in the source directory ships, and local edits in the target are discarded.
- Links inside skill files resolve from the installed location, three directories below the target root, not from this repo's layout.
- `<PROJECT>_AGENT_CACHE` is replaced with `--env-var` in the two templates only. Installed `SKILL.md` and `paired.md` keep the literal placeholder.
- `--write-rules` idempotence checks for a Markdown heading line starting with `## Shared Mailbox` outside fenced code blocks (so inline prose quoting the heading does not prevent appending). Both templates must keep the heading `## Shared Mailbox (Auto-Listen on Startup)`, and an existing block is never rewritten, so template edits do not reach already-bootstrapped repos (the skill and `paired.md` do refresh on re-run).
- The templates hard-code the install paths (`.agents/skills/...`, `.claude/skills/...`). Change them together with the path list in `init_pairing.py`.

## Script invariants

The four helpers under `skills/paired-programming/scripts/` are deliberately standalone single files: stdlib only, no shared module, no imports between them, because they run inside arbitrary target repos under whatever Python each agent tool finds. Keep them that way. The cost is duplicated definitions that must change together:

- Agent ID regex `^[a-z][a-z0-9_-]*$`: `watch_mailbox.py`, `post_message.py`, and `mailcache.py`. `mailcache.py` also limits its length (`MAX_AGENT_ID`) and refuses the reserved ID `all`.
- Message types (`VALID_TYPES`) and the header written by a post (`paired.md` section 2.2), including the rule that each header field is forced onto one line: `post_message.py` and `cmd_post` in `mailcache.py`. `mailcache.py post` accepts every `post_message.py` argument (with `--read-through` optional, plus `--fyi`). Both enforce 4 KiB (`message`) / 16 KiB (other types) caps by default (exit 65).
- Mailbox filename `YYYYMMDDTHHMMSSZ-<type>-<agent>.md`: produced by `post_message.py` (`strftime` plus `VALID_TYPES`), matched by `TIMESTAMP_MD_RE` in `watch_mailbox.py`, specified in `paired.md` section 2.1. The watcher silently skips names that do not match.
- Size caps: `MAX_CHAT_BYTES` (4 KiB) / `MAX_MESSAGE_BYTES` (16 KiB) in `post_message.py` and `DEFAULT_MAX_CHAT_KB` (4) / `DEFAULT_MAX_MESSAGE_KB` (16) in `mailcache.py` must change together.
- RAM-mailbox marker names: `DAEMON_MAILBOX_MARKERS` in `post_message.py` and `watch_mailbox.py` must list what `mailcache.py` creates (`STATE_NAME`, `LOG_NAME`, the codec extensions, `.next`, `INDEX_NAME`).

Exit codes are part of the contract with agents: `watch_mailbox.py` exits 0 when new files appear (it exits instead of looping, and that exit is what wakes the agent, which then rearms it), 1 for `--once` with nothing new, 76 when a live watcher already holds that agent ID, 78 when the directory is a RAM mailbox (`post_message.py` too). `gpu_lease.py` exits 75 when the lease is occupied or deferred for unmanaged GPU load, otherwise the child's return code. `mailcache.py` exits 0 done, 1 nothing found, 2 wrong arguments (argparse), 65 input rejected, 69 daemon not running or stopped, 70 internal error, 75 busy, 76 already running (daemon or watcher), 77 needs the owner's confirmation, 78 configuration (codec mismatch, mailbox not gitignored).

The docs promise these safety properties, so code changes must preserve them:

- Exclusive creation (`open(..., "x")`) for mailbox files, and temp file plus `os.replace` for JSON metadata.
- Token-checked lease release, and fail closed: nothing ever breaks a stale lock, so a hard-killed holder leaves `locks/gpu` for a human to clear.
- Watcher output (`mailcache.py watch` headlines and small inlined bodies) and `mailcache.py read` / `join` bodies may carry sender-chosen text, always inside `UNTRUSTED DATA` blocks (with control chars/ANSI escapes stripped from headlines, `(message text) ` prefixed onto fence-like body lines after every line break `str.splitlines` knows, and `watch --ids-only` available), and are never executed. `watch_mailbox.py` prints filenames/paths only unless `--print-body` is passed (in which case bodies are also labelled `UNTRUSTED DATA` and never executed).
- `host` is recorded in watcher, lease, and daemon metadata so PID liveness is checked only on the matching host.
- Explicit `encoding="utf-8"` and `newline="\n"` on every read and write. Windows is the primary platform (`_pid_alive` has a `ctypes` branch for it).
- `mailcache.py`: `parallel.md` is on disk before compression starts and is deleted only after the compressed frame has been read back intact; only messages already in the verified log are ever evicted from RAM; log records are framed by byte length so message text cannot forge a record boundary.
- `mailcache.py` (`parallel.md.index`): the index is strictly a cache. Any log that reads without it reads with it regardless of what the index contains (offsets checked against frame magic, non-matching/recompressed ranges collapsed to one member, and failed indexed reads rebuilt or retried from byte 0); an unwritable index never fails a delivery or a log write, cleans up `.tmp`, warns the owner once, and pays the retry wait at most once per failure streak; loaded cursors are held to the newest message.
- `mailcache.py` and its keeper: a message counts only once the end mark has passed all of it, and the mark for "in a file" moves only after that file is written, so the keeper never writes half a message and never leaves one out. It never reads from a terminal that another program is using. The name of the shared memory is deleted on every way out that leaves no message in RAM only (`drop_memory`) and by whoever recovers it. A compressor that a killed run left running is waited for (`_clear_leftover_frame`) before another one writes `parallel.md.frame`.
- `mailcache.py` on Windows: replacing or deleting a file that another process has open fails, so those calls go through `_retry`; and an interactive daemon re-enables Ctrl+C, which a launcher may have disabled for its children. `isatty()` is also true for `NUL` there, so whether there is someone to ask is decided by `_at_terminal`, never by `isatty()` alone. Output that is not a terminal ends its lines with `\n` (set in `main`), so `ID=$(... post ...)` in Git Bash is the ID without a `\r`.
- `mailcache.py`: a question that something else is waiting on always has a time limit and a default of yes (`_ask_within`), so it can delay a write but never prevent one. Helper programs run through `_TOOL_SPAWN`, without a console and in their own session, so a Ctrl+C in the daemon's terminal cannot kill a compression. Files the daemon creates are owner-only (`_open_private`); on Windows the folder's permissions apply instead.

# Project Pairing Bootstrap (Claude Code)

## Shared Mailbox (Auto-Listen on Startup)

On startup, resume, or compaction, resolve `PAIRKIT_AGENT_CACHE` or the primary checkout's `.cache/` across worktrees. Check for any pause/shutdown notice, read `paired.md` and the latest effective contract there, start or verify **one** quiet background watcher for your unique session writer ID **before** scanning unread messages from your `Read through` cursor, and stop all watchers and timers on shutdown. If the mailbox contains `mailcache.json` or `parallel.md*`, it is a RAM mailbox: use `mailcache.py` (see the skill) instead of message files, and never stop its daemon without asking the human owner.

Follow [AGENTS.md](AGENTS.md) and `.claude/skills/paired-programming/SKILL.md` for pairing rules, scripts, and repository conventions.

Writer IDs and the exact connect command for this checkout are in the `This checkout` section of [AGENTS.md](AGENTS.md).
