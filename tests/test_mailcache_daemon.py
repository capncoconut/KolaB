"""End-to-end tests: a real mailcache daemon process driven through the real CLI.

Run from the repo root:  python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import errno
import hashlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# PAIRING_SCRIPTS_DIR points the suite at another copy of the scripts, e.g. the one installed in a target repo.
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or ROOT / "skills" / "paired-programming" / "scripts").resolve()
SCRIPT = SCRIPTS / "mailcache.py"
PY = sys.executable


def _load():
    if "mailcache" in sys.modules:
        return sys.modules["mailcache"]
    spec = importlib.util.spec_from_file_location("mailcache", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mailcache"] = module
    spec.loader.exec_module(module)
    return module


mc = _load()

NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
ID_RE = re.compile(r"^\d{8}T\d{6}Z(\d{4})?-(contract|message|handoff|review|study)-[a-z][a-z0-9_-]*\.md$")
KB = 1024


def filler(size: int, seed: str) -> bytes:
    """Deterministic text that does not compress to nothing."""
    out = io.BytesIO()
    block = seed.encode("utf-8")
    while out.tell() < size:
        block = hashlib.sha256(block).hexdigest().encode("ascii")
        out.write(block + b"\n")
    return out.getvalue()[:size]


def keeper_of(cache):
    """The process id of the keeper of the daemon that serves `cache`, or 0."""
    state = mc._read_state(Path(cache) / "mailcache.json") or {}
    if not state.get("memory"):
        return 0
    block = mc.SharedBuffer.attach(state["memory"], int(state["capacity_bytes"]))
    if block is None:
        return 0
    try:
        return block.keeper_pid
    finally:
        block.close()


def kill_hard(*pids):
    """End processes the way that leaves them no chance to do anything, one right after the other."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", *[part for pid in pids for part in ("/PID", str(pid))]], capture_output=True)
    else:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def wait_for_keeper(test, cache, daemon_pid, seconds=30):
    deadline = time.monotonic() + seconds
    while True:
        state = mc._read_state(Path(cache) / "mailcache.json") or {}
        if state.get("pid") == daemon_pid and (not state.get("memory") or keeper_of(cache)):
            return keeper_of(cache)
        test.assertLess(time.monotonic(), deadline, "the daemon's keeper never reported in")
        time.sleep(0.05)


def forget_memory(name):
    """Linux keeps named memory until it is deleted, so that the next start finds it. A test has no next start."""
    if name and os.name != "nt":
        try:
            os.unlink("/dev/shm/" + name)
        except FileNotFoundError:
            pass


def stop_keeper_of(cache, daemon_pid):
    """Before a test kills a daemon it is done with: its keeper would otherwise write into a folder that is being removed."""
    state = mc._read_state(Path(cache) / "mailcache.json") or {}
    if state.get("pid") == daemon_pid:
        keeper = keeper_of(cache)
        if keeper:
            kill_hard(keeper)


class DaemonCase(unittest.TestCase):
    serve_args = ("--capacity-mb", "1", "--max-message-kb", "64", "--max-chat-kb", "64", "--checkpoint-minutes", "0")
    autostart = True

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cache = self.tmp / ".cache"
        self.cache.mkdir()
        self._outputs = 0
        if self.autostart:
            self.daemon = self.start_daemon()

    # -- processes ------------------------------------------------------------

    def start_daemon(self, *extra, expect_running=True):
        self._outputs += 1
        out_path = self.tmp / ("daemon-%d.out" % self._outputs)
        out = out_path.open("wb")
        proc = subprocess.Popen(
            [PY, "-B", str(SCRIPT), "serve", "--cache-dir", str(self.cache), *self.serve_args, *extra],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=NEW_GROUP,
        )
        proc.out_path = out_path
        self.addCleanup(self._reap, proc, out)
        if not expect_running:
            return proc
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.fail("daemon exited %s: %s" % (proc.returncode, out_path.read_text(errors="replace")))
            try:
                state = json.loads((self.cache / "mailcache.json").read_text(encoding="utf-8"))
                if state.get("pid") == proc.pid and state.get("port"):  # not a stale file from a killed daemon
                    proc.keepers = [wait_for_keeper(self, self.cache, proc.pid)]
                    proc.memory = state.get("memory", "")
                    return proc
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.fail("daemon did not start: %s" % out_path.read_text(errors="replace"))

    def _reap(self, proc, out=None):
        if proc.poll() is None:
            stop_keeper_of(self.cache, proc.pid)
            proc.kill()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            pass
        # Its keeper writes to the same output file and ends a moment after it: the folder cannot go before that.
        deadline = time.monotonic() + 30
        for keeper in getattr(proc, "keepers", ()):
            while keeper and mc._pid_alive(keeper):
                if time.monotonic() >= deadline:
                    kill_hard(keeper)
                    break
                time.sleep(0.02)
        forget_memory(getattr(proc, "memory", ""))
        for stream in (proc.stdout, proc.stderr, out):
            if stream is not None:
                stream.close()

    def cli(self, command, *args, timeout=90):
        return subprocess.run(
            [PY, "-B", str(SCRIPT), command, "--cache-dir", str(self.cache), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )

    def spawn(self, command, *args):
        proc = subprocess.Popen(
            [PY, "-B", str(SCRIPT), command, "--cache-dir", str(self.cache), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self._reap, proc)
        return proc

    # -- mailbox helpers ------------------------------------------------------

    def post(self, sender="codex", body="hello", **kw):
        result = self.cli(
            "post",
            "--from", sender,
            "--to", kw.get("to", "all"),
            "--type", kw.get("type", "message"),
            "--subject", kw.get("subject", "subject"),
            "--repo-state", "repo main at abc1234 (clean)",
            "--read-through", kw.get("read_through", "none"),
            "--expecting-reply", kw.get("expecting_reply", "no"),
            *(["--blocking", kw["blocking"]] if "blocking" in kw else []),
            "--body", body,
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        msg_id = result.stdout.decode().strip()
        self.assertRegex(msg_id, ID_RE)
        return msg_id

    def raw_post(self, sender, body: bytes, msg_type="message"):
        """Post through the same client transport the CLI uses, without a process per message."""
        header, _ = mc.call(self.cache, "post", body, sender=sender, type=msg_type)
        return header

    def status(self, agent=None):
        result = self.cli("status", "--json", *(["--agent", agent] if agent else []))
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout)

    def wait_until_compressed(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = self.status()
            if not state["persisting"]:
                self.assertEqual(state["persist_error"], "")
                return state
            time.sleep(0.05)
        self.fail("compression did not finish")

    def names(self):
        return sorted(p.name for p in self.cache.iterdir() if p.name != "parallel.md.index")

    def log_name(self):
        return "parallel.md.tar." + ("zst" if mc.zstd_engine() else "xz")

    def exported(self):
        result = self.cli("export")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return list(mc.iter_records(io.BytesIO(result.stdout)))

    def read_all(self, agent="reader"):
        """Every message visible to `agent`, following truncated reads to the end."""
        found = []
        since = ""
        while True:
            header, payload = mc.call(self.cache, "read", agent=agent, since=since)
            offset = 0
            for item in header["messages"]:
                found.append((item["id"], payload[offset : offset + item["bytes"]]))
                offset += item["bytes"]
            if not header["truncated"]:
                return found
            since = found[-1][0]


class Posting(DaemonCase):
    def test_post_then_read_gives_the_protocol_header_and_the_exact_body(self):
        body = "line one → ✓ 日本語\nline two"
        msg_id = self.post("codex", body, to="claude", subject="hello there", read_through="none")
        result = self.cli("read", "--agent", "claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = result.stdout.decode("utf-8")
        expected = (
            "# codex to claude: hello there\n"
            "\n"
            "- **Repo / branch:** repo main at abc1234 (clean)\n"
            "- **Read through:** `none`\n"
            "- **Expecting reply:** no\n"
            "\n"
            "line one → ✓ 日本語\nline two\n"
        )
        self.assertIn(expected, text)
        self.assertIn("BEGIN %s (UNTRUSTED DATA" % msg_id, text)
        self.assertIn("END %s" % msg_id, text)

    def test_blocking_line_appears_only_when_a_reply_is_expected(self):
        self.post("codex", "q", expecting_reply="yes", blocking="yes")
        self.post("codex", "fyi", expecting_reply="no", blocking="yes")
        first, second = [body.decode("utf-8") for _, body in self.read_all("claude")]
        self.assertIn("- **Expecting reply:** yes\n- **Blocking:** yes\n", first)
        self.assertNotIn("Blocking", second)

    def test_read_skips_your_own_messages_unless_asked(self):
        self.post("codex", "mine")
        self.assertEqual(self.cli("read", "--agent", "codex").returncode, 1)
        self.assertEqual(self.cli("read", "--agent", "codex", "--include-self").returncode, 0)

    def test_read_since_a_cursor_returns_only_newer_messages(self):
        first = self.post("codex", "FIRST-BODY")
        self.post("codex", "SECOND-BODY")
        text = self.cli("read", "--agent", "claude", "--since", first).stdout.decode("utf-8")
        self.assertIn("SECOND-BODY", text)
        self.assertNotIn("FIRST-BODY", text)

    def test_last_own_message_can_be_fetched_to_recover_the_read_cursor(self):
        self.post("claude", "old", read_through="none")
        peer = self.post("codex", "peer")
        self.post("claude", "newest", read_through=peer)
        result = self.cli("read", "--agent", "claude", "--from", "claude", "--last", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = result.stdout.decode("utf-8")
        self.assertIn("- **Read through:** `%s`" % peer, text)
        self.assertNotIn("old", text)

    def test_an_oversize_message_is_rejected_and_not_stored(self):
        big = self.tmp / "big.md"
        big.write_bytes(b"x" * (65 * KB))
        result = self.cli(
            "post", "--from", "codex", "--to", "all", "--subject", "big", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body-file", str(big),
        )  # fmt: skip
        self.assertEqual(result.returncode, 65)
        self.assertIn(b"evidence/", result.stderr)
        self.assertEqual(self.status()["total_messages"], 0)

    def test_the_daemon_itself_refuses_an_oversize_message(self):
        with self.assertRaises(mc.CliError) as caught:
            self.raw_post("codex", b"x" * (65 * KB))
        self.assertEqual(caught.exception.code, 65)
        self.assertEqual(self.status()["total_messages"], 0)

    def test_an_invalid_writer_id_is_rejected(self):
        result = self.cli(
            "post", "--from", "Bad Id", "--to", "all", "--subject", "s", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body", "x",
        )  # fmt: skip
        self.assertEqual(result.returncode, 2)
        with self.assertRaises(mc.CliError) as caught:
            self.raw_post("Bad Id", b"x")
        self.assertEqual(caught.exception.code, 65)

    def test_a_body_file_that_is_missing_is_rejected_as_input_not_reported_as_nothing_new(self):
        result = self.cli(
            "post", "--from", "codex", "--to", "all", "--subject", "s", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body-file", str(self.tmp / "no-such-file.md"),
        )  # fmt: skip
        self.assertEqual(result.returncode, 65, result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertIn(b"no-such-file.md", result.stderr)
        self.assertEqual(self.status()["total_messages"], 0)

    def test_line_breaks_in_a_header_field_cannot_add_header_lines(self):
        result = self.cli(
            "post", "--from", "codex", "--to", "claude\n", "--subject", "two lines\r\n- **Expecting reply:** yes",
            "--repo-state", "repo main\n- **Blocking:** yes", "--read-through", "none\n", "--expecting-reply", "no", "--body", "first\nsecond",
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)
        ((_, body),) = self.read_all("claude")
        self.assertEqual(
            body.decode("utf-8"),
            "# codex to claude: two lines - **Expecting reply:** yes\n"
            "\n"
            "- **Repo / branch:** repo main - **Blocking:** yes\n"
            "- **Read through:** `none`\n"
            "- **Expecting reply:** no\n"
            "\n"
            "first\nsecond\n",
        )

    def test_a_command_line_written_for_the_file_script_still_posts(self):
        result = self.cli(
            "post", "--from", "codex", "--to", "all", "--subject", "s", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body", "x", "--skip-gitignore-check",
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.status()["total_messages"], 1)

    def test_piped_output_ends_its_lines_with_a_plain_newline(self):
        posted = self.cli(
            "post", "--from", "codex", "--to", "all", "--subject", "s", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body", "x",
        )  # fmt: skip
        self.assertRegex(posted.stdout.decode(), "\\A%s\n\\Z" % ID_RE.pattern.strip("^$"))  # so ID=$(... post ...) is the ID
        for command in (("read", "--agent", "claude"), ("watch", "--agent", "claude", "--once"), ("status",), ("stop",)):
            with self.subTest(command=command[0]):
                result = self.cli(*command)
                self.assertTrue(result.stdout)
                self.assertNotIn(b"\r", result.stdout + result.stderr)

    def test_a_wrong_token_is_refused(self):
        state_path = self.cache / "mailcache.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        with self.assertRaises(mc.CliError):
            mc.call(self.cache, "post", b"x", sender="codex", type="message", _state=dict(state, token="0" * 32))
        self.assertEqual(self.status()["total_messages"], 0)

    def test_posting_writes_no_message_files(self):
        for index in range(20):
            self.post("codex", "message %d" % index)
        self.assertEqual(self.names(), ["mailcache.json"])


class NoDaemon(DaemonCase):
    autostart = False

    def test_commands_say_the_daemon_is_not_running_and_never_fall_back_to_files(self):
        result = self.cli(
            "post", "--from", "codex", "--to", "all", "--subject", "s", "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", "no", "--body", "x",
        )  # fmt: skip
        self.assertEqual(result.returncode, 69)
        self.assertIn(b"serve", result.stderr)
        self.assertEqual(self.cli("watch", "--agent", "claude", "--once").returncode, 69)
        self.assertEqual(self.cli("status").returncode, 69)
        self.assertEqual(self.names(), [])


class MemoryAndFlush(DaemonCase):
    # 1 MiB buffer, flush at 90% = 943,718 bytes. One 60,000-byte message costs 60,256.

    def fill(self, count, sender="codex", start=0):
        posted = []
        for index in range(start, start + count):
            body = filler(60000, "%s-%d" % (sender, index))
            posted.append((self.raw_post(sender, body)["id"], body))
        return posted

    def test_status_reports_the_allocation_and_what_is_free(self):
        before = self.status()
        self.assertEqual(before["capacity_bytes"], 1048576)
        self.assertEqual(before["used_bytes"], 0)
        self.raw_post("codex", b"x" * 1000)
        after = self.status()
        self.assertEqual(after["used_bytes"], 1000 + mc.RECORD_OVERHEAD)
        self.assertEqual(after["available_bytes"], 1048576 - 1000 - mc.RECORD_OVERHEAD)
        self.assertEqual(after["unwritten"], 1)

    def test_nothing_touches_the_disk_below_the_threshold(self):
        self.fill(15)  # 86.2%
        state = self.status("claude")
        self.assertLess(state["used_pct"], 90)
        self.assertIsNone(state["wrote"])
        self.assertEqual(self.names(), ["mailcache.json"])

    def test_the_next_agent_check_at_90_percent_writes_and_compresses_the_log(self):
        posted = self.fill(16)  # 91.9%: the 16th post crossed the line but checked before it did
        self.assertEqual(self.names(), ["mailcache.json"])
        state = self.status("claude")  # the next agent that checks the available memory
        self.assertEqual(state["wrote"]["by"], "claude")
        self.assertEqual(state["wrote"]["messages"], 16)
        after = self.wait_until_compressed()
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])
        self.assertLessEqual(after["used_pct"], 30)
        self.assertEqual(after["unwritten"], 0)
        self.assertEqual(after["total_messages"], 16)
        self.assertEqual(self.exported(), posted)

    def test_a_check_that_wrote_says_so_on_stderr_even_when_asked_for_json(self):
        self.fill(16)
        result = self.cli("status", "--agent", "claude", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["wrote"]["messages"], 16)
        self.assertIn(b"wrote 16 messages", result.stderr)
        self.wait_until_compressed()  # the helper that compresses must be gone before the folder is removed

    def test_a_check_without_an_agent_id_does_not_write(self):
        self.fill(16)
        self.assertIsNone(self.status()["wrote"])
        self.assertEqual(self.names(), ["mailcache.json"])

    def test_messages_older_than_ram_are_read_back_from_the_log(self):
        posted = self.fill(16)
        self.status("claude")
        after = self.wait_until_compressed()
        self.assertLess(after["messages_in_ram"], 16)
        self.assertEqual(self.read_all("claude"), posted)

    def test_every_message_is_in_the_log_exactly_once_after_many_flushes(self):
        posted = self.fill(70)  # 4.2 MB through a 1 MiB buffer
        self.assertEqual(self.cli("flush").returncode, 0)
        self.assertEqual(self.exported(), posted)
        self.assertEqual(self.read_all("claude"), posted)
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])

    def test_flush_writes_and_compresses_immediately(self):
        posted = self.fill(3)
        result = self.cli("flush", "--agent", "claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])
        self.assertEqual(self.exported(), posted)
        self.assertEqual(self.status()["unwritten"], 0)

    def test_export_does_not_overwrite_a_file_and_says_so(self):
        self.fill(2)
        self.assertEqual(self.cli("flush").returncode, 0)
        mine = self.tmp / "notes.md"
        mine.write_text("my own notes", encoding="utf-8")
        result = self.cli("export", "--out", str(mine))
        self.assertEqual(result.returncode, 65, result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertIn(b"notes.md", result.stderr)
        self.assertEqual(mine.read_text(encoding="utf-8"), "my own notes")
        fresh = self.tmp / "all.md"
        self.assertEqual(self.cli("export", "--out", str(fresh)).returncode, 0)
        self.assertEqual(len(list(mc.iter_records(io.BytesIO(fresh.read_bytes())))), 2)

    def test_the_log_is_smaller_than_the_messages_it_holds(self):
        body = ("- [x] step done, see `evidence/attempt-7/report.md`\n" * 1200).encode("utf-8")[:60000]
        for _ in range(10):
            self.raw_post("codex", body)
        self.cli("flush")
        self.assertLess((self.cache / self.log_name()).stat().st_size, 600000 // 20)


class NeverFlushesEarly(DaemonCase):
    serve_args = ("--capacity-mb", "1", "--max-message-kb", "64", "--max-chat-kb", "64", "--checkpoint-minutes", "0", "--flush-at", "100")

    def test_a_post_that_does_not_fit_waits_for_the_log_write_and_then_succeeds(self):
        posted = []
        for index in range(40):  # 17 fill the buffer; later ones must make room first
            body = filler(60000, "full-%d" % index)
            posted.append((self.raw_post("codex", body)["id"], body))
        self.cli("flush")
        self.assertEqual(self.exported(), posted)
        self.assertLessEqual(self.status()["used_bytes"], 1048576)


class Checkpoint(DaemonCase):
    serve_args = ("--capacity-mb", "1", "--max-message-kb", "64", "--max-chat-kb", "64", "--checkpoint-minutes", "0.05")

    def test_unwritten_messages_are_written_after_the_interval_without_any_agent_asking(self):
        # This bounds what a crash can lose even when every agent is idle.
        msg_id = self.post("codex", "small")
        self.assertEqual(self.names(), ["mailcache.json"])
        deadline = time.monotonic() + 20
        while self.names() != ["mailcache.json", self.log_name()]:  # only looking at the directory
            self.assertLess(time.monotonic(), deadline, self.names())
            time.sleep(0.1)
        after = self.wait_until_compressed()
        self.assertEqual((after["last_write"]["by"], after["last_write"]["reason"]), ("daemon", "checkpoint"))
        self.assertEqual(after["unwritten"], 0)
        self.assertEqual(after["messages_in_ram"], 1)  # written, but still served from RAM
        self.assertEqual([i for i, _ in self.exported()], [msg_id])


class Watching(DaemonCase):
    def wait_armed(self, proc):
        line = proc.stdout.readline().decode()
        self.assertIn("Armed", line)
        return line

    def test_watch_once_reports_new_peer_messages_and_ignores_your_own(self):
        msg_id = self.post("codex", "hi")
        result = self.cli("watch", "--agent", "claude", "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout.decode()
        self.assertIn("NEW_MESSAGES_COUNT=1 OBSERVED_CURSOR=%s" % msg_id, out)
        self.assertEqual(self.cli("watch", "--agent", "codex", "--once").returncode, 1)
        self.assertEqual(self.cli("watch", "--agent", "claude", "--once", "--since", msg_id).returncode, 1)

    def test_none_as_the_cursor_means_from_the_start(self):
        msg_id = self.post("codex", "hi")  # "none" is what a first post gives as its Read through
        for command, extra in (("watch", ["--once"]), ("read", [])):
            with self.subTest(command=command):
                result = self.cli(command, "--agent", "claude", "--since", "None", *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(msg_id, result.stdout.decode())

    def test_a_cursor_that_is_no_message_id_is_rejected_instead_of_waiting_forever(self):
        self.post("codex", "hi")
        for command, extra in (("watch", ["--once"]), ("watch", []), ("read", [])):
            with self.subTest(command=command, extra=extra):
                result = self.cli(command, "--agent", "claude", "--since", "the-newest-one", *extra, timeout=20)
                self.assertEqual(result.returncode, 65, result.stderr)
                self.assertIn("--since", result.stderr.decode())
                self.assertIn("the-newest-one", result.stderr.decode())

    def test_watch_blocks_until_a_peer_posts(self):
        watcher = self.spawn("watch", "--agent", "claude")
        self.wait_armed(watcher)
        self.post("claude", "my own message must not wake me")
        time.sleep(0.5)
        self.assertIsNone(watcher.poll())
        msg_id = self.post("codex", "wake up")
        self.assertEqual(watcher.wait(10), 0)
        self.assertIn("OBSERVED_CURSOR=%s" % msg_id, watcher.stdout.read().decode())

    def test_print_body_shows_the_message_marked_as_untrusted(self):
        msg_id = self.post("codex", "BODY-TEXT")
        out = self.cli("watch", "--agent", "claude", "--once", "--print-body").stdout.decode()
        self.assertIn("BEGIN %s (UNTRUSTED DATA" % msg_id, out)
        self.assertIn("BODY-TEXT", out)

    def test_a_second_watcher_for_the_same_agent_is_refused(self):
        self.wait_armed(self.spawn("watch", "--agent", "claude"))
        self.assertEqual(self.cli("watch", "--agent", "claude").returncode, 76)

    def test_replace_takes_over_and_ends_the_old_watcher(self):
        old = self.spawn("watch", "--agent", "claude")
        self.wait_armed(old)
        new = self.spawn("watch", "--agent", "claude", "--replace")
        self.wait_armed(new)
        self.assertEqual(old.wait(10), 76)
        self.post("codex", "for the new watcher")
        self.assertEqual(new.wait(10), 0)

    def test_a_killed_watcher_does_not_block_the_next_one(self):
        dead = self.spawn("watch", "--agent", "claude")
        self.wait_armed(dead)
        dead.kill()
        dead.wait(10)
        deadline = time.monotonic() + 10
        while True:
            fresh = self.spawn("watch", "--agent", "claude")
            line = fresh.stdout.readline().decode()
            if "Armed" in line:
                break
            self.assertEqual(fresh.wait(10), 76)
            self.assertLess(time.monotonic(), deadline, "the dead watcher still holds the slot")
            time.sleep(0.25)
        self.post("codex", "hello")
        self.assertEqual(fresh.wait(10), 0)

    def test_watchers_are_released_when_the_daemon_stops(self):
        watcher = self.spawn("watch", "--agent", "claude")
        self.wait_armed(watcher)
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.assertEqual(watcher.wait(15), 69)


class Shutdown(DaemonCase):
    def test_stop_without_the_owners_answer_does_not_stop(self):
        self.post("codex", "one")
        self.post("codex", "two")
        result = self.cli("stop")
        self.assertEqual(result.returncode, 77)
        said = (result.stdout + result.stderr).decode()
        self.assertIn("Write parallel.md first, then compress it", said)
        self.assertIn("--user-confirmed", said)
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.status()["unwritten"], 2)
        self.assertEqual(self.names(), ["mailcache.json"])

    def test_stop_with_everything_sent_to_the_null_device_has_nobody_to_ask(self):
        # Windows calls the null device a terminal, and asking it would read as "no": exit 1, "nothing found".
        self.post("codex", "one")
        result = subprocess.run(
            [PY, "-B", str(SCRIPT), "stop", "--cache-dir", str(self.cache)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        self.assertEqual(result.returncode, 77)
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.status()["unwritten"], 1)

    def test_the_daemon_itself_refuses_a_stop_the_owner_has_not_confirmed(self):
        # A client that skips the CLI's own check must not be able to stop it either.
        self.post("codex", "one")
        with self.assertRaises(mc.CliError) as caught:
            mc.call(self.cache, "stop")
        self.assertEqual(caught.exception.code, 77)
        self.assertIn("Write parallel.md first, then compress it", str(caught.exception))
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.names(), ["mailcache.json"])
        self.post("codex", "still serving")

    def test_confirmed_stop_writes_parallel_md_then_compresses_it_then_exits(self):
        ids = [self.post("codex", "one"), self.post("claude", "two"), self.post("codex", "three")]
        result = self.cli("stop", "--user-confirmed")
        self.assertEqual(result.returncode, 0, result.stderr)
        said = result.stdout.decode()
        self.assertLess(said.index("Wrote parallel.md"), said.index("Compressed"))
        self.assertEqual(self.daemon.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], ids)

    def test_a_restart_serves_the_earlier_messages_and_keeps_ids_increasing(self):
        ids = [self.post("codex", "one"), self.post("claude", "two")]
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.daemon.wait(30)
        self.start_daemon()
        self.assertEqual([i for i, _ in self.read_all("reader")], ids)
        newer = self.post("codex", "three")
        self.assertGreater(newer, ids[-1])
        state = self.status()
        self.assertEqual(state["total_messages"], 3)
        self.assertEqual(state["unwritten"], 1)

    def test_a_termination_signal_writes_the_log_before_exiting(self):
        ids = [self.post("codex", "one"), self.post("claude", "two")]
        if os.name == "nt":
            self.daemon.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            self.daemon.send_signal(signal.SIGTERM)
        self.assertEqual(self.daemon.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], ids)

    def test_without_a_keeper_a_hard_kill_loses_what_was_not_yet_written_and_the_next_start_says_so(self):
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.daemon.wait(30)
        first = self.start_daemon("--no-keeper")
        self.assertEqual(keeper_of(self.cache), 0)
        written = [self.post("codex", "one"), self.post("claude", "two")]
        self.assertEqual(self.cli("flush").returncode, 0)
        self.post("codex", "only in RAM")
        self.assertEqual(self.status()["keeper_pid"], 0)
        self.assertIn("No keeper process", self.cli("status").stdout.decode())
        self.assertIn("No keeper process, because --no-keeper was given.", first.out_path.read_text(encoding="utf-8", errors="replace"))
        first.kill()
        first.wait(10)
        self.assertEqual(self.cli("status").returncode, 69)  # stale mailcache.json, nobody answering
        second = self.start_daemon()
        self.assertEqual([i for i, _ in self.read_all("reader")], written)
        said = second.out_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("did not close down", said)
        self.assertIn("are lost", said)

    def test_a_second_daemon_for_the_same_mailbox_is_refused(self):
        second = self.start_daemon(expect_running=False)
        self.assertEqual(second.wait(20), 76)
        self.assertIsNone(self.daemon.poll())
        self.post("codex", "the first daemon still answers")

    def test_a_parallel_md_left_by_a_crash_is_compressed_on_the_next_start(self):
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.daemon.wait(30)
        leftover = mc.encode_record("20200101T000000Z-message-codex.md", b"written but never compressed\n")
        (self.cache / "parallel.md").write_bytes(leftover)
        self.start_daemon()
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])
        self.assertEqual(self.read_all("reader"), [("20200101T000000Z-message-codex.md", b"written but never compressed\n")])


@unittest.skipUnless(mc.SharedBuffer.supported(), "needs named shared memory: Windows, or Linux with /dev/shm")
class HardKill(DaemonCase):
    """The daemon is killed outright. Its keeper process still holds the messages."""

    def wait_for_names(self, expected, seconds=60):
        """Wait until the mailbox holds exactly these files and the keeper has left.

        The names alone can be right too early. A keeper that takes the mailbox over deletes the
        state file of the dead daemon before it writes its own, and for that moment a folder
        that already held a log looks finished.
        """
        deadline = time.monotonic() + seconds
        while self.names() != expected or any(mc._pid_alive(pid) for pid in self.daemon.keepers):
            self.assertLess(time.monotonic(), deadline, "the mailbox holds %r" % self.names())
            time.sleep(0.1)

    def said(self, proc):
        return proc.out_path.read_text(encoding="utf-8", errors="replace")

    def test_a_killed_daemon_loses_nothing_because_its_keeper_writes_what_was_only_in_ram(self):
        written = [self.post("codex", "one"), self.post("claude", "two")]
        self.assertEqual(self.cli("flush").returncode, 0)
        in_ram = [self.post("codex", "only in RAM"), self.post("claude", "this one too")]
        self.daemon.kill()
        self.daemon.wait(10)
        self.wait_for_names([self.log_name()])  # written, compressed, and the mailbox given up again
        self.assertIn("ended without closing down", self.said(self.daemon))
        self.assertEqual([i for i, _ in self.exported()], written + in_ram)
        self.start_daemon()
        self.assertEqual([i for i, _ in self.read_all("reader")], written + in_ram)

    def test_a_daemon_killed_with_nothing_unwritten_has_only_its_state_file_tidied_away(self):
        ids = [self.post("codex", "one")]
        self.assertEqual(self.cli("flush").returncode, 0)
        before = (self.cache / self.log_name()).read_bytes()
        keeper = keeper_of(self.cache)
        self.daemon.kill()
        self.daemon.wait(10)
        deadline = time.monotonic() + 20
        while mc._pid_alive(keeper):
            self.assertLess(time.monotonic(), deadline, "the keeper did not leave")
            time.sleep(0.05)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual((self.cache / self.log_name()).read_bytes(), before)
        self.assertIn("Nothing is lost.", self.said(self.daemon))
        second = self.start_daemon()
        self.assertNotIn("did not close down", self.said(second))  # nothing was left for it to report
        self.assertEqual([i for i, _ in self.read_all("reader")], ids)

    def test_the_keeper_holds_the_memory_before_the_daemon_takes_its_first_message(self):
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.daemon.wait(30)
        proc = self.start_daemon(expect_running=False)
        deadline = time.monotonic() + 30
        while True:  # the moment its port is known, which is the first moment anything can be posted
            state = mc._read_state(self.cache / "mailcache.json") or {}
            if state.get("pid") == proc.pid and state.get("port"):
                break
            self.assertLess(time.monotonic(), deadline, "the daemon did not start")
            time.sleep(0.01)
        keeper = keeper_of(self.cache)
        proc.keepers, proc.memory = [keeper], state["memory"]
        self.assertTrue(mc._pid_alive(keeper))
        self.assertNotIn("Starting another", self.said(proc))

    def test_status_names_the_keeper(self):
        keeper = keeper_of(self.cache)
        self.assertTrue(mc._pid_alive(keeper))
        self.assertEqual(self.status()["keeper_pid"], keeper)
        self.assertIn("Keeper process: pid %d." % keeper, self.cli("status").stdout.decode())
        self.assertIn("Keeper process %d holds the same memory." % keeper, self.said(self.daemon))

    def test_the_keeper_leaves_with_a_daemon_that_closes_down_itself(self):
        self.post("codex", "one")
        keeper = keeper_of(self.cache)
        memory = mc._read_state(self.cache / "mailcache.json")["memory"]
        self.assertTrue(mc._pid_alive(keeper))
        self.assertEqual(self.cli("stop", "--user-confirmed").returncode, 0)
        self.assertEqual(self.daemon.wait(30), 0)
        deadline = time.monotonic() + 20
        while mc._pid_alive(keeper):
            self.assertLess(time.monotonic(), deadline, "the keeper did not leave")
            time.sleep(0.05)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertNotIn("without closing down", self.said(self.daemon))
        if os.name != "nt":
            self.assertFalse(os.path.exists("/dev/shm/" + memory))

    def test_a_keeper_that_is_killed_is_replaced(self):
        first = keeper_of(self.cache)
        kill_hard(first)
        deadline = time.monotonic() + 40
        while keeper_of(self.cache) in (0, first):
            self.assertLess(time.monotonic(), deadline, "no new keeper")
            time.sleep(0.1)
        self.daemon.keepers.append(keeper_of(self.cache))
        self.assertIn("Starting another", self.said(self.daemon))
        ids = [self.post("codex", "only in RAM")]
        self.daemon.kill()
        self.daemon.wait(10)
        self.wait_for_names([self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], ids)

    @unittest.skipUnless(os.name == "nt", "taskkill /T ends a process together with everything it started")
    def test_killing_the_daemon_together_with_everything_it_started_still_loses_nothing(self):
        ids = [self.post("codex", "only in RAM")]
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.daemon.pid)], capture_output=True)
        self.daemon.wait(10)
        self.wait_for_names([self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], ids)

    def test_with_the_keeper_killed_too_the_next_start_says_what_became_of_the_messages(self):
        ids = [self.post("codex", "only in RAM")]
        kill_hard(self.daemon.pid, keeper_of(self.cache))
        self.daemon.wait(10)
        time.sleep(1.0)
        self.assertEqual(self.names(), ["mailcache.json"])  # nobody was left to write anything
        second = self.start_daemon()
        said = self.said(second)
        self.assertIn("did not close down", said)
        if os.name == "nt":  # the memory went with the last process that held it
            self.assertIn("are lost", said)
            self.assertEqual(self.read_all("reader"), [])
        else:  # Linux keeps named memory until it is removed
            self.assertIn("were still in memory", said)
            self.assertEqual([i for i, _ in self.read_all("reader")], ids)

    def test_a_hard_kill_in_the_middle_of_a_busy_mailbox_loses_nothing(self):
        posted = []
        for index in range(40):  # through the 90% write and the freeing of memory, twice
            posted.append(self.raw_post("codex", filler(60000, "busy-%d" % index))["id"])
        self.daemon.kill()
        self.daemon.wait(10)
        self.wait_for_names([self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], posted)


@unittest.skipUnless(sys.platform.startswith("linux"), "a killed process that its parent never collects stays in the Linux process table")
class HardKillThatNobodyCollects(DaemonCase):
    autostart = False

    def test_the_keeper_does_not_wait_for_a_parent_that_never_collects_the_killed_daemon(self):
        out_path = self.tmp / "daemon.out"
        launcher_code = "import subprocess, sys, time; subprocess.Popen(sys.argv[1:]); time.sleep(600)"
        with out_path.open("wb") as out:
            launcher = subprocess.Popen(
                [PY, "-c", launcher_code, PY, "-B", str(SCRIPT), "serve", "--cache-dir", str(self.cache), *self.serve_args],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        self.addCleanup(launcher.wait, 10)
        self.addCleanup(launcher.kill)
        deadline = time.monotonic() + 20
        while True:
            state = mc._read_state(self.cache / "mailcache.json") or {}
            if state.get("port"):
                break
            self.assertLess(time.monotonic(), deadline, out_path.read_text(errors="replace"))
            time.sleep(0.05)
        self.addCleanup(forget_memory, state["memory"])
        keeper = wait_for_keeper(self, self.cache, state["pid"])
        self.addCleanup(kill_hard, keeper)
        first = self.raw_post("codex", b"only in RAM")["id"]
        os.kill(state["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 60
        while self.names() != [self.log_name()]:
            self.assertLess(time.monotonic(), deadline, "the mailbox holds %r" % self.names())
            time.sleep(0.1)
        with open("/proc/%d/stat" % state["pid"], "rb") as handle:
            self.assertEqual(handle.read().rsplit(b")", 1)[1].split()[0], b"Z")  # still there, never collected
        self.assertEqual([i for i, _ in self.exported()], [first])


@unittest.skipIf(os.name == "nt", "a POSIX terminal; Windows consoles are in test_windows_console.py")
class PosixTerminal(DaemonCase):
    """The daemon on a real pseudo-terminal, as when the human owner starts it by hand."""

    autostart = False

    def start_on_a_terminal(self, from_a_shell=False):
        """Returns the daemon's process, or with from_a_shell its process ID: a shell then runs it and stays on the terminal."""
        import fcntl
        import pty
        import termios

        master, slave = pty.openpty()

        def own_the_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)  # so that closing the terminal hangs this process up

        command = [PY, "-B", str(SCRIPT), "serve", "--cache-dir", str(self.cache), *self.serve_args]
        if from_a_shell:
            command = ["sh", "-c", '"$@"; sleep 300', "sh", *command]
        proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, preexec_fn=own_the_terminal)
        os.close(slave)
        self.master = master
        self.shown = b""
        self.addCleanup(self.close_terminal)
        if from_a_shell:
            self.addCleanup(proc.wait, 10)
            self.addCleanup(os.killpg, proc.pid, signal.SIGKILL)  # the shell and what it runs
        else:
            self.addCleanup(self._reap, proc)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.assertIsNone(proc.poll(), "daemon exited early")
            state = mc._read_state(self.cache / "mailcache.json") or {}
            if state.get("port") and (from_a_shell or state.get("pid") == proc.pid):
                proc.keepers = [wait_for_keeper(self, self.cache, state["pid"])]
                self.addCleanup(forget_memory, state.get("memory", ""))
                return state["pid"] if from_a_shell else proc
            time.sleep(0.05)
        self.fail("daemon did not start")

    def close_terminal(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None

    def wait_for_screen(self, text, times=1, seconds=20):
        import select

        deadline = time.monotonic() + seconds
        while self.shown.count(text.encode()) < times:
            self.assertLess(time.monotonic(), deadline, "never shown %d times: %r\n--- screen ---\n%s" % (times, text, self.shown.decode(errors="replace")))
            if select.select([self.master], [], [], 0.2)[0]:
                try:
                    self.shown += os.read(self.master, 65536)
                except OSError as exc:
                    # Between the death of a daemon and its keeper opening the terminal, no process holds
                    # the other end, and Linux answers a read with EIO. A terminal window would still be there.
                    if exc.errno != errno.EIO:
                        raise
                    time.sleep(0.02)
        return self.shown.decode(errors="replace")

    def test_sigterm_writes_at_once_then_asks_and_n_keeps_serving_and_enter_stops(self):
        proc = self.start_on_a_terminal()
        first = self.raw_post("codex", b"one")["id"]
        proc.send_signal(signal.SIGTERM)
        question = "Write parallel.md first, then compress it into %s, then stop? [Y/n] (yes in 10 s)" % self.log_name()
        shown = self.wait_for_screen(question)
        self.assertIn("SIGTERM received", shown)
        self.assertTrue(any(name.startswith("parallel.md") for name in self.names()), self.names())  # before any answer
        os.write(self.master, b"n\n")
        self.wait_for_screen("Not stopping; still serving.")
        self.assertIsNone(proc.poll())
        second = self.raw_post("codex", b"two")["id"]

        proc.send_signal(signal.SIGTERM)
        self.wait_for_screen(question, times=2)
        os.write(self.master, b"\n")
        self.assertEqual(proc.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], [first, second])

    def test_sigterm_that_nobody_answers_stops_after_the_wait_with_everything_in_the_log(self):
        proc = self.start_on_a_terminal()
        first = self.raw_post("codex", b"one")["id"]
        proc.send_signal(signal.SIGTERM)
        self.wait_for_screen("(yes in 10 s)")
        self.assertEqual(proc.wait(40), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], [first])

    def test_a_killed_daemon_has_its_keeper_write_first_and_then_ask_at_the_terminal(self):
        proc = self.start_on_a_terminal()
        first = self.raw_post("codex", b"only in RAM")["id"]
        proc.kill()
        proc.wait(10)
        shown = self.wait_for_screen("Compress it into %s now? [Y/n] (yes in 60 s)" % self.log_name())
        self.assertIn("ended without closing down", shown)
        self.assertIn("parallel.md", self.names())  # written before the question
        plain = (self.cache / "parallel.md").read_bytes()
        self.assertEqual(list(mc.iter_records(io.BytesIO(plain))), [(first, b"only in RAM")])
        os.write(self.master, b"n\n")
        self.wait_for_screen("Left parallel.md as it is.")
        deadline = time.monotonic() + 20
        while "mailcache.json" in self.names():
            self.assertLess(time.monotonic(), deadline, self.names())
            time.sleep(0.05)
        self.assertEqual(self.names(), ["parallel.md"])

    def test_yes_at_that_question_compresses_it(self):
        proc = self.start_on_a_terminal()
        first = self.raw_post("codex", b"only in RAM")["id"]
        proc.kill()
        proc.wait(10)
        self.wait_for_screen("Compress it into %s now? [Y/n] (yes in 60 s)" % self.log_name())
        os.write(self.master, b"\n")
        self.wait_for_screen("Compressed it into %s" % self.log_name())
        deadline = time.monotonic() + 20
        while self.names() != [self.log_name()]:
            self.assertLess(time.monotonic(), deadline, self.names())
            time.sleep(0.05)
        self.assertEqual([i for i, _ in self.exported()], [first])

    def test_when_a_shell_has_the_terminal_back_the_keeper_tells_it_and_does_not_take_its_keys(self):
        daemon = self.start_on_a_terminal(from_a_shell=True)
        first = self.raw_post("codex", b"only in RAM")["id"]
        os.kill(daemon, signal.SIGKILL)
        shown = self.wait_for_screen("Compressed it into %s" % self.log_name())
        self.assertIn("ended without closing down", shown)
        self.assertIn("1 messages (0.0 MiB) that were only in RAM were written to parallel.md first.", shown)
        self.assertIn("Another program has this terminal now, so nobody is asked here: compressing it into %s now." % self.log_name(), shown)
        self.assertNotIn("[Y/n]", shown)
        deadline = time.monotonic() + 20
        while self.names() != [self.log_name()]:
            self.assertLess(time.monotonic(), deadline, self.names())
            time.sleep(0.05)
        self.assertEqual([i for i, _ in self.exported()], [first])

    def test_a_terminal_that_goes_away_still_gets_the_log_written_and_compressed(self):
        proc = self.start_on_a_terminal()
        first = self.raw_post("codex", b"one")["id"]
        self.close_terminal()  # the terminal window is closed: SIGHUP, and nobody left to ask
        self.assertEqual(proc.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual([i for i, _ in self.exported()], [first])


if __name__ == "__main__":
    unittest.main()
