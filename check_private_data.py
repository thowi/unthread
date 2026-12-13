#!/usr/bin/env python3
"""Block commits that add real phone numbers, WhatsApp ids or contact names.

Scans only the lines a diff ADDS, so content already in the tree never blocks.
Runs from the pre-commit hook (.githooks/pre-commit) and from CI
(.github/workflows/leak-check.yml).

A digit run passes when it is a fake by this repo's convention: It contains
00000, or a run of 5 or more of the same digit (4170000000099@s.whatsapp.net).
Exact fakes listed in .private-data-allow pass too. A line that contains the
marker private-data-ok passes whole.

Names: If the gitignored file .private-names exists in the repo root, an added
line that contains one of its lines (case-insensitive, whole word) is blocked.
One name per line. Blank lines and lines starting with # are skipped.

Usage:
    uv run check_private_data.py --staged          # staged changes
    uv run check_private_data.py BASE..HEAD        # a commit range (CI)
    uv run check_private_data.py 4b825dc642cb6eb9a060e54bf8d69288fbee4904 HEAD
                                                   # the whole tree

Exit 1 on any hit.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_NAMES_FILE = os.path.join(HERE, ".private-names")
_ALLOW_FILE = os.path.join(HERE, ".private-data-allow")
_MARKER = "private-data-ok"

_WA_SUFFIX = r"@(?:s\.whatsapp\.net|c\.us|lid|g\.us|broadcast|newsletter)"
# Bare runs skip a run that follows a word char, "." or "-" (hashes, floats, Go
# pseudo-versions).
_RULES = [
    ("whatsapp-id", re.compile(r"(?<!\w)\d{8,}(?:-\d{6,})?" + _WA_SUFFIX)),
    ("group-id", re.compile(r"(?<![\w.-])120363\d{6,}(?!\w)")),
    ("lid-length", re.compile(r"(?<![\w.-])\d{14,15}(?!\w)")),
    # 11 to 13 digits not starting with 0 or 1: An E.164 number without the +.
    # Timestamps (10 and 13 digits) start with 1, so they pass.
    ("phone", re.compile(r"(?<![\w.-])[2-9]\d{10,12}(?!\w)")),
    ("phone-formatted", re.compile(
        r"(?:\+\d{1,3}|\(\d{2,4}\))(?:[ -]\d{2,4}){2,5}(?![\w-])")),
]


def _fake(digits: str, allow: frozenset[str]) -> bool:
    return ("00000" in digits or re.search(r"(\d)\1{4}", digits) is not None
            or digits in allow)


def _read_list(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = (line.strip() for line in f)
        return [line for line in lines if line and not line.startswith("#")]


def names_regex(names: list[str]) -> re.Pattern[str] | None:
    if not names:
        return None
    alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alts})(?!\w)", re.IGNORECASE)


def check_line(text: str, names: re.Pattern[str] | None = None,
               allow: frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """The (rule, matched text) pairs that block this line."""
    if _MARKER in text:
        return []
    hits, spans = [], []
    for rule, rx in _RULES:
        for m in rx.finditer(text):
            digits = re.sub(r"\D", "", m.group())
            if rule == "phone-formatted" and len(digits) < 8:
                continue
            # One value, one hit: Skip a match inside an earlier rule's match.
            if any(a < m.end() and m.start() < b for a, b in spans):
                continue
            if not _fake(digits, allow):
                hits.append((rule, m.group()))
                spans.append(m.span())
    if names:
        hits += [("name", m.group()) for m in names.finditer(text)]
    return hits


def added_lines(diff: str):
    """Yield (path, line number, text) for each line a `git diff -U0` adds."""
    path, n, in_header = None, 0, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path, in_header = None, True
        elif in_header and line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@"):
            in_header = False
            n = int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
        elif not in_header and line.startswith("+") and path:
            yield path, n, line[1:]
            n += 1


def _mask(s: str) -> str:
    # CI logs are readable by others: Never print a full real value there.
    return s[:3] + "…" if len(s) > 4 else s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--staged", action="store_true", help="scan staged changes")
    ap.add_argument("revs", nargs="*", help="git diff revisions, e.g. BASE..HEAD")
    args = ap.parse_args()
    if args.staged == bool(args.revs):
        ap.error("pass either --staged or revisions")

    names = names_regex(_read_list(_NAMES_FILE))
    allow = frozenset(_read_list(_ALLOW_FILE))
    diff_args = ["--cached"] if args.staged else args.revs
    n_hits = 0
    diff = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "-U0", "--no-color",
         "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", *diff_args],
        cwd=HERE, capture_output=True, check=True, encoding="utf-8",
        errors="replace").stdout
    for path, lineno, text in added_lines(diff):
        for rule, match in check_line(text, names, allow):
            print(f"{path}:{lineno}: {rule}: {_mask(match)}")
            n_hits += 1
    if n_hits:
        print(f"\ncheck_private_data: {n_hits} possible private value(s). Use a"
              " fake with 00000 in the digits, or add the marker"
              f" {_MARKER} to the line if it is not private.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
