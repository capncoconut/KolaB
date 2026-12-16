# Shared Hardware Arbitration Reference (`gpu_lease.py`)

When multiple agents share one local machine or GPU, coordinate heavy workloads with an **atomic directory lease** (for example `<mailbox>/locks/gpu`).

## Lease protocol

1. **Acquire atomically:** `mkdir` without `exist_ok`. If the directory already exists, treat the GPU as occupied (exit 75), return cleanly, and continue CPU-only work.
2. **Publish metadata atomically:** write `owner.json` via exclusive temp file + `os.replace` containing `owner`, unique `token`, `host`, `pid`, `child_pid`, `acquired_utc`, `heartbeat_utc`, `task`, `resources`, and receipt path.
3. **Fail closed on ambiguity:** missing/incomplete `owner.json` or a stale heartbeat means **occupied**. Never steal a lease or kill another agent's or user's process.
4. **Check live load outside the lease:** before launching a heavy job, check live GPU utilization (e.g. `nvidia-smi`); if an unmanaged process is using the GPU, abort and release cleanly (exit 75).
5. **Supervise and release safely:** keep the lease holder alive supervising the child process with periodic heartbeats until the child exits. Record a permanent receipt JSON (including telemetry and exit code), then remove `owner.json` and `rmdir` **only if `owner.json["token"] == token`**.
6. **Bound CPU work too:** when several agents run CPU diagnostics concurrently, cap threads and memory:
   - `CUDA_VISIBLE_DEVICES=-1`
   - `OMP_NUM_THREADS=1`
   - `MKL_NUM_THREADS=1`
   - `OPENBLAS_NUM_THREADS=1`
   - `cv2.setNumThreads(1)`

## Reference helper (`gpu_lease.py`)

```bash
python -B <skill-dir>/scripts/gpu_lease.py \
  --lock-dir <mailbox>/locks/gpu \
  --receipt-dir <mailbox>/receipts/gpu \
  --owner <your-id> \
  --task <short-task-name> \
  -- <command...>
```

Exits 75 when the lease is occupied or deferred for unmanaged GPU load; otherwise returns the child's exit code.
