"""Read a chat attachment or find reusable stock imagery. No caller-supplied filesystem paths or URLs."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import httpx

from .photos import MAX_BYTES
from .store import InventoryError

_SEARCH = "https://api.openverse.org/v1/images/"
_HEADERS = {"User-Agent": "ProtoAgentInventory/0.19 (https://github.com/protoLabsAI/inventory-plugin)"}
_HOSTS = {"upload.wikimedia.org", "live.staticflickr.com"}


def chat_images(state, media_ids):
    from infra.media import media_dir, resolve_media

    session = state.get("session_id") if isinstance(state, dict) else getattr(state, "session_id", None)
    if not session:
        raise InventoryError("Attach images in a regular Merchant chat or use Add photos on the item.")
    if not media_ids:
        messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", [])
        latest = next((m for m in reversed(messages) if getattr(m, "type", "") == "human"), None)
        content = getattr(latest, "content", "")
        if isinstance(content, list):
            content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        marker = "[attached-image refs]"
        if marker in content:
            media_ids = re.findall(r"image \d+ = `([0-9a-f]{32})`", content.rsplit(marker, 1)[1])
    if not media_ids or len(media_ids) > 24:
        raise InventoryError("Attach 1–24 photos to this message or specify their chat media IDs.")
    for mid in dict.fromkeys(media_ids):
        if not re.fullmatch("[a-f0-9]{32}", mid):
            raise InventoryError("Use the media ID from the attachment, not a URL or path.")
        root = media_dir()
        try:
            meta = json.loads((root / f".{mid}.json").read_text())["meta"]
            if meta.get("source") == "user_attachment" and meta.get("session_id") == session:
                for entry in root.glob(mid + ".*"):
                    found = resolve_media(entry.name)
                    if found and not entry.is_symlink() and found[1].startswith("image/"):
                        with found[0].open("rb") as f:
                            yield f.read(MAX_BYTES + 1)
                        break
                else:
                    raise InventoryError("Attachment expired. Please attach it again.")
                continue
        except InventoryError:
            raise
        except (OSError, KeyError, ValueError, AttributeError):
            pass
        raise InventoryError("Photo unavailable in this chat. Attach it here or use Add photos.")


OPENVERSE_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def image_url_allowed(url):
    if not isinstance(url, str) or len(url) > 2048 or any(c in url for c in "\r\n\t\\"):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.netloc in _HOSTS
        and parsed.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
    )


def _candidate(row):
    if (
        not image_url_allowed(row.get("url"))
        or row.get("license") not in ("cc0", "pdm")
        or row.get("mature")
        or not OPENVERSE_ID.fullmatch(str(row.get("id")))
    ):
        return None
    return {
        k: row.get(k)
        for k in ("id", "title", "creator", "license", "license_url", "foreign_landing_url", "url", "width", "height")
    }


def stock_photos(query):
    if not query.strip() or len(query) > 180:
        raise InventoryError("Give a short product name and model.")
    with httpx.Client(timeout=12, headers=_HEADERS, trust_env=False) as client:
        resp = client.get(_SEARCH, params={"q": query, "license": "cc0,pdm", "page_size": 20, "mature": "false"})
        resp.raise_for_status()
        matches = {}
        for row in resp.json()["results"]:
            candidate = _candidate(row)
            if candidate:
                matches.setdefault(candidate["id"], candidate)
        return list(matches.values())[:6]


def download_stock(photo_id):
    if not OPENVERSE_ID.fullmatch(photo_id):
        raise InventoryError("Use an Openverse result ID from inventory_find_stock_photo.")
    with httpx.Client(timeout=15, headers=_HEADERS, trust_env=False) as client:
        resp = client.get(_SEARCH + photo_id + "/")
        resp.raise_for_status()
        credit = _candidate(resp.json())
        if not credit or credit["id"] != photo_id:
            raise InventoryError("This result is unavailable or lacks an eligible source and license.")
        with client.stream("GET", credit["url"]) as image:
            image.raise_for_status()
            data = bytearray()
            for part in image.iter_bytes(chunk_size=65536):
                if len(data) + len(part) > MAX_BYTES:
                    raise InventoryError("This image exceeds 20 MB. Choose a different result.")
                data.extend(part)
        return bytes(data), credit
