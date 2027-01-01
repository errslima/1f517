"""Admin pages for evolver: a dashboard of the evolution, a page per finding, and settings (including the
"Log in to Claude" button that links the subscription). Standard library only.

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


def quote_html(quote: str, english: dict) -> str:
    """A quote in its own words, with the translation underneath if it is not in English."""
    if quote not in english:
        note = '<div class="english muted">Not translated yet.</div>' if quote else ""
    else:
        note = f'<div class="english"><span class="muted">In English:</span> {e(english[quote])}</div>' if english[quote] else ""
    return f"<blockquote>{e(quote)}</blockquote>{note}"


def score_badge(score) -> str:
    if score is None:
        return '<span class="score none">–</span>'
    level = "high" if score >= 7 else "mid" if score >= 5 else "low"
    return f'<span class="score {level}">{score:.1f}</span>'


def layout(title: str, body: str, active: str = "", refresh: int | None = None) -> str:
    nav = ""
    if active:
        links = [("", "Dashboard", "dashboard"), ("settings", "Settings", "settings")]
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


def page_dashboard() -> str:
    import claude_auth
    import evolver
    import grid as gridlib
    conn = evolver.db()
    try:
        st = evolver.STATE
        settings = evolver.get_settings(conn)
        linked = bool(claude_auth.load_token(evolver.DATA))
        gens_done = conn.execute("SELECT COUNT(*) FROM generations WHERE finished_at IS NOT NULL").fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]
        with_evidence = conn.execute("SELECT COUNT(*) FROM findings WHERE quotes_verified > 0").fetchone()[0]
        elite_count = conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite'").fetchone()[0]
        rest_after = int(settings["rest_after"])
        resting = conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite' AND stalled >= ?", (rest_after,)).fetchone()[0]
        best = conn.execute("SELECT MAX(score) FROM findings WHERE status='elite'").fetchone()[0]
        day_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat(timespec="seconds")
        calls = conn.execute("SELECT role, COUNT(*) n, SUM(ok) ok FROM calls WHERE at > ? GROUP BY role",
                             (day_ago,)).fetchall()
        limits = conn.execute("SELECT COUNT(*) FROM calls WHERE at > ? AND error LIKE 'usage limit%'",
                              (day_ago,)).fetchone()[0]
        assessment = conn.execute("SELECT id, assessment FROM generations WHERE assessment IS NOT NULL"
                                  " ORDER BY id DESC LIMIT 1").fetchone()
        elites = conn.execute("SELECT * FROM findings WHERE status='elite' ORDER BY score DESC").fetchall()
        pages = {r["idea"]: (r["pages"], r["payment"]) for r in conn.execute(
            "SELECT idea, COUNT(DISTINCT url) pages, SUM(verdict='payment') payment FROM evidence"
            " WHERE verdict IN ('need','payment','gap','against') GROUP BY idea")}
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
    finally:
        conn.close()

    until = f" · until {when(st['until'])}" if st.get("until") else ""
    phase_class = "warn" if st["phase"] in ("waiting for Claude login", "Claude login needed", "paused",
                                             "usage limit reached") or st["phase"].startswith("error") else "ok"
    login_note = "" if linked else f' <a href="{url("settings")}">Log in to Claude →</a>'
    status = f"""<section class="card status {phase_class}">
<div><span class="label">Now</span><strong>{e(st['phase'])}</strong> {e(st.get('detail') or '')}{until}{login_note}</div>
<div class="muted">since {when(st.get('since'))} · Claude {'linked' if linked else 'not linked'} ·
searching with {"Claude's own search, because Keenable does not answer" if evolver.SERVICE['problem'] else 'Keenable'} ·
{settings['briefs_per_gen']} workers per generation, every {settings['interval_min']:g} min</div></section>"""

    call_map = {c["role"]: c for c in calls}
    def calls_text(role):
        c = call_map.get(role)
        return f"{c['n']}" + (f' <span class="muted">({c["n"] - (c["ok"] or 0)} failed)</span>' if c and c["n"] != c["ok"] else "") if c else "0"
    stats = f"""<section class="stats">
<div><span class="num">{gens_done}</span><span class="label">generations</span></div>
<div><span class="num">{total}</span><span class="label">findings</span></div>
<div><span class="num">{with_evidence}</span><span class="label">with verified quotes</span></div>
<div><span class="num">{elite_count}</span><span class="label">ideas in the pool ({resting} resting)</span></div>
<div><span class="num">{f'{best:.1f}' if best is not None else '–'}</span><span class="label">best score</span></div>
<div><span class="num">{calls_text('worker')}</span><span class="label">worker runs, 24 h</span></div>
<div><span class="num">{limits}</span><span class="label">usage-limit stops, 24 h</span></div>
</section>"""

    assess = ""
    if assessment:
        assess = (f'<section class="card"><h2>Latest assessment <span class="muted">· generation {assessment["id"]}</span></h2>'
                  f'<p>{e(assessment["assessment"])}</p></section>')

    if elites:
        rows = []
        for r in elites:
            d = json.loads(r["data"])
            own_pages = len({q["url"] for q in json.loads(r["verification"] or "[]") if q["status"] == "verified"})
            n_pages, n_payment = pages.get(r["id"], (own_pages, 0))
            missing = json.loads(r["dossier"] or "{}").get("missing")
            state = "resting" if r["stalled"] >= rest_after else "active"
            rows.append(f"""<tr><td>{score_badge(r['score'])}{trend(r)}</td>
<td><a href="{url(f'finding/{r["id"]}')}">{e(d.get('title'))}</a><div class="muted small">{e(d.get('customer'))}</div>
{f'<div class="small">Missing: {e(missing)}</div>' if missing else ''}</td>
<td class="small">{e(short(r['industry'] or '–'))}<div class="muted">{e(short(r['customer_type'] or ''))}{' · ' + e(short(r['region'])) if r['region'] else ''}</div></td>
<td class="num">{n_pages}</td><td class="num">{n_payment}</td><td class="small">{state}</td></tr>""")
        elite_html = ('<table><thead><tr><th>Score</th><th>Opportunity</th><th>Cell</th><th>Pages</th><th>Payment quotes</th><th>State</th></tr></thead>'
                      f'<tbody>{"".join(rows)}</tbody></table>')
    else:
        elite_html = '<p class="muted">No ideas in the pool yet.</p>'

    if gens:
        rows = []
        for g in gens:
            state = "done" if g["finished_at"] else "running"
            rows.append(f"""<tr><td class="num">{g['id']}</td><td>{when(g['started_at'])}</td><td>{state}</td>
<td class="num">{g['briefs']}{f' <span class="muted">({g["failed"]} failed)</span>' if g['failed'] else ''}</td>
<td class="num">{g['found']}</td><td class="num">{g['verified']}</td><td class="num">{g['kept']}</td><td class="num">{g['merged']}</td>
<td class="num">{f"{g['top10']:.2f}" if g['top10'] is not None else '–'}</td><td class="small">{e((g['assessment'] or '')[:220])}{'…' if g['assessment'] and len(g['assessment']) > 220 else ''}</td></tr>""")
        gen_html = ('<table><thead><tr><th>Gen</th><th>Started</th><th></th><th>Workers</th><th>Findings</th>'
                    '<th>Verified</th><th>In pool</th><th>Merged</th><th>Top 10 average</th><th>Assessment</th></tr></thead>'
                    f'<tbody>{"".join(rows)}</tbody></table>')
    else:
        gen_html = '<p class="muted">No generations yet.</p>'

    prob_html = ""
    if problems:
        items = "".join(f'<li>{when(p["at"])} · {e(p["role"])} ({e(p["model"])}): {e((p["error"] or "")[:200])}</li>'
                        for p in problems)
        prob_html = f'<section class="card"><h2>Recent problems</h2><ul class="small">{items}</ul></section>'

    body = (status + stats + assess
            + f'<section class="card"><h2>Niche grid <span class="muted">· industry × customer type</span></h2>{heat}</section>'
            + f'<section class="card"><h2>Ideas <span class="muted">· best first, up to {settings['ideas_per_cell']} per cell</span></h2>{elite_html}</section>'
            + f'<section class="card"><h2>Generations</h2>{gen_html}</section>' + prob_html)
    return layout("Dashboard", body, "dashboard", refresh=60)


def page_finding(fid: int) -> str | None:
    import evolver
    import webtools
    conn = evolver.db()
    try:
        r = conn.execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
        if not r:
            return None
        brief = conn.execute("SELECT * FROM briefs WHERE id=?", (r["brief_id"],)).fetchone()
        parent_ids = json.loads(r["parents"] or "[]")
        parents = conn.execute(f"SELECT id, data, score FROM findings WHERE id IN ({','.join('?' * len(parent_ids))})",
                               parent_ids).fetchall() if parent_ids else []
        dossier = evolver.dossier_rows(conn, fid)
        first_quotes = json.loads(r["verification"] or "[]")
        english = evolver.translations(conn, [q["quote"] for q in [*dossier, *first_quotes]] + ([brief["brief"]] if brief else []))
        rest_after = int(evolver.get_settings(conn)["rest_after"])
        children = [c for c in conn.execute("SELECT id, data, score, parents, status FROM findings WHERE parents != '[]'")
                    if fid in json.loads(c["parents"] or "[]")]
    finally:
        conn.close()
    d = json.loads(r["data"])
    cell = (f"<dt>Grid cell</dt><dd>{e(r['industry'])} × {e(r['customer_type'])} · {e(r['region'])}</dd>"
            if r["industry"] else "")
    fields = cell + "".join(f"<dt>{label}</dt><dd>{e(d.get(key))}</dd>" for label, key in [
        ("Customer", "customer"), ("Pain", "pain"), ("Current workaround", "current_workaround"),
        ("Willingness to pay", "willingness_to_pay"), ("Service idea", "service_idea")] if d.get(key))
    def how(link):
        return " in the search result" if webtools.is_unreadable(webtools.host_of(link)) else ""
    quotes = "".join(
        f'<li class="{e(q["status"])}">{quote_html(q["quote"], english)}'
        f'<div class="small">{"✓ verified" + how(q["url"]) if q["status"] == "verified" else "✗ " + e(q["status"])} · '
        f'{safe_link(q["url"], q["url"])}</div></li>'
        for q in first_quotes)

    def link_list(rows):
        return ", ".join(f'<a href="{url(f"finding/{x["id"]}")}">#{x["id"]} {e(json.loads(x["data"]).get("title"))}</a>'
                         for x in rows) or "–"
    status = {"elite": "resting" if r["stalled"] >= rest_after else "active", "superseded": "pushed out of its cell",
              "reshaped": "replaced by a rewritten version", "retired": "retired",
              "new": "not judged yet", "requeue": "waiting to be judged again"}
    if r["merged_into"]:
        merged = f' · merged into <a href="{url(f"finding/{r["merged_into"]}")}">#{r["merged_into"]}</a>'
    elif (r["reshape"] or "").isdigit():
        merged = f' · rewritten as <a href="{url(f"finding/{r["reshape"]}")}">#{r["reshape"]}</a>'
    else:
        merged = ""
    notes = json.loads(r["dossier"] or "{}")
    history = json.loads(r["history"] or "[]")
    dossier_html = "".join(f"<dt>{label}</dt><dd>{e(notes[key])}</dd>" for label, key in [
        ("Payment", "payment"), ("Competitors", "competitors"), ("Still missing", "missing")] if notes.get(key))
    if len(history) > 1:
        dossier_html += "<dt>Score by generation</dt><dd>" + " → ".join(f"{s:.1f} (gen {g})" for g, s in history) + "</dd>"
    dossier_html = f"<h2>Dossier</h2><dl>{dossier_html}</dl>" if dossier_html else ""
    for key, label in (("need", "People with the need"), ("payment", "Payment"), ("gap", "Gaps in existing options"),
                       ("against", "Evidence against")):
        items = "".join(f'<li class="verified">{quote_html(q["quote"], english)}<div class="small">'
                        f'{"verified" + how(q["url"]) + " · " if how(q["url"]) else ""}{safe_link(q["url"], q["url"])}</div></li>'
                        for q in dossier if q["verdict"] == key)
        if items:
            dossier_html += f'<h3>{label}</h3><ul class="quotes">{items}</ul>'
    body = f"""<p><a href="{url()}">← Dashboard</a></p>
<section class="card"><h1>{score_badge(r['score'])} {e(d.get('title'))}</h1>
<p class="muted">#{r['id']} · generation {r['generation']} · {e(status.get(r['status'], r['status']))}{merged}
· found {when(r['created_at'])}</p>
<dl>{fields}</dl>
<h2>Judge</h2><p>{e(r['reason'] or '–')}</p>
{dossier_html}
<h2>{'First evidence' if dossier else 'Evidence'} <span class="muted">· {r['quotes_verified']} of {r['quotes_total']} quotes verified</span></h2>
<ul class="quotes">{quotes or '<li class="muted">No quotes.</li>'}</ul>
<h2>Lineage</h2><dl><dt>Builds on</dt><dd>{link_list(parents)}</dd><dt>Led to</dt><dd>{link_list(children)}</dd></dl>
{f'<h2>Worker brief <span class="muted">· {e(brief["kind"])}</span></h2><p class="small">{e(english.get(brief["brief"]) or brief["brief"])}</p>' if brief else ''}
</section>"""
    return layout(d.get("title") or "Finding", body, "dashboard")


def search_card() -> str:
    import evolver
    problem = evolver.SERVICE["problem"]
    has_key = (evolver.DATA / evolver.SEARCH_KEY).exists()
    day, month = evolver.count_searches(86400), evolver.count_searches(30 * 86400)
    state = (f"""<p class="error">Keenable does not answer: {e(problem)} Workers search with Claude's own search instead. That
uses more of your plan's limits, so the rest between generations is {evolver.BACKUP_REST} times longer until Keenable answers again.</p>""" if problem else f"""<p>Workers search with Keenable, a free search service, {
"with your API key: 100,000 searches a month" if has_key else "without a key: up to 1,000 searches an hour, and a monthly limit it does not publish"}.
If it stops answering, they switch to Claude's own search. That uses more of your plan's limits, so the rest between
generations is then {evolver.BACKUP_REST} times longer.</p>""")
    own = f" and {month['claude']} with Claude" if month["claude"] else ""
    return f"""<section class="card"><h2>Web search</h2>{state}
<p class="muted small">{day['keenable']} searches with Keenable in the last 24 hours; {month['keenable']}{own} in the last 30 days.</p>
<form method="post" action="{url('search/key')}" class="inline">
<input name="key" type="password" placeholder="{'Replace the Keenable API key' if has_key else 'Paste a Keenable API key'}" required autocomplete="off" spellcheck="false">
<button>Save key</button></form>
<p class="muted small">A free key needs an account at {safe_link('https://app.keenable.ai/signup', 'keenable.ai')}, no payment card. It is kept on this server only.</p>
{f'<form method="post" action="{url("search/key/remove")}"><button class="link">Remove the key</button></form>' if has_key else ''}</section>"""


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
    flash = (f'<p class="notice">{e(message)}</p>' if message else "") + (f'<p class="error">{e(error)}</p>' if error else "")
    paused = s["paused"]
    body = f"""<h1>Settings</h1>{flash}
<section class="card"><h2>Claude subscription</h2>{claude_html}</section>
{search_card()}
<section class="card"><h2>Evolution</h2>
<form method="post" action="{url('settings')}" class="stack">
<label>Focus <span class="muted small">What kind of demand counts. The judge scores against this; it applies from the next generation.</span>
<textarea name="focus" rows="4" required maxlength="2000">{e(s['focus'])}</textarea></label>
<div class="row">
<label>Workers per generation <input type="number" name="briefs_per_gen" min="1" max="200" value="{s['briefs_per_gen']}"></label>
<label>Workers at the same time <input type="number" name="concurrency" min="1" max="10" value="{s['concurrency']}"></label>
<label>Minutes between generations <input type="number" name="interval_min" min="5" max="1440" step="any" value="{s['interval_min']:g}"></label>
</div>
<p class="muted small">Every worker and judge call uses your Claude plan's usage limits, which your own Claude use shares.</p>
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
<label>Exploring workers that start from job boards (%) <input type="number" name="jobs_share" min="0" max="100" step="5" value="{round(float(s['jobs_share']) * 100)}"></label>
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
        rest_after = min(20, max(1, int(form.get("rest_after", "2"))))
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

    def form(self) -> dict:
        length = min(int(self.headers.get("Content-Length") or 0), 20000)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def same_origin(self) -> bool:
        if not ORIGIN:
            return True
        origin = self.headers.get("Origin")
        if origin:
            return origin.rstrip("/") == ORIGIN
        return (self.headers.get("Referer") or "").startswith(ORIGIN + "/")

    # routes

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send(200, "ok", "text/plain")
        if path == "/static/style.css":
            return self.send(200, (STATIC / "style.css").read_bytes(), "text/css; charset=utf-8")
        if path == "/login":
            return self.send(200, page_login())
        if not valid_session(self.cookie()):
            return self.redirect("login")
        message, error = _flash.pop(_key(self.cookie() or ""), ("", ""))
        if path == "/":
            return self.send(200, page_dashboard())
        if path == "/settings":
            return self.send(200, page_settings(message, error))
        if path.startswith("/finding/") and path[9:].isdigit():
            page = page_finding(int(path[9:]))
            if page:
                return self.send(200, page)
        self.send(404, layout("Not found", '<p>Not found.</p>', "dashboard"))

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if not self.same_origin():
            return self.send(403, "Forbidden", "text/plain")
        form = self.form()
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

        actions = {
            "/settings": lambda: action_settings(form),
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
        message, error = action()
        if message or error:
            _flash[_key(self.cookie() or "")] = (message, error)
        self.redirect("settings")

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
