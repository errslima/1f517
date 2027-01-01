# Evolver

An always-on, evolutionary search for unmet demand: services people are asking for and not getting.

Each generation:

1. **Planning.** Most workers get an `explore` brief for one of the least-searched cells of a **niche grid** (industry × customer type × region, plus a source to start from; [grid.py](grid.py)). These are written by code, so they keep spreading across the grid. About a third of them (`jobs`) start from money: work that several clients already pay for, best of all fairly paid work that gets few replies, then the pain behind it. One Opus call writes the rest (40% by default), which build on ideas in the pool. Most are follow-ups (`develop`): one worker per idea, sent after the evidence its dossier is missing. The others start from a strong idea and look for a better one next to it (`mutate`).
2. **Research.** Workers (Claude Haiku, through `claude -p`) each follow one brief with tools served by [webtools.py](webtools.py): `search`, `fetch` and, for tech-minded English-speaking niches, `hn_search` (Hacker News). Each returns up to three findings (a customer, a pain, verbatim quotes with URLs, a service idea) and quotes for the idea it was sent to develop. Every quote is checked against the page it cites (ignoring case, spacing and punctuation). Sites the server cannot open, such as Reddit, are checked against the page text that came with the search result; the idea's page says so.
3. **Judging.** Opus scores the findings in batches of 25 and places each in the grid. A finding that repeats an idea joins that idea's dossier. A new idea enters the pool if it scores at least the minimum (default 5) and is among the best three active ideas in its industry × customer cell (resting ideas take no place).
4. **Dossiers.** Each idea collects the verified quotes its follow-ups found. Opus files the relevant ones as need, payment, gap or evidence against, notes what is still missing, and scores the whole dossier again, up or down. The first follow-up teaches the most, so every idea gets one before any idea gets a second. An idea whose score did not rise **rests**, which frees its worker; new evidence that raises its score wakes it up.
5. **Reshaping.** When an idea that scores below 6 comes to rest, Opus rewrites it around the gap its evidence does show (narrower customer, different offer), retires it because the need is already met, or keeps it, for up to five ideas per generation. A rewritten idea must carry over quotes from at least two pages, is judged like a new one, and replaces the old version unless it is clearly weaker. It gets one round of research before it has to compete for a place in its cell; if it then loses, the old version comes back.

The judge and the dossier review share one scoring scale, [prompts/rubric.md](prompts/rubric.md).

**The person who would do it.** Scores stand for demand alone. What the person behind the search brings to it is kept apart ([personal.py](personal.py)):

- On the settings page they describe their languages, their skills and what they don't want. Opus then rates how well each idea suits them. Ideas that don't suit them get no more research, and new briefs take the description into account. The description goes to Claude only: every prompt that can lead to a web search says to keep it out of searches and addresses.
- On the ideas page they mark ideas as **Interesting** or **Not for me**, with a reason if they like. The planner sees these opinions. A declined idea stays away, also when it is found again.
- An idea marked as interesting gets more follow-ups, and Opus writes a one-page plan for testing it on real customers: the offer, the price, where to find the first customers, a first message, and when to go on or stop.

Without a description every idea counts as suitable.

**Old evidence.** A post from 2018 shows that a need existed, not that it still does. Each quote gets the year it was written ([dates.py](dates.py)), from the date above it on the page, the number of a Reddit post, the address of an article, or the search result. Quotes more than three years old count for half.

**Search.** Workers search with the [Keenable](https://keenable.ai) API. It is free, and each result comes with passages copied from the page. Without a key it allows 1,000 searches an hour and a monthly amount it does not publish; a free key, pasted on the settings page, allows 100,000 searches a month. Both allow 10 searches a second; all workers together are held to 9. When Keenable refuses or is down, workers switch to Claude Code's built-in web search, and go back once Keenable answers again (checked every ten minutes while workers run). That search counts against the plan's limits, so the pause between generations is then three times as long, until Keenable answers again. The dashboard shows which search is in use.

Each worker gets at most 5 searches, so that it reads pages instead of piling up results. With a key, the pause between generations grows by itself when the searches would go over the free 100,000 a month; 40 workers per generation come to a pause of about 70 minutes. Before each generation the tool log is read for sites that refused nearly every fetch in the last 14 days (`sites.json`), so workers don't try to open them. Pages that a site's robots.txt closes to programs are not opened, and neither are job boards whose terms forbid it, such as Freelancer.com and the Dutch ones. Workers also get a short list of sites that gave good evidence for the same industry and language. Replies with damaged JSON are repaired by [jsonfix.py](jsonfix.py), or by one small model call if that fails.

**Languages.** Workers read and quote pages in any language, but everything written about an idea is in English. The prompts ask for that, and before judging, Haiku checks the new findings and translates any text a worker still wrote in another language ([prompts/translate.md](prompts/translate.md)). Quotes keep their own words, because they are checked against the page; the idea's page shows an English translation underneath. Quotes are translated during the rest between generations, the ideas in the pool first.

**Is it working?** The generations table shows the average score of the ten best ideas after each generation. It should rise.

To keep the search to one market, name it in the focus and list its regions in the grid. The judge then caps ideas that depend on another country's rules at 4, below the pool's minimum, and ideas without evidence from the market at 6. The first region in the list can get a fixed share of the exploring workers.

The grid lists, the exploit share, the minimum score, the share that starts from paid work, the ideas per cell and the rounds before resting are edited on the settings page; the dashboard shows the grid as a heatmap.

It runs on a Claude subscription through the Claude Code CLI. When the plan's usage limit is reached, it sleeps until the reset time and resumes where it stopped. Everything is stored in SQLite.

## Admin pages

`evolver.py serve` runs the loop and password-protected admin pages ([web.py](web.py)):

- **Dashboard**: what the loop is doing now, totals, the latest assessment, the best ideas, every generation, recent problems.
- **Ideas**: every idea in the pool, with buttons to vote. Each has its own page with its dossier, test plan and lineage.
- **Settings**: **Log in to Claude** links the subscription. The server runs the official `claude setup-token` in a pseudo-terminal ([claude_auth.py](claude_auth.py)), shows its claude.ai sign-in link, and types in the code you paste back; the one-year token it prints is stored with mode 0600 in the data directory. Also: the description of the person, the search key, focus, workers per generation, concurrency, interval, pause/resume, start now.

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
| `EVOLVER_SEARCHES_A_DAY` | 3100 | With a search key: the pause between generations grows to stay below this (0: no limit) |
| `EVOLVER_ELITE_MAX` | 500 | Safety cap on the idea pool |
| `EVOLVER_WORKER_MODEL` / `EVOLVER_STEER_MODEL` | haiku / claude-opus-5-6 | Claude Code model aliases or full model IDs |

## Known limits

- Many sites (Reddit, Trustpilot, G2, Capterra, Stack Exchange, Upwork, several job boards and forums) don't allow automated reading. They can only be quoted from the passages in the search results.
- Those passages are checked for the quote, not against the live page, so open the link before relying on one. Their year is known only if the search result gives one.
