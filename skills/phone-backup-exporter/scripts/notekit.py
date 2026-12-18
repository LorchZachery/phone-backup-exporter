"""Read notes from the Notes database (NoteStore.sqlite, iOS 9+ and macOS) or the old notes.sqlite.

Each note body is a gzipped protocol buffer: the full text plus "attribute runs" (length in UTF-16
units, paragraph style, bold/italic, links, checklist state, embedded attachments). Tables are their
own CRDT protobuf (ordered rows and columns of cells). Attachment files sit under
Accounts/<account>/Media/<id>/ next to the database.
"""
import datetime as dt
import gzip
import html
import os
import re
import sqlite3
import zlib

from backupkit import apple_time, ro_uri

__all__ = ["pb_decode", "parse_note_proto", "parse_table", "render", "NoteStore"]

# ---------- protobuf ----------


def _varint(b, i):
    r = s = 0
    while True:
        if i >= len(b):
            raise ValueError("truncated varint")
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        if not x & 0x80:
            return r, i
        s += 7


def pb_decode(b):
    """Decode one protobuf message into {field: [values]} (ints for varints, bytes for the rest)."""
    out = {}
    i = 0
    n = len(b)
    while i < n:
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v = b[i:i + 8]
            i += 8
        elif wt == 2:
            ln, i = _varint(b, i)
            v = b[i:i + ln]
            i += ln
        elif wt == 5:
            v = b[i:i + 4]
            i += 4
        else:
            raise ValueError("unsupported wire type %d" % wt)
        out.setdefault(f, []).append(v)
    return out


def _g(m, f, default=None):
    v = m.get(f)
    return v[0] if v else default


def _gm(m, f):
    v = _g(m, f)
    return pb_decode(v) if isinstance(v, (bytes, bytearray)) else {}


def gunzip(data):
    if data is None:
        return None
    data = bytes(data)
    if data[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(data)
        except (OSError, EOFError, zlib.error):
            return zlib.decompressobj(31).decompress(data)
    return data


def _note_from_msg(nm):
    text = _g(nm, 2, b"").decode("utf-8", "replace")
    runs = []
    for rb in nm.get(5, []):
        r = pb_decode(rb)
        ps = _gm(r, 2)
        cl = _gm(ps, 5) if ps else {}
        ai = _gm(r, 12)
        runs.append({
            "length": _g(r, 1, 0),
            "style": _signed(_g(ps, 1, -1)) if ps and 1 in ps else -1,
            "align": _g(ps, 2, 0) if ps else 0,
            "indent": _g(ps, 4, 0) if ps else 0,
            "checked": (_g(cl, 2, 0) == 1) if cl else None,
            "quote": bool(_g(ps, 8, 0)) if ps else False,
            "weight": _g(r, 5, 0), "underline": bool(_g(r, 6, 0)), "strike": bool(_g(r, 7, 0)),
            "super": _signed(_g(r, 8, 0)), "link": (_g(r, 9) or b"").decode("utf-8", "replace") or None,
            "attachment": (_g(ai, 1) or b"").decode("utf-8", "replace") or None if ai else None,
            "uti": (_g(ai, 2) or b"").decode("utf-8", "replace") or None if ai else None,
            "font": (_g(_gm(r, 3), 1) or b"").decode("utf-8", "replace") if 3 in r else None,
        })
    return text, runs


def _signed(v):
    return v - (1 << 64) if isinstance(v, int) and v >= (1 << 63) else v


def parse_note_proto(data):
    """Gzipped (or plain) NoteStoreProto -> (text, runs)."""
    raw = gunzip(data)
    top = pb_decode(raw)
    doc = _gm(top, 2)
    note = _gm(doc, 3)
    return _note_from_msg(note)


def parse_table(data):
    """Gzipped MergableDataProto of a table -> list of rows of cell strings (in display order)."""
    raw = gunzip(data)
    obj = _gm(pb_decode(raw), 2)
    d = _gm(obj, 3)
    keys = [k.decode("utf-8", "replace") for k in d.get(4, [])]
    types = [t.decode("utf-8", "replace") for t in d.get(5, [])]
    uuids = list(d.get(6, []))
    entries = [pb_decode(e) for e in d.get(3, [])]

    def objid(b):
        m = pb_decode(b)
        return {"uint": _g(m, 2), "str": (_g(m, 4) or b"").decode("utf-8", "replace") if 4 in m else None, "idx": _g(m, 6)}

    def cmap(e):
        cm = _gm(e, 13)
        if not cm:
            return None
        return {"type": _g(cm, 1), "entries": [(_g(me, 1), objid(_g(me, 2))) for me in (pb_decode(x) for x in cm.get(3, []))]}

    def target_uuid(e):
        cm = cmap(e)
        return cm["entries"][0][1]["uint"] if cm and cm["entries"] else None

    def dict_elems(dm):
        return [(objid(_g(el, 1))["idx"], objid(_g(el, 2))["idx"]) for el in (pb_decode(x) for x in dm.get(1, []))]

    def ordered(e):
        os_ = _gm(e, 16)
        ordering = _gm(os_, 1)
        arr = _gm(ordering, 1)
        idx = {}
        n = 0
        for att in arr.get(2, []):
            a = pb_decode(att)
            u = _g(a, 2)
            if u in uuids:
                idx[uuids.index(u)] = n
                n += 1
        for k, v in dict_elems(_gm(ordering, 2)):
            ku, vu = target_uuid(entries[k]), target_uuid(entries[v])
            if ku in idx:
                idx[vu] = idx[ku]
        return idx, n

    direction = None
    if "crTableColumnDirection" in keys:
        for e in entries:
            cm = cmap(e)
            if cm and cm["entries"] and cm["entries"][0][0] == keys.index("crTableColumnDirection") + 1:
                direction = cm["entries"][0][1]["str"]
    table = None
    for e in entries:
        cm = cmap(e)
        if not cm or cm["type"] is None or cm["type"] >= len(types) or types[cm["type"]] != "com.apple.notes.ICTable":
            continue
        rows = cols = None
        cells = None
        for k, oid in cm["entries"]:
            name = keys[k] if k < len(keys) else None
            if name == "crRows":
                rows = ordered(entries[oid["idx"]])
            elif name == "crColumns":
                cols = ordered(entries[oid["idx"]])
            elif name == "cellColumns":
                cells = entries[oid["idx"]]
        if not rows or not cols or cells is None:
            continue
        (ri, nr), (ci, nc) = rows, cols
        table = [[""] * nc for _ in range(nr)]
        for ck, cv in dict_elems(_gm(cells, 6)):
            col = target_uuid(entries[ck])
            for rk, rv in dict_elems(_gm(entries[cv], 6)):
                row = target_uuid(entries[rk])
                cell = _gm(entries[rv], 10)
                txt = _g(cell, 2, b"").decode("utf-8", "replace") if cell else ""
                if row in ri and col in ci:
                    table[ri[row]][ci[col]] = txt.replace("\ufffc", "").strip()
        break
    if table and direction == "CRTableColumnDirectionRightToLeft":
        table = [list(reversed(r)) for r in table]
    return table or []


# ---------- rendering ----------

STYLE_TITLE, STYLE_HEADING, STYLE_SUBHEADING, STYLE_MONO = 0, 1, 2, 4
STYLE_DOTTED, STYLE_DASHED, STYLE_NUMBERED, STYLE_CHECK = 100, 101, 102, 103


def _segments(text, runs):
    """Split text into (string, run) pieces using UTF-16 lengths."""
    u = text.encode("utf-16-le")
    pos = 0
    out = []
    for r in runs:
        n = r["length"] * 2
        piece = u[pos:pos + n].decode("utf-16-le", "replace")
        pos += n
        if piece:
            out.append((piece, r))
    if pos < len(u):
        out.append((u[pos:].decode("utf-16-le", "replace"), {"style": -1}))
    return out


def _lines(text, runs):
    """[(paragraph_run, [(piece, run), ...]), ...] one entry per line."""
    lines = []
    cur = []
    para = None
    for piece, r in _segments(text, runs or [{"length": len(text.encode("utf-16-le")) // 2, "style": -1}]):
        parts = piece.split("\n")
        for k, part in enumerate(parts):
            if part:
                cur.append((part, r))
                if para is None:
                    para = r
            if k < len(parts) - 1:
                lines.append((para or r, cur))
                cur, para = [], None
    if cur:
        lines.append((para or cur[0][1], cur))
    return lines


def render(text, runs, attach=None, fmt="md"):
    """Render a note as markdown ('md'), plain text ('txt') or an HTML fragment ('html').

    attach(run) -> dict(kind, text, href, table) describes an embedded object, or None.
    """
    lines = _lines(text, runs)
    out = []
    list_stack = []
    num = {}
    in_pre = False

    def inline(pieces):
        s = []
        merged = []
        fk = ("weight", "underline", "strike", "super", "link", "style") if fmt == "html" else ("weight", "strike", "link", "style")
        for piece, r in pieces:
            if merged and not r.get("attachment") and not merged[-1][1].get("attachment") and \
                    all(merged[-1][1].get(k) == r.get(k) for k in fk):
                merged[-1] = (merged[-1][0] + piece, merged[-1][1])
            else:
                merged.append((piece, r))
        for piece, r in merged:
            if "\ufffc" in piece and r.get("attachment"):
                a = attach(r) if attach else None
                s.append(_attach_str(a, r, fmt))
                continue
            piece = piece.replace("\ufffc", "")
            if not piece:
                continue
            if fmt == "txt":
                s.append(piece)
                continue
            if fmt == "html":
                t = html.escape(piece)
                w = r.get("weight") or 0
                if w in (1, 3):
                    t = "<b>%s</b>" % t
                if w in (2, 3):
                    t = "<i>%s</i>" % t
                if r.get("underline"):
                    t = "<u>%s</u>" % t
                if r.get("strike"):
                    t = "<s>%s</s>" % t
                if (r.get("super") or 0) > 0:
                    t = "<sup>%s</sup>" % t
                elif (r.get("super") or 0) < 0:
                    t = "<sub>%s</sub>" % t
                if _safe_href(r.get("link")):
                    t = '<a href="%s">%s</a>' % (html.escape(r["link"], quote=True), t)
                s.append(t)
            else:
                lead = len(piece) - len(piece.lstrip())
                trail = len(piece) - len(piece.rstrip())
                core = piece.strip()
                if not core:
                    s.append(piece)
                    continue
                t = _md_escape(core) if r.get("style") != STYLE_MONO else core
                w = r.get("weight") or 0
                if w in (1, 3):
                    t = "**%s**" % t
                if w in (2, 3):
                    t = "*%s*" % t
                if r.get("strike"):
                    t = "~~%s~~" % t
                if r.get("link"):
                    t = "[%s](%s)" % (t, r["link"].replace(")", "%29").replace(" ", "%20"))
                s.append(piece[:lead] + t + (piece[len(piece) - trail:] if trail else ""))
        return "".join(s)

    def close_lists(level=0):
        while len(list_stack) > level:
            tag = list_stack.pop()
            if fmt == "html":
                out.append("</%s>" % tag)

    for idx, (para, pieces) in enumerate(lines):
        st = para.get("style", -1)
        if st is None:
            st = -1
        indent = para.get("indent") or 0
        body = inline(pieces)
        quote = para.get("quote")
        if fmt == "html":
            if st == STYLE_MONO:
                close_lists()
                if not in_pre:
                    out.append("<pre>")
                    in_pre = True
                out.append(html.escape("".join(p for p, _ in pieces).replace("\ufffc", "")) + "\n")
                continue
            if in_pre:
                out[-1] = out[-1].rstrip("\n")
                out.append("</pre>")
                in_pre = False
            if st in (STYLE_DOTTED, STYLE_DASHED, STYLE_NUMBERED, STYLE_CHECK):
                tag = "ol" if st == STYLE_NUMBERED else "ul"
                want = indent + 1
                while len(list_stack) > want:
                    out.append("</%s>" % list_stack.pop())
                if len(list_stack) == want and list_stack[-1] != tag:
                    out.append("</%s>" % list_stack.pop())
                while len(list_stack) < want:
                    cls = ' class="checklist"' if st == STYLE_CHECK else (' class="dashed"' if st == STYLE_DASHED else "")
                    out.append("<%s%s>" % (tag, cls))
                    list_stack.append(tag)
                if st == STYLE_CHECK:
                    box = "\u2611" if para.get("checked") else "\u2610"
                    cls = "checked" if para.get("checked") else "unchecked"
                    out.append('<li class="%s"><span class="box">%s</span> %s</li>' % (cls, box, body))
                else:
                    out.append("<li>%s</li>" % body)
                continue
            close_lists()
            if not body.strip():
                out.append("<br>")
                continue
            tag = {STYLE_TITLE: "h1", STYLE_HEADING: "h2", STYLE_SUBHEADING: "h3"}.get(st, "p")
            el = "<%s>%s</%s>" % (tag, body, tag)
            if quote:
                el = "<blockquote>%s</blockquote>" % el
            out.append(el)
            continue
        # markdown / text
        if st == STYLE_MONO and fmt == "md":
            raw = "".join(p for p, _ in pieces).replace("\ufffc", "")
            if not in_pre:
                out.append("```")
                in_pre = True
            out.append(raw)
            continue
        if in_pre:
            out.append("```")
            in_pre = False
        pad = "    " * indent
        if st in (STYLE_DOTTED, STYLE_DASHED):
            line = pad + "- " + body
        elif st == STYLE_NUMBERED:
            key = indent
            num[key] = num.get(key, 0) + 1
            for k in list(num):
                if k > key:
                    del num[k]
            line = pad + "%d. %s" % (num[key], body)
        elif st == STYLE_CHECK:
            line = pad + ("- [x] " if para.get("checked") else "- [ ] ") + body
        elif fmt == "md" and st == STYLE_TITLE and body.strip():
            line = "# " + body
        elif fmt == "md" and st == STYLE_HEADING and body.strip():
            line = "## " + body
        elif fmt == "md" and st == STYLE_SUBHEADING and body.strip():
            line = "### " + body
        else:
            line = body
        if st != STYLE_NUMBERED:
            num.clear()
        if quote and fmt == "md":
            line = "> " + line
        out.append(line)
    if in_pre:
        out.append("</pre>" if fmt == "html" else "```")
    if fmt == "html":
        close_lists()
        return "\n".join(out)
    res = "\n".join(out)
    if fmt == "md":
        # markdown needs blank lines between plain paragraphs
        res = _md_paragraphs(res)
    return res.strip("\n") + "\n"


def _md_paragraphs(s):
    out = []
    prev_block = None
    for line in s.split("\n"):
        if re.match(r"\s*(- |\d+\. )", line):
            kind = "list"
        elif line.startswith(("```", "|", "#")):
            kind = "block"
        elif not line.strip():
            kind = "blank"
        else:
            kind = "text"
        if prev_block == "text" and kind == "text":
            out[-1] = out[-1] + "  "  # hard line break keeps the note's line structure
        elif prev_block in ("text", "list") and kind == "block" and not line.startswith("```") or (prev_block == "text" and kind == "list"):
            out.append("")  # markdown needs a blank line before a table, heading or list
        out.append(line)
        prev_block = kind
    return "\n".join(out)


def _md_escape(s):
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", s)


def _attach_str(a, r, fmt):
    if not a:
        uti = r.get("uti") or "attachment"
        return "" if fmt == "txt" and "inlinetextattachment" in uti else ("[%s]" % _uti_label(uti))
    kind = a.get("kind")
    if kind == "inline":
        return html.escape(a.get("text") or "") if fmt == "html" else (a.get("text") or "")
    if kind == "table" and a.get("table") is not None:
        rows = a["table"]
        if fmt == "html":
            body = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % html.escape(c).replace("\n", "<br>") for c in row) for row in rows)
            return '<table class="note-table">%s</table>' % body
        if fmt == "txt":
            return "\n" + "\n".join("\t".join(c.replace("\n", " ") for c in row) for row in rows) + "\n"
        if not rows:
            return ""
        w = max(len(r_) for r_ in rows)
        rows = [r_ + [""] * (w - len(r_)) for r_ in rows]
        lines = ["| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in rows[0]) + " |", "|" + "---|" * w]
        lines += ["| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in row) + " |" for row in rows[1:]]
        return "\n\n" + "\n".join(lines) + "\n\n"
    label = a.get("text") or _uti_label(r.get("uti"))
    href = _safe_href(a.get("href"))
    if fmt == "html":
        if href and a.get("image"):
            return '<img src="%s" alt="%s">' % (html.escape(href, quote=True), html.escape(label, quote=True))
        if href and a.get("audio"):
            return '<audio controls src="%s"></audio>' % html.escape(href, quote=True)
        if href and a.get("video"):
            return '<video controls src="%s"></video>' % html.escape(href, quote=True)
        if href:
            return '<a href="%s">%s</a>' % (html.escape(href, quote=True), html.escape(label))
        return '<span class="missing">[%s]</span>' % html.escape(label)
    if fmt == "txt":
        return "[%s]" % label
    if href and a.get("image"):
        return "![%s](%s)" % (label.replace("]", ""), href.replace(" ", "%20"))
    if href:
        return "[%s](%s)" % (label.replace("]", ""), href.replace(" ", "%20"))
    return "[%s]" % label


def _safe_href(u):
    """Web, mail and phone links, and relative paths to exported files; never javascript: or other schemes."""
    if not u:
        return None
    m = re.match(r"\s*([A-Za-z][A-Za-z0-9+.-]*):", u)
    return u if not m or m.group(1).lower() in ("http", "https", "mailto", "tel") else None


def _uti_label(uti):
    uti = uti or ""
    for k, v in (("table", "table"), ("drawing", "drawing"), ("paper", "drawing"), ("gallery", "scanned document"),
                 ("jpeg", "image"), ("png", "image"), ("heic", "image"), ("image", "image"), ("pdf", "PDF"),
                 ("movie", "video"), ("mpeg-4", "video"), ("audio", "audio"), ("url", "link"), ("vcard", "contact")):
        if k in uti.lower():
            return v
    return "attachment"


# ---------- database ----------

def _cols(c, t):
    return [r[1] for r in c.execute("pragma table_info(%s)" % t)]


def _first(cols, *names):
    for n in names:
        if n in cols:
            return n
    return None


def _pick(cols, prefix):
    """All columns named prefix or prefix+digits, e.g. ZTITLE, ZTITLE1, ZTITLE2."""
    return [c for c in cols if re.fullmatch(prefix + r"\d*", c)]


IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".tiff", ".tif", ".bmp")
AUDIO_EXT = (".m4a", ".mp3", ".wav", ".aac", ".caf", ".aiff")
VIDEO_EXT = (".mov", ".mp4", ".m4v")


class NoteStore:
    """Notes from a NoteStore.sqlite (modern) or notes.sqlite (legacy)."""

    def __init__(self, path, kind="notes"):
        self.c = sqlite3.connect(ro_uri(path), uri=True)
        self.legacy = kind == "notes-legacy"
        self.notes = []
        self.folders = {}
        self.accounts = {}
        self.objects = {}
        if self.legacy:
            self._load_legacy()
        else:
            self._load_modern()

    def _load_legacy(self):
        cols = _cols(self.c, "ZNOTE")
        bcols = _cols(self.c, "ZNOTEBODY")
        q = "select n.Z_PK, n.%s, n.%s, n.%s, b.%s from ZNOTE n left join ZNOTEBODY b on b.%s = n.Z_PK" % (
            _first(cols, "ZTITLE") or "NULL", _first(cols, "ZCREATIONDATE") or "NULL", _first(cols, "ZMODIFICATIONDATE") or "NULL",
            _first(bcols, "ZCONTENT") or "NULL", _first(bcols, "ZOWNER", "ZNOTE") or "Z_PK")
        for pk, title, cre, mod, content in self.c.execute(q):
            self.notes.append({"id": pk, "title": title or "", "folder": "Notes", "account": "On My iPhone",
                               "created": apple_time(cre), "modified": apple_time(mod), "locked": False, "deleted": False,
                               "pinned": False, "html_body": content or "", "data": None})

    def _load_modern(self):
        oc = _cols(self.c, "ZICCLOUDSYNCINGOBJECT")
        self.oc = oc
        title_cols = _pick(oc, "ZTITLE")
        sel = ["Z_PK"] + [c for c in oc if re.fullmatch(r"(ZTITLE|ZNAME|ZIDENTIFIER|ZFOLDER|ZOWNER|ZACCOUNT|ZPARENT|ZFOLDERTYPE|ZTYPEUTI|ZMEDIA|ZFILENAME|ZURLSTRING|ZALTTEXT|ZTOKENCONTENTIDENTIFIER|ZSUMMARY|ZNOTEDATA|ZCREATIONDATE|ZMODIFICATIONDATE|ZISPASSWORDPROTECTED|ZMARKEDFORDELETION|ZISPINNED|ZNOTE|ZGENERATION|ZFALLBACKIMAGEGENERATION|ZSNIPPET|ZMERGEABLEDATA|ZUSERTITLE|ZHANDWRITINGSUMMARY|ZCRYPTOSALT|ZCRYPTOITERATIONCOUNT|ZCRYPTOWRAPPEDKEY|ZCRYPTOINITIALIZATIONVECTOR|ZCRYPTOTAG|ZPASSWORDHINT)\d*", c)]
        rows = self.c.execute("select %s from ZICCLOUDSYNCINGOBJECT" % ", ".join(sel)).fetchall()
        for r in rows:
            d = dict(zip(sel, r))
            self.objects[d["Z_PK"]] = d

        def val(d, prefix):
            for k in sorted(k for k in d if re.fullmatch(prefix + r"\d*", k)):
                if d[k] not in (None, ""):
                    return d[k]
            return None

        self._val = val
        nd_cols = _cols(self.c, "ZICNOTEDATA")
        data_by_pk = {}
        data_by_note = {}
        ndsel = ["Z_PK", _first(nd_cols, "ZNOTE") or "NULL", "ZDATA",
                 _first(nd_cols, "ZCRYPTOINITIALIZATIONVECTOR") or "NULL", _first(nd_cols, "ZCRYPTOTAG") or "NULL"]
        for pk, note, data, iv, tag in self.c.execute("select %s from ZICNOTEDATA" % ", ".join(ndsel)):
            data_by_pk[pk] = (data, iv, tag)
            if note:
                data_by_note[note] = (data, iv, tag)
        # accounts and folders
        for pk, d in self.objects.items():
            if val(d, "ZNAME") and not d.get("ZNOTEDATA") and val(d, "ZIDENTIFIER") and not val(d, "ZTYPEUTI") and not val(d, "ZFOLDER") and not val(d, "ZOWNER") and not val(d, "ZPARENT"):
                self.accounts[pk] = {"name": val(d, "ZNAME"), "identifier": val(d, "ZIDENTIFIER")}
        try:
            for pk, name, ident in self.c.execute("select Z_PK, ZNAME, ZIDENTIFIER from ZICCLOUDSYNCINGOBJECT where ZACCOUNTTYPE is not null"):
                self.accounts[pk] = {"name": name, "identifier": ident}
        except sqlite3.Error:
            pass
        note_pks = set()
        for pk, d in self.objects.items():
            if d.get("ZNOTEDATA") or pk in data_by_note:
                note_pks.add(pk)
        folder_pks = {val(self.objects[p], "ZFOLDER") for p in note_pks} - {None}
        for fp in folder_pks:
            f = self.objects.get(fp, {})
            self.folders[fp] = {"title": val(f, "ZTITLE") or "Notes", "type": val(f, "ZFOLDERTYPE"),
                                "parent": val(f, "ZPARENT"), "account": val(f, "ZOWNER") or val(f, "ZACCOUNT")}
        # parents of folders too
        pending = [f["parent"] for f in self.folders.values() if f["parent"]]
        while pending:
            fp = pending.pop()
            if fp in self.folders or fp not in self.objects:
                continue
            f = self.objects[fp]
            self.folders[fp] = {"title": val(f, "ZTITLE") or "", "type": val(f, "ZFOLDERTYPE"), "parent": val(f, "ZPARENT"),
                                "account": val(f, "ZOWNER") or val(f, "ZACCOUNT")}
            if self.folders[fp]["parent"]:
                pending.append(self.folders[fp]["parent"])
        for pk in sorted(note_pks):
            d = self.objects[pk]
            data = data_by_pk.get(d.get("ZNOTEDATA")) or data_by_note.get(pk) or (None, None, None)
            fp = val(d, "ZFOLDER")
            folder = self.folders.get(fp, {})
            acct = self.accounts.get(folder.get("account")) or self.accounts.get(val(d, "ZACCOUNT")) or {}
            locked = bool(val(d, "ZISPASSWORDPROTECTED"))
            self.notes.append({
                "id": pk, "uuid": val(d, "ZIDENTIFIER"),
                "title": val(d, "ZTITLE") or "", "folder": self.folder_path(fp), "folder_id": fp,
                "account": acct.get("name") or "", "account_id": acct.get("identifier"),
                "created": apple_time(val(d, "ZCREATIONDATE")), "modified": apple_time(val(d, "ZMODIFICATIONDATE")),
                "locked": locked, "deleted": bool(val(d, "ZMARKEDFORDELETION")) or folder.get("type") == 1,
                "pinned": bool(val(d, "ZISPINNED")), "data": data[0], "crypto": {
                    "salt": val(d, "ZCRYPTOSALT"), "iterations": val(d, "ZCRYPTOITERATIONCOUNT"),
                    "wrapped": val(d, "ZCRYPTOWRAPPEDKEY"), "iv": data[1] or val(d, "ZCRYPTOINITIALIZATIONVECTOR"),
                    "tag": data[2] or val(d, "ZCRYPTOTAG"), "hint": val(d, "ZPASSWORDHINT")} if locked else None,
            })
        self.by_identifier = {}
        for pk, d in self.objects.items():
            ident = val(d, "ZIDENTIFIER")
            if ident:
                self.by_identifier.setdefault(ident, d)

    def folder_path(self, fp):
        parts = []
        seen = set()
        while fp and fp in self.folders and fp not in seen:
            seen.add(fp)
            parts.append(self.folders[fp]["title"] or "Notes")
            fp = self.folders[fp]["parent"]
        return "/".join(reversed(parts)) or "Notes"

    def body(self, note, password=None):
        """(text, runs) for a modern note, decrypting a locked one when the password is given."""
        data = note.get("data")
        if note.get("locked"):
            if not password:
                raise LockedNote("locked note")
            import notecrypto
            data = notecrypto.decrypt_note(note["crypto"], data, password)
        if data is None:
            return "", []
        return parse_note_proto(data)

    def attachment(self, ident):
        return self.by_identifier.get(ident)


class LockedNote(Exception):
    pass


def html_to_text(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s or "")
    s = re.sub(r"(?i)<br\s*/?>|</(div|p|li|h\d)>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip() + "\n"
