"""Data for a once-a-day Telegram summary of the personal budget."""
from __future__ import annotations

import logging
from calendar import monthrange
from datetime import date, datetime, timedelta

from . import engine, planning
from .db import all_user_ids, connect, user_scope

logger = logging.getLogger(__name__)


def _next_rule_due_date(day_of_month: int, today: date) -> date:
    """Return the next calendar occurrence of a monthly bill rule."""
    year, month = today.year, today.month
    for _ in range(13):
        due = date(year, month, min(day_of_month, monthrange(year, month)[1]))
        if due >= today:
            return due
        month += 1
        if month == 13:
            year, month = year + 1, 1
    raise RuntimeError("Unable to calculate the next bill date")


def _nearest_unpaid_bills(user_id: int, today: date) -> tuple[date | None, list[dict]]:
    """Return every unpaid active bill on the nearest payment date."""
    with connect() as con:
        rules = con.execute(
            "SELECT id,title,amount,day_of_month,once_date,month_of_year,interval_months,first_due_date FROM bill_rules "
            "WHERE user_id=? AND active=1 AND archived=0",
            (user_id,),
        ).fetchall()
        candidates = []
        for rule in rules:
            if rule["once_date"]:
                # A one-off payment (a planned credit card repayment).
                due = date.fromisoformat(rule["once_date"])
                if due < today:
                    continue
            elif rule["interval_months"] or rule["month_of_year"]:
                # A future first date may lie beyond a normal recurrence.
                anchor = date.fromisoformat(rule["first_due_date"]) if rule["first_due_date"] else today
                from .budget import add_months
                until = add_months(max(today, anchor), rule["interval_months"] or 12)
                dates = planning.bill_due_dates(dict(rule), today, until)
                if not dates:
                    continue
                due = dates[0]
            else:
                due = _next_rule_due_date(int(rule["day_of_month"]), today)
            paid = con.execute(
                "SELECT 1 FROM transactions WHERE user_id=? AND bill_rule_id=? "
                "AND bill_due_date=? LIMIT 1",
                (user_id, int(rule["id"]), due.isoformat()),
            ).fetchone()
            if not paid:
                candidates.append({
                    "due_date": due.isoformat(),
                    "title": rule["title"],
                    "amount": float(rule["amount"]),
                })

    nearest_date = min((item["due_date"] for item in candidates), default=None)
    return nearest_date, [item for item in candidates if item["due_date"] == nearest_date]


REMIND_DAYS = (3, 0)  # a credit card payment: three days before and on the day


def accounts_summary(user_id: int, today: date) -> dict | None:
    """«Всего денег» and the credit card debt for the morning report, with a
    reminder three days before a card's payment day and on the day."""
    from . import accounts_engine  # local import: optional feature

    if not accounts_engine.is_enabled(user_id):
        return None
    snap = accounts_engine.snapshot(user_id)
    reminders = []
    for account in snap["accounts"]:
        if account["kind"] != "credit" or account["archived"] or not (account.get("debt") or 0) > 0:
            continue
        due = account.get("due_date")
        days = (date.fromisoformat(due) - today).days if due else None
        if days in REMIND_DAYS:
            reminders.append({"title": account["title"], "debt": float(account["debt"]), "due_date": due, "days": days})
    return {
        "total": float(snap["total"]),
        "credit_debt": float(snap["credit_debt"]),
        "credit_due_date": snap.get("credit_due_date"),
        "credit_reminders": reminders,
    }


def pending_morning_reports(now: datetime) -> list[dict]:
    reports: list[dict] = []
    for user_id in all_user_ids():
        # One user at a time, each inside the scope of their own database.
        # A failure with one user's file must not hold back everybody else.
        try:
            with user_scope(user_id):
                report = _pending_report(user_id, now)
        except Exception:
            logger.exception("Не удалось подготовить утренний отчёт пользователю %s", user_id)
            continue
        if report is not None:
            reports.append(report)
    return reports


def _pending_report(user_id: int, now: datetime) -> dict | None:
    today = now.date()
    yesterday = today - timedelta(days=1)
    current_time = now.strftime("%H:%M")
    with connect() as con:
        setting = con.execute(
            "SELECT morning_report_time,morning_report_resend FROM settings WHERE user_id=?", (user_id,)
        ).fetchone()
        sent = con.execute(
            "SELECT 1 FROM morning_reports WHERE user_id=? AND report_date=?",
            (user_id, today.isoformat()),
        ).fetchone()
    if setting is None:
        return None
    # After the payday is confirmed, today's report goes out once more.
    resend = bool(sent and setting["morning_report_resend"])
    if (sent and not resend) or (not sent and current_time < setting["morning_report_time"]):
        return None
    with connect() as con:
        # Keep every operation separate. A grouped category can hide a
        # transaction after its category was edited or reordered.
        expenses = [dict(row) for row in con.execute(
            "SELECT t.id,COALESCE(NULLIF(t.note,''),c.title,'Расход') AS title,t.amount "
            "FROM transactions t LEFT JOIN categories c "
            "ON c.id=t.category_id AND c.user_id=t.user_id "
            "WHERE t.user_id=? AND t.type='expense' AND t.tx_date=? ORDER BY t.id",
            (user_id, yesterday.isoformat()),
        )]
        previous = con.execute(
            "SELECT daily_limit FROM morning_reports WHERE user_id=? "
            "AND report_date<? AND daily_limit IS NOT NULL "
            "ORDER BY report_date DESC LIMIT 1", (user_id, today.isoformat())
        ).fetchone()

    from . import irregular_engine  # local import: optional mode

    if irregular_engine.is_irregular(user_id):
        report = _irregular_report(user_id, today, yesterday, expenses, previous)
        if report is None and resend:
            _clear_resend(user_id)
        if report is not None:
            report["accounts"] = accounts_summary(user_id, today)
        return report

    # The same calculation as the home screen: with the start capital
    # switched off it still runs from the latest payday.
    flow = engine.compute(user_id)
    period = flow["period"]
    nearest_date, nearest = _nearest_unpaid_bills(user_id, today)
    # Unpaid after their date: the debts stay in the report until paid.
    overdue = [
        {"due_date": e["due_date"], "title": e.get("title") or "Платёж", "amount": float(e["amount"])}
        for e in engine.overdue_bills(user_id, today)
    ]
    daily_amount = float(flow.get("available_today", 0))
    daily_limit = float(flow.get("today_target", daily_amount))
    # The first morning of a card period: yesterday's sum was the rest of the
    # previous period, so the change says nothing.  The report tells what
    # happened to the money left from that period instead.
    new_period = period["start"] == today.isoformat()
    return {
        "user_id": user_id,
        "report_date": today,
        "resend": resend,
        # The payday has come, but the money is not confirmed yet: the
        # numbers use the calculated amount and are not locked in.
        "payday_waiting": flow.get("payday_waiting"),
        "payday_delay": flow.get("payday_delay"),
        "yesterday": yesterday,
        "expenses": expenses,
        "spent_total": round(sum(float(item["amount"]) for item in expenses), 2),
        "period_days_left": period["days_left"],
        "period_remaining": float(flow.get("remaining_period", 0)),
        "card_balance": float(flow.get("current_cash", 0)),
        "daily_amount": daily_amount,
        "daily_limit": daily_limit,
        "daily_change": None if previous is None or new_period
            else round(daily_limit - float(previous["daily_limit"]), 2),
        "new_period": new_period,
        "carry": float(flow["period_carry"]),
        "carry_piggy": float(flow["period_carry_piggy"]),
        "carry_buffer": float(flow["period_carry_buffer"]),
        "piggy_balance": float(flow.get("piggy_bank_balance", 0)),
        "buffer_balance": float(flow.get("buffer_balance", 0)),
        "nearest_due_date": nearest_date,
        "nearest_days_left": None if nearest_date is None
            else (datetime.fromisoformat(nearest_date).date() - today).days,
        "nearest_bills": nearest,
        "overdue_bills": overdue,
        "accounts": accounts_summary(user_id, today),
    }


def _irregular_report(user_id: int, today: date, yesterday: date, expenses: list[dict], previous) -> dict | None:
    """Morning report of the irregular-income mode: the same numbers as its
    home screen."""
    from . import irregular_engine

    flow = irregular_engine.snapshot(user_id)
    if not flow.get("configured"):
        return None
    daily_amount = float(flow["available_today"])
    daily_limit = float(flow["today_target"])
    return {
        "mode": "irregular",
        "user_id": user_id,
        "report_date": today,
        "yesterday": yesterday,
        "expenses": expenses,
        "spent_total": round(sum(float(item["amount"]) for item in expenses), 2),
        "daily_amount": daily_amount,
        "daily_limit": daily_limit,
        "daily_change": None if previous is None
            else round(daily_limit - float(previous["daily_limit"]), 2),
        "free_balance": float(flow["free_balance"]),
        "stretch_until": flow["stretch_until"],
        "days_left": flow["days_left"],
        "reserve_balance": float(flow["reserve_balance"]),
        "reserve_days": flow["reserve_days"],
        "bills_reserved": float(flow["bills_reserved"]),
        "next_bill": flow["next_bill"],
        "bills_shortfall": flow["bills_shortfall"],
        "days_without_income": flow["days_without_income"],
        "no_income_warning": flow["no_income_warning"],
        "piggy_balance": float(flow["piggy_bank_balance"]),
    }


def _clear_resend(user_id: int) -> None:
    with connect() as con:
        con.execute("UPDATE settings SET morning_report_resend=0 WHERE user_id=?", (user_id,))


def record_morning_report(report: dict) -> None:
    with user_scope(report["user_id"]), connect() as con:
        con.execute(
            "INSERT INTO morning_reports(user_id,report_date,daily_amount,daily_limit) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id,report_date) DO UPDATE SET daily_amount=excluded.daily_amount,"
            "daily_limit=excluded.daily_limit,sent_at=CURRENT_TIMESTAMP",
            (report["user_id"], report["report_date"].isoformat(), report["daily_amount"], report["daily_limit"]),
        )
        con.execute("UPDATE settings SET morning_report_resend=0 WHERE user_id=?", (report["user_id"],))
