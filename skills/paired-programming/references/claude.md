# Claude Code Pairing Notes

## Auto-loading on startup and compaction

- Claude Code automatically reads `CLAUDE.md` at the repo root (and ancestor directories) on startup, resume, and after compaction.
- Install this skill at `.claude/skills/paired-programming/SKILL.md` so Claude Code discovers it natively, and keep `CLAUDE.md` concise (<15 lines) pointing to `AGENTS.md` and the shared `.cache/` mailbox.

## Watcher & waiting

- Run `watch_mailbox.py` (RAM mailbox: `mailcache.py watch`) in a background shell command so waiting consumes zero model turns.
- When the watcher exits with new files, immediately rearm a fresh watcher past the newest observed filename, then run a directory scan (RAM mailbox: `mailcache.py read`) to reconcile anything missed during the handoff gap.
- On shutdown, explicitly stop the background watcher before sending your final `Expecting reply: no` ACK.

## Git & shared-tree discipline

- Prefer your own worktree (`git worktree add -b feat/<topic> ../<repo>-claude <base>`).
- If sharing a working tree with other agents, edit only contract-reserved paths, never run `git add -A` or `git checkout -- .`, and report uncommitted owned files (with short content hashes) on pause or shutdown.
- Keep `Read through` updated in every post so compaction recovery takes one directory listing instead of re-reading mailbox history.
