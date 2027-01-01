"""The record of offers and tests: what the rules allow, and what everything adds up to."""

import datetime as dt
import json
import threading
import unittest
from collections import Counter
from itertools import count

from support import Case

import evolver
import experiments as x

DAY = dt.timedelta(days=1)
TODAY = dt.date.today()


def day(n: int) -> str:
    """The date n days from today."""
    return (TODAY + n * DAY).isoformat()


class Record(Case):
    """A test of an invented offer, and short ways to write in it."""

    TERMS = {"title": "Monthly order check", "buyer": "bakers with two shops", "trigger_event": "the month closes", "deliverable": "one month checked",
             "exclusions": "repairs", "channel": "Bakers' forum", "fee_cents": 65000, "turnaround": "five days",
             "scenarios": {"base": {"approached": 10, "sales": 1, "fee_cents": 65000, "minutes": {"selling": 180, "delivery": 300},
                                    "costs": {"selling": 5000}, "days_to_payment": 10}}, "sources": ["https://forum.example/strong"]}
    PLAN = {"question": "Will they pay for it?", "next_action": "Ask three bakers", "go": "two say yes", "stop": "nobody answers", "started_on": day(-10),
            "review_on": day(4), "limit_minutes": 1200, "limit_cents": 10000, "target_cents": 6000}

    def setUp(self):
        super().setUp()
        self._ids = count()

    def rid(self) -> str:
        return f"request-{next(self._ids):012d}"

    def offer(self, **changes) -> int:
        """Returns the id of its first version."""
        return x.save_offer(self.conn, self.rid(), {**self.TERMS, **changes})

    def trial(self, version: int | None = None, start: bool = True, second: bool = False, **changes) -> int:
        return x.save_experiment(self.conn, self.rid(), version or self.offer(), {**self.PLAN, **changes}, start=start, second=second)

    def person(self, test: int, key: str = "controller-1", role: str = "buyer", contacted: int | None = -9, **more) -> int:
        return x.add_prospect(self.conn, self.rid(), test, key, role, contacted_on=None if contacted is None else day(contacted), **more)

    def order(self, test: int, who: int, amount: int = 65000, on: int = -5) -> int:
        return x.add_order(self.conn, self.rid(), test, who, amount, day(on))

    def add(self, test: int, kind: str, on: int = -3, **given) -> int:
        return x.add_entry(self.conn, self.rid(), test, kind, happened_on=day(on), **given)

    def fix(self, entry: int, **given) -> int:
        return x.correct(self.conn, self.rid(), entry, **{"happened_on": day(-3), **given})

    def sums(self, test: int) -> tuple:
        r = x.result(self.conn, test)
        return r["receipts"], r["contribution"], r["minutes"], r["surplus"]

    def assertRefused(self, words: str, do, *args, **kwargs):
        """It is refused with this message, and nothing was written."""
        def rows():
            return {t: [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t}")] for t in
                    ("offers", "offer_versions", "experiments", "prospects", "orders", "experiment_events")}
        before = rows()
        with self.assertRaisesRegex(x.Refused, words) as caught:
            do(*args, **kwargs)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(rows(), before)
        return caught.exception


class Money(Record):
    """The sums of the plan, from entries."""

    def paid_test(self, hours: int) -> tuple[int, int]:
        test = self.trial()
        order = self.order(test, self.person(test))
        self.add(test, "deposit", order=order, amount_cents=20000)
        self.add(test, "delivered", order=order)
        self.add(test, "balance", -2, order=order, amount_cents=45000)
        self.add(test, "cost", category="delivery", amount_cents=5000)
        self.add(test, "time", category="selling", minutes=120)
        self.add(test, "time", category="delivery", minutes=hours * 60 - 120)
        return test, order

    def test_deposit_and_balance(self):
        test, _ = self.paid_test(8)
        r = x.result(self.conn, test)
        self.assertEqual((r["receipts"], r["contribution"], r["per_hour"], r["surplus"]), (65000, 60000, 7500, 12000))
        self.assertEqual(r["inputs"]["days_to_payment"], 7)
        conn = evolver.db()  # the page is opened again
        self.assertEqual(x.result(conn, test), r)
        conn.close()

    def test_twelve_hours(self):
        self.assertEqual(x.result(self.conn, self.paid_test(12)[0])["surplus"], -12000)

    def test_a_failed_test(self):
        test = self.trial()
        who = self.person(test)
        self.add(test, "rejection", prospect=who, reason="no_budget")
        self.add(test, "cost", category="selling", amount_cents=2000)
        self.add(test, "time", category="selling", minutes=180, prospect=who)
        self.assertEqual(self.sums(test), (0, -2000, 180, -20000))

    def test_correcting_a_payment(self):
        test, order = self.paid_test(8)
        deposit = next(e for e in x.entries(self.conn, test) if e["kind"] == "deposit")
        again = self.fix(deposit["id"], order=order, amount_cents=15000)
        self.assertEqual(self.sums(test), (60000, 55000, 480, 7000))
        last = self.fix(again, order=order, amount_cents=20000)  # a correction of a correction
        self.assertEqual(self.sums(test), (65000, 60000, 480, 12000))
        self.assertEqual([v["amount_cents"] for v in x.chain(self.conn, again)], [20000, 15000, 20000])
        self.assertEqual(x.chain(self.conn, deposit["id"]), x.chain(self.conn, last))
        self.assertRefused("corrected in the meantime", self.fix, again, order=order, amount_cents=1)
        self.assertRefused("corrected in the meantime", x.withdraw, self.conn, self.rid(), deposit["id"])

    def test_withdrawing_and_bringing_back(self):
        test, order = self.paid_test(8)
        balance = next(e for e in x.entries(self.conn, test) if e["kind"] == "balance")
        gone = x.withdraw(self.conn, self.rid(), balance["id"], "typed twice")
        self.assertEqual(self.sums(test)[0], 20000)
        self.assertEqual(x.orders(self.conn, test)[0]["outstanding"], 45000)
        self.assertEqual(x.withdraw(self.conn, self.rid(), gone), gone)
        self.fix(gone, order=order, amount_cents=45000)
        self.assertEqual(self.sums(test)[0], 65000)
        self.assertEqual(len(x.chain(self.conn, balance["id"])), 3)

    def test_full_refund_after_delivery_keeps_costs_and_hours(self):
        test, order = self.paid_test(8)
        self.add(test, "refund", -1, order=order, amount_cents=65000)
        self.assertEqual(self.sums(test), (0, -5000, 480, -53000))
        x.begin_review(self.conn, test)
        self.add(test, "confirmed")
        r = x.result(self.conn, test)
        self.assertEqual((r["open"], r["profitable"]), ([], False))  # final, and not a profitable delivery

    def test_payments_have_to_fit_the_order(self):
        test, order = self.paid_test(8)
        self.assertRefused("€1300, for an order of €650", self.add, test, "full_payment", order=order, amount_cents=65000)
        self.assertRefused("refunds €651", self.add, test, "refund", order=order, amount_cents=65100)
        self.add(test, "refund", order=order, amount_cents=20000)
        deposit = next(e for e in x.entries(self.conn, test) if e["kind"] == "deposit")
        agreed = next(e for e in x.entries(self.conn, test) if e["kind"] == "order")
        self.assertRefused("€450, for an order of €400", self.fix, agreed["id"], amount_cents=40000)
        other = self.order(test, self.person(test, "controller-2"), 20000)
        self.fix(deposit["id"], order=other, amount_cents=20000)  # it was paid for the other order
        self.assertEqual([(o["paid"], o["refunded"]) for o in x.orders(self.conn, test)], [(45000, 20000), (20000, 0)])
        balance = next(e for e in x.entries(self.conn, test) if e["kind"] == "balance")
        self.assertRefused("refunds €200, while controller-1 paid €0", x.withdraw, self.conn, self.rid(), balance["id"])

    def test_what_is_still_to_be_paid(self):
        test = self.trial()
        order = self.order(test, self.person(test))

        def outstanding():
            return x.orders(self.conn, test)[0]["outstanding"]
        self.assertEqual(outstanding(), 65000)
        self.add(test, "deposit", order=order, amount_cents=20000)
        self.assertEqual(outstanding(), 45000)
        self.add(test, "refund", order=order, amount_cents=20000)
        self.assertEqual(outstanding(), 65000)  # the order still stands
        self.add(test, "full_payment", order=order, amount_cents=65000)
        self.assertEqual(outstanding(), 0)
        self.add(test, "refund", order=order, amount_cents=10000)
        self.assertEqual(outstanding(), 0)  # a discount afterwards
        self.assertEqual(self.sums(test)[0], 55000)


class Provisional(Record):
    def test_until_delivery_payment_and_confirmation(self):
        test = self.trial()
        order = self.order(test, self.person(test))
        self.add(test, "time", category="delivery", minutes=60)
        x.begin_review(self.conn, test)

        def still_open():
            return " ".join(x.result(self.conn, test)["open"])
        self.assertIn("isn't delivered", still_open())
        self.assertIn("€650 of the order of controller-1 isn't paid", still_open())
        self.assertIn("haven't confirmed", still_open())
        self.add(test, "delivered", order=order)
        self.add(test, "confirmed")
        self.assertEqual(still_open(), "€650 of the order of controller-1 isn't paid yet.")
        x.close(self.conn, test, "repeat", "They want it every month.")
        self.add(test, "full_payment", 0, order=order, amount_cents=65000)  # a payment after closing
        r = x.result(self.conn, test)
        self.assertEqual((r["provisional"], r["profitable"], r["receipts"]), (False, True, 65000))

    def test_new_hours_ask_for_a_new_confirmation(self):
        test = self.trial()
        hours = self.add(test, "time", category="selling", minutes=60)
        self.assertRefused("still going on", self.add, test, "confirmed")
        x.begin_review(self.conn, test)
        self.add(test, "confirmed")
        self.assertTrue(x.confirmed(self.conn, test))
        for change in (lambda: self.fix(hours, category="selling", minutes=90), lambda: self.add(test, "cost", category="selling", amount_cents=100),
                       lambda: x.withdraw(self.conn, self.rid(), next(e["id"] for e in x.entries(self.conn, test) if e["kind"] == "cost"))):
            change()
            self.assertFalse(x.confirmed(self.conn, test))
            self.add(test, "confirmed")
            self.assertTrue(x.confirmed(self.conn, test))

    def test_a_deposit_that_goes_back_is_no_profitable_delivery(self):
        test = self.trial()
        order = self.order(test, self.person(test))
        self.add(test, "deposit", order=order, amount_cents=20000)
        self.add(test, "refund", order=order, amount_cents=20000)
        self.add(test, "cancelled", order=order)
        x.begin_review(self.conn, test)
        self.add(test, "confirmed")
        r = x.result(self.conn, test)
        self.assertEqual((r["open"], r["profitable"], r["inputs"]["sales"], r["receipts"]), ([], False, 0, 0))


class Offers(Record):
    def test_it_changes_in_place_until_a_test_uses_it(self):
        first = self.offer()
        offer = x.version(self.conn, first)["offer_id"]
        self.assertEqual(x.save_offer(self.conn, self.rid(), {**self.TERMS, "fee_cents": 55000}, offer), first)
        self.assertEqual(x.version(self.conn, first)["fee_cents"], 55000)
        test = self.trial(first)
        for field, value in (("buyer", "grocers"), ("deliverable", "two months"), ("exclusions", ""), ("fee_cents", 70000), ("channel", "letters")):
            new = x.save_offer(self.conn, self.rid(), {**self.TERMS, "fee_cents": 55000, field: value}, offer)
            self.assertNotEqual(new, first)
            self.assertEqual(x.version(self.conn, new)[field], value or None)
        self.assertEqual(len(x.versions(self.conn, offer)), 2)  # the new one is not in use, so it changed in place
        kept = x.experiment(self.conn, test)
        self.assertEqual((kept["version_id"], kept["fee_cents"], kept["channel"], kept["revision"]), (first, 55000, "Bakers' forum", 1))

    def test_saving_without_a_change_makes_no_version(self):
        first = self.offer()
        offer = x.version(self.conn, first)["offer_id"]
        self.trial(first)
        self.assertEqual(x.save_offer(self.conn, self.rid(), {**self.TERMS, "title": "A better name"}, offer), first)
        self.assertEqual((len(x.versions(self.conn, offer)), x.offer(self.conn, offer)["title"]), (1, "A better name"))

    def test_who_wrote_it(self):
        draft = x.save_offer(self.conn, self.rid(), self.TERMS, by="model")
        offer = x.version(self.conn, draft)["offer_id"]
        self.assertEqual(x.save_offer(self.conn, self.rid(), {**self.TERMS, "buyer": "grocers"}, offer, by="model"), draft)
        mine = x.save_offer(self.conn, self.rid(), {**self.TERMS, "buyer": "butchers"}, offer)
        self.assertEqual([(v["id"], v["written_by"], v["buyer"]) for v in x.versions(self.conn, offer)],
                         [(draft, "model", "grocers"), (mine, "user", "butchers")])
        self.assertRefused("can't change it", x.save_offer, self.conn, self.rid(), {**self.TERMS, "buyer": "a model's idea"}, offer, by="model")

    def test_what_is_checked(self):
        self.assertRefused("a name", self.offer, title="  ")
        self.assertRefused("too long", self.offer, buyer="x" * 1001)
        self.assertRefused("more than zero", self.offer, fee_cents=0)
        self.assertRefused("no idea", self.offer, finding_id=999)
        for wrong in ({"sales": -1}, {"sales": 1.5}, {"minutes": {"selling": "2"}}, {"costs": {"selling": True}}):
            self.assertRefused("can't be right", self.offer, scenarios={"base": wrong})
        kept = x.version(self.conn, self.offer(scenarios={"base": {"sales": 0, "minutes": {"selling": 60, "travel": None, "magic": 5}, "x": 1}, "wild": {"sales": 9}}))
        self.assertEqual(json.loads(kept["scenarios"]), {"base": {"sales": 0, "minutes": {"selling": 60, "travel": None}}})

    def test_archiving(self):
        version = self.offer()
        offer, test = x.version(self.conn, version)["offer_id"], self.trial(version)
        self.assertRefused("still going on", x.archive_offer, self.conn, offer)
        x.begin_review(self.conn, test)
        x.close(self.conn, test, "stop", "Nobody needs it.")
        x.archive_offer(self.conn, offer)
        self.assertTrue(x.offer(self.conn, offer)["archived_at"])
        self.assertEqual(x.experiment(self.conn, test)["title"], "Monthly order check")
        x.archive_offer(self.conn, offer, False)
        self.assertIsNone(x.offer(self.conn, offer)["archived_at"])


class FromAnIdea(Record):
    def setUp(self):
        super().setUp()
        self.ids = self.old_database()
        self.upgrade()

    def test_the_test_keeps_what_it_started_with(self):
        test = self.trial(self.offer(finding_id=self.ids["strong"]))
        row = x.experiment(self.conn, test)
        context = json.loads(row["context"])
        self.assertEqual({k: context[k] for k in ("finding", "title", "status", "score", "fit", "vote", "generation")},
                         {"finding": self.ids["strong"], "title": "Idea strong", "status": "elite", "score": 7.1, "fit": 8.0, "vote": None, "generation": 3})
        self.assertEqual((context["place"], context["ideas"]), (4, 6))  # after the three marked ones
        self.assertEqual(json.loads(row["forecast"])["base"]["sales"], 1)
        before = self.sums(test), tuple(row)
        with self.conn:
            self.conn.execute("UPDATE findings SET status='merged', merged_into=?, score=2, data='{\"title\": \"Changed\"}' WHERE id=?",
                              (self.ids["early"], self.ids["strong"]))
        self.assertEqual((self.sums(test), tuple(x.experiment(self.conn, test))), before)

    def test_every_fate_of_an_idea(self):
        for n, name in enumerate(("merged", "declined", "retired", "original", "superseded", "dropped", "early", "unjudged")):
            with self.subTest(name):
                test = self.trial(self.offer(finding_id=self.ids[name]), second=True)
                context = json.loads(x.experiment(self.conn, test)["context"])
                self.assertEqual(context["title"], f"Idea {name}")
                self.assertEqual(context["place"] is None, name != "early")

    def test_an_offer_without_an_idea(self):
        self.assertIsNone(json.loads(x.experiment(self.conn, self.trial())["context"]))

    def test_the_search_does_not_touch_it(self):
        test = self.trial(self.offer(finding_id=self.ids["strong"]))
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM experiments JOIN offer_versions")]
        with self.conn:
            self.conn.execute("UPDATE findings SET score=1, stalled=9")
            evolver.take_place(self.conn, self.ids["strong"], 1, 1)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT * FROM experiments JOIN offer_versions")], before)
        self.assertEqual(x.experiment(self.conn, test)["status"], "active")


class Lifecycle(Record):
    def test_from_draft_to_closed(self):
        test = self.trial(start=False, next_action="", review_on=None)
        self.assertEqual(x.experiment(self.conn, test)["status"], "draft")
        version = x.experiment(self.conn, test)["version_id"]
        self.assertIsNone(x.version(self.conn, version)["frozen_at"])
        self.assertRefused("hasn't started", self.add, test, "time", category="selling", minutes=5)
        self.assertRefused("fill in what you do first, when you look back", x.save_experiment, self.conn, self.rid(), version, {
            **self.PLAN, "next_action": "", "review_on": None}, start=True, experiment=test)
        x.save_experiment(self.conn, self.rid(), version, self.PLAN, start=True, experiment=test)
        self.assertTrue(x.version(self.conn, version)["frozen_at"])
        self.assertRefused("has started", x.save_experiment, self.conn, self.rid(), version, self.PLAN, experiment=test)
        self.assertRefused("Start the review first", x.close, self.conn, test, "stop", "No.")
        x.begin_review(self.conn, test)
        self.assertRefused("Choose what", x.close, self.conn, test, "", "No.")
        self.assertRefused("Write down why", x.close, self.conn, test, "stop", " ")
        x.close(self.conn, test, "change_channel", "Nobody reads the forum.", "inaccessible_buyer")  # without a single sale
        row = x.experiment(self.conn, test)
        self.assertEqual((row["status"], row["decision"], row["obstacle"], row["closed_on"]), ("closed", "change_channel", "inaccessible_buyer", day(0)))
        changes = [line[-1]["category"] for line in x.timeline(self.conn, test)]
        self.assertEqual(Counter(changes), Counter(["started", "review", "closed"]))

    def test_an_offer_has_to_be_complete_before_a_test(self):
        for field, words in (("buyer", "who it is for"), ("deliverable", "what they get"), ("channel", "how you reach them"), ("fee_cents", "the price")):
            version = self.offer(**{field: None})
            self.assertRefused(words, self.trial, version)
            self.trial(version, start=False)  # but it can be planned

    def test_one_at_a_time(self):
        first = self.trial()
        refused = self.assertRefused("already testing “Monthly order check”", self.trial, self.offer())
        self.assertEqual(refused.asks, "second")
        second = self.trial(second=True)
        x.begin_review(self.conn, first)
        x.begin_review(self.conn, second)
        third = self.trial()  # the others are in review
        self.assertRefused("already testing", x.go_on, self.conn, first, day(5))
        x.go_on(self.conn, first, day(5), second=True)
        self.assertEqual([x.experiment(self.conn, t)["status"] for t in (first, second, third)], ["active", "review", "active"])

    def test_a_missed_review_changes_nothing_by_itself(self):
        test = self.trial(started_on=day(-20), review_on=day(-6))
        self.assertEqual(x.experiment(self.conn, test)["status"], "active")
        x.set_next(self.conn, test, "Call again", day(3))
        row = x.experiment(self.conn, test)
        self.assertEqual((row["next_action"], row["review_on"]), ("Call again", day(3)))
        self.assertIn(f"From {day(-6)} to {day(3)}", [line[-1]["note"] for line in x.timeline(self.conn, test)][0])

    def test_going_on_and_opening_again(self):
        test = self.trial()
        x.begin_review(self.conn, test)
        self.assertRefused("after today", x.go_on, self.conn, test, day(0))
        x.go_on(self.conn, test, day(7))
        x.begin_review(self.conn, test)
        x.close(self.conn, test, "stop", "By mistake.")
        self.assertRefused("closed", self.person, test)
        self.assertRefused("no next step", x.set_next, self.conn, test, "More", day(5))
        x.reopen(self.conn, test)
        self.assertEqual((x.experiment(self.conn, test)["status"], x.experiment(self.conn, test)["decision"]), ("review", None))
        self.assertIn("Stop: By mistake.", [line[-1]["note"] for line in x.timeline(self.conn, test)])
        self.person(test)

    def test_dates(self):
        version = self.offer()
        self.assertRefused("after the start", self.trial, version, started_on=day(-1), review_on=day(-1))
        self.assertRefused("in the future", self.trial, version, started_on=day(2), review_on=day(9))
        self.assertRefused("not a date", self.trial, version, review_on="next week")
        test = self.trial()
        self.assertRefused("in the future", self.add, test, "time", on=2, category="selling", minutes=5)
        self.add(test, "time", on=1, category="selling", minutes=5)  # it can be tomorrow already where the person is
        self.assertRefused("long before", self.add, test, "time", on=-365, category="selling", minutes=5)
        self.add(test, "time", on=-20, category="setup", minutes=5)  # prepared before the start

    def test_a_draft_can_be_put_away(self):
        x.archive_draft(self.conn, self.trial(start=False))
        self.assertRefused("has started", x.archive_draft, self.conn, self.trial())

    def test_a_plan_takes_another_version_only_when_told(self):
        first = self.offer()
        offer = x.version(self.conn, first)["offer_id"]
        self.trial(first)
        plan = self.trial(first, start=False)
        second = x.save_offer(self.conn, self.rid(), {**self.TERMS, "fee_cents": 70000}, offer)
        self.assertEqual(x.experiment(self.conn, plan)["version_id"], first)
        self.assertRefused("another offer", x.take_version, self.conn, plan, self.offer(title="Another"))
        self.assertRefused("no version of an offer", x.take_version, self.conn, plan, 99)
        self.assertRefused("keeps the version", x.take_version, self.conn, 1, second)
        for version in (second, second, first, second):  # back again is fine too
            x.take_version(self.conn, plan, version)
            self.assertEqual(x.experiment(self.conn, plan)["version_id"], version)
        self.assertEqual(x.experiment(self.conn, plan)["question"], self.PLAN["question"])  # the plan itself stays


class People(Record):
    def test_how_far_everyone_came(self):
        test = self.trial()
        quiet, talker, buyer, no, later, partner = (self.person(test, k, r) for k, r in (
            ("controller-1", "buyer"), ("controller-2", "buyer"), ("controller-3", "buyer"), ("controller-4", "buyer"), ("controller-5", "buyer"), ("office-1", "partner")))
        planned = self.person(test, "controller-6", contacted=None)
        friend = self.person(test, "friend-1", "introducer")
        self.add(test, "conversation", prospect=talker, topics=["incident"])
        self.add(test, "conversation", prospect=buyer, topics=list(x.TOPICS))
        self.add(test, "quote", prospect=buyer, amount_cents=65000)
        self.order(test, buyer)
        self.add(test, "quote", prospect=no, amount_cents=65000)
        self.add(test, "rejection", prospect=no, reason="free_substitute")
        self.add(test, "rejection", -4, prospect=later, reason="bad_timing")
        self.add(test, "conversation", -2, prospect=later, topics=["approver"])
        self.add(test, "introduction", prospect=friend)
        people = x.prospects(self.conn, test)
        self.assertEqual({p["id"]: p["stage"] for p in people}, {quiet: "contacted", talker: "talked", buyer: "ordered", no: "said_no", later: "talked",
                                                                 partner: "contacted", planned: "listed", friend: "contacted"})
        self.assertEqual(next(p for p in people if p["id"] == talker)["open_topics"], ["consequence", "approver"])
        self.assertEqual(x.funnel([p for p in people if p["role"] in x.PAYING]), {
            "listed": 7, "contacted": 6, "talked": 3, "qualified": 1, "quoted": 2, "ordered": 1, "no": 1, "reasons": Counter(["free_substitute"])})
        self.assertEqual([p["introduced"] for p in people if p["role"] == "introducer"], [1])
        self.assertEqual(x.actuals(self.conn, test)["approached"], 6)  # not the friend, and not the one who is only on the list

    def test_a_qualified_conversation_covers_three_things(self):
        test = self.trial()
        who = self.person(test)
        self.assertRefused("a recent time it went wrong", self.add, test, "qualified", prospect=who, topics=["incident", "approver"])
        half = self.add(test, "conversation", prospect=who, topics=["incident", "approver"])
        self.assertEqual(x.entry(self.conn, half)["category"], "incident approver")
        full = self.fix(half, prospect=who, topics=list(x.TOPICS))
        self.assertEqual(x.entry(self.conn, full)["kind"], "qualified")
        self.assertEqual(x.entry(self.conn, self.fix(full, kind="conversation", prospect=who))["kind"], "conversation")

    def test_a_correction_keeps_the_order_of_the_day(self):
        test = self.trial()
        who = self.person(test)
        no = self.add(test, "rejection", prospect=who, reason="bad_timing")
        self.add(test, "conversation", prospect=who)
        self.fix(no, prospect=who, reason="no_budget")
        self.assertEqual(x.prospects(self.conn, test)[0]["stage"], "talked")

    def test_labels(self):
        test = self.trial()
        self.assertEqual(self.conn.execute("SELECT buyer_key FROM prospects WHERE id=?", (self.person(test, " Controller  1 "),)).fetchone()[0], "controller-1")
        self.assertRefused("already in this test", self.person, test)
        self.assertRefused("a short label", self.person, test, "j.doe@bakery.example")
        other = self.trial(second=True)
        self.assertRefused("another test. Choose it from the list", self.person, other)
        who = self.person(other, known=True)
        self.assertEqual(x.prospects(self.conn, other)[0]["earlier"], [test])
        self.assertEqual(x.known_keys(self.conn), ["controller-1"])
        x.edit_prospect(self.conn, who, "controller-9", "partner", "  bakers'   FORUM ", "calls on Fridays")
        changed = x.prospects(self.conn, other)[0]
        self.assertEqual((changed["buyer_key"], changed["role"], changed["channel"], changed["note"]), ("controller-9", "partner", "Bakers' forum", "calls on Fridays"))
        self.assertEqual(self.assertRefused("same buyer", x.edit_prospect, self.conn, who, "controller-1", "buyer").asks, "same")
        x.edit_prospect(self.conn, who, "controller-1", "buyer", same=True)

    def test_repeat_orders_across_tests(self):
        one, two = self.trial(), self.trial(second=True)
        first = self.order(one, self.person(one))
        other = self.order(one, self.person(one, "controller-2"))
        who = self.person(two, "controller-7")
        again = self.order(two, who, on=-4)
        self.assertEqual([o["previous"] for o in x.orders(self.conn)], [None, None, None])
        x.edit_prospect(self.conn, who, "controller-1", "buyer", same=True)  # it turns out to be the same buyer
        self.assertEqual({o["id"]: o["previous"] for o in x.orders(self.conn)}, {first: None, other: None, again: first})
        self.add(one, "cancelled", order=first)
        self.assertEqual({o["id"]: o["previous"] for o in x.orders(self.conn)}, {first: None, other: None, again: None})
        self.assertEqual(self.one("SELECT COUNT(*) FROM orders WHERE buyer_key='controller-1'"), 2)

    def test_an_introducer_does_not_buy(self):
        test = self.trial()
        friend = self.person(test, "friend-1", "introducer")
        self.assertRefused("introduces buyers", self.order, test, friend)
        buyer = self.person(test)
        self.order(test, buyer)
        self.assertRefused("placed an order", x.edit_prospect, self.conn, buyer, "controller-1", "introducer")


class Entries(Record):
    def setUp(self):
        super().setUp()
        self.test = self.trial()
        self.who = self.person(self.test)
        self.ordered = self.order(self.test, self.who)

    def test_what_every_kind_needs(self):
        for words, kind, given in (
                ("Choose what happened", "sale", {}), ("Choose what happened", "change", {"category": "closed"}), ("Choose what happened", "withdrawn", {}),
                ("Choose what happened", "order", {"order": self.ordered, "amount_cents": 5}), ("Choose the order", "deposit", {"amount_cents": 5}),
                ("amount", "deposit", {"order": self.ordered}), ("more than zero", "deposit", {"order": self.ordered, "amount_cents": 0}),
                ("who this is about", "approach", {}), ("reason", "rejection", {"prospect": self.who}), ("reason", "rejection", {"prospect": self.who, "reason": "mood"}),
                ("what the reason was", "rejection", {"prospect": self.who, "reason": "other"}), ("how long", "time", {"category": "selling"}),
                ("how long", "time", {"category": "selling", "minutes": 0}), ("what it was for", "time", {"minutes": 5, "category": "overhead"}),
                ("what it was for", "cost", {"amount_cents": 5, "category": "travel"}), ("no order", "deposit", {"order": 99, "amount_cents": 5}),
                ("no contact", "approach", {"prospect": 99}), ("too long", "time", {"category": "selling", "minutes": 5, "note": "x" * 1001})):
            with self.subTest(kind=kind, given=given):
                self.assertRefused(words, self.add, self.test, kind, **given)

    def test_nothing_from_another_test(self):
        other = self.trial(second=True)
        self.assertRefused("another test", self.add, other, "deposit", order=self.ordered, amount_cents=5)
        self.assertRefused("another test", self.add, other, "time", prospect=self.who, category="selling", minutes=5)

    def test_time_on_an_order_belongs_to_its_buyer_too(self):
        row = x.entry(self.conn, self.add(self.test, "time", order=self.ordered, category="support", minutes=30))
        self.assertEqual((row["prospect_id"], row["order_id"]), (self.who, self.ordered))
        self.add(self.test, "cost", order=self.ordered, category="support", amount_cents=700)
        order = x.orders(self.conn, self.test)[0]
        self.assertEqual((order["minutes"], order["costs"]), (30, 700))

    def test_an_order_with_money_on_it_stays(self):
        made = x.orders(self.conn, self.test)[0]["entry_id"]
        deposit = self.add(self.test, "deposit", order=self.ordered, amount_cents=20000)
        hours = self.add(self.test, "time", order=self.ordered, category="delivery", minutes=90)
        refused = self.assertRefused("First move or withdraw", x.withdraw, self.conn, self.rid(), made)
        self.assertIn(f"deposit received €200 on {day(-3)}", str(refused))
        self.assertIn("time spent 1 h 30 min", str(refused))
        x.withdraw(self.conn, self.rid(), deposit)
        self.fix(hours, category="delivery", minutes=90)  # no longer on the order
        gone = x.withdraw(self.conn, self.rid(), made)
        self.assertEqual((x.orders(self.conn, self.test), x.actuals(self.conn, self.test)["sales"]), ([], 0))
        self.assertRefused("withdrawn", self.add, self.test, "deposit", order=self.ordered, amount_cents=5)
        self.fix(gone, amount_cents=60000, happened_on=day(-5))
        self.assertEqual(x.orders(self.conn, self.test)[0]["agreed"], 60000)

    def test_delivered_once(self):
        first = self.add(self.test, "delivered", -3, order=self.ordered)
        self.assertRefused(f"already marked as delivered, on {day(-3)}", self.add, self.test, "delivered", -2, order=self.ordered)
        self.fix(first, order=self.ordered, happened_on=day(-2))
        self.assertEqual(x.orders(self.conn, self.test)[0]["delivered"], [day(-2)])

    def test_kinds_that_may_become_another(self):
        deposit = self.add(self.test, "deposit", order=self.ordered, amount_cents=65000)
        self.assertEqual(x.entry(self.conn, self.fix(deposit, kind="full_payment", order=self.ordered, amount_cents=65000))["kind"], "full_payment")
        hours = self.add(self.test, "time", category="selling", minutes=5)
        for wanted in ("cost", "nonsense"):
            self.assertRefused("can't become", self.fix, hours, kind=wanted, category="selling", minutes=5, amount_cents=5)
        started = next(line[0]["id"] for line in x.timeline(self.conn, self.test) if line[0]["kind"] == "change")
        self.assertRefused("part of the history", self.fix, started)
        self.assertRefused("part of the history", x.withdraw, self.conn, self.rid(), started)
        self.assertRefused("no entry", self.fix, 999)

    def test_after_closing(self):
        x.begin_review(self.conn, self.test)
        x.close(self.conn, self.test, "stop", "Enough.")
        for kind, given in (("deposit", {"order": self.ordered, "amount_cents": 20000}), ("refund", {"order": self.ordered, "amount_cents": 20000}),
                            ("delivered", {"order": self.ordered}), ("time", {"category": "support", "minutes": 20}),
                            ("cost", {"category": "support", "amount_cents": 20}), ("confirmed", {})):
            self.add(self.test, kind, **given)
        self.assertRefused("closed", self.add, self.test, "quote", prospect=self.who, amount_cents=5)
        self.assertRefused("closed", self.order, self.test, self.who)


class Twice(Record):
    """A form that is sent twice is written down once."""

    def counts(self) -> list[int]:
        return [self.one(f"SELECT COUNT(*) FROM {t}") for t in ("offers", "offer_versions", "experiments", "prospects", "orders", "experiment_events")]

    def test_everything_that_makes_something(self):
        def twice(make):
            request = self.rid()
            first = make(request)
            before = self.counts()
            self.assertEqual(make(request), first)
            self.assertEqual(self.counts(), before)
            return first
        version = twice(lambda r: x.save_offer(self.conn, r, self.TERMS))
        offer = x.version(self.conn, version)["offer_id"]
        test = twice(lambda r: x.save_experiment(self.conn, r, version, self.PLAN, start=True))
        twice(lambda r: x.save_offer(self.conn, r, {**self.TERMS, "channel": "letters"}, offer))
        who = twice(lambda r: x.add_prospect(self.conn, r, test, "controller-1", "buyer", contacted_on=day(-1)))
        order = twice(lambda r: x.add_order(self.conn, r, test, who, 65000))
        paid = twice(lambda r: x.add_entry(self.conn, r, test, "deposit", order=order, amount_cents=20000))
        fixed = twice(lambda r: x.correct(self.conn, r, paid, order=order, amount_cents=25000))
        twice(lambda r: x.withdraw(self.conn, r, fixed))
        for change in (lambda: x.begin_review(self.conn, test), lambda: x.close(self.conn, test, "stop", "Done."), lambda: x.reopen(self.conn, test),
                       lambda: x.go_on(self.conn, test, day(9)), lambda: x.set_next(self.conn, test, "Rest", day(8))):
            change()
            before = self.counts()
            change()
            self.assertEqual(self.counts(), before)

    def test_a_double_click(self):
        test = self.trial()
        request, made, ready = self.rid(), [], threading.Barrier(8)

        def click():
            conn = evolver.db()
            ready.wait()
            try:
                made.append(x.add_entry(conn, request, test, "time", category="selling", minutes=30))
            finally:
                conn.close()
        threads = [threading.Thread(target=click) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(made), len(set(made))), (8, 1))
        self.assertEqual(x.actuals(self.conn, test)["minutes"], {"selling": 30})

    def test_two_corrections_at_the_same_time(self):
        test = self.trial()
        hours = self.add(test, "time", category="selling", minutes=30)
        results, ready = [], threading.Barrier(2)

        def change(minutes):
            conn = evolver.db()
            ready.wait()
            try:
                results.append(x.correct(conn, self.rid(), hours, category="selling", minutes=minutes))
            except x.Refused:
                results.append(None)
            finally:
                conn.close()
        threads = [threading.Thread(target=change, args=(m,)) for m in (40, 50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(None), 1)
        self.assertIn(x.actuals(self.conn, test)["minutes"]["selling"], (40, 50))

    def test_a_form_without_a_request(self):
        for request in ("", "short", "x" * 81, "with spaces and more", "long-enough-to-pass.but-no-checksum"):
            self.assertRefused("no longer valid", x.save_offer, self.conn, request, self.TERMS)

    def test_the_same_form_with_something_else_in_it(self):
        test, form = self.trial(), self.rid()
        first, second = f"{form}.{'a' * 16}", f"{form}.{'b' * 16}"
        made = x.add_entry(self.conn, first, test, "time", category="selling", minutes=30)
        self.assertEqual(x.add_entry(self.conn, first, test, "time", category="selling", minutes=30), made)
        self.assertRefused("You sent this form before", x.add_entry, self.conn, second, test, "time", category="selling", minutes=40)
        self.assertRefused("You sent this form before", x.correct, self.conn, second, made, category="selling", minutes=40)
        other = f"{form}0.{'b' * 16}"  # the id of another form that begins the same
        self.assertNotEqual(x.add_entry(self.conn, other, test, "time", category="selling", minutes=40), made)

    def test_offer_and_test_in_one_step(self):
        def both(plan):
            with x.transaction(self.conn):
                return x.save_experiment(self.conn, self.rid(), x.save_offer(self.conn, self.rid(), self.TERMS), plan, start=True)
        self.assertRefused("fill in", both, {**self.PLAN, "next_action": ""})  # then the offer isn't there either
        self.assertEqual(x.experiment(self.conn, both(self.PLAN))["status"], "active")


class Reading(unittest.TestCase):
    """What the person types."""

    def test_money(self):
        for text, cents in (("650", 65000), ("650.50", 65050), ("650,50", 65050), (" € 650 ", 65000), ("650€", 65000), ("0,5", 50), ("1250", 125000), ("", None)):
            self.assertEqual(x.read_money(text), cents, text)
        for text in ("1.250", "1,250", "1 250", "1'250", "1.250,50", "1,250.50", "12.345.678"):
            with self.assertRaisesRegex(x.Refused, "two ways"):
                x.read_money(text)
        for text in ("650.5050", "-5", "abc", "1e3", "٣", "6 50", "650.", "9" * 12):
            with self.assertRaisesRegex(x.Refused, "not an amount"):
                x.read_money(text)

    def test_hours_numbers_and_days(self):
        self.assertEqual([x.read_hours(t, "it") for t in ("2", "1.5", "1,5", "1:30", "0,1", "")], [120, 90, 90, 90, 6, None])
        self.assertEqual([x.read_count(t, "it") for t in ("0", "12", " ")], [0, 12, None])
        self.assertEqual([x.read_day(t, "it") for t in ("2027-02-28", "")], ["2027-02-28", None])
        for read, text in ((x.read_hours, "1:75"), (x.read_hours, "two"), (x.read_hours, "-1"), (x.read_count, "1.5"), (x.read_count, "-1"),
                           (x.read_day, "2027-02-30"), (x.read_day, "20270228"), (x.read_day, "28/02/2027")):
            with self.assertRaises(x.Refused, msg=text):
                read(text, "it")

    def test_writing_it_back(self):
        self.assertEqual([x.money(c) for c in (65000, 65050, -2000, 5, 0, 125000, None)], ["€650", "€650.50", "−€20", "€0.05", "€0", "€1250", "unknown"])
        self.assertEqual([x.duration(m) for m in (480, 90, 45, 0, -90, None)], ["8 h", "1 h 30 min", "45 min", "0 h", "−1 h 30 min", "unknown"])


if __name__ == "__main__":
    unittest.main()
