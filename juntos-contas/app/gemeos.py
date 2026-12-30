"""The same file in more than one torrent, used as one.

People publish the same film again and again: another name, another tracker,
the very same bytes. Each of those torrents has people of its own. A reader
that runs dry here goes on from a twin, at the byte where it was, and the
player never knows. And when each comes slower than would do, they take turns:
while one is read, the other is already fetching a stretch further on, so that
their speeds add up. Same idea as BiglyBT's swarm merging.

Twins are found by their exact size, as the devices ask what is inside each
torrent, and looked for among the search results when the first one is slow. A
size is not a proof, so before a byte of a twin is passed on, what it says
of the last bytes already sent has to be the same as what was sent.
"""
import http.client
import re
import select
import socket
import threading
import time
import urllib.parse

REF = re.compile(r"(?:btih:)?([0-9a-fA-F]{40})")
OVERLAP = 64 << 10        # what a twin has to know by heart
SMALLEST = 50 << 20       # below this two files may well share a size by chance
PATIENCE = 2.5            # seconds without a byte before the twins are asked
AGAIN = 6.0
LOOK = 4.0                # seconds over which the speed is judged
STRETCH = 4 << 20         # how far ahead the other one works, at least
HEADWAY = 3.0             # and in seconds of work
PROBE = 3.0               # seconds between looks at who is faster
MEMORY = 4 << 20          # of what was sent, to check the others by


def ref_of(link):
    m = REF.search(link or "")
    return m.group(1).lower() if m else None


class Twins:
    def __init__(self):
        self.lock, self.sizes, self.files = threading.Lock(), {}, {}

    def learn(self, link, stats):
        """What a torrent has inside, as TorrServer tells it."""
        ref = ref_of(link)
        if not ref or not isinstance(stats, list):
            return
        with self.lock:
            if len(self.files) > 5000:
                self.sizes.clear()
                self.files.clear()
            for f in stats:
                size, number = f.get("length") or 0, f.get("id")
                if size < SMALLEST or not isinstance(number, int):
                    continue
                self.files[(ref, number)] = size
                self.sizes.setdefault(size, {})[(ref, number)] = link

    def size(self, link, number):
        with self.lock:
            return self.files.get((ref_of(link), number))

    def of(self, link, number):
        """Where else this file is: [(link, number)]."""
        with self.lock:
            me = (ref_of(link), number)
            size = self.files.get(me)
            return [(l, k[1]) for k, l in self.sizes.get(size, {}).items() if k[0] != me[0]][:3]


class Stream:
    """One request to TorrServer, read as it comes."""

    def __init__(self, link, at, conn, sock, res=None):
        self.link, self.ref, self.at = link, ref_of(link), at
        self.conn, self.sock, self.res = conn, sock, res

    @classmethod
    def ask(cls, host, port, link, number, at, end):
        conn = http.client.HTTPConnection(host, port, timeout=120)
        conn.request("GET", f"/stream/x?link={urllib.parse.quote(link, safe='')}&index={number}&play", headers={"Range": f"bytes={at}-{end}"})
        return cls(link, at, conn, conn.sock)

    def read(self):
        """What there is, called once the socket has something: b"" at the end, None when it was not the film yet."""
        try:
            if self.res is None:
                self.res = self.conn.getresponse()
                if self.res.status != 206:
                    return b""
                # The answer may have come before its first bytes, or have them in hand, where no poll sees them.
                self.sock.settimeout(0)
                ready = self.res.fp.peek(1)
                self.sock.settimeout(120)
                if not ready:
                    return None
            data = self.res.read1(1 << 18)
        except (OSError, ValueError, http.client.HTTPException):
            return b""
        self.at += len(data)
        return data

    def let_go(self):
        """Wakes whoever is reading it."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Blind:
    """What TorrServer knows of each torrent, for when there is nobody to ask."""

    def ahead(self, ref):
        """Bytes ready from where it is being read."""

    def speed(self, ref):
        """Bytes a second coming from its people."""

    def grain(self, ref):
        """The size of its pieces."""


class Merged:
    """
    The body of an answer, from whoever has the next byte. It begins as the
    plain answer [first]; getheader and read1 are all the relay asks of it.
    """

    def __init__(self, twins, host, port, number, first, end, log=lambda s: None, enough=0, eyes=Blind(), seek=None):
        self.twins, self.host, self.port, self.end, self.log = twins, host, port, end, log
        self.enough, self.eyes = enough, eyes          # bytes a second
        self.seek = seek                               # looks for more twins, by itself, once this one proves too little
        self.home = (first.link, number)
        self.now, self.at, self.getheader = first, first.at, first.res.getheader
        first.number, self.cut = number, False         # cut: asked only up to the meeting point
        self.paces = {}                                # what each was seen to do, and when
        self.right = {first.ref: 2}                    # how many times each proved to be the same file
        self.lead, self.meet = None, 0                 # the one at work further on, and where it may take over
        self.bad, self.tail, self.asked, self.probed, self.swaps = set(), bytearray(), 0.0, 0.0, 0
        self.fresh, self.gone, self.lock = True, False, threading.Lock()
        self.begun, self.waited, self.came, self.slow, self.rate = time.monotonic(), 0.0, 0, False, 0

    def sent(self, data):
        self.at += len(data)
        self.tail += data
        if len(self.tail) > 2 * MEMORY:
            del self.tail[:-MEMORY]
        return data

    def judge(self, waited, n):
        """Slow is when it is this side that waits, and what comes is not enough. A full player is not slow."""
        self.waited += waited
        self.came += n
        spent = time.monotonic() - self.begun
        if spent >= LOOK:
            self.rate = self.came / spent
            self.slow = self.waited > spent * 0.6 and self.came < self.enough * spent
            self.begun, self.waited, self.came = time.monotonic(), 0.0, 0

    def drop_lead(self):
        if self.lead:
            self.lead.conn.close()
        self.lead = None

    def call(self, meet, who=None):
        """Puts another one to work, to take over at [meet]. It begins a little before, at bytes that will be known by then."""
        self.asked = self.probed = time.monotonic()
        self.drop_lead()
        if self.seek:
            threading.Thread(target=self.seek, args=self.home, daemon=True).start()
            self.seek = None
        if meet >= self.end or meet - OVERLAP < self.at - len(self.tail):
            return
        all_ = [self.home] + self.twins.of(*self.home)
        # In turns, so that a third one has its chance too.
        k = next((i for i, (link, _) in enumerate(all_) if ref_of(link) == self.now.ref), 0)
        for link, number in all_[k + 1:] + all_[:k]:
            ref = ref_of(link)
            if ref in self.bad or (who and ref != who) or (meet > self.at and self.crawls(ref)):
                continue
            grain, at = self.eyes.grain(ref), meet
            if grain and at > self.at:
                at = -(-at // grain) * grain    # a piece begun halfway is a piece fetched twice
            with self.lock:
                if self.gone:
                    return
                try:
                    # One that got it right twice is known to be the same.
                    self.lead, self.meet = self.ask(link, number, at - (0 if self.right.get(ref, 0) >= 2 else OVERLAP), self.end), at
                except (OSError, http.client.HTTPException):
                    continue
            if self.slow and at < self.end:
                self.renew(at - 1)
            return
        if len(all_) == 1:
            self.asked -= AGAIN * 2 / 3   # they are being looked for: soon there may be one

    def ask(self, link, number, at, end):
        got = Stream.ask(self.host, self.port, link, number, at, end)
        got.number = number
        return got

    def renew(self, end):
        """
        Asks the one being read again, up to [end] and no further: TorrServer
        goes on fetching the piece a reader waits for even after the reader
        left, so one that stops past the meeting point does the other's work.
        """
        with self.lock:
            if self.gone:
                return False
            try:
                fresh = self.ask(self.now.link, self.now.number, self.at, end)
            except (OSError, http.client.HTTPException):
                return False
            self.now.conn.close()
            self.now, self.cut = fresh, end < self.end
        return True

    def look(self, *refs):
        for ref in refs:
            speed = self.eyes.speed(ref)
            if speed is not None:
                self.paces[ref] = speed, time.monotonic()
        return [self.paces.get(ref, (None, 0))[0] for ref in refs]

    def crawls(self, ref):
        """Next to the one being read it is so slow that its stretch would be waited for."""
        speed, when = self.paces.get(ref, (None, 0))
        return speed is not None and time.monotonic() - when < 60 and speed < self.paces.get(self.now.ref, (0, 0))[0] / 4

    def further(self, ref):
        """How far on the next one starts: past what this one has ready, and past the piece it is busy with."""
        # What its people bring, and not what came just now, which may have been waiting.
        speed = self.paces.get(ref, (None, 0))[0] or self.rate
        return self.at + (self.eyes.ahead(ref) or 0) + max(min(int(speed * HEADWAY), STRETCH * 8), STRETCH, self.eyes.grain(ref) or 0)

    def probe(self):
        """The one at work further on may turn out the better of the two: then it is wanted here, now. What it did there stays done."""
        self.probed = time.monotonic()
        mine, its = self.look(self.now.ref, self.lead.ref)
        if mine is not None and its and its > 2 * mine and (self.meet - self.at) > 3 * max(self.rate, 1):
            self.call(self.at, self.lead.ref)

    def hop(self):
        """Reads the lead, now that its place has come. What is new in it, b"" while it is still on known bytes, None when it is of no use."""
        data = self.lead.read()
        if data is None:
            return b""
        start = self.lead.at - len(data)
        back = self.at - start                  # how much of what was sent it begins with
        old = data[:max(back, 0)]
        known = len(self.tail) - back
        if not data or known < 0 or old != self.tail[known:known + len(old)]:
            if data and known >= 0:
                self.bad.add(self.lead.ref)
                self.log(f"gemeos: {self.lead.ref[:8]} tem o mesmo tamanho e outro conteudo")
            self.drop_lead()
            return None
        if len(data) == len(old):
            return b""
        if not self.swaps:
            self.log(f"gemeos: {self.now.ref[:8]} vem devagar, soma com {self.lead.ref[:8]}")
        self.right[self.lead.ref] = self.right.get(self.lead.ref, 0) + 1
        self.look(self.now.ref, self.lead.ref)
        before, self.now, self.lead, self.swaps, self.cut = self.now, self.lead, None, self.swaps + 1, False
        before.conn.close()
        self.sent(data[len(old):])
        # And the other goes on to what comes after all this one has ready.
        self.call(self.further(self.now.ref))
        return data[len(old):]

    def read1(self, _=0):
        # The first bytes may already be inside the response, where no poll sees them.
        if self.fresh:
            self.fresh = False
            return self.sent(self.now.read())
        since, alive = time.monotonic(), self.now.sock.fileno() >= 0
        while not self.gone and self.at <= self.end:
            t = time.monotonic()
            idle = t - since
            here = self.lead is not None and self.at >= self.meet
            if here and t - self.asked > AGAIN and self.at - self.lead.at > OVERLAP and alive and idle < PATIENCE:
                # Side by side, and no faster than this one: it does more good further on.
                self.call(self.further(self.now.ref), self.lead.ref)
                continue
            if (idle > PATIENCE or not alive) and not here and t - self.asked > (AGAIN if alive else 0.5):
                self.call(self.at)
                continue
            if self.slow and not self.lead and t - self.asked > AGAIN:
                self.call(self.further(self.now.ref))
                continue
            if self.lead and not here and t - self.probed > PROBE:
                self.probe()
                continue
            if not alive and self.cut and (not self.lead or idle > PATIENCE):
                # It did its part and the other one is not there: it goes on by itself.
                alive = self.renew(self.end)
            socks = ([self.now.sock] if alive else []) + ([self.lead.sock] if here else [])
            if not socks:
                if not alive and not self.twins.of(*self.home) or idle > 30:
                    break
                time.sleep(0.05)
                continue
            ready = select.select(socks, [], [], 0.3)[0]
            if here and self.lead.sock in ready:
                data = self.hop()
                if data:
                    return data
                if self.now.sock not in ready:
                    continue
            if alive and self.now.sock in ready:
                data = self.now.read()
                if data is None:
                    continue
                if not data:
                    alive = False
                    self.now.conn.close()
                    continue
                self.judge(time.monotonic() - since, len(data))
                return self.sent(data)
        return b""

    def shutdown(self, _how=None):
        """The player let go."""
        with self.lock:
            self.gone = True
            for s in filter(None, (self.now, self.lead)):
                s.let_go()

    def close(self):
        self.shutdown()
        for s in filter(None, (self.now, self.lead)):
            s.conn.close()
