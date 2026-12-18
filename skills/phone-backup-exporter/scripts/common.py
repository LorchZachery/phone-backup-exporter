"""Small shared helpers: safe file names, time zones, markdown tables, browser PDFs."""
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

def safe_name(s, default="untitled", limit=80):
    s = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "-", str(s or "")).strip(" .-")
    return s[:limit].strip(" .-") or default


def unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 2
    while os.path.exists("%s (%d)%s" % (base, i, ext)):
        i += 1
    return "%s (%d)%s" % (base, i, ext)


def tz_from_arg(v):
    """None -> this computer's zone; 'UTC', '+02:00' or an IANA name like Europe/Paris."""
    if not v:
        return None
    if v.upper() in ("UTC", "Z", "GMT"):
        return dt.timezone.utc
    m = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})?", v)
    if m:
        mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
        return dt.timezone(dt.timedelta(minutes=-mins if m.group(1) == "-" else mins))
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(v)
    except Exception:
        raise ValueError("unknown time zone %r (use UTC, +02:00 or a name like America/Denver)" % v)


def local(d, tz):
    if d is None:
        return None
    return d.astimezone(tz) if tz is not None else d.astimezone()


def parse_day(s):
    if not s:
        return None
    try:
        d = dt.date.fromisoformat(s)
    except ValueError:
        raise ValueError("dates must look like 2024-05-31 (got %r)" % s)
    return d


_FOLD = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "})


def fold(t):
    """Lowercase and straighten curly quotes so "don't" finds "don\u2019t"."""
    return t.translate(_FOLD).lower()


def search_terms(q):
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


def md_table(rows, headers):
    def cell(v):
        return str("" if v is None else v).replace("|", "\\|").replace("\n", " ")
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows]
    return "\n".join(out)


def emit(result, as_json, to_md):
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    else:
        print(to_md(result))


def find_browser():
    env = os.environ.get("PBX_BROWSER")
    if env:
        return env if os.path.exists(env) else shutil.which(env)
    cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
             "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
             "/Applications/Chromium.app/Contents/MacOS/Chromium",
             "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"]
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            cands += [os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                      os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")]
    for c in cands:
        if os.path.exists(c):
            return c
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
                 "brave-browser", "chrome", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    return None


def browser_pdf(browser, html_path, pdf_path):
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
           "--disable-background-networking", "--disable-component-update", "--disable-sync",
           "--no-default-browser-check", "--no-pdf-header-footer", "--allow-file-access-from-files",
           "--print-to-pdf=%s" % pdf_path,
           "file://" + urllib.parse.quote(os.path.abspath(html_path).replace(os.sep, "/"), safe="/:")]
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.insert(1, "--no-sandbox")
    with tempfile.TemporaryDirectory() as prof:
        cmd.insert(1, "--user-data-dir=%s" % prof)
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False
    return os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0


def fail(msg, code=1):
    """Print the error (also as JSON on stdout when --json was asked for) and exit."""
    if "--json" in sys.argv[1:]:
        print(json.dumps({"error": msg}))
    print("Error: %s" % msg, file=sys.stderr)
    sys.exit(code)


MARKER = ".phone-backup-exporter"


def prepare_output(out, overwrite, InputError=ValueError):
    """Create an export folder. With --overwrite, an earlier export made by this tool
    (it holds a marker file) is emptied first, so old and new files never mix.
    Folders this tool didn't make are never emptied."""
    if os.path.isdir(out) and os.listdir(out):
        if not overwrite:
            raise InputError("%s already has files in it; pick a new folder or add --overwrite" % out)
        if not os.path.exists(os.path.join(out, MARKER)):
            raise InputError("%s has files that this tool didn't make, so --overwrite won't empty it; pick a new or empty folder" % out)
        for name in os.listdir(out):
            p = os.path.join(out, name)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, MARKER), "w") as f:
        f.write("Made by phone-backup-exporter. Re-running an export with --overwrite empties this folder first.\n")


def human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0


def tz_label(tz):
    """Short name of the zone times are shown in, for column headers and page footers."""
    if tz is None:
        n = dt.datetime.now().astimezone()
        return n.tzname() or n.strftime("UTC%z")
    key = getattr(tz, "key", None)
    return key or str(tz)
