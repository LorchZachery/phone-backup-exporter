#!/usr/bin/env python3
"""Sort out a "Get a copy of your data" download from the privacy site (the iCloud data download).

The download comes as many zip parts (iCloud Photos Part 1 of 9.zip ...). This script reads them
in place, without unzipping by hand.

  icloud.py DOWNLOAD_FOLDER                      what's inside: kinds of data, files, sizes, parts
  icloud.py DOWNLOAD_FOLDER --photos -o OUT      every photo and video from all parts in one library,
                                                 Photos/YEAR/MONTH, file dates restored from
                                                 "Photo Details.csv", albums rebuilt as folders
  icloud.py DOWNLOAD_FOLDER --notes -o OUT       the exported notes in one folder with an index page
  icloud.py DOWNLOAD_FOLDER --merge -o OUT       all parts merged into one ordinary folder tree
  icloud.py DOWNLOAD_FOLDER --merge --category "iCloud Drive" -o OUT   one kind only

Input: the folder holding the downloaded zips (or one zip, or an already unzipped folder).
Nothing in the input is changed. Markdown by default, --json for JSON.
"""
import argparse
import csv
import datetime as dt
import html
import io
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402

MEDIA_EXT = (".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".mov", ".mp4", ".m4v", ".dng", ".tif", ".tiff", ".webp", ".avi", ".3gp", ".cr2", ".nef", ".arw")
NOTE_EXT = (".txt", ".html", ".htm", ".md", ".rtf", ".pdf")


class Item:
    __slots__ = ("container", "name", "size", "zf", "path")

    def __init__(self, container, name, size, zf=None, path=None):
        self.container, self.name, self.size, self.zf, self.path = container, name, size, zf, path

    def open(self):
        return self.zf.open(self.name) if self.zf else open(self.path, "rb")

    def copy_to(self, dest):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with self.open() as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)


_TMP = []


def _spool(zf, info):
    """Copy a zip stored inside a zip to a temp file (deleted at exit), so it's read from disk whatever its size."""
    if not _TMP:
        import backupkit
        _TMP.append(backupkit.make_tmp())
    fd, p = tempfile.mkstemp(suffix=".zip", dir=_TMP[0])
    with os.fdopen(fd, "wb") as out, zf.open(info) as src:
        shutil.copyfileobj(src, out, 1 << 20)
    return p


def scan(inp):
    """All files across every zip part and loose folder, with names relative to the export root."""
    inp = os.path.abspath(os.path.expanduser(inp))
    items = []
    parts = []
    bad = []

    def add_zip(p):
        try:
            zf = zipfile.ZipFile(p)
        except (zipfile.BadZipFile, OSError) as e:
            bad.append("%s (%s)" % (os.path.basename(p), e))
            return
        parts.append(os.path.basename(p))
        for i in zf.infolist():
            if i.is_dir() or "__MACOSX/" in i.filename or os.path.basename(i.filename).startswith("._"):
                continue
            if i.filename.lower().endswith(".zip"):  # nested zip parts
                try:
                    inner = zipfile.ZipFile(_spool(zf, i))
                except (zipfile.BadZipFile, OSError):
                    inner = None
                if inner:
                    parts.append(os.path.basename(i.filename))
                    for j in inner.infolist():
                        if not j.is_dir() and "__MACOSX/" not in j.filename:
                            items.append(Item(os.path.basename(i.filename), j.filename, j.file_size, zf=inner))
                    continue
            items.append(Item(os.path.basename(p), i.filename, i.file_size, zf=zf))

    if os.path.isfile(inp):
        if not zipfile.is_zipfile(inp):
            raise ValueError("%s is not a zip file or folder" % inp)
        add_zip(inp)
    elif os.path.isdir(inp):
        for dp, dn, fns in os.walk(inp):
            dn[:] = [d for d in dn if d != "__MACOSX" and not os.path.exists(os.path.join(dp, d, common.MARKER))]  # skip earlier exports
            for fn in sorted(fns):
                p = os.path.join(dp, fn)
                if fn.startswith("._") or fn == ".DS_Store":
                    continue
                if fn.lower().endswith(".zip"):
                    add_zip(p)
                else:
                    items.append(Item("(folder)", os.path.relpath(p, inp).replace(os.sep, "/"), os.path.getsize(p), path=p))
    else:
        raise ValueError("%s doesn't exist" % inp)
    return items, parts, bad


def category(name):
    parts = [p for p in name.split("/") if p]
    for p in parts[:3]:
        pl = p.lower()
        if pl.startswith(("icloud ", "apple ", "game center", "wallet", "other data", "apple media", "itunes", "app store", "marketing")):
            return re.sub(r"\s+part\s+\d+(\s+of\s+\d+)?$", "", p, flags=re.I)
    return parts[0] if len(parts) > 1 else "(top level)"


def inventory(items):
    cats = defaultdict(lambda: {"files": 0, "size": 0, "kinds": Counter()})
    for it in items:
        c = cats[category(it.name)]
        c["files"] += 1
        c["size"] += it.size
        ext = os.path.splitext(it.name.lower())[1] or "(none)"
        c["kinds"][ext] += 1
    return {k: {"files": v["files"], "size": v["size"], "top_types": v["kinds"].most_common(5)} for k, v in sorted(cats.items())}


DATE_RE = re.compile(r"(?:\w+,?\s+)?(\w+)\s+(\d{1,2}),\s*(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?\s*([A-Z]{2,5}|[+-]\d{2}:?\d{2})?", re.I)
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september",
                                       "october", "november", "december"], 1)}


def parse_icloud_date(s):
    """'Saturday December 12,2020 8:11 AM GMT' (and ISO forms) -> aware datetime or None."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        pass
    m = DATE_RE.search(s)
    if not m:
        return None
    mon = MONTHS.get(m.group(1).lower()) or next((v for k, v in MONTHS.items() if k.startswith(m.group(1).lower()[:3])), None)
    if not mon:
        return None
    h = int(m.group(4))
    ap = (m.group(7) or "").upper()
    if ap == "PM" and h < 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    tzs = (m.group(8) or "GMT").upper()
    tz = dt.timezone.utc
    mm = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", tzs)
    if mm:
        off = int(mm.group(2)) * 60 + int(mm.group(3))
        tz = dt.timezone(dt.timedelta(minutes=off if mm.group(1) == "+" else -off))
    try:
        return dt.datetime(int(m.group(3)), mon, int(m.group(2)), h, int(m.group(5)), int(m.group(6) or 0), tzinfo=tz)
    except ValueError:
        return None


def _read_csv(it):
    with it.open() as f:
        raw = f.read()
    txt = raw.decode("utf-8-sig", "replace")
    return list(csv.DictReader(io.StringIO(txt)))


def photos(items, out, a):
    media = [it for it in items if it.name.lower().endswith(MEDIA_EXT)]
    details = [it for it in items if re.search(r"photo details.*\.csv$", it.name, re.I)]
    album_csvs = [it for it in items if re.search(r"(^|/)albums/[^/]+\.csv$", it.name, re.I)]
    meta = {}
    meta_dir = defaultdict(dict)
    for d in details:
        folder = d.name.rsplit("/", 1)[0] if "/" in d.name else ""
        for row in _read_csv(d):
            name = (row.get("imgName") or row.get("imageName") or "").strip()
            if not name:
                continue
            rec = {"date": parse_icloud_date(row.get("originalCreationDate")), "imported": parse_icloud_date(row.get("importDate")),
                   "favorite": (row.get("favorite") or "").lower() == "yes", "hidden": (row.get("hidden") or "").lower() == "yes",
                   "deleted": (row.get("deleted") or "").lower() == "yes", "checksum": row.get("fileChecksum")}
            meta_dir[(d.container, folder)][name] = rec
            meta.setdefault(name, []).append(rec)
    albums = defaultdict(list)
    for ac in album_csvs:
        al = os.path.splitext(ac.name.rsplit("/", 1)[-1])[0]
        for row in _read_csv(ac):
            n = (row.get("imgName") or row.get("imageName") or row.get("Images") or "").strip()
            if n:
                albums[al].append(n)
    stats = Counter()
    placed = {}
    rows = []
    seen_names = Counter(os.path.basename(it.name) for it in media)
    for it in media:
        base = os.path.basename(it.name)
        folder = it.name.rsplit("/", 1)[0] if "/" in it.name else ""
        rec = meta_dir.get((it.container, folder), {}).get(base)
        if rec is None:
            cands = meta.get(base) or []
            rec = cands[0] if len(cands) == 1 else None
            if len(cands) > 1:
                stats["ambiguous"] += 1
        when = rec["date"] if rec and rec["date"] else None
        if rec and rec["deleted"] and not a.include_deleted:
            stats["skipped_recently_deleted"] += 1
            continue
        deleted = bool(rec and rec["deleted"])
        if deleted:
            sub = ["Recently Deleted"]
            stats["recently_deleted_kept"] = stats.get("recently_deleted_kept", 0) + 1
            if when:
                stats["dated"] += 1
        elif when:
            lw = common.local(when, a._tz)
            sub = ["Photos", "%04d" % lw.year, "%02d" % lw.month] if a.layout == "year-month" else (["Photos", "%04d" % lw.year] if a.layout == "year" else ["Photos"])
            stats["dated"] += 1
        else:
            sub = ["Photos", "No date"] if a.layout != "flat" else ["Photos"]
            stats["no_date"] += 1
        dest = common.unique_path(os.path.join(out, *sub, common.safe_name(base, "photo", 150)))
        if not a.dry_run:
            it.copy_to(dest)
            if when:
                try:
                    os.utime(dest, (when.timestamp(), when.timestamp()))
                except OSError:
                    pass
        stats["copied"] += 1
        stats["bytes"] += it.size
        if seen_names[base] > 1:
            stats["same_name_kept_apart"] += 1
        placed.setdefault(base, dest)
        lw = common.local(when, a._tz) if when else None
        rows.append([base, lw.replace(tzinfo=None) if lw else None, "yes" if rec and rec["favorite"] else "", "yes" if rec and rec["hidden"] else "",
                     "yes" if deleted else "", os.path.relpath(dest, out), it.container])
    album_stats = {}
    if albums and not a.no_albums:
        for al, names in albums.items():
            n_ok = 0
            for n in names:
                src = placed.get(n)
                if not src:
                    continue
                dest = common.unique_path(os.path.join(out, "Albums", common.safe_name(al, "Album", 80), os.path.basename(src)))
                if not a.dry_run:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    try:
                        os.link(src, dest)  # hard link: no extra space
                    except OSError:
                        shutil.copy2(src, dest)
                n_ok += 1
            album_stats[al] = {"listed": len(names), "placed": n_ok}
    if not a.dry_run and rows:
        import tablekit
        tablekit.write_csv(os.path.join(out, "photos.csv"), ["File", "Date taken", "Favorite", "Hidden", "Deleted", "Saved as", "From part"], rows)
    return {"media_files": len(media), "detail_files": len(details), **stats, "albums": album_stats}


def notes(items, out, a):
    picked = [it for it in items if "notes" in category(it.name).lower() and not it.name.lower().endswith(".csv")]
    entries = []
    for it in picked:
        rel = it.name.split("/", 1)[1] if "/" in it.name else it.name
        dest = os.path.join(out, "Notes", *[common.safe_name(p, "_", 120) for p in rel.split("/")])
        if not a.dry_run:
            it.copy_to(dest)
        if it.name.lower().endswith(NOTE_EXT):
            text = ""
            if it.name.lower().endswith((".txt", ".md")):
                with it.open() as f:
                    text = f.read(400).decode("utf-8", "replace")
            entries.append((os.path.relpath(dest, out), os.path.splitext(os.path.basename(dest))[0], text))
    if entries and not a.dry_run:
        lis = "".join('<li><a href="%s">%s</a><div style="color:#666;font-size:13px">%s</div></li>' % (
            html.escape(e[0].replace(os.sep, "/").replace("#", "%23"), quote=True), html.escape(e[1]), html.escape(e[2][:200])) for e in sorted(entries, key=lambda x: x[1].lower()))
        with open(os.path.join(out, "notes-index.html"), "w", encoding="utf-8") as f:
            f.write('<!DOCTYPE html><meta charset="utf-8"><title>Notes</title><body style="font:15px sans-serif;max-width:800px;margin:20px auto"><h1>Notes (%d)</h1><ul>%s</ul>' % (len(entries), lis))
    return {"note_files": len(entries), "files_copied": len(picked)}


def merge(items, out, a):
    n = 0
    size = 0
    for it in items:
        if a.category and category(it.name).lower() != a.category.lower():
            continue
        parts = [p for p in it.name.split("/") if p not in ("", ".", "..")]
        if parts:
            parts[0] = re.sub(r"\s+part\s+\d+(\s+of\s+\d+)?$", "", parts[0], flags=re.I)
        dest = os.path.join(out, *[common.safe_name(p, "_", 150) for p in parts])
        if os.path.exists(dest):
            dest = common.unique_path(dest)
        if not a.dry_run:
            it.copy_to(dest)
        n += 1
        size += it.size
    return {"files_copied": n, "bytes": size}


def to_md(r):
    out = []
    if r["mode"] == "inventory":
        out.append("**%d files, %s, in %d zip parts**\n" % (r["files"], common.human(r["size"]), len(r["parts"])))
        out.append(common.md_table([[k, v["files"], common.human(v["size"]), ", ".join("%s %d" % t for t in v["top_types"])] for k, v in r["categories"].items()],
                                   ["Kind of data", "Files", "Size", "Main file types"]))
        hints = []
        cats = " ".join(r["categories"]).lower()
        if "photos" in cats:
            hints.append("Photos: `--photos -o OUT` builds one dated library from every part.")
        if "notes" in cats:
            hints.append("Notes: `--notes -o OUT`.")
        if "contacts" in cats:
            hints.append("Contacts are .vcf files: they import into any phone, Gmail or Outlook.")
        if "calendar" in cats:
            hints.append("Calendars are .ics files: they import into Google Calendar or Outlook.")
        if "mail" in cats:
            hints.append("Mail is in .mbox files: open them with an mbox viewer.")
        if hints:
            out.append("\n" + "\n".join("- " + h for h in hints))
    else:
        out.append("**Done:** %s into `%s`\n" % ("counted (dry run)" if r["dry_run"] else "copied", r["output"]))
        rows = [[k.replace("_", " "), common.human(v) if k == "bytes" else v] for k, v in r["result"].items() if k != "albums"]
        out.append(common.md_table(rows, ["", ""]))
        if r["result"].get("albums"):
            out.append("\nAlbums: " + ", ".join("%s (%d of %d)" % (k, v["placed"], v["listed"]) for k, v in r["result"]["albums"].items()))
    for w in r.get("warnings", []):
        out.append("\n- Warning: " + w)
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="+", help="folder with the downloaded zip parts, the zip parts themselves, or an unzipped folder")
    ap.add_argument("--photos", action="store_true", help="build one photo library from every part, dates restored")
    ap.add_argument("--notes", action="store_true", help="collect the exported notes")
    ap.add_argument("--merge", action="store_true", help="merge every part into one folder tree")
    ap.add_argument("--category", help="with --merge: only this kind of data (a name from the inventory)")
    ap.add_argument("--layout", choices=["year-month", "year", "flat"], default="year-month", help="photo folders (default year-month)")
    ap.add_argument("--no-albums", action="store_true", help="don't rebuild albums as folders")
    ap.add_argument("--include-deleted", action="store_true", help="also copy photos marked Recently Deleted (into a Recently Deleted folder)")
    ap.add_argument("-o", "--output", metavar="DIR")
    ap.add_argument("--overwrite", action="store_true", help="replace an earlier export in this folder (only folders this tool made are emptied)")
    ap.add_argument("--dry-run", action="store_true", help="count without copying")
    ap.add_argument("--tz", help="time zone for photo folders (default: this computer's)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        a._tz = common.tz_from_arg(a.tz)
        items, parts, bad = [], [], []
        for inp in a.input:
            i_, p_, b_ = scan(inp)
            items += i_
            parts += p_
            bad += b_
        warnings = ["can't open %s" % b for b in bad]
        if not items:
            raise ValueError("no files found in %s" % ", ".join(a.input))
        nums = sorted({(int(m.group(1)), int(m.group(2))) for p in parts for m in [re.search(r"part\s+(\d+)\s+of\s+(\d+)", p, re.I)] if m})
        if nums:
            for total in {t for _, t in nums}:
                have = {n for n, t in nums if t == total}
                miss = sorted(set(range(1, total + 1)) - have)
                if miss and len({t for _, t in nums}) == 1:
                    warnings.append("%s of %d %s missing: download %s too, or those files won't be included"
                                    % (("part " if len(miss) == 1 else "parts ") + ", ".join(map(str, miss)), total, "is" if len(miss) == 1 else "are", "it" if len(miss) == 1 else "them"))
        if not (a.photos or a.notes or a.merge):
            r = {"mode": "inventory", "files": len(items), "size": sum(i.size for i in items), "parts": parts,
                 "categories": inventory(items), "warnings": warnings}
            common.emit(r, a.json, to_md)
            return 0
        if not a.output:
            raise ValueError("give an output folder with -o")
        out = os.path.abspath(os.path.expanduser(a.output))
        if not a.dry_run:
            common.prepare_output(out, a.overwrite)
        res = {}
        if a.photos:
            res.update(photos(items, out, a))
            if res.get("media_files") and not res.get("detail_files"):
                warnings.append("no Photo Details.csv found, so file dates weren't restored (photos keep their own EXIF dates)")
            if res.get("no_date"):
                warnings.append("%d %s no date in Photo Details.csv; %s in Photos/No date" % (res["no_date"], "photo has" if res["no_date"] == 1 else "photos have", "it's" if res["no_date"] == 1 else "they're"))
        if a.notes:
            res.update(notes(items, out, a))
            if not res.get("note_files"):
                warnings.append("no notes found: the download may not include Notes (pick iCloud Notes when requesting it)")
        if a.merge:
            res.update(merge(items, out, a))
        r = {"mode": "done", "output": out, "dry_run": a.dry_run, "result": res, "warnings": warnings}
        common.emit(r, a.json, to_md)
        return 0
    except ValueError as e:
        common.fail(str(e))


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to cp1252, which can't print emoji
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
