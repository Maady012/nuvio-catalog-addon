import os
import re
import json
import gzip
import time
import random
import threading
import sqlite3
import urllib.parse
import requests
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

_CACHE_LOCK = threading.Lock()
_RESPONSE_CACHE = {}
CACHE_TTL = 300

DB_PATH = os.environ.get("DB_PATH", "movies.db")
GITHUB_DB_URL = os.environ.get("GITHUB_DB_URL", "")
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
PORT = int(os.environ.get("PORT", "8765"))
TMDB_IMG = "https://image.tmdb.org/t/p"
GENRE_NAME_TO_ID = {
    "Action": 28, "Adventure": 12, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18, "Family": 10751,
    "Fantasy": 14, "History": 36, "Horror": 27, "Music": 10402,
    "Mystery": 9648, "Romance": 10749, "Sci-Fi": 878, "Thriller": 53
}
GENRE_ID_TO_NAME = {v: k for k, v in GENRE_NAME_TO_ID.items()}
OTT_PROVIDERS = {
    "netflix": "8",
    "prime": "119",
    "jiohotstar": "2336",
    "hotstar": "2336",
    "jiocinema": "2336",
    "sunnxt": "309",
    "aha": "532",
    "zee5": "232",
    "sonyliv": "237",
    "appletv": "350",
}
ALL_OTT_IDS = "8|119|2336|309|532|232|237|350"

PLATFORM_ALIASES = {
    "Netflix": ["netflix"],
    "Prime Video": ["prime video", "amazon", "prime"],
    "JioHotstar": ["jiohotstar", "hotstar", "disney"],
    "Sun NXT": ["sun nxt", "sunnxt"],
    "Aha": ["aha"],
    "ZEE5": ["zee5", "zee"],
    "SonyLIV": ["sonyliv", "sony"],
    "Apple TV+": ["apple tv", "appletv"],
}
PLATFORMS_TAMIL = ["Netflix", "Prime Video", "JioHotstar", "Sun NXT", "Aha", "ZEE5", "SonyLIV"]
PLATFORMS_ANIM = ["Netflix", "Prime Video", "JioHotstar", "Apple TV+"]

PLATFORM_PROVIDER_IDS = {
    "Netflix": "8",
    "Prime Video": "119",
    "JioHotstar": "2336",
    "Sun NXT": "309",
    "Aha": "532",
    "ZEE5": "232",
    "SonyLIV": "237",
    "Apple TV+": "350",
}
_PLAT_CACHE = {}
_PLAT_LOCK = threading.Lock()
PLAT_CACHE_TTL = 6 * 3600

# Live "latest" rows (short TTL so data stays fresh)
LATEST_LIVE = {
    "tamil-latest": {"lang": "ta"},
    "animated-latest": {"lang": "en", "genres": "16"},
    "hollywood-latest": {"lang": "en", "exclude": "16"},
}
LATEST_CACHE_TTL = 1800
LATEST_WINDOW_DAYS = 120
LATEST_MAX_PAGES = 3
_EXTID_TTL = 24 * 3600

_LATEST_CACHE = {}
_LATEST_LOCK = threading.Lock()
_LATEST_BUILD_LOCK = threading.Lock()
_EXTID_CACHE = {}
_EXTID_LOCK = threading.Lock()

# Series row cache (longer TTL; prewarmed at boot by the refresher)
_SERIES_CACHE = {}
_SERIES_LOCK = threading.Lock()
SERIES_CACHE_TTL = 1800
SERIES_CATALOGS = ["tamil-series"]

GENRES = [
    "Action", "Adventure", "Animation", "Comedy", "Crime",
    "Drama", "Family", "Fantasy", "Horror", "Mystery",
    "Romance", "Sci-Fi", "Thriller"
]
ROLE_PRESETS = [
    "Hero: Vijay", "Hero: Suriya", "Hero: Rajinikanth", "Hero: Ajith Kumar",
    "Hero: Kamal Haasan", "Hero: Dhanush", "Hero: Vikram",
    "Director: Lokesh Kanagaraj", "Music: Anirudh Ravichander", "Comedian: Vadivelu"
]
YEARS = [str(y) for y in range(2026, 1989, -1)]


def ensure_db(force=False):
    import time
    needs_download = force or not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0
    if not needs_download and os.path.exists(DB_PATH):
        age = time.time() - os.path.getmtime(DB_PATH)
        if age > 6 * 3600:
            needs_download = True
    if needs_download and GITHUB_DB_URL:
        print(f"[*] Downloading latest {DB_PATH} from {GITHUB_DB_URL}...")
        r = requests.get(GITHUB_DB_URL, timeout=60)
        r.raise_for_status()
        tmp_path = DB_PATH + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(r.content)
        os.replace(tmp_path, DB_PATH)


def get_conn():
    ensure_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    for col in ["roles TEXT", "media_type TEXT DEFAULT 'movie'", "providers TEXT"]:
        try:
            conn.execute(f"ALTER TABLE movies ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    return conn


_TMDB_SESSION = requests.Session()
_TMDB_ATTEMPTS = 5


def tmdb_get(endpoint, params=None):
    if not TMDB_API_KEY:
        return {}
    params = dict(params or {})
    headers = {}
    if TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        params["api_key"] = TMDB_API_KEY
    url = f"https://api.themoviedb.org/3{endpoint}"
    last_err = None
    for attempt in range(_TMDB_ATTEMPTS):
        try:
            r = _TMDB_SESSION.get(url, params=params, headers=headers, timeout=(5, 12))
            r.raise_for_status()
            return r.json()
        except requests.exceptions.RequestException as e:
            last_err = e
            time.sleep(0.4 * (attempt + 1))
    raise last_err


def upsert_tmdb_movies(conn, movies_list, extra_actor=None, extra_role=None, extra_provider=None):
    if not movies_list:
        return
    cur = conn.cursor()
    for m in movies_list:
        tid = m.get("id")
        if not tid or not m.get("title"):
            continue
        rel_date = m.get("release_date") or ""
        rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        genres = [GENRE_ID_TO_NAME[gid] for gid in m.get("genre_ids", []) if gid in GENRE_ID_TO_NAME]
        is_anim = 1 if ("Animation" in genres or 16 in m.get("genre_ids", [])) else 0
        actors = [extra_actor] if extra_actor else []
        roles = [extra_role] if extra_role else []
        providers = [extra_provider] if extra_provider else []
        if "Comedy" in genres and "Comedian" not in roles:
            roles.append("Comedian")
        cur.execute("""
            INSERT INTO movies (
                tmdb_id, imdb_id, title, original_lang, release_year, release_date,
                popularity, vote_average, poster_path, backdrop_path, overview,
                genres, actors, is_animated, roles, providers
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tmdb_id) DO UPDATE SET
                popularity=MAX(movies.popularity, excluded.popularity),
                vote_average=CASE WHEN excluded.vote_average > 0 THEN excluded.vote_average ELSE movies.vote_average END,
                actors=CASE WHEN excluded.actors != '[]' AND (movies.actors IS NULL OR movies.actors = '[]') THEN excluded.actors ELSE movies.actors END,
                roles=COALESCE(excluded.roles, movies.roles),
                providers=CASE WHEN excluded.providers != '[]' THEN excluded.providers ELSE movies.providers END
        """, (
            tid, None, m.get("title", ""), m.get("original_language", ""),
            rel_year, rel_date, m.get("popularity", 0.0), m.get("vote_average", 0.0),
            m.get("poster_path"), m.get("backdrop_path"), m.get("overview", ""),
            json.dumps(genres), json.dumps(actors), is_anim, json.dumps(roles), json.dumps(providers)
        ))
    conn.commit()


def live_tmdb_hydrate(catalog_id, genre=None, year=None, search=None, provider=None):
    if not TMDB_API_KEY:
        return
    conn = get_conn()
    try:
        if search:
            # 1. Search person (actor/director/music) and pull their filmography with role
            people = tmdb_get("/search/person", {"query": search}).get("results", [])
            if people:
                person = people[0]
                gender = person.get("gender", 0)
                credits_data = tmdb_get(f"/person/{person['id']}/movie_credits")
                cast = credits_data.get("cast", [])
                cast.sort(key=lambda x: x.get("popularity", 0), reverse=True)
                cast_role = "Heroine" if gender == 1 else "Hero"
                upsert_tmdb_movies(conn, cast, extra_actor=person.get("name"), extra_role=cast_role)
                crew = credits_data.get("crew", [])
                directors = [c for c in crew if c.get("job") == "Director"]
                musicians = [c for c in crew if "Music" in (c.get("job") or "") or "Composer" in (c.get("job") or "")]
                upsert_tmdb_movies(conn, directors, extra_actor=person.get("name"), extra_role="Director")
                upsert_tmdb_movies(conn, musicians, extra_actor=person.get("name"), extra_role="Music Director")
            # 2. Also search movie titles directly
            m_res = tmdb_get("/search/movie", {"query": search}).get("results", [])
            upsert_tmdb_movies(conn, m_res)
        else:
            params = {"sort_by": "popularity.desc", "include_adult": "false"}
            if catalog_id.startswith("tamil"):
                params["with_original_language"] = "ta"
            elif catalog_id.startswith("hollywood"):
                params["with_original_language"] = "en"
                params["without_genres"] = "16"
            elif catalog_id.startswith("animated"):
                params["with_genres"] = "16"
            if provider and provider in OTT_PROVIDERS:
                from datetime import date
                params["with_watch_providers"] = OTT_PROVIDERS[provider]
                params["watch_region"] = "IN"
                params["primary_release_date.lte"] = date.today().isoformat()
                params["sort_by"] = "popularity.desc"
            elif catalog_id.endswith("-ott"):
                from datetime import date
                today = date.today().isoformat()
                params["with_watch_providers"] = ALL_OTT_IDS
                params["with_watch_monetization_types"] = "flatrate"
                params["with_release_type"] = "4"
                params["watch_region"] = "IN"
                params["primary_release_date.lte"] = today
                params["sort_by"] = "primary_release_date.desc"
            elif catalog_id.endswith("-latest"):
                params["sort_by"] = "primary_release_date.desc"
            elif catalog_id.endswith("-best"):
                params["sort_by"] = "vote_average.desc"
                params["vote_count.gte"] = 50
            if genre and genre in GENRE_NAME_TO_ID:
                gid = str(GENRE_NAME_TO_ID[genre])
                params["with_genres"] = f"{params['with_genres']},{gid}" if "with_genres" in params else gid
            elif genre and str(genre).isdigit() and len(str(genre)) == 4:
                params["primary_release_year"] = int(genre)
            if year and str(year).isdigit():
                params["primary_release_year"] = int(year)
            for page in range(1, 6):
                data = tmdb_get("/discover/movie", {**params, "page": page})
                res = data.get("results", [])
                if not res:
                    break
                upsert_tmdb_movies(conn, res, extra_provider=provider or ("ott" if catalog_id.endswith("-ott") else None))
                if page >= data.get("total_pages", 1):
                    break
    except Exception as e:
        print(f"[!] Live TMDB hydrate error: {e}")
    finally:
        conn.close()


# ------------------- LIVE OTT CATALOGS (TMDB, cached, no SQLite) -------------------
LIVE_OTT = {
    "tamil-ott": {"lang": "ta", "genres": None},
    "animated-ott-en": {"lang": "en", "genres": "16"},
}
OTT_CACHE_TTL = 2 * 3600
OTT_WINDOW_DAYS = 365
OTT_HIT_TTL = 7 * 86400
OTT_MISS_TTL = 1 * 86400
THEATRICAL_TO_OTT_DAYS = 45
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPCOMING_FILE = os.path.join(BASE_DIR, "upcoming_ott.json")

_OTT_CACHE = {}
_OTT_LOCK = threading.Lock()
_OTT_BUILD_LOCK = threading.Lock()
_OTT_INFO_CACHE = {}
_OTT_INFO_LOCK = threading.Lock()

IMDB_CACHE_FILE = os.path.join(BASE_DIR, ".imdb_rating_cache.json")
_IMDB_CACHE = {}
_IMDB_LOCK = threading.Lock()
_IMDB_LOADED = False
IMDB_TTL = 7 * 86400
IMDB_MISS_TTL = 86400


def _ott_cache_path(scope):
    return os.path.join(BASE_DIR, f".ott_cache_{scope}.json")


def _pretty_date(iso):
    from datetime import date
    try:
        d = date.fromisoformat(iso[:10])
        return d.strftime("%d %b %Y").lstrip("0")
    except Exception:
        return iso or ""


def _days_until(iso):
    from datetime import date
    try:
        return (date.fromisoformat(iso[:10]) - date.today()).days
    except Exception:
        return None


def _in_digital_info(tmdb_id, allow_provider_fallback=True):
    """Return {'date': 'YYYY-MM-DD'|None, 'platform': str|None} for India OTT."""
    now = time.time()
    with _OTT_INFO_LOCK:
        hit = _OTT_INFO_CACHE.get(tmdb_id)
    if hit:
        ttl = OTT_HIT_TTL if hit[1] else OTT_MISS_TTL
        if now - hit[0] < ttl:
            return hit[1]
    info = None
    try:
        rd = tmdb_get(f"/movie/{tmdb_id}/release_dates")
        best = None
        for c in rd.get("results", []) or []:
            if c.get("iso_3166_1") != "IN":
                continue
            for x in c.get("release_dates", []) or []:
                if x.get("type") == 4 and x.get("release_date"):
                    d = x["release_date"][:10]
                    if best is None or d < best[0]:
                        best = (d, (x.get("note") or "").strip())
        if best:
            info = {"date": best[0], "platform": best[1] or None}
        if info is None and allow_provider_fallback:
            wp = tmdb_get(f"/movie/{tmdb_id}/watch/providers")
            names = ((wp.get("results", {}).get("IN") or {}).get("flatrate") or [])
            if names:
                info = {"date": None, "platform": " / ".join(n["provider_name"] for n in names[:2])}
    except Exception as e:
        print(f"[!] OTT info error {tmdb_id}: {e}")
    with _OTT_INFO_LOCK:
        _OTT_INFO_CACHE[tmdb_id] = (now, info)
    return info


def _discover_all(params, max_pages=6):
    out = []
    for page in range(1, max_pages + 1):
        data = tmdb_get("/discover/movie", {**params, "page": page})
        res = data.get("results", []) or []
        if not res:
            break
        out.extend(res)
        try:
            total = int(data.get("total_pages", 1) or 1)
        except Exception:
            total = 1
        if page >= total:
            break
    return out


def _rating_tag(vote_average, vote_count):
    """'★ 8.2' when there are >=3 votes, else ''."""
    try:
        if not vote_average or int(vote_count or 0) < 3:
            return ""
        return "★ " + str(round(float(vote_average), 1))
    except Exception:
        return ""


def _imdb_cache_load():
    global _IMDB_CACHE, _IMDB_LOADED
    if _IMDB_LOADED:
        return
    _IMDB_LOADED = True
    try:
        with open(IMDB_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _IMDB_CACHE = data
    except Exception:
        pass


def _imdb_cache_save():
    try:
        tmp = IMDB_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_IMDB_CACHE, f, separators=(",", ":"))
        os.replace(tmp, IMDB_CACHE_FILE)
    except Exception:
        pass


def _cinemeta_get(url):
    """Returns (ok, data). ok=False means network/HTTP error after retries (do NOT cache as 'no rating'); data=None means 404/not found."""
    import urllib.request, urllib.error
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return True, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return True, None
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return False, None


def _imdb_rating_fetch(imdb_id, kind):
    """Returns (ok, rating_or_None). Cinemeta sometimes returns an empty shell ({}) under load -> retry, never cache as 'no rating'."""
    url = f"https://v3-cinemeta.strem.io/meta/{kind}/{imdb_id}.json"
    for attempt in range(3):
        ok, data = _cinemeta_get(url)
        if ok and isinstance(data, dict):
            meta = data.get("meta")
            if isinstance(meta, dict) and meta.get("name"):
                try:
                    v = meta.get("imdbRating")
                    if v is None:
                        return True, None
                    return True, float(v)
                except Exception:
                    return True, None
        time.sleep(1.5 * (attempt + 1))
    return False, None


def _norm(s):
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _first4(s):
    s = s or ""
    for i in range(len(s) - 3):
        if s[i:i + 4].isdigit():
            return s[i:i + 4]
    return ""


def _cinemeta_match(item, title, year):
    if _norm(item.get("name")) != _norm(title):
        return None
    iy = _first4(item.get("year") or item.get("releaseInfo") or "")
    if not iy:
        return item.get("imdb_id") if not year else None
    if year and iy != year:
        return None
    return item.get("imdb_id")


def _imdb_id_search(title, year, kind):
    """Returns (ok, imdb_id_or_None). Retries empty-shell responses."""
    url = "https://v3-cinemeta.strem.io/catalog/%s/top/search=%s.json" % (
        kind, urllib.parse.quote(title or ""))
    for attempt in range(3):
        ok, data = _cinemeta_get(url)
        if ok and isinstance(data, dict) and "metas" in data:
            for it in (data.get("metas") or []):
                mid = _cinemeta_match(it, title, year)
                if mid:
                    return True, mid
            return True, None
        time.sleep(1.5 * (attempt + 1))
    return False, None


def _attach_imdb_ratings(items, kind):
    """Enrich items in place with imdb_rating via Cinemeta (memory + disk cache, 7d/1d TTL)."""
    try:
        _imdb_cache_load()
        now = time.time()
        from concurrent.futures import ThreadPoolExecutor

        def ttl_for(v):
            return IMDB_TTL if v else IMDB_MISS_TTL

        # Phase A: resolve missing imdb_ids via Cinemeta search (max 5 workers)
        to_search = []
        for it in items:
            if it.get("imdb_id"):
                continue
            key = "s|%s|%s|%s" % (kind, _norm(it.get("title")), it.get("year") or "")
            hit = _IMDB_CACHE.get(key)
            if hit and now - float(hit.get("ts", 0)) < ttl_for(hit.get("v")):
                if hit.get("v"):
                    it["imdb_id"] = hit["v"]
            else:
                to_search.append((it, key))

        def _do_search(pair):
            it, key = pair
            ok, mid = _imdb_id_search(it.get("title") or "", it.get("year") or "", kind)
            return key, mid, it, ok

        with ThreadPoolExecutor(max_workers=3) as ex:
            for key, mid, it, ok in ex.map(_do_search, to_search):
                if ok:
                    _IMDB_CACHE[key] = {"ts": now, "v": mid}
                    if mid:
                        it["imdb_id"] = mid

        # Phase B: fetch ratings for items that now have an imdb_id (max 3 workers; Cinemeta 403s above ~3 parallel)
        to_rate = []
        for it in items:
            mid = it.get("imdb_id")
            if not mid:
                continue
            key = "r|%s|%s" % (kind, mid)
            hit = _IMDB_CACHE.get(key)
            if hit and now - float(hit.get("ts", 0)) < ttl_for(hit.get("v")):
                continue
            to_rate.append((it, key, mid))

        def _do_rate(pair):
            it, key, mid = pair
            ok, v = _imdb_rating_fetch(mid, kind)
            return key, v, ok

        with ThreadPoolExecutor(max_workers=3) as ex:
            for key, v, ok in ex.map(_do_rate, to_rate):
                if ok:
                    _IMDB_CACHE[key] = {"ts": now, "v": v}

        for it in items:
            mid = it.get("imdb_id")
            it["imdb_rating"] = None
            if mid:
                hit = _IMDB_CACHE.get("r|%s|%s" % (kind, mid))
                if hit:
                    it["imdb_rating"] = hit.get("v")

        _imdb_cache_save()
    except Exception as e:
        print(f"[!] attach_imdb_ratings error: {e}")


def _item_rating_tag(it):
    """'★ 9.2' from imdb_rating when present, else TMDB _rating_tag fallback."""
    try:
        if it.get("imdb_rating"):
            return "★ " + str(round(float(it["imdb_rating"]), 1))
    except Exception:
        pass
    return _rating_tag(it.get("vote_average"), it.get("vote_count"))


def _make_ott_item(m, info=None, expected_date=None):
    rel = m.get("release_date") or ""
    gids = m.get("genre_ids")
    if gids is None:
        gids = [g.get("id") for g in (m.get("genres") or []) if g.get("id")]
    return {
        "tmdb_id": int(m["id"]),
        "imdb_id": m.get("imdb_id"),
        "title": m.get("title") or m.get("original_title") or "",
        "poster_path": m.get("poster_path"),
        "backdrop_path": m.get("backdrop_path"),
        "overview": m.get("overview") or "",
        "theatrical_date": rel,
        "release_year": int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None,
        "vote_average": m.get("vote_average") or 0.0,
        "vote_count": int(m.get("vote_count") or 0),
        "genre_ids": [g for g in (gids or []) if g],
        "ott_date": (info or {}).get("date") or expected_date,
        "ott_platform": (info or {}).get("platform"),
        "expected": bool(expected_date) and not (info or {}).get("date"),
    }


def _load_upcoming_overrides():
    if not os.path.exists(UPCOMING_FILE):
        return []
    try:
        with open(UPCOMING_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data = data.get("items", [])
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"[!] upcoming_ott.json error: {e}")
        return []


def _build_ott_items(scope):
    from datetime import date, timedelta
    conf = LIVE_OTT[scope]
    today = date.today()
    params = {
        "with_original_language": conf["lang"],
        "with_watch_providers": ALL_OTT_IDS,
        "with_watch_monetization_types": "flatrate",
        "with_release_type": "4",
        "watch_region": "IN",
        "sort_by": "primary_release_date.desc",
        "include_adult": "false",
        "primary_release_date.gte": (today - timedelta(days=OTT_WINDOW_DAYS)).isoformat(),
        "primary_release_date.lte": today.isoformat(),
    }
    if conf["genres"]:
        params["with_genres"] = conf["genres"]
    movies = _discover_all(params, max_pages=6)
    from concurrent.futures import ThreadPoolExecutor

    def _infos(ids, workers=8, **kw):
        uniq = list(dict.fromkeys(ids))
        if not uniq:
            return {}
        with ThreadPoolExecutor(max_workers=workers) as ex:
            return dict(zip(uniq, ex.map(lambda i: _in_digital_info(i, **kw), uniq)))

    infos = _infos([int(m["id"]) for m in movies])

    items = {}
    for m in movies:
        mid = int(m["id"])
        items[mid] = _make_ott_item(m, info=infos.get(mid))

    # Films in theatres (last 60 days) with no OTT info yet -> estimated OTT date
    est_params = {k: v for k, v in params.items() if k not in ("with_watch_providers", "with_watch_monetization_types")}
    est_params["with_release_type"] = "3"
    est_params["sort_by"] = "popularity.desc"
    est_params["primary_release_date.gte"] = (today - timedelta(days=60)).isoformat()
    est_movies = [m for m in _discover_all(est_params, max_pages=2)[:20] if int(m["id"]) not in items]
    est_infos = _infos([int(m["id"]) for m in est_movies], allow_provider_fallback=False)
    for m in est_movies:
        mid = int(m["id"])
        info = est_infos.get(mid)
        if info and (info.get("date") or info.get("platform")):
            continue
        rel = m.get("release_date") or ""
        try:
            base = date.fromisoformat(rel[:10])
        except Exception:
            continue
        est = base + timedelta(days=THEATRICAL_TO_OTT_DAYS)
        if est < today:
            continue
        items[mid] = _make_ott_item(m, expected_date=est.isoformat())

    # Manual overrides / exact dates: upcoming_ott.json
    for e in _load_upcoming_overrides():
        cat = e.get("catalog") or e.get("scope")
        if cat and cat != scope:
            continue
        eid = e.get("tmdb_id") or e.get("id")
        if not eid:
            continue
        try:
            eid = int(str(eid).replace("tmdb:", ""))
        except Exception:
            continue
        d = e.get("ott_date")
        plat = e.get("platform")
        if eid in items:
            if d:
                items[eid]["ott_date"] = d
                items[eid]["expected"] = False
            if plat:
                items[eid]["ott_platform"] = plat
            continue
        try:
            det = tmdb_get(f"/movie/{eid}")
        except Exception:
            continue
        items[eid] = _make_ott_item(det, info={"date": d, "platform": plat})

    today_iso = today.isoformat()
    upcoming = sorted(
        [i for i in items.values() if i.get("ott_date") and i["ott_date"] >= today_iso],
        key=lambda x: x["ott_date"],
    )
    rest = [i for i in items.values() if not (i.get("ott_date") and i["ott_date"] >= today_iso)]
    rest.sort(key=lambda x: x.get("ott_date") or "", reverse=True)
    return upcoming + rest


def _load_ott_disk(scope):
    path = _ott_cache_path(scope)
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") or []
        if not items:
            return None
        ts = float(data.get("ts") or os.path.getmtime(path))
        return (ts, items)
    except Exception as e:
        print(f"[!] OTT disk cache read error: {e}")
        return None


def _save_ott_disk(scope, ts, items):
    path = _ott_cache_path(scope)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "items": items}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        print(f"[!] OTT disk cache write error: {e}")


def _rebuild_ott(scope):
    with _OTT_BUILD_LOCK:
        now = time.time()
        with _OTT_LOCK:
            hit = _OTT_CACHE.get(scope)
        if hit and now - hit[0] < OTT_CACHE_TTL:
            return hit[1]
        items = _build_ott_items(scope)
        ts = time.time()
        with _OTT_LOCK:
            _OTT_CACHE[scope] = (ts, items)
        _save_ott_disk(scope, ts, items)
        print(f"[+] OTT cache rebuilt: {scope} ({len(items)} items)")
        return items


def get_ott_items(scope):
    now = time.time()
    with _OTT_LOCK:
        hit = _OTT_CACHE.get(scope)
    if hit and hit[1]:
        return hit[1]
    disk = _load_ott_disk(scope)
    if disk:
        with _OTT_LOCK:
            _OTT_CACHE.setdefault(scope, disk)
        return disk[1]
    return _rebuild_ott(scope)


def _latest_cache_path(scope):
    return os.path.join(BASE_DIR, f".latest_cache_{scope}.json")


def _load_latest_disk(scope):
    path = _latest_cache_path(scope)
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") or []
        if not items:
            return None
        ts = float(data.get("ts") or os.path.getmtime(path))
        return (ts, items)
    except Exception as e:
        print(f"[!] Latest disk cache read error: {e}")
        return None


def _save_latest_disk(scope, ts, items):
    path = _latest_cache_path(scope)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "items": items}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        print(f"[!] Latest disk cache write error: {e}")


def _series_cache_path(cid):
    return os.path.join(BASE_DIR, f".series_cache_{cid}.json")


def _load_series_disk(cid):
    path = _series_cache_path(cid)
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("ts") or os.path.getmtime(path))
        if time.time() - ts >= SERIES_CACHE_TTL:
            return None
        return (ts, data.get("data"))
    except Exception as e:
        print(f"[!] Series disk cache read error: {e}")
        return None


def _save_series_disk(cid, ts, data):
    path = _series_cache_path(cid)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "data": data}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        print(f"[!] Series disk cache write error: {e}")


def _rebuild_latest(scope):
    with _LATEST_BUILD_LOCK:
        now = time.time()
        with _LATEST_LOCK:
            hit = _LATEST_CACHE.get(scope)
        if hit and now - hit[0] < LATEST_CACHE_TTL:
            return hit[1]
        items = _build_latest_items(scope)
        ts = time.time()
        with _LATEST_LOCK:
            _LATEST_CACHE[scope] = (ts, items)
        _save_latest_disk(scope, ts, items)
        print(f"[+] Latest cache rebuilt: {scope} ({len(items)} items)")
        return items


def get_latest_items(scope):
    now = time.time()
    with _LATEST_LOCK:
        hit = _LATEST_CACHE.get(scope)
    if hit and hit[1]:
        return hit[1]
    disk = _load_latest_disk(scope)
    if disk:
        with _LATEST_LOCK:
            _LATEST_CACHE.setdefault(scope, disk)
        return disk[1]
    return _rebuild_latest(scope)


def _ott_refresher():
    while True:
        for scope in list(LIVE_OTT):
            try:
                with _OTT_LOCK:
                    hit = _OTT_CACHE.get(scope)
                age = (time.time() - hit[0]) if hit else 10 ** 9
                if age > OTT_CACHE_TTL:
                    _rebuild_ott(scope)
            except Exception as e:
                print(f"[!] OTT refresh failed ({scope}): {e}")
        for scope in list(LATEST_LIVE):
            try:
                with _LATEST_LOCK:
                    hit = _LATEST_CACHE.get(scope)
                age = (time.time() - hit[0]) if hit else 10 ** 9
                if age > LATEST_CACHE_TTL:
                    _rebuild_latest(scope)
            except Exception as e:
                print(f"[!] Latest refresh failed ({scope}): {e}")
        for scope in list(MUSTWATCH):
            try:
                with _MUSTWATCH_LOCK:
                    hit = _MUSTWATCH_CACHE.get(scope)
                age = (time.time() - hit[0]) if hit else 10 ** 9
                if age > MUSTWATCH_CACHE_TTL:
                    _rebuild_mustwatch(scope)
            except Exception as e:
                print(f"[!] MustWatch refresh failed ({scope}): {e}")
        time.sleep(300)


def _series_refresher():
    """Prewarm/refresh the series row(s) in parallel with the OTT/Latest refresher so every Home row is ready right after boot."""
    while True:
        for cid in list(SERIES_CATALOGS):
            try:
                with _SERIES_LOCK:
                    hit = _SERIES_CACHE.get(cid)
                age = (time.time() - hit[0]) if hit else 10 ** 9
                if age > SERIES_CACHE_TTL:
                    query_series_catalog(cid)
            except Exception as e:
                print(f"[!] Series refresh failed ({cid}): {e}")
        time.sleep(300)


def _shape_ott_meta(it):
    d = it.get("ott_date")
    plat = it.get("ott_platform") or ""
    n = _days_until(d) if d else None
    est = bool(it.get("expected"))
    if n is not None and n > 0:
        tag = ("⏳ " + ("Expected " if est else "") + f"OTT in {n} day{'s' if n != 1 else ''} ({_pretty_date(d)})")
        info = ("~" if est else "") + f"in {n}d" + (" est." if est else "") + (f" · {plat}" if plat else "")
    elif n == 0:
        tag = f"🔥 OTT today ({_pretty_date(d)})"
        info = "OTT today" + (f" · {plat}" if plat else "")
    elif n is not None:
        tag = "✅ Streaming" + (f" on {plat}" if plat else "") + f" · {abs(n)}d ago ({_pretty_date(d)})"
        info = (f"{plat} · " if plat else "") + _pretty_date(d)
    else:
        tag = "✅ Streaming now" + (f" on {plat}" if plat else "")
        yr = it.get("release_year")
        info = ((plat + (f" · {yr}" if yr else "")) if plat else "OTT")
    rt = _rating_tag(it.get("vote_average"), it.get("vote_count"))
    info = f"{rt} · {info}" if rt else info
    desc = tag + (("\n\n" + it["overview"]) if it.get("overview") else "")
    return {
        "id": it["imdb_id"] if it.get("imdb_id") else f"tmdb:{it['tmdb_id']}",
        "type": "movie",
        "name": it["title"],
        "poster": f"{TMDB_IMG}/w500{it['poster_path']}" if it.get("poster_path") else None,
        "background": f"{TMDB_IMG}/w1280{it['backdrop_path']}" if it.get("backdrop_path") else None,
        "description": desc,
        "releaseInfo": info,
        "imdbRating": str(round(it["vote_average"], 1)) if it.get("vote_average") else None,
    }


def _resolve_imdb_id(tmdb_id, kind="movie"):
    """IMDb id for a TMDB id: SQLite movies table first, then TMDB external_ids (24h TTL cache)."""
    now = time.time()
    key = (kind, int(tmdb_id))
    with _EXTID_LOCK:
        hit = _EXTID_CACHE.get(key)
    if hit and now - hit[0] < _EXTID_TTL:
        return hit[1]
    imdb = None
    if kind == "movie":
        # NOTE: the movies table only holds movie TMDB ids; TV ids are a separate
        # namespace and would map to the wrong title, so never use it for kind="tv".
        try:
            conn = get_conn()
            try:
                row = conn.execute("SELECT imdb_id FROM movies WHERE tmdb_id = ?", (int(tmdb_id),)).fetchone()
            finally:
                conn.close()
            if row and row["imdb_id"]:
                imdb = row["imdb_id"]
        except Exception:
            pass
    if not imdb and TMDB_API_KEY:
        try:
            data = tmdb_get(f"/{kind}/{int(tmdb_id)}/external_ids")
            imdb = data.get("imdb_id") or None
        except Exception as e:
            print(f"[!] external_ids error {kind}/{tmdb_id}: {e}")
    with _EXTID_LOCK:
        _EXTID_CACHE[key] = (now, imdb)
    return imdb


def _build_latest_items(scope):
    from datetime import date, timedelta
    conf = LATEST_LIVE[scope]
    today = date.today()
    params = {
        "with_original_language": conf["lang"],
        "sort_by": "primary_release_date.desc",
        "include_adult": "false",
        "primary_release_date.gte": (today - timedelta(days=LATEST_WINDOW_DAYS)).isoformat(),
        "primary_release_date.lte": today.isoformat(),
    }
    if conf.get("genres"):
        params["with_genres"] = conf["genres"]
    if conf.get("exclude"):
        params["without_genres"] = conf["exclude"]
    movies = _discover_all(params, max_pages=LATEST_MAX_PAGES)
    _mids = list(dict.fromkeys(int(m["id"]) for m in movies))
    _imap = {}
    if _mids:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=12) as _ex:
            _imap = dict(zip(_mids, _ex.map(_resolve_imdb_id, _mids)))
    items = []
    for m in movies:
        it = _make_ott_item(m, info=None)
        it["imdb_id"] = _imap.get(int(m["id"])) or it.get("imdb_id")
        items.append(it)
    _attach_imdb_ratings(items, kind="movie")
    items.sort(key=lambda x: x.get("theatrical_date") or "", reverse=True)
    return items


def _shape_latest_meta(item):
    return {
        "id": item.get("imdb_id") or f"tmdb:{item['tmdb_id']}",
        "type": "movie",
        "name": item["title"],
        "poster": f"{TMDB_IMG}/w500{item['poster_path']}" if item.get("poster_path") else None,
        "background": f"{TMDB_IMG}/w1280{item['backdrop_path']}" if item.get("backdrop_path") else None,
        "description": item.get("overview") or "",
        "releaseInfo": (lambda rt, year: f"{rt} · {year}" if rt and year else (rt or year))(
            _item_rating_tag(item),
            str(item["release_year"]) if item.get("release_year") else "",
        ),
        "imdbRating": str(round(float(item["imdb_rating"]), 1)) if item.get("imdb_rating") else (str(round(item["vote_average"], 1)) if item.get("vote_average") else None),
    }


def query_latest_live(catalog_id, genre=None, year=None, search=None, skip=0):
    items = get_latest_items(catalog_id)
    out = items
    if genre and genre in GENRE_NAME_TO_ID:
        gid = GENRE_NAME_TO_ID[genre]
        out = [i for i in out if gid in (i.get("genre_ids") or [])]
    if year and str(year).isdigit():
        out = [i for i in out if str(i.get("release_year")) == str(year)]
    if search:
        s = search.lower()
        out = [i for i in out if s in (i.get("title") or "").lower() or s in (i.get("overview") or "").lower()]
    return {"metas": [_shape_latest_meta(i) for i in out[skip:skip + 100]]}


def _filter_ott_items(items, genre=None, year=None, search=None):
    out = items
    if genre and genre in PLATFORM_ALIASES:
        aliases = [a.lower() for a in PLATFORM_ALIASES[genre]]
        out = [i for i in out if any(a in (i.get("ott_platform") or "").lower() for a in aliases)]
    elif genre:
        if genre.isdigit() and len(genre) == 4:
            out = [i for i in out if str(i.get("release_year")) == genre]
        elif genre in GENRE_NAME_TO_ID:
            gid = GENRE_NAME_TO_ID[genre]
            out = [i for i in out if gid in (i.get("genre_ids") or [])]
    if year and str(year).isdigit():
        out = [i for i in out if str(i.get("release_year")) == str(year)]
    if search:
        s = search.lower()
        out = [i for i in out if s in (i.get("title") or "").lower() or s in (i.get("overview") or "").lower()]
    return out


def _query_ott_platform(catalog_id, platform, year=None, skip=0):
    conf = LIVE_OTT.get(catalog_id)
    if not conf or platform not in PLATFORM_PROVIDER_IDS:
        return None
    provider_id = PLATFORM_PROVIDER_IDS[platform]
    from datetime import date
    today = date.today().isoformat()
    params = {
        "with_original_language": conf["lang"],
        "with_watch_providers": provider_id,
        "with_watch_monetization_types": "flatrate",
        "watch_region": "IN",
        "sort_by": "primary_release_date.desc",
        "include_adult": "false",
        "primary_release_date.lte": today,
    }
    if conf.get("genres"):
        params["with_genres"] = conf["genres"]
    if year and str(year).isdigit():
        params["primary_release_date.gte"] = f"{year}-01-01"
        params["primary_release_date.lte"] = f"{year}-12-31"

    now = time.time()
    first_page = skip // 20 + 1
    offset = skip % 20
    pages = list(range(first_page, first_page + 5))  # up to ~100 items

    cached = {}
    missing = []
    with _PLAT_LOCK:
        for p in pages:
            key = (catalog_id, platform, p, str(year or ""))
            hit = _PLAT_CACHE.get(key)
            if hit and now - hit.get("ts", 0) < PLAT_CACHE_TTL:
                cached[p] = (hit.get("results", []), int(hit.get("total_pages", 1)))
            else:
                missing.append(p)

    def _fetch(p):
        try:
            data = tmdb_get("/discover/movie", {**params, "page": p})
        except Exception:
            return p, [], 1
        res = data.get("results", []) or []
        try:
            total = int(data.get("total_pages", 1) or 1)
        except Exception:
            total = 1
        return p, res, total

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=5) as ex:
        for p, res, total in ex.map(_fetch, missing):
            if res:
                key = (catalog_id, platform, p, str(year or ""))
                with _PLAT_LOCK:
                    _PLAT_CACHE[key] = {"ts": time.time(), "results": res, "total_pages": total}
                cached[p] = (res, total)

    ordered = []
    for p in pages:
        if p not in cached:
            break
        res, total = cached[p]
        if not res:
            break
        ordered.extend(res)
        if p >= total:
            break

    picked = ordered[offset: offset + 100]
    metas = [_shape_ott_meta(_make_ott_item(m, info={"platform": platform})) for m in picked]
    return {"metas": metas}


def query_ott_live(catalog_id, genre=None, year=None, search=None, skip=0):
    if genre in PLATFORM_PROVIDER_IDS and not search:
        res = _query_ott_platform(catalog_id, genre, year=year, skip=skip)
        if res is not None:
            return res
    items = _filter_ott_items(get_ott_items(catalog_id), genre=genre, year=year, search=search)
    return {"metas": [_shape_ott_meta(i) for i in items[skip:skip + 100]]}



# ------------------- MUST WATCH ROWS (box-office gross ranked, already on OTT) -------------------
MUSTWATCH = {
    "mustwatch-tamil": {"lang": "ta", "genres": None, "exclude": None},
    "mustwatch-animated": {"lang": "en", "genres": "16", "exclude": None},
    "mustwatch-hollywood": {"lang": "en", "genres": None, "exclude": "16"},
}
MUSTWATCH_WINDOW_DAYS = 180
MUSTWATCH_CACHE_TTL = 6 * 3600
MUSTWATCH_MAX_PAGES = 4
MUSTWATCH_DETAIL_LIMIT = 80
_MUSTWATCH_CACHE = {}
_MUSTWATCH_LOCK = threading.Lock()
_MUSTWATCH_BUILD_LOCK = threading.Lock()


def _mustwatch_cache_path(scope):
    return os.path.join(BASE_DIR, f".mustwatch_cache_{scope}.json")


def _load_mustwatch_disk(scope):
    path = _mustwatch_cache_path(scope)
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") or []
        if not items:
            return None
        ts = float(data.get("ts") or os.path.getmtime(path))
        return (ts, items)
    except Exception as e:
        print(f"[!] MustWatch disk cache read error: {e}")
        return None


def _save_mustwatch_disk(scope, ts, items):
    path = _mustwatch_cache_path(scope)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "items": items}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        print(f"[!] MustWatch disk cache write error: {e}")


def _build_mustwatch_items(scope):
    """Movies already on OTT (India) in the last MUSTWATCH_WINDOW_DAYS, ranked by box-office gross."""
    from datetime import date, timedelta
    from concurrent.futures import ThreadPoolExecutor
    conf = MUSTWATCH[scope]
    today = date.today()
    params = {
        "with_original_language": conf["lang"],
        "with_watch_providers": ALL_OTT_IDS,
        "with_watch_monetization_types": "flatrate",
        "with_release_type": "4",
        "watch_region": "IN",
        "sort_by": "popularity.desc",
        "include_adult": "false",
        "primary_release_date.gte": (today - timedelta(days=MUSTWATCH_WINDOW_DAYS)).isoformat(),
        "primary_release_date.lte": today.isoformat(),
    }
    if conf.get("genres"):
        params["with_genres"] = conf["genres"]
    if conf.get("exclude"):
        params["without_genres"] = conf["exclude"]

    movies = _discover_all(params, max_pages=MUSTWATCH_MAX_PAGES)
    if not movies:
        return []
    # most-popular candidates first, then per-movie details (gross revenue + providers)
    movies.sort(key=lambda m: float(m.get("popularity") or 0), reverse=True)
    movies = movies[:MUSTWATCH_DETAIL_LIMIT]

    def _detail(m):
        mid = int(m["id"])
        try:
            return mid, tmdb_get(f"/movie/{mid}", {"append_to_response": "watch/providers"})
        except Exception as e:
            print(f"[!] MustWatch detail failed {mid}: {e}")
            return mid, None

    details = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for mid, d in ex.map(_detail, movies):
            if d:
                details[mid] = d

    items = []
    for m in movies:
        mid = int(m["id"])
        d = details.get(mid)
        if not d:
            continue
        it = _make_ott_item(d, info=None)
        it["revenue"] = int(d.get("revenue") or 0)
        it["popularity"] = float(d.get("popularity") or 0)
        it["imdb_id"] = d.get("imdb_id") or it.get("imdb_id")
        it["year"] = str(it.get("release_year") or "")
        wp = ((d.get("watch/providers") or {}).get("results") or {}).get("IN") or {}
        flat = wp.get("flatrate") or []
        names = []
        for x in flat:
            nm = x.get("provider_name") or ""
            if not nm or "with ads" in nm.lower():
                continue
            if nm not in names:
                names.append(nm)
        it["ott_platform"] = " / ".join(names[:2]) if names else None
        items.append(it)

    # rank: movies with box-office gross first (highest gross), then popularity / votes
    items.sort(key=lambda x: (1 if x.get("revenue") else 0, x.get("revenue") or 0,
                              x.get("popularity") or 0, x.get("vote_count") or 0), reverse=True)
    _attach_imdb_ratings(items, kind="movie")
    return items


def _rebuild_mustwatch(scope):
    with _MUSTWATCH_BUILD_LOCK:
        now = time.time()
        with _MUSTWATCH_LOCK:
            hit = _MUSTWATCH_CACHE.get(scope)
        if hit and now - hit[0] < MUSTWATCH_CACHE_TTL:
            return hit[1]
        items = _build_mustwatch_items(scope)
        ts = time.time()
        with _MUSTWATCH_LOCK:
            _MUSTWATCH_CACHE[scope] = (ts, items)
        _save_mustwatch_disk(scope, ts, items)
        print(f"[+] MustWatch cache rebuilt: {scope} ({len(items)} items)")
        return items


def get_mustwatch_items(scope):
    with _MUSTWATCH_LOCK:
        hit = _MUSTWATCH_CACHE.get(scope)
    if hit and hit[1]:
        return hit[1]
    disk = _load_mustwatch_disk(scope)
    if disk:
        with _MUSTWATCH_LOCK:
            _MUSTWATCH_CACHE.setdefault(scope, disk)
        return disk[1]
    return _rebuild_mustwatch(scope)


def _shape_mustwatch_meta(item):
    rev = int(item.get("revenue") or 0)
    if rev >= 1_000_000_000:
        gross = f"${rev / 1e9:.2f}B"
    elif rev >= 1_000_000:
        gross = f"${rev / 1e6:.0f}M"
    elif rev > 0:
        gross = f"${rev / 1000:.0f}K"
    else:
        gross = ""
    plat = item.get("ott_platform") or ""
    year = str(item.get("release_year") or "")
    rt = _item_rating_tag(item)
    info = " · ".join([b for b in (rt, gross, plat, year) if b])
    desc_lines = []
    if gross:
        desc_lines.append(f"🏆 Must Watch · Box office {gross}")
    if plat:
        desc_lines.append(f"Streaming on {plat}")
    desc = item.get("overview") or ""
    if desc_lines:
        desc = " · ".join(desc_lines) + ("\n\n" + desc if desc else "")
    return {
        "id": item.get("imdb_id") or f"tmdb:{item['tmdb_id']}",
        "type": "movie",
        "name": item["title"],
        "poster": f"{TMDB_IMG}/w500{item['poster_path']}" if item.get("poster_path") else None,
        "background": f"{TMDB_IMG}/w1280{item['backdrop_path']}" if item.get("backdrop_path") else None,
        "description": desc,
        "releaseInfo": info,
        "imdbRating": (str(round(float(item["imdb_rating"]), 1)) if item.get("imdb_rating")
                       else (str(round(item["vote_average"], 1)) if item.get("vote_average") else None)),
    }


def query_mustwatch(catalog_id, genre=None, year=None, search=None, skip=0):
    items = get_mustwatch_items(catalog_id)
    out = items
    if genre and genre in GENRE_NAME_TO_ID:
        gid = GENRE_NAME_TO_ID[genre]
        out = [i for i in out if gid in (i.get("genre_ids") or [])]
    if year and str(year).isdigit():
        out = [i for i in out if str(i.get("release_year")) == str(year)]
    if search:
        s = search.lower()
        out = [i for i in out if s in (i.get("title") or "").lower() or s in (i.get("overview") or "").lower()]
    return {"metas": [_shape_mustwatch_meta(i) for i in out[skip:skip + 100]]}


extra_default = [
    {"name": "genre", "options": GENRES + ROLE_PRESETS + YEARS, "isRequired": False},
    {"name": "search", "isRequired": False},
    {"name": "skip", "isRequired": False},
]
extra_ott_tamil = [
    {"name": "genre", "options": PLATFORMS_TAMIL + GENRES + YEARS, "isRequired": False},
    {"name": "search", "isRequired": False},
    {"name": "skip", "isRequired": False},
]
extra_ott_anim = [
    {"name": "genre", "options": PLATFORMS_ANIM + GENRES + YEARS, "isRequired": False},
    {"name": "search", "isRequired": False},
    {"name": "skip", "isRequired": False},
]
extra_series = [
    {"name": "genre", "options": GENRES + YEARS, "isRequired": False},
    {"name": "search", "isRequired": False},
    {"name": "skip", "isRequired": False},
]


def get_manifest():
    return {
        "id": "org.nuvio.curatedcatalog",
        "version": "2.1.1",
        "name": "Nuvio Curated Catalogs",
        "description": "Tamil, Hollywood, Animated & OTT Movies/Series (TMDB + IMDb IDs)",
        "resources": ["catalog", "meta", "stream"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb:", "einthusan-"],
        "catalogs": [
            {"type": "movie", "id": "mustwatch-tamil", "name": "Must Watch · Tamil", "extra": extra_default},
            {"type": "movie", "id": "tamil-latest", "name": "Tamil Movies · Latest", "extra": extra_default},
            {"type": "movie", "id": "tamil-ott", "name": "Tamil OTT Releases", "extra": extra_ott_tamil},
            {"type": "series", "id": "tamil-series", "name": "Tamil Series · Latest", "extra": extra_series},
            {"type": "movie", "id": "mustwatch-animated", "name": "Must Watch · Animated", "extra": extra_default},
            {"type": "movie", "id": "animated-latest", "name": "Animated Movies · Latest", "extra": extra_default},
            {"type": "movie", "id": "animated-ott-en", "name": "Animated OTT Releases", "extra": extra_ott_anim},
            {"type": "movie", "id": "mustwatch-hollywood", "name": "Must Watch · Hollywood", "extra": extra_default},
            # NEW: Einthusan TV Live — appended LAST so existing rows keep order
            {"type": "movie", "id": LIVE_CATALOG_ID, "name": "Einthusan TV · Live", "extra": extra_default},
        ],
    }


def get_tv_manifest():
    """Pure standalone addon manifest for Einthusan TV · Live (own id under /tv/)."""
    return {
        "id": "org.einthusan.tv.live",
        "version": "1.0.0",
        "name": "Einthusan TV \u00b7 Live",
        "description": "24/7 random Tamil movies from Einthusan \u2014 one new movie every 30 minutes, shuffled random scenes.",
        "logo": "http://129.203.7.49:8080/poster.svg",
        "resources": ["catalog", "meta", "stream"],
        "types": ["movie"],
        "idPrefixes": ["einthusan-"],
        "catalogs": [
            {"type": "movie", "id": LIVE_CATALOG_ID, "name": "Einthusan TV \u00b7 Live", "extra": []},
        ],
    }


def query_catalog(catalog_id: str, genre: str = None, year: str = None, search: str = None, skip: int = 0):
    # NEW: Einthusan TV Live catalog — returns one live item
    if catalog_id == LIVE_CATALOG_ID:
        now = time.time()
        block = int(now // BLOCK_SECONDS)
        info = get_live_block_info(block)
        if info:
            return {"metas": [{
                "id": LIVE_ITEM_ID,
                "type": "movie",
                "name": "Einthusan TV \u00b7 Live",
                "poster": "http://129.203.7.49:8080/poster.svg",
                "background": "http://129.203.7.49:8080/poster.svg",
                "description": "24/7 random Tamil movies from Einthusan. A new movie every 30 minutes.",
                "releaseInfo": str(info.get("year") or ""),
                "imdbRating": None,
            }]}
        return {"metas": []}
    conn = get_conn()
    where = []
    params = []

    if catalog_id.startswith("tamil"):
        where.append("original_lang = 'ta'")
    elif catalog_id.startswith("hollywood"):
        where.append("original_lang = 'en' AND is_animated = 0")
    elif catalog_id.startswith("animated"):
        where.append("is_animated = 1")

    provider = None
    for p_key in OTT_PROVIDERS:
        if catalog_id.endswith(f"-{p_key}"):
            provider = p_key
            where.append("providers LIKE ?")
            params.append(f'%"{p_key}"%')
            break

    order_by = "popularity DESC"
    if catalog_id.endswith("-ott") or provider:
        if catalog_id.endswith("-ott"):
            where.append("providers IS NOT NULL AND providers != '[]' AND release_date != '' AND release_date <= date('now')")
        order_by = "release_date DESC, popularity DESC"
    elif catalog_id.endswith("-latest"):
        order_by = "release_date DESC, popularity DESC"
    elif catalog_id.endswith("-best"):
        order_by = "vote_average DESC, popularity DESC"

    if genre:
        if genre.isdigit() and len(genre) == 4:
            where.append("release_year = ?")
            params.append(int(genre))
        elif ":" in genre:
            person_name = genre.split(":", 1)[1].strip()
            live_tmdb_hydrate(catalog_id, search=person_name)
            where.append("(title LIKE ? OR actors LIKE ?)")
            q = f"%{person_name}%"
            params.extend([q, q])
        else:
            where.append("genres LIKE ?")
            params.append(f'%"{genre}"%')

    if year and year.isdigit():
        where.append("release_year = ?")
        params.append(int(year))

    if search:
        where.append("(title LIKE ? OR actors LIKE ?)")
        q = f"%{search}%"
        params.extend([q, q])

    where_sql = " AND ".join(where) if where else "1=1"
    sql = f"""
        SELECT tmdb_id, imdb_id, title, release_year, vote_average, poster_path, backdrop_path, overview
        FROM movies
        WHERE {where_sql}
        ORDER BY {order_by}
        LIMIT 100 OFFSET ?
    """
    params.append(skip)
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    if (search or provider or len(rows) < 15) and skip == 0:
        live_tmdb_hydrate(catalog_id, genre=genre, year=year, search=search, provider=provider)
        conn = get_conn()
        rows = conn.execute(sql, params).fetchall()
        conn.close()

    metas = []
    for r in rows:
        item_id = r["imdb_id"] if r["imdb_id"] else f"tmdb:{r['tmdb_id']}"
        metas.append({
            "id": item_id,
            "type": "movie",
            "name": r["title"],
            "poster": f"{TMDB_IMG}/w500{r['poster_path']}" if r["poster_path"] else None,
            "background": f"{TMDB_IMG}/w1280{r['backdrop_path']}" if r["backdrop_path"] else None,
            "description": r["overview"] or "",
            "releaseInfo": str(r["release_year"]) if r["release_year"] else "",
            "imdbRating": str(round(r["vote_average"], 1)) if r["vote_average"] else None,
        })
    return {"metas": metas}


def query_series_catalog(catalog_id: str, genre: str = None, year: str = None, search: str = None, skip: int = 0):
    """Fetch TV series directly from TMDB /discover/tv or /search/tv."""
    if not TMDB_API_KEY:
        return {"metas": []}
    cacheable = not (genre or year or search) and not skip
    if cacheable:
        now = time.time()
        with _SERIES_LOCK:
            hit = _SERIES_CACHE.get(catalog_id)
        if hit and now - hit[0] < SERIES_CACHE_TTL:
            return hit[1]
        disk = _load_series_disk(catalog_id)
        if disk:
            with _SERIES_LOCK:
                _SERIES_CACHE[catalog_id] = disk
            return disk[1]
    page = (skip // 20) + 1
    results = []
    try:
        if search:
            data = tmdb_get("/search/tv", {"query": search, "page": page, "include_adult": "false"})
            results = data.get("results", [])
        else:
            latest_series = catalog_id in ("tamil-series", "hollywood-series", "animated-series")
            params = {
                "sort_by": "first_air_date.desc" if latest_series else "popularity.desc",
                "include_adult": "false",
            }
            if latest_series:
                from datetime import date, timedelta
                today = date.today()
                params["first_air_date.gte"] = (today - timedelta(days=365)).isoformat()
                params["first_air_date.lte"] = today.isoformat()
            if catalog_id.startswith("tamil"):
                params["with_original_language"] = "ta"
            elif catalog_id.startswith("hollywood"):
                params["with_original_language"] = "en"
                params["without_genres"] = "16"
            elif catalog_id.startswith("animated"):
                params["with_genres"] = "16"
            if genre and genre in GENRE_NAME_TO_ID:
                gid = str(GENRE_NAME_TO_ID[genre])
                params["with_genres"] = f"{params['with_genres']},{gid}" if "with_genres" in params else gid
            elif genre and str(genre).isdigit():
                params["first_air_date_year"] = int(genre)
            if year and str(year).isdigit():
                params["first_air_date_year"] = int(year)
            for p in range(page, page + 3):
                data = tmdb_get("/discover/tv", {**params, "page": p})
                res = data.get("results", [])
                if not res:
                    break
                results.extend(res)
                if p >= data.get("total_pages", 1):
                    break
    except Exception as e:
        print(f"[!] Series TMDB fetch error: {e}")

    # Resolve IMDb ids in parallel (sequential TMDB lookups made this row take ~40s)
    _sid = list(dict.fromkeys(int(r["id"]) for r in results))
    _imdb_map = {}
    if _sid:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=12) as _ex:
            _imdb_map = dict(zip(_sid, _ex.map(lambda x: _resolve_imdb_id(x, kind="tv"), _sid)))

    _srows = [{"imdb_id": _imdb_map.get(int(r["id"])), "title": r.get("name") or r.get("original_name") or "", "year": (r.get("first_air_date") or "")[:4]} for r in results]
    _attach_imdb_ratings(_srows, kind="series")

    metas = []
    for r, _row in zip(results, _srows):
        first_air = r.get("first_air_date") or ""
        rel_year = first_air[:4] if len(first_air) >= 4 else ""
        rt = _item_rating_tag({"imdb_rating": _row.get("imdb_rating"), "vote_average": r.get("vote_average"), "vote_count": r.get("vote_count")})
        metas.append({
            "id": _row.get("imdb_id") or f"tmdb:{r['id']}",
            "type": "series",
            "name": r.get("name") or r.get("original_name") or "Unknown",
            "poster": f"{TMDB_IMG}/w500{r['poster_path']}" if r.get("poster_path") else None,
            "background": f"{TMDB_IMG}/w1280{r['backdrop_path']}" if r.get("backdrop_path") else None,
            "description": r.get("overview") or "",
            "releaseInfo": (f"{rt} · {rel_year}" if rt and rel_year else (rt or rel_year)),
            "imdbRating": str(round(float(_row["imdb_rating"]), 1)) if _row.get("imdb_rating") else (str(round(r["vote_average"], 1)) if r.get("vote_average") else None),
        })
    result = {"metas": metas}
    if cacheable:
        ts = time.time()
        with _SERIES_LOCK:
            _SERIES_CACHE[catalog_id] = (ts, result)
        _save_series_disk(catalog_id, ts, result)
    return result


# ===== Einthusan TV Live Channel (additive; existing catalogs/resources untouched) =====
# Design: each 30-min clock block picks ONE Tamil movie (deterministic, no back-to-back repeats).
# The block is built from ~20 random SHORT CHUNKS (60-120s each) of that same movie,
# cut at whole HLS segment boundaries, shuffled randomly (not chronological),
# with #EXT-X-DISCONTINUITY between chunks. Total ~1800s per block.
RELAY_BASE = "https://einthusan-relay.onrender.com"
LIVE_CATALOG_ID = "einthusan-tv-live"
LIVE_ITEM_ID = "einthusan-tv-tamil-live"
LIVE_STREAM_ID = "einthusan-tv-tamil-live"
BLOCK_SECONDS = 1800
LOOKBACK_SECONDS = 30
LOOKAHEAD_SECONDS = 120
LIVE_CACHE_TTL = 300

TAMIL_MOVIE_POOL = [
    "Leo", "Vikram", "Jailer", "Master", "Beast", "Ponniyin Selvan", "Ponniyin Selvan 2",
    "Indian 2", "Vada Chennai", "Kaithi", "Sarkar", "Bigil", "Maari", "Maari 2",
    "Don", "Vikram Vedha", "Kabali", "Theri", "Petta", "Darbar", "Annaatthe",
    "Etharkkum Thunindhavan", "Varisu", "Thunivu", "Varalaru Mukiyam",
    "Chandramukhi", "Chandramukhi 2", "Jigarthanda", "Jigarthanda Double X",
    "Pariyerum Perumal", "Amaran", "Sarpatta Parambarai", "Asuran", "Kaala",
    "Super Deluxe", "Doctor", "Nenjukku Needhi", "Sardar",
    "Kalki", "2.0", "Enthiran", "Sivaji",
]

_LIVE_CACHE = {}
_LIVE_LOCK = threading.Lock()
_LIVE_BUILD_LOCK = threading.Lock()

# Lightweight per-block movie+year cache (for EPG/VTT, no HLS/chunk resolution)
_BLOCK_MOVIES = {}            # block -> movie (for no-repeat guarantee across blocks)
_BLOCK_MOVIE_CACHE = {}       # block -> (movie, year, timestamp)
_BLOCK_MOVIE_TTL = 3600       # 1 hour
_TMDB_YEAR_CACHE = {}         # movie title -> year (avoid redundant TMDB calls)

# EPG rendered cache (full XML string with TTL)
_EPG_CACHE = None             # (timestamp, xml_string)
_EPG_TTL = 600                # 10 minutes


def http_get_text(url, timeout=50, extra_headers=None):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    if extra_headers:
        headers.update(extra_headers)
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.text


def resolve_movie_hls(movie):
    """Search relay for a Tamil movie, resolve its HLS, and get year from TMDB."""
    try:
        html = http_get_text(
            RELAY_BASE + "/search?lang=tamil&query=" + urllib.parse.quote(movie),
            timeout=40,
        )
    except Exception as e:
        print(f"[!] live search failed for {movie}: {e}")
        return None

    paths = re.findall(r"/movie/watch/[A-Za-z0-9]+/", html)
    # Deduplicate while preserving order
    seen = set()
    paths = [p for p in paths if not (p in seen or seen.add(p))]
    if not paths:
        print(f"[!] live search no paths for {movie}")
        return None

    path = paths[0]
    # Ensure the path carries the language parameter for the relay
    if "?" not in path:
        path = path + "?lang=tamil"
    try:
        enc = urllib.parse.quote(path, safe="")
        data = json.loads(
            http_get_text(
                RELAY_BASE + "/resolve-stream?path=" + enc,
                timeout=60,
            )
        )
    except Exception as e:
        print(f"[!] live resolve failed for {movie}: {e}")
        return None

    sd = data.get("streamData", {})
    if not isinstance(sd, dict):
        sd = {}
    hls = sd.get("HLSLink")
    if not hls:
        print(f"[!] live no HLS for {movie}")
        return None

    year = None
    if TMDB_API_KEY:
        try:
            res = tmdb_get("/search/movie", {"query": movie, "include_adult": "false"})
            results = res.get("results", [])
            if results:
                rd = results[0].get("release_date", "")
                if rd and len(rd) >= 4:
                    year = int(rd[:4])
        except Exception as e:
            print(f"[!] live tmdb year failed for {movie}: {e}")

    return {"movie": movie, "hls": hls, "path": path, "year": year}


def parse_manifest_segments(manifest_text):
    """Parse HLS manifest into list of (duration, url) tuples."""
    segments = []
    lines_ = manifest_text.strip().splitlines()
    i = 0
    while i < len(lines_):
        line = lines_[i].strip()
        if line.startswith("#EXTINF:"):
            try:
                dur = float(line.split(":")[1].split(",")[0])
            except Exception:
                dur = 5.0
            i += 1
            if i < len(lines_):
                url = lines_[i].strip()
                segments.append((dur, url))
        i += 1
    return segments


def build_chunks(segments, duration, block):
    """Build ~20 random short chunks (60-120s each) from the movie, cut at segment boundaries.

    Chunks are non-overlapping, spread across the whole runtime (avoid first 5%),
    and returned in shuffled random order. Deterministic per block (seeded RNG).
    Returns (chunks, block_duration).
    """
    rng = random.Random(block)
    D = duration
    if D < 300:
        return [], 0.0

    # Build cumulative positions for segment boundary alignment
    cum_positions = [0.0]
    for dur, _ in segments:
        cum_positions.append(cum_positions[-1] + dur)

    # Valid time range: avoid first 5% (intro)
    valid_start_time = D * 0.05
    valid_end_time = D

    target = BLOCK_SECONDS  # ~1800s
    min_total = target - 30  # 1770s

    chunks = []
    used_time_ranges = []  # list of (start_time, end_time)

    max_attempts = 200
    attempt = 0

    def time_to_seg_index(t):
        """Find segment index containing time t."""
        for idx in range(len(segments)):
            if cum_positions[idx + 1] > t:
                return idx
        return len(segments) - 1

    while sum(c["duration"] for c in chunks) < min_total and attempt < max_attempts:
        attempt += 1

        # Pick random start time in valid range (need at least 60s remaining)
        max_start = valid_end_time - 60
        if max_start <= valid_start_time:
            break
        start_time = rng.uniform(valid_start_time, max_start)
        chunk_len_target = rng.uniform(60, 120)
        end_time = min(start_time + chunk_len_target, valid_end_time)

        # Check overlap with existing chunks (by time range)
        overlap = False
        for (us, ue) in used_time_ranges:
            if not (end_time <= us or start_time >= ue):
                overlap = True
                break
        if overlap:
            continue

        # Collect whole segments within [start_time, end_time)
        segs = []
        seg_start_idx = time_to_seg_index(start_time)
        cum = cum_positions[seg_start_idx]
        j = seg_start_idx
        while j < len(segments) and cum < end_time:
            dur, url = segments[j]
            seg_start = cum
            seg_end = cum + dur
            # Only include whole segments fully within range
            if seg_start >= start_time and seg_end <= end_time:
                segs.append((dur, url))
                cum = seg_end
                j += 1
            elif seg_start < start_time:
                # Segment starts before our range - skip it (partial)
                cum = seg_end
                j += 1
                continue
            else:
                # Segment ends after our range - stop (partial)
                break

        chunk_total = sum(d for d, _ in segs)
        if chunk_total >= 45 and len(segs) >= 1:
            # Record time range used (actual covered range)
            actual_start = cum_positions[seg_start_idx]
            actual_end = cum
            used_time_ranges.append((actual_start, actual_end))
            chunks.append({
                "duration": chunk_total,
                "segments": segs,
            })

    # Shuffle chunks into random (non-chronological) order
    rng.shuffle(chunks)

    block_duration = sum(c["duration"] for c in chunks)
    return chunks, block_duration


def get_live_block_info(block, force_refresh=False):
    """Get cached or compute live block info: movie, HLS, chunks, durations."""
    with _LIVE_LOCK:
        hit = _LIVE_CACHE.get(block)
    if hit and not force_refresh and time.time() - hit[0] < LIVE_CACHE_TTL:
        return hit[1]

    with _LIVE_BUILD_LOCK:
        with _LIVE_LOCK:
            hit = _LIVE_CACHE.get(block)
        if hit and not force_refresh and time.time() - hit[0] < LIVE_CACHE_TTL:
            return hit[1]

        movie = get_movie_for_block(block)
        resolved = resolve_movie_hls(movie)
        if not resolved:
            return None

        try:
            enc = urllib.parse.quote(resolved["hls"], safe="")
            manifest = http_get_text(
                RELAY_BASE + "/proxy-hls?url=" + enc, timeout=60
            )
        except Exception as e:
            print(f"[!] live proxy-hls failed for block {block}: {e}")
            return None

        segments = parse_manifest_segments(manifest)
        duration = sum(d for d, _ in segments)

        chunks, block_duration = build_chunks(segments, duration, block)
        if not chunks:
            return None

        # Pre-compute flat segment list with global sequence numbers and abs URLs
        all_segments = []  # (seq, dur, abs_url, chunk_idx, seg_idx_within_chunk)
        seq = 0
        for ci, c in enumerate(chunks):
            for si, (dur, rel_url) in enumerate(c["segments"]):
                abs_url = RELAY_BASE + rel_url
                all_segments.append((seq, dur, abs_url, ci, si))
                seq += 1

        info = {
            "block": block,
            "movie": movie,
            "year": resolved.get("year"),
            "hls": resolved["hls"],
            "path": resolved["path"],
            "chunks": chunks,
            "all_segments": all_segments,
            "block_duration": block_duration,
            "num_segments": len(all_segments),
            "fetched_at": time.time(),
        }

        with _LIVE_LOCK:
            _LIVE_CACHE[block] = (time.time(), info)
        return info


def get_movie_year(movie):
    """Lightweight: get release year from TMDB for a movie title (no HLS resolution)."""
    if not TMDB_API_KEY:
        return None
    with _LIVE_LOCK:
        hit = _TMDB_YEAR_CACHE.get(movie)
    if hit is not None:
        return hit
    try:
        res = tmdb_get("/search/movie", {"query": movie, "include_adult": "false"})
        results = res.get("results", [])
        year = None
        if results:
            rd = results[0].get("release_date", "")
            if rd and len(rd) >= 4:
                year = int(rd[:4])
        with _LIVE_LOCK:
            _TMDB_YEAR_CACHE[movie] = year
        return year
    except Exception as e:
        print(f"[!] tmdb year failed for {movie}: {e}")
        return None


def get_block_movie_year(block):
    """Lightweight: get (movie, year) for a block without HLS/chunk resolution. Cached."""
    with _LIVE_LOCK:
        hit = _BLOCK_MOVIE_CACHE.get(block)
    if hit and time.time() - hit[2] < _BLOCK_MOVIE_TTL:
        return hit[0], hit[1]

    movie = get_movie_for_block(block)
    year = get_movie_year(movie)

    with _LIVE_LOCK:
        _BLOCK_MOVIE_CACHE[block] = (movie, year, time.time())

    return movie, year


def get_movie_for_block(block):
    """Deterministic movie choice per block, avoiding consecutive repeats."""
    rng = random.Random(block)
    with _LIVE_LOCK:
        prev_movie = None
        if block - 1 in _BLOCK_MOVIES:
            prev_movie = _BLOCK_MOVIES[block - 1]
        elif block - 1 in _LIVE_CACHE:
            prev_movie = _LIVE_CACHE[block - 1][1].get("movie")

    available = [m for m in TAMIL_MOVIE_POOL if m != prev_movie]
    if not available:
        available = list(TAMIL_MOVIE_POOL)

    chosen = rng.choice(available)

    with _LIVE_LOCK:
        _BLOCK_MOVIES[block] = chosen

    return chosen


def format_vtt_time(seconds):
    """Format seconds as HH:MM:SS.mmm for WebVTT."""
    seconds = max(0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def generate_live_playlist(now=None, debug_t=None):
    """Generate a live HLS media playlist for the current 30-min block.

    The playlist serves chunks in shuffled random order. At wall-clock time t,
    it finds which chunk is currently "live" and serves from that position onward
    with lookback/lookahead, adding #EXT-X-DISCONTINUITY at chunk boundaries.
    """
    t = debug_t if debug_t is not None else (now or time.time())
    block = int(t // BLOCK_SECONDS)
    block_start = block * BLOCK_SECONDS

    info = get_live_block_info(block)
    if not info:
        return "#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXT-X-ENDLIST\n", "application/vnd.apple.mpegurl"

    elapsed = t - block_start
    if elapsed < 0:
        elapsed = 0.0
    if elapsed >= info["block_duration"]:
        return (
            "#EXTM3U\\n#EXT-X-TARGETDURATION:5\\n#EXT-X-ENDLIST\\n",
            "application/vnd.apple.mpegurl",
        )

    all_seg = info["all_segments"]
    chunks = info["chunks"]

    # Compute cumulative chunk durations to find which chunk is live at `elapsed`
    chunk_cum = 0.0
    live_chunk_idx = 0
    live_chunk_start_offset = 0.0
    for ci, c in enumerate(chunks):
        if chunk_cum + c["duration"] > elapsed:
            live_chunk_idx = ci
            live_chunk_start_offset = chunk_cum
            break
        chunk_cum += c["duration"]
    else:
        return (
            "#EXTM3U\\n#EXT-X-TARGETDURATION:5\\n#EXT-X-ENDLIST\\n",
            "application/vnd.apple.mpegurl",
        )

    within_chunk = elapsed - live_chunk_start_offset

    # Find the segment within the live chunk that contains `within_chunk`
    seg_rel_cum = 0.0
    start_seg_pos = 0
    for si, (dur, _) in enumerate(chunks[live_chunk_idx]["segments"]):
        global_idx = sum(len(ch["segments"]) for ch in chunks[:live_chunk_idx]) + si
        if seg_rel_cum + dur > within_chunk:
            start_seg_pos = global_idx
            break
        seg_rel_cum += dur
    else:
        start_seg_pos = sum(len(ch["segments"]) for ch in chunks[:live_chunk_idx + 1]) - 1

    # Find start position within that segment (for mid-segment join)
    seg_rel_cum2 = 0.0
    within_seg = 0.0
    for dur, _ in chunks[live_chunk_idx]["segments"]:
        if seg_rel_cum2 + dur > within_chunk:
            within_seg = within_chunk - seg_rel_cum2
            break
        seg_rel_cum2 += dur

    # Determine lookback start index
    lookback_time = max(0.0, within_chunk - LOOKBACK_SECONDS)
    lb_seg_cum = 0.0
    lookback_idx = start_seg_pos
    for si, (dur, _) in enumerate(chunks[live_chunk_idx]["segments"]):
        global_idx = sum(len(ch["segments"]) for ch in chunks[:live_chunk_idx]) + si
        if lb_seg_cum + dur > lookback_time:
            lookback_idx = global_idx
            break
        lb_seg_cum += dur

    # Determine lookahead end index
    lookahead_end_time = min(info["block_duration"], within_chunk + LOOKAHEAD_SECONDS)
    end_chunk_relative = live_chunk_start_offset + lookahead_end_time
    end_global_idx = len(all_seg) - 1
    cum = 0.0
    for ci, c in enumerate(chunks):
        for si, (dur, _) in enumerate(c["segments"]):
            if cum + dur > end_chunk_relative:
                end_global_idx = sum(len(ch["segments"]) for ch in chunks[:ci]) + si
                break
            cum += dur

    # Emit segments from lookback_idx to end_global_idx
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        "#EXT-X-TARGETDURATION:5",
        f"#EXT-X-MEDIA-SEQUENCE:{start_seg_pos}",
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Now Playing",LANGUAGE="eng",AUTOSELECT=YES,DEFAULT=YES,URI="http://129.203.7.49:8080/nowplaying.vtt"',
    ]
    prev_chunk = -1
    for gi in range(lookback_idx, min(end_global_idx + 1, len(all_seg))):
        seq, dur, abs_url, ci, si = all_seg[gi]
        if ci != prev_chunk:
            if prev_chunk != -1:
                lines.append("#EXT-X-DISCONTINUITY")
            prev_chunk = ci
        if gi == start_seg_pos and within_seg > 0:
            adj_dur = max(0.1, dur - within_seg)
            lines.append(f"#EXTINF:{adj_dur},")
        else:
            lines.append(f"#EXTINF:{dur},")
        lines.append(abs_url)

    return "\n".join(lines) + "\n", "application/vnd.apple.mpegurl"


def generate_nowplaying_vtt(now=None):
    """Generate WebVTT subtitle cues for 'Now Playing' at block boundaries."""
    t = now or time.time()
    start_block = int(t // BLOCK_SECONDS) - 1
    end_block = int(t // BLOCK_SECONDS) + 6

    cues = ["WEBVTT", ""]
    for b in range(start_block, end_block + 1):
        block_start = b * BLOCK_SECONDS
        block_end = block_start + BLOCK_SECONDS

        if block_end < t - 60:
            continue

        movie, year = get_block_movie_year(b)
        if not movie:
            continue

        year_str = f" ({year})" if year else ""
        title = "\\u25b6 Now Playing: " + movie + year_str

        vtt_start = format_vtt_time(max(0, block_start - t))
        vtt_end = format_vtt_time(max(0, block_end - t))
        cues.append(vtt_start + " --> " + vtt_end)
        cues.append(title)
        cues.append("")

    return "\n".join(cues) + "\n"


def format_xmltv_time(epoch):
    """Format epoch as XMLTV YYYYMMDDHHMMSS +0000."""
    import datetime

    dt = datetime.datetime.utcfromtimestamp(epoch)
    return dt.strftime("%Y%m%d%H%M%S") + " +0000"


def generate_epg_xml(now=None):
    """Generate XMLTV guide from the same block schedule as /live.m3u8.

    Uses cached movie+year (no HLS/chunk resolution) for speed. Rendered XML
    is cached in _EPG_CACHE with _EPG_TTL to avoid recomputation.
    """
    global _EPG_CACHE
    t = now or time.time()
    current_block = int(t // BLOCK_SECONDS)

    # Check cache
    with _LIVE_LOCK:
        if _EPG_CACHE and time.time() - _EPG_CACHE[0] < _EPG_TTL:
            return _EPG_CACHE[1]

    # Horizon: past 2h (4 blocks) + next 48h (96 blocks) = ~100 blocks
    start_block = current_block - 4
    end_block = current_block + 95

    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    lines.append('<tv source-info-url="http://129.203.7.49:8080/" generator-info-name="Nuvio Einthusan TV">')

    for b in range(start_block, end_block + 1):
        block_start = b * BLOCK_SECONDS
        block_end = block_start + BLOCK_SECONDS

        movie, year = get_block_movie_year(b)
        if not movie:
            continue

        year_str = f" ({year})" if year else ""
        title = "Einthusan TV \\u00b7 Live \\u2014 " + movie + year_str + " \\u2014 Random Scenes"
        desc = "Random scene · Einthusan TV"

        start_str = format_xmltv_time(block_start)
        stop_str = format_xmltv_time(block_end)

        lines.append(
            '<programme start="' + start_str + '" stop="' + stop_str + '" channel="einthusan.tv.live">'
        )
        lines.append('<title lang="en">' + title + "</title>")
        lines.append('<desc lang="en">' + desc + "</desc>")
        lines.append("</programme>")

    lines.append("</tv>")
    xml = "\n".join(lines) + "\n"

    with _LIVE_LOCK:
        _EPG_CACHE = (time.time(), xml)

    return xml


POSTER_SVG = "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"500\" height=\"750\" viewBox=\"0 0 500 750\">\n  <rect width=\"500\" height=\"750\" fill=\"#1a1a2e\"/>\n  <circle cx=\"250\" cy=\"300\" r=\"100\" fill=\"#16213e\"/>\n  <text x=\"250\" y=\"460\" font-family=\"Arial, sans-serif\" font-size=\"32\" fill=\"#e94567\" text-anchor=\"middle\">EINTHUSAN</text>\n  <text x=\"250\" y=\"500\" font-family=\"Arial, sans-serif\" font-size=\"20\" fill=\"#0f3460\" text-anchor=\"middle\">TV \u00b7 LIVE</text>\n  <text x=\"250\" y=\"540\" font-family=\"Arial, sans-serif\" font-size=\"18\" fill=\"#e94567\" text-anchor=\"middle\">Tamil Movies</text>\n  <text x=\"250\" y=\"570\" font-family=\"Arial, sans-serif\" font-size=\"16\" fill=\"#0f3460\" text-anchor=\"middle\">24/7 Random</text>\n  <rect x=\"150\" y=\"620\" width=\"200\" height=\"40\" fill=\"#e94567\" rx=\"8\"/>\n  <text x=\"250\" y=\"648\" font-family=\"Arial, sans-serif\" font-size=\"18\" fill=\"#ffffff\" text-anchor=\"middle\">PLAY NOW</text>\n</svg>"


def get_live_meta():
    now = time.time()
    block = int(now // BLOCK_SECONDS)
    info = get_live_block_info(block)
    if not info:
        return {"meta": {
            "id": LIVE_ITEM_ID,
            "type": "movie",
            "name": "Einthusan TV \u00b7 Live",
            "poster": "http://129.203.7.49:8080/poster.svg",
            "background": "http://129.203.7.49:8080/poster.svg",
            "description": "24/7 random Tamil movies from Einthusan. A new movie every 30 minutes.",
            "releaseInfo": "",
        }}
    # Channel name stays clean (no year); year goes in releaseInfo only
    return {"meta": {
        "id": LIVE_ITEM_ID,
        "type": "movie",
        "name": "Einthusan TV \u00b7 Live",
        "poster": "http://129.203.7.49:8080/poster.svg",
        "background": "http://129.203.7.49:8080/poster.svg",
        "description": "24/7 random Tamil movies from Einthusan. A new movie every 30 minutes.",
        "releaseInfo": str(info.get("year") or ""),
    }}


def get_live_stream():
    return {"streams": [{
        "id": LIVE_STREAM_ID,
        "title": "Einthusan TV \u2014 Live 24/7",
        "url": "http://129.203.7.49:8080/live.m3u8",
        "subtitles": [{
            "id": "nowplaying-en",
            "url": "http://129.203.7.49:8080/nowplaying.vtt",
            "lang": "eng",
            "label": "Now Playing",
        }],
    }]}
class CatalogHandler(BaseHTTPRequestHandler):
    def send_json(self, data, status=200, cache="public, max-age=300"):
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        use_gzip = "gzip" in self.headers.get("Accept-Encoding", "").lower() and len(body) > 512
        if use_gzip:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        if status == 200:
            self.send_header("Cache-Control", cache)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html_str, status=200):
        body = html_str.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_json({}, 204)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            # ===== Pure Einthusan TV · Live addon (base /tv/) =====
            if path == "/tv/manifest.json":
                return self.send_json(get_tv_manifest(), cache="no-cache")
            if path.startswith("/tv/meta/") and path.endswith(".json"):
                sub = path[len("/tv/meta/"):-len(".json")].split("/", 1)
                if len(sub) == 2 and sub[0] == "movie" and sub[1] == LIVE_ITEM_ID:
                    return self.send_json(get_live_meta(), cache="no-cache")
                return self.send_json({"error": "Not found"}, 404)
            if path.startswith("/tv/stream/") and path.endswith(".json"):
                sub = path[len("/tv/stream/"):-len(".json")].split("/", 1)
                if len(sub) == 2 and sub[0] == "movie" and sub[1] == LIVE_STREAM_ID:
                    return self.send_json(get_live_stream(), cache="no-cache")
                return self.send_json({"error": "Not found"}, 404)
            if path.startswith("/tv/catalog/") and path.endswith(".json"):
                sub = path[len("/tv/catalog/"):-len(".json")].split("/", 1)
                if len(sub) == 2 and sub[0] == "movie" and sub[1] == LIVE_CATALOG_ID:
                    return self.send_json(query_catalog(LIVE_CATALOG_ID), cache="no-cache")
                return self.send_json({"error": "Not found"}, 404)

            if path == "/":
                with open(os.path.join(os.path.dirname(__file__), "index.html"), "r", encoding="utf-8") as f:
                    return self.send_html(f.read())
            if path == "/health":
                size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
                return self.send_json({"status": "ok", "db_exists": os.path.exists(DB_PATH), "db_size": size})
            if path == "/healthz":
                now = time.time()
                block = int(now // BLOCK_SECONDS)
                movie, year = get_block_movie_year(block)
                return self.send_json({
                    "status": "ok",
                    "block": block,
                    "block_start": block * BLOCK_SECONDS,
                    "movie": movie,
                    "year": year,
                    "epg_cache": bool(_EPG_CACHE and time.time() - _EPG_CACHE[0] < _EPG_TTL),
                    "live_cache_entries": len(_LIVE_CACHE),
                })
            if path == "/guide":
                now = time.time()
                block = int(now // BLOCK_SECONDS)
                now_movie, now_year = get_block_movie_year(block)
                next_movie, next_year = get_block_movie_year(block + 1)
                now_str = f"{now_movie} ({now_year})" if now_year else now_movie
                next_str = f"{next_movie} ({next_year})" if next_year else next_movie
                html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Einthusan TV · Live Guide</title>
<style>body{{font-family:sans-serif;background:#111;color:#fff;padding:20px;}}
h1{{color:#e94567;}} .box{{background:#1a1a2e;border:1px solid #333;padding:15px;margin:10px 0;border-radius:8px;}}
.now{{border-left:4px solid #58a6ff;}} .next{{border-left:4px solid #8b949e;}}
a{{color:#58a6ff;text-decoration:none;}} a:hover{{text-decoration:underline;}}
</style></head><body>
<h1>Einthusan TV · Live</h1>
<div class="box now"><h2>Now Playing</h2><p style="font-size:24px;font-weight:bold;">{now_str}</p></div>
<div class="box next"><h2>Next (30 min)</h2><p style="font-size:20px;">{next_str}</p></div>
<p><a href="/playlist.m3u">M3U Playlist</a> | <a href="/epg.xml">EPG (XMLTV)</a> | <a href="/live.m3u8">Live HLS</a> | <a href="/healthz">Health</a></p>
</body></html>"""
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/refresh-db":
                ensure_db(force=True)
                with _CACHE_LOCK:
                    _RESPONSE_CACHE.clear()
                size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
                return self.send_json({"status": "refreshed", "db_size": size})
            if path == "/manifest.json":
                return self.send_json(get_manifest())
            if path == "/nuvio-collections.json":
                col_path = os.path.join(BASE_DIR, "nuvio_collections.json")
                if os.path.exists(col_path):
                    with open(col_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    body = json.dumps(data, separators=(",", ":")).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                return self.send_json({"error": "Not found"}, 404)
            if path == "/api/people":
                conn = get_conn()
                rows = conn.execute("SELECT actors FROM movies WHERE actors IS NOT NULL").fetchall()
                conn.close()
                seen = set()
                for r in rows:
                    for a in json.loads(r["actors"] or "[]"):
                        if a:
                            seen.add(a)
                return self.send_json({"people": sorted(seen)})
            if path == "/api/movies":
                catalog_id = qs.get("catalog", ["tamil-movies"])[0]
                genre = qs.get("genre", [None])[0]
                year = qs.get("year", [None])[0]
                role = qs.get("role", [None])[0]
                provider = qs.get("provider", [None])[0]
                search = qs.get("search", [None])[0]
                skip = int(qs.get("skip", ["0"])[0])
                if catalog_id in LIVE_OTT:
                    items = _filter_ott_items(get_ott_items(catalog_id), genre=genre, year=year, search=search)
                    if provider:
                        items = [i for i in items if provider.lower() in (i.get("ott_platform") or "").lower()]
                    movies = []
                    for i in items[skip:skip + 500]:
                        meta = _shape_ott_meta(i)
                        movies.append({
                            "tmdb_id": i["tmdb_id"],
                            "imdb_id": i.get("imdb_id"),
                            "title": i["title"],
                            "release_year": i.get("release_year"),
                            "vote_average": i.get("vote_average"),
                            "poster": meta["poster"],
                            "backdrop": meta["background"],
                            "overview": meta["description"],
                            "genres": [GENRE_ID_TO_NAME[g] for g in (i.get("genre_ids") or []) if g in GENRE_ID_TO_NAME],
                            "actors": [],
                            "providers": [p.strip() for p in (i.get("ott_platform") or "").split("/") if p.strip()],
                        })
                    return self.send_json({"movies": movies})
                conn = get_conn()
                where, params = [], []
                if catalog_id.startswith("tamil"):
                    where.append("original_lang = 'ta'")
                elif catalog_id.startswith("hollywood"):
                    where.append("original_lang = 'en' AND is_animated = 0")
                elif catalog_id.startswith("animated"):
                    where.append("is_animated = 1")
                if catalog_id.endswith("-ott"):
                    where.append("providers IS NOT NULL AND providers != '[]' AND release_date != '' AND release_date <= date('now')")
                order_by = "popularity DESC"
                if catalog_id.endswith("-latest") or catalog_id.endswith("-ott") or provider:
                    order_by = "release_date DESC, popularity DESC"
                elif catalog_id.endswith("-best"):
                    order_by = "vote_average DESC, popularity DESC"
                if genre:
                    where.append("genres LIKE ?")
                    params.append(f'%"{genre}"%')
                if year and year.isdigit():
                    where.append("release_year = ?")
                    params.append(int(year))
                if role:
                    where.append("roles LIKE ?")
                    params.append(f'%"{role}"%')
                if provider:
                    where.append("providers LIKE ?")
                    params.append(f'%"{provider}"%')
                if search:
                    where.append("(title LIKE ? OR actors LIKE ?)")
                    q = f"%{search}%"
                    params.extend([q, q])
                where_sql = " AND ".join(where) if where else "1=1"
                sql = f"SELECT * FROM movies WHERE {where_sql} ORDER BY {order_by} LIMIT 500 OFFSET ?"
                params.append(skip)
                rows = conn.execute(sql, params).fetchall()
                conn.close()
                if (search or provider or len(rows) < 15) and skip == 0:
                    live_tmdb_hydrate(catalog_id, genre=genre, year=year, search=search, provider=provider)
                    conn = get_conn()
                    rows = conn.execute(sql, params).fetchall()
                    conn.close()
                movies = []
                for r in rows:
                    movies.append({
                        "tmdb_id": r["tmdb_id"],
                        "imdb_id": r["imdb_id"],
                        "title": r["title"],
                        "release_year": r["release_year"],
                        "vote_average": r["vote_average"],
                        "poster": f"{TMDB_IMG}/w500{r['poster_path']}" if r["poster_path"] else None,
                        "backdrop": f"{TMDB_IMG}/w1280{r['backdrop_path']}" if r["backdrop_path"] else None,
                        "overview": r["overview"] or "",
                        "genres": json.loads(r["genres"] or "[]"),
                        "actors": json.loads(r["actors"] or "[]"),
                        "providers": json.loads(r["providers"] or "[]") if "providers" in r.keys() else [],
                    })
                return self.send_json({"movies": movies})

            # ===== Einthusan TV Live routes =====
            if path == "/live.m3u8":
                debug_t = qs.get("t", [None])[0]
                try:
                    t = float(debug_t) if debug_t else None
                except ValueError:
                    t = None
                playlist, ctype = generate_live_playlist(now=None, debug_t=t)
                body = playlist.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/playlist.m3u":
                poster = "http://129.203.7.49:8080/poster.svg"
                body = (
                    "#EXTM3U\n"
                    f'#EXTINF:-1 tvg-id="einthusan.tv.live" tvg-name="Einthusan TV · Live" tvg-logo="{poster}" group-title="Einthusan TV",Einthusan TV · Live\n'
                    "http://129.203.7.49:8080/live.m3u8\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-mpegURL; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/epg.xml":
                epg = generate_epg_xml()
                body = epg.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/poster.svg":
                body = POSTER_SVG.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/nowplaying.vtt":
                vtt = generate_nowplaying_vtt()
                body = vtt.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path.startswith("/meta/") and path.endswith(".json"):
                sub = path[len("/meta/"):-len(".json")].split("/", 1)
                if len(sub) == 2 and sub[0] == "movie" and sub[1] == LIVE_ITEM_ID:
                    return self.send_json(get_live_meta())
                return self.send_json({"error": "Not found"}, 404)
            if path.startswith("/stream/") and path.endswith(".json"):
                sub = path[len("/stream/"):-len(".json")].split("/", 1)
                if len(sub) == 2 and sub[0] == "movie" and sub[1] == LIVE_STREAM_ID:
                    return self.send_json(get_live_stream())
                return self.send_json({"error": "Not found"}, 404)

            if (path.startswith("/catalog/movie/") or path.startswith("/catalog/series/")) and path.endswith(".json"):
                prefix = "/catalog/series/" if path.startswith("/catalog/series/") else "/catalog/movie/"
                media_type = "series" if prefix == "/catalog/series/" else "movie"
                parts = path[len(prefix):-len(".json")].split("/", 1)
                catalog_id = parts[0]
                extra_qs = urllib.parse.parse_qs(parts[1]) if len(parts) > 1 else {}
                merged = {**extra_qs, **qs}
                genre = merged.get("genre", [None])[0]
                year = merged.get("year", [None])[0]
                search = merged.get("search", [None])[0]
                skip = int(merged.get("skip", ["0"])[0])
                if media_type == "movie":
                    if catalog_id in MUSTWATCH:
                        return self.send_json(query_mustwatch(catalog_id, genre=genre, year=year, search=search, skip=skip))
                    if catalog_id in LIVE_OTT:
                        return self.send_json(query_ott_live(catalog_id, genre=genre, year=year, search=search, skip=skip))
                    if catalog_id in LATEST_LIVE:
                        return self.send_json(query_latest_live(catalog_id, genre=genre, year=year, search=search, skip=skip))
                cache_key = (media_type, catalog_id, genre, year, search, skip)
                now = time.time()
                with _CACHE_LOCK:
                    cached = _RESPONSE_CACHE.get(cache_key)
                    if cached and now - cached[0] < CACHE_TTL:
                        return self.send_json(cached[1])
                if media_type == "series":
                    result = query_series_catalog(catalog_id, genre=genre, year=year, search=search, skip=skip)
                else:
                    result = query_catalog(catalog_id, genre=genre, year=year, search=search, skip=skip)
                with _CACHE_LOCK:
                    if len(_RESPONSE_CACHE) > 256:
                        _RESPONSE_CACHE.clear()
                    _RESPONSE_CACHE[cache_key] = (now, result)
                return self.send_json(result)

            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    print(f"[*] Starting Nuvio Catalog Addon on http://0.0.0.0:{PORT}")
    if TMDB_API_KEY:
        threading.Thread(target=_ott_refresher, daemon=True).start()
        print("[*] OTT live refresher started")
        threading.Thread(target=_series_refresher, daemon=True).start()
        print("[*] Series refresher started")

    # Pre-warm EPG movie+year cache in background (no HLS/chunk resolution, low bandwidth)
    def _prewarm_epg_cache():
        try:
            cb = int(time.time() // BLOCK_SECONDS)
            for b in range(cb - 4, cb + 96):
                try:
                    get_block_movie_year(b)
                except Exception as e:
                    print(f"[!] prewarm block {b}: {e}")
            print(f"[*] EPG pre-warm complete (blocks {cb-4} to {cb+95})")
        except Exception as e:
            print(f"[!] EPG pre-warm failed: {e}")

    threading.Thread(target=_prewarm_epg_cache, daemon=True).start()
    print("[*] EPG pre-warmer started")
    if PORT != 8765:
        try:
            _extra = ThreadingHTTPServer(("0.0.0.0", 8765), CatalogHandler)
            threading.Thread(target=_extra.serve_forever, daemon=True).start()
            print("[*] Also listening on 8765 (Railway domain target port)")
        except OSError as e:
            print(f"[!] Could not bind 8765: {e}")
    ThreadingHTTPServer(("0.0.0.0", PORT), CatalogHandler).serve_forever()
