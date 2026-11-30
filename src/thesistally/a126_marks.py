"""Indicative A126 marks for delivered shares in the frozen monthly account."""

from datetime import datetime

from . import market
from .paper_quotes import _newer_mark, quote_freshness


def quotes_by_isin(quote_data):
    quotes = {}
    for quote in quote_data.get("quotes", {}).values():
        isin = quote.get("isin")
        if isin:
            # An ISIN identified under two quote keys has no unique tick for this holding.
            quotes[isin] = None if isin in quotes else quote
    return quotes


def a126_live_view(book, quote_data, *, now=None):
    """Reprice eligible shares from their official close, preserving all other book values."""
    now = (now or datetime.now(market.IST)).astimezone(market.IST)
    quotes = quotes_by_isin(quote_data)

    positions = {}
    stamps = []
    live_count = delayed_count = held_count = 0
    change = 0.0
    day = book.get("day")
    for row in book.get("holdings") or []:
        isin, qty, close = row["isin"], row["qty"], row["close"]
        held_count += int(qty > 0)
        price, stamp = close, day
        source = "Frozen" if row["frozen"] else "EOD"
        quote = quotes.get(isin)
        if qty > 0 and not row["frozen"] and (mark := _newer_mark(quote, close, day, now)):
            price, at = mark
            source = quote_freshness(
                quote_data.get("provider", "kite"),
                at,
                now,
                cached=bool(quote_data.get("error") or quote.get("cached")),
                interval=quote_data.get("interval", 120),
            )
            change += qty * (price - close)
            stamp = at.isoformat()
            stamps.append(stamp)
            live_count += int(source == "Live")
            delayed_count += int(source == "Delayed")
        basis = row["cost_basis"]
        pnl = qty * price - basis if qty and price is not None and basis is not None else None
        positions[isin] = {"price": price, "pnl": pnl, "source": source, "as_of": stamp}

    equity, total_pnl = book.get("equity"), book.get("pnl")
    return {
        "positions": positions,
        "equity": None if equity is None else equity + change,
        "total_pnl": None if total_pnl is None else total_pnl + change,
        "as_of": min(stamps, default=None),
        "held_count": held_count,
        "live_count": live_count,
        "delayed_count": delayed_count,
        "quoted_count": len(stamps),
    }
