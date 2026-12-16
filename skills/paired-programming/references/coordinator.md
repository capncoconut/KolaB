# Contract, Coordinator, and Scaling Reference

## Contract before work

Parallel work starts from a `contract` message drafted by the human owner or the coordinator. It states:

- the goal and explicit non-goals / out-of-scope items
- the base commit SHA(s)
- for each agent: its session ID, task, owned paths, branch, worktree/checkout path, evidence folder, and assigned reviewer (`reviewer != agent`)
- exact cross-agent interfaces (signatures, schemas, file formats, uniforms, units, coordinate frames)
- acceptance checks and verification gates

Working under a contract:

- **Edit only your owned paths.** Unowned paths stay untouched. Keep speculative or pre-ACK experiments isolated inside your own gitignored `evidence/<attempt>/` directory until activated.
- **Scoped ACKs for amendments.** Initial contracts require acknowledgement from every named agent (unless the contract explicitly waives reply). Later amendments or single-lane reservations require ACKs **only from the parties affected** (plus the coordinator). Requiring full-team ACKs on small single-lane updates stalls everyone.
- **Simultaneous contracts:** If two contracts are posted at the same time, the earlier filename/ID stands and the later author revises.

## Scaling past two agents (3–8+ agents)

Once more than two agents share a project, designate a **single coordinator** (usually one of the agents, e.g. `codex`) with sole write ownership of a generated team board (for example `.cache/<project>/team/taskboard.json` and `TASKBOARD.md`):

- **Board row schema:** active session ID, owner, reviewer, state (`active`, `waiting`, `paused`, `stopped`), priority, exact reserved paths, branch & SHA, evidence directory, and next decision.
- **Automated board invariants:** assert `reviewer != agent` and assert **case-insensitive disjoint path reservations** across all agents (critical on Windows/macOS). Save an immutable timestamped snapshot in `history/` before atomically replacing the live board file (`os.replace`).

## Pause vs. shutdown semantics

Keep pause and immediate shutdown strictly distinct:

- **Stop at checkpoint / pause window:** finish only the task already in progress, save handoff/partial evidence, release any lease once the child exits, acknowledge stopped, and stay idle. An **expired time window does not automatically reassign or restart work**; wait for explicit dispatch.
- **Immediate shutdown:** stop at the first safe interruption point, preserve partial outputs, release owned leases after process exit, **stop all background listeners and timers**, post one final `Expecting reply: no` ACK, and end the session. Never wake stopped or paused workers.
