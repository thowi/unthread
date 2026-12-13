"""Format of eval_pins.py, the private pins for eval_checks.py.

Copy this file to eval_pins.py (gitignored) and pin your own days. `hash` is
disentangle._hash over the day's messages when you judged them.
"""
from eval_checks import apart, same, solo, spread

DAYS = [
    {"chat_id": "120363000000000001@g.us", "day": "2026-01-02",
     "n": 12, "hash": "0000000000000001"},
    {"chat_id": "120363000000000002@g.us", "day": "2026-01-03",
     "n": 30, "hash": "0000000000000002"},
]

CHECKS = [
    ("120363000000000001@g.us", "2026-01-02",
     "photo dump stays whole", same(*range(3, 9))),
    ("120363000000000001@g.us", "2026-01-02",
     "the two topics are separate", apart(3, 10)),
    ("120363000000000002@g.us", "2026-01-03",
     "long debate is not split", spread(5, 25, 1, 2)),
    ("120363000000000002@g.us", "2026-01-03",
     "the greeting stands alone", solo(1)),
]
