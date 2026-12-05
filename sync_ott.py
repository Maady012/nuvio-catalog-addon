import os
import sys
import time
import json
import sqlite3
from datetime import date
import requests

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
DB_PATH = os.environ.get("DB_PATH", "movies.db")
BASE_URL = "https://api.themoviedb.org/3"

OTT_PROVIDERS = {
    "netflix": "8",
    "prime": "119",
    "jiohotstar": "2336",
    "sunnxt": "309",
    "aha": "532",
    "zee5": "232",
    "sonyliv": "237",
    "appletv": "350",
}

GENRE_MAP = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy",
    80: "Crime", 99: "Documentary", 18: "Drama", 10751: "Family",
    14: "Fantasy", 36: "History", 27: "Horror", 10402: "Music",
    9648: "Mystery", 10749: "Romance", 878: "Sci-Fi", 53: "Thriller"
}


def tmdb_get(endpoint, params=None):
    params = dict(params or {})
    headers = {}
    if TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        params["api_key"] = TMDB_API_KEY
    r = requests.get(f"{BASE_URL}{endpoint}", params=params, headers=headers, timeout=15)
    r.raise_for_status()
    return r.json()


def sync_provider(conn, lang, provider_name, provider_id, pages=500):
    today = date.today().isoformat()
    cur = conn.cursor()
    total = 0
    for page in range(1, pages + 1):
        data = tmdb_get("/discover/movie", {
            "with_original_language": lang,
            "with_watch_providers": provider_id,
            "with_watch_monetization_types": "flatrate",
            "with_release_type": "4",
            "watch_region": "IN",
            "primary_release_date.lte": today,
            "sort_by": "primary_release_date.desc",
            "include_adult": "false",
            "page": page,
        })
        results = data.get("results", [])
        if not results:
            break
        for m in results:
            tid = m.get("id")
            if not tid or not m.get("title"):
                continue
            rel_date = m.get("release_date") or ""
            rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
            genres = [GENRE_MAP[g] for g in m.get("genre_ids", []) if g in GENRE_MAP]
            is_anim = 1 if "Animation" in genres else 0
            row = cur.execute("SELECT providers FROM movies WHERE tmdb_id = ?", (tid,)).fetchone()
            existing_p = json.loads(row[0]) if row and row[0] else []
            if provider_name not in existing_p:
                existing_p.append(provider_name)
            cur.execute("""
                INSERT INTO movies (
                    tmdb_id, imdb_id, title, original_lang, release_year, release_date,
                    popularity, vote_average, poster_path, backdrop_path, overview,
                    genres, actors, is_animated, providers
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tmdb_id) DO UPDATE SET
                    release_date=COALESCE(excluded.release_date, movies.release_date),
                    popularity=MAX(movies.popularity, excluded.popularity),
                    providers=excluded.providers
            """, (
                tid, None, m["title"], m.get("original_language", lang),
                rel_year, rel_date, m.get("popularity", 0.0), m.get("vote_average", 0.0),
                m.get("poster_path"), m.get("backdrop_path"), m.get("overview", ""),
                json.dumps(genres), "[]", is_anim, json.dumps(existing_p)
            ))
            total += 1
        if page >= data.get("total_pages", 1):
            break
        time.sleep(0.25)
    conn.commit()
    print(f"[+] {lang.upper()} | {provider_name}: synced {total} OTT releases")


def main():
    if not TMDB_API_KEY:
        print("ERROR: TMDB_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    conn = sqlite3.connect(DB_PATH)
    for col in ["roles TEXT", "media_type TEXT DEFAULT 'movie'", "providers TEXT"]:
        try:
            conn.execute(f"ALTER TABLE movies ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    for lang in ["ta", "en"]:
        for pname, pid in OTT_PROVIDERS.items():
            sync_provider(conn, lang, pname, pid, pages=500)
    conn.close()
    print("[✓] OTT Monitor sync complete")


if __name__ == "__main__":
    main()
