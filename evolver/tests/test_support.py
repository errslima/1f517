"""The shared test tools themselves: they have to fail when they should."""

import datetime as dt
import socket
import subprocess
import unittest
import urllib.error

from support import Case, Site, fake_claude, fake_pages

import evolver
import support
import webtools


class NothingLeavesTheTest(Case):
    def expect_failure(self, *words):
        """The test did something forbidden: that must be on record, even though the exception was caught."""
        said = " ".join(support._forbidden)
        support._forbidden.clear()
        for word in words:
            self.assertIn(word, said)

    def test_a_connection_is_refused_and_remembered(self):
        with self.assertRaises(support.Forbidden):
            socket.create_connection(("example.com", 80), timeout=1)
        self.expect_failure("example.com")
        with socket.socket() as s, self.assertRaises(support.Forbidden):
            s.connect(("192.0.2.1", 80))
        self.expect_failure("192.0.2.1")

    def test_opening_a_page_without_fake_pages_is_remembered(self):
        with self.assertRaises(Exception):
            webtools.fetch_text("https://forum.example/")
        self.expect_failure("forum.example")

    def test_claude_is_refused_and_remembered(self):
        for command in (["/opt/evolver/claude", "-p"], [evolver.CLAUDE, "setup-token"]):
            with self.assertRaises(support.Forbidden):
                subprocess.run(command)
            self.expect_failure("claude")
        self.assertEqual(subprocess.run(["true"]).returncode, 0)

    def test_the_test_fails_afterwards(self):
        support._forbidden.append("a connection to example.com")
        with self.assertRaisesRegex(AssertionError, "example.com"):
            self._nothing_forbidden()
        support._forbidden.clear()

    def test_the_search_service_is_not_asked(self):
        self.assertEqual(evolver.search_problem(), "")


class FakeClaude(Case):
    def ask(self, role, prompt="Hello"):
        return evolver.run_claude(self.conn, role, "haiku", "system", prompt, max_turns=1)

    def test_answers_by_role(self):
        limit = evolver.UsageLimit("limit", dt.datetime.now().astimezone())
        with fake_claude({"judge": {"a": 1}, "plan": ["first", {"b": "é"}, limit], "worker": lambda prompt: {"said": prompt}}) as calls:
            self.assertEqual(self.ask("judge"), '{"a": 1}')
            self.assertEqual(self.ask("judge"), '{"a": 1}')
            self.assertEqual(self.ask("plan"), "first")
            self.assertEqual(self.ask("plan"), '{"b": "é"}')
            with self.assertRaises(evolver.UsageLimit):
                self.ask("plan")
            self.assertEqual(self.ask("worker", "my brief"), '{"said": "my brief"}')
        self.assertEqual([c.role for c in calls], ["judge", "judge", "plan", "plan", "plan", "worker"])
        self.assertEqual((calls[-1].model, calls[-1].system, calls[-1].prompt, calls[-1].options), ("haiku", "system", "my brief", {"max_turns": 1}))
        self.assertEqual(self.one("SELECT COUNT(*) FROM calls WHERE ok=1"), 5)
        self.assertEqual(self.one("SELECT COUNT(*) FROM calls WHERE error LIKE 'usage limit%'"), 1)

    def test_an_unexpected_call_fails_the_test(self):
        with fake_claude({"plan": ["only one"]}):
            self.ask("plan")
            for role in ("plan", "judge"):
                with self.assertRaises(AssertionError):
                    self.ask(role)
        self.assertEqual(len(support._forbidden), 2)
        support._forbidden.clear()


class FakePages(Case):
    def test_quotes_are_checked_against_the_fake_page(self):
        def status(url, quote):
            return evolver.verify_evidence([{"url": url, "quote": quote}], {})[0]["status"]
        pages = {"https://a.example/": "I pay € 900 for this every month.", "https://empty.example/": "",
                 "https://closed.example/": urllib.error.HTTPError("https://closed.example/", 403, "no", None, None)}
        with fake_pages(pages) as asked:
            self.assertEqual(status("https://a.example/", "pay €900 for this every month"), "verified")
            self.assertEqual(status("https://a.example/", "pay €800 for this every month"), "unverified")
            for url in ("https://empty.example/", "https://closed.example/", "https://unknown.example/"):
                self.assertEqual(status(url, "pay €900 for this every month"), "unreachable")
        self.assertEqual(asked[0], "https://a.example/")


class SiteTest(Case):
    def test_pages_logins_and_forms(self):
        with Site() as site:
            self.assertEqual(site.get("/").status, 200)
            self.assertEqual(site.get("/", login=False).location, "/login")
            self.assertEqual(site.post("/pause", {}, login=False).location, "/login")
            self.assertEqual(site.post("/pause", {}, origin="https://elsewhere.example").status, 403)
            self.assertEqual(site.post("/pause", {}, origin=None).status, 403)
            self.assertFalse(evolver.get_settings(self.conn)["paused"])

            form = site.get("/settings").form("/settings")
            self.assertEqual(form.fields["focus"], evolver.SETTINGS_DEFAULTS["focus"])
            page = site.submit(form, focus="Something <new>")
            self.assertEqual((page.status, page.location), (200, "/settings"))
            self.assertIn("Something &lt;new&gt;", page.text)
            self.assertEqual(evolver.get_settings(self.conn)["focus"], "Something <new>")


if __name__ == "__main__":
    unittest.main()
