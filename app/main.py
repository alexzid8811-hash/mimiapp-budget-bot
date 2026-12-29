from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, model_validator

from . import clock, piggy_goals, planning, vacation_funds
from .validation import APIModel, DatedConditionsIn
from .savings import check_piggy_history, protected_cents
from .money import amount as money_amount, cents
from .auth import TelegramUser, current_user
from .db import connect, ensure_user, init_db


app = FastAPI(title="Telegram Budget Mini App", version="0.1.0")
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.on_event("startup")
def startup() -> None:
    init_db()


@app.get("/")
def index() -> FileResponse:
    # The Desktop Telegram webview may otherwise combine a stale page shell with new scripts.
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store, max-age=0"})


class IncomeRuleIn(DatedConditionsIn):
    title: str = Field(min_length=1, max_length=80)
    amount: float = Field(ge=0)
    day_of_month: int = Field(ge=1, le=31)
    kind: Literal["salary", "advance", "other"] = "other"
    is_payday: bool = False
    active: bool = True


class BillRuleIn(DatedConditionsIn):
    title: str = Field(min_length=1, max_length=80)
    amount: float = Field(ge=0)
    day_of_month: int = Field(ge=1, le=31)
    # Set for a yearly payment: it is due on day_of_month of this month only.
    month_of_year: int | None = Field(default=None, ge=1, le=12)
    interval_months: int | None = Field(default=None, ge=2, le=36)
    first_due_date: date | None = None
    category_id: int | None = None
    active: bool = True

    @model_validator(mode="after")
    def valid_cycle(self):
        planning.validate_cycle(self.interval_months, self.first_due_date, self.day_of_month, self.month_of_year)
        return self


class CategoryIn(APIModel):
    title: str = Field(min_length=1, max_length=40)
    emoji: str = Field(default="💳", min_length=1, max_length=8)


class CategoryOrderIn(APIModel):
    category_ids: list[int] = Field(min_length=1)


class TransactionIn(APIModel):
    type: Literal["expense", "income"]
    amount: float = Field(gt=0)
    tx_date: date = Field(default_factory=lambda: clock.today())
    category_id: int | None = None
    note: str = Field(default="", max_length=200)
    income_destination: Literal["daily", "buffer", "piggy", "split", "reserve"] = "daily"
    # The card the money left or arrived on (cards and accounts).  Left out
    # of an edit, the operation keeps its account.
    account_id: int | None = None
    # What an expense is paid from: the daily budget, the piggy bank, the
    # emergency reserve or nothing in the budget.  Left out: as before.
    funding_envelope: Literal["spending", "piggy", "reserve", "none"] | None = None


class BillPaymentIn(APIModel):
    due_date: date
    # Cards and accounts: paid from this card (the buffer's card by default).
    account_id: int | None = None


class BillPaymentEditIn(APIModel):
    amount: float = Field(ge=0)
    remainder_destination: Literal["budget", "piggy", "carry"] = "budget"
    overrun_source: Literal["budget", "piggy"] | None = None


class SettingsIn(APIModel):
    currency: str = Field(default="RUB", pattern=r"^[A-Za-z]{3}$")
    initial_reserve: float = Field(default=0, ge=0)
    forecast_months: int = Field(default=4, ge=1, le=12)
    morning_report_time: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def user_ready(user: TelegramUser) -> int:
    ensure_user(user.id, user.first_name, user.username)
    return user.id


def rows(sql: str, params: tuple = ()) -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def one(sql: str, params: tuple = ()) -> dict | None:
    with connect() as con:
        r = con.execute(sql, params).fetchone()
        return dict(r) if r else None


def category_exists(con, uid: int, category_id: int | None) -> bool:
    return category_id is not None and con.execute(
        "SELECT 1 FROM categories WHERE id=? AND user_id=?", (category_id, uid)
    ).fetchone() is not None


def require_category(con, uid: int, category_id: int | None) -> None:
    if category_id is not None and not category_exists(con, uid, category_id):
        raise HTTPException(422, "Категория не найдена")


def income_fields(uid: int, payload: TransactionIn, con) -> tuple[str, float | None]:
    """Destination and reserve percent of a generic income operation.

    In the irregular-income mode every income is split and takes the current
    percent; "split" and "reserve" exist only in that mode."""
    from . import irregular_engine  # local import: optional mode

    if payload.type != "income":
        return "daily", None
    settings = irregular_engine.settings_for(uid, con)
    if settings["budget_mode"] == "irregular":
        destination = payload.income_destination
        if destination in ("daily", "buffer"):
            destination = "split"
        return destination, settings["reserve_percent"]
    if payload.income_destination in ("split", "reserve"):
        raise HTTPException(422, "Это направление дохода доступно только в режиме подработок")
    return payload.income_destination, None


def transaction_account(con, uid: int, payload: TransactionIn, current: int | None = None) -> int | None:
    """Account of a generic operation: validated, or the stored one when the
    request does not mention it (the old app, or the feature switched off)."""
    from . import accounts_app  # local import: optional feature

    if "account_id" not in payload.model_fields_set:
        return current
    operation = "credit_expense" if payload.type == "expense" else payload.type
    accounts_app.check_account(con, uid, payload.account_id, operation=operation, current=current)
    return payload.account_id


def on_credit_card(con, uid: int, account_id: int | None) -> bool:
    return bool(account_id) and bool(con.execute(
        "SELECT 1 FROM accounts WHERE id=? AND user_id=? AND kind='credit'", (account_id, uid)
    ).fetchone())


def expense_funding(con, uid: int, payload: TransactionIn, current: str | None = None,
                    account_id: int | None = None) -> str | None:
    """«Из чего» of an expense, validated; the stored value when the request
    does not mention it.  A credit card purchase is outside the budget: only
    the debt grows."""
    if payload.type != "expense":
        return None
    if on_credit_card(con, uid, account_id):
        return "none"
    if "funding_envelope" not in payload.model_fields_set:
        return current
    funding = payload.funding_envelope
    if funding == "reserve":
        from . import irregular_engine  # local import: optional mode

        if not irregular_engine.is_irregular(uid, con):
            raise HTTPException(422, "Трата из резерва есть только в режиме подработок")
    return funding


def sync_expense_links(con, uid: int, tx_id: int, payload: TransactionIn, funding: str | None) -> None:
    """An expense paid from the piggy bank or the reserve keeps its envelope
    withdrawal in step; any other one has none."""
    from . import accounts_engine  # local import: optional feature

    value, day = payload.amount, payload.tx_date.isoformat()
    expense = payload.type == "expense"
    accounts_engine.sync_piggy_expense(con, uid, tx_id, funding if expense else None, value, day, payload.note)
    if expense and funding is None:
        # Not chosen: an expense paid from the reserve in the irregular mode
        # stays as it was.
        con.execute(
            "UPDATE emergency_reserve_movements SET amount=?,movement_date=? "
            "WHERE user_id=? AND expense_transaction_id=?",
            (value, day, uid, tx_id),
        )
    else:
        accounts_engine.sync_reserve_expense(con, uid, tx_id, funding if expense else None, value, day, payload.note)


def linked_reason(con, uid: int, tx_id: int) -> str | None:
    if vacation_funds.linked_income(con, uid, tx_id):
        return vacation_funds.LINKED_INCOME_MESSAGE
    from . import accounts_engine  # local import: optional feature

    return accounts_engine.locked_transaction(con, uid, tx_id)


def check_reserve(con, uid: int) -> None:
    from . import irregular_engine  # local import: optional mode

    irregular_engine.check_reserve(con, uid)


def invalidate_current_auto_reserve(user_id: int) -> None:
    today = clock.today()
    period = planning.user_period(user_id, today)
    with connect() as con:
        con.execute(
            "DELETE FROM reserve_movements WHERE user_id=? AND source='auto' AND period_start>=?",
            (user_id, period.start.isoformat()),
        )


@app.get("/api/bootstrap")
def bootstrap(user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    return {
        "budget_timezone": clock.budget_timezone(),
        "today": clock.today().isoformat(),
        "user": {"id": user.id, "first_name": user.first_name, "username": user.username},
        "settings": one("SELECT currency,initial_reserve,forecast_months,morning_report_time,budget_mode FROM settings WHERE user_id=?", (uid,)),
        "income_rules": rows("SELECT * FROM income_rules WHERE user_id=? AND archived=0 ORDER BY day_of_month,id", (uid,)),
        "bill_rules": rows("SELECT * FROM bill_rules WHERE user_id=? AND archived=0 ORDER BY day_of_month,id", (uid,)),
        "categories": rows(
            "SELECT * FROM categories WHERE user_id=? ORDER BY sort_order,id", (uid,)
        ),
    }


@app.get("/api/dashboard")
def dashboard(user: TelegramUser = Depends(current_user)) -> dict:
    """Compact home-screen numbers, derived from the same engine as /api/cashflow."""
    from . import engine  # local import: engine is independent of this module

    uid = user_ready(user)
    flow = engine.compute(uid)
    period = flow["period"]
    forecast = [
        {
            "start": row["start"], "end": row["end"], "income": row["forecast_received"],
            "mandatory": row["mandatory"], "net": row["free"],
            "delay_pending": row["delay_pending"],
            "card_period": row["card_period"] if row["delay_pending"] or row["received_on"] else None,
        }
        for row in flow["periods"][1:9]
    ]
    return {
        "today": flow["today"],
        "period": {"start": period["start"], "end": period["end"], "days_left": period["days_left"]},
        "income": flow["period_budget"],
        "mandatory": flow["mandatory_period"],
        "spent": flow["spent_period"],
        "spent_today": flow["spent_today"],
        "period_budget": flow["period_budget"],
        "remaining": flow["card_balance"],
        "daily_available": flow["available_today"],
        "today_target": flow["today_target"],
        "overspend": flow["overspend"],
        "tomorrow_limit": flow["tomorrow_limit"],
        "reserve": {
            "balance": flow["home_buffer_balance"],
            "auto_movement": 0,
            "future_target": max([row["buffer"] for row in flow["periods"]] or [0]),
            "reason": flow["reason"],
        },
        "deficit": flow["capital_shortfall"],
        "forecast": forecast,
    }


@app.get("/api/transactions")
def transactions(
    limit: int = 80, since: date | None = None, user: TelegramUser = Depends(current_user)
) -> list[dict]:
    """The latest ``limit`` operations.  ``since`` adds every operation from
    that day on, however many: «Период» in the list shows the whole card period."""
    uid = user_ready(user)
    limit = min(max(limit, 1), 300)
    if since is None:
        where, params = "ORDER BY tx_date DESC,id DESC LIMIT ?", (limit,)
    else:
        where = ("AND (t.tx_date>=? OR t.id IN (SELECT id FROM transactions WHERE user_id=? "
                 "ORDER BY tx_date DESC,id DESC LIMIT ?)) ORDER BY tx_date DESC,id DESC")
        params = (since.isoformat(), uid, limit)
    return rows(
        "SELECT t.*, c.title AS category_title, c.emoji AS category_emoji, b.title AS bill_title, "
        "CASE WHEN t.bill_carry=1 THEN MAX(0,ROUND(COALESCE(t.bill_planned_amount,t.amount)-t.amount,2)) "
        "WHEN p.direction='deposit' THEN p.amount END AS remainder_amount, "
        "CASE WHEN p.direction='withdraw' THEN p.amount ELSE 0 END AS overrun_from_piggy, "
        "a.title AS account_title, a.emoji AS account_emoji, "
        "a.archived AS account_archived, "
        "CASE WHEN t.bill_carry=1 THEN 'carry' WHEN p.direction='deposit' THEN 'piggy' ELSE 'budget' END AS remainder_destination, "
        "CASE WHEN p.direction='withdraw' THEN 'piggy' ELSE 'budget' END AS overrun_source "
        "FROM transactions t LEFT JOIN categories c ON c.id=t.category_id AND c.user_id=t.user_id "
        "LEFT JOIN bill_rules b ON b.id=t.bill_rule_id AND b.user_id=t.user_id "
        "LEFT JOIN piggy_bank_movements p ON p.user_id=t.user_id AND p.bill_payment_id=t.id "
        "LEFT JOIN accounts a ON a.id=t.account_id AND a.user_id=t.user_id "
        f"WHERE t.user_id=? {where}",
        (uid, *params),
    )


@app.get("/api/card-period")
def card_period(day: date | None = None, user: TelegramUser = Depends(current_user)) -> dict:
    """The card period containing ``day`` (today by default): «Период» in the
    operations list steps through them."""
    uid = user_ready(user)
    try:
        period = planning.user_period(uid, day or clock.today())
    except ValueError as exc:
        raise HTTPException(400, "Период карты недоступен: задайте зарплату и аванс в настройках") from exc
    return {"start": period.start.isoformat(), "end": period.end.isoformat()}


@app.post("/api/transactions")
def create_transaction(payload: TransactionIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    if payload.tx_date > clock.today():
        raise HTTPException(422, "Дата операции не может быть в будущем")
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        protected = protected_cents(con, uid)
        require_category(con, uid, payload.category_id)
        destination, percent = income_fields(uid, payload, con)
        account_id = transaction_account(con, uid, payload)
        funding = expense_funding(con, uid, payload, account_id=account_id)
        cur = con.execute(
            "INSERT INTO transactions(user_id,type,amount,tx_date,category_id,note,income_destination,reserve_percent,"
            "account_id,funding_envelope) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (uid, payload.type, payload.amount, payload.tx_date.isoformat(), payload.category_id,
             payload.note, destination, percent, account_id, funding),
        )
        tx_id = cur.lastrowid
        if funding in ("piggy", "reserve"):
            sync_expense_links(con, uid, tx_id, payload, funding)
            try:
                check_piggy_history(con, uid, protected)
                check_reserve(con, uid)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if payload.type == "income" and destination == "piggy":
            con.execute(
                "INSERT INTO piggy_bank_movements"
                "(user_id,direction,amount,movement_date,note,source,income_transaction_id) "
                "VALUES(?, 'deposit', ?, ?, ?, 'external', ?)",
                (uid, payload.amount, payload.tx_date.isoformat(), payload.note, tx_id),
            )
            check_piggy_history(con, uid)
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM transactions WHERE id=? AND user_id=?", (tx_id, uid)) or {}


@app.put("/api/transactions/{tx_id}")
def update_transaction(
    tx_id: int, payload: TransactionIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = user_ready(user)
    if payload.tx_date > clock.today():
        raise HTTPException(422, "Дата операции не может быть в будущем")
    try:
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            protected = protected_cents(con, uid)
            require_category(con, uid, payload.category_id)
            current = con.execute(
                "SELECT bill_rule_id,account_id,funding_envelope FROM transactions WHERE id=? AND user_id=?",
                (tx_id, uid),
            ).fetchone()
            if current is None:
                raise HTTPException(404, "Операция не найдена")
            if current["bill_rule_id"] is not None:
                raise HTTPException(422, "Обязательный платёж изменяется через его отдельную форму")
            locked = linked_reason(con, uid, tx_id)
            if locked:
                raise HTTPException(422, locked)
            destination, percent = income_fields(uid, payload, con)
            account_id = transaction_account(con, uid, payload, current["account_id"])
            funding = expense_funding(con, uid, payload, current["funding_envelope"], account_id)
            if (current["funding_envelope"] == "none" and on_credit_card(con, uid, current["account_id"])
                    and not on_credit_card(con, uid, account_id) and "funding_envelope" not in payload.model_fields_set):
                # Moved off the credit card without a choice: the daily budget, as usual.
                funding = None
            con.execute(
                "UPDATE transactions SET type=?,amount=?,tx_date=?,category_id=?,note=?,income_destination=?,"
                "reserve_percent=CASE WHEN ?='income' THEN COALESCE(reserve_percent,?) ELSE NULL END,"
                "account_id=?,funding_envelope=? WHERE id=? AND user_id=?",
                (
                    payload.type, payload.amount, payload.tx_date.isoformat(), payload.category_id,
                    payload.note, destination, payload.type, percent, account_id, funding, tx_id, uid,
                ),
            )
            # An expense paid from the emergency reserve or the piggy bank
            # keeps its withdrawal in step; turning it into an income drops it.
            sync_expense_links(con, uid, tx_id, payload, funding)
            con.execute("DELETE FROM piggy_bank_movements WHERE user_id=? AND income_transaction_id=?", (uid, tx_id))
            if payload.type == "income" and destination == "piggy":
                con.execute(
                    "INSERT INTO piggy_bank_movements"
                    "(user_id,direction,amount,movement_date,note,source,income_transaction_id) "
                    "VALUES(?, 'deposit', ?, ?, ?, 'external', ?)",
                    (uid, payload.amount, payload.tx_date.isoformat(), payload.note, tx_id),
                )
            check_piggy_history(con, uid, protected)
            check_reserve(con, uid)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM transactions WHERE id=? AND user_id=?", (tx_id, uid)) or {}


@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    try:
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            protected = protected_cents(con, uid)
            locked = linked_reason(con, uid, tx_id)
            if locked:
                raise HTTPException(422, locked)
            con.execute("DELETE FROM piggy_bank_movements WHERE user_id=? AND income_transaction_id=?", (uid, tx_id))
            cur = con.execute("DELETE FROM transactions WHERE id=? AND user_id=?", (tx_id, uid))
            if cur.rowcount == 0:
                raise HTTPException(404, "Operation not found")
            check_piggy_history(con, uid, protected)
            check_reserve(con, uid)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    invalidate_current_auto_reserve(uid)
    return {"ok": True}


@app.get("/api/plan")
def plan(user: TelegramUser = Depends(current_user)) -> list[dict]:
    uid = user_ready(user)
    from . import irregular_engine  # local import: optional mode

    from . import engine  # local import: engine is independent of this module

    if irregular_engine.is_irregular(uid):
        return irregular_plan(uid)
    today = clock.today()
    period = planning.user_period(uid, today)
    categories = {row['id']: row for row in rows("SELECT * FROM categories WHERE user_id=?", (uid,))}
    # The period's bills and the unpaid ones of earlier periods (debts).
    events = engine.period_bills(uid, period, today)
    for event in events:
        category = categories.get(event.get('category_id'), {})
        event.update(category_title=category.get('title'), category_emoji=category.get('emoji'))
    return events


def irregular_plan(uid: int) -> list[dict]:
    """Bills of the irregular mode: unpaid ones up to the look-ahead window and
    the ones paid during the last month, with the money put aside for them."""
    from . import irregular_engine

    flow = irregular_engine.snapshot(uid)
    categories = {row['id']: row for row in rows("SELECT * FROM categories WHERE user_id=?", (uid,))}
    rules = {row['id']: row for row in rows("SELECT id,category_id FROM bill_rules WHERE user_id=?", (uid,))}
    result = []
    for bill in flow.get("bills", []):
        category = categories.get((rules.get(bill["id"]) or {}).get("category_id"), {})
        result.append({
            **bill,
            "amount": bill["paid_amount"] if bill["paid"] else bill["amount"],
            "planned_amount": bill["amount"],
            "category_id": category.get("id"),
            "category_title": category.get("title"),
            "category_emoji": category.get("emoji"),
        })
    return result


def bill_account(con, uid: int, payload: BillPaymentIn) -> int | None:
    """A bill is paid from the card of the buffer unless another one is chosen."""
    from . import accounts_app, accounts_engine  # local import: optional feature

    if not accounts_engine.is_enabled(uid, con):
        return None
    account_id = payload.account_id
    if account_id is None:
        account_id = accounts_engine.placement(con, uid)[0].get("buffer")
    accounts_app.check_account(con, uid, account_id, operation="bill")
    return account_id


@app.post("/api/bills/{bill_id}/pay")
def pay_bill(bill_id: int, payload: BillPaymentIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    bill = one("SELECT * FROM bill_rules WHERE id=? AND user_id=?", (bill_id, uid))
    if not bill:
        raise HTTPException(404, "Bill not found")
    event = next((e for e in planning.bill_events(uid, payload.due_date, payload.due_date) if e['id'] == bill_id), None)
    if event is None:
        raise HTTPException(422, "На эту дату обязательный платёж не запланирован")
    try:
        with connect() as con:
            account_id = bill_account(con, uid, payload)
            rule = con.execute(
                "SELECT title,credit_account_id,category_id FROM bill_rules WHERE id=? AND user_id=?", (bill_id, uid)
            ).fetchone()
            # A plan version may still name a category deleted since: the
            # rule's current category then, or none, never a refusal.
            category_id = next(
                (c for c in (event.get("category_id"), rule["category_id"] if rule else None)
                 if category_exists(con, uid, c)),
                None,
            )
            cur = con.execute(
                "INSERT INTO transactions(user_id,type,amount,tx_date,category_id,note,bill_rule_id,bill_due_date,"
                "bill_planned_amount,account_id,bill_carry) VALUES(?, 'expense', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uid, event["amount"], clock.today().isoformat(), category_id,
                    event["title"], bill_id, payload.due_date.isoformat(), event["amount"], account_id,
                    int(bool(event.get("interval_months"))),
                ),
            )
            tx_id = cur.lastrowid
            if rule and rule["credit_account_id"]:
                from . import accounts_app  # local import: optional feature

                accounts_app.pay_credit_bill(con, uid, dict(rule), tx_id, account_id, event["amount"],
                                             clock.today().isoformat())
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "This bill occurrence is already marked paid") from exc
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM transactions WHERE id=?", (tx_id,)) or {}


@app.put("/api/bill-payments/{payment_id}")
def edit_bill_payment(
    payment_id: int, payload: BillPaymentEditIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = user_ready(user)
    try:
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            protected = protected_cents(con, uid)
            payment = con.execute(
                "SELECT * FROM transactions WHERE id=? AND user_id=? AND type='expense' "
                "AND bill_rule_id IS NOT NULL AND bill_due_date IS NOT NULL",
                (payment_id, uid),
            ).fetchone()
            if payment is None:
                raise HTTPException(404, "Оплаченный обязательный платёж не найден")

            due_date = date.fromisoformat(payment["bill_due_date"])
            planned = payment["bill_planned_amount"]
            if planned is None:
                planned = planning.bill_planned_amount(uid, payment["bill_rule_id"], due_date)
            if planned is None:
                planned = payment["amount"]

            planned_cents = cents(planned)
            actual_cents = cents(payload.amount)
            difference = planned_cents - actual_cents
            existing = con.execute(
                "SELECT id,direction,amount FROM piggy_bank_movements WHERE user_id=? AND bill_payment_id=?",
                (uid, payment_id),
            ).fetchone()
            previous_source = "piggy" if existing and existing["direction"] == "withdraw" else "budget"
            overrun_source = payload.overrun_source or previous_source
            carry = bool(payment["bill_carry"])
            if payload.remainder_destination == "carry" and not carry:
                raise HTTPException(422, "Перенос доступен для платежей с периодом в месяцах")
            # A custom cycle keeps its remainder in the buffer, even if an old
            # client sends the legacy default "budget".
            saved_cents = max(0, difference) if not carry and payload.remainder_destination == "piggy" else 0
            withdrawn_cents = max(0, -difference) if overrun_source == "piggy" else 0
            if withdrawn_cents:
                change = withdrawn_cents
                if existing:
                    previous_amount = cents(existing["amount"])
                    change += previous_amount if existing["direction"] == "deposit" else -previous_amount
                if change > 0 and change > piggy_goals.unassigned_cents(con, uid):
                    raise HTTPException(422, "В копилке недостаточно свободных денег для доплаты")

            con.execute(
                "UPDATE transactions SET amount=?,bill_planned_amount=? WHERE id=? AND user_id=?",
                (money_amount(actual_cents), money_amount(planned_cents), payment_id, uid),
            )
            # A planned credit card repayment: the repayment follows the amount.
            con.execute(
                "UPDATE account_transfers SET amount=? WHERE user_id=? AND transaction_id=? AND kind='credit_payment'",
                (money_amount(actual_cents), uid, payment_id),
            )
            if saved_cents or withdrawn_cents:
                direction = "withdraw" if withdrawn_cents else "deposit"
                movement_amount = money_amount(saved_cents or withdrawn_cents)
                title = "Доплата по обязательному платежу" if withdrawn_cents else "Остаток от обязательного платежа"
                note = f"{title}: {payment['note']}"[:160]
                if existing:
                    con.execute(
                        "UPDATE piggy_bank_movements SET direction=?,amount=?,movement_date=?,note=?,source='daily_budget' "
                        "WHERE id=?",
                        (direction, movement_amount, payment["tx_date"], note, existing["id"]),
                    )
                else:
                    con.execute(
                        "INSERT INTO piggy_bank_movements"
                        "(user_id,direction,amount,movement_date,note,source,bill_payment_id) "
                        "VALUES(?, ?, ?, ?, ?, 'daily_budget', ?)",
                        (uid, direction, movement_amount, payment["tx_date"], note, payment_id),
                    )
            elif existing:
                con.execute("DELETE FROM piggy_bank_movements WHERE id=?", (existing["id"],))
            from . import accounts_engine  # local import: optional feature

            accounts_engine.sync_bill_piggy(con, uid, payment_id)

            check_piggy_history(con, uid, protected)
            updated = dict(con.execute("SELECT * FROM transactions WHERE id=? AND user_id=?", (payment_id, uid)).fetchone())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    invalidate_current_auto_reserve(uid)
    return {
        "payment": updated,
        "planned_amount": money_amount(planned_cents),
        "remainder_destination": "carry" if carry else "piggy" if saved_cents else "budget",
        "remainder_amount": money_amount(max(0, difference) if carry else saved_cents),
        "overrun_source": "piggy" if withdrawn_cents else "budget",
        "overrun_from_piggy": money_amount(withdrawn_cents),
    }


@app.post("/api/income-rules")
def add_income(payload: IncomeRuleIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid, payload.effective_date) as con:
        cur = con.execute(
            "INSERT INTO income_rules(user_id,title,amount,day_of_month,kind,is_payday,active) VALUES(?,?,?,?,?,?,?)",
            (uid, payload.title, payload.amount, payload.day_of_month, payload.kind, int(payload.is_payday), int(payload.active)),
        )
        rid = cur.lastrowid
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM income_rules WHERE id=?", (rid,)) or {}


@app.put("/api/income-rules/{rule_id}")
def edit_income(rule_id: int, payload: IncomeRuleIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid, payload.effective_date, table="income_rules", record_id=rule_id) as con:
        cur = con.execute(
            "UPDATE income_rules SET title=?,amount=?,day_of_month=?,kind=?,is_payday=?,active=? WHERE id=? AND user_id=?",
            (payload.title, payload.amount, payload.day_of_month, payload.kind, int(payload.is_payday), int(payload.active), rule_id, uid),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Income rule not found")
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM income_rules WHERE id=?", (rule_id,)) or {}


@app.delete("/api/income-rules/{rule_id}")
def delete_income(rule_id: int, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid) as con:
        con.execute("UPDATE income_rules SET active=0,archived=1 WHERE id=? AND user_id=?", (rule_id, uid))
    invalidate_current_auto_reserve(uid)
    return {"ok": True}


@app.post("/api/bill-rules")
def add_bill(payload: BillRuleIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid, payload.effective_date) as con:
        require_category(con, uid, payload.category_id)
        cur = con.execute(
            "INSERT INTO bill_rules(user_id,title,amount,day_of_month,month_of_year,interval_months,first_due_date,category_id,active) VALUES(?,?,?,?,?,?,?,?,?)",
            (uid, payload.title, payload.amount, payload.day_of_month, payload.month_of_year, payload.interval_months,
             payload.first_due_date.isoformat() if payload.first_due_date else None, payload.category_id, int(payload.active)),
        )
        rid = cur.lastrowid
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM bill_rules WHERE id=?", (rid,)) or {}


@app.put("/api/bill-rules/{rule_id}")
def edit_bill(rule_id: int, payload: BillRuleIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid, payload.effective_date, table="bill_rules", record_id=rule_id) as con:
        require_category(con, uid, payload.category_id)
        cur = con.execute(
            "UPDATE bill_rules SET title=?,amount=?,day_of_month=?,month_of_year=?,interval_months=?,first_due_date=?,category_id=?,active=? WHERE id=? AND user_id=?",
            (payload.title, payload.amount, payload.day_of_month, payload.month_of_year, payload.interval_months,
             payload.first_due_date.isoformat() if payload.first_due_date else None, payload.category_id, int(payload.active), rule_id, uid),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Bill rule not found")
    invalidate_current_auto_reserve(uid)
    return one("SELECT * FROM bill_rules WHERE id=?", (rule_id,)) or {}


@app.delete("/api/bill-rules/{rule_id}")
def delete_bill(rule_id: int, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with planning.change_conditions(uid) as con:
        con.execute("UPDATE bill_rules SET active=0,archived=1 WHERE id=? AND user_id=?", (rule_id, uid))
    invalidate_current_auto_reserve(uid)
    return {"ok": True}


@app.post("/api/categories")
def add_category(payload: CategoryIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    try:
        with connect() as con:
            next_order = con.execute(
                "SELECT COALESCE(MAX(sort_order),0)+1 FROM categories WHERE user_id=?",
                (uid,),
            ).fetchone()[0]
            cur = con.execute(
                "INSERT INTO categories(user_id,title,emoji,sort_order) VALUES(?,?,?,?)",
                (uid, payload.title, payload.emoji, next_order),
            )
            rid = cur.lastrowid
    except Exception as exc:
        raise HTTPException(409, "Category already exists") from exc
    return one("SELECT * FROM categories WHERE id=?", (rid,)) or {}


@app.put("/api/categories/order")
def reorder_categories(
    payload: CategoryOrderIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = user_ready(user)
    category_ids = payload.category_ids
    if len(category_ids) != len(set(category_ids)):
        raise HTTPException(422, "Категории не должны повторяться")
    with connect() as con:
        current_ids = {
            int(row[0])
            for row in con.execute("SELECT id FROM categories WHERE user_id=?", (uid,))
        }
        if set(category_ids) != current_ids:
            raise HTTPException(422, "Список категорий изменился. Обновите страницу")
        for position, category_id in enumerate(category_ids, start=1):
            con.execute(
                "UPDATE categories SET sort_order=? WHERE id=? AND user_id=?",
                (position, category_id, uid),
            )
    return {"ok": True}


@app.put("/api/categories/{category_id}")
def update_category(
    category_id: int, payload: CategoryIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = user_ready(user)
    title, emoji = payload.title.strip(), payload.emoji.strip()
    if not title or not emoji:
        raise HTTPException(422, "Укажите название и эмодзи")
    try:
        with connect() as con:
            cur = con.execute(
                "UPDATE categories SET title=?,emoji=? WHERE id=? AND user_id=?",
                (title, emoji, category_id, uid),
            )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Категория с таким названием уже есть") from exc
    if not cur.rowcount:
        raise HTTPException(404, "Категория не найдена")
    return one("SELECT * FROM categories WHERE id=?", (category_id,)) or {}


@app.delete("/api/categories/{category_id}")
def delete_category(
    category_id: int,
    move_to: int | None = None,
    user: TelegramUser = Depends(current_user),
) -> dict:
    """Delete a category; its expenses and bills move to `move_to` or lose the category."""
    uid = user_ready(user)
    with connect() as con:
        require_category(con, uid, category_id)
        if move_to == category_id:
            raise HTTPException(422, "Нельзя перенести траты в удаляемую категорию")
        require_category(con, uid, move_to)
        count = con.execute("SELECT COUNT(*) FROM categories WHERE user_id=?", (uid,)).fetchone()[0]
        if count <= 1:
            raise HTTPException(422, "Нужна хотя бы одна категория")
        for table in ("transactions", "bill_rules"):
            con.execute(
                f"UPDATE {table} SET category_id=? WHERE category_id=? AND user_id=?",
                (move_to, category_id, uid),
            )
        planning.move_bill_category(con, uid, category_id, move_to)
        con.execute("DELETE FROM categories WHERE id=? AND user_id=?", (category_id, uid))
    return {"ok": True}


@app.put("/api/settings")
def save_settings(payload: SettingsIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = user_ready(user)
    with connect() as con:
        con.execute(
            "UPDATE settings SET currency=?,initial_reserve=?,forecast_months=?,morning_report_time=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
            (payload.currency.upper(), payload.initial_reserve, payload.forecast_months, payload.morning_report_time, uid),
        )
    invalidate_current_auto_reserve(uid)
    return one("SELECT currency,initial_reserve,forecast_months,morning_report_time FROM settings WHERE user_id=?", (uid,)) or {}
