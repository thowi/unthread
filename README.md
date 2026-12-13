# unthread

A private app that works with WhatsApp, over my own conversations: The **live
feed** of every chat, on top of the **full archive** behind it: Threaded,
searchable, triageable.

The project is not affiliated with, endorsed by or sponsored by WhatsApp or Meta.

Two sources feed one database, deduped onto the same rows so a chat reads as one
continuous history (see [`db/schema.sql`](db/schema.sql)):

- **[`bridge/`](bridge/)**: A headless linked device (whatsmeow) streaming
  messages, WhatsApp-native unread, reactions, delivery/read receipts and group
  metadata as they happen, and sending replies/reactions back out. This is what
  makes the app **current**: A new message lands within a flush interval and the
  server pushes open tabs a refetch over SSE, so nothing polls.
- **the iPhone backup (retired)**: A one-time bootstrap of the history from
  before the bridge went live. It no longer runs and never will again, so the
  bridge is the only source: Anything it fails to hand to the server is lost
  for good. The flow below is kept for reference only.

So the app is used live, not just read back. The pipeline below (threading,
clustering, summaries) is the layer on top of that feed, not the point of it.

## Backup flow (one command, over WiFi)

[`backup_and_extract.sh`](backup_and_extract.sh) does the whole thing: No
Finder, nothing plugged in:

1. Backs up the iPhone **over WiFi** via `idevicebackup2 -n` (incremental after
   the first run) into `~/Backup/iPhone/<UDID>`.
2. Runs [`whatsapp-chat-exporter`](https://github.com/KnugiHK/WhatsApp-Chat-Exporter)
   to extract WhatsApp into `~/My Drive/Backup/WhatsApp` as **per-chat JSON**
   (in `result/`) plus media: JSON is the canonical format for analysis
   (see the plan).

```sh
brew install libimobiledevice          # one-time
./backup_and_extract.sh                 # back up + extract now
```

It pops a **"Back up now?"** prompt on the Mac **first**: That's your cue to
**unlock the phone and keep it awake**, and only then checks the phone is
reachable and starts. (The phone is asleep most of the time, so prompting first
is what gives you the chance to wake it, probing first would just find it asleep
and give up.) WiFi backup aborts (`mobilebackup2 -4`) if the screen locks
mid-transfer. Use `-y` to skip the prompt for non-interactive runs.

The backup is **incremental**: `idevicebackup2` keeps a single Apple-format
backup in `~/Backup/iPhone/<UDID>` and updates it in place (like Finder), so
there's only ever one copy: No growing pile of dated backups to prune.

Paths are flags (`-b` backup dir, `-o` output dir, `-u` UDID). Run `-h` for all.

### No schedule

The launchd agent that fired it through the day was retired 2026-08-23. As of
2026-11-18 the backup is dead for good: It was the bootstrap before the bridge
worked, and it will not run again. Nothing fills a gap the bridge leaves.

## Requirements

- WiFi sync enabled in Finder ("Show this iPhone when on Wi-Fi") and the Mac
  already trusted by the phone (one-time).
- The phone **unlocked and kept awake** during the backup (charger helps),
  otherwise the WiFi transfer aborts partway.
- `libimobiledevice` (Homebrew) and `uv`/`uvx`.

## Goal

Seamless backup + extraction (done: See above), a live feed alongside it (done,
the bridge), and on top of both: Thread the messages, cluster them into topics,
and browse/search/triage them in a web app.

## Analysis pipeline

Two commands, both idempotent and resumable. Needs `GEMINI_API_KEY` in a
gitignored `.env` (paid tier recommended: Free tier throttles embeddings hard).

```bash
uv sync                       # install deps (ingest.py is stdlib-only)
./analyze.sh                  # ingest → threads → summarize → media cache
                              #   (free except summarize: cents, cached)
./refine.sh                   # PAID (cents): disentangle → embed → merge →
                              #   summarize → topics (see "Refinement" below)
```

The **thread → topic** model replaced the first-cut per-message clustering: We
embed and cluster *threads*, not individual messages, so the old per-message
`embeddings`/`message_topics` tables (and `embed.py --paid` / `cluster.py` as
standalone steps) are gone. `embed.py` was deleted. Its shared Gemini call now
lives in `genai_embed.py` (`_embed_batch`), and `cluster.py` remains only as a
helper library (label helpers) for the thread-level scripts. See
[docs/threading-design.md](docs/threading-design.md).

`unthread.db` is the canonical store (schema: [db/schema.sql](db/schema.sql)),
upsert-only so it preserves messages later deleted on the phone.

### Threading (Phase A: Deterministic, no API)

Groups messages into **threads** (time-bounded in-chat exchanges) that roll up
into **topics**, but only for large group chats: See the full plan in
[docs/threading-design.md](docs/threading-design.md). These steps are
deterministic, cost nothing, and are fully reversible:

```bash
uv run migrate.py             # one-time: bring an existing DB up to schema.sql
uv run scope.py               # flag chats with >=10 distinct speakers as in_scope
uv run thread.py              # one thread per in-scope chat-day (THREAD_TZ, 04:00 cut)
```

`migrate.py` reconciles an existing DB to `db/schema.sql`: It adds new columns
(`chats.in_scope/n_participants`, `messages.thread_id`, the `threads`/`thread_*`
tables, an FTS5 index over all chats) and drops explicitly-retired ones (e.g. the
`importance` table + `threads.importance*` columns, removed 2026-07-07). It never
touches raw message rows or cached embeddings. A freshly ingested DB already has
the current schema, so `migrate.py` is only for DBs created before these landed. Out-of-scope chats keep everything and stay
full-text searchable (`messages_fts`), they just get no threads.

[`analyze.sh`](analyze.sh) chains these steps (`migrate → ingest → contacts →
scope → thread → summarize → cache_media → prune_media`) into one idempotent
command: What the daily backup runs, and handy to re-run by hand. Everything in
it is free and deterministic except `summarize`, which calls `SUMMARY_MODEL`
(content-hash cached, so only new/changed day-threads spend: Cents at most):

```bash
./analyze.sh                              # repo DB + default export dir
./analyze.sh --source DIR --db PATH       # overrides for both
```

### Media cache (free, part of `analyze.sh`)

The app doesn't serve media straight from the ~2GB extracted backup tree
(`MEDIA_ROOT`): That tree can be pruned or moved. Instead
[`cache_media.py`](cache_media.py) transcodes each in-scope attachment into a
small, self-contained **preview-quality** copy under `config.MEDIA_CACHE_DIR`
(`media/`): Images → WebP (long edge ≤ `MEDIA_PREVIEW_MAX_PX`), video → H.264
mp4 (`MEDIA_VIDEO_HEIGHT`), audio copied as-is. The server serves from that cache
first and only falls back to `MEDIA_ROOT` on a miss. Both are recorded in the
`media_cache` table. It's idempotent (already-cached msg_ids are skipped) and
rebuildable.

Retention is a single window: `MEDIA_MAX_AGE_DAYS` (default **365**). `cache_media.py`
won't cache anything older, and [`prune_media.py`](prune_media.py) deletes cached
files whose message has since aged past it, so the cache can't balloon over time.
The app shows a "Media removed (older than 1 year)" placeholder for aged-out
attachments rather than a broken image. Both run automatically as the last two
steps of `analyze.sh`. Run either by hand with `--dry-run` to preview:

```bash
uv run cache_media.py --dry-run           # what would be transcoded
uv run prune_media.py --dry-run           # what would be purged
```

### Refinement (Phase B/C: Paid, periodic)

[`refine.sh`](refine.sh) turns the coarse day-window threads into **merged
threads + topics** using Gemini embeddings and labels (a few cents per run,
embeddings are incremental/cached, LLM outputs cached in `llm_artifacts`):

```bash
./refine.sh                               # disentangle → embed → merge → re-embed → summarize → cluster
./refine.sh --db PATH --no-paid           # overrides; --no-paid = free-tier throttle
```

It first **disentangles** busy day-threads (≥11 messages) into their parallel
conversations with an LLM (Phase C: A busy day interleaves RSVPs, logistics, a
payment request…), then embeds one vector per thread, stitches cross-day
continuations into longer-running threads (bounded to a 7-day span so nothing
snowballs), and clusters the thread vectors into topics: All but the <5-message
tail, which stays listable but is too thin to place on the topic map. It resets
to day-threads first and caches every LLM call by the day's
content hash, so it's idempotent and free to re-run unless a day changed. It is
**not** in the daily job: Run it by hand (or on a slower cadence) so the API
spend stays visible. In between, each live sync keeps its touched chats fully
refined for cents: `analyze.sh --chats` re-cuts them and `refine_scoped.sh`
re-runs the disentangle/merge/embed/summarize chain for just those chats.

## Web app

```bash
UNTHREAD_REQUIRE_AUTH=0 uv run uvicorn server:app --port 8770  # FastAPI backend (+ serves built SPA)
cd web && npm install && npm run dev     # React/Mantine dev server on :5173
```

The backend requires the Google login by default and refuses to start without
`GOOGLE_OAUTH_CLIENT_ID/SECRET` and `OPERATOR_EMAIL`.
`UNTHREAD_REQUIRE_AUTH=0` opts out for local dev (also fine in `.env`): Every
route is then open, so never set it on a reachable host.

Browse chats and interests, drill into threads (each with a one-line gist and a
length-adaptive recap), see the most active participants, view inline media, and
mark threads read/archived. Search spans all chats, by words and by meaning at
once, and a model re-ranks the matches (`search.py`). For a
single served bundle: `cd web && npm run build`, then just run the backend.

With the bridge linked it also works as a live client: New messages arrive
without a reload (SSE, no polling), WhatsApp's own unread badges carry over, and
you can reply, quote-reply and react from the app (`a` / `r` / `q`: See
[docs/wa-send.md](docs/wa-send.md)). Your own messages carry WhatsApp's ✓✓ ticks,
from receipts captured live: Messages sent before the bridge existed have no
receipts anywhere to recover, so they show no ticks rather than a wrong one.

## Private data guard

A pre-commit hook blocks secrets and private data in the lines a commit adds.
CI runs the same checks ([`leak-check.yml`](.github/workflows/leak-check.yml)).
Set it up once per clone:

```sh
brew install gitleaks
ln -s ../../.githooks/pre-commit .git/hooks/pre-commit
```

The hook runs `gitleaks` (secrets), then
[`check_private_data.py`](check_private_data.py), which blocks phone numbers,
WhatsApp ids (`@s.whatsapp.net`, `@lid`, `@g.us`, …), group ids and LID-length
digit runs.

- **Fakes:** Put `00000` (or a run of 5 or more of the same digit) in every fake
  number or id, e.g. `41780000099@s.whatsapp.net`. Those pass. Exact older
  fakes live in `.private-data-allow`.
- **Not private:** Add the marker `private-data-ok` anywhere on the line.
- **Names:** Put real contact and group names in a gitignored `.private-names`
  file in the repo root, one per line (`#` for comments). The hook then blocks
  them too, case-insensitive, whole word.

## Repo contents

- `backup_and_extract.sh`: One-command WiFi backup + WhatsApp extraction.
- `ingest.py`: Ingest per-chat JSON into the normalized store.
- `genai_embed.py`, the shared Gemini embedding call (`_embed_batch`: Retry
  ladder + usage accounting), used by `embed_threads.py`, `search_index.py` and
  the search endpoint.
- `search.py`, `search_index.py`: Search over passages of every chat. The index
  is built nightly (first step of `refine.sh`), FTS covers what is newer.
- `cluster.py`: DEPRECATED per-message clustering. Kept only as a helper library
  (label helpers) for the thread-level scripts below.
- `migrate.py`, `scope.py`, `thread.py`: Deterministic threading layer (Phase A).
- `embed_threads.py`, `merge_threads.py`, `cluster_threads.py`: Thread
  embeddings (content-addressed cache), cross-day merge, and topics (Phase B).
- `disentangle.py`: LLM split of busy day-threads into parallel conversations
  (Phase C), cached in `llm_artifacts`.
- `summarize_threads.py`: LLM gist + length-adaptive recap per thread (one call,
  cached in `llm_artifacts`). Sharpens thread cards and topic labels.
- `contacts.py`: Resolves sender LIDs/numbers to real names from the iPhone
  backup's own WhatsApp DBs (ChatStorage/ContactsV2) into the `contacts` table.
- `cache_media.py`: Transcode in-scope media into the local preview cache
  (WebP/H.264, capped at `MEDIA_PREVIEW_MAX_PX`). Free, idempotent.
- `prune_media.py`: Delete cached media older than `MEDIA_MAX_AGE_DAYS` (1 year).
- `analyze.sh`: Free daily pass (migrate → ingest → contacts → scope → thread →
  cache_media → prune_media).
- `refine.sh`: Paid periodic pass (disentangle → embed → merge → re-embed → summarize → topics).
- `config.py`, `rate_limit.py`, `genai_usage.py`, `genai_budget.py`,
  `genai_json.py`: Gemini helpers (rate limiting, cost tracking, and lenient
  JSON parsing that tolerates the trailing data flash-lite sometimes emits),
  mirroring `~/Code/news`.
- `server.py`, `api/`, `web/`: FastAPI backend + React/Mantine frontend.
- `bridge/`, the headless linked-device sidecar (Go/whatsmeow): Live capture,
  send, read-state write-back, ban tripwire. See [`bridge/README.md`](bridge/README.md).
- `doctor.py`: Read-only invariant check over the DB (`ut doctor`). Safe on prod.
- `check_private_data.py`, `.githooks/pre-commit`: The private data guard (see
  above).
- `bin/ut`: One-command VPS ops from the Mac (`ut deploy`, plus `analyze` /
  `refine` / `backup` / `logs` / `status` / `health` / `units` / `feedback`). It
  reads the SSH target and URL from `~/.config/unthread/ut.env` (see `ut
  help`). See [`docs/deployment-vps.md`](docs/deployment-vps.md).
- `db/schema.sql`: Normalized SQLite schema.
- `docs/threading-design.md`: threads/topics redesign + phasing.
- `docs/query-performance.md`: Why the chat list was slow, what was done, and
  the options that were measured and rejected.

> **Note:** This repo contains only tooling. No WhatsApp data, backups, or
> personal content are committed (see `.gitignore`).

## License

MIT, see [`LICENSE`](LICENSE). The `bridge/` folder links the GPL-3.0
`go.mau.fi/libsignal`, so it is GPL-3.0, see [`bridge/LICENSE`](bridge/LICENSE).
Third-party notices are in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
