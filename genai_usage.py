"""Process-global Gemini token/cost accounting. Ported from ~/Code/news.

Call :func:`record` (or :func:`record_tokens`) right after each Gemini call to
accumulate, then :func:`log_report` at the end of a run for per-model + total
spend. Token counts are exact (from the API where available, else estimated).
The dollar figure is ``tokens × config.PRICE_PER_1M``: Only as accurate
as that table. Thread-safe so concurrent workers feed one tally.
"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict

from config import PRICE_PER_1M

logger = logging.getLogger(__name__)

_lock = threading.Lock()
# model -> [calls, input_tokens, output_tokens]
_tally: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])


def record(model: str, usage) -> None:
    """Accumulate one call from a response's ``usage_metadata`` (or None)."""
    if usage is None:
        return
    in_tok = getattr(usage, "prompt_token_count", 0) or 0
    out_tok = getattr(usage, "candidates_token_count", 0) or 0
    record_tokens(model, in_tok, out_tok)


def record_tokens(model: str, in_tok: int, out_tok: int) -> None:
    """Accumulate one call from explicit token counts: For responses that omit
    ``usage_metadata`` (e.g. embeddings, estimated from input length)."""
    with _lock:
        agg = _tally[model]
        agg[0] += 1
        agg[1] += in_tok or 0
        agg[2] += out_tok or 0


def reset() -> None:
    """Clear the tally: Call at the start of a run."""
    with _lock:
        _tally.clear()


def snapshot() -> dict[str, tuple[int, int, int]]:
    """The tally as it stands, to report one span of work against later.

    The tally is process-global and `reset()` is a one-run-per-process idea. A
    long-lived process: The web server, where a first pass and a suggestion
    preview both spend: Reports the difference across a span instead, which
    stays correct once something else in the process starts spending too."""
    with _lock:
        return {m: (v[0], v[1], v[2]) for m, v in _tally.items()}


def _usd(model: str, in_tok: int, out_tok: int) -> float:
    price_in, price_out = PRICE_PER_1M.get(model, (0.0, 0.0))
    return in_tok / 1_000_000 * price_in + out_tok / 1_000_000 * price_out


def summary(since: dict[str, tuple[int, int, int]] | None = None) -> dict:
    """Snapshot ``{model: {calls, input_tokens, output_tokens, usd}}`` plus a
    ``_total`` of calls + usd across models. With `since`, only what was spent
    after that `snapshot()`."""
    with _lock:
        out: dict[str, dict] = {}
        tot_usd = 0.0
        tot_calls = 0
        for model, (calls, in_tok, out_tok) in _tally.items():
            was = (since or {}).get(model, (0, 0, 0))
            calls, in_tok, out_tok = calls - was[0], in_tok - was[1], out_tok - was[2]
            if calls <= 0:
                continue
            usd = _usd(model, in_tok, out_tok)
            out[model] = {
                "calls": calls, "input_tokens": in_tok,
                "output_tokens": out_tok, "usd": round(usd, 4),
            }
            tot_usd += usd
            tot_calls += calls
        out["_total"] = {"calls": tot_calls, "usd": round(tot_usd, 4)}
        return out


def log_report(context: str = "", since: dict | None = None) -> None:
    """Report per-model + total spend. No-op if nothing was recorded."""
    snap = summary(since)
    total = snap.pop("_total")
    if not snap:
        return
    tag = f" [{context}]" if context else ""
    for model, d in snap.items():
        line = (
            f"genai spend{tag}: {model}, {d['calls']} calls, "
            f"{d['input_tokens']} in + {d['output_tokens']} out tok, ~${d['usd']:.4f}"
        )
        logger.info("%s", line)
        print(line, flush=True)
    total_line = f"genai spend{tag}: TOTAL {total['calls']} calls, ~${total['usd']:.4f}"
    logger.info("%s", total_line)
    print(total_line, flush=True)
