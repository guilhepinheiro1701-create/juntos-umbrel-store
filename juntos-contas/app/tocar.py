"""Choosing what to play, for devices too simple to do it themselves.

The phone and the Android TV run this race on their own; a Samsung, a Roku or a
Switch asks here and gets one address that is already sending video. Same rules
as Starter.kt and Sources.kt of the Android app.
"""
import hashlib
import http.client
import json
import math
import re
import threading
import time
import urllib.parse
import urllib.request

PORTUGUESE = re.compile(r"dublad|nacional|pt-?br|portugu|🇧🇷", re.I)
DUAL = re.compile(r"\bdual\b|\bdub\b", re.I)
FOREIGN = re.compile(r"hindi|tamil|telugu|japan|\bjap\b|korean|\bkor\b|chinese|russian|\brus\b|\bita\b|italian|french|german|"
                     r"spanish|castellano|latino|🇮🇳|🇷🇺|🇮🇹|🇫🇷|🇩🇪|🇪🇸|🇲🇽|🇯🇵", re.I)
ANIME = re.compile(r"anime|subsplease", re.I)
JUNK = re.compile(r"\b(?:hd-?cam|cam-?rip|cam|hd-?ts|telesync|telecine|hd-?tc|ts-?rip|screener|dvdscr|trailer)\b", re.I)
VIDEO = re.compile(r"\.(mkv|mp4|m4v|avi|mov|webm|ts|m2ts|wmv|mpg)$", re.I)
QUALITIES = ((4, "4K", re.compile(r"2160p|\b4k\b|uhd", re.I)), (3, "1080p", re.compile(r"1080p|fhd", re.I)),
             (2, "720p", re.compile(r"720p|\bhd\b", re.I)), (1, "480p", re.compile(r"480p|\bsd\b|dvdrip", re.I)))
TRACKER = re.compile(r"^(?:udp|https?)://[\w.:/-]+$")

# The languages a release says it has. Same list as Sources.kt.
LANGUAGES = (
    ("en", re.compile(r"🇬🇧|🇺🇸|\b(?:english|eng)\b(?![ ._-]*subs?)", re.I)), ("es", re.compile(r"🇪🇸|🇲🇽|\b(?:spanish|castellano|latino|espa[nñ]ol)\b", re.I)),
    ("fr", re.compile(r"🇫🇷|\b(?:true)?french\b|\bvff\b", re.I)), ("it", re.compile(r"🇮🇹|\bitalian\b|\bita\b", re.I)),
    ("de", re.compile(r"🇩🇪|\bgerman\b", re.I)), ("ja", re.compile(r"🇯🇵|\bjapanese\b|\bjap\b", re.I)), ("ko", re.compile(r"🇰🇷|\bkorean\b|\bkor\b", re.I)),
    ("zh", re.compile(r"🇨🇳|🇹🇼|\bchinese\b", re.I)), ("hi", re.compile(r"🇮🇳|\b(?:hindi|tamil|telugu)\b", re.I)), ("ru", re.compile(r"🇷🇺|\brussian\b|\brus\b", re.I)),
)
NAMED = re.compile(r"^.*?\b(?:(?:19|20)\d\d|S\d\d?(?:E\d+)?)\b", re.I)


def beyond(text):
    """What comes after the year or the episode of each line: before it stands the title, and "The Italian Job" is not in Italian."""
    return "\n".join(NAMED.sub("", line) for line in text.split("\n"))


def languages(text, dubbed):
    said = beyond(text)
    return (["pt"] if dubbed else []) + [k for k, rx in LANGUAGES if rx.search(said)]


# What each device cannot open, by what release names say. A film that plays silent is no film.
NO_DTS = re.compile(r"\bdts\b|dts-?hd|dts-?x|truehd", re.I)
CANNOT = {
    "samsung": (NO_DTS, re.compile(r"\bavi\b|xvid|divx|\bwmv\b", re.I)),
    "roku": (NO_DTS, re.compile(r"\bavi\b|xvid|divx|\bwmv\b|\bwebm\b|dolby.?vision|\bdv\b", re.I)),
    # A browser: no Dolby, and on many computers no HEVC.
    "web": (NO_DTS, re.compile(r"x265|h\.?265|hevc|\be?ac-?3\b|\bdd[p+]?[ .]?[257]\.[01]|\bddp\b|atmos|\bavi\b|xvid|divx|\bwmv\b", re.I)),
    "switch": (re.compile(r"\bav1\b|2160p|\b4k\b|\buhd\b", re.I),),
}
FILES = {"web": (".mp4", ".m4v", ".webm", ".mkv", ".mov"), "samsung": (".mkv", ".mp4", ".m4v", ".mov", ".ts", ".m2ts", ".webm"), "roku": (".mkv", ".mp4", ".m4v", ".mov")}

RUNNERS = 12
LANES = 4
RACE_SECONDS = 25
HEAD = 192 * 1024
TASTE = 2_500_000
ENOUGH = 1.4


SEEDS = re.compile(r"👤\s*(\d+)")
SIZE = re.compile(r"💾\s*([\d.,]+)\s*([KMGT])i?B", re.I)


def said_size(text):
    """The size a source writes in words, "💾 2.9 GB"."""
    m = SIZE.search(text)
    try:
        return int(float(m.group(1).replace(",", ".")) * 1024 ** (" KMGT".index(m.group(2).upper()))) if m else None
    except ValueError:
        return None


def number(v):
    return int(v) if isinstance(v, (int, float)) and v >= 0 else None


def read(raw):
    """A source's answer as something that can be compared."""
    title = raw.get("title") or raw.get("description") or ""
    name = (raw.get("behaviorHints") or {}).get("filename") or ""
    everything = "\n".join((raw.get("name") or "", title, name))
    # Most addons say these two only in their text, some in the description.
    words = f"{title}\n{raw.get('description') or ''}"
    seeds, size = number(raw.get("seeders")), number(raw.get("size")) or number((raw.get("behaviorHints") or {}).get("videoSize")) or said_size(words)
    if seeds is None and SEEDS.search(words):
        seeds = int(SEEDS.search(words).group(1))
    rank, quality = next(((r, q) for r, q, rx in QUALITIES if rx.search(everything)), (0, "SD"))
    sources = [s[8:] for s in raw.get("sources") or [] if isinstance(s, str) and s.startswith("tracker:")]
    return {
        "hash": raw.get("infoHash"), "url": raw.get("url"), "index": raw.get("fileIdx"), "file": name, "text": everything,
        "title": (name or title.split("\n")[0])[:160], "rank": rank, "quality": quality, "seeders": seeds,
        "size": size, "junk": bool(JUNK.search(everything)), "trackers": [t for t in sources if TRACKER.match(t)][:16],
        "dubbed": bool(PORTUGUESE.search(everything) or (DUAL.search(everything) and not FOREIGN.search(beyond(everything)) and not ANIME.search(everything))),
    }


def key(o):
    return o["hash"] or o["url"]


def pick_of(o):
    """A short name for one release. Not its address, which may hold somebody's key."""
    return hashlib.sha256(f"{key(o)}:{o['index']}".encode()).hexdigest()[:16]


def offered(streams, want, dubbed, quality, device, light):
    """Every release this device can open, best first, for a person to choose from."""
    movie, best = want["type"] == "movie", {}
    got = [o for o in map(read, streams) if key(o) and (o["seeders"] is None or o["seeders"] > 0)]
    # Two sources tell of one torrent, and only one of them says which file it is: to a person that is one release.
    files = {}
    for o in got:
        if o["hash"] and o["index"] is not None:
            files.setdefault(o["hash"], set()).add(o["index"])
    for o in got:
        if o["hash"] and o["index"] is None and len(files.get(o["hash"], ())) == 1:
            twin = next(t for t in got if t["hash"] == o["hash"] and t["index"] is not None)
            twin["dubbed"], twin["seeders"] = twin["dubbed"] or o["dubbed"], max(twin["seeders"] or 0, o["seeders"] or 0) or None
            o["junk"] = True
    for o in sorted(got, key=lambda o: -score(o, dubbed, quality, device, movie) - lightness(o, light, movie)):
        if not o["junk"] and not any(rx.search(o["text"]) for rx in CANNOT.get(device, ())):
            best.setdefault(pick_of(o), o)
    return [{"pick": k, "title": o["title"], "quality": o["quality"], "dubbed": o["dubbed"], "languages": languages(o["text"], o["dubbed"]),
             "size": o["size"] if movie or o["index"] is not None or not o["hash"] else None, "seeders": o["seeders"]} for k, o in list(best.items())[:150]]


def alike(streams, ref, size):
    """Other torrents that may hold the very same file: they say the same size, give or take how it was rounded."""
    got = [o for o in map(read, streams) if o["hash"] and o["hash"].lower() != ref and o["size"] and abs(o["size"] - size) < size * 0.02 and o["seeders"] != 0]
    return sorted({o["hash"]: o for o in got}.values(), key=lambda o: -(o["seeders"] or 0))[:6]


def score(o, dubbed, quality, device, movie, failed=()):
    s = 90.0 if dubbed and o["dubbed"] else 0.0
    if o["junk"]:
        s -= 150
    q = o["rank"]
    s += q * 20 if q <= quality else quality * 20 - (q - quality) * 25
    seeds = o["seeders"] if o["seeders"] is not None else (60 if not o["hash"] else 8)
    s += 12 * math.log(1 + min(max(seeds, 0), 500))
    if seeds < 3 and o["hash"]:
        s -= 25
    if o["size"]:
        gb = o["size"] / 1e9
        s -= (25 if q >= 2 and gb < 0.3 else 0) + (15 if gb > 25 else 0) + (25 if gb > 60 else 0)
    if re.search(r"\bav1\b", o["text"], re.I):
        s -= 10
    if re.search(r"x265|h\.?265|hevc", o["text"], re.I):
        s -= 3
    if not o["hash"]:
        s += 10
    elif o["title"].strip().lower().endswith(".mp4"):
        s -= 6
    s -= 200 * sum(1 for rx in CANNOT.get(device, ()) if rx.search(o["text"]))
    if key(o) in failed:
        s -= 400
    return s


# Megabits a second at which a modern release still looks right, sound included, from SD to 4K.
LIGHT = (0.9, 1.0, 1.7, 2.9, 7.0)


def lightness(o, light, movie):
    """For a download: a release already made small comes sooner and takes less room; too small falls apart."""
    if light <= 0 or not o["size"] or (not movie and o["hash"] and o["index"] is None):  # a whole season tells nothing
        return 0.0
    times = math.log2(o["size"] / (LIGHT[o["rank"]] * 1e6 / 8 * (6600 if movie else 2700)))
    modern = 9.0 if re.search(r"x265|h\.?265|hevc", o["text"], re.I) else 0.0
    return modern - (min(times * (16 if light == 2 else 11), 45.0) if times > 0 else 20.0 if times < -1.6 else 0.0)


def is_video(h):
    if len(h) < 16:
        return False
    return (h[:4] == b"\x1aE\xdf\xa3" or h[4:8] in (b"ftyp", b"styp", b"moov", b"mdat", b"free", b"skip", b"wide")
            or (h[:4] == b"RIFF" and h[8:12] == b"AVI ") or h[:3] == b"FLV"
            or (len(h) > 376 and h[0] == h[188] == h[376] == 0x47) or h[:4] == b"\0\0\1\xba" or h[:7] == b"#EXTM3U")


def choose(files, name, index, season, episode):
    """The file to play among a torrent's: by name, by episode, then the biggest."""
    if len(files) == 1:
        return files[0]
    base = lambda f: f["path"].rsplit("/", 1)[-1]
    for f in files:
        if name and name in (f["path"], base(f)):
            return f
    videos = [f for f in files if VIDEO.search(f["path"])] or files
    if season and episode:
        for rx in (rf"(s0*{season}[ ._-]?e0*{episode}(?!\d))|(\b0*{season}x0*{episode}(?!\d))", rf"(?:ep?|epis[oó]dio)[ ._-]?0*{episode}(?!\d)"):
            for f in videos:
                if re.search(rx, base(f), re.I):
                    return f
    biggest = max(videos, key=lambda f: f["length"])
    if index is not None:
        for f in videos:
            if f["id"] == index + 1 and f["length"] > biggest["length"] / 2:
                return f
    return biggest


class Torrents:
    """TorrServer, as far as the race needs it."""

    def __init__(self, host, port, learn=lambda link, stats: None, refused=lambda status, body: None):
        self.host, self.port, self.known, self.learn, self.refused = host, port, {}, learn, refused
        self.grains = {}

    def path(self, link, name="", **more):
        q = "&".join([f"link={urllib.parse.quote(link, safe='')}"] + [k if v is True else f"{k}={v}" for k, v in more.items()])
        return f"/stream/{urllib.parse.quote(name, safe='')}?{q}"

    def link(self, o):
        return f"magnet:?xt=urn:btih:{o['hash']}" + "".join("&tr=" + urllib.parse.quote(t, safe="") for t in o["trackers"])

    def files(self, o, until, stop):
        while time.monotonic() < until and not stop():
            if o["hash"] in self.known:
                return self.known[o["hash"]]
            conn = http.client.HTTPConnection(self.host, self.port, timeout=8)
            try:
                conn.request("GET", self.path(self.link(o), "fname", stat=True))
                res = conn.getresponse()
                body = res.read(4 << 20)
                self.refused(res.status, body)
                stats = (json.loads(body) if res.status == 200 else {}).get("file_stats") or []
                found = [{"id": f["id"], "path": f["path"], "length": f.get("length") or 0} for f in stats if "id" in f and "path" in f]
                if found:
                    self.learn(self.link(o), found)
                    if len(self.known) > 500:
                        self.known.clear()
                    self.known[o["hash"]] = found
                    return found
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            time.sleep(0.2)
        return []

    def ahead(self, ref):
        """How many bytes are ready from where the player reads on; None when nobody reads."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=3)
        try:
            conn.request("POST", "/cache", json.dumps({"action": "get", "hash": ref}), {"Content-Type": "application/json"})
            got = json.loads(conn.getresponse().read(8 << 20) or b"{}")
            pieces, size, least = got.get("Pieces") or {}, got.get("PiecesLength") or 0, None
            if size:
                self.grains[ref] = size
            for r in got.get("Readers") or []:
                n = r["Reader"]
                while (pieces.get(str(n)) or {}).get("Completed"):
                    n += 1
                least = min(n - r["Reader"], least if least is not None else n)
            return None if least is None else least * size
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def grain(self, ref):
        return self.grains.get(ref)

    def speed(self, ref):
        """Bytes a second coming from its people right now."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=3)
        try:
            conn.request("POST", "/torrents", json.dumps({"action": "get", "hash": ref}), {"Content-Type": "application/json"})
            return float(json.loads(conn.getresponse().read(8 << 20) or b"{}").get("download_speed") or 0)
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def pull(self, path, start, size, stop, on_bytes=lambda n: None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=RACE_SECONDS)
        got, first = 0, b""
        try:
            conn.request("GET", path, headers={"Range": f"bytes={start}-{start + size - 1}"})
            res = conn.getresponse()
            if res.status not in (200, 206):
                return b""
            while got < size and not stop():
                chunk = res.read1(65536)
                if not chunk:
                    break
                got += len(chunk)
                on_bytes(len(chunk))
                if len(first) < HEAD:
                    first += chunk
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return first


class Play:
    """One title being got ready. Asked for again, it carries on from where it was."""

    def __init__(self, search, torrents, want, dubbed, quality, device, failed, at, light=0, pick=""):
        self.light, self.pick = light, pick
        self.search, self.ts, self.want = search, torrents, want
        self.dubbed, self.quality, self.device, self.failed, self.at = dubbed, quality, device, failed, at
        self.started = self.used = time.monotonic()
        self.cond = threading.Condition()
        self.stage, self.found, self.result, self.done = "search", 0, None, False
        self.lanes = {}
        threading.Thread(target=self.work, daemon=True).start()

    def say(self, **what):
        with self.cond:
            for k, v in what.items():
                setattr(self, k, v)
            self.cond.notify_all()

    def answer(self, wait, seen):
        with self.cond:
            self.used = time.monotonic()
            self.cond.wait_for(lambda: self.done or self.stage != seen, timeout=wait)
            self.used = time.monotonic()
            if self.result:
                return {"stage": "ready", **self.result}
            return {"stage": "none" if self.done else self.stage, "found": self.found}

    def options(self):
        """The good ones, without waiting for the slowest source once there is enough to run with."""
        if self.pick:
            return self.picked()
        after, got = 0, []
        while True:
            streams, done = self.search.answer(0.5, after)
            after = len(streams)
            got = [o for o in map(read, streams) if (o["seeders"] is None or o["seeders"] > 0) and key(o)]
            self.found = len(got)
            t = time.monotonic() - self.started
            good = [o for o in got if not o["junk"] and (o["seeders"] or 0) >= 5]
            patient = self.dubbed and t < 3.5 and not any(o["dubbed"] and o["rank"] >= 3 for o in good)
            if done or (t > 1 and len(good) >= 3 and not patient) or (t > 6 and got):
                break
        movie = self.want["type"] == "movie"
        best = {}
        for o in sorted(got, key=lambda o: -score(o, self.dubbed, self.quality, self.device, movie, self.failed) - lightness(o, self.light, movie)):
            best.setdefault(key(o), o)
        return [o for o in best.values() if key(o) not in self.failed][:RUNNERS]

    def picked(self):
        """The one a person chose, as soon as its source answers."""
        after, done = 0, False
        while not done:
            streams, done = self.search.answer(0.5, after)
            after = len(streams)
            for o in map(read, streams):
                if key(o) and pick_of(o) == self.pick:
                    self.found, self.dubbed = 1, False   # nothing else to wait for
                    return [o]
        return []

    def work(self):
        try:
            runners = self.options()
            if runners:
                self.say(stage="connect")
                self.race(runners)
        finally:
            self.say(done=True)

    def pace(self, i):
        """How many times faster than it plays; None while it is too early to tell."""
        r = self.lanes[i]
        if r.get("direct"):
            return 99.0
        if not r.get("since"):
            return None
        spent = time.monotonic() - r["since"] if not r.get("ended") else r["ended"] - r["since"]
        if spent < 0.7 and not r.get("ended"):
            return None
        need = max(r["file"]["length"] / (6600 if self.want["type"] == "movie" else 2700), 1)
        return r["bytes"] / max(spent, 0.05) / need

    def race(self, runners):
        until = time.monotonic() + RACE_SECONDS
        turn = iter(range(len(runners)))
        lock = threading.Lock()
        over = threading.Event()
        alive = [0]

        def lane():
            try:
                while not over.is_set():
                    with lock:
                        i = next(turn, None)
                    if i is None:
                        return
                    if self.run(i, runners[i], until, over.is_set):
                        return
            finally:
                with lock:
                    alive[0] -= 1

        def start(n):
            for _ in range(n):
                with lock:
                    alive[0] += 1
                threading.Thread(target=lane, daemon=True).start()

        start(LANES)
        more, since, best = False, 0, None
        while time.monotonic() < until:
            time.sleep(0.05)
            now = time.monotonic()
            arrived = [i for i, r in list(self.lanes.items()) if r.get("video")]
            if not arrived:
                if alive[0] == 0:
                    break
                if not more and now - until + RACE_SECONDS > 1.5:
                    more = True
                    start(3)
                continue
            since = since or now
            fast = [i for i in arrived if (self.pace(i) or 0) >= ENOUGH]
            if fast:
                lead = min(fast)
                ahead = [i for i, r in list(self.lanes.items()) if i < lead and not r.get("dead") and (i not in arrived or self.pace(i) is None)]
                patience = 3 if any(runners[i]["dubbed"] for i in ahead) and self.dubbed and not runners[lead]["dubbed"] else 0.7
                if not ahead or now - since > patience:
                    best = lead
                    break
            elif now - since > 3.5:
                best = max(arrived, key=lambda i: self.pace(i) or 0)
                break
        over.set()
        if best is None:
            arrived = [i for i, r in list(self.lanes.items()) if r.get("video")]
            if not arrived:
                return
            best = max(arrived, key=lambda i: self.pace(i) or 0)
        o, file = runners[best], self.lanes[best].get("file")
        name = file["path"].rsplit("/", 1)[-1] if file else o["title"]
        self.say(result={
            "key": key(o), "url": "/ts" + self.ts.path(self.ts.link(o), name, index=file["id"], play=True) if file else o["url"],
            "name": name, "size": file["length"] if file else o["size"], "quality": o["quality"], "dubbed": o["dubbed"],
            "format": "mkv" if name.lower().endswith((".mkv", ".webm")) else "ts" if name.lower().endswith((".ts", ".m2ts")) else "mp4",
        })

    def run(self, i, o, until, stop):
        """True when this release sent the beginning of a video."""
        r = self.lanes[i] = {}
        if self.dubbed and not o["dubbed"] and time.monotonic() - self.started < 4:
            time.sleep(1.5)
        if not o["hash"]:
            try:
                req = urllib.request.Request(o["url"], headers={"Range": "bytes=0-65535", "User-Agent": "juntos"})
                with urllib.request.urlopen(req, timeout=8) as res:
                    head = res.read(65536)
            except (OSError, ValueError):
                head = b""
            r.update(direct=True, video=is_video(head), dead=not is_video(head))
            return r["video"]
        files = self.ts.files(o, until, stop)
        if not files:
            r["dead"] = True
            return False
        file = choose(files, o["file"], o["index"], self.want["season"], self.want["episode"])
        allowed = FILES.get(self.device)
        if allowed and not file["path"].lower().endswith(allowed):
            r["dead"] = True
            return False
        r.update(file=file, bytes=0)

        def count(n):
            r.setdefault("since", time.monotonic())
            r["bytes"] += n

        path = self.ts.path(self.ts.link(o), file["path"].rsplit("/", 1)[-1], index=file["id"], play=True)
        head = self.ts.pull(path, 0, HEAD, stop, count)
        if not is_video(head):
            r["dead"] = True
            return False
        r["video"] = True
        # What a player reads next: its index, at the far end of the file, and the point it starts from.
        length = file["length"]
        self.ts.pull(path, max(length - 1_000_000, 0), 1_000_000, stop, count)
        self.ts.pull(path, max(int(length * self.at) - 1_500_000, 0) if self.at > 0.005 else HEAD, TASTE, stop, count)
        r["ended"] = time.monotonic()
        return True


class Plays:
    def __init__(self, torrents):
        self.torrents, self.lock, self.all = torrents, threading.Lock(), {}

    def get(self, who, search, want, dubbed, quality, device, failed, at, light=0, pick=""):
        k = (want["type"], want["id"], want["season"], want["episode"], dubbed, quality, device, tuple(sorted(failed)), light, pick)
        now = time.monotonic()
        with self.lock:
            for old in [x for x, p in self.all.items() if now - p.used > 300]:
                del self.all[old]
            p = self.all.get(k)
            if p is None or (p.done and not p.result and now - p.started > 20):
                if len(self.all) >= 40:
                    del self.all[min(self.all, key=lambda x: self.all[x].used)]
                p = self.all[k] = Play(search(want), self.torrents, want, dubbed, quality, device, failed, at, light, pick)
            return p
