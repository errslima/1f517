"""The person behind the search: what they can and want to do (the profile), how well each idea suits them (fit), what
they think of it (votes), and a plan for testing the ideas they like on real customers.

None of this touches an idea's score, which stands for demand alone. It decides which ideas get research and in what
order they are shown. Without a profile every idea suits, and the search works as it does without this file.

`desk` runs in a thread of its own beside the loop, so that a vote or a changed profile is answered within minutes,
also in the middle of a generation.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
import traceback
import urllib.error
from pathlib import Path

import evolver
import webtools
from jsonfix import extract_json

# What the settings page asks: key, label, example.
PROFILE = (
    ("languages", "Languages you can use with customers", "e.g. English fluently, Dutch well enough for email but not for phone calls"),
    ("skills", "What you can do, and what you have", "e.g. programming, spreadsheets, ten years in logistics; 15 hours a week; € 500 to start with"),
    ("avoid", "What you don't want", "e.g. cold calling, evening work, anything that needs a licence"),
)
MIN_FIT = 4.0        # below this an idea gets no research and takes up no place in its cell
GOOD_FIT = 6.0       # from here on only demand counts; each point below it costs an idea half a point in rank
PENALTY = 0.5
FIT_BATCH = 40       # ideas per rating call
OPINIONS = 30        # latest votes that the planner and the rating get to see
REASONS = 5          # after this many new votes with a reason, all ideas are rated again
PLAN_TOOL_CALLS = 14
PLAN_GRACE = 60      # seconds after a vote before its plan is written: time to add a note, or to take the vote back

FIT_SYSTEM = (Path(__file__).parent / "prompts" / "fit.md").read_text()
TESTPLAN_SYSTEM = (Path(__file__).parent / "prompts" / "testplan.md").read_text()

ASK = threading.Event()  # there may be something to do: a vote, a changed profile, new ideas, a new login
WRITING: set[int] = set()  # the idea whose plan is being written right now


# --- what the rest of the program asks about an idea ---------------------------------------------------

def marked(row) -> bool:
    """The person found this idea interesting."""
    return row["vote"] == 1


def suits(row) -> bool:
    return marked(row) or row["fit"] is None or row["fit"] >= MIN_FIT


def rank(row) -> float:
    """The score, less something for an idea that suits the person only so-so."""
    penalty = 0 if marked(row) or row["fit"] is None else PENALTY * max(0.0, GOOD_FIT - row["fit"])
    return (row["score"] or 0.0) - penalty


# --- the profile ---------------------------------------------------------------------------------------

def about(settings: dict) -> str:
    """The profile as a section of a prompt; empty if the person has not written anything yet."""
    return "\n".join(f"{label}: {settings['profile'][key]}" for key, label, _ in PROFILE if settings["profile"].get(key))


def in_short(settings: dict) -> str:
    """One sentence for the briefs that code writes."""
    text = "; ".join(f"{label[0].lower()}{label[1:]}: {settings['profile'][key].strip().rstrip('.')}" for key, label, _ in
                     (("languages", "Languages for dealing with customers", ""), ("skills", "Skills and means", ""), ("avoid", "Not wanted", ""))
                     if settings["profile"].get(key))
    return f"The person who would offer it ({text})." if text else ""


def opinions(conn) -> str:
    """What the person said about earlier ideas, as a section of a prompt."""
    lines = []
    for r in conn.execute("SELECT data, vote, vote_note FROM findings WHERE vote IS NOT NULL ORDER BY voted_at DESC LIMIT ?", (OPINIONS,)):
        why = f": “{r['vote_note']}”" if r["vote_note"] else ""
        lines.append(f"- {'interesting' if r['vote'] == 1 else 'not for me'}: {json.loads(r['data']).get('title')}{why}")
    return "## What the person said about earlier ideas\n" + "\n".join(lines) if lines else ""


# --- how well an idea suits the person -------------------------------------------------------------------

def version(conn, settings: dict) -> str:
    """Changes when every idea has to be rated again: with the profile, with the focus, and now and then with new votes."""
    reasons = conn.execute("SELECT COUNT(*) FROM findings WHERE vote IS NOT NULL AND COALESCE(vote_note, '') != ''").fetchone()[0]
    return hashlib.sha256(json.dumps([settings["profile"], settings["focus"], reasons // REASONS]).encode()).hexdigest()[:12]


def entry(row, region: str | None = None) -> dict:
    d, notes = json.loads(row["data"]), json.loads(row["dossier"] or "{}")
    return {"id": row["id"], **{k: d.get(k) for k in ("title", "customer", "pain", "service_idea")},
            "market": region or row["region"], **{k: notes[k] for k in ("payment", "competitors") if notes.get(k)}}


def rate(conn, settings: dict, entries: list[dict]) -> dict[int, tuple[float, str]]:
    """One Opus call: idea -> (fit, reason). Empty if there is no profile."""
    person = about(settings)
    if not person or not entries:
        return {}
    prompt = "\n\n".join(filter(None, [
        f"## The person\n{person}", opinions(conn), f"## Focus of the search\n{settings['focus']}",
        f"## Ideas ({len(entries)})\n" + json.dumps(entries, ensure_ascii=False, indent=1)]))
    reply = evolver.call_json(conn, "fit", FIT_SYSTEM, prompt, "results")
    return {r["id"]: (evolver.clean_score(r["fit"]), str(r.get("reason") or "")[:300])
            for r in reply["results"] if isinstance(r, dict) and isinstance(r.get("id"), int) and r.get("fit") is not None}


def store(conn, settings: dict, idea: int, fit: float, reason: str) -> None:
    conn.execute("UPDATE findings SET fit=?, fit_reason=?, fit_key=? WHERE id=?", (fit, reason, version(conn, settings), idea))


def unrated(conn, settings: dict) -> int:
    """Ideas in the pool without a rating for the present profile."""
    if not about(settings):
        return 0
    return conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite' AND COALESCE(fit_key, '') != ?",
                        (version(conn, settings),)).fetchone()[0]


def rate_next(conn) -> bool:
    """Rate the next batch of ideas that have no rating for the present profile. False if there are none."""
    settings = evolver.get_settings(conn)
    if not about(settings):
        return False
    key = version(conn, settings)
    rows = conn.execute("SELECT * FROM findings WHERE status='elite' AND COALESCE(fit_key, '') != ? ORDER BY score DESC LIMIT ?",
                        (key, FIT_BATCH)).fetchall()
    if not rows:
        return False
    fits = rate(conn, settings, [entry(r) for r in rows])
    with conn:
        for r in rows:  # an idea missing from the reply keeps the rating it had
            fit, reason = fits.get(r["id"], (r["fit"], r["fit_reason"]))
            conn.execute("UPDATE findings SET fit=?, fit_reason=?, fit_key=? WHERE id=?", (fit, reason, key, r["id"]))
    evolver.log(f"rated how well {len(fits)} ideas suit the person; {unrated(conn, settings)} to go")
    return True


# --- votes ---------------------------------------------------------------------------------------------

def vote(conn, idea: int, value: int, note: str | None = None) -> bool:
    """1: interesting, -1: not for me, 0: no opinion after all. `note` is the reason; None leaves it as it was. An idea that
    was dropped or replaced can be marked as interesting too and comes back. Returns False if this idea can't be voted on."""
    row = conn.execute("SELECT * FROM findings WHERE id=?", (idea,)).fetchone()
    if not row or row["status"] in ("new", "requeue", "merged") or value == -1 and row["status"] not in ("elite", "declined"):
        return False
    status = {1: "elite", -1: "declined", 0: "elite" if row["status"] == "declined" else row["status"]}[value]
    fresh = value == 1 and not marked(row)  # more follow-ups, also if it was at rest
    with conn:
        conn.execute("UPDATE findings SET vote=?, vote_note=?, voted_at=?, status=?, stalled=? WHERE id=?",
                     (value or None, (row["vote_note"] if note is None else note.strip()[:500] or None) if value else None,
                      evolver.now_iso() if value else None, status, 0 if fresh else row["stalled"], idea))
    return True


# --- the test plan -------------------------------------------------------------------------------------

def _texts(value, most: int = 8) -> list[str]:
    return [str(v).strip()[:600] for v in value if str(v).strip()][:most] if isinstance(value, list) else []


def _opens(link: str, known: set[str]) -> bool:
    """Does this link lead somewhere? Pages from the dossier or the search results do; others are opened once."""
    if not link.startswith(("http://", "https://")):
        return False
    if webtools.page_key(link) in known:
        return True
    try:
        webtools.fetch_text(link, timeout=15)
    except urllib.error.HTTPError as e:
        return e.code in (401, 403, 429)  # it exists, but not for programs
    except Exception:  # noqa: BLE001
        return False
    return True


def write_plan(conn, row) -> None:
    """Opus writes a one-page plan for testing this idea on real customers. It can look up prices, places and rules."""
    settings = evolver.get_settings(conn)
    idea = {k: v for k, v in evolver.review_entry(conn, row, []).items() if k != "new_evidence"}
    prompt = "\n\n".join(filter(None, [
        f"## The idea\n{json.dumps(idea, ensure_ascii=False, indent=1)}",
        f"## The person\n{about(settings) or 'They have not written anything about themselves yet; go by the focus.'}",
        row["vote_note"] and f"## What they said about this idea\n{row['vote_note']}",
        f"## Focus of the search\n{settings['focus']}", f"## Today\n{dt.date.today().isoformat()}",
        f"Use at most {PLAN_TOOL_CALLS} tool calls, at most {evolver.SEARCH_BUDGET} of them searches, then give the JSON."]))
    own_search, seen_path = bool(evolver.search_problem()), evolver.seen_file(None)
    seen_path.unlink(missing_ok=True)
    try:
        text = evolver.run_claude(conn, "testplan", evolver.STEER_MODEL,
                                  TESTPLAN_SYSTEM.replace("{{search}}", evolver.SEARCH_HELP["claude" if own_search else "service"]),
                                  prompt, web_tools=True, own_search=own_search, hn=False, max_turns=PLAN_TOOL_CALLS + 6)
        reply = extract_json(text)
        known = set(webtools.seen_text(seen_path)) | {webtools.page_key(r["url"]) for r in evolver.dossier_rows(conn, row["id"])}
        plan = {k: str(reply.get(k) or "").strip()[:2500] for k in
                ("offer", "price", "message", "message_local", "language", "first_version", "go", "stop", "costs")}
        if not plan["offer"] or not plan["message"]:
            raise ValueError("it has no offer or no message")
        plan["steps"], plan["risks"] = _texts(reply.get("steps")), _texts(reply.get("risks"))
        plan["first_customers"] = []
        for place in (reply.get("first_customers") or [])[:6]:
            if isinstance(place, dict) and place.get("where"):
                link = str(place.get("url") or "").strip()
                plan["first_customers"].append({"where": str(place["where"])[:200], "how": str(place.get("how") or "")[:600],
                                                "url": link if link and _opens(link, known) else ""})
    except (evolver.UsageLimit, evolver.ClaudeAuthError):
        raise
    except (evolver.ClaudeError, ValueError, TypeError, AttributeError) as e:
        evolver.log(f"the test plan for idea {row['id']} could not be written: {e}")
        plan = {"error": str(e)[:300]}
    finally:
        seen_path.unlink(missing_ok=True)
    with conn:
        conn.execute("UPDATE findings SET plan=?, plan_at=? WHERE id=?", (json.dumps(plan, ensure_ascii=False), evolver.now_iso(), row["id"]))
    if "error" not in plan:
        evolver.log(f"wrote a test plan for idea {row['id']}")


def next_plan(conn) -> tuple:
    """The idea whose test plan is next, and the seconds until it may be written. (None, None) if no plan is due. An idea on
    hold (evidence.on_hold) waits, and doesn't keep the others waiting."""
    row = conn.execute("SELECT * FROM findings WHERE status='elite' AND vote=1 AND plan IS NULL AND hold IS NULL ORDER BY voted_at LIMIT 1").fetchone()
    if not row:
        return None, None
    age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row["voted_at"])).total_seconds()
    return row, max(0.0, PLAN_GRACE - age)


def plan_next(conn) -> bool:
    """Write the test plan that is due. False if there is none."""
    row, wait = next_plan(conn)
    if not row or wait:
        return False
    WRITING.add(row["id"])
    try:
        write_plan(conn, row)
    finally:
        WRITING.discard(row["id"])
    return True


def desk() -> None:
    """Write the plans and ratings that are due, whenever someone sets ASK."""
    conn = evolver.db()
    ASK.set()  # a restart may have cut something off
    patience = None
    while True:
        ASK.wait(patience)
        ASK.clear()
        patience = None
        try:
            if evolver.claude_auth.load_token(evolver.DATA):
                while plan_next(conn) or rate_next(conn):
                    pass
                patience = next_plan(conn)[1]
        except evolver.UsageLimit as e:
            patience = max(60.0, (e.resume_at - dt.datetime.now().astimezone()).total_seconds())
            evolver.log(f"plans and ratings wait for the usage limit: {e}")
        except Exception:  # noqa: BLE001 - keep the desk open; what is due is found again
            patience = 1800.0
            evolver.log("the desk failed, trying again in half an hour:\n" + traceback.format_exc())
