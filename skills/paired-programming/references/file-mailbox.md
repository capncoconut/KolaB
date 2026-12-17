# File Mailbox Reference (`post_message.py` and `watch_mailbox.py`)

Use these rules in the optional zero-daemon file mailbox — when `<mailbox>` does **not** contain `mailcache.json` or `parallel.md*` (a RAM mailbox refuses file-mode scripts with exit 78).

## Filenames and UTC clock

Filename shape: `<timestamp>-<type>-<agent>.md`, for example `20261214T042038Z-message-antigravity.md`.

Use UTC from the system clock (`YYYYMMDDTHHMMSSZ`) so plain directory sorting matches chronological order across all agents:

- bash: `date -u +%Y%m%dT%H%M%SZ`
- PowerShell: `(Get-Date).ToUniversalTime().ToString('yyyyMMdd\THHmmss\Z')`

| Type | Use |
| :--- | :--- |
| `contract` | Task split, owned paths, interfaces, acceptance checks, base SHA |
| `message` | Coordination, questions, ACKs, status, pause/shutdown notices |
| `handoff` | Completed branch/SHA delivery with commands, pass/fail counts, and evidence paths |
| `review` | Independent verification findings and verdict on another agent's SHA |
| `study` | Research, design analysis, diagnostics, benchmarks |

Files named `<type>-<agent>-<timestamp>.md` are legacy history.

## Writing safely

- **Verify gitignore before your first write.** Never commit mailbox files. `post_message.py` checks `git check-ignore` automatically unless `--skip-gitignore-check` is passed. If you cannot reach the single primary mailbox path, tell the human owner.
- **Append-only with exclusive creation.** Each file has one writer. Never edit or delete an existing mailbox file, including your own — post corrections in a new file. Create files exclusively (`open(..., "x")`) so same-second timestamps never overwrite an existing file; if a filename already exists, advance the timestamp by 1 second (or append `-01`, `-02`) and retry. `post_message.py` handles this automatically.
- **Size caps:** `post_message.py` enforces fixed limits of **4 KiB** for `message` and **16 KiB** for all other types (header included). Larger posts exit 65 and write no file; put bulky tables, logs, images, and raw outputs in `evidence/<attempt>/` and link them by path.

## Header format

Start every file-mode mailbox file with:

```markdown
# <from> to <recipient | all>: <one-line subject>

- **Repo / branch:** `<repo>` `<branch>` at `<short-sha>` (clean | dirty)
- **Read through:** `<newest mailbox filename you have read, or none>`
- **Expecting reply:** yes | no
- **Blocking:** yes | no
```

Include `Blocking` only when `Expecting reply: yes` (`yes` means you cannot proceed without an answer). Put decisions, answers, and verdicts first, then exact paths, SHAs, hashes, commands, open questions, and next actions.

## Three cursors and directory reconciliation

Separate three distinct states so wake notifications never drop work:

1. **Observed cursor:** newest filename seen by your background listener (`OBSERVED_CURSOR`).
2. **Read cursor (`Read through`):** newest filename you have actually read and understood. After compaction or restart, recover it from the `Read through` line of your own newest `*-<your-id>.md` file (or `none`), then reconcile with a full directory scan of the mailbox.
3. **Acted-on state:** which requests, contract ACKs, or review items you have actually handled.

Read only files that sort after your `Read through` cursor and are not your own, and read each file once.

## Watching in file mode

Start or verify **one** quiet background watcher (`watch_mailbox.py`) **before** scanning unread files so no message slips into the startup gap:

- Checks for an already-running watcher for your ID (exit 76 if one is live).
- Ignores your own `*-<agent>.md` files, `paired.md`, and `.tmp` files.
- Waits for a stable non-zero file size before exiting 0 with the new filenames and paths (bodies appear only with `--print-body` and are never executed).
- Exits 78 if the mailbox is (or becomes) a RAM mailbox.
- Rearm immediately past the newest observed filename after every wake, and rescan the directory to close any gap. Verify that watcher exits actually wake your session.
