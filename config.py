"""Config + .env loader for the unthread analysis pipeline.

Mirrors ~/Code/news/config.py: Loads .env at import time (without overriding
already-set env vars) and holds the Gemini embedding settings + price table the
cost accounting (genai_usage) reads from.
"""
from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "unthread.db"

# How long a writer waits for the write lock before giving up (SQLite's
# busy_timeout). The pipeline runs OUT OF PROCESS: A wa-web sync shells out to
# analyze.sh, whose re-thread holds the write lock for many seconds, so the
# server is routinely a second writer. Python's 5s default was not enough: On
# 2026-07-31 three archive clicks in a row returned 500 "database is locked"
# while a scoped analyze ran, and the action_log insert meant to record the
# failure was locked out too, so the audit trail showed nothing. Waiting is the
# right behaviour for a single-user app. A slow archive beats a failed one.
DB_BUSY_TIMEOUT_S = 30

# Root of the extracted WhatsApp media tree (produced by backup_and_extract.sh:
# the exporter drops per-domain media folders here alongside the per-chat JSON).
# A message's file lives at MEDIA_ROOT / chats.media_base / messages.media_path.
# The server serves images/video from here. Override for a different export dir.
MEDIA_ROOT = Path(
    os.path.expanduser(os.environ.get("UNTHREAD_MEDIA_ROOT", "~/My Drive/Backup/WhatsApp"))
)

# Local, gitignored cache of preview-quality media (cache_media.py). Once
# populated the app serves from here and no longer needs MEDIA_ROOT, so the big
# extracted backup tree can be pruned/moved. Images -> WebP capped at
# MEDIA_PREVIEW_MAX_PX on the long edge at MEDIA_WEBP_QUALITY. Videos -> 480p
# H.264. Audio copied as-is (already small/compressed).
# 960px matches the app's 480px display at 2x retina, so it's pixel-perfect with
# no visible loss while ~halving the footprint vs 1280. Method 6 is the slower/
# smaller WebP encoder pass.
MEDIA_CACHE_DIR = Path(
    os.path.expanduser(os.environ.get("UNTHREAD_MEDIA_CACHE", str(HERE / "media")))
)
MEDIA_PREVIEW_MAX_PX = int(os.environ.get("MEDIA_PREVIEW_MAX_PX", "960"))
MEDIA_WEBP_QUALITY = int(os.environ.get("MEDIA_WEBP_QUALITY", "65"))
MEDIA_WEBP_METHOD = int(os.environ.get("MEDIA_WEBP_METHOD", "6"))
MEDIA_VIDEO_HEIGHT = int(os.environ.get("MEDIA_VIDEO_HEIGHT", "480"))
# Media older than this is not cached, gets purged by prune_media.py, and the app
# shows a "removed (too old)" placeholder instead of serving it: A simple bound
# so the cache doesn't balloon over the years.
MEDIA_MAX_AGE_DAYS = int(os.environ.get("MEDIA_MAX_AGE_DAYS", "365"))

# Cap on media bytes accepted on the live wa-web path (PR4). The bridge can cheaply
# fetch small decrypted blobs (photos, stickers, voice notes).
# Anything larger (video, big documents) is left to the phone backfill and
# shows the "available after a full phone backup" placeholder. 10 MB covers the vast
# majority of images/audio while bounding the per-sync transfer + the preview cache.
MEDIA_WA_WEB_MAX_BYTES = int(os.environ.get("MEDIA_WA_WEB_MAX_BYTES", str(10 * 1024 * 1024)))

# Outbound images (paste-to-send). The bytes are parked under this directory
# until the bridge has fetched and sent them, then deleted on the ack, so it
# holds seconds of traffic, not an archive, and nothing prunes it on a timer.
# Kept beside the preview cache because that is already the writable media path
# the service user owns.
SEND_OUTBOX_DIR = MEDIA_CACHE_DIR / "outbox"

# Deliberately under MEDIA_WA_WEB_MAX_BYTES: The same bytes come back through the
# bridge's media PUT after the send, so an image this side accepts has to be one
# that side will store, or a picture you sent would be missing from your own
# archive.
SEND_IMAGE_MAX_BYTES = int(os.environ.get("SEND_IMAGE_MAX_BYTES", str(8 * 1024 * 1024)))

# WhatsApp ships a small JPEG with an image message so the recipient sees
# something before the download finishes. Its own clients use roughly this.
SEND_THUMB_PX = int(os.environ.get("SEND_THUMB_PX", "200"))
SEND_THUMB_QUALITY = int(os.environ.get("SEND_THUMB_QUALITY", "50"))


def load_dotenv(path: Path = HERE / ".env") -> None:
    """Minimal KEY=VALUE loader. Does not override already-set env vars."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


# Load .env at import time so downstream modules see env vars immediately.
load_dotenv()


def api_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def openai_api_key() -> str | None:
    return os.environ.get("OPENAI_API_KEY")


def anthropic_api_key() -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY")


# An identity-linked Anthropic key is scoped to a workspace and the API rejects
# a request that does not name one. A plain org key needs no such header, so
# this stays optional.
def anthropic_workspace_id() -> str | None:
    return os.environ.get("ANTHROPIC_WORKSPACE_ID")


# ----------------------------------------------------------------- embeddings --
# Same model/task/dim as news so the two corpora live in compatible subspaces.
# CLUSTERING task type is the right hint: Our downstream goal is topic clustering.
EMBED_MODEL: str = "gemini-embedding-001"
EMBED_TASK_TYPE: str = "CLUSTERING"
EMBED_DIM: int = 768                 # Matryoshka-truncated output
EMBED_BATCH_SIZE: int = 100
EMBED_RPM: int = int(os.environ.get("EMBED_RPM", "90"))  # safe under free-tier cap
# Worker threads for the UNTHROTTLED paid/backfill path (embed.py --paid). Embed
# calls are I/O-bound (~3s round-trip each), so N concurrent calls give ~N×
# throughput: We're latency-bound, not rate-bound, far under the paid RPM/TPM
# cap. Mirrors news' EMBED_KEYWORDS_CONCURRENCY. The free-tier path stays
# sequential + RPM-throttled.
EMBED_CONCURRENCY: int = int(os.environ.get("EMBED_CONCURRENCY", "8"))
# gemini-embedding-001 accepts ~2048 input tokens. Cap chars well under that so a
# pathologically long message can't fail a whole batch.
EMBED_MAX_CHARS: int = 8000

GENAI_TIMEOUT_SEC: int = 120

# --------------------------------------------------------------------- search --
# Search runs over PASSAGES: A stretch of one chat's conversation, cut where it
# goes quiet for SEARCH_GAP_S or grows past the caps. Every chat is indexed, not
# only the in-scope groups that get threads: A 1:1 is where most of what anyone
# wants to find again was said. See search.py.
SEARCH_GAP_S: int = 2 * 3600
SEARCH_MAX_MSGS: int = 25
SEARCH_MAX_CHARS: int = 3000
# Gemini's retrieval task types, a DOCUMENT for each passage and a QUERY for
# what is typed: Asymmetric on purpose, a question does not read like the
# answer. The thread vectors keep CLUSTERING, which is what they are for.
SEARCH_DOC_TASK: str = "RETRIEVAL_DOCUMENT"
SEARCH_QUERY_TASK: str = "RETRIEVAL_QUERY"
# How many merged candidates the re-ranker reads, and which model reads them.
SEARCH_RERANK_N: int = 30
SEARCH_RERANK_MODEL: str = os.environ.get("SEARCH_RERANK_MODEL", "gpt-6-luna")

# Which model answers questions about a thread (thread_qa.py). A question about
# the longest thread is ~12k input tokens, so about $0.001 on gpt-6-luna.
THREAD_QA_MODEL: str = os.environ.get("THREAD_QA_MODEL", "gpt-6-luna")

# Which model answers questions about the whole archive (ask.py): One answer
# over ~30 passages, about $0.004 a question. Effort "low" answered as well as
# the default in 2.4s instead of 4.5s (output/evals/ask-speed-2026-11-11/).
# luna refuses "minimal". Empty means the model's default.
ASK_MODEL: str = os.environ.get("ASK_MODEL", "gpt-6-luna")
ASK_EFFORT: str = os.environ.get("ASK_EFFORT", "low")

# Which model turns the question into search queries first, and how hard it
# thinks: 0.84s against luna's 5.1s, same queries (same eval). The effort is
# per provider, so change both together.
ASK_REWRITE_MODEL: str = os.environ.get("ASK_REWRITE_MODEL", "gemini-3.1-flash-lite")
ASK_REWRITE_EFFORT: str = os.environ.get("ASK_REWRITE_EFFORT", "minimal")

# (input $/1M, output $/1M). Embeddings bill input only. Verify against each
# provider's pricing page. Only as accurate as this table.
#
# Checked against all three pricing pages on 2026-09-19. Two entries were wrong
# and both were wrong the SAME way, high: A model that got cheaper kept its old
# number, because nothing here re-reads the page. Every cost estimate in the
# repo runs through this table, so a stale row does not fail, it quietly
# overstates. Re-read the pages before trusting a comparison, not after.
PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-embedding-001": (0.15, 0.0),
    # Verified reachable on our key. Note the ids: The plain "gemini-3.1-pro"
    # and "gemini-3-flash" 404, only the -preview names resolve.
    "gemini-3-flash-preview": (0.50, 3.00),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    # Introductory pricing, both rise to (1.50, 7.50) on 2027-01-01. Sources
    # disagree on 3.7 (one lists 0.38/1.88): At our volume the gap is cents.
    "gemini-3.7-flash": (0.75, 3.75),
    "gemini-3.8-flash": (0.75, 3.75),
    "gpt-5.6-luna": (0.20, 1.20),   # after the 2026-07-30 cut, was (1.00, 6.00)
    "gpt-6-luna": (0.10, 0.50),   # OpenAI calls it permanent (2026-09-22)
    "gpt-5.6-terra": (2.00, 12.00),   # confirmed on OpenAI's page, 2026-09-19
    # Was (5.00, 30.00) here. OpenAI's page says 4.00/20.00 and calls it
    # promotional "at least through 2026-11-21", so this one can RISE.
    "gpt-5.6-sol": (4.00, 20.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-sonnet-5": (2.00, 10.00),  # was (3.00, 15.00) here: Sonnet 5 got cheaper
    "claude-opus-5": (5.00, 25.00),
    "claude-haiku-4-5-20251001": (1.00, 5.00),
}

# -------------------------------------------------------------------- scope --
# Only large group chats get expensive processing (disentangle/embed/cluster/
# label). 1:1s and small groups have no interleaved threads to untangle. We have
# no participant roster, so we proxy group size with distinct speakers
# (COUNT(DISTINCT sender) + 1 for me). Skews conservative: A tunable knob.
SCOPE_MIN_PARTICIPANTS: int = int(os.environ.get("SCOPE_MIN_PARTICIPANTS", "10"))

# -------------------------------------------------------------------- threads --
# Deterministic day-windowing (Phase A). Each in-scope chat's stream is cut into
# calendar days in this timezone at THREAD_DAY_CUT_HOUR (a genuinely quiet hour),
# and each chat-day becomes one thread. The cut is only a context window: The
# Phase B cross-day merge rejoins anything that straddles it, so the exact hour
# barely affects final quality.
THREAD_TZ: str = os.environ.get("THREAD_TZ", "UTC")
THREAD_DAY_CUT_HOUR: int = int(os.environ.get("THREAD_DAY_CUT_HOUR", "4"))

# Cross-day leader merge (Phase B): Online TDT over thread vectors, per chat.
# A day-thread merges into an "open leader" (a thread active within the last
# MERGE_WINDOW_DAYS) when their cosine similarity ≥ MERGE_SIM_THRESHOLD. Else it
# starts a new leader. The similarity gate (not recency alone) is what keeps a
# continuously-active group from snowballing into one mega-thread.
MERGE_WINDOW_DAYS: int = int(os.environ.get("MERGE_WINDOW_DAYS", "7"))
MERGE_SIM_THRESHOLD: float = float(os.environ.get("MERGE_SIM_THRESHOLD", "0.85"))

# The size below which a thread is too thin to be worth a TOPIC. Small threads are
# still threads (they list, they drill in, they are searchable) they are just
# left out of cross-chat clustering, where a 2-message fragment adds noise and no
# signal. This used to dissolve them instead (thread_id → NULL), which made those
# messages unreachable: A threaded chat's UI only renders threads, so ~8% of the
# corpus was counted on the chat card and shown nowhere. See docs/threading-design.md.
TOPIC_MIN_MSGS: int = int(os.environ.get("TOPIC_MIN_MSGS", "5"))

# LLM disentanglement (Phase C): Only BUSY day-threads (>= this many messages)
# get an LLM pass that splits interleaved parallel conversations into separate
# threads. Quiet days are left as a single thread. Results are cached in
# llm_artifacts by day-content hash, so re-runs are free. Flash-Lite is enough
# (inspected). Concurrency mirrors the embed backfill.
DISENTANGLE_MIN_MSGS: int = int(os.environ.get("DISENTANGLE_MIN_MSGS", "11"))
# Chosen by eval_disentangle over 99 busy days (2026-09-04), not by benchmark:
# all six candidates tied at ~2.7 groups a day, so this is decided on the axes
# that did separate. Luna is one of only three with no failed call, no duplicate
# assignment and full coverage, it has the steepest size/group slope of those
# three, and it is the one model that obeyed the "label in the thread's own
# language" rule that flash-lite ignores. The next fix here is prompt-side, so
# instruction-following is the trait worth buying.
#
# CONFIRMED 2026-09-19 against ground truth, which the run above did not have:
# `ut eval-checks` over the hand-judged checks scored luna 9/11, sonnet-5 8/11,
# 3.1-flash-lite 6/11, and 3.8-flash 5/11 with no usable cut at all on 2 of the
# 7 days. The published benchmarks rank those four in very nearly the opposite
# order (3.8-flash wins MMLU-Pro 90.2 to 86.0), so do not re-open this on a
# benchmark. Re-open it with eval_checks, which costs ~$0.02 a model.
#
# Price is not a reason to switch either: The whole line is ~$0.50/month here,
# and under $2 at any Flash-tier model. See PRICE_PER_1M.
#
# gpt-6-luna since 2026-09-26: 26/33 against luna 5.6's 24/33 over three runs
# each (`ut eval-checks ... 3`), at half the price. Its single run had lost 8 to
# 9, and that was noise: One cut per day cannot rank two models this close.
DISENTANGLE_MODEL: str = os.environ.get("DISENTANGLE_MODEL", "gpt-6-luna")
DISENTANGLE_CONCURRENCY: int = int(os.environ.get("DISENTANGLE_CONCURRENCY", "8"))
# v3: The group label follows the same spec as a summary gist (SUMMARY_MAX_WORDS,
# sentence case, the thread's own language), because a thread wears it as its
# title until the summary pass reaches it.
# v4: The splitting half, tuned on 45 days. Naming how a real day is shaped
# (topics resume, long threads drift) plus a size calibration. See the prompt.
# v5: Standalone messages get their own group, and a one-sender burst does not.
# Scored by reading the text, not by counting groups: See the prompt's comment.
DISENTANGLE_PROMPT_VER: str = "v5"  # v2: Clock, silence markers, reply refs

# ------------------------------------------------------------ thread summaries --
# Two summaries per in-scope thread, produced in ONE call (JSON with both
# fields, so the second field costs only a few extra output tokens):
#   gist: A <= SUMMARY_MAX_WORDS one-liner for the card + topic labeler.
#   recap, a scannable recap for the drill-down: Short labeled lines
#           (Issue:/Conclusion:, plus the detail labels that carry substance),
#           skipping the chatter.
# Every thread gets both (consistency beats saving a fraction of a cent). Cached
# in llm_artifacts by the thread's content hash, so re-runs are free unless the
# thread's messages changed. SUMMARY_MIN_MSGS stays a tunable floor (1 = all).
#
# The recap's length is NOT a constant: It grows with the thread (see
# summarize_threads._recap_budget). SUMMARY_RECAP_MAX_WORDS is the ceiling that
# growth runs into, for the longest threads only.
#
# gpt-6-luna since 2026-10-06: Picked 15 to 6 over flash-lite in a blind sheet
# of 30 threads, and flash-lite wrote 6 of them in the wrong language. Old
# summaries stay valid (summarize_threads._cached), so only new and changed
# threads get the new model.
SUMMARY_MODEL: str = os.environ.get("SUMMARY_MODEL", "gpt-6-luna")
SUMMARY_MIN_MSGS: int = int(os.environ.get("SUMMARY_MIN_MSGS", "1"))
SUMMARY_MAX_WORDS: int = int(os.environ.get("SUMMARY_MAX_WORDS", "12"))
SUMMARY_RECAP_MAX_WORDS: int = int(os.environ.get("SUMMARY_RECAP_MAX_WORDS", "280"))
# How much of a thread the model is shown. 8000 cut a 137-message thread off
# at message ~50, which is why long ones kept coming back "unresolved".
SUMMARY_MAX_CHARS: int = int(os.environ.get("SUMMARY_MAX_CHARS", "24000"))
SUMMARY_CONCURRENCY: int = int(os.environ.get("SUMMARY_CONCURRENCY", "8"))
SUMMARY_PROMPT_VER: str = "v4"  # v4: Recap length scales with the thread

# ---------------------------------------------------------- voice transcripts --
# A voice message read instead of listened to (app feedback #9). Two calls per
# message, not one: The first sends the audio and asks only for a transcript, the
# second summarizes that TEXT. Asking for both at once was tried and the model
# decides for itself whether a transcript is "long enough" to summarize, which it
# gets wrong (a 1450-word transcript came back with summary: null). Splitting
# gives the word floor to Python, where it is exact, and the text-only second
# call costs a fraction of a cent.
#
# Model: gemini-3.1-flash-lite, NOT the 2.5-flash-lite the rest of the pipeline
# uses. 2.5 is fine on short audio and loops on long: One 4.8-minute message ran
# past 32k output tokens without finishing, at 4x the price of the whole job.
# Measured 2026-09-20 over the real corpus: 442 files, 487 minutes, 70% under a
# minute, only 15 over five.
TRANSCRIBE_MODEL: str = os.environ.get("TRANSCRIBE_MODEL", "gemini-3.1-flash-lite")
TRANSCRIBE_CONCURRENCY: int = int(os.environ.get("TRANSCRIBE_CONCURRENCY", "4"))
# The summary is for deciding whether to listen, so a message you could have read
# in the time it takes to read a summary does not get one.
TRANSCRIBE_SUMMARY_MIN_WORDS: int = int(
    os.environ.get("TRANSCRIBE_SUMMARY_MIN_WORDS", "100"))
# One sentence per this many transcript words, between 1 and TRANSCRIBE_SUMMARY_
# MAX_SENTENCES. "The summary will grow with a longer message", from the request.
TRANSCRIBE_SUMMARY_WORDS_PER_SENTENCE: int = 120
TRANSCRIBE_SUMMARY_MAX_SENTENCES: int = 6
# Output ceiling, per second of audio. Speech runs ~3.5 tokens/second, so this is
# ~2.3x headroom and still cuts a loop off early: The 2.5-flash-lite loop above
# would have stopped at 2400 tokens instead of 32000.
TRANSCRIBE_TOKENS_PER_SEC: int = 8
# How far back a plain run reaches. A transcript is for a message you have not
# dealt with yet, so the archive's own history is not worth buying: Pass --all to
# transcribe it anyway. Every knob above is per-call, this one is per-run.
TRANSCRIBE_MAX_AGE_DAYS: int = int(os.environ.get("TRANSCRIBE_MAX_AGE_DAYS", "30"))
# v2: The transcript comes back in paragraphs, broken where the speaker pauses
# or changes point, and the summary as one key point per line. Both are for
# reading. V1 asked for neither and returned one block of up to 840 words
# (feedback 2026-09-21).
# v3: The same two shapes, asked for in the SCHEMA as lists instead of in prose.
# V2 asked in prose while the schema still said "string" and got neither: 0 of 24
# summaries had a second line. See the prompts in transcribe_voice.
# A bump re-buys the whole TRANSCRIBE_MAX_AGE_DAYS window, because the shape has
# to reach what is already on screen. See transcribe_voice.candidates.
TRANSCRIBE_PROMPT_VER: str = "v3"

# --------------------------------------------------------- image descriptions --
# What an image shows and the text on it, for threading and search
# (describe_images.py). About $0.0004 per image, measured 2026-12-23.
IMAGE_MODEL: str = os.environ.get("IMAGE_MODEL", "gemini-3.1-flash-lite")
IMAGE_CONCURRENCY: int = int(os.environ.get("IMAGE_CONCURRENCY", "4"))
# Images are described on arrival. The window only catches what a failed call
# left behind, and keeps the archive's older images from being bought.
IMAGE_MAX_AGE_DAYS: int = int(os.environ.get("IMAGE_MAX_AGE_DAYS", "2"))
IMAGE_PROMPT_VER: str = "v1"

# ----------------------------------------------------------------- clustering --
# MiniBatchKMeans over the message embeddings → cross-chat topics. k defaults to
# a sqrt heuristic (≈ sqrt(n/2)). Override with cluster.py --k. method recorded
# in topics.method so a later HDBSCAN/UMAP pass can coexist.
CLUSTER_METHOD: str = "minibatch_kmeans"
CLUSTER_MIN_K: int = 20
CLUSTER_REPRESENTATIVES: int = 12   # messages nearest each centroid, fed to the labeler

# --------------------------------------------------------------- topic labels --
# Cheap model labels each cluster (short label + one-line summary). Cached in
# llm_artifacts keyed by the representative-set hash, so re-clustering reuses
# labels when a cluster is unchanged. Throttled + circuit-broken like news.
LABEL_MODEL: str = "gemini-2.5-flash-lite"
LABEL_RPM: int = int(os.environ.get("LABEL_RPM", "60"))
LABEL_PROMPT_VER: str = "v1"
LABEL_BUDGET_SEC: int = 1800
LABEL_CIRCUIT_TRIP: int = 8

# ------------------------------------------------------------------ interests --
# Interests match the WHOLE archive, not just threaded chats: FTS over
# LLM-expanded terms for recall, then a cheap judge for precision. See
# a private design note.
INTEREST_MODEL: str = os.environ.get("INTEREST_MODEL", "gemini-2.5-flash-lite")
INTEREST_PROMPT_VER: str = "v1"
# Expansion is where a run can go wrong: One sloppy term ("Lisbon" against a
# Lisbon corpus) matches tens of thousands of messages. Cap the terms, and refuse
# to judge an interest whose recall blows past the candidate ceiling: Report the
# count instead so the terms get tightened first.
#
# The cap was a target, not a ceiling: The model filled whatever it was given. At
# 30 it padded every interest to 30, and the padding retrieved nothing,
# the employer interest's 41 accepts all came from its own name. The other 29
# terms each contributed zero. What stopped the padding was telling the model to
# stop when the next term gets weaker. It now returns 5 or 7 unprompted.
#
# So the cap only has to sit above where a good expansion ends, and that is
# further out than it looks: At 8 the sharp interests were untouched but Coffee
# and Salaries lost three quarters of their accepts, because a broad everyday
# topic genuinely needs a dozen words to cover both languages.
INTEREST_MAX_TERMS: int = 15
INTEREST_MAX_CANDIDATES: int = int(os.environ.get("INTEREST_MAX_CANDIDATES", "2000"))
INTEREST_JUDGE_BATCH: int = 20      # messages per judge call
INTEREST_BUDGET_SEC: int = 900
# `--re-judge` re-earns every verdict, so the nightly guardrail is the wrong
# ceiling for it: Measured at ~2.4s per serial judge call, a full corpus is ~550
# calls, or ~22 minutes. Under the 900s budget the 2026-08-06 run rebuilt 7,073
# of 11,756 verdicts and left 3 interests empty. It is a deliberate foreground
# command, so give it room to finish. `--budget` overrides either default.
INTEREST_REJUDGE_BUDGET_SEC: int = 3600
INTEREST_CIRCUIT_TRIP: int = 8
# A new or reworded interest judges its newest N candidates immediately, so the
# feed has something in it within seconds instead of at the next nightly run. The
# rest backfills overnight. ~$0.002 a pass at 100, and 5 judge calls, which is
# the latency the reader actually waits through: Raise it and they wait longer.
INTEREST_FIRST_PASS: int = int(os.environ.get("INTEREST_FIRST_PASS", "100"))
# Opening a SUGGESTION judges a smaller sample, once per version. Smaller than a
# first pass because it is speculative: The reader is deciding whether a subject
# is worth tracking at all, and most of what the tier offers gets turned down.
# ~$0.001 and 3 judge calls.
INTEREST_PREVIEW: int = int(os.environ.get("INTEREST_PREVIEW", "50"))

# Ceiling on the suggestions tier (suggest_interests.py). Clustering yields ~32
# labels and the reader picks a handful, so this is a readability limit, not a
# cost one: The triage is one call either way. Uncapped, near-duplicate subjects
# survive dedup and the tier reads as repetitive.
INTEREST_MAX_SUGGESTIONS: int = 15

# ------------------------------------------------------------ auth / identity --
# unthread is operator-only: A single Google account (OPERATOR_EMAIL) may sign
# in. Every other Google account is rejected at the OAuth callback. Auth lives in
# its OWN database (async SQLAlchemy / fastapi-users, separate from the raw-sqlite
# unthread.db) holding fastapi-users' user/oauth_account/access_token tables.
#
# auth.db sits beside the main DB (so on the VPS both live in /var/lib/unthread,
# and locally both live in the repo). Override with UNTHREAD_AUTH_DB / AUTH_DB_URL.
_MAIN_DB_PATH = Path(os.environ.get("UNTHREAD_DB", str(DEFAULT_DB)))
AUTH_DB_PATH: Path = Path(
    os.environ.get("UNTHREAD_AUTH_DB", str(_MAIN_DB_PATH.parent / "auth.db"))
)
AUTH_DB_URL: str = os.environ.get("AUTH_DB_URL") or f"sqlite+aiosqlite:///{AUTH_DB_PATH}"

# Google OAuth *web* client. Set in .env on the VPS. Required while the auth
# wall is on (see AUTH_ENABLED).
GOOGLE_OAUTH_CLIENT_ID: str = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET: str = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
# Where Google redirects after consent. Must EXACTLY match an authorized redirect
# URI in the GCP web client (e.g. https://app.example.com/auth/google/callback).
GOOGLE_OAUTH_REDIRECT_URL: str = os.environ.get("GOOGLE_OAUTH_REDIRECT_URL", "")

# The single account allowed to sign in. Required while the auth wall is on. Its
# stable internal user_id is derived deterministically (UUIDv5) so the auth
# bootstrap can pre-create the row and Google login (associate_by_email) links
# to it.
OPERATOR_EMAIL: str = os.environ.get("OPERATOR_EMAIL", "")
import uuid as _uuid  # noqa: E402  (local, only for the derivation below)
OPERATOR_USER_ID: str | None = (
    str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"unthread-operator:{OPERATOR_EMAIL}"))
    if OPERATOR_EMAIL
    else None
)

# Secret signing the session token/cookie. MUST be set in prod (.env). A random
# per-process fallback keeps dev working but logs you out on every restart.
import secrets as _secrets  # noqa: E402  (local, only for the fallback below)
_session_secret_env = os.environ.get("SESSION_SECRET") or None
SESSION_SECRET_IS_FALLBACK: bool = _session_secret_env is None
SESSION_SECRET: str = _session_secret_env or _secrets.token_urlsafe(32)

SESSION_COOKIE_NAME: str = os.environ.get("SESSION_COOKIE_NAME", "unthread_session")
# Secure flag on the cookie. True in prod (HTTPS). Set false in a local .env if
# testing the login over plain http.
SESSION_COOKIE_SECURE: bool = os.environ.get("SESSION_COOKIE_SECURE", "true").lower() != "false"
# Server-side session lifetime (seconds). 30 days, refreshed on use.
SESSION_LIFETIME_SECONDS: int = int(os.environ.get("SESSION_LIFETIME_SECONDS", str(30 * 24 * 3600)))
# Where to send the browser after a successful login/logout (the SPA root).
LOGIN_REDIRECT_URL: str = os.environ.get("LOGIN_REDIRECT_URL", "/")

# The auth WALL. On unless UNTHREAD_REQUIRE_AUTH=0, the explicit opt-out for
# local dev and tests. Any other value keeps it on, so a typo fails closed.
AUTH_ENABLED: bool = os.environ.get("UNTHREAD_REQUIRE_AUTH", "1").lower() not in (
    "0", "false", "no", "off")


def check_auth_config() -> None:
    """Raise if the wall is on but the Google login or its operator is unset."""
    if not AUTH_ENABLED:
        return
    missing = [k for k, v in (("GOOGLE_OAUTH_CLIENT_ID", GOOGLE_OAUTH_CLIENT_ID),
                              ("GOOGLE_OAUTH_CLIENT_SECRET", GOOGLE_OAUTH_CLIENT_SECRET),
                              ("OPERATOR_EMAIL", OPERATOR_EMAIL))
               if not v]
    if missing:
        raise RuntimeError(
            f"Auth is on, but the Google login is not configured. Missing: "
            f"{', '.join(missing)}. Set them in .env, or set "
            "UNTHREAD_REQUIRE_AUTH=0 to run without login (local dev only: "
            "Every route, pairing included, is then open).")

# ------------------------------------------------------------------ web push --
# Notifications for a browser that is NOT running the app: The only kind an iOS
# home-screen web app can ever get, because iOS suspends it the moment it leaves
# the foreground. See push.py.
#
# Web Push authenticates the sender with a VAPID keypair. The private half is
# generated on first use and kept beside the DB, so nothing has to be provisioned
# by hand. It MUST survive restarts: A new key invalidates every subscription
# already handed out, and each browser only notices by going silent.
VAPID_PRIVATE_KEY: str = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_KEY_PATH: Path = Path(
    os.environ.get("VAPID_KEY_PATH", str(_MAIN_DB_PATH.parent / "vapid.json"))
)
# The `sub` claim on every push: Who a push service contacts about a sender
# misbehaving. Required by the spec, and it has to be a mailto: Or https: URL.
VAPID_SUBJECT: str = os.environ.get("VAPID_SUBJECT", f"mailto:{OPERATOR_EMAIL}")

# How long the push diagnostics in `push_log` are kept (db/schema.sql). Both
# halves of every notification decision, at a few hundred rows a day. Long enough
# that a gripe typed days after the fact still has its evidence, short enough that
# nobody has to think about the table. 0 keeps everything.
PUSH_LOG_KEEP_DAYS: int = int(os.environ.get("PUSH_LOG_KEEP_DAYS", "14"))

# --------------------------------------------------------------- ingestion API --
# The bridge pushes live data to the VPS over an authed HTTP API (api/ingest.py).
# Machine-to-machine auth is a static bearer token, distinct from the browser
# Google login. Empty (local dev) → the /api/ingest endpoints return 503.
UNTHREAD_INGEST_TOKEN: str = os.environ.get("UNTHREAD_INGEST_TOKEN", "")

# Where the unthread protocol-client bridge (bridge/unthread-bridge) serves its live
# pairing status when it starts up unpaired. The app's /pair page renders the QR
# from it. The backend relays it behind the browser login at /api/pair/status, so a
# device can be linked from the web UI (click-to-pair) without SSH. Local-only by
# convention (same host as the app). Empty disables the relay. See bridge/README.md.
BRIDGE_PAIR_URL: str = os.environ.get("BRIDGE_PAIR_URL", "http://127.0.0.1:8088")
# MEDIA_ROOT holds the raw tree of the last phone export that the pipeline reads:
# result/*.json, media under <media_base>/, and the WhatsApp DBs under wa-dbs/.
# Control state (the pipeline lock) lives in a sibling dir so it isn't mistaken
# for export data.
INGEST_STATE_DIR: Path = Path(
    os.environ.get("UNTHREAD_STAGING", str(MEDIA_ROOT.parent / "staging"))
)
# Where contacts.py --wa-dir looks for the last export's WhatsApp DBs.
INGEST_WA_DIR: Path = MEDIA_ROOT / "wa-dbs"
# Code dir (holds analyze.sh): The pipeline the ingest runs.
CODE_DIR: Path = HERE
# The pipeline lock: ONE flock serializes every mutating pipeline run so they
# can't race: The wa-web sync (api/ingest.py), the maint analyze/refine, and
# the nightly refine timer. All parties MUST agree on this
# path. The default sits under the staging dir. The VPS unit sets
# UNTHREAD_PIPELINE_LOCK=/var/lib/unthread/pipeline.lock so it matches
# deploy/maint.sh's LOCKFILE (they previously diverged: The endpoint locked
# .../staging/pipeline.lock while maint locked .../pipeline.lock, so they did NOT
# actually mutually exclude on the VPS). refine.sh reads this via config too.
PIPELINE_LOCK: Path = Path(
    os.environ.get("UNTHREAD_PIPELINE_LOCK", str(INGEST_STATE_DIR / "pipeline.lock"))
)
