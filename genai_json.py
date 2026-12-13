"""Lenient JSON parsing for Gemini responses.

Gemini (especially flash-lite) occasionally emits a valid JSON document followed
by trailing content: A duplicated object or a stray token on the next line,
even with response_mime_type='application/json' forced. Plain json.loads()
rejects the whole string ("Extra data: line 2 column 1"), which then costs a
paid retry and, if it recurs across every attempt, silently drops that item.

raw_decode() parses the FIRST complete JSON value and ignores whatever follows,
which is exactly the right answer for that failure mode. Genuinely broken JSON
(truncated, non-JSON, leading garbage) still raises, so real failures still hit
the caller's retry path unchanged.
"""

import json

_DECODER = json.JSONDecoder()


def loads_lenient(text: str):
    """json.loads, but tolerate trailing data after the first JSON value."""
    obj, _end = _DECODER.raw_decode(text.lstrip())
    return obj
