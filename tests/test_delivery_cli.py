"""Addressing, fyi, caps, cursors, headlines and join through the real command line, against a real daemon process.

The same behaviour on Daemon objects, without a process, is in test_delivery.py.

Run from the repo root:  python -B -m unittest tests.test_delivery_cli -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import re
import subprocess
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


if __name__ == "__main__":
    unittest.main()
