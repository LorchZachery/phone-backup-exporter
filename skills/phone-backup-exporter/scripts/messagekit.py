"""Read text messages (iMessage, SMS, RCS) from sms.db (phone) or chat.db (Mac).

Newer systems leave message.text empty and keep the words in attributedBody, an NSArchiver
"typedstream"; text_from_typedstream() pulls the string out. Dates count seconds (older) or
nanoseconds (newer) from 2001-01-01 UTC. Reactions are separate rows that point at their target.
"""
import os
import re
import sqlite3

from backupkit import apple_time, ro_uri

__all__ = ["text_from_typedstream", "load_contacts", "Store", "norm_handle", "REACTIONS"]

REACTIONS = {0: "loved", 1: "liked", 2: "disliked", 3: "laughed at", 4: "emphasized", 5: "questioned", 6: "reacted", 7: "sticker"}
REACTION_EMOJI = {0: "\u2764\ufe0f", 1: "\U0001F44D", 2: "\U0001F44E", 3: "\U0001F602", 4: "\u203c\ufe0f", 5: "\u2753", 6: "", 7: "\U0001F3F7"}
OBJ = "\ufffc"


def text_from_typedstream(blob):
    """The plain string inside an attributedBody typedstream, or None."""
    if not blob:
        return None
    blob = bytes(blob)
    i = blob.find(b"NSString")
    if i < 0:
        i = blob.find(b"NSMutableString")
        if i < 0:
            return None
    j = blob.find(b"\x2b", i)  # '+' marks the C string that follows
    if j < 0 or j + 1 >= len(blob):
        return None
    n = blob[j + 1]
    if n == 0x81:
        ln = int.from_bytes(blob[j + 2:j + 4], "little")
        start = j + 4
    elif n == 0x82:
        ln = int.from_bytes(blob[j + 2:j + 6], "little")
        start = j + 6
    elif n == 0x83:
        ln = int.from_bytes(blob[j + 2:j + 10], "little")
        start = j + 10
    else:
        ln = n
        start = j + 2
    raw = blob[start:start + ln]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        # damaged stream: keep the readable part before the first bad byte
        return raw[:e.start].decode("utf-8", "replace").rstrip()


def norm_handle(h):
    if not h:
        return ""
    h = str(h).strip()
    if "@" in h:
        return h.lower()
    d = re.sub(r"\D", "", h)
    return d[-10:] if len(d) >= 10 else d


def _cols(c, table):
    try:
        return {r[1] for r in c.execute("pragma table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def load_contacts(path):
    """Map normalized phone/email -> display name from a .vcf, AddressBook.sqlitedb or .abcddb."""
    out = {}
    if not path or not os.path.isfile(path):
        return out
    if path.lower().endswith((".vcf", ".vcard")):
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = re.sub(r"\r?\n[ \t]", "", f.read())
        for card in txt.split("BEGIN:VCARD")[1:]:
            name = None
            vals = []
            for line in card.splitlines():
                key, _, val = line.partition(":")
                k = key.split(";")[0].upper()
                if k.endswith("FN"):
                    name = val.strip()
                elif k.endswith("TEL") or k.endswith("EMAIL"):
                    vals.append(val.strip())
            if name:
                for v in vals:
                    if norm_handle(v):
                        out.setdefault(norm_handle(v), name)
        return out
    try:
        c = sqlite3.connect(ro_uri(path, immutable=True), uri=True)
        tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        if "ABPerson" in tables:
            names = {}
            for rid, first, last, org in c.execute("select ROWID, First, Last, Organization from ABPerson"):
                n = " ".join(x for x in (first, last) if x) or org
                if n:
                    names[rid] = n
            for rid, val in c.execute("select record_id, value from ABMultiValue where property in (3, 4)"):
                if rid in names and val and norm_handle(val):
                    out.setdefault(norm_handle(val), names[rid])
        elif "ZABCDRECORD" in tables:
            names = {}
            for pk, first, last, org in c.execute("select Z_PK, ZFIRSTNAME, ZLASTNAME, ZORGANIZATION from ZABCDRECORD"):
                n = " ".join(x for x in (first, last) if x) or org
                if n:
                    names[pk] = n
            for q in ("select ZOWNER, ZFULLNUMBER from ZABCDPHONENUMBER", "select ZOWNER, ZADDRESS from ZABCDEMAILADDRESS"):
                try:
                    for owner, val in c.execute(q):
                        if owner in names and val and norm_handle(val):
                            out.setdefault(norm_handle(val), names[owner])
                except sqlite3.Error:
                    pass
        c.close()
    except sqlite3.Error:
        pass
    return out


def _guid_of(assoc):
    if not assoc:
        return None
    s = str(assoc)
    if "/" in s:
        return s.split("/", 1)[1]
    if ":" in s:
        return s.split(":", 1)[1]
    return s


class Store:
    def __init__(self, db_path, contacts=None):
        try:
            self.c = sqlite3.connect(ro_uri(db_path), uri=True)
            self.c.execute("select count(*) from message").fetchone()
        except sqlite3.Error as e:
            raise ValueError("can't read the Messages database: %s" % e)
        self.contacts = contacts or {}
        self.handles = {r[0]: r[1] for r in self.c.execute("select ROWID, id from handle")}
        self.mcols = _cols(self.c, "message")
        self.ccols = _cols(self.c, "chat")
        self._load_chats()

    def name_for(self, handle):
        if not handle:
            return "Unknown"
        return self.contacts.get(norm_handle(handle)) or handle

    def _load_chats(self):
        sel = ["ROWID", "chat_identifier", "display_name" if "display_name" in self.ccols else "NULL",
               "service_name" if "service_name" in self.ccols else "NULL", "style" if "style" in self.ccols else "NULL"]
        self.chats = {}
        try:
            chat_rows = self.c.execute("select %s from chat" % ", ".join(sel)).fetchall()
        except sqlite3.Error:
            chat_rows = []
        for rid, ident, disp, service, style in chat_rows:
            self.chats[rid] = {"id": rid, "identifier": ident, "display_name": disp or "", "service": service,
                               "group": style == 43, "members": [], "count": 0, "first": None, "last": None}
        try:
            for cid, hid in self.c.execute("select chat_id, handle_id from chat_handle_join"):
                if cid in self.chats and hid in self.handles:
                    self.chats[cid]["members"].append(self.handles[hid])
        except sqlite3.Error:
            pass
        self.msg_chat = {}
        try:
            for cid, mid in self.c.execute("select chat_id, message_id from chat_message_join"):
                self.msg_chat.setdefault(mid, cid)
        except sqlite3.Error:
            pass
        # messages that belong to no chat (damaged or minimal databases): one conversation per contact
        for mid, hid in self.c.execute("select ROWID, handle_id from message"):
            if mid not in self.msg_chat:
                cid = -(hid or 0) - 1
                if cid not in self.chats:
                    h = self.handles.get(hid)
                    self.chats[cid] = {"id": cid, "identifier": h or "unknown", "display_name": "", "service": None,
                                       "group": False, "members": [h] if h else [], "count": 0, "first": None, "last": None}
                self.msg_chat[mid] = cid
        for ch in self.chats.values():
            if not ch["group"] and len(ch["members"]) > 1:
                ch["group"] = True
            if ch["display_name"]:
                ch["title"] = ch["display_name"]
            elif ch["members"]:
                ch["title"] = ", ".join(self.name_for(h) for h in ch["members"])
            else:
                ch["title"] = self.name_for(ch["identifier"])
        # message counts and date range per chat
        at = "associated_message_type" in self.mcols
        q = "select ROWID, date%s from message" % (", coalesce(associated_message_type, 0)" if at else ", 0")
        for mid, date, atype in self.c.execute(q):
            ch = self.chats.get(self.msg_chat.get(mid))
            if ch is None or 2000 <= atype < 4000:
                continue
            d = apple_time(date)
            ch["count"] += 1
            if d and (ch["first"] is None or d < ch["first"]):
                ch["first"] = d
            if d and (ch["last"] is None or d > ch["last"]):
                ch["last"] = d

    def chat_list(self):
        return sorted(self.chats.values(), key=lambda c: (c["last"] is None, c["last"] and -c["last"].timestamp()))

    def find_chats(self, query):
        """Chats whose title, identifier or member numbers match (id number, name or digits)."""
        if query is None:
            return list(self.chats.values())
        q = str(query).strip()
        if q.isdigit() and len(q) < 6 and not q.startswith("0"):
            listed = [c for c in self.chat_list() if c["count"]]  # the numbers messages.py prints
            if 1 <= int(q) <= len(listed):
                return [listed[int(q) - 1]]
        ql = q.lower()
        qn = norm_handle(q) if re.search(r"\d{4}", q) or "@" in q else None

        def num_hit(h):
            n = norm_handle(h)
            return bool(qn) and (n == qn or (len(qn) >= 4 and n.endswith(qn)))
        by_title, by_member = [], []
        for ch in self.chats.values():
            if ql in ch["title"].lower() or ql in (ch["identifier"] or "").lower() or (not ch["group"] and num_hit(ch["identifier"] or "")):
                by_title.append(ch)
            elif any(ql in h.lower() or ql in self.name_for(h).lower() or num_hit(h) for h in ch["members"]):
                by_member.append(ch)
        out = by_title or by_member
        return out

    def messages(self, chat_ids=None, tz=None):
        """Messages (oldest first) with reactions folded in. chat_ids=None means all chats."""
        mc = self.mcols
        want = ["ROWID", "guid", "text", "attributedBody", "handle_id", "date", "is_from_me", "service",
                "associated_message_guid", "associated_message_type", "associated_message_emoji", "item_type",
                "group_action_type", "group_title", "other_handle", "cache_has_attachments", "date_edited",
                "date_retracted", "is_audio_message", "expressive_send_style_id", "thread_originator_guid",
                "reply_to_guid", "subject", "balloon_bundle_id", "date_read", "date_delivered", "message_summary_info"]
        sel = [w if w in mc else "NULL" for w in want]
        rows = self.c.execute("select %s from message order by date, ROWID" % ", ".join(sel)).fetchall()
        atts = {}
        try:
            acols = _cols(self.c, "attachment")
            asel = ["j.message_id", "a.filename", "a.mime_type", "a.transfer_name" if "transfer_name" in acols else "NULL",
                    "a.total_bytes" if "total_bytes" in acols else "NULL", "a.is_sticker" if "is_sticker" in acols else "0"]
            for mid, fn, mime, tn, size, sticker in self.c.execute(
                    "select %s from message_attachment_join j join attachment a on a.ROWID = j.attachment_id order by j.ROWID" % ", ".join(asel)):
                atts.setdefault(mid, []).append({"source": fn, "mime": mime, "name": tn or (os.path.basename(fn) if fn else None),
                                                 "size": size, "sticker": bool(sticker)})
        except sqlite3.Error:
            pass
        out = []
        by_guid = {}
        reactions = []
        for r in rows:
            d = dict(zip(want, r))
            cid = self.msg_chat.get(d["ROWID"])
            if chat_ids is not None and cid not in chat_ids:
                continue
            atype = d["associated_message_type"] or 0
            sender_handle = self.handles.get(d["handle_id"])
            if not sender_handle and cid in self.chats and not self.chats[cid]["group"] and self.chats[cid]["members"]:
                sender_handle = self.chats[cid]["members"][0]
            who = "Me" if d["is_from_me"] else self.name_for(sender_handle)
            if 2000 <= atype < 4000:
                reactions.append((d, who, atype))
                continue
            text = d["text"]
            if not text and d["attributedBody"]:
                text = text_from_typedstream(d["attributedBody"])
            m = {
                "id": d["ROWID"], "guid": d["guid"], "chat": cid, "date": apple_time(d["date"]),
                "from_me": bool(d["is_from_me"]), "sender": who, "handle": None if d["is_from_me"] else sender_handle,
                "service": d["service"], "text": text or "", "subject": d["subject"],
                "attachments": atts.get(d["ROWID"], []), "reactions": [],
                "edited": bool(d["date_edited"]), "unsent": bool(d["date_retracted"]),
                "audio": bool(d["is_audio_message"]), "effect": _effect(d["expressive_send_style_id"]),
                "reply_to": d["thread_originator_guid"], "event": None, "app": _app(d["balloon_bundle_id"]),
            }
            it = d["item_type"] or 0
            if it:
                m["event"] = self._event(it, d, who)
            if m["unsent"] and not m["text"] and not m["attachments"]:
                m["event"] = "%s unsent a message" % who
            out.append(m)
            if d["guid"]:
                by_guid[d["guid"]] = m
        for d, who, atype in reactions:
            target = by_guid.get(_guid_of(d["associated_message_guid"]))
            if not target:
                continue
            kind = atype % 1000
            if atype >= 3000:
                target["reactions"] = [x for x in target["reactions"] if not (x["by"] == who and x["kind_id"] == kind)]
            else:
                emoji = d["associated_message_emoji"] if kind == 6 and d["associated_message_emoji"] else REACTION_EMOJI.get(kind, "")
                target["reactions"] = [x for x in target["reactions"] if x["by"] != who] + \
                    [{"by": who, "kind_id": kind, "kind": REACTIONS.get(kind, "reacted"), "emoji": emoji}]
        return out

    def _event(self, it, d, who):
        other = self.name_for(self.handles.get(d["other_handle"])) if d["other_handle"] else "someone"
        if it == 1:
            return "%s %s %s" % (who, "removed" if d["group_action_type"] == 1 else "added", other)
        if it == 2:
            return "%s named the conversation \u201c%s\u201d" % (who, d["group_title"] or "")
        if it == 3:
            return "%s changed the group photo" % who if d["group_action_type"] else "%s left the conversation" % who
        if it == 4:
            return "%s shared a location" % who
        if it == 6:
            return "FaceTime call"
        return None


def _effect(style):
    if not style:
        return None
    s = str(style).rsplit(".", 1)[-1]
    return {"impact": "Slam", "loud": "Loud", "gentle": "Gentle", "invisibleink": "Invisible Ink"}.get(s, s)


def _app(bundle):
    if not bundle:
        return None
    b = str(bundle)
    if "URLBalloonProvider" in b:
        return None
    if "PeerPayment" in b:
        return "Apple Cash"
    if "Handwriting" in b:
        return "Handwritten message"
    if "DigitalTouch" in b:
        return "Digital Touch"
    return b.rsplit(":", 1)[-1].rsplit(".", 1)[-1] or None
