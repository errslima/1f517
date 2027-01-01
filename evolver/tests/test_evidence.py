"""Evidence: where a quote was found, what it proves, who is behind it, and what becomes of an idea that it contradicts."""

import datetime as dt
import json
import re
import subprocess
import unittest
from unittest import mock

from support import Case, Site, fake_claude, fake_pages, listed

import evidence
import evolver
import personal
import webtools

LIMIT = evolver.UsageLimit("you hit your limit", dt.datetime(2027, 1, 1, 15, tzinfo=dt.timezone.utc))
SELLER = "Our full set-up of your till administration costs € 900, one-off."
JOB = "We are looking for a freelancer to match our till with the bank every month. Budget: € 1.200 per month."
COVERED = "Support told me this is part of the subscription: they fix the difference for you within a day."


class EvidenceCase(Case):
    """Ideas and quotes to start from. All of it is invented."""

    def idea(self, title: str = "Till check", score: float = 7.0, quotes: list | None = None, **more) -> int:
        """An idea in the pool. `quotes` came with it: (address, text)."""
        checked = [{"url": url, "quote": quote, "status": "verified", "year": 2026, "matched": "page"} for url, quote in quotes or []]
        values = {"generation": 1, "parents": "[]", "status": "elite", "score": score, "peak": score, "history": json.dumps([[1, score]]), "stalled": 1,
                  "data": json.dumps({"title": title, "customer": "bakers", "pain": "the till is never right", "service_idea": "a monthly check"}),
                  "dossier": json.dumps({"missing": "a budget"}), "industry": "Bakeries", "customer_type": "Shop owners", "region": "Ireland", "english": 1,
                  "quotes_total": len(checked), "quotes_verified": len(checked), "verification": json.dumps(checked), "created_at": evolver.now_iso(), **more}
        with self.conn:
            return self.conn.execute(f"INSERT INTO findings ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values())).lastrowid

    def quote(self, idea: int, text: str, **more) -> int:
        values = {"idea": idea, "url": "https://forum.example/a", "quote": text, "year": 2026, "matched": "page", "generation": 2, **more}
        with self.conn:
            return self.conn.execute(f"INSERT INTO evidence ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values())).lastrowid

    def row(self, quote: int):
        return self.conn.execute("SELECT * FROM evidence WHERE id=?", (quote,)).fetchone()

    def finding(self, idea: int):
        return self.conn.execute("SELECT * FROM findings WHERE id=?", (idea,)).fetchone()

    def sort(self, answers: dict[str, dict], generation: int = 2) -> list:
        """Sort the new quotes with these answers, by the text of the quote; the others get none. Returns the calls."""
        with fake_claude({"triage": answering(answers)}) as calls:
            evidence.sort_new(self.conn, generation)
        return calls

    def review(self, answer, generation: int = 2, **answers) -> list:
        """Collect, sort and review. `answer` is a function of an idea as the review sees it. Returns the ideas reviewed."""
        seen = []

        def dossier(prompt):
            ideas = listed(prompt, "## Ideas to review")
            seen.extend(ideas)
            return {"results": [{"id": i["id"], "score": i["score"], "reason": "Reviewed."} | answer(i) for i in ideas]}
        with fake_claude({"triage": answering(answers), "dossier": dossier}):
            evolver.review_dossiers(self.conn, generation)
        return seen


def answering(answers: dict[str, dict]):
    """Triage that knows these quotes; `answers` may name them by their first words."""
    def reply(prompt):
        return {"results": [{"id": q["id"], "speaker": "customer", "kind": "complaint", **answer} for idea in listed(prompt, "## Ideas (")
                            for q in idea["quotes"] for start, answer in answers.items() if q["quote"].startswith(start.replace("_", " "))]}
    return reply


class WhereItWasFound(EvidenceCase):
    PAGE, CLOSED = "https://forum.example/a", "https://closed.example/b"
    SAID, EXCERPT = "We pay someone to fix the till every month.", "Nobody here can repair a till like that."

    def seen(self) -> dict:
        return {webtools.page_key(self.CLOSED): ([self.EXCERPT], "2026-11-02")}

    def test_the_check_says_where(self):
        with fake_pages({self.PAGE: self.SAID}):
            page, excerpt, invented = evolver.verify_evidence(
                [{"url": self.PAGE, "quote": self.SAID}, {"url": self.CLOSED, "quote": self.EXCERPT}, {"url": self.PAGE, "quote": "Nobody said this on that page."}],
                {}, seen=self.seen())
        self.assertEqual((page["status"], page["matched"]), ("verified", "page"))
        self.assertEqual((excerpt["status"], excerpt["matched"], excerpt["year"]), ("verified", "search_excerpt", 2026))
        self.assertEqual(invented, {"url": self.PAGE, "quote": "Nobody said this on that page.", "status": "unverified"})

    def test_an_excerpt_keeps_its_label_when_the_site_opens_up(self):
        """It goes along from the worker to the idea it is merged into and to a rewritten version, and it stays when the
        same quote is later found on the page itself."""
        idea = self.idea()
        with fake_pages({}):
            checked = evolver.verify_evidence([{"url": self.CLOSED, "quote": self.EXCERPT}], {}, seen=self.seen())
        self.idea("The same again", status="merged", merged_into=idea, quotes_verified=1, verification=json.dumps(checked))
        evolver.collect_evidence(self.conn)
        (quote,) = self.conn.execute("SELECT * FROM evidence WHERE idea=?", (idea,)).fetchall()
        self.assertEqual(quote["matched"], "search_excerpt")

        with fake_pages({self.CLOSED: self.EXCERPT}):  # the site can be read now, and another worker finds the same quote there
            again = evolver.verify_evidence([{"url": self.CLOSED, "quote": self.EXCERPT}], {})
        self.assertEqual(again[0]["matched"], "page")
        self.idea("And again", status="merged", merged_into=idea, quotes_verified=1, verification=json.dumps(again))
        evolver.collect_evidence(self.conn)
        (quote,) = self.conn.execute("SELECT * FROM evidence WHERE idea=?", (idea,)).fetchall()
        self.assertEqual(quote["matched"], "search_excerpt")

        other = self.quote(idea, "The old one never worked for us either.", verdict="gap")
        with self.conn:
            self.conn.execute("UPDATE evidence SET verdict='need' WHERE id=?", (quote["id"],))
            evolver.apply_reshape(self.conn, self.finding(idea), {
                "action": "rewrite", "title": "New", "service_idea": "Something else", "need": [quote["id"]], "gap": [other]}, 2)
        new = int(self.finding(idea)["reshape"])
        self.assertEqual(json.loads(self.finding(new)["verification"])[0]["matched"], "search_excerpt")
        self.assertEqual({r["matched"] for r in self.conn.execute("SELECT matched FROM evidence WHERE idea=? AND url=?", (new, self.CLOSED))}, {"search_excerpt"})
        with mock.patch.object(webtools, "is_unreadable", lambda host: False), Site() as site:
            self.assertIn("found in the text of a search result", site.get(f"/finding/{new}").text)

    def test_old_quotes_say_that_it_was_not_recorded(self):
        ids = self.old_database()
        self.upgrade()
        self.assertIsNone(self.one("SELECT matched FROM evidence WHERE id=?", ids["filed_quote"]))
        with Site() as site:
            page = site.get(f"/finding/{ids['strong']}").text
        self.assertIn("where it was found was not recorded", page)
        self.assertNotIn("✓ found on the page", page)


class Checks(unittest.TestCase):
    """What code makes of a model's answer about a quote."""

    def facts(self, quote: str, year: int | None = None, **answer) -> dict | None:
        return evidence.facts({"shows": "payment", "speaker": "customer", "kind": "budget", **answer}, {"quote": quote, "year": year, "who": None})

    def test_a_sellers_price_is_a_listed_price(self):
        got = self.facts(SELLER, speaker="seller", kind="list_price", amount_from=900, amount_to=900, currency="EUR", unit="project")
        self.assertEqual((got["kind"], got["amount_from"], got["amount_to"], got["currency"], got["unit"]), ("list_price", 900, 900, "EUR", "project"))
        for claimed in ("purchase", "budget", "would_pay"):  # "our client paid € 900": a seller can't speak for a buyer
            self.assertEqual(self.facts(SELLER, speaker="seller", kind=claimed)["kind"], "unknown")
        self.assertEqual(self.facts("Ask us for our rates.", speaker="seller", kind="list_price")["kind"], "unknown")

    def test_an_amount_that_is_not_in_the_quote_is_unknown(self):
        nothing = {"amount_from": None, "amount_to": None, "currency": None, "unit": None}
        for low, high in ((900, 900), (1.2, 1.2), (120, 120), (1200, 1500), (None, 900), ("a lot", None), (True, True), (-1200, None), ([1200], None), (float("nan"), None)):
            with self.subTest(low=low, high=high):
                got = self.facts(JOB, amount_from=low, amount_to=high, currency="EUR", unit="month")
                self.assertEqual({k: got[k] for k in nothing}, nothing)
        self.assertEqual(self.facts("I would pay good money for this.", kind="would_pay", currency="EUR", unit="month")["currency"], None)

    def test_separators_make_no_difference(self):
        for quote in ("€ 1.200 a month", "EUR 1,200.00", "1 200 €", "1\u202f200 €", "€1200,-", "€1.2k", "1'200 euro", "1200EUR/month"):
            with self.subTest(quote=quote):
                self.assertEqual(self.facts(quote, amount_from=1200, amount_to=1200, currency="EUR")["amount_from"], 1200)
        self.assertEqual(self.facts("€0.055 per word", amount_from=0.055, amount_to=0.055, currency="EUR", unit="item")["amount_from"], 0.055)
        self.assertEqual(self.facts("€1.250,50", amount_from="1250.50")["amount_from"], 1250.5)
        for quote, amount in (("€1.2 million", 1_200_000), ("1,5 mln euro", 1_500_000), ("2 miljoen", 2_000_000)):
            self.assertEqual(self.facts(quote, amount_from=amount)["amount_from"], amount)
            self.assertIsNone(self.facts(quote, amount_from=amount / 1e6)["amount_from"])
        self.assertIsNone(self.facts("€5m", amount_from=5)["amount_from"])
        self.assertIsNone(self.facts("They take 30% of it", amount_from=30)["amount_from"])

    def test_the_currency_has_to_be_in_the_quote_too(self):
        for quote, code, kept in (("$50 an hour", "USD", "USD"), ("$50 an hour", "AUD", "AUD"), ("$50 an hour", "EUR", None), ("50 an hour", "EUR", None),
                                  ("500 kr.", "SEK", "SEK"), ("500 zł", "PLN", "PLN"), ("I try 50", "TRY", None), ("50 euros", "euro", None), ("50 AED", "AED", "AED")):
            with self.subTest(quote=quote, code=code):
                amount = 500 if "500" in quote else 50
                got = self.facts(quote, amount_from=amount, amount_to=amount, currency=code)
                self.assertEqual((got["amount_from"], got["currency"]), (amount, kept))

    def test_dates_need_support_and_cannot_be_in_the_future(self):
        for value, year, kept in (("2026-11-12", 2026, "2026-11-12"), ("2026-11-13", 2026, "2026-11"), ("2026", 2026, "2026"), ("2025-03", 2026, None),
                                  ("2026-11-12", None, None), ("2026-13-45", 2026, "2026"), ("2099-01", 2099, None), ("last week", 2026, None), (None, 2026, None), (7, 2026, None)):
            with self.subTest(value=value, year=year):
                self.assertEqual(self.facts("Posted on 12 November.", year, date=value)["dated"], kept)
        self.assertEqual(self.facts("Posted 3 May 2025", None, date="2025-05-03")["dated"], "2025-05-03")

    def test_only_listed_values_get_through(self):
        got = self.facts(JOB, speaker="boss", kind="deposit", market="unknown", task=" match  the till ", who="N/A", serious=True)
        self.assertEqual((got["speaker"], got["kind"], got["market"], got["task"], got["who"], got["serious"]), ("unknown", "unknown", None, "match the till", None, 0))
        self.assertEqual(self.facts(JOB, shows="against", serious=True)["serious"], 1)
        self.assertEqual(self.facts(JOB, shows="against", serious="yes")["serious"], 0)
        for broken in (None, "need", [], {}, {"shows": "sale"}, {"shows": None}):
            self.assertIsNone(evidence.facts(broken, {"quote": JOB, "year": None, "who": None}))

    def test_a_claim_needs_quotes_with_the_same_sums(self):
        quotes = [SELLER, JOB]
        for claim in ("One seller asks €900 and a bakery budgets €1,200 a month.", "A bakery budgets €1.200 a month.", "Two posts since 2024 want 12 hours a month done.",
                      "€900 and 3 other offers"):
            self.assertEqual(evidence.supported(claim, quotes), claim)
        for claim in ("They pay €950.", "Together about €2,100.", "Between €900 and €1,500."):
            self.assertEqual(evidence.supported(claim, quotes), "unknown")
        self.assertEqual(evidence.supported("They pay well.", []), "unknown")
        self.assertEqual(evidence.supported("", quotes), "unknown")


class Sorting(EvidenceCase):
    def test_it_changes_no_score_and_no_counter(self):
        idea = self.idea(quotes=[("https://forum.example/1", "The till is off by a few euros every single week.")], stalled=1, reviewed_gen=1)
        self.quote(idea, SELLER, triage="pending")
        before = {k: self.finding(idea)[k] for k in ("score", "peak", "history", "stalled", "reviewed_gen", "reason", "dossier", "status", "recheck", "reshape")}
        evolver.collect_evidence(self.conn)
        self.sort({"The till": {"shows": "need"}, "Our": {"shows": "payment", "speaker": "seller", "kind": "list_price"}})
        self.assertEqual(self.one("SELECT COUNT(*) FROM evidence WHERE triage='done'"), 2)
        self.assertEqual({k: self.finding(idea)[k] for k in before}, before)

    def test_own_quotes_are_filed_and_later_ones_wait_for_a_review(self):
        idea = self.idea(quotes=[("https://forum.example/1", "The till is off by a few euros every single week."), ("https://forum.example/2", SELLER)])
        later = self.quote(idea, JOB, triage="pending")
        evolver.collect_evidence(self.conn)
        self.sort({"The till": {"shows": "need"}, "Our": {"shows": "payment", "speaker": "seller", "kind": "list_price", "amount_from": 900, "amount_to": 900, "currency": "EUR"},
                   "We are": {"shows": "payment", "kind": "budget"}})
        self.assertEqual({r["quote"][:8]: r["verdict"] for r in evolver.dossier_rows(self.conn, idea)}, {"The till": "need", "Our full": "payment"})
        self.assertEqual((self.row(later)["verdict"], self.row(later)["suggests"]), ("new", "payment"))
        counts = evidence.tally(self.conn.execute("SELECT * FROM evidence WHERE idea=?", (idea,)).fetchall())
        self.assertEqual((counts["list_price"], counts["budget"], counts["purchase"], counts["waiting"]), ((1, 0), (0, 0), (0, 0), 1))
        self.assertEqual((counts["pages"], counts["unsorted"]), (2, 0))  # the quote that waits is on a third page

    def test_a_listed_price_shows_as_one(self):
        idea = self.idea(quotes=[("https://shop.example/prices", SELLER)])
        evolver.collect_evidence(self.conn)
        self.sort({"Our": {"shows": "payment", "speaker": "seller", "kind": "list_price", "amount_from": 900, "amount_to": 900, "currency": "EUR", "unit": "project"}})
        with self.conn:
            self.conn.execute("INSERT INTO generations (id, started_at) VALUES (2, '2027-01-01')")
        evolver.write_digest(self.conn)
        digest = (self.data / "digest.md").read_text()
        self.assertIn("1 listed price, no budgets, no purchases", digest)
        self.assertIn("payment, listed price, EUR 900 per project (2026)", digest)
        with Site() as site:
            page, ideas = site.get(f"/finding/{idea}").text, site.get("/ideas").text
        self.assertIn("Listed prices: what sellers ask, not what anyone paid", page)
        self.assertIn("<strong>EUR 900 per project</strong>", page)
        self.assertNotIn("Paid for outside work", page)
        self.assertIn("1 listed price<br>no budgets<br>no purchases", ideas)

    def test_two_copies_of_a_job_are_one_budget(self):
        idea = self.idea(quotes=[("https://jobs.example/1", JOB), ("https://mirror.example/job-1", JOB.replace("€ 1.200", "€1.200").upper()),
                                 ("https://third.example/x", "We are looking for a freelancer to match our till with the bank every month.")])
        evolver.collect_evidence(self.conn)
        job = {"shows": "payment", "kind": "budget", "different": True}  # also when the model takes them for different buyers
        self.sort({"We are": job, "WE ARE": job})
        rows = evolver.dossier_rows(self.conn, idea)
        self.assertEqual({r["party"] for r in rows}, {rows[0]["id"]})
        self.assertEqual(evidence.tally(rows)["budget"], (1, 0))
        self.assertEqual(evidence.tally(rows)["pages"], 3)

    def test_buyers_are_counted_once_and_doubt_is_shown(self):
        idea = self.idea()
        ids = [self.quote(idea, text, url=f"https://jobs.example/{n}", verdict="payment", triage="pending", weighed=1) for n, text in enumerate((
            "Bakery Alder needs help with the till.", "Bakery Alder pays €50 an hour.", "Someone to check a till, please.", "Café Birch wants its till checked."))]
        self.sort({"Bakery Alder needs": {"shows": "payment", "kind": "budget"}, "Bakery Alder pays": {"shows": "payment", "kind": "budget", "same_as": ids[0]},
                   "Someone": {"shows": "payment", "kind": "budget"}, "Café": {"shows": "payment", "kind": "budget", "different": True}})
        rows = evolver.dossier_rows(self.conn, idea)
        self.assertEqual([r["party"] for r in rows], [ids[0], ids[0], ids[2], ids[3]])
        self.assertEqual(evidence.tally(rows)["budget"], (2, 1))
        self.assertIn("2 budgets (1 more, perhaps from the same buyer)", evidence.in_words(evidence.tally(rows)))
        with Site() as site:
            items = site.get(f"/finding/{idea}").text.split('<li class="verified" id="q')[1:5]
        self.assertEqual(["perhaps from a buyer" in i for i in items], [False, False, True, False])
        self.assertIn(f'href="#q{ids[0]}">same buyer or job as this quote', items[1])

    def test_nothing_is_called_absent_while_quotes_wait(self):
        idea = self.idea(quotes=[("https://jobs.example/1", JOB), ("https://shop.example/prices", SELLER)], stalled=0)
        with fake_claude({"triage": evolver.ClaudeError("overloaded"), "fit": {"results": []}}):
            evolver.collect_evidence(self.conn)
            evidence.sort_new(self.conn, 2)
        with Site() as site:
            for path in ("/", "/ideas", f"/finding/{idea}"):
                page = site.get(path).text
                self.assertIn("2 quotes waiting", page, path)
                self.assertNotIn("0 pages", page, path)
                self.assertNotIn("no budgets", page, path)
        self.assertEqual(evidence.counts_of(self.conn, idea)["budget"], (0, 0))
        # Once some are filed, the rest is named behind the counts: for the person, the planner and the digest.
        self.quote(idea, "The till is never right.", verdict="need", triage="done", kind="complaint")
        told = "no listed prices, no budgets, no purchases, 2 quotes waiting"
        self.assertEqual(evolver.dossier_summary(self.conn, self.finding(idea))["dossier"]["money"], told)
        evolver.write_digest(self.conn)
        self.assertIn(f"**Evidence:** 1 page; {told}\n", (self.data / "digest.md").read_text())
        with Site() as site:
            self.assertIn(f"1 page; {told}<", site.get(f"/finding/{idea}").text)

    def test_what_was_not_sorted_is_named_behind_the_counts(self):
        idea = self.idea()
        self.quote(idea, JOB, verdict="payment", triage="done", kind="budget", party=1)
        self.quote(idea, SELLER, verdict="payment")
        self.assertEqual(evidence.summary(evidence.counts_of(self.conn, idea)), "1 page; no listed prices, 1 budget, no purchases, 1 quote not sorted yet")

    def test_a_waiting_price_does_not_read_as_a_payment(self):
        idea = self.idea()
        seems = {"list_price": "seems to be a listed price", "budget": "seems to be a budget for outside work", "purchase": "seems to be a purchase",
                 "would_pay": "seems to say that they would pay", "vacancy": "seems to be a job on the payroll", "unknown": "seems to be about money, but shows no payment"}
        for kind in seems:
            self.quote(idea, f"{kind}: € 900", triage="done", suggests="payment", kind=kind, amount_from=900, amount_to=900, currency="EUR")
        with Site() as site:
            page = site.get(f"/finding/{idea}").text
        for kind, words in seems.items():
            item = page[page.index(f"{kind}: € 900"):]
            self.assertIn(words, item[:item.index("</li>")])

    def test_the_first_of_a_kind_always_counts(self):
        """The model has nothing to compare the first quote with, so it doesn't say that it is from someone else."""
        for said, expected in (((None,), (1, 0)), ((None, True, True), (3, 0)), ((None, True, 1), (2, 0)), ((None, True, None), (2, 1)), ((None, None), (1, 1)),
                               ((None, 0), (1, 0)), ((True, None), (1, 1)), ((None, None, True), (2, 1))):
            with self.subTest(said=said):
                idea = self.idea()
                ids = [self.quote(idea, f"Shop {n} wants help.", triage="pending", verdict="payment", weighed=1) for n in range(len(said))]
                self.sort({f"Shop {n}": {"shows": "payment", "kind": "budget", **({"different": True} if s is True else {} if s is None else {"same_as": ids[s]})}
                           for n, s in enumerate(said)})
                rows = self.conn.execute("SELECT * FROM evidence WHERE idea=?", (idea,)).fetchall()
                self.assertEqual(evidence.tally(rows[::-1])["budget"], expected)

    def test_short_texts_and_strange_links_join_nobody(self):
        idea, other = self.idea(), self.idea("Another")
        foreign = self.quote(other, "A quote of another idea.", triage="done")
        a, b = (self.quote(idea, "€50 per hour", url=f"https://shop.example/{n}", triage="pending") for n in (1, 2))
        c = self.quote(idea, "Nobody knows who said this.", triage="pending")
        self.sort({"€50": {"shows": "payment", "speaker": "seller", "kind": "list_price", "same_as": foreign, "different": True},
                   "Nobody": {"shows": "need", "same_as": c}})
        self.assertEqual([self.row(i)["party"] for i in (a, b, c)], [a, b, c])
        self.assertIsNone(self.row(foreign)["party"])

    def test_a_merged_findings_quotes_are_sorted(self):
        idea = self.idea(score=7.5)
        finding = self.idea("The same", status="merged", merged_into=idea, quotes=[("https://forum.example/m", JOB)])
        evolver.collect_evidence(self.conn)
        self.sort({"We are": {"shows": "payment", "kind": "budget", "amount_from": 1200, "amount_to": 1200, "currency": "EUR", "unit": "month"}})
        (row,) = self.conn.execute("SELECT * FROM evidence WHERE source_finding=?", (finding,)).fetchall()
        self.assertEqual((row["idea"], row["triage"], row["kind"], row["amount_from"], row["verdict"]), (idea, "done", "budget", 1200, "new"))

    def test_a_quote_that_fails_stays_pending_but_not_forever(self):
        idea = self.idea(quotes=[("https://forum.example/1", "The till is off by a few euros every single week.")])
        evolver.collect_evidence(self.conn)
        later = self.quote(idea, JOB, triage="pending", shows="payment")
        for attempt, reply in enumerate((evolver.ClaudeError("timed out"), "no JSON at all", {"results": "none"}), 1):
            self.assertEqual(self.one("SELECT COUNT(*) FROM evidence WHERE triage='pending'"), 2)
            self.assertEqual(evidence.backlog(self.conn)["new"], 2)
            with fake_claude({"triage": reply}) as calls:
                evidence.sort_new(self.conn, attempt)
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.one("SELECT COUNT(*) FROM evidence WHERE triage='failed' AND tries=3"), 2)
        self.assertEqual([(r["verdict"], r["kind"]) for r in evolver.dossier_rows(self.conn, idea)], [("need", None)])  # its own quote still counts
        self.assertEqual(self.row(later)["verdict"], "new")
        with fake_claude({}) as calls:
            evidence.sort_new(self.conn, 4)
        self.assertEqual(calls, [])
        with Site() as site:
            self.assertIn("could not be sorted", site.get(f"/finding/{idea}").text)

    def test_what_the_judge_cited_is_used_when_sorting_fails(self):
        row = {"verification": json.dumps([{"url": "u", "quote": "a", "status": "verified"}, {"url": "u", "quote": "b", "status": "unverified"},
                                           {"url": "u", "quote": "c", "status": "verified", "as": "against"}])}
        cited = json.loads(evidence.cited_quotes(row["verification"], {"payment": [1, 2, 9, 0, "1"], "gap": [1, 3]}))
        self.assertEqual([q.get("as") for q in cited], ["payment", None, "against"])
        self.assertEqual(json.loads(evidence.cited_quotes(row["verification"], {"payment": 1})), json.loads(row["verification"]))
        idea = self.idea(quotes=[("https://forum.example/1", JOB)])
        with self.conn:
            self.conn.execute("UPDATE findings SET verification=? WHERE id=?", (evidence.cited_quotes(self.finding(idea)["verification"], {"payment": [1]}), idea))
        evolver.collect_evidence(self.conn)
        for generation in range(3):
            with fake_claude({"triage": evolver.ClaudeError("down")}):
                evidence.sort_new(self.conn, generation)
        self.assertEqual([(r["verdict"], r["triage"]) for r in evolver.dossier_rows(self.conn, idea)], [("payment", "failed")])

    def test_the_usage_limit_halfway_loses_nothing(self):
        idea = self.idea()
        for n in range(evidence.TRIAGE_QUOTES + 5):
            self.quote(idea, f"The till of shop number {n} is never right.", triage="pending")
        asked = []

        def triage(prompt):
            asked.append([q["id"] for i in listed(prompt, "## Ideas (") for q in i["quotes"]])
            return LIMIT if len(asked) == 2 else answering({"The till": {"shows": "need"}})(prompt)
        with fake_claude({"triage": triage}):
            with self.assertRaises(evolver.UsageLimit):
                evidence.sort_new(self.conn, 2)
            self.assertEqual(self.one("SELECT COUNT(*) FROM evidence WHERE triage='done'"), evidence.TRIAGE_QUOTES)
            self.assertEqual(self.one("SELECT SUM(tries) FROM evidence"), 0)
            evidence.sort_new(self.conn, 2)
        self.assertEqual(self.one("SELECT COUNT(*) FROM evidence WHERE triage='done'"), evidence.TRIAGE_QUOTES + 5)
        self.assertEqual(asked[1], asked[2])

    def test_a_call_that_the_plan_refuses_costs_no_attempt(self):
        """The Claude program's own words for a reached limit, all the way to the quotes."""
        self.quote(self.idea(), "The till is never right.", triage="pending")
        answer = json.dumps({"subtype": "success", "is_error": True, "result": "You've hit your 5-hour limit · resets 6:10pm (UTC)"})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, answer, "")):
            for _ in range(evidence.TRIES):
                with self.assertRaises(evolver.UsageLimit):
                    evidence.sort_new(self.conn, 2)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT triage, tries FROM evidence")], [("pending", 0)])

    def test_no_more_than_six_calls_per_generation(self):
        for n in range(8):
            idea = self.idea(f"Idea {n}")
            for m in range(evidence.TRIAGE_QUOTES):
                self.quote(idea, f"The till of shop {n}-{m} is never right.", triage="pending")
        self.assertEqual(len(self.sort({"The till": {"shows": "need"}})), evidence.TRIAGE_CALLS)
        self.assertEqual(evidence.backlog(self.conn)["new"], 2 * evidence.TRIAGE_QUOTES)
        self.assertEqual(len(self.sort({"The till": {"shows": "need"}}, generation=3)), 2)

    def test_what_a_worker_says_about_paying_needs_a_quote(self):
        pages = {"https://jobs.example/1": JOB}

        def worker(claim, **more):
            answer = {"findings": [{"title": "Till check", "willingness_to_pay": claim, "evidence": [
                {"url": "https://jobs.example/1", "quote": JOB, "by": "a bakery in Leuven"}, {"url": "https://jobs.example/1", "quote": "They pay € 5.000 a month here."}], **more}]}
            with fake_claude({"worker": answer}), fake_pages(pages):
                _, ((finding, checked),), _ = evolver.run_worker("the brief")
            self.assertNotIn("payment_quotes", finding)
            self.assertEqual(checked[0]["by"], "a bakery in Leuven")
            return finding["willingness_to_pay"]
        self.assertEqual(worker("A bakery budgets €1,200 a month", payment_quotes=[1]), "A bakery budgets €1,200 a month")
        for claim, cited in (("A bakery budgets €1,500 a month", [1]), ("They pay €5,000 a month", [2]), ("They pay well", []), ("They pay well", "all"), ("They pay", [7])):
            self.assertEqual(worker(claim, payment_quotes=cited), "unknown")
        self.assertEqual(worker("They pay well"), "unknown")


class Reviewing(EvidenceCase):
    def test_evidence_against_a_resting_strong_idea_is_reviewed(self):
        """A new source says that support covers the service. One stray quote on a strong idea at rest used to wait forever."""
        idea = self.idea(score=7.0, stalled=1)
        quote = self.quote(idea, COVERED, triage="pending")
        self.assertTrue(evolver.resting(self.finding(idea), 1))
        seen = self.review(lambda i: {"score": 4.9, "against": [quote], "hold": {"why": "Support fixes it for free.", "quotes": [quote]}},
                           Support={"shows": "against", "serious": True, "why": "Support does this for free."})
        self.assertEqual([i["id"] for i in seen], [idea])
        self.assertEqual(seen[0]["on_hold"], "Support does this for free.")
        self.assertEqual((seen[0]["new_evidence"][0]["id"], seen[0]["new_evidence"][0]["offered_as"]), (quote, "against"))
        self.assertEqual((self.row(quote)["verdict"], self.row(quote)["weighed"]), ("against", 2))
        self.assertEqual(self.finding(idea)["status"], "dropped")

    def test_other_stray_quotes_on_a_strong_idea_still_wait(self):
        idea = self.idea(score=7.0)
        self.quote(idea, "My till is off too.", triage="pending")
        self.assertEqual(self.review(lambda i: {}, My_till={"shows": "need"}), [])
        self.assertEqual(json.loads(self.finding(idea)["history"]), [[1, 7.0]])

    def test_an_ideas_own_quotes_are_no_reason_for_a_review(self):
        self.idea(score=5.5, quotes=[(f"https://forum.example/{n}", f"The weather in town {n} was fine.") for n in range(5)])
        self.assertEqual(self.review(lambda i: {}, The_weather={"shows": "no"}), [])

    def test_the_priority_lane_is_limited_and_takes_the_most_urgent_first(self):
        doubted = self.idea("Doubted", score=5.1)
        flagged = self.quote(doubted, "An old quote that is filed.", verdict="need", triage="done", suggests="need", weighed=1)
        budgets = [self.quote(self.idea(f"Budget {n}", score=7.0 + n / 10), JOB, triage="done", suggests="payment", kind="budget") for n in range(6)]
        against = self.quote(self.idea("Contradicted"), "I'm happy with my bookkeeper.", triage="done", suggests="against", kind="complaint")
        paid = self.quote(self.idea("Paid"), "We paid €300 for it.", triage="done", suggests="payment", kind="purchase")
        held = self.idea("Held", hold=json.dumps({"why": "It is free.", "quotes": [1], "by": "triage", "since": evolver.now_iso()}))
        evidence.flag(self.conn, flagged)
        order = evidence.priority(self.conn)
        self.assertEqual(order[:4], [doubted, held, self.row(paid)["idea"], self.row(against)["idea"]])
        self.assertEqual(order[4:], [self.row(q)["idea"] for q in budgets])
        self.assertEqual(evidence.backlog(self.conn)["reviews"], 10)
        seen = self.review(lambda i: {"hold": None, "payment": [q["id"] for q in i["new_evidence"]], "need": [q["id"] for q in i["filed_evidence"]]}, An_old={"shows": "need"})
        self.assertEqual(len(seen), evidence.PRIORITY_IDEAS)
        self.assertEqual(evidence.priority(self.conn), order[evidence.PRIORITY_IDEAS:])

    def test_an_incomplete_answer_does_not_empty_a_dossier(self):
        idea = self.idea(score=6.0)
        filed = self.quote(idea, "The till is never right, and nobody knows why.", verdict="need", triage="done")
        new = [self.quote(idea, f"Someone in town {n} complains about the till.", url=f"https://forum.example/{n}", triage="done", suggests="need", kind="complaint") for n in range(4)]
        foreign = self.quote(self.idea("Another", score=7.0), "A quote of another idea.", verdict="need", triage="done")
        self.review(lambda i: {"need": [new[0], foreign, 9999, "x", None], "no": [new[1], filed]})
        self.assertEqual([self.row(q)["verdict"] for q in [filed, *new, foreign]], ["need", "need", "no", "new", "new", "need"])
        self.assertEqual(self.row(foreign)["weighed"], None)
        self.quote(idea, "One more complaint about a till.", triage="done", suggests="need", kind="complaint")  # three new ones again
        self.review(lambda i: {}, generation=3)
        self.assertEqual([self.row(q)["verdict"] for q in [filed, *new]], ["need", "need", "no", "skipped", "skipped"])  # left out twice

    def test_a_failed_review_keeps_the_quotes(self):
        idea = self.idea(score=7.0)
        quote = self.quote(idea, COVERED, triage="done", suggests="against", kind="complaint")
        with fake_claude({"dossier": {"results": []}}) as calls:
            evolver.review_dossiers(self.conn, 2)
            self.assertEqual((len(calls), self.row(quote)["verdict"]), (2, "new"))
            evolver.review_dossiers(self.conn, 3)
            self.assertEqual((len(calls), self.row(quote)["verdict"]), (4, "skipped"))
            evolver.review_dossiers(self.conn, 4)
            self.assertEqual(len(calls), 4)

    def test_notes_need_quotes_that_bear_them_out(self):
        idea = self.idea(score=6.0, dossier=json.dumps({"missing": "a budget", "payment": "They pay a lot.", "competitors": "None."}))
        job = self.quote(idea, JOB, triage="done", suggests="payment", kind="budget", url="https://jobs.example/1")
        seller = self.quote(idea, SELLER, verdict="payment", triage="done", kind="list_price")
        self.review(lambda i: {"payment": [job], "payment_note": "A bakery budgets €1,500 a month.", "payment_quotes": [job], "competitors": "Zeta is hated.", "competitor_quotes": [9999]})
        notes = json.loads(self.finding(idea)["dossier"])
        self.assertEqual((notes["payment"], notes["competitors"]), ("They pay a lot.", "None."))  # what was there stays
        with Site() as site:
            self.assertIn("from before quotes were sorted, not checked against them yet", site.get(f"/finding/{idea}").text)

        evidence.flag(self.conn, job)
        self.review(lambda i: {"payment": [job], "payment_note": "A bakery budgets €1,200 a month; a seller asks €900.", "payment_quotes": [job, seller, job],
                               "competitors": ""}, generation=3, We_are={"shows": "payment", "kind": "budget"})
        notes = json.loads(self.finding(idea)["dossier"])
        self.assertEqual((notes["payment_quotes"], notes["payment_from"], notes["competitors"]), ([job, seller], 3, ""))
        with Site() as site:
            page = site.get(f"/finding/{idea}").text
        self.assertIn(f'href="#q{seller}"', page)
        self.assertNotIn("not checked against them yet", page)

        evidence.flag(self.conn, job)
        self.review(lambda i: {"payment": [job]}, generation=4, We_are={"shows": "payment", "kind": "budget"})
        with Site() as site:
            self.assertIn("from the review in generation 3; newer evidence may say otherwise", site.get(f"/finding/{idea}").text)

    def test_a_rewritten_idea_takes_what_is_known_along(self):
        idea = self.idea(score=5.5)
        a = self.quote(idea, JOB, url="https://jobs.example/1", verdict="payment", triage="done", kind="budget", amount_from=1200, amount_to=1200, currency="EUR", unit="month", who="a bakery")
        b = self.quote(idea, JOB[:80], url="https://mirror.example/1", verdict="payment", triage="done", kind="budget")
        c = self.quote(idea, COVERED, url="https://forum.example/c", verdict="against", triage="pending")
        with self.conn:
            self.conn.execute("UPDATE evidence SET party=? WHERE id IN (?, ?)", (a, a, b))
            evolver.apply_reshape(self.conn, self.finding(idea), {"action": "rewrite", "title": "New", "service_idea": "Else", "payment": [a, b], "against": [c],
                                                                  "willingness_to_pay": "A bakery budgets €1,300 a month."}, 2)
        new = self.finding(int(self.finding(idea)["reshape"]))
        self.assertEqual(json.loads(new["data"])["willingness_to_pay"], "unknown")
        rows = self.conn.execute("SELECT * FROM evidence WHERE idea=? ORDER BY id", (new["id"],)).fetchall()
        self.assertEqual([(r["verdict"], r["kind"], r["amount_from"], r["who"], r["triage"]) for r in rows],
                         [("payment", "budget", 1200, "a bakery", "done"), ("payment", "budget", None, None, "done"), ("against", None, None, None, "pending")])
        self.assertEqual([r["party"] for r in rows], [rows[0]["id"], rows[0]["id"], None])
        self.assertEqual(evidence.tally(rows)["budget"], (1, 0))


class Holds(EvidenceCase):
    def held(self, **more) -> tuple[int, int]:
        """An idea that triage has just put on hold, and the quote that did it."""
        idea = self.idea(**more)
        quote = self.quote(idea, COVERED, triage="pending")
        self.sort({"Support": {"shows": "against", "serious": True, "why": "Support does this <for free>."}})
        return idea, quote

    def test_triage_puts_an_idea_on_hold_and_every_page_says_so(self):
        idea, quote = self.held()
        self.assertEqual(evidence.on_hold(self.finding(idea)), "Support does this <for free>.")
        self.assertEqual(evidence.backlog(self.conn)["held"], 1)
        with self.conn:
            self.conn.execute("INSERT INTO generations (id, started_at) VALUES (2, '2027-01-01')")
        evolver.write_digest(self.conn)
        self.assertIn("**On hold:** Support does this", (self.data / "digest.md").read_text())
        with Site() as site:
            page, ideas = site.get(f"/finding/{idea}").text, site.get("/ideas").text
        self.assertIn("Support does this &lt;for free&gt;.", page)
        self.assertIn(f'href="#q{quote}"', page)
        self.assertIn("On hold: Support does this &lt;for free&gt;.", ideas)

    def test_a_mild_contradiction_is_reviewed_without_a_hold(self):
        idea = self.idea()
        self.quote(idea, "I'm happy with my bookkeeper.", triage="pending")
        self.sort({"I'm happy": {"shows": "against", "serious": False}})
        self.assertIsNone(evidence.on_hold(self.finding(idea)))
        self.assertEqual(evidence.priority(self.conn), [idea])

    def test_what_a_review_filed_before_is_no_reason_for_a_hold(self):
        idea = self.idea(quotes=[("https://forum.example/1", "The till is off by a few euros every single week.")])
        weighed = self.quote(idea, COVERED, verdict="against", triage="pending")
        self.sort({"Support": {"shows": "against", "serious": True}})
        self.assertEqual((self.row(weighed)["triage"], self.row(weighed)["verdict"]), ("done", "against"))
        self.assertIsNone(evidence.on_hold(self.finding(idea)))

    def test_a_review_ends_it_or_keeps_it(self):
        idea, quote = self.held()
        self.review(lambda i: {"against": [quote], "hold": None})
        self.assertIsNone(evidence.on_hold(self.finding(idea)))

        idea, quote = self.held(title="Second")
        self.review(lambda i: {"against": [quote], "hold": {"why": "Nobody would pay for it.", "quotes": [quote, 9999]}}, generation=3)
        hold = json.loads(self.finding(idea)["hold"])
        self.assertEqual((hold["why"], hold["quotes"], hold["by"]), ("Nobody would pay for it.", [quote], "review"))
        self.assertEqual(evidence.priority(self.conn), [])  # settled: no review in every generation

    def test_an_unclear_answer_leaves_it_as_it_is(self):
        for n, answer in enumerate(({}, {"hold": {"why": "Because."}}, {"hold": "yes"}, {"hold": {"why": "", "quotes": []}}, {"hold": {"why": "Free.", "quotes": [9999]}})):
            with self.subTest(answer=answer):
                idea, quote = self.held(title=f"Idea {n}")
                self.review(lambda i, answer=answer, quote=quote: {"against": [quote], **answer}, generation=2)
                self.assertEqual(json.loads(self.finding(idea)["hold"])["by"], "triage")
                self.assertEqual(evidence.priority(self.conn), [idea])
                self.review(lambda i, answer=answer: answer, generation=3)
                self.assertEqual(evidence.priority(self.conn), [])  # not forever
                self.assertEqual(evidence.on_hold(self.finding(idea)), "Support does this <for free>.")

    def test_the_person_lifts_it_and_only_new_evidence_brings_it_back(self):
        idea, quote = self.held()
        with Site() as site:
            page = site.get(f"/finding/{idea}")
            self.assertEqual(site.post("/hold", {"idea": idea}, origin="https://elsewhere.example").status, 403)
            self.assertTrue(evidence.on_hold(self.finding(idea)))
            self.assertIn("The hold is lifted.", site.submit(page.form("/hold")).text)
            self.assertTrue(personal.ASK.is_set())
            self.assertEqual(site.post("/hold", {"idea": idea}).status, 303)
            self.assertIn("This idea is not on hold.", site.get(f"/finding/{idea}").text)
            for wrong in ("", "x", "99999"):
                self.assertEqual(site.post("/hold", {"idea": wrong}).status, 303)
        self.review(lambda i: {"against": [quote], "hold": {"why": "Still free.", "quotes": [quote]}})
        self.assertIsNone(evidence.on_hold(self.finding(idea)))
        new = self.quote(idea, "Support staff do this for nothing in every shop.", triage="pending")
        self.sort({"Support staff": {"shows": "against", "serious": True}})
        self.assertEqual(json.loads(self.finding(idea)["hold"])["quotes"], [new])
        self.assertTrue(evidence.on_hold(self.finding(idea)))

    def test_lifting_also_goes_for_quotes_that_were_not_sorted_yet(self):
        ids = self.old_database()
        self.upgrade()
        idea = ids["strong"]
        first = self.quote(idea, COVERED, triage="pending")
        self.sort({"Support": {"shows": "against", "serious": True}})
        self.assertEqual(json.loads(self.finding(idea)["hold"])["quotes"], [first])
        evidence.lift_hold(self.conn, idea)
        with fake_claude({"triage": answering({"Onze leverancier": {"shows": "against", "serious": True}})}):  # an older quote, on the page all along
            evidence.sort_waiting(self.conn, 50)
        self.assertEqual(self.row(ids["unfiled_quote"])["serious"], 1)
        self.assertIsNone(evidence.on_hold(self.finding(idea)))

    def test_no_test_plan_while_on_hold_and_the_others_dont_wait(self):
        early = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat(timespec="seconds")
        idea, quote = self.held(vote=1, voted_at=early)
        other = self.idea("Other", vote=1, voted_at=early[:-6].replace("T", "T") + "+00:00")
        self.assertEqual(personal.next_plan(self.conn)[0]["id"], other)
        with self.conn:
            self.conn.execute("UPDATE findings SET plan='{\"error\": \"x\"}' WHERE id=?", (other,))
        self.assertEqual(personal.next_plan(self.conn), (None, None))
        with Site() as site:
            page = site.get(f"/finding/{idea}")
            self.assertIn("The test plan waits, because this idea is on hold", page.text)
            self.assertNotIn("on its way", page.text)
            self.assertIn("The test plan waits, because this idea is on hold", site.get("/ideas").text)
        evidence.lift_hold(self.conn, idea)
        self.assertEqual(personal.next_plan(self.conn)[0]["id"], idea)

    def test_a_plan_that_exists_stays_and_cannot_be_thrown_away(self):
        ids = self.old_database()
        self.upgrade()
        idea = ids["marked"]
        quote = self.quote(idea, COVERED, triage="pending")
        self.sort({"Support": {"shows": "against", "serious": True, "why": "It is free."}})
        with Site() as site:
            page = site.get(f"/finding/{idea}")
            self.assertLess(page.text.index("Put on hold"), page.text.index("A monthly check of the orders."))
            self.assertEqual(page.forms("/plan"), [])
            site.post("/plan", {"idea": idea})
            self.assertIn("No new plan is written for this idea now.", site.get(f"/finding/{idea}").text)
            self.assertIn("A monthly check of the orders.", self.finding(idea)["plan"])
            site.submit(page.form("/hold"))
            site.submit(site.get(f"/finding/{idea}").form("/plan"))
        self.assertIsNone(self.finding(idea)["plan"])
        self.assertEqual(self.row(quote)["verdict"], "new")


class CheckAgain(EvidenceCase):
    def test_the_button_leads_to_a_review(self):
        idea = self.idea(score=7.5, stalled=3)
        quote = self.quote(idea, JOB, verdict="payment", triage="done", suggests="payment", kind="purchase", weighed=1)
        keep = self.quote(idea, "The till is never right, and nobody knows why.", verdict="need", triage="done", kind="complaint", weighed=1)
        with Site() as site:
            self.assertEqual(site.post("/check-quote", {"quote": quote}, origin="https://elsewhere.example").status, 403)
            self.assertIsNone(self.row(quote)["flagged"])
            form = next(f for f in site.get(f"/finding/{idea}").forms("/check-quote") if f.fields["quote"] == str(quote))
            page = site.submit(form)
            self.assertEqual(page.location, f"/finding/{idea}#q{quote}")
            self.assertIn("You asked to check this again", page.text)
            for wrong in ("", "x", "99999"):
                site.post("/check-quote", {"quote": wrong})
                self.assertIn("can&#x27;t be checked again", site.get("/ideas").text)
        self.assertEqual((self.row(quote)["triage"], self.row(quote)["kind"]), ("pending", "purchase"))  # what was known stays until there is an answer
        self.assertEqual(evidence.tally(evolver.dossier_rows(self.conn, idea))["purchase"], (1, 0))
        seen = self.review(lambda i: {"gap": [q["id"] for q in i["filed_evidence"] if q.get("doubted")]}, We_are={"shows": "payment", "kind": "budget"})
        self.assertEqual([(q["id"], q.get("doubted")) for q in seen[0]["filed_evidence"]], [(quote, True), (keep, None)])
        self.assertEqual((self.row(quote)["verdict"], self.row(quote)["kind"], self.row(quote)["flagged"], self.row(quote)["weighed"]), ("gap", "budget", None, 2))
        self.assertEqual(self.finding(idea)["stalled"], 3)
        self.assertEqual(evidence.priority(self.conn), [])

    def test_a_doubted_quote_can_be_thrown_out_but_not_by_silence(self):
        idea = self.idea(score=7.5)
        out, silent = (self.quote(idea, text, verdict="need", triage="done", weighed=1) for text in ("This is about ovens.", "This is about tills."))
        evidence.flag(self.conn, out)
        evidence.flag(self.conn, silent)
        for generation in (2, 3):
            self.review(lambda i: {"no": [out]}, generation=generation, This={"shows": "need"})
        self.assertEqual((self.row(out)["verdict"], self.row(silent)["verdict"]), ("no", "need"))
        self.assertIsNone(self.row(silent)["flagged"])

    def test_a_flag_set_during_the_review_survives_it(self):
        idea = self.idea(score=7.5)
        against = self.quote(idea, COVERED, triage="done", suggests="against", kind="complaint")
        filed = self.quote(idea, "This is about tills.", verdict="need", triage="done", weighed=1)

        def answer(i):
            conn = evolver.db()
            evidence.flag(conn, filed)
            conn.close()
            return {"against": [against], "need": [filed]}
        self.review(answer)
        self.assertTrue(self.row(filed)["flagged"])
        self.assertEqual(evidence.priority(self.conn), [idea])

    def test_only_quotes_of_ideas_in_the_pool(self):
        quote = self.quote(self.idea(status="dropped"), JOB, verdict="payment")
        thrown_out = self.quote(self.idea("Another"), SELLER, verdict="no")
        self.assertEqual((evidence.flag(self.conn, quote), evidence.flag(self.conn, thrown_out)), (None, None))


class Backfill(EvidenceCase):
    """Quotes from before quotes were sorted get their facts while the loop rests."""

    def older(self, title: str, score: float, count: int = 1, **more) -> tuple[int, list[int]]:
        idea = self.idea(title, score, **more)
        return idea, [self.quote(idea, f"{title} complaint number {n}, every single month.", verdict="need", generation=1) for n in range(count)]

    def sorted_now(self) -> set[int]:
        return {r[0] for r in self.conn.execute("SELECT id FROM evidence WHERE triage='done'")}

    def rest(self, replies: dict) -> list:
        """One rest, right after a generation, that the admin page cuts short once the chores are done."""
        evolver.WAKE.clear()  # saving the settings sets it, and then a rest ends before it began
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO generations (id, started_at, finished_at) VALUES (1, ?, ?)", (evolver.now_iso(), evolver.now_iso()))
        with fake_claude(replies) as calls, mock.patch.object(evolver, "wait", return_value=True):
            evolver.rest(self.conn)
        return calls

    def all_need(self, prompt):
        return {"results": [{"id": q["id"], "shows": "need", "speaker": "customer", "kind": "complaint"} for i in listed(prompt, "## Ideas (") for q in i["quotes"]]}

    def test_ideas_in_a_test_go_first_then_marked_ones_then_the_best(self):
        _, best = self.older("Best", 8.5)
        _, marked = self.older("Marked", 6.0, vote=1)
        tested, in_test = self.older("Tested", 5.5)
        planned, after = self.older("Planned", 5.2)
        with self.conn:
            for n, (idea, status) in enumerate(((tested, "active"), (planned, "draft")), 1):
                self.conn.execute("INSERT INTO offers (id, finding_id, title, created_at, request_id) VALUES (?, ?, 'x', '', ?)", (n, idea, n))
                self.conn.execute("INSERT INTO offer_versions (id, offer_id, revision, written_by, created_at, changed_at, request_id)"
                                  " VALUES (?, ?, 1, 'user', '', '', ?)", (n, n, n))
                self.conn.execute("INSERT INTO experiments (version_id, status, created_at, request_id) VALUES (?, ?, '', ?)", (n, status, n))
        with fake_claude({"triage": self.all_need}):
            for expected in (in_test, marked, best, after):
                before = self.sorted_now()
                self.assertEqual(evidence.sort_waiting(self.conn, 1), 1)
                self.assertEqual(self.sorted_now() - before, set(expected))
            self.assertEqual(evidence.sort_waiting(self.conn, 1), 0)

    def test_which_ideas_are_in_a_test(self):
        ids = {status: self.idea(status) for status in ("draft", "active", "review", "closed")}
        joined = self.idea("Joined", status="merged", merged_into=self.idea("Goes on under this one"))
        with self.conn:
            self.conn.execute("INSERT INTO offers (id, finding_id, title, created_at, request_id) VALUES (99, NULL, 'from nothing', '', 'x')")
        for n, (idea, status) in enumerate([*((i, s) for s, i in ids.items()), (joined, "active"), (None, "active")], 1):
            with self.conn:
                offer = self.conn.execute("INSERT INTO offers (finding_id, title, created_at, request_id) VALUES (?, 'x', '', ?)", (idea, n)).lastrowid
                version = self.conn.execute("INSERT INTO offer_versions (offer_id, revision, written_by, created_at, changed_at, request_id)"
                                            " VALUES (?, 1, 'user', '', '', ?)", (offer, n)).lastrowid
                self.conn.execute("INSERT INTO experiments (version_id, status, created_at, request_id) VALUES (?, ?, '', ?)", (version, status, n))
        self.assertEqual(evidence.in_test(self.conn), {ids["active"], ids["review"], self.finding(joined)["merged_into"]})

    def test_it_keeps_to_its_limit_and_stops_when_asked(self):
        self.older("Busy", 7.0, 100)
        with fake_claude({"triage": self.all_need}) as calls:
            self.assertEqual(evidence.sort_waiting(self.conn, 50), 50)
            self.assertEqual(len(calls), 2)
            self.assertEqual(evidence.sort_waiting(self.conn, 50, stop=lambda: len(calls) == 3), 40)  # asked to stop during its first call
            self.assertEqual(evidence.sort_waiting(self.conn, 50, stop=lambda: True), 0)
        self.assertEqual((len(calls), len(self.sorted_now())), (3, 90))

    def test_the_usage_limit_halfway_keeps_what_was_done(self):
        self.older("Busy", 7.0, 90)
        calls = []

        def limited(prompt):
            calls.append(prompt)
            if len(calls) > 1:
                raise LIMIT
            return self.all_need(prompt)
        self.rest({"triage": limited, "translate": {"results": []}})
        self.assertEqual((len(calls), len(self.sorted_now())), (2, 40))
        self.assertEqual(self.conn.execute("SELECT SUM(tries) FROM evidence").fetchone()[0], 0)  # a limit is no failed attempt

    def test_what_did_not_fit_in_the_generation_goes_first(self):
        _, old = self.older("Old", 9.0)
        idea = self.idea("New", 5.5)
        left_over = self.quote(idea, JOB, triage="pending")
        failed = self.quote(idea, SELLER, triage="pending", tries=1)
        with fake_claude({"triage": self.all_need}):
            evidence.sort_waiting(self.conn, 1)
            self.assertEqual(self.sorted_now(), {left_over})
            evidence.sort_waiting(self.conn, 10)
        self.assertEqual(self.sorted_now(), {left_over, *old})
        self.assertEqual(self.row(failed)["triage"], "pending")  # its next attempt is in the next generation

    def test_a_call_is_filled_with_whole_ideas(self):
        for title, score, count in (("Large", 8.0, 25), ("Too large for the rest of the call", 7.0, 20), ("Small", 6.0, 15)):
            self.older(title, score, count)
        with fake_claude({"triage": self.all_need}) as calls:
            evidence.sort_waiting(self.conn, 100)
        self.assertEqual([[len(i["quotes"]) for i in listed(c.prompt, "## Ideas (")] for c in calls], [[25, 15], [20]])

    def test_two_failed_calls_in_a_row_end_it_for_this_rest(self):
        self.older("Busy", 7.0, 200)
        failure = evolver.ClaudeError("overloaded")
        with fake_claude({"triage": [failure, failure]}):  # a third call would fail the test
            self.assertEqual(evidence.sort_waiting(self.conn, 200), 0)
        self.assertEqual(len(evidence.waiting(self.conn)), 200)
        with self.conn:
            self.conn.execute("UPDATE evidence SET tries=0")
        with fake_claude({"triage": [failure, self.all_need, failure, self.all_need, failure]}) as calls:
            self.assertEqual(evidence.sort_waiting(self.conn, 200), 80)
        self.assertEqual(len(calls), 5)

    def test_the_settings_page_says_how_many(self):
        self.older("Busy", 7.0, 12)
        with Site() as site:
            page = site.get("/settings")
            self.assertEqual(page.form("settings").fields["backfill_quotes"], "160")
            for number, done in ((0, 0), (5, 5), (0, 5), (4, 9)):
                with self.subTest(number=number):
                    site.submit(page.form("settings"), backfill_quotes=str(number))
                    calls = self.rest({"translate": {"results": []}, "triage": self.all_need})
                    self.assertEqual(([c.role for c in calls].count("triage"), len(self.sorted_now())), (int(number > 0), done))

    def test_a_rest_sorts_an_old_database_and_leaves_every_score_alone(self):
        self.old_database()
        self.upgrade()
        kept = "SELECT id, score, peak, history, stalled, reviewed_gen, status, recheck, vote FROM findings ORDER BY id"
        before = [tuple(r) for r in self.conn.execute(kept)]
        waiting = {r["id"] for r in evidence.pending(self.conn, older=True)}
        self.assertTrue(waiting)
        with self.conn:
            self.conn.execute("DELETE FROM generations")
            self.conn.execute("UPDATE evidence SET year=2026 WHERE year IS NULL")
        self.rest({"triage": self.all_need, "translate": {"results": []}})
        self.assertEqual(self.sorted_now(), waiting)
        self.assertEqual([tuple(r) for r in self.conn.execute(kept)], before)

    def test_until_its_turn_an_old_idea_says_that_it_was_not_sorted(self):
        ids = self.old_database()
        self.upgrade()
        self.assertEqual({tuple(r) for r in self.conn.execute("SELECT triage, kind, party, weighed, flagged FROM evidence")}, {(None,) * 5})
        self.assertEqual([r["hold"] for r in self.conn.execute("SELECT DISTINCT hold FROM findings")], [None])
        with Site() as site:
            self.assertIn("not sorted yet", site.get("/ideas").text)
            page = site.get(f"/finding/{ids['strong']}").text
        self.assertIn("3 quotes not sorted yet", page)
        self.assertNotIn("no budgets", page)  # nobody looked yet
        self.assertIn("We pay € 90 a month for this.", page)
        # A quote that its finder already called a contradiction doesn't wait for the backfill.
        self.assertEqual(evidence.priority(self.conn), [ids["strong"]])

    def test_an_own_quote_moves_to_its_heading_and_a_reviewed_one_stays(self):
        idea = self.idea(quotes=[])
        mine = self.quote(idea, JOB, verdict="need", source_finding=idea, generation=1)
        reviewed = self.quote(idea, SELLER, verdict="gap", generation=1)
        answer = {"shows": "payment", "speaker": "customer", "kind": "budget"}
        with fake_claude({"triage": lambda p: {"results": [{"id": q["id"], **answer} for i in listed(p, "## Ideas (") for q in i["quotes"]]}}):
            evidence.sort_waiting(self.conn, 10)
        self.assertEqual((self.row(mine)["verdict"], self.row(reviewed)["verdict"]), ("payment", "gap"))

    def test_quotes_without_an_answer_are_left_alone_after_three_rests(self):
        _, quotes = self.older("Odd", 7.0, 2)
        with fake_claude({"triage": {"results": []}}) as calls:
            for _ in range(5):
                evidence.sort_waiting(self.conn, 10)
        self.assertEqual(len(calls), 3)
        self.assertEqual([(self.row(q)["triage"], self.row(q)["verdict"]) for q in quotes], [("failed", "need")] * 2)


class Dashboard(EvidenceCase):
    def test_it_says_what_still_waits(self):
        with Site() as site:
            self.assertNotIn("Evidence:", site.get("/").text)
            idea = self.idea(hold=json.dumps({"why": "It is free.", "quotes": [], "by": "review", "since": evolver.now_iso()}))
            self.quote(idea, JOB, triage="pending")
            self.assertIn("Evidence: 1 new quote to sort · 1 idea on hold<", site.get("/").text)
            with self.conn:
                self.conn.executemany("INSERT INTO evidence (idea, url, quote, verdict) VALUES (?, 'https://forum.example/a', ?, 'need')",
                                      [(idea, f"Number {n}") for n in range(1200)])
            self.quote(self.idea("Another"), SELLER, triage="done", suggests="payment", kind="purchase")
            self.assertIn("Evidence: 1 new quote to sort · 1,200 earlier quotes to sort · 1 idea first in line for a review · 1 idea on hold<", site.get("/").text)

    def test_a_new_scale_is_marked_once(self):
        def rows(*scales):
            with self.conn:
                self.conn.execute("DELETE FROM generations")
                self.conn.executemany("INSERT INTO generations (id, started_at, finished_at, top10, rubric) VALUES (?, '2027-01-01', '2027-01-01', 6, ?)", enumerate(scales, 1))
            with Site() as site:
                return [int(n) for n in re.findall(r"New scale from generation (\d+)", site.get("/").text)]
        self.assertEqual(rows(None, None), [])  # all from before scales were numbered
        self.assertEqual(rows(None, None, 2, 2), [3])
        self.assertEqual(rows(1, 2, 2, 3), [4, 2])
        self.assertEqual(rows(2), [])

    def test_a_generation_records_its_scale(self):
        with self.conn:
            self.conn.execute("INSERT INTO generations (id, started_at, finished_at) VALUES (1, '2026-12-01', '2026-12-01')")
        with fake_claude({"plan": {"briefs": []}, "worker": {"findings": []}}):
            evolver.run_generation(self.conn)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT id, rubric FROM generations")], [(1, None), (2, evidence.RUBRIC_VERSION)])


class OtherChores(EvidenceCase):
    def test_quotes_that_wait_are_dated_and_translated_too(self):
        idea = self.idea(score=7.5)
        waiting = self.quote(idea, "De kas klopt nooit, elke maand weer.", triage="done", suggests="need", year=None)
        groups = evolver.untranslated(self.conn)
        self.assertIn([(None, None, "De kas klopt nooit, elke maand weer.")], groups)
        with fake_pages({"https://forum.example/a": "12 March 2019\nDe kas klopt nooit, elke maand weer."}):
            self.assertEqual(evolver.date_quotes(self.conn), 1)
        self.assertEqual(self.row(waiting)["year"], 2019)
        self.assertEqual(self.finding(idea)["recheck"], 0)  # it doesn't count yet, so it is no reason to score the idea again

    def test_what_a_page_shows_is_escaped(self):
        idea = self.idea()
        self.quote(idea, "We pay €90 <b>a month</b>.", verdict="payment", triage="done", kind="purchase", who="<script>1</script>", market="<i>", dated="2026", party=1,
                   amount_from=90, amount_to=90, currency="EUR", unit="month")
        with Site() as site:
            page = site.get(f"/finding/{idea}").text
        self.assertIn("&lt;script&gt;1&lt;/script&gt;", page)
        for raw in ("<script>", "<b>a month", "<i>", "style="):
            self.assertNotIn(raw, page)


if __name__ == "__main__":
    unittest.main()
