import os
import json
import sqlite3
import urllib.parse
import requests
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

DB_PATH = os.environ.get("DB_PATH", "movies.db")
GITHUB_DB_URL = os.environ.get("GITHUB_DB_URL", "")
TMDB_IMG = "https://image.tmdb.org/t/p"

app = FastAPI(title="Nuvio Curated Catalogs")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

GENRES = [
    "Action", "Adventure", "Animation", "Comedy", "Crime",
    "Drama", "Family", "Fantasy", "Horror", "Mystery",
    "Romance", "Sci-Fi", "Thriller"
]
YEARS = [str(y) for y in range(2026, 1989, -1)]


def ensure_db():
    if not os.path.exists(DB_PATH) and GITHUB_DB_URL:
        print(f"[*] Downloading {DB_PATH} from {GITHUB_DB_URL}...")
        r = requests.get(GITHUB_DB_URL, timeout=60)
        r.raise_for_status()
        with open(DB_PATH, "wb") as f:
            f.write(r.content)


def get_conn():
    ensure_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/health")
def health():
    return {"status": "ok", "db_exists": os.path.exists(DB_PATH)}


@app.get("/manifest.json")
def manifest():
    extra = [
        {"name": "genre", "options": GENRES + YEARS, "isRequired": False},
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]
    return {
        "id": "org.nuvio.curatedcatalog",
        "version": "1.0.0",
        "name": "Nuvio Curated Catalogs",
        "description": "Tamil, Hollywood & Animated Movies (TMDB + IMDb IDs for MediaFusion/AIOStreams)",
        "resources": ["catalog"],
        "types": ["movie"],
        "idPrefixes": ["tt", "tmdb:"],
        "catalogs": [
            {"type": "movie", "id": "tamil-movies", "name": "Tamil Movies", "extra": extra},
            {"type": "movie", "id": "hollywood-movies", "name": "Hollywood Movies", "extra": extra},
            {"type": "movie", "id": "animated-movies", "name": "Animated Movies", "extra": extra},
        ],
    }


def query_catalog(catalog_id: str, genre: str = None, year: str = None, search: str = None, skip: int = 0):
    conn = get_conn()
    where = []
    params = []

    if catalog_id == "tamil-movies":
        where.append("original_lang = 'ta'")
    elif catalog_id == "hollywood-movies":
        where.append("original_lang = 'en' AND is_animated = 0")
    elif catalog_id == "animated-movies":
        where.append("is_animated = 1")

    # Support year passed either via `year` param or `genre` param (Stremio style)
    if genre:
        if genre.isdigit() and len(genre) == 4:
            where.append("release_year = ?")
            params.append(int(genre))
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
        ORDER BY popularity DESC
        LIMIT 50 OFFSET ?
    """
    params.append(skip)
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


@app.get("/catalog/movie/{catalog_id}.json")
def catalog_root(catalog_id: str, genre: str = None, year: str = None, search: str = None, skip: int = 0):
    return query_catalog(catalog_id, genre=genre, year=year, search=search, skip=skip)


@app.get("/catalog/movie/{catalog_id}/{extra}.json")
def catalog_extra(catalog_id: str, extra: str):
    parsed = urllib.parse.parse_qs(extra)
    genre = parsed.get("genre", [None])[0]
    year = parsed.get("year", [None])[0]
    search = parsed.get("search", [None])[0]
    skip = int(parsed.get("skip", ["0"])[0])
    return query_catalog(catalog_id, genre=genre, year=year, search=search, skip=skip)
