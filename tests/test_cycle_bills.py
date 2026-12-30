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



def test_cycle_payment_api_late_carry_and_backup(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import clock
    from app.backup import export_user_data, restore_user_data
    from app.cashflow_app import app, cashflow_snapshot
    from app.db import connect, ensure_user, init_db

    now = [date(2026, 9, 13)]
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "budget.sqlite3"))
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setattr(clock, "today", lambda: now[0])
    monkeypatch.setattr("app.russian_calendar._remote_year", lambda _: None)
    init_db()
    ensure_user(1)
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=100000 WHERE user_id=1")
        con.execute(
            "UPDATE settings SET cashflow_enabled=1,cashflow_start_date=?,"
            "cashflow_start_capital=100000,forecast_months=4 WHERE user_id=1",
            (now[0].isoformat(),),
        )
    with TestClient(app) as client:
        response = client.post("/api/bill-rules", json={
            "title": "Серверы", "amount": 10000, "day_of_month": 13,
            "interval_months": 3, "first_due_date": "2026-12-13",
        })
        assert response.status_code == 200, response.text
        rid = response.json()["id"]
        assert [e["due_date"] for e in planning.bill_events(1, now[0], date(2027, 7, 1))
                if e["id"] == rid] == ["2026-12-13", "2027-03-13", "2027-06-13"]
        cashflow_snapshot(1)
        now[0] = date(2027, 1, 13)
        before = cashflow_snapshot(1)
        refreshed = cashflow_snapshot(1)
        assert before["buffer_balance"] == refreshed["buffer_balance"]
        assert before["card_balance"] == refreshed["card_balance"]
        old = next(c for c in before["cycle_savings"] if c["rule_id"] == rid)
        assert old["debt"] == 10000
        assert old["next_due"] == "2027-03-13"
        response = client.post(f"/api/bills/{rid}/pay", json={"due_date": "2026-12-13"})
        assert response.status_code == 200, response.text
        payment = response.json()["id"]
        response = client.put(f"/api/bill-payments/{payment}", json={"amount": 8000})
        assert response.status_code == 200, response.text
        assert response.json()["remainder_destination"] == "carry"
        assert response.json()["remainder_amount"] == 2000
        after = cashflow_snapshot(1)
        new = next(c for c in after["cycle_savings"] if c["rule_id"] == rid)
        assert new["debt"] == 0
        assert new["next_due"] == old["next_due"]
        assert round(new["saved"] - old["saved"], 2) == 2000
        assert round(after["buffer_balance"] - before["buffer_balance"], 2) == 2000
        assert after["card_balance"] == before["card_balance"]
        assert after["piggy_bank_balance"] == before["piggy_bank_balance"]
        assert round(before["current_cash"] - after["current_cash"], 2) == 8000

        data = export_user_data(1)
        assert data["backup_version"] == 20
        restore_user_data(1, data)
        restored = cashflow_snapshot(1)
        assert any(c["title"] == "Серверы" and c["saved"] == new["saved"]
                   for c in restored["cycle_savings"])


def test_refund_on_funding_day_does_not_change_that_installment():
    cycle = Cycle(1, d(4), 10000, d(1), d(4))
    funding = [d(1, 7), d(1, 22), d(2, 7), d(2, 22), d(3, 7), d(3, 22)]
    _, original, _ = cycle_reservations([cycle], [], funding)
    _, revised, held = cycle_reservations([cycle], [(1, d(2, 7), 2000)], funding)
    assert revised[d(2, 7)] == original[d(2, 7)]
    assert held(d(4)) == 10000


def test_legacy_payment_dates_are_unchanged():
    assert planning.bill_due_dates({"day_of_month": 15}, d(1), d(3, 31)) == [
        d(1, 15), d(2, 15), d(3, 15),
    ]
    assert planning.bill_due_dates({"day_of_month": 15, "month_of_year": 3}, d(1), d(12, 31)) == [d(3, 15)]
