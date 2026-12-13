# unthread: Project conventions

## Estimate and confirm API cost

Before running anything that calls a paid API (Gemini embeddings, LLM labeling,
summaries: i.e. `embed_threads.py`, `disentangle.py`, `summarize_threads.py`, any
future LLM pass), estimate the spend first:

`analyze.sh` / `ut analyze` / `unthread-maint analyze` is NOT free: It ends with
`summarize_threads.py`. Estimate it like any other paid run (cents to
dollars, by corpus size). Only `refine.sh` is labelled "paid" by name, so
the free-sounding one is the one that catches you out.

- **Estimate** from the work size × the model's price in
  `config.PRICE_PER_1M` (e.g. messages-to-embed × ~tokens × $/1M).
- If the estimate is **> $1**, show the estimate and **wait for confirmation**
  before running.
- If **≤ $1**, just run it, but state the estimate.

Cached/idempotent work is effectively free: Only the *new* calls count
(embeddings skip rows already in the `embeddings` table, labels hit the
`llm_artifacts` cache). Estimate the incremental spend, not the whole corpus.

Always report actual spend afterward via `genai_usage.log_report(...)`.

## Protect the database

`unthread.db` is the durable archive and is expensive to rebuild (paid
embeddings + LLM passes). Guard it:

- **Snapshot before mutating.** `analyze.sh` and `refine.sh` call
  [`backup_db.sh`](backup_db.sh) at the top, which writes a consistent
  `sqlite3 .backup` copy into `backups/` and keeps the **newest snapshot per day,
  for the last 3 days** (`UNTHREAD_BACKUP_KEEP_DAYS` to widen). Run
  `./backup_db.sh` by hand before any other risky/destructive DB operation.
  Restore is just `cp backups/unthread-<ts>.db unthread.db`.
- **Always use ABSOLUTE paths for the DB.** The shell's working directory
  *persists across commands*. A `cd web/src` (or anywhere) earlier in a session
  silently makes a later relative `sqlite3 unthread.db …` open a *different*,
  empty file, which looks exactly like the DB was wiped. (This caused the
  2026-07-06 incident: A phantom empty DB was misread as data loss, and the real
  DB was then deleted by hand.)
- **Verify before you delete.** Never `rm`/overwrite a DB without first
  confirming, by absolute path, that the file you're about to destroy is really
  the empty/stale one (`stat -f '%z %N' /abs/path`). If a DB looks unexpectedly
  empty, suspect a wrong CWD before concluding data loss.
