from datetime import date

from app import planning
from app.ledger import Cycle, cycle_reservations


def d(month, day=1, year=2027):
    return date(year, month, day)


def test_dates_keep_anchor_even_in_short_months():
    rule = {"day_of_month": 31, "interval_months": 3, "first_due_date": "2027-01-31"}
    assert planning.bill_due_dates(rule, d(1), d(12, 31)) == [
        d(1, 31), d(4, 30), d(7, 31), d(10, 31),
    ]


def test_late_payment_refund_reduces_only_future_installments():
    first = Cycle(1, d(4), 1000000, d(1), d(4))
    second = Cycle(1, d(7), 1000000, d(4), d(7))
    funding = [d(m, day) for m in range(1, 7) for day in (7, 22)]
    changes, parts, held = cycle_reservations(
        [first, second], [(1, d(5), 200000)], funding,
    )
    assert held(d(4)) == 1000000
    assert held(d(4, 2)) == 0
    assert held(d(5)) == 333333
    assert held(d(5, 2)) == 533333
    assert parts[d(4, 7)] == 166666
    assert parts[d(5, 7)] == 116666
    assert held(d(7)) == 1000000
    assert held(d(7, 2)) == 0
    assert sum(changes.values()) == 0


def test_pending_payday_does_not_increase_reserve():
    cycle = Cycle(1, d(4), 1000000, d(1), d(4))
    _, parts, held = cycle_reservations([cycle], [], [d(1, 7), d(1, 22), d(2, 7)], d(1, 22))
    assert d(1, 22) not in parts
    assert held(d(1, 23)) == held(d(1, 22))
    assert held(d(4)) == 1000000


def test_reserves_are_separate_and_excess_stays_earmarked():
    first = Cycle(1, d(4), 100, d(1), d(4))
    other = Cycle(2, d(4), 100, d(1), d(4))
    _, parts, held = cycle_reservations([first, other], [(1, d(1), 150)], [d(2)])
    assert parts[d(2)] == 100
    assert held(d(4)) == 250
    assert held(d(4, 2)) == 50
