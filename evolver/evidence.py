"""What each quote proves. A complaint, a seller's price, a budget and a purchase are different things, and only some of
them say that anyone pays.

Two steps, kept apart:
  - Triage (here, on the small worker model) looks at every verified quote once: what it shows, who speaks, what kind of
    money it is about, how much, and whether it comes from a buyer the dossier knows already. It never changes a score.
  - The dossier review (evolver.review_dossiers, on Opus) weighs quotes in the score. Triage tells it which ones can't
    wait: evidence that could overturn an idea, signs of a purchase, and quotes the person wants checked again.

What a model says about a quote is checked in code. An amount that is not in the quote becomes unknown, a seller can't be
a buyer, and the same text on several pages is one buyer.

A quote that seems to rule an idea out puts the idea on hold until a review settles it: see `on_hold`.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

import evolver
from jsonfix import extract_json

IN_DOSSIER = ("need", "payment", "gap", "against")  # the headings of a dossier
SHOWN = (*IN_DOSSIER, "new")  # the quotes that the pages show: filed, or waiting for a review
SPEAKERS = ("customer", "seller", "intermediary", "other", "unknown")
# What kind of money a quote is about. Deposits and sales are not in the list: those come from the person's own experiments.
KINDS = ("complaint", "would_pay", "list_price", "vacancy", "budget", "purchase", "unknown")
UNITS = ("hour", "day", "week", "month", "year", "project", "item", "unknown")

_FACTS = ("suggests", "serious", "speaker", "kind", "task", "market", "amount_from", "amount_to", "currency", "unit", "dated", "who")
CARRIED = ("who", "triage", "tries", *_FACTS[:-1], "party", "party_sure")  # what goes along when a quote moves to a rewritten idea

TRIAGE_CALLS = 6           # calls per generation at most; what doesn't fit waits for the next one
TRIAGE_QUOTES = 40         # quotes per call
RETRY_QUOTES = 10          # the same for quotes that failed before, so that one bad quote doesn't take many along
TRIES = 3                  # after so many failed attempts a quote is left as it is
KNOWN_QUOTES = 25          # quotes already in the dossier that triage sees, to recognise a buyer
PRIORITY_IDEAS = 8         # ideas per generation that are reviewed because of what triage saw: one call
LEFT_OUT = 2               # a review may skip a new quote so many times; then it is put aside
SAME_TEXT = 30             # letters and digits that two quotes must share to be copies of one text
RUBRIC_VERSION = 2         # goes up when the scale of the scores changes (generations.rubric): averages can't be compared across it

TRIAGE_SYSTEM = (Path(__file__).parent / "prompts" / "triage.md").read_text()


# --- amounts, currencies and dates ---------------------------------------------------------------------

_NUMBER = re.compile(r"""
    (?<!\d)(?<!\d[.,])
    (?P<digits> \d{1,3}(?:[ '’]\d{3})+(?:[.,]\d{1,2})? | \d+(?:[.,]\d+)* )
    (?![\d%]) (?!\s*(?:%|percent|procent|prozent|pour[ ]?cent))
    (?: (?: (?P<thousand> \s?k | \s(?:thousand|duizend|tausend|mille|mila|mil) )
          | (?P<million> \s?(?:mln|mio|millions?|miljoen|millionen|mill[oó]n(?:es)?|milh[oõã][eo]s?|milion[ei]) )
          | (?P<vague> \s?(?:m|bn|mrd|billions?|miljard|milliarden?) )
        ) (?![^\W\d_]) )?""", re.I | re.X)


def _value(digits: str) -> float | None:
    """'1.250' and '1,250' are 1250, '1.250,50' is 1250.5, '12,5' is 12.5, '0.055' is 0.055."""
    digits = re.sub(r"[ '’]", "", digits)
    parts = re.split(r"[.,]", digits)
    if len(parts) == 1:
        return float(digits)
    separators = re.findall(r"[.,]", digits)
    last, grouped = parts[-1], all(len(p) == 3 for p in parts[1:-1]) and 1 <= len(parts[0]) <= 3
    if len(set(separators)) == 1 and len(last) == 3 and grouped and parts[0].strip("0"):
        return float("".join(parts))
    if len(separators) > 1 and (separators.count(separators[-1]) > 1 or not grouped):
        return None  # a date or a version number
    return float("".join(parts[:-1]) + "." + last)


def _numbers(text: str) -> list[tuple[int, int, float]]:
    """(start, end, value) of each number in the text, whatever its separators; percentages are left out."""
    found = []
    for m in _NUMBER.finditer(text):
        value = _value(m["digits"])
        if value is None or m["vague"]:  # "5m" can be five million or five metres
            continue
        # In "€2-3k" the first number is in thousands too.
        if m["thousand"] or re.match(r"\s?[-–]\s?\d+(?:[.,]\d)?\s?k(?![^\W\d_])", text[m.end():], re.I):
            value *= 1000
        elif m["million"]:
            value *= 1_000_000
        found.append((m.start(), m.end(), round(value, 4)))
    return found


def numbers(text: str) -> set[float]:
    return {value for _, _, value in _numbers(unicodedata.normalize("NFKC", text))}


_DOLLAR = r"(?:us|aus?|ca?|nz|sg?|hk)?\$|dollars?"
# ISO code -> how a text shows it. A plain "$" fits every dollar.
_CURRENCIES = {
    "EUR": r"€|eur(?:os?)?", "GBP": r"£|pounds?|quid|ponden|pfund", "USD": _DOLLAR, "AUD": _DOLLAR, "CAD": _DOLLAR, "NZD": _DOLLAR,
    "SGD": _DOLLAR, "HKD": _DOLLAR, "CHF": r"sfr|fr\.|franken|francs?", "SEK": r"kr|kronor", "NOK": r"kr|kroner", "DKK": r"kr|kroner",
    "PLN": r"zł|zl|złotych", "CZK": r"kč|korun", "HUF": r"ft|forint", "RON": r"lei", "BGN": r"лв|leva", "BRL": r"r\$|reais",
    "INR": r"₹|rs\.?|rupees?", "TRY": r"₺|tl", "JPY": r"¥|yen", "CNY": r"¥|yuan|rmb", "UAH": r"₴", "RUB": r"₽", "ZAR": r"r(?=\s?\d)|rand",
}
_LETTER = r"[^\W\d_]"


def _marks(code: str) -> re.Pattern:
    written = code.lower() if code in _CURRENCIES and code != "TRY" else f"(?-i:{code})"  # "try" and "all" are words too
    shown = "|".join(filter(None, [_CURRENCIES.get(code), written]))
    return re.compile(rf"(?<!{_LETTER})(?:{shown})(?!{_LETTER})", re.I)


_ANY_CURRENCY = re.compile("|".join(_marks(code).pattern for code in _CURRENCIES), re.I)


def money(text: str) -> set[float]:
    """The amounts of money in a text: numbers with a currency next to them, and both ends of a range that has one."""
    text = unicodedata.normalize("NFKC", text)
    found, marks = _numbers(text), [(m.start(), m.end()) for m in _ANY_CURRENCY.finditer(text)]
    beside = [any(text[b:start].strip() == "" and b <= start or text[end:a].strip() == "" and end <= a for a, b in marks)
              for start, end, _ in found]
    for i in range(1, len(found)):
        before, between = text[:found[i - 1][0]], _ANY_CURRENCY.sub("", text[found[i - 1][1]:found[i][0]])
        joined = re.fullmatch(r"\s*(?:[-–—]|to|tot|bis)\s*", between) or (
            re.fullmatch(r"\s*(?:and|en|und)\s*", between) and re.search(r"(?:between|tussen|zwischen)\W*$", _ANY_CURRENCY.sub("", before), re.I))
        if joined and (beside[i] or beside[i - 1]) and not (2000 <= found[i][2] < 2040 and not beside[i]):
            beside[i] = beside[i - 1] = True
    return {value for (_, _, value), is_money in zip(found, beside) if is_money}


def _amount(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        given = numbers(value)
        return given.pop() if len(given) == 1 else None
    return round(float(value), 4) if isinstance(value, (int, float)) and 0 < value < 1e9 else None


def _price(result: dict, quote: str) -> dict:
    """The amount as the quote has it, or nothing at all: a price that is not in the quote is not a price."""
    low, high = _amount(result.get("amount_from")), _amount(result.get("amount_to"))
    given = [v for v in (low, high) if v is not None]
    nothing = {"amount_from": None, "amount_to": None, "currency": None, "unit": None}
    if not given or not set(given) <= numbers(quote) or len(given) == 2 and low > high:
        return nothing
    code = str(result.get("currency") or "").strip().upper()
    shown = re.fullmatch(r"[A-Z]{3}", code) and _marks(code).search(unicodedata.normalize("NFKC", quote))
    unit = result.get("unit")
    return {"amount_from": low, "amount_to": high, "currency": code if shown else None,
            "unit": unit if unit in UNITS and unit != "unknown" else None}


def _date(value, quote: str, year: int | None) -> str | None:
    """The date of what the quote tells, as YYYY, YYYY-MM or YYYY-MM-DD. Its year has to be in the quote or known from the page."""
    m = re.fullmatch(r"(20\d\d)(?:-(\d\d)(?:-(\d\d))?)?", str(value or "").strip())
    if not m or m[1] not in re.findall(r"20\d\d", quote) and int(m[1]) != (year or 0):
        return None
    try:
        day = dt.date(int(m[1]), int(m[2] or 1), int(m[3] or 1))
    except ValueError:
        return m[1] if int(m[1]) <= dt.date.today().year else None
    if day > dt.date.today():
        return None
    return m[0] if not m[3] or int(m[3]) in numbers(quote) or m[3] in quote else m[0][:7]


# --- what triage says about a quote --------------------------------------------------------------------

_NOTHING = {"", "unknown", "none", "null", "n/a", "not stated", "not known", "unclear"}


def _text(value, most: int = 120) -> str | None:
    text = " ".join(str(value or "").split())[:most]
    return None if text.lower().strip(".") in _NOTHING else text


def facts(result, row) -> dict | None:
    """The columns for one quote from the model's answer, with everything it can't know or got wrong left unknown. None if
    there is no usable answer."""
    if not isinstance(result, dict) or result.get("shows") not in (*IN_DOSSIER, "no"):
        return None
    quote = row["quote"] or ""
    speaker = result.get("speaker") if result.get("speaker") in SPEAKERS else "unknown"
    kind = result.get("kind") if result.get("kind") in KINDS else "unknown"
    price = _price(result, quote)
    if speaker == "seller" and kind in ("would_pay", "budget", "purchase"):  # only a customer can say that they pay
        kind = "unknown"
    if kind == "list_price" and not numbers(quote):
        kind = "unknown"
    return {"suggests": result["shows"], "serious": int(result.get("serious") is True and result["shows"] == "against"),
            "speaker": speaker, "kind": kind, "task": _text(result.get("task")), "market": _text(result.get("market"), 60),
            **price, "dated": _date(result.get("date"), quote, row["year"]), "who": _text(result.get("who")) or row["who"]}


# --- independent buyers ------------------------------------------------------------------------------------

def _copies(a: str, b: str) -> bool:
    """The same text on two pages, or a part of it. Short texts prove nothing: two sellers can both ask "€50 per hour"."""
    return min(len(a), len(b)) >= SAME_TEXT and (a in b or b in a)


def link_buyers(conn, idea: int, answers: dict[int, dict]) -> None:
    """Group the quotes of one idea by who is behind them: one buyer (or seller), one job, one incident. `party` is the
    lowest id in the group. Code goes first: copies of a text are one. Then the model's word: `same_as` another quote, or
    `different` from all others. `party_sure` is 0 where nobody knows whether it is someone new."""
    rows = {r["id"]: r for r in conn.execute("SELECT id, quote, party, party_sure FROM evidence WHERE idea=? ORDER BY id", (idea,))}
    texts = {i: evolver._squash(r["quote"] or "") for i, r in rows.items()}
    leader = {i: i for i in rows}

    def lead(i: int) -> int:
        while leader[i] != i:
            i = leader[i]
        return i

    def join(a: int, b: int) -> None:
        a, b = sorted((lead(a), lead(b)))
        leader[b] = a

    for i, r in rows.items():
        if r["party"] in rows and i not in answers:  # a new answer about a quote replaces the old one
            join(i, r["party"])
    ids = list(rows)
    for n, i in enumerate(ids):
        for j in ids[:n]:
            if lead(i) != lead(j) and _copies(texts[i], texts[j]):
                join(i, j)
    for i, answer in answers.items():
        same = answer.get("same_as")
        if isinstance(same, int) and same in rows and same != i:
            join(i, same)
    sure: dict[int, int] = {}
    for i, r in rows.items():
        said = answers[i].get("different") is True if i in answers else r["party_sure"]
        sure[lead(i)] = max(sure.get(lead(i), 0), int(bool(said)))
    conn.executemany("UPDATE evidence SET party=?, party_sure=? WHERE id=?",
                     [(lead(i), sure[lead(i)], i) for i, r in rows.items()
                      if i in answers or r["party"] is not None and (r["party"], r["party_sure"]) != (lead(i), sure[lead(i)])])


def regroup(conn, idea: int) -> None:
    """After quotes were copied to another idea: each group is called after its lowest id there."""
    groups: dict[int, list[int]] = {}
    for r in conn.execute("SELECT id, party FROM evidence WHERE idea=? AND party IS NOT NULL ORDER BY id", (idea,)):
        groups.setdefault(r["party"], []).append(r["id"])
    conn.executemany("UPDATE evidence SET party=? WHERE id=?", [(ids[0], i) for ids in groups.values() for i in ids])


def parties(rows, kind: str) -> tuple[list[int], list[int]]:
    """The buyers or sellers behind the filed quotes of one kind: those that are surely different ones, and those that may
    be someone counted already. The first of a kind always counts: there was nobody to compare it with."""
    sure = {r["party"] or r["id"]: r["party_sure"] for r in rows if r["verdict"] in IN_DOSSIER and r["kind"] == kind}
    found = sorted(sure)
    return [p for p in found if p == found[0] or sure[p]], [p for p in found if p != found[0] and not sure[p]]


def tally(rows) -> dict:
    """What a dossier holds, counted per buyer or seller and not per page. `rows` are quotes of one idea, those that wait
    (`new`) included. Each kind gives (how many for certain, how many more that may be someone already counted). Zero only
    means none if nothing waits and everything was sorted: with `waiting` or `unsorted`, it is not known."""
    filed = [r for r in rows if r["verdict"] in IN_DOSSIER]
    return {"pages": len({r["url"] for r in filed}), "quotes": len(filed), "unsorted": sum(r["kind"] is None for r in filed), "waiting": sum(r["verdict"] == "new" for r in rows),
            **{kind: tuple(map(len, parties(filed, kind))) for kind in KINDS}}


KIND_LABELS = {"purchase": "paid for outside work", "budget": "asks for outside work", "would_pay": "would pay", "list_price": "listed price",
               "vacancy": "job on the payroll", "complaint": "complaint"}
COUNTED = (("list_price", "listed price", "listed prices"), ("budget", "budget", "budgets"), ("purchase", "purchase", "purchases"))


def in_words(counts: dict, more: bool = True) -> str:
    """'2 listed prices, 1 budget, no purchases, 3 quotes not sorted yet, 1 quote waiting'; with `more`, also how many
    buyers or sellers could not be told apart. Nothing is called absent while no quote was sorted and filed."""
    open_ends = [f"{n} quote{'' if n == 1 else 's'} {what}" for n, what in ((counts["unsorted"], "not sorted yet"), (counts["waiting"], "waiting")) if n]
    if open_ends and counts["unsorted"] == counts["quotes"]:
        return ", ".join(open_ends)
    parts = []
    for kind, one, many in COUNTED:
        certain, unsure = counts[kind]
        parts.append(f"{certain or 'no'} {one if certain == 1 else many}"
                     + (f" ({unsure} more, perhaps from the same {'seller' if kind == 'list_price' else 'buyer'})" if unsure and more else ""))
    return ", ".join(parts + open_ends)


def summary(counts: dict, more: bool = True) -> str:
    """The same after the number of pages: '2 pages; 1 budget, …'. Without pages if no quote is filed yet."""
    pages = f"{counts['pages']} page{'' if counts['pages'] == 1 else 's'}; " if counts["quotes"] else ""
    return pages + in_words(counts, more)


def counts_of(conn, idea: int) -> dict:
    """`tally` for one idea."""
    return tally(conn.execute(f"SELECT * FROM evidence WHERE idea=? AND verdict IN {_SHOWN_SQL}", (idea,)).fetchall())


def price_text(row) -> str:
    """'EUR 900 per project', 'from EUR 40 per hour', '' if the amount is unknown."""
    low, high = row["amount_from"], row["amount_to"]
    if low is None and high is None:
        return ""
    low_text, high_text = (f"{v:,.2f}".removesuffix(".00") if v and v >= 1 else f"{v:g}" if v else "" for v in (low, high))
    amount = low_text if low == high else f"{low_text}–{high_text}" if low and high else f"from {low_text}" if low else f"up to {high_text}"
    words = amount.split(" ")
    words[-1] = f"{row['currency']} {words[-1]}" if row["currency"] else words[-1]
    unit = {"project": " per project", "item": " each"}.get(row["unit"], f" per {row['unit']}" if row["unit"] else "")
    return " ".join(words) + unit + ("" if row["currency"] else " (currency unknown)")


# --- triage --------------------------------------------------------------------------------------------

_SHOWN_SQL = "('" + "','".join(SHOWN) + "')"


def own(row) -> bool:
    """A quote that came with the idea itself. The judge weighed it when it scored the idea."""
    return row["source_finding"] == row["idea"]


def unweighed(row) -> bool:
    """No review has filed this quote yet. Before quotes were sorted, the program filed an idea's own quotes as `need`."""
    return row["weighed"] is None and (row["verdict"] == "new" or row["verdict"] == "need" and own(row))


def in_test(conn) -> set[int]:
    """Ideas that the person is trying out on real buyers."""
    return {r[0] for r in conn.execute("SELECT COALESCE(f.merged_into, f.id) FROM experiments x JOIN offer_versions v ON v.id=x.version_id"
                                       " JOIN offers o ON o.id=v.offer_id JOIN findings f ON f.id=o.finding_id"
                                       " WHERE x.status IN ('active', 'review')")}


def pending(conn, older: bool = False) -> list:
    """Quotes of ideas in the pool that still have to be sorted. New ones: what the person wants checked again, then
    the oldest. `older`: those from before quotes were sorted, for ideas in a test first, then marked ones, then the best."""
    if older:
        first = in_test(conn)
        rows = conn.execute(f"SELECT e.*, f.vote, f.score FROM evidence e JOIN findings f ON f.id=e.idea WHERE f.status='elite'"
                            f" AND e.triage IS NULL AND e.verdict IN {_SHOWN_SQL} ORDER BY f.score DESC, e.idea, e.id").fetchall()
        return sorted(rows, key=lambda r: (r["idea"] not in first, r["vote"] != 1))
    return conn.execute("SELECT e.* FROM evidence e JOIN findings f ON f.id=e.idea WHERE f.status='elite' AND e.triage='pending'"
                        " ORDER BY e.flagged IS NULL, e.tries, e.id").fetchall()


def next_batch(rows: list, asked: set[int], most: int = TRIAGE_QUOTES) -> dict[int, list]:
    """Idea -> quotes for one call. An idea's quotes stay together, so that the model can tell who is the same buyer."""
    waiting: dict[int, list] = {}
    for r in rows:
        if r["id"] not in asked:
            waiting.setdefault(r["idea"], []).append(r)
    batch: dict[int, list] = {}
    for idea, quotes in waiting.items():
        if not batch and quotes[0]["tries"]:
            most = min(most, RETRY_QUOTES)
        room = most - sum(map(len, batch.values()))
        if batch and len(quotes) > room:
            continue  # it comes first in the next call
        batch[idea] = quotes[:room]
    return batch


def triage_entry(conn, idea: int, quotes: list) -> dict:
    d = json.loads(conn.execute("SELECT data FROM findings WHERE id=?", (idea,)).fetchone()[0])
    asked = {r["id"] for r in quotes}
    known = [r for r in conn.execute(f"SELECT * FROM evidence WHERE idea=? AND verdict IN {_SHOWN_SQL} ORDER BY id", (idea,))
             if r["id"] not in asked][-KNOWN_QUOTES:]

    def quoted(r, most: int) -> dict:
        return {"id": r["id"], "url": r["url"], **({"year": r["year"]} if r["year"] else {}), "quote": r["quote"][:most]}
    out = {"idea": idea, **{k: d.get(k) for k in ("title", "customer", "pain", "service_idea")}}
    if known:
        out["known_quotes"] = [{**quoted(r, 200), **({"who": r["who"]} if r["who"] else {})} for r in known]
    out["quotes"] = [{**quoted(r, 700), **({"worker_says": r["who"]} if r["who"] else {})} for r in quotes]
    return out


def sort_batch(conn, batch: dict[int, list]) -> int:
    """One call: what each of these quotes shows. A quote without a usable answer stays pending, and is left alone after
    a few attempts. Returns how many were sorted."""
    prompt = f"## Ideas ({len(batch)})\n" + json.dumps([triage_entry(conn, idea, quotes) for idea, quotes in batch.items()],
                                                       ensure_ascii=False, indent=1)
    answers: dict = {}
    problem = None
    try:
        reply = extract_json(evolver.run_claude(conn, "triage", evolver.WORKER_MODEL, TRIAGE_SYSTEM, prompt, max_turns=1))
        answers = {r["id"]: r for r in reply.get("results") or [] if isinstance(r, dict) and isinstance(r.get("id"), int)}
    except (evolver.UsageLimit, evolver.ClaudeAuthError):
        raise  # nothing was asked, so nothing failed: these quotes wait
    except (evolver.ClaudeError, ValueError, TypeError) as e:
        problem = e
    done = 0
    with conn:
        for idea, quotes in batch.items():
            usable = {}
            for r in quotes:
                found = facts(answers.get(r["id"]), r)
                if found:
                    conn.execute(f"UPDATE evidence SET triage='done', tries=0, {', '.join(f'{k}=?' for k in _FACTS)} WHERE id=?",
                                 (*(found[k] for k in _FACTS), r["id"]))
                    usable[r["id"]] = answers[r["id"]]
                    file_own(conn, r, found["suggests"])
                    if found["serious"] and (unweighed(r) or r["flagged"]):
                        put_on_hold(conn, r, _text(answers[r["id"]].get("why"), 300))
                else:
                    missed(conn, r)
            link_buyers(conn, idea, usable)
            done += len(usable)
    if problem:
        raise evolver.ClaudeError(f"the quotes could not be sorted: {problem}")
    return done


def missed(conn, r) -> None:
    """A quote that triage gave no answer for. After the last attempt an idea's own quotes are filed without it, as the
    judge cited them or else as need, so that a failing model can't leave a dossier empty."""
    gave_up = r["tries"] + 1 >= TRIES
    conn.execute("UPDATE evidence SET tries=?, triage=? WHERE id=?", (r["tries"] + 1, "failed" if gave_up else "pending" if r["triage"] else None, r["id"]))
    if gave_up:
        file_own(conn, r, "need")


def file_own(conn, r, heading: str) -> None:
    """An idea's own quotes count from the start, because the judge weighed them: file them where the judge cited them, or
    else where triage puts them. One that seems to be about something else waits for a review."""
    heading = r["shows"] if r["verdict"] == "new" and r["shows"] in IN_DOSSIER else heading
    if own(r) and unweighed(r) and heading in IN_DOSSIER:
        conn.execute("UPDATE evidence SET verdict=? WHERE id=?", (heading, r["id"]))


def sort_new(conn, generation: int) -> None:
    """Sort this generation's new quotes, in a few calls at most. What doesn't fit or fails waits for the next generation."""
    asked: set[int] = set()
    done = failures = 0
    for _ in range(TRIAGE_CALLS):
        batch = next_batch(pending(conn), asked)
        if not batch or failures > 1:
            break
        asked |= {r["id"] for quotes in batch.values() for r in quotes}
        evolver.set_state("sorting quotes", f"generation {generation}: {len(pending(conn))} left")
        try:
            done += sort_batch(conn, batch)
            failures = 0
        except (evolver.UsageLimit, evolver.ClaudeAuthError):
            raise
        except evolver.ClaudeError as e:
            failures += 1
            evolver.log(f"  {e}; they get another turn in the next generation")
    if asked:
        evolver.log(f"gen {generation}: sorted {done} of {len(asked)} new quotes; {len(pending(conn))} wait")


def waiting(conn) -> list:
    """What to sort during the rest: new quotes that didn't fit in their generation, then those from before quotes were
    sorted. One that failed waits for the next generation, so that a bad hour doesn't use up its attempts."""
    return [*(r for r in pending(conn) if not r["tries"]), *pending(conn, older=True)]


def sort_waiting(conn, most: int, stop=lambda: False) -> int:
    """During the rest: sort at most so many of the waiting quotes. Scores stay as they are until an idea's next review.
    Returns how many were done."""
    asked: set[int] = set()
    done = failures = 0
    while len(asked) < most and failures < 2 and not stop():
        batch = next_batch(waiting(conn), asked, min(TRIAGE_QUOTES, most - len(asked)))
        if not batch:
            break
        asked |= {r["id"] for quotes in batch.values() for r in quotes}
        try:
            done += sort_batch(conn, batch)
            failures = 0
        except (evolver.UsageLimit, evolver.ClaudeAuthError):
            raise
        except evolver.ClaudeError as e:
            failures += 1
            evolver.log(f"  {e}; they get another turn in the next rest")
    return done


# --- holds ------------------------------------------------------------------------------------------------

def on_hold(finding) -> str | None:
    """Why this idea should not be recommended for now; None if nothing stands in the way. `finding` is a row of findings.
    An idea is put on hold by a quote that seems to rule it out, until a review settles it or the person lifts it."""
    return json.loads(finding["hold"])["why"] if finding["hold"] else None


def put_on_hold(conn, r, why: str | None) -> None:
    """Triage saw a quote that could rule the idea out. Not again over a quote the person already knew when they lifted it."""
    idea = conn.execute("SELECT hold, hold_lifted FROM findings WHERE id=?", (r["idea"],)).fetchone()
    if r["id"] <= (idea["hold_lifted"] or 0) and not r["flagged"]:
        return
    quotes = json.loads(idea["hold"])["quotes"] if idea["hold"] else []
    conn.execute("UPDATE findings SET hold=? WHERE id=?", (json.dumps(
        {"why": why or "A quote says that this is already solved, or that it can't be done.", "quotes": sorted({*quotes, r["id"]}),
         "by": "triage", "since": evolver.now_iso()}, ensure_ascii=False), r["idea"]))


def settle_hold(conn, idea: int, result: dict) -> None:
    """What a review says about a hold: null ends it, a reason with quotes filed against the idea keeps it (or starts one).
    Without a clear answer it stays, and gets one more review; after that only the person or new evidence changes it."""
    row = conn.execute("SELECT hold, hold_lifted FROM findings WHERE id=?", (idea,)).fetchone()
    hold, answer = json.loads(row["hold"] or "null"), result.get("hold", "")
    if answer is None:
        if hold:
            conn.execute("UPDATE findings SET hold=NULL WHERE id=?", (idea,))
        return
    why = _text(answer.get("why"), 300) if isinstance(answer, dict) else None
    cited = answer.get("quotes") if why else None
    against = {r[0] for r in conn.execute("SELECT id FROM evidence WHERE idea=? AND verdict='against'", (idea,))}
    quotes = sorted({i for i in cited if isinstance(i, int)} & against) if isinstance(cited, list) else []
    if quotes:
        if max(quotes) > (row["hold_lifted"] or 0):
            hold = {"why": why, "quotes": quotes, "by": "review", "since": (hold or {}).get("since") or evolver.now_iso()}
            conn.execute("UPDATE findings SET hold=? WHERE id=?", (json.dumps(hold, ensure_ascii=False), idea))
    elif hold and hold["by"] == "triage":
        hold["asked"] = hold.get("asked", 0) + 1
        if hold["asked"] >= LEFT_OUT:
            hold["by"] = "review"
        conn.execute("UPDATE findings SET hold=? WHERE id=?", (json.dumps(hold, ensure_ascii=False), idea))


def lift_hold(conn, idea: int) -> bool:
    """The person lifts a hold. The quotes known now can't bring it back; new ones can."""
    with conn:
        return bool(conn.execute("UPDATE findings SET hold=NULL, hold_lifted=(SELECT MAX(id) FROM evidence WHERE idea=findings.id)"
                                 " WHERE id=? AND hold IS NOT NULL", (idea,)).rowcount)


def flag(conn, quote: int) -> int | None:
    """The person wants this quote checked again: it is sorted once more, and then a review weighs it. Returns its idea."""
    with conn:
        row = conn.execute("SELECT e.id, e.idea FROM evidence e JOIN findings f ON f.id=e.idea WHERE e.id=? AND f.status='elite'"
                           f" AND e.verdict IN {_SHOWN_SQL}", (quote,)).fetchone()
        if row:
            conn.execute("UPDATE evidence SET flagged=COALESCE(flagged, ?), triage='pending', tries=0, left_out=0 WHERE id=?",
                         (evolver.now_iso(), quote))
    return row["idea"] if row else None


# --- what a review weighs ------------------------------------------------------------------------------------

def urgency(r) -> int | None:
    """Why this quote can't wait for its idea's next turn, 1 being the most urgent; None if it can."""
    if r["flagged"]:
        return 1
    if r["verdict"] != "new":
        return None
    if r["kind"] == "purchase":
        return 3
    shows = r["suggests"] if r["triage"] == "done" else r["shows"]  # never sorted: go by the worker who found it
    return 4 if shows == "against" and r["triage"] != "pending" else 5 if r["kind"] == "budget" else None


def priority(conn) -> list[int]:
    """Ideas that need a review whatever their score, their number of quotes or their rest, the most urgent first: a quote
    the person doubts, a hold, then signs of a purchase, a contradiction, a budget."""
    urgent: dict[int, tuple] = {r["id"]: (2, 0) for r in conn.execute("SELECT id, hold FROM findings WHERE status='elite' AND hold IS NOT NULL")
                                if json.loads(r["hold"])["by"] == "triage"}
    for r in conn.execute("SELECT e.* FROM evidence e JOIN findings f ON f.id=e.idea WHERE f.status='elite'"
                          " AND (e.verdict='new' OR e.flagged IS NOT NULL)"):
        level = urgency(r)
        if level:
            urgent[r["idea"]] = min(urgent.get(r["idea"], (9, 0)), (level, r["id"]))
    return sorted(urgent, key=urgent.get)


def described(r) -> dict:
    """What triage found out about a quote, for a prompt."""
    if r["kind"] is None:
        return {}
    out = {k: r[k] for k in ("speaker", "kind", "who") if r[k] and r[k] != "unknown"}
    if price_text(r):
        out["price"] = price_text(r)
    if r["party"] not in (None, r["id"]):
        out["same_buyer_or_seller_as"] = r["party"]
    return out


def left_out(conn, quotes) -> None:
    """Quotes that a review was asked about and didn't mention. They get another turn; after that, new ones are put aside,
    and ones the person wanted checked again stay where they are."""
    for i in quotes:
        conn.execute("UPDATE evidence SET left_out=left_out+1 WHERE id=?", (i,))
        conn.execute("UPDATE evidence SET verdict=CASE verdict WHEN 'new' THEN 'skipped' ELSE verdict END, flagged=NULL, left_out=0"
                     " WHERE id=? AND left_out >= ?", (i, LEFT_OUT))


def _checked_note(result: dict, note: str, cited: str, rows: dict) -> tuple[str, list[int]] | None:
    """A claim with the quotes it rests on. None if it can't be right: it has to cite quotes in the dossier, and every sum of
    money in it has to be in one of them."""
    text = " ".join(str(result.get(note) or "").split())[:500]
    if not text:
        return ("", []) if note in result else None
    ids = result.get(cited)
    ids = list(dict.fromkeys(i for i in ids if isinstance(i, int) and i in rows)) if isinstance(ids, list) else []
    return (text, ids) if ids and supported(text, [rows[i]["quote"] for i in ids]) == text else None


def checked_notes(before: dict, result: dict, rows: dict, generation: int) -> dict:
    """The notes of a dossier after a review. What they say about money and competitors needs quotes (`…_quotes`) that bear
    it out; if it has none, the note from an earlier review stays. `…_from` is the generation that wrote it. Notes without
    that are from before quotes were sorted: nobody checked them."""
    notes = {"missing": str(result.get("missing") or "")[:500]}
    for key, note, cited in (("payment", "payment_note", "payment_quotes"), ("competitors", "competitors", "competitor_quotes")):
        checked = _checked_note(result, note, cited, rows)
        if checked:
            notes.update({key: checked[0], f"{key}_quotes": checked[1], f"{key}_from": generation})
        else:
            notes.update({k: before[k] for k in (key, f"{key}_quotes", f"{key}_from") if k in before})
    return notes


def cited_quotes(verification: str, result: dict) -> str:
    """The judge's reading of a finding's own quotes, by number: which are about payment and which about a gap."""
    quotes = json.loads(verification or "[]")
    for heading in ("payment", "gap"):
        for n in result.get(heading) if isinstance(result.get(heading), list) else []:
            if isinstance(n, int) and 1 <= n <= len(quotes) and quotes[n - 1]["status"] == "verified":
                quotes[n - 1].setdefault("as", heading)
    return json.dumps(quotes, ensure_ascii=False)


def supported(claim: str, quotes: list[str]) -> str:
    """A claim about paying, or "unknown" if no quote is given for it or it names a sum of money that is in none of them."""
    return claim if claim and quotes and money(claim) <= set().union(*map(numbers, quotes)) else "unknown"


def backlog(conn) -> dict:
    """What still waits, for the dashboard: new quotes and older ones to sort, ideas to review, ideas on hold."""
    return {"new": len(pending(conn)), "older": len(pending(conn, older=True)), "reviews": len(priority(conn)),
            "held": conn.execute("SELECT COUNT(*) FROM findings WHERE status='elite' AND hold IS NOT NULL").fetchone()[0]}


def label(r) -> str:
    """A quote's heading and what is known about the money, for the digest: 'payment, listed price, EUR 900 per project'."""
    if r["kind"] is None:
        return f"{r['verdict']}, not sorted yet"
    return ", ".join(filter(None, (r["verdict"], KIND_LABELS.get(r["kind"]) if r["kind"] != "complaint" else "", price_text(r))))


def note_origin(finding, key: str) -> str:
    """A remark to put behind a note that the latest review did not write; empty if it did."""
    notes, history = json.loads(finding["dossier"] or "{}"), json.loads(finding["history"] or "[]")
    written = notes.get(f"{key}_from")
    if key == "missing" or not notes.get(key):
        return ""
    if written is None:
        return " (from before quotes were sorted, not checked against them yet)"
    return f" (from the review in generation {written}; newer evidence may say otherwise)" if history and history[-1][0] > written else ""
