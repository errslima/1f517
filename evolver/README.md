# Evolver

An always-on, evolutionary search for unmet demand: services people are asking for and not getting.

Each generation:

1. **Planning.** Most workers get an `explore` brief for one of the least-searched cells of a **niche grid** (industry × customer type × region, plus a source to start from; [grid.py](grid.py)). These are written by code, so they keep spreading across the grid. About a third of them (`jobs`) start from money: work that several clients pay for on job boards, then the pain behind it. One Opus call writes the rest, which build on ideas in the pool: `develop` (the evidence an idea's dossier is missing: payment, competitors, evidence against) and `mutate` (a different idea next to it). The default share is 40%, at most 3 briefs per idea; resting ideas get none.
2. **Research.** Workers (Claude Haiku, through `claude -p`) each follow one brief with tools served by [webtools.py](webtools.py): `search`, `fetch` and, for tech-minded English-speaking niches, `hn_search` (Hacker News). Each returns up to three findings (a customer, a pain, verbatim quotes with URLs, a service idea) and quotes for the idea it was sent to develop. Every quote is checked against the page it cites (ignoring case, spacing and punctuation). Sites the server cannot open, such as Reddit, are checked against the page text that came with the search result; the idea's page says so.
3. **Judging.** Opus scores the findings in batches of 25 and places each in the grid. A finding that repeats an idea joins that idea's dossier. A new idea enters the pool if it scores at least the minimum (default 5) and is among the best three active ideas in its industry × customer cell (resting ideas take no place).
4. **Dossiers.** Each idea collects the verified quotes its follow-ups found. Opus files the relevant ones as need, payment, gap or evidence against, notes what is still missing, and scores the whole dossier again, up or down. An idea whose score has not beaten its best after two rounds of `develop` briefs **rests**, which frees its workers; new evidence that raises its score wakes it up.
5. **Reshaping.** When an idea comes to rest, Opus rewrites it around the gap its evidence does show (narrower customer, different offer), retires it because the need is already met, or keeps it. A rewritten idea must carry over quotes from at least two pages, is judged like a new one, and replaces the old version unless it is clearly weaker. It gets one round of research before it has to compete for a place in its cell; if it then loses, the old version comes back.

The judge and the dossier review share one scoring scale, [prompts/rubric.md](prompts/rubric.md).

**Search.** Workers search with the [Keenable](https://keenable.ai) API. It is free, and each result comes with passages copied from the page. Without a key it allows 1,000 searches an hour and a monthly amount it does not publish; a free key, pasted on the settings page, allows 100,000 searches a month. Both allow 10 searches a second; all workers together are held to 9. When Keenable refuses or is down, workers switch to Claude Code's built-in web search, and go back once Keenable answers again (checked every ten minutes while workers run). That search counts against the plan's limits, so the pause between generations is then three times as long. The dashboard shows which search is in use.

Each worker gets at most 5 searches, so that it reads pages instead of piling up results. With 40 workers per generation and an hour between generations, that comes to about 100,000 searches a month. Before each generation the tool log is read for sites that refused nearly every fetch in the last 14 days (`sites.json`), so workers don't try to open them. Workers also get a short list of sites that gave good evidence for the same industry and language. Replies with damaged JSON are repaired by [jsonfix.py](jsonfix.py), or by one small model call if that fails.

**Languages.** Workers read and quote pages in any language, but everything written about an idea is in English. The prompts ask for that, and before judging, Haiku checks the new findings and translates any text a worker still wrote in another language ([prompts/translate.md](prompts/translate.md)). Quotes keep their own words, because they are checked against the page; the idea's page shows an English translation underneath. Quotes are translated during the rest between generations, the ideas in the pool first.

**Is it working?** The generations table shows the average score of the ten best ideas after each generation. It should rise.

To keep the search to one market, name it in the focus and list its regions in the grid. The judge then caps ideas that depend on another country's rules at 4, below the pool's minimum, and ideas without evidence from the market at 6. The first region in the list can get a fixed share of the exploring workers.

The grid lists, the exploit share, the minimum score, the share that starts from job boards, the ideas per cell and the rounds before resting are edited on the settings page; the dashboard shows the grid as a heatmap.

It runs on a Claude subscription through the Claude Code CLI. When the plan's usage limit is reached, it sleeps until the reset time and resumes where it stopped. Everything is stored in SQLite.

## Admin pages

`evolver.py serve` runs the loop and password-protected admin pages ([web.py](web.py)):

- **Dashboard**: what the loop is doing now, totals, the latest assessment, the ideas, every generation, recent problems. Each finding has its own page with its dossier and lineage.
- **Settings**: **Log in to Claude** links the subscription. The server runs the official `claude setup-token` in a pseudo-terminal ([claude_auth.py](claude_auth.py)), shows its claude.ai sign-in link, and types in the code you paste back; the one-year token it prints is stored with mode 0600 in the data directory. Also: the search key, focus, workers per generation, concurrency, interval, pause/resume, start now.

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
| `EVOLVER_SEARCH_BUDGET` | 5 | Of those, web searches per worker |
| `EVOLVER_ELITE_MAX` | 500 | Safety cap on the idea pool |
| `EVOLVER_WORKER_MODEL` / `EVOLVER_STEER_MODEL` | haiku / claude-opus-5-6 | Claude Code model aliases or full model IDs |

## Known limits

- Many sites (Reddit, Trustpilot, G2, Capterra, Stack Exchange, Upwork, some forums) refuse automated reading. They can only be quoted from the passages in the search results.
- Those passages are checked for the quote, not against the live page, so open the link before relying on one.
