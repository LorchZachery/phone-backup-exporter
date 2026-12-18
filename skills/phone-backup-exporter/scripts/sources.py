"""Turn whatever the user points at into readable databases.

Inputs: a backup folder (or the MobileSync/Backup folder above it, or a .zip of one), a Messages
database (sms.db from a phone, chat.db from a Mac), a Notes database (NoteStore.sqlite or the old
notes.sqlite), or the word "mac" for this Mac's own Messages and Notes.
"""
import argparse
import getpass
import shutil
import os
import sqlite3
import sys
import tempfile

import backupkit

__all__ = ["Source", "InputError", "add_input_args", "password_from_args"]


class InputError(Exception):
    pass


MAC_MESSAGES = "~/Library/Messages/chat.db"
MAC_NOTES = "~/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite"
SMS_PATHS = [("HomeDomain", "Library/SMS/sms.db")]
NOTES_PATHS = [("AppDomainGroup-group.com.apple.notes", "NoteStore.sqlite"),
               ("HomeDomain", "Library/Notes/notes.sqlite")]
ADDRESSBOOK_PATHS = [("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb")]


def add_input_args(ap, what="backup folder"):
    ap.add_argument("input", nargs="?", default=None,
                    help="%s; a phone backup folder (or the Backup folder that holds several), a .zip of one, "
                         "or 'mac' for this Mac's own data. Default: the newest backup on this computer." % what)
    ap.add_argument("--backup", metavar="ID_OR_NAME", help="pick one backup when the folder holds several (folder name, device name or 1, 2...)")
    ap.add_argument("--password-env", metavar="VAR", help="read the backup password from this environment variable")
    ap.add_argument("--password-file", metavar="FILE", help="read the backup password from the first line of this file")
    ap.add_argument("--password", help=argparse.SUPPRESS)
    ap.add_argument("--ask-password", action="store_true", help="prompt for the backup password")
    ap.add_argument("--json", action="store_true", help="JSON output instead of markdown")


def read_secret(env_var=None, path=None):
    """A password from an environment variable or the first line of a file; None when neither is given."""
    if env_var:
        v = os.environ.get(env_var)
        if v is None:
            raise InputError("environment variable %s is not set" % env_var)
        return v
    if path:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                return f.readline().rstrip("\r\n")
        except OSError as e:
            raise InputError("can't read the password file %s (%s)" % (path, e.strerror or e))
    return None


def password_from_args(a):
    if getattr(a, "password", None):
        return a.password
    v = read_secret(getattr(a, "password_env", None), getattr(a, "password_file", None))
    if v is not None:
        return v
    if os.environ.get("BACKUP_PASSWORD"):
        return os.environ["BACKUP_PASSWORD"]
    if getattr(a, "ask_password", False) and sys.stdin.isatty():
        return getpass.getpass("Backup password: ")
    return None


def _sqlite_kind(path):
    try:
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return None
        c = sqlite3.connect(backupkit.ro_uri(path, immutable=True), uri=True)
        names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        c.close()
    except (OSError, sqlite3.Error):
        return None
    if {"message", "handle"} <= names:
        return "messages"
    if "ZICCLOUDSYNCINGOBJECT" in names or "ZICNOTEDATA" in names:
        return "notes"
    if "ZNOTE" in names and "ZNOTEBODY" in names:
        return "notes-legacy"
    if "Files" in names:
        return "manifest"
    if "ABPerson" in names or "ZABCDRECORD" in names:
        return "contacts"
    if "ZCALLRECORD" in names:
        return "calls"
    return "sqlite"


class Source:
    """One opened input. kind: backup | messages | notes | mac."""

    def __init__(self, a):
        self.tmp = backupkit.make_tmp()
        self.backup = None
        self.kind = None
        self.path = None
        self.notes_media_root = None
        self.attachment_root = None
        self.warnings = []
        inp = a.input
        if inp is None:
            roots = backupkit.default_backup_roots()
            found = [b for r in roots for b in backupkit.find_backups(r)]
            if not found:
                raise InputError("no input given and no phone backups found in the usual folders. Give a backup folder, "
                                 "sms.db, chat.db, NoteStore.sqlite, or 'mac'.")
            inp = max(found, key=_backup_date) if not a.backup else os.path.dirname(found[0])
        if inp.lower() == "mac" and (sys.platform == "darwin" or not os.path.exists(inp)):
            if sys.platform != "darwin":
                raise InputError("'mac' reads this Mac's own Messages and Notes, but this computer isn't a Mac. "
                                 "Copy chat.db or NoteStore.sqlite from the Mac and give that file instead.")
            self.kind = "mac"
            self.path = "mac"
            return
        inp = os.path.expanduser(inp)
        if not os.path.exists(inp):
            raise InputError("%s doesn't exist" % inp)
        inp = backupkit.open_input(inp, self.tmp)
        if os.path.isfile(inp):
            k = _sqlite_kind(inp)
            if k in ("messages", "notes", "notes-legacy", "contacts", "calls"):
                self.kind = k
                self.path = _copy_sqlite(inp, self.tmp)  # never let SQLite touch the user's file
                self.display = os.path.basename(inp)
                base = os.path.dirname(os.path.abspath(inp))
                self.orig_path = inp
                if k == "notes":
                    self.notes_media_root = base
                if k == "messages":
                    self.attachment_root = base
                return
            if k == "manifest":
                inp = os.path.dirname(os.path.abspath(inp))
            elif os.path.basename(inp) in ("Manifest.plist", "Info.plist", "Status.plist"):
                inp = os.path.dirname(os.path.abspath(inp))
            else:
                raise InputError("%s isn't a backup, Messages or Notes database" % a.input)
        found = backupkit.find_backups(inp)
        if not found and os.path.isdir(inp):
            # a folder (or unzipped zip) holding a copied chat.db, sms.db or NoteStore.sqlite, up to two levels down
            dirs = [inp] + sorted(os.path.join(inp, d) for d in os.listdir(inp) if os.path.isdir(os.path.join(inp, d)))
            dirs += sorted(os.path.join(d, e) for d in dirs[1:] for e in os.listdir(d) if os.path.isdir(os.path.join(d, e)))
            for folder in dirs:
                for name in ("chat.db", "sms.db", "NoteStore.sqlite", "notes.sqlite"):
                    p = os.path.join(folder, name)
                    if os.path.isfile(p) and _sqlite_kind(p) in ("messages", "notes", "notes-legacy"):
                        self.kind = _sqlite_kind(p)
                        self.path = _copy_sqlite(p, self.tmp)
                        self.display = name
                        if self.kind == "messages":
                            self.attachment_root = folder
                        else:
                            self.notes_media_root = folder
                        return
        if not found:
            raise InputError("no phone backup found in %s (looked for Manifest.db up to two folders down)" % a.input)
        if len(found) > 1:
            pick = a.backup
            found.sort(key=_backup_date, reverse=True)  # newest first, the order info.py numbers them in
            if not pick:
                self.warnings.append("%d backups found; using the newest (%s). Pick another with --backup." % (len(found), os.path.basename(found[0])))
                chosen = found[0]
            else:
                chosen = _pick(found, pick)
        else:
            chosen = found[0]
        try:
            self.backup = backupkit.Backup(chosen, password_from_args(a), tmp=self.tmp)
        except backupkit.BackupError as e:
            raise InputError(str(e))
        self.kind = "backup"
        self.path = chosen
        self.all_backups = found

    # ----- databases -----
    def messages_db(self):
        if self.kind == "messages":
            return self.path
        if self.kind == "mac":
            p = os.path.expanduser(MAC_MESSAGES)
            if not os.path.isfile(p):
                raise InputError("no Messages database at %s" % p)
            if not os.access(p, os.R_OK):
                raise InputError("macOS blocked reading %s: give Terminal (or the app running the agent) Full Disk Access in "
                                 "System Settings > Privacy & Security, then try again" % p)
            return _copy_sqlite(p, self.tmp)
        if self.kind == "backup":
            e = self.backup.find_any(SMS_PATHS)
            if not e:
                if self.backup.find_listed(SMS_PATHS):
                    raise InputError("the Messages database is listed in this backup but its data is missing (the backup is incomplete or was partly copied)")
                raise InputError("this backup has no Messages database (Library/SMS/sms.db); with Messages in iCloud on, messages may not be backed up")
            return self.backup.materialize(e)
        raise InputError("this input has no messages (it's a %s database)" % self.kind)

    def notes_db(self):
        if self.kind in ("notes", "notes-legacy"):
            return self.path, self.kind
        if self.kind == "mac":
            p = os.path.expanduser(MAC_NOTES)
            if not os.path.isfile(p):
                raise InputError("no Notes database at %s" % p)
            self.notes_media_root = os.path.dirname(p)
            return _copy_sqlite(p, self.tmp), "notes"
        if self.kind == "backup":
            for d, p in NOTES_PATHS:
                e = self.backup.find(d, p)
                if e and e["kind"] == "file" and self.backup.has_data(e):
                    path = self.backup.materialize(e)
                    return path, _sqlite_kind(path) or "notes"
            if self.backup.find_listed(NOTES_PATHS):
                raise InputError("the Notes database is listed in this backup but its data is missing (the backup is incomplete or was partly copied)")
            raise InputError("this backup has no Notes database")
        raise InputError("this input has no notes (it's a %s database)" % self.kind)

    def addressbook_db(self):
        if self.kind == "contacts":
            return self.path
        if self.kind == "backup":
            e = self.backup.find_any(ADDRESSBOOK_PATHS)
            return self.backup.materialize(e) if e else None
        if self.kind == "mac":
            base = os.path.expanduser("~/Library/Application Support/AddressBook")
            best = None
            for root, _dirs, files in os.walk(base):
                for f in files:
                    if f.endswith(".abcddb"):
                        p = os.path.join(root, f)
                        if best is None or os.path.getsize(p) > os.path.getsize(best):
                            best = p
            return _copy_sqlite(best, self.tmp) if best else None
        return None

    def describe(self):
        if self.kind == "backup":
            d = self.backup.device()
            return "backup of %s (%s, iOS %s, %s)" % (d["name"] or "a phone", d["model"] or "?", d["ios"] or "?", (d["backup_date"] or "")[:10])
        if self.kind == "mac":
            return "this Mac's own data"
        return getattr(self, "display", None) or os.path.basename(self.path)


def _copy_sqlite(p, tmp):
    d = tempfile.mkdtemp(dir=tmp)
    dest = os.path.join(d, os.path.basename(p))
    try:
        shutil.copyfile(p, dest)
        for x in ("-wal", "-shm"):
            if os.path.isfile(p + x):
                shutil.copyfile(p + x, dest + x)
    except PermissionError:
        raise InputError("permission denied reading %s. On a Mac, give Terminal (or the app running the agent) Full Disk Access "
                         "in System Settings > Privacy & Security, then try again" % p)
    return dest


def _backup_date(path):
    import plistlib
    try:
        with open(os.path.join(path, "Info.plist"), "rb") as f:
            d = plistlib.load(f).get("Last Backup Date")
        return d.timestamp() if d else os.path.getmtime(path)
    except Exception:
        return os.path.getmtime(path)


def _pick(found, pick):
    import plistlib
    if pick.isdigit() and 1 <= int(pick) <= len(found):
        return found[int(pick) - 1]
    for f in found:
        if os.path.basename(f).lower().startswith(pick.lower()):
            return f
        try:
            with open(os.path.join(f, "Info.plist"), "rb") as fh:
                if (plistlib.load(fh).get("Device Name") or "").lower() == pick.lower():
                    return f
        except Exception:
            pass
    raise InputError("no backup matches --backup %s" % pick)


def explain_missing(backup, candidates, what):
    """Why a database couldn't be read from a backup: absent, or listed with its data missing."""
    if backup.find_listed(candidates):
        return "%s is listed in this backup but its data is missing (incomplete backup)" % what
    return "no %s in this backup" % what
