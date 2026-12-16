#!/usr/bin/env python3
"""Measure what the delivery rules save. Not a test: `unittest` does not collect this file.

    python -B tests/measure_delivery.py [--capacity-mb 100] [--skip-write]

Part 1 replays one fixed script of posts among three agents against a real
daemon, through the real commands, twice:

- "as before": every agent is woken by every message, its watcher lists IDs,
  and it then reads (`watch --all-traffic --ids-only`, `read --all-traffic`).
  An acknowledgement is an ordinary message, and every post names its
  `Read through` cursor, as the protocol asked then.
- "now": the defaults. A message goes to the agents it names, an
  acknowledgement is posted with `--fyi`, a watcher wakes with headlines and
  with the text when it is short, and reads only when the notice says so.

For each agent it prints how often it was woken and how many bytes the mailbox
commands wrote to its standard output, which is what enters its context.

Part 2 fills a daemon until the next agent check writes the log, and times that
write at zstd level 19 and at the level a daemon uses when none is given.

The message text is made up (words drawn with a fixed seed). The figures say
how the two ways of delivering compare on this script, not what a real session
costs.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or ROOT / "skills" / "paired-programming" / "scripts").resolve()
SCRIPT = SCRIPTS / "mailcache.py"
AGENTS = ("a", "b", "c")

# (sender, recipients, type, expecting reply, bytes of text, is an acknowledgement)
POSTS = [
    ("a", "all", "contract", "yes", 3000, False),
    ("b", "a", "message", "no", 60, True),
    ("c", "a", "message", "no", 60, True),
    ("a", "b", "message", "no", 1200, False),
    ("a", "c", "message", "no", 1200, False),
    ("b", "a", "message", "yes", 400, False),
    ("a", "b", "message", "no", 500, False),
    ("c", "a", "handoff", "yes", 1500, False),
    ("a", "c", "review", "no", 2500, False),
    ("c", "a", "message", "no", 60, True),
    ("b", "a", "handoff", "yes", 1800, False),
    ("a", "b", "review", "no", 800, False),
    ("b", "a", "message", "no", 60, True),
    ("c", "a", "handoff", "yes", 900, False),
    ("a", "c", "review", "no", 700, False),
    ("a", "all", "message", "no", 600, False),
    ("b", "a", "message", "no", 60, True),
    ("c", "a", "message", "no", 60, True),
    ("a", "b", "contract", "yes", 1500, False),
    ("b", "a", "message", "no", 60, True),
    ("b", "c", "message", "yes", 500, False),
    ("c", "b", "message", "no", 450, False),
    ("b", "a", "study", "no", 6000, False),
    ("a", "b", "message", "no", 300, False),
    ("c", "a", "handoff", "yes", 1400, False),
    ("a", "c", "review", "no", 600, False),
    ("a", "all", "message", "no", 300, False),
    ("b", "a", "message", "no", 60, True),
    ("c", "a", "message", "no", 60, True),
    ("a", "all", "message", "no", 250, False),
]

WORDS = (
    "the branch is clean and the suite passed on both systems after the last change to the watcher "
    "review found one line that reads the cursor before the lock is taken please look at it again "
    "evidence is in the attempt folder with the command the output and the hash of the commit"
).split()


def prose(rng: random.Random, size: int) -> str:
    """About `size` bytes of words, in lines, so that it compresses the way plain notes do."""
    lines, line, total = [], [], 0
    while total < size:
        word = rng.choice(WORDS)
        line.append(word)
        total += len(word) + 1
        if len(line) == 14:
            lines.append(" ".join(line))
            line = []
    if line:
        lines.append(" ".join(line))
    return "\n".join(lines)[:size]


def run(cache: Path, *args: str) -> subprocess.CompletedProcess:
    """One mailbox command, run from the folder above the mailbox, as an agent runs it from its checkout.

    The notice of a watcher repeats the folder it was given, so a temporary
    path of another length would change the byte counts from run to run.
    """
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), args[0], "--cache-dir", cache.name, *args[1:]],
        cwd=cache.parent,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
    )


def start_daemon(cache: Path, *extra: str) -> subprocess.Popen:
    cache.mkdir(parents=True, exist_ok=True)
    out = (cache.parent / "daemon.out").open("wb")
    daemon = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPT), "serve", "--cache-dir", cache.name, "--skip-gitignore-check", "--checkpoint-minutes", "0", *extra],
        cwd=cache.parent,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    out.close()
    deadline = time.monotonic() + 30
    while run(cache, "status").returncode != 0:
        if daemon.poll() is not None or time.monotonic() > deadline:
            raise SystemExit("The daemon did not start: %s" % (cache.parent / "daemon.out").read_text(encoding="utf-8", errors="replace"))
        time.sleep(0.1)
    return daemon


def stop_daemon(cache: Path, daemon: subprocess.Popen) -> None:
    # This daemon belongs to this script and holds made-up messages: its owner says yes.
    run(cache, "stop", "--user-confirmed")
    try:
        daemon.wait(60)
    except subprocess.TimeoutExpired:
        daemon.kill()


def replay(cache: Path, old: bool) -> dict:
    """Returns agent -> [wake-ups, bytes on standard output]."""
    rng = random.Random(1)
    seen = {agent: [0, 0] for agent in AGENTS}
    cursor = {agent: "none" for agent in AGENTS}  # where each agent's next watcher starts
    posted_at = 0.0
    for sender, to, msg_type, reply, size, ack in POSTS:
        # An ID that shares its second with another is four characters longer. Every post gets a second
        # of its own, so that the byte counts are the same on every run and every machine.
        time.sleep(max(0.0, posted_at + 1.05 - time.time()))
        posted_at = float(int(time.time()))
        body = cache.parent / "body.md"
        body.write_text(prose(rng, size), encoding="utf-8", newline="\n")
        post = ["post", "--from", sender, "--to", to, "--type", msg_type, "--subject", "%s for %s" % (msg_type, to), "--body-file", str(body)]
        if ack and not old:
            post += ["--fyi"]
        else:
            post += ["--repo-state", "repo main at abc1234 (clean)", "--expecting-reply", reply]
            if old:
                post += ["--read-through", cursor[sender]]
        posted = run(cache, *post)
        posted_at = max(posted_at, float(int(time.time())))
        if posted.returncode != 0:
            raise SystemExit("post failed: %s" % posted.stderr.decode("utf-8", "replace"))
        for agent in AGENTS:
            if agent == sender:
                continue
            watch = ["watch", "--agent", agent, "--once", "--since", cursor[agent]] + (["--all-traffic", "--ids-only"] if old else [])
            woken = run(cache, *watch)
            if woken.returncode == 1:
                continue  # its watcher sleeps on
            if woken.returncode != 0:
                raise SystemExit("watch failed: %s" % woken.stderr.decode("utf-8", "replace"))
            text = woken.stdout.decode("utf-8")
            seen[agent][0] += 1
            seen[agent][1] += len(woken.stdout)
            newest = text.split("OBSERVED_CURSOR=", 1)[1].split()[0]
            if old:
                read = run(cache, "read", "--agent", agent, "--since", cursor[agent], "--all-traffic")
                seen[agent][1] += len(read.stdout)
            elif "[mailcache] NEXT: mailcache.py read " in text:
                read = run(cache, "read", "--agent", agent, "--since", "auto")
                seen[agent][1] += len(read.stdout)
            cursor[agent] = newest
    return seen


def measure_delivery(tmp: Path) -> None:
    results = {}
    for name, old in (("as before", True), ("now", False)):
        cache = tmp / name.replace(" ", "-") / ".cache"
        daemon = start_daemon(cache)
        try:
            results[name] = replay(cache, old)
        finally:
            stop_daemon(cache, daemon)
    print("Delivery: %d posts among %s (text of %d to %d bytes)" % (len(POSTS), ", ".join(AGENTS), min(p[4] for p in POSTS), max(p[4] for p in POSTS)))
    print("%-8s %22s   %22s" % ("", "as before", "now"))
    print("%-8s %10s %11s   %10s %11s" % ("agent", "wake-ups", "bytes", "wake-ups", "bytes"))
    totals = [0, 0, 0, 0]
    for agent in AGENTS:
        row = results["as before"][agent] + results["now"][agent]
        totals = [total + value for total, value in zip(totals, row)]
        print("%-8s %10d %11d   %10d %11d" % (agent, *row))
    print("%-8s %10d %11d   %10d %11d" % ("all", *totals))


def measure_write(tmp: Path, capacity_mb: float) -> None:
    spec = importlib.util.spec_from_file_location("mailcache_measured", SCRIPT)
    mc = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mc
    spec.loader.exec_module(mc)
    codec = mc.pick_codec(tmp).suffix.rsplit(".", 1)[-1]
    # Level 19 was the default for zstd. A machine without zstd writes xz, whose default did not change.
    levels = (("19", 19), ("the default", None)) if codec == "zst" else (("the default", None),)
    print()
    print("The write at 90%% full, %g MiB allocated (made-up text):" % capacity_mb)
    print("%-22s %10s %14s %16s %12s" % ("%s level" % codec, "messages", "the check (s)", "compressing (s)", "log (MiB)"))
    for label, level in levels:
        cache = tmp / ("write-%s" % (level or "default")) / ".cache"
        cache.mkdir(parents=True)
        daemon = mc.Daemon(cache, capacity=int(capacity_mb * mc.MIB), max_message=16 * 1024, checkpoint_s=0, level=level, follow_up=lambda argv: None)
        daemon.open()
        try:
            rng = random.Random(2)
            posted = 0
            while daemon.store.used < daemon.flush_at_bytes:  # the post that crosses the line writes nothing: the next check does
                head = "# a to all: filler %d\n\n- **Expecting reply:** no\n\n" % posted
                daemon.post("a", "study", (head + prose(rng, 15000)).encode("utf-8"))
                posted += 1
            began = time.perf_counter()
            daemon.status("b")  # the next agent that checks the memory: this is the command that writes parallel.md
            checked = time.perf_counter()
            with daemon.cond:
                while daemon.persisting:
                    daemon.cond.wait(1)
            done = time.perf_counter()
            state = daemon.status()
            shown = label if level else "%s (%d)" % (label, daemon.log.codec.default_level)
            if state["persist_error"]:
                print("%-22s the write failed: %s" % (shown, state["persist_error"]))
                continue
            print("%-22s %10d %14.2f %16.2f %12.2f" % (shown, posted, checked - began, done - checked, state["log_bytes"] / mc.MIB))
        finally:
            daemon.release_state()
            if daemon.memory is not None:
                daemon.drop_memory()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--capacity-mb", type=float, default=100.0, help="RAM allocated in part 2 (default: 100, as `serve`).")
    parser.add_argument("--skip-write", action="store_true", help="Only part 1.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        tmp = Path(folder)
        measure_delivery(tmp)
        if not args.skip_write:
            measure_write(tmp, args.capacity_mb)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
