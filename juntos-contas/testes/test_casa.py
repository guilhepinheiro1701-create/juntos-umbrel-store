"""The home put together for a Roku or a Switch: rows, titles, search, and the QR picture.

    python3 testes/test_casa.py
"""
import json
import os
import re
import struct
import sys
import unittest
import urllib.parse
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import casa  # noqa: E402
import tela  # noqa: E402

P = "https://image.tmdb.org/t/p/original/"


def film(n, kind="movie", **more):
    return {"id": f"tmdb:{kind[0]}{n}", "type": kind, "name": f"{kind} {n}", "poster": P + f"p{n}.jpg", "background": P + f"b{n}.jpg", "genres": ["Sci-Fi & Fantasy", "Drama"], "runtime": "2h29min", "releaseInfo": "2026", **more}


class Catalog:
    def __init__(self):
        self.pages = {}

    def put(self, path, data):
        self.pages[f"{tela.LANGUAGE}/{path}.json"] = json.dumps(data).encode()

    def read(self, path):
        return self.pages.get(path)


class Page:
    def read(self, path):
        return {"estudios/lista.json": (b'[{"id":"a24","name":"A24","logo":"x"}]',), "estudios/a24.json": (json.dumps({"metas": [film(9)]}).encode(),)}.get(path)


def seen(ref, position=0, duration=6000, watched=False, season=0, episode=0, kind="movie"):
    return {"type": kind, "id": ref, "title": ref, "poster": P + "p.jpg", "background": P + "b.jpg", "season": season, "episode": episode, "position": position, "duration": duration, "watched": watched}


class Rows(unittest.TestCase):
    def setUp(self):
        self.c = Catalog()
        self.h = casa.House(self.c, Page())
        self.c.put("catalog/movie/tmdb.top", {"metas": [film(i) for i in range(12)]})
        self.c.put("catalog/series/tmdb.top", {"metas": [film(i, "series") for i in range(12)]})
        self.c.put("catalog/movie/tmdb.top/genre=" + urllib.parse.quote("Ação", safe=""), {"metas": [film(3), {"id": "x", "name": "no poster"}]})
        self.c.put("meta/movie/" + urllib.parse.quote("tmdb:m0"), {"meta": film(0, logo="logo.png")})
        self.c.put("meta/series/tt1", {"meta": {**film(1, "series"), "id": "tmdb:s1", "imdb_id": "tt1", "videos": [
            {"season": 0, "episode": 1, "released": "2020-01-01"}, {"season": 1, "episode": 2, "name": "Two", "released": "2020-01-08"}, {"season": 1, "episode": 1, "name": "One", "released": "2020-01-01"},
            {"season": 2, "episode": 1, "name": "Later", "released": "2021-01-01"}, {"season": 2, "episode": 2, "released": "2999-01-01"}]}})
        self.c.pages[f"{tela.LANGUAGE}/meta/series/{urllib.parse.quote('tmdb:s1')}.json"] = self.c.pages[f"{tela.LANGUAGE}/meta/series/tt1.json"]

    def test_home(self):
        got = self.h.rows("home", [seen("tt9", 3000)], [])
        self.assertEqual([r["title"] for r in got["rows"]], ["Continuar assistindo", "Top 10 filmes hoje", "Top 10 séries hoje", "Categorias", "Produtoras e canais", "Ação e adrenalina"])
        self.assertEqual(len(got["rows"][1]["items"]), 10)
        self.assertEqual([t["type"] for t in got["top"]], ["movie", "series"] * 3)
        self.assertEqual((got["top"][0]["logo"], got["top"][1]["logo"]), ("logo.png", ""))
        self.assertEqual(got["rows"][0]["items"][0]["label"], "faltam 50 min")
        c = got["rows"][1]["items"][0]
        self.assertEqual((c["poster"], c["minutes"], c["genres"]), ("https://image.tmdb.org/t/p/w342/p0.jpg", 149, ["Ficção e fantasia", "Drama"]))
        self.assertEqual(got["rows"][3]["items"][0]["image"], "https://image.tmdb.org/t/p/w780/b3.jpg")

    def test_other_pages(self):
        self.assertEqual(self.h.rows("movie", [], [])["rows"][1]["title"], "Ação")
        self.assertEqual([i["id"] for i in self.h.rows("category:action", [], [])["rows"][0]["items"]], ["tmdb:m3"])
        self.assertEqual(self.h.rows("studio:a24", [], [])["rows"][0]["title"], "Filmes")
        for nothing in ("studio:../contas", "category:none", "list"):
            self.assertEqual(self.h.rows(nothing, [], [])["rows"], [])
        self.assertIsNone(self.h.rows("what", [], []))

    def test_nothing_from_the_catalogue(self):
        self.c.pages.clear()
        self.assertEqual([r["title"] for r in self.h.rows("home", [], [])["rows"]], ["Categorias", "Produtoras e canais"])
        self.assertIsNone(self.h.title("movie", "tt0", [], []))

    def test_a_finished_episode_gives_way_to_the_next(self):
        self.assertEqual(self.h.rows("continue", [seen("tt1", 5900, watched=True, season=1, episode=2, kind="series")], [])["rows"][0]["items"][0]["label"], "T2:E1")
        # The next one is not out yet.
        self.assertEqual(self.h.rows("continue", [seen("tt1", 5900, watched=True, season=2, episode=1, kind="series")], [])["rows"], [])
        self.assertEqual(self.h.rows("continue", [seen("tt5", 5900, watched=True), seen("tt6", 10)], [])["rows"], [])

    def test_title(self):
        # Progress and list are kept by IMDb number, whatever number the title is opened by.
        for ref in ("tmdb:s1", "tt1"):
            t = self.h.title("series", ref, [seen("tt1", 600, season=1, episode=2, kind="series"), seen("tt1", 5900, watched=True, season=1, episode=1, kind="series")], ["tt1"])
            self.assertEqual((t["ref"], t["listed"], t["play"]), ("tt1", True, {"season": 1, "episode": 2, "position": 600}))
            self.assertEqual([[e["episode"] for e in s["episodes"]] for s in t["seasons"]], [[1, 2], [1]])
            self.assertEqual([e["at"] for e in t["seasons"][0]["episodes"]], [1, 0.1])
        self.assertEqual(self.h.title("series", "tt1", [], [])["play"], {"season": 1, "episode": 1, "position": 0})
        self.assertEqual(self.h.title("movie", "tmdb:m0", [seen("tmdb:m0", 700)], [])["play"]["position"], 700)

    def test_search(self):
        self.c.put("catalog/movie/tmdb.search/search=duna%202", {"metas": [film(4)]})
        self.assertEqual([(r["title"], len(r["items"])) for r in self.h.search("duna 2")], [("Filmes", 1)])


class Qr(unittest.TestCase):
    def test_shape(self):
        for n in (5, 16, 40, 100, 213):
            rows = casa.qr("a" * n)
            side = len(rows)
            self.assertEqual((side - 17) % 4, 0)
            eye = [[int(x in (0, 6) or y in (0, 6) or (2 <= x <= 4 and 2 <= y <= 4)) for x in range(7)] for y in range(7)]
            for oy, ox in ((0, 0), (0, side - 7), (side - 7, 0)):
                self.assertEqual([[int(bool(rows[oy + y][ox + x])) for x in range(7)] for y in range(7)], eye)
            self.assertEqual([int(bool(rows[6][x])) for x in range(8, side - 8)], [(x + 1) % 2 for x in range(8, side - 8)])

    def test_png(self):
        rows = casa.qr("juntos")
        data = casa.png(rows, 2, 3)
        w, h = struct.unpack(">II", data[16:24])
        self.assertEqual(w, (len(rows) + 6) * 2)
        body = re.search(rb"IDAT(.*).{4}\0\0\0\0IEND", data, re.S)[1]
        self.assertEqual(len(zlib.decompress(body)), (w + 1) * h)


if __name__ == "__main__":
    unittest.main()
