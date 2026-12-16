#!/usr/bin/env python3
"""Append-only mailbox writer with exclusive file creation and UTC collision avoidance.

Guarantees:
- Verifies the target mailbox directory is gitignored (unless `--skip-gitignore-check`).
- Takes the filename timestamp from the UTC system clock (`YYYYMMDDTHHMMSSZ`).
- Uses exclusive creation (`open(..., "x")`) and advances by +1s on same-second collisions
  so an existing mailbox file is never overwritten.
- Refuses a post that is too large (exit 65): bulk belongs in a file, and the post names its path.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

VALID_TYPES = ("contract", "message", "handoff", "review", "study")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
# The largest post, header included. The same limits `mailcache.py serve` starts with; here no flag raises them,
# because in file mode there is no process the human owner runs that could hold a setting.
MAX_CHAT_BYTES = 4 * 1024  # type `message`
MAX_MESSAGE_BYTES = 16 * 1024  # every other type
# Files that mailcache.py keeps in a mailbox it owns (duplicated in watch_mailbox.py).
DAEMON_MAILBOX_MARKERS = ("mailcache.json", "parallel.md", "parallel.md.tar.zst", "parallel.md.tar.xz", "parallel.md.next", "parallel.md.index")


def _refuse_daemon_mailbox(cache_dir: Path) -> None:
    """A file posted into a mailbox that the mailcache daemon serves would reach nobody."""
    for name in DAEMON_MAILBOX_MARKERS:
        if (cache_dir / name).exists():
            print(
                f"ERROR: {cache_dir} is a mailcache mailbox ({name} exists); no file was written. "
                "Post with `mailcache.py post` (same arguments) instead.",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(78)


def _check_gitignored(cache_dir: Path) -> None:
    try:
        top = subprocess.run(
            ["git", "-C", str(cache_dir.parent), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError:
        return
    if top.returncode != 0:
        return
    repo_root = Path(top.stdout.strip())
    chk = subprocess.run(
        ["git", "-C", str(repo_root), "check-ignore", "-q", str(cache_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if chk.returncode != 0:
        raise SystemExit(
            f"ERROR: Mailbox directory {cache_dir} is NOT gitignored in {repo_root}. "
            "Add it to .gitignore before writing mailbox files."
        )


def main() -> int:
    ap = argparse.ArgumentParser(description="Write an append-only paired-programming mailbox file safely.")
    ap.add_argument("--cache-dir", type=Path, required=True, help="Absolute path to the shared gitignored mailbox.")
    ap.add_argument("--from", dest="sender", required=True, help="Unique lowercase writer ID for this session.")
    ap.add_argument("--to", dest="recipient", required=True, help="Recipient agent ID or 'all'.")
    ap.add_argument("--type", dest="msg_type", choices=VALID_TYPES, default="message")
    ap.add_argument("--subject", required=True, help="One-line subject.")
    ap.add_argument("--repo-state", required=True, help="e.g. 'myrepo feat/foo at abc1234 (clean)'.")
    ap.add_argument("--read-through", required=True, help="Newest peer filename read, or 'none'.")
    ap.add_argument("--expecting-reply", choices=("yes", "no"), required=True)
    ap.add_argument("--blocking", choices=("yes", "no"), default=None, help="Only used when --expecting-reply=yes.")
    ap.add_argument("--body", default=None, help="Inline Markdown body text.")
    ap.add_argument("--body-file", type=Path, default=None, help="UTF-8 Markdown file containing body text.")
    ap.add_argument("--skip-gitignore-check", action="store_true", help="Skip git check-ignore verification.")
    args = ap.parse_args()

    sender = args.sender.strip().lower()
    if not AGENT_ID_RE.match(sender):
        ap.error(f"Invalid --from ID {args.sender!r}; use lowercase letters, digits, hyphens, or underscores.")
    if args.body is None and args.body_file is None:
        ap.error("Provide either --body or --body-file.")
    if args.body is not None and args.body_file is not None:
        ap.error("Provide only one of --body or --body-file.")

    body_text = args.body_file.read_text(encoding="utf-8") if args.body_file is not None else args.body
    body_text = body_text.strip()

    cache_dir = args.cache_dir.resolve()
    _refuse_daemon_mailbox(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_gitignore_check:
        _check_gitignored(cache_dir)

    def one_line(text: str) -> str:  # a line break in a header field would read as another header line
        return " ".join(text.split())

    lines = [
        f"# {sender} to {one_line(args.recipient)}: {one_line(args.subject)}",
        "",
        f"- **Repo / branch:** {one_line(args.repo_state)}",
        f"- **Read through:** `{one_line(args.read_through)}`",
        f"- **Expecting reply:** {args.expecting_reply}",
    ]
    if args.expecting_reply == "yes":
        lines.append(f"- **Blocking:** {args.blocking or 'no'}")
    lines.extend(["", body_text, ""])
    content = "\n".join(lines)
    size = len(content.encode("utf-8"))
    limit = MAX_CHAT_BYTES if args.msg_type == "message" else MAX_MESSAGE_BYTES
    if size > limit:
        print(
            f"ERROR: No file was written: this {args.msg_type} is {size} bytes with its header, and a post of that type "
            f"may be at most {limit // 1024} KiB. Put bulky tables, logs and raw output in your evidence/<attempt>/ "
            "directory and post the path.",
            file=sys.stderr,
            flush=True,
        )
        return 65

    base_dt = datetime.now(timezone.utc)
    for offset_s in range(30):
        stamp = (base_dt + timedelta(seconds=offset_s)).strftime("%Y%m%dT%H%M%SZ")
        dest = cache_dir / f"{stamp}-{args.msg_type}-{sender}.md"
        try:
            with dest.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            print(str(dest), flush=True)
            return 0
        except FileExistsError:
            continue

    print("ERROR: Could not allocate a unique UTC filename after 30 retries.", file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
