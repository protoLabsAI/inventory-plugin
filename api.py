"""The gated data API under ``/api/plugins/inventory`` — what the console view (and any
operator script with the bearer) drives. Same store, same audit trail, actor "console"."""

from __future__ import annotations

import contextlib
import logging

from fastapi import Request  # module level: FastAPI resolves the (postponed) annotation from these globals

from .store import InventoryError, InventoryStore, as_flag, normalize_status

#: Target fields never travel through the generic item write — they need a basis (POST /price).
_PRICE_ONLY = ("target", "target_low", "target_high", "price_basis", "price_updated_on")

log = logging.getLogger("protoagent.plugins.inventory")

ACTOR = "console"


def _bin_order(bin_id: str) -> tuple:
    """B2 before B10: numbered bins in number order, anything else after, alphabetically."""
    import re

    m = re.match(r"^B(\d+)$", bin_id)
    return (0, int(m.group(1)), "") if m else (1, 0, bin_id)


def build_data_router(store: InventoryStore, cfg: dict, *, emit=lambda topic, data: None):
    from fastapi import APIRouter, HTTPException, Query
    from fastapi.responses import PlainTextResponse

    r = APIRouter()

    def _raise(exc: InventoryError):
        raise HTTPException(status_code=400, detail=str(exc))

    def _ebay_snapshot(refresh):
        try:
            from graph import sdk

            read = sdk.service("ebay.seller_snapshot")
            if read:
                return read(refresh=refresh)
        except (ImportError, AttributeError):
            pass
        return {"ok": False, "error": "Enable eBay Merchant 0.7 or newer to view your seller account."}

    @r.get("/ebay")
    def _ebay():
        return _ebay_snapshot(False)

    @r.post("/ebay/refresh")
    def _refresh_ebay():
        return _ebay_snapshot(True)

    @r.get("/summary")
    async def _summary(lot_id: str = "") -> dict:
        try:
            return store.summary(lot_id)
        except InventoryError as exc:
            _raise(exc)

    @r.get("/lots")
    async def _lots() -> dict:
        return {"lots": store.list_lots()}

    @r.get("/systems")
    async def _systems() -> dict:
        return {"systems": store.systems()}

    @r.get("/conditions")
    async def _conditions() -> dict:
        return {"conditions": store.conditions()}

    @r.put("/lots/{lot_id}")
    async def _put_lot(lot_id: str, body: dict) -> dict:
        try:
            lot = store.upsert_lot({**body, "id": lot_id}, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("lot.changed", {"id": lot_id})
        return {"lot": lot}

    @r.delete("/lots/{lot_id}")
    async def _delete_lot(lot_id: str, cascade: bool = False) -> dict:
        try:
            n = store.delete_lot(lot_id, actor=ACTOR, cascade=cascade)
        except InventoryError as exc:
            _raise(exc)
        if not n:
            raise HTTPException(status_code=404, detail=f"no lot {lot_id!r}")
        emit("lot.changed", {"id": lot_id, "action": "delete"})
        return {"ok": True}

    @r.get("/items")
    async def _items(
        lot_id: str = "",
        status: str = "",
        category: str = "",
        system: str = "",
        q: str = "",
        bin_id: str = "",
        limit: int = Query(500, ge=1, le=5000),
        offset: int = Query(0, ge=0),
    ) -> dict:
        try:
            items = store.list_items(
                lot_id=lot_id,
                status=status,
                category=category,
                system=system,
                query=q,
                bin_id=bin_id,
                limit=limit,
                offset=offset,
            )
        except InventoryError as exc:
            _raise(exc)
        return {"items": items, "count": len(items)}

    def _guard_item_body(body: dict) -> dict:
        if any(k in body for k in _PRICE_ONLY):
            raise HTTPException(status_code=400, detail="targets need a basis — set them via POST /items/{id}/price")
        status = body.get("status")
        if status:
            try:
                is_sold = normalize_status(status)[0] == "sold"
            except InventoryError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if is_sold:
                raise HTTPException(status_code=400, detail="record a sale via POST /items/{id}/sold")
        return body

    @r.post("/items")
    async def _create_item(body: dict) -> dict:
        body = _guard_item_body(body)
        try:
            item = store.upsert_item(
                {k: v for k, v in body.items() if k != "id"} | ({"id": body["id"]} if body.get("id") else {}),
                actor=ACTOR,
            )
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item["id"], "action": "create"})
        return {"item": item}

    @r.get("/items/{item_id}")
    async def _get_item(item_id: str) -> dict:
        item = store.get_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"no item {item_id!r}")
        return {"item": item}

    @r.put("/items/{item_id}")
    async def _put_item(item_id: str, body: dict) -> dict:
        current = store.get_item(item_id)
        if current is None:
            raise HTTPException(status_code=404, detail=f"no item {item_id!r} (POST /items creates one)")
        if current["status"] == "sold" and body.get("status"):
            with contextlib.suppress(InventoryError):
                if normalize_status(body["status"])[0] == "sold":
                    body = {
                        k: v for k, v in body.items() if k != "status"
                    }  # unchanged "sold" is a no-op, not a refusal
        body = _guard_item_body(body)
        try:
            item = store.upsert_item({**body, "id": item_id}, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "update"})
        return {"item": item}

    @r.delete("/items/{item_id}")
    async def _delete_item(item_id: str) -> dict:
        if not store.delete_item(item_id, actor=ACTOR):
            raise HTTPException(status_code=404, detail=f"no item {item_id!r}")
        emit("item.changed", {"id": item_id, "action": "delete"})
        return {"ok": True}

    @r.post("/items/{item_id}/price")
    async def _price(item_id: str, body: dict) -> dict:
        obs = body.get("observation") or None
        if obs is not None and not isinstance(obs, dict):
            raise HTTPException(status_code=400, detail="observation must be an object")
        try:
            item = store.set_price(
                item_id,
                low=body.get("low"),
                target=body.get("target"),
                high=body.get("high"),
                basis=str(body.get("basis") or ""),
                observed_on=str(body.get("observed_on") or ""),
                actor=ACTOR,
                observation=obs,
            )
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "price"})
        return {"item": item}

    @r.post("/items/{item_id}/sold")
    async def _sold(item_id: str, body: dict) -> dict:
        try:
            sale = store.mark_sold(
                item_id,
                price=body.get("price"),
                channel=str(body.get("channel") or ""),
                sold_on=str(body.get("sold_on") or ""),
                fees=body.get("fees") or 0,
                shipping_charged=body.get("shipping_charged") or 0,
                shipping_cost=body.get("shipping_cost") or 0,
                quantity=body.get("quantity") or 1,
                notes=str(body.get("notes") or ""),
                actor=ACTOR,
                force=bool(body.get("force")),
            )
        except InventoryError as exc:
            _raise(exc)
        emit(
            "sale.recorded", {"item_id": item_id, "sale_id": sale["id"], "net": sale["net"], "channel": sale["channel"]}
        )
        return {"sale": sale}

    @r.post("/items/{item_id}/listings")
    async def _add_listing(item_id: str, body: dict) -> dict:
        try:
            listing = store.add_listing(
                item_id,
                channel=str(body.get("channel") or ""),
                url=str(body.get("url") or ""),
                price=body.get("price"),
                listed_on=str(body.get("listed_on") or ""),
                notes=str(body.get("notes") or ""),
                actor=ACTOR,
            )
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "listed"})
        return {"listing": listing}

    @r.post("/listings/{listing_id}/end")
    async def _end_listing(listing_id: int, body: dict | None = None) -> dict:
        body = body or {}
        try:
            listing = store.end_listing(
                listing_id,
                state=str(body.get("state") or "ended"),
                ended_on=str(body.get("ended_on") or ""),
                actor=ACTOR,
            )
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": listing["item_id"], "action": "listing_ended"})
        return {"listing": listing}

    @r.get("/listings/to-end")
    async def _listings_to_end() -> dict:
        """The double-sell guard: listings still up on a marketplace for items that sold elsewhere."""
        return {"listings": store.listings_to_end()}

    @r.get("/sales")
    async def _sales(lot_id: str = "", limit: int = Query(500, ge=1, le=5000)) -> dict:
        return {"sales": store.list_sales(lot_id=lot_id, limit=limit)}

    # ── bins + the pick list ──────────────────────────────────────────────────
    @r.get("/bins")
    async def _bins() -> dict:
        return store.list_bins()

    @r.post("/bins")
    async def _create_bins(body: dict | None = None) -> dict:
        body = body or {}
        try:
            bins = store.create_bins(
                count=body.get("count") or 1,
                bin_id=str(body.get("id") or ""),
                label=str(body.get("label") or ""),
                note=str(body.get("note") or ""),
                actor=ACTOR,
            )
        except InventoryError as exc:
            _raise(exc)
        emit("bin.changed", {"ids": [b["id"] for b in bins], "action": "create"})
        return {"bins": bins}

    @r.put("/bins/{bin_id}")
    async def _put_bin(bin_id: str, body: dict) -> dict:
        try:
            b = store.update_bin(bin_id, label=body.get("label"), note=body.get("note"), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("bin.changed", {"ids": [b["id"]], "action": "update"})
        return {"bin": b}

    @r.delete("/bins/{bin_id}")
    async def _delete_bin(bin_id: str) -> dict:
        try:
            n = store.delete_bin(bin_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        if not n:
            raise HTTPException(status_code=404, detail=f"no bin {bin_id!r}")
        emit("bin.changed", {"ids": [bin_id.upper()], "action": "delete"})
        return {"ok": True}

    @r.post("/bins/move")
    async def _move(body: dict) -> dict:
        ids = body.get("item_ids")
        if not isinstance(ids, list):
            raise HTTPException(status_code=400, detail="item_ids must be a list of item ids")
        try:
            out = store.move_items(
                ids, str(body.get("bin_id") or ""), actor=ACTOR, put_away=as_flag(body.get("put_away"))
            )
        except InventoryError as exc:
            _raise(exc)
        for i in dict.fromkeys(out["moved"] + out["now_available"]):
            emit("item.changed", {"id": i, "action": "move", "bin_id": out["bin_id"]})
        return out

    # ── bin labels: the address a QR opens, and the printable sheet ──────────────
    @r.get("/labels/base")
    async def _label_base() -> dict:
        from .labels import DEFAULT_STOCK, LABEL_PATH, label_base, stocks_for

        return {
            **label_base(cfg),
            "path": LABEL_PATH,
            "stocks": {"bins": stocks_for("bins"), "items": stocks_for("items")},
            "default_stock": DEFAULT_STOCK,
        }

    @r.post("/labels/sheet")
    async def _label_sheet(body: dict | None = None) -> dict:
        """Build a printable page of labels: ``ids``, or ``unprinted``, or ``from``/``to``, or
        ``all`` for BINS; or ``items`` (a list of item ids, with an optional ``start_at`` 1–30)
        for item stickers on Avery 5160. Records them as printed (``mark``, default true) in the
        same call. ``link`` is a short-lived public address for the same sheet (see sheetlinks.py):
        the view opens it so the sheet lands in a real browser, the desktop app's included."""
        from .labels import (
            BIN_STOCKS,
            DEFAULT_STOCK,
            ITEM_STOCKS,
            STOCK_NAMES,
            bins_on_stock,
            items_on_stock,
            label_base,
            per_sheet,
        )
        from .sheetlinks import SHEETS, sheet_link

        body = body or {}
        info = label_base(cfg)
        if not info["base"]:
            raise HTTPException(status_code=409, detail=info["problem"])
        kind = "items" if "items" in body else "bins"
        stock = str(body.get("stock") or DEFAULT_STOCK[kind])
        if stock not in (ITEM_STOCKS if kind == "items" else BIN_STOCKS):
            raise HTTPException(
                status_code=400,
                detail=f"label stock {stock!r} isn't one for {kind}; one of "
                + ", ".join(ITEM_STOCKS if kind == "items" else BIN_STOCKS),
            )
        per = per_sheet(stock)
        try:
            raw_start = body.get("start_at")
            start_at = 1 if raw_start in (None, "") else int(raw_start)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"start_at must be a label number from 1 to {per}") from exc
        if not 1 <= start_at <= per:
            raise HTTPException(status_code=400, detail=f"start_at must be a label number from 1 to {per}")
        if "items" in body:
            want = body.get("items")
            if not isinstance(want, list) or not want:
                raise HTTPException(status_code=400, detail="items must be a non-empty list of item ids")
            if len(want) > 300:
                raise HTTPException(status_code=400, detail="at most 300 item labels at a time")
            picked = []
            for raw in dict.fromkeys(str(i or "").strip() for i in want):
                it = store.get_item(raw) if raw else None
                if it is None:
                    raise HTTPException(status_code=400, detail=f"no item {raw!r}")
                picked.append(it)
            ids = [it["id"] for it in picked]
            if body.get("mark", True):
                try:
                    store.mark_item_labels_printed(ids, actor=ACTOR)
                except InventoryError as exc:
                    _raise(exc)
                for i in ids:
                    emit("item.changed", {"id": i, "action": "labels"})
            html = items_on_stock(picked, info["base"], stock, start_at=start_at)
            return {
                "kind": "items",
                "stock": stock,
                "stock_name": STOCK_NAMES[stock],
                "ids": ids,
                "base": info["base"],
                "phone_reachable": info["phone_reachable"],
                "html": html,
                "link": sheet_link(SHEETS.put(html)),
            }
        bins = sorted(store.list_bins()["bins"], key=lambda b: _bin_order(b["id"]))
        by_id = {b["id"]: b for b in bins}
        if isinstance(body.get("ids"), list):
            want = [str(i or "").strip().upper() for i in body["ids"]]
            unknown = [i for i in want if i not in by_id]
            if unknown:
                raise HTTPException(status_code=400, detail=f"no bin {unknown[0]!r}")
            picked = [by_id[i] for i in dict.fromkeys(want)]
        elif body.get("unprinted"):
            picked = [b for b in bins if not b.get("labels_printed_on")]
        elif body.get("from") or body.get("to"):
            ids = [b["id"] for b in bins]
            lo = str(body.get("from") or (ids[0] if ids else "")).strip().upper()
            hi = str(body.get("to") or (ids[-1] if ids else "")).strip().upper()
            if lo not in by_id or hi not in by_id:
                raise HTTPException(status_code=400, detail="pick a range between two bins that exist")
            i, j = sorted((ids.index(lo), ids.index(hi)))
            picked = bins[i : j + 1]
        elif body.get("all"):
            picked = bins
        else:
            raise HTTPException(status_code=400, detail="say which bins: ids, unprinted, from/to, or all")
        if not picked:
            raise HTTPException(status_code=400, detail="no bins match, so there is nothing to print")
        ids = [b["id"] for b in picked]
        if body.get("mark", True):
            try:
                store.mark_labels_printed(ids, actor=ACTOR)
            except InventoryError as exc:
                _raise(exc)
            emit("bin.changed", {"ids": ids, "action": "labels"})
        html = bins_on_stock(picked, info["base"], stock, start_at=start_at)
        return {
            "ids": ids,
            "stock": stock,
            "stock_name": STOCK_NAMES[stock],
            "base": info["base"],
            "phone_reachable": info["phone_reachable"],
            "html": html,
            "link": sheet_link(SHEETS.put(html)),
        }

    @r.post("/bins/{bin_id}/check")
    async def _check_bin(bin_id: str, body: dict | None = None) -> dict:
        body = body or {}
        lists = {k: body.get(k) or [] for k in ("found", "move_here", "mark_missing")}
        if not all(isinstance(v, list) for v in lists.values()):
            raise HTTPException(status_code=400, detail="found, move_here and mark_missing must be lists of item ids")
        try:
            out = store.check_bin(
                bin_id, lists["found"], move_here=lists["move_here"], mark_missing=lists["mark_missing"], actor=ACTOR
            )
        except InventoryError as exc:
            _raise(exc)
        for i in dict.fromkeys(out["moved"] + out["missing"] + out["found_again"]):
            emit("item.changed", {"id": i, "action": "check", "bin_id": out["bin_id"]})
        emit("bin.changed", {"ids": [out["bin_id"]], "action": "check"})
        return out

    @r.post("/items/{item_id}/found")
    async def _found(item_id: str) -> dict:
        try:
            item = store.clear_missing(item_id, actor=ACTOR)
        except InventoryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        emit("item.changed", {"id": item_id, "action": "found"})
        return {"item": item}

    @r.get("/to-pack")
    async def _to_pack() -> dict:
        return {"sales": store.to_pack()}

    @r.post("/sales/{sale_id}/packed")
    async def _packed(sale_id: int) -> dict:
        try:
            sale = store.mark_packed(sale_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("sale.packed", {"sale_id": sale["id"], "item_id": sale["item_id"]})
        return {"sale": sale}

    # ── scans: photo intake (spec §3) ─────────────────────────────────────────
    # The page uploads the File itself as the body (kit.apiFetch passes a Blob through), its
    # type in Content-Type. Identification and pricing are agent turns this plugin starts
    # (scans.py); the page polls GET /scans/{id} while one is pending.
    from .automations import aging_tiers, stale_price_days
    from .scans import confidence_threshold, scan_timeout, start_identify, start_pricing

    tmo = scan_timeout(cfg)

    def _scan_changed(scan: dict, action: str) -> None:
        emit("scan.changed", {"id": scan["id"], "state": scan["state"], "action": action})

    @r.get("/scans")
    async def _scans(open: bool = True, limit: int = Query(50, ge=1, le=500)) -> dict:  # noqa: A002 — the query name
        return {
            "scans": store.list_scans(open_only=open, limit=limit, timeout_minutes=tmo),
            "threshold": confidence_threshold(cfg),
            "timeout_minutes": tmo,
        }

    @r.post("/scans")
    async def _new_scan(body: dict | None = None) -> dict:
        body = body or {}
        try:
            scan = store.create_scan(
                str(body.get("kind") or ""),
                paid=body.get("paid"),
                source=str(body.get("source") or ""),
                name=str(body.get("name") or ""),
                lot_id=str(body.get("lot_id") or ""),
                parent_id=str(body.get("parent_id") or ""),
                actor=ACTOR,
                timeout_minutes=tmo,
            )
        except InventoryError as exc:
            _raise(exc)
        _scan_changed(scan, "create")
        return {"scan": scan}

    def _get_scan(scan_id: str) -> dict:
        try:
            return store.get_scan(scan_id, timeout_minutes=tmo)
        except InventoryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @r.get("/scans/{scan_id}")
    async def _scan(scan_id: str) -> dict:
        return {"scan": _get_scan(scan_id)}

    async def _read_photo(request: Request) -> bytes:
        from .photos import MAX_BYTES

        too_big = f"photos are capped at {MAX_BYTES // (1024 * 1024)} MB"
        declared = request.headers.get("content-length") or ""
        if declared.isdigit() and int(declared) > MAX_BYTES:
            raise HTTPException(status_code=413, detail=too_big)
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > MAX_BYTES:
                raise HTTPException(status_code=413, detail=too_big)
        return bytes(buf)

    @r.post("/items/{item_id}/photos")
    async def _upload_photo(item_id: str, request: Request):
        from fastapi.concurrency import run_in_threadpool

        if not store.get_item(item_id):
            raise HTTPException(status_code=404, detail="Unknown item")
        data = await _read_photo(request)
        try:
            photo = await run_in_threadpool(store.add_item_photo, item_id, data, source="upload", actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        if not photo.get("duplicate"):
            emit("item.changed", {"id": item_id, "action": "photo_added"})
        return {"photo": photo}

    @r.get("/items/{item_id}/photos/{photo_id}")
    def _item_photo(item_id: str, photo_id: str):
        from fastapi.responses import FileResponse

        found = store.item_photo_file(item_id, photo_id)
        if not found:
            raise HTTPException(status_code=404, detail="Photo not found")
        return FileResponse(
            found[0],
            media_type=found[1],
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @r.delete("/items/{item_id}/photos/{photo_id}")
    def _remove_photo(item_id: str, photo_id: str):
        try:
            store.remove_item_photo(item_id, photo_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "photo_removed"})
        return {"ok": True}

    @r.post("/scans/{scan_id}/photos")
    async def _scan_photo(scan_id: str, request: Request) -> dict:
        from fastapi.concurrency import run_in_threadpool

        _get_scan(scan_id)
        buf = await _read_photo(request)
        try:  # sniff + sanitize (+ a HEIC conversion) off the event loop
            scan = await run_in_threadpool(store.add_scan_photo, scan_id, bytes(buf), actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        scan = start_identify(store, scan, timeout_minutes=tmo)
        _scan_changed(scan, "photo")
        return {"scan": scan}

    @r.get("/scans/{scan_id}/photos/{photo_id}")
    async def _scan_photo_bytes(scan_id: str, photo_id: str):
        from fastapi.responses import FileResponse

        found = store.scan_photo_file(scan_id, photo_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"no photo {photo_id!r} on scan {scan_id!r}")
        path, ctype = found
        return FileResponse(path, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})

    @r.post("/scans/{scan_id}/retry")
    async def _scan_retry(scan_id: str) -> dict:
        try:
            scan = store.retry_scan(scan_id, actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        scan = start_identify(store, scan, timeout_minutes=tmo)
        _scan_changed(scan, "retry")
        return {"scan": scan}

    @r.post("/scans/{scan_id}/confirm")
    async def _scan_confirm(scan_id: str, body: dict) -> dict:
        try:
            scan = store.confirm_scan(scan_id, body, actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        for i in scan["item_ids"]:
            emit("item.changed", {"id": i, "action": "create"})
        _scan_changed(scan, "confirm")
        return {"scan": scan}

    @r.post("/scans/{scan_id}/price")
    async def _scan_price(scan_id: str) -> dict:
        try:
            scan, items = store.request_pricing(scan_id, actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        start_pricing(store, scan, items, timeout_minutes=tmo)
        scan = store.get_scan(scan_id, timeout_minutes=tmo)
        _scan_changed(scan, "price")
        return {"scan": scan}

    @r.post("/scans/{scan_id}/sell-sealed")
    async def _scan_sell_sealed(scan_id: str) -> dict:
        try:
            scan = store.sell_sealed(scan_id, actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        for i in scan["item_ids"]:
            emit("item.changed", {"id": i, "action": "sold_sealed"})
        _scan_changed(scan, "sell_sealed")
        return {"scan": scan}

    @r.get("/lots/{lot_id}/split-check")
    async def _lot_split_check(lot_id: str) -> dict:
        return {"check": store.split_check(lot_id, timeout_minutes=tmo)}

    @r.post("/scans/{scan_id}/finish")
    async def _scan_finish(scan_id: str, body: dict | None = None) -> dict:
        try:
            scan = store.finish_scan(scan_id, (body or {}).get("placements") or {}, actor=ACTOR, timeout_minutes=tmo)
        except InventoryError as exc:
            _raise(exc)
        for i in scan["item_ids"]:
            emit("item.changed", {"id": i, "action": "binned"})
        _scan_changed(scan, "finish")
        return {"scan": scan}

    @r.delete("/scans/{scan_id}")
    async def _scan_discard(scan_id: str) -> dict:
        try:
            n = store.discard_scan(scan_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        if not n:
            raise HTTPException(status_code=404, detail=f"no scan {scan_id!r}")
        emit("scan.changed", {"id": scan_id.upper(), "state": "deleted", "action": "delete"})
        return {"ok": True}

    # ── listing drafts (drafts.py starts the agent turn; nothing is ever posted) ────
    from .drafts import BULK_SPACING_S, MAX_BULK, start_draft

    def _draft_changed(d: dict, action: str) -> None:
        emit("draft.changed", {"item_id": d["item_id"], "state": d["state"], "action": action})

    @r.get("/drafts")
    async def _drafts() -> dict:
        return {"drafts": store.list_drafts(), "max_bulk": MAX_BULK}

    @r.get("/items/{item_id}/draft")
    async def _draft(item_id: str) -> dict:
        try:
            return {"draft": store.get_draft(item_id)}
        except InventoryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @r.post("/items/{item_id}/draft")
    async def _draft_request(item_id: str) -> dict:
        try:
            store.request_draft(item_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        d = start_draft(store, item_id)
        _draft_changed(d, "request")
        return {"draft": d}

    @r.post("/drafts/bulk")
    async def _draft_bulk(body: dict) -> dict:
        """Draft several items, one turn after another. Capped: a click never starts more than
        ``MAX_BULK`` agent turns."""
        ids = [str(i) for i in (body or {}).get("item_ids") or [] if str(i).strip()]
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise HTTPException(status_code=400, detail="pick at least one item")
        if len(ids) > MAX_BULK:
            raise HTTPException(status_code=400, detail=f"draft at most {MAX_BULK} at a time")
        started, refused = [], []
        for item_id in ids:
            try:
                store.request_draft(item_id, actor=ACTOR)
            except InventoryError as exc:
                refused.append({"item_id": item_id, "reason": str(exc)})
                continue
            d = start_draft(store, item_id, delay_seconds=BULK_SPACING_S * len(started))
            _draft_changed(d, "request")
            (started if d["state"] == "drafting" else refused).append(
                {"item_id": item_id} if d["state"] == "drafting" else {"item_id": item_id, "reason": d["reason"]}
            )
        return {"started": started, "refused": refused}

    @r.post("/items/{item_id}/draft/copied")
    async def _draft_copied(item_id: str, body: dict) -> dict:
        try:
            d = store.draft_copied(item_id, str((body or {}).get("what") or ""), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        _draft_changed(d, "copy")
        return {"draft": d}

    @r.post("/items/{item_id}/draft/sku-updated")
    async def _draft_sku_updated(item_id: str) -> dict:
        try:
            d = store.draft_sku_updated(item_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        _draft_changed(d, "sku")
        return {"draft": d}

    @r.post("/items/{item_id}/draft/live")
    async def _draft_live(item_id: str, body: dict) -> dict:
        try:
            d = store.draft_live(item_id, str((body or {}).get("url") or ""), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        _draft_changed(d, "live")
        emit("item.changed", {"id": item_id, "action": "listed"})
        return {"draft": d}

    # ── pasted sales (sales.py starts the agent turn; the operator records) ─────────
    from .sales import start_parse

    def _paste_changed(p: dict, action: str) -> None:
        emit("paste.changed", {"id": p["id"], "state": p["state"], "action": action})

    @r.get("/sale-pastes")
    async def _pastes() -> dict:
        return {"pastes": store.list_pastes()}

    @r.post("/sale-pastes")
    async def _paste_new(body: dict) -> dict:
        body = body or {}
        try:
            p = store.create_paste(str(body.get("text") or ""), item_hint=str(body.get("item_id") or ""), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        p = start_parse(store, p)
        _paste_changed(p, "create")
        return {"paste": p}

    @r.get("/sale-pastes/{paste_id}")
    async def _paste(paste_id: str) -> dict:
        try:
            return {"paste": store.get_paste(paste_id)}
        except InventoryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @r.post("/sale-pastes/{paste_id}/retry")
    async def _paste_retry(paste_id: str) -> dict:
        try:
            p = store.retry_paste(paste_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        p = start_parse(store, p)
        _paste_changed(p, "retry")
        return {"paste": p}

    @r.post("/sale-pastes/{paste_id}/record")
    async def _paste_record(paste_id: str, body: dict | None = None) -> dict:
        body = body or {}
        try:
            p = store.record_paste(paste_id, body.get("lines"), force=bool(body.get("force")), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        for sale in p.get("sales", []):
            emit(
                "sale.recorded",
                {"item_id": sale["item_id"], "sale_id": sale["id"], "net": sale["net"], "channel": sale["channel"]},
            )
        _paste_changed(p, "record")
        return {"paste": p}

    @r.delete("/sale-pastes/{paste_id}")
    async def _paste_discard(paste_id: str) -> dict:
        try:
            p = store.discard_paste(paste_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        _paste_changed(p, "discard")
        return {"paste": p}

    @r.get("/items/{item_id}/photos.zip")
    def _draft_photos_zip(item_id: str):
        """The item's photos in listing order, for uploading to eBay (cover first)."""
        import re
        import tempfile
        import zipfile

        from fastapi.responses import StreamingResponse

        if store.get_item(item_id) is None:
            raise HTTPException(status_code=404, detail=f"no item {item_id!r}")
        files = store.draft_photo_files(item_id)
        if not files:
            raise HTTPException(status_code=404, detail="this item has no photos yet")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", item_id)

        def chunks():
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as buf:
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
                    for n, (path, _mime) in enumerate(files, start=1):
                        zf.write(path, arcname=f"{n:02d}-{safe_id}{path.suffix}")
                buf.seek(0)
                while chunk := buf.read(256 * 1024):
                    yield chunk

        return StreamingResponse(
            chunks(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_id}-photos.zip"',
                "Cache-Control": "private, no-store",
            },
        )

    # ── shipping: packaging presets and each item's packed weight + box (0.15.0) ────────
    @r.get("/packaging")
    async def _packaging() -> dict:
        return {"packaging": store.list_packaging()}

    @r.post("/packaging")
    async def _new_packaging(body: dict | None = None) -> dict:
        try:
            pk = store.upsert_packaging({k: v for k, v in (body or {}).items() if k != "id"}, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("packaging.changed", {"id": pk["id"], "action": "create"})
        return {"packaging": pk}

    @r.put("/packaging/{packaging_id}")
    async def _put_packaging(packaging_id: str, body: dict | None = None) -> dict:
        try:
            pk = store.upsert_packaging({**(body or {}), "id": packaging_id}, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("packaging.changed", {"id": pk["id"], "action": "update"})
        return {"packaging": pk}

    @r.delete("/packaging/{packaging_id}")
    async def _delete_packaging(packaging_id: str) -> dict:
        try:
            n = store.delete_packaging(packaging_id, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        if not n:
            raise HTTPException(status_code=404, detail=f"no packaging {packaging_id!r}")
        emit("packaging.changed", {"id": packaging_id, "action": "delete"})
        return {"ok": True}

    @r.put("/items/{item_id}/shipping")
    async def _put_shipping(item_id: str, body: dict | None = None) -> dict:
        if store.get_item(item_id) is None:
            raise HTTPException(status_code=404, detail=f"no item {item_id!r}")
        try:
            item = store.set_shipping(item_id, body or {}, actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "shipping"})
        return {"item": item}

    @r.get("/stale")
    async def _stale(listed_days: int = 14, price_days: int | None = None) -> dict:
        return store.stale(listed_days=listed_days, price_days=price_days or stale_price_days(cfg))

    @r.get("/view-config")
    async def _view_config() -> dict:
        """The operator settings the page needs to render the same way the agent reasons."""
        return {"stale_price_days": stale_price_days(cfg), "aging_days": list(aging_tiers(cfg))}

    @r.get("/aging")
    async def _aging() -> dict:
        return store.aging(aging_tiers(cfg))

    @r.post("/items/{item_id}/snooze")
    async def _snooze(item_id: str, body: dict | None = None) -> dict:
        try:
            out = store.snooze_aging(item_id, days=(body or {}).get("days", 14), actor=ACTOR)
        except InventoryError as exc:
            _raise(exc)
        emit("item.changed", {"id": item_id, "action": "snoozed"})
        return out

    @r.get("/audit")
    async def _audit(limit: int = Query(100, ge=1, le=2000), entity_id: str = "") -> dict:
        return {"audit": store.audit_log(limit=limit, entity_id=entity_id)}

    @r.post("/import")
    async def _import(body: dict) -> dict:
        from .csvio import import_csv

        text = str(body.get("csv") or "")
        if not text.strip():
            raise HTTPException(status_code=400, detail="body.csv is empty")
        try:
            out = import_csv(
                store,
                text,
                kind=str(body.get("kind") or "auto"),
                actor=ACTOR,
                default_lot=str(body.get("default_lot") or ""),
            )
        except (InventoryError, ValueError) as exc:
            _raise(exc)
        if not out.get("ok"):
            raise HTTPException(status_code=400, detail=str(out.get("error") or "import failed"))
        emit("imported", {"kind": out.get("kind"), "created": out.get("created"), "updated": out.get("updated")})
        return out

    @r.get("/export", response_class=PlainTextResponse)
    async def _export(kind: str = "items", lot_id: str = "", status: str = "") -> str:
        from .csvio import export_csv

        try:
            return export_csv(store, kind=kind, lot_id=lot_id, status=status)
        except InventoryError as exc:
            _raise(exc)

    return r
