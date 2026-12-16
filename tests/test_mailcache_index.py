"""Tests for Stage 3: zstd default level 3, parallel.md.index member index, and cursor persistence.

Run from the repo root:  python -B -m unittest tests.test_mailcache_index -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import importlib.util
import json
import lzma
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(os.environ.get("PAIRING_SCRIPTS_DIR") or ROOT / "skills" / "paired-programming" / "scripts").resolve()
SCRIPT = SCRIPTS / "mailcache.py"

sys.path.insert(0, str(ROOT / "tests"))
import test_delivery as delivery
import test_mailcache_daemon as harness

mc = delivery.mc
KB = 1024


def _count_codec_reads(daemon):
    """Wrap daemon.log.codec.bodies to record (window_bytes, archive_size) for every compressed slice opened."""
    calls = []
    orig_bodies = daemon.log.codec.bodies

    def counting_bodies(raw):
        calls.append((getattr(raw, "_left", None), daemon.log.archive_size()))
        return orig_bodies(raw)

    daemon.log.codec.bodies = counting_bodies
    return calls


def _recompress_archive_solid(daemon) -> None:
    """Recompress the daemon's multi-member archive into one solid compressed stream (any codec)."""
    archive = daemon.log.archive
    with archive.open("rb", buffering=0) as raw:
        with daemon.log.codec.raw_tar(raw) as stream:
            plain_tar = stream.read()
    if daemon.log.codec.name == "xz":
        archive.write_bytes(lzma.compress(plain_tar))
    elif mc._zstd is not None:
        archive.write_bytes(mc._zstd.compress(plain_tar, 19))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "solid.tar")
            dst = Path(tmp, "solid.zst")
            src.write_bytes(plain_tar)
            made = mc._run_tool([daemon.log.codec.tar, "-cf", dst.name, "--format", "raw", "--zstd", src.name], cwd=tmp)
            if made.returncode != 0:
                raise RuntimeError("bsdtar failed to compress solid tar: %s" % made.stderr)
            archive.write_bytes(dst.read_bytes())


class CompressionLevel(unittest.TestCase):
    def test_the_default_level_for_zst_is_3_and_level_still_overrides(self):
        self.assertEqual(mc.ZstCodec.default_level, 3)
        self.assertEqual(mc.ToolZstCodec.default_level, 3)
        self.assertEqual(mc.XzCodec.default_level, 6)
        with tempfile.TemporaryDirectory() as tmp:
            d = mc.Daemon(Path(tmp), capacity=1 << 20, max_message=64 * KB, checkpoint_s=0, level=1, follow_up=lambda a: None)
            self.assertEqual(d.log.level, 1)


class MemberIndexInProcess(delivery.InProcess):
    def _build_multi_member_archive(self, n_members=5, msgs_per_member=2, body_size=200):
        """Return (daemon, list of member msg_id lists) with every member compressed and evicted."""
        d = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.10, flush_at=0.90)
        groups = []
        for m in range(n_members):
            ids = []
            for j in range(msgs_per_member):
                body = ("m%d-j%d-" % (m, j)) + ("x" * body_size)
                ids.append(self.send(d, "a", to="b", subject="s%d-%d" % (m, j), body=body))
            groups.append(ids)
            d.flush("a")
        # Evict everything down to keep_bytes so older members are only in the archive.
        with d.cond:
            d.store.evict(0)
        return d, groups

    def test_a_read_of_an_old_message_opens_only_the_member_that_holds_it(self):
        d, groups = self._build_multi_member_archive(n_members=5, msgs_per_member=2)
        target_id = groups[2][0]  # middle member (index 2 of 0..4)
        # Re-open fresh daemon so startup uses the index cleanly.
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05)
        with d2.cond:
            d2.store.evict(0)
        calls = _count_codec_reads(d2)
        res = d2.read(agent="b", ids=[target_id])
        self.assertEqual(self.ids(res), [target_id])
        self.assertEqual(len(calls), 1, f"Expected 1 member opened for read --id, got {len(calls)}: {calls}")
        self.assertLess(calls[0][0], calls[0][1], f"Expected single member slice, not whole archive: {calls}")

        # Also test forward read --since starting in member 3 up to end of member 4.
        calls.clear()
        res2 = d2.read(agent="b", since=groups[2][1])
        self.assertEqual(self.ids(res2), groups[3] + groups[4])
        self.assertEqual(len(calls), 2, f"Expected 2 members opened (members 3 and 4), got {len(calls)}")
        self.assertLess(sum(c[0] for c in calls), d2.log.archive_size())

    def test_startup_reads_only_the_tail_members(self):
        d, groups = self._build_multi_member_archive(n_members=6, msgs_per_member=2, body_size=400)
        index_path = self.dir / mc.INDEX_NAME
        self.assertTrue(index_path.is_file())
        # Open a fresh daemon with a small keep_bytes so only the last 1-2 members are needed.
        d2 = mc.Daemon(self.dir, capacity=16 * KB, max_message=4 * KB, keep=0.10, flush_at=0.90, checkpoint_s=0, follow_up=lambda a: None)
        self.addCleanup(self.wait_idle, d2)
        calls = _count_codec_reads(d2)
        d2.open()
        self.assertEqual(d2.total, 12)
        self.assertEqual(len(calls), 1, f"Expected startup to decompress only 1 tail slice, got {len(calls)}")
        self.assertLess(calls[0][0], calls[0][1], f"Startup decompressed the entire archive instead of tail: {calls}")
        # Still holds the newest messages in RAM.
        self.assertIn(groups[-1][-1], d2.store.ids)
        self.assertNotIn(groups[0][0], d2.store.ids)

    def test_a_missing_index_is_rebuilt_and_gives_the_same_answers(self):
        d, groups = self._build_multi_member_archive(n_members=4, msgs_per_member=2)
        index_path = self.dir / mc.INDEX_NAME
        index_path.unlink()
        said = []
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05, say=said.append)
        self.assertTrue(index_path.is_file())
        self.assertTrue(any("index" in s.lower() or mc.INDEX_NAME in s for s in said), f"Expected rebuild message, got {said}")
        self.assertEqual(d2.total, 8)
        all_ids = [i for g in groups for i in g]
        self.assertEqual(self.ids(d2.read(agent="b")), all_ids)

    def test_an_index_longer_than_the_archive_is_rebuilt(self):
        d, groups = self._build_multi_member_archive(n_members=3, msgs_per_member=2)
        index_path = self.dir / mc.INDEX_NAME
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["archive_size"] = d.log.archive_size() + 99999
        index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        said = []
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05, say=said.append)
        rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["archive_size"], d2.log.archive_size())
        self.assertEqual(len(rebuilt["members"]), 3)
        self.assertEqual(d2.total, 6)

    def test_an_archive_that_grew_without_the_daemon_is_indexed_from_where_the_index_ends(self):
        d, groups = self._build_multi_member_archive(n_members=3, msgs_per_member=2)
        size_before = d.log.archive_size()
        # Simulate keeper or `closed` appending a 4th member directly via LogFile without updating the index.
        extra_id = "20990101T000000Z-message-a.md"
        extra_body = delivery.text("a", to="b", subject="from-keeper", body="recovered")
        raw_log = mc.LogFile(self.dir, d.log.codec, d.log.level)
        raw_log.write_staging(lambda h: h.write(mc.encode_record(extra_id, extra_body)))
        self.assertEqual(raw_log.compress_pending(), 1)
        size_after = raw_log.archive_size()
        self.assertGreater(size_after, size_before)

        d2 = mc.Daemon(self.dir, capacity=128 * KB, max_message=16 * KB, keep=0.05, checkpoint_s=0, follow_up=lambda a: None)
        self.addCleanup(self.wait_idle, d2)
        scanned_starts = []
        orig_scan = d2.log.scan_members

        def spy_scan(start=0, limit=None):
            scanned_starts.append(start)
            return orig_scan(start=start, limit=limit)

        d2.log.scan_members = spy_scan
        d2.open()
        self.assertEqual(scanned_starts, [size_before], f"Expected incremental scan from {size_before}, got {scanned_starts}")
        self.assertEqual(d2.total, 7)
        idx = json.loads((self.dir / mc.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(idx["archive_size"], size_after)
        self.assertEqual(len(idx["members"]), 4)
        self.assertEqual(idx["members"][-1]["last_id"], extra_id)

    def test_cursors_survive_a_stale_member_list(self):
        d, groups = self._build_multi_member_archive(n_members=3, msgs_per_member=2)
        d.read(agent="b")  # advances b's cursor to groups[-1][-1] and saves index
        saved_cursor = d.cursors["b"]
        self.assertEqual(saved_cursor, groups[-1][-1])

        # Case 1: archive grew without daemon (keeper case).
        extra_id = "20990101T000000Z-message-a.md"
        raw_log = mc.LogFile(self.dir, d.log.codec, d.log.level)
        raw_log.write_staging(lambda h: h.write(mc.encode_record(extra_id, delivery.text("a", to="b", body="new"))))
        raw_log.compress_pending()
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05)
        self.assertEqual(d2.cursors.get("b"), saved_cursor)
        self.assertEqual(self.ids(d2.read(agent="b", since="auto")), [extra_id])

        # Case 2: member list is corrupt / longer than archive, yet JSON still parses -> cursors survive.
        index_path = self.dir / mc.INDEX_NAME
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["archive_size"] = d2.log.archive_size() + 50000
        data["members"] = "corrupt"
        index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        d3 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05)
        self.assertEqual(d3.cursors.get("b"), extra_id)
        on_disk = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["cursors"].get("b"), extra_id)

    def test_with_the_index_deleted_messages_repeat_and_none_is_skipped(self):
        d, groups = self._build_multi_member_archive(n_members=2, msgs_per_member=2)
        d.read(agent="b")
        self.assertEqual(self.ids(d.read(agent="b", since="auto")), [])
        (self.dir / mc.INDEX_NAME).unlink()
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05)
        all_ids = [i for g in groups for i in g]
        self.assertEqual(self.ids(d2.read(agent="b", since="auto")), all_ids)

    def test_a_cursor_move_and_a_finishing_compression_lose_neither_update(self):
        d = self.daemon(capacity=256 * KB, max_message=16 * KB, keep=0.25, flush_at=0.90)
        errors = []
        stop = threading.Event()
        posted_ids = []

        def writer():
            try:
                for i in range(12):
                    mid = self.send(d, "a", to="b", subject="r%d" % i, body="x" * 200)
                    posted_ids.append(mid)
                    d.flush("a")
            except BaseException as exc:
                errors.append(exc)
            finally:
                stop.set()

        def reader():
            try:
                while not stop.is_set():
                    d.read(agent="b", since="auto")
                    time.sleep(0.005)
                d.read(agent="b", since="auto")
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=reader)
        t1.start()
        t2.start()
        t1.join(60)
        t2.join(60)
        self.assertEqual(errors, [])
        self.wait_idle(d)
        idx = json.loads((self.dir / mc.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(idx["archive_size"], d.log.archive_size())
        self.assertEqual(len(idx["members"]), 12)
        self.assertEqual(idx["cursors"].get("b"), posted_ids[-1])

    def test_join_shows_an_evicted_contract_without_reading_the_log_from_the_start(self):
        d = self.daemon(capacity=64 * KB, max_message=16 * KB, keep=0.05)
        c1 = self.send(d, "claude", to="all", msg_type="contract", subject="Initial contract", body="rules v1")
        c_own = self.send(d, "claude", to="neon", msg_type="contract", subject="Claude private", body="v1")
        self.send(d, "codex", to="neon", msg_type="contract", subject="Codex private", body="v2")
        d.flush("claude")
        for i in range(4):
            self.send(d, "a", to="b", subject="chatter %d" % i, body="z" * 400)
            d.flush("a")
        d.read(agent="b")  # returning agent so join checks contract + unread only
        d.read(agent="claude")
        d2 = self.daemon(capacity=16 * KB, max_message=4 * KB, keep=0.10)
        self.assertNotIn(c1, d2.store.ids)
        calls = _count_codec_reads(d2)
        reply_b, _ = d2.join("b")
        self.assertEqual(reply_b["contract"]["id"], c1)
        self.assertEqual(reply_b["contract"]["subject"], "Initial contract")
        self.assertEqual(reply_b["contract"]["to"], "all")
        # Own evicted contract is still visible to its author even after another author wrote to the same recipient.
        reply_claude, _ = d2.join("claude")
        self.assertEqual(reply_claude["contract"]["id"], c_own)
        self.assertEqual(calls, [], "Finding an evicted contract in join must not decompress the log")

    def test_new_agent_join_counts_evicted_all_messages_accurately(self):
        d = self.daemon(capacity=64 * KB, max_message=16 * KB, keep=0.05)
        for m in range(6):
            for j in range(10):
                self.send(d, "a", to="all", subject="all-%d-%d" % (m, j), body="x" * 200)
            d.flush("a")
        d2 = self.daemon(capacity=16 * KB, max_message=4 * KB, keep=0.10)
        self.assertTrue(d2.store.evicted_last_id)
        # Ensure more than JOIN_HEADLINES messages were evicted so the count cannot come from the last 20 alone.
        self.assertGreater(d2.total - len(d2.store), mc.JOIN_HEADLINES)
        reply, _ = d2.join("newbie")
        self.assertEqual(len(reply["headlines"]), mc.JOIN_HEADLINES)
        self.assertEqual(reply["older"], 60 - mc.JOIN_HEADLINES)

    def test_the_index_is_owner_only_and_written_by_replace(self):
        d = self.daemon(capacity=64 * KB, max_message=16 * KB)
        self.send(d, "a", to="b", body="hi")
        d.read(agent="b")
        index_path = self.dir / mc.INDEX_NAME
        self.assertTrue(index_path.is_file())
        self.assertFalse(index_path.with_name(index_path.name + ".tmp").exists())
        if os.name != "nt":
            mode = stat.S_IMODE(index_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_after_window_close_and_restart_the_index_is_beside_the_log_and_parses(self):
        d = self.daemon(capacity=64 * KB, max_message=16 * KB)
        mid = self.send(d, "a", to="b", subject="before-close", body="saved")
        d.window_closed()
        self.assertTrue((self.dir / mc.LOG_NAME).is_file())
        # Simulate `mailcache.py closed` compressing parallel.md without the daemon.
        mc.LogFile(self.dir, d.log.codec, d.log.level).compress_pending()
        d2 = self.daemon(capacity=64 * KB, max_message=16 * KB)
        index_path = self.dir / mc.INDEX_NAME
        self.assertTrue(index_path.is_file())
        idx = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(idx["archive_size"], d2.log.archive_size())
        self.assertEqual(len(idx["members"]), 1)
        self.assertEqual(idx["members"][0]["last_id"], mid)

    def test_unwritable_index_does_not_fail_delivery_or_warn_repeatedly(self):
        said = []
        d = self.daemon(capacity=128 * KB, max_message=16 * KB, say=said.append)
        sent = [self.send(d, "a", to="b", body="text %d" % n) for n in range(3)]
        real = mc._write_atomic

        def failing(path, fill, **kw):
            if Path(path).name == mc.INDEX_NAME:
                raise OSError(28, "No space left on device")
            return real(path, fill, **kw)

        mc._write_atomic = failing
        self.addCleanup(setattr, mc, "_write_atomic", real)
        # Delivery succeeds with all 3 messages even though parallel.md.index cannot be saved.
        got = self.ids(d.read(agent="b", since="auto"))
        self.assertEqual(got, sent)
        # Second advance still succeeds and does not spam the owner warning.
        m4 = self.send(d, "a", to="b", body="text 3")
        got2 = self.ids(d.read(agent="b", since="auto"))
        self.assertEqual(got2, [m4])
        warnings = [s for s in said if mc.INDEX_NAME in s]
        self.assertEqual(len(warnings), 1, f"Expected a single index write warning, got {warnings}")
        # After disk recovers, next auto read delivers nothing duplicated.
        mc._write_atomic = real
        self.assertEqual(self.ids(d.read(agent="b", since="auto")), [])

    def test_refused_replace_does_not_stall_later_cursor_moves_and_cleans_tmp(self):
        said = []
        d = self.daemon(capacity=128 * KB, max_message=16 * KB, say=said.append)
        m1 = self.send(d, "a", to="b", body="one")
        real_replace = os.replace
        refuse = [True]

        def failing_replace(src, dst):
            if refuse[0] and Path(dst).name == mc.INDEX_NAME:
                raise PermissionError(13, "Access is denied")
            return real_replace(src, dst)

        os.replace = failing_replace
        self.addCleanup(setattr, os, "replace", real_replace)
        # First failure triggers the one-time warning and removes parallel.md.index.tmp.
        self.assertEqual(self.ids(d.read(agent="b", since="auto")), [m1])
        self.assertFalse((self.dir / (mc.INDEX_NAME + ".tmp")).exists())
        self.assertTrue(d._index_write_warned)
        # Second and third cursor moves must return in well under a second (no 5s retry stall) and leave no .tmp.
        for body in ("two", "three"):
            mid = self.send(d, "a", to="b", body=body)
            started = time.monotonic()
            self.assertEqual(self.ids(d.read(agent="b", since="auto")), [mid])
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0, f"Cursor move stalled for {elapsed:.2f}s while index replace was refused")
            self.assertFalse((self.dir / (mc.INDEX_NAME + ".tmp")).exists())
        warnings = [s for s in said if mc.INDEX_NAME in s]
        self.assertEqual(len(warnings), 1)
        # First write that succeeds clears the warning and persists the latest cursor.
        refuse[0] = False
        m4 = self.send(d, "a", to="b", body="four")
        self.assertEqual(self.ids(d.read(agent="b", since="auto")), [m4])
        self.assertFalse(d._index_write_warned)
        idx = json.loads((self.dir / mc.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(idx["cursors"].get("b"), m4)

    def test_unwritable_index_does_not_stop_finish_persist_or_eviction(self):
        said = []
        d = self.daemon(capacity=8 * KB, max_message=4 * KB, keep=0.25, flush_at=0.50, say=said.append)
        real = mc._write_atomic

        def failing(path, fill, **kw):
            if Path(path).name == mc.INDEX_NAME:
                raise OSError(28, "No space left on device")
            return real(path, fill, **kw)

        mc._write_atomic = failing
        self.addCleanup(setattr, mc, "_write_atomic", real)
        for i in range(6):
            self.send(d, "a", to="b", subject="m%d" % i, body="x" * 900)
        self.wait_idle(d)
        self.assertEqual(d.persist_error, "")
        self.assertLess(d.store.used, d.flush_at_bytes, "Eviction must still run when index write fails")
        self.assertGreaterEqual(d.staged_upto, d.store.n_persisted)
        self.assertTrue(any("Compressed into" in s for s in said), f"Expected compression completion message, got {said}")
        self.assertFalse(any("could not be noted" in s for s in said), f"Unexpected failed-write notice: {said}")
        warnings = [s for s in said if mc.INDEX_NAME in s]
        self.assertEqual(len(warnings), 1, f"Expected a single index write warning, got {warnings}")

    def test_recompressed_single_frame_archive_opens_and_reads_with_or_without_index(self):
        d, groups = self._build_multi_member_archive(n_members=4, msgs_per_member=3, body_size=300)
        expected = [i for g in groups for i in g]
        _recompress_archive_solid(d)
        index_path = self.dir / mc.INDEX_NAME
        for keep_index in (True, False):
            if not keep_index and index_path.exists():
                index_path.unlink()
            d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.01)
            got = self.ids(d2.read(agent="z", since="none", all_traffic=True))
            self.assertEqual(got, expected, f"keep_index={keep_index}")
            idx = json.loads(index_path.read_text(encoding="utf-8"))
            self.assertEqual(len(idx["members"]), 1)
            self.assertEqual((idx["members"][0]["offset"], idx["members"][0]["end"]), (0, d2.log.archive_size()))

    def test_well_formed_index_with_wrong_offsets_and_replaced_archive_still_reads(self):
        d, groups = self._build_multi_member_archive(n_members=4, msgs_per_member=3, body_size=300)
        expected = [i for g in groups for i in g]
        index_path = self.dir / mc.INDEX_NAME

        # Face 1: well-formed JSON with shifted interior offsets.
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["members"][1]["end"] += 7
        data["members"][2]["offset"] += 7
        index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.01)
        self.assertEqual(self.ids(d2.read(agent="z", since="none", all_traffic=True)), expected)

        # Face 2: stale index from a shorter archive whose archive_size is shifted by +5 bytes into a longer archive.
        short = json.loads(index_path.read_text(encoding="utf-8"))
        short_members = [dict(m) for m in short["members"][:2]]
        short_size = short_members[-1]["end"] + 5
        short_members[-1]["end"] = short_size
        stale = dict(short, archive_size=short_size, members=short_members)
        index_path.write_text(json.dumps(stale), encoding="utf-8", newline="\n")
        d3 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.01)
        self.assertEqual(self.ids(d3.read(agent="z", since="none", all_traffic=True)), expected)

        # Face 3: runtime fallback in _from_log when an older member entry is wrong after open().
        with d3.cond:
            d3.store.evict(0)
            d3._index_members[1]["offset"] += 7
            d3._index_members[0]["end"] += 7
        self.assertEqual(self.ids(d3.read(agent="z", since="none", all_traffic=True)), expected)
        # Verify join OLDER count also does not double-count on _from_log fallback.
        for j in range(15):
            self.send(d3, "a", to="all", subject="extra-%d" % j, body="y" * 200)
        d3.flush("a")
        with d3.cond:
            d3.store.evict(0)
            d3._index_members[1]["offset"] += 7
            d3._index_members[0]["end"] += 7
        reply, _ = d3.join("fresh", all_traffic=True)
        self.assertEqual(len(reply["headlines"]), mc.JOIN_HEADLINES)
        self.assertEqual(reply["older"], len(expected) + 15 - mc.JOIN_HEADLINES)

    def test_loaded_cursor_past_newest_is_clamped_on_open(self):
        d, groups = self._build_multi_member_archive(n_members=2, msgs_per_member=2)
        all_ids = [i for g in groups for i in g]
        self.assertEqual(self.ids(d.read(agent="b", since="auto")), all_ids)
        index_path = self.dir / mc.INDEX_NAME
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["cursors"]["b"] = "29991231T235959Z-message-a.md"
        index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB)
        self.assertEqual(d2.cursors.get("b"), all_ids[-1])
        after = self.send(d2, "a", to="b", body="after restart")
        self.assertEqual(self.ids(d2.read(agent="b", since="auto")), [after])

        # Also: an empty mailbox clears any future cursor in a leftover index.
        with tempfile.TemporaryDirectory() as empty_dir:
            empty_path = Path(empty_dir)
            (empty_path / mc.INDEX_NAME).write_text(
                json.dumps({"version": 1, "archive": "parallel.md.tar.zst", "archive_size": 0, "members": [], "contracts": [], "cursors": {"b": "29991231T235959Z-message-a.md"}, "seen": ["b"]}),
                encoding="utf-8",
                newline="\n",
            )
            d_empty = mc.Daemon(empty_path, capacity=64 * KB, max_message=16 * KB, checkpoint_s=0, follow_up=lambda a: None)
            self.addCleanup(self.wait_idle, d_empty)
            d_empty.open()
            self.assertEqual(d_empty.cursors, {})
            first = self.send(d_empty, "a", to="b", body="first")
            self.assertEqual(self.ids(d_empty.read(agent="b", since="auto")), [first])

    def test_index_ignores_invalid_cursors_and_seen_ids(self):
        d, groups = self._build_multi_member_archive(n_members=2, msgs_per_member=2)
        valid_id = groups[0][0]
        index_path = self.dir / mc.INDEX_NAME
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["cursors"] = {
            "b": "not-a-msg-id",
            "all": valid_id,
            "BAD_AGENT": valid_id,
            "c": valid_id,
        }
        data["seen"] = ["all", "BAD!", "c"]
        index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        d2 = self.daemon(capacity=128 * KB, max_message=16 * KB)
        self.assertEqual(d2.cursors, {"c": valid_id})
        self.assertNotIn("all", d2.seen)
        self.assertNotIn("BAD!", d2.seen)
        self.assertNotIn("BAD_AGENT", d2.seen)

    def test_member_list_with_gap_or_overlap_triggers_rebuild(self):
        d, groups = self._build_multi_member_archive(n_members=3, msgs_per_member=2)
        expected = [i for g in groups for i in g]
        index_path = self.dir / mc.INDEX_NAME
        for delta in (-10, 10):
            data = json.loads(index_path.read_text(encoding="utf-8"))
            # Leave members[1]["offset"] intact so only the end != next offset check catches the gap/overlap.
            data["members"][0]["end"] += delta
            index_path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
            said = []
            d2 = self.daemon(capacity=128 * KB, max_message=16 * KB, keep=0.05, say=said.append)
            self.assertTrue(any("Rebuilding" in s for s in said), f"delta={delta}: expected rebuild, got {said}")
            rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
            self.assertEqual(rebuilt["members"][0]["end"], rebuilt["members"][1]["offset"])
            self.assertEqual(self.ids(d2.read(agent="z", since="none", all_traffic=True)), expected)


class IndexProcessTests(harness.DaemonCase):
    serve_args = ("--capacity-mb", "1", "--max-message-kb", "16", "--max-chat-kb", "4", "--checkpoint-minutes", "0")

    def test_auto_continues_after_stop_and_start(self):
        r1 = self.cli("post", "--from", "a", "--to", "b", "--subject", "s1", "--repo-state", "r", "--expecting-reply", "no", "--body", "one")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        m1 = r1.stdout.decode("utf-8").strip()
        rd1 = self.cli("read", "--agent", "b", "--since", "auto")
        self.assertEqual(rd1.returncode, 0, rd1.stderr)
        self.assertIn(m1, rd1.stdout.decode("utf-8"))

        # Graceful stop and restart.
        st = self.cli("stop", "--user-confirmed")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.daemon.wait(30)
        # After stop, parallel.md.index sits beside the log and parses cleanly.
        idx = json.loads((self.cache / mc.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(idx["archive_size"], (self.cache / self.log_name()).stat().st_size)
        self.assertEqual(len(idx["members"]), 1)
        self.assertEqual(idx["cursors"].get("b"), m1)
        self.daemon = self.start_daemon()

        r2 = self.cli("post", "--from", "a", "--to", "b", "--subject", "s2", "--repo-state", "r", "--expecting-reply", "no", "--body", "two")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        m2 = r2.stdout.decode("utf-8").strip()
        rd2 = self.cli("read", "--agent", "b", "--since", "auto")
        self.assertEqual(rd2.returncode, 0, rd2.stderr)
        out2 = rd2.stdout.decode("utf-8")
        self.assertNotIn(m1, out2)
        self.assertIn(m2, out2)

    def test_auto_continues_after_a_hard_kill_before_the_first_write(self):
        r1 = self.cli("post", "--from", "a", "--to", "b", "--subject", "s1", "--repo-state", "r", "--expecting-reply", "no", "--body", "one")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        m1 = r1.stdout.decode("utf-8").strip()
        rd1 = self.cli("read", "--agent", "b", "--since", "auto")
        self.assertEqual(rd1.returncode, 0, rd1.stderr)
        self.assertIn(m1, rd1.stdout.decode("utf-8"))
        # Confirm no compressed log yet, only parallel.md.index with b's cursor.
        self.assertFalse((self.cache / "parallel.md.tar.zst").exists())
        self.assertFalse((self.cache / "parallel.md.tar.xz").exists())
        self.assertTrue((self.cache / mc.INDEX_NAME).exists())

        # Hard kill daemon; keeper recovers m1 into the log (non-interactive daemon -> keeper compresses automatically).
        self.daemon.kill()
        self.daemon.wait(15)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (self.cache / "parallel.md.tar.zst").exists() or (self.cache / "parallel.md.tar.xz").exists():
                if not (self.cache / "parallel.md").exists():
                    break
            time.sleep(0.1)

        self.daemon = self.start_daemon()
        # After keeper take-over and restart, parallel.md.index sits beside the log and parses cleanly.
        idx = json.loads((self.cache / mc.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(idx["archive_size"], (self.cache / self.log_name()).stat().st_size)
        self.assertEqual(len(idx["members"]), 1)
        self.assertEqual(idx["cursors"].get("b"), m1)
        r2 = self.cli("post", "--from", "a", "--to", "b", "--subject", "s2", "--repo-state", "r", "--expecting-reply", "no", "--body", "two")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        m2 = r2.stdout.decode("utf-8").strip()
        rd2 = self.cli("read", "--agent", "b", "--since", "auto")
        self.assertEqual(rd2.returncode, 0, rd2.stderr)
        out2 = rd2.stdout.decode("utf-8")
        self.assertNotIn(m1, out2)
        self.assertIn(m2, out2)

    def test_an_unused_daemon_leaves_no_index(self):
        # A mailbox served once with no messages must stay usable in file mode.
        self.assertEqual(self.cli("read", "--agent", "b", "--since", "auto").returncode, 1)
        st = self.cli("stop", "--user-confirmed")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.daemon.wait(30)
        self.assertEqual(list(self.cache.iterdir()), [])
        post = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "post_message.py"),
                "--cache-dir", str(self.cache), "--from", "codex", "--to", "all",
                "--subject", "file-mode-ok", "--repo-state", "r", "--read-through", "none",
                "--expecting-reply", "no", "--body", "hello", "--skip-gitignore-check",
            ],
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(post.returncode, 0, post.stderr)


class FileModeIndexMarker(unittest.TestCase):
    def test_the_file_mode_scripts_refuse_a_folder_that_holds_only_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / ".cache"
            cache.mkdir()
            (cache / "parallel.md.index").write_text("{}", encoding="utf-8", newline="\n")
            post = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "post_message.py"),
                    "--cache-dir", str(cache), "--from", "codex", "--to", "all",
                    "--subject", "s", "--repo-state", "r", "--read-through", "none",
                    "--expecting-reply", "no", "--body", "hello",
                ],
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(post.returncode, 78, post.stderr)
            self.assertEqual([p.name for p in cache.iterdir()], ["parallel.md.index"])

            watch = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "watch_mailbox.py"), "--cache-dir", str(cache), "--agent", "claude", "--once"],
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(watch.returncode, 78, watch.stderr)


if __name__ == "__main__":
    unittest.main()
