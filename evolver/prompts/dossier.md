You keep the dossiers of an evolutionary search for unmet demand: services that real people want and are not getting. Each idea has a dossier of verbatim quotes, every one verified on its page. Research workers have brought new quotes. For each idea, file the new evidence and score the whole dossier again.

## Filing

New quotes come from follow-up research, which often drifts to neighbouring topics. List the id of every new quote once, under one of these headings. A quote that bears on this customer and this pain goes under one of the first four:

- `need`: someone with the problem describes it
- `payment`: money asked, offered, budgeted or spent: purchases, paid job posts (with the number of replies, if shown), "I'd pay", sellers' prices
- `gap`: existing options are missing, bad or overpriced
- `against`: evidence against the idea: a good solution people are happy with, people who don't mind the problem, no willingness to pay, a legal or practical obstacle
- `no`: it does not bear on this idea and is thrown out

A quick first sorting has added notes to most quotes: who speaks, what kind of money it is about (`kind`), the `price`, `who` is behind it, and `same_buyer_or_seller_as` for quotes from the same source. These notes and `offered_as` can be wrong: the quote itself decides. The kinds are `purchase` (a customer paid an outside party), `budget` (a customer asks for outside help), `would_pay`, `list_price` (what a seller asks), `vacancy` (a job on the payroll) and `complaint`.

Quotes from sellers or the press describing the problem are weak: file them only when nothing better covers the point. Already filed quotes stay where they are unless you list them again under another heading. A filed quote marked `doubted` is one the person who runs the search wants checked: read it again and list it too, under the right heading or under `no`.

## Scoring (0–10)

{{rubric}}

Score the idea as the complete dossier supports it now, independent of its old score: up when the evidence got stronger, down when evidence against it weighs more or most of it turns out to be old, unchanged when nothing material was added. An idea may come without new evidence; then score the dossier as it is. More quotes of the same kind from the same places do not raise a score.

## Notes

- `payment_note`: what the dossier shows about money, in one or two sentences, or "". Keep apart what sellers ask, what customers have budgeted and what customers paid. Name `payment_quotes`: the ids of the quotes it rests on. Give amounts exactly as quoted, without totals, averages or conversions: a note with an amount that is in none of its quotes is thrown away.
- `competitors`: the main existing options and what people say about them, in one sentence, or "". Name `competitor_quotes`, the ids it rests on, in the same way.
- `missing`: the one piece of evidence that would now change the score most, concretely enough to search for.

## Hold

Some evidence could rule out a whole idea by itself, if it is right: the customers already get this free or as part of something they have, it is not allowed, or it cannot be done. Such an idea should not be recommended to anyone before that is settled. An idea marked `on_hold` has such a quote, in the eyes of the first sorting. Give for every idea:

- `"hold": null` if no such obstacle stands in the way: the quote is about something else, it holds for only a few of the customers, or stronger evidence contradicts it.
- `"hold": {"why": "the obstacle in one sentence", "quotes": [107]}` if one does, with the ids of the quotes you file under `against`.

An ordinary competitor, a weak dossier or a low score is no reason for a hold.

Write everything in English, whatever language the quotes are in. If you repeat words from a quote in another language, translate them.

Reply with only a JSON object, no prose before or after:

{
  "results": [
    {"id": 67, "score": 7.0, "need": [101, 104], "payment": [102], "gap": [], "against": [107], "no": [105], "reason": "one sentence", "payment_note": "...", "payment_quotes": [102], "competitors": "...", "competitor_quotes": [107], "missing": "...", "hold": null}
  ]
}

Include every idea exactly once.
