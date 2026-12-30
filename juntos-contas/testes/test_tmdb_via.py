"""The house's own TMDB key, and what is fetched here for simple devices.

TMDB and the other sites are small servers of this file, answering in the
shapes their documentation gives.

    python3 testes/test_tmdb_via.py
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)
KEY = "0123456789abcdef0123456789abcdef"
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 3000
FILM = bytes(range(256)) * 40
asked = []


class Tmdb(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        p = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/film.mp4":
            a, b = 0, len(FILM) - 1
            if self.headers.get("Range"):
                x = self.headers["Range"][6:].split("-")
                a, b = int(x[0]), int(x[1] or b)
            self.send_response(206 if self.headers.get("Range") else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(FILM)}")
            self.send_header("Content-Length", str(b - a + 1))
            self.end_headers()
            return self.wfile.write(FILM[a:b + 1])
        asked.append((u.path, p))
        ok = p.get("api_key") == KEY or self.headers.get("Authorization") == "Bearer " + "v" * 60
        out = self.answer(u.path, p) if ok else None
        data = json.dumps(out if out is not None else {"success": False}).encode()
        self.send_response(401 if not ok else 200 if out is not None else 404)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def answer(self, path, p):
        row = {"id": 603, "title": "Matrix", "poster_path": "/p.jpg", "backdrop_path": "/b.jpg", "genre_ids": [28, 878], "release_date": "1999-03-31", "vote_average": 8.24, "overview": "Neo."}
        show = {"id": 1396, "name": "Breaking Bad", "poster_path": "/s.jpg", "backdrop_path": None, "genre_ids": [18], "first_air_date": "2008-01-20", "vote_average": 8.9, "overview": ""}
        if path == "/configuration":
            return {"images": {}}
        if path in ("/discover/movie", "/search/movie", "/trending/movie/day"):
            return {"results": [] if p.get("query") == "nada" else [row, {"id": 5, "title": "Sem capa", "poster_path": None}]}
        if path in ("/discover/tv", "/search/tv"):
            return {"results": [show]}
        if path == "/movie/603/external_ids":
            return {"imdb_id": "tt0133093"}
        if path == "/tv/1396/external_ids":
            return {"imdb_id": "tt0903747"}
        if path == "/find/tt0903747":
            return {"movie_results": [], "tv_results": [show]}
        if path == "/movie/603":
            return {**row, "genres": [{"id": 28, "name": "Ação"}], "runtime": 136, "imdb_id": "tt0133093", "external_ids": {"imdb_id": "tt0133093"},
                    "credits": {"cast": [{"name": "Keanu Reeves", "character": "Neo", "profile_path": "/k.jpg"}], "crew": [{"name": "Lana Wachowski", "job": "Director"}]},
                    "images": {"logos": [{"file_path": "/en.png", "iso_639_1": "en"}, {"file_path": "/pt.svg", "iso_639_1": "pt"}, {"file_path": "/pt.png", "iso_639_1": "pt"}]},
                    "videos": {"results": [{"site": "YouTube", "type": "Trailer", "key": "enenenenene", "iso_639_1": "en"}, {"site": "YouTube", "type": "Trailer", "key": "ptptptptptp", "iso_639_1": "pt", "name": "Dublado"}]},
                    "release_dates": {"results": [{"iso_3166_1": "BR", "release_dates": [{"certification": ""}, {"certification": "14"}]}]}}
        if path == "/tv/1396":
            seasons = {f"season/{n}": {"episodes": [{"episode_number": 1, "name": f"Piloto {n}", "still_path": "/e.jpg", "air_date": "2008-01-20", "runtime": 58, "overview": "x"}]} for n in range(23)}
            wanted = p.get("append_to_response", "").split(",")
            if "external_ids" in wanted:
                return {**show, "genres": [{"id": 18, "name": "Drama"}], "status": "Ended", "last_air_date": "2013-09-29", "external_ids": {"imdb_id": "tt0903747"},
                        "seasons": [{"season_number": n} for n in range(23)], "translations": {"translations": [{"iso_639_1": "en", "data": {"overview": "A teacher."}}]}}
            assert len(wanted) <= 20
            return {k: v for k, v in seasons.items() if k in wanted}
        return None


site = ThreadingHTTPServer(("127.0.0.1", 0), Tmdb)
threading.Thread(target=site.serve_forever, daemon=True).start()
SITE = f"http://127.0.0.1:{site.server_port}"
os.environ["TMDB_API"] = SITE
import casa  # noqa: E402
import tela  # noqa: E402
import tmdb  # noqa: E402
import via  # noqa: E402


class Own(unittest.TestCase):
    def setUp(self):
        self.key, self.dir = KEY, tempfile.mkdtemp()
        self.t = tmdb.Tmdb(lambda: self.key, self.dir)
        asked.clear()

    def ask(self, path):
        got = self.t.answer(f"{tela.LANGUAGE}/{path}.json")
        return got and json.loads(got)

    def test_lists_and_genres(self):
        m = self.ask("catalog/movie/tmdb.top/genre=" + urllib.parse.quote("Ficção científica", safe="") + "&skip=20")["metas"]
        self.assertEqual([x["id"] for x in m], ["tmdb:603"])
        self.assertEqual((m[0]["imdb_id"], m[0]["genre"], m[0]["imdbRating"], m[0]["poster"]), ("tt0133093", ["Ação", "Ficção científica"], "8.2", "https://image.tmdb.org/t/p/w342/p.jpg"))
        p = next(p for u, p in asked if u == "/discover/movie")
        self.assertEqual((p["with_genres"], p["page"], p["language"]), ("878", "2", "pt-BR"))
        self.assertTrue(self.ask("catalog/movie/tmdb.trending/genre=Day"))

    def test_every_genre_the_screens_ask_for(self):
        for kind, rows in (("movie", casa.MOVIES), ("series", casa.SERIES)):
            for _, g in rows:
                self.assertTrue(self.ask(f"catalog/{kind}/tmdb.top/genre={urllib.parse.quote(casa.PT.get(g, g), safe='')}"), g)

    def test_numbers_are_asked_once(self):
        for _ in range(3):
            self.ask("catalog/movie/tmdb.top")
        self.ask("catalog/movie/tmdb.search/search=matrix")
        self.assertEqual(sum(u == "/movie/603/external_ids" for u, _ in asked), 1)
        self.assertEqual(tmdb.Tmdb(lambda: KEY, self.dir).imdb("movie", 603), "tt0133093")

    def test_film(self):
        m = self.ask("meta/movie/tmdb%3A603")["meta"]
        self.assertEqual((m["runtime"], m["logo"], m["ageRating"], m["imdb_id"]), ("2h16min", "https://image.tmdb.org/t/p/original/pt.png", "14", "tt0133093"))
        self.assertEqual(m["trailerStreams"][0]["ytId"], "ptptptptptp")
        self.assertEqual(casa.minutes(m["runtime"]), 136)
        self.assertIn({"name": "Lana Wachowski", "category": "Directors", "url": "stremio:///search?search=Lana%20Wachowski"}, m["links"])

    def test_show_by_its_imdb_number(self):
        m = self.ask("meta/series/tt0903747")["meta"]
        self.assertEqual((m["id"], m["description"], m["releaseInfo"], len(m["videos"])), ("tmdb:1396", "A teacher.", "2008-2013", 23))
        self.assertEqual(m["videos"][3]["id"], "tt0903747:3:1")
        self.assertEqual(len(casa.episodes(m)), 22)

    def test_left_to_the_addon(self):
        self.assertIsNone(self.ask("catalog/movie/streaming.nfx"))
        self.assertIsNone(self.ask("catalog/movie/tmdb.top/genre=Nada"))
        self.assertEqual(self.ask("catalog/movie/tmdb.search/search=nada"), {"metas": []})
        self.key = "f" * 32
        self.assertIsNone(self.ask("catalog/movie/tmdb.top"))
        self.assertFalse(self.t.works("f" * 32))
        self.assertTrue(self.t.works("v" * 60))
        self.key = ""
        asked.clear()
        self.assertIsNone(self.ask("catalog/movie/tmdb.top"))
        self.assertEqual(asked, [])

    def test_the_catalogue_uses_it(self):
        c = tela.Catalog(self.dir, self.t.answer)
        h = casa.House(c, None)
        self.assertEqual(h.top("movie", "Action")[0]["name"], "Matrix")
        self.assertEqual(h.title("movie", "tmdb:603", [], set())["cast"], ["Keanu Reeves"])


class Pictures(unittest.TestCase):
    def test_hosts(self):
        for u in ("https://image.tmdb.org/t/p/w342/a.jpg", "https://assets.fanart.tv/x.png"):
            self.assertTrue(via.allowed(u))
        for u in ("http://image.tmdb.org/a", "https://image.tmdb.org.evil.com/a", "https://a@image.tmdb.org/a", "https://127.0.0.1/a", "https://image.tmdb.org:8443/a", "file:///etc/passwd", "https://[", ""):
            self.assertFalse(via.allowed(u), u)

    def test_kept_and_asked_once(self):
        p, n = via.Pictures(tempfile.mkdtemp()), []

        def fetch(url):
            n.append(url)
            time.sleep(0.1)
            if "ruim" in url:
                raise OSError
            return JPEG
        p.fetch = fetch
        got = []
        ts = [threading.Thread(target=lambda: got.append(p.get("https://image.tmdb.org/a.jpg"))) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual((len(n), got), (1, [(JPEG, "image/jpeg")] * 8))
        self.assertIsNone(p.get("https://image.tmdb.org/ruim.jpg"))
        self.assertIsNone(p.get("https://image.tmdb.org/ruim.jpg"))
        self.assertEqual(len(n), 3)

    def test_room(self):
        p = via.Pictures(tempfile.mkdtemp())
        p.fetch = lambda url: JPEG
        before = via.KEEP
        via.KEEP = 5 * len(JPEG)
        try:
            for i in range(30):
                p.get(f"https://image.tmdb.org/{i}.jpg")
        finally:
            via.KEEP = before
        self.assertLessEqual(len(os.listdir(p.folder)), 6)

    def test_sealed(self):
        a = dict(urllib.parse.parse_qsl(via.sealed("https://x.y/f?a=1&b=ç", "s").split("?")[1]))
        self.assertEqual(via.unsealed(a["u"], a["s"], "s"), "https://x.y/f?a=1&b=ç")
        self.assertIsNone(via.unsealed(a["u"], a["s"], "outro"))
        self.assertIsNone(via.unsealed(a["u"] + "x", a["s"], "s"))
        self.assertIsNone(via.unsealed(a["u"], "ç", "s"))

    def test_channel_names(self):
        for bad in ("latest.json", "../x", "juntos-switch-1.8.0.nro/..", ""):
            self.assertIsNone(via.channel(bad))


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        cls.dir = tempfile.mkdtemp()
        env = {**os.environ, "CONTAS_PORT": str(cls.port), "CONTAS_DATA": cls.dir, "TS_HOST": "127.0.0.1", "TS_PORT": "1", "TMDB_API": SITE}
        cls.p = subprocess.Popen([sys.executable, "-B", os.path.join(APP, "contas.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 1).close()
                break
            except OSError:
                time.sleep(0.05)
        cls.token = cls.call("POST", "/api/auth/register", {"email": "a@b.co", "name": "Ana", "password": "segredo1"})[1]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        cls.p.wait()

    @classmethod
    def raw(cls, method, path, body=None, token=None, **head):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=20)
        if token:
            head["Authorization"] = "Bearer " + token
        c.request(method, path, json.dumps(body) if body is not None else None, head)
        r = c.getresponse()
        return r.status, r.read(), r.headers

    @classmethod
    def call(cls, *a, **k):
        code, data, _ = cls.raw(*a, **k)
        return code, json.loads(data)

    def test_key_for_the_house(self):
        self.assertEqual(self.call("PUT", "/api/tmdb", {"key": "f" * 32}, self.token), (400, {"error": "bad_key"}))
        self.assertEqual(self.call("PUT", "/api/tmdb", {"key": KEY})[0], 401)
        self.assertEqual(self.call("PUT", "/api/tmdb", {"key": KEY}, self.token), (200, {"ok": True, "house": True, "reached": True}))
        self.assertEqual(self.call("GET", "/api/me", token=self.token)[1]["tmdb"], KEY)
        # Every device's way of searching: the ready-made one, and the page's own.
        rows = self.call("GET", "/api/casa/search?q=matrix", token=self.token)[1]["rows"]
        self.assertEqual([r["items"][0]["name"] for r in rows], ["Matrix", "Breaking Bad"])
        self.assertEqual(self.call("GET", f"/api/catalog/{tela.LANGUAGE}/catalog/movie/tmdb.top.json", token=self.token)[1]["metas"][0]["id"], "tmdb:603")

    def test_pictures_need_a_session_and_a_known_place(self):
        u = urllib.parse.quote("https://image.tmdb.org/t/p/w342/a.jpg", safe="")
        self.assertEqual(self.call("GET", "/api/pic?u=" + u)[0], 401)
        self.assertEqual(self.call("GET", "/api/pic?u=http%3A%2F%2F127.0.0.1%2Fx", token=self.token), (400, {"error": "bad_picture"}))

    def test_says_why_there_is_nothing(self):
        code = ("import contas as c; r = c.Run.__new__(c.Run); import threading; r.cond = threading.Condition();"
                "a, b = {'kind': 'archive'}, {'kind': 'stremio'}\n"
                "for r.asked, r.streams, r.failed in ([a], {}, ['Internet Archive']), ([a, b], {}, []), ([a, b], {}, ['Casa']), ([a], {1: 1}, []): print(r.report()['why'])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=APP, env={**os.environ, "CONTAS_DATA": tempfile.mkdtemp(), "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual([w.split(" ")[:3] for w in out.stdout.splitlines()], [["O", "Umbrel", "ainda"], ["Nenhuma", "fonte", "do"], ["Sem", "resposta", "no"], ["O", "Umbrel", "achou"]], out.stderr)

    def test_a_link_through_here(self):
        self.raw("GET", "/api/health")
        import sqlite3
        self.assertEqual(self.call("GET", "/api/via?u=eA&s=00", token=self.token)[0], 403)
        db = sqlite3.connect(next(os.path.join(self.dir, f) for f in os.listdir(self.dir) if f.endswith(".db")))
        secret = db.execute("SELECT value FROM settings WHERE key='via_secret'").fetchone()[0]
        at = via.sealed(SITE + "/film.mp4", secret)
        self.assertEqual(self.raw("GET", at)[0], 401)
        code, data, head = self.raw("GET", at, token=self.token)
        self.assertEqual((code, data), (200, FILM))
        code, data, head = self.raw("GET", at, token=self.token, Range="bytes=100-299")
        self.assertEqual((code, data, head["Content-Range"]), (206, FILM[100:300], f"bytes 100-299/{len(FILM)}"))
        self.assertEqual(self.raw("GET", via.sealed(SITE + "/nada", secret), token=self.token)[0], 401)


if __name__ == "__main__":
    unittest.main()
