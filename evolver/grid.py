"""The niche grid: industries × customer types × regions, plus source types to start from.

Exploration briefs are generated here, without a model: each takes the least-explored cell(s) of the
grid, so the search keeps spreading out instead of circling the judge's favourite niches. The elite
pool keeps a few of the best ideas per industry × customer cell (MAP-Elites), so many niches survive at once.
The lists are edited on the settings page.
"""

from __future__ import annotations

import random
import re
from collections import Counter

DEFAULT_GRID = {
    "industries": [
        "Healthcare and therapy practices",
        "Legal services",
        "Accounting, tax and bookkeeping",
        "Real estate and property management",
        "Construction and skilled trades",
        "Hospitality and short-term rentals",
        "Restaurants, cafés and food production",
        "Retail and e-commerce",
        "Education, tutoring and training",
        "Logistics, transport and delivery",
        "Manufacturing and workshops",
        "Agriculture and farming",
        "Beauty, wellness and personal care",
        "Fitness, sports and coaching",
        "Events, weddings and venues",
        "Creative work, media and marketing",
        "Software, IT and web services",
        "Recruiting, HR and staffing",
        "Nonprofits, clubs and associations",
        "Household admin, personal finance and paperwork",
    ],
    "customers": [
        "Solo freelancers and consultants",
        "Small business owners (1–10 staff)",
        "Professional practices (clinics, law and accounting firms)",
        "Local service businesses (trades, salons, studios)",
        "Online sellers and creators",
        "Teams inside mid-size companies",
        "Consumers and households",
        "Immigrants and expats",
    ],
    "regions": [
        "Global, in English",
        "United States",
        "United Kingdom and Ireland",
        "Germany, Austria and Switzerland (search in German)",
        "Spain and Latin America (search in Spanish)",
        "Portugal and Brazil (search in Portuguese)",
        "France and Belgium (search in French)",
    ],
    "sources": [
        "industry forums and community boards",
        "Hacker News comments",
        "Q&A sites and help communities",
        "complaints about the software and services these people use (vendor help forums, readable review sites)",
        "freelance and job boards (what people pay others to do)",
        "local-language forums and community sites",
    ],
}

GRID_KEYS = ("industries", "customers", "regions", "sources")
OTHER = "other"


def normalize(grid: dict | None) -> dict:
    """Fill missing lists from the defaults and drop empty or duplicate lines."""
    out = {}
    for key in GRID_KEYS:
        values = (grid or {}).get(key) or DEFAULT_GRID[key]
        seen, clean = set(), []
        for v in values:
            v = " ".join(str(v).split())
            if v and v.lower() not in seen:
                seen.add(v.lower())
                clean.append(v)
        out[key] = clean or list(DEFAULT_GRID[key])
    return out


def match_label(value, options: list[str]) -> str:
    """Map a label the judge wrote to one of the options (case-insensitive), else 'other'."""
    v = " ".join(str(value or "").split()).lower()
    for option in options:
        if option.lower() == v:
            return option
    for option in options:  # tolerate a shortened label such as "Legal services" for a longer one
        if v and (option.lower().startswith(v) or v.startswith(option.lower())):
            return option
    return OTHER


_TECH = re.compile(r"software|\bIT\b|\bweb\b|online|creator|freelanc|mid-size|startup|developer|e-commerce", re.I)
_OTHER_LANGUAGE = re.compile(r"search in (?!english)", re.I)


def hn_fits(industry: str | None, customer: str | None, region: str | None) -> bool:
    """Hacker News only has something to say about tech-minded, English-speaking customers."""
    return not _OTHER_LANGUAGE.search(region or "") and bool(_TECH.search(f"{industry or ''} | {customer or ''}"))


def _source_fits(source: str, industry: str, customer: str, region: str) -> bool:
    if "hacker news" in source.lower():
        return hn_fits(industry, customer, region)
    if "local-language" in source.lower():
        return bool(_OTHER_LANGUAGE.search(region))
    return True


def pick_cells(grid: dict, explored: Counter, n: int, rng: random.Random | None = None) -> list[tuple[str, str, str, str]]:
    """Choose n (industry, customer, region, source) cells, least explored first.

    `explored` counts earlier briefs per (industry, customer, region). Within one generation the picks
    also spread across industries, customer types and regions, so a batch is never ten variations of one row.
    """
    rng = rng or random.Random()
    industries, customers, regions, sources = (grid[k] for k in GRID_KEYS)
    cells = [(i, c, r) for i in industries for c in customers for r in regions]
    used_i, used_c, used_r, used_s = Counter(), Counter(), Counter(), Counter()
    picks: list[tuple[str, str, str, str]] = []
    taken: set = set()
    for _ in range(n):
        best, best_key = None, None
        for cell in rng.sample(cells, len(cells)):  # random order breaks ties
            if cell in taken and len(taken) < len(cells):
                continue
            i, c, r = cell
            key = (explored[cell], used_i[i] + used_c[c] + used_r[r])
            if best_key is None or key < best_key:
                best, best_key = cell, key
                if key == (0, 0):
                    break
        i, c, r = best
        source = min([s for s in sources if _source_fits(s, i, c, r)] or sources, key=lambda s: (used_s[s], rng.random()))
        taken.add(best)
        used_i[i] += 1
        used_c[c] += 1
        used_r[r] += 1
        used_s[source] += 1
        picks.append((i, c, r, source))
    return picks


# Job boards whose listings can be read without logging in, by the language of the region.
JOB_BOARDS = {
    "english": ["https://www.freelancer.com/jobs/<skill>/ (e.g. data-entry, excel, bookkeeping)",
                "site:peopleperhour.com/freelance-jobs"],
    "dutch": ["https://www.hoofdkraan.nl/opdrachten", "https://www.freelance.nl/opdrachten", "site:freelancer.nl/opdrachten"],
    "german": ["https://www.freelancer.de/jobs/<skill>/ (e.g. excel, data-entry)", "https://www.freelancermap.de"],
    "spanish": ["https://www.freelancer.es/jobs/<skill>/ (e.g. excel, data-entry)", "site:workana.com/job"],
    "portuguese": ["https://www.99freelas.com.br/projects?q=<keywords>", "site:workana.com/job"],
    "french": ["https://www.codeur.com/projects", "site:codeur.com/projects", "https://www.404works.com/fr/projects"],
}
# Where people talk, for languages in which workers don't find the good places by themselves.
FORUMS = {
    "dutch": "Good places: `site:higherlevel.nl` (entrepreneurs), and Dutch Reddit through search (r/ondernemen, r/geldzaken, "
             "r/thenetherlands, r/nederlands; expats write in English in r/Netherlands and r/Amsterdam). ",
}
_PRIVATE_CUSTOMER = re.compile(r"consumer|household|immigrant|expat", re.I)


def language(region: str | None) -> str:
    m = re.search(r"search in (\w+)", region or "", re.I)
    return m.group(1).lower() if m else "english"


def pick_with_home(grid: dict, explored: Counter, n: int, home_share: float) -> list[tuple[str, str, str, str]]:
    """pick_cells, with a fixed share of the picks for the first region in the list (0: all regions alike)."""
    regions = grid["regions"]
    home = round(n * home_share) if len(regions) > 1 else 0
    if not home:
        return pick_cells(grid, explored, n)
    picks = (pick_cells({**grid, "regions": regions[:1]}, explored, home)
             + pick_cells({**grid, "regions": regions[1:]}, explored, n - home))
    random.shuffle(picks)  # the first ones start from job boards: that should not be the home region only
    return picks


def jobs_fit(customer: str) -> bool:
    """Businesses post paid jobs; private people rarely do."""
    return not _PRIVATE_CUSTOMER.search(customer)


def jobs_brief(industry: str, customer: str, region: str, focus: str) -> str:
    boards = JOB_BOARDS.get(language(region), JOB_BOARDS["english"])
    return (
        f"Start from money: find work that {customer.lower()} in {industry.lower()} already pay others to do again and "
        f"again, in this market: {region}. First read job boards, opening listing pages directly with `fetch` "
        f"and searching the `site:` ones: "
        f"{'; '.join(boards)}. Look for the same kind of task posted by at least two or three different clients, and "
        f"quote the posts with their budgets. Prefer specific, repetitive work over one-off projects such as 'build "
        f"a website'. {FORUMS.get(language(region), '')}Then search forums for the pain behind that work: why they pay for it, what went wrong with "
        f"freelancers or software. What counts as a good opportunity: {focus}"
    )


def explore_brief(industry: str, customer: str, region: str, source: str, focus: str) -> str:
    return (
        f"Find unmet demand among {customer.lower()} in {industry.lower()}, in this market: {region}. "
        f"Start with {source}, then follow the trail to other readable sources. {FORUMS.get(language(region), '')}Look for people describing a "
        f"recurring problem, a task they hate or pay someone else to do, a costly workaround, or a request for a "
        f"service or tool that does not seem to exist. What counts as a good opportunity: {focus}"
    )
