#!/usr/bin/env python3
"""Evolver: an evolutionary search for unmet demand, run on a Claude subscription through the Claude Code CLI.

Each generation:
  1. Planning: most briefs explore the least-searched cells of a niche grid (industry × customer type
     × region, see grid.py); an Opus call writes the rest, building on the idea pool (develop / mutate).
  2. Haiku workers (`claude -p --model haiku`) each take a brief, search the web through SearXNG
     (webtools.py) and return findings with verbatim evidence quotes, which are checked against the pages.
  3. Opus judges the findings in batches, scores them and places each in the grid. The pool keeps up to
     three different ideas per industry × customer cell (MAP-Elites), so many niches survive side by side.
  4. Dossiers: every idea in the pool collects the verified evidence its follow-ups found, for and against.
     Opus files the new evidence and scores the whole dossier again. An idea whose score has not improved
     after two rounds of follow-up rests, which frees its workers for other ideas and new cells.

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
from collections import Counter
from pathlib import Path

import claude_auth
import grid as gridlib
import webtools
from jsonfix import extract_json

if __name__ == "__main__":
    # web.py does `import evolver`; make that the running module, not a second copy with its own state.
    sys.modules.setdefault("evolver", sys.modules[__name__])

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
    "min_elite_score": 5.0,    # a finding needs at least this score to enter the idea pool
    "ideas_per_cell": 3,       # how many different ideas an industry × customer cell can hold
    "rest_after": 2,           # follow-up rounds without a better score before an idea rests
}

BRIEFS_PER_IDEA = 3        # per generation
PLAN_BEST, PLAN_FRESH = 35, 25  # ideas shown to the planner: the best, and the least followed up
DOSSIER_QUOTES = 40        # most new quotes weighed per idea in one review
REVIEW_IDEAS, REVIEW_QUOTES = 8, 120  # size of one dossier review call
IMPROVEMENT = 0.2          # a smaller rise is noise, not progress

# What the loop is doing right now, for the dashboard.
STATE: dict = {"phase": "starting", "detail": "", "since": None, "until": None}
WAKE = threading.Event()  # set by the admin page to cut a wait short (settings changed, run now, login)

WORKER_SYSTEM = (ROOT / "prompts" / "worker.md").read_text()
RUBRIC = (ROOT / "prompts" / "rubric.md").read_text().strip()
JUDGE_SYSTEM = (ROOT / "prompts" / "judge.md").read_text().replace("{{rubric}}", RUBRIC)
DOSSIER_SYSTEM = (ROOT / "prompts" / "dossier.md").read_text().replace("{{rubric}}", RUBRIC)
PLAN_SYSTEM = (ROOT / "prompts" / "plan.md").read_text()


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
  url TEXT, quote TEXT, shows TEXT, verdict TEXT NOT NULL DEFAULT 'new', UNIQUE (idea, url, quote)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY, at TEXT, role TEXT, model TEXT, ok INTEGER, seconds REAL, turns INTEGER,
  cost_usd REAL, error TEXT
);
"""


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA / "evolver.sqlite3", timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # worker threads log calls on their own connections
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


_MIGRATIONS = {
    "briefs": ["industry TEXT", "customer TEXT", "region TEXT", "source TEXT"],
    # dossier: JSON {missing, payment, competitors}; peak: best score so far; stalled: rounds without a new
    # peak; reviewed_gen: last generation whose round was counted; history: JSON [[generation, score], ...]
    "findings": ["industry TEXT", "customer_type TEXT", "region TEXT", "merged_into INTEGER", "dossier TEXT",
                 "peak REAL", "stalled INTEGER NOT NULL DEFAULT 0", "reviewed_gen INTEGER", "history TEXT"],
    "generations": ["top_score REAL", "top10 REAL"],
}
# Finding status: new, requeue (to be judged again), elite (an idea in the pool), merged (its evidence went to the
# idea it repeats), superseded (pushed out of a full cell), dropped.
# Evidence verdict: new, need, payment, gap, against (in the dossier); no (not relevant), skipped (never weighed).
IN_DOSSIER = ("need", "payment", "gap", "against")


def _migrate(conn) -> None:
    for table, columns in _MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in columns:
            if col.split()[0] not in have:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass  # another connection added it first
    conn.commit()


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
               hn: bool = True, max_turns: int | None = None) -> str:
    """Run one `claude -p` call and return the final text. Raises UsageLimit or ClaudeError."""
    cmd = [
        CLAUDE, "-p", "--model", model, "--output-format", "json",
        "--system-prompt", system,
        "--tools", "",                 # no built-in tools (no Bash, no file access, no built-in web search)
        "--setting-sources", "",       # ignore any settings files on the machine
        "--no-session-persistence",
    ]
    if web_tools:
        mcp = {"mcpServers": {"web": {
            "command": sys.executable,
            "args": [str(ROOT / "webtools.py")],
            "env": {"SEARXNG_URL": webtools.SEARXNG_URL, "EVOLVER_TOOL_LOG": str(DATA / "tools.log"),
                    "EVOLVER_SITES_FILE": str(DATA / "sites.json"), "EVOLVER_HN": "1" if hn else "0"},
        }}}
        cmd += ["--mcp-config", json.dumps(mcp), "--strict-mcp-config",
                "--allowedTools", "mcp__web__search,mcp__web__fetch" + (",mcp__web__hn_search" if hn else "")]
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
    return result


# --- quote verification ------------------------------------------------------------------------

def _squash(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in text if ch.isalnum())


def verify_evidence(evidence: list[dict], page_cache: dict, limit: int = 6) -> list[dict]:
    """Mark each {url, quote} as verified if the quote (ignoring case, spacing, punctuation) is on the page."""
    checked = []
    for item in evidence[:limit]:
        url, quote = str(item.get("url", "")).strip(), str(item.get("quote", "")).strip()
        status = "unverified"
        if url and len(_squash(quote)) >= 20:
            if url not in page_cache:
                try:
                    page_cache[url] = _squash(" ".join(webtools.fetch_text(url)))
                except Exception as e:  # noqa: BLE001
                    page_cache[url] = None
                    log(f"  verify: could not fetch {url}: {e}")
            page = page_cache[url]
            if page is None:
                status = "unreachable"
            elif _squash(quote) in page:
                status = "verified"
        checked.append({"url": url, "quote": quote, "status": status})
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
        out["evidence"] = json.loads(row["verification"] or "[]")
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
    evidence = dossier_rows(conn, row["id"])
    if evidence:
        out.pop("quotes_verified")
        out["dossier"] = {"pages": len({r["url"] for r in evidence}), **Counter(r["verdict"] for r in evidence)}
    out["judge"] = row["reason"]
    out.update({k: notes[k] for k in ("missing", "payment", "competitors") if notes.get(k)})
    out["sources"] = sorted({r["url"] for r in evidence} | set(own_sources))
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
    parts.append(f"Use at most {WORKER_TOOL_BUDGET} tool calls in total, then give your JSON answer.")
    return "\n\n".join(parts)


class SiteHints:
    """Which sites have given verified evidence before, by industry and language."""

    def __init__(self, conn):
        self.uses = []  # (host, industry, language, score)
        for r in conn.execute("SELECT industry, region, score, verification FROM findings WHERE score IS NOT NULL"
                              " AND industry IS NOT NULL AND quotes_verified > 0"):
            hosts = {webtools.host_of(e["url"]) for e in json.loads(r["verification"]) if e["status"] == "verified"}
            self.uses += [(h, r["industry"], self.language(r["region"]), r["score"])
                          for h in hosts if h and h != "news.ycombinator.com" and not webtools.is_unreadable(h)]

    @staticmethod
    def language(region: str | None) -> str:
        m = re.search(r"search in (\w+)", region or "", re.I)
        return m.group(1).lower() if m else "english"

    def suggest(self, industry: str | None, region: str | None, n: int = 6) -> list[str]:
        """Sites used at least twice in this language, best average score first; the same industry goes first."""
        def ranked(uses):
            scores: dict[str, list[float]] = {}
            for host, _, _, score in uses:
                scores.setdefault(host, []).append(score)
            means = {h: sum(v) / len(v) for h, v in scores.items() if len(v) >= 2}
            return sorted((h for h, m in means.items() if m >= 3.5), key=lambda h: -means[h])
        mine = [u for u in self.uses if u[2] == self.language(region)]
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


def run_worker(prompt: str, hn: bool = True, parents: list[int] | None = None) -> tuple[dict, list, list]:
    """Runs in a thread: one worker call plus quote verification. Uses its own DB connection for call logging.
    Returns the reply, the findings with their checked quotes, and the verified evidence for existing ideas."""
    conn = db()
    try:
        text = run_claude(conn, "worker", WORKER_MODEL, WORKER_SYSTEM, prompt, web_tools=True, hn=hn,
                          max_turns=WORKER_TOOL_BUDGET + 8)
        reply = read_reply(conn, text)
    finally:
        conn.close()
    page_cache: dict = {}
    findings = []
    for f in (reply.get("findings") or [])[:3]:
        if not isinstance(f, dict) or not f.get("title"):
            continue
        evidence = [e for e in (f.get("evidence") or []) if isinstance(e, dict)]
        findings.append((f, verify_evidence(evidence, page_cache)))
    offered = [e for e in (reply.get("idea_evidence") or []) if isinstance(e, dict)][:12] if parents else []
    for_ideas = []
    for item, checked in zip(offered, verify_evidence(offered, page_cache, limit=12)):
        if checked["status"] == "verified":
            idea = item.get("idea") if item.get("idea") in parents else parents[0]
            for_ideas.append((idea, checked["url"], checked["quote"], str(item.get("shows") or "")[:20]))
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
                               json.loads(b["parents"] or "[]")): b for b in pending}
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
            conn.executemany("INSERT OR IGNORE INTO evidence (idea, brief_id, generation, url, quote, shows)"
                             " VALUES (?,?,?,?,?,?)", [(idea, brief["id"], generation, url, quote, shows)
                                                       for idea, url, quote, shows in for_ideas])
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


def planning_entry(conn, row: sqlite3.Row) -> dict:
    out = dossier_summary(conn, row)
    out.pop("sources")
    out["follow_up_briefs_so_far"] = conn.execute(
        "SELECT COUNT(*) FROM briefs b, json_each(b.parents) p WHERE p.value=? AND b.status='done'", (row["id"],)).fetchone()[0]
    out["rounds_without_improvement"] = row["stalled"]
    return out


def planning_pool(conn, active: list[sqlite3.Row]) -> list[dict]:
    """The strongest ideas, plus those of the rest that have had the least follow-up."""
    entries = [planning_entry(conn, r) for r in active]
    rest = sorted(entries[PLAN_BEST:], key=lambda x: (x["follow_up_briefs_so_far"], -x["score"]))
    return entries[:PLAN_BEST] + rest[:PLAN_FRESH]


def plan_generation(conn, generation: int) -> None:
    """Write this generation's briefs: explore briefs for the least-searched grid cells, plus (once there
    are ideas in the pool) develop/mutate briefs from Opus. Resting ideas get none."""
    settings = get_settings(conn)
    grid = gridlib.normalize(settings["grid"])
    n = max(1, int(settings["briefs_per_gen"]))
    pool = conn.execute("SELECT * FROM findings WHERE status='elite' ORDER BY score DESC").fetchall()
    resting = [r for r in pool if r["stalled"] >= int(settings["rest_after"])]
    active = [r for r in pool if r["stalled"] < int(settings["rest_after"])]
    k = min(round(n * float(settings["exploit_share"])), BRIEFS_PER_IDEA * len(active), n)
    set_state("planning", f"generation {generation}: {n} briefs ({k} building on ideas)")
    assessment = None
    exploit: list[tuple] = []
    if k:
        prev = conn.execute("SELECT assessment FROM generations WHERE id < ? AND assessment IS NOT NULL"
                            " ORDER BY id DESC LIMIT 1", (generation,)).fetchone()
        prompt = "\n\n".join([
            f"## Focus\n{settings['focus']}",
            f"## Task\nGeneration {generation}. Write {k} develop/mutate briefs, at most {BRIEFS_PER_IDEA} per idea; "
            f"{n - k} explore briefs are written automatically for untouched grid cells.",
            f"## Your previous assessment\n{prev['assessment'] if prev else '(none)'}",
            "## Grid\n" + "\n".join(f"{key}: {', '.join(grid[key])}" for key in ("industries", "customers", "regions")),
            "## Coverage\n" + coverage_summary(conn),
            "## Active ideas (best first)\n" + json.dumps(planning_pool(conn, active), ensure_ascii=False),
            "## Resting ideas (for information; they get no briefs)\n" + ("\n".join(
                f"- {r['score']:.1f} {json.loads(r['data']).get('title')}" for r in resting[:40]) or "(none)"),
        ])
        reply = call_json(conn, "plan", PLAN_SYSTEM, prompt, "briefs")
        assessment = str(reply.get("assessment") or "")[:2000] or None
        by_id = {r["id"]: r for r in active}
        per_idea: Counter = Counter()
        for b in (reply.get("briefs") or [])[:k]:
            if not isinstance(b, dict) or not str(b.get("brief") or "").strip():
                continue
            parents = [p for p in (b.get("parents") or []) if isinstance(p, int) and p in by_id]
            if not parents or per_idea[parents[0]] >= BRIEFS_PER_IDEA:
                continue  # its worker explores a new cell instead
            per_idea[parents[0]] += 1
            kind = b.get("kind") if b.get("kind") in ("develop", "mutate") else "mutate"
            first = by_id[parents[0]]
            exploit.append((kind, json.dumps(parents), str(b["brief"]).strip(),
                            first["industry"], first["customer_type"], first["region"], None))
    explored = Counter()
    for r in conn.execute("SELECT industry, customer, region, COUNT(*) n FROM briefs WHERE industry IS NOT NULL"
                          " GROUP BY industry, customer, region"):
        explored[(r["industry"], r["customer"], r["region"])] = r["n"]
    explore = [("explore", "[]", gridlib.explore_brief(i, c, r, src, settings["focus"]), i, c, r, src)
               for i, c, r, src in gridlib.pick_cells(grid, explored, n - len(exploit))]
    if not assessment:
        assessment = (f"Exploring {len(explore)} untouched grid cells; the idea pool is empty so far." if not pool
                      else f"{len(exploit)} briefs build on {len(active)} active ideas; {len(explore)} explore new cells.")
    with conn:
        conn.executemany("INSERT INTO briefs (generation, kind, parents, brief, industry, customer, region, source)"
                         " VALUES (?,?,?,?,?,?,?,?)", [(generation, *b) for b in exploit + explore])
        conn.execute("UPDATE generations SET assessment=? WHERE id=?", (assessment, generation))
    log(f"gen {generation}: planned {len(exploit)} develop/mutate + {len(explore)} explore briefs; "
        f"{len(active)} ideas active, {len(resting)} resting")
    log(f"  assessment: {assessment}")


# --- judging -------------------------------------------------------------------------------------

def merge_into(conn, row_id: int, idea: int, score: float, reason: str) -> str:
    conn.execute("UPDATE findings SET status='merged', merged_into=?, score=?, reason=? WHERE id=?",
                 (idea, score, reason, row_id))
    return "merged"


def apply_judgment(conn, row, result: dict, grid: dict, min_score: float, per_cell: int, generation: int) -> str:
    """Store a score and grid placement. A finding that repeats an idea joins its dossier; a new idea needs the
    minimum score and a place in its industry × customer cell."""
    industry = gridlib.match_label(result.get("industry"), grid["industries"])
    customer = gridlib.match_label(result.get("customer"), grid["customers"])
    region = gridlib.match_label(result.get("region"), grid["regions"])
    score = clean_score(result.get("score"))
    reason = str(result.get("reason") or "")[:500]
    conn.execute("UPDATE findings SET score=?, reason=?, industry=?, customer_type=?, region=?, peak=?, stalled=0,"
                 " reviewed_gen=NULL, dossier=?, history=? WHERE id=?",
                 (score, reason, industry, customer, region, score,
                  json.dumps({"missing": str(result.get("missing") or "")[:300]}, ensure_ascii=False),
                  json.dumps([[generation, score]]), row["id"]))
    same = result.get("duplicate_of")
    if isinstance(same, int) and same != row["id"] and conn.execute(
            "SELECT 1 FROM findings WHERE id=? AND status='elite'", (same,)).fetchone():
        return merge_into(conn, row["id"], same, score, reason)
    if score < min_score:
        conn.execute("UPDATE findings SET status='dropped' WHERE id=?", (row["id"],))
        return "dropped"
    rivals = conn.execute("SELECT id, score FROM findings WHERE status='elite' AND id != ? AND industry=? AND customer_type=?"
                          " ORDER BY score, id DESC", (row["id"], industry, customer)).fetchall()
    if len(rivals) >= per_cell:
        if score <= rivals[0]["score"]:
            conn.execute("UPDATE findings SET status='dropped', reason=? WHERE id=?",
                         (f"{reason} (cell full: {len(rivals)} better ideas)", row["id"]))
            return "dropped"
        conn.execute("UPDATE findings SET status='superseded', reason=COALESCE(reason, '') || ? WHERE id=?",
                     (f" (pushed out of its cell by #{row['id']})", rivals[0]["id"]))
    conn.execute("UPDATE findings SET status='elite' WHERE id=?", (row["id"],))
    return "elite"


def clean_score(value) -> float:
    try:
        return min(10.0, max(0.0, float(value or 0)))
    except (TypeError, ValueError):
        return 0.0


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
        pool = conn.execute("SELECT * FROM findings WHERE status='elite' ORDER BY score DESC").fetchall()
        prompt = "\n\n".join([
            f"## Focus\n{settings['focus']}",
            "## Grid labels\n" + "\n".join(f"{key}: " + " | ".join(grid[key]) for key in ("industries", "customers", "regions")),
            "## Idea pool (for calibration and duplicates)\n" + (json.dumps(
                [{"id": r["id"], "score": r["score"], "title": json.loads(r["data"]).get("title"),
                  "cell": f"{r['industry']} × {r['customer_type']}"} for r in pool], ensure_ascii=False) if pool else "(empty)"),
            f"## Findings to judge ({len(batch)})\n" + json.dumps(
                [{k: v for k, v in compact_finding(r, with_quotes=True).items() if k != "score"} for r in batch],
                ensure_ascii=False, indent=1),
        ])
        reply = call_json(conn, "judge", JUDGE_SYSTEM, prompt, "results")
        results = {r.get("id"): r for r in reply["results"] if isinstance(r, dict)}
        rows = {r["id"]: r for r in batch}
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
                if row["id"] in repeated:
                    result = {**result, "duplicate_of": repeated[row["id"]]}
                outcome = apply_judgment(conn, row, result, grid, min_score, per_cell, generation)
                if outcome == "elite" and same in rows:
                    repeated[same] = row["id"]
                outcomes[outcome] += 1
        overflow = conn.execute("SELECT id FROM findings WHERE status='elite' ORDER BY score DESC, id DESC LIMIT -1 OFFSET ?",
                                (ELITE_MAX,)).fetchall()
        with conn:
            for r in overflow:
                conn.execute("UPDATE findings SET status='dropped', reason=reason || ' (pool full)' WHERE id=?", (r["id"],))
    ideas = conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite'").fetchone()[0]
    log(f"gen {generation}: judged {sum(outcomes.values())} findings: {outcomes['elite']} new ideas, "
        f"{outcomes['merged']} joined an existing idea, {outcomes['dropped']} dropped; {ideas} ideas in the pool")


# --- dossiers ------------------------------------------------------------------------------------

def collect_evidence(conn) -> None:
    """Hand each idea in the pool the verified quotes of findings that built on it or repeated it."""
    ideas = {r["id"]: r for r in conn.execute("SELECT * FROM findings WHERE status='elite'")}

    merged = dict(conn.execute("SELECT id, merged_into FROM findings WHERE merged_into IS NOT NULL").fetchall())

    def quotes(row):
        return [(e["url"], e["quote"]) for e in json.loads(row["verification"] or "[]") if e["status"] == "verified"]

    with conn:
        for idea in ideas.values():
            conn.executemany("INSERT OR IGNORE INTO evidence (idea, source_finding, generation, url, quote, verdict)"
                             " VALUES (?,?,?,?,?,'need')",
                             [(idea["id"], idea["id"], idea["generation"], u, q) for u, q in quotes(idea)])
        # best sources first, so that a cut in weigh_queue keeps the most promising quotes
        for row in conn.execute("SELECT * FROM findings WHERE status NOT IN ('new', 'requeue') AND quotes_verified > 0"
                                " AND (parents != '[]' OR merged_into IS NOT NULL) ORDER BY score DESC, id").fetchall():
            built_on = {merged.get(p, p) for p in json.loads(row["parents"] or "[]")}
            targets = ({row["merged_into"]} | built_on) & ideas.keys() - {row["id"]}
            for idea in targets:
                conn.executemany("INSERT OR IGNORE INTO evidence (idea, source_finding, brief_id, generation, url, quote)"
                                 " VALUES (?,?,?,?,?,?)",
                                 [(idea, row["id"], row["brief_id"], row["generation"], u, q) for u, q in quotes(row)])


def weigh_queue(conn) -> dict[int, list[sqlite3.Row]]:
    """New quotes per idea, a quote from each page before second quotes; anything beyond the cap is skipped."""
    by_idea: dict[int, list] = {}
    for r in conn.execute("SELECT e.* FROM evidence e JOIN findings f ON f.id=e.idea WHERE e.verdict='new' AND f.status='elite'"
                          " ORDER BY f.score DESC, e.id").fetchall():
        by_idea.setdefault(r["idea"], []).append(r)
    with conn:
        for idea, rows in by_idea.items():
            nth: Counter = Counter()
            order = []
            for r in rows:
                order.append((nth[r["url"]], r["id"], r))
                nth[r["url"]] += 1
            order.sort(key=lambda t: t[:2])
            conn.executemany("UPDATE evidence SET verdict='skipped' WHERE id=?", [(i,) for _, i, _ in order[DOSSIER_QUOTES:]])
            by_idea[idea] = [r for _, _, r in order[:DOSSIER_QUOTES]]
    return by_idea


def review_dossiers(conn, generation: int) -> None:
    """File the new evidence of each idea and score its whole dossier again; then count the rounds of follow-up
    that brought no improvement."""
    settings = get_settings(conn)
    collect_evidence(conn)
    worked = {p for r in conn.execute("SELECT parents FROM briefs WHERE generation=? AND kind='develop' AND status='done'",
                                      (generation,)) for p in json.loads(r["parents"] or "[]")[:1]}
    queue = weigh_queue(conn)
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
        prompt = "\n\n".join([f"## Focus\n{settings['focus']}", f"## Ideas to review ({len(batch)})\n" + json.dumps(
            [review_entry(conn, rows[i], queue[i]) for i in batch], ensure_ascii=False, indent=1)])
        reply = call_json(conn, "dossier", DOSSIER_SYSTEM, prompt, "results")
        results = {r.get("id"): r for r in reply["results"] if isinstance(r, dict) and r.get("score") is not None}
        with conn:
            for idea in batch:
                if idea in results:
                    outcomes[apply_review(conn, rows[idea], results[idea], [r["id"] for r in queue[idea]], generation,
                                          idea in worked, float(settings["min_elite_score"]))] += 1
                else:
                    failed[idea] += 1
                    if failed[idea] < 2:
                        continue
                    conn.executemany("UPDATE evidence SET verdict='skipped' WHERE id=?", [(r["id"],) for r in queue[idea]])
                del queue[idea]
    with conn:  # follow-ups that brought no usable evidence at all are a round without improvement too
        for idea in worked:
            conn.execute("UPDATE findings SET stalled=stalled+1, reviewed_gen=? WHERE id=? AND status='elite'"
                         " AND COALESCE(reviewed_gen, 0) < ?", (generation, idea, generation))
    resting = conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite' AND stalled >= ?",
                           (int(settings["rest_after"]),)).fetchone()[0]
    log(f"gen {generation}: reviewed {sum(outcomes.values())} dossiers: {outcomes['up']} up, {outcomes['same']} unchanged, "
        f"{outcomes['down']} down, {outcomes['dropped']} dropped; {resting} ideas resting")


def review_entry(conn, row: sqlite3.Row, new: list[sqlite3.Row]) -> dict:
    d, notes = json.loads(row["data"]), json.loads(row["dossier"] or "{}")
    out = {"id": row["id"], "score": row["score"], **{k: d.get(k) for k in (
        "title", "customer", "pain", "current_workaround", "willingness_to_pay", "service_idea")}}
    out.update({k: v for k, v in notes.items() if v})
    out["filed_evidence"] = [{"id": r["id"], "as": r["verdict"], "url": r["url"], "quote": r["quote"][:400]}
                             for r in dossier_rows(conn, row["id"])[-60:]]
    out["new_evidence"] = [{"id": r["id"], "url": r["url"], "quote": r["quote"][:400],
                            **({"offered_as": r["shows"]} if r["shows"] else {})} for r in new]
    return out


def apply_review(conn, row, result: dict, new_ids: list[int], generation: int, worked: bool, min_score: float) -> str:
    known = {r["id"] for r in dossier_rows(conn, row["id"])}
    filed = set()
    for verdict in IN_DOSSIER:
        for i in result.get(verdict) if isinstance(result.get(verdict), list) else []:
            if isinstance(i, int) and i in known.union(new_ids) and i not in filed:
                conn.execute("UPDATE evidence SET verdict=? WHERE id=?", (verdict, i))
                filed.add(i)
    conn.executemany("UPDATE evidence SET verdict='no' WHERE id=?", [(i,) for i in new_ids if i not in filed])
    score, before = clean_score(result["score"]), row["score"] or 0.0
    peak = row["peak"] if row["peak"] is not None else before
    better = score >= peak + IMPROVEMENT
    # An idea's first review only sets its baseline when it dates from before dossiers (no history yet).
    stalled = 0 if better or not row["history"] else row["stalled"] + (1 if worked else 0)
    history = json.loads(row["history"] or json.dumps([[row["generation"], before]]))
    history = [h for h in history if h[0] != generation or h == history[0]] + [[generation, score]]
    notes = {"missing": result.get("missing"), "payment": result.get("payment_note"), "competitors": result.get("competitors")}
    notes = {k: str(v or "")[:500] for k, v in notes.items()}
    conn.execute("UPDATE findings SET score=?, reason=?, dossier=?, peak=?, stalled=?, history=?,"
                 " reviewed_gen=CASE WHEN ? THEN ? ELSE reviewed_gen END, status=? WHERE id=?",
                 (score, str(result.get("reason") or "")[:500], json.dumps(notes, ensure_ascii=False), max(peak, score),
                  stalled, json.dumps(history), worked, generation, "elite" if score >= min_score else "dropped", row["id"]))
    if score < min_score:
        return "dropped"
    return "up" if score > before else "down" if score < before else "same"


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
    if not conn.execute("SELECT 1 FROM briefs WHERE generation = ?", (gen,)).fetchone():
        plan_generation(conn, gen)
    run_briefs(conn, gen)
    judge_generation(conn, gen)
    review_dossiers(conn, gen)
    top = [r["score"] for r in conn.execute("SELECT score FROM findings WHERE status='elite' ORDER BY score DESC LIMIT 10")]
    with conn:
        conn.execute("UPDATE generations SET finished_at=?, top_score=?, top10=? WHERE id=?",
                     (now_iso(), top[0] if top else None, sum(top) / len(top) if top else None, gen))
    write_digest(conn)


def write_digest(conn) -> None:
    elites = conn.execute("SELECT * FROM findings WHERE status='elite' ORDER BY score DESC").fetchall()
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
        for label, key in (("Payment", "payment"), ("Competitors", "competitors"), ("Still missing", "missing")):
            if json.loads(r["dossier"] or "{}").get(key):
                lines.append(f"- **{label}:** {json.loads(r['dossier'])[key]}")
        filed = [(e["verdict"], e["quote"], e["url"]) for e in dossier_rows(conn, r["id"])] or [
            ("need", e["quote"], e["url"]) for e in json.loads(r["verification"] or "[]") if e["status"] == "verified"]
        for kind, quote, link in filed:
            lines.append(f"  - {kind}: “{quote}” — {link}")
        lines.append("")
    (DATA / "digest.md").write_text("\n".join(lines))


def wait(seconds: float) -> None:
    """Sleep, but wake early when the admin page asks (settings changed, run now, new login)."""
    if WAKE.wait(max(0.0, seconds)):
        WAKE.clear()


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


def loop(once: bool = False) -> None:
    conn = db()
    requeue_earlier_ideas(conn)
    log(f"evolver loop starting: workers={WORKER_MODEL}, steer={STEER_MODEL}, searxng {webtools.SEARXNG_URL}")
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
        interval = float(get_settings(conn)["interval_min"]) * 60
        next_at = dt.datetime.now().astimezone() + dt.timedelta(seconds=interval)
        set_state("resting", "between generations", until=next_at)
        wait(interval)


def cmd_serve() -> None:
    import web
    threading.Thread(target=loop, name="evolution-loop", daemon=True).start()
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
