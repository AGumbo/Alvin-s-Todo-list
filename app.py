"""Alvin's ToDo List - daily planner server. Python 3.8+, no extra packages needed."""
import json, smtplib, subprocess, sqlite3, threading, time, os, sys, ssl, re, hmac, hashlib, secrets, calendar
from urllib.parse import unquote, urlparse, parse_qs, urljoin
import urllib.request, urllib.error, urllib.robotparser, html
from datetime import datetime, timedelta, date, time as dtime
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("TODO_DATA_DIR", HERE)   # where config.json and todos.db live
DB = os.path.join(DATA, "todos.db")
WEB = os.environ.get("TODO_WEB") == "1"   # running online on web hosting (cPanel Python App) instead of on the Mac
os.makedirs(DATA, exist_ok=True)
VERSION = "1.28.0"
DEFAULT_CFG = {"smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_username": "", "smtp_password": "", "send_to": "",
               "port": 8000, "allow_network": False, "pin": "", "email_method": "smtp", "mac_notifications": False,
               "reminders_minutes": [60, 15]}

def load_cfg():
    p = os.path.join(DATA, "config.json")
    try:
        with open(p) as f: loaded = json.load(f)
        if not isinstance(loaded, dict): raise ValueError("not an object")
    except FileNotFoundError: loaded = {}
    except Exception:   # unreadable file: keep a copy for the user and start with defaults
        try: os.replace(p, p + ".broken")
        except OSError: pass
        loaded = {}
    old = [k for k in ("anthropic_api_key", "events_model") if k in loaded]   # settings of the removed Event scout
    if old:
        for k in old: loaded.pop(k)
        try:
            with open(p + ".tmp", "w") as f: json.dump({**DEFAULT_CFG, **loaded}, f, indent=2)
            os.replace(p + ".tmp", p); os.chmod(p, 0o600)
        except OSError: pass
    return {**DEFAULT_CFG, **loaded}

CFG = load_cfg()
if WEB: CFG["mac_notifications"] = False   # there is no Mac online

def save_cfg(**kw):
    """Update settings live and write config.json atomically (it holds the email password, so owner-only)."""
    CFG.update(kw); cp = os.path.join(DATA, "config.json")
    with open(cp + ".tmp", "w") as f: json.dump(CFG, f, indent=2)
    os.replace(cp + ".tmp", cp)
    try: os.chmod(cp, 0o600)
    except OSError: pass
PIN = str(CFG.get("pin", "") or "")
SHARE = bool(CFG.get("allow_network", False))
_kf = os.path.join(DATA, "secret.key")
if not os.path.exists(_kf):
    open(_kf, "w").write(secrets.token_hex(32))
SECRET = open(_kf).read().strip().encode()
FAILS = {}   # ip -> (wrong tries, locked until)
SECURE = "; Secure" if WEB else ""   # online the cookie only travels over https
def token(): return hmac.new(SECRET, PIN.encode(), hashlib.sha256).hexdigest()

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def setup():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            notes TEXT DEFAULT '', deadline TEXT, done INTEGER DEFAULT 0,
            warned INTEGER DEFAULT 0, overdue_sent INTEGER DEFAULT 0)""")
        c.execute("CREATE TABLE IF NOT EXISTS day_notes (day TEXT PRIMARY KEY, notes TEXT DEFAULT '')")
        c.execute("""CREATE TABLE IF NOT EXISTS note_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER, title TEXT NOT NULL, notes TEXT DEFAULT '',
                     priority INTEGER DEFAULT 2, deadline TEXT, status TEXT DEFAULT 'open', scheduled_for TEXT, task_id INTEGER, deleted INTEGER DEFAULT 0,
                     prev TEXT, log TEXT DEFAULT '[]', nrem INTEGER DEFAULT 0, created_at TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS notices (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, at TEXT, seen INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS categories (name TEXT PRIMARY KEY, color TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS repeats (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, notes TEXT,
                     due_time TEXT, category TEXT, priority INTEGER DEFAULT 0, freq TEXT, start TEXT, last_made TEXT, active INTEGER DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS goals (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, notes TEXT DEFAULT '',
                     scope TEXT, period TEXT, priority INTEGER DEFAULT 2, category TEXT, moved_to TEXT, task_id INTEGER, created_at TEXT)""")
        gh = {r[1] for r in c.execute("PRAGMA table_info(goals)")}
        for col, typ in (("parent_id", "INTEGER"), ("done", "INTEGER DEFAULT 0"), ("done_at", "TEXT")):
            if col not in gh: c.execute(f"ALTER TABLE goals ADD COLUMN {col} {typ}")
        have = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
        for col, typ in (("reminded", "TEXT"), ("archived", "INTEGER DEFAULT 0"), ("category", "TEXT"), ("series_id", "INTEGER"), ("note_task_id", "INTEGER"), ("missed", "INTEGER DEFAULT 0"), ("missed_at", "TEXT"), ("missed_by", "TEXT"), ("missed_reason", "TEXT")):
            if col not in have:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {typ}")
        for col in ("day", "due_time", "original_day", "done_at", "created_at"):
            if col not in have:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
        if "priority" not in have:
            c.execute("ALTER TABLE tasks ADD COLUMN priority INTEGER DEFAULT 0")
        # upgrade tasks from the older single-list version: use their deadline as the day
        c.execute("""UPDATE tasks SET day=substr(deadline,1,10), due_time=substr(deadline,12,5)
                     WHERE day IS NULL AND deadline IS NOT NULL AND deadline!=''""")
        c.execute("UPDATE tasks SET day=? WHERE day IS NULL", (date.today().isoformat(),))
        c.execute("UPDATE tasks SET due_time=NULL WHERE due_time=''")
        c.execute("UPDATE tasks SET reminded='60,15,A' WHERE reminded IS NULL AND warned=1")   # already reminded under the old single reminder
        c.execute("UPDATE tasks SET reminded='' WHERE reminded IS NULL")
        c.execute("UPDATE tasks SET original_day=day WHERE original_day IS NULL")
setup()

# ---------- add-ons: settings, templates, recap, weekly stats, per-item reminders ----------
def setup_extras():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, val TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS templates (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, title TEXT, notes TEXT DEFAULT '', category TEXT DEFAULT '', priority INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS item_reminders (key TEXT PRIMARY KEY)")
        if "weekdays" not in [r[1] for r in c.execute("PRAGMA table_info(repeats)")]:   # repeat on chosen days of the week
            c.execute("ALTER TABLE repeats ADD COLUMN weekdays TEXT DEFAULT ''")
        c.execute("CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, author TEXT DEFAULT '', month TEXT NOT NULL, rating INTEGER DEFAULT 0, notes TEXT DEFAULT '', added TEXT)")
        for col, ddl in (("status", "TEXT DEFAULT 'read'"), ("started", "TEXT DEFAULT ''"), ("finished", "TEXT DEFAULT ''"), ("series_id", "INTEGER")):   # books: read or reading now, and when it was started
            if col not in [r[1] for r in c.execute("PRAGMA table_info(books)")]: c.execute("ALTER TABLE books ADD COLUMN %s %s" % (col, ddl))
        # bookmarks: the page you are on in a book, one per book per day (a later save that day replaces it)
        # quotes and notes from a book (with the page, if given), and a reading goal per year
        c.execute("CREATE TABLE IF NOT EXISTS book_quotes (id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER NOT NULL, page INTEGER, text TEXT NOT NULL, day TEXT, added TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS book_goals (year TEXT PRIMARY KEY, goal INTEGER NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS book_marks (id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER NOT NULL, page INTEGER NOT NULL, day TEXT NOT NULL, added TEXT, UNIQUE(book_id, day))")
        c.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, day TEXT NOT NULL, time TEXT, venue TEXT DEFAULT '', url TEXT DEFAULT '', summary TEXT DEFAULT '', source TEXT DEFAULT 'web', status TEXT DEFAULT 'new', task_id INTEGER, token TEXT, sent TEXT DEFAULT '', found_at TEXT, UNIQUE(title, day))")
        for col in ("organizer", "category", "county"):
            if col not in [r[1] for r in c.execute("PRAGMA table_info(events)")]:
                c.execute("ALTER TABLE events ADD COLUMN %s TEXT DEFAULT ''" % col)
setup_extras()

STAMP_RE = re.compile(r"\s\u2039(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})\u203a\s*$")   # " <2026-11-06T09:25>" at the end of a note line

def strip_stamps(notes):
    return "\n".join(STAMP_RE.sub("", l) for l in (notes or "").split("\n"))

def stamp_for(ts=None):
    ts = (ts or "")[:16]
    return ts if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", ts) else now_iso()[:16]

def stamped(line, ts=None):
    return line.rstrip() + " \u2039%s\u203a" % stamp_for(ts)

def migrate_stamps():
    """Every note in a Monthly/Yearly card carries the date and time it was added. Older notes get their card's date."""
    with db() as c:
        for g in c.execute("SELECT id,notes,created_at FROM goals WHERE notes IS NOT NULL AND notes!=''").fetchall():
            out, changed = [], False
            for l in g["notes"].split("\n"):
                if l.strip() and not STAMP_RE.search(l): l, changed = stamped(l, g["created_at"]), True
                out.append(l)
            if changed: c.execute("UPDATE goals SET notes=? WHERE id=?", ("\n".join(out), g["id"]))

def migrate_steps():
    """Steps (the old per-task list inside a Monthly/Yearly card) are now notes in the card. Copy any saved steps into
    their card's notes once, then retire them, so nothing you wrote is lost."""
    with db() as c:
        if "migrated" not in [r[1] for r in c.execute("PRAGMA table_info(note_tasks)")]:
            c.execute("ALTER TABLE note_tasks ADD COLUMN migrated INTEGER DEFAULT 0")
        for s in c.execute("SELECT * FROM note_tasks WHERE deleted=0 AND migrated=0 ORDER BY goal_id,id").fetchall():
            g = c.execute("SELECT notes,category,priority FROM goals WHERE id=?", (s["goal_id"],)).fetchone()
            if not g: continue
            title = (s["title"] or "").strip()
            if not title: continue
            line = "- [ ] " + title
            if s["status"] == "done": line = "- [x] " + title
            elif s["status"] == "planner" and s["task_id"]:
                t = c.execute("SELECT day FROM tasks WHERE id=?", (s["task_id"],)).fetchone()
                if t: line = title + " \u279c Daily Tasks " + t["day"]
            elif s["status"] == "scheduled" and s["scheduled_for"] and valid_day(s["scheduled_for"]):
                day = s["scheduled_for"]; w, o = flags(day, None)   # it would have appeared on that day: put it there now
                c.execute("INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (title, "", day, None, day, now_iso(), w, o, 1 if s["priority"] == 1 else 0, g["category"]))
                line = title + " \u279c Daily Tasks " + day
            extra = [l.strip() for l in (s["notes"] or "").splitlines() if l.strip()]
            old = (g["notes"] or "").rstrip("\n")
            c.execute("UPDATE goals SET notes=? WHERE id=?", ((old + "\n" if old.strip() else "") + "\n".join(stamped(l, s["created_at"]) for l in [line] + extra), s["goal_id"]))
            c.execute("UPDATE note_tasks SET migrated=1, deleted=1 WHERE id=?", (s["id"],))

# ---------- Events Scanner: reads Kenyan event websites, lists each event with its day, place, county and organiser,
# ---------- puts the ones you attend on your to-do list, and reminds you before them ----------
CHECKPOINTS = (30, 14, 7, 2, 1, 0)   # days before an event: 1 month, 2 weeks, 1 week, 2 days, 1 day, the day itself
SCAN_LOCK = threading.Lock()
SCAN_STATE = {"running": False, "step": ""}

def clean_text(v, n=300):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(v or "")).strip()[:n]

def net_error(e):
    if isinstance(e, urllib.error.HTTPError):
        return {403: "access was refused", 404: "page not found", 429: "too many requests, try again later"}.get(e.code, "the site returned error %s" % e.code)
    if isinstance(e, urllib.error.URLError): return "no internet connection"
    return clean_text(e, 120) or "unexpected error"

KENYA_UA = "AlvinsToDoList-EventScout/1.9 (personal use)"
KENYA_DELAY = 1.5       # seconds between page requests (be polite to the sites)
KENYA_MAX_PAGES = 20    # event pages followed per site
KENYA_SOURCES = {
    "Eventbrite": "https://www.eventbrite.com/d/kenya/events/",
    "AllEvents": "https://allevents.in/nairobi",
    "TicketsKenya": "https://ticketskenya.com",
    "SoldOut Africa": "https://soldoutafrica.com",
    "Kenya Tourism Board": "https://ktb.go.ke",
    "ASK Shows": "https://www.ask.co.ke",
    "Global Exhibitions Africa": "https://globalexhibitions.africa",
    "Meetup": "https://www.meetup.com/find/?location=ke--Nairobi&source=EVENTS",
}
KENYA_MIXED = {"Eventbrite", "Meetup", "Global Exhibitions Africa"}   # list other countries too: keep only Kenyan places
KENYA_CATEGORIES = {
    "Corporate & Business": "conference summit expo business networking forum investor startup pitch trade fair seminar",
    "Cultural & Heritage": "cultural heritage festival traditional museum maasai swahili art exhibition folklore",
    "Entertainment & Lifestyle": "concert party live music dj comedy fashion nightlife show lifestyle food wine",
    "Sports & Recreational": "marathon run race football rugby golf safari rally cycling tournament match hike sport",
    "Religious & Faith-Based": "church crusade worship prayer revival gospel mosque faith ministry fellowship",
    "Government & National": "county government ministry national madaraka jamhuri mashujaa participation",
    "Healthcare & Wellness": "health medical wellness clinic yoga mental nutrition hospital screening fitness",
    "Education & Career": "career job fair university graduation scholarship training workshop school education",
    "Agriculture & Agribusiness": "agriculture farming agribusiness agritech livestock crop horticulture agri harvest",
    "Tourism & Hospitality": "tourism hospitality hotel travel tour destination restaurant culinary",
    "Community & Charity": "charity fundraiser donation community volunteer outreach nonprofit ngo cleanup",
    "Technology & Innovation": "tech ai software developer hackathon innovation digital blockchain data cloud devfest",
    "Real Estate & Construction": "real estate property construction housing architecture builders realtor mortgage",
    "Political & Civic": "political civic election rally campaign democracy policy governance",
    "Private & Social": "wedding birthday baby shower private reunion bridal anniversary",
}
COUNTIES = ["Baringo", "Bomet", "Bungoma", "Busia", "Elgeyo-Marakwet", "Embu", "Garissa", "Homa Bay", "Isiolo", "Kajiado", "Kakamega", "Kericho",
            "Kiambu", "Kilifi", "Kirinyaga", "Kisii", "Kisumu", "Kitui", "Kwale", "Laikipia", "Lamu", "Machakos", "Makueni", "Mandera", "Marsabit",
            "Meru", "Migori", "Mombasa", "Murang'a", "Nairobi", "Nakuru", "Nandi", "Narok", "Nyamira", "Nyandarua", "Nyeri", "Samburu", "Siaya",
            "Taita Taveta", "Tana River", "Tharaka-Nithi", "Trans Nzoia", "Turkana", "Uasin Gishu", "Vihiga", "Wajir", "West Pokot"]
TOWNS = {"naivasha": "Nakuru", "eldoret": "Uasin Gishu", "thika": "Kiambu", "ruiru": "Kiambu", "limuru": "Kiambu", "kikuyu": "Kiambu",
         "diani": "Kwale", "ukunda": "Kwale", "malindi": "Kilifi", "watamu": "Kilifi", "kitale": "Trans Nzoia", "nanyuki": "Laikipia",
         "nyahururu": "Laikipia", "karen": "Nairobi", "westlands": "Nairobi", "kilimani": "Nairobi", "kibera": "Nairobi", "lavington": "Nairobi",
         "nyali": "Mombasa", "bamburi": "Mombasa", "kitengela": "Kajiado", "ngong": "Kajiado", "rongai": "Kajiado", "voi": "Taita Taveta",
         "maralal": "Samburu", "kapenguria": "West Pokot", "kabarnet": "Baringo", "kapsabet": "Nandi", "lodwar": "Turkana", "webuye": "Bungoma",
         "kerugoya": "Kirinyaga", "muranga": "Murang'a"}
_ALIASES = {c.lower().replace("-", " "): c for c in COUNTIES}
_ALIASES.update(TOWNS)
_COUNTY_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _ALIASES), key=len, reverse=True)) + r")\b")

def county_of(text):
    """Best-effort county from a place description ('' when it cannot be told)."""
    m = _COUNTY_RE.search((text or "").lower().replace("-", " "))
    return _ALIASES[m.group(1)] if m else ""

def backfill_counties():
    with db() as c:
        for r in c.execute("SELECT id,venue FROM events WHERE county IS NULL OR county=''").fetchall():
            k = county_of(r["venue"])
            if k: c.execute("UPDATE events SET county=? WHERE id=?", (k, r["id"]))
backfill_counties()

def kenya_category(title, summary):
    words = set(re.findall(r"[a-z']+", ("%s %s" % (title, summary)).lower()))
    best, score = "General", 0
    for cat, kw in KENYA_CATEGORIES.items():
        n = len(words & set(kw.split()))
        if n > score: best, score = cat, n
    return best

_ROBOTS = {}
def robots_ok(url):
    p = urlparse(url); host = "%s://%s" % (p.scheme, p.netloc)
    if host not in _ROBOTS:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(host + "/robots.txt", headers={"User-Agent": KENYA_UA})
            with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
                rp.parse(r.read(500000).decode("utf-8", "replace").splitlines())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403): rp.disallow_all = True
            else: rp.allow_all = True
        except Exception:
            rp.allow_all = True
        _ROBOTS[host] = rp
    return _ROBOTS[host].can_fetch(KENYA_UA, url)

def kenya_fetch(url):
    if not robots_ok(url): return None
    time.sleep(KENYA_DELAY)
    req = urllib.request.Request(url, headers={"User-Agent": KENYA_UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=25, context=ssl.create_default_context()) as r:
        if "html" not in (r.headers.get("Content-Type") or "").lower(): return None
        return r.read(2000000).decode("utf-8", "replace")

LD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
LINK_RE = re.compile(r'href=["\']([^"\'#]+)', re.I)
EVENT_PATH_RE = re.compile(r"/(e|event|events|ticket|tickets|exhibition|exhibitions|show|shows)/[^/?]+", re.I)

def ld_events(page):
    """schema.org Event objects embedded in a page."""
    def walk(o):
        if isinstance(o, list):
            for i in o: yield from walk(i)
        elif isinstance(o, dict):
            t = o.get("@type"); ts = t if isinstance(t, list) else [t]
            if any(isinstance(x, str) and x.endswith("Event") for x in ts): yield o
            for k in ("@graph", "itemListElement", "item"):
                if k in o: yield from walk(o[k])
    for m in LD_RE.finditer(page):
        try: data = json.loads(m.group(1).strip())
        except ValueError: continue
        yield from walk(data)

def kenya_links(page, base):
    host, out = urlparse(base).netloc, []
    for m in LINK_RE.finditer(page):
        u = urljoin(base, html.unescape(m.group(1)))
        if urlparse(u).netloc == host and EVENT_PATH_RE.search(urlparse(u).path) and u not in out: out.append(u)
    return out[:KENYA_MAX_PAGES]

def kenya_when(s):
    """(day, 'HH:MM' or None) in Kenya time from an ISO date string."""
    s = clean_text(s, 40)
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}):(\d{2}))?", s)
    if not m: return None, None
    day, hh, mm = m.group(1), m.group(2), m.group(3)
    if not valid_day(day): return None, None
    if hh and re.search(r"(Z|[+-]00:?00)$", s):   # given in UTC: Kenya is 3 hours ahead
        try: d = datetime.strptime("%s %s:%s" % (day, hh, mm), "%Y-%m-%d %H:%M") + timedelta(hours=3)
        except ValueError: return day, None
        return d.strftime("%Y-%m-%d"), d.strftime("%H:%M")
    return day, ("%s:%s" % (hh, mm)) if hh and valid_time("%s:%s" % (hh, mm)) else None

def _ld_name(x):
    if isinstance(x, list): return ", ".join(filter(None, (_ld_name(i) for i in x)))
    if isinstance(x, dict): return str(x.get("name") or "")
    return str(x or "")

def _ld_place(loc):
    if isinstance(loc, list): loc = loc[0] if loc else {}
    if isinstance(loc, str): return loc
    if not isinstance(loc, dict): return ""
    a = loc.get("address", "")
    if isinstance(a, dict): a = ", ".join(str(x) for x in (a.get("streetAddress"), a.get("addressLocality"), a.get("addressRegion")) if x)
    return ", ".join(str(x) for x in (loc.get("name"), a) if x)

FOREIGN_RE = re.compile(r"\b(uganda|tanzania|rwanda|ethiopia|nigeria|ghana|south africa|egypt|usa|united states|united kingdom|uk|france|germany|india|dubai|uae|china|canada|australia)\b")

def kenya_event(ev, site, page_url, today, end):
    title = clean_text(html.unescape(str(ev.get("name") or "")), 140)
    day, tm = kenya_when(ev.get("startDate"))
    u = ev.get("url")
    url = clean_text(u if isinstance(u, str) and u else page_url, 300)
    if not url.startswith("http"): url = urljoin(page_url, url)
    if not title or not day or not (today.isoformat() <= day <= end.isoformat()) or not re.match(r"^https?://", url): return None
    venue = clean_text(html.unescape(_ld_place(ev.get("location"))), 160)
    county = county_of(venue) or county_of(title)
    if site in KENYA_MIXED and not (county or "kenya" in venue.lower()): return None
    if not county and "kenya" not in venue.lower() and FOREIGN_RE.search(venue.lower()): return None   # clearly somewhere else
    summary = clean_text(html.unescape(re.sub(r"<[^>]+>", " ", str(ev.get("description") or ""))), 300)
    return {"title": title, "day": day, "time": tm, "venue": venue, "organizer": clean_text(html.unescape(_ld_name(ev.get("organizer"))), 120),
            "category": kenya_category(title, summary), "county": county, "url": url, "summary": summary, "source": "kenya:" + site}

def scan_kenya(today=None, progress=None):
    """Read the Kenyan event sites. Returns (events, problems)."""
    today = today or date.today(); end = today + timedelta(days=365)
    found, errs, seen, empty = [], [], set(), []
    for site, url in KENYA_SOURCES.items():
        if progress: progress("Reading %s…" % site)
        n0 = len(found)
        try:
            page = kenya_fetch(url)
            if page is None:
                errs.append("%s: the site does not allow automatic readers" % site); continue
            pages = [(url, page)]
            for link in kenya_links(page, url):
                try:
                    p = kenya_fetch(link)
                    if p: pages.append((link, p))
                except Exception: continue
            for pu, pg in pages:
                for ev in ld_events(pg):
                    e = kenya_event(ev, site, pu, today, end)
                    if e and (e["title"].lower(), e["day"]) not in seen:
                        seen.add((e["title"].lower(), e["day"])); found.append(e)
        except Exception as ex:
            errs.append("%s: %s" % (site, net_error(ex))); continue
        if len(found) == n0: empty.append(site)
    if empty: errs.append("No event details could be read from: " + ", ".join(empty))
    return found, errs

def scanner_on(): return get_set("scanner_on") != "0"

def scanner_hours():
    try: return max(1.0, float(get_set("scanner_hours") or 24))
    except ValueError: return 24.0

def retire_event_scout():
    """The old Event scout is gone: remove its settings and the events it found. Events you are attending stay, so their reminders continue."""
    with db() as c:
        c.execute("DELETE FROM settings WHERE key LIKE 'events%'")
        c.execute("DELETE FROM events WHERE status!='attending' AND source NOT LIKE 'kenya:%'")
retire_event_scout()

def reset_scan_interval():
    """From version 1.13.1 the scanner runs every 24 hours. An interval saved by an earlier version is reset, once."""
    with db() as c:
        if not c.execute("SELECT 1 FROM settings WHERE key='scanner_24h'").fetchone():
            c.execute("DELETE FROM settings WHERE key='scanner_hours'")
            c.execute("INSERT INTO settings (key,val) VALUES ('scanner_24h','1')")
reset_scan_interval()

def store_events(found):
    n = 0
    with db() as c:
        for e in found:
            if c.execute("SELECT 1 FROM events WHERE title=? AND day=?", (e["title"], e["day"])).fetchone(): continue
            c.execute("INSERT INTO events (title,day,time,venue,organizer,category,county,url,summary,source,token,found_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (e["title"], e["day"], e["time"], e["venue"], e.get("organizer", ""), e.get("category", ""), e.get("county") or county_of(e.get("venue", "")), e["url"], e["summary"], e["source"], secrets.token_urlsafe(9), now_iso())); n += 1
    return n

def run_scan():
    if not SCAN_LOCK.acquire(blocking=False): return
    SCAN_STATE["running"] = True; SCAN_STATE["step"] = "Starting…"
    try:
        try: found, errs = scan_kenya(progress=lambda s: SCAN_STATE.__setitem__("step", s))
        except Exception as e: found, errs = [], ["Kenyan websites: " + net_error(e)]
        SCAN_STATE["step"] = "Saving the results…"
        n = store_events(found)
        res = {"time": now_iso()[:16], "total": len(found), "new": n, "errors": errs}
        put_set("scanner_result", json.dumps(res)); put_set("scanner_last", now_iso())
    finally:
        SCAN_STATE["running"] = False; SCAN_STATE["step"] = ""; SCAN_LOCK.release()

def maybe_scan(sync=False):
    """Scan automatically (every 24 hours unless you chose otherwise) while the scanner is on. A scan you start yourself counts too."""
    if not scanner_on() or SCAN_STATE["running"]: return
    last = get_set("scanner_last")
    if last:
        try:
            if datetime.now() - datetime.fromisoformat(last) < timedelta(hours=scanner_hours()): return
        except ValueError: pass
    if sync: run_scan()   # the cron job waits for the scan to finish
    else: threading.Thread(target=run_scan, daemon=True).start()

def event_when(day, time_=None):
    return datetime.strptime(day, "%Y-%m-%d").strftime("%a %d/%m/%Y") + (" " + time_ if time_ else "")

EVENT_TASK_TIME = "12:00"   # an event you attend goes on your list at this time by default, marked with a star

def respond_event(eid, choice):
    """Attend: put it on the to-do list on its day, at 12:00, marked with a star. Not attending: take it off again (unless already done)."""
    with db() as c:
        ev = c.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if not ev: return None
        if choice == "attend":
            tid = ev["task_id"]
            if not tid or not c.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
                w, o = flags(ev["day"], EVENT_TASK_TIME)
                notes = "\n".join(x for x in [("Event starts: " + ev["time"]) if ev["time"] else "", ("Where: " + ev["venue"]) if ev["venue"] else "",
                                              ("County: " + ev["county"]) if ev["county"] else "", ("Organised by: " + ev["organizer"]) if ev["organizer"] else "",
                                              ev["summary"] or "", ("More: " + ev["url"]) if ev["url"] else ""] if x)
                tid = c.execute("INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                ("\u2605 " + ev["title"], notes, ev["day"], EVENT_TASK_TIME, ev["day"], now_iso(), w, o, 0, None)).lastrowid
            c.execute("UPDATE events SET status='attending', task_id=? WHERE id=?", (tid, eid))
        else:
            if ev["task_id"]: c.execute("DELETE FROM tasks WHERE id=? AND done=0", (ev["task_id"],))
            c.execute("UPDATE events SET status='declined', task_id=NULL WHERE id=?", (eid,))
    return True

def notify_event(ev, left):
    when = "tomorrow" if left == 1 else "today" if left == 0 else "in %d days" % left
    body = "%s%s\n%s" % (ev["title"], (" - " + ev["venue"]) if ev["venue"] else "", event_when(ev["day"], ev["time"]))
    if ev["organizer"]: body += "\nOrganised by: " + ev["organizer"]
    if ev["county"]: body += "\nCounty: " + ev["county"]
    if ev["summary"]: body += "\n" + ev["summary"]
    if ev["url"]: body += "\nMore: " + ev["url"]
    body += "\n\nYou are attending. It is on your to-do list for that day."
    alert("Event %s: %s" % (when, ev["title"]), body)

def check_events(now=None):
    """Reminders for events you are attending: 1 month, 2 weeks, 1 week, 2 days, 1 day before and on the day (from 7:00 am).
    If you attend an event that is already close, one reminder is sent straight away."""
    if not (email_ready() or CFG.get("mac_notifications")): return
    now = now or datetime.now()
    if now.hour < 7: return
    today = now.date(); due = []
    with db() as c:
        for ev in c.execute("SELECT * FROM events WHERE status='attending' AND day>=?", (today.isoformat(),)).fetchall():
            left = (date.fromisoformat(ev["day"]) - today).days; sent = [int(x) for x in (ev["sent"] or "").split(",") if x]
            hit = [cp for cp in CHECKPOINTS if left <= cp and cp not in sent]
            if hit: due.append((ev, left, sorted(set(sent + hit), reverse=True)))
    for ev, left, newsent in due:
        try: notify_event(ev, left)
        except Exception as e:
            print("Event reminder error:", e); continue
        with db() as c: c.execute("UPDATE events SET sent=? WHERE id=?", (",".join(map(str, newsent)), ev["id"]))

def scanner_settings():
    return {"enabled": scanner_on(), "hours": int(scanner_hours())}

def scanner_status():
    try: res = json.loads(get_set("scanner_result") or "null")
    except ValueError: res = None
    last, nxt = get_set("scanner_last"), ""
    if scanner_on() and last:
        try: nxt = (datetime.fromisoformat(last) + timedelta(hours=scanner_hours())).isoformat(timespec="minutes")
        except ValueError: pass
    return {"running": SCAN_STATE["running"], "step": SCAN_STATE["step"], "result": res, "next_scan": nxt, "enabled": scanner_on()}

# ---------- Books I have read, month by month ----------
BOOK_TIME = "14:30"   # a book you are reading puts a daily task "Book" on your list at this time

def book_fields(d):
    """(title, author, month, rating, notes, status, started, finished) from a request, or (None, error message).
    A book is either finished ('read', with the month it was finished) or being read now ('reading').
    'finished' is the day it was finished, or, for a book being read, the day you plan to finish it."""
    title, month = str(d.get("title", "")).strip()[:200], str(d.get("month", "")).strip()
    status = "reading" if d.get("status") == "reading" else "read"
    started, finished = str(d.get("started", "")).strip(), str(d.get("finished", "")).strip()
    if not valid_day(started): started = ""
    if not valid_day(finished): finished = ""
    if not title: return None, "Please type the book's title."
    try: rating = min(max(int(d.get("rating") or 0), 0), 5)
    except (TypeError, ValueError): rating = 0
    if status == "reading": month, rating, started = "", 0, started or date.today().isoformat()
    else:
        if finished: month = finished[:7]
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month): return None, "Choose the month you finished it."
    if started and finished and finished < started: return None, "The finish date cannot be before the start date."
    return (title, str(d.get("author", "")).strip()[:120], month, rating, str(d.get("notes", "")).strip()[:1000], status, started, finished), None

def end_book_series(c, rid):
    c.execute("DELETE FROM tasks WHERE series_id=? AND day>=? AND done=0", (rid, date.today().isoformat()))
    c.execute("UPDATE tasks SET series_id=NULL WHERE series_id=?", (rid,))
    c.execute("DELETE FROM repeats WHERE id=?", (rid,))

def sync_book_series(bid):
    with REPEAT_LOCK: _sync_book_series(bid)

def _sync_book_series(bid):
    """A book being read puts a daily task 'Book' (14:30, the book's title in its notes) on your list.
    Finishing the book, or deleting it, takes that task away again."""
    with db() as c:
        b = c.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
        if not b: return
        rid = b["series_id"]
        live = c.execute("SELECT 1 FROM repeats WHERE id=? AND active=1", (rid,)).fetchone() if rid else None
        if b["status"] == "reading":
            if live:
                c.execute("UPDATE repeats SET notes=? WHERE id=?", (b["title"], rid))
                c.execute("UPDATE tasks SET notes=? WHERE series_id=? AND done=0 AND day>=?", (b["title"], rid, date.today().isoformat()))
            elif not rid:
                start = max(date.fromisoformat(b["started"] or date.today().isoformat()), date.today()).isoformat()
                rid = c.execute("INSERT INTO repeats (title,notes,due_time,category,priority,freq,start) VALUES (?,?,?,?,?,?,?)",
                                ("Book", b["title"], BOOK_TIME, None, 0, "daily", start)).lastrowid
                c.execute("UPDATE books SET series_id=? WHERE id=?", (rid, bid))
        elif rid:
            end_book_series(c, rid)
            c.execute("UPDATE books SET series_id=NULL WHERE id=?", (bid,))
    make_repeats()

def backup_database(label):
    """Copy the whole database into a 'backups' folder inside the app's data folder; returns the file path."""
    folder = os.path.join(DATA, "backups"); os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "%s-%s.db" % (label, datetime.now().strftime("%Y%m%d-%H%M%S")))
    src, dst = sqlite3.connect(DB), sqlite3.connect(path)
    try:
        with dst: src.backup(dst)
    finally: src.close(); dst.close()
    return path

def clear_tasks(monthly=False, daynotes=False):
    """Back everything up, then delete every task and the task history. Optionally the Monthly/Yearly Tasks and the day notes too."""
    path = backup_database("before-clear")
    with REPEAT_LOCK:
        with db() as c:
            for t in ("tasks", "repeats", "item_reminders", "notices"): c.execute("DELETE FROM " + t)
            c.execute("UPDATE events SET task_id=NULL")      # events you attend stay attending; press Attending again to put one back on the list
            c.execute("UPDATE books SET series_id=NULL")
            if monthly: c.execute("DELETE FROM note_tasks"); c.execute("DELETE FROM goals")
            else:
                c.execute("UPDATE goals SET moved_to=NULL, task_id=NULL")
                c.execute("UPDATE note_tasks SET status='open', task_id=NULL, scheduled_for=NULL WHERE status IN ('planner','scheduled')")
            if daynotes: c.execute("DELETE FROM day_notes")
        sync_reading_books()   # a book you are still reading gets one fresh daily Book task
    return path

def sync_reading_books():
    """Books marked as reading by an earlier version get their daily 'Book' task too (once).
    Stopped 'Book' activities left over from books that are finished are cleared away."""
    with db() as c:
        c.execute("DELETE FROM repeats WHERE active=0 AND id IN (SELECT series_id FROM books WHERE series_id IS NOT NULL AND status!='reading')")
        c.execute("UPDATE books SET series_id=NULL WHERE series_id IS NOT NULL AND status!='reading'")
    with db() as c: ids = [r["id"] for r in c.execute("SELECT id FROM books WHERE status='reading' AND series_id IS NULL").fetchall()]
    for i in ids: sync_book_series(i)

def get_set(k, default=""):
    with db() as c:
        r = c.execute("SELECT val FROM settings WHERE key=?", (k,)).fetchone()
    return r["val"] if r else default

def put_set(k, v):
    with db() as c: c.execute("INSERT OR REPLACE INTO settings (key,val) VALUES (?,?)", (k, str(v)))

ITEM = re.compile(r"^\s*[-*]\s*\[([ xX])\]\s?(.*?)(?:\s@(\d{2}:\d{2}))?(?:\s~\d{1,4})?\s*$")   # a trailing "~minutes" marker from older versions is ignored
def items_of(notes):
    """Tick-box items inside a task's notes: (done, text, start time or None)."""
    out = []
    for l in (notes or "").splitlines():
        m = ITEM.match(l)
        if m and m.group(2).strip(): out.append((m.group(1) in "xX", m.group(2).strip(), m.group(3)))
    return out

def split_ticked(notes):
    """-> (lines to keep on the task, ticked lines to leave behind). Splits only if something is still unticked."""
    lines = (notes or "").splitlines()
    if not any(re.match(r"^\s*[-*]\s*\[ \]", l) for l in lines): return lines, []
    left = [l for l in lines if re.match(r"^\s*[-*]\s*\[[xX]\]", l)]
    return [l for l in lines if l not in left], left

def build_recap(day):
    with db() as c:
        rows = c.execute("SELECT title,notes,done,due_time FROM tasks WHERE day=? AND archived=0 ORDER BY due_time,id", (day,)).fetchall()
    done = [r for r in rows if r["done"]]; todo = [r for r in rows if not r["done"]]
    def block(r):
        s = "  - " + r["title"] + (" (" + r["due_time"] + ")" if r["due_time"] else "") + "\n"
        for d, t, tm in items_of(r["notes"]):
            s += "      [" + ("x" if d else " ") + "] " + t + (" @" + tm if tm else "") + "\n"
        return s
    out = "Recap for " + date.fromisoformat(day).strftime("%a") + " " + dmy(day) + "\n\nDone (%d):\n" % len(done)
    out += "".join(block(r) for r in done) or "  (nothing yet)\n"
    out += "\nStill open (%d):\n" % len(todo)
    out += "".join(block(r) for r in todo) or "  (all clear)\n"
    return out

def week_stats():
    streaks, tod = [], date.today().isoformat()
    with db() as c:
        for s in c.execute("SELECT series_id, MAX(title) title FROM tasks WHERE series_id IS NOT NULL AND archived=0 GROUP BY series_id").fetchall():
            n = 0
            for t in c.execute("SELECT day,done FROM tasks WHERE series_id=? AND day<=? AND archived=0 ORDER BY day DESC", (s["series_id"], tod)).fetchall():
                if t["day"] == tod and not t["done"]: continue
                if t["done"]: n += 1
                else: break
            if n: streaks.append({"title": s["title"], "streak": n})
    return {"streaks": sorted(streaks, key=lambda x: -x["streak"])[:8]}

def check_items(now=None):
    """Reminder at each unticked item's start time."""
    now = now or datetime.now(); today = now.date().isoformat()
    with db() as c:
        for r in c.execute("SELECT id,title,notes FROM tasks WHERE done=0 AND archived=0 AND day=? AND notes!=''", (today,)).fetchall():
            for done, text, tm in items_of(r["notes"]):
                if done or not tm: continue
                at = datetime.combine(now.date(), dtime.fromisoformat(tm)); key = "%s|%s|%s|%s" % (r["id"], tm, text, today)
                if at <= now <= at + timedelta(hours=2) and not c.execute("SELECT 1 FROM item_reminders WHERE key=?", (key,)).fetchone():
                    alert("Reminder: " + text, "From: %s (planned %s)" % (r["title"], tm)); c.execute("INSERT INTO item_reminders (key) VALUES (?)", (key,))

def check_recap(now=None):
    now = now or datetime.now(); rt = get_set("recap_time"); day = now.date().isoformat()
    if rt and get_set("recap_sent") != day and now.strftime("%H:%M") >= rt:
        alert("Recap for " + dmy(day), build_recap(day)); put_set("recap_sent", day)

def purge_empty_untitled():
    """Remove notes that are untitled AND have no text AND no tasks: there is nothing in them to lose."""
    with db() as c:
        ids = [r["id"] for r in c.execute("""SELECT id FROM goals WHERE (title IS NULL OR trim(title)='' OR title='Untitled note')
                 AND trim(COALESCE(notes,''))='' AND moved_to IS NULL
                 AND id NOT IN (SELECT goal_id FROM note_tasks WHERE deleted=0)""").fetchall()]
        for i in ids:
            c.execute("DELETE FROM note_tasks WHERE goal_id=?", (i,)); c.execute("DELETE FROM goals WHERE id=?", (i,))
    if ids: print(f"Removed {len(ids)} empty untitled note(s).")
    return len(ids)
purge_empty_untitled()

# ---------- repeating activities ----------
def norm_weekdays(v):
    """'0,2,4' (Monday=0 ... Sunday=6) from a list or text; '' when no valid day was chosen."""
    if isinstance(v, str): v = v.split(",")
    try: days = sorted({int(x) for x in (v or []) if str(x).strip() != ""})
    except (TypeError, ValueError): return ""
    return ",".join(str(n) for n in days if 0 <= n <= 6)

def occurs(r, d):
    s = date.fromisoformat(r["start"])
    if d < s: return False
    if r["freq"] == "daily": return True
    if r["freq"] == "days": return str(d.weekday()) in (r["weekdays"] or "").split(",")   # the days of the week you chose
    if r["freq"] == "weekly": return d.weekday() == s.weekday()
    return d.day == min(s.day, calendar.monthrange(d.year, d.month)[1])   # monthly (clamped for short months)

def uncheck(notes):
    """Each new copy of a repeating task starts with its checklist items unticked."""
    return re.sub(r"(?m)^(\s*[-*]\s*)\[[xX]\]", r"\1[ ]", notes or "")

REPEAT_LOCK = threading.RLock()   # repeating tasks are made by one thread at a time, so a day can never get two copies

def make_repeats(ahead=14):
    with REPEAT_LOCK: _make_repeats(ahead)

def _make_repeats(ahead=14):
    end = date.today() + timedelta(days=ahead)
    with db() as c:
        for r in c.execute("SELECT * FROM repeats WHERE active=1").fetchall():
            d = date.fromisoformat(r["start"])
            if r["last_made"]: d = max(d, date.fromisoformat(r["last_made"]) + timedelta(days=1))
            while d <= end:
                if occurs(r, d) and not c.execute("SELECT 1 FROM tasks WHERE series_id=? AND day=?", (r["id"], d.isoformat())).fetchone():
                    day = d.isoformat(); w, o = flags(day, r["due_time"])
                    c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category,series_id)
                                 VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (r["title"], uncheck(r["notes"]), day, r["due_time"], day,
                              datetime.now().isoformat(timespec="minutes"), w, o, r["priority"], r["category"], r["id"]))
                d += timedelta(days=1)
            c.execute("UPDATE repeats SET last_made=? WHERE id=?", (end.isoformat(), r["id"]))

# ---------- reminders ----------
def reminder_minutes():
    """Minutes before the due time at which a reminder is sent. Default: 1 hour and 15 minutes before."""
    return sorted({int(x) for x in CFG.get("reminders_minutes", [60, 15])}, reverse=True)

def due_of(day, t):
    d = date.fromisoformat(day)
    return datetime.combine(d, dtime.fromisoformat(t)) if t else datetime.combine(d, dtime(23, 59))

def reminder_points(day, t):
    """[(key, moment)] reminders for a task. Tasks with no time are all-day: one reminder at 08:00."""
    if t:
        due = due_of(day, t)
        return [(str(m), due - timedelta(minutes=m)) for m in reminder_minutes()]
    return [("A", datetime.combine(date.fromisoformat(day), dtime(8, 0)))]

def flags(day, t, now=None):
    """(reminded, overdue_sent) to store, so adding or moving a task never fires reminders that are already in the past."""
    now = now or datetime.now()
    return ",".join(k for k, at in reminder_points(day, t) if now >= at), int(now > due_of(day, t))

def label(key, minutes_text=None):
    if key == "A": return "Today"
    m = int(key)
    return "Due in " + (f"{m // 60} hour{'s' if m > 60 else ''}" if m % 60 == 0 else f"{m} minutes")

def _as(s):
    """AppleScript text expression that is safe for any characters and line breaks."""
    esc = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')
    return "(" + " & linefeed & ".join('"%s"' % esc(x) for x in s.split("\n")) + ")"

def send_via_mail_app(subject, body):
    script = ('tell application "Mail"\nset m to make new outgoing message with properties {subject:%s, content:%s, visible:false}\n'
              'tell m to make new to recipient at end of to recipients with properties {address:%s}\nsend m\nend tell') % (_as(subject), _as(body), _as(CFG["send_to"]))
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=90)
    if r.returncode: raise RuntimeError("Apple Mail: " + (r.stderr.strip() or "could not send"))

def notify_mac(title, body):
    script = "display notification %s with title %s" % (_as(body[:200]), _as(title))
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=20)

def send_email(subject, body):
    if WEB and CFG.get("email_method") == "mail_app":
        raise RuntimeError("The Mail app is only on the Mac. In Manage > Reminders & email choose an email account (SMTP) instead.")
    if CFG.get("email_method") == "mail_app":
        return send_via_mail_app(subject, body)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, CFG["smtp_username"], CFG["send_to"]
    msg.set_content(body)
    port = int(CFG["smtp_port"])
    if port == 465:
        s = smtplib.SMTP_SSL(CFG["smtp_host"], port, local_hostname="localhost", context=ssl.create_default_context(), timeout=30)
    else:
        s = smtplib.SMTP(CFG["smtp_host"], port, local_hostname="localhost", timeout=30)
        s.starttls(context=ssl.create_default_context())
    with s:
        s.login(CFG["smtp_username"], CFG["smtp_password"])
        s.send_message(msg)

def _real(v, *placeholders):
    v = str(v or "").strip()
    return bool(v) and not any(p in v for p in placeholders)

def email_ready():
    if not _real(CFG.get("send_to"), "your.address"): return False
    if CFG.get("email_method") == "mail_app": return not WEB
    return _real(CFG.get("smtp_username"), "your.address") and _real(CFG.get("smtp_password"), "your-16")

def alert(subject, body):
    """Send a reminder by email and/or a Mac notification. Fails only if every channel fails."""
    ok, err = False, None
    if email_ready():
        try: send_email(subject, body); ok = True
        except Exception as e: err = e
    if CFG.get("mac_notifications") and not WEB:
        try: notify_mac(subject, body); ok = True
        except Exception as e: err = err or e
    if not ok and err: raise err

def explain(e):
    m = str(e)
    if "unexpectedly closed" in m:
        return m + ". Gmail hung up. Try again; if it repeats, choose \"Apple Mail app\" under Manage > Reminders & email (sends through the Mail app instead)."
    if "535" in m or "Username and Password" in m or "Application-specific" in m:
        return m + ". Gmail rejected the login. Use a Google App Password, not your normal password."
    return m

def check_once(now=None):
    now = now or datetime.now()
    with db() as c:
        for r in c.execute("SELECT * FROM tasks WHERE done=0 AND archived=0 AND day IS NOT NULL").fetchall():
            due = due_of(r["day"], r["due_time"]); pts = reminder_points(r["day"], r["due_time"])
            sent = set(filter(None, (r["reminded"] or "").split(",")))
            d = date.fromisoformat(r["day"])
            when = d.strftime("%a %d/%m/%Y") + (f", {r['due_time']}" if r["due_time"] else " (all day)")
            notes = f"\n\nNotes:\n{r['notes']}" if r["notes"] else ""
            hi = "[HIGH PRIORITY] " if r["priority"] else ""
            allkeys = ",".join(k for k, _ in pts)
            if now > due and not r["overdue_sent"]:
                alert(f"{hi}OVERDUE: {r['title']}", f"This task was planned for {when} and is not marked done.{notes}")
                c.execute("UPDATE tasks SET overdue_sent=1, reminded=? WHERE id=?", (allkeys, r["id"]))
                continue
            ready = [(k, at) for k, at in pts if k not in sent and at <= now <= due]
            if ready:   # if several are due at once (app was off), send only the most recent one
                alert(f"{hi}{label(ready[-1][0])}: {r['title']}", f"Planned for {when}.{notes}")
                c.execute("UPDATE tasks SET reminded=? WHERE id=?", (",".join(sorted(sent | {k for k, _ in ready})), r["id"]))

_WARNED = [False]
def tick(sync_scan=False):
    """One round of the timed jobs: repeating tasks, missed tasks, reminders, events, the events scan.
    On the Mac it runs every minute; online a cron job runs it (cron_tick.py)."""
    warned_config = _WARNED[0]
    if True:
        try:
            make_repeats()
            transfer_scheduled()
            roll_weekly()
            mark_missed()
            if email_ready() or CFG.get("mac_notifications"):
                check_once()
                check_note_deadlines()
                check_items()
                check_recap()
            elif not warned_config:
                print("! Reminders not set up yet - open the app, then Manage > Reminders & email.")
                _WARNED[0] = True
            check_events()
            maybe_scan(sync_scan)
        except Exception as e:
            print("Reminder error:", e)

def checker():
    try: sync_reading_books()
    except Exception as e: print("Book tasks:", e)
    while True:
        tick()
        time.sleep(60)

# ---------- Yearly > Monthly > Weekly > Daily ----------
def monday_of(d): return d - timedelta(days=d.weekday())
def valid_period(scope, per):
    if scope == "year": return bool(re.fullmatch(r"\d{4}", per))
    if scope == "month": return bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", per))
    return scope == "week" and valid_day(per)
def norm_period(scope, per): return monday_of(date.fromisoformat(per)).isoformat() if scope == "week" else per

def mark_missed():
    """Once a day has ended, a task that was slated for it and is still not done gets its X. The X is kept as a record."""
    today = date.today().isoformat()
    with db() as c:
        c.execute("""UPDATE tasks SET missed=1, missed_at=?, missed_by='auto' WHERE done=0 AND archived=0 AND COALESCE(missed,0)=0 AND day<?
                     AND COALESCE(substr(created_at,1,10),'0000-00-00')<=day""", (now_iso(), today))

def roll_weekly():
    """A weekly task that was sent to Daily Tasks and is not done moves forward every week, on the same weekday, until it is done."""
    today = date.today(); cw = monday_of(today).isoformat(); moved = []
    with db() as c:
        for g in c.execute("SELECT * FROM goals WHERE scope='week' AND COALESCE(done,0)=0 AND moved_to IS NOT NULL AND period<?", (cw,)).fetchall():
            target = max(date.fromisoformat(cw) + timedelta(days=date.fromisoformat(g["moved_to"]).weekday()), today).isoformat()
            t = live_task(c, g["task_id"])
            if t and t["done"]: continue
            if t:
                w, o = flags(target, t["due_time"])
                c.execute("UPDATE tasks SET day=?, reminded=?, overdue_sent=?, missed=0, missed_at=NULL, missed_by=NULL WHERE id=?", (target, w, o, t["id"])); tid = t["id"]
            else:
                w, o = flags(target, None)
                tid = c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category)
                                   VALUES (?,?,?,?,?,?,?,?,?,?)""", (g["title"], strip_stamps(g["notes"] or ""), target, None, target, now_iso(), w, o,
                                int(g["priority"] == 1), g["category"])).lastrowid
            c.execute("UPDATE goals SET period=?, moved_to=?, task_id=? WHERE id=?", (cw, target, tid, g["id"]))
            c.execute("INSERT INTO notices (text, at) VALUES (?,?)",
                      (f'Weekly task "{g["title"]}" is not done yet, so it moved forward to Daily Tasks on {dmy(target)}.', now_iso()))
            moved.append((g["title"], target))
    for title, target in moved:
        try: alert(f"Weekly task moved forward: {title}", f"Not done yet. It is now on Daily Tasks for {dmy(target)}.")
        except Exception as e: print("Notice error:", e)

# ---------- notes: individual tasks, scheduling, history ----------
PREFIX = re.compile(r"^\s*(?:[-*\u2022]\s*)?(?:\[[ xX]?\]\s*)?(?:\d+[.)]\s+)?")
def clean_title(s): return PREFIX.sub("", str(s or "")).strip()
def now_iso(): return datetime.now().isoformat(timespec="minutes")
def dmy(s): return f"{s[8:10]}/{s[5:7]}/{s[:4]}"

def nlog(c, nid, event):
    r = c.execute("SELECT log FROM note_tasks WHERE id=?", (nid,)).fetchone()
    L = json.loads(r["log"] or "[]"); L.append({"at": now_iso(), "event": event})
    c.execute("UPDATE note_tasks SET log=? WHERE id=?", (json.dumps(L), nid))

def live_task(c, tid):
    return c.execute("SELECT * FROM tasks WHERE id=? AND archived=0", (tid,)).fetchone() if tid else None

def dup(c, goal_id, title, skip=None):
    for r in c.execute("SELECT id,title FROM note_tasks WHERE goal_id=? AND deleted=0", (goal_id,)).fetchall():
        if r["id"] != skip and r["title"].strip().lower() == title.strip().lower(): return True
    return False

def snap(nt):
    return json.dumps({"status": nt["status"], "scheduled_for": nt["scheduled_for"], "task_id": nt["task_id"], "deleted": nt["deleted"]})

def plan_task(c, nt, day):
    g = c.execute("SELECT category FROM goals WHERE id=?", (nt["goal_id"],)).fetchone()
    w, o = flags(day, None)
    return c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category,note_task_id)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                     (nt["title"], nt["notes"] or "", day, None, day, now_iso(), w, o, int(nt["priority"] == 1),
                      g["category"] if g else None, nt["id"])).lastrowid

def ntask_list():
    with db() as c:
        for r in c.execute("SELECT id,task_id FROM note_tasks WHERE deleted=0 AND status='planner'").fetchall():
            if not live_task(c, r["task_id"]):   # its planner copy was archived or removed
                c.execute("UPDATE note_tasks SET status='open', task_id=NULL WHERE id=?", (r["id"],))
                nlog(c, r["id"], "The Daily Tasks copy was removed; back in Notes")
        out = []
        for r in c.execute("SELECT * FROM note_tasks WHERE deleted=0 ORDER BY id").fetchall():
            d = dict(r); d["log"] = json.loads(d["log"] or "[]"); d["can_undo"] = bool(d.pop("prev")); out.append(d)
        return out

def transfer_scheduled():
    """When a scheduled date arrives, move the task into Daily Tasks (today's list) and leave a notice."""
    today, moved = date.today().isoformat(), []
    with db() as c:
        for r in c.execute("SELECT * FROM note_tasks WHERE deleted=0 AND status='scheduled' AND scheduled_for<=?", (today,)).fetchall():
            tid = plan_task(c, r, today)
            c.execute("UPDATE note_tasks SET status='planner', task_id=?, prev=NULL WHERE id=?", (tid, r["id"]))
            nlog(c, r["id"], f"Moved to Daily Tasks automatically (scheduled for {dmy(r['scheduled_for'])})")
            c.execute("INSERT INTO notices (text, at) VALUES (?,?)", (f'"{r["title"]}" was scheduled for {dmy(r["scheduled_for"])} and is now on today\'s Daily Tasks list.', now_iso()))
            moved.append((r["title"], r["scheduled_for"]))
    for title, sched in moved:
        try: alert(f"Scheduled task is now in your Daily Tasks: {title}", f"Scheduled for {dmy(sched)}. It is on today's list ({dmy(today)}).")
        except Exception as e: print("Notice error:", e)

def check_note_deadlines(now=None):
    """Tasks still in Notes with a deadline: reminder at 08:00 on the day, and one overdue notice after it."""
    now = now or datetime.now(); today = now.date().isoformat()
    with db() as c:
        for r in c.execute("SELECT * FROM note_tasks WHERE deleted=0 AND status IN ('open','scheduled') AND deadline IS NOT NULL AND deadline!=''").fetchall():
            try:
                if today > r["deadline"] and r["nrem"] < 2:
                    alert(f"OVERDUE (Notes): {r['title']}", f"This task in your Notes was due {dmy(r['deadline'])}.")
                    c.execute("UPDATE note_tasks SET nrem=2 WHERE id=?", (r["id"],))
                elif today == r["deadline"] and now.hour >= 8 and r["nrem"] < 1:
                    alert(f"Due today (Notes): {r['title']}", f"This task in your Notes is due today ({dmy(r['deadline'])}).")
                    c.execute("UPDATE note_tasks SET nrem=1 WHERE id=?", (r["id"],))
            except Exception as e: print("Reminder error:", e)

# ---------- web ----------
def valid_day(s):
    try: date.fromisoformat(s); return True
    except Exception: return False

def valid_time(s):
    return s is None or bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s))

COLS = "id,title,notes,day,due_time AS time,done,original_day,done_at,priority,archived,category,series_id,note_task_id,created_at,missed,missed_at,missed_by,missed_reason"

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, data, ctype="application/json", headers=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def blocked(self):
        """True (and a 403 is sent) unless the request names this machine and, if it has an Origin, comes from our own page."""
        host = (self.headers.get("Host") or "").lower()
        if WEB:   # online: the hosting only sends us requests for our own subdomain; still refuse other sites' pages
            origin = self.headers.get("Origin")
            ok = not origin or urlparse(origin).netloc.lower() == host
            if not ok: self.send(403, {"error": "Blocked."})
            return not ok
        name = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.split(":")[0]
        ok = name in ("localhost", "127.0.0.1", "::1") or (SHARE and (bool(re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", name)) or name.endswith(".local")))
        origin = self.headers.get("Origin")
        if ok and origin: ok = urlparse(origin).netloc.lower() == host
        if not ok: self.send(403, {"error": "Blocked. Open the app at http://localhost:%s" % CFG.get("port", 8000)})
        return not ok

    def gate(self):
        """True (and a 401 is sent) when a PIN is set and this browser hasn't unlocked the app."""
        if self.blocked(): return True
        p = self.path
        if not p.startswith("/api/") or p in ("/api/login", "/api/status"): return False
        if not PIN and not WEB: return False   # online, nothing opens until a PIN is set
        if f"session={token()}" in [c.strip() for c in self.headers.get("Cookie", "").split(";")]: return False
        self.send(401, {"error": "auth"}); return True

    def fromlines(self, d):
        """Move chosen lines of a note to Daily Tasks, each one as its own task."""
        gid, day = int(d.get("goal_id") or 0), d.get("day")
        if not valid_day(day or ""): return self.send(400, {"error": "Pick a valid date."})
        moved, skipped = [], 0
        with db() as c:
            g = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
            if not g: return self.send(404, {})
            for raw in d.get("lines", []):
                full = clean_title(raw)
                if not full: continue
                title, extra = (full[:120].rstrip(), full) if len(full) > 120 else (full, "")
                nt = next((r for r in c.execute("SELECT * FROM note_tasks WHERE goal_id=? AND deleted=0", (gid,)).fetchall()
                           if r["title"].strip().lower() == title.lower()), None)
                if nt and (nt["status"] == "done" or (nt["status"] == "planner" and live_task(c, nt["task_id"]))): skipped += 1; continue
                if c.execute("SELECT 1 FROM tasks WHERE day=? AND archived=0 AND lower(title)=lower(?)", (day, title)).fetchone(): skipped += 1; continue
                created = nt is None
                if created:
                    nid = c.execute("INSERT INTO note_tasks (goal_id,title,notes,priority,created_at) VALUES (?,?,?,?,?)",
                                    (gid, title, extra, g["priority"], now_iso())).lastrowid
                    nt = c.execute("SELECT * FROM note_tasks WHERE id=?", (nid,)).fetchone()
                    nlog(c, nid, "Created from a line of the note")
                prev = json.loads(snap(nt)); prev["created"] = created
                tid = plan_task(c, nt, day)
                c.execute("UPDATE note_tasks SET status='planner', task_id=?, scheduled_for=NULL, prev=? WHERE id=?", (tid, json.dumps(prev), nt["id"]))
                nlog(c, nt["id"], f"Moved to Daily Tasks for {dmy(day)}")
                moved.append(nt["id"])
        return self.send(200, {"ok": True, "moved": moved, "skipped": skipped, "day": day})

    def ntask_post(self, p, d):
        parts = p.strip("/").split("/")          # api, ntasks, [id|bulk|fromlines], [action]
        if len(parts) == 3 and parts[2] == "fromlines": return self.fromlines(d)
        today = date.today().isoformat()
        with db() as c:
            if len(parts) == 2 or parts[2] == "bulk":
                gid = int(d.get("goal_id") or 0)
                if not c.execute("SELECT 1 FROM goals WHERE id=?", (gid,)).fetchone(): return self.send(400, {"error": "Note not found"})
                if len(parts) == 2:
                    title, dl = clean_title(d.get("title")), d.get("deadline") or None
                    if not title: return self.send(400, {"error": "Type a task first."})
                    if dl and not valid_day(dl): return self.send(400, {"error": "Bad date"})
                    if dup(c, gid, title): return self.send(409, {"error": "That task is already in this note."})
                    cur = c.execute("INSERT INTO note_tasks (goal_id,title,priority,deadline,created_at) VALUES (?,?,?,?,?)",
                                    (gid, title, int(d.get("priority") or 2), dl, now_iso()))
                    nlog(c, cur.lastrowid, "Created"); return self.send(200, {"ok": True, "id": cur.lastrowid})
                made = skipped = 0; seen = set()
                for raw in d.get("titles", []):
                    title = clean_title(raw)
                    if not title: continue
                    if title.lower() in seen or dup(c, gid, title): skipped += 1; continue
                    seen.add(title.lower())
                    cur = c.execute("INSERT INTO note_tasks (goal_id,title,created_at) VALUES (?,?,?)", (gid, title, now_iso()))
                    nlog(c, cur.lastrowid, "Created from the note text"); made += 1
                return self.send(200, {"ok": True, "created": made, "skipped": skipped})
            nid, action = int(parts[2]), parts[3]
            nt = c.execute("SELECT * FROM note_tasks WHERE id=?", (nid,)).fetchone()
            if not nt: return self.send(404, {})
            day = d.get("day")
            if action in ("move", "schedule"):
                if not valid_day(day or ""): return self.send(400, {"error": "Pick a valid date."})
                if nt["status"] == "done": return self.send(400, {"error": "Re-open the task first."})
                t = live_task(c, nt["task_id"]) if nt["status"] == "planner" else None
                if t: return self.send(409, {"error": f"It is already in Daily Tasks on {dmy(t['day'])}. Move it back to Notes first."})
                if action == "move":
                    if c.execute("SELECT 1 FROM tasks WHERE day=? AND archived=0 AND lower(title)=lower(?)", (day, nt["title"])).fetchone():
                        return self.send(409, {"error": f"A task called \"{nt['title']}\" is already on {dmy(day)}."})
                    tid = plan_task(c, nt, day)
                    c.execute("UPDATE note_tasks SET status='planner', task_id=?, scheduled_for=NULL, prev=? WHERE id=?", (tid, snap(nt), nid))
                    nlog(c, nid, f"Moved to Daily Tasks for {dmy(day)}")
                else:
                    if day <= today: return self.send(400, {"error": "Pick a date after today, or use Move to This Day."})
                    c.execute("UPDATE note_tasks SET status='scheduled', scheduled_for=?, prev=? WHERE id=?", (day, snap(nt), nid))
                    nlog(c, nid, f"Scheduled to move to Daily Tasks on {dmy(day)}")
                return self.send(200, {"ok": True})
            if action == "undo":
                if not nt["prev"]: return self.send(400, {"error": "Nothing to undo."})
                pv = json.loads(nt["prev"])
                if pv.get("created") and not nt["deleted"]:   # a note made just for this move: undo removes it completely
                    t = live_task(c, nt["task_id"])
                    if t and t["done"]: return self.send(400, {"error": "It is already completed in Daily Tasks, so it can't be undone."})
                    if t: c.execute("DELETE FROM tasks WHERE id=?", (t["id"],))
                    c.execute("DELETE FROM note_tasks WHERE id=?", (nid,))
                    return self.send(200, {"ok": True})
                if nt["deleted"]:
                    c.execute("UPDATE note_tasks SET deleted=0, prev=NULL WHERE id=?", (nid,))
                    if nt["task_id"]: c.execute("UPDATE tasks SET note_task_id=? WHERE id=?", (nid, nt["task_id"]))
                else:
                    if nt["status"] == "planner" and pv["status"] != "planner":
                        t = live_task(c, nt["task_id"])
                        if t and t["done"]: return self.send(400, {"error": "It is already completed in Daily Tasks, so it can't be undone."})
                        if t: c.execute("DELETE FROM tasks WHERE id=?", (t["id"],))
                    c.execute("UPDATE note_tasks SET status=?, scheduled_for=?, task_id=?, prev=NULL WHERE id=?",
                              (pv["status"], pv["scheduled_for"], pv["task_id"] if pv["status"] == "planner" else None, nid))
                nlog(c, nid, "Undone")
                return self.send(200, {"ok": True})
        return self.send(404, {})

    def ntask_put(self, nid, d):
        with db() as c:
            nt = c.execute("SELECT * FROM note_tasks WHERE id=?", (nid,)).fetchone()
            if not nt: return self.send(404, {})
            title = clean_title(d["title"]) if "title" in d else nt["title"]
            if not title: return self.send(400, {"error": "A task needs a title."})
            if title.lower() != nt["title"].lower() and dup(c, nt["goal_id"], title): return self.send(409, {"error": "That task is already in this note."})
            notes, pri = d.get("notes", nt["notes"]), int(d.get("priority", nt["priority"]))
            dl = (d["deadline"] or None) if "deadline" in d else nt["deadline"]
            if dl and not valid_day(dl): return self.send(400, {"error": "Bad date"})
            status, sched, nrem = nt["status"], nt["scheduled_for"], (0 if dl != nt["deadline"] else nt["nrem"])
            edited = any(k in d for k in ("title", "notes", "priority", "deadline"))
            if "done" in d:
                t = live_task(c, nt["task_id"]) if nt["status"] == "planner" else None
                if t:
                    c.execute("UPDATE tasks SET done=?, done_at=? WHERE id=?", (int(bool(d["done"])), now_iso() if d["done"] else None, t["id"]))
                    nlog(c, nid, "Completed in Daily Tasks" if d["done"] else "Re-opened in Daily Tasks")
                elif d["done"]: status, sched = "done", None; nlog(c, nid, "Completed")
                else: status = "open"; nlog(c, nid, "Re-opened")
            c.execute("UPDATE note_tasks SET title=?,notes=?,priority=?,deadline=?,status=?,scheduled_for=?,nrem=? WHERE id=?",
                      (title, notes, pri, dl, status, sched, nrem, nid))
            if edited:
                if nt["status"] == "planner" and nt["task_id"]:
                    c.execute("UPDATE tasks SET title=?,notes=?,priority=? WHERE id=?", (title, notes, int(pri == 1), nt["task_id"]))
                nlog(c, nid, "Edited")
        return self.send(200, {"ok": True})

    def tonotes(self, tid):
        with db() as c:
            t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not t: return self.send(404, {})
            if t["done"]: return self.send(400, {"error": "Completed tasks stay in Daily Tasks so their history is kept."})
            per = t["day"][:7]   # filed in a "Moved from Daily Tasks" card for that month
            g = c.execute("SELECT id,notes FROM goals WHERE scope='month' AND period=? AND title='Moved from Daily Tasks'", (per,)).fetchone()
            gid = g["id"] if g else c.execute("INSERT INTO goals (title,scope,period,priority,created_at) VALUES ('Moved from Daily Tasks','month',?,2,?)", (per, now_iso())).lastrowid
            old = ((g["notes"] if g else "") or "").rstrip("\n")
            added = [stamped(l) for l in ["- [ ] " + t["title"].strip()] + [l.strip() for l in (t["notes"] or "").splitlines() if l.strip()]]
            c.execute("UPDATE goals SET notes=? WHERE id=?", ((old + "\n" if old.strip() else "") + "\n".join(added), gid))
            c.execute("DELETE FROM tasks WHERE id=?", (tid,))
        return self.send(200, {"ok": True, "goal_id": gid, "added": added, "day": t["day"], "title": t["title"], "notes": t["notes"], "priority": t["priority"], "category": t["category"]})

    def do_GET(self):
        if self.gate(): return
        if self.path == "/api/tasks":
            with db() as c:
                rows = c.execute(f"SELECT {COLS} FROM tasks ORDER BY day, due_time, id").fetchall()
            return self.send(200, [dict(r) for r in rows])
        if self.path == "/api/daynotes":
            with db() as c:
                rows = c.execute("SELECT day,notes FROM day_notes WHERE notes!=''").fetchall()
            return self.send(200, {r["day"]: r["notes"] for r in rows})
        if self.path == "/api/goals":
            with db() as c:
                return self.send(200, [dict(r) for r in c.execute("SELECT * FROM goals ORDER BY priority, id").fetchall()])
        if self.path == "/api/ntasks":
            return self.send(200, ntask_list())
        if self.path == "/api/notices":
            with db() as c:
                return self.send(200, [dict(r) for r in c.execute("SELECT id,text,at FROM notices WHERE seen=0 ORDER BY id").fetchall()])
        if self.path in ("/api/categories", "/api/repeats"):
            with db() as c:
                q = "SELECT * FROM categories ORDER BY name" if "cat" in self.path else "SELECT * FROM repeats ORDER BY id"
                return self.send(200, [dict(r) for r in c.execute(q).fetchall()])
        if self.path == "/api/events":
            today = date.today()
            with db() as c: rows = c.execute("SELECT id,title,day,time,venue,organizer,category,county,url,summary,source,status FROM events WHERE day>=? ORDER BY day,id", (today.isoformat(),)).fetchall()
            return self.send(200, [{**dict(r), "days_left": (date.fromisoformat(r["day"]) - today).days} for r in rows])
        if self.path == "/api/events/status":
            return self.send(200, scanner_status())
        if self.path == "/api/events/settings": return self.send(200, scanner_settings())
        if self.path == "/api/books":
            with db() as c:
                out = [dict(r, marks=[], quotes=[]) for r in c.execute("SELECT id,title,author,month,rating,notes,status,started,finished FROM books ORDER BY month DESC, id DESC").fetchall()]
                by = {b["id"]: b for b in out}
                for m in c.execute("SELECT id,book_id,page,day FROM book_marks ORDER BY day DESC, id DESC"):   # newest bookmark first
                    if m["book_id"] in by: by[m["book_id"]]["marks"].append({"id": m["id"], "page": m["page"], "day": m["day"]})
                for q in c.execute("SELECT id,book_id,page,text,day FROM book_quotes ORDER BY id DESC"):   # newest quote first
                    if q["book_id"] in by: by[q["book_id"]]["quotes"].append({"id": q["id"], "page": q["page"], "text": q["text"], "day": q["day"]})
            return self.send(200, out)
        if self.path == "/api/book-goals":
            with db() as c: return self.send(200, {r["year"]: r["goal"] for r in c.execute("SELECT year,goal FROM book_goals")})
        if self.path == "/api/templates":
            with db() as c: return self.send(200, [dict(r) for r in c.execute("SELECT * FROM templates ORDER BY name").fetchall()])
        if self.path == "/api/settings":
            return self.send(200, {k: get_set(k) for k in ("carry_unfinished", "recap_time", "welcome_seen", "bg")})
        if self.path == "/api/stats": return self.send(200, week_stats())
        if self.path == "/api/setup":
            ok = lambda k, ph: str(CFG.get(k, "")) if _real(CFG.get(k), ph) else ""
            return self.send(200, {"email_method": CFG.get("email_method", "smtp"), "smtp_username": ok("smtp_username", "your.address"),
                                   "send_to": ok("send_to", "your.address"), "smtp_host": CFG.get("smtp_host"), "smtp_port": CFG.get("smtp_port"),
                                   "has_password": _real(CFG.get("smtp_password"), "your-16"), "mac_notifications": bool(CFG.get("mac_notifications")),
                                   "reminders_minutes": CFG.get("reminders_minutes", [60, 15]), "allow_network": bool(CFG.get("allow_network")),
                                   "ready": email_ready(), "pin": bool(PIN)})
        if self.path.startswith("/api/recap"):
            day = self.path.split("day=")[1][:10] if "day=" in self.path else ""
            return self.send(200, {"text": build_recap(day if valid_day(day) else date.today().isoformat())})
        if self.path == "/api/status":
            return self.send(200, {"email": email_ready(), "pin": bool(PIN) or WEB, "network": SHARE, "web": WEB, "version": VERSION})
        if urlparse(self.path).path == "/styles.css":   # the app's stylesheet, kept next to index.html
            with open(os.path.join(HERE, "styles.css"), "rb") as f:
                return self.send(200, f.read(), "text/css; charset=utf-8", {"Cache-Control": "no-cache"})
        with open(os.path.join(HERE, "index.html"), "rb") as f:
            self.send(200, f.read(), "text/html; charset=utf-8")

    def do_POST(self):
        global PIN
        if self.gate(): return
        p = self.path
        if p == "/api/test-email":
            try:
                alert("Alvin's ToDo List test", "Reminders are working.")
                return self.send(200, {"ok": True})
            except Exception as e:
                return self.send(400, {"ok": False, "error": explain(e)})
        d = self.body()
        if p == "/api/login":
            ip = self.client_address[0]; n, until = FAILS.get(ip, (0, 0))
            if time.time() < until: return self.send(429, {"error": "Too many tries. Wait %s." % ("15 minutes" if WEB else "a minute")})
            if WEB and not PIN: return self.send(400, {"error": "No PIN is set yet. In cPanel File Manager open todo-data/config.json, type your PIN in the \"pin\" line, save, then press Restart in Setup Python App."})
            if hmac.compare_digest(str(d.get("pin", "")), PIN):
                FAILS.pop(ip, None)
                return self.send(200, {"ok": True}, headers={"Set-Cookie": f"session={token()}; Path=/; HttpOnly; SameSite=Lax{SECURE}"})
            FAILS[ip] = (n + 1, time.time() + (900 if WEB else 60) if n + 1 >= 5 else 0)   # online: 5 wrong tries lock that address for 15 minutes
            return self.send(401, {"error": "Wrong PIN"})
        if p == "/api/logout":
            return self.send(200, {"ok": True}, headers={"Set-Cookie": "session=; Path=/; Max-Age=0"})
        if p == "/api/pin":
            new = str(d.get("pin", "")).strip()
            if new and not 4 <= len(new) <= 12: return self.send(400, {"error": "Use 4 to 12 characters."})
            if WEB and len(new) < 6: return self.send(400, {"error": "Online the PIN is always on and must be 6 to 12 characters."})
            save_cfg(pin=new); PIN = new
            ck = f"session={token()}; Path=/; HttpOnly; SameSite=Lax{SECURE}" if new else "session=; Path=/; Max-Age=0"
            return self.send(200, {"ok": True, "pin": bool(new)}, headers={"Set-Cookie": ck})
        if p == "/api/notices/seen":
            with db() as c: c.execute("UPDATE notices SET seen=1")
            return self.send(200, {"ok": True})
        if p.startswith("/api/ntasks"):
            return self.ntask_post(p, d)
        if p.startswith("/api/tasks/") and p.endswith("/tonotes"):
            return self.tonotes(int(p.split("/")[3]))
        if p == "/api/goals":
            if not d.get("title", "").strip(): return self.send(400, {"error": "Title required"})
            scope, per = d.get("scope"), str(d.get("period", ""))
            if scope not in ("year", "month", "week") or not valid_period(scope, per):
                return self.send(400, {"error": "Bad period"})
            with db() as c:
                c.execute("INSERT INTO goals (title,notes,scope,period,priority,category,parent_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
                          (d["title"].strip(), d.get("notes", ""), scope, norm_period(scope, per), int(d.get("priority") or 2), d.get("category") or None,
                           int(d["parent_id"]) if d.get("parent_id") else None, datetime.now().isoformat(timespec="minutes")))
            return self.send(200, {"ok": True})
        if p.startswith("/api/goals/") and p.endswith("/break"):
            gid, made, skipped = int(p.split("/")[3]), [], 0
            with db() as c:
                g = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
                if not g: return self.send(404, {})
                child = {"year": "month", "month": "week"}.get(g["scope"])
                if not child: return self.send(400, {"error": "A weekly task is sent to Daily Tasks instead."})
                per = str(d.get("period", ""))
                if not valid_period(child, per): return self.send(400, {"error": "Pick a valid month or week."})
                per = norm_period(child, per)
                if child == "month": inside = per[:4] == g["period"]
                else: inside = per[:7] == g["period"] or (date.fromisoformat(per) + timedelta(days=6)).isoformat()[:7] == g["period"]
                if not inside: return self.send(400, {"error": "That period is outside this task."})
                for raw in d.get("items", []):
                    full = clean_title(raw)
                    if not full: continue
                    title, extra = (full[:120].rstrip(), full) if len(full) > 120 else (full, "")
                    if c.execute("SELECT 1 FROM goals WHERE parent_id=? AND scope=? AND period=? AND lower(title)=lower(?)", (gid, child, per, title)).fetchone():
                        skipped += 1; continue
                    made.append(c.execute("INSERT INTO goals (title,notes,scope,period,priority,category,parent_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
                                          (title, stamped(extra) if extra else "", child, per, g["priority"], g["category"], gid, now_iso())).lastrowid)
            return self.send(200, {"ok": True, "created": made, "skipped": skipped, "period": per, "scope": child})
        if p.startswith("/api/goals/") and p.endswith("/unschedule"):
            gid = int(p.split("/")[3])
            with db() as c:
                g = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
                if not g: return self.send(404, {})
                t = c.execute("SELECT * FROM tasks WHERE id=?", (g["task_id"],)).fetchone() if g["task_id"] else None
                if t and t["done"]:
                    return self.send(400, {"error": "That activity is already marked done on its day, so it can't be undone here."})
                if t:   # bring any edits made on the day (title, notes, category) back to the plan, then remove the daily copy
                    c.execute("UPDATE goals SET title=?, notes=?, category=? WHERE id=?", (t["title"], t["notes"], t["category"], gid))
                    c.execute("DELETE FROM tasks WHERE id=?", (t["id"],))
                c.execute("UPDATE goals SET moved_to=NULL, task_id=NULL WHERE id=?", (gid,))
            return self.send(200, {"ok": True})
        if p.startswith("/api/goals/") and p.endswith("/schedule"):
            gid, day = int(p.split("/")[3]), d.get("day")
            if not valid_day(day or ""): return self.send(400, {"error": "Bad date"})
            with db() as c:
                g = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
                if not g: return self.send(404, {})
                w, o = flags(day, None)
                t0 = live_task(c, g["task_id"]) if g["task_id"] and g["moved_to"] else None
                if t0:   # already in Daily Tasks: just change its day, never a second copy
                    w0, o0 = flags(day, t0["due_time"])
                    c.execute("UPDATE tasks SET day=?, reminded=?, overdue_sent=?, missed=0, missed_at=NULL, missed_by=NULL WHERE id=?", (day, w0, o0, t0["id"]))
                    c.execute("UPDATE goals SET moved_to=? WHERE id=?", (day, gid))
                    return self.send(200, {"ok": True})
                cur = c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category)
                                   VALUES (?,?,?,?,?,?,?,?,?,?)""", (g["title"], strip_stamps(g["notes"] or ""), day, None, day,
                                datetime.now().isoformat(timespec="minutes"), w, o, int(g["priority"] == 1), g["category"]))
                c.execute("UPDATE goals SET moved_to=?, task_id=? WHERE id=?", (day, cur.lastrowid, gid))
            return self.send(200, {"ok": True})
        if p == "/api/categories":
            if not d.get("name", "").strip(): return self.send(400, {"error": "Name required"})
            with db() as c:
                c.execute("INSERT OR REPLACE INTO categories (name,color) VALUES (?,?)", (d["name"].strip(), d.get("color") or "#0f766e"))
            return self.send(200, {"ok": True})
        m = re.match(r"^/api/events/(\d+)/respond$", p)
        if m:
            if d.get("choice") not in ("attend", "decline"): return self.send(400, {"error": "Choose attend or decline."})
            return self.send(200, {"ok": bool(respond_event(int(m.group(1)), d["choice"]))})
        if p == "/api/events/scan":
            if SCAN_STATE["running"]: return self.send(200, {"ok": True, "running": True})
            threading.Thread(target=run_scan, daemon=True).start(); time.sleep(0.2)
            return self.send(200, {"ok": True, "running": True})
        if p == "/api/events/settings":
            hrs = str(d.get("hours", "24"))
            if hrs not in ("2", "4", "6", "12", "24"): return self.send(400, {"error": "Choose how often to scan."})
            put_set("scanner_on", "1" if d.get("enabled", True) else "0"); put_set("scanner_hours", hrs)
            return self.send(200, {"ok": True})
        if p == "/api/restart":
            if WEB:   # online: ask the hosting (Passenger) to restart the app on the next visit
                os.makedirs(os.path.join(HERE, "tmp"), exist_ok=True)
                with open(os.path.join(HERE, "tmp", "restart.txt"), "w") as f: f.write(now_iso())
                return self.send(200, {"ok": True})
            self.send(200, {"ok": True})
            threading.Timer(0.6, lambda: os.execv(sys.executable, [sys.executable] + sys.argv)).start(); return
        if p == "/api/setup":
            addr = lambda v: bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", str(v or "").strip()))
            em, user, to = str(d.get("email_method", "smtp")), str(d.get("smtp_username", "")).strip(), str(d.get("send_to", "")).strip()
            if em not in ("smtp", "mail_app"): return self.send(400, {"error": "Choose how reminders should be sent."})
            if to and not addr(to): return self.send(400, {"error": "The address to send reminders to does not look right."})
            if user and not addr(user): return self.send(400, {"error": "Your sending email address does not look right."})
            try: mins = sorted({int(x) for x in d.get("reminders_minutes", [])}, reverse=True)
            except (TypeError, ValueError): return self.send(400, {"error": "Reminder times must be whole numbers of minutes."})
            if len(mins) > 5 or any(not 1 <= m <= 10080 for m in mins): return self.send(400, {"error": "Use up to 5 reminder times, each between 1 and 10080 minutes."})
            net = bool(d.get("allow_network"))
            if net and not PIN: return self.send(400, {"error": "Set a PIN lock before sharing on your Wi-Fi."})
            upd = dict(email_method=em, smtp_username=user, send_to=to, mac_notifications=bool(d.get("mac_notifications")), reminders_minutes=mins, allow_network=net)
            if str(d.get("smtp_host", "")).strip(): upd["smtp_host"] = str(d["smtp_host"]).strip()
            if d.get("smtp_port"):
                try: upd["smtp_port"] = int(d["smtp_port"]); assert 1 <= upd["smtp_port"] <= 65535
                except (TypeError, ValueError, AssertionError): return self.send(400, {"error": "The mail server port is not valid."})
            if str(d.get("smtp_password", "")).strip(): upd["smtp_password"] = str(d["smtp_password"]).replace(" ", "")   # Google shows app passwords in groups
            save_cfg(**upd)
            return self.send(200, {"ok": True, "ready": email_ready(), "restart": net != SHARE})
        if p.startswith("/api/repeats/") and p.endswith("/resume"):   # a stopped repeating activity starts repeating again, from today
            try: rid = int(p.split("/")[3])
            except ValueError: return self.send(400, {})
            with REPEAT_LOCK:
                with db() as c:
                    if not c.execute("SELECT 1 FROM repeats WHERE id=?", (rid,)).fetchone(): return self.send(404, {"error": "Not found"})
                    c.execute("UPDATE repeats SET active=1, last_made=? WHERE id=?", ((date.today() - timedelta(days=1)).isoformat(), rid))
                make_repeats()
            return self.send(200, {"ok": True})
        if p == "/api/clear-tasks":
            if d.get("confirm") is not True: return self.send(400, {"error": "Please confirm first."})
            return self.send(200, {"ok": True, "backup": clear_tasks(bool(d.get("monthly")), bool(d.get("daynotes")))})
        if p.startswith("/api/books/") and p.endswith("/marks"):   # bookmark: the page I am on, on a day
            try: bid = int(p.split("/")[3])
            except ValueError: return self.send(400, {"error": "Bad book"})
            try: page = int(str(d.get("page", "")).strip())
            except (TypeError, ValueError): return self.send(400, {"error": "Type the page number you are on."})
            if not 1 <= page <= 100000: return self.send(400, {"error": "Type a page number from 1 up."})
            day = str(d.get("day", "")).strip() or date.today().isoformat()
            if not valid_day(day): return self.send(400, {"error": "Choose the day."})
            if day > date.today().isoformat(): return self.send(400, {"error": "The bookmark day cannot be in the future."})
            with db() as c:
                if not c.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone(): return self.send(404, {"error": "That book is no longer on your list."})
                c.execute("INSERT OR REPLACE INTO book_marks (book_id,page,day,added) VALUES (?,?,?,?)",
                          (bid, page, day, now_iso()))
                # you read that day, so that day's daily "Book" task is ticked Done
                sid = c.execute("SELECT series_id FROM books WHERE id=?", (bid,)).fetchone()["series_id"]
                ticked = c.execute("UPDATE tasks SET done=1, done_at=? WHERE series_id=? AND day=? AND done=0", (now_iso(), sid, day)).rowcount if sid else 0
            return self.send(200, {"ok": True, "ticked": bool(ticked)})
        if p.startswith("/api/books/") and p.endswith("/quotes"):   # a quote or note from a book, with the page if given
            try: bid = int(p.split("/")[3])
            except ValueError: return self.send(400, {"error": "Bad book"})
            text = str(d.get("text", "")).strip()[:2000]
            if not text: return self.send(400, {"error": "Type the quote or note first."})
            pg = str(d.get("page", "")).strip(); page = None
            if pg:
                try: page = int(pg); assert 1 <= page <= 100000
                except (ValueError, AssertionError): return self.send(400, {"error": "The page must be a number from 1 up."})
            with db() as c:
                if not c.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone(): return self.send(404, {"error": "That book is no longer on your list."})
                c.execute("INSERT INTO book_quotes (book_id,page,text,day,added) VALUES (?,?,?,?,?)", (bid, page, text, date.today().isoformat(), now_iso()))
            return self.send(200, {"ok": True})
        if p == "/api/book-goals":   # reading goal for a year; 0 or empty removes it
            yr = str(d.get("year", "")).strip()
            if not re.fullmatch(r"\d{4}", yr): return self.send(400, {"error": "Bad year"})
            try: goal = int(str(d.get("goal", "") or 0).strip())
            except ValueError: return self.send(400, {"error": "Type how many books, as a number."})
            if not 0 <= goal <= 1000: return self.send(400, {"error": "Choose a goal from 1 to 1000 books."})
            with db() as c:
                if goal: c.execute("INSERT OR REPLACE INTO book_goals (year,goal) VALUES (?,?)", (yr, goal))
                else: c.execute("DELETE FROM book_goals WHERE year=?", (yr,))
            return self.send(200, {"ok": True})
        if p == "/api/books":
            f, err = book_fields(d)
            if err: return self.send(400, {"error": err})
            if f[5] == "reading":
                with db() as c:
                    if c.execute("SELECT 1 FROM books WHERE status='reading' AND lower(title)=lower(?) AND lower(author)=lower(?)", (f[0], f[1])).fetchone():
                        return self.send(400, {"error": "You are already reading this book."})
            with db() as c: n = c.execute("INSERT INTO books (title,author,month,rating,notes,status,started,finished,added) VALUES (?,?,?,?,?,?,?,?,?)", f + (now_iso(),)).lastrowid
            sync_book_series(n)
            return self.send(200, {"ok": True, "id": n})
        if p == "/api/templates":
            if not str(d.get("title", "")).strip(): return self.send(400, {"error": "Title required"})
            with db() as c:
                c.execute("INSERT INTO templates (name,title,notes,category,priority) VALUES (?,?,?,?,?)",
                          (str(d.get("name") or d["title"]).strip()[:80], d["title"].strip(), d.get("notes", ""), d.get("category", ""), 1 if d.get("priority") else 0))
            return self.send(200, {"ok": True})
        if p == "/api/settings":
            val = str(d.get("val", ""))
            if d.get("key") in ("carry_unfinished", "welcome_seen") and val in ("0", "1") or d.get("key") == "bg" and val in ("white", "legacy") or d.get("key") == "recap_time" and re.fullmatch(r"(\d{2}:\d{2})?", val):
                put_set(d["key"], val)
            return self.send(200, {"ok": True})
        if p == "/api/recap/send":
            day = d.get("day") if valid_day(d.get("day") or "") else date.today().isoformat()
            if not (email_ready() or CFG.get("mac_notifications")):
                return self.send(200, {"ok": False, "error": "Reminders are not set up yet. Fill in Manage > Reminders & email first."})
            try: alert("Recap for " + dmy(day), build_recap(day))
            except Exception as e: return self.send(200, {"ok": False, "error": explain(e)})
            return self.send(200, {"ok": True})
        if p == "/api/carryover":
            today, n = date.today().isoformat(), 0
            leave = get_set("carry_unfinished") == "1"
            with db() as c:
                for r in c.execute("SELECT id,due_time,title,notes,priority,category,day FROM tasks WHERE day=? AND done=0 AND archived=0", (d.get("from"),)).fetchall():
                    w, o = flags(today, r["due_time"])
                    if leave:   # optional add-on: ticked items stay behind on the old day as a finished task
                        keep, left = split_ticked(r["notes"])
                        if left:
                            c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category,done,done_at)
                                         VALUES (?,?,?,?,?,?,?,?,?,?,1,?)""", (r["title"], "\n".join(left), r["day"], r["due_time"], r["day"], now_iso(), "", 0, r["priority"], r["category"], now_iso()))
                            c.execute("UPDATE tasks SET notes=? WHERE id=?", ("\n".join(keep), r["id"]))
                    c.execute("UPDATE tasks SET day=?,reminded=?,overdue_sent=?,missed=0, missed_at=NULL, missed_by=NULL WHERE id=?", (today, w, o, r["id"])); n += 1
            return self.send(200, {"ok": True, "moved": n})
        day = d.get("day") or date.today().isoformat()
        t = d.get("time") or None
        if not d.get("title", "").strip():
            return self.send(400, {"error": "Title required"})
        if not valid_day(day) or not valid_time(t):
            return self.send(400, {"error": "Bad date or time"})
        pri, cat = int(bool(d.get("priority"))), d.get("category") or None
        if p == "/api/repeats":
            if d.get("freq") not in ("daily", "weekly", "monthly", "days"): return self.send(400, {"error": "Bad repeat"})
            wd = norm_weekdays(d.get("weekdays")) if d["freq"] == "days" else ""
            if d["freq"] == "days" and not wd: return self.send(400, {"error": "Choose at least one day of the week."})
            with db() as c:
                c.execute("INSERT INTO repeats (title,notes,due_time,category,priority,freq,start,weekdays) VALUES (?,?,?,?,?,?,?,?)",
                          (d["title"].strip(), d.get("notes", ""), t, cat, pri, d["freq"], day, wd))
            make_repeats()
            return self.send(200, {"ok": True})
        warned, overdue = flags(day, t)
        with db() as c:
            c.execute("""INSERT INTO tasks (title,notes,day,due_time,original_day,created_at,reminded,overdue_sent,priority,category)
                         VALUES (?,?,?,?,?,?,?,?,?,?)""",
                      (d["title"].strip(), d.get("notes", ""), day, t, day,
                       datetime.now().isoformat(timespec="minutes"), warned, overdue, pri, cat))
        self.send(200, {"ok": True})

    def do_PUT(self):
        if self.gate(): return
        if self.path.startswith("/api/books/"):
            try: bid = int(self.path.split("?")[0].rsplit("/", 1)[-1])
            except ValueError: return self.send(400, {"error": "Bad book"})
            f, err = book_fields(self.body())
            if err: return self.send(400, {"error": err})
            with db() as c: ok = c.execute("UPDATE books SET title=?, author=?, month=?, rating=?, notes=?, status=?, started=?, finished=? WHERE id=?", f + (bid,)).rowcount
            if ok: sync_book_series(bid)
            return self.send(200 if ok else 404, {"ok": bool(ok)})
        if self.path.startswith("/api/daynotes/"):
            day, d = self.path.rsplit("/", 1)[-1], self.body()
            if not valid_day(day): return self.send(400, {"error": "Bad date"})
            with db() as c:
                c.execute("INSERT OR REPLACE INTO day_notes (day,notes) VALUES (?,?)", (day, d.get("notes", "")))
            return self.send(200, {"ok": True})
        d = self.body()
        if self.path.startswith("/api/ntasks/"):
            return self.ntask_put(int(self.path.rstrip("/").split("/")[-1]), d)
        if self.path.startswith("/api/goals/"):
            gid = int(self.path.rstrip("/").split("/")[-1])
            with db() as c:
                g = c.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
                if not g: return self.send(404, {})
                vals = {k: d.get(k, g[k]) for k in ("title", "notes", "priority", "category", "scope", "period")}
                vals["title"] = (vals["title"] or "").strip() or g["title"]; vals["category"] = vals["category"] or None
                if vals["scope"] not in ("year", "month", "week") or not valid_period(vals["scope"], str(vals["period"])):
                    return self.send(400, {"error": "Bad period"})
                vals["period"] = norm_period(vals["scope"], str(vals["period"]))
                was = int(g["done"] or 0); done = int(bool(d["done"])) if "done" in d else was
                done_at = (now_iso() if done else None) if done != was else g["done_at"]
                c.execute("UPDATE goals SET title=?,notes=?,priority=?,category=?,scope=?,period=?,done=?,done_at=? WHERE id=?",
                          (vals["title"], vals["notes"], int(vals["priority"]), vals["category"], vals["scope"], vals["period"], done, done_at, gid))
                if done != was and g["task_id"]:   # ticking Done here also completes its Daily Tasks copy
                    t = live_task(c, g["task_id"])
                    if t: c.execute("UPDATE tasks SET done=?, done_at=? WHERE id=?", (done, done_at, t["id"]))
            return self.send(200, {"ok": True})
        try: i = int(self.path.rstrip("/").split("/")[-1])
        except ValueError: return self.send(404, {})
        with db() as c:
            old = c.execute("SELECT * FROM tasks WHERE id=?", (i,)).fetchone()
            if not old: return self.send(404, {})
            title = (d.get("title", old["title"]) or "").strip() or old["title"]
            notes = d.get("notes", old["notes"])
            day = d.get("day", old["day"])
            t = (d["time"] or None) if "time" in d else old["due_time"]
            done = int(bool(d.get("done", old["done"])))
            priority = int(bool(d.get("priority", old["priority"] or 0)))
            archived = int(bool(d.get("archived", old["archived"] or 0)))
            category = (d["category"] or None) if "category" in d else old["category"]
            if not valid_day(day) or not valid_time(t):
                return self.send(400, {"error": "Bad date or time"})
            rp = (d.get("repeat") or "") if "repeat" in d else None
            if rp not in (None, "", "daily", "weekly", "monthly", "days"):
                return self.send(400, {"error": "Bad repeat setting"})
            wd = norm_weekdays(d.get("weekdays")) if rp == "days" else ""
            if rp == "days" and not wd: return self.send(400, {"error": "Choose at least one day of the week."})
            done_at = old["done_at"] if (done and old["done"]) else (datetime.now().isoformat(timespec="minutes") if done else None)
            warned, overdue = (old["reminded"] or ""), old["overdue_sent"]
            if day != old["day"] or t != old["due_time"] or (old["done"] and not done):
                warned, overdue = flags(day, t)
            c.execute("""UPDATE tasks SET title=?,notes=?,day=?,due_time=?,done=?,done_at=?,reminded=?,overdue_sent=?,priority=?,archived=?,category=?
                         WHERE id=?""", (title, notes, day, t, done, done_at, warned, overdue, priority, archived, category, i))
            if old["note_task_id"]:   # keep the Notes copy in step with edits made in Daily Tasks
                c.execute("UPDATE note_tasks SET title=?, notes=? WHERE id=? AND task_id=?", (title, notes, old["note_task_id"], i))
                if done and not old["done"]: nlog(c, old["note_task_id"], "Completed in Daily Tasks")
            if "missed_reason" in d:   # why it was missed (optional, kept as a record)
                c.execute("UPDATE tasks SET missed_reason=? WHERE id=?", (str(d["missed_reason"] or "").strip()[:1000] or None, i))
            mm = d.get("missed_mark")
            if mm == "manual":   # you marked it as missed yourself (today or an earlier day only)
                c.execute("UPDATE tasks SET missed=1, missed_at=?, missed_by='manual' WHERE id=? AND done=0 AND COALESCE(missed,0)=0 AND day<=?",
                          (now_iso(), i, date.today().isoformat()))
            elif mm == "clear":   # only a mark you made yourself can be taken back
                c.execute("UPDATE tasks SET missed=0, missed_at=NULL, missed_by=NULL, missed_reason=NULL WHERE id=? AND missed_by='manual'", (i,))
            if d.get("missed_choice") == "left":
                c.execute("UPDATE tasks SET missed=2, missed_at=COALESCE(missed_at, ?) WHERE id=? AND done=0", (now_iso(), i))
            if day != old["day"] and day >= date.today().isoformat():   # moved to today or later: a fresh day, so the old X goes
                c.execute("UPDATE tasks SET missed=0, missed_at=NULL, missed_by=NULL WHERE id=?", (i,))
            if done != int(old["done"] or 0):
                c.execute("UPDATE goals SET done=?, done_at=? WHERE task_id=? AND scope='week'", (done, now_iso() if done else None, i))
            if rp is not None:
                cur = c.execute("SELECT * FROM repeats WHERE id=? AND active=1", (old["series_id"],)).fetchone() if old["series_id"] else None
                if rp != (cur["freq"] if cur else "") or (rp == "days" and wd != (cur["weekdays"] or "")):
                    if cur:   # future unfinished copies of the old pattern go; this task and past days stay
                        c.execute("DELETE FROM tasks WHERE series_id=? AND day>? AND done=0 AND id!=?", (cur["id"], day, i))
                    if rp == "":
                        if cur:
                            c.execute("UPDATE repeats SET active=0 WHERE id=?", (cur["id"],))
                            c.execute("UPDATE tasks SET series_id=NULL WHERE id=?", (i,))
                    elif cur:
                        c.execute("UPDATE repeats SET freq=?,start=?,last_made=?,title=?,notes=?,due_time=?,category=?,priority=?,weekdays=? WHERE id=?",
                                  (rp, day, day, title, notes, t, category, priority, wd, cur["id"]))
                    else:   # this task becomes the first one of a new repeating series
                        rid = c.execute("INSERT INTO repeats (title,notes,due_time,category,priority,freq,start,last_made,weekdays) VALUES (?,?,?,?,?,?,?,?,?)",
                                        (title, notes, t, category, priority, rp, day, day, wd)).lastrowid
                        c.execute("UPDATE tasks SET series_id=? WHERE id=?", (rid, i))
        if rp is not None: make_repeats()
        self.send(200, {"ok": True})

    def do_DELETE(self):
        if self.gate(): return
        p = self.path.split("?")[0]; key = p.rstrip("/").split("/")[-1]
        if p.startswith("/api/books/"):
            with db() as c:
                r = c.execute("SELECT series_id FROM books WHERE id=?", (int(key),)).fetchone()
                if r and r["series_id"]: end_book_series(c, r["series_id"])
                c.execute("DELETE FROM books WHERE id=?", (int(key),))
                c.execute("DELETE FROM book_marks WHERE book_id=?", (int(key),))
                c.execute("DELETE FROM book_quotes WHERE book_id=?", (int(key),))
            return self.send(200, {"ok": True})
        if p.startswith("/api/quotes/"):
            try: qid = int(key)
            except ValueError: return self.send(400, {})
            with db() as c: c.execute("DELETE FROM book_quotes WHERE id=?", (qid,))
            return self.send(200, {"ok": True})
        if p.startswith("/api/bookmarks/"):
            try: mid = int(key)
            except ValueError: return self.send(400, {})
            with db() as c: c.execute("DELETE FROM book_marks WHERE id=?", (mid,))
            return self.send(200, {"ok": True})
        if p.startswith("/api/templates/"):
            with db() as c: c.execute("DELETE FROM templates WHERE id=?", (int(key),))
            return self.send(200, {"ok": True})
        with db() as c:
            if p.startswith("/api/ntasks/"):
                nt = c.execute("SELECT * FROM note_tasks WHERE id=?", (int(key),)).fetchone()
                if not nt: return self.send(404, {})
                c.execute("UPDATE note_tasks SET deleted=1, prev=? WHERE id=?", (snap(nt), nt["id"]))   # soft delete so it can be undone
                if nt["task_id"]: c.execute("UPDATE tasks SET note_task_id=NULL WHERE id=?", (nt["task_id"],))   # a Daily Tasks copy stays where it is
                nlog(c, nt["id"], "Deleted")
            elif p.startswith("/api/goals/"):
                c.execute("UPDATE tasks SET note_task_id=NULL WHERE note_task_id IN (SELECT id FROM note_tasks WHERE goal_id=?)", (int(key),))
                c.execute("DELETE FROM note_tasks WHERE goal_id=?", (int(key),))
                c.execute("UPDATE goals SET parent_id=NULL WHERE parent_id=?", (int(key),))
                c.execute("DELETE FROM goals WHERE id=?", (int(key),))
            elif p.startswith("/api/categories/"):
                name = unquote(key)
                for q in ("DELETE FROM categories WHERE name=?", "UPDATE tasks SET category=NULL WHERE category=?", "UPDATE repeats SET category=NULL WHERE category=?"):
                    c.execute(q, (name,))
            elif p.startswith("/api/repeats/"):
                with REPEAT_LOCK:
                    if "delete=1" in self.path:   # Delete: the repeating activity and every copy of it are removed completely
                        c.execute("DELETE FROM tasks WHERE series_id=?", (int(key),))
                        c.execute("DELETE FROM repeats WHERE id=?", (int(key),))
                    else:   # Stop: it stops repeating, future unfinished copies are removed, past days are kept
                        c.execute("UPDATE repeats SET active=0 WHERE id=?", (int(key),))
                        c.execute("DELETE FROM tasks WHERE series_id=? AND day>? AND done=0", (int(key), date.today().isoformat()))
            elif "forever=1" in self.path:
                c.execute("DELETE FROM tasks WHERE id=?", (int(key),))
            else:   # normal delete = archive, so nothing is lost by accident
                c.execute("UPDATE tasks SET archived=1 WHERE id=?", (int(key),))
        self.send(200, {"ok": True})

def web_start():
    """Online (cPanel Python App): get the database ready. The timed jobs are run by cron (cron_tick.py)."""
    migrate_steps(); migrate_stamps()
    try: sync_reading_books()
    except Exception as e: print("Book tasks:", e)
    make_repeats()

if __name__ == "__main__":
    migrate_steps()
    migrate_stamps()
    threading.Thread(target=checker, daemon=True).start()
    port = int(CFG.get("port", 8000))
    share = SHARE   # true = other devices on your Wi-Fi (iPad, phone) can open it
    make_repeats()
    print(f"Alvin's ToDo List running at http://localhost:{port}  (Ctrl+C to stop)")
    if share:
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("10.255.255.255", 1))
            print(f"On your iPad or phone (same Wi-Fi), open http://{s.getsockname()[0]}:{port}")
        except Exception:
            print(f"Network sharing is on. Use this computer's Wi-Fi IP address with port {port}.")
    ThreadingHTTPServer(("0.0.0.0" if share else "127.0.0.1", port), H).serve_forever()
