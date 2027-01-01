"""TVs: sign-in by code, the closing date, the lock, and what a TV may not do.

    python3 testes/test_tvs.py
"""
import http.client
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "contas.py")
PORT, TS = 18297, 18298


class SlowVideo(http.server.BaseHTTPRequestHandler):
    """TorrServer's part: a film that goes on for a minute."""
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(600 * 1000))
        self.end_headers()
        try:
            for _ in range(600):
                self.wfile.write(b"x" * 1000)
                time.sleep(0.1)
        except OSError:
            pass

    def log_message(self, *args):
        pass


def call(method, path, body=None, token=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    conn.request(method, "/api" + path, json.dumps(body) if body is not None else None,
                 {**({"Authorization": "Bearer " + token} if token else {}), **(headers or {})})
    res = conn.getresponse()
    data = json.loads(res.read() or b"{}")
    conn.close()
    return res.status, data


def pair(token, uid="tv-1", **approve):
    _, p = call("POST", "/pair/start", {"device": "Sony Bravia", "uid": uid})
    status, r = call("POST", "/pair/approve", {"code": p["code"], **approve}, token)
    if status != 200:
        return status, r
    return call("GET", f"/pair/poll?code={p['code']}&secret={p['secret']}")


class Tvs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        ts = http.server.ThreadingHTTPServer(("127.0.0.1", TS), SlowVideo)
        ts.daemon_threads = True
        threading.Thread(target=ts.serve_forever, daemon=True).start()
        cls.server = subprocess.Popen([sys.executable, APP], env={
            **os.environ, "CONTAS_PORT": str(PORT), "CONTAS_DATA": cls.dir.name, "TS_HOST": "127.0.0.1", "TS_PORT": str(TS)})
        for _ in range(50):
            try:
                call("GET", "/health")
                break
            except OSError:
                time.sleep(0.1)
        first = {"name": "Ana", "email": "ana@casa.lol", "password": "segredo123"}
        assert call("POST", "/auth/register", first, headers={"Tailscale-Funnel-Request": "?1"}) == (403, {"error": "first_at_home"})
        _, me = call("POST", "/auth/register", first)
        cls.admin = me["token"]
        _, bia = call("POST", "/auth/register", {"name": "Bia", "email": "bia@casa.lol", "password": "segredo123", "invite": me["invite"]})
        cls.guest = bia["token"]

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait()
        cls.dir.cleanup()

    def tvs(self):
        return call("GET", "/tvs", token=self.admin)[1]["tvs"]

    def test_code_alone_does_not_get_the_token(self):
        _, p = call("POST", "/pair/start", {"device": "TV", "uid": "spied"})
        self.assertEqual(call("POST", "/pair/approve", {"code": p["code"]}, self.admin)[0], 200)
        self.assertEqual(call("GET", "/pair/poll?code=" + p["code"])[0], 404)
        self.assertEqual(call("GET", f"/pair/poll?code={p['code']}&secret=errado")[0], 404)
        status, tv = call("GET", f"/pair/poll?code={p['code']}&secret={p['secret']}")
        self.assertEqual((status, tv["status"]), (200, "ok"))
        self.assertEqual(call("GET", f"/pair/poll?code={p['code']}&secret={p['secret']}")[0], 404)

    def test_a_tv_watches_and_does_not_manage(self):
        _, tv = pair(self.admin, "plain")
        self.assertNotIn("invite", tv)
        self.assertEqual(tv["account"]["email"], "")
        self.assertFalse(tv["account"]["admin"])
        t = tv["token"]
        self.assertEqual(call("GET", "/me", token=t)[0], 200)
        self.assertNotIn("invite", call("GET", "/me", token=t)[1])
        self.assertEqual(call("GET", f"/profiles/{tv['profiles'][0]['id']}/progress", token=t)[0], 200)
        _, p = call("POST", "/pair/start", {"device": "outra"})
        for method, path, body in (("POST", "/pair/approve", {"code": p["code"]}), ("GET", "/tvs", None), ("GET", "/sources", None),
                                   ("POST", "/admin/invite", {}), ("PUT", "/tmdb", {"key": ""}), ("DELETE", "/profiles/1", None)):
            self.assertEqual(call(method, path, body, t), (403, {"error": "not_on_tv"}), path)

    def test_the_key_between_devices(self):
        """A phone and a Switch of one account share a key; another account, or a TV with a date, does not get it."""
        _, switch = pair(self.admin, "switch-1")
        phone = call("GET", "/near", token=self.admin)[1]
        self.assertEqual(len(phone["key"]), 64)
        self.assertFalse(phone["switch"])
        self.assertEqual(call("GET", "/near?device=switch", token=switch["token"])[1], {"key": phone["key"], "switch": True})
        self.assertTrue(call("GET", "/near", token=self.admin)[1]["switch"])
        self.assertNotEqual(call("GET", "/near", token=self.guest)[1]["key"], phone["key"])
        self.assertEqual(call("GET", "/near")[0], 401)
        _, hotel = pair(self.admin, "near-hotel", until=int(time.time() * 1000) + 3_600_000)
        self.assertEqual(call("GET", "/near", token=hotel["token"]), (403, {"error": "not_on_guest"}))
        # Taken off the account, it knows an old key.
        tid = [t["id"] for t in self.tvs()][-1]
        self.assertEqual(call("DELETE", f"/tvs/{tid}", token=self.admin)[0], 200)
        self.assertNotEqual(call("GET", "/near", token=self.admin)[1]["key"], phone["key"])

    def test_the_date_closes_it_and_only_the_admin_opens_it(self):
        _, tv = pair(self.admin, "hotel", until=int(time.time() * 1000) + 2500, name="Quarto 12")
        t = tv["token"]
        self.assertGreater(tv["tv"]["until"], tv["tv"]["now"])
        self.assertEqual(call("GET", "/me", token=t)[0], 200)
        # A film already running stops too.
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
        conn.request("GET", "/ts/stream/x?t=" + t)
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        began, got = time.time(), 0
        try:
            while chunk := res.read1(65536):
                got += len(chunk)
        except (OSError, http.client.HTTPException):
            pass
        self.assertLess(time.time() - began, 14)
        self.assertLess(got, 200_000)
        for path in ("/me", "/profiles/1/progress", "/streams?id=tt1&type=movie"):
            self.assertEqual(call("GET", path, token=t), (403, {"error": "locked"}))
        mine = next(x for x in self.tvs() if x["name"] == "Quarto 12")
        self.assertTrue(mine["locked"])
        # A new date, or taking it off, is not a way back in for the TV.
        later = int(time.time() * 1000) + 86_400_000
        self.assertEqual(call("PATCH", f"/tvs/{mine['id']}", {"until": later}, self.admin), (409, {"error": "locked"}))
        _, p = call("POST", "/pair/start", {"device": "Sony Bravia", "uid": "hotel"})
        self.assertTrue(p["locked"])
        self.assertEqual(call("GET", "/pair/info?code=" + p["code"], token=self.guest)[1], {"device": "Quarto 12", "locked": True})
        self.assertEqual(call("POST", "/pair/approve", {"code": p["code"]}, self.guest), (403, {"error": "not_admin"}))
        self.assertEqual(call("POST", "/pair/approve", {"code": p["code"], "until": later}, self.admin)[0], 200)
        _, again = call("GET", f"/pair/poll?code={p['code']}&secret={p['secret']}")
        self.assertEqual(call("GET", "/me", token=again["token"])[1]["tv"]["until"], later)
        self.assertEqual(call("GET", "/me", token=t)[0], 401)
        self.assertEqual(sum(x["name"] == "Quarto 12" for x in self.tvs()), 1)

    def test_lock_now_and_remove(self):
        _, tv = pair(self.admin, "now")
        tid = next(x["id"] for x in self.tvs() if x["name"] == "Sony Bravia" and not x["until"] and not x["locked"]
                   and x["id"] == max(y["id"] for y in self.tvs()))
        self.assertEqual(call("PATCH", f"/tvs/{tid}", {"lock": True}, self.guest)[0], 404)
        self.assertEqual(call("PATCH", f"/tvs/{tid}", {"lock": True}, self.admin)[0], 200)
        self.assertEqual(call("GET", "/me", token=tv["token"]), (403, {"error": "locked"}))
        self.assertEqual(call("DELETE", f"/tvs/{tid}", token=self.admin)[0], 200)
        self.assertEqual(call("GET", "/me", token=tv["token"])[0], 401)

    def test_guest_manages_only_their_own(self):
        _, tv = pair(self.guest, "bia")
        mine = call("GET", "/tvs", token=self.guest)[1]["tvs"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(next(x["owner"] for x in self.tvs() if x["id"] == mine[0]["id"]), "Bia")
        self.assertEqual(call("PATCH", f"/tvs/{mine[0]['id']}", {"until": 9_000_000_000_000}, self.guest), (403, {"error": "not_admin"}))
        self.assertEqual(pair(self.guest, "bia2", until=9_000_000_000_000), (403, {"error": "not_admin"}))
        self.assertEqual(call("PATCH", f"/tvs/{mine[0]['id']}", {"until": 9_000_000_000_000}, self.admin)[0], 200)
        # Under a date the admin set, leaving and coming back does not shake it off.
        self.assertEqual(call("DELETE", f"/tvs/{mine[0]['id']}", token=self.guest)[0], 403)
        call("POST", "/auth/logout", {}, tv["token"])
        self.assertEqual(pair(self.guest, "bia")[0], 403)

    def test_wrong_dates(self):
        for until, code in ((1, "past_until"), ("amanhã", "bad_until"), (True, "bad_until"), (-5, "bad_until")):
            self.assertEqual(pair(self.admin, "dates", until=until), (400, {"error": code}))

    def test_guessing_is_held_back(self):
        far = {"X-Forwarded-For": "203.0.113.9"}
        seen = [call("POST", "/auth/login", {"email": "ana@casa.lol", "password": "chute"}, headers=far)[0] for _ in range(12)]
        self.assertEqual(seen, [401] * 10 + [429] * 2)
        self.assertEqual(call("POST", "/auth/login", {"email": "ana@casa.lol", "password": "segredo123"}, headers=far)[0], 429)
        self.assertEqual(call("POST", "/auth/login", {"email": "ana@casa.lol", "password": "segredo123"})[0], 200)
        self.assertEqual(call("GET", "/me", token=self.admin, headers=far)[0], 200)


if __name__ == "__main__":
    unittest.main()
