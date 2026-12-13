#!/usr/bin/env python3
"""Turn cluster labels into candidate interests: The suggestions tier (PR4).

cluster_threads.py labels each thread cluster with a short label and a one-line
summary. That prose is already an interest, just one nobody asked for: Same
table, same expand/judge pipeline, differing only in `source='auto'` and
`subscribed=0`. This mirrors those labels into `interests` so the app can offer
them, and subscribing is then a flag flip rather than a conversion.

Three things stand between the raw labels and a useful tier, and one batched call
does all of them:

  - DUPLICATES. k-means has no reason to give one cluster per subject: The
    current 32 contain three "Social gatherings and events" and two "Tax
    Paperwork Basics". Dedup runs against the other candidates, against what
    the reader already subscribed to, and against what they dismissed, so a
    rejected suggestion stays rejected.
  - NON-INTERESTS. About a third of the labels name a way of talking rather than
    a subject: "Humor and Social Banter", "Media Sharing and Reactions",
    "Holiday and Greetings". They cluster well and are worthless to track, and a
    tier led by them reads as broken.
  - PROSE THE JUDGE CAN ACT ON. A cluster summary describes a cluster, in the
    third person and with nothing excluded: "Discussions revolve around AI's
    influence on programming jobs...". Mirrored into `description` that became
    the judge's whole instruction, and the two subscribed auto interests scored
    worst of everything measured, both for near-misses their prose never ruled
    out. So the call rewrites each one: What counts, then a "Not:" clause. See
    decision 25: The reader's prose is the only lever the judge has, and a
    suggestion has to arrive with that lever already pulled.

Decision 3 chose an LLM equivalence call over vector similarity: Prose in,
judgment out, no cosine threshold to tune. The call is cached in `llm_artifacts`
on its inputs, so the nightly re-run is free while the clusters and the reader's
own interests hold still.

Usage:
    uv run suggest_interests.py [--db PATH] [--dry-run] [--refresh]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3

import genai_usage
from config import (
    DEFAULT_DB, INTEREST_MAX_SUGGESTIONS, INTEREST_MODEL, INTEREST_PROMPT_VER,
)
from interests import _call_json, _client

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("suggest_interests")

# The clustering method whose labels become suggestions. cluster.py's legacy
# per-message topics are not a candidate source: They label message neighbourhoods
# rather than conversations, and they are being retired.
METHOD = "thread_kmeans"


def cluster_candidates(conn: sqlite3.Connection) -> list[dict]:
    """Labeled clusters as {label, summary}, biggest first.

    Unlabeled clusters have no prose to judge with and are skipped rather than
    suggested by label alone.

    Size order is the ranking the cap in `triage` truncates on. Thread count is a
    crude proxy for "worth tracking", but it is the only signal here that is not
    arbitrary, and a subject the archive returns to constantly is a better
    suggestion than one it touched twice."""
    rows = conn.execute(
        "SELECT t.label, t.summary, COUNT(tt.thread_id) AS n FROM topics t "
        "LEFT JOIN thread_topics tt ON tt.topic_id = t.topic_id "
        "WHERE t.method = ? AND t.label IS NOT NULL AND TRIM(t.label) <> '' "
        "GROUP BY t.topic_id ORDER BY n DESC, t.topic_id", (METHOD,)).fetchall()
    return [{"label": r[0], "summary": r[1] or ""} for r in rows]


def reader_entries(conn: sqlite3.Connection) -> list[dict]:
    """What the reader has already decided on: Subscribed or dismissed. Both
    suppress a candidate, for opposite reasons: One is already tracked, the other
    was explicitly turned down and must not come back with the next re-cluster.

    `label` is nullable and briefly absent after `interests.py --rename` until
    the app re-derives it, so an entry falls back to its description. Dropping
    such a row instead would quietly retract a tombstone."""
    rows = conn.execute(
        "SELECT label, description, subscribed FROM interests "
        "WHERE subscribed = 1 OR dismissed_at IS NOT NULL "
        "ORDER BY interest_id").fetchall()
    return [{"label": r[0] or r[1] or "", "description": r[1] or "",
             "state": "tracked" if r[2] else "rejected"} for r in rows]


_TRIAGE_PROMPT = (
    "Clustering someone's WhatsApp archive produced these candidate topics. "
    "Decide which are worth offering as things to TRACK: Subjects the reader "
    "could ask to be told about whenever they come up.\n\n"
    "Candidates:\n{candidates}\n\n"
    "The reader has already decided on these:\n{existing}\n\n"
    "Drop a candidate when:\n"
    "- It covers the same SUBJECT as another candidate, or as one of the reader's "
    "entries above. Judge the subject, not the wording: 'Lisbon Startup "
    "Resources', 'Startup & Co-founder Search' and 'Portuguese Business & Startup "
    "Networking' are one subject in three phrasings, and offering all three reads "
    "as a bug. Keep the clearest, drop the rest. A rejected entry means that "
    "subject was turned down: do not offer it again.\n"
    "- It names a way of talking rather than a subject. 'Media sharing and "
    "reactions', 'Humor and banter', 'Holiday greetings' describe what a chat IS. "
    "There is nothing to go looking for later.\n"
    "- It is broad enough that most messages would match it: 'Logistics', "
    "'Personal updates', 'Group coordination'.\n\n"
    "Keep a candidate when someone could plausibly say 'tell me when this comes "
    "up': named things, specific subjects, recurring practical needs.\n\n"
    "Keep at most {max_keep}. This is a list someone scans in one sitting and "
    "picks from, so a shorter sharper one beats a complete one.\n\n"
    "For every candidate, first write `description`: the instruction a judge "
    "reads to decide one message at a time. The summary above is not that: It "
    "describes a cluster and rules nothing out. Write what counts, then a 'Not:' "
    "clause naming the near-misses that share its words. Address the reader's "
    "subject, not the conversation:\n"
    "  summary: 'Discussions revolve around AI's influence on programming jobs, "
    "LLM coding capabilities, and AI assistants.'\n"
    "  description: 'AI used to write or maintain software: coding assistants, "
    "what LLMs can and cannot do at coding, what it does to programming jobs. "
    "Not: AI applied to other fields (recruiting, marketing, SEO), and not "
    "product launches or events that merely mention AI.'\n"
    "Two sentences at most, in the candidate's own language.\n\n"
    'Respond as JSON: {{"results": [{{"i": <candidate number>, "description": '
    '"<the prose above>", "keep": true|false, "same_as": <the candidate number '
    'this repeats, or -1>, "why": "<at most 8 words>"}}]}} with one entry per '
    "candidate."
)

# `same_as` is a NUMBER, not prose, so the mutual-deferral failure is checkable in
# code: See resolve(). Asked for free-text reasons, the model dropped all three
# "Social gatherings" candidates, each citing the others, and the subject vanished.
#
# `description` comes BEFORE `keep` because the model emits keys in schema order:
# it has to state what the subject actually is before it may rule on it, and a
# candidate whose scope cannot be written down is the "way of talking" case the
# prompt asks it to drop. Same forcing function as the judge (decision 7).
_TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {"i": {"type": "integer"},
                       "description": {"type": "string"},
                       "keep": {"type": "boolean"},
                       "same_as": {"type": "integer"}, "why": {"type": "string"}},
        "required": ["i", "description", "keep", "same_as", "why"],
    }}},
    "required": ["results"],
}


def _render(candidates: list[dict], existing: list[dict]) -> tuple[str, str]:
    cands = "\n".join(
        f'{i}. {c["label"]}: {c["summary"]}' for i, c in enumerate(candidates))
    ex = "\n".join(
        f'- [{e["state"]}] {e["label"]}: {e["description"]}' for e in existing)
    return cands, ex or "- (nothing yet)"


def drop_known(candidates: list[dict], existing: list[dict]) -> list[dict]:
    """Candidates the reader has already decided on BY NAME, removed in code.

    The prompt asks for this and the model handles paraphrases well, but it kept
    "AI in Software Development" while the reader was subscribed to an interest of
    that exact name, so the tier offered a subject already on the list above it,
    which reads as the app having lost track of itself. An identical name is not a
    judgment call, so it stops being sent to a judge. Paraphrases still are.

    Matching a DISMISSED entry drops it too: That name was turned down, and a
    tombstone that only works when the model cooperates is not a tombstone."""
    known = {" ".join(e["label"].lower().split()) for e in existing}
    return [c for c in candidates
            if " ".join(c["label"].lower().split()) not in known]


def input_hash(candidates: list[dict], existing: list[dict]) -> str:
    """Cache key: The rendered inputs AND the prompt itself.

    The prompt has to be in here. `prompt_ver` is shared with term expansion, so
    bumping it to invalidate a triage would force a paid re-expansion of every
    interest, and leaving it alone would serve a stale triage forever after a
    prompt edit. Hashing the template makes this cache invalidate itself."""
    h = hashlib.sha256()
    for part in (*_render(candidates, existing), _TRIAGE_PROMPT):
        h.update(part.encode())
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _cached(conn: sqlite3.Connection, ih: str) -> list | None:
    row = conn.execute(
        "SELECT output FROM llm_artifacts WHERE scope='interest' AND kind='suggest' "
        "AND model=? AND prompt_ver=? AND input_hash=?",
        (INTEREST_MODEL, INTEREST_PROMPT_VER, ih)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def _store(conn: sqlite3.Connection, ih: str, results: list) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO llm_artifacts "
        "(scope, scope_id, kind, model, prompt_ver, input_hash, output) "
        "VALUES ('interest', ?, 'suggest', ?, ?, ?, ?)",
        (ih, INTEREST_MODEL, INTEREST_PROMPT_VER, ih, json.dumps(results)))
    conn.commit()


def triage(conn: sqlite3.Connection, client, candidates: list[dict],
           existing: list[dict], refresh: bool = False) -> list[dict] | None:
    """One call: Which candidates survive dedup, and the prose each survivor keeps.

    Returns the survivors as {label, description} in their original order, or None
    if the call failed: The caller must not read that as "keep nothing" and wipe
    the tier. An empty list IS a real answer and does wipe it."""
    candidates = drop_known(candidates, existing)
    if not candidates:
        return []
    ih = input_hash(candidates, existing)
    results = None if refresh else _cached(conn, ih)
    if results is None:
        cands, ex = _render(candidates, existing)
        # Budget per candidate, since the model answers per candidate: The verdict
        # fields are a couple of tokens, the rewritten description most of the rest.
        results = _call_json(
            client, _TRIAGE_PROMPT.format(
                candidates=cands, existing=ex, max_keep=INTEREST_MAX_SUGGESTIONS),
            "results", _TRIAGE_SCHEMA, max_tokens=140 * len(candidates) + 200)
        if results is None:
            return None
        _store(conn, ih, results)

    # A missing or empty rewrite falls back to the cluster summary: Worse prose
    # beats a suggestion with none, and this also carries triages cached before
    # the field existed.
    written = {r["i"]: (r.get("description") or "").strip()
               for r in results if isinstance(r.get("i"), int)}
    kept = [{"label": candidates[i]["label"],
             "description": written.get(i) or candidates[i]["summary"]}
            for i in resolve(results, len(candidates))]
    # Enforce the ceiling here rather than trusting the prompt: Asked for at most
    # 15 the model returned 19, and varies run to run. Candidates arrive biggest
    # cluster first, so truncation drops the subjects the archive touches least.
    if len(kept) > INTEREST_MAX_SUGGESTIONS:
        logger.info("capping %d survivors at %d", len(kept), INTEREST_MAX_SUGGESTIONS)
        kept = kept[:INTEREST_MAX_SUGGESTIONS]
    return kept


def resolve(results: list[dict], n: int) -> list[int]:
    """Verdicts to surviving candidate indices, in candidate order.

    Two things the model gets wrong are repaired here rather than reprompted:

    A candidate nobody answered for is KEPT. Silence must not delete a
    suggestion: A junk row is visible and dismissable, a subject that is never
    offered is not.

    A duplicate group that dropped every member is revived at its first member.
    Observed live: All three "Social gatherings and events" candidates were
    dropped, each naming another as the one to keep, so the subject disappeared
    altogether. `same_as` makes that detectable, since the group is a set of
    indices rather than a sentence."""
    drop: dict[int, int] = {}          # index -> the index it defers to, or -1
    seen: set[int] = set()
    for r in results:
        i = r.get("i")
        if not isinstance(i, int) or not (0 <= i < n) or i in seen:
            continue
        seen.add(i)
        if r.get("keep"):
            continue
        same = r.get("same_as")
        drop[i] = same if isinstance(same, int) and 0 <= same < n and same != i else -1
        logger.info("drop %d: %s", i, r.get("why", ""))

    kept = {i for i in range(n) if i not in drop}

    # Follow each deferral chain until it reaches a kept candidate. If it instead
    # cycles, or ends on one dropped on its own merits, the whole group is gone,
    # revive its earliest member so the subject is still offered once.
    revived: set[int] = set()
    for i, target in drop.items():
        if target < 0:
            continue                     # dropped on its own merits, not as a dupe
        chain: list[int] = []
        cur = i
        while cur >= 0 and cur not in kept and cur not in chain:
            chain.append(cur)
            cur = drop.get(cur, -1)
        if cur in kept:
            continue
        # Only members dropped AS DUPLICATES may come back. A chain can run into
        # one dropped on its own merits ("a way of talking"), and reviving that
        # would put the junk candidate back precisely because something else
        # pointed at it.
        eligible = [x for x in chain if drop.get(x, -1) >= 0]
        if not eligible:
            continue
        first = min(eligible)
        if first not in revived:
            revived.add(first)
            logger.info("revive %d: Its whole duplicate group was dropped", first)

    return [i for i in range(n) if i in kept or i in revived]


def replace_suggestions(conn: sqlite3.Connection, kept: list[dict]) -> tuple[int, int]:
    """Swap the untouched auto rows for `kept`. Returns (added, removed).

    Only auto rows the reader has not acted on are replaced: A subscribed one is
    theirs now, and a dismissed one is a tombstone that has to outlive the cluster
    it came from, or the next re-cluster offers it straight back.

    Unchanged input is a no-op rather than a delete-and-reinsert, which would
    churn interest_ids nightly and cascade away every cached preview verdict for
    suggestions that did not move."""
    current = conn.execute(
        "SELECT label, COALESCE(description, '') FROM interests "
        "WHERE source = 'auto' AND subscribed = 0 AND dismissed_at IS NULL").fetchall()
    want = {(c["label"], c["description"]) for c in kept}
    if {(r[0], r[1]) for r in current} == want:
        return 0, 0

    cur = conn.execute(
        "DELETE FROM interests WHERE source = 'auto' AND subscribed = 0 "
        "AND dismissed_at IS NULL")
    conn.executemany(
        "INSERT INTO interests (label, description, source, subscribed) "
        "VALUES (?,?,'auto',0)", sorted(want))
    conn.commit()
    return len(want), cur.rowcount


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--dry-run", action="store_true",
                    help="triage and report, write nothing")
    ap.add_argument("--refresh", action="store_true",
                    help="ignore the cached triage and call again")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    # ON DELETE CASCADE clears a dropped suggestion's terms and verdicts. Without
    # this pragma those rows outlive the interest and the next insert inherits
    # them by id.
    conn.execute("PRAGMA foreign_keys = ON")

    candidates = cluster_candidates(conn)
    if not candidates:
        logger.error("no labeled %s clusters: Run cluster_threads.py first", METHOD)
        return 1
    existing = reader_entries(conn)
    logger.info("%d candidates, %d reader entries", len(candidates), len(existing))

    client = _client()
    if client is None:
        return 1
    kept = triage(conn, client, candidates, existing, args.refresh)
    genai_usage.log_report("suggest_interests")
    if kept is None:
        logger.error("triage call failed: Leaving the current suggestions alone")
        return 1
    logger.info("kept %d of %d", len(kept), len(candidates))

    if args.dry_run:
        for c in kept:
            print(f'  {c["label"]}: {c["description"]}')
        return 0
    added, removed = replace_suggestions(conn, kept)
    logger.info("suggestions: +%d -%d%s", added, removed,
                "" if added or removed else " (unchanged)")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
