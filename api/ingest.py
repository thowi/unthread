"""Authed HTTP ingestion API: The bridge's push and poll path.

The always-on bridge (bridge/) posts live messages, media, reactions, receipts
and WhatsApp state here, and polls the send and read-state queues. Auth is a
static bearer token (UNTHREAD_INGEST_TOKEN), machine-to-machine: Distinct from
the browser Google login.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import base64
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

import send_outbox
import triage_sql
from llm_provider import OUT_OF_CREDITS_LOG, note_credits
from db_write import write_tx

from config import (
    CODE_DIR,
    DEFAULT_DB,
    INGEST_STATE_DIR,
    INGEST_WA_DIR,
    MEDIA_CACHE_DIR,
    MEDIA_ROOT,
    MEDIA_WA_WEB_MAX_BYTES,
    PIPELINE_LOCK,
    SEND_OUTBOX_DIR,
    UNTHREAD_INGEST_TOKEN,
)

logger = logging.getLogger("ingest")

router = APIRouter(prefix="/api/ingest", tags=["ingest"])

# Shared across the endpoint, maint, and the nightly refine timer (config docs).
_LOCK_PATH = PIPELINE_LOCK
_PIPELINE_LOG = INGEST_STATE_DIR / "pipeline.log"


# Strong references to the in-flight push fan-outs. asyncio only holds a weak one,
# so a task nobody keeps can be collected mid-await and silently vanish.
_push_tasks: set[asyncio.Task] = set()


def _notify_changed(app, push: bool = True) -> None:
    """Tell the reader something arrived, by both roads.

    An SSE bump so an OPEN browser refetches live (server.py EventHub), and a Web
    Push fan-out for the browsers that aren't running at all (server.push_new),
    on a phone that is the only one of the two that can work. Both are
    best-effort: A no-op when they aren't wired (e.g. a bare TestClient), and
    neither raises into an otherwise-good ingest. `push=False` sends only the
    bump, for rows whose threads are not final yet."""
    hub = getattr(app.state, "events", None)
    if hub is not None:
        try:
            hub.publish({"type": "changed"})
        except Exception:
            logger.exception("event publish failed (ignored)")
    push_new = getattr(app.state, "push_new", None)
    if push and push_new is not None:
        # Fire and forget: The fan-out waits a few seconds to coalesce a burst,
        # and the ingest response must not wait with it.
        task = asyncio.create_task(push_new())
        _push_tasks.add(task)
        task.add_done_callback(_push_tasks.discard)


# Strong references, for the same reason as _push_tasks above.
_read_media_tasks: set[asyncio.Task] = set()


def _read_new_media(request: Request) -> None:
    """Have the voice message or image whose bytes just landed read by a model.

    Fire and forget like the push fan-out: The pass waits to coalesce a burst and
    then makes paid Gemini calls, and the upload's response must not wait for
    either. A no-op when it isn't wired (e.g. a bare TestClient)."""
    read_new_media = getattr(request.app.state, "read_new_media", None)
    if read_new_media is None:
        return
    task = asyncio.create_task(read_new_media())
    _read_media_tasks.add(task)
    task.add_done_callback(_read_media_tasks.discard)


# --------------------------------------------------------------------- auth --

def _check_bearer(authorization: Optional[str], token: str, what: str) -> None:
    """Constant-time check of an `Authorization: Bearer <token>` header."""
    if not token:
        raise HTTPException(503, f"{what} not configured")
    import secrets as _secrets
    expected = f"Bearer {token}"
    if not authorization or not _secrets.compare_digest(authorization, expected):
        raise HTTPException(401, "missing or invalid token")


def require_wa_web_token(authorization: Optional[str] = Header(default=None)) -> None:
    """Auth for the bridge's push and poll path (UNTHREAD_INGEST_TOKEN)."""
    _check_bearer(authorization, UNTHREAD_INGEST_TOKEN, "wa-web ingestion (no UNTHREAD_INGEST_TOKEN)")


# -------------------------------------------------------------- db stats --

async def _db_stats(db) -> dict:
    """A few cheap counts + the latest message ts, so the client can confirm
    what landed."""
    async def one(sql: str):
        async with db.execute(sql) as cur:
            row = await cur.fetchone()
            return row[0] if row else None
    return {
        "messages": await one("SELECT COUNT(*) FROM messages"),
        "chats": await one("SELECT COUNT(*) FROM chats"),
        "threads": await one("SELECT COUNT(*) FROM threads"),
        "in_scope_chats": await one("SELECT COUNT(*) FROM chats WHERE in_scope = 1"),
        "latest_ts": await one("SELECT MAX(ts) FROM messages"),
    }


def _pipeline_db() -> str:
    return os.environ.get("UNTHREAD_DB") or str(DEFAULT_DB)


# The `step NAME <ms>ms rc=<rc>` lines that step_timing.sh prints.
_STEP_RE = re.compile(r"^step (\S+) (\d+)ms rc=(\d+)$", re.M)
# Pipeline lines that explain a slow step: Per-call LLM times, the OpenAI SDK's
# own silent retries, and our retry warnings.
_SLOW_STEP_RE = re.compile(
    rf"^.*(?:llm call |Retrying request|call failed|{OUT_OF_CREDITS_LOG}).*$", re.M)

_NO_CREDITS_RE = re.compile(rf"{OUT_OF_CREDITS_LOG} \((\S+)\)")
# genai_usage.log_report's line per model: Its calls went through.
_SPEND_RE = re.compile(r"genai spend[^:\n]*: (\S+), \d+ calls")


def _note_llm_credits(text: str) -> None:
    """Pass on what a pipeline run learned about the AI accounts.

    Its calls run in another process, where the server can't see them."""
    for model in _SPEND_RE.findall(text):
        note_credits(model, ok=True)
    # Last: A run that ran dry midway also reports the calls before that.
    for model in _NO_CREDITS_RE.findall(text):
        note_credits(model, ok=False)


async def _run_pipeline(cmd: list[str]) -> tuple[int, str]:
    """Run an analyze.sh invocation with the VPS pipeline env, streaming output to
    the pipeline log. Returns (returncode, last ~2 KB of output)."""
    env = dict(os.environ)
    env.update(
        UNTHREAD_MEDIA_ROOT=str(MEDIA_ROOT),
        UNTHREAD_MEDIA_CACHE=str(MEDIA_CACHE_DIR),
        UNTHREAD_WA_DIR=str(INGEST_WA_DIR),
        UNTHREAD_LOG=str(_PIPELINE_LOG),
    )
    logger.info("ingest: running %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(CODE_DIR), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    text = out.decode("utf-8", "replace")
    try:
        with open(_PIPELINE_LOG, "a") as f:
            f.write(text)
    except OSError:
        pass
    steps = _STEP_RE.findall(text)
    if steps:
        logger.info("pipeline %s steps: %s", Path(cmd[1]).name, ", ".join(
            f"{n} {int(ms) / 1000:.1f}s" + ("" if rc == "0" else f" rc={rc}")
            for n, ms, rc in steps))
    _note_llm_credits(text)
    for line in _SLOW_STEP_RE.findall(text):
        logger.info("pipeline %s: %s", Path(cmd[1]).name, line)
    tail = text[-2048:]
    if proc.returncode != 0:
        logger.error("ingest: pipeline exited %s", proc.returncode)
    return proc.returncode or 0, tail


async def _run_wa_web_ingest(source_dir: Path) -> tuple[int, str, list[str]]:
    """Ingest a wa-web payload dir and nothing else: Dedup-by-composite, synthetic
    ids. Returns (returncode, log tail, chat_ids that got a new or changed message
    row). A re-sent payload changes none, and then nothing needs re-threading."""
    # Not *.json: ingest.py globs the payload dir for those.
    changed_path = source_dir / "changed.out"
    rc, tail = await _run_pipeline([
        "bash", str(CODE_DIR / "analyze.sh"),
        "--db", _pipeline_db(),
        "--source", str(source_dir),
        "--source-type", "wa-web",
        "--ingest-only", "--no-backup",
        "--changed-out", str(changed_path),
    ])
    try:
        changed = json.loads(changed_path.read_text()) if rc == 0 else []
    except (OSError, ValueError):
        logger.exception("wa-web: unreadable changed-chats list")
        changed = []
    return rc, tail, changed


async def _run_wa_web_thread(chat_ids: list[str]) -> tuple[int, str]:
    """The free pass after a wa-web ingest, for the chats it changed: Scope, then
    thread + summarize only those chats (``--chats``).

    Cheap-by-design for frequent syncs: Skips the whole-DB snapshot
    (``--no-backup``, so live syncs don't rotate the daily phone snapshots out),
    contact resolution (``--no-contacts``, whose source DBs only change on a phone
    upload) and media."""
    return await _run_pipeline([
        "bash", str(CODE_DIR / "analyze.sh"),
        "--db", _pipeline_db(),
        "--skip-ingest", "--no-media", "--no-backup", "--no-contacts",
        "--chats", ",".join(chat_ids),
    ])


async def _run_scope() -> tuple[int, str]:
    """Re-derive chats.in_scope only: The free pass without ingest/thread/summarize.

    Used when group metadata changed but no messages did: A group flipped to
    announce-only must stop being threaded, and that is entirely a scope decision.
    """
    return await _run_pipeline([
        "bash", str(CODE_DIR / "analyze.sh"),
        "--db", _pipeline_db(), "--scope-only",
    ])


async def _run_refine_scoped(chat_ids: list[str]) -> tuple[int, str]:
    """Refine the touched chats right after the sync: Disentangle busy days, merge
    cross-day continuations, re-embed and re-summarize: The nightly refine.sh
    chain minus clustering, scoped by ``--chats`` (exact: Neither step crosses
    chats). Without this the free sync pass left a touched chat on coarse
    day-window threads until the next nightly refine, so the chats being actively
    used always showed the worst threading.

    PAID but tiny (analyze.sh stays free): Everything is content-hash cached and
    disentangle only calls the LLM for a changed busy day: Sub-cent per sync.
    Best-effort: The caller keeps the sync committed even if this fails (e.g. no
    API key, Gemini down): Messages are already ingested + threaded. Spend is
    reported by each step via genai_usage.

    Runs via refine_scoped.sh (not `uv` directly) so PATH is fixed and `uv` is
    found regardless of the systemd service environment."""
    if not chat_ids:
        return 0, ""
    return await _run_pipeline([
        "bash", str(CODE_DIR / "refine_scoped.sh"),
        "--db", _pipeline_db(),
        "--chats", ",".join(chat_ids),
        # --paid: Tiny volume (a few threads), skip the free-tier throttle for latency.
    ])


def _acquire_pipeline_lock() -> int:
    """Take the exclusive, non-blocking pipeline lock (shared with maint
    analyze/refine and the nightly refine timer, so none can overlap). Returns
    the fd to close. Raises 409 when another run holds it."""
    lock_fd = _try_pipeline_lock()
    if lock_fd is None:
        raise HTTPException(409, "pipeline busy (another run holds the lock)")
    return lock_fd


def _try_pipeline_lock() -> Optional[int]:
    """_acquire_pipeline_lock, returning None when the lock is busy."""
    INGEST_STATE_DIR.mkdir(parents=True, exist_ok=True)
    _LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)  # lock may live outside staging
    # Open O_RDONLY, NOT O_RDWR: flock(2) LOCK_EX needs only a valid fd, not write
    # permission. `unthread-maint` runs `flock` as root, so it can create this
    # shared lock file root-owned 0644. The service (user `unthread`) must still be
    # able to lock it. With O_RDWR the service hit EACCES on that root-created file and
    # 500'd the sync. O_RDONLY only needs the "other" read bit, which 0644 grants.
    # O_CREAT still lets whichever side touches it first create it (the service owns
    # its data dir, so its own-created lock is fine too).
    lock_fd = os.open(_LOCK_PATH, os.O_CREAT | os.O_RDONLY, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as ex:
        os.close(lock_fd)
        if ex.errno in (errno.EAGAIN, errno.EACCES):
            return None
        raise
    return lock_fd


# ------------------------------------------- background wa-web thread + refine --
# The chats a wa-web sync changed, waiting for thread + refine. In memory only: A
# server restart loses them, and the nightly refine re-threads them instead.
_pending_chats: set[str] = set()
_thread_task: Optional[asyncio.Task] = None
_LOCK_RETRY_S = 5.0


def _queue_threading(app, chat_ids: list[str]) -> None:
    """Thread + refine `chat_ids` in the background, one run at a time.

    The sync used to run both inside the request (~7 min), past the bridge's 30s
    timeout, so the bridge re-sent the same buffer and a pipeline ran nonstop.
    Chats queued while a run is busy go into the next run, together."""
    global _thread_task
    _pending_chats.update(chat_ids)
    if _thread_task is None or _thread_task.done():
        _thread_task = asyncio.create_task(_thread_worker(app))


async def _thread_worker(app) -> None:
    while _pending_chats:
        chat_ids = sorted(_pending_chats)
        _pending_chats.clear()
        try:
            await _thread_and_refine(app, chat_ids)
        except Exception:
            logger.exception("wa-web: background thread/refine failed for %s",
                             chat_ids)
        # Push only now: Its filter skips muted threads, and a new message joins
        # its (possibly muted) thread only once thread + merge have run.
        _notify_changed(app)


async def _thread_and_refine(app, chat_ids: list[str]) -> None:
    # Maint and the nightly refine hold this lock for minutes: Wait, never 409.
    queued = time.monotonic()
    while (lock_fd := _try_pipeline_lock()) is None:
        await asyncio.sleep(_LOCK_RETRY_S)
    started = time.monotonic()
    refine_rc = None
    try:
        rc, _ = await _run_wa_web_thread(chat_ids)
        # Only once the free pass succeeded, run the cheap paid scoped refine on
        # the same lock, so the changed chats get real threading (not the coarse
        # day-window reset the free pass just left them on) and semantic search
        # reflects the new messages.
        if rc == 0:
            _notify_changed(app, push=False)
            refine_rc, _ = await _run_refine_scoped(chat_ids)
    finally:
        os.close(lock_fd)
    logger.info("wa-web: thread rc=%s, refine rc=%s for %d chat(s) in %.1fs "
                "(%.1fs lock wait): %s", rc, refine_rc, len(chat_ids),
                time.monotonic() - started, started - queued, ",".join(chat_ids))


# --------------------------------------------------------- POST wa-web sync --

class WaWebResult(BaseModel):
    committed: bool
    ran_pipeline: bool
    returncode: Optional[int] = None
    chats: int = 0
    messages: int = 0            # messages present in the payload
    contacts: int = 0            # contact name-mappings upserted from the payload
    groups: int = 0              # chats whose group metadata (announce, size) was applied
    refined: bool = False        # always False: The refine runs after the response
    wa_unread_chats: int = 0     # chats whose WhatsApp-native unread snapshot was applied
    stats: dict = {}             # DB counts after ingest
    log_tail: Optional[str] = None


async def _apply_wa_unread(db, unread: dict) -> int:
    """Project the WhatsApp-native unread snapshot onto the DB.

    ``unread`` maps ``chat_id -> {unread_count, marked_unread}``: The envelope's
    top-level ``unread`` field (orthogonal to message ingest). For each chat we
    record the snapshot on ``chats`` and re-flag ``messages.wa_unread`` on the last
    N *incoming* messages, where N = unread_count, or 1 for a manual "mark as
    unread" that carries no count. Rebuilt per chat each sync, so it SETS and CLEARS
    (a chat now read → count 0 → flags cleared): Self-correcting, no new messages
    needed. The extension sends every scraped chat on a full (non-live) sync so
    reads are cleared, and just the changed chats on a live ping.

    Entirely independent of the app's own triage model (message_triage):
    a chat can be WhatsApp-unread and unthread-archived at once. Returns the
    number of chats whose unread snapshot was applied.
    """
    if not isinstance(unread, dict):
        return 0
    now = int(time.time())
    touched = 0
    for cid, info in unread.items():
        if not isinstance(info, dict):
            continue
        raw = info.get("unread_count")
        count = int(raw) if isinstance(raw, (int, float)) and raw > 0 else 0
        marked = 1 if info.get("marked_unread") else 0
        n = count if count > 0 else (1 if marked else 0)
        await db.execute(
            "UPDATE chats SET wa_unread_count = ?, wa_marked_unread = ?, "
            "wa_unread_synced_at = ? WHERE chat_id = ?",
            (count, marked, now, cid),
        )
        # Rebuild the flag for this chat: Clear, then set the last N incoming msgs.
        await db.execute(
            "UPDATE messages SET wa_unread = 0 WHERE chat_id = ? AND wa_unread = 1",
            (cid,),
        )
        if n > 0:
            await db.execute(
                """UPDATE messages SET wa_unread = 1 WHERE msg_id IN (
                       SELECT msg_id FROM messages
                       WHERE chat_id = ? AND from_me = 0
                       ORDER BY ts DESC, msg_id DESC LIMIT ?)""",
                (cid, n),
            )
        touched += 1
    if touched:
        await db.commit()
    return touched


async def _apply_wa_groups(db, groups: dict) -> tuple[int, bool]:
    """Project the bridge's group-metadata snapshot onto ``chats``.

    ``groups`` maps ``chat_id -> {name, announce, member_count}``: The envelope's
    top-level ``groups`` field (see bridge/group.go). Before this the only source
    was the phone's roster (contacts.py), so a member count was as stale as the last
    backup and WhatsApp's "only admins can send" flag wasn't captured at all.

    ``is_announce`` is what keeps a broadcast group out of the threading pipeline:
    scope.py reads it, so a group flipped to announce-only stops being threaded on
    the next pass. Only rows that already exist are updated: A group we've never
    seen a message from has no chat row to hang metadata on, and inventing one
    would put an empty chat in the list. That makes WHEN this runs matter: The
    caller applies it again after ingesting messages, so a group whose row this
    very payload created still gets its name.

    Returns ``(chats_updated, announce_changed)``. The second half matters: A group
    that just became (or stopped being) announce-only has to be re-scoped, and the
    caller runs the scope pass only when that actually happened: A snapshot that
    changes nothing must not trigger pipeline work on every reconnect.

    The snapshot is also stored in ``wa_groups``, for a group whose row does not
    exist yet: See _stored_groups."""
    if not isinstance(groups, dict):
        return 0, False
    rows: list[tuple] = []
    want: dict[str, int] = {}
    for cid, info in groups.items():
        if not isinstance(info, dict):
            continue
        raw = info.get("member_count")
        n = int(raw) if isinstance(raw, (int, float)) and raw > 0 else None
        announce = 1 if info.get("announce") else 0
        want[cid] = announce
        rows.append(((info.get("name") or "").strip() or None, announce, n, cid))
    if not rows:
        return 0, False

    await db.executemany(
        """INSERT INTO wa_groups (name, announce, member_count, chat_id)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET
             name = COALESCE(excluded.name, wa_groups.name),
             announce = excluded.announce,
             member_count = COALESCE(excluded.member_count, wa_groups.member_count),
             updated_at = datetime('now')""",
        rows,
    )

    placeholders = ",".join("?" * len(want))
    changed = False
    async with db.execute(
        f"SELECT chat_id, COALESCE(is_announce, 0) FROM chats "
        f"WHERE chat_id IN ({placeholders})", tuple(want),
    ) as cur:
        async for cid, was in cur:
            if was != want[cid]:
                changed = True
                break

    # Same COALESCE guard the chat upsert uses: Never overwrite a known name with
    # an empty one, and keep the last known member count if this snapshot lacks it.
    await db.executemany(
        """UPDATE chats SET
             name = COALESCE(NULLIF(?, ''), name),
             is_announce = ?,
             n_members = COALESCE(?, n_members)
           WHERE chat_id = ?""",
        rows,
    )
    await db.commit()
    return len(rows), changed


async def _stored_groups(db, chat_ids: list[str]) -> dict:
    """The stored group metadata for those of ``chat_ids`` that have no name yet,
    in the envelope's ``groups`` shape.

    For a group I was just added to: Its metadata came in an earlier payload,
    when its chat row did not exist, so _apply_wa_groups had nothing to name
    (feedback #20)."""
    if not chat_ids:
        return {}
    placeholders = ",".join("?" * len(chat_ids))
    async with db.execute(
        f"SELECT g.chat_id, g.name, g.announce, g.member_count FROM wa_groups g "
        f"JOIN chats c ON c.chat_id = g.chat_id "
        f"WHERE c.name IS NULL AND g.chat_id IN ({placeholders})", tuple(chat_ids),
    ) as cur:
        return {cid: {"name": name, "announce": bool(announce), "member_count": n}
                async for cid, name, announce, n in cur}


async def _apply_wa_settings(db, settings: dict) -> int:
    """Project WhatsApp's own per-chat settings onto ``chats``.

    ``settings`` maps ``chat_id -> {muted_until?, pinned?}``: The envelope's
    top-level ``settings`` field (see bridge/settings.go). ``muted_until`` is unix
    seconds, with 0 = not muted and -1 = muted forever. Each key is optional: A
    live mute says nothing about the pin, and must not clear it.

    A 0 (or false) is a real value, not a missing one: It is what an unmute
    looks like, so it must overwrite. The bridge sends every row it holds for
    exactly that reason.

    Only rows that already exist are updated, like _apply_wa_groups: A chat we
    have never seen a message from has no row to hang a setting on, and inventing
    one would put an empty chat in the list. Returns the updates that landed
    (a chat whose mute and pin both came counts twice), which is below the count
    offered whenever the bridge knows a chat we don't.
    """
    if not isinstance(settings, dict):
        return 0
    mutes: list[tuple[int, str]] = []
    pins: list[tuple[int, str]] = []
    for cid, info in settings.items():
        if not isinstance(info, dict):
            continue
        raw = info.get("muted_until")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            mutes.append((int(raw), cid))
        if isinstance(info.get("pinned"), bool):
            pins.append((int(info["pinned"]), cid))
    if not mutes and not pins:
        return 0
    n = 0
    if mutes:
        cur = await db.executemany(
            "UPDATE chats SET wa_muted_until = ? WHERE chat_id = ?", mutes)
        n += cur.rowcount
    if pins:
        cur = await db.executemany(
            "UPDATE chats SET wa_pinned = ? WHERE chat_id = ?", pins)
        n += cur.rowcount
    await db.commit()
    return n


async def _upsert_wa_web_contacts(db, contacts: list) -> int:
    """Upsert WhatsApp Web contact name-mappings with a phone-wins priority guard.

    Each item is ``{jid, name}``: The jid is bared to the digit key that matches
    ``messages.sender`` (the same ``_bare`` the phone path uses), so a newly-saved
    contact resolves for the iOS-sourced messages between the (rare, heavy) phone
    backups. The guard (``WHERE contacts.source = 'wa-web'``) means web fills gaps
    and maintains only its OWN rows: It never overrides a phone-sourced name
    (addressbook/groupmember/pushname). The phone's contacts.py upserts
    unconditionally, so the next backup still wins. Returns the rows applied."""
    from contacts import _bare  # bare-digit key, shared with the phone path

    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for c in contacts:
        if not isinstance(c, dict):
            continue
        key = _bare(c.get("jid"))
        name = (c.get("name") or "").strip()
        if not key or not name or key in seen:
            continue
        seen.add(key)
        rows.append((key, name))
    if not rows:
        return 0
    await db.executemany(
        """INSERT INTO contacts (jid_key, name, phone, source)
           VALUES (?, ?, NULL, 'wa-web')
           ON CONFLICT(jid_key) DO UPDATE SET
             name = excluded.name,
             source = excluded.source,
             updated_at = datetime('now')
           WHERE contacts.source = 'wa-web'""",
        rows,
    )
    await db.commit()
    return len(rows)


def _count_payload(doc: dict) -> tuple[int, int]:
    """(chats, messages) in a wa-web doc, tolerating chats without a messages map."""
    chats = 0
    msgs = 0
    for _cid, chat in doc.items():
        if not isinstance(chat, dict):
            raise HTTPException(400, "malformed payload: chat entries must be objects")
        chats += 1
        m = chat.get("messages")
        if m is None:
            continue                      # a chat with no messages map is a benign no-op
        if not isinstance(m, dict):
            raise HTTPException(400, "malformed payload: 'messages' must be an object")
        msgs += len(m)
    return chats, msgs


@router.post("/wa-web", response_model=WaWebResult)
async def ingest_wa_web(request: Request) -> WaWebResult:
    """Ingest a WhatsApp Web extension payload.

    Body is an envelope ``{ chats: { chat_id: {...} }, contacts?: [ {jid, name} ] }``.
    A bare chat-map ``{ chat_id: {...} }`` (no `chats` key) is still accepted for
    backward compatibility with an older extension build. The chat schema matches
    the phone export but is keyed by stanza id with no Z_PK.

    Messages are deduped on (chat_id, from_me, key_id) so they never duplicate the
    phone archive. New ones get a synthetic negative msg_id. Only the ingest runs
    in the request: The changed chats are threaded and refined by a background
    worker (_queue_threading). Contacts are
    upserted directly (name resolution, phone-wins guard): No pipeline needed, so
    a contacts-only sync is cheap. Returns fresh DB stats.
    """
    require_wa_web_token(request.headers.get("authorization"))
    try:
        raw = await request.json()
    except Exception:
        raise HTTPException(400, "body must be JSON")
    if not isinstance(raw, dict):
        raise HTTPException(400, "payload must be a JSON object")
    # Envelope (current) vs. legacy bare chat-map. Real chat ids always contain
    # '@', so a literal `chats` key only appears in the new envelope.
    if isinstance(raw.get("chats"), dict):
        chats = raw["chats"]
        contacts = raw.get("contacts") or []
    else:
        chats, contacts = raw, []
    if not isinstance(contacts, list):
        raise HTTPException(400, "'contacts' must be a list")
    # Top-level unread snapshot (chat_id -> {unread_count, marked_unread}). Optional.
    unread = raw.get("unread") if isinstance(raw.get("unread"), dict) else {}
    # Top-level group metadata (chat_id -> {name, announce, member_count}). Optional.
    groups = raw.get("groups") if isinstance(raw.get("groups"), dict) else {}
    # Top-level WhatsApp-side chat settings (chat_id -> {muted_until}). Optional.
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}

    n_chats, n_msgs = _count_payload(chats)   # validates chat structure
    # With messages, take the lock before any write: A busy pipeline then answers
    # 409 having written nothing, and the bridge re-sends the whole envelope.
    lock_fd = _acquire_pipeline_lock() if n_msgs else None
    try:
        # Contacts are cheap + independent of the pipeline: Apply them first,
        # always, so they land even on a contacts-only (no new messages) sync.
        async with write_tx(request.app.state) as db:
            n_contacts = await _upsert_wa_web_contacts(db, contacts)
        # Group metadata is likewise cheap and pipeline-independent.
        # `announce_changed` says whether a group's broadcast status actually
        # flipped: The only case that needs scope re-derived (a chat that must
        # stop, or start, being threaded).
        async with write_tx(request.app.state) as db:
            n_groups, announce_changed = await _apply_wa_groups(db, groups)
        # Mute is cheap and pipeline-independent too, and it is what gates browser
        # notifications, so apply it before anything can fail, not after.
        async with write_tx(request.app.state) as db:
            n_settings = await _apply_wa_settings(db, settings)
    except BaseException:
        if lock_fd is not None:
            os.close(lock_fd)
        raise

    # WhatsApp-native unread is a snapshot that changes without new messages (you
    # read a chat on your phone → count drops, you mark one unread → count rises),
    # so apply it on every sync, including the no-new-message path below. Cheap
    # (a few UPDATEs) and best-effort: Never let it un-commit an otherwise-good sync.
    async def _project_unread() -> int:
        try:
            async with write_tx(request.app.state) as db:
                return await _apply_wa_unread(db, unread)
        except Exception:
            logger.exception("wa-web: unread projection failed (sync still committed)")
            return 0

    if n_msgs == 0:
        # No new messages: Accept as a no-op (contacts, groups and settings are
        # applied above) so the bridge's empty/metadata-only syncs stay cheap.
        # The one exception is an announce flip: Threading eligibility changed, so
        # re-derive scope (free, one UPDATE) rather than waiting for the next message.
        wa_unread = await _project_unread()
        scoped = False
        if announce_changed:
            # Best-effort, like the scoped refine on the message path: The flag itself is
            # already committed, so a busy pipeline (409) or a broken uv must not
            # fail an otherwise-good metadata sync. The nightly refine runs scope
            # too, and the next sync carrying messages runs it as part of the pass.
            try:
                lock_fd = _acquire_pipeline_lock()
                try:
                    rc_scope, _ = await _run_scope()
                    scoped = (rc_scope == 0)
                finally:
                    os.close(lock_fd)
            except Exception:
                logger.exception("wa-web: scope re-derive after an announce change "
                                 "failed (flag stored; next pass applies it)")
        if wa_unread or n_groups or n_settings or scoped:  # something changed → refetch
            _notify_changed(request.app)
        return WaWebResult(committed=True, ran_pipeline=scoped, chats=n_chats,
                           messages=0, contacts=n_contacts, groups=n_groups,
                           wa_unread_chats=wa_unread,
                           stats=await _db_stats(request.app.state.db))

    # The chats this payload carried messages for (structure already validated by
    # _count_payload). Only those whose rows actually changed get re-threaded.
    touched = [cid for cid, chat in chats.items() if chat.get("messages")]

    # Stage the CHAT map (not the envelope) in a unique per-request dir so concurrent
    # syncs can't mix files, and ingest.py's *.json glob sees exactly this run's data.
    src_dir = INGEST_STATE_DIR / "wa-web" / uuid.uuid4().hex
    try:
        src_dir.mkdir(parents=True, exist_ok=True)
        with open(src_dir / "result.json", "w") as f:
            json.dump(chats, f)
        # Only the ingest runs under the request: Thread + refine go to the
        # background worker, so the bridge gets its answer in seconds.
        rc, tail, changed = await _run_wa_web_ingest(src_dir)
        # A re-sent buffer changes no row, and then there is nothing to
        # re-thread: thread.py rebuilds a chat's WHOLE history, so redoing it for
        # nothing is what kept a retrying bridge's pipeline busy. The thread pass
        # would have re-derived scope, so without it do that here.
        if rc == 0 and not changed and announce_changed:
            rc, tail = await _run_scope()
    finally:
        os.close(lock_fd)
        shutil.rmtree(src_dir, ignore_errors=True)

    # Re-apply the group metadata AFTER the pipeline, for the same reason unread
    # waits: The UPDATE only touches chat rows that exist, and a group's first
    # message is what creates its row. Applied early (above) the name lands on
    # nothing, and the app shows the raw JID until the next reconnect re-sends the
    # snapshot, which is exactly what a group created today did (2026-08-26).
    # Idempotent, so the early pass is still worth having for the announce flip.
    #
    # The metadata often came in an EARLIER payload: Being added to a group sends
    # it at once, and the first message follows minutes later (feedback #20). So
    # the stored copy fills in any chat this payload just created.
    async with write_tx(request.app.state) as db:
        groups = {**await _stored_groups(db, touched), **groups}
        if groups:
            await _apply_wa_groups(db, groups)

    # Project unread AFTER the pipeline so the last-N flag sees this run's new
    # messages (the subprocess has committed them to the DB file by now).
    wa_unread = await _project_unread()

    # New messages are committed → bump open tabs. The worker pushes once they
    # are threaded.
    _notify_changed(request.app, push=False)
    if rc == 0 and changed:
        _queue_threading(request.app, changed)

    return WaWebResult(
        committed=(rc == 0), ran_pipeline=True, returncode=rc,
        chats=n_chats, messages=n_msgs, contacts=n_contacts, groups=n_groups,
        wa_unread_chats=wa_unread,
        stats=await _db_stats(request.app.state.db), log_tail=tail,
    )


# ----------------------------------------------- PUT wa-web media bytes (PR4) --

# Audio is stored verbatim (already small/compressed). Map its mime to a sensible
# file extension so the served file has the right type. Anything not listed falls
# back to ".bin" (still served with the original mime).
_WA_WEB_AUDIO_EXT = {
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac",
    "audio/amr": ".amr", "audio/wav": ".wav", "audio/x-wav": ".wav",
}


def _wa_web_media_kind(mime: str) -> Optional[str]:
    """Map an upload mime to a cache 'kind'.

    The same four kinds the phone path caches, handled the same way (see
    ``_store_wa_web_media``), so a bridge-captured attachment is served identically
    to a backed-up one. Anything with no mime at all is rejected. Everything else
    is a document. What bounds this path is the SIZE cap, not the kind."""
    m = (mime or "").split(";")[0].strip().lower()
    if not m:
        return None
    if m.startswith("image/"):
        return "image"
    if m.startswith("audio/"):
        return "audio"
    if m.startswith("video/"):
        return "video"
    return "document"


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _store_wa_web_media(msg_id: int, kind: str, mime: str, raw: Path) -> tuple[str, str]:
    """Transcode/copy the raw upload into MEDIA_CACHE_DIR/<msg_id>.<ext>, atomically.

    Mirrors cache_media.py's preview policy so wa-web media is served identically to
    phone media: Images become a size-capped WebP, video a 480p MP4, audio and
    documents are copied as-is. Returns ``(rel_path, served_mime)``."""
    if kind == "image":
        from cache_media import _transcode_image   # lazy: Pulls in PIL
        rel, out_mime = f"{msg_id}.webp", "image/webp"
        dst = MEDIA_CACHE_DIR / rel
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        _transcode_image(raw, tmp)
        os.replace(tmp, dst)               # atomic publish
        return rel, out_mime
    if kind == "video":
        # Same downscale the phone path applies, so the cache holds one video
        # format. Needs ffmpeg. Without it this raises and the caller 422s, which
        # the bridge treats as "leave the placeholder": Exactly the old behaviour.
        from cache_media import _transcode_video
        rel, out_mime = f"{msg_id}.mp4", "video/mp4"
        dst = MEDIA_CACHE_DIR / rel
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        _transcode_video(raw, tmp)
        os.replace(tmp, dst)
        return rel, out_mime
    # audio + document: Verbatim copy, keep a meaningful extension + the original
    # mime. A document has no preview to build: The app serves it as a download,
    # the same as it does for a document from the backup.
    base = (mime or "").split(";")[0].strip().lower()
    ext = _WA_WEB_AUDIO_EXT.get(base) or mimetypes.guess_extension(base) or ".bin"
    rel = f"{msg_id}{ext}"
    dst = MEDIA_CACHE_DIR / rel
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    shutil.copyfile(raw, tmp)
    os.replace(tmp, dst)
    return rel, (mime or "application/octet-stream")


class WaWebMediaResult(BaseModel):
    status: str              # "stored" | "skipped"
    msg_id: int
    kind: str
    bytes: int


@router.put("/wa-web/media", response_model=WaWebMediaResult)
async def ingest_wa_web_media(
    request: Request,
    x_wa_chat_id: Optional[str] = Header(default=None),
    x_wa_from_me: Optional[str] = Header(default=None),
    x_wa_key_id: Optional[str] = Header(default=None),
    x_wa_mime: Optional[str] = Header(default=None),
    x_wa_replace: Optional[str] = Header(default=None),
) -> WaWebMediaResult:
    """Attach decrypted media bytes for one WhatsApp Web message to its preview cache.

    The extension downloads a small blob from the open tab and streams it here,
    identifying the message by the same ``(chat_id, from_me, key_id)`` identity the
    sync payload uses (chat_id already normalized ``@c.us`` → ``@s.whatsapp.net``). We
    resolve its (possibly synthetic-negative) ``msg_id``, transcode to a preview
    (image → WebP, audio copied verbatim), and write a ``media_cache`` row. That row
    is what the server serves AND what flips the message out of the "available after a
    full phone backup" placeholder: No ``messages.media_path`` is fabricated, so the
    raw-tree fallback stays clean and a later phone backfill cleanly supersedes it (the
    negative row + its cascaded cache row are dropped, then re-cached from the
    authoritative bytes).

    Guardrails:
    - **Auth** UNTHREAD_INGEST_TOKEN (same token as the sync path).
    - **Size** streamed with a hard ``MEDIA_WA_WEB_MAX_BYTES`` cap → 413 (the client
      should pre-filter by size, this is the backstop). The cap is what bounds this
      path: Every attachment kind is accepted, so size is the only limit.
    - **Type** a mime is required → 415 without one. image/audio/video/document are
      all cached, each the way the phone path caches it.
    - **Idempotent** an existing cache row whose file is present → ``skipped``,
      unless ``X-Wa-Replace: 1`` marks the bytes as a better version (an HD photo).
    - **Ordering** the message must already be ingested (sync first) → 404 otherwise,
      so the extension retries after its next sync commit.
    """
    require_wa_web_token(request.headers.get("authorization"))

    if not x_wa_chat_id or not x_wa_key_id:
        raise HTTPException(400, "missing X-Wa-Chat-Id / X-Wa-Key-Id")
    kind = _wa_web_media_kind(x_wa_mime or "")
    if kind is None:
        raise HTTPException(415, "missing X-Wa-Mime (the media's content type)")
    from_me = 1 if str(x_wa_from_me or "").strip().lower() in ("1", "true") else 0

    db = request.app.state.db
    async with db.execute(
        "SELECT msg_id, is_media FROM messages WHERE chat_id=? AND from_me=? AND key_id=?",
        (x_wa_chat_id, from_me, x_wa_key_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, "message not ingested yet (sync first, then retry)")
    msg_id = row["msg_id"]
    if not row["is_media"]:
        raise HTTPException(400, "message is not a media message")

    # Idempotent: Bytes already cached (and the file is really there) → skip, but drain
    # the request body first so the client isn't left mid-stream.
    async with db.execute(
        "SELECT rel_path, bytes FROM media_cache WHERE msg_id=?", (msg_id,)) as cur:
        existing = await cur.fetchone()
    replace = x_wa_replace == "1"
    if not replace and existing is not None and (MEDIA_CACHE_DIR / existing["rel_path"]).is_file():
        async for _ in request.stream():
            pass
        return WaWebMediaResult(status="skipped", msg_id=msg_id, kind=kind,
                                bytes=existing["bytes"])

    # Stream the body to a temp raw file with a hard size cap.
    MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    raw = MEDIA_CACHE_DIR / f".wa-raw.{os.getpid()}.{int(time.time()*1000)}.bin"
    size = 0
    try:
        with open(raw, "wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MEDIA_WA_WEB_MAX_BYTES:
                    raise HTTPException(413, f"media exceeds {MEDIA_WA_WEB_MAX_BYTES} bytes")
                f.write(chunk)
        if size == 0:
            raise HTTPException(400, "empty body")
        rel, out_mime = _store_wa_web_media(msg_id, kind, x_wa_mime or "", raw)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("wa-web media store failed for msg %s", msg_id)
        raise HTTPException(422, f"could not process media: {e}")
    finally:
        _unlink(raw)   # the raw upload is consumed into the cache file. Never keep it

    nbytes = (MEDIA_CACHE_DIR / rel).stat().st_size
    async with write_tx(request.app.state) as db:
        await db.execute(
            "INSERT OR REPLACE INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
            "VALUES (?,?,?,?,?)",
            (msg_id, kind, rel, out_mime, nbytes),
        )
    logger.info("wa-web media: cached msg %s (%s, %d bytes)", msg_id, kind, nbytes)
    # The one point where both the message row and its bytes exist, so it is the
    # only place a voice note or an image can be read the moment it arrives.
    if kind in ("audio", "image"):
        _read_new_media(request)
    return WaWebMediaResult(status="stored", msg_id=msg_id, kind=kind, bytes=nbytes)


# ------------------------------------------ read-state write-back (wa_state_sync) --
# The extension pushes our triage back onto the live WhatsApp account: Archiving or
# snoozing a chat in unthread marks it READ in WhatsApp Web, and a snooze that
# lapses by time marks it UNREAD again. The applying end (and its safety argument)
# is bridge/mark.go. Here we only compute the *pending* set on demand
# (never a stored queue) and record what the extension executed, so each triage
# event fires at most once.

WA_STATE_MAX_PER_SYNC = 25   # actions handed out per pending fetch (paces the backlog)
WA_STATE_MAX_ATTEMPTS = 5    # error retries before an action is parked as 'gave_up'

# A message that the app actually renders. Shared with server.py rather than
# kept in sync by hand: The hand-maintained copy had drifted (it counted system
# notifications, which the app never shows).
_VIS_MSG = triage_sql.VISIBLE_MSG


def _pending_actions_sql() -> str:
    """The on-demand pending set: (chat_id, action, event_ts) triples the extension
    hasn't yet executed. Three sources, each keyed by the triage event's ts so a
    fresh triage re-arms while a done one never repeats:
      - archive-read: A chat with nothing open left, keyed by the archive gesture.
      - Snooze-read: A chat hidden by a snooze that is still running.
      - Wake-unread: A snooze that lapsed BY TIME, but suppressed if you replied
        during it, or if the chat has since been archived ('read', not a resurrect).
      - Pin/unpin: A pin made in this app (chats.pin_wish). Its fire-once state
        lives on the chat row rather than in wa_state_sync, so a newer gesture
        simply replaces an older one that never went out.
    A row is excluded once wa_state_sync holds a terminal result for its key, or it
    has exhausted its retries.

    Reads the same triage predicates the app lists with (triage_sql), so a chat the
    app considers open can never be marked read on the live account."""
    is_open = triage_sql.open_sql("chat_id", "c")
    return f"""
    WITH pend(chat_id, action, event_ts) AS (
        SELECT c.chat_id, 'read', {triage_sql.archived_at_sql("chat_id", "c")}
        FROM chats c
        WHERE NOT {is_open} AND NOT {triage_sql.scope_has_snooze("chat_id", "c")}

        UNION ALL
        SELECT c.chat_id, 'read', {triage_sql.snooze_until_sql("chat_id", "c")}
        FROM chats c
        WHERE NOT {is_open} AND {triage_sql.scope_has_snooze("chat_id", "c")}

        UNION ALL
        SELECT c.chat_id, 'unread', {triage_sql.woke_at_sql("chat_id", "c")}
        FROM chats c
        WHERE {is_open}
          -- Woke on its own: a lapsed snooze, nothing archived over it since.
          AND {triage_sql.woke_at_sql("chat_id", "c")} IS NOT NULL
          -- You replied while it slept, so you have plainly seen it.
          AND NOT EXISTS (
              SELECT 1 FROM messages m
              WHERE m.chat_id = c.chat_id AND m.from_me = 1 AND {_VIS_MSG}
                AND CAST(m.ts AS INTEGER)
                    > {triage_sql.woke_at_sql("chat_id", "c")})

        UNION ALL
        SELECT c.chat_id, CASE c.pin_wish WHEN 1 THEN 'pin' ELSE 'unpin' END,
               c.pin_wish_at
        FROM chats c
        WHERE c.pin_wish IS NOT NULL AND c.pin_wish_attempts < :cap
    )
    SELECT chat_id, action, event_ts FROM pend
    WHERE event_ts IS NOT NULL
      AND NOT EXISTS (
        SELECT 1 FROM wa_state_sync w
        WHERE w.chat_id = pend.chat_id AND w.action = pend.action
          AND w.event_ts = pend.event_ts
          AND (w.status IN ('ok','stale','gave_up') OR w.attempts >= :cap))
    ORDER BY event_ts ASC
    LIMIT :limit
    """


class StateAction(BaseModel):
    chat_id: str
    action: str          # "read" | "unread" | "pin" | "unpin"
    event_ts: int


class StatePending(BaseModel):
    actions: list[StateAction] = []
    cap: int = WA_STATE_MAX_PER_SYNC


@router.get("/wa-web/state/pending", response_model=StatePending)
async def wa_web_state_pending(request: Request) -> StatePending:
    """The read-state actions the extension should apply to WhatsApp Web now.

    Computed live from message_triage (see _pending_actions_sql).
    Excludes anything already done or exhausted. Capped so a big first-run backlog
    (all currently-archived chats) drains over several syncs rather than blasting
    every read receipt at once. Read-only: The extension reports back via /ack."""
    require_wa_web_token(request.headers.get("authorization"))
    db = request.app.state.db
    params = {"cap": WA_STATE_MAX_ATTEMPTS, "limit": WA_STATE_MAX_PER_SYNC}
    async with db.execute(_pending_actions_sql(), params) as cur:
        rows = await cur.fetchall()
    return StatePending(actions=[
        StateAction(chat_id=r["chat_id"], action=r["action"], event_ts=r["event_ts"])
        for r in rows
    ])


class StateAck(StateAction):
    result: str                    # "ok" | "stale" | "error"
    detail: Optional[str] = None


class StateAckIn(BaseModel):
    acks: list[StateAck] = []


class StateAckResult(BaseModel):
    recorded: int


async def _ack_pin(db, a: StateAck) -> None:
    """Settle a pin wish the bridge has acted on. Only the exact wish it was
    handed: A newer gesture made since has its own pin_wish_at and stays pending.
    An ok makes it WhatsApp's state. Running out of attempts drops it, so the
    list stops showing a pin WhatsApp never took."""
    key = (a.chat_id, int(a.action == "pin"), a.event_ts)
    if a.result == "ok":
        await db.execute(
            "UPDATE chats SET wa_pinned = pin_wish, pin_wish = NULL, "
            "pin_wish_at = NULL, pin_wish_attempts = 0 "
            "WHERE chat_id = ? AND pin_wish = ? AND pin_wish_at = ?", key)
        return
    await db.execute(
        "UPDATE chats SET pin_wish_attempts = pin_wish_attempts + 1 "
        "WHERE chat_id = ? AND pin_wish = ? AND pin_wish_at = ?", key)
    await db.execute(
        "UPDATE chats SET pin_wish = NULL, pin_wish_at = NULL, "
        "pin_wish_attempts = 0 WHERE chat_id = ? AND pin_wish_attempts >= ?",
        (a.chat_id, WA_STATE_MAX_ATTEMPTS))


@router.post("/wa-web/state/ack", response_model=StateAckResult)
async def wa_web_state_ack(body: StateAckIn, request: Request) -> StateAckResult:
    """Record the outcome of each executed write-back action into the fire-once
    ledger. 'ok' (applied) and 'stale' (a newer message made it void: Skip, don't
    retry) are terminal. 'error' bumps the attempt count and stays pending until it
    hits WA_STATE_MAX_ATTEMPTS, then parks as 'gave_up' so a broken Store seam can't
    retry forever."""
    require_wa_web_token(request.headers.get("authorization"))
    recorded = 0
    async with write_tx(request.app.state) as db:
        for a in body.acks:
            if a.action in ("pin", "unpin") and a.result in ("ok", "error"):
                await _ack_pin(db, a)
                recorded += 1
                continue
            if (a.action not in ("read", "unread")
                    or a.result not in ("ok", "stale", "error")):
                continue
            status = a.result if a.result in ("ok", "stale") else "error"
            inc = 1 if a.result == "error" else 0
            await db.execute(
                """INSERT INTO wa_state_sync
                       (chat_id, action, event_ts, status, attempts, detail, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, strftime('%s','now'))
                   ON CONFLICT(chat_id, action, event_ts) DO UPDATE SET
                       status   = excluded.status,
                       attempts = wa_state_sync.attempts + excluded.attempts,
                       detail   = excluded.detail,
                       updated_at = excluded.updated_at""",
                (a.chat_id, a.action, a.event_ts, status, inc, a.detail),
            )
            recorded += 1
        # An error that has now exhausted its retries is terminal: Park it so
        # pending stops handing it out. (Single sweep, cheap, and keeps the
        # per-row upsert simple.)
        await db.execute(
            "UPDATE wa_state_sync SET status = 'gave_up' "
            "WHERE status = 'error' AND attempts >= ?", (WA_STATE_MAX_ATTEMPTS,))
    return StateAckResult(recorded=recorded)


# ------------------------------------------------------ send write-back (wa_send_queue) --
# The other half of the bridge poll: Outbound messages/reactions the user composed in
# unthread (via POST /api/chats/{id}/send, see server.py). Unlike read-state, this is
# a real stored queue. The bridge fetches pending rows, sends them via whatsmeow, and
# acks 'sent' (terminal) or 'error' (retried to a cap). See docs/wa-send.md.

WA_SEND_MAX_PER_POLL = 25    # actions handed out per poll (paces bursts, human-scale)
WA_SEND_MAX_ATTEMPTS = 5     # send errors before a row is parked as 'gave_up'
# A send still goes out this long after it was due (queued, or its scheduled
# time). Past it the bridge never gets it on its own: The user sends or cancels
# it (server.py held_sends). On 2026-11-18 two day-old replies would have gone
# out as soon as the bridge came back, long after they made sense.
SEND_STALE_AFTER_S = 180


class SendAction(BaseModel):
    action_id: str
    chat_id: str
    kind: str                          # "text" | "reply" | "react" | "edit" | "image"
    body: str                          # the text, or an image's caption
    target_stanza_id: Optional[str] = None
    target_participant: Optional[str] = None
    target_from_me: Optional[int] = None
    target_body: Optional[str] = None    # quoted message text (for the reply preview)
    # Full JIDs of the people `body` @-mentions, resolved at enqueue time
    # (server._mention_jids). The bridge puts them in ContextInfo.MentionedJID,
    # which is what makes a WhatsApp client draw the digits as a name.
    mentions: list[str] = []
    # 'image' only. The bytes are NOT in here: The bridge fetches them from
    # /wa-web/send/media/{action_id}, which keeps a multi-MB blob out of a payload
    # the bridge re-fetches on every poll. The thumbnail IS, because it is a few
    # KB and WhatsApp wants it inside the message itself (see send_outbox).
    media_mime: Optional[str] = None
    thumbnail_b64: Optional[str] = None


# The bridge's heartbeat is its send poll (every 2 s). It says each time whether
# it is connected to WhatsApp. On 2026-11-16 WhatsApp refused our protocol
# version, the bridge halted, and the app showed stale data for a day and
# queued sends that never went out, with no sign of it. Server start counts as
# a heartbeat, so a restart is not reported as an outage.
BRIDGE_DOWN_AFTER_S = 30
_bridge_seen = {"at": time.time(), "disconnected_since": None}


def bridge_status(now: float | None = None) -> tuple[Optional[str], Optional[int]]:
    """(reason, since) while WhatsApp messages cannot flow, else (None, None).
    reason is "bridge" when its polls stopped, "whatsapp" when it polls but has
    been disconnected from WhatsApp for BRIDGE_DOWN_AFTER_S."""
    now = time.time() if now is None else now
    at, lost = _bridge_seen["at"], _bridge_seen["disconnected_since"]
    if now - at > BRIDGE_DOWN_AFTER_S:
        return "bridge", int(at)
    if lost is not None and now - lost > BRIDGE_DOWN_AFTER_S:
        return "whatsapp", int(lost)
    return None, None


class SendPending(BaseModel):
    actions: list[SendAction] = []
    cap: int = WA_SEND_MAX_PER_POLL


@router.get("/wa-web/send/pending", response_model=SendPending)
async def wa_web_send_pending(request: Request,
                              connected: Optional[int] = None) -> SendPending:
    """Outbound actions the bridge should send now: The oldest `pending`
    wa_send_queue rows (FIFO, capped). Rows leave this set once the bridge acks
    `sent` or they exhaust their retries. A row is in it from when it is due
    (queued, or its send_at) for SEND_STALE_AFTER_S. Read-only. The bridge
    reports via /ack."""
    require_wa_web_token(request.headers.get("authorization"))
    now = int(time.time())
    _bridge_seen["at"] = now
    if connected == 0:
        _bridge_seen["disconnected_since"] = _bridge_seen["disconnected_since"] or now
        return SendPending()
    _bridge_seen["disconnected_since"] = None
    db = request.app.state.db
    # Ordered by when each one is due, so a scheduled send goes out after what
    # was queued before its time came, not before.
    async with db.execute(
        """SELECT action_id, chat_id, kind, body, target_stanza_id,
                  target_participant, target_from_me, target_body,
                  media_path, media_mime, mentions
           FROM wa_send_queue
           WHERE status = 'pending' AND attempts < ?
             AND COALESCE(send_at, created_at) BETWEEN ? AND ?
           ORDER BY COALESCE(send_at, created_at) ASC, action_id ASC
           LIMIT ?""",
        (WA_SEND_MAX_ATTEMPTS, now - SEND_STALE_AFTER_S, now,
         WA_SEND_MAX_PER_POLL)) as cur:
        rows = await cur.fetchall()
    actions = []
    for r in rows:
        thumb = None
        if r["kind"] == "image" and r["media_path"]:
            raw = SEND_OUTBOX_DIR / r["media_path"]
            if raw.is_file():
                data = send_outbox.jpeg_thumbnail(raw)
                thumb = base64.b64encode(data).decode() if data else None
        actions.append(SendAction(
            action_id=r["action_id"], chat_id=r["chat_id"], kind=r["kind"],
            body=r["body"], target_stanza_id=r["target_stanza_id"],
            target_participant=r["target_participant"],
            target_from_me=r["target_from_me"], target_body=r["target_body"],
            mentions=json.loads(r["mentions"] or "[]"),
            media_mime=r["media_mime"], thumbnail_b64=thumb))
    return SendPending(actions=actions)


@router.get("/wa-web/send/media/{action_id}")
async def wa_web_send_media(action_id: str, request: Request) -> FileResponse:
    """The bytes of one queued image, for the bridge to upload to WhatsApp.

    Kept out of the /pending payload so a multi-MB blob isn't re-serialized on
    every poll, and so a fetch that fails is one action's problem rather than the
    whole batch's. Served only while the row is still pending: Once acked the file
    is gone, and a stale request must 404 rather than resend a picture."""
    require_wa_web_token(request.headers.get("authorization"))
    db = request.app.state.db
    async with db.execute(
        "SELECT media_path, media_mime FROM wa_send_queue "
        "WHERE action_id = ? AND kind = 'image' AND status = 'pending'",
        (action_id,)) as cur:
        row = await cur.fetchone()
    if row is None or not row["media_path"]:
        raise HTTPException(status_code=404, detail="no pending image for that action")
    # Resolved and re-checked against the outbox: media_path is a bare filename we
    # wrote ourselves, and this is the one place it becomes a path again.
    path = (SEND_OUTBOX_DIR / row["media_path"]).resolve()
    if not path.is_file() or path.parent != SEND_OUTBOX_DIR.resolve():
        raise HTTPException(status_code=404, detail="image bytes are gone")
    return FileResponse(path, media_type=row["media_mime"] or "application/octet-stream")


class SendAck(BaseModel):
    action_id: str
    result: str                        # "sent" | "error"
    detail: Optional[str] = None       # wa message id on success, error text otherwise


class SendAckIn(BaseModel):
    acks: list[SendAck] = []


class SendAckResult(BaseModel):
    recorded: int


async def drop_outbox_file(db, action_id: str) -> None:
    """Delete a queued image's bytes once the action is finished with them. The
    row stays (it is the audit trail). Only the blob goes."""
    async with db.execute(
        "SELECT media_path FROM wa_send_queue WHERE action_id = ?",
        (action_id,)) as cur:
        row = await cur.fetchone()
    if row is None or not row["media_path"]:
        return
    _unlink(SEND_OUTBOX_DIR / row["media_path"])


@router.post("/wa-web/send/ack", response_model=SendAckResult)
async def wa_web_send_ack(body: SendAckIn, request: Request) -> SendAckResult:
    """Record each send outcome. 'sent' is terminal. 'error' bumps the attempt count
    and stays pending until it hits WA_SEND_MAX_ATTEMPTS, then parks as 'gave_up' so a
    persistently-failing action can't loop forever."""
    require_wa_web_token(request.headers.get("authorization"))
    recorded = 0
    async with write_tx(request.app.state) as db:
        for a in body.acks:
            if a.result not in ("sent", "error"):
                continue
            if a.result == "sent":
                await db.execute(
                    "UPDATE wa_send_queue SET status='sent', detail=?, "
                    "updated_at=strftime('%s','now') WHERE action_id=?",
                    (a.detail, a.action_id))
                await drop_outbox_file(db, a.action_id)
            else:
                await db.execute(
                    "UPDATE wa_send_queue SET attempts = attempts + 1, detail=?, "
                    "updated_at=strftime('%s','now') "
                    "WHERE action_id=? AND status='pending'",
                    (a.detail, a.action_id))
            recorded += 1
        async with db.execute(
            "SELECT action_id FROM wa_send_queue "
            "WHERE status='pending' AND attempts >= ? AND media_path IS NOT NULL",
            (WA_SEND_MAX_ATTEMPTS,)) as cur:
            exhausted = [r["action_id"] for r in await cur.fetchall()]
        await db.execute(
            "UPDATE wa_send_queue SET status='gave_up' "
            "WHERE status='pending' AND attempts >= ?", (WA_SEND_MAX_ATTEMPTS,))
        # An action that will never be sent has no reason to keep its bytes
        # either: Nothing else ever visits the outbox, so this is its only sweep.
        for action_id in exhausted:
            await drop_outbox_file(db, action_id)
    return SendAckResult(recorded=recorded)


# --------------------------------------------- POST wa-web live reactions --
# Live emoji reactions the bridge captured (bridge/shape.go shapeReaction). The
# phone-backup path (repair_stanza_ids.import_reactions) stays the periodic source
# of truth. This fills the gap between backups so a reaction shows within a flush
# instead of waiting for the next backup ingest. Keyed by (target message via
# stanza_id, reactor). Emoji "" means the reactor removed their reaction.


class ReactionIn(BaseModel):
    chat_id: str
    target_stanza_id: str        # full wire id of the reacted-to message
    actor: str                   # reactor's bared JID (stable per person)
    emoji: str                   # "" = reaction removed
    from_me: bool = False        # I reacted, the only path that knows this
    ts: Optional[int] = None


class ReactionsIn(BaseModel):
    reactions: list[ReactionIn] = []


class ReactionsResult(BaseModel):
    applied: int
    unmatched: int               # target message not ingested yet (skipped)


@router.post("/wa-web/reactions", response_model=ReactionsResult)
async def ingest_wa_web_reactions(body: ReactionsIn, request: Request) -> ReactionsResult:
    """Upsert live reactions. Each targets a message by its full wire id
    (messages.stanza_id). A reaction whose target isn't ingested yet is counted as
    unmatched and skipped (best-effort: The backup path recovers it later). An
    empty emoji removes that reactor's reaction. Idempotent per (msg, actor)."""
    require_wa_web_token(request.headers.get("authorization"))
    applied = unmatched = 0
    async with write_tx(request.app.state) as db:
        for r in body.reactions:
            async with db.execute(
                "SELECT msg_id FROM messages WHERE stanza_id = ? AND chat_id = ?",
                (r.target_stanza_id, r.chat_id)) as cur:
                row = await cur.fetchone()
            if row is None:
                unmatched += 1
                continue
            msg_id = row["msg_id"]
            if r.emoji == "":
                await db.execute(
                    "DELETE FROM reactions WHERE msg_id = ? AND actor = ?",
                    (msg_id, r.actor))
            else:
                # The emoji is the point of the update. One person holds ONE
                # reaction, so changing it arrives as the same (msg, actor) with a
                # different emoji: Leaving that column alone (as this did until
                # 2026-08-14) pins the pill to whatever they reacted with first.
                await db.execute(
                    "INSERT INTO reactions (msg_id, actor, emoji, ts, from_me) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(msg_id, actor) DO UPDATE SET "
                    "emoji = excluded.emoji, ts = excluded.ts, "
                    "from_me = excluded.from_me",
                    (msg_id, r.actor, r.emoji, r.ts, int(r.from_me)))
            applied += 1
    if applied:  # a reaction landed/cleared on a visible message → refetch
        _notify_changed(request.app)
    return ReactionsResult(applied=applied, unmatched=unmatched)


# ------------------------------------------- POST wa-web delivery/read receipts --
# Delivery/read receipts on messages I sent (bridge/receipt.go): The ✓✓ ticks.
# Live-only: WhatsApp pushes each receipt once, so there is no periodic source to
# reconcile against (unlike reactions, which the phone backup can recover). One row
# per (message, recipient, kind). See db/schema.sql message_receipts.


class ReceiptIn(BaseModel):
    chat_id: str
    target_stanza_id: str        # full wire id of the message that was received/read
    actor: str                   # the RECIPIENT's JID (LID already resolved to a PN)
    kind: str                    # delivered | read | played
    ts: Optional[int] = None


class ReceiptsIn(BaseModel):
    receipts: list[ReceiptIn] = []


class ReceiptsResult(BaseModel):
    applied: int
    unmatched: int               # target message not ingested yet, or not mine


_RECEIPT_KINDS = {"delivered", "read", "played"}


@router.post("/wa-web/receipts", response_model=ReceiptsResult)
async def ingest_wa_web_receipts(body: ReceiptsIn, request: Request) -> ReceiptsResult:
    """Record delivery/read receipts, keyed by (message, recipient, kind).

    Two guards define what may land. The target must resolve by full wire id
    (``messages.stanza_id``) like a reaction does, AND it must be a message of
    MINE (``from_me = 1``): A receipt is by definition about something I sent, so
    anything else is a mis-addressed row that would claim someone read a message
    they wrote. Both cases count as unmatched and are dropped.

    First write wins: A receipt records that something happened at a moment, and
    WhatsApp re-sends them freely, so a replay must not move the timestamp."""
    require_wa_web_token(request.headers.get("authorization"))
    applied = unmatched = 0
    async with write_tx(request.app.state) as db:
        for r in body.receipts:
            if r.kind not in _RECEIPT_KINDS:
                unmatched += 1
                continue
            async with db.execute(
                "SELECT msg_id FROM messages "
                "WHERE stanza_id = ? AND chat_id = ? AND from_me = 1",
                (r.target_stanza_id, r.chat_id)) as cur:
                row = await cur.fetchone()
            if row is None:
                unmatched += 1
                continue
            await db.execute(
                "INSERT INTO message_receipts (msg_id, actor, kind, ts) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(msg_id, actor, kind) DO NOTHING",
                (row["msg_id"], r.actor, r.kind, r.ts))
            applied += 1
    if applied:  # ticks changed on a visible message → refetch
        _notify_changed(request.app)
    return ReceiptsResult(applied=applied, unmatched=unmatched)
