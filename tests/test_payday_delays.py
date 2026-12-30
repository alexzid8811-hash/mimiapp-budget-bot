from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from app import clock, payday_delays
from app.backup import export_user_data, restore_user_data
from app.cashflow_app import app
from app.db import connect


@pytest.fixture
def budget(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "budget.sqlite3"))
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setattr("app.russian_calendar._remote_year", lambda _: None)
    day = date(2026, 11, 19)
    monkeypatch.setattr(clock, "today", lambda: day)

    def advance(value):
        nonlocal day
        day = date.fromisoformat(value)

    with TestClient(app) as client:
        assert client.put("/api/payroll-settings", json={"payroll_enabled": True, "salary_gross": 150000}).is_success
        assert client.put("/api/cashflow-settings", json={
            "cashflow_enabled": True, "start_date": "2026-11-19", "start_capital": 20000,
        }).is_success
        assert client.put("/api/daily-cap", json={"amount": 1800, "excess_to": "buffer"}).is_success
        assert client.post("/api/piggy-bank/deposit", json={"amount": 10000}).is_success
        yield client, advance


def payday(client):
    data = client.get("/api/buffer").json()
    return next(row for row in data["periods"] + data["past_periods"] if row["payday"] == "2026-11-20")


def delay(client, days, request_id):
    return client.post("/api/cashflow/payday-delays/2026-11-21", json={"days": days, "request_id": request_id})


def confirm(client, actual=55000):
    return client.put("/api/cashflow/income-overrides/2026-11-21", json={"amount": actual, "confirmed": True})


def test_zero_limit_does_not_defer_new_budget_on_receipt_day():
    received = date(2026, 11, 23)
    delay = {"daily": 0, "extensions": {"extension-1": [received.isoformat()]}}
    assert payday_delays.first_regular_day(delay, received) == received


def test_unused_delay_money_is_shared_by_the_remaining_days(budget):
    client, advance = budget
    advance("2026-11-20")

    def spend(value, day):
        assert client.post("/api/transactions", json={"type": "expense", "amount": value, "tx_date": day}).is_success

    def cashflow():
        return client.get("/api/cashflow").json()

    # Start the delay with no carry from the preceding card period.
    spend(cashflow()["card_balance"], "2026-11-20")
    assert delay(client, 2, "extension-1").is_success
    advance("2026-11-21")
    assert cashflow()["today_target"] == 1800
    spend(696.30, "2026-11-21")
    assert cashflow()["tomorrow_limit"] == 2903.70

    advance("2026-11-22")
    last_day = cashflow()
    assert last_day["available_today"] == last_day["card_balance"] == 2903.70
    assert delay(client, 1, "extension-2").is_success
    extended = cashflow()
    assert extended["card_balance"] == 4703.70
    assert extended["available_today"] == 2351.85
    period = client.get("/api/analytics?mode=period").json()
    today = next(day for day in period["days"] if day["date"] == "2026-11-22")
    assert (today["delay_funding"], today["delay_limit"]) == (1800, 2351.85)

    spend(1000, "2026-11-22")
    assert cashflow()["tomorrow_limit"] == 3703.70
    advance("2026-11-23")
    assert cashflow()["available_today"] == 3703.70


def test_delay_extends_by_new_days_and_late_advance_reallocates_remaining_days(budget):
    client, advance = budget
    bill = client.post("/api/bill-rules", json={"title": "Интернет", "amount": 5000, "day_of_month": 22}).json()
    advance("2026-11-20")
    assert payday(client)["delay_daily"] == 1800
    assert delay(client, 2, "extension-1").is_success
    assert delay(client, 2, "extension-1").is_success
    assert delay(client, 2, "extension-2").is_success
    assert client.get("/api/piggy-bank").json()["balance"] == 2800
    assert payday(client)["delay_until"] == "2026-11-24"
    assert payday(client)["to_card"] == 13 * 1800
    assert payday(client)["delay_return_in_plan"] == 7200

    advance("2026-11-22")
    assert client.get("/api/cashflow").json()["today_target"] == 3600
    assert client.post(f"/api/bills/{bill['id']}/pay", json={"due_date": "2026-11-22"}).is_success

    advance("2026-11-23")
    assert confirm(client).is_success
    assert confirm(client).is_success
    flow = client.get("/api/cashflow").json()
    assert flow["period"]["end"] == "2026-11-23"
    assert flow["period"]["payday_received_on"] == "2026-11-23"
    assert flow["period"]["days_left"] == 1
    assert flow["next_period"]["days"] == 14
    assert flow["today_target"] == 9000
    assert flow["tomorrow_limit"] == 1800
    assert payday(client)["to_card"] == 14 * 1800
    assert payday(client)["received_on"] == "2026-11-23"
    assert payday(client)["funding_on"] == "2026-11-24"
    assert payday(client)["days_funded_after_delay"] == 14
    assert payday(client)["delay_repaid"] == 5400
    assert payday(client)["mandatory"] == 5000
    assert payday(client)["to_piggy"] > 0
    movements = client.get("/api/piggy-bank").json()["movements"]
    assert [row["amount"] for row in movements if row["purpose"] == "payday_delay_return"] == [1800]
    assert [row["amount"] for row in movements if row["purpose"] == "payday_delay_repayment"] == [5400]
    saved = export_user_data(1)
    restore_user_data(1, saved)
    assert client.get("/api/cashflow").json()["today_target"] == flow["today_target"]


def test_actual_pay_caps_repayment_and_correction_updates_one_movement(budget):
    client, advance = budget
    advance("2026-11-20")
    assert delay(client, 3, "extension-1").is_success
    advance("2026-11-23")
    assert confirm(client, 3000).is_success
    assert payday(client)["delay_repaid"] == 3000
    assert payday(client)["delay_repayment_remaining"] == 2400
    assert payday(client)["funding_on"] == "2026-11-24"
    assert confirm(client, 55000).is_success
    assert confirm(client, 55000).is_success
    assert payday(client)["delay_repaid"] == 5400
    assert payday(client)["delay_repayment_remaining"] == 0
    movements = client.get("/api/piggy-bank").json()["movements"]
    assert [row["amount"] for row in movements if row["purpose"] == "payday_delay_repayment"] == [5400]


def test_earlier_backup_keeps_the_original_settlement_date(budget):
    client, advance = budget
    advance("2026-11-20")
    assert delay(client, 2, "extension-1").is_success
    advance("2026-11-23")
    assert confirm(client).is_success
    backup = export_user_data(1)
    backup["backup_version"] = 16
    backup["data"]["payday_delays"][0].pop("funding_on")
    backup["data"]["payday_delays"][0].pop("repayment_movement_id")
    backup["data"]["piggy_bank_movements"] = [
        row for row in backup["data"]["piggy_bank_movements"] if row["purpose"] != "payday_delay_repayment"
    ]
    restore_user_data(1, backup)
    assert payday(client)["funding_on"] == "2026-11-23"
    assert payday(client)["days_funded_after_delay"] == 15
    assert payday(client)["delay_repaid"] == 0


def test_marked_delay_remains_unreceived_after_the_next_payday(budget):
    client, advance = budget
    advance("2026-11-20")
    assert delay(client, 1, "extension-1").is_success
    advance("2026-12-08")
    assert payday(client)["income_pending"]
    assert payday(client)["received"] == 0
    assert payday(client)["delay_return_in_plan"] == 1800
    assert delay(client, 1, "extension-2").is_success
    assert client.get("/api/cashflow").json()["today_target"] == 7200
    assert confirm(client).is_success
    with connect() as con:
        assert con.execute("SELECT received_on FROM payday_delays").fetchone()[0] == "2026-12-08"
    assert payday(client)["to_card"] == 0
    current = client.get("/api/card-period").json()
    assert current["start"] == "2026-12-08"
    previous = client.get("/api/card-period?day=2026-12-07").json()
    assert previous == {"start": "2026-11-19", "end": "2026-12-07"}


def test_insufficient_piggy_funds_do_not_partially_extend_delay(budget):
    client, advance = budget
    advance("2026-11-20")
    payload = delay(client, 6, "extension-1")
    assert payload.status_code == 422
    assert client.get("/api/piggy-bank").json()["balance"] == 10000
    assert payday(client)["delay_until"] is None
    assert delay(client, 0, "extension-2").is_success
    advance("2026-12-08")
    assert payday(client)["delay_pending"]
    assert payday(client)["received"] == 0
    assert client.get("/api/piggy-bank").json()["balance"] == 10000


def test_a_bill_due_during_delay_is_reported_separately_from_card_funding(budget):
    client, advance = budget
    assert client.post("/api/bill-rules", json={"title": "Интернет", "amount": 25000, "day_of_month": 22}).is_success
    advance("2026-11-20")
    assert delay(client, 2, "extension-1").is_success
    assert payday(client)["delay_shortfall"] > 0
    assert payday(client)["mandatory"] == 25000
    assert payday(client)["delay_due"] == 25000
    assert client.get("/api/piggy-bank").json()["balance"] == 6400


def test_delay_only_counts_bills_due_by_covered_day_and_preserves_today(budget):
    client, advance = budget
    bill = client.post("/api/bill-rules", json={"title": "Счёт", "amount": 4000, "day_of_month": 23}).json()
    advance("2026-11-20")
    before = client.get("/api/cashflow").json()
    assert delay(client, 2, "extension-1").is_success
    after = client.get("/api/cashflow").json()
    assert after["card_balance"] == before["card_balance"] + 3600
    for key in ("available_today", "today_target", "buffer_balance"):
        assert after[key] == before[key]
    row = payday(client)
    assert row["delay_check_until"] == "2026-11-22"
    assert row["delay_due"] == row["delay_shortfall"] == 0
    assert row["mandatory"] == 4000
    assert delay(client, 1, "extension-2").is_success
    assert payday(client)["delay_due"] == 4000
    advance("2026-11-24")
    assert payday(client)["delay_check_until"] == "2026-11-24"
    assert payday(client)["delay_due"] == 4000
    assert client.post(f"/api/bills/{bill['id']}/pay", json={"due_date": "2026-11-23"}).is_success
    assert payday(client)["delay_due"] == 0
    assert payday(client)["mandatory"] == 4000


def edit_delay(client, days, revision=None):
    return client.put("/api/cashflow/payday-delays/2026-11-21", json={
        "future_days": days, "revision": revision or payday(client)["delay_revision"],
    })


def test_delay_preserves_original_forecast_and_applies_it_at_receipt(budget):
    client, advance = budget
    assert client.put("/api/daily-cap", json={"amount": 1800, "excess_to": "piggy"}).is_success
    assert client.post("/api/bill-rules", json={
        "title": "Счёт", "amount": 2000, "day_of_month": 23,
    }).is_success
    advance("2026-11-20")
    original = payday(client)
    before = client.get("/api/cashflow").json()
    assert delay(client, 2, "extension-one").is_success
    flow = client.get("/api/cashflow").json()
    assert flow["period"]["end"] == "2026-11-22"
    assert flow["next_period"]["start"] == "2026-11-23"
    assert flow["next_period"]["days"] == 15
    assert flow["card_balance"] == before["card_balance"] + 3600
    assert flow["piggy_bank_balance"] == before["piggy_bank_balance"] - 3600
    assert flow["available_today"] == before["available_today"]
    expected = payday(client)
    assert expected["received"] == 0
    assert original["to_piggy"] > 0
    assert expected["to_piggy"] == pytest.approx(original["to_piggy"] + 3600)
    assert expected["to_card"] == original["to_card"] - 3600
    for key in ("mandatory", "take", "put_aside", "buffer", "yearly_saved"):
        assert expected[key] == original[key]

    advance("2026-11-22")
    bridge = client.get("/api/cashflow").json()
    for _ in range(2):
        assert confirm(client, original["payday_amount"]).is_success
        settled = payday(client)
        assert settled["received"] == original["payday_amount"]
        for key in ("to_card", "to_piggy", "buffer"):
            assert settled[key] == expected[key]
        flow = client.get("/api/cashflow").json()
        assert flow["period"]["end"] == "2026-11-22"
        assert flow["next_period"]["start"] == "2026-11-23"
        assert flow["card_balance"] == pytest.approx(bridge["card_balance"] + expected["to_card"])
        assert flow["piggy_bank_balance"] == pytest.approx(bridge["piggy_bank_balance"] + expected["to_piggy"])


def test_shorten_and_cancel_delay_restore_savings_without_confirming_payday(budget):
    client, advance = budget
    advance("2026-11-20")
    before = client.get("/api/cashflow").json()
    assert delay(client, 2, "extension-one").is_success
    row = payday(client)
    assert row["delay_future_days"] == 2 and row["delay_can_cancel"]
    assert edit_delay(client, 1, row["delay_revision"]).is_success
    assert edit_delay(client, 1, row["delay_revision"]).status_code == 409
    assert delay(client, 2, "extension-one").is_success
    assert payday(client)["delay_until"] == "2026-11-21"
    assert client.get("/api/piggy-bank").json()["balance"] == 8200
    assert edit_delay(client, 8).status_code == 422
    assert payday(client)["delay_future_days"] == 1
    assert edit_delay(client, 3).is_success
    assert payday(client)["delay_until"] == "2026-11-23"
    assert client.get("/api/piggy-bank").json()["balance"] == 4600
    assert edit_delay(client, None).is_success
    row = payday(client)
    assert row["income_pending"] and not row["delay_pending"] and not row["income_confirmed"]
    assert client.get("/api/piggy-bank").json()["balance"] == 10000
    after = client.get("/api/cashflow").json()
    for key in ("card_balance", "available_today", "buffer_balance", "pending_card_allocation"):
        assert after[key] == before[key]
    restore_user_data(1, export_user_data(1))
    assert client.get("/api/piggy-bank").json()["balance"] == 10000
    assert payday(client)["income_pending"]


def test_edit_protects_current_and_elapsed_days_and_repayment_uses_them(budget):
    client, advance = budget
    advance("2026-11-20")
    assert delay(client, 3, "extension-one").is_success
    old_revision = payday(client)["delay_revision"]
    advance("2026-11-22")
    assert edit_delay(client, 0, old_revision).status_code == 409
    assert payday(client)["delay_locked_days"] == 2
    assert not payday(client)["delay_can_cancel"]
    assert edit_delay(client, None).status_code == 422
    assert edit_delay(client, 0).is_success
    assert payday(client)["delay_pending"]
    assert client.get("/api/cashflow").json()["today_target"] == 7200
    assert client.get("/api/piggy-bank").json()["balance"] == 6400
    restore_user_data(1, export_user_data(1))
    assert confirm(client).is_success
    assert payday(client)["delay_repaid"] == 3600
    assert payday(client)["funding_on"] == "2026-11-23"
    restore_user_data(1, export_user_data(1))
    assert payday(client)["delay_repaid"] == 3600


def test_delay_updates_card_periods_spending_bills_and_reports(budget):
    from app.morning_reports import pending_morning_reports

    client, advance = budget
    bill = client.post("/api/bill-rules", json={
        "title": "Интернет", "amount": 1500, "day_of_month": 22,
    }).json()
    advance("2026-11-20")
    assert bill["id"] not in {row["id"] for row in client.get("/api/plan").json()}
    assert delay(client, 3, "extension-1").is_success
    flow = client.get("/api/cashflow").json()
    assert flow["mandatory_period"] == 1500
    assert bill["id"] in {row["id"] for row in client.get("/api/plan").json()}
    expected = {"start": "2026-11-19", "end": "2026-11-23"}
    assert client.get("/api/card-period").json() == expected
    data = client.get("/api/analytics?mode=period").json()
    assert {key: data[key] for key in expected} == expected
    assert data["payday_delays"][0]["funded_from_piggy"] == 5400
    assert data["payday_delays"][0]["received_on"] is None
    report = pending_morning_reports(datetime(2026, 11, 20, 12, 0))[0]
    assert report["period_days_left"] == flow["period"]["days_left"] == 4
    assert report["payday_delay"]["covered_until"] == "2026-11-23"

    advance("2026-11-22")
    assert client.post("/api/transactions", json={
        "type": "expense", "amount": 300, "tx_date": "2026-11-22",
    }).is_success
    assert confirm(client).is_success
    advance("2026-11-23")
    assert client.post("/api/transactions", json={
        "type": "expense", "amount": 700, "tx_date": "2026-11-23",
    }).is_success
    current = client.get("/api/analytics?mode=period").json()
    assert current["start"] == "2026-11-23"
    assert current["totals"]["daily"] == 700
    previous = client.get("/api/analytics", params={"mode": "period", "anchor": current["previous_anchor"]}).json()
    assert previous["end"] == "2026-11-22"
    assert previous["next_anchor"] == current["start"]
    assert previous["totals"]["daily"] == 300
    assert previous["days"][-1] == {
        "date": "2026-11-22", "amount": 300, "delay_funding": 1800, "delay_limit": 7200,
    }
    month = client.get("/api/analytics?mode=month").json()
    assert (month["start"], month["end"], month["totals"]["daily"]) == ("2026-11-01", "2026-11-30", 1000)
    row, = month["payday_delays"]
    assert (row["covered_days"], row["funded_from_piggy"]) == (2, 3600)
    assert row["repaid_to_piggy"] == 3600 and row["repayment_remaining"] == 0
    assert (row["received_on"], row["funding_on"]) == ("2026-11-22", "2026-11-23")


def test_analytics_updates_when_a_delay_is_marked_shortened_and_cancelled(budget):
    client, advance = budget
    advance("2026-11-20")

    def analytics():
        return client.get("/api/analytics?mode=period").json()

    assert analytics()["end"] == "2026-11-20"
    assert delay(client, 0, "mark-only").is_success
    marked = analytics()
    assert marked["end"] == "2026-11-20"
    assert marked["payday_delays"][0]["covered_days"] == 0
    assert delay(client, 3, "extension").is_success
    assert analytics()["end"] == "2026-11-23"
    assert edit_delay(client, 1).is_success
    shortened = analytics()
    assert shortened["end"] == "2026-11-21"
    assert shortened["payday_delays"][0]["covered_days"] == 1
    assert edit_delay(client, None).is_success
    cancelled = analytics()
    assert cancelled["end"] == "2026-11-20"
    assert cancelled["payday_delays"] == []


PAYOUT = "/api/cashflow/income-overrides/2026-11-21"


@pytest.mark.parametrize("days", [0, 3])
def test_excess_preview_commit_restore_and_change_distribution(budget, days):
    client, advance = budget
    assert client.put("/api/daily-cap", json={"amount": 1800, "excess_to": "piggy"}).is_success
    advance("2026-11-20")
    if days:
        assert delay(client, days, "extension-1").is_success
        advance("2026-11-23")
    expected = payday(client)["expected_amount"]
    before = export_user_data(1)
    body = {"amount": expected + 12345.67, "confirmed": True, "expected_amount": expected}
    preview = client.post(PAYOUT + "/preview", json=body)
    assert preview.is_success, preview.text
    assert export_user_data(1)["data"] == before["data"]
    options = preview.json()
    assert options["piggy"]["payday_excess"] == 12345.67
    assert options["piggy"]["delay_repaid"] == 1800 * days
    assert options["forecast"]["payday_excess"] == 0
    stale = {**options["piggy"], "buffer": options["piggy"]["buffer"] + 1}
    assert client.put(PAYOUT, json={**body, "distribution": "piggy", "preview": stale}).status_code == 409
    assert export_user_data(1)["data"] == before["data"]
    assert confirm(client, expected).is_success
    reference = client.get("/api/buffer").json()["periods"]
    restore_user_data(1, before)
    for choice in ["piggy", "piggy", "forecast", "piggy"]:
        response = client.put(PAYOUT, json={**body, "distribution": choice, "preview": options[choice]})
        assert response.is_success, response.text
        actual = payday(client)
        assert all(actual[k] == v for k, v in options[choice].items())
        records = export_user_data(1)
        movements = records["data"]["piggy_bank_movements"]
        transfers = [m for m in movements if m["purpose"] == "payday_excess"]
        assert len(transfers) == int(choice == "piggy")
        assert sum(m["purpose"] == "payday_delay_repayment" for m in movements) == int(bool(days))
        if transfers:
            assert transfers[0]["amount"] == 12345.67
            assert client.delete(f"/api/piggy-bank/movements/{transfers[0]['id']}").status_code == 422
            restore_user_data(1, records)
            assert payday(client)["payday_excess"] == 12345.67
            for plan, row in zip(reference, client.get("/api/buffer").json()["periods"], strict=True):
                for key in ("buffer", "to_card", "mandatory", "put_aside", "take"):
                    assert row[key] == plan[key]
    # Undoing a one-kopeck shortfall must also restore the original late allocation.
    assert confirm(client, expected - .01).is_success
    assert payday(client)["payday_excess"] == 0
    assert confirm(client, expected).is_success
    assert payday(client)["buffer"] == reference[0]["buffer"]
    assert payday(client)["to_piggy"] == reference[0]["to_piggy"]


def test_excess_uses_manual_forecast_and_rejects_stale_preview(budget):
    client, advance = budget
    assert client.put(PAYOUT, json={"amount": 51000}).is_success
    advance("2026-11-20")
    assert payday(client)["expected_amount"] == 51000
    body = {"amount": 53000, "distribution": "piggy"}
    assert client.put(PAYOUT, json={**body, "expected_amount": 50000}).status_code == 409
    assert payday(client)["income_pending"]
    assert client.put(PAYOUT, json=body).is_success
    assert payday(client)["payday_excess"] == 2000
    assert client.put(PAYOUT, json={**body, "amount": 54000}).is_success
    assert payday(client)["payday_excess"] == 3000
    backup = export_user_data(1)
    move = next(m for m in backup["data"]["piggy_bank_movements"] if m["purpose"] == "payday_excess")
    move["amount"] += 1
    with pytest.raises(ValueError):
        restore_user_data(1, backup)
    assert client.delete(PAYOUT).is_success
    assert payday(client)["income_pending"]
    assert not any(m["purpose"] == "payday_excess" for m in export_user_data(1)["data"]["piggy_bank_movements"])


def test_spent_excess_cannot_be_removed_by_edit_or_reset(budget):
    client, advance = budget
    advance("2026-11-20")
    expected = payday(client)["expected_amount"]
    body = {"amount": expected + 20000, "distribution": "piggy"}
    assert client.put(PAYOUT, json=body).is_success
    assert client.post("/api/piggy-bank/withdraw", json={"amount": 29000}).is_success
    before = export_user_data(1)["data"]
    assert client.put(PAYOUT, json={"amount": expected}).status_code == 422
    assert client.delete(PAYOUT).status_code == 422
    assert export_user_data(1)["data"] == before


def test_small_forecast_cannot_divert_money_owed_for_delay(budget):
    client, advance = budget
    assert client.put(PAYOUT, json={"amount": 1000}).is_success
    advance("2026-11-20")
    assert delay(client, 2, "extension-1").is_success
    owed = payday(client)["delay_daily"] * 2
    assert 1000 < owed < 5000
    advance("2026-11-22")
    assert client.put(PAYOUT, json={"amount": 5000, "distribution": "piggy"}).status_code == 422
    assert payday(client)["income_pending"]
    assert confirm(client, 5000).is_success
    assert payday(client)["delay_repaid"] == owed


def test_excess_after_next_payday_is_previewed_in_period_of_receipt(budget):
    client, advance = budget
    advance("2026-11-20")
    assert delay(client, 1, "extension-1").is_success
    advance("2026-12-08")
    body = {"amount": payday(client)["expected_amount"] + 1234, "confirmed": True}
    preview = client.post(PAYOUT + "/preview", json=body).json()["piggy"]
    assert preview["delay_repaid"] == 1800
    assert preview["payday_excess"] == 1234
    response = client.put(PAYOUT, json={**body, "distribution": "piggy", "preview": preview})
    assert response.is_success, response.text
    received = next(p for p in response.json()["periods"] if p["start"] <= "2026-12-08" <= p["end"])
    assert received["to_piggy"] == preview["to_piggy"] >= 3034
    movement, = [m for m in export_user_data(1)["data"]["piggy_bank_movements"] if m["purpose"] == "payday_excess"]
    assert movement["movement_date"] == "2026-12-08"
