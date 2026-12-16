# Verification, Independent Review, and Anti-Self-Certification Reference

Keep **three outcomes strictly separate**:

1. **Engineering pass** — automated tests, schemas, budgets.
2. **Visual / human review** — subjective fidelity judged by a human or independent reviewer.
3. **Release / merge approval** — human owner only.

Automated checks never self-certify visual quality or release readiness.

## Builder: verify, include transitions and negative controls, then hand off

1. Commit onto your branch (rebased onto current `main` when authorized).
2. Run acceptance checks on the clean commit. Always follow a passing happy-path fixture with:
   - a **state-transition check** (reloads, count changes `1 -> 2 -> 1`, `1 -> 0 -> 1`, asset/family switches, repeated cycles), and
   - a **negative control** (missing input, invalid/occluded observation, fallback path, or failure injection) to prove errors fail cleanly without corrupting state.
3. Preserve raw artifacts, SHA-256 hashes of inputs and outputs, and the exact reproduction command.
4. Post a `handoff` message with branch, SHA, commands, pass/fail/skip counts, artifact paths/hashes, and known caveats. Never report a skipped or unrun check as passing.

## Reviewer: independent detached replay

1. Review from the contract and `git diff <base>...<sha>`, not from the builder's summary.
2. Replay acceptance checks yourself at that exact SHA in a fresh detached worktree:
   ```bash
   git -C <repo> worktree add --detach ../<repo>-review <sha>
   ```
   Remove the review worktree when finished.
3. Verify raw outputs and hashes directly (do not trust cached summaries alone).
4. Post a `review` message with:
   - explicit verdict: `approve` or `changes required` (scoped to engineering vs. visual)
   - each finding as `file:line`, `blocking` or `non-blocking`, and the concrete input/state transition that reproduces it.

A finding is blocking only for wrong behavior, a broken contract interface, or a failing/missing acceptance check. Style preferences are non-blocking.

## Rounds and re-verification

- The builder fixes blocking findings and posts the new SHA. The reviewer rechecks the changed path and its regressions — avoid widening scope mid-round.
- After two rounds without approval, both agents summarize their positions for the human owner and stop.
- If `main` moves after approval, rebase, rerun checks, and post the new SHA (a clean rebase needs no second review; conflict resolution does).
