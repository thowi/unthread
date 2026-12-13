#!/usr/bin/env python3
"""check_private_data.py: Real-shaped ids block, fakes and look-alikes pass.

    uv run python -m unittest test_check_private_data

Blocked examples are glued together at runtime, so this file never trips the
pre-commit hook it tests.
"""
from __future__ import annotations

import unittest

from check_private_data import added_lines, check_line, names_regex

PHONE = "4178" + "3141592"  # 11 digits, Swiss mobile shape
LID = "2718" + "2818" + "2845904"  # 15 digits


def rules(text: str, **kw) -> list[str]:
    return [rule for rule, _ in check_line(text, **kw)]


class BlockTest(unittest.TestCase):
    def test_whatsapp_ids(self):
        for suffix in ("@s.whatsapp.net", "@c.us", "@lid", "@lid.status",
                       "@g.us", "@broadcast", "@newsletter"):
            self.assertEqual(rules(f'"{PHONE}{suffix}"'), ["whatsapp-id"], suffix)

    def test_old_style_group(self):
        self.assertEqual(rules(PHONE + "-" + "16123" + "45678@g.us"), ["whatsapp-id"])

    def test_new_style_group(self):
        self.assertEqual(rules("120363" + "271828" + "182845"), ["group-id"])

    def test_bare_lid_and_phone(self):
        self.assertEqual(rules(f"lid={LID} phone={PHONE}"),
                         ["lid-length", "phone"])
        self.assertEqual(rules("+" + PHONE), ["phone"])

    def test_formatted_phones(self):
        self.assertEqual(rules("+41 78 " + "314 15 92"), ["phone-formatted"])
        self.assertEqual(rules("+49 151-" + "3141-5926"), ["phone-formatted"])
        self.assertEqual(rules("(62) 851 " + "2718 2818"), ["phone-formatted"])

    def test_names_whole_word_any_case(self):
        names = names_regex(["Erika Mustermann", "Kaspar"])
        self.assertEqual(rules("hi erika mustermann!", names=names), ["name"])
        self.assertEqual(rules("KASPAR said", names=names), ["name"])
        self.assertEqual(rules("Kasparov said", names=names), [])


class PassTest(unittest.TestCase):
    def test_fake_conventions(self):
        self.assertEqual(rules('"41780000099@s.whatsapp.net"'), [])
        self.assertEqual(rules("+41 78 000 00 99"), [])
        self.assertEqual(rules("41777777123@lid"), [])

    def test_allowlist(self):
        self.assertEqual(rules(PHONE + "@c.us", allow=frozenset([PHONE])), [])

    def test_marker(self):
        self.assertEqual(rules(f"{LID}  # private-data-ok"), [])

    def test_look_alikes(self):
        for text in ("1731" + "234567891",  # ms timestamp
                     "1731234567",  # s timestamp
                     "abc" + LID,  # inside a hash
                     "3." + "1415926" + "5358979",  # float
                     "v0.0.0-" + "2023071" + "2181234" + "-abcdef",  # Go version
                     "123456@lid",  # too short to be real
                     "+1 2 3"):
            self.assertEqual(rules(text), [], text)


class AddedLinesTest(unittest.TestCase):
    def test_only_added_lines_with_line_numbers(self):
        diff = "\n".join([
            "diff --git a/x.py b/x.py",
            "--- a/x.py",
            "+++ b/x.py",
            "@@ -3,0 +4,2 @@ def f():",
            "+one",
            "+++ two",
            "@@ -9 +11 @@",
            "-old",
            "+three",
            "diff --git a/gone.py b/gone.py",
            "--- a/gone.py",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "-bye",
        ])
        self.assertEqual(list(added_lines(diff)), [
            ("x.py", 4, "one"), ("x.py", 5, "++ two"), ("x.py", 11, "three")])


if __name__ == "__main__":
    unittest.main()
