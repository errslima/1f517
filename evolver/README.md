# Evolver

An always-on, evolutionary search for unmet demand: services people are asking for and not getting.

Each generation:

1. **Planning.** Most workers get an `explore` brief for one of the least-searched cells of a **niche grid** (industry × customer type × region, plus a source to start from; [grid.py](grid.py)). These are written by code, so they keep spreading across the grid. One Opus call writes the rest, which build on ideas in the pool: `develop` (the evidence an idea's dossier is missing: payment, competitors, evidence against) and `mutate` (a different idea next to it). The default share is 40%, at most 3 briefs per idea; resting ideas get none.
2. **Research.** Workers (Claude Haiku, through `claude -p`) each follow one brief with tools served by [webtools.py](webtools.py): `search` (a self-hosted SearXNG), `fetch` and, for tech-minded English-speaking niches, `hn_search` (Hacker News). Each returns up to three findings (a customer, a pain, verbatim quotes with URLs, a service idea) and quotes for the idea it was sent to develop. Every quote is checked against the page it cites (ignoring case, spacing and punctuation).
3. **Judging.** Opus scores the findings in batches of 25 and places each in the grid. A finding that repeats an idea joins that idea's dossier. A new idea enters the pool if it scores at least the minimum (default 5) and is among the best three in its industry × customer cell.
4. **Dossiers.** Each idea collects the verified quotes its follow-ups found. Opus files the relevant ones as need, payment, gap or evidence against, notes what is still missing, and scores the whole dossier again, up or down. An idea whose score has not beaten its best after two rounds of `develop` briefs **rests**, which frees its workers; new evidence that raises its score wakes it up.

The judge and the dossier review share one scoring scale, [prompts/rubric.md](prompts/rubric.md).

**Not wasting searches.** Before each generation the tool log is read for sites that refused nearly every fetch in the last 14 days (`sites.json`): their pages are not tried, and they move to the end of the search results. Workers also get a short list of sites that gave good evidence for the same industry and language. Replies with damaged JSON are repaired by [jsonfix.py](jsonfix.py), or by one small model call if that fails.

**Is it working?** The generations table shows the average score of the ten best ideas after each generation. It should rise.

The grid lists, the exploit share, the minimum score, the ideas per cell and the rounds before resting are edited on the settings page; the dashboard shows the grid as a heatmap.

It runs on a Claude subscription through the Claude Code CLI. When the plan's usage limit is reached, it sleeps until the reset time and resumes where it stopped. Everything is stored in SQLite.

## Admin pages

`evolver.py serve` runs the loop and password-protected admin pages ([web.py](web.py)):

- **Dashboard**: what the loop is doing now, totals, the latest assessment, the ideas, every generation, recent problems. Each finding has its own page with its dossier and lineage.
- **Settings**: **Log in to Claude** links the subscription. The server runs the official `claude setup-token` in a pseudo-terminal ([claude_auth.py](claude_auth.py)), shows its claude.ai sign-in link, and types in the code you paste back; the one-year token it prints is stored with mode 0600 in the data directory. Also: focus, workers per generation, concurrency, interval, pause/resume, start now.

The admin password is a salted scrypt hash in `EVOLVER_ADMIN_PASSWORD_HASH` (see `deploy/set-admin-password.sh`).

## Commands

```
python3 evolver.py serve     # loop + admin pages (what the service runs)
python3 evolver.py run       # run generations forever, no web pages
python3 evolver.py once      # one generation, then exit
python3 evolver.py status    # generations, findings, recent calls
python3 evolver.py top [N]   # the best ideas with their evidence
```

`data/digest.md` is rewritten after every generation.

## Settings (environment variables)

The first four can also be changed on the settings page, which takes precedence.

| Variable | Default | Meaning |
|---|---|---|
| `EVOLVER_FOCUS` | solo-deliverable online services | What kind of demand counts; the judge scores against it |
| `EVOLVER_BRIEFS_PER_GEN` | 8 | Workers per generation |
| `EVOLVER_CONCURRENCY` | 3 | Workers running at once |
| `EVOLVER_INTERVAL_MIN` | 60 | Pause between generations |
| `EVOLVER_WORKER_TOOL_BUDGET` | 20 | Tool calls per worker |
| `EVOLVER_ELITE_MAX` | 500 | Safety cap on the idea pool |
| `EVOLVER_WORKER_MODEL` / `EVOLVER_STEER_MODEL` | haiku / claude-opus-5-6 | Claude Code model aliases or full model IDs |
| `SEARXNG_URL` | http://127.0.0.1:8888 | SearXNG with JSON output enabled |

## Known limits

- Reddit refuses anonymous access, so Reddit results are used only as leads; quotes come from readable sites. Reddit's API needs a key and isn't wired in yet.
- Many review and Q&A sites (Trustpilot, G2, Capterra, Stack Exchange, Upwork, some forums) refuse automated reading.
