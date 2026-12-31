#!/usr/bin/env python3
"""Build static JSON catalog files into docs/ so the addon can be served by GitHub Pages
(zero servers, zero request limits). Reuses the live builders in server.py."""

import json
import os
import time

import server

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE_DIR, "docs")

# Static hosting has no per-genre/year/search endpoints; only pagination (skip=0..)
SKIP_EXTRA = [{"name": "skip", "isRequired": False, "options": ["0"]}]


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def build_catalog(catalog):
    cid = catalog["id"]
    typ = catalog["type"]
    if cid in server.MUSTWATCH:
        return server.query_mustwatch(cid)
    if cid in server.LIVE_OTT:
        return server.query_ott_live(cid)
    if cid in server.LATEST_LIVE:
        return server.query_latest_live(cid)
    if typ == "series":
        return server.query_series_catalog(cid)
    return server.query_catalog(cid)


def main():
    manifest = server.get_manifest()
    for c in manifest.get("catalogs", []):
        c["extra"] = SKIP_EXTRA
    write_json(os.path.join(OUT, "manifest.json"), manifest)
    write_json(os.path.join(OUT, "health.json"),
               {"status": "ok", "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    total = 0
    for c in manifest["catalogs"]:
        cid = c["id"]
        typ = c["type"]
        t0 = time.time()
        try:
            res = build_catalog(c)
        except Exception as e:
            print(f"[!] {typ}/{cid} failed: {e}")
            raise
        n = len(res.get("metas") or [])
        total += n
        base = os.path.join(OUT, "catalog", typ)
        write_json(os.path.join(base, cid + ".json"), res)
        # also answer skip=0 requests (client pagination)
        write_json(os.path.join(base, cid, "skip=0.json"), res)
        print(f"[+] {typ}/{cid}: {n} items in {time.time() - t0:.1f}s")

    open(os.path.join(OUT, ".nojekyll"), "w").close()

    site = "https://maady012.github.io/nuvio-catalog-addon"
    rows = "\n".join(
        f'<li>{c["name"]} — <code>{c["type"]}/{c["id"]}</code></li>'
        for c in manifest["catalogs"]
    )
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
        f.write(f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Nuvio Curated Catalogs</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 1rem;line-height:1.6}}</style>
</head><body>
<h1>Nuvio Curated Catalogs (static)</h1>
<p>Addon manifest URL: <code>{site}/manifest.json</code></p>
<ul>{rows}</ul>
<p>Version {manifest["version"]} · built {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())} · {total} items</p>
</body></html>""")
    print(f"[✓] static site built in {OUT} ({total} items total)")


if __name__ == "__main__":
    main()
