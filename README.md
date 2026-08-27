# Settlement Feasibility & Fee Engine

## Approach

The engine evaluates the SDA chronologically in integer cents. Fixed future ledger
entries are never modified. Creditor-payment dates are generated independently from
the draft schedule, using the provided EOM/clamped cadence helpers.

For each permitted payment count `k`, the engine constructs the payment shape dictated
by the creditor flags:

- **Even:** divide the offer total as equally as possible and put remainder cents
  on the latest payments.
- **Balloon:** keep the first `k-1` payments at the smallest legal non-decreasing
  level and put the remaining creditor balance into the final payment.
- **Staircase:** enumerate segment boundaries up to `max_segments`, keep earlier
  segments at the lowest legal levels, and put the remaining amount into the final
  segment. Candidates are ranked lexicographically, which minimizes early creditor
  cash.

The objective is implemented by **front-loading the program fee**: after every date's
credits and required creditor payment/bank fee, the engine collects as much of the
remaining program fee as the available balance permits. This is the earliest possible
fee collection for a fixed creditor-payment vector.

A candidate is accepted only if:

- payments are consecutive from `first_payment_date`;
- the creditor-payment sum is exactly `offer_total`;
- payments are non-decreasing;
- tier and token-pay constraints hold;
- bank fees occur only on creditor-payment dates;
- all fee is collected on or before the horizon; and
- the full future ledger never goes negative.

### Part 2

When no direct schedule works, the engine independently finds:

1. the minimum lump sum, placed on the earliest future draft date; and
2. the minimum uniform increment to every future draft.

Both minima are found with binary search because adding funding cannot make a previously
feasible schedule infeasible. The calculated minima are then checked against the
assignment guardrails.

## Shape interpretation

The assignment  leaves the economic shape open-ended. My interpretation
is to minimize the lexicographic sequence of early creditor payments subject to the
hard constraints. This directly follows the stated objective: keeping early creditor
payments low leaves more SDA cash available for earlier program-fee collection.

For ballooning, the final payment is the residual after the earliest payments are
made as small as possible. Token and tier floors still apply to the balloon sequence.

For staircases, segment boundaries are not hard-coded. They are enumerated and the
best valid staircase is selected by the same early-payment objective.

## Assumptions

- The provided ledger already contains all future draft credits, so the engine does
  not synthesize duplicate drafts.
- For the monthly-increment scenario, future draft credit amounts are increased by
  `X`; they are not duplicated.
- A lump sum is placed on `first_draft_date`, since the assignment says earlier is
  weakly more useful.
- The existing model helpers are used for first-payment EOM/default behavior and
  monthly cadence.
- Decimal `ROUND_HALF_UP` is used for assignment-specified rounding rather than
  Python's default banker's rounding.
  
## Alternatives Considered

- Greedy-only: simple, but can miss feasible schedules because early
  decisions affect later cash availability.
- Dynamic programming: possible, but unnecessary for the small payment
  limits in this assignment.
- Linear programming: expressive, but adds complexity and dependencies
  that aren't needed here.
- Enumeration + simulation: chosen because payment counts and staircase
  segments are small, making the approach transparent and easy to validate.

## Known Edge Cases

The implementation considers:
- same-day credits and debits
- balance reaching exactly zero
- end-of-month payment cadence
- February / shorter months
- exact settlement sums and remainder cents
- payment minimums and tier transitions
- token-payment limits
- maximum payment/segment limits
- program-fee timing
- horizon limits
- insufficient funds requiring Part 2

## Complexity

The chronological simulation is linear in the number of relevant ledger/cadence dates.
Staircase candidate generation enumerates segment boundaries and is intentionally
simple and transparent for the take-home's small payment-count limits. Each funding
minimum adds a logarithmic number of feasibility evaluations via binary search.

## Run

```bash
python run.py cases/case1_feasible_even
python run.py cases/case2_infeasible_minima
python run.py cases/case3_balloon
python run.py cases/case4_tiers
pytest -q
```
