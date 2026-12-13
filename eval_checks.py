#!/usr/bin/env python3
"""Hand-judged regression checks for the disentangle prompt.

eval_disentangle.py answers "is another model better". This answers the other
question: "did my prompt edit break something I already know the answer to".

Each check was written after READING a day's messages and deciding, by hand,
what belongs together. So a check encodes the answer, not a metric standing in
for it. `same(a, b, ...)` says those message numbers must land in one group,
`apart(a, b)` in different ones, `spread(lo, hi, k_lo, k_hi)` that a span is cut
into between k_lo and k_hi groups, and `solo(m)` that a message stands alone.

Cuts come from eval-cache.json, the same cache eval_disentangle.py fills, keyed
on the prompt version AND the model. So editing the prompt costs one call per
pinned day (cents) and re-running afterwards costs nothing.

`--models` scores several models on the same pinned days, side by side. That is
the one comparison eval_disentangle.py cannot make: It has no ground truth, so
it ranks models on metrics that stand in for quality (how many groups, how the
count tracks day size). These checks ARE the ground truth, so a model either
gets a day right or it does not. Use it to decide which model to run. A model
already in the cache costs nothing, so adding one candidate pays for one model.

`--runs N` asks each model N times. A model does not give the same cut twice,
so one run cannot tell a model that is worse from one that was unlucky. Each
cell then says how many runs passed, and every check that failed a run prints
the number behind it per run (how many threads, how big a group). Runs are
cached too: Run 1 is the plain cut, so `--runs 3` pays for two more per model.

`--prompts FILE` scores draft prompts next to the shipped one, before any of
them ships. The file is JSON, {"name": "template"}, each template in the shape
of disentangle._PROMPT. A draft is cached under a hash of its text, so editing
it re-asks and scoring it again unchanged is free. `-` reads stdin, which is how
`ut eval-checks` hands a local file to the server without a deploy.

THE SAMPLE IS PINNED BY DAY, not re-selected. eval_disentangle.py samples days
by size stratum, and that selection MOVES as the archive grows: Two weeks after
these checks were written, one of their days had already dropped out of it,
which would have silently retired its checks. The pinned keys (eval_pins.py,
private) ARE the sample now, and the message text for exactly those days is written out on the
first run (`--build` forces a rebuild). That file is never committed: The
archive is where message text lives, not git.

A day whose text, timing or reply edges have changed since the checks were
written is reported as DRIFTED. Its checks still run, but their message numbers
may no longer mean what the person who wrote them saw.

The archive lives on the server, so this runs there:

    ut eval-checks                     # build the sample if needed, then check
    ut eval-checks gpt-5.6-luna,gemini-3.8-flash    # score both, side by side
    ut eval-checks gpt-5.6-luna,gemini-3.8-flash 3  # each three times
    ut eval-checks gpt-6-luna 3 --prompts drafts.json   # v5 against the drafts
    uv run eval_checks.py --db PATH    # the same thing, against any copy
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

from config import (
    DEFAULT_DB, DISENTANGLE_MODEL, DISENTANGLE_PROMPT_VER, THREAD_DAY_CUT_HOUR,
    THREAD_TZ)
import disentangle as D
import genai_usage
import llm_provider
from rate_limit import RateLimiter
from thread import chat_day

DEFAULT_SAMPLE = "eval/sample.jsonl"


# --- the predicates a check is written in ------------------------------------
# All four take `p`, a message number → group index map. A number the model left
# out of every group is absent from `p`, which is a fail for `same` and `solo`
# rather than a crash: Dropping a message is not a way to pass.

#
# `fn.shows` is the number a failed check prints, so a fail says how far off it
# was: The groups the messages landed in, or the size of the one that should be
# alone. `apart` has none worth printing.

def same(*nums):
    def fn(p):
        gs = {p.get(n) for n in nums}
        return len(gs) == 1 and None not in gs
    fn.shows = lambda p: len({p[n] for n in nums if n in p})
    return fn


def apart(a, b):
    return lambda p: p.get(a) is not None and p.get(a) != p.get(b)


def spread(lo, hi, k_lo, k_hi):
    def groups(p):
        return len({p[n] for n in range(lo, hi + 1) if n in p})
    fn = lambda p: k_lo <= groups(p) <= k_hi  # noqa: E731
    fn.shows = groups
    return fn


def solo(n):
    def size(p):
        return sum(1 for g in p.values() if g == p[n]) if n in p else 0
    fn = lambda p: size(p) == 1  # noqa: E731
    fn.shows = size
    return fn


# --- what I judged to be true, by hand ---------------------------------------
# The pinned days and their checks are private: They name real chat days. They
# live in the gitignored eval_pins.py (format: eval_pins.example.py), which
# load_pins() fills in. `hash` in a day is disentangle._hash over the day's
# messages as they were pinned. It guards the message NUMBERS: They are
# positions in the day, so one message added to or removed from it silently
# re-points every check after it. `n` is there to read, not to compare.
DAYS: list[dict] = []
CHECKS: list[tuple] = []


def load_pins() -> bool:
    """Fill DAYS and CHECKS from eval_pins.py. False, with a hint, if absent."""
    global DAYS, CHECKS
    try:
        import eval_pins
    except ModuleNotFoundError as e:
        if e.name != "eval_pins":
            raise
        print("Pins are private. Copy eval_pins.example.py to eval_pins.py "
              "and fill in your own days.", file=sys.stderr)
        return False
    DAYS, CHECKS = eval_pins.DAYS, eval_pins.CHECKS
    return True


def day_messages(conn, chat_id: str, day: str) -> list[tuple]:
    """The rows disentangle._render expects, for one chat-day.

    Filtered with thread.chat_day rather than a SQL date expression: The day is
    cut at 04:00 in THREAD_TZ, and SQLite's `localtime` is whatever the machine
    running this happens to be set to. The ts window is a coarse prefilter only,
    wide enough that no timezone can move a message out of it."""
    midnight = dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc)
    lo = int(midnight.timestamp()) - 2 * 86400
    hi = int(midnight.timestamp()) + 3 * 86400
    rows = conn.execute(
        f"""SELECT m.msg_id, m.from_me, m.sender, {D._BODY}, m.ts, m.key_id,
                   m.reply_key_id
            FROM messages m
            WHERE m.chat_id = ? AND m.is_meta = 0 AND m.ts BETWEEN ? AND ?
            ORDER BY m.ts, m.msg_id""", (chat_id, lo, hi)).fetchall()
    tz = ZoneInfo(THREAD_TZ)
    return [tuple(r) for r in rows
            if chat_day(r[4], tz, THREAD_DAY_CUT_HOUR) == day]


def build(db: str, sample: Path) -> None:
    """Write the messages of exactly the pinned days, one JSON object per line."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    sample.parent.mkdir(parents=True, exist_ok=True)
    with sample.open("w") as out:
        for d in DAYS:
            msgs = day_messages(conn, d["chat_id"], d["day"])
            if not msgs:
                print(f"EMPTY  {d['chat_id']} {d['day']}: not in this archive")
                continue
            h = D._hash(msgs)
            out.write(json.dumps(
                {"chat_id": d["chat_id"], "day": d["day"], "n": len(msgs),
                 "hash": h, "msgs": msgs}, ensure_ascii=False) + "\n")
            print(f"{len(msgs):4d} msgs  {d['chat_id']} {d['day']}  {h}")


def load(sample: Path) -> dict:
    """The pinned days from the sample file, keyed (chat_id, day)."""
    out = {}
    for line in sample.open():
        r = json.loads(line)
        # json has no tuples, and _render unpacks positionally.
        out[(r["chat_id"], r["day"])] = {**r, "msgs": [tuple(m) for m in r["msgs"]]}
    return out


def part(groups) -> dict:
    """A cut as message number → group index."""
    return {n: i for i, g in enumerate(groups or [])
            for n in g.get("messages", [])}


def cuts_for(model: str, days: dict, cache: dict, run: int = 0,
             template: str | None = None) -> tuple[dict, int]:
    """Each pinned day's cut under `model` in `run`, and the calls that cost.
    `template` is a draft prompt, None the shipped one.

    The cache key carries the model and the prompt version, so a second model
    pays for itself once and every re-run after that is free. That is what makes
    a sweep cheap enough to run on every prompt edit."""
    client, limiter, called = None, RateLimiter(rpm=0), 0
    out = {}
    for d in DAYS:
        k = (d["chat_id"], d["day"])
        row = days.get(k)
        if row is None:
            continue
        # Run 0 keeps the key it always had, so the cuts cached before --runs
        # existed still count as the first run.
        ver = draft_ver(template) if template else DISENTANGLE_PROMPT_VER
        key = f"{model}|{ver}|{k[0]}|{k[1]}"
        if run:
            key += f"|run{run + 1}"
        # A failed cut (None) is asked again: An outage or an empty credit
        # balance must not stay cached as the model's answer.
        if cache.get(key) is None:
            client = client or llm_provider.make_client(model)
            cache[key] = D.disentangle_one(client, row["msgs"], limiter,
                                           model=model, template=template)
            called += 1
        # None, not {}: disentangle_one returns None when the model never gave a
        # usable answer, and a model that cannot cut a day is not the same as one
        # that cuts it wrong. Collapsing the two flatters the model that failed.
        out[k] = part(cache[key]) if cache[key] else None
    return out, called


def draft_ver(template: str) -> str:
    """The cache's prompt version for a draft: Its text, hashed."""
    return f"draft-{hashlib.sha256(template.encode()).hexdigest()[:12]}"


def load_drafts(path: str) -> dict[str, str]:
    """Draft prompts by name, checked before any of them is paid for: A template
    that does not format fails every call it makes, one day at a time."""
    drafts = json.loads(sys.stdin.read() if path == "-" else Path(path).read_text())
    for name, t in drafts.items():
        try:
            t.format(n=1, max_words=1, body="")
        except (KeyError, IndexError, ValueError) as e:
            raise SystemExit(f"prompt {name!r} does not format: {e!r}") from None
        if "{body}" not in t:
            raise SystemExit(f"prompt {name!r} never shows the messages ({{body}})")
    return drafts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--sample", default=DEFAULT_SAMPLE)
    ap.add_argument("--build", action="store_true",
                    help="rebuild the sample from the archive even if it exists")
    ap.add_argument("--models", default=DISENTANGLE_MODEL,
                    help="CSV. Several scores them on the same days, side by "
                         "side (default: the configured disentangle model)")
    ap.add_argument("--runs", type=int, default=1,
                    help="ask each model this many times (default: 1)")
    ap.add_argument("--prompts", default=None,
                    help='JSON {"name": "template"} of draft prompts to score '
                         "beside the shipped one, - for stdin")
    ap.add_argument("--cache", default="eval-cache.json")
    args = ap.parse_args()
    drafts = load_drafts(args.prompts) if args.prompts else {}
    if not load_pins():
        return 1

    sample = Path(args.sample)
    if args.build or not sample.exists():
        build(args.db, sample)
    days = load(sample)
    # A day pinned after the sample was written: Rebuild, or its checks read "--".
    if any((d["chat_id"], d["day"]) not in days for d in DAYS) and not args.build:
        build(args.db, sample)
        days = load(sample)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    # One column per model and prompt: (label, model, template or None).
    cols = [(m if not drafts else f"{m} {name}", m, t) for m in models
            for name, t in [(DISENTANGLE_PROMPT_VER, None), *drafts.items()]]
    # Once, not once per model: The day is what drifted, and the warning is
    # about the CHECKS, which every column is scored against.
    for d in DAYS:
        row = days.get((d["chat_id"], d["day"]))
        if row and d["hash"] and row["hash"] != d["hash"]:
            print(f"DRIFTED  {d['chat_id']} {d['day']}: the day changed since "
                  f"the checks were written ({d['hash']} -> {row['hash']})")

    cache_path = Path(args.cache)
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    runs = range(max(args.runs, 1))
    cuts, called = {}, 0
    for c, m, t in cols:
        for r in runs:
            cuts[c, r], n = cuts_for(m, days, cache, r, t)
            called += n
            # Written after every run, not at the end: A sweep is the one run
            # long enough to die halfway, and a lost cut is a call paid for twice.
            if n:
                cache_path.write_text(json.dumps(cache))

    # Columns are numbered, with the names below. A model name is up to 21
    # characters and there can be six of them, which no terminal fits.
    w = max(len(desc) for _c, _d, desc, _fn in CHECKS)
    print(f"\n{'':<{w}}  " + "".join(f"{i + 1:>6}" for i in range(len(cols))))
    passed, failed = [0] * len(cols), [set() for _c in cols]
    misses = []  # (desc, fn, k) for every check that failed a run
    for chat_id, day, desc, fn in CHECKS:
        k, cells, missed = (chat_id, day), [], False
        for i, (c, _m, _t) in enumerate(cols):
            if k not in cuts[c, 0]:
                cells.append("--")          # the day is not in this archive
                continue
            oks = 0
            for r in runs:
                if cuts[c, r][k] is None:
                    failed[i].add((k, r))   # the model gave no usable cut
                else:
                    oks += bool(fn(cuts[c, r][k]))
            passed[i] += oks
            missed |= oks < len(runs)
            if len(runs) > 1:
                cells.append(f"{oks}/{len(runs)}")
            elif (k, 0) in failed[i]:
                cells.append("xx")
            else:
                cells.append("ok" if oks else "..")
        print(f"{desc:<{w}}  " + "".join(f"{c:>6}" for c in cells))
        if missed and hasattr(fn, "shows"):
            misses.append((desc, fn, k))
    if len(runs) > 1:
        print("\n  n/N = right in n of N runs   -- = day not in this archive")
    else:
        print("\n  ok = right   .. = wrong   xx = no cut from the model"
              "   -- = day not in this archive")

    # The number behind each fail, one per run: Too many threads and too few
    # fail the same `spread`, and only this says which one it was.
    if misses:
        print("\nfailed checks, per run (threads, or the size of the group):")
    for desc, fn, k in misses:
        per = [" ".join("xx" if cuts[c, r][k] is None
                        else str(fn.shows(cuts[c, r][k])) for r in runs)
               if k in cuts[c, 0] else "--" for c, _m, _t in cols]
        print(f"{desc:<{w}}  " + "   ".join(f"{i + 1}: {p}" for i, p in enumerate(per)))
    print(f"\nprompt {DISENTANGLE_PROMPT_VER}, {called} new calls")
    for i, (c, _m, _t) in enumerate(cols):
        # A failed day is reported separately, never as a wrong answer. It is a
        # worse result than a wrong cut, and the score alone cannot say so.
        note = (f"   ({len(failed[i])} of {len(days) * len(runs)} day-runs gave"
                " no cut)") if failed[i] else ""
        print(f"  {i + 1}  {passed[i]:>3}/{len(CHECKS) * len(runs)}  {c}{note}")
    if called:
        genai_usage.log_report("eval_checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
