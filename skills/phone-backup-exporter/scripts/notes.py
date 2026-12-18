#!/usr/bin/env python3
"""List, search and export notes from a phone backup, a Mac, or a Notes database file.

  notes.py BACKUP                       list notes with folder, dates and size
  notes.py BACKUP --search "words"      find notes (title and text; "exact phrase"; -word)
  notes.py BACKUP --show TITLE          print one note as markdown
  notes.py BACKUP -o OUT                export every note: Markdown (Obsidian-friendly) in folders,
                                        index.html + one HTML page per note, notes.csv, attachments

Reads checklists, headings, lists, links, bold/italic, tables, images, scans, drawings (as images),
hashtags and the old iOS 8 notes.sqlite. Locked notes need --notes-password-env or --notes-password-file.
Input: a backup folder (encrypted ones need the backup password), NoteStore.sqlite, notes.sqlite, or 'mac'.
"""
import argparse
import html
import json
import os
import re
import shlex
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402
import notekit as nk  # noqa: E402
import sources  # noqa: E402
import tablekit  # noqa: E402

NOTES_DOMAIN = "AppDomainGroup-group.com.apple.notes"


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sources.add_input_args(ap, "NoteStore.sqlite, notes.sqlite")
    ap.add_argument("--search", help='words that must all appear in the title or text; "exact phrase" and -exclude work')
    ap.add_argument("--folder", action="append", metavar="NAME", help="only this folder (and its subfolders); repeatable")
    ap.add_argument("--show", metavar="TITLE", help="print the note whose title matches (or its number from the list)")
    ap.add_argument("--include-deleted", action="store_true", help="also include notes in Recently Deleted")
    ap.add_argument("--notes-password-env", metavar="VAR", help="environment variable holding the password for locked notes")
    ap.add_argument("--notes-password-file", metavar="FILE", help="file whose first line is the password for locked notes")
    ap.add_argument("-o", "--output", metavar="DIR", help="export into this new folder")
    ap.add_argument("--overwrite", action="store_true", help="replace an earlier export in this folder (only folders this tool made are emptied)")
    ap.add_argument("--only", metavar="LIST", help="comma list of outputs: md, html, txt, csv, json, attachments (default md,html,csv,attachments)")
    ap.add_argument("--flat", action="store_true", help="put every note in one folder instead of one folder per Notes folder")
    ap.add_argument("--limit", type=int, default=100, help="most notes to list (default 100; 0 = all)")
    ap.add_argument("--tz", help="time zone for dates (default: this computer's)")
    return ap


def _notes_password(a):
    if a.notes_password_env:
        return os.environ.get(a.notes_password_env)
    if a.notes_password_file:
        with open(os.path.expanduser(a.notes_password_file), encoding="utf-8") as f:
            return f.readline().rstrip("\r\n")
    return os.environ.get("NOTES_PASSWORD")


class Media:
    """Find attachment files for a note store opened from a backup, a folder, or this Mac."""

    def __init__(self, src, store):
        self.src = src
        self.store = store
        self.root = src.notes_media_root
        self._index = None

    def _walk(self):
        if self._index is None:
            self._index = {}
            if self.src.kind == "backup":
                for e in self.src.backup.under(NOTES_DOMAIN, "Accounts/"):
                    parts = e["path"].split("/")
                    if self.src.backup.has_data(e):
                        for p in parts[2:-1]:
                            self._index.setdefault(p, []).append(("backup", e, parts[-1]))
                        self._index.setdefault(os.path.splitext(parts[-1])[0], []).append(("backup", e, parts[-1]))
            elif self.root:
                base = os.path.join(self.root, "Accounts")
                if os.path.isdir(base):
                    for dp, _dn, fns in os.walk(base):
                        rel = os.path.relpath(dp, base).split(os.sep)
                        for fn in fns:
                            for p in rel[1:]:
                                self._index.setdefault(p, []).append(("file", os.path.join(dp, fn), fn))
                            self._index.setdefault(os.path.splitext(fn)[0], []).append(("file", os.path.join(dp, fn), fn))
        return self._index

    def lookup(self, ident, filename=None):
        hits = self._walk().get(ident) or []
        if filename:
            for h in hits:
                if h[2] == filename:
                    return h
        for h in hits:
            if not h[2].startswith("."):
                return h
        return None

    def copy(self, hit, dest):
        if hit[0] == "backup":
            self.src.backup.copy_to(hit[1], dest)
        else:
            shutil.copyfile(hit[1], dest)


def _match_terms(q):
    if not q:
        return [], []
    try:
        toks = shlex.split(q)
    except ValueError:
        toks = q.split()
    must = [t.lower() for t in toks if not (t.startswith("-") and len(t) > 1)]
    neg = [t[1:].lower() for t in toks if t.startswith("-") and len(t) > 1]
    return must, neg


def load(a, src):
    path, kind = src.notes_db()
    try:
        store = nk.NoteStore(path, kind)
    except Exception as e:
        raise sources.InputError("can't read the Notes database: %s" % e)
    pw = _notes_password(a)
    notes = []
    stats = {"locked": 0, "unlocked": 0, "deleted_skipped": 0, "failed": 0, "wrong_password": 0}
    for n in store.notes:
        if n["deleted"] and not a.include_deleted:
            stats["deleted_skipped"] += 1
            continue
        if a.folder:
            fl = n["folder"].lower()
            if not any(fl == f.lower() or fl.startswith(f.lower() + "/") or fl.endswith("/" + f.lower()) for f in a.folder):
                continue
        n = dict(n)
        if store.legacy:
            n["text"] = nk.html_to_text(n["html_body"])
            n["runs"] = None
        else:
            try:
                n["text"], n["runs"] = store.body(n, pw)
                if n["locked"]:
                    stats["unlocked"] += 1
            except nk.LockedNote:
                stats["locked"] += 1
                n["text"], n["runs"] = None, None
            except Exception as e:  # damaged or wrong password
                if n["locked"] and type(e).__name__ == "WrongPassword":
                    stats["wrong_password"] += 1
                    n["wrong_password"] = True
                elif n["locked"]:
                    stats["locked"] += 1
                else:
                    stats["failed"] += 1
                n["text"], n["runs"] = None, None
                n["error"] = str(e)
        if not n["title"] and n.get("text"):
            n["title"] = n["text"].strip().split("\n", 1)[0][:80]
        notes.append(n)
    if a.folder and not notes:
        names = sorted({n["folder"] for n in store.notes})
        raise sources.InputError("no folder matches %s. Folders: %s" % (", ".join(a.folder), ", ".join(names)))
    return store, notes, stats


def _attach_factory(store, media, note_dir, att_rel_base, copied, stats, want_files):
    def attach(run):
        ident = run.get("attachment")
        uti = run.get("uti") or ""
        if store.legacy or not ident:
            return None
        obj = store.attachment(ident) or {}
        v = store._val
        uti = uti or v(obj, "ZTYPEUTI") or ""
        if "inlinetextattachment" in uti:
            return {"kind": "inline", "text": v(obj, "ZALTTEXT") or ""}
        if uti == "com.apple.notes.table":
            data = v(obj, "ZMERGEABLEDATA")
            try:
                return {"kind": "table", "table": nk.parse_table(data) if data else []}
            except Exception:
                return {"kind": "file", "text": "table (couldn't be read)"}
        if uti == "public.url":
            url = v(obj, "ZURLSTRING")
            return {"kind": "link", "href": url, "text": v(obj, "ZTITLE") or url or "link"}
        media_obj = store.objects.get(v(obj, "ZMEDIA")) or {}
        filename = v(media_obj, "ZFILENAME")
        mid = v(media_obj, "ZIDENTIFIER")
        label = filename or v(obj, "ZTITLE") or nk._uti_label(uti)
        hit = media.lookup(mid, filename) if mid else None
        if not hit:
            hit = media.lookup(ident)  # drawings, scans: fallback / preview images
            if hit:
                label = (v(obj, "ZTITLE") or nk._uti_label(uti)) + os.path.splitext(hit[2])[1]
        if not hit:
            if ident not in copied:
                copied[ident] = None
                stats["attachments_missing"] += 1
            return {"kind": "file", "text": label}
        if not want_files:
            return {"kind": "file", "text": label}
        key = (hit[0], hit[1]["id"] if isinstance(hit[1], dict) and "id" in hit[1] else str(hit[1]))
        if key not in copied:
            os.makedirs(note_dir, exist_ok=True)
            dest = common.unique_path(os.path.join(note_dir, common.safe_name(label, "attachment", 120)))
            try:
                media.copy(hit, dest)
                stats["attachments_copied"] += 1
                copied[key] = att_rel_base + "/" + os.path.basename(dest)
            except Exception:
                stats["attachments_missing"] += 1
                copied[key] = None
        href = copied[key]
        ext = os.path.splitext(label.lower())[1]
        return {"kind": "file", "text": label, "href": href, "image": ext in nk.IMAGE_EXT or "image" in uti or "jpeg" in uti or "png" in uti,
                "audio": ext in nk.AUDIO_EXT, "video": ext in nk.VIDEO_EXT}
    return attach


CSS = ("body{font:16px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;max-width:780px;margin:24px auto;padding:0 16px;color:#1d1d1f}"
       "h1{font-size:26px}h2{font-size:21px}h3{font-size:18px}.meta{color:#888;font-size:13px;margin-bottom:18px}img,video{max-width:100%;border-radius:6px}"
       "ul.checklist{list-style:none;padding-left:1.2em}.box{font-size:18px}li.checked{color:#888;text-decoration:line-through}"
       "pre{background:#f5f5f7;padding:10px;border-radius:6px;white-space:pre-wrap}blockquote{border-left:3px solid #ccc;margin:0;padding-left:12px;color:#555}"
       "table.note-table{border-collapse:collapse;margin:8px 0}table.note-table td{border:1px solid #ccc;padding:4px 8px;vertical-align:top}.missing{color:#a00}")


def export(a, src, store, notes, stats, tz):
    out = os.path.abspath(os.path.expanduser(a.output))
    common.prepare_output(out, a.overwrite, sources.InputError)
    os.makedirs(out, exist_ok=True)
    only = {x.strip().lower() for x in a.only.split(",")} if a.only else {"md", "html", "csv", "attachments"}
    media = Media(src, store)
    stats.update(attachments_copied=0, attachments_missing=0, exported=0)
    rows = []
    index = []
    used = set()
    jdata = []
    for n in notes:
        folder = "" if a.flat else "/".join(common.safe_name(p, "Notes", 60) for p in n["folder"].split("/"))
        if n.get("deleted"):
            folder = "Recently Deleted" if not a.flat else ""
        base = common.safe_name(n["title"] or "Untitled", "Untitled", 70)
        name = base
        k = 2
        while (folder + "/" + name).lower() in used:
            name = "%s (%d)" % (base, k)
            k += 1
        used.add((folder + "/" + name).lower())
        ndir = os.path.join(out, *(folder.split("/") if folder else []))
        os.makedirs(ndir, exist_ok=True)
        cre = common.local(n["created"], tz)
        mod = common.local(n["modified"], tz)
        meta = "Folder: %s \u00b7 Created %s \u00b7 Modified %s" % (n["folder"], cre.strftime("%Y-%m-%d %H:%M") if cre else "?", mod.strftime("%Y-%m-%d %H:%M") if mod else "?")
        copied = {}
        att_dir = os.path.join(ndir, "attachments", name)
        attach = _attach_factory(store, media, att_dir, "attachments/" + name, copied, stats, "attachments" in only)
        if n.get("text") is None:
            if n.get("wrong_password"):
                body_md = "*This note is locked and the notes password given didn't open it.*\n"
            elif n["locked"]:
                body_md = "*This note is locked. Run again with the notes password to export it.*\n"
            else:
                body_md = "*This note couldn't be read.*\n"
            body_html = "<p><i>%s</i></p>" % html.escape(body_md.strip("*\n"))
            body_txt = body_md.strip("*\n") + "\n"
        elif n["runs"] is None:
            body_txt = n["text"]
            body_md = n["text"]
            body_html = n.get("html_body") or "<pre>%s</pre>" % html.escape(n["text"])
            body_html = re.sub(r"(?is)<(script|style).*?</\1>", "", body_html)
        else:
            body_md = nk.render(n["text"], n["runs"], attach, "md")
            body_html = nk.render(n["text"], n["runs"], attach, "html")
            body_txt = nk.render(n["text"], n["runs"], attach, "txt")
        if "md" in only:
            fm = "---\ntitle: %s\nfolder: %s\ncreated: %s\nmodified: %s\n%s---\n\n" % (
                json.dumps(n["title"], ensure_ascii=False), json.dumps(n["folder"], ensure_ascii=False),
                cre.isoformat(timespec="seconds") if cre else "", mod.isoformat(timespec="seconds") if mod else "",
                "pinned: true\n" if n.get("pinned") else "")
            p = os.path.join(ndir, name + ".md")
            with open(p, "w", encoding="utf-8") as f:
                f.write(fm + body_md)
            _set_times(p, n)
        if "html" in only:
            p = os.path.join(ndir, name + ".html")
            with open(p, "w", encoding="utf-8") as f:
                f.write('<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head><body><div class="meta">%s</div>%s</body></html>'
                        % (html.escape(n["title"]), CSS, html.escape(meta), body_html))
            _set_times(p, n)
        if "txt" in only:
            p = os.path.join(ndir, name + ".txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write(body_txt)
            _set_times(p, n)
        rel = (folder + "/" if folder else "") + name
        index.append((rel, n, cre, mod))
        rows.append([n["title"], n["folder"], cre.replace(tzinfo=None) if cre else None, mod.replace(tzinfo=None) if mod else None,
                     "locked" if n["locked"] and n.get("text") is None else ("deleted" if n.get("deleted") else ""),
                     (n.get("text") or "").replace("\ufffc", "").strip()[:32000]])
        jdata.append({"title": n["title"], "folder": n["folder"], "created": cre, "modified": mod, "locked": n["locked"],
                      "markdown": body_md if n.get("text") is not None else None, "file": rel})
        if n.get("text") is not None:
            stats["exported"] += 1
        else:
            stats["placeholders"] = stats.get("placeholders", 0) + 1
    files = []
    if "csv" in only:
        tablekit.write_csv(os.path.join(out, "notes.csv"), ["Title", "Folder", "Created", "Modified", "Status", "Text"], rows)
        files.append("notes.csv")
    if "json" in only:
        with open(os.path.join(out, "notes.json"), "w", encoding="utf-8") as f:
            json.dump(jdata, f, ensure_ascii=False, indent=1, default=str)
        files.append("notes.json")
    if "html" in only:
        trs = "".join('<tr><td><a href="%s.html">%s</a></td><td>%s</td><td>%s</td></tr>' % (
            html.escape("/".join(p.replace("%", "%25").replace("#", "%23").replace("?", "%3F") for p in rel.split("/")), quote=True),
            html.escape(n["title"] or "Untitled"), html.escape(n["folder"]), mod.strftime("%Y-%m-%d") if mod else "") for rel, n, cre, mod in index)
        with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as f:
            f.write('<!DOCTYPE html><html><head><meta charset="utf-8"><title>Notes</title><style>%s td{padding:5px 8px;border-bottom:1px solid #eee}table{border-collapse:collapse;width:100%%}input{padding:6px 10px;width:100%%;max-width:360px}</style></head><body>'
                    '<h1>Notes</h1><p>%s \u00b7 %d notes</p><input id="q" placeholder="Filter by title or folder"><table><tbody>%s</tbody></table>'
                    "<script>document.getElementById('q').addEventListener('input',function(){var q=this.value.toLowerCase();document.querySelectorAll('tbody tr').forEach(function(r){r.style.display=r.textContent.toLowerCase().indexOf(q)<0?'none':''})})</script></body></html>"
                    % (CSS, html.escape(src.describe()), len(index), trs))
        files.insert(0, "index.html")
    return {"mode": "export", "output": out, "files": files, "has_md": "md" in only, **stats}


def _set_times(p, n):
    t = n.get("modified") or n.get("created")
    if t:
        try:
            os.utime(p, (t.timestamp(), t.timestamp()))
        except OSError:
            pass


def _warnings(stats, src):
    w = list(src.warnings)
    if stats.get("locked"):
        w.append("%d locked notes were skipped: give the notes password with --notes-password-env or --notes-password-file "
                 "(notes locked with the device passcode can't be opened)." % stats["locked"])
    if stats.get("wrong_password"):
        w.append("%d locked notes didn't open with that notes password (wrong password, or they use a different one). "
                 "Notes can have more than one password if it was changed over time." % stats["wrong_password"])
    if stats.get("failed"):
        w.append("%d notes couldn't be read (damaged data)." % stats["failed"])
    if stats.get("deleted_skipped"):
        w.append("%d notes in Recently Deleted were left out (add --include-deleted)." % stats["deleted_skipped"])
    if stats.get("attachments_missing"):
        w.append("%d attachments aren't in this %s (often photos kept only in iCloud)." % (stats["attachments_missing"], "backup" if src.kind == "backup" else "folder"))
    return w


def to_md(r):
    out = []
    if r["mode"] == "list":
        out.append("**%s:** %d notes in %d folders\n" % (r["source"], r["total"], len(r["folders"])))
        out.append(common.md_table([[x["n"], x["title"], x["folder"], x["modified"] or "", x["chars"], x["status"]] for x in r["notes"]],
                                   ["#", "Title", "Folder", "Modified", "Characters", ""]))
        if r["total"] > len(r["notes"]):
            out.append("\n%d more; use --limit 0 for all." % (r["total"] - len(r["notes"])))
    elif r["mode"] == "search":
        out.append("**%d matching notes**\n" % len(r["hits"]))
        for h in r["hits"]:
            out.append("- **%s** (%s, %s): %s" % (h["title"], h["folder"], h["modified"] or "?", h["snippet"]))
    elif r["mode"] == "show":
        out.append(r["markdown"])
    else:
        extra = " (plus %d placeholder files for notes that couldn't be opened)" % r["placeholders"] if r.get("placeholders") else ""
        out.append("**Done:** %d notes exported to `%s`%s\n" % (r["exported"], r["output"], extra))
        out.append(common.md_table([["Attachments copied", r["attachments_copied"]], ["Attachments missing", r["attachments_missing"]],
                                    ["Locked notes unlocked", r.get("unlocked", 0)], ["Locked notes skipped", r.get("locked", 0) + r.get("wrong_password", 0)]], ["", ""]))
        tips = []
        if r.get("has_md"):
            tips.append("Markdown files sit in one folder per Notes folder (opens in Obsidian or any editor).")
        if "index.html" in r["files"]:
            tips.append("Open `index.html` to browse.")
        out.append("\n" + " ".join(tips) + (" Files: " + ", ".join("`%s`" % f for f in r["files"]) if r["files"] else ""))
    for w in r.get("warnings", []):
        out.append("\n- Warning: " + w)
    return "\n".join(out)


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        tz = common.tz_from_arg(a.tz)
        src = sources.Source(a)
        store, notes, stats = load(a, src)
        notes.sort(key=lambda n: (n["modified"] is None, -(n["modified"].timestamp() if n["modified"] else 0)))
        if a.output:
            r = export(a, src, store, notes, stats, tz)
            r["warnings"] = _warnings(stats, src)
            common.emit(r, a.json, to_md)
            return 0
        if a.show:
            pick = None
            if a.show.isdigit() and 1 <= int(a.show) <= len(notes):
                pick = notes[int(a.show) - 1]
            else:
                for n in notes:
                    if (n["title"] or "").lower() == a.show.lower():
                        pick = n
                        break
                if not pick:
                    cands = [n for n in notes if a.show.lower() in (n["title"] or "").lower()]
                    pick = cands[0] if cands else None
            if not pick:
                raise sources.InputError("no note titled %r" % a.show)
            if pick.get("text") is None:
                md = "*Locked note: give the notes password to read it.*" if pick["locked"] else "*This note couldn't be read.*"
            elif pick["runs"] is None:
                md = pick["text"]
            else:
                media = Media(src, store)
                md = nk.render(pick["text"], pick["runs"], _attach_factory(store, media, None, "", {}, {"attachments_missing": 0, "attachments_copied": 0}, False), "md")
            mod = common.local(pick["modified"], tz)
            r = {"mode": "show", "title": pick["title"], "folder": pick["folder"], "modified": str(mod) if mod else None,
                 "markdown": "**%s** (%s, modified %s)\n\n%s" % (pick["title"], pick["folder"], mod.strftime("%Y-%m-%d %H:%M") if mod else "?", md)}
            common.emit(r, a.json, to_md)
            return 0
        if a.search:
            must, neg = _match_terms(a.search)
            hits = []
            for n in notes:
                hay = ((n["title"] or "") + "\n" + (n.get("text") or "")).lower()
                if all(t in hay for t in must) and not any(t in hay for t in neg):
                    txt = (n.get("text") or "").replace("\ufffc", "").replace("\n", " ")
                    i = txt.lower().find(must[0]) if must else 0
                    snip = txt[max(0, i - 60):i + 100].strip() if i >= 0 else txt[:140]
                    mod = common.local(n["modified"], tz)
                    hits.append({"title": n["title"], "folder": n["folder"], "modified": mod.strftime("%Y-%m-%d") if mod else None, "snippet": snip})
            r = {"mode": "search", "hits": hits[:a.limit or None], "warnings": _warnings(stats, src)}
            common.emit(r, a.json, to_md)
            return 0
        lim = a.limit or len(notes)
        rows = []
        for i, n in enumerate(notes[:lim], 1):
            mod = common.local(n["modified"], tz)
            st = "locked" if n["locked"] and n.get("text") is None else ("deleted" if n.get("deleted") else ("pinned" if n.get("pinned") else ""))
            rows.append({"n": i, "title": n["title"] or "Untitled", "folder": n["folder"], "modified": mod.strftime("%Y-%m-%d") if mod else None,
                         "chars": len((n.get("text") or "").replace("\ufffc", "")), "status": st, "account": n.get("account")})
        r = {"mode": "list", "source": src.describe(), "total": len(notes), "folders": sorted({n["folder"] for n in notes}),
             "notes": rows, "warnings": _warnings(stats, src)}
        common.emit(r, a.json, to_md)
        return 0
    except (sources.InputError, ValueError) as e:
        common.fail(str(e))


if __name__ == "__main__":
    sys.exit(main())
