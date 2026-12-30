"""HTTP API for the card / buffer / piggy-bank model.

All numbers come from :mod:`app.engine`; this module only validates requests
and stores operations.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import Depends, HTTPException
from pydantic import Field

from . import payroll_app as base
from . import clock, engine, irregular_engine, payday_delays, piggy_goals, vacation_funds
from .db import user_transaction
from .validation import APIModel
from .savings import check_piggy_history
from .auth import TelegramUser, current_user
from .money import amount, cents


app = base.app
legacy = base.legacy


class CashflowSettingsIn(APIModel):
    cashflow_enabled: bool = False
    start_date: date
    start_capital: float = Field(default=0, ge=0)


class PiggyBankMovementIn(APIModel):
    amount: float = Field(gt=0)
    movement_date: date = Field(default_factory=lambda: clock.today())
    note: str = Field(default="", max_length=160)
    source: Literal["external", "daily_budget"] = "external"
    # Cards and accounts, outside money only: the card it came from (a
    # deposit) or went to (a withdrawal); None: from or to outside.
    account_id: int | None = None
    # False: the money already lies on the piggy bank's card («Добавить в копилку»).
    account_move: bool = True
    # A goal of the piggy bank: the deposit is set aside for it, the
    # withdrawal is taken from it.  None: no goal.
    goal_id: int | None = None


class PiggyToCardIn(APIModel):
    amount: float = Field(gt=0)
    movement_date: date = Field(default_factory=lambda: clock.today())
    note: str = Field(default="", max_length=160)
    # "today" adds the whole amount to today's sum (e.g. a purchase paid from
    # the piggy bank); "cover_overspend" does the same but only up to today's
    # overspend.  In both cases the remaining days keep their limit.
    # "transfer" adds money to the period and is spread over the remaining days.
    purpose: Literal["transfer", "today", "cover_overspend"] = "transfer"
    # The goal the money is taken from (None: the money set aside for no goal).
    goal_id: int | None = None


class DailyCapIn(APIModel):
    # None: no maximum.
    amount: float | None = Field(default=None, gt=0)
    # Where the money above the maximum goes.
    excess_to: Literal["buffer", "piggy"] = "buffer"


class VacationTransferIn(APIModel):
    part: str = Field(pattern=r"^\d{4}-\d{2}:(advance|salary)$")


class BufferFloorIn(APIModel):
    # None or 0: no minimum.
    amount: float | None = Field(default=None, ge=0)


class BufferToPiggyIn(APIModel):
    amount: float = Field(gt=0)
    note: str = Field(default="", max_length=160)


class CashflowIncomeOverrideIn(APIModel):
    distribution: Literal["forecast", "piggy"] | None = None
    preview: dict[str, float] | None = None
    expected_amount: float | None = Field(default=None, ge=0)
    amount: float = Field(ge=0)
    # True when the user confirms the payout actually arrived.
    confirmed: bool = False
    # Cards and accounts: where the confirmed money arrived (main by default).
    account_id: int | None = None


class PaydayDelayIn(APIModel):
    days: int = Field(ge=0, le=366)
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9-]+$")


class PaydayDelayEditIn(APIModel):
    future_days: int | None = Field(ge=0)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


def today_numbers(user_id: int) -> dict:
    """Today's available money and overspend of the active budget mode."""
    if irregular_engine.is_irregular(user_id):
        return irregular_engine.snapshot(user_id)
    return engine.compute(user_id, force_enabled=bool(cashflow_settings(user_id)["cashflow_enabled"]))


def cashflow_settings(user_id: int) -> dict:
    return engine.settings_for(user_id)


def cashflow_snapshot(user_id: int) -> dict:
    """Budget snapshot for an enabled start capital, otherwise a stub."""
    settings = engine.settings_for(user_id)
    if not settings["cashflow_enabled"]:
        return {"enabled": False, "settings": settings}
    return engine.compute(user_id)


def piggy_bank_balance(user_id: int, through: date | None = None) -> float:
    sql = (
        "SELECT COALESCE(SUM(CASE WHEN direction='deposit' THEN amount ELSE -amount END),0) AS balance "
        "FROM piggy_bank_movements WHERE user_id=?"
    )
    params: tuple = (user_id,)
    if through is not None:
        sql += " AND movement_date<=?"
        params = (user_id, through.isoformat())
    row = legacy.one(sql, params)
    return round(float(row["balance"]) if row else 0.0, 2)


def piggy_bank_snapshot(user_id: int, limit: int = 80, since: date | None = None) -> dict:
    """The balance, the goals and the latest ``limit`` movements.  ``since``
    adds every movement from that day on, like /api/transactions: «Период»
    lists the card ↔ piggy transfers of earlier periods too."""
    limit = min(max(limit, 1), 300)
    if since is None:
        where, params = "ORDER BY movement_date DESC,id DESC LIMIT ?", (limit,)
    else:
        where = ("AND (movement_date>=? OR id IN (SELECT id FROM piggy_bank_movements WHERE user_id=? "
                 "ORDER BY movement_date DESC,id DESC LIMIT ?)) ORDER BY movement_date DESC,id DESC")
        params = (since.isoformat(), user_id, limit)
    movements = legacy.rows(
        "SELECT id,direction,amount,movement_date,note,source,purpose,bill_payment_id,"
        "income_transaction_id,expense_transaction_id,created_at,"
        "(SELECT g.title FROM piggy_goal_moves m JOIN piggy_goals g ON g.id=m.goal_id "
        "WHERE m.piggy_movement_id=piggy_bank_movements.id) AS goal_title FROM piggy_bank_movements "
        f"WHERE user_id=? {where}",
        (user_id, *params),
    )
    with legacy.connect() as con:
        goals = piggy_goals.summary(con, user_id)
        vacation_reserves = [row for row in vacation_funds.rows(con, user_id, clock.today()) if not row["transfer_date"]]
    return {"balance": piggy_bank_balance(user_id), "movements": movements,
            "vacation_reserves": vacation_reserves, **goals}


@app.get("/api/cashflow-settings")
def get_cashflow_settings(user: TelegramUser = Depends(current_user)) -> dict:
    uid = legacy.user_ready(user)
    return cashflow_settings(uid)


@app.put("/api/cashflow-settings")
def save_cashflow_settings(payload: CashflowSettingsIn, user: TelegramUser = Depends(current_user)) -> dict:
    uid = legacy.user_ready(user)
    if payload.start_date > clock.today():
        raise HTTPException(422, "Дата старта не может быть в будущем")
    with legacy.connect() as con:
        con.execute(
            "UPDATE settings SET cashflow_enabled=?,cashflow_start_date=?,cashflow_start_capital=?,"
            "initial_vacation_reserve=0,updated_at=CURRENT_TIMESTAMP "
            "WHERE user_id=?",
            (int(payload.cashflow_enabled), payload.start_date.isoformat(), payload.start_capital, uid),
        )
        con.execute("DELETE FROM reserve_movements WHERE user_id=? AND source='auto'", (uid,))
    # A new start point is a new history: every card period is recalculated.
    engine.forget_allocations(uid)
    return cashflow_settings(uid)


@app.put("/api/daily-cap")
def save_daily_cap(payload: DailyCapIn, user: TelegramUser = Depends(current_user)) -> dict:
    """«Максимум в день» from today on: the current period is recalculated
    for its remaining days and every later period from scratch."""
    uid = legacy.user_ready(user)
    if irregular_engine.is_irregular(uid):
        raise HTTPException(422, "Максимум в день работает в режиме «Зарплата и аванс»")
    engine.set_daily_cap(uid, payload.amount, to_piggy=payload.excess_to == "piggy")
    return cashflow_settings(uid)


@app.put("/api/buffer-floor")
def save_buffer_floor(payload: BufferFloorIn, user: TelegramUser = Depends(current_user)) -> dict:
    """«Минимум буфера»: later card periods get only what keeps the buffer
    at or above it."""
    uid = legacy.user_ready(user)
    if irregular_engine.is_irregular(uid):
        raise HTTPException(422, "Минимум буфера работает в режиме «Зарплата и аванс»")
    engine.set_buffer_floor(uid, payload.amount)
    return cashflow_settings(uid)


@app.post("/api/buffer/to-piggy")
def buffer_to_piggy(payload: BufferToPiggyIn, user: TelegramUser = Depends(current_user)) -> dict:
    """Spare buffer money (kept by the daily maximum) to the piggy bank.  Only
    as much as leaves every card period and obligation as it was."""
    uid = legacy.user_ready(user)
    snapshot = cashflow_snapshot(uid)
    if not snapshot.get("enabled") or irregular_engine.is_irregular(uid):
        raise HTTPException(422, "Буфер выключен")
    spare = cents(snapshot.get("spare_buffer") or 0)
    if cents(payload.amount) > spare:
        raise HTTPException(
            422, f"Без ущерба для буфера можно перевести не больше {spare / 100:.2f}".replace(".", ","),
        )
    from . import accounts_engine

    day = clock.today().isoformat()
    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        movement_id = con.execute(
            "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose) "
            "VALUES(?,'deposit',?,?,?,'external','from_buffer')",
            (uid, payload.amount, day, payload.note or "Лишнее из буфера"),
        ).lastrowid
        # Cards and accounts: from the buffer's card to the piggy bank's.
        if accounts_engine.settings_for(con, uid)["enabled"]:
            places, _ = accounts_engine.placement(con, uid)
            accounts_engine._linked(con, uid, places.get("buffer"), places.get("piggy"), payload.amount, day,
                                    piggy=movement_id)
    return {**piggy_bank_snapshot(uid), "buffer": get_buffer(user)}


@app.get("/api/cashflow")
def get_cashflow(user: TelegramUser = Depends(current_user)) -> dict:
    uid = legacy.user_ready(user)
    return cashflow_snapshot(uid)


BUFFER_KEYS = (
    "today", "horizon_end", "daily_target", "available_today", "buffer_balance",
    "capital_shortfall", "shortfall_date", "floor_gap", "floor_gap_date", "buffer_floor", "reason",
    "periods", "past_periods", "card_balance", "tomorrow_limit",
    "daily_cap", "daily_cap_to", "period_cap_kept", "period_cap_kept_piggy", "spare_buffer",
)


@app.get("/api/buffer")
def get_buffer(user: TelegramUser = Depends(current_user)) -> dict:
    uid = legacy.user_ready(user)
    snapshot = cashflow_snapshot(uid)
    if not snapshot.get("enabled"):
        return {"enabled": False, "settings": snapshot["settings"], "periods": []}
    return {"enabled": True, "settings": snapshot["settings"], **{k: snapshot[k] for k in BUFFER_KEYS}}


def editable_payday_row(user_id: int, period_start: date) -> dict | None:
    snapshot = engine.compute(user_id, force_enabled=bool(cashflow_settings(user_id)["cashflow_enabled"]))
    return next(
        (row for row in snapshot["periods"] + snapshot["past_periods"]
         if row["override_key"] == period_start.isoformat() and row["received_editable"]),
        None,
    )


def _delay_movement(con, uid, direction, value, today, *, edited=False):
    from . import accounts_engine

    if not value:
        return
    if direction == "withdraw":
        purpose, title = "payday_delay", "Траты до выплаты"
    elif edited:
        purpose, title = "payday_delay_edit_return", "Возврат за убранные дни задержки"
    else:
        purpose, title = "payday_delay_return", "Возврат остатка после задержки выплаты"
    day = today.isoformat()
    movement = con.execute(
        "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose) "
        "VALUES(?,?,?,?,?,'daily_budget',?)", (uid, direction, amount(value), day, title, purpose),
    ).lastrowid
    accounts_engine.link_piggy(con, uid, movement, direction=direction, source="daily_budget",
                                value=amount(value), day=day)


def _repay_delay(con, uid, payday, delay, received_amount):
    from . import accounts_engine

    value = min(payday_delays.amount_to_repay(delay), cents(received_amount))
    if value == delay["repaid_cents"]:
        return
    protected = vacation_funds.protected_cents(con, uid)
    movement_id = delay["repayment_movement_id"]
    if not value:
        con.execute("DELETE FROM piggy_bank_movements WHERE id=? AND user_id=?", (movement_id, uid))
    elif movement_id:
        con.execute("UPDATE piggy_bank_movements SET amount=? WHERE id=? AND user_id=?",
                    (amount(value), movement_id, uid))
        con.execute("UPDATE account_transfers SET amount=? WHERE piggy_movement_id=? AND user_id=?",
                    (amount(value), movement_id, uid))
    else:
        day = delay["received_on"].isoformat()
        movement_id = con.execute(
            "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose) "
            "VALUES(?,'deposit',?,?,'Возврат денег за дни задержки','external','payday_delay_repayment')",
            (uid, amount(value), day),
        ).lastrowid
        con.execute("UPDATE payday_delays SET repayment_movement_id=? WHERE user_id=? AND payday=?",
                    (movement_id, uid, payday.isoformat()))
        if accounts_engine.settings_for(con, uid)["enabled"]:
            places, _ = accounts_engine.placement(con, uid)
            accounts_engine._linked(con, uid, places.get("buffer"), places.get("piggy"), amount(value), day,
                                    piggy=movement_id)
    try:
        check_piggy_history(con, uid, protected)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/cashflow/payday-delays/{period_start}")
def extend_payday_delay(
    period_start: date, payload: PaydayDelayIn, user: TelegramUser = Depends(current_user),
) -> dict:
    uid = legacy.user_ready(user)
    if irregular_engine.is_irregular(uid) or not cashflow_settings(uid)["cashflow_enabled"]:
        raise HTTPException(422, "Задержка выплаты доступна в режиме зарплаты с включённым буфером")
    today = clock.today()
    payday = period_start - timedelta(days=1)
    row = editable_payday_row(uid, period_start)
    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        delays = payday_delays.load(con, uid)
        delay = delays.get(payday)
        if delay and payload.request_id in delay["extensions"]:
            return {"ok": True}
        if (not row or not row["income_pending"] or row["payday"] != payday.isoformat()
                or (delay and delay["received_on"] is not None)
                or con.execute(
                    "SELECT 1 FROM cashflow_income_overrides WHERE user_id=? AND confirmed=1 "
                    "AND period_start IN (?,?)", (uid, period_start.isoformat(), payday.isoformat()),
                ).fetchone()):
            raise HTTPException(422, "Задержку можно добавить к выплате со статусом «ждём»")
        daily = cents(delay["daily"] if delay else row["delay_daily"])
        covered = payday_delays.bridge_days(delay) if delay else []
        first_day = max(today, period_start, covered[-1] + timedelta(days=1) if covered else today)
        all_covered = {
            day for other in delays.values() for day in payday_delays.covered_days(other)
        }
        days = [first_day + timedelta(days=offset) for offset in range(payload.days)]
        if any(day in all_covered for day in days):
            raise HTTPException(422, "На эти дни уже выделены деньги по другой задержанной выплате")
        total = daily * len(days)
        if total:
            piggy_goals.check_withdrawal(con, uid, amount(total), None)
        extensions = dict(delay["extensions"]) if delay else {}
        extensions[payload.request_id] = [day.isoformat() for day in days]
        con.execute(
            "INSERT INTO payday_delays(user_id,payday,daily,extensions) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id,payday) DO UPDATE SET extensions=excluded.extensions",
            (uid, payday.isoformat(), amount(daily), json.dumps(extensions)),
        )
        con.execute("DELETE FROM card_allocations WHERE user_id=? AND period_start=?", (uid, period_start.isoformat()))
        _delay_movement(con, uid, "withdraw", total, today)
        try:
            check_piggy_history(con, uid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"ok": True}


@app.put("/api/cashflow/payday-delays/{period_start}")
def edit_payday_delay(
    period_start: date, payload: PaydayDelayEditIn, user: TelegramUser = Depends(current_user),
) -> dict:
    uid = legacy.user_ready(user)
    if irregular_engine.is_irregular(uid) or not cashflow_settings(uid)["cashflow_enabled"]:
        raise HTTPException(422, "Задержка выплаты доступна в режиме зарплаты с включённым буфером")
    payday = period_start - timedelta(days=1)
    row = editable_payday_row(uid, period_start)
    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        today = clock.today()
        delays = payday_delays.load(con, uid)
        delay = delays.get(payday)
        if (not row or not row["delay_pending"] or not delay or delay["received_on"] is not None
                or row["delay_revision"] != payload.revision
                or payday_delays.revision(delay, today) != payload.revision):
            raise HTTPException(409, "Задержка изменилась. Обновите буфер и откройте её снова.")

        covered = payday_delays.bridge_days(delay)
        future = [day for day in covered if day > today]
        cancel = payload.future_days is None
        if cancel and not row["delay_can_cancel"]:
            raise HTTPException(422, "Можно изменить будущие дни. Для расчёта с копилкой подтвердите выплату после получения.")
        requested = 0 if payload.future_days is None else payload.future_days
        change = requested - len(future)
        if change > 366:
            raise HTTPException(422, "За одно изменение можно добавить не больше 366 дней")
        value = cents(delay["daily"]) * abs(change)
        extensions = delay["extensions"]
        if change < 0:
            removed = {day.isoformat() for day in future[requested:]}
            extensions = {key: [day for day in days if day not in removed] for key, days in extensions.items()}
        elif change > 0:
            first_day = max(today, payday, *covered) + timedelta(days=1)
            added = [first_day + timedelta(days=index) for index in range(change)]
            if set(added).intersection(day for key, other in delays.items() if key != payday
                                       for day in payday_delays.covered_days(other)):
                raise HTTPException(422, "На эти дни уже выделены деньги по другой задержанной выплате")
            if value:
                piggy_goals.check_withdrawal(con, uid, amount(value), None)
            extensions[str(uuid4())] = [day.isoformat() for day in added]
        if cancel:
            con.execute("DELETE FROM payday_delays WHERE user_id=? AND payday=?", (uid, payday.isoformat()))
        elif change:
            con.execute("UPDATE payday_delays SET extensions=? WHERE user_id=? AND payday=?",
                        (json.dumps(extensions), uid, payday.isoformat()))
        _delay_movement(con, uid, "withdraw" if change > 0 else "deposit", value, today, edited=True)
        try:
            check_piggy_history(con, uid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"ok": True}


def _sync_payday_excess(con, uid, previous_id, value, day, period_start):
    """Update one linked deposit. Its id also determines ordering in the savings history."""
    from . import accounts_engine

    if not value:
        if previous_id:
            con.execute("DELETE FROM piggy_bank_movements WHERE user_id=? AND id=? AND purpose='payday_excess'",
                        (uid, previous_id))
        return None
    if previous_id:
        con.execute("UPDATE piggy_bank_movements SET amount=? WHERE user_id=? AND id=?",
                    (amount(value), uid, previous_id))
        movement = previous_id
    else:
        movement = con.execute(
            "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,source,purpose) "
            "VALUES(?,'deposit',?,?,'external','payday_excess')", (uid, amount(value), day)
        ).lastrowid
    # Use the account that actually received the full payout. A transfer within
    # the same account has no impact on the account balance.
    income = con.execute("SELECT account_id FROM account_incomes WHERE user_id=? AND payroll_period_start=?",
                         (uid, period_start.isoformat())).fetchone()
    if income and accounts_engine.settings_for(con, uid)["enabled"]:
        places, _ = accounts_engine.placement(con, uid)
        target = places.get("piggy")
        if target == income["account_id"] or target is None:
            con.execute("DELETE FROM account_transfers WHERE user_id=? AND piggy_movement_id=?", (uid, movement))
        else:
            updated = con.execute(
                "UPDATE account_transfers SET amount=?,from_account_id=?,to_account_id=? "
                "WHERE user_id=? AND piggy_movement_id=?",
                (amount(value), income["account_id"], target, uid, movement))
            if not updated.rowcount:
                accounts_engine._linked(con, uid, income["account_id"], target, amount(value), day, piggy=movement)
    elif previous_id:
        con.execute("UPDATE account_transfers SET amount=? WHERE user_id=? AND piggy_movement_id=?",
                    (amount(value), uid, movement))
    return movement


def _check_payout_savings(con, uid, protected):
    try:
        check_piggy_history(con, uid, protected)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    piggy_goals.check_fits(con, uid)


def _payout_row(uid, period_start):
    row = editable_payday_row(uid, period_start)
    if row is None:
        raise HTTPException(422, "Фактическую сумму можно ввести только для текущей или будущей выплаты")
    return row


def _distribution(flow, period_start):
    rows = flow["periods"] + flow["past_periods"]
    payout = next((p for p in rows if p["override_key"] == period_start.isoformat()), None)
    if payout is None:
        raise HTTPException(409, "Период выплаты изменился. Обновите буфер.")
    # A payment held past the following payday is credited to the period of receipt.
    receipt = payout["received_on"] or payout["payday"]
    period = next((p for p in rows if p["start"] <= receipt <= p["end"]), payout)
    return {**{k: period[k] for k in ("put_aside", "take", "to_piggy", "to_card", "buffer")},
            "delay_repaid": payout["delay_repaid"], "payday_excess": payout["payday_excess"]}


@app.post("/api/cashflow/income-overrides/{period_start}/preview")
def preview_cashflow_income(period_start: date, payload: CashflowIncomeOverrideIn,
                            user: TelegramUser = Depends(current_user)) -> dict:
    """Compare both outcomes from the very same snapshot without writing real funds."""
    with user_transaction(user.id, preview=True) as con:
        uid = legacy.user_ready(user)
        row = _payout_row(uid, period_start)
        result = {"expected_amount": row["expected_amount"]}
        for choice in ("forecast", "piggy"):
            con.execute("SAVEPOINT scenario")
            try:
                trial = payload.model_copy(update={"distribution": choice, "preview": None})
                flow = _apply_payout(con, user, period_start, trial, row)
                result[choice] = _distribution(flow, period_start)
            except HTTPException as exc:
                if exc.status_code != 422:
                    raise
                result[choice] = {"error": exc.detail}
            finally:
                con.execute("ROLLBACK TO scenario")
                con.execute("RELEASE scenario")
        return result


@app.put("/api/cashflow/income-overrides/{period_start}")
def save_cashflow_income_override(
    period_start: date,
    payload: CashflowIncomeOverrideIn,
    user: TelegramUser = Depends(current_user),
) -> dict:
    uid = legacy.user_ready(user)
    with user_transaction(uid) as con:
        return _apply_payout(con, user, period_start, payload, _payout_row(uid, period_start))


def _apply_payout(con, user, period_start, payload, row):
    from . import accounts_engine

    uid = user.id
    today = clock.today()
    key = period_start.isoformat()
    payday = date.fromisoformat(row["payday"])
    delay = payday_delays.load(con, uid).get(payday)
    old = con.execute("SELECT * FROM cashflow_income_overrides WHERE user_id=? AND period_start=?",
                      (uid, key)).fetchone()
    confirmed = bool(payload.confirmed or row["income_pending"] or (old and old["confirmed"]))
    expected = cents(row["expected_amount"])
    actual = cents(payload.amount)
    if payload.expected_amount is not None and cents(payload.expected_amount) != expected:
        raise HTTPException(409, "Прогноз изменился. Обновите буфер и проверьте сумму выплаты.")
    old_id = old["excess_movement_id"] if old else None
    choice = payload.distribution or ("piggy" if old_id else "forecast")
    if choice == "piggy" and payload.distribution and (
            not confirmed or payday > today or actual <= expected or not cashflow_settings(uid)["cashflow_enabled"]
            or irregular_engine.is_irregular(uid)):
        raise HTTPException(422, "Перевод доступен только при получении выплаты сверх прогноза")
    excess = max(0, actual - expected) if choice == "piggy" else 0
    protected = vacation_funds.protected_cents(con, uid)
    if payload.account_id is not None:
        from .accounts_app import check_account

        check_account(con, uid, payload.account_id, operation="income")
    if not delay:
        engine.freeze_allocations_before(uid, period_start)

    # Snapshot the original plan even when the first payment was short. The
    # amount being edited later is never the reference for a new comparison.
    card = old["delay_card"] if old else None
    kept = old["delay_kept"] if old else None
    settling = bool(delay and not delay["received_on"] and confirmed)
    if settling:
        if row["delay_revision"] != payday_delays.revision(delay, today):
            raise HTTPException(409, "Задержка изменилась. Обновите буфер и подтвердите выплату снова.")
        delay["received_on"] = today
        delay["funding_on"] = payday_delays.first_regular_day(delay, today)
        covered = payday_delays.covered_days(delay)
        unused = len(payday_delays.bridge_days(delay)) - len(covered)
        _delay_movement(con, uid, "deposit", cents(delay["daily"]) * unused, today)
        con.execute("UPDATE payday_delays SET received_on=?,funding_on=? WHERE user_id=? AND payday=?",
                    (today.isoformat(), delay["funding_on"].isoformat(), uid, payday.isoformat()))
        due = payday_delays.amount_to_repay(delay)
        if (row["delay_base_allocation"] is not None
                and delay["funding_on"] <= date.fromisoformat(row["delay_base_end"])
                and len(covered) == max(0, (delay["funding_on"] - period_start).days)
                and due <= min(cents(row["delay_base_allocation"]), expected)):
            card = amount(cents(row["delay_base_allocation"]) - due)
            kept = row["delay_base_piggy_kept"]
    if delay and delay["funding_on"]:
        if excess and payday_delays.amount_to_repay(delay) > expected:
            raise HTTPException(422, "Сначала нужно вернуть деньги за задержку. Для полного перевода превышения не хватает выплаты.")
        _repay_delay(con, uid, payday, delay, amount(actual))
        if settling or not old or actual != cents(old["amount"]) or bool(old_id) != bool(excess):
            con.execute("DELETE FROM card_allocations WHERE user_id=? AND period_start=?", (uid, key))
            if card is not None and actual - excess == expected:
                con.execute(
                    "INSERT INTO card_allocations(user_id,period_start,funded_on,amount,cap_kept) VALUES(?,?,?,?,?)",
                    (uid, key, payday.isoformat(), card, kept),
                )
    received_on = delay["received_on"].isoformat() if delay and delay["received_on"] else row["payday"]
    accounts_engine.sync_payroll_income(
        con, uid, period_start=key, payday=received_on, value=amount(actual),
        confirmed=confirmed, account_id=payload.account_id,
    )
    movement = _sync_payday_excess(con, uid, old_id, excess, received_on, period_start)
    con.execute(
        "INSERT INTO cashflow_income_overrides(user_id,period_start,amount,confirmed,expected_amount,"
        "delay_card,delay_kept,excess_movement_id) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(user_id,period_start) DO UPDATE SET amount=excluded.amount,confirmed=excluded.confirmed,"
        "expected_amount=excluded.expected_amount,delay_card=excluded.delay_card,delay_kept=excluded.delay_kept,"
        "excess_movement_id=excluded.excess_movement_id,updated_at=CURRENT_TIMESTAMP",
        (uid, key, amount(actual), int(confirmed), amount(expected) if confirmed else None, card, kept, movement),
    )
    if confirmed and row["income_pending"]:
        con.execute("UPDATE settings SET morning_report_resend=1 WHERE user_id=? AND EXISTS "
                    "(SELECT 1 FROM morning_reports WHERE user_id=? AND report_date=?)",
                    (uid, uid, today.isoformat()))
    flow = get_buffer(user)
    _check_payout_savings(con, uid, protected)
    if payload.preview is not None and payload.preview != _distribution(flow, period_start):
        raise HTTPException(409, "Бюджет изменился. Сравните варианты ещё раз.")
    return flow


@app.delete("/api/cashflow/income-overrides/{period_start}")
def delete_cashflow_income_override(
    period_start: date, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = legacy.user_ready(user)
    with user_transaction(uid) as con:
        if period_start - timedelta(days=1) in payday_delays.load(con, uid):
            raise HTTPException(422, "Для задержанной выплаты можно изменить фактическую сумму")
        if editable_payday_row(uid, period_start) is None:
            raise HTTPException(422, "Выплата закрытого периода не изменяется")
        previous = con.execute("SELECT excess_movement_id FROM cashflow_income_overrides "
                               "WHERE user_id=? AND period_start=?", (uid, period_start.isoformat())).fetchone()
        if previous is None:
            raise HTTPException(404, "Корректировка выплаты не найдена")
        protected = vacation_funds.protected_cents(con, uid)
        engine.freeze_allocations_before(uid, period_start)
        con.execute("DELETE FROM cashflow_income_overrides WHERE user_id=? AND period_start=?",
                    (uid, period_start.isoformat()))
        con.execute("DELETE FROM account_incomes WHERE user_id=? AND payroll_period_start=?",
                    (uid, period_start.isoformat()))
        if previous["excess_movement_id"]:
            con.execute("DELETE FROM piggy_bank_movements WHERE user_id=? AND id=?",
                        (uid, previous["excess_movement_id"]))
        flow = get_buffer(user)
        _check_payout_savings(con, uid, protected)
        return flow


@app.get("/api/piggy-bank")
def get_piggy_bank(
    since: date | None = None, user: TelegramUser = Depends(current_user), *, limit: int = 80,
) -> dict:
    uid = legacy.user_ready(user)
    return piggy_bank_snapshot(uid, limit=limit, since=since)


def _insert_piggy(user_id: int, direction: str, amount: float, day: date, note: str,
                  source: str, purpose: str | None = None, *, account_id: int | None = None,
                  account_move: bool = True, goal_id: int | None = None) -> dict:
    from . import accounts_engine
    from .accounts_app import check_account

    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        check_account(con, user_id, account_id, operation="piggy")
        if direction == "withdraw":
            # Money set aside for a goal leaves only from that goal.
            piggy_goals.check_withdrawal(con, user_id, amount, goal_id)
        movement_id = con.execute(
            "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose) "
            "VALUES(?,?,?,?,?,?,?)",
            (user_id, direction, amount, day.isoformat(), note, source, purpose),
        ).lastrowid
        piggy_goals.link_movement(con, user_id, movement_id, goal_id, direction, amount, day.isoformat())
        # Cards and accounts: the money moves between the envelopes' cards.
        accounts_engine.link_piggy(
            con, user_id, movement_id, direction=direction, source=source, value=amount,
            day=day.isoformat(), account_id=account_id, account_move=account_move,
        )
        try:
            check_piggy_history(con, user_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return legacy.one(
        "SELECT id,direction,amount,movement_date,note,source,purpose,created_at "
        "FROM piggy_bank_movements WHERE id=? AND user_id=?",
        (movement_id, user_id),
    ) or {}


def add_piggy_bank_movement(
    user_id: int, direction: Literal["deposit", "withdraw"], payload: PiggyBankMovementIn
) -> dict:
    if payload.movement_date > clock.today():
        raise HTTPException(422, "Дата операции не может быть в будущем")
    if direction == "withdraw" and payload.source == "daily_budget":
        raise HTTPException(422, "Перевод на карту выполняется операцией «Копилка → карта»")
    if direction == "deposit" and payload.source == "daily_budget":
        if payload.movement_date != clock.today():
            raise HTTPException(422, "Перенести можно только остаток сегодняшнего дня")
        flow = today_numbers(user_id)
        if cents(payload.amount) > max(0, cents(flow.get("available_today") or 0)):
            raise HTTPException(422, "Нельзя перенести больше неизрасходованного остатка за день")
    return _insert_piggy(user_id, direction, payload.amount, payload.movement_date,
                         payload.note, payload.source, account_id=payload.account_id,
                         account_move=payload.account_move, goal_id=payload.goal_id)


@app.post("/api/piggy-bank/deposit")
def deposit_to_piggy_bank(
    payload: PiggyBankMovementIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = legacy.user_ready(user)
    movement = add_piggy_bank_movement(uid, "deposit", payload)
    return {"movement": movement, **piggy_bank_snapshot(uid)}


@app.post("/api/piggy-bank/withdraw")
def withdraw_from_piggy_bank(
    payload: PiggyBankMovementIn, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = legacy.user_ready(user)
    movement = add_piggy_bank_movement(uid, "withdraw", payload)
    return {"movement": movement, **piggy_bank_snapshot(uid)}


@app.post("/api/piggy-bank/to-card")
def piggy_bank_to_card(payload: PiggyToCardIn, user: TelegramUser = Depends(current_user)) -> dict:
    """Explicit piggy bank -> card transfer.  The piggy bank decreases and the
    current card period increases; the buffer is never touched."""
    uid = legacy.user_ready(user)
    if payload.movement_date != clock.today():
        raise HTTPException(422, "Перевод на карту выполняется сегодняшним днём")
    if payload.purpose == "cover_overspend":
        flow = today_numbers(uid)
        if cents(payload.amount) > cents(flow.get("overspend") or 0):
            raise HTTPException(422, "Сумма больше сегодняшнего перерасхода")
    note = payload.note or {
        "cover_overspend": "Покрытие перерасхода", "today": "Перевод на сегодня",
    }.get(payload.purpose, "Перевод на карту")
    movement = _insert_piggy(uid, "withdraw", payload.amount, payload.movement_date, note,
                             "daily_budget", payload.purpose, goal_id=payload.goal_id)
    return {"movement": movement, **piggy_bank_snapshot(uid)}


@app.delete("/api/piggy-bank/movements/{movement_id}")
def delete_piggy_bank_movement(
    movement_id: int, user: TelegramUser = Depends(current_user)
) -> dict:
    uid = legacy.user_ready(user)
    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        movement = con.execute(
            "SELECT income_transaction_id,bill_payment_id,expense_transaction_id,purpose,movement_date "
            "FROM piggy_bank_movements "
            "WHERE id=? AND user_id=?",
            (movement_id, uid),
        ).fetchone()
        if movement is None:
            raise HTTPException(404, "Операция копилки не найдена")
        if movement["purpose"] == "payday_excess":
            raise HTTPException(422, "Перевод связан с выплатой. Измените сумму или распределение выплаты.")
        if movement["purpose"] in ("payday_delay", "payday_delay_return", "payday_delay_edit_return",
                                   "payday_delay_repayment"):
            raise HTTPException(422, "Эта операция связана с задержкой выплаты")
        if movement["purpose"] in ("vacation_deposit", "vacation_existing_deposit"):
            raise HTTPException(422, "Это отпускные. Пополнение меняется через запись отпуска в настройках")
        # A linked movement is one half of an operation; deleting it alone
        # would leave the income or payment without its piggy-bank movement.
        if movement["income_transaction_id"] is not None:
            raise HTTPException(422, "Это пополнение создано доходом: измените или удалите сам доход")
        if movement["bill_payment_id"] is not None:
            raise HTTPException(422, "Эта операция связана с обязательным платежом. Измените сам платёж")
        if movement["expense_transaction_id"] is not None:
            raise HTTPException(422, "Это трата из копилки: измените или удалите саму трату")
        if movement["purpose"] == "cap_excess":
            raise HTTPException(422, "Это деньги сверх максимума в день: они меняются вместе с бюджетом")
        if con.execute(
            "SELECT 1 FROM account_transfers WHERE user_id=? AND piggy_movement_id=? AND kind='credit_payment'",
            (uid, movement_id),
        ).fetchone():
            raise HTTPException(422, "Это погашение кредитки: удалите его в истории кредитки")
        protected = vacation_funds.protected_cents(con, uid)
        if movement["purpose"] == "vacation_buffer":
            if movement["movement_date"] != clock.today().isoformat():
                raise HTTPException(422, "Перевод отпускных можно отменить в день перевода")
            con.execute("DELETE FROM card_allocations WHERE user_id=? AND funded_on=?",
                        (uid, movement["movement_date"]))
        con.execute("DELETE FROM piggy_bank_movements WHERE id=? AND user_id=?", (movement_id, uid))
        try:
            check_piggy_history(con, uid, protected)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # A deposit for a goal takes its goal money with it; a deposit for no
        # goal may not leave the goals above the balance.
        piggy_goals.check_fits(con, uid)
    return {"ok": True, **piggy_bank_snapshot(uid)}


@app.post("/api/piggy-bank/vacations/{vacation_id}/transfer")
def transfer_vacation_reserve(
    vacation_id: int, payload: VacationTransferIn, user: TelegramUser = Depends(current_user),
) -> dict:
    """Release this payout's share into the buffer exactly once."""
    from . import accounts_engine

    uid = legacy.user_ready(user)
    today = clock.today()
    with legacy.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        already_transferred = con.execute(
            "SELECT 1 FROM piggy_bank_movements WHERE user_id=? AND vacation_id=? AND vacation_part=?",
            (uid, vacation_id, payload.part),
        ).fetchone()
        if not already_transferred:
            settings = con.execute("SELECT budget_mode,cashflow_enabled FROM settings WHERE user_id=?", (uid,)).fetchone()
            if settings["budget_mode"] != "payroll" or not settings["cashflow_enabled"]:
                raise HTTPException(422, "Перевод доступен в режиме «Зарплата и аванс» с включённым буфером")
            row = next((item for item in vacation_funds.rows(con, uid, today)
                        if item["vacation_id"] == vacation_id and item["part"] == payload.part), None)
            if row is None:
                raise HTTPException(404, "Резерв отпускных не найден")
            if not row["can_transfer"]:
                raise HTTPException(422, "Перевод доступен с даты выплаты, когда вся сумма есть в копилке")
            movement_id = con.execute(
                "INSERT INTO piggy_bank_movements(user_id,direction,amount,movement_date,note,source,purpose,"
                "vacation_id,vacation_part) VALUES(?,'withdraw',?,?,'Отпускные','external','vacation_buffer',?,?)",
                (uid, row["amount"], today.isoformat(), vacation_id, payload.part),
            ).lastrowid
            try:
                check_piggy_history(con, uid)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if accounts_engine.settings_for(con, uid)["enabled"]:
                places, _ = accounts_engine.placement(con, uid)
                accounts_engine._linked(con, uid, places.get("piggy"), places.get("buffer"),
                                        row["amount"], today.isoformat(), piggy=movement_id)
            # The transfer funds today's new period even if its salary was confirmed first.
            con.execute("DELETE FROM card_allocations WHERE user_id=? AND funded_on=?", (uid, today.isoformat()))
    return get_buffer(user)


from .backup import router as backup_router

app.include_router(backup_router)

from .excel_export import router as excel_router

app.include_router(excel_router)

from .analytics import router as analytics_router

app.include_router(analytics_router)

from .irregular_app import router as irregular_router

app.include_router(irregular_router)

from .accounts_app import router as accounts_router

app.include_router(accounts_router)

app.include_router(piggy_goals.router)
