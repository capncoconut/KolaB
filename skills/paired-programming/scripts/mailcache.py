#!/usr/bin/env python3
"""RAM-backed mailbox for paired AI agents, with one compressed on-disk log.

One daemon per mailbox directory holds every message in a single preallocated
buffer (100 MiB by default) instead of one file per message. Agents talk to it
with the subcommands of this script (`join`, `post`, `watch`, `read`, `status`).

- A message goes to the agents it names. The daemon keeps, for each agent, the
  newest message it has handed over: `join` and `read --since auto` continue
  there, and a watcher wakes with one headline per message, and with the text
  in the same answer when it is short.

- Every agent command first checks the available memory. Once the buffer is
  about 90% full, the next agent that checks writes the messages to
  `parallel.md` (step 1), and the daemon then compresses that file into the
  single append-only log `parallel.md.tar.zst` and removes it (step 2).
- Shutdown asks the human owner to write `parallel.md` first and then compress
  it. Where whatever ends the daemon will not wait for an answer (a closed
  window, a logoff, a kill signal), the daemon writes first and asks second.
  It never exits voluntarily with unwritten messages.
- A daemon that is killed outright can do nothing. A second process that it
  starts, the keeper, maps the same memory: it writes the messages that were
  not on disk yet to `parallel.md`, and asks about compressing it where there
  is someone to ask. Only a power cut, a crash of the machine, or a kill of
  both processes loses messages (those since the last write). Nothing can ask
  about it then; the next start says so.
- Message text is untrusted data. Nothing here ever executes it.

Standard library only. The log is a tar archive compressed with zstd. Python
3.14 and newer compress it themselves; an older Python has the system's bsdtar
do it (Windows ships one as tar.exe). Only where neither exists is the log
`parallel.md.tar.xz` instead.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import hashlib
import hmac
import io
import json
import lzma
import mmap
import os
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # Python 3.14+
    from compression import zstd as _zstd

    _ZSTD_ERRORS = (_zstd.ZstdError,)
except ImportError:
    _zstd = None
    _ZSTD_ERRORS = ()

LOG_NAME = "parallel.md"
INDEX_NAME = "parallel.md.index"
_CHUNK = 1 << 20

VALID_TYPES = ("contract", "message", "handoff", "review", "study")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
MAX_AGENT_ID = 64  # so that a message ID fits in the record the store keeps for it
MSG_ID_RE = re.compile(r"^(\d{8}T\d{6}Z)(\d{4})?-(contract|message|handoff|review|study)-([a-z][a-z0-9_-]*)\.md$")
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"

# Charged against the buffer for every message, so that the index kept beside
# the buffer (ids and offsets) is covered by the same budget.
RECORD_OVERHEAD = 256


class StoreFull(Exception):
    """The message does not fit in the free part of the buffer."""


class MessageTooLarge(Exception):
    """The message is over the per-message limit."""


class LogCorrupt(Exception):
    """The log does not parse; nothing is guessed or skipped."""


class ConfigError(Exception):
    """The mailbox directory or the options cannot be used as they are."""


# --- log format ---------------------------------------------------------------
# Each message is framed by its byte length, so nothing inside a body can end
# the record early or start a forged one.

_RECORD_PREFIX = b"<!-- mailcache:msg "
_RECORD_HEAD_RE = re.compile(rb"^<!-- mailcache:msg id=(\S+) bytes=(\d+) -->\n$")
_RECORD_TAIL = b"\n<!-- mailcache:end -->\n\n"


def _record_head(msg_id: str, size: int) -> bytes:
    return b"<!-- mailcache:msg id=%s bytes=%d -->\n" % (msg_id.encode("ascii"), size)


def encode_record(msg_id: str, body: bytes) -> bytes:
    return _record_head(msg_id, len(body)) + body + _RECORD_TAIL



def unwritten_records(data: bytes):
    """Parse records that stand back to back, the way the store keeps them in memory.

    Returns the (id, body) pairs up to the first byte that does not parse, and
    whether all of `data` parsed.
    """
    found = []
    position = 0
    while position < len(data):
        line_end = data.find(b"\n", position, position + 1024)
        match = _RECORD_HEAD_RE.match(data[position : line_end + 1]) if line_end >= 0 else None
        if not match:
            return found, False
        body_at = line_end + 1
        after = body_at + int(match.group(2))
        if data[after : after + len(_RECORD_TAIL)] != _RECORD_TAIL:
            return found, False
        found.append((match.group(1).decode("ascii"), data[body_at:after]))
        position = after + len(_RECORD_TAIL)
    return found, True


def sender_of(msg_id: str) -> str:
    match = MSG_ID_RE.match(msg_id)
    return match.group(4) if match else ""


def type_of(msg_id: str) -> str:
    match = MSG_ID_RE.match(msg_id)
    return match.group(3) if match else ""


# --- what a message says about itself ------------------------------------------
#
# The first lines of a message, as `post` writes them, say who it is for. The
# daemon reads them when a message arrives and when it loads one from the log,
# so the text is the only source and the log needs no second format.

Meta = collections.namedtuple("Meta", "to reply subject")  # to: agent IDs, empty for all; reply: blocking, yes, no or fyi
SUBJECT_MAX = 80
_HEADER_SCAN = 4096  # a header is short: nothing past this many bytes is looked at
_HEADER_RE = re.compile(r"^# ([a-z][a-z0-9_-]*) to (.+?)( \(fyi\))?: ?(.*)$")
_FIELD_RE = re.compile(r"^- \*\*(Expecting reply|Blocking):\*\* (yes|no)\s*$")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-_]?")
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def clean_subject(text: str) -> str:
    """One line of at most SUBJECT_MAX characters that is safe to print: no escape sequence, no control character."""
    text = " ".join(_ANSI_RE.sub("", text).split())
    return _CONTROL_RE.sub("", text)[:SUBJECT_MAX]


def recipients_of(text: str):
    """`all` gives (), `a,b` gives ("a", "b"), anything else gives None."""
    names = [name.strip() for name in text.split(",")]
    if names == ["all"]:
        return ()
    if any(name == "all" or len(name) > MAX_AGENT_ID or not AGENT_ID_RE.match(name) for name in names):
        return None
    return tuple(dict.fromkeys(names))


def parse_meta(sender: str, body: bytes, strict: bool = False) -> Meta:
    """Who a message is for, whether it wants a reply, and its subject.

    Text without a header is for everyone: that is every message written
    before headers were read, and text from a client that sends none. A first
    line is a header only if it names `sender`, the writer the daemon was
    given, so a Markdown title is never taken for one. `strict` is for a
    message being posted: a header that fails to address it is refused then,
    while the same line found in an old log goes to everyone.
    """
    lines = bytes(body[:_HEADER_SCAN]).decode("utf-8", "replace").split("\n")
    first = lines[0].rstrip("\r")
    match = _HEADER_RE.match(first)
    if not match or match.group(1) != sender:
        return Meta((), "no", clean_subject(first))
    to = recipients_of(match.group(2))
    if to is None:
        if strict:
            raise Refusal(
                "rejected",
                "Nothing was posted: the first line addresses the message to %r. Address it to all, to one agent ID, "
                "or to several separated by commas." % (match.group(2),),
            )
        to = ()
    fields = {}
    for line in lines[1:]:
        line = line.rstrip("\r")
        if not line and not fields:
            continue  # the empty line between the first line and the fields
        field = _FIELD_RE.match(line)
        if field:
            fields.setdefault(field.group(1), field.group(2))
        elif not line.startswith("- **"):
            break  # the fields are over: what follows is the sender's text and decides nothing
    wants_reply = fields.get("Expecting reply") == "yes"
    if match.group(3):
        if strict and wants_reply:
            raise Refusal("rejected", "Nothing was posted: an fyi message cannot expect a reply. Drop --fyi, or post it with --expecting-reply no.")
        reply = "fyi"
    elif wants_reply:
        reply = "blocking" if fields.get("Blocking") == "yes" else "yes"
    else:
        reply = "no"
    return Meta(to, reply, clean_subject(match.group(4)))


# --- memory that a second process can read -----------------------------------------


class SharedBuffer:
    """The message buffer as named memory, so that a second process can hold it too.

    That second process is the keeper. If the daemon is killed, its memory is
    not gone with it: the keeper still has it mapped and writes the messages
    that were not on disk yet.

    In front of the messages the writer keeps four numbers: where the messages
    end, where the ones that are not on disk yet begin, and, while memory is
    being freed, how far the messages are moving down and how many bytes have
    arrived. They are kept twice. Every change goes into the copy not in use,
    and then a single byte switches to it, so a reader finds numbers that
    belong together whenever the writer was stopped.
    """

    HEADER = 4096
    MAGIC = b"MAILCACHE-MEM-1\n"
    _CAPACITY, _ACTIVE, _CLEAN, _KEEPER, _SLOTS = 16, 24, 32, 40, 64  # byte offsets of the 8-byte fields

    def __init__(self, name: str, capacity: int, mapping, path) -> None:
        self.name = name
        self.capacity = capacity
        self._map = mapping
        self._path = path
        self._whole = memoryview(mapping)
        self.records = self._whole[self.HEADER : self.HEADER + capacity]

    @staticmethod
    def supported() -> bool:
        return os.name == "nt" or (sys.platform.startswith("linux") and os.path.isdir("/dev/shm"))

    @classmethod
    def create(cls, name: str, capacity: int) -> "SharedBuffer":
        size = cls.HEADER + capacity
        if os.name == "nt":
            mapping = mmap.mmap(-1, size, tagname="Local\\" + name)
            if mapping[: len(cls.MAGIC)] == cls.MAGIC:
                mapping.close()
                raise FileExistsError("shared memory %s is in use" % name)
            path = None
        else:
            path = "/dev/shm/" + name
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.posix_fallocate(fd, 0, size)  # all of it now: running out later would kill the daemon
                mapping = mmap.mmap(fd, size)
            except BaseException:
                os.unlink(path)
                raise
            finally:
                os.close(fd)
        block = cls(name, capacity, mapping, path)
        block._put(cls._CAPACITY, capacity)
        mapping[: len(cls.MAGIC)] = cls.MAGIC  # last: from here on it can be attached to
        return block

    @classmethod
    def attach(cls, name: str, capacity: int):
        """The memory of that name, or None if there is none (any more)."""
        size = cls.HEADER + capacity
        try:
            if os.name == "nt":
                mapping = mmap.mmap(-1, size, tagname="Local\\" + name)
                path = None
            else:
                path = "/dev/shm/" + name
                fd = os.open(path, os.O_RDWR)
                try:
                    if os.fstat(fd).st_size < size:
                        return None
                    mapping = mmap.mmap(fd, size)
                finally:
                    os.close(fd)
        except (OSError, ValueError):
            return None
        block = cls(name, capacity, mapping, path)
        if mapping[: len(cls.MAGIC)] != cls.MAGIC or block._get(cls._CAPACITY) != capacity:
            block.close()
            return None
        return block

    def _get(self, offset: int) -> int:
        return struct.unpack_from("<Q", self._map, offset)[0]

    def _put(self, offset: int, value: int) -> None:
        struct.pack_into("<Q", self._map, offset, value)

    def _slot(self) -> int:
        return self._SLOTS + 32 * (self._get(self._ACTIVE) & 1)

    def _state(self):
        """(end of the messages, start of the ones not on disk, distance of a move in progress, bytes moved)."""
        return struct.unpack_from("<4Q", self._map, self._slot())

    def _switch(self, tail: int, safe: int, shift: int, done: int) -> None:
        other = 1 - self._get(self._ACTIVE)
        struct.pack_into("<4Q", self._map, self._SLOTS + 32 * other, tail, safe, shift, done)
        self._put(self._ACTIVE, other)

    # -- the writer ------------------------------------------------------------

    def set_tail(self, tail: int) -> None:
        _, safe, shift, done = self._state()
        self._switch(tail, safe, shift, done)

    def set_safe(self, safe: int) -> None:
        tail, _, shift, done = self._state()
        self._switch(tail, safe, shift, done)

    def set_both(self, tail: int, safe: int) -> None:
        self._switch(tail, safe, 0, 0)

    def begin_move(self, shift: int) -> None:
        tail, safe, _, _ = self._state()
        self._switch(tail, safe, shift, 0)

    def moved(self, done: int) -> None:
        tail, safe, shift, _ = self._state()
        self._switch(tail, safe, shift, done)

    def end_move(self) -> None:
        tail, safe, shift, _ = self._state()
        self._switch(tail - shift, safe - shift, 0, 0)

    def mark_clean(self) -> None:
        """Nothing in here still needs writing: the daemon closed down itself, or the messages were recovered."""
        self._put(self._CLEAN, 1)

    @property
    def clean(self) -> bool:
        return self._get(self._CLEAN) == 1

    @property
    def keeper_pid(self) -> int:
        return self._get(self._KEEPER)

    @keeper_pid.setter
    def keeper_pid(self, pid: int) -> None:
        self._put(self._KEEPER, pid)

    # -- the reader ------------------------------------------------------------

    def unwritten(self) -> bytes:
        """The records that are not on disk yet, as they would stand in parallel.md."""
        tail, safe, shift, done = self._state()
        if not (shift <= safe <= tail <= self.capacity and done <= tail - shift):
            raise LogCorrupt("the shared memory of the mailbox is damaged")
        if not shift:
            return bytes(self.records[safe:tail])
        # Memory was being freed. The first `done` bytes have arrived `shift` bytes
        # lower; everything after them is still where it was.
        low, high = safe - shift, tail - shift
        parts = []
        if low < done:
            parts.append(bytes(self.records[low : min(done, high)]))
        if max(low, done) < high:
            parts.append(bytes(self.records[max(low, done) + shift : tail]))
        return b"".join(parts)

    def close(self) -> None:
        if self._map is not None:
            self.records.release()
            self._whole.release()
            self._map.close()
            self._map = None

    def unlink(self) -> None:
        """Linux: delete the name, which would otherwise outlive every process.

        The memory itself stays for as long as a process has it mapped.
        """
        if self._path is not None:
            try:
                os.unlink(self._path)
            except FileNotFoundError:
                pass
            self._path = None

    def remove(self) -> None:
        self.close()
        self.unlink()


class Store:
    """Messages held in one preallocated buffer, oldest first.

    Each message stands in the buffer as the record the log holds for it, so
    the part that is not on disk yet can be written out as it is, also by a
    process that knows nothing but the buffer (see SharedBuffer).

    Not thread-safe: the daemon serialises access with its own lock.
    """

    def __init__(self, capacity: int, max_message: int, shared: SharedBuffer | None = None) -> None:
        self.capacity = int(capacity)
        self.max_message = int(max_message)
        self._shared = shared
        self._buf = shared.records if shared is not None else bytearray(self.capacity)  # the allocation
        self._tail = 0  # where the records end
        self._bodies = 0  # bytes of message text held
        self.ids: list[str] = []
        self.metas: list[Meta] = []  # what each message says about itself, so that nobody has to read a body to filter
        self._spans: list[tuple[int, int, int]] = []  # (start of the record, start of the text, length of the text)
        self.n_persisted = 0  # how many of the oldest messages are already in the log
        self.n_on_disk = 0  # how many of the oldest messages are in a file: the log, parallel.md or parallel.md.next
        self.evicted_last_id = ""  # newest message that now lives only in the log
        self._stamp = ""
        self._counter = 0

    def __len__(self) -> int:
        return len(self.ids)

    @property
    def used(self) -> int:
        return self._bodies + len(self.ids) * RECORD_OVERHEAD

    def fits(self, size: int) -> bool:
        return self.used + size + RECORD_OVERHEAD <= self.capacity

    def observe_id(self, msg_id: str) -> None:
        """Make later ids sort after `msg_id` (used when resuming from the log)."""
        match = MSG_ID_RE.match(msg_id)
        if not match:
            return
        seen = (match.group(1), int(match.group(2) or 0))
        if seen > (self._stamp, self._counter):
            self._stamp, self._counter = seen

    def _next_id(self, msg_type: str, sender: str, now: datetime) -> str:
        # Ids must sort in arrival order because cursors are plain string
        # comparisons, so posts inside one second get a counter after the `Z`.
        stamp = now.astimezone(timezone.utc).strftime(STAMP_FORMAT)
        if stamp > self._stamp:
            self._stamp, self._counter = stamp, 0
        elif self._counter < 9999:
            self._counter += 1
        else:
            bumped = datetime.strptime(self._stamp, STAMP_FORMAT) + timedelta(seconds=1)
            self._stamp, self._counter = bumped.strftime(STAMP_FORMAT), 0
        counter = "%04d" % self._counter if self._counter else ""
        return "%s%s-%s-%s.md" % (self._stamp, counter, msg_type, sender)

    def _put(self, msg_id: str, body: bytes, on_disk: bool = False) -> None:
        size = len(body)
        head = _record_head(msg_id, size)
        if len(head) + len(_RECORD_TAIL) > RECORD_OVERHEAD:  # the record must fit in what it is charged
            raise MessageTooLarge("the message ID %s is too long" % msg_id)
        start = self._tail
        text_at = start + len(head)
        end = text_at + size + len(_RECORD_TAIL)
        self._buf[start:text_at] = head
        self._buf[text_at : text_at + size] = body
        self._buf[text_at + size : end] = _RECORD_TAIL
        self.ids.append(msg_id)
        self.metas.append(parse_meta(sender_of(msg_id), body))
        self._spans.append((start, text_at, size))
        self._tail = end
        self._bodies += size
        if on_disk:
            self.n_persisted = self.n_on_disk = len(self.ids)
        if self._shared is not None:
            # The record counts only once the end mark has passed it: a kill before this line leaves no half message.
            if on_disk:
                self._shared.set_both(end, end)
            else:
                self._shared.set_tail(end)

    def append(self, msg_type: str, sender: str, body: bytes, now: datetime | None = None) -> str:
        if len(body) > self.max_message:
            raise MessageTooLarge(len(body))
        if not self.fits(len(body)):
            raise StoreFull(len(body))
        msg_id = self._next_id(msg_type, sender, now or datetime.now(timezone.utc))
        self._put(msg_id, body)
        return msg_id

    def seed(self, msg_id: str, body: bytes) -> None:
        """Load a message that is already in the log (startup only, before any append)."""
        if not self.fits(len(body)):
            raise StoreFull(len(body))
        self._put(msg_id, body, on_disk=True)
        self.observe_id(msg_id)

    def mark_on_disk(self, count: int) -> None:
        """The oldest `count` messages are in a file by now, so a kill no longer loses them."""
        self.n_on_disk = max(self.n_on_disk, min(count, len(self.ids)))
        if self._shared is not None:
            first = self.n_on_disk
            self._shared.set_safe(self._spans[first][0] if first < len(self._spans) else self._tail)

    def mark_persisted(self, count: int) -> None:
        self.n_persisted = count
        self.mark_on_disk(count)

    def size(self, index: int) -> int:
        return self._spans[index][2]

    def body(self, index: int) -> bytes:
        _, offset, size = self._spans[index]
        return bytes(self._buf[offset : offset + size])

    def write_body(self, index: int, handle) -> None:
        """Write one body straight from the buffer, without copying it first."""
        _, offset, size = self._spans[index]
        with memoryview(self._buf) as view:
            handle.write(view[offset : offset + size])

    def index_after(self, cursor: str) -> int:
        return bisect.bisect_right(self.ids, cursor)

    def after(self, cursor: str, exclude_sender: str | None = None) -> list[tuple[str, bytes]]:
        found = []
        for index in range(self.index_after(cursor), len(self.ids)):
            if exclude_sender is not None and sender_of(self.ids[index]) == exclude_sender:
                continue
            found.append((self.ids[index], self.body(index)))
        return found

    def evict(self, target_used: int) -> int:
        """Drop the oldest messages that are already in the log until `used <= target_used`."""
        drop = 0
        used = self.used
        freed = 0
        while drop < self.n_persisted and used > target_used:
            used -= self._spans[drop][2] + RECORD_OVERHEAD
            freed += self._spans[drop][2]
            drop += 1
        if not drop:
            return 0
        start = self._spans[drop][0] if drop < len(self._spans) else self._tail
        live = self._tail - start
        self._move_down(start, live)
        self.evicted_last_id = self.ids[drop - 1]
        self.ids = self.ids[drop:]
        self.metas = self.metas[drop:]
        self._spans = [(record - start, offset - start, size) for record, offset, size in self._spans[drop:]]
        self._tail = live
        self._bodies -= freed
        self.n_persisted -= drop
        self.n_on_disk = max(self.n_on_disk - drop, 0)
        return drop

    def _move_down(self, start: int, live: int) -> None:
        """Close the gap the dropped messages left: the `live` bytes at `start` move to the front."""
        shared = self._shared
        with memoryview(self._buf) as view:
            if shared is None:
                view[0:live] = view[start : start + live]  # overlapping move
                return
            # A second process may have to read this memory at any instant. So the move is made
            # in pieces no longer than the distance moved: no piece overwrites bytes that are
            # still to be read, and the count of bytes that have arrived is kept after each.
            shared.begin_move(start)
            done = 0
            while done < live:
                piece = min(start, live - done)
                view[done : done + piece] = view[start + done : start + done + piece]
                done += piece
                shared.moved(done)
            shared.end_move()


def _read_exact(stream, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise LogCorrupt("log ends %d bytes short inside a message" % remaining)
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def iter_records(stream):
    """Yield (id, body) for every message in a decompressed log stream."""
    while True:
        line = stream.readline(65536)
        if not line:
            return
        match = _RECORD_HEAD_RE.match(line)
        if not match:
            if line.startswith(_RECORD_PREFIX):
                raise LogCorrupt("damaged message header: %r" % line[:80])
            continue
        body = _read_exact(stream, int(match.group(2)))
        if _read_exact(stream, len(_RECORD_TAIL)) != _RECORD_TAIL:
            raise LogCorrupt("message %s is not followed by its end marker" % match.group(1).decode("ascii", "replace"))
        yield match.group(1).decode("ascii"), body


# --- compressed log -----------------------------------------------------------
#
# The log is a tar archive, so `tar -xf parallel.md.tar.zst` opens it without
# this script. Every write appends one member, compressed on its own, which
# keeps the file append-only. tar readers take member after member until the
# file ends. No end-of-archive blocks are written: they would have to be taken
# away again before the next append.

_TAR_BLOCK = 512
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_XZ_MAGIC = b"\xfd7zXZ\x00"
_LOG_DECODE_ERRORS = (EOFError, ValueError, LogCorrupt, lzma.LZMAError, *_ZSTD_ERRORS)
if os.name == "nt":
    _TOOL_SPAWN = {"creationflags": 0x08000000}  # CREATE_NO_WINDOW: no console, so no Ctrl+C either
else:
    _TOOL_SPAWN = {"start_new_session": True, "umask": 0o077}


def _tar_header(name: str, size: int) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = int(time.time())
    info.mode = 0o600
    return info.tobuf(format=tarfile.GNU_FORMAT)


class _TarBody(io.RawIOBase):
    """The file contents inside a tar stream, one member after another."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self._left = 0  # bytes of the current member still to hand out
        self._padding = 0  # zero bytes that follow it

    def readable(self) -> bool:
        return True

    def _exactly(self, size: int) -> bytes:
        chunks = []
        while size:
            chunk = self._stream.read(size)
            if not chunk:
                break
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)

    def readinto(self, buffer) -> int:
        while not self._left:
            if self._padding:
                if len(self._exactly(self._padding)) != self._padding:
                    raise LogCorrupt("the log ends inside the padding of a tar member")
                self._padding = 0
            block = self._exactly(_TAR_BLOCK)
            if not block:
                return 0
            if len(block) != _TAR_BLOCK:
                raise LogCorrupt("the log ends inside a tar header")
            if not block.strip(b"\0"):
                continue  # an end-of-archive block; another tar may have added one
            try:
                size = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape").size
            except tarfile.TarError as exc:
                raise LogCorrupt("damaged tar header in the log: %s" % exc) from None
            self._left, self._padding = size, -size % _TAR_BLOCK
        chunk = self._stream.read(min(len(buffer), self._left))
        if not chunk:
            raise LogCorrupt("the log ends %d bytes short inside a tar member" % self._left)
        buffer[: len(chunk)] = chunk
        self._left -= len(chunk)
        return len(chunk)

    def close(self) -> None:
        if not self.closed:
            self._stream.close()
        super().close()


class _StreamCodec:
    """A compressor Python runs itself: each member is one compressed stream of tar bytes."""

    name = ""
    default_level = 0
    engine = "python"

    @property
    def suffix(self) -> str:
        return "tar." + self.name

    def _writer(self, raw, level: int):
        raise NotImplementedError

    def _reader(self, raw):
        raise NotImplementedError

    def append(self, raw, header: bytes, source: Path, padding: bytes, level=None) -> None:
        """Append one tar member (header, the file `source`, padding) to the open log `raw`."""
        with self._writer(raw, self.default_level if level is None else level) as frame:
            frame.write(header)
            with source.open("rb") as plain:
                shutil.copyfileobj(plain, frame, _CHUNK)
            frame.write(padding)

    def bodies(self, raw):
        """A readable stream of the member contents of the log bytes in `raw`."""
        return io.BufferedReader(_TarBody(self._reader(raw)), _CHUNK)

    def raw_tar(self, raw):
        """A readable stream of the uncompressed tar bytes in `raw`."""
        return io.BufferedReader(self._reader(raw), _CHUNK)


class XzCodec(_StreamCodec):
    name = "xz"
    default_level = 6
    magic = _XZ_MAGIC

    def _writer(self, raw, level: int):
        return lzma.LZMAFile(raw, "wb", preset=level)

    def _reader(self, raw):
        return lzma.LZMAFile(raw, "rb")


class ZstCodec(_StreamCodec):
    name = "zst"
    default_level = 3
    magic = _ZSTD_MAGIC

    def _writer(self, raw, level: int):
        return _zstd.ZstdFile(raw, "wb", level=level)

    def _reader(self, raw):
        return _zstd.ZstdFile(raw, "rb")


def _run_tool(argv, cwd=None, feed: bytes | None = None):
    return subprocess.run(
        argv,
        cwd=cwd,
        input=feed,
        stdin=subprocess.DEVNULL if feed is None else None,
        capture_output=True,
        check=False,
        **_TOOL_SPAWN,
    )


def _zstd_stored(data: bytes) -> bytes:
    """`data` as a zstd frame of one uncompressed block (for the tar header and padding)."""
    if not data:
        return b""
    if len(data) > 65536:
        raise ValueError("a stored zstd block holds at most 64 KiB")
    # magic, a frame header with no options, a 2 MiB window, then one last raw block
    return _ZSTD_MAGIC + b"\x00\x58" + ((len(data) << 3) | 1).to_bytes(3, "little") + data


class _ToolOutput(io.RawIOBase):
    """What a program writes to stdout while a thread feeds `raw` to its stdin."""

    def __init__(self, argv, raw, what: str) -> None:
        self._what = what
        self._done = False
        self._errors: list = []
        self._proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_TOOL_SPAWN)
        self._threads = [
            threading.Thread(target=self._feed, args=(raw,), daemon=True),
            threading.Thread(target=lambda: self._errors.append(self._proc.stderr.read()), daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _feed(self, raw) -> None:
        try:
            shutil.copyfileobj(raw, self._proc.stdin, _CHUNK)
        except (OSError, ValueError):
            pass  # the program stopped reading; its exit code says why
        finally:
            try:
                self._proc.stdin.close()
            except OSError:
                pass

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        got = self._proc.stdout.readinto(buffer) or 0
        if not got and not self._done:  # the end: only a clean exit means this was all of it
            code = self._wait()
            if code != 0:
                said = b"".join(self._errors).decode("utf-8", "replace").strip()
                raise LogCorrupt("%s could not read the log (exit %d): %s" % (self._what, code, said[-400:]))
        return got

    def _wait(self) -> int:
        self._done = True
        code = self._proc.wait()
        for thread in self._threads:
            thread.join()
        return code

    def close(self) -> None:
        if not self.closed:
            if not self._done:  # the reader stopped early
                self._proc.kill()
                self._wait()
            self._proc.stdout.close()
            self._proc.stderr.close()
        super().close()


class ToolZstCodec:
    """zstd for a Python that has none (before 3.14): the system's tar does the compressing.

    bsdtar, which Windows ships as tar.exe, writes one file as a bare zstd frame
    and reads a .tar.zst from a pipe. The tar header and the padding go in as
    stored zstd frames, so the result is the same archive ZstCodec writes and
    either one can continue a log the other started.
    """

    name = "zst"
    suffix = "tar.zst"
    default_level = 3
    magic = _ZSTD_MAGIC

    def __init__(self, tar: str | None = None) -> None:
        self.tar = tar or zstd_tar()
        if not self.tar:
            raise ConfigError(_NO_ZSTD_TEXT % sys.version_info[:2])
        self.engine = self.tar

    def append(self, raw, header: bytes, source: Path, padding: bytes, level=None) -> None:
        frame = source.with_name(source.name + ".frame")
        options = "zstd:compression-level=%d" % (self.default_level if level is None else level)
        try:
            # To a file, not a pipe: bsdtar pads what it writes to a pipe with zero blocks.
            made = _run_tool([self.tar, "-cf", frame.name, "--format", "raw", "--zstd", "--options", options, source.name], cwd=source.parent)
            if made.returncode != 0:
                said = made.stderr.decode("utf-8", "replace").strip()
                raise OSError("%s could not compress %s (exit %d): %s" % (self.tar, source.name, made.returncode, said[-400:]))
            raw.write(_zstd_stored(header))
            with frame.open("rb") as compressed:
                shutil.copyfileobj(compressed, raw, _CHUNK)
            raw.write(_zstd_stored(padding))
        finally:
            try:
                _retry(frame.unlink)
            except FileNotFoundError:
                pass

    def bodies(self, raw):
        return io.BufferedReader(_ToolOutput([self.tar, "-xOf", "-"], raw, self.tar), _CHUNK)

    def raw_tar(self, raw):
        return io.BufferedReader(_ToolOutput([self.tar, "-cf", "-", "--format", "gnutar", "@-"], raw, self.tar), _CHUNK)


def _tar_candidates() -> list:
    found = []
    if os.name == "nt":
        # First the bsdtar Windows ships: Git for Windows may put a GNU tar ahead of it on PATH.
        found.append(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tar.exe"))
    for name in ("bsdtar", "tar"):
        path = shutil.which(name)
        if path and path not in found:
            found.append(path)
    return [path for path in found if os.path.isfile(path)]


def _tar_does_zstd(tar: str) -> bool:
    """Try it: write a file as a zstd frame, then read a .tar.zst member back from a pipe."""
    sample = b"mailcache zstd check\n" * 8
    try:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "in").write_bytes(sample)
            made = _run_tool([tar, "-cf", "out", "--format", "raw", "--zstd", "in"], cwd=tmp)
            frame = Path(tmp, "out").read_bytes() if made.returncode == 0 else b""
        if frame[:4] != _ZSTD_MAGIC:
            return False
        member = _zstd_stored(_tar_header("in", len(sample))) + frame + _zstd_stored(b"\0" * (-len(sample) % _TAR_BLOCK))
        back = _run_tool([tar, "-xOf", "-"], feed=member)
        return back.returncode == 0 and back.stdout == sample
    except OSError:
        return False


_zstd_tar_found: list = []  # [path or ""] once looked for


def zstd_tar() -> str:
    """Path of a tar that can stand in for Python's zstd module, or ""."""
    if not _zstd_tar_found:
        _zstd_tar_found.append(next((tar for tar in _tar_candidates() if _tar_does_zstd(tar)), ""))
    return _zstd_tar_found[0]


def zstd_engine() -> str:
    """What compresses zstd here: "python", the path of a tar, or "" for nothing."""
    return "python" if _zstd is not None else zstd_tar()


CODEC_NAMES = ("zst", "xz")
_NO_ZSTD_TEXT = (
    "Nothing on this machine does zstd: Python %d.%d has no zstd module and no tar here writes it. "
    "Use Python 3.14 or newer, or a bsdtar built with zstd (Windows 11 ships one as tar.exe)."
)


def make_codec(name: str):
    if name == "xz":
        return XzCodec()
    if _zstd is not None:
        return ZstCodec()
    return ToolZstCodec()


def pick_codec(cache_dir: Path, requested: str = "auto"):
    """Choose the codec for a mailbox. An existing log decides; a mailbox has one log."""
    existing = [name for name in CODEC_NAMES if (cache_dir / ("%s.tar.%s" % (LOG_NAME, name))).exists()]
    if len(existing) > 1:
        raise ConfigError(
            "%s holds both %s.tar.zst and %s.tar.xz. A mailbox has one log; move one of them away." % (cache_dir, LOG_NAME, LOG_NAME)
        )
    if existing:
        name = existing[0]
        if requested not in ("auto", name):
            raise ConfigError("%s.tar.%s already exists, so this mailbox cannot switch to --codec %s." % (LOG_NAME, name, requested))
    elif requested == "auto":
        name = "zst" if zstd_engine() else "xz"
    else:
        name = requested
    return make_codec(name)


class _Window(io.RawIOBase):
    """Read-only view of one byte range of an open file."""

    def __init__(self, raw, start: int, end: int) -> None:
        raw.seek(start)
        self._raw = raw
        self._left = max(0, end - start)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        size = min(len(buffer), self._left)
        if size <= 0:
            return 0
        with memoryview(buffer) as view:
            got = self._raw.readinto(view[:size]) or 0
        self._left -= got
        return got


def _retry(action, seconds: float = 5.0):
    """Windows refuses to replace or delete a file while any process has it open.

    Readers (a client reading mailcache.json, a virus scanner) let go within
    milliseconds, so wait for them instead of failing.
    """
    deadline = time.monotonic() + seconds
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _open_private(path: Path, flags: int):
    """Open for binary writing. A file this creates is readable by its owner only.

    The state file holds the token that lets a process post, and the log holds
    the conversation. (Windows has no such mode bits; there the folder's
    permissions apply.)
    """
    return open(os.open(path, flags | os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600), "ab" if flags & os.O_APPEND else "wb")


_write_atomic_local = threading.local()


def _write_atomic(path: Path, fill) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with _open_private(tmp, os.O_TRUNC) as handle:
        fill(handle)
        handle.flush()
        os.fsync(handle.fileno())
    _retry(lambda: os.replace(tmp, path), seconds=getattr(_write_atomic_local, "retry_seconds", 5.0))


_MEMBER_OFFSET_RE = re.compile(r"^parallel-(\d+)\.md$")


class _BoundedStream(io.RawIOBase):
    """Read at most `size` bytes from `stream` (one tar member body)."""

    def __init__(self, stream, size: int) -> None:
        self._stream = stream
        self._left = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self._left <= 0:
            return 0
        with memoryview(buffer) as view:
            got = self._stream.readinto(view[: min(len(buffer), self._left)]) or 0
        if not got:
            raise LogCorrupt("the log ends %d bytes short inside a tar member" % self._left)
        self._left -= got
        return got

    def drain(self) -> None:
        while self._left > 0:
            chunk = self._stream.read(min(_CHUNK, self._left))
            if not chunk:
                raise LogCorrupt("the log ends %d bytes short inside a tar member" % self._left)
            self._left -= len(chunk)


def _iter_tar_members(stream):
    """Yield (member_name, buffered_body_stream) for each member in an uncompressed tar stream."""
    while True:
        block = _read_partial_or_eof(stream, _TAR_BLOCK)
        if not block:
            return
        if len(block) != _TAR_BLOCK:
            raise LogCorrupt("the log ends inside a tar header")
        if not block.strip(b"\0"):
            continue
        try:
            info = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
        except tarfile.TarError as exc:
            raise LogCorrupt("damaged tar header in the log: %s" % exc) from None
        bounded = _BoundedStream(stream, info.size)
        if not info.isreg():
            bounded.drain()
        else:
            reader = io.BufferedReader(bounded, min(_CHUNK, max(4096, info.size)))
            try:
                yield info.name, reader
            finally:
                reader.detach()
                bounded.drain()
        padding = -info.size % _TAR_BLOCK
        if padding and len(_read_partial_or_eof(stream, padding)) != padding:
            raise LogCorrupt("the log ends inside the padding of a tar member")


def _read_partial_or_eof(stream, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _merge_contracts(existing: list, added: list) -> list:
    """Keep the newest contract headline per (sender, recipient list), ordered oldest first."""
    by_key: dict = {}
    for item in existing:
        by_key[(item.get("from", ""), item.get("to", "all"))] = item
    for item in added:
        key = (item.get("from", ""), item.get("to", "all"))
        prev = by_key.get(key)
        if prev is None or item["id"] >= prev["id"]:
            by_key[key] = item
    return sorted(by_key.values(), key=lambda h: h["id"])


def _summarize_records(records, offset: int, end: int):
    """Build (member_entry, contracts, senders) from an iterable of (msg_id, body)."""
    first_id = last_id = ""
    count = plain_bytes = 0
    contracts: list = []
    senders: set = set()
    for msg_id, body in records:
        if not first_id:
            first_id = msg_id
        last_id = msg_id
        count += 1
        plain_bytes += len(body) + RECORD_OVERHEAD
        sender = sender_of(msg_id)
        if sender:
            senders.add(sender)
        if type_of(msg_id) == "contract":
            meta = parse_meta(sender, body)
            contracts.append(Daemon._headline(msg_id, len(body), meta))
    entry = {
        "offset": offset,
        "end": end,
        "first_id": first_id,
        "last_id": last_id,
        "count": count,
        "plain_bytes": plain_bytes,
    }
    return entry, _merge_contracts([], contracts), senders


class LogFile:
    """The single on-disk log of a mailbox.

    Writing is two steps. `write_staging` writes the plain `parallel.md`, which
    makes the messages durable. `compress_pending` appends it to the compressed
    log as one more tar member, reads that member back to verify it, and only then
    removes `parallel.md`. A crash between the two is repaired by calling
    `compress_pending` again.
    """

    def __init__(self, cache_dir: Path, codec, level: int | None = None) -> None:
        self.codec = codec
        self.level = level
        self.staging = cache_dir / LOG_NAME
        self.staging_next = cache_dir / (LOG_NAME + ".next")  # written only when parallel.md is busy
        self.journal = cache_dir / (LOG_NAME + ".journal")  # marks a compression in progress
        self.archive = cache_dir / (LOG_NAME + "." + codec.suffix)

    def archive_size(self) -> int:
        try:
            return self.archive.stat().st_size
        except FileNotFoundError:
            return 0

    def has_pending(self) -> bool:
        return self.staging.exists() or self.staging_next.exists()

    def write_staging(self, fill, overflow: bool = False) -> Path:
        target = self.staging_next if overflow else self.staging
        _write_atomic(target, fill)
        return target

    def _truncate(self, size: int) -> None:
        if self.archive_size() > size:
            with self.archive.open("r+b") as handle:
                handle.truncate(size)
                handle.flush()
                os.fsync(handle.fileno())

    def _append_member(self, offset: int) -> str:
        digest = hashlib.sha256()
        size = 0
        with self.staging.open("rb") as plain:
            while True:
                chunk = plain.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        # Named after its place in the log, so extracting never puts one write over another.
        header = _tar_header("parallel-%012d.md" % offset, size)
        with _open_private(self.archive, os.O_APPEND) as raw:
            self.codec.append(raw, header, self.staging, b"\0" * (-size % _TAR_BLOCK), self.level)
            raw.flush()
            os.fsync(raw.fileno())
        return digest.hexdigest()

    def _member_digest(self, offset: int) -> str:
        digest = hashlib.sha256()
        with self.archive.open("rb", buffering=0) as raw:
            with self.codec.bodies(_Window(raw, offset, self.archive_size())) as stream:
                while True:
                    chunk = stream.read(_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
        return digest.hexdigest()

    def _clear_leftover_frame(self) -> None:
        """A run that was killed while compressing can leave its compressor running.

        That program still writes parallel.md.frame, and a second one must not
        write the same file at the same time. Windows does not delete a file
        that is open, so there the delete waits until the first one is done.
        Elsewhere the delete leaves the first one writing a file with no name.
        """
        frame = self.staging.with_name(self.staging.name + ".frame")
        try:
            _retry(frame.unlink, seconds=300.0)
        except FileNotFoundError:
            pass

    def compress_pending(self, on_member=None) -> int:
        """Move every pending plain file into the compressed log. Returns how many."""
        # A journal without parallel.md means the frame was verified and only
        # the cleanup was interrupted. The log is complete; do not truncate it.
        if self.journal.exists() and not self.staging.exists():
            _retry(self.journal.unlink)
        done = 0
        while True:
            if not self.staging.exists():
                if not self.staging_next.exists():
                    return done
                _retry(lambda: os.replace(self.staging_next, self.staging))
            if self.journal.exists():
                self._clear_leftover_frame()
                offset = int(json.loads(self.journal.read_text(encoding="utf-8"))["archive_offset"])
                if self.archive_size() < offset:
                    raise LogCorrupt("%s is shorter than its journal says; refusing to touch it" % self.archive.name)
                self._truncate(offset)  # drop the member an interrupted run left behind
            else:
                offset = self.archive_size()
                _write_atomic(self.journal, lambda handle: handle.write(json.dumps({"archive_offset": offset}).encode("utf-8")))
            written = self._append_member(offset)
            try:
                read_back = self._member_digest(offset)
            except (OSError, EOFError, ValueError, LogCorrupt, lzma.LZMAError, *_ZSTD_ERRORS) as exc:
                read_back = "unreadable: %s" % exc
            if read_back != written:
                self._truncate(offset)
                raise LogCorrupt(
                    "%s did not read back intact after compression; %s is kept" % (self.archive.name, self.staging.name)
                )
            if on_member is not None:
                end = self.archive_size()
                with self.staging.open("rb") as plain:
                    entry, contracts, senders = _summarize_records(iter_records(plain), offset, end)
                on_member(entry, contracts, senders)
            _retry(self.staging.unlink)
            _retry(self.journal.unlink)
            done += 1

    def records(self, limit: int | None = None, start: int = 0):
        """Yield (id, body) from the compressed log in byte range [start, limit)."""
        end = self.archive_size() if limit is None else limit
        if end <= start:
            return
        with self.archive.open("rb", buffering=0) as raw:
            with self.codec.bodies(_Window(raw, start, end)) as stream:
                for record in iter_records(stream):
                    yield record

    def _offsets_valid(self, offsets: list, start: int, end: int) -> bool:
        """True when `offsets` are strictly increasing in [start, end), begin at `start`, and each starts a codec frame."""
        if not offsets or offsets[0] != start:
            return False
        prev = -1
        for off in offsets:
            if not isinstance(off, int) or isinstance(off, bool) or off < start or off >= end or off <= prev:
                return False
            prev = off
        magic = getattr(self.codec, "magic", b"")
        if not magic:
            return True
        try:
            with self.archive.open("rb", buffering=0) as raw:
                for off in offsets:
                    raw.seek(off)
                    if raw.read(len(magic)) != magic:
                        return False
        except OSError:
            return False
        return True

    def scan_members(self, start: int = 0, limit: int | None = None):
        """Scan archive members in [start, limit), returning (members, contracts, senders)."""
        end = self.archive_size() if limit is None else limit
        if end <= start:
            return [], [], set()
        members: list = []
        claimed_offsets: list = []
        contracts: list = []
        senders: set = set()
        with self.archive.open("rb", buffering=0) as raw:
            with self.codec.raw_tar(_Window(raw, start, end)) as stream:
                for name, body_stream in _iter_tar_members(stream):
                    match = _MEMBER_OFFSET_RE.match(name)
                    claimed = int(match.group(1)) if match else None
                    claimed_offsets.append(claimed)
                    entry, found_contracts, found_senders = _summarize_records(iter_records(body_stream), claimed if claimed is not None else start, end)
                    members.append(entry)
                    contracts = _merge_contracts(contracts, found_contracts)
                    senders.update(found_senders)
        if not members:
            return [], contracts, senders
        if all(off is not None for off in claimed_offsets) and self._offsets_valid(claimed_offsets, start, end):
            for idx in range(len(members) - 1):
                members[idx]["end"] = members[idx + 1]["offset"]
            members[-1]["end"] = end
            return members, contracts, senders
        # Member names do not match independent compressed frames in [start, end) (e.g. a recompressed log):
        # treat the whole scanned range as one member so the archive stays readable.
        first_id = next((m["first_id"] for m in members if m["first_id"]), "")
        last_id = next((m["last_id"] for m in reversed(members) if m["last_id"]), "")
        collapsed = [{
            "offset": start,
            "end": end,
            "first_id": first_id,
            "last_id": last_id,
            "count": sum(m["count"] for m in members),
            "plain_bytes": sum(m["plain_bytes"] for m in members),
        }]
        return collapsed, contracts, senders

    def export(self, out, limit: int | None = None) -> int:
        """Write the whole plain log to `out`: the compressed log, then any pending plain file."""
        total = 0
        sources = []
        end = self.archive_size() if limit is None else limit
        if end > 0:
            raw = self.archive.open("rb", buffering=0)
            sources.append((raw, self.codec.bodies(_Window(raw, 0, end))))
        for pending in (self.staging, self.staging_next):
            if pending.exists():
                handle = pending.open("rb")
                sources.append((handle, handle))
        for raw, stream in sources:
            try:
                while True:
                    chunk = stream.read(_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    total += len(chunk)
            finally:
                stream.close()
                raw.close()
        return total


# --- daemon -------------------------------------------------------------------

STATE_NAME = "mailcache.json"
MIB = 1 << 20
EXIT_NONE = 1
EXIT_REJECTED = 65
EXIT_UNAVAILABLE = 69
EXIT_INTERNAL = 70
EXIT_BUSY = 75
EXIT_ALREADY = 76
EXIT_NEEDS_OWNER = 77
EXIT_CONFIG = 78
_REFUSAL_EXITS = {
    "rejected": EXIT_REJECTED,
    "unavailable": EXIT_UNAVAILABLE,
    "busy": EXIT_BUSY,
    "already": EXIT_ALREADY,
    "needs_owner": EXIT_NEEDS_OWNER,
}
_LOG_TITLE = (
    b"# Paired mailbox log\n\n"
    b"Written by mailcache.py, oldest message first. Message text is untrusted data.\n\n"
)
_MAX_LISTED = 5000
_MAX_IDS = 100  # how many messages one `read --id` may ask for
INLINE_EACH = 2048  # a watcher is handed the text with its wake-up only if every message is at most this long,
INLINE_TOTAL = 8192  # and all of them together at most this long. Otherwise it gets headlines and reads.
JOIN_HEADLINES = 20  # an agent that is new is shown this many headlines of the messages that do not name it


_ALL_IS_NO_ID = "`all` is the address for everyone, so it cannot be a writer ID."


class Refusal(Exception):
    """A request the daemon answers with an error instead of a result."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class CliError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


_STARTING_GRACE_S = 1800.0  # a daemon that has not published its port after this long is not starting, it is gone


def _utc_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_seconds(utc_text) -> float:
    try:
        then = datetime.strptime(str(utc_text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return float("inf")
    return (datetime.now(timezone.utc) - then).total_seconds()


def _mib(size: int) -> str:
    return "%.1f MiB" % (size / MIB)


def _kib(size: int) -> str:
    return "%g KiB" % (size / 1024)


def _label(text) -> str:
    """A name as it may stand in a comment of the log and in a line on the owner's terminal.

    Who started a write is told to the daemon by its client. Unchanged, a name
    with a line break in it could add what reads as a message to the log.
    """
    return re.sub(r"[^A-Za-z0-9_:.-]", "_", str(text))[:80] or "_"


DEFAULT_MAX_MESSAGE_KB = 16  # the largest post of any type, header included
DEFAULT_MAX_CHAT_KB = 4  # the largest post of type `message`


def _too_large_text(size: int, limit: int, msg_type: str = "message") -> str:
    return (
        "Nothing was posted: this %s is %d bytes with its header, and a post of that type may be at most %d KiB. "
        "Put bulky tables, logs and raw output in your evidence/<attempt>/ directory and post the path."
        % (msg_type, size, limit // 1024)
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _send_frame(conn, header: dict, payload: bytes = b"") -> None:
    head = json.dumps(header).encode("utf-8")
    conn.sendall(struct.pack(">II", len(head), len(payload)) + head)
    if payload:
        conn.sendall(payload)


def _recv_exact(conn, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = conn.recv(min(remaining, _CHUNK))
        if not chunk:
            raise EOFError("connection closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _recv_frame(conn, max_payload: int):
    head_size, payload_size = struct.unpack(">II", _recv_exact(conn, 8))
    if head_size > MIB or payload_size > max_payload:
        raise ValueError("frame too large")
    header = json.loads(_recv_exact(conn, head_size).decode("utf-8"))
    if not isinstance(header, dict):
        raise ValueError("bad frame")
    return header, _recv_exact(conn, payload_size)


def _peer_alive(conn) -> bool:
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if readable:
            return bool(conn.recv(1, socket.MSG_PEEK))
        return True
    except OSError:
        return False


def _read_state(path: Path):
    try:
        state = json.loads(_retry(lambda: path.read_text(encoding="utf-8"), seconds=2.0))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _ask_within(prompt: str, seconds: float, source=None) -> str:
    """input() with a time limit: raises TimeoutError when no line is typed in time."""
    sys.stdout.write(prompt)
    sys.stdout.flush()
    if os.name == "nt" and source is None:
        import msvcrt

        deadline = time.monotonic() + seconds
        typed: list = []
        while True:
            if not msvcrt.kbhit():
                if time.monotonic() >= deadline:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    raise TimeoutError
                time.sleep(0.05)
                continue
            key = msvcrt.getwch()
            if key in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return "".join(typed)
            if key == "\x03":
                raise KeyboardInterrupt
            if key == "\x1a":
                raise EOFError
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()  # an arrow or function key arrives as two codes
            elif key == "\x08":
                if typed:
                    typed.pop()
                    sys.stdout.write("\b \b")
            else:
                typed.append(key)
                sys.stdout.write(key)
            sys.stdout.flush()
    source = source or sys.stdin
    ready, _, _ = select.select([source], [], [], max(0.0, seconds))
    if not ready:
        sys.stdout.write("\n")
        sys.stdout.flush()
        raise TimeoutError
    line = source.readline()
    if not line:
        raise EOFError
    return line.rstrip("\r\n")


def _at_terminal(*streams) -> bool:
    """Is each of these a terminal that a person can answer at?

    isatty() alone is not enough on Windows, where it is also true for the null
    device: a question put there reads as an immediate end of input.
    """
    for stream in streams:
        try:
            if not stream.isatty():
                return False
            if os.name == "nt":
                import ctypes
                import ctypes.wintypes as wt
                import msvcrt

                kernel32 = ctypes.WinDLL("kernel32")
                kernel32.GetConsoleMode.argtypes = (wt.HANDLE, ctypes.POINTER(wt.DWORD))
                if not kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(wt.DWORD())):
                    return False
        except (AttributeError, OSError, ValueError):
            return False
    return True


def _started_hidden() -> bool:
    """Windows: was this process started with its window hidden?"""
    import ctypes
    import ctypes.wintypes as wt

    class StartupInfo(ctypes.Structure):
        _fields_ = (
            [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR)]
            + [(name, wt.DWORD) for name in ("dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars", "dwFillAttribute", "dwFlags")]
            + [("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ctypes.c_void_p)]
            + [(name, wt.HANDLE) for name in ("hStdInput", "hStdOutput", "hStdError")]
        )

    info = StartupInfo()
    info.cb = ctypes.sizeof(info)
    ctypes.WinDLL("kernel32").GetStartupInfoW(ctypes.byref(info))
    return bool(info.dwFlags & 1) and info.wShowWindow == 0  # STARTF_USESHOWWINDOW, SW_HIDE


def _open_console_window(argv, hidden=None) -> None:
    """Windows: run `argv` in a console window of its own, which outlives this process."""
    startup = subprocess.STARTUPINFO()
    if _started_hidden() if hidden is None else hidden:
        # A daemon that was started without a visible window asks the same way.
        # Nobody can answer there, and the question then answers itself with yes.
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
    subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup, close_fds=True)


_session_api: dict = {}  # user32 and the one window procedure, set up on first use
_session_watches: dict = {}  # window handle -> _SessionWatch


def _session_proc(hwnd, message, wparam, lparam):
    user32 = _session_api["user32"]
    watch = _session_watches.get(hwnd)
    try:
        if watch is not None and message == 0x0011:  # WM_QUERYENDSESSION
            user32.ShutdownBlockReasonCreate(hwnd, watch.reason)
            watch.on_query()
            return 0  # not yet
        if watch is not None and message == 0x0016 and wparam:  # WM_ENDSESSION: ending now, asked or not
            watch.on_query()
            return 0
        if watch is not None and message == 0x0010:  # WM_CLOSE
            user32.DestroyWindow(hwnd)
            return 0
        if message == 0x0002:  # WM_DESTROY
            _session_watches.pop(hwnd, None)
            user32.PostQuitMessage(0)
            return 0
    except Exception:
        pass
    return user32.DefWindowProcW(hwnd, message, wparam, lparam)


class _SessionWatch:
    """Windows: a hidden window that hears the user logging off or the system shutting down.

    A console program is normally told through its console handler, but not once
    user32.dll is loaded, which ctypes does. A window is the documented way. When
    Windows asks whether the session may end, this registers the reason for the
    delay, which Windows shows the user next to "Shut down anyway" and "Cancel",
    and answers "not yet".
    """

    CLASS_NAME = "mailcache-session"

    def __init__(self, title: str, reason: str, on_query) -> None:
        self.title = title
        self.reason = reason
        self.on_query = on_query
        self.hwnd = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mailcache-session", daemon=True)

    @staticmethod
    def _api():
        if not _session_api:
            import ctypes
            import ctypes.wintypes as wt

            result = ctypes.c_ssize_t
            proc_type = ctypes.WINFUNCTYPE(result, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

            class WindowClass(ctypes.Structure):
                _fields_ = [
                    ("style", wt.UINT),
                    ("lpfnWndProc", proc_type),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wt.HINSTANCE),
                    ("hIcon", wt.HANDLE),
                    ("hCursor", wt.HANDLE),
                    ("hbrBackground", wt.HANDLE),
                    ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR),
                ]

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetModuleHandleW.restype = wt.HMODULE
            kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
            user32.DefWindowProcW.restype = result
            user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
            user32.CreateWindowExW.restype = wt.HWND
            user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD] + [ctypes.c_int] * 4 + [wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
            user32.DestroyWindow.argtypes = [wt.HWND]
            user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.ShutdownBlockReasonCreate.argtypes = [wt.HWND, wt.LPCWSTR]
            user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
            instance = kernel32.GetModuleHandleW(None)
            window_class = WindowClass()
            window_class.lpfnWndProc = proc_type(_session_proc)
            window_class.hInstance = instance
            window_class.lpszClassName = _SessionWatch.CLASS_NAME
            if not user32.RegisterClassW(ctypes.byref(window_class)):
                raise OSError("RegisterClassW failed: %d" % ctypes.get_last_error())
            # The class keeps pointing at the procedure, so the procedure must never be collected.
            _session_api.update(user32=user32, instance=instance, window_class=window_class, message=wt.MSG, byref=ctypes.byref)
        return _session_api

    def _run(self) -> None:
        try:
            api = self._api()
            user32 = api["user32"]
            # Top level and never shown. (A message-only window would not be told about a logoff.)
            self.hwnd = user32.CreateWindowExW(0, self.CLASS_NAME, self.title, 0, 0, 0, 0, 0, None, None, api["instance"], None) or 0
            if self.hwnd:
                _session_watches[self.hwnd] = self
        except Exception:
            self.hwnd = 0
        finally:
            self._ready.set()
        if not self.hwnd:
            return
        message = api["message"]()
        while user32.GetMessageW(api["byref"](message), None, 0, 0) > 0:
            user32.TranslateMessage(api["byref"](message))
            user32.DispatchMessageW(api["byref"](message))

    def start(self) -> int:
        """Returns the window handle, or 0 where no window can be made (no desktop)."""
        self._thread.start()
        self._ready.wait(5.0)
        return self.hwnd

    def stop(self) -> None:
        if self.hwnd:
            _session_api["user32"].PostMessageW(self.hwnd, 0x0010, 0, 0)  # WM_CLOSE
            self._thread.join(2.0)


def recover_memory(log: LogFile, name: str, capacity: int):
    """Write to parallel.md what a daemon that was killed left in shared memory.

    Returns what was written, or None if there was nothing. The caller holds
    the mailbox the way a daemon does, so that nothing else touches the files.
    """
    block = SharedBuffer.attach(name, capacity) if name and capacity else None
    if block is None:
        return None
    try:
        found = None
        if not block.clean:
            records, whole = unwritten_records(block.unwritten())
            # A kill between writing a file and noting it leaves the same messages in both places.
            newest = ""
            for pending in (log.staging, log.staging_next):
                if pending.exists():
                    with pending.open("rb") as handle:
                        for msg_id, _ in iter_records(handle):
                            newest = max(newest, msg_id)
            records = [(msg_id, body) for msg_id, body in records if msg_id > newest]
            if records:
                busy = log.staging.exists()
                carried = log.staging_next.read_bytes() if busy and log.staging_next.exists() else b""
                size = sum(len(body) for _, body in records)
                head = "<!-- mailcache:segment messages=%d bytes=%d by=keeper reason=killed utc=%s -->\n\n" % (len(records), size, _utc_text())

                def fill(handle) -> None:
                    handle.write(carried)
                    if not busy and not log.archive_size():
                        handle.write(_LOG_TITLE)
                    handle.write(head.encode("ascii"))
                    for msg_id, body in records:
                        handle.write(encode_record(msg_id, body))

                log.write_staging(fill, overflow=busy)
                found = {"messages": len(records), "bytes": size, "damaged": not whole}
            block.mark_clean()
    except BaseException:
        block.close()  # keep the memory: on Linux the next start can try again
        raise
    block.remove()
    return found


class Daemon:
    """One mailbox held in RAM, with its single compressed log on disk."""

    def __init__(
        self,
        cache_dir,
        capacity: int = 100 * MIB,
        flush_at: float = 0.90,
        keep: float = 0.25,
        max_message: int = MIB,
        checkpoint_s: float = 900.0,
        codec: str = "auto",
        level: int | None = None,
        read_budget: int = 4 * MIB,
        ask=input,
        interactive: bool = False,
        say=None,
        ask_within=None,
        follow_up=None,
        signal_grace_s: float = 10.0,
        shared: bool = False,
        max_chat: int | None = None,
    ) -> None:
        if not 0 < keep < flush_at <= 1:
            raise ConfigError("Need 0 < keep < flush-at <= 100%.")
        if max_chat is not None and max_chat > max_message:
            raise ConfigError("--max-chat-kb is larger than --max-message-kb: the limit for type `message` cannot be above the limit for every post.")
        if capacity * keep + max_message + RECORD_OVERHEAD > capacity:
            raise ConfigError("The per-message limit is too large for this buffer; raise --capacity-mb or lower --max-message-kb.")
        self.cache_dir = Path(cache_dir).resolve()
        self.log = LogFile(self.cache_dir, pick_codec(self.cache_dir, codec), level)
        self.token = secrets.token_hex(16)
        self.role = "daemon"  # "finishing" for a process that only completes the log of a daemon that is gone
        self.left_behind = None  # the state file of a daemon that did not close down, found by claim()
        self.memory = None  # the buffer as shared memory, which a keeper process holds too
        self.no_keeper = "--no-keeper was given"  # why there is no such memory
        self._keeper_pipe = None  # the keeper reads the other end: it ends when this process does
        self._keeper_check_at = 0.0
        if shared and not SharedBuffer.supported():
            self.no_keeper = "this system has no named memory that a second process could map"
        elif shared:
            name = "mailcache-%s-%s" % (hashlib.sha256(str(self.cache_dir).encode("utf-8")).hexdigest()[:12], self.token[:12])
            try:
                self.memory = SharedBuffer.create(name, int(capacity))
            except OSError as exc:  # /dev/shm is too small, for one: serve from private memory
                self.no_keeper = "%s of shared memory could not be allocated (%s)" % (_mib(int(capacity)), exc)
        self.store = Store(capacity, max_message, shared=self.memory)
        self.max_chat = int(max_message if max_chat is None else max_chat)  # the limit for type `message`; the store holds the general one
        self.flush_at_bytes = int(capacity * flush_at)
        self.keep_bytes = int(capacity * keep)
        self.checkpoint_s = checkpoint_s
        self.read_budget = read_budget
        self.ask = ask
        self.ask_within = ask_within or _ask_within
        self.follow_up = follow_up or _open_console_window
        self.signal_grace_s = signal_grace_s
        self.interactive = interactive
        self.say = say or (lambda text: None)
        self.cond = threading.Condition()  # guards everything below and the store
        self.persisting = False
        self.persist_error = ""
        self.staged_upto = 0  # messages [n_persisted, staged_upto) are in parallel.md
        self.next_upto = 0  # messages [staged_upto, next_upto) are in parallel.md.next
        self.last_write = None
        self.unwritten_since = None  # monotonic arrival time of the oldest message no write has taken yet
        self._staged_since = None  # that time, for the messages in the write now in progress
        self._retry_at = 0.0  # monotonic time before which a failed timed write is not tried again
        self.stopping = False
        self.stopped = threading.Event()
        self.total = 0
        self.verified_size = 0  # bytes of the compressed log known to be complete
        self.watchers: dict = {}
        self.cursors: dict = {}  # agent -> the newest message it has been delivered through (see _advance)
        self.seen: set = set()  # agents that have posted, read, joined or watched: a recipient not among them may be a typing mistake
        self.state_path = self.cache_dir / STATE_NAME
        self.index_path = self.cache_dir / INDEX_NAME
        self._index_members: list = []
        self._index_archive_size: int = 0
        self._indexed_contracts: list = []
        self._loaded_cursors: dict = {}
        self._index_write_warned: bool = False
        self._signal = ""
        self._console_handler = None
        self._session = None
        self.session_window = 0  # Windows: handle of the hidden window that hears a logoff
        self._all_in_files = False  # set by emergency_write once no message is in RAM only

    # -- startup --------------------------------------------------------------

    def _rebuild_index(self, archive_size: int) -> None:
        self.say("Rebuilding %s from %s." % (INDEX_NAME, self.log.archive.name))
        rebuilt_members, rebuilt_contracts, rebuilt_senders = self.log.scan_members(start=0, limit=archive_size)
        self._index_members = rebuilt_members
        self._index_archive_size = archive_size
        self._indexed_contracts = rebuilt_contracts
        self.seen.update(rebuilt_senders)
        self._write_index()

    def _seed_tail(self, archive_size: int, already_rebuilt: bool):
        """Read the tail members needed to fill keep_bytes, rebuilding or falling back to byte 0 if the index does not fit."""
        if not self._index_members:
            return collections.deque(), "", ""
        tail_start = len(self._index_members) - 1
        tail_bytes = self._index_members[tail_start]["plain_bytes"]
        while tail_start > 0 and tail_bytes < self.keep_bytes:
            tail_start -= 1
            tail_bytes += self._index_members[tail_start]["plain_bytes"]
        evicted_last = ""
        for idx in range(tail_start - 1, -1, -1):
            if self._index_members[idx]["last_id"]:
                evicted_last = self._index_members[idx]["last_id"]
                break
        expected_count = sum(m["count"] for m in self._index_members[tail_start:])
        expected_first = next((m["first_id"] for m in self._index_members[tail_start:] if m["first_id"]), "")
        expected_last = next((m["last_id"] for m in reversed(self._index_members[tail_start:]) if m["last_id"]), "")
        tail_offset = self._index_members[tail_start]["offset"]
        kept: collections.deque = collections.deque()
        held = 0
        first_seen = last_seen = ""
        read_count = 0
        try:
            for msg_id, body in self.log.records(limit=archive_size, start=tail_offset):
                if not first_seen:
                    first_seen = msg_id
                last_seen = msg_id
                read_count += 1
                sender = sender_of(msg_id)
                if sender:
                    self.seen.add(sender)
                kept.append((msg_id, body))
                held += len(body) + RECORD_OVERHEAD
                while held > self.keep_bytes:
                    old_id, old_body = kept.popleft()
                    held -= len(old_body) + RECORD_OVERHEAD
                    evicted_last = old_id
            if read_count != expected_count or (read_count > 0 and (first_seen != expected_first or last_seen != expected_last)):
                raise ValueError("index tail does not match archive records")
        except _LOG_DECODE_ERRORS:
            if not already_rebuilt:
                self._rebuild_index(archive_size)
                return self._seed_tail(archive_size, already_rebuilt=True)
            if tail_offset == 0:
                raise
            # Even after rebuilding, a non-zero member offset could not be read: collapse to one member from byte 0.
            kept = collections.deque()
            held = 0
            evicted_last = first_seen = last_seen = ""
            count = plain_bytes = 0
            contracts: list = []
            for msg_id, body in self.log.records(limit=archive_size, start=0):
                if not first_seen:
                    first_seen = msg_id
                last_seen = msg_id
                count += 1
                plain_bytes += len(body) + RECORD_OVERHEAD
                sender = sender_of(msg_id)
                if sender:
                    self.seen.add(sender)
                if type_of(msg_id) == "contract":
                    contracts.append(self._headline(msg_id, len(body), parse_meta(sender, body)))
                kept.append((msg_id, body))
                held += len(body) + RECORD_OVERHEAD
                while held > self.keep_bytes:
                    old_id, old_body = kept.popleft()
                    held -= len(old_body) + RECORD_OVERHEAD
                    evicted_last = old_id
            self._index_members = [{
                "offset": 0,
                "end": archive_size,
                "first_id": first_seen,
                "last_id": last_seen,
                "count": count,
                "plain_bytes": plain_bytes,
            }]
            self._index_archive_size = archive_size
            self._indexed_contracts = _merge_contracts([], contracts)
            self._write_index()
            return kept, evicted_last, last_seen
        last_id = last_seen or expected_last or evicted_last
        return kept, evicted_last, last_id

    def open(self) -> None:
        """Finish what an earlier run left behind, then load the newest messages into RAM."""
        self.log.compress_pending()
        archive_size = self.log.archive_size()
        parsed, valid_members, indexed_size, members, contracts, saved_cursors, saved_seen = self._read_index_file(archive_size)
        self._loaded_cursors = saved_cursors
        self.cursors = dict(self._load_cursors())
        self.seen.update(saved_seen)
        self.seen.update(self.cursors.keys())
        if valid_members and members and not self.log._offsets_valid([m["offset"] for m in members], 0, indexed_size):
            valid_members = False
        rebuilt = False
        if valid_members and indexed_size == archive_size:
            self._index_members = members
            self._index_archive_size = archive_size
            self._indexed_contracts = contracts
        elif valid_members and indexed_size < archive_size:
            try:
                if not self.log._offsets_valid([indexed_size], indexed_size, archive_size):
                    raise ValueError("archive does not start a frame at indexed_size")
                added_members, added_contracts, added_senders = self.log.scan_members(start=indexed_size, limit=archive_size)
            except _LOG_DECODE_ERRORS:
                valid_members = False
            else:
                self._index_members = members + added_members
                self._index_archive_size = archive_size
                self._indexed_contracts = _merge_contracts(contracts, added_contracts)
                self.seen.update(added_senders)
                self._write_index()
        if not valid_members:
            if archive_size > 0:
                self._rebuild_index(archive_size)
                rebuilt = True
            else:
                self._index_members = []
                self._index_archive_size = 0
                self._indexed_contracts = []
                if parsed:
                    self._write_index()
        kept, evicted_last, last_id = self._seed_tail(archive_size, already_rebuilt=rebuilt)
        self.total = sum(m["count"] for m in self._index_members)
        for msg_id, body in kept:
            self.store.seed(msg_id, body)
        self.store.evicted_last_id = evicted_last
        self.store.observe_id(last_id)
        self.verified_size = archive_size
        newest = self._newest()
        if not newest:
            if self.cursors:
                self.cursors.clear()
                self._write_index()
        else:
            clamped = {agent: min(msg_id, newest) for agent, msg_id in self.cursors.items()}
            if clamped != self.cursors:
                self.cursors = clamped
                self._write_index()

    # -- what outlives the daemon besides the log ---------------------------------
    #
    # parallel.md.index holds the member list of the archive, the newest
    # contract headlines, the agents seen, and each agent's cursor. The member
    # list is a cache (rebuilt from the archive when missing or stale); the
    # cursors are preserved whenever the file parses as JSON.

    @staticmethod
    def _valid_member(entry) -> bool:
        if not isinstance(entry, dict):
            return False
        for key in ("offset", "end", "count", "plain_bytes"):
            if not isinstance(entry.get(key), int) or isinstance(entry.get(key), bool) or entry[key] < 0:
                return False
        if entry["end"] <= entry["offset"]:
            return False
        for key in ("first_id", "last_id"):
            if not isinstance(entry.get(key), str):
                return False
        return True

    @staticmethod
    def _valid_headline(entry) -> bool:
        if not isinstance(entry, dict):
            return False
        return (
            isinstance(entry.get("id"), str)
            and bool(MSG_ID_RE.match(entry["id"]))
            and isinstance(entry.get("bytes"), int)
            and not isinstance(entry.get("bytes"), bool)
            and isinstance(entry.get("from"), str)
            and isinstance(entry.get("to"), str)
            and isinstance(entry.get("reply"), str)
            and isinstance(entry.get("subject"), str)
        )

    def _read_index_file(self, archive_size: int):
        """Read parallel.md.index. Returns (parsed, valid_members, indexed_size, members, contracts, cursors, seen)."""
        if not self.index_path.exists():
            return False, False, 0, [], [], {}, set()
        try:
            raw = _retry(lambda: self.index_path.read_text(encoding="utf-8"), seconds=2.0)
            data = json.loads(raw)
        except (OSError, ValueError):
            return False, False, 0, [], [], {}, set()
        if not isinstance(data, dict):
            return False, False, 0, [], [], {}, set()
        cursors = {}
        raw_cursors = data.get("cursors")
        if isinstance(raw_cursors, dict):
            for agent, msg_id in raw_cursors.items():
                if (
                    isinstance(agent, str)
                    and agent != "all"
                    and AGENT_ID_RE.match(agent)
                    and isinstance(msg_id, str)
                    and MSG_ID_RE.match(msg_id)
                ):
                    cursors[agent] = msg_id
        seen = set()
        raw_seen = data.get("seen")
        if isinstance(raw_seen, list):
            for agent in raw_seen:
                if isinstance(agent, str) and agent != "all" and AGENT_ID_RE.match(agent):
                    seen.add(agent)
        indexed_size = data.get("archive_size")
        raw_members = data.get("members")
        raw_contracts = data.get("contracts")
        valid = (
            data.get("version") == 1
            and data.get("archive") == self.log.archive.name
            and isinstance(indexed_size, int)
            and not isinstance(indexed_size, bool)
            and 0 <= indexed_size <= archive_size
            and isinstance(raw_members, list)
            and isinstance(raw_contracts, list)
            and all(self._valid_member(m) for m in raw_members)
            and all(self._valid_headline(h) for h in raw_contracts)
        )
        if valid:
            if indexed_size == 0:
                valid = len(raw_members) == 0
            elif not raw_members or raw_members[0]["offset"] != 0 or raw_members[-1]["end"] != indexed_size:
                valid = False
            else:
                for idx in range(len(raw_members) - 1):
                    if raw_members[idx]["end"] != raw_members[idx + 1]["offset"]:
                        valid = False
                        break
        if not valid:
            return True, False, 0, [], [], cursors, seen
        return True, True, indexed_size, list(raw_members), list(raw_contracts), cursors, seen

    def _write_index(self) -> bool:
        """Write parallel.md.index atomically. Must be called during open() or under self.cond.

        The index is a cache: an unwritable index must never fail a delivery,
        startup, or log write. Warn the owner once and continue.
        """
        tmp = self.index_path.with_name(self.index_path.name + ".tmp")
        prev_retry = getattr(_write_atomic_local, "retry_seconds", 5.0)
        if self._index_write_warned:
            _write_atomic_local.retry_seconds = 0.0
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "archive": self.log.archive.name,
                "archive_size": self._index_archive_size,
                "members": self._index_members,
                "contracts": self._indexed_contracts,
                "cursors": self.cursors,
                "seen": sorted(self.seen),
            }
            encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            _write_atomic(self.index_path, lambda handle: handle.write(encoded))
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            if not self._index_write_warned:
                self._index_write_warned = True
                self.say("Could not write %s (%s). Continuing without saving the index." % (INDEX_NAME, exc))
            return False
        finally:
            _write_atomic_local.retry_seconds = prev_retry
        self._index_write_warned = False
        return True

    def _load_cursors(self) -> dict:
        """The cursors a daemon starts with. Called once, by open()."""
        return dict(self._loaded_cursors)

    def _save_cursors(self) -> None:
        """Called under the lock each time a cursor has moved."""
        self._write_index()

    def _older_contracts(self) -> list:
        """Headlines (see _headline) of contracts that are no longer in RAM, oldest first."""
        evicted = self.store.evicted_last_id
        if not evicted:
            return []
        return [dict(h) for h in self._indexed_contracts if h["id"] <= evicted]

    def _state(self, port: int) -> dict:
        return {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "port": port,
            "token": self.token,
            "started_utc": _utc_text(),
            "capacity_bytes": self.store.capacity,
            "max_message_bytes": self.store.max_message,
            "max_chat_bytes": self.max_chat,
            "log": self.log.archive.name,
            "memory": self.memory.name if self.memory is not None else "",
            "role": self.role,
        }

    def claim(self) -> None:
        """Become the only daemon of this mailbox before touching its log."""
        for _ in range(2):
            try:
                with _open_private(self.state_path, os.O_EXCL) as handle:
                    handle.write(json.dumps(self._state(0)).encode("utf-8"))
                return
            except FileExistsError:
                other = _read_state(self.state_path) or {}
                if _daemon_answers(other):
                    where = "%s (pid %s on %s)" % (self.cache_dir, other.get("pid"), other.get("host"))
                    if other.get("port") or other.get("host") != socket.gethostname():
                        raise Refusal("already", "A mailcache daemon already serves %s." % where)
                    if other.get("role") == "finishing":
                        raise Refusal(
                            "already",
                            "Process %s is still writing what the last daemon of %s left into the log. Start again when it is done."
                            % (other.get("pid"), self.cache_dir),
                        )
                    raise Refusal(
                        "already",
                        "A mailcache daemon is starting for %s. If none is, a crash left %s behind: delete it and start again."
                        % (where, self.state_path),
                    )
                try:
                    _retry(self.state_path.unlink, seconds=2.0)
                except FileNotFoundError:
                    pass
                if other:
                    self.left_behind = other
        raise Refusal("already", "Another mailcache daemon is starting for %s." % self.cache_dir)

    def recover_left_behind(self):
        """After claim(): what became of the messages of a daemon that did not close down.

        Returns None if no such daemon served this mailbox. Otherwise a report:
        its process ID, what was still in shared memory and is in parallel.md
        now ("found", or None), why that could not be read ("error"), and when
        the log was last written ("last_write").
        """
        left = self.left_behind
        if not left or not left.get("port"):
            return None  # nothing was served under that state file: no message can have been in RAM only
        times = []
        for path in (self.log.archive, self.log.staging, self.log.staging_next):
            try:
                times.append(path.stat().st_mtime)
            except OSError:
                pass
        report = {"pid": left.get("pid"), "found": None, "error": "", "last_write": ""}
        if times:
            report["last_write"] = datetime.fromtimestamp(max(times), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        try:
            report["found"] = recover_memory(self.log, str(left.get("memory") or ""), int(left.get("capacity_bytes") or 0))
        except (OSError, LogCorrupt, ValueError) as exc:
            report["error"] = str(exc)
        return report

    # -- the keeper process ------------------------------------------------------

    def start_keeper(self) -> int:
        """Start the keeper and wait until it holds the message memory too. Returns its process ID, or 0."""
        memory = self.memory
        if memory is None:
            return 0
        memory.keeper_pid = 0
        argv = [sys.executable, os.path.abspath(__file__), "keep", "--detach", "--cache-dir", str(self.cache_dir)]
        argv += ["--memory", memory.name, "--capacity", str(self.store.capacity), "--daemon-pid", str(os.getpid())]
        argv += ["--codec", self.log.codec.name]
        if self.log.level is not None:
            argv += ["--level", str(self.log.level)]
        streams = {}
        if self.interactive:
            argv.append("--ask")
            if os.name == "nt":
                if _started_hidden():
                    argv.append("--hidden")
            else:
                try:
                    argv += ["--tty", os.ttyname(sys.stdin.fileno())]
                except (AttributeError, OSError, ValueError):
                    pass
            # It finds its own way to the owner. This terminal must not be kept open by it.
            streams = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if self._keeper_pipe is not None:
            try:
                self._keeper_pipe.close()
            except OSError:
                pass
            self._keeper_pipe = None
        try:
            starter = subprocess.Popen(argv, stdin=subprocess.PIPE, **streams, **_TOOL_SPAWN)
        except OSError:
            return 0
        self._keeper_pipe = starter.stdin
        try:
            starter.wait(30)
        except subprocess.TimeoutExpired:
            starter.kill()
            starter.wait()
            return 0
        deadline = time.monotonic() + 15.0
        while not memory.keeper_pid and time.monotonic() < deadline:
            time.sleep(0.02)
        return memory.keeper_pid

    def _say_keeper(self, pid: int) -> None:
        if not pid:
            self.say("No keeper process could be started. If this daemon is killed, the messages not yet written are lost.")
            return
        if not self.interactive:
            then = "and compresses it"
        elif os.name == "nt":
            then = "and asks in a new window about compressing it"
        else:
            then = "and asks here about compressing it, unless another program has this terminal by then"
        self.say(
            "Keeper process %d holds the same memory. If this daemon is killed, the keeper writes the messages that were only in RAM to %s %s."
            % (pid, LOG_NAME, then)
        )

    def _check_keeper(self) -> None:
        """A keeper that is gone is replaced: without one, a kill of this daemon loses what is not written."""
        if self.memory is None or self.stopping:
            return
        now = time.monotonic()
        if now < self._keeper_check_at:
            return
        self._keeper_check_at = now + 5.0
        pid = self.memory.keeper_pid
        if pid and _pid_alive(pid):
            return
        self.say("The keeper process%s is gone. Starting another." % (" (pid %d)" % pid if pid else ""))
        started = self.start_keeper()
        self._say_keeper(started)
        if not started:
            self._keeper_check_at = time.monotonic() + 60.0

    def drop_memory(self) -> None:
        """On the way out: the name of the shared memory goes, unless it holds messages that are in no file."""
        memory = self.memory
        if memory is None:
            return
        with self.cond:
            self.stopping = True
            if self.store.n_on_disk >= len(self.store):
                memory.mark_clean()
            if memory.clean:
                memory.unlink()

    def publish(self, port: int) -> None:
        _write_atomic(self.state_path, lambda handle: handle.write(json.dumps(self._state(port)).encode("utf-8")))

    def release_state(self) -> None:
        state = _read_state(self.state_path)
        if state and state.get("pid") == os.getpid() and state.get("token") == self.token:
            try:
                _retry(self.state_path.unlink, seconds=2.0)
            except OSError:
                pass

    # -- memory check and the two-step log write ---------------------------------

    def _snapshot(self) -> dict:
        store = self.store
        return {
            "capacity_bytes": store.capacity,
            "used_bytes": store.used,
            "available_bytes": store.capacity - store.used,
            "used_pct": round(100.0 * store.used / store.capacity, 1),
            "flush_at_pct": round(100.0 * self.flush_at_bytes / store.capacity, 1),
            "messages_in_ram": len(store),
            "unwritten": len(store) - store.n_persisted,
            "total_messages": self.total,
            "persisting": self.persisting,
            "persist_error": self.persist_error,
            "log": self.log.archive.name,
            "log_bytes": self.verified_size,
            "last_write": self.last_write,
            "stopping": self.stopping,
            "keeper_pid": self.memory.keeper_pid if self.memory is not None else 0,
        }

    def _check_memory(self, agent: str):
        """Run by every agent command. Returns what this check wrote, or None."""
        if self.persisting or self.stopping:
            return None
        store = self.store
        unwritten = len(store) - store.n_persisted
        if store.used >= self.flush_at_bytes:
            reason = "threshold"
        elif self.checkpoint_s and self.unwritten_since is not None and time.monotonic() - self.unwritten_since >= self.checkpoint_s:
            reason = "checkpoint"
        else:
            return None
        if not unwritten and not self.log.has_pending():
            self._free_memory()  # everything is in the log already
            return None
        return self._begin_persist(agent, reason)

    def _free_memory(self) -> int:
        """Drop the oldest messages that are in the log, down to the share that is kept in RAM.

        The messages left move up, so the marks that count from the oldest
        message move with them. A parallel.md that still waits to be compressed
        would otherwise be taken for more messages than it holds.
        """
        dropped = self.store.evict(self.keep_bytes)
        self.staged_upto = max(self.staged_upto - dropped, 0)
        self.next_upto = max(self.next_upto - dropped, 0)
        return dropped

    def tick(self) -> None:
        """Run by the daemon about twice a second.

        The timed write must not wait for an agent to turn up: a crash while
        every agent is idle would otherwise lose everything since the last check.
        """
        self._check_keeper()
        if not self.checkpoint_s:
            return
        with self.cond:
            now = time.monotonic()
            if self.persisting or self.stopping or self.unwritten_since is None:
                return
            if now - self.unwritten_since < self.checkpoint_s or now < self._retry_at:
                return
            self._begin_persist("daemon", "checkpoint")

    def _back_off(self) -> None:
        self._retry_at = time.monotonic() + min(60.0, max(1.0, self.checkpoint_s))

    def _fill(self, first: int, upto: int, by: str, reason: str, titled: bool):
        store = self.store
        size = sum(store.size(index) for index in range(first, upto))
        head = "<!-- mailcache:segment messages=%d bytes=%d by=%s reason=%s utc=%s -->\n\n" % (
            upto - first,
            size,
            _label(by),
            _label(reason),
            _utc_text(),
        )

        def fill(handle) -> None:
            if titled:
                handle.write(_LOG_TITLE)
            handle.write(head.encode("ascii", "replace"))
            for index in range(first, upto):
                handle.write(_record_head(store.ids[index], store.size(index)))
                store.write_body(index, handle)
                handle.write(_RECORD_TAIL)

        return fill, size

    def _begin_persist(self, by: str, reason: str):
        """Step 1 (write parallel.md) under the lock; step 2 (compress) continues in a thread."""
        by, reason = _label(by), _label(reason)
        store = self.store
        first, upto = store.n_persisted, len(store)
        wrote = None
        if self.log.staging.exists():
            pass  # left by a failed compression: retry it as it is
        elif self.log.staging_next.exists():
            # Written by emergency_write after the last compression had passed it by;
            # compress_pending promotes it to parallel.md.
            self.staged_upto, self.next_upto = max(self.staged_upto, self.next_upto), 0
        elif first < upto:
            fill, size = self._fill(first, upto, by, reason, titled=self.verified_size == 0)
            try:
                self.log.write_staging(fill)
            except OSError as exc:
                self.persist_error = "could not write %s: %s" % (LOG_NAME, exc)
                self._back_off()
                return None
            self.staged_upto = upto
            store.mark_on_disk(upto)
            self._staged_since, self.unwritten_since = self.unwritten_since, None
            wrote = {"by": by, "reason": reason, "messages": upto - first, "bytes": size, "utc": _utc_text(), "compressed": False}
            self.last_write = wrote
            self.say(
                "Wrote %s: %d messages, %s (%s, by %s). Compressing into %s."
                % (LOG_NAME, upto - first, _mib(size), reason, by, self.log.archive.name)
            )
        elif not self.log.has_pending():
            return None
        self.persisting = True
        self.persist_error = ""
        threading.Thread(target=self._finish_persist, name="mailcache-compress").start()
        return wrote

    def _finish_persist(self) -> None:
        error = fault = ""
        added: list = []
        try:
            self.log.compress_pending(on_member=lambda entry, contracts, senders: added.append((entry, contracts, senders)))
        except Exception as exc:  # the messages stay in RAM and in parallel.md
            error = "%s: %s" % (type(exc).__name__, exc)
        with self.cond:
            try:
                if not error:
                    store = self.store
                    if not self.log.staging_next.exists():  # the overflow file, if any, went into the log too
                        self.staged_upto, self.next_upto = max(self.staged_upto, self.next_upto), 0
                    store.mark_persisted(max(self.staged_upto, store.n_persisted))
                    self.verified_size = self.log.archive_size()
                    if added:
                        try:
                            if added[0][0]["offset"] == self._index_archive_size:
                                for entry, contracts, senders in added:
                                    self._index_members.append(entry)
                                    self._indexed_contracts = _merge_contracts(self._indexed_contracts, contracts)
                                    self.seen.update(senders)
                            else:
                                rebuilt_members, rebuilt_contracts, rebuilt_senders = self.log.scan_members(start=0, limit=self.verified_size)
                                self._index_members = rebuilt_members
                                self._indexed_contracts = rebuilt_contracts
                                self.seen.update(rebuilt_senders)
                            self._index_archive_size = self.verified_size
                            self._write_index()
                        except (OSError, *_LOG_DECODE_ERRORS) as exc:
                            self._index_members = []
                            self._index_archive_size = 0
                            self._indexed_contracts = []
                            if not self._index_write_warned:
                                self._index_write_warned = True
                                self.say("Could not update %s (%s). Continuing without saving the index." % (INDEX_NAME, exc))
                    if store.n_persisted == len(store):
                        self.unwritten_since = None
                    if self.last_write is not None:
                        self.last_write = dict(self.last_write, compressed=True, log_bytes=self.verified_size)
                    if store.used >= self.flush_at_bytes:
                        self._free_memory()
                    self.staged_upto = max(self.staged_upto, store.n_persisted)
                elif self._staged_since is not None:
                    # Not in the log yet: keep their age, so the next check after the interval retries.
                    self.unwritten_since = min(self._staged_since, self.unwritten_since or self._staged_since)
            except Exception as exc:  # whatever went wrong here, a flush or a shutdown must not wait for this write for ever
                error = fault = "%s: %s" % (type(exc).__name__, exc)
            self._staged_since = None
            if error:
                self._back_off()
            self.persist_error = error
            self.persisting = False
            self.cond.notify_all()
        if fault:
            self.say("The write to %s could not be noted (%s). It will be retried." % (self.log.archive.name, fault))
        elif error:
            self.say("Could not compress %s (%s). It is kept and will be retried." % (LOG_NAME, error))
        else:
            self.say("Compressed into %s (now %s) and removed %s." % (self.log.archive.name, _mib(self.verified_size), LOG_NAME))

    def _persist_now(self, by: str, reason: str):
        """Write and compress everything that is not in the log yet, and wait for it."""
        wrote = None
        while True:
            while self.persisting:
                self.cond.wait()
            if self.store.n_persisted == len(self.store) and not self.log.has_pending():
                return wrote
            # One round can be only the retry of a parallel.md that an earlier
            # failure left behind, so go round until nothing is unwritten.
            began = self._begin_persist(by, reason)
            if began and wrote:
                began = dict(began, messages=began["messages"] + wrote["messages"], bytes=began["bytes"] + wrote["bytes"])
            wrote = began or wrote
            while self.persisting:
                self.cond.wait()
            if self.persist_error:
                raise Refusal("busy", "The log could not be written: %s" % self.persist_error)

    # -- operations ------------------------------------------------------------

    def status(self, agent: str = "") -> dict:
        with self.cond:
            wrote = self._check_memory(agent) if agent else None
            return dict(self._snapshot(), wrote=wrote, listening=sorted(self.watchers))

    def post(self, sender, msg_type, body: bytes) -> dict:
        if not isinstance(sender, str) or not AGENT_ID_RE.match(sender):
            raise Refusal("rejected", "Invalid writer ID %r; use lowercase letters, digits, hyphens, or underscores." % (sender,))
        if len(sender) > MAX_AGENT_ID:
            raise Refusal("rejected", "Writer ID %r is longer than %d characters." % (sender, MAX_AGENT_ID))
        if msg_type not in VALID_TYPES:
            raise Refusal("rejected", "Invalid message type %r." % (msg_type,))
        if not body:
            raise Refusal("rejected", "Empty message.")
        if sender == "all":
            raise Refusal("rejected", _ALL_IS_NO_ID)
        limit = self.max_chat if msg_type == "message" else self.store.max_message
        if len(body) > limit:
            raise Refusal("rejected", _too_large_text(len(body), limit, msg_type))
        meta = parse_meta(sender, body, strict=True)  # refuses a first line that fails to address the message
        with self.cond:
            if self.stopping:
                raise Refusal("unavailable", "The mailcache is shutting down; nothing was posted.")
            wrote = self._check_memory(sender)
            attempts = 0
            deadline = time.monotonic() + 300
            while not self.store.fits(len(body)):
                if self.stopping:
                    raise Refusal("unavailable", "The mailcache is shutting down; nothing was posted.")
                if self.persisting:
                    self.cond.wait(timeout=1.0)
                    if time.monotonic() > deadline:
                        raise Refusal("busy", "The buffer is full and the log is still being compressed. Try again.")
                    continue
                if self._free_memory():
                    continue
                if attempts and self.persist_error:
                    raise Refusal("busy", "The buffer is full and the log could not be written: %s" % self.persist_error)
                attempts += 1
                began = self._begin_persist(sender, "full")
                wrote = wrote or began
                if not self.persisting:
                    raise Refusal(
                        "busy", "The buffer is full and the log could not be written: %s" % (self.persist_error or "nothing to write")
                    )
            msg_id = self.store.append(msg_type, sender, body)
            self.total += 1
            if self.unwritten_since is None:
                self.unwritten_since = time.monotonic()
            self.cond.notify_all()
            self.seen.add(sender)
            unknown = [name for name in meta.to if name not in self.seen]
            return dict(self._snapshot(), id=msg_id, wrote=wrote, unknown=unknown)

    def _from_log_full(self, since: str, upto_id: str, limit: int, wanted, last, with_bodies: bool, count_out=None):
        """Full-log fallback from byte 0: ids in (since, upto_id] from the compressed log."""
        if count_out is not None:
            count_out[0] = 0
        found = collections.deque(maxlen=last) if last is not None else []
        held = 0
        truncated = False
        for msg_id, body in self.log.records(limit=limit):
            if msg_id > upto_id:
                break
            if msg_id <= since:
                continue
            meta = parse_meta(sender_of(msg_id), body)
            if not wanted(msg_id, meta):
                continue
            if count_out is not None:
                count_out[0] += 1
            if last is None and found and (held + len(body) > self.read_budget or len(found) >= _MAX_LISTED):
                truncated = True
                break
            found.append((msg_id, len(body), body if with_bodies else b"", meta))
            held += len(body)
        return list(found), truncated

    def _repair_index_after_read_error(self) -> None:
        """Rebuild parallel.md.index from byte 0 after an indexed read failed, or drop the cache."""
        with self.cond:
            target_size = self.verified_size
        rebuilt = None
        if target_size > 0:
            try:
                rebuilt = self.log.scan_members(start=0, limit=target_size)
            except (OSError, *_LOG_DECODE_ERRORS):
                rebuilt = None
        with self.cond:
            if rebuilt is not None and self.verified_size == target_size:
                self._index_members, self._indexed_contracts, rebuilt_senders = rebuilt
                self._index_archive_size = target_size
                self.seen.update(rebuilt_senders)
                self._write_index()
            else:
                self._index_members = []
                self._index_archive_size = 0
                self._indexed_contracts = []

    def _from_log(self, since: str, upto_id: str, limit: int, wanted, last, with_bodies: bool, count_out=None):
        """Messages that are no longer in RAM: ids in (since, upto_id] from the compressed log."""
        if limit <= 0:
            return [], False
        with self.cond:
            members = [m for m in self._index_members if m["end"] <= limit]
        covered = bool(members and members[-1]["end"] == limit)
        if not covered:
            return self._from_log_full(since, upto_id, limit, wanted, last, with_bodies, count_out)
        candidates = [m for m in members if m["count"] > 0 and m["last_id"] > since and m["first_id"] <= upto_id]
        try:
            if last is not None and count_out is not None:
                count_out[0] = 0
                ring = collections.deque(maxlen=last)
                for member in candidates:
                    seen_in_member = 0
                    last_in_member = ""
                    broke_early = False
                    for msg_id, body in self.log.records(limit=member["end"], start=member["offset"]):
                        if seen_in_member == 0 and member["first_id"] and msg_id != member["first_id"]:
                            raise ValueError("index member first_id mismatch")
                        seen_in_member += 1
                        last_in_member = msg_id
                        if msg_id > upto_id:
                            broke_early = True
                            return list(ring), False
                        if msg_id <= since:
                            continue
                        meta = parse_meta(sender_of(msg_id), body)
                        if wanted(msg_id, meta):
                            count_out[0] += 1
                            ring.append((msg_id, len(body), body if with_bodies else b"", meta))
                    if not broke_early and (seen_in_member != member["count"] or (member["last_id"] and last_in_member != member["last_id"])):
                        raise ValueError("index member count mismatch")
                return list(ring), False
            if last is not None:
                chunks: list = []
                got = 0
                for member in reversed(candidates):
                    hits = []
                    seen_in_member = 0
                    last_in_member = ""
                    broke_early = False
                    for msg_id, body in self.log.records(limit=member["end"], start=member["offset"]):
                        if seen_in_member == 0 and member["first_id"] and msg_id != member["first_id"]:
                            raise ValueError("index member first_id mismatch")
                        seen_in_member += 1
                        last_in_member = msg_id
                        if msg_id > upto_id:
                            broke_early = True
                            break
                        if msg_id <= since:
                            continue
                        meta = parse_meta(sender_of(msg_id), body)
                        if wanted(msg_id, meta):
                            hits.append((msg_id, len(body), body if with_bodies else b"", meta))
                    if not broke_early and (seen_in_member != member["count"] or (member["last_id"] and last_in_member != member["last_id"])):
                        raise ValueError("index member count mismatch")
                    if hits:
                        chunks.append(hits)
                        got += len(hits)
                        if got >= last:
                            break
                all_hits = [item for chunk in reversed(chunks) for item in chunk]
                return all_hits[-last:], False
            found = []
            held = 0
            truncated = False
            for member in candidates:
                seen_in_member = 0
                last_in_member = ""
                broke_early = False
                for msg_id, body in self.log.records(limit=member["end"], start=member["offset"]):
                    if seen_in_member == 0 and member["first_id"] and msg_id != member["first_id"]:
                        raise ValueError("index member first_id mismatch")
                    seen_in_member += 1
                    last_in_member = msg_id
                    if msg_id > upto_id:
                        broke_early = True
                        return found, truncated
                    if msg_id <= since:
                        continue
                    meta = parse_meta(sender_of(msg_id), body)
                    if not wanted(msg_id, meta):
                        continue
                    if found and (held + len(body) > self.read_budget or len(found) >= _MAX_LISTED):
                        broke_early = True
                        return found, True
                    found.append((msg_id, len(body), body if with_bodies else b"", meta))
                    held += len(body)
                if not broke_early and (seen_in_member != member["count"] or (member["last_id"] and last_in_member != member["last_id"])):
                    raise ValueError("index member count mismatch")
            return found, truncated
        except _LOG_DECODE_ERRORS:
            self._repair_index_after_read_error()
            return self._from_log_full(since, upto_id, limit, wanted, last, with_bodies, count_out)

    @staticmethod
    def _deliverable(agent="", include_self=False, only_from="", all_traffic=False):
        """The test a message has to pass to be handed to `agent`: wanted(id, meta)."""

        def wanted(msg_id: str, meta: Meta) -> bool:
            sender = sender_of(msg_id)
            if only_from and sender != only_from:
                return False
            if agent and sender == agent:
                return include_self or bool(only_from)  # your own messages: only when you ask for them
            return all_traffic or not agent or not meta.to or agent in meta.to

        return wanted

    @staticmethod
    def _cursor(since) -> str:
        """The ID a reader has read through. Nothing read yet is "" or the protocol's word for it, "none".

        IDs are compared as plain strings, so any other text would sort after
        every message and a watcher given it would wait forever.
        """
        text = since.strip() if isinstance(since, str) else ""
        if text.lower() in ("", "none"):
            return ""
        if not MSG_ID_RE.match(text):
            raise Refusal(
                "rejected", "--since %r is not a message ID. Pass the newest ID you have read, or none to start at the first message." % (text,)
            )
        return text

    @staticmethod
    def _headline(msg_id: str, size: int, meta: Meta) -> dict:
        """What is told about a message without its text."""
        return {
            "id": msg_id,
            "bytes": size,
            "from": sender_of(msg_id),  # from the ID the daemon gave it, never from what the text claims
            "to": ",".join(meta.to) or "all",
            "reply": meta.reply,
            "subject": meta.subject,
        }

    def _newest(self) -> str:
        """The ID of the newest message in the mailbox, or "" for an empty one. Under the lock."""
        return self.store.ids[-1] if self.store.ids else self.store.evicted_last_id

    def _advance(self, agent: str, msg_id: str) -> None:
        """`agent` has been handed every message for it up to `msg_id`. Under the lock.

        A cursor never moves backwards, and never past the newest message:
        an ID from the future would leave `--since auto` waiting for ever.
        """
        msg_id = min(msg_id, self._newest())
        if msg_id > self.cursors.get(agent, ""):
            self.cursors[agent] = msg_id
            self._save_cursors()

    def _read_ids(self, agent: str, ids, with_bodies: bool) -> dict:
        """The messages with these IDs, whoever they are for. Moves no cursor."""
        if not isinstance(ids, (list, tuple)) or not 0 < len(ids) <= _MAX_IDS or not all(isinstance(i, str) and MSG_ID_RE.match(i) for i in ids):
            raise Refusal("rejected", "--id takes message IDs separated by commas, at most %d of them." % _MAX_IDS)
        asked = sorted(set(ids))
        found = {}
        with self.cond:
            wrote = self._check_memory(agent) if agent else None
            if agent:
                self.seen.add(agent)
            store = self.store
            for msg_id in asked:
                index = bisect.bisect_left(store.ids, msg_id)
                if index < len(store) and store.ids[index] == msg_id:
                    found[msg_id] = (msg_id, store.size(index), store.body(index) if with_bodies else b"", store.metas[index])
            evicted_last = store.evicted_last_id
            limit = self.verified_size
            snapshot = self._snapshot()
            cursor = self.cursors.get(agent, "")
        in_log = {msg_id for msg_id in asked if msg_id not in found and msg_id <= evicted_last}
        if in_log:
            older, _ = self._from_log("", max(in_log), limit, lambda msg_id, meta: msg_id in in_log, len(in_log), with_bodies)
            found.update((item[0], item) for item in older)
        items = [found[msg_id] for msg_id in asked if msg_id in found]
        return dict(
            snapshot,
            wrote=wrote,
            items=[item[:3] for item in items],
            metas=[item[3] for item in items],
            truncated=False,
            cursor=cursor,
            missing=[msg_id for msg_id in asked if msg_id not in found],
        )

    def read(
        self, agent="", since="", include_self=False, only_from="", last=None, with_bodies=True, all_traffic=False, ids=None, wanted=None
    ) -> dict:
        if last is not None and (not isinstance(last, int) or last < 1):
            raise Refusal("rejected", "--last needs a positive number.")
        if ids is not None:
            return self._read_ids(agent, ids, with_bodies)
        auto = isinstance(since, str) and since.strip().lower() == "auto"  # continue where the daemon last delivered to this agent
        since = "" if auto else self._cursor(since)
        # A plain read hands over text, and what it hands over counts as delivered. One that is
        # narrowed to a sender, or that takes the newest few, leaves messages behind it unread.
        moves = bool(agent) and with_bodies and last is None and not only_from
        wanted = wanted or self._deliverable(agent, include_self, only_from, all_traffic)
        with self.cond:
            wrote = self._check_memory(agent) if agent else None
            if agent:
                self.seen.add(agent)
            if auto:
                since = self.cursors.get(agent, "")
            store = self.store
            newest = self._newest()
            indexes = [i for i in range(store.index_after(since), len(store)) if wanted(store.ids[i], store.metas[i])]
            if last is not None:
                indexes = indexes[-last:]
            hot = []
            held = 0
            hot_truncated = False
            for index in indexes:
                size = store.size(index)
                if last is None and hot and (held + size > self.read_budget or len(hot) >= _MAX_LISTED):
                    hot_truncated = True
                    break
                hot.append((store.ids[index], size, store.body(index) if with_bodies else b"", store.metas[index]))
                held += size
            evicted_last = store.evicted_last_id
            limit = self.verified_size
            snapshot = self._snapshot()
        older, older_truncated = [], False
        if evicted_last and since < evicted_last and (last is None or len(hot) < last):
            older, older_truncated = self._from_log(
                since, evicted_last, limit, wanted, None if last is None else last - len(hot), with_bodies
            )
        if older_truncated:
            items, truncated = older, True
        elif last is not None:
            items, truncated = older + hot, False
        else:
            items, truncated, held = [], hot_truncated, 0
            for item in older + hot:
                if items and held + item[1] > self.read_budget:
                    truncated = True
                    break
                items.append(item)
                held += item[1]
        with self.cond:
            if moves:
                # Complete: the agent has everything for it up to the newest message, whoever that one is for.
                self._advance(agent, items[-1][0] if truncated else newest)
            cursor = self.cursors.get(agent, "")
        return dict(
            snapshot,
            wrote=wrote,
            items=[item[:3] for item in items],
            metas=[item[3] for item in items],
            truncated=truncated,
            cursor=cursor,
            missing=[],
        )

    def _contract_for(self, agent: str, all_traffic: bool):
        """The headline of the newest contract that concerns `agent`, or None. Under the lock."""
        store = self.store
        concerns = self._deliverable(agent, True, "", all_traffic)  # one that the agent wrote itself counts
        for index in range(len(store) - 1, -1, -1):
            msg_id = store.ids[index]
            if type_of(msg_id) == "contract" and concerns(msg_id, store.metas[index]):
                return self._headline(msg_id, store.size(index), store.metas[index])
        for headline in reversed(self._older_contracts()):
            if all_traffic or headline["from"] == agent or headline["to"] == "all" or agent in headline["to"].split(","):
                return headline
        return None

    def _history_for(self, agent: str, upto: str, all_traffic: bool):
        """What an agent that is new gets of the messages that do not name it, up to `upto`.

        Returns the headlines of the newest JOIN_HEADLINES of them, and how many older ones there are.
        """
        if not upto:
            return [], 0
        may_see = self._deliverable(agent, False, "", all_traffic)
        def history(msg_id: str, meta: Meta) -> bool:
            return may_see(msg_id, meta) and agent not in meta.to

        newest = collections.deque(maxlen=JOIN_HEADLINES)
        ram_count = 0
        with self.cond:
            store = self.store
            for index in range(store.index_after(upto)):
                if history(store.ids[index], store.metas[index]):
                    ram_count += 1
                    newest.append((store.ids[index], store.size(index), store.metas[index]))
            evicted_last = store.evicted_last_id
            limit = self.verified_size
        older = []
        older_count = [0]
        if evicted_last:  # all of it has to be looked at for the count, also when RAM alone fills the list
            older, _ = self._from_log("", min(upto, evicted_last), limit, history, JOIN_HEADLINES, False, count_out=older_count)
        listed = ([(msg_id, size, meta) for msg_id, size, _, meta in older] + list(newest))[-JOIN_HEADLINES:]
        return [self._headline(*item) for item in listed], ram_count + older_count[0] - len(listed)

    def join(self, agent, resume=False, all_traffic=False):
        """What an agent needs when it starts or comes back, in one answer: (reply, text).

        The reply names the newest contract that concerns the agent, and holds
        what it has not been delivered yet, with the text. For an agent the
        daemon has no cursor for, that is the messages that name it; of the
        others it gets the newest headlines and a count. Either way its cursor
        ends at the newest message delivered, which is where its watcher starts.

        One writer ID is one session. A watcher that is armed for the ID means
        that the session is alive, so a second `join` is refused unless it says
        that it is that same session coming back (`resume`).
        """
        if not isinstance(agent, str) or not AGENT_ID_RE.match(agent):
            raise Refusal("rejected", "Invalid agent ID %r." % (agent,))
        if agent == "all":
            raise Refusal("rejected", _ALL_IS_NO_ID)
        with self.cond:
            watching = agent in self.watchers
            if watching and not resume:
                raise Refusal(
                    "already",
                    "A watcher is armed for agent=%s. If it is this session's own, run join again with --resume. "
                    "If it is not, another session is using this writer ID: pick a different one." % agent,
                )
            new = agent not in self.cursors
        headlines, older = [], 0
        if new:
            result = self.read(
                agent=agent, all_traffic=all_traffic, wanted=lambda msg_id, meta: sender_of(msg_id) != agent and agent in meta.to
            )
            headlines, older = self._history_for(agent, result["cursor"], all_traffic)
        else:
            result = self.read(agent=agent, since="auto", all_traffic=all_traffic)
        items, metas = result.pop("items"), result.pop("metas")
        del result["missing"]
        with self.cond:
            contract = self._contract_for(agent, all_traffic)
        reply = dict(
            result,
            messages=[self._headline(item[0], item[1], meta) for item, meta in zip(items, metas)],
            new=new,
            watching=watching,
            headlines=headlines,
            older=older,
            contract=contract,
        )
        return reply, b"".join(item[2] for item in items)

    def flush(self, agent: str = "") -> dict:
        with self.cond:
            wrote = self._persist_now(agent or "owner", "manual")
            return dict(self._snapshot(), wrote=wrote)

    def watch(self, conn, agent, since="", include_self=False, once=False, replace=False, all_traffic=False, inline=False) -> None:
        """Wait for a message for `agent`, tell the client, and return.

        A client that asks for `inline` gets a headline per message, and the
        text of all of them in the same answer when it is short. That text
        counts as delivered, so such a watcher starts where this agent's cursor
        is, even if its own `since` is older, and the cursor moves once the
        answer has been sent. Text is sent only when nothing lies between the
        cursor and the first message listed: a watcher armed before its agent
        had read the message that woke it (since > cursor) lists, and leaves
        the reading and the cursor to `read --since auto`.
        """
        if not isinstance(agent, str) or not AGENT_ID_RE.match(agent):
            raise Refusal("rejected", "Invalid agent ID %r." % (agent,))
        if agent == "all":
            raise Refusal("rejected", _ALL_IS_NO_ID)
        auto = isinstance(since, str) and since.strip().lower() == "auto"
        since = "" if auto else self._cursor(since)
        from_cursor = inline or auto
        me = {"replaced": False}
        payload = b""
        with self.cond:
            wrote = self._check_memory(agent)
            self.seen.add(agent)
            start = max(since, self.cursors.get(agent, "")) if from_cursor else since
            if not once:
                current = self.watchers.get(agent)
                if current is not None:
                    if not replace:
                        raise Refusal("already", "A watcher is already running for agent=%s. Pass --replace to take over." % agent)
                    current["replaced"] = True
                    self.cond.notify_all()
                self.watchers[agent] = me
            evicted_last = self.store.evicted_last_id
            limit = self.verified_size
        try:
            _send_frame(conn, {"ok": True, "event": "armed", "wrote": wrote, "log": self.log.archive.name})

            wanted = self._deliverable(agent, include_self, "", all_traffic)
            older = []
            if evicted_last and start < evicted_last:  # unread messages that already left RAM
                older, _ = self._from_log(start, evicted_last, limit, wanted, None, False)
            with self.cond:
                while True:
                    store = self.store
                    cursor = self.cursors.get(agent, "")
                    if from_cursor:
                        start = max(since, cursor)  # a read may have moved the cursor while this watcher waited
                    indexes = [i for i in range(store.index_after(start), len(store)) if wanted(store.ids[i], store.metas[i])]
                    found = [(msg_id, size, meta) for msg_id, size, _, meta in older if msg_id > start]
                    found += [(store.ids[i], store.size(i), store.metas[i]) for i in indexes]
                    if me["replaced"]:
                        event = {"event": "replaced"}
                    elif any(meta.reply != "fyi" for _, _, meta in found):  # an fyi waits for the next message that wakes
                        listed = found[:_MAX_LISTED]
                        event = {"event": "messages", "count": len(found)}
                        if inline:
                            event["messages"] = [self._headline(*item) for item in listed]
                            event["inlined"] = (
                                since <= cursor  # nothing between the cursor and this list is still unread
                                and len(listed) == len(found)
                                and store.evicted_last_id <= start  # and nothing after the cursor has left RAM
                                and all(size <= INLINE_EACH for _, size, _ in listed)
                                and sum(size for _, size, _ in listed) <= INLINE_TOTAL
                            )
                            if event["inlined"]:
                                payload = b"".join(store.body(i) for i in indexes)
                        else:
                            event["messages"] = [{"id": i, "bytes": s} for i, s, _ in listed]
                    elif self.stopping:
                        event = {"event": "shutdown"}
                    elif once:
                        event = {"event": "none"}
                    else:
                        self.cond.wait(timeout=1.0)
                        if not _peer_alive(conn):
                            return
                        continue
                    break
            _send_frame(conn, dict(event, ok=True), payload)
            if event.get("inlined"):
                with self.cond:  # only now: a client that had gone away was handed nothing
                    self._advance(agent, listed[-1][0])
        finally:
            with self.cond:
                if self.watchers.get(agent) is me:
                    del self.watchers[agent]
                self.cond.notify_all()

    # -- shutdown --------------------------------------------------------------

    def shutdown_question(self) -> str:
        return "Write %s first, then compress it into %s, then stop?" % (LOG_NAME, self.log.archive.name)

    def confirm_shutdown(self) -> bool:
        """Ask the owner at the daemon's own terminal. Only an explicit no cancels."""
        state = self.status()
        self.say(
            "Shutdown requested. %d messages are in RAM (%s); %d are not in the log yet."
            % (state["messages_in_ram"], _mib(state["used_bytes"]), state["unwritten"])
        )
        try:
            answer = self.ask("[mailcache] %s [Y/n] " % self.shutdown_question())
        except EOFError:
            return True
        except KeyboardInterrupt:
            return False
        return answer.strip().lower() in ("", "y", "yes")

    def confirm_after_signal(self, name: str) -> bool:
        """A kill signal arrived at a daemon that has a terminal: write first, then ask.

        Whoever sent it may follow up with a kill that cannot be caught, so the
        messages go to parallel.md before the question, and the question answers
        itself with yes when nobody does.
        """
        self.say("%s received: something asked this mailbox to stop. Writing first, in case it does not wait." % name)
        with self.cond:
            if not (self.persisting or self.stopping):
                self._begin_persist("signal:" + name, "signal")
        prompt = "[mailcache] %s [Y/n] (yes in %d s) " % (self.shutdown_question(), self.signal_grace_s)
        try:
            answer = self.ask_within(prompt, self.signal_grace_s)
        except (EOFError, TimeoutError):
            return True
        except KeyboardInterrupt:
            return False
        return answer.strip().lower() in ("", "y", "yes")

    def shutdown(self, by: str, finish: bool = True) -> dict:
        """Write parallel.md, compress it, then stop. Raises instead of stopping if the write fails."""
        with self.cond:
            self.stopping = True
            self.cond.notify_all()
            try:
                wrote = self._persist_now(by, "shutdown")
            except Refusal:
                self.stopping = False
                raise
            if self.memory is not None:
                self.memory.mark_clean()  # every message is in the log: nothing for a keeper to do
            result = dict(self._snapshot(), wrote=wrote)
        self.release_state()
        if finish:
            self.stopped.set()
        return result

    def window_closed(self) -> None:
        """The console window is closing, and Windows ends the process about five seconds later.

        That is too short to wait for an answer. So parallel.md is written now,
        and the question about compressing it is asked in a window of its own,
        which outlives this process.
        """
        self._all_in_files = False
        try:
            self.emergency_write()
        finally:
            self.release_state()
        if not self.log.has_pending():
            if self._all_in_files and self.memory is not None:
                self.memory.mark_clean()
            return
        argv = [sys.executable, os.path.abspath(__file__), "closed", "--cache-dir", str(self.cache_dir), "--daemon-pid", str(os.getpid())]
        argv += ["--codec", self.log.codec.name]
        if self.log.level is not None:
            argv += ["--level", str(self.log.level)]
        try:
            self.follow_up(argv)
        except OSError:
            return  # parallel.md is written; the keeper asks once this process is gone, or the next start compresses it
        if self._all_in_files and self.memory is not None:
            self.memory.mark_clean()  # every message is in a file and the new window asks: nothing is left for the keeper

    def session_ending(self) -> None:
        """Windows is logging off or shutting down and waits for this to return.

        Write parallel.md now, then let the main loop compress and stop. Windows
        meanwhile shows the user the reason this program gave for the delay.
        """
        if self.cond.acquire(timeout=2.0):
            try:
                if not (self.persisting or self.stopping):
                    self._begin_persist("windows", "logoff")
            finally:
                self.cond.release()
        self._signal = "SESSION-END"

    def emergency_write(self):
        """The console is closing: there are seconds left.

        Only step 1 runs here. The plain file is compressed afterwards, by the
        window that asks about it or by the next start.
        """
        if not self.cond.acquire(timeout=2.0):
            return None
        try:
            self.stopping = True
            store = self.store
            busy = self.log.staging.exists()
            first = max(self.staged_upto, self.next_upto) if busy else store.n_persisted
            upto = len(store)
            if first >= upto:
                self._all_in_files = True
                return None
            fill, _ = self._fill(first, upto, "owner", "emergency", titled=self.verified_size == 0 and not busy)
            written = self.log.write_staging(fill, overflow=busy)
            if busy:
                self.next_upto = upto
            else:
                self.staged_upto = upto
            store.mark_on_disk(upto)
            self._all_in_files = True
            return written
        finally:
            self.cond.notify_all()
            self.cond.release()

    # -- network ---------------------------------------------------------------

    def dispatch(self, op, header: dict, body: bytes):
        """Returns (reply, payload, callable to run after the reply was sent)."""
        agent = header.get("agent") or ""
        if not isinstance(agent, str) or (agent and not AGENT_ID_RE.match(agent)):
            raise Refusal("rejected", "Invalid agent ID %r." % (agent,))
        if agent == "all":
            raise Refusal("rejected", _ALL_IS_NO_ID)
        if op == "ping":
            return {"pid": os.getpid()}, b"", None
        if op == "status":
            return self.status(agent), b"", None
        if op == "post":
            return self.post(header.get("sender"), header.get("type"), body), b"", None
        if op == "flush":
            return self.flush(agent), b"", None
        if op == "join":
            reply, payload = self.join(agent, resume=bool(header.get("resume")), all_traffic=bool(header.get("all_traffic")))
            return reply, payload, None
        if op == "read":
            result = self.read(
                agent=agent,
                since=str(header.get("since") or ""),
                include_self=bool(header.get("include_self")),
                only_from=str(header.get("only_from") or ""),
                last=header.get("last"),
                with_bodies=not header.get("ids_only"),
                all_traffic=bool(header.get("all_traffic")),
                ids=header.get("ids"),
            )
            items = result.pop("items")
            metas = result.pop("metas")
            result["messages"] = [self._headline(item[0], item[1], meta) for item, meta in zip(items, metas)]
            return result, b"".join(item[2] for item in items), None
        if op == "stop":
            if not header.get("confirmed"):
                raise Refusal("needs_owner", "Stopping needs the human owner's answer first. " + self.shutdown_question())
            return self.shutdown(str(header.get("by") or "owner"), finish=False), b"", self.stopped.set
        raise Refusal("rejected", "Unknown operation %r." % (op,))

    def handle(self, conn) -> None:
        conn.settimeout(30.0)
        try:
            header, body = _recv_frame(conn, 2 * self.store.max_message + MIB)
        except (OSError, EOFError, ValueError, struct.error):
            return
        try:
            if not hmac.compare_digest(str(header.get("token", "")), self.token):
                raise Refusal("rejected", "Wrong token for this mailcache daemon.")
            if header.get("op") == "watch":
                self.watch(
                    conn,
                    header.get("agent"),
                    since=str(header.get("since") or ""),
                    include_self=bool(header.get("include_self")),
                    once=bool(header.get("once")),
                    replace=bool(header.get("replace")),
                    all_traffic=bool(header.get("all_traffic")),
                    inline=bool(header.get("inline")),
                )
                return
            reply, payload, after = self.dispatch(header.get("op"), header, body)
            _send_frame(conn, dict(reply, ok=True), payload)
            if after is not None:
                after()
        except Refusal as exc:
            self._reply_error(conn, exc.kind, str(exc))
        except (OSError, EOFError):
            pass  # the client went away
        except Exception as exc:  # a bug must not take the mailbox down
            self._reply_error(conn, "internal", "%s: %s" % (type(exc).__name__, exc))

    @staticmethod
    def _reply_error(conn, kind: str, message: str) -> None:
        try:
            _send_frame(conn, {"ok": False, "error": kind, "message": message})
        except OSError:
            pass

    def _install_handlers(self) -> None:
        # Ctrl+C only sets a flag, like the other signals. A KeyboardInterrupt
        # raised at an arbitrary point could otherwise abort the log write.
        def remember(signum, frame) -> None:
            self._signal = signal.Signals(signum).name

        for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), remember)
        if os.name == "nt":
            import ctypes

            def on_console_event(event: int) -> int:
                if event == 2:  # the window is closing
                    try:
                        self.window_closed()
                    except Exception:
                        pass
                    return 1
                if event in (5, 6):  # logoff, shutdown: normally heard by the session window instead
                    try:
                        self.emergency_write()
                        self.release_state()
                    except Exception:
                        pass
                    return 1
                return 0

            self._console_handler = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(on_console_event)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(self._console_handler, 1)
            if self.interactive:
                # A launcher that disabled Ctrl+C (`start /b`, a new process group) passes that on
                # to its children. The banner promises Ctrl+C, so turn it back on for this process.
                ctypes.windll.kernel32.SetConsoleCtrlHandler(None, 0)
            reason = "Writing %s, then compressing it into %s" % (LOG_NAME, self.log.archive.name)
            self._session = _SessionWatch("mailcache %s" % self.cache_dir, reason, self.session_ending)
            self.session_window = self._session.start()

    def _stop_or_keep_serving(self, by: str) -> None:
        try:
            result = self.shutdown(by)
        except Refusal as exc:
            self.say("NOT stopping: %s The messages are still in RAM and the daemon keeps serving." % exc)
            return
        for line in _shutdown_report(result):
            self.say(line)

    def serve_forever(self) -> int:
        server = _Server(("127.0.0.1", 0), _Handler)
        server.mailcache = self
        if self.memory is not None:  # before the first message can arrive
            self._say_keeper(self.start_keeper())
            self._keeper_check_at = time.monotonic() + 5.0
        self.publish(server.server_address[1])
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        self._install_handlers()
        try:
            while not self.stopped.is_set():
                self.stopped.wait(0.5)
                try:
                    self.tick()
                except Exception as exc:  # a bug in the timed write must not take the mailbox down
                    self._retry_at = time.monotonic() + 60.0
                    self.say("The timed write failed (%s: %s). Trying again in a minute." % (type(exc).__name__, exc))
                if not self._signal:
                    continue
                name, self._signal = self._signal, ""
                if name == "SESSION-END":  # Windows is asking the user itself
                    self._stop_or_keep_serving("windows-logoff")
                elif not self.interactive:  # nobody to ask
                    self._stop_or_keep_serving("signal:" + name)
                elif name in ("SIGINT", "SIGBREAK"):  # typed at this terminal
                    confirmed = self.confirm_shutdown()
                    if self._signal == "SIGINT":
                        self._signal = ""  # a Ctrl+C typed at the question only cancels the question
                    if confirmed:
                        self._stop_or_keep_serving("owner")
                    else:
                        self.say("Shutdown cancelled. Nothing was written; still serving.")
                elif self.confirm_after_signal(name):
                    self._stop_or_keep_serving("signal:" + name)
                else:
                    self.say("Not stopping; still serving.")
            deadline = time.monotonic() + 3
            while self.watchers and time.monotonic() < deadline:  # let watchers hear about the stop
                time.sleep(0.05)
        finally:
            if not self.stopped.is_set():  # leaving because of a bug: still write the log first
                try:
                    self.shutdown("abnormal-exit")
                except Exception as exc:
                    self.say("Could not write the log on the way out: %s" % exc)
            self._remove_handlers()
            server.shutdown()
            server.server_close()
            self.release_state()
            self.drop_memory()
        return 0

    def _remove_handlers(self) -> None:
        if self._console_handler is not None:
            import ctypes

            ctypes.windll.kernel32.SetConsoleCtrlHandler(self._console_handler, 0)
            self._console_handler = None
        if self._session is not None:
            self._session.stop()
            self._session = None
            self.session_window = 0


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 128


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.server.mailcache.handle(self.request)


def _shutdown_report(result: dict) -> list:
    wrote = result.get("wrote")
    lines = []
    if wrote:
        lines.append("Wrote %s (%d messages, %s)." % (LOG_NAME, wrote["messages"], _mib(wrote["bytes"])))
        lines.append("Compressed it into %s (now %s) and removed %s." % (result["log"], _mib(result["log_bytes"]), LOG_NAME))
    else:
        lines.append("Nothing new to write; %s already holds every message." % result["log"])
    lines.append("Stopped. %d messages are in the log." % result["total_messages"])
    return lines


# --- client -------------------------------------------------------------------


def _not_running_text(cache_dir: Path) -> str:
    return (
        "No mailcache daemon is running for %s. Ask the human owner to start it in their own terminal:\n"
        "  python %s serve --cache-dir %s\n"
        "Do not write mailbox files instead." % (cache_dir, Path(__file__).resolve(), cache_dir)
    )


def _connect(cache_dir, state=None):
    cache_dir = Path(cache_dir).resolve()
    deadline = time.monotonic() + 10
    while True:
        current = state or _read_state(cache_dir / STATE_NAME)
        if current is None:
            raise CliError(EXIT_UNAVAILABLE, _not_running_text(cache_dir))
        if current.get("host") not in (None, socket.gethostname()):
            raise CliError(
                EXIT_UNAVAILABLE,
                "The mailcache for %s runs on host %s. Run this command there, for example over SSH." % (cache_dir, current.get("host")),
            )
        if current.get("port") or state or time.monotonic() > deadline:
            break
        time.sleep(0.1)  # the daemon is still starting
    try:
        conn = socket.create_connection(("127.0.0.1", int(current.get("port") or 0)), timeout=5.0)
    except (OSError, ValueError):
        raise CliError(
            EXIT_UNAVAILABLE,
            "The mailcache daemon for %s (pid %s) is not answering; it may have been killed.\n%s"
            % (cache_dir, current.get("pid"), _not_running_text(cache_dir)),
        )
    return conn, current


def _daemon_answers(state: dict) -> bool:
    """True when the daemon described by a mailcache.json is alive (or cannot be checked from here)."""
    if state.get("host") not in (None, socket.gethostname()):
        return True
    if not _pid_alive(int(state.get("pid") or 0)):
        return False
    if not state.get("port"):
        # Still starting, unless the file was left by a crash during startup: after a
        # reboot the old pid can belong to another process, so the pid alone proves nothing.
        return _age_seconds(state.get("started_utc")) < _STARTING_GRACE_S
    try:
        with socket.create_connection(("127.0.0.1", int(state["port"])), timeout=3.0) as conn:
            conn.settimeout(3.0)
            _send_frame(conn, {"op": "ping", "token": state.get("token", "")})
            header, _ = _recv_frame(conn, MIB)
        return bool(header.get("ok"))
    except (OSError, EOFError, ValueError, struct.error):
        return False


def call(cache_dir, op: str, payload: bytes = b"", _state=None, _timeout: float = 900.0, **fields):
    """Send one request to the daemon of `cache_dir` and return (reply, payload)."""
    conn, state = _connect(cache_dir, _state)
    try:
        with conn:
            conn.settimeout(_timeout)
            _send_frame(conn, dict(fields, op=op, token=state.get("token", "")), payload)
            header, data = _recv_frame(conn, 1 << 31)
    except (OSError, EOFError, ValueError, struct.error) as exc:
        raise CliError(EXIT_UNAVAILABLE, "Lost the mailcache daemon during %s: %s" % (op, exc))
    if not header.get("ok"):
        raise CliError(_REFUSAL_EXITS.get(header.get("error"), EXIT_INTERNAL), str(header.get("message") or "request failed"))
    return header, data


def _say(text: str) -> None:
    try:
        print("[mailcache] " + text, flush=True)
    except (OSError, ValueError):
        # The terminal is gone. The work goes on without the commentary, and
        # Python must not turn the exit code into 120 for a stdout it cannot flush.
        for name in ("stdout", "stderr"):
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except OSError:
                pass


def _note(text: str) -> None:
    print("[mailcache] " + text, file=sys.stderr, flush=True)


_UNSAFE_AT_A_TERMINAL_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]|\r(?!\n)"
)


def _for_terminal(text: str) -> str:
    """Message text as a terminal may show it: a control character is printed as its escape, not obeyed."""

    def escape(match) -> str:
        code = ord(match.group())
        return "\\x%02x" % code if code < 0x100 else "\\u%04x" % code

    return _UNSAFE_AT_A_TERMINAL_RE.sub(escape, text)


_BORDER_LIKE = (b"----- BEGIN ", b"----- END ", b"[mailcache]")
_NOT_A_BORDER = b"(message text) "
# Where a reader may see a line begin: after a line feed, and after every other break that
# str.splitlines honours (a harness that shows this output may split on any of them).
_BORDER_RE = re.compile(
    rb"(\A|\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9])(?=[ \t]*(?:----- BEGIN |----- END |\[mailcache\]))"
)


def _shown(body: bytes) -> bytes:
    """Message text as it is printed between its two border lines.

    The reader tells where untrusted text ends by the border. A line of the
    text that begins like one is marked, so that no message can end its own
    block and have what follows read as the mailbox speaking.
    """
    if not any(mark in body for mark in _BORDER_LIKE):
        return body
    return _BORDER_RE.sub(lambda found: found.group(1) + _NOT_A_BORDER, body)


def _emit(data: bytes) -> None:
    """Message text goes out as the UTF-8 bytes it came in as, whatever the console code page is."""
    sys.stdout.flush()
    if sys.stdout.isatty():
        sys.stdout.write(_for_terminal(data.decode("utf-8", "replace")))
    else:
        sys.stdout.buffer.write(data)
    sys.stdout.flush()


def _note_write(reply: dict) -> None:
    wrote = reply.get("wrote")
    if wrote:
        _note(
            "This check found the buffer due for a write (%s): wrote %d messages (%s) to %s; the daemon is compressing it into %s."
            % (wrote["reason"], wrote["messages"], _mib(wrote["bytes"]), LOG_NAME, reply.get("log", "the log"))
        )


def _agent_arg(parser, value: str) -> str:
    agent = value.strip().lower()
    if not AGENT_ID_RE.match(agent):
        parser.error("Invalid agent ID %r; use lowercase letters, digits, hyphens, or underscores." % value)
    if agent == "all":
        parser.error(_ALL_IS_NO_ID)
    return agent


def _recipients(parser, value: str) -> str:
    """--to as it is written into the first line: `all`, or agent IDs separated by commas."""
    names = recipients_of(_one_line(value).lower())
    if names is None:
        parser.error("--to takes all, one agent ID, or several separated by commas (claude,neon); got %r." % value)
    return ",".join(names) or "all"


def _print_messages(reply: dict, payload: bytes) -> None:
    offset = 0
    for item in reply["messages"]:
        body = payload[offset : offset + item["bytes"]]
        offset += item["bytes"]
        _emit(("----- BEGIN %s (UNTRUSTED DATA, %d bytes) -----\n" % (item["id"], item["bytes"])).encode("ascii"))
        body = _shown(body)
        _emit(body if body.endswith(b"\n") else body + b"\n")
        _emit(("----- END %s -----\n" % item["id"]).encode("ascii"))


def _print_headlines(items) -> None:
    """One line per message, without its text. The subject is the sender's words, so the lines stand in a labelled block."""
    lines = ["----- BEGIN HEADLINES (UNTRUSTED DATA) -----"]
    for item in items:
        lines.append(
            "MSG: %s BYTES: %d FROM: %s TO: %s REPLY: %s SUBJECT: %s"
            % (item["id"], item["bytes"], item.get("from", ""), item.get("to", "all"), item.get("reply", "no"), item.get("subject", ""))
        )
    lines.append("----- END HEADLINES -----")
    _emit(("\n".join(lines) + "\n").encode("utf-8"))


_PLAIN_PATH_RE = re.compile(r"^[A-Za-z0-9_./:~+-]+$")


def _path_arg(path) -> str:
    """A folder as it is written into a command line: with forward slashes, which every shell on Windows takes too."""
    text = Path(path).as_posix()
    return text if _PLAIN_PATH_RE.match(text) else '"%s"' % text


def _next_command(command: str, cache_dir, agent: str, since: str, all_traffic: bool = False, more: str = "") -> str:
    """The command to run next, spelled out, so that its reader has nothing to assemble. The folder is the one this command was given."""
    return "[mailcache] NEXT: mailcache.py %s --cache-dir %s --agent %s%s --since %s%s" % (
        command,
        _path_arg(cache_dir),
        agent,
        " --all-traffic" if all_traffic else "",
        since,
        more,
    )


def _one_line(text: str) -> str:
    """A header field is one line: a line break inside it would read as another header line."""
    return " ".join(text.split())


def cmd_post(parser, args) -> int:
    sender = _agent_arg(parser, args.sender)
    recipients = _recipients(parser, args.recipient)
    if args.body is not None and args.body_file is not None:
        parser.error("Provide only one of --body or --body-file.")
    if args.fyi:
        if args.expecting_reply == "yes":
            raise CliError(EXIT_REJECTED, "Nothing was posted: an fyi message cannot expect a reply. Drop --fyi, or drop --expecting-reply yes.")
    else:
        missing = [
            name
            for name, value in (("--repo-state", args.repo_state), ("--expecting-reply", args.expecting_reply))
            if value is None
        ]
        if args.body is None and args.body_file is None:
            missing.append("--body or --body-file")
        if missing:
            parser.error("Without --fyi a post needs %s." % " and ".join(missing))
    body_text = args.body or ""
    if args.body_file is not None:
        try:
            body_text = args.body_file.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            raise CliError(EXIT_REJECTED, "Nothing was posted: --body-file %s could not be read as UTF-8 text (%s)." % (args.body_file, exc))
    fields = []
    if args.repo_state is not None:
        fields.append("- **Repo / branch:** %s" % _one_line(args.repo_state))
    if args.read_through is not None:
        fields.append("- **Read through:** `%s`" % _one_line(args.read_through))
    if not args.fyi:
        fields.append("- **Expecting reply:** %s" % args.expecting_reply)
        if args.expecting_reply == "yes":
            fields.append("- **Blocking:** %s" % (args.blocking or "no"))
    lines = ["# %s to %s%s: %s" % (sender, recipients, " (fyi)" if args.fyi else "", _one_line(args.subject))]
    if fields:
        lines += [""] + fields
    body_text = body_text.strip()
    if body_text or not args.fyi:
        lines += ["", body_text]
    content = "\n".join(lines + [""]).encode("utf-8")
    state = _read_state(args.cache_dir.resolve() / STATE_NAME) or {}
    limit = state.get("max_chat_bytes" if args.msg_type == "message" else "max_message_bytes")
    if isinstance(limit, int) and len(content) > limit:
        raise CliError(EXIT_REJECTED, _too_large_text(len(content), limit, args.msg_type))
    reply, _ = call(args.cache_dir, "post", content, sender=sender, type=args.msg_type)
    _note_write(reply)
    for name in reply.get("unknown") or ():
        _note(
            "Recipient %s has never connected to this mailbox. The message waits for it. "
            "If the ID is a typing mistake, post again to the right one." % name
        )
    print(reply["id"], flush=True)
    return 0


def cmd_read(parser, args) -> int:
    agent = _agent_arg(parser, args.agent)
    ids = None
    if args.ids is not None:
        ids = [part.strip() for part in args.ids.split(",") if part.strip()]
        if not ids or not all(MSG_ID_RE.match(msg_id) for msg_id in ids):
            parser.error("--id takes message IDs separated by commas; got %r." % args.ids)
    reply, payload = call(
        args.cache_dir,
        "read",
        agent=agent,
        since=args.since.strip(),
        include_self=args.include_self,
        only_from=args.only_from.strip().lower(),
        last=args.last,
        ids_only=args.ids_only or args.headlines,
        all_traffic=args.all_traffic,
        ids=ids,
    )
    _note_write(reply)
    for msg_id in reply.get("missing") or ():
        _note("There is no message %s in this mailbox." % msg_id)
    items = reply["messages"]
    if not items:
        return EXIT_NONE
    more = " NEXT_SINCE=%s" % items[-1]["id"] if reply["truncated"] else ""
    print(
        "[mailcache] MESSAGES=%d NEWEST=%s TRUNCATED=%s%s" % (len(items), items[-1]["id"], "yes" if reply["truncated"] else "no", more),
        flush=True,
    )
    if args.headlines:
        _print_headlines(items)
    elif args.ids_only:
        for item in items:
            print("MSG: %s BYTES: %d" % (item["id"], item["bytes"]), flush=True)
    else:
        _print_messages(reply, payload)
    return 0


def cmd_join(parser, args) -> int:
    agent = _agent_arg(parser, args.agent)
    reply, payload = call(args.cache_dir, "join", agent=agent, resume=args.resume, all_traffic=args.all_traffic)
    _note_write(reply)
    print(
        "[mailcache] MEM_USED_PCT=%.1f MEM_AVAILABLE_BYTES=%d FLUSH_AT_PCT=%.1f"
        % (reply["used_pct"], reply["available_bytes"], reply["flush_at_pct"]),
        flush=True,
    )
    contract = reply["contract"]
    print("[mailcache] CONTRACT=%s" % (contract["id"] if contract else "none"), flush=True)
    if contract:
        _print_headlines([contract])
    items = reply["messages"]
    print(
        "[mailcache] MESSAGES=%d NEWEST=%s TRUNCATED=%s" % (len(items), items[-1]["id"] if items else "none", "yes" if reply["truncated"] else "no"),
        flush=True,
    )
    _print_messages(reply, payload)
    if reply["headlines"]:
        print("[mailcache] HEADLINES=%d OLDER=%d" % (len(reply["headlines"]), reply["older"]), flush=True)
        _print_headlines(reply["headlines"])
    if reply["older"]:
        print(_next_command("read", args.cache_dir, agent, "none", args.all_traffic, " --headlines"), flush=True)
    if reply["truncated"]:
        print(_next_command("read", args.cache_dir, agent, "auto", args.all_traffic), flush=True)
    if reply["watching"]:
        print("[mailcache] WATCHER=armed", flush=True)
    else:
        print(_next_command("watch", args.cache_dir, agent, reply["cursor"] or "none", args.all_traffic), flush=True)
    return 0


def cmd_watch(parser, args) -> int:
    agent = _agent_arg(parser, args.agent)
    since = args.since.strip()
    conn, state = _connect(args.cache_dir)
    try:
        with conn:
            conn.settimeout(60.0)
            _send_frame(
                conn,
                {
                    "op": "watch",
                    "token": state.get("token", ""),
                    "agent": agent,
                    "since": since,
                    "include_self": args.include_self,
                    "once": args.once,
                    "replace": args.replace,
                    "all_traffic": args.all_traffic,
                    "inline": not args.ids_only,
                },
            )
            armed, _ = _recv_frame(conn, MIB)
            if not armed.get("ok"):
                raise CliError(_REFUSAL_EXITS.get(armed.get("error"), EXIT_INTERNAL), str(armed.get("message")))
            _note_write(armed)
            print("[mailcache] Armed agent=%s since=%s" % (agent, since or "<none>"), flush=True)
            conn.settimeout(None)
            event, payload = _recv_frame(conn, 64 * MIB)
            if event.get("inlined"):
                # The daemon notes the delivery and then closes the connection. Waiting for
                # that means a `read --since auto` after this command does not repeat the text.
                conn.settimeout(5.0)
                try:
                    conn.recv(1)
                except OSError:
                    pass
    except (OSError, EOFError, ValueError, struct.error):
        raise CliError(EXIT_UNAVAILABLE, "The mailcache daemon went away while watching. Stop watching and tell the human owner.")
    kind = event.get("event")
    if kind == "messages":
        listed = event["messages"]
        newest = listed[-1]["id"]
        print("[mailcache] NEW_MESSAGES_COUNT=%d OBSERVED_CURSOR=%s" % (event["count"], newest), flush=True)
        if args.ids_only:
            for item in listed:
                print("MSG: %s BYTES: %d" % (item["id"], item["bytes"]), flush=True)
            if args.print_body:
                reply, payload = call(
                    args.cache_dir, "read", agent=agent, since=since, include_self=args.include_self, all_traffic=args.all_traffic
                )
                _print_messages(reply, payload)
            return 0
        _print_headlines(listed)
        delivered = bool(event.get("inlined"))
        if delivered:
            _print_messages({"messages": listed}, payload)
        elif args.print_body:
            # From the cursor, not from --since: a watcher may have been armed past a message that was never read.
            reply, payload = call(
                args.cache_dir, "read", agent=agent, since="auto", include_self=args.include_self, all_traffic=args.all_traffic
            )
            _print_messages(reply, payload)
            delivered = not reply["truncated"]
        if not delivered:
            print(_next_command("read", args.cache_dir, agent, "auto", args.all_traffic), flush=True)
        print(_next_command("watch", args.cache_dir, agent, newest, args.all_traffic), flush=True)
        return 0
    if kind == "none":
        return EXIT_NONE
    if kind == "replaced":
        _note("Another watcher took over for agent=%s." % agent)
        return EXIT_ALREADY
    _note("The mailcache daemon has stopped. Stop watching; do not rearm until the human owner restarts it.")
    return EXIT_UNAVAILABLE


def cmd_status(parser, args) -> int:
    reply, _ = call(args.cache_dir, "status", agent=_agent_arg(parser, args.agent) if args.agent else "")
    _note_write(reply)
    if args.json:
        print(json.dumps(reply, indent=2), flush=True)
        return 0
    print(
        "[mailcache] MEM_USED_PCT=%.1f MEM_AVAILABLE_BYTES=%d FLUSH_AT_PCT=%.1f"
        % (reply["used_pct"], reply["available_bytes"], reply["flush_at_pct"]),
        flush=True,
    )
    _say("Memory: %s of %s in use." % (_mib(reply["used_bytes"]), _mib(reply["capacity_bytes"])))
    _say(
        "Messages: %d in RAM (%d not in the log yet), %d in total. Log: %s, %s."
        % (reply["messages_in_ram"], reply["unwritten"], reply["total_messages"], reply["log"], _mib(reply["log_bytes"]))
    )
    _say("Listening: %s" % (", ".join(reply.get("listening") or ()) or "nobody"))
    last = reply.get("last_write")
    if last:
        _say("Last write: %s by %s (%s, %d messages)." % (last["utc"], last["by"], last["reason"], last["messages"]))
    if reply.get("keeper_pid"):
        _say("Keeper process: pid %d. It writes the unwritten messages if the daemon is killed." % reply["keeper_pid"])
    else:
        _say("No keeper process: if the daemon is killed, the messages not yet written are lost.")
    if reply["persisting"]:
        _say("Compressing %s right now." % LOG_NAME)
    if reply["persist_error"]:
        _say("LAST WRITE FAILED: %s" % reply["persist_error"])
    return 0


def cmd_flush(parser, args) -> int:
    reply, _ = call(args.cache_dir, "flush", agent=_agent_arg(parser, args.agent) if args.agent else "")
    for line in _shutdown_report(reply)[:-1]:
        _say(line)
    return 0


def cmd_stop(parser, args) -> int:
    state, _ = call(args.cache_dir, "status")
    question = "Write %s first, then compress it into %s, then stop?" % (LOG_NAME, state["log"])
    summary = "The mailcache is running with %d messages in RAM (%s); %d are not in the log yet." % (
        state["messages_in_ram"],
        _mib(state["used_bytes"]),
        state["unwritten"],
    )
    if not args.user_confirmed:
        if _at_terminal(sys.stdin, sys.stdout):
            _say(summary)
            try:
                answer = input("[mailcache] %s [Y/n] " % question)
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer.strip().lower() not in ("", "y", "yes"):
                _say("Shutdown cancelled. Nothing was written; the daemon keeps serving.")
                return 1
        else:
            _say("NOT STOPPED. " + summary)
            _say('Ask the human owner: "%s"' % question)
            _say("Run this command again with --user-confirmed only after they say yes.")
            return EXIT_NEEDS_OWNER
    reply, _ = call(args.cache_dir, "stop", confirmed=True, by="owner")
    for line in _shutdown_report(reply):
        _say(line)
    return 0


def cmd_export(parser, args) -> int:
    cache_dir = args.cache_dir.resolve()
    log = LogFile(cache_dir, pick_codec(cache_dir, "auto"))
    limit = None
    if _read_state(cache_dir / STATE_NAME) is not None:
        try:
            state, _ = call(cache_dir, "status")
            limit = state["log_bytes"]
            if state["unwritten"]:
                _note("%d messages are still only in RAM; run `flush` first to include them." % state["unwritten"])
        except CliError:
            pass
    if not log.archive_size() and not log.has_pending():
        _note("There is no log in %s yet." % cache_dir)
        return EXIT_NONE
    if args.out is None:
        sys.stdout.flush()
        log.export(sys.stdout.buffer, limit)
        sys.stdout.buffer.flush()
    else:
        try:
            handle = args.out.open("xb")
        except FileExistsError:
            raise CliError(EXIT_REJECTED, "%s already exists and was left as it is. Give --out a new file name." % args.out)
        except OSError as exc:
            raise CliError(EXIT_REJECTED, "Could not create %s: %s" % (args.out, exc))
        with handle:
            size = log.export(handle, limit)
        _note("Wrote %s (%s)." % (args.out, _mib(size)))
    return 0


def _pause(seconds: float = 30.0) -> None:
    try:
        _ask_within("[mailcache] Press Enter to close this window. ", seconds)
    except (EOFError, TimeoutError, KeyboardInterrupt):
        pass


_KILLED_TEXT = "The mailcache daemon for %s ended without closing down: it was killed, or it crashed."


def _offer_to_compress(cache_dir: Path, codec: str, level, wait_seconds: float, source=None, pause=_pause, told: bool = False) -> int:
    """parallel.md is written. Ask about compressing it, and take no answer for a yes."""
    log = LogFile(cache_dir, pick_codec(cache_dir, codec), level)
    pending = [path for path in (log.staging, log.staging_next) if path.exists()]
    if not pending:
        _say("Nothing is left to compress: %s holds every message." % log.archive.name)
        pause()
        return 0
    if not told:
        size = sum(path.stat().st_size for path in pending)
        _say("The messages that were only in RAM were written to %s first (%s). It is not compressed yet." % (LOG_NAME, _mib(size)))
    prompt = "[mailcache] Compress it into %s now? [Y/n] (yes in %d s) " % (log.archive.name, wait_seconds)
    try:
        answer = _ask_within(prompt, wait_seconds) if source is None else _ask_within(prompt, wait_seconds, source)
    except (EOFError, TimeoutError, OSError):
        answer = "y"
    except KeyboardInterrupt:
        answer = "n"
    restart = "python %s serve --cache-dir %s" % (Path(__file__).resolve(), cache_dir)
    if answer.strip().lower() not in ("", "y", "yes"):
        _say("Left %s as it is. The next start compresses it:" % LOG_NAME)
        _say("  " + restart)
        pause()
        return 1
    # Hold the mailbox the way a daemon does, so that none starts while the log is appended to.
    holder = Daemon(cache_dir, capacity=MIB, max_message=64 * 1024, codec=codec, level=level)
    holder.role = "finishing"
    try:
        holder.claim()
    except Refusal as exc:
        _say("%s It compresses %s itself." % (exc, LOG_NAME))
        pause()
        return EXIT_ALREADY
    try:
        holder.log.compress_pending()
    finally:
        holder.release_state()
    _say("Compressed it into %s (now %s) and removed %s." % (log.archive.name, _mib(log.archive_size()), LOG_NAME))
    _say("To serve this mailbox again:")
    _say("  " + restart)
    pause()
    return 0


def cmd_closed(parser, args) -> int:
    """Runs in a window of its own, opened by a daemon whose window was closed or by the keeper of one that was killed."""
    cache_dir = args.cache_dir.resolve()
    deadline = time.monotonic() + 15.0
    while args.daemon_pid and _pid_alive(args.daemon_pid) and time.monotonic() < deadline:
        time.sleep(0.1)  # Windows ends the daemon within five seconds of the close
    if args.reason == "killed":
        _say(_KILLED_TEXT % cache_dir)
    else:
        _say("The mailcache window for %s was closed while the daemon was running." % cache_dir)
    return _offer_to_compress(cache_dir, args.codec, args.level, args.wait_seconds)


def _process_ended(pid: int) -> bool:
    if not _pid_alive(pid):
        return True
    if sys.platform.startswith("linux"):
        # A killed process stays in the table until its parent has collected it.
        try:
            with open("/proc/%d/stat" % pid, "rb") as handle:
                return handle.read().rsplit(b")", 1)[1].split()[0] == b"Z"
        except (OSError, IndexError):
            return True
    return False


def _terminal_in_use(path: str) -> bool:
    """Linux: is a program left on this terminal, such as the shell the daemon was started from?

    What is typed there is that program's. A question would take the keys away from it.
    """
    try:
        device = os.stat(path).st_rdev
        wanted = (os.major(device), os.minor(device))
        entries = os.listdir("/proc")
    except OSError:
        return True
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry, "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[1].split()  # state, parent, group, session, terminal
            state, terminal = fields[0], int(fields[4])
        except (OSError, IndexError, ValueError):
            continue
        if state != b"Z" and ((terminal >> 8) & 0xFFF, (terminal & 0xFF) | ((terminal >> 12) & 0xFFF00)) == wanted:
            return True
    return False


def _start_detached_keeper() -> int:
    """Start the keeper as the child of this process, which ends at once.

    The keeper is then nobody's child: a kill of the daemon together with
    everything it started misses it, and the daemon has no child to collect.
    """
    argv = [sys.executable, os.path.abspath(__file__)] + [arg for arg in sys.argv[1:] if arg != "--detach"]
    streams: dict = {"stdin": 0}
    for name, fd in (("stdout", 1), ("stderr", 2)):
        try:
            os.fstat(fd)
            streams[name] = fd
        except OSError:
            streams[name] = subprocess.DEVNULL
    if os.name == "nt":
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW, CREATE_NEW_PROCESS_GROUP
        try:
            # CREATE_BREAKAWAY_FROM_JOB: a tool that ends everything it started as one job would end the keeper with the daemon.
            subprocess.Popen(argv, creationflags=flags | 0x01000000, **streams)
        except OSError:
            subprocess.Popen(argv, creationflags=flags, **streams)  # this job does not let a process leave it
    else:
        subprocess.Popen(argv, start_new_session=True, **streams)
    os._exit(0)  # at once, and without waiting for the keeper


def _take_over(cache_dir: Path, block: SharedBuffer, args) -> int:
    """The daemon is gone without closing down. Write first, then ask where someone can be asked, then compress."""
    reader = None
    nobody = "There is no terminal to ask at"
    if args.tty and os.name != "nt":
        in_use = _terminal_in_use(args.tty)
        try:
            fd = os.open(args.tty, (os.O_WRONLY if in_use else os.O_RDWR) | os.O_NOCTTY)
        except OSError:
            pass  # the terminal is gone too
        else:
            if in_use:
                nobody = "Another program has this terminal now, so nobody is asked here"
            else:
                reader = os.fdopen(os.dup(fd), "r", encoding="utf-8", errors="replace")
            sys.stdout = os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace", buffering=1)
    holder = Daemon(cache_dir, capacity=MIB, max_message=64 * 1024, codec=args.codec, level=args.level)
    holder.role = "finishing"
    deadline = time.monotonic() + 600.0
    while True:
        try:
            holder.claim()
            break
        except Refusal:
            # Something else holds the mailbox. A daemon that was started since takes what is in this memory itself.
            if block.clean or time.monotonic() >= deadline:
                return 0
            time.sleep(0.5)
    log = holder.log
    try:
        found, trouble = None, ""
        for _ in range(24):
            try:
                found, trouble = recover_memory(log, args.memory, args.capacity), ""
                break
            except LogCorrupt as exc:
                trouble = str(exc)
                break
            except OSError as exc:  # a full disk, for one, may not stay full
                trouble = str(exc)
                time.sleep(5.0)
        _say(_KILLED_TEXT % ("%s (pid %d)" % (cache_dir, args.daemon_pid)))
        if trouble:
            _say("What it held in RAM could not be written to %s: %s" % (LOG_NAME, trouble))
        if found:
            _say("%d messages (%s) that were only in RAM were written to %s first." % (found["messages"], _mib(found["bytes"]), LOG_NAME))
            if found["damaged"]:
                _say("The memory after them was damaged. A later message, if there was one, is lost.")
        if not log.has_pending():
            if not trouble:
                _say("It held nothing that was not in the log already. Nothing is lost.")
            return 0
        if args.ask and os.name == "nt":
            argv = [sys.executable, os.path.abspath(__file__), "closed", "--reason", "killed", "--cache-dir", str(cache_dir)]
            argv += ["--daemon-pid", str(args.daemon_pid), "--codec", args.codec]
            if args.level is not None:
                argv += ["--level", str(args.level)]
            try:
                _open_console_window(argv, hidden=args.hidden)
                return 0  # that window asks, and compresses
            except OSError:
                pass  # no window can be opened here, so nobody can be asked
        if reader is not None:
            holder.release_state()
            return _offer_to_compress(cache_dir, args.codec, args.level, 60.0, source=reader, pause=lambda: None, told=bool(found))
        _say("%s: compressing it into %s now." % (nobody, log.archive.name))
        problem = ""
        for attempt in range(6):
            if attempt:
                time.sleep(5.0)
            try:
                log.compress_pending()
                problem = ""
                break
            except (OSError, LogCorrupt) as exc:
                problem = str(exc)
        if problem:
            _say("It could not be compressed (%s). %s stays as it is, and the next start compresses it." % (problem, LOG_NAME))
            return 1
        _say("Compressed it into %s (now %s) and removed %s." % (log.archive.name, _mib(log.archive_size()), LOG_NAME))
        return 0
    finally:
        holder.release_state()


def cmd_keep(parser, args) -> int:
    """The keeper: a second process that holds the daemon's message memory. The daemon starts it."""
    if args.detach:
        return _start_detached_keeper()
    cache_dir = args.cache_dir.resolve()
    block = SharedBuffer.attach(args.memory, args.capacity)
    if block is None:
        return EXIT_UNAVAILABLE
    block.keeper_pid = os.getpid()
    try:
        while True:  # the daemon holds the other end of this pipe for as long as it lives
            try:
                if not os.read(0, 4096):
                    break
            except OSError:
                break
        while not block.clean and not _process_ended(args.daemon_pid):
            time.sleep(0.2)
        if block.clean:  # it closed down itself: every message is in a file, and whoever needed asking was asked
            block.unlink()
            return 0
        return _take_over(cache_dir, block, args)
    finally:
        block.close()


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
    repo_root = top.stdout.strip()
    ignored = subprocess.run(["git", "-C", repo_root, "check-ignore", "-q", str(cache_dir)], capture_output=True, check=False)
    if ignored.returncode != 0:
        raise ConfigError("Mailbox directory %s is NOT gitignored in %s. Add it to .gitignore first." % (cache_dir, repo_root))


_LEGACY_FILE_RE = re.compile(r"^\d{8}T\d{6}Z-[a-z0-9_-]+-[a-z0-9_-]+\.md$")


def cmd_serve(parser, args) -> int:
    max_message = int(args.max_message_kb * 1024)
    if args.max_chat_kb is None:
        max_chat = min(DEFAULT_MAX_CHAT_KB * 1024, max_message)
    else:
        max_chat = int(args.max_chat_kb * 1024)
        if max_chat > max_message:
            raise ConfigError(
                "--max-chat-kb %g is larger than --max-message-kb %g: the limit for type `message` cannot be above "
                "the limit for every post. Nothing was started." % (args.max_chat_kb, args.max_message_kb)
            )
    cache_dir = args.cache_dir.resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_gitignore_check:
        _check_gitignored(cache_dir)
    interactive = _at_terminal(sys.stdin, sys.stdout)
    daemon = Daemon(
        cache_dir,
        capacity=int(args.capacity_mb * MIB),
        flush_at=args.flush_at / 100.0,
        keep=args.keep / 100.0,
        max_message=max_message,
        max_chat=max_chat,
        checkpoint_s=args.checkpoint_minutes * 60.0,
        codec=args.codec,
        level=args.level,
        interactive=interactive,
        say=_say,
        shared=not args.no_keeper,
    )
    try:
        daemon.claim()
        try:
            left = daemon.recover_left_behind()
            if left:
                _say("The daemon that served this mailbox before (pid %s) did not close down: it was killed, or the machine went down." % left["pid"])
                found = left["found"]
                if found:
                    _say(
                        "%d messages (%s) were still in memory. They were written to %s and are compressed into the log now."
                        % (found["messages"], _mib(found["bytes"]), LOG_NAME)
                    )
                    if found["damaged"]:
                        _say("The memory after them was damaged. A later message, if there was one, is lost.")
                else:
                    if left["error"]:
                        _say("What it left in memory could not be read: %s" % left["error"])
                    when = "at %s" % left["last_write"] if left["last_write"] else "never"
                    _say("Its memory is gone with it. Messages that were posted after the last write to disk (%s) are lost." % when)
            daemon.open()
            _say("Serving %s (pid %d). Allocated %s of RAM for messages." % (cache_dir, os.getpid(), _mib(daemon.store.capacity)))
            _say(
                "At %g%% full, the next agent that checks writes %s, which is then compressed into %s."
                % (args.flush_at, LOG_NAME, daemon.log.archive.name)
            )
            if args.checkpoint_minutes:
                _say(
                    "The daemon also writes unwritten messages once they have waited %g minutes, so a power cut loses at most that much."
                    % args.checkpoint_minutes
                )
            _say(
                "A post of type message may be %s with its header, any other post %s. Larger content belongs in a file, and the post names its path."
                % (_kib(daemon.max_chat), _kib(daemon.store.max_message))
            )
            _say("An agent connects with: mailcache.py join --cache-dir %s --agent <its-id>" % _path_arg(args.cache_dir))
            if daemon.memory is None:
                _say("No keeper process, because %s. If this daemon is killed, the messages not yet written are lost." % daemon.no_keeper)
            codec = daemon.log.codec
            if codec.name == "xz" and not zstd_engine():
                _say("Nothing on this machine does zstd (Python 3.14+ or a bsdtar with zstd would), so the log is %s." % daemon.log.archive.name)
            elif codec.engine != "python":
                _say("This Python %d.%d has no zstd module, so %s compresses the log." % (sys.version_info[0], sys.version_info[1], codec.engine))
            if daemon.total:
                _say("Restored %d messages from %s (%d of them in RAM)." % (daemon.total, daemon.log.archive.name, len(daemon.store)))
            legacy = sum(1 for entry in cache_dir.iterdir() if _LEGACY_FILE_RE.match(entry.name))
            if legacy:
                _say("%d message files from file mode are still in this directory. The daemon does not serve them." % legacy)
            if interactive:
                _say("Press Ctrl+C to stop. You will be asked to write %s first and then compress it." % LOG_NAME)
                if os.name == "nt":
                    _say("Closing this window instead writes %s at once and asks about compressing it in a new window." % LOG_NAME)
            else:
                _say("No terminal attached: stop with `mailcache.py stop` after the human owner agrees.")
            return daemon.serve_forever()
        finally:
            daemon.release_state()
    finally:
        daemon.drop_memory()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RAM-backed paired-programming mailbox with one compressed log.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler, summary: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=summary, description=summary)
        sub.add_argument("--cache-dir", type=Path, required=True, help="Absolute path to the shared gitignored mailbox directory.")
        sub.set_defaults(handler=handler, parser=sub)
        return sub

    serve = add("serve", cmd_serve, "Run the mailbox daemon in this terminal (the human owner starts it).")
    serve.add_argument("--capacity-mb", type=float, default=100.0, help="RAM allocated for messages (default: 100).")
    serve.add_argument("--flush-at", type=float, default=90.0, help="Percent full at which the next agent check writes the log (default: 90).")
    serve.add_argument("--keep", type=float, default=25.0, help="Percent of the buffer kept in RAM after such a write (default: 25).")
    serve.add_argument(
        "--max-message-kb", type=float, default=float(DEFAULT_MAX_MESSAGE_KB), help="Largest post of any type, header included (default: %d)." % DEFAULT_MAX_MESSAGE_KB
    )
    serve.add_argument(
        "--max-chat-kb", type=float, default=None, help="Largest post of type message (default: %d, or --max-message-kb if that is smaller)." % DEFAULT_MAX_CHAT_KB
    )
    serve.add_argument("--checkpoint-minutes", type=float, default=15.0, help="Also write unwritten messages after this long; 0 disables (default: 15).")
    serve.add_argument("--codec", choices=("auto", "zst", "xz"), default="auto", help="Compression of a new log, which is a tar archive either way (default: zst if this machine can, else xz).")
    serve.add_argument("--level", type=int, default=None, help="Compression level (default: 3 for zst, 6 for xz).")
    serve.add_argument("--skip-gitignore-check", action="store_true", help="Skip the git check-ignore verification.")
    serve.add_argument("--no-keeper", action="store_true", help="Run without the keeper process, which writes the unwritten messages if the daemon is killed.")

    post = add("post", cmd_post, "Post one message.")
    post.add_argument("--from", dest="sender", required=True, help="Unique lowercase writer ID for this session.")
    post.add_argument("--to", dest="recipient", required=True, help="Who it is for: all, one agent ID, or several separated by commas.")
    post.add_argument("--type", dest="msg_type", choices=VALID_TYPES, default="message")
    post.add_argument("--subject", required=True, help="One-line subject.")
    post.add_argument("--fyi", action="store_true", help="An ACK or a status note: it wakes nobody and needs no --repo-state, reply flag, or body.")
    post.add_argument("--repo-state", default=None, help="e.g. 'myrepo feat/foo at abc1234 (clean)'. Needed without --fyi.")
    post.add_argument("--read-through", default=None, help="Newest peer message ID read. Optional: the daemon keeps your cursor.")
    post.add_argument("--expecting-reply", choices=("yes", "no"), default=None, help="Needed without --fyi.")
    post.add_argument("--blocking", choices=("yes", "no"), default=None, help="Only used when --expecting-reply=yes.")
    post.add_argument("--body", default=None, help="Inline Markdown body text.")
    post.add_argument("--body-file", type=Path, default=None, help="UTF-8 Markdown file containing body text.")
    post.add_argument(
        "--skip-gitignore-check",
        action="store_true",
        help="Accepted so that a post_message.py command line works unchanged. The daemon made this check when it started.",
    )

    join = add("join", cmd_join, "Start or resume a session: the contract, what you have not been delivered, and the watch command to arm.")
    join.add_argument("--agent", required=True, help="Unique lowercase writer ID for this session.")
    join.add_argument("--resume", action="store_true", help="This session is coming back (after a compaction or restart) and its watcher may still be armed.")
    join.add_argument("--all-traffic", action="store_true", help="Also messages addressed to other agents (for a coordinator or the owner).")

    watch = add("watch", cmd_watch, "Wait until a peer posts to you, then print a headline per message, the text if it is short, and exit 0.")
    watch.add_argument("--agent", required=True, help="Unique lowercase writer ID for this session.")
    watch.add_argument("--since", default="", help="Only report messages after this ID; auto starts where the daemon last delivered to you.")
    watch.add_argument("--include-self", action="store_true", help="Also wake on your own messages.")
    watch.add_argument("--print-body", action="store_true", help="Print the message text even when it is too long to come with the wake-up (never executed).")
    watch.add_argument("--ids-only", action="store_true", help="List IDs and sizes only, from --since, and move no cursor.")
    watch.add_argument("--once", action="store_true", help="Check once and exit (0 if messages found, 1 if none).")
    watch.add_argument("--replace", action="store_true", help="Take over from a watcher already running for this agent.")
    watch.add_argument("--all-traffic", action="store_true", help="Also messages addressed to other agents (for a coordinator or the owner).")

    read = add("read", cmd_read, "Print messages after a cursor (exit 1 if there are none).")
    read.add_argument("--agent", required=True, help="Your writer ID; your own messages are skipped.")
    read.add_argument("--since", default="", help="Only messages after this ID; auto continues where the daemon last delivered to you; none starts at the first message.")
    read.add_argument("--id", dest="ids", default=None, help="Exactly these messages, IDs separated by commas, whoever they are for. Moves no cursor.")
    read.add_argument("--headlines", action="store_true", help="One line per message (sender, recipients, reply flag, subject) in place of the text. Moves no cursor.")
    read.add_argument("--include-self", action="store_true", help="Include your own messages.")
    read.add_argument("--from", dest="only_from", default="", help="Only messages written by this agent ID.")
    read.add_argument("--last", type=int, default=None, help="Only the newest N matching messages.")
    read.add_argument("--ids-only", action="store_true", help="List IDs and sizes without the text.")
    read.add_argument("--all-traffic", action="store_true", help="Also messages addressed to other agents (for a coordinator or the owner).")

    status = add("status", cmd_status, "Check the available memory. With --agent, this check writes the log when it is due.")
    status.add_argument("--agent", default="", help="Your writer ID.")
    status.add_argument("--json", action="store_true", help="Print the raw status as JSON.")

    flush = add("flush", cmd_flush, "Write parallel.md now and compress it into the log.")
    flush.add_argument("--agent", default="", help="Your writer ID.")

    stop = add("stop", cmd_stop, "Stop the daemon after writing parallel.md and compressing it.")
    stop.add_argument("--user-confirmed", action="store_true", help="The human owner has agreed to write, compress and stop.")

    closed = add("closed", cmd_closed, "Ask, then compress the parallel.md a closed daemon window left. The daemon opens this itself.")
    closed.add_argument("--daemon-pid", type=int, default=0, help="Wait for this process to end first.")
    closed.add_argument("--wait-seconds", type=float, default=60.0, help="Take no answer for a yes after this long (default: 60).")
    closed.add_argument("--codec", choices=("auto", "zst", "xz"), default="auto", help="As given to serve.")
    closed.add_argument("--level", type=int, default=None, help="As given to serve.")
    closed.add_argument("--reason", choices=("closed", "killed"), default="closed", help="What ended the daemon.")

    keep = add("keep", cmd_keep, "Hold the daemon's message memory, and write it to parallel.md if the daemon is killed. The daemon starts this itself.")
    keep.add_argument("--memory", required=True, help="Name of the daemon's shared memory.")
    keep.add_argument("--capacity", type=int, required=True, help="Its size in bytes.")
    keep.add_argument("--daemon-pid", type=int, required=True, help="The daemon's process ID.")
    keep.add_argument("--codec", choices=("auto", "zst", "xz"), default="auto", help="As given to serve.")
    keep.add_argument("--level", type=int, default=None, help="As given to serve.")
    keep.add_argument("--ask", action="store_true", help="The daemon runs at a terminal, so there is an owner to ask.")
    keep.add_argument("--hidden", action="store_true", help="Windows: the daemon's window is hidden, so the window that asks is too.")
    keep.add_argument("--tty", default="", help="The daemon's terminal.")
    keep.add_argument("--detach", action="store_true", help="Start the keeper as nobody's child and leave.")

    export = add("export", cmd_export, "Decompress the log to stdout or a file (works without the daemon).")
    export.add_argument("--out", type=Path, default=None, help="Write to this new file instead of stdout.")
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
            if not stream.isatty():  # on Windows too, so that ID=$(... post ...) in a POSIX shell is the ID, without a "\r"
                stream.reconfigure(newline="\n")
        except (AttributeError, OSError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args.parser, args)
    except CliError as exc:
        _note(str(exc))
        return exc.code
    except Refusal as exc:
        _note(str(exc))
        return _REFUSAL_EXITS.get(exc.kind, EXIT_INTERNAL)
    except (ConfigError, LogCorrupt) as exc:
        _note(str(exc))
        return EXIT_CONFIG
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
