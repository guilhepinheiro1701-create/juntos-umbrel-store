"""The home already put together, for devices too simple to do it themselves (a Roku, a Switch).

The same rows, in the same order, as the screens of tela.py: a change there is
a change here. Everything comes from the catalogue tela.py keeps on disk.
"""
import datetime
import json
import re
import struct
import urllib.parse
import zlib
from concurrent.futures import ThreadPoolExecutor

import tela

PT = {"Action": "Ação", "Adventure": "Aventura", "Animation": "Animação", "Comedy": "Comédia", "Crime": "Crime", "Documentary": "Documentário",
      "Drama": "Drama", "Family": "Família", "Fantasy": "Fantasia", "History": "História", "Horror": "Terror", "Music": "Música",
      "Mystery": "Mistério", "Romance": "Romance", "Science Fiction": "Ficção científica", "Thriller": "Thriller", "War": "Guerra", "Western": "Faroeste"}
HOME = (("Ação e adrenalina", "movie", "Action"), ("Para dar risada", "movie", "Comedy"), ("Animações", "series", "Animation"),
        ("Para ver em família", "movie", "Family"), ("Séries de crime", "series", "Crime"), ("Ficção científica", "movie", "Science Fiction"),
        ("Terror", "movie", "Horror"), ("Dramas", "series", "Drama"))
MOVIES = (("Ação", "Action"), ("Aventura", "Adventure"), ("Comédia", "Comedy"), ("Animação", "Animation"), ("Família", "Family"),
          ("Ficção científica", "Science Fiction"), ("Suspense", "Thriller"), ("Terror", "Horror"), ("Romance", "Romance"), ("Drama", "Drama"), ("Documentários", "Documentary"))
SERIES = (("Drama", "Drama"), ("Comédia", "Comedy"), ("Crime", "Crime"), ("Animação", "Animation"), ("Mistério", "Mystery"), ("Família", "Family"), ("Documentários", "Documentary"))
CATEGORIES = (("action", "Ação", "Action", None, "#ff512f", "#dd2476"), ("comedy", "Comédia", "Comedy", "Comedy", "#f7b733", "#fc4a1a"),
              ("crime", "Policial", "Crime", "Crime", "#3a6073", "#16222a"), ("thriller", "Suspense", "Thriller", None, "#41295a", "#2f0743"),
              ("horror", "Terror", "Horror", None, "#870000", "#190a05"), ("scifi", "Ficção científica", "Science Fiction", None, "#1cb5e0", "#000851"),
              ("animation", "Animação", "Animation", "Animation", "#11998e", "#38ef7d"), ("family", "Família", "Family", "Family", "#56ab2f", "#a8e063"),
              ("romance", "Romance", "Romance", None, "#ee9ca7", "#d6457a"), ("drama", "Drama", "Drama", "Drama", "#614385", "#516395"),
              ("mystery", "Mistério", "Mystery", "Mystery", "#232526", "#5b5f66"), ("adventure", "Aventura", "Adventure", None, "#f2994a", "#a8541b"),
              ("fantasy", "Fantasia", "Fantasy", None, "#8e2de2", "#4a00e0"), ("doc", "Documentários", "Documentary", "Documentary", "#0f2027", "#2c5364"),
              ("war", "Guerra", "War", None, "#3e5151", "#9a8f6a"), ("western", "Faroeste", "Western", None, "#b2492f", "#5e2612"))
# Series come with TMDB's own names, some of them never translated.
TV = {"Action & Adventure": "Ação e aventura", "Sci-Fi & Fantasy": "Ficção e fantasia", "Kids": "Infantil", "News": "Notícias", "Reality": "Reality", "Soap": "Novela", "Talk": "Entrevistas", "War & Politics": "Guerra e política"}
TMDB = re.compile(r"^https://image\.tmdb\.org/t/p/\w+/")
ID = re.compile(r"^[A-Za-z0-9:_-]{1,40}$")


def sized(url, size):
    return TMDB.sub(f"https://image.tmdb.org/t/p/{size}/", str(url or ""))


def minutes(text):
    m = re.match(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*min)?", str(text or ""))
    return int(m[1] or 0) * 60 + int(m[2] or 0)


def card(m, kind=None):
    return {"type": m.get("type") or kind, "id": m.get("id"), "name": m.get("name") or "", "poster": sized(m.get("poster"), "w342"),
            "back": sized(m.get("background"), "w1280"), "wide": sized(m.get("background"), "w780"), "logo": m.get("logo") or "",
            "year": str(m.get("releaseInfo") or m.get("year") or "")[:9], "rating": str(m.get("imdbRating") or ""),
            "about": m.get("description") or "", "genres": [TV.get(g) or PT.get(g) or str(g) for g in m.get("genres") or m.get("genre") or []][:3], "minutes": minutes(m.get("runtime"))}


class House:
    def __init__(self, catalog, page):
        self.catalog, self.page, self.pool = catalog, page, ThreadPoolExecutor(8)

    def load(self, path):
        data = self.catalog.read(path)
        return json.loads(data) if data else {}

    def top(self, kind, genre=None):
        extra = f"/genre={urllib.parse.quote(PT.get(genre, genre), safe='')}" if genre else ""
        return [card(m, kind) for m in self.load(f"{tela.LANGUAGE}/catalog/{kind}/tmdb.top{extra}.json").get("metas") or [] if m.get("id") and m.get("poster")]

    def meta(self, kind, ref):
        return self.load(f"{tela.LANGUAGE}/meta/{kind}/{urllib.parse.quote(ref)}.json").get("meta") or {}

    def search(self, words):
        found = list(self.pool.map(lambda kind: self.load(f"{tela.LANGUAGE}/catalog/{kind}/tmdb.search/search={urllib.parse.quote(words, safe='')}.json").get("metas") or [], ("movie", "series")))
        films, series = ([card(m, k) for m in f if m.get("id") and m.get("poster")] for f, k in zip(found, ("movie", "series")))
        return [r for r in ({"title": "Filmes", "kind": "poster", "items": films[:20]}, {"title": "Séries", "kind": "poster", "items": series[:20]}) if r["items"]]

    def studios(self):
        got = self.page.read("estudios/lista.json")
        return json.loads(got[0]) if got else []

    def studio(self, ref):
        got = self.page.read(f"estudios/{ref}.json") if re.fullmatch(r"[a-z0-9-]{1,40}", ref) else None
        metas = [card(m) for m in (json.loads(got[0]).get("metas") if got else None) or []]
        return [{"title": t, "kind": "poster", "items": [m for m in metas if m["type"] == k]} for t, k in (("Filmes", "movie"), ("Séries", "series"))]

    def continuing(self, progress):
        """Where the profile stopped, newest first; a finished episode gives its place to the next."""
        seen, jobs = set(), []
        for r in progress:
            if r["id"] in seen or len(jobs) >= 20:
                continue
            seen.add(r["id"])
            if r["type"] == "movie" and (r["watched"] or r["position"] < 30):
                continue
            jobs.append(r)
        return [c for c in self.pool.map(self.resume, jobs) if c]

    def resume(self, r):
        at = r["position"] / r["duration"] if r["duration"] else 0
        out = {"type": r["type"], "id": r["id"], "name": r["title"] or "", "poster": sized(r["poster"], "w342"), "back": sized(r["background"], "w1280"),
               "wide": sized(r["background"] or r["poster"], "w780"), "season": r["season"], "episode": r["episode"], "at": round(at, 4), "position": r["position"],
               "label": "" if r["type"] == "movie" else f"T{r['season']}:E{r['episode']}"}
        if r["type"] == "series" and r["watched"]:
            after = following(episodes(self.meta("series", r["id"])), r["season"], r["episode"])
            if not after:
                return None
            out.update(season=after["season"], episode=after["episode"], at=0, position=0, label=f"T{after['season']}:E{after['episode']}")
        left = (r["duration"] - r["position"]) / 60 if out["at"] else 0
        if left >= 1:
            out["label"] = " · ".join(x for x in (out["label"], f"faltam {int(left)} min") if x)
        return out

    def rows(self, of, progress, mylist):
        """The page called [of]: its rows, and what goes at the top of it."""
        tiles = lambda: {"title": "Categorias", "kind": "category", "items": [{"key": f"category:{k}", "name": n, "colors": [a, b], "image": ""} for k, n, _, _, a, b in CATEGORIES]}
        top = None
        if of == "home":
            wants = [("movie", None), ("series", None)] + [(k, g) for _, k, g in HOME]
            got = list(self.pool.map(lambda w: self.top(*w), wants))
            films, series = got[0], got[1]
            studios = [{"key": f"studio:{s['id']}", "name": s["name"], "logo": s["logo"]} for s in self.studios()]
            # A category wears the first picture of its films that no other one wears.
            used, art = set(), {}
            for c, films_of in zip(CATEGORIES, self.pool.map(lambda c: self.top("movie", c[2]), CATEGORIES)):
                m = next((m for m in films_of if m["wide"] and m["id"] not in used), None)
                if m:
                    used.add(m["id"])
                    art[c[0]] = m["wide"]
            for t in (faces := tiles())["items"]:
                t["image"] = art.get(t["key"][9:], "")
            row = lambda i: {"title": HOME[i][0], "kind": "poster", "items": got[i + 2]}
            rows = [{"title": "Continuar assistindo", "kind": "wide", "items": self.continuing(progress)}, {"title": "Minha lista", "kind": "poster", "items": mylist},
                    {"title": "Top 10 filmes hoje", "kind": "top10", "items": films[:10]}, {"title": "Top 10 séries hoje", "kind": "top10", "items": series[:10]},
                    faces, {"title": "Produtoras e canais", "kind": "studio", "items": studios}] + [row(i) for i in range(len(HOME))]
            top = [x for pair in zip(films, series) for x in pair][:6]
        elif of in ("movie", "series"):
            named = MOVIES if of == "movie" else SERIES
            got = list(self.pool.map(lambda g: self.top(of, g), [None] + [g for _, g in named]))
            rows = [{"title": "Em alta", "kind": "poster", "items": got[0]}] + [{"title": n, "kind": "poster", "items": i} for (n, _), i in zip(named, got[1:])]
            top = got[0][:6]
        elif of == "continue":
            rows = [{"title": "Continuar assistindo", "kind": "wide", "items": self.continuing(progress)}]
        elif of == "list":
            rows = [{"title": "Continuar assistindo", "kind": "wide", "items": self.continuing(progress)}, {"title": "Minha lista", "kind": "poster", "items": mylist}]
        elif of.startswith("category:"):
            c = next((c for c in CATEGORIES if c[0] == of[9:]), None)
            rows = [{"title": t, "kind": "poster", "items": self.top(k, g)} for t, k, g in (("Filmes", "movie", c[2]), ("Séries", "series", c[3])) if g] if c else []
        elif of.startswith("studio:"):
            rows = self.studio(of[7:])
        else:
            return None
        # Lists come without the title's own lettering; the big picture wears it.
        for t, m in zip(top or [], self.pool.map(lambda t: {} if t["logo"] else self.meta(t["type"], t["id"]), top or [])):
            t["logo"] = t["logo"] or m.get("logo") or ""
            t["minutes"] = t["minutes"] or minutes(m.get("runtime"))
        return {"top": top or [], "rows": [r for r in rows if r["items"]]}

    def title(self, kind, ref, progress, listed):
        m = self.meta(kind, ref)
        if not m:
            return None
        out = card(m, kind)
        people = lambda what: [l["name"] for l in m.get("links") or [] if l.get("category") == what][:4]
        # A device writes down the IMDb number, and lists give the catalogue's own: both are this title.
        out["ref"] = m.get("imdb_id") or m.get("imdbId") or ref
        same = (ref, out["ref"])
        progress = [r for r in progress if r["id"] in same]
        mine = {}
        for r in progress:
            mine.setdefault((r["season"] or None, r["episode"] or None), r)
        listed = any(i in listed for i in same)
        out.update(cast=people("Cast"), director=people("Directors"), age=str(m.get("ageRating") or ""), listed=listed, seasons=[], play={"season": None, "episode": None, "position": 0})
        if kind == "movie":
            r = mine.get((None, None))
            if r and not r["watched"]:
                out["play"]["position"] = r["position"]
            return out
        eps = episodes(m)
        for e in eps:
            r = mine.get((e["season"], e["episode"]))
            e.update(at=1 if r and r["watched"] else round(r["position"] / r["duration"], 4) if r and r["duration"] else 0, position=0 if not r or r["watched"] else r["position"])
        out["seasons"] = [{"season": s, "episodes": [e for e in eps if e["season"] == s]} for s in sorted({e["season"] for e in eps})]
        last = progress[0] if progress else None
        now = None
        if last:
            now = following(eps, last["season"], last["episode"]) if last["watched"] else next((e for e in eps if (e["season"], e["episode"]) == (last["season"], last["episode"])), None)
        now = now or (eps[0] if eps else None)
        if now:
            out["play"] = {"season": now["season"], "episode": now["episode"], "position": now["position"]}
        return out


def episodes(meta):
    """The ones already out, in order; specials are left aside."""
    today = datetime.datetime.now(datetime.timezone.utc).isoformat()
    out = []
    for v in meta.get("videos") or []:
        s, e = v.get("season"), v.get("episode") or v.get("number")
        if isinstance(s, int) and isinstance(e, int) and s > 0 and str(v.get("released") or "") <= today:
            out.append({"season": s, "episode": e, "name": v.get("name") or f"Episódio {e}", "about": v.get("overview") or "", "image": sized(v.get("thumbnail"), "w300"), "minutes": minutes(v.get("runtime"))})
    return sorted(out, key=lambda x: (x["season"], x["episode"]))


def following(eps, season, episode):
    return next((e for e in eps if (e["season"], e["episode"]) > (season or 0, episode or 0)), None)


# ---------- a QR code, for screens that cannot draw one ----------
# Byte mode, level M, versions 1 to 10: up to 213 letters.
BLOCKS = ((10, 1, 16), (16, 1, 28), (26, 1, 44), (18, 2, 32), (24, 2, 43), (16, 4, 27), (18, 4, 31), (22, 2, 38), (22, 3, 36), (26, 4, 43))
BIG = (0, 0, 0, 0, 0, 0, 0, 2, 2, 1)
ALIGN = ((), (6, 18), (6, 22), (6, 26), (6, 30), (6, 34), (6, 22, 38), (6, 24, 42), (6, 26, 46), (6, 28, 50))


def _mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _check(data, n):
    gen = [0] * (n - 1) + [1]
    root = 1
    for _ in range(n):
        for j in range(n):
            gen[j] = _mul(gen[j], root) ^ (gen[j + 1] if j + 1 < n else 0)
        root = _mul(root, 2)
    rest = [0] * n
    for b in data:
        f = b ^ rest.pop(0)
        rest.append(0)
        rest = [r ^ _mul(g, f) for r, g in zip(rest, gen)]
    return rest


def qr(text):
    """The code as rows of booleans."""
    raw = text.encode()
    for v in range(1, 11):
        ecc, small, size = BLOCKS[v - 1]
        big = BIG[v - 1]
        room = small * size + big * (size + 1)
        head = 4 + (16 if v == 10 else 8)
        if head + 8 * len(raw) <= room * 8:
            break
    else:
        raise ValueError("too long")
    bits = "0100" + format(len(raw), f"0{head - 4}b") + "".join(format(b, "08b") for b in raw)
    bits += "0" * min(4, room * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    blocks, at = [], 0
    for i in range(small + big):
        n = size + (i >= small)
        blocks.append(data[at:at + n])
        at += n
    checks = [_check(b, ecc) for b in blocks]
    words = [b[i] for i in range(size + 1) for b in blocks if i < len(b)] + [c[i] for i in range(ecc) for c in checks]
    n = 17 + 4 * v
    m, fixed = [[False] * n for _ in range(n)], [[False] * n for _ in range(n)]

    def put(x, y, dark):
        m[y][x], fixed[y][x] = bool(dark), True

    for i in range(n):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                if 0 <= cx + dx < n and 0 <= cy + dy < n:
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) not in (2, 4))
    marks = ALIGN[v - 1]
    for i, x in enumerate(marks):
        for j, y in enumerate(marks):
            if (i, j) in ((0, 0), (0, len(marks) - 1), (len(marks) - 1, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(x + dx, y + dy, max(abs(dx), abs(dy)) != 1)
    if v >= 7:
        rem = v
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        code = v << 12 | rem
        for i in range(18):
            a, b = n - 11 + i % 3, i // 3
            put(a, b, code >> i & 1)
            put(b, a, code >> i & 1)

    def form(mask):
        d = mask  # level M is 00
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        code = (d << 10 | rem) ^ 0x5412
        bit = lambda i: code >> i & 1
        for i in range(6):
            put(8, i, bit(i))
        put(8, 7, bit(6))
        put(8, 8, bit(7))
        put(7, 8, bit(8))
        for i in range(9, 15):
            put(14 - i, 8, bit(i))
        for i in range(8):
            put(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            put(8, n - 15 + i, bit(i))
        put(8, n - 8, 1)

    form(0)
    i, right = 0, n - 1
    while right >= 1:
        if right == 6:
            right = 5
        for step in range(n):
            for j in range(2):
                x = right - j
                y = n - 1 - step if (right + 1) & 2 == 0 else step
                if not fixed[y][x] and i < len(words) * 8:
                    m[y][x] = bool(words[i >> 3] >> (7 - (i & 7)) & 1)
                    i += 1
        right -= 2
    # Any mask reads; this one breaks up the even patterns well enough for a camera.
    for y in range(n):
        for x in range(n):
            if not fixed[y][x] and (x + y) % 2 == 0:
                m[y][x] = not m[y][x]
    return m


def png(rows, scale=12, quiet=3):
    n = len(rows) + 2 * quiet
    out = b""
    for y in range(n):
        line = bytes(0 if 0 <= y - quiet < len(rows) and 0 <= x - quiet < len(rows) and rows[y - quiet][x - quiet] else 255 for x in range(n) for _ in range(scale))
        out += (b"\0" + line) * scale
    part = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", n * scale, n * scale, 8, 0, 0, 0, 0)) + part(b"IDAT", zlib.compress(out, 9)) + part(b"IEND", b"")
