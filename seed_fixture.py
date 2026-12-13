"""Build the local fixture DB the app is developed and verified against.

    .venv/bin/python seed_fixture.py            # -> fixture.db + fixture-media/
    .venv/bin/python seed_fixture.py --big 0    # skip the 5k-message chat (fast)

Then point the dev servers at it (this is what .claude/launch.json already does):

    UNTHREAD_DB=$PWD/fixture.db UNTHREAD_MEDIA_CACHE=$PWD/fixture-media \
        UNTHREAD_REQUIRE_AUTH=0 uv run uvicorn server:app --port 8770

The real archive is hundreds of chats of personal data and can't be
checked in, so this stands in for it. It is NOT a small copy of prod: It is
built to hold at least one row of every shape the UI has a branch for, because
the shapes are what break rendering, and a hand-made fixture drifts towards the
happy path. Each section below names the branch it exists to light up. If you
add a rendering path, add a row here.

Deterministic apart from the clock: Timestamps are anchored to now (relative
dates are half the chat list) and everything else is seeded from _FIXTURE_SEED.
Safe to delete and rebuild at any time.
"""
import argparse
import random
import struct
import subprocess
import sqlite3
import time
import zlib
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
_FIXTURE_SEED = 20260812
NOW = int(time.time())
DAY = 86400
_ME = None                      # sender of my own messages is NULL, like the real rows

_rnd = random.Random(_FIXTURE_SEED)

_PEOPLE = {                     # jid_key -> display name
    "41791234567": "Alex Example",
    "41792345678": "Nina Sample",
    "41793456789": "Toby Testuser",
    "41794567890": "Sam Sandbox",
    "41795678901": "Luca Placeholder",
    "41796789012": "Priya Demo",
}
JID = {v: k for k, v in _PEOPLE.items()}

# Who is in my phone's address book, as opposed to merely having told WhatsApp
# their name. The split is what the VIP crown reads (server._vip), so the fixture
# has to have both kinds or every thread wears one.
_ADDRESSBOOK = {"41791234567", "41792345678", "41794567890"}


# ------------------------------------------------------------------ media --
# Real bytes, so the <img>/<video> tags actually resolve and the lightbox has
# something to open. Images are generated here rather than checked in (a binary
# blob in git for a fixture is worse than 20 lines of PNG encoder). Video and
# audio need a codec, so they come from ffmpeg when it's installed and degrade
# to the media_missing placeholder when it isn't.

def png(w: int, h: int, hue: tuple[int, int, int]) -> bytes:
    """A w×h PNG with a diagonal gradient in `hue`, so each fixture image is
    visually distinct and obviously not a broken-image icon."""
    rows = []
    for y in range(h):
        px = bytearray([0])
        for x in range(w):
            t = (x / w + y / h) / 2
            px += bytes(int(c * (0.35 + 0.65 * t)) for c in hue)
        rows.append(bytes(px))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
            + chunk(b"IEND", b""))


def pdf(title: str) -> bytes:
    """Smallest PDF that opens: One page, one line of text."""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 120] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = f"BT /F1 14 Tf 20 60 Td ({title}) Tj ET".encode()
    objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objs) + 1, xref))
    return bytes(out)


def ffmpeg_sample(path: Path, kind: str) -> bool:
    """One second of test video / a sine tone. False when ffmpeg isn't installed,
    the caller then leaves the message as media_missing, which is a shape the UI
    has to handle anyway."""
    src, codec = ({
        "video": (["-f", "lavfi", "-i", "testsrc=size=320x240:rate=15"],
                  ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]),
        "audio": (["-f", "lavfi", "-i", "sine=frequency=440"], ["-c:a", "aac"]),
    })[kind]
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *src, "-t", "1",
                        str(path)], check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


# ------------------------------------------------------------------ writer --

class Seed:
    def __init__(self, conn: sqlite3.Connection, media_dir: Path):
        self.c = conn
        self.media = media_dir
        self.mid = 0
        self.tid = 0

    # -- rows ----------------------------------------------------------------
    def chat(self, chat_id, name, *, kind="group", in_scope=0, members=None,
             announce=0, unread=None, marked_unread=0):
        self.c.execute(
            "INSERT INTO chats(chat_id,name,chat_type,in_scope,n_participants,"
            "n_members,is_announce,wa_unread_count,wa_marked_unread,"
            "wa_unread_synced_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (chat_id, name, kind, in_scope, members or 2, members, announce,
             unread, marked_unread, NOW if unread or marked_unread else None))
        return chat_id

    def msg(self, chat, ts, who, text=None, *, thread=None, meta=0, media=None,
            caption=None, mime=None, missing=0, sticker=0, reply_to=None,
            quoted=None, unread=0, stanza=True, jid=None):
        """One message. `who` is the sender's display name. _ME means my own, and
        a bare id means a sender no contact names (which is what the UI has to
        resolve, or fail to). `jid` overrides the author JID, for a sender whose
        stored name is their PUSH name and whose real one is in contacts."""
        self.mid += 1
        mid = self.mid
        self.c.execute(
            "INSERT INTO messages(msg_id,chat_id,key_id,stanza_id,from_me,sender,"
            "sender_jid,ts,message_type,source,is_meta,is_media,media_kind,"
            "media_missing,text,mime,caption,is_sticker,reply_key_id,"
            "quoted_data,thread_id,wa_unread) "
            "VALUES(?,?,?,?,?,?,?,?,0,'wa-web',?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, chat, f"k{mid:06d}", f"3EB0{mid:016X}" if stanza else None,
             0 if who is not _ME else 1, who,
             jid or (f"{JID[who]}@s.whatsapp.net" if who in JID else None),
             ts, meta, 1 if media else 0, media, missing, text, mime,
             caption, sticker, reply_to, quoted, thread, unread))
        return mid

    def thread(self, chat, label, summary, *, long=None, method="llm_disentangle"):
        self.tid += 1
        self.c.execute(
            "INSERT INTO threads(thread_id,chat_id,stable_key,label,summary,"
            "summary_long,method) VALUES(?,?,?,?,?,?,?)",
            (self.tid, chat, f"{chat}:{self.tid}", label, summary, long, method))
        return self.tid

    def close_thread(self, tid):
        """Fill a thread's span from the messages that ended up in it."""
        self.c.execute(
            "UPDATE threads SET"
            " start_ts=(SELECT MIN(ts) FROM messages WHERE thread_id=threads.thread_id),"
            " end_ts=(SELECT MAX(ts) FROM messages WHERE thread_id=threads.thread_id),"
            " last_active_ts=(SELECT MAX(ts) FROM messages WHERE thread_id=threads.thread_id),"
            " n_msgs=(SELECT COUNT(*) FROM messages WHERE thread_id=threads.thread_id)"
            " WHERE thread_id=?", (tid,))

    def attach(self, msg_id, kind, data: bytes, mime: str, ext: str):
        rel = f"{msg_id}.{ext}"
        (self.media / rel).write_bytes(data)
        self._cache_row(msg_id, kind, rel, mime, len(data))

    def attach_encoded(self, msg_id, kind, ext, mime) -> bool:
        """Let ffmpeg write the file itself, for the formats we can't synthesize."""
        rel = f"{msg_id}.{ext}"
        if not ffmpeg_sample(self.media / rel, kind):
            self.c.execute("UPDATE messages SET media_missing=1, mime=NULL "
                           "WHERE msg_id=?", (msg_id,))
            return False
        self._cache_row(msg_id, kind, rel, mime, (self.media / rel).stat().st_size)
        return True

    def _cache_row(self, msg_id, kind, rel, mime, size):
        self.c.execute(
            "INSERT INTO media_cache(msg_id,kind,rel_path,mime,bytes) VALUES(?,?,?,?,?)",
            (msg_id, kind, rel, mime, size))

    def react(self, msg_id, *pairs):
        for actor, emoji in pairs:
            self.c.execute(
                "INSERT INTO reactions(msg_id,actor,emoji,ts) VALUES(?,?,?,?)",
                (msg_id, actor, emoji, NOW - 3600))

    def receipts(self, msg_id, delivered=(), read=()):
        for actor in delivered:
            self.c.execute("INSERT INTO message_receipts(msg_id,actor,kind,ts) "
                           "VALUES(?,?,'delivered',?)", (msg_id, actor, NOW - 7200))
        for actor in read:
            self.c.execute("INSERT OR IGNORE INTO message_receipts(msg_id,actor,kind,ts) "
                           "VALUES(?,?,'delivered',?)", (msg_id, actor, NOW - 7200))
            self.c.execute("INSERT INTO message_receipts(msg_id,actor,kind,ts) "
                           "VALUES(?,?,'read',?)", (msg_id, actor, NOW - 7000))

    def triage(self, msg_ids, *, archived=None, snoozed=None):
        for m in msg_ids:
            self.c.execute("INSERT INTO message_triage(msg_id,archived_at,snoozed_until) "
                           "VALUES(?,?,?)", (m, archived, snoozed))


# ------------------------------------------------------------------- build --

def build(conn, media_dir: Path, big: int) -> None:
    s = Seed(conn, media_dir)

    for jid, name in _PEOPLE.items():
        conn.execute(
            "INSERT INTO contacts(jid_key,name,source) VALUES(?,?,?)",
            (jid, name, "addressbook" if jid in _ADDRESSBOOK else "pushname"))

    # --- the everyday corpus: Threaded groups, plain groups, 1:1s -----------
    # The baseline the chat list, the Open/New/Done chips and both search scopes
    # are read against. German and English mixed, because the real archive is 76/22
    # and umlauts have broken FTS tokenizing before.
    flats = s.chat("flats@g.us", "Flat Hunters", in_scope=1, members=14)
    t = s.thread(flats, "Flat in Alfama",
                 "A 2-room sublet in Alfama at 1450 including utilities.",
                 long="Nina posted a 2-room flat in Alfama, 1450 including "
                      "utilities, free from 1.9. Tobias asked for photos, Sarah "
                      "asked whether it is still available. No one has viewed it yet.")
    base = NOW - 5 * 3600
    s.msg(flats, base, "Alex Example", "hey all, quick question", thread=t)
    m = s.msg(flats, base + 240, "Nina Sample",
              "2-Zimmer-Wohnung in Alfama frei ab 1.9.<br>1450.- inkl. NK",
              thread=t, unread=1)
    photo = s.msg(flats, base + 300, "Nina Sample", media="image", caption="Wohnzimmer",
                  mime="image/png", thread=t, unread=1)
    s.attach(photo, "image", png(640, 420, (90, 150, 200)), "image/png", "png")
    s.react(m, ("41793456789", "👍"), ("41794567890", "👍"), ("41796789012", "🔥"))
    r = s.msg(flats, base + 480, "Toby Testuser", "sieht super aus, sind Fotos irgendwo?",
              thread=t, unread=1, reply_to=f"k{m:06d}",
              quoted="2-Zimmer-Wohnung in Alfama frei ab 1.9.")
    s.msg(flats, base + 720, "Nina Sample", "@41791234567 hat die Fotos", thread=t)
    s.msg(flats, base + 960, "Sam Sandbox", "ist die noch frei?", thread=t,
          reply_to=f"k{photo:06d}", quoted=None)
    s.close_thread(t)

    t = s.thread(flats, "Bürgschaft und Betreibungsauszug",
                 "What paperwork Lisbon landlords actually ask for.")
    base = NOW - 32 * 3600
    s.msg(flats, base, "Luca Placeholder",
          "Frage: braucht ihr immer einen Betreibungsauszug?", thread=t)
    s.msg(flats, base + 240, "Alex Example", "bei mir wollten sie den, plus Lohnausweis",
          thread=t)
    s.msg(flats, base + 480, "Priya Demo",
          "same, and they wanted a Mietzinsdepot of 3 months", thread=t)
    s.close_thread(t)

    # Unlabelled thread: 54% of prod threads have a summary but no label, and the
    # card falls back to the summary for its title.
    t = s.thread(flats, None, "A room in a shared flat in Kreis 4, available October.")
    base = NOW - 3 * DAY
    s.msg(flats, base, "Toby Testuser", "WG-Zimmer Kreis 4, ab Oktober, 900.-", thread=t)
    s.msg(flats, base + 240, "Sam Sandbox", "wie viele Leute wohnen da?", thread=t)
    s.close_thread(t)

    hike = s.chat("hike@g.us", "Hiking Club", in_scope=1, members=22)
    t = s.thread(hike, "Säntis am Samstag", "Weather looks fine for Säntis on Saturday.")
    base = NOW - 10 * 3600
    s.msg(hike, base, "Luca Placeholder", "Wetter für Samstag sieht gut aus, Säntis?",
          thread=t)
    s.msg(hike, base + 240, "Toby Testuser", "bin dabei, wann Treffpunkt?", thread=t)
    s.msg(hike, base + 480, "Luca Placeholder", "7:10 ab HB", thread=t)
    s.close_thread(t)
    t = s.thread(hike, "Steigeisen leihen", "Someone needs to borrow crampons in size 42.")
    base = NOW - 2 * DAY
    s.msg(hike, base, "Priya Demo", "hat jemand Steigeisen in 42 zum Ausleihen?", thread=t)
    s.msg(hike, base + 240, "Alex Example", "ja, kannst du haben", thread=t)
    s.close_thread(t)

    dev = s.chat("dev@g.us", "Web Dev Club", in_scope=1, members=61, unread=4)
    t = s.thread(dev, "React Compiler in prod",
                 "Experiences running the React Compiler on a real codebase.")
    base = NOW - 7 * 3600
    s.msg(dev, base, "Priya Demo", "anyone running the React Compiler in prod yet?",
          thread=t, unread=1)
    s.msg(dev, base + 240, "Sam Sandbox", "we turned it on last month, mostly uneventful",
          thread=t, unread=1)
    s.msg(dev, base + 480, "Priya Demo", "did you have to drop your useMemos?",
          thread=t, unread=1)
    s.msg(dev, base + 720, "Sam Sandbox", "we left them, it just stops mattering",
          thread=t, unread=1)
    s.close_thread(t)
    muted = t = s.thread(dev, "Hiring: Senior FE, Lisbon",
                         "A senior frontend role in Lisbon, 130-150k.")
    base = NOW - 28 * 3600
    s.msg(dev, base, "Toby Testuser", "we're hiring a senior FE, Lisbon, 130-150k", thread=t)
    s.msg(dev, base + 240, "Priya Demo", "is that with or without bonus?", thread=t)
    s.msg(dev, base + 480, "Toby Testuser", "without", thread=t)
    s.close_thread(t)
    t = s.thread(dev, "CSS color-mix support",
                 "Whether color-mix() is safe to ship without a fallback.")
    base = NOW - 2 * DAY - 6 * 3600
    s.msg(dev, base, "Sam Sandbox", "is color-mix() safe to ship without a fallback now?",
          thread=t)
    s.msg(dev, base + 240, "Priya Demo", "baseline since 2023, yes", thread=t)
    s.close_thread(t)

    fam = s.chat("fam@g.us", "Familie Muster", in_scope=1, members=9)
    t = s.thread(fam, "Geburtstag Mama", "Planning a lunch for Mum's birthday on the 22nd.")
    base = NOW - 18 * 3600
    s.msg(fam, base, "Nina Sample", "Mamas Geburtstag: Mittagessen am 22.?", thread=t)
    s.msg(fam, base + 240, "Luca Placeholder", "passt bei uns", thread=t)
    s.msg(fam, base + 480, "Alex Example", "ich reserviere", thread=t)
    s.close_thread(t)

    # Small un-threaded groups: The demoted-to-plain-messages path (stage 4).
    team = s.chat("team@g.us", "Team Banter", members=14, unread=2)
    base = NOW - 90 * 60
    s.msg(team, base, "Alex Example", "wer will einen kaffee", unread=1)
    s.msg(team, base + 300, "Toby Testuser", "der neue roaster an der Langstrasse ist gut",
          unread=1)
    s.msg(team, base + 600, "Luca Placeholder", "notiert")

    ski = s.chat("ski@g.us", "Ski crew", members=11)
    base = NOW - 20 * 3600
    s.msg(ski, base, "Sam Sandbox", "Schnee ist da 🎿")
    s.msg(ski, base + 300, "Priya Demo", "wann fahrt ihr?")
    s.msg(ski, base + 600, "Sam Sandbox", "Freitag früh")
    own = s.msg(ski, base + 720, _ME, "nehmt ihr die 7:12?")
    s.receipts(own, delivered=["41794567890"], read=["41796789012"])

    book = s.chat("book@g.us", "Book club", members=17)
    base = NOW - 38 * 3600
    s.msg(book, base, "Nina Sample", "next book: Die Vermessung der Welt")
    s.msg(book, base + 300, "Luca Placeholder", "read it, it's great")

    padel = s.chat("padel@g.us", "Padel Tuesdays", members=8, unread=1)
    base = NOW - 8 * 3600
    s.msg(padel, base, "Toby Testuser", "Platz ist gebucht, 19:00", unread=1)
    s.msg(padel, base + 300, "Priya Demo", "bin da")

    gigs = s.chat("gigs@g.us", "Konzerte & Gigs", members=33)
    base = NOW - 4 * DAY
    gig = s.msg(gigs, base, "Priya Demo", "Kraftwerk spielt im November in Lissabon")
    s.msg(gigs, base + 300, "Sam Sandbox", "Tickets ab morgen")

    nb = s.chat("neighbours@g.us", "Hausgemeinschaft", members=12)
    s.msg(nb, NOW - 3 * DAY - 4 * 3600, "Alex Example", "Waschküche ist am Samstag frei")

    s.chat("41792345678@s.whatsapp.net", "Nina Sample", kind="individual")
    s.msg("41792345678@s.whatsapp.net", NOW - 6 * 3600, "Nina Sample",
          "bringst du morgen den Bohrer mit?")
    s.chat("41793456789@s.whatsapp.net", "Toby Testuser", kind="individual")
    s.msg("41793456789@s.whatsapp.net", NOW - 2 * DAY - 2 * 3600, "Toby Testuser",
          "danke nochmal für gestern!")

    # --- the rich 1:1: Every message shape in one scrollable feed ------------
    # Media of every kind, both placeholder reasons, quoted replies, reactions,
    # each tick state, and the text extremes. This is the chat to open when a
    # change touches how a message is drawn.
    # No `members`: A real 1:1 carries no n_members (prod: 0 of 45 individual
    # chats do), and setting it here made the UI read this chat as a group and
    # prefix the preview line with a name the row's title already says.
    alex = s.chat("41791234567@s.whatsapp.net", "Alex Example", kind="individual")
    base = NOW - 26 * 3600
    s.msg(alex, base, "Alex Example", "schau mal was ich gefunden habe")

    img = s.msg(alex, base + 60, "Alex Example", media="image", mime="image/png",
                caption="am See")
    s.attach(img, "image", png(720, 480, (230, 160, 60)), "image/png", "png")
    s.react(img, ("41791234567", "❤️"))

    img2 = s.msg(alex, base + 120, "Alex Example", media="image", mime="image/png")
    s.attach(img2, "image", png(480, 640, (70, 180, 120)), "image/png", "png")

    stick = s.msg(alex, base + 180, "Alex Example", media="sticker", mime="image/png",
                  sticker=1)
    s.attach(stick, "image", png(256, 256, (200, 90, 190)), "image/png", "png")

    vid = s.msg(alex, base + 240, "Alex Example", media="video", mime="video/mp4")
    s.attach_encoded(vid, "video", "mp4", "video/mp4")
    aud = s.msg(alex, base + 300, "Alex Example", media="audio", mime="audio/mp4")
    s.attach_encoded(aud, "audio", "m4a", "audio/mp4")

    doc = s.msg(alex, base + 360, "Alex Example", media="document",
                mime="application/pdf", caption="Mietvertrag.pdf")
    s.attach(doc, "document", pdf("Mietvertrag Muster"), "application/pdf", "pdf")

    # A vCard: Media the archive describes but never stores as a servable file.
    s.msg(alex, base + 420, "Alex Example", media="contact", missing=1)
    # The backup listed it and shipped no bytes: The placeholder that never resolves.
    s.msg(alex, base + 480, "Alex Example", media="image", missing=1, caption="Grillabend")
    # Metadata only, bytes due with the next phone backup (media_pending).
    s.msg(alex, base + 540, "Alex Example", media="video")

    quoted_me = s.msg(alex, base + 600, _ME, "ja das ist der Steg beim Tiefenbrunnen")
    s.receipts(quoted_me, read=["41791234567"])
    s.msg(alex, base + 660, "Alex Example", "genau der", reply_to=f"k{quoted_me:06d}",
          quoted="ja das ist der Steg beim Tiefenbrunnen")
    # Reply to media: The quote block has no text, only a media noun.
    s.msg(alex, base + 720, _ME, "wo ist das?", reply_to=f"k{img:06d}")
    # Reply to a parent that is NOT in the archive: Falls back to the stored snippet.
    s.msg(alex, base + 780, "Alex Example", "das war letztes Jahr",
          reply_to="k000000-gone", quoted="hattest du nicht Fotos vom Ausflug?")

    s.msg(alex, base + 840, "Alex Example",
          "kurze Zusammenfassung von gestern, sorry für die Länge:\n\n"
          + "\n".join(f"{i}. " + _rnd.choice([
              "Wir haben die Offerte durchgegangen und ein paar Punkte gefunden.",
              "Der Termin mit der Verwaltung steht noch nicht fest.",
              "Die Kosten für den Umbau liegen deutlich über dem Voranschlag.",
              "Bitte schaut euch die Unterlagen an, bevor wir entscheiden.",
          ]) for i in range(1, 19)))
    s.msg(alex, base + 900, "Alex Example", "🎉🎉🎉")
    s.msg(alex, base + 960, "Alex Example",
          "https://www.beispiel-immobilien.example/inserate/alfama-2-zimmer"
          "?ref=whatsapp&utm_source=chat&utm_campaign=sehr-langer-parameter")
    s.msg(alex, base + 1020, "Alex Example", "Betreibungsregisterauszugsbestellformular")
    # Delivered but not read, next to the read one above: The two ✓✓ states the
    # feed has to tell apart, in the same chat and on the same bubble colour.
    delivered_me = s.msg(alex, base + 1050, _ME, "sag mir Bescheid")
    s.receipts(delivered_me, delivered=["41791234567"])
    # A ✓ with no receipt at all: "we don't know", which must draw no ticks.
    s.msg(alex, base + 1080, _ME, "alles klar, danke!")
    # Sent before the bridge existed: No stanza id, so reply/react fall back.
    s.msg(alex, base + 1140, "Alex Example", "bis Donnerstag", stanza=False)

    # Just sent, so it is still inside WhatsApp's edit window and wears the
    # pencil. Everything else of mine here is hours old, which is the state the
    # button is hidden in: Without this the affordance is unreachable in dev.
    s.msg(alex, NOW - 120, _ME, "bin um 19h dort, glaub ich")

    # Media older than MEDIA_MAX_AGE_DAYS: Served as 410, drawn as "removed".
    s.msg(alex, NOW - 400 * DAY, "Alex Example", media="image", mime="image/png",
          caption="Sommer 2025")

    # --- structural variants ------------------------------------------------
    # Titles: A 1:1 the bridge saw first has chats.name NULL and is titled from
    # contacts. With no contact either, the raw JID is all there is.
    named_by_contact = s.chat("41794567890@s.whatsapp.net", None, kind="individual")
    s.msg(named_by_contact, NOW - 5 * DAY, "Sam Sandbox", "bis später!")
    unknown = s.chat("41797000111@s.whatsapp.net", None, kind="individual")
    s.msg(unknown, NOW - 6 * DAY, "41797000111", "Ihre Sendung wurde zugestellt.")

    # Senders: `sender` holds the PUSH name, which is what they call themselves.
    # The address book, keyed by the author JID, is what I call them, and it wins
    # (37,938 messages in the real archive show a push name where a contact name
    # exists). Two shapes, because two ids reach the address book: A LID author
    # (the live path) and a phone one.
    conn.execute("INSERT INTO contacts(jid_key,name) VALUES('41200000003369',"
                 "'Barbara Mockson')")
    conn.execute("INSERT INTO contacts(jid_key,name) VALUES('41798887766',"
                 "'Marco Stubbs')")
    t = s.thread(flats, None, "Where the flat key ended up.")
    s.msg(flats, NOW - 4 * DAY, "bea", "hat noch jemand den Schlüssel?",
          thread=t, jid="41200000003369@lid")
    s.msg(flats, NOW - 4 * DAY + 300, "mst", "ich glaub im Briefkasten",
          thread=t, jid="41798887766@s.whatsapp.net")
    s.close_thread(t)

    # Status updates: A sibling pseudo-chat interleaved into the 1:1 on request.
    status = s.chat("41792345678@status", None, kind="individual")
    for i in range(3):
        s.msg(status, NOW - (i + 1) * 5 * 3600, "Nina Sample",
              ["unterwegs 🚵", "Aussicht heute", "endlich Feierabend"][i])

    # Announce group: Broadcast, never threaded whatever its size.
    ann = s.chat("announce@g.us", "Quartier Info", members=430, announce=1)
    base = NOW - 15 * 3600
    s.msg(ann, base, "Alex Example", "Die Strassensperrung dauert bis Freitag.")
    s.msg(ann, base + DAY // 2, "Alex Example", "Sammelstelle am Samstag geschlossen.")

    # Only system rows: No visible message, so no chat_stats row and no listing.
    dead = s.chat("empty@g.us", "Leere Gruppe", members=3)
    s.msg(dead, NOW - 40 * DAY, "Alex Example", "Alex Example created this group", meta=1)
    s.msg(dead, NOW - 39 * DAY, "Alex Example", "Nina Sample joined", meta=1)

    # A chat only I have ever written in. Its row previews my own message, which
    # is the one place a 1:1 prints a name on that line ("You: ").
    notes = s.chat("41760000000@s.whatsapp.net", "Notizen an mich",
                   kind="individual")
    s.msg(notes, NOW - 6 * 3600, _ME, "Kefir, Linsen, Sellerie")
    s.msg(notes, NOW - 2 * 3600, _ME, "Velo-Service anmelden")

    # System rows mixed into a real chat: Filtered out of every count and feed.
    s.msg(team, NOW - 100 * 60, "Alex Example", "Priya Demo was added", meta=1)

    # --- triage states ------------------------------------------------------
    # Something in each of Open / Done / Snoozed, so the chips and the Snoozed
    # view are never all-empty.
    s.triage([m for (m,) in conn.execute(
        "SELECT msg_id FROM messages WHERE chat_id='book@g.us'")], archived=NOW - 3600)
    s.triage([m for (m,) in conn.execute(
        "SELECT msg_id FROM messages WHERE chat_id='gigs@g.us'")],
        snoozed=NOW + 2 * DAY)
    s.triage([m for (m,) in conn.execute(
        "SELECT msg_id FROM messages WHERE chat_id='neighbours@g.us'")],
        snoozed=NOW - 3600)                       # lapsed: Woke by itself
    conn.execute("INSERT INTO saved_messages(msg_id,saved_at) VALUES(?,?)",
                 (gig, NOW - 2 * 3600))
    conn.execute("INSERT INTO saved_messages(msg_id,saved_at) VALUES(?,?)",
                 (img, NOW - 3600))               # a saved MEDIA message
    conn.execute("INSERT INTO thread_mutes(stable_key,muted_at) VALUES(?,?)",
                 (f"dev@g.us:{muted}", NOW - DAY))

    # --- the big chat -------------------------------------------------------
    # Everything above fits on one screen. This one does not: A real big chat
    # holds 100k+ messages and threads of hundreds, so the feed's scrolling,
    # its 500-message page, the ?m= deep link into old history and the search
    # grouping (one chat matching hundreds of times) only mean anything here.
    if big:
        big_chat = s.chat("verein@g.us", "Grosser Verein", in_scope=1, members=148)
        lines = [
            "kann jemand am Samstag helfen?", "ich bin dabei", "leider nicht, bin weg",
            "Der Platz ist am Sonntag frei", "wann genau?", "ab 14:00",
            "hat jemand den Schlüssel?", "liegt im Büro", "danke!",
            "Die Wohnung im 2. Stock wird frei", "Protokoll ist verschickt",
            "wer bringt Kuchen mit?", "bis nächste Woche", "passt so",
            "anyone got the minutes from last time?", "sent them yesterday",
            "Termin verschoben auf Donnerstag", "ok noted", "super, danke dir",
        ]
        speakers = list(_PEOPLE.values())
        topics = ["Helfer für Samstag gesucht.", "Terminverschiebung auf Donnerstag.",
                  "Schlüssel und Zugang zum Büro.", "Protokoll der letzten Sitzung.",
                  "Wer bringt was zum Fest mit?", "Die Wohnung im 2. Stock wird frei."]
        # Bursty like the real thing: Most days are silent, an active day carries
        # a conversation. thread.py cuts one thread per chat-day, so day == thread.
        written, day = 0, 0
        while written < big:
            day += _rnd.randint(1, 5)          # walk backwards from today
            n = min(big - written, _rnd.randint(8, 70))
            t = s.thread(big_chat, None, _rnd.choice(topics))
            start = NOW - day * DAY + _rnd.randint(8, 20) * 3600
            for i in range(n):
                s.msg(big_chat, start + i * _rnd.randint(30, 240),
                      _rnd.choice(speakers) if i % 9 else _ME,
                      _rnd.choice(lines), thread=t)
            s.close_thread(t)
            written += n

        # One thread far bigger than the rest (prod's largest is 594), on a single
        # busy day well back in history: The deep-link target.
        busy = s.thread(big_chat, "Generalversammlung",
                        "The whole GV thread: agenda, votes and the aftermath.",
                        long="A 600-message day. Agenda fights, three votes, and a "
                             "long argument about the new membership fee.")
        day0 = NOW - 300 * DAY
        for i in range(600):
            s.msg(big_chat, day0 + i * 90, _rnd.choice(speakers) if i % 7 else _ME,
                  _rnd.choice(lines), thread=busy)
        s.close_thread(busy)

    # --- enrichment ---------------------------------------------------------
    conn.executemany("INSERT INTO corpus_languages(lang,msgs,share) VALUES(?,?,?)",
                     [("de", 3400, 0.76), ("en", 980, 0.22), ("gsw", 90, 0.02)])

    interests = [
        (1, "Flats in Lisbon",
         "Flats or rooms actually being offered or sublet in Lisbon. "
         "Not: general talk about rent or the housing market.", "user", 1),
        (2, "Frontend tooling",
         "Concrete experience with frontend build tools and frameworks. "
         "Not: job postings.", "user", 1),
        (3, "Concerts", "Gigs and concerts someone is actually going to.", "auto", 0),
        (4, "Vereinstermine", "Dates and deadlines from the Verein.", "auto", 0),
    ]
    for iid, label, desc, src, sub in interests:
        conn.execute("INSERT INTO interests(interest_id,label,description,source,"
                     "subscribed) VALUES(?,?,?,?,?)", (iid, label, desc, src, sub))
    # An interest whose term expansion came back empty: "nothing matched" for a
    # reason no rewording fixes, which the UI has to say out loud.
    conn.execute("INSERT INTO interests(interest_id,label,description,source,"
                 "subscribed,expand_failed_version) VALUES(5,'Velo',"
                 "'Anything about bikes.','user',1,1)")
    # A suggestion the reader rejected: Must stay out of the suggestions tier.
    conn.execute("INSERT INTO interests(interest_id,label,description,source,"
                 "subscribed,dismissed_at) VALUES(6,'Kaffee','Coffee talk.','auto',0,"
                 "datetime('now'))")
    for iid, terms in ((1, ["wohnung", "zimmer", "wg", "miete"]),
                       (2, ["react", "compiler", "vite", "css"]),
                       (3, ["konzert", "tickets", "gig"]),
                       (4, ["termin", "sitzung", "protokoll"])):
        conn.executemany("INSERT INTO interest_terms(interest_id,version,term) "
                         "VALUES(?,1,?)", [(iid, t) for t in terms])

    def hits(interest_id, match, verdict, reason):
        for (mid,) in conn.execute(
            "SELECT msg_id FROM messages WHERE text LIKE ? AND is_meta=0 "
            "ORDER BY ts DESC LIMIT 12", (f"%{match}%",)):
            conn.execute("INSERT OR IGNORE INTO interest_hits(interest_id,msg_id,"
                         "version,verdict,reason) VALUES(?,?,1,?,?)",
                         (interest_id, mid, verdict, reason))

    hits(1, "Wohnung", 1, "A flat being offered")
    hits(1, "WG-Zimmer", 1, "A room in a shared flat")
    hits(1, "Miete", 0, "General talk about rent, not an offer")
    hits(2, "Compiler", 1, "Experience running the React Compiler")
    hits(2, "color-mix", 1, "Whether a CSS feature is safe to ship")
    hits(3, "Kraftwerk", 1, "A concert someone is going to")
    hits(4, "Protokoll", 1, "Verein business")
    # The reader disagreeing with the judge, which is what `ut interests-score` reads.
    for (mid,) in conn.execute("SELECT msg_id FROM interest_hits WHERE interest_id=1 "
                               "AND verdict=1 LIMIT 2"):
        conn.execute("INSERT INTO interest_feedback(interest_id,msg_id,label,reason,"
                     "at_version) VALUES(1,?,0,'not actually an offer',1)", (mid,))

    # Thread vectors: Semantic search needs a matrix to multiply against. These
    # are pseudo-random unit vectors, so the endpoint and its rendering work but
    # the RANKING is meaningless: Real ranking needs a Gemini query embedding
    # and real thread vectors (embed_threads.py, paid).
    for (tid,) in conn.execute("SELECT thread_id FROM threads").fetchall():
        v = np.random.default_rng(_FIXTURE_SEED + tid).normal(size=768).astype(np.float32)
        v /= np.linalg.norm(v)
        conn.execute("INSERT INTO thread_embeddings(thread_id,model,dim,vector) "
                     "VALUES(?,?,768,?)", (tid, "fixture-random", v.tobytes()))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(HERE / "fixture.db"))
    ap.add_argument("--big", type=int, default=5000,
                    help="messages in the large chat (0 to skip)")
    args = ap.parse_args()

    out = Path(args.out).resolve()
    media = out.parent / f"{out.stem}-media"
    for p in (out, Path(f"{out}-wal"), Path(f"{out}-shm")):
        p.unlink(missing_ok=True)
    if media.exists():
        for f in media.iterdir():
            f.unlink()
    media.mkdir(exist_ok=True)

    conn = sqlite3.connect(out)
    conn.executescript((HERE / "db" / "schema.sql").read_text())
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        build(conn, media, args.big)
    # chat_stats is derived and the triggers only mark chats dirty, so the
    # fixture needs the same rebuild the server does at startup.
    import chat_stats
    chat_stats.rebuild(conn)
    conn.commit()

    n = dict(conn.execute(
        "SELECT 'chats', COUNT(*) FROM chats UNION ALL "
        "SELECT 'messages', COUNT(*) FROM messages UNION ALL "
        "SELECT 'threads', COUNT(*) FROM threads UNION ALL "
        "SELECT 'media', COUNT(*) FROM media_cache").fetchall())
    conn.close()
    print(f"{out}  " + "  ".join(f"{k}={v}" for k, v in n.items()))
    print(f"media  {media}")
    print(f"\nUNTHREAD_DB={out} UNTHREAD_MEDIA_CACHE={media} \\\n"
          f"    UNTHREAD_REQUIRE_AUTH=0 uv run uvicorn server:app --port 8770")


if __name__ == "__main__":
    main()
