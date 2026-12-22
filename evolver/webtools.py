"""Web tools for the worker agents: a minimal MCP server (stdio, JSON-RPC) with `search` and `fetch`.

`search` queries the local SearXNG instance; `fetch` downloads a public web page and returns its text.
Both run on this machine, so they cost nothing but tokens. Standard library only.

Run by Claude Code through --mcp-config; also imported by evolver.py for quote verification.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
TOOL_LOG = os.environ.get("EVOLVER_TOOL_LOG")
SITES_FILE = os.environ.get("EVOLVER_SITES_FILE")  # {"unreadable": [hosts]}, learned from the tool log by evolver.py
HN_ENABLED = os.environ.get("EVOLVER_HN", "1") != "0"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
FETCH_MAX_BYTES = 3_000_000
FETCH_DEFAULT_CHARS = 8000
SEARCH_MAX_RESULTS = 10


# --- fetch -------------------------------------------------------------------------------------

class BlockedURL(Exception):
    pass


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
TINY_PAGE = 300                 # a page with less text than this is a login wall or needs JavaScript
LEARN_WINDOW = 14 * 86400       # older failures are forgotten, so a blocked site gets another chance
LEARN_MIN_FAILURES = 5
LEARN_MAX_SUCCESS = 0.1
_REFUSED = ("HTTP 401", "HTTP 403", "HTTP 429", "HTTP 451", "HTTP 503")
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
    return any(host == h or host.endswith("." + h) for h in ALWAYS_UNREADABLE + _learned)


# --- fetching a page ---------------------------------------------------------------------------

def fetch_text(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """Return (title, text) of a public web page. Raises on errors."""
    if is_unreadable(host_of(url)):
        raise BlockedURL(f"{host_of(url)} refuses automated reading, so none of its pages can be opened. "
                         "Use another site.")
    check_public_url(url)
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

MAX_UNREADABLE_RESULTS = 2  # their snippets can still be useful leads
_SITE_RE = re.compile(r"(?<![\w-])site:([\w.-]+)", re.I)


def unreadable_site_filter(query: str) -> str | None:
    """The site a query is limited to, if every `site:` in it is unreadable."""
    sites = [host_of("http://" + m) for m in _SITE_RE.findall(query)]
    return sites[0] if sites and all(is_unreadable(h) for h in sites) else None


def search(query: str, max_results: int = SEARCH_MAX_RESULTS, time_range: str | None = None) -> list[dict]:
    """Readable results first, then a few from sites that cannot be opened (marked `readable: False`)."""
    params = {"q": query, "format": "json", "safesearch": "0"}
    if time_range in ("day", "month", "year"):
        params["time_range"] = time_range
    url = f"{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "evolver"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    readable, unreadable = [], []
    for r in data.get("results", []):
        ok = not is_unreadable(host_of(r.get("url") or ""))
        (readable if ok else unreadable).append({
            "title": " ".join((r.get("title") or "").split()),
            "url": r.get("url"),
            "snippet": " ".join((r.get("content") or "").split())[:400],
            "date": r.get("publishedDate"),
            "readable": ok,
        })
    extra = unreadable[:MAX_UNREADABLE_RESULTS]
    return readable[:max_results - len(extra)] + extra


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
    req = urllib.request.Request(url, headers={"User-Agent": "evolver"})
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
            "Search the web (several engines via a meta-search). Returns titles, URLs and snippets. "
            "Supports operators such as site:example.com or quotes for exact phrases."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query."},
                "time_range": {"type": "string", "enum": ["day", "month", "year"], "description": "Optional recency filter."},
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
            f.write(json.dumps({"t": round(time.time(), 1), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def call_tool(name: str, args: dict) -> tuple[str, bool]:
    """Run a tool; return (text, is_error)."""
    try:
        if name == "search":
            query = str(args.get("query", "")).strip()
            if not query:
                return "query is required", True
            blocked = unreadable_site_filter(query)
            if blocked:
                return f"{blocked} refuses automated reading. Search without that site: filter, or pick another site.", True
            results = search(query, time_range=args.get("time_range"))
            _log({"tool": "search", "query": query, "n": len(results)})
            if not results:
                return "No results.", False
            return "\n\n".join(
                f"[{i}] {r['title']}\n{r['url']}" + ("" if r["readable"] else " (snippet only: this site cannot be opened)") + (f"\n{r['date']}" if r.get("date") else "") + f"\n{r['snippet']}"
                for i, r in enumerate(results, 1)
            ), False
        if name == "hn_search":
            query = str(args.get("query", "")).strip()
            if not query:
                return "query is required", True
            used, results = hn_search(query, kind=args.get("kind") or "comment")
            _log({"tool": "hn_search", "query": query, "used": used, "n": len(results)})
            if not results:
                return "No results. Try 2 other keywords, or use `search`.", False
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
            _reply(msg_id, {"tools": [t for t in TOOLS if HN_ENABLED or t["name"] != "hn_search"]})
        elif method == "tools/call":
            params = msg.get("params") or {}
            text, is_error = call_tool(params.get("name", ""), params.get("arguments") or {})
            _reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
        else:
            _reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


if __name__ == "__main__":
    serve()
