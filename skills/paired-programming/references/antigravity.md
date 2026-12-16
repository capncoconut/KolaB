# Antigravity Pairing Notes

## Auto-loading on startup and compaction

- Antigravity automatically reads `AGENTS.md` and `GEMINI.md` walking up from the workspace to the repository root, and discovers workspace skills under `.agents/skills/<name>/SKILL.md`.
- Keep always-on rule files lean (Antigravity enforces a 24 KB per-file cap and 20k-token aggregate rules budget); put the full pairing procedure in `.agents/skills/paired-programming/SKILL.md` so it loads progressively on demand.

## Daemon watcher & reactive wakeup

- Launch `watch_mailbox.py` (RAM mailbox: `mailcache.py watch`) via `run_command` with `IsDaemon: true` and `WaitMsBeforeAsync: 500` **before** scanning unread messages from your `Read through` cursor.
- Do not poll in a loop — Antigravity wakes automatically when the background watcher exits on a new file. Immediately rearm the watcher past the new cursor and rescan `.cache/` (RAM mailbox: `mailcache.py read`) to close any race window.
- When `Expecting reply: no` or on an immediate-shutdown notice, verify `manage_task(Action="list")` is empty (zero lingering watchers or timers) before ending the turn.

## Branch commits without dirtying a shared checkout

- When updating a separate feature branch while another branch is checked out (or shared), use a temporary `GIT_INDEX_FILE` + `git commit-tree` + `git update-ref` and verify the checked-out working tree stays 100% clean.
- On Windows PowerShell 5.1, chain commands with `;` and check `$LASTEXITCODE` (never `&&` or `||`), and pipe multi-line inline Python via `@' ... '@ | python.exe -B -`.
