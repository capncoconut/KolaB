"""Addressing, fyi, caps, cursors, headlines and join through the real command line, against a real daemon process.

The same behaviour on Daemon objects, without a process, is in test_delivery.py.

Run from the repo root:  python -B -m unittest tests.test_delivery_cli -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mailcache_daemon as harness  # noqa: E402  (not `from`: its test classes must not be collected here a second time)

mc = harness.mc
KB = 1024
ID = r"\d{8}T\d{6}Z(?:\d{4})?-[a-z]+-[a-z][a-z0-9_-]*\.md"


class Case(harness.DaemonCase):
    def post_args(self, sender="codex", to="all", **kw):
        return [
            "post", "--from", sender, "--to", to, "--subject", kw.get("subject", "s"), "--repo-state", "r",
            "--read-through", "none", "--expecting-reply", kw.get("expecting_reply", "no"), "--body", kw.get("body", "x"),
        ]  # fmt: skip

    def out(self, result) -> str:
        return result.stdout.decode("utf-8")

    def err(self, result) -> str:
        return result.stderr.decode("utf-8", "replace")


class AddressingCli(Case):
    def test_post_to_two_names_writes_one_list(self):
        self.post("codex", "hi", to="Claude, neon")
        ((_, body),) = self.read_all("claude")
        self.assertTrue(body.startswith(b"# codex to claude,neon: subject\n"), body)

    def test_post_to_a_sentence_is_refused_before_it_is_sent(self):
        result = self.cli(*self.post_args(to="claude and neon"))
        self.assertEqual(result.returncode, 2, self.err(result))
        self.assertIn("claude and neon", self.err(result))
        self.assertEqual(self.status()["total_messages"], 0)

    def test_an_unknown_recipient_is_named_on_stderr(self):
        result = self.cli(*self.post_args(to="zed"))
        self.assertEqual(result.returncode, 0, self.err(result))
        self.assertRegex(self.out(result).strip(), "^%s$" % ID)
        self.assertIn("zed", self.err(result))
        self.assertIn("never", self.err(result))

    def test_a_recipient_that_has_connected_is_not_mentioned(self):
        self.assertEqual(self.cli("read", "--agent", "zed").returncode, 1)
        result = self.cli(*self.post_args(to="zed"))
        self.assertEqual((result.returncode, self.err(result)), (0, ""))

    def test_three_agents_through_the_cli(self):
        sent = self.post("a", "for b only", to="b")
        self.assertEqual(self.cli("watch", "--agent", "c", "--once").returncode, 1)
        self.assertEqual(self.cli("read", "--agent", "c").returncode, 1)
        woken = self.cli("watch", "--agent", "b", "--once")
        self.assertEqual(woken.returncode, 0, self.err(woken))
        self.assertIn(sent, self.out(woken))
        self.assertIn("for b only", self.out(self.cli("read", "--agent", "b")))
        self.assertIn(sent, self.out(self.cli("watch", "--agent", "c", "--once", "--all-traffic")))
        self.assertIn("for b only", self.out(self.cli("read", "--agent", "c", "--all-traffic")))

    def test_all_is_not_a_writer_id(self):
        self.assertEqual(self.cli(*self.post_args(sender="all")).returncode, 2)
        self.assertEqual(self.cli("watch", "--agent", "all", "--once").returncode, 2)
        self.assertEqual(self.cli("read", "--agent", "all").returncode, 2)
        self.assertEqual(self.status()["total_messages"], 0)


class FyiCli(Case):
    def test_post_fyi_needs_no_repo_state_and_no_body(self):
        result = self.cli("post", "--from", "a", "--to", "b", "--fyi", "--subject", "ack")
        self.assertEqual(result.returncode, 0, self.err(result))
        ((_, body),) = self.read_all("b")
        self.assertEqual(body, b"# a to b (fyi): ack\n")

    def test_post_fyi_may_carry_a_repo_state_and_a_body(self):
        result = self.cli("post", "--from", "a", "--to", "b", "--fyi", "--subject", "ack", "--repo-state", "r", "--body", "thanks")
        self.assertEqual(result.returncode, 0, self.err(result))
        ((_, body),) = self.read_all("b")
        self.assertEqual(body, b"# a to b (fyi): ack\n\n- **Repo / branch:** r\n\nthanks\n")

    def test_post_fyi_with_reply_yes_exits_65(self):
        result = self.cli("post", "--from", "a", "--to", "b", "--fyi", "--subject", "ack", "--expecting-reply", "yes")
        self.assertEqual(result.returncode, 65, self.err(result))
        self.assertIn("fyi", self.err(result))
        self.assertEqual(self.status()["total_messages"], 0)

    def test_a_post_without_fyi_still_needs_repo_state_reply_and_body(self):
        whole = ["--repo-state", "r", "--expecting-reply", "no", "--body", "x"]
        for missing in (0, 2, 4):
            args = whole[:missing] + whole[missing + 2 :]
            result = self.cli("post", "--from", "a", "--to", "b", "--subject", "s", *args)
            self.assertEqual(result.returncode, 2, (whole[missing], self.err(result)))
            self.assertIn(whole[missing], self.err(result))
        self.assertEqual(self.status()["total_messages"], 0)

    def test_read_through_is_written_only_when_given(self):
        self.cli("post", "--from", "a", "--to", "b", "--subject", "s", "--repo-state", "r", "--expecting-reply", "no", "--body", "x")
        self.cli(*self.post_args(sender="a", to="b"))
        without, given = [body for _, body in self.read_all("b")]
        self.assertEqual(without, b"# a to b: s\n\n- **Repo / branch:** r\n- **Expecting reply:** no\n\nx\n")
        self.assertEqual(given, b"# a to b: s\n\n- **Repo / branch:** r\n- **Read through:** `none`\n- **Expecting reply:** no\n\nx\n")

    def test_an_fyi_does_not_wake_a_watcher_but_a_read_delivers_it(self):
        self.cli("post", "--from", "a", "--to", "b", "--fyi", "--subject", "ack")
        self.assertEqual(self.cli("watch", "--agent", "b", "--once").returncode, 1)
        self.assertIn("# a to b (fyi): ack", self.out(self.cli("read", "--agent", "b")))


class CapsCli(Case):
    serve_args = ("--capacity-mb", "1", "--checkpoint-minutes", "0")  # the caps are the defaults of `serve`
    autostart = False
    HEAD = "# a to b: s\n\n- **Repo / branch:** r\n- **Expecting reply:** no\n\n"

    def sized_post(self, msg_type: str, size: int):
        """Post a message of exactly `size` bytes, header included."""
        body = self.tmp / "body.md"
        body.write_text("x" * (size - len(self.HEAD) - 1), encoding="utf-8", newline="\n")
        return self.cli(
            "post", "--from", "a", "--to", "b", "--type", msg_type, "--subject", "s", "--repo-state", "r",
            "--expecting-reply", "no", "--body-file", str(body),
        )  # fmt: skip

    def state(self) -> dict:
        return mc._read_state(self.cache / "mailcache.json")

    def test_the_defaults_are_16_kib_and_4_kib(self):
        self.start_daemon()
        self.assertEqual((self.state()["max_message_bytes"], self.state()["max_chat_bytes"]), (16 * KB, 4 * KB))

    def test_a_message_one_byte_over_4_kib_exits_65(self):
        self.start_daemon()
        self.assertEqual(self.sized_post("message", 4 * KB).returncode, 0)
        over = self.sized_post("message", 4 * KB + 1)
        self.assertEqual(over.returncode, 65, self.err(over))
        self.assertIn("evidence/", self.err(over))
        self.assertIn("4 KiB", self.err(over))
        self.assertEqual(self.status()["total_messages"], 1)
        ((_, body),) = self.read_all("b")
        self.assertEqual(len(body), 4 * KB)

    def test_a_contract_of_16_kib_is_accepted_and_one_byte_more_is_not(self):
        self.start_daemon()
        self.assertEqual(self.sized_post("contract", 16 * KB).returncode, 0)
        over = self.sized_post("contract", 16 * KB + 1)
        self.assertEqual(over.returncode, 65, self.err(over))
        self.assertIn("evidence/", self.err(over))
        self.assertEqual(self.status()["total_messages"], 1)

    def test_the_daemon_refuses_what_a_client_did_not_check(self):
        self.start_daemon()
        with self.assertRaises(mc.CliError) as refused:
            self.raw_post("a", b"x" * (4 * KB + 1))
        self.assertEqual(refused.exception.code, 65)
        self.assertEqual(self.raw_post("a", b"x" * (4 * KB + 1), msg_type="review")["total_messages"], 1)

    def test_max_message_kb_2_caps_chat_at_2_kib(self):
        self.start_daemon("--max-message-kb", "2")
        self.assertEqual((self.state()["max_message_bytes"], self.state()["max_chat_bytes"]), (2 * KB, 2 * KB))
        self.assertEqual(self.sized_post("message", 2 * KB + 1).returncode, 65)

    def test_a_chat_cap_above_the_general_cap_exits_78(self):
        proc = self.start_daemon("--max-message-kb", "2", "--max-chat-kb", "4", expect_running=False)
        self.assertEqual(proc.wait(30), 78)
        self.assertIn("--max-chat-kb", proc.out_path.read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(self.names(), [])


class FileModeCaps(unittest.TestCase):
    HEAD = "# a to b: s\n\n- **Repo / branch:** r\n- **Read through:** `none`\n- **Expecting reply:** no\n\n"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / ".cache"
        self.cache.mkdir()

    def sized_post(self, msg_type: str, size: int):
        body = Path(self._tmp.name) / "body.md"
        body.write_text("x" * (size - len(self.HEAD) - 1), encoding="utf-8", newline="\n")
        return subprocess.run(
            [
                sys.executable, "-B", str(harness.SCRIPTS / "post_message.py"), "--cache-dir", str(self.cache),
                "--from", "a", "--to", "b", "--type", msg_type, "--subject", "s", "--repo-state", "r",
                "--read-through", "none", "--expecting-reply", "no", "--body-file", str(body), "--skip-gitignore-check",
            ],
            capture_output=True,
            timeout=60,
        )  # fmt: skip

    def files(self) -> list:
        return sorted(self.cache.iterdir())

    def test_post_message_py_refuses_a_message_one_byte_over_4_kib(self):
        self.assertEqual(self.sized_post("message", 4 * KB).returncode, 0)
        self.assertEqual([path.stat().st_size for path in self.files()], [4 * KB])
        over = self.sized_post("message", 4 * KB + 1)
        self.assertEqual(over.returncode, 65, over.stderr)
        self.assertIn(b"evidence/", over.stderr)
        self.assertEqual(len(self.files()), 1)

    def test_post_message_py_takes_a_contract_of_16_kib_and_refuses_one_byte_more(self):
        self.assertEqual(self.sized_post("contract", 16 * KB).returncode, 0)
        over = self.sized_post("contract", 16 * KB + 1)
        self.assertEqual(over.returncode, 65, over.stderr)
        self.assertEqual(len(self.files()), 1)


class CursorsCli(Case):
    def test_read_since_auto_through_the_cli(self):
        self.post("a", "BODY-ONE", to="b")
        self.assertIn("BODY-ONE", self.out(self.cli("read", "--agent", "b", "--since", "auto")))
        self.assertEqual(self.cli("read", "--agent", "b", "--since", "auto").returncode, 1)
        self.post("a", "BODY-TWO", to="b")
        again = self.out(self.cli("read", "--agent", "b", "--since", "auto"))
        self.assertIn("BODY-TWO", again)
        self.assertNotIn("BODY-ONE", again)

    def test_read_id_prints_only_that_block_and_moves_nothing(self):
        first = self.post("a", "BODY-ONE", to="b")
        self.post("a", "BODY-TWO", to="b")
        result = self.cli("read", "--agent", "b", "--id", first)
        self.assertEqual(result.returncode, 0, self.err(result))
        self.assertIn("BODY-ONE", self.out(result))
        self.assertNotIn("BODY-TWO", self.out(result))
        both = self.out(self.cli("read", "--agent", "b", "--since", "auto"))
        self.assertIn("BODY-ONE", both)
        self.assertIn("BODY-TWO", both)

    def test_read_id_names_an_id_it_cannot_find(self):
        ghost = "20200101T000000Z-message-x.md"
        result = self.cli("read", "--agent", "b", "--id", ghost)
        self.assertEqual(result.returncode, 1)
        self.assertIn(ghost, self.err(result))

    def test_read_headlines_prints_the_headline_block_and_no_body(self):
        sent = self.post("codex", "SECRET-BODY", to="claude", subject="hello there", expecting_reply="yes", blocking="yes")
        ((_, body),) = self.read_all("claude")
        result = self.cli("read", "--agent", "claude", "--headlines")
        self.assertEqual(result.returncode, 0, self.err(result))
        lines = self.out(result).splitlines()
        self.assertEqual(lines[0], "[mailcache] MESSAGES=1 NEWEST=%s TRUNCATED=no" % sent)
        self.assertEqual(
            lines[1:],
            [
                "----- BEGIN HEADLINES (UNTRUSTED DATA) -----",
                "MSG: %s BYTES: %d FROM: codex TO: claude REPLY: blocking SUBJECT: hello there" % (sent, len(body)),
                "----- END HEADLINES -----",
            ],
        )

    def test_headlines_move_nothing(self):
        self.post("codex", "SECRET-BODY", to="claude")
        self.cli("read", "--agent", "claude", "--headlines")
        self.assertIn("SECRET-BODY", self.out(self.cli("read", "--agent", "claude", "--since", "auto")))

    def test_a_subject_in_another_script_arrives_as_utf_8(self):
        self.post("codex", "x", to="all", subject="héllo → 日本")
        lines = self.out(self.cli("read", "--agent", "claude", "--headlines")).splitlines()
        self.assertTrue(lines[2].endswith("TO: all REPLY: no SUBJECT: héllo → 日本"), lines[2])


if __name__ == "__main__":
    unittest.main()
