"""Create the optional, offline Flux example before the first server start.

Run `python demo.py` in a fresh checkout. All values, including the SPY
series, are invented. Never replace an existing database or update quotes.
"""

import os
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


SYMBOLS = ("DEMO-A", "DEMO-B", "DEMO-C")
# New York date, three fictional closes and a synthetic benchmark.
SESSIONS = (
    ("2024-04-15", (100, 75, 120), 200),
    ("2024-04-16", (102, 74, 122), 201),
    ("2024-04-17", (101, 72, 118), 198),
    ("2024-04-18", (103, 73, 120), 199),
    ("2024-04-19", (105, 74, 124), 201),
    ("2024-04-22", (104, 75, 123), 203),
    ("2024-04-23", (108, 76, 125), 202),
    ("2024-04-24", (106, 74, 127), 204),
    ("2024-04-25", (107, 72, 126), 203),
    ("2024-04-26", (109, 73, 128), 205),
)
# Positive quantities buy, negative quantities sell at that day's sample price.
TRADES = {
    "2024-04-15": (200, 300, 100),
    "2024-04-23": (-40, 0, 0),
}


def _stamp(moment):
    """Flux stores transaction and snapshot times in UTC+8."""
    return moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _populate(db, initial_cash):
    from features.position_returns import benchmark_summary, position_history
    from features.trade_fees import calc_fees

    cash = db.execute("SELECT cash FROM account WHERE id = 1").fetchone()[0]
    if cash != initial_cash or db.execute("SELECT 1 FROM transactions LIMIT 1").fetchone():
        raise SystemExit("Expected a new, empty account.")

    # Replace only the starter symbols in this newly created demo.
    db.execute("DELETE FROM watchlist WHERE symbol IN ('SPY', 'QQQ')")
    shares = [0, 0, 0]
    eastern = ZoneInfo("America/New_York")
    for day, prices, benchmark in SESSIONS:
        close = datetime.fromisoformat(day + "T16:00").replace(tzinfo=eastern)
        for i, change in enumerate(TRADES.get(day, ())):
            if not change:
                continue
            side = "buy" if change > 0 else "sell"
            qty, price = abs(change), prices[i]
            fee = calc_fees(side, qty, price)["total_fee"]
            cash = round(cash - change * price - fee, 4)
            shares[i] += change
            db.execute(
                """INSERT INTO transactions
                   (type, symbol, qty, price, total, fee, note, created_at, source)
                   VALUES (?, ?, ?, ?, ?, ?, '合成示例', ?, 'manual')""",
                (side, SYMBOLS[i], qty, price, qty * price, fee,
                 _stamp(close - timedelta(minutes=5 - i))),
            )
        value = sum(q * p for q, p in zip(shares, prices))
        db.execute(
            """INSERT INTO equity_snapshots
               (date, total_assets, cash, holding_val, sp500_close, source, created_at)
               VALUES (?, ?, ?, ?, ?, 'manual', ?)""",
            (day, cash + value, cash, value, benchmark, _stamp(close)),
        )

    db.execute("UPDATE account SET cash = ? WHERE id = 1", (cash,))
    for i, symbol in enumerate(SYMBOLS):
        # Each instrument has exactly one purchase on the first day.
        db.execute("INSERT INTO holdings (symbol, qty, avg_cost) VALUES (?, ?, ?)",
                   (symbol, shares[i], SESSIONS[0][1][i]))
        db.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, ?)",
                   (symbol, _stamp(close)))
        db.execute(
            """INSERT INTO prices
               (symbol, price, prev_close, company_name, updated_at, quote_ts)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (symbol, prices[i], SESSIONS[-2][1][i], "合成示例 " + symbol[-1],
             _stamp(close), int(close.timestamp())),
        )

    rows, meta = position_history(db, initial_cash, live_holding=value)
    if (meta["skipped_count"] or benchmark_summary(rows)["observations"] != len(SESSIONS)
            or abs(rows[-1]["position_pnl"] - (cash + value - initial_cash)) > 0.005):
        raise RuntimeError("The sample ledger and performance history disagree.")


def main():
    if len(sys.argv) != 1:
        raise SystemExit("Usage: python demo.py")
    if any(os.environ.get(k) for k in ("WEB_USERNAME", "WEB_PASSWORD", "DB_PATH",
                                       "FLUX_DB_PATH", "DATABASE_URL")):
        raise SystemExit("Use an unconfigured checkout without login or database settings.")

    target = Path(__file__).resolve().with_name("flux_demo.db")
    if any(os.path.lexists(str(target) + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        raise SystemExit("A demo database or SQLite sidecar already exists. Nothing changed.")

    import app
    import database

    if (Path(app.__file__).resolve().parent != target.parent
            or Path(database.__file__).resolve().parent != target.parent
            or Path(database.DB_PATH).absolute() != target
            or Path(getattr(app, "DB_PATH", target)).absolute() != target):
        raise SystemExit("Refusing a non-default database path.")

    # Exclusive creation also prevents a concurrent invocation from overwriting it.
    target.touch(mode=0o600, exist_ok=False)
    app.initialize_storage()
    from database import get_db_conn

    with closing(get_db_conn()) as db, db:
        if Path(db.execute("PRAGMA database_list").fetchone()[2]).resolve() != target:
            raise SystemExit("Unexpected SQLite database.")
        db.execute("BEGIN IMMEDIATE")
        _populate(db, app.INITIAL_CASH)
    print("Created flux_demo.db with synthetic data. Run python app.py for the read-only demo.")


if __name__ == "__main__":
    main()
