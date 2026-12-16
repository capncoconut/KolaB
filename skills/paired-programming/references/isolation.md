# Isolation, Git, and Windows Hygiene Reference

## Worktrees and evidence directories

- **One checkout/worktree per agent:** Prefer `git -C <repo> worktree add -b feat/<topic> ../<repo>-<agent> <base>` (or separate checkouts sharing objects with independent indexes). Verify your git index and writable root before editing.
- **One fresh output directory per attempt:** Put run outputs in fresh gitignored `evidence/<attempt>/` folders — never overwrite a baseline or reuse another agent's in-progress directory as a frozen input.
- **One shared mailbox path:** Gitignored directories are not copied into new worktrees. Always resolve and use the single primary checkout's `.cache/` (or `<PROJECT>_AGENT_CACHE`); never create a second `.cache/` inside a worktree. If you cannot reach it, tell the human owner.

## If forced to share one working tree

Contract path ownership is your only barrier:

- Stage explicit paths only (`git add path/a.py path/b.py`), or commit onto your feature branch using a temporary `GIT_INDEX_FILE` + `git commit-tree` + `git update-ref` so another agent's uncommitted edits are never swept in.
- Never run `git add -A`, `git add .`, `git commit -a`, or `git checkout -- .`.

## Windows and cross-platform reliability

- Keep worktree and evidence paths short (avoid 260-character path failures).
- Invoke the exact project Python executable (for example `.venv/Scripts/python.exe -B`) and explicit UTF-8 (`encoding="utf-8"`, `newline="\n"`, `PYTHONUTF8=1`).
- Quote literal paths; in Windows PowerShell 5.1, use `;` with `$LASTEXITCODE` checks instead of `&&` / `||`.
- Use per-command `git -c safe.directory=<exact trusted path>` rather than modifying global Git config.
- Before reporting a product regression, check for a missing nested dependency, sidecar, or environment path.

## Merges

Merge only after direct human-owner approval in your own session:

```bash
git -C <repo> merge --ff-only feat/<topic>
git -C <repo> worktree remove ../<repo>-<agent>
```
