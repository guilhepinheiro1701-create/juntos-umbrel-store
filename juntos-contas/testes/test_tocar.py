"""Choosing what a simple device plays: /api/play against a make-believe TorrServer and addon.

    python3 testes/test_tocar.py
"""
import http.client
import http.server
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
import tocar  # noqa: E402

PORT, TS, ADDON = 18397, 18398, 18399
MKV = b"\x1aE\xdf\xa3" + b"\0" * 100_000
GB = 10**9


def h(n):
    return format(n, "040x")


DEAD, FAKE, SLOW, GOOD, DUB, DTS, DUBSLOW = (h(n) for n in range(1, 8))
SIZE = 2 * GB  # 6600 s: plays at about 300 KB/s
SPEED = {SLOW: 100_000, GOOD: 20_000_000, DUB: 20_000_000, DTS: 20_000_000, DUBSLOW: 60_000}


class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TorrServer(Quiet):
    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        p = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        ref = re.search(r"btih:(\w{40})", p["link"]).group(1)
        if ref == DEAD:
            return self.reply(b"{}")
        if "stat" in p:
            return self.reply(json.dumps({"file_stats": [
                {"id": 1, "path": "Filme/leia-me.txt", "length": 10}, {"id": 2, "path": f"Filme/{ref[-1]}.mkv", "length": SIZE}]}).encode())
        a, b = map(int, re.match(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
        self.send_response(206)
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        left, speed = b - a + 1, SPEED.get(ref, 10**7)
        first = b"<html>nada</html>" * 100 if ref == FAKE else MKV if a == 0 else b""
        try:
            while left > 0:
                n = min(left, max(speed // 20, 1000))
                self.wfile.write((first + b"\0" * n)[:n])
                first = first[n:]
                left -= n
                time.sleep(n / speed)
        except OSError:
            pass


TITLES = {
    "tt0000001": [(DEAD, "Filme 1080p", 900), (FAKE, "Filme 1080p WEB", 800), (SLOW, "Filme 1080p BluRay", 700), (GOOD, "Filme 720p", 40)],
    "tt0000002": [(GOOD, "Filme 1080p", 900), (DUB, "Filme 1080p Dublado", 20)],
    "tt0000003": [(DTS, "Filme 1080p DTS-HD MA", 900), (GOOD, "Filme 720p AAC", 30)],
    "tt0000004": [(DEAD, "Filme 1080p", 900)],
    "tt0000005": [],
    "tt0000006": [(DUB, "Filme 1080p Dublado", 20), (GOOD, "Filme 720p", 40)],
}
ASKED = []


class Addon(Quiet):
    def do_GET(self):
        ref = re.search(r"tt\d+", self.path)
        if self.path.endswith("/manifest.json"):
            return self.reply(json.dumps({"name": "Repetido", "resources": ["stream"]}).encode())
        ASKED.append(self.path)
        if "/torto/" in self.path and "tt0000006" in self.path:   # an addon that answers oddly
            return self.reply(json.dumps({"streams": [None, 7, {"infoHash": GOOD, "title": ["x"], "behaviorHints": [1], "fileIdx": "0", "sources": None},
                                                      {"infoHash": DUB, "title": "Filme 1080p\n👤 9", "fileIdx": 1}]}).encode())
        rows = TITLES.get(ref.group(), []) if ref else []
        self.reply(json.dumps({"streams": [{"name": "x", "title": f"{t}\n👤 {n} 💾 2 GB", "infoHash": k} for k, t, n in rows]}).encode())


def call(method, path, body=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=40)
    conn.request(method, "/api" + path, json.dumps(body) if body is not None else None, {"Authorization": "Bearer " + token} if token else {})
    res = conn.getresponse()
    data = json.loads(res.read() or b"{}")
    conn.close()
    return res.status, data


class Play(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        for port, kind in ((TS, TorrServer), (ADDON, Addon)):
            s = http.server.ThreadingHTTPServer(("127.0.0.1", port), kind)
            s.daemon_threads = True
            threading.Thread(target=s.serve_forever, daemon=True).start()
        cls.server = subprocess.Popen([sys.executable, os.path.join(APP, "contas.py")], env={
            **os.environ, "CONTAS_PORT": str(PORT), "CONTAS_DATA": cls.dir.name, "TS_HOST": "127.0.0.1", "TS_PORT": str(TS), "NO_PROXY": "*", "no_proxy": "*"})
        for _ in range(50):
            try:
                call("GET", "/health")
                break
            except OSError:
                time.sleep(0.1)
        cls.token = call("POST", "/auth/register", {"name": "Ana", "email": "ana@casa.lol", "password": "segredo123"})[1]["token"]
        db = sqlite3.connect(os.path.join(cls.dir.name, "contas.db"))
        cols = [r[1] for r in db.execute("PRAGMA table_info(sources)")]
        db.execute("DELETE FROM sources")
        row = {"kind": "stremio", "name": "x", "url": f"http://127.0.0.1:{ADDON}", "enabled": 1}
        row = {k: v for k, v in row.items() if k in cols}
        for r in db.execute("PRAGMA table_info(sources)"):
            if r[3] and r[4] is None and not r[5]:
                row.setdefault(r[1], 0 if "INT" in r[2].upper() else "")
        db.execute(f"INSERT INTO sources ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        db.commit()
        db.close()

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait()
        cls.dir.cleanup()

    def play(self, ref, **more):
        seen, stages, t0 = "", [], time.monotonic()
        while time.monotonic() - t0 < 40:
            q = urllib.parse.urlencode({"type": "movie", "id": ref, "wait": 15, "seen": seen, **more})
            status, r = call("GET", "/play?" + q, token=self.token)
            self.assertEqual(status, 200, r)
            seen = r["stage"]
            stages.append(seen)
            if seen in ("ready", "none"):
                r["seconds"] = time.monotonic() - t0
                r["stages"] = stages
                return r
        self.fail("no answer")

    def test_dead_fake_and_slow_ones_lose(self):
        r = self.play("tt0000001")
        self.assertEqual((r["key"], r["name"], r["format"]), (GOOD, "f.mkv" if GOOD[-1] == "f" else GOOD[-1] + ".mkv", "mkv"))
        self.assertIn("index=2", r["url"])
        self.assertLess(r["seconds"], 8)

    def test_dubbed_when_asked(self):
        self.assertEqual(self.play("tt0000002", dubbed=1)["key"], DUB)
        self.assertEqual(self.play("tt0000002", dubbed=0)["key"], GOOD)

    def test_what_the_tv_cannot_hear(self):
        self.assertEqual(self.play("tt0000003", device="samsung")["key"], GOOD)
        self.assertEqual(self.play("tt0000003")["key"], DTS)

    def test_what_failed_is_not_offered_again(self):
        self.assertEqual(self.play("tt0000002", avoid=GOOD)["key"], DUB)

    def test_a_person_chooses(self):
        for ref in ("tt0000002", "tt0000001"):
            q = {"type": "movie", "id": ref, "wait": 10}
            while True:
                status, r = call("GET", "/options?" + urllib.parse.urlencode(q), token=self.token)
                self.assertEqual(status, 200, r)
                if r["done"]:
                    break
                q["after"] = r["seen"]
            if ref == "tt0000002":
                dub = next(o for o in r["options"] if o["dubbed"])
                self.assertEqual((dub["languages"], "url" in dub, len(dub["pick"])), (["pt"], False, 16))
                self.assertEqual(self.play(ref, pick=dub["pick"], dubbed=0)["key"], DUB)
        # Chosen, and it sends nothing: said so, instead of another one in its place.
        bad = tocar.pick_of({"hash": DEAD, "url": None, "index": None})
        r = self.play("tt0000001", pick=bad)
        self.assertEqual((r["stage"], r["sources"]["why"]), ("none", "Essa fonte não mandou vídeo agora. Escolha outra."))
        self.assertEqual(call("GET", "/options?type=movie&id=tt0000001")[0], 401)

    def test_nothing(self):
        self.assertEqual(self.play("tt0000005")["stage"], "none")
        self.assertEqual({k: v for k, v in self.play("tt0000005")["sources"].items() if k != "why"}, {"own": 1, "found": 0, "failed": []})
        self.assertEqual(self.play("tt0000004")["stage"], "none")

    def test_the_same_addon_twice(self):
        base, here = f"http://127.0.0.1:{ADDON}", f"http://127.0.0.1:{PORT}"
        for again in (f"{base}/manifest.json", f"HTTP://127.0.0.1:{ADDON}/configure", f" {base}/ "):
            self.assertEqual(call("POST", "/sources", {"kind": "stremio", "url": again}, self.token), (409, {"error": "source_exists"}))
        own = call("GET", "/sources", token=self.token)[1]["addon"]
        self.assertEqual(call("POST", "/sources", {"kind": "stremio", "url": here + own}, self.token), (409, {"error": "own_addon"}))
        # Two taps at once, and one of them wins.
        got = []
        taps = [threading.Thread(target=lambda: got.append(call("POST", "/sources", {"kind": "stremio", "url": base + "/torto"}, self.token)[0])) for _ in range(4)]
        [t.start() for t in taps]
        [t.join() for t in taps]
        self.assertEqual(sorted(got), [201, 409, 409, 409])
        # What an older version let in: the same one again, and this server itself.
        db = sqlite3.connect(os.path.join(self.dir.name, "contas.db"), timeout=10)
        cols = "name,kind,url,apikey,enabled,indexers,added"
        for url in (base + "/", here + own.removesuffix("/manifest.json")):
            db.execute(f"INSERT INTO sources({cols}) VALUES('velho','stremio',?,NULL,1,1,0)", (url,))
        db.commit()
        ASKED.clear()
        try:
            t0, q = time.monotonic(), {"type": "movie", "id": "tt0000006", "wait": 10}
            while True:
                r = call("GET", "/options?" + urllib.parse.urlencode(q), token=self.token)[1]
                if r["done"]:
                    break
                q["after"] = r["seen"]
            self.assertLess(time.monotonic() - t0, 5)
            self.assertEqual(sorted(p for p in ASKED if "tt0000006" in p), ["/stream/movie/tt0000006.json", "/torto/stream/movie/tt0000006.json"])
            self.assertEqual(len(r["options"]), 2, r)
            self.assertEqual([o["dubbed"] for o in r["options"] if o["quality"] == "1080p"], [True])
        finally:
            db.execute("DELETE FROM sources WHERE name='velho' OR url LIKE '%/torto'")
            db.commit()
            db.close()

    def test_only_signed_in(self):
        self.assertEqual(call("GET", "/play?type=movie&id=tt0000001")[0], 401)
        self.assertEqual(call("GET", "/play?type=movie&id=x", token=self.token)[0], 400)

    def test_the_address_plays(self):
        r = self.play("tt0000002")
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        conn.request("GET", r["url"] + "&t=" + self.token, headers={"Range": "bytes=0-99999"})
        res = conn.getresponse()
        self.assertEqual((res.status, res.read(4)), (206, MKV[:4]))
        conn.close()


class Choosing(unittest.TestCase):
    def test_episode_in_a_pack(self):
        files = [{"id": i, "path": f"S/Serie.S02E{i:02d}.1080p.mkv", "length": GB + i} for i in range(1, 13)]
        self.assertEqual(tocar.choose(files, "", None, 2, 1)["id"], 1)
        self.assertEqual(tocar.choose(files, "", None, 2, 11)["id"], 11)

    def test_what_an_addon_says_in_words(self):
        o = tocar.read({"infoHash": GOOD, "title": "Filme 1080p\n👤 940 💾 2.5 GB"})
        self.assertEqual((o["seeders"], o["size"]), (940, int(2.5 * 1024**3)))
        o = tocar.read({"infoHash": GOOD, "title": "Filme 1080p", "description": "👤 3 💾 700 MB"})
        self.assertEqual((o["seeders"], o["size"]), (3, 700 << 20))
        self.assertEqual((tocar.read({"title": "Filme"})["seeders"], tocar.read({"title": "Filme"})["size"]), (None, None))

    def test_who_may_be_the_same_file(self):
        rows = [(h(1), "2.5 GB", 5), (h(2), "2.5 GB", 9), (h(3), "2.51 GB", 90), (h(4), "4 GB", 900), (h(5), "2.5 GB", 0)]
        rows = [{"infoHash": k, "title": f"x\n👤 {n} 💾 {s}"} for k, s, n in rows]
        self.assertEqual([o["hash"] for o in tocar.alike(rows, h(1), int(2.5 * 1024**3) + 12345)], [h(3), h(2)])

    def test_languages(self):
        said = lambda title: tocar.languages(title, tocar.read({"title": title})["dubbed"])
        self.assertEqual(said("The Italian Job 2003 1080p BluRay x264"), [])
        self.assertEqual(said("The.French.Dispatch.2021.DUAL.1080p"), ["pt"])
        self.assertEqual(said("Filme.2024.1080p.ITA.ENG.mkv\n👤 9"), ["en", "it"])
        self.assertEqual(said("Filme 2024 1080p\n👤 9\n🇬🇧 / 🇧🇷 / 🇪🇸"), ["pt", "en", "es"])
        self.assertEqual(said("Filme.2024.1080p.Eng.Subs"), [])

    def test_reading_names(self):
        o = tocar.read({"infoHash": GOOD, "title": "Filme.2024.2160p.DUAL.mkv\n👤 9", "seeders": 9})
        self.assertEqual((o["quality"], o["dubbed"], o["junk"]), ("4K", True, False))
        self.assertTrue(tocar.read({"infoHash": GOOD, "title": "Filme 2024 HDCAM"})["junk"])



class Light(unittest.TestCase):
    """What is downloaded to keep: a release already small first, without falling for one too small."""
    def test_order(self):
        def o(text, gb, index=0):
            return tocar.read({"title": text + " Dublado", "infoHash": "a" * 40, "fileIdx": index, "seeders": 50, "size": gb * GB})
        heavy, fair, tiny = o("Filme 1080p x264", 14), o("Filme 1080p x265", 2.2), o("Filme 1080p x264", 0.5)
        rank = lambda light: sorted((heavy, fair, tiny), key=lambda x: -tocar.score(x, True, 3, "switch", True) - tocar.lightness(x, light, True))
        self.assertIs(rank(1)[0], fair)
        self.assertIs(rank(2)[0], fair)
        self.assertIs(rank(1)[1], heavy if tocar.lightness(heavy, 1, True) > tocar.lightness(tiny, 1, True) else tiny)
        self.assertEqual(tocar.lightness(heavy, 0, True), 0)
        self.assertEqual(tocar.lightness(o("Série completa 1080p", 40, None), 1, False), 0)
        english = tocar.read({"title": "Filme 1080p x265", "infoHash": "b" * 40, "fileIdx": 0, "seeders": 50, "size": 2 * GB})
        both = lambda x: tocar.score(x, True, 3, "switch", True) + tocar.lightness(x, 1, True)
        self.assertGreater(both(heavy), both(english))  # small never beats dubbed


if __name__ == "__main__":
    unittest.main()
