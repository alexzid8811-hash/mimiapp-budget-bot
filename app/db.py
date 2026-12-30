from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from pathlib import Path
from . import clock

logger = logging.getLogger(__name__)


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL DEFAULT '',
    username TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    currency TEXT NOT NULL DEFAULT 'RUB',
    initial_reserve REAL NOT NULL DEFAULT 0,
    initial_vacation_reserve REAL NOT NULL DEFAULT 0,
    forecast_months INTEGER NOT NULL DEFAULT 4,
    payroll_enabled INTEGER NOT NULL DEFAULT 0,
    salary_gross REAL NOT NULL DEFAULT 0,
    bonus_gross REAL NOT NULL DEFAULT 0,
    tax_rate REAL NOT NULL DEFAULT 13,
    salary_day INTEGER NOT NULL DEFAULT 7,
    advance_day INTEGER NOT NULL DEFAULT 22,
    cashflow_enabled INTEGER NOT NULL DEFAULT 0,
    cashflow_start_date TEXT,
    cashflow_start_capital REAL NOT NULL DEFAULT 0,
    morning_report_time TEXT NOT NULL DEFAULT '09:00',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS income_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    day_of_month INTEGER NOT NULL CHECK(day_of_month BETWEEN 1 AND 31),
    kind TEXT NOT NULL DEFAULT 'other',
    is_payday INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bill_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    day_of_month INTEGER NOT NULL CHECK(day_of_month BETWEEN 1 AND 31),
    category_id INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '💳',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, title)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK(type IN ('expense','income')),
    amount REAL NOT NULL CHECK(amount >= 0),
    tx_date TEXT NOT NULL,
    category_id INTEGER,
    note TEXT NOT NULL DEFAULT '',
    bill_rule_id INTEGER,
    bill_due_date TEXT,
    bill_planned_amount REAL,
    income_destination TEXT NOT NULL DEFAULT 'daily',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE SET NULL,
    FOREIGN KEY(bill_rule_id) REFERENCES bill_rules(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_bill_payment
ON transactions(user_id, bill_rule_id, bill_due_date)
WHERE bill_rule_id IS NOT NULL AND bill_due_date IS NOT NULL;

CREATE TABLE IF NOT EXISTS vacations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    amount REAL NOT NULL CHECK(amount >= 0),
    payment_date TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    reserve_in_piggy INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(end_date >= start_date)
);

CREATE INDEX IF NOT EXISTS ix_vacations_user_dates
ON vacations(user_id, start_date, end_date, payment_date);

CREATE TABLE IF NOT EXISTS reserve_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    period_start TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_auto_reserve_period
ON reserve_movements(user_id, period_start, source)
WHERE source = 'auto';

CREATE TABLE IF NOT EXISTS piggy_bank_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    direction TEXT NOT NULL CHECK(direction IN ('deposit','withdraw')),
    amount REAL NOT NULL CHECK(amount > 0),
    movement_date TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'external' CHECK(source IN ('external','daily_budget')),
    bill_payment_id INTEGER REFERENCES transactions(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_piggy_bank_user_date
ON piggy_bank_movements(user_id, movement_date DESC, id DESC);

-- Цели копилки («Отпуск» на 50 000): labels over the piggy bank.  A goal's
-- saved amount is the sum of its moves; the money stays in the piggy bank.
CREATE TABLE IF NOT EXISTS piggy_goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    target REAL NOT NULL CHECK(target > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- + set aside for the goal, − taken from it.  piggy_movement_id: the deposit
-- or withdrawal that named the goal (the move goes with it); NULL: money
-- already in the piggy bank set aside («Отложить») or given back («Убрать»).
CREATE TABLE IF NOT EXISTS piggy_goal_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    goal_id INTEGER NOT NULL REFERENCES piggy_goals(id) ON DELETE CASCADE,
    amount REAL NOT NULL CHECK(amount <> 0),
    move_date TEXT NOT NULL,
    piggy_movement_id INTEGER REFERENCES piggy_bank_movements(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_piggy_goal_moves_goal
ON piggy_goal_moves(user_id, goal_id);

CREATE TABLE IF NOT EXISTS payday_delays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    payday TEXT NOT NULL,
    daily REAL NOT NULL CHECK(daily >= 0),
    extensions TEXT NOT NULL DEFAULT '{}',
    received_on TEXT,
    funding_on TEXT,
    repayment_movement_id INTEGER REFERENCES piggy_bank_movements(id) ON DELETE SET NULL,
    UNIQUE(user_id,payday)
);

CREATE TABLE IF NOT EXISTS cashflow_income_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    period_start TEXT NOT NULL,
    amount REAL NOT NULL CHECK(amount >= 0),
    confirmed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, period_start)
);

CREATE INDEX IF NOT EXISTS ix_cashflow_income_overrides_user_date
ON cashflow_income_overrides(user_id, period_start);

CREATE TABLE IF NOT EXISTS plan_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    effective_date TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    UNIQUE(user_id, effective_date)
);

-- Future changes are stored separately from the active payroll settings so a
-- planned raise never rewrites the current budget or its buffer.
CREATE TABLE IF NOT EXISTS payroll_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    effective_month TEXT NOT NULL,
    salary_gross REAL NOT NULL CHECK(salary_gross >= 0),
    bonus_gross REAL NOT NULL CHECK(bonus_gross >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, effective_month)
);

-- Money moved from the buffer to the card for one card period.  A period is
-- stored once its funding day has passed (the current one included), so later
-- edits never rewrite money already on the card.  A backdated edit, a new
-- start or an actual payout amount clears the rows it affects.
CREATE TABLE IF NOT EXISTS card_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    period_start TEXT NOT NULL,
    funded_on TEXT NOT NULL,
    amount REAL NOT NULL,
    cap_kept REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, period_start)
);

-- «Максимум в день»: the cap by the day it takes effect (amount NULL: no
-- cap).  ``topup`` is the buffer -> card money given to the current period
-- when the cap was raised on that day.  ``excess_to``: where the money above
-- the cap goes, 'buffer' or 'piggy'.
CREATE TABLE IF NOT EXISTS daily_caps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    effective_from TEXT NOT NULL,
    amount REAL,
    topup REAL NOT NULL DEFAULT 0,
    excess_to TEXT NOT NULL DEFAULT 'buffer' CHECK(excess_to IN ('buffer','piggy')),
    -- Switched to the piggy bank that day: the current period's excess
    -- already kept in the buffer, moved buffer -> piggy bank.
    moved REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, effective_from)
);

CREATE TABLE IF NOT EXISTS morning_reports (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    report_date TEXT NOT NULL,
    daily_amount REAL,
    daily_limit REAL,
    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(user_id, report_date)
);
"""


# Every user lives in a file of their own: <DATABASE_PATH dir>/users/<id>.sqlite3.
# The data of two users never share a file, so a missing WHERE user_id=? can
# not leak anything.  The connection is bound to the user of the current
# request (or bot job); without one, connect() fails instead of guessing.
_current_user: ContextVar[int | None] = ContextVar("budget_user_id", default=None)


def db_path() -> Path:
    """The legacy single-file database; its parent directory is the data directory."""
    path = Path(os.getenv("DATABASE_PATH", "./data/budget.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def users_dir() -> Path:
    path = db_path().parent / "users"
    path.mkdir(parents=True, exist_ok=True)
    return path


def backups_dir() -> Path:
    """Copies of user files taken before a data repair (see docs/ROLLBACK.md)."""
    return db_path().parent / "backups"


def user_db_path(user_id: int) -> Path:
    return users_dir() / f"{int(user_id)}.sqlite3"


def set_current_user(user_id: int | None) -> Token:
    return _current_user.set(None if user_id is None else int(user_id))


def reset_current_user(token: Token) -> None:
    _current_user.reset(token)


@contextmanager
def user_scope(user_id: int):
    token = set_current_user(user_id)
    try:
        yield
    finally:
        reset_current_user(token)


def all_user_ids() -> list[int]:
    return sorted(int(p.stem) for p in users_dir().glob("*.sqlite3") if p.stem.isdigit())


def _open(path: Path) -> sqlite3.Connection:
    # The bot process and the web process open the same user file. WAL lets
    # readers and a writer work concurrently, and the busy timeout makes a
    # brief write-write collision retry instead of raising "database is
    # locked" straight away.
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA busy_timeout = 10000")
    return con


def _provision(user_id: int) -> None:
    """Create an empty, fully migrated database for a new user (race-safe)."""
    path = user_db_path(user_id)
    # A name of its own for every call: the first requests of a new user
    # arrive in parallel threads of one process, and a shared temporary file
    # would be deleted under another thread's open connection.
    tmp = path.with_name(f".{int(user_id)}.{uuid.uuid4().hex}.new")
    con = sqlite3.connect(tmp)
    try:
        con.row_factory = sqlite3.Row
        _prepare(con)
        con.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (int(user_id),))
        con.commit()
    finally:
        con.close()
    try:
        os.link(tmp, path)  # fails if another process was faster: never clobbers
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


_transaction: ContextVar[tuple[int, sqlite3.Connection] | None] = ContextVar("user_transaction", default=None)


@contextmanager
def user_transaction(uid: int, *, preview: bool = False):
    """Share one user connection across nested engine calls, committing only at the outer boundary.
    A preview runs the same writes against an isolated, disposable snapshot.
    """
    if _transaction.get() is not None:
        raise RuntimeError("Nested user transaction")
    if not user_db_path(uid).exists():
        _provision(uid)
    with closing(sqlite3.connect(":memory:") if preview else _open(user_db_path(uid))) as con:
        if preview:
            with closing(_open(user_db_path(uid))) as source:
                source.backup(con)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
        with user_scope(uid), con:
            con.execute("BEGIN IMMEDIATE")
            token = _transaction.set((uid, con))
            try:
                yield con
            finally:
                _transaction.reset(token)


def connect(user_id: int | None = None) -> AbstractContextManager[sqlite3.Connection]:
    uid = _current_user.get() if user_id is None else int(user_id)
    if uid is None:
        raise RuntimeError("Не выбран пользователь: подключение к базе без user_id запрещено")
    active = _transaction.get()
    if active is not None:
        if active[0] != uid:
            raise RuntimeError("User mismatch in transaction")
        return nullcontext(active[1])
    if not user_db_path(uid).exists():
        _provision(uid)
    return _open(user_db_path(uid))


def _ensure_settings_columns(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(settings)").fetchall()}
    additions = {
        "initial_vacation_reserve": "REAL NOT NULL DEFAULT 0",
        "payroll_enabled": "INTEGER NOT NULL DEFAULT 0",
        "salary_gross": "REAL NOT NULL DEFAULT 0",
        "bonus_gross": "REAL NOT NULL DEFAULT 0",
        "tax_rate": "REAL NOT NULL DEFAULT 13",
        "salary_day": "INTEGER NOT NULL DEFAULT 7",
        "advance_day": "INTEGER NOT NULL DEFAULT 22",
        "cashflow_enabled": "INTEGER NOT NULL DEFAULT 0",
        "cashflow_start_date": "TEXT",
        # Kept separate from the legacy automatic reserve.  Older versions
        # used initial_reserve for both meanings, which made the displayed
        # account balance and the buffer contradict each other.
        "cashflow_start_capital": "REAL",
        "morning_report_time": "TEXT NOT NULL DEFAULT '09:00'",
        # Paydays from this date on count only once the user confirmed the
        # money arrived (NULL: every payday counts on its date).
        "payday_confirm_from": "TEXT",
        # 1 when today's morning report was sent before the payday was
        # confirmed and has to be sent again with the new numbers.
        "morning_report_resend": "INTEGER NOT NULL DEFAULT 0",
        # «Минимум буфера»: the card periods never get this money.
        "buffer_floor": "REAL NOT NULL DEFAULT 0",
    }
    for name, ddl in additions.items():
        if name not in columns:
            con.execute(f"ALTER TABLE settings ADD COLUMN {name} {ddl}")
    con.execute(
        "UPDATE settings SET payday_confirm_from=? WHERE payday_confirm_from IS NULL",
        (clock.today().isoformat(),),
    )
    # One-time migration for existing databases.  The old vacation reserve
    # was money already present at the cash-flow start, so fold it into the
    # new start-capital field exactly once.  NULL marks an unmigrated row.
    con.execute(
        "UPDATE settings SET cashflow_start_capital="
        "COALESCE(initial_reserve,0)+COALESCE(initial_vacation_reserve,0),"
        "initial_vacation_reserve=0 WHERE cashflow_start_capital IS NULL"
    )


def _ensure_payment_columns(con: sqlite3.Connection) -> None:
    transaction_columns = {row[1] for row in con.execute("PRAGMA table_info(transactions)").fetchall()}
    if "bill_planned_amount" not in transaction_columns:
        con.execute("ALTER TABLE transactions ADD COLUMN bill_planned_amount REAL")
    if "income_destination" not in transaction_columns:
        con.execute("ALTER TABLE transactions ADD COLUMN income_destination TEXT NOT NULL DEFAULT 'daily'")

    piggy_columns = {row[1] for row in con.execute("PRAGMA table_info(piggy_bank_movements)").fetchall()}
    if "bill_payment_id" not in piggy_columns:
        con.execute(
            "ALTER TABLE piggy_bank_movements ADD COLUMN bill_payment_id INTEGER "
            "REFERENCES transactions(id) ON DELETE CASCADE"
        )
    if "source" not in piggy_columns:
        con.execute(
            "ALTER TABLE piggy_bank_movements ADD COLUMN source TEXT NOT NULL DEFAULT 'external'"
        )
    if "purpose" not in piggy_columns:
        # For piggy -> card transfers: 'today' and 'cover_overspend' add to
        # today's sum only; any other value is spread over the remaining days.
        con.execute("ALTER TABLE piggy_bank_movements ADD COLUMN purpose TEXT")
    if "income_transaction_id" not in piggy_columns:
        con.execute(
            "ALTER TABLE piggy_bank_movements ADD COLUMN income_transaction_id INTEGER "
            "REFERENCES transactions(id) ON DELETE CASCADE"
        )
    override_columns = {row[1] for row in con.execute("PRAGMA table_info(cashflow_income_overrides)").fetchall()}
    if "confirmed" not in override_columns:
        # 1 once the user confirmed the payout actually arrived.
        con.execute("ALTER TABLE cashflow_income_overrides ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0")
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_piggy_income_transaction "
        "ON piggy_bank_movements(user_id, income_transaction_id) "
        "WHERE income_transaction_id IS NOT NULL"
    )
    # A remainder explicitly redirected from a paid bill belongs to the
    # spending budget.  Plain historical deposits remain external savings.
    con.execute(
        "UPDATE piggy_bank_movements SET source='daily_budget' "
        "WHERE bill_payment_id IS NOT NULL AND source='external'"
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_piggy_bill_payment "
        "ON piggy_bank_movements(user_id, bill_payment_id) WHERE bill_payment_id IS NOT NULL"
    )


def _ensure_morning_report_columns(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(morning_reports)")}
    if "daily_limit" not in columns:
        con.execute("ALTER TABLE morning_reports ADD COLUMN daily_limit REAL")


def _ensure_irregular_schema(con: sqlite3.Connection) -> None:
    """Mode for irregular income: settings, income fields and the emergency
    reserve.  The reserve share of every income is not stored: it is derived
    by replaying the operations (see app/irregular.py)."""
    settings_columns = {row[1] for row in con.execute("PRAGMA table_info(settings)")}
    additions = {
        "budget_mode": "TEXT NOT NULL DEFAULT 'payroll'",
        "irregular_reserve_percent": "REAL NOT NULL DEFAULT 10",
        "irregular_reserve_target": "REAL",
        "irregular_stretch_days": "INTEGER NOT NULL DEFAULT 14",
        "irregular_bills_lookahead_days": "INTEGER NOT NULL DEFAULT 30",
        # month: money of a month goes to that month's bills; days: lookahead.
        "irregular_bills_scope": "TEXT NOT NULL DEFAULT 'month'",
        "irregular_start_date": "TEXT",
        "irregular_start_total": "REAL NOT NULL DEFAULT 0",
        "irregular_start_reserve": "REAL NOT NULL DEFAULT 0",
    }
    for name, ddl in additions.items():
        if name not in settings_columns:
            con.execute(f"ALTER TABLE settings ADD COLUMN {name} {ddl}")

    transaction_columns = {row[1] for row in con.execute("PRAGMA table_info(transactions)")}
    if "reserve_percent" not in transaction_columns:
        # Percent applied to an income; changing the setting never touches it.
        con.execute("ALTER TABLE transactions ADD COLUMN reserve_percent REAL")
    if "income_source" not in transaction_columns:
        con.execute("ALTER TABLE transactions ADD COLUMN income_source TEXT NOT NULL DEFAULT ''")

    con.execute(
        "CREATE TABLE IF NOT EXISTS emergency_reserve_movements ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "direction TEXT NOT NULL CHECK(direction IN ('deposit','withdraw')), "
        "amount REAL NOT NULL CHECK(amount > 0), "
        "movement_date TEXT NOT NULL, "
        "reason TEXT NOT NULL DEFAULT '', "
        "kind TEXT NOT NULL CHECK(kind IN ('deposit','from_free','pay_expense','to_free','cover_overspend')), "
        "expense_transaction_id INTEGER REFERENCES transactions(id) ON DELETE CASCADE, "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_emergency_reserve_user_date "
        "ON emergency_reserve_movements(user_id, movement_date, id)"
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_emergency_reserve_expense "
        "ON emergency_reserve_movements(user_id, expense_transaction_id) "
        "WHERE expense_transaction_id IS NOT NULL"
    )


def _ensure_accounts_schema(con: sqlite3.Connection) -> None:
    """Cards and accounts: where the money physically lies.  Balances are never
    stored: they are derived from the opening balance and the operations (see
    app/accounts.py).  Operations without an account (everything recorded
    before the feature, or while it was off) do not touch any balance."""
    settings_columns = {row[1] for row in con.execute("PRAGMA table_info(settings)")}
    additions = {
        "accounts_enabled": "INTEGER NOT NULL DEFAULT 0",
        "main_account_id": "INTEGER",
        # When the feature was last switched off: operations recorded since
        # then have no account and are counted once it is switched on again.
        "accounts_disabled_at": "TEXT",
    }
    for name, ddl in additions.items():
        if name not in settings_columns:
            con.execute(f"ALTER TABLE settings ADD COLUMN {name} {ddl}")

    con.execute(
        "CREATE TABLE IF NOT EXISTS accounts ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "title TEXT NOT NULL, "
        "emoji TEXT NOT NULL DEFAULT '💳', "
        "kind TEXT NOT NULL CHECK(kind IN ('debit','savings','credit','cash')), "
        # For a credit card: the debt at the opening date (>= 0).
        "opening_balance REAL NOT NULL DEFAULT 0, "
        "opening_date TEXT NOT NULL, "
        "credit_limit REAL, "
        "payment_day INTEGER CHECK(payment_day BETWEEN 1 AND 31), "
        "sort_order INTEGER NOT NULL DEFAULT 0, "
        "archived INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    # A missing row means the envelope lies on the main account.
    con.execute(
        "CREATE TABLE IF NOT EXISTS envelope_accounts ("
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "envelope TEXT NOT NULL CHECK(envelope IN ('spending','buffer','piggy','reserve')), "
        "account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, "
        "assigned_on TEXT NOT NULL, "
        "assigned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY(user_id, envelope))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS account_transfers ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "from_account_id INTEGER NOT NULL REFERENCES accounts(id), "
        # NULL: the money left the user's accounts (e.g. spent from the piggy bank outside).
        "to_account_id INTEGER REFERENCES accounts(id), "
        "amount REAL NOT NULL CHECK(amount > 0), "
        "date TEXT NOT NULL, "
        "note TEXT NOT NULL DEFAULT '', "
        "kind TEXT NOT NULL DEFAULT 'manual' "
        "CHECK(kind IN ('manual','hint','linked','reassign','credit_payment')), "
        # Credit card repayment: the envelope that pays for it.
        "funding_envelope TEXT, "
        "interest_amount REAL NOT NULL DEFAULT 0, "
        "piggy_movement_id INTEGER REFERENCES piggy_bank_movements(id) ON DELETE CASCADE, "
        "reserve_movement_id INTEGER REFERENCES emergency_reserve_movements(id) ON DELETE CASCADE, "
        "transaction_id INTEGER REFERENCES transactions(id) ON DELETE CASCADE, "
        # The bank interest of a repayment, recorded as an expense for analytics.
        "interest_transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL, "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_account_transfers_user_date "
        "ON account_transfers(user_id, date, id)"
    )
    # ``amount`` is the signed change of the money on the account; for a
    # credit card a negative amount is a growing debt.
    con.execute(
        "CREATE TABLE IF NOT EXISTS account_adjustments ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "account_id INTEGER NOT NULL REFERENCES accounts(id), "
        "amount REAL NOT NULL, "
        "date TEXT NOT NULL, "
        "reason TEXT NOT NULL DEFAULT 'correction' CHECK(reason IN ('correction','interest','cashback')), "
        "note TEXT NOT NULL DEFAULT '', "
        "transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL, "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS account_incomes ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "account_id INTEGER NOT NULL REFERENCES accounts(id), "
        "amount REAL NOT NULL CHECK(amount > 0), "
        "date TEXT NOT NULL, "
        "source TEXT NOT NULL CHECK(source IN ('payroll','piggy_external','reserve_external')), "
        "payroll_period_start TEXT, "
        "piggy_movement_id INTEGER REFERENCES piggy_bank_movements(id) ON DELETE CASCADE, "
        "reserve_movement_id INTEGER REFERENCES emergency_reserve_movements(id) ON DELETE CASCADE, "
        "note TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_account_income_payroll "
        "ON account_incomes(user_id, payroll_period_start) WHERE payroll_period_start IS NOT NULL"
    )

    bill_columns = {row[1] for row in con.execute("PRAGMA table_info(bill_rules)")}
    if "once_date" not in bill_columns:
        # A one-off obligatory payment (the planned repayment of a credit card).
        con.execute("ALTER TABLE bill_rules ADD COLUMN once_date TEXT")
    if "credit_account_id" not in bill_columns:
        # Paying this bill repays the credit card instead of being an expense.
        con.execute("ALTER TABLE bill_rules ADD COLUMN credit_account_id INTEGER REFERENCES accounts(id)")
    if "month_of_year" not in bill_columns:
        # A yearly obligatory payment: due on day_of_month of this month only.
        con.execute("ALTER TABLE bill_rules ADD COLUMN month_of_year INTEGER CHECK(month_of_year BETWEEN 1 AND 12)")
    if "interval_months" not in bill_columns:
        con.execute("ALTER TABLE bill_rules ADD COLUMN interval_months INTEGER CHECK(interval_months BETWEEN 2 AND 36)")
    if "first_due_date" not in bill_columns:
        con.execute("ALTER TABLE bill_rules ADD COLUMN first_due_date TEXT")
    envelope_columns = {row[1] for row in con.execute("PRAGMA table_info(envelope_accounts)")}
    if "assigned_at" not in envelope_columns:
        con.execute("ALTER TABLE envelope_accounts ADD COLUMN assigned_at TEXT")
    transaction_columns = {row[1] for row in con.execute("PRAGMA table_info(transactions)")}
    if "bill_carry" not in transaction_columns:
        con.execute("ALTER TABLE transactions ADD COLUMN bill_carry INTEGER NOT NULL DEFAULT 0 CHECK(bill_carry IN (0,1))")
    if "account_id" not in transaction_columns:
        con.execute("ALTER TABLE transactions ADD COLUMN account_id INTEGER REFERENCES accounts(id)")
    if "funding_envelope" not in transaction_columns:
        # What an expense is paid from: spending | piggy | reserve | none.
        # NULL: the daily budget, as before the feature.
        con.execute("ALTER TABLE transactions ADD COLUMN funding_envelope TEXT")
    piggy_columns = {row[1] for row in con.execute("PRAGMA table_info(piggy_bank_movements)")}
    if "expense_transaction_id" not in piggy_columns:
        # An expense paid from the piggy bank (like emergency_reserve_movements).
        con.execute(
            "ALTER TABLE piggy_bank_movements ADD COLUMN expense_transaction_id INTEGER "
            "REFERENCES transactions(id) ON DELETE CASCADE"
        )


def _prepare(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    _ensure_settings_columns(con)
    _ensure_morning_report_columns(con)
    _ensure_payment_columns(con)
    _ensure_irregular_schema(con)
    _ensure_accounts_schema(con)
    for table, column, definition in (
        ("vacations", "reserve_in_piggy", "INTEGER NOT NULL DEFAULT 0"),
        ("piggy_bank_movements", "vacation_id", "INTEGER REFERENCES vacations(id)"),
        ("piggy_bank_movements", "vacation_part", "TEXT"),
        ("cashflow_income_overrides", "expected_amount", "REAL"),
        ("cashflow_income_overrides", "delay_card", "REAL"),
        ("cashflow_income_overrides", "delay_kept", "REAL"),
        ("cashflow_income_overrides", "excess_movement_id",
         "INTEGER REFERENCES piggy_bank_movements(id) ON DELETE SET NULL"),
        ("payday_delays", "funding_on", "TEXT"),
        ("payday_delays", "repayment_movement_id", "INTEGER REFERENCES piggy_bank_movements(id) ON DELETE SET NULL"),
    ):
        if column not in {row[1] for row in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_vacation_piggy_part "
        "ON piggy_bank_movements(user_id,vacation_id,vacation_part) WHERE vacation_id IS NOT NULL"
    )
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_payday_excess ON cashflow_income_overrides"
                "(user_id,excess_movement_id) WHERE excess_movement_id IS NOT NULL")
    allocation_columns = {row[1] for row in con.execute("PRAGMA table_info(card_allocations)")}
    if "cap_kept" not in allocation_columns:
        con.execute("ALTER TABLE card_allocations ADD COLUMN cap_kept REAL NOT NULL DEFAULT 0")
    cap_columns = {row[1] for row in con.execute("PRAGMA table_info(daily_caps)")}
    if "excess_to" not in cap_columns:
        con.execute("ALTER TABLE daily_caps ADD COLUMN excess_to TEXT NOT NULL DEFAULT 'buffer'")
    if "moved" not in cap_columns:
        con.execute("ALTER TABLE daily_caps ADD COLUMN moved REAL NOT NULL DEFAULT 0")
    category_columns = {row[1] for row in con.execute("PRAGMA table_info(categories)")}
    if "sort_order" not in category_columns:
        con.execute("ALTER TABLE categories ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    # Positions are one-based, so zero safely identifies rows created
    # before ordering was introduced.
    con.execute("UPDATE categories SET sort_order=id WHERE sort_order=0")
    for table in ('income_rules', 'bill_rules'):
        columns = {row[1] for row in con.execute(f'PRAGMA table_info({table})')}
        if 'archived' not in columns:
            con.execute(f'ALTER TABLE {table} ADD COLUMN archived INTEGER NOT NULL DEFAULT 0')
    _repair(con)


def _duplicated_cap_excess(con: sqlite3.Connection) -> bool:
    return con.execute(
        "SELECT 1 FROM piggy_bank_movements WHERE purpose='cap_excess' "
        "GROUP BY user_id,movement_date HAVING COUNT(*)>1 LIMIT 1"
    ).fetchone() is not None


def _dangling_plan_categories(con: sqlite3.Connection) -> list[tuple[int, str]]:
    """Plan versions whose bills point at a deleted category, each with its
    fixed snapshot: such a bill takes the category of its current rule, or
    none.  Deleting a category used to change only bill_rules."""
    valid = {int(row[0]) for row in con.execute("SELECT id FROM categories")}
    live = {int(row[0]): row[1] for row in con.execute("SELECT id,category_id FROM bill_rules")}
    fixed = []
    for row in con.execute("SELECT id,snapshot FROM plan_history").fetchall():
        try:
            snapshot = json.loads(row[1])
            bills = snapshot.get("bill_rules", [])
        except (ValueError, AttributeError):
            continue  # not this repair's business; the start must not fail on it
        changed = False
        for bill in bills:
            category = bill.get("category_id")
            if category is not None and category not in valid:
                current = live.get(bill.get("id"))
                bill["category_id"] = current if current in valid else None
                changed = True
        if changed:
            fixed.append((int(row[0]), json.dumps(snapshot)))
    return fixed


def _needs_repair(con: sqlite3.Connection) -> bool:
    """Whether :func:`_repair` would change any data, checked before the copy.
    A database older than a table or column has nothing of that to repair."""
    for check in (_duplicated_cap_excess, _dangling_plan_categories):
        try:
            if check(con):
                return True
        except sqlite3.OperationalError:
            pass
    return False


def _repair(con: sqlite3.Connection) -> None:
    """Data repairs; each one changes nothing on healthy data."""
    # «Сверх максимума в день»: parallel calculations could deposit one day's
    # excess twice.  One row per day stays (the next calculation sets its
    # amount), and the index keeps it so.
    con.execute(
        "DELETE FROM piggy_bank_movements WHERE purpose='cap_excess' AND id NOT IN ("
        "SELECT MIN(id) FROM piggy_bank_movements WHERE purpose='cap_excess' GROUP BY user_id,movement_date)"
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_piggy_cap_excess "
        "ON piggy_bank_movements(user_id, movement_date) WHERE purpose='cap_excess'"
    )
    con.executemany(
        "UPDATE plan_history SET snapshot=? WHERE id=?",
        [(snapshot, row_id) for row_id, snapshot in _dangling_plan_categories(con)],
    )


def _backup_before_repair(con: sqlite3.Connection, user_id: int, folder: Path) -> None:
    """A consistent copy of the user's file as it is, for a rollback."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{int(user_id)}.sqlite3"
    with closing(sqlite3.connect(target)) as copy:
        con.backup(copy)
    logger.warning("Данные пользователя %s будут исправлены; копия до исправления: %s", user_id, target)


def _split_legacy_database() -> None:
    """One-time move from the old shared file to one file per user.

    The shared file is copied per user, every other user's rows are deleted
    and the file is VACUUMed, so no trace of other users stays in free pages.
    The old file is renamed (not deleted) once every user has been moved.
    """
    legacy = db_path()
    if not legacy.exists():
        return
    try:
        src = sqlite3.connect(legacy, timeout=10)
        has_users = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if not has_users:
            src.close()
            return
        src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        ids = [int(row[0]) for row in src.execute("SELECT id FROM users")]
        for uid in ids:
            dest = user_db_path(uid)
            if dest.exists():
                continue
            tmp = dest.with_name(f".{uid}.{os.getpid()}.migrating")
            tmp.unlink(missing_ok=True)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                dst.execute("PRAGMA foreign_keys = OFF")
                tables = [r[0] for r in dst.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                for table in tables:
                    columns = {r[1] for r in dst.execute(f"PRAGMA table_info({table})")}
                    if "user_id" in columns:
                        dst.execute(f"DELETE FROM {table} WHERE user_id != ?", (uid,))
                dst.execute("DELETE FROM users WHERE id != ?", (uid,))
                dst.commit()
                dst.execute("VACUUM")
            finally:
                dst.close()
            try:
                os.link(tmp, dest)
            except FileExistsError:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        src.close()
        target = legacy.with_name(legacy.name + ".migrated")
        for suffix in ("", "-wal", "-shm"):
            old = legacy.with_name(legacy.name + suffix)
            if old.exists():
                os.replace(old, target.with_name(target.name + suffix))
    except FileNotFoundError:
        pass  # another process finished the move first


def init_db() -> None:
    _split_legacy_database()
    folder = None
    for uid in all_user_ids():
        with closing(_open(user_db_path(uid))) as con:
            if _needs_repair(con):
                folder = folder or backups_dir() / f"{datetime.now(timezone.utc):%Y-%m-%dT%H-%M-%SZ}-before-repair"
                _backup_before_repair(con, uid, folder)
            _prepare(con)
            con.commit()


def ensure_user(user_id: int, first_name: str = "", username: str | None = None) -> None:
    with connect(user_id) as con:
        con.execute(
            "INSERT INTO users(id, first_name, username) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET first_name=excluded.first_name, username=excluded.username",
            (user_id, first_name, username),
        )
        con.execute(
            "INSERT OR IGNORE INTO settings(user_id,payday_confirm_from) VALUES(?,?)",
            (user_id, clock.today().isoformat()),
        )

        count = con.execute("SELECT COUNT(*) FROM categories WHERE user_id=?", (user_id,)).fetchone()[0]
        if count == 0:
            for position, (title, emoji) in enumerate([
                ("Продукты", "🛒"), ("Транспорт", "🚕"), ("Кафе", "☕"),
                ("Дом", "🏠"), ("Здоровье", "💊"), ("Развлечения", "🎬"),
                ("Покупки", "🛍️"), ("Другое", "💳"),
            ], start=1):
                con.execute(
                    "INSERT INTO categories(user_id,title,emoji,sort_order) VALUES(?,?,?,?)",
                    (user_id, title, emoji, position),
                )

        income_count = con.execute("SELECT COUNT(*) FROM income_rules WHERE user_id=?", (user_id,)).fetchone()[0]
        if income_count == 0:
            con.execute(
                "INSERT INTO income_rules(user_id,title,amount,day_of_month,kind,is_payday) VALUES(?,?,?,?,?,1)",
                (user_id, "Зарплата", 0, 7, "salary"),
            )
            con.execute(
                "INSERT INTO income_rules(user_id,title,amount,day_of_month,kind,is_payday) VALUES(?,?,?,?,?,1)",
                (user_id, "Аванс", 0, 22, "advance"),
            )
