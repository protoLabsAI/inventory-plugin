"""Correcting a recorded sale: void it, move it to the right item, or fix its fees/shipping/date."""

from __future__ import annotations

import pytest
from inventory_plugin.store import InventoryError


def _lot(store, lid):
    store.upsert_lot({"id": lid, "name": "Lot " + lid, "acquisition_cost": 10}, actor="t")


def _item(store, iid, lot="", qty=1):
    data = {"id": iid, "name": "Thing " + iid, "quantity": qty}
    if lot:
        data["lot_id"] = lot
    store.upsert_item(data, actor="t")


def _realized(store, lot_id):
    [lot] = [lr for lr in store.summary()["lots"] if lr["id"] == lot_id]
    return lot["realized"]


def _audits(store, entity, entity_id):
    return [a for a in store.audit_log(limit=200) if a["entity"] == entity and a["entity_id"] == str(entity_id)]


@pytest.fixture
def two_lots(store):
    _lot(store, "L1")
    _lot(store, "L2")
    return store


# ── void ──────────────────────────────────────────────────────────────────────
def test_void_drops_the_sale_from_summary_pick_list_and_history(two_lots):
    store = two_lots
    _item(store, "A", lot="L1", qty=3)
    keep = store.mark_sold("A", price=20, channel="eBay", fees=2, shipping_charged=5, shipping_cost=4, actor="t")
    bad = store.mark_sold("A", price=30, channel="eBay", fees=3, shipping_charged=6, shipping_cost=5, actor="t")
    before = _realized(store, "L1")
    snap = store.void_sale(bad["id"], reason="wrong item scanned", actor="kj")

    after = _realized(store, "L1")
    assert round(before["gross"] - after["gross"], 2) == 36.0  # price + shipping charged
    assert round(before["net"] - after["net"], 2) == bad["net"] == 28.0
    assert [s["id"] for s in store.to_pack()] == [keep["id"]]
    assert [s["id"] for s in store.list_sales()] == [keep["id"]]
    assert [s["id"] for s in store.get_item("A")["sales"]] == [keep["id"]]
    assert snap["id"] == bad["id"] and snap["price"] == 30.0 and snap["voided"] is True

    [audit] = [a for a in _audits(store, "sale", bad["id"]) if a["action"] == "void"]
    assert audit["actor"] == "kj"
    assert audit["changes"]["reason"] == "wrong item scanned"
    assert audit["changes"]["snapshot"]["price_cents"] == 3000
    assert audit["changes"]["snapshot"]["item_id"] == "A"


def test_void_partial_sale_adds_the_quantity_back(store):
    _item(store, "A", qty=5)
    before = store.get_item("A")["status"]
    sale = store.mark_sold("A", price=10, channel="eBay", quantity=2, actor="t")
    assert store.get_item("A")["quantity"] == 3
    store.void_sale(sale["id"], reason="dup", actor="t")
    item = store.get_item("A")
    assert item["quantity"] == 5 and item["status"] == before
    audit = [a for a in _audits(store, "item", "A") if a["action"] == "update"][0]
    assert audit["changes"]["quantity"] == [3, 5]


def test_void_on_a_sold_item_with_an_active_listing_returns_it_to_listed(store):
    _item(store, "A")
    store.add_listing("A", channel="eBay", actor="t")
    store.add_listing("A", channel="Facebook", actor="t")
    sale = store.mark_sold("A", price=10, channel="Mercari", actor="t")  # both listings flagged needs_end
    assert store.get_item("A")["status"] == "sold"
    # Put one listing back up so the item has an active listing.
    with store._tx() as con:
        con.execute("UPDATE listings SET state='active' WHERE item_id='A' AND channel='eBay'")
    store.void_sale(sale["id"], reason="buyer never paid", actor="t")
    item = store.get_item("A")
    assert item["status"] == "listed" and item["quantity"] == 1


def test_void_on_a_sold_item_without_a_listing_returns_it_to_available(store):
    _item(store, "A", qty=2)
    sale = store.mark_sold("A", price=10, channel="eBay", quantity=2, actor="t")
    assert store.get_item("A")["status"] == "sold"
    store.void_sale(sale["id"], reason="test sale", actor="t")
    item = store.get_item("A")
    assert item["status"] == "available" and item["quantity"] == 2
    [audit] = [a for a in _audits(store, "item", "A") if a["action"] == "update"]
    assert audit["changes"]["status"] == ["sold", "available"]


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_void_needs_a_reason_and_changes_nothing(store, reason):
    _item(store, "A")
    sale = store.mark_sold("A", price=10, channel="eBay", actor="t")
    n_audit = len(store.audit_log(limit=500))
    with pytest.raises(InventoryError, match="reason"):
        store.void_sale(sale["id"], reason=reason, actor="t")
    assert [s["id"] for s in store.list_sales()] == [sale["id"]]
    assert store.get_item("A")["status"] == "sold"
    assert len(store.audit_log(limit=500)) == n_audit


def test_void_unknown_sale_changes_nothing(store):
    _item(store, "A")
    sale = store.mark_sold("A", price=10, channel="eBay", actor="t")
    n_audit = len(store.audit_log(limit=500))
    for bad in (sale["id"] + 99, "nope"):
        with pytest.raises(InventoryError, match="no sale"):
            store.void_sale(bad, reason="x", actor="t")
    assert len(store.list_sales()) == 1 and len(store.audit_log(limit=500)) == n_audit


# ── reassign ──────────────────────────────────────────────────────────────────
def test_reassign_moves_stock_money_and_audits_the_item_ids(two_lots):
    store = two_lots
    _item(store, "A", lot="L1")
    _item(store, "B", lot="L2", qty=3)
    sale = store.mark_sold("A", price=25, channel="eBay", fees=3, shipping_charged=4, shipping_cost=4, actor="t")
    l1, l2 = _realized(store, "L1"), _realized(store, "L2")
    assert l1 == {"gross": 29.0, "net": 22.0} and l2 == {"gross": 0.0, "net": 0.0}

    out = store.reassign_sale(sale["id"], "B", actor="kj")
    assert out["item_id"] == "B" and out["previous_item_id"] == "A" and out["remaining_quantity"] == 2
    assert _realized(store, "L1") == {"gross": 0.0, "net": 0.0}
    assert _realized(store, "L2") == {"gross": 29.0, "net": 22.0}
    a, b = store.get_item("A"), store.get_item("B")
    assert a["status"] == "available" and a["quantity"] == 1
    assert b["quantity"] == 2 and b["status"] != "sold"
    [audit] = [x for x in _audits(store, "sale", sale["id"]) if x["action"] == "reassign"]
    assert audit["changes"]["item_id"] == ["A", "B"] and audit["actor"] == "kj"
    [row] = [s for s in store.to_pack() if s["id"] == sale["id"]]
    assert row["item_name"] == "Thing B"


def test_reassign_sells_the_last_unit_of_the_target(store):
    _item(store, "A", qty=4)
    _item(store, "B")
    store.add_listing("B", channel="eBay", actor="t")
    sale = store.mark_sold("A", price=10, channel="eBay", actor="t")
    out = store.reassign_sale(sale["id"], "B", actor="t")
    assert out["item_status"] == "sold"
    assert store.get_item("A")["quantity"] == 4
    b = store.get_item("B")
    assert b["status"] == "sold" and b["listings"][0]["state"] == "sold"


def test_reassign_refuses_a_closed_target_unless_forced(store):
    _item(store, "A")
    _item(store, "B")
    store.mark_sold("B", price=5, channel="eBay", actor="t")
    sale = store.mark_sold("A", price=10, channel="eBay", actor="t")
    n_audit = len(store.audit_log(limit=500))
    with pytest.raises(InventoryError, match="already sold"):
        store.reassign_sale(sale["id"], "B", actor="t")
    assert store.get_item("A")["status"] == "sold"
    assert len(store.audit_log(limit=500)) == n_audit

    store.reassign_sale(sale["id"], "B", actor="t", force=True)
    assert store.get_item("A")["status"] == "available"
    assert [s["item_id"] for s in store.list_sales()] == ["B", "B"]


def test_reassign_refuses_unknown_target_or_sale(store):
    _item(store, "A")
    sale = store.mark_sold("A", price=10, channel="eBay", actor="t")
    with pytest.raises(InventoryError, match="no item"):
        store.reassign_sale(sale["id"], "ZZ", actor="t")
    with pytest.raises(InventoryError, match="no sale"):
        store.reassign_sale(sale["id"] + 50, "A", actor="t")
    assert store.get_item("A")["status"] == "sold"
    assert store.list_sales()[0]["item_id"] == "A"


# ── update ────────────────────────────────────────────────────────────────────
def test_update_changes_only_given_fields_recomputes_net_and_audits(store):
    _item(store, "A")
    sale = store.mark_sold(
        "A", price=50, channel="eBay", fees=5, shipping_charged=8, shipping_cost=6, sold_on="2026-11-01", actor="t"
    )
    assert sale["net"] == 47.0
    out = store.update_sale(
        sale["id"], fees="6.50", shipping_cost=7.25, notes="settled", sold_on="2026-11-02", actor="kj"
    )
    assert out["fees"] == 6.5 and out["shipping_cost"] == 7.25 and out["notes"] == "settled"
    assert out["sold_on"] == "2026-11-02"
    assert out["price"] == 50.0 and out["shipping_charged"] == 8.0 and out["quantity"] == 1
    assert out["net"] == round(50 + 8 - 6.5 - 7.25, 2)
    [audit] = [a for a in _audits(store, "sale", sale["id"]) if a["action"] == "update"]
    ch = audit["changes"]
    assert audit["actor"] == "kj"
    assert ch["fees"] == [5.0, 6.5] and ch["shipping_cost"] == [6.0, 7.25]
    assert ch["notes"] == ["", "settled"] and ch["sold_on"] == ["2026-11-01", "2026-11-02"]
    assert ch["net"] == [47.0, 44.25]
    assert out["changed"] == ["fees", "net", "notes", "shipping_cost", "sold_on"]
    assert "shipping_charged" not in ch and "price" not in ch


def test_update_net_flows_into_summary(two_lots):
    store = two_lots
    _item(store, "A", lot="L1")
    sale = store.mark_sold("A", price=20, channel="eBay", actor="t")
    store.update_sale(sale["id"], shipping_charged=5, actor="t")
    assert _realized(store, "L1") == {"gross": 25.0, "net": 25.0}


def test_update_with_no_change_writes_no_audit(store):
    _item(store, "A")
    sale = store.mark_sold("A", price=20, channel="eBay", fees=2, actor="t")
    out = store.update_sale(sale["id"], fees=2, actor="t")
    assert out["fees"] == 2.0 and out["changed"] == []
    assert not [a for a in _audits(store, "sale", sale["id"]) if a["action"] == "update"]


@pytest.mark.parametrize(
    "kwargs",
    [{"fees": "lots"}, {"shipping_cost": -1}, {"sold_on": "11/02/2026"}, {"sold_on": "2026-02-30"}, {"sold_on": ""}],
)
def test_update_refuses_bad_values_and_changes_nothing(store, kwargs):
    _item(store, "A")
    sale = store.mark_sold("A", price=20, channel="eBay", fees=2, sold_on="2026-11-01", actor="t")
    with pytest.raises(InventoryError):
        store.update_sale(sale["id"], notes="should not land", **kwargs, actor="t")
    [row] = store.list_sales()
    assert row == {k: sale[k] for k in row}


def test_update_unknown_sale_raises(store):
    with pytest.raises(InventoryError, match="no sale"):
        store.update_sale(1, notes="x", actor="t")


def test_price_and_quantity_are_not_editable(store):
    _item(store, "A")
    sale = store.mark_sold("A", price=20, channel="eBay", actor="t")
    with pytest.raises(TypeError):
        store.update_sale(sale["id"], price=30, actor="t")
    with pytest.raises(TypeError):
        store.update_sale(sale["id"], quantity=2, actor="t")
