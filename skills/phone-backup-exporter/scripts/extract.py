#!/usr/bin/env python3
"""Pull photos, contacts, call history, voicemail, voice memos, Safari history or any file out of a phone backup.

  extract.py BACKUP --list                      what's in the backup: counts per kind and the biggest apps
  extract.py BACKUP -o OUT --what photos        camera roll photos and videos (original files, dates kept)
  extract.py BACKUP -o OUT --what contacts      contacts.vcf (imports into any phone or Gmail) + contacts.csv
  extract.py BACKUP -o OUT --what calls         calls.csv: number, name, date, duration, incoming/outgoing/missed
  extract.py BACKUP -o OUT --what voicemail     voicemail audio named by date and caller + voicemail.csv
  extract.py BACKUP -o OUT --what voice-memos   Voice Memos recordings with their titles
  extract.py BACKUP -o OUT --what safari        safari-history.csv
  extract.py BACKUP -o OUT --what all-files     the whole backup as normal folders (decrypts an encrypted one)
  extract.py BACKUP -o OUT --path "*.sqlite" [--domain AppDomain-com.example]   matching files only

Several kinds at once: --what photos,contacts,calls. Messages and notes have their own scripts.
The backup is only read, never changed.
"""
import argparse
import datetime as dt
import fnmatch
import os
import re
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402
import messagekit  # noqa: E402
import sources  # noqa: E402
import tablekit  # noqa: E402
from backupkit import apple_time  # noqa: E402

KINDS = ["photos", "contacts", "calls", "voicemail", "voice-memos", "safari", "all-files"]
PHOTO_EXT = (".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".mov", ".mp4", ".m4v", ".dng", ".tif", ".tiff", ".webp", ".aae")


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sources.add_input_args(ap)
    ap.add_argument("--list", action="store_true", help="summarize what the backup holds (default when no -o)")
    ap.add_argument("--what", metavar="KINDS", help="comma list: " + ", ".join(KINDS))
    ap.add_argument("--path", action="append", metavar="GLOB", help="only files whose path matches (e.g. '*.sqlite', 'Library/SMS/*'); repeatable")
    ap.add_argument("--domain", action="append", metavar="NAME", help="only this domain (HomeDomain, CameraRollDomain, AppDomain-com.app.id...); prefix match")
    ap.add_argument("--include-edits", action="store_true", help="photos: also copy edited versions and .AAE edit files")
    ap.add_argument("-o", "--output", metavar="DIR", help="write into this folder")
    ap.add_argument("--overwrite", action="store_true", help="allow writing into a folder that already has files")
    ap.add_argument("--dry-run", action="store_true", help="count what would be copied without copying")
    ap.add_argument("--tz", help="time zone for dates in CSV files (default: this computer's)")
    return ap


def _human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0


def summarize(b):
    files = b.files()
    by_kind = Counter()
    apps = Counter()
    size_total = 0
    present = 0
    for e in files:
        sz = b.size(e)
        size_total += sz
        if b.has_data(e):
            present += 1
        d, p = e["domain"], e["path"]
        if _is_photo(d, p, False):
            by_kind["Photos and videos"] += 1
        if d.startswith("AppDomain-"):
            apps[d[len("AppDomain-"):]] += sz
    checks = [("Messages database", sources.SMS_PATHS), ("Notes database", sources.NOTES_PATHS),
              ("Contacts database", sources.ADDRESSBOOK_PATHS), ("Call history", [("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")]),
              ("Voicemail database", [("HomeDomain", "Library/Voicemail/voicemail.db")]),
              ("Safari history", [("HomeDomain", "Library/Safari/History.db"), ("AppDomain-com.apple.mobilesafari", "Library/Safari/History.db")]),
              ("WhatsApp chats", [("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite")])]
    found = {name: bool(b.find_any(c)) for name, c in checks}
    att = sum(1 for e in files if e["domain"] == "MediaDomain" and e["path"].startswith("Library/SMS/Attachments/"))
    memos = len(_memo_files(b))
    vm = sum(1 for e in files if e["domain"] == "HomeDomain" and e["path"].startswith("Library/Voicemail/") and e["path"].endswith(".amr"))
    return {"files": len(files), "files_present": present, "size": size_total, "photos": by_kind["Photos and videos"],
            "message_attachments": att, "voice_memos": memos, "voicemails": vm, "databases": found,
            "top_apps": [(k, v) for k, v in apps.most_common(12)], "domains": len({e["domain"] for e in files})}


def _is_photo(domain, path, include_edits):
    if domain != "CameraRollDomain":
        return False
    pl = path.lower()
    if not pl.endswith(PHOTO_EXT):
        return False
    if pl.endswith(".aae") and not include_edits:
        return False
    if pl.startswith("media/dcim/"):
        return "/.misc" not in pl
    if pl.startswith("media/photodata/cplassets/"):
        return True
    if include_edits and pl.startswith("media/photodata/mutations/") and "/adjustments/" not in pl:
        return True
    return False


def _memo_files(b):
    out = []
    for e in b.files():
        p = e["path"].lower()
        if e["domain"] == "MediaDomain" and p.startswith("media/recordings/") and p.endswith((".m4a", ".qta")):
            out.append(e)
        elif "voicememos" in e["domain"].lower() and p.endswith((".m4a", ".qta")):
            out.append(e)
    return out


def _copy(b, e, dest, stats, dry):
    if not b.has_data(e):
        stats["missing"] += 1
        stats.setdefault("missing_names", []).append("%s/%s" % (e["domain"], e["path"]))
        return None
    dest = common.unique_path(dest)
    if dry:
        stats["copied"] += 1
        stats["bytes"] += b.size(e)
        return dest
    n = b.copy_to(e, dest)
    t = b.mtime(e)
    if t:
        try:
            os.utime(dest, (t.timestamp(), t.timestamp()))
        except OSError:
            pass
    stats["copied"] += 1
    stats["bytes"] += n
    return dest


def _db(b, cands):
    e = b.find_any(cands)
    return b.materialize(e) if e else None


def _none(b, cands, what, hint=""):
    """Note for a database we couldn't read: absent, or listed with its data missing."""
    msg = sources.explain_missing(b, cands, what)
    return msg if "is listed" in msg else msg + hint


def do_photos(b, out, a, stats):
    n = 0
    for e in b.files():
        if _is_photo(e["domain"], e["path"], a.include_edits):
            rel = e["path"].split("/", 1)[1] if "/" in e["path"] else e["path"]
            rel = rel.replace("PhotoData/CPLAssets/", "iCloud-cache/")
            _copy(b, e, os.path.join(out, "Photos", *rel.split("/")), stats, a.dry_run)
            n += 1
    return {"photos_found": n}


VCARD_LABEL = re.compile(r"_\$!<(.+?)>!\$_")


def _label(s):
    if not s:
        return ""
    m = VCARD_LABEL.match(s)
    return (m.group(1) if m else s).lower()


def _vesc(s):
    return str(s).replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def do_contacts(b, out, a, stats):
    p = _db(b, sources.ADDRESSBOOK_PATHS)
    if not p:
        return {"contacts": 0, "note": _none(b, sources.ADDRESSBOOK_PATHS, "contacts database", " (contacts that sync with iCloud may not be in a backup)")}
    c = sqlite3.connect(p)
    cols = {r[1] for r in c.execute("pragma table_info(ABPerson)")}
    want = ["ROWID", "First", "Middle", "Last", "Prefix", "Suffix", "Nickname", "Organization", "Department", "JobTitle", "Note", "Birthday"]
    sel = [w if w in cols else "NULL" for w in want]
    people = [dict(zip(want, r)) for r in c.execute("select %s from ABPerson" % ", ".join(sel))]
    labels = {}
    try:
        labels = {r[0]: r[1] for r in c.execute("select ROWID, value from ABMultiValueLabel")}
    except sqlite3.Error:
        pass
    keys = {}
    try:
        keys = {r[0]: r[1] for r in c.execute("select ROWID, value from ABMultiValueEntryKey")}
    except sqlite3.Error:
        pass
    mv = {}
    for uid, rid, prop, lab, val in c.execute("select UID, record_id, property, label, value from ABMultiValue"):
        mv.setdefault(rid, []).append((uid, prop, _label(labels.get(lab)), val))
    entries = {}
    try:
        for parent, key, val in c.execute("select parent_id, key, value from ABMultiValueEntry"):
            entries.setdefault(parent, {})[keys.get(key, "")] = val
    except sqlite3.Error:
        pass
    cards = []
    rows = []
    for pp in people:
        name = " ".join(x for x in (pp["Prefix"], pp["First"], pp["Middle"], pp["Last"], pp["Suffix"]) if x) or pp["Organization"] or ""
        phones, emails, urls, addrs = [], [], [], []
        for uid, prop, lab, val in mv.get(pp["ROWID"], []):
            if prop == 3 and val:
                phones.append((lab, val))
            elif prop == 4 and val:
                emails.append((lab, val))
            elif prop == 22 and val:
                urls.append((lab, val))
            elif prop == 5:
                e = entries.get(uid, {})
                if e:
                    addrs.append((lab, e))
        if not name and not phones and not emails:
            continue
        v = ["BEGIN:VCARD", "VERSION:3.0", "N:%s;%s;%s;%s;%s" % tuple(_vesc(pp[k] or "") for k in ("Last", "First", "Middle", "Prefix", "Suffix")),
             "FN:%s" % _vesc(name or (phones[0][1] if phones else emails[0][1]))]
        if pp["Nickname"]:
            v.append("NICKNAME:%s" % _vesc(pp["Nickname"]))
        if pp["Organization"] or pp["Department"]:
            v.append("ORG:%s;%s" % (_vesc(pp["Organization"] or ""), _vesc(pp["Department"] or "")))
        if pp["JobTitle"]:
            v.append("TITLE:%s" % _vesc(pp["JobTitle"]))
        for lab, val in phones:
            v.append("TEL;TYPE=%s:%s" % ({"mobile": "CELL", "iphone": "CELL", "home": "HOME", "work": "WORK", "main": "MAIN"}.get(lab, "VOICE"), val))
        for lab, val in emails:
            v.append("EMAIL;TYPE=INTERNET%s:%s" % (";TYPE=HOME" if lab == "home" else (";TYPE=WORK" if lab == "work" else ""), val))
        for lab, val in urls:
            v.append("URL:%s" % val)
        for lab, e in addrs:
            v.append("ADR;TYPE=%s:;;%s;%s;%s;%s;%s" % ("WORK" if lab == "work" else "HOME", _vesc(e.get("Street", "")), _vesc(e.get("City", "")),
                                                       _vesc(e.get("State", "")), _vesc(e.get("ZIP", "")), _vesc(e.get("Country", ""))))
        bday = _bday(pp["Birthday"])
        if bday:
            v.append("BDAY:%s" % bday)
        if pp["Note"]:
            v.append("NOTE:%s" % _vesc(pp["Note"]))
        v.append("END:VCARD")
        cards.append("\r\n".join(v))
        rows.append([name, pp["Organization"] or "", "; ".join(x[1] for x in phones), "; ".join(x[1] for x in emails),
                     "; ".join(", ".join(x for x in (e.get("Street"), e.get("City"), e.get("State"), e.get("ZIP"), e.get("Country")) if x) for _l, e in addrs),
                     bday or "", pp["Note"] or ""])
    if not a.dry_run:
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "contacts.vcf"), "w", encoding="utf-8", newline="") as f:
            f.write("\r\n".join(cards) + "\r\n")
        tablekit.write_csv(os.path.join(out, "contacts.csv"), ["Name", "Company", "Phones", "Emails", "Addresses", "Birthday", "Note"], rows)
    return {"contacts": len(cards)}


def _bday(v):
    if v in (None, ""):
        return None
    try:
        d = apple_time(float(v))
        return d.date().isoformat() if d else None
    except (TypeError, ValueError):
        return None


def do_calls(b, out, a, stats, tz):
    cands = [("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")]
    p = _db(b, cands)
    if not p:
        return {"calls": 0, "note": _none(b, cands, "call history")}
    names = {}
    ab = _db(b, sources.ADDRESSBOOK_PATHS)
    if ab:
        try:
            names = messagekit.load_contacts(ab)
        except Exception:
            names = {}
    c = sqlite3.connect(p)
    cols = {r[1] for r in c.execute("pragma table_info(ZCALLRECORD)")}
    want = ["ZADDRESS", "ZNAME", "ZDATE", "ZDURATION", "ZORIGINATED", "ZANSWERED", "ZCALLTYPE", "ZSERVICE_PROVIDER", "ZLOCATION"]
    sel = [w if w in cols else "NULL" for w in want]
    rows = []
    for r in c.execute("select %s from ZCALLRECORD order by ZDATE" % ", ".join(sel)):
        d = dict(zip(want, r))
        addr = d["ZADDRESS"]
        if isinstance(addr, bytes):
            addr = addr.decode("utf-8", "replace")
        when = common.local(apple_time(d["ZDATE"]), tz)
        direction = "outgoing" if d["ZORIGINATED"] else ("incoming" if d["ZANSWERED"] else "missed")
        svc = d["ZSERVICE_PROVIDER"] or ""
        kind = {1: "phone", 8: "FaceTime video", 16: "FaceTime audio"}.get(d["ZCALLTYPE"], "phone")
        if "facetime" in svc.lower() and kind == "phone":
            kind = "FaceTime"
        dur = int(d["ZDURATION"] or 0)
        rows.append([when.replace(tzinfo=None) if when else None, addr or "", d["ZNAME"] or names.get(messagekit.norm_handle(addr), ""), direction, kind,
                     "%d:%02d:%02d" % (dur // 3600, dur // 60 % 60, dur % 60), dur, d["ZLOCATION"] or ""])
    if not a.dry_run:
        os.makedirs(out, exist_ok=True)
        tablekit.write_csv(os.path.join(out, "calls.csv"), ["Date", "Number", "Name", "Direction", "Type", "Duration", "Seconds", "Location"], rows)
    return {"calls": len(rows)}


def do_voicemail(b, out, a, stats, tz):
    vcands = [("HomeDomain", "Library/Voicemail/voicemail.db")]
    p = _db(b, vcands)
    rows = []
    info = {}
    if p:
        c = sqlite3.connect(p)
        cols = {r[1] for r in c.execute("pragma table_info(voicemail)")}
        sel = ["ROWID", "date", "sender" if "sender" in cols else "NULL", "duration" if "duration" in cols else "NULL",
               "trashed_date" if "trashed_date" in cols else "NULL"]
        for rid, date, sender, dur, trashed in c.execute("select %s from voicemail" % ", ".join(sel)):
            info[str(rid)] = (dt.datetime.fromtimestamp(date, dt.timezone.utc) if date else None, sender, dur, bool(trashed))
    n = 0
    for e in b.under("HomeDomain", "Library/Voicemail/"):
        if not e["path"].endswith(".amr"):
            continue
        rid = os.path.splitext(os.path.basename(e["path"]))[0]
        when, sender, dur, trashed = info.get(rid, (None, None, None, False))
        lw = common.local(when, tz)
        name = "%s %s%s.amr" % (lw.strftime("%Y-%m-%d %H.%M") if lw else rid, common.safe_name(sender or "unknown", "unknown", 40), " (deleted)" if trashed else "")
        dest = _copy(b, e, os.path.join(out, "Voicemail", name), stats, a.dry_run)
        if dest:
            n += 1
            rows.append([lw.replace(tzinfo=None) if lw else None, sender or "", dur or "", "yes" if trashed else "", os.path.basename(dest)])
    if rows and not a.dry_run:
        tablekit.write_csv(os.path.join(out, "Voicemail", "voicemail.csv"), ["Date", "From", "Seconds", "Deleted", "File"], rows)
    return {"voicemails": n}


def do_memos(b, out, a, stats, tz):
    titles = {}
    for cands in ([("MediaDomain", "Media/Recordings/CloudRecordings.db")],
                  [(e["domain"], e["path"]) for e in b.files() if e["path"].endswith("CloudRecordings.db")]):
        p = _db(b, cands)
        if p:
            try:
                c = sqlite3.connect(p)
                cols = {r[1] for r in c.execute("pragma table_info(ZCLOUDRECORDING)")}
                tcol = next((x for x in ("ZENCRYPTEDTITLE", "ZCUSTOMLABELFORSORTING", "ZCUSTOMLABEL") if x in cols), None)
                for path, title, date in c.execute("select ZPATH, %s, ZDATE from ZCLOUDRECORDING" % (tcol or "NULL")):
                    if path:
                        titles[os.path.basename(path)] = (title, apple_time(date))
            except sqlite3.Error:
                pass
            break
    n = 0
    for e in _memo_files(b):
        base = os.path.basename(e["path"])
        title, when = titles.get(base, (None, None))
        lw = common.local(when, tz)
        name = "%s%s%s" % ((lw.strftime("%Y-%m-%d ") if lw else ""), common.safe_name(title or os.path.splitext(base)[0], "memo", 80), os.path.splitext(base)[1])
        if _copy(b, e, os.path.join(out, "Voice Memos", name), stats, a.dry_run):
            n += 1
    return {"voice_memos": n}


def do_safari(b, out, a, stats, tz):
    cands = [("HomeDomain", "Library/Safari/History.db"), ("AppDomain-com.apple.mobilesafari", "Library/Safari/History.db")]
    p = _db(b, cands)
    if not p:
        return {"safari_visits": 0, "note": _none(b, cands, "Safari history")}
    c = sqlite3.connect(p)
    rows = []
    for t, url, title in c.execute("select v.visit_time, i.url, v.title from history_visits v join history_items i on i.id = v.history_item order by v.visit_time"):
        w = common.local(apple_time(t), tz)
        rows.append([w.replace(tzinfo=None) if w else None, title or "", url])
    if not a.dry_run:
        os.makedirs(out, exist_ok=True)
        tablekit.write_csv(os.path.join(out, "safari-history.csv"), ["Visited", "Title", "URL"], rows)
    return {"safari_visits": len(rows)}


def _safe_rel(p):
    parts = [common.safe_name(x, "_", 120) for x in p.split("/") if x not in ("", ".", "..")]
    return parts or ["_"]


def do_files(b, out, a, stats, everything):
    n = 0
    for e in b.files():
        if a.domain and not any(e["domain"].lower().startswith(d.lower()) for d in a.domain):
            continue
        if a.path and not any(fnmatch.fnmatch(e["path"], g) or fnmatch.fnmatch(os.path.basename(e["path"]), g) for g in a.path):
            continue
        if not everything and not a.domain and not a.path:
            continue
        if _copy(b, e, os.path.join(out, "Files" if not everything else "", common.safe_name(e["domain"], "domain", 120), *_safe_rel(e["path"])), stats, a.dry_run):
            n += 1
    return {"files": n}


def to_md(r):
    if r["mode"] == "list":
        s = r["summary"]
        out = ["**%s**\n" % r["source"],
               common.md_table([["Files", "%d (%s)" % (s["files"], _human(s["size"]))], ["Photos and videos", s["photos"]],
                                ["Message attachments", s["message_attachments"]], ["Voice memos", s["voice_memos"]], ["Voicemails", s["voicemails"]]]
                               + [[k, "yes" if v else "no"] for k, v in s["databases"].items()], ["", ""])]
        if s["files_present"] < s["files"]:
            out.append("\n- Warning: %d of %d files listed in Manifest.db have no data in the folder (incomplete or partly copied backup)." % (s["files"] - s["files_present"], s["files"]))
        if s["top_apps"]:
            out.append("\nBiggest apps: " + ", ".join("%s (%s)" % (k, _human(v)) for k, v in s["top_apps"]))
        return "\n".join(out)
    got = r["copied"] or any(v for k, v in r["results"].items() if not k.endswith("note") and isinstance(v, int))
    if not got:
        out = ["**Nothing to extract:** the backup had none of what you asked for, so nothing was written to `%s`.\n" % r["output"]]
    else:
        out = ["**Done:** %s into `%s`\n" % ("counted (dry run)" if r["dry_run"] else "copied", r["output"])]
    rows = [[k.replace("_", " "), v] for k, v in r["results"].items() if not k.endswith("note")]
    rows += [["files copied", r["copied"]], ["size", _human(r["bytes"])], ["missing from backup", r["missing"]]]
    out.append(common.md_table(rows, ["", ""]))
    for k, v in r["results"].items():
        if k.endswith("note"):
            out.append("\n- Note: " + v)
    for w in r.get("warnings", []):
        out.append("\n- Warning: " + w)
    return "\n".join(out)


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        tz = common.tz_from_arg(a.tz)
        src = sources.Source(a)
        if src.kind != "backup":
            raise sources.InputError("extract.py needs a phone backup folder (for a single database use messages.py or notes.py)")
        b = src.backup
        if not a.output or a.list:
            r = {"mode": "list", "source": src.describe(), "summary": summarize(b), "warnings": src.warnings}
            common.emit(r, a.json, to_md)
            return 0
        kinds = [k.strip().lower() for k in (a.what or "").split(",") if k.strip()]
        bad = [k for k in kinds if k not in KINDS]
        if bad:
            raise sources.InputError("unknown --what %s; choose from %s" % (", ".join(bad), ", ".join(KINDS)))
        if not kinds and not a.path and not a.domain:
            raise sources.InputError("say what to extract: --what photos,contacts,calls,voicemail,voice-memos,safari,all-files or --path/--domain")
        out = os.path.abspath(os.path.expanduser(a.output))
        if os.path.isdir(out) and os.listdir(out) and not a.overwrite and not a.dry_run:
            raise sources.InputError("%s already has files in it; pick a new folder or add --overwrite" % out)
        stats = {"copied": 0, "bytes": 0, "missing": 0}
        res = {}
        if "photos" in kinds:
            res.update(do_photos(b, out, a, stats))
        if "contacts" in kinds:
            res.update({("contacts_note" if k == "note" else k): v for k, v in do_contacts(b, out, a, stats).items()})
        if "calls" in kinds:
            res.update({("calls_note" if k == "note" else k): v for k, v in do_calls(b, out, a, stats, tz).items()})
        if "voicemail" in kinds:
            res.update(do_voicemail(b, out, a, stats, tz))
        if "voice-memos" in kinds:
            res.update(do_memos(b, out, a, stats, tz))
        if "safari" in kinds:
            res.update({("safari_note" if k == "note" else k): v for k, v in do_safari(b, out, a, stats, tz).items()})
        if "all-files" in kinds or a.path or a.domain:
            res.update(do_files(b, out, a, stats, "all-files" in kinds))
        warnings = list(src.warnings)
        if stats["missing"]:
            names = stats.pop("missing_names", [])
            warnings.append("%d files are listed in the backup but their data is missing (incomplete backup), for example: %s"
                            % (stats["missing"], ", ".join(names[:5]) + (" and %d more" % (len(names) - 5) if len(names) > 5 else "")))
        stats.pop("missing_names", None)
        r = {"mode": "extract", "output": out, "dry_run": a.dry_run, "results": res, **stats, "warnings": warnings}
        common.emit(r, a.json, to_md)
        return 0
    except (sources.InputError, ValueError) as e:
        common.fail(str(e))


if __name__ == "__main__":
    sys.exit(main())
