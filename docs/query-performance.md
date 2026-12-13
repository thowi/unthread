# Query performance

Status (2026-08-01): **options 1-4 and 6 DEPLOYED to prod** (commits 5d8ec6b,
9c9f013). The migration ran clean on prod SQLite 3.40.1: `is_visible` added, the
two dead indexes dropped, `ANALYZE` run, `chat_stats` rebuilt over hundreds of chats, and
`ut doctor` reports 9/9 on prod. Measured through the real endpoints on a prod
snapshot:

| endpoint | before | after |
|---|---|---|
| `GET /api/chats` | ~3050 ms | **52 ms** |
| `GET /api/counts` | 1864 ms | **131 ms** |
| `GET /api/snoozed` | 711 ms | **67 ms** |
| chat-list page load (chats + counts) | 4913 ms | **183 ms** |

Everything
below was measured against a real prod snapshot (hundreds of thousands of messages, hundreds of chats,
thousands of threads, WAL, page_size 4096) using the app's
own SQL builders, not hand-written approximations (`scratchpad/bench.py`).

The local baseline reproduces prod faithfully: 2901 ms locally for `chats:rows`
vs 2840 ms measured on prod over SSH.

## The problem

| endpoint query | ms |
|---|---|
| `chats:rows` (`/api/chats`) | 2901 |
| `counts:chats` | 1142 |
| `counts:snoozed` | 687 |
| `snoozed:chats` | 649 |
| `msgs:cutoff` | 304 |
| `msgs:rows` | 175 |
| `chats:total` | 148 |
| everything else (9 queries) | 308 |
| **total** | **6314** |

Loading the chat list costs **4913 ms** (`chats:rows` + `chats:total` + three
counts). Every archive keypress invalidates all of them, so that is also the cost
of one triage gesture.

Two root causes:

1. **The visibility predicate is not indexable.** `VISIBLE_MSG` is a
   `TRIM`/`COALESCE`/`NULLIF` expression retyped into every query, so every
   per-chat count re-reads the message row to evaluate it.
2. **The planner was running blind.** The DB had no `sqlite_stat1` at all,
   `ANALYZE` had never been run.

Both are amplified by the corpus shape: One chat
(`41780000093@s.whatsapp.net`) holds **about half of all messages**.

## Options

Latency figures are the chat-list page load. "Complexity" counts the emitted SQL
for `chats:rows`, a crude proxy, but it is what you read when debugging, and it
is not a matter of taste.

| # | Option | Latency | Complexity | Persisted denorm. | Verdict |
|---|---|---|---|---|---|
| 1 | `ANALYZE` | 4913→4206 | +1 statement | no: Planner stats | **taken** |
| 2 | `is_visible` virtual column + `ix_msg_vis` | (bundle) | +1 col. SQL −31%. App −1 line | **no**: `VIRTUAL`, nothing stored | **taken** |
| 3 | `ix_msg_chat_ts` | (bundle) | +1 index | no | **taken** |
| 4 | drop `ix_msg_chat`, `ix_msg_from` | 0 (−14 MB) | −2 indexes | no | **taken** |
| | **bundle 1-4** | **4913→1247** | SQL −31%, app ≈ −1 line | **no** | **commit 1** |
| 5 | two-CTE rewrite of `/api/chats` | 1247→799 | +149 lines replacing ~40 | no | rejected |
| 6 | `chat_stats` + dirty-set triggers | **1247→161** | +50 DDL, +90 app, +150 test. **SQL −58%** | **yes** | **commit 2** |
| 7 | `thread_stats` sibling | ~−290 ms\* | +50 DDL, +90 app | yes | deferred |
| 8 | inline `message_triage` into `messages` | **0** (measured) | migration + ~6 call sites | mild | rejected |
| 9a | in-process cache on `PRAGMA data_version` | hit 0.0017 ms | +25 lines, 0 schema | no: RAM only | deferred |
| 9b | in-RAM mutable counters | ~0 | +120 lines | yes, unverifiable | rejected |

\* estimated, not measured.

Per screen, after 1-4 and 6:

| screen | today | after |
|---|---|---|
| chat list | 4913 ms | **161 ms** |
| open the largest chat (100k+ messages) | 547 ms | **120 ms** |
| Snoozed view | 711 ms | **65 ms** |

## 1-4: Indexes and a derived column (commit 1)

Visibility moves from a string retyped into every query to a named column:

```sql
ALTER TABLE messages ADD COLUMN is_visible INTEGER GENERATED ALWAYS AS (
  is_meta = 0 AND (is_media = 1
    OR COALESCE(NULLIF(TRIM(text), ''), NULLIF(TRIM(caption), '')) IS NOT NULL)
) VIRTUAL;
CREATE INDEX ix_msg_vis ON messages(chat_id, is_visible, from_me, ts);
CREATE INDEX ix_msg_chat_ts ON messages(chat_id, ts);
DROP INDEX ix_msg_chat;   -- prefix of ix_msg_chat_ts
DROP INDEX ix_msg_from;   -- two distinct values across hundreds of thousands of rows
ANALYZE;
```

`VIRTUAL` means no row storage and no backfill: It is recomputed at read time
exactly as the expression was, so a reclassification still takes effect
immediately. **This is not denormalization**: Nothing is stored, so nothing can
drift.

Cost: +12 MB of index on 256 MB, +14% on bulk message insert (0.090 →
0.103 ms/row).

### The trap: `= 1` is mandatory

**Callers must write `m.is_visible = 1`, never the bare `m.is_visible`.** SQLite
only treats an explicit equality as an index constraint. With the bare form the
planner falls back to `ix_msg_chat`, re-reads the row, and the index does nothing
- it is built, it looks used, and it is worthless:

| form | `chats:rows` |
|---|---|
| `WHERE m.is_visible` | 876 ms |
| `WHERE m.is_visible = 1` | 18 ms |

This is why an earlier partial-index attempt measured as a 0× improvement. The
whole suite moved from 6389 ms to 1738 ms on this one character.

### Ordering

2, 3 and 4 are a package. Landing 3 without 2's `= 1` form pushes `chats:rows`
back to 2889 ms (the planner switches to `(chat_id, ts)` for the count queries
too). Landing 4 before 3 is a straight regression.

### Verification

- The generated column vs the original predicate: **0 disagreements across
  hundreds of thousands of rows**.
- All 16 endpoint queries **byte-identical** before and after
  (`scratchpad/xcheck.py`).
- `doctor.py` carries the invariant permanently, so the column can never silently
  drift from what `triage_sql` believes it means.

## 6: `chat_stats` + dirty-set triggers (commit 2)

A 553-row summary table of the clock-independent per-chat facts (`n_vis`,
`n_in`, `last_ts`, `feed_ts`, `open_ts`, `unarch_all`, `unarch_in`), plus a
`chat_stats_dirty` set maintained by eight triggers on `messages`,
`message_triage` and `thread_mutes`.

The trigger set has to cover **every** write that moves a fact. `thread_mutes`
joined `messages` and `message_triage` on 2026-08-24: A mute moves `feed_ts` and
`open_ts` without touching a message or a mark, and until it had its own pair the
chat row kept dating itself off a thread the conversation no longer showed.
Paying for that in the recompute took two things: A trailing `thread_id` on
`ix_msg_vis`, so the scan can ask "is this message in a muted thread" without
leaving the index (335ms vs 445ms full rebuild on a corpus of several hundred thousand messages), and a
`thread_id IS NOT NULL` guard in `triage_sql.msg_thread_muted`, so an un-threaded
chat skips the subquery outright (101ms vs 137ms on the largest 1:1).

Three properties make it safe:

1. **Only clock-independent facts are stored.** Snooze state is a comparison
   against `now()`, so it can never be cached, but the entire corpus holds
   **10 snoozed messages**, read live off `ix_triage_snoozed` for ~0 ms. This
   split is what makes caching possible at all.
2. **The triggers do no arithmetic.** Their only claim is "this chat changed".
   An incremental counter can drift in ways that stay invisible until a badge is
   wrong. A dirty mark can only be *too eager*, and being too eager costs one
   recompute of one chat.
3. **A full rebuild is 218 ms**, so correctness never depends on the triggers
   being exhaustive: See below.

It also makes the SQL *shorter*: `chats:rows` 7889 → 3343 chars (−58%),
`counts:chats` 3964 → 2274. The complexity **moves** into the schema. It does not
grow.

### Two traps found the hard way

- **A trigger body inherits the conflict policy of the statement that fired it.**
  `INSERT OR IGNORE` inside a trigger fired by the archive upsert's
  `ON CONFLICT DO UPDATE` is overridden and raises `IntegrityError`. Hence the
  explicit `WHERE NOT EXISTS` guards in every trigger.
- **The refresh must be one transaction** (`BEGIN IMMEDIATE`): Read the dirty
  set, recompute, prune, clear. Split them and a mark another process wrote in
  the gap is deleted un-acted-on, leaving that chat stale indefinitely.

### Where drift can actually come from

Runtime writes cannot escape the triggers: There is no way to write `messages`
or `message_triage` without firing them. The one real hole is **a migration that
rebuilds a table**: SQLite's 12-step `ALTER` creates a new table, copies, drops
and renames, and the triggers do not come along. Planted exactly that and drift
appeared immediately.

The fix is not detection, it is rebuilding, because **checking costs more than
rebuilding**:

| | ms |
|---|---|
| full rebuild | **218** |
| totals-only "cheap" invariant | 244 |
| full per-chat invariant | 213 |

So `chat_stats` is rebuilt unconditionally at server startup, after
`migrate.py`, and nightly in `refine.sh`. `bin/ut deploy` runs migrate then
restarts, which closes the hole on the exact path where it opens.

### Write cost

| | before | after |
|---|---|---|
| typical archive (hundreds of msgs) | 1.5 ms | 6.6 ms |
| worst-case archive (100k+ msgs) | 290 ms | 909 ms |
| ingest 2000 messages | 182 ms | 198 ms |
| table size / dirty guard |: | 32 KB / 0.002 ms |

The read guard (`SELECT EXISTS(SELECT 1 FROM chat_stats_dirty)`) costs 2 µs, so a
clean read never takes the write lock, which matters because the pipeline writes
out of process (see the 30 s `busy_timeout`).

### Verification

`test_chat_stats.py` (13 tests) asserts `chat_stats` equals a from-scratch
recompute after every kind of write the app and pipeline actually perform:
archive · a new message reopening an archived chat · unarchive (UPDATE then
DELETE of triage rows) · `classify.py` flipping `is_meta` · text blanked so
visibility flips via `TRIM` · the first message in a brand-new chat · deleting a
chat's only visible message · `merge_lid_chats` re-keying `chat_id` · triage rows
cascading on message delete · a snooze NOT moving any stored counter · and a
planted trigger loss that `rebuild()` heals.

At the endpoint level, `/api/chats`, `/api/counts` and `/api/snoozed` return rows
byte-identical to the old correlated-subquery SQL: Including ordering, which is
what exercises the woke-from-snooze re-sort. The snapshot has no snoozed chats,
so that path is verified separately against a copy with 7 snoozed and 2 lapsed
chats injected. A round-trip test archives and unarchives a real chat through the
API and checks the triggers flagged it, the next read settled it, the badge moved
by exactly one, and no drift appeared.

`doctor.py` carries two invariants: The counters equal a recompute, and, one
level up: The cached `archived`/`snoozed` verdicts equal what the original live
predicates say. That second one is also what keeps the app and the WhatsApp
read-state write-back from drifting apart, since the write-back still evaluates
those predicates directly.

## 9a: In-process cache (deferred, not rejected)

`PRAGMA data_version` is a sound invalidation token, and cheap (1.55 µs):

| behaviour | |
|---|---|
| a read on this connection | unchanged |
| **another connection's** commit | **changes** |
| this connection's own commit | unchanged: Needs a companion counter |
| a write that changes a stored byte, any table | always busts |
| a write that changes nothing | misses, but changes no answer, so sound |

Deferred because **React Query already occupies its niche.** `staleTime: 60_000`
means the client serves the list from browser memory for 60 s without asking the
server. Every request that escapes that window escapes it *because something
wrote* (a triage action invalidates `["chats"]`, an SSE bump invalidates on
ingest), and a write is exactly what busts the token. In the triage loop the hit
rate is ~0%.

Its remaining value is the thundering herd: When a message lands, every open tab
and device refetches at once and they serialize on the single shared aiosqlite
connection. Three tabs: 483 ms → 161 ms. Worth revisiting if multiple
tabs/devices become the norm. 25 lines, no schema.

## Rejected, with the measurement that killed each

| idea | why |
|---|---|
| partial index on the raw predicate | planner never picks it (9× only when forced with `INDEXED BY`). Superseded by the generated column |
| two-CTE rewrite (5) | superseded by 6, which is faster (42 vs 263 ms) *and* shorter (3343 vs 3704 chars). Also **slower** on narrow queries (`counts:snoozed` +47 ms, `snoozed:chats` +53 ms) because those short-circuit and a CTE cannot |
| inline `message_triage` into `messages` (8) | **0 gain** on the chat list (319 vs 260 ms: Slightly worse, wider rows bloat the index scan), for the largest blast radius on the list |
| "archive is a clean prefix, so check only the newest message" | **false on real data**: most chats interleave marked and unmarked activity |
| short-circuit `_archived_cutoff` into `ORDER BY ts DESC LIMIT 1` + `EXISTS` | 0.6×: *slower*. The big chat is fully archived, so the `EXISTS` scans everything and finds nothing |
| bind a literal epoch instead of per-row `strftime` | 436 vs 441 ms: No difference |
| in-RAM mutable counters (9b) | the out-of-process pipeline cannot maintain them, a restart loses them, and no invariant can check them |

## Watch out

- **`MARK_SNOOZED` type affinity.** `tr.snoozed_until > strftime('%s','now')`
  works only because the bare column contributes INTEGER affinity. Wrapping it
  (`IFNULL(col, 0)`) discards that affinity, integers then sort below text, and
  the predicate silently becomes always-false.
- **`ANALYZE` is not free of judgement.** It can in principle make a plan worse
  than heuristics. Every query here improved or stayed flat, but re-check after
  schema changes.
- **`PRAGMA table_info` does not list generated columns.** `migrate.py` guards
  its ALTERs with a column-name set, and on `table_info` that set omits
  `is_visible`, so the second migrate tries to add it again and dies with
  `duplicate column name`. `analyze.sh` runs migrate on every sync, so that would
  have broken the pipeline on the run after the one that added it. Use
  `table_xinfo`.
- **Do not benchmark prod over `ut sql`.** SSH plus interpreter startup is ~500ms
  and swamps the query. Measure locally against a snapshot. Prod checks are for
  correctness (`ut doctor`), not latency.
