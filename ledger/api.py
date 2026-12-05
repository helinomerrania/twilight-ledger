"""What the screens read.

One request per screen, not one per card. `state` assembles the whole picture
— the books are small, so it costs a few milliseconds — and that removes every
chance of two cards on one screen disagreeing because they loaded at different
moments.

Nothing here does arithmetic of its own: every figure comes from queries.py.
What the screens can *do* lives in actions.py and setup.py; importing them is
what registers their actions.
"""
import json
import re

from . import (accruals, actions, backup, buckets, cash, checks as _checks, clock, db,
               expected, lang, money, ratios, stock, post, queries, setup, update)
from .dates import NIGHT_ENDS, month_of, prev_month, today, tonight, ymd
from .pos import actions as pos
from .registry import ACTIONS, ApiError, run            # noqa: F401  (re-exported)
from .words import t

assert actions and setup and pos and cash                # imported to register


def bootstrap(con):
    """Make an empty database usable: the accounts every set of books needs,
    one cash pot, and the stock categories. Does nothing to books that already
    have them."""
    with db.tx(con):
        post.ensure_system_accounts(con)
        if not db.one(con, "SELECT 1 FROM account WHERE kind = 'cash'"):
            post.ensure_account(con, "cash:box", t("setup.first_pot"), "cash", 1)
        if not db.one(con, "SELECT 1 FROM stock_category"):
            for i, letter in enumerate("ABCDEF"):
                con.execute("INSERT INTO stock_category(letter, name, sort) "
                            "VALUES (?,?,?)", (letter, t(f"setup.category.{letter.lower()}"), i))
        if not db.setting(con, "business"):
            db.set_setting(con, "business", {"name": t("setup.first_business"), "note": 250})
    load_settings(con)


def load_settings(con):
    """Settings that change how figures are worked out, loaded once on the
    way up and again whenever Setup changes them."""
    b = db.setting(con, "business", {}) or {}
    money.set_note(b.get("note") or money.DEFAULT_NOTE)


# ------------------------------------------------------------------- reading

def asked_month(value):
    """A month a screen asked to see, as 'YYYY-MM', or None for this one."""
    if value in (None, ""):
        return None
    if not re.fullmatch(r"2\d{3}-(0[1-9]|1[0-2])", str(value)):
        raise ApiError(t("month.not_a_month"))
    return str(value)


def asked_day(value):
    """A day a screen asked to see, or None. A real date, in a year the books
    could hold: a year typed as 0001 used to stop the screen with an error
    about the calendar."""
    if value in (None, ""):
        return None
    try:
        d = ymd(value)
    except ValueError:
        raise ApiError(t("date.not_a_date", value)) from None
    if not "2000-01-01" <= d <= "2999-12-31":
        raise ApiError(t("date.unbelievable", t("date.the_date"), d))
    return d


def state(con, *, month=None, on=None, count_date=None):
    # a night is closed up after midnight: until six it is still last night,
    # and on the last night of a month, still that month
    now = month_of(tonight())
    month = asked_month(month) or now
    on = asked_day(on) or tonight()
    count_date = asked_day(count_date)
    # Every month up to today is charged its rent and salaries the first time
    # it is needed, and an open one is put right if Setup has changed since.
    accruals.ensure_all(con)
    per = queries.period(con, month)
    return {
        "today": today(),
        "tonight": tonight(),
        "night_ends": NIGHT_ENDS,
        "version": update.RUNNING,
        "month": month,
        "this_month": now,
        "change_from": setup.applies_from(con, month),   # where a salary change made now starts
        "clock": accruals.clock_jump(con),
        "clock_off": clock.view(),
        "months": queries.months(con),
        "period": dict(per) if per else {"month": month, "status": "open"},
        "business": db.setting(con, "business", {}) or {},
        "note": money.NOTE,
        "main_pot": post.main_pot(con)["name"],
        "fixed_names": [r["name"] for r in db.all_(
            con, "SELECT name FROM fixed_charge WHERE active = 1 ORDER BY name")],
        "day": queries.day(con, on),
        "last_sales": db.scalar(con, "SELECT MAX(happened_on) FROM movement "
                                     "WHERE code = 'rev:sales'", default=None),
        "pos": pos.view(con, on, month),
        "result": queries.result(con, month),
        "prev": queries.result(con, prev_month(month)),
        "lang": lang.view(con),
        "so_far": queries.so_far(con, month),
        "drawings": queries.drawings(con, month),
        "pots": queries.pots(con),
        "cash": queries.cash_on_hand(con),
        "floats": queries.in_hands(con),
        "payroll": queries.payroll(con, month),
        "partners": queries.partners(con, month),
        "suppliers": queries.supplier_statement(con, month),
        "owed": queries.owed_to_suppliers(con),
        "status": queries.status(con, now),      # today, whatever month is on screen
        "settle": settle(con, month),
        "flow": queries.money_flow(con, month),
        "sales_by_day": queries.sales_by_day(con, month),
        "counts": _counts_to_show(con),
        "drawer": cash.drawer(con, on),
        "differences": cash.differences(con, month),
        "summary": queries.summary(con),
        "stock": stock_view(con, month, count_date),
        "checks": _checks.checks(con, month),
        "lists": pick_lists(con),
        "setup": setup_view(con, month),
        "electricity": accruals.electricity_view(con, month),
        "people": people(con),
        "entries": queries.entries(con, month=month, limit=600),
        "recent": queries.recent(con, 40),
        "backup": backup.status(con),
    }


def _counts_to_show(con, latest=30):
    """The latest cash counts, and every older one that does not tie: one
    that is still out must stay where it can be written off, however old."""
    every = queries.cash_counts(con)
    return [c for i, c in enumerate(every) if i >= len(every) - latest or c["diff"] != 0]


def settle(con, month):
    """Everything still unpaid up to the end of `month`, as one list.

    Salaries and rent are "up to the end of this month" — what is owed for it
    and anything older that was never settled. A supplier is paid for what has
    been used up: what was owed for the goods that had come by the month's
    count, less those still on the shelves at it, which stay owed until they
    are used. When that comes to nothing the line says so, so a month whose
    goods are all paid for can be seen to be.
    """
    lines = []
    for p in queries.payroll(con, month):
        if p["still_to_pay"]:
            lines.append({"action": "pay_salary", "what": t("settle.salary"), "who": p["name"],
                          "amount": p["still_to_pay"],
                          "note": (t("settle.from_earlier", f"{p['from_earlier']:,}")
                                   if p["from_earlier"] else "")})
    for f in queries.fixed_outstanding(con, month):
        if f["still_to_pay"]:
            lines.append({"action": "pay_fixed", "what": t("settle.monthly_charge"),
                          "who": f["name"], "amount": f["still_to_pay"], "note": ""})
    elec = queries.electricity_outstanding(con, month)
    if elec:
        lines.append({"action": "pay_electricity", "what": t("settle.electricity"),
                      "who": t("settle.electricity"), "amount": elec, "note": ""})
    note = money.NOTE
    for s in queries.supplier_statement(con, month):
        if s["closing"] <= 0:
            continue
        # What had come by the count, less what of it was still on the shelf
        # then. Goods that came after the count were not there to be counted,
        # so they cannot have been used up by it.
        owed, stock = s["owed_at_count"], s["on_shelves"]
        # rounded down to a whole note, so the noise in weighing never asks to be paid
        due = max(owed - stock, 0) // note * note
        later = s["closing"] - owed
        if not s["count_date"]:
            words = t("settle.owed_no_count", f"{owed:,}")
        elif later > 0:
            words = t("settle.owed_later", f"{owed:,}", f"{stock:,}", f"{later:,}")
        else:
            words = t("settle.owed", f"{owed:,}", f"{stock:,}")
        line = {"action": "pay_supplier", "what": t("settle.supplier"), "who": s["name"],
                "amount": due, "note": words}
        if not due:
            line["done"] = t("settle.paid" if s["paid"] else "settle.nothing_used")
        elif split := queries.supplier_split(con, s, month):
            # this month's goods less what was paid for them, then the rest:
            # paid this month, and paid for before it, are said apart
            used, paid, ahead, this = (f"{split[k]:,}" for k in ("used", "paid", "ahead", "this"))
            said = [t("settle.used_both", used, paid, ahead, this) if split["paid"] and split["ahead"]
                    else t("settle.used_before", used, ahead, this) if split["ahead"]
                    else t("settle.used_paid", used, paid, this) if split["paid"]
                    else t("settle.used", used)]
            if split["earlier"]:
                said.append(t("settle.from_earlier", f"{split['earlier']:,}"))
            if later > 0:                # still says what came after the count
                line["more"] = said
            else:
                line["note"], line["more"] = said[0], said[1:]
        lines.append(line)
    return lines


def setup_view(con, month):
    """Everything the Setup screen edits."""
    return {
        "salaries": {str(a["id"]): queries.salary_for(con, a["id"], month)
                     for a in queries.balances(con, "staff")},
        "fixed": [dict(r) for r in db.all_(con, "SELECT * FROM fixed_charge ORDER BY name")],
        "categories": [dict(r) for r in db.all_(
            con, "SELECT * FROM stock_category ORDER BY sort, letter")],
        "items": _setup_items(con),
        "tares": [dict(r) for r in db.all_(con, "SELECT * FROM tare ORDER BY name")],
        "conversions": db.setting(con, "conversions", {}) or {},
        "elec_factors": accruals.factors(con),
    }


def _flavour(item, brand):
    """A flavour's own part of its name: 'Mint' of 'Hill Leaf · Mint'."""
    if not brand:
        return None
    head = brand["name"] + setup.FLAVOUR
    return item["name"][len(head):] if item["name"].startswith(head) else item["name"]


def _levels(conv, item, brand):
    """The boxes an item is counted or received in, as [{key, label}]."""
    return [{"key": k, "label": lab} for k, lab in stock.levels(
        item["letter"], conv, stock.packs_of(item, brand),
        item["pack_size"] or (brand["pack_size"] if brand else None))]


def _setup_items(con):
    """Every stock item for Setup, a flavour after its brand, each with its
    packs said the way the boxes say them and its barcodes."""
    conv = db.setting(con, "conversions", {}) or {}
    rows = [dict(r) for r in db.all_(con, """
        SELECT si.*, sc.letter FROM stock_item si
          JOIN stock_category sc ON sc.id = si.category_id
         ORDER BY sc.sort, sc.letter, si.active DESC, si.sort, si.name""")]
    by_id = {r["id"]: r for r in rows}
    codes = {}
    for b in db.all_(con, "SELECT code, item_id FROM stock_barcode ORDER BY code"):
        codes.setdefault(b["item_id"], []).append(b["code"])
    for r in rows:
        brand = by_id.get(r["parent_id"])
        r["flavour"] = _flavour(r, brand)
        r["levels"] = _levels(conv, r, brand)
        if r["letter"] == "B":
            own = stock.packs_of(r)
            mine = stock.packs_of(r, brand)
            r["pack_grams"] = mine["grams"] if mine else stock.conversions(conv)["grams_per_pack"]
            r["cost"] = r["price"] or (brand["price"] if brand else 0)
            r["comes_as"] = stock.packs_label(conv, own) if own else ""
            r["comes_as_else"] = stock.packs_label(conv, stock.packs_of(brand) if brand else None)
        r["barcodes"] = codes.get(r["id"], [])
        r["minimum"] = r["minimum_milli"] / 1000 if r["minimum_milli"] is not None else None
    order = {r["id"]: n for n, r in enumerate(rows)}
    rows.sort(key=lambda r: (order.get(r["parent_id"], order[r["id"]]),
                             r["parent_id"] is not None, r["name"]))
    return rows


def receipt_lines(con):
    """Every receipt's lines, by receipt row: the item, the boxes as typed with
    the sizes they stand for, what they came to, and the amount."""
    conv = db.setting(con, "conversions", {}) or {}
    items = {r["id"]: dict(r) for r in db.all_(con, """
        SELECT si.*, sc.letter FROM stock_item si
          JOIN stock_category sc ON sc.id = si.category_id""")}
    out = {}
    for l in db.all_(con, "SELECT * FROM receipt_line ORDER BY receipt_id, id"):
        item = items[l["item_id"]]
        brand = items.get(item["parent_id"])
        out.setdefault(l["receipt_id"], []).append({
            "item": item["id"], "name": item["name"], "letter": item["letter"],
            "levels": _levels(conv, item, brand),
            "packages_milli": l["packages_milli"], "blocks_milli": l["blocks_milli"],
            "loose_milli": l["loose_milli"], "qty_milli": l["qty_milli"],
            "amount": l["amount"]})
    return out


def pick_lists(con):
    out = {"expense": [], "income": [], "reason": [], "bill": []}
    for r in db.all_(con, "SELECT list, value FROM pick_list WHERE active = 1 "
                          "ORDER BY list, sort, value"):
        out.setdefault(r["list"], []).append(r["value"])
    return out


def people(con):
    out = {}
    for kind in ("cash", "float", "supplier", "staff", "partner"):
        rows = (queries.partner_accounts(con) if kind == "partner"
                else queries.balances(con, kind))
        out[kind] = [{"id": a["id"], "name": a["name"], "code": a["code"],
                      "active": a["active"], "balance": a["balance"],
                      "last_used": a["last_used"],
                      "meta": json.loads(a["meta"] or "{}")}
                     for a in rows]
    # the day someone started can still change something while its month is open
    for a in out["staff"]:
        on = a["meta"].get("started_on")
        a["start_open"] = bool(on) and not queries.is_closed(con, on[:7])
    return out


def stock_view(con, month, count_date=None):
    c = queries.cogs(con, month)
    dates = queries.count_dates(con)
    chosen = count_date or c["date"] or (dates[-1] if dates else None)
    receipts = queries.entries(con, kind="receipt_credit") + \
        queries.entries(con, kind="receipt_cash")
    receipts.sort(key=lambda e: (e["happened_on"], e["id"]), reverse=True)
    lines = receipt_lines(con)
    for e in receipts:
        e["lines"] = lines.get((e["receipt"] or {}).get("id"), [])
    if chosen and chosen not in dates:
        dates = sorted([*dates, chosen])
    return {**buckets.view(con), "expected": expected.view(con, chosen),
            "ratios": ratios.view(con), "cogs": c, "count_dates": dates, "count_date": chosen,
            "count": count_sheet(con, chosen),
            "counts": [dict(r) for r in db.all_(
                con, "SELECT count_date, closing, source, note, EXISTS (SELECT 1 FROM "
                     "stock_count_line l WHERE l.count_id = stock_count.id) AS has_lines "
                     "FROM stock_count ORDER BY count_date DESC")],
            "receipts": receipts}


def count_sheet(con, count_date):
    """Every stock item, with whatever has been counted on this date beside it.

    Items with nothing entered come back too, with empty figures: a count
    sheet that hides the things you have not counted yet is how an item gets
    forgotten and the closing stock comes out short.

    An item that has since been retired still shows on a count it was part of,
    so an old count keeps adding up to the figure it was booked at.
    """
    head = db.one(con, "SELECT * FROM stock_count WHERE count_date = ?", (count_date,))
    conv = db.setting(con, "conversions", {}) or {}
    rows = db.all_(con, """
        SELECT si.id, si.name, si.unit, si.price, si.pack_size, si.active,
               si.parent_id, si.packs,
               sc.letter, sc.name AS category,
               l.packages_milli, l.blocks_milli, l.loose_milli,
               l.gross_grams, l.tare_id, l.qty_milli, l.value,
               COALESCE(l.price, si.price) AS counted_at
          FROM stock_item si
          JOIN stock_category sc ON sc.id = si.category_id
          LEFT JOIN stock_count_line l
                 ON l.item_id = si.id
                AND l.count_id = (SELECT id FROM stock_count WHERE count_date = ?)
         WHERE si.active = 1 OR l.id IS NOT NULL
         ORDER BY sc.sort, sc.letter, si.sort, si.name""", (count_date,))
    items = {r["id"]: dict(r) for r in db.all_(con, "SELECT * FROM stock_item")}
    flavours = {}
    for i in items.values():
        if i["parent_id"] and i["active"]:
            flavours[i["parent_id"]] = flavours.get(i["parent_id"], 0) + 1
    groups = {}
    for r in rows:
        g = groups.setdefault(r["letter"], {"letter": r["letter"],
                                            "name": r["category"], "items": [],
                                            "value": 0})
        line = dict(r)
        brand = items.get(r["parent_id"])
        line["brand"] = brand["name"] if brand else None
        line["flavour"] = _flavour(r, brand)
        line["flavours"] = flavours.get(r["id"], 0)
        if brand and not r["price"]:
            line["price"] = brand["price"]
            if line["counted_at"] == 0:
                line["counted_at"] = brand["price"]
        if r["letter"] == "B":
            line["levels"] = _levels(conv, {**items[r["id"]], "letter": "B"}, brand)
        g["items"].append(line)
        g["value"] += r["value"] or 0
    for g in groups.values():
        # a flavour sits under its brand, whatever it is called
        order = {i["id"]: n for n, i in enumerate(g["items"])}
        g["items"].sort(key=lambda i: (order.get(i["parent_id"], order[i["id"]]),
                                       i["parent_id"] is not None, i["name"]))
    return {"date": count_date,
            "closing": head["closing"] if head else 0,
            "source": head["source"] if head else None,
            "locked": actions.locked(con, count_date),
            "groups": list(groups.values()),
            "tares": [dict(t) for t in db.all_(con, "SELECT * FROM tare ORDER BY name")]}
