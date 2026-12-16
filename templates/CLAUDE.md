# Project Pairing Bootstrap (Claude Code)

## Shared Mailbox (Auto-Listen on Startup)

On startup, resume, or compaction, resolve `<PROJECT>_AGENT_CACHE` or the primary checkout's `.cache/` across worktrees. Check for pause/shutdown notices and read `paired.md` and the latest `contract`. If `mailcache.json` or `parallel.md*` exists, run `python -B .claude/skills/paired-programming/scripts/mailcache.py join --cache-dir <mailbox> --agent <your-id>` (`--resume` on exit 76 if returning) and arm the printed `watch`; never write message files or stop the daemon without owner approval. Otherwise start `watch_mailbox.py` before scanning. Keep one watcher armed; stop watchers/timers on shutdown only.

Follow [AGENTS.md](AGENTS.md) and `.claude/skills/paired-programming/SKILL.md` for pairing rules, scripts, and repository conventions.
