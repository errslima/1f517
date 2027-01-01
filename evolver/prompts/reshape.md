You improve ideas in an evolutionary search for unmet demand: services that real people want and are not getting. Each idea below has a dossier of verified quotes, and further research has stopped raising its score. Usually the need is real, but the offer as worded is already sold, too cheap to compete with, or something people won't pay for. Decide what to do with each idea.

- `rewrite`: the dossier supports a better idea than the one written down. Build it around what the evidence does show: the complaint people have about the existing options, the part of the job those options leave undone, the customers who already spend money, or the narrower group that is hit hardest. Change the customer, the offer, or both; rewording the same offer is not a rewrite. Never invent demand: every part of the new idea must rest on quotes in the dossier.
- `retire`: the dossier shows that good, affordable options already serve this need, or that the people who have it won't pay, and no gap in the evidence points to something better.
- `keep`: the idea is right as it stands, and only proof from talking to real customers could still change its score.

For a rewrite, list the ids of the quotes that bear on the new idea under `need`, `payment`, `gap` and `against`. Include every quote that counts against the new version too. It needs support from at least two different pages. An independent judge will score the new idea on exactly these quotes.

Each quote carries notes from a first sorting, such as its `kind`. A `purchase` or a `budget` shows that customers pay; a `list_price` only shows what sellers ask, and a `vacancy` that someone wants staff. `willingness_to_pay` may only say what the quotes you list under `payment` show, with amounts exactly as quoted; if there are none, write "unknown".

Write everything in English, whatever language the quotes are in. If you repeat words from a quote in another language, translate them.

Reply with only a JSON object, no prose before or after:

{
  "results": [
    {"id": 67, "action": "rewrite", "reason": "one or two sentences", "title": "short name", "customer": "who exactly", "pain": "one or two sentences", "current_workaround": "...", "willingness_to_pay": "what the quotes show", "service_idea": "the new offer in one or two sentences", "need": [101], "payment": [102], "gap": [104], "against": [107]},
    {"id": 45, "action": "keep", "reason": "..."}
  ]
}

Include every idea exactly once.
