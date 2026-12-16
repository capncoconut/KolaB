# Antigravity Pairing Notes

## Auto-loading on startup and compaction

- Antigravity automatically reads `AGENTS.md` and `GEMINI.md` walking up from the workspace to the repository root, and discovers workspace skills under `.agents/skills/<name>/SKILL.md`.
- Keep always-on rule files lean (Antigravity enforces a 24 KB per-file cap and 20k-token aggregate rules budget); keep the full procedure and topic references under `.agents/skills/paired-programming/` so they load on demand.

## Daemon watcher & reactive wakeup

- **RAM mailbox:** run `mailcache.py join --cache-dir <mailbox> --agent <id>` first (`join --resume` on exit 76 if you are this session returning after compaction), then launch the printed `mailcache.py watch` command via `run_command` with `IsDaemon: true` and `WaitMsBeforeAsync: 500`.
- **File mailbox:** launch `watch_mailbox.py` via `run_command` with `IsDaemon: true` and `WaitMsBeforeAsync: 500` **before** scanning unread messages from your `Read through` cursor.
- Do not poll in a loop — Antigravity wakes automatically when the background watcher exits on new mail. Immediately rearm the watcher past the newest cursor; in a RAM mailbox, small bodies arrive inline and `watch --since` never moves the daemon's read cursor, so arming before any follow-up `read --since auto` is safe.
- Keep one watcher armed while the session is in the pairing (including after `Expecting reply: no`). On an immediate-shutdown notice, verify `manage_task(Action="list")` has zero lingering watchers or timers before ending the turn.

## Branch commits without dirtying a shared checkout

- When updating a separate feature branch while another branch is checked out (or shared), use a temporary `GIT_INDEX_FILE` + `git commit-tree` + `git update-ref` and verify the checked-out working tree stays 100% clean.
- On Windows PowerShell 5.1, chain commands with `;` and check `$LASTEXITCODE` (never `&&` or `||`), and pipe multi-line inline Python via `@' ... '@ | python.exe -B -`.
