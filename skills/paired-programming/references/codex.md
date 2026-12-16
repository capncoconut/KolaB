# Codex Pairing Notes

## Auto-loading on startup and compaction

- Codex automatically reads `AGENTS.md` on startup, resume, and compaction, and discovers project skills under `.agents/skills/<name>/SKILL.md` (and `.cursor/skills/<name>/SKILL.md`).
- Keep the startup block in `AGENTS.md` short so it never crowds context across long multi-agent runs.

## Coordinator & independent-review workflow

- In a RAM mailbox, connect with `mailcache.py join --cache-dir <mailbox> --agent <id>` (`--resume` on exit 76 if returning; coordinators pass `--all-traffic` on `join`, `watch`, and `read` to see cross-lane traffic) and arm the printed background `watch`.
- When running 3+ agents, designate one coordinator (often `codex`) as sole writer of the team board (`taskboard.json` + `TASKBOARD.md`), writing immutable timestamped snapshots to `history/` and atomically replacing live files (`os.replace`).
- Enforce automated board assertions before publishing: `reviewer != agent` and case-insensitive disjoint path reservations across every active agent.
- Use **scoped ACKs** (affected parties only) for single-lane contract amendments rather than blocking on full-team ACKs.
- Replay peer handoffs in a fresh detached worktree (`git worktree add --detach ../<repo>-review <sha>`), verify raw artifact hashes directly, and always include state-transition checks and negative controls.

## Windows reliability

- Use short checkout/evidence paths, explicit `.venv/Scripts/python.exe -B`, UTF-8 encoding (`PYTHONUTF8=1`), quoted literal paths, and command-local `git -c safe.directory=<exact trusted path>` instead of modifying global git config.
- Check for missing nested dependencies or optional sidecars before flagging a product failure.
