"""Settlement feasibility and fee engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


def _round_half_up_decimal(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _rounded_product(pct: float, cents: int) -> int:
    return _round_half_up_decimal(Decimal(str(pct)) * Decimal(cents))


def _offer_total(offer: Offer) -> int:
    return _rounded_product(offer.settlement_pct, offer.current_balance_cents)


def _program_fee(offer: Offer, rules: CreditorRules) -> int:
    return _rounded_product(rules.program_fee_pct, offer.original_balance_cents)


def _floor(position: int, rules: CreditorRules) -> int:
    """Hard floor for a 1-based creditor-payment position."""
    floor = rules.min_payment_cents
    for from_position, minimum in rules.min_payment_tiers:
        if position >= from_position:
            floor = max(floor, minimum)
    return floor


def _payment_floors(k: int, rules: CreditorRules) -> list[int]:
    return [_floor(i, rules) for i in range(1, k + 1)]


def _token_valid(payments: list[int], rules: CreditorRules) -> bool:
    base = rules.min_payment_cents
    return sum(p == base for p in payments) <= rules.max_token_pays


def _dates_for_offer(client: Client, offer: Offer) -> list[date]:
    first = offer.first_payment_date or default_first_payment_date(client)
    horizon = client.last_draft_date
    if first > horizon:
        return []
    # Generate enough dates, then retain dates <= horizon.
    months = (horizon.year - first.year) * 12 + horizon.month - first.month + 1
    return [d for d in monthly_payment_dates(first, months) if d <= horizon]


def _future_drafts(client: Client) -> list[date]:
    dates = []
    d = client.first_draft_date
    while d <= client.last_draft_date:
        dates.append(d)
        # draft schedule is monthly on draft_day; start date may be day-aligned.
        from feasibility.models import add_months
        d = add_months(d, 1)
        if d.day != client.draft_day:
            # add_months clamps, which is the sensible interpretation for months
            # without that day.
            pass
    return dates


def _ledger_balance_events(client: Client) -> dict[date, int]:
    """Return signed fixed future ledger activity, excluding pre-as-of entries."""
    events: dict[date, int] = {}
    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        signed = entry.amount_cents if entry.type == "credit" else -entry.amount_cents
        events[entry.date] = events.get(entry.date, 0) + signed
    return events


def _simulate(
    client: Client,
    payment_dates: list[date],
    payments: list[int],
    fee_by_date: dict[date, int],
    rules: CreditorRules,
) -> tuple[bool, list[ScheduleRow]]:
    """Simulate all fixed ledger activity and proposed activity chronologically."""
    payment_map = dict(zip(payment_dates, payments))
    fixed = _ledger_balance_events(client)

    # Proposed debits by date. Program fee may occur on cadence dates, including
    # fee-only dates. Bank fee exists only where creditor payment > 0.
    proposed: dict[date, tuple[int, int, int]] = {}
    for d in set(payment_dates) | set(fee_by_date):
        p = payment_map.get(d, 0)
        f = fee_by_date.get(d, 0)
        b = rules.bank_fee_cents if p > 0 else 0
        proposed[d] = (p, f, b)

    all_dates = sorted(set(fixed) | set(proposed))
    balance = client.current_balance_cents
    rows: list[ScheduleRow] = []

    for d in all_dates:
        # The assignment says all credits precede all debits on a date.
        balance += fixed.get(d, 0)
        p, f, b = proposed.get(d, (0, 0, 0))
        balance -= p + f + b
        if balance < 0:
            return False, []
        if d in proposed and (p > 0 or f > 0):
            rows.append(
                ScheduleRow(
                    d, p, f, b, balance
                )
            )

    # Fee must be fully collected and no scheduled activity may be past horizon.
    return True, rows


def _fee_front_load(
    client: Client,
    payment_dates: list[date],
    payments: list[int],
    rules: CreditorRules,
    total_fee: int,
) -> tuple[bool, list[ScheduleRow]]:
    """Allocate fee as early as possible while preserving feasibility.

    Given a fixed creditor-payment vector, each cadence date gets as much of the
    remaining program fee as the SDA balance permits. A fee-only date is allowed.
    """
    if not payment_dates:
        return False, []

    fixed = _ledger_balance_events(client)
    payment_map = dict(zip(payment_dates, payments))
    balance = client.current_balance_cents
    fee_left = total_fee
    fee_by_date: dict[date, int] = {}

    # Walk every date that can affect the balance. At each payment cadence date,
    # first apply credits, then creditor payment/bank fee, then take the maximum
    # possible fee. This is the lexicographic "earliest fee" objective.
    cadence_index = {d: i for i, d in enumerate(payment_dates)}
    all_dates = sorted(set(fixed) | set(payment_dates))

    for d in all_dates:
        balance += fixed.get(d, 0)

        if d in cadence_index:
            p = payment_map[d]
            b = rules.bank_fee_cents
            balance -= p + b
            if balance < 0:
                return False, []
            fee = min(fee_left, balance)
            fee_by_date[d] = fee
            balance -= fee
            fee_left -= fee
        if balance < 0:
            return False, []

    if fee_left:
        return False, []

    ok, rows = _simulate(client, payment_dates, payments, fee_by_date, rules)
    return ok, rows


def _even_payments(total: int, k: int, rules: CreditorRules) -> list[int] | None:
    q, r = divmod(total, k)
    payments = [q] * (k - r) + [q + 1] * r
    floors = _payment_floors(k, rules)
    if any(p < f for p, f in zip(payments, floors)):
        return None
    if not _token_valid(payments, rules):
        return None
    return payments


def _balloon_payments(total: int, k: int, rules: CreditorRules) -> list[int] | None:
    if k == 1:
        p = [total]
        return p if total >= _floor(1, rules) and _token_valid(p, rules) else None

    floors = _payment_floors(k, rules)
    # Keep early payments at the lowest common non-decreasing legal amount.
    level = max(floors[:-1])
    # Token rule may force later base-min payments above the base. If the common
    # level is the base, no more than max_token_pays early payments can equal it.
    if level == rules.min_payment_cents and k - 1 > rules.max_token_pays:
        level = rules.min_payment_cents + 1

    early_total = level * (k - 1)
    final = total - early_total
    if final < level or final < floors[-1]:
        return None
    payments = [level] * (k - 1) + [final]
    return payments if _token_valid(payments, rules) else None


def _staircase_candidates(total: int, k: int, rules: CreditorRules) -> list[list[int]]:
    """Enumerate compact staircase candidates and rank them lexicographically.

    The objective is to minimize early creditor outflow. With a small payment-count
    cap (the take-home's intended scale), enumerating segment boundaries and using
    the minimum legal level for each segment gives a transparent implementation.
    """
    max_segments = min(max(1, rules.max_segments), k)
    floors = _payment_floors(k, rules)
    candidates: list[list[int]] = []

    for segments in range(1, max_segments + 1):
        for cuts in combinations(range(1, k), segments - 1):
            bounds = (0,) + cuts + (k,)
            lengths = [bounds[i + 1] - bounds[i] for i in range(segments)]
            levels = []
            valid = True

            for s in range(segments):
                lo, hi = bounds[s], bounds[s + 1]
                level = max(floors[lo:hi])
                # If this segment would create too many token pays, raise the
                # level by one cent.
                if level == rules.min_payment_cents:
                    possible_tokens_before = sum(
                        p == rules.min_payment_cents
                        for p in levels
                    )
                    if possible_tokens_before + lengths[s] > rules.max_token_pays:
                        level += 1
                if s and level < levels[-1]:
                    level = levels[-1]
                levels.append(level)

            minimum_total = sum(n * level for n, level in zip(lengths, levels))
            if minimum_total > total:
                continue

            # Put residual into the last segment. Distributing it over that
            # segment as evenly as possible preserves non-decreasing order while
            # retaining the smallest possible prefix.
            residual = total - minimum_total
            last = levels[-1]
            n = lengths[-1]
            add_q, add_r = divmod(residual, n)
            last_level = last + add_q

            payments: list[int] = []
            for s, nseg in enumerate(lengths[:-1]):
                payments.extend([levels[s]] * nseg)
            if n:
                payments.extend([last_level] * (n - add_r))
                payments.extend([last_level + 1] * add_r)

            if len(payments) != k:
                continue
            if any(payments[i] < floors[i] for i in range(k)):
                valid = False
            if any(payments[i] < payments[i - 1] for i in range(1, k)):
                valid = False
            if sum(payments) != total:
                valid = False
            if len(set(payments)) > max_segments:
                valid = False
            if not _token_valid(payments, rules):
                valid = False
            if valid:
                candidates.append(payments)

    # Remove duplicates, rank by earliest creditor cash (lexicographic).
    unique = {tuple(c): c for c in candidates}
    return sorted(unique.values(), key=lambda x: tuple(x))


def _payment_candidates(total: int, k: int, rules: CreditorRules) -> list[tuple[str, list[int]]]:
    if rules.even_pays:
        p = _even_payments(total, k, rules)
        return [("even", p)] if p else []

    if rules.is_ballooning_allowed:
        p = _balloon_payments(total, k, rules)
        return [("balloon", p)] if p else []

    return [("staircase", p) for p in _staircase_candidates(total, k, rules)]


def _find_feasible_schedule(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
) -> Result | None:
    total = _offer_total(offer)
    fee = _program_fee(offer, rules)
    cadence = _dates_for_offer(client, offer)

    max_k = min(rules.max_terms, rules.max_payments, len(cadence))
    if max_k <= 0:
        return None

    # Smaller k is economically preferable when it can still satisfy the objective:
    # fewer bank fees and fewer creditor dates. Within a k, candidates are ranked
    # by their early creditor payments.
    for k in range(1, max_k + 1):
        dates = cadence[:k]
        for shape, payments in _payment_candidates(total, k, rules):
            ok, rows = _fee_front_load(client, dates, payments, rules, fee)
            if ok:
                return Result(True, shape, rows, None)

    return None


def _client_with_lump(client: Client, amount: int, when: date) -> Client:
    from dataclasses import replace
    from feasibility.models import LedgerEntry
    return replace(
        client,
        ledger=client.ledger + [LedgerEntry(when, amount, "credit")],
    )


def _client_with_monthly_increment(client: Client, increment: int) -> Client:
    from dataclasses import replace
    from feasibility.models import LedgerEntry, add_months

    # The assignment says future drafts are already credits in the ledger. Replace
    # those future draft credits with the increased amount rather than duplicating.
    future_dates = []
    d = client.first_draft_date
    while d <= client.last_draft_date:
        future_dates.append(d)
        d = add_months(d, 1)

    future_set = set(future_dates)
    new_ledger = []
    for e in client.ledger:
        if e.date in future_set and e.date > client.as_of_date and e.type == "credit":
            new_ledger.append(LedgerEntry(e.date, e.amount_cents + increment, "credit"))
        else:
            new_ledger.append(e)

    return replace(client, ledger=new_ledger)


def _minimum_by_binary_search(
    feasible_fn,
    upper: int,
) -> int:
    if feasible_fn(0):
        return 0
    if not feasible_fn(upper):
        return upper + 1
    lo, hi = 1, upper
    while lo < hi:
        mid = (lo + hi) // 2
        if feasible_fn(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate an offer."""
    direct = _find_feasible_schedule(client, offer, rules)
    if direct is not None:
        return direct

    total = _offer_total(offer)
    lump_cap = _rounded_product(0.65, total)
    increment_cap = max(
        10000,
        _rounded_product(0.40, client.draft_amount_cents),
    )

    earliest = client.first_draft_date

    def lump_feasible(amount: int) -> bool:
        return _find_feasible_schedule(
            _client_with_lump(client, amount, earliest), offer, rules
        ) is not None

    lump_min = _minimum_by_binary_search(lump_feasible, lump_cap)
    lump_within = lump_min <= lump_cap
    lump_reason = "" if lump_within else f"minimum lump sum exceeds guardrail of {lump_cap} cents"

    def increment_feasible(amount: int) -> bool:
        return _find_feasible_schedule(
            _client_with_monthly_increment(client, amount), offer, rules
        ) is not None

    increment_min = _minimum_by_binary_search(increment_feasible, increment_cap)
    increment_within = increment_min <= increment_cap
    increment_reason = (
        "" if increment_within
        else f"minimum monthly increment exceeds guardrail of {increment_cap} cents"
    )

    # Number of future drafts affected: all draft dates after as_of_date.
    num_drafts = len([
        d for d in _future_drafts(client)
        if d > client.as_of_date
    ])

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=FundsOption(
                amount_cents=lump_min,
                within_guardrail=lump_within,
                reason=lump_reason,
                date=earliest,
            ),
            monthly_increment=FundsOption(
                amount_cents=increment_min,
                within_guardrail=increment_within,
                reason=increment_reason,
                num_drafts=num_drafts,
            ),
        ),
    )
