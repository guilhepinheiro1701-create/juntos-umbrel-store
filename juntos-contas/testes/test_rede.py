"""The examination of the network, against a make-believe internet.

    python3 testes/test_rede.py
"""
import http.server
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import rede  # noqa: E402

HOME = "127.0.0.1"


def udp(answer):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((HOME, 0))

    def run():
        while True:
            try:
                data, who = s.recvfrom(4096)
            except OSError:
                return
            got = answer(data)
            if got:
                s.sendto(got, who)
    threading.Thread(target=run, daemon=True).start()
    return s, (HOME, s.getsockname()[1])


def tracker(*people):
    def answer(d):
        if len(d) == 16:
            assert struct.unpack(">Q", d[:8])[0] == 0x41727101980
            return struct.pack(">I", 0) + d[12:16] + b"CONEXAO!"
        assert d[:8] == b"CONEXAO!" and len(d) == 98 and d[16:36].hex() == rede.BUNNY
        return struct.pack(">I", 1) + d[12:16] + struct.pack(">III", 60, 0, len(people)) + b"".join(socket.inet_aton(h) + struct.pack(">H", p) for h, p in people)
    return udp(answer)


def person(talks):
    s = socket.create_server((HOME, 0))

    def run():
        while True:
            try:
                c = s.accept()[0]
            except OSError:
                return
            with c:
                c.recv(68)
                if talks:
                    c.sendall(b"\x13BitTorrent protocol" + bytes(48))
    threading.Thread(target=run, daemon=True).start()
    return s, (HOME, s.getsockname()[1])


class TorrServer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        how = self.path.split("index=")[1][0]
        if how == "9":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"file with id 9 not found")
            return
        self.send_response(206)
        self.send_header("Content-Length", str(1 << 20))
        self.end_headers()
        self.wfile.write(bytes(1 << (20 if how == "1" else 10)))
        self.wfile.flush()
        if how == "2":
            time.sleep(3)

    def do_POST(self):
        s, b = self.server, json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.asked.append((self.path, b["action"]))
        code, out = 200, {}
        if self.path == "/settings":
            out = {"CacheSize": 7} if b["action"] == "get" else {}
            if b["action"] == "set":
                assert b["sets"] == {"CacheSize": 7}
                s.on = True
        elif not s.on:
            code, out = 500, {"error": "error adding torrent: BT client not connected"}
        elif b["action"] == "get":
            out = {"total_peers": s.people, "active_peers": s.people}
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Network(unittest.TestCase):
    def setUp(self):
        self.ts = http.server.ThreadingHTTPServer((HOME, 0), TorrServer)
        self.ts.on, self.ts.people, self.ts.asked = True, 0, []
        threading.Thread(target=self.ts.serve_forever, daemon=True).start()
        self.open = []
        web = socket.create_server((HOME, 0))
        self.open.append(web)
        self.web = [(HOME, web.getsockname()[1])]
        self.dead = udp(lambda d: None)
        self.open.append(self.dead[0])

    def tearDown(self):
        self.ts.shutdown()
        self.ts.server_close()
        for s in self.open:
            s.close()

    def look(self, trackers=None, dht=None, web=None):
        d = rede.Doctor(HOME, self.ts.server_port, trackers=trackers or [self.dead[1]], dht=dht or [self.dead[1]], web=web or self.web, fits=lambda ip: True)
        return d.look(1.5)

    def keep(self, made):
        self.open.append(made[0])
        return made[1]

    def test_everything_works(self):
        self.ts.people = 5
        got = self.look([self.keep(tracker(self.keep(person(True))))], [self.keep(udp(lambda d: b"d1:rde1:t2:ju1:y1:re"))])
        self.assertEqual((got["why"], got["trackers"], got["dht"], got["people"], got["greeted"], got["engineTalks"]), ("fine", 1, 1, 1, 1, 5))

    def test_no_udp(self):
        self.assertEqual(self.look()["why"], "udp")

    def test_offline(self):
        gone = socket.create_server((HOME, 0))
        where = gone.getsockname()
        gone.close()
        self.assertEqual(self.look(web=[where])["why"], "offline")

    def test_people_out_of_reach(self):
        self.assertEqual(self.look([self.keep(tracker((HOME, 1)))])["why"], "people")

    def test_cut_by_the_operator(self):
        got = self.look([self.keep(tracker(self.keep(person(False))))])
        self.assertEqual((got["why"], got["reached"], got["greeted"]), ("filtered", 1, 0))

    def test_only_torrserver_is_wrong(self):
        self.assertEqual(self.look([self.keep(tracker(self.keep(person(True))))])["why"], "engine")

    def test_an_engine_that_is_off_is_turned_on(self):
        self.ts.on = False
        self.assertEqual(self.look()["why"], "healed")
        self.assertTrue(self.ts.on)
        self.assertEqual(self.ts.asked[-2:], [("/settings", "get"), ("/settings", "set")])

    def test_hears_it_from_a_refusal_and_not_twice(self):
        self.ts.on = False
        d = rede.Doctor(HOME, self.ts.server_port)
        d.hear(500, b'{"error":"torrent connection timeout"}')
        d.hear(200, b"BT client not connected")
        time.sleep(.2)
        self.assertFalse(self.ts.on)
        for _ in range(3):
            d.hear(500, b'{"error":"error adding torrent: BT client not connected"}')
        until = time.monotonic() + 3
        while not self.ts.on and time.monotonic() < until:
            time.sleep(.02)
        time.sleep(.2)
        self.assertEqual(self.ts.asked.count(("/settings", "set")), 1)

    def test_nobody_of_a_torrent_lives_at_home(self):
        d = rede.Doctor(HOME, self.ts.server_port, trackers=[self.keep(tracker(("192.168.0.1", 80), (HOME, 80)))], dht=[self.dead[1]], web=self.web)
        self.assertEqual(d.look(1.5)["people"], 0)

    def test_how_fast_it_comes(self):
        d = rede.Doctor(HOME, self.ts.server_port)
        whole, stuck, wrong = d.flow("a", 1, 2), d.flow("a", 2, 1), d.flow("a", 9, 2)
        self.assertEqual((whole["bytes"], whole["error"], whole["status"]), (1 << 20, None, 206))
        self.assertLess(whole["first"], 500)
        self.assertEqual((stuck["bytes"], stuck["error"]), (1 << 10, None))
        self.assertTrue(900 < stuck["ms"] < 1500, stuck)
        self.assertEqual((wrong["bytes"], wrong["error"]), (0, "file with id 9 not found"))


if __name__ == "__main__":
    unittest.main()
