"""The sums of the plan, and what happens when something is unknown or zero."""

import subprocess
import sys
import unittest
from pathlib import Path

from support import evolver

import economics
from economics import work_out


class Sums(unittest.TestCase):
    paid = {"sales": 1, "receipts_cents": 20000 + 45000, "costs": {"selling": 2000, "delivery": 3000}, "minutes": {"selling": 180, "delivery": 300}}

    def test_a_paid_order_of_eight_hours(self):
        r = work_out(self.paid, 6000)
        self.assertEqual((r["receipts"], r["contribution"], r["per_hour"], r["surplus"]), (65000, 60000, 7500, 12000))

    def test_the_same_order_in_twelve_hours(self):
        self.assertEqual(work_out({**self.paid, "minutes": {"delivery": 720}}, 6000)["surplus"], -12000)

    def test_a_failed_test(self):
        r = work_out({"sales": 0, "receipts_cents": 0, "costs": {"selling": 2000}, "minutes": {"selling": 180}}, 6000)
        self.assertEqual((r["contribution"], r["surplus"], r["minimum_fee"]), (-2000, -20000, None))

    def test_ten_hours_is_the_limit_of_the_first_offer(self):
        r = work_out({"sales": 1, "fee_cents": 65000, "costs": {"delivery": 5000}, "minutes": {"delivery": 600}}, 6000)
        self.assertEqual((r["surplus"], r["per_hour"], r["minimum_fee"]), (0, 6000, 65000))

    def test_an_estimate_takes_sales_times_the_fee(self):
        self.assertEqual(work_out({"sales": 3, "fee_cents": 55050, "costs": {}, "minutes": {"selling": 60}}, 0)["receipts"], 165150)
        self.assertEqual(work_out({"sales": 0, "costs": {}, "minutes": {}}, 6000)["receipts"], 0)  # no sale needs no price

    def test_unknown_stays_unknown(self):
        r = work_out({"sales": 1, "costs": {}, "minutes": {"selling": 60}}, 6000)  # no price
        self.assertEqual((r["receipts"], r["contribution"], r["per_hour"], r["surplus"]), (None,) * 4)
        self.assertEqual(r["minimum_fee"], 6000)  # but it does say what the price would have to be
        self.assertIsNone(work_out({**self.paid, "minutes": None}, 6000)["surplus"])
        self.assertIsNone(work_out({**self.paid, "costs": None}, 6000)["contribution"])
        self.assertIsNone(work_out(self.paid, None)["surplus"])
        self.assertEqual(set(work_out({}, 6000).values()), {None})

    def test_one_unknown_category_makes_only_what_needs_it_unknown(self):
        r = work_out({"sales": 1, "fee_cents": 65000, "costs": {"delivery": 5000, "selling": None}, "minutes": {"delivery": 600}}, 6000)
        self.assertEqual(r, {"receipts": 65000, "costs": None, "contribution": None, "minutes": 600, "per_hour": None, "surplus": None, "minimum_fee": None})
        r = work_out({"sales": 1, "fee_cents": 65000, "costs": {"delivery": 5000}, "minutes": {"delivery": 600, "travel": None}}, 6000)
        self.assertEqual(r, {"receipts": 65000, "costs": 5000, "contribution": 60000, "minutes": None, "per_hour": None, "surplus": None, "minimum_fee": None})

    def test_charging_the_minimum_fee_reaches_the_target(self):
        self.assertEqual(work_out({"sales": 10, "costs": {}, "minutes": {"delivery": 215}}, 7550)["minimum_fee"], 2706)  # exactly 2705.42
        for target in (0, 5, 6000, 7550):
            for minutes in range(1, 400, 7):
                for costs in (0, 1, 4999):
                    for sales in (1, 3, 7, 10):
                        inputs = {"sales": sales, "costs": {"delivery": costs}, "minutes": {"delivery": minutes}}
                        fee = work_out(inputs, target)["minimum_fee"]
                        self.assertGreaterEqual(work_out({**inputs, "fee_cents": fee}, target)["surplus"], 0)
                        self.assertLess(sales * (fee - 1), costs + economics.Fraction(minutes * target, 60))  # and no cent too high

    def test_no_hours_gives_no_rate(self):
        r = work_out({**self.paid, "minutes": {}}, 6000)
        self.assertEqual((r["per_hour"], r["surplus"], r["minutes"]), (None, 60000, 0))

    def test_rounding_happens_once_and_at_the_end(self):
        # Three times 20 minutes at € 0.05 an hour is exactly 5 cents. Rounded apart they would be 3 × 2 = 6.
        self.assertEqual(work_out({"sales": 1, "receipts_cents": 0, "costs": {}, "minutes": {"a": 20, "b": 20, "c": 20}}, 5)["surplus"], -5)
        self.assertEqual(work_out({"sales": 1, "receipts_cents": 10000, "costs": {}, "minutes": {"a": 180}}, 0)["per_hour"], 3333)
        self.assertEqual([economics.rounded(economics.Fraction(n, 2)) for n in (1, -1, 3, -3, 2)], [1, -1, 2, -2, 1])

    def test_it_stands_alone(self):
        done = subprocess.run([sys.executable, "-c", "import sys, economics; print([m for m in ('evolver', 'sqlite3', 'web') if m in sys.modules])"],
                              cwd=Path(evolver.__file__).parent, capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
