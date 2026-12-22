#!/usr/bin/env python3
"""Start here: say what an input is and what can be pulled out of it.

  info.py                      find phone backups on this computer (Finder/iTunes folders) and list them
  info.py BACKUP               device, iOS version, date, encrypted or not, and counts of messages,
                               conversations, notes, photos, contacts, calls, voice memos
  info.py sms.db | chat.db | NoteStore.sqlite | mac | ICLOUD_DOWNLOAD_FOLDER_OR_ZIP

Encrypted backups: the summary works without the password; counts need it (--password-env VAR).
"""
import argparse
import os
import plistlib
import sqlite3
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import backupkit  # noqa: E402
import common  # noqa: E402
import sources  # noqa: E402


def _plist(p):
    try:
        with open(p, "rb") as f:
            return plistlib.load(f)
    except Exception:
        return {}


def backup_card(path):
    i = _plist(os.path.join(path, "Info.plist"))
    m = _plist(os.path.join(path, "Manifest.plist"))
    d = i.get("Last Backup Date")
    size = 0
    for dp, _dn, fns in os.walk(path):
        for fn in fns:
            try:
                size += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return {"folder": path, "id": os.path.basename(path), "device": i.get("Device Name") or i.get("Display Name"),
            "model": i.get("Product Type"), "ios": i.get("Product Version"), "date": d.isoformat(sep=" ")[:16] if d else None,
            "encrypted": bool(m.get("IsEncrypted")), "size_gb": round(size / 1e9, 2)}


def _count(db, q):
    try:
        c = sqlite3.connect(backupkit.ro_uri(db), uri=True)
        v = c.execute(q).fetchone()[0]
        c.close()
        return v
    except sqlite3.Error:
        return None


def counts_for(src):
    out = {}
    try:
        db = src.messages_db()
        out["messages"] = _count(db, "select count(*) from message where coalesce(associated_message_type,0)=0") \
            if _count(db, "select count(*) from pragma_table_info('message') where name='associated_message_type'") else _count(db, "select count(*) from message")
        try:
            import messagekit
            st = messagekit.Store(db, {})
            out["conversations"] = sum(1 for c in st.chat_list() if c.get("count"))
        except Exception:
            out["conversations"] = _count(db, "select count(*) from chat")
        out["message_attachments"] = _count(db, "select count(*) from attachment")
        first = _count(db, "select min(date) from message where date > 0")
        last = _count(db, "select max(date) from message")
        f, l_ = backupkit.apple_time(first), backupkit.apple_time(last)
        out["messages_from"] = str(f.date()) if f else None
        out["messages_to"] = str(l_.date()) if l_ else None
    except sources.InputError:
        pass
    try:
        import notekit
        p, kind = src.notes_db()
        st = notekit.NoteStore(p, kind)
        out["notes"] = sum(1 for n in st.notes if not n["deleted"])
        out["locked_notes"] = sum(1 for n in st.notes if n["locked"] and not n["deleted"])
        out["notes_recently_deleted"] = sum(1 for n in st.notes if n["deleted"])
    except (sources.InputError, Exception):
        pass
    if src.kind == "backup":
        import extract
        s = extract.summarize(src.backup)
        out.update(photos_videos=s["photos"], voice_memos=s["voice_memos"], voicemails=s["voicemails"], files=s["files"],
                   files_missing=s["files"] - s["files_present"])
        ab = src.addressbook_db()
        if ab:
            out["contacts"] = _count(ab, "select count(*) from ABPerson")
        e = src.backup.find_any([("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")])
        if e:
            out["calls"] = _count(src.backup.materialize(e), "select count(*) from ZCALLRECORD")
    return out


def to_md(r):
    out = []
    if r["mode"] == "found":
        if not r["backups"]:
            out.append("No phone backups found in the usual folders (%s). Make one in Finder (Mac) or the Apple Devices app / iTunes (Windows), or give the folder." % ", ".join(r["looked_in"]) if r["looked_in"] else
                       "No phone backups found in the usual folders. Make one in Finder (Mac) or the Apple Devices app / iTunes (Windows), or give the folder.")
        else:
            out.append("**%d backups found**\n" % len(r["backups"]))
            out.append(common.md_table([[i + 1, b["device"], b["model"], b["ios"], b["date"], "yes" if b["encrypted"] else "no", b["size_gb"], b["folder"]]
                                        for i, b in enumerate(r["backups"])], ["#", "Device", "Model", "iOS", "Backup date", "Encrypted", "GB", "Folder"]))
    elif r["mode"] == "backup":
        b = r["backup"]
        out.append("**Backup of %s** (%s, iOS %s), made %s, %s\n" % (b["device"] or "a phone", b["model"], b["ios"], b["date"], "ENCRYPTED" if b["encrypted"] else "not encrypted"))
        if r.get("counts"):
            out.append(common.md_table([[k.replace("_", " "), v] for k, v in r["counts"].items() if v is not None], ["", ""]))
        if r.get("locked"):
            out.append("\nThis backup is encrypted. Give its password (set by the owner in Finder or iTunes, not the phone passcode) with --password-env VAR or --password-file FILE to read messages, notes and files.")
    elif r["mode"] == "database":
        out.append("**%s** (%s)\n" % (r["file"], r["kind"]))
        out.append(common.md_table([[k.replace("_", " "), v] for k, v in r["counts"].items() if v is not None], ["", ""]))
    for w in r.get("warnings", []):
        out.append("\n- Warning: " + w)
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sources.add_input_args(ap, "sms.db, chat.db, NoteStore.sqlite, an iCloud data download")
    a = ap.parse_args(argv)
    try:
        if a.input is None:
            roots = backupkit.default_backup_roots()
            found = [backup_card(b) for r in roots for b in backupkit.find_backups(r)]
            found.sort(key=lambda b: b["date"] or "", reverse=True)
            common.emit({"mode": "found", "backups": found, "looked_in": roots}, a.json, to_md)
            return 0
        p = os.path.expanduser(a.input)
        if a.input.lower() != "mac" and not os.path.exists(p):
            raise sources.InputError("%s doesn't exist" % a.input)
        # an iCloud data download: zips or folders without a backup inside
        has_db = os.path.isdir(p) and any(os.path.isfile(os.path.join(p, n)) for n in ("chat.db", "sms.db", "NoteStore.sqlite", "notes.sqlite"))
        if a.input.lower() != "mac" and not has_db and not backupkit.find_backups(p) and (os.path.isdir(p) or (zipfile.is_zipfile(p) and not _zip_has_backup(p))):
            import icloud
            return icloud.main([p] + (["--json"] if a.json else []))
        if a.input.lower() != "mac" and os.path.isdir(p):
            found = backupkit.find_backups(p)
            if len(found) > 1 and not a.backup:
                cards = sorted((backup_card(b) for b in found), key=lambda b: b["date"] or "", reverse=True)
                common.emit({"mode": "found", "backups": cards, "looked_in": [p]}, a.json, to_md)
                return 0
            if len(found) == 1:
                card = backup_card(found[0])
                if card["encrypted"] and sources.password_from_args(a) is None:
                    common.emit({"mode": "backup", "backup": card, "locked": True}, a.json, to_md)
                    return 0
        src = sources.Source(a)
        counts = counts_for(src)
        if src.kind == "backup":
            card = backup_card(src.path)
            warnings = list(src.warnings)
            if counts.get("files_missing"):
                warnings.append("%d files listed in the backup have no data (incomplete or partly copied backup)" % counts["files_missing"])
            common.emit({"mode": "backup", "backup": card, "counts": counts, "warnings": warnings}, a.json, to_md)
        else:
            common.emit({"mode": "database", "file": src.describe(), "kind": src.kind, "counts": counts, "warnings": src.warnings}, a.json, to_md)
        return 0
    except (sources.InputError, ValueError) as e:
        common.fail(str(e))


def _zip_has_backup(p):
    try:
        with zipfile.ZipFile(p) as z:
            return any(n.endswith(("Manifest.db", "Manifest.plist")) for n in z.namelist())
    except zipfile.BadZipFile:
        return False


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to cp1252, which can't print emoji
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
