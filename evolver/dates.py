"""When was a quote written? A post from years ago shows that a need existed, not that it still does.

Only the year matters. It comes from the date nearest above the quote on its page (forums put the date over each
post), from the post's number on Reddit, which cannot be opened from here, from the address of an article, or else from
the date the search service gives for the page. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata

OLD_AFTER = 3  # years: an older quote counts for less

_MONTHS = {start: number for number, starts in enumerate((
    "jan gen ene", "feb fev fév", "mar mrt mär maa", "apr avr abr", "may mei mai mag", "jun jui giu", "jul lug",
    "aug aoû aou ago", "sep set", "oct okt ott out", "nov", "dec déc dez dic"), 1) for start in starts.split()}
_WORD = r"([^\W\d_]{3,10})"
_YEAR = r"(20[0-3]\d)"
_DATES = [  # the year, and the month where it is a word or could be a day
    (re.compile(rf"(?<![\d./-]){_YEAR}[-/.](\d{{1,2}})[-/.]\d{{1,2}}(?!\d)"), 1, 2),
    (re.compile(rf"(?<![\d./-])(\d{{1,2}})[./-](\d{{1,2}})[./-]{_YEAR}(?!\d)"), 3, None),
    (re.compile(rf"\b\d{{1,2}}(?:\.|º|er|e|st|nd|rd|th)?\s+(?:de\s+|of\s+)?{_WORD}\.?,?\s+(?:de\s+|del\s+)?{_YEAR}\b"), 2, 1),
    (re.compile(rf"\b{_WORD}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+{_YEAR}\b"), 2, 1),
    (re.compile(r"(?<![\d./-])(\d{1,2})([./-])(\d{1,2})\2([0-3]\d)(?![\d./-])"), 4, None),
]
_UNITS = {
    365: r"years?|yrs?|jaar|jaren|jahre?n?|ans?|años?|anos?|anni|anno",
    30: r"months?|maand(?:en)?|monate?n?|mois|mes|meses|mês|mesi|mese",
    7: r"weeks?|weken|wochen?|semaines?|semanas?|settiman[ae]",
    1: r"days?|dag(?:en)?|tage?n?|jours?|d[ií]as?|giorn[io]",
    0: r"hours?|hrs?|uur|uren|stunden?|heures?|horas?|or[ae]|min(?:ut\w*|s)?",
}
_COUNT = r"(\d{1,3}|an?|one|een|eine?[mnr]?|une?|una|uno|uma?)"
_UNIT = "|".join(f"(?P<u{days}>{words})" for days, words in _UNITS.items())
_AGO = [re.compile(rf"\b{_COUNT}\+?\s*(?:{_UNIT})\s+(?:ago|geleden|fa)\b", re.I),
        re.compile(rf"\b(?:vor|il y a|hace|h[áa])\s+{_COUNT}\s*(?:{_UNIT})\b", re.I)]
_AGO_LINE = 80  # "3 years ago" in a longer line (or part of one, between | or ·) is someone telling a story, not the date of the post
_SHORT = re.compile(r"^(\d{1,2})(y|mo|w|d|h)(?:Follow)?$", re.M)  # "3y" under a name
_SHORT_DAYS = {"y": 365, "mo": 30, "w": 7, "d": 1, "h": 0}
_IN_ADDRESS = re.compile(r"/(20[0-3]\d)[/-](?:0?[1-9]|1[0-2])(?:[/-]|$)")  # of an article: /2026/11/16/title
# A date after one of these words is not when the post was written: when its author joined, a company's founding, ...
_NOT_THE_POST = re.compile(
    r"regist|joined|member since|lid geworden|lid sinds|lid:|aangemeld|geregistreerd|beigetreten|mitglied|dabei seit|inscri|membre|"
    r"iscritto|miembro|membro|since|sinds|\bseit\b|depuis|desde|copyright|©|founded|opgericht|gegründet|last seen|last active|"
    r"last visit|laatst online|geboren|\bborn\b|currently|het is nu|aktuelle", re.I)


def _find_dates(text: str, today: dt.date) -> list[tuple[int, int]]:
    """(position, year) of every date on the page that can be the date of a post."""
    found = []
    for pattern, year_group, month_group in _DATES:
        for m in pattern.finditer(text):
            year = int(m[year_group])
            year += 2000 if year < 100 else 0
            if month_group is None:
                first, second = int(m[1]), int(m[year_group - 1])
                american = year_group == 3 or m[2] == "/"  # 12-15-20 is a range, 12/15/20 a date
                months = [second] if 1 <= first <= 31 else []
                months += [first] if american and 1 <= second <= 31 else []
            else:
                month = m[month_group].lower()
                months = [int(month) if month.isdigit() else _MONTHS.get(month[:3], 0)]
            months = [n for n in months if 1 <= n <= 12 and (year, n) <= (today.year, today.month)]  # a deadline is no post
            if months and year >= 2003 and not _NOT_THE_POST.search(text[max(0, m.start() - 45):m.start()]):
                found.append((m.start(), year))
    for pattern in _AGO:
        for m in pattern.finditer(text):
            before = re.split(r"[\n|·•]", text[max(0, m.start() - _AGO_LINE - 1):m.start()])[-1]
            after = re.split(r"[\n|·•]", text[m.end():m.end() + _AGO_LINE + 1])[0]
            if len(before) + len(m[0]) + len(after) <= _AGO_LINE and not _NOT_THE_POST.search(text[max(0, m.start() - 45):m.start()]):
                count = int(m[1]) if m[1].isdigit() else 1
                days = next(d for d in _UNITS if m[f"u{d}"])
                found.append((m.start(), max(2003, (today - dt.timedelta(days=count * days)).year)))
    found += [(m.start(), max(2003, (today - dt.timedelta(days=int(m[1]) * _SHORT_DAYS[m[2]])).year)) for m in _SHORT.finditer(text)]
    return sorted(found)


class PageDates:
    """The dates on a page and the places of its quotes between them."""

    def __init__(self, text: str, today: dt.date | None = None):
        self.text = text
        self.found = _find_dates(text, today or dt.date.today())
        self._letters: str | None = None
        self._where: list[int] = []

    def _place(self, quote: str) -> int:
        """Where the quote starts, ignoring case, spacing and punctuation; -1 if it is not there."""
        if self._letters is None:
            letters = []
            for i, ch in enumerate(self.text):
                for c in unicodedata.normalize("NFKC", ch).lower():
                    if c.isalnum():
                        letters.append(c)
                        self._where.append(i)
            self._letters = "".join(letters)
        wanted = "".join(c for c in unicodedata.normalize("NFKC", quote).lower() if c.isalnum())[:60]
        at = self._letters.find(wanted) if wanted else -1
        return self._where[at] if at >= 0 else -1

    def year(self, quote: str, article: int | None = None) -> int | None:
        """The year of the nearest date above the quote, or else of the article, or else of the first date below it."""
        place = self._place(quote) if self.found else -1
        if place < 0:
            return article
        above = [year for at, year in self.found if at <= place + len(quote)]
        return above[-1] if above else article or self.found[0][1]


# Reddit numbers its posts in order, so the number tells the date (pairs seen in search results).
_REDDIT = [(int(post, 36), dt.date.fromisoformat(day).toordinal()) for post, day in (
    ("hzalc", "2011-06-14"), ("uwwsa", "2012-06-11"), ("17fqfk", "2013-01-28"), ("1u45df", "2013-12-31"), ("1zir79", "2014-03-04"),
    ("4dhlrj", "2016-04-05"), ("5oxbec", "2017-01-19"), ("7ej8u2", "2017-11-21"), ("acu5xc", "2019-01-05"), ("e9dg2o", "2019-12-11"),
    ("l17yk2", "2021-01-20"), ("r1jre9", "2021-11-25"), ("sgxsyo", "2022-01-31"), ("z90or5", "2022-11-30"), ("145jsi4", "2023-06-09"),
    ("1886aaj", "2023-12-01"), ("197hohp", "2024-01-15"), ("1hm1plb", "2024-12-25"), ("1isg2mr", "2025-02-18"), ("1q14wi9", "2026-01-01"),
    ("1x1oo5e", "2026-10-09"))]


def reddit_year(url: str, today: dt.date | None = None) -> int | None:
    m = re.search(r"(?:reddit\.com/(?:r|user)/[^/]+/comments|redd\.it)/([a-z0-9]{5,8})(?:[/?#]|$)", url, re.I)
    if not m:
        return None
    number = int(m[1].lower(), 36)
    i = next((i for i, (known, _) in enumerate(_REDDIT[1:], 1) if number <= known), len(_REDDIT) - 1)
    (a, day_a), (b, day_b) = _REDDIT[i - 1], _REDDIT[i]
    day = day_a + (number - a) * (day_b - day_a) // (b - a)
    first, last = dt.date(2006, 1, 1).toordinal(), (today or dt.date.today()).toordinal()
    return dt.date.fromordinal(min(last, max(first, day))).year


def year_written(url: str, quote: str, page: PageDates | None = None, published: str = "") -> int | None:
    """The year a quote was written, or None if nothing tells."""
    address = _IN_ADDRESS.search(url)
    article = int(address[1]) if address and 2003 <= int(address[1]) <= dt.date.today().year else None
    return (reddit_year(url) or (page.year(quote, article) if page else article)
            or (int(published[:4]) if re.match(r"20[0-3]\d-\d\d", published or "") else None))


def is_old(year: int | None, today: dt.date | None = None) -> bool:
    return bool(year) and year < (today or dt.date.today()).year - OLD_AFTER
