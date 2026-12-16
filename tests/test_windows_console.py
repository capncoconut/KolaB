"""Windows only: the daemon in a real console, with real key presses and a real window close.

The daemon gets its own hidden console window, so its stdin and stdout are a
terminal exactly as when the human owner starts it by hand.

Run from the repo root:  python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import importlib.util
import io
import json
import os
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# PAIRING_SCRIPTS_DIR points the suite at another copy of the scripts, e.g. the one installed in a target repo.
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or ROOT / "skills" / "paired-programming" / "scripts").resolve()
SCRIPT = SCRIPTS / "mailcache.py"
HELPER = Path(__file__).resolve().with_name("win_console.py")


def _load():
    if "mailcache" in sys.modules:
        return sys.modules["mailcache"]
    spec = importlib.util.spec_from_file_location("mailcache", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mailcache"] = module
    spec.loader.exec_module(module)
    return module


mc = _load()


@unittest.skipUnless(os.name == "nt", "needs a Windows console")
class RealConsole(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / ".cache"
        self.cache.mkdir()

    def hidden_console(self, *command):
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0  # SW_HIDE
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), *command],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startup,
        )
        self.addCleanup(self._reap, proc)
        return proc

    def start_in_hidden_console(self):
        proc = self.hidden_console("serve", "--cache-dir", str(self.cache), "--checkpoint-minutes", "0", "--capacity-mb", "1", "--max-message-kb", "64", "--max-chat-kb", "64")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.assertIsNone(proc.poll(), "daemon exited early")
            state = mc._read_state(self.cache / "mailcache.json") or {}
            if state.get("pid") == proc.pid and state.get("port"):
                return proc
            time.sleep(0.05)
        self.fail("daemon did not start")

    def _reap(self, proc):
        if proc.poll() is None:
            # First its keeper, which would otherwise write into a folder that is being removed, and ask about it.
            state = mc._read_state(self.cache / "mailcache.json") or {}
            block = None
            if state.get("pid") == proc.pid and state.get("memory"):
                block = mc.SharedBuffer.attach(state["memory"], int(state["capacity_bytes"]))
            if block is not None:
                keeper = block.keeper_pid
                block.close()
                if keeper:
                    subprocess.run(["taskkill", "/F", "/PID", str(keeper)], capture_output=True)
            proc.kill()
        proc.wait(10)

    def console(self, proc, *action):
        result = subprocess.run([sys.executable, "-B", str(HELPER), str(proc.pid), *action], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode("utf-8", "replace")

    def wait_for_screen(self, proc, text, seconds=15):
        deadline = time.monotonic() + seconds
        while True:
            shown = self.console(proc, "screen")
            if text in shown:
                return shown
            self.assertLess(time.monotonic(), deadline, "never shown: %r\n--- screen ---\n%s" % (text, shown))
            time.sleep(0.2)

    def post(self, body):
        return mc.call(self.cache, "post", body, sender="codex", type="message")[0]["id"]

    def window_opened_by(self, proc, seconds=20):
        """The process the daemon started in a new console window as its own window closed."""
        query = "(Get-CimInstance Win32_Process -Filter \"ParentProcessId=%d AND Name LIKE 'python%%'\").ProcessId" % proc.pid
        deadline = time.monotonic() + seconds
        while True:
            found = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True, timeout=60).stdout.split()
            if found:
                window = types.SimpleNamespace(pid=int(found[0]))
                self.addCleanup(subprocess.run, ["taskkill", "/F", "/PID", str(window.pid)], capture_output=True)
                return window
            self.assertLess(time.monotonic(), deadline, "the daemon opened no window")
            time.sleep(0.3)

    def wait_until_gone(self, window, seconds=30):
        deadline = time.monotonic() + seconds
        while mc._pid_alive(window.pid):
            self.assertLess(time.monotonic(), deadline, "the window did not close")
            time.sleep(0.1)

    def keeper_of(self, proc, seconds=30):
        """The keeper process of this daemon, once it has reported in."""
        state = mc._read_state(self.cache / "mailcache.json")
        deadline = time.monotonic() + seconds
        while True:
            block = mc.SharedBuffer.attach(state["memory"], int(state["capacity_bytes"]))
            self.assertIsNotNone(block, "the daemon has no shared memory")
            try:
                if block.keeper_pid:
                    return types.SimpleNamespace(pid=block.keeper_pid)
            finally:
                block.close()
            self.assertLess(time.monotonic(), deadline, "no keeper")
            time.sleep(0.05)

    def names(self):
        return sorted(p.name for p in self.cache.iterdir() if p.name != "parallel.md.index")

    def logged(self):
        codec = mc.pick_codec(self.cache, "auto")
        return list(mc.LogFile(self.cache, codec).records())

    def log_name(self):
        return "parallel.md.tar." + ("zst" if mc.zstd_engine() else "xz")

    def test_ctrl_c_asks_to_write_then_compress_and_n_keeps_the_daemon_running(self):
        proc = self.start_in_hidden_console()
        self.wait_for_screen(proc, "Press Ctrl+C to stop. You will be asked to write parallel.md first and then compress it.")
        first = self.post(b"one")

        self.console(proc, "ctrl-c")
        question = "Write parallel.md first, then compress it into %s, then stop? [Y/n]" % self.log_name()
        shown = self.wait_for_screen(proc, question)
        self.assertIn("1 messages are in RAM", shown)
        self.assertEqual(self.names(), ["mailcache.json"])  # nothing is written before the answer

        self.console(proc, "type", "n")
        self.wait_for_screen(proc, "Shutdown cancelled. Nothing was written; still serving.")
        self.assertIsNone(proc.poll())
        second = self.post(b"two")
        self.assertEqual(self.names(), ["mailcache.json"])

        self.console(proc, "ctrl-c")
        deadline = time.monotonic() + 15
        while self.console(proc, "screen").count(question) < 2:
            self.assertLess(time.monotonic(), deadline, "the second Ctrl+C did not ask again")
            time.sleep(0.2)
        self.console(proc, "type", "")  # just Enter: yes
        self.assertEqual(proc.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])

    def test_a_killed_daemon_has_its_keeper_write_parallel_md_then_a_new_window_asks_and_yes_compresses_it(self):
        proc = self.start_in_hidden_console()
        self.wait_for_screen(proc, "asks in a new window about compressing it.")
        keeper = self.keeper_of(proc)
        first = self.post(b"one")
        second = self.post(b"two")
        self.assertEqual(self.names(), ["mailcache.json"])  # only in RAM
        subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)], capture_output=True)
        proc.wait(30)

        window = self.window_opened_by(keeper)
        shown = self.wait_for_screen(window, "Compress it into %s now? [Y/n]" % self.log_name())
        self.assertIn("ended without closing down: it was killed, or it crashed.", shown)
        self.assertIn("were written to parallel.md first", shown)
        self.assertEqual(self.names(), ["parallel.md"])  # written, and nothing is compressed before the answer
        plain = (self.cache / "parallel.md").read_bytes()
        self.assertEqual(list(mc.iter_records(io.BytesIO(plain))), [(first, b"one"), (second, b"two")])
        self.console(window, "type", "y")
        self.wait_for_screen(window, "Compressed it into %s" % self.log_name())
        self.wait_for_screen(window, "Press Enter to close this window.")
        self.console(window, "type", "")
        self.wait_until_gone(window)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])

    def test_n_in_that_window_leaves_parallel_md_for_the_next_start(self):
        proc = self.start_in_hidden_console()
        keeper = self.keeper_of(proc)
        first = self.post(b"one")
        subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)], capture_output=True)
        proc.wait(30)
        window = self.window_opened_by(keeper)
        self.wait_for_screen(window, "Compress it into %s now? [Y/n]" % self.log_name())
        self.console(window, "type", "n")
        self.wait_for_screen(window, "Left parallel.md as it is. The next start compresses it:")
        self.wait_for_screen(window, "Press Enter to close this window.")
        self.console(window, "type", "")
        self.wait_until_gone(window)
        self.assertEqual(self.names(), ["parallel.md"])
        again = self.start_in_hidden_console()
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one")])
        self.assertIsNone(again.poll())

    def test_closing_the_window_writes_parallel_md_then_a_new_window_asks_and_yes_compresses_it(self):
        proc = self.start_in_hidden_console()
        self.wait_for_screen(proc, "Closing this window instead writes parallel.md at once and asks about compressing it in a new window.")
        first = self.post(b"one")
        second = self.post(b"two")
        self.console(proc, "close")
        proc.wait(30)
        self.assertEqual(self.names(), ["parallel.md"])  # written before Windows ended the daemon; its state file is gone
        plain = (self.cache / "parallel.md").read_bytes()
        self.assertEqual(list(mc.iter_records(io.BytesIO(plain))), [(first, b"one"), (second, b"two")])

        window = self.window_opened_by(proc)
        shown = self.wait_for_screen(window, "Compress it into %s now? [Y/n]" % self.log_name())
        self.assertIn("were written to parallel.md first", shown)
        self.assertEqual(self.names(), ["parallel.md"])  # nothing is compressed before the answer
        self.console(window, "type", "y")
        self.wait_for_screen(window, "Compressed it into %s" % self.log_name())
        self.wait_for_screen(window, "Press Enter to close this window.")
        self.console(window, "type", "")
        self.wait_until_gone(window)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])

    def test_no_in_that_window_leaves_parallel_md_and_the_next_start_compresses_it(self):
        proc = self.start_in_hidden_console()
        first = self.post(b"one")
        second = self.post(b"two")
        self.console(proc, "close")
        proc.wait(30)
        window = self.window_opened_by(proc)
        self.wait_for_screen(window, "Compress it into %s now? [Y/n]" % self.log_name())
        self.console(window, "type", "n")
        self.wait_for_screen(window, "Left parallel.md as it is.")
        self.console(window, "type", "")
        self.wait_until_gone(window)
        self.assertEqual(self.names(), ["parallel.md"])

        restarted = self.start_in_hidden_console()  # the next start finishes the job
        self.assertEqual(self.names(), ["mailcache.json", self.log_name()])
        reply, payload = mc.call(self.cache, "read", agent="reader")
        self.assertEqual([item["id"] for item in reply["messages"]], [first, second])
        self.assertEqual(payload, b"onetwo")
        self.assertEqual(json.loads((self.cache / "mailcache.json").read_text(encoding="utf-8"))["pid"], restarted.pid)

    def test_that_window_takes_no_answer_for_a_yes(self):
        record = mc.encode_record("20200101T000000Z-message-codex.md", b"left by a closed window\n")
        (self.cache / "parallel.md").write_bytes(record)
        window = self.hidden_console("closed", "--cache-dir", str(self.cache), "--wait-seconds", "1")
        self.wait_for_screen(window, "Compress it into %s now? [Y/n] (yes in 1 s)" % self.log_name())
        self.wait_for_screen(window, "Compressed it into %s" % self.log_name())  # nobody typed anything
        self.console(window, "type", "")
        self.assertEqual(window.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [("20200101T000000Z-message-codex.md", b"left by a closed window\n")])

    def test_a_windows_logoff_is_held_up_while_the_daemon_writes_compresses_and_exits(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.restype = wt.HWND
        user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        user32.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t)]

        proc = self.start_in_hidden_console()
        first = self.post(b"one")
        deadline = time.monotonic() + 10
        while True:
            hwnd = user32.FindWindowW("mailcache-session", "mailcache %s" % self.cache.resolve())
            if hwnd:
                break
            self.assertLess(time.monotonic(), deadline, "the daemon has no window that hears a logoff")
            time.sleep(0.1)
        answer = ctypes.c_size_t(99)
        # What Windows sends every top-level window when the user logs off. Only this one window gets it here.
        sent = user32.SendMessageTimeoutW(hwnd, 0x0011, 0, 0, 0x0002, 10000, ctypes.byref(answer))
        self.assertTrue(sent, "the daemon did not answer WM_QUERYENDSESSION")
        self.assertEqual(answer.value, 0)  # "not yet": the logoff waits, and Windows shows the user why
        self.assertTrue(any(name.startswith("parallel.md") for name in self.names()), self.names())
        self.assertEqual(proc.wait(30), 0)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one")])


if __name__ == "__main__":
    unittest.main()
