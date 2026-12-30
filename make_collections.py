#!/usr/bin/env python3
"""Emit a Nuvio Collections JSON array (2 hubs: Tamil OTT, Animated OTT).

Runnable:  python3 make_collections.py > nuvio_collections.json

Logos were fetched once from TMDB /watch/providers/movie?watch_region=IN and
hardcoded below so this script is stdlib-only and fully offline after that.
"""
import json

ADDON_ID = "org.nuvio.curatedcatalog"

PLATFORMS_TAMIL = ["Netflix", "Prime Video", "JioHotstar", "Sun NXT", "Aha", "ZEE5", "SonyLIV"]
PLATFORMS_ANIM = ["Netflix", "Prime Video", "JioHotstar", "Apple TV+"]

# Fetched once from TMDB /watch/providers/movie?watch_region=IN (provider_id -> logo_path)
OTT_LOGOS = {
    "Netflix": "https://image.tmdb.org/t/p/original/gkBLKY6aHLKHmlyUlZW21l6hW4X.png",
    "Prime Video": "https://image.tmdb.org/t/p/original/hZcSuXWwGHuXFqlxbDa4Vg4ry3S.png",
    "Apple TV+": "https://image.tmdb.org/t/p/original/aeDW7YrusPzEnc2KJIptzfdxR4F.png",
    "JioHotstar": "https://image.tmdb.org/t/p/original/lTVa4HMlQ1geqGOsbjTCTZlUHvH.png",
    "ZEE5": "https://image.tmdb.org/t/p/original/pfeITyrBqroo4i1L9yuyHOuF8qJ.png",
    "SonyLIV": "https://image.tmdb.org/t/p/original/tacvnnbP2lFnnHE20DfwefuVqZe.png",
    "Sun NXT": "https://image.tmdb.org/t/p/original/aOdc0phvarGQPIWe9qTZgKMbuJ1.png",
    "Aha": "https://image.tmdb.org/t/p/original/lQfufiZGM4PKayHZrWDADGC1aU3.png",
}


def slugify(title):
    return "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")


def folder(platform, catalog_id):
    return {
        "id": f"{catalog_id}-{slugify(platform)}",
        "title": platform,
        "coverImageUrl": OTT_LOGOS.get(platform, ""),
        "tileShape": "square",
        "hideTitle": False,
        "sources": [{
            "provider": "addon",
            "addonId": ADDON_ID,
            "type": "movie",
            "catalogId": catalog_id,
            "genre": platform,
        }],
    }


def collection(cid, title, platforms, catalog_id):
    return {
        "id": cid,
        "title": title,
        "backdropImageUrl": None,
        "pinToTop": False,
        "viewMode": "TABBED_GRID",
        "showAllTab": True,
        "folders": [folder(p, catalog_id) for p in platforms],
    }


COLLECTIONS = [
    collection("tamil-ott-hub", "Tamil OTT", PLATFORMS_TAMIL, "tamil-ott"),
    collection("animated-ott-hub", "Animated OTT", PLATFORMS_ANIM, "animated-ott-en"),
]

if __name__ == "__main__":
    print(json.dumps(COLLECTIONS, indent=2))
