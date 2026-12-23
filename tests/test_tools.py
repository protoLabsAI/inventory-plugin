"""The agent tools: JSON in, JSON out, actor 'agent', events emitted, refusals phrased."""

from __future__ import annotations

import json

import inventory_plugin


def _tools(registry):
    inventory_plugin.register(registry)
    return {t.name: t for t in registry.tools}


def test_register_contributes_tools_router_skills(registry):
    inventory_plugin.register(registry)
    names = {t.name for t in registry.tools}
    assert {
        "inventory_summary",
        "inventory_list",
        "inventory_set_price",
        "inventory_mark_sold",
        "inventory_import_csv",
        "inventory_sale_candidates",
        "inventory_sale_propose",
        "inventory_sale_fail",
    } <= names
    assert len(names) == len(registry.tools) == 31
    assert {"inventory_save_photos", "inventory_find_stock_photo", "inventory_save_stock_photo"} <= names
    assert {prefix for _, prefix in registry.routers} == {"/api/plugins/inventory", "/plugins/inventory"}
    assert "skills" in registry.skill_dirs
    for t in registry.tools:
        assert (t.description or "").strip(), f"{t.name} has no description"


def test_lot_item_price_sale_flow(registry):
    t = _tools(registry)
    lot = json.loads(t["inventory_upsert_lot"].invoke({"id": "L1", "name": "Box", "acquisition_cost": 100}))
    assert lot["ok"] and lot["lot"]["acquisition_cost"] == 100.0
    item = json.loads(t["inventory_upsert_item"].invoke({"name": "Team", "lot_id": "L1", "category": "Teams"}))
    iid = item["item"]["id"]
    priced = json.loads(
        t["inventory_set_price"].invoke(
            {
                "item_id": iid,
                "basis": "eBay sold comps (22 sold, incl. shipping)",
                "low": 26,
                "target": 40,
                "high": 51,
                "source": "ebay_sold",
                "n": 22,
                "p25": 26,
                "median": 40,
                "p75": 51,
                "query": "team",
            }
        )
    )
    assert priced["item"]["target"] == 40.0
    got = json.loads(t["inventory_get"].invoke({"item_id": iid}))
    assert got["item"]["observations"][0]["n"] == 22
    listing = json.loads(
        t["inventory_listing"].invoke({"action": "add", "item_id": iid, "channel": "eBay", "price": 40})
    )
    assert listing["ok"] and json.loads(t["inventory_get"].invoke({"item_id": iid}))["item"]["status"] == "listed"
    sale = json.loads(
        t["inventory_mark_sold"].invoke(
            {"item_id": iid, "price": 40, "channel": "eBay", "fees": 5.2, "shipping_charged": 6, "shipping_cost": 5}
        )
    )
    assert sale["sale"]["net"] == 35.8
    summary = json.loads(t["inventory_summary"].invoke({}))
    assert summary["lots"][0]["realized"]["net"] == 35.8
    assert summary["lots"][0]["profit_so_far"] == round(35.8 - 100, 2)
    topics = [e[0] for e in registry.events]
    assert {"lot.changed", "item.changed", "sale.recorded"} <= set(topics)


def test_status_sold_shortcut_is_refused(registry):
    t = _tools(registry)
    out = json.loads(t["inventory_upsert_item"].invoke({"name": "x", "status": "sold"}))
    assert out["ok"] is False and "inventory_mark_sold" in out["error"]


def test_errors_are_json_not_exceptions(registry):
    t = _tools(registry)
    assert json.loads(t["inventory_get"].invoke({"item_id": "nope"}))["ok"] is False
    assert "unknown status" in json.loads(t["inventory_list"].invoke({"status": "nope"}))["error"]
    assert "needs a basis" in json.loads(t["inventory_set_price"].invoke({"item_id": "nope", "basis": ""}))["error"]
    assert json.loads(t["inventory_delete_item"].invoke({"item_id": "nope"}))["ok"] is False
    assert json.loads(t["inventory_listing"].invoke({"action": "zap"}))["ok"] is False


def test_csv_round_trip_through_the_workspace(registry, tmp_path):
    t = _tools(registry)
    (tmp_path / "sheet.csv").write_text(
        "inventory_id,lot_id,item,target_price_usd,status,sold_price_usd\nX1,L,Thing,12.5,Available,\nX2,L,Gone,5,Sold ($5),\n"
    )
    out = json.loads(t["inventory_import_csv"].invoke({"path": "sheet.csv"}))  # relative → workspace_dir
    assert out["ok"] and out["created"] == 2 and out["sales_recorded"] == 1
    exported = json.loads(t["inventory_export_csv"].invoke({"path": "out/items.csv"}))
    assert exported["ok"] and exported["rows"] == 2 and (tmp_path / "out" / "items.csv").exists()
    inline = json.loads(t["inventory_export_csv"].invoke({"kind": "items", "status": "sold"}))
    assert "X2" in inline["csv"] and "X1" not in inline["csv"]
    missing = json.loads(t["inventory_import_csv"].invoke({"path": "nope.csv"}))
    assert missing["ok"] is False


def test_stale_tool(registry):
    t = _tools(registry)
    assert json.loads(t["inventory_stale"].invoke({}))["ok"] is True


def _sold_item(t, name="Team", lot="L1"):
    """A priced item in lot `lot`, sold once on eBay; returns (item_id, sale)."""
    json.loads(t["inventory_upsert_lot"].invoke({"id": lot, "name": "Box", "acquisition_cost": 100}))
    iid = json.loads(t["inventory_upsert_item"].invoke({"name": name, "lot_id": lot}))["item"]["id"]
    sale = json.loads(
        t["inventory_mark_sold"].invoke(
            {"item_id": iid, "price": 40, "channel": "eBay", "fees": 5, "shipping_charged": 6, "shipping_cost": 5}
        )
    )["sale"]
    return iid, sale


def test_inventory_sale_void_drops_it_from_realized_and_the_pick_list(registry):
    t = _tools(registry)
    iid, sale = _sold_item(t)
    assert json.loads(t["inventory_summary"].invoke({}))["lots"][0]["realized"]["net"] == 36.0
    assert [s["id"] for s in json.loads(t["inventory_packing"].invoke({}))["sales"]] == [sale["id"]]
    out = json.loads(t["inventory_sale"].invoke({"action": "void", "sale_id": sale["id"], "reason": "wrong item"}))
    assert out["ok"] is True and out["sale"]["id"] == sale["id"] and out["sale"]["voided"] is True
    summary = json.loads(t["inventory_summary"].invoke({}))
    assert summary["lots"][0]["realized"]["net"] == 0 and summary["totals"]["realized_net"] == 0
    assert json.loads(t["inventory_packing"].invoke({}))["count"] == 0
    assert json.loads(t["inventory_get"].invoke({"item_id": iid}))["item"]["status"] != "sold"
    assert ("sale.voided", {"sale_id": sale["id"], "item_id": iid, "reason": "wrong item"}) in registry.events


def test_inventory_sale_refusals_are_json(registry):
    t = _tools(registry)
    _, sale = _sold_item(t)
    no_reason = json.loads(t["inventory_sale"].invoke({"action": "void", "sale_id": sale["id"]}))
    assert no_reason["ok"] is False and "reason" in no_reason["error"]
    unknown = json.loads(t["inventory_sale"].invoke({"action": "void", "sale_id": 9999, "reason": "x"}))
    assert unknown["ok"] is False and "no sale" in unknown["error"]
    bad_action = json.loads(t["inventory_sale"].invoke({"action": "zap", "sale_id": sale["id"]}))
    assert bad_action["ok"] is False and "action" in bad_action["error"]
    nothing = json.loads(t["inventory_sale"].invoke({"action": "update", "sale_id": sale["id"]}))
    assert nothing["ok"] is False and "nothing to update" in nothing["error"]
    # the refused void left the sale in place
    assert json.loads(t["inventory_packing"].invoke({}))["count"] == 1
    assert not any(topic.startswith("sale.voided") for topic, _ in registry.events)


def test_inventory_sale_reassign_moves_the_sale(registry):
    t = _tools(registry)
    wrong, sale = _sold_item(t, name="Wrong")
    right = json.loads(t["inventory_upsert_item"].invoke({"name": "Right", "lot_id": "L1"}))["item"]["id"]
    out = json.loads(t["inventory_sale"].invoke({"action": "reassign", "sale_id": sale["id"], "item_id": right}))
    assert out["ok"] is True and out["sale"]["item_id"] == right and out["sale"]["previous_item_id"] == wrong
    assert json.loads(t["inventory_get"].invoke({"item_id": right}))["item"]["status"] == "sold"
    assert json.loads(t["inventory_get"].invoke({"item_id": wrong}))["item"]["status"] != "sold"
    assert (
        "sale.reassigned",
        {"sale_id": sale["id"], "item_id": right, "previous_item_id": wrong},
    ) in registry.events


def test_inventory_sale_update_changes_only_the_fields_passed(registry):
    t = _tools(registry)
    iid, sale = _sold_item(t)
    t["inventory_sale"].invoke(
        {"action": "update", "sale_id": sale["id"], "notes": "order 123"}
    )  # notes set, so "unchanged" is checked against a non-default value
    before = json.loads(t["inventory_get"].invoke({"item_id": iid}))["item"]["sales"][0]
    out = json.loads(t["inventory_sale"].invoke({"action": "update", "sale_id": sale["id"], "fees": 7.10}))
    assert out["ok"] is True
    after = out["sale"]
    assert after["fees"] == 7.1 and after["net"] == round(40 + 6 - 7.10 - 5, 2)
    for k in ("notes", "shipping_charged", "shipping_cost", "sold_on", "price", "quantity", "item_id"):
        assert after[k] == before[k], k
    assert after["notes"] == "order 123"
    updated = [d for topic, d in registry.events if topic == "sale.updated"]
    assert updated[-1] == {"sale_id": sale["id"], "item_id": iid, "net": after["net"], "fields": ["fees"]}
    assert out["changed"] == ["fees", "net"]


def test_inventory_sale_update_with_nothing_new_is_not_reported_as_a_correction(registry):
    t = _tools(registry)
    iid, sale = _sold_item(t)
    out = json.loads(
        t["inventory_sale"].invoke({"action": "update", "sale_id": sale["id"], "fees": 5, "shipping_cost": 5})
    )
    assert out["ok"] is False and "nothing changed" in out["error"]
    assert out["sale"]["fees"] == 5.0 and out["sale"]["net"] == sale["net"]
    assert not [d for topic, d in registry.events if topic == "sale.updated"]
    # the next real change still lands and is reported with only what moved
    real = json.loads(
        t["inventory_sale"].invoke({"action": "update", "sale_id": sale["id"], "fees": 5, "shipping_cost": 6.5})
    )
    assert real["ok"] is True and real["changed"] == ["net", "shipping_cost"]
    updated = [d for topic, d in registry.events if topic == "sale.updated"]
    assert updated == [{"sale_id": sale["id"], "item_id": iid, "net": 34.5, "fields": ["shipping_cost"]}]


def _listed_item(t):
    iid = json.loads(t["inventory_upsert_item"].invoke({"name": "Team"}))["item"]["id"]
    listing = json.loads(
        t["inventory_listing"].invoke({"action": "add", "item_id": iid, "channel": "eBay", "price": 40})
    )["listing"]
    return iid, listing


def test_listing_end_saves_notes(registry):
    t = _tools(registry)
    iid, listing = _listed_item(t)
    out = json.loads(
        t["inventory_listing"].invoke({"action": "end", "listing_id": listing["id"], "notes": "test note"})
    )
    assert out["ok"] is True
    assert out["listing"]["notes"] == "test note" and out["listing"]["state"] == "ended"
    got = json.loads(t["inventory_get"].invoke({"item_id": iid}))["item"]
    assert got["listings"][0]["notes"] == "test note"
    assert ("item.changed", {"id": iid, "action": "listing_ended"}) in registry.events


def test_listing_reactivate_a_needs_end_listing(registry):
    t = _tools(registry)
    iid, listing = _listed_item(t)
    sale = json.loads(t["inventory_mark_sold"].invoke({"item_id": iid, "price": 30, "channel": "Facebook"}))
    assert sale["sale"]["needs_end"] == [listing["id"]]
    out = json.loads(
        t["inventory_listing"].invoke({"action": "reactivate", "listing_id": listing["id"], "notes": "wrong item sold"})
    )
    assert out["ok"] is True
    assert out["listing"]["id"] == listing["id"] and out["listing"]["state"] == "active"
    assert out["listing"]["notes"] == "wrong item sold"
    assert json.loads(t["inventory_listing"].invoke({"action": "to_end"}))["listings"] == []
    assert ("item.changed", {"id": iid, "action": "listing_reactivated"}) in registry.events


def test_listing_reactivate_without_notes_keeps_existing(registry):
    t = _tools(registry)
    iid, listing = _listed_item(t)
    t["inventory_listing"].invoke({"action": "end", "listing_id": listing["id"], "notes": "paused"})
    out = json.loads(t["inventory_listing"].invoke({"action": "reactivate", "listing_id": listing["id"]}))
    assert out["ok"] is True and out["listing"]["state"] == "active" and out["listing"]["notes"] == "paused"
    assert json.loads(t["inventory_get"].invoke({"item_id": iid}))["item"]["status"] == "listed"


def test_listing_reactivate_refuses_an_active_listing(registry):
    t = _tools(registry)
    _, listing = _listed_item(t)
    before = len(registry.events)
    out = json.loads(t["inventory_listing"].invoke({"action": "reactivate", "listing_id": listing["id"]}))
    assert out["ok"] is False and "active" in out["error"]
    assert len(registry.events) == before


def test_listing_unknown_action_names_reactivate(registry):
    t = _tools(registry)
    out = json.loads(t["inventory_listing"].invoke({"action": "zap"}))
    assert out["ok"] is False and "reactivate" in out["error"]
