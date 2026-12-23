#!/usr/bin/env python3
"""A voice transcript has to be exact about three things, and none of them are
the transcription itself: Who gets a summary, what a refusal costs, and which
message a cached transcript belongs to.

The word floor is the one the model cannot be trusted with. Asking it for the
transcript and the summary in one call was measured on 2026-09-20 and it decides
for itself whether a transcript is "long enough": A 1450-word one came back with
`summary: null`. So the floor lives in Python and these tests pin it.

    uv run --with pytest pytest test_transcribe_voice.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from httpx import ASGITransport, AsyncClient

import llm_provider
import server
import transcribe_voice as T

DB = os.environ["UNTHREAD_DB"]      # conftest.py points this at a temp copy

CHAT = "voice@s.whatsapp.net"
BASE = "Media/"


def _conn():
    conn = sqlite3.connect(DB)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class FakeResp:
    """Just enough of a google.genai response for call_json to read."""

    def __init__(self, text, finish="STOP", usage=None):
        self.text = text
        self.usage_metadata = usage
        self.candidates = [type("C", (), {"finish_reason": f"FinishReason.{finish}"})()]


class FakeClient:
    """Answers each generate_content in order, so a test can script the
    transcript call and the summary call separately."""

    def __init__(self, *responses):
        self._left = list(responses)
        self.calls = []
        self.models = self

    def generate_content(self, **kw):
        self.calls.append(kw)
        return self._left.pop(0)


class NoWait:
    def wait(self):
        pass


class SummaryBudgetTest(unittest.TestCase):
    """"The summary will grow with a longer message", from the request."""

    def test_it_grows_with_the_transcript(self):
        self.assertEqual(T.summary_sentences(100), 1)
        self.assertEqual(T.summary_sentences(300), 2)
        self.assertEqual(T.summary_sentences(600), 5)

    def test_it_stops_growing(self):
        """A 20-minute monologue does not earn a 20-sentence summary: The point
        is to decide whether to listen, not to replace listening."""
        self.assertEqual(T.summary_sentences(100_000), T.TRANSCRIBE_SUMMARY_MAX_SENTENCES)

    def test_even_the_shortest_earns_one(self):
        self.assertEqual(T.summary_sentences(1), 1)


class ReadableShapeTest(unittest.TestCase):
    """Both outputs are LISTS in the schema, because prose could not get them.

    Prompt v2 asked for paragraphs and one point per line while the schema still
    said "string": 0 of 24 prod summaries came back with a second line, and the
    paragraph breaks landed on 11 of 42 transcripts with no relation to length.
    A side-by-side on 2026-09-21 (same model, same temperature, same text) gave
    1 point from the string field and 4 from the array field.

    So `_clean` takes what the list holds. These pin what it does with the items
    the model puts in it anyway."""

    def test_the_items_come_back_in_order(self):
        self.assertEqual(T._clean(["Erstens.", "Zweitens."]),
                         ["Erstens.", "Zweitens."])

    def test_an_empty_list_stays_empty(self):
        """Silence. transcribe_one turns this into NO_SPEECH."""
        self.assertEqual(T._clean([]), [])

    def test_a_marker_the_model_added_is_stripped(self):
        """The app draws the bullets, and only when there are several points. A
        marker inside an item would print inside the one that duplicates it."""
        self.assertEqual(T._clean(["- Erstens.", "* Zweitens.", "\u2022 Drittens."]),
                         ["Erstens.", "Zweitens.", "Drittens."])

    def test_numbering_counts_as_a_marker(self):
        self.assertEqual(T._clean(["1. Erstens.", "2) Zweitens."]),
                         ["Erstens.", "Zweitens."])

    def test_blank_and_whitespace_items_go(self):
        """An empty item would render as an empty bullet, or as a double blank
        line in the middle of a transcript."""
        self.assertEqual(T._clean(["Erstens.", "", "   ", "Zweitens."]),
                         ["Erstens.", "Zweitens."])

    def test_a_hyphenated_word_is_not_a_marker(self):
        """The marker needs its space. Otherwise an item opening on a compound
        would lose its first word."""
        self.assertEqual(T._clean(["E-Mail-Adresse fehlt."]), ["E-Mail-Adresse fehlt."])

    def test_one_blob_instead_of_a_list_is_split(self):
        """The schema asks for a list, but genai_json salvages a malformed
        response. A blob has to land as items rather than as one giant
        paragraph."""
        self.assertEqual(T._clean("Erstens.\nZweitens."), ["Erstens.", "Zweitens."])

    def test_a_missing_field_is_not_an_item(self):
        self.assertEqual(T._clean(None), [])

    def test_both_schemas_ask_for_a_list(self):
        """The schema is the lever, not the prose above it. A "simplification"
        back to a string field silently returns v2's single block, and nothing
        else in this file would notice."""
        for schema, field in ((T._TRANSCRIBE_SCHEMA, "paragraphs"),
                              (T._SUMMARY_SCHEMA, "points")):
            self.assertEqual(schema["properties"][field]["type"], "array")
            self.assertIn(field, schema["required"])


class TranscribeOneTest(unittest.TestCase):
    def setUp(self):
        self.audio = b"\x00" * 4096      # duration_of falls back to bytes/2048

    def test_a_short_transcript_gets_no_summary(self):
        """Under the floor there is no second call at all, so it costs nothing."""
        client = FakeClient(FakeResp('{"lang":"de","paragraphs":["kurz und knapp"]}'))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["n_words"], 3)
        self.assertIsNone(out["summary"])
        self.assertEqual(len(client.calls), 1)

    def test_a_long_transcript_gets_one(self):
        long = " ".join(["wort"] * T.TRANSCRIBE_SUMMARY_MIN_WORDS)
        client = FakeClient(FakeResp('{"lang":"de","paragraphs":["%s"]}' % long),
                            FakeResp('{"points":["Es geht um Wörter."]}'))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["summary"], "Es geht um Wörter.")
        self.assertEqual(len(client.calls), 2)

    def test_the_paragraphs_are_joined_by_a_blank_line(self):
        """Down the whole path, because the app renders the text `pre-wrap`: The
        blank line IS the paragraph break the reader sees."""
        client = FakeClient(FakeResp(
            '{"lang":"de","paragraphs":["Also.","Dann noch was."]}'))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["text"], "Also.\n\nDann noch was.")
        self.assertEqual(out["n_words"], 4)

    def test_the_stored_summary_is_one_point_per_line(self):
        long = " ".join(["wort"] * 300)
        client = FakeClient(FakeResp('{"lang":"de","paragraphs":["%s"]}' % long),
                            FakeResp('{"points":["Erstens.","Zweitens."]}'))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["summary"], "Erstens.\nZweitens.")

    def test_the_floor_is_exclusive(self):
        """Exactly MIN_WORDS earns a summary; one word less does not. Pinned
        because this is the boundary the model kept getting wrong."""
        for n, want in ((T.TRANSCRIBE_SUMMARY_MIN_WORDS - 1, False),
                        (T.TRANSCRIBE_SUMMARY_MIN_WORDS, True)):
            text = " ".join(["w"] * n)
            client = FakeClient(FakeResp('{"lang":"de","paragraphs":["%s"]}' % text),
                                FakeResp('{"points":["s"]}'))
            out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
            self.assertEqual(out["summary"] is not None, want, f"{n} words")

    def test_a_refusal_is_recorded_not_raised(self):
        """Gemini answers RECITATION on some long monologues and returns no text.
        A re-run must skip it rather than buy the same refusal again."""
        client = FakeClient(FakeResp(None, finish="RECITATION"))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["failed"], "RECITATION")
        self.assertEqual(len(client.calls), 1)

    def test_a_loop_is_terminal_too(self):
        """The output budget is already 2.3x what the speech needs, so hitting it
        is a model repeating itself, not a transcript that ran long."""
        client = FakeClient(FakeResp(None, finish="MAX_TOKENS"))
        self.assertEqual(
            T.transcribe_one(client, self.audio, "audio/ogg", NoWait())["failed"],
            "MAX_TOKENS")

    def test_silence_is_a_failure_not_an_empty_transcript(self):
        client = FakeClient(FakeResp('{"lang":"de","paragraphs":[]}'))
        self.assertEqual(
            T.transcribe_one(client, self.audio, "audio/ogg", NoWait())["failed"],
            "NO_SPEECH")

    def test_a_failed_summary_keeps_the_transcript(self):
        """The transcript is the feature. The summary is a convenience on top of
        it, and losing it must not lose the thing it summarizes."""
        long = " ".join(["wort"] * 200)
        client = FakeClient(FakeResp('{"lang":"de","paragraphs":["%s"]}' % long),
                            FakeResp(None, finish="SAFETY"))
        out = T.transcribe_one(client, self.audio, "audio/ogg", NoWait())
        self.assertEqual(out["n_words"], 200)
        self.assertIsNone(out["summary"])


class AudioForTest(unittest.TestCase):
    """Both roads to a message's bytes, and neither one escaping its root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "cache").mkdir()
        (self.root / "tree" / BASE).mkdir(parents=True)
        self._cache, self._mroot = T.MEDIA_CACHE_DIR, T.MEDIA_ROOT
        T.MEDIA_CACHE_DIR, T.MEDIA_ROOT = self.root / "cache", self.root / "tree"
        conn = _conn()
        conn.execute("INSERT INTO chats (chat_id, name, media_base) VALUES (?,?,?)",
                     (CHAT, "Voice", BASE))
        for msg_id in (-501, -502, -503):
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                "is_media, media_kind, media_path, is_meta, source) "
                "VALUES (?,?,?,0,1700000000,1,'audio',?,0,'ios')",
                (msg_id, CHAT, f"kv{-msg_id}",
                 "one.opus" if msg_id == -502 else None))
        conn.commit()
        conn.close()

    def tearDown(self):
        T.MEDIA_CACHE_DIR, T.MEDIA_ROOT = self._cache, self._mroot
        conn = _conn()
        conn.execute("DELETE FROM voice_transcripts WHERE msg_id IN (-501,-502,-503)")
        conn.execute("DELETE FROM media_cache WHERE msg_id IN (-501,-502,-503)")
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.commit()
        conn.close()
        self.tmp.cleanup()

    def test_the_preview_cache_comes_first(self):
        (T.MEDIA_CACHE_DIR / "c.ogg").write_bytes(b"cached")
        conn = _conn()
        conn.execute("INSERT INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
                     "VALUES (-501,'audio','c.ogg','audio/ogg',6)")
        conn.commit()
        self.assertEqual(T.media_bytes(conn, -501), (b"cached", "audio/ogg"))
        conn.close()

    def test_the_raw_tree_is_the_fallback(self):
        (T.MEDIA_ROOT / BASE / "one.opus").write_bytes(b"raw")
        conn = _conn()
        self.assertEqual(T.media_bytes(conn, -502)[0], b"raw")
        conn.close()

    def test_no_bytes_anywhere_is_not_an_error(self):
        """A wa-web message the bridge never downloaded, or media we purged. It
        is skipped, because a transcript run must not fail on one."""
        conn = _conn()
        self.assertIsNone(T.media_bytes(conn, -503))
        conn.close()

    def test_a_cache_row_without_its_file_falls_through(self):
        conn = _conn()
        conn.execute("INSERT INTO media_cache (msg_id, kind, rel_path, mime, bytes) "
                     "VALUES (-502,'audio','gone.ogg','audio/ogg',1)")
        (T.MEDIA_ROOT / BASE / "one.opus").write_bytes(b"raw")
        conn.commit()
        self.assertEqual(T.media_bytes(conn, -502)[0], b"raw")
        conn.close()

    def test_a_path_escaping_its_root_is_refused(self):
        conn = _conn()
        conn.execute("UPDATE messages SET media_path = ? WHERE msg_id = -502",
                     ("../../etc/passwd",))
        conn.commit()
        self.assertIsNone(T.media_bytes(conn, -502))
        conn.close()


class CandidatesAndStoreTest(unittest.TestCase):
    def setUp(self):
        conn = _conn()
        conn.execute("INSERT INTO chats (chat_id, name) VALUES (?, 'Voice')", (CHAT,))
        for msg_id, kind in ((-601, "audio"), (-602, "audio"), (-603, "image")):
            conn.execute(
                "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, "
                "is_media, media_kind, is_meta, source) "
                "VALUES (?,?,?,0,?,1,?,0,'ios')",
                (msg_id, CHAT, f"kc{-msg_id}", 1700000000 - msg_id, kind))
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = _conn()
        conn.execute("DELETE FROM voice_transcripts WHERE msg_id IN (-601,-602,-603)")
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.execute("DELETE FROM llm_artifacts WHERE scope = 'message'")
        conn.commit()
        conn.close()

    def test_only_voice_messages_are_candidates(self):
        conn = _conn()
        self.assertEqual(set(T.candidates(conn, None, False, False, 0)), {-601, -602})
        conn.close()

    def test_a_transcribed_message_is_not_re_offered(self):
        conn = _conn()
        T._store(conn, -601, "h1", {"lang": "de", "text": "da", "n_words": 1})
        conn.commit()
        self.assertEqual(T.candidates(conn, None, False, False, 0), [-602])
        conn.close()

    def test_a_failure_is_skipped_until_asked_for(self):
        """The whole point of recording a refusal: The next run does not pay for
        it again, unless you say so."""
        conn = _conn()
        T._store(conn, -601, "h1", {"failed": "RECITATION"})
        conn.commit()
        self.assertEqual(T.candidates(conn, None, False, False, 0), [-602])
        self.assertEqual(set(T.candidates(conn, None, False, True, 0)), {-601, -602})
        conn.close()

    def test_an_empty_account_leaves_the_message_for_the_next_run(self):
        self.addCleanup(llm_provider.out_of_credits_since.clear)
        client = mock.Mock()
        client.models.generate_content.side_effect = RuntimeError(
            "402 Your prepayment credits are depleted.")
        conn = _conn()
        with mock.patch.object(T, "media_bytes", return_value=(b"x", "audio/ogg")), \
                mock.patch.object(T.llm_provider, "make_client", return_value=client):
            self.assertEqual(T.run(conn, [-601]), (0, 0))
        self.assertIn(-601, T.candidates(conn, None, False, False, 0))
        conn.close()

    def test_the_cache_is_keyed_by_audio_not_by_message(self):
        """A wa-web placeholder is superseded by the phone backfill under a new
        msg_id. Keyed by msg_id, every backfill would re-buy the transcript."""
        conn = _conn()
        T._store(conn, -601, "same-audio", {"lang": "de", "text": "hallo da",
                                            "n_words": 2, "summary": None})
        conn.commit()
        self.assertEqual(T._cached(conn, "same-audio")["text"], "hallo da")
        self.assertIsNone(T._cached(conn, "other-audio"))
        conn.close()

    def _age_the_prompt(self, msg_id):
        conn = _conn()
        conn.execute("UPDATE voice_transcripts SET prompt_ver = 'v0' WHERE msg_id = ?",
                     (msg_id,))
        conn.commit()
        conn.close()

    def test_an_older_prompt_makes_a_transcript_missing_again(self):
        """The shape is half the feature, so a prompt bump has to reach what is
        already on screen. maint.sh runs the CLI with no flags, so this is the
        only way a re-shaped transcript ever reaches prod."""
        conn = _conn()
        T._store(conn, -601, "h1", {"lang": "de", "text": "da", "n_words": 1})
        conn.commit()
        self.assertEqual(T.candidates(conn, None, False, False, 0), [-602])
        conn.close()
        self._age_the_prompt(-601)
        conn = _conn()
        self.assertEqual(set(T.candidates(conn, None, False, False, 0)), {-601, -602})
        conn.close()

    def test_an_old_failure_is_not_re_bought_by_a_bump(self):
        """A refusal is about the audio, not the prompt. Re-offering it would buy
        the same RECITATION on every prompt version, forever."""
        conn = _conn()
        T._store(conn, -601, "h1", {"failed": "RECITATION"})
        conn.commit()
        conn.close()
        self._age_the_prompt(-601)
        conn = _conn()
        self.assertEqual(T.candidates(conn, None, False, False, 0), [-602])
        self.assertEqual(set(T.candidates(conn, None, False, True, 0)), {-601, -602})
        conn.close()

    def test_a_plain_run_leaves_the_backlog_alone(self):
        """The default reaches back TRANSCRIBE_MAX_AGE_DAYS. The seeded messages
        are from 2023, so a plain run buys nothing at all."""
        conn = _conn()
        self.assertEqual(T.candidates(conn, None, False, False), [])
        conn.close()

    def test_a_recent_message_is_picked_up_by_a_plain_run(self):
        conn = _conn()
        conn.execute("UPDATE messages SET ts = strftime('%s','now') - 3600 "
                     "WHERE msg_id = -601")
        conn.commit()
        self.assertEqual(T.candidates(conn, None, False, False), [-601])
        conn.close()

    def test_storing_twice_updates_rather_than_duplicates(self):
        conn = _conn()
        T._store(conn, -601, "h1", {"failed": "RETRIES"})
        T._store(conn, -601, "h2", {"lang": "en", "text": "now it worked",
                                    "n_words": 3})
        conn.commit()
        row = conn.execute("SELECT audio_sha256, text, failed FROM voice_transcripts "
                           "WHERE msg_id = -601").fetchone()
        self.assertEqual(row, ("h2", "now it worked", None))
        conn.close()


class ServedToTheAppTest(unittest.TestCase):
    """The transcript has to reach the bubble, or none of the above matters."""

    def setUp(self):
        conn = _conn()
        conn.execute("INSERT INTO chats (chat_id, name, in_scope) "
                     "VALUES (?, 'Voice', 0)", (CHAT,))
        conn.execute(
            "INSERT INTO messages (msg_id, chat_id, key_id, from_me, ts, is_media, "
            "media_kind, mime, is_meta, source) VALUES (-701,?,'kv701',0,1700000000,"
            "1,'audio','audio/ogg',0,'ios')", (CHAT,))
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = _conn()
        conn.execute("DELETE FROM voice_transcripts WHERE msg_id = -701")
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (CHAT,))
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT,))
        conn.commit()
        conn.close()

    def _msg(self) -> dict:
        async def go():
            async with server.app.router.lifespan_context(server.app):
                async with AsyncClient(transport=ASGITransport(app=server.app),
                                       base_url="http://t") as c:
                    r = await c.get(f"/api/chats/{CHAT}/messages")
                    r.raise_for_status()
            return r.json()
        return next(m for m in asyncio.run(go())["messages"] if m["msg_id"] == -701)

    def test_an_untranscribed_message_carries_nulls(self):
        m = self._msg()
        self.assertIsNone(m["transcript"])
        self.assertEqual(m["transcript_words"], 0)

    def test_the_transcript_and_its_summary_are_served(self):
        conn = _conn()
        T._store(conn, -701, "h", {"lang": "de", "text": "hallo zusammen",
                                   "n_words": 2, "summary": "Ein Gruß."})
        conn.commit()
        conn.close()
        m = self._msg()
        self.assertEqual(m["transcript"], "hallo zusammen")
        self.assertEqual(m["transcript_lang"], "de")
        self.assertEqual(m["transcript_words"], 2)
        self.assertEqual(m["transcript_summary"], "Ein Gruß.")

    def test_a_failed_one_serves_no_transcript(self):
        """A row exists, so the message was looked at. The client must still show
        nothing rather than a toggle that opens onto empty."""
        conn = _conn()
        T._store(conn, -701, "h", {"failed": "RECITATION"})
        conn.commit()
        conn.close()
        self.assertIsNone(self._msg()["transcript"])


class Recorder:
    """Stands in for the EventHub, to see what the pass woke up."""

    def __init__(self):
        self.published = []

    def publish(self, ev):
        self.published.append(ev)


class LiveTriggerTest(unittest.TestCase):
    """A voice note is transcribed when it ARRIVES, not on the next batch run.

    api/ingest.py calls server.read_new_media() from the media-cache path. What
    matters here is the arithmetic around the paid call, not the call: That a
    burst costs one pass, that a note landing mid-pass is still bought, and that
    a pass which buys nothing cannot spin."""

    def setUp(self):
        self.events = Recorder()
        server.app.state.events = self.events
        self._coalesce = server._MEDIA_COALESCE_S
        self._sync = server._read_media_sync
        server._MEDIA_COALESCE_S = 0
        server._reading_media = False

    def tearDown(self):
        server._MEDIA_COALESCE_S = self._coalesce
        server._read_media_sync = self._sync
        server._reading_media = False

    def test_a_pass_that_bought_something_wakes_the_page(self):
        server._read_media_sync = lambda: 2
        asyncio.run(server.read_new_media())
        self.assertEqual(self.events.published, [{"type": "changed"}])

    def test_a_pass_that_bought_nothing_says_nothing(self):
        """Every ingest of any media could trigger this. A bump per no-op would
        make the SPA refetch the whole list for nothing."""
        server._read_media_sync = lambda: 0
        asyncio.run(server.read_new_media())
        self.assertEqual(self.events.published, [])

    def test_a_failure_never_reaches_the_ingest(self):
        """The bytes are already stored. A Gemini outage costs the transcript,
        never the upload that was going fine."""
        def boom():
            raise RuntimeError("gemini is having a day")
        server._read_media_sync = boom
        asyncio.run(server.read_new_media())        # must not raise
        self.assertFalse(server._reading_media)

    def test_a_burst_costs_one_pass(self):
        calls = []

        async def _both():
            server._read_media_sync = lambda: (calls.append(1), 1)[1]
            first = asyncio.create_task(server.read_new_media())
            # The second note lands while the first trigger is still in flight.
            await server.read_new_media()
            await first

        asyncio.run(_both())
        self.assertEqual(len(calls), 1)

    def test_the_in_flight_guard_is_released(self):
        server._read_media_sync = lambda: 1
        asyncio.run(server.read_new_media())
        self.assertFalse(server._reading_media)


class LivePassTest(unittest.TestCase):
    """_read_media_sync's loop. It re-checks because the guard above drops the
    trigger for a note that lands mid-pass, so the running pass has to find it."""

    def setUp(self):
        self._candidates, self._run = T.candidates, T.run

    def tearDown(self):
        T.candidates, T.run = self._candidates, self._run

    def test_it_re_checks_until_there_is_nothing_left(self):
        batches = [[-901, -902], [-903], []]
        T.candidates = lambda conn, limit, **kw: batches.pop(0) if batches else []
        T.run = lambda conn, ids, *a, **kw: (len(ids), 0)
        self.assertEqual(server._read_media_sync(), 3)

    def test_a_pass_that_stored_nothing_ends_the_loop(self):
        """A message whose audio we no longer hold is a candidate forever. It
        stores nothing, so it must not be re-offered to a second pass."""
        seen = []

        def candidates(conn, limit, **kw):
            seen.append(1)
            return [-904]

        T.candidates = candidates
        T.run = lambda conn, ids, *a, **kw: (0, 0)
        self.assertEqual(server._read_media_sync(), 0)
        self.assertEqual(len(seen), 1)

    def test_it_stops_at_the_pass_cap(self):
        """Nothing that spends money runs unbounded with nobody watching."""
        T.candidates = lambda conn, limit, **kw: [-905]
        T.run = lambda conn, ids, *a, **kw: (1, 0)
        self.assertEqual(server._read_media_sync(), server._MEDIA_LIVE_PASSES)


if __name__ == "__main__":
    unittest.main()
