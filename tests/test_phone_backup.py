"""Tests for phone-backup-exporter. Run: python3 -m unittest discover -s tests"""
import contextlib
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
REAL = os.path.join(FIX, "real")
SCRIPTS = os.path.join(HERE, "..", "skills", "phone-backup-exporter", "scripts")
sys.path.insert(0, SCRIPTS)

import aeskit  # noqa: E402
import backupkit  # noqa: E402
import icloud  # noqa: E402
import messagekit  # noqa: E402
import notecrypto  # noqa: E402
import notekit  # noqa: E402

PLAIN = os.path.join(FIX, "plain-backup")
ENC = os.path.join(FIX, "encrypted-backup")


def run(script, *args, env=None, ok=True):
    e = dict(os.environ)
    e.pop("BACKUP_PASSWORD", None)
    e.pop("NOTES_PASSWORD", None)
    e.update(env or {})
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)] + list(args), capture_output=True, text=True, env=e)
    if ok and p.returncode != 0:
        raise AssertionError("%s failed (%d): %s" % (script, p.returncode, p.stderr))
    return p


def rjson(script, *args, env=None):
    return json.loads(run(script, *args, "--json", env=env).stdout)


def real(name):
    with open(os.path.join(REAL, name), "rb") as f:
        return f.read()


class TestCrypto(unittest.TestCase):
    def test_fips197_aes256(self):
        k = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
        p = bytes.fromhex("00112233445566778899aabbccddeeff")
        c = aeskit._AES(k)
        self.assertEqual(c.encrypt_block(p).hex(), "8ea2b7ca516745bfeafc49904b496089")
        self.assertEqual(c.decrypt_block(c.encrypt_block(p)), p)

    def test_rfc3394_vector(self):
        kek = bytes.fromhex("000102030405060708090A0B0C0D0E0F101112131415161718191A1B1C1D1E1F")
        key = bytes.fromhex("00112233445566778899AABBCCDDEEFF000102030405060708090A0B0C0D0E0F")
        w = aeskit.aes_wrap(kek, key)
        self.assertEqual(w.hex().upper(), "28C9F404C4B810F4CBCCB35CFB87F8263F5786E2D80ED326CBC7F0E71A99F43BFB988B9B7A02DD21")
        self.assertEqual(aeskit.aes_unwrap(kek, w), key)
        with self.assertRaises(aeskit.WrongKey):
            aeskit.aes_unwrap(bytes(32), w)

    def test_pure_python_cbc_matches_engine(self):
        k = bytes(range(32))
        data = bytes(range(256)) * 20
        ct = aeskit.cbc_encrypt(k, data)
        self.assertEqual(aeskit._py_cbc_decrypt(k, ct), data)
        self.assertEqual(aeskit.cbc_decrypt(k, ct), data)

    def test_gcm_nist_vector(self):
        # NIST GCM test case 3 (AES-128, 96-bit IV)
        key = bytes.fromhex("feffe9928665731c6d6a8f9467308308")
        iv = bytes.fromhex("cafebabefacedbaddecaf888")
        pt = bytes.fromhex("d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a721c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b391aafd255")
        ct, tag = notecrypto.gcm_encrypt(key, iv, pt)
        self.assertEqual(tag.hex(), "4d5c2af327cd64a62cf35abd2ba6fab4")
        self.assertEqual(notecrypto.gcm_decrypt(key, iv, ct, tag), pt)


class TestBackup(unittest.TestCase):
    def test_plain_backup_lists_files(self):
        b = backupkit.Backup(PLAIN)
        self.assertFalse(b.encrypted)
        self.assertEqual(b.device()["ios"], "17.5.1")
        e = b.find("HomeDomain", "Library/SMS/sms.db")
        self.assertEqual(e["id"], backupkit.file_id("HomeDomain", "Library/SMS/sms.db"))
        self.assertTrue(b.read_bytes(e).startswith(b"SQLite format 3"))

    def test_encrypted_backup_decrypts_same_bytes(self):
        p = backupkit.Backup(PLAIN)
        e = backupkit.Backup(ENC, "test-pass-1")
        self.assertTrue(e.encrypted)
        for dom, rel in [("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.JPG"), ("HomeDomain", "Library/SMS/sms.db"),
                         ("AppDomainGroup-group.com.apple.notes", "NoteStore.sqlite")]:
            self.assertEqual(e.read_bytes(e.find(dom, rel)), p.read_bytes(p.find(dom, rel)), rel)

    def test_wrong_and_missing_password(self):
        with self.assertRaisesRegex(backupkit.BackupError, "wrong backup password"):
            backupkit.Backup(ENC, "nope")
        with self.assertRaisesRegex(backupkit.BackupError, "encrypted"):
            backupkit.Backup(ENC, None)
        p = run("messages.py", ENC, ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("encrypted", p.stderr)

    def test_password_file_and_env(self):
        with tempfile.TemporaryDirectory() as d:
            pf = os.path.join(d, "pw.txt")
            with open(pf, "w") as f:
                f.write("test-pass-1\n")
            r = rjson("messages.py", ENC, "--password-file", pf)
            self.assertEqual(len(r["chats"]), 3)
        r = rjson("messages.py", ENC, "--password-env", "MYPW", env={"MYPW": "test-pass-1"})
        self.assertEqual(len(r["chats"]), 3)

    def test_zip_of_backup_and_parent_folder(self):
        with tempfile.TemporaryDirectory() as d:
            z = os.path.join(d, "backup.zip")
            with zipfile.ZipFile(z, "w") as zf:
                for dp, _dn, fns in os.walk(PLAIN):
                    for fn in fns:
                        p = os.path.join(dp, fn)
                        zf.write(p, os.path.join("00008110TEST", os.path.relpath(p, PLAIN)))
            self.assertEqual(len(rjson("messages.py", z)["chats"]), 3)
        r = rjson("info.py", FIX)  # folder holding two backups -> list them
        self.assertEqual(r["mode"], "found")
        self.assertEqual(len(r["backups"]), 2)

    def test_info_counts(self):
        r = rjson("info.py", PLAIN)
        c = r["counts"]
        self.assertEqual((c["messages"], c["conversations"], c["notes"], c["locked_notes"], c["contacts"], c["calls"]), (14, 3, 6, 1, 4, 3))
        self.assertEqual(c["files_missing"], 1)
        r = rjson("info.py", ENC)
        self.assertTrue(r["locked"])

    def test_nskeyedarchiver_meta(self):
        b = backupkit.Backup(ENC, "test-pass-1")
        m = b.meta(b.find("HomeDomain", "Library/SMS/sms.db"))
        self.assertIn("EncryptionKey", m)
        self.assertEqual(m["ProtectionClass"], 3)


class TestMessages(unittest.TestCase):
    def test_typedstream(self):
        import make_fixtures
        self.assertEqual(messagekit.text_from_typedstream(make_fixtures.typedstream("Hi \U0001F44B there")), "Hi \U0001F44B there")
        long = "x" * 300
        self.assertEqual(messagekit.text_from_typedstream(make_fixtures.typedstream(long)), long)
        self.assertIsNone(messagekit.text_from_typedstream(b""))

    def test_reactions_edits_attributed_body(self):
        b = backupkit.Backup(PLAIN)
        st = messagekit.Store(b.materialize(b.find("HomeDomain", "Library/SMS/sms.db")),
                              messagekit.load_contacts(b.materialize(b.find("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb"))))
        ms = {m["guid"]: m for m in st.messages()}
        self.assertEqual(len(ms), 14)  # 4 reaction rows folded in
        self.assertIn("bring the map", ms["MSG-0003"]["text"])
        self.assertEqual([r["kind"] for r in ms["MSG-0004"]["reactions"]], ["loved"])
        self.assertEqual(ms["MSG-0006"]["reactions"], [])  # like then removed
        self.assertTrue(ms["MSG-0006"]["edited"])
        self.assertEqual(ms["MSG-0001"]["sender"], "Alex Rivera")
        self.assertIn("named the conversation", ms["MSG-0010"]["event"])
        self.assertIn("added Jamie Ortiz", ms["MSG-0016"]["event"])
        self.assertEqual(ms["MSG-0013"]["effect"], "Slam")

    def test_export(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            r = rjson("messages.py", PLAIN, "-o", out, "--xlsx", "--json-file")
            self.assertEqual((r["conversations"], r["messages"], r["attachments_copied"], r["attachments_missing"]), (3, 14, 3, 1))
            for f in ("index.html", "messages.csv", "messages.xlsx", "messages.json", "conversations/Hiking Crew.html",
                      "attachments/Alex Rivera/IMG_4821.jpg", "attachments/Hiking Crew/summit.png"):
                self.assertTrue(os.path.isfile(os.path.join(out, f)), f)
            with open(os.path.join(out, "conversations", "Alex Rivera.html"), encoding="utf-8") as f:
                h = f.read()
            self.assertIn('src="../attachments/Alex%20Rivera/IMG_4821.jpg"', h)
            self.assertIn("edited", h)
            with open(os.path.join(out, "messages.csv"), encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 14)
            self.assertIn("+15555550199", [r["Number or email"] for r in rows])  # phone numbers aren't mangled
            # refuses a non-empty folder
            p = run("messages.py", PLAIN, "-o", out, ok=False)
            self.assertEqual(p.returncode, 1)

    def test_chat_filter_and_search(self):
        r = rjson("messages.py", PLAIN, "--search", "lake", "--context", "1")
        self.assertEqual(r["total"], 2)
        self.assertEqual(sum(1 for _c, _l, hit in r["lines"] if hit), 2)
        r = rjson("messages.py", PLAIN, "--chat", "0101", "--count-by", "sender")
        self.assertEqual(dict(r["counts"]), {"Alex Rivera": 3, "Me": 3})  # the 1:1 chat, not the group Alex is in
        r = rjson("messages.py", PLAIN, "--chat", "Jamie")  # nobody's title: falls back to chats Jamie is in
        self.assertEqual([c["title"] for c in r["chats"]], ["Hiking Crew"])
        r = rjson("messages.py", PLAIN, "--chat", "Hiking", "--sender", "me", "--search", "lake")
        self.assertEqual(r["total"], 1)
        p = run("messages.py", PLAIN, "--chat", "nobody", ok=False)
        self.assertIn("no conversation matches", p.stderr)

    def test_mac_chat_db_with_vcf_and_attachments(self):
        with tempfile.TemporaryDirectory() as d:
            r = rjson("messages.py", os.path.join(FIX, "mac", "chat.db"), "--contacts", os.path.join(FIX, "mac", "contacts.vcf"),
                      "-o", os.path.join(d, "o"), "--chat", "Alex")
            self.assertEqual((r["conversations"], r["attachments_copied"]), (1, 2))
            self.assertTrue(os.path.isfile(os.path.join(d, "o", "conversations", "Alex Rivera.html")))

    def test_minimal_database_without_chat_tables(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sms.db")
            c = sqlite3.connect(p)
            c.executescript("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT); CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, handle_id INTEGER, date INTEGER, is_from_me INTEGER, service TEXT);"
                            "INSERT INTO handle VALUES (1, '+15550001111'); INSERT INTO message VALUES (1, 'g1', 'hello', 1, 588813210, 0, 'SMS');")
            c.commit()
            c.close()
            r = rjson("messages.py", p)
            self.assertEqual(r["chats"][0]["messages"], 1)


class TestNotes(unittest.TestCase):
    def test_real_blobs_render(self):
        t, r = notekit.parse_note_proto(real("emoji_formatting_1_gzipped.bin"))
        h = notekit.render(t, r, fmt="html")
        self.assertIn("<b>3\U0001F4BB4\U0001F5A5\ufe0f5\U0001F9D1\u200d\U0001F4BB6\U0001F469\u200d\U0001F4BB7</b>", h)
        t, r = notekit.parse_note_proto(real("url_gzipped.bin"))
        h = notekit.render(t, r, fmt="html")
        self.assertIn('<a href="https://en.m.wikipedia.org/wiki/Jim_Nettles"><b>Jim Nettles</b></a>', h)
        md = notekit.render(t, r, fmt="md")
        self.assertIn("[**Jim Nettles**](https://en.m.wikipedia.org/wiki/Jim_Nettles)", md)
        t, r = notekit.parse_note_proto(real("html_gzipped.bin"))
        h = notekit.render(t, r, fmt="html")
        self.assertIn("&lt;HTML&gt;", h)
        self.assertNotIn("<script", h)
        t, r = notekit.parse_note_proto(real("color_formatting_gzipped.bin"))
        h = notekit.render(t, r, fmt="html")
        self.assertIn("Checklist, unchecked, red in the middle", h)
        self.assertIn("<sup>red</sup>", h)
        t, r = notekit.parse_note_proto(real("wide_characters_gzipped.bin"))
        self.assertIn("\u4f46\u4ed6\u9084\u662f\u5e0c\u671b", notekit.render(t, r, fmt="txt"))

    def test_real_tables(self):
        self.assertEqual(notekit.parse_table(real("table_gzipped.bin")),
                         [["Row 1 Column 1", "Row 1 Column 2"], ["Row 2 Column 1", "Row 2 Column 2"]])
        self.assertEqual(notekit.parse_table(real("right_to_left_table_gzipped.bin")), [["", "\u0627\u0648\u0644"], ["\u0646\u0647\u0627\u064a\u0629", ""]])

    def test_list_and_export_with_locked_note(self):
        r = rjson("notes.py", PLAIN)
        self.assertEqual(r["total"], 6)
        locked = [n for n in r["notes"] if n["status"] == "locked"]
        self.assertEqual(len(locked), 1)
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "n")
            r = rjson("notes.py", PLAIN, "-o", out, "--notes-password-env", "NP", env={"NP": "notes-pass"})
            self.assertEqual((r["exported"], r["unlocked"], r["attachments_copied"], r["attachments_missing"]), (6, 1, 1, 1))
            with open(os.path.join(out, "Notes", "Locked.md"), encoding="utf-8") as f:
                self.assertIn("12-34-56", f.read())
            with open(os.path.join(out, "Trips", "Colorado", "Packing list.md"), encoding="utf-8") as f:
                md = f.read()
            for s in ("- [x] Tent", "- [ ] Stove and fuel", "[trail page](https://example.com/trail)", "#camping",
                      "| Row 1 Column 1 | Row 1 Column 2 |", "![campsite.png](attachments/Packing%20list/campsite.png)"):
                self.assertIn(s, md)
            self.assertTrue(os.path.isfile(os.path.join(out, "Trips", "Colorado", "attachments", "Packing list", "campsite.png")))
            self.assertFalse(os.path.exists(os.path.join(out, "Recently Deleted")))

    def test_wrong_notes_password_skips(self):
        r = rjson("notes.py", PLAIN, "--notes-password-env", "NP", env={"NP": "wrong"})
        self.assertTrue(any("didn't open with that notes password" in w for w in r["warnings"]))

    def test_mac_notes_folder_and_search(self):
        r = rjson("notes.py", os.path.join(FIX, "mac-notes", "NoteStore.sqlite"), "--search", "stove")
        self.assertEqual([h["title"] for h in r["hits"]], ["Packing list"])
        with tempfile.TemporaryDirectory() as d:
            r = rjson("notes.py", os.path.join(FIX, "mac-notes", "NoteStore.sqlite"), "-o", d + "/o", "--folder", "Trips")
            self.assertEqual((r["exported"], r["attachments_copied"]), (1, 1))

    def test_unknown_folder_lists_folders(self):
        p = run("notes.py", PLAIN, "--folder", "Nope", ok=False)
        self.assertIn("Folders:", p.stderr)


class TestExtract(unittest.TestCase):
    def test_extract_encrypted_everything(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "x")
            r = rjson("extract.py", ENC, "-o", out, "--what", "photos,contacts,calls,voicemail,voice-memos,safari", env={"BACKUP_PASSWORD": "test-pass-1"})
            res = r["results"]
            self.assertEqual((res["contacts"], res["calls"], res["voicemails"], res["voice_memos"], res["safari_visits"]), (4, 3, 1, 1, 2))
            self.assertEqual(r["missing"], 1)
            self.assertTrue(os.path.isfile(os.path.join(out, "Photos", "DCIM", "100APPLE", "IMG_0001.JPG")))
            self.assertFalse(os.path.exists(os.path.join(out, "Photos", "PhotoData")))  # thumbnails left out
            with open(os.path.join(out, "Photos", "DCIM", "100APPLE", "IMG_0001.JPG"), "rb") as f:
                self.assertTrue(f.read().startswith(b"\xff\xd8"))
            with open(os.path.join(out, "contacts.vcf"), encoding="utf-8") as f:
                v = f.read()
            self.assertIn("FN:Alex Rivera", v)
            self.assertIn("ADR;TYPE=HOME:;;12 Pine St;Boulder;CO;80302;United States", v)
            self.assertIn("BDAY:1990-07-14", v)
            with open(os.path.join(out, "calls.csv"), encoding="utf-8-sig") as f:
                calls = list(csv.DictReader(f))
            self.assertEqual([c["Direction"] for c in calls], ["outgoing", "missed", "incoming"])
            self.assertEqual(calls[2]["Duration"], "1:00:05")
            self.assertTrue(os.path.isfile(os.path.join(out, "Voice Memos", "2024-03-15 Trail idea.m4a")))

    def test_all_files_and_path_filter(self):
        with tempfile.TemporaryDirectory() as d:
            r = rjson("extract.py", PLAIN, "-o", d + "/a", "--path", "*.gpx")
            self.assertEqual(r["results"]["files"], 1)
            self.assertTrue(os.path.isfile(os.path.join(d, "a", "Files", "AppDomain-com.example.trails", "Documents", "routes.gpx")))
            r = rjson("extract.py", PLAIN, "-o", d + "/b", "--what", "all-files", "--dry-run")
            self.assertEqual(r["results"]["files"], 17)

    def test_list(self):
        r = rjson("extract.py", PLAIN, "--list")
        self.assertEqual(r["summary"]["photos"], 3)
        self.assertTrue(r["summary"]["databases"]["Messages database"])


class TestIcloud(unittest.TestCase):
    def test_dates(self):
        d = icloud.parse_icloud_date("Saturday December 12,2020 8:11 AM GMT")
        self.assertEqual(d.isoformat(), "2020-12-12T08:11:00+00:00")
        self.assertEqual(icloud.parse_icloud_date("Monday May 3,2021 12:05 PM GMT").hour, 12)
        self.assertEqual(icloud.parse_icloud_date("Monday May 3,2021 12:05 AM GMT").hour, 0)
        self.assertIsNone(icloud.parse_icloud_date("not a date"))

    def test_inventory_and_photos(self):
        src = os.path.join(FIX, "icloud-download")
        r = rjson("icloud.py", src)
        self.assertEqual(set(r["categories"]), {"iCloud Contacts", "iCloud Notes", "iCloud Photos"})
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "lib")
            r = rjson("icloud.py", src, "--photos", "-o", out)
            res = r["result"]
            self.assertEqual((res["dated"], res["no_date"], res["skipped_recently_deleted"]), (3, 1, 1))
            p = os.path.join(out, "Photos", "2020", "12", "IMG_0101.JPG")
            self.assertTrue(os.path.isfile(p))
            import datetime as dt
            self.assertEqual(dt.datetime.fromtimestamp(os.path.getmtime(p), dt.timezone.utc).isoformat(), "2020-12-12T08:11:00+00:00")
            self.assertEqual(res["albums"]["Summer Trip"], {"listed": 2, "placed": 2})
            self.assertTrue(os.path.isfile(os.path.join(out, "Albums", "Summer Trip", "IMG_0201.MOV")))

    def test_missing_part_warning(self):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(FIX, "icloud-download", "iCloud Photos Part 1 of 2.zip"), d)
            r = rjson("icloud.py", d)
            self.assertTrue(any("part 2 of 2 is missing" in w for w in r["warnings"]))

    def test_notes_and_merge(self):
        with tempfile.TemporaryDirectory() as d:
            r = rjson("icloud.py", os.path.join(FIX, "icloud-download"), "--notes", "-o", d + "/n")
            self.assertEqual(r["result"]["note_files"], 2)
            r = rjson("icloud.py", os.path.join(FIX, "icloud-download"), "--merge", "--category", "iCloud Photos", "-o", d + "/m")
            self.assertEqual(r["result"]["files_copied"], 8)
            self.assertTrue(os.path.isdir(os.path.join(d, "m", "iCloud Photos", "Photos")))


class TestCli(unittest.TestCase):
    def test_help_everywhere(self):
        for s in ("info.py", "messages.py", "notes.py", "extract.py", "icloud.py"):
            p = run(s, "--help")
            self.assertIn("usage", p.stdout.lower())

    def test_bad_input(self):
        p = run("messages.py", "/no/such/path", ok=False)
        self.assertEqual(p.returncode, 1)
        p = run("messages.py", PLAIN, "--bogus", ok=False)
        self.assertEqual(p.returncode, 2)


def _run_dict(length, **kw):
    d = {"length": length, "style": -1, "align": 0, "indent": 0, "checked": None, "quote": False, "weight": 0,
         "underline": False, "strike": False, "super": 0, "link": None, "attachment": None, "uti": None, "font": None}
    d.update(kw)
    return d


def _tree(path):
    out = set()
    for root, dirs, files in os.walk(path):
        for f in files:
            out.add(os.path.relpath(os.path.join(root, f), path))
    return out


class TestFreshAgentFixes(unittest.TestCase):
    """Regression tests for what the real-input test found."""

    def test_no_decrypted_temp_files_left(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = os.path.join(td, "tmp")
            os.makedirs(tmp)
            run("info.py", ENC, env={"BACKUP_PASSWORD": "test-pass-1", "TMPDIR": tmp})
            run("messages.py", ENC, env={"BACKUP_PASSWORD": "test-pass-1", "TMPDIR": tmp})
            self.assertEqual(os.listdir(tmp), [])

    def test_inputs_are_not_modified(self):
        with tempfile.TemporaryDirectory() as td:
            mac = os.path.join(td, "mac")
            shutil.copytree(os.path.join(FIX, "mac"), mac)
            notes = os.path.join(td, "notes")
            shutil.copytree(os.path.join(FIX, "mac-notes"), notes)
            back = os.path.join(td, "backup")
            shutil.copytree(PLAIN, back)
            before = (_tree(mac), _tree(notes), _tree(back))
            run("messages.py", os.path.join(mac, "chat.db"))
            run("info.py", os.path.join(mac, "chat.db"))
            run("notes.py", os.path.join(notes, "NoteStore.sqlite"))
            run("info.py", back)
            run("extract.py", back, "--list")
            self.assertEqual((_tree(mac), _tree(notes), _tree(back)), before)

    def test_odd_characters_in_paths(self):
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "Back #1 100% ?ok")
            shutil.copytree(os.path.join(FIX, "mac-notes"), d)
            r = rjson("notes.py", os.path.join(d, "NoteStore.sqlite"))
            self.assertGreater(r["total"], 0)
            b = os.path.join(td, "phone #2 50%")
            shutil.copytree(PLAIN, b)
            self.assertEqual(len(rjson("messages.py", b)["chats"]), 3)

    def test_missing_password_file_is_a_clean_error(self):
        p = run("info.py", ENC, "--password-file", "/nonexistent/pw.txt", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("pw.txt", p.stderr)

    def test_wrong_notes_password_export_counts(self):
        with tempfile.TemporaryDirectory() as td:
            r = rjson("notes.py", PLAIN, "--output", os.path.join(td, "o"), "--notes-password-env", "NP", env={"NP": "wrong"})
            self.assertEqual(r["wrong_password"], 1)
            self.assertEqual(r["placeholders"], 1)
            self.assertEqual(r["exported"], 5)

    def test_overwrite_replaces_only_own_exports(self):
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "o")
            run("messages.py", PLAIN, "--output", out, "--chat", "Hiking")
            first = _tree(out)
            run("messages.py", PLAIN, "--output", out, "--chat", "Alex", "--overwrite")
            second = _tree(out)
            self.assertTrue(any("Hiking" in f for f in first))
            self.assertFalse(any("Hiking" in f for f in second))
            other = os.path.join(td, "mine")
            os.makedirs(other)
            open(os.path.join(other, "keep.txt"), "w").close()
            p = run("notes.py", PLAIN, "--output", other, "--overwrite", ok=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertTrue(os.path.exists(os.path.join(other, "keep.txt")))

    @unittest.skipIf(sys.platform == "darwin", "mac shortcut works on a Mac")
    def test_mac_shortcut_off_a_mac(self):
        with tempfile.TemporaryDirectory() as td:
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "info.py"), "mac"], capture_output=True, text=True, cwd=td)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("Mac", p.stderr)
            self.assertNotIn("Traceback", p.stderr)

    def test_partial_backup_says_data_missing(self):
        with tempfile.TemporaryDirectory() as td:
            b = os.path.join(td, "b")
            shutil.copytree(PLAIN, b)
            fid = backupkit.file_id("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")
            os.remove(os.path.join(b, fid[:2], fid))
            r = rjson("extract.py", b, "--what", "calls", "--output", os.path.join(td, "o"))
            self.assertEqual(r["results"]["calls"], 0)
            self.assertIn("data is missing", r["results"]["calls_note"])
            md = run("extract.py", b, "--what", "calls", "--output", os.path.join(td, "o2")).stdout
            self.assertIn("Nothing to extract", md)

    def test_missing_files_are_named(self):
        with tempfile.TemporaryDirectory() as td:
            b = os.path.join(td, "b")
            shutil.copytree(PLAIN, b)
            fid = backupkit.file_id("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.JPG")
            if not os.path.exists(os.path.join(b, fid[:2], fid)):
                self.skipTest("fixture photo path changed")
            os.remove(os.path.join(b, fid[:2], fid))
            r = rjson("extract.py", b, "--what", "photos", "--output", os.path.join(td, "o"))
            self.assertTrue(any("IMG_0001.JPG" in w for w in r["warnings"]))

    def test_call_names_from_contacts(self):
        with tempfile.TemporaryDirectory() as td:
            run("extract.py", PLAIN, "--what", "calls", "--output", td + "/o")
            with open(os.path.join(td, "o", "calls.csv"), encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([r["Name"] for r in rows], ["Alex Rivera", "Sam Lee", "Jamie Ortiz"])

    def test_nested_numbered_list_uses_four_spaces(self):
        text = "One\nSub\nTwo\n"
        runs = [_run_dict(4, style=notekit.STYLE_NUMBERED), _run_dict(4, style=notekit.STYLE_NUMBERED, indent=1),
                _run_dict(4, style=notekit.STYLE_NUMBERED)]
        md = notekit.render(text, runs, lambda *x: "", "md")
        self.assertIn("1. One", md)
        self.assertIn("\n    1. Sub", md)
        self.assertIn("2. Two", md)

    def test_search_ignores_curly_quotes_and_punctuation(self):
        r = rjson("messages.py", PLAIN, "--search", "summit?")
        r2 = rjson("messages.py", PLAIN, "--search", "summit")
        self.assertEqual(r["total"], r2["total"])
        p = run("messages.py", PLAIN, "--search", "what's zzzz")
        self.assertIn("Try fewer or different words", p.stdout)

    def test_chat_typo_suggests_names_and_json_error(self):
        p = run("messages.py", PLAIN, "--chat", "Hikng", "--json", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Hiking Crew", json.loads(p.stdout)["error"])

    def test_info_reads_folder_with_chat_db(self):
        r = rjson("info.py", os.path.join(FIX, "mac"))
        self.assertEqual(r["mode"], "database")
        self.assertEqual(r["counts"]["conversations"], 3)

    def test_csv_dates_have_seconds_and_zone(self):
        with tempfile.TemporaryDirectory() as td:
            run("messages.py", PLAIN, "--output", td + "/o", "--tz", "UTC")
            with open(os.path.join(td, "o", "messages.csv"), encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0][1], "Date (UTC)")
            self.assertRegex(rows[1][1], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")

    def test_icloud_include_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            r = rjson("icloud.py", os.path.join(FIX, "icloud-download"), "--photos", "-o", td + "/o", "--include-deleted")
            self.assertGreaterEqual(r["result"].get("recently_deleted_kept", 0), 1)
            self.assertTrue(os.listdir(os.path.join(td, "o", "Recently Deleted")))


class TestPonytailReview(unittest.TestCase):
    """Regression tests for the ponytail review findings."""

    def test_chat_number_is_the_list_number(self):
        listed = rjson("messages.py", PLAIN)["chats"]
        for c in listed:
            r = rjson("messages.py", PLAIN, "--chat", str(c["n"]), "--count-by", "chat")
            self.assertEqual([k for k, _ in r["counts"]], [c["title"]])

    def test_backup_number_matches_info_list(self):
        import plistlib
        import datetime as dt
        with tempfile.TemporaryDirectory() as td:
            for folder, year, name in (("AAAA", 2020, "Old Phone"), ("BBBB", 2024, "New Phone")):
                shutil.copytree(PLAIN, os.path.join(td, folder))
                p = os.path.join(td, folder, "Info.plist")
                with open(p, "rb") as f:
                    d = plistlib.load(f)
                d["Last Backup Date"], d["Device Name"] = dt.datetime(year, 1, 1), name
                with open(p, "wb") as f:
                    plistlib.dump(d, f)
            listed = rjson("info.py", td)["backups"]
            for i, b in enumerate(listed, 1):
                p = run("messages.py", td, "--backup", str(i))
                self.assertIn(b["device"], p.stdout.splitlines()[0])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads anything")
    def test_unreadable_database_is_a_clean_error(self):
        import sources
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "NoteStore.sqlite")
            open(p, "wb").close()
            os.chmod(p, 0)
            try:
                with self.assertRaises(sources.InputError) as cm:
                    sources._copy_sqlite(p, td)
                self.assertIn("Full Disk Access", str(cm.exception))
            finally:
                os.chmod(p, 0o600)

    def test_overwrite_replaces_icloud_and_extract_exports(self):
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "o")
            run("icloud.py", os.path.join(FIX, "icloud-download"), "--photos", "-o", out)
            first = _tree(out)
            run("icloud.py", os.path.join(FIX, "icloud-download"), "--photos", "-o", out, "--overwrite")
            self.assertEqual(_tree(out), first)
            out2 = os.path.join(td, "x")
            run("extract.py", PLAIN, "--what", "photos", "-o", out2)
            first = _tree(out2)
            run("extract.py", PLAIN, "--what", "photos", "-o", out2, "--overwrite")
            self.assertEqual(_tree(out2), first)
            mine = os.path.join(td, "mine")
            os.makedirs(mine)
            open(os.path.join(mine, "keep.txt"), "w").close()
            self.assertNotEqual(run("icloud.py", os.path.join(FIX, "icloud-download"), "--photos", "-o", mine, "--overwrite", ok=False).returncode, 0)
            self.assertNotEqual(run("extract.py", PLAIN, "--what", "photos", "-o", mine, "--overwrite", ok=False).returncode, 0)
            self.assertTrue(os.path.exists(os.path.join(mine, "keep.txt")))

    def test_notes_search_folds_curly_quotes(self):
        import common
        must, neg = common.search_terms("don't -x")
        self.assertTrue(all(t in common.fold("I Don\u2019t know") for t in must))
        self.assertEqual(neg, ["x"])
        import notes
        self.assertFalse(hasattr(notes, "_match_terms"))  # one search parser, shared with messages

    def test_notes_password_options_fail_cleanly(self):
        p = run("notes.py", PLAIN, "--notes-password-file", "/nonexistent/np.txt", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("np.txt", p.stderr)
        p = run("notes.py", PLAIN, "--notes-password-env", "PBX_UNSET_VAR", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("PBX_UNSET_VAR", p.stderr)

    def test_nested_zip_parts_are_read_from_disk(self):
        with tempfile.TemporaryDirectory() as td:
            outer = os.path.join(td, "download.zip")
            with zipfile.ZipFile(outer, "w") as z:
                for n in sorted(os.listdir(os.path.join(FIX, "icloud-download"))):
                    z.write(os.path.join(FIX, "icloud-download", n), n)
            items, parts, bad = icloud.scan(outer)
            nested = [it for it in items if it.container != "download.zip"]
            self.assertTrue(nested)
            self.assertTrue(all(it.zf.filename for it in nested))  # a temp file, not a copy held in memory


class TestPonytailAudit(unittest.TestCase):
    """Regression tests for the ponytail audit findings."""

    def test_icloud_output_inside_download_folder(self):
        with tempfile.TemporaryDirectory() as td:
            dl = os.path.join(td, "dl")
            shutil.copytree(os.path.join(FIX, "icloud-download"), dl)
            lib = os.path.join(dl, "library")
            run("icloud.py", dl, "--photos", "-o", lib)
            first = _tree(lib)
            p = run("icloud.py", dl, "--photos", "-o", lib, "--overwrite", ok=False)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(_tree(lib), first)
            self.assertNotIn("library", rjson("icloud.py", dl)["categories"])

    def test_backup_number_without_input_spans_every_folder(self):
        import sources
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            roots = [os.path.join(td, "r1"), os.path.join(td, "r2")]
            for r in roots:
                shutil.copytree(PLAIN, os.path.join(r, "B"))
            a = mock.Mock(input=None, backup="2", password=None, password_env=None, password_file=None, ask_password=False)
            with mock.patch("backupkit.default_backup_roots", return_value=roots):
                src = sources.Source(a)
            self.assertEqual(src.path, os.path.join(roots[1], "B"))  # same date: listed in folder order, #2 is the second

    def test_note_links_only_safe_schemes(self):
        text = "bad good"
        runs = [{"length": 3, "style": -1, "link": "javascript:alert(1)"}, {"length": 1, "style": -1},
                {"length": 4, "style": -1, "link": "https://example.com"}]
        h = notekit.render(text, runs, None, "html")
        self.assertNotIn("javascript", h)
        self.assertIn('href="https://example.com"', h)
        self.assertNotIn("javascript", notekit._attach_str({"kind": "link", "href": "javascript:x", "text": "l"}, {}, "html"))


if __name__ == "__main__":
    unittest.main()
