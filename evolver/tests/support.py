"""What the tests share: a fresh database per test, scripted answers from Claude, scripted web pages, a database from
before the commercial plan, and the admin pages on a local port. No test needs a login, the internet or real data.

Import this module before `evolver` or any other module of the project: it points EVOLVER_DATA at a temporary directory,
which `evolver` reads when it is imported.

    from support import Case, Site, fake_claude, fake_pages

    class VoteTest(Case):
        def test_vote(self):
            ids = self.old_database()
            self.upgrade()
            with fake_claude({"fit": {"results": []}}) as calls, Site() as site:
                page = site.get("/ideas")
"""

from __future__ import annotations

import atexit
import contextlib
import datetime as dt
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from collections import namedtuple
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

# Nothing on this computer may leak into a test: not its settings, and not a login.
for _name in [n for n in os.environ if n.startswith("EVOLVER_") or n == "CLAUDE_CODE_OAUTH_TOKEN"]:
    del os.environ[_name]
_ROOT = tempfile.mkdtemp(prefix="evolver-tests-")
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
os.environ["EVOLVER_DATA"] = _ROOT
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import evolver  # noqa: E402 - first of the project's modules: it and `personal` import each other
import personal  # noqa: E402
import web  # noqa: E402
import webtools  # noqa: E402

evolver.CLAUDE = "claude-must-not-run-in-tests"


# --- no connections, no Claude ---------------------------------------------------------------------------

_forbidden: list[str] = []  # what the present test tried to do; most callers catch exceptions, so the test checks this


class Forbidden(Exception):
    """A test tried to reach another machine or to start Claude."""


def _forbid(what: str):
    _forbidden.append(what)
    raise Forbidden(what)


def _is_local(host) -> bool:
    host = host.decode() if isinstance(host, bytes) else host
    return host in (None, "", "localhost", "127.0.0.1", "::1")


_connect, _getaddrinfo, _Popen = socket.socket.connect, socket.getaddrinfo, subprocess.Popen


def _guarded_connect(self, address):
    if isinstance(address, tuple) and not _is_local(address[0]):
        _forbid(f"a connection to {address[0]}")
    return _connect(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_local(host):
        _forbid(f"looking up {host}")
    return _getaddrinfo(host, *args, **kwargs)


class _GuardedPopen(_Popen):
    def __init__(self, args, *more, **options):
        program = args if isinstance(args, (str, bytes)) else args[0]
        if "claude" in os.path.basename(os.fsdecode(program).split(" ")[0]):
            _forbid(f"starting {os.fsdecode(program)}")
        super().__init__(args, *more, **options)


# --- a test with a database of its own ---------------------------------------------------------------------

class Case(unittest.TestCase):
    """Gives each test an empty database: `self.conn` (open) and `self.data` (its directory). The test fails if anything
    in it connects to another machine or starts Claude, also when the program catches the error."""

    def setUp(self):
        super().setUp()
        self.data = Path(tempfile.mkdtemp(dir=_ROOT))
        _forbidden.clear()
        self.addCleanup(self._nothing_forbidden)
        for target, name, value in (
                (socket.socket, "connect", _guarded_connect), (socket, "getaddrinfo", _guarded_getaddrinfo),
                (subprocess, "Popen", _GuardedPopen), (evolver, "DATA", self.data),
                (webtools, "SEARCH_KEY_FILE", str(self.data / evolver.SEARCH_KEY)),
                (webtools, "SEARCH_PACE_FILE", str(self.data / evolver.SEARCH_PACE)),
                (evolver, "log", lambda message: None)):
            self._patch(mock.patch.object(target, name, value))
        # The search service was asked just now, and it works: search_problem() doesn't ask it again.
        self._patch(mock.patch.dict(evolver.SERVICE, at=time.monotonic(), problem=""))
        self._patch(mock.patch.dict(evolver.STATE, phase="starting", detail="", since=None, until=None))
        evolver.WAKE.clear()
        personal.ASK.clear()
        personal.WRITING.clear()
        web._flash.clear()
        self.conn = evolver.db()
        self.addCleanup(lambda: self.conn.close())

    def _patch(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def _nothing_forbidden(self):
        if _forbidden:
            self.fail("the test tried to do something that no test may do: " + "; ".join(dict.fromkeys(_forbidden)))

    def old_database(self) -> dict[str, int]:
        """Fill `self.data` with a database as commit 76dbe4a leaves it, and return the ids of its cases by name (see
        `_fill_old`). `self.conn` is then a connection to the old database; `self.upgrade()` brings it up to date."""
        self.conn.close()
        for file in self.data.glob("evolver.sqlite3*"):
            file.unlink()
        self.conn = sqlite3.connect(self.data / "evolver.sqlite3", timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(OLD_SCHEMA)
        with self.conn:
            return _fill_old(self.conn)

    def upgrade(self) -> sqlite3.Connection:
        """What a start of the new program does to the database. `self.conn` is a new connection afterwards."""
        self.conn.close()
        self.conn = evolver.db()
        return self.conn

    def log_in(self) -> None:
        """Link a made-up Claude subscription, so that the loop and the desk have something to do."""
        evolver.claude_auth.save_token(self.data, "not-a-real-token")

    def one(self, sql: str, *values):
        """The first column of the first row, read on a connection of its own; None if there is no row."""
        conn = evolver.db()
        try:
            row = conn.execute(sql, values).fetchone()
        finally:
            conn.close()
        return row[0] if row else None


# --- scripted answers ----------------------------------------------------------------------------------------

Call = namedtuple("Call", "role model system prompt options")


@contextlib.contextmanager
def fake_claude(replies: dict):
    """Stands in for `evolver.run_claude`. `replies` maps a role ("worker", "judge", …) to what Claude answers:

    - a dict (sent as JSON) or a string,
    - an exception such as `evolver.UsageLimit("…", resume_at)`, which is raised,
    - a list of these for successive calls; one call too many fails the test,
    - a function that gets the prompt and returns any of the above, for workers that run side by side.

    Yields the list of calls so far, each with role, model, system, prompt and options (the keyword arguments). Calls are
    also recorded in the table `calls`, as the real function does."""
    calls: list[Call] = []
    waiting = {role: list(reply) for role, reply in replies.items() if isinstance(reply, list)}
    lock = threading.Lock()

    def run(conn, role, model, system, prompt, **options):
        with lock:
            calls.append(Call(role, model, system, prompt, options))
            if role in waiting:
                reply = waiting[role].pop(0) if waiting[role] else _missing(f"call {sum(c.role == role for c in calls)} as {role!r}")
            else:
                reply = replies[role] if role in replies else _missing(f"a call as {role!r}")
        if callable(reply) and not isinstance(reply, type):
            reply = reply(prompt)
        if isinstance(reply, BaseException):
            limit = "usage limit: " if isinstance(reply, evolver.UsageLimit) else ""
            evolver.record_call(conn, role, model, False, 0.0, error=f"{limit}{reply}")
            raise reply
        evolver.record_call(conn, role, model, True, 0.0, turns=1)
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

    def _missing(what):
        _forbidden.append(f"{what}, for which the test has no answer")
        raise AssertionError(f"no scripted answer for {what}")

    with mock.patch.object(evolver, "run_claude", run):
        yield calls


@contextlib.contextmanager
def fake_pages(pages: dict):
    """Stands in for `webtools.fetch_text`: address → the text of the page, or an exception to raise. Any other address
    fails to open. Evolver takes a page with very little text for a login wall, so a short text is filled up with dots;
    give "" for a page that really is empty. Yields the list of addresses that were asked for."""
    asked: list[str] = []

    def fetch(url, timeout=20.0):
        asked.append(url)
        text = pages.get(url, urllib.error.URLError("not one of the pages of this test"))
        if isinstance(text, BaseException):
            raise text
        return "", text + "\n" + "." * max(0, webtools.TINY_PAGE - len(text)) if text else ""

    with mock.patch.object(webtools, "fetch_text", fetch):
        yield asked


def listed(prompt: str, heading: str) -> list:
    """The JSON list under a heading of a prompt, such as "## Findings to judge": for answers that depend on the question."""
    return json.JSONDecoder().raw_decode(prompt, prompt.index("[", prompt.index(heading)))[0]


# --- the admin pages -------------------------------------------------------------------------------------------

class Form:
    """A form on a page: where it goes, and what the browser would send if nothing was changed."""

    def __init__(self, action: str, method: str):
        self.action, self.method = action, method
        self.fields: dict[str, str] = {}
        self.buttons: list[tuple[str, str]] = []  # name and value of each button with a name
        self.choices: dict[str, list[str]] = {}   # the values of each list to choose from
        self.required: set[str] = set()


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._form = self._text = self._select = None

    def handle_starttag(self, tag, attrs):
        a = {k: v if v is not None else "" for k, v in attrs}
        if tag == "form":
            self._form = Form(a.get("action", ""), a.get("method", "get"))
            self.forms.append(self._form)
        form, name = self._form, a.get("name")
        if not form:
            return
        if name and "required" in a:
            form.required.add(name)
        if tag == "input" and name:
            if a.get("type") not in ("checkbox", "radio"):
                form.fields[name] = a.get("value", "")
            elif "checked" in a:
                form.fields[name] = a.get("value", "on")
        elif tag == "textarea" and name:
            self._text, form.fields[name] = name, ""
        elif tag == "select" and name:
            self._select, form.choices[name] = name, []
        elif tag == "option" and self._select:
            form.choices[self._select].append(a.get("value", ""))
            if "selected" in a or self._select not in form.fields:
                form.fields[self._select] = a.get("value", "")
        elif tag == "button" and name:
            form.buttons.append((name, a.get("value", "")))

    def handle_data(self, data):
        if self._text:
            self._form.fields[self._text] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea" and self._text:
            text = self._form.fields[self._text]
            self._form.fields[self._text] = text[1:] if text.startswith("\n") else text  # browsers drop a first line break
            self._text = None
        elif tag == "select":
            self._select = None


class Page:
    """An answer of the admin pages. A redirect is not followed: `location` says where it goes."""

    def __init__(self, status: int, headers, text: str):
        self.status, self.headers, self.text = status, headers, text
        self.location: str | None = headers.get("Location")

    def forms(self, action: str = "") -> list[Form]:
        """The forms on the page, those whose address ends in `action` if given."""
        parser = _Forms()
        parser.feed(self.text)
        return [f for f in parser.forms if f.action.endswith(action)]

    def form(self, action: str) -> Form:
        """The first form that goes to this address."""
        found = self.forms(action)
        if not found:
            raise AssertionError(f"the page has no form for {action}; it has {[f.action for f in self.forms()]}")
        return found[0]


class Site:
    """The admin pages on a free port, logged in. `login=False` asks without the cookie. Redirects are not followed, except
    by `submit`, which does what a person does: fill in a form, send it and look at the page that follows."""

    def __enter__(self):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self._server.daemon_threads = True
        self._server.handle_error = self._error
        self._errors: list[str] = []
        self.port = self._server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self._origin = mock.patch.object(web, "ORIGIN", self.origin)
        self._origin.start()
        self._cookie = f"{web.COOKIE}={web.new_session()}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, kind, error, trace):
        self._server.shutdown()
        self._thread.join()
        self._server.server_close()
        self._origin.stop()

    def _error(self, request, address):
        import traceback
        self._errors.append(traceback.format_exc())

    def _ask(self, method: str, path: str, body: str | None, headers: dict, login: bool) -> Page:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, body, {**headers, **({"Cookie": self._cookie} if login else {})})
            reply = conn.getresponse()
            return Page(reply.status, reply.headers, reply.read().decode("utf-8", "replace"))
        except (http.client.HTTPException, ConnectionError) as e:
            raise AssertionError(f"{method} {path} failed on the server:\n" + "\n".join(self._errors or [repr(e)])) from None
        finally:
            conn.close()

    def get(self, path: str, login: bool = True) -> Page:
        return self._ask("GET", "/" + path.split("#")[0].lstrip("/"), None, {}, login)

    def post(self, path: str, form: dict, origin: str | None = "", login: bool = True) -> Page:
        """`origin` is the site whose page sends the form: this one by default; None leaves the header out."""
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if origin is not None:
            headers["Origin"] = origin or self.origin
        return self._ask("POST", "/" + path.lstrip("/"), urllib.parse.urlencode(form), headers, login)

    def submit(self, form: Form, **values) -> Page:
        """Send a form with these values changed (None leaves a field out), and return the page it leads to."""
        fields = {k: v for k, v in {**form.fields, **values}.items() if v is not None}
        reply = self.post(form.action, fields)
        if reply.status != 303:
            raise AssertionError(f"{form.action} answered {reply.status}: {reply.text[:300]}")
        page = self.get(reply.location)
        page.location = reply.location
        return page


# --- a database from before the commercial plan ------------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE generations (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, assessment TEXT
, top_score REAL, top10 REAL, top10_you REAL);
CREATE TABLE briefs (
  id INTEGER PRIMARY KEY, generation INTEGER NOT NULL, kind TEXT, parents TEXT, brief TEXT,
  status TEXT NOT NULL DEFAULT 'pending', notes TEXT, error TEXT, finished_at TEXT
, industry TEXT, customer TEXT, region TEXT, source TEXT, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE findings (
  id INTEGER PRIMARY KEY, generation INTEGER NOT NULL, brief_id INTEGER, parents TEXT, data TEXT,
  quotes_total INTEGER, quotes_verified INTEGER, verification TEXT,
  status TEXT NOT NULL DEFAULT 'new', score REAL, reason TEXT, created_at TEXT
, industry TEXT, customer_type TEXT, region TEXT, merged_into INTEGER, dossier TEXT, peak REAL,
  stalled INTEGER NOT NULL DEFAULT 0, reviewed_gen INTEGER, history TEXT, reshape TEXT, english INTEGER NOT NULL DEFAULT 0,
  recheck INTEGER NOT NULL DEFAULT 0, fit REAL, fit_reason TEXT, fit_key TEXT, vote INTEGER, vote_note TEXT, voted_at TEXT,
  plan TEXT, plan_at TEXT);
CREATE TABLE evidence (
  id INTEGER PRIMARY KEY, idea INTEGER NOT NULL, source_finding INTEGER, brief_id INTEGER, generation INTEGER,
  url TEXT, quote TEXT, shows TEXT, verdict TEXT NOT NULL DEFAULT 'new', year INTEGER, UNIQUE (idea, url, quote)
);
CREATE TABLE translations (text TEXT PRIMARY KEY, english TEXT);  -- english is NULL if the text is in English
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE calls (
  id INTEGER PRIMARY KEY, at TEXT, role TEXT, model TEXT, ok INTEGER, seconds REAL, turns INTEGER,
  cost_usd REAL, error TEXT
);
PRAGMA journal_mode=WAL;
"""

OLD_GRID = {"industries": ["Bakeries", "Gardening"], "customers": ["Shop owners", "Associations"],
            "regions": ["Ireland", "Any region"], "sources": ["trade forums", "job boards"]}


def _fill_old(conn) -> dict[str, int]:
    """Two finished generations and a third that stopped halfway. Everything in it is invented. The names of the cases:

    - `strong`: an idea in the pool with a dossier, a fit, and a quote that was never filed (`unfiled_quote`)
    - `marked`: marked as interesting, with a test plan; `marked_failed`: the same, but its plan could not be written;
      `marked_waiting`: the same, and its plan is still to be written
    - `declined`: "not for me", with a reason
    - `original`, `rewritten`: an idea and the version that replaced it, which waits for its first round of research
    - `merged`: a finding that repeats `strong`; `superseded`, `retired`, `dropped`: ideas that left the pool
    - `early`: an idea from before dossiers, years and fits existed: those columns are empty
    - `unjudged`: a finding of the unfinished generation
    - `generation`: the unfinished generation; `done_brief`, `failed_brief`, `queued_brief` (a follow-up for `strong`),
      `queued_explorer`: its briefs"""
    ids: dict[str, int] = {}

    def add(table: str, **values) -> int:
        return conn.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                            [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in values.values()]).lastrowid

    def at(day: int, hour: int = 9) -> str:
        return dt.datetime(2026, 12, day, hour, tzinfo=dt.timezone.utc).isoformat(timespec="seconds")

    def brief(name: str | None, generation: int, kind: str, parents: list, status: str, **more) -> int:
        key = add("briefs", generation=generation, kind=kind, parents=parents, brief=f"Invented brief: {name or kind}.", status=status,
                  industry="Bakeries", customer="Shop owners", region="Ireland", **more)
        if name:
            ids[name] = key
        return key

    def finding(name: str, status: str, score: float | None, brief_id: int | None, generation: int = 1, parents: list | None = None,
                **more) -> int:
        page = f"https://forum.example/{name}"
        quotes = [{"url": page, "quote": f"We need help with {name} every single month.", "status": "verified", "year": 2026},
                  {"url": page, "quote": "This sentence was made up by a worker.", "status": "unverified"}]
        values = {"industry": "Bakeries", "customer_type": "Shop owners", "region": "Ireland", "peak": score, "history": [[generation, score]],
                  "dossier": {"missing": "what they pay today"}, "english": 1, "verification": quotes} if score is not None else {"verification": quotes}
        ids[name] = add("findings", generation=generation, brief_id=brief_id, parents=parents or [], quotes_total=2, quotes_verified=1,
                        data={"title": f"Idea {name}", "customer": "bakers with two shops", "pain": f"the pain of {name}",
                              "current_workaround": "a paper list", "willingness_to_pay": "they pay a bookkeeper", "service_idea": f"a service for {name}"},
                        status=status, score=score, reason=f"Reason for {name}", created_at=at(20 + generation), **{**values, **more})
        return ids[name]

    def quote(name: str | None, idea: int, text: str, verdict: str, **more) -> int:
        key = add("evidence", idea=idea, source_finding=more.pop("source_finding", idea), generation=1,
                  url=more.pop("url", "https://forum.example/thread"), quote=text, verdict=verdict, **more)
        if name:
            ids[name] = key
        return key

    for key, value in {"focus": "Invented focus: services for bakeries.", "briefs_per_gen": 4, "concurrency": 1, "interval_min": 45.0,
                       "grid": OLD_GRID, "profile": {"languages": "English", "skills": "spreadsheets", "avoid": "night work"},
                       "meta:requeued": at(21), "meta:second_chances": at(22),
                       "meta:claude_check": {"ok": True, "at": at(22), "message": "Claude answered."}}.items():
        add("settings", key=key, value=json.dumps(value))

    add("generations", id=1, started_at=at(21), finished_at=at(21, 11), assessment="First look around.", top_score=6.5, top10=5.9)
    add("generations", id=2, started_at=at(22), finished_at=at(22, 11), assessment="Bakers want help.", top_score=7.1, top10=6.2, top10_you=6.0)
    ids["generation"] = add("generations", id=3, started_at=at(23), assessment="Halfway.")

    first = brief(None, 1, "explore", [], "done", source="trade forums", finished_at=at(21, 10), notes="Went well.")
    finding("early", "elite", 5.5, first, history=None, dossier=None, peak=None, english=0, verification=[
        {"url": "https://forum.example/early", "quote": "We need help with early every single month.", "status": "verified"}])
    strong = finding("strong", "elite", 7.1, first, fit=8.0, fit_reason="You know spreadsheets.", fit_key="old", stalled=0, reviewed_gen=2,
                     history=[[1, 6.5], [2, 7.1]], peak=7.1)
    finding("marked", "elite", 6.4, first, fit=5.0, fit_reason="Fine.", vote=1, vote_note="my neighbour asked for this", voted_at=at(22, 12), plan={
        "offer": "A monthly check of the orders.", "price": "€120 a month", "message": "Hello, may I ask about your orders?",
        "message_local": "", "language": "", "first_version": "By hand.", "go": "two say yes", "stop": "nobody answers", "costs": "€10",
        "steps": ["Ask three bakers."], "risks": ["They have a tool."],
        "first_customers": [{"where": "The bakers' forum", "how": "Ask there.", "url": "https://forum.example/"}]}, plan_at=at(22, 13))
    finding("marked_failed", "elite", 6.1, first, vote=1, voted_at=at(22, 12), plan={"error": "timed out"}, plan_at=at(22, 13))
    finding("marked_waiting", "elite", 6.0, first, vote=1, voted_at=at(22, 14))
    finding("declined", "declined", 6.9, first, vote=-1, vote_note="too much travel", voted_at=at(22, 12))
    original = finding("original", "reshaped", 5.4, first, stalled=1, reviewed_gen=2)
    rewritten = finding("rewritten", "elite", 5.8, None, 2, [original], verification=[
        {"url": f"https://forum.example/{n}", "quote": f"The list never matches the till, number {n}.", "status": "verified", "as": "need", "year": 2026} for n in (1, 2)])
    conn.execute("UPDATE findings SET reshape=? WHERE id=?", (str(rewritten), original))
    finding("merged", "merged", 6.0, first, merged_into=strong)
    finding("superseded", "superseded", 5.6, first)
    finding("retired", "retired", 5.2, first, stalled=1, reshape="retired")
    finding("dropped", "dropped", 3.0, first)

    follow_up = brief(None, 2, "develop", [strong], "done", finished_at=at(22, 10))
    quote("filed_quote", strong, "We pay € 90 a month for this.", "payment", year=2026, brief_id=follow_up)
    quote(None, strong, "We need help with strong every single month.", "need", url="https://forum.example/strong", year=2026)
    quote("unfiled_quote", strong, "Onze leverancier doet dit gratis.", "new", year=2026, brief_id=follow_up, shows="against")
    quote("undated_quote", strong, "An old complaint without a date.", "need", url="https://forum.example/undated")
    quote(None, strong, "Something about the weather.", "no", url="https://forum.example/weather", year=0)
    for n in (1, 2):
        quote(None, rewritten, f"The list never matches the till, number {n}.", "need", url=f"https://forum.example/{n}", year=2026)
    add("translations", text="Onze leverancier doet dit gratis.", english="Our supplier does this for free.")
    add("translations", text="We pay € 90 a month for this.", english=None)

    done = brief("done_brief", 3, "explore", [], "done", source="trade forums", finished_at=at(23, 10))
    finding("unjudged", "new", None, done, 3)
    brief("failed_brief", 3, "jobs", [], "failed", error="timed out", finished_at=at(23, 10))
    brief("queued_brief", 3, "develop", [strong], "pending")
    brief("queued_explorer", 3, "explore", [], "pending", source="trade forums")

    add("calls", at=at(23, 10), role="worker", model="haiku", ok=1, seconds=61.5, turns=9, cost_usd=0.02)
    add("calls", at=at(23, 11), role="worker", model="haiku", ok=0, seconds=3.0, error="usage limit: you hit your limit")
    return ids
