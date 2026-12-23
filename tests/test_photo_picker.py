"""Photo picker cards carry trusted image pointers and preserve the selected order."""

import json

from inventory_plugin import photo_picker, photo_sources
from inventory_plugin.store import InventoryError
from inventory_plugin.tools import build_tools

from tests.test_api import _client
from tests.test_photos import jpeg


def result(n):
    return {
        "id": f"ceab3000-4321-4321-abcd-{n:012d}",
        "title": f"Model {n}",
        "license": "cc0",
        "url": f"https://upload.wikimedia.org/{n}.jpg",
    }


def test_search_returns_bounded_card_without_sending_item_id_to_openverse(seeded, monkeypatch):
    def search(query):
        return [result(i) for i in range(3)] if query == "public model" else []

    monkeypatch.setattr(photo_sources, "stock_photos", search)

    def encode(kind, props):
        return json.dumps({"component": kind, "props": props})

    find = next(t for t in build_tools(seeded, {}, encode_component=encode) if t.name == "inventory_find_stock_photo")
    text, encoded = find.invoke({"item_id": "A", "max_photos": 1, "query": "public model"}).splitlines()
    card = json.loads(encoded)
    assert card["component"] == "inventory-photo-picker"
    props = card["props"]
    assert props["limit"] == 1 and props["item_id"] == "A"
    assert [p["id"] for p in props["photos"]] == [p["id"] for p in json.loads(text)["results"]]
    assert photo_picker.validate(props) is None
    assert photo_picker.validate(dict(props, limit=4))
    assert photo_picker.validate(dict(props, photos=[props["photos"][0]] * 2))
    for field, bad in [
        ("image", "https://upload.wikimedia.org.evil.test/a.jpg"),
        ("source", "javascript:alert(1)"),
        ("id", "bogus"),
        ("license", "by-nc"),
    ]:
        changed = dict(props["photos"][0], **{field: bad})
        assert photo_picker.validate(dict(props, photos=[changed]))
    assert not json.loads(find.invoke({"query": "missing"}))["results"]
    assert not json.loads(find.invoke({"query": "public model", "item_id": "missing"}))["ok"]
    assert not json.loads(find.invoke({"query": "public model", "max_photos": 0}))["ok"]


def test_multi_pick_preserves_order_and_reports_partial_failure(seeded, monkeypatch):
    def fetch(selected):
        n = int(selected[-1])
        if n == 2:
            raise InventoryError("no longer available")
        return jpeg(orientation=n), result(n)

    monkeypatch.setattr(photo_sources, "download_stock", fetch)
    save = next(t for t in build_tools(seeded, {}) if t.name == "inventory_save_stock_photo")
    ids = [result(i)["id"] for i in (3, 2, 1, 3)]
    assert not json.loads(save.invoke({"item_id": "A", "photo_ids": [ids[0], "bad"]}))["ok"]
    assert not seeded.get_item("A")["photos"]
    reply = json.loads(save.invoke({"item_id": "A", "photo_ids": ids}))
    assert not reply["ok"] and [p["id"] for p in reply["failed"]] == [ids[1]]
    assert [p["credit"]["id"] for p in seeded.get_item("A")["photos"]] == [ids[0], ids[2]]


def test_picker_is_a_public_page_with_restricted_image_origins(registry):
    client, _ = _client(registry)
    page = client.get("/plugins/inventory/photo-picker.html")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
