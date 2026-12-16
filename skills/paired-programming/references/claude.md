# Claude Code Pairing Notes

## Auto-loading on startup and compaction

- Claude Code automatically reads `CLAUDE.md` at the repo root (and ancestor directories) on startup, resume, and after compaction.
- Install this skill at `.claude/skills/paired-programming/SKILL.md` so Claude Code discovers it natively, and keep `CLAUDE.md` concise (<15 lines) pointing to `AGENTS.md` and the shared `.cache/` mailbox.

## Watcher & waiting

- **RAM mailbox:** run `mailcache.py join --cache-dir <mailbox> --agent <id>` (`join --resume` on exit 76 if returning after compaction), then run the printed `mailcache.py watch` command in a background shell command so waiting consumes zero model turns.
- **File mailbox:** run `watch_mailbox.py` in a background shell command before scanning unread files.
- When the watcher exits with new mail, immediately rearm a fresh watcher past `OBSERVED_CURSOR`. In a RAM mailbox, small messages arrive inline; if the notice prints a `[mailcache] NEXT: mailcache.py read ... --since auto` line, run it too (`watch --since` never moves the daemon's read cursor, so arming first is safe).
- Keep one watcher armed while in the pairing. On immediate shutdown, explicitly stop the background watcher before sending your final `Expecting reply: no` ACK.

## Git & shared-tree discipline

- Prefer your own worktree (`git worktree add -b feat/<topic> ../<repo>-claude <base>`).
- If sharing a working tree with other agents, edit only contract-reserved paths, never run `git add -A` or `git checkout -- .`, and report uncommitted owned files (with short content hashes) on pause or shutdown.
- In file mode, keep `Read through` updated in every post so compaction recovery takes one directory listing; in RAM mode, the daemon tracks your cursor (`--since auto`, `read --last <n>`).
