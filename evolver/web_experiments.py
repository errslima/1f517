"""Admin pages for offers and tests (experiments.py): the list, an offer with its versions, a test with its people, orders,
result and history, one entry with its corrections, and the cards on the dashboard.

`page` answers a GET and `handle` a POST; web.py has the routes, the session and the checks on where a form came from.
When the rules refuse a form, the person gets the same page back with what they typed still in it: `handle` keeps the form
until the next page of their session.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import secrets
from typing import NamedTuple

import economics
import evolver
import experiments as x
from web import ago, e, flash_html, layout, safe_link, score_badge, short, url

MONEY_HINT = "In euros, without VAT."
STATUS = {"draft": "planned", "active": "going on", "review": "in review", "closed": "closed"}


class Kept(NamedTuple):
    """A form that was refused: where it went, what was in it, and the box that lets it through (if there is one)."""
    action: str
    fields: dict
    asks: str
    error: str


SENT = 'id="sent"'  # marks the form that was refused; the page opens there, with the error in it
_kept: dict[str, Kept] = {}  # session key -> the form the rules refused, shown once more on the next page


def take_kept(session: str) -> Kept | None:
    return _kept.pop(session, None)


# --- parts of forms ------------------------------------------------------------------------------------------

class Filled:
    """What the fields of a form show: what the person typed when it was refused, otherwise what is known."""

    def __init__(self, action: str, kept: Kept | None, known: dict | None = None):
        self.action = action
        self.kept = kept if kept and kept.action == action else None
        self.known = known or {}

    def __getitem__(self, name: str) -> str:
        value = self.kept.fields.get(name, "") if self.kept else self.known.get(name)
        return "" if value is None else str(value)

    def start(self, back: str, css: str = "stack", **hidden) -> str:
        """The opening of the form, with the id that makes sending it twice harmless, and where to go back to."""
        fields = {"request": secrets.token_urlsafe(18), "back": back, **hidden}
        inputs = "".join(f'<input type="hidden" name="{k}" value="{e(v)}">' for k, v in fields.items() if v is not None)
        refused = f'<p class="error">{e(self.kept.error)}</p>' if self.kept else ""
        return f'<form method="post" action="{url(self.action)}" class="{css}"{f" {SENT}" if self.kept else ""}>{inputs}{refused}'

    def line(self, name: str, label: str, hint: str = "", most: int = 300, more: str = "", css: str = "") -> str:
        return (f'<label{f" class={chr(34)}{css}{chr(34)}" if css else ""}>{label}{_hint(hint)}'
                f'<input name="{name}" maxlength="{most}" value="{e(self[name])}"{more}></label>')

    def text(self, name: str, label: str, hint: str = "", rows: int = 2, most: int = 1000) -> str:
        return f'<label>{label}{_hint(hint)}<textarea name="{name}" rows="{rows}" maxlength="{most}">\n{e(self[name])}</textarea></label>'

    def day(self, name: str, label: str, css: str = "") -> str:
        return f'<label{f" class={chr(34)}{css}{chr(34)}" if css else ""}>{label}<input type="date" name="{name}" value="{e(self[name])}"></label>'

    def choice(self, name: str, label: str, options, empty: str | None = "Choose…", css: str = "") -> str:
        first = f'<option value="">{empty}</option>' if empty is not None else ""
        items = "".join(f'<option value="{e(v)}"{" selected" if str(v) == self[name] else ""}>{e(text)}</option>' for v, text in options)
        return f'<label{f" class={chr(34)}{css}{chr(34)}" if css else ""}>{label}<select name="{name}">{first}{items}</select></label>'

    def tick(self, name: str, label: str) -> str:
        return f'<label class="tick"><input type="checkbox" name="{name}" value="1"{" checked" if self[name] else ""}> {label}</label>'

    def second(self, name: str, label: str) -> str:
        """A box that only shows up after the rules asked for it."""
        return self.tick(name, label) if self.kept and self.kept.asks == name else ""


def _hint(text: str) -> str:
    return f' <span class="muted small">{text}</span>' if text else ""


NUMBER = ' inputmode="decimal" autocomplete="off"'
SECOND = "Run this test beside the other one"


def day_text(day: str | None) -> str:
    """A calendar date in words, without any time zone."""
    return f"{dt.date.fromisoformat(day):%a} {int(day[8:])} {dt.date.fromisoformat(day):%B %Y}" if day else "no date"


def until(day: str | None) -> str:
    """How far away a calendar date is."""
    if not day:
        return ""
    days = (dt.date.fromisoformat(day) - dt.date.today()).days
    return {0: "today", 1: "tomorrow", -1: "yesterday"}.get(days) or (f"in {days} days" if days > 0 else f"{-days} days ago")


def paragraphs(text: str | None) -> str:
    return f'<span class="lines">{e(text)}</span>' if text else '<span class="muted">not filled in</span>'


def facts(pairs) -> str:
    """A list of names and values (html); empty values are left out."""
    return "<dl>" + "".join(f"<dt>{name}</dt><dd>{value}</dd>" for name, value in pairs if value) + "</dl>"


def button_form(action: str, label: str, back: str, css: str = "secondary", **hidden) -> str:
    return f'{Filled(action, None).start(back, "plain", **hidden)}<button class="{css}">{label}</button></form>'


def price(row) -> str:
    return x.money(row["fee_cents"]) if row["fee_cents"] is not None else ""


# --- estimates and results side by side -------------------------------------------------------------------------

def figures(inputs: dict, target: int | None) -> dict:
    return {**inputs, **economics.work_out(inputs, target)}


def results_table(columns: list[tuple[str, dict]], target: int | None) -> str:
    """Estimates and what really happened, side by side. `columns`: (heading, figures)."""
    def number(value):
        return "unknown" if value is None else str(value)

    def rate(value):
        return "unknown" if value is None else f"{x.money(value)}/hour"
    rows = [("Buyers contacted", "approached", number), ("Orders", "sales", number), ("Money received", "receipts", x.money), ("Costs", "costs", x.money),
            ("Left after costs", "contribution", x.money), ("Hours", "minutes", x.duration), ("That is, per hour", "per_hour", rate),
            (f"Left after {x.money(target)} for each hour", "surplus", x.money),
            ("Lowest price that covers it all", "minimum_fee", x.money), ("Days until the first payment", "days_to_payment", number)]
    if target is None:  # without a target for each hour these two can't be worked out
        rows = [r for r in rows if r[1] not in ("surplus", "minimum_fee")]
    body = "".join(f'<tr{" class=sum" if key in ("contribution", "surplus") else ""}><th scope="row">{label}</th>'
                   + "".join(f'<td class="num{" minus" if isinstance(f.get(key), int) and f[key] < 0 else ""}">{show(f.get(key))}</td>' for _, f in columns) + "</tr>"
                   for label, key, show in rows)
    head = "".join(f'<th scope="col" class="num">{e(name)}</th>' for name, _ in columns)
    return f'<div class="wide"><table class="side"><thead><tr><th></th>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def parts_table(columns: list[tuple[str, dict]]) -> str:
    """Hours and costs by category, as far as anything was expected or spent there."""
    rows = ""
    for key, names, show in (("minutes", x.TIMES, x.duration), ("costs", x.COSTS, x.money)):
        for category, name in names.items():
            values = [((inputs.get(key) or {}).get(category, 0) if inputs.get(key) is not None else None) for _, inputs in columns]
            if any(values):
                rows += (f'<tr><th scope="row">{"Hours" if key == "minutes" else "Costs"}: {name.lower()}</th>'
                         + "".join(f'<td class="num">{show(v)}</td>' for v in values) + "</tr>")
    head = "".join(f'<th scope="col" class="num">{e(name)}</th>' for name, _ in columns)
    return f'<div class="wide"><table class="side"><thead><tr><th></th>{head}</tr></thead><tbody>{rows}</tbody></table></div>' if rows else ""


CASE_NAMES = {"conservative": "If it goes badly", "base": "Expected", "optimistic": "If it goes well"}


def estimates(scenarios: str | None) -> list[tuple[str, dict]]:
    """The cases of an estimate that were filled in: (heading, inputs)."""
    cases = json.loads(scenarios or "{}")
    return [(CASE_NAMES[c], cases[c]) for c in x.CASES if cases.get(c)]


# --- offers ----------------------------------------------------------------------------------------------------------

LABELS = {"buyer": "Who it is for", "trigger_event": "When they need it", "deliverable": "What they get", "exclusions": "What is not included",
          "channel": "How you reach them", "fee_cents": "Price", "turnaround": "Ready within"}


def terms(row) -> list[tuple[str, str]]:
    return [(LABELS[k], price(row) if k == "fee_cents" else paragraphs(row[k]) if row[k] or k in x.NEEDED else "") for k in x.TERMS]


def source_list(row) -> str:
    items = "".join(f"<li>{safe_link(s, s)}</li>" for s in json.loads(row["sources"] or "[]"))
    return f"<ul>{items}</ul>" if items else ""


def typed(row) -> dict:
    """A version of an offer as the fields of its form."""
    base = json.loads(row["scenarios"] or "{}").get("base") or {}
    hours = {f"hours_{k}": "" if v is None else f"{v // 60}:{v % 60:02d}" if v % 60 else v // 60 for k, v in (base.get("minutes") or {}).items()}
    costs = {f"costs_{k}": "" if v is None else plain(v) for k, v in (base.get("costs") or {}).items()}
    return {**{k: row[k] for k in x.TERMS}, "fee": plain(row["fee_cents"]), "sources": "\n".join(json.loads(row["sources"] or "[]")),
            **{k: base.get(k) for k in ("approached", "sales", "days_to_payment")}, **hours, **costs}


def plain(cents: int | None) -> str:
    """An amount as it goes into a field."""
    return "" if cents is None else x.money(cents).removeprefix("€")


def from_idea(finding, with_plan: bool) -> tuple[dict, str]:
    """A first draft of an offer: what the idea says, or its test plan. Nothing is saved. Also returns a hint for the price."""
    d, plan = json.loads(finding["data"] or "{}"), json.loads(finding["plan"] or "{}")
    known = {"title": d.get("title"), "buyer": d.get("customer"), "deliverable": d.get("service_idea")}
    if not with_plan or not plan or "error" in plan:
        return known, ""
    places = plan.get("first_customers") or []
    known.update(deliverable=plan.get("offer"), channel="; ".join(p["where"] for p in places)[:x.LENGTHS["channel"]],
                 sources="\n".join(p["url"] for p in places if p.get("url")))
    return known, f"The test plan says: “{plan['price']}”" if plan.get("price") else ""


def offer_form(fill: Filled, back: str, hint: str = "", **hidden) -> str:
    hours = "".join(fill.line(f"hours_{k}", name, most=8, more=NUMBER) for k, name in x.TIMES.items())
    costs = "".join(fill.line(f"costs_{k}", name, most=12, more=NUMBER) for k, name in x.COSTS.items())
    return f"""{fill.start(back, **hidden)}
{fill.line("title", "Name", "For yourself.", x.LENGTHS["title"], " required")}
{fill.text("buyer", LABELS["buyer"], "One kind of customer: the role, the sort of organisation, and what they have in common.", 2, x.LENGTHS["buyer"])}
{fill.text("trigger_event", LABELS["trigger_event"], "What happens that makes it urgent?", 2, x.LENGTHS["trigger_event"])}
{fill.text("deliverable", LABELS["deliverable"], "The result they can check, and how much of it.", 3, x.LENGTHS["deliverable"])}
{fill.text("exclusions", LABELS["exclusions"], "", 2, x.LENGTHS["exclusions"])}
{fill.line("channel", LABELS["channel"], "One way at a time, so that you learn whether it works.", x.LENGTHS["channel"])}
<div class="row">{fill.line("fee", LABELS["fee_cents"], MONEY_HINT, 12, NUMBER)}{fill.line("turnaround", LABELS["turnaround"], "Such as: five working days", x.LENGTHS["turnaround"])}</div>
{f'<p class="muted small">{e(hint)}</p>' if hint else ""}
<fieldset><legend>What do you expect of a first test?</legend>
<p class="muted small">Your own estimate for the whole test, talks that lead to nothing included. When the test begins it is kept, so that you can compare it with what happened.</p>
<div class="row">{fill.line("approached", "Buyers you contact", most=6, more=NUMBER)}{fill.line("sales", "Orders", most=6, more=NUMBER)}{fill.line("days_to_payment", "Days until the first payment", most=6, more=NUMBER)}</div>
<h3>Hours <span class="muted small">Like 2, 1.5 or 1:30. An empty field counts as none, unless you leave all of them empty: then the hours are unknown.</span></h3>
<div class="small-fields">{hours}</div>
<h3>Costs <span class="muted small">{MONEY_HINT} The same goes for empty fields. Fill in a 0 if it costs nothing.</span></h3>
<div class="small-fields">{costs}</div></fieldset>
{fill.text("sources", "What it is based on", "Addresses or a few words, one per line.", 3, 6000)}
<div class="row"><button name="then" value="save">Save</button><button name="then" value="test" class="secondary">Save and plan a test</button></div></form>"""


def read_offer(conn, form: dict, earlier: dict) -> dict:
    """The fields of the form as `experiments.save_offer` takes them. `earlier`: the scenarios there were; the form is about
    the expected case only and leaves the others as they are."""
    hours = {k: x.read_hours(form.get(f"hours_{k}"), f"the hours for {name.lower()}") for k, name in x.TIMES.items()}
    costs = {k: x.read_money(form.get(f"costs_{k}"), f"the costs of {name.lower()}") for k, name in x.COSTS.items()}
    fee = x.read_money(form.get("fee"), "the price")
    base = {"approached": x.read_count(form.get("approached"), "buyers you contact"), "sales": x.read_count(form.get("sales"), "orders"),
            "days_to_payment": x.read_count(form.get("days_to_payment"), "days", 3650),
            "minutes": {k: v or 0 for k, v in hours.items()} if any(v is not None for v in hours.values()) else None,
            "costs": {k: v or 0 for k, v in costs.items()} if any(v is not None for v in costs.values()) else None}
    if any(v is not None for v in base.values()):
        base["fee_cents"] = fee
    return {**{k: form.get(k) for k in ("title", *x.TERMS) if k != "fee_cents"}, "fee_cents": fee,
            "scenarios": {**earlier, "base": base}, "sources": (form.get("sources") or "").splitlines()}


def idea_line(conn, finding: int | None) -> str:
    """Where an offer comes from, and what became of that idea since."""
    row = finding and conn.execute("SELECT id, data, status, score, merged_into, reshape FROM findings WHERE id=?", (finding,)).fetchone()
    if not row:
        return '<span class="muted">Your own idea, not from the search.</span>'
    fate = {"merged": f"now part of #{row['merged_into']}", "declined": "you said it is not for you", "superseded": "pushed out by better ideas",
            "reshaped": f"rewritten as #{row['reshape']}", "retired": "retired", "dropped": "dropped"}.get(row["status"], "")
    return (f'<a href="{url(f"finding/{row["id"]}")}">#{row["id"]} {e(json.loads(row["data"] or "{}").get("title"))}</a>'
            + (f' <span class="muted">({fate})</span>' if fate else ""))


def page_offer_form(conn, query: dict, message: str, error: str, kept: Kept | None, offer=None) -> str | None:
    """A new offer (from an idea if the address names one), or the next version of an existing one."""
    fill, hint, hidden = Filled("offers/save", kept), "", {}
    if offer:
        last = x.versions(conn, offer["id"])[-1]
        fill.known, hidden, back = {**typed(last), "title": offer["title"]}, {"offer": offer["id"]}, f"offer/{offer['id']}/edit"
        note = (f"Version {last['revision']} is in a test, so your changes become version {last['revision'] + 1}. Change one thing at a time if you want to know what made the difference."
                if last["frozen_at"] else f"You are changing version {last['revision']}. No test uses it yet.")
        head, up = f"Change “{e(offer['title'])}”", (f"offer/{offer['id']}", "The offer")
    else:
        back, note, head, up = "offers/new", "Write down what you sell, to whom and for how much. You can change it until a test begins.", "New offer", ("experiments", "Offers and tests")
        if query.get("finding"):
            finding = conn.execute("SELECT * FROM findings WHERE id=?", (_number(query["finding"]),)).fetchone()
            if not finding:
                return None
            fill.known, hint = from_idea(finding, query.get("plan") == "1")
            hidden, back = {"finding": finding["id"]}, f"offers/new?finding={finding['id']}"
            note = f"From the idea {idea_line(conn, finding['id'])}. Nothing is saved yet: go through it and make it yours."
    body = f"""<p><a href="{url(up[0])}">← {up[1]}</a></p>{flash_html(message, error)}
<section class="card"><h1>{head}</h1><p class="muted">{note if offer is None else e(note)}</p>{offer_form(fill, back, hint, **hidden)}</section>"""
    return layout("Offer", body, "experiments")


def versions_table(conn, offer_id: int) -> str:
    """Every version with the tests it had, next to each other. What changed from the version before is marked."""
    versions = x.versions(conn, offer_id)
    tests = {v["id"]: x.experiments(conn, "e.version_id=? AND e.status != 'draft'", v["id"])[::-1] for v in versions}
    columns = [(v, t, before) for before, v in zip([None, *versions], versions) for t in (tests[v["id"]] or [None])]
    if len(columns) < 2:
        return ""
    head = "".join(f'<th scope="col">Version {v["revision"]}{"" if v["written_by"] == "user" else " · draft by Claude"}<br>'
                   + (f'<a href="{url(f"experiment/{t["id"]}")}">test of {day_text(t["started_on"])}</a>' if t else '<span class="muted">not tested</span>') + "</th>"
                   for v, t, _ in columns)
    rows = ""
    for key in x.TERMS:
        cells = "".join(f'<td{" class=changed" if before is not None and before[key] != v[key] else ""}>{price(v) or "–" if key == "fee_cents" else f"<span class=lines>{e(v[key] or "–")}</span>"}</td>'
                        for v, _, before in columns)
        rows += f'<tr><th scope="row">{LABELS[key]}</th>{cells}</tr>'
    results = [x.result(conn, t["id"]) if t else None for _, t, _ in columns]
    for label, show in (("Buyers contacted", lambda r: r["inputs"]["approached"]), ("Orders", lambda r: r["inputs"]["sales"]), ("Money received", lambda r: x.money(r["receipts"])),
                        ("Hours", lambda r: x.duration(r["minutes"])), ("Left after costs", lambda r: x.money(r["contribution"])),
                        ("Per hour", lambda r: x.money(r["per_hour"])), ("Left after paying your hours", lambda r: x.money(r["surplus"])),
                        ("Result", lambda r: "provisional" if r["provisional"] else "final")):
        rows += f'<tr><th scope="row">{label}</th>' + "".join(f"<td>{show(r) if r else '–'}</td>" for r in results) + "</tr>"
    decisions = "".join(f"<td>{x.DECISIONS[t['decision']] if t and t['decision'] else '–'}</td>" for _, t, _ in columns)
    return f"""<section class="card"><h2>Versions side by side</h2><p class="muted small">A marked field differs from the version before it.</p>
<div class="wide"><table class="side versions"><thead><tr><th></th>{head}</tr></thead><tbody>{rows}<tr><th scope="row">Decision</th>{decisions}</tr></tbody></table></div></section>"""


def page_offer(conn, offer, message: str, error: str) -> str:
    last, back = x.versions(conn, offer["id"])[-1], f"offer/{offer['id']}"
    lacking, cases = x.missing(last), estimates(last["scenarios"])
    drafts = x.experiments(conn, "v.offer_id=? AND e.status='draft' AND e.archived_at IS NULL", offer["id"])
    tests = x.experiments(conn, "v.offer_id=? AND e.status != 'draft'", offer["id"])
    planned = "".join(f'<p>A test of version {t["revision"]} is planned. <a href="{url(f"experiment/{t["id"]}")}">Go to the plan →</a></p>' for t in drafts)
    had = ", ".join(f'<a href="{url(f"experiment/{t["id"]}")}">{day_text(t["started_on"])} ({STATUS[t["status"]]})</a>' for t in tests)
    needs = f'<p class="muted">Before you can test it, fill in {e(", ".join(lacking))}.</p>' if lacking else ""
    test_link = "" if lacking else f'<a class="button" href="{url(f"offer/{offer["id"]}/test")}">Plan a test</a>'
    expected = f"<h2>What you expect</h2>{results_table([(name, figures(c, None)) for name, c in cases], None)}" if cases else ""
    body = f"""<p><a href="{url('experiments')}">← Offers and tests</a></p>{flash_html(message, error)}
<section class="card"><h1>{e(offer['title'])}</h1>
<p class="muted">Version {last['revision']}{' · in a test, so it stays as it is' if last['frozen_at'] else ''}{' · drafted by Claude' if last['written_by'] == 'model' else ''}{' · put away' if offer['archived_at'] else ''}</p>
{facts([*terms(last), ("Based on", source_list(last)), ("Comes from", idea_line(conn, offer["finding_id"])), ("Tests", had)])}{needs}{planned}
<div class="row actions">{test_link}<a class="button secondary" href="{url(f'offer/{offer["id"]}/edit')}">{'Make the next version' if last['frozen_at'] else 'Change it'}</a>
{button_form("offers/archive", "Take it back" if offer["archived_at"] else "Put it away", back, "link", offer=offer["id"], archived="" if offer["archived_at"] else "1")}</div>{expected}</section>
{versions_table(conn, offer['id'])}"""
    return layout(offer["title"], body, "experiments")


# --- planning a test ----------------------------------------------------------------------------------------------------

def page_plan(conn, version, offer, query: dict, message: str, error: str, kept: Kept | None, test=None) -> str:
    """The plan of a test that hasn't started. Looking at it changes nothing."""
    fill, lacking = Filled("experiments/save", kept), x.missing(version)
    back = f"experiment/{test['id']}" if test else f"offer/{offer['id']}/test?version={version['id']}"
    finding = offer["finding_id"] and conn.execute("SELECT plan FROM findings WHERE id=?", (offer["finding_id"],)).fetchone()
    plan = json.loads((finding and finding["plan"]) or "{}")
    if test:
        rules = json.loads(test["rules"] or "{}")
        fill.known = {**{k: test[k] for k in ("question", "next_action", "started_on", "review_on")}, **rules, "limit_hours": typed_hours(test["limit_minutes"]),
                      "limit_money": plain(test["limit_cents"]), "target": plain(test["target_cents"])}
    else:
        last = conn.execute("SELECT target_cents FROM experiments WHERE target_cents IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        fill.known = {"target": plain(last["target_cents"]) if last else ""}
        if query.get("plan") == "1":
            fill.known.update(go=plan.get("go"), stop=plan.get("stop"))
    fill.known["started_on"] = fill.known.get("started_on") or x.today()
    fill.known["review_on"] = fill.known.get("review_on") or (dt.date.today() + dt.timedelta(days=14)).isoformat()
    copy = (f'<p class="small"><a href="{url(f"offer/{offer["id"]}/test?version={version["id"]}&plan=1")}">Copy “go on” and “stop” from the test plan of the idea</a></p>'
            if plan.get("go") and not test and query.get("plan") != "1" else "")
    cases = estimates(version["scenarios"])
    target = test["target_cents"] if test else None
    expected = (f"<h2>What you expect</h2>{results_table([(name, figures(c, target)) for name, c in cases], target)}" if cases else
                f'<p class="muted">You haven’t written down what you expect yet. <a href="{url(f"offer/{offer["id"]}/edit")}">Add an estimate to the offer</a> to compare it with the result later.</p>')
    needs = f'<p class="error">The offer doesn’t say {e(" or ".join(lacking))} yet. <a href="{url(f"offer/{offer["id"]}/edit")}">Fill that in first.</a></p>' if lacking else ""
    last, moved = x.versions(conn, offer["id"])[-1], ""
    if last["id"] != version["id"]:
        take = (button_form("experiments/version", f"Take version {last['revision']}", back, "secondary", experiment=test["id"], version=last["id"]) if test else
                f'<a class="button secondary" href="{url(f"offer/{offer["id"]}/test?version={last["id"]}")}">Take version {last["revision"]}</a>')
        moved = (f'<div class="due-note">This plan is for version {version["revision"]}, and the offer is now at version {last["revision"]}. '
                 f'You can test version {version["revision"]} all the same, or take the newer one. {take}</div>')
    away = button_form("experiments/archive", "Put this plan away", "experiments", "link", experiment=test["id"]) if test else ""
    body = f"""<p><a href="{url(f'offer/{offer["id"]}')}">← The offer</a></p>{flash_html(message, error)}
<section class="card"><h1>Plan a test of “{e(offer['title'])}”</h1>{moved}{needs}
<p class="muted">Version {version['revision']}. When you start, the offer and what you expect of it are kept as they are now.</p>
{facts(terms(version))}{expected}</section>
<section class="card"><h2>The test</h2>{copy}{fill.start(back, version=version["id"], experiment=test["id"] if test else None)}
{fill.text("question", "What do you want to find out?", "What you are least sure of.", 2, x.LENGTHS["question"])}
{fill.line("next_action", "What you do first", "", x.LENGTHS["next_action"])}
<div class="row">{fill.day("started_on", "Start")}{fill.day("review_on", "Look back on")}</div>
<div class="row">{fill.line("limit_hours", "Most hours to spend", "", 8, NUMBER)}{fill.line("limit_money", "Most money to spend", MONEY_HINT, 12, NUMBER)}{fill.line("target", "What an hour should earn", MONEY_HINT, 12, NUMBER)}</div>
{fill.text("go", "Go on if…", "", 2, x.LENGTHS["go"])}{fill.text("stop", "Stop or change something if…", "", 2, x.LENGTHS["stop"])}
{fill.second("second", SECOND)}
<div class="row"><button name="then" value="start"{" disabled" if lacking else ""}>Start the test</button><button name="then" value="save" class="secondary">Save the plan for later</button></div></form>{away}</section>"""
    return layout("Plan a test", body, "experiments")


def typed_hours(minutes: int | None) -> str:
    return "" if minutes is None else f"{minutes // 60}:{minutes % 60:02d}" if minutes % 60 else str(minutes // 60)


# --- writing down what happened --------------------------------------------------------------------------------------------

# What the person can choose, in groups, and the fields each needs. static/style.css shows only those of the chosen one.
HAPPENED = (
    ("Your work", (("time", "Time spent"), ("cost", "Cost"))),
    ("People", (("approach", "Contacted someone"), ("conversation", "Talked"), ("quote", "Quoted a price"), ("rejection", "They said no"),
                ("introduction", "They introduced a buyer"), ("order", "They ordered"))),
    ("Orders", (("payment", "Payment received"), ("refund", "Refund"), ("delivered", "Delivered"), ("cancelled", "Called off"))),
)
FIELDS = {"time": ("long", "time_for", "about"), "cost": ("amount", "cost_for", "about"), "approach": ("who",), "conversation": ("who", "topics"),
          "quote": ("who", "amount"), "rejection": ("who", "reason"), "introduction": ("who",), "order": ("who", "amount"),
          "payment": ("order", "payment", "amount"), "refund": ("order", "amount"), "delivered": ("order",), "cancelled": ("order",)}
PAYMENTS = {"deposit": "Deposit", "balance": "The rest", "full_payment": "All at once"}


def order_name(o: dict) -> str:
    return f"{o['buyer_key']}, {x.money(o['agreed'])} on {o['ordered_on']}"


def field_html(name: str, fill: Filled, people: list[dict], orders: list[dict], new_people: str = "") -> str:
    css = f"f f-{name}"
    if name == "long":
        return f'<div class="{css} row">{fill.line("hours", "Hours", most=6, more=NUMBER)}{fill.line("minutes", "Minutes", most=4, more=NUMBER)}</div>'
    if name == "amount":
        return fill.line("amount", "Amount", MONEY_HINT, 12, NUMBER, css)
    if name == "time_for":
        return fill.choice("time_for", "On what", x.TIMES.items(), css=css)
    if name == "cost_for":
        return fill.choice("cost_for", "For what", x.COSTS.items(), css=css)
    if name == "reason":
        return fill.choice("reason", "The reason that comes closest", x.REASONS.items(), css=css)
    if name == "payment":
        return fill.choice("payment", "Which payment", PAYMENTS.items(), css=css)
    if name == "order":
        return fill.choice("order", "Which order", [(o["id"], order_name(o)) for o in orders], None if len(orders) == 1 else "Choose…", css)
    if name == "about":
        options = [(f"o{o['id']}", f"The order of {order_name(o)}") for o in orders] + [(f"p{p['id']}", p["buyer_key"]) for p in people]
        return fill.choice("about", "For one order or person?", options, "No, for the test as a whole", css) if options else ""
    if name == "topics":
        ticks = "".join(fill.tick(f"topic_{k}", text.capitalize()) for k, text in x.TOPICS.items())
        return (f'<fieldset class="{css}"><legend>What came up?</legend>{ticks}'
                '<p class="muted small">With all three it counts as a qualified conversation.</p></fieldset>')
    who = fill.choice("who", "Who", [(p["id"], f"{p['buyer_key']} ({x.STAGES[p['stage']].lower()})") for p in people]) if people else ""
    return f'<div class="{css}">{who}{new_people}</div>'


def new_person(fill: Filled, test, people: list[dict], others: list[str]) -> str:
    """Someone who isn't in this test yet."""
    numbers = [int(m[1]) for k in [*others, *(p["buyer_key"] for p in people)] if (m := re.fullmatch(r"buyer-(\d+)", k))]
    example = f"buyer-{max(numbers, default=0) + 1}"
    known = fill.choice("known", "Someone from an earlier test", [(k, k) for k in others], "No") if others else ""
    is_open = not people or any(fill[k] for k in ("label", "known"))
    fields = f"""{known}<div class="row">{fill.line("label", "A label for them", "Not their name.", 40, f' placeholder="{example}" autocomplete="off"')}
{fill.choice("role", "What they are", x.ROLES.items(), None)}{fill.line("channel", "Reached through", "", x.LENGTHS["channel"])}</div>"""
    return f'<details class="new"{" open" if is_open else ""}><summary>Someone new</summary>{fields}</details>'


def log_form(conn, test, back: str, kept: Kept | None, query: dict | None = None) -> str:
    """One form for everything that can happen. With `log`, `who` and `order` in the address, that much is chosen already."""
    query = query or {}
    people, orders = x.prospects(conn, test["id"]), x.orders(conn, test["id"])
    closed = test["status"] == "closed"
    fill = Filled("entries/add", kept if kept and kept.fields.get("experiment") == str(test["id"]) else None,
                  {"day": x.today(), "channel": test["channel"], "who": query.get("who"), "order": query.get("order"),
                   "kind": query.get("log") if query.get("log") in FIELDS else "time" if people or closed else "approach"})
    mine = {p["buyer_key"] for p in people}
    others = [k for k in x.known_keys(conn) if k not in mine]
    groups = ""
    for name, kinds in HAPPENED:
        if name == "Orders" and not orders or name == "People" and closed:
            continue
        chips = "".join(f'<label><input type="radio" name="kind" value="{k}"{" checked" if fill["kind"] == k else ""}>{label}</label>' for k, label in kinds
                        if k != "introduction" or any(p["role"] != "buyer" for p in people) or fill["kind"] == k)
        groups += f'<div class="chips" role="group" aria-label="{name}"><span class="label">{name}</span>{chips}</div>'
    used = ["who", "order", "long", "payment", "amount", "time_for", "cost_for", "about", "topics", "reason"]
    fields = "".join(field_html(f, fill, people, orders, new_person(fill, test, people, others)) for f in used
                     if (f not in ("order", "payment") or orders) and not (closed and f in ("who", "topics", "reason")))
    return f"""{fill.start(back, "stack log", experiment=test["id"])}{groups}
{fields}<div class="row">{fill.day("day", "When", "when")}{fill.line("note", "Note", "", x.LENGTHS["note"])}</div>
<div class="row"><button>Write it down</button></div></form>"""


def read_entry(form: dict, kind: str) -> dict:
    """The fields that this kind of entry uses, as `experiments` takes them."""
    out = {"happened_on": x.read_day(form.get("day"), "the day"), "note": form.get("note")}
    wanted = FIELDS[kind]
    if "amount" in wanted:
        out["amount_cents"] = x.read_money(form.get("amount"))
    if "long" in wanted:
        out["minutes"] = (x.read_hours(form.get("hours"), "the hours") or 0) + (x.read_count(form.get("minutes"), "minutes", 6000) or 0)
    if "time_for" in wanted or "cost_for" in wanted:
        out["category"] = form.get("time_for" if kind == "time" else "cost_for")
    if "reason" in wanted:
        out["reason"] = form.get("reason")
    if "topics" in wanted:
        out["topics"] = [k for k in x.TOPICS if form.get(f"topic_{k}")]
    if "order" in wanted:
        out["order"] = _number(form.get("order"))
    if "about" in wanted and re.fullmatch(r"[op][0-9]{1,12}", form.get("about", "")):
        out["order" if form["about"][0] == "o" else "prospect"] = int(form["about"][1:])
    return out


def _number(text: str | None) -> int | None:
    return int(text) if text and re.fullmatch(r"[0-9]{1,12}", text) else None


def action_log(conn, form: dict) -> tuple[str, str]:
    test, kind, request = _number(form.get("experiment")) or 0, form.get("kind", ""), form.get("request", "")
    back = "" if form.get("back") == "" else f"experiment/{test}"
    if kind == "confirmed":
        x.add_entry(conn, request, test, "confirmed")
        return "Good. The result now counts everything you wrote down.", back
    if kind not in FIELDS:
        raise x.Refused("Choose what happened.")
    given = read_entry(form, kind)
    with x.transaction(conn):
        if "who" in FIELDS[kind]:
            given["prospect"] = _who(conn, form, test, request)
        if kind == "order":
            x.add_order(conn, request, test, given["prospect"] or 0, given["amount_cents"], given["happened_on"], given["note"])
            return "An order! Write down payments and delivery as they come.", back
        if kind == "payment":
            kind = form.get("payment", "")
            if kind not in PAYMENTS:
                raise x.Refused("Choose which payment it was: a deposit, the rest, or all at once.")
        made = x.entry(conn, x.add_entry(conn, request, test, kind, **given))
    return f"Written down: {x.in_words(made)}.", back


def _who(conn, form: dict, test: int, request: str) -> int:
    """The person an entry is about, added to the test first if they are new."""
    label, known = form.get("label", "").strip(), form.get("known", "")
    if not label and not known:
        who = _number(form.get("who"))
        if who is None:
            raise x.Refused("Choose who this is about, or add someone new.")
        return who
    before = conn.execute("SELECT id FROM prospects WHERE request_id=?", (request,)).fetchone()
    if not before and (label and known or form.get("who")):
        raise x.Refused("This is about one person: choose someone from the list or add someone new, not both.")
    return x.add_prospect(conn, request, test, known or label, form.get("role", ""), form.get("channel", ""), known=bool(known))


# --- a test ---------------------------------------------------------------------------------------------------------------

def left(test, r: dict) -> str:
    """What is left of the hours and the money for this test."""
    used, spent = r["minutes"] or 0, r["costs"] or 0

    def part(name, show, value, limit):
        rest = limit - value
        text = f"{show(rest)} left of {show(limit)}" if rest >= 0 else f"{show(-rest)} over the {show(limit)} you set"
        return (f'<div class="limit{" over" if rest < 0 else ""}"><span class="label">{name}</span><strong>{text}</strong>'
                f'<progress max="{max(limit, 1)}" value="{min(value, limit)}" aria-label="{name} used"></progress></div>')
    return part("Hours", x.duration, used, test["limit_minutes"]) + part("Money", x.money, spent, test["limit_cents"])


def review_text(test) -> str:
    late = test["review_on"] <= x.today()
    text = f"{day_text(test['review_on'])}, {until(test['review_on'])}"
    return f'<strong class="due">{text}</strong>' if late and test["status"] == "active" else text


def head_card(conn, test, r: dict, link: bool = False) -> str:
    """The test at a glance: what, for whom, what is still unsure, what to do next, and what is left."""
    title = f'<a href="{url(f"experiment/{test["id"]}")}">{e(test["title"])}</a>' if link else e(test["title"])
    due = test["status"] == "active" and test["review_on"] <= x.today()
    remind = (f'<div class="due-note">It is time to look back at this test. {button_form("experiments/review", "Start the review", f"experiment/{test["id"]}", "", experiment=test["id"])}</div>'
              if due else "")
    f = x.funnel([p for p in x.prospects(conn, test["id"]) if p["role"] in x.PAYING])
    return f"""<div class="label">{"Your test" if link else "Test"} · {STATUS[test["status"]]}</div><h{2 if link else 1} class="title">{title} <span class="muted">version {test["revision"]}</span></h{2 if link else 1}>{remind}
{facts([("For", paragraphs(test["buyer"])), ("To find out", test["question"] and paragraphs(test["question"])),
        ("Next", f"<strong>{paragraphs(test['next_action'])}</strong>" if test["status"] != "closed" else ""), ("Look back on", review_text(test) if test["status"] != "closed" else "")])}
<div class="limits">{left(test, r)}</div>
<p class="small muted">{f["contacted"]} contacted · {f["talked"]} talked · {f["qualified"]} qualified · {f["quoted"]} quoted · {f["ordered"]} ordered · {f["no"]} said no</p>"""


def people_card(conn, test) -> str:
    people = x.prospects(conn, test["id"])
    f = x.funnel([p for p in people if p["role"] in x.PAYING])
    helpers = [p for p in people if p["role"] not in x.PAYING]
    tiles = "".join(f'<div><span class="num">{f[k]}</span><span class="label">{name}</span></div>' for k, name in
                    (("contacted", "contacted"), ("talked", "talked"), ("qualified", "qualified"), ("quoted", "quoted"), ("ordered", "ordered"), ("no", "said no")))
    why = ", ".join(f"{x.REASONS[k].lower()} ({n})" for k, n in f["reasons"].most_common())
    met = sum("contacted" in p["reached"] for p in helpers)
    intro = (f'<p class="small muted">Apart from these buyers: {met} {"person" if met == 1 else "people"} contacted who can introduce buyers; they introduced {sum(p["introduced"] for p in people)}.</p>'
             if helpers else "")
    items = ""
    for p in people:
        open_topics = f'<div class="small muted">Still to ask: {e("; ".join(x.TOPICS[t] for t in p["open_topics"]))}</div>' if p["open_topics"] and p["stage"] == "talked" else ""
        earlier = f' · <a href="{url(f"experiment/{p["earlier"][-1]}")}">also in an earlier test</a>' if p["earlier"] else ""
        more = f' · <a href="{url(f"experiment/{test["id"]}?log={"conversation" if "contacted" in p["reached"] else "approach"}&who={p["id"]}")}">Write something down</a>' if test["status"] != "closed" else ""
        items += f"""<li><div><strong><a href="{url(f'contact/{p["id"]}')}">{e(p["buyer_key"])}</a></strong> <span class="stage s-{p["stage"]}">{x.STAGES[p["stage"]]}</span>
{f'<span class="muted">{x.REASONS[p["reason"]].lower()}</span>' if p["reason"] else ''}</div>
<div class="small muted">{x.ROLES[p["role"]]}{' · ' + e(p["channel"]) if p["channel"] else ''}{' · ' + until(p["last_on"]) if p["last_on"] else ''}{earlier}{more}</div>{open_topics}
{f'<div class="small lines">{e(p["note"])}</div>' if p["note"] else ''}</li>"""
    listing = f'<ul class="list">{items}</ul>' if items else '<p class="muted">Nobody yet. Someone counts once you have really contacted them.</p>'
    return f"""<section class="card" id="people"><h2>People</h2><div class="stats small-stats">{tiles}</div>
{f'<p class="small">Why not: {e(why)}.</p>' if why else ''}{intro}{listing}
{f'<p class="small"><a href="{url(f"experiment/{test["id"]}/people")}">Put someone on the list whom you haven’t contacted yet</a></p>' if test["status"] != "closed" else ""}</section>"""


def orders_card(conn, test) -> str:
    orders = x.orders(conn, test["id"])
    if not orders:
        return ""
    items = ""
    for o in orders:
        def link(kind, label):
            return f'<a href="{url(f"experiment/{test["id"]}?log={kind}&order={o["id"]}")}">{label}</a>'
        state = {"open": "to be delivered", "cancelled": "called off"}.get(o["fulfilment"]) or f"delivered on {day_text(o['delivered'][0])}"
        paid = [f"{x.money(o['paid'])} paid"] + ([f"{x.money(o['refunded'])} refunded"] if o["refunded"] else []) + ([f"<strong>{x.money(o['outstanding'])} still to come</strong>"] if o["outstanding"] else [])
        links = [link("payment", "Payment")] * bool(o["outstanding"]) + [link("delivered", "Delivered")] * (o["fulfilment"] == "open")
        links += [link("refund", "Refund")] * (o["paid"] > o["refunded"]) + [link("cancelled", "Call it off")] * (o["fulfilment"] == "open")
        booked = f"{x.duration(o['minutes'])} and {x.money(o['costs'])} of costs booked on it" if o["minutes"] or o["costs"] else ""
        items += f"""<li><div><strong>{e(o["buyer_key"])}, {x.money(o["agreed"])}</strong> <span class="muted">ordered on {day_text(o["ordered_on"])}{' · came back after an earlier order' if o["previous"] else ''}</span></div>
<div>{state} · {" · ".join(paid)}</div>
<div class="small muted">{" · ".join(filter(None, [booked, *links, f'<a href="{url(f"entry/{o["entry_id"]}")}">Change the order</a>']))}</div></li>"""
    return f'<section class="card" id="orders"><h2>Orders</h2><ul class="list">{items}</ul></section>'


def result_card(conn, test, r: dict) -> str:
    expected = estimates(test["forecast"])
    target = test["target_cents"]
    columns = [(name, figures(inputs, target)) for name, inputs in expected] + [("So far" if r["provisional"] else "Result", {**r["inputs"], **r})]
    confirm = ""
    if test["status"] != "active" and not x.confirmed(conn, test["id"]):
        confirm = button_form("entries/add", "All hours and costs are in", f"experiment/{test['id']}", "secondary", experiment=test["id"], kind="confirmed")
    state = (f'<p class="due-text">This can still change:</p><ul>{"".join(f"<li>{e(why)}</li>" for why in r["open"])}</ul>{confirm}' if r["provisional"] else
             f'<p class="ok"><strong>Final.</strong> {"It earned at least what an hour should earn." if r["profitable"] else "It earned less than what an hour should earn." if (r["surplus"] or 0) < 0 else "Nothing was delivered and paid for."}</p>')
    parts = parts_table([*expected, ("So far", r["inputs"])])
    return f"""<section class="card" id="result"><h2>What it earns</h2>{state}{results_table(columns, target)}
{f'<details><summary class="small">Hours and costs by kind</summary>{parts}</details>' if parts else ''}
<p class="small muted">Before tax and without VAT.{'' if expected else ' You wrote down no estimate for this test.'}</p></section>"""


def review_card(test, kept: Kept | None) -> str:
    key, back, rules = test["id"], f"experiment/{test['id']}", json.loads(test["rules"] or "{}")
    agreed = facts([("Go on if", rules.get("go") and paragraphs(rules["go"])), ("Stop or change if", rules.get("stop") and paragraphs(rules["stop"]))])
    if test["status"] == "active":
        return f"""<section class="card"><h2>Look back</h2><p class="muted small">You agreed this with yourself before you started.</p>{agreed}
{button_form("experiments/review", "Start the review", back, "secondary", experiment=key)}</section>"""
    if test["status"] == "review":
        fill, again = Filled("experiments/close", kept), Filled("experiments/continue", kept, {"review_on": (dt.date.today() + dt.timedelta(days=7)).isoformat()})
        chips = "".join(f'<label><input type="radio" name="decision" value="{k}"{" checked" if fill["decision"] == k else ""} required>{name}</label>' for k, name in x.DECISIONS.items())
        return f"""<section class="card review"><h2>Look back</h2>{agreed}
{fill.start(back, experiment=key)}<div class="chips" role="group" aria-label="Decision"><span class="label">What will you do?</span>{chips}</div>
{fill.text("reason", "Why?", "What did you learn?", 3, x.LENGTHS["decision_reason"])}
{fill.choice("obstacle", "What stood in the way most?", x.REASONS.items(), "Nothing in particular")}
<p class="muted small">You can close it while an order is still going on. Payments, refunds, delivery, hours and costs can be added afterwards.</p>
<div class="row"><button>Close the test</button></div></form>
<details{" open" if again.kept else ""}><summary>Or go on with this test</summary>{again.start(back, experiment=key)}<div class="row">{again.day("review_on", "Look back again on")}<button class="secondary">Go on</button></div>{again.second("second", SECOND)}</form></details></section>"""
    offer = f"offer/{test['offer_id']}"
    following = {"repeat": (f"{offer}/test?version={test['version_id']}", "Test the same version again"), "change_offer": (f"{offer}/edit", "Make the next version"),
                 "change_channel": (f"{offer}/edit", "Make a version with another channel")}.get(test["decision"])
    return f"""<section class="card"><h2>{x.DECISIONS[test["decision"]]} <span class="muted">· closed on {day_text(test["closed_on"])}</span></h2>
{facts([("Why", paragraphs(test["decision_reason"])), ("In the way", test["obstacle"] and x.REASONS[test["obstacle"]])])}{agreed}
<div class="row actions">{f'<a class="button" href="{url(following[0])}">{following[1]}</a>' if following else ''}{button_form("experiments/reopen", "Open it again", back, "link", experiment=key)}</div></section>"""


def entry_text(row, people: dict[int, str]) -> str:
    """One entry as a line of html, without its day. `people`: the label of each person by id."""
    kind = x.KINDS[row["kind"]]
    if row["kind"] == "change":
        return f'<span class="muted">{x.CHANGES[row["category"]]}.{" " + e(row["note"]) if row["note"] else ""}</span>'
    size = x.money(row["amount_cents"]) if row["amount_cents"] is not None else x.duration(row["minutes"]) if row["minutes"] is not None else ""
    what = kind.categories.get(row["category"]) if kind.categories else ""
    topics = ", ".join(x.TOPICS[t] for t in (row["category"] or "").split()) if row["kind"] == "conversation" else ""
    who = people.get(row["prospect_id"], "")
    parts = [f"<strong>{kind.label}</strong>{': ' + size if size else ''}", e(what.lower()) if what else "", e(who), e(x.REASONS[row["reason"]].lower()) if row["reason"] else "", e(topics)]
    return " · ".join(filter(None, parts)) + (f'<div class="small lines">{e(row["note"])}</div>' if row["note"] else "")


def history_card(conn, test, lines: list[list] | None = None) -> str:
    """Everything that was written down. Corrected and withdrawn entries stay visible."""
    people = {p["id"]: p["buyer_key"] for p in conn.execute("SELECT id, buyer_key FROM prospects WHERE experiment_id=?", (test["id"],))}
    items = ""
    for line in x.timeline(conn, test["id"]) if lines is None else lines:
        now, gone = line[-1], line[-1]["kind"] == "withdrawn"
        row = next(v for v in reversed(line) if v["kind"] != "withdrawn")
        link = "" if row["kind"] == "change" else (f' <a class="small" href="{url(f"entry/{now["id"]}")}">{"Withdrawn, see why" if gone else "Corrected, see history" if len(line) > 1 else "Correct"}</a>')
        items += f'<li class="{"gone" if gone else ""}"><span class="small muted day">{day_text(row["happened_on"])}</span><div>{entry_text(row, people)}{link}</div></li>'
    return f'<section class="card" id="history"><h2>Everything you wrote down</h2><ul class="list history">{items}</ul></section>'


def start_card(conn, test) -> str:
    """What was fixed when the test began: the offer, and the idea it came from."""
    context = json.loads(test["context"] or "null")
    came = ""
    if context:
        place = f"number {context['place']} of {context['ideas']} ideas" if context["place"] else "not in the list of ideas"
        vote = {1: ", marked as interesting", -1: ", “not for me”"}.get(context["vote"], "")
        fit = f", suits you {context['fit']:.1f}" if context["fit"] is not None else ""
        came = f"When the test began: {score_badge(context['score'])} {e(context['title'])}, {place}{fit}{vote}."
    return f"""<section class="card"><details><summary>The offer as you tested it <span class="muted">· version {test["revision"]}</span></summary>
{facts([*terms(test), ("Comes from", idea_line(conn, test["finding_id"])), ("", came)])}
<p class="small"><a href="{url(f'offer/{test["offer_id"]}')}">The offer and its other versions →</a></p></details></section>"""


def next_form(test, kept: Kept | None) -> str:
    fill = Filled("experiments/next", kept, {"next_action": test["next_action"], "review_on": test["review_on"]})
    return f"""<details class="next"{" open" if fill.kept else ""}><summary class="small">Change the next step or the day you look back</summary>
{fill.start(f"experiment/{test['id']}", experiment=test["id"])}{fill.line("next_action", "Next step", "", x.LENGTHS["next_action"])}
<div class="row">{fill.day("review_on", "Look back on")}<button class="secondary">Save</button></div></form></details>"""


def page_test(conn, test, query: dict, message: str, error: str, kept: Kept | None) -> str:
    r = x.result(conn, test["id"])
    log = f'<section class="card" id="log"><h2>What happened?</h2>{log_form(conn, test, f"experiment/{test["id"]}", kept, query)}</section>'
    body = f"""<p><a href="{url('experiments')}">← Offers and tests</a></p>{flash_html(message, error)}
<section class="card lead">{head_card(conn, test, r)}{next_form(test, kept) if test["status"] in ("active", "review") else ""}</section>
{review_card(test, kept) if test["status"] != "active" else ""}{log}{orders_card(conn, test)}{people_card(conn, test)}{result_card(conn, test, r)}
{review_card(test, kept) if test["status"] == "active" else ""}{history_card(conn, test)}{start_card(conn, test)}"""
    return layout(test["title"], body, "experiments")


def page_list_person(conn, test, message: str, error: str, kept: Kept | None) -> str:
    """Put someone on the list who hasn't been contacted yet."""
    fill = Filled("prospects/add", kept, {"channel": test["channel"], "role": "buyer"})
    mine = {p["buyer_key"] for p in x.prospects(conn, test["id"])}
    others = [k for k in x.known_keys(conn) if k not in mine]
    known = fill.choice("known", "Someone from an earlier test", [(k, k) for k in others], "No, someone new") if others else ""
    body = f"""<p><a href="{url(f'experiment/{test["id"]}')}">← The test</a></p>{flash_html(message, error)}
<section class="card"><h1>Someone to contact</h1><p class="muted">They count as contacted once you write down that you really did.</p>
{fill.start(f"experiment/{test['id']}/people", experiment=test["id"])}{known}
{fill.line("label", "A label for them", "Such as controller-1. Not their name.", 40, ' autocomplete="off"')}{fill.choice("role", "What they are", x.ROLES.items(), None)}
{fill.line("channel", "To reach through", "", x.LENGTHS["channel"])}{fill.text("note", "Note", "Why they fit. Stays on this server.", 2, x.LENGTHS["note"])}
<div class="row"><button>Put them on the list</button></div></form></section>"""
    return layout("Someone to contact", body, "experiments")


def page_contact(conn, person, message: str, error: str, kept: Kept | None) -> str:
    """One person in a test: what happened with them, and how they are listed."""
    test = x.experiment(conn, person["experiment_id"])
    now = next(p for p in x.prospects(conn, test["id"]) if p["id"] == person["id"])
    fill = Filled("prospects/edit", kept, {"label": person["buyer_key"], "role": person["role"], "channel": person["channel"], "note": person["note"]})
    lines = [line for line in x.timeline(conn, test["id"]) if line[-1]["prospect_id"] == person["id"]]
    earlier = "".join(f'<li><a href="{url(f"experiment/{k}")}">{e(x.experiment(conn, k)["title"])}</a></li>' for k in now["earlier"])
    body = f"""<p><a href="{url(f'experiment/{test["id"]}')}">← {e(test["title"])}</a></p>{flash_html(message, error)}
<section class="card"><h1>{e(person["buyer_key"])} <span class="stage s-{now["stage"]}">{x.STAGES[now["stage"]]}</span></h1>
{f"<p>Also in these tests:</p><ul>{earlier}</ul>" if earlier else ""}
{fill.start(f"contact/{person['id']}", contact=person["id"])}
<div class="row">{fill.line("label", "Label", "Not their name.", 40)}{fill.choice("role", "What they are", x.ROLES.items(), None)}</div>{fill.second("same", "This is the same buyer as in the other test")}
{fill.line("channel", "Reached through", "", x.LENGTHS["channel"])}{fill.text("note", "Note", "Stays on this server.", 3, x.LENGTHS["note"])}
<div class="row"><button>Save</button></div></form></section>{history_card(conn, test, lines) if lines else ""}"""
    return layout(person["buyer_key"], body, "experiments")


def entry_fields(row) -> dict:
    """An entry as the fields of its form."""
    about = f"o{row['order_id']}" if row["order_id"] else f"p{row['prospect_id']}" if row["prospect_id"] else ""
    topics = x.TOPICS if row["kind"] == "qualified" else (row["category"] or "").split() if row["kind"] == "conversation" else ()
    return {"day": row["happened_on"], "note": row["note"], "amount": plain(row["amount_cents"]), "hours": row["minutes"] and row["minutes"] // 60 or "",
            "minutes": row["minutes"] and row["minutes"] % 60 or "", "time_for": row["category"], "cost_for": row["category"], "reason": row["reason"], "payment": row["kind"],
            "who": row["prospect_id"], "order": row["order_id"], "about": about, **{f"topic_{t}": "1" for t in topics}}


def family(kind: str) -> str:
    """The kind of entry as the form has it: three kinds of payment are one choice there, and so are both kinds of talks."""
    return "payment" if kind in PAYMENTS else "conversation" if kind == "qualified" else kind


def page_entry(conn, key: int, message: str, error: str, kept: Kept | None) -> str | None:
    """One entry: what it says now, a form to correct it, and every earlier version."""
    line = x.chain(conn, key)
    if not line or x.real_kind(line) == "change":
        return None
    now, gone = line[-1], line[-1]["kind"] == "withdrawn"
    row = next(v for v in reversed(line) if v["kind"] != "withdrawn")
    test, back = x.experiment(conn, row["experiment_id"]), f"entry/{now['id']}"
    people, orders = x.prospects(conn, test["id"]), x.orders(conn, test["id"])
    names = {p["id"]: p["buyer_key"] for p in people}
    kind, form = family(row["kind"]), ""
    if kind in FIELDS:
        fill = Filled("entries/correct", kept, entry_fields(row))
        fields = "".join(field_html(f, fill, people, orders) for f in FIELDS[kind] if not (kind == "order" and f == "who"))
        form = f"""{fill.start(back, "stack", entry=now["id"])}{fields}<div class="row">{fill.day("day", "When")}{fill.line("note", "Note", "", x.LENGTHS["note"])}</div>
<div class="row"><button>{"Bring it back like this" if gone else "Save the correction"}</button></div></form>"""
    away = "" if gone else f"""{Filled("entries/withdraw", kept).start(back, "stack", entry=now["id"])}<div class="row"><label>Or it should not be there at all <input name="note" maxlength="300" placeholder="Why (optional)"></label>
<button class="secondary danger">Withdraw it</button></div></form>"""
    older = "".join(f'<li class="{"" if v["id"] == now["id"] else "gone"}"><span class="small muted day">written down {ago(v["entered_at"])}</span><div>'
                    + (f'Withdrawn{f": {e(v["note"])}" if v["note"] else ""}' if v["kind"] == "withdrawn" else f"{entry_text(v, names)}<div class='small muted'>on {day_text(v['happened_on'])}</div>")
                    + "</div></li>" for v in reversed(line))
    body = f"""<p><a href="{url(f'experiment/{test["id"]}')}">← {e(test["title"])}</a></p>{flash_html(message, error)}
<section class="card"><h1>{x.KINDS[row["kind"]].label}</h1>{'<p class="error">You withdrew this entry, so it doesn’t count.</p>' if gone else ''}
<p class="muted small">A correction is a new version. The old one stays in the history below and no longer counts.</p>{form}{away}</section>
<section class="card"><h2>{"History" if len(line) > 1 else "As you wrote it down"}</h2><ul class="list history">{older}</ul></section>"""
    return layout(x.KINDS[row["kind"]].label, body, "experiments")


# --- the list ------------------------------------------------------------------------------------------------------------------

def test_item(conn, t) -> str:
    link = f'<a href="{url(f"experiment/{t["id"]}")}">{e(t["title"])}</a> <span class="muted">version {t["revision"]}</span>'
    if t["status"] == "draft":
        return f'<li><div><strong>{link}</strong></div><div class="small muted">Planned, not started.</div></li>'
    r = x.result(conn, t["id"])
    when = f"look back on {review_text(t)}" if t["status"] != "closed" else f"{x.DECISIONS[t['decision']].lower()}, closed on {day_text(t['closed_on'])}"
    rate = f" · <span class=nowrap>{x.money(r['per_hour'])}/hour</span>" if r["per_hour"] is not None else ""
    return f"""<li><div><strong>{link}</strong></div><div class="small muted">{e(short(t["channel"] or ""))} · {when}</div>
<div class="small">{r["inputs"]["approached"]} contacted · {r["inputs"]["sales"]} ordered · {x.money(r["receipts"])} received · {x.duration(r["minutes"])}{rate}{" · provisional" if r["provisional"] else ""}</div></li>"""


def page_all(conn, message: str, error: str) -> str:
    tests = x.experiments(conn, "e.archived_at IS NULL")
    sections = ""
    for status, title in (("active", "Going on"), ("review", "In review"), ("draft", "Planned"), ("closed", "Closed")):
        items = "".join(test_item(conn, t) for t in tests if t["status"] == status)
        sections += f'<section class="card"><h2>{title}</h2><ul class="list">{items}</ul></section>' if items else ""
    offers: dict[bool, str] = {False: "", True: ""}
    for o in conn.execute("SELECT * FROM offers ORDER BY id DESC"):
        last = x.versions(conn, o["id"])[-1]
        offers[bool(o["archived_at"])] += (f'<li><div><strong><a href="{url(f"offer/{o["id"]}")}">{e(o["title"])}</a></strong></div>'
                                           f'<div class="small muted">{" · ".join(filter(None, [f"version {last["revision"]}", price(last), e(short(last["buyer"] or ""))[:160]]))}</div></li>')
    away = f'<details class="card"><summary>Put away</summary><ul class="list">{offers[True]}</ul></details>' if offers[True] else ""
    first = '<p class="muted">No offers yet. Start from an idea with “Create offer” on its page, or write down one of your own.</p>'
    body = f"""<h1>Offers and tests</h1>{flash_html(message, error)}
<p class="muted">An offer says what you sell, to whom and for how much. A test shows whether people buy it and what your hours earn.</p>
{sections}<section class="card"><h2>Offers</h2>{f'<ul class="list">{offers[False]}</ul>' if offers[False] else first}
<p><a class="button" href="{url('offers/new')}">New offer</a></p></section>{away}"""
    return layout("Offers and tests", body, "experiments")


# --- on the other pages -----------------------------------------------------------------------------------------------------------

def dashboard(conn, kept: Kept | None) -> tuple[str, bool]:
    """The cards at the top of the dashboard: the tests that go on or wait for a decision, and money still to come in from
    closed ones. Also says whether there is a form on it, because then the page must not reload by itself."""
    going = x.experiments(conn, "e.status IN ('active', 'review')")
    going.sort(key=lambda t: (t["status"] != "active", t["review_on"]))
    active = [t for t in going if t["status"] == "active"]
    cards = ""
    for t in going:
        r, log = x.result(conn, t["id"]), ""
        if t["status"] == "active":
            mine = kept if kept and kept.fields.get("experiment") == str(t["id"]) else None
            log = (f'<h3>What happened?</h3>{log_form(conn, t, "", mine)}' if len(active) == 1 else
                   f'<details{" open" if mine else ""}><summary>Write down what happened</summary>{log_form(conn, t, "", mine)}</details>')
        else:
            log = f'<p><a class="button" href="{url(f"experiment/{t["id"]}")}">Look back and decide</a></p>'
        cards += f'<section class="card lead">{head_card(conn, t, r, link=True)}{log}</section>'
    waiting = ""
    for t in x.experiments(conn, "e.status='closed'"):
        open_orders = [o for o in x.orders(conn, t["id"]) if o["outstanding"] or o["fulfilment"] == "open"]
        if open_orders:
            waiting += "".join(f'<li><a href="{url(f"experiment/{t["id"]}#orders")}">{e(t["title"])}</a>: {e(o["buyer_key"])}, {"to be delivered" if o["fulfilment"] == "open" else "delivered"}'
                               f'{f", {x.money(o["outstanding"])} still to come" if o["outstanding"] else ""}</li>' for o in open_orders)
    if waiting:
        cards += f'<section class="card"><h2>Still open from closed tests</h2><ul class="list">{waiting}</ul></section>'
    return cards, bool(active)


def offer_links(conn, finding) -> str:
    """On the page of an idea: make an offer of it, and the offers there are."""
    plan = json.loads(finding["plan"] or "{}")
    have = ", ".join(f'<a href="{url(f"offer/{o["id"]}")}">{e(o["title"])}</a>' for o in conn.execute("SELECT id, title FROM offers WHERE finding_id=? ORDER BY id", (finding["id"],)))
    copy = f' <a class="button secondary" href="{url(f"offers/new?finding={finding["id"]}&plan=1")}">Create it from the test plan</a>' if plan and "error" not in plan else ""
    return (f'<div class="row actions"><a class="button secondary" href="{url(f"offers/new?finding={finding["id"]}")}">Create offer</a>{copy}</div>'
            + (f'<p class="small">Offers from this idea: {have}</p>' if have else ""))


# --- routes -------------------------------------------------------------------------------------------------------------------------

def page(path: str, query: dict, message: str = "", error: str = "", kept: Kept | None = None) -> str | None:
    """The page at this address; None if there is none. The error is shown in the form it is about, or else at the top."""
    html = _page(path, query, message, "" if kept else error, kept)
    return _page(path, query, message, error, None) if html and kept and SENT not in html else html


def _page(path: str, query: dict, message: str, error: str, kept: Kept | None) -> str | None:
    m = re.fullmatch(r"/(offer|experiment|entry|contact)/([0-9]{1,12})(?:/(edit|test|people))?", path)
    conn = evolver.db()
    try:
        if path == "/experiments":
            return page_all(conn, message, error)
        if path == "/offers/new":
            return page_offer_form(conn, query, message, error, kept)
        if not m:
            return None
        what, key, part = m[1], int(m[2]), m[3]
        if what == "entry" and not part:
            return page_entry(conn, key, message, error, kept)
        if what == "contact" and not part:
            row = conn.execute("SELECT * FROM prospects WHERE id=?", (key,)).fetchone()
            return row and page_contact(conn, row, message, error, kept)
        if what == "offer" and part != "people":
            row = x.offer(conn, key)
            if not row:
                return None
            if part == "edit":
                return page_offer_form(conn, query, message, error, kept, row)
            if part == "test":
                wanted = query.get("version", "")
                version = next((v for v in x.versions(conn, key) if str(v["id"]) == wanted), None) if wanted else x.versions(conn, key)[-1]
                return version and page_plan(conn, version, row, query, message, error, kept)
            return page_offer(conn, row, message, error)
        if what == "experiment" and part in (None, "people"):
            test = x.experiment(conn, key)
            if not test:
                return None
            if test["status"] == "draft":
                return page_plan(conn, x.version(conn, test["version_id"]), x.offer(conn, test["offer_id"]), query, message, error, kept, test) if not part else None
            return page_list_person(conn, test, message, error, kept) if part else page_test(conn, test, query, message, error, kept)
        return None
    finally:
        conn.close()


def action_save_offer(conn, form: dict) -> tuple[str, str]:
    offer = _number(form.get("offer"))
    earlier = json.loads(x.versions(conn, offer)[-1]["scenarios"] or "{}") if offer and x.offer(conn, offer) else {}
    before = len(x.versions(conn, offer)) if offer else 0
    fields = read_offer(conn, form, earlier)
    if not offer:
        fields["finding_id"] = _number(form.get("finding"))
    saved = x.version(conn, x.save_offer(conn, form.get("request", ""), fields, offer))
    made_new = offer and len(x.versions(conn, offer)) > before
    return (f"Saved as version {saved['revision']}. The earlier one stays as it was tested." if made_new else "Saved.",
            f"offer/{saved['offer_id']}{'/test' if form.get('then') == 'test' else ''}")


def action_archive_offer(conn, form: dict) -> tuple[str, str]:
    key, away = _number(form.get("offer")) or 0, bool(form.get("archived"))
    x.archive_offer(conn, key, away)
    return ("Put away. You find it at the bottom of this page.", "experiments") if away else ("It is back in the list.", f"offer/{key}")


def action_save_test(conn, form: dict) -> tuple[str, str]:
    start = form.get("then") == "start"
    plan = {**{k: form.get(k) for k in ("question", "next_action", "go", "stop")}, "started_on": x.read_day(form.get("started_on"), "the start"),
            "review_on": x.read_day(form.get("review_on"), "the day you look back"), "limit_minutes": x.read_hours(form.get("limit_hours"), "the hours"),
            "limit_cents": x.read_money(form.get("limit_money"), "the most you want to spend"), "target_cents": x.read_money(form.get("target"), "what an hour should earn")}
    key = x.save_experiment(conn, form.get("request", ""), _number(form.get("version")) or 0, plan, start, bool(form.get("second")), _number(form.get("experiment")))
    return "The test has started. Write down everything you do for it, also what leads to nothing." if start else "The plan is saved. Nothing has started yet.", f"experiment/{key}"


def action_take_version(conn, form: dict) -> tuple[str, str]:
    key, wanted = _number(form.get("experiment")) or 0, _number(form.get("version")) or 0
    x.take_version(conn, key, wanted)
    return f"This plan is now for version {x.version(conn, wanted)['revision']}.", f"experiment/{key}"


def action_archive_test(conn, form: dict) -> tuple[str, str]:
    x.archive_draft(conn, _number(form.get("experiment")) or 0)
    return "The plan is put away.", "experiments"


def action_next(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("experiment")) or 0
    x.set_next(conn, key, form.get("next_action", ""), x.read_day(form.get("review_on"), "the day you look back"))
    return "Saved.", f"experiment/{key}"


def action_review(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("experiment")) or 0
    x.begin_review(conn, key)
    return "Time to look back. Check that everything is written down, and decide.", f"experiment/{key}"


def action_continue(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("experiment")) or 0
    x.go_on(conn, key, x.read_day(form.get("review_on"), "the day you look back"), bool(form.get("second")))
    return "The test goes on.", f"experiment/{key}"


def action_close(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("experiment")) or 0
    x.close(conn, key, form.get("decision", ""), form.get("reason", ""), form.get("obstacle"))
    return "The test is closed.", f"experiment/{key}"


def action_reopen(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("experiment")) or 0
    x.reopen(conn, key)
    return "The test is in review again.", f"experiment/{key}"


def action_add_person(conn, form: dict) -> tuple[str, str]:
    key, label, known = _number(form.get("experiment")) or 0, form.get("label", "").strip(), form.get("known", "")
    if label and known:
        raise x.Refused("Choose someone from the list or write a new label, not both.")
    x.add_prospect(conn, form.get("request", ""), key, known or label, form.get("role", ""), form.get("channel", ""), form.get("note", ""), known=bool(known))
    return "On the list.", f"experiment/{key}"


def action_edit_person(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("contact")) or 0
    x.edit_prospect(conn, key, form.get("label", ""), form.get("role", ""), form.get("channel", ""), form.get("note", ""), same=bool(form.get("same")))
    return "Saved.", f"contact/{key}"


def action_correct(conn, form: dict) -> tuple[str, str]:
    key = _number(form.get("entry")) or 0
    line = x.chain(conn, key)
    if not line or family(x.real_kind(line)) not in FIELDS:
        raise x.Refused("This entry can’t be corrected.")
    kind = family(x.real_kind(line))
    given = read_entry(form, kind)
    if "who" in FIELDS[kind] and kind != "order":
        given["prospect"] = _number(form.get("who"))
    given["kind"] = form.get("payment") if kind == "payment" else "conversation" if kind == "conversation" else None
    made = x.entry(conn, x.correct(conn, form.get("request", ""), key, **given))
    return f"Corrected: {x.in_words(made)}.", f"experiment/{made['experiment_id']}"


def action_withdraw(conn, form: dict) -> tuple[str, str]:
    made = x.entry(conn, x.withdraw(conn, form.get("request", ""), _number(form.get("entry")) or 0, form.get("note", "")))
    return "Withdrawn. It no longer counts.", f"experiment/{made['experiment_id']}"


ACTIONS = {
    "/offers/save": action_save_offer, "/offers/archive": action_archive_offer, "/experiments/save": action_save_test, "/experiments/archive": action_archive_test,
    "/experiments/version": action_take_version,
    "/experiments/next": action_next, "/experiments/review": action_review, "/experiments/continue": action_continue, "/experiments/close": action_close,
    "/experiments/reopen": action_reopen, "/prospects/add": action_add_person, "/prospects/edit": action_edit_person, "/entries/add": action_log,
    "/entries/correct": action_correct, "/entries/withdraw": action_withdraw,
}


def signed(form: dict) -> dict:
    """The form with a checksum of its contents added to its request id, so that sending it twice can be told from going
    back and changing something. Which button was pressed makes no difference."""
    contents = json.dumps(sorted((k, v) for k, v in form.items() if k not in ("request", "back", "then")))
    return {**form, "request": f"{form.get('request', '')}.{hashlib.sha256(contents.encode()).hexdigest()[:16]}"}


def handle(path: str, form: dict, session: str) -> tuple[str, str, str]:
    """Do what a form asks. Returns a message, an error and the page to go to, like the other actions in web.py."""
    conn = evolver.db()
    try:
        message, target = ACTIONS[path](conn, signed(form))
        return message, "", target
    except x.Refused as refused:
        back = form.get("back", "")
        _kept[session] = Kept(path.lstrip("/"), form, refused.asks, str(refused))
        return "", str(refused), f"{back if re.fullmatch(r'[a-z0-9/?=&]*', back) else 'experiments'}#sent"
    finally:
        conn.close()
