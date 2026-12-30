import os
import json
import gzip
import time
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


def tmdb_get(endpoint, params=None):
    if not TMDB_API_KEY:
        return {}
    params = dict(params or {})
    headers = {}
    if TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        params["api_key"] = TMDB_API_KEY
    r = requests.get(f"https://api.themoviedb.org/3{endpoint}", params=params, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()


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
        info = plat or "OTT"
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


def _filter_ott_items(items, genre=None, year=None, search=None):
    out = items
    if genre:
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


def query_ott_live(catalog_id, genre=None, year=None, search=None, skip=0):
    items = _filter_ott_items(get_ott_items(catalog_id), genre=genre, year=year, search=search)
    return {"metas": [_shape_ott_meta(i) for i in items[skip:skip + 100]]}


def get_manifest():
    extra = [
        {"name": "genre", "options": GENRES + ROLE_PRESETS + YEARS, "isRequired": False},
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]
    return {
        "id": "org.nuvio.curatedcatalog",
        "version": "1.1.0",
        "name": "Nuvio Curated Catalogs",
        "description": "Tamil, Hollywood, Animated & OTT Movies/Series (TMDB + IMDb IDs)",
        "resources": ["catalog"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb:"],
        "catalogs": [
            {"type": "movie", "id": "tamil-movies", "name": "Tamil Movies (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-latest", "name": "Latest Tamil (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-best", "name": "Best Tamil (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-ott", "name": "Tamil OTT Releases (TMDB)", "extra": extra},
            {"type": "movie", "id": "animated-ott-en", "name": "Animated OTT (English)", "extra": extra},
            {"type": "movie", "id": "tamil-netflix", "name": "Tamil on Netflix (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-prime", "name": "Tamil on Prime Video (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-hotstar", "name": "Tamil on Hotstar (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-sunnxt", "name": "Tamil on Sun NXT (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-aha", "name": "Tamil on Aha (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-zee5", "name": "Tamil on Zee5 (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-sonyliv", "name": "Tamil on SonyLIV (TMDB)", "extra": extra},
            {"type": "movie", "id": "tamil-jiocinema", "name": "Tamil on JioCinema (TMDB)", "extra": extra},
            {"type": "series", "id": "tamil-series", "name": "Tamil Series (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-movies", "name": "Hollywood Movies (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-latest", "name": "Latest Hollywood (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-best", "name": "Best Hollywood (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-ott", "name": "Hollywood OTT Releases (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-netflix", "name": "Hollywood on Netflix (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-prime", "name": "Hollywood on Prime Video (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-hotstar", "name": "Hollywood on Hotstar (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-zee5", "name": "Hollywood on Zee5 (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-sonyliv", "name": "Hollywood on SonyLIV (TMDB)", "extra": extra},
            {"type": "movie", "id": "hollywood-jiocinema", "name": "Hollywood on JioCinema (TMDB)", "extra": extra},
            {"type": "series", "id": "hollywood-series", "name": "Hollywood Series (TMDB)", "extra": extra},
            {"type": "movie", "id": "animated-movies", "name": "Animated Movies (TMDB)", "extra": extra},
            {"type": "movie", "id": "animated-latest", "name": "Latest Animated (TMDB)", "extra": extra},
            {"type": "movie", "id": "animated-best", "name": "Best Animated (TMDB)", "extra": extra},
            {"type": "series", "id": "animated-series", "name": "Animated Series (TMDB)", "extra": extra},
        ],
    }


def query_catalog(catalog_id: str, genre: str = None, year: str = None, search: str = None, skip: int = 0):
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
    page = (skip // 20) + 1
    results = []
    try:
        if search:
            data = tmdb_get("/search/tv", {"query": search, "page": page, "include_adult": "false"})
            results = data.get("results", [])
        else:
            params = {"sort_by": "popularity.desc", "include_adult": "false"}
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

    metas = []
    for r in results:
        first_air = r.get("first_air_date") or ""
        rel_year = first_air[:4] if len(first_air) >= 4 else ""
        metas.append({
            "id": f"tmdb:{r['id']}",
            "type": "series",
            "name": r.get("name") or r.get("original_name") or "Unknown",
            "poster": f"{TMDB_IMG}/w500{r['poster_path']}" if r.get("poster_path") else None,
            "background": f"{TMDB_IMG}/w1280{r['backdrop_path']}" if r.get("backdrop_path") else None,
            "description": r.get("overview") or "",
            "releaseInfo": rel_year,
            "imdbRating": str(round(r["vote_average"], 1)) if r.get("vote_average") else None,
        })
    return {"metas": metas}


class CatalogHandler(BaseHTTPRequestHandler):
    def send_json(self, data, status=200):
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
            self.send_header("Cache-Control", "public, max-age=300")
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

            if path == "/":
                with open(os.path.join(os.path.dirname(__file__), "index.html"), "r", encoding="utf-8") as f:
                    return self.send_html(f.read())
            if path == "/health":
                size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
                return self.send_json({"status": "ok", "db_exists": os.path.exists(DB_PATH), "db_size": size})
            if path == "/refresh-db":
                ensure_db(force=True)
                with _CACHE_LOCK:
                    _RESPONSE_CACHE.clear()
                size = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
                return self.send_json({"status": "refreshed", "db_size": size})
            if path == "/manifest.json":
                return self.send_json(get_manifest())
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
                if media_type == "movie" and catalog_id in LIVE_OTT:
                    return self.send_json(query_ott_live(catalog_id, genre=genre, year=year, search=search, skip=skip))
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
    ThreadingHTTPServer(("0.0.0.0", PORT), CatalogHandler).serve_forever()
