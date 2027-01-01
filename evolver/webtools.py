"""Web tools for the worker agents: a minimal MCP server (stdio, JSON-RPC) with `search` and `fetch`.

`search` asks the Keenable search API, which is free: within hourly and monthly limits without an account, or
100,000 searches a month with a free key. Each result comes with text copied from the page, so workers can quote
sites that this server cannot open, such as Reddit. `fetch` downloads a public web page and returns its text.
Standard library only.

Run by Claude Code through --mcp-config; also imported by evolver.py for quote verification.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import random
import re
import socket
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SEARCH_URL = os.environ.get("EVOLVER_SEARCH_URL", "https://api.keenable.ai/v1/search").rstrip("/")
SEARCH_KEY_FILE = os.environ.get("EVOLVER_SEARCH_KEY_FILE")  # optional; saved on the settings page
SEARCH_BUDGET = int(os.environ.get("EVOLVER_SEARCH_BUDGET", "0"))  # searches per worker; 0 = no limit
SEARCH_PACE_FILE = os.environ.get("EVOLVER_SEARCH_PACE_FILE")  # shared by all workers, to stay under the limit below
SEARCH_GAP = 0.125  # seconds between two searches: at most 9 in any second, even when some arrive late (10 are allowed)
SEEN_FILE = os.environ.get("EVOLVER_SEEN_FILE")  # the text of this worker's search results, to check quotes against
TOOL_LOG = os.environ.get("EVOLVER_TOOL_LOG")
SITES_FILE = os.environ.get("EVOLVER_SITES_FILE")  # {"unreadable": [hosts]}, learned from the tool log by evolver.py
BRIEF = os.environ.get("EVOLVER_BRIEF")  # recorded in the log, to see how each worker's searches went
SEARCH_ENABLED = os.environ.get("EVOLVER_SEARCH", "1") != "0"  # off while workers use Claude's own search
HN_ENABLED = os.environ.get("EVOLVER_HN", "1") != "0"
CLIENT = "research assistant"  # the name we give outside services; it says nothing about who is asking
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
FETCH_MAX_BYTES = 3_000_000
FETCH_DEFAULT_CHARS = 8000
SEARCH_MAX_RESULTS = 10
EXCERPT_CHARS = 1200  # page text per search result, chosen by the search service to match the query


# --- fetch -------------------------------------------------------------------------------------

class BlockedURL(Exception):
    pass


class ClosedPage(BlockedURL):
    """The site's robots.txt asks programs not to open this page."""


def check_public_url(url: str) -> None:
    """Refuse anything but http(s) URLs that resolve only to public addresses.

    Pages read by the agents are untrusted, so a page could try to steer `fetch` at services on
    this server (127.0.0.1) or the private network.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BlockedURL("only public http(s) URLs can be fetched")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as e:
        raise BlockedURL(f"cannot resolve {parts.hostname}: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise BlockedURL(f"{parts.hostname} resolves to a non-public address")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_CheckedRedirects())

_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "button", "iframe", "template"}
_NEVER_TEXT = {"script", "style", "svg", "template"}
_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "article", "section", "blockquote", "pre", "td"}


class _TextExtractor(HTMLParser):
    def __init__(self, skip=_SKIP_TAGS) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_tags = skip
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._skip_tags and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def _normalize_lines(text: str) -> str:
    lines = (" ".join(line.split()) for line in text.splitlines())
    out, blank = [], False
    for line in lines:
        if line:
            out.append(line)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip()


# --- sites that cannot be read -----------------------------------------------------------------

ALWAYS_UNREADABLE = ("reddit.com", "redd.it")  # Reddit refuses anonymous access; needs its API (not set up yet)
# Sites that don't allow programs, by their terms or for all that matters here by their robots.txt (checked 2027-01-01).
# Freelancer.com has a site per country. They are never opened; what a search result shows of a page can be quoted.
_OFF_LIMITS = re.compile(r"(^|\.)(freelancer\.(com?\.)?[a-z]{2,3}|(hoofdkraan|freelance|burpel|higherlevel)\.nl|404works\.com)$")
TINY_PAGE = 300                 # a page with less text than this is a login wall or needs JavaScript
LEARN_WINDOW = 14 * 86400       # older failures are forgotten, so a blocked site gets another chance
LEARN_MIN_FAILURES = 5
LEARN_MAX_SUCCESS = 0.1
_REFUSED = ("HTTP 401", "HTTP 403", "HTTP 429", "HTTP 451", "HTTP 503", "robots.txt")
_SHARED_SUFFIX = re.compile(r"^(co|com|org|net|gov|ac|edu)\.[a-z]{2}$")


def host_of(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def learn_unreadable(log_path, now: float | None = None) -> list[str]:
    """Hosts that refused (nearly) every recent fetch, from the tool log. A failing subdomain also counts
    towards its parent domain, so one readable subdomain keeps the parent off the list."""
    now = now or time.time()
    good, bad = {}, {}
    try:
        lines = open(log_path, encoding="utf-8")
    except OSError:
        return []
    with lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("tool") != "fetch" or entry.get("t", 0) < now - LEARN_WINDOW:
                continue
            url = entry.get("url") or (entry.get("args") or {}).get("url") or ""
            if "error" in entry:
                if not str(entry["error"]).startswith(_REFUSED):
                    continue  # a missing page or a timeout says nothing about the site
                tally = bad
            elif entry.get("chars", 0) >= TINY_PAGE:
                tally = good
            elif "v" in entry:
                tally = bad
            else:
                continue  # logged before <noscript> text was read; the page may well be readable
            labels = host_of(str(url)).split(".")
            for i in range(len(labels) - 1):
                domain = ".".join(labels[i:])
                if not _SHARED_SUFFIX.match(domain):
                    tally[domain] = tally.get(domain, 0) + 1
    found = {h for h, n in bad.items() if n >= LEARN_MIN_FAILURES and good.get(h, 0) <= LEARN_MAX_SUCCESS * (n + good.get(h, 0))}
    return sorted(h for h in found if not any(h.endswith("." + other) for other in found))


_learned: tuple[str, ...] | None = None


def set_unreadable(hosts) -> None:
    global _learned
    _learned = tuple(hosts)


def is_unreadable(host: str) -> bool:
    global _learned
    if _learned is None:
        _learned = ()
        if SITES_FILE:
            try:
                with open(SITES_FILE, encoding="utf-8") as f:
                    _learned = tuple(json.load(f).get("unreadable") or ())
            except (OSError, ValueError):
                pass
    host = host.lower()
    return bool(_OFF_LIMITS.search(host)) or any(host == h or host.endswith("." + h) for h in ALWAYS_UNREADABLE + _learned)


# --- fetching a page ---------------------------------------------------------------------------

def request_url(url: str) -> str:
    """The address as a request needs it: accents and spaces percent-encoded, a host such as müller.de in its ASCII form."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.hostname and not parts.hostname.isascii():
        parts = parts._replace(netloc=parts.hostname.encode("idna").decode() + (f":{parts.port}" if parts.port else ""))
    return urllib.parse.quote(urllib.parse.urlunsplit(parts), safe=string.punctuation)


ROBOTS_AGE = 86400  # seconds before a site's robots.txt is read again
_robots: dict[str, tuple[float, list[tuple[str, bool]]]] = {}  # per site: when it was read, and its rules for programs


def robots_rules(text: str) -> list[tuple[str, bool]]:
    """The rules of a robots.txt for programs it does not name: (path, allowed)."""
    rules, agents, last = [], [], ""
    for line in text.splitlines():
        key, _, value = line.split("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            agents = [*(agents if last == key else []), value]
        elif key in ("allow", "disallow") and "*" in agents and value:
            rules.append((urllib.parse.unquote(value), key == "allow"))
        last = key or last
    return rules


def _rule_fits(rule: str, path: str) -> bool:
    """A rule is the start of a path. In it, * stands for anything, and $ at the end for the end of the path."""
    pieces, at = rule.removesuffix("$").split("*"), 0
    for i, piece in enumerate(pieces):
        if rule.endswith("$") and i == len(pieces) - 1:
            return path.endswith(piece) and (len(path) - len(piece) >= at if i else path == piece)
        found = path.find(piece, at)
        if found < 0 or i == 0 and found:
            return False
        at = found + len(piece)
    return True


def may_open(url: str) -> bool:
    """Does the site let programs open this page? The longest rule that fits decides; without a robots.txt all is open."""
    parts = urllib.parse.urlsplit(url)
    site = f"{parts.scheme}://{parts.netloc}"
    read, rules = _robots.get(site, (None, []))
    if read is None or time.monotonic() - read > ROBOTS_AGE:
        try:
            with _opener.open(urllib.request.Request(site + "/robots.txt", headers={"User-Agent": USER_AGENT}), timeout=6) as resp:
                rules = robots_rules(resp.read(500_000).decode("utf-8-sig", "replace"))
        except Exception:  # noqa: BLE001 - there is none, or the site is down, which opening the page will show
            rules = []
        _robots[site] = time.monotonic(), rules
    path = urllib.parse.unquote((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    return max(((len(rule), allowed) for rule, allowed in rules if _rule_fits(rule, path)), default=(0, True))[1]


def fetch_text(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """Return (title, text) of a public web page. Raises on errors."""
    if is_unreadable(host_of(url)):
        raise BlockedURL(f"{host_of(url)} does not allow automated reading, so none of its pages can be opened. "
                         "Use the text in the search results, or another site.")
    url = request_url(url)
    try:
        return _read_page(url, timeout)
    except urllib.error.URLError as e:
        # Search results leave out "www.", and some certificates are only valid with it.
        if "Hostname mismatch" not in str(e) or "://www." in url:
            raise
        return _read_page(url.replace("://", "://www.", 1), timeout)


def _read_page(url: str, timeout: float) -> tuple[str, str]:
    check_public_url(url)
    if not may_open(url):
        raise ClosedPage(f"{host_of(url)} asks programs not to open this page. Use the text in the search results, or another site.")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain,*/*;q=0.5"})
    with _opener.open(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        raw = resp.read(FETCH_MAX_BYTES)
        charset = resp.headers.get_content_charset() or "utf-8"
    body = raw.decode(charset, errors="replace")
    if "html" in ctype or body.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        parser = _TextExtractor()
        parser.feed(body)
        text = _normalize_lines("".join(parser.parts))
        if len(text) < TINY_PAGE:  # Discourse forums, among others, keep the readable text in <noscript>
            full = _TextExtractor(_NEVER_TEXT)
            full.feed(body)
            text = max(text, _normalize_lines("".join(full.parts)), key=len)
        return " ".join(parser.title.split()), text
    if ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
        return "", _normalize_lines(body)
    raise ValueError(f"unsupported content type: {ctype or 'unknown'}")


# --- search ------------------------------------------------------------------------------------

_SITE_RE = re.compile(r"(?<![\w-])site:([\w.-]+)", re.I)
_SINCE = {"day": "1d", "month": "1mo", "year": "1y"}
_LINK_RE = re.compile(r"!?\[([^\]\n]*)\]\([^)\s]*\)")  # a Markdown link; its text is what the page shows
_BUSY = ("public_rate_limit_per_second", "rate_limit_per_second", "search_rate_limited")  # over in a second or so


class SearchRefused(Exception):
    """The search service does not answer for now: free allowance used up, key rejected, or an outage."""


_left: int | None = None  # searches left in the free allowance, as the service said in its last answer


def search_key() -> str | None:
    """The key saved on the settings page. Read for every search, so a new key works at once."""
    try:
        with open(SEARCH_KEY_FILE or "", encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _wait_turn() -> None:
    """Keep all workers together under the service's limit: each request books the next free slot."""
    if not SEARCH_PACE_FILE:
        return
    try:
        with open(SEARCH_PACE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
            f.seek(0)
            try:
                last = float(f.read())
            except ValueError:
                last = 0.0
            now = time.time()
            slot = max(now, last + SEARCH_GAP)
            if slot > now + 60:  # the clock was set back
                slot = now
            f.truncate(0)
            f.write(repr(slot))
    except OSError:
        return
    if slot > now:
        time.sleep(slot - now)


def _note_allowance(reply: dict) -> dict:
    global _left
    left = (reply.get("usage") or {}).get("credits_remaining")
    _left = left if isinstance(left, int) else None
    return reply


def _ask_service(body: dict, key: str | None, retries: int, timeout: float) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": CLIENT,
               **({"X-API-Key": key} if key else {"X-Keenable-Title": CLIENT})}
    url = SEARCH_URL + ("" if key else "/public")
    problem = ""
    for wait in (*(1.0, 3.0, 6.0)[:retries], None):
        _wait_turn()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers), timeout=timeout) as resp:
                return _note_allowance(json.load(resp))
        except urllib.error.HTTPError as e:
            try:
                info = dict(json.loads(e.read()))
            except (TypeError, ValueError):
                info = {}
            problem = str(info.get("message") or f"HTTP {e.code}")[:300]
            if e.code == 400:
                raise ValueError(f"the search was not understood: {problem}") from None
            if e.code < 500 and info.get("code") not in _BUSY:
                raise SearchRefused(problem) from None
        except (OSError, ValueError) as e:  # no connection, a timeout, or an answer that is not JSON
            problem = str(e)[:300]
        if wait:
            time.sleep(wait + random.random())
    raise SearchRefused(problem)


def search(query: str, max_results: int = SEARCH_MAX_RESULTS, time_range: str | None = None, key: str | None = None,
           retries: int = 3, timeout: float = 30) -> list[dict]:
    """Search results with text from each page. `readable` is False for sites this server cannot open."""
    body = {"query": query, "max_results": max_results, "snippet_max_length": EXCERPT_CHARS}
    if time_range in _SINCE:
        body["published_after"] = _SINCE[time_range]
    return [{
        "title": " ".join((r.get("title") or "").split()),
        "url": r["url"],
        "date": (r.get("published_at") or "")[:10],
        "text": _normalize_lines(_LINK_RE.sub(r"\1", r.get("snippet") or "")),
        "readable": not is_unreadable(host_of(r["url"])),
    } for r in _ask_service(body, key or search_key(), retries, timeout).get("results") or [] if host_of(r.get("url") or "")]


# Text of the search results a worker saw, so that evolver.py can check quotes from pages this server cannot open.

def page_key(url: str) -> str:
    """The same page, however its address is written: without scheme, www., fragment or trailing slash."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url
    return host_of(url) + parts.path.rstrip("/") + (f"?{parts.query}" if parts.query else "")


def _remember(results: list[dict]) -> None:
    if SEEN_FILE:
        with open(SEEN_FILE, "a", encoding="utf-8") as f:
            f.writelines(json.dumps({"url": r["url"], "date": r["date"], "text": f"{r['title']}\n{r['text']}"}, ensure_ascii=False) + "\n"
                         for r in results)


def seen_text(path) -> dict[str, tuple[list[str], str]]:
    """page_key -> the paragraphs that search results showed of that page, and the date they gave for it."""
    seen: dict[str, tuple[list[str], str]] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                entry = json.loads(line)
                seen.setdefault(page_key(entry["url"]), ([], entry.get("date") or ""))[0].extend(entry["text"].splitlines())
    except (OSError, ValueError):
        pass
    return seen


_STOPWORDS = set("a an and any are as at be but by can do does for from get has have how i i'd in is it my not of on or "
                 "our so that the their there they this to too us was we what when who why with would you your".split())


def hn_queries(query: str) -> list[str]:
    """Hacker News search needs every word to match, so long queries find nothing. Drop filler words and
    fall back to fewer words."""
    words = [w for w in re.findall(r"[\w'’.+#-]+", _SITE_RE.sub(" ", query)) if w.lower() not in _STOPWORDS]
    if not words:
        return [query]
    if len(words) <= 3:
        return [" ".join(words)] + ([" ".join(words[:2])] if len(words) == 3 else [])
    return [" ".join(words[:n]) for n in (4, 3, 2)]


def hn_search(query: str, kind: str = "comment", max_results: int = SEARCH_MAX_RESULTS) -> tuple[str, list[dict]]:
    """Search Hacker News through its public Algolia API (no key needed). Returns (query used, results)."""
    used, results = query, []
    for used in hn_queries(query):
        results = _hn_search(used, kind, max_results)
        if results:
            break
    return used, results


def _hn_search(query: str, kind: str, max_results: int) -> list[dict]:
    tags = "comment" if kind == "comment" else "story"
    since = int(time.time()) - 3 * 365 * 86400  # recent demand only
    params = {"query": query, "tags": tags, "hitsPerPage": str(max_results), "numericFilters": f"created_at_i>{since}"}
    url = f"https://hn.algolia.com/api/v1/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": CLIENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    results = []
    for h in data.get("hits", []):
        raw = h.get("comment_text") or h.get("story_text") or ""
        parser = _TextExtractor()
        parser.feed(raw.replace("<p>", "\n"))
        results.append({
            "url": f"https://news.ycombinator.com/item?id={h.get('objectID')}",
            "title": h.get("title") or h.get("story_title") or "",
            "author": h.get("author"),
            "date": (h.get("created_at") or "")[:10],
            "text": _normalize_lines("".join(parser.parts))[:1200],
        })
    return results


# --- MCP server --------------------------------------------------------------------------------

TOOLS = [
    {
        "name": "search",
        "description": (
            "Search the web. Describe what you are looking for in plain words, in the language of the pages you want. "
            "Exact phrases in quotes, site:example.com, OR, -word and parentheses also work. Every result comes with "
            "text copied from the page: the passages that match the query."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query."},
                "time_range": {"type": "string", "enum": ["day", "month", "year"], "description": "Optional: only pages dated within the last day, month or year. Leaves out pages without a date, such as many forum threads."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "hn_search",
        "description": (
            "Search Hacker News comments (default) or stories. Returns the full text of each comment with its URL, "
            "so it can be quoted directly. Every word must match, so use 2 or 3 plain keywords, e.g. 'invoice chasing'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "2 or 3 keywords, no operators."},
                "kind": {"type": "string", "enum": ["comment", "story"], "description": "Default comment."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch",
        "description": "Download a public web page and return its readable text. Use it to read a search result in full.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "An http(s) URL."},
                "max_chars": {"type": "integer", "description": f"Maximum characters to return (default {FETCH_DEFAULT_CHARS})."},
            },
            "required": ["url"],
        },
    },
]


def _log(entry: dict) -> None:
    if not TOOL_LOG:
        return
    try:
        with open(TOOL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time(), 1), **({"brief": int(BRIEF)} if BRIEF else {}), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


_searches = 0  # by this worker; each worker has its own server process


def call_tool(name: str, args: dict) -> tuple[str, bool]:
    """Run a tool; return (text, is_error)."""
    global _searches
    try:
        if name == "search":
            query = str(args.get("query", "")).strip()
            if not query:
                return "query is required", True
            if SEARCH_BUDGET and _searches >= SEARCH_BUDGET:
                return f"You have used all {SEARCH_BUDGET} searches. Read the best pages with `fetch`, then give your answer.", False
            _searches += 1
            try:
                results = search(query, time_range=args.get("time_range"))
            except SearchRefused as e:
                _log({"tool": "search", "query": query, "refused": str(e)})
                return f"The search service is not answering ({e}). Finish with what you have.", True
            _log({"tool": "search", "via": "keenable", "query": query, "n": len(results), **({} if _left is None else {"left": _left})})
            _remember(results)
            left = f"\n\n(Searches left: {SEARCH_BUDGET - _searches})" if SEARCH_BUDGET else ""
            return ("\n\n".join(
                f"[{i}] {r['title']}\n{r['url']}" + ("" if r["readable"] else " (cannot be opened: quote only from the text below)")
                + (f"\n{r['date']}" if r["date"] else "") + f"\n{r['text']}"
                for i, r in enumerate(results, 1)
            ) or "No results.") + left, False
        if name == "hn_search":
            query = str(args.get("query", "")).strip()
            if not query:
                return "query is required", True
            used, results = hn_search(query, kind=args.get("kind") or "comment")
            _log({"tool": "hn_search", "query": query, "used": used, "n": len(results)})
            if not results:
                return "No results. Try 2 other keywords, or search the web.", False
            return f"Results for: {used}\n\n" + "\n\n".join(
                f"[{i}] {r['url']} ({r['author']}, {r['date']}) on: {r['title']}\n{r['text']}"
                for i, r in enumerate(results, 1)
            ), False
        if name == "fetch":
            url = str(args.get("url", "")).strip()
            limit = int(args.get("max_chars") or FETCH_DEFAULT_CHARS)
            limit = max(500, min(limit, 30000))
            title, text = fetch_text(url)
            _log({"tool": "fetch", "url": url, "chars": len(text), "v": 2})
            if len(text) < TINY_PAGE:
                return f"This page has almost no readable text (login wall or JavaScript). Use another page.\n\n{text}", False
            more = f"\n\n[truncated: {len(text) - limit} more characters]" if len(text) > limit else ""
            return (f"Title: {title}\n\n" if title else "") + text[:limit] + more, False
        return f"unknown tool: {name}", True
    except BlockedURL as e:
        if isinstance(e, ClosedPage):
            _log({"tool": name, "error": "robots.txt", "args": args})
        return f"blocked: {e}", True
    except urllib.error.HTTPError as e:
        _log({"tool": name, "error": f"HTTP {e.code}", "args": args})
        return f"HTTP error {e.code} {e.reason}", True
    except Exception as e:  # noqa: BLE001 - every failure goes back to the model as a tool error
        _log({"tool": name, "error": repr(e), "args": args})
        return f"error: {e}", True


def _reply(msg_id, result=None, error=None) -> None:
    msg = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # notification
            continue
        if method == "initialize":
            version = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
            _reply(msg_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "web", "version": "0.1"},
            })
        elif method == "ping":
            _reply(msg_id, {})
        elif method == "tools/list":
            _reply(msg_id, {"tools": [t for t in TOOLS if {"search": SEARCH_ENABLED, "hn_search": HN_ENABLED}.get(t["name"], True)]})
        elif method == "tools/call":
            params = msg.get("params") or {}
            text, is_error = call_tool(params.get("name", ""), params.get("arguments") or {})
            _reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
        else:
            _reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


if __name__ == "__main__":
    serve()
