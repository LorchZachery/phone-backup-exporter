#!/usr/bin/env python3
"""List, search and export text messages (iMessage, SMS, RCS) from a phone backup or a Mac.

  messages.py BACKUP                     list conversations (newest first)
  messages.py BACKUP --search "words"    find messages (all words must appear; "exact phrase"; -word)
  messages.py BACKUP --count-by month    count messages by chat, sender, month, year, weekday or hour
  messages.py BACKUP -o OUT [--chat Q]   export: index.html + one page per conversation (bubbles, photos,
                                         reactions), .txt transcripts, messages.csv, attachments/ folder;
                                         --xlsx, --json, --pdf add more

Input: a backup folder (encrypted ones need the password), sms.db or chat.db, or 'mac'.
Nothing is changed in the input. Markdown report by default, --json for JSON.
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import shlex
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402
import messagekit as mk  # noqa: E402
import sources  # noqa: E402
import tablekit  # noqa: E402

IMG = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
HEIC = (".heic", ".heif")
VID = (".mov", ".mp4", ".m4v")
AUD = (".m4a", ".mp3", ".wav", ".aac", ".caf", ".amr")


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sources.add_input_args(ap, "sms.db, chat.db")
    ap.add_argument("--chat", action="append", metavar="Q",
                    help="only conversations whose name, number or email contains Q (repeatable); a number from the list also works")
    ap.add_argument("--search", help='words that must all appear; "exact phrase" and -exclude work')
    ap.add_argument("--sender", metavar="NAME", help="only messages from this person (name, number, email or 'me')")
    ap.add_argument("--after", metavar="YYYY-MM-DD", help="only messages on or after this day")
    ap.add_argument("--before", metavar="YYYY-MM-DD", help="only messages on or before this day")
    ap.add_argument("--has", choices=["attachment", "image", "video", "audio", "link"], help="only messages with this")
    ap.add_argument("--context", type=int, default=0, metavar="N", help="with --search: also show N messages around each hit")
    ap.add_argument("--count-by", choices=["chat", "sender", "month", "year", "weekday", "hour"], help="count messages instead of listing")
    ap.add_argument("--limit", type=int, default=50, help="most rows to list (default 50; 0 = all)")
    ap.add_argument("-o", "--output", metavar="DIR", help="export into this new folder")
    ap.add_argument("--overwrite", action="store_true", help="replace an earlier export in this folder (only folders this tool made are emptied)")
    ap.add_argument("--xlsx", action="store_true", help="also write messages.xlsx")
    ap.add_argument("--json-file", action="store_true", dest="json_out", help="also write messages.json")
    ap.add_argument("--pdf", action="store_true", help="also print each conversation to PDF (needs Chrome, Edge or Chromium)")
    ap.add_argument("--no-attachments", action="store_true", help="don't copy photos, videos and files")
    ap.add_argument("--only", metavar="LIST", help="comma list of outputs: html, txt, csv, xlsx, json, pdf, attachments")
    ap.add_argument("--contacts", metavar="FILE", help="names for numbers: a .vcf, AddressBook.sqlitedb or .abcddb (a backup's own contacts are used automatically)")
    ap.add_argument("--me", default="Me", help="label for your own messages (default Me)")
    ap.add_argument("--tz", help="time zone for dates: UTC, +02:00 or a name like America/Denver (default: this computer's)")
    return ap


_FOLD = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "})


def _fold(t):
    """Lowercase and straighten curly quotes so "don't" finds "don\u2019t"."""
    return t.translate(_FOLD).lower()


def _terms(q):
    if not q:
        return [], []
    must, neg = [], []
    q = q.translate(_FOLD)
    if q.count('"') % 2 == 0:
        lx = shlex.shlex(q, posix=True)
        lx.quotes = '"'
        lx.whitespace_split = True
        lx.commenters = ""
        words = list(lx)
    else:
        words = q.split()
    for t in words:
        t = t.strip(".,!?;:")
        if not t:
            continue
        (neg if t.startswith("-") and len(t) > 1 else must).append(t.lstrip("-").lower() if t.startswith("-") else t.lower())
    return must, neg


def _filter(msgs, a, tz):
    must, neg = _terms(a.search)
    after = common.parse_day(a.after)
    before = common.parse_day(a.before)
    who = (a.sender or "").lower()
    out = []
    for m in msgs:
        d = common.local(m["date"], tz)
        if after and (d is None or d.date() < after):
            continue
        if before and (d is None or d.date() > before):
            continue
        if who:
            if who == "me":
                if not m["from_me"]:
                    continue
            elif m["from_me"] or not (who in m["sender"].lower() or (m["handle"] and mk.norm_handle(who) and mk.norm_handle(m["handle"]).endswith(mk.norm_handle(who)))):
                continue
        if a.has:
            kinds = {_kind(x) for x in m["attachments"]}
            if a.has == "attachment" and not m["attachments"]:
                continue
            if a.has in ("image", "video", "audio") and a.has not in kinds:
                continue
            if a.has == "link" and not re.search(r"https?://", m["text"] or ""):
                continue
        if must or neg:
            hay = _fold((m["text"] or "") + " " + " ".join(x.get("name") or "" for x in m["attachments"]))
            if not all(t in hay for t in must) or any(t in hay for t in neg):
                continue
        out.append(m)
    return out


def _kind(att):
    n = (att.get("name") or att.get("source") or "").lower()
    mime = (att.get("mime") or "").lower()
    if n.endswith(IMG + HEIC) or mime.startswith("image/"):
        return "image"
    if n.endswith(VID) or mime.startswith("video/"):
        return "video"
    if n.endswith(AUD) or mime.startswith("audio/"):
        return "audio"
    return "file"


class AttachmentFinder:
    def __init__(self, src):
        self.src = src

    def find(self, source_path):
        """Return ('backup', entry) | ('file', path) | None."""
        if not source_path:
            return None
        p = source_path
        rel = p
        for pre in ("~/", "/var/mobile/", "/private/var/mobile/"):
            if rel.startswith(pre):
                rel = rel[len(pre):]
                break
        if self.src.kind == "backup":
            b = self.src.backup
            for dom, path in (("MediaDomain", rel), ("HomeDomain", rel), ("MediaDomain", rel.replace("Library/Messages/", "Library/SMS/"))):
                e = b.find(dom, path)
                if e and e["kind"] == "file" and b.has_data(e):
                    return ("backup", e)
            return None
        if self.src.kind == "mac":
            q = os.path.expanduser(p)
            return ("file", q) if os.path.isfile(q) else None
        root = self.src.attachment_root
        if root:
            i = rel.find("Attachments/")
            if i >= 0:
                q = os.path.join(root, rel[i:])
                if os.path.isfile(q):
                    return ("file", q)
            q = os.path.expanduser(p)
            if os.path.isabs(q) and os.path.isfile(q):
                return ("file", q)
        return None


def _count(msgs, by, tz, store):
    from collections import Counter
    c = Counter()
    for m in msgs:
        d = common.local(m["date"], tz)
        if by == "chat":
            k = store.chats.get(m["chat"], {}).get("title", "?")
        elif by == "sender":
            k = m["sender"]
        elif d is None:
            k = "unknown date"
        elif by == "month":
            k = d.strftime("%Y-%m")
        elif by == "year":
            k = str(d.year)
        elif by == "weekday":
            k = d.strftime("%A")
        else:
            k = "%02d:00" % d.hour
        c[k] += 1
    if by in ("month", "year", "hour"):
        return sorted(c.items())
    if by == "weekday":
        order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        return sorted(c.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 9)
    return c.most_common()


def _line(m, tz, me):
    d = common.local(m["date"], tz)
    ts = d.strftime("%Y-%m-%d %H:%M") if d else "????-??-?? ??:??"
    if m["event"] and not m["text"]:
        return "%s  -- %s --" % (ts, m["event"])
    who = me if m["from_me"] else m["sender"]
    body = (m["text"] or "").replace("\ufffc", "").strip()
    extra = []
    for x in m["attachments"]:
        extra.append("<%s: %s>" % (_kind(x), x.get("name") or "file"))
    if m["edited"]:
        extra.append("(edited)")
    if m["reactions"]:
        extra.append("[" + ", ".join("%s %s" % (r["by"], r["emoji"] or r["kind"]) for r in m["reactions"]) + "]")
    return "%s  %s: %s" % (ts, who, " ".join(x for x in [body] + extra if x))


# ---------- HTML ----------

CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;background:#fff;color:#111}
header{position:sticky;top:0;background:rgba(246,246,246,.96);border-bottom:1px solid #ddd;padding:10px 16px;z-index:2}
header h1{font-size:17px;margin:0 0 2px}header .sub{color:#666;font-size:12px}header input{margin-top:6px;width:100%;max-width:420px;padding:6px 10px;border:1px solid #ccc;border-radius:8px;font:inherit}
main{max-width:760px;margin:0 auto;padding:10px 14px 40px}.day{text-align:center;color:#888;font-size:12px;margin:18px 0 8px}
.ev{text-align:center;color:#888;font-size:12px;margin:6px 0}.m{display:flex;flex-direction:column;margin:2px 0}.m.me{align-items:flex-end}
.who{font-size:11px;color:#888;margin:8px 12px 1px}.b{max-width:75%;padding:7px 12px;border-radius:18px;background:#e9e9eb;white-space:pre-wrap;word-wrap:break-word}
.me .b{background:#0a84ff;color:#fff}.me.sms .b{background:#30c15a}.b a{color:inherit}.b img,.b video{max-width:100%;border-radius:12px;display:block;margin:3px 0}
.t{font-size:10px;color:#999;margin:1px 12px}.r{font-size:12px;margin:1px 12px;color:#555}.att{font-size:13px}.note{font-size:11px;opacity:.8}
.hide{display:none}@media print{header input,audio{display:none}header{position:static}.b{max-width:85%}}
"""

JS = """
document.getElementById('q').addEventListener('input',function(){var q=this.value.toLowerCase();
document.querySelectorAll('.m,.ev').forEach(function(e){e.classList.toggle('hide',q&&e.textContent.toLowerCase().indexOf(q)<0)});});
"""


def _linkify(s):
    s = html.escape(s)
    return re.sub(r"(https?://[^\s<]+)", lambda m: '<a href="%s">%s</a>' % (m.group(1), m.group(1)), s)


def _conv_html(title, sub, msgs, tz, me, att_html):
    out = ['<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           "<title>%s</title><style>%s</style></head><body>" % (html.escape(title), CSS),
           '<header><h1>%s</h1><div class="sub">%s</div><input id="q" placeholder="Search this conversation"></header><main>' % (html.escape(title), html.escape(sub))]
    last_day = None
    last_who = None
    for m in msgs:
        d = common.local(m["date"], tz)
        day = d.strftime("%A, %B %-d, %Y") if d and os.name != "nt" else (d.strftime("%A, %B %d, %Y") if d else "Unknown date")
        if day != last_day:
            out.append('<div class="day">%s</div>' % html.escape(day))
            last_day = day
            last_who = None
        if m["event"] and not m["text"]:
            out.append('<div class="ev">%s%s</div>' % (html.escape(m["event"]), (" \u00b7 " + d.strftime("%H:%M")) if d else ""))
            continue
        cls = "m me" if m["from_me"] else "m"
        if m["from_me"] and (m["service"] or "").upper() in ("SMS", "RCS"):
            cls += " sms"
        out.append('<div class="%s">' % cls)
        who = me if m["from_me"] else m["sender"]
        if not m["from_me"] and who != last_who:
            out.append('<div class="who">%s</div>' % html.escape(who))
        last_who = who
        body = (m["text"] or "").replace("\ufffc", "").strip()
        parts = []
        if m["subject"]:
            parts.append("<b>%s</b>\n" % html.escape(m["subject"]))
        for x in m["attachments"]:
            parts.append(att_html(x))
        if body:
            parts.append(_linkify(body))
        if m["app"]:
            parts.append('<span class="note">[%s]</span>' % html.escape(m["app"]))
        out.append('<div class="b">%s</div>' % "".join(parts) if parts else '<div class="b"><span class="note">(empty message)</span></div>')
        meta = d.strftime("%H:%M") if d else ""
        if m["edited"]:
            meta += " \u00b7 edited"
        if m["effect"]:
            meta += " \u00b7 sent with %s" % m["effect"]
        if m["service"] and not m["from_me"] and m["service"] != "iMessage":
            meta += " \u00b7 " + m["service"]
        out.append('<div class="t">%s</div>' % html.escape(meta))
        if m["reactions"]:
            out.append('<div class="r">%s</div>' % html.escape("  ".join("%s %s" % (r["emoji"] or r["kind"], r["by"]) for r in m["reactions"])))
        out.append("</div>")
    out.append("</main><script>%s</script></body></html>" % JS)
    return "\n".join(out)


def export(a, src, store, msgs_all, tz):
    out = os.path.abspath(os.path.expanduser(a.output))
    common.prepare_output(out, a.overwrite, sources.InputError)
    os.makedirs(out, exist_ok=True)
    only = {x.strip().lower() for x in a.only.split(",")} if a.only else {"html", "txt", "csv", "attachments"}
    if a.xlsx:
        only.add("xlsx")
    if a.json_out:
        only.add("json")
    if a.pdf:
        only.add("pdf")
    if a.no_attachments:
        only.discard("attachments")
    if "pdf" in only:
        only.add("html")
    finder = AttachmentFinder(src)
    by_chat = {}
    for m in msgs_all:
        by_chat.setdefault(m["chat"], []).append(m)
    chats = [store.chats[c] for c in by_chat if c in store.chats]
    chats.sort(key=lambda c: (c["last"] is None, -(c["last"].timestamp() if c["last"] else 0)))
    os.makedirs(os.path.join(out, "conversations"), exist_ok=True)
    stats = {"conversations": 0, "messages": 0, "attachments_copied": 0, "attachments_missing": 0, "heic": 0, "files": []}
    warnings = []
    rows = []
    index = []
    used_names = set()
    browser = common.find_browser() if "pdf" in only else None
    if "pdf" in only and not browser:
        warnings.append("No Chrome, Edge or Chromium found, so no PDFs were made. Open a conversation's .html file and use Print > Save as PDF.")
    for n, ch in enumerate(chats, 1):
        msgs = by_chat[ch["id"]]
        base = common.safe_name(ch["title"], "conversation", 60)
        name = base
        k = 2
        while name.lower() in used_names:
            name = "%s (%d)" % (base, k)
            k += 1
        used_names.add(name.lower())
        att_dir = os.path.join(out, "attachments", name)
        copied = {}

        def att_html(x, _att_dir=att_dir, _name=name, _copied=copied):
            label = x.get("name") or "attachment"
            kind = _kind(x)
            rel = None
            if "attachments" in only:
                key = x.get("source")
                if key in _copied:
                    rel = _copied[key]
                else:
                    hit = finder.find(x.get("source"))
                    if hit:
                        os.makedirs(_att_dir, exist_ok=True)
                        dest = common.unique_path(os.path.join(_att_dir, common.safe_name(label, "file", 120)))
                        try:
                            if hit[0] == "backup":
                                src.backup.copy_to(hit[1], dest)
                            else:
                                shutil.copyfile(hit[1], dest)
                            rel = "../attachments/%s/%s" % (_name, os.path.basename(dest))
                            stats["attachments_copied"] += 1
                        except Exception:
                            rel = None
                    if rel is None:
                        stats["attachments_missing"] += 1
                    _copied[key] = rel
            if rel is None:
                return '<div class="att">\U0001F4CE %s <span class="note">(%s)</span></div>' % (html.escape(label), "not in the backup" if src.kind == "backup" else "not found") if "attachments" in only \
                    else '<div class="att">\U0001F4CE %s</div>' % html.escape(label)
            href = html.escape(rel.replace(" ", "%20").replace("#", "%23"), quote=True)
            low = label.lower()
            if kind == "image" and low.endswith(HEIC):
                stats["heic"] += 1
                return '<img src="%s" alt="%s"><a class="note" href="%s">%s</a>' % (href, html.escape(label, quote=True), href, html.escape(label))
            if kind == "image":
                return '<img src="%s" alt="%s" loading="lazy">' % (href, html.escape(label, quote=True))
            if kind == "video":
                return '<video controls preload="none" src="%s"></video>' % href
            if kind == "audio":
                return '<audio controls preload="none" src="%s"></audio><a class="note" href="%s">%s</a>' % (href, href, html.escape(label))
            return '<div class="att">\U0001F4CE <a href="%s">%s</a></div>' % (href, html.escape(label))

        f = common.local(ch["first"], tz)
        l_ = common.local(ch["last"], tz)
        sub = "%d messages%s \u00b7 times in %s%s" % (len(msgs), (" \u00b7 %s to %s" % (f.date(), l_.date())) if f and l_ else "", common.tz_label(tz),
                                    (" \u00b7 " + ", ".join(store.name_for(h) + ("" if store.name_for(h) == h else " (%s)" % h) for h in ch["members"])) if ch["members"] else "")
        page = _conv_html(ch["title"], sub, msgs, tz, a.me, att_html)
        if "html" in only:
            p = os.path.join(out, "conversations", name + ".html")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(page)
        if "txt" in only:
            with open(os.path.join(out, "conversations", name + ".txt"), "w", encoding="utf-8") as fh:
                fh.write("%s\n%s\n\n" % (ch["title"], sub))
                for m in msgs:
                    fh.write(_line(m, tz, a.me) + "\n")
        if browser:
            os.makedirs(os.path.join(out, "pdf"), exist_ok=True)
            if not common.browser_pdf(browser, os.path.join(out, "conversations", name + ".html"), os.path.join(out, "pdf", name + ".pdf")):
                warnings.append("PDF failed for %s" % ch["title"])
            else:
                stats["pdf"] = stats.get("pdf", 0) + 1
        index.append((name, ch, len(msgs), f, l_))
        for m in msgs:
            d = common.local(m["date"], tz)
            rows.append([ch["title"], d.replace(tzinfo=None) if d else None, a.me if m["from_me"] else m["sender"],
                         "" if m["from_me"] else (m["handle"] or ""), m["service"] or "", (m["text"] or "").replace("\ufffc", "").strip() or (m["event"] or ""),
                         "; ".join(x.get("name") or "" for x in m["attachments"]),
                         "; ".join("%s %s" % (r["by"], r["kind"]) for r in m["reactions"]), "yes" if m["edited"] else ""])
        stats["conversations"] += 1
        stats["messages"] += len(msgs)
    headers = ["Conversation", "Date (%s)" % common.tz_label(tz), "From", "Number or email", "Service", "Message", "Attachments", "Reactions", "Edited"]
    if "csv" in only:
        tablekit.write_csv(os.path.join(out, "messages.csv"), headers, rows)
        stats["files"].append("messages.csv")
    if "xlsx" in only:
        tablekit.write_xlsx(os.path.join(out, "messages.xlsx"), [("Messages", headers, rows, [28, 17, 20, 18, 9, 70, 30, 24, 7])])
        stats["files"].append("messages.xlsx")
    if "json" in only:
        with open(os.path.join(out, "messages.json"), "w", encoding="utf-8") as fh:
            json.dump([dict(zip(headers, r)) for r in rows], fh, ensure_ascii=False, indent=1, default=str)
        stats["files"].append("messages.json")
    if "html" in only:
        lis = []
        for name, ch, n, f, l_ in index:
            lis.append('<tr><td><a href="conversations/%s.html">%s</a></td><td>%d</td><td>%s</td><td>%s</td></tr>' % (
                html.escape(name.replace("#", "%23").replace("?", "%3F"), quote=True), html.escape(ch["title"]), n, f.date() if f else "", l_.date() if l_ else ""))
        with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as fh:
            fh.write('<!DOCTYPE html><html><head><meta charset="utf-8"><title>Messages</title><style>body{font:15px -apple-system,Segoe UI,Arial,sans-serif;max-width:900px;margin:20px auto;padding:0 14px}'
                     'table{border-collapse:collapse;width:100%%}td,th{border-bottom:1px solid #eee;padding:6px;text-align:left}input{padding:6px 10px;width:100%%;max-width:360px;margin:8px 0}</style></head><body>'
                     '<h1>Messages</h1><p>%s \u00b7 %d conversations \u00b7 %d messages</p><input id="q" placeholder="Filter conversations">'
                     '<table><thead><tr><th>Conversation</th><th>Messages</th><th>First</th><th>Last</th></tr></thead><tbody>%s</tbody></table>'
                     "<script>document.getElementById('q').addEventListener('input',function(){var q=this.value.toLowerCase();document.querySelectorAll('tbody tr').forEach(function(r){r.style.display=r.textContent.toLowerCase().indexOf(q)<0?'none':''})})</script></body></html>"
                     % (html.escape(src.describe()), stats["conversations"], stats["messages"], "\n".join(lis)))
        stats["files"].insert(0, "index.html")
    if stats.get("pdf"):
        stats["files"].append("pdf/")
    if stats["attachments_missing"]:
        warnings.append("%d attachments are listed in the messages but aren't in this %s (deleted, offloaded to iCloud, or never downloaded)."
                        % (stats["attachments_missing"], "backup" if src.kind == "backup" else "folder"))
    if stats["heic"]:
        warnings.append("%d photos are HEIC: Safari shows them inline; Chrome, Edge and Firefox show a link instead." % stats["heic"])
    return {"output": out, **stats, "warnings": warnings}


def to_md(r):
    out = []
    if r.get("mode") == "list":
        out.append("**%s:** %d conversations, %d messages\n" % (r["source"], len(r["chats"]), sum(c["messages"] for c in r["chats"])))
        out.append(common.md_table([[c["n"], c["title"], c["messages"], c["first"] or "", c["last"] or "", "group" if c["group"] else ""] for c in r["chats"][:r["shown"]]],
                                   ["#", "Conversation", "Messages", "First", "Last", ""]))
        if r["shown"] < len(r["chats"]):
            out.append("\n%d more; use --limit 0 for all." % (len(r["chats"]) - r["shown"]))
    elif r.get("mode") == "count":
        out.append("**%d messages** by %s\n" % (r["total"], r["by"]))
        out.append(common.md_table(r["counts"], [r["by"].title(), "Messages"]))
    elif r.get("mode") == "search":
        out.append("**%d matching message%s**%s\n" % (r["total"], "" if r["total"] == 1 else "s", " (showing %d)" % len(r["lines"]) if r["total"] > r["hits_shown"] else ""))
        if not r["total"]:
            out.append("No message has all of those words. Try fewer or different words, or drop the date and sender filters.")
        cur = None
        for chat, line, hit in r["lines"]:
            if chat != cur:
                out.append("\n**%s**\n" % chat)
                cur = chat
            out.append(("- " if hit else "  - ") + line.replace("\n", " "))
    else:
        out.append("**Done:** %d conversations, %d messages exported to `%s`\n" % (r["conversations"], r["messages"], r["output"]))
        out.append(common.md_table([["Attachments copied", r["attachments_copied"]], ["Attachments missing", r["attachments_missing"]]], ["", ""]))
        out.append("\nOpen `index.html` to browse. Files: " + ", ".join("`%s`" % f for f in r["files"]) + ", `conversations/`" + (", `attachments/`" if r["attachments_copied"] else ""))
    for w in r.get("warnings", []):
        out.append("\n- Warning: " + w)
    return "\n".join(out)


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        tz = common.tz_from_arg(a.tz)
        src = sources.Source(a)
        db = src.messages_db()
        contacts = {}
        if a.contacts:
            contacts = mk.load_contacts(os.path.expanduser(a.contacts))
        else:
            ab = src.addressbook_db()
            if ab:
                contacts = mk.load_contacts(ab)
        store = mk.Store(db, contacts)
        chat_ids = None
        if a.chat:
            found = []
            for q in a.chat:
                found += store.find_chats(q)
            if not found:
                import difflib
                names = sorted({c["title"] for c in store.chats.values() if c["title"]})
                close = []
                for q in a.chat:
                    close += difflib.get_close_matches(q, names, n=3, cutoff=0.5)
                    close += [n for n in names if any(difflib.SequenceMatcher(None, q.lower(), w.lower()).ratio() > 0.75 for w in n.split())]
                close = list(dict.fromkeys(close))[:5]
                hint = (" Did you mean: %s?" % ", ".join(close)) if close else " Run without --chat to list them."
                raise sources.InputError("no conversation matches %s.%s" % (", ".join(a.chat), hint))
            chat_ids = {c["id"] for c in found}
        warnings = list(src.warnings)
        if not contacts and src.kind != "backup":
            warnings.append("No contact names available, so people show as numbers. Add --contacts contacts.vcf to show names.")
        if a.output:
            msgs = _filter(store.messages(chat_ids), a, tz)
            if not msgs:
                raise sources.InputError("no messages match those filters")
            r = export(a, src, store, msgs, tz)
            r["warnings"] = warnings + r["warnings"]
            r["source"] = src.describe()
            common.emit(r, a.json, to_md)
            return 0
        if a.search or a.sender or a.has or a.count_by or a.after or a.before:
            msgs_all = store.messages(chat_ids)
            msgs = _filter(msgs_all, a, tz)
            if a.count_by:
                r = {"mode": "count", "by": a.count_by, "total": len(msgs), "counts": _count(msgs, a.count_by, tz, store), "warnings": warnings}
            else:
                lim = a.limit or len(msgs)
                lines = []
                pos = {id(m): i for i, m in enumerate(msgs_all)}
                shown = set()
                hit_ids = {id(m) for m in msgs}
                for m in msgs[-lim:] if not a.search else msgs[:lim]:
                    i = pos[id(m)]
                    lo, hi = max(0, i - a.context), min(len(msgs_all), i + a.context + 1)
                    for j in range(lo, hi):
                        x = msgs_all[j]
                        if x["chat"] != m["chat"] or j in shown:
                            continue
                        shown.add(j)
                        lines.append((store.chats.get(x["chat"], {}).get("title", "?"), _line(x, tz, a.me), id(x) in hit_ids))
                r = {"mode": "search", "total": len(msgs), "hits_shown": min(lim, len(msgs)), "lines": lines, "warnings": warnings}
            r["source"] = src.describe()
            common.emit(r, a.json, to_md)
            return 0
        chats = store.chat_list() if chat_ids is None else [c for c in store.chat_list() if c["id"] in chat_ids]
        chats = [c for c in chats if c["count"]]
        rows = []
        for n, c in enumerate(chats, 1):
            f, l_ = common.local(c["first"], tz), common.local(c["last"], tz)
            rows.append({"n": n, "id": c["id"], "title": c["title"], "messages": c["count"], "first": str(f.date()) if f else None,
                         "last": str(l_.date()) if l_ else None, "group": c["group"], "members": c["members"]})
        lim = a.limit or len(rows)
        r = {"mode": "list", "source": src.describe(), "chats": rows, "shown": min(lim, len(rows)), "warnings": warnings}
        if a.json:
            r["chats"] = rows
        common.emit(r, a.json, to_md)
        return 0
    except (sources.InputError, ValueError) as e:
        common.fail(str(e))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
