"""Dated planning conditions shared by the dashboard and cash-flow forecast."""
from contextlib import contextmanager
from datetime import date, timedelta
import json
from copy import deepcopy

from . import clock, payday_delays
from .budget import Period, add_months, month_date, occurrences
from .db import connect
from .money import amount, cents
from .payroll import PayrollConfig, payroll_events_between

PAYROLL_COLUMNS = ('payroll_enabled', 'salary_gross', 'bonus_gross', 'tax_rate', 'salary_day', 'advance_day')
INCOME_COLUMNS = ('id', 'title', 'amount', 'day_of_month', 'kind', 'is_payday', 'active')
BILL_COLUMNS = ('id', 'title', 'amount', 'day_of_month', 'category_id', 'active', 'once_date', 'credit_account_id',
                'month_of_year', 'interval_months', 'first_due_date')


def live_conditions(con, uid):
    settings = con.execute(f"SELECT {','.join(PAYROLL_COLUMNS)} FROM settings WHERE user_id=?", (uid,)).fetchone()
    return {
        'settings': dict(settings),
        'income_rules': [dict(r) for r in con.execute(f"SELECT {','.join(INCOME_COLUMNS)} FROM income_rules WHERE user_id=? AND archived=0", (uid,))],
        'bill_rules': [dict(r) for r in con.execute(f"SELECT {','.join(BILL_COLUMNS)} FROM bill_rules WHERE user_id=? AND archived=0", (uid,))],
    }


@contextmanager
def change_conditions(uid, effective_date=None, *, table=None, record_id=None, payroll=False):
    """Freeze old conditions and commit the edit plus its new version atomically.

    Today's date is the default. Earlier dates must be explicitly selected,
    allowing initial setup/corrections without silently rewriting history.
    """
    effective = effective_date or clock.today()
    with connect() as con:
        con.execute('BEGIN IMMEDIATE')
        before = live_conditions(con, uid)
        if not con.execute('SELECT 1 FROM plan_history WHERE user_id=? LIMIT 1', (uid,)).fetchone():
            con.execute('INSERT INTO plan_history(user_id,effective_date,snapshot) VALUES(?,?,?)',
                        (uid, '0001-01-01', json.dumps(before)))
        yield con
        after = live_conditions(con, uid)

        def apply_edit(snapshot):
            result = deepcopy(snapshot)
            for key, value in after['settings'].items():
                if payroll or value != before['settings'][key]:
                    result['settings'][key] = value
            for section in ('income_rules', 'bill_rules'):
                old = {r['id']: r for r in before[section]}
                new = {r['id']: r for r in after[section]}
                records = {r['id']: r for r in result[section]}
                for rid in old.keys() | new.keys():
                    if old.get(rid) != new.get(rid) or (section == table and rid == record_id):
                        if rid in new:
                            records[rid] = new[rid]
                        else:
                            records.pop(rid, None)
                result[section] = list(records.values())
            return result

        # Correct only the edited fields/rules. A backdated salary correction
        # must not move unrelated bill changes into earlier days.
        original = con.execute('SELECT snapshot FROM plan_history WHERE user_id=? AND effective_date<=? ORDER BY effective_date DESC LIMIT 1',
                               (uid, effective.isoformat())).fetchone()
        later = list(con.execute('SELECT id,snapshot FROM plan_history WHERE user_id=? AND effective_date>?', (uid, effective.isoformat())))
        con.execute('INSERT INTO plan_history(user_id,effective_date,snapshot) VALUES(?,?,?) ON CONFLICT(user_id,effective_date) DO UPDATE SET snapshot=excluded.snapshot',
                    (uid, effective.isoformat(), json.dumps(apply_edit(json.loads(original['snapshot'])))))
        for row in later:
            con.execute('UPDATE plan_history SET snapshot=? WHERE id=?', (json.dumps(apply_edit(json.loads(row['snapshot']))), row['id']))
        con.execute("DELETE FROM reserve_movements WHERE user_id=? AND source='auto' AND period_start>=?",
                    (uid, effective.replace(day=1).isoformat()))
        # A backdated correction deliberately recalculates card periods funded
        # from that day on; earlier closed periods keep their daily limits.
        con.execute("DELETE FROM card_allocations WHERE user_id=? AND funded_on>=?",
                    (uid, effective.isoformat()))


def move_bill_category(con, uid, old, new):
    """Bills of category ``old`` move to ``new`` (None: no category) in every
    version of the plan too: bills are planned from the versions, and one
    left with a deleted category could not be marked paid."""
    for row in con.execute('SELECT id,snapshot FROM plan_history WHERE user_id=?', (uid,)).fetchall():
        snapshot = json.loads(row['snapshot'])
        bills = [bill for bill in snapshot.get('bill_rules', []) if bill.get('category_id') == old]
        for bill in bills:
            bill['category_id'] = new
        if bills:
            con.execute('UPDATE plan_history SET snapshot=? WHERE id=?', (json.dumps(snapshot), row['id']))


def condition_segments(uid, start, end):
    if start > end:
        return []
    with connect() as con:
        history = [dict(r) for r in con.execute(
            'SELECT effective_date,snapshot FROM plan_history WHERE user_id=? AND effective_date<=? ORDER BY effective_date',
            (uid, end.isoformat()))]
        live = live_conditions(con, uid)
    if not history:
        return [(start, end, live)]
    result = []
    for i, row in enumerate(history):
        left = max(start, date.fromisoformat(row['effective_date']))
        right = end if i + 1 == len(history) else min(end, date.fromisoformat(history[i+1]['effective_date']) - timedelta(days=1))
        if left <= right:
            result.append((left, right, json.loads(row['snapshot'])))
    return result


def payroll_config_for_accrual_month(base: PayrollConfig, changes: list[dict], year: int, month: int) -> PayrollConfig:
    """Apply the latest planned salary and bonus change to an accrual month."""
    accrual_month = date(year, month, 1)
    applicable = [
        change for change in changes
        if date.fromisoformat(change['effective_month']) <= accrual_month
    ]
    if not applicable:
        return base
    change = applicable[-1]
    return PayrollConfig(
        salary_gross=float(change['salary_gross']),
        bonus_gross=float(change['bonus_gross']),
        tax_rate=base.tax_rate,
        salary_day=base.salary_day,
        advance_day=base.advance_day,
    )


def income_events(uid, start, end, payroll_changes_through: date | None = None):
    with connect() as con:
        vacations = [dict(r) for r in con.execute('SELECT * FROM vacations WHERE user_id=?', (uid,))]
        payroll_changes = [
            dict(r) for r in con.execute(
                "SELECT effective_month,salary_gross,bonus_gross FROM payroll_changes "
                "WHERE user_id=? ORDER BY effective_month",
                (uid,),
            )
        ]
    if payroll_changes_through is not None:
        payroll_changes = [
            change for change in payroll_changes
            if date.fromisoformat(change['effective_month']) <= payroll_changes_through
        ]
    events = []
    piggy_vacations = {row['id'] for row in vacations if row['reserve_in_piggy']}
    for left, right, conditions in condition_segments(uid, start, end):
        cfg = conditions['settings']
        enabled = bool(cfg['payroll_enabled'])
        if enabled:
            config = PayrollConfig(**{k: cfg[k] for k in PAYROLL_COLUMNS if k != 'payroll_enabled'})
            config_for_month = lambda year, month, base=config: payroll_config_for_accrual_month(
                base, payroll_changes, year, month
            )
            for event in payroll_events_between(left, right, config_for_month, vacations):
                if event['kind'] == 'vacation_pay' and event['vacation_id'] in piggy_vacations:
                    continue
                events.append({**event, 'is_payday': event['kind'] in {'salary', 'advance'}})
        else:
            for vacation in vacations:
                if vacation['reserve_in_piggy']:
                    continue
                day = date.fromisoformat(vacation['payment_date'])
                if left <= day <= right:
                    events.append({'date': day, 'amount': vacation['amount'], 'title': 'Отпускные', 'is_payday': False})
        payday_rules = []
        for rule in conditions['income_rules']:
            if not rule['active'] or (enabled and rule['kind'] != 'other'):
                continue
            is_payday = not enabled and (bool(rule['is_payday']) or rule['kind'] in {'salary', 'advance'})
            if is_payday:
                payday_rules.append(rule)
            for day in occurrences([rule['day_of_month']], left, right, move_to_previous_workday=is_payday):
                events.append({'date': day, 'amount': rule['amount'], 'title': rule['title'], 'is_payday': is_payday})
        if not enabled and not payday_rules:
            for day in occurrences([7, 22], left, right, move_to_previous_workday=True):
                events.append({'date': day, 'amount': 0, 'title': 'выплата', 'is_payday': True})
    return sorted(events, key=lambda e: e['date'])


def income_map(uid, start, end, include_manual=True, payroll_changes_through: date | None = None):
    """Income by its real receipt date, used for history and account balance."""
    totals = {}
    for event in income_events(uid, start, end, payroll_changes_through):
        day = event['date']
        totals[day] = totals.get(day, 0) + cents(event['amount'])
    if include_manual:
        with connect() as con:
            for row in con.execute("SELECT tx_date,amount FROM transactions WHERE user_id=? AND type='income' AND tx_date BETWEEN ? AND ?", (uid, start.isoformat(), end.isoformat())):
                day = date.fromisoformat(row['tx_date'])
                totals[day] = totals.get(day, 0) + cents(row['amount'])
    return {day: amount(value) for day, value in sorted(totals.items())}


def budget_income_events(uid, start, end, payroll_changes_through: date | None = None):
    """Scheduled income on the day it becomes available to the daily budget.

    Salary and advance are available only from the calendar day after their
    actual, already workday-adjusted payment date. Other income keeps its
    own date.
    """
    result = []
    for event in income_events(
        uid, start - timedelta(days=1), end, payroll_changes_through
    ):
        budget_date = event['date'] + timedelta(days=1) if event['is_payday'] else event['date']
        if start <= budget_date <= end:
            result.append({**event, 'budget_date': budget_date})
    return sorted(result, key=lambda event: event['budget_date'])


def budget_income_map(uid, start, end, include_manual=True, payroll_changes_through: date | None = None):
    """Income schedule used by daily-budget and cash-flow calculations."""
    totals = {}
    for event in budget_income_events(uid, start, end, payroll_changes_through):
        day = event['budget_date']
        totals[day] = totals.get(day, 0) + cents(event['amount'])
    if include_manual:
        with connect() as con:
            for row in con.execute("SELECT tx_date,amount FROM transactions WHERE user_id=? AND type='income' AND tx_date BETWEEN ? AND ?", (uid, start.isoformat(), end.isoformat())):
                day = date.fromisoformat(row['tx_date'])
                totals[day] = totals.get(day, 0) + cents(row['amount'])
    return {day: amount(value) for day, value in sorted(totals.items())}


def bill_due_dates(rule, left, right):
    """Due dates of one bill rule inside [left, right].

    A one-off payment (a planned credit card repayment) is due on its date
    only, a yearly one on its day of ``month_of_year``, any other bill every
    month. Older plan versions have neither field.
    """
    if rule.get('once_date'):
        once = date.fromisoformat(rule['once_date'])
        return [once] if left <= once <= right else []
    days = occurrences([rule['day_of_month']], left, right)
    if rule.get('interval_months') and rule.get('first_due_date'):
        anchor = date.fromisoformat(str(rule['first_due_date']))
        interval = int(rule['interval_months'])
        days = [day for day in days if day >= anchor and
                ((day.year - anchor.year) * 12 + day.month - anchor.month) % interval == 0]
    elif rule.get('month_of_year'):
        days = [day for day in days if day.month == int(rule['month_of_year'])]
    return days


def bill_events(uid, start, end):
    events = {}
    for left, right, conditions in condition_segments(uid, start, end):
        for rule in conditions['bill_rules']:
            if rule['active']:
                for day in bill_due_dates(rule, left, right):
                    events[(rule['id'], day.isoformat())] = {
                        **rule,
                        'due_date': day.isoformat(),
                        'planned_amount': rule['amount'],
                        'paid': False,
                        'payment_id': None,
                        'remainder_destination': 'carry' if rule.get('interval_months') else 'budget',
                        'remainder_amount': 0,
                        'overrun_source': 'budget',
                        'overrun_from_piggy': 0,
                    }
    with connect() as con:
        for row in con.execute(
            "SELECT t.bill_rule_id,t.bill_due_date,t.id AS payment_id,t.amount,t.note,t.category_id,"
            "t.bill_planned_amount,t.bill_carry,t.tx_date,p.direction AS piggy_direction,p.amount AS piggy_amount "
            "FROM transactions t LEFT JOIN piggy_bank_movements p "
            "ON p.user_id=t.user_id AND p.bill_payment_id=t.id "
            "WHERE t.user_id=? AND t.bill_rule_id IS NOT NULL AND t.bill_due_date BETWEEN ? AND ?",
            (uid, start.isoformat(), end.isoformat())):
            key = (row['bill_rule_id'], row['bill_due_date'])
            planned = row['bill_planned_amount']
            event = events.setdefault(key, {
                'id': row['bill_rule_id'], 'title': row['note'], 'category_id': row['category_id'],
                'due_date': row['bill_due_date'], 'planned_amount': row['amount'],
            })
            event.update(
                amount=row['amount'],
                planned_amount=event['planned_amount'] if planned is None else planned,
                paid=True,
                paid_on=row['tx_date'],
                payment_id=row['payment_id'],
                bill_carry=bool(row['bill_carry']),
                remainder_destination=('carry' if row['bill_carry'] else
                                       'piggy' if row['piggy_direction'] == 'deposit' else 'budget'),
                remainder_amount=(amount(max(0, cents(planned if planned is not None else row['amount']) -
                                              cents(row['amount']))) if row['bill_carry'] else
                                  row['piggy_amount'] if row['piggy_direction'] == 'deposit' else 0),
                overrun_source='piggy' if row['piggy_direction'] == 'withdraw' else 'budget',
                overrun_from_piggy=row['piggy_amount'] if row['piggy_direction'] == 'withdraw' else 0,
            )
    # A monthly bill is due once a month, a yearly one once a year. Moving its
    # day mid-period leaves an occurrence in both the old and the new version
    # of the plan: the paid one wins, otherwise the date from the newer
    # version (the later one).
    by_period = {}
    for event in events.values():
        period = event['due_date'][:4] if event.get('month_of_year') and not event.get('interval_months') else event['due_date'][:7]
        by_period.setdefault((event['id'], period), []).append(event)
    result = []
    for group in by_period.values():
        paid = [e for e in group if e.get('paid')]
        result.extend(paid or [max(group, key=lambda e: e['due_date'])])
    return sorted(result, key=lambda e: (e['due_date'], e['id']))


def yearly_bill_since(uid, start, end):
    """From which day each yearly occurrence in [start, end] has been planned.

    Keyed by ``(rule id, due date)``: the first day of the unbroken run of
    plan versions in which the rule is an active yearly payment, never
    earlier than ``start``.  Saving up for the payment starts on that day.
    """
    since, result = {}, {}
    for left, right, conditions in condition_segments(uid, start, end):
        yearly = {r['id']: r for r in conditions['bill_rules']
                  if r['active'] and r.get('month_of_year') and not r.get('once_date')}
        since = {rid: since.get(rid, left) for rid in yearly}
        for rid, rule in yearly.items():
            for day in bill_due_dates(rule, left, right):
                result[(rid, day.isoformat())] = since[rid]
    return result


def cycle_bill_since(uid, start, end):
    """First day of the active schedule for each custom-period occurrence."""
    active, result = {}, {}
    for left, right, conditions in condition_segments(uid, start, end):
        current = {r['id']: r for r in conditions['bill_rules']
                   if r['active'] and r.get('interval_months') and not r.get('once_date')}
        next_active = {}
        for rid, rule in current.items():
            signature = (rule['interval_months'], rule['first_due_date'], rule['day_of_month'])
            old = active.get(rid)
            since = old[1] if old and old[0] == signature else left
            next_active[rid] = (signature, since)
            for day in bill_due_dates(rule, left, right):
                result[(rid, day.isoformat())] = since
        active = next_active
    return result


def validate_cycle(interval, anchor, day, yearly=None, once=None):
    if (interval is None) != (anchor is None):
        raise ValueError('Укажите период в месяцах и дату первого платежа')
    if interval is not None:
        if yearly is not None or once is not None:
            raise ValueError('Нельзя совмещать разные графики платежа')
        anchor = date.fromisoformat(str(anchor))
        if anchor != month_date(anchor.year, anchor.month, day):
            raise ValueError('Дата первого платежа не соответствует дню месяца')


def mandatory_map(uid, start, end):
    totals = {}
    for event in bill_events(uid, start, end):
        day = date.fromisoformat(event['due_date'])
        totals[day] = totals.get(day, 0) + cents(event['amount'])
    return {day: amount(value) for day, value in totals.items()}


def unpaid_mandatory_map(uid, start, end):
    """Planned obligations that have not already left the account.

    Paid bill transactions are real cash movements and are accounted for by
    their transaction date.  Keeping them in the forecast as well would spend
    the same money twice, especially when a future bill is paid early.
    """
    totals = {}
    for event in bill_events(uid, start, end):
        if event.get('paid'):
            continue
        day = date.fromisoformat(event['due_date'])
        totals[day] = totals.get(day, 0) + cents(event['amount'])
    return {day: amount(value) for day, value in totals.items()}


def bill_planned_amount(uid, bill_id, due_date):
    """Return the historical planned amount for one bill occurrence."""
    for left, right, conditions in condition_segments(uid, due_date, due_date):
        for rule in conditions['bill_rules']:
            if rule['id'] != bill_id or not rule['active']:
                continue
            if due_date in bill_due_dates(rule, left, right):
                return amount(cents(rule['amount']))
    return None


def payday_boundaries(uid, start, end, *, delays=None):
    """Card-period starts after scheduled paydays and recorded delays."""
    if delays is None:
        with connect() as con:
            delays = payday_delays.load(con, uid)
    left = add_months(start, -3) if delays else start
    right = add_months(end, 3) if delays else end
    dates = {
        event['budget_date']: event['title']
        for event in budget_income_events(uid, left, right)
        if event['is_payday']
    }
    if not delays:
        return [{'date': day, 'kind': title} for day, title in sorted(dates.items())]
    ordered = sorted(dates)
    boundaries = []
    for scheduled, next_start in zip(ordered, ordered[1:] + [date.max]):
        day = payday_delays.spending_start(scheduled, next_start, delays.get(scheduled - timedelta(days=1)))
        if start <= day <= end and day < next_start:
            boundaries.append({'date': day, 'kind': dates[scheduled], 'scheduled': scheduled})
    return boundaries


def user_period(uid, as_of, *, delays=None):
    left, right = add_months(as_of, -3), add_months(as_of, 3)
    if delays is None:
        with connect() as con:
            delays = payday_delays.load(con, uid)
    boundaries = payday_boundaries(uid, left, right, delays=delays)
    dates = {e['date'] for e in boundaries}
    if delays:
        with connect() as con:
            settings = con.execute(
                "SELECT cashflow_start_date FROM settings "
                "WHERE user_id=? AND cashflow_enabled=1 AND budget_mode='payroll'", (uid,)
            ).fetchone()
        if settings and settings['cashflow_start_date']:
            first_day = min(date.fromisoformat(settings['cashflow_start_date']), clock.today())
            # A shifted boundary from before this budget opened has no
            # allocation in the ledger after the start-capital date.
            dates = {e['date'] for e in boundaries if not e['scheduled'] <= first_day < e['date']}
            next_start = min((day for day in dates if day > first_day), default=date.max)
            if left <= first_day <= right and any(first_day <= payday < next_start for payday in delays):
                # Use the same opening day as the budget when the delay
                # extends the first period and adds its piggy-bank funding.
                dates.add(first_day)
    return Period(max(d for d in dates if d <= as_of), min(d for d in dates if d > as_of) - timedelta(days=1))


def next_periods(uid, after, count):
    dates = [e['date'] for e in payday_boundaries(uid, after, add_months(after, count + 2))]
    return [Period(a, b - timedelta(days=1)) for a, b in zip(dates, dates[1:])][:count]
