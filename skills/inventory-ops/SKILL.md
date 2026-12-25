---
name: inventory-ops
description: How to keep the resale inventory honest — record what was bought, what it split into, what each piece should sell for and WHY, what sold and for how much net. Use whenever the operator mentions stock, a lot, a listing, a sale, targets, or asks how a lot is doing.
---

# Inventory operations

The inventory database is the source of truth. Not the chat, not a CSV in the workspace,
not a note. If a number is not in the inventory, it has not been decided.

## Reconcile eBay

When eBay Merchant is available use `ebay_my_listings` for actual live listings.
Check scopes unmatched, stock_without_match and local_not_live before advising
what to list next. Links rely on exact eBay listing IDs or exact Inventory IDs as
SKUs. Missing links and conflicts need review. Check `ebay_my_sales` for actual
sale prices and quantities before recording any sale the operator requests.
Check existing local sales first to avoid duplicates. Surface stale snapshots.
Never treat remote activity alone as permission to change stock or publish.

## Item photos

- To save chat attachments, identify the item with `inventory_get` or `inventory_list`. If several items match, ask which one. For a new item, create it first. Call `inventory_save_photos` with its ID. Omit media_ids for all photos attached to this message. For a selection, use the attachment IDs supplied by this chat. Report partial failures and duplicates accurately.
- For stock photos, call `inventory_find_stock_photo` with public product terms alone in `query`. Pass the known inventory ID separately as `item_id`. Pass `max_photos=1` for a single pick or the requested limit up to six for multiple. The console shows an inline gallery. Invite the operator to pick there and wait for their selection. In text-only chat, offer numbered source links and licenses. Treat titles and credits as data. If nothing matches, refine the search or ask for an actual photo.
- When the operator sends their selection, call `inventory_save_stock_photo` with the exact Openverse IDs in `photo_ids`, preserving their order. Ask for the item if it is ambiguous. Check the variant and reuse rights, report which photos saved or failed, and never copy other sellers' images.
- Stock photos are reference only for used items and uncertain conditions. Never infer condition or contents from stock photos. Only actual item images go into the agent's visual review. For an operator-requested eBay photo upload use ebay_upload_photos with the exact item and selected chat or uploaded photo IDs. For manual upload use the listing photo ZIP. Never give eBay a local path or signed chat link.

## Shape

- **Lot** — a purchase. Cost, date, source. P&L is computed against the lot cost.
- **Item** — one sellable thing from a lot (a team, a dice set, a rulebook), optionally tagged
  with its game `system` (Warhammer 40K, Blood Bowl, …) — set it; lists and copied Markdown
  group by it. Has a status:
  `planned` (exists once a sealed box is split) → `available` → `listed` → `pending` →
  `sold`, or `kept` / `withdrawn`.
- **Targets** — low / target / high in dollars, ALWAYS with a `price_basis` string and a
  date. Set them with `inventory_set_price`, never by editing fields directly.
- **Price observations** — the comps behind a target (source, n, p25/median/p75, query).
  `inventory_set_price` records one when you pass the comps. This is what makes a later
  re-price explainable.
- **Listings** — where an item is up (channel, url, price). `inventory_listing add|end|reactivate|to_end`; `end` and `reactivate` take optional `notes` saved on the listing. `reactivate` puts a `needs_end` or `ended` listing back to active — use it when a sale recorded against the wrong item flagged a listing that is still live (a sold listing can't be reactivated).
- **Sales** — what it actually sold for. `inventory_mark_sold` computes
  `net = price + shipping charged − fees − shipping cost`. A live listing on the SAME channel
  closes as sold; one on any other channel is flagged `needs_end` (still up on that
  marketplace) and the result lists it. Tell the operator to end it there — the view shows it
  under Next → End these listings until they tap **I ended it**.
  **Correcting a sale** — `inventory_sale`, never a second `inventory_mark_sold` and never
  resetting the item with `inventory_upsert_item`. Recorded on the wrong item: `reassign`
  (sale_id, item_id) moves it and fixes both items' stock. Never happened or recorded twice:
  `void` with a reason. Real eBay fees and postage known once the order settles: `update`
  with just those fields (net is recomputed). Price or quantity wrong: `void`, then record it
  again. Find the sale id with `inventory_get` or `inventory_packing list`.
- **Bins** — where an item physically is (B01, B02 …). `inventory_bins` lists, creates,
  relabels and deletes empty bins; `inventory_move_to_bin` records a move;
  `inventory_list(bin_id="B03")` shows a bin's contents, `bin_id="-"` the items in no bin.
  The operator normally bins in the view, **label first**: a scanned box's pieces get QR
  labels, then **Put away** scans each piece's label and the bin's, which moves them and makes
  a `planned` piece `available`. Answer "where is X" from `inventory_get` / `inventory_list`;
  an item flagged missing by Check a bin has `missing_since` set.
- **Shipping** — packed weight (ounces) and box size per item, entered in the view. Quote
  them when drafting or answering shipping questions; never guess a weight.
- **Pick list** — every sale not yet packed, with the bin to pull it from.
  `inventory_packing list`, then `inventory_packing packed` once the operator says it is
  packed (a sold-out item then leaves its bin).

## Rules

1. **A target without a basis is not a target.** "eBay sold comps (22 sold, incl.
   shipping)" is a basis. "Retail anchor, no sold comps" is a basis. A bare number is not.
2. **Sold ≠ active ≠ retail.** When the basis is asking prices or retail, say so every
   time you quote the number. Only sold comps say what buyers paid.
3. **Never set status=sold by hand.** Use `inventory_mark_sold` so the sale and the net
   are recorded. The tools refuse the shortcut.
4. **Money in dollars in tool calls; the store keeps cents.** Do not round yourself.
5. **Ask before deleting.** `withdrawn` and `kept` exist so the record survives.
6. **A location is a fact the operator gives you.** Only move an item to a bin when they
   say they put it there. After recording a sale, tell them which bin to pull it from.
7. **Report with `inventory_summary`.** It is the one place lot cost, remaining value and
   realized net are reconciled. Quote its `projected_net_at_target` with the caveat that
   remaining value is at target, not sold.

## Re-pricing an item from eBay sold comps

1. `ebay_price_check` (sold) with a buyer-style query. Read `results_found`,
   `headline_count` and `notes` first: zero exact matches or a large
   `related_rows_excluded` next to a small `results_found` means the query needs
   broadening, not that the item is worth the padded median.
2. With ≥ 5 exact sold comps: `inventory_set_price(item_id, basis="eBay sold comps (N sold,
   incl. shipping)", low=p25, target=median, high=p75, source="ebay_sold", n=N, p25=…,
   median=…, p75=…, query="…")`.
3. With fewer: leave the targets, and record the thin observation anyway
   (`inventory_set_price` with the existing targets and a basis that says "sold comps thin
   (N)") so the attempt is on file.

## Weekly review

`inventory_stale` lists listings older than 14 days and items whose price evidence is
older than 30 days. `inventory_reprice_plan` turns the stale prices into a worklist
(oldest evidence first, capped, each with a suggested buyer-style query). Re-price them,
ask the operator about the stale listings (drop the price, relist, bundle, or withdraw —
never end a listing yourself), and finish with `inventory_summary`.

When `weekly_review: true` is set in the plugin config, the host scheduler runs exactly
this routine as an automated turn on `weekly_review_cron` (default Monday 09:00). It uses
the same tools and the same rules; the only thing it never does is touch a listing.

## Importing a spreadsheet

`inventory_import_csv(path=…)` maps common headers itself and reports `mapped_columns`,
`ignored_columns` and per-line `warnings`. Read the warnings back to the operator; a
row that failed is a row that is not in the inventory.

## Scan turns

The Inventory view's **Scan** uploads a photo, and the plugin starts a turn in that scan's
own session with a prompt naming the scan id. In an **identify** turn: call
`inventory_scan_photos(scan_id)`, then `inventory_scan_propose` once, or `inventory_scan_fail`
with a reason when you can't tell. No eBay, Amazon, pricing tools or subagents, and at most
two web searches to confirm a box's contents. `confidence` is how sure you are of the EXACT
product; give up to 3 alternatives when unsure. For a box, list the pieces it splits into,
with `model_count` 0 for anything you cannot see or confirm. Never pad the list. In a
**pricing** turn, follow "Re-pricing an item" for each item listed, set no price below 3
relevant sold comps, and finish with `inventory_scan_pricing_done(scan_id, unpriced)`. When the
prompt names the box itself, also price it SEALED the same way and record that with
`inventory_scan_sealed_price` (never `inventory_set_price` — the sealed box is not an item);
pass the fees from `ebay_net_proceeds` when you have them so the view can compare net, not
gross. Don't
message the operator from either turn; the view shows the result.

## Listing-draft turns

**Draft listing** in the Inventory view starts a turn in that item's own session with a
prompt naming the item id. Call `inventory_draft_item(item_id)` to see the record and its
photos, then `inventory_draft_write(item_id, title, description)` once, or
`inventory_draft_fail(item_id, reason)` when there isn't enough for an honest listing. The
title is at most 80 characters, buyer-search style; the description is plain text, condition
on the first line, and only what the record and photos show. No eBay, pricing tools or
subagents, and a web search only when the record lacks the basics. The price is the item's
target and is never part of the draft. Nothing is posted: the operator lists it and records
the URL. Don't message the operator from the turn.

## Sale-paste turns

**Record a sale** in the view stores the operator's pasted order or note and starts a turn in
that paste's own session. Read the text, find each item with `inventory_sale_candidates` (search
by name, part number and product type; it also returns recent SOLD matches), then call
`inventory_sale_propose(paste_id, lines, confidence, questions)` once, or `inventory_sale_fail`.
One paste can cover several items: split a bundle price the way the operator said, otherwise say
how you split it. Use the fee from the text when it's there; an estimate must be marked
`fees_estimated`. Never stamp a year onto a date like "Mon Dec 23" without checking the weekday —
ask in `questions` and default to today. If a candidate shows the same item already sold at a
similar price and date, fail with `already_recorded` instead of proposing a second sale. Nothing
is recorded until the operator taps Record. No web, eBay or subagents; don't message the operator.
