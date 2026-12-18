"""Read phone backups made by Finder or iTunes (Manifest.db layout, iOS 10 and later), encrypted or not.

A backup folder holds Info.plist, Manifest.plist, Manifest.db (an SQLite list of every file with its
domain and path) and the files themselves, renamed to SHA-1 hashes in 256 two-letter subfolders.
Encrypted backups wrap one key per protection class in the BackupKeyBag; the password unlocks them
(PBKDF2-SHA256 then PBKDF2-SHA1), and those unwrap Manifest.db's key and each file's own key.
"""
import datetime as dt
import hashlib
import os
import plistlib
import shutil
import sqlite3
import struct
import tempfile
import zipfile

import aeskit

__all__ = ["Backup", "BackupError", "find_backups", "file_id", "open_input", "APPLE_EPOCH", "apple_time", "ro_uri", "make_tmp"]


def ro_uri(path, immutable=False):
    """SQLite URI that opens path read-only; any character in the path is safe (#, %, ?)."""
    import urllib.parse
    p = os.path.abspath(path).replace(os.sep, "/")
    if not p.startswith("/"):
        p = "/" + p  # Windows drive letters
    return "file:%s?mode=ro%s" % (urllib.parse.quote(p, safe="/:"), "&immutable=1" if immutable else "")


def make_tmp():
    """A private temp folder that is deleted when the script exits (it can hold decrypted data)."""
    import atexit
    d = tempfile.mkdtemp(prefix="pbx-")
    atexit.register(shutil.rmtree, d, True)
    return d

APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)


class BackupError(Exception):
    pass


def apple_time(v):
    """Seconds (or nanoseconds) since 2001-01-01 UTC to an aware datetime; None for 0/None."""
    if v in (None, 0, "", b""):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if abs(v) > 1e11:  # nanoseconds (iOS 11+ messages)
        v /= 1e9
    try:
        return APPLE_EPOCH + dt.timedelta(seconds=v)
    except OverflowError:
        return None


def file_id(domain, path):
    return hashlib.sha1(("%s-%s" % (domain, path)).encode("utf-8")).hexdigest()


def _is_backup_dir(p):
    return os.path.isfile(os.path.join(p, "Manifest.db")) or os.path.isfile(os.path.join(p, "Manifest.plist")) \
        or os.path.isfile(os.path.join(p, "Manifest.mbdb"))


def find_backups(path):
    """Backup folders at or one or two levels under path (e.g. the MobileSync/Backup folder)."""
    path = os.path.abspath(os.path.expanduser(path))
    if _is_backup_dir(path):
        return [path]
    out = []
    if os.path.isdir(path):
        for name in sorted(os.listdir(path)):
            p = os.path.join(path, name)
            if os.path.isdir(p):
                if _is_backup_dir(p):
                    out.append(p)
                else:
                    try:
                        for n2 in sorted(os.listdir(p)):
                            p2 = os.path.join(p, n2)
                            if os.path.isdir(p2) and _is_backup_dir(p2):
                                out.append(p2)
                    except OSError:
                        pass
    return out


def default_backup_roots():
    home = os.path.expanduser("~")
    roots = [os.path.join(home, "Library", "Application Support", "MobileSync", "Backup")]
    for env in ("APPDATA", "USERPROFILE"):
        base = os.environ.get(env)
        if base:
            roots.append(os.path.join(base, "Apple Computer", "MobileSync", "Backup"))
            roots.append(os.path.join(base, "Apple", "MobileSync", "Backup"))
            roots.append(os.path.join(base, "AppData", "Roaming", "Apple Computer", "MobileSync", "Backup"))
            roots.append(os.path.join(base, "Apple", "MobileSync", "Backup"))
    return [r for r in dict.fromkeys(roots) if os.path.isdir(r)]


def _safe_extract(zf, dest, names=None):
    dest = os.path.realpath(dest)
    for info in zf.infolist():
        if names is not None and info.filename not in names:
            continue
        if info.is_dir():
            continue
        target = os.path.realpath(os.path.join(dest, info.filename))
        if not target.startswith(dest + os.sep):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)


def open_input(path, tmp):
    """Unzip a .zip input into tmp and return the folder; return other paths unchanged."""
    if os.path.isfile(path) and zipfile.is_zipfile(path):
        d = tempfile.mkdtemp(prefix="pbx-zip-", dir=tmp)
        with zipfile.ZipFile(path) as zf:
            _safe_extract(zf, d)
        return d
    return path


# ---------- NSKeyedArchiver (the per-file metadata blob in Manifest.db) ----------

def unarchive(data):
    """Decode an NSKeyedArchiver binary plist into plain dicts/lists/bytes."""
    try:
        pl = plistlib.loads(data)
    except Exception:
        return None
    if not isinstance(pl, dict) or "$objects" not in pl:
        return pl
    objs = pl["$objects"]
    seen = {}

    def res(v, depth=0):
        if isinstance(v, plistlib.UID):
            i = v.data
            if i in seen:
                return seen[i]
            o = objs[i]
            if o == "$null":
                return None
            if isinstance(o, dict):
                if "NS.data" in o:
                    r = o["NS.data"]
                elif "NS.string" in o:
                    r = o["NS.string"]
                elif "NS.time" in o:
                    r = apple_time(o["NS.time"])
                elif "NS.objects" in o and "NS.keys" in o:
                    r = {res(k, depth + 1): res(x, depth + 1) for k, x in zip(o["NS.keys"], o["NS.objects"])}
                elif "NS.objects" in o:
                    r = [res(x, depth + 1) for x in o["NS.objects"]]
                else:
                    r = {}
                    seen[i] = r
                    for k, x in o.items():
                        if k != "$class" and depth < 20:
                            r[k] = res(x, depth + 1)
                    return r
                seen[i] = r
                return r
            return o
        return v

    top = pl.get("$top", {})
    root = top.get("root")
    return res(root) if root is not None else None


# ---------- keybag ----------

def _parse_keybag(blob):
    i = 0
    head = {}
    classes = {}
    cur = None
    uuid_seen = 0
    while i + 8 <= len(blob):
        tag = blob[i:i + 4].decode("ascii", "replace")
        ln = struct.unpack(">I", blob[i + 4:i + 8])[0]
        val = blob[i + 8:i + 8 + ln]
        i += 8 + ln
        if ln == 4 and tag not in ("UUID",):
            v = struct.unpack(">I", val)[0]
        else:
            v = val
        if tag == "UUID":
            uuid_seen += 1
            if uuid_seen == 1:
                head["UUID"] = val
                continue
            if cur is not None and "CLAS" in cur:
                classes[cur["CLAS"]] = cur
            cur = {"UUID": val}
            continue
        if cur is None:
            head[tag] = v
        else:
            cur[tag] = v
    if cur is not None and "CLAS" in cur:
        classes[cur["CLAS"]] = cur
    return head, classes


class Backup:
    def __init__(self, path, password=None, tmp=None):
        self.path = os.path.abspath(path)
        if not _is_backup_dir(self.path):
            raise BackupError("%s is not a phone backup folder (no Manifest.db or Manifest.plist)" % path)
        if os.path.isfile(os.path.join(self.path, "Manifest.mbdb")) and not os.path.isfile(os.path.join(self.path, "Manifest.db")):
            raise BackupError("this backup is from iOS 9 or earlier (Manifest.mbdb), which isn't supported")
        self.tmp = tmp or make_tmp()
        self.info = self._plist("Info.plist") or {}
        self.manifest = self._plist("Manifest.plist") or {}
        self.status = self._plist("Status.plist") or {}
        self.encrypted = bool(self.manifest.get("IsEncrypted"))
        self.class_keys = {}
        self._db = None
        self._entries = None
        if self.encrypted:
            if password is None:
                raise BackupError("this backup is encrypted: give the backup password (--password-env or --password-file)")
            self._unlock(password)
        dbp = os.path.join(self.path, "Manifest.db")
        if not os.path.isfile(dbp):
            raise BackupError("Manifest.db is missing: the backup is incomplete or still being made")
        if self.encrypted:
            mk = self.manifest.get("ManifestKey")
            if not mk:
                raise BackupError("encrypted backup has no ManifestKey (iOS 10.1 or earlier isn't supported)")
            cls = struct.unpack("<I", mk[:4])[0]
            key = aeskit.aes_unwrap(self._class_key(cls), mk[4:])
            with open(dbp, "rb") as f:
                plain = aeskit.cbc_decrypt(key, f.read())
            if not plain.startswith(b"SQLite format 3"):
                raise BackupError("Manifest.db did not decrypt to a database")
            dbp = os.path.join(self.tmp, "Manifest-decrypted.db")
            with open(dbp, "wb") as f:
                f.write(plain)
        else:
            # work on a copy: SQLite may add -wal/-shm files next to a database it opens
            src = dbp
            dbp = os.path.join(self.tmp, "Manifest.db")
            shutil.copyfile(src, dbp)
            for x in ("-wal", "-shm"):
                if os.path.isfile(src + x):
                    shutil.copyfile(src + x, dbp + x)
        try:
            self._db = sqlite3.connect(ro_uri(dbp), uri=True)
            self._db.execute("select count(*) from Files").fetchone()
        except sqlite3.Error as e:
            raise BackupError("can't read Manifest.db: %s" % e)

    def _plist(self, name):
        p = os.path.join(self.path, name)
        if not os.path.isfile(p):
            return None
        try:
            with open(p, "rb") as f:
                return plistlib.load(f)
        except Exception:
            return None

    def _unlock(self, password):
        kb = self.manifest.get("BackupKeyBag")
        if not kb:
            raise BackupError("encrypted backup has no BackupKeyBag in Manifest.plist")
        head, classes = _parse_keybag(kb)
        pw = password.encode("utf-8") if isinstance(password, str) else password
        if "DPSL" in head and "DPIC" in head:
            pw = hashlib.pbkdf2_hmac("sha256", pw, head["DPSL"], head["DPIC"], 32)
        kek = hashlib.pbkdf2_hmac("sha1", pw, head["SALT"], head["ITER"], 32)
        ok = 0
        for cls, c in classes.items():
            if "WPKY" not in c:
                continue
            if c.get("WRAP", 0) & 2:
                try:
                    self.class_keys[cls] = aeskit.aes_unwrap(kek, c["WPKY"])
                    ok += 1
                except aeskit.WrongKey:
                    raise BackupError("wrong backup password")
        if not ok:
            raise BackupError("no class keys could be unlocked")

    def _class_key(self, cls):
        k = self.class_keys.get(cls)
        if k is None:
            raise BackupError("no key for protection class %s" % cls)
        return k

    # ----- listing -----
    def entries(self):
        """All rows: dicts with id, domain, path, kind (file/dir/link), blob."""
        if self._entries is None:
            kinds = {1: "file", 2: "dir", 4: "link"}
            self._entries = [
                {"id": r[0], "domain": r[1], "path": r[2] or "", "kind": kinds.get(r[3], "other"), "blob": r[4]}
                for r in self._db.execute("select fileID, domain, relativePath, flags, file from Files")]
        return self._entries

    def files(self):
        return [e for e in self.entries() if e["kind"] == "file"]

    def find(self, domain, path):
        r = self._db.execute("select fileID, domain, relativePath, flags, file from Files where domain=? and relativePath=?",
                             (domain, path)).fetchone()
        if not r:
            return None
        return {"id": r[0], "domain": r[1], "path": r[2], "kind": {1: "file", 2: "dir", 4: "link"}.get(r[3], "other"), "blob": r[4]}

    def find_listed(self, candidates):
        """First candidate listed in Manifest.db as a file, whether or not its data is present."""
        for d, p in candidates:
            e = self.find(d, p)
            if e and e["kind"] == "file":
                return e
        return None

    def find_any(self, candidates):
        for d, p in candidates:
            e = self.find(d, p)
            if e and e["kind"] == "file" and self.has_data(e):
                return e
        return None

    def under(self, domain, prefix):
        q = "select fileID, domain, relativePath, flags, file from Files where domain=? and flags=1 and relativePath like ? escape '\\'"
        pat = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return [{"id": r[0], "domain": r[1], "path": r[2], "kind": "file", "blob": r[4]} for r in self._db.execute(q, (domain, pat))]

    def meta(self, e):
        if "meta" not in e:
            m = unarchive(e["blob"]) if e.get("blob") else None
            e["meta"] = m if isinstance(m, dict) else {}
        return e["meta"]

    def data_path(self, e):
        return os.path.join(self.path, e["id"][:2], e["id"])

    def has_data(self, e):
        p = self.data_path(e)
        return os.path.isfile(p) or os.path.isfile(os.path.join(self.path, e["id"]))

    def size(self, e):
        m = self.meta(e)
        if m.get("Size") is not None:
            return int(m["Size"])
        p = self.data_path(e)
        return os.path.getsize(p) if os.path.isfile(p) else 0

    def mtime(self, e):
        m = self.meta(e)
        for k in ("LastModified", "Birth"):
            v = m.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return dt.datetime.fromtimestamp(v, dt.timezone.utc)
        return None

    def _raw_path(self, e):
        p = self.data_path(e)
        if not os.path.isfile(p):
            p2 = os.path.join(self.path, e["id"])
            if os.path.isfile(p2):
                return p2
            raise BackupError("file data is missing from the backup: %s %s" % (e["domain"], e["path"]))
        return p

    def _file_key(self, e):
        m = self.meta(e)
        ek = m.get("EncryptionKey")
        if isinstance(ek, dict):
            ek = ek.get("NS.data")
        if not ek:
            return None
        cls = m.get("ProtectionClass") or struct.unpack("<I", ek[:4])[0]
        return aeskit.aes_unwrap(self._class_key(cls), ek[4:])

    def copy_to(self, e, dest):
        """Write the file's real content to dest (decrypted when needed). Returns bytes written."""
        src = self._raw_path(e)
        os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
        if not self.encrypted:
            shutil.copyfile(src, dest)
            return os.path.getsize(dest)
        key = self._file_key(e)
        if key is None:
            shutil.copyfile(src, dest)
            return os.path.getsize(dest)
        size = self.meta(e).get("Size")
        iv = bytes(16)
        written = 0
        chunk = 8 << 20
        with open(src, "rb") as f, open(dest, "wb") as out:
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                plain = aeskit.cbc_decrypt(key, buf, iv)
                iv = buf[-16:]
                out.write(plain)
                written += len(plain)
            if size is not None and 0 <= int(size) <= written:
                out.truncate(int(size))
                written = int(size)
            elif written and size is None:
                # PKCS#7 padding
                out.flush()
        if size is None and written:
            with open(dest, "rb+") as out:
                out.seek(written - 1)
                pad = out.read(1)[0]
                if 1 <= pad <= 16:
                    out.truncate(written - pad)
                    written -= pad
        return written

    def read_bytes(self, e):
        p = os.path.join(self.tmp, "read-" + e["id"])
        self.copy_to(e, p)
        with open(p, "rb") as f:
            data = f.read()
        os.remove(p)
        return data

    def materialize(self, e, suffix=""):
        """Copy a file (and SQLite -wal/-shm companions) to the temp folder and return its path."""
        name = os.path.basename(e["path"]) or e["id"]
        d = os.path.join(self.tmp, e["id"][:12])
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, name + suffix)
        if not os.path.isfile(dest):
            self.copy_to(e, dest)
            for extra in ("-wal", "-shm"):
                x = self.find(e["domain"], e["path"] + extra)
                if x and x["kind"] == "file" and self.has_data(x):
                    try:
                        self.copy_to(x, dest + extra)
                    except BackupError:
                        pass
        return dest

    # ----- summary -----
    def device(self):
        i = self.info
        last = i.get("Last Backup Date") or self.status.get("Date")
        return {
            "name": i.get("Device Name") or i.get("Display Name"),
            "model": i.get("Product Type"),
            "ios": i.get("Product Version"),
            "backup_date": last.isoformat() if isinstance(last, dt.datetime) else None,
            "encrypted": self.encrypted,
            "full_backup": self.status.get("IsFullBackup"),
            "apps": len(i.get("Installed Applications") or []),
        }
