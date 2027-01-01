"""The admin pages for offers and tests, used the way a person does: open a page, fill in its form, send it."""

import datetime as dt
import json
import re
import unittest
from pathlib import Path

from support import Case, Site

import evolver
import experiments as x
import web
import web_experiments

TODAY = dt.date.today()
TABLES = ("offers", "offer_versions", "experiments", "prospects", "orders", "experiment_events", "findings", "settings")


def day(n: int) -> str:
    """The date n days from today."""
    return (TODAY + dt.timedelta(days=n)).isoformat()


class Pages(Case):
    """The admin pages with an invented offer, and short ways to fill in their forms."""

    OFFER = {"title": "Monthly order check", "buyer": "bakers with two shops", "trigger_event": "the month closes", "deliverable": "one month checked",
             "exclusions": "repairs", "channel": "Bakers' forum", "fee": "650", "turnaround": "five days", "approached": "10", "sales": "1",
             "days_to_payment": "10", "hours_selling": "3", "hours_delivery": "5", "costs_selling": "50", "sources": "https://forum.example/strong\na talk"}
    PLAN = {"question": "Will they pay for it?", "next_action": "Ask three bakers", "started_on": day(-10), "review_on": day(4), "limit_hours": "20",
            "limit_money": "100", "target": "60", "go": "two say yes", "stop": "nobody answers"}

    def setUp(self):
        super().setUp()
        self.site = self.enterContext(Site())

    def rows(self) -> dict:
        conn = evolver.db()
        try:
            return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in TABLES}
        finally:
            conn.close()

    def get(self, path: str):
        page = self.site.get(path)
        self.assertEqual(page.status, 200, path)
        return page

    def send(self, form, **values):
        """Send a form that should be accepted."""
        page = self.site.submit(form, **values)
        self.assertEqual(page.status, 200)
        self.assertNotIn('class="error"', page.text, page.location)
        self.assertIn('class="notice"', page.text)
        return page

    def refuse(self, words: str, form, **values):
        """Send a form that should be refused: nothing is written, and it comes back with what was typed and one message."""
        before = self.rows()
        page = self.site.submit(form, **values)
        self.assertEqual(self.rows(), before)
        self.assertEqual(page.status, 200)
        self.assertEqual(len(re.findall('class="error"', page.text)), 1, page.location)
        self.assertRegex(page.text, words)
        return page

    def offer(self, path: str = "/offers/new", **changes) -> int:
        page = self.send(self.get(path).form("/offers/save"), **{**self.OFFER, **changes})
        return int(re.fullmatch(r"/offer/(\d+)", page.location)[1])

    def trial(self, offer: int | None = None, then: str = "start", path: str = "", **changes) -> int:
        form = self.get(path or f"/offer/{offer or self.offer()}/test").form("/experiments/save")
        page = self.send(form, **{**self.PLAN, "then": then, **changes})
        return int(re.fullmatch(r"/experiment/(\d+)", page.location)[1])

    def log(self, test: int, kind: str, on: int = -3, **values):
        """Write down that something happened, on the page of the test."""
        return self.send(self.get(f"/experiment/{test}").form("/entries/add"), kind=kind, day=day(on), **values)

    def person(self, test: int, label: str = "controller-1", **values) -> str:
        """Contact someone new; returns their id, as the forms have it."""
        self.log(test, "approach", -9, label=label, **values)
        return str(self.one("SELECT id FROM prospects WHERE experiment_id=? AND buyer_key=?", test, label))

    def order(self, test: int, who: str | None = None, amount: str = "650") -> str:
        self.log(test, "order", -5, who=who or self.person(test), amount=amount)
        return str(self.one("SELECT MAX(id) FROM orders"))

    def entry(self, kind: str) -> int:
        """The id of the latest entry of this kind."""
        return self.one("SELECT MAX(id) FROM experiment_events WHERE kind=?", kind)

    def sums(self, test: int) -> tuple:
        r = x.result(self.conn, test)
        return r["receipts"], r["costs"], r["minutes"], r["per_hour"], r["surplus"]


class Walkthrough(Pages):
    """What the plan asks of the admin pages, from an idea to the comparison of two versions."""

    def test_from_an_idea_to_the_next_version(self):
        ids = self.old_database()
        self.upgrade()

        # An offer from the idea's test plan. Nothing is saved by looking.
        before = self.rows()
        idea = self.get(f"/finding/{ids['marked']}")
        self.assertIn(f"/offers/new?finding={ids['marked']}&plan=1", idea.text)
        form = self.get(f"/offers/new?finding={ids['marked']}&plan=1").form("/offers/save")
        self.assertEqual(self.rows(), before)
        self.assertEqual((form.fields["title"], form.fields["buyer"], form.fields["deliverable"], form.fields["channel"], form.fields["fee"]),
                         ("Idea marked", "bakers with two shops", "A monthly check of the orders.", "The bakers' forum", ""))
        page = self.send(form, **self.OFFER, then="test")
        self.assertEqual(page.location, "/offer/1/test")
        test = self.trial(path=page.location)
        self.assertIn("version 1", self.get("/").text)

        # Outreach that leads to nothing, and one buyer who orders.
        for n in (1, 2, 3):
            self.person(test, f"controller-{n}")
        people = {r["buyer_key"]: str(r["id"]) for r in self.conn.execute("SELECT id, buyer_key FROM prospects")}
        self.log(test, "rejection", who=people["controller-2"], reason="free_substitute")
        self.log(test, "conversation", who=people["controller-1"], topic_incident="1", topic_consequence="1", topic_approver="1")
        self.log(test, "quote", who=people["controller-1"], amount="650")
        order = self.order(test, people["controller-1"])
        self.log(test, "payment", order=order, payment="deposit", amount="200")
        self.log(test, "time", hours="2", minutes="", time_for="selling")
        self.log(test, "time", hours="7", minutes="30", time_for="delivery", about=f"o{order}")
        self.log(test, "cost", amount="50", cost_for="delivery", about=f"o{order}")
        self.log(test, "payment", order=order, payment="balance", amount="450")
        self.log(test, "delivered", order=order)
        self.assertEqual(self.sums(test), (65000, 5000, 570, 6316, 3000))
        page = self.get(f"/experiment/{test}")
        for text in ("3</span><span class=\"label\">contacted", "Something free does the job".lower(), "€650", "€63.16/hour"):
            self.assertIn(text, page.text)

        # Ten hours were eight: corrected twice, and both old versions stay to be seen.
        entry = self.entry("time")
        for hours, rest in (("9", "0"), ("8", "0")):
            form = self.get(f"/entry/{entry}").form("/entries/correct")
            page = self.send(form, hours=hours, minutes=rest)
            self.assertEqual(page.location, f"/experiment/{test}")
            entry = self.entry("time")
        self.assertEqual(self.sums(test)[2], 600)
        history = self.get(f"/entry/{entry}").text
        for text in ("7 h 30 min", "9 h", "8 h"):
            self.assertIn(text, history)

        # The buyer gets everything back: the costs and the hours stay.
        self.log(test, "refund", order=order, amount="650", on=-1)
        self.assertEqual(self.sums(test), (0, 5000, 600, -500, -65000))
        self.assertIn("€650 refunded", self.get(f"/experiment/{test}").text)

        # Look back, decide, and change the channel.
        page = self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        page = self.send(page.form("/experiments/close"), decision="change_channel", reason="The forum brings people who want it for free.", obstacle="free_substitute")
        self.assertIn("Make a version with another channel", page.text)
        page = self.send(self.get("/offer/1/edit").form("/offers/save"), channel="Calls to the association")
        self.assertIn("version 2", page.text.lower())
        self.assertEqual(self.one("SELECT channel FROM offer_versions WHERE revision=1"), "Bakers' forum")
        again = self.trial(1)
        self.person(again, "controller-9")

        # Both versions next to each other, with the channel marked as the one thing that changed.
        table = self.get("/offer/1").text.split("Versions side by side")[1]
        self.assertEqual(re.findall(r'<td class=changed>(.*?)</td>', table), ["<span class=lines>Calls to the association</span>"])
        self.assertIn("Bakers&#x27; forum", table)
        self.assertRegex(table, r"Buyers contacted</th><td>3</td><td>1</td>")
        self.assertRegex(table, r"Money received</th><td>€0</td><td>€0</td>")

    def test_a_plan_for_an_older_version_says_so(self):
        offer = self.offer()
        test = self.trial(offer)
        self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        page = self.send(self.get(f"/experiment/{test}").form("/experiments/close"), decision="repeat", reason="Too few people to tell.")
        again = f"/offer/{offer}/test?version=1"
        self.assertIn(f'href="{again}">Test the same version again', page.text)
        self.assertNotIn("the offer is now at version", self.get(again).text)
        plan = self.trial(path=again, then="save", question="Typed for the plan")
        self.assertNotIn("the offer is now at version", self.get(f"/experiment/{plan}").text)
        self.send(self.get(f"/offer/{offer}/edit").form("/offers/save"), deliverable="two months checked", fee="700", sales="2")

        # Both a saved plan and one that isn't saved yet show the old text, and that there is a newer one.
        for path in (f"/experiment/{plan}", again):
            page = self.get(path)
            self.assertIn("This plan is for version 1, and the offer is now at version 2.", page.text)
            self.assertIn("one month checked", page.text)
            self.assertNotIn("two months checked", page.text)
        self.assertIn(f'href="/offer/{offer}/test?version=2">Take version 2', page.text)
        page = self.get(f"/offer/{offer}/test?version=2")
        self.assertNotIn("the offer is now at version", page.text)

        page = self.send(self.get(f"/experiment/{plan}").form("/experiments/version"))
        self.assertEqual(page.location, f"/experiment/{plan}")
        self.assertIn("two months checked", page.text)
        self.assertNotIn("the offer is now at version", page.text)
        form = page.form("/experiments/save")
        self.assertEqual(form.fields["question"], "Typed for the plan")
        self.send(form, then="start")
        got = x.experiment(self.conn, plan)
        self.assertEqual((got["status"], got["revision"], got["fee_cents"], json.loads(got["forecast"])["base"]["sales"]), ("active", 2, 70000, 2))
        self.assertNotIn("/experiments/version", self.get(f"/experiment/{plan}").text)

    def test_testing_the_older_version_on_purpose(self):
        offer = self.offer()
        test = self.trial(offer)
        plan = self.trial(path=f"/offer/{offer}/test?version=1", then="save")
        self.send(self.get(f"/offer/{offer}/edit").form("/offers/save"), fee="700")
        self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        self.send(self.get(f"/experiment/{plan}").form("/experiments/save"), then="start")
        self.assertEqual(x.experiment(self.conn, plan)["revision"], 1)

    def test_closing_without_a_sale(self):
        test = self.trial()
        self.person(test)
        self.log(test, "time", hours="12", time_for="selling")
        self.log(test, "cost", amount="100", cost_for="selling")
        page = self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        page = self.send(page.form("/experiments/close"), decision="stop", reason="Nobody needs it.")
        self.assertIn("Stop", page.text)
        self.assertEqual(self.sums(test), (0, 10000, 720, -833, -82000))

    def test_money_after_closing(self):
        test = self.trial()
        order = self.order(test)
        self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        self.send(self.get(f"/experiment/{test}").form("/experiments/close"), decision="repeat", reason="It sells.")
        home = self.get("/").text
        self.assertIn("Still open from closed tests", home)
        self.assertIn("€650 still to come", home)
        form = self.get(f"/experiment/{test}").form("/entries/add")
        self.assertNotIn("who", form.choices)
        self.log(test, "payment", order=order, payment="full_payment", amount="650")
        self.log(test, "delivered", order=order)
        self.assertNotIn("Still open from closed tests", self.get("/").text)
        self.log(test, "refund", order=order, amount="100")
        self.assertEqual(self.sums(test)[0], 55000)

    def test_the_result_is_final_after_the_last_confirmation(self):
        test = self.trial()
        order = self.order(test)
        self.log(test, "payment", order=order, payment="full_payment", amount="650")
        self.log(test, "delivered", order=order)
        self.log(test, "time", hours="5", time_for="delivery")
        self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        page = self.get(f"/experiment/{test}")
        confirm = next(f for f in page.forms("/entries/add") if f.fields.get("kind") == "confirmed")
        page = self.send(confirm)
        self.assertIn("It earned at least what an hour should earn.", page.text)
        page = self.log(test, "time", hours="9", time_for="support")
        self.assertIn("This can still change", page.text)


class Twice(Pages):
    """A form that is sent twice counts once."""

    def twice(self, form, **values):
        """Both times the same answer, and the second time nothing is written."""
        fields = {k: v for k, v in {**form.fields, **values}.items() if v is not None}
        first = self.site.post(form.action, fields)
        self.assertNotIn('class="error"', self.site.get(first.location).text)
        after = self.rows()
        second = self.site.post(form.action, fields)
        self.assertEqual((first.status, second.status, second.location), (303, 303, first.location), form.action)
        self.assertNotIn('class="error"', self.site.get(second.location).text, form.action)
        self.assertEqual(self.rows(), after, form.action)
        return first.location

    def test_every_form_that_makes_something(self):
        place = self.twice(self.get("/offers/new").form("/offers/save"), **self.OFFER, then="test")
        place = self.twice(self.get(place).form("/experiments/save"), **self.PLAN, then="save")
        place = self.twice(self.get(place).form("/experiments/save"), **self.PLAN, then="start")
        self.assertEqual(place, "/experiment/1")

        def form():
            return self.get(place).form("/entries/add")
        self.twice(self.get(f"{place}/people").form("/prospects/add"), label="controller-7")
        self.twice(form(), kind="approach", label="controller-1", day=day(-3))
        self.twice(form(), kind="order", label="controller-2", who="", amount="650", day=day(-3))  # someone new, who orders at once
        self.twice(form(), kind="order", who="2", amount="300", day=day(-3))
        self.twice(form(), kind="payment", order="1", payment="deposit", amount="200", day=day(-3))
        self.twice(form(), kind="time", hours="2", time_for="selling", day=day(-3))
        self.twice(form(), kind="cost", amount="12,50", cost_for="selling", day=day(-3))
        self.twice(form(), kind="refund", order="1", amount="50", day=day(-3))
        self.twice(form(), kind="delivered", order="1", day=day(-3))
        self.twice(form(), kind="conversation", who="2", topic_incident="1", day=day(-3))
        self.twice(self.get(f"/entry/{self.entry('time')}").form("/entries/correct"), hours="3")
        self.twice(self.get(f"/entry/{self.entry('cost')}").form("/entries/withdraw"), note="Typed by mistake")
        self.twice(self.get(place).form("/experiments/next"), next_action="Call them")
        self.twice(self.get(place).form("/experiments/review"))
        self.twice(self.get(place).form("/experiments/continue"), review_on=day(9))
        self.twice(self.get(place).form("/experiments/review"))
        self.twice(next(f for f in self.get(place).forms("/entries/add") if f.fields.get("kind") == "confirmed"))
        self.twice(self.get(place).form("/experiments/close"), decision="stop", reason="Enough")
        self.twice(self.get("/offer/1/edit").form("/offers/save"), fee="700")
        self.twice(self.get("/offer/1").form("/offers/archive"))
        self.twice(self.get(place).form("/experiments/reopen"))
        counts = [self.one(f"SELECT COUNT(*) FROM {t}") for t in ("offers", "offer_versions", "experiments", "prospects", "orders")]
        self.assertEqual(counts, [1, 2, 1, 3, 2])

    def test_going_back_and_changing_the_form(self):
        test = self.trial()
        form = self.get(f"/experiment/{test}").form("/entries/add")
        self.send(form, kind="time", hours="2", time_for="selling")
        page = self.refuse("You sent this form before", form, kind="time", hours="3", time_for="selling")
        again = page.form("/entries/add")
        self.assertEqual((again.fields["kind"], again.fields["hours"]), ("time", "3"))
        self.send(again)
        self.assertEqual(self.sums(test)[2], 300)

    def test_a_plan_that_is_saved_and_then_started_with_the_same_form(self):
        form = self.get(f"/offer/{self.offer()}/test").form("/experiments/save")
        self.send(form, **self.PLAN, then="save")
        self.send(form, **self.PLAN, then="start")
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT id, status FROM experiments")], [(1, "active")])


class Refusals(Pages):
    def test_what_was_typed_comes_back(self):
        typed = {**self.OFFER, "fee": "1.250", "title": "Typed <b>title</b>"}
        page = self.refuse("can be read in two ways", self.get("/offers/new").form("/offers/save"), **typed)
        form = page.form("/offers/save")
        self.assertEqual({k: form.fields[k] for k in typed}, typed)
        self.assertNotIn('class="error"', self.get("/offers/new").text)  # only once
        self.assertEqual(self.get("/offers/new").form("/offers/save").fields["title"], "")
        self.send(form, fee="1250")
        self.assertEqual(self.one("SELECT fee_cents FROM offer_versions"), 125000)

    def test_it_comes_back_where_it_was_sent(self):
        test = self.trial()
        who = self.person(test)
        order = self.order(test, who)
        for path, action, words, values in (
                ("/", "/entries/add", "Fill in how long", {"kind": "time", "time_for": "selling", "note": "typed"}),
                (f"/experiment/{test}", "/entries/add", "Choose who", {"kind": "conversation", "who": "", "note": "typed"}),
                (f"/experiment/{test}", "/entries/add", "not both", {"kind": "approach", "who": who, "label": "controller-5", "note": "typed"}),
                (f"/experiment/{test}", "/entries/add", "for an order of €650", {"kind": "payment", "order": order, "payment": "deposit", "amount": "651", "note": "typed"}),
                (f"/experiment/{test}", "/entries/add", "in the future", {"kind": "time", "hours": "1", "time_for": "selling", "day": day(3), "note": "typed"}),
                (f"/experiment/{test}/people", "/prospects/add", "short label", {"label": "John Baker!", "note": "typed"}),
                (f"/contact/{who}", "/prospects/edit", "buyer or a partner", {"role": "introducer", "note": "typed"}),
                (f"/entry/{self.entry('order')}", "/entries/correct", "not an amount", {"amount": "lots", "note": "typed"})):
            with self.subTest(path=path, words=words):
                page = self.refuse(words, self.get(path).form(action), **values)
                self.assertEqual(page.location, f"{path}#sent")
                form = page.form(action)
                self.assertEqual({k: form.fields[k] for k in values}, values)
                self.assertEqual(page.text.count('id="sent"'), 1)

    def test_a_second_test_needs_the_box(self):
        self.trial()
        form = self.get(f"/offer/{self.offer(title='Another')}/test").form("/experiments/save")
        self.assertNotIn('name="second"', self.get("/offer/2/test").text)
        page = self.refuse("You are already testing “Monthly order check”", form, **self.PLAN, then="start")
        self.assertIn('name="second"', page.text)
        self.send(page.form("/experiments/save"), then="start", second="1")
        self.assertEqual(self.one("SELECT COUNT(*) FROM experiments WHERE status='active'"), 2)
        home = self.get("/")
        self.assertEqual(len(home.forms("/entries/add")), 2)
        page = self.refuse("Fill in how long", home.forms("/entries/add")[1], kind="time", time_for="selling")
        self.assertEqual([bool(f.fields.get("kind") == "time" and f.fields["time_for"]) for f in page.forms("/entries/add")], [False, True])

    def test_an_incomplete_offer_cannot_be_tested(self):
        offer = self.offer(fee="", channel="")
        page = self.get(f"/offer/{offer}")
        self.assertIn("how you reach them, the price", page.text)
        page = self.site.submit(self.get(f"/offer/{offer}/test").form("/experiments/save"), **self.PLAN, then="start")
        self.assertIn("The offer doesn&#x27;t say", page.text)
        self.assertEqual(self.one("SELECT COUNT(*) FROM experiments"), 0)

    def test_an_old_version_of_an_entry(self):
        test = self.trial()
        self.log(test, "time", hours="2", time_for="selling")
        old = self.entry("time")
        form = self.get(f"/entry/{old}").form("/entries/correct")
        self.send(self.get(f"/entry/{old}").form("/entries/correct"), hours="3")
        self.refuse("corrected in the meantime", form, hours="4")
        self.assertEqual(self.sums(test)[2], 180)

    def test_a_form_that_is_too_long(self):
        form = self.get("/offers/new").form("/offers/save")
        longest = {**self.OFFER, **{k: "é" * n for k, n in x.LENGTHS.items() if k in form.fields}, "sources": "é" * 6000}
        for size in (web.MOST_FORM + 1, web.MOST_FORM * 5):
            reply = self.site.post("/offers/save", {**form.fields, **self.OFFER, "deliverable": "x" * size})
            self.assertEqual(reply.status, 413)
            self.assertIn("Nothing was saved", reply.text)
        self.assertEqual(self.one("SELECT COUNT(*) FROM offers"), 0)
        longest["sources"] = "\n".join(["é" * 190] * 30)
        self.send(form, **longest)
        self.assertEqual(len(self.one("SELECT deliverable FROM offer_versions")), x.LENGTHS["deliverable"])

    def test_numbers_that_are_no_numbers(self):
        for path in ("/offer/9", "/offer/9/edit", "/offer/9/test", "/experiment/9", "/experiment/9/people", "/entry/9", "/contact/9", "/offers/new?finding=9", "/offers/new?finding=%C2%B2",
                     "/offers/new?finding=99999999999999999999",
                     "/offer/x", "/offer/1/people", "/experiment/1/edit", "/entry/1/edit", "/experiment/99999999999999999999"):
            self.assertEqual(self.site.get(path).status, 404, path)
        request = {"request": "invented-request-0001", "back": "experiments"}
        for action in web_experiments.ACTIONS:
            for form in (request, {**request, "offer": "9", "experiment": "9", "entry": "9", "contact": "9", "version": "9", "title": "T"}, {**request, "experiment": "1; DROP"}, {}):
                before = self.rows()
                reply = self.site.post(action, {**form, "back": "//elsewhere.example"} if form else form)
                self.assertEqual(reply.status, 303, (action, form))
                self.assertRegex(reply.location, r"^/(experiments|offer|experiment|entry|contact)?")
                self.assertNotIn("elsewhere", reply.location)
                self.assertEqual(self.rows(), before, (action, form))


class Safety(Pages):
    def test_who_may_send_forms(self):
        test = self.trial()
        forms = {"/entries/add": {**self.get(f"/experiment/{test}").form("/entries/add").fields, "kind": "time", "hours": "2", "time_for": "selling"},
                 "/offers/save": {**self.get("/offers/new").form("/offers/save").fields, **self.OFFER}}
        before = self.rows()
        for action in web_experiments.ACTIONS:
            form = forms.get(action, {"experiment": str(test), "offer": "1"})
            self.assertEqual(self.site.post(action, form, origin="https://elsewhere.example").status, 403, action)
            self.assertEqual(self.site.post(action, form, origin=None).status, 403, action)
            self.assertEqual(self.site.post(action, form, login=False).location, "/login", action)
        self.assertEqual(self.rows(), before)
        for path in ("/experiments", "/offers/new", "/offer/1", "/offer/1/edit", f"/experiment/{test}", f"/experiment/{test}/people", "/entry/1", "/contact/1"):
            self.assertEqual(self.site.get(path, login=False).location, "/login", path)

    def test_html_in_every_text_field(self):
        evil = '"><script>alert(1)</script><img src=x onerror=alert(2)>\'&amp;'
        texts = ("title", "buyer", "trigger_event", "deliverable", "exclusions", "channel", "turnaround")
        offer = self.offer(**dict.fromkeys(texts, evil), sources=f"{evil}\njavascript:alert(3)\nhttps://forum.example/{evil}")
        test = self.trial(offer, question=evil, next_action=evil, go=evil, stop=evil)
        who = self.person(test, channel=evil, note=evil)
        self.send(self.get(f"/contact/{who}").form("/prospects/edit"), note=evil)
        order = self.order(test, who)
        self.log(test, "payment", order=order, payment="deposit", amount="200", note=evil)
        self.log(test, "rejection", who=who, reason="other", note=evil)
        self.log(test, "cost", amount="20", cost_for="selling", note=evil)
        self.send(self.get(f"/entry/{self.entry('cost')}").form("/entries/withdraw"), note=evil)
        self.send(self.get(f"/experiment/{test}").form("/experiments/next"), next_action=evil)
        self.send(self.get(f"/offer/{offer}/edit").form("/offers/save"), deliverable=evil + " again")
        draft = self.trial(offer, then="save", question=evil)

        def look(*more):
            entries = [f"/entry/{r[0]}" for r in self.conn.execute("SELECT id FROM experiment_events WHERE kind != 'change'")]
            for path in ("/", "/experiments", f"/offer/{offer}", f"/offer/{offer}/edit", f"/offer/{offer}/test", f"/offer/{offer}/test?version=1", f"/experiment/{test}",
                         f"/experiment/{test}?log={evil}&who={evil}&order={evil}".replace(" ", "+"), f"/experiment/{draft}", f"/experiment/{test}/people", f"/contact/{who}", *entries, *more):
                page = self.get(path)
                self.assertNotRegex(page.text, r"<script|<img|href=\"javascript", path)
                self.assertNotIn(" style=", page.text, path)
        look()
        self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
        look()
        self.send(self.get(f"/experiment/{test}").form("/experiments/close"), decision="change_offer", reason=evil)
        look()
        self.assertEqual(self.one("SELECT title FROM offers"), evil)  # kept as it was typed
        # Also when a form is refused and comes back.
        page = self.refuse("is not a number of hours", self.get("/offers/new").form("/offers/save"), **dict.fromkeys(texts, evil), fee=evil, hours_selling=evil)
        self.assertNotRegex(page.text, r"<script|<img")

    def test_an_idea_with_html_in_it(self):
        ids = self.old_database()
        evil = "<script>alert(1)</script>"
        with self.conn:
            self.conn.execute("UPDATE findings SET data=?, plan=? WHERE id=?", (
                json.dumps({"title": evil, "customer": evil, "service_idea": evil}),
                json.dumps({**json.loads(self.conn.execute("SELECT plan FROM findings WHERE id=?", (ids["marked"],)).fetchone()[0]), "offer": evil, "price": evil, "go": evil,
                            "stop": evil, "first_customers": [{"where": evil, "how": evil, "url": f"https://x.example/{evil}"}]}), ids["marked"]))
        self.upgrade()
        for path in (f"/finding/{ids['marked']}", f"/offers/new?finding={ids['marked']}", f"/offers/new?finding={ids['marked']}&plan=1"):
            self.assertNotIn("<script", self.get(path).text, path)
        offer = self.offer(f"/offers/new?finding={ids['marked']}&plan=1")
        test = self.trial(offer, path=f"/offer/{offer}/test?plan=1")
        for path in (f"/offer/{offer}", f"/offer/{offer}/test?plan=1", f"/experiment/{test}"):
            self.assertNotIn("<script", self.get(path).text, path)


class WithTheSearch(Pages):
    """Offers and tests next to the search for ideas: neither gets in the way of the other."""

    def test_in_every_state_of_the_search(self):
        until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)).isoformat()
        for n, (phase, paused) in enumerate((("waiting for Claude login", False), ("paused", True), ("usage limit reached", False), ("error: something broke", False)), 1):
            with self.subTest(phase=phase):
                evolver.STATE.update(phase=phase, until=until)
                evolver.save_settings(self.conn, {"paused": paused})
                test = self.trial(self.offer())
                order = self.order(test, self.person(test, f"controller-{n}"))
                self.log(test, "payment", order=order, payment="deposit", amount="200")
                home = self.get("/").text
                self.assertIn(phase, home)
                self.assertLess(home.index("What happened?"), home.index(phase))
                self.send(self.get(f"/experiment/{test}").form("/experiments/review"))
                self.send(self.get(f"/experiment/{test}").form("/experiments/close"), decision="stop", reason="Enough")
        self.assertEqual(self.one("SELECT COUNT(*) FROM calls"), 0)

    def test_a_form_on_the_dashboard_is_not_wiped(self):
        reload = 'http-equiv="refresh"'
        self.assertIn(reload, self.get("/").text)
        offer = self.offer()
        draft = self.trial(offer, then="save")
        self.assertIn(reload, self.get("/").text)
        self.send(self.get(f"/experiment/{draft}").form("/experiments/save"), **self.PLAN, then="start")
        home = self.get("/")
        self.assertNotIn(reload, home.text)
        page = self.send(home.form("/entries/add"), kind="time", hours="1", time_for="selling", day=day(-1))
        self.assertEqual(page.location, "/")
        self.send(self.get(f"/experiment/{draft}").form("/experiments/review"))
        self.assertIn(reload, self.get("/").text)

    def test_a_review_that_is_late_is_only_a_reminder(self):
        test = self.trial(started_on=day(-20), review_on=day(-2))
        before = self.rows()
        self.assertIn("It is time to look back", self.get("/").text)
        self.assertIn("2 days ago", self.get(f"/experiment/{test}").text)
        self.assertEqual(self.rows(), before)

    def test_looking_changes_nothing(self):
        ids = self.old_database()
        self.upgrade()
        offer = self.offer(f"/offers/new?finding={ids['strong']}")
        test = self.trial(offer)
        order = self.order(test)
        before = self.rows()
        for path in ("/", "/experiments", f"/finding/{ids['strong']}", f"/offer/{offer}", f"/offer/{offer}/edit", f"/offer/{offer}/test?plan=1", f"/experiment/{test}",
                     f"/experiment/{test}?log=payment&order={order}", f"/experiment/{test}/people", f"/entry/{self.entry('order')}", "/contact/1", "/offers/new?plan=1"):
            self.get(path)
        self.assertEqual(self.rows(), before)

    def test_what_happens_to_the_idea_later(self):
        ids = self.old_database()
        self.upgrade()
        idea = ids["strong"]
        offer = self.offer(f"/offers/new?finding={idea}")
        test = self.trial(offer)
        kept = self.conn.execute("SELECT * FROM offer_versions").fetchall()
        for status, column, value, words in (("merged", "merged_into", ids["marked"], f"now part of #{ids['marked']}"), ("declined", "vote", -1, "not for you"),
                                             ("retired", "reshape", "retired", "retired"), ("reshaped", "reshape", str(ids["rewritten"]), f"rewritten as #{ids['rewritten']}")):
            with self.subTest(status=status):
                with self.conn:
                    self.conn.execute(f"UPDATE findings SET status=?, {column}=?, data=? WHERE id=?",
                                      (status, value, json.dumps({"title": f"Changed by {status}", "customer": "someone else"}), idea))
                for path in (f"/offer/{offer}", f"/experiment/{test}"):
                    page = self.get(path)
                    self.assertIn(words, page.text)
                    self.assertIn("bakers with two shops", page.text)
                self.assertIn("Idea strong", self.get(f"/experiment/{test}").text)  # as it was when the test began
                self.assertIn(f"/offer/{offer}", self.get(f"/finding/{idea}").text)
                self.log(test, "time", hours="1", time_for="selling")
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT * FROM offer_versions")], [tuple(r) for r in kept])


class Looks(Pages):
    def test_the_form_opens_on_what_the_link_says(self):
        test = self.trial()
        self.assertEqual(self.get(f"/experiment/{test}").form("/entries/add").fields["kind"], "approach")
        who = self.person(test)
        order = self.order(test, who)
        self.assertEqual(self.get(f"/experiment/{test}").form("/entries/add").fields["kind"], "time")
        form = self.get(f"/experiment/{test}?log=payment&order={order}").form("/entries/add")
        self.assertEqual((form.fields["kind"], form.fields["order"], form.fields["day"]), ("payment", order, x.today()))
        form = self.get(f"/experiment/{test}?log=conversation&who={who}").form("/entries/add")
        self.assertEqual((form.fields["kind"], form.fields["who"]), ("conversation", who))

    def test_the_style_shows_the_fields_of_each_kind(self):
        """style.css repeats FIELDS, because the pages have no scripts."""
        css = (Path(web.STATIC) / "style.css").read_text()
        shown = {kind: set(re.findall(r"\.f-(\w+)", fields)) for kind, fields in
                 re.findall(r"\.log:has\(\[value=(\w+)\]:checked\) (:is\([^)]*\)|\.f-\w+)", css)}
        self.assertEqual(shown, {kind: set(fields) for kind, fields in web_experiments.FIELDS.items()})
        self.assertEqual({k for _, kinds in web_experiments.HAPPENED for k, _ in kinds}, set(web_experiments.FIELDS))

    def test_amounts_and_hours_go_back_into_the_form_as_they_were(self):
        offer = self.offer(fee="650,50", hours_selling="1:30", costs_selling="0", costs_delivery="12.05")
        fields = self.get(f"/offer/{offer}/edit").form("/offers/save").fields
        self.assertEqual({k: fields[k] for k in ("fee", "hours_selling", "hours_delivery", "costs_selling", "costs_delivery", "costs_support", "sources")},
                         {"fee": "650.50", "hours_selling": "1:30", "hours_delivery": "5", "costs_selling": "0", "costs_delivery": "12.05", "costs_support": "0",
                          "sources": self.OFFER["sources"]})
        before = self.rows()
        self.send(self.get(f"/offer/{offer}/edit").form("/offers/save"))
        self.assertEqual(self.rows(), before)

    def test_an_estimate_that_is_left_out_is_unknown(self):
        offer = self.offer(**{k: "" for k in self.OFFER if k.startswith(("hours_", "costs_")) or k in ("approached", "sales", "days_to_payment")})
        self.assertNotIn("What you expect", self.get(f"/offer/{offer}").text)
        test = self.trial(offer)
        self.assertIn("You wrote down no estimate", self.get(f"/experiment/{test}").text)
        again = self.offer(costs_selling="", title="Without costs")
        self.assertIn("unknown", self.get(f"/offer/{again}").text)


if __name__ == "__main__":
    unittest.main()
