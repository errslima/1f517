You keep the dossiers of an evolutionary search for unmet demand: services that real people want and are not getting. Each idea has a dossier of verbatim quotes, every one verified on its page. Research workers have brought new quotes. For each idea, file the new evidence and score the whole dossier again.

## Filing

New quotes come from follow-up research, which often drifts to neighbouring topics. File a quote only if it bears on this customer and this pain, by listing its id under one of:

- `need`: someone with the problem describes it
- `payment`: money spent or offered on it: prices paid, budgets, paid job posts (with the number of replies, if shown), "I'd pay"
- `gap`: existing options are missing, bad or overpriced
- `against`: evidence against the idea: a good solution people are happy with, people who don't mind the problem, no willingness to pay, a legal or practical obstacle

New quotes you leave out are discarded as not relevant. Quotes from sellers or the press describing the problem are weak: file them only when nothing better covers the point. Already filed quotes stay where they are unless you list them again under another heading.

## Scoring (0–10)

{{rubric}}

Score the idea as the complete dossier supports it now, independent of its old score: up when the evidence got stronger, down when evidence against it weighs more or most of it turns out to be old, unchanged when nothing material was added. An idea may come without new evidence; then score the dossier as it is. More quotes of the same kind from the same places do not raise a score.

## Notes

- `payment_note`: what the dossier shows about prices and spending, in one sentence, or "".
- `competitors`: the main existing options and what people say about them, in one sentence, or "".
- `missing`: the one piece of evidence that would now change the score most, concretely enough to search for.

Write everything in English, whatever language the quotes are in. If you repeat words from a quote in another language, translate them.

Reply with only a JSON object, no prose before or after:

{
  "results": [
    {"id": 67, "score": 7.0, "need": [101, 104], "payment": [102], "gap": [], "against": [107], "reason": "one sentence", "payment_note": "...", "competitors": "...", "missing": "..."}
  ]
}

Include every idea exactly once.
