#!/usr/bin/env python3
"""Build the small sample inputs in tests/fixtures (run again after changing it; output is deterministic).

  plain-backup/      a phone backup (Manifest.db layout) with Messages, Notes, Contacts, Call history,
                     photos, voicemail, voice memos and Safari history
  encrypted-backup/  the same backup encrypted with the password  test-pass-1  (low PBKDF2 counts)
  mac/chat.db + mac/Attachments/   a Mac Messages database
  mac-notes/NoteStore.sqlite + Accounts/   a Mac Notes database with an image attachment
  icloud-download/   a data download from the privacy site: photo parts, notes, contacts

Note bodies and tables reuse real Notes protobuf blobs from tests/fixtures/real (MIT, apple_cloud_notes_parser).
Locked note password: notes-pass
"""
import datetime as dt
import gzip
import hashlib
import io
import os
import plistlib
import random
import shutil
import sqlite3
import struct
import sys
import zipfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
sys.path.insert(0, os.path.join(HERE, "..", "skills", "phone-backup-exporter", "scripts"))
import aeskit  # noqa: E402
import notecrypto  # noqa: E402

RNG = random.Random(20261218)
EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)
FIXED_MTIME = 1766000000


def rbytes(n):
    return bytes(RNG.getrandbits(8) for _ in range(n))


def apple_s(y, mo, d, h=12, mi=0):
    return (dt.datetime(y, mo, d, h, mi, tzinfo=dt.timezone.utc) - EPOCH).total_seconds()


def apple_ns(*a):
    return int(apple_s(*a) * 1e9)


# ---------- tiny file makers ----------

def png(w=4, h=3, color=(200, 60, 40)):
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def jpeg_like(tag):
    # minimal JFIF-looking bytes; content isn't decoded by the scripts
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + tag.encode() * 20 + b"\xff\xd9"


def typedstream(text):
    t = text.encode("utf-8")
    ln = bytes([len(t)]) if len(t) < 0x80 else (b"\x81" + struct.pack("<H", len(t)))
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92"
            b"\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + ln + t + b"\x86\x84\x02iI\x01" + bytes([min(len(text), 127)]) +
            b"\x92\x84\x84\x84\x0cNSDictionary\x00\x94\x84\x01i\x01\x92\x84\x96\x96\x1d__kIMMessagePartAttributeName\x86\x92\x84\x84\x84\x08NSNumber\x00\x84\x84\x07NSValue\x00\x94\x84\x01*\x84\x99\x99\x00\x86\x86\x86")


# ---------- protobuf encoder for note bodies ----------

def _v(n):
    out = bytearray()
    n &= (1 << 64) - 1
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def f_int(f, v):
    return _v(f << 3) + _v(v)


def f_bytes(f, b):
    if isinstance(b, str):
        b = b.encode("utf-8")
    return _v((f << 3) | 2) + _v(len(b)) + b


def note_blob(paragraphs):
    """paragraphs: list of (text, style, extra) where extra may hold checked, weight, link, attachment(uti, id), indent."""
    text = ""
    runs = b""
    for t, style, ex in paragraphs:
        pieces = ex.get("pieces") or [(t, {})]
        for i, (pt, pex) in enumerate(pieces):
            last = i == len(pieces) - 1
            s = pt + ("\n" if last else "")
            n16 = len(s.encode("utf-16-le")) // 2
            ps = b""
            if style is not None:
                ps += f_int(1, style)
            if ex.get("indent"):
                ps += f_int(4, ex["indent"])
            if ex.get("checked") is not None:
                ps += f_bytes(5, f_bytes(1, rbytes(16)) + f_int(2, 1 if ex["checked"] else 0))
            run = f_int(1, n16)
            if ps:
                run += f_bytes(2, ps)
            if pex.get("weight"):
                run += f_int(5, pex["weight"])
            if pex.get("link"):
                run += f_bytes(9, pex["link"])
            if pex.get("attachment"):
                uti, ident = pex["attachment"]
                run += f_bytes(12, f_bytes(1, ident) + f_bytes(2, uti))
            runs += f_bytes(5, run)
            text += s
    note = f_bytes(2, text) + runs
    doc = f_int(2, 0) + f_bytes(3, note)
    return gzip.compress(f_bytes(2, doc), mtime=0)


# ---------- databases ----------

def make_sms_db(path, mac=False):
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, id TEXT NOT NULL, country TEXT, service TEXT NOT NULL, uncanonicalized_id TEXT, person_centric_id TEXT);
    CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER, state INTEGER, account_id TEXT, properties BLOB, chat_identifier TEXT, service_name TEXT, room_name TEXT, account_login TEXT, is_archived INTEGER DEFAULT 0, last_addressed_handle TEXT, display_name TEXT, group_id TEXT, is_filtered INTEGER DEFAULT 0, successful_query INTEGER);
    CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT, replace INTEGER DEFAULT 0, service_center TEXT, handle_id INTEGER DEFAULT 0, subject TEXT, country TEXT, attributedBody BLOB, version INTEGER DEFAULT 0, type INTEGER DEFAULT 0, service TEXT, account TEXT, account_guid TEXT, error INTEGER DEFAULT 0, date INTEGER, date_read INTEGER, date_delivered INTEGER, is_delivered INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 0, is_emote INTEGER DEFAULT 0, is_from_me INTEGER DEFAULT 0, is_empty INTEGER DEFAULT 0, is_delayed INTEGER DEFAULT 0, is_auto_reply INTEGER DEFAULT 0, is_prepared INTEGER DEFAULT 0, is_read INTEGER DEFAULT 0, is_system_message INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, has_dd_results INTEGER DEFAULT 0, is_service_message INTEGER DEFAULT 0, is_forward INTEGER DEFAULT 0, was_downgraded INTEGER DEFAULT 0, is_archive INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0, cache_roomnames TEXT, was_data_detected INTEGER DEFAULT 0, was_deduplicated INTEGER DEFAULT 0, is_audio_message INTEGER DEFAULT 0, is_played INTEGER DEFAULT 0, date_played INTEGER, item_type INTEGER DEFAULT 0, other_handle INTEGER DEFAULT 0, group_title TEXT, group_action_type INTEGER DEFAULT 0, share_status INTEGER DEFAULT 0, share_direction INTEGER DEFAULT 0, is_expirable INTEGER DEFAULT 0, expire_state INTEGER DEFAULT 0, message_action_type INTEGER DEFAULT 0, message_source INTEGER DEFAULT 0, associated_message_guid TEXT DEFAULT NULL, associated_message_type INTEGER DEFAULT 0, balloon_bundle_id TEXT DEFAULT NULL, payload_data BLOB, expressive_send_style_id TEXT DEFAULT NULL, associated_message_range_location INTEGER DEFAULT 0, associated_message_range_length INTEGER DEFAULT 0, time_expressive_send_played INTEGER DEFAULT 0, message_summary_info BLOB DEFAULT NULL, reply_to_guid TEXT DEFAULT NULL, thread_originator_guid TEXT DEFAULT NULL, thread_originator_part TEXT DEFAULT NULL, date_retracted INTEGER DEFAULT 0, date_edited INTEGER DEFAULT 0, part_count INTEGER DEFAULT 0, associated_message_emoji TEXT DEFAULT NULL);
    CREATE TABLE chat_handle_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, handle_id INTEGER REFERENCES handle (ROWID) ON DELETE CASCADE, UNIQUE(chat_id, handle_id));
    CREATE TABLE chat_message_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, message_date INTEGER DEFAULT 0, PRIMARY KEY (chat_id, message_id));
    CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, created_date INTEGER DEFAULT 0, start_date INTEGER DEFAULT 0, filename TEXT, uti TEXT, mime_type TEXT, transfer_state INTEGER DEFAULT 0, is_outgoing INTEGER DEFAULT 0, user_info BLOB, transfer_name TEXT, total_bytes INTEGER DEFAULT 0, is_sticker INTEGER DEFAULT 0, sticker_user_info BLOB, attribution_info BLOB, hide_attachment INTEGER DEFAULT 0);
    CREATE TABLE message_attachment_join (message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, attachment_id INTEGER REFERENCES attachment (ROWID) ON DELETE CASCADE, UNIQUE(message_id, attachment_id));
    """)
    handles = [(1, "+15555550101", "iMessage"), (2, "+15555550102", "iMessage"), (3, "jamie@example.com", "iMessage"), (4, "+15555550199", "SMS")]
    c.executemany("insert into handle (ROWID, id, country, service) values (?, ?, 'us', ?)", handles)
    chats = [(1, "iMessage;-;+15555550101", 45, "+15555550101", "iMessage", ""),
             (2, "iMessage;+;chat100200300", 43, "chat100200300", "iMessage", "Hiking Crew"),
             (3, "SMS;-;+15555550199", 45, "+15555550199", "SMS", "")]
    c.executemany("insert into chat (ROWID, guid, style, chat_identifier, service_name, display_name) values (?, ?, ?, ?, ?, ?)", chats)
    c.executemany("insert into chat_handle_join values (?, ?)", [(1, 1), (2, 1), (2, 2), (2, 3), (3, 4)])
    att_root = "~/Library/Messages/Attachments" if mac else "~/Library/SMS/Attachments"
    msgs = []

    def m(rowid, chat, text, handle, frm, when, **kw):
        d = dict(ROWID=rowid, guid="MSG-%04d" % rowid, text=text, handle_id=handle, is_from_me=frm, date=when,
                 service=kw.pop("service", "iMessage"))
        d.update(kw)
        msgs.append((chat, d))

    ns = apple_ns
    m(1, 1, "Hey! Are we still on for Saturday?", 1, 0, ns(2024, 3, 1, 17, 2))
    m(2, 1, "Yes, 9am at the trailhead", 0, 1, ns(2024, 3, 1, 17, 5))
    m(3, 1, None, 1, 0, ns(2024, 3, 1, 17, 6), attributedBody=typedstream("Perfect, I\u2019ll bring the map \U0001F5FA\ufe0f"))
    m(4, 1, "\ufffc", 0, 1, ns(2024, 3, 2, 8, 0), cache_has_attachments=1)
    m(5, 1, None, 1, 0, ns(2024, 3, 2, 8, 1), associated_message_guid="p:0/MSG-0004", associated_message_type=2000)
    m(6, 1, "Running 10 min late", 0, 1, ns(2024, 3, 2, 8, 50), date_edited=ns(2024, 3, 2, 8, 51))
    m(7, 1, None, 1, 0, ns(2024, 3, 2, 8, 52), associated_message_guid="p:0/MSG-0006", associated_message_type=2001)
    m(8, 1, None, 1, 0, ns(2024, 3, 2, 8, 53), associated_message_guid="p:0/MSG-0006", associated_message_type=3001)
    m(9, 1, "\ufffc", 1, 0, ns(2024, 3, 2, 9, 30), is_audio_message=1, cache_has_attachments=1)
    m(10, 2, None, 0, 1, ns(2024, 4, 10, 19, 0), item_type=2, group_title="Hiking Crew")
    m(11, 2, "Who's in for the lake loop on the 20th?", 0, 1, ns(2024, 4, 10, 19, 1))
    m(12, 2, "Me! Here's the route https://example.com/lake-loop", 2, 0, ns(2024, 4, 10, 19, 4))
    m(13, 2, "Count me in", 3, 0, ns(2024, 4, 10, 19, 6), expressive_send_style_id="com.apple.MobileSMS.expressivesend.impact")
    m(14, 2, None, 1, 0, ns(2024, 4, 10, 19, 7), associated_message_guid="p:0/MSG-0011", associated_message_type=2003)
    m(15, 2, "\ufffc", 3, 0, ns(2024, 4, 20, 15, 0), cache_has_attachments=1)
    m(16, 2, None, 0, 1, ns(2024, 4, 21, 9, 0), item_type=1, group_action_type=0, other_handle=3)
    m(17, 3, "Your code is 482910. Don't share it.", 4, 0, ns(2023, 11, 5, 6, 30), service="SMS")
    m(18, 3, "Thanks", 0, 1, ns(2023, 11, 5, 6, 31), service="SMS")
    for chat, d in msgs:
        cols = list(d)
        c.execute("insert into message (%s) values (%s)" % (", ".join(cols), ", ".join("?" * len(cols))), [d[k] for k in cols])
        c.execute("insert into chat_message_join values (?, ?, ?)", (chat, d["ROWID"], d["date"]))
    atts = [(1, 4, "%s/a1/01/ATT-1/IMG_4821.jpg" % att_root, "image/jpeg", "IMG_4821.jpg", 400),
            (2, 9, "%s/a2/02/ATT-2/Audio Message.caf" % att_root, "audio/x-caf", "Audio Message.caf", 300),
            (3, 15, "%s/a3/03/ATT-3/summit.png" % att_root, "image/png", "summit.png", 120),
            (4, 15, "%s/a4/04/ATT-4/IMG_5000.HEIC" % att_root, "image/heic", "IMG_5000.HEIC", 99999)]  # not on disk
    for rid, mid, fn, mime, tn, size in atts:
        c.execute("insert into attachment (ROWID, guid, filename, mime_type, transfer_name, total_bytes) values (?, ?, ?, ?, ?, ?)",
                  (rid, "ATT-%d" % rid, fn, mime, tn, size))
        c.execute("insert into message_attachment_join values (?, ?)", (mid, rid))
    c.commit()
    c.close()
    files = {fn: data for fn, data in [(atts[0][2], jpeg_like("trailhead")), (atts[1][2], b"caff" + b"\0" * 200), (atts[2][2], png())]}
    return files


def make_addressbook(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE ABPerson (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, First TEXT, Last TEXT, Middle TEXT, Prefix TEXT, Suffix TEXT, Nickname TEXT, Organization TEXT, Department TEXT, Note TEXT, Birthday TEXT, JobTitle TEXT);
    CREATE TABLE ABMultiValue (UID INTEGER PRIMARY KEY, record_id INTEGER, property INTEGER, identifier INTEGER, label INTEGER, value TEXT, guid TEXT);
    CREATE TABLE ABMultiValueLabel (value TEXT, UNIQUE(value));
    CREATE TABLE ABMultiValueEntryKey (value TEXT, UNIQUE(value));
    CREATE TABLE ABMultiValueEntry (parent_id INTEGER, key INTEGER, value TEXT, UNIQUE(parent_id, key));
    """)
    c.executemany("insert into ABMultiValueLabel (rowid, value) values (?, ?)", [(1, "_$!<Mobile>!$_"), (2, "_$!<Home>!$_"), (3, "_$!<Work>!$_")])
    c.executemany("insert into ABMultiValueEntryKey (rowid, value) values (?, ?)", [(1, "Street"), (2, "City"), (3, "State"), (4, "ZIP"), (5, "Country")])
    c.executemany("insert into ABPerson (ROWID, First, Last, Organization, Note, Birthday, JobTitle) values (?, ?, ?, ?, ?, ?, ?)",
                  [(1, "Alex", "Rivera", None, "Climbing partner", str(apple_s(1990, 7, 14, 12)), None),
                   (2, "Sam", "Lee", "Trail Co", None, None, "Guide"),
                   (3, "Jamie", "Ortiz", None, None, None, None),
                   (4, None, None, "Pizza Place", None, None, None)])
    c.executemany("insert into ABMultiValue (UID, record_id, property, label, value) values (?, ?, ?, ?, ?)",
                  [(1, 1, 3, 1, "+1 (555) 555-0101"), (2, 1, 4, 2, "alex@example.com"), (3, 2, 3, 1, "555-555-0102"),
                   (4, 3, 4, 2, "jamie@example.com"), (5, 4, 3, 3, "+1 555 555 0150"), (6, 1, 5, 2, None)])
    c.executemany("insert into ABMultiValueEntry values (6, ?, ?)", [(1, "12 Pine St"), (2, "Boulder"), (3, "CO"), (4, "80302"), (5, "United States")])
    c.commit()
    c.close()


def make_notes_db(path, account_ident="ACCT-1111"):
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE ZICCLOUDSYNCINGOBJECT (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZIDENTIFIER VARCHAR, ZNAME VARCHAR, ZACCOUNTTYPE INTEGER,
      ZTITLE1 VARCHAR, ZTITLE2 VARCHAR, ZFOLDER INTEGER, ZOWNER INTEGER, ZPARENT INTEGER, ZFOLDERTYPE INTEGER, ZNOTEDATA INTEGER,
      ZCREATIONDATE1 TIMESTAMP, ZCREATIONDATE3 TIMESTAMP, ZMODIFICATIONDATE1 TIMESTAMP, ZISPASSWORDPROTECTED INTEGER, ZMARKEDFORDELETION INTEGER,
      ZISPINNED INTEGER, ZTYPEUTI VARCHAR, ZMEDIA INTEGER, ZFILENAME VARCHAR, ZMERGEABLEDATA1 BLOB, ZALTTEXT VARCHAR, ZURLSTRING VARCHAR,
      ZTITLE VARCHAR, ZNOTE INTEGER, ZCRYPTOSALT BLOB, ZCRYPTOITERATIONCOUNT INTEGER, ZCRYPTOWRAPPEDKEY BLOB, ZPASSWORDHINT VARCHAR);
    CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB, ZCRYPTOINITIALIZATIONVECTOR BLOB, ZCRYPTOTAG BLOB);
    """)
    real = os.path.join(FIX, "real")

    def rb(n):
        with open(os.path.join(real, n), "rb") as f:
            return f.read()
    ins = "insert into ZICCLOUDSYNCINGOBJECT (%s) values (%s)"

    def obj(**kw):
        c.execute(ins % (", ".join(kw), ", ".join("?" * len(kw))), list(kw.values()))
    obj(Z_PK=1, ZIDENTIFIER=account_ident, ZNAME="iCloud", ZACCOUNTTYPE=1)
    obj(Z_PK=2, ZTITLE2="Notes", ZOWNER=1, ZFOLDERTYPE=0, ZIDENTIFIER="F-NOTES")
    obj(Z_PK=3, ZTITLE2="Trips", ZOWNER=1, ZFOLDERTYPE=0, ZIDENTIFIER="F-TRIPS")
    obj(Z_PK=4, ZTITLE2="Colorado", ZOWNER=1, ZPARENT=3, ZFOLDERTYPE=0, ZIDENTIFIER="F-CO")
    obj(Z_PK=5, ZTITLE2="Recently Deleted", ZOWNER=1, ZFOLDERTYPE=1, ZIDENTIFIER="F-TRASH")
    notes = []
    packing = note_blob([
        ("Packing list", 0, {}), ("", None, {}),
        ("Tent", 103, {"checked": True}), ("Stove and fuel", 103, {"checked": False}), ("Water filter", 103, {"checked": True}),
        ("", None, {}),
        ("Trail map", None, {"pieces": [("See the ", {}), ("trail page", {"link": "https://example.com/trail"}), (" before going.", {})]}),
        ("Photo", None, {"pieces": [("\ufffc", {"attachment": ("public.png", "ATT-IMG")})]}),
        ("Gear table", None, {"pieces": [("\ufffc", {"attachment": ("com.apple.notes.table", "ATT-TABLE")})]}),
        ("Tag", None, {"pieces": [("Tagged ", {}), ("\ufffc", {"attachment": ("com.apple.notes.inlinetextattachment.hashtag", "ATT-TAG")})]}),
        ("Missing scan", None, {"pieces": [("\ufffc", {"attachment": ("com.apple.notes.gallery", "ATT-SCAN")})]}),
    ])
    notes.append((10, "Packing list", 4, packing, apple_s(2024, 5, 1), apple_s(2024, 5, 3), 0, 1))
    notes.append((11, "Graphic designer", 2, rb("emoji_formatting_2_gzipped.bin"), apple_s(2023, 2, 1), apple_s(2023, 2, 2), 0, 0))
    notes.append((12, "Link test", 2, rb("url_gzipped.bin"), apple_s(2023, 3, 1), apple_s(2023, 3, 4), 0, 0))
    notes.append((13, "Indents in lists", 2, rb("list_indents_gzipped.bin"), apple_s(2023, 4, 1), apple_s(2023, 4, 1), 0, 0))
    notes.append((14, "Things that mess HTML up", 2, rb("html_gzipped.bin"), apple_s(2023, 5, 1), apple_s(2023, 5, 1), 0, 0))
    notes.append((15, "Old grocery list", 5, note_blob([("Old grocery list", 0, {}), ("Milk", 100, {})]), apple_s(2022, 1, 1), apple_s(2022, 1, 2), 0, 0))
    # locked note
    secret = note_blob([("Locker combo", 0, {}), ("12-34-56", None, {})])
    salt = rbytes(16)
    iters = 1000
    kek = hashlib.pbkdf2_hmac("sha256", b"notes-pass", salt, iters, 16)
    nkey = rbytes(16)
    iv = rbytes(16)
    ct, tag = notecrypto.gcm_encrypt(nkey, iv, secret)
    notes.append((16, "Locked", 2, None, apple_s(2024, 6, 1), apple_s(2024, 6, 2), 1, 0))
    for pk, title, folder, data, cre, mod, locked, pinned in notes:
        obj(Z_PK=pk, ZTITLE1=title, ZFOLDER=folder, ZNOTEDATA=pk + 100, ZCREATIONDATE3=cre, ZMODIFICATIONDATE1=mod, ZISPASSWORDPROTECTED=locked,
            ZISPINNED=pinned, ZIDENTIFIER="NOTE-%d" % pk,
            **({"ZCRYPTOSALT": salt, "ZCRYPTOITERATIONCOUNT": iters, "ZCRYPTOWRAPPEDKEY": aeskit.aes_wrap(kek, nkey), "ZPASSWORDHINT": "gym"} if locked else {}))
        if locked:
            c.execute("insert into ZICNOTEDATA values (?, ?, ?, ?, ?)", (pk + 100, pk, ct, iv, tag))
        else:
            c.execute("insert into ZICNOTEDATA values (?, ?, ?, NULL, NULL)", (pk + 100, pk, data))
    # attachments
    obj(Z_PK=30, ZIDENTIFIER="ATT-IMG", ZTYPEUTI="public.png", ZMEDIA=31, ZNOTE=10)
    obj(Z_PK=31, ZIDENTIFIER="MEDIA-31", ZFILENAME="campsite.png")
    obj(Z_PK=32, ZIDENTIFIER="ATT-TABLE", ZTYPEUTI="com.apple.notes.table", ZMERGEABLEDATA1=rb("table_gzipped.bin"), ZNOTE=10)
    obj(Z_PK=33, ZIDENTIFIER="ATT-TAG", ZTYPEUTI="com.apple.notes.inlinetextattachment.hashtag", ZALTTEXT="#camping", ZNOTE=10)
    obj(Z_PK=34, ZIDENTIFIER="ATT-SCAN", ZTYPEUTI="com.apple.notes.gallery", ZNOTE=10, ZTITLE="Permit scan")
    c.commit()
    c.close()
    return {"Accounts/%s/Media/MEDIA-31/1_ABCD/campsite.png" % account_ident: png(6, 4, (30, 120, 200))}


def make_calls(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZADDRESS BLOB, ZNAME VARCHAR, ZDATE TIMESTAMP, ZDURATION FLOAT, ZORIGINATED INTEGER, ZANSWERED INTEGER, ZCALLTYPE INTEGER, ZSERVICE_PROVIDER VARCHAR, ZLOCATION VARCHAR)")
    c.executemany("insert into ZCALLRECORD values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        (1, b"+15555550101", "Alex Rivera", apple_s(2024, 3, 1, 16), 125.0, 1, 1, 1, "com.apple.Telephony", "Colorado"),
        (2, b"+15555550102", None, apple_s(2024, 3, 2, 9), 0.0, 0, 0, 1, "com.apple.Telephony", None),
        (3, b"jamie@example.com", "Jamie Ortiz", apple_s(2024, 4, 1, 20), 3605.0, 0, 1, 8, "com.apple.FaceTime", None)])
    c.commit()
    c.close()


def make_voicemail(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY, remote_uid INTEGER, date INTEGER, token TEXT, sender TEXT, callback_num TEXT, duration INTEGER, expiration INTEGER, trashed_date INTEGER, flags INTEGER)")
    c.execute("insert into voicemail values (1, 1, ?, 'x', '+15555550199', '+15555550199', 14, 0, 0, 0)", (int(dt.datetime(2024, 2, 2, 10, tzinfo=dt.timezone.utc).timestamp()),))
    c.commit()
    c.close()


def make_memos(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE ZCLOUDRECORDING (Z_PK INTEGER PRIMARY KEY, ZDATE TIMESTAMP, ZDURATION FLOAT, ZPATH VARCHAR, ZENCRYPTEDTITLE VARCHAR, ZCUSTOMLABEL VARCHAR)")
    c.execute("insert into ZCLOUDRECORDING values (1, ?, 31.5, '20240315 101500-1A2B3C4D.m4a', 'Trail idea', 'Trail idea')", (apple_s(2024, 3, 15, 10, 15),))
    c.commit()
    c.close()


def make_safari(path):
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE history_items (id INTEGER PRIMARY KEY, url TEXT, visit_count INTEGER);"
                    "CREATE TABLE history_visits (id INTEGER PRIMARY KEY, history_item INTEGER, visit_time REAL, title TEXT);")
    c.execute("insert into history_items values (1, 'https://example.com/lake-loop', 2)")
    c.executemany("insert into history_visits values (?, 1, ?, 'Lake Loop')", [(1, apple_s(2024, 4, 10, 19, 3)), (2, apple_s(2024, 4, 11, 7))])
    c.commit()
    c.close()


# ---------- backups ----------

def nska(meta):
    """NSKeyedArchiver blob for an MBFile."""
    objs = ["$null"]
    top = {"$class": plistlib.UID(0)}
    objs.append(top)
    for k, v in meta.items():
        if k in ("EncryptionKey",):
            objs.append({"NS.data": v, "$class": plistlib.UID(0)})
            top[k] = plistlib.UID(len(objs) - 1)
        elif isinstance(v, str):
            objs.append(v)
            top[k] = plistlib.UID(len(objs) - 1)
        else:
            top[k] = v
    objs.append({"$classname": "MBFile", "$classes": ["MBFile", "NSObject"]})
    cls = plistlib.UID(len(objs) - 1)
    top["$class"] = cls
    for o in objs:
        if isinstance(o, dict) and "NS.data" in o:
            o["$class"] = cls
    return plistlib.dumps({"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": plistlib.UID(1)}, "$objects": objs}, fmt=plistlib.FMT_BINARY)


def build_backup(dest, files, encrypted_password=None):
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)
    class_keys = {c: rbytes(32) for c in (1, 2, 3, 4)}
    man = sqlite3.connect(":memory:")
    man.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    man.execute("CREATE TABLE Properties (key TEXT PRIMARY KEY, value BLOB)")
    dirs = set()
    for (domain, rel), data in sorted(files.items()):
        parts = rel.split("/")
        for i in range(len(parts)):
            dirs.add((domain, "/".join(parts[:i])))
        fid = hashlib.sha1(("%s-%s" % (domain, rel)).encode()).hexdigest()
        meta = {"RelativePath": rel, "Size": len(data) if data is not None else 0, "LastModified": FIXED_MTIME - len(rel) * 1000,
                "Birth": FIXED_MTIME - 99999, "Mode": 33188, "ProtectionClass": 3, "Flags": 0, "UserID": 501, "GroupID": 501, "InodeNumber": 1}
        blob_data = data
        if encrypted_password and data is not None:
            fkey = rbytes(32)
            meta["EncryptionKey"] = struct.pack("<I", 3) + aeskit.aes_wrap(class_keys[3], fkey)
            pad = 16 - len(data) % 16
            blob_data = aeskit.cbc_encrypt(fkey, data + bytes([pad]) * pad)
        man.execute("insert into Files values (?, ?, ?, 1, ?)", (fid, domain, rel, nska(meta)))
        if blob_data is not None:
            os.makedirs(os.path.join(dest, fid[:2]), exist_ok=True)
            with open(os.path.join(dest, fid[:2], fid), "wb") as f:
                f.write(blob_data)
    for domain, rel in sorted(dirs):
        fid = hashlib.sha1(("%s-%s" % (domain, rel)).encode()).hexdigest()
        man.execute("insert or ignore into Files values (?, ?, ?, 2, ?)", (fid, domain, rel, nska({"RelativePath": rel, "Mode": 16877})))
    man.commit()
    tmpdb = os.path.join(dest, "Manifest.db.tmp")
    disk = sqlite3.connect(tmpdb)
    man.backup(disk)
    disk.close()
    with open(tmpdb, "rb") as f:
        dbbytes = f.read()
    os.remove(tmpdb)
    manifest = {"Version": "10.0", "IsEncrypted": bool(encrypted_password), "Date": dt.datetime(2024, 6, 30, 20, 0),
                "SystemDomainsVersion": "24.0", "WasPasscodeSet": True, "Lockdown": {"ProductVersion": "17.5.1", "DeviceName": "Test iPhone"}}
    if encrypted_password:
        salt, dpsl = rbytes(20), rbytes(20)
        it, dpic = 100, 1000
        pw = hashlib.pbkdf2_hmac("sha256", encrypted_password.encode(), dpsl, dpic, 32)
        kek = hashlib.pbkdf2_hmac("sha1", pw, salt, it, 32)

        def tlv(tag, v):
            if isinstance(v, int):
                v = struct.pack(">I", v)
            return tag.encode() + struct.pack(">I", len(v)) + v
        kb = tlv("VERS", 4) + tlv("TYPE", 1) + tlv("UUID", rbytes(16)) + tlv("HMCK", rbytes(40)) + tlv("WRAP", 0) + \
            tlv("SALT", salt) + tlv("ITER", it) + tlv("DPWT", 1) + tlv("DPIC", dpic) + tlv("DPSL", dpsl)
        for cls, k in class_keys.items():
            kb += tlv("UUID", rbytes(16)) + tlv("CLAS", cls) + tlv("WRAP", 2) + tlv("KTYP", 0) + tlv("WPKY", aeskit.aes_wrap(kek, k))
        manifest["BackupKeyBag"] = kb
        mkey = rbytes(32)
        manifest["ManifestKey"] = struct.pack("<I", 4) + aeskit.aes_wrap(class_keys[4], mkey)
        pad = 16 - len(dbbytes) % 16
        dbbytes = aeskit.cbc_encrypt(mkey, dbbytes + bytes([pad]) * pad)
    with open(os.path.join(dest, "Manifest.db"), "wb") as f:
        f.write(dbbytes)
    with open(os.path.join(dest, "Manifest.plist"), "wb") as f:
        plistlib.dump(manifest, f, fmt=plistlib.FMT_BINARY)
    info = {"Device Name": "Test iPhone", "Display Name": "Test iPhone", "Product Type": "iPhone15,2", "Product Version": "17.5.1",
            "Build Version": "21F90", "Last Backup Date": dt.datetime(2024, 6, 30, 20, 0), "Unique Identifier": "00008110TEST",
            "GUID": "TESTGUID", "Installed Applications": ["com.example.trails"], "iTunes Version": "12.13"}
    with open(os.path.join(dest, "Info.plist"), "wb") as f:
        plistlib.dump(info, f)
    with open(os.path.join(dest, "Status.plist"), "wb") as f:
        plistlib.dump({"IsFullBackup": False, "Version": "3.3", "SnapshotState": "finished", "Date": dt.datetime(2024, 6, 30, 20, 0)}, f, fmt=plistlib.FMT_BINARY)


def sqlite_bytes(maker, *args):
    import tempfile
    d = tempfile.mkdtemp()
    p = os.path.join(d, "x.db")
    extra = maker(p, *args)
    with open(p, "rb") as f:
        data = f.read()
    shutil.rmtree(d)
    return data, extra


def backup_files():
    files = {}
    sms, att = sqlite_bytes(make_sms_db)
    files[("HomeDomain", "Library/SMS/sms.db")] = sms
    for fn, data in att.items():
        files[("MediaDomain", fn[2:])] = data
    ab, _ = sqlite_bytes(make_addressbook)
    files[("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb")] = ab
    ns, media = sqlite_bytes(make_notes_db)
    files[("AppDomainGroup-group.com.apple.notes", "NoteStore.sqlite")] = ns
    for rel, data in media.items():
        files[("AppDomainGroup-group.com.apple.notes", rel)] = data
    calls, _ = sqlite_bytes(make_calls)
    files[("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")] = calls
    vm, _ = sqlite_bytes(make_voicemail)
    files[("HomeDomain", "Library/Voicemail/voicemail.db")] = vm
    files[("HomeDomain", "Library/Voicemail/1.amr")] = b"#!AMR\n" + b"\0" * 64
    memo, _ = sqlite_bytes(make_memos)
    files[("MediaDomain", "Media/Recordings/CloudRecordings.db")] = memo
    files[("MediaDomain", "Media/Recordings/20240315 101500-1A2B3C4D.m4a")] = b"\0\0\0\x20ftypM4A " + b"\0" * 64
    saf, _ = sqlite_bytes(make_safari)
    files[("HomeDomain", "Library/Safari/History.db")] = saf
    files[("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.JPG")] = jpeg_like("first")
    files[("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0002.MOV")] = b"\0\0\0\x14ftypqt  " + b"\0" * 40
    files[("CameraRollDomain", "Media/PhotoData/Thumbnails/V2/DCIM/100APPLE/IMG_0001.JPG/5005.JPG")] = jpeg_like("thumb")
    files[("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0003.HEIC")] = None  # listed, data missing
    files[("AppDomain-com.example.trails", "Documents/routes.gpx")] = b"<?xml version='1.0'?><gpx version='1.1'></gpx>"
    return files


def make_icloud(dest):
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)

    def z(name, entries):
        with zipfile.ZipFile(os.path.join(dest, name), "w", zipfile.ZIP_DEFLATED) as zf:
            for n, data in entries:
                zi = zipfile.ZipInfo(n, date_time=(2024, 7, 1, 0, 0, 0))
                zf.writestr(zi, data)
    details1 = ("imgName,fileChecksum,favorite,hidden,deleted,originalCreationDate,viewCount,importDate\n"
                'IMG_0101.JPG,AbC1,yes,no,no,"Saturday December 12,2020 8:11 AM GMT",3,"Saturday December 12,2020 8:11 AM GMT"\n'
                'IMG_0102.HEIC,AbC2,no,no,no,"Monday May 3,2021 6:45 PM GMT",0,"Monday May 3,2021 6:45 PM GMT"\n'
                'IMG_0103.PNG,AbC3,no,no,yes,"Tuesday June 1,2021 9:00 AM GMT",0,"Tuesday June 1,2021 9:00 AM GMT"\n')
    details2 = ("imgName,fileChecksum,favorite,hidden,deleted,originalCreationDate,viewCount,importDate\n"
                'IMG_0201.MOV,AbD1,no,no,no,"Sunday July 4,2021 9:30 PM GMT",1,"Sunday July 4,2021 9:30 PM GMT"\n')
    z("iCloud Photos Part 1 of 2.zip", [("iCloud Photos Part 1 of 2/Photos/IMG_0101.JPG", jpeg_like("p1")),
                                        ("iCloud Photos Part 1 of 2/Photos/IMG_0102.HEIC", b"\0\0\0\x18ftypheic" + b"\0" * 30),
                                        ("iCloud Photos Part 1 of 2/Photos/IMG_0103.PNG", png()),
                                        ("iCloud Photos Part 1 of 2/Photos/Photo Details.csv", details1),
                                        ("iCloud Photos Part 1 of 2/Albums/Summer Trip.csv", "Images\nIMG_0101.JPG\nIMG_0201.MOV\n")])
    z("iCloud Photos Part 2 of 2.zip", [("iCloud Photos Part 2 of 2/Photos/IMG_0201.MOV", b"\0\0\0\x14ftypqt  " + b"\0" * 20),
                                        ("iCloud Photos Part 2 of 2/Photos/IMG_0202.JPG", jpeg_like("nodate")),
                                        ("iCloud Photos Part 2 of 2/Photos/Photo Details.csv", details2)])
    z("iCloud Notes.zip", [("iCloud Notes/Notes/Packing list/Packing list.txt", "Packing list\nTent\nStove\n"),
                           ("iCloud Notes/Notes/Recipes/Pancakes/Pancakes.txt", "Pancakes\n2 eggs\n")])
    z("iCloud Contacts.zip", [("iCloud Contacts/Contacts/Alex Rivera.vcf", "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Alex Rivera\r\nTEL:+15555550101\r\nEND:VCARD\r\n")])


def main():
    os.makedirs(FIX, exist_ok=True)
    files = backup_files()
    RNG.seed(1)
    build_backup(os.path.join(FIX, "plain-backup"), files)
    RNG.seed(2)
    build_backup(os.path.join(FIX, "encrypted-backup"), files, encrypted_password="test-pass-1")
    mac = os.path.join(FIX, "mac")
    if os.path.exists(mac):
        shutil.rmtree(mac)
    os.makedirs(mac)
    RNG.seed(3)
    att = make_sms_db(os.path.join(mac, "chat.db"), mac=True)
    for fn, data in att.items():
        p = os.path.join(mac, fn.replace("~/Library/Messages/", ""))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    with open(os.path.join(mac, "contacts.vcf"), "w") as f:
        f.write("BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Alex Rivera\r\nTEL;TYPE=CELL:+1 555-555-0101\r\nEND:VCARD\r\n"
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Jamie Ortiz\r\nEMAIL:jamie@example.com\r\nEND:VCARD\r\n")
    mn = os.path.join(FIX, "mac-notes")
    if os.path.exists(mn):
        shutil.rmtree(mn)
    os.makedirs(mn)
    RNG.seed(4)
    media = make_notes_db(os.path.join(mn, "NoteStore.sqlite"), "LOCAL-ACCT")
    for rel, data in media.items():
        p = os.path.join(mn, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    make_icloud(os.path.join(FIX, "icloud-download"))
    print("fixtures written to", FIX)


if __name__ == "__main__":
    main()
