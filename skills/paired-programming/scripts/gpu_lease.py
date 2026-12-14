#!/usr/bin/env python3
"""Atomic `mkdir` GPU/hardware lease wrapper for multi-agent shared workstations.

Protocol:
1. Acquire lock atomically via `lock_dir.mkdir(exist_ok=False)`. If occupied, exit 75.
2. Publish `owner.json` atomically (`open(..., "x")` + `os.replace`) with owner, token,
   host, pid, task, acquired_utc, heartbeat_utc, resources, and receipt filename.
3. Optionally check live `nvidia-smi` utilization outside the lease; abort cleanly if an
   unmanaged workload already saturates the GPU.
4. Supervise the child command until exit with periodic heartbeats, verifying the token
   still matches before every heartbeat and before release.
5. Write a permanent JSON receipt, then unlink `owner.json` and `rmdir(lock_dir)` ONLY
   if `owner.json["token"] == token`.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _publish_json(path: Path, obj: dict[str, Any], token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{token}.tmp")
    with tmp.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(obj, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _read_gpu_util(gpu_index: int) -> tuple[str, int] | None:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "-i",
                str(gpu_index),
                "--query-gpu=uuid,memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            encoding="utf-8",
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError, OSError):
        return None
    if not out:
        return None
    parts = [p.strip() for p in out.splitlines()[0].split(",")]
    try:
        util = int(parts[-1])
    except ValueError:
        return None
    return out.splitlines()[0], util


def main() -> int:
    ap = argparse.ArgumentParser(description="Run one command under an atomic mkdir GPU/hardware lease.")
    ap.add_argument("--lock-dir", type=Path, required=True, help="Exclusive lock directory path (e.g. <mailbox>/locks/gpu).")
    ap.add_argument("--receipt-dir", type=Path, required=True, help="Directory for permanent JSON lease receipts.")
    ap.add_argument("--owner", type=str, required=True, help="Agent writer ID claiming the lease.")
    ap.add_argument("--task", type=str, required=True, help="Short descriptive task label.")
    ap.add_argument("--gpu-index", type=int, default=0, help="GPU device index (default: 0).")
    ap.add_argument("--max-idle-util", type=int, default=15, help="Abort if live GPU util >= this percent (default: 15).")
    ap.add_argument("--heartbeat-s", type=float, default=15.0, help="Heartbeat interval in seconds (default: 15).")
    ap.add_argument("--no-gpu-check", action="store_true", help="Skip nvidia-smi check (e.g. for non-GPU/unit testing).")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute after `--`.")
    args = ap.parse_args()

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        ap.error("Provide a command to run after `--`.")

    lock_dir = args.lock_dir.resolve()
    receipt_dir = args.receipt_dir.resolve()
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    receipt_dir.mkdir(parents=True, exist_ok=True)

    token = uuid.uuid4().hex[:16]
    owner_file = lock_dir / "owner.json"
    receipt_file = receipt_dir / f"{args.owner}-{args.task}-{token}.json"

    try:
        lock_dir.mkdir(exist_ok=False)
    except FileExistsError:
        print(f"[gpu_lease] Occupied ({lock_dir}); no work started. Continue CPU checks or wait.", file=sys.stderr, flush=True)
        return 75

    now = _utc_now()
    info: dict[str, Any] = {
        "owner": args.owner,
        "token": token,
        "task": args.task,
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "child_pid": None,
        "acquired_utc": now,
        "heartbeat_utc": now,
        "resources": {"gpu_index": args.gpu_index},
        "command": cmd,
        "receipt": str(receipt_file),
    }
    _publish_json(owner_file, info, token)

    child: subprocess.Popen[bytes] | None = None
    try:
        if not args.no_gpu_check:
            probe = _read_gpu_util(args.gpu_index)
            if probe is not None:
                info["telemetry_before"] = probe[0]
                if probe[1] >= args.max_idle_util:
                    info["status"] = "DEFERRED_UNMANAGED_GPU_LOAD"
                    print(
                        f"[gpu_lease] Unmanaged GPU load ({probe[1]}% >= {args.max_idle_util}%); aborting cleanly.",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 75

        env = dict(os.environ)
        if not args.no_gpu_check:
            env.setdefault("CUDA_VISIBLE_DEVICES", str(args.gpu_index))
        child = subprocess.Popen(cmd, env=env)
        info["child_pid"] = child.pid
        _publish_json(owner_file, info, token)

        while child.poll() is None:
            try:
                child.wait(timeout=max(1.0, float(args.heartbeat_s)))
            except subprocess.TimeoutExpired:
                cur = json.loads(owner_file.read_text(encoding="utf-8"))
                if cur.get("token") != token:
                    raise RuntimeError("Lease token mismatch during heartbeat; refusing to continue.")
                info["heartbeat_utc"] = _utc_now()
                if not args.no_gpu_check:
                    hb_probe = _read_gpu_util(args.gpu_index)
                    if hb_probe is not None:
                        info["telemetry_last"] = hb_probe[0]
                _publish_json(owner_file, info, token)

        info["returncode"] = int(child.returncode)
        info["status"] = "COMPLETED" if child.returncode == 0 else f"EXITED_{child.returncode}"
        return int(child.returncode)
    except BaseException as exc:
        info["status"] = f"FAILED_{type(exc).__name__}"
        info["error"] = str(exc)
        raise
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        info["released_utc"] = _utc_now()
        _publish_json(receipt_file, info, token)
        try:
            if owner_file.exists() and json.loads(owner_file.read_text(encoding="utf-8")).get("token") == token:
                owner_file.unlink()
                lock_dir.rmdir()
        except OSError as exc:
            print(f"[gpu_lease] Warning releasing lock: {exc}", file=sys.stderr, flush=True)
        print(f"[gpu_lease] Receipt written: {receipt_file}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
