"""Read the latest frozen monthly decision and its recorded execution outcomes."""

import json
from collections import defaultdict
from datetime import date

from . import market


def _symbols(directory, day, receipt):
    # Symbols are presentation labels. If the rank-day source cannot be verified,
    # use the order's ISIN, which is the identifier actually recorded by the engine.
    if receipt is None:
        return {}
    folder = directory / "market" / "sessions" / date.fromisoformat(day).isoformat()
    try:
        manifest = (folder / "manifest.json").read_bytes()
        if market.sha(manifest) != receipt[0]:
            return {}
        raw = (folder / "members.csv").read_bytes()
        if market.sha(raw) != json.loads(manifest)["sha256"]["members.csv"]:
            return {}
        members = market.read_members(raw)
        return dict(zip(members["isin"], members["symbol"], strict=True))
    except (OSError, KeyError, TypeError, ValueError, market.MarketError):
        return {}


def _execution_history(db, run, day, as_of, orders):
    # Map the ISIN holding an outstanding order to its rank-day ISIN. An order's
    # signal date survives retries and depository transfers, but isn't unique.
    owners = {isin: isin for isin in orders}
    fills = defaultdict(list)
    outcomes = {}
    for session, closing_orders in db.execute(
        "SELECT day,json_extract(state,'$.orders') FROM sessions "
        "WHERE run=? AND day>? AND day<=? ORDER BY day",
        (run, day, as_of),
    ):
        # The engine settles shareholder actions before trading at this open.
        for isin, kind, raw in db.execute(
            "SELECT isin,kind,detail FROM events WHERE run=? AND day=? "
            "AND kind IN ('corporate_action','deferred','missed') ORDER BY id",
            (run, session),
        ):
            owner = owners.get(isin)
            if owner is None:
                continue
            detail = json.loads(raw)
            if kind == "corporate_action":
                stage = detail.get("stage")
                if stage in {"delisted", "tradable"}:
                    del owners[isin]
                if stage == "delisted":
                    outcomes[owner] = f"Order ended · delisting · {session}"
                elif stage == "tradable" and not detail["successor_qty"]:
                    outcomes[owner] = f"Order ended · no whole successor shares · {session}"
                elif stage == "tradable":
                    # A previously ordered successor keeps its own instructions.
                    successor = detail["successor_isin"]
                    if successor in owners:
                        outcomes[owner] = (
                            f"Order ended · {successor} already had an order · {session}"
                        )
                    else:
                        owners[successor] = owner
            elif detail["order"]["day"] == orders[owner]["day"]:
                reason = detail["reason"].replace("_", " ")
                outcomes[owner] = f"{kind.title()} · {reason} · {session}"

        for row in db.execute(
            "SELECT isin,signal,day,side,qty,price FROM fills WHERE run=? AND day=? ORDER BY id",
            (run, session),
        ):
            owner = owners.get(row["isin"])
            if owner is not None and row["signal"] == orders[owner]["day"]:
                fills[owner].append(dict(row))
                outcomes.pop(owner, None)
        pending = json.loads(closing_orders)
        owners = {
            isin: owner
            for isin, owner in owners.items()
            if pending.get(isin, {}).get("day") == orders[owner]["day"]
        }
        if not owners:
            break
    return fills, outcomes, {owner: isin for isin, owner in owners.items()}


def latest_plan(db, run, account, directory, freeze, as_of):
    event = db.execute(
        "SELECT day,detail FROM events WHERE run=? AND kind='rebalance' AND day>? AND day<=? "
        "ORDER BY day DESC,id DESC LIMIT 1",
        (run, freeze, as_of),
    ).fetchone()
    if event is None:
        return None
    day, detail = event
    decision = json.loads(detail)
    receipt = db.execute(
        "SELECT manifest_sha256 FROM input_receipts WHERE day=?", (day,)
    ).fetchone()
    symbols = _symbols(directory, day, receipt)
    history, outcomes, pending = _execution_history(db, run, day, as_of, decision["orders"])
    orders = []
    for isin, order in decision["orders"].items():
        holding = account.positions.get(isin)
        orders.append(
            {
                "isin": isin,
                "symbol": symbols.get(isin) or (holding.symbol if holding else isin),
                "reason": order["reason"],
                "rank": order["rank"],
                "target_value": order["budget"],
                "pending": isin in pending,
                "pending_isin": pending.get(isin),
                "outcome": outcomes.get(isin),
                "fills": history.get(isin, []),
            }
        )
    orders.sort(key=lambda o: (o["rank"] is None, o["rank"], o["isin"]))
    return {
        "day": day,
        "gate": decision["gate"],
        "eligible": decision["eligible"],
        "orders": orders,
    }


def status(book):
    if book is None:
        return "Reading monthly paper signals…"
    if book.get("status") not in {"available", "awaiting"}:
        return book.get("message") or "Monthly paper ledger unavailable."
    plan = book.get("latest_plan")
    if plan:
        count = sum(o["reason"] == "new" for o in plan["orders"])
        gate = "on" if plan["gate"] else "off"
        return f"Ranked {plan['day']} · Gate {gate} · {count} new entr{'y' if count == 1 else 'ies'} planned"
    next_date = book.get("next_rank_date") or "calendar unavailable"
    close = f"Ledger through {book['day']} · " if book.get("day") else ""
    return f"{close}Awaiting first monthly rank · Next scheduled close {next_date}"


def detail(book):
    lines = [status(book)]
    plan = (book or {}).get("latest_plan")
    if plan:
        count = plan["eligible"]
        lines += [
            f"{count} eligible stock{'' if count == 1 else 's'}. Target values are per holding.",
            "",
        ]
        if not plan["orders"]:
            lines.append("No orders were planned at this close.")
        for order in plan["orders"]:
            reason = {"new": "New entry", "retire": "Exit", "rebalance": "Rebalance"}[
                order["reason"]
            ]
            rank = f" · Rank {order['rank']}" if order["rank"] is not None else ""
            lines.append(
                f"{order['symbol']} · {reason}{rank} · Target ₹{order['target_value']:,.2f}"
            )
            for fill in order["fills"]:
                security = f" · {fill['isin']}" if fill["isin"] != order["isin"] else ""
                lines.append(
                    f"  {fill['day']} · {fill['side'].title()} fill · {fill['qty']} shares at ₹{fill['price']:,.2f}{security}"
                )
            if order["outcome"]:
                lines.append(f"  {order['outcome']}")
            if order["pending"]:
                target = order.get("pending_isin", order["isin"])
                security = f" · {target}" if target != order["isin"] else ""
                lines.append(f"  Pending open{security}")
            elif not order["outcome"] and not order["fills"]:
                lines.append("  No fill recorded")
    lines += [
        "",
        "A126 ranks at the final trading close each month. The gate must allow new buys.",
        "Eligible orders use the next trading open. Fills appear after that session is processed.",
        "Press 4 for filled holdings, latest prices and P&L.",
    ]
    return "\n".join(lines)
