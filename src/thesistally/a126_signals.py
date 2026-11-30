"""Read the latest frozen monthly decision and its recorded execution outcomes."""

import json
from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from math import isfinite

from . import market
from .a126_marks import a126_live_view, quotes_by_isin
from .paper_quotes import _newer_mark, quote_freshness


@lru_cache(maxsize=2)
def _session_market(day, member_bytes, tape):
    # Cache verified bytes, so replacing an already read file still fails its receipt.
    members = market.read_members(member_bytes)
    symbols = dict(zip(members["isin"], members["symbol"], strict=True))
    prices = {}
    if tape:
        ref = market.references(tape, date.fromisoformat(day), members)
        for row in ref[["isin", "ClsPric", "PrvsClsgPric"]].itertuples(index=False):
            try:
                close, prior = float(row.ClsPric), float(row.PrvsClsgPric)
            except (TypeError, ValueError):
                continue
            if all(isfinite(v) and v > 0 for v in (close, prior)):
                prices[row.isin] = {"day": day, "close": close, "previous_close": prior}
    return symbols, prices


def _recorded_market(directory, day, receipt):
    if receipt is None:
        return {}, {}
    folder = directory / "market" / "sessions" / date.fromisoformat(day).isoformat()
    try:
        manifest = (folder / "manifest.json").read_bytes()
        if market.sha(manifest) != receipt:
            return {}, {}
        hashes = json.loads(manifest)["sha256"]
        members = (folder / "members.csv").read_bytes()
        if market.sha(members) != hashes["members.csv"]:
            return {}, {}
        try:
            tape = (folder / "bhavcopy.csv").read_bytes()
            if market.sha(tape) == hashes.get("bhavcopy.csv"):
                return _session_market(day, members, tape)
        except (OSError, AttributeError, KeyError, TypeError, ValueError, market.MarketError):
            pass
        return _session_market(day, members, None)
    except (OSError, KeyError, TypeError, ValueError, market.MarketError):
        return {}, {}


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
            """SELECT isin,signal,day,side,qty,price,
                      EXISTS(SELECT 1 FROM events AS e
                             WHERE e.run=f.run AND e.isin=f.isin AND e.day>f.day AND e.day<=?
                             AND e.kind='corporate_action'
                             AND (json_extract(e.detail,'$.kind')='rights_no_subscription'
                                  OR json_extract(e.detail,'$.stage') IN
                                     ('suspended','converted','tradable','delisted','bonus_entitlement')))
                      AS share_basis_changed
               FROM fills AS f WHERE run=? AND day=? ORDER BY id""",
            (as_of, run, session),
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
    receipts = dict(
        db.execute(
            "SELECT day,manifest_sha256 FROM input_receipts WHERE day IN (?,?)", (day, as_of)
        )
    )
    symbols, rank_prices = _recorded_market(directory, day, receipts.get(day))
    closes = (
        _recorded_market(directory, as_of, receipts.get(as_of))[1] if as_of != day else rank_prices
    )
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
                "day_prices": closes.get(isin) or rank_prices.get(isin),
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


def _signed_change(price, reference):
    percent = round(100 * (price - reference) / reference, 2)
    return f"{percent:+.2f}%" if percent else "0.00%"


def _dated_mark(source, stamp, provider):
    if source == "EOD":
        return f"Official close · {stamp}"
    feed = "NSE Official" if provider == "nse" else "Kite"
    stamp = datetime.fromisoformat(stamp).astimezone(market.IST).strftime("%Y-%m-%d %H:%M:%S IST")
    return f"{source} · {feed} · {stamp}"


def _day_move(prices, quote, quote_data, holding, book_day, now):
    price = previous = None
    if prices:
        price, previous = prices["close"], prices["previous_close"]
        source, stamp = "EOD", prices["day"]
    # A holding can supply the official close even when it has left the index.
    if holding and not holding["frozen"] and holding["qty"] > 0:
        anchor, day = holding["close"], book_day
    else:
        anchor, day = (price, prices["day"]) if prices else (None, None)
    tick = _newer_mark(quote, anchor, day, now)
    provider = quote_data.get("provider", "kite")
    if tick and not (holding and holding["frozen"]):
        price, at = tick
        previous, stamp = quote["previous_close"], at.isoformat()
        source = quote_freshness(
            provider,
            at,
            now,
            cached=bool(quote_data.get("error") or quote.get("cached")),
            interval=quote_data.get("interval", 120),
        )
    if previous is None or previous <= 0:
        return "Day move — · No verified price pair"
    return (
        f"Day move {_signed_change(price, previous)} · ₹{price:,.2f} vs previous close ₹{previous:,.2f}"
        f" · {_dated_mark(source, stamp, provider)}"
    )


def _move_from_buy(fill, holding, mark, provider):
    # A ticker or ISIN can return to the book after a sale or conversion. The actual
    # fill must belong to the currently held shares to use their verified mark.
    if fill.get("share_basis_changed"):
        return "Move from buy fill — · Share basis changed"
    if (
        not holding
        or holding["frozen"]
        or not mark
        or not mark.get("as_of")
        or not any(
            all(record[k] == fill[k] for k in ("day", "side", "signal", "price", "qty"))
            for record in holding["fills"]
        )
    ):
        return "Move from buy fill — · No comparable mark"
    entry, price = fill["price"], mark["price"]
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in (entry, price)):
        return "Move from buy fill — · No comparable mark"
    dated = _dated_mark(mark["source"], mark["as_of"], provider)
    return f"Move from buy fill {_signed_change(price, entry)} · ₹{price:,.2f} · {dated}"


def detail(book, quote_data=None, *, now=None):
    lines = [status(book)]
    plan = (book or {}).get("latest_plan")
    if plan:
        quote_data = quote_data or {}
        now = now or datetime.now(market.IST)
        quotes = quotes_by_isin(quote_data)
        marks = a126_live_view(book, quote_data, now=now)["positions"]
        holdings = {h["isin"]: h for h in book.get("holdings") or []}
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
            isin = order["isin"]
            daily = _day_move(
                order.get("day_prices"),
                quotes.get(isin),
                quote_data,
                holdings.get(isin),
                book.get("day"),
                now,
            )
            lines.append(f"  {daily}")
            for fill in order["fills"]:
                security = f" · {fill['isin']}" if fill["isin"] != order["isin"] else ""
                lines.append(
                    f"  {fill['day']} · {fill['side'].title()} fill · {fill['qty']} shares at ₹{fill['price']:,.2f}{security}"
                )
                if fill["side"] == "buy":
                    isin = fill["isin"]
                    move = _move_from_buy(
                        fill, holdings.get(isin), marks.get(isin), quote_data.get("provider")
                    )
                    lines.append(f"  {move}")
            if order["reason"] == "new" and not order["fills"]:
                lines.append("  Move from buy fill — · No entry fill")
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
        "Percentage moves compare share prices before fees and dividends.",
        "Press 4 for filled holdings, latest prices and P&L.",
    ]
    return "\n".join(lines)
