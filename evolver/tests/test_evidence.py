"""Evidence: where a quote was found, what it proves, who is behind it, and what becomes of an idea that it contradicts."""

import json
import unittest
from unittest import mock

from support import Case, Site, fake_pages

import evolver
import webtools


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


if __name__ == "__main__":
    unittest.main()
