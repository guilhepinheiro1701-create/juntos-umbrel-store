#!/usr/bin/env python3
"""juntos Contas: accounts, profiles and watch sync for juntos on the Umbrel.

One account per person, several profiles per account (like Netflix), and per
profile the position of everything watched, the "Minha lista" and what was
finished. The phone app, the TV and the PC all talk to this same API, so a
film paused on the TV continues on the phone where it stopped.

It also fronts TorrServer (the "ts" service in the same app): the phone asks
/ts/stream?... with its session token and the bytes come from the Umbrel, so
TorrServer itself is never exposed. Offline downloads on the phone read the
same URL.

Standard library only, on the official Python image: nothing is built on the
device.
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("CONTAS_PORT", "8097"))
DATA = os.environ.get("CONTAS_DATA", "/data")
TS_HOST = os.environ.get("TS_HOST", "127.0.0.1")
TS_PORT = int(os.environ.get("TS_PORT", "8090"))
HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "1.0.2"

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
    CREATE TABLE IF NOT EXISTS pairs (
        code TEXT PRIMARY KEY, device TEXT NOT NULL, created INTEGER NOT NULL,
        token TEXT, account_id INTEGER);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """
)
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
    q("INSERT INTO sessions VALUES(?,?,?,?,?,?)", (token_hash(token), account_id, device[:60], kind, t, t))
    return token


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


def number(body, key, required=True):
    value = body.get(key)
    if value is None:
        if required:
            raise Fail(400, f"missing_{key}")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > 1e7:
        raise Fail(400, f"bad_{key}")
    return value


class Handler(BaseHTTPRequestHandler):
    server_version = "juntos-contas/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------- plumbing ----------
    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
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
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise Fail(413, "too_large")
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
        row = q("SELECT s.token_hash, s.device, a.* FROM sessions s JOIN accounts a ON a.id=s.account_id "
                "WHERE s.token_hash=?", (token_hash(token),), one=True)
        if row is None:
            raise Fail(401, "no_session")
        t = now_ms()
        q("UPDATE sessions SET seen=? WHERE token_hash=?", (t, row["token_hash"]))
        return row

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
        try:
            if path.startswith("/ts/"):
                return self.torrserver(method)
            if method in ("GET", "HEAD") and path in ("/", "/index.html"):
                return self.static("page.html", "text/html; charset=utf-8")
            if method == "GET" and path == "/icon.svg":
                return self.static("icon.svg", "image/svg+xml")
            if method == "GET" and path == "/sdk.js":
                return self.static("sdk.js", "text/javascript; charset=utf-8")
            if not path.startswith("/api/"):
                raise Fail(404, "not_found")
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
            ("POST", "auth/register"): self.register,
            ("POST", "auth/login"): self.login,
            ("POST", "auth/logout"): self.logout,
            ("GET", "me"): self.me,
            ("GET", "sessions"): self.sessions,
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
            ("POST", "pair/start"): self.pair_start,
            ("GET", "pair/poll"): self.pair_poll,
            ("POST", "pair/approve"): self.pair_approve,
            ("POST", "admin/invite"): self.rotate_invite,
        }
        handler = routes.get(key)
        if handler is None:
            return None
        handler(*ids)
        return True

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
        if not first:
            code = (text(b, "invite", 40, required=False) or "").upper().replace("-", "")
            if not hmac.compare_digest(code, invite_code()):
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
        acc = q("SELECT * FROM accounts WHERE email=?", (email,), one=True)
        if acc is None or not hmac.compare_digest(hash_password(password, acc["salt"]), acc["hash"]):
            time.sleep(0.6)
            raise Fail(401, "bad_login")
        token = new_session(acc["id"], device, text(b, "kind", 12, required=False) or "phone")
        self.send_json(200, {"token": token, **self.me_payload(acc)})

    def logout(self):
        token = self.token()
        q("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
        self.send_json(200, {"ok": True})

    def me_payload(self, acc):
        profiles = [profile_json(p) for p in q("SELECT * FROM profiles WHERE account_id=? ORDER BY id", (acc["id"],))]
        out = {"account": account_json(acc), "profiles": profiles}
        if acc["admin"]:
            out["invite"] = invite_code()
        return out

    def me(self):
        acc = self.session()
        self.send_json(200, self.me_payload(acc))

    def sessions(self):
        acc = self.session()
        rows = q("SELECT device, kind, created, seen FROM sessions WHERE account_id=? ORDER BY seen DESC", (acc["id"],))
        self.send_json(200, {"sessions": [dict(r) for r in rows]})

    def rotate_invite(self):
        acc = self.session()
        if not acc["admin"]:
            raise Fail(403, "not_admin")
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
        acc = self.session()
        self.profile(acc, pid)
        if q("SELECT COUNT(*) AS n FROM profiles WHERE account_id=?", (acc["id"],), one=True)["n"] <= 1:
            raise Fail(409, "last_profile")
        q("DELETE FROM profiles WHERE id=?", (pid,))
        q("DELETE FROM progress WHERE profile_id=?", (pid,))
        q("DELETE FROM mylist WHERE profile_id=?", (pid,))
        q("DELETE FROM photos WHERE profile_id=?", (pid,))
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
        updated = int(number(b, "updated", required=False) or now_ms())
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

    # TV login, like "enter this code on your phone": the TV shows a code, the
    # phone (already signed in) approves it, the TV's next poll gets a token.
    def pair_start(self):
        b = self.body()
        q("DELETE FROM pairs WHERE created<?", (now_ms() - PAIR_SECONDS * 1000,))
        code = "".join(secrets.choice("BCDFGHJKLMNPQRSTVWXZ") for _ in range(6))
        q("INSERT INTO pairs(code,device,created) VALUES(?,?,?)",
          (code, text(b, "device", 60, required=False) or "TV", now_ms()))
        self.send_json(201, {"code": code, "expiresIn": PAIR_SECONDS})

    def pair_poll(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        code = (query.get("code") or [""])[0].upper()
        row = q("SELECT * FROM pairs WHERE code=?", (code,), one=True)
        if row is None or now_ms() - row["created"] > PAIR_SECONDS * 1000:
            raise Fail(404, "expired")
        if not row["token"]:
            self.send_json(200, {"status": "waiting"})
            return
        q("DELETE FROM pairs WHERE code=?", (code,))
        acc = q("SELECT * FROM accounts WHERE id=?", (row["account_id"],), one=True)
        self.send_json(200, {"status": "ok", "token": row["token"], **self.me_payload(acc)})

    def pair_approve(self):
        acc = self.session()
        b = self.body()
        code = text(b, "code", 12).upper().replace(" ", "").replace("-", "")
        row = q("SELECT * FROM pairs WHERE code=?", (code,), one=True)
        if row is None or now_ms() - row["created"] > PAIR_SECONDS * 1000 or row["token"]:
            raise Fail(404, "bad_code")
        token = new_session(acc["id"], row["device"], "tv")
        q("UPDATE pairs SET token=?, account_id=? WHERE code=?", (token, acc["id"], code))
        self.send_json(200, {"ok": True, "device": row["device"]})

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
        try:
            conn.request(method, target + ("?" + qs if qs else ""), headers=headers)
            resp = conn.getresponse()
        except OSError:
            raise Fail(502, "torrserver_down")
        self.send_response(resp.status)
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
        # No Nagle: the first bytes of a seek go out at once.
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            while True:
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
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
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
}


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
                       if current.get(k, default) == default and current.get(k) != new}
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
    threading.Thread(target=tune_torrserver, daemon=True).start()
    log(f"juntos Contas {VERSION} na porta {PORT}, TorrServer em {TS_HOST}:{TS_PORT}")
    Server(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
