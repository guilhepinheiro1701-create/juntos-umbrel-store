"""Can this Umbrel reach the people of a torrent at all? Looked at from the inside.

When nothing plays, the phone only sees that TorrServer found nobody. That may
be a name that does not resolve, a network that drops UDP, an operator that cuts
BitTorrent, or TorrServer itself, whose torrent engine stays off when it could
not open its port. Here each is asked by hand, without TorrServer, and then
TorrServer is asked the same: what differs is where it breaks. An engine that is
off is turned on again.

The torrent is Big Buck Bunny, a free film a great many people send.
"""
import http.client
import ipaddress
import json
import os
import secrets
import socket
import struct
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

BUNNY = "dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c"
TRACKERS = (("tracker.opentrackr.org", 1337), ("open.stealth.si", 80), ("tracker.torrent.eu.org", 451), ("explodie.org", 6969), ("exodus.desync.com", 6969))
DHT = (("router.bittorrent.com", 6881), ("dht.transmissionbt.com", 6881), ("router.utorrent.com", 6881))
WEB = (("1.1.1.1", 443), ("8.8.8.8", 443))
OFF = b"not connected"      # what TorrServer says when its engine is off


def address(host):
    return socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]


def resolves(host):
    try:
        return bool(address(host))
    except OSError:
        return False


def opens(where, wait=4):
    try:
        socket.create_connection(where, wait).close()
        return True
    except OSError:
        return False


def announce(where, ref, wait=3):
    """Who a tracker says has the torrent: a list, or None when it does not answer (BEP 15)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(wait)
            s.connect((address(where[0]), where[1]))
            for _ in range(2):
                t = secrets.token_bytes(4)
                try:
                    s.send(struct.pack(">QI", 0x41727101980, 0) + t)
                    got = s.recv(64)
                    if len(got) < 16 or got[:8] != b"\0\0\0\0" + t:
                        return None
                    t = secrets.token_bytes(4)
                    s.send(got[8:16] + struct.pack(">I", 1) + t + bytes.fromhex(ref) + b"-JU0001-" + secrets.token_bytes(6).hex().encode()
                           + struct.pack(">QQQIIIiH", 0, 1 << 20, 0, 0, 0, secrets.randbits(32), 60, 51897))
                    got = s.recv(4096)
                except TimeoutError:
                    continue
                if len(got) < 20 or got[:8] != b"\0\0\0\1" + t:
                    return []
                return [(socket.inet_ntoa(got[i:i + 4]), struct.unpack(">H", got[i + 4:i + 6])[0]) for i in range(20, len(got) - 5, 6)]
    except OSError:
        pass
    return None


def pings(where, wait=3):
    """Whether a door of the DHT answers."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(wait)
            s.connect((address(where[0]), where[1]))
            for _ in range(2):
                s.send(b"d1:ad2:id20:" + secrets.token_bytes(20) + b"e1:q4:ping1:t2:ju1:y1:qe")
                try:
                    return s.recv(1024).startswith(b"d")
                except TimeoutError:
                    continue
    except OSError:
        pass
    return False


def greets(peer, ref, wait=5):
    """0: no way to this person; 1: the line opens and nothing is said; 2: talks BitTorrent."""
    try:
        with socket.create_connection(peer, wait) as s:
            try:
                s.sendall(b"\x13BitTorrent protocol" + bytes(8) + bytes.fromhex(ref) + b"-JU0001-" + secrets.token_bytes(6).hex().encode())
                return 2 if s.recv(20).startswith(b"\x13BitTorrent") else 1
            except OSError:
                return 1
    except OSError:
        return 0


class Doctor:
    def __init__(self, host, port, log=lambda s: None, ref=BUNNY, trackers=TRACKERS, dht=DHT, web=WEB, fits=lambda ip: ipaddress.ip_address(ip).is_global):
        self.host, self.port, self.log, self.ref = host, port, log, ref
        self.trackers, self.dht, self.web, self.fits = trackers, dht, web, fits
        self.lock, self.healing, self.healed = threading.Lock(), threading.Lock(), -1e9

    def ask(self, path, body, wait=20):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=wait)
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            res = conn.getresponse()
            return res.status, res.read(1 << 20)
        finally:
            conn.close()

    def heal(self):
        """Has TorrServer close its torrent engine and open it again, with the settings it has. True when it was done."""
        with self.healing:
            if time.monotonic() - self.healed < 120:
                return False
            self.healed = time.monotonic()
            try:
                sets = json.loads(self.ask("/settings", {"action": "get"})[1])
                self.ask("/settings", {"action": "set", "sets": sets}, 60)
            except (OSError, ValueError, http.client.HTTPException):
                return False
            self.log("motor de torrents do TorrServer religado")
            return True

    def hear(self, status, body):
        """Told of every refusal of TorrServer: an engine that is off is turned on, without holding whoever asked."""
        if status >= 400 and OFF in body:
            threading.Thread(target=self.heal, daemon=True).start()

    def engine(self, seconds):
        """The same torrent through TorrServer: (how many people it knows, how many it talks to, what it complains of)."""
        link = f"magnet:?xt=urn:btih:{self.ref}" + "".join("&tr=" + urllib.parse.quote(f"udp://{h}:{p}/announce", safe="") for h, p in self.trackers)
        known = talks = 0
        try:
            status, body = self.ask("/torrents", {"action": "add", "link": link, "save_to_db": False})
            if status != 200:
                return 0, 0, body.decode("utf-8", "replace")[:200] or f"HTTP {status}"
            until = time.monotonic() + seconds
            while time.monotonic() < until and not talks:
                time.sleep(1)
                got = json.loads(self.ask("/torrents", {"action": "get", "hash": self.ref})[1] or b"{}")
                known, talks = max(known, got.get("total_peers") or 0), got.get("active_peers") or 0
            return known, talks, None
        except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
            return known, talks, type(e).__name__

    def flow(self, link, number, seconds=15, most=24 << 20):
        """How fast the film comes to this Umbrel, with the phone and the way to it left out."""
        out = {"status": 0, "bytes": 0, "ms": 0, "first": None, "error": None, "load": round(os.getloadavg()[0], 1), "cpus": os.cpu_count(), "free": free_mb()}
        conn = http.client.HTTPConnection(self.host, self.port, timeout=seconds)
        begun = time.monotonic()
        try:
            conn.request("GET", f"/stream/x?link={urllib.parse.quote(link, safe='')}&index={number}&play", headers={"Range": "bytes=0-"})
            sock = conn.sock
            res = conn.getresponse()
            out["status"] = res.status
            if res.status >= 400:
                out["error"] = res.read(200).decode("utf-8", "replace")
            while res.status < 400 and not res.isclosed() and out["bytes"] < most and (left := begun + seconds - time.monotonic()) > 0:
                sock.settimeout(left)
                data = res.read1(1 << 18)
                if not data:
                    break
                if out["first"] is None:
                    out["first"] = int((time.monotonic() - begun) * 1000)
                out["bytes"] += len(data)
        except TimeoutError:
            pass
        except (OSError, http.client.HTTPException) as e:
            out["error"] = type(e).__name__
        finally:
            conn.close()
        out["ms"] = int((time.monotonic() - begun) * 1000)
        return out

    def look(self, seconds=20):
        """The whole examination, for the phone to tell."""
        with self.lock, ThreadPoolExecutor(24) as pool:
            names = [h for h, _ in self.trackers + self.dht if not h[0].isdigit()]
            found = pool.map(resolves, names)
            web = pool.map(opens, self.web)
            told = pool.map(lambda t: announce(t, self.ref), self.trackers)
            doors = pool.map(pings, self.dht)
            engine = pool.submit(self.engine, seconds)
            found, web, told, doors = list(found), list(web), list(told), list(doors)
            # A tracker may say anything, and nobody of a torrent lives on this house's network.
            people = list({p for peers in told for p in peers or [] if p[1] and self.fits(p[0])})[:40]
            how = list(pool.map(lambda p: greets(p, self.ref), people))
            known, talks, complaint = engine.result()
        out = {
            "names": sum(found), "namesOf": len(found), "web": any(web),
            "trackers": sum(t is not None for t in told), "trackersOf": len(told), "dht": sum(doors), "dhtOf": len(doors),
            "people": len(people), "reached": sum(h > 0 for h in how), "greeted": sum(h == 2 for h in how),
            "engineKnown": known, "engineTalks": talks, "engineError": complaint, "healed": False,
        }
        if complaint and OFF.decode() in complaint:
            out["healed"] = self.heal()
        out["why"] = why(out)
        return out


def free_mb():
    """Memory this machine still has to give, in MB."""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            return next(int(x.split()[1]) // 1024 for x in f if x.startswith("MemAvailable"))
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def why(o):
    if o["healed"]:
        return "healed"
    if o["engineTalks"]:
        return "fine"
    if not o["web"]:
        return "offline"
    if o["namesOf"] and not o["names"]:
        return "names"
    if o["engineError"]:
        return "engine"
    if not o["trackers"] and not o["dht"]:
        return "udp"
    if o["people"] and not o["reached"]:
        return "people"
    if o["people"] and not o["greeted"]:
        return "filtered"
    return "engine" if o["greeted"] else "nobody"
