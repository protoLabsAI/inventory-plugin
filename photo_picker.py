"""Validated, data-only props for the Inventory chat picker (ADR 0118)."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .labels import norm_item_id
from .photo_sources import OPENVERSE_ID, image_url_allowed

KIND = "inventory-photo-picker"
FRAME = "photo-picker.html"
MAX_CHOICES = 6


def _source_allowed(url):
    if not isinstance(url, str) or len(url) > 1024 or any(c in url for c in "\r\n\\\t"):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc in {
        "commons.wikimedia.org",
        "www.flickr.com",
        "flickr.com",
        "openverse.org",
    }


def validate(props: dict) -> str | None:
    if set(props) != {"item_id", "limit", "photos"}:
        return "unexpected picker fields"
    item = props["item_id"]
    if not isinstance(item, str) or (item and norm_item_id(item) != item):
        return "invalid inventory ID"
    photos = props["photos"]
    if not isinstance(photos, list) or not 1 <= len(photos) <= MAX_CHOICES:
        return "expected one to six photos"
    if type(props["limit"]) is not int or not 1 <= props["limit"] <= len(photos):
        return "invalid selection limit"
    seen = set()
    for p in photos:
        if not isinstance(p, dict) or set(p) != {"id", "title", "image", "source", "license", "size"}:
            return "unexpected photo fields"
        if not all(isinstance(v, str) for v in p.values()):
            return "invalid photo value"
        if not OPENVERSE_ID.fullmatch(p["id"]) or p["id"] in seen:
            return "invalid or repeated photo ID"
        seen.add(p["id"])
        if not image_url_allowed(p["image"]) or not _source_allowed(p["source"]):
            return "unsupported image or source"
        if (
            p["license"] not in ("cc0", "pdm")
            or len(p["title"]) > 120
            or not re.fullmatch(r"(?:\d{1,6} × \d{1,6})?", p["size"])
        ):
            return "invalid photo details"
    return None


def picker_props(results, item_id, limit):
    photos = []
    for row in results:
        id_ = row["id"]
        source = row.get("foreign_landing_url")
        w, h = row.get("width"), row.get("height")
        photos.append(
            {
                "id": id_,
                "title": " ".join(str(row.get("title") or "Untitled photo").split())[:120],
                "image": row["url"],
                "source": source if _source_allowed(source) else f"https://openverse.org/image/{id_}/",
                "license": row["license"],
                "size": f"{w} × {h}" if all(type(n) is int and 0 < n < 1000000 for n in (w, h)) else "",
            }
        )
    return {"item_id": item_id, "photos": photos, "limit": min(limit, len(photos))}
