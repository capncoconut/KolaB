#!/usr/bin/env python3
"""Bootstrap any project folder for auto-listening paired programming across Claude Code, Codex, and Antigravity.

Actions:
1. Creates `<target>/.cache/` and copies `paired.md` into it (checking `.gitignore`).
2. Installs `skills/paired-programming/` into both `<target>/.agents/skills/paired-programming/`
   (Codex & Antigravity) and `<target>/.claude/skills/paired-programming/` (Claude Code).
3. With `--write-rules`, creates or idempotently appends the minimal always-on startup block
   to `<target>/AGENTS.md` and `<target>/CLAUDE.md` so every session listens on startup.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path


def _render_template(src: Path, env_var: str) -> str:
    return src.read_text(encoding="utf-8").replace("<PROJECT>_AGENT_CACHE", env_var)


def _check_or_update_gitignore(target: Path, ensure: bool) -> bool:
    gi = target / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    lines = [ln.strip() for ln in existing.splitlines()]
    if any(ln in (".cache", ".cache/", "/.cache", "/.cache/") for ln in lines):
        return True
    if ensure:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        gi.write_text(existing + prefix + ".cache/\n", encoding="utf-8", newline="\n")
        return True
    return False


def _install_skill(src_skill: Path, dst_skill: Path) -> None:
    if dst_skill.exists():
        shutil.rmtree(dst_skill)
    shutil.copytree(src_skill, dst_skill)


def _is_shared_mailbox_heading(raw_line: str) -> bool:
    line = raw_line.rstrip()
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    return stripped == "## Shared Mailbox" or stripped.startswith("## Shared Mailbox ")


def _fence_marker(raw_line: str) -> str | None:
    line = raw_line.rstrip()
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return None
    for ch in ("`", "~"):
        if stripped.startswith(ch * 3):
            n = len(stripped) - len(stripped.lstrip(ch))
            rest = stripped[n:]
            if ch == "`" and "`" in rest:
                return None  # inline triple-backtick code span, not a fenced block
            return ch * n
    return None


def _has_shared_mailbox_heading(text: str) -> bool:
    lines = text.lstrip("\ufeff").splitlines()
    fence: str | None = None
    for raw in lines:
        if fence is None:
            opened = _fence_marker(raw)
            if opened is not None:
                fence = opened
                continue
            if _is_shared_mailbox_heading(raw):
                return True
        else:
            line = raw.rstrip()
            stripped = line.lstrip(" ")
            if len(line) - len(stripped) <= 3 and stripped.startswith(fence) and stripped.strip(fence[0]) == "":
                fence = None
    if fence is not None:
        # Unclosed fence: do not hide a real heading that appears later in the file.
        return any(_is_shared_mailbox_heading(raw) for raw in lines)
    return False


def _upsert_rule(dest: Path, block: str) -> str:
    if not dest.exists():
        dest.write_text(block, encoding="utf-8", newline="\n")
        return "created"
    cur = dest.read_text(encoding="utf-8-sig")
    if _has_shared_mailbox_heading(cur):
        return "unchanged (already contains Shared Mailbox block)"
    dest.write_text(cur.rstrip("\n") + "\n\n" + block, encoding="utf-8", newline="\n")
    return "appended"


def main() -> int:
    ap = argparse.ArgumentParser(description="Bootstrap a repository for multi-agent paired programming.")
    ap.add_argument("target_repo", type=Path, help="Path to the primary checkout of the target repository.")
    ap.add_argument(
        "--env-var",
        default="PAIR_AGENT_CACHE",
        help="Environment variable name used across worktrees to locate `.cache/` (default: PAIR_AGENT_CACHE).",
    )
    ap.add_argument("--ensure-gitignore", action="store_true", help="Append `.cache/` to target `.gitignore` if missing.")
    ap.add_argument("--write-rules", action="store_true", help="Create or append minimal startup blocks in AGENTS.md and CLAUDE.md.")
    args = ap.parse_args()

    pair_root = Path(__file__).resolve().parents[1]
    target = args.target_repo.resolve()
    if not target.is_dir():
        print(f"ERROR: Target directory does not exist: {target}", file=sys.stderr)
        return 1

    ignored = _check_or_update_gitignore(target, ensure=args.ensure_gitignore)
    if not ignored:
        print(
            f"WARNING: `.cache/` is not listed in {target / '.gitignore'}. "
            "Re-run with --ensure-gitignore or add `.cache/` manually before posting mailbox files.",
            file=sys.stderr,
        )

    cache_dir = target / ".cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pair_root / "paired.md", cache_dir / "paired.md")

    src_skill = pair_root / "skills" / "paired-programming"
    for rel in (Path(".agents/skills/paired-programming"), Path(".claude/skills/paired-programming")):
        _install_skill(src_skill, target / rel)

    agents_block = _render_template(pair_root / "templates" / "AGENTS.md", args.env_var)
    claude_block = _render_template(pair_root / "templates" / "CLAUDE.md", args.env_var)

    print(f"Installed paired.md -> {cache_dir / 'paired.md'}")
    print(f"Installed skill     -> {target / '.agents/skills/paired-programming/SKILL.md'}")
    print(f"Installed skill     -> {target / '.claude/skills/paired-programming/SKILL.md'}")

    if args.write_rules:
        st_a = _upsert_rule(target / "AGENTS.md", agents_block)
        st_c = _upsert_rule(target / "CLAUDE.md", claude_block)
        print(f"AGENTS.md: {st_a}")
        print(f"CLAUDE.md: {st_c}")
    else:
        print("\nPass --write-rules to add the minimal startup blocks automatically, or paste templates/AGENTS.md and templates/CLAUDE.md.")
    print(
        "\nOptional RAM mailbox (messages in a fixed RAM allocation, one compressed log on disk instead of a file per message).\n"
        "Start it yourself in a terminal you keep open, before the agents start:\n"
        f"  python {target / '.claude/skills/paired-programming/scripts/mailcache.py'} serve --cache-dir {cache_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
