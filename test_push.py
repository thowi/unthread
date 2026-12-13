#!/usr/bin/env python3
"""Web Push: Subscriptions, and what the server sends to them (server.push_new).

The rule for what is worth interrupting for is tested in test_notifications.py,
push rides on the same query. What is tested here is the part that is push's
own: One watermark per device, so two browsers don't have to agree on what has
been seen, and a subscription the push service calls dead going away by itself.

ClearTest covers the other direction: Dropping notifications for what has been
archived or snoozed on another device (server.push_triage, /api/notifications/clear).
PushLogTest covers the diagnostics both sides write (db/schema.sql push_log).

    uv run --with pytest pytest test_push.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import server

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

DIRECT = "41791234567@s.whatsapp.net"   # not muted in WhatsApp, so it notifies
T0 = 1_700_000_000

PHONE = "https://push.example/phone"
LAPTOP = "https://push.example/laptop"


class _Base(unittest.TestCase):
    """Fixtures only. Both suites below build the same throwaway archive."""

    def setUp(self):
        conn = sqlite3.connect(DB)
        self.addCleanup(conn.close)
        for t in ("push_log", "push_subscriptions", "reactions", "saved_messages",
                  "message_triage", "thread_mutes", "messages", "threads", "chats"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute(
            "INSERT INTO chats (chat_id, name, chat_type, in_scope) VALUES (?,?,?,0)",
            (DIRECT, "Alex", "individual"))
        conn.commit()
        self.conn = conn
        self.next_id = 100
        self.client = TestClient(server.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    # --- fixtures ----------------------------------------------------------

    def msg(self, offset, *, text="hello", chat=DIRECT, base=T0):
        self.next_id += 1
        mid = self.next_id
        self.conn.execute(
            "INSERT INTO messages (msg_id, chat_id, stanza_id, sender, from_me, ts, "
            "text, is_meta, content_hash) VALUES (?,?,?,'Alice',0,?,?,0,?)",
            (mid, chat, f"S{mid}", base + offset, text, f"h{mid}"))
        self.conn.commit()
        return mid

    def chat(self, n):
        """Another unmuted 1:1, for the tests about several chats at once."""
        chat_id = f"4179000000{n}@s.whatsapp.net"
        self.conn.execute(
            "INSERT INTO chats (chat_id, name, chat_type, in_scope) VALUES (?,?,?,0)",
            (chat_id, f"Chat {n}", "individual"))
        self.conn.commit()
        return chat_id

    def subscribe(self, endpoint, origin=None):
        r = self.client.post("/api/push/subscribe", json={
            "endpoint": endpoint,
            "keys": {"p256dh": "pub", "auth": "sec"},
            "ua": "test",
        }, headers={"Origin": origin} if origin else None)
        self.assertEqual(r.status_code, 200, r.text)

    def watermark(self, endpoint):
        row = self.conn.execute(
            "SELECT last_ts FROM push_subscriptions WHERE endpoint = ?",
            (endpoint,)).fetchone()
        return None if row is None else row[0]

    def set_watermark(self, endpoint, ts):
        self.conn.execute(
            "UPDATE push_subscriptions SET last_ts = ? WHERE endpoint = ?",
            (ts, endpoint))
        self.conn.commit()

    def fan_out(self, result="ok"):
        """Run one fan-out with the transport stubbed, and return what it sent as
        {endpoint: [item, ...]}. The coalescing wait is zeroed: It exists to fold
        a burst of ingests into one send, and there is no burst here."""
        sent: dict[str, list] = {}

        async def fake_send(subscription, payload):
            sent[subscription["endpoint"]] = payload.get("items", [])
            self.last_payload = payload
            return result

        with mock.patch.object(server.push, "send", fake_send), \
                mock.patch.object(server.push, "public_key", lambda: "k"), \
                mock.patch.object(server, "_PUSH_COALESCE_S", 0):
            asyncio.run(self._fan_out())
        return sent

    async def _fan_out(self):
        # push_new reads app.state.db, which the TestClient's lifespan opened on
        # its own event loop. asyncio.run() gives this one a fresh loop, so the
        # connection has to be re-made here rather than borrowed.
        import aiosqlite
        db = await aiosqlite.connect(DB)
        db.row_factory = sqlite3.Row
        old, server.app.state.db = server.app.state.db, db
        try:
            await server.push_new()
        finally:
            server.app.state.db = old
            await db.close()


class PushTest(_Base):
    # --- subscriptions -----------------------------------------------------

    def test_subscribing_starts_from_now_not_from_the_backlog(self):
        self.msg(-3600)          # arrived an hour before this browser signed up
        self.subscribe(PHONE)
        self.assertEqual(self.fan_out(), {})

    def test_resubscribing_does_not_rewind_the_watermark(self):
        # The app re-sends its subscription on every load. If that reset the
        # watermark, every reload would replay the last window.
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0 + 500)
        self.subscribe(PHONE)
        self.assertEqual(self.watermark(PHONE), T0 + 500)

    def origin(self, endpoint):
        return self.conn.execute(
            "SELECT origin FROM push_subscriptions WHERE endpoint = ?",
            (endpoint,)).fetchone()[0]

    def test_subscribing_records_the_origin(self):
        self.subscribe(PHONE, origin="https://app.example.com")
        self.subscribe(LAPTOP)
        self.assertEqual(self.origin(PHONE), "https://app.example.com")
        self.assertIsNone(self.origin(LAPTOP))

    def test_resubscribing_updates_the_origin(self):
        # A domain move: The same browser comes back from the new origin.
        self.subscribe(PHONE, origin="https://old.example.com")
        self.subscribe(PHONE, origin="https://app.example.com")
        self.assertEqual(self.origin(PHONE), "https://app.example.com")

    def test_unsubscribing_forgets_the_browser(self):
        self.subscribe(PHONE)
        r = self.client.post("/api/push/unsubscribe", json={"endpoint": PHONE})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(self.watermark(PHONE))

    def test_a_subscription_without_keys_is_refused(self):
        r = self.client.post("/api/push/subscribe", json={
            "endpoint": PHONE, "keys": {}})
        self.assertEqual(r.status_code, 400)

    # --- what gets sent ----------------------------------------------------

    def test_a_new_message_reaches_every_subscribed_browser(self):
        self.subscribe(PHONE)
        self.subscribe(LAPTOP)
        self.set_watermark(PHONE, T0)
        self.set_watermark(LAPTOP, T0)
        self.msg(10, text="just us")
        sent = self.fan_out()
        self.assertEqual(sorted(sent), [LAPTOP, PHONE])
        [item] = sent[PHONE]
        self.assertEqual(item["title"], "Alex")
        self.assertEqual(item["body"], "just us")

    def test_each_browser_keeps_its_own_watermark(self):
        # The laptop was told about the first message. The phone was off.
        self.subscribe(PHONE)
        self.subscribe(LAPTOP)
        self.set_watermark(PHONE, T0)
        self.set_watermark(LAPTOP, T0 + 20)
        self.msg(10, text="early")
        self.msg(30, text="late")
        sent = self.fan_out()
        self.assertEqual([it["body"] for it in sent[PHONE]], ["early", "late"])
        self.assertEqual([it["body"] for it in sent[LAPTOP]], ["late"])

    def test_a_delivered_push_moves_the_watermark(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        self.msg(10)
        self.fan_out()
        self.assertGreater(self.watermark(PHONE), T0 + 10)
        self.assertEqual(self.fan_out(), {})     # and does not repeat itself

    def test_a_dead_subscription_deletes_itself(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        self.msg(10)
        self.fan_out(result="gone")
        self.assertIsNone(self.watermark(PHONE))

    def test_a_flood_in_one_chat_collapses_to_that_chat(self):
        # Per chat, not globally: The collapsed line still names a conversation
        # and still deep links into it, which a global one never could.
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        for i in range(server._PUSH_MAX_INDIVIDUAL + 2):
            newest = self.msg(10 + i)
        [item] = self.fan_out()[PHONE]
        self.assertEqual(item["title"], "Alex")
        self.assertEqual(item["body"], "5 new messages")
        self.assertEqual(item["tag"], f"ut-chat-{DIRECT}")
        self.assertIn(f"m={newest}", item["url"])
        self.assertEqual(item["data"]["kind"], "chat")

    def test_two_busy_chats_stay_two_notifications(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        other = self.chat(1)
        for i in range(server._PUSH_MAX_INDIVIDUAL + 1):
            self.msg(10 + i)
            self.msg(10 + i, chat=other)
        tags = {it["tag"] for it in self.fan_out()[PHONE]}
        self.assertEqual(tags, {f"ut-chat-{DIRECT}", f"ut-chat-{other}"})

    def test_too_many_chats_fall_back_to_one_global_line(self):
        # The per-chat rule is bounded by conversations, but a burst can still
        # reach more of them than anyone wants stacked on a lock screen.
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        for n in range(server._PUSH_MAX_CHATS + 1):
            self.msg(10 + n, chat=self.chat(n))
        [item] = self.fan_out()[PHONE]
        self.assertIn("new messages", item["title"])
        self.assertEqual(item["tag"], "ut-many")
        self.assertEqual(item["url"], "/chats")

    def test_the_notification_lands_on_the_message(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        mid = self.msg(10)
        [item] = self.fan_out()[PHONE]
        # An un-threaded chat has no thread view to land in, so the chat feed is
        # where the message lives. The id is escaped: It holds an `@`.
        self.assertEqual(item["url"], f"/chats/41791234567%40s.whatsapp.net?m={mid}")
        self.assertEqual(item["tag"], f"ut-{mid}")
        self.assertEqual(item["data"], {"kind": "one", "chat_id": DIRECT,
                                        "msg_id": mid, "ts": T0 + 10})


class ClearTest(_Base):
    """Dropping notifications for what was dealt with on another device.

    The rule is `_notify_rows` itself, so these tests are really about the two
    ways the answer travels: The set a live page relays to its worker, and the
    push that carries it to a phone with nothing running."""

    def recent(self, **kw):
        """A message inside the cleanup window. The rest of this file works in
        2023, which is outside it by two years."""
        import time
        return self.msg(-60, base=int(time.time()), **kw)

    def clear_set(self):
        r = self.client.get("/api/notifications/clear")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_the_clear_set_lists_what_is_still_open(self):
        mid = self.recent()
        got = self.clear_set()
        self.assertEqual(got["msg_ids"], [mid])
        self.assertEqual(got["chat_ids"], [DIRECT])

    def test_archiving_takes_it_out_of_the_clear_set(self):
        self.recent()
        r = self.client.post(f"/api/chats/{DIRECT}/archive")
        self.assertEqual(r.status_code, 200, r.text)
        got = self.clear_set()
        self.assertEqual((got["msg_ids"], got["chat_ids"]), ([], []))

    def test_a_message_older_than_the_window_is_left_alone(self):
        # Not "handled": just out of view. The worker only judges notifications
        # newer than `since`, so an old one keeps its place on screen.
        self.msg(10)                              # 2023
        got = self.clear_set()
        self.assertEqual(got["msg_ids"], [])
        self.assertLess(got["since"], int(__import__("time").time()))

    def test_a_day_old_message_is_still_judged(self):
        import time
        mid = self.msg(-86400, base=int(time.time()))
        self.assertEqual(self.clear_set()["msg_ids"], [mid])

    def test_a_cut_list_judges_only_what_it_covers(self):
        import time
        now = int(time.time())
        self.msg(-7200, base=now)
        newer = self.msg(-60, base=now)
        with mock.patch.object(server, "_CLEAR_MAX", 1):
            got = self.clear_set()
        self.assertEqual(got["msg_ids"], [newer])
        # The older one is open but cut, so it must sit before `since`.
        self.assertGreater(got["since"], now - 7200)

    def triage_payload(self):
        """Run one triage fan-out and return the payload the phone was sent."""
        self.last_payload = None
        with mock.patch.object(server.push, "send", self._capture), \
                mock.patch.object(server.push, "public_key", lambda: "k"), \
                mock.patch.object(server, "_PUSH_COALESCE_S", 0):
            asyncio.run(self._triage())
        return self.last_payload

    async def _capture(self, subscription, payload):
        self.last_payload = payload
        return "ok"

    async def _triage(self):
        import aiosqlite
        db = await aiosqlite.connect(DB)
        db.row_factory = sqlite3.Row
        old, server.app.state.db = server.app.state.db, db
        try:
            await server.push_triage()
        finally:
            server.app.state.db = old
            await db.close()

    def test_a_triage_push_carries_the_clear_set_and_no_new_items(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        mid = self.recent()
        payload = self.triage_payload()
        self.assertEqual(payload["clear"]["msg_ids"], [mid])
        self.assertNotIn("items", payload)
        # One already-delivered notification to re-show, because iOS refuses a
        # push that draws nothing. Its tag is unchanged, so it replaces silently.
        self.assertEqual(payload["fallback"]["tag"], f"ut-{mid}")

    def test_a_triage_push_moves_no_watermark(self):
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0 + 5)
        self.recent()
        self.triage_payload()
        self.assertEqual(self.watermark(PHONE), T0 + 5)

    def test_nothing_open_sends_nothing(self):
        # No survivor means no legal push on iOS, so none is sent at all. Those
        # notifications clear the next time the app is opened.
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        self.recent()
        self.client.post(f"/api/chats/{DIRECT}/archive")
        self.assertIsNone(self.triage_payload())

    def test_a_cleanup_push_rings_for_nothing_older_than_twelve_hours(self):
        # Its fallback is a fresh banner on a non-Chromium device, so a day-old
        # message is no candidate, even though a live page would judge it.
        import time
        self.subscribe(PHONE)
        self.set_watermark(PHONE, T0)
        self.msg(-86400, base=int(time.time()))
        self.assertIsNone(self.triage_payload())


if __name__ == "__main__":
    unittest.main()


class PushLogTest(_Base):
    """The diagnostics behind `ut push-log` (db/schema.sql push_log).

    The point of the table is that the two sides PAIR UP: A device row with no
    server row before it is the worker announcing something nobody sent, which is
    the shape of the zombie notification in app feedback #6/#8/#10. So what is
    tested is that both halves land, and that a fan-out which sent nothing writes
    nothing (the ingest path calls push_new every few seconds, and logging those
    would bury the rows that matter)."""

    def rows(self):
        return self.conn.execute(
            "SELECT side, kind, device, detail FROM push_log ORDER BY id").fetchall()

    def test_a_send_is_recorded_per_device(self):
        self.subscribe(PHONE)
        self.subscribe(LAPTOP)
        self.set_watermark(PHONE, T0)
        self.set_watermark(LAPTOP, T0)
        self.msg(10, text="logged")
        self.fan_out()
        rows = self.rows()
        self.assertEqual([r[0] for r in rows], ["server", "server"])
        self.assertEqual(sorted(r[2] for r in rows),
                         sorted([PHONE[-12:], LAPTOP[-12:]]))
        detail = json.loads(rows[0][3])
        self.assertEqual(detail["result"], "ok")
        self.assertEqual(detail["n_rows"], 1)
        self.assertEqual(len(detail["items"]), 1)

    def test_a_fan_out_with_nothing_new_writes_nothing(self):
        self.subscribe(PHONE)
        self.fan_out()
        self.assertEqual(self.rows(), [])

    def test_the_worker_reports_what_it_drew(self):
        self.subscribe(PHONE)
        r = self.client.post("/api/push/debug", json={
            "kind": "push", "endpoint": PHONE,
            "detail": {"why": "redraw", "drew": ["ut--19559"]}})
        self.assertEqual(r.status_code, 200, r.text)
        [(side, kind, device, detail)] = self.rows()
        self.assertEqual((side, kind, device), ("worker", "push", PHONE[-12:]))
        self.assertEqual(json.loads(detail)["why"], "redraw")

    def test_a_report_from_a_browser_we_have_no_subscription_for_is_kept(self):
        # The endpoint may have rotated between the push and the report. Dropping
        # the row would lose exactly the evidence it was written for.
        r = self.client.post("/api/push/debug", json={
            "kind": "click", "detail": {"tag": "ut--1", "ts": 1}})
        self.assertEqual(r.status_code, 200, r.text)
        [(side, kind, device, _)] = self.rows()
        self.assertEqual((side, kind, device), ("worker", "click", None))


class _LinesBase(unittest.TestCase):
    """What a notification says. Pure row → text, so it runs on dicts rather than
    the fixture archive.

    web/src/lib/useNotify.ts `lines` must produce the same strings: The two roads
    draw into the same notification slot, and text that disagrees shows up as the
    notification changing when a push replaces an in-page draw."""

    def lines(self, **over):
        row = {"kind": "message", "chat_name": "Alex", "chat_id": DIRECT,
               "sender": None, "body": None, "emoji": None,
               "media_kind": None, "media_duration": None}
        return server._push_lines({**row, **over}, {})

    def line(self, **over):
        return self.lines(**over)[1]


class MediaNotificationTest(_LinesBase):
    """The body a media message notifies with (app feedback #2)."""

    def test_a_voice_message_says_so_instead_of_nothing(self):
        self.assertEqual(self.line(media_kind="audio"), "🎤 Voice message")

    def test_a_voice_message_carries_its_length_when_the_bridge_caught_one(self):
        self.assertEqual(
            self.line(media_kind="audio", media_duration=17), "🎤 Voice message (0:17)")

    def test_a_length_past_a_minute_reads_as_minutes_and_seconds(self):
        self.assertEqual(
            self.line(media_kind="audio", media_duration=125), "🎤 Voice message (2:05)")

    def test_a_backup_row_with_no_length_still_names_itself(self):
        self.assertEqual(self.line(media_kind="video"), "🎥 Video")

    def test_a_caption_wins_over_the_noun_and_keeps_the_emoji(self):
        self.assertEqual(
            self.line(media_kind="image", body="at the lake"), "📷 at the lake")

    def test_a_captioned_voice_message_does_not_show_its_length(self):
        # The caption is the informative half. Both would crowd one short line.
        self.assertEqual(
            self.line(media_kind="audio", body="listen", media_duration=17), "🎤 listen")

    def test_a_plain_text_message_is_untouched(self):
        self.assertEqual(self.line(body="hello"), "hello")

    def test_an_unknown_kind_falls_back_to_the_body(self):
        self.assertEqual(self.line(media_kind="poll", body="which day?"), "which day?")

    def test_the_body_is_only_the_message(self):
        # The sender used to be prefixed here. It leads the TITLE now, so the one
        # short body line is spent on the message itself (app feedback #7).
        self.assertEqual(
            self.lines(sender="Alice", chat_name="Hiking", media_kind="audio",
                       media_duration=5),
            ("Alice @ Hiking", "🎤 Voice message (0:05)"))


class WhoNotificationTest(_LinesBase):
    """Who a notification names, and in which order (app feedback #7): The person
    first, the chat second, the message or reaction last."""

    def test_a_group_message_leads_with_the_person(self):
        self.assertEqual(
            self.lines(sender="Alice", chat_name="Hiking", body="on my way"),
            ("Alice @ Hiking", "on my way"))

    def test_a_one_to_one_message_names_the_chat_once(self):
        self.assertEqual(self.lines(body="on my way"), ("Alex", "on my way"))

    def test_a_group_reaction_leads_with_who_reacted(self):
        self.assertEqual(
            self.lines(kind="reaction", sender="Felix", chat_name="Hiking",
                       emoji="👍", body="Visual Capitalist"),
            ("Felix @ Hiking", "👍 on “Visual Capitalist”"))

    def test_a_reaction_nobody_names_reads_as_it_always_did(self):
        # Every reaction from a phone backup: No reactor was recorded.
        self.assertEqual(
            self.lines(kind="reaction", chat_name="Hiking", emoji="🙏",
                       body="thanks"),
            ("Hiking", "🙏 on “thanks”"))

    def test_a_chat_with_no_name_falls_back_to_its_id(self):
        self.assertEqual(
            self.lines(chat_name=None, body="hi"), (DIRECT, "hi"))
