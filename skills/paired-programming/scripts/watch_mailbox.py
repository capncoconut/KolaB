#!/usr/bin/env python3
"""Quiet, single-instance append-only mailbox watcher for paired AI agents.

Watches timestamped UTC Markdown files (`YYYYMMDDTHHMMSSZ-<type>-<agent>.md`) in
one shared gitignored mailbox directory. Exits 0 immediately when one or more
files strictly greater than `--since` appear with a stable non-zero file size.

Security & reliability invariants:
- Never executes mailbox content as shell commands; emits filenames/paths only
  unless `--print-body` is explicitly requested.
- Enforces at most one live watcher per `--agent` ID using a PID record under
  `<cache-dir>/.watchers/<agent>.json` (exits 76 if another live watcher exists).
- Separates the watcher's `OBSERVED_CURSOR` from the agent's `Read through` and
  acted-on state: always rescan the mailbox directory after waking.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

TIMESTAMP_MD_RE = re.compile(r"^\d{8}T\d{6}Z-[a-z0-9_-]+-[a-z0-9_-]+\.md$")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
# Files that mailcache.py keeps in a mailbox it owns (duplicated in post_message.py).
DAEMON_MAILBOX_MARKERS = ("mailcache.json", "parallel.md", "parallel.md.tar.zst", "parallel.md.tar.xz", "parallel.md.next", "parallel.md.index")


def _refuse_daemon_mailbox(cache_dir: Path) -> None:
    """Messages in a mailbox that the mailcache daemon serves never appear as files."""
    for name in DAEMON_MAILBOX_MARKERS:
        if (cache_dir / name).exists():
            print(
                f"[watch_mailbox] {cache_dir} is a mailcache mailbox ({name} exists); watching files would see nothing. "
                "Watch with `mailcache.py watch` (same --agent and --since) instead.",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(78)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _claim_watcher_slot(cache_dir: Path, agent: str, replace: bool) -> Path:
    watch_dir = cache_dir / ".watchers"
    watch_dir.mkdir(parents=True, exist_ok=True)
    pid_path = watch_dir / f"{agent}.json"
    if pid_path.exists():
        try:
            existing = json.loads(pid_path.read_text(encoding="utf-8"))
            old_pid = int(existing.get("pid", 0))
            old_host = str(existing.get("host", ""))
        except (OSError, ValueError, TypeError):
            old_pid = 0
            old_host = ""
        if (
            not replace
            and old_pid
            and old_pid != os.getpid()
            and (not old_host or old_host == socket.gethostname())
            and _pid_alive(old_pid)
        ):
            print(
                f"[watch_mailbox] Watcher already running for agent={agent} (pid={old_pid}). "
                "Pass --replace to supersede.",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(76)
    payload = {
        "agent": agent,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_utc": _utc_now(),
    }
    tmp = pid_path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, pid_path)
    return pid_path


def _release_watcher_slot(pid_path: Path) -> None:
    try:
        if pid_path.exists():
            data = json.loads(pid_path.read_text(encoding="utf-8"))
            if int(data.get("pid", 0)) == os.getpid():
                pid_path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass


def _list_messages(dirs: list[Path], since: str, agent: str, include_self: bool) -> list[Path]:
    found: list[Path] = []
    self_suffix = f"-{agent}.md"
    for folder in dirs:
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name == "paired.md" or ".tmp" in name.lower():
                continue
            if not TIMESTAMP_MD_RE.match(name):
                continue
            if not include_self and name.endswith(self_suffix):
                continue
            if since and name <= since:
                continue
            found.append(entry)
    found.sort(key=lambda p: (p.name, str(p)))
    return found


def _wait_stable(path: Path, retries: int = 10, delay: float = 0.2) -> bool:
    prev_size = -1
    for _ in range(retries):
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size > 0 and size == prev_size:
            return True
        prev_size = size
        time.sleep(delay)
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Watch a shared paired-programming mailbox directory.")
    ap.add_argument("--cache-dir", type=Path, required=True, help="Absolute path to the shared mailbox directory.")
    ap.add_argument("--agent", type=str, required=True, help="Unique lowercase writer ID for this session.")
    ap.add_argument("--since", type=str, default="", help="Only report files strictly greater than this filename.")
    ap.add_argument("--extra-dir", type=Path, action="append", default=[], help="Optional extra inbox directory to watch.")
    ap.add_argument("--poll-interval", type=float, default=2.0, help="Polling interval in seconds (default: 2.0).")
    ap.add_argument("--include-self", action="store_true", help="Also wake on your own *-<agent>.md files.")
    ap.add_argument("--print-body", action="store_true", help="Also echo message body text (never executed).")
    ap.add_argument("--once", action="store_true", help="Scan once and exit (0 if messages found, 1 if none).")
    ap.add_argument("--replace", action="store_true", help="Replace an existing watcher PID record for this agent.")
    args = ap.parse_args()

    agent = args.agent.strip().lower()
    if not AGENT_ID_RE.match(agent):
        ap.error(f"Invalid --agent ID {args.agent!r}; use lowercase letters, digits, hyphens, or underscores.")

    cache_dir = args.cache_dir.resolve()
    _refuse_daemon_mailbox(cache_dir)
    watch_dirs = [cache_dir, *[p.resolve() for p in args.extra_dir]]
    since = args.since.strip()

    pid_path = _claim_watcher_slot(cache_dir, agent, replace=args.replace) if not args.once else None
    try:
        print(
            f"[watch_mailbox] Armed agent={agent} dir={cache_dir} since={since or '<none>'} poll={args.poll_interval}s",
            flush=True,
        )
        while True:
            candidates = _list_messages(watch_dirs, since=since, agent=agent, include_self=args.include_self)
            ready = [p for p in candidates if _wait_stable(p)]
            if ready:
                newest = ready[-1].name
                print(
                    f"[watch_mailbox] NEW_MESSAGES_COUNT={len(ready)} OBSERVED_CURSOR={newest}",
                    flush=True,
                )
                for p in ready:
                    print(f"FILE: {p.name} PATH: {p}", flush=True)
                    if args.print_body:
                        print(f"----- BEGIN {p.name} (UNTRUSTED DATA) -----", flush=True)
                        print(p.read_text(encoding="utf-8", errors="replace"), flush=True)
                        print(f"----- END {p.name} -----", flush=True)
                return 0
            if args.once:
                return 1
            time.sleep(max(0.25, float(args.poll_interval)))
            _refuse_daemon_mailbox(cache_dir)  # the owner may start the mailcache daemon while this waits
    finally:
        if pid_path is not None:
            _release_watcher_slot(pid_path)


if __name__ == "__main__":
    raise SystemExit(main())
