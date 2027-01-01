"""Offers, tests of an offer on real customers, and what happened in them, as the person wrote it down.

An offer has versions. A test ("experiment" in the code) tries one version on people and runs draft → active → review →
closed. From the start of a test its version is frozen, and the test keeps a copy of what was expected at that moment.

Everything that happens is an entry: contacts, orders, payments, delivery, hours, costs. Entries are never changed or
deleted. A correction is a new entry that replaces an earlier one, and withdrawing is a correction to nothing; only the
last version counts. All totals are worked out from the entries each time, so nothing can get out of step with them.

Only the person adds entries. Nothing here needs Claude or the web, so it also works while the search is paused.

Functions that write take `request`, the id of the form that was sent. A form that is sent twice gives the same answer both
times and is written down once. What the rules don't allow raises `Refused`, with a message for the person; then nothing
is written.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
from collections import Counter
from typing import NamedTuple

import economics
import evolver
import personal

# --- the closed lists --------------------------------------------------------------------------------------

ROLES = {"buyer": "Buyer", "partner": "Partner who buys for their own customer", "introducer": "Can introduce buyers"}
PAYING = ("buyer", "partner")  # the roles that can place an order; introducers are counted apart
COSTS = {"selling": "Selling", "setup": "Setting up", "delivery": "Delivery", "support": "Support", "overhead": "Share of general costs"}
TIMES = {"research": "Research", "setup": "Setting up", "selling": "Selling", "delivery": "Delivery", "administration": "Administration",
         "travel": "Travel", "support": "Support"}
REASONS = {"inaccessible_buyer": "Could not reach who decides", "low_urgency": "Not urgent enough", "free_substitute": "Something free does the job",
           "no_budget": "No budget", "low_trust": "Not enough trust", "delivery_effort": "Takes too much effort to deliver",
           "bad_timing": "Bad timing", "other": "Something else"}
DECISIONS = {"repeat": "Repeat it", "change_offer": "Change the offer", "change_channel": "Change the channel", "stop": "Stop"}
TOPICS = {"incident": "a recent time it went wrong", "consequence": "what that cost or held up", "approver": "who can approve paying for it"}
CHANGES = {"started": "Started", "review": "Review began", "continued": "Continued", "closed": "Closed", "reopened": "Opened again",
           "review_day": "Review moved"}


class Kind(NamedTuple):
    label: str
    about: str = ""            # what the entry has to belong to: "prospect", "order", or nothing in particular
    amount: bool = False
    minutes: bool = False
    categories: dict = {}      # the entry needs one of these
    reasons: dict = {}         # and one of these
    late: bool = False         # can still be added after the test is closed


KINDS = {
    "approach": Kind("Contacted", "prospect"),
    "conversation": Kind("Talked", "prospect"),
    "qualified": Kind("Qualified conversation", "prospect"),  # a talk in which all three TOPICS came up
    "introduction": Kind("Introduced a buyer", "prospect"),
    "quote": Kind("Quoted a price", "prospect", amount=True),
    "rejection": Kind("Said no", "prospect", reasons=REASONS),
    "order": Kind("Order agreed", "order", amount=True),      # made by add_order
    "deposit": Kind("Deposit received", "order", amount=True, late=True),
    "balance": Kind("Balance received", "order", amount=True, late=True),
    "full_payment": Kind("Full payment received", "order", amount=True, late=True),
    "refund": Kind("Refunded", "order", amount=True, late=True),
    "delivered": Kind("Delivered", "order", late=True),
    "cancelled": Kind("Called off", "order", late=True),      # nothing more will be delivered or paid
    "time": Kind("Time spent", minutes=True, categories=TIMES, late=True),
    "cost": Kind("Cost", amount=True, categories=COSTS, late=True),
    "confirmed": Kind("All hours and costs are in", late=True),
    "change": Kind("Change to the test", categories=CHANGES),  # written by the functions below, not by hand
    "withdrawn": Kind("Withdrawn"),                            # replaces an entry by nothing
}
CONTACT = ("approach", "conversation", "qualified", "introduction", "quote", "rejection")
RECEIVED = ("deposit", "balance", "full_payment")
# An entry can be corrected into another kind of the same family. The others keep their kind.
FAMILIES = (("conversation", "qualified"), RECEIVED)

TERMS = ("buyer", "trigger_event", "deliverable", "exclusions", "channel", "fee_cents", "turnaround")  # what an offer promises
NEEDED = {"buyer": "who it is for", "deliverable": "what they get", "channel": "how you reach them", "fee_cents": "the price"}
LENGTHS = {"title": 200, "buyer": 1000, "trigger_event": 1000, "deliverable": 3000, "exclusions": 3000, "channel": 300, "turnaround": 300,
           "question": 1000, "next_action": 500, "go": 1500, "stop": 1500, "note": 1000, "decision_reason": 1500, "source": 1000}
SOURCES = 30                # sources per version
CASES = ("conservative", "base", "optimistic")
MOST_CENTS = 100_000_000    # a million euros; more is a typing error
MOST_MINUTES = 200 * 60     # in one entry
DAYS_BEFORE = 90            # an entry can be this much older than the start of its test


class Refused(ValueError):
    """The rules don't allow this, or something is missing. Nothing was written. The message is for the person; `asks` names
    the box they can tick to do it all the same."""

    def __init__(self, message: str, asks: str = ""):
        super().__init__(message)
        self.asks = asks


# --- reading what the person typed ---------------------------------------------------------------------------

def read_money(text: str, what: str = "the amount") -> int | None:
    """"650", "650.50" and "650,50" in cents; None if nothing was filled in. "1.250" can be read in two ways, so a separator
    for thousands is refused."""
    text = (text or "").strip().strip("€").strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]{1,3}([.,' ][0-9]{3})+([.,][0-9]*)?", text):
        raise Refused(f"“{text}” can be read in two ways. Write {what} without a separator for thousands, like 1250 or 1250,50.")
    m = re.fullmatch(r"([0-9]{1,9})(?:[.,]([0-9]{1,2}))?", text)
    if not m:
        raise Refused(f"“{text[:30]}” is not an amount. Write {what} like 650, 650.50 or 650,50, in euros.")
    return int(m[1]) * 100 + int((m[2] or "0").ljust(2, "0"))


def read_count(text: str, what: str, most: int = 100_000) -> int | None:
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) > most:
        raise Refused(f"“{text[:30]}” is not a number that fits for {what}. Use a whole number up to {most}.")
    return int(text)


def read_hours(text: str, what: str) -> int | None:
    """"1.5", "1,5" or "1:30" hours in minutes."""
    text = (text or "").strip()
    if not text:
        return None
    if m := re.fullmatch(r"([0-9]{1,4}):([0-5][0-9])", text):
        return int(m[1]) * 60 + int(m[2])
    if m := re.fullmatch(r"([0-9]{1,4})(?:[.,]([0-9]{1,2}))?", text):
        return economics.rounded(economics.Fraction(f"{m[1]}.{m[2] or 0}") * 60)
    raise Refused(f"“{text[:30]}” is not a number of hours. Write {what} like 2, 1.5, 1,5 or 1:30.")


def read_day(text: str, what: str) -> str | None:
    """A calendar date, as the date field of a browser sends it."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            raise ValueError
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        raise Refused(f"“{text[:30]}” is not a date. Write {what} as year-month-day, like 2027-03-31.") from None


def today() -> str:
    return dt.date.today().isoformat()


def _past(day: str | None, what: str) -> str:
    """The day something happened: today if nothing was filled in. The person may be a time zone ahead of this server."""
    if day and day > (dt.date.today() + dt.timedelta(days=1)).isoformat():
        raise Refused(f"{what} is in the future ({day}). Add it once it has happened.")
    return day or today()


def _text(value, field: str) -> str | None:
    text = str(value or "").replace("\r\n", "\n").strip()
    if len(text) > LENGTHS[field]:
        raise Refused(f"A text is too long: {len(text)} characters, and at most {LENGTHS[field]} fit there. It starts with “{text[:40]}…”.")
    return text or None


def _amount(value: int | None, what: str, least: int = 0) -> int | None:
    if value is not None and not (isinstance(value, int) and least <= value <= MOST_CENTS):
        raise Refused(f"{what} should be {'more than zero' if least else 'zero or more'}, and at most a million euros.")
    return value


# --- writing ---------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def transaction(conn):
    """Look and write as one step: everything inside is saved together or not at all, and nobody else writes in between.
    Inside another transaction it is simply part of that one."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _insert(conn, table: str, **values) -> int:
    return conn.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values())).lastrowid


def _made_by(conn, table: str, request: str) -> int | None:
    """The row this form made when it was sent before. A request id can end in a dot and a checksum of what was in the form:
    then the same form with something else in it is refused, instead of being taken for the first one."""
    if not re.fullmatch(r"[\w-]{16,80}(\.[0-9a-f]{16})?", request or ""):
        raise Refused("This form is no longer valid. Open the page again and send it once more.")
    row = conn.execute(f"SELECT id FROM {table} WHERE request_id=?", (request,)).fetchone()
    form, dot, _ = request.partition(".")
    if not row and dot and conn.execute(f"SELECT 1 FROM {table} WHERE request_id>? AND request_id<?", (form + ".", form + "/")).fetchone():
        raise Refused("You sent this form before, with something else in it, and that was saved. Send it once more if you want to add this as well.")
    return row["id"] if row else None


def _row(conn, table: str, key: int, what: str):
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
    if not row:
        raise Refused(f"There is no {what} with number {key}.")
    return row


# --- offers ------------------------------------------------------------------------------------------------------

def clean_scenarios(scenarios: dict | None) -> dict:
    """Only the known cases and keys, with whole numbers in them. See economics.py for what the keys mean."""
    out = {}
    for case in CASES:
        given = (scenarios or {}).get(case)
        if not isinstance(given, dict):
            continue
        known = {}
        for key in ("approached", "sales", "fee_cents", "days_to_payment"):
            if given.get(key) is not None:
                known[key] = given[key]
        for key, categories in (("minutes", TIMES), ("costs", COSTS)):
            if given.get(key) is not None:
                known[key] = {c: given[key][c] for c in categories if c in given[key]}  # None: this one is unknown
        numbers = [v for k, v in known.items() if not isinstance(v, dict)] + [n for v in known.values() if isinstance(v, dict) for n in v.values() if n is not None]
        if any(type(n) is not int or n < 0 or n > MOST_CENTS for n in numbers):
            raise Refused("The estimate has a number in it that can't be right.")
        if known:
            out[case] = known
    return out


def save_offer(conn, request: str, fields: dict, offer: int | None = None, by: str = "user") -> int:
    """Save an offer and return the id of the version that now holds it. `fields`: title, finding_id (for a new offer), TERMS,
    scenarios (dict) and sources (list of texts).

    A new offer gets version 1. An existing one changes in place while no test uses its latest version, and otherwise gets
    a new version. What a model wrote becomes a version of the person's own once they change it, and a model can't write in
    an offer the person has worked on."""
    with transaction(conn):
        if (made := _made_by(conn, "offer_versions", request)) is not None:
            return made
        title = _text(fields.get("title"), "title")
        if not title:
            raise Refused("Give the offer a name.")
        values = {k: _text(fields.get(k), k) for k in TERMS if k != "fee_cents"}
        values["fee_cents"] = _amount(fields.get("fee_cents"), "The price", least=1)
        values["scenarios"] = json.dumps(clean_scenarios(fields.get("scenarios")), ensure_ascii=False)
        sources = [t for s in fields.get("sources") or [] if (t := _text(s, "source"))]
        if len(sources) > SOURCES:
            raise Refused(f"That is {len(sources)} sources, and at most {SOURCES} fit.")
        values["sources"] = json.dumps(sources, ensure_ascii=False)
        now = evolver.now_iso()
        stamps = {"written_by": by, "created_at": now, "changed_at": now, "request_id": request}
        if offer is None:
            finding = fields.get("finding_id")
            if finding is not None:
                _row(conn, "findings", finding, "idea")
            offer = _insert(conn, "offers", finding_id=finding, title=title, created_at=now, request_id=request)
            return _insert(conn, "offer_versions", offer_id=offer, revision=1, **values, **stamps)
        _row(conn, "offers", offer, "offer")
        last = versions(conn, offer)[-1]
        if by == "model" and any(v["written_by"] == "user" for v in versions(conn, offer)):
            raise Refused("The person has worked on this offer, so a model can't change it.")
        conn.execute("UPDATE offers SET title=? WHERE id=?", (title, offer))
        if all(last[k] == v for k, v in values.items()):
            return last["id"]
        if last["frozen_at"] or last["written_by"] != by:
            return _insert(conn, "offer_versions", offer_id=offer, revision=last["revision"] + 1, **values, **stamps)
        conn.execute(f"UPDATE offer_versions SET {', '.join(f'{k}=?' for k in values)}, changed_at=? WHERE id=?", (*values.values(), now, last["id"]))
        return last["id"]


def offer(conn, key: int):
    return conn.execute("SELECT * FROM offers WHERE id=?", (key,)).fetchone()


def versions(conn, offer_id: int) -> list:
    """All versions of an offer, the first one first."""
    return conn.execute("SELECT * FROM offer_versions WHERE offer_id=? ORDER BY revision", (offer_id,)).fetchall()


def version(conn, key: int):
    return conn.execute("SELECT * FROM offer_versions WHERE id=?", (key,)).fetchone()


def missing(row) -> list[str]:
    """What a version still needs before it can be tested, in words."""
    return [what for key, what in NEEDED.items() if row[key] is None]


def archive_offer(conn, key: int, archived: bool = True) -> None:
    """Put an offer away, or take it back. Its tests and results stay."""
    with transaction(conn):
        _row(conn, "offers", key, "offer")
        if archived and conn.execute("SELECT 1 FROM experiments e JOIN offer_versions v ON v.id=e.version_id WHERE v.offer_id=?"
                                     " AND e.status IN ('active', 'review')", (key,)).fetchone():
            raise Refused("A test of this offer is still going on. Close that first.")
        conn.execute("UPDATE offers SET archived_at=? WHERE id=?", (evolver.now_iso() if archived else None, key))


# --- tests --------------------------------------------------------------------------------------------------------

def ranking_context(conn, finding: int | None) -> dict | None:
    """The idea behind an offer as it is now, with its place in the list of ideas (the order of the dashboard)."""
    row = finding and conn.execute("SELECT * FROM findings WHERE id=?", (finding,)).fetchone()
    if not row:
        return None
    pool = sorted(conn.execute("SELECT * FROM findings WHERE status='elite'").fetchall(),
                  key=lambda r: (personal.marked(r), personal.suits(r), personal.rank(r)), reverse=True)
    return {"finding": row["id"], "title": json.loads(row["data"] or "{}").get("title"), "status": row["status"], "score": row["score"],
            "fit": row["fit"], "vote": row["vote"], "place": next((n for n, r in enumerate(pool, 1) if r["id"] == row["id"]), None),
            "ideas": len(pool), "generation": conn.execute("SELECT MAX(id) FROM generations").fetchone()[0], "at": evolver.now_iso()}


def save_experiment(conn, request: str, version_id: int, plan: dict, start: bool = False, second: bool = False,
                    experiment: int | None = None) -> int:
    """Plan a test of this version, or change a plan (`experiment`), and start it if `start`. Returns its id.

    `plan`: question, next_action, go, stop (when to go on, when to stop), started_on, review_on, limit_minutes, limit_cents,
    target_cents. Starting freezes the version and copies the estimate and the idea's place in the list, all in one step.
    Only one test runs at a time, unless the person ticked the box for a second one."""
    with transaction(conn):
        if (made := _made_by(conn, "experiments", request)) is not None:
            if not start:
                return made
            experiment = made  # the same plan, and now it starts
        row = _row(conn, "experiments", experiment, "test") if experiment is not None else None
        if row and row["status"] != "draft":
            if start:  # the same form again: the test runs already
                return row["id"]
            raise Refused("This test has started, so its plan can't change any more.")
        terms = _row(conn, "offer_versions", row["version_id"] if row else version_id, "version of an offer")
        if plan.get("limit_minutes") is not None and not (isinstance(plan["limit_minutes"], int) and 0 < plan["limit_minutes"] <= MOST_CENTS):
            raise Refused("The most hours you want to spend should be more than zero.")
        values = {"question": _text(plan.get("question"), "question"), "next_action": _text(plan.get("next_action"), "next_action"),
                  "rules": json.dumps({k: _text(plan.get(k), k) or "" for k in ("go", "stop")}, ensure_ascii=False),
                  "started_on": read_day(plan.get("started_on"), "the start"), "review_on": read_day(plan.get("review_on"), "the review"),
                  "limit_minutes": plan.get("limit_minutes"),
                  "limit_cents": _amount(plan.get("limit_cents"), "The most you want to spend"),
                  "target_cents": _amount(plan.get("target_cents"), "Your hourly target")}
        if row:
            conn.execute(f"UPDATE experiments SET {', '.join(f'{k}=?' for k in values)} WHERE id=?", (*values.values(), row["id"]))
            key = row["id"]
        else:
            key = _insert(conn, "experiments", version_id=terms["id"], created_at=evolver.now_iso(), request_id=request, **values)
        if start:
            _start(conn, request, key, terms, values, second)
        return key


def take_version(conn, key: int, version_id: int) -> None:
    """Plan a test that hasn't started on another version of its offer. A plan never moves to a newer version by itself:
    testing an older one again can be on purpose."""
    with transaction(conn):
        row, wanted = _row(conn, "experiments", key, "test"), _row(conn, "offer_versions", version_id, "version of an offer")
        if row["version_id"] == version_id:
            return
        if row["status"] != "draft":
            raise Refused("This test has started, so it keeps the version it began with.")
        if version(conn, row["version_id"])["offer_id"] != wanted["offer_id"]:
            raise Refused("That version belongs to another offer.")
        conn.execute("UPDATE experiments SET version_id=? WHERE id=?", (version_id, key))


def _start(conn, request: str, key: int, terms, values: dict, second: bool) -> None:
    lacking = missing(terms)
    if lacking:
        raise Refused(f"The offer doesn't say {' or '.join(lacking)} yet. Fill that in first.")
    needed = {"next_action": "what you do first", "review_on": "when you look back", "limit_minutes": "the most hours you want to spend",
              "limit_cents": "the most money you want to spend (0 is fine)", "target_cents": "what an hour should earn"}
    lacking = [what for k, what in needed.items() if values[k] is None]
    if lacking:
        raise Refused(f"Before you start, fill in {', '.join(lacking)}.")
    started = _past(values["started_on"], "The start")
    if values["review_on"] <= started:
        raise Refused("The review should be after the start.")
    _only_one(conn, second)
    source = offer(conn, terms["offer_id"])
    conn.execute("UPDATE experiments SET status='active', started_on=?, forecast=?, context=?, archived_at=NULL WHERE id=?",
                 (started, terms["scenarios"] or "{}", json.dumps(ranking_context(conn, source["finding_id"]), ensure_ascii=False), key))
    conn.execute("UPDATE offer_versions SET frozen_at=COALESCE(frozen_at, ?) WHERE id=?", (evolver.now_iso(), terms["id"]))
    conn.execute("UPDATE offers SET archived_at=NULL WHERE id=?", (source["id"],))
    _change(conn, key, "started", f"Review on {values['review_on']}.", day=started)


def _only_one(conn, second: bool) -> None:
    running = conn.execute("SELECT o.title FROM experiments e JOIN offer_versions v ON v.id=e.version_id JOIN offers o ON o.id=v.offer_id"
                           " WHERE e.status='active' LIMIT 1").fetchone()
    if running and not second:
        raise Refused(f"You are already testing “{running['title']}”. Two tests share your hours, so neither gets a fair chance. "
                      "Tick the box below to run them side by side all the same.", asks="second")


def _change(conn, experiment: int, what: str, note: str = "", day: str | None = None) -> None:
    """Note a change to the test itself between the other entries."""
    nth = conn.execute("SELECT COUNT(*) FROM experiment_events WHERE experiment_id=? AND kind='change'", (experiment,)).fetchone()[0]
    _insert(conn, "experiment_events", experiment_id=experiment, kind="change", category=what, note=note or None, happened_on=day or today(),
            entered_at=evolver.now_iso(), request_id=f"change-{experiment}-{nth}-of-test")


def set_next(conn, key: int, next_action: str, review_on: str | None) -> None:
    """What the person does next, and when they look back."""
    with transaction(conn):
        row = _row(conn, "experiments", key, "test")
        if row["status"] not in ("active", "review"):
            raise Refused("This test is not going on, so it has no next step.")
        text, review_on = _text(next_action, "next_action"), read_day(review_on, "the review")
        if not text or not review_on:
            raise Refused("Fill in both the next step and the day of the review.")
        if review_on != row["review_on"]:
            if review_on <= row["started_on"]:
                raise Refused("The review should be after the start.")
            _change(conn, key, "review_day", f"From {row['review_on']} to {review_on}.")
        conn.execute("UPDATE experiments SET next_action=?, review_on=? WHERE id=?", (text, review_on, key))


def begin_review(conn, key: int) -> None:
    with transaction(conn):
        if _row(conn, "experiments", key, "test")["status"] == "active":
            conn.execute("UPDATE experiments SET status='review' WHERE id=?", (key,))
            _change(conn, key, "review")


def go_on(conn, key: int, review_on: str | None, second: bool = False) -> None:
    """From the review back to testing, with a new day to look back."""
    with transaction(conn):
        row = _row(conn, "experiments", key, "test")
        if row["status"] == "active":
            return
        if row["status"] != "review":
            raise Refused("Only a test in review can go on.")
        review_on = read_day(review_on, "the review")
        if not review_on or review_on <= today():
            raise Refused("Choose a new day for the review, after today.")
        _only_one(conn, second)
        conn.execute("UPDATE experiments SET status='active', review_on=? WHERE id=?", (review_on, key))
        _change(conn, key, "continued", f"Review on {review_on}.")


def close(conn, key: int, decision: str, reason: str, obstacle: str | None = None) -> None:
    """End a test, with what the person decided and why. Payments, refunds, hours and costs can still be added."""
    with transaction(conn):
        row = _row(conn, "experiments", key, "test")
        if row["status"] == "closed":
            return
        if row["status"] != "review":
            raise Refused("Start the review first.")
        if decision not in DECISIONS:
            raise Refused("Choose what you will do: repeat, change something or stop.")
        why = _text(reason, "decision_reason")
        if not why:
            raise Refused("Write down why. It is what you will want to know next time.")
        if obstacle and obstacle not in REASONS:
            raise Refused("Choose an obstacle from the list.")
        conn.execute("UPDATE experiments SET status='closed', decision=?, decision_reason=?, obstacle=?, closed_on=? WHERE id=?",
                     (decision, why, obstacle or None, today(), key))
        _change(conn, key, "closed", f"{DECISIONS[decision]}: {why}"[:LENGTHS["note"]])


def reopen(conn, key: int) -> None:
    """Back to the review, for instance when it was closed by mistake. The old decision stays in the entries."""
    with transaction(conn):
        row = _row(conn, "experiments", key, "test")
        if row["status"] == "closed":
            conn.execute("UPDATE experiments SET status='review', decision=NULL, decision_reason=NULL, obstacle=NULL, closed_on=NULL WHERE id=?", (key,))
            _change(conn, key, "reopened")


def archive_draft(conn, key: int) -> None:
    """Put away the plan of a test that never started."""
    with transaction(conn):
        if _row(conn, "experiments", key, "test")["status"] != "draft":
            raise Refused("This test has started, so it stays in the list.")
        conn.execute("UPDATE experiments SET archived_at=? WHERE id=?", (evolver.now_iso(), key))


# --- people --------------------------------------------------------------------------------------------------------

def clean_key(text: str) -> str:
    key = re.sub(r"[\s_]+", "-", (text or "").strip().lower())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,39}", key):
        raise Refused("Give them a short label such as controller-1: letters, digits and hyphens. Leave out their name.")
    return key


def known_keys(conn) -> list[str]:
    """The labels used so far, in every test."""
    return [r[0] for r in conn.execute("SELECT DISTINCT buyer_key FROM prospects ORDER BY buyer_key")]


def _channel(conn, experiment: int, text: str | None) -> str | None:
    """The same channel in the same spelling, so that it can be counted."""
    text = _text(" ".join(str(text or "").split()), "channel")
    used = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM prospects WHERE channel IS NOT NULL ORDER BY id DESC")]
    used.insert(0, conn.execute("SELECT v.channel FROM experiments e JOIN offer_versions v ON v.id=e.version_id WHERE e.id=?", (experiment,)).fetchone()[0])
    return next((u for u in used if text and u and u.casefold() == text.casefold()), text)


def add_prospect(conn, request: str, experiment: int, key: str, role: str, channel: str = "", note: str = "", known: bool = False,
                 contacted_on: str | None = None) -> int:
    """Someone to approach, or someone the person has approached (`contacted_on`): only then do they count as an attempt.
    `known`: the person picked a label they used before, so this is the same buyer as in the other test."""
    with transaction(conn):
        if (made := _made_by(conn, "prospects", request)) is not None:
            return made
        _open_test(conn, experiment)
        key = clean_key(key)
        if role not in ROLES:
            raise Refused("Choose what this person is: a buyer, a partner, or someone who can introduce buyers.")
        if conn.execute("SELECT 1 FROM prospects WHERE experiment_id=? AND buyer_key=?", (experiment, key)).fetchone():
            raise Refused(f"{key} is already in this test.")
        if not known and key in known_keys(conn):
            raise Refused(f"You used the label {key} in another test. Choose it from the list if this is the same buyer, or take a new label.")
        made = _insert(conn, "prospects", experiment_id=experiment, buyer_key=key, role=role, channel=_channel(conn, experiment, channel),
                       note=_text(note, "note"), created_at=evolver.now_iso(), request_id=request)
        if contacted_on:
            add_entry(conn, request, experiment, "approach", happened_on=contacted_on, prospect=made)
        return made


def edit_prospect(conn, key: int, label: str, role: str, channel: str = "", note: str = "", same: bool = False) -> None:
    """Change how someone is listed. `same`: a label that exists already means that this is that buyer."""
    with transaction(conn):
        row = _row(conn, "prospects", key, "contact")
        label = clean_key(label)
        if role not in ROLES:
            raise Refused("Choose what this person is: a buyer, a partner, or someone who can introduce buyers.")
        if label != row["buyer_key"]:
            if conn.execute("SELECT 1 FROM prospects WHERE experiment_id=? AND buyer_key=?", (row["experiment_id"], label)).fetchone():
                raise Refused(f"{label} is already in this test.")
            if label in known_keys(conn) and not same:
                raise Refused(f"You used the label {label} in another test. Tick the box if this is the same buyer, or take a new label.", asks="same")
        if role not in PAYING and conn.execute("SELECT 1 FROM orders WHERE prospect_id=?", (key,)).fetchone():
            raise Refused("They placed an order, so they are a buyer or a partner.")
        conn.execute("UPDATE prospects SET buyer_key=?, role=?, channel=?, note=? WHERE id=?",
                     (label, role, _channel(conn, row["experiment_id"], channel), _text(note, "note"), key))
        conn.execute("UPDATE orders SET buyer_key=? WHERE prospect_id=?", (label, key))


# --- entries --------------------------------------------------------------------------------------------------------

# The last version of an entry, for queries on `experiment_events e`.
LIVE = "NOT EXISTS (SELECT 1 FROM experiment_events later WHERE later.replaces=e.id) AND e.kind != 'withdrawn'"


def _open_test(conn, key: int, kind: str | None = None):
    row = _row(conn, "experiments", key, "test")
    if row["status"] == "draft":
        raise Refused("This test hasn't started yet.")
    if row["status"] == "closed" and not (kind and KINDS[kind].late):
        raise Refused("This test is closed. Open it again to add this. Payments, refunds, delivery, hours and costs can be added as it is.")
    return row


def _clean_entry(conn, test, kind: str, given: dict) -> dict:
    """The columns of an entry of this kind, checked. What this kind doesn't use is left out."""
    rule, out = KINDS[kind], dict.fromkeys(("prospect_id", "order_id", "amount_cents", "minutes", "category", "reason"))
    out["kind"], out["note"] = kind, _text(given.get("note"), "note")
    out["happened_on"] = _past(read_day(given.get("happened_on"), "the day"), "That day")
    earliest = (dt.date.fromisoformat(test["started_on"]) - dt.timedelta(days=DAYS_BEFORE)).isoformat()
    if out["happened_on"] < earliest:
        raise Refused(f"{out['happened_on']} is long before this test began ({test['started_on']}). Is the year right?")
    if given.get("order") is not None:
        row = _row(conn, "orders", given["order"], "order")
        if row["experiment_id"] != test["id"]:
            raise Refused("That order belongs to another test.")
        if kind != "order" and not orders(conn, test["id"], row["id"]):
            raise Refused("That order was withdrawn, so nothing can be added to it.")
        out["order_id"], out["prospect_id"] = row["id"], row["prospect_id"]
    elif given.get("prospect") is not None:
        row = _row(conn, "prospects", given["prospect"], "contact")
        if row["experiment_id"] != test["id"]:
            raise Refused("That contact belongs to another test.")
        out["prospect_id"] = row["id"]
    if rule.about == "order" and out["order_id"] is None:
        raise Refused("Choose the order this belongs to.")
    if rule.about == "prospect" and out["prospect_id"] is None:
        raise Refused("Choose who this is about.")
    if rule.about == "prospect":
        out["order_id"] = None
    if rule.amount:
        if given.get("amount_cents") is None:
            raise Refused("Fill in the amount.")
        out["amount_cents"] = _amount(given["amount_cents"], "The amount", least=1)
    if rule.minutes:
        minutes = given.get("minutes")
        if not isinstance(minutes, int) or not 0 < minutes <= MOST_MINUTES:
            raise Refused(f"Fill in how long it took, at most {MOST_MINUTES // 60} hours at a time.")
        out["minutes"] = minutes
    if rule.categories:
        if given.get("category") not in rule.categories:
            raise Refused("Choose what it was for.")
        out["category"] = given["category"]
    if rule.reasons:
        if given.get("reason") not in rule.reasons:
            raise Refused("Choose the reason that comes closest.")
        out["reason"] = given["reason"]
        if out["reason"] == "other" and not out["note"]:
            raise Refused("Write down what the reason was.")
    if kind in ("conversation", "qualified"):  # a talk is qualified when all three came up; otherwise keep which ones did
        topics = [t for t in TOPICS if t in (given.get("topics") or ())]
        if kind == "qualified" and len(topics) < len(TOPICS):
            raise Refused(f"A qualified conversation covers {', '.join(TOPICS.values())}.")
        out["kind"] = "qualified" if len(topics) == len(TOPICS) else "conversation"
        out["category"] = " ".join(topics) or None if out["kind"] == "conversation" else None
    return out


def _check_order(conn, experiment: int, key: int | None) -> None:
    """After a write: the payments of this order still make sense, so nothing is counted twice."""
    for o in orders(conn, experiment, key) if key else []:
        if o["refunded"] > o["paid"]:
            raise Refused(f"That refunds {money(o['refunded'])}, while {o['buyer_key']} paid {money(o['paid'])}.")
        if o["paid"] - o["refunded"] > o["agreed"]:
            raise Refused(f"That brings the payments of {o['buyer_key']} to {money(o['paid'] - o['refunded'])}, for an order of {money(o['agreed'])}. "
                          "Each payment counts once, without VAT. If you agreed on another amount, correct the order first.")
        for kind, dates in (("delivered", o["delivered"]), ("cancelled", o["cancelled"])):
            if len(dates) > 1:
                raise Refused(f"That order is already marked as {KINDS[kind].label.lower()}, on {dates[0]}. Correct that entry if the day is wrong.")


def add_entry(conn, request: str, experiment: int, kind: str, **given) -> int:
    """Write down what happened. `given`: happened_on (today if left out), prospect, order, amount_cents, minutes, category,
    reason, note, and topics (for a conversation), as far as the kind uses them. Returns the id of the entry."""
    with transaction(conn):
        if (made := _made_by(conn, "experiment_events", request)) is not None:
            return made
        if kind not in KINDS or kind in ("order", "change", "withdrawn"):
            raise Refused("Choose what happened.")
        test = _open_test(conn, experiment, kind)
        if kind == "confirmed" and test["status"] == "active":
            raise Refused("The test is still going on. Start the review first.")
        values = _clean_entry(conn, test, kind, given)
        made = _insert(conn, "experiment_events", experiment_id=experiment, entered_at=evolver.now_iso(), request_id=request, **values)
        _check_order(conn, experiment, values["order_id"])
        return made


def add_order(conn, request: str, experiment: int, prospect: int, amount_cents: int | None, ordered_on: str | None = None, note: str = "") -> int:
    """A buyer said yes. Returns the id of the order."""
    with transaction(conn):
        if (made := _made_by(conn, "orders", request)) is not None:
            return made
        test = _open_test(conn, experiment)
        who = _row(conn, "prospects", prospect, "contact")
        if who["role"] not in PAYING:
            raise Refused(f"{who['buyer_key']} is listed as someone who introduces buyers. Add the buyer they introduced, or change what they are.")
        made = _insert(conn, "orders", experiment_id=experiment, prospect_id=prospect, buyer_key=who["buyer_key"], created_at=evolver.now_iso(),
                       request_id=request)
        values = _clean_entry(conn, test, "order", {"order": made, "amount_cents": amount_cents, "happened_on": ordered_on, "note": note})
        _insert(conn, "experiment_events", experiment_id=experiment, entered_at=evolver.now_iso(), request_id=request, **values)
        return made


def entry(conn, key: int):
    return conn.execute("SELECT * FROM experiment_events WHERE id=?", (key,)).fetchone()


def chain(conn, key: int) -> list:
    """All versions of an entry, from what was first written down to what counts now."""
    row = entry(conn, key)
    while row and row["replaces"]:
        row = entry(conn, row["replaces"])
    out = []
    while row:
        out.append(row)
        row = conn.execute("SELECT * FROM experiment_events WHERE replaces=?", (row["id"],)).fetchone()
    return out


def real_kind(versions: list) -> str:
    """What a chain of versions is about, also when the last of them withdrew it."""
    return next(v["kind"] for v in reversed(versions) if v["kind"] != "withdrawn")


def _latest(conn, key: int) -> list:
    """The versions of an entry, if `key` is the one that counts now. A correction of an older one would be a second truth."""
    line = chain(conn, key)
    if not line:
        raise Refused(f"There is no entry with number {key}.")
    if line[-1]["id"] != key:
        raise Refused("This entry was corrected in the meantime. Have a look at its latest version first.")
    if real_kind(line) == "change":
        raise Refused("This is part of the history of the test and can't be changed.")
    return line


def correct(conn, request: str, key: int, **given) -> int:
    """Replace an entry by a better version of it, or bring a withdrawn one back. `given` holds the whole new version, like
    `add_entry`, and `kind` if that was wrong too. Returns the id of the new entry; the old one stays in the history."""
    with transaction(conn):
        if (made := _made_by(conn, "experiment_events", request)) is not None:
            return made
        line = _latest(conn, key)
        before, kind = next(v for v in reversed(line) if v["kind"] != "withdrawn"), real_kind(line)
        wanted = given.pop("kind", None) or kind
        if wanted != kind and not any(kind in family and wanted in family for family in FAMILIES):
            raise Refused(f"“{KINDS[kind].label}” can't become “{KINDS[wanted].label if wanted in KINDS else wanted}”. Withdraw it and add the right entry.")
        if wanted == "confirmed":
            raise Refused("Withdraw this, and confirm again when everything is in.")
        if kind == "order":  # it stays the same order, of the same buyer
            given["order"] = before["order_id"]
        test = _row(conn, "experiments", before["experiment_id"], "test")
        values = _clean_entry(conn, test, wanted, given)
        made = _insert(conn, "experiment_events", experiment_id=test["id"], entered_at=evolver.now_iso(), request_id=request, replaces=key, **values)
        for order in {before["order_id"], values["order_id"]}:
            _check_order(conn, test["id"], order)
        return made


def withdraw(conn, request: str, key: int, note: str = "") -> int:
    """The entry should not have been there. It stays in the history and no longer counts."""
    with transaction(conn):
        if (made := _made_by(conn, "experiment_events", request)) is not None:
            return made
        line = _latest(conn, key)
        row = line[-1]
        if row["kind"] == "withdrawn":
            return row["id"]
        if row["kind"] == "order":
            hanging = [r for r in entries(conn, row["experiment_id"]) if r["order_id"] == row["order_id"] and r["id"] != key]
            if hanging:
                raise Refused("First move or withdraw what belongs to this order: " + "; ".join(in_words(r) for r in hanging) + ".")
        made = _insert(conn, "experiment_events", experiment_id=row["experiment_id"], prospect_id=row["prospect_id"], order_id=row["order_id"],
                       kind="withdrawn", happened_on=today(), entered_at=evolver.now_iso(), note=_text(note, "note"), request_id=request, replaces=key)
        _check_order(conn, row["experiment_id"], row["order_id"])
        return made


# --- what it adds up to ----------------------------------------------------------------------------------------------

def money(cents: int | None) -> str:
    """€ 650, € 650.50, −€ 20; without a separator for thousands, like the amounts that go in."""
    if cents is None:
        return "unknown"
    whole, rest = divmod(abs(cents), 100)
    return f"{'−' if cents < 0 else ''}€{whole}" + (f".{rest:02d}" if rest else "")


def duration(minutes: int | None) -> str:
    if minutes is None:
        return "unknown"
    hours, rest = divmod(abs(minutes), 60)
    return ("−" if minutes < 0 else "") + (" ".join(filter(None, [f"{hours} h" if hours else "", f"{rest} min" if rest else ""])) or "0 h")


def in_words(row) -> str:
    """An entry in a few words: what, how much, when."""
    size = money(row["amount_cents"]) if row["amount_cents"] is not None else duration(row["minutes"]) if row["minutes"] is not None else ""
    return " ".join(filter(None, [KINDS[row["kind"]].label.lower(), size, f"on {row['happened_on']}"]))


def timeline(conn, experiment: int) -> list[list]:
    """Everything that was written down, the latest day first. Each item is a list of versions of one entry, the last of which
    counts (or withdraws it). Within a day the order is that in which they were first written down, also after a correction."""
    lines, by_id = [], {}
    for r in conn.execute("SELECT * FROM experiment_events WHERE experiment_id=? ORDER BY id", (experiment,)):
        line = by_id[r["id"]] = by_id[r["replaces"]] if r["replaces"] else []
        if not line:
            lines.append(line)
        line.append(r)
    return sorted(lines, key=lambda line: (next(v["happened_on"] for v in reversed(line) if v["kind"] != "withdrawn"), line[0]["id"]), reverse=True)


def entries(conn, experiment: int) -> list:
    """The entries that count, the latest day first."""
    return [line[-1] for line in timeline(conn, experiment) if line[-1]["kind"] != "withdrawn"]


def experiment(conn, key: int):
    """A test with the title and the terms of the version it tries (columns of TERMS, `revision`, `offer_id`, `finding_id`)."""
    return next(iter(experiments(conn, "e.id=?", key)), None)


def experiments(conn, where: str = "1", *values) -> list:
    """Tests, the newest first. `where` can use e (experiments), v (offer_versions) and o (offers)."""
    return conn.execute(f"SELECT e.*, o.title, o.finding_id, v.offer_id, v.revision, v.currency, {', '.join(f'v.{t}' for t in TERMS)}"
                        " FROM experiments e JOIN offer_versions v ON v.id=e.version_id JOIN offers o ON o.id=v.offer_id"
                        f" WHERE {where} ORDER BY COALESCE(e.started_on, e.created_at) DESC, e.id DESC", values).fetchall()


def orders(conn, experiment: int | None = None, only: int | None = None) -> list[dict]:
    """The orders of a test, or of all tests, the first one first, each worked out from its entries. Withdrawn ones are left
    out. Amounts in cents:

      id, experiment_id, prospect_id, buyer_key, currency
      entry_id, ordered_on, agreed      the entry that made it, its day and the agreed amount
      paid, refunded, outstanding       all payments, all refunds, and what is still to come
      delivered, cancelled              the days (lists of at most one)
      fulfilment                        "open", "delivered" or "cancelled"
      minutes, costs                    hours and costs the person booked on this order
      previous                          the id of this buyer's order before this one, in any test; None for a first order"""
    found = {}
    for r in conn.execute(f"SELECT o.*, e.id entry_id, e.happened_on ordered_on, e.amount_cents agreed FROM orders o"
                          f" JOIN experiment_events e ON e.order_id=o.id AND e.kind='order' AND {LIVE} ORDER BY e.happened_on, o.id"):
        found[r["id"]] = {k: r[k] for k in ("id", "experiment_id", "prospect_id", "buyer_key", "currency", "entry_id", "ordered_on", "agreed")} | {
            "paid": 0, "refunded": 0, "minutes": 0, "costs": 0, "delivered": [], "cancelled": []}
    for r in conn.execute(f"SELECT e.* FROM experiment_events e WHERE e.order_id IS NOT NULL AND {LIVE} ORDER BY e.happened_on, e.id"):
        o = found.get(r["order_id"])
        if not o:
            continue
        if r["kind"] in RECEIVED:
            o["paid"] += r["amount_cents"]
        elif r["kind"] in ("refund", "cost"):
            o["refunded" if r["kind"] == "refund" else "costs"] += r["amount_cents"]
        elif r["kind"] == "time":
            o["minutes"] += r["minutes"]
        elif r["kind"] in ("delivered", "cancelled"):
            o[r["kind"]].append(r["happened_on"])
    last: dict[str, int] = {}
    for o in found.values():
        # Money that goes back before the order is paid in full is still to be paid. After that, a refund is final.
        o["outstanding"] = 0 if o["cancelled"] or o["paid"] >= o["agreed"] else o["agreed"] - o["paid"] + o["refunded"]
        o["fulfilment"] = "delivered" if o["delivered"] else "cancelled" if o["cancelled"] else "open"
        o["previous"] = last.get(o["buyer_key"])
        if not o["cancelled"]:
            last[o["buyer_key"]] = o["id"]
    return [o for o in found.values() if (experiment is None or o["experiment_id"] == experiment) and (only is None or o["id"] == only)]


STAGES = {"listed": "Not contacted yet", "contacted": "Contacted", "talked": "Talked", "qualified": "Qualified conversation", "quoted": "Price quoted",
          "ordered": "Ordered", "called_off": "Order called off", "said_no": "Said no"}


def prospects(conn, experiment: int) -> list[dict]:
    """Everyone in a test, in the order they were added, with how far it came: the columns of the table, and

      reached     the steps that were written down: a set of contacted, talked, qualified, quoted, ordered
      stage       where it stands (STAGES); a no counts until something comes after it
      last_on     the last day something happened with them
      reason      why they said no
      introduced  how many buyers they introduced
      open_topics what has not come up yet in a talk with them (TOPICS)
      earlier     the other tests they were in"""
    step = {"approach": "contacted", "conversation": "talked", "qualified": "qualified", "introduction": "contacted", "quote": "quoted", "order": "ordered"}
    mine: dict[int, list] = {}
    for r in reversed(entries(conn, experiment)):
        if r["prospect_id"] and (r["kind"] in CONTACT or r["kind"] == "order"):
            mine.setdefault(r["prospect_id"], []).append(r)
    standing = {o["prospect_id"] for o in orders(conn, experiment) if not o["cancelled"]}
    others: dict[str, list[int]] = {}
    for r in conn.execute("SELECT buyer_key, experiment_id FROM prospects WHERE experiment_id != ? ORDER BY experiment_id", (experiment,)):
        others.setdefault(r["buyer_key"], []).append(r["experiment_id"])
    out = []
    for p in conn.execute("SELECT * FROM prospects WHERE experiment_id=? ORDER BY id", (experiment,)):
        happened = mine.get(p["id"], [])
        reached = {step[r["kind"]] for r in happened if r["kind"] in step} | ({"contacted"} if happened else set())
        reached |= {"talked"} if "qualified" in reached else set()
        furthest = next((s for s in ("ordered", "quoted", "qualified", "talked", "contacted") if s in reached), "listed")
        last = happened[-1] if happened else None
        stage = "ordered" if p["id"] in standing else "said_no" if last and last["kind"] == "rejection" else "called_off" if "ordered" in reached else furthest
        topics = {t for r in happened for t in (TOPICS if r["kind"] == "qualified" else (r["category"] or "").split() if r["kind"] == "conversation" else ())}
        out.append({**dict(p), "reached": reached, "stage": stage, "last_on": last["happened_on"] if last else None,
                    "reason": last["reason"] if stage == "said_no" else None, "introduced": sum(r["kind"] == "introduction" for r in happened), "open_topics": [t for t in TOPICS if t not in topics] if "talked" in reached else [],
                    "earlier": others.get(p["buyer_key"], [])})
    return out


def funnel(people: list[dict]) -> dict:
    """How many of these people came how far (from `prospects`), as they were written down. `no`: said no for now; `reasons`:
    why. Give it one group at a time: those who can pay, or those who introduce others."""
    steps = {s: sum(s in p["reached"] for p in people) for s in ("contacted", "talked", "qualified", "quoted")}
    return {"listed": len(people), **steps, "ordered": sum(p["stage"] == "ordered" for p in people), "no": sum(p["stage"] == "said_no" for p in people),
            "reasons": Counter(p["reason"] for p in people if p["reason"])}


def actuals(conn, experiment: int) -> dict:
    """What really happened, as inputs for economics.work_out. A sale is an order that was not called off."""
    test = _row(conn, "experiments", experiment, "test")
    minutes, costs, receipts, first = Counter(), Counter(), 0, None
    for r in entries(conn, experiment):
        if r["kind"] == "time":
            minutes[r["category"]] += r["minutes"]
        elif r["kind"] == "cost":
            costs[r["category"]] += r["amount_cents"]
        elif r["kind"] in RECEIVED:
            receipts += r["amount_cents"]
            first = min(first or r["happened_on"], r["happened_on"])
        elif r["kind"] == "refund":
            receipts -= r["amount_cents"]
    days = (dt.date.fromisoformat(first) - dt.date.fromisoformat(test["started_on"])).days if first else None
    return {"approached": funnel([p for p in prospects(conn, experiment) if p["role"] in PAYING])["contacted"],
            "sales": sum(not o["cancelled"] for o in orders(conn, experiment)), "receipts_cents": receipts, "minutes": dict(minutes), "costs": dict(costs),
            "days_to_payment": None if days is None else max(0, days)}


def confirmed(conn, experiment: int) -> bool:
    """Did the person say that all hours and costs are in, and has nothing come since that brings more of them?"""
    said = max((r["id"] for r in entries(conn, experiment) if r["kind"] == "confirmed"), default=None)
    if said is None:
        return False
    later = conn.execute("SELECT id FROM experiment_events WHERE experiment_id=? AND id > ?", (experiment, said)).fetchall()
    return not any(v["kind"] in ("time", "cost", "order", "delivered") for r in later for v in chain(conn, r["id"]))


def result(conn, experiment: int) -> dict:
    """Where a test stands: `inputs` (see `actuals`), the results of economics.work_out, and

      open        why the result can still change, in sentences; empty once it is final
      provisional whether there is anything in `open`
      profitable  final, something was delivered and paid for, and it earned at least the hourly target"""
    test, inputs = _row(conn, "experiments", experiment, "test"), actuals(conn, experiment)
    out = {"inputs": inputs, **economics.work_out(inputs, test["target_cents"])}
    reasons = ["The test is still going on."] if test["status"] == "active" else []
    kept = False
    for o in orders(conn, experiment):
        if o["fulfilment"] == "open":
            reasons.append(f"The order of {o['buyer_key']} isn't delivered yet.")
        if o["outstanding"]:
            reasons.append(f"{money(o['outstanding'])} of the order of {o['buyer_key']} isn't paid yet.")
        kept |= bool(o["delivered"]) and o["paid"] > o["refunded"]
    if not confirmed(conn, experiment):
        reasons.append("You haven't confirmed that all hours and costs are in.")
    out.update(open=reasons, provisional=bool(reasons), profitable=not reasons and kept and out["surplus"] is not None and out["surplus"] >= 0)
    return out
