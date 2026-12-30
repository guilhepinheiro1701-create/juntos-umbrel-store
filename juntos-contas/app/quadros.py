"""The small pictures a player shows while somebody looks for a scene.

A film coming from a torrent is not here to be cut into pictures, so only what
one picture needs is fetched: the file's own index tells where each key frame
is, that frame alone is read, and ffmpeg (in a container with no network, see
quadros.sh) turns it into a small JPEG. They stay in /data/quadros: the second
time, and on every other device of the house, they are simply there.

One picture stands for STEP seconds, the same as one press of the arrow.
"""
import bisect
import http.client
import json
import os
import re
import shutil
import struct
import threading
import time
import urllib.parse
import uuid

STEP = 15
WORKERS = 2
MOST_FRAME = 10 << 20       # a key frame, with what lies between it and the start of its cluster
MOST_INDEX = 48 << 20
KEEP_BYTES = 700 << 20      # on disk, all films together
AHEAD_BYTES = 600 << 20     # what one film may fetch before anybody asks
PLENTY = 60 << 20           # ready ahead of the player before any of that is fetched
HDR_NAME = re.compile(r"\bhdr(?:10)?\b|hdr10|dolby.?vision|\bdv\b", re.I)
NAME = re.compile(r"^([0-9a-f]{40}-\d{1,5})(?:/(\d{1,5})\.jpg)?$")


class Unfit(Exception):
    """A file whose index cannot be read: it plays, without pictures."""


# ---------- reading a piece of the film ----------
class Span:
    """The bytes from one point on, fetched only as far as they are looked at."""

    def __init__(self, ts, path, at, most):
        self.conn = http.client.HTTPConnection(ts.host, ts.port, timeout=25)
        self.at, self.most, self.data, self.over = at, most, b"", False
        self.conn.request("GET", path, headers={"Range": f"bytes={at}-{at + most - 1}"})
        self.res = self.conn.getresponse()
        if self.res.status not in (200, 206) or (self.res.status == 200 and at > 0):
            self.close()
            raise OSError(f"HTTP {self.res.status}")

    def need(self, n):
        """Whether there are n bytes."""
        if n > self.most:
            return False
        if len(self.data) < n:
            parts, have = [self.data], len(self.data)
            while have < n and not self.over:
                chunk = self.res.read1(1 << 18)
                if not chunk:
                    self.over = True
                    break
                parts.append(chunk)
                have += len(chunk)
            self.data = b"".join(parts)
        return len(self.data) >= n

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


# ---------- Matroska ----------
def vint(b, at, keep):
    """A Matroska number: (value, where it ends). keep leaves the length mark, as ids do."""
    first = b[at]
    n = 9 - first.bit_length()
    if n > 8 or at + n > len(b):
        raise Unfit("ebml")
    v = int.from_bytes(b[at:at + n], "big")
    if not keep:
        v &= (1 << 7 * n) - 1
        if v == (1 << 7 * n) - 1:
            v = -1  # length not known
    return v, at + n


def elements(b, at=0, end=None):
    end = len(b) if end is None else end
    while at < end:
        kind, p = vint(b, at, True)
        size, p = vint(b, p, False)
        stop = end if size < 0 else min(p + size, end)
        yield kind, p, stop
        at = stop


def number(b):
    return int.from_bytes(b, "big")


def real(b):
    return struct.unpack(">d" if len(b) == 8 else ">f", b)[0] if len(b) in (4, 8) else 0.0


def el(kind, body):
    k = kind.to_bytes((kind.bit_length() + 7) // 8, "big")
    return k + (len(body) | 1 << 56).to_bytes(8, "big") + body


def matroska(ts, path):
    """Where the key frames are: {duration, frames: [[seconds, where, inside the cluster]], entry, hdr, scale}."""
    with Span(ts, path, 0, 8 << 20) as s:
        s.need(1 << 16)
        _, p, end = next(elements(s.data))
        kind, body = vint(s.data, end, True)
        if kind != 0x18538067:
            raise Unfit("segment")
        _, body = vint(s.data, body, False)
        at, seek, info, tracks, cues = body, {}, None, None, None
        while at - body < 6 << 20 and not (info and tracks and (cues or 0x1C53BB6B in seek)):
            if not s.need(at + 12):
                break
            kind, p = vint(s.data, at, True)
            size, p = vint(s.data, p, False)
            if kind == 0x1F43B675 or size < 0:
                break
            if kind in (0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B):
                if not s.need(p + size):
                    raise Unfit("head")
                part = s.data[p:p + size]
                if kind == 0x114D9B74:
                    for k, a, z in elements(part):
                        if k == 0x4DBB:
                            got = {k2: number(part[a2:z2]) for k2, a2, z2 in elements(part, a, z)}
                            seek[got.get(0x53AB)] = body + got.get(0x53AC, 0)
                elif kind == 0x1549A966:
                    info = part
                elif kind == 0x1654AE6B:
                    tracks = part
                else:
                    cues = part
            at = p + size
    def fetch(where):
        with Span(ts, path, where, MOST_INDEX) as s:
            s.need(12)
            _, p = vint(s.data, 0, True)
            size, p = vint(s.data, p, False)
            if size < 0 or not s.need(p + size):
                raise Unfit("index")
            return s.data[p:p + size]
    if info is None and 0x1549A966 in seek:
        info = fetch(seek[0x1549A966])
    if tracks is None and 0x1654AE6B in seek:
        tracks = fetch(seek[0x1654AE6B])
    if cues is None and 0x1C53BB6B in seek:
        cues = fetch(seek[0x1C53BB6B])
    if not (info and tracks and cues):
        raise Unfit("no index")
    said = {k: info[a:z] for k, a, z in elements(info)}
    scale = number(said.get(0x2AD7B1, b"")) or 1_000_000
    duration = real(said.get(0x4489, b"")) * scale / 1e9
    entry = track = None
    hdr = False
    for k, a, z in elements(tracks):
        if k != 0xAE or entry:
            continue
        got = {k2: (a2, z2) for k2, a2, z2 in elements(tracks, a, z)}
        if number(tracks[slice(*got[0x83])]) != 1:
            continue
        entry, track = tracks[a:z], number(tracks[slice(*got[0xD7])])
        for k2, a2, z2 in elements(tracks, *got[0xE0]) if 0xE0 in got else ():
            if k2 == 0x55B0:
                hdr = any(k3 == 0x55BA and number(tracks[a3:z3]) in (16, 18) for k3, a3, z3 in elements(tracks, a2, z2))
    if not entry:
        raise Unfit("no video")
    frames = []
    for k, a, z in elements(cues):
        if k != 0xBB:
            continue
        t, spot = 0, None
        for k2, a2, z2 in elements(cues, a, z):
            if k2 == 0xB3:
                t = number(cues[a2:z2])
            elif k2 == 0xB7 and spot is None:
                c = {k3: number(cues[a3:z3]) for k3, a3, z3 in elements(cues, a2, z2)}
                if c.get(0xF7) == track:
                    spot = (body + c.get(0xF1, 0), c.get(0xF0, 0))
        if spot:
            frames.append([round(t * scale / 1e9, 3), spot[0], spot[1]])
    return {"kind": "mkv", "duration": duration, "frames": frames, "entry": entry.hex(), "track": track, "hdr": hdr, "scale": scale}


def cluster_frame(ts, path, index, frame):
    """The key frame itself, out of its cluster."""
    t, where, inside = frame
    with Span(ts, path, where, MOST_FRAME) as s:
        if not s.need(12):
            raise OSError("short")
        kind, p = vint(s.data, 0, True)
        if kind != 0x1F43B675:
            raise Unfit("cluster")
        _, start = vint(s.data, p, False)
        base, at = 0, start
        while s.need(at + 12):
            kind, p = vint(s.data, at, True)
            size, p = vint(s.data, p, False)
            if size < 0:
                break
            if kind == 0xE7:
                s.need(p + size)
                base = number(s.data[p:p + size])
                if inside > 0:   # the index says where in the cluster
                    at, inside = start + inside, 0
                    continue
            elif kind in (0xA3, 0xA0):
                if not s.need(p + min(size, 32)):
                    break
                a, z = p, p + size
                if kind == 0xA0:   # a group: the block is one of the things in it
                    if not s.need(z):
                        break
                    a, z = next(((a2, z2) for k2, a2, z2 in elements(s.data, p, z) if k2 == 0xA1), (0, 0))
                if z > a:
                    track, q = vint(s.data, a, False)
                    when = (base + struct.unpack(">h", s.data[q:q + 2])[0]) * index["scale"] / 1e9
                    key = kind == 0xA0 or s.data[q + 2] & 0x80
                    if track == index["track"] and key and when >= t - 0.05:
                        if not s.need(z):
                            break
                        return s.data[q + 3:z]
            elif kind == 0x1F43B675:
                break
            at = p + size
    raise OSError("no frame there")


# ---------- MP4 ----------
def boxes(b, at=0, end=None):
    end = len(b) if end is None else end
    while at + 8 <= end:
        size, kind = struct.unpack(">I4s", b[at:at + 8])
        p = at + 8
        if size == 1:
            size = struct.unpack(">Q", b[p:p + 8])[0]
            p += 8
        size = size or end - at
        if size < p - at:
            return
        yield kind, p, min(at + size, end)
        at += size


def mp4(ts, path, length):
    at, moov = 0, None
    for _ in range(12):
        if at + 16 > length:
            break
        with Span(ts, path, at, MOST_INDEX) as s:
            if not s.need(16):
                break
            size, kind = struct.unpack(">I4s", s.data[:8])
            if size == 1:
                size = struct.unpack(">Q", s.data[8:16])[0]
            size = size or length - at
            if kind == b"moov":
                if not s.need(size):
                    raise Unfit("moov")
                moov = s.data[:size]
                break
            if size < 8:
                raise Unfit("box")
            at += size
    if not moov:
        raise Unfit("no moov")

    def one(where, *names):
        for name in names:
            where = next(((a, z) for k, a, z in boxes(moov, *where) if k == name), None)
            if where is None:
                return None
        return where

    top = one((0, len(moov)), b"moov")
    for k, a, z in boxes(moov, *top):
        if k != b"trak":
            continue
        mdia = one((a, z), b"mdia")
        hd = mdia and one(mdia, b"hdlr")
        if not hd or moov[hd[0] + 8:hd[0] + 12] != b"vide":
            continue
        md = one(mdia, b"mdhd")[0]
        scale, dur = struct.unpack(">IQ", moov[md + 20:md + 32]) if moov[md] else struct.unpack(">II", moov[md + 12:md + 20])
        table = one(mdia, b"minf", b"stbl")
        t = {k2: a2 for k2, a2, _ in boxes(moov, *table)}
        if b"stss" not in t or not scale:
            raise Unfit("no key frames listed")

        def ints(name, skip=4, width="I", per=1):
            p = t[name] + skip
            n = struct.unpack(">I", moov[p:p + 4])[0] * per
            return struct.unpack(f">{n}{width}", moov[p + 4:p + 4 + n * struct.calcsize(width)])

        a2, z2 = one(table, b"stsd")
        coded, p, end = next(boxes(moov, a2 + 8, z2))
        w, h = struct.unpack(">HH", moov[p + 24:p + 28])
        inside = {k3: moov[a3:z3] for k3, a3, z3 in boxes(moov, p + 78, end)}
        codec = next(((c, inside[b]) for b, c in ((b"avcC", b"V_MPEG4/ISO/AVC"), (b"hvcC", b"V_MPEGH/ISO/HEVC"), (b"av1C", b"V_AV1")) if b in inside), None)
        if not codec:
            raise Unfit(coded.decode("latin1"))
        colour = inside.get(b"colr", b"")
        hdr = colour[:4] == b"nclx" and struct.unpack(">H", colour[6:8])[0] in (16, 18)
        entry = el(0xD7, b"\1") + el(0x73C5, b"\1") + el(0x83, b"\1") + el(0x86, codec[0]) + el(0x63A2, codec[1]) + el(0xE0, el(0xB0, w.to_bytes(2, "big")) + el(0xBA, h.to_bytes(2, "big")))
        # When each sample is, how big, and in which chunk.
        same = struct.unpack(">I", moov[t[b"stsz"] + 4:t[b"stsz"] + 8])[0]
        sizes = ints(b"stsz", 8) if not same else None
        spots = ints(b"stco") if b"stco" in t else ints(b"co64", 4, "Q")
        runs = ints(b"stsc", per=3)
        runs = [(runs[i], runs[i + 1]) for i in range(0, len(runs), 3)]
        firsts, first, at_run = [], 1, 0     # the first sample of each chunk
        for c in range(1, len(spots) + 1):
            if at_run + 1 < len(runs) and runs[at_run + 1][0] <= c:
                at_run += 1
            firsts.append(first)
            first += runs[at_run][1]
        clock, stts, when, n = [], ints(b"stts", per=2), 0, 1
        for i in range(0, len(stts), 2):
            clock.append((n, when, stts[i + 1]))
            n += stts[i]
            when += stts[i] * stts[i + 1]
        begins = [c[0] for c in clock]
        frames = []
        for key in ints(b"stss"):
            c = bisect.bisect_right(firsts, key) - 1
            before = range(firsts[c], key)
            n, when, each = clock[bisect.bisect_right(begins, key) - 1]
            size = same or sizes[key - 1]
            frames.append([round((when + (key - n) * each) / scale, 3), spots[c] + (same * len(before) if same else sum(sizes[i - 1] for i in before)), size])
        return {"kind": "mp4", "duration": dur / scale, "frames": frames, "entry": entry.hex(), "track": 1, "hdr": hdr, "scale": 1_000_000}
    raise Unfit("no video")


def alone(index, frame):
    """A Matroska file with this one frame in it, whatever it came in."""
    head = el(0x1A45DFA3, el(0x4286, b"\1") + el(0x42F7, b"\1") + el(0x42F2, b"\4") + el(0x42F3, b"\x08") + el(0x4282, b"matroska") + el(0x4287, b"\4") + el(0x4285, b"\2"))
    block = bytes([0x80 | index["track"]]) if index["track"] < 127 else (index["track"] | 0x4000).to_bytes(2, "big")
    return head + el(0x18538067, el(0x1549A966, el(0x2AD7B1, (1_000_000).to_bytes(3, "big"))) + el(0x1654AE6B, el(0xAE, bytes.fromhex(index["entry"]))) +
                     el(0x1F43B675, el(0xE7, b"\0") + el(0xA3, block + b"\0\0\x80" + frame)))


# ---------- ffmpeg, next door ----------
class Maker:
    """Hands ffmpeg's container one file at a time through a shared folder and a named pipe."""

    def __init__(self, folder):
        self.folder = folder

    def ready(self):
        try:
            os.close(os.open(os.path.join(self.folder, "fila"), os.O_WRONLY | os.O_NONBLOCK))
            return True
        except OSError:
            return False

    def make(self, data, hdr):
        name = uuid.uuid4().hex
        there = lambda end: os.path.join(self.folder, name + end)
        with open(there(".mkv"), "wb") as f:
            f.write(data)
        try:
            pipe = os.open(os.path.join(self.folder, "fila"), os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(pipe, f"{name} {int(hdr)}\n".encode())
            finally:
                os.close(pipe)
            until = time.monotonic() + 20
            while time.monotonic() < until:
                if os.path.exists(there(".fim")):
                    try:
                        with open(there(".jpg"), "rb") as f:
                            got = f.read()
                        return got if got[:2] == b"\xff\xd8" else None
                    except OSError:
                        return None
                time.sleep(0.015)
            return None
        finally:
            for end in (".mkv", ".jpg", ".fim"):
                try:
                    os.remove(there(end))
                except OSError:
                    pass


class Film:
    def __init__(self, key, link, index):
        self.key, self.link, self.number = key, link, index
        self.path = self.index = None
        self.state = "new"             # new, ready, none
        self.have, self.bad, self.doing = set(), {}, set()
        self.wants, self.focus = {}, 0
        self.at, self.calm, self.used, self.spent = 0, 0.0, time.monotonic(), 0
        self.size = self.cost = 0

    def count(self):
        return int(self.index["duration"] // STEP) + 1 if self.index else 0

    def frame(self, n):
        """The key frame nearest to picture n."""
        i = bisect.bisect_left(self.times, n * STEP)
        near = [k for k in (i - 1, i) if 0 <= k < len(self.times)]
        return min(near, key=lambda k: abs(self.times[k] - n * STEP))

    def ready(self, index):
        self.index = index
        self.times = [f[0] for f in index["frames"]]
        self.state = "ready"


class Quadros:
    def __init__(self, torrents, folder, maker=None, log=lambda s: None):
        self.ts, self.folder, self.log = torrents, folder, log
        self.maker = maker or Maker(os.path.join(folder, "oficina"))
        self.cond, self.films, self.running = threading.Condition(), {}, 0
        os.makedirs(self.maker.folder, exist_ok=True)

    def dir(self, key):
        return os.path.join(self.folder, key)

    # ---------- what the player asks ----------
    def open(self, link, index, at=0.0, calm=False):
        """Says how many pictures there are and which are here; asked again now and then, it is also how a player says it has plenty in hand."""
        ref = re.search(r"btih:([0-9a-fA-F]{40})", link) or re.fullmatch(r"([0-9a-fA-F]{40})", link)
        if not ref or not 0 < index < 100_000:
            raise ValueError("link")
        key = f"{ref.group(1).lower()}-{index}"
        with self.cond:
            film = self.films.get(key)
            if film is None or (film.state == "none" and time.monotonic() - film.used > 600):
                if len(self.films) >= 60:
                    del self.films[min(self.films, key=lambda k: self.films[k].used)]
                film = self.films[key] = Film(key, link, index)
                threading.Thread(target=self.study, args=(film,), daemon=True).start()
            film.used = time.monotonic()
            film.at = int(max(at, 0) // STEP)
            film.calm = film.used + 14 if calm else 0
            self.hire()
            self.cond.notify_all()
            if film.state != "ready":
                return {"key": key, "state": film.state}
            return {"key": key, "state": "ready", "step": STEP, "count": film.count(), "have": self.runs(film.have)}

    @staticmethod
    def runs(have):
        """1,2,3,7 as [1,3,7,1]: where each run begins and how long it is."""
        out = []
        for n in sorted(have):
            if out and out[-2] + out[-1] == n:
                out[-1] += 1
            else:
                out += [n, 1]
        return out

    def picture(self, key, n, focus=None, wait=12.0):
        film = self.films.get(key)
        if film is None or film.state != "ready" or not 0 <= n < film.count():
            return None
        until = time.monotonic() + wait
        with self.cond:
            film.used = time.monotonic()
            if focus is not None:
                film.focus = focus
            while n not in film.have:
                left = until - time.monotonic()
                if left <= 0 or film.bad.get(n, 0) >= 2 or film.state != "ready":
                    return None
                film.wants[n] = until
                self.hire()
                self.cond.notify_all()
                self.cond.wait(min(left, 1.0))
        try:
            with open(os.path.join(self.dir(key), f"{n}.jpg"), "rb") as f:
                return f.read()
        except OSError:
            with self.cond:
                film.have.discard(n)
            return None

    # ---------- making them ----------
    def study(self, film):
        try:
            release = {"hash": film.key[:40], "trackers": self.trackers(film.link)}
            files = self.ts.files(release, time.monotonic() + 40, lambda: False)
            file = next((f for f in files if f["id"] == film.number), None)
            if not file:
                raise OSError("no such file")
            film.size = file["length"]
            film.path = self.ts.path(self.ts.link(release), file["path"].rsplit("/", 1)[-1], index=film.number, play=True)
            saved = os.path.join(self.dir(film.key), "indice.json")
            try:
                with open(saved, encoding="utf-8") as f:
                    index = json.load(f)
                os.utime(self.dir(film.key))
            except (OSError, ValueError):
                if not self.maker.ready():
                    raise Unfit("no ffmpeg")
                index = self.read(film)
                if index["duration"] < 60 or len(index["frames"]) < max(3, index["duration"] / 120):
                    raise Unfit("too few")
                index["hdr"] = index["hdr"] or bool(HDR_NAME.search(file["path"]))
                os.makedirs(self.dir(film.key), exist_ok=True)
                with open(saved, "w", encoding="utf-8") as f:
                    json.dump(index, f, separators=(",", ":"))
                self.tidy()
            here = {int(n[:-4]) for n in os.listdir(self.dir(film.key)) if n.endswith(".jpg") and n[:-4].isdigit()}
            with self.cond:
                film.have = here
                film.ready(index)
                self.hire()
                self.cond.notify_all()
        except (Unfit, OSError, ValueError, KeyError, IndexError, StopIteration, TypeError, struct.error, http.client.HTTPException) as exc:
            self.log(f"quadros: {film.key[:8]} sem quadros: {exc!r}")
            with self.cond:
                film.state = "none"
                self.cond.notify_all()

    @staticmethod
    def trackers(link):
        got = [urllib.parse.unquote(t) for t in re.findall(r"[?&]tr=([^&]+)", link)]
        return [t for t in got if re.match(r"^(?:udp|https?)://[\w.:/-]+$", t)][:12]

    def read(self, film):
        with Span(self.ts, film.path, 0, 1 << 16) as s:
            s.need(16)
            head = s.data[:16]
        if head[:4] == b"\x1aE\xdf\xa3":
            return matroska(self.ts, film.path)
        if head[4:8] in (b"ftyp", b"moov", b"free", b"skip", b"wide", b"mdat"):
            return mp4(self.ts, film.path, film.size)
        raise Unfit("container")

    def hire(self):
        """Called with the lock held."""
        while self.running < WORKERS:
            self.running += 1
            threading.Thread(target=self.work, daemon=True).start()

    def ahead(self, film):
        """What to fetch before anybody asks: around where it plays, which is in hand anyway, then ever closer landmarks."""
        near = [film.at + d for d in (0, 1, -1, 2, -2, 3, 4, -3, 5, -4, 6, -5, -6)]
        for n in near:
            yield n, True
        for step in (64, 32, 16, 8, 4):
            for n in range(0, film.count(), step):
                yield n, False

    def next(self):
        """The most wanted picture; called with the lock held."""
        now = time.monotonic()
        asked = sorted((f for f in self.films.values() if f.state == "ready" and f.wants), key=lambda f: -f.used)
        for f in asked:
            f.wants = {n: t for n, t in f.wants.items() if t > now and n not in f.have}
            free = [n for n in f.wants if n not in f.doing]
            if free:
                return f, min(free, key=lambda n: abs(n - f.focus))
        if any(f.doing for f in self.films.values()):
            return None   # what nobody asked for goes one at a time
        piece = lambda f: min(max(f.size / 1200, 1 << 20), 16 << 20)
        for f in sorted((f for f in self.films.values() if f.state == "ready" and f.calm > now), key=lambda f: -f.used):
            for n, cheap in self.ahead(f):
                if 0 <= n < f.count() and n not in f.have and n not in f.bad and (cheap or f.spent + piece(f) < AHEAD_BYTES):
                    f.cost = 0 if cheap else piece(f)
                    f.spent += f.cost
                    return f, n
        return None

    def work(self):
        idle = time.monotonic()
        while True:
            with self.cond:
                job = self.next()
                if job is None:
                    if time.monotonic() - idle > 20:
                        self.running -= 1
                        return
                    self.cond.wait(1.0)
                    continue
                film, n = job
                film.doing.add(n)
            ok = False
            if film.calm and n not in film.wants and not self.plenty(film):
                # The film itself comes first: what the player has in hand says nothing of what the people sending can keep up.
                with self.cond:
                    film.doing.discard(n)
                    film.calm, film.spent = 0, film.spent - film.cost
                continue
            try:
                ok = self.one(film, n)
            except (Unfit, OSError, ValueError, IndexError, struct.error, http.client.HTTPException) as exc:
                self.log(f"quadros: {film.key[:8]} {n}: {exc!r}")
            with self.cond:
                film.doing.discard(n)
                if ok:
                    film.wants.pop(n, None)
                    film.have.add(n)
                else:
                    film.bad[n] = film.bad.get(n, 0) + 1
                self.cond.notify_all()
            idle = time.monotonic()

    def plenty(self, film):
        ready = getattr(self.ts, "ahead", lambda ref: None)(film.key[:40])
        return ready is None or ready >= min(PLENTY, film.size // 20)

    def one(self, film, n):
        k = film.frame(n)
        # Key frames may be further apart than the pictures: then two pictures are the same one.
        for other in (n - 1, n + 1):
            if other in film.have and film.frame(other) == k:
                shutil.copyfile(os.path.join(self.dir(film.key), f"{other}.jpg"), os.path.join(self.dir(film.key), f"{n}.jpg"))
                return True
        frame = film.index["frames"][k]
        if film.index["kind"] == "mkv":
            data = cluster_frame(self.ts, film.path, film.index, frame)
        else:
            if frame[2] > MOST_FRAME:
                return False
            with Span(self.ts, film.path, frame[1], frame[2]) as s:
                if not s.need(frame[2]):
                    return False
                data = s.data[:frame[2]]
        jpg = self.maker.make(alone(film.index, data), film.index["hdr"])
        if not jpg:
            return False
        part = os.path.join(self.dir(film.key), f"{n}.{threading.get_ident()}")
        with open(part, "wb") as f:
            f.write(jpg)
        os.replace(part, os.path.join(self.dir(film.key), f"{n}.jpg"))
        return True

    def tidy(self):
        """The films nobody opened for longest make room."""
        all_ = []
        for name in os.listdir(self.folder):
            if NAME.match(name):
                d = self.dir(name)
                all_.append((os.path.getmtime(d), sum(e.stat().st_size for e in os.scandir(d)), name))
        total = sum(a[1] for a in all_)
        for _, size, name in sorted(all_):
            if total < KEEP_BYTES:
                break
            if name in self.films and time.monotonic() - self.films[name].used < 3600:
                continue
            shutil.rmtree(self.dir(name), ignore_errors=True)
            self.films.pop(name, None)
            total -= size
