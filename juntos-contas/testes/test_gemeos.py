"""One file in two torrents, read as one: gemeos.py against a make-believe TorrServer.

    python3 testes/test_gemeos.py
"""
import http.client
import http.server
import os
import random
import re
import sys
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import gemeos  # noqa: E402

SIZE = 60 << 20
FILM = random.Random(1).randbytes(6 << 20)          # what is read of it
OTHER = FILM[:3 << 20] + random.Random(2).randbytes(3 << 20)
A, B, C = ("magnet:?xt=urn:btih:" + x * 40 for x in "abc")
STOPS = {}                                          # link -> (byte it stops at, whether it hangs up)
asked = []
POOR = {}                                           # link -> [bytes a second, {what it has fetched so far}]


class Swarm:
    def __init__(self, speed):
        self.speed, self.lock, self.runs = speed, threading.Lock(), {}

    def start(self, at):
        with self.lock:
            self.runs[threading.get_ident()] = (at, time.monotonic())

    def due(self, at, n):
        start, since = self.runs.get(threading.get_ident(), (at, time.monotonic()))
        return since + (at + n - start) / self.speed


class TorrServer(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        link = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))["link"]
        at, end = map(int, re.match(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
        asked.append((link[-1], at))
        data, (stop, hang) = OTHER if link == C else FILM, STOPS.get(link, (len(FILM), False))
        if link in POOR:
            POOR[link].start(at)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {at}-{end}/{SIZE}")
        self.send_header("Content-Length", str(end - at + 1))
        self.end_headers()
        try:
            while at <= end:
                stop = STOPS.get(link, (len(FILM), False))[0]
                n = min(1 << 16, stop - at, end + 1 - at)
                if n <= 0:
                    if hang:
                        self.connection.close()
                        return
                    time.sleep(0.02)
                    continue
                if link in POOR:
                    # A swarm that brings so much a second, one block after the other from where it is read.
                    time.sleep(max(POOR[link].due(at, n) - time.monotonic(), 0))
                self.wfile.write(data[at:at + n])
                at += n
        except OSError:
            pass


class Merge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ts = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TorrServer)
        cls.ts.daemon_threads = True
        threading.Thread(target=cls.ts.serve_forever, daemon=True).start()
        gemeos.PATIENCE, gemeos.AGAIN, gemeos.LOOK, gemeos.STRETCH = 0.3, 0.5, 0.5, 1 << 20
        gemeos.PROBE, gemeos.HEADWAY = 0.5, 1.0

    def setUp(self):
        STOPS.clear()
        POOR.clear()
        asked.clear()
        self.twins = gemeos.Twins()

    def know(self, *links):
        for link in links:
            self.twins.learn(link, [{"id": 1, "path": "leia.txt", "length": 9}, {"id": 2, "path": "filme.mkv", "length": SIZE}])

    def start(self, link=A, at=0, enough=0, eyes=gemeos.Blind()):
        conn = http.client.HTTPConnection("127.0.0.1", self.ts.server_port)
        conn.request("GET", f"/stream/x?link={urllib.parse.quote(link, safe='')}&index=2&play", headers={"Range": f"bytes={at}-{len(FILM) - 1}"})
        sock = conn.sock
        return gemeos.Merged(self.twins, "127.0.0.1", self.ts.server_port, 2, gemeos.Stream(link, at, conn, sock, conn.getresponse()), len(FILM) - 1, enough=enough, eyes=eyes)

    def read(self, merged, at=0):
        got = b""
        while data := merged.read1():
            got += data
        merged.close()
        self.assertEqual(len(got), len(FILM) - at)
        self.assertTrue(got == FILM[at:])

    def test_who_is_a_twin(self):
        self.know(A, B)
        self.twins.learn(C, [{"id": 7, "length": SIZE + 1}])
        self.assertEqual(self.twins.of(A, 2), [(B, 2)])
        self.assertEqual(self.twins.of(A, 1), [])
        self.assertEqual(self.twins.of(C, 7), [])

    def test_goes_on_from_the_twin(self):
        self.know(A, B)
        STOPS[A] = (2_000_123, False)
        m = self.start(at=1000)
        self.read(m, 1000)
        self.assertGreater(m.swaps, 0)

    def test_and_back_again(self):
        self.know(A, B)
        STOPS[A], STOPS[B] = (2_000_123, False), (4_000_001, False)
        m = self.start()
        threading.Timer(1.5, lambda: STOPS.pop(A)).start()
        self.read(m)
        self.assertGreater(m.swaps, 1)

    def test_one_that_hangs_up(self):
        self.know(A, B)
        STOPS[A] = (3_000_000, True)
        self.read(self.start())

    def test_same_size_is_not_the_same_film(self):
        self.know(A, C)
        STOPS[A] = (4_000_000, False)
        m = self.start()
        threading.Timer(1.5, lambda: STOPS.pop(A)).start()
        self.read(m)
        self.assertEqual((m.swaps, len(m.bad)), (0, 1))

    def test_nobody_is_bothered_while_it_flows(self):
        self.know(A, B)
        self.read(self.start())
        self.assertEqual({who for who, _ in asked}, {"a"})

    class Eyes(gemeos.Blind):
        def speed(self, ref):
            return POOR[A if ref[0] == "a" else B].speed

        def ahead(self, ref):
            it = POOR[A if ref[0] == "a" else B]
            at, since = max(it.runs.values(), key=lambda r: r[1])
            return max(int(at + (time.monotonic() - since) * it.speed) - self.film.at, 0)

    def test_two_poor_ones_add_up(self):
        self.know(A, B)
        POOR[A], POOR[B] = Swarm(600_000), Swarm(600_000)
        t0 = time.monotonic()
        m = self.start(enough=2_000_000, eyes=self.Eyes())
        m.eyes.film = m
        self.read(m)
        took = time.monotonic() - t0
        self.assertGreater(m.swaps, 1)
        self.assertLess(took, len(FILM) / 600_000 * 0.75)   # alone: 10.5 s

    def test_the_better_one_takes_over_at_once(self):
        self.know(A, B)
        POOR[A], POOR[B] = Swarm(150_000), Swarm(3_000_000)
        t0 = time.monotonic()
        m = self.start(enough=2_000_000, eyes=self.Eyes())
        m.eyes.film = m
        self.read(m)
        self.assertLess(time.monotonic() - t0, 7)          # alone: 42 s; only at the meeting point: 9 s

    def test_enough_is_left_alone(self):
        self.know(A, B)
        POOR[A], POOR[B] = Swarm(1_500_000), Swarm(1_500_000)
        self.read(self.start(enough=1_000_000))
        self.assertEqual({who for who, _ in asked}, {"a"})

    def test_the_player_lets_go(self):
        self.know(A, B)
        STOPS[A] = STOPS[B] = (1_000_000, False)
        m = self.start()
        threading.Timer(1.0, m.shutdown).start()
        t0, n = time.monotonic(), 0
        while data := m.read1():
            n += len(data)
        self.assertEqual(n, 1_000_000)
        self.assertLess(time.monotonic() - t0, 2)
        m.close()


if __name__ == "__main__":
    unittest.main()
