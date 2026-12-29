"""TMDB asked directly, when the house has a key of its own.

It answers the same addresses as the public addon tela.py uses, in the same
shape, so every screen that reads the catalogue gains from the key without
knowing about it. Whatever it cannot answer (None) is left to the addon.
"""
import datetime
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = os.environ.get("TMDB_API", "https://api.themoviedb.org/3")
IMAGES = "https://image.tmdb.org/t/p/"
ASKED = re.compile(r"^(?P<config>%7B[^/]+%7D)/(?P<what>catalog|meta)/(?P<kind>movie|series)/(?P<id>[^/]+?)(?:/(?P<extra>[^/]+))?\.json$")
GENRES = {
    "movie": {28: ("Ação", "Action"), 12: ("Aventura", "Adventure"), 16: ("Animação", "Animation"), 35: ("Comédia", "Comedy"), 80: ("Crime", "Crime"),
              99: ("Documentário", "Documentary"), 18: ("Drama", "Drama"), 10751: ("Família", "Family"), 14: ("Fantasia", "Fantasy"), 36: ("História", "History"),
              27: ("Terror", "Horror"), 10402: ("Música", "Music"), 9648: ("Mistério", "Mystery"), 10749: ("Romance", "Romance"),
              878: ("Ficção científica", "Science Fiction"), 10770: ("Cinema TV", "TV Movie"), 53: ("Thriller", "Thriller"), 10752: ("Guerra", "War"), 37: ("Faroeste", "Western")},
    "series": {10759: ("Action & Adventure",) * 2, 16: ("Animação", "Animation"), 35: ("Comédia", "Comedy"), 80: ("Crime", "Crime"), 99: ("Documentário", "Documentary"),
               18: ("Drama", "Drama"), 10751: ("Família", "Family"), 10762: ("Kids",) * 2, 9648: ("Mistério", "Mystery"), 10763: ("News",) * 2, 10764: ("Reality",) * 2,
               10765: ("Sci-Fi & Fantasy",) * 2, 10766: ("Soap",) * 2, 10767: ("Talk",) * 2, 10768: ("War & Politics",) * 2, 37: ("Faroeste", "Western")},
}
AT_ONCE = 20    # what TMDB takes in one append_to_response


class Refused(Exception):
    """TMDB does not know this key."""


def picture(path, size):
    return f"{IMAGES}{size}{path}" if path else None


def length(minutes):
    h, m = divmod(int(minutes or 0), 60)
    return (f"{h}h" if h else "") + (f"{m}min" if m else "") or None


def moment(day):
    return f"{day}T00:00:00.000Z" if day else None


class Tmdb:
    def __init__(self, key, folder):
        """[key] is asked for each time: it changes while this runs."""
        self.key, self.file = key, os.path.join(folder, "tmdb-imdb.json")
        self.lock, self.pool, self.numbers, self.fresh = threading.Lock(), ThreadPoolExecutor(12), None, 0

    def get(self, path, key=None, **query):
        key = key or self.key()
        head = {"User-Agent": "juntos-contas", "Accept": "application/json"}
        if len(key) > 40:
            head["Authorization"] = "Bearer " + key
        else:
            query["api_key"] = key
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{API}{path}?{urllib.parse.urlencode(query)}", headers=head), timeout=8) as res:
                return json.loads(res.read(8 << 20))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise Refused from None
            # Not the error itself: its address has the key in it.
            raise OSError(f"tmdb {exc.code}") from None

    def works(self, key):
        try:
            self.get("/configuration", key)
            return True
        except Refused:
            return False

    # ---------- IMDb numbers, which never change ----------
    def known(self):
        if self.numbers is None:
            try:
                with open(self.file, encoding="ascii") as f:
                    self.numbers = json.load(f)
            except (OSError, ValueError):
                self.numbers = {}
        return self.numbers

    def imdb(self, media, number):
        name = f"{media}/{number}"
        with self.lock:
            if name in self.known():
                return self.numbers[name]
        try:
            found = self.get(f"/{name}/external_ids").get("imdb_id") or ""
        except OSError:
            return ""
        self.learn(name, found)
        return found

    def learn(self, name, found):
        if not re.fullmatch(r"tt\d+", found or ""):
            return
        with self.lock:
            if self.known().get(name) != found:
                self.numbers[name] = found
                self.fresh += 1

    def keep(self):
        with self.lock:
            if not self.fresh:
                return
            self.fresh = 0
            data = json.dumps(self.numbers)
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            with open(self.file + ".novo", "w", encoding="ascii") as f:
                f.write(data)
            os.replace(self.file + ".novo", self.file)

    # ---------- the addon's addresses ----------
    def answer(self, path):
        """The addon's answer to [path] as bytes, or None to ask the addon."""
        asked = ASKED.match(path)
        if not asked or not self.key():
            return None
        try:
            language = json.loads(urllib.parse.unquote(asked["config"]))["language"]
            ref, extra = urllib.parse.unquote(asked["id"]), dict(urllib.parse.parse_qsl(asked["extra"] or ""))
            got = self.meta(asked["kind"], ref, language) if asked["what"] == "meta" else self.catalog(asked["kind"], ref, extra, language)
            self.keep()
        except (OSError, ValueError, KeyError, TypeError, Refused):
            return None
        return json.dumps(got, ensure_ascii=False).encode() if got else None

    def catalog(self, kind, name, extra, language):
        media = "movie" if kind == "movie" else "tv"
        genre, page = extra.get("genre"), int(extra.get("skip") or 0) // 20 + 1
        query = {"language": language, "page": page, "include_adult": "false"}
        if name == "tmdb.search":
            rows = self.get(f"/search/{media}", query=extra["search"], **query)
        elif name == "tmdb.trending":
            rows = self.get(f"/trending/{media}/{'week' if genre == 'Week' else 'day'}", language=language, page=page)
        elif name in ("tmdb.top", "tmdb.latest"):
            query["sort_by"] = "popularity.desc"
            if name == "tmdb.latest":
                day = "primary_release_date" if media == "movie" else "first_air_date"
                query.update({"sort_by": f"{day}.desc", f"{day}.lte": datetime.date.today().isoformat(), "vote_count.gte": 5})
            if genre:
                number = next((n for n, names in GENRES[kind].items() if genre in names), None)
                if number is None:
                    return None
                query["with_genres"] = number
            rows = self.get(f"/discover/{media}", **query)
        else:
            return None
        rows = [r for r in rows.get("results") or [] if r.get("id") and r.get("poster_path")]
        numbers = list(self.pool.map(lambda r: self.imdb(media, r["id"]), rows))
        metas = [self.short(kind, r, number, language) for r, number in zip(rows, numbers)]
        # Nothing found is an answer to a search, and a fault in a list.
        return {"metas": metas} if metas or name == "tmdb.search" else None

    def short(self, kind, r, imdb, language):
        day = r.get("release_date") or r.get("first_air_date") or ""
        genres = [GENRES[kind][g][language == "en-US"] for g in r.get("genre_ids") or [] if g in GENRES[kind]]
        out = {"id": f"tmdb:{r['id']}", "type": kind, "name": r.get("title") or r.get("name") or "", "genre": genres, "genres": genres,
               "poster": picture(r.get("poster_path"), "w342"), "background": picture(r.get("backdrop_path"), "w1280"), "posterShape": "regular",
               "imdbRating": f"{r['vote_average']:.1f}" if r.get("vote_average") else "", "year": day[:4], "releaseInfo": day[:4],
               "description": r.get("overview") or "", "links": []}
        if imdb:
            out["imdb_id"] = imdb
            out["links"] = [{"name": out["imdbRating"], "category": "imdb", "url": f"https://imdb.com/title/{imdb}"}]
        return out

    def meta(self, kind, ref, language):
        media = "movie" if kind == "movie" else "tv"
        if re.fullmatch(r"tt\d+", ref):
            found = self.get(f"/find/{ref}", external_source="imdb_id", language=language).get(f"{media}_results") or []
            if not found:
                return None
            number = found[0]["id"]
        elif re.fullmatch(r"tmdb:\d{1,9}", ref):
            number = ref[5:]
        else:
            return None
        short = language[:2]
        ages = "release_dates" if media == "movie" else "content_ratings"
        d = self.get(f"/{media}/{number}", language=language, append_to_response=f"external_ids,credits,images,videos,translations,{ages}",
                     include_image_language=f"{short},en,null", include_video_language=f"{short},en,null")
        imdb = (d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id") or (ref if ref.startswith("tt") else "")
        self.learn(f"{media}/{number}", imdb)
        genres = [g["name"] for g in d.get("genres") or []]
        day = d.get("release_date") or d.get("first_air_date") or ""
        cast = ((d.get("credits") or {}).get("cast") or [])[:20]
        crew = (d.get("credits") or {}).get("crew") or []
        directors = [c["name"] for c in crew if c.get("job") == "Director"]
        writers = list(dict.fromkeys([c["name"] for c in d.get("created_by") or []] + [c["name"] for c in crew if c.get("job") in ("Screenplay", "Writer")]))
        years = day[:4]
        if kind == "series" and years:
            last = (d.get("last_air_date") or "")[:4]
            years = f"{years}-{last if d.get('status') in ('Ended', 'Canceled') else ''}"
        rating = f"{d['vote_average']:.1f}" if d.get("vote_average") else ""
        people = lambda what, names: [{"name": n, "category": what, "url": f"stremio:///search?search={urllib.parse.quote(n)}"} for n in names]
        run = d.get("runtime") or next(iter(d.get("episode_run_time") or []), 0) or (d.get("last_episode_to_air") or {}).get("runtime")
        trailers = [v for v in (d.get("videos") or {}).get("results") or [] if v.get("site") == "YouTube" and v.get("type") == "Trailer"]
        trailers.sort(key=lambda v: v.get("iso_639_1") != short)
        meta = {
            "id": f"tmdb:{number}", "type": kind, "name": d.get("title") or d.get("name") or "", "imdb_id": imdb or None,
            "description": d.get("overview") or self.english(d) or "", "genre": genres, "genres": genres, "imdbRating": rating,
            "poster": picture(d.get("poster_path"), "w500"), "background": picture(d.get("backdrop_path"), "original"),
            "logo": picture(self.logo(d, short), "original"), "released": moment(day), "year": years, "releaseInfo": years, "runtime": length(run),
            "director": directors, "writer": writers, "ageRating": self.age(d, media),
            "links": ([{"name": rating, "category": "imdb", "url": f"https://imdb.com/title/{imdb}"}] if imdb else [])
            + people("Cast", [c["name"] for c in cast]) + people("Directors", directors) + people("Writers", writers),
            "trailers": [{"source": v["key"], "type": "Trailer"} for v in trailers], "trailerStreams": [{"title": v.get("name") or "", "ytId": v["key"]} for v in trailers],
            "behaviorHints": {"defaultVideoId": imdb or None if kind == "movie" else None, "hasScheduledVideos": kind == "series"},
            "app_extras": {"cast": [{"name": c["name"], "character": c.get("character") or "", "photo": picture(c.get("profile_path"), "w276_and_h350_face")} for c in cast]},
        }
        if kind == "series":
            meta["videos"] = self.episodes(number, [s["season_number"] for s in d.get("seasons") or []], imdb or f"tmdb:{number}", language)
        return {"meta": meta}

    def episodes(self, number, seasons, ref, language):
        parts = [seasons[i:i + AT_ONCE] for i in range(0, len(seasons), AT_ONCE)]
        got = self.pool.map(lambda some: self.get(f"/tv/{number}", language=language, append_to_response=",".join(f"season/{s}" for s in some)), parts)
        out = []
        for some, answer in zip(parts, got):
            for s in some:
                for e in (answer.get(f"season/{s}") or {}).get("episodes") or []:
                    n = e["episode_number"]
                    out.append({"id": f"{ref}:{s}:{n}", "name": e.get("name") or "", "season": s, "number": n, "episode": n,
                                "thumbnail": picture(e.get("still_path"), "w500"), "overview": e.get("overview") or "", "description": e.get("overview") or "",
                                "rating": f"{e.get('vote_average') or 0:.1f}", "runtime": length(e.get("runtime")), "firstAired": moment(e.get("air_date")), "released": moment(e.get("air_date"))})
        return out

    @staticmethod
    def english(d):
        return next((t["data"].get("overview") for t in (d.get("translations") or {}).get("translations") or [] if t.get("iso_639_1") == "en"), None)

    @staticmethod
    def logo(d, short):
        logos = [x for x in (d.get("images") or {}).get("logos") or [] if str(x.get("file_path", "")).endswith(".png")]
        order = {short: 0, "en": 1}
        return min(logos, key=lambda x: (order.get(x.get("iso_639_1"), 2), -(x.get("vote_average") or 0)))["file_path"] if logos else None

    @staticmethod
    def age(d, media):
        for r in (d.get("release_dates" if media == "movie" else "content_ratings") or {}).get("results") or []:
            if r.get("iso_3166_1") == "BR":
                return r.get("rating") or next((x["certification"] for x in r.get("release_dates") or [] if x.get("certification")), None)
        return None
