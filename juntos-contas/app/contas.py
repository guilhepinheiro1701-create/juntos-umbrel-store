#!/usr/bin/env python3
"""juntos Contas: accounts, profiles and watch sync for juntos on the Umbrel.

One account per person, several profiles per account (like Netflix), and per
profile the position of everything watched, the "Minha lista" and what was
finished. The phone app, the TV and the PC all talk to this same API, so a
film paused on the TV continues on the phone where it stopped.

It is also the source hub: the addons and indexers the admin adds are asked
once, here, for every device (/api/streams, and /addon/<key> for players that
take Stremio addons).

It also fronts TorrServer (the "ts" service in the same app): the phone asks
/ts/stream?... with its session token and the bytes come from the Umbrel, so
TorrServer itself is never exposed. Offline downloads on the phone read the
same URL.

Standard library only, on the official Python image: nothing is built on the
device.
"""
import base64
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import socket
import sqlite3
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

import casa
import gemeos
import quadros
import rede
import tela
import tmdb
import tocar
import via

PORT = int(os.environ.get("CONTAS_PORT", "8097"))
DATA = os.environ.get("CONTAS_DATA", "/data")
TS_HOST = os.environ.get("TS_HOST", "127.0.0.1")
TS_PORT = int(os.environ.get("TS_PORT", "8090"))
HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "1.9.1"

PAIR_SECONDS = 600
WATCHED_RATIO = 0.92
MAX_BODY = 64 * 1024
MAX_PROFILES = 6

AVATARS = ["coral", "azul", "verde", "roxo", "amarelo", "rosa", "ciano", "cinza"]

db_lock = threading.Lock()
os.makedirs(DATA, exist_ok=True)
db = sqlite3.connect(os.path.join(DATA, "contas.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
        salt BLOB NOT NULL, hash BLOB NOT NULL, admin INTEGER NOT NULL DEFAULT 0,
        created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, account_id INTEGER NOT NULL, device TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'phone', created INTEGER NOT NULL, seen INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS profiles (
        id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, name TEXT NOT NULL,
        avatar TEXT NOT NULL, kids INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS photos (
        profile_id INTEGER PRIMARY KEY, mime TEXT NOT NULL, data BLOB NOT NULL, updated INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS progress (
        profile_id INTEGER NOT NULL, key TEXT NOT NULL, meta_id TEXT NOT NULL,
        type TEXT NOT NULL, season INTEGER, episode INTEGER,
        position REAL NOT NULL, duration REAL NOT NULL, watched INTEGER NOT NULL,
        title TEXT, subtitle TEXT, poster TEXT, background TEXT, logo TEXT,
        source TEXT, device TEXT, updated INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (profile_id, key));
    CREATE TABLE IF NOT EXISTS mylist (
        profile_id INTEGER NOT NULL, meta_id TEXT NOT NULL, type TEXT NOT NULL,
        title TEXT, poster TEXT, background TEXT, added INTEGER NOT NULL,
        deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (profile_id, meta_id));
    CREATE TABLE IF NOT EXISTS lists (
        profile_id INTEGER NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL, updated INTEGER NOT NULL,
        deleted INTEGER NOT NULL DEFAULT 0, changed INTEGER NOT NULL, PRIMARY KEY (profile_id, id));
    CREATE TABLE IF NOT EXISTS list_items (
        profile_id INTEGER NOT NULL, list_id TEXT NOT NULL, meta_id TEXT NOT NULL, type TEXT NOT NULL,
        title TEXT, poster TEXT, background TEXT, added INTEGER NOT NULL,
        deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (profile_id, list_id, meta_id));
    CREATE TABLE IF NOT EXISTS pairs (
        code TEXT PRIMARY KEY, device TEXT NOT NULL, created INTEGER NOT NULL,
        token TEXT, account_id INTEGER);
    CREATE TABLE IF NOT EXISTS tvs (
        id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, name TEXT NOT NULL, account_id INTEGER NOT NULL,
        token_hash TEXT, until INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0,
        created INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS tvs_token ON tvs(token_hash);
    CREATE TABLE IF NOT EXISTS sources (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL,
        apikey TEXT, enabled INTEGER NOT NULL DEFAULT 1, indexers INTEGER NOT NULL DEFAULT 1,
        added INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """
)
for column in ("secret TEXT", "uid TEXT"):
    try:
        db.execute("ALTER TABLE pairs ADD COLUMN " + column)
    except sqlite3.OperationalError:
        pass  # already there
# TVs that signed in before there was a list of them.
db.execute("INSERT INTO tvs(uid,name,account_id,token_hash,created) SELECT lower(hex(randomblob(16))), device, account_id, "
           "token_hash, created FROM sessions WHERE kind='tv' AND token_hash NOT IN "
           "(SELECT token_hash FROM tvs WHERE token_hash IS NOT NULL)")
db.commit()


def now_ms():
    return int(time.time() * 1000)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def q(sql, args=(), one=False):
    with db_lock:
        cur = db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
    if one:
        return rows[0] if rows else None
    return rows


def setting(key, default=None):
    row = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row["value"] if row else default


def set_setting(key, value):
    q("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def via_secret():
    if not setting("via_secret"):
        q("INSERT OR IGNORE INTO settings(key,value) VALUES('via_secret',?)", (secrets.token_hex(24),))
    return setting("via_secret")


def near_key(account, fresh=False):
    """What the devices of one account know each other by where there is no Umbrel to ask: a phone and a Switch on a plane."""
    name = f"near:{account}"
    if fresh or not setting(name):
        set_setting(name, secrets.token_hex(32))
    return setting(name)


def invite_code():
    code = setting("invite")
    if not code:
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        set_setting("invite", code)
    return code


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_session(account_id, device, kind):
    token = secrets.token_urlsafe(32)
    t = now_ms()
    q("INSERT INTO sessions(token_hash,account_id,device,kind,created,seen) VALUES(?,?,?,?,?,?)", (token_hash(token), account_id, device[:60], kind, t, t))
    return token


def tv_locked(tv, t=None):
    return bool(tv["locked"] or (tv["until"] and (t or now_ms()) >= tv["until"]))


class Attempts:
    """
    Wrong guesses, counted per caller and per account: this server may be on the
    internet. Only the sign-in is held back; whoever is already in stays in.
    """
    WINDOW = 600

    def __init__(self):
        self.lock = threading.Lock()
        self.wrong = {}

    def recent(self, key):
        limit = time.monotonic() - self.WINDOW
        kept = [t for t in self.wrong.get(key, ()) if t > limit]
        if kept:
            self.wrong[key] = kept
        else:
            self.wrong.pop(key, None)
        return kept

    def check(self, **limits):
        with self.lock:
            if any(len(self.recent(key)) >= most for key, most in limits.items()):
                raise Fail(429, "too_many_tries")

    def count(self, *keys):
        with self.lock:
            if len(self.wrong) > 5000:
                for key in list(self.wrong):
                    self.recent(key)
            for key in keys:
                self.wrong.setdefault(key, []).append(time.monotonic())


attempts = Attempts()


def account_json(acc):
    return {"id": acc["id"], "email": acc["email"], "name": acc["name"], "admin": bool(acc["admin"])}


def profile_json(p):
    out = {"id": p["id"], "name": p["name"], "avatar": p["avatar"], "kids": bool(p["kids"])}
    # The photo's version: it changes with every new photo, so devices refetch
    # it only then. 0 means no photo (the coloured initial is shown).
    ph = q("SELECT updated FROM photos WHERE profile_id=?", (p["id"],), one=True)
    out["photo"] = ph["updated"] if ph else 0
    return out


MAX_PHOTO = 256 * 1024
MAX_LISTS = 200
MAX_TIME = 1 << 53  # clocks in milliseconds; whatever runs ahead is cut to now
MAX_LIST_ITEMS = 1000


def progress_json(r):
    return {
        "key": r["key"], "id": r["meta_id"], "type": r["type"], "season": r["season"],
        "episode": r["episode"], "position": r["position"], "duration": r["duration"],
        "watched": bool(r["watched"]), "title": r["title"], "subtitle": r["subtitle"],
        "poster": r["poster"], "background": r["background"], "logo": r["logo"],
        "source": json.loads(r["source"]) if r["source"] else None, "device": r["device"],
        "updated": r["updated"], "deleted": bool(r["deleted"]),
    }


def list_json(r):
    return {"id": r["meta_id"], "type": r["type"], "title": r["title"], "poster": r["poster"],
            "background": r["background"], "added": r["added"], "deleted": bool(r["deleted"])}


EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}$")
META_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class Fail(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def text(body, key, limit, required=True):
    value = body.get(key)
    if value is None or value == "":
        if required:
            raise Fail(400, f"missing_{key}")
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise Fail(400, f"bad_{key}")
    return value.strip()


def number(body, key, required=True, limit=1e7):
    value = body.get(key)
    if value is None:
        if required:
            raise Fail(400, f"missing_{key}")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > limit:
        raise Fail(400, f"bad_{key}")
    return value


# ---------- source hub ----------
# Every device asks this server once; it asks all the sources at the same time,
# merges the answers and remembers them. A source is an address the admin added:
#   stremio  an addon (…/manifest.json)
#   prowlarr a Prowlarr, which answers for all the indexers set up in it
#   torznab  a Torznab feed (Jackett, one Prowlarr indexer, …)
#   archive  the Internet Archive's own films, the one source that ships enabled
KINDS = ("stremio", "prowlarr", "torznab", "archive")
MAX_SOURCES = 200
MAX_ANSWER = 12 * 1024 * 1024
SOURCE_SECONDS = 10
RUN_SECONDS = 14
KEEP_SECONDS = 30 * 60
UA = "juntos-contas/" + VERSION
HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
BTIH = re.compile(r"xt=urn:btih:([0-9a-zA-Z]{32,40})")
DUBBED = re.compile(r"dublad|\bdub\b|nacional|pt-?br|portugu", re.I)
IMDB = re.compile(r"^tt\d{1,12}$")
hub_pool = ThreadPoolExecutor(max_workers=48, thread_name_prefix="hub")
hub_lock = threading.Lock()
hub_runs = {}
hub_health = {}


def source_address(pasted):
    """A source's address in one spelling, however it was pasted."""
    url = re.sub(r"^stremio://", "https://", pasted.strip(), flags=re.I)
    m = re.match(r"(https?)://([^/?#\s]+)([^#\s]*)", url, re.I)
    if not m:
        return url
    scheme, host = m.group(1).lower(), m.group(2).lower()
    host = host.removesuffix(":443" if scheme == "https" else ":80")
    return f"{scheme}://{host}" + re.sub(r"/(manifest\.json|configure)$", "", m.group(3).rstrip("/")).rstrip("/")


def source_spot(url):
    """The same for two addresses of the same place."""
    return source_address(url).split("://")[-1]


def own_addon(url):
    """This server's own addon: asking it would be asking ourselves, and waiting for our own answer."""
    return f"/addon/{addon_key()}" in url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url, headers=None, timeout=SOURCE_SECONDS, limit=MAX_ANSWER, follow=True):
    """GET with a size cap. Returns (status, body, location)."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("bad scheme")
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            data = r.read(limit + 1)
            if len(data) > limit:
                raise ValueError("answer too large")
            return r.status, data, None
    except urllib.error.HTTPError as e:
        if not follow and e.code in (301, 302, 303, 307, 308):
            return e.code, b"", e.headers.get("Location")
        raise


def fetch_json(url, headers=None, timeout=SOURCE_SECONDS):
    return json.loads(fetch(url, headers, timeout)[1])


def clean_hash(value):
    """An info hash as 40 hex digits, from hex or base32, or None."""
    value = (value or "").strip()
    if HEX40.match(value):
        return value.lower()
    if len(value) == 32:
        try:
            return base64.b32decode(value.upper()).hex()
        except ValueError:
            return None
    return None


def magnet_hash(link):
    m = BTIH.search(link or "")
    return clean_hash(m.group(1)) if m else None


def torrent_hash(data):
    """SHA-1 of the bencoded "info" value of a .torrent file."""
    def skip(i, depth=0):
        if depth > 40:
            raise ValueError("too deep")
        c = data[i:i + 1]
        if c == b"i":
            return data.index(b"e", i) + 1
        if c in (b"l", b"d"):
            i += 1
            while data[i:i + 1] != b"e":
                if i >= len(data):
                    raise ValueError("truncated")
                i = skip(i, depth + 1)
            return i + 1
        colon = data.index(b":", i, i + 12)
        end = colon + 1 + int(data[i:colon])
        if end > len(data):
            raise ValueError("truncated")
        return end

    if data[:1] != b"d":
        return None
    i = 1
    while data[i:i + 1] != b"e":
        key_end = skip(i)
        key = data[data.index(b":", i) + 1:key_end]
        value_end = skip(key_end)
        if key == b"info":
            return hashlib.sha1(data[key_end:value_end]).hexdigest()
        i = value_end
    return None


def plain(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def matches(release, want):
    """Whether a free-text search result really is the title that was asked for."""
    name = " " + plain(release) + " "
    if not any(" " + t + " " in name for t in (plain(x) for x in want["titles"]) if t):
        return False
    if want["type"] == "movie":
        years = re.findall(r"\b(?:19|20)\d\d\b", name)
        inside = " ".join(plain(t) for t in want["titles"])
        years = [y for y in years if y not in inside.split()]
        if want["year"] and years and not any(abs(int(y) - want["year"]) <= 1 for y in years):
            return False
        return not re.search(r"\bs\d{1,2} ?e\d{1,3}\b", name)
    s, e = want["season"], want["episode"]
    one = re.search(r"\bs0*(\d{1,2}) ?e0*(\d{1,3})\b", name) or re.search(r"\b0*(\d{1,2})x0*(\d{1,3})\b", name)
    if one:
        return int(one.group(1)) == s and int(one.group(2)) == e
    # A pack: the season it names has to be this one.
    pack = re.search(r"\b(?:s|season|temporada) ?0*(\d{1,2})\b", name) or re.search(r"\b0*(\d{1,2}) ?a? ?temporada\b", name)
    return bool(pack) and int(pack.group(1)) == s


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def stream(source, title, info_hash, size=None, seeders=None, via=None, url=None, file_idx=None, filename=None):
    # Stremio's own shape, so any player that reads addons reads this too.
    size = int(size) if size else None
    seeders = int(seeders) if seeders is not None else None
    line = " ".join(x for x in (f"👤 {seeders}" if seeders is not None else "", f"💾 {human(size)}" if size else "",
                                f"⚙️ {via or source}") if x)
    out = {"name": source, "provider": source, "title": f"{title}\n{line}", "seeders": seeders, "size": size}
    if info_hash:
        out["infoHash"] = info_hash
        if file_idx is not None:
            out["fileIdx"] = file_idx
    else:
        out["url"] = url
    if filename:
        out["behaviorHints"] = {"filename": filename}
    return out


def queries(want):
    """What to type in a free-text search: each known title, with the year or the episode."""
    out = []
    for t in want["titles"]:
        t = " ".join(re.sub(r"[^\w\s]", " ", t).split())
        if want["type"] == "movie":
            q1 = f"{t} {want['year']}" if want["year"] else t
        else:
            q1 = f"{t} S{want['season']:02d}E{want['episode']:02d}"
        if t and q1 not in out:
            out.append(q1)
    if want["type"] == "series" and want["titles"]:
        # Dubbed series come out as whole seasons, named in Portuguese.
        t = " ".join(re.sub(r"[^\w\s]", " ", want["titles"][0]).split())
        if t:
            out.append(f"{t} {want['season']} temporada")
    return out[:3]


def search_all(want, one):
    """Every query at the same time; one that fails costs only its own answers."""
    asked = queries(want)
    found, errors = [], []
    with ThreadPoolExecutor(max_workers=len(asked) or 1) as pool:
        for job in [pool.submit(one, q) for q in asked]:
            try:
                found += job.result()
            except (OSError, ValueError, ElementTree.ParseError) as e:
                errors.append(e)
    if errors and not found:
        raise errors[0]
    return found


# What is kept of an addon's answer, and as what: one that answers oddly must not spoil the rest.
ANSWERED = {"title": str, "description": str, "fileIdx": int, "behaviorHints": dict, "seeders": (int, float, str), "size": (int, float, str)}


def ask_stremio(src, want):
    sid = want["id"] if want["type"] == "movie" else f"{want['id']}:{want['season']}:{want['episode']}"
    body = fetch_json(f"{src['url']}/stream/{want['type']}/{sid}.json")
    out = []
    for s in body.get("streams") or []:
        if not isinstance(s, dict):
            continue
        h = clean_hash(s.get("infoHash")) or magnet_hash(s.get("url"))
        url = s.get("url") if isinstance(s.get("url"), str) and s["url"].startswith(("http://", "https://")) else None
        if not h and not url:
            continue
        item = {k: s[k] for k, kind in ANSWERED.items() if isinstance(s.get(k), kind) and not isinstance(s[k], bool)}
        item.update({"name": f"{src['name']} {s.get('name') or ''}".strip(), "provider": src["name"]})
        item["infoHash" if h else "url"] = h or url
        # The trackers it names: with them the swarm is found seconds sooner.
        trackers = [t for t in s.get("sources") or [] if isinstance(t, str) and t.startswith("tracker:") and len(t) < 200]
        if h and trackers:
            item["sources"] = trackers[:8]
        out.append(item)
    return out


def resolve_hashes(items):
    """Results that only carry a download link: follow it to a magnet or read the .torrent."""
    def one(item):
        try:
            link = item["link"]
            for _ in range(4):
                if link.startswith("magnet:"):
                    return magnet_hash(link)
                _, data, where = fetch(link, limit=4 * 1024 * 1024, timeout=6, follow=False)
                if where is None:
                    return torrent_hash(data)
                link = where if where.startswith("magnet:") else urllib.parse.urljoin(link, where)
        except (OSError, ValueError, IndexError):
            pass
        return None

    ready = [i for i in items if i["hash"]]
    todo = sorted((i for i in items if not i["hash"] and i["link"]), key=lambda i: (not DUBBED.search(i["title"]), -(i["seeders"] or 0)))[:16]
    if todo:
        # A pool of its own: waiting on hub_pool from inside hub_pool could lock it up.
        with ThreadPoolExecutor(max_workers=8) as pool:
            for item, h in zip(todo, pool.map(one, todo)):
                if h:
                    item["hash"] = h
                    ready.append(item)
    return ready


def ask_prowlarr(src, want):
    def one(query):
        qs = urllib.parse.urlencode({"query": query, "type": "search", "limit": 100,
                                     "categories": 2000 if want["type"] == "movie" else 5000})
        return fetch_json(f"{src['url']}/api/v1/search?{qs}", {"X-Api-Key": src["apikey"] or ""}, timeout=RUN_SECONDS)

    found = search_all(want, one)
    items = [{"title": r.get("title") or "", "size": r.get("size"), "seeders": r.get("seeders"), "via": r.get("indexer"),
              "hash": clean_hash(r.get("infoHash")) or magnet_hash(r.get("magnetUrl")) or magnet_hash(r.get("guid")),
              "link": r.get("downloadUrl") or r.get("magnetUrl") or ""}
             for r in found if isinstance(r, dict) and r.get("protocol", "torrent") == "torrent"]
    items = resolve_hashes([i for i in items if matches(i["title"], want)])
    return [stream(src["name"], i["title"], i["hash"], i["size"], i["seeders"], i["via"]) for i in items]


def torznab_url(src, **params):
    joiner = "&" if "?" in src["url"] else "?"
    if src["apikey"]:
        params["apikey"] = src["apikey"]
    return src["url"] + joiner + urllib.parse.urlencode(params)


def parse_torznab(data):
    # No DTD: that is where XML bombs live, and a feed has no use for one.
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data:
        raise ValueError("DTD not allowed")
    root = ElementTree.fromstring(data)
    if root.tag == "error":
        raise ValueError("torznab error " + (root.get("description") or root.get("code") or ""))
    items = []
    for item in root.iter("item"):
        attrs = {a.get("name"): a.get("value") for a in item if a.tag.endswith("}attr")}
        enclosure = item.find("enclosure")
        link = attrs.get("magneturl") or (enclosure.get("url") if enclosure is not None else None) or item.findtext("link") or ""
        size = item.findtext("size") or attrs.get("size") or (enclosure.get("length") if enclosure is not None else None)
        seeders = attrs.get("seeders")
        via = next((x.text for x in item if x.tag in ("jackettindexer", "prowlarrindexer") and x.text), None)
        items.append({"title": item.findtext("title") or "", "link": link, "via": via,
                      "size": int(size) if size and size.isdigit() else None,
                      "seeders": int(seeders) if seeders and seeders.isdigit() else None,
                      "hash": clean_hash(attrs.get("infohash")) or magnet_hash(link)})
    return items


def ask_torznab(src, want):
    def one(query):
        data = fetch(torznab_url(src, t="search", q=query, cat=2000 if want["type"] == "movie" else 5000, limit=100),
                     timeout=RUN_SECONDS)[1]
        return parse_torznab(data)

    found = search_all(want, one)
    items = resolve_hashes([i for i in found if matches(i["title"], want)])
    return [stream(src["name"], i["title"], i["hash"], i["size"], i["seeders"], i["via"]) for i in items]


def ask_archive(src, want):
    if want["type"] != "movie":
        return []
    names = " OR ".join('"' + t.replace('"', " ") + '"' for t in want["titles"])
    params = [("q", f"title:({names}) AND collection:(feature_films) AND format:(MPEG4 OR h.264)"),
              ("rows", "20"), ("output", "json")]
    params += [("fl[]", f) for f in ("identifier", "title", "year", "btih", "item_size")]
    body = fetch_json(f"{src['url']}/advancedsearch.php?" + urllib.parse.urlencode(params))
    out = []
    for d in (body.get("response") or {}).get("docs") or []:
        title, year = str(d.get("title") or ""), str(d.get("year") or "")
        if matches(f"{title} {year}", want) and clean_hash(d.get("btih")):
            # The Archive is itself a web seed for each of its torrents.
            out.append(stream(src["name"], f"{title} ({year or '?'})", clean_hash(d["btih"]), d.get("item_size"), 20))
    return out


ASK = {"stremio": ask_stremio, "prowlarr": ask_prowlarr, "torznab": ask_torznab, "archive": ask_archive}


def seed_sources():
    if setting("sources_seeded") is None:
        q("INSERT INTO sources(name,kind,url,apikey,enabled,added) VALUES(?,?,?,?,1,?)",
          ("Internet Archive", "archive", "https://archive.org", None, now_ms()))
        set_setting("sources_seeded", "1")


def addon_key():
    key = setting("addon_key")
    if not key:
        key = secrets.token_urlsafe(18)
        set_setting("addon_key", key)
    return key


def describe(want):
    """Fills in the title and year when the device did not send them, or sent only the translated one."""
    try:
        meta = fetch_json(f"https://v3-cinemeta.strem.io/meta/{want['type']}/{want['id']}.json", timeout=4).get("meta") or {}
        if isinstance(meta.get("name"), str) and plain(meta["name"]) not in [plain(t) for t in want["titles"]]:
            want["titles"].append(meta["name"])
        year = re.search(r"\d{4}", str(meta.get("releaseInfo") or meta.get("year") or ""))
        if want["year"] is None and year:
            want["year"] = int(year.group())
    except (OSError, ValueError, AttributeError):
        pass


class Run:
    """One search, shared by every device that asks for the same title."""

    def __init__(self, want):
        self.want = want
        self.started = time.monotonic()
        self.cond = threading.Condition()
        self.streams = {}
        self.waiting = 0
        self.done = False
        self.asked, self.failed = [], []
        threading.Thread(target=self.work, daemon=True).start()

    def report(self):
        """For a device with nothing to play: whose sources were asked, how much came, and which did not answer."""
        with self.cond:
            own, found, failed = sum(r["kind"] != "archive" for r in self.asked), len(self.streams), list(self.failed)
        if found:
            why = f"O Umbrel achou {found} opç{'ão' if found == 1 else 'ões'}, mas nenhuma mandou vídeo agora."
        elif not own:
            why = "O Umbrel ainda não tem fontes suas. No celular: Perfil, Fontes, Adicionar fonte."
        elif failed:
            why = "Sem resposta no Umbrel: " + ", ".join(failed[:3]) + "."
        else:
            why = "Nenhuma fonte do seu Umbrel tem este título."
        return {"own": own, "found": found, "failed": failed, "why": why}

    def work(self):
        described = threading.Event()

        def look():
            try:
                describe(self.want)
            finally:
                described.set()

        threading.Thread(target=look, daemon=True).start()
        now = time.monotonic()
        rows = {}
        for r in q("SELECT * FROM sources WHERE enabled=1 ORDER BY id"):
            if not own_addon(r["url"] or ""):
                rows.setdefault((r["kind"], source_spot(r["url"] or "")), dict(r))   # the same one twice is asked once
        rows = list(rows.values())
        self.asked = rows
        # Three failures in a row rest a source for five minutes, so a dead one never slows a search.
        self.failed = [r["name"] for r in rows if hub_health.get(r["id"], {}).get("rest", 0) >= now]
        rows = [r for r in rows if hub_health.get(r["id"], {}).get("rest", 0) < now]
        with self.cond:
            self.waiting = len(rows)
        for src in rows:
            hub_pool.submit(self.one, src, described)
        with self.cond:
            self.cond.wait_for(lambda: self.waiting <= 0, timeout=RUN_SECONDS + 4)
            self.done = True
            self.cond.notify_all()

    def one(self, src, described):
        t0 = time.monotonic()
        found, error = [], None
        try:
            if src["kind"] != "stremio":
                described.wait(5)
            found = ASK[src["kind"]](src, self.want)
        except Exception as exc:  # noqa: BLE001  one bad source never spoils the others
            error = type(exc).__name__ if not isinstance(exc, urllib.error.HTTPError) else f"HTTP {exc.code}"
        old = hub_health.get(src["id"], {})
        fails = old.get("fails", 0) + 1 if error else 0
        hub_health[src["id"]] = {"ms": int((time.monotonic() - t0) * 1000), "found": len(found), "error": error,
                                 "fails": fails, "rest": time.monotonic() + 300 if fails >= 3 else 0}
        with self.cond:
            if error:
                self.failed.append(src["name"])
            for s in found:
                key = f"{s['infoHash']}:{s.get('fileIdx', '')}" if s.get("infoHash") else s["url"]
                have = self.streams.get(key)
                if have is None:
                    self.streams[key] = s
                else:
                    if (s.get("seeders") or 0) > (have.get("seeders") or 0):
                        have["seeders"] = s["seeders"]
                    # One swarm, two sources: each knows trackers, and so people, that the other does not.
                    if s.get("sources"):
                        have["sources"] = list(dict.fromkeys((have.get("sources") or []) + s["sources"]))[:16]
            self.waiting -= 1
            self.cond.notify_all()

    def answer(self, wait, after=0):
        """What there is as soon as it grows past [after], or when the search or the wait ends."""
        with self.cond:
            self.cond.wait_for(lambda: self.done or len(self.streams) > after, timeout=wait)
            return list(self.streams.values()), self.done


def hub_run(want):
    key = (want["type"], want["id"], want["season"], want["episode"])
    now = time.monotonic()
    with hub_lock:
        for k in [k for k, r in hub_runs.items() if now - r.started > KEEP_SECONDS]:
            del hub_runs[k]
        run = hub_runs.get(key)
        # An empty answer is not worth remembering for long: a source may just have been down.
        if run is None or (run.done and not run.streams and now - run.started > 60):
            run = hub_runs[key] = Run(want)
        return run


def wanted(kind, imdb, season=None, episode=None, titles=(), year=None):
    if kind not in ("movie", "series") or not IMDB.match(imdb or ""):
        raise Fail(400, "bad_id")
    series = kind == "series"
    return {"type": kind, "id": imdb, "season": int(season or 1) if series else None,
            "episode": int(episode or 1) if series else None,
            "titles": [t[:200] for t in titles if t and t.strip()][:2], "year": year}


imdb_known = {}


def imdb_of(kind, ref):
    """The catalogue has numbers of its own (tmdb:862); sources only know IMDb's."""
    if not re.fullmatch(r"tmdb:\d{1,9}", ref) or kind not in ("movie", "series"):
        return ref
    if (kind, ref) not in imdb_known:
        data = catalog.read(f"{tela.LANGUAGE}/meta/{kind}/{urllib.parse.quote(ref)}.json")
        if data is None:
            raise Fail(502, "catalog_down")
        meta = json.loads(data).get("meta") or {}
        found = meta.get("imdb_id") or meta.get("imdbId") or ""
        if not IMDB.match(found):
            raise Fail(404, "no_imdb")
        if len(imdb_known) > 2000:
            imdb_known.clear()
        imdb_known[(kind, ref)] = found
    return imdb_known[(kind, ref)]


def test_source(kind, url, key):
    """Checks an address before it is saved, and says how many indexers are behind it."""
    if kind == "stremio":
        manifest = fetch_json(url + "/manifest.json")
        names = [r if isinstance(r, str) else (r or {}).get("name") for r in manifest.get("resources") or []]
        if "stream" not in names:
            raise Fail(400, "no_streams")
        return str(manifest.get("name") or "Addon")[:40], 1
    if kind == "prowlarr":
        rows = fetch_json(url + "/api/v1/indexer", {"X-Api-Key": key or ""})
        return "Prowlarr", sum(1 for r in rows if r.get("enable") and r.get("protocol") == "torrent")
    if kind == "torznab":
        data = fetch(torznab_url({"url": url, "apikey": key}, t="caps"))[1]
        if b"<caps" not in data[:4096]:
            raise Fail(400, "not_torznab")
        return urllib.parse.urlsplit(url).hostname or "Torznab", 1
    raise Fail(400, "bad_kind")


# ---------- the phone app's updates ----------
# The admin drops a new APK here once and every phone signed in to this Umbrel
# updates itself from it. Android only accepts one signed with the same key.
APP_ID = "lol.juntos.play"
APP_DIR = os.path.join(DATA, "app")
MAX_APK = 150 * 1024 * 1024
APP_LOCK = threading.Lock()


def apk_info(path):
    """Package, versionCode and versionName from an APK's binary manifest, and the ABIs it carries."""
    with zipfile.ZipFile(path) as z:
        if z.getinfo("AndroidManifest.xml").file_size > 4 << 20:
            raise ValueError("manifest")
        data = z.read("AndroidManifest.xml")
        abis = sorted({n.split("/")[1] for n in z.namelist() if n.startswith("lib/") and n.count("/") == 2})
    strings, ids, pos = [], [], 8
    while pos + 8 <= len(data):
        kind, head, size = struct.unpack_from("<HHI", data, pos)
        if size < 8:
            break
        if kind == 0x0001:
            count, _, flags, start = struct.unpack_from("<IIII", data, pos + 8)
            for off in struct.unpack_from(f"<{count}I", data, pos + head):
                at = pos + start + off
                if flags & 0x100:
                    at += 2 if data[at] & 0x80 else 1
                    n, at = (((data[at] & 0x7F) << 8) | data[at + 1], at + 2) if data[at] & 0x80 else (data[at], at + 1)
                    strings.append(data[at:at + n].decode("utf-8", "replace"))
                else:
                    n = struct.unpack_from("<H", data, at)[0]
                    strings.append(data[at + 2:at + 2 + n * 2].decode("utf-16-le", "replace"))
        elif kind == 0x0180:
            ids = struct.unpack_from(f"<{(size - 8) // 4}I", data, pos + 8)
        elif kind == 0x0102:
            first, step, count = struct.unpack_from("<HHH", data, pos + 24)
            out = {"abis": abis}
            for i in range(count):
                _, name, _, _, value = struct.unpack_from("<IIIII", data, pos + 16 + first + i * step)
                res = ids[name] if name < len(ids) else 0
                if res == 0x0101021B:
                    out["versionCode"] = value
                elif res == 0x0101021C:
                    out["versionName"] = strings[value][:40]
                elif strings[name] == "package":
                    out["package"] = strings[value]
            return out
        pos += size
    raise ValueError("no manifest element")


def app_info():
    try:
        with open(os.path.join(APP_DIR, "app.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Unavailable(Exception):
    pass


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("local-tailscaled.sock", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Outside:
    """
    The way in from the internet, for TVs that cannot run Tailscale: a Tailscale
    of this app's own (the "tunnel" service), with Funnel open to this server and
    to nothing else on the Umbrel. The admin turns it on from the phone; this
    talks to it over its socket, the way Tailscale's own command does.
    """
    PORT = "443"

    def __init__(self, path):
        self.path = path
        self.warmed = None
        self.lock = threading.Lock()

    def ask(self, method, path, body=None, timeout=8):
        conn = UnixHTTP(self.path, timeout)
        try:
            conn.request(method, "/localapi/v0/" + path, json.dumps(body) if body is not None else None)
            res = conn.getresponse()
            data = res.read()
        except (OSError, http.client.HTTPException) as exc:
            raise Unavailable(str(exc))
        finally:
            conn.close()
        if res.status >= 300:
            raise Unavailable(f"{path}: {res.status} {data[:200]!r}")
        try:
            return json.loads(data) if data else {}
        except ValueError:
            return {}

    @property
    def wanted(self):
        return setting("outside") == "on"

    def status(self):
        return self.ask("GET", "status?peers=false")

    def turn(self, on):
        with self.lock:
            set_setting("outside", "on" if on else "off")
            if not on:
                self.ask("POST", "serve-config", {})
                self.ask("PATCH", "prefs", {"WantRunning": False, "WantRunningSet": True})
                return
            if self.status().get("BackendState") in ("NeedsLogin", "NoState"):
                prefs = {"ControlURL": TUNNEL_CONTROL, "Hostname": "juntos", "WantRunning": True, "CorpDNS": False, "RouteAll": False}
                self.ask("POST", "start", {"UpdatePrefs": prefs})
                self.ask("POST", "login-interactive")
            else:
                self.ask("PATCH", "prefs", {"WantRunning": True, "WantRunningSet": True})

    def state(self):
        """Where turning it on stands: off, login, approve, enable, wait or on, with the page to open next."""
        if not self.wanted:
            return {"state": "off"}
        with self.lock:
            try:
                st = self.status()
                return self.step(st)
            except Unavailable as exc:
                log(f"acesso de fora: {exc}")
                return {"state": "unavailable"}

    def step(self, st):
        backend = st.get("BackendState")
        if backend == "NeedsLogin":
            if not st.get("AuthURL"):
                self.ask("POST", "login-interactive")
                st = self.status()
            return {"state": "login", "url": st.get("AuthURL") or None}
        if backend == "NeedsMachineAuth":
            return {"state": "approve", "url": "https://login.tailscale.com/admin/machines"}
        me = st.get("Self") or {}
        host = (me.get("DNSName") or "").rstrip(".")
        if backend not in ("Running", "Starting") or not host:
            return {"state": "wait"}
        caps = me.get("CapMap") or {}
        if "https" not in caps or not ("funnel" in caps or "https://tailscale.com/cap/funnel" in caps):
            answer = self.ask("POST", "query-feature?feature=funnel")
            if not answer.get("Complete"):
                return {"state": "enable", "url": answer.get("URL") or "https://login.tailscale.com/admin/dns"}
            return {"state": "wait"}
        address = f"{host}:{self.PORT}"
        want = {"TCP": {self.PORT: {"HTTPS": True}}, "Web": {address: {"Handlers": {"/": {"Proxy": TUNNEL_TARGET}}}},
                "AllowFunnel": {address: True}}
        if self.ask("GET", "serve-config") != want:
            self.ask("POST", "serve-config", want)
            log(f"acesso de fora ligado: {host}")
        if self.warmed != host:
            # The first visitor would otherwise wait for the certificate.
            self.warmed = host
            threading.Thread(target=self.warm, args=(host,), daemon=True).start()
        set_setting("outside_url", "https://" + host)
        out = {"state": "on", "url": "https://" + host}
        if me.get("KeyExpiry"):
            out["expires"] = me["KeyExpiry"]
        return out

    def settle(self):
        """After a restart: whatever was turned off while Tailscale did not answer is closed for good."""
        for _ in range(60):
            try:
                if self.wanted:
                    return self.state()
                if self.status().get("BackendState") != "NeedsLogin":
                    self.turn(False)
                return None
            except Unavailable:
                time.sleep(5)

    def warm(self, host):
        try:
            self.ask("GET", f"cert/{host}?type=crt", timeout=120)
        except Unavailable as exc:
            # Not asked again: Tailscale gets it by itself at the first visit.
            log(f"certificado: {exc}")


outside = Outside(os.environ.get("TUNNEL_SOCK", "/tunnel/tailscaled.sock"))
TUNNEL_TARGET = os.environ.get("TUNNEL_TARGET", "http://juntos-contas_server_1:8097")
TUNNEL_CONTROL = os.environ.get("TUNNEL_CONTROL", "https://controlplane.tailscale.com")


own_tmdb = tmdb.Tmdb(lambda: setting("tmdb_key", "") or "", os.path.join(DATA, "catalogo"))
catalog = tela.Catalog(os.path.join(DATA, "catalogo"), own_tmdb.answer)
pictures = via.Pictures(os.path.join(DATA, "capas"))
page = tela.Page(os.path.join(DATA, "tela"), os.environ.get("TELA_DIR"))
house = casa.House(catalog, page)
twins = gemeos.Twins()
doctor = rede.Doctor(TS_HOST, TS_PORT, lambda s: log(s))
torrents = tocar.Torrents(TS_HOST, TS_PORT, twins.learn, doctor.hear)
plays = tocar.Plays(torrents)
twins_sought = {}


def seek_twins(link, number):
    """Opens the search results that may be the same file, only to read what is inside: gemeos.py learns the sizes on the way."""
    ref, size, now = gemeos.ref_of(link), twins.size(link, number), time.monotonic()
    if not size:
        return
    with hub_lock:
        for k in [k for k, t in twins_sought.items() if now - t > 600]:
            del twins_sought[k]
        if ref in twins_sought:
            return
        twins_sought[ref] = now
        runs = list(hub_runs.values())
    for run in runs:
        streams = run.answer(0)[0]
        if not any((s.get("infoHash") or "").lower() == ref for s in streams):
            continue
        others = tocar.alike(streams, ref, size)
        if others:
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda o: torrents.files(o, time.monotonic() + 20, lambda: False), others))
            log(f"gemeos: {ref[:8]}: {len(others)} parecidos, {len(twins.of(link, number))} iguais")
        return
frames = quadros.Quadros(torrents, os.path.join(DATA, "quadros"), log=lambda s: log(s))


class Handler(BaseHTTPRequestHandler):
    server_version = "juntos-contas/" + VERSION
    protocol_version = "HTTP/1.1"
    # A caller that opens a connection and says nothing does not get to keep it.
    timeout = 75

    def log_message(self, fmt, *args):
        pass

    # ---------- plumbing ----------
    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        if self.unread:
            # Refused before its body was read: what is left of it must not be taken for the next request.
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.cors()
        self.end_headers()
        self.wfile.write(data)

    def cors(self):
        # The juntos web (TV/PC) reports progress from another origin. Tokens
        # travel in Authorization, never in cookies, so a wildcard is safe.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Range")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")

    def body(self, limit=None):
        length = int(self.headers.get("Content-Length") or 0)
        if length > (limit or MAX_BODY):
            raise Fail(413, "too_large")
        self.unread = False
        if length == 0:
            return {}
        try:
            value = json.loads(self.rfile.read(length))
        except ValueError:
            raise Fail(400, "bad_json")
        if not isinstance(value, dict):
            raise Fail(400, "bad_json")
        return value

    def token(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return (query.get("t") or [""])[0]

    def session(self):
        token = self.token()
        if not token:
            raise Fail(401, "no_session")
        row = q("SELECT s.token_hash, s.device, s.kind, t.id AS tv, t.until, t.locked, t.name AS tv_name, a.* "
                "FROM sessions s JOIN accounts a ON a.id=s.account_id LEFT JOIN tvs t ON t.token_hash=s.token_hash "
                "WHERE s.token_hash=?", (token_hash(token),), one=True)
        if row is None:
            raise Fail(401, "no_session")
        t = now_ms()
        if row["tv"] and tv_locked(row, t):
            # Kept, so that a new date is not enough: it takes the admin at the TV's code.
            if not row["locked"]:
                q("UPDATE tvs SET locked=1 WHERE id=?", (row["tv"],))
                log(f"TV bloqueada pela data: {row['tv']}")
            raise Fail(403, "locked")
        q("UPDATE sessions SET seen=? WHERE token_hash=?", (t, row["token_hash"]))
        return row

    def person(self):
        """A signed-in phone or browser. A TV stands in a room others use: it watches, it does not manage."""
        acc = self.session()
        if acc["kind"] == "tv":
            raise Fail(403, "not_on_tv")
        return acc

    def caller(self):
        """Who is asking, as the nearest proxy saw it (Tailscale writes this header itself)."""
        ahead = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        return "from:" + (ahead or self.client_address[0])

    def from_internet(self):
        return self.headers.get("Tailscale-Funnel-Request") is not None

    def profile(self, acc, pid):
        p = q("SELECT * FROM profiles WHERE id=? AND account_id=?", (pid, acc["id"]), one=True)
        if p is None:
            raise Fail(404, "no_profile")
        return p

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.route("GET")

    def do_HEAD(self):
        self.route("HEAD")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_PATCH(self):
        self.route("PATCH")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        path = urllib.parse.urlsplit(self.path).path
        self.unread = self.headers.get("Content-Length", "0") != "0" or "Transfer-Encoding" in self.headers
        try:
            if path.startswith("/ts/"):
                return self.torrserver(method)
            if method == "GET" and path.startswith("/addon/"):
                return self.addon(path)
            if method in ("GET", "HEAD") and path in ("/", "/index.html"):
                return self.static("page.html", "text/html; charset=utf-8")
            if method == "GET" and path == "/icon.svg":
                return self.static("icon.svg", "image/svg+xml")
            if method == "GET" and path == "/sdk.js":
                return self.static("sdk.js", "text/javascript; charset=utf-8")
            if method in ("GET", "HEAD") and path == "/tela":
                self.send_response(302)
                self.send_header("Location", "/tela/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method in ("GET", "HEAD") and path.startswith("/tela/"):
                return self.tela(path[6:] or "index.html")
            if not path.startswith("/api/"):
                raise Fail(404, "not_found")
            if method == "GET" and path.startswith(("/api/catalog/", "/api/catalog-art/")):
                return self.get_catalog(path)
            if method == "GET" and path.startswith("/api/casa/"):
                return self.get_house(path[10:])
            if method == "GET" and path.startswith("/api/subtitle/"):
                return self.get_subtitle(path[14:])
            if method == "GET" and path.startswith("/api/frames/"):
                return self.get_frame(path)
            if method == "GET" and path.startswith("/api/channel/"):
                return self.get_channel(path[13:])
            if method == "GET" and path == "/api/qr":
                return self.get_qr()
            if method == "GET" and path.startswith("/api/studios"):
                return self.get_studio(path)
            parts = [p for p in path[5:].split("/") if p]
            handler = self.api(method, parts)
            if handler is None:
                raise Fail(404, "not_found")
        except Fail as fail:
            self.send_json(fail.status, {"error": fail.code})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            log(f"erro {method} {path}: {exc!r}")
            try:
                self.send_json(500, {"error": "internal"})
            except OSError:
                pass

    def static(self, name, kind):
        with open(os.path.join(HERE, name), "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        return True

    # ---------- API ----------
    def api(self, method, parts):
        key = (method, "/".join(p if not p.isdigit() else "#" for p in parts))
        ids = [int(p) for p in parts if p.isdigit()]
        routes = {
            ("GET", "health"): self.health,
            ("POST", "checkup"): self.checkup,
            ("GET", "checkup/torrent"): self.checkup_torrent,
            ("GET", "checkup/way"): self.checkup_way,
            ("POST", "auth/register"): self.register,
            ("POST", "auth/login"): self.login,
            ("POST", "auth/logout"): self.logout,
            ("GET", "me"): self.me,
            ("GET", "sessions"): self.sessions,
            ("GET", "near"): self.near,
            ("POST", "profiles"): self.create_profile,
            ("PATCH", "profiles/#"): self.edit_profile,
            ("DELETE", "profiles/#"): self.delete_profile,
            ("GET", "profiles/#/photo"): self.get_photo,
            ("PUT", "profiles/#/photo"): self.put_photo,
            ("DELETE", "profiles/#/photo"): self.delete_photo,
            ("GET", "profiles/#/progress"): self.get_progress,
            ("PUT", "profiles/#/progress"): self.put_progress,
            ("DELETE", "profiles/#/progress"): self.delete_progress,
            ("GET", "profiles/#/list"): self.get_list,
            ("PUT", "profiles/#/list"): self.put_list,
            ("DELETE", "profiles/#/list"): self.delete_list,
            ("GET", "profiles/#/lists"): self.get_lists,
            ("PUT", "profiles/#/lists"): self.put_lists,
            ("PUT", "tmdb"): self.put_tmdb,
            ("POST", "pair/start"): self.pair_start,
            ("GET", "pair/poll"): self.pair_poll,
            ("GET", "pair/info"): self.pair_info,
            ("POST", "pair/approve"): self.pair_approve,
            ("GET", "tvs"): self.get_tvs,
            ("PATCH", "tvs/#"): self.edit_tv,
            ("DELETE", "tvs/#"): self.delete_tv,
            ("POST", "admin/invite"): self.rotate_invite,
            ("GET", "outside"): self.get_outside,
            ("PUT", "outside"): self.put_outside,
            ("GET", "sources"): self.get_sources,
            ("POST", "sources"): self.add_source,
            ("PATCH", "sources/#"): self.edit_source,
            ("DELETE", "sources/#"): self.delete_source,
            ("GET", "streams"): self.get_streams,
            ("GET", "play"): self.get_play,
            ("GET", "options"): self.get_options,
            ("GET", "frames"): self.get_frames,
            ("GET", "subtitles"): self.get_subtitles,
            ("GET", "app"): self.get_app,
            ("PUT", "app"): self.put_app,
            ("GET", "app/apk"): self.get_apk,
            ("GET", "pic"): self.get_pic,
            ("GET", "via"): self.get_via,
            ("HEAD", "via"): self.get_via,
        }
        handler = routes.get(key)
        if handler is None:
            return None
        handler(*ids)
        return True

    def checkup_torrent(self):
        """How fast a torrent comes to this Umbrel: /api/checkup/torrent?link=&index="""
        self.session()
        p = self.query()
        if not gemeos.ref_of(p.get("link")) or not (p.get("index") or "").isdigit():
            raise Fail(400, "bad_query")
        if not doctor.lock.acquire(blocking=False):
            raise Fail(429, "busy")
        try:
            got = doctor.flow(p["link"], int(p["index"]))
        finally:
            doctor.lock.release()
        log("exame do torrent: " + json.dumps(got))
        self.send_json(200, got)

    def checkup_way(self):
        """8 MB of nothing, for the phone to time the way from here to it."""
        self.session()
        block, times = os.urandom(1 << 16), 128
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(block) * times))
        self.send_header("Cache-Control", "no-store")
        self.cors()
        self.end_headers()
        for _ in range(times):
            self.wfile.write(block)

    def checkup(self):
        """Why nothing plays, looked at from in here (rede.py). Half a minute, one at a time."""
        self.session()
        if doctor.lock.locked():
            raise Fail(429, "busy")
        got = doctor.look()
        log("exame da rede: " + json.dumps(got))
        self.send_json(200, dict(got, port=port_state().get("state")))

    def health(self):
        ts = False
        try:
            conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=2)
            conn.request("GET", "/echo")
            ts = conn.getresponse().status == 200
            conn.close()
        except OSError:
            pass
        has_accounts = q("SELECT COUNT(*) AS n FROM accounts", one=True)["n"] > 0
        self.send_json(200, {"app": "juntos-contas", "version": VERSION, "torrserver": ts,
                             "needsInvite": has_accounts})

    def register(self):
        b = self.body()
        email = text(b, "email", 254).lower()
        name = text(b, "name", 40)
        password = text(b, "password", 200)
        device = text(b, "device", 60, required=False) or "Dispositivo"
        if not EMAIL.match(email):
            raise Fail(400, "bad_email")
        if len(password) < 6:
            raise Fail(400, "short_password")
        first = q("SELECT COUNT(*) AS n FROM accounts", one=True)["n"] == 0
        who = self.caller()
        attempts.check(**{who: 10})
        if first and self.from_internet():
            raise Fail(403, "first_at_home")
        if not first:
            code = (text(b, "invite", 40, required=False) or "").upper().replace("-", "")
            if not hmac.compare_digest(code.encode(), invite_code().encode()):
                attempts.count(who)
                raise Fail(403, "bad_invite")
        if q("SELECT id FROM accounts WHERE email=?", (email,), one=True):
            raise Fail(409, "email_taken")
        salt = secrets.token_bytes(16)
        q("INSERT INTO accounts(email,name,salt,hash,admin,created) VALUES(?,?,?,?,?,?)",
          (email, name, salt, hash_password(password, salt), 1 if first else 0, now_ms()))
        acc = q("SELECT * FROM accounts WHERE email=?", (email,), one=True)
        q("INSERT INTO profiles(account_id,name,avatar,kids,created) VALUES(?,?,?,?,?)",
          (acc["id"], name, AVATARS[0], 0, now_ms()))
        token = new_session(acc["id"], device, "phone")
        log(f"conta criada: {acc['id']}")
        self.send_json(201, {"token": token, **self.me_payload(acc)})

    def login(self):
        b = self.body()
        email = text(b, "email", 254).lower()
        password = text(b, "password", 200)
        device = text(b, "device", 60, required=False) or "Dispositivo"
        who, whom = self.caller(), "to:" + email
        attempts.check(**{who: 10, whom: 40})
        acc = q("SELECT * FROM accounts WHERE email=?", (email,), one=True)
        # The work is done for an unknown e-mail too: the time taken tells nobody who has an account.
        digest = hash_password(password, acc["salt"] if acc else b"juntos-no-account")
        if acc is None or not hmac.compare_digest(digest, acc["hash"]):
            attempts.count(who, whom)
            time.sleep(0.6)
            raise Fail(401, "bad_login")
        token = new_session(acc["id"], device, "phone")
        self.send_json(200, {"token": token, **self.me_payload(acc)})

    def logout(self):
        token = self.token()
        q("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
        self.send_json(200, {"ok": True})

    def me_payload(self, acc, tv=None):
        profiles = [profile_json(p) for p in q("SELECT * FROM profiles WHERE account_id=? ORDER BY id", (acc["id"],))]
        out = {"account": account_json(acc), "profiles": profiles, "tmdb": setting("tmdb_key", "")}
        if tv is None and "kind" in acc.keys() and acc["kind"] == "tv":
            tv = q("SELECT * FROM tvs WHERE id=?", (acc["tv"],), one=True)
        if tv is not None:
            # A TV in somebody else's room is told who is watching, and nothing to act with.
            out["account"].update(email="", admin=False)
            out["tv"] = {"name": tv["name"], "until": tv["until"], "now": now_ms()}
        elif acc["admin"]:
            out["invite"] = invite_code()
        return out

    def me(self):
        acc = self.session()
        self.send_json(200, self.me_payload(acc))

    def near(self):
        """The key for the phone to hand its downloads to the Switch directly. A phone also learns whether there is a Switch at all."""
        acc = self.session()
        if acc["until"]:
            raise Fail(403, "not_on_guest")   # a TV with an end date would keep it after that
        if self.query().get("device") == "switch" and setting(f"near_switch:{acc['id']}") != "1":
            set_setting(f"near_switch:{acc['id']}", "1")
        self.send_json(200, {"key": near_key(acc["id"]), "switch": setting(f"near_switch:{acc['id']}") == "1"})

    def sessions(self):
        acc = self.session()
        rows = q("SELECT device, kind, created, seen FROM sessions WHERE account_id=? ORDER BY seen DESC", (acc["id"],))
        self.send_json(200, {"sessions": [dict(r) for r in rows]})

    def rotate_invite(self):
        self.admin()
        q("DELETE FROM settings WHERE key='invite'")
        self.send_json(200, {"invite": invite_code()})

    def create_profile(self):
        acc = self.session()
        b = self.body()
        n = q("SELECT COUNT(*) AS n FROM profiles WHERE account_id=?", (acc["id"],), one=True)["n"]
        if n >= MAX_PROFILES:
            raise Fail(409, "too_many_profiles")
        avatar = text(b, "avatar", 20, required=False) or AVATARS[n % len(AVATARS)]
        q("INSERT INTO profiles(account_id,name,avatar,kids,created) VALUES(?,?,?,?,?)",
          (acc["id"], text(b, "name", 30), avatar, 1 if b.get("kids") else 0, now_ms()))
        self.send_json(201, self.me_payload(acc))

    def edit_profile(self, pid):
        acc = self.session()
        p = self.profile(acc, pid)
        b = self.body()
        name = text(b, "name", 30, required=False) or p["name"]
        avatar = text(b, "avatar", 20, required=False) or p["avatar"]
        kids = p["kids"] if "kids" not in b else (1 if b.get("kids") else 0)
        q("UPDATE profiles SET name=?, avatar=?, kids=? WHERE id=?", (name, avatar, kids, pid))
        self.send_json(200, self.me_payload(acc))

    # ---------- profile photos: one small picture per profile, the same on every device ----------
    def put_photo(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        mime = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise Fail(415, "bad_image")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_PHOTO:
            raise Fail(413, "too_large")
        data = self.rfile.read(length)
        q("INSERT OR REPLACE INTO photos(profile_id,mime,data,updated) VALUES(?,?,?,?)", (pid, mime, data, now_ms()))
        self.send_json(200, self.me_payload(acc))

    def get_photo(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        ph = q("SELECT mime, data FROM photos WHERE profile_id=?", (pid,), one=True)
        if ph is None:
            raise Fail(404, "no_photo")
        self.send_response(200)
        self.send_header("Content-Type", ph["mime"])
        self.send_header("Content-Length", str(len(ph["data"])))
        self.send_header("Cache-Control", "private, max-age=31536000")
        self.cors()
        self.end_headers()
        self.wfile.write(ph["data"])

    def delete_photo(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        q("DELETE FROM photos WHERE profile_id=?", (pid,))
        self.send_json(200, self.me_payload(acc))

    def delete_profile(self, pid):
        acc = self.person()
        self.profile(acc, pid)
        if q("SELECT COUNT(*) AS n FROM profiles WHERE account_id=?", (acc["id"],), one=True)["n"] <= 1:
            raise Fail(409, "last_profile")
        q("DELETE FROM profiles WHERE id=?", (pid,))
        q("DELETE FROM progress WHERE profile_id=?", (pid,))
        q("DELETE FROM mylist WHERE profile_id=?", (pid,))
        q("DELETE FROM photos WHERE profile_id=?", (pid,))
        q("DELETE FROM lists WHERE profile_id=?", (pid,))
        q("DELETE FROM list_items WHERE profile_id=?", (pid,))
        self.send_json(200, self.me_payload(acc))

    def since(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        try:
            return int((query.get("since") or ["0"])[0])
        except ValueError:
            return 0

    def get_progress(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        since = self.since()
        rows = q("SELECT * FROM progress WHERE profile_id=? AND updated>? ORDER BY updated DESC LIMIT 500",
                 (pid, since))
        if since == 0:
            rows = [r for r in rows if not r["deleted"]]
        self.send_json(200, {"items": [progress_json(r) for r in rows], "now": now_ms()})

    def put_progress(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        b = self.body()
        meta_id = text(b, "id", 128)
        if not META_ID.match(meta_id):
            raise Fail(400, "bad_id")
        kind = text(b, "type", 10)
        if kind not in ("movie", "series"):
            raise Fail(400, "bad_type")
        season = number(b, "season", required=False)
        episode = number(b, "episode", required=False)
        position = float(number(b, "position"))
        duration = float(number(b, "duration"))
        key = meta_id if kind == "movie" else f"{meta_id}:{int(season or 0)}:{int(episode or 0)}"
        watched = 1 if b.get("watched") or (duration > 0 and position / duration >= WATCHED_RATIO) else 0
        source = b.get("source")
        source_json = json.dumps(source)[:4000] if isinstance(source, dict) else None
        updated = int(number(b, "updated", required=False, limit=MAX_TIME) or now_ms())
        updated = min(updated, now_ms())
        old = q("SELECT updated FROM progress WHERE profile_id=? AND key=?", (pid, key), one=True)
        if old is not None and old["updated"] > updated:
            # Last writer wins by the time the position was taken, not by
            # arrival: an offline phone syncing late does not rewind the TV.
            self.send_json(200, {"ok": True, "stale": True})
            return
        device = acc["device"]
        q("""INSERT INTO progress(profile_id,key,meta_id,type,season,episode,position,duration,watched,
                 title,subtitle,poster,background,logo,source,device,updated,deleted)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
             ON CONFLICT(profile_id,key) DO UPDATE SET position=excluded.position, duration=excluded.duration,
                 watched=excluded.watched, title=excluded.title, subtitle=excluded.subtitle,
                 poster=excluded.poster, background=excluded.background, logo=excluded.logo,
                 source=COALESCE(excluded.source, progress.source), device=excluded.device,
                 updated=excluded.updated, deleted=0""",
          (pid, key, meta_id, kind, season, episode, position, duration, watched,
           text(b, "title", 200, False), text(b, "subtitle", 200, False), text(b, "poster", 500, False),
           text(b, "background", 500, False), text(b, "logo", 500, False), source_json, device, updated))
        self.send_json(200, {"ok": True, "key": key, "watched": bool(watched)})

    def delete_progress(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        meta_id = (query.get("id") or [""])[0]
        q("UPDATE progress SET deleted=1, updated=? WHERE profile_id=? AND (meta_id=? OR key=?)",
          (now_ms(), pid, meta_id, meta_id))
        self.send_json(200, {"ok": True})

    def get_list(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        since = self.since()
        rows = q("SELECT * FROM mylist WHERE profile_id=? AND added>? ORDER BY added DESC", (pid, since))
        if since == 0:
            rows = [r for r in rows if not r["deleted"]]
        self.send_json(200, {"items": [list_json(r) for r in rows], "now": now_ms()})

    def put_list(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        b = self.body()
        meta_id = text(b, "id", 128)
        if not META_ID.match(meta_id):
            raise Fail(400, "bad_id")
        q("""INSERT INTO mylist VALUES(?,?,?,?,?,?,?,0) ON CONFLICT(profile_id,meta_id) DO UPDATE SET
                 type=excluded.type, title=excluded.title, poster=excluded.poster,
                 background=excluded.background, added=excluded.added, deleted=0""",
          (pid, meta_id, text(b, "type", 10), text(b, "title", 200, False), text(b, "poster", 500, False),
           text(b, "background", 500, False), now_ms()))
        self.send_json(200, {"ok": True})

    def delete_list(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        q("UPDATE mylist SET deleted=1, added=? WHERE profile_id=? AND meta_id=?",
          (now_ms(), pid, (query.get("id") or [""])[0]))
        self.send_json(200, {"ok": True})

    # The lists a person makes and names. A device sends its whole copy of a
    # list, marks of what was taken out included, and each title keeps the
    # newest word on it: two phones editing the same list both win.
    def lists_payload(self, pid, rows):
        out = []
        for r in rows:
            items = q("SELECT * FROM list_items WHERE profile_id=? AND list_id=? ORDER BY added DESC", (pid, r["id"]))
            out.append({"id": r["id"], "name": r["name"], "updated": r["updated"], "deleted": bool(r["deleted"]),
                        "items": [list_json(i) for i in items]})
        return out

    def get_lists(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        now, since = now_ms(), self.since()
        rows = q("SELECT * FROM lists WHERE profile_id=? AND changed>? ORDER BY updated DESC", (pid, since))
        self.send_json(200, {"items": self.lists_payload(pid, rows), "now": now})

    def put_lists(self, pid):
        acc = self.session()
        self.profile(acc, pid)
        b = self.body(1 << 20)
        lid = text(b, "id", 64)
        if not META_ID.match(lid):
            raise Fail(400, "bad_id")
        name = text(b, "name", 60)
        items = b.get("items") or []
        if not isinstance(items, list) or len(items) > MAX_LIST_ITEMS:
            raise Fail(400, "bad_items")
        clean = []
        now = now_ms()
        for i in items:
            if not isinstance(i, dict) or not META_ID.match(text(i, "id", 128)) or i.get("type") not in ("movie", "series"):
                raise Fail(400, "bad_items")
            clean.append((pid, lid, i["id"], i["type"], text(i, "title", 200, False), text(i, "poster", 500, False),
                          text(i, "background", 500, False), min(int(number(i, "added", required=False, limit=MAX_TIME) or now), now),
                          1 if i.get("deleted") else 0))
        old = q("SELECT 1 FROM lists WHERE profile_id=? AND id=?", (pid, lid), one=True)
        if old is None and q("SELECT COUNT(*) AS n FROM lists WHERE profile_id=?", (pid,), one=True)["n"] >= MAX_LISTS:
            raise Fail(409, "too_many_lists")
        updated = min(int(number(b, "updated", required=False, limit=MAX_TIME) or now), now)
        with db_lock:
            db.execute("""INSERT INTO lists VALUES(?,?,?,?,?,?) ON CONFLICT(profile_id,id) DO UPDATE SET
                name=CASE WHEN excluded.updated>=lists.updated THEN excluded.name ELSE lists.name END,
                deleted=CASE WHEN excluded.updated>=lists.updated THEN excluded.deleted ELSE lists.deleted END,
                updated=MAX(excluded.updated, lists.updated), changed=excluded.changed""",
                       (pid, lid, name, updated, 1 if b.get("deleted") else 0, now))
            db.executemany("""INSERT INTO list_items VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(profile_id,list_id,meta_id) DO UPDATE SET
                type=excluded.type, title=excluded.title, poster=excluded.poster, background=excluded.background,
                added=excluded.added, deleted=excluded.deleted WHERE excluded.added>=list_items.added""", clean)
            db.commit()
        self.send_json(200, {"ok": True})

    def put_tmdb(self):
        """The house's TMDB key: from here on the catalogue of every device is asked with it."""
        self.admin()
        key = text(self.body(), "key", 400, required=False) or ""
        if key and not re.fullmatch(r"[A-Za-z0-9._-]{20,400}", key):
            raise Fail(400, "bad_key")
        try:
            if key and not own_tmdb.works(key):
                raise Fail(400, "bad_key")
            reached = True
        except (OSError, ValueError):
            reached = False    # kept all the same: the phone has just tried it
        set_setting("tmdb_key", key)
        self.send_json(200, {"ok": True, "house": True, "reached": reached})

    # TV login, like "enter this code on your phone": the TV shows a code (and the
    # same code as a QR), a signed-in phone approves it, and the TV's next poll
    # gets a token. The code is on a screen anyone can see, so collecting the
    # token also takes the secret only that TV was given.
    def pair_start(self):
        b = self.body()
        device = text(b, "device", 60, required=False) or "TV"
        uid = text(b, "uid", 64, required=False)
        who = "pair:" + self.caller()
        attempts.check(**{who: 60})
        attempts.count(who)
        q("DELETE FROM pairs WHERE created<?", (now_ms() - PAIR_SECONDS * 1000,))
        if q("SELECT COUNT(*) AS n FROM pairs", one=True)["n"] >= 500:
            raise Fail(429, "too_many_tries")
        code = "".join(secrets.choice("BCDFGHJKLMNPQRSTVWXZ") for _ in range(6))
        secret = secrets.token_urlsafe(24)
        q("INSERT INTO pairs(code,device,created,secret,uid) VALUES(?,?,?,?,?)", (code, device, now_ms(), token_hash(secret), uid))
        tv = q("SELECT * FROM tvs WHERE uid=?", (uid,), one=True) if uid else None
        self.send_json(201, {"code": code, "secret": secret, "expiresIn": PAIR_SECONDS, "locked": bool(tv and tv_locked(tv))})

    def pair_row(self, code):
        code = code.upper().replace(" ", "").replace("-", "")
        row = q("SELECT * FROM pairs WHERE code=?", (code,), one=True)
        return row if row is not None and now_ms() - row["created"] <= PAIR_SECONDS * 1000 else None

    def pair_poll(self):
        query = self.query()
        row = self.pair_row(query.get("code", ""))
        if row is None or not hmac.compare_digest(token_hash(query.get("secret", "")), row["secret"] or ""):
            raise Fail(404, "expired")
        if not row["token"]:
            self.send_json(200, {"status": "waiting"})
            return
        q("DELETE FROM pairs WHERE code=?", (row["code"],))
        acc = q("SELECT * FROM accounts WHERE id=?", (row["account_id"],), one=True)
        tv = q("SELECT * FROM tvs WHERE token_hash=?", (token_hash(row["token"]),), one=True)
        if acc is None or tv is None:
            raise Fail(404, "expired")
        self.send_json(200, {"status": "ok", "token": row["token"], **self.me_payload(acc, tv)})

    def pair_waiting(self, acc, code):
        """The TV behind a code, for the person about to let it in."""
        who = f"code:{acc['id']}"
        attempts.check(**{who: 20})
        row = self.pair_row(code)
        if row is None or row["token"]:
            attempts.count(who)
            raise Fail(404, "bad_code")
        return row, q("SELECT * FROM tvs WHERE uid=?", (row["uid"],), one=True) if row["uid"] else None

    def pair_info(self):
        acc = self.person()
        row, tv = self.pair_waiting(acc, self.query().get("code", ""))
        self.send_json(200, {"device": tv["name"] if tv else row["device"], "locked": bool(tv and tv_locked(tv))})

    def until(self, b):
        """The moment a TV closes by itself; 0 for one that stays."""
        value = b.get("until") or 0
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value < MAX_TIME:
            raise Fail(400, "bad_until")
        if value and value <= now_ms():
            raise Fail(400, "past_until")
        return int(value)

    def pair_approve(self):
        acc = self.person()
        b = self.body()
        row, tv = self.pair_waiting(acc, text(b, "code", 12))
        until = self.until(b)
        if not acc["admin"] and (until or (tv and (tv["until"] or tv["locked"]))):
            raise Fail(403, "not_admin")
        name = text(b, "name", 60, required=False) or (tv["name"] if tv else row["device"])
        if tv and tv["token_hash"]:
            q("DELETE FROM sessions WHERE token_hash=?", (tv["token_hash"],))
        token = new_session(acc["id"], row["device"], "tv")
        q("INSERT INTO tvs(uid,name,account_id,token_hash,until,created) VALUES(?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
          "name=excluded.name, account_id=excluded.account_id, token_hash=excluded.token_hash, until=excluded.until, locked=0",
          (row["uid"] or secrets.token_hex(16), name, acc["id"], token_hash(token), until, now_ms()))
        q("UPDATE pairs SET token=?, account_id=? WHERE code=?", (token, acc["id"], row["code"]))
        self.send_json(200, {"ok": True, "device": name})

    # ---------- the TVs, from the phone ----------
    def tvs_payload(self, acc):
        rows = q("SELECT t.*, s.seen, a.name AS owner FROM tvs t JOIN accounts a ON a.id=t.account_id "
                 "LEFT JOIN sessions s ON s.token_hash=t.token_hash WHERE t.account_id=? OR ? ORDER BY t.created DESC",
                 (acc["id"], acc["admin"]))
        return {"now": now_ms(), "tvs": [
            {"id": r["id"], "name": r["name"], "until": r["until"], "locked": tv_locked(r), "seen": r["seen"] or 0,
             "owner": None if r["account_id"] == acc["id"] else r["owner"]} for r in rows]}

    def get_tvs(self):
        self.send_json(200, self.tvs_payload(self.person()))

    def tv(self, acc, tid):
        tv = q("SELECT * FROM tvs WHERE id=? AND (account_id=? OR ?)", (tid, acc["id"], acc["admin"]), one=True)
        if tv is None:
            raise Fail(404, "no_tv")
        return tv

    def edit_tv(self, tid):
        acc = self.person()
        tv = self.tv(acc, tid)
        b = self.body()
        name = text(b, "name", 60, required=False) or tv["name"]
        if ("until" in b or b.get("lock")) and not acc["admin"]:
            raise Fail(403, "not_admin")
        if "until" in b and tv_locked(tv):
            raise Fail(409, "locked")
        until = self.until(b) if "until" in b else tv["until"]
        q("UPDATE tvs SET name=?, until=?, locked=? WHERE id=?", (name, until, 1 if b.get("lock") or tv["locked"] else 0, tid))
        if until or b.get("lock"):
            near_key(tv["account_id"], fresh=True)
        self.send_json(200, self.tvs_payload(acc))

    def delete_tv(self, tid):
        acc = self.person()
        tv = self.tv(acc, tid)
        if (tv["until"] or tv["locked"]) and not acc["admin"]:
            raise Fail(403, "not_admin")
        q("DELETE FROM sessions WHERE token_hash=?", (tv["token_hash"],))
        q("DELETE FROM tvs WHERE id=?", (tid,))
        near_key(tv["account_id"], fresh=True)   # the ones that stay learn the new one
        self.send_json(200, self.tvs_payload(acc))

    def get_outside(self):
        acc = self.person()
        if acc["admin"]:
            return self.send_json(200, outside.state())
        url = setting("outside_url") if outside.wanted else None
        self.send_json(200, {"state": "on", "url": url} if url else {"state": "off"})

    def put_outside(self):
        self.admin()
        on = self.body().get("on")
        if not isinstance(on, bool):
            raise Fail(400, "bad_on")
        try:
            outside.turn(on)
        except Unavailable as exc:
            log(f"acesso de fora: {exc}")
            raise Fail(503, "tunnel_down")
        self.send_json(200, outside.state())

    # ---------- source hub ----------
    def query(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def admin(self):
        acc = self.person()
        if not acc["admin"]:
            raise Fail(403, "not_admin")
        return acc

    def sources_payload(self, acc):
        out = []
        for r in q("SELECT * FROM sources ORDER BY id"):
            h = hub_health.get(r["id"], {})
            item = {"id": r["id"], "name": r["name"], "kind": r["kind"], "enabled": bool(r["enabled"]),
                    "indexers": r["indexers"], "ms": h.get("ms"), "found": h.get("found"), "error": h.get("error")}
            if acc["admin"]:
                # Only the host: addon addresses and feeds often carry a private key in the path.
                item["host"] = urllib.parse.urlsplit(r["url"]).netloc
            out.append(item)
        return {"sources": out, "port": port_state(), "addon": f"/addon/{addon_key()}/manifest.json"}

    def get_sources(self):
        self.send_json(200, self.sources_payload(self.person()))

    def add_source(self):
        acc = self.admin()
        b = self.body()
        kind = text(b, "kind", 12)
        if kind not in KINDS or kind == "archive":
            raise Fail(400, "bad_kind")
        url = source_address(text(b, "url", 6000))
        if urllib.parse.urlsplit(url).scheme not in ("http", "https") or not urllib.parse.urlsplit(url).hostname:
            raise Fail(400, "bad_url")
        key = text(b, "key", 200, required=False)
        if q("SELECT COUNT(*) AS n FROM sources", one=True)["n"] >= MAX_SOURCES:
            raise Fail(409, "too_many_sources")
        if own_addon(url):
            raise Fail(409, "own_addon")

        def there():
            return any(source_spot(r["url"] or "") == source_spot(url) for r in q("SELECT url FROM sources"))

        if there():
            raise Fail(409, "source_exists")
        try:
            name, count = test_source(kind, url, key)
        except urllib.error.HTTPError as e:
            raise Fail(400, "bad_key" if e.code in (401, 403) else "source_error")
        except (OSError, ValueError, AttributeError):
            raise Fail(400, "source_unreachable")
        name = text(b, "name", 40, required=False) or name
        with hub_lock:
            # Tapped twice, or from two phones, while the first was still being tried.
            if there():
                raise Fail(409, "source_exists")
            q("INSERT INTO sources(name,kind,url,apikey,enabled,indexers,added) VALUES(?,?,?,?,1,?,?)",
              (name, kind, url, key, count, now_ms()))
            hub_runs.clear()
        self.send_json(201, self.sources_payload(acc))

    def edit_source(self, sid):
        acc = self.admin()
        q("UPDATE sources SET enabled=? WHERE id=?", (1 if self.body().get("enabled") else 0, sid))
        hub_health.pop(sid, None)
        with hub_lock:
            hub_runs.clear()
        self.send_json(200, self.sources_payload(acc))

    def delete_source(self, sid):
        acc = self.admin()
        q("DELETE FROM sources WHERE id=?", (sid,))
        with hub_lock:
            hub_runs.clear()
        self.send_json(200, self.sources_payload(acc))

    def get_streams(self):
        self.session()
        p = self.query()
        try:
            wait = min(max(float(p.get("wait", "3")), 0), 20)
            after = int(p.get("after", "0"))
            year = int(p["year"]) if p.get("year") else None
            want = wanted(p.get("type"), p.get("id"), p.get("season"), p.get("episode"), [p.get("title")], year)
        except ValueError:
            raise Fail(400, "bad_query")
        streams, done = hub_run(want).answer(wait, after)
        self.send_json(200, {"streams": streams, "done": done})

    def get_options(self):
        """All there is for a title, for a person to choose from: the same question as play, and "pick" goes back to it."""
        self.session()
        p = self.query()
        try:
            wait = min(max(float(p.get("wait", "3")), 0), 20)
            after = int(p.get("after", "0"))
            quality = min(max(int(p.get("quality", "3")), 1), 4)
            want = wanted(p.get("type"), imdb_of(p.get("type"), p.get("id") or ""), p.get("season"), p.get("episode"), [p.get("title")])
        except ValueError:
            raise Fail(400, "bad_query")
        run = hub_run(want)
        streams, done = run.answer(wait, after)
        found = tocar.offered(streams, want, p.get("dubbed") == "1", quality, (p.get("device") or "")[:20], {"1": 1, "2": 2}.get(p.get("light"), 0))
        self.send_json(200, {"options": found, "seen": len(streams), "done": done, "why": run.report()["why"] if done and not found else ""})

    def get_play(self):
        """
        The address to play for a title, chosen here. Ask with wait and the last
        stage seen; it answers when that changes: search, connect, then ready or
        none. avoid takes the keys of what already failed on this device.
        """
        self.session()
        p = self.query()
        try:
            wait = min(max(float(p.get("wait", "0")), 0), 20)
            at = min(max(float(p.get("at", "0")), 0), 0.98)
            quality = min(max(int(p.get("quality", "3")), 1), 4)
            want = wanted(p.get("type"), imdb_of(p.get("type"), p.get("id") or ""), p.get("season"), p.get("episode"), [p.get("title")])
        except ValueError:
            raise Fail(400, "bad_query")
        failed = tuple(k for k in (p.get("avoid") or "").split(",") if k)[:20]
        run = plays.get(None, hub_run, want, p.get("dubbed") == "1", quality, (p.get("device") or "")[:20], failed, at,
                        {"1": 1, "2": 2}.get(p.get("light"), 0), (p.get("pick") or "")[:16])
        got = run.answer(wait, p.get("seen"))
        if str(got.get("url") or "").startswith("http"):
            got["via"] = via.sealed(got["url"], via_secret())
        if got.get("stage") == "none":
            got["sources"] = run.search.report()
            if run.pick:
                got["sources"]["why"] = "Essa fonte não mandou vídeo agora. Escolha outra."
        self.send_json(200, got)

    # ---------- for a device that cannot get out by itself (via.py) ----------
    def get_pic(self):
        self.session()
        url = self.query().get("u") or ""
        if not via.allowed(url):
            raise Fail(400, "bad_picture")
        got = pictures.get(url)
        if got is None:
            raise Fail(502, "no_picture")
        self.send_bytes(*got, "private, max-age=604800")

    def pass_on(self, got):
        got.getheader = got.headers.get
        with got:
            self.relay(self.command, got, got)

    def get_via(self):
        self.session()
        p = self.query()
        url = via.unsealed(p.get("u") or "", p.get("s") or "", via_secret())
        if url is None:
            raise Fail(403, "bad_link")
        try:
            got = via.link(url, self.headers.get("Range"))
        except (OSError, ValueError):
            raise Fail(502, "link_down")
        self.pass_on(got)

    def get_channel(self, name):
        self.session()
        try:
            got = via.channel(name)
        except (OSError, ValueError):
            raise Fail(502, "channel_down")
        if got is None:
            raise Fail(404, "not_found")
        self.pass_on(got)

    def get_frames(self):
        """
        The small pictures of the film at a /ts/stream address: the same link and
        index, plus where it plays and whether the player has plenty in hand.
        """
        self.session()
        p = self.query()
        try:
            got = frames.open(p.get("link") or "", int(p.get("index") or 0), float(p.get("at") or 0), p.get("calm") == "1")
        except (ValueError, OverflowError):
            raise Fail(400, "bad_query")
        self.send_json(200, got)

    def get_frame(self, path):
        self.session()
        got = quadros.NAME.match(path[len("/api/frames/"):])
        if not got or not got.group(2):
            raise Fail(404, "not_found")
        focus = self.query().get("focus") or ""
        data = frames.picture(got.group(1), int(got.group(2)), int(focus) if focus.isdigit() else None)
        if data is None:
            raise Fail(404, "no_frame")
        self.send_bytes(data, "image/jpeg", "private, max-age=86400")

    def get_subtitles(self):
        self.session()
        p = self.query()
        try:
            want = wanted(p.get("type"), imdb_of(p.get("type"), p.get("id") or ""), p.get("season"), p.get("episode"))
        except ValueError:
            raise Fail(400, "bad_query")
        self.send_json(200, {"subtitles": tela.subtitles(want)})

    # ---------- the screens for a Samsung or a browser (tela.py) ----------
    def send_bytes(self, data, kind, cache, status=200):
        packed = len(data) > 1000 and "gzip" in self.headers.get("Accept-Encoding", "") and not kind.startswith(("image/jp", "image/pn"))
        if packed:
            data = gzip.compress(data, 5)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def tela(self, name):
        got = page.read(name)
        if got is None and name == "index.html":
            try:
                got = page.read(name) if page.update() else None
            except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                log(f"tela: {exc!r}")
        if got is None:
            raise Fail(503 if name == "index.html" else 404, "no_page" if name == "index.html" else "not_found")
        data, kind, lasting = got
        self.send_bytes(data, kind, "max-age=31536000, immutable" if lasting else "no-cache")

    def get_catalog(self, path):
        self.session()
        _, _, what, rest = path.split("/", 3)
        data = catalog.read(rest) if what == "catalog" else catalog.art(rest)
        if data is None:
            raise Fail(502, "catalog_down")
        self.send_bytes(data, "application/json", "max-age=600")

    def get_house(self, what):
        """The home put together, for a device that only shows it (casa.py)."""
        acc = self.session()
        p = self.query()
        progress, mine = [], []
        if p.get("profile", "").isdigit():
            pid = int(p["profile"])
            self.profile(acc, pid)
            progress = [progress_json(r) for r in q("SELECT * FROM progress WHERE profile_id=? AND deleted=0 ORDER BY updated DESC LIMIT 500", (pid,))]
            mine = [list_json(r) for r in q("SELECT * FROM mylist WHERE profile_id=? AND deleted=0 ORDER BY added DESC", (pid,))]
        kind, ref = p.get("type"), p.get("id") or ""
        if what == "rows":
            got = house.rows(p.get("of") or "home", progress, [casa.card({**i, "name": i["title"]}) for i in mine])
        elif what == "title" and kind in ("movie", "series") and casa.ID.match(ref):
            got = house.title(kind, ref, progress, {i["id"] for i in mine})
        elif what == "search":
            got = {"rows": house.search((p.get("q") or "").strip()[:80])} if (p.get("q") or "").strip() else {"rows": []}
        else:
            got = None
        if got is None:
            raise Fail(404, "not_found")
        self.send_bytes(json.dumps(got, ensure_ascii=False).encode(), "application/json", "no-store")

    def get_subtitle(self, name):
        """One of the subtitles already offered, from here and with a name that says what it is."""
        data = tela.subtitle(name[:-4]) if name.endswith(".srt") else None
        if data is None:
            raise Fail(404, "not_found")
        self.send_bytes(data, "application/x-subrip; charset=utf-8", "max-age=86400")

    def get_qr(self):
        try:
            data = casa.png(casa.qr(self.query().get("text") or ""))
        except ValueError:
            raise Fail(400, "too_long")
        self.send_bytes(data, "image/png", "max-age=3600")

    def get_studio(self, path):
        m = re.fullmatch(r"/api/studios(?:/([a-z0-9-]{1,40})(/logo)?)?", path)
        got = m and page.read(f"estudios/{m[1] or 'lista'}.{'png' if m[2] else 'json'}")
        if not got:
            raise Fail(404, "not_found")
        self.send_bytes(got[0], got[1], "max-age=86400")

    def addon(self, path):
        """The same search as a Stremio addon, for the TV, the PC or any player that takes addons."""
        parts = path.split("/")[2:]
        if not parts or not hmac.compare_digest(parts[0].encode(), addon_key().encode()):
            raise Fail(404, "not_found")
        rest = [urllib.parse.unquote(p) for p in parts[1:]]
        if rest == ["manifest.json"]:
            return self.send_json(200, {
                "id": "lol.juntos.contas", "version": VERSION, "name": "juntos (Umbrel)",
                "description": "Todas as fontes cadastradas no juntos Contas, numa resposta só.",
                "resources": ["stream"], "types": ["movie", "series"], "idPrefixes": ["tt"], "catalogs": []})
        if len(rest) == 3 and rest[0] == "stream" and rest[2].endswith(".json"):
            ids = rest[2][:-5].split(":")
            try:
                want = wanted(rest[1], ids[0], *(ids[1:3]))
            except ValueError:
                raise Fail(400, "bad_id")
            streams, _ = hub_run(want).answer(RUN_SECONDS, 1 << 30)
            streams = sorted(streams, key=lambda s: -(s.get("seeders") or 0))
            return self.send_json(200, {"streams": streams, "cacheMaxAge": 600 if streams else 30})
        raise Fail(404, "not_found")

    # ---------- the phone app's updates ----------
    def get_app(self):
        self.session()
        info = app_info()
        if info is None:
            raise Fail(404, "no_app")
        self.send_json(200, info)

    def put_app(self):
        acc = self.session()
        # Whatever goes wrong, the rest of the upload must not be read as a request.
        self.close_connection = True
        if not acc["admin"]:
            raise Fail(403, "not_admin")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_APK:
            raise Fail(413, "too_large")
        os.makedirs(APP_DIR, exist_ok=True)
        with APP_LOCK:
            tmp = os.path.join(APP_DIR, "novo.apk")
            sha, left = hashlib.sha256(), length
            try:
                with open(tmp, "wb") as f:
                    while left:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            raise Fail(400, "cut_short")
                        f.write(chunk)
                        sha.update(chunk)
                        left -= len(chunk)
                try:
                    info = apk_info(tmp)
                except (ValueError, KeyError, IndexError, struct.error, zipfile.BadZipFile, NotImplementedError):
                    raise Fail(400, "bad_apk")
                if info.get("package") != APP_ID or not info.get("versionCode"):
                    raise Fail(400, "other_app")
                old = app_info()
                if old and old["versionCode"] > info["versionCode"]:
                    raise Fail(409, "older_version")
                info.update(size=length, sha256=sha.hexdigest(), updated=now_ms())
                os.replace(tmp, os.path.join(APP_DIR, "juntos.apk"))
                with open(os.path.join(APP_DIR, "app.json.tmp"), "w", encoding="utf-8") as f:
                    json.dump(info, f)
                os.replace(f.name, os.path.join(APP_DIR, "app.json"))
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        log(f"app do celular: {info['versionName']} ({info['versionCode']})")
        self.send_json(200, info)

    def get_apk(self):
        self.session()
        try:
            f = open(os.path.join(APP_DIR, "juntos.apk"), "rb")
        except OSError:
            raise Fail(404, "no_app")
        with f:
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.cors()
            self.end_headers()
            while chunk := f.read(256 * 1024):
                self.wfile.write(chunk)

    # ---------- TorrServer ----------
    def torrserver(self, method):
        self.session()
        if method not in ("GET", "HEAD"):
            raise Fail(405, "method")
        split = urllib.parse.urlsplit(self.path)
        params = [(k, v) for k, v in urllib.parse.parse_qsl(split.query, keep_blank_values=True) if k != "t"]
        target = split.path[3:]
        if not (target.startswith("/stream") or target in ("/echo",)):
            raise Fail(404, "not_found")
        qs = "&".join(urllib.parse.quote(k) + ("=" + urllib.parse.quote(v, safe="") if v != "" else "")
                      for k, v in params)
        conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=120)
        headers = {}
        for name in ("Range", "If-Range"):
            if self.headers.get(name):
                headers[name] = self.headers[name]
        done = threading.Event()
        try:
            conn.request(method, target + ("?" + qs if qs else ""), headers=headers)
            upstream = [conn.sock]
            threading.Thread(target=self.watch_client, args=(upstream, done), daemon=True).start()
            sock, resp = conn.sock, conn.getresponse()
        except (OSError, http.client.HTTPException):
            done.set()
            conn.close()
            raise Fail(502, "torrserver_down")
        asked = dict(params)
        merged = None
        try:
            if method == "GET" and "stat" in asked and resp.status == 200:
                return self.swarm(asked.get("link"), resp.read(8 << 20))
            if method == "GET" and resp.status >= 500:
                body = resp.read(64 << 10)
                doctor.hear(resp.status, body)
                return self.send_bytes(body, "application/json", "no-store", status=resp.status)
            span = re.match(r"bytes (\d+)-(\d+)/\d+$", resp.getheader("Content-Range") or "")
            if method == "GET" and "play" in asked and resp.status == 206 and span and (asked.get("index") or "").isdigit() and gemeos.ref_of(asked.get("link")):
                at, end = map(int, span.groups())
                merged = gemeos.Merged(twins, TS_HOST, TS_PORT, int(asked["index"]), gemeos.Stream(asked["link"], at, conn, sock, resp), end, log,
                                       ENOUGH * int(resp.getheader("Content-Range").rsplit("/", 1)[1]) / 6600, torrents, seek_twins)
                upstream.append(merged)
            self.relay(method, conn, merged or resp, resp.status)
        finally:
            done.set()
            if merged:
                merged.close()
            conn.close()

    def swarm(self, link, data):
        """What TorrServer says of a torrent, and what it does not: how much is ready ahead of the player, and who else has the file."""
        try:
            got = json.loads(data)
            twins.learn(link, got.get("file_stats"))
            got["ahead"] = torrents.ahead(gemeos.ref_of(link))
            got["twins"] = max((len(twins.of(link, f.get("id"))) for f in got.get("file_stats") or []), default=0)
            got["port"] = port_state().get("state")
        except (ValueError, AttributeError, TypeError):
            return self.send_bytes(data, "application/json", "no-store")
        self.send_json(200, got)

    def watch_client(self, upstream, done):
        """
        Lets go of TorrServer the moment the player does. A read still waiting for
        its piece would otherwise keep that piece first in line, ahead of the one
        the player jumped to, and keep a release nobody chose downloading.
        """
        poll = select.poll()
        poll.register(self.connection, select.POLLRDHUP)
        try:
            while not done.is_set():
                if poll.poll(500):
                    if not done.is_set():
                        upstream[-1].shutdown(socket.SHUT_RDWR)
                    return
        except (OSError, ValueError):
            pass

    def relay(self, method, conn, resp, status=None):
        self.send_response(status or resp.status)
        length = resp.getheader("Content-Length")
        for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            value = resp.getheader(name)
            if value:
                self.send_header(name, value)
        self.cors()
        chunked = length is None and method != "HEAD"
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if method == "HEAD":
            conn.close()
            return
        # A paused player takes nothing for as long as it likes.
        self.connection.settimeout(None)
        # No Nagle: the first bytes of a seek go out at once.
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sent = 0
        checked = time.monotonic()
        try:
            while True:
                # A film is one long answer: a TV closed in the middle of it stops there.
                if time.monotonic() - checked > 10:
                    checked = time.monotonic()
                    self.session()
                # read1, not read: read(n) waits until n bytes arrived, which on a
                # slow swarm held the first frame back for seconds. read1 forwards
                # whatever TorrServer has, as soon as it has it.
                chunk = resp.read1(256 * 1024)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                else:
                    self.wfile.write(chunk)
                sent += len(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (OSError, http.client.HTTPException, Fail):
            self.close_connection = True
        finally:
            # TorrServer stopped short of what it promised: hang up, so the player
            # asks again at once instead of waiting for bytes that never come.
            if length and sent < int(length):
                self.close_connection = True
            conn.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


# TorrServer ships tuned for a tiny box (64 MB cache, 25 peers). The Umbrel
# has room: a bigger read-ahead cache, more peers and the responsive reader
# (bytes go out before a whole piece is verified) are what stop the stalls.
TS_TUNING = {
    "CacheSize": (64 << 20, 256 << 20),
    "ReaderReadAHead": (95, 95),
    "PreloadCache": (50, 40),
    "ConnectionsLimit": (25, 100),
    "ResponsiveMode": (False, True),
    "TorrentDisconnectTimeout": (30, 90),
    # The port docker-compose.yml publishes. With a random one behind the
    # container nobody can call in, and a peer whose own router is closed can
    # only ever be reached that way.
    "PeersListenPort": (0, 51897),
    # People send to those who send. With no limit set TorrServer gives each of
    # them 100 KB more than it got and then nothing, and is the last in every
    # line; with one it gives what it has. In KB a second: 1 Mb/s, for the same
    # line out of the house carries the film to whoever is watching from outside.
    "UploadRateLimit": (0, 128),
}
# What earlier versions set, no better than a default: 1.8.0 gave the others 8 Mb/s.
TS_BEFORE = {"UploadRateLimit": (1024,)}


ENOUGH = float(os.environ.get("CONTAS_ENOUGH", "6"))   # times the speed a film plays at, below which its twins help


def port_state():
    """What porta.py last wrote: whether the router lets the others call in."""
    try:
        with open(os.path.join(DATA, "porta", "estado.json"), encoding="utf-8") as f:
            got = json.load(f)
        return got if time.time() - got["at"] < 7200 else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def tune_torrserver():
    """Raises the settings still at TorrServer's own defaults; a value someone changed by hand stays."""
    for _ in range(60):
        try:
            conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=5)
            conn.request("POST", "/settings", body=json.dumps({"action": "get"}),
                         headers={"Content-Type": "application/json"})
            current = json.loads(conn.getresponse().read() or b"{}")
            conn.close()
            changed = {k: new for k, (default, new) in TS_TUNING.items()
                       if current.get(k, default) in (default, *TS_BEFORE.get(k, ())) and current.get(k) != new}
            if changed:
                current.update(changed)
                conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=5)
                conn.request("POST", "/settings", body=json.dumps({"action": "set", "sets": current}),
                             headers={"Content-Type": "application/json"})
                conn.getresponse().read()
                conn.close()
                log("TorrServer ajustado: " + ", ".join(f"{k}={v}" for k, v in changed.items()))
            return
        except (OSError, ValueError):
            time.sleep(5)


def main():
    invite_code()
    seed_sources()
    threading.Thread(target=tune_torrserver, daemon=True).start()
    threading.Thread(target=outside.settle, daemon=True).start()
    if not page.fixed:
        threading.Thread(target=page.follow, args=(log,), daemon=True).start()
    threading.Thread(target=catalog.tidy, daemon=True).start()
    log(f"juntos Contas {VERSION} na porta {PORT}, TorrServer em {TS_HOST}:{TS_PORT}")
    Server(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
