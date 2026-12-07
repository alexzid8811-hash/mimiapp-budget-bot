import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import clock, planning
from app.auth import current_user
from app.backup import export_user_data, restore_user_data
from app.cashflow_app import app, cashflow_settings, cashflow_snapshot, add_piggy_bank_movement, PiggyBankMovementIn, piggy_bank_balance
from app.db import connect, ensure_user, init_db, user_scope


def as_user(uid, fn, *args, **kwargs):
    with user_scope(uid):
        return fn(*args, **kwargs)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'budget.sqlite3'))
    monkeypatch.setenv('DEV_MODE', 'true')
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 15))
    monkeypatch.setattr('app.russian_calendar._remote_year', lambda _: None)
    init_db()
    ensure_user(1)
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=10000 WHERE user_id=1 AND kind='salary'")
        con.execute("UPDATE settings SET cashflow_enabled=1,cashflow_start_date='2026-09-01',"
                    "initial_reserve=1000,cashflow_start_capital=1000,forecast_months=1 WHERE user_id=1")
    with TestClient(app) as value:
        yield value


def salary_rule():
    with connect() as con:
        return dict(con.execute("SELECT * FROM income_rules WHERE user_id=1 AND kind='salary'").fetchone())


def test_scheduled_salary_counts_as_forecast_until_actual_amount_is_entered(client):
    # Start capital 1 000 on 1 September, salary forecast 10 000 on 7 September.
    assert cashflow_snapshot(1)["current_cash"] == 11000

    # The actual amount replaces the forecast for the card period it funds.
    assert client.put('/api/cashflow/income-overrides/2026-09-08', json={'amount': 10300}).status_code == 200
    assert cashflow_snapshot(1)["current_cash"] == 11300

    # A manual income is an additional income, not a confirmation.
    response = client.post(
        "/api/transactions",
        json={"type": "income", "amount": 500, "tx_date": "2026-09-11", "category_id": None, "note": "Возврат"},
    )
    assert response.status_code == 200
    assert cashflow_snapshot(1)["current_cash"] == 11800


def test_yesterday_overspend_is_not_subtracted_again_after_midnight(client, monkeypatch):
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 17))
    with connect() as con:
        con.execute(
            "UPDATE settings SET cashflow_start_date='2026-09-17',"
            "cashflow_start_capital=39000 WHERE user_id=1"
        )

    bill = client.post('/api/bill-rules', json={
        'title': 'Подписка', 'amount': 1753.55, 'day_of_month': 17,
        'effective_date': '2026-09-17',
    }).json()
    assert client.post(
        f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-17'}
    ).status_code == 200
    before = cashflow_snapshot(1)

    for amount in (120, 1445.83, 713.98):
        assert client.post('/api/transactions', json={
            'type': 'expense', 'amount': amount, 'tx_date': '2026-09-17',
        }).status_code == 200

    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 18))
    assert client.post('/api/transactions', json={
        'type': 'expense', 'amount': 120, 'tx_date': '2026-09-18',
    }).status_code == 200
    after = cashflow_snapshot(1)

    total_spent = 120 + 1445.83 + 713.98 + 120
    assert after['buffer_balance'] == before['buffer_balance']
    assert after['remaining_period'] == round(before['period_budget'] - total_spent, 2)
    assert after['current_cash'] == round(39000 - 1753.55 - total_spent, 2)
    assert round(after['remaining_period'] + after['buffer_balance'] + after['pending_card_allocation'], 2) == after['available_cash']
    # The card period ends on the payday (22nd); the buffer row ends the day before.
    assert after['periods'][0]['end'] == '2026-09-21'
    assert after['period']['end'] == '2026-09-22'
    days_left = after['period']['days_left']
    expected_today = (
        round((after['remaining_period'] + 120) * 100) // days_left
    ) / 100
    assert after['today_target'] == expected_today
    assert after['available_today'] == round(expected_today - 120, 2)
    assert after['today_target'] * days_left <= after['remaining_period'] + 120
    assert after['periods'][0]['daily'] == after['daily_target']
    assert after['periods'][0]['buffer_start'] == 39000


def test_actual_cash_and_unpaid_obligations_are_separate(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Подписка', 'amount': 100, 'day_of_month': 15,
        'effective_date': '2026-09-01',
    }).json()
    before = cashflow_snapshot(1)
    assert before['current_cash'] == 11000
    assert before['reserved_mandatory'] == 100
    assert before['available_cash'] == 10900
    assert before['mandatory_period'] == 100

    assert client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-15'}).status_code == 200
    after = cashflow_snapshot(1)
    assert after['current_cash'] == 10900
    assert after['reserved_mandatory'] == 0
    assert after['available_cash'] == 10900
    assert after['mandatory_period'] == 0
    # Paying the reserved amount changes neither the card nor the buffer.
    assert after['card_balance'] == before['card_balance']
    assert after['buffer_balance'] == before['buffer_balance']


def test_early_bill_payment_is_not_charged_again_on_due_date(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Будущий счёт', 'amount': 100, 'day_of_month': 20,
        'effective_date': '2026-09-01',
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-20'})
    assert payment.status_code == 200
    assert payment.json()['tx_date'] == '2026-09-15'
    snapshot = cashflow_snapshot(1)
    assert snapshot['current_cash'] == 10900
    # Held once, on the day the money actually left the account.
    assert snapshot['periods'][0]['mandatory'] == 100


def test_manual_transaction_can_be_edited_but_not_future_dated(client):
    created = client.post('/api/transactions', json={
        'type': 'expense', 'amount': 50, 'tx_date': '2026-09-15', 'note': 'Кофе',
    })
    assert created.status_code == 200
    tx_id = created.json()['id']
    edited = client.put(f'/api/transactions/{tx_id}', json={
        'type': 'expense', 'amount': 75, 'tx_date': '2026-09-14', 'note': 'Кофе и десерт',
    })
    assert edited.status_code == 200
    assert edited.json()['amount'] == 75
    assert edited.json()['tx_date'] == '2026-09-14'
    assert client.post('/api/transactions', json={
        'type': 'income', 'amount': 100, 'tx_date': '2026-09-16',
    }).status_code == 422


def test_legacy_vacation_reserve_migrates_into_start_capital(client):
    backup = export_user_data(1)
    backup['backup_version'] = 4
    backup['data']['settings'].pop('cashflow_start_capital')
    backup['data']['settings']['initial_reserve'] = 28000
    backup['data']['settings']['initial_vacation_reserve'] = 11000
    restore_user_data(1, backup)
    settings = export_user_data(1)['data']['settings']
    assert settings['cashflow_start_capital'] == 39000
    assert settings['initial_vacation_reserve'] == 0
    assert cashflow_snapshot(1)['current_cash'] == 39000 + 10000  # + salary of 7 September


def advance_row(snapshot, payday='2026-09-22'):
    return next(row for row in snapshot['periods'] if row['payday'] == payday)


def test_actual_payout_replaces_forecast_from_its_period_on(client, monkeypatch):
    with connect() as con:
        con.execute(
            "UPDATE income_rules SET amount=39395.22 WHERE user_id=1 AND kind='advance'"
        )

    before = cashflow_snapshot(1)
    planned = advance_row(before)
    assert planned['payday_amount'] == 39395.22
    assert planned['income_overridden'] is False
    assert planned['override_key'] == '2026-09-23'

    response = client.put(
        '/api/cashflow/income-overrides/2026-09-23', json={'amount': 41000, 'confirmed': True}
    )
    assert response.status_code == 200
    after = cashflow_snapshot(1)
    corrected = advance_row(after)
    assert corrected['planned_payday_amount'] == 39395.22
    assert corrected['payday_amount'] == 41000
    assert corrected['received'] == 41000
    assert corrected['income_overridden'] is True
    # Today's limit is bound by the money of the current period.
    assert after['daily_target'] == before['daily_target']
    assert corrected['buffer'] == round(planned['buffer'] + 41000 - 39395.22 - (
        corrected['to_card'] - planned['to_card']), 2)

    with connect() as con:
        closed = dict(con.execute(
            "SELECT period_start,amount FROM card_allocations WHERE user_id=1"
        ).fetchall())
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 23))
    later = cashflow_snapshot(1)
    assert later['current_cash'] == 52000
    # Closed periods keep their money; only the new period uses 41 000.
    with connect() as con:
        for start, value in closed.items():
            if start < '2026-09-23':
                assert con.execute(
                    "SELECT amount FROM card_allocations WHERE user_id=1 AND period_start=?", (start,)
                ).fetchone()[0] == value


def test_actual_amount_is_editable_for_current_period_but_not_closed_one(client):
    # The current card period (8–22 September) is funded by the salary of the 7th.
    assert client.put('/api/cashflow/income-overrides/2026-09-08', json={'amount': 9000}).status_code == 200
    assert advance_row(cashflow_snapshot(1), '2026-09-07')['payday_amount'] == 9000
    assert client.delete('/api/cashflow/income-overrides/2026-09-08').status_code == 200
    restored = advance_row(cashflow_snapshot(1), '2026-09-07')
    assert restored['income_overridden'] is False
    assert restored['payday_amount'] == restored['planned_payday_amount'] == 10000
    # The payday of 21 August is before the start date: nothing to correct.
    assert client.put('/api/cashflow/income-overrides/2026-08-22', json={'amount': 1}).status_code == 422
    assert client.put('/api/cashflow/income-overrides/2026-09-15', json={'amount': 1}).status_code == 422


def test_income_edits_and_deletes_preserve_past(client):
    rule = salary_rule()
    before = cashflow_snapshot(1)['current_cash']
    assert before == 11000
    rule['amount'] = 20000
    assert client.put(f"/api/income-rules/{rule['id']}", json=rule).status_code == 200
    assert cashflow_snapshot(1)['current_cash'] == before
    assert planning.income_map(1, date(2026, 10, 7), date(2026, 10, 7))[date(2026, 10, 7)] == 20000
    assert client.delete(f"/api/income-rules/{rule['id']}").status_code == 200
    assert cashflow_snapshot(1)['current_cash'] == before
    assert rule['id'] not in [r['id'] for r in client.get('/api/bootstrap').json()['income_rules']]


def test_new_rules_do_not_appear_in_past_unless_explicit(client):
    body = {'title': 'Доход', 'amount': 500, 'day_of_month': 10}
    rule = client.post('/api/income-rules', json=body).json()
    assert date(2026, 9, 10) not in planning.income_map(1, date(2026, 9, 10), date(2026, 9, 10))
    assert cashflow_snapshot(1)['current_cash'] == 11000

    # An explicit earlier date is a deliberate correction of history, but a
    # past-dated scheduled income still needs an actual transaction to be
    # counted as received -- the same rule as for salary and vacation pay.
    body['effective_date'] = '2026-09-01'
    assert client.put(f"/api/income-rules/{rule['id']}", json=body).status_code == 200
    assert planning.income_map(1, date(2026, 9, 10), date(2026, 9, 10))[date(2026, 9, 10)] == 500
    assert cashflow_snapshot(1)['current_cash'] == 11000
    assert client.post('/api/transactions', json={
        'type': 'income', 'amount': 500, 'tx_date': '2026-09-10', 'note': 'Получено',
    }).status_code == 200
    assert cashflow_snapshot(1)['current_cash'] == 11500


def test_backdated_salary_edit_preserves_unrelated_bill_history(client, monkeypatch):
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 10))
    bill = client.post('/api/bill-rules', json={'title': 'Связь', 'amount': 100, 'day_of_month': 12}).json()
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 15))
    body = {**bill, 'amount': 200}
    client.put(f"/api/bill-rules/{bill['id']}", json=body)
    rule = {**salary_rule(), 'amount': 20000, 'effective_date': '2026-09-01'}
    client.put(f"/api/income-rules/{rule['id']}", json=rule)
    assert planning.mandatory_map(1, date(2026, 9, 1), date(2026, 9, 15)) == {date(2026, 9, 12): 100}
    assert planning.mandatory_map(1, date(2026, 10, 1), date(2026, 10, 15)) == {date(2026, 10, 12): 200}


def test_payroll_settings_preserve_paid_months(client):
    with connect() as con:
        con.execute('UPDATE settings SET payroll_enabled=1,salary_gross=100000 WHERE user_id=1')
    before = cashflow_snapshot(1)['current_cash']
    response = client.put('/api/payroll-settings', json={'payroll_enabled': True, 'salary_gross': 200000})
    assert response.status_code == 200
    assert cashflow_snapshot(1)['current_cash'] == before


def test_paid_bill_amount_and_classification_survive_edit_delete(client):
    body = {'title': 'Связь', 'amount': 100, 'day_of_month': 10, 'effective_date': '2026-09-01'}
    bill = client.post('/api/bill-rules', json=body).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-10'})
    assert payment.status_code == 200
    before = cashflow_snapshot(1)['current_cash']
    body.update(amount=200, effective_date='2026-09-01')
    assert client.put(f"/api/bill-rules/{bill['id']}", json=body).status_code == 200
    assert cashflow_snapshot(1)['current_cash'] == before
    client.delete(f"/api/bill-rules/{bill['id']}")
    assert cashflow_snapshot(1)['current_cash'] == before
    with connect() as con:
        assert con.execute('SELECT bill_rule_id FROM transactions WHERE id=?', (payment.json()['id'],)).fetchone()[0] == bill['id']
    assert client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-11'}).status_code == 422


def test_paid_bill_actual_amount_can_return_remainder_to_budget_or_piggy(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Коммуналка', 'amount': 10000, 'day_of_month': 10, 'effective_date': '2026-09-01'
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-10'}).json()
    before = cashflow_snapshot(1)['current_cash']

    response = client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 8000, 'remainder_destination': 'budget'
    })
    assert response.status_code == 200
    assert response.json()['remainder_amount'] == 0
    assert planning.mandatory_map(1, date(2026, 9, 10), date(2026, 9, 10)) == {date(2026, 9, 10): 8000}
    assert cashflow_snapshot(1)['current_cash'] == before + 2000
    assert piggy_bank_balance(1) == 0

    response = client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 8000, 'remainder_destination': 'piggy'
    })
    assert response.status_code == 200
    assert response.json()['remainder_amount'] == 2000
    assert piggy_bank_balance(1) == 2000
    assert cashflow_snapshot(1)['current_cash'] == before

    response = client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 7000, 'remainder_destination': 'piggy'
    })
    assert response.status_code == 200
    assert piggy_bank_balance(1) == 3000
    with connect() as con:
        assert con.execute(
            'SELECT COUNT(*) FROM piggy_bank_movements WHERE bill_payment_id=?', (payment['id'],)
        ).fetchone()[0] == 1

    event = client.get('/api/plan').json()[0]
    assert event['amount'] == 7000
    assert event['planned_amount'] == 10000
    assert event['remainder_destination'] == 'piggy'
    assert event['remainder_amount'] == 3000
    transaction = next(row for row in client.get('/api/transactions').json() if row['id'] == payment['id'])
    assert transaction['bill_planned_amount'] == 10000
    assert transaction['remainder_destination'] == 'piggy'
    assert transaction['remainder_amount'] == 3000


def test_bill_overrun_from_piggy_is_linked_and_can_be_reversed(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Интернет', 'amount': 2000, 'day_of_month': 15, 'effective_date': '2026-09-01'
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-15'}).json()
    assert client.post('/api/piggy-bank/deposit', json={'amount': 700}).status_code == 200
    before = cashflow_snapshot(1)
    path = f"/api/bill-payments/{payment['id']}"

    for payload in ({'amount': 2500, 'overrun_source': 'piggy'}, {'amount': 2500}):
        response = client.put(path, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()['overrun_from_piggy'] == 500
    piggy = client.get('/api/piggy-bank').json()
    assert piggy['balance'] == 200
    movement, = [m for m in piggy['movements'] if m['bill_payment_id'] == payment['id']]
    assert (movement['direction'], movement['amount'], movement['movement_date']) == ('withdraw', 500, '2026-09-15')
    assert client.delete(f"/api/piggy-bank/movements/{movement['id']}").status_code == 422
    after = cashflow_snapshot(1)
    for key in ('spent_today', 'available_today', 'card_balance', 'buffer_balance'):
        assert after[key] == before[key]

    for endpoint in ('/api/plan', '/api/transactions'):
        row = next(r for r in client.get(endpoint).json() if r['amount'] == 2500)
        assert (row['overrun_source'], row['overrun_from_piggy'], row['remainder_destination']) == ('piggy', 500, 'budget')
    restore_user_data(1, export_user_data(1))
    assert piggy_bank_balance(1) == 200
    restored = client.get('/api/plan').json()[0]
    assert restored['overrun_from_piggy'] == 500
    path = f"/api/bill-payments/{restored['payment_id']}"

    assert client.put(path, json={'amount': 2800, 'overrun_source': 'piggy'}).status_code == 422
    assert client.get('/api/plan').json()[0]['amount'] == 2500
    assert piggy_bank_balance(1) == 200
    assert client.put(path, json={'amount': 2500, 'overrun_source': 'budget'}).status_code == 200
    assert piggy_bank_balance(1) == 700
    assert cashflow_snapshot(1)['spent_today'] == before['spent_today'] + 500


def test_bill_overrun_checks_the_payment_date_and_keeps_goal_money(client, monkeypatch):
    bill = client.post('/api/bill-rules', json={
        'title': 'Интернет', 'amount': 2000, 'day_of_month': 15, 'effective_date': '2026-09-01'
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-15'}).json()
    payload = {'amount': 2500, 'overrun_source': 'piggy'}
    path = f"/api/bill-payments/{payment['id']}"
    goal = client.post('/api/piggy-goals', json={'title': 'Поездка', 'target': 1000}).json()['goals'][0]
    assert client.post('/api/piggy-bank/deposit', json={'amount': 600, 'goal_id': goal['id']}).status_code == 200
    assert client.put(path, json=payload).status_code == 422
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 16))
    assert client.post('/api/piggy-bank/deposit', json={'amount': 700}).status_code == 200
    # Free money exists today, but at the payment date the withdrawal must also fit the history.
    response = client.put(path, json={'amount': 2700, 'overrun_source': 'piggy'})
    assert response.status_code == 422
    assert 'на дату операции' in response.json()['detail']
    assert client.get('/api/plan').json()[0]['amount'] == 2000
    assert piggy_bank_balance(1) == 1300


def test_bill_remainder_edit_rolls_back_if_it_would_overdraw_piggy(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Коммуналка', 'amount': 10000, 'day_of_month': 10, 'effective_date': '2026-09-01'
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-10'}).json()
    assert client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 8000, 'remainder_destination': 'piggy'
    }).status_code == 200
    assert client.post('/api/piggy-bank/withdraw', json={
        'amount': 1500, 'movement_date': '2026-09-15'
    }).status_code == 200

    response = client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 9500, 'remainder_destination': 'piggy'
    })
    assert response.status_code == 422
    with connect() as con:
        stored = con.execute('SELECT amount FROM transactions WHERE id=?', (payment['id'],)).fetchone()[0]
        saved = con.execute(
            'SELECT amount FROM piggy_bank_movements WHERE bill_payment_id=?', (payment['id'],)
        ).fetchone()[0]
    assert stored == 8000
    assert saved == 2000


def test_payout_override_replaces_only_the_payout(client, monkeypatch):
    assert client.post('/api/income-rules', json={
        'title': 'Доход внутри периода', 'amount': 500, 'day_of_month': 25,
        'kind': 'other', 'effective_date': '2026-09-01',
    }).status_code == 200
    assert client.put(
        '/api/cashflow/income-overrides/2026-09-23', json={'amount': 12000, 'confirmed': True}
    ).status_code == 200

    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    snapshot = cashflow_snapshot(1)
    assert snapshot['current_cash'] == 1000 + 10000 + 12000
    row = advance_row(snapshot)
    # Other income of the period is still expected on its own date.
    assert row['received'] == 12500


def test_bill_remainder_link_survives_backup_restore(client):
    bill = client.post('/api/bill-rules', json={
        'title': 'Коммуналка', 'amount': 10000, 'day_of_month': 10, 'effective_date': '2026-09-01'
    }).json()
    payment = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-10'}).json()
    client.put(f"/api/bill-payments/{payment['id']}", json={
        'amount': 8000, 'remainder_destination': 'piggy'
    })
    backup = export_user_data(1)
    ensure_user(2)
    restore_user_data(2, backup)

    assert as_user(2, piggy_bank_balance, 2) == 2000
    with connect(2) as con:
        linked = con.execute(
            'SELECT t.amount,p.amount FROM transactions t JOIN piggy_bank_movements p '
            'ON p.bill_payment_id=t.id WHERE t.user_id=2'
        ).fetchone()
    assert tuple(linked) == (8000, 2000)


def test_history_boundaries_do_not_rewrite_previous_payday(client):
    rule = {**salary_rule(), 'day_of_month': 16}
    client.put(f"/api/income-rules/{rule['id']}", json=rule)
    period = planning.user_period(1, date(2026, 9, 15))
    assert period.start == date(2026, 9, 8)
    assert period.end == date(2026, 9, 16)


def test_backup_restores_piggy_to_new_and_existing_users(client):
    assert client.post('/api/piggy-bank/deposit', json={'amount': 300, 'movement_date': '2026-09-12'}).status_code == 200
    backup = export_user_data(1)
    ensure_user(2)
    restore_user_data(2, backup)
    assert as_user(2, piggy_bank_balance, 2) == 300
    client.post('/api/piggy-bank/deposit', json={'amount': 100, 'movement_date': '2026-09-13'})
    restore_user_data(1, backup)
    assert piggy_bank_balance(1) == 300


def test_backup_restores_cashflow_income_overrides(client):
    assert client.put(
        '/api/cashflow/income-overrides/2026-09-23', json={'amount': 41000}
    ).status_code == 200
    backup = export_user_data(1)
    assert backup["backup_version"] == 18
    assert backup['data']['cashflow_income_overrides'][0]['amount'] == 41000
    ensure_user(2)
    restore_user_data(2, backup)
    corrected = advance_row(as_user(2, cashflow_snapshot, 2))
    assert corrected['payday_amount'] == 41000
    assert corrected['income_overridden'] is True


def test_backup_restores_buffer_floor(client):
    assert client.put('/api/buffer-floor', json={'amount': 3000}).status_code == 200
    backup = export_user_data(1)
    assert backup['data']['settings']['buffer_floor'] == 3000
    ensure_user(2)
    restore_user_data(2, backup)
    assert as_user(2, cashflow_settings, 2)['buffer_floor'] == 3000
    # Older backups have no minimum.
    del backup['data']['settings']['buffer_floor']
    restore_user_data(2, backup)
    assert as_user(2, cashflow_settings, 2)['buffer_floor'] == 0


def test_backup_remaps_archived_rule_history(client):
    rule = {**salary_rule(), 'amount': 20000}
    client.put(f"/api/income-rules/{rule['id']}", json=rule)
    client.delete(f"/api/income-rules/{rule['id']}")
    backup = export_user_data(1)
    ensure_user(2)
    restore_user_data(2, backup)
    assert as_user(2, cashflow_snapshot, 2)['current_cash'] == cashflow_snapshot(1)['current_cash'] == 11000
    # A second export/import must remain valid after ID remapping.
    restore_user_data(2, export_user_data(2))
    assert as_user(2, cashflow_snapshot, 2)['current_cash'] == 11000


def test_version_one_backup_without_piggy_replaces_all_data(client):
    backup = export_user_data(1)
    backup['backup_version'] = 1
    del backup['data']['piggy_bank_movements']
    del backup['data']['plan_history']
    client.post('/api/piggy-bank/deposit', json={'amount': 300, 'movement_date': '2026-09-12'})
    restore_user_data(1, backup)
    assert piggy_bank_balance(1) == 0


@pytest.mark.parametrize('field,value', [('salary_day', 0), ('advance_day', 32), ('forecast_months', 0), ('tax_rate', 101), ('cashflow_start_date', 'broken'), ('salary_gross', float('inf'))])
def test_invalid_backup_never_changes_existing_data(client, field, value):
    before = export_user_data(1)['data']
    payload = export_user_data(1)
    payload['data']['settings'][field] = value
    with pytest.raises(ValueError):
        restore_user_data(1, payload)
    assert export_user_data(1)['data'] == before


def test_invalid_backup_references_rejected(client):
    backup = export_user_data(1)
    backup['data']['transactions'] = [{'id': 1, 'type': 'expense', 'amount': 1, 'tx_date': '2026-09-15', 'category_id': 99999}]
    assert client.post('/api/backup/restore', json=backup).status_code == 422
    assert client.get('/api/dashboard').status_code == 200


def test_legacy_dashboard_only_tracks_explicit_daily_budget_piggy_transfers(client):
    client.put('/api/cashflow-settings', json={'cashflow_enabled': False, 'start_date': '2026-09-01', 'start_capital': 1000})
    before = client.get('/api/dashboard').json()['remaining']
    client.post('/api/piggy-bank/deposit', json={'amount': 1000, 'movement_date': '2026-09-15'})
    assert client.get('/api/dashboard').json()['remaining'] == before
    client.post('/api/piggy-bank/withdraw', json={'amount': 400, 'movement_date': '2026-09-15'})
    assert client.get('/api/dashboard').json()['remaining'] == before


@pytest.mark.parametrize('operation', ['expense', 'new_bill', 'edit_bill'])
def test_foreign_categories_rejected(client, operation):
    ensure_user(2)
    category = 99999  # exists only in user 2's own database
    with connect(2) as con:
        con.execute("INSERT INTO categories(id,user_id,title,emoji) VALUES(?,2,'Чужая','🕵️')", (category,))
    body = {'title': 'Тест', 'amount': 1, 'day_of_month': 15, 'category_id': category}
    if operation == 'expense':
        response = client.post('/api/transactions', json={'type': 'expense', 'amount': 1, 'category_id': category})
    elif operation == 'new_bill':
        response = client.post('/api/bill-rules', json=body)
    else:
        bill = client.post('/api/bill-rules', json={**body, 'category_id': None}).json()
        response = client.put(f"/api/bill-rules/{bill['id']}", json=body)
    assert response.status_code == 422


def test_categories_can_be_reordered_and_new_category_is_appended(client):
    before = client.get('/api/bootstrap').json()['categories']
    reversed_ids = [row['id'] for row in reversed(before)]
    response = client.put('/api/categories/order', json={'category_ids': reversed_ids})
    assert response.status_code == 200
    after = client.get('/api/bootstrap').json()['categories']
    assert [row['id'] for row in after] == reversed_ids

    created = client.post('/api/categories', json={'title': 'Частая', 'emoji': '⭐'}).json()
    final = client.get('/api/bootstrap').json()['categories']
    assert final[-1]['id'] == created['id']


def test_category_order_rejects_incomplete_or_duplicate_lists(client):
    ids = [row['id'] for row in client.get('/api/bootstrap').json()['categories']]
    assert client.put('/api/categories/order', json={'category_ids': ids[:-1]}).status_code == 422
    assert client.put('/api/categories/order', json={'category_ids': [ids[0], *ids]}).status_code == 422


def test_category_can_be_renamed(client):
    first, second = client.get('/api/bootstrap').json()['categories'][:2]
    response = client.put(f"/api/categories/{first['id']}", json={'title': ' Еда ', 'emoji': '🥗'})
    assert response.status_code == 200
    assert (response.json()['title'], response.json()['emoji']) == ('Еда', '🥗')
    assert client.put(f"/api/categories/{first['id']}", json={'title': second['title'], 'emoji': '🥗'}).status_code == 409
    assert client.put('/api/categories/99999', json={'title': 'Нет', 'emoji': '❓'}).status_code == 404


def test_deleted_category_moves_expenses_and_bills(client):
    first, second, third = client.get('/api/bootstrap').json()['categories'][:3]
    tx = client.post('/api/transactions', json={'type': 'expense', 'amount': 10, 'category_id': first['id']}).json()
    bill = client.post('/api/bill-rules', json={'title': 'Связь', 'amount': 5, 'day_of_month': 10, 'category_id': first['id']}).json()
    assert client.delete(f"/api/categories/{first['id']}?move_to={first['id']}").status_code == 422
    assert client.delete(f"/api/categories/{first['id']}?move_to={second['id']}").status_code == 200
    ids = [row['id'] for row in client.get('/api/bootstrap').json()['categories']]
    assert first['id'] not in ids
    moved = next(row for row in client.get('/api/transactions').json() if row['id'] == tx['id'])
    assert moved['category_id'] == second['id']
    rules = client.get('/api/bootstrap').json()['bill_rules']
    assert next(row for row in rules if row['id'] == bill['id'])['category_id'] == second['id']

    tx2 = client.post('/api/transactions', json={'type': 'expense', 'amount': 3, 'category_id': third['id']}).json()
    assert client.delete(f"/api/categories/{third['id']}").status_code == 200
    orphan = next(row for row in client.get('/api/transactions').json() if row['id'] == tx2['id'])
    assert orphan['category_id'] is None


def test_last_category_cannot_be_deleted(client):
    ids = [row['id'] for row in client.get('/api/bootstrap').json()['categories']]
    for category_id in ids[:-1]:
        assert client.delete(f'/api/categories/{category_id}').status_code == 200
    assert client.delete(f'/api/categories/{ids[-1]}').status_code == 422
    assert client.delete('/api/categories/99999').status_code == 422


def test_backdated_withdrawal_and_removal_preserve_running_balance(client):
    deposit = client.post('/api/piggy-bank/deposit', json={'amount': 300, 'movement_date': '2026-09-12'}).json()['movement']
    assert client.post('/api/piggy-bank/withdraw', json={'amount': 100, 'movement_date': '2026-09-01'}).status_code == 422
    assert client.post('/api/piggy-bank/withdraw', json={'amount': 200, 'movement_date': '2026-09-13'}).status_code == 200
    client.post('/api/piggy-bank/deposit', json={'amount': 1000, 'movement_date': '2026-09-14'})
    assert client.delete(f"/api/piggy-bank/movements/{deposit['id']}").status_code == 422
    assert piggy_bank_balance(1) == 1100


def test_simultaneous_withdrawals_cannot_overdraw(client):
    client.post('/api/piggy-bank/deposit', json={'amount': 100, 'movement_date': '2026-09-12'})
    def withdraw():
        try:
            with user_scope(1):  # worker threads do not inherit the request's user
                add_piggy_bank_movement(1, 'withdraw', PiggyBankMovementIn(amount=80, movement_date=date(2026, 9, 15)))
            return 200
        except HTTPException as exc:
            return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: withdraw(), range(2))) == [200, 422]
    assert piggy_bank_balance(1) == 20


def test_telegram_required_when_dev_mode_not_set(monkeypatch):
    monkeypatch.delenv('DEV_MODE', raising=False)
    monkeypatch.setenv('BOT_TOKEN', 'dummy:test')
    with pytest.raises(HTTPException) as exc:
        asyncio.run(current_user(None))
    assert exc.value.status_code == 401


def test_clock_uses_budget_timezone_at_midnight(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 9, 14, 21, 30, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(clock, 'datetime', FixedDatetime)
    monkeypatch.setenv('BUDGET_TIMEZONE', 'Europe/Moscow')
    assert clock.today() == date(2026, 9, 15)
    monkeypatch.setenv('BUDGET_TIMEZONE', 'Asia/Vladivostok')
    assert clock.today() == date(2026, 9, 15)


def test_existing_database_migration_preserves_data(client):
    with connect() as con:
        con.execute('DROP TABLE plan_history')
        con.execute('ALTER TABLE income_rules DROP COLUMN archived')
        con.execute('ALTER TABLE bill_rules DROP COLUMN archived')
    init_db()
    init_db()
    assert cashflow_snapshot(1)['current_cash'] == 11000
    assert salary_rule()['amount'] == 10000


def test_payment_columns_are_added_before_linked_piggy_index(tmp_path, monkeypatch):
    database = tmp_path / 'legacy-budget.sqlite3'
    monkeypatch.setenv('DATABASE_PATH', str(database))
    with sqlite3.connect(database) as con:
        con.executescript('''
            CREATE TABLE users (id INTEGER PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '', username TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO users(id) VALUES(1);
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                type TEXT NOT NULL,
                amount REAL NOT NULL,
                tx_date TEXT NOT NULL,
                category_id INTEGER,
                note TEXT NOT NULL DEFAULT '',
                bill_rule_id INTEGER,
                bill_due_date TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE piggy_bank_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                direction TEXT NOT NULL,
                amount REAL NOT NULL,
                movement_date TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        ''')
    con.close()

    init_db()
    init_db()
    with connect(1) as con:
        transaction_columns = {row[1] for row in con.execute('PRAGMA table_info(transactions)')}
        piggy_columns = {row[1] for row in con.execute('PRAGMA table_info(piggy_bank_movements)')}
        indexes = {row[1] for row in con.execute('PRAGMA index_list(piggy_bank_movements)')}
    assert 'bill_planned_amount' in transaction_columns
    assert 'bill_payment_id' in piggy_columns
    assert 'ux_piggy_bill_payment' in indexes


def test_backup_restores_bill_history_and_paid_links(client):
    rule = client.post('/api/bill-rules', json={'title':'Связь','amount':100,'day_of_month':10,'effective_date':'2026-09-01'}).json()
    client.post(f"/api/bills/{rule['id']}/pay", json={'due_date':'2026-09-10'})
    client.delete(f"/api/bill-rules/{rule['id']}")
    ensure_user(2)
    restore_user_data(2, export_user_data(1))
    assert as_user(2, cashflow_snapshot, 2)['current_cash'] == cashflow_snapshot(1)['current_cash'] == 10900
    events = as_user(2, planning.bill_events, 2, date(2026, 9, 1), date(2026, 9, 15))
    assert len(events) == 1
    assert events[0]['amount'] == 100
    assert events[0]['paid'] is True


def test_moving_bill_day_mid_month_keeps_one_occurrence(client, monkeypatch):
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 23))
    rule = client.post('/api/bill-rules', json={'title':'авто','amount':25000,'day_of_month':22,'effective_date':'2026-09-01'}).json()
    client.put(f"/api/bill-rules/{rule['id']}", json={'title':'авто','amount':25000,'day_of_month':24,'effective_date':'2026-09-23'})
    events = planning.bill_events(1, date(2026, 9, 22), date(2026, 10, 6))
    assert [(e['due_date'], e['amount']) for e in events] == [('2026-09-24', 25000)]
    assert planning.unpaid_mandatory_map(1, date(2026, 9, 22), date(2026, 10, 6)) == {date(2026, 9, 24): 25000}


def test_moving_paid_bill_day_does_not_charge_it_again_that_month(client):
    rule = client.post('/api/bill-rules', json={'title':'авто','amount':25000,'day_of_month':10,'effective_date':'2026-09-01'}).json()
    client.post(f"/api/bills/{rule['id']}/pay", json={'due_date':'2026-09-10'})
    client.put(f"/api/bill-rules/{rule['id']}", json={'title':'авто','amount':25000,'day_of_month':24,'effective_date':'2026-09-15'})
    events = planning.bill_events(1, date(2026, 9, 1), date(2026, 10, 31))
    assert [(e['due_date'], e['paid']) for e in events] == [('2026-09-10', True), ('2026-10-24', False)]


def test_changing_future_payout_keeps_money_already_moved_to_card(client):
    before = cashflow_snapshot(1)
    current = before['periods'][0]
    future = next(p for p in before['periods'] if p['received_editable'] and p['payday'] > '2026-09-15')
    response = client.put(f"/api/cashflow/income-overrides/{future['override_key']}",
                          json={'amount': future['payday_amount'] + 50000})
    assert response.status_code == 200
    after = cashflow_snapshot(1)
    assert after['periods'][0]['to_card'] == current['to_card']
    assert after['daily_target'] == before['daily_target']
    changed = next(p for p in after['periods'] if p['override_key'] == future['override_key'])
    assert changed['to_card'] > future['to_card']


def test_editing_a_payout_only_changes_periods_from_it_on_regardless_of_order(client):
    """Editing period X freezes every period before X exactly as shown, and
    only recalculates X and later. This holds however many edits are made,
    whichever order they touch the plan in."""
    with connect() as con:
        con.execute("UPDATE settings SET forecast_months=6 WHERE user_id=1")

    def editable(snapshot):
        return [p for p in snapshot['periods'] if p['received_editable']]

    original = cashflow_snapshot(1)
    future = editable(original)
    assert len(future) >= 4, "need at least four editable payouts for this test"
    # future[0] is the payout funding the period shown as periods[0] (already
    # received but still open); pick the ones after it so B, C and A are each
    # a distinct, later period.
    start_row, b_row, c_row, a_row = original['periods'][0], future[1], future[2], future[3]

    # Edit the later payout A: everything before it (Старт, B, C) must stay
    # exactly as it was before this edit.
    resp = client.put(f"/api/cashflow/income-overrides/{a_row['override_key']}",
                      json={'amount': a_row['payday_amount'] + 200000})
    assert resp.status_code == 200
    after_a = cashflow_snapshot(1)
    for key, before_row in ((start_row['start'], start_row), (b_row['override_key'], b_row), (c_row['override_key'], c_row)):
        row = start_row if key == start_row['start'] else next(p for p in after_a['periods'] if p['override_key'] == key)
        assert row['to_card'] == before_row['to_card'], key
    a_after_first_edit = next(p for p in after_a['periods'] if p['override_key'] == a_row['override_key'])
    assert a_after_first_edit['to_card'] != a_row['to_card']

    # Now edit the earlier payout B: everything before B (just Старт) keeps
    # the original value; B onward (including C and A) is recalculated, even
    # though A was frozen a moment ago by the first edit.
    resp = client.put(f"/api/cashflow/income-overrides/{b_row['override_key']}",
                      json={'amount': b_row['payday_amount'] + 500000})
    assert resp.status_code == 200
    after_b = cashflow_snapshot(1)
    assert after_b['periods'][0]['to_card'] == start_row['to_card']
    c_after_second_edit = next(p for p in after_b['periods'] if p['override_key'] == c_row['override_key'])
    assert c_after_second_edit['to_card'] != c_row['to_card']
    a_after_second_edit = next(p for p in after_b['periods'] if p['override_key'] == a_row['override_key'])
    assert a_after_second_edit['payday_amount'] == a_row['payday_amount'] + 200000
    assert a_after_second_edit['to_card'] != a_after_first_edit['to_card']


def test_transaction_edit_that_would_overdraw_piggy_is_rejected_not_crashed(client):
    tx = client.post('/api/transactions', json={
        'type': 'income', 'amount': 500, 'tx_date': '2026-09-10', 'income_destination': 'piggy',
    }).json()
    assert client.post('/api/piggy-bank/withdraw', json={'amount': 500, 'movement_date': '2026-09-12'}).status_code == 200
    response = client.put(f"/api/transactions/{tx['id']}", json={'type': 'expense', 'amount': 500, 'tx_date': '2026-09-10'})
    assert response.status_code == 422
    assert client.get('/api/transactions').json()[0]['income_destination'] == 'piggy'


def test_linked_piggy_movement_cannot_be_deleted_on_its_own(client):
    client.post('/api/transactions', json={
        'type': 'income', 'amount': 500, 'tx_date': '2026-09-10', 'income_destination': 'piggy',
    })
    movement = client.get('/api/piggy-bank').json()['movements'][0]
    assert client.delete(f"/api/piggy-bank/movements/{movement['id']}").status_code == 422
    assert piggy_bank_balance(1) == 500


def test_backup_keeps_planned_payroll_changes_and_report_time(client):
    assert client.post('/api/payroll-changes', json={
        'effective_month': '2026-11-01', 'salary_gross': 150000, 'bonus_gross': 0,
    }).status_code == 200
    assert client.put('/api/settings', json={'morning_report_time': '07:30'}).status_code == 200
    backup = export_user_data(1)
    with connect() as con:
        con.execute("DELETE FROM payroll_changes WHERE user_id=1")
        con.execute("UPDATE settings SET morning_report_time='09:00' WHERE user_id=1")
    restore_user_data(1, backup)
    changes = client.get('/api/payroll-settings').json()['changes']
    assert [(c['effective_month'], c['salary_gross']) for c in changes] == [('2026-11-01', 150000)]
    assert client.get('/api/bootstrap').json()['settings']['morning_report_time'] == '07:30'


def test_morning_report_matches_home_screen_without_start_capital(client):
    from app.morning_reports import pending_morning_reports
    with connect() as con:
        con.execute("UPDATE settings SET cashflow_enabled=0 WHERE user_id=1")
    home = client.get('/api/dashboard').json()
    report = pending_morning_reports(datetime(2026, 9, 15, 12, 0))[0]
    assert home['daily_available'] > 0
    assert report['daily_amount'] == home['daily_available']
    assert report['period_remaining'] == home['remaining']


def test_confirming_received_payout_saves_amount_and_marks_it_received(client, monkeypatch):
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    before = advance_row(cashflow_snapshot(1))
    assert before['income_pending'] is True
    assert before['income_confirmed'] is False

    response = client.put(f"/api/cashflow/income-overrides/{before['override_key']}",
                          json={'amount': 41000, 'confirmed': True})
    assert response.status_code == 200
    after = advance_row(cashflow_snapshot(1))
    assert after['payday_amount'] == 41000
    assert after['income_confirmed'] is True
    assert after['income_pending'] is False

    # A later amount correction keeps the payout confirmed.
    client.put(f"/api/cashflow/income-overrides/{before['override_key']}", json={'amount': 40000})
    again = advance_row(cashflow_snapshot(1))
    assert again['payday_amount'] == 40000
    assert again['income_confirmed'] is True

    backup = export_user_data(1)
    assert backup['data']['cashflow_income_overrides'][0]['confirmed'] == 1


def test_future_payout_is_not_pending_confirmation(client):
    future = advance_row(cashflow_snapshot(1))
    assert future['payday'] > '2026-09-15'
    assert future['income_pending'] is False


def test_unconfirmed_payday_is_not_counted_until_confirmed(client, monkeypatch):
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=20000 WHERE user_id=1 AND kind='advance'")
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 23))
    waiting = cashflow_snapshot(1)
    assert waiting['payday_waiting'] == '2026-09-22'
    row = advance_row(waiting)
    assert row['income_pending'] is True
    # Until confirmation the plan uses the calculated amount (no false
    # shortfall), but the card money it funds is not locked in.
    assert row['received'] == row['payday_amount'] == 20000
    with connect() as con:
        assert con.execute("SELECT COUNT(*) FROM card_allocations WHERE user_id=1 AND funded_on='2026-09-22'").fetchone()[0] == 0

    client.put(f"/api/cashflow/income-overrides/{row['override_key']}",
               json={'amount': 21000, 'confirmed': True})
    confirmed = cashflow_snapshot(1)
    assert confirmed['payday_waiting'] is None
    assert advance_row(confirmed)['received'] == 21000
    # The balances change only after «Получил ✓», by the whole amount.
    assert confirmed['available_cash'] == round(waiting['available_cash'] + 21000, 2)
    with connect() as con:
        assert con.execute("SELECT COUNT(*) FROM card_allocations WHERE user_id=1 AND funded_on='2026-09-22'").fetchone()[0] == 1


def test_morning_report_waits_for_payday_and_is_resent_after_confirmation(client, monkeypatch):
    from app.morning_reports import pending_morning_reports, record_morning_report
    from bot import morning_report_text

    with connect() as con:
        con.execute("UPDATE income_rules SET amount=20000 WHERE user_id=1 AND kind='advance'")
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    now = datetime(2026, 9, 22, 12, 0)
    report = pending_morning_reports(now)[0]
    assert report['payday_waiting'] == '2026-09-22'
    assert report['resend'] is False
    assert 'не подтверждена' in morning_report_text(report)
    record_morning_report(report)
    assert pending_morning_reports(now) == []

    row = advance_row(cashflow_snapshot(1))
    client.put(f"/api/cashflow/income-overrides/{row['override_key']}",
               json={'amount': row['payday_amount'] + 1000, 'confirmed': True})
    again = pending_morning_reports(now)[0]
    assert again['resend'] is True
    assert again['payday_waiting'] is None
    assert again['card_balance'] == round(report['card_balance'] + row['payday_amount'] + 1000, 2)
    assert 'Зарплата подтверждена' in morning_report_text(again)
    record_morning_report(again)
    assert pending_morning_reports(now) == []


def test_unconfirmed_payday_does_not_create_false_shortfall_for_bills_right_after(client, monkeypatch):
    """A bill due the day after an unconfirmed payday must not show the buffer
    as negative: the plan uses the calculated amount until confirmation."""
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=20000 WHERE user_id=1 AND kind='advance'")
    assert client.post('/api/bill-rules', json={
        'title': 'Авто', 'amount': 15000, 'day_of_month': 23, 'effective_date': '2026-09-01',
    }).status_code == 200
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    snapshot = cashflow_snapshot(1)
    assert snapshot['payday_waiting'] == '2026-09-22'
    row = advance_row(snapshot)
    assert row['income_pending'] is True
    assert snapshot['capital_shortfall'] == 0
    assert row['buffer'] >= 0
    assert row['received'] == 20000
    # The current balances do not include the unconfirmed money yet.
    before = cashflow_snapshot(1)
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 21))
    yesterday = cashflow_snapshot(1)
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    assert before['buffer_balance'] == yesterday['buffer_balance']
    assert before['pending_card_allocation'] == 0


def test_entering_amount_of_a_payday_that_came_confirms_it(client, monkeypatch):
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=20000 WHERE user_id=1 AND kind='advance'")
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 22))
    row = advance_row(cashflow_snapshot(1))
    assert row['income_pending'] is True
    # «Изменить» sends no "confirmed" flag: the actual amount still confirms.
    assert client.put(f"/api/cashflow/income-overrides/{row['override_key']}",
                      json={'amount': 19500}).status_code == 200
    after = cashflow_snapshot(1)
    assert after['payday_waiting'] is None
    assert advance_row(after)['income_confirmed'] is True


@pytest.mark.parametrize("payday,payout", [(date(2026, 9, 22), 20000), (date(2026, 10, 7), 10000)])
def test_home_reserves_wait_for_payday_confirmation(client, monkeypatch, payday, payout):
    with connect() as con:
        con.execute("UPDATE income_rules SET amount=20000 WHERE user_id=1 AND kind='advance'")
    if payday.month == 10:
        monkeypatch.setattr(clock, "today", lambda: date(2026, 9, 22))
        assert client.put("/api/cashflow/income-overrides/2026-09-23", json={
            "amount": 20000, "confirmed": True,
        }).is_success
    bill = client.post("/api/bill-rules", json={
        "title": "Интернет", "amount": 5000, "day_of_month": payday.day, "once_date": payday.isoformat(),
    })
    assert bill.is_success, bill.text
    before_payday = payday - timedelta(days=1)
    next_day = payday + timedelta(days=1)
    monkeypatch.setattr(clock, "today", lambda: before_payday)
    before = cashflow_snapshot(1)
    for day in (payday, next_day):
        monkeypatch.setattr(clock, "today", lambda: day)
        pending = cashflow_snapshot(1)
        assert pending["payday_waiting"] == payday.isoformat()
        assert pending["home_buffer_balance"] == before["buffer_balance"]
        assert pending["piggy_bank_balance"] == before["piggy_bank_balance"]
        assert pending["buffer_balance"] == before["buffer_balance"] - 5000
        assert client.get("/api/dashboard").json()["reserve"]["balance"] == pending["home_buffer_balance"]

    assert client.post("/api/piggy-bank/deposit", json={"amount": 100}).is_success
    still_pending = cashflow_snapshot(1)
    assert still_pending["piggy_bank_balance"] == before["piggy_bank_balance"] + 100
    assert still_pending["home_buffer_balance"] == before["buffer_balance"]

    assert client.post(f"/api/bills/{bill.json()['id']}/pay", json={"due_date": payday.isoformat()}).is_success
    assert cashflow_snapshot(1)["home_buffer_balance"] == before["buffer_balance"] - 5000

    assert client.put(f"/api/cashflow/income-overrides/{next_day}", json={
        "amount": payout, "confirmed": True,
    }).is_success
    after = cashflow_snapshot(1)
    assert after["payday_waiting"] is None
    assert after["home_buffer_balance"] == after["buffer_balance"]


def test_plan_lists_closed_periods_and_explains_daily_amount(client, monkeypatch):
    monkeypatch.setattr(clock, 'today', lambda: date(2026, 9, 25))
    snapshot = cashflow_snapshot(1)
    past = snapshot['past_periods']
    assert past and all(p['past'] and not p['received_editable'] for p in past)
    assert past[-1]['end'] < snapshot['periods'][0]['start']
    assert past[0]['start'] == '2026-09-01'
    for row in snapshot['periods'][1:3]:
        # The daily amount spreads the card money plus the carry-over.
        days = row['card_period']['days']
        assert row['daily'] == pytest.approx((row['to_card'] + row['carry_in']) / days, abs=0.01 * days)


def category_id(client, title):
    return next(c['id'] for c in client.get('/api/bootstrap').json()['categories'] if c['title'] == title)


@pytest.mark.parametrize('move', [True, False])
def test_bill_of_a_deleted_category_can_still_be_marked_paid(client, move):
    home, other = category_id(client, 'Дом'), category_id(client, 'Другое')
    bill = client.post('/api/bill-rules', json={
        'title': 'Квартплата', 'amount': 500, 'day_of_month': 20, 'category_id': home,
        'effective_date': '2026-08-01'}).json()
    # A later edit: the August payment is planned from the older version.
    edited = {'title': 'Квартплата', 'amount': 600, 'day_of_month': 20, 'category_id': home}
    assert client.put(f"/api/bill-rules/{bill['id']}", json=edited).status_code == 200
    query = f'?move_to={other}' if move else ''
    assert client.delete(f'/api/categories/{home}{query}').status_code == 200
    expected = other if move else None
    planned = next(e for e in client.get('/api/plan').json() if e['id'] == bill['id'])
    assert planned['category_id'] == expected
    for due in ('2026-09-20', '2026-08-20'):
        paid = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': due})
        assert paid.status_code == 200, (due, paid.text)
        assert paid.json()['category_id'] == expected


def test_startup_repairs_plan_versions_with_a_deleted_category_and_keeps_a_copy(client, tmp_path):
    home, other = category_id(client, 'Дом'), category_id(client, 'Другое')
    bill = client.post('/api/bill-rules', json={
        'title': 'Квартплата', 'amount': 500, 'day_of_month': 20, 'category_id': home}).json()
    # What deleting a category did before the fix: only the live rules moved.
    with connect() as con:
        con.execute('UPDATE bill_rules SET category_id=? WHERE category_id=?', (other, home))
        con.execute('DELETE FROM categories WHERE id=?', (home,))
    # Even before the repair a payment is not refused.
    paid = client.post(f"/api/bills/{bill['id']}/pay", json={'due_date': '2026-09-20'})
    assert paid.status_code == 200 and paid.json()['category_id'] == other
    client.delete(f"/api/transactions/{paid.json()['id']}")

    init_db()
    planned = next(e for e in client.get('/api/plan').json() if e['id'] == bill['id'])
    assert planned['category_id'] == other and planned['category_title'] == 'Другое'
    copies = list((tmp_path / 'backups').glob('*-before-repair/1.sqlite3'))
    assert len(copies) == 1
    with sqlite3.connect(copies[0]) as copy:
        snapshots = [row[0] for row in copy.execute('SELECT snapshot FROM plan_history')]
    assert any(f'"category_id": {home}' in snapshot for snapshot in snapshots)
    init_db()
    assert len(list((tmp_path / 'backups').glob('*/1.sqlite3'))) == 1


def test_transactions_since_adds_every_operation_of_the_period(client):
    for day in ("2026-09-02", "2026-09-08", "2026-09-10", "2026-09-12", "2026-09-14"):
        response = client.post("/api/transactions", json={
            "type": "income", "amount": 100, "tx_date": day, "category_id": None, "note": day,
        })
        assert response.status_code == 200
    dates = lambda url: [row["tx_date"] for row in client.get(url).json()]
    # The list alone stops at the limit.
    assert dates("/api/transactions?limit=2") == ["2026-09-14", "2026-09-12"]
    # «Период» needs the whole card period, however many operations it has.
    assert dates("/api/transactions?limit=2&since=2026-09-08") == [
        "2026-09-14", "2026-09-12", "2026-09-10", "2026-09-08"]
    # The latest operations stay even when they are older than ``since``.
    assert dates("/api/transactions?limit=5&since=2026-09-13") == [
        "2026-09-14", "2026-09-12", "2026-09-10", "2026-09-08", "2026-09-02"]
    assert client.get("/api/transactions?since=вчера").status_code == 422


def test_card_period_steps_back_through_paydays(client):
    # Salary on 7 September (Monday), the advance on 22 August falls on a
    # Saturday and comes on Friday the 21st: periods start the day after.
    current = client.get("/api/card-period").json()
    assert current == {"start": "2026-09-08", "end": "2026-09-22"}
    previous = client.get("/api/card-period?day=2026-09-07").json()
    assert previous == {"start": "2026-08-22", "end": "2026-09-07"}
    assert client.get("/api/card-period?day=2026-08-21").json()["end"] == "2026-08-21"
    assert client.get("/api/card-period?day=завтра").status_code == 422


def test_piggy_bank_since_adds_every_movement_of_the_period(client):
    from app.cashflow_app import piggy_bank_snapshot
    for day in ("2026-09-02", "2026-09-08", "2026-09-10"):
        response = client.post("/api/piggy-bank/deposit", json={"amount": 10, "movement_date": day})
        assert response.status_code == 200, response.text
    dates = lambda **kw: [m["movement_date"] for m in as_user(1, piggy_bank_snapshot, 1, **kw)["movements"]]
    assert dates(limit=1) == ["2026-09-10"]
    assert dates(limit=1, since=date(2026, 9, 8)) == ["2026-09-10", "2026-09-08"]
    limited = client.get("/api/piggy-bank?limit=1&since=2026-09-08").json()["movements"]
    assert [m["movement_date"] for m in limited] == ["2026-09-10", "2026-09-08"]
    listed = client.get("/api/piggy-bank?since=2026-09-08").json()["movements"]
    assert [m["movement_date"] for m in listed] == ["2026-09-10", "2026-09-08", "2026-09-02"]
