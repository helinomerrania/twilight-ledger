"""Settling up with a supplier the way the lounge does it: their goods still
on the shelf stay owed until they are used, so what is due is what is owed
less their stock still here at the month's count. A payment made in the first
days of the next month for this month's goods counts for this month.
Everything here is invented."""
import unittest
from datetime import datetime

from ledger import api, db, queries
from tests import clock_at
from tests.helpers import SUPPLIERS, fresh_books

OCT, NOV = "2026-10", "2026-11"
SUP = SUPPLIERS[0]


class Books(unittest.TestCase):
    """October's goods from one supplier, and ways to count, pay and look."""

    def setUp(self):
        self.con = fresh_books()
        self.sup = db.scalar(self.con, "SELECT id FROM account WHERE name = ?", (SUP,))
        self.leaf = api.run(self.con, "item_add", {"name": "Hill Leaf", "letter": "B",
                                                   "price": 30000})["id"]
        api.run(self.con, "item_supplier", {"id": self.leaf, "supplier_id": self.sup})
        api.run(self.con, "receipt", {"amount": 600000, "on": f"{OCT}-05", "who": SUP})

    def count(self, blocks, on=f"{OCT}-31"):
        api.run(self.con, "count_line", {"on": on, "item": self.leaf, "blocks": str(blocks)})

    def pay(self, amount, on, period=None):
        api.run(self.con, "pay_supplier", {"amount": amount, "who": SUP, "on": on,
                                           "period": period, "allow_overdraw": True})

    def line(self, month=OCT):
        return next((l for l in api.settle(self.con, month) if l["who"] == SUP), None)

    def row(self, month):
        return next(r for r in queries.supplier_statement(self.con, month) if r["name"] == SUP)


class SettleUp(Books):

    def test_what_is_due_is_what_was_used_up(self):
        self.count(20)                                   # 10 kg at 30,000: 300,000 still here
        line = self.line()
        self.assertEqual(line["amount"], 300000)
        self.assertEqual(line["note"], "600,000 owed − 300,000 of their stock still here")
        self.assertNotIn("done", line)

    def test_paid_early_next_month_for_this_month_is_paid(self):
        self.count(20)
        self.pay(300000, f"{NOV}-03", period=OCT)        # what Settle up on October does
        line = self.line()
        self.assertEqual((line["amount"], line["done"]), (0, "paid"))
        oct_, nov = self.row(OCT), self.row(NOV)
        self.assertEqual((oct_["paid"], oct_["closing"]), (300000, 300000))
        self.assertEqual((nov["brought_forward"], nov["paid"]), (300000, 0))
        self.assertEqual(oct_["owed_now"], 300000)

    def test_the_statement_adds_up_both_months(self):
        self.count(20)
        self.pay(300000, f"{NOV}-03", period=OCT)
        for month in (OCT, NOV):
            st = queries.supplier_lines(self.con, self.sup, month)
            self.assertEqual(st["opening"] + sum(l["amount"] for l in st["lines"]),
                             st["closing"], month)
        self.assertEqual([l["what"] for l in queries.supplier_lines(self.con, self.sup, OCT)["lines"]],
                         ["Goods received — Several items", "Paid"])
        self.assertEqual(queries.supplier_lines(self.con, self.sup, NOV)["lines"], [])

    def test_a_payment_without_a_month_counts_where_it_falls(self):
        self.count(20)
        self.pay(300000, f"{NOV}-03")
        self.assertEqual(self.line()["amount"], 300000)
        self.assertEqual(self.row(NOV)["paid"], 300000)

    def test_weighing_noise_never_asks_to_be_paid(self):
        self.count(20)
        self.pay(299900, f"{OCT}-31")                    # 100 short of what was used up
        line = self.line()
        self.assertEqual((line["amount"], line["done"]), (0, "paid"))

    def test_nothing_used_up(self):
        self.count(40)                                   # all 600,000 still on the shelf
        line = self.line()
        self.assertEqual((line["amount"], line["done"]), (0, "nothing consumed to pay"))

    def test_without_a_count_all_that_is_owed_is_due(self):
        line = self.line()
        self.assertEqual(line["amount"], 600000)
        self.assertEqual(line["note"], "600,000 owed, with no count to set against it")

    def test_nothing_owed_no_line(self):
        self.count(20)
        self.pay(600000, f"{OCT}-31")
        self.assertIsNone(self.line())

    def test_next_month_s_goods_are_not_due_for_this_month(self):
        self.count(20)
        api.run(self.con, "receipt", {"amount": 90000, "on": f"{NOV}-02", "who": SUP})
        self.assertEqual(self.line()["amount"], 300000)
        self.assertEqual(self.row(OCT)["owed_now"], 690000)

    def test_goods_that_came_after_the_count_are_not_due_yet(self):
        self.count(20, on=f"{OCT}-20")                   # 300,000 still here on the 20th
        api.run(self.con, "receipt", {"amount": 90000, "on": f"{OCT}-25", "who": SUP})
        line = self.line()
        self.assertEqual(line["amount"], 300000)
        self.assertEqual(line["note"], "600,000 owed − 300,000 of their stock still here; "
                                       "90,000 came after the count and is not due yet")
        self.assertEqual(self.row(OCT)["closing"], 690000)

    def test_a_payment_goes_to_the_oldest_goods_first(self):
        self.count(20, on=f"{OCT}-20")
        api.run(self.con, "receipt", {"amount": 90000, "on": f"{OCT}-25", "who": SUP})
        self.pay(300000, f"{OCT}-28")
        self.assertEqual((self.line()["amount"], self.line()["done"]), (0, "paid"))


class ThisMonthAndEarlier(Books):
    """With last month counted too, the line says what is due the way the
    lounge thinks of it: this month's goods used up, less what was paid for
    them, and what is still unpaid from earlier months."""

    def setUp(self):
        self.enterContext(clock_at(datetime(2026, 12, 2, 12, 0)))    # November is over
        super().setUp()
        # something else on the shelf, so a count with none of theirs left is a count
        self.cups = api.run(self.con, "item_add", {"name": "Cups", "letter": "D",
                                                   "price": 4000})["id"]

    def said(self, month=NOV):
        line = self.line(month)
        return line["amount"], [line["note"], *line.get("more", [])]

    def november(self, came, paid, blocks):
        if came:
            api.run(self.con, "receipt", {"amount": came, "on": f"{NOV}-10", "who": SUP})
        if paid:
            self.pay(paid, f"{NOV}-20", period=NOV)
        self.count(blocks, on=f"{NOV}-30")
        api.run(self.con, "count_line", {"on": f"{NOV}-30", "item": self.cups, "packages": "1"})

    def test_paid_this_month_comes_off_this_month_s_goods(self):
        self.count(20)                                   # October: 300,000 used up
        self.pay(300000, f"{NOV}-03", period=OCT)        # and paid for
        self.november(2700000, 1000000, 0)               # 3,000,000 used up, 1,000,000 paid
        self.assertEqual(self.said(), (2000000, [
            "3,000,000 of their goods used this month − 1,000,000 paid = 2,000,000"]))

    def test_last_month_s_unpaid_goods_stay_due_and_are_said(self):
        self.count(20)                                   # October's 300,000 never paid
        self.november(900000, 200000, 10)                # 1,050,000 used, 150,000 still here
        self.assertEqual(self.said(), (1150000, [
            "1,050,000 of their goods used this month − 200,000 paid = 850,000",
            "includes 300,000 from earlier months"]))

    def test_nothing_paid_this_month(self):
        self.count(20)
        self.pay(300000, f"{NOV}-03", period=OCT)
        self.november(450000, 0, 20)
        self.assertEqual(self.said(), (450000, ["450,000 of their goods used this month"]))

    def test_stock_paid_for_before_this_month_is_said_so(self):
        """Nothing was paid this month: the 300,000 left at October's count
        was paid for in October, so it must not read as a payment now."""
        self.count(20)
        self.pay(600000, f"{OCT}-31")                    # the 300,000 still here paid too
        self.november(500000, 0, 0)                      # 800,000 used up
        self.assertEqual(self.said(), (500000, [
            ("800,000 of their goods used this month − 300,000 paid for before this month"
             " = 500,000")]))

    def test_paid_now_and_paid_for_before_are_said_apart(self):
        self.count(20)
        self.pay(600000, f"{OCT}-31")
        self.november(500000, 100000, 0)
        self.assertEqual(self.said(), (400000, [
            ("800,000 of their goods used this month − 100,000 paid − 300,000 paid for before"
             " this month = 400,000")]))

    def test_paid_beyond_this_month_s_goods_comes_off_the_earlier(self):
        self.count(0)                                    # October's 600,000 all used, unpaid
        api.run(self.con, "count_line", {"on": f"{OCT}-31", "item": self.cups, "packages": "1"})
        self.november(100000, 400000, 0)
        self.assertEqual(self.said(), (300000, [
            "100,000 of their goods used this month − 100,000 paid = 0",
            "includes 300,000 from earlier months"]))

    def test_the_parts_always_add_up_to_what_is_due(self):
        self.count(11)                                   # 165,000 still here in October
        self.november(737500, 243150, 7)
        split = queries.supplier_split(self.con, self.row(NOV), NOV)
        self.assertEqual(split["this"] + split["earlier"], self.line(NOV)["amount"])
        self.assertEqual(split["used"] - split["paid"] - split["ahead"], split["this"])

    def test_without_last_month_s_count_it_is_said_as_before(self):
        self.november(0, 0, 20)                          # only November counted
        self.assertEqual(self.said(), (300000, [
            "600,000 owed − 300,000 of their stock still here"]))


if __name__ == "__main__":
    unittest.main()
