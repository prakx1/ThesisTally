"""Read the frozen A126 book's last committed close for the terminal."""

from __future__ import annotations

import json
import math
import sqlite3
from calendar import monthrange
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from . import a126_signals, frozen_forward
from .steady_momentum import Account
from .trading_calendar import schedule


def _empty(status, message):
    return {
        "status": status,
        "message": message,
        "day": None,
        "cash": None,
        "equity": None,
        "invested": None,
        "pnl": None,
        "positions": None,
        "holdings": None,
        "pending_orders": None,
        "latest_plan": None,
        "fills": None,
        "next_rank_date": None,
    }


def _next_rank_date(root, after):
    """Find the first scheduled month-end strictly after this committed close."""
    first = after + timedelta(days=1)
    bundled = Path(__file__).with_name("calendars")
    while True:
        filename = f"{first.year}.json"
        try:
            # The service can publish a calendar while this terminal stays open.
            calendar = json.loads((root / "calendars" / filename).read_bytes())
        except FileNotFoundError:
            if not (bundled / filename).is_file():
                return None
            calendar = schedule(bundled, first.year)
        if calendar["issued"] > after.isoformat():
            return None
        last = first.replace(day=monthrange(first.year, first.month)[1])
        for number in range(last.day, first.day - 1, -1):
            day = first.replace(day=number)
            if str(day) in calendar["special_sessions"] or (
                day.weekday() < 5 and str(day) not in calendar["holidays"]
            ):
                return day.isoformat()
        first = last + timedelta(days=1)


def _state(raw):
    # Account.restore supplies defaults for fresh accounts. A ledger read requires
    # recorded accounting fields, including fractional and restricted entitlements.
    fields = json.loads(raw)
    for key, kind in (
        ("cash", (int, float)),
        ("positions", dict),
        ("orders", dict),
        ("receivables", list),
        ("bonuses", list),
    ):
        if not isinstance(fields[key], kind):
            raise TypeError("Incomplete account state")
    return Account.restore(raw)


def _holdings(db, run, account, as_of):
    rows = []
    locked = {b["isin"] for b in account.bonuses if b["whole"] and not b["delivered"]}
    for isin in sorted(account.positions.keys() | locked):
        pos = account.positions.get(isin)
        fills = []
        if pos:
            # Only executions since the last close without this ISIN can belong to
            # these shares. A delivery can start a position without a buy fill.
            fills = [
                dict(fill)
                for fill in db.execute(
                    """SELECT day, signal, side, qty, price, fee, reason FROM fills
                       WHERE run=:run AND isin=:isin AND day<=:as_of
                         AND day > coalesce((
                             SELECT day FROM sessions WHERE run=:run AND day<=:as_of
                               AND NOT EXISTS (
                                   SELECT 1 FROM json_each(state, '$.positions') WHERE key=:isin
                               )
                             ORDER BY day DESC LIMIT 1
                         ), '')
                       ORDER BY day DESC, id DESC""",
                    {"run": run, "isin": isin, "as_of": as_of},
                )
            ]
        buy = next((f for f in fills if f["side"] == "buy"), None)
        rows.append(
            {
                "isin": isin,
                "symbol": pos.symbol if pos else None,
                "qty": pos.qty if pos else 0,
                "locked_qty": account.locked(isin),
                "close": pos.mark if pos else None,
                "cost_basis": pos.basis if pos else None,
                "avg_cost": pos.basis / pos.qty if pos and pos.qty else None,
                "buy_price": buy["price"] if buy else None,
                "buy_day": buy["day"] if buy else None,
                "fills": fills,
                "frozen": not pos or bool(pos.scheme),
            }
        )
    return rows


def _read_close(journal, cfg):
    run = frozen_forward.RUN
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        book = db.execute(
            "SELECT definition, seed, initial_state FROM books WHERE run=?", (run,)
        ).fetchone()
        if (
            book is None
            or json.loads(book["definition"]) != cfg
            or book["seed"] != cfg["anchor_session"]
        ):
            raise ValueError("Frozen book identity differs")
        initial = _state(book["initial_state"])
        previous = book["seed"]
        for day, prior in db.execute(
            "SELECT day, prior FROM sessions WHERE run=? ORDER BY day", (run,)
        ):
            if prior != previous or day <= previous:
                raise ValueError("Gap in frozen account sessions")
            previous = day
        mark = db.execute(
            "SELECT day, cash, equity, invested, state FROM sessions "
            "WHERE run=? ORDER BY day DESC LIMIT 1",
            (run,),
        ).fetchone()
        as_of = mark["day"] if mark else book["seed"]
        fills = db.execute(
            "SELECT count(*) FROM fills WHERE run=? AND day<=?", (run, as_of)
        ).fetchone()[0]
        account = _state(mark["state"]) if mark else initial
        plan = a126_signals.latest_plan(db, run, account, journal.parent, cfg["freeze_date"], as_of)
        holdings = _holdings(db, run, account, as_of)

    cash, equity, invested = (
        (mark["cash"], mark["equity"], mark["invested"])
        if mark
        else (initial.cash, initial.equity, initial.invested)
    )
    pnl = equity - initial.equity
    if not all(math.isfinite(value) for value in (cash, equity, invested, pnl)):
        raise ValueError("Invalid account valuation")
    return {
        "status": "available" if mark else "awaiting",
        "message": None if mark else "Awaiting the first completed A126 paper session.",
        "day": mark["day"] if mark else None,
        "cash": cash,
        "equity": equity,
        "invested": invested,
        "pnl": pnl,
        "positions": len(account.slots),
        "holdings": holdings,
        "pending_orders": len(account.orders),
        "latest_plan": plan,
        "fills": fills,
    }


def snapshot(root: Path):
    try:
        cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
        pointer = root / "forward" / "installation.json"
        try:
            record = json.loads(pointer.read_bytes())
        except FileNotFoundError:
            record = None
        else:
            if record["tag"] != cfg["tag"]:
                raise ValueError("Frozen installation tag differs")
            root = Path(record["data_root"])
            if not root.is_absolute() or not root.is_dir():
                raise ValueError("Missing installation directory")
        directory = frozen_forward.folder(root, cfg)
        journal = directory / "journal.sqlite"
        if record is None and not directory.exists():
            return _empty(
                "not_installed", "No A126 paper ledger installed for this data directory."
            )
        result = _read_close(journal.resolve(), cfg)
        day = date.fromisoformat(result["day"] or cfg["anchor_session"])
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return _empty("unavailable", "The frozen A126 paper ledger is unavailable.")

    try:
        market = directory / "market"
        calendar_root = market if (market / "calendars").is_dir() else root
        result["next_rank_date"] = _next_rank_date(calendar_root, day)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        result["next_rank_date"] = None
    return result
