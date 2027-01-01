"""What a test earns. The same sums for an estimate and for what really happened, so that the two can be compared.

Everything goes in and comes out in whole cents and minutes. Fractions are kept until the end and rounded once, to the nearest
cent; only the minimum fee is rounded up, because a cent less would miss the target. The results are before tax. This module knows nothing of the rest of Evolver.

One set of inputs, a dict:
  approached       buyers contacted
  sales            orders
  fee_cents        price per sale
  receipts_cents   money received less refunds; if it is not there, it is sales × fee
  minutes          {category: minutes} for the whole test, sales talks that led to nothing included
  costs            {category: cents} for the whole test
  days_to_payment  from the start of the test to the first payment
A key that is missing or None is unknown, and so is every result that needs it. The same goes for a category that is None.
An empty `minutes` or `costs` is zero.
"""

from __future__ import annotations

import math
from fractions import Fraction


def rounded(value: Fraction | int) -> int:
    """To whole cents, halves away from zero."""
    size = int(abs(value) + Fraction(1, 2))
    return size if value >= 0 else -size


def total(parts: dict | None) -> int | None:
    """The sum of the categories; unknown if one of them is."""
    return None if parts is None or None in parts.values() else sum(parts.values())


def work_out(inputs: dict, target_cents: int | None) -> dict:
    """The results of one set of inputs at this hourly target, in cents and minutes. None is unknown.

      receipts      money in, less refunds
      costs         all costs together
      contribution  receipts − costs
      minutes       all time together
      per_hour      contribution ÷ hours; unknown without any hours
      surplus       contribution − hours × target
      minimum_fee   (costs + hours × target) ÷ sales; unknown without a sale"""
    sales, fee = inputs.get("sales"), inputs.get("fee_cents")
    receipts = inputs.get("receipts_cents")
    if receipts is None and sales is not None and (fee is not None or sales == 0):
        receipts = sales * (fee or 0)
    minutes, costs = total(inputs.get("minutes")), total(inputs.get("costs"))
    contribution = None if receipts is None or costs is None else receipts - costs
    time = None if minutes is None or target_cents is None else Fraction(minutes * target_cents, 60)  # what the hours should earn
    return {
        "receipts": receipts, "costs": costs, "contribution": contribution, "minutes": minutes,
        "per_hour": rounded(Fraction(contribution * 60, minutes)) if contribution is not None and minutes else None,
        "surplus": rounded(contribution - time) if contribution is not None and time is not None else None,
        "minimum_fee": math.ceil((costs + time) / sales) if costs is not None and time is not None and sales else None,
    }
