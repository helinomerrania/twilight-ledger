"""The Status page: where each member of staff and each partner stands today,
and the goods that came in from each supplier, month by month."""
import unittest

from ledger import accruals, api, db, queries
from ledger.dates import month_of, prev_month, today
from tests.helpers import STAFF, add_receipt, fresh_books

NOW = month_of(today())
PREV = prev_month(NOW)


class Status(unittest.TestCase):
    def setUp(self):
        self.con = fresh_books()
        with db.tx(self.con):
            accruals.ensure(self.con, PREV)
            accruals.ensure(self.con, NOW)

    def give(self, action, amount, who, on, **more):
        api.run(self.con, action, {"amount": amount, "who": who, "on": on, "pot": "Box",
                                   "allow_overdraw": True, **more})

    def staff(self):
        return {p["name"]: p for p in queries.status(self.con, NOW)["staff"]}

    def test_last_month_s_salary_less_all_handed_over_is_owed_to_them(self):
        self.give("staff_advance", 212250, "Alice", f"{PREV}-10")
        self.give("staff_advance", 61750, "Alice", f"{NOW}-03")
        p = self.staff()["Alice"]
        self.assertEqual((p["salary"], p["given"], p["owes"], p["owed"]),
                         (STAFF["Alice"], 61750, 0, STAFF["Alice"] - 212250 - 61750))

    def test_given_more_than_they_earned_they_owe_it(self):
        self.give("staff_advance", 733500, "Dave", f"{PREV}-12")
        p = self.staff()["Dave"]
        self.assertEqual((p["owes"], p["owed"]), (733500 - STAFF["Dave"], 0))

    def test_this_month_s_salary_waits_for_the_month_to_end(self):
        p = self.staff()["Carol Hunt"]
        self.assertEqual((p["salary"], p["owes"], p["owed"]),
                         (STAFF["Carol Hunt"], 0, STAFF["Carol Hunt"]))

    def test_paid_in_full_stands_at_nothing(self):
        self.give("pay_salary", STAFF["Bob"], "Bob", f"{NOW}-02", period=PREV)
        p = self.staff()["Bob"]
        self.assertEqual((p["given"], p["owes"], p["owed"]), (0, 0, 0))

    def test_a_partner_who_took_more_than_any_share_owes_it(self):
        self.give("partner_draw", 187250, "Frank Hale", f"{NOW}-02")
        s = queries.status(self.con, NOW)
        prt = {p["name"]: p for p in s["partners"]}
        self.assertEqual((prt["Frank Hale"]["owes"], prt["Erin Moss"]["owes"]), (187250, 0))
        self.assertEqual(prt["Frank Hale"]["share"], 0.5)
        self.assertIsNone(s["shares_to"])         # no month closed, no share counted

    def test_goods_from_each_supplier_by_month_and_in_all(self):
        add_receipt(self.con, f"{PREV}-05", "Acme Tobacco", 312750)
        add_receipt(self.con, f"{PREV}-20", "Acme Tobacco", 147250)
        add_receipt(self.con, f"{NOW}-03", "Star Store", 83500)
        add_receipt(self.con, f"{NOW}-04", "Acme Tobacco", 121250)
        add_receipt(self.con, f"{NOW}-06", "Star Store", 99750)
        self.con.execute("UPDATE receipt SET voided_at = datetime('now') WHERE amount = 99750")
        r = queries.status(self.con, NOW)["receipts"]
        self.assertEqual(r["suppliers"], ["Acme Tobacco", "Star Store"])
        self.assertEqual([(m["month"], m["by"], m["total"]) for m in r["months"]],
                         [(NOW, [121250, 83500], 204750), (PREV, [460000, 0], 460000)])
        self.assertEqual((r["by"], r["total"]), ([581250, 83500], 664750))

    def test_the_page_always_has_it_whatever_month_is_on_screen(self):
        self.assertEqual(api.state(self.con, month=PREV)["status"],
                         queries.status(self.con, NOW))


if __name__ == "__main__":
    unittest.main()
