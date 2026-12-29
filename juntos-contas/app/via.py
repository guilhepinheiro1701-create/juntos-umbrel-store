"""What a simple device cannot fetch by itself, fetched here.

A Nintendo Switch talks to this server without trouble, and to the rest of the
internet only when its clock is right and its little network memory is free. So
its covers, a source that is a plain link, and its own updates come through
here. Only what this server itself offered is fetched: no address is taken on
trust.
"""
import base64
import hashlib
import hmac
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import tela

HOSTS = {"image.tmdb.org", "images.metahub.space", "live.metahub.space", "episodes.metahub.space", "assets.fanart.tv", "m.media-amazon.com"}
MAX_PICTURE = 6 << 20
KEEP = 400 << 20
CHANNEL_FILE = re.compile(r"^(?:switch\.json|juntos-switch-\d+\.\d+\.\d+\.nro)$")


def kind_of(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


class SameHosts(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise OSError("redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def allowed(url):
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme == "https" and u.hostname in HOSTS and u.port in (None, 443) and not u.username
    except ValueError:
        return False


class Pictures:
    """Covers from the few places the catalogue uses, kept on disk for the whole house."""

    def __init__(self, folder):
        self.folder, self.lock, self.asking, self.written = folder, threading.Lock(), {}, 0
        self.opener = urllib.request.build_opener(SameHosts)

    def fetch(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "juntos-contas", "Accept": "image/jpeg,image/png"})
        with self.opener.open(req, timeout=12) as res:
            data = res.read(MAX_PICTURE + 1)
        if len(data) > MAX_PICTURE or not kind_of(data):
            raise ValueError("not a picture")
        return data

    def get(self, url):
        """(bytes, type), or None when it could not be had."""
        path = os.path.join(self.folder, hashlib.sha256(url.encode()).hexdigest()[:32])
        while True:
            try:
                with open(path, "rb") as f:
                    data = f.read()
                os.utime(path)
                return data, kind_of(data)
            except OSError:
                pass
            with self.lock:
                busy = self.asking.get(path)
                if not busy:
                    mine = self.asking[path] = threading.Event()
            if not busy:
                break
            if not busy.wait(15) or not os.path.exists(path):
                return None
        try:
            data = self.fetch(url)
            os.makedirs(self.folder, exist_ok=True)
            with open(path + ".novo", "wb") as f:
                f.write(data)
            os.replace(path + ".novo", path)
            self.count(len(data))
            return data, kind_of(data)
        except (OSError, ValueError):
            return None
        finally:
            with self.lock:
                self.asking.pop(path, None)
            mine.set()

    def count(self, n):
        with self.lock:
            self.written += n
            if self.written < KEEP // 10:
                return
            self.written = 0
        files = sorted(((e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(self.folder)), reverse=True)
        room = KEEP
        for _, size, path in files:
            room -= size
            if room < 0:
                try:
                    os.remove(path)
                except OSError:
                    pass


def sealed(url, secret):
    """An address only this server can have written, for a link one of the sources gave."""
    u = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
    return f"/api/via?u={u}&s={hmac.new(secret.encode(), u.encode(), hashlib.sha256).hexdigest()[:32]}"


def unsealed(u, s, secret):
    if not hmac.compare_digest(hmac.new(secret.encode(), u.encode(), hashlib.sha256).hexdigest()[:32].encode(), s.encode()):
        return None
    try:
        return base64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode()
    except ValueError:
        return None


def link(url, asked):
    """The answer of a link, whatever its status, for the part of it asked for."""
    req = urllib.request.Request(url, headers={"User-Agent": "juntos", **({"Range": asked} if asked else {})})
    try:
        return urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as exc:
        return exc


def channel(name):
    return link(f"{tela.CHANNEL}{name}?{int(time.time() // 300)}", None) if CHANNEL_FILE.match(name) else None
