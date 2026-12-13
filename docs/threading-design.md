# Threading & topics: Design

How we turn a raw WhatsApp message stream into **threads** (concrete, time-bounded
exchanges) and **topics** (cross-thread themes). Supersedes the first-cut pipeline
that clustered per-message embeddings into one flat "topic" layer.

## Why the redesign

The first cut (`embed.py` → `cluster.py` over per-message vectors → hundreds of
KMeans "topics") conflated two orthogonal axes:

1. **Temporal structure**: *when* an exchange happened and where its boundaries
   are. Cheap, deterministic.
2. **Semantic structure**: *what* it is about. Fuzzy. Needs embeddings/LLM.

A global KMeans cluster is neither a conversation nor reliably a theme: It is a
bag of similar-sounding messages pulled across years and chats. We instead build
the temporal layer first (threads), then group threads into topics.

## Vocabulary (locked)

- **Thread**: A temporally + semantically coherent exchange *within one chat*.
  The concrete unit. (WhatsApp's own "reply" language, short.)
- **Topic**: An abstract theme that groups many **threads**, possibly across
  chats ("travel planning", "paperwork").
- "Cluster" is an implementation detail of *how* topics form, not user-facing.
- "Session" / "day-window" are internal pre-merge artifacts.

Threads **roll up into** topics.

## Scope: Only large group chats

Disentanglement, clustering, labels and summaries cost API spend and only pay off
where multiple parallel conversations actually interleave: i.e. **large group
chats**. 1:1s and small groups have no entangled threads, so we don't spend on
them.

- **In-scope = ≥ 10 participants.** We have no roster, so we use **distinct
  speakers** (`COUNT(DISTINCT sender) + 1` for me) as the proxy. It skews
  conservative (a 30-person group where 8 talk reads as 8). The threshold is a
  tunable knob.
- Measured on the current corpus: **about one chat in eight qualifies, and
  those hold about a third of the non-meta messages.**
- A `chats.in_scope` flag gates **all** expensive steps. **No data is deleted**,
  the DB is the durability layer (Drive JSON is overwritten each backup, so it
  only holds the latest snapshot, phone-deleted messages survive only here).
- **Out-of-scope chats:** kept, ingested, and **full-text searchable** (FTS5),
  but get **no threads, topics, disentanglement, or embeddings**. Search is the
  only feature they participate in.

## Data model changes

```
chats
  + in_scope        INTEGER   -- 1 if ≥10 distinct speakers
  + n_participants  INTEGER   -- the distinct-speaker proxy

messages
  + thread_id  INTEGER REFERENCES threads(thread_id)  -- NULL = ungrouped / out-of-scope

threads (new)
  thread_id      INTEGER PRIMARY KEY
  chat_id        TEXT REFERENCES chats(chat_id)
  stable_key     TEXT UNIQUE      -- hash(chat_id | earliest msg_id); idempotent + archive-safe
  label          TEXT
  summary        TEXT
  start_ts       INTEGER
  end_ts         INTEGER
  last_active_ts INTEGER          -- drives the "open leader" merge window
  n_msgs         INTEGER
  method         TEXT             -- replygraph | llm_disentangle | merged
  created_at     TEXT

thread_embeddings (new)            -- one vector per thread (NOT per message)
  thread_id  INTEGER PRIMARY KEY REFERENCES threads(thread_id)
  model TEXT, dim INTEGER, vector BLOB, embedded_at TEXT

topics (redefined: groups threads, not messages)
  topic_id INTEGER PK, label, summary, method, created_at

thread_topics (new, replaces message_topics)
  thread_id, topic_id, score, PRIMARY KEY(thread_id, topic_id)

messages_fts (new)                 -- FTS5 over text+caption, ALL chats, no API cost
```

- **Removed:** per-message `embeddings` and `message_topics` (message-level
  semantic layer): Dropped entirely in post-D polish (semantic search reuses the
  *thread* vectors, so the per-message layer earned its keep nowhere, see below).
- **`stable_key`** survives re-runs and cross-day merges (a merged thread inherits
  the earliest constituent's key) → idempotent re-threading *and* a stable handle
  for the deferred **archive/hide** feature.

## Pipeline

```
scope ─▶ daily window ─▶ disentangle ─▶ thread embed ─▶ leader merge ─▶ reply edge ─▶ topic cluster ─▶ label/summarize
(det.)   (det.)          (LLM, busy      (embed)         (embed)         (det.)        (embed)          (LLM)
                          days only)
```

### 1. Scope (deterministic)
Compute `n_participants` + `in_scope` per chat. Everything downstream filters on
`in_scope = 1`.

### 2. Daily window (deterministic)
Split each in-scope chat's stream into **calendar days in `THREAD_TZ` cut at
04:00** (a genuinely quiet boundary, `ts` is UTC, convert with DST). The cut is
**only an LLM-context window, not a thread boundary**: The merge step (5) rejoins
anything that straddles it, so the exact cut barely affects final quality.
- **Size guard: Considered and REJECTED 2026-08-31.** The plan was to sub-split
  any day over ~150 messages at its largest intra-day gap, so no single LLM call
  got a giant window. It was never built, and it should not be. The premise was
  that a long thread is a failed split. It is not. A handful of in-scope days
  exceed 150, and the threads they produce are a multi-day gift-planning
  thread, a meeting-point thread with ten or more people, and a policy
  discussion in a single evening. Those are long discussions, and cutting them at a clock gap would slice one conversation into
  arbitrary time slices. A private quality note has the measurement.

### 3. Disentangle (LLM: Busy days only)
- Days with **≤ 10 messages** (76% of in-scope chat-days): **no LLM.** Treated as
  one thread.
- Busy days (≥ 11 msgs, thousands in total): One **Gemini Flash-Lite** call assigns each
  message to a day-local logical thread (+ a short label). Output is a
  `msg_id → group` map.
- **What the model is shown** (`_render`, v2 since 2026-08-31). One numbered
  line per message carrying the clock, the sender and the body, plus the two
  things it cannot infer from text: A `-- 4h 20m later --` marker on any silence
  over 30 minutes, and `(re: N)` on a message that answers another in the same
  day. Elapsed time is stated outright rather than left to be read off two
  clocks, because the day is cut at 04:00 and about one in six busy days
  run past midnight, where "23:50" then "01:10" reads as going backwards.
- **The render is where the quality is, not the prompt.** Measured over 40 busy
  days: This render alone halves the rate at which the model tears a reply pair
  apart (18% to 9%) and lifts the share of its cuts landing on a real silence
  from 38% to 43%. A further arm that also rewrote the prompt to explain the new
  fields gained one point and collapsed three multi-group days into one,
  including a for-sale feed day the render-only arm kept correctly split into 5
  postings. The prompt wording is therefore deliberately unchanged.
- **The reply-graph clauses this section used to carry are still not a SPLIT
  rule.** Quiet days are not split by `reply_key_id`. The edge is shown to the
  model as evidence (above) and, separately, ENFORCED in code after the merge in
  step 5b: A measured run that fed the model explicit reply markers still tore a
  pair, so an advisory the model may ignore is the wrong home for a fact the
  sender stated.
- **Cached** in `llm_artifacts` keyed by a hash of the day's message content →
  idempotent, re-runs are free.
- **Model:** Flash-Lite is sufficient, in-scope busy days are small (most days
  have 11-50 msgs, very few > 100, almost none > 200) and coherent (inspected). Keep the
  call model-agnostic. **escalate only the few days > 100 msgs to Flash** if
  Flash-Lite output looks ragged there.

### 4. Thread embedding (embeddings)
Embed each thread's concatenated text into **one** `gemini-embedding-001` vector
(CLUSTERING, 768-dim). Far fewer, far more meaningful vectors than per-message.

### 5. Leader merge: Cross-day linkage (embeddings)
Online Topic Detection & Tracking, mirroring `~/Code/news` `cluster_leader.assign_leaders`:
- Keep a set of **open thread leaders**: Threads whose OWN ORIGIN is within the
  last *N* days (`MERGE_WINDOW_DAYS` = 7). Anchored to the origin, not to
  `last_active_ts`, since 2026-08-26: A leader that tracked recency walked away
  from where it started and ended up matching anything.
- **7 days, not "~7-14". Measured 2026-08-31, widening was rejected:** Thread
  pairs clearing tau by origin gap run 6.1% at 7-14 days, 5.2% at 14-21 and 5.2%
  at 21-28. A flat rate out to a month means long-range cosine is measuring the
  group's recurring subject, not a continuing conversation. See
  a private quality note.
- Each new day-thread: Compare its vector to open leaders.
  **cosine > τ → merge** (continues that thread, inherits its `stable_key`).
  Else → **new thread**.
- A thread idle for > *N* days **closes** (drops out of the candidate set): Bounds
  comparisons and stops a rolling chat snowballing into a mega-thread.
- Embedding-first (cheap, deterministic). The **LLM tiebreak** for borderline
  cosine was never built and is no longer wanted: Step 5b settles the borderline
  case with a fact instead of a second opinion.

### 5b. Reply edge (deterministic)
`reply_threads.py`. A reply is moved into the thread of the message it answers.
Runs AFTER the merge, so it is the last step that changes membership and the
embed/summarize passes that follow see final threads.

- **Why it is needed at all:** Steps 2, 3 and 5 are all blind to
  `messages.reply_key_id`, so a reply landed wherever its whole DAY scored.
  Measured 2026-08-31: **13.3% of in-scope replies sat in a different thread from
  their parent**, a third of them less than an hour apart.
- **Bounded** by a gap cap (default `MERGE_WINDOW_DAYS`: The longest
  parent-to-reply gap in the archive is 541 days), by chat identity, and by
  rejecting a negative gap so clock skew cannot pass the cap as a zero gap.
- **Parent lookup** tries `key_id`, then `stanza_id`, then a 17-char prefix (the
  iOS exporter truncates `key_id` to `ZSTANZAID[:17]`). An exact `key_id` match
  always wins a prefix collision.
- **Chains resolve in one pass** because replies are walked in timestamp order.
- **Not in `analyze.sh`**, which feeds `disentangle.py`: That step re-groups a
  day-thread's messages wholesale and would scramble a cross-day move. The live
  sync runs `refine_scoped.sh` seconds later, so a reply still lands within one
  sync. The phone path waits for the nightly refine, as disentangle and merge
  already do.

### 6. Min thread size: The thin tail is kept, but not clustered (deterministic)
Applied to the **final merged thread**: Threads with **< `TOPIC_MIN_MSGS` (5)**
messages are excluded from topic clustering, and from nothing else. They still
list, drill in, carry triage marks and answer search. A 2-message fragment has a
vector, but not enough content for it to mean anything: It lands wherever, drags
centroids and dilutes labels. Cheap, retunable knob (`cluster_threads.py`). No new
LLM calls (disentanglement is cached).

**This step used to *dissolve* the tail**: Set `thread_id = NULL` on its
messages, on the reasoning that an "other" thread is a semantic junk drawer. The
reasoning held for clustering and failed everywhere else: A threaded chat's UI
renders threads and nothing else, so a dissolved message was unreachable by
browsing while still being counted on its chat card (`chat_stats` counts
messages, not threads). On 2026-08-02 that was **thousands of messages, under a
tenth of the in-scope corpus**, in one case hundreds in a single chat: Silently invisible, and a
*different* slice after every run, since the cut is re-derived. Holding the tail out
at the clustering step gets the same clean topic map without paying for it in
lost messages. `doctor.py` now asserts no in-scope visible message is threadless.

### 7. Topic clustering + labels (embeddings + LLM)
Cluster **thread** vectors → topics (as `cluster.py` does today, now over threads).
Label/summarize topics (and optionally threads) with Flash-Lite, cached in
`llm_artifacts`.

## Where each tool is used

- **Deterministic (no API):** scope filter, daily windowing, reply-graph edges,
  trivial-day shortcut, leader open/close bookkeeping, min-size topic gate, FTS.
- **LLM (Flash-Lite):** the two things only a language model does well,
  **disentangle** busy days, and **label/summarize** threads & topics. Plus a
  rare borderline-merge tiebreak.
- **Embeddings (thread-level):** **link** day-threads across days, **cluster**
  threads into topics, power semantic retrieval.

## Batch vs interactive

- **Backfill → Batch API** (−50%, one job over thousands of calls often finishes faster
  than sequential interactive, latency-insensitive).
- **Daily delta → interactive** (1-10 calls, seconds, cents, same-day freshness,
  no async machinery). LLM layer keeps a flag to flip daily to batch if a uniform
  code path is preferred (cost: Up-to-hours latency / 2-phase orchestration).

## Cost (incremental, per repo CLAUDE.md rule)

- **Disentanglement backfill** (thousands of busy in-scope days, ~1.2k in + ~0.35k out
  tokens each): **cents on Batch Flash-Lite**, a bit more interactive. Under
  the confirmation threshold.
- **Thread embeddings:** a few thousand threads × a few hundred tokens →
  cents.
- **Topic labels:** as today (cents).
- **Daily delta:** cents.
- Per-message embeddings backfill (over an hour, under a dollar) is **eliminated**: We embed
  threads, not messages.

## API limits (reference)
Gemini Developer API (`embed_content`, *not* Vertex `predict`=1/req): 2,048 input
tokens/text, batch=100. Flash-Lite $0.10/$0.40 (Batch $0.05/$0.20), Flash
$0.30/$2.50. We are latency-bound, not rate-bound.

## Phasing (each phase shippable)

- **Phase A: Deterministic threading + scope (no API, reversible).** ✅ *data
  layer shipped.* `migrate.py` (additive schema migration + FTS backfill),
  `scope.py` (`chats.in_scope` + `n_participants`), `thread.py` (daily windowing →
  `threads` + `messages.thread_id`), FTS5 over all chats.
  - *Shipped simpler than first sketched:* every in-scope chat-day becomes **one
    thread**: No reply-graph splitting or trivial-day shortcut yet. Reply-graph
    coverage is only ~5.6%, and under-splitting is the safe direction (Phase C's
    LLM disentangler splits, Phase B's merge rejoins). Coarse but never wrong.
  - *Deferred to later phases:* the <5-msg tail dissolve (belongs after the Phase
    B merge, since merging changes final thread sizes). The >150-msg size-guard
    sub-split was deferred here too, and has since been rejected outright: See
    step 2.
  - *Remaining in Phase A:* wire the app/API to browse threads for large groups.
  - *On the live DB:* dozens of in-scope chats, thousands of day-window threads, tens of
    thousands of messages threaded, FTS over all messages.
- **Phase B: Thread embeddings + leader merge + topic re-cluster.** ✅ *shipped.*
  `embed_threads.py` (one vector/thread), `merge_threads.py` (online leader
  merge, span bounded by the leader's origin to avoid snowballing, it also
  dissolved the <5-msg tail until 2026-08-02: See §6), `cluster_threads.py`
  (thread vectors → `thread_kmeans` topics +
  labels). `refine.sh` orchestrates the paid pass (thread → disentangle → embed →
  merge → embed → summarize → cluster), idempotent via a day-thread reset. App
  drills topic → threads → messages.
  - *Defaults tuned on the corpus:* merge W=7 days / τ=0.85 cosine, validated by
    inspection (e.g. a several-hundred-message, week-long trip thread is one coherent
    conversation, no thread exceeds the 7-day origin bound → no snowballing).
- **Phase C: LLM disentanglement (Flash-Lite)** for busy days. ✅ *shipped.*
  `disentangle.py` splits `daywindow` threads with ≥11 msgs into one
  `llm_disentangle` thread per parallel conversation. Runs before embed/merge in
  `refine.sh` so the finer threads are what get embedded and stitched. Output
  cached in `llm_artifacts` by the day's content hash → re-runs free unless a day
  changed. Concurrent workers make the LLM calls. The main thread applies splits.
  - *On the live DB (full A+B+C backfill):* about a thousand busy days → thousands of sub-threads.
    After merge/dissolve, **thousands of threads (about a third merged), a few
    dozen topics**. Cents of Gemini, one-time. Integrity + FK clean, 0 orphans.
  - *Learnings:* (1) a repeat `refine.sh` hit an FK crash, merge deleted loser/
    dissolved threads but left dangling `thread_topics` rows from a prior run's
    cluster. Fixed by deleting `thread_topics` alongside `thread_embeddings` at
    both delete sites. (2) `thread.py`'s reset sweeps orphan `thread_embeddings`,
    so each `refine.sh` re-embeds from scratch (cents). A content-addressed
    embedding cache (hash-keyed, no FK to `threads`) would make it free but is
    only worth it if refine runs frequently: Deferred.
- **Phase D: Semantic search** (embedding-based thread retrieval, reusing the
  thread vectors). ✅ *shipped.* `GET /api/search/semantic` embeds the query with
  the same model + CLUSTERING task type the threads use, cosine-ranks against the
  thread-vector matrix (numpy, cached in app state, reloaded when the embedding
  count changes), and returns whole threads with a match score. The web Search
  page has a Keyword/Semantic toggle. Cost is ~one tiny embed call per query.
  - *Known limitation:* CLUSTERING task-type vectors compress cosine into a narrow
    high band (~0.77-0.87), so scores don't spread much and a little noise creeps
    in below the top hits. Re-embedding threads as RETRIEVAL_DOCUMENT + querying
    as RETRIEVAL_QUERY would separate them better: Tracked in
    a private quality note.
  - **Native threaded replies** (ground-truth boundaries from a future exporter)
    was **deprioritized to optional future work**: LLM disentanglement already
    recovers conversation boundaries well, so the marginal value is low.
    **Reopened 2026-08-31** as a private quality note. Both premises were wrong: No future
    exporter is needed (`messages.reply_key_id` is already populated), and
    disentanglement does not recover these boundaries, because it only runs on
    days of >= `DISENTANGLE_MIN_MSGS` messages and never looks across days.

- **Phase E: Reply-edge threading (deterministic, no API).** ✅ *built
  2026-08-31, `reply_threads.py`.* A reply is moved into the thread of the
  message it answers, after the merge. Closes the gap this document already
  described in step 3 and never shipped there. Sized before building: 13.3% of
  in-scope replies sat in a different thread from their parent, one in seven,
  and a third of those less than an hour apart. Two thirds are cross-day merge
  misses and a third are `disentangle.py` tearing an exchange apart inside one
  day (a gap of seconds between a statement and its reply, split into two
  threads). Pipeline step 5b above has the bounds and the lookup order.
  Full detail in a private quality note.

- **Post-D polish.** ✅ *shipped.*
  - **Thread summaries**: `summarize_threads.py` writes a ≤12-word gist to
    `threads.summary` for **every in-scope thread** (`SUMMARY_MIN_MSGS`=1, cached
    in `llm_artifacts`). It shipped as a >= 15-message gate (about a thousand threads, cents
    one-time Flash-Lite) and dropped to 1 on 2026-07-06 (de8310f): A card that is a
    summary on some threads and a raw preview on others reads worse than a
    consistent one, and a summary costs a fraction of a cent. Shown on the
    thread card + top of the drill-down, and fed to the topic labeler
    (`cluster_threads.representatives()` prefers `summary` → `label` → opening
    message), which visibly sharpened labels (a vague catch-all label became
    a specific one). `refine.sh` runs it after merge, before cluster.
    - **Also runs in `analyze.sh` (2026-07-23).** The app displays **day-threads**,
      which `thread.py` rebuilds on every sync, so summaries must be (re)applied
      there too: Else a recently-active chat shows no summary between the nightly
      refines. (Only ~11 of 72 in-scope chats are active on a given day, but those
      are exactly the ones you're looking at, so the gap was very visible.) It's
      the one paid step in the otherwise-free `analyze`: Cheapest Gemini pass
      (Flash-Lite), CACHED by content-hash so it only spends on new/changed threads,
      `--chats`-scoped to the synced chats, and with no API key it applies cache
      hits only. `analyze` summarizes the **day-thread** shape. `refine` summarizes
      the post-merge **merged** shape. Both share the one `llm_artifacts` cache
      keyed by thread content-hash, so a shape summarized by one pass is reused by
      the other for free (a day-thread that survives merge unchanged is never
      re-summarized).
    - **When this two-place summarize could collapse to one.** The *only* reason
      `refine` still summarizes is the topic labeler: `cluster_threads`
      (`representatives()`) digests each topic's merged-thread gists. If the Topics
      feature is dropped (undecided as of 2026-07-23), drop `summarize_threads` from
      `refine.sh` and summarize only day-threads in `analyze`: A single summarize
      path, no merged-shape summaries needed. If Topics stays but one pass is still
      wanted, teach `cluster_threads` to label a topic from its members' day-thread
      gists instead of a merged summary.
  - **Content-addressed embedding cache**: `embedding_cache(content_hash, model,
    dim, vector)`, keyed by text hash (no FK to `threads`), so it survives
    `thread.py`'s orphan-embedding sweep. `embed_threads.py` reads it before
    calling Gemini and writes through on every embed. `migrate.py` seeds it from
    existing `thread_embeddings`. Net: Re-running `refine.sh` over unchanged days
    re-embeds nothing (was cents per run).
  - **Importance signal dropped (2026-07-07)**: An earlier `importance_threads.py`
    scored threads and gated a `/api/topics?min_important` filler filter. *Finding
    that killed it:* cluster **coherence** (avg cosine to centroid) anti-correlated
    with usefulness: Filler (greetings, emoji reactions) formed the *tightest*
    clusters while valuable diverse themes (technical or financial ones) scored
    lowest, so a coherence-derived score actively demoted the good topics, and
    plain size/recency sorting proved more useful. The `importance` table +
    `threads.importance*` columns, the score script, and the filter/toggle were all
    removed. `/api/topics` now just sorts by size or recency, and `migrate.py` drops
    the retired schema from older DBs.
  - **Legacy per-message layer removed**: Dropped the `embeddings` and
    `message_topics` tables + `minibatch_kmeans` topic rows (unthread.db
    697 MB → 94 MB). `embed.py`/`cluster.py` stay as helper libraries only
    (`_embed_batch`, label helpers). `/api/health` now reports `thread_embeddings`.
- **Scoped refine on the live sync path (2026-08-02).** Every sync re-cuts the
  touched chats to day-windows (`analyze.sh --chats`), but disentangle + merge ran
  only in the nightly `refine.sh`, so the chats being *actively used* always
  showed the coarsest threading (16 of the 19 most recent threads were raw
  `daywindow`), and a single incoming message visibly collapsed a chat's merged
  threads back to day lumps until 3am. Fix: `disentangle.py` and
  `merge_threads.py` gained `--chats` (exact, since neither crosses chats: Merge
  leaders are per chat, and its "already merged" precondition guard is scoped the
  same way so other chats' merged threads don't block a scoped run), and
  `refine_scoped.sh` (successor of `embed_scoped.sh`) runs
  disentangle → embed → merge → embed → summarize for just the touched chats
  right after each sync. Cost stays sub-cent: Disentangle only calls the LLM for
  a changed busy day (~20 busy chat-days/month in this corpus). Everything else
  is content-hash cached. Topic clustering stays nightly: K-means needs the
  whole corpus.
- **Per-chat gate on the nightly refine (2026-08-02).** With the sync path
  keeping active chats refined, the nightly `refine.sh --if-changed` was re-cutting
  all thousands of in-scope chat-days to redeem a few dozen that moved. `refine_gate.py` records
  each chat's message signature (count + newest `ingested_at`) in
  `refine_chat_sigs` after a successful run and names the changed ones on the next.
  The whole thread→summarize chain then runs `--chats` on just those, clustering
  still corpus-wide. A chat also counts as changed when it is in scope with no
  threads (just entered) or out of scope with threads (just left), so
  `thread.py`'s scoped sweep still runs. The signature snapshot is taken BEFORE
  the run and written only on success, so a sync landing mid-refine is never
  marked processed. Saves no API spend (those steps were cache hits): The point
  is that the nightly no longer rewrites `thread_id` on tens of thousands of messages while the
  server is serving, which is the write-lock contention pattern in
  docs/query-performance.md. A bare `refine.sh` (i.e. `ut refine --full`) is still
  a full unscoped pass, and is the escape hatch after retuning τ / window /
  day-cut.
- **Reader-flagged bad cuts (2026-08-08).** `f` in the thread view (or the Flag
  button under the messages) files a complaint about the cut on screen: Two
  conversations in one thread, one split across several, replies on the wrong
  parent. `POST /api/threads/{id}/flag` writes it to `thread_flags` with the
  reason and a JSON snapshot of the thread's message ids. The snapshot is the
  whole point: Threads are re-cut on every run, so a flag that only pointed at a
  `thread_id` would describe a different set of messages by the time anyone read
  it. Nothing in the app reads these back. They are input for tuning τ / the day
  cut / the disentangle prompt. Read them with `ut sql`:
  `SELECT created_at, chat_id, label, reason FROM thread_flags ORDER BY id DESC`.
