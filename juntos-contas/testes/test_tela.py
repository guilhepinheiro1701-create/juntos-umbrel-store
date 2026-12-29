"""The screens for a Samsung or a browser: the page, the catalogue it reads and how it updates.

    python3 testes/test_tela.py
"""
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import tela  # noqa: E402

TOP = f"{tela.LANGUAGE}/catalog/movie/tmdb.top.json"


def pack(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return out.getvalue()


class Web:
    """What the internet answers, and how many times it was asked."""

    def __init__(self):
        self.pages, self.asked = {}, []

    def get(self, url, limit, timeout=12):
        self.asked.append(url)
        if url not in self.pages:
            raise OSError("down")
        return self.pages[url]


class Tela(unittest.TestCase):
    def setUp(self):
        self.web, self.real = Web(), tela.get
        tela.get = self.web.get
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        time.sleep(0.1)
        tela.get = self.real
        self.dir.cleanup()

    def publish(self, files, sha=None):
        data = pack(files)
        self.web.pages[tela.CHANNEL + "tela.zip"] = data
        self.web.pages[tela.CHANNEL + "tela.json"] = json.dumps({"sha256": sha or hashlib.sha256(data).hexdigest()}).encode()

    def test_page_updates_and_keeps_the_one_before(self):
        page = tela.Page(self.dir.name)
        self.assertIsNone(page.read("index.html"))
        self.publish({"index.html": "um", "assets/a-1.js": "1"})
        page.update()
        self.assertEqual(page.read("index.html")[0], b"um")
        self.assertTrue(page.read("assets/a-1.js")[2])
        self.publish({"index.html": "dois", "assets/a-2.js": "2"})
        page.update()
        self.assertEqual((page.read("index.html")[0], page.read("assets/a-2.js")[0], page.read("assets/a-1.js")[0]), (b"dois", b"2", b"1"))
        self.web.pages.clear()
        with self.assertRaises(OSError):
            page.update()
        self.assertEqual(tela.Page(self.dir.name).read("index.html")[0], b"dois")

    def test_page_refuses_what_was_not_published(self):
        page = tela.Page(self.dir.name)
        self.publish({"index.html": "x"}, sha="0" * 64)
        with self.assertRaises(ValueError):
            page.update()
        self.publish({"index.html": "x", "../fora.py": "x"})
        with self.assertRaises(ValueError):
            page.update()
        self.assertIsNone(page.root())
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "..", "fora.py")))
        for name in ("../contas.db", "/etc/passwd", "a/../../b.js", "", "assets/"):
            self.assertIsNone(page.read(name))

    def test_catalogue_is_shown_old_and_asked_again(self):
        c = tela.Catalog(os.path.join(self.dir.name, "c"))
        self.web.pages[tela.CATALOG + TOP] = b'{"metas":[{"name":"A","poster":"p"}]}'
        self.assertIn(b'"A"', c.read(TOP))
        self.assertIn(b'"A"', c.read(TOP))
        self.assertEqual(len(self.web.asked), 1)
        self.assertEqual(json.loads(c.art(TOP)), {"art": [{"name": "A", "poster": "p", "background": ""}]})
        self.web.pages[tela.CATALOG + TOP] = b'{"metas":[{"name":"B"}]}'
        old = time.time() - 7 * 3600
        os.utime(c.file(TOP), (old, old))
        self.assertIn(b'"A"', c.read(TOP))
        time.sleep(0.3)
        self.assertIn(b'"B"', c.read(TOP))
        self.web.pages.clear()
        os.utime(c.file(TOP), (old, old))
        self.assertIn(b'"B"', c.read(TOP))

    def test_only_the_catalogue_is_asked(self):
        c = tela.Catalog(self.dir.name)
        for path in ("http://10.0.0.1/", "../x", f"{tela.LANGUAGE}/configure", f"{tela.LANGUAGE}/catalog/movie/../../x.json", "x/catalog/movie/a.json", f"{tela.LANGUAGE}/meta/movie/a@b.json"):
            self.assertIsNone(c.read(path))
        self.assertEqual(self.web.asked, [])

    def test_a_broken_answer_is_not_kept(self):
        c = tela.Catalog(self.dir.name)
        self.web.pages[tela.CATALOG + TOP] = b"<html>"
        self.assertIsNone(c.read(TOP))
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_subtitles(self):
        subs = [{"lang": l, "url": f"https://x/{l}{i}"} for l in ("eng", "pob", "fre") for i in range(3)]
        self.web.pages[tela.SUBTITLES + "series/tt1:2:3.json"] = json.dumps({"subtitles": subs}).encode()
        got = tela.subtitles({"type": "series", "id": "tt1", "season": 2, "episode": 3})
        self.assertEqual([(s["url"], s["name"]) for s in got], [("https://x/pob0", "Português (BR)"), ("https://x/pob1", "Português (BR) 2"), ("https://x/eng0", "Inglês"), ("https://x/eng1", "Inglês 2")])
        self.assertEqual(tela.subtitles({"type": "movie", "id": "tt9"}), [])


if __name__ == "__main__":
    unittest.main()
