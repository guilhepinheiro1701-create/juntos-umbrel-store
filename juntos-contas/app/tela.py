"""The juntos screens for TVs and browsers with no app of their own, and what they show.

The page (tela.zip) is published next to the phone app and kept in /data, so a
new version reaches a Samsung without anybody touching it. The catalogue is
asked of the same public addon every device uses, once for the whole house.
"""
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
import zipfile

CHANNEL = "https://raw.githubusercontent.com/guilhepinheiro1701-create/juntos-umbrel-store/app/"
CATALOG = "https://tmdb.elfhosted.com/"
SUBTITLES = "https://opensubtitles-v3.strem.io/subtitles/"
LANGUAGE = urllib.parse.quote('{"language":"pt-BR"}', safe="")
PATH = re.compile(r"^(?:%7B%22language%22%3A%22(?:pt-BR|en-US)%22%7D)/(?:catalog|meta)/(?:movie|series)/[A-Za-z0-9._:%-]{1,80}(?:/[A-Za-z0-9._~%=&+'()!*,-]{1,300})?\.json$")
FILE = re.compile(r"^(?:[a-z]+/)?[A-Za-z0-9_-]+\.[a-z0-9]+$")
TYPES = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "svg": "image/svg+xml",
         "png": "image/png", "jpg": "image/jpeg", "json": "application/json"}
FRESH = {"catalog": 6 * 3600, "meta": 24 * 3600}
MAX_PAGE = 20 << 20
KEEP_FILES = 3000


def get(url, limit, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "juntos-contas", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        data = res.read(limit + 1)
        if len(data) > limit:
            raise ValueError("too large")
        if res.headers.get("Content-Encoding") == "gzip":
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(limit * 8)
        return data


class Catalog:
    """What the addon said, on disk: shown at once however old, and asked again behind the scenes."""

    def __init__(self, folder, own=None):
        """[own] answers instead of the addon when it can: TMDB itself, for a house with a key."""
        self.folder, self.lock, self.asking, self.own = folder, threading.Lock(), {}, own

    def file(self, path):
        return os.path.join(self.folder, hashlib.sha256(path.encode()).hexdigest()[:32] + ".gz")

    def ask(self, path):
        data = self.own(path) if self.own else None
        if data is None:
            data = get(CATALOG + path, 8 << 20)
            json.loads(data)
        os.makedirs(self.folder, exist_ok=True)
        part = f"{self.file(path)}.{threading.get_ident()}"
        with gzip.open(part, "wb", 5) as f:
            f.write(data)
        os.replace(part, self.file(path))
        return data

    def once(self, path):
        """Ten screens asking for the same thing cost one question."""
        with self.lock:
            job = self.asking.get(path)
            mine = job is None
            if mine:
                job = self.asking[path] = {"done": threading.Event(), "data": None}
        if mine:
            try:
                job["data"] = self.ask(path)
            except (OSError, ValueError, EOFError):
                pass
            finally:
                job["done"].set()
                with self.lock:
                    self.asking.pop(path, None)
        else:
            job["done"].wait(15)
        return job["data"]

    def read(self, path):
        if not PATH.match(path):
            return None
        try:
            age = time.time() - os.path.getmtime(self.file(path))
            with gzip.open(self.file(path), "rb") as f:
                data = f.read()
        except (OSError, EOFError):
            return self.once(path)
        if age > FRESH["meta" if "/meta/" in path else "catalog"]:
            threading.Thread(target=self.once, args=(path,), daemon=True).start()
        return data

    def art(self, path):
        data = self.read(path)
        if data is None:
            return None
        metas = [m for m in json.loads(data).get("metas") or [] if isinstance(m, dict)][:4]
        return json.dumps({"art": [{k: m.get(k) or "" for k in ("name", "poster", "background")} for m in metas]}).encode()

    def tidy(self):
        try:
            files = sorted((e.stat().st_mtime, e.path) for e in os.scandir(self.folder))
        except OSError:
            return
        for _, path in files[:-KEEP_FILES]:
            try:
                os.remove(path)
            except OSError:
                pass


class Page:
    """The page itself, from the update channel."""

    def __init__(self, folder, fixed=None):
        self.folder, self.fixed, self.lock = folder, fixed, threading.Lock()

    def root(self):
        if self.fixed:
            return self.fixed
        try:
            with open(os.path.join(self.folder, "atual"), encoding="ascii") as f:
                name = f.read().strip()
        except OSError:
            return None
        path = os.path.join(self.folder, name)
        return path if re.fullmatch(r"[0-9a-f]{16}", name) and os.path.isfile(os.path.join(path, "index.html")) else None

    def update(self):
        """True once there is a page to serve."""
        if self.fixed:
            return True
        with self.lock:
            info = json.loads(get(CHANNEL + "tela.json", 64 << 10))
            sha = str(info["sha256"]).lower()
            name = sha[:16]
            here = self.root()
            if here and here.endswith(name):
                return True
            data = get(CHANNEL + "tela.zip", MAX_PAGE, timeout=60)
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("tela.zip: sha256")
            new = os.path.join(self.folder, name)
            shutil.rmtree(new, ignore_errors=True)
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for item in z.infolist():
                    if not FILE.match(item.filename) or item.file_size > MAX_PAGE:
                        raise ValueError(f"tela.zip: {item.filename}")
                    path = os.path.join(new, item.filename)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as f:
                        f.write(z.read(item))
            with open(os.path.join(self.folder, "atual.novo"), "w", encoding="ascii") as f:
                f.write(name)
            os.replace(os.path.join(self.folder, "atual.novo"), os.path.join(self.folder, "atual"))
            # The one before stays for whoever has it open.
            old = sorted((e.stat().st_mtime, e.path) for e in os.scandir(self.folder) if e.is_dir() and e.name != name)
            for _, path in old[:-1]:
                shutil.rmtree(path, ignore_errors=True)
            return True

    def follow(self, log):
        wait = 30
        while True:
            try:
                self.update()
                wait = 6 * 3600
            except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                log(f"tela: {exc!r}")
                wait = min(wait * 2, 3600)
            time.sleep(wait)

    def read(self, name):
        """A file of the page, its type, and whether its name changes with what is in it."""
        if not FILE.match(name):
            return None
        roots = [self.root()]
        if not roots[0]:
            return None
        if not self.fixed:
            roots += [e.path for e in os.scandir(self.folder) if e.is_dir() and e.path != roots[0]]
        for root in roots:
            try:
                with open(os.path.join(root, name), "rb") as f:
                    return f.read(), TYPES.get(name.rsplit(".", 1)[-1], "application/octet-stream"), name.startswith("assets/")
            except OSError:
                continue
        return None


LANGS = (("pob", "pt-BR", "Português (BR)"), ("por", "pt", "Português"), ("eng", "en", "Inglês"), ("spa", "es", "Espanhol"))
subs_known = {}
subs_from = {}


def sub_name(url):
    name = hashlib.sha256(url.encode()).hexdigest()[:24]
    if len(subs_from) > 5000:
        subs_from.clear()
    subs_from[name] = url
    return name


def subtitle(name):
    """The words of a subtitle offered before, as UTF-8; None for any other name."""
    url = subs_from.get(name)
    if not url:
        return None
    try:
        raw = get(url, 2 << 20)
    except (OSError, ValueError):
        return None
    try:
        return raw.decode("utf-8-sig").encode()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace").encode()


def subtitles(want):
    """Two per language, the ones in Portuguese first."""
    ref = want["id"] if want["type"] == "movie" else f"{want['id']}:{want['season']}:{want['episode']}"
    kept = subs_known.get(ref)
    if kept and time.time() - kept[0] < 12 * 3600:
        return kept[1]
    try:
        found = json.loads(get(f"{SUBTITLES}{want['type']}/{ref}.json", 4 << 20)).get("subtitles") or []
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for code, lang, name in LANGS:
        urls = [s["url"] for s in found if isinstance(s, dict) and s.get("lang") == code and str(s.get("url", "")).startswith("http")][:2]
        out += [{"url": u, "srt": f"/api/subtitle/{sub_name(u)}.srt", "lang": lang, "name": name if i == 0 else f"{name} {i + 1}"} for i, u in enumerate(urls)]
    if len(subs_known) > 1000:
        subs_known.clear()
    if out:
        subs_known[ref] = (time.time(), out)
    return out
