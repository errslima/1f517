#!/usr/bin/env python3
"""Evolver: an evolutionary search for unmet demand, run on a Claude subscription through the Claude Code CLI.

Each generation:
  1. Planning: most briefs explore the least-searched cells of a niche grid (industry × customer type
     × region, see grid.py); an Opus call writes the rest: a follow-up for the ideas whose turn it is (develop),
     and briefs that look for a better idea next to a strong one (mutate).
  2. Haiku workers (`claude -p --model haiku`) each take a brief, search and read the web (webtools.py)
     and return findings with verbatim evidence quotes, which are checked against the pages.
  3. Opus judges the findings in batches, scores them and places each in the grid. The pool keeps up to
     three different ideas per industry × customer cell (MAP-Elites), so many niches survive side by side.
  4. Dossiers: every idea in the pool collects the verified evidence its follow-ups found, for and against.
     Haiku sorts each new quote: who is speaking, and whether it shows a price, a budget or a purchase (evidence.py).
     Opus files the new evidence and scores the whole dossier again; what could rule an idea out goes first. Every idea gets one follow-up before any idea
     gets a second; an idea whose score did not improve rests.
  5. Reshaping: when a weak idea comes to rest, Opus rewrites it around the gap its evidence does show, retires
     it, or keeps it as it is. A rewritten idea is judged like a new one.

Scores stand for demand alone. How well an idea suits the person who would run it, what they think of it, and a plan
for testing the ideas they like are in personal.py.

Evidence may be in any language; everything else is in English. Before judging, a Haiku call puts findings that a
worker wrote in another language into English; between generations it translates the quotes for the admin pages.
Quotes carry the year they were written where the page tells (dates.py): old ones count for less.

State lives in SQLite, so the loop resumes where it stopped, e.g. after a usage-limit pause.

Usage:
  evolver.py serve     run generations forever and serve the admin pages (the service)
  evolver.py run       run generations forever, without the web pages
  evolver.py once      run one generation and exit
  evolver.py status    show progress and recent calls
  evolver.py top [N]   show the best ideas with their evidence
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import zlib
from collections import Counter
from pathlib import Path

import claude_auth
import dates
import grid as gridlib
import webtools
from claude_auth import save_secret
from jsonfix import extract_json

if __name__ == "__main__":
    # web.py does `import evolver`; make that the running module, not a second copy with its own state.
    sys.modules.setdefault("evolver", sys.modules[__name__])

import evidence  # noqa: E402 - these two import this module in turn
import personal  # noqa: E402
from evidence import IN_DOSSIER  # noqa: E402
from personal import marked, rank, suits  # noqa: E402

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("EVOLVER_DATA", ROOT / "data"))
CLAUDE = os.environ.get("EVOLVER_CLAUDE", "claude")
WORKER_MODEL = os.environ.get("EVOLVER_WORKER_MODEL", "haiku")
STEER_MODEL = os.environ.get("EVOLVER_STEER_MODEL", "claude-opus-5-6")
ELITE_MAX = int(os.environ.get("EVOLVER_ELITE_MAX", "500"))  # safety cap; the grid sets the real pool size
JUDGE_BATCH = int(os.environ.get("EVOLVER_JUDGE_BATCH", "25"))
WORKER_TOOL_BUDGET = int(os.environ.get("EVOLVER_WORKER_TOOL_BUDGET", "20"))
CALL_TIMEOUT = int(os.environ.get("EVOLVER_CALL_TIMEOUT", "900"))
LIMIT_FALLBACK_WAIT = int(os.environ.get("EVOLVER_LIMIT_FALLBACK_WAIT", "1800"))

# Settings that can be changed on the admin page; environment variables give the defaults.
SETTINGS_DEFAULTS = {
    "focus": os.environ.get(
        "EVOLVER_FOCUS",
        "Services one technically skilled person could start offering within a few weeks, delivered "
        "online, where software and AI can do much of the work. Any country, any language.",
    ),
    "briefs_per_gen": int(os.environ.get("EVOLVER_BRIEFS_PER_GEN", "8")),
    "concurrency": int(os.environ.get("EVOLVER_CONCURRENCY", "3")),
    "interval_min": float(os.environ.get("EVOLVER_INTERVAL_MIN", "60")),
    "paused": False,
    "grid": gridlib.DEFAULT_GRID,
    "exploit_share": 0.4,      # share of each generation's workers that build on ideas (the rest explore)
    "home_share": 0.0,         # share of the exploring workers for the first region in the grid (0: all regions alike)
    "min_elite_score": 5.0,    # a finding needs at least this score to enter the idea pool
    "ideas_per_cell": 3,       # how many different ideas an industry × customer cell can hold
    "jobs_share": 0.35,        # share of the exploring workers that start from work people pay for
    "rest_after": 1,           # follow-up rounds without a better score before an idea rests
    "backfill_quotes": 160,    # quotes that were left over or are from before quotes were sorted: at most so many per rest (0: none)
    "profile": {},             # the person who would run the services, in their own words (personal.PROFILE)
}

DEVELOP_SHARE = 0.7        # of the workers that build on ideas: one idea's follow-up each; the rest look next to strong ideas
START_IDEAS = 20           # strong ideas shown to the planner to start from
MARKED_ROUNDS = 3          # an idea the person marked as interesting rests only after this many rounds without a better score
DOSSIER_QUOTES = 40        # most new quotes weighed per idea in one review
REVIEW_IDEAS, REVIEW_QUOTES = 8, 120  # size of one dossier review call
LEADER, STRAY_QUOTES = 6.5, 3  # without a follow-up, only an idea below this score with this many new quotes is scored again
OLD_SHARE, RECHECKS = 1 / 3, 8  # an idea with this share of old quotes is scored again, at most so many per generation
RESHAPE_BATCH, RESHAPE_BELOW = 5, 6.0  # ideas rewritten per generation; stronger ones only got worse from it
RESHAPE_TOLERANCE = 0.5    # a rewritten idea replaces the old one if it scores at most this much lower
FIRST_ROUND_BRIEF = (      # for a rewritten idea, if the planner writes none
    "This idea was just rewritten around a gap in its evidence and has had no research of its own yet. Find out whether the "
    "need holds in its new form: people with exactly this problem, what they pay for it today (freelance jobs, requests for quotes, 'I pay "
    "X for'), and what they say about the options they have. Look for evidence against it too.")
FOLLOW_UP_BRIEF = (        # for any other idea the planner leaves out
    "Find the evidence this idea is missing: {missing}. Look for people with exactly this problem, what they pay for it today "
    "and what they say about the options they have, and for evidence against the idea.")
SEARCH_BUDGET = int(os.environ.get("EVOLVER_SEARCH_BUDGET", "5"))  # searches per worker
SEARCH_CHECK_SECONDS = 300 # how long a check of the search service stays valid
SEARCH_RECHECK_SECONDS = 600  # the same, once it has stopped answering
SEARCHES_A_DAY = int(os.environ.get("EVOLVER_SEARCHES_A_DAY", "3100"))  # with a key: 100,000 a month, less a small reserve
BACKUP_REST = 3            # with Claude's own search a generation uses about 3 times more of the plan: rest longer too
IMPROVEMENT = 0.2          # a smaller rise is noise, not progress
TRANSLATE_TEXTS, TRANSLATE_CHARS = 40, 8000  # size of one translation call
IDEA_TEXTS = ("title", "customer", "pain", "current_workaround", "willingness_to_pay", "service_idea")

# What the loop is doing right now, for the dashboard.
STATE: dict = {"phase": "starting", "detail": "", "since": None, "until": None}
WAKE = threading.Event()  # set by the admin page to cut a wait short (settings changed, run now, login)

WORKER_SYSTEM = (ROOT / "prompts" / "worker.md").read_text()
RUBRIC = (ROOT / "prompts" / "rubric.md").read_text().strip()
JUDGE_SYSTEM = (ROOT / "prompts" / "judge.md").read_text().replace("{{rubric}}", RUBRIC)
RESHAPE_SYSTEM = (ROOT / "prompts" / "reshape.md").read_text()
DOSSIER_SYSTEM = (ROOT / "prompts" / "dossier.md").read_text().replace("{{rubric}}", RUBRIC)
PLAN_SYSTEM = (ROOT / "prompts" / "plan.md").read_text()
TRANSLATE_SYSTEM = (ROOT / "prompts" / "translate.md").read_text()


def log(msg: str) -> None:
    print(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def set_state(phase: str, detail: str = "", until: dt.datetime | None = None) -> None:
    STATE.update(phase=phase, detail=detail, since=now_iso(), until=until.isoformat(timespec="seconds") if until else None)


# --- storage -----------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS generations (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, assessment TEXT
);
CREATE TABLE IF NOT EXISTS briefs (
  id INTEGER PRIMARY KEY, generation INTEGER NOT NULL, kind TEXT, parents TEXT, brief TEXT,
  status TEXT NOT NULL DEFAULT 'pending', notes TEXT, error TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS findings (
  id INTEGER PRIMARY KEY, generation INTEGER NOT NULL, brief_id INTEGER, parents TEXT, data TEXT,
  quotes_total INTEGER, quotes_verified INTEGER, verification TEXT,
  status TEXT NOT NULL DEFAULT 'new', score REAL, reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY, idea INTEGER NOT NULL, source_finding INTEGER, brief_id INTEGER, generation INTEGER,
  url TEXT, quote TEXT, shows TEXT, verdict TEXT NOT NULL DEFAULT 'new', year INTEGER, UNIQUE (idea, url, quote)
);
CREATE TABLE IF NOT EXISTS translations (text TEXT PRIMARY KEY, english TEXT);  -- english is NULL if the text is in English
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY, at TEXT, role TEXT, model TEXT, ok INTEGER, seconds REAL, turns INTEGER,
  cost_usd REAL, error TEXT
);
-- What the person offers, and what happened when they tried to sell it (experiments.py). Money in cents, time in minutes.
-- Days (..._on) are calendar dates without a time zone; moments (..._at) are in UTC. request_id: the form that made the row,
-- so that sending it twice makes one row.
CREATE TABLE IF NOT EXISTS offers (
  id INTEGER PRIMARY KEY, finding_id INTEGER, title TEXT NOT NULL, created_at TEXT NOT NULL, archived_at TEXT,
  request_id TEXT NOT NULL UNIQUE
);
-- written_by: user or model. scenarios: JSON {conservative, base, optimistic}, each as economics.py takes it. sources: JSON
-- list of texts. frozen_at: a test uses this version, so it never changes again.
CREATE TABLE IF NOT EXISTS offer_versions (
  id INTEGER PRIMARY KEY, offer_id INTEGER NOT NULL, revision INTEGER NOT NULL, written_by TEXT NOT NULL,
  buyer TEXT, trigger_event TEXT, deliverable TEXT, exclusions TEXT, channel TEXT, fee_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'EUR', turnaround TEXT, scenarios TEXT, sources TEXT,
  created_at TEXT NOT NULL, changed_at TEXT NOT NULL, frozen_at TEXT, request_id TEXT NOT NULL UNIQUE, UNIQUE (offer_id, revision)
);
-- status: draft, active, review, closed. question: what the person wants to find out. rules: JSON {go, stop}.
-- forecast: the scenarios as they were at the start. context: JSON, the idea and its place in the list at the start.
CREATE TABLE IF NOT EXISTS experiments (
  id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'draft', started_on TEXT, review_on TEXT,
  question TEXT, next_action TEXT, limit_minutes INTEGER, limit_cents INTEGER, target_cents INTEGER, rules TEXT, forecast TEXT,
  context TEXT, decision TEXT, decision_reason TEXT, obstacle TEXT, closed_on TEXT, created_at TEXT NOT NULL, archived_at TEXT,
  request_id TEXT NOT NULL UNIQUE
);
-- buyer_key: a label such as controller-1, the same in every test. How far someone came follows from the entries.
CREATE TABLE IF NOT EXISTS prospects (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, buyer_key TEXT NOT NULL, role TEXT NOT NULL, channel TEXT, note TEXT,
  created_at TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, UNIQUE (experiment_id, buyer_key)
);
-- The agreed amount, the date, payments, delivery and hours of an order are entries: see experiments.orders().
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, prospect_id INTEGER NOT NULL, buyer_key TEXT NOT NULL,
  currency TEXT NOT NULL DEFAULT 'EUR', created_at TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE
);
-- Entries are never changed or deleted. replaces: this entry corrects that one; only the last version counts.
CREATE TABLE IF NOT EXISTS experiment_events (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, prospect_id INTEGER, order_id INTEGER, kind TEXT NOT NULL,
  happened_on TEXT NOT NULL, entered_at TEXT NOT NULL, amount_cents INTEGER, minutes INTEGER, category TEXT, reason TEXT, note TEXT,
  request_id TEXT NOT NULL UNIQUE, replaces INTEGER UNIQUE
);
"""


def db() -> sqlite3.Connection:
    """A connection to the database. Called for every page and every worker, so it only looks at the version number there;
    when that differs from this program's, the tables are brought up to date first."""
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA / "evolver.sqlite3", timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")  # worker threads log calls on their own connections
        if not _up_to_date(conn):
            _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


_MIGRATIONS = {
    "briefs": ["industry TEXT", "customer TEXT", "region TEXT", "source TEXT", "attempts INTEGER NOT NULL DEFAULT 0"],
    # dossier: JSON {missing, payment, competitors}; peak: best score so far; stalled: rounds without a new
    # peak; reviewed_gen: last generation whose round was counted; history: JSON [[generation, score], ...]
    "findings": ["industry TEXT", "customer_type TEXT", "region TEXT", "merged_into INTEGER", "dossier TEXT",
                 "peak REAL", "stalled INTEGER NOT NULL DEFAULT 0", "reviewed_gen INTEGER", "history TEXT", "reshape TEXT",
                 "english INTEGER NOT NULL DEFAULT 0",  # 1: its texts were checked and are in English
                 "recheck INTEGER NOT NULL DEFAULT 0",  # 1: score it again, because many of its quotes turned out old
                 # personal.py: how well it suits the person, for which version of their profile; their vote; the test plan
                 "fit REAL", "fit_reason TEXT", "fit_key TEXT", "vote INTEGER", "vote_note TEXT", "voted_at TEXT",
                 "plan TEXT", "plan_at TEXT",
                 # evidence.py: why the idea is on hold (JSON: why, quotes, by, since); the newest quote when the person lifted it
                 "hold TEXT", "hold_lifted INTEGER"],
    "evidence": ["year INTEGER",  # when the quote was written; 0: nothing on the page tells, NULL: not looked at yet
                 "matched TEXT",  # where the quote was found: page, or search_excerpt (the text of a search result); NULL: not recorded
                 # evidence.py. triage: pending, done, failed; NULL: from before quotes were sorted. tries: failed attempts
                 "triage TEXT", "tries INTEGER NOT NULL DEFAULT 0",
                 # What triage found: the heading it suggests (or no), could it rule out the idea, who speaks, what kind of money it
                 # is about, for what work and where, how much, in what currency, per what, when, and who is behind the quote
                 "suggests TEXT", "serious INTEGER NOT NULL DEFAULT 0", "speaker TEXT", "kind TEXT", "task TEXT", "market TEXT",
                 "amount_from REAL", "amount_to REAL", "currency TEXT", "unit TEXT", "dated TEXT", "who TEXT",
                 # party: the lowest id of the quotes from the same buyer, seller or incident; party_sure: surely not another party
                 "party INTEGER", "party_sure INTEGER NOT NULL DEFAULT 0",
                 # flagged: when the person asked to check it again; weighed: the generation whose review filed it;
                 # left_out: reviews that were asked about it and said nothing
                 "flagged TEXT", "weighed INTEGER", "left_out INTEGER NOT NULL DEFAULT 0"],
    "generations": ["top_score REAL", "top10 REAL", "top10_you REAL",  # top10_you: with the fit taken into account
                    "rubric INTEGER"],  # the version of the scale its scores were given on (evidence.RUBRIC_VERSION); NULL: 1
}
# Finding status: new, requeue (to be judged again), elite (an idea in the pool), merged (its evidence went to the
# idea it repeats), superseded (pushed out of a full cell), reshaped (replaced by a rewritten version), retired, dropped,
# declined (the person said it is not for them).
# reshape: what became of an idea when it came to rest: "kept", "retired" or the id of the rewritten version.
# Brief status: pending, done, failed, void (ran while search was down in December 2026; its cell counts as unexplored).
# Evidence verdict: new, need, payment, gap, against (in the dossier); no (not relevant), skipped (never weighed).

# Indexes run after the columns above, so that they can use them.
INDEXES = """
CREATE INDEX IF NOT EXISTS experiments_by_status ON experiments (status, review_on);
CREATE INDEX IF NOT EXISTS experiments_by_version ON experiments (version_id);
CREATE INDEX IF NOT EXISTS events_by_experiment ON experiment_events (experiment_id, happened_on);
CREATE INDEX IF NOT EXISTS events_by_order ON experiment_events (order_id);
CREATE INDEX IF NOT EXISTS orders_by_buyer ON orders (buyer_key);
CREATE INDEX IF NOT EXISTS orders_by_experiment ON orders (experiment_id);
CREATE INDEX IF NOT EXISTS prospects_by_buyer ON prospects (buyer_key);
CREATE INDEX IF NOT EXISTS evidence_triage ON evidence (triage, verdict);
"""


class SchemaError(Exception):
    """The database could not be brought up to date."""


def schema_version() -> int:
    """Changes by itself whenever the tables, columns or indexes above do. SQLite keeps 31 bits of it; 0 is a database that
    was never brought up to date."""
    return zlib.crc32(json.dumps([SCHEMA, _MIGRATIONS, INDEXES]).encode()) & 0x7FFFFFFF or 1


def _up_to_date(conn) -> bool:
    return conn.execute("PRAGMA user_version").fetchone()[0] == schema_version()


def _statements(script: str):
    """The statements of a script one by one: executescript() would end the transaction they have to share."""
    part = ""
    for line in script.splitlines(keepends=True):
        part += line
        if sqlite3.complete_statement(part):
            yield part
            part = ""
    rest = re.sub(r"--.*", "", part).strip()
    if rest:  # it would be skipped, and the version number would say that all is well
        raise sqlite3.ProgrammingError(f"no semicolon after “{rest[:80]}”")


def _migrate(conn) -> None:
    """Add the tables, columns and indexes that are missing. Everything happens or nothing does, and it can run any number
    of times. Other programs and threads that come along meanwhile wait, and then find it done."""
    doing = "waiting for other programs that use it"
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not _up_to_date(conn):
            doing = "creating the tables"
            for statement in _statements(SCHEMA):
                conn.execute(statement)
            for table, columns in _MIGRATIONS.items():
                have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                for col in columns:
                    if col.split()[0] not in have:
                        doing = f"adding the column {col.split()[0]} to {table}"
                        try:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
                        except sqlite3.OperationalError as e:
                            if "duplicate column name" not in str(e):  # there already: nothing to do
                                raise
            doing = "creating the indexes"
            for statement in _statements(INDEXES):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {schema_version()}")
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        raise SchemaError(f"The database in {DATA} could not be brought up to date: {doing} failed ({e}). "
                          "Nothing in it was changed.") from e


def get_settings(conn) -> dict:
    out = dict(SETTINGS_DEFAULTS)
    for row in conn.execute("SELECT key, value FROM settings"):
        if row["key"] in out:
            out[row["key"]] = json.loads(row["value"])
    return out


def save_settings(conn, values: dict) -> None:
    with conn:
        for key, value in values.items():
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))


def get_meta(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"meta:{key}",)).fetchone()
    return json.loads(row["value"]) if row else default


def set_meta(conn, key: str, value) -> None:
    with conn:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (f"meta:{key}", json.dumps(value)))


def record_call(conn, role, model, ok, seconds, turns=None, cost=None, error=None) -> None:
    conn.execute(
        "INSERT INTO calls (at, role, model, ok, seconds, turns, cost_usd, error) VALUES (?,?,?,?,?,?,?,?)",
        (now_iso(), role, model, int(ok), round(seconds, 1), turns, cost, (error or "")[:500] or None),
    )
    conn.commit()


# --- calling Claude Code -----------------------------------------------------------------------

class UsageLimit(Exception):
    def __init__(self, message: str, resume_at: dt.datetime):
        super().__init__(message)
        self.resume_at = resume_at


class ClaudeError(Exception):
    pass


class ClaudeAuthError(ClaudeError):
    """The subscription login is missing, expired or revoked."""


_LIMIT_RE = re.compile(r"hit your [\w ]*limit[^\n\"]*?resets ([^\n\"]+)", re.I)
_TIME_RE = re.compile(r"(?:(mon|tue|wed|thu|fri|sat|sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)
_AUTH_RE = re.compile(r"invalid api key|authentication_error|oauth token (has expired|is invalid)|please run /login|"
                      r"not logged in|invalid bearer token|401 unauthorized", re.I)
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse_reset(text: str, now: dt.datetime | None = None) -> dt.datetime:
    """Turn 'resets 3:45pm' / 'resets Mon 12:00am' (the CLI's local time) into a datetime, plus a margin."""
    now = now or dt.datetime.now().astimezone()
    m = _TIME_RE.search(text)
    if not m:
        return now + dt.timedelta(seconds=LIMIT_FALLBACK_WAIT)
    day, hour, minute, ampm = m.group(1), int(m.group(2)) % 12, int(m.group(3) or 0), m.group(4).lower()
    hour += 12 if ampm == "pm" else 0
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day:
        target += dt.timedelta(days=(_DAYS.index(day.lower()) - now.weekday()) % 7)
    if target <= now:
        target += dt.timedelta(days=7 if day else 1)
    return min(target, now + dt.timedelta(days=8)) + dt.timedelta(minutes=3)


def run_claude(conn, role: str, model: str, system: str, prompt: str, *, web_tools: bool = False,
               own_search: bool = False, hn: bool = True, brief: int | None = None, max_turns: int | None = None) -> str:
    """Run one `claude -p` call and return the final text. Raises UsageLimit or ClaudeError.
    With `own_search`, the model searches with Claude Code's built-in WebSearch instead of the search service."""
    cmd = [
        CLAUDE, "-p", "--model", model, "--output-format", "json",
        "--system-prompt", system,
        "--tools", "WebSearch" if web_tools and own_search else "",  # no other built-in tools (no Bash, no files)
        "--setting-sources", "",       # ignore any settings files on the machine
        "--no-session-persistence",
    ]
    if web_tools:
        mcp = {"mcpServers": {"web": {
            "command": sys.executable,
            "args": [str(ROOT / "webtools.py")],
            "env": {"EVOLVER_TOOL_LOG": str(DATA / "tools.log"), "EVOLVER_SITES_FILE": str(DATA / "sites.json"),
                    "EVOLVER_SEARCH_KEY_FILE": str(DATA / SEARCH_KEY), "EVOLVER_SEARCH_BUDGET": str(SEARCH_BUDGET),
                    "EVOLVER_SEARCH_PACE_FILE": str(DATA / SEARCH_PACE),
                    "EVOLVER_SEEN_FILE": str(seen_file(brief)), "EVOLVER_SEARCH": "0" if own_search else "1",
                    "EVOLVER_HN": "1" if hn else "0", "EVOLVER_BRIEF": str(brief or "")},
        }}}
        cmd += ["--mcp-config", json.dumps(mcp), "--strict-mcp-config",
                "--allowedTools", ("WebSearch" if own_search else "mcp__web__search") + ",mcp__web__fetch"
                + (",mcp__web__hn_search" if hn else "")]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]

    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["DISABLE_AUTOUPDATER"] = "1"
    token = claude_auth.load_token(DATA)
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    sandbox = DATA / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=CALL_TIMEOUT,
                              cwd=sandbox, env=env)
    except subprocess.TimeoutExpired:
        record_call(conn, role, model, False, time.monotonic() - started, error="timeout")
        raise ClaudeError(f"timed out after {CALL_TIMEOUT}s") from None
    seconds = time.monotonic() - started

    out = proc.stdout.strip()
    try:
        data = json.loads(out) if out else {}
    except json.JSONDecodeError:
        data = {}
    result = data.get("result") or ""
    blob = "\n".join([result, proc.stdout[-2000:], proc.stderr[-2000:]])

    m = _LIMIT_RE.search(blob)
    if m and (proc.returncode != 0 or data.get("is_error") or not data):
        resume = parse_reset(m.group(1))
        record_call(conn, role, model, False, seconds, error=f"usage limit: {m.group(0)}")
        raise UsageLimit(m.group(0).strip(), resume)

    turns, cost = data.get("num_turns"), data.get("total_cost_usd")
    if proc.returncode != 0 or data.get("is_error") or not result:
        err = data.get("subtype") or result or proc.stderr.strip()[-500:] or f"exit {proc.returncode}"
        if data.get("subtype") in (None, "success") and _AUTH_RE.search(blob):
            err = (result or proc.stderr.strip())[-300:]
            record_call(conn, role, model, False, seconds, turns, cost, f"login: {err}")
            raise ClaudeAuthError(str(err))
        record_call(conn, role, model, False, seconds, turns, cost, err)
        raise ClaudeError(str(err)[:500])
    record_call(conn, role, model, True, seconds, turns, cost)
    if web_tools and own_search:
        n = sum(u.get("webSearchRequests") or 0 for u in (data.get("modelUsage") or {}).values())
        with open(DATA / "tools.log", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time(), 1), "brief": brief or 0, "tool": "WebSearch", "via": "claude", "n": n}) + "\n")
    return result


# --- quote verification ------------------------------------------------------------------------

def _squash(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in text if ch.isalnum())


def _on_page(quote: str, page: str) -> bool:
    """Is the quote on the page (both squashed)? A short quote proves nothing, unless it names a price ("£249 one-off").
    The numbers in it must then match in full: "50 a month" is not "250 a month"."""
    if len(quote) >= 20:
        return quote in page
    if len(quote) < 8 or not any(ch.isdigit() for ch in quote):
        return False
    before, after = r"(?<!\d)" if quote[0].isdigit() else "", r"(?!\d)" if quote[-1].isdigit() else ""
    return re.search(before + re.escape(quote) + after, page) is not None


def verify_evidence(offered: list[dict], page_cache: dict, limit: int = 6, seen: dict | None = None) -> list[dict]:
    """Mark each {url, quote} as verified if the quote (ignoring case, spacing, punctuation) is on the page.

    Some sites, such as Reddit, cannot be opened from here. For those the text that came with the worker's search
    results decides (`seen`). It joins separate passages of the page, so the quote must lie within one paragraph.
    A verified quote gets the `year` it was written, or 0 if nothing tells, and `matched`: whether it was found on the
    page or in a search_excerpt."""
    checked = []
    for item in offered[:limit]:
        url, quote = str(item.get("url", "")).strip(), str(item.get("quote", "")).strip()
        status, squashed, written = "unverified", _squash(quote), {}
        if url and squashed:
            if url not in page_cache:
                try:
                    title, text = webtools.fetch_text(url)
                    page_cache[url] = (_squash(f"{title} {text}"), dates.PageDates(text)) if len(text) >= webtools.TINY_PAGE else None
                except Exception:  # noqa: BLE001
                    page_cache[url] = None
            page, (shown, published) = page_cache[url], (seen or {}).get(webtools.page_key(url), ((), ""))
            if page is not None:
                found = _on_page(squashed, page[0])
            else:
                found = any(_on_page(squashed, _squash(paragraph)) for paragraph in shown)
            status = "verified" if found else "unreachable" if page is None and not shown else "unverified"
            if found:
                written = {"year": dates.year_written(url, quote, page and page[1], published) or 0,
                           "matched": "search_excerpt" if page is None else "page"}
        by = " ".join(str(item.get("by") or "").split())[:120]  # the worker's word for who says it
        checked.append({"url": url, "quote": quote, "status": status, **({"by": by} if by else {}), **written})
    return checked


# --- workers -----------------------------------------------------------------------------------

def compact_finding(row: sqlite3.Row, with_quotes: bool = False) -> dict:
    data = json.loads(row["data"])
    out = {
        "id": row["id"],
        "generation": row["generation"],
        "score": row["score"],
        "title": data.get("title"),
        "customer": data.get("customer"),
        "pain": data.get("pain"),
        "current_workaround": data.get("current_workaround"),
        "willingness_to_pay": data.get("willingness_to_pay"),
        "service_idea": data.get("service_idea"),
        "quotes_verified": f"{row['quotes_verified']}/{row['quotes_total']}",
    }
    if row["industry"]:
        out["cell"] = {"industry": row["industry"], "customer": row["customer_type"], "region": row["region"]}
    if with_quotes:
        out["evidence"] = [{"n": n, **{k: v for k, v in e.items() if k != "matched" and (k != "year" or v)}}
                           for n, e in enumerate(json.loads(row["verification"] or "[]"), 1)]
    else:
        out["sources"] = [e["url"] for e in json.loads(row["verification"] or "[]")]
    return out


def dossier_rows(conn, idea: int) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM evidence WHERE idea=? AND verdict IN ({','.join('?' * len(IN_DOSSIER))}) ORDER BY id",
                        (idea, *IN_DOSSIER)).fetchall()


def dossier_summary(conn, row: sqlite3.Row) -> dict:
    """What a planner or worker needs to know about an idea: the idea itself, what its dossier holds, what is missing."""
    out = compact_finding(row)
    own_sources = out.pop("sources")
    notes = json.loads(row["dossier"] or "{}")
    filed = dossier_rows(conn, row["id"])
    if filed:
        out.pop("quotes_verified")
        out["dossier"] = {"pages": len({r["url"] for r in filed}), **Counter(r["verdict"] for r in filed),
                          "money": evidence.in_words(evidence.tally(filed))}
    if evidence.on_hold(row):
        out["on_hold"] = evidence.on_hold(row)
    out["judge"] = row["reason"]
    out.update({k: notes[k] for k in ("missing", "payment", "competitors") if notes.get(k)})
    out["sources"] = sorted({r["url"] for r in filed} | set(own_sources))
    return out


def worker_prompt(conn, brief: sqlite3.Row, sites: "SiteHints") -> str:
    parts = [f"Your research brief:\n\n{brief['brief']}"]
    parents = json.loads(brief["parents"] or "[]")
    rows = conn.execute(f"SELECT * FROM findings WHERE id IN ({','.join('?' * len(parents))})", parents).fetchall()
    if rows:
        parts.append("It builds on these ideas. `sources` lists the pages already used: find evidence elsewhere.\n"
                     + json.dumps([dossier_summary(conn, r) for r in rows], ensure_ascii=False, indent=1))
        if brief["kind"] == "develop":
            parts.append(f"Your main job is evidence for the dossier of idea {parents[0]}, above all what its `missing` "
                         "asks for. Return that evidence in `idea_evidence`, including evidence against the idea. "
                         "Use `findings` only for a clearly different opportunity you come across.")
    if gridlib.hn_fits(brief["industry"], brief["customer"], brief["region"]):
        parts.append("You also have `hn_search`: Hacker News comments in full, ready to quote. Use 2 or 3 plain keywords "
                     "per search, because every word must match. It suits software and freelance topics; if two "
                     "searches bring nothing useful, leave it.")
    hosts = sites.suggest(brief["industry"], brief["region"])
    if hosts:
        parts.append("Sites that gave good evidence for related topics before: " + ", ".join(hosts) + ". Try a `site:` search "
                     "on the ones that fit this brief, but look beyond them too.")
    parts.append(f"Use at most {WORKER_TOOL_BUDGET} tool calls in total, at most {SEARCH_BUDGET} of them web searches, "
                 "then give your JSON answer.")
    return "\n\n".join(parts)


class SiteHints:
    """Which sites have given verified evidence before, by industry and language."""

    def __init__(self, conn):
        self.uses = []  # (host, industry, language, score)
        for r in conn.execute("SELECT industry, region, score, verification FROM findings WHERE score IS NOT NULL"
                              " AND industry IS NOT NULL AND quotes_verified > 0"):
            hosts = {webtools.host_of(e["url"]) for e in json.loads(r["verification"]) if e["status"] == "verified"}
            self.uses += [(h, r["industry"], gridlib.language(r["region"]), r["score"])
                          for h in hosts if h and h != "news.ycombinator.com"]

    def suggest(self, industry: str | None, region: str | None, n: int = 6) -> list[str]:
        """Sites used at least twice in this language, best average score first; the same industry goes first."""
        def ranked(uses):
            scores: dict[str, list[float]] = {}
            for host, _, _, score in uses:
                scores.setdefault(host, []).append(score)
            means = {h: sum(v) / len(v) for h, v in scores.items() if len(v) >= 2}
            return sorted((h for h, m in means.items() if m >= 3.5), key=lambda h: -means[h])
        mine = [u for u in self.uses if u[2] == gridlib.language(region)]
        same = ranked(u for u in mine if u[1] == industry)[:n - 2]
        return same + [h for h in ranked(mine) if h not in same][:n - len(same) if not industry else 2]


def read_reply(conn, text: str) -> dict:
    """Parse a worker's JSON; if even the tolerant parser fails, have the small model rewrite it once."""
    try:
        return extract_json(text)
    except ValueError as first:
        log(f"  worker reply was not JSON ({first}); asking for a repair")
        try:
            fixed = run_claude(conn, "repair", WORKER_MODEL, "You repair broken JSON. Reply with only the corrected JSON "
                               "object: same keys, same text, valid syntax. If there is no JSON in the input, reply "
                               '{"findings": []}.', text[:60000], max_turns=1)
            return extract_json(fixed)
        except ValueError as e:
            raise ClaudeError(f"worker reply was not JSON: {e}: {text[:300]}") from None


# --- web search: the search service, or Claude's own search when the service refuses ---------------

SEARCH_KEY = "search-key"  # file in the data directory with the optional API key
SEARCH_PACE = "search.pace"  # when the last search was sent, shared by all workers

# How each kind of search works, for the workers' instructions.
SEARCH_HELP = {
    "service": "- `search`: web search. Describe what you are looking for in plain words, in the language of the pages you "
               "want. Exact phrases in quotes, `site:example.com`, `OR` and `-word` also work. Each result comes with text "
               "copied from the page, which you can quote. Results marked \"cannot be opened\" (Reddit, Trustpilot and "
               "others) can only be quoted from that text; search again with other words to see more of such a page.",
    "claude": "- `WebSearch`: web search. It returns only titles and links, so open a page with `fetch` before you quote it. "
              "To search certain sites, pass `allowed_domains`. Leave out Reddit, Stack Exchange, Trustpilot, G2, Capterra, "
              "Upwork and Facebook: `fetch` cannot open them.",
}

# This process asks the service too (health check, trying a new key): with the same key and pace as the workers.
webtools.SEARCH_KEY_FILE, webtools.SEARCH_PACE_FILE = str(DATA / SEARCH_KEY), str(DATA / SEARCH_PACE)

SERVICE = {"at": 0.0, "problem": ""}  # when the search service was last asked, and why it cannot be used
_service_lock = threading.Lock()


def seen_file(brief: int | None) -> Path:
    return DATA / f"seen-{brief or 0}.jsonl"


def search_problem(recheck: bool = False) -> str:
    """Why the search service cannot be used right now; empty if it works. Asked once every few minutes, and it gets
    a minute to recover from a hiccup: switching to Claude's own search costs far more."""
    with _service_lock:
        valid = SEARCH_RECHECK_SECONDS if SERVICE["problem"] else SEARCH_CHECK_SECONDS
        if recheck or not SERVICE["at"] or time.monotonic() - SERVICE["at"] > valid:
            try:
                results = webtools.search("small business owners forum", 1, retries=3, timeout=15)
                problem = "" if results else "it returned no results"
            except Exception as e:  # noqa: BLE001
                problem = str(e)[:300]
            if problem != SERVICE["problem"]:
                log(f"the search service does not answer ({problem}); workers use Claude's own search" if problem
                    else "the search service answers again")
            SERVICE.update(at=time.monotonic(), problem=problem)
        return SERVICE["problem"]


def count_searches(since: float, until: float = float("inf")) -> Counter:
    """Searches between two moments (Unix time): `keenable` (the search service) and `claude` (Claude's own search)."""
    counts: Counter = Counter()
    try:
        with open(DATA / "tools.log", "rb") as f:
            # The log is in order of time and grows by megabytes a day: look up where `since` is, and read from there.
            low, high = 0, f.seek(0, os.SEEK_END)
            while high - low > 100_000:
                middle = (low + high) // 2
                f.seek(middle)
                f.readline()
                written = re.match(rb'\{"t": ([\d.]+)', f.readline())
                if written and float(written[1]) < since - 60:  # lines from two processes can be slightly out of order
                    low = middle
                else:
                    high = middle
            f.seek(low)
            for line in f:
                if b'"via": "' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue  # a line cut short, by a crash or by starting halfway
                if since < entry["t"] <= until:
                    counts[entry["via"]] += entry["n"] if entry["via"] == "claude" else 1
    except OSError:
        pass
    return counts


def searches_left() -> int | None:
    """Free searches left, as the service said in its last answer to a worker."""
    try:
        with open(DATA / "tools.log", "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 200_000))
            said = re.findall(rb'"left": (\d+)\}', f.read())
    except OSError:
        return None
    return int(said[-1]) if said else None


def searches_refused(brief: int, offset: int) -> bool:
    """Did the search service turn this worker away? Reads the tool log from `offset`."""
    try:
        with open(DATA / "tools.log", encoding="utf-8") as f:
            f.seek(offset)
            return any(f'"brief": {brief},' in line and '"refused"' in line for line in f)
    except OSError:
        return False


def run_worker(prompt: str, hn: bool = True, parents: list[int] | None = None, brief: int = 0) -> tuple[dict, list, list]:
    """Runs in a thread: one worker call plus quote verification. Uses its own DB connection for call logging.
    Returns the reply, the findings with their checked quotes, and the verified evidence for existing ideas."""
    log_file, seen_path = DATA / "tools.log", seen_file(brief)
    conn = db()
    try:
        for attempt in (1, 2):
            own_search = bool(search_problem())
            offset = log_file.stat().st_size if log_file.exists() else 0
            seen_path.unlink(missing_ok=True)
            text = run_claude(conn, "worker", WORKER_MODEL,
                              WORKER_SYSTEM.replace("{{search}}", SEARCH_HELP["claude" if own_search else "service"]),
                              prompt, web_tools=True, own_search=own_search, hn=hn, brief=brief,
                              max_turns=WORKER_TOOL_BUDGET + 8)
            reply = read_reply(conn, text)
            seen = webtools.seen_text(seen_path)
            if not searches_refused(brief, offset):
                break
            search_problem(recheck=True)  # the service gave out halfway: once more, with whichever search works now
    finally:
        conn.close()
        seen_path.unlink(missing_ok=True)
    page_cache: dict = {}
    findings = []
    for f in (reply.get("findings") or [])[:3]:
        if not isinstance(f, dict) or not f.get("title"):
            continue
        checked = verify_evidence([e for e in (f.get("evidence") or []) if isinstance(e, dict)], page_cache, seen=seen)
        paid = f.pop("payment_quotes", None)
        paid = [checked[n - 1]["quote"] for n in (paid if isinstance(paid, list) else [])
                if isinstance(n, int) and 1 <= n <= len(checked) and checked[n - 1]["status"] == "verified"]
        f["willingness_to_pay"] = evidence.supported(str(f.get("willingness_to_pay") or ""), paid)
        findings.append((f, checked))
    offered = [e for e in (reply.get("idea_evidence") or []) if isinstance(e, dict)][:12] if parents else []
    for_ideas = []
    for item, checked in zip(offered, verify_evidence(offered, page_cache, limit=12, seen=seen)):
        if checked["status"] == "verified":
            idea = item.get("idea") if item.get("idea") in parents else parents[0]
            for_ideas.append((idea, checked["url"], checked["quote"], str(item.get("shows") or "")[:20], checked["year"],
                              checked["matched"], checked.get("by")))
    return reply, findings, for_ideas


def learn_sites() -> None:
    """Refresh the list of sites that refuse automated reading, so workers stop spending tool calls on them."""
    hosts = webtools.learn_unreadable(DATA / "tools.log")
    webtools.set_unreadable(hosts)
    (DATA / "sites.json").write_text(json.dumps({"updated": now_iso(), "unreadable": hosts}, indent=1))
    log(f"{len(hosts)} sites refuse automated reading and will be skipped")


def run_briefs(conn, generation: int) -> None:
    concurrency = max(1, int(get_settings(conn)["concurrency"]))
    pending = conn.execute(
        "SELECT * FROM briefs WHERE generation = ? AND status = 'pending' ORDER BY id", (generation,)
    ).fetchall()
    if not pending:
        return
    log(f"gen {generation}: running {len(pending)} workers ({concurrency} at a time)")
    set_state("researching", f"generation {generation}: 0 of {len(pending)} workers done")
    learn_sites()
    sites = SiteHints(conn)
    limit_hit: UsageLimit | None = None
    auth_failed: ClaudeAuthError | None = None
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(run_worker, worker_prompt(conn, b, sites),
                               gridlib.hn_fits(b["industry"], b["customer"], b["region"]),
                               json.loads(b["parents"] or "[]"), b["id"]): b for b in pending}
        for fut in concurrent.futures.as_completed(futures):
            brief = futures[fut]
            done += 1
            set_state("researching", f"generation {generation}: {done} of {len(pending)} workers done")
            try:
                reply, findings, for_ideas = fut.result()
            except UsageLimit as e:
                limit_hit = limit_hit or e  # leave the brief pending; it reruns after the reset
                continue
            except ClaudeAuthError as e:
                auth_failed = auth_failed or e  # leave it pending; it reruns after a new login
                continue
            except ClaudeError as e:
                log(f"  brief {brief['id']} failed: {e}")
                conn.execute("UPDATE briefs SET status='failed', error=?, finished_at=? WHERE id=?",
                             (str(e)[:1000], now_iso(), brief["id"]))
                conn.commit()
                continue
            for f, checked in findings:
                conn.execute(
                    "INSERT INTO findings (generation, brief_id, parents, data, quotes_total, quotes_verified,"
                    " verification, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (generation, brief["id"], brief["parents"], json.dumps(f, ensure_ascii=False), len(checked),
                     sum(c["status"] == "verified" for c in checked), json.dumps(checked, ensure_ascii=False),
                     now_iso()),
                )
            conn.executemany("INSERT OR IGNORE INTO evidence (idea, brief_id, generation, url, quote, shows, year, matched, who, triage)"
                             " VALUES (?,?,?,?,?,?,?,?,?,'pending')", [(idea, brief["id"], generation, *quote) for idea, *quote in for_ideas])
            conn.execute("UPDATE briefs SET status='done', notes=?, finished_at=? WHERE id=?",
                         (str(reply.get("notes") or "")[:1000], now_iso(), brief["id"]))
            conn.commit()
            verified = sum(1 for _, c in findings if any(x["status"] == "verified" for x in c))
            log(f"  brief {brief['id']} ({brief['kind']}): {len(findings)} findings, {verified} with verified evidence"
                + (f"; {len(for_ideas)} quotes for existing ideas" if for_ideas else ""))
    if auth_failed:
        raise auth_failed
    if limit_hit:
        raise limit_hit


# --- the age of quotes -------------------------------------------------------------------------------

def date_quotes(conn, stop=lambda: False) -> int:
    """New quotes get their year when they are checked; this is for the ones filed before that. Opens each page once, the
    best ideas first. An idea that turns out to rest on old quotes is scored again. Returns how many quotes were looked at."""
    pages: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT e.id, e.idea, e.url, e.quote, e.verdict FROM evidence e JOIN findings f ON f.id=e.idea WHERE e.year IS NULL"
                          f" AND f.status='elite' AND e.verdict IN ({','.join('?' * len(evidence.SHOWN))}) ORDER BY f.score DESC, e.id", evidence.SHOWN):
        pages.setdefault(r["url"], []).append(r)
    next_turn: dict[str, float] = {}  # per site: one page every second and a half
    lock = threading.Lock()

    def look(url: str) -> dates.PageDates | None:
        if dates.reddit_year(url):
            return None
        with lock:
            host = webtools.host_of(url)
            turn = max(time.monotonic(), next_turn.get(host, 0.0))
            next_turn[host] = turn + 1.5
        time.sleep(max(0.0, turn - time.monotonic()))
        try:
            return dates.PageDates(webtools.fetch_text(url, timeout=15)[1])
        except Exception:  # noqa: BLE001 - gone, refused, not a page: its year stays unknown
            return None

    urls, done = list(pages), 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for i in range(0, len(urls), 30):
            if stop():
                break
            part = urls[i:i + 30]
            years = {r["id"]: dates.year_written(url, r["quote"], page) or 0
                     for url, page in zip(part, pool.map(look, part)) for r in pages[url]}
            with conn:
                conn.executemany("UPDATE evidence SET year=? WHERE id=?", [(year, quote) for quote, year in years.items()])
                for idea in {r["idea"] for url in part for r in pages[url] if r["verdict"] != "new"}:
                    known = [r["year"] for r in dossier_rows(conn, idea)]
                    if None not in known and sum(map(dates.is_old, known)) >= OLD_SHARE * len(known):
                        conn.execute("UPDATE findings SET recheck=1 WHERE id=? AND score >= ?", (idea, RESHAPE_BELOW))
            done += len(years)
    return done


# --- translation -----------------------------------------------------------------------------------

def translations(conn, texts) -> dict[str, str | None]:
    """The English version of each text that has been looked at; None if it was English already."""
    texts, out = list(dict.fromkeys(texts)), {}
    for i in range(0, len(texts), 500):
        part = texts[i:i + 500]
        out.update(conn.execute(f"SELECT text, english FROM translations WHERE text IN ({','.join('?' * len(part))})", part).fetchall())
    return out


def idea_texts(rows) -> list[list[tuple]]:
    """The texts of findings that were not checked yet, one group per finding: (finding, field, text)."""
    groups = []
    for r in rows:
        data = json.loads(r["data"])
        groups.append([(r["id"], key, str(data[key])) for key in IDEA_TEXTS if data.get(key)])
    return [g for g in groups if g]


def untranslated(conn) -> list[list[tuple]]:
    """Everything the pages show that still has to be checked or translated, the ideas in the pool first. Texts in one
    group belong in one call. Quotes and briefs have no finding or field: (None, None, text). Rejected findings that no
    idea links to are left out."""
    known = {r[0] for r in conn.execute("SELECT text FROM translations")}
    quotes: dict[int, list[str]] = {}
    for r in conn.execute(f"SELECT idea, quote FROM evidence WHERE verdict IN ({','.join('?' * len(evidence.SHOWN))}) ORDER BY id", evidence.SHOWN):
        quotes.setdefault(r["idea"], []).append(r["quote"])
    groups: list[list[tuple]] = []
    for r in conn.execute("SELECT f.id, f.data, f.english, f.verification, b.kind, b.brief FROM findings f"
                          " LEFT JOIN briefs b ON b.id=f.brief_id WHERE f.status NOT IN ('dropped', 'merged')"
                          " OR COALESCE(f.parents, '[]') != '[]' OR f.id IN (SELECT p.value FROM findings c, json_each(c.parents) p)"
                          " ORDER BY f.status='elite' DESC, f.id DESC").fetchall():
        if not r["english"]:
            groups += idea_texts([r])
        texts = [q["quote"] for q in json.loads(r["verification"] or "[]")] + quotes.get(r["id"], [])
        if r["kind"] in ("develop", "mutate"):  # the other briefs are written by code, in English
            texts.append(r["brief"])
        for text in texts:
            if text and text not in known:
                known.add(text)
                groups.append([(None, None, text)])
    return groups


# Common words, to notice text in another language that the model took for English. Words that exist in both are left out.
ENGLISH_WORDS = frozenset("the of and to for with that who they is are in on from not no their have has or by it as this be at but an can".split())
FOREIGN_WORDS = frozenset(
    "de het een van voor niet zijn dat te ik je wij en der das und für mit nicht ist ein eine ich den zu auf le la les des une et "
    "pour pas est que qui dans du el los las para con por una un se il che non sono è da do não os um uma com mais al y tras".split())


def looks_foreign(text: str) -> bool:
    words = re.findall(r"[^\W\d_]+", text.lower())
    return sum(w in FOREIGN_WORDS for w in words) > sum(w in ENGLISH_WORDS for w in words)


def ask_translation(conn, items: list[tuple], note: str = "") -> dict[int, str | None]:
    prompt = json.dumps([{"id": i, **({"field": field} if field else {}), "text": text}
                         for i, (_, field, text) in enumerate(items, 1)], ensure_ascii=False, indent=1)
    reply = run_claude(conn, "translate", WORKER_MODEL, TRANSLATE_SYSTEM, f"## Texts ({len(items)})\n{note}{prompt}", max_turns=1)
    try:
        results = extract_json(reply).get("results")
    except ValueError as e:
        raise ClaudeError(f"translation was not JSON: {e}") from None
    out: dict[int, str | None] = {}
    for r in results if isinstance(results, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), int) and 1 <= r["id"] <= len(items) and "english" in r:
            english = r["english"].strip() if isinstance(r["english"], str) else None
            out[r["id"] - 1] = None if english == items[r["id"] - 1][2].strip() else english or None
    return out


def translate_batch(items: list[tuple]) -> dict[int, str | None]:
    """Runs in a thread: one call for a list of texts. Returns the English version by position, None where the text is
    English already. Texts the model left out are missing, and get another turn later."""
    conn = db()
    try:
        out = ask_translation(conn, items)
        doubtful = [i for i, english in out.items() if english is None and looks_foreign(items[i][2])]
        if doubtful:
            again = ask_translation(conn, [items[i] for i in doubtful],
                                    "These texts seem to be in another language. Give null only if one really is English.\n")
            out.update({doubtful[i]: english for i, english in again.items()})
        return out
    finally:
        conn.close()


def store_translations(conn, items: list[tuple], results: dict[int, str | None]) -> None:
    """Quotes and briefs keep their own words, with the English beside them. The texts of a finding are replaced, so that
    every later step works in English; their original words stay in `translations`."""
    by_finding: dict[int, dict[str, str | None]] = {}
    with conn:
        for i, (finding, key, text) in enumerate(items):
            if i not in results:
                if finding:
                    by_finding.setdefault(finding, {})[""] = None  # incomplete: ask again next time
                continue
            if finding:
                by_finding.setdefault(finding, {})[key] = results[i]
            if not finding or results[i]:
                conn.execute("INSERT OR REPLACE INTO translations (text, english) VALUES (?, ?)", (text, results[i]))
        for finding, texts in by_finding.items():
            data = json.loads(conn.execute("SELECT data FROM findings WHERE id=?", (finding,)).fetchone()[0])
            data.update({key: english for key, english in texts.items() if english})
            conn.execute("UPDATE findings SET data=?, english=? WHERE id=?",
                         (json.dumps(data, ensure_ascii=False), int("" not in texts), finding))


def into_english(conn, groups: list[list[tuple]], stop=lambda: False) -> int:
    """Translate these texts, several calls at a time, until they are done or `stop()` says so. Returns how many were done."""
    batches: list[list[tuple]] = []
    for group in groups:
        size = sum(len(text) for _, _, text in group)
        if not batches or len(batches[-1]) + len(group) > TRANSLATE_TEXTS or sum(len(t[2]) for t in batches[-1]) + size > TRANSLATE_CHARS:
            batches.append([])
        batches[-1] += group
    concurrency = max(1, int(get_settings(conn)["concurrency"]))
    waiting, running, done, failures, stopped_by = iter(batches), {}, 0, 0, None
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        while True:
            while len(running) < concurrency and not stopped_by and failures < 5 and not stop():
                items = next(waiting, None)
                if items is None:
                    break
                running[pool.submit(translate_batch, items)] = items
            if not running:
                break
            for fut in concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED).done:
                items = running.pop(fut)
                try:
                    results = fut.result()
                except (UsageLimit, ClaudeAuthError) as e:
                    stopped_by = stopped_by or e
                except ClaudeError as e:
                    failures += 1
                    log(f"  translating {len(items)} texts failed, they get another turn later: {e}")
                else:
                    store_translations(conn, items, results)
                    done += len(results)
                    failures = 0  # only a row of failures means that it is no use going on
    if stopped_by:
        raise stopped_by
    return done


def translate_new(conn, generation: int) -> None:
    """Before judging: findings that a worker wrote in another language into English. Their quotes follow in the rest."""
    groups = idea_texts(conn.execute("SELECT id, data FROM findings WHERE generation=? AND status='new' AND english=0",
                                     (generation,)))
    if groups:
        n = sum(map(len, groups))
        set_state("translating", f"generation {generation}: {n} texts")
        log(f"gen {generation}: {into_english(conn, groups)} of {n} texts checked for English or translated")


# --- planning ------------------------------------------------------------------------------------

def call_json(conn, role: str, system: str, prompt: str, key: str) -> dict:
    """An Opus call that must answer with a JSON object holding a list under `key`; one retry if it doesn't."""
    for attempt in range(2):
        text = run_claude(conn, role, STEER_MODEL, system, prompt)
        try:
            reply = extract_json(text)
            if isinstance(reply.get(key), list):
                return reply
        except ValueError:
            pass
        log(f"{role}: reply was not usable JSON (attempt {attempt + 1})")
        if attempt == 0:
            prompt += "\n\nReply with only the JSON object."
    raise ClaudeError(f"{role}: reply was not usable JSON twice")


def coverage_summary(conn) -> str:
    lines = []
    for col, label in (("industry", "industry"), ("customer", "customer type"), ("region", "region")):
        rows = conn.execute(f"SELECT {col} v, COUNT(*) n FROM briefs WHERE {col} IS NOT NULL GROUP BY {col} ORDER BY n DESC").fetchall()
        lines.append(f"Briefs so far by {label}: " + (", ".join(f"{r['v']} ({r['n']})" for r in rows) or "none"))
    return "\n".join(lines)


def resting(row, rest_after: int) -> bool:
    """Out of follow-ups: too many rounds without a better score. Ideas the person marked get more patience."""
    return row["stalled"] >= (max(MARKED_ROUNDS, rest_after) if marked(row) else rest_after)


def follow_up_queue(conn, pool: list[sqlite3.Row], rest_after: int) -> list[sqlite3.Row]:
    """Whose turn it is for a follow-up: ideas the person marked, then ideas that never had one (the first follow-up
    teaches the most), then ideas whose last one helped."""
    had = {r[0] for r in conn.execute("SELECT DISTINCT json_extract(parents, '$[0]') FROM briefs WHERE kind='develop' AND status='done'")}
    waiting = [r for r in pool if suits(r) and not resting(r, rest_after)]
    return sorted(waiting, key=lambda r: (not marked(r), r["id"] in had, -rank(r)))


def planning_entry(conn, row: sqlite3.Row) -> dict:
    out = dossier_summary(conn, row)
    out.pop("sources")
    if on_trial(row):
        out["rewritten"] = "a new version of an older idea; this is its first round of research"
    if marked(row):
        out["interesting"] = row["vote_note"] or "the person picked this idea"
    return out


def starting_point(conn, row: sqlite3.Row) -> dict:
    """A strong idea as the planner needs it to think of a better one next to it."""
    d, notes = json.loads(row["data"]), json.loads(row["dossier"] or "{}")
    out = {"id": row["id"], "score": row["score"], **{k: d.get(k) for k in ("title", "customer", "pain", "service_idea")},
           "cell": f"{row['industry']} × {row['customer_type']} · {row['region']}", "judge": row["reason"],
           **{k: notes[k] for k in ("payment", "competitors") if notes.get(k)}}
    if row["fit"] is not None:
        out["suits_the_person"] = f"{row['fit']:g}/10: {row['fit_reason']}"
    if marked(row):
        out["interesting"] = row["vote_note"] or "the person picked this idea"
    out["mutate_briefs_so_far"] = conn.execute("SELECT COUNT(*) FROM briefs WHERE kind='mutate' AND status='done'"
                                               " AND json_extract(parents, '$[0]')=?", (row["id"],)).fetchone()[0]
    return out


def plan_generation(conn, generation: int) -> None:
    """Write this generation's briefs. Most explore the least-searched grid cells. The rest build on ideas and come from
    Opus: one follow-up for each idea whose turn it is (develop), and a few that start from a strong idea (mutate)."""
    settings = get_settings(conn)
    grid = gridlib.normalize(settings["grid"])
    n, rest_after = max(1, int(settings["briefs_per_gen"])), int(settings["rest_after"])
    pool = conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall()
    building = min(round(n * float(settings["exploit_share"])), n)
    follow_ups = round(building * DEVELOP_SHARE)
    queue = follow_up_queue(conn, pool, rest_after)
    due = queue[:follow_ups]
    strong = sorted(pool, key=lambda r: (marked(r), r["score"] or 0), reverse=True)[:START_IDEAS]
    starts = min(building - follow_ups, len(strong))
    set_state("planning", f"generation {generation}: {n} briefs ({len(due) + starts} building on ideas)")
    assessment = None
    exploit: list[tuple] = []
    if due or starts:
        prev = conn.execute("SELECT assessment FROM generations WHERE id < ? AND assessment IS NOT NULL"
                            " ORDER BY id DESC LIMIT 1", (generation,)).fetchone()
        person = personal.about(settings)
        prompt = "\n\n".join(filter(None, [
            f"## Focus\n{settings['focus']}",
            person and f"## The person who would run the service\n{person}",
            personal.opinions(conn),
            f"## Task\nGeneration {generation}, {dt.date.today():%B %Y}. Write {len(due)} `develop` briefs, one for each idea to follow "
            f"up, and {starts} `mutate` briefs, each from a different strong idea. {n - len(due) - starts} explore briefs are "
            "written automatically for untouched grid cells.",
            f"## Your previous assessment\n{prev['assessment'] if prev else '(none)'}",
            "## Grid\n" + "\n".join(f"{key}: {', '.join(grid[key])}" for key in ("industries", "customers", "regions")),
            "## Coverage\n" + coverage_summary(conn),
            f"## Ideas to follow up ({len(due)})\n" + json.dumps([planning_entry(conn, r) for r in due], ensure_ascii=False),
            f"## Strong ideas to start from ({len(strong)})\n" + json.dumps([starting_point(conn, r) for r in strong], ensure_ascii=False),
        ]))
        reply = call_json(conn, "plan", PLAN_SYSTEM, prompt, "briefs")
        assessment = str(reply.get("assessment") or "")[:2000] or None
        by_id = {r["id"]: r for r in [*strong, *due]}
        written: dict[int, str] = {}
        mutations: dict[int, tuple] = {}
        for b in reply.get("briefs") or []:
            text = str(b.get("brief") or "").strip() if isinstance(b, dict) else ""
            parents = [p for p in (b.get("parents") or []) if isinstance(p, int) and p in by_id] if text else []
            if not parents:
                continue
            if b.get("kind") == "develop":
                written.setdefault(parents[0], text)
            elif len(mutations) < starts:
                mutations.setdefault(parents[0], (json.dumps(parents), text))
        for r in due:
            missing = json.loads(r["dossier"] or "{}").get("missing") or "proof that people pay for this, and what is wrong with the options they have"
            brief = written.get(r["id"]) or (FIRST_ROUND_BRIEF if on_trial(r) else FOLLOW_UP_BRIEF.format(missing=missing.rstrip(".")))
            exploit.append(("develop", json.dumps([r["id"]]), brief, r["industry"], r["customer_type"], r["region"], None))
        for idea, (parents, text) in mutations.items():
            r = by_id[idea]
            exploit.append(("mutate", parents, text, r["industry"], r["customer_type"], r["region"], None))
    explored = Counter()
    for r in conn.execute("SELECT industry, customer, region, COUNT(*) n FROM briefs WHERE industry IS NOT NULL"
                          " AND status NOT IN ('void', 'failed') GROUP BY industry, customer, region"):
        explored[(r["industry"], r["customer"], r["region"])] = r["n"]
    cells = gridlib.pick_with_home(grid, explored, n - len(exploit), float(settings["home_share"]))
    jobs = [cell for cell in cells if gridlib.jobs_fit(cell[1])][:round(len(cells) * float(settings["jobs_share"]))]
    wanted = " ".join(filter(None, [settings["focus"], personal.in_short(settings)]))
    explore = [("jobs", "[]", gridlib.jobs_brief(i, c, r, wanted), i, c, r, "job boards")
               if (i, c, r, src) in jobs else
               ("explore", "[]", gridlib.explore_brief(i, c, r, src, wanted), i, c, r, src)
               for i, c, r, src in cells]
    if not assessment:
        assessment = (f"Exploring {len(explore)} untouched grid cells; the idea pool is empty so far." if not pool
                      else f"{len(exploit)} briefs build on {len(pool)} ideas; {len(explore)} explore new cells.")
    with conn:
        conn.executemany("INSERT INTO briefs (generation, kind, parents, brief, industry, customer, region, source)"
                         " VALUES (?,?,?,?,?,?,?,?)", [(generation, *b) for b in exploit + explore])
        conn.execute("UPDATE generations SET assessment=? WHERE id=?", (assessment, generation))
    log(f"gen {generation}: planned {len(due)} follow-ups, {len(exploit) - len(due)} starts from strong ideas and {len(explore)} "
        f"explore briefs ({len(jobs)} from paid work); {len(queue) - len(due)} more ideas wait for a follow-up, "
        f"{sum(resting(r, rest_after) for r in pool)} rest, {sum(not suits(r) for r in pool)} do not suit the person")
    log(f"  assessment: {assessment}")


# --- judging -------------------------------------------------------------------------------------

def merge_into(conn, row_id: int, idea: int, score: float, reason: str) -> str:
    conn.execute("UPDATE findings SET status='merged', merged_into=?, score=?, reason=? WHERE id=?",
                 (idea, score, reason, row_id))
    return "merged"


def apply_judgment(conn, row, result: dict, grid: dict, min_score: float, per_cell: int, rest_after: int,
                   generation: int) -> str:
    """Store a score and grid placement. A finding that repeats an idea joins its dossier; a new idea needs the
    minimum score and a place in its industry × customer cell. It can also repeat an idea the person declined."""
    industry = gridlib.match_label(result.get("industry"), grid["industries"])
    customer = gridlib.match_label(result.get("customer"), grid["customers"])
    region = gridlib.match_label(result.get("region"), grid["regions"])
    score = clean_score(result.get("score"))
    reason = str(result.get("reason") or "")[:500]
    conn.execute("UPDATE findings SET score=?, reason=?, verification=?, industry=?, customer_type=?, region=?, peak=?, stalled=0,"
                 " reviewed_gen=NULL, dossier=?, history=? WHERE id=?",
                 (score, reason, evidence.cited_quotes(row["verification"], result), industry, customer, region, score,
                  json.dumps({"missing": str(result.get("missing") or "")[:300]}, ensure_ascii=False),
                  json.dumps([[generation, score]]), row["id"]))
    same = result.get("duplicate_of")
    if isinstance(same, int) and same != row["id"] and conn.execute(
            "SELECT 1 FROM findings WHERE id=? AND status IN ('elite', 'declined')", (same,)).fetchone():
        return merge_into(conn, row["id"], same, score, reason)
    if score < min_score:
        conn.execute("UPDATE findings SET status='dropped' WHERE id=?", (row["id"],))
        return "dropped"
    conn.execute("UPDATE findings SET status='elite' WHERE id=?", (row["id"],))
    # A rewritten idea first gets a round of research; settle_trials then lets it compete.
    return "elite" if is_reshaped(row) or take_place(conn, row["id"], per_cell, rest_after) else "dropped"


def take_place(conn, idea: int, per_cell: int, rest_after: int) -> bool:
    """Let an idea compete for a place in its cell: in a full cell the weakest idea goes, which may be this one. Some
    ideas take up no place and are safe: resting ones, rewritten ones still waiting for their round of research, those
    the person marked, and those that do not suit the person."""
    row = conn.execute("SELECT * FROM findings WHERE id=?", (idea,)).fetchone()
    if marked(row) or not suits(row):
        return True
    rivals = sorted((r for r in conn.execute(
        "SELECT * FROM findings WHERE status='elite' AND id != ? AND industry=? AND customer_type=?",
        (idea, row["industry"], row["customer_type"])) if suits(r) and not (marked(r) or resting(r, rest_after) or on_trial(r))),
        key=lambda r: (rank(r), -r["id"]))
    if len(rivals) < per_cell:
        return True
    if rank(row) <= rank(rivals[0]):
        conn.execute("UPDATE findings SET status='dropped', reason=COALESCE(reason, '') || ? WHERE id=?",
                     (f" (cell full: {len(rivals)} better ideas)", idea))
        return False
    conn.execute("UPDATE findings SET status='superseded', reason=COALESCE(reason, '') || ? WHERE id=?",
                 (f" (pushed out of its cell by #{idea})", rivals[0]["id"]))
    return True


def is_reshaped(row) -> bool:
    return row["brief_id"] is None and (row["parents"] or "[]") != "[]"


def on_trial(row) -> bool:
    """A rewritten idea whose first round of research has not been counted yet."""
    return is_reshaped(row) and row["reviewed_gen"] is None


def settle_trials(conn, generation: int, per_cell: int, rest_after: int) -> None:
    """Rewritten ideas whose first round of research was this generation's now compete for a place in their cell.
    If one does not make it, the version it was written from comes back (still resting). Safe to run twice."""
    ended = conn.execute(
        "SELECT * FROM findings f WHERE brief_id IS NULL AND COALESCE(parents, '[]') != '[]' AND reviewed_gen=?"
        " AND NOT EXISTS (SELECT 1 FROM briefs b WHERE b.kind='develop' AND b.status='done' AND b.generation < ?"
        " AND json_extract(b.parents, '$[0]')=f.id) ORDER BY score DESC, id", (generation, generation)).fetchall()
    for row in ended:
        status = conn.execute("SELECT status FROM findings WHERE id=?", (row["id"],)).fetchone()[0]
        if status == "elite" and not resting(row, rest_after):
            take_place(conn, row["id"], per_cell, rest_after)
    lost = [r for r in ended if conn.execute("SELECT status FROM findings WHERE id=?", (r["id"],)).fetchone()[0]
            in ("dropped", "superseded")]
    for row in lost:
        conn.executemany("UPDATE findings SET status='elite' WHERE id=? AND status='reshaped'",
                         [(p,) for p in json.loads(row["parents"])])
    if ended:
        log(f"gen {generation}: {len(ended)} rewritten ideas had their round of research; {len(ended) - len(lost)} stay")


def settle_reshaped(conn, new_id: int, outcome: str) -> None:
    """After a rewritten idea is judged or reviewed: it replaces the old version, unless it is clearly weaker."""
    new = conn.execute("SELECT * FROM findings WHERE id=?", (new_id,)).fetchone()
    for old in json.loads(new["parents"] or "[]"):
        if outcome == "elite":
            conn.execute("UPDATE findings SET status='reshaped' WHERE id=? AND status='elite' AND vote IS NULL AND score <= ?",
                         (old, new["score"] + RESHAPE_TOLERANCE))


def clean_score(value) -> float:
    try:
        return min(10.0, max(0.0, float(value or 0)))
    except (TypeError, ValueError):
        return 0.0


def rate_new(conn, settings: dict, batch, results: dict, min_score: float) -> dict[int, tuple]:
    """How well the findings that are about to enter the pool suit the person, before they compete for a place."""
    entering = [r for r in batch if clean_score((results.get(r["id"]) or {}).get("score")) >= min_score
                and not results[r["id"]].get("duplicate_of")]
    try:
        return personal.rate(conn, settings, [personal.entry(r, results[r["id"]].get("region")) for r in entering])
    except (UsageLimit, ClaudeAuthError):
        raise
    except ClaudeError as e:
        log(f"  the new ideas could not be compared with the profile now, that follows later: {e}")
        return {}


def judge_generation(conn, generation: int) -> None:
    """Judge this generation's findings, and any queued to be judged again, in batches."""
    settings = get_settings(conn)
    grid = gridlib.normalize(settings["grid"])
    min_score, per_cell = float(settings["min_elite_score"]), max(1, int(settings["ideas_per_cell"]))
    outcomes: Counter = Counter()
    skipped: Counter = Counter()
    where = "(status='requeue' OR (status='new' AND generation=?))"
    while True:
        batch = conn.execute(f"SELECT * FROM findings WHERE {where} ORDER BY COALESCE(score, 0) DESC, id LIMIT ?",
                             (generation, JUDGE_BATCH)).fetchall()
        if not batch:
            break
        left = conn.execute(f"SELECT COUNT(*) FROM findings WHERE {where}", (generation,)).fetchone()[0]
        set_state("judging", f"generation {generation}: {left} findings left")
        # A rewritten idea must not be taken for a repeat of the version it replaces.
        originals = {p for r in batch if is_reshaped(r) for p in json.loads(r["parents"] or "[]")}
        pool = [r for r in conn.execute("SELECT * FROM findings WHERE status IN ('elite', 'declined') ORDER BY score DESC").fetchall()
                if r["id"] not in originals]
        prompt = "\n\n".join([
            f"## Focus\n{settings['focus']}",
            f"## Today\n{dt.date.today().isoformat()}",
            "## Grid labels\n" + "\n".join(f"{key}: " + " | ".join(grid[key]) for key in ("industries", "customers", "regions")),
            "## Idea pool (for calibration and duplicates)\n" + (json.dumps(
                [{"id": r["id"], "score": r["score"], "title": json.loads(r["data"]).get("title"),
                  "cell": f"{r['industry']} × {r['customer_type']}"} for r in pool], ensure_ascii=False) if pool else "(empty)"),
            f"## Findings to judge ({len(batch)})\n" + json.dumps(
                [{**{k: v for k, v in compact_finding(r, with_quotes=True).items() if k != "score"},
                  **({"rewritten": True} if is_reshaped(r) else {})} for r in batch],
                ensure_ascii=False, indent=1),
        ])
        reply = call_json(conn, "judge", JUDGE_SYSTEM, prompt, "results")
        results = {r.get("id"): r for r in reply["results"] if isinstance(r, dict)}
        rows = {r["id"]: r for r in batch}
        fits = rate_new(conn, settings, batch, results, min_score)
        repeated: dict[int, int] = {}  # a finding that merged into another of the same batch
        with conn:
            # Best first, so that of two equal ideas in one batch the stronger enters and the other joins it.
            for row in sorted(batch, key=lambda r: -clean_score((results.get(r["id"]) or {}).get("score"))):
                result = results.get(row["id"])
                if result is None:  # skipped by the judge: ask once more, then give up on it
                    skipped[row["id"]] += 1
                    if skipped[row["id"]] < 2:
                        continue
                    result = {"score": 0, "reason": "not scored"}
                same = result.get("duplicate_of")
                if same in originals:
                    result = {**result, "duplicate_of": None}
                if row["id"] in repeated:
                    result = {**result, "duplicate_of": repeated[row["id"]]}
                if row["id"] in fits:
                    personal.store(conn, settings, row["id"], *fits[row["id"]])
                outcome = apply_judgment(conn, row, result, grid, min_score, per_cell, int(settings["rest_after"]), generation)
                if row["brief_id"] is None and row["status"] == "new":
                    settle_reshaped(conn, row["id"], outcome)
                if outcome == "elite" and same in rows:
                    repeated[same] = row["id"]
                outcomes[outcome] += 1
        overflow = sorted(conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall(),
                          key=lambda r: (marked(r), suits(r), rank(r)), reverse=True)[ELITE_MAX:]
        with conn:
            for r in overflow:
                conn.execute("UPDATE findings SET status='dropped', reason=reason || ' (pool full)' WHERE id=?", (r["id"],))
    ideas = conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite'").fetchone()[0]
    log(f"gen {generation}: judged {sum(outcomes.values())} findings: {outcomes['elite']} new ideas, "
        f"{outcomes['merged']} joined an existing idea, {outcomes['dropped']} dropped; {ideas} ideas in the pool")


# --- dossiers ------------------------------------------------------------------------------------

def collect_evidence(conn) -> None:
    """Hand each idea in the pool its own verified quotes, and those of findings that built on it or repeated it. They all
    wait to be sorted; `shows` is where the judge or the worker would file them."""
    ideas = {r["id"]: r for r in conn.execute("SELECT * FROM findings WHERE status='elite'")}

    merged = dict(conn.execute("SELECT id, merged_into FROM findings WHERE merged_into IS NOT NULL").fetchall())

    def quotes(row):
        return [(e["url"], e["quote"], e.get("as"), e.get("year"), e.get("matched"), e.get("by")) for e in json.loads(row["verification"] or "[]") if e["status"] == "verified"]

    with conn:
        for idea in ideas.values():
            conn.executemany("INSERT OR IGNORE INTO evidence (idea, source_finding, generation, url, quote, shows, year, matched, who, triage)"
                             " VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                             [(idea["id"], idea["id"], idea["generation"], *quote) for quote in quotes(idea)])
        # best sources first, so that a cut in weigh_queue keeps the most promising quotes
        for row in conn.execute("SELECT * FROM findings WHERE status NOT IN ('new', 'requeue') AND quotes_verified > 0"
                                " AND (parents != '[]' OR merged_into IS NOT NULL) ORDER BY score DESC, id").fetchall():
            built_on = {merged.get(p, p) for p in json.loads(row["parents"] or "[]")}
            targets = ({row["merged_into"]} | built_on) & ideas.keys() - {row["id"]}
            for idea in targets:
                conn.executemany("INSERT OR IGNORE INTO evidence (idea, source_finding, brief_id, generation, url, quote, shows, year, matched, who, triage)"
                                 " VALUES (?,?,?,?,?,?,?,?,?,?,'pending')",
                                 [(idea, row["id"], row["brief_id"], row["generation"], *quote) for quote in quotes(row)])


def weigh_queue(conn, worked: set[int]) -> dict[int, list[sqlite3.Row]]:
    """The ideas to score again, each with its new quotes: those that had a follow-up, weaker ones that gathered a few
    quotes along the way, and some whose quotes turned out to be old. Then, whatever their score or rest, a few ideas with
    a quote that can't wait (evidence.priority). Other quotes wait: one or two never changed a score, and for a strong
    idea stray quotes never did at all. An idea's own quotes are no reason for a review, because the judge weighed them.
    Urgent quotes go first, then one from each page; anything beyond the cap is skipped."""
    new: dict[int, list] = {}
    for r in conn.execute("SELECT * FROM evidence WHERE verdict='new' ORDER BY id").fetchall():
        new.setdefault(r["idea"], []).append(r)
    by_idea: dict[int, list] = {}
    rechecks = RECHECKS
    for r in conn.execute("SELECT id, score, recheck FROM findings WHERE status='elite' ORDER BY score DESC").fetchall():
        quotes = new.get(r["id"], [])
        brought = sum(not evidence.own(q) for q in quotes)
        recheck = r["recheck"] and rechecks > 0
        if recheck or brought and (r["id"] in worked or r["score"] < LEADER and brought >= STRAY_QUOTES):
            by_idea[r["id"]] = quotes
            rechecks -= recheck
    urgent = [idea for idea in evidence.priority(conn) if idea not in by_idea]
    by_idea.update({idea: new.get(idea, []) for idea in urgent[:evidence.PRIORITY_IDEAS]})
    if urgent:
        log(f"  {len(urgent[:evidence.PRIORITY_IDEAS])} ideas are reviewed for a quote that can't wait; "
            f"{len(urgent[evidence.PRIORITY_IDEAS:])} more wait for the next generation")
    with conn:
        for idea, rows in by_idea.items():
            nth: Counter = Counter()
            order = []
            for r in rows:
                order.append((not evidence.urgency(r), nth[r["url"]], r["id"], r))
                nth[r["url"]] += 1
            order.sort(key=lambda t: t[:3])
            conn.executemany("UPDATE evidence SET verdict='skipped' WHERE id=?",
                             [(r["id"],) for *_, r in order[DOSSIER_QUOTES:] if not evidence.own(r)])
            by_idea[idea] = [r for *_, r in order[:DOSSIER_QUOTES]]
    return by_idea


def review_dossiers(conn, generation: int) -> None:
    """Sort the new evidence, file it under each idea and score those dossiers again; then count the rounds of follow-up
    that brought no improvement."""
    settings = get_settings(conn)
    collect_evidence(conn)
    evidence.sort_new(conn, generation)
    worked = {p for r in conn.execute("SELECT parents FROM briefs WHERE generation=? AND kind='develop' AND status='done'",
                                      (generation,)) for p in json.loads(r["parents"] or "[]")[:1]}
    queue = weigh_queue(conn, worked)
    outcomes: Counter = Counter()
    failed: Counter = Counter()
    while queue:
        batch, quotes = [], 0
        for idea, new in queue.items():
            if batch and (len(batch) >= REVIEW_IDEAS or quotes + len(new) > REVIEW_QUOTES):
                break
            batch.append(idea)
            quotes += len(new)
        set_state("reviewing dossiers", f"generation {generation}: {len(queue)} ideas left")
        rows = {i: conn.execute("SELECT * FROM findings WHERE id=?", (i,)).fetchone() for i in batch}
        entries = [review_entry(conn, rows[i], queue[i]) for i in batch]
        # What each review is asked to file: the new quotes, and the filed ones that the person doubts.
        asked = {e["id"]: [q["id"] for q in e["new_evidence"]] + [q["id"] for q in e["filed_evidence"] if q.get("doubted")] for e in entries}
        prompt = "\n\n".join([f"## Focus\n{settings['focus']}", f"## Today\n{dt.date.today().isoformat()}",
                              f"## Ideas to review ({len(batch)})\n" + json.dumps(entries, ensure_ascii=False, indent=1)])
        reply = call_json(conn, "dossier", DOSSIER_SYSTEM, prompt, "results")
        results = {r.get("id"): r for r in reply["results"] if isinstance(r, dict) and r.get("score") is not None}
        with conn:
            for idea in batch:
                if idea in results:
                    outcomes[apply_review(conn, rows[idea], results[idea], asked[idea], generation,
                                          idea in worked, float(settings["min_elite_score"]))] += 1
                else:
                    failed[idea] += 1
                    if failed[idea] < 2:
                        continue
                    evidence.left_out(conn, asked[idea])
                    evidence.settle_hold(conn, idea, {})
                    conn.execute("UPDATE findings SET recheck=0 WHERE id=?", (idea,))
                del queue[idea]
        personal.ASK.set()  # an idea that is no longer on hold may have been waiting for its test plan
    with conn:  # follow-ups that brought no usable evidence at all are a round without improvement too
        for idea in worked:
            conn.execute("UPDATE findings SET stalled=stalled+1, reviewed_gen=? WHERE id=? AND status='elite'"
                         " AND COALESCE(reviewed_gen, 0) < ?", (generation, idea, generation))
        settle_trials(conn, generation, max(1, int(settings["ideas_per_cell"])), int(settings["rest_after"]))
    at_rest = sum(resting(r, int(settings["rest_after"])) for r in conn.execute("SELECT * FROM findings WHERE status='elite'"))
    log(f"gen {generation}: reviewed {sum(outcomes.values())} dossiers: {outcomes['up']} up, {outcomes['same']} unchanged, "
        f"{outcomes['down']} down, {outcomes['dropped']} dropped; {at_rest} ideas rest")


def review_entry(conn, row: sqlite3.Row, new: list[sqlite3.Row]) -> dict:
    d, notes = json.loads(row["data"]), json.loads(row["dossier"] or "{}")
    out = {"id": row["id"], "score": row["score"], **{k: d.get(k) for k in (
        "title", "customer", "pain", "current_workaround", "willingness_to_pay", "service_idea")}}
    out.update({k: v for k, v in notes.items() if v and not k.endswith("_from")})
    if evidence.on_hold(row):
        out["on_hold"] = evidence.on_hold(row)

    def quoted(r):
        return {"url": r["url"], **({"year": r["year"]} if r["year"] else {}), **evidence.described(r),
                **({"doubted": True} if r["flagged"] else {}), "quote": r["quote"][:400]}
    filed = dossier_rows(conn, row["id"])
    out["filed_evidence"] = [{"id": r["id"], "as": r["verdict"], **quoted(r)} for i, r in enumerate(filed) if i >= len(filed) - 60 or r["flagged"]]
    out["new_evidence"] = [{"id": r["id"], **quoted(r), **({"offered_as": r["suggests"] or r["shows"]} if r["suggests"] or r["shows"] else {})} for r in new]
    return out


def apply_review(conn, row, result: dict, asked: list[int], generation: int, worked: bool, min_score: float) -> str:
    """`asked`: the quotes this review had to file. Only they can be thrown out (`no`), and only by name: a quote that an
    incomplete answer leaves out keeps its place and gets another turn."""
    known = {r["id"] for r in dossier_rows(conn, row["id"])}
    filed = set()
    for verdict in (*IN_DOSSIER, "no"):
        for i in result.get(verdict) if isinstance(result.get(verdict), list) else []:
            if isinstance(i, int) and i not in filed and (i in asked or i in known and verdict != "no"):
                conn.execute("UPDATE evidence SET verdict=?, weighed=?, left_out=0, flagged=CASE WHEN ? THEN NULL ELSE flagged END"
                             " WHERE id=?", (verdict, generation, i in asked, i))
                filed.add(i)
    evidence.left_out(conn, [i for i in asked if i not in filed])
    evidence.settle_hold(conn, row["id"], result)
    score, before = clean_score(result["score"]), row["score"] or 0.0
    peak = score if row["recheck"] else row["peak"] if row["peak"] is not None else before  # recheck: a new start for its best score
    better = score >= peak + IMPROVEMENT
    # An idea's first review only sets its baseline when it dates from before dossiers (no history yet).
    stalled = 0 if better or not row["history"] else row["stalled"] + (1 if worked else 0)
    history = json.loads(row["history"] or json.dumps([[row["generation"], before]]))
    history = [h for h in history if h[0] != generation or h == history[0]] + [[generation, score]]
    notes = evidence.checked_notes(json.loads(row["dossier"] or "{}"), result, {r["id"]: r for r in dossier_rows(conn, row["id"])}, generation)
    stays = score >= min_score or marked(row)
    conn.execute("UPDATE findings SET score=?, reason=?, dossier=?, peak=?, stalled=?, history=?, recheck=0,"
                 " reviewed_gen=CASE WHEN ? THEN ? ELSE reviewed_gen END, status=? WHERE id=? AND status='elite'",
                 (score, str(result.get("reason") or "")[:500], json.dumps(notes, ensure_ascii=False), max(peak, score),
                  stalled, json.dumps(history), worked, generation, "elite" if stays else "dropped", row["id"]))
    if not stays:
        return "dropped"
    if is_reshaped(row):
        settle_reshaped(conn, row["id"], "elite")  # follow-up may have made it stronger than the version it came from
    return "up" if score > before else "down" if score < before else "same"


def reshape_ideas(conn, generation: int) -> int:
    """Weak ideas that came to rest, a few per generation: Opus rewrites each around the gap its evidence shows, retires
    it, or keeps it. Returns the number of rewritten ideas, which still need judging."""
    settings = get_settings(conn)
    batch = [r for r in conn.execute("SELECT * FROM findings WHERE status='elite' AND reshape IS NULL AND score < ? ORDER BY score DESC",
                                     (RESHAPE_BELOW,)).fetchall()
             if resting(r, int(settings["rest_after"])) and suits(r) and not marked(r)][:RESHAPE_BATCH]
    if not batch:
        return 0
    set_state("reshaping ideas", f"generation {generation}: {len(batch)} ideas that stopped improving")
    entries = [{k: v for k, v in review_entry(conn, r, []).items() if k != "new_evidence"} | {"reason": r["reason"]} for r in batch]
    prompt = (f"## Focus\n{settings['focus']}\n\n## Today\n{dt.date.today().isoformat()}\n\n## Ideas ({len(batch)})\n"
              + json.dumps(entries, ensure_ascii=False, indent=1))
    reply = call_json(conn, "reshape", RESHAPE_SYSTEM, prompt, "results")
    results = {r.get("id"): r for r in reply["results"] if isinstance(r, dict)}
    outcomes: Counter = Counter()
    with conn:
        for row in batch:  # an idea missing from the reply gets another turn in the next generation
            if row["id"] in results:
                outcomes[apply_reshape(conn, row, results[row["id"]], generation)] += 1
    log(f"gen {generation}: {outcomes['rewritten']} stalled ideas rewritten, {outcomes['retired']} retired, {outcomes['kept']} kept")
    return outcomes["rewritten"]


def apply_reshape(conn, row, result: dict, generation: int) -> str:
    action, why = result.get("action"), str(result.get("reason") or "")[:500]
    if action == "retire":
        conn.execute("UPDATE findings SET status='retired', reshape='retired', reason=? WHERE id=? AND status='elite' AND vote IS NULL",
                     (why, row["id"]))  # the person may have voted in the meantime
        return "retired"
    filed = {r["id"]: r for r in dossier_rows(conn, row["id"])}
    carried, seen = [], set()
    for verdict in IN_DOSSIER:
        for i in result.get(verdict) if isinstance(result.get(verdict), list) else []:
            if isinstance(i, int) and i in filed and i not in seen:
                carried.append((verdict, filed[i]))
                seen.add(i)
    fields = {k: str(result.get(k) or "").strip() for k in ("title", "customer", "pain", "current_workaround",
                                                            "willingness_to_pay", "service_idea")}
    fields["willingness_to_pay"] = evidence.supported(fields["willingness_to_pay"], [e["quote"] for verdict, e in carried if verdict == "payment"])
    pages = {e["url"] for verdict, e in carried if verdict != "against"}
    if action != "rewrite" or not fields["title"] or not fields["service_idea"] or len(pages) < 2:
        conn.execute("UPDATE findings SET reshape='kept' WHERE id=?", (row["id"],))
        return "kept"
    quotes = [{"url": e["url"], "quote": e["quote"], "status": "verified", "as": verdict,
               **{k: e[k] for k in ("year", "matched") if e[k] is not None}} for verdict, e in carried]
    new_id = conn.execute(
        "INSERT INTO findings (generation, parents, data, quotes_total, quotes_verified, verification, created_at)"
        " VALUES (?,?,?,?,?,?,?)", (generation, json.dumps([row["id"]]), json.dumps(fields, ensure_ascii=False),
                                    len(quotes), len(quotes), json.dumps(quotes, ensure_ascii=False), now_iso())).lastrowid
    along = ", ".join(("source_finding", "brief_id", "generation", "url", "quote", "shows", "year", "matched", *evidence.CARRIED))
    conn.executemany(f"INSERT OR IGNORE INTO evidence (idea, verdict, {along}) SELECT ?, ?, {along} FROM evidence WHERE id=?",
                     [(new_id, verdict, e["id"]) for verdict, e in carried])
    evidence.regroup(conn, new_id)
    conn.execute("UPDATE findings SET reshape=? WHERE id=?", (str(new_id), row["id"]))
    return "rewritten"


def second_chances(conn) -> None:
    """Once: ideas dropped from cells that resting ideas filled are judged again, and explore briefs that found
    nothing during the search outage of 22 December 2026 no longer count as explored."""
    if get_meta(conn, "second_chances"):
        return
    with conn:
        ideas = conn.execute("UPDATE findings SET status='requeue' WHERE score >= ? AND (status='superseded' OR"
                             " (status='dropped' AND reason LIKE '%(cell full%'))",
                             (float(get_settings(conn)["min_elite_score"]),)).rowcount
        briefs = conn.execute("UPDATE briefs SET status='void' WHERE kind='explore' AND status='done' AND finished_at"
                              " BETWEEN '2026-12-22T08:40' AND '2026-12-22T09:30' AND NOT EXISTS"
                              " (SELECT 1 FROM findings f WHERE f.brief_id=briefs.id)").rowcount
    set_meta(conn, "second_chances", now_iso())
    log(f"queued {ideas} ideas from full cells to be judged again; {briefs} cells count as unexplored again")


def requeue_earlier_ideas(conn) -> None:
    """Once: findings that scored well but lost their cell when it held a single idea get another chance."""
    if get_meta(conn, "requeued"):
        return
    with conn:
        n = conn.execute("UPDATE findings SET status='requeue' WHERE score >= ? AND (status='superseded' OR"
                         " (status='dropped' AND reason LIKE '%(cell held by #%'))",
                         (float(get_settings(conn)["min_elite_score"]),)).rowcount
    set_meta(conn, "requeued", now_iso())
    log(f"queued {n} earlier findings to be judged again, now that a cell holds several ideas")


# --- generations -------------------------------------------------------------------------------

def current_generation(conn) -> int:
    row = conn.execute("SELECT id FROM generations WHERE finished_at IS NULL ORDER BY id LIMIT 1").fetchone()
    if row:
        return row["id"]
    last = conn.execute("SELECT COALESCE(MAX(id), 0) FROM generations").fetchone()[0]
    conn.execute("INSERT INTO generations (id, started_at) VALUES (?, ?)", (last + 1, now_iso()))
    conn.commit()
    return last + 1


def run_generation(conn) -> None:
    gen = current_generation(conn)
    with conn:
        conn.execute("UPDATE generations SET rubric=? WHERE id=?", (evidence.RUBRIC_VERSION, gen))
    if not conn.execute("SELECT 1 FROM briefs WHERE generation = ?", (gen,)).fetchone():
        plan_generation(conn, gen)
    run_briefs(conn, gen)
    translate_new(conn, gen)
    judge_generation(conn, gen)
    review_dossiers(conn, gen)
    if reshape_ideas(conn, gen):
        judge_generation(conn, gen)
    pool = conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall()
    top = sorted((r["score"] for r in pool), reverse=True)[:10]
    yours = sorted((rank(r) for r in pool if suits(r)), reverse=True)[:10] if any(r["fit"] is not None for r in pool) else []
    with conn:
        conn.execute("UPDATE generations SET finished_at=?, top_score=?, top10=?, top10_you=? WHERE id=?",
                     (now_iso(), top[0] if top else None, sum(top) / len(top) if top else None,
                      sum(yours) / len(yours) if yours else None, gen))
    write_digest(conn)
    personal.ASK.set()  # ideas that are new in the pool may need a rating


def write_digest(conn) -> None:
    elites = sorted(conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall(),
                    key=lambda r: (marked(r), suits(r), rank(r)), reverse=True)
    gen = conn.execute("SELECT * FROM generations ORDER BY id DESC LIMIT 1").fetchone()
    last_assessment = conn.execute("SELECT id, assessment FROM generations WHERE assessment IS NOT NULL"
                                   " ORDER BY id DESC LIMIT 1").fetchone()
    lines = [f"# Evolver digest\n\nUpdated {now_iso()}, generation {gen['id'] if gen else 0}.\n"]
    if last_assessment:
        lines.append(f"**Assessment (gen {last_assessment['id']}):** {last_assessment['assessment']}\n")
    for r in elites:
        d = json.loads(r["data"])
        lines.append(f"## {r['score']:.1f} · {d.get('title')}  (#{r['id']}, gen {r['generation']})\n")
        if r["industry"]:
            lines.append(f"- **Cell:** {r['industry']} × {r['customer_type']} · {r['region']}")
        for label, key in [("Customer", "customer"), ("Pain", "pain"), ("Workaround", "current_workaround"),
                           ("Willingness to pay", "willingness_to_pay"), ("Service idea", "service_idea")]:
            if d.get(key):
                lines.append(f"- **{label}:** {d[key]}")
        lines.append(f"- **Judge:** {r['reason']}")
        if r["fit"] is not None:
            lines.append(f"- **Suits you:** {r['fit']:.1f}: {r['fit_reason']}")
        if marked(r):
            lines.append("- **You marked this idea as interesting**" + (f": {r['vote_note']}" if r["vote_note"] else ""))
        if evidence.on_hold(r):
            lines.append(f"- **On hold:** {evidence.on_hold(r)}")
        quotes = dossier_rows(conn, r["id"])
        if quotes:
            counts = evidence.tally(quotes)
            lines.append(f"- **Evidence:** {counts['pages']} pages; {evidence.in_words(counts)}")
        for label, key in (("Payment", "payment"), ("Competitors", "competitors"), ("Still missing", "missing")):
            if json.loads(r["dossier"] or "{}").get(key):
                lines.append(f"- **{label}:** {json.loads(r['dossier'])[key]}{evidence.note_origin(r, key)}")
        filed = [(evidence.label(e), e["quote"], e["url"], e["year"]) for e in quotes] or [
            ("not sorted yet", e["quote"], e["url"], e.get("year")) for e in json.loads(r["verification"] or "[]") if e["status"] == "verified"]
        english = translations(conn, [quote for _, quote, _, _ in filed])
        for kind, quote, link, year in filed:
            lines.append(f"  - {kind}{f' ({year})' if year else ''}: “{quote}” — {link}")
            if english.get(quote):
                lines.append(f"    - in English: “{english[quote]}”")
        lines.append("")
    (DATA / "digest.md").write_text("\n".join(lines))


def wait(seconds: float) -> bool:
    """Sleep, but wake early when the admin page asks (settings changed, run now, new login). Was that the case?"""
    woken = WAKE.wait(max(0.0, seconds))
    if woken:
        WAKE.clear()
    return woken


def check_claude(conn) -> dict:
    """A tiny Haiku call to confirm the subscription login works. Stored for the settings page."""
    started = now_iso()
    try:
        run_claude(conn, "check", WORKER_MODEL, "You are terse.", "Reply with just the word ok.", max_turns=1)
        result = {"ok": True, "at": started, "message": "Claude answered."}
    except UsageLimit as e:
        result = {"ok": True, "at": started, "message": f"Linked, but the usage limit is reached ({e})."}
    except ClaudeError as e:
        result = {"ok": False, "at": started, "message": str(e)[:300]}
    set_meta(conn, "claude_check", result)
    return result


def pause_length(conn) -> tuple[float, str]:
    """How long to rest after a generation, in seconds, and why if that is longer than the setting."""
    usual = float(get_settings(conn)["interval_min"]) * 60
    if SERVICE["problem"]:
        return usual * BACKUP_REST, "longer than usual to save your plan's limits while Keenable does not answer"
    last = conn.execute("SELECT started_at, finished_at FROM generations WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if not last:
        return usual, ""
    start, end = (dt.datetime.fromisoformat(last[key]).timestamp() for key in ("started_at", "finished_at"))
    used, why = count_searches(start, end), ""
    if used["claude"]:  # an outage halfway: rest longer in proportion to the searches it hit
        usual *= 1 + (BACKUP_REST - 1) * used["claude"] / used.total()
        why = "longer than usual because some workers had to use Claude's own search"
    if (DATA / SEARCH_KEY).exists() and SEARCHES_A_DAY:
        paced = used["keenable"] / SEARCHES_A_DAY * 86400 - (end - start)
        if paced > usual:
            return paced, "long enough to stay within Keenable's free searches"
    return usual, why


def rest_left(conn) -> float:
    """Seconds until the next generation is due, so that a restart does not cut the rest short."""
    last = conn.execute("SELECT finished_at FROM generations ORDER BY id DESC LIMIT 1").fetchone()
    if not last or not last["finished_at"]:
        return 0.0
    due = dt.datetime.fromisoformat(last["finished_at"]) + dt.timedelta(seconds=pause_length(conn)[0])
    return max(0.0, (due - dt.datetime.now(dt.timezone.utc)).total_seconds())


def rest(conn) -> None:
    """The pause between two generations. In the meantime earlier quotes get their year, texts that are not in English a
    translation, and quotes that were not sorted yet their facts. While the search service is down it is asked again every ten minutes; once it answers, the pause is no
    longer stretched."""
    if SERVICE["problem"]:
        search_problem(recheck=True)
    left = rest_left(conn)
    ends = time.monotonic() + left

    def resting_until(seconds: float, doing: str = "") -> None:
        why = pause_length(conn)[1]
        set_state("resting", "between generations" + (f", {why}" if why else "") + (f"; {doing} meanwhile" if doing else ""),
                  until=dt.datetime.now().astimezone() + dt.timedelta(seconds=seconds))

    def stop() -> bool:
        return WAKE.is_set() or time.monotonic() > ends

    try:
        resting_until(left, "looking up when earlier quotes were written")
        dated = date_quotes(conn, stop)
        if dated:
            log(f"looked up when {dated} earlier quotes were written")
        groups = untranslated(conn) if not stop() else []
        if groups:
            n = sum(map(len, groups))
            resting_until(ends - time.monotonic(), f"translating {n} earlier texts")
            log(f"{into_english(conn, groups, stop)} of {n} earlier texts checked for English or translated")
        most = int(get_settings(conn)["backfill_quotes"])
        unsorted = len(evidence.waiting(conn)) if most > 0 and not stop() else 0
        if unsorted:
            resting_until(ends - time.monotonic(), f"sorting {min(most, unsorted)} of {unsorted} waiting quotes")
            log(f"sorted {evidence.sort_waiting(conn, most, stop)} of {unsorted} waiting quotes")
        if dated or groups or unsorted:
            write_digest(conn)
    except (UsageLimit, ClaudeError) as e:
        log(f"the chores during the rest stopped, they go on after the next generation: {e}")
    except Exception:  # noqa: BLE001 - a chore that fails must not stop the evolution
        log("a chore during the rest failed:\n" + traceback.format_exc())
    while (left := rest_left(conn)) > 0:
        resting_until(left)
        if wait(min(left, SEARCH_RECHECK_SECONDS) if SERVICE["problem"] else left):
            return
        if SERVICE["problem"]:
            search_problem(recheck=True)


def loop(once: bool = False) -> None:
    conn = db()
    requeue_earlier_ideas(conn)
    second_chances(conn)
    log(f"evolver loop starting: workers={WORKER_MODEL}, steer={STEER_MODEL}, search service "
        + ("with a key" if (DATA / SEARCH_KEY).exists() else "without a key"))
    if not once and rest_left(conn) and claude_auth.load_token(DATA) and not get_settings(conn)["paused"]:
        rest(conn)
    while True:
        settings = get_settings(conn)
        if settings["paused"] and not once:
            set_state("paused", "Resume on the settings page.")
            wait(3600)
            continue
        if not claude_auth.load_token(DATA):
            set_state("waiting for Claude login", "Log in to Claude on the settings page.")
            if once:
                raise SystemExit("No Claude login: set CLAUDE_CODE_OAUTH_TOKEN or log in on the settings page.")
            wait(3600)
            continue
        try:
            run_generation(conn)
        except UsageLimit as e:
            log(f"usage limit: {e}")
            set_state("usage limit reached", str(e), until=e.resume_at)
            wait((e.resume_at - dt.datetime.now().astimezone()).total_seconds())
            continue
        except ClaudeAuthError as e:
            log(f"Claude login failed: {e}")
            set_meta(conn, "claude_check", {"ok": False, "at": now_iso(), "message": f"Login rejected: {e}"[:300]})
            set_state("Claude login needed", "The saved login was rejected. Log in again on the settings page.")
            if once:
                raise
            wait(3600)
            continue
        except Exception:  # noqa: BLE001 - keep the service alive; the state is resumable
            log("generation failed:\n" + traceback.format_exc())
            if once:
                raise
            set_state("error, retrying soon", traceback.format_exc(limit=1).strip().splitlines()[-1][:300],
                      until=dt.datetime.now().astimezone() + dt.timedelta(minutes=5))
            wait(300)
            continue
        if once:
            return
        rest(conn)


def cmd_serve() -> None:
    import web
    threading.Thread(target=loop, name="evolution-loop", daemon=True).start()
    threading.Thread(target=personal.desk, name="desk", daemon=True).start()
    web.serve()


def cmd_status() -> None:
    conn = db()
    gens = conn.execute("SELECT * FROM generations ORDER BY id DESC LIMIT 5").fetchall()
    for g in gens:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM briefs WHERE generation=? GROUP BY status",
                                   (g["id"],)).fetchall())
        found = conn.execute("SELECT COUNT(*) FROM findings WHERE generation=?", (g["id"],)).fetchone()[0]
        print(f"gen {g['id']}: started {g['started_at']}, finished {g['finished_at'] or '-'}, "
              f"briefs {counts}, findings {found}")
    by_status = dict(conn.execute("SELECT status, COUNT(*) FROM findings GROUP BY status").fetchall())
    print(f"findings by status: {by_status}")
    print("recent calls:")
    for c in conn.execute("SELECT * FROM calls ORDER BY id DESC LIMIT 10").fetchall():
        print(f"  {c['at']} {c['role']:6} {c['model']:6} {'ok ' if c['ok'] else 'ERR'} {c['seconds']:6.0f}s "
              f"turns={c['turns']} {('' if c['ok'] else c['error'] or '')[:100]}")


def cmd_top(n: int) -> None:
    write_digest(db())
    text = (DATA / "digest.md").read_text()
    blocks = text.split("\n## ")
    print("\n## ".join(blocks[: n + 1]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("run")
    sub.add_parser("once")
    sub.add_parser("status")
    top = sub.add_parser("top")
    top.add_argument("n", nargs="?", type=int, default=5)
    args = parser.parse_args()
    try:
        db().close()  # bring the database up to date once, before any thread uses it
    except (SchemaError, sqlite3.Error) as e:
        raise SystemExit(f"evolver did not start. {e}") from None
    if args.cmd == "serve":
        cmd_serve()
    elif args.cmd in ("run", "once"):
        loop(once=args.cmd == "once")
    elif args.cmd == "status":
        cmd_status()
    else:
        cmd_top(args.n)


if __name__ == "__main__":
    main()
