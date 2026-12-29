"""The pictures of a film: cut out of real files of every kind, without fetching the rest of them.

    python3 testes/test_quadros.py        (needs ffmpeg and ffprobe)
"""
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
import quadros  # noqa: E402
import tocar  # noqa: E402

SECONDS = 90
HOLD = 0.0
films, sent, lock = {}, {}, threading.Lock()


class TorrServer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        p = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))
        ref = re.search(r"btih:(\w{40})", p["link"]).group(1)
        path = films.get(ref)
        if "stat" in p:
            data = json.dumps({"file_stats": [{"id": 1, "path": "Filme/" + os.path.basename(path), "length": os.path.getsize(path)}]} if path else {}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        time.sleep(HOLD)
        size = os.path.getsize(path)
        a, b = map(int, re.match(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
        b = min(b, size - 1)
        self.send_response(206)
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(a)
            try:
                while a <= b:
                    chunk = f.read(min(16384, b - a + 1))
                    self.wfile.write(chunk)
                    a += len(chunk)
                    with lock:
                        sent[ref] = sent.get(ref, 0) + len(chunk)
            except OSError:
                pass


def run(*args):
    return subprocess.run(args, check=True, capture_output=True).stdout


def colour(jpg):
    """The average colour of a picture, and its size."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-vf", "scale=1:1:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], input=jpg, capture_output=True, check=True).stdout
    size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", "-"], input=jpg, capture_output=True, check=True).stdout
    return tuple(raw), tuple(map(int, size.decode().split(",")))


def ref(n):
    return format(n, "040x")


KINDS = {
    "fim.mkv": ["-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-bf", "2"],
    "leve.mkv": ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=none:keyint=60", "-pix_fmt", "yuv420p10le"],
    "hdr.mkv": ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=none:keyint=60:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc", "-pix_fmt", "yuv420p10le",
                "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"],
    "novo.webm": ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-g", "60"],
    "fim.mp4": ["-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-bf", "2"],
    "inicio.mp4": ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=none:keyint=60", "-tag:v", "hvc1", "-movflags", "+faststart"],
    "raro.mp4": ["-c:v", "libx264", "-preset", "ultrafast", "-g", "240", "-keyint_min", "240", "-sc_threshold", "0"],
}


class Quadros(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = cls.tmp.name
        # Red, then green, then blue, half a minute each, with noise so that a frame weighs something, and sound between the frames.
        src = ";".join(f"color=c={c}:s=640x272:r=8:d=30,noise=alls=12:allf=t[{c}]" for c in ("red", "lime", "blue")) + ";[red][lime][blue]concat=n=3[v]"
        base = os.path.join(cls.dir, "base.mkv")
        run("ffmpeg", "-v", "error", "-filter_complex", src, "-f", "lavfi", "-i", f"sine=440:d={SECONDS}", "-map", "[v]", "-map", "0:a", "-c:v", "libx264", "-preset", "ultrafast", "-qp", "14", "-c:a", "aac", base)
        jobs = [subprocess.Popen(["ffmpeg", "-v", "error", "-i", base, *how, *(["-c:a", "libopus"] if name.endswith("webm") else ["-c:a", "copy"]), os.path.join(cls.dir, name)]) for name, how in KINDS.items()]
        assert not any(j.wait() for j in jobs)
        run("ffmpeg", "-v", "error", "-i", os.path.join(cls.dir, "fim.mkv"), "-map", "0:v", "-c", "copy", "-bsf:v", "h264_mp4toannexb", os.path.join(cls.dir, "velho.ts"))
        for n, name in enumerate([*KINDS, "velho.ts"], 1):
            films[ref(n)] = os.path.join(cls.dir, name)
        cls.ts = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TorrServer)
        threading.Thread(target=cls.ts.serve_forever, daemon=True).start()
        cls.shop = os.path.join(cls.dir, "q", "oficina")
        os.makedirs(cls.shop)
        cls.sh = subprocess.Popen(["sh", os.path.join(APP, "quadros.sh"), cls.shop])
        cls.q = cls.fresh()
        while not cls.q.maker.ready():
            time.sleep(0.02)

    @classmethod
    def fresh(cls):
        return quadros.Quadros(tocar.Torrents("127.0.0.1", cls.ts.server_port), os.path.join(cls.dir, "q"), log=print)

    @classmethod
    def tearDownClass(cls):
        cls.sh.kill()
        cls.sh.wait()
        cls.ts.shutdown()
        cls.ts.server_close()
        cls.tmp.cleanup()

    def ready(self, n, q=None, **more):
        q = q or self.q
        until = time.monotonic() + 10
        while time.monotonic() < until:
            got = q.open(f"magnet:?xt=urn:btih:{ref(n)}&tr=udp%3A%2F%2Ft.example%3A80", 1, **more)
            if got["state"] != "new":
                return got
            time.sleep(0.02)
        self.fail("still new")

    def test_every_kind(self):
        for n, name in enumerate(KINDS, 1):
            with self.subTest(name):
                got = self.ready(n)
                self.assertEqual((got["state"], got["step"], got["count"]), ("ready", 15, 7))
                before = sent[ref(n)]
                for at, want in ((1, 0), (3, 1), (5, 2)):
                    jpg = self.q.picture(got["key"], at)
                    self.assertIsNotNone(jpg, at)
                    rgb, size = colour(jpg)
                    self.assertEqual(max(range(3), key=lambda i: rgb[i]), want, (at, rgb))
                    self.assertGreater(rgb[want], sum(rgb) - rgb[want], rgb)
                    self.assertEqual(size, (320, 136))
                whole = os.path.getsize(films[ref(n)])
                if whole > 6 << 20:   # what the kernel keeps in flight counts too
                    self.assertLess(sent[ref(n)] - before, whole / 2)

    def test_no_index_no_pictures(self):
        got = self.ready(len(KINDS) + 1)
        self.assertEqual(got["state"], "none")
        self.assertIsNone(self.q.picture(got["key"], 1))

    def test_kept(self):
        got = self.ready(1)
        self.assertTrue(self.q.picture(got["key"], 3))
        other, before = self.fresh(), sent[ref(1)]
        got = self.ready(1, other)
        self.assertIn(3, got["have"])
        self.assertTrue(other.picture(got["key"], 3))
        self.assertEqual(sent[ref(1)], before)

    def test_ahead_only_when_calm(self):
        self.assertEqual(self.ready(6)["state"], "ready")
        made = lambda: sum(got["have"][1::2]) if (got := self.ready(6)) else 0
        first = made()
        time.sleep(0.8)
        self.assertEqual(made(), first)
        until = time.monotonic() + 15
        while made() < 7 and time.monotonic() < until:
            self.ready(6, at=60, calm=True)
            time.sleep(0.1)
        self.assertEqual(made(), 7)

    def test_far_apart_key_frames(self):
        got = self.ready(7)   # one every half minute: two pictures are the same one
        a, b = self.q.picture(got["key"], 2), self.q.picture(got["key"], 3)
        self.assertEqual(a, b)

    def test_nonsense(self):
        for link, index in (("http://10.0.0.1/x", 1), ("", 1), ("magnet:?xt=urn:btih:" + ref(1), 0)):
            with self.assertRaises(ValueError):
                self.q.open(link, index)
        self.assertIsNone(self.q.picture("../../etc", 1))
        self.assertIsNone(quadros.NAME.match("../x-1/2.jpg"))
        self.assertIsNone(quadros.NAME.match(ref(1) + "-1/../2.jpg"))

    def test_room(self):
        keep, quadros.KEEP_BYTES = quadros.KEEP_BYTES, 1
        try:
            old = os.path.join(self.dir, "q", ref(99) + "-1")
            os.makedirs(old)
            with open(os.path.join(old, "1.jpg"), "wb") as f:
                f.write(b"x" * 100)
            self.q.tidy()
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.isdir(self.shop))
        finally:
            quadros.KEEP_BYTES = keep

    def test_garbage(self):
        """A file that lies about itself ends in no pictures, not in a crash or a wait."""
        with open(films[ref(1)], "rb") as f:
            good = f.read()
        for i, bad in enumerate((good[:5000], good[:200] + b"\xff" * 5000, b"\x1aE\xdf\xa3" + os.urandom(4000), b"\0\0\0\x18ftypmp42" + b"\0\0\0\1moov" + b"\xff" * 5000)):
            path = os.path.join(self.dir, f"ruim{i}.mkv")
            with open(path, "wb") as f:
                f.write(bad)
            films[ref(50 + i)] = path
            self.assertEqual(self.ready(50 + i)["state"], "none")
        self.assertIsNone(self.q.maker.make(b"nonsense", False))


if __name__ == "__main__":
    unittest.main()
