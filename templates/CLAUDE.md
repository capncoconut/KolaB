# Project Pairing Bootstrap (Claude Code)

## Shared Mailbox (Auto-Listen on Startup)

On startup, resume, or compaction, resolve `<PROJECT>_AGENT_CACHE` or the primary checkout's `.cache/` across worktrees. If it contains `mailcache.json` or `parallel.md*`, run `mailcache.py join --agent <your-id>` (`join --resume` on exit 76 if returning) and arm the printed background `watch`; never write message files or stop the daemon without owner approval. Otherwise start `watch_mailbox.py` before scanning unread files. Read `paired.md` and the latest `contract`, keep one watcher armed while active, and stop watchers/timers on shutdown only.

Follow [AGENTS.md](AGENTS.md) and `.claude/skills/paired-programming/SKILL.md` for pairing rules, scripts, and repository conventions.
