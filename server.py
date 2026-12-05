import os
import json
import sqlite3
import urllib.parse
import requests
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

DB_PATH = os.environ.get("DB_PATH", "movies.db")
GITHUB_DB_URL = os.environ.get("GITHUB_DB_URL", "")
PORT = int(os.environ.get("PORT", "8765"))
TMDB_IMG = "https://image.tmdb.org/t/p"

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


def get_manifest():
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


class CatalogHandler(BaseHTTPRequestHandler):
    def send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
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
            if path == "/manifest.json":
                return self.send_json(get_manifest())
            if path == "/api/movies":
                catalog_id = qs.get("catalog", ["tamil-movies"])[0]
                genre = qs.get("genre", [None])[0]
                year = qs.get("year", [None])[0]
                search = qs.get("search", [None])[0]
                skip = int(qs.get("skip", ["0"])[0])
                conn = get_conn()
                where, params = [], []
                if catalog_id == "tamil-movies":
                    where.append("original_lang = 'ta'")
                elif catalog_id == "hollywood-movies":
                    where.append("original_lang = 'en' AND is_animated = 0")
                elif catalog_id == "animated-movies":
                    where.append("is_animated = 1")
                if genre:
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
                sql = f"SELECT * FROM movies WHERE {where_sql} ORDER BY popularity DESC LIMIT 60 OFFSET ?"
                params.append(skip)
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
                    })
                return self.send_json({"movies": movies})

            if path.startswith("/catalog/movie/") and path.endswith(".json"):
                parts = path[len("/catalog/movie/"):-len(".json")].split("/", 1)
                catalog_id = parts[0]
                extra_qs = urllib.parse.parse_qs(parts[1]) if len(parts) > 1 else {}
                merged = {**extra_qs, **qs}
                genre = merged.get("genre", [None])[0]
                year = merged.get("year", [None])[0]
                search = merged.get("search", [None])[0]
                skip = int(merged.get("skip", ["0"])[0])
                return self.send_json(query_catalog(catalog_id, genre=genre, year=year, search=search, skip=skip))

            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    print(f"[*] Starting Nuvio Catalog Addon on http://0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), CatalogHandler).serve_forever()
