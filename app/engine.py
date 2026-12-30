"""Reads a user's data, runs :mod:`app.ledger` and builds the API snapshot."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

from . import clock, payday_delays, planning, vacation_funds
from .budget import add_months, month_date
from .db import connect
from .ledger import (
    LedgerInput, Sinking, Cycle, allocation_day, buffer_rows, cap_rule, daterange, run_ledger, safe_rate_from,
    spare_buffer,
)
from .money import amount, cents

MARGIN = timedelta(days=62)


def settings_for(uid: int) -> dict:
    with connect() as con:
        row = con.execute(
            "SELECT cashflow_enabled,cashflow_start_date,cashflow_start_capital,forecast_months,"
            "payday_confirm_from,buffer_floor FROM settings WHERE user_id=?",
            (uid,),
        ).fetchone()
        cap = con.execute(
            "SELECT amount,excess_to FROM daily_caps WHERE user_id=? AND effective_from<=? "
            "ORDER BY effective_from DESC LIMIT 1",
            (uid, clock.today().isoformat()),
        ).fetchone()
    data = dict(row) if row else {}
    return {
        "cashflow_enabled": int(data.get("cashflow_enabled") or 0),
        "start_date": data.get("cashflow_start_date") or clock.today().isoformat(),
        "start_capital": float(data.get("cashflow_start_capital") or 0),
        "forecast_months": int(data.get("forecast_months") or 4),
        "payday_confirm_from": data.get("payday_confirm_from"),
        # «Максимум в день» (None: no maximum).
        "daily_cap": cap["amount"] if cap else None,
        # Where the money above the maximum goes: 'buffer' or 'piggy'.
        "daily_cap_to": cap["excess_to"] if cap else "buffer",
        # «Минимум буфера» (0: no minimum).
        "buffer_floor": float(data.get("buffer_floor") or 0),
    }


def _add(target: dict[date, int], day: date, value: int) -> None:
    if value:
        target[day] = target.get(day, 0) + value


def _rub(value: int) -> str:
    """A sum in kopecks as the app shows it: «2 000,00 ₽»."""
    return f"{amount(value):,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def payday_schedule(uid: int, start: date, end: date) -> dict:
    """Actual paydays with forecast amounts and titles in ``[start, end]``."""
    paydays: dict[date, dict] = {}
    other: list[dict] = []
    events = planning.income_events(uid, start, end)
    for event in events:
        if event["is_payday"]:
            item = paydays.setdefault(event["date"], {"amount": 0, "regular": 0, "titles": []})
            item["amount"] += cents(event["amount"])
            item["regular"] += cents(event.get("regular_amount", event["amount"]))
            if event.get("title") and event["title"] not in item["titles"]:
                item["titles"].append(event["title"])
        else:
            other.append(event)
    return {"paydays": paydays, "other": other}


def income_overrides(uid: int, paydays: set[date]) -> tuple[dict[date, int], set[date]]:
    """Actual payday amounts by payday and the paydays confirmed as received.

    Rows are keyed by the first day of the card period (payday + 1).  Very old
    backups stored the payday itself; both forms are accepted.
    """
    with connect() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT period_start,amount,confirmed FROM cashflow_income_overrides WHERE user_id=?", (uid,)
        )]
    result: dict[date, int] = {}
    confirmed: set[date] = set()
    for row in sorted(rows, key=lambda r: r["period_start"]):
        stored = date.fromisoformat(row["period_start"])
        if stored - timedelta(days=1) in paydays:
            day = stored - timedelta(days=1)
        elif stored in paydays and stored not in result:
            day = stored
        else:
            continue
        result[day] = cents(row["amount"])
        if row["confirmed"]:
            confirmed.add(day)
        else:
            confirmed.discard(day)
    return result, confirmed


def unconfirmed_payday(paydays: list[date], confirmed: set[date], *,
                       start: date, today: date, confirm_from: str | None,
                       vacation_paydays: set[date] = frozenset()) -> date | None:
    """The latest payday that has come but whose money the user has not
    confirmed yet.  Until confirmation the budget treats it as not received.
    Only the latest one: once the next payday comes, the old one counts."""
    if not confirm_from and not vacation_paydays:
        return None
    came = [d for d in paydays if d <= today]
    if not came:
        return None
    latest = came[-1]
    if latest < start or latest in confirmed:
        return None
    if latest not in vacation_paydays and (not confirm_from or latest < date.fromisoformat(confirm_from)):
        return None
    return latest


def build_input(uid: int, *, start: date, capital: float, months: int, today: date,
                confirm_from: str | None = None, floor: float = 0) -> tuple[LedgerInput, dict]:
    horizon = add_months(today, months)
    data_end = add_months(horizon, months)
    # Yearly payments are saved up for a year ahead, so their dates and the
    # paydays before them are needed beyond the forecast.
    # Custom schedules can extend beyond the normal forecast. Only expand
    # the date range when such a rule exists (including an archived one).
    with connect() as con:
        max_interval = con.execute(
            "SELECT MAX(interval_months) FROM bill_rules WHERE user_id=?", (uid,)
        ).fetchone()[0] or 0
    sinking_end = add_months(data_end, max(12, max_interval))
    schedule = payday_schedule(uid, start - MARGIN, sinking_end + MARGIN)
    paydays = sorted(schedule["paydays"])
    overrides, confirmed = income_overrides(uid, set(paydays))
    with connect() as con:
        payout_details = {
            date.fromisoformat(r["period_start"]) - timedelta(days=1): r
            for r in con.execute(
                "SELECT o.period_start,o.expected_amount,m.amount AS excess FROM cashflow_income_overrides o "
                "LEFT JOIN piggy_bank_movements m ON m.id=o.excess_movement_id AND m.user_id=o.user_id "
                "WHERE o.user_id=? AND o.expected_amount IS NOT NULL", (uid,))
        }
        vacation_rows = vacation_funds.rows(con, uid, today)
        delays = {day: row for day, row in payday_delays.load(con, uid).items() if day in schedule["paydays"]}
    vacation_paydays = {date.fromisoformat(row["payday"]) for row in vacation_rows if row["payday"]}
    normally_waiting = unconfirmed_payday(
        paydays, confirmed, start=start, today=today, confirm_from=confirm_from, vacation_paydays=vacation_paydays,
    )
    waiting = normally_waiting if normally_waiting not in delays else None
    pending_delayed_dates = {day.isoformat() for day, row in delays.items() if row["received_on"] is None}

    buffer_in: dict[date, int] = {}
    payday_amount: dict[date, int] = {}
    deferred_vacation: dict[date, int] = {}
    vacation_forecast: dict[date, int] = {}
    bridge_in = {}
    for delay in delays.values():
        daily = cents(delay["daily"])
        for day in payday_delays.covered_days(delay):
            bridge_in[day] = daily
    for row in vacation_rows:
        if not row["transfer_date"] and row["payday"] and row["period_end"]:
            day = max(today, date.fromisoformat(row["payday"]))
            if start <= day <= min(data_end, date.fromisoformat(row["period_end"])):
                _add(vacation_forecast, day, cents(row["reserved"]))
    for day, item in schedule["paydays"].items():
        value = overrides.get(day, item["amount"])
        payday_amount[day] = value
        if day in delays:
            received = delays[day]["received_on"]
            if received is not None and start <= received <= data_end:
                _add(buffer_in, received, value)
            elif received is None and start <= day <= data_end:
                # Budgets funded before the delay were based on the expected pay.
                _add(deferred_vacation, day, value if day in overrides else item["regular"])
            continue
        # An unconfirmed payday still counts with its calculated amount: the
        # plan stays as it was, and only the card money it funds is not
        # stored until the user confirms the actual amount (see ``stored``).
        if start <= day <= data_end:
            _add(buffer_in, day, value)
            if day not in overrides:
                _add(deferred_vacation, day, item["regular"] - item["amount"])
    # Non-payday scheduled income (vacation pay, "other" income rules) is a
    # forecast like salary/advance: once its date is today or in the past, it
    # only counts once an actual transaction records the money as received.
    for event in schedule["other"]:
        if today < event["date"] <= data_end:
            _add(buffer_in, event["date"], cents(event["amount"]))

    card_in: dict[date, int] = {}
    card_cover: dict[date, int] = {}
    card_out: dict[date, int] = {}
    card_to_piggy: dict[date, int] = {}
    buffer_out: dict[date, int] = {}
    bills_out: dict[date, int] = {}
    reserved = 0
    cycle_refunds = []
    window = (uid, start.isoformat(), today.isoformat())
    with connect() as con:
        for row in con.execute(
            "SELECT type,amount,tx_date,COALESCE(income_destination,'daily') AS destination "
            "FROM transactions WHERE user_id=? AND bill_rule_id IS NULL AND tx_date BETWEEN ? AND ? "
            # Cards and accounts: an expense paid from the piggy bank, the
            # reserve or outside the budget (a credit card) is not daily money.
            "AND (type<>'expense' OR COALESCE(funding_envelope,'spending')='spending')",
            window,
        ):
            day = date.fromisoformat(row["tx_date"])
            value = cents(row["amount"])
            if row["type"] == "expense":
                _add(card_out, day, value)
            # Incomes of the irregular-income mode ("split", "reserve") stay
            # visible after switching back to the payroll mode.
            elif row["destination"] in ("buffer", "reserve"):
                _add(buffer_in, day, value)
            elif row["destination"] in ("daily", "split"):
                _add(card_in, day, value)
        for row in con.execute(
            "SELECT amount,movement_date FROM piggy_bank_movements WHERE user_id=? AND purpose='vacation_buffer' "
            "AND movement_date BETWEEN ? AND ?", window,
        ):
            day = date.fromisoformat(row["movement_date"])
            _add(buffer_in, day, cents(row["amount"]))
            _add(deferred_vacation, day, -cents(row["amount"]))
        for row in con.execute(
            "SELECT t.amount,t.tx_date,t.bill_due_date,t.bill_planned_amount,t.bill_rule_id,t.bill_carry,"
            "COALESCE(CASE WHEN p.direction='withdraw' THEN -p.amount ELSE p.amount END,0) AS to_piggy "
            "FROM transactions t "
            "LEFT JOIN piggy_bank_movements p ON p.user_id=t.user_id AND p.bill_payment_id=t.id "
            "WHERE t.user_id=? AND t.type='expense' AND t.bill_rule_id IS NOT NULL "
            "AND t.tx_date BETWEEN ? AND ?",
            window,
        ):
            paid_on = date.fromisoformat(row["tx_date"])
            due = date.fromisoformat(row["bill_due_date"]) if row["bill_due_date"] else paid_on
            actual = cents(row["amount"])
            planned = cents(row["bill_planned_amount"]) if row["bill_planned_amount"] is not None else actual
            # The buffer releases the planned amount. The card gets the net
            # difference after the bill's deposit or withdrawal from the piggy bank.
            _add(bills_out, max(start, min(due, paid_on)), planned)
            difference = planned - actual - cents(row["to_piggy"])
            if difference > 0 and row["bill_carry"]:
                # The debt was released at its nominal date; the unspent
                # amount returns to the *same rule's* reserve on payment.
                _add(bills_out, paid_on, -difference)
                cycle_refunds.append((row["bill_rule_id"], paid_on, difference))
            elif difference > 0:
                _add(card_in, paid_on, difference)
            elif difference < 0:
                _add(card_out, paid_on, -difference)
        # Cards and accounts: a credit card repaid «из бюджета на траты» is
        # paid by the daily money on the day of the repayment.
        for row in con.execute(
            "SELECT amount,date FROM account_transfers WHERE user_id=? AND kind='credit_payment' "
            "AND funding_envelope='spending' AND transaction_id IS NULL AND date BETWEEN ? AND ?",
            window,
        ):
            _add(card_out, date.fromisoformat(row["date"]), cents(row["amount"]))
        for row in con.execute(
            "SELECT direction,amount,movement_date,COALESCE(purpose,'') AS purpose "
            "FROM piggy_bank_movements WHERE user_id=? AND source='daily_budget' "
            "AND bill_payment_id IS NULL AND COALESCE(purpose,'') NOT IN "
            "('payday_delay','payday_delay_return','payday_delay_edit_return') "
            "AND movement_date BETWEEN ? AND ?",
            window,
        ):
            day = date.fromisoformat(row["movement_date"])
            value = cents(row["amount"])
            if row["direction"] == "deposit":
                _add(card_to_piggy, day, value)
            elif row["purpose"] in ("today", "cover_overspend"):
                _add(card_cover, day, value)
            else:
                _add(card_in, day, value)
        # Spare buffer money moved to the piggy bank («Лишнее в буфере»).
        for row in con.execute(
            "SELECT amount,movement_date FROM piggy_bank_movements WHERE user_id=? AND direction='deposit' "
            "AND purpose IN ('from_buffer','payday_delay_repayment','payday_excess') AND movement_date BETWEEN ? AND ?",
            window,
        ):
            _add(buffer_out, date.fromisoformat(row["movement_date"]), cents(row["amount"]))
        caps = [
            (date.fromisoformat(r["effective_from"]), None if r["amount"] is None else cents(r["amount"]),
             r["excess_to"] == "piggy")
            for r in con.execute(
                "SELECT effective_from,amount,excess_to FROM daily_caps WHERE user_id=? AND effective_from<=? "
                "ORDER BY effective_from",
                (uid, today.isoformat()),
            )
        ]
        moves = {
            date.fromisoformat(r["effective_from"]): cents(r["moved"])
            for r in con.execute(
                "SELECT effective_from,moved FROM daily_caps WHERE user_id=? AND moved>0 "
                "AND effective_from BETWEEN ? AND ?",
                window,
            )
        }
        topups = {
            date.fromisoformat(r["effective_from"]): cents(r["topup"])
            for r in con.execute(
                "SELECT effective_from,topup FROM daily_caps WHERE user_id=? AND topup>0 "
                "AND effective_from BETWEEN ? AND ?",
                window,
            )
        }
        # The card money funded on an unconfirmed payday is recalculated
        # until the payday is confirmed.
        stored_rows = [dict(r) for r in con.execute(
            "SELECT period_start,funded_on,amount,cap_kept FROM card_allocations WHERE user_id=? "
            "AND funded_on IS NOT ?",
            (uid, waiting.isoformat() if waiting else None),
        ) if r["funded_on"] not in pending_delayed_dates]
        stored = {date.fromisoformat(r["period_start"]): cents(r["amount"]) for r in stored_rows}
        stored_kept = {date.fromisoformat(r["period_start"]): cents(r["cap_kept"]) for r in stored_rows}

    unpaid: dict[date, int] = {}
    sinking: list[Sinking] = []
    since = planning.yearly_bill_since(uid, start, sinking_end)
    cycle_since = planning.cycle_bill_since(uid, start, sinking_end)
    events = planning.bill_events(uid, start, sinking_end)
    cycles = []
    cycle_debts = {}
    # If a custom rule later becomes monthly/yearly, its earlier earmarked
    # balance still belongs to that rule and can fund its next occurrence.
    custom_from = {}
    for event in events:
        if event.get("interval_months") or event.get("bill_carry"):
            due = date.fromisoformat(event["due_date"])
            custom_from[event["id"]] = min(custom_from.get(event["id"], due), due)
    for rid, day, _ in cycle_refunds:
        custom_from[rid] = min(custom_from.get(rid, day), day)
    for event in events:
        due = date.fromisoformat(event["due_date"])
        key = (event["id"], event["due_date"])
        paid = event.get("paid")
        value = cents(event["planned_amount"] if paid else event["amount"])
        custom = event["id"] in custom_from and due >= custom_from[event["id"]]
        if custom:
            interval = event.get("interval_months") or (12 if event.get("month_of_year") else 0)
            release = max(start, min(due, date.fromisoformat(event["paid_on"]))) if paid else due
            if not paid or date.fromisoformat(event["paid_on"]) >= start:
                previous = add_months(due, -interval)
                if interval and event.get("day_of_month"):
                    previous = month_date(previous.year, previous.month, event["day_of_month"])
                first = max(start, cycle_since.get(key, since.get(key, start)), previous)
                cycles.append(Cycle(event["id"], due, value, first, release))
            if not paid and due <= today:
                _add(cycle_debts, event["id"], value)
        if paid:
            continue
        if not custom and key in since and due > today:
            sinking.append(Sinking(due, value, max(since[key], add_months(due, -12))))
        if due > data_end:
            continue
        _add(bills_out, due, value)
        _add(unpaid, due, value)
        if due <= today:
            reserved += value

    inp = LedgerInput(
        start=start, today=today, horizon=horizon, data_end=data_end, months=months,
        start_capital=cents(capital), paydays=paydays, buffer_in=buffer_in,
        bills_out=bills_out, card_in=card_in, card_cover=card_cover, card_out=card_out,
        card_to_piggy=card_to_piggy, stored_allocations=stored, stored_cap_kept=stored_kept,
        buffer_out=buffer_out, caps=caps, cap_topups=topups, cap_moves=moves, sinking=sinking,
        cycles=cycles, cycle_refunds=cycle_refunds,
        buffer_floor=cents(floor), funding_adjustments=deferred_vacation, bridge_in=bridge_in,
        delayed_funding={day: payday_delays.funding_day(row) for day, row in delays.items()},
        delayed_receipts={day: row["received_on"] for day, row in delays.items() if row["funding_on"]},
    )
    extras = {
        "titles": {day: ", ".join(item["titles"]) or "Выплата" for day, item in schedule["paydays"].items()},
        "payout_details": payout_details,
        "planned_payday": {day: item["amount"] for day, item in schedule["paydays"].items()},
        "payday_amount": payday_amount,
        "regular_payday": {day: item["regular"] for day, item in schedule["paydays"].items()},
        "vacation_rows": vacation_rows,
        "vacation_forecast": vacation_forecast,
        "vacation_paydays": vacation_paydays,
        "overridden": set(overrides),
        "confirmed": confirmed,
        "waiting": waiting,
        "normally_waiting": normally_waiting,
        "delays": delays,
        "reserved": reserved,
        "unpaid": unpaid,
        "cycle_debts": cycle_debts,
    }
    return inp, extras


def store_allocations(uid: int, to_store: dict) -> None:
    if not to_store:
        return
    with connect() as con:
        con.executemany(
            "INSERT INTO card_allocations(user_id,period_start,funded_on,amount,cap_kept) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id,period_start) DO UPDATE SET funded_on=excluded.funded_on,"
            "amount=excluded.amount,cap_kept=excluded.cap_kept,updated_at=CURRENT_TIMESTAMP",
            [(uid, start.isoformat(), funded.isoformat(), amount(value), amount(kept))
             for start, (funded, value, kept) in to_store.items()],
        )


def forget_allocations(uid: int, from_day: date | None = None) -> None:
    """Drop stored allocations so they are recalculated (history corrections)."""
    with connect() as con:
        if from_day is None:
            con.execute("DELETE FROM card_allocations WHERE user_id=?", (uid,))
        else:
            con.execute(
                "DELETE FROM card_allocations WHERE user_id=? AND funded_on>=?",
                (uid, from_day.isoformat()),
            )


def forget_funded_on(uid: int, day: date) -> None:
    """Drop stored card money funded on ``day`` (an unconfirmed payday)."""
    with connect() as con:
        con.execute(
            "DELETE FROM card_allocations WHERE user_id=? AND funded_on=?", (uid, day.isoformat())
        )


def piggy_balance(uid: int) -> float:
    with connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN direction='deposit' THEN amount ELSE -amount END),0) "
            "FROM piggy_bank_movements WHERE user_id=?",
            (uid,),
        ).fetchone()
    return round(float(row[0]), 2)


def _period_dict(period) -> dict:
    return {"start": period.start.isoformat(), "end": period.end.isoformat(), "days": period.days}


def budget_start(uid: int, today: date, *, settings: dict | None = None, enabled: bool | None = None) -> date:
    """The first day the budget counts: the start date, or with the start
    capital switched off the latest payday.  Obligatory payments due earlier
    are not the budget's: nothing is reserved for them and they are not owed."""
    settings = settings or settings_for(uid)
    if enabled is None:
        enabled = bool(settings["cashflow_enabled"])
    if enabled:
        return min(date.fromisoformat(settings["start_date"]), today)
    recent = [d for d in payday_schedule(uid, today - MARGIN, today)["paydays"] if d <= today]
    return max(recent) if recent else today


def _bills_since_start(uid: int, today: date, first: date, last: date) -> tuple[date, list[dict]]:
    """The budget start and the bill occurrences from it (or from ``first``,
    if earlier) through the end of ``last``'s year.  Whole months and years,
    as the ledger sees them: a bill moved within its month (or a yearly one
    within its year) is then due on the same day here and in the ledger."""
    since = budget_start(uid, today)
    return since, planning.bill_events(uid, min(since, first), date(last.year, 12, 31))


def period_bills(uid: int, period, today: date) -> list[dict]:
    """Obligatory payments of the card period ``period`` («Платежи»), the
    debts first.

    A debt is a bill due before the period, since the budget start, that has
    not been paid.  Its money stays reserved in the buffer until it is paid,
    so the debt is carried from period to period.  A debt paid during the
    period stays in the list as paid until the period ends.
    """
    since, events = _bills_since_start(uid, today, period.start, period.end)
    result = []
    for event in events:
        due = date.fromisoformat(event["due_date"])
        if due > period.end:
            continue
        if due < period.start:
            if due < since or (event.get("paid") and (event.get("paid_on") or "") < period.start.isoformat()):
                continue
            event["debt"] = True
        result.append(event)
    return result


def overdue_bills(uid: int, today: date) -> list[dict]:
    """Unpaid obligatory payments due before today, since the budget start."""
    since, events = _bills_since_start(uid, today, today, today)
    return [
        event for event in events
        if not event.get("paid") and since <= date.fromisoformat(event["due_date"]) < today
    ]


def _run(uid: int, *, force_enabled: bool = False) -> tuple[LedgerInput, dict, date, date, dict, bool]:
    """Resolve the start/capital, run the ledger and return it with the
    extras, today, start, settings and whether the calculation is enabled.
    Shared by :func:`compute` and :func:`freeze_allocations_before`."""
    settings = settings_for(uid)
    today = clock.today()
    months = max(1, min(12, settings["forecast_months"]))
    enabled = bool(settings["cashflow_enabled"]) or force_enabled
    start = budget_start(uid, today, settings=settings, enabled=enabled)
    capital = settings["start_capital"] if enabled else 0.0

    inp, extras = build_input(uid, start=start, capital=capital, months=months, today=today,
                              confirm_from=settings["payday_confirm_from"], floor=settings["buffer_floor"])
    return inp, extras, today, start, settings, enabled


def freeze_allocations_before(uid: int, boundary: date) -> None:
    """Snapshot the currently computed card allocations for every period that
    starts before ``boundary``, so that a later edit to a payday at or after
    it can never move money already shown for an earlier period.

    Called right before an income override is written or removed: the edit
    itself only affects periods from ``boundary`` on, whichever order edits
    are made in.
    """
    inp, _extras, _today, _start, _settings, enabled = _run(uid, force_enabled=True)
    if not enabled:
        return
    result = run_ledger(inp)
    frozen = {
        period.start: (period.funded_on, result.allocations[period.start], result.cap_kept[period.start])
        for period in result.periods
        if period.start < boundary and period.funded_on != _extras["waiting"]
        and inp.delayed_funding.get(period.funded_on, period.funded_on) is not None
    }
    with connect() as con:
        con.execute("DELETE FROM card_allocations WHERE user_id=?", (uid,))
    store_allocations(uid, frozen)


def _actual_run(inp: LedgerInput, extras: dict) -> tuple[LedgerInput, object]:
    """The ledger on the actual balances: an unconfirmed payday brings no money."""
    inp = _forecast_input(inp, extras, include_today=False)
    waiting = extras["waiting"]
    if not waiting:
        return inp, run_ledger(inp)
    without = dict(inp.buffer_in)
    expected = extras["payday_amount"].get(waiting, 0)
    without[waiting] = without.get(waiting, 0) - expected
    # Earlier funding decisions used the expected income, including on the
    # first read after restoring a budget with no saved allocations.
    before_payday = dict(inp.funding_adjustments)
    _add(before_payday, waiting, expected)
    actual_inp = replace(inp, buffer_in=without, funding_adjustments=before_payday, unconfirmed_payday=waiting)
    return actual_inp, run_ledger(actual_inp)


def _forecast_input(inp: LedgerInput, extras: dict, *, include_today: bool = True) -> LedgerInput:
    if not extras["vacation_forecast"]:
        return inp
    buffer_in = dict(inp.buffer_in)
    deferred = dict(inp.funding_adjustments)
    for day, value in extras["vacation_forecast"].items():
        if include_today or day > inp.today:
            _add(buffer_in, day, value)
            _add(deferred, day, -value)
    return replace(inp, buffer_in=buffer_in, funding_adjustments=deferred)


def _budget_plan(inp: LedgerInput, extras: dict) -> LedgerInput:
    plan = _forecast_input(inp, extras)
    pending = {day for day, funding in inp.delayed_funding.items() if funding is None}
    if not pending:
        return plan
    incoming = dict(plan.buffer_in)
    adjustments = dict(plan.funding_adjustments)
    repayments = {}
    for day in pending:
        if inp.start <= day <= inp.data_end:
            expected = extras["payday_amount"][day]
            _add(incoming, day, expected)
            _add(adjustments, day, -expected)
            repayments[day] = min(expected, payday_delays.amount_to_repay(extras["delays"][day]))
    pending_bridge = {day for payday in pending for day in payday_delays.covered_days(extras["delays"][payday])}
    return replace(
        plan, buffer_in=incoming, funding_adjustments=adjustments, projected_repayments=repayments,
        delayed_funding={day: funding for day, funding in inp.delayed_funding.items() if day not in pending},
        bridge_in={day: value for day, value in inp.bridge_in.items() if day not in pending_bridge},
    )


def _spending_periods(periods, delays):
    """Move spending boundaries without changing the dates that fund bills."""
    shifted = []
    day_after = timedelta(days=1)
    for period in periods:
        delay = delays.get(period.funded_on) if shifted and shifted[-1].end < period.start else None
        if delay:
            begins = payday_delays.spending_start(period.start, period.end + day_after, delay)
            shifted[-1] = replace(shifted[-1], end=begins - day_after)
            if begins > period.end:
                continue
            period = replace(period, start=begins)
        shifted.append(period)
    return shifted


def set_daily_cap(uid: int, value: float | None, to_piggy: bool = False) -> None:
    """Change «Максимум в день» from today on.

    ``to_piggy``: the money above the maximum goes to the piggy bank instead
    of staying in the buffer (the buffer then pays every period as without
    the maximum, so it never sags).

    Closed periods and the days already gone stay as they were.  Lowering the
    maximum returns the card money above ``maximum * remaining days`` to the
    buffer (the ledger trims it today).  Raising or removing it tops the
    current period up from the buffer, if the old maximum limited it, by the
    difference for the remaining days, but never above the rate the buffer
    can safely give.  Every later period is recalculated.
    """
    today = clock.today()
    with connect() as con:
        con.execute("DELETE FROM daily_caps WHERE user_id=? AND effective_from=?", (uid, today.isoformat()))
    # The money funded today (a payday) is not spendable yet: recalculate it.
    forget_allocations(uid, today)
    inp, extras, *_ = _run(uid)
    inp, result = _actual_run(inp, extras)
    old, old_to_piggy = cap_rule(inp.caps, today)
    new = None if value is None else cents(value)
    to_piggy = bool(to_piggy and new is not None)
    if old == new and old_to_piggy == to_piggy:
        return
    topup = 0
    if old is not None and (new is None or new > old):
        current = result.current
        limited = result.cap_kept.get(current.start, 0) > 0 or any(
            current.start <= d <= today for d in [*result.cap_trims, *result.cap_to_piggy]
        )
        remaining = (current.end - today).days + 1
        if limited:
            rate = safe_rate_from(inp, result, today, held=old * remaining)
            if new is not None:
                rate = min(rate, new)
            topup = max(0, (rate - old) * remaining)
    # Switched to the piggy bank: the current period's excess already kept in
    # the buffer goes there too (the buffer stays as without the maximum).
    moved = 0
    if to_piggy and not old_to_piggy and old is not None:
        current = result.current
        if not cap_rule(inp.caps, current.funded_on)[1]:
            moved += result.cap_kept.get(current.start, 0)
        moved += sum(v for d, v in result.cap_trims.items() if current.start <= d < today)
        moved = max(0, min(moved, result.buffer_end[today - timedelta(days=1)] if today > inp.start else 0))
    with connect() as con:
        con.execute(
            "INSERT INTO daily_caps(user_id,effective_from,amount,topup,excess_to,moved) VALUES(?,?,?,?,?,?)",
            (uid, today.isoformat(), None if new is None else amount(new), amount(topup),
             "piggy" if to_piggy else "buffer", amount(moved)),
        )


def set_buffer_floor(uid: int, value: float | None) -> None:
    """Change «Минимум буфера».  It counts in every funding decision from
    today on: the card money already given (the current period) stays, the
    money funded today and every later period are recalculated."""
    with connect() as con:
        con.execute(
            "UPDATE settings SET buffer_floor=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
            (value or 0, uid),
        )
    # The money funded today (a payday) is not spendable yet: recalculate it.
    forget_allocations(uid, clock.today())


def sync_cap_piggy(uid: int, start: date, today: date, moved: dict[date, int]) -> None:
    """Keep the piggy-bank deposits of «избыток в копилку» equal to what the
    ledger moved through today (one deposit per day).  They follow the
    budget: an edited expense or a new start changes them."""
    window = (uid, start.isoformat(), today.isoformat())
    with connect() as con:
        if not any(v > 0 for d, v in moved.items() if start <= d <= today) and not con.execute(
            "SELECT 1 FROM piggy_bank_movements WHERE user_id=? AND purpose='cap_excess' "
            "AND movement_date BETWEEN ? AND ? LIMIT 1",
            window,
        ).fetchone():
            return
        # One calculation at a time: the home screen asks for several numbers
        # at once, and two parallel calculations would both find no deposit
        # for the day and both make it.
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        existing = {
            date.fromisoformat(r["movement_date"]): (r["id"], cents(r["amount"]))
            for r in con.execute(
                "SELECT id,movement_date,amount FROM piggy_bank_movements WHERE user_id=? "
                "AND purpose='cap_excess' AND movement_date BETWEEN ? AND ?",
                window,
            )
        }
        for day in set(existing) | {d for d, v in moved.items() if start <= d <= today and v > 0}:
            value = moved.get(day, 0)
            row = existing.get(day)
            if row and value <= 0:
                con.execute("DELETE FROM piggy_bank_movements WHERE id=?", (row[0],))
            elif row and row[1] != value:
                con.execute("UPDATE piggy_bank_movements SET amount=? WHERE id=?", (amount(value), row[0]))
            elif not row and value > 0:
                con.execute(
                    "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose) "
                    "VALUES(?,'deposit',?,?,?,'external','cap_excess')",
                    (uid, amount(value), day.isoformat(), ""),
                )


def compute(uid: int, *, force_enabled: bool = False) -> dict:
    """Full budget snapshot.  With the start capital switched off, the budget
    is calculated from the latest payday with an empty account."""
    inp, extras, today, start, settings, enabled = _run(uid, force_enabled=force_enabled)
    plan_inp = _budget_plan(inp, extras)
    result = run_ledger(plan_inp)
    # The plan (rows, shortfall, next periods) counts an unconfirmed payday
    # with its calculated amount.  The actual balances (card, buffer, today's
    # limit) stay as they were until the user presses «Получил ✓».
    pending_delays = [day for day, row in extras["delays"].items() if row["received_on"] is None]
    delayed_payday = min(pending_delays, default=None)
    waiting = delayed_payday or extras["waiting"]
    covered_until = max(payday_delays.covered_days(extras["delays"][delayed_payday]), default=None) if delayed_payday else None
    if extras["waiting"] or today in extras["vacation_forecast"] or pending_delays:
        # On the first read, earlier periods may have no stored allocations yet.
        # Skipping today's unconfirmed installment changes cycle reserves. Use
        # the same earlier funding decisions we are about to persist, otherwise
        # just refreshing the screen moves money between card and buffer.
        actual_source = inp
        if extras["waiting"] and not pending_delays and inp.cycles:
            past = {start_day: values for start_day, values in result.to_store.items()
                    if values[0] < extras["waiting"]}
            if past:
                actual_source = replace(
                    inp,
                    stored_allocations=inp.stored_allocations | {d: v[1] for d, v in past.items()},
                    stored_cap_kept=inp.stored_cap_kept | {d: v[2] for d, v in past.items()},
                )
        actual_inp, actual = _actual_run(actual_source, extras)
    else:
        actual_inp, actual = plan_inp, result
    if enabled:
        if extras["waiting"]:
            forget_funded_on(uid, extras["waiting"])
        # A transfer can still change this payday's allocation today.
        pending_funding = extras["vacation_paydays"] & {today}
        store_allocations(uid, {
            start_day: value for start_day, value in (actual if pending_delays else result).to_store.items()
            if value[0] != extras["waiting"] and value[0] not in pending_funding
        })
        sync_cap_piggy(uid, start, today, actual.cap_to_piggy)

    spending_periods = _spending_periods(actual.periods, extras["delays"])
    current = next(period for period in spending_periods if period.start <= today <= period.end)
    spending_by_payday = {period.funded_on: period for period in spending_periods[1:]}
    original_start = inp.start if current.start == inp.start else current.funded_on + timedelta(days=1)
    original_period = next(period for period in actual.periods if period.start == original_start)
    period_receipt = extras["delays"].get(original_period.end, {}).get("received_on")
    days_left = (current.end - today).days + 1
    next_period = next((period for period in spending_periods if period.start > today), None)
    next_allocation = result.allocations.get(next_period.funded_on + timedelta(days=1), 0) if next_period else 0
    pending = sum(
        actual.allocations[p.start] for p in actual.periods
        if p.funded_on <= today < p.start
    )
    bridge_on_card = sum(value for day, value in inp.bridge_in.items() if day > today)
    delay_budget_on_card = sum(
        actual.allocations[p.start] for p in actual.periods
        if p.funded_on in inp.delayed_receipts and (paid := allocation_day(inp, p)) is not None
        and paid <= today < inp.delayed_funding[p.funded_on] and p.start <= today
    )
    buffer_now = actual.buffer_end[today]
    reserved = extras["reserved"]
    # The home tiles show the money still on hand while a payout is pending.
    # Keep new unpaid reservations out of that display. The ledger continues
    # to reserve them for spending decisions; paid bills still reduce cash.
    home_buffer = buffer_now + sum(
        value for due, value in extras["unpaid"].items() if waiting and waiting <= due <= today
    )
    daily_cap, cap_to_piggy = cap_rule(inp.caps, today)
    # Spare money is offered only together with the daily maximum, and is
    # measured on the actual balances (without an unconfirmed payday).
    spare = spare_buffer(actual_inp, actual) if daily_cap is not None else 0

    def kept_by_cap(first: date, last: date, *, funded: bool = True) -> tuple[int, int]:
        """Money the daily maximum held back from the card in ``[first, last]``
        (at funding and returned from the card), and the part of it that went
        to the piggy bank.  A buffer period (``funded``) leaves out the
        previous card period's leftover moved to the piggy bank: it was not
        the buffer's money."""
        periods = [p for p in result.periods if first <= (p.funded_on if funded else p.start) <= last]
        in_range = lambda values: sum(v for d, v in values.items() if first <= d <= last)  # noqa: E731
        piggy_trims = in_range(actual.cap_piggy_trims)
        if funded:
            piggy_trims -= in_range(actual.carry_piggy_trims)
        held = sum(result.cap_kept.get(p.start, 0) for p in periods)
        held_to_piggy = sum(result.cap_kept.get(p.start, 0) for p in periods
                            if p.funded_on in plan_inp.delayed_funding or cap_rule(inp.caps, p.funded_on)[1])
        # Kept in the buffer first, moved to the piggy bank on switching.
        moved = in_range(inp.cap_moves)
        total = held + in_range(actual.cap_trims) + piggy_trims
        return total, min(total, held_to_piggy + piggy_trims + moved)
    card_now = actual.card_end_today + bridge_on_card + delay_budget_on_card

    with connect() as con:
        spent_period = con.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND type='expense' "
            "AND bill_rule_id IS NULL AND tx_date BETWEEN ? AND ? "
            "AND COALESCE(funding_envelope,'spending')='spending'",
            (uid, max(current.start, start).isoformat(), today.isoformat()),
        ).fetchone()[0]
        spent_period += con.execute(
            "SELECT COALESCE(SUM(amount),0) FROM account_transfers WHERE user_id=? AND kind='credit_payment' "
            "AND funding_envelope='spending' AND transaction_id IS NULL AND date BETWEEN ? AND ?",
            (uid, max(current.start, start).isoformat(), today.isoformat()),
        ).fetchone()[0]
    # Obligations of the current card period that are still to be paid,
    # with the debts of earlier periods.
    mandatory_period = sum(v for d, v in extras["unpaid"].items() if d <= current.end)
    # Delay funding is earmarked by date, so the regular daily average only
    # uses the opening balance and the days of the underlying card allocation.
    regular_days = (min(current.end, original_period.end) - current.start).days + 1
    regular_budget = actual.period_opening[original_start]

    period_kept = kept_by_cap(current.start, current.end, funded=False)

    def row_dict(row, *, current: bool, past: bool) -> dict:
        row_kept = kept_by_cap(row.start, row.end)
        funded = row.funded
        payday = row.payday
        details = extras["payout_details"].get(payday)
        expected = extras["planned_payday"] if payday in extras["confirmed"] else extras["payday_amount"]
        delay = extras["delays"].get(payday)
        delay_pending = delay is not None and delay["received_on"] is None
        funding_on = payday_delays.funding_day(delay) if delay else None
        covered_days = payday_delays.bridge_days(delay) if delay_pending else []
        future_days = sum(day > today for day in covered_days)
        delay_start = None
        if delay_pending or (payday and payday == extras["waiting"]):
            first_unfunded = covered_days[-1] + timedelta(days=1) if covered_days else payday + timedelta(days=1)
            delay_start = max(today, first_unfunded)
        check_until = min(max(today, covered_days[-1]), inp.data_end) if covered_days else today
        delay_due = 0
        delay_shortfall = 0
        if delay_pending:
            for due, value in extras["unpaid"].items():
                if due <= check_until:
                    delay_due += value
                    # Earlier unpaid bills are already reserved in today's balance.
                    delay_shortfall = max(delay_shortfall, -actual.buffer_end[max(today, due)])
        card_start = funded.period.start if funded else None
        repayment = plan_inp.projected_repayments.get(payday, 0) if delay_pending else 0
        if delay and delay["received_on"] and row.start <= delay["received_on"] <= row.end:
            repayment = delay["repaid_cents"]
        reallocated = result.reallocated_to_piggy.get(card_start, 0)
        displayed_card_period = spending_by_payday.get(payday)
        if delay_pending:
            daily = cents(delay["daily"])
        elif delay and displayed_card_period:
            daily = row.to_card // displayed_card_period.days
        elif funded and not past:
            daily = funded.daily
        else:
            # A closed period: its card money spread over its days.
            daily = row.to_card // row.card_days if row.card_days else 0
        # A period limited by «Максимум в день» shows the amount set by hand.
        # The maximum works from the day it is saved, so a period already
        # running takes the one in effect today.
        cap = (cap_rule(inp.caps, funded.period.funded_on if past else max(funded.period.start, today))[0]
               if funded else None)
        capped = not delay_pending and cap is not None and (daily >= cap or sum(row_kept) > 0 or row.card_to_piggy > 0)
        return {
            "start": row.start.isoformat(),
            "end": row.end.isoformat(),
            "days": (row.end - row.start).days + 1,
            "kind": extras["titles"].get(payday, "Старт") if payday else "Старт",
            "payday": payday.isoformat() if payday else None,
            "received": amount(sum(actual_inp.buffer_in.get(day, 0) for day in daterange(row.start, row.end))
                               if delay_pending else row.received),
            "forecast_received": amount(row.received),
            "payday_amount": amount(extras["payday_amount"].get(payday, 0)) if payday else 0.0,
            "expected_amount": details["expected_amount"] if details else amount(expected.get(payday, 0)),
            "payday_excess": (details["excess"] or 0) if details else 0,
            "planned_payday_amount": amount(extras["planned_payday"].get(payday, 0)) if payday else 0.0,
            "regular_payday_amount": amount(extras["regular_payday"].get(payday, 0)) if payday else 0.0,
            "vacation_funds": [part for part in extras["vacation_rows"] if part["payday"] == row.start.isoformat()],
            "vacation_included": amount(sum(
                cents(part["amount"] if part["transfer_date"] else part["reserved"])
                for part in extras["vacation_rows"] if part["payday"] == row.start.isoformat()
                and (not part["transfer_date"] or row.start.isoformat() <= part["transfer_date"] <= row.end.isoformat())
                and (not past or part["transfer_date"])
            )),
            "income_overridden": bool(payday and payday in extras["overridden"]),
            # The actual salary can be entered for the current and future
            # card periods; closed periods stay as they were.
            "received_editable": bool(delay_pending or (not past and payday and payday >= start and funded
                                      and funded.period.end >= today)),
            "override_key": (payday + timedelta(days=1)).isoformat() if delay is not None else (
                card_start.isoformat() if card_start and payday else None),
            "income_confirmed": bool(payday and payday in extras["confirmed"]),
            # The payday has come, but the user has not confirmed the money
            # yet: the plan still uses the forecast amount.
            "income_pending": bool(delay_pending or (payday and payday == extras["waiting"])),
            "delay_daily": amount(cents(delay["daily"])) if delay_pending else (
                amount(result.allocations[card_start] // funded.period.days) if funded else None),
            "delay_start": delay_start.isoformat() if delay_start else None,
            "delay_until": covered_days[-1].isoformat() if covered_days else None,
            "delay_pending": delay_pending,
            "delay_revision": payday_delays.revision(delay, today) if delay_pending else None,
            "delay_future_days": future_days,
            "delay_locked_days": len(covered_days) - future_days,
            "delay_can_cancel": bool(delay_pending and future_days == len(covered_days)
                                     and payday == extras["normally_waiting"]),
            "delay_check_until": check_until.isoformat() if delay_pending else None,
            "delay_due": amount(delay_due),
            "delay_shortfall": amount(delay_shortfall),
            "received_on": delay["received_on"].isoformat() if delay and delay["received_on"] else None,
            "funding_on": funding_on.isoformat() if funding_on else None,
            "delay_repaid": amount(delay["repaid_cents"]) if delay else 0.0,
            "delay_return_in_plan": amount(repayment),
            "delay_base_allocation": amount(funded.allocation + reallocated) if delay_pending and funded else None,
            "delay_base_end": funded.period.end.isoformat() if delay_pending and funded else None,
            "delay_base_piggy_kept": amount(result.cap_kept.get(card_start, 0))
            if delay_pending and cap_rule(inp.caps, payday)[1] else 0.0,
            "delay_repayment_remaining": amount(
                payday_delays.amount_to_repay(delay) - delay["repaid_cents"]
            ) if delay and delay["funding_on"] else 0.0,
            "days_funded_after_delay": (
                max(0, (funded.period.end - max(funded.period.start, funding_on)).days + 1)
                if funded and funding_on else None
            ),
            "mandatory": amount(row.mandatory),
            "to_piggy": amount(row.to_piggy),
            # Paid by the buffer to the card, then moved above the maximum to
            # the piggy bank (not part of ``to_card``).
            "cap_from_card": amount(row.card_to_piggy),
            "to_card": amount(row.to_card),
            # Money left on the card from the previous period (negative: its
            # overspend).  The daily amount is (to_card + carry_in) / days.
            "carry_in": amount(funded.opening - funded.allocation) if funded and not past else 0.0,
            "free": amount(row.received - row.mandatory),
            "card_period": _period_dict(displayed_card_period) if displayed_card_period else (
                _period_dict(funded.period) if funded and not delay else None),
            "daily": amount(daily),
            "daily_set": amount(cap) if capped else None,
            # Left in the buffer by the daily maximum in this buffer period.
            "cap_kept": amount(row_kept[0]),
            "cap_kept_piggy": amount(row_kept[1]),
            "buffer_start": amount(row.buffer_start),
            "buffer": amount(row.buffer_end),
            "put_aside": amount(max(0, row.buffer_end - row.buffer_start)),
            # Kept in this period for yearly payments, and the part of the
            # buffer at its end that is saved up for them.
            "yearly_put_aside": amount(sum(v for d, v in result.sinking_in.items() if row.start <= d <= row.end)),
            "yearly_saved": amount(result.sinking_end.get(row.end, 0)),
            "take": amount(max(0, row.buffer_start - row.buffer_end)),
            "shortfall": amount(max(0, -row.lowest)),
            "current": current,
            "past": past,
        }

    rows = [row_dict(row, current=index == 0, past=False)
             for index, row in enumerate(buffer_rows(plan_inp, result))]
    past_rows = [row_dict(row, current=False, past=True)
                 for row in buffer_rows(plan_inp, result, past=True)]

    next_income = next(
        ({"date": d.isoformat(), "income": amount(v)}
         for d, v in sorted(inp.buffer_in.items()) if d > today and v > 0),
        None,
    )
    # «Минимум буфера» the buffer cannot hold: even without card spending
    # the income does not cover the obligatory payments plus the minimum.
    floor_gap, floor_gap_date = 0, None
    if inp.buffer_floor:
        low_day = min(daterange(today, inp.data_end), key=lambda d: result.buffer_end[d])
        if result.buffer_end[low_day] < inp.buffer_floor:
            floor_gap, floor_gap_date = inp.buffer_floor - result.buffer_end[low_day], low_day
    if result.shortfall > 0:
        reason = (
            f"Буфер не покрывает обязательные платежи: к {result.shortfall_date:%d.%m.%Y} "
            f"не хватает {_rub(result.shortfall)}. Дневной лимит новых периодов снижен до нуля."
        )
    elif floor_gap > 0:
        reason = (
            f"Буфер не покрывает обязательные платежи и минимум {_rub(inp.buffer_floor)}: "
            f"к {floor_gap_date:%d.%m.%Y} не хватает {_rub(floor_gap)}. "
            "Дневной лимит новых периодов снижен до нуля."
        )
    else:
        floor_text = f", минимум {_rub(inp.buffer_floor)}" if inp.buffer_floor else ""
        reason = (
            f"Буфер держит обязательные платежи на их даты{floor_text} и деньги для будущих слабых периодов. "
            "Он не входит в «можно сегодня» и не покрывает перерасход."
        )

    cycle_savings = []
    cycle_ids = set(actual.cycle_saved) | set(extras["cycle_debts"])
    if cycle_ids:
        with connect() as con:
            rules = {r["id"]: dict(r) for r in con.execute(
                "SELECT id,title FROM bill_rules WHERE user_id=?", (uid,)
            )}
        for rid in sorted(cycle_ids):
            saved = actual.cycle_saved.get(rid, 0)
            debt = extras["cycle_debts"].get(rid, 0)
            next_cycle = min((c for c in inp.cycles if c.rule_id == rid and c.release > today),
                             key=lambda c: c.due, default=None)
            if not (saved or debt or next_cycle):
                continue
            target = next_cycle.amount if next_cycle else 0
            cycle_savings.append({
                "rule_id": rid, "title": rules.get(rid, {}).get("title", "Платёж"),
                "saved": amount(saved), "debt": amount(debt),
                "target": amount(target), "missing": amount(max(0, target - saved)),
                "next_due": next_cycle.due.isoformat() if next_cycle else None,
            })
    cycle_gap = max(0, actual.sinking_end.get(today, 0) - max(0, buffer_now)) if cycle_ids else 0

    return {
        "enabled": bool(settings["cashflow_enabled"]),
        "settings": settings,
        "today": today.isoformat(),
        "start_date": start.isoformat(),
        "horizon_end": inp.horizon.isoformat(),
        "payday_waiting": waiting.isoformat() if waiting else None,
        "payday_delay": {
            "payday": delayed_payday.isoformat(),
            "covered_until": covered_until.isoformat() if covered_until else None,
        } if delayed_payday else None,
        "period": {
            **_period_dict(current),
            "days_left": days_left,
            "is_last_day": days_left == 1,
            "payday": original_period.end.isoformat(),
            "payday_kind": extras["titles"].get(original_period.end, "Выплата"),
            "payday_received_on": period_receipt.isoformat() if period_receipt else None,
        },
        "next_period": {
            **_period_dict(next_period),
            "allocation": amount(next_allocation),
            "daily": amount(next_allocation // next_period.days) if next_period.funded_on in extras["delays"] else
            amount(result.forecasts[next_period.start].daily),
        } if next_period else None,
        "card_balance": amount(card_now),
        "card_start_today": amount(actual.card_start_today),
        # Money moved from the piggy bank "for today" belongs to today only.
        "today_target": amount(actual.today_limit + inp.card_cover.get(today, 0)),
        "daily_target": amount(actual.today_limit + inp.card_cover.get(today, 0)),
        "delay_day_limits": {day.isoformat(): amount(limit + inp.card_cover.get(day, 0))
                             for day, limit in actual.bridge_limits.items()},
        "available_today": amount(actual.available_today),
        "spent_today": amount(actual.spent_today),
        "overspend": amount(actual.overspend),
        "tomorrow_limit": amount(actual.tomorrow_limit),
        "buffer_balance": amount(buffer_now),
        "home_buffer_balance": amount(home_buffer),
        "daily_cap": amount(daily_cap) if daily_cap is not None else None,
        # Left in the buffer by the daily maximum for the current card period.
        "daily_cap_to": "piggy" if cap_to_piggy else "buffer",
        "period_cap_kept": amount(period_kept[0]),
        "period_cap_kept_piggy": amount(period_kept[1]),
        # Card money left from the previous period on the first day of the
        # current one (negative: its overspend) and the parts of it the daily
        # maximum moved to the piggy bank or returned to the buffer.
        "period_carry": amount(actual.carry_in.get(current.start, 0)),
        "period_carry_piggy": amount(actual.carry_piggy_trims.get(current.start, 0)),
        "period_carry_buffer": amount(actual.carry_buffer_trims.get(current.start, 0)),
        "spare_buffer": amount(spare),
        "pending_card_allocation": amount(pending),
        "reserved_mandatory": amount(reserved),
        "yearly_saved": amount(actual.sinking_end.get(today, 0)),
        "cycle_savings": cycle_savings,
        "cycle_reserve_gap": amount(cycle_gap),
        "current_cash": amount(card_now + buffer_now + pending + reserved),
        "available_cash": amount(card_now + buffer_now + pending),
        "piggy_bank_balance": piggy_balance(uid),
        "period_budget": amount(
            regular_budget
            + sum(value for day, value in inp.bridge_in.items() if current.start <= day <= current.end)
        ),
        "period_daily_limit": amount(max(0, regular_budget) // regular_days),
        "remaining_period": amount(card_now),
        "spent_period": round(float(spent_period), 2),
        "mandatory_period": amount(mandatory_period),
        "capital_shortfall": amount(result.shortfall),
        "buffer_floor": amount(inp.buffer_floor),
        "floor_gap": amount(floor_gap),
        "floor_gap_date": floor_gap_date.isoformat() if floor_gap_date else None,
        "shortfall_date": result.shortfall_date.isoformat() if result.shortfall_date else None,
        "next_income": next_income,
        "reason": reason,
        "periods": rows,
        "past_periods": past_rows,
    }
