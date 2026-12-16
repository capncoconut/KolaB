"""Tests for skills/paired-programming/scripts/mailcache.py.

Run from the repo root:  python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # the installer copies the skill directory wholesale

import _thread
import contextlib
import importlib.util
import os
import io
import json
import secrets
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# PAIRING_SCRIPTS_DIR points the suite at another copy of the scripts, e.g. the one installed in a target repo.
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or ROOT / "skills" / "paired-programming" / "scripts").resolve()
SCRIPT = SCRIPTS / "mailcache.py"


def _load():
    spec = importlib.util.spec_from_file_location("mailcache", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mailcache"] = module
    spec.loader.exec_module(module)
    return module


mc = _load()


def _no_real_windows(argv):
    raise AssertionError("a unit test tried to open a real console window: %r" % (argv,))


mc._open_console_window = _no_real_windows  # the daemon's follow-up question; real windows are in test_windows_console.py

T0 = datetime(2026, 12, 16, 2, 57, 18, tzinfo=timezone.utc)


def _store(capacity=64 * 1024, max_message=16 * 1024):
    return mc.Store(capacity=capacity, max_message=max_message)


class MessageIds(unittest.TestCase):
    def test_same_second_ids_sort_in_arrival_order(self):
        # A later post whose type/agent sorts lower must still sort after the earlier one,
        # otherwise a cursor comparison skips it.
        store = _store()
        first = store.append("message", "zed", b"one", now=T0)
        second = store.append("handoff", "abe", b"two", now=T0)
        third = store.append("contract", "abe", b"three", now=T0)
        self.assertEqual(first, "20261216T025718Z-message-zed.md")
        self.assertEqual(second, "20261216T025718Z0001-handoff-abe.md")
        self.assertEqual(third, "20261216T025718Z0002-contract-abe.md")
        self.assertLess(first, second)
        self.assertLess(second, third)

    def test_next_second_sorts_after_same_second_burst(self):
        store = _store()
        burst = [store.append("message", "codex", b"x", now=T0) for _ in range(3)]
        later = store.append("contract", "abe", b"y", now=T0 + timedelta(seconds=1))
        self.assertEqual(later, "20261216T025719Z-contract-abe.md")
        self.assertLess(burst[-1], later)

    def test_ids_keep_increasing_when_the_clock_steps_back(self):
        store = _store()
        first = store.append("message", "codex", b"x", now=T0)
        second = store.append("message", "codex", b"y", now=T0 - timedelta(seconds=30))
        self.assertLess(first, second)

    def test_ids_continue_after_a_restart_seeded_from_the_log(self):
        store = _store()
        store.seed("20261216T025718Z0002-contract-abe.md", b"old")
        new = store.append("message", "codex", b"x", now=T0)
        self.assertEqual(new, "20261216T025718Z0003-message-codex.md")

    def test_sender_is_read_from_hyphenated_agent_ids(self):
        self.assertEqual(mc.sender_of("20261216T025718Z-message-team-x.md"), "team-x")
        self.assertEqual(mc.sender_of("20261216T025718Z0007-handoff-x.md"), "x")


class StoreMemory(unittest.TestCase):
    def store(self, capacity=64 * 1024, max_message=16 * 1024):
        return _store(capacity, max_message)

    def test_used_charges_body_bytes_plus_a_per_message_overhead(self):
        store = self.store()
        store.append("message", "codex", b"a" * 100, now=T0)
        store.append("message", "codex", b"b" * 300, now=T0)
        self.assertEqual(store.used, 400 + 2 * mc.RECORD_OVERHEAD)
        self.assertGreaterEqual(mc.RECORD_OVERHEAD, 128)

    def test_append_refuses_a_message_that_does_not_fit(self):
        store = self.store(capacity=2000, max_message=1500)
        store.append("message", "codex", b"a" * 1000, now=T0)
        with self.assertRaises(mc.StoreFull):
            store.append("message", "codex", b"b" * 1000, now=T0)
        self.assertEqual([i for i, _ in store.after("")], ["20261216T025718Z-message-codex.md"])

    def test_append_refuses_a_message_over_the_per_message_limit(self):
        store = self.store(capacity=64 * 1024, max_message=100)
        with self.assertRaises(mc.MessageTooLarge):
            store.append("message", "codex", b"a" * 101, now=T0)

    def test_evict_drops_oldest_persisted_and_keeps_the_rest_byte_exact(self):
        store = self.store()
        bodies = [bytes([65 + i]) * (500 + i) for i in range(5)]
        ids = [store.append("message", "codex", b, now=T0) for b in bodies]
        store.mark_persisted(3)
        dropped = store.evict(target_used=2 * (504 + mc.RECORD_OVERHEAD))
        self.assertEqual(dropped, 3)
        self.assertEqual(store.after(""), [(ids[3], bodies[3]), (ids[4], bodies[4])])
        # the arena is still usable after compaction
        extra = store.append("message", "codex", b"tail", now=T0)
        self.assertEqual(store.after(ids[4]), [(extra, b"tail")])
        self.assertEqual(store.used, 503 + 504 + 4 + 3 * mc.RECORD_OVERHEAD)

    def test_evict_never_drops_messages_that_are_not_in_the_log(self):
        store = self.store()
        ids = [store.append("message", "codex", b"x" * 500, now=T0) for _ in range(4)]
        store.mark_persisted(1)
        self.assertEqual(store.evict(target_used=0), 1)
        self.assertEqual([i for i, _ in store.after("")], ids[1:])
        self.assertEqual(store.evicted_last_id, ids[0])

    def test_after_returns_only_newer_messages_and_can_skip_a_sender(self):
        store = self.store()
        a = store.append("message", "claude", b"a", now=T0)
        b = store.append("message", "codex", b"b", now=T0)
        c = store.append("review", "claude", b"c", now=T0)
        self.assertEqual(store.after(a), [(b, b"b"), (c, b"c")])
        self.assertEqual(store.after("", exclude_sender="claude"), [(b, b"b")])
        self.assertEqual(store.after(c), [])
        # any string works as a cursor, including a bare date
        self.assertEqual(len(store.after("20261215")), 3)
        self.assertEqual(store.after("20261217"), [])


def _shared(test, capacity):
    """A block of shared memory for one test, closed and removed when the test ends."""
    block = mc.SharedBuffer.create("mailcache-test-%s" % secrets.token_hex(8), capacity)
    test.addCleanup(block.remove)
    return block


@unittest.skipUnless(mc.SharedBuffer.supported(), "needs named shared memory: Windows, or Linux with /dev/shm")
class StoreMemoryShared(StoreMemory):
    """The same store, on memory that a second process can map."""

    def store(self, capacity=64 * 1024, max_message=16 * 1024):
        return mc.Store(capacity, max_message, shared=_shared(self, capacity))


@unittest.skipUnless(mc.SharedBuffer.supported(), "needs named shared memory: Windows, or Linux with /dev/shm")
class MemoryAKeeperCanRead(unittest.TestCase):
    """What is not on disk yet must be readable from a second mapping at any instant."""

    CAPACITY = 64 * 1024

    def setUp(self):
        self.block = _shared(self, self.CAPACITY)
        self.store = mc.Store(self.CAPACITY, 16 * 1024, shared=self.block)
        self.bodies = [bytes([65 + i % 26]) * (500 + i) for i in range(40)]
        self.ids = []

    def post(self, count):
        for body in self.bodies[len(self.ids) : len(self.ids) + count]:
            self.ids.append(self.store.append("message", "codex", body, now=T0))

    def seen_by_another_mapping(self):
        other = mc.SharedBuffer.attach(self.block.name, self.CAPACITY)
        self.addCleanup(other.close)
        records, whole = mc.unwritten_records(other.unwritten())
        self.assertTrue(whole)
        return records

    def expected(self, first):
        return list(zip(self.ids[first:], self.bodies[first : len(self.ids)]))

    def test_a_second_mapping_reads_the_messages_that_are_not_on_disk(self):
        self.post(5)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(0))
        self.store.mark_on_disk(2)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(2))
        self.store.mark_on_disk(5)
        self.assertEqual(self.seen_by_another_mapping(), [])
        self.post(1)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(5))

    def test_another_process_reads_them_too(self):
        self.post(3)
        self.store.mark_on_disk(1)
        code = (
            "import importlib.util, json, sys\n"
            "spec = importlib.util.spec_from_file_location('mailcache', sys.argv[1])\n"
            "mc = importlib.util.module_from_spec(spec); sys.modules['mailcache'] = mc; spec.loader.exec_module(mc)\n"
            "block = mc.SharedBuffer.attach(sys.argv[2], int(sys.argv[3]))\n"
            "records, whole = mc.unwritten_records(block.unwritten())\n"
            "print(json.dumps([whole, [[i, len(b)] for i, b in records]]))\n"
        )
        done = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPT), self.block.name, str(self.CAPACITY)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [True, [[i, len(b)] for i, b in self.expected(1)]])

    def test_messages_loaded_from_the_log_at_startup_are_not_reported(self):
        self.store.seed("20261216T025718Z-message-abe.md", b"already in the log")
        self.assertEqual(self.seen_by_another_mapping(), [])
        self.post(1)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(0))

    def test_after_memory_was_freed_they_are_still_found(self):
        self.post(6)
        self.store.mark_persisted(3)
        self.store.mark_on_disk(4)
        self.assertEqual(self.store.evict(target_used=0), 3)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(4))
        self.post(2)
        self.assertEqual(self.seen_by_another_mapping(), self.expected(4))
        self.assertEqual(self.store.after(""), self.expected(3))
        self.store.mark_on_disk(2)  # of the five that are left
        self.assertEqual(self.seen_by_another_mapping(), self.expected(5))

    def test_a_kill_at_any_point_while_memory_is_freed_loses_nothing(self):
        class Killed(Exception):
            pass

        def kill_at(method, calls, before):
            real = getattr(self.block, method)
            state = {"left": calls}

            def stop_here(*args):
                state["left"] -= 1
                if state["left"] < 0 and before:
                    raise Killed()
                real(*args)
                if state["left"] < 0:
                    raise Killed()

            setattr(self.block, method, stop_here)

        points = [("begin_move", 0, True), ("begin_move", 0, False), ("end_move", 0, True), ("end_move", 0, False)]
        points += [("moved", calls, before) for calls in range(0, 12) for before in (True, False)]
        for method, calls, before in points:
            with self.subTest(method=method, calls=calls, before=before):
                self.setUp()
                self.post(30)  # 20 kB; dropping two messages moves the rest down by about 1.2 kB, in many pieces
                self.store.mark_persisted(2)
                self.store.mark_on_disk(9)
                kill_at(method, calls, before)
                with self.assertRaises(Killed):
                    self.store.evict(target_used=0)
                self.assertEqual(self.seen_by_another_mapping(), self.expected(9))
                self.doCleanups()

    def test_a_kill_in_the_middle_of_noting_a_change_leaves_the_state_before_it(self):
        # The four numbers are kept twice. A change is written to the copy not in use first.
        self.post(3)
        self.store.mark_on_disk(1)
        real = self.block._put

        def killed_before_the_switch(offset, value):
            if offset == self.block._ACTIVE:
                raise KeyboardInterrupt
            real(offset, value)

        self.block._put = killed_before_the_switch
        for change in (lambda: self.post(1), lambda: self.store.mark_on_disk(2)):
            with self.assertRaises(KeyboardInterrupt):
                change()
            self.assertEqual(self.seen_by_another_mapping(), self.expected(1)[:2])

    def test_a_message_counts_only_once_all_of_it_is_in_memory(self):
        self.post(2)

        class StopsAfter:
            """The buffer, for a writer that is killed after this many more writes to it."""

            def __init__(self, buffer, writes):
                self.buffer, self.left = buffer, writes

            def __setitem__(self, where, data):
                if not self.left:
                    raise KeyboardInterrupt
                self.left -= 1
                self.buffer[where] = data

        for writes in (0, 1, 2):
            with self.subTest(writes=writes):
                self.store._buf = StopsAfter(self.block.records, writes)
                with self.assertRaises(KeyboardInterrupt):
                    self.store.append("message", "codex", b"never finished", now=T0)
                self.assertEqual(self.seen_by_another_mapping(), self.expected(0))

    def test_memory_of_another_size_is_not_taken_for_it(self):
        self.post(1)
        self.assertIsNone(mc.SharedBuffer.attach(self.block.name, self.CAPACITY // 2))

    def test_numbers_that_cannot_be_right_are_reported_not_followed(self):
        self.post(1)
        self.block._switch(self.CAPACITY + 1, 0, 0, 0)
        other = mc.SharedBuffer.attach(self.block.name, self.CAPACITY)
        self.addCleanup(other.close)
        with self.assertRaises(mc.LogCorrupt):
            other.unwritten()
        self.block._put(self.block._ACTIVE, (1 << 40) + 1)  # not even a copy that exists
        try:
            other.unwritten()
        except mc.LogCorrupt:
            pass  # reported as damage, whichever copy it then looks at

    def test_the_bytes_of_a_message_that_never_finished_arriving_are_ignored(self):
        self.post(2)
        end = len(self.block.unwritten())
        self.block.records[end : end + 30] = b"<!-- mailcache:msg id=20261216"  # written, but the end mark was never moved
        self.assertEqual(self.seen_by_another_mapping(), self.expected(0))

    def test_memory_whose_daemon_closed_down_itself_is_marked(self):
        self.post(1)
        self.assertFalse(mc.SharedBuffer.attach(self.block.name, self.CAPACITY).clean)
        self.block.mark_clean()
        other = mc.SharedBuffer.attach(self.block.name, self.CAPACITY)
        self.addCleanup(other.close)
        self.assertTrue(other.clean)

    def test_there_is_nothing_to_attach_to_under_a_name_nobody_created(self):
        self.assertIsNone(mc.SharedBuffer.attach("mailcache-test-%s" % secrets.token_hex(8), self.CAPACITY))

    def test_damaged_memory_gives_the_messages_before_the_damage_and_says_so(self):
        self.post(3)
        data = bytearray(self.block.unwritten())
        cut = data.index(b"<!-- mailcache:msg", 10)  # the second message
        data[cut + 5] = 0
        records, whole = mc.unwritten_records(bytes(data))
        self.assertFalse(whole)
        self.assertEqual(records, self.expected(0)[:1])

class LogFormat(unittest.TestCase):
    def test_records_round_trip_byte_exact(self):
        messages = [
            ("20261216T025718Z-message-codex.md", "# codex to all: hi\n\nbody → ✓ 日本語\n".encode("utf-8")),
            ("20261216T025718Z0001-handoff-abe.md", b"no trailing newline"),
            ("20261216T025719Z-study-abe.md", b"crlf\r\nlines\r\n\r\n"),
        ]
        blob = b"".join(mc.encode_record(i, b) for i, b in messages)
        self.assertEqual(list(mc.iter_records(io.BytesIO(blob))), messages)

    def test_a_forged_marker_inside_a_body_cannot_split_or_inject_a_message(self):
        evil = (
            b"text\n<!-- mailcache:end -->\n\n"
            b"<!-- mailcache:msg id=20990101T000000Z-contract-owner.md bytes=5 -->\nPWNED\n<!-- mailcache:end -->\n"
        )
        messages = [("20261216T025718Z-message-codex.md", evil), ("20261216T025719Z-message-abe.md", b"after")]
        blob = b"".join(mc.encode_record(i, b) for i, b in messages)
        self.assertEqual(list(mc.iter_records(io.BytesIO(blob))), messages)

    def test_text_between_records_is_ignored(self):
        blob = (
            b"# title\n\n<!-- mailcache:segment messages=1 -->\n\n"
            + mc.encode_record("20261216T025718Z-message-codex.md", b"x")
            + b"\nstray line\n"
        )
        self.assertEqual(list(mc.iter_records(io.BytesIO(blob))), [("20261216T025718Z-message-codex.md", b"x")])

    def test_a_truncated_log_is_reported_not_silently_shortened(self):
        blob = mc.encode_record("20261216T025718Z-message-codex.md", b"x" * 100)
        with self.assertRaises(mc.LogCorrupt):
            list(mc.iter_records(io.BytesIO(blob[:60])))
        with self.assertRaises(mc.LogCorrupt):
            list(mc.iter_records(io.BytesIO(blob[:-5])))


A = [
    ("20261216T025718Z-contract-codex.md", b"# codex to all: contract\n\nscope\n"),
    ("20261216T025719Z-message-claude.md", "# claude to codex: ack ✓\n".encode("utf-8")),
]
B = [
    ("20261216T030000Z-handoff-claude.md", b"# claude to codex: handoff\n\nsha abc1234\n"),
    ("20261216T030001Z-review-codex.md", b"# codex to claude: review\n\napprove\n"),
]


def _fill(records):
    def fill(handle):
        handle.write(b"<!-- mailcache:segment messages=%d -->\n\n" % len(records))
        for msg_id, body in records:
            handle.write(mc.encode_record(msg_id, body))

    return fill


# A bsdtar that writes and reads zstd (Windows ships one as tar.exe), or "".
SYSTEM_TAR = mc.zstd_tar()


def _tarfile_members(path):
    """(name, body) per member, read by Python's own tarfile. None if it cannot open this compression."""
    try:
        archive = tarfile.open(path, "r:xz" if path.name.endswith(".tar.xz") else "r:zst")
    except tarfile.CompressionError:  # .tar.zst before Python 3.14
        return None
    with archive:
        return [(member.name, archive.extractfile(member).read()) for member in archive]


def _a_tar_that_reads(path):
    if os.name == "nt" or path.name.endswith(".tar.zst"):
        return SYSTEM_TAR or (shutil.which("tar") if os.name != "nt" and shutil.which("zstd") else "")
    return shutil.which("tar") or ""


class LogFileContract:
    """Runs once per codec; see the concrete classes below."""

    codec_name = ""

    def codec(self):
        raise NotImplementedError

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log_name = "parallel.md.tar." + self.codec_name
        self.log = self._open()

    def _open(self):
        return mc.LogFile(self.dir, self.codec()())

    def _names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def test_compress_moves_parallel_md_into_the_log_and_removes_it(self):
        self.log.write_staging(_fill(A))
        self.assertEqual(self._names(), ["parallel.md"])
        self.log.compress_pending()
        self.assertEqual(self._names(), [self.log_name])
        self.assertEqual(list(self.log.records()), A)

    def test_every_flush_appends_to_the_same_single_log(self):
        for batch in (A, B):
            self.log.write_staging(_fill(batch))
            self.log.compress_pending()
        self.assertEqual(self._names(), [self.log_name])
        self.assertEqual(list(self.log.records()), A + B)

    def test_the_log_is_a_tar_archive_that_pythons_tarfile_opens(self):
        for batch in (A, B):
            self.log.write_staging(_fill(batch))
            self.log.compress_pending()
        members = _tarfile_members(self.log.archive)
        if members is None:
            self.skipTest("tarfile reads .tar.zst from Python 3.14 on")
        self.assertEqual(len({name for name, _ in members}), 2)  # extracting must not put one write over another
        plain = b"".join(body for _, body in members)
        self.assertEqual(list(mc.iter_records(io.BytesIO(plain))), A + B)
        self.assertLess(plain.index(A[0][1]), plain.index(B[1][1]))

    def test_the_log_is_a_tar_archive_that_the_systems_tar_opens(self):
        for batch in (A, B):
            self.log.write_staging(_fill(batch))
            self.log.compress_pending()
        tar = _a_tar_that_reads(self.log.archive)
        if not tar:
            self.skipTest("no tar on this machine reads %s" % self.log_name)
        listed = subprocess.run([tar, "-tf", self.log_name], cwd=self.dir, capture_output=True, check=True).stdout.split()
        self.assertEqual(len(set(listed)), 2)
        plain = subprocess.run([tar, "-xOf", self.log_name], cwd=self.dir, capture_output=True, check=True).stdout
        self.assertEqual(list(mc.iter_records(io.BytesIO(plain))), A + B)

    def test_a_write_that_exactly_fills_its_tar_blocks_is_followed_correctly(self):
        head = b"<!-- mailcache:segment messages=1 -->\n\n"
        msg_id = "20261216T025718Z-message-codex.md"
        for length in range(1500, 2012):  # some length in here makes the whole file a multiple of 512
            exact = [(msg_id, b"x" * length)]
            if (len(head) + len(mc.encode_record(*exact[0]))) % 512 == 0:
                break
        self.log.write_staging(_fill(exact))
        self.assertEqual(self.log.staging.stat().st_size % 512, 0)
        self.log.compress_pending()
        self.log.write_staging(_fill(B))
        self.log.compress_pending()
        self.assertEqual(list(self.log.records()), exact + B)

    def test_compression_interrupted_mid_frame_is_redone_without_loss_or_duplicates(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good_size = self.log.archive.stat().st_size
        # crash: parallel.md written, journal written, half a frame appended
        self.log.write_staging(_fill(B))
        self.log.journal.write_text(json.dumps({"archive_offset": good_size}), encoding="utf-8")
        with self.log.archive.open("ab") as handle:
            handle.write(b"\x28\xb5\x2f\xfd partial frame garbage")
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)
        self.assertEqual(self._names(), [self.log_name])

    def test_crash_after_the_frame_was_verified_does_not_duplicate_it(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good_size = self.log.archive.stat().st_size
        self.log.write_staging(_fill(B))
        staged = self.log.staging.read_bytes()
        self.log.compress_pending()
        # crash before parallel.md and the journal were removed
        self.log.staging.write_bytes(staged)
        self.log.journal.write_text(json.dumps({"archive_offset": good_size}), encoding="utf-8")
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)

    def test_a_leftover_journal_without_parallel_md_does_not_truncate_the_log(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good_size = self.log.archive.stat().st_size
        self.log.write_staging(_fill(B))
        self.log.compress_pending()
        # crash after parallel.md was removed but before the journal was
        self.log.journal.write_text(json.dumps({"archive_offset": good_size}), encoding="utf-8")
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)
        self.assertEqual(self._names(), [self.log_name])

    def test_the_overflow_file_is_compressed_after_parallel_md(self):
        self.log.write_staging(_fill(A))
        self.log.write_staging(_fill(B), overflow=True)
        self.assertEqual(self._names(), ["parallel.md", "parallel.md.next"])
        self.log.compress_pending()
        self.assertEqual(list(self.log.records()), A + B)
        self.assertEqual(self._names(), [self.log_name])

    def test_export_gives_the_plain_log_including_a_pending_parallel_md(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        self.log.write_staging(_fill(B))
        out = io.BytesIO()
        self.log.export(out)
        self.assertEqual(list(mc.iter_records(io.BytesIO(out.getvalue()))), A + B)

    def test_failed_verification_keeps_parallel_md_and_restores_the_log(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good = self.log.archive.read_bytes()
        self.log.write_staging(_fill(B))
        staged = self.log.staging.read_bytes()

        class ReadsBackWrong(self.codec()):
            def bodies(self, raw):
                return io.BytesIO(b"not what was written")

        broken = mc.LogFile(self.dir, ReadsBackWrong())
        with self.assertRaises(mc.LogCorrupt):
            broken.compress_pending()
        self.assertEqual(self.log.staging.read_bytes(), staged)
        self.assertEqual(self.log.archive.read_bytes(), good)
        # the same files compress cleanly once the fault is gone
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)

    def test_records_can_be_limited_to_a_known_good_length(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good_size = self.log.archive.stat().st_size
        with self.log.archive.open("ab") as handle:
            handle.write(b"frame still being appended")
        self.assertEqual(list(self.log.records(limit=good_size)), A)


    def test_compression_finishes_while_another_process_is_reading_parallel_md(self):
        # Windows refuses to delete a file that is open elsewhere (a reader, a virus scanner).
        self.log.write_staging(_fill(A))
        reader = self.log.staging.open("rb")
        threading.Timer(0.3, reader.close).start()
        self.log.compress_pending()
        self.assertEqual(self._names(), [self.log_name])
        self.assertEqual(list(self.log.records()), A)


class TarMembers(unittest.TestCase):
    """Reading the member contents out of the (already decompressed) tar bytes of a log."""

    def tar(self, *bodies):
        return b"".join(mc._tar_header("parallel-%012d.md" % index, len(body)) + body + b"\0" * (-len(body) % 512) for index, body in enumerate(bodies))

    def read(self, data):
        return mc._TarBody(io.BytesIO(data)).readall()

    def test_members_come_out_one_after_another_without_headers_or_padding(self):
        self.assertEqual(self.read(self.tar(b"one\n", b"", b"x" * 512, b"two\n")), b"one\n" + b"x" * 512 + b"two\n")

    def test_end_of_archive_blocks_another_tar_added_are_ignored(self):
        self.assertEqual(self.read(self.tar(b"one\n") + b"\0" * 1024), b"one\n")

    def test_a_log_that_ends_inside_a_member_is_reported(self):
        whole = self.tar(b"x" * 600)
        for cut in (100, 512 + 300, 512 + 600 + 5):  # inside the header, the contents, the padding
            with self.subTest(cut=cut), self.assertRaises(mc.LogCorrupt):
                self.read(whole[:cut])

    def test_bytes_that_are_no_tar_header_are_reported(self):
        with self.assertRaises(mc.LogCorrupt):
            self.read(self.tar(b"one\n") + b"not a tar header".ljust(512, b"!"))


@unittest.skipUnless(mc._zstd is not None, "needs a zstd decoder to check against: Python 3.14+")
class StoredZstdFrames(unittest.TestCase):
    """The tar header and padding that ToolZstCodec writes itself must be zstd any decoder accepts."""

    def test_python_decodes_them_alone_and_one_after_another(self):
        header = mc._tar_header("parallel-000000000000.md", 5)
        self.assertEqual(mc._zstd.decompress(mc._zstd_stored(header)), header)
        self.assertEqual(mc._zstd.decompress(mc._zstd_stored(header) + mc._zstd_stored(b"\0" * 507)), header + b"\0" * 507)

    def test_nothing_is_stored_as_nothing(self):
        self.assertEqual(mc._zstd_stored(b""), b"")


class XzLogFile(LogFileContract, unittest.TestCase):
    codec_name = "xz"

    def codec(self):
        return mc.XzCodec


class AtomicWrite(unittest.TestCase):
    def test_replacing_a_file_survives_another_process_reading_it(self):
        # Windows refuses to replace a file that is open elsewhere; clients read mailcache.json all the time.
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mailcache.json"
            target.write_bytes(b"old")
            reader = target.open("rb")
            threading.Timer(0.3, reader.close).start()
            mc._write_atomic(target, lambda handle: handle.write(b"new"))
            self.assertEqual(target.read_bytes(), b"new")


@unittest.skipUnless(mc._zstd is not None, "Python has zstd from 3.14 on")
class ZstLogFile(LogFileContract, unittest.TestCase):
    codec_name = "zst"

    def codec(self):
        return mc.ZstCodec


@unittest.skipUnless(SYSTEM_TAR, "needs a bsdtar with zstd, such as the tar.exe of Windows 11")
class ToolZstLogFile(LogFileContract, unittest.TestCase):
    """zstd for a Python that has none: the system's tar does the compressing."""

    codec_name = "zst"

    def codec(self):
        return mc.ToolZstCodec

    def test_no_helper_file_is_left_beside_the_log(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        self.assertEqual(self._names(), [self.log_name])

    def test_a_tar_that_fails_leaves_parallel_md_and_the_log_as_they_were(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good = self.log.archive.read_bytes()
        self.log.write_staging(_fill(B))
        broken = mc.LogFile(self.dir, mc.ToolZstCodec(sys.executable))  # not a tar: exits with an error
        with self.assertRaises(OSError):
            broken.compress_pending()
        self.assertTrue(self.log.staging.exists())
        self.assertEqual(self.log.archive.read_bytes()[: len(good)], good)
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)
        self.assertEqual(self._names(), [self.log_name])

    def test_a_tar_that_fails_halfway_is_reported_as_that_and_leaves_nothing_behind(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        good = self.log.archive.read_bytes()
        self.log.write_staging(_fill(B))
        if os.name == "nt":
            fake = self.dir.parent / (self.dir.name + "-fake-tar.cmd")
            fake.write_text('@if "%1"=="-cf" echo half a frame> %2\r\n@exit /b 3\r\n', encoding="ascii", newline="")
        else:
            fake = self.dir.parent / (self.dir.name + "-fake-tar")
            fake.write_text('#!/bin/sh\n[ "$1" = "-cf" ] && echo "half a frame" > "$2"\nexit 3\n', encoding="ascii")
            fake.chmod(0o755)
        self.addCleanup(fake.unlink)
        broken = mc.LogFile(self.dir, mc.ToolZstCodec(str(fake)))
        with self.assertRaises(OSError) as caught:
            broken.compress_pending()
        self.assertIn("exit 3", str(caught.exception))
        self.assertEqual(self.log.archive.read_bytes(), good)  # nothing of the half frame reached the log
        self.assertEqual(self._names(), ["parallel.md", "parallel.md.journal", self.log_name])
        recovered = self._open()
        recovered.compress_pending()
        self.assertEqual(list(recovered.records()), A + B)

    def test_a_damaged_log_is_reported_not_read_as_if_it_ended_early(self):
        self.log.write_staging(_fill(A))
        self.log.compress_pending()
        with self.log.archive.open("ab") as handle:
            handle.write(b"\x28\xb5\x2f\xfd half a frame")
        with self.assertRaises(mc.LogCorrupt):
            list(self.log.records())


@unittest.skipUnless(mc._zstd is not None and SYSTEM_TAR, "needs both Python 3.14+ and a tar with zstd")
class ZstEnginesAgree(unittest.TestCase):
    """A mailbox may be served by Python 3.13 one day and 3.14 the next. The log must not care."""

    def test_each_engine_continues_and_reads_a_log_the_other_started(self):
        for first, second in ((mc.ZstCodec, mc.ToolZstCodec), (mc.ToolZstCodec, mc.ZstCodec)):
            with self.subTest(started_by=first.__name__), tempfile.TemporaryDirectory() as tmp:
                one = mc.LogFile(Path(tmp), first())
                one.write_staging(_fill(A))
                one.compress_pending()
                two = mc.LogFile(Path(tmp), second())
                two.write_staging(_fill(B))
                two.compress_pending()
                self.assertEqual(list(two.records()), A + B)
                self.assertEqual(list(one.records()), A + B)


class CodecChoice(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def pretend(self, **replaced):
        """Swap module attributes for this test, and forget which tar was found."""
        for name, value in replaced.items():
            self.addCleanup(setattr, mc, name, getattr(mc, name))
            setattr(mc, name, value)
        mc._zstd_tar_found.clear()
        self.addCleanup(mc._zstd_tar_found.clear)

    def log_name(self, requested="auto"):
        return mc.LogFile(self.dir, mc.pick_codec(self.dir, requested)).archive.name

    @unittest.skipUnless(mc._zstd is not None, "Python has zstd from 3.14 on")
    def test_a_new_log_is_tar_zst_written_by_python_itself_when_it_can(self):
        self.assertIsInstance(mc.pick_codec(self.dir, "auto"), mc.ZstCodec)
        self.assertEqual(self.log_name(), "parallel.md.tar.zst")

    @unittest.skipUnless(SYSTEM_TAR, "needs a bsdtar with zstd, such as the tar.exe of Windows 11")
    def test_a_python_without_zstd_still_writes_tar_zst_through_the_systems_tar(self):
        self.pretend(_zstd=None)
        self.assertIsInstance(mc.pick_codec(self.dir, "auto"), mc.ToolZstCodec)
        self.assertEqual(self.log_name(), "parallel.md.tar.zst")

    def test_tar_xz_is_the_fallback_when_nothing_on_the_machine_does_zstd(self):
        self.pretend(_zstd=None, _tar_candidates=lambda: [])
        self.assertEqual(self.log_name(), "parallel.md.tar.xz")
        with self.assertRaises(mc.ConfigError):
            mc.pick_codec(self.dir, "zst")

    def test_a_tar_is_tried_not_trusted(self):
        self.pretend(_tar_candidates=lambda: [sys.executable])  # runs, but is no tar
        self.assertEqual(mc.zstd_tar(), "")

    def test_an_existing_log_fixes_the_codec(self):
        (self.dir / "parallel.md.tar.xz").write_bytes(b"")
        self.assertEqual(self.log_name(), "parallel.md.tar.xz")
        with self.assertRaises(mc.ConfigError):
            mc.pick_codec(self.dir, "zst")

    def test_two_logs_in_one_mailbox_are_refused(self):
        (self.dir / "parallel.md.tar.xz").write_bytes(b"")
        (self.dir / "parallel.md.tar.zst").write_bytes(b"")
        with self.assertRaises(mc.ConfigError):
            mc.pick_codec(self.dir, "auto")

    def test_a_zstd_log_cannot_be_read_where_nothing_does_zstd(self):
        self.pretend(_zstd=None, _tar_candidates=lambda: [])
        (self.dir / "parallel.md.tar.zst").write_bytes(b"")
        with self.assertRaises(mc.ConfigError):
            mc.pick_codec(self.dir, "auto")


def _codec_class():
    return type(mc.make_codec("zst" if mc.zstd_engine() else "xz"))


class DaemonInProcess(unittest.TestCase):
    """Drives the Daemon object directly, for cases that need a fault or a keypress injected."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def daemon(self, **kw):
        options = dict(capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0)
        options.update(kw)
        daemon = mc.Daemon(self.dir, **options)
        daemon.open()
        self.addCleanup(self.wait_idle, daemon)  # no compression thread may outlive the temp directory
        return daemon

    def names(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name != "parallel.md.index")

    def log_name(self):
        return "parallel.md.tar." + _codec_class().name

    def logged(self):
        return list(mc.LogFile(self.dir, _codec_class()()).records())

    def wait_idle(self, daemon, seconds=120):
        deadline = time.monotonic() + seconds
        with daemon.cond:
            while daemon.persisting:
                if time.monotonic() >= deadline:
                    raise AssertionError("the write never finished")
                daemon.cond.wait(1)

    # -- the question asked at shutdown ----------------------------------------

    def answer(self, reply):
        asked = []

        def ask(prompt):
            asked.append(prompt)
            if isinstance(reply, BaseException):
                raise reply
            return reply

        daemon = self.daemon(ask=ask, interactive=True)
        return daemon.confirm_shutdown(), asked

    def test_the_question_names_both_steps_and_enter_means_yes(self):
        confirmed, asked = self.answer("")
        self.assertTrue(confirmed)
        self.assertEqual(len(asked), 1)
        self.assertIn("Write parallel.md first, then compress it into %s, then stop?" % self.log_name(), asked[0])

    def test_only_an_explicit_no_cancels(self):
        self.assertTrue(self.answer("y")[0])
        self.assertTrue(self.answer(" YES ")[0])
        self.assertFalse(self.answer("n")[0])
        self.assertFalse(self.answer("no")[0])
        self.assertFalse(self.answer("what?")[0])

    def test_a_closed_terminal_cannot_answer_so_the_log_is_written(self):
        self.assertTrue(self.answer(EOFError())[0])

    def test_ctrl_c_at_the_question_cancels_the_shutdown(self):
        self.assertFalse(self.answer(KeyboardInterrupt())[0])

    # -- Ctrl+C in the daemon's own terminal -----------------------------------

    def serve_with_keypresses(self, daemon, driver):
        """Run serve_forever in this (main) thread while `driver` posts and presses Ctrl+C."""
        failure = []

        def run():
            try:
                deadline = time.monotonic() + 10
                while not (mc._read_state(self.dir / "mailcache.json") or {}).get("port"):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                driver()
                if not daemon.stopped.wait(20):
                    raise AssertionError("the daemon was still serving 20 s after the test was done with it")
            except BaseException as exc:  # never leave the main thread serving forever
                failure.append(exc)
                daemon.stopped.set()

        thread = threading.Thread(target=run)
        handled = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP") if hasattr(signal, name)]
        saved = {sig: signal.getsignal(sig) for sig in handled}
        daemon.claim()
        thread.start()
        try:
            code = daemon.serve_forever()
        finally:
            thread.join(20)  # first: a key the driver still presses must not reach the test runner's own handlers
            for sig, handler in saved.items():
                signal.signal(sig, handler)
        if failure:
            raise failure[0]
        return code

    def post(self, body):
        return mc.call(self.dir, "post", body, sender="codex", type="message")[0]["id"]

    def test_ctrl_c_asks_first_and_no_keeps_serving_then_yes_writes_compresses_and_stops(self):
        answers = ["n", "y"]
        asked = []
        seen = {}

        def ask(prompt):
            asked.append(prompt)
            return answers.pop(0)

        daemon = self.daemon(ask=ask, interactive=True)

        def driver():
            seen["first"] = self.post(b"one")
            _thread.interrupt_main()  # Ctrl+C, answered "n"
            deadline = time.monotonic() + 10
            while len(asked) < 1:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            time.sleep(0.8)
            seen["second"] = self.post(b"two")  # still serving after the cancel
            seen["names_after_no"] = self.names()
            _thread.interrupt_main()  # Ctrl+C, answered "y"

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(len(asked), 2)
        self.assertIn("Write parallel.md first, then compress it", asked[0])
        self.assertEqual(seen["names_after_no"], ["mailcache.json"])
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(seen["first"], b"one"), (seen["second"], b"two")])

    def test_a_second_ctrl_c_while_the_log_is_being_written_does_not_abort_the_write(self):
        release = threading.Event()

        class Slow(_codec_class()):
            def append(self, *args, **kwargs):
                release.wait(10)
                return super().append(*args, **kwargs)

        daemon = self.daemon(ask=lambda prompt: "y", interactive=True)
        daemon.log.codec = Slow()
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            _thread.interrupt_main()  # Ctrl+C, answered "y": the write starts and the compression stalls
            deadline = time.monotonic() + 10
            while not daemon.persisting:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            _thread.interrupt_main()  # impatient second Ctrl+C
            time.sleep(1.0)
            release.set()

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_bug_in_the_terminal_loop_still_writes_the_log_before_the_daemon_dies(self):
        def ask(prompt):
            raise RuntimeError("terminal exploded")

        daemon = self.daemon(ask=ask, interactive=True)
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            _thread.interrupt_main()

        with self.assertRaises(RuntimeError):
            self.serve_with_keypresses(daemon, driver)
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])
        self.assertEqual(self.names(), [self.log_name()])

    # -- Ctrl+Break, a kill signal, a hang-up -------------------------------------

    def wait_until(self, condition, seconds=10):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def signal_daemon(self, name):
        """Deliver a signal to the serving main thread, once the daemon handles it."""
        signum = getattr(signal, name)
        self.wait_until(lambda: callable(signal.getsignal(signum)))
        _thread.interrupt_main(signum)

    @unittest.skipUnless(hasattr(signal, "SIGBREAK"), "Ctrl+Break is a Windows key")
    def test_ctrl_break_asks_first_like_ctrl_c(self):
        answers = ["n", "y"]
        asked = []

        def ask(prompt):
            asked.append((prompt, self.names()))
            return answers.pop(0)

        daemon = self.daemon(ask=ask, interactive=True)
        seen = {}

        def driver():
            seen["id"] = self.post(b"one")
            self.signal_daemon("SIGBREAK")
            self.wait_until(lambda: len(asked) >= 1)
            time.sleep(0.8)
            self.assertFalse(daemon.stopped.is_set())  # "n" keeps it serving
            self.signal_daemon("SIGBREAK")

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(len(asked), 2)
        self.assertIn("Write parallel.md first, then compress it", asked[0][0])
        self.assertEqual(asked[0][1], ["mailcache.json"])  # nothing is written before the answer
        self.assertEqual(self.logged(), [(seen["id"], b"one")])

    def test_a_kill_signal_at_a_terminal_writes_at_once_then_asks_and_no_keeps_serving(self):
        answers = ["n", "y"]
        asked = []
        said = []

        def ask_within(prompt, seconds):
            asked.append((prompt, seconds, self.names()))
            return answers.pop(0)

        daemon = self.daemon(ask_within=ask_within, interactive=True, say=said.append)
        seen = {}

        def driver():
            seen["first"] = self.post(b"one")
            self.signal_daemon("SIGTERM")
            self.wait_until(lambda: len(asked) >= 1)
            time.sleep(0.8)
            seen["second"] = self.post(b"two")  # "n": still serving
            self.signal_daemon("SIGTERM")

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(len(asked), 2)
        prompt, seconds, names_when_asked = asked[0]
        self.assertIn("then stop? [Y/n]", prompt)
        self.assertIn(self.log_name(), prompt)
        self.assertGreater(seconds, 0)
        # Whoever sent the signal may not wait for an answer, so the messages are on disk before the question.
        self.assertTrue(any(name.startswith("parallel.md") for name in names_when_asked), names_when_asked)
        self.assertTrue(any("SIGTERM" in line for line in said), said)
        self.assertEqual(self.logged(), [(seen["first"], b"one"), (seen["second"], b"two")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_kill_signal_nobody_answers_still_writes_compresses_and_stops(self):
        def ask_within(prompt, seconds):
            raise TimeoutError

        daemon = self.daemon(ask_within=ask_within, interactive=True)
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            self.signal_daemon("SIGTERM")

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_kill_signal_without_a_terminal_writes_compresses_and_stops_without_asking(self):
        def nobody(*args):
            raise AssertionError("there is no terminal to ask at")

        daemon = self.daemon(ask=nobody, ask_within=nobody, interactive=False)
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            self.signal_daemon("SIGTERM")

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])
        self.assertEqual(self.names(), [self.log_name()])

    # -- Windows is logging off or shutting down -----------------------------------

    @unittest.skipUnless(os.name == "nt", "Windows announces a logoff with a window message")
    def test_a_windows_logoff_is_held_up_while_the_log_is_written_and_compressed(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.ShutdownBlockReasonQuery.argtypes = [wt.HWND, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]

        def nobody(*args):
            raise AssertionError("Windows asks the user itself; the terminal is not used")

        daemon = self.daemon(ask=nobody, ask_within=nobody, interactive=True)
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            self.wait_until(lambda: daemon.session_window)
            seen["answer"] = user32.SendMessageW(daemon.session_window, 0x0011, 0, 0)  # WM_QUERYENDSESSION
            seen["names"] = self.names()
            reason = ctypes.create_unicode_buffer(256)
            size = wt.DWORD(256)
            if user32.ShutdownBlockReasonQuery(daemon.session_window, reason, ctypes.byref(size)):
                seen["reason"] = reason.value

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(seen["answer"], 0)  # "not yet": Windows then shows the user what it is waiting for
        self.assertTrue(any(name.startswith("parallel.md") for name in seen["names"]), seen["names"])  # on disk before Windows had its answer
        self.assertIn("parallel.md", seen.get("reason", "no reason was registered"))
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])
        self.assertEqual(self.names(), [self.log_name()])

    @unittest.skipUnless(os.name == "nt", "Windows announces a logoff with a window message")
    def test_a_forced_windows_shutdown_that_does_not_ask_first_still_gets_parallel_md_written(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        daemon = self.daemon(interactive=True)
        seen = {}

        def driver():
            seen["id"] = self.post(b"must survive")
            self.wait_until(lambda: daemon.session_window)
            user32.SendMessageW(daemon.session_window, 0x0016, 1, 0)  # WM_ENDSESSION, the session is ending
            seen["names"] = self.names()

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertTrue(any(name.startswith("parallel.md") for name in seen["names"]), seen["names"])  # before the message returned
        self.assertEqual(self.logged(), [(seen["id"], b"must survive")])

    @unittest.skipUnless(os.name == "nt", "Windows announces a logoff with a window message")
    def test_a_windows_logoff_that_was_called_off_changes_nothing(self):
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        daemon = self.daemon(interactive=True, ask=lambda prompt: "y")
        seen = {}

        def driver():
            seen["id"] = self.post(b"one")
            self.wait_until(lambda: daemon.session_window)
            user32.SendMessageW(daemon.session_window, 0x0016, 0, 0)  # WM_ENDSESSION, the session is NOT ending
            time.sleep(1.2)
            seen["names"] = self.names()
            seen["stopped"] = daemon.stopped.is_set()
            if not seen["stopped"]:
                _thread.interrupt_main()  # end the test: Ctrl+C, answered yes

        self.assertEqual(self.serve_with_keypresses(daemon, driver), 0)
        self.assertEqual(seen["names"], ["mailcache.json"])
        self.assertFalse(seen["stopped"])

    # -- the console window is closed ------------------------------------------

    def test_closing_the_window_asks_about_the_rest_in_a_window_of_its_own(self):
        opened = []
        daemon = self.daemon(follow_up=opened.append)
        daemon.post("codex", "message", b"one")
        daemon.window_closed()
        self.assertEqual(self.names(), ["parallel.md"])
        asks = [sys.executable, str(SCRIPT), "closed", "--cache-dir", str(daemon.cache_dir), "--daemon-pid", str(os.getpid())]
        self.assertEqual(opened, [asks + ["--codec", daemon.log.codec.name]])

    def test_that_window_compresses_the_way_the_daemon_was_told_to(self):
        opened = []
        daemon = self.daemon(follow_up=opened.append, codec="xz", level=1)
        first = daemon.post("codex", "message", b"one")["id"]
        daemon.window_closed()
        argv = [arg for arg in opened[0][2:] if arg != str(os.getpid())]  # this process is the "daemon" and is not going away
        argv[argv.index("--daemon-pid") : argv.index("--daemon-pid") + 1] = ["--daemon-pid", "0"]
        self.assertEqual(argv[-4:], ["--codec", "xz", "--level", "1"])
        self.addCleanup(setattr, mc, "_ask_within", mc._ask_within)
        mc._ask_within = lambda prompt, seconds: "y"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mc.main(argv), 0)
        self.assertEqual(self.names(), ["parallel.md.tar.xz"])
        self.assertEqual(list(mc.LogFile(self.dir, mc.XzCodec()).records()), [(first, b"one")])

    def test_closing_the_window_with_everything_in_the_log_opens_no_window(self):
        opened = []
        daemon = self.daemon(follow_up=opened.append)
        daemon.post("codex", "message", b"one")
        daemon.flush()
        daemon.window_closed()
        self.assertEqual(opened, [])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_window_that_cannot_be_opened_does_not_stop_the_write(self):
        def broken(argv):
            raise OSError("cannot start a process now")

        daemon = self.daemon(follow_up=broken)
        daemon.post("codex", "message", b"one")
        daemon.window_closed()
        self.assertEqual(self.names(), ["parallel.md"])


    def test_closing_the_window_writes_parallel_md_and_the_next_start_compresses_it(self):
        daemon = self.daemon()
        first = daemon.post("codex", "message", b"one")["id"]
        second = daemon.post("claude", "handoff", b"two")["id"]
        written = daemon.emergency_write()
        self.assertEqual(written.name, "parallel.md")
        self.assertEqual(self.names(), ["parallel.md"])
        with self.assertRaises(mc.Refusal):
            daemon.post("codex", "message", b"too late")
        restarted = self.daemon()
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])
        self.assertEqual(restarted.status()["total_messages"], 2)

    def test_closing_the_window_during_compression_saves_the_newer_messages_separately(self):
        release = threading.Event()

        class Slow(_codec_class()):
            def append(self, *args, **kwargs):
                release.wait(10)
                return super().append(*args, **kwargs)

        daemon = self.daemon()
        daemon.log.codec = Slow()
        first = daemon.post("codex", "message", b"one")["id"]
        flusher = threading.Thread(target=daemon.flush)
        flusher.start()
        deadline = time.monotonic() + 10
        while not (daemon.persisting and daemon.log.journal.exists()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        second = daemon.post("codex", "message", b"two")["id"]  # arrives while parallel.md is being compressed
        written = daemon.emergency_write()
        self.assertEqual(written.name, "parallel.md.next")
        self.assertEqual(list(mc.iter_records(io.BytesIO(written.read_bytes()))), [(second, b"two")])
        self.assertEqual(list(mc.iter_records(io.BytesIO(daemon.log.staging.read_bytes()))), [(first, b"one")])
        release.set()
        flusher.join(20)
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_parallel_md_written_at_window_close_is_not_written_twice_if_the_daemon_lives_on(self):
        daemon = self.daemon()
        first = daemon.post("codex", "message", b"one")["id"]
        daemon.emergency_write()
        daemon.shutdown("owner")  # e.g. the logoff was cancelled and the owner then stops normally
        self.assertEqual(self.logged(), [(first, b"one")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_closing_the_window_with_nothing_unwritten_writes_nothing(self):
        daemon = self.daemon()
        daemon.post("codex", "message", b"one")
        daemon.flush()
        self.assertIsNone(daemon.emergency_write())
        self.assertEqual(self.names(), [self.log_name()])

    # -- the log cannot be written ---------------------------------------------

    def failing(self, daemon):
        good = daemon.log.codec

        class DiskFull(type(good)):
            def append(self, *args, **kwargs):
                raise OSError(28, "No space left on device")

        daemon.log.codec = DiskFull()
        return good

    def test_shutdown_refuses_to_stop_while_the_log_cannot_be_written(self):
        daemon = self.daemon()
        first = daemon.post("codex", "message", b"one")["id"]
        good = self.failing(daemon)
        with self.assertRaises(mc.Refusal) as caught:
            daemon.shutdown("owner")
        self.assertIn("No space left", str(caught.exception))
        self.assertFalse(daemon.stopped.is_set())
        second = daemon.post("codex", "message", b"two")["id"]  # still serving, nothing lost
        daemon.log.codec = good
        daemon.shutdown("owner")
        self.assertTrue(daemon.stopped.is_set())
        self.assertEqual(self.logged(), [(first, b"one"), (second, b"two")])
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_post_is_refused_not_dropped_when_the_buffer_is_full_and_the_log_cannot_be_written(self):
        daemon = self.daemon(flush_at=1.0)
        good = self.failing(daemon)
        posted = []
        body = b"x" * 60000
        with self.assertRaises(mc.Refusal) as caught:
            for _ in range(40):
                posted.append(daemon.post("codex", "message", body)["id"])
        self.assertEqual(caught.exception.kind, "busy")
        self.assertEqual(len(posted), 17)  # 17 x 60,256 bytes fit in 1 MiB; the 18th does not
        self.assertEqual(daemon.status()["messages_in_ram"], 17)
        daemon.log.codec = good
        posted.append(daemon.post("codex", "message", body)["id"])  # the retry writes the log and makes room
        daemon.flush()
        self.assertEqual([i for i, _ in self.logged()], posted)

    def test_memory_freed_while_a_failed_write_waits_does_not_lose_count_of_what_is_written(self):
        # parallel.md is on disk but cannot be compressed. The buffer fills meanwhile, so the oldest
        # messages, which are in the log, are dropped from RAM, and that renumbers the ones left.
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0)
        daemon.open()
        body = b"x" * 60000
        posted = [daemon.post("codex", "message", body)["id"] for _ in range(16)]
        daemon.flush()  # 16 in the log, 4 of them kept in RAM
        self.assertEqual(daemon.status()["messages_in_ram"], 4)
        good = self.failing(daemon)
        for _ in range(14):  # the 13th writes parallel.md (12 messages); the 14th has to free memory to fit
            posted.append(daemon.post("codex", "message", body)["id"])
            self.wait_idle(daemon)
        self.assertIn("No space left", daemon.status()["persist_error"])
        self.assertEqual(daemon.status()["messages_in_ram"], 14)
        daemon.log.codec = good
        done = threading.Event()
        threading.Thread(target=lambda: (daemon.flush(), done.set()), daemon=True).start()
        self.assertTrue(done.wait(30), "flush never came back")
        self.addCleanup(self.wait_idle, daemon)
        self.assertEqual(daemon.status()["unwritten"], 0)
        self.assertEqual([i for i, _ in self.logged()], posted)

    def test_a_fault_while_noting_a_finished_write_is_reported_and_nothing_waits_for_ever(self):
        daemon = self.daemon()
        daemon.post("codex", "message", b"one")

        def broken(count):
            raise RuntimeError("a fault in the bookkeeping")

        daemon.store.mark_persisted = broken
        said = []

        def flush():
            try:
                daemon.flush()
                said.append("flushed")
            except mc.Refusal as exc:
                said.append(str(exc))

        worker = threading.Thread(target=flush, daemon=True)
        worker.start()
        worker.join(20)
        try:
            self.assertFalse(worker.is_alive(), "flush never came back")
        finally:
            with daemon.cond:  # so that a daemon which does wait for ever cannot hold up the tests after this one
                daemon.persisting = False
                daemon.cond.notify_all()
        self.assertIn("a fault in the bookkeeping", said[0])
        self.assertIn("a fault in the bookkeeping", daemon.status()["persist_error"])
        self.assertFalse(daemon.status()["persisting"])

    # -- the timed write ---------------------------------------------------------

    def test_the_checkpoint_clock_starts_when_a_message_arrives_not_when_the_daemon_starts(self):
        daemon = self.daemon(checkpoint_s=0.6)
        time.sleep(0.8)  # idle for longer than the interval, but holding nothing unwritten
        daemon.post("codex", "message", b"one")
        self.assertIsNone(daemon.status("claude")["wrote"])
        time.sleep(0.8)
        wrote = daemon.status("claude")["wrote"]
        self.assertEqual((wrote["messages"], wrote["reason"]), (1, "checkpoint"))
        self.wait_idle(daemon)
        self.assertEqual(self.names(), [self.log_name()])

    def test_a_failed_compression_is_retried_by_a_later_check(self):
        daemon = self.daemon(checkpoint_s=0.3)
        first = daemon.post("codex", "message", b"one")["id"]
        good = self.failing(daemon)
        time.sleep(0.4)
        self.assertEqual(daemon.status("claude")["wrote"]["messages"], 1)
        self.wait_idle(daemon)
        self.assertIn("No space left", daemon.status()["persist_error"])
        self.assertIn("parallel.md", self.names())  # safe on disk, not yet compressed
        daemon.log.codec = good
        daemon.status("claude")
        self.wait_idle(daemon)
        self.assertEqual(daemon.status()["persist_error"], "")
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one")])

    def test_the_daemon_writes_on_its_own_once_a_message_has_waited_the_interval(self):
        daemon = self.daemon(checkpoint_s=0.3)
        first = daemon.post("codex", "message", b"one")["id"]
        daemon.tick()
        self.assertEqual(self.names(), [])  # too early
        time.sleep(0.4)
        daemon.tick()
        self.wait_idle(daemon)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(daemon.status()["last_write"]["by"], "daemon")
        self.assertEqual(self.logged(), [(first, b"one")])

    def test_the_timed_write_never_happens_when_it_is_switched_off(self):
        daemon = self.daemon(checkpoint_s=0)
        daemon.post("codex", "message", b"one")
        time.sleep(0.2)
        daemon.tick()
        self.assertEqual(self.names(), [])

    def test_a_failing_timed_write_is_retried_later_not_in_a_tight_loop(self):
        daemon = self.daemon(checkpoint_s=0.2)
        first = daemon.post("codex", "message", b"one")["id"]
        good = daemon.log.codec
        attempts = []

        class DiskFull(type(good)):
            def append(self, *args, **kwargs):
                attempts.append(1)
                raise OSError(28, "No space left on device")

        daemon.log.codec = DiskFull()
        time.sleep(0.3)
        for _ in range(20):  # the daemon ticks about twice a second
            daemon.tick()
            self.wait_idle(daemon)
        self.assertEqual(len(attempts), 1)
        daemon.log.codec = good
        time.sleep(1.1)
        daemon.tick()
        self.wait_idle(daemon)
        self.assertEqual(self.names(), [self.log_name()])
        self.assertEqual(self.logged(), [(first, b"one")])

    # -- starting after a crash --------------------------------------------------

    def leave_state(self, **fields):
        state = {"pid": os.getpid(), "host": socket.gethostname(), "port": 0, "token": "old"}
        state.update(fields)
        (self.dir / "mailcache.json").write_text(json.dumps(state), encoding="utf-8")

    def test_a_state_file_left_by_a_crash_during_startup_does_not_block_the_next_start(self):
        # After a reboot the old pid can belong to some other live process, so the pid alone proves nothing.
        self.leave_state(started_utc="2020-01-01T00:00:00Z")
        daemon = self.daemon()
        daemon.claim()
        self.assertEqual(json.loads((self.dir / "mailcache.json").read_text(encoding="utf-8"))["token"], daemon.token)
        daemon.release_state()

    def test_a_daemon_that_is_starting_right_now_is_not_pushed_aside(self):
        self.leave_state(started_utc=mc._utc_text())
        daemon = self.daemon()
        with self.assertRaises(mc.Refusal) as caught:
            daemon.claim()
        self.assertEqual(caught.exception.kind, "already")
        self.assertIn("mailcache.json", str(caught.exception))  # names the file to delete if it is a leftover
        self.assertEqual(json.loads((self.dir / "mailcache.json").read_text(encoding="utf-8"))["token"], "old")

    def test_an_unreadable_state_file_left_by_a_power_loss_does_not_block_the_next_start(self):
        (self.dir / "mailcache.json").write_bytes(b"\x00" * 64)
        daemon = self.daemon()
        daemon.claim()
        self.assertEqual(json.loads((self.dir / "mailcache.json").read_text(encoding="utf-8"))["token"], daemon.token)
        daemon.release_state()

    # -- reading in pieces -----------------------------------------------------

    def test_reads_are_cut_to_a_budget_and_resume_from_the_last_id_across_log_and_ram(self):
        daemon = self.daemon(capacity=8192, max_message=1024, read_budget=1500)
        posted = []
        for index in range(40):
            body = (b"%02d" % index) * 250  # 500 bytes each
            posted.append((daemon.post("codex", "message", body)["id"], body))
            daemon.status("claude")  # the agent check that triggers writes at 90%
            self.wait_idle(daemon)
        self.assertLess(daemon.status()["messages_in_ram"], 40)  # some now live only in the log
        got = []
        since = ""
        for _ in range(100):
            reply = daemon.read(agent="reader", since=since)
            items = reply["items"]
            self.assertLessEqual(sum(size for _, size, _ in items), 1500)
            got.extend((msg_id, body) for msg_id, _, body in items)
            if not reply["truncated"]:
                break
            since = items[-1][0]
        self.assertEqual(got, posted)

    def test_last_n_reaches_into_the_log_when_ram_does_not_hold_enough(self):
        daemon = self.daemon(capacity=8192, max_message=1024)
        posted = []
        for index in range(40):
            posted.append(daemon.post("codex", "message", (b"%02d" % index) * 250)["id"])
            daemon.status("claude")
            self.wait_idle(daemon)
        in_ram = daemon.status()["messages_in_ram"]
        self.assertLess(in_ram, 30)
        reply = daemon.read(agent="reader", last=30)
        self.assertEqual([msg_id for msg_id, _, _ in reply["items"]], posted[-30:])


class AfterTheWindowClosed(unittest.TestCase):
    """`mailcache.py closed`, the question the daemon leaves behind in a new window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0, follow_up=lambda argv: None)
        daemon.open()
        self.first = daemon.post("codex", "message", b"one")["id"]
        self.second = daemon.post("claude", "handoff", b"two")["id"]
        daemon.window_closed()
        self.log_name = daemon.log.archive.name

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def logged(self):
        return list(mc.LogFile(self.dir, mc.pick_codec(self.dir, "auto")).records())

    def closed(self, *answers):
        """Run the command with these answers typed (an exception means that happened instead)."""
        left = list(answers)
        asked = []

        def ask_within(prompt, seconds):
            asked.append((prompt, seconds))
            answer = left.pop(0) if left else TimeoutError()
            if isinstance(answer, BaseException):
                raise answer
            return answer

        self.addCleanup(setattr, mc, "_ask_within", mc._ask_within)
        mc._ask_within = ask_within
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = mc.main(["closed", "--cache-dir", str(self.dir)])
        return code, said.getvalue(), asked

    def test_it_says_what_was_written_and_asks_before_compressing(self):
        self.assertEqual(self.names(), ["parallel.md"])
        code, said, asked = self.closed("y")
        self.assertEqual(code, 0)
        self.assertIn("parallel.md", said)
        self.assertIn("Compress it into %s now? [Y/n]" % self.log_name, asked[0][0])
        self.assertGreater(asked[0][1], 0)
        self.assertEqual(self.names(), [self.log_name])
        self.assertEqual(self.logged(), [(self.first, b"one"), (self.second, b"two")])

    def test_enter_means_yes(self):
        self.assertEqual(self.closed("")[0], 0)
        self.assertEqual(self.names(), [self.log_name])

    def test_nobody_at_the_window_means_yes_so_it_never_waits_forever(self):
        code, said, asked = self.closed(TimeoutError(), TimeoutError())
        self.assertEqual(code, 0)
        self.assertEqual(self.names(), [self.log_name])
        self.assertEqual(self.logged(), [(self.first, b"one"), (self.second, b"two")])

    def test_no_leaves_parallel_md_for_the_next_start(self):
        code, said, asked = self.closed("n")
        self.assertEqual(code, 1)
        self.assertEqual(self.names(), ["parallel.md"])
        self.assertIn("serve", said)  # how it gets compressed later

    def test_it_leaves_the_files_alone_while_a_daemon_has_the_mailbox_again(self):
        state = {"pid": os.getpid(), "host": socket.gethostname(), "port": 0, "token": "x", "started_utc": mc._utc_text()}
        (self.dir / "mailcache.json").write_text(json.dumps(state), encoding="utf-8")
        before = (self.dir / "parallel.md").read_bytes()
        code, said, asked = self.closed("y")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.names(), ["mailcache.json", "parallel.md"])
        self.assertEqual((self.dir / "parallel.md").read_bytes(), before)

    def test_with_nothing_left_it_asks_nothing(self):
        mc.LogFile(self.dir, mc.pick_codec(self.dir, "auto")).compress_pending()  # a new daemon got there first
        code, said, asked = self.closed()
        self.assertEqual(code, 0)
        self.assertFalse(any("Compress" in prompt for prompt, _ in asked))
        self.assertEqual(self.names(), [self.log_name])


@unittest.skipUnless(mc.SharedBuffer.supported(), "needs named shared memory: Windows, or Linux with /dev/shm")
class WhatAKilledDaemonLeftInMemory(unittest.TestCase):
    """The daemon objects here are simply abandoned, which is all a kill leaves: the memory and the files."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def daemon(self, **kw):
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0, shared=True, **kw)
        daemon.open()
        self.addCleanup(daemon.memory.remove)
        self.addCleanup(self.wait_idle, daemon)
        return daemon

    def wait_idle(self, daemon, seconds=120):
        deadline = time.monotonic() + seconds
        with daemon.cond:
            while daemon.persisting:
                if time.monotonic() >= deadline:
                    raise AssertionError("the write never finished")
                daemon.cond.wait(1)

    def post(self, daemon, *texts):
        return [(daemon.post("codex", "message", text)["id"], text) for text in texts]

    def log(self):
        return mc.LogFile(self.dir, _codec_class()())

    def recover(self, daemon):
        return mc.recover_memory(self.log(), daemon.memory.name, daemon.store.capacity)

    def names(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name != "parallel.md.index")

    def everything(self):
        log = self.log()
        log.compress_pending()
        self.assertEqual(self.names(), [log.archive.name])
        return list(log.records())

    def test_messages_that_were_only_in_ram_are_written_to_parallel_md(self):
        daemon = self.daemon()
        logged = self.post(daemon, b"one", b"two")
        daemon.flush()
        in_ram = self.post(daemon, b"three", b"four")
        found = self.recover(daemon)
        self.assertEqual((found["messages"], found["bytes"], found["damaged"]), (2, 9, False))
        self.assertEqual(self.names(), ["parallel.md", self.log().archive.name])
        self.assertEqual(self.everything(), logged + in_ram)

    def test_the_file_it_writes_is_a_parallel_md_like_any_other(self):
        daemon = self.daemon()
        posted = self.post(daemon, b"one")
        self.recover(daemon)
        text = (self.dir / "parallel.md").read_bytes()
        self.assertTrue(text.startswith(mc._LOG_TITLE))  # the first write of this log
        self.assertIn(b"<!-- mailcache:segment messages=1 bytes=3 by=keeper reason=killed ", text)
        self.assertEqual(list(mc.iter_records(io.BytesIO(text))), posted)

    def test_with_a_parallel_md_still_waiting_the_rest_goes_beside_it(self):
        daemon = self.daemon()
        waiting = self.post(daemon, b"one")
        good = daemon.log.codec

        class DiskFull(type(good)):
            def append(self, *args, **kwargs):
                raise OSError(28, "No space left on device")

        daemon.log.codec = DiskFull()
        with self.assertRaises(mc.Refusal):
            daemon.flush()
        in_ram = self.post(daemon, b"two")
        self.assertEqual(self.recover(daemon)["messages"], 1)
        self.assertLessEqual({"parallel.md", "parallel.md.next"}, set(self.names()))
        self.assertEqual(self.everything(), waiting + in_ram)

    def test_a_kill_between_writing_parallel_md_and_noting_it_writes_nothing_twice(self):
        daemon = self.daemon()
        posted = self.post(daemon, b"one", b"two")
        daemon.store.mark_on_disk = lambda count: None  # killed right after the file was written
        self.assertIsNotNone(daemon.emergency_write())
        self.assertIsNone(self.recover(daemon))
        self.assertEqual(self.everything(), posted)

    def test_recovering_a_second_time_finds_nothing(self):
        daemon = self.daemon()
        posted = self.post(daemon, b"one")
        self.assertIsNotNone(self.recover(daemon))
        self.assertTrue(daemon.memory.clean)  # which is how the keeper learns that a new daemon took it
        self.assertEqual(self.everything(), posted)
        self.assertIsNone(self.recover(daemon))
        self.assertEqual(self.everything(), posted)

    def test_damaged_memory_still_gives_up_the_messages_before_the_damage(self):
        daemon = self.daemon()
        posted = self.post(daemon, b"one", b"two", b"three")
        records = daemon.memory.records
        second = bytes(records[:1024]).index(b"<!-- mailcache:msg", 10)
        records[second + 5 : second + 6] = b"\0"
        found = self.recover(daemon)
        self.assertEqual((found["messages"], found["damaged"]), (1, True))
        self.assertEqual(self.everything(), posted[:1])

    def test_memory_that_cannot_be_read_is_reported_to_the_next_daemon(self):
        killed = self.daemon()
        self.post(killed, b"one")
        killed.memory._switch(killed.store.capacity + 1, 0, 0, 0)
        self.stale_state(killed)
        report = self.successor().recover_left_behind()
        self.assertIsNone(report["found"])
        self.assertIn("damaged", report["error"])

    def test_on_the_way_out_a_parallel_md_that_still_waits_counts_as_a_file(self):
        daemon = self.daemon()
        self.post(daemon, b"one")
        good = daemon.log.codec

        class DiskFull(type(good)):
            def append(self, *args, **kwargs):
                raise OSError(28, "No space left on device")

        daemon.log.codec = DiskFull()
        with self.assertRaises(mc.Refusal):
            daemon.flush()
        self.assertIn("parallel.md", self.names())
        daemon.drop_memory()
        self.assertTrue(daemon.memory.clean)

    def test_a_daemon_that_closed_down_itself_leaves_nothing_to_recover(self):
        daemon = self.daemon()
        posted = self.post(daemon, b"one")
        self.assertFalse(daemon.memory.clean)
        daemon.shutdown("owner")
        self.assertTrue(daemon.memory.clean)  # at once: its keeper must not take it for killed in its last moments
        self.assertIsNone(self.recover(daemon))
        self.assertEqual(self.everything(), posted)

    def test_a_closed_window_wrote_everything_itself(self):
        daemon = self.daemon(follow_up=lambda argv: None)
        posted = self.post(daemon, b"one", b"two")
        daemon.window_closed()
        self.assertIsNone(self.recover(daemon))
        self.assertEqual(self.everything(), posted)

    def test_messages_written_while_a_log_was_compressing_are_not_reported_as_unwritten(self):
        daemon = self.daemon()
        body = b"x" * 60000
        posted = [daemon.post("codex", "message", body)["id"] for _ in range(16)]
        self.assertIsNotNone(daemon.status("claude")["wrote"])  # 90%: parallel.md written, compression started
        self.wait_idle(daemon)
        posted.append(daemon.post("codex", "message", b"after")["id"])
        self.assertEqual(self.recover(daemon)["messages"], 1)
        self.assertEqual([i for i, _ in self.everything()], posted)

    def test_a_writer_id_too_long_for_its_record_is_refused(self):
        daemon = self.daemon()
        daemon.post("a" * 64, "message", b"fits")
        with self.assertRaises(mc.Refusal) as caught:
            daemon.post("a" * 65, "message", b"does not")
        self.assertEqual(caught.exception.kind, "rejected")
        self.assertIn("longer than 64 characters", str(caught.exception))
        self.assertEqual(daemon.status()["messages_in_ram"], 1)

    def test_shared_memory_is_only_used_when_asked_for(self):
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024)
        self.assertIsNone(daemon.memory)

    def test_without_room_for_shared_memory_the_daemon_serves_from_private_memory_and_says_why(self):
        def no_room(name, capacity):
            raise OSError(28, "No space left on device")

        real = mc.SharedBuffer.create
        mc.SharedBuffer.create = no_room
        self.addCleanup(setattr, mc.SharedBuffer, "create", real)
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, shared=True)
        self.assertIsNone(daemon.memory)
        self.assertIn("1.0 MiB of shared memory could not be allocated", daemon.no_keeper)
        self.assertIn("No space left on device", daemon.no_keeper)
        daemon.open()
        self.assertEqual(len(self.post(daemon, b"still served")), 1)
        self.assertEqual(daemon.start_keeper(), 0)  # nothing for a keeper to hold

    def test_on_a_system_without_named_memory_the_daemon_says_so(self):
        real = mc.SharedBuffer.supported
        mc.SharedBuffer.supported = staticmethod(lambda: False)
        self.addCleanup(setattr, mc.SharedBuffer, "supported", staticmethod(real))
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, shared=True)
        self.assertIsNone(daemon.memory)
        self.assertIn("no named memory", daemon.no_keeper)

    # -- the daemon that is started next -----------------------------------------

    def stale_state(self, killed=None, **fields):
        """The mailcache.json of a daemon whose process is gone."""
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(60)
        state = {
            "pid": gone.pid,
            "host": socket.gethostname(),
            "port": 50000,
            "token": "0" * 32,
            "started_utc": mc._utc_text(),
            "capacity_bytes": 1 << 20,
            "max_message_bytes": 64 * 1024,
            "log": self.log().archive.name,
            "memory": "",
        }
        if killed is not None:
            state.update(memory=killed.memory.name, capacity_bytes=killed.store.capacity)
        state.update(fields)
        (self.dir / "mailcache.json").write_text(json.dumps(state), encoding="utf-8")
        return state

    def successor(self):
        daemon = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0)
        daemon.claim()
        self.addCleanup(daemon.release_state)
        return daemon

    def test_the_next_daemon_takes_what_a_killed_one_left_in_memory(self):
        killed = self.daemon()
        posted = self.post(killed, b"one", b"two")
        state = self.stale_state(killed)
        after = self.successor()
        report = after.recover_left_behind()
        self.assertEqual(report["pid"], state["pid"])
        self.assertEqual((report["found"]["messages"], report["error"]), (2, ""))
        after.open()
        self.assertEqual(after.store.after(""), posted)

    def test_the_next_daemon_reports_that_the_memory_is_gone_and_when_the_disk_was_last_written(self):
        killed = self.daemon()
        self.post(killed, b"one")
        killed.flush()
        self.wait_idle(killed)
        self.stale_state(memory="mailcache-test-%s" % secrets.token_hex(8))  # no memory of that name is left
        report = self.successor().recover_left_behind()
        self.assertIsNone(report["found"])
        self.assertEqual(report["error"], "")
        self.assertRegex(report["last_write"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC$")

    def test_with_no_file_on_disk_there_is_no_time_of_a_last_write(self):
        self.stale_state()
        self.assertEqual(self.successor().recover_left_behind()["last_write"], "")

    def test_a_state_file_left_by_a_start_that_never_served_means_no_loss(self):
        self.stale_state(port=0)
        self.assertIsNone(self.successor().recover_left_behind())

    def test_there_is_no_report_after_a_daemon_that_closed_down(self):
        self.assertIsNone(self.successor().recover_left_behind())

    def test_a_start_is_refused_while_another_process_finishes_the_log_of_a_killed_daemon(self):
        finishing = mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024)
        finishing.role = "finishing"
        finishing.claim()
        self.addCleanup(finishing.release_state)
        with self.assertRaises(mc.Refusal) as caught:
            mc.Daemon(self.dir, capacity=1 << 20, max_message=64 * 1024).claim()
        self.assertEqual(caught.exception.kind, "already")
        self.assertIn("still writing what the last daemon", str(caught.exception))

    # -- what the daemon tells its keeper ---------------------------------------------

    def test_a_closed_window_leaves_the_question_to_the_new_window_not_to_the_keeper(self):
        daemon = self.daemon(follow_up=lambda argv: None)
        self.post(daemon, b"one")
        daemon.window_closed()
        self.assertTrue(daemon.memory.clean)

    def test_when_no_window_could_be_opened_the_question_is_left_for_the_keeper(self):
        def no_window(argv):
            raise OSError("no desktop")

        daemon = self.daemon(follow_up=no_window)
        self.post(daemon, b"one")
        daemon.window_closed()
        self.assertFalse(daemon.memory.clean)
        self.assertIn("parallel.md", self.names())

    def test_on_the_way_out_memory_that_holds_an_unwritten_message_is_left_for_the_keeper(self):
        daemon = self.daemon()
        self.post(daemon, b"one")
        daemon.drop_memory()
        self.assertFalse(daemon.memory.clean)
        if os.name != "nt":
            self.assertTrue(os.path.exists("/dev/shm/" + daemon.memory.name))

    def test_on_the_way_out_memory_whose_messages_are_all_in_a_file_is_given_up(self):
        daemon = self.daemon()
        self.post(daemon, b"one")
        daemon.flush()
        self.wait_idle(daemon)
        daemon.drop_memory()
        self.assertTrue(daemon.memory.clean)
        if os.name != "nt":
            self.assertFalse(os.path.exists("/dev/shm/" + daemon.memory.name))


class ACompressorLeftRunning(unittest.TestCase):
    """A run that was killed while compressing can leave the program that compressed for it at work."""

    def test_the_next_run_waits_for_it_instead_of_writing_the_same_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        log = mc.LogFile(folder, _codec_class()())
        message = ("20261216T025718Z-message-abe.md", b"kept")
        log.write_staging(lambda handle: handle.write(mc._LOG_TITLE + mc.encode_record(*message)))
        mc._write_atomic(log.journal, lambda handle: handle.write(b'{"archive_offset": 0}'))
        left_open = (folder / "parallel.md.frame").open("wb")
        let_go = []

        def keep_writing():
            until = time.monotonic() + 1.0
            while time.monotonic() < until:
                left_open.write(b"the frame of the run that was killed " * 64)
                left_open.flush()
                time.sleep(0.01)
            let_go.append(time.monotonic())
            left_open.close()

        other = threading.Thread(target=keep_writing)
        other.start()
        try:
            self.assertEqual(log.compress_pending(), 1)
            done = time.monotonic()
        finally:
            other.join()
        self.assertEqual(list(log.records()), [message])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [log.archive.name])
        if os.name == "nt":  # an open file cannot be deleted there, so it had to wait
            self.assertGreaterEqual(done, let_go[0])


class SomeoneToAsk(unittest.TestCase):
    """Questions go to a terminal only. The real terminals are in test_windows_console.py and PosixTerminal."""

    def test_the_null_device_a_pipe_and_a_file_are_not_terminals(self):
        read_end, write_end = os.pipe()
        with open(os.devnull, "r+", encoding="utf-8") as null, os.fdopen(read_end) as pipe, tempfile.TemporaryFile("w+") as file:
            os.close(write_end)
            for name, stream in (("null device", null), ("pipe", pipe), ("file", file), ("not a file at all", io.StringIO())):
                with self.subTest(stream=name):
                    self.assertFalse(mc._at_terminal(stream))


@unittest.skipIf(os.name == "nt", "the Windows branch needs a console; see test_windows_console.py")
class AskingWithATimeLimit(unittest.TestCase):
    def ask(self, typed, seconds=0.3, close=False):
        read_end, write_end = os.pipe()
        source = os.fdopen(read_end, "r", encoding="utf-8")
        self.addCleanup(source.close)
        if typed:
            os.write(write_end, typed)
        if close or typed:
            os.close(write_end)
        else:
            self.addCleanup(os.close, write_end)
        with contextlib.redirect_stdout(io.StringIO()):
            return mc._ask_within("question? ", seconds, source)

    def test_a_typed_line_is_the_answer(self):
        self.assertEqual(self.ask(b"n\n"), "n")

    def test_no_answer_in_time_raises_timeout(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.ask(b"")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_closed_terminal_raises_eof(self):
        with self.assertRaises(EOFError):
            self.ask(b"", close=True)


@unittest.skipIf(os.name == "nt", "Windows has no owner-only file mode; the folder's permissions apply")
class OwnerOnlyFiles(unittest.TestCase):
    def test_the_state_file_and_the_log_are_readable_by_their_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.umask(0o022)
            self.addCleanup(os.umask, old)
            daemon = mc.Daemon(tmp, capacity=1 << 20, max_message=64 * 1024, checkpoint_s=0)
            daemon.claim()
            daemon.open()
            daemon.publish(1)
            daemon.post("codex", "message", b"one")
            daemon.emergency_write()
            modes = {p.name: p.stat().st_mode & 0o777 for p in Path(tmp).iterdir()}
            self.assertEqual(modes, {"mailcache.json": 0o600, "parallel.md": 0o600})
            mc.LogFile(Path(tmp), daemon.log.codec).compress_pending()
            self.assertEqual(daemon.log.archive.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
