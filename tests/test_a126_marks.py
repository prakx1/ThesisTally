import json
from contextlib import closing
from datetime import datetime, timedelta

import pandas as pd
import pytest

from thesistally import a126_snapshot
from thesistally import frozen_forward as frozen
from thesistally.a126_marks import a126_live_view
from thesistally.steady_momentum import advance, open_journal
from thesistally.steady_replay import execution_config


def bar(symbol, price):
    return {"symbol": symbol, "open": price, "close": price, "volume": 100}


def ranked(*isins):
    return pd.DataFrame([(isin, i + 1) for i, isin in enumerate(isins)], columns=["isin", "rank"])


def open_book(tmp_path):
    cfg = json.loads(frozen.REGISTRATION.read_bytes())
    db = open_journal(frozen.folder(tmp_path, cfg) / "journal.sqlite")
    frozen.initialize(db, cfg)
    return db


def test_monthly_topup_partial_sale_and_reentry(tmp_path):
    with closing(open_book(tmp_path)) as db:
        prior = "2026-11-20"

        def session(day, price, plan=None):
            nonlocal prior
            advance(
                db,
                frozen.RUN,
                day,
                prior,
                plan,
                True,
                {"A": bar("ABC", price)},
                execution_config(),
                {},
            )
            prior = day

        session("2026-11-30", 100, ranked("A"))
        session("2026-12-01", 100)
        session("2026-12-31", 50, ranked("A"))
        session("2027-01-04", 50)
        session("2027-01-29", 200, ranked("A"))
        session("2027-02-01", 200)
        book = a126_snapshot.snapshot(tmp_path)
        (row,) = book["holdings"]
        sale, topup, entry = row["fills"]
        assert sale["side"] == "sell" and row["qty"] == entry["qty"] + topup["qty"] - sale["qty"]
        assert row["buy_price"] == topup["price"] and row["buy_day"] == "2027-01-04"
        bought = [entry, topup]
        avg = sum(f["qty"] * f["price"] + f["fee"] for f in bought) / sum(f["qty"] for f in bought)
        assert row["avg_cost"] == pytest.approx(avg)
        assert row["cost_basis"] == pytest.approx(avg * row["qty"])
        now = datetime.fromisoformat("2027-02-02T10:00:00+05:30")
        quote = {"isin": "A", "price": 202, "previous_close": 200, "timestamp": now.isoformat()}
        marked = a126_live_view(book, {"provider": "nse", "quotes": {"ABC": quote}}, now=now)
        assert marked["positions"]["A"] == {
            "as_of": now.isoformat(),
            "price": 202,
            "pnl": pytest.approx(row["qty"] * (202 - avg)),
            "source": "Delayed",
        }
        assert marked["equity"] == pytest.approx(book["cash"] + 202 * row["qty"])
        assert marked["total_pnl"] == pytest.approx(book["pnl"] + 2 * row["qty"])
        assert marked["total_pnl"] != pytest.approx(marked["positions"]["A"]["pnl"])
        assert a126_snapshot.snapshot(tmp_path) == book

        session("2027-02-26", 200, ranked())
        session("2027-03-01", 201)
        session("2027-03-31", 215, ranked("A"))
        session("2027-04-01", 216)
        (reopened,) = a126_snapshot.snapshot(tmp_path)["holdings"]
        assert reopened["buy_day"] == "2027-04-01"
        assert [f["day"] for f in reopened["fills"]] == ["2027-04-01"]


def test_locked_bonus_and_successor_delivery_never_become_purchases(tmp_path):
    with closing(open_book(tmp_path)) as db:
        cfg = execution_config()
        # A former holding and a replacement share the trading symbol but have distinct ISINs.
        prices = {"NEW": bar("ABC", 30), "OLD": bar("ABC", 72)}
        advance(db, frozen.RUN, "2026-11-30", "2026-11-20", ranked("NEW"), True, prices, cfg, {})
        advance(db, frozen.RUN, "2026-12-01", "2026-11-30", None, True, prices, cfg, {})
        advance(db, frozen.RUN, "2026-12-31", "2026-12-01", ranked("OLD"), True, prices, cfg, {})
        advance(db, frozen.RUN, "2027-01-04", "2026-12-31", None, True, prices, cfg, {})
        terms = {
            "OLD": {
                "predecessor_isin": "OLD",
                "successor_isin": "NEW",
                "suspended": "2027-01-05",
                "effective": "2027-01-05",
                "credited": "2027-01-06",
                "tradable": "2027-01-07",
                "new_shares": 2,
                "old_shares": 1,
                "source_url": "test",
                "bonus": {
                    "new_shares": 1,
                    "old_shares": 1,
                    "subjects": [],
                    "credited": "2027-01-08",
                    "tradable": "2027-01-08",
                    "source_url": "test",
                },
            }
        }
        advance(db, frozen.RUN, "2027-01-05", "2027-01-04", None, True, prices, cfg, terms)
        frozen_book = a126_snapshot.snapshot(tmp_path)
        locked, old = frozen_book["holdings"]
        assert old["frozen"] and old["isin"] == "OLD"
        assert locked["qty"] == 0 and locked["locked_qty"] == old["qty"]
        assert locked["isin"] == "NEW" and locked["buy_price"] is None
        at = datetime.fromisoformat("2027-01-06T10:00:00+05:30")
        tick = {
            "isin": "OLD",
            "price": 92,
            "previous_close": old["close"],
            "timestamp": at.isoformat(),
        }
        view = a126_live_view(frozen_book, {"quotes": {"ABC": tick}}, now=at)
        assert view["quoted_count"] == 0 and view["equity"] == frozen_book["equity"]
        assert view["positions"]["OLD"]["source"] == "Frozen"
        assert view["positions"]["NEW"]["price"] is view["positions"]["NEW"]["pnl"] is None

        advance(db, frozen.RUN, "2027-01-07", "2027-01-05", None, True, prices, cfg, terms)
        book = a126_snapshot.snapshot(tmp_path)
        (successor,) = book["holdings"]
        assert successor["qty"] == 2 * old["qty"] and successor["locked_qty"] == old["qty"]
        assert successor["cost_basis"] == pytest.approx(old["cost_basis"])
        assert successor["fills"] == [] and successor["buy_price"] is successor["buy_day"] is None
        at = datetime.fromisoformat("2027-01-08T10:00:00+05:30")
        new = {"isin": "NEW", "price": 32, "previous_close": 30, "timestamp": at.isoformat()}
        view = a126_live_view(book, {"quotes": {"ABC": new}}, now=at)
        assert view["equity"] == pytest.approx(book["equity"] + 2 * successor["qty"])
        advance(db, frozen.RUN, "2027-01-08", "2027-01-07", None, True, prices, cfg, terms)
        (delivered,) = a126_snapshot.snapshot(tmp_path)["holdings"]
        assert delivered["qty"] == 3 * old["qty"] and delivered["locked_qty"] == 0
        assert delivered["avg_cost"] == pytest.approx(delivered["cost_basis"] / delivered["qty"])
        assert delivered["fills"] == [] and delivered["buy_price"] is None


@pytest.mark.parametrize(
    "change,expected,quoted",
    [
        ({}, "Live", 1),
        ({"cached": True}, "Last quote", 1),
        ({"timestamp": "2026-12-02T09:20:00+05:30"}, "Last quote", 1),
        ({"isin": "REUSED"}, "EOD", 0),
        ({"previous_close": 25}, "EOD", 0),
        ({"timestamp": "2026-12-01T10:00:00+05:30"}, "EOD", 0),
        ({"timestamp": "2026-12-02T10:03:00+05:30"}, "EOD", 0),
        ({"timestamp": None}, "EOD", 0),
        ({"price": 0}, "EOD", 0),
    ],
)
def test_identified_tick_freshness_and_fallback(change, expected, quoted):
    now = datetime.fromisoformat("2026-12-02T10:00:00+05:30")
    row = {"isin": "A", "close": 50, "cost_basis": 95, "qty": 2, "frozen": False}
    book = {"day": "2026-12-01", "holdings": [row], "equity": 400, "pnl": -30}
    tick = {"isin": "A", "price": 52, "previous_close": 50, "timestamp": now.isoformat(), **change}
    view = a126_live_view(book, {"quotes": {"ABC": tick}}, now=now)
    assert view["positions"]["A"]["source"] == expected and view["quoted_count"] == quoted
    assert view["equity"] == 400 + quoted * 4 and view["total_pnl"] == -30 + quoted * 4
    assert view["positions"]["A"]["pnl"] == 5 + quoted * 4
    if quoted:
        cached = a126_live_view(book, {"quotes": {"ABC": tick}, "error": "offline"}, now=now)
        assert cached["positions"]["A"]["source"] == "Last quote"
        after = a126_live_view(book, {"quotes": {"ABC": tick}}, now=now + timedelta(hours=6))
        assert after["positions"]["A"]["source"] == "Last quote"
        ambiguous = a126_live_view(book, {"quotes": {"ABC": tick, "XYZ": tick}}, now=now)
        assert ambiguous["quoted_count"] == 0 and ambiguous["equity"] == 400
