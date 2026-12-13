#!/usr/bin/env python3
"""Compare disentanglement models on our own days, since no public benchmark
measures this task.

Two passes over the same sample, from cheapest evidence to most expensive:

  1. Metrics with no ground truth. The telling one is `slope`: How many more
     groups a model finds as a day gets bigger. Our production cut is nearly
     flat (~3.5 groups whether the day has 17 messages or 203), which a
     203-message day does not deserve. A model that tracks day size is doing
     the job the flat one is not. Coverage, duplicates and failures ride along
     as guardrails: A model that "splits" by dropping messages is not better.

  2. Pairwise LLM judging. For each day the judge sees the messages and two
     cuts, blinded and in a randomized order, and says which is better. It
     tells you whether a difference exists, fast. On its own it is weak
     evidence (the judge is the same kind of thing being judged), so it ranks
     candidates rather than settling them.

`--prompts FILE` turns the same two passes on draft prompts instead of models:
Every draft runs on the one model, and the judge sees each draft against the
shipped prompt on every sampled day where the two cut differently. Its per-day
verdicts are the point: They say which days to hand-label next, so the checks
in eval_checks.py grow where a draft actually changes something.

Neither replaces a hand-labeled gold set. They are what is worth running BEFORE
spending anyone's afternoon labeling.

Writes nothing to the database: The DB is opened read-only and model output is
cached in a JSON file, so a re-run costs nothing and never touches the archive.

Usage:
    uv run eval_disentangle.py [--db PATH] [--models CSV] [--days N] [--seed N]
                               [--judge MODEL] [--cache PATH] [--min-msgs N]
                               [--prompts FILE]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import random
import sqlite3
import statistics
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from config import DEFAULT_DB, THREAD_DAY_CUT_HOUR, THREAD_TZ
import disentangle as D
from eval_checks import draft_ver, load_drafts
import genai_usage
import llm_provider
from rate_limit import RateLimiter
from thread import chat_day

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
logger = logging.getLogger("eval")

# The incumbent first: Every judged pair is "this candidate vs what we run", and
# the first entry is what we run. The three Gemini candidates are a config-only
# switch (same SDK, same key); luna needs the OpenAI path.
#
# 3.8-flash stands for the whole 3.5-3.8 Flash band rather than all four being
# here: It is the newest, it is the same 0.75/3.75 as 3.7, and 3.5 and 3.6 are
# DEARER at 1.50/7.50 and 1.50/9.00. Nothing in that band beats it on either
# axis. Note there is no Pro above 3.1: Everything Google has shipped since is
# Flash.
DEFAULT_MODELS = ",".join((
    "gemini-2.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gpt-5.6-luna",
    "claude-sonnet-5",
))
# Opus is left out of the default run at ~3x Sonnet's price for the same sample.
# Add it with --models once Sonnet has shown the family is worth the adapter.
# Not a candidate, and current. Those two together rule Google out of the judge
# seat entirely: Its only non-Flash model is 3.1 Pro, seven releases older than
# the Flash models on trial, and everything newer it ships IS a candidate. That
# is a happy accident, since a Google judge conflicts with four of the six.
# Opus over Terra because it does not burn reasoning tokens on this task
# (measured: 323 output tokens against 1579), which makes it the cheaper of the
# two per day despite the dearer list price.
DEFAULT_JUDGE = "claude-opus-5"
STRATA = 3   # size terciles, so `slope` is measured over a real size spread


def sample_days(conn, n: int, seed: int, min_msgs: int):
    """`n` busy chat-days, spread evenly over size terciles.

    Rebuilt from messages with thread.chat_day rather than read from `threads`,
    because by the time anyone evaluates this the corpus has already been split:
    The input to disentanglement is the DAY, and only the day cut reproduces it.
    """
    tz = ZoneInfo(THREAD_TZ)
    rows = conn.execute(
        """SELECT m.chat_id, m.msg_id, m.ts FROM messages m JOIN chats c USING(chat_id)
           WHERE c.in_scope = 1 AND m.is_meta = 0 AND m.ts IS NOT NULL
           ORDER BY m.ts, m.msg_id""").fetchall()
    days: dict[tuple[str, str], list[int]] = defaultdict(list)
    for chat_id, msg_id, ts in rows:
        days[(chat_id, chat_day(ts, tz, THREAD_DAY_CUT_HOUR))].append(msg_id)

    busy = sorted(((k, v) for k, v in days.items() if len(v) >= min_msgs),
                  key=lambda kv: len(kv[1]))
    if not busy:
        return []
    rng = random.Random(seed)
    picked = []
    for i in range(STRATA):
        band = busy[i * len(busy) // STRATA:(i + 1) * len(busy) // STRATA]
        picked += rng.sample(band, min(len(band), round(n / STRATA)))
    return [(chat_id, day, _messages(conn, ids))
            for (chat_id, day), ids in picked]


def _messages(conn, msg_ids: list[int]):
    """The rows disentangle._render expects, for exactly these messages."""
    qs = ",".join("?" * len(msg_ids))
    return conn.execute(
        f"""SELECT m.msg_id, m.from_me, m.sender, {D._BODY}, m.ts, m.key_id,
                   m.reply_key_id
            FROM messages m WHERE m.msg_id IN ({qs})
            ORDER BY m.ts, m.msg_id""", msg_ids).fetchall()


def run_model(model: str, days, cache: dict, template: str | None = None) -> dict:
    """day_key → groups, calling only for days this model has not seen.
    `template` is a draft prompt, None the shipped one."""
    client = None
    limiter = RateLimiter(rpm=0)
    out = {}
    for chat_id, day, msgs in days:
        # The prompt version is part of the key. Without it a prompt edit would
        # silently score the OLD cuts, which is the one failure mode that looks
        # exactly like a result.
        ver = draft_ver(template) if template else D.DISENTANGLE_PROMPT_VER
        key = f"{model}|{ver}|{chat_id}|{day}"
        # A failed cut (None) is asked again, as in eval_checks.cuts_for.
        if cache.get(key) is None:
            client = client or llm_provider.make_client(model)
            cache[key] = D.disentangle_one(client, msgs, limiter, model=model,
                                           template=template)
        out[(chat_id, day)] = cache[key]
    return out


def metrics(cuts: dict, days) -> dict:
    sizes, n_groups, shares, coverage, dupes, failures = [], [], [], [], [], 0
    for chat_id, day, msgs in days:
        groups = cuts.get((chat_id, day))
        if not groups:
            failures += 1
            continue
        nums = [n for g in groups for n in g.get("messages", [])]
        in_range = [n for n in nums if 1 <= n <= len(msgs)]
        sizes.append(len(msgs))
        n_groups.append(len(groups))
        shares.append(max(len(g.get("messages", [])) for g in groups) / len(msgs))
        coverage.append(len(set(in_range)) / len(msgs))
        dupes.append(len(in_range) - len(set(in_range)))
    if not sizes:
        return {"failures": failures}
    # How much the group count actually tracks day size. The slope is the number
    # we care about; r says whether to believe it.
    slope = float(np.polyfit(sizes, n_groups, 1)[0]) if len(set(sizes)) > 1 else 0.0
    r = float(np.corrcoef(sizes, n_groups)[0, 1]) if len(set(sizes)) > 1 else 0.0
    # Mean group count per size tercile. The slope compresses this into one
    # number and a weak correlation hides in it; small/mid/big side by side says
    # plainly whether a model does anything different on a big day.
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    bands = [order[i * len(order) // 3:(i + 1) * len(order) // 3] for i in range(3)]
    by_band = [statistics.mean([n_groups[i] for i in b]) if b else 0.0 for b in bands]
    return {
        "days": len(sizes), "failures": failures,
        "groups": statistics.mean(n_groups),
        "slope": slope * 100,   # extra groups per 100 extra messages
        "r": r,
        "small": by_band[0], "mid": by_band[1], "big": by_band[2],
        "biggest": statistics.mean(shares),
        "coverage": statistics.mean(coverage),
        "dupes": sum(dupes),
    }


_JUDGE_PROMPT = (
    "Below is one day of a WhatsApp group chat, then two ways of splitting it "
    "into separate conversations, given as groups of message numbers. A good "
    "split puts each back-and-forth exchange on one topic in its own group, and "
    "keeps a single conversation together rather than cutting it up.\n\n"
    "Which split is better? Reply with JSON: "
    '{{"winner": "A" | "B" | "tie", "why": "one sentence"}}.\n\n'
    "MESSAGES:\n{body}\n\nSPLIT A:\n{a}\n\nSPLIT B:\n{b}\n"
)
_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"winner": {"type": "string", "enum": ["A", "B", "tie"]},
                   "why": {"type": "string"}},
    "required": ["winner", "why"],
}


def _render_cut(groups) -> str:
    """A cut as its groups of message numbers, WITHOUT the labels.

    Labels identify the model to the judge and defeat the blinding: Only some
    models follow the "write it in the thread's language" instruction, so a
    German label set says "this one is luna" before a word of the grouping is
    read. Disentanglement is the partition anyway. How well each group is named
    is the summary gist's spec, measured on its own."""
    return "\n".join(f"  group {i + 1}: {sorted(g.get('messages', []))}"
                      for i, g in enumerate(groups))


def _same_cut(a, b) -> bool:
    """Two cuts that group the messages alike, whatever order or labels."""
    return ({frozenset(g.get("messages", [])) for g in a}
            == {frozenset(g.get("messages", [])) for g in b})


def judge(judge_model: str, days, cuts_by_model: dict, seed: int,
          cache: dict | None = None):
    """Blinded verdicts, every candidate against the incumbent. Returns
    (incumbent, candidate) → win tallies, and one (candidate, chat_id, day,
    winner, shown as A, why) row per judged day. The reason names the cuts by
    the letters the judge saw, so the row says which one was A.

    Against the incumbent rather than round-robin, because the question is "is
    this better than what we run", not "rank these five". Round-robin also costs
    O(n^2) judge calls: At five models it was the most expensive part of the run
    by an order of magnitude, for pairs nobody would act on.

    A verdict is cached under a hash of the exact prompt the judge saw, so a
    re-run with the same seed pays for none of them again."""
    client = None
    cache = {} if cache is None else cache
    limiter = RateLimiter(rpm=0)
    models = list(cuts_by_model)
    tally: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"a": 0, "b": 0, "tie": 0, "same": 0})
    rows = []
    rng = random.Random(seed)
    m_a = models[0]
    for m_b in models[1:]:
        for chat_id, day, msgs in days:
            ga, gb = cuts_by_model[m_a].get((chat_id, day)), cuts_by_model[m_b].get((chat_id, day))
            if not ga or not gb:
                continue
            # Nothing to judge, and nothing to pay for: A tie by construction.
            if _same_cut(ga, gb):
                tally[(m_a, m_b)]["same"] += 1
                continue
            # Which cut is shown first is randomized per day, so a judge that
            # simply prefers the first option cannot decide the result.
            flip = rng.random() < 0.5
            first, second = (gb, ga) if flip else (ga, gb)
            prompt = _JUDGE_PROMPT.format(
                body=D._render(msgs), a=_render_cut(first), b=_render_cut(second))
            key = f"judge|{judge_model}|{hashlib.sha256(prompt.encode()).hexdigest()[:16]}"
            v = cache.get(key)
            if v is None:
                client = client or llm_provider.make_client(judge_model)
                limiter.wait()
                try:
                    v = cache[key] = llm_provider.generate_json(
                        client, judge_model, prompt, _JUDGE_SCHEMA,
                        max_output_tokens=2000, temperature=0.0)
                except Exception as e:
                    logger.warning("judge failed on %s/%s: %s", chat_id, day, str(e)[:80])
                    continue
            w = v.get("winner")
            if w == "tie":
                tally[(m_a, m_b)]["tie"] += 1
            elif w in ("A", "B"):
                won_first = w == "A"
                w = m_b if won_first == flip else m_a
                tally[(m_a, m_b)]["b" if w == m_b else "a"] += 1
            else:
                continue
            rows.append((m_b, chat_id, day, w, m_b if flip else m_a,
                         v.get("why", "")))
    return tally, rows


# A candidate that "splits" by losing messages is not better, so a cut that drops
# more than 2% of the day, or files one message twice, is out before its slope is
# read at all.
MIN_COVERAGE = 0.98


def shortlist(models, scored: dict, top: int) -> list[str]:
    """The candidates worth paying a judge for: Steepest slope first, among those
    that covered the day. The incumbent (models[0]) is the thing they are judged
    against, so it is never a candidate itself."""
    ok = [m for m in models[1:]
          if scored[m].get("days")
          and scored[m]["coverage"] >= MIN_COVERAGE
          and scored[m]["dupes"] == 0]
    return sorted(ok, key=lambda m: -scored[m]["slope"])[:top]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--models", default=None,
                    help="CSV (default: the candidates below, or with --prompts "
                         "the configured disentangle model)")
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--min-msgs", type=int, default=D.DISENTANGLE_MIN_MSGS)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--judge", default=DEFAULT_JUDGE,
                    help="model for the pairwise pass, or '' to skip it")
    ap.add_argument("--judge-days", type=int, default=40,
                    help="days to judge (a subset of --days: judging is the "
                         "expensive half, and it only has to break a tie)")
    ap.add_argument("--judge-top", type=int, default=2,
                    help="how many candidates reach the judge. The metrics pass "
                         "picks them, so the expensive half only ever runs on "
                         "the models still in the running")
    ap.add_argument("--prompts", default=None,
                    help='JSON {"name": "template"} of draft prompts to judge '
                         "against the shipped one on the first model, - for stdin")
    ap.add_argument("--cache", default="eval-cache.json")
    args = ap.parse_args()
    drafts = load_drafts(args.prompts) if args.prompts else {}

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    days = sample_days(conn, args.days, args.seed, args.min_msgs)
    if not days:
        logger.error("no days with >= %d messages in %s", args.min_msgs, args.db)
        return 1
    sizes = [len(m) for _, _, m in days]
    logger.info("%d days, %d-%d messages (median %d)",
                len(days), min(sizes), max(sizes), int(statistics.median(sizes)))
    years = sorted(d[:4] for _c, d, _m in days)
    logger.info("years: %s", ", ".join(f"{y} x{years.count(y)}" for y in sorted(set(years))))

    cache_path = Path(args.cache)
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}

    models = args.models or (D.DISENTANGLE_MODEL if drafts else DEFAULT_MODELS)
    models = [m.strip() for m in models.split(",") if m.strip()]
    # A column is (label, model, template). Drafts all run on the first model:
    # The question they answer is "which prompt", so the model is held still.
    cols = [(m, m, None) for m in models]
    if drafts:
        m = models[0]
        cols = [(f"{m} {D.DISENTANGLE_PROMPT_VER}", m, None),
                *((f"{m} {name}", m, t) for name, t in drafts.items())]
    cuts_by_model = {}
    for label, model, template in cols:
        logger.info("running %s", label)
        cuts_by_model[label] = run_model(model, days, cache, template)
        cache_path.write_text(json.dumps(cache))
    models = [label for label, _m, _t in cols]

    scored = {model: metrics(cuts_by_model[model], days) for model in models}
    print(f"\n{'model':26} {'days':>5} {'fail':>5} {'small':>6} {'mid':>6} "
          f"{'big':>6} {'slope':>7} {'r':>6} {'biggest':>8} {'cover':>7} {'dupes':>6}")
    for model in models:
        m = scored[model]
        if "days" not in m:
            print(f"{model:26} all {m['failures']} days failed")
            continue
        print(f"{model:26} {m['days']:5d} {m['failures']:5d} {m['small']:6.1f} "
              f"{m['mid']:6.1f} {m['big']:6.1f} {m['slope']:7.2f} {m['r']:6.2f} "
              f"{m['biggest']:7.0%} {m['coverage']:6.1%} {m['dupes']:6d}")
    print("\nsmall/mid/big = mean groups per size tercile; slope = extra groups "
          "per 100 extra\nmessages; r = how linear that is. Read big against "
          "small: a busy day holds\nmore conversations than a quiet one, so a "
          "model that returns the same count\nfor both is not disentangling it.")

    # Every draft reaches the judge: The slope shortlist ranks models, and a
    # prompt fix is not meant to move it.
    finalists = models[1:] if drafts else shortlist(models, scored, args.judge_top)
    if args.judge and finalists:
        logger.info("judging %s with %s", ", ".join(finalists), args.judge)
        jd = days[:args.judge_days]
        shown = {m: cuts_by_model[m] for m in [models[0], *finalists]}
        tally, rows = judge(args.judge, jd, shown, args.seed, cache)
        cache_path.write_text(json.dumps(cache))
        for (m_a, m_b), t in tally.items():
            total = t["a"] + t["b"] + t["tie"]
            print(f"\n{m_a} vs {m_b}: {t['a']}-{t['b']} ({t['tie']} ties, n={total}, "
                  f"{t['same']} days cut the same)")
        if drafts:
            # Each day where the two differ, with the judge's reason: The list
            # to pick the next hand-judged checks from.
            print("\nverdicts (winner, chat, day, groups shipped/draft, A=, why):")
            for m_b, chat_id, day, w, a, why in rows:
                n_a = len(shown[models[0]][(chat_id, day)])
                n_b = len(shown[m_b][(chat_id, day)])
                print(f"  {w.split()[-1]:>8}  {chat_id}  {day}  {n_a}/{n_b}"
                      f"  A={a.split()[-1]}  {why}")
            # Both cuts as msg_ids, one JSON line per day: What a hand-labeling
            # sheet is built from. Ids, not text, so the log carries no message.
            msgs_of = {(c, d): m for c, d, m in jd}
            for m_b, chat_id, day, w, _a, _why in rows:
                ids = [r[0] for r in msgs_of[(chat_id, day)]]
                cut = {label: [[ids[n - 1] for n in g.get("messages", [])
                                if 1 <= n <= len(ids)]
                               for g in shown[label][(chat_id, day)]]
                       for label in (models[0], m_b)}
                print("CUTS " + json.dumps({"chat_id": chat_id, "day": day,
                                            "judge": w, "cuts": cut}))
    elif args.judge:
        print("\nno candidate cleared the guardrails, so nothing was judged.")

    genai_usage.log_report("eval_disentangle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
