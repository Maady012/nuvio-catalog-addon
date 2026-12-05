import os
import sys
import json
import sqlite3
import argparse
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
DB_PATH = os.environ.get("DB_PATH", "movies.db")
BASE_URL = "https://api.themoviedb.org/3"

GENRE_MAP = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy",
    80: "Crime", 99: "Documentary", 18: "Drama", 10751: "Family",
    14: "Fantasy", 36: "History", 27: "Horror", 10402: "Music",
    9648: "Mystery", 10749: "Romance", 878: "Sci-Fi", 10770: "TV Movie",
    53: "Thriller", 10752: "War", 37: "Western"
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


def init_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS movies (
            tmdb_id INTEGER PRIMARY KEY,
            imdb_id TEXT,
            title TEXT NOT NULL,
            original_lang TEXT NOT NULL,
            release_year INTEGER,
            release_date TEXT,
            popularity REAL,
            vote_average REAL,
            poster_path TEXT,
            backdrop_path TEXT,
            overview TEXT,
            genres TEXT,
            actors TEXT,
            is_animated INTEGER DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lang_year ON movies(original_lang, release_year)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_animated ON movies(is_animated)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_popularity ON movies(popularity DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_imdb ON movies(imdb_id)")
    conn.commit()


def fetch_movie_details(tmdb_id):
    try:
        data = tmdb_get(f"/movie/{tmdb_id}", {"append_to_response": "credits,external_ids"})
        imdb_id = data.get("external_ids", {}).get("imdb_id")
        cast = [c["name"] for c in data.get("credits", {}).get("cast", [])[:10]]
        genres = [g["name"] for g in data.get("genres", [])]
        return tmdb_id, imdb_id, cast, genres
    except Exception:
        return tmdb_id, None, [], []


def sync_category(conn, name, discover_params, pages=5, is_animated=0):
    print(f"[*] Syncing {name} ({pages} pages)...")
    movies = []
    for page in range(1, pages + 1):
        params = {**discover_params, "page": page, "include_adult": "false"}
        data = tmdb_get("/discover/movie", params)
        results = data.get("results", [])
        if not results:
            break
        movies.extend(results)

    # Fetch external_ids (imdb_id) + credits (actors) in parallel
    details_map = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [ex.submit(fetch_movie_details, m["id"]) for m in movies]
        for f in as_completed(futures):
            tid, imdb_id, cast, genres = f.result()
            details_map[tid] = (imdb_id, cast, genres)

    cur = conn.cursor()
    count = 0
    for m in movies:
        tid = m["id"]
        imdb_id, cast, genres = details_map.get(tid, (None, [], []))
        if not genres and m.get("genre_ids"):
            genres = [GENRE_MAP.get(gid, "") for gid in m["genre_ids"] if gid in GENRE_MAP]
        rel_date = m.get("release_date") or ""
        rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        anim_flag = 1 if (is_animated or "Animation" in genres) else 0

        cur.execute("""
            INSERT INTO movies (
                tmdb_id, imdb_id, title, original_lang, release_year, release_date,
                popularity, vote_average, poster_path, backdrop_path, overview,
                genres, actors, is_animated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tmdb_id) DO UPDATE SET
                imdb_id=COALESCE(excluded.imdb_id, movies.imdb_id),
                popularity=excluded.popularity,
                vote_average=excluded.vote_average,
                genres=excluded.genres,
                actors=excluded.actors,
                is_animated=excluded.is_animated
        """, (
            tid, imdb_id, m.get("title", ""), m.get("original_language", ""),
            rel_year, rel_date, m.get("popularity", 0.0), m.get("vote_average", 0.0),
            m.get("poster_path"), m.get("backdrop_path"), m.get("overview", ""),
            json.dumps(genres), json.dumps(cast), anim_flag
        ))
        count += 1
    conn.commit()
    print(f"[+] Synced {count} movies for {name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", type=int, default=5, help="Pages per category (20 movies/page)")
    args = parser.parse_args()

    if not TMDB_API_KEY:
        print("ERROR: TMDB_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    sync_category(conn, "Tamil Movies", {"with_original_language": "ta", "sort_by": "popularity.desc"}, pages=args.pages)
    sync_category(conn, "Hollywood Movies", {"with_original_language": "en", "without_genres": "16", "sort_by": "popularity.desc"}, pages=args.pages)
    sync_category(conn, "Animated Movies", {"with_genres": "16", "sort_by": "popularity.desc"}, pages=args.pages, is_animated=1)

    conn.close()
    print("[✓] Database sync complete:", DB_PATH)


if __name__ == "__main__":
    main()
