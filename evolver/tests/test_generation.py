"""Whole generations, offline: planning, workers, judging, dossiers, reshaping and the digest, also when the plan's usage
limit cuts one off halfway. Bakers and gardeners, all invented.

Generation 1 explores four cells. Generation 2 follows up two ideas, starts from a strong one and explores a last cell."""

import datetime as dt
import json
import random
import subprocess
import threading
import unittest
from unittest import mock

from support import Case, fake_claude, fake_pages, listed

import evolver

GRID = {"industries": ["Bakeries", "Gardening"], "customers": ["Shop owners", "Associations"], "regions": ["Ireland"],
        "sources": ["trade forums", "job boards"]}
TILL, LABELS, STOCK, ALLERGENS, AGAIN = "Monthly till check", "Shelf labels", "Stock count", "Allergen labels", "Till check for two shops"

# title -> score, and the quotes its finder brings: (page, text)
FOUND = {
    TILL: (7.0, [("till", "The till never matches the orders at the end of the month."), ("paid", "We paid a student €300 to sort out the till last year.")]),
    LABELS: (5.4, [("labels", "Writing the shelf labels takes me every Sunday evening."), ("printer", "The label printer they sell for this jams all the time.")]),
    "Seed list": (4.0, [("seeds", "Sorting the seed orders is a chore in spring.")]),
    AGAIN: (6.1, [("twoshops", "With two shops the till totals are a mess every month.")]),
    "Garden clock": (3.0, [("clock", "It would be funny to have a garden clock for the club.")]),
    STOCK: (6.0, [("stock", "Counting the flour stock by hand costs us a whole day.")]),
}
CELLS = {("Bakeries", "Shop owners"): TILL, ("Bakeries", "Associations"): LABELS, ("Gardening", "Shop owners"): "Seed list",
         ("Gardening", "Associations"): "Garden clock"}
# What the follow-ups bring: (page, text, heading)
FOLLOW_UP = {
    TILL: [("job", "Looking for a bookkeeper to check our till every month, budget €90 a month.", "payment"),
           ("free", "My supplier checks the till for free, so I never needed anyone.", "against")],
    LABELS: [("weather", "The weather was lovely at the market this weekend.", "no")],
}
# What triage makes of them; the other quotes are complaints that show the need.
SORTED = {
    "We paid a student €300 to sort out the till last year.": {"shows": "payment", "kind": "purchase", "amount_from": 300, "amount_to": 300, "currency": "EUR"},
    "The label printer they sell for this jams all the time.": {"shows": "gap"},
    "Looking for a bookkeeper to check our till every month, budget €90 a month.":
        {"shows": "payment", "kind": "budget", "amount_from": 90, "amount_to": 90, "currency": "EUR", "unit": "month"},
    "My supplier checks the till for free, so I never needed anyone.": {"shows": "against", "serious": True, "why": "Suppliers do it for free."},
    "The weather was lovely at the market this weekend.": {"shows": "no", "kind": "unknown"},
}
TEXTS = {**{quote: page for _, quotes in FOUND.values() for page, quote in quotes},
         **{quote: page for quotes in FOLLOW_UP.values() for page, quote, _ in quotes}}


def address(page: str) -> str:
    return f"https://forum.example/{page}"


PAGES = {address(page): quote for quote, page in TEXTS.items()}
LIMIT = evolver.UsageLimit("you hit your limit", dt.datetime(2027, 1, 1, 15, tzinfo=dt.timezone.utc))


class Script:
    """Claude's part in both generations. `limits` maps a role to the number of the call that runs into the usage limit,
    once. Every answer follows from the question, so that the order of the calls doesn't matter."""

    def __init__(self, limits: dict[str, int] | None = None):
        self.limits = dict(limits or {})
        self.count: dict[str, int] = {}
        self.lock = threading.Lock()
        self.judged: list[str] = []

    def replies(self) -> dict:
        return {role: self._limited(role, answer) for role, answer in (
            ("plan", self.plan), ("worker", self.worker), ("translate", self.translate), ("judge", self.judge), ("triage", self.triage),
            ("dossier", self.dossier), ("reshape", self.reshape))}

    def _limited(self, role, answer):
        def reply(prompt):
            with self.lock:
                self.count[role] = self.count.get(role, 0) + 1
                if self.count[role] == self.limits.get(role):
                    return LIMIT
            return answer(prompt)
        return reply

    def plan(self, prompt):
        due, strong = listed(prompt, "## Ideas to follow up"), listed(prompt, "## Strong ideas to start from")
        return {"assessment": "The tills look best.", "briefs": [
            *({"kind": "develop", "parents": [r["id"]], "brief": f"Follow up: {r['title']}"} for r in due),
            {"kind": "mutate", "parents": [next(r["id"] for r in strong if r["title"] == TILL)], "brief": "Start from the tills."}]}

    def worker(self, prompt):
        def finding(title):
            return {"title": title, "customer": "bakers", "pain": f"the pain of {title}", "service_idea": f"a service: {title}",
                    "willingness_to_pay": "unknown", "evidence": [{"url": address(page), "quote": quote} for page, quote in FOUND[title][1]]}
        brief = prompt.split("\n\n")[1]
        for title, quotes in FOLLOW_UP.items():
            if brief == f"Follow up: {title}":
                return {"findings": [], "idea_evidence": [{"shows": "need", "url": address(page), "quote": quote} for page, quote, _ in quotes]}
        if brief == "Start from the tills.":
            return {"findings": [finding(STOCK)]}
        if self.count.get("plan"):  # generation 2: the same as an idea in the pool, from any cell
            return {"findings": [finding(AGAIN)], "notes": "looked around"}
        return {"findings": [finding(title) for (industry, customer), title in CELLS.items() if industry.lower() in brief and customer.lower() in brief]}

    def translate(self, prompt):
        return {"results": [{"id": t["id"], "english": None} for t in listed(prompt, "## Texts")]}

    def judge(self, prompt):
        out = []
        pool = {r["title"]: r["id"] for r in listed(prompt, "## Idea pool")} if "(empty)" not in prompt else {}
        batch = listed(prompt, "## Findings to judge")
        for f in batch:
            self.judged.append(f["title"])
            pool.setdefault(f["title"], f["id"])
        for f in batch:
            industry, customer = next((cell for cell, title in CELLS.items() if title == f["title"]), ("Bakeries", "Shop owners"))
            out.append({"id": f["id"], "score": 5.8 if f["title"] == ALLERGENS else FOUND[f["title"]][0], "industry": industry, "customer": customer,
                        "region": "Ireland", "reason": f"Judged: {f['title']}", "missing": "what they pay",
                        "duplicate_of": pool.get(TILL) if f["title"] == AGAIN else None})
        return {"results": out}

    def triage(self, prompt):
        return {"results": [{"id": q["id"], "shows": "need", "kind": "complaint", "speaker": "customer", "different": True, **SORTED.get(q["quote"], {})}
                            for idea in listed(prompt, "## Ideas (") for q in idea["quotes"]]}

    def dossier(self, prompt):
        headings = {quote: heading for quotes in FOLLOW_UP.values() for _, quote, heading in quotes}
        results = []
        for idea in listed(prompt, "## Ideas to review"):
            filed: dict[str, list[int]] = {}
            for q in idea["new_evidence"]:
                filed.setdefault(headings.get(q["quote"], "need"), []).append(q["id"])
            results.append({"id": idea["id"], "score": 7.4 if idea["title"] == TILL else idea["score"], "reason": f"Reviewed: {idea['title']}",
                            "missing": "a second budget", "hold": None, **filed})
        return {"results": results}

    def reshape(self, prompt):
        results = []
        for idea in listed(prompt, "## Ideas ("):
            ids = [q["id"] for q in idea["filed_evidence"]]
            results.append({"id": idea["id"], "action": "rewrite", "reason": "The printer is the gap.", "title": ALLERGENS, "customer": "bakers",
                            "pain": "labels", "service_idea": "labels with allergens", "willingness_to_pay": "unknown", "need": ids[:1], "gap": ids[1:]}
                           if idea["title"] == LABELS else {"id": idea["id"], "action": "keep", "reason": "Fine."})
        return {"results": results}


def outcome(conn) -> dict:
    """Everything the generations decided, without ids and times, which may differ after an interruption."""
    title = {r["id"]: json.loads(r["data"])["title"] for r in conn.execute("SELECT id, data FROM findings")}
    return {
        "findings": {title[r["id"]]: (r["generation"], r["status"], r["score"], r["peak"], r["stalled"], r["reviewed_gen"], json.loads(r["history"]),
                                      title.get(r["merged_into"]), [title[p] for p in json.loads(r["parents"] or "[]")])
                     for r in conn.execute("SELECT * FROM findings")},
        "evidence": sorted((title[r["idea"]], r["quote"], r["verdict"]) for r in conn.execute("SELECT * FROM evidence")),
        "money": sorted((title[r["idea"]], r["kind"], r["amount_from"], r["triage"]) for r in conn.execute("SELECT * FROM evidence WHERE kind != 'complaint'")),
        "briefs": sorted((r["generation"], r["kind"], r["status"], r["industry"], r["customer"]) for r in conn.execute("SELECT * FROM briefs")),
        "generations": [(r["id"], r["finished_at"] is not None, r["top_score"], round(r["top10"] or 0, 6), r["assessment"])
                        for r in conn.execute("SELECT * FROM generations ORDER BY id")]}


class Generations(Case):
    def setUp(self):
        super().setUp()
        evolver.save_settings(self.conn, {"focus": "Invented: services for bakers.", "grid": GRID, "briefs_per_gen": 4, "concurrency": 2,
                                          "exploit_share": 0.75, "jobs_share": 0.5})
        self._patch(mock.patch.object(evolver, "JUDGE_BATCH", 2))

    def run_both(self, **limits) -> Script:
        """Two generations. Each time the usage limit is reached, start again as the loop does."""
        script = Script(limits)
        random.seed(7)
        drawn = mock.patch.object(random, "Random", lambda Random=random.Random: Random(7))  # which unexplored cell comes first is a draw
        with fake_claude(script.replies()) as calls, fake_pages(PAGES), drawn:
            self.calls, stops = calls, 0
            while not self.conn.execute("SELECT 1 FROM generations WHERE id=2 AND finished_at IS NOT NULL").fetchone():
                try:
                    evolver.run_generation(self.conn)
                except evolver.UsageLimit:
                    stops += 1
        self.assertEqual(stops, len(limits))
        return script

    def test_a_whole_generation(self):
        self.run_both()
        got = outcome(self.conn)
        states = {title: (values[1], values[2]) for title, values in got["findings"].items()}
        self.assertEqual(states, {TILL: ("elite", 7.4), LABELS: ("reshaped", 5.4), AGAIN: ("merged", 6.1),
                                  "Seed list": ("dropped", 4.0), "Garden clock": ("dropped", 3.0), STOCK: ("elite", 6.0), ALLERGENS: ("elite", 5.8)})
        self.assertEqual(got["findings"][TILL][4:7], (0, 2, [[1, 7.0], [2, 7.4]]))  # stalled, reviewed in, history
        self.assertEqual(got["findings"][LABELS][4:6], (1, 2))  # its follow-up brought nothing
        self.assertEqual(got["findings"][ALLERGENS][8], [LABELS])
        till = {quote: verdict for idea, quote, verdict in got["evidence"] if idea == TILL}
        self.assertEqual(till, {
            "The till never matches the orders at the end of the month.": "need", "We paid a student €300 to sort out the till last year.": "payment",
            "With two shops the till totals are a mess every month.": "need", "Counting the flour stock by hand costs us a whole day.": "need",
            "Looking for a bookkeeper to check our till every month, budget €90 a month.": "payment",
            "My supplier checks the till for free, so I never needed anyone.": "against"})
        self.assertIn((ALLERGENS, "The label printer they sell for this jams all the time.", "gap"), got["evidence"])
        self.assertEqual([b[1] for b in got["briefs"]], ["explore", "explore", "jobs", "jobs", "develop", "develop", "explore", "mutate"])
        self.assertEqual(got["generations"], [(1, True, 7.0, 6.2, got["generations"][0][4]), (2, True, 7.4, 6.4, "The tills look best.")])
        self.assertEqual({r["matched"] for r in self.conn.execute("SELECT matched FROM evidence")}, {"page"})
        digest = (self.data / "digest.md").read_text()
        self.assertLess(digest.index(TILL), digest.index(STOCK))
        self.assertIn("My supplier checks the till for free", digest)
        self.assertNotIn(f"· {LABELS} ", digest)

    def test_the_usage_limit_during_the_workers(self):
        self.run_both()
        whole = outcome(self.conn)
        for call in (2, 6):  # in the first generation, and in the second
            with self.subTest(call=call):
                self.fresh()
                script = self.run_both(worker=call)
                self.assertEqual(outcome(self.conn), whole)
                self.assertEqual(script.count["worker"], 9)  # only the brief that was cut off ran again
                self.assertEqual(script.count["plan"], 1)

    def test_the_usage_limit_during_judging(self):
        self.run_both()
        whole = outcome(self.conn)
        self.fresh()
        script = self.run_both(judge=2)
        self.assertEqual(outcome(self.conn), whole)
        self.assertEqual(sorted(script.judged), sorted([*FOUND, ALLERGENS]))  # nothing was judged twice
        self.assertEqual(script.count["worker"], 8)

    def test_the_usage_limit_while_sorting_reviewing_or_reshaping(self):
        self.run_both()
        whole = outcome(self.conn)
        for role, call in (("triage", 1), ("triage", 2), ("dossier", 1), ("reshape", 1)):
            with self.subTest(role=role, call=call):
                self.fresh()
                self.run_both(**{role: call})
                self.assertEqual(outcome(self.conn), whole)

    def fresh(self):
        """An empty database with the same settings."""
        with self.conn:
            for table in ("generations", "briefs", "findings", "evidence", "translations", "calls"):
                self.conn.execute(f"DELETE FROM {table}")


class ReachedLimit(Case):
    """How the Claude program itself says that the plan's limit is reached, and what becomes of the work then."""

    def refuse(self, limit: str):
        """Every call is refused with these words, as on 1 January 2027: an error whose subtype is "success"."""
        answer = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0,
                  "result": f"You've hit your {limit} · resets 6:10pm (UTC)"}
        return mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, json.dumps(answer, ensure_ascii=False), ""))

    def test_each_wording_is_known(self):
        for n, limit in enumerate(("limit", "session limit", "weekly limit", "5-hour limit"), 1):
            with self.subTest(limit):
                with self.refuse(limit), self.assertRaises(evolver.UsageLimit) as refused:
                    evolver.run_claude(self.conn, "plan", "opus", "system", "Hello", max_turns=1)
                resume = refused.exception.resume_at
                self.assertEqual((resume.hour, resume.minute), (18, 13))  # three minutes after the reset
                self.assertEqual(self.one("SELECT COUNT(*) FROM calls WHERE ok=0 AND error LIKE 'usage limit: %'"), n)

    def test_refused_research_waits_for_the_reset(self):
        with self.conn:
            generation = self.conn.execute("INSERT INTO generations (started_at) VALUES (?)", (evolver.now_iso(),)).lastrowid
            self.conn.execute("INSERT INTO briefs (generation, kind, brief) VALUES (?, 'explore', 'Look around')", (generation,))
        with self.refuse("5-hour limit"), self.assertRaises(evolver.UsageLimit):
            evolver.run_briefs(self.conn, generation)
        self.assertEqual(self.one("SELECT status FROM briefs"), "pending")


if __name__ == "__main__":
    unittest.main()
