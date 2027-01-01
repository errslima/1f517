"""Admin pages for evolver: a dashboard of the evolution, all ideas with buttons to vote on them, a page per finding
with its test plan, and settings (including the "Log in to Claude" button that links the subscription). The pages for
offers and tests are in web_experiments.py. Standard library only.

Served behind Caddy at https://1f517.com/evolver/ (Caddy strips the prefix; EVOLVER_BASE_PATH adds it
back to links). Everything except /health needs the admin password, stored as a salted scrypt hash in
EVOLVER_ADMIN_PASSWORD_HASH (set it with deploy/set-admin-password.sh).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.environ.get("EVOLVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("EVOLVER_PORT", "8778"))
BASE = os.environ.get("EVOLVER_BASE_PATH", "").rstrip("/")
ORIGIN = os.environ.get("EVOLVER_ORIGIN", "").rstrip("/")  # e.g. https://1f517.com; POSTs must come from it
TRUST_PROXY = os.environ.get("EVOLVER_TRUST_PROXY") == "1"
COOKIE = "evolver_session"
SESSION_SECONDS = 30 * 86400
STATIC = Path(__file__).resolve().parent / "static"
MOST_FORM = 200_000       # bytes in a form; the longest one, all fields full, stays below this
MOST_READ = 20_000_000    # of a form that is too long, this much is read before it is refused


# --- password ------------------------------------------------------------------------------------

def password_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, maxmem=67108864).hex()
    return f"scrypt${salt}${digest}"


def check_password(password: str, encoded: str) -> bool:
    try:
        _, salt, _ = encoded.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(password_hash(password, salt), encoded)


# --- sessions and login throttling -----------------------------------------------------------------

_sessions: dict[str, float] = {}       # sha256(cookie) -> expiry
_failures: dict[str, list[float]] = {}  # ip -> times of recent failed logins
_lock = threading.Lock()


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session() -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        _sessions[_key(token)] = time.time() + SESSION_SECONDS
    return token


def valid_session(token: str | None) -> bool:
    if not token:
        return False
    with _lock:
        expiry = _sessions.get(_key(token))
        if expiry and expiry > time.time():
            return True
        _sessions.pop(_key(token), None)
    return False


def end_session(token: str | None) -> None:
    if token:
        with _lock:
            _sessions.pop(_key(token), None)


def throttled(ip: str) -> bool:
    now = time.time()
    with _lock:
        recent = [t for t in _failures.get(ip, []) if now - t < 900]
        _failures[ip] = recent
        return len(recent) >= 5


def note_failure(ip: str) -> None:
    with _lock:
        _failures.setdefault(ip, []).append(time.time())


# --- the Claude sign-in (one at a time) --------------------------------------------------------------

_login = None  # claude_auth.LoginSession
_login_lock = threading.Lock()


# --- formatting helpers ----------------------------------------------------------------------------

def e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def url(path: str = "") -> str:
    return f"{BASE}/{path.lstrip('/')}"


def ago(iso: str | None) -> str:
    if not iso:
        return "–"
    try:
        then = dt.datetime.fromisoformat(iso)
    except ValueError:
        return e(iso)
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.timezone.utc)
    secs = (dt.datetime.now(dt.timezone.utc) - then).total_seconds()
    future = secs < 0
    secs = abs(secs)
    if secs < 90:
        text = f"{secs:.0f} s"
    elif secs < 5400:
        text = f"{secs / 60:.0f} min"
    elif secs < 172800:
        text = f"{secs / 3600:.0f} h"
    else:
        text = f"{secs / 86400:.0f} days"
    return f"in {text}" if future else f"{text} ago"


def when(iso: str | None) -> str:
    if not iso:
        return "–"
    try:
        local = dt.datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return e(iso)
    return f'<time datetime="{e(iso)}" title="{e(local.strftime("%Y-%m-%d %H:%M %Z"))}">{ago(iso)}</time>'


def safe_link(href: str, text: str) -> str:
    if not str(href).startswith(("http://", "https://")):
        return e(text)
    return f'<a href="{e(href)}" target="_blank" rel="noopener noreferrer">{e(text)}</a>'


def year_html(year: int | None) -> str:
    """When a quote was written, if known."""
    import dates
    if not year:
        return ""
    return f'<span class="old">from {year}, counts for half</span> · ' if dates.is_old(year) else f"from {year} · "


def flash_html(message: str, error: str) -> str:
    return (f'<p class="notice">{e(message)}</p>' if message else "") + (f'<p class="error">{e(error)}</p>' if error else "")


def quote_html(quote: str, english: dict) -> str:
    """A quote in its own words, with the translation underneath if it is not in English."""
    if quote not in english:
        note = '<div class="english muted">Not translated yet.</div>' if quote else ""
    else:
        note = f'<div class="english"><span class="muted">In English:</span> {e(english[quote])}</div>' if english[quote] else ""
    return f"<blockquote>{e(quote)}</blockquote>{note}"


def score_badge(score, high: float = 7, mid: float = 5) -> str:
    if score is None:
        return '<span class="score none">–</span>'
    level = "high" if score >= high else "mid" if score >= mid else "low"
    return f'<span class="score {level}">{score:.1f}</span>'


def layout(title: str, body: str, active: str = "", refresh: int | None = None) -> str:
    nav = ""
    if active:
        links = [("", "Dashboard", "dashboard"), ("experiments", "Tests", "experiments"), ("ideas", "Ideas", "ideas"), ("settings", "Settings", "settings")]
        items = "".join(f'<a href="{url(p)}"{" class=on" if active == k else ""}>{t}</a>' for p, t, k in links)
        nav = (f'<nav>{items}<form method="post" action="{url("logout")}"><button class="link">Log out</button>'
               f"</form></nav>")
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">{meta}<title>{e(title)} · Evolver</title>
<link rel="stylesheet" href="{url('static/style.css')}"></head>
<body><header><a class="brand" href="{url()}">Evolver</a>{nav}</header><main>{body}</main></body></html>"""


# --- pages -----------------------------------------------------------------------------------------

def page_login(message: str = "") -> str:
    if not os.environ.get("EVOLVER_ADMIN_PASSWORD_HASH"):
        body = ('<section class="card narrow"><h1>Evolver</h1><p>No admin password is set yet. Run '
                '<code>evolver/deploy/set-admin-password.sh</code> from your machine, then reload this page.</p></section>')
        return layout("Log in", body)
    msg = f'<p class="error">{e(message)}</p>' if message else ""
    body = f"""<section class="card narrow"><h1>Evolver</h1>{msg}
<form method="post" action="{url('login')}" class="stack">
<label>Password <input type="password" name="password" autocomplete="current-password" required autofocus></label>
<button>Log in</button></form></section>"""
    return layout("Log in", body)


def short(label: str) -> str:
    """'Professional practices (clinics, ...)' -> 'Professional practices'."""
    return label.split(" (")[0]


def heatmap(conn, grid: dict) -> str:
    """Industry × customer grid: the best elite score per cell (sequential blue), and how often each
    cell has been explored (small number)."""
    import grid as gridlib
    rows, cols = list(grid["industries"]), list(grid["customers"])
    best = {}
    for r in conn.execute("SELECT id, data, score, industry, customer_type FROM findings WHERE status='elite'"
                          " AND industry IS NOT NULL"):
        ind = r["industry"] if r["industry"] in rows else gridlib.OTHER
        cus = r["customer_type"] if r["customer_type"] in cols else gridlib.OTHER
        if (ind, cus) not in best or (r["score"] or 0) > (best[(ind, cus)]["score"] or 0):
            best[(ind, cus)] = r
    explored = {}
    for r in conn.execute("SELECT industry, customer, COUNT(*) n FROM briefs WHERE industry IS NOT NULL"
                          " AND status NOT IN ('void', 'failed') GROUP BY 1, 2"):
        ind = r["industry"] if r["industry"] in rows else gridlib.OTHER
        cus = r["customer"] if r["customer"] in cols else gridlib.OTHER
        explored[(ind, cus)] = explored.get((ind, cus), 0) + r["n"]
    if any(k[0] == gridlib.OTHER for k in list(best) + list(explored)):
        rows.append(gridlib.OTHER)
    if any(k[1] == gridlib.OTHER for k in list(best) + list(explored)):
        cols.append(gridlib.OTHER)

    def bucket(score: float) -> int:
        return 1 if score < 5 else 2 if score < 6 else 3 if score < 7 else 4 if score < 8 else 5

    head = "".join(f'<th scope="col" title="{e(c)}">{e(short(c))}</th>' for c in cols)
    body = []
    for ind in rows:
        cells = []
        for cus in cols:
            n = explored.get((ind, cus), 0)
            elite = best.get((ind, cus))
            count = f'<span class="n">{n}</span>' if n else ""
            if elite:
                title = json.loads(elite["data"]).get("title") or ""
                tip = f"{ind} × {cus}\nBest idea: {title} ({elite['score']:.1f})\nExplored {n}×"
                cells.append(f'<td class="h{bucket(elite["score"] or 0)}"><a href="{url(f"finding/{elite["id"]}")}" '
                             f'title="{e(tip)}"><b>{elite["score"]:.1f}</b>{count}</a></td>')
            elif n:
                cells.append(f'<td class="h0" title="{e(f"{ind} × {cus}: explored {n}×, nothing kept")}">{count}</td>')
            else:
                cells.append(f'<td class="hx" title="{e(f"{ind} × {cus}: not explored yet")}"></td>')
        body.append(f'<tr><th scope="row" title="{e(ind)}">{e(short(ind))}</th>{"".join(cells)}</tr>')
    legend = ('<div class="legend small muted"><span>Best score in the cell:</span>'
              + "".join(f'<span class="swatch h{i}"></span>{label}' for i, label in
                        [(1, "below 5"), (2, "5–6"), (3, "6–7"), (4, "7–8"), (5, "8+")])
              + '<span class="swatch h0"></span>explored, nothing kept <span class="n-demo">3</span>times explored</div>')
    return (f'<div class="heatwrap"><table class="heat"><thead><tr><th></th>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>{legend}')


def trend(r) -> str:
    """How far the score moved since the idea was first judged."""
    history = json.loads(r["history"] or "[]")
    change = history[-1][1] - history[0][1] if history else 0
    return f'<div class="small muted">{change:+.1f}</div>' if abs(change) >= 0.05 else ""


def evidence_counts(conn) -> dict[int, dict]:
    """Idea -> what its dossier holds, counted per buyer or seller (evidence.tally)."""
    import evidence
    rows: dict[int, list] = {}
    for r in conn.execute("SELECT e.id, e.idea, e.url, e.verdict, e.kind, e.party, e.party_sure FROM evidence e JOIN findings f ON f.id=e.idea"
                          f" WHERE f.status IN ('elite', 'declined') AND e.verdict IN ({','.join('?' * len(evidence.SHOWN))})", evidence.SHOWN):
        rows.setdefault(r["idea"], []).append(r)
    return {idea: evidence.tally(quotes) for idea, quotes in rows.items()}


def evidence_cell(r, counts: dict | None) -> str:
    """For the list of ideas: pages, and listed prices, budgets and purchases apart."""
    import evidence
    if not counts:
        pages = len({q["url"] for q in json.loads(r["verification"] or "[]") if q["status"] == "verified"})
        return f'{pages} page{"" if pages == 1 else "s"}<div class="muted">not sorted yet</div>'
    first, *lines = evidence.summary(counts, more=False).replace("; ", ", ").split(", ")
    return f'{e(first)}<div class="muted">{"<br>".join(map(e, lines))}</div>'


def followed_up(conn) -> set[int]:
    return {r[0] for r in conn.execute("SELECT DISTINCT json_extract(parents, '$[0]') FROM briefs WHERE kind='develop' AND status='done'")}


def vote_form(idea: int, buttons: str, hidden: str = "") -> str:
    return (f'<form method="post" action="{url("vote")}" class="vote"><input type="hidden" name="idea" value="{idea}">{hidden}{buttons}</form>')


def idea_table(rows, counts: dict, had: set[int], rest_after: int, rated: bool, vote_from: bool = False, insert: tuple = ()) -> str:
    """Ideas as a table. With `vote_from`, each row has buttons to vote. `insert`: (idea, html) puts a row above that idea."""
    import evidence
    import evolver
    import personal
    out = []
    for i, r in enumerate(rows):
        d = json.loads(r["data"])
        missing = json.loads(r["dossier"] or "{}").get("missing")
        state = "resting" if evolver.resting(r, rest_after) else "improving" if r["id"] in had else "new"
        if r["status"] == "declined":
            state = "not for me"
        below = f'<div class="small">{"Your note" if r["vote"] else "Missing"}: {e(r["vote_note"] if r["vote"] else missing)}</div>' if (r["vote_note"] if r["vote"] else missing) else ""
        if evidence.on_hold(r):
            state, below = "on hold", f'<div class="small old">On hold: {e(evidence.on_hold(r))}</div>' + below
        if personal.marked(r):
            below += f'<div class="small ok">{plan_state(r)}</div>'
        fit = f'<td data-label="Suits you">{score_badge(r["fit"], 7.5, 5)}</td>' if rated else ""
        why = f'<div class="small muted">{e(r["fit_reason"])}</div>' if rated and r["fit_reason"] else ""
        vote = ""
        if vote_from:
            after = rows[i + 1]["id"] if i + 1 < len(rows) else 0
            hidden = f'<input type="hidden" name="at" value="{after}">'
            buttons = ('<button name="vote" value="0" class="secondary">Undo</button>' if r["vote"] else
                       '<button name="vote" value="1">Interesting</button><button name="vote" value="-1" class="secondary">Not for me</button>')
            vote = f'<td class="votes">{vote_form(r["id"], buttons, hidden)}</td>'
        if insert and insert[0] == r["id"]:
            out.append(insert[1])
        out.append(f"""<tr id="i{r['id']}"><td data-label="Score">{score_badge(r['score'])}{trend(r)}</td>{fit}
<td class="text"><a href="{url(f'finding/{r["id"]}')}">{e(d.get('title'))}</a><div class="muted small">{e(d.get('customer'))}</div>{why}{below}</td>
<td class="small">{e(short(r['industry'] or '–'))}<div class="muted">{e(short(r['customer_type'] or ''))}{' · ' + e(short(r['region'])) if r['region'] else ''}</div></td>
<td class="small">{evidence_cell(r, counts.get(r["id"]))}</td><td class="small">{state}</td>{vote}</tr>""")
    if insert and not insert[0]:
        out.append(insert[1])
    return (f'<table class="ideas"><thead><tr><th>Score</th>{"<th>Suits you</th>" if rated else ""}<th>Opportunity</th><th>Cell</th><th>Evidence</th><th>State</th>'
            f'{"<th></th>" if vote_from else ""}</tr></thead><tbody>{"".join(out)}</tbody></table>')


def plan_state(r) -> str:
    """What became of the test plan of an idea that was marked as interesting."""
    import evidence
    import personal
    plan = json.loads(r["plan"] or "{}")
    if evidence.on_hold(r) and ("error" in plan or not plan):
        return "The test plan waits, because this idea is on hold"
    if "error" in plan:
        return "The test plan could not be written; its page lets you try again."
    return "Test plan ready" if plan else "Opus is writing a test plan now" if r["id"] in personal.WRITING else "A test plan is on its way"


def backlog_html(waits: dict) -> str:
    """What still has to happen to the evidence (evidence.backlog); empty if nothing waits."""
    parts = [f"{n:,} {one if n == 1 else many}" for n, one, many in (
        (waits["new"], "new quote to sort", "new quotes to sort"), (waits["older"], "earlier quote to sort", "earlier quotes to sort"),
        (waits["reviews"], "idea first in line for a review", "ideas first in line for a review"), (waits["held"], "idea on hold", "ideas on hold")) if n]
    return f'<div class="muted">Evidence: {" · ".join(parts)}</div>' if parts else ""


def scale_mark(g, older) -> str:
    """A row under the first generation that was scored on a new scale, `older` being the one before it."""
    if older is None or (g["rubric"] or 1) == (older["rubric"] or 1):
        return ""
    return (f'<tr class="mark"><td colspan="10"><div>New scale from generation {g["id"]}: a price someone asks no longer counts as proof that anyone pays. '
            "Don't compare averages above this line with those below it. Ideas move to the new scale at their next review, so the average can drop for a while.</div></td></tr>")


def page_dashboard(message: str = "", error: str = "", kept=None) -> str:
    """The tests that are going on come first, then the state of the search. `kept`: a form that was refused."""
    import claude_auth
    import evidence
    import evolver
    import grid as gridlib
    import personal
    import web_experiments
    conn = evolver.db()
    try:
        st = evolver.STATE
        settings = evolver.get_settings(conn)
        linked = bool(claude_auth.load_token(evolver.DATA))
        gens_done = conn.execute("SELECT COUNT(*) FROM generations WHERE finished_at IS NOT NULL").fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]
        with_evidence = conn.execute("SELECT COUNT(*) FROM findings WHERE quotes_verified > 0").fetchone()[0]
        rest_after = int(settings["rest_after"])
        elites = sorted(conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall(),
                        key=lambda r: (personal.marked(r), personal.suits(r), personal.rank(r)), reverse=True)
        had = followed_up(conn)
        waiting = sum(r["id"] not in had and personal.suits(r) for r in elites)
        best = max((r["score"] for r in elites), default=None)
        pause = evolver.pause_length(conn)[0] / 60
        day_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat(timespec="seconds")
        calls = conn.execute("SELECT role, COUNT(*) n, SUM(ok) ok FROM calls WHERE at > ? GROUP BY role",
                             (day_ago,)).fetchall()
        limits = conn.execute("SELECT COUNT(*) FROM calls WHERE at > ? AND error LIKE 'usage limit%'",
                              (day_ago,)).fetchone()[0]
        assessment = conn.execute("SELECT id, assessment FROM generations WHERE assessment IS NOT NULL"
                                  " ORDER BY id DESC LIMIT 1").fetchone()
        counts, waits = evidence_counts(conn), evidence.backlog(conn)
        gens = conn.execute("""
            SELECT g.*, (SELECT COUNT(*) FROM briefs b WHERE b.generation=g.id) AS briefs,
                   (SELECT COUNT(*) FROM briefs b WHERE b.generation=g.id AND b.status='failed') AS failed,
                   (SELECT COUNT(*) FROM findings f WHERE f.generation=g.id) AS found,
                   (SELECT COUNT(*) FROM findings f WHERE f.generation=g.id AND f.quotes_verified>0) AS verified,
                   (SELECT COUNT(*) FROM findings f WHERE f.generation=g.id
                      AND f.status='elite') AS kept,
                   (SELECT COUNT(*) FROM findings f WHERE f.generation=g.id AND f.status='merged') AS merged
            FROM generations g ORDER BY g.id DESC LIMIT 20""").fetchall()
        problems = conn.execute("SELECT * FROM calls WHERE ok=0 ORDER BY id DESC LIMIT 8").fetchall()
        heat = heatmap(conn, gridlib.normalize(settings["grid"]))
        tests, has_form = web_experiments.dashboard(conn, kept)
    finally:
        conn.close()

    if kept and web_experiments.SENT in tests:
        error = ""  # it is shown in the form
    # Reloading would wipe a form that is half filled in.
    still = (f' · as it was at {dt.datetime.now().astimezone():%H:%M}; <a href="{url()}">reload</a>' if has_form else "")
    until = f" · until {when(st['until'])}" if st.get("until") else ""
    phase_class = "warn" if st["phase"] in ("waiting for Claude login", "Claude login needed", "paused",
                                             "usage limit reached") or st["phase"].startswith("error") else "ok"
    login_note = "" if linked else f' <a href="{url("settings")}">Log in to Claude →</a>'
    status = f"""<section class="card status {phase_class}">
<div><span class="label">Now</span><strong>{e(st['phase'])}</strong> {e(st.get('detail') or '')}{until}{login_note}</div>
<div class="muted">since {when(st.get('since'))} · Claude {'linked' if linked else 'not linked'} ·
searching with {"Claude's own search, because Keenable does not answer" if evolver.SERVICE['problem'] else 'Keenable'} ·
{settings['briefs_per_gen']} workers per generation, {pause:.0f} min between generations{still}</div>{backlog_html(waits)}</section>"""
    invite = "" if personal.about(settings) else f"""<section class="card invite"><strong>Who would run these services?</strong>
Write a few lines about yourself. Evolver then shows how well each idea suits you, stops researching the ones that don't,
and looks for ideas you could start. <a href="{url('settings')}#about">Fill in “About you” →</a></section>"""

    call_map = {c["role"]: c for c in calls}
    def calls_text(role):
        c = call_map.get(role)
        return f"{c['n']}" + (f' <span class="muted">({c["n"] - (c["ok"] or 0)} failed)</span>' if c and c["n"] != c["ok"] else "") if c else "0"
    stats = f"""<section class="stats">
<div><span class="num">{gens_done}</span><span class="label">generations</span></div>
<div><span class="num">{total}</span><span class="label">findings</span></div>
<div><span class="num">{with_evidence}</span><span class="label">with verified quotes</span></div>
<div><span class="num">{len(elites)}</span><span class="label">ideas, {waiting} waiting for a first follow-up</span></div>
<div><span class="num">{f'{best:.1f}' if best is not None else '–'}</span><span class="label">best score</span></div>
<div><span class="num">{calls_text('worker')}</span><span class="label">worker runs, 24 h</span></div>
<div><span class="num">{limits}</span><span class="label">usage-limit stops, 24 h</span></div>
</section>"""

    assess = ""
    if assessment:
        assess = (f'<section class="card"><h2>Latest assessment <span class="muted">· generation {assessment["id"]}</span></h2>'
                  f'<p>{e(assessment["assessment"])}</p></section>')

    shown = elites[:sum(map(personal.marked, elites)) + 12]
    rated = any(r["fit"] is not None for r in elites)
    elite_html = (idea_table(shown, counts, had, rest_after, rated) + f'<p><a href="{url("ideas")}">All {len(elites)} ideas, and your votes →</a></p>'
                  if shown else '<p class="muted">No ideas in the pool yet.</p>')

    if gens:
        rows = []
        for g, older in zip(gens, [*gens[1:], None]):
            state = "done" if g["finished_at"] else "running"
            rows.append(f"""<tr><td class="num">{g['id']}</td><td>{when(g['started_at'])}</td><td>{state}</td>
<td class="num">{g['briefs']}{f' <span class="muted">({g["failed"]} failed)</span>' if g['failed'] else ''}</td>
<td class="num">{g['found']}</td><td class="num">{g['verified']}</td><td class="num">{g['kept']}</td><td class="num">{g['merged']}</td>
<td class="num">{f"{g['top10']:.2f}" if g['top10'] is not None else '–'}{f'<div class="small muted">{g["top10_you"]:.2f} for you</div>' if g['top10_you'] is not None else ''}</td><td class="small">{e((g['assessment'] or '')[:220])}{'…' if g['assessment'] and len(g['assessment']) > 220 else ''}</td></tr>{scale_mark(g, older)}""")
        gen_html = ('<div class="wide"><table><thead><tr><th>Gen</th><th>Started</th><th></th><th>Workers</th><th>Findings</th>'
                    '<th>Verified</th><th>In pool</th><th>Merged</th><th>Top 10 average</th><th>Assessment</th></tr></thead>'
                    f'<tbody>{"".join(rows)}</tbody></table></div>')
    else:
        gen_html = '<p class="muted">No generations yet.</p>'

    prob_html = ""
    if problems:
        items = "".join(f'<li>{when(p["at"])} · {e(p["role"])} ({e(p["model"])}): {e((p["error"] or "")[:200])}</li>'
                        for p in problems)
        prob_html = f'<section class="card"><h2>Recent problems</h2><ul class="small">{items}</ul></section>'

    body = (flash_html(message, error) + tests + status + invite + stats + assess
            + f'<section class="card"><h2>{"Best ideas for you" if rated else "Best ideas"}</h2>{elite_html}</section>'
            + f'<section class="card"><h2>Niche grid <span class="muted">· industry × customer type</span></h2>{heat}</section>'
            + f'<section class="card"><h2>Generations</h2>{gen_html}</section>' + prob_html)
    return layout("Dashboard", body, "dashboard", refresh=None if has_form else 60)


def page_ideas(query: dict, message: str = "", error: str = "") -> str:
    """All ideas in groups, with buttons to vote. Right after a vote, a row in the same place confirms it and asks why."""
    import evolver
    import personal
    conn = evolver.db()
    try:
        settings = evolver.get_settings(conn)
        rest_after = int(settings["rest_after"])
        rows = conn.execute("SELECT * FROM findings WHERE status IN ('elite', 'declined')").fetchall()
        counts, had, to_rate = evidence_counts(conn), followed_up(conn), personal.unrated(conn, settings)
    finally:
        conn.close()
    rows.sort(key=lambda r: (personal.rank(r), r["id"]), reverse=True)
    declined = [r for r in rows if r["status"] == "declined"]
    pool = [r for r in rows if r["status"] == "elite"]
    groups = [[r for r in pool if personal.marked(r)], [r for r in pool if personal.suits(r) and not personal.marked(r)],
              [r for r in pool if not personal.suits(r)], declined]
    rated = any(r["fit"] is not None for r in pool)
    insert: tuple = ()
    voted = next((r for r in rows if str(r["id"]) == query.get("voted") and r["vote"]), None)
    if voted:
        title, at = e(json.loads(voted["data"]).get("title")), query.get("at", "")
        said = (f'<strong>{title}</strong> is marked as interesting. It keeps getting research, and Opus writes a test plan, which takes a few minutes.'
                if voted["vote"] == 1 else f'<strong>{title}</strong> is now under “Not for me”, and gets no more research.')
        ask = "What should it take into account? (optional)" if voted["vote"] == 1 else "Why not? Similar ideas then stay away too. (optional)"
        hidden = f'<input type="hidden" name="at" value="{e(at)}">'
        note = vote_form(voted["id"], f'<input name="note" maxlength="500" placeholder="{ask}" value="{e(voted["vote_note"])}">'
                         f'<button name="vote" value="{voted["vote"]}">Save</button>', hidden + '<input type="hidden" name="done" value="1">')
        undo = vote_form(voted["id"], '<button name="vote" value="0" class="link">Undo</button>', hidden)
        insert = (int(at) if at.isdigit() and any(str(r["id"]) == at for r in rows) else 0, f'<tr id="voted" class="voted"><td colspan="7"><div>{said}</div><div class="row">{note}{undo}</div></td></tr>')

    def table(group):
        mine = insert if insert and (insert[0] in {r["id"] for r in group} or not insert[0] and group is groups[1]) else ()
        return idea_table(group, counts, had, rest_after, rated, vote_from=True, insert=mine)

    def folded(group, title, explanation):
        return (f'<details class="card"{" open" if insert and insert[0] in {r["id"] for r in group} else ""}><summary>{title} <span class="muted">· {len(group)}</span></summary>'
                f'<p class="muted small">{explanation}</p>{table(group)}</details>') if group else ""

    rating = f'<p class="notice">Still comparing {to_rate} ideas with what you wrote about yourself. Reload this page in a few minutes.</p>' if to_rate else ""
    invite = "" if personal.about(settings) else (f' <a href="{url("settings")}#about">Tell Evolver about yourself</a> to see how well each idea suits you.')
    body = f"""<h1>Ideas</h1>{flash_html(message, error)}{rating}
{f'<section class="card"><h2>Interesting to you</h2>{table(groups[0])}</section>' if groups[0] else ''}
<section class="card"><h2>{'Best for you first' if rated else 'Best first'} <span class="muted">· {len(groups[1])}</span></h2>
<p class="muted small">New: no follow-up yet. Improving: its last follow-up raised the score, so it gets another one. Resting: follow-ups stopped helping.{invite}</p>
{table(groups[1]) if groups[1] or insert else '<p class="muted">No ideas yet.</p>'}</section>
{folded(groups[2], "Don’t suit you", f"These score below {personal.MIN_FIT:g} on “suits you” and get no more research. Mark one as interesting to bring it back.")}
{folded(groups[3], "Not for me", "Your own no’s. When the search finds one of these again, it stays here.")}"""
    return layout("Ideas", body, "ideas")


def plan_html(r) -> str:
    """The test plan of an idea that was marked as interesting."""
    import evidence
    plan = json.loads(r["plan"] or "{}")
    again = (f'<form method="post" action="{url("plan")}"><input type="hidden" name="idea" value="{r["id"]}">'
             f'<button class="link">{"Try again" if "error" in plan else "Write a new plan with what is known now"}</button></form>')
    if why := evidence.on_hold(r):
        if "error" in plan or not plan:
            return f'<section class="card"><h2>Test plan</h2><p class="old">{plan_state(r)}: {e(why)}</p></section>'
        again = f'<p class="old">No new plan is written while this idea is on hold: {e(why)}</p>'
    if not plan:
        return (f'<section class="card"><h2>Test plan</h2><p class="muted">{plan_state(r)}. It looks up prices, places to find customers and '
                'rules, so this takes a few minutes. Reload this page to see it.</p></section>')
    if "error" in plan:
        return f'<section class="card"><h2>Test plan</h2><p class="error">It could not be written: {e(plan["error"])}</p>{again}</section>'

    def part(title, text):
        return f"<h3>{title}</h3><p>{e(text)}</p>" if text else ""

    def bullets(title, items):
        return f"<h3>{title}</h3><ul>{''.join(f'<li>{i}</li>' for i in items)}</ul>" if items else ""
    places = [f'<strong>{safe_link(p["url"], p["where"]) if p["url"] else e(p["where"])}</strong>: {e(p["how"])}' for p in plan["first_customers"]]
    local = f'<div><h4>{e(plan["language"] or "In their language")}</h4><div class="letter">{e(plan["message_local"])}</div></div>' if plan["message_local"] else ""
    return f"""<section class="card plan"><h2>Test plan <span class="muted">· written {when(r['plan_at'])}</span></h2>
{part("What you offer", plan["offer"])}{part("What you ask for it", plan["price"])}
{bullets("Where the first customers are", places)}
<h3>A first message</h3><div class="letters"><div>{"<h4>English</h4>" if local else ""}<div class="letter">{e(plan["message"])}</div></div>{local}</div>
{part("The first version", plan["first_version"])}{bullets("Step by step", map(e, plan["steps"]))}
<dl><dt>Go on if</dt><dd>{e(plan["go"])}</dd><dt>Stop or change if</dt><dd>{e(plan["stop"])}</dd><dt>Costs</dt><dd>{e(plan["costs"])}</dd></dl>
{bullets("What can go wrong", map(e, plan["risks"]))}
<p class="muted small">Written by Opus from the dossier below and a few searches. Check prices and rules yourself before you rely on them.</p>{again}</section>"""


def vote_card(r) -> str:
    """What the person thinks of an idea, on its own page."""
    if r["status"] in ("new", "requeue", "merged"):
        return ""
    back = '<input type="hidden" name="done" value="page">'
    note = f'<input name="note" maxlength="500" placeholder="Why, or what to take into account (optional)" value="{e(r["vote_note"])}">'
    if r["vote"]:
        said = "You marked this idea as <strong>interesting</strong>." if r["vote"] == 1 else "You said this idea is <strong>not for you</strong>."
        return (f'<div class="opinion"><div>{said}</div><div class="row">{vote_form(r["id"], note + f"<button name=vote value={r["vote"]} class=secondary>Save note</button>", back)}'
                f'{vote_form(r["id"], "<button name=vote value=0 class=link>Undo</button>", back)}</div></div>')
    no = '<button name="vote" value="-1" class="secondary">Not for me</button>' if r["status"] == "elite" else ""
    return f'<div class="opinion">{vote_form(r["id"], note + f"<button name=vote value=1>Interesting</button>{no}", back)}</div>'


def hold_card(r, shown: set[int]) -> str:
    """Why an idea is on hold, and the button to lift that."""
    import evidence
    if not evidence.on_hold(r):
        return ""
    hold = json.loads(r["hold"])
    links = quote_links(hold["quotes"], shown)
    state = ("A review looks at this in one of the next generations. It can end the hold or keep it." if hold["by"] == "triage" else
             "A review looked at this and kept the hold. New evidence can still end it.")
    return f"""<div class="hold"><div><strong>On hold.</strong> {e(hold['why'])}{links}</div>
<div class="small muted">Put on hold {when(hold['since'])}. {state} Until then no test plan is written for it. If you know better, lift the hold: these quotes can't bring it back.</div>
<form method="post" action="{url('hold')}"><input type="hidden" name="idea" value="{r['id']}"><button class="secondary small">Lift the hold</button></form></div>"""


def quote_links(ids: list[int], shown: set[int]) -> str:
    """Links from a claim to the quotes it rests on, further down on the page."""
    links = " ".join(f'<a href="#q{i}">[{n}]</a>' for n, i in enumerate([i for i in ids if i in shown], 1))
    return f' <span class="small">{links}</span>' if links else ""


# What a quote about money seems to be while it waits for a review: a price that someone asks is not a payment.
SEEMS = {"list_price": "seems to be a listed price", "budget": "seems to be a budget for outside work", "purchase": "seems to be a purchase",
         "would_pay": "seems to say that they would pay", "vacancy": "seems to be a job on the payroll"}
WHERE_FOUND = {"page": "found on the page", "search_excerpt": "found in the text of a search result"}


def quote_item(q, english: dict, buttons: bool, in_group: dict[int, int], doubtful: set[int]) -> str:
    """A quote of the dossier, with what is known about it. `in_group`: quote -> the first quote from the same buyer or
    seller. `doubtful`: the buyers and sellers that may be counted already (evidence.parties)."""
    import evidence
    known = []
    if q["kind"] is not None:
        known = [evidence.price_text(q) and f"<strong>{e(evidence.price_text(q))}</strong>", e(q["who"]), e(q["market"]), e(q["dated"]) if len(q["dated"] or "") > 4 else ""]
        if q["id"] in in_group:
            known.append(f'<a href="#q{in_group[q["id"]]}">same {"seller" if q["speaker"] == "seller" else "buyer or job"} as this quote</a>')
        elif q["party"] in doubtful:
            known.append(f'perhaps from a {"seller" if q["kind"] == "list_price" else "buyer"} that is counted already')
    elif q["triage"] == "failed":
        known = ["could not be sorted"]
    else:
        known = ["not sorted yet"]
    if q["verdict"] == "new" and q["suggests"]:
        known.append({"need": "seems to show the need", "payment": SEEMS.get(q["kind"], "seems to be about money, but shows no payment"), "gap": "seems to show a gap",
                      "against": "seems to speak against the idea", "no": "seems to be about something else"}[q["suggests"]])
    check = ""
    if q["flagged"]:
        check = '<span class="ok">You asked to check this again. A review does that in one of the next generations.</span>'
    elif buttons:
        check = (f'<form method="post" action="{url("check-quote")}" class="check"><input type="hidden" name="quote" value="{q["id"]}">'
                 '<button class="link">Check this again</button></form>')
    return (f'<li class="verified" id="q{q["id"]}">{quote_html(q["quote"], english)}<div class="small">{" · ".join(filter(None, known))}</div>'
            f'<div class="small">✓ {WHERE_FOUND.get(q["matched"], "verified; where it was found was not recorded")} · {year_html(q["year"])}{safe_link(q["url"], q["url"])} {check}</div></li>')


# The dossier as the page shows it: heading, kinds of money (None: all), title.
DOSSIER_PARTS = (("against", None, "Evidence against"), ("need", None, "People with the need"), ("payment", ("purchase",), "Paid for outside work"),
                 ("payment", ("budget",), "Asked for outside work"), ("payment", ("would_pay",), "Say they would pay"),
                 ("payment", ("list_price",), "Listed prices: what sellers ask, not what anyone paid"),
                 ("payment", ("vacancy",), "Jobs on the payroll: they want staff, not a service"), ("payment", ("complaint", "unknown"), "Other signs of payment"),
                 ("gap", None, "Gaps in existing options"), ("new", None, "Waiting to be sorted or reviewed, not in the counts yet"))


def dossier_html(r, quotes: list, english: dict) -> str:
    """What is known about an idea: the notes of the last review, and every quote under what it proves."""
    import evidence
    notes, history = json.loads(r["dossier"] or "{}"), json.loads(r["history"] or "[]")
    shown = {q["id"] for q in quotes}
    rows = f"<dt>Evidence</dt><dd>{e(evidence.summary(evidence.tally(quotes)))}</dd>" if quotes else ""
    for label, key in (("Payment", "payment"), ("Competitors", "competitors"), ("Still missing", "missing")):
        if notes.get(key):
            origin = evidence.note_origin(r, key)
            rows += (f"<dt>{label}</dt><dd>{e(notes[key])}{quote_links(notes.get(f'{key}_quotes') or [], shown)}"
                     + (f'<span class="small old">{e(origin)}</span>' if origin else "") + "</dd>")
    if len(history) > 1:
        rows += "<dt>Score by generation</dt><dd>" + " → ".join(f"{s:.1f} (gen {g})" for g, s in history) + "</dd>"
    first: dict[int, int] = {}
    in_group: dict[int, int] = {}
    parts = []
    for verdict, kinds, title in DOSSIER_PARTS:
        group = [q for q in quotes if q["verdict"] == verdict and (not kinds or (q["kind"] or "unknown") in kinds)]
        for q in group:
            if q["party"] is not None and first.setdefault(q["party"], q["id"]) != q["id"]:
                in_group[q["id"]] = first[q["party"]]
        if group:
            doubtful = {p for kind in kinds or () for p in evidence.parties(quotes, kind)[1]}
            items = "".join(quote_item(q, english, r["status"] == "elite", in_group, doubtful) for q in group)
            parts.append(f'<h3>{title}</h3><ul class="quotes">{items}</ul>')
    return f"<h2>Dossier</h2><dl>{rows}</dl>{''.join(parts)}" if rows or parts else ""


def page_finding(fid: int, message: str = "", error: str = "") -> str | None:
    import evidence
    import evolver
    import personal
    import web_experiments
    conn = evolver.db()
    try:
        r = conn.execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
        if not r:
            return None
        brief = conn.execute("SELECT * FROM briefs WHERE id=?", (r["brief_id"],)).fetchone()
        parent_ids = json.loads(r["parents"] or "[]")
        parents = conn.execute(f"SELECT id, data, score FROM findings WHERE id IN ({','.join('?' * len(parent_ids))})",
                               parent_ids).fetchall() if parent_ids else []
        dossier = conn.execute(f"SELECT * FROM evidence WHERE idea=? AND verdict IN ({','.join('?' * len(evidence.SHOWN))}) ORDER BY id",
                               (fid, *evidence.SHOWN)).fetchall()
        in_dossier = {(q["url"], q["quote"]) for q in dossier}
        first_quotes = [q for q in json.loads(r["verification"] or "[]") if (q["url"], q["quote"]) not in in_dossier]
        english = evolver.translations(conn, [q["quote"] for q in [*dossier, *first_quotes]] + ([brief["brief"]] if brief else []))
        rest_after = int(evolver.get_settings(conn)["rest_after"])
        children = [c for c in conn.execute("SELECT id, data, score, parents, status FROM findings WHERE parents != '[]'")
                    if fid in json.loads(c["parents"] or "[]")]
        offers = web_experiments.offer_links(conn, r)
    finally:
        conn.close()
    d = json.loads(r["data"])
    cell = (f"<dt>Grid cell</dt><dd>{e(r['industry'])} × {e(r['customer_type'])} · {e(r['region'])}</dd>"
            if r["industry"] else "")
    fields = cell + "".join(f"<dt>{label}</dt><dd>{e(d.get(key))}</dd>" for label, key in [
        ("Customer", "customer"), ("Pain", "pain"), ("Current workaround", "current_workaround"),
        ("Willingness to pay", "willingness_to_pay"), ("Service idea", "service_idea")] if d.get(key))
    if r["fit"] is not None:
        fields += f"<dt>Suits you</dt><dd>{score_badge(r['fit'], 7.5, 5)} {e(r['fit_reason'])}</dd>"
    quotes = "".join(
        f'<li class="{e(q["status"])}">{quote_html(q["quote"], english)}<div class="small">'
        f'{"✓ " + WHERE_FOUND.get(q.get("matched"), "verified; where it was found was not recorded") if q["status"] == "verified" else "✗ " + e(q["status"])} · '
        f'{year_html(q.get("year"))}{safe_link(q["url"], q["url"])}</div></li>' for q in first_quotes)
    title = "Quotes that don’t count" if dossier else "Evidence"
    explain = '<p class="muted small">They were not found on the page they cite, or a review threw them out.</p>' if dossier else ""
    first_html = (f'<h2>{title} <span class="muted">· {r["quotes_verified"]} of the first {r["quotes_total"]} quotes verified</span></h2>{explain}'
                  f'<ul class="quotes">{quotes or "<li class=muted>No quotes.</li>"}</ul>') if quotes or not dossier else ""

    def link_list(rows):
        return ", ".join(f'<a href="{url(f"finding/{x["id"]}")}">#{x["id"]} {e(json.loads(x["data"]).get("title"))}</a>'
                         for x in rows) or "–"
    status = {"elite": "resting" if evolver.resting(r, rest_after) else "active", "declined": "not for you", "superseded": "pushed out of its cell",
              "reshaped": "replaced by a rewritten version", "retired": "retired",
              "new": "not judged yet", "requeue": "waiting to be judged again"}
    if r["merged_into"]:
        merged = f' · merged into <a href="{url(f"finding/{r["merged_into"]}")}">#{r["merged_into"]}</a>'
    elif (r["reshape"] or "").isdigit():
        merged = f' · rewritten as <a href="{url(f"finding/{r["reshape"]}")}">#{r["reshape"]}</a>'
    else:
        merged = ""
    body = f"""<p><a href="{url('ideas')}">← Ideas</a></p>{flash_html(message, error)}
<section class="card"><h1>{score_badge(r['score'])} {e(d.get('title'))}</h1>
<p class="muted">#{r['id']} · generation {r['generation']} · {e(status.get(r['status'], r['status']))}{merged}
· found {when(r['created_at'])}</p>{hold_card(r, {q["id"] for q in dossier})}{vote_card(r)}{offers}
<dl>{fields}</dl></section>
{plan_html(r) if personal.marked(r) else ''}
<section class="card">
<h2>Judge</h2><p>{e(r['reason'] or '–')}</p>
{dossier_html(r, dossier, english)}
{first_html}
<h2>Lineage</h2><dl><dt>Builds on</dt><dd>{link_list(parents)}</dd><dt>Led to</dt><dd>{link_list(children)}</dd></dl>
{f'<h2>Worker brief <span class="muted">· {e(brief["kind"])}</span></h2><p class="small">{e(english.get(brief["brief"]) or brief["brief"])}</p>' if brief else ''}
</section>"""
    return layout(d.get("title") or "Finding", body, "ideas")


def search_card() -> str:
    import evolver
    problem = evolver.SERVICE["problem"]
    has_key = (evolver.DATA / evolver.SEARCH_KEY).exists()
    day, month = evolver.count_searches(time.time() - 86400), evolver.count_searches(time.time() - 30 * 86400)
    left = evolver.searches_left() if has_key else None
    state = (f"""<p class="error">Keenable does not answer: {e(problem)} Workers search with Claude's own search instead. That
uses more of your plan's limits, so the rest between generations is {evolver.BACKUP_REST} times longer until Keenable answers again.</p>""" if problem else f"""<p>Workers search with Keenable, a free search service, {
"with your API key: 100,000 searches a month" if has_key else "without a key: up to 1,000 searches an hour, and a monthly limit it does not publish"}.
If it stops answering, they switch to Claude's own search. That uses more of your plan's limits, so the rest between
generations is then {evolver.BACKUP_REST} times longer.</p>""")
    own = f" and {month['claude']} with Claude" if month["claude"] else ""
    left_text = f" {left:,} free searches left, Keenable says." if left is not None else ""
    return f"""<section class="card"><h2>Web search</h2>{state}
<p class="muted small">{day['keenable']} searches with Keenable in the last 24 hours; {month['keenable']}{own} in the last 30 days.{left_text}</p>
<form method="post" action="{url('search/key')}" class="inline">
<input name="key" type="password" placeholder="{'Replace the Keenable API key' if has_key else 'Paste a Keenable API key'}" required autocomplete="off" spellcheck="false">
<button>Save key</button></form>
<p class="muted small">A free key needs an account at {safe_link('https://app.keenable.ai/signup', 'keenable.ai')}, no payment card. It is kept on this server only.</p>
{f'<form method="post" action="{url("search/key/remove")}"><button class="link">Remove the key</button></form>' if has_key else ''}</section>"""


def profile_card(s: dict) -> str:
    """The profile: who would run the services."""
    import personal
    fields = "".join(f'<label>{label}<textarea name="{key}" rows="2" maxlength="600" placeholder="{e(example)}">{e(s["profile"].get(key))}</textarea></label>'
                     for key, label, example in personal.PROFILE)
    return f"""<section class="card" id="about"><h2>About you</h2>
<p class="muted small">The person who would run the services. Every idea gets a second score for how well it suits you. Ideas that don't suit
you get no more research, and new briefs take this into account. It is kept on this server and sent only to Claude, which is told to keep
it out of its web searches. Names and addresses are not needed.</p>
<form method="post" action="{url('profile')}" class="stack">{fields}<div class="row"><button>Save</button></div></form></section>"""


def page_settings(message: str = "", error: str = "") -> str:
    import claude_auth
    import evolver
    import grid as gridlib
    conn = evolver.db()
    try:
        s = evolver.get_settings(conn)
        check = evolver.get_meta(conn, "claude_check")
    finally:
        conn.close()
    token = claude_auth.load_token(evolver.DATA)
    saved = claude_auth.token_saved_at(evolver.DATA)
    login = _login if _login and not _login.expired else None

    if login and login.state == "waiting_for_code":
        claude_html = f"""<ol class="steps">
<li><a class="button" href="{e(login.url)}" target="_blank" rel="noopener noreferrer">Open the Claude sign-in page</a>
<div class="muted small">Sign in with the account that has your subscription and approve. claude.ai then shows a code.</div></li>
<li><form method="post" action="{url('claude/code')}" class="inline">
<input name="code" placeholder="Paste the code from claude.ai" required autocomplete="off" spellcheck="false">
<button>Finish</button></form></li></ol>
<form method="post" action="{url('claude/cancel')}"><button class="link">Cancel</button></form>"""
    else:
        if token:
            source = (f"linked {when(dt.datetime.fromtimestamp(saved, dt.timezone.utc).isoformat(timespec='seconds'))}"
                      f" (the login lasts one year)" if saved else "linked through the server's environment")
            check_html = ""
            if check:
                check_html = (f'<p class="{"ok" if check["ok"] else "error"}">Last check {when(check["at"])}: '
                              f'{e(check["message"])}</p>')
            claude_html = f"""<p>Subscription <strong>{source}</strong>.</p>{check_html}
<div class="row"><form method="post" action="{url('claude/start')}"><button>Log in to Claude again</button></form>
<form method="post" action="{url('claude/check')}"><button class="secondary">Check the login</button></form>
{'<form method="post" action="' + url('claude/disconnect') + '"><button class="secondary danger">Disconnect</button></form>' if saved else ''}</div>"""
        else:
            claude_html = f"""<p>No Claude subscription is linked. Evolver waits until one is.</p>
<form method="post" action="{url('claude/start')}"><button>Log in to Claude</button></form>"""

    grid = gridlib.normalize(s["grid"])
    paused = s["paused"]
    body = f"""<h1>Settings</h1>{flash_html(message, error)}
{profile_card(s)}
<section class="card"><h2>Claude subscription</h2>{claude_html}</section>
{search_card()}
<section class="card"><h2>Evolution</h2>
<form method="post" action="{url('settings')}" class="stack">
<label>Focus <span class="muted small">What kind of demand counts. The judge scores against this; it applies from the next generation.</span>
<textarea name="focus" rows="4" required maxlength="2000">{e(s['focus'])}</textarea></label>
<div class="row">
<label>Workers per generation <input type="number" name="briefs_per_gen" min="1" max="200" value="{s['briefs_per_gen']}"></label>
<label>Workers at the same time <input type="number" name="concurrency" min="1" max="10" value="{s['concurrency']}"></label>
<label>Minutes between generations, at least <input type="number" name="interval_min" min="5" max="1440" step="any" value="{s['interval_min']:g}"></label>
<label>Waiting quotes to sort between generations, at most (0 = none) <input type="number" name="backfill_quotes" min="0" max="2000" value="{s['backfill_quotes']}"></label>
</div>
<p class="muted small">For every quote, Evolver records who said it and what was asked or paid. Quotes that are still without that, mostly from
before it did so, are sorted while it rests: about 40 per Claude call. Scores only change at an idea's next review.</p>
<p class="muted small">Every worker and judge call uses your Claude plan's usage limits, which your own Claude use shares. The time between
generations grows by itself if the searches would go over Keenable's free 100,000 a month.</p>
<button>Save</button></form></section>
<section class="card"><h2>Niche grid</h2>
<p class="muted small">Explore briefs go to the least-searched industry × customer type × region cells; each
industry × customer cell keeps its best few ideas. One entry per line. Changes apply to the next planned generation;
findings already placed keep their labels (labels no longer listed show up as “other”).</p>
<form method="post" action="{url('grid')}" class="stack">
<div class="grid4">
<label>Industries ({len(grid['industries'])})<textarea name="industries" rows="12">{e(chr(10).join(grid['industries']))}</textarea></label>
<label>Customer types ({len(grid['customers'])})<textarea name="customers" rows="12">{e(chr(10).join(grid['customers']))}</textarea></label>
<label>Regions ({len(grid['regions'])})<textarea name="regions" rows="12">{e(chr(10).join(grid['regions']))}</textarea></label>
<label>Sources to start from ({len(grid['sources'])})<textarea name="sources" rows="12">{e(chr(10).join(grid['sources']))}</textarea></label>
</div>
<div class="row">
<label>Workers building on ideas (%) <input type="number" name="exploit_share" min="0" max="90" step="5" value="{round(float(s['exploit_share']) * 100)}"></label>
<label>Exploring workers that start from paid work (%) <input type="number" name="jobs_share" min="0" max="100" step="5" value="{round(float(s['jobs_share']) * 100)}"></label>
<label>Exploring workers for the first region in the list (%, 0 = all regions alike) <input type="number" name="home_share" min="0" max="100" step="5" value="{round(float(s['home_share']) * 100)}"></label>
<label>Minimum score to enter the pool <input type="number" name="min_elite_score" min="0" max="10" step="0.5" value="{float(s['min_elite_score']):g}"></label>
<label>Ideas per cell <input type="number" name="ideas_per_cell" min="1" max="10" value="{s['ideas_per_cell']}"></label>
<label>Rounds without improvement before an idea rests <input type="number" name="rest_after" min="1" max="20" value="{s['rest_after']}"></label>
</div>
<p class="muted small">{len(grid['industries']) * len(grid['customers']) * len(grid['regions'])} explore cells,
{len(grid['industries']) * len(grid['customers'])} cells for ideas. The rest of each generation's workers explore.</p>
<div class="row"><button>Save grid</button></div></form>
<form method="post" action="{url('grid/reset')}"><button class="link">Reset the grid to the defaults</button></form></section>
<section class="card"><h2>Control</h2><div class="row">
<form method="post" action="{url('resume' if paused else 'pause')}"><button class="secondary">{'Resume' if paused else 'Pause'}</button></form>
<form method="post" action="{url('run-now')}"><button class="secondary">Start the next generation now</button></form>
</div><p class="muted small">{'Paused: no new generations start.' if paused else 'Pausing lets a running generation finish its current step first.'}</p></section>"""
    return layout("Settings", body, "settings")


# --- actions ---------------------------------------------------------------------------------------

def action_settings(form: dict) -> tuple[str, str]:
    import evolver
    try:
        values = {
            "focus": form.get("focus", "").strip()[:2000],
            "briefs_per_gen": min(200, max(1, int(form.get("briefs_per_gen", "8")))),
            "concurrency": min(10, max(1, int(form.get("concurrency", "3")))),
            "interval_min": min(1440.0, max(5.0, float(form.get("interval_min", "60")))),
            "backfill_quotes": min(2000, max(0, int(form.get("backfill_quotes", "160")))),
        }
    except ValueError:
        return "", "Those numbers did not look right."
    if not values["focus"]:
        return "", "The focus cannot be empty."
    conn = evolver.db()
    try:
        evolver.save_settings(conn, values)
    finally:
        conn.close()
    evolver.WAKE.set()
    return "Saved.", ""


def action_grid(form: dict) -> tuple[str, str]:
    import evolver
    import grid as gridlib
    lists = {k: [line for line in form.get(k, "").splitlines() if line.strip()][:100] for k in gridlib.GRID_KEYS}
    if any(not v for v in lists.values()):
        return "", "Every list needs at least one entry."
    try:
        exploit = min(90, max(0, float(form.get("exploit_share", "40")))) / 100
        jobs_share = min(100, max(0, float(form.get("jobs_share", "35")))) / 100
        home_share = min(100, max(0, float(form.get("home_share", "0")))) / 100
        min_score = min(10.0, max(0.0, float(form.get("min_elite_score", "5"))))
        per_cell = min(10, max(1, int(form.get("ideas_per_cell", "3"))))
        rest_after = min(20, max(1, int(form.get("rest_after", "1"))))
    except ValueError:
        return "", "Those numbers did not look right."
    conn = evolver.db()
    try:
        evolver.save_settings(conn, {"grid": gridlib.normalize(lists), "exploit_share": exploit, "jobs_share": jobs_share, "home_share": home_share, "min_elite_score": min_score,
                                     "ideas_per_cell": per_cell, "rest_after": rest_after})
    finally:
        conn.close()
    return "Grid saved. It applies from the next planned generation.", ""


def action_grid_reset() -> tuple[str, str]:
    import evolver
    import grid as gridlib
    conn = evolver.db()
    try:
        evolver.save_settings(conn, {"grid": gridlib.DEFAULT_GRID})
    finally:
        conn.close()
    return "The grid is back to the defaults.", ""


def action_profile(form: dict) -> tuple[str, str]:
    import evolver
    import personal
    profile = {key: " ".join(form.get(key, "").split())[:600] for key, _, _ in personal.PROFILE}
    conn = evolver.db()
    try:
        evolver.save_settings(conn, {"profile": profile})
        if not any(profile.values()):
            with conn:
                conn.execute("UPDATE findings SET fit=NULL, fit_reason=NULL, fit_key=NULL")
            return "Saved. Without a profile, all ideas count as suitable.", ""
        to_rate = personal.unrated(conn, evolver.get_settings(conn))
    finally:
        conn.close()
    personal.ASK.set()
    return f"Saved. Opus now compares {to_rate} ideas with this, which takes a few minutes. You see the result on the Ideas page." if to_rate else "Saved.", ""


def action_vote(form: dict) -> tuple[str, str, str]:
    """Returns the page to go to as well: the next idea in the list, or the idea's own page."""
    import evolver
    import personal
    idea, value, at, done = form.get("idea", ""), form.get("vote", ""), form.get("at", ""), form.get("done", "")
    if not idea.isdigit() or value not in ("1", "0", "-1"):
        return "", "That vote did not look right.", "ideas"
    conn = evolver.db()
    try:
        known = personal.vote(conn, int(idea), int(value), form.get("note"))
    finally:
        conn.close()
    personal.ASK.set()
    if done == "page":
        return ("Saved.", "", f"finding/{idea}") if known else ("", "This idea can't be voted on.", f"finding/{idea}")
    if not known:
        return "", "This idea can't be voted on any more.", "ideas"
    if done or value == "0":  # the reason is in, or the vote is taken back
        return "", "", f"ideas#i{at if at.isdigit() and value != '0' else idea}"
    return "", "", f"ideas?voted={idea}&at={at if at.isdigit() else 0}#voted"


def action_plan(form: dict) -> tuple[str, str, str]:
    import evolver
    import personal
    idea = form.get("idea", "")
    if not idea.isdigit():
        return "", "Which idea?", "ideas"
    conn = evolver.db()
    try:
        with conn:  # the present plan goes: not while an idea is on hold, because then no new one is written
            done = conn.execute("UPDATE findings SET plan=NULL, plan_at=NULL WHERE id=? AND vote=1 AND hold IS NULL", (int(idea),)).rowcount
    finally:
        conn.close()
    personal.ASK.set()
    return "", "" if done else "No new plan is written for this idea now.", f"finding/{idea}"


def action_check_quote(form: dict) -> tuple[str, str, str]:
    """The person wants a quote checked again."""
    import evidence
    import evolver
    quote = form.get("quote", "")
    conn = evolver.db()
    try:
        idea = evidence.flag(conn, int(quote)) if quote.isdigit() else None
    finally:
        conn.close()
    return ("", "", f"finding/{idea}#q{quote}") if idea else ("", "That quote can't be checked again.", "ideas")


def action_lift_hold(form: dict) -> tuple[str, str, str]:
    import evidence
    import evolver
    import personal
    idea = form.get("idea", "")
    if not idea.isdigit():
        return "", "Which idea?", "ideas"
    conn = evolver.db()
    try:
        lifted = evidence.lift_hold(conn, int(idea))
    finally:
        conn.close()
    personal.ASK.set()  # its test plan may have been waiting
    return ("The hold is lifted.", "", f"finding/{idea}") if lifted else ("", "This idea is not on hold.", f"finding/{idea}")


def action_claude_start() -> tuple[str, str]:
    global _login
    import claude_auth
    import evolver
    with _login_lock:
        if _login:
            _login.close()
        _login = claude_auth.LoginSession(evolver.CLAUDE, evolver.DATA)
        try:
            _login.start()
        except OSError as exc:
            _login.state, _login.error = "failed", f"Could not start Claude Code: {exc}"
        if _login.state == "failed":
            err = _login.error or "The sign-in could not start."
            _login.close()
            _login = None
            return "", err
    return "", ""


def action_claude_code(code: str) -> tuple[str, str]:
    global _login
    import claude_auth
    import evolver
    import personal
    with _login_lock:
        login = _login
        if not login or login.state != "waiting_for_code" or login.expired:
            return "", "That sign-in has expired. Press “Log in to Claude” to start again."
        if not code.strip():
            return "", "Paste the code from claude.ai."
        try:
            login.submit_code(code)
        except (OSError, RuntimeError) as exc:
            login.state, login.error = "failed", str(exc)
        _login = None
        if login.state != "done" or not login.token:
            return "", login.error or "The sign-in did not finish."
        claude_auth.save_token(evolver.DATA, login.token)
    conn = evolver.db()
    try:
        check = evolver.check_claude(conn)
    finally:
        conn.close()
    evolver.WAKE.set()
    personal.ASK.set()
    if check["ok"]:
        return "Claude is linked. " + check["message"], ""
    return "", "A token was saved, but the test call failed: " + check["message"]


def action_claude_check() -> tuple[str, str]:
    import evolver
    conn = evolver.db()
    try:
        check = evolver.check_claude(conn)
    finally:
        conn.close()
    return (check["message"], "") if check["ok"] else ("", check["message"])


def action_claude_disconnect() -> tuple[str, str]:
    import claude_auth
    import evolver
    claude_auth.delete_token(evolver.DATA)
    conn = evolver.db()
    try:
        evolver.set_meta(conn, "claude_check", None)
    finally:
        conn.close()
    return "The Claude login was removed from this server. (It stays valid at claude.ai until it expires.)", ""


def action_search_key(key: str) -> tuple[str, str]:
    import evolver
    import webtools
    key = key.strip()
    if not re.fullmatch(r"[\x21-\x7e]{8,300}", key):
        return "", "That does not look like an API key."
    try:
        webtools.search("small business owners forum", 1, key=key, retries=1, timeout=15)
    except Exception as exc:  # noqa: BLE001
        return "", f"Keenable did not accept that key, so it was not saved: {exc}"
    evolver.save_secret(evolver.DATA / evolver.SEARCH_KEY, key)
    evolver.search_problem(recheck=True)
    return "The key works and is saved. Workers use it from their next search.", ""


def action_search_key_remove() -> tuple[str, str]:
    import evolver
    (evolver.DATA / evolver.SEARCH_KEY).unlink(missing_ok=True)
    evolver.search_problem(recheck=True)
    return "The key was removed. Workers search without one.", ""


def action_pause(paused: bool) -> tuple[str, str]:
    import evolver
    conn = evolver.db()
    try:
        evolver.save_settings(conn, {"paused": paused})
    finally:
        conn.close()
    evolver.WAKE.set()
    return ("Paused." if paused else "Resumed."), ""


def action_run_now() -> tuple[str, str]:
    import evolver
    evolver.WAKE.set()
    return "The next generation starts now (unless one is already running or the usage limit is reached).", ""


# --- HTTP ------------------------------------------------------------------------------------------

_flash: dict[str, tuple[str, str]] = {}  # session key -> (message, error) shown once on the next page


class Handler(BaseHTTPRequestHandler):
    server_version = "evolver"

    def log_message(self, fmt, *args):  # quieter: only errors
        pass

    # helpers

    def client_ip(self) -> str:
        if TRUST_PROXY:
            return self.headers.get("X-Evolver-Client-IP") or self.client_address[0]
        return self.client_address[0]

    def cookie(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return None

    def send(self, status: int, body: str | bytes, ctype: str = "text/html; charset=utf-8", headers: dict | None = None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")  # "no-referrer" makes browsers send Origin: null on POST
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; img-src 'self'; "
                                                    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, path: str, headers: dict | None = None):
        self.send_response(303)
        self.send_header("Location", url(path))
        self.send_header("Content-Length", "0")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def cookie_header(self, value: str, max_age: int) -> str:
        secure = "; Secure" if ORIGIN.startswith("https://") else ""
        return f"{COOKIE}={value}; Max-Age={max_age}; Path={BASE or '/'}/; HttpOnly; SameSite=Strict{secure}"

    def form(self) -> dict | None:
        """The fields of the form that was sent; the first value if a name comes twice. None if it is too long: half a form
        could be saved as if it was all of it."""
        length = max(0, int(self.headers.get("Content-Length") or 0))
        if length > MOST_FORM:
            left = min(length, MOST_READ)
            while left > 0 and (part := self.rfile.read(min(left, 65536))):  # a proxy that is still sending would miss the answer
                left -= len(part)
            self.close_connection = True
            return None
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def same_origin(self) -> bool:
        if not ORIGIN:
            return True
        origin = self.headers.get("Origin")
        if origin:
            return origin.rstrip("/") == ORIGIN
        return (self.headers.get("Referer") or "").startswith(ORIGIN + "/")

    # routes

    def do_GET(self):
        path, query = urllib.parse.urlsplit(self.path).path, urllib.parse.urlsplit(self.path).query
        if path == "/health":
            return self.send(200, "ok", "text/plain")
        if path == "/static/style.css":
            return self.send(200, (STATIC / "style.css").read_bytes(), "text/css; charset=utf-8")
        if path == "/login":
            return self.send(200, page_login())
        if not valid_session(self.cookie()):
            return self.redirect("login")
        import web_experiments
        session = _key(self.cookie() or "")
        (message, error), kept = _flash.pop(session, ("", "")), web_experiments.take_kept(session)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/":
            return self.send(200, page_dashboard(message, error, kept))
        if path == "/ideas":
            return self.send(200, page_ideas(query, message, error))
        if path == "/settings":
            return self.send(200, page_settings(message, error))
        if path.startswith("/finding/") and path[9:].isdigit():
            page = page_finding(int(path[9:]), message, error)
            if page:
                return self.send(200, page)
        page = web_experiments.page(path, query, message, error, kept)
        if page:
            return self.send(200, page)
        self.send(404, layout("Not found", '<p>Not found.</p>', "dashboard"))

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if not self.same_origin():
            return self.send(403, "Forbidden", "text/plain")
        form = self.form()
        if form is None:
            return self.send(413, layout("Too long", '<section class="card"><h1>That was too long</h1><p>Nothing was saved. '
                                                     f'Shorten the text and try again. <a href="{url()}">To the dashboard</a></p></section>'))
        if path == "/login":
            ip = self.client_ip()
            stored = os.environ.get("EVOLVER_ADMIN_PASSWORD_HASH", "")
            if throttled(ip):
                return self.send(429, page_login("Too many attempts. Try again in 15 minutes."))
            if not stored or not check_password(form.get("password", ""), stored):
                note_failure(ip)
                time.sleep(1)
                return self.send(401, page_login("That password is not right."))
            token = new_session()
            return self.redirect("", {"Set-Cookie": self.cookie_header(token, SESSION_SECONDS)})
        if not valid_session(self.cookie()):
            return self.redirect("login")
        if path == "/logout":
            end_session(self.cookie())
            return self.redirect("login", {"Set-Cookie": self.cookie_header("", 0)})

        import web_experiments
        if path in web_experiments.ACTIONS:
            message, error, target = web_experiments.handle(path, form, _key(self.cookie() or ""))
            _flash[_key(self.cookie() or "")] = (message, error)
            return self.redirect(target)

        actions = {
            "/settings": lambda: action_settings(form),
            "/profile": lambda: action_profile(form),
            "/vote": lambda: action_vote(form),
            "/plan": lambda: action_plan(form),
            "/check-quote": lambda: action_check_quote(form),
            "/hold": lambda: action_lift_hold(form),
            "/grid": lambda: action_grid(form),
            "/grid/reset": action_grid_reset,
            "/claude/start": action_claude_start,
            "/claude/code": lambda: action_claude_code(form.get("code", "")),
            "/claude/check": action_claude_check,
            "/claude/disconnect": action_claude_disconnect,
            "/claude/cancel": self._cancel_login,
            "/search/key": lambda: action_search_key(form.get("key", "")),
            "/search/key/remove": action_search_key_remove,
            "/pause": lambda: action_pause(True),
            "/resume": lambda: action_pause(False),
            "/run-now": action_run_now,
        }
        action = actions.get(path)
        if not action:
            return self.send(404, "Not found", "text/plain")
        message, error, *target = action()
        if message or error:
            _flash[_key(self.cookie() or "")] = (message, error)
        self.redirect(target[0] if target else "settings")

    @staticmethod
    def _cancel_login():
        global _login
        with _login_lock:
            if _login:
                _login.close()
            _login = None
        return "", ""


def serve() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"admin pages on http://{HOST}:{PORT}{BASE}/", flush=True)
    server.serve_forever()
