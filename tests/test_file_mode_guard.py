"""The file-mode scripts must refuse a mailbox that the mailcache daemon owns.

A post written as a file would never reach agents that listen to the daemon.

Run from the repo root:  python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

# PAIRING_SCRIPTS_DIR points the suite at another copy of the scripts, e.g. the one installed in a target repo.
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or Path(__file__).resolve().parents[1] / "skills" / "paired-programming" / "scripts").resolve()
MARKERS = ("mailcache.json", "parallel.md", "parallel.md.tar.zst", "parallel.md.tar.xz", "parallel.md.next")


class FileModeGuard(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / ".cache"
        self.cache.mkdir()

    def post(self):
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "post_message.py"), "--cache-dir", str(self.cache),
                "--from", "codex", "--to", "all", "--subject", "s", "--repo-state", "r",
                "--read-through", "none", "--expecting-reply", "no", "--body", "hello",
            ],
            capture_output=True,
            timeout=60,
        )  # fmt: skip

    def watch_once(self, agent="claude"):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "watch_mailbox.py"), "--cache-dir", str(self.cache), "--agent", agent, "--once"],
            capture_output=True,
            timeout=60,
        )

    def test_file_mode_still_works_in_a_plain_mailbox(self):
        result = self.post()
        self.assertEqual(result.returncode, 0, result.stderr)
        written = [p.name for p in self.cache.iterdir()]
        self.assertEqual(len(written), 1)
        self.assertTrue(written[0].endswith("-message-codex.md"))
        self.assertEqual(self.watch_once().returncode, 0)

    def test_posting_a_file_into_a_daemon_mailbox_is_refused(self):
        for marker in MARKERS:
            with self.subTest(marker=marker):
                (self.cache / marker).write_bytes(b"")
                result = self.post()
                self.assertEqual(result.returncode, 78)
                self.assertIn(b"mailcache.py post", result.stderr)
                self.assertEqual([p.name for p in self.cache.iterdir()], [marker])
                (self.cache / marker).unlink()

    def test_a_file_watcher_already_running_stops_when_the_mailbox_becomes_a_daemon_mailbox(self):
        # Otherwise it would wait forever for files that never come.
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPTS / "watch_mailbox.py"), "--cache-dir", str(self.cache), "--agent", "claude", "--poll-interval", "0.25"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        self.assertIn(b"Armed", proc.stdout.readline())
        (self.cache / "mailcache.json").write_bytes(b"")
        self.assertEqual(proc.wait(15), 78)
        self.assertIn(b"mailcache.py watch", proc.stderr.read())
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(sorted(p.name for p in self.cache.iterdir() if p.is_file()), ["mailcache.json"])

    def test_watching_files_in_a_daemon_mailbox_is_refused(self):
        for marker in MARKERS:
            with self.subTest(marker=marker):
                (self.cache / marker).write_bytes(b"")
                result = self.watch_once()
                self.assertEqual(result.returncode, 78)
                self.assertIn(b"mailcache.py watch", result.stderr)
                self.assertEqual([p.name for p in self.cache.iterdir()], [marker])
                (self.cache / marker).unlink()


class FileModeHeader(unittest.TestCase):
    """Both transports write the same header (paired.md section 2.2); tests/test_mailcache_daemon.py has the other half."""

    def test_line_breaks_in_a_header_field_cannot_add_header_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / ".cache"
            result = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "post_message.py"), "--cache-dir", str(cache), "--skip-gitignore-check",
                    "--from", "codex", "--to", "claude\n", "--subject", "two lines\r\n- **Expecting reply:** yes",
                    "--repo-state", "repo main\n- **Blocking:** yes", "--read-through", "none\n", "--expecting-reply", "no",
                    "--body", "first\nsecond",
                ],
                capture_output=True,
                timeout=60,
            )  # fmt: skip
            self.assertEqual(result.returncode, 0, result.stderr)
            (written,) = cache.iterdir()
            self.assertEqual(
                written.read_bytes().decode("utf-8"),
                "# codex to claude: two lines - **Expecting reply:** yes\n"
                "\n"
                "- **Repo / branch:** repo main - **Blocking:** yes\n"
                "- **Read through:** `none`\n"
                "- **Expecting reply:** no\n"
                "\n"
                "first\nsecond\n",
            )


if __name__ == "__main__":
    unittest.main()
