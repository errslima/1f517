"""The database from before the commercial plan, brought up to date: nothing in it may change, and the search goes on where
it stopped."""

import json
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from support import OLD_SCHEMA, Case, Site, fake_claude, fake_pages, listed

import evolver
import web


def contents(conn) -> dict[str, list[dict]]:
    """Every row of every table, as column → value."""
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}


def layout(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")]


class Upgrade(Case):
    def assertKept(self, before: dict, after: dict):
        """Every old row is still there with every old value. New columns and tables may have come along."""
        for table, rows in before.items():
            self.assertEqual(len(after[table]), len(rows), table)
            for old, new in zip(rows, after[table]):
                self.assertEqual(old, {k: new[k] for k in old}, table)

    def test_twice_keeps_everything(self):
        self.old_database()
        before = contents(self.conn)
        self.upgrade()
        after, shape = contents(self.conn), layout(self.conn)
        self.assertKept(before, after)

        self.conn.execute("PRAGMA user_version = 0")  # as if it was never done
        self.conn.commit()
        self.upgrade()
        self.assertEqual(contents(self.conn), after)
        self.assertEqual(layout(self.conn), shape)

    def test_an_upgraded_database_has_what_a_new_one_has(self):
        def columns(conn):
            return {t: {(r["name"], r["type"], r["notnull"], r["dflt_value"]) for r in conn.execute(f"PRAGMA table_info({t})")} for t in contents(conn)}
        new = columns(self.conn)
        self.old_database()
        self.assertEqual(columns(self.upgrade()), new)

    def test_the_program_reads_it_as_before(self):
        ids = self.old_database()
        self.upgrade()
        settings = evolver.get_settings(self.conn)
        self.assertEqual((settings["interval_min"], settings["profile"]["avoid"]), (45.0, "night work"))
        self.assertTrue(evolver.get_meta(self.conn, "second_chances"))
        with Site() as site:
            self.assertIn("Idea strong", site.get("/").text)
            ideas = site.get("/ideas").text
            for name in ("marked", "declined", "rewritten", "early"):
                self.assertIn(f'finding/{ids[name]}"', ideas)
            self.assertIn("my neighbour asked for this", ideas)
            self.assertIn("A monthly check of the orders.", site.get(f"/finding/{ids['marked']}").text)
            self.assertIn(f"finding/{ids['rewritten']}", site.get(f"/finding/{ids['original']}").text)
            self.assertIn(f"finding/{ids['strong']}", site.get(f"/finding/{ids['merged']}").text)
            for name in ("superseded", "retired", "dropped", "unjudged", "marked_failed", "marked_waiting"):
                self.assertEqual(site.get(f"/finding/{ids[name]}").status, 200)

    def test_the_unfinished_generation_resumes(self):
        ids = self.old_database()
        self.upgrade()
        page = "https://forum.example/new"
        found = {"findings": [{"title": "A new idea", "customer": "bakers", "pain": "lost orders", "service_idea": "order checks",
                               "evidence": [{"url": page, "quote": "We lose at least two orders every week."}]}]}

        def worker(prompt):
            return {"findings": [], "idea_evidence": [{"url": page, "quote": "We lose at least two orders every week."}]} if "Your main job" in prompt else found

        def judge(prompt):
            judged = json.loads(prompt[prompt.index("[", prompt.index("## Findings to judge")):])
            return {"results": [{"id": f["id"], "score": 6.2, "reason": "Fine.", "industry": "Gardening", "customer": "Associations", "region": "Ireland"} for f in judged]}

        def triage(prompt):
            return {"results": [{"id": q["id"], "shows": "need", "kind": "complaint", "speaker": "customer"} for idea in listed(prompt, "## Ideas (") for q in idea["quotes"]]}

        def dossier(prompt):
            reviewed = json.loads(prompt[prompt.index("[", prompt.index("## Ideas to review")):])
            return {"results": [{"id": i["id"], "score": i["score"], "reason": "As before.", "need": [q["id"] for q in i["new_evidence"]]} for i in reviewed]}
        with fake_claude({"worker": worker, "judge": judge, "triage": triage, "dossier": dossier, "reshape": {"results": []}, "fit": {"results": []},
                          "translate": {"results": []}}) as calls, fake_pages({page: "We lose at least two orders every week. " * 9}):
            evolver.run_generation(self.conn)
        self.assertEqual(evolver.current_generation(self.conn), ids["generation"] + 1)
        self.assertEqual([c.role for c in calls].count("worker"), 2)  # only the briefs that were still waiting
        self.assertNotIn("plan", [c.role for c in calls])
        states = dict(self.conn.execute("SELECT id, status FROM briefs WHERE generation=?", (ids["generation"],)).fetchall())
        self.assertEqual(states, {ids["done_brief"]: "done", ids["failed_brief"]: "failed", ids["queued_brief"]: "done", ids["queued_explorer"]: "done"})
        self.assertEqual(self.one("SELECT status FROM findings WHERE id=?", ids["unjudged"]), "elite")
        self.assertEqual(self.one("SELECT verdict FROM evidence WHERE id=?", ids["unfiled_quote"]), "need")


class Migration(Case):
    def test_a_real_failure_stops_the_start_and_changes_nothing(self):
        self.old_database()
        before = layout(self.conn)
        broken = {**evolver._MIGRATIONS, "calls": ["fine TEXT", "wrong TEXT NOT NULL"]}  # needs a default: refused once there are rows
        with mock.patch.object(evolver, "_MIGRATIONS", broken):
            with self.assertRaisesRegex(evolver.SchemaError, "wrong to calls"):
                evolver.db()
            with mock.patch.object(sys, "argv", ["evolver.py", "serve"]), mock.patch.object(web, "serve") as serve:
                with self.assertRaisesRegex(SystemExit, "did not start.*wrong to calls"):
                    evolver.main()
            serve.assert_not_called()
        self.assertEqual(layout(self.conn), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.upgrade()

    def test_a_change_to_the_schema_is_noticed(self):
        self.old_database()
        self.upgrade()
        with mock.patch.object(evolver, "_MIGRATIONS", {**evolver._MIGRATIONS, "calls": ["later TEXT"]}), \
                mock.patch.object(evolver, "INDEXES", evolver.INDEXES + "\nCREATE INDEX IF NOT EXISTS calls_later ON calls (later);\n"):
            self.upgrade()
            self.conn.execute("SELECT later FROM calls")
            self.assertEqual(self.one("SELECT COUNT(*) FROM sqlite_master WHERE name='calls_later'"), 1)

    def test_a_statement_without_a_semicolon_is_not_skipped(self):
        fine = "CREATE INDEX IF NOT EXISTS calls_a ON calls (at);\n"
        for name in ("SCHEMA", "INDEXES"):
            for rest in ("CREATE INDEX IF NOT EXISTS calls_b ON calls (ok)", "CREATE INDEX IF NOT EXISTS calls_b ON calls (ok) -- why;"):
                with self.subTest(name=name, rest=rest), mock.patch.object(evolver, name, getattr(evolver, name) + fine + rest):
                    with self.assertRaisesRegex(evolver.SchemaError, "no semicolon.*calls_b"):
                        evolver.db()
            with mock.patch.object(evolver, name, getattr(evolver, name) + "\n-- only a remark; no statement\n\n"):
                evolver.db().close()
        self.assertEqual(self.one("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'calls_%'"), 0)

    def test_every_page_only_looks_at_the_version(self):
        with mock.patch.object(evolver, "_migrate") as migrate:
            evolver.db().close()
        migrate.assert_not_called()

    def test_the_version_fits_in_sqlite_and_is_never_zero(self):
        for checksum in (0, 0x80000000, 0xDEADBEEF, 0xFFFFFFFF):
            with mock.patch.object(evolver.zlib, "crc32", return_value=checksum):
                self.assertTrue(0 < evolver.schema_version() < 2 ** 31)
                self.conn.execute(f"PRAGMA user_version = {evolver.schema_version()}")
                self.assertTrue(evolver._up_to_date(self.conn))

    def test_many_at_once(self):
        self.old_database()
        errors, ready = [], threading.Barrier(12)

        def start():
            ready.wait()
            try:
                evolver.db().close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=start) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_the_commands_run_on_an_old_database(self):
        self.old_database()
        for command in (["status"], ["top", "1"]):
            done = subprocess.run([sys.executable, str(Path(evolver.__file__)), *command], capture_output=True, text=True,
                                  env={"EVOLVER_DATA": str(self.data), "PATH": "/usr/bin:/bin"})
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Idea marked", done.stdout)

    def test_the_old_schema_is_what_it_was(self):
        """A copy of the schema, so that a later change to evolver.py can't change what "old" means."""
        conn = sqlite3.connect(":memory:")
        conn.executescript(OLD_SCHEMA)
        self.assertEqual(len(conn.execute("PRAGMA table_info(findings)").fetchall()), 32)
        conn.close()


if __name__ == "__main__":
    unittest.main()
