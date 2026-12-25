"""Inventory item attachments, provenance and draft boundaries."""

import io
import json
import sys
import types
import zipfile

import httpx
from inventory_plugin import photos
from inventory_plugin.store import InventoryStore
from inventory_plugin.tools import build_tools
from langchain_core.messages import HumanMessage

from tests.test_api import _client
from tests.test_photos import jpeg


def test_upload_is_private_to_item_and_survives_reopen(registry):
    client, _ = _client(registry)
    store = InventoryStore(registry.config["db_path"])
    for item in ["A", "B"]:
        store.upsert_item({"id": item, "name": item})
    root = "/api/plugins/inventory/items/"
    url = root + "A/photos"
    assert client.post(url, content=b"bad").status_code == 400
    assert client.post(root + "missing/photos", content=jpeg()).status_code == 404
    assert client.post(url, content=b"x", headers={"Content-Length": str(photos.MAX_BYTES + 1)}).status_code == 413
    photo = client.post(url, content=jpeg()).json()["photo"]
    assert client.post(url, content=jpeg()).json()["photo"]["duplicate"]
    pid = photo["photo_id"]
    assert store.get_item("A")["photos"][0]["photo_id"] == pid
    assert client.get(root + "B/photos/" + pid).status_code == 404
    assert client.delete(root + "B/photos/" + pid).status_code == 400
    response = client.get(url + "/" + pid)
    assert response.headers["content-type"] == "image/jpeg"
    assert photos.exif_ifd0_tags(response.content) == [0x112]
    paths = store.draft_photo_files("A")
    assert len(paths) == 1
    with zipfile.ZipFile(io.BytesIO(client.get(url + ".zip").content)) as z:
        assert z.read("01-A.jpg") == response.content
    assert client.delete(url + "/" + pid).is_success
    assert not paths[0][0].exists()
    assert client.get(url + ".zip").status_code == 404


def test_chat_saves_only_attachments_from_this_conversation(seeded, monkeypatch, tmp_path):
    mid = "a" * 32
    img = tmp_path / (mid + ".jpg")
    img.write_bytes(jpeg())
    (tmp_path / ("." + mid + ".json")).write_text(
        json.dumps({"meta": {"source": "user_attachment", "session_id": "s"}})
    )
    media = types.ModuleType("infra.media")
    media.media_dir = lambda: tmp_path
    media.resolve_media = lambda name: (tmp_path / name, "image/jpeg")
    monkeypatch.setitem(sys.modules, "infra.media", media)
    t = next(t for t in build_tools(seeded, {}) if t.name == "inventory_save_photos")
    msg = HumanMessage(content=[{"type": "text", "text": "[attached-image refs] image 1 = `" + mid + "`"}])
    args = {"item_id": "A", "state": {"messages": [msg], "session_id": "other"}}
    assert not json.loads(t.invoke(args))["ok"]
    args["state"]["session_id"] = "s"
    assert json.loads(t.invoke(args))["ok"]
    assert json.loads(t.invoke({**args, "media_ids": [mid]}))["saved"][0]["duplicate"]
    assert not json.loads(t.invoke({**args, "media_ids": ["../secret"]}))["ok"]
    assert not json.loads(t.invoke({**args, "media_ids": [mid] * 25}))["ok"]
    img.unlink()
    expired = json.loads(t.invoke(args))
    assert not expired["ok"] and "expired" in expired["error"]
    assert seeded.get_item("A")["photos"][0]["source"] == "chat"
    path = seeded.draft_photo_files("A")[0][0]
    assert path.is_file()
    seeded.delete_lot("LOT-1", cascade=True)
    assert not path.exists()


def test_openverse_rechecks_rights_and_respects_condition(seeded, monkeypatch):
    photo_id = "12345678-1234-1234-1234-123456789abc"
    row = {"id": photo_id, "url": "https://upload.wikimedia.org/test.jpg", "title": "Team A", "license": "cc0"}

    def fetch(req):
        if req.url.host == "upload.wikimedia.org":
            return httpx.Response(200, content=jpeg())
        if req.url.path.endswith(photo_id + "/"):
            return httpx.Response(200, json=row)
        return httpx.Response(
            200, json={"results": [row, dict(row, url="https://localhost/file.jpg"), dict(row, license="by-nc")]}
        )

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(fetch), **kw))
    tools = {t.name: t for t in build_tools(seeded, {})}
    hits = json.loads(tools["inventory_find_stock_photo"].invoke({"query": "Team A"}))["results"]
    assert [h["id"] for h in hits] == [photo_id]
    args = {"item_id": "A", "photo_id": photo_id}
    save = tools["inventory_save_stock_photo"]
    row["mature"] = True
    assert not json.loads(save.invoke(args))["ok"]
    row["mature"] = False
    row["license"] = "by-nc"
    assert not json.loads(save.invoke(args))["ok"]
    row["license"] = "cc0"
    assert json.loads(save.invoke(args))["photo"]["reference_only"]
    assert not seeded.draft_photo_files("A")
    seeded.upsert_item({"id": "A", "condition": "NIB"})
    assert seeded.get_draft("A")["photos"][0]["credit"]["license"] == "cc0"
    assert len(seeded.draft_photo_files("A")) == 1
    assert not seeded.draft_photo_files("A", include_stock=False)
    seeded.upsert_item({"id": "A", "condition": "Used"})
    assert not seeded.draft_photo_files("A")


def test_item_photo_service_shares_only_the_selected_sanitized_attachment(registry):
    services = {}
    registry.register_service = services.__setitem__
    _client(registry)
    photo = services["item_photo"]
    store = InventoryStore(registry.config["db_path"])
    for item in ("A", "B"):
        store.upsert_item(dict(id=item, name=item))
    pid = store.add_item_photo("A", jpeg(), source="chat")["photo_id"]
    stock = store.add_item_photo("B", jpeg(), source="stock", credit={"license": "CC0"})["photo_id"]
    data, mime = photo("A", pid)
    assert mime == "image/jpeg" and photos.exif_ifd0_tags(data) == [0x112]
    assert photo("B", pid) is None and photo("B", stock) is None
    store.remove_item_photo("A", pid)
    assert photo("A", pid) is None
