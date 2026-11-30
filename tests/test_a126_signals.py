import json
from contextlib import closing

import pandas as pd
import pytest

from thesistally import a126_signals, a126_snapshot, frozen_forward, market
from thesistally.steady_momentum import advance, open_journal
from thesistally.steady_replay import execution_config


def test_latest_monthly_decision_shows_plans_fills_and_missed_opens(tmp_path):
    cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
    directory = frozen_forward.folder(tmp_path, cfg)
    journal = directory / "journal.sqlite"
    run = frozen_forward.RUN
    rules = execution_config()
    ranks = pd.DataFrame([{"isin": "A", "rank": 1}, {"isin": "B", "rank": 2}])
    quotes = {"A": {"symbol": "EXAMPLE", "open": 100, "close": 104, "volume": 100}}
    with closing(open_journal(journal)) as db:
        frozen_forward.initialize(db, cfg)
        advance(db, run, "2026-11-27", cfg["anchor_session"], None, True, {}, rules, {})
        first = a126_snapshot.snapshot(tmp_path)
        assert "Next scheduled close 2026-11-30" in a126_signals.status(first)
        advance(db, run, "2026-11-30", "2026-11-27", ranks, True, {}, rules, {})
        pending = a126_snapshot.snapshot(tmp_path)
        assert "2 new entries planned" in a126_signals.status(pending)
        assert a126_signals.detail(pending).count("Pending open") == 2
        assert not any(order["fills"] for order in pending["latest_plan"]["orders"])
        advance(db, run, "2026-12-01", "2026-11-30", None, True, quotes, rules, {})
        executed = a126_snapshot.snapshot(tmp_path)
        assert executed["latest_plan"]["day"] == "2026-11-30"
        body = a126_signals.detail(executed)
        assert "EXAMPLE · New entry" in body and "Buy fill · 666 shares at ₹100.05" in body
        assert "B · New entry" in body and "Missed · missing open" in body
        assert "Pending open" not in body
        advance(db, run, "2026-12-31", "2026-12-01", ranks, False, quotes, rules, {})
        gated = a126_snapshot.snapshot(tmp_path)
        assert "Gate off · 0 new entries planned" in a126_signals.status(gated)
        assert "Rebalance" in a126_signals.detail(gated)


def test_signal_symbols_require_the_recorded_membership_receipt(tmp_path):
    day = "2026-11-30"
    folder = tmp_path / "market" / "sessions" / day
    folder.mkdir(parents=True)
    raw = (
        "Symbol,Industry,Series,ISIN Code\n"
        + "".join(f"SYM{i},IT,EQ,IN{i:010d}\n" for i in range(200))
    ).encode()
    (folder / "members.csv").write_bytes(raw)
    manifest = json.dumps({"sha256": {"members.csv": market.sha(raw)}}).encode()
    (folder / "manifest.json").write_bytes(manifest)
    receipt = market.sha(manifest)
    assert a126_signals._recorded_market(tmp_path, day, receipt)[0]["IN0000000001"] == "SYM1"
    assert a126_signals._recorded_market(tmp_path, day, "wrong") == ({}, {})
    (folder / "members.csv").write_bytes(raw.replace(b"SYM1,", b"DIFF,"))
    assert a126_signals._recorded_market(tmp_path, day, receipt) == ({}, {})


@pytest.mark.parametrize(
    "successor_order,delayed",
    [
        ("none", False),
        ("none", True),
        ("pending", False),
        ("filled", False),
    ],
)
def test_converted_exit_follows_its_order_through_delivery(tmp_path, successor_order, delayed):
    cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
    journal = frozen_forward.folder(tmp_path, cfg) / "journal.sqlite"
    run = frozen_forward.RUN
    rules = execution_config()
    names = ["OLD"] if successor_order == "none" else ["OLD", "NEW"]
    ranks = pd.DataFrame([{"isin": isin, "rank": i + 1} for i, isin in enumerate(names)])
    old = {"symbol": "PARENT", "open": 100, "close": 100, "volume": 100}
    new = {"symbol": "SUCCESSOR", "open": 50, "close": 50, "volume": 100}
    prices = {"OLD": old, "NEW": new}
    lower_lock = {**new, "floor": 50}
    terms = {
        "OLD": {
            "predecessor_isin": "OLD",
            "successor_isin": "NEW",
            "suspended": "2027-01-04",
            "effective": "2027-01-04",
            "credited": "2027-01-05",
            "tradable": "2027-01-05",
            "new_shares": 2,
            "old_shares": 1,
            "source_url": "test",
        }
    }

    with closing(open_journal(journal)) as db:
        frozen_forward.initialize(db, cfg)
        advance(db, run, "2026-11-30", cfg["anchor_session"], ranks, True, prices, rules, {})
        advance(db, run, "2026-12-01", "2026-11-30", None, True, prices, rules, {})
        advance(db, run, "2026-12-31", "2026-12-01", ranks.iloc[:0], True, prices, rules, {})
        before_delivery = {"NEW": lower_lock if successor_order == "pending" else new}
        advance(db, run, "2027-01-04", "2026-12-31", None, True, before_delivery, rules, terms)
        waiting = a126_snapshot.snapshot(tmp_path)
        assert "Deferred · verified suspension · 2027-01-04" in a126_signals.detail(waiting)
        advance(
            db,
            run,
            "2027-01-05",
            "2027-01-04",
            None,
            True,
            {"NEW": lower_lock if delayed else new},
            rules,
            terms,
        )
        day = "2027-01-05"
        if delayed:
            transferred = a126_snapshot.snapshot(tmp_path)
            (order,) = transferred["latest_plan"]["orders"]
            assert order["pending"] and order["pending_isin"] == "NEW" and order["fills"] == []
            assert "Pending open · NEW" in a126_signals.detail(transferred)
            advance(db, run, "2027-01-06", day, None, True, prices, rules, terms)
            day = "2027-01-06"

    done = a126_snapshot.snapshot(tmp_path)
    orders = {o["isin"]: o for o in done["latest_plan"]["orders"]}
    executing = orders["NEW" if successor_order == "pending" else "OLD"]
    assert not executing["pending"] and executing["outcome"] is None
    (fill,) = executing["fills"]
    assert (fill["isin"], fill["day"], fill["side"], fill["signal"]) == (
        "NEW",
        day,
        "sell",
        "2026-12-31",
    )
    assert "verified suspension" not in a126_signals.detail(done)
    if successor_order == "pending":
        assert orders["OLD"]["fills"] == [] and not orders["OLD"]["pending"]
        assert "NEW already had an order" in orders["OLD"]["outcome"]
    else:
        assert "₹49.98 · NEW" in a126_signals.detail(done)
    if successor_order == "filled":
        # Both sells have the same signal date and execution ISIN.
        # Only the later sale belongs to the transferred order.
        (own_fill,) = orders["NEW"]["fills"]
        assert own_fill["isin"] == "NEW" and own_fill["signal"] == fill["signal"]
        assert own_fill["day"] == "2027-01-04" and own_fill["day"] != fill["day"]


@pytest.mark.parametrize(
    "successor,reason", [(None, "delisting"), ("NEW", "no whole successor shares")]
)
def test_exit_order_ends_with_a_cash_entitlement(tmp_path, successor, reason):
    cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
    directory = frozen_forward.folder(tmp_path, cfg)
    run = frozen_forward.RUN
    rules = execution_config()
    ranks = pd.DataFrame([{"isin": "OLD", "rank": 1}])
    prices = {s: {"symbol": s, "open": 100, "close": 100, "volume": 100} for s in ["OLD", "NEW"]}
    terms = {
        "OLD": {
            "predecessor_isin": "OLD",
            "successor_isin": successor,
            "suspended": "2027-01-04",
            "effective": "2027-01-05",
            "credited": "2027-01-05",
            "tradable": "2027-01-05",
            "new_shares": 1,
            "old_shares": 1000,
            "offer_price": 100,
            "source_url": "test",
        }
    }
    with closing(open_journal(directory / "journal.sqlite")) as db:
        frozen_forward.initialize(db, cfg)
        advance(db, run, "2026-11-30", cfg["anchor_session"], ranks, True, prices, rules, {})
        advance(db, run, "2026-12-01", "2026-11-30", None, True, prices, rules, {})
        advance(db, run, "2026-12-31", "2026-12-01", ranks.iloc[:0], True, prices, rules, {})
        advance(db, run, "2027-01-04", "2026-12-31", None, True, prices, rules, terms)
        advance(db, run, "2027-01-05", "2027-01-04", None, True, prices, rules, terms)
    (order,) = a126_snapshot.snapshot(tmp_path)["latest_plan"]["orders"]
    assert order["outcome"] == f"Order ended · {reason} · 2027-01-05"
    assert not order["fills"] and not order["pending"]


def _archive_prices(directory, db, day, prior_day, close, previous):
    folder = directory / "market" / "sessions" / day
    folder.mkdir(parents=True)
    members = ["Symbol,Industry,Series,ISIN Code"]
    quotes = ["TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric"]
    for i in range(200):
        members.append(f"SYM{i},IT,EQ,IN{i:010d}")
        quotes.append(f"{day},SYM{i},EQ,IN{i:010d},{close},{previous}")
    # The archive may carry multiple series under one symbol and ISIN.
    quotes.append(f"{day},SYM1,BE,IN0000000001,1,99")
    hashes = {}
    for name, rows in (("members.csv", members), ("bhavcopy.csv", quotes)):
        raw = "\n".join(rows).encode()
        (folder / name).write_bytes(raw)
        hashes[name] = market.sha(raw)
    manifest = json.dumps({"sha256": hashes}).encode()
    (folder / "manifest.json").write_bytes(manifest)
    db.execute(
        "INSERT INTO input_receipts VALUES(?,?,?,?,?)",
        (day, prior_day, market.sha(manifest), "test", "test"),
    )


def test_pending_daily_move_and_filled_entry_move_use_different_bases(tmp_path):
    from datetime import datetime

    isin = "IN0000000001"
    cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
    run = frozen_forward.RUN
    directory = frozen_forward.folder(tmp_path, cfg)
    ranks = pd.DataFrame([{"isin": isin, "rank": 1}])
    bar = {isin: {"symbol": "SYM1", "open": 100, "close": 105, "volume": 100}}
    rank_day, entry_day = "2026-11-30", "2026-12-01"
    now = datetime.fromisoformat("2026-12-02T10:01:00+05:30")
    with closing(open_journal(directory / "journal.sqlite")) as db:
        frozen_forward.initialize(db, cfg)
        _archive_prices(directory, db, rank_day, cfg["anchor_session"], 100, 125)
        advance(db, run, rank_day, cfg["anchor_session"], ranks, True, bar, execution_config(), {})
        pending = a126_snapshot.snapshot(tmp_path)
        pending_text = a126_signals.detail(pending)
        assert "SYM1 · New entry" in pending_text
        assert (
            "Day move -20.00% · ₹100.00 vs previous close ₹125.00 · Official close · 2026-11-30"
            in pending_text
        )
        assert "Move from buy fill — · No entry fill" in pending_text
        opening = datetime.fromisoformat("2026-12-01T09:20:00+05:30")
        opening_tick = {
            "isin": isin,
            "price": 98,
            "previous_close": 100,
            "timestamp": opening.isoformat(),
        }
        pending_live = a126_signals.detail(
            pending, {"provider": "nse", "quotes": {"SYM1": opening_tick}}, now=opening
        )
        assert (
            "Day move -2.00% · ₹98.00 vs previous close ₹100.00 · Delayed · NSE Official"
            in pending_live
        )
        assert "Move from buy fill — · No entry fill" in pending_live
        _archive_prices(directory, db, entry_day, rank_day, 105, 100)
        advance(db, run, entry_day, rank_day, None, True, bar, execution_config(), {})
        filled = a126_snapshot.snapshot(tmp_path)

    settled = a126_signals.detail(filled)
    assert (
        "Day move +5.00% · ₹105.00 vs previous close ₹100.00 · Official close · 2026-12-01"
        in settled
    )
    assert "Move from buy fill +4.95% · ₹105.00 · Official close · 2026-12-01" in settled
    tick = {"isin": isin, "price": 102, "previous_close": 105, "timestamp": now.isoformat()}
    feed = {"provider": "nse", "quotes": {"SYM1": tick}}
    live = a126_signals.detail(filled, feed, now=now)
    assert "Day move -2.86% · ₹102.00 vs previous close ₹105.00" in live
    assert (
        "Move from buy fill +1.95% · ₹102.00 · Delayed · NSE Official · 2026-12-02 10:01:00 IST"
        in live
    )
    assert "Last quote · NSE Official" in a126_signals.detail(
        filled, {**feed, "error": "cached"}, now=now
    )
    for invalid_quotes in (
        {"SYM1": {**tick, "previous_close": 106}},
        {"SYM1": {**tick, "isin": "other"}},
        {"SYM1": tick, "alias": tick},
    ):
        assert a126_signals.detail(filled, {**feed, "quotes": invalid_quotes}, now=now) == settled

    # Without the latest day’s original bytes, the daily display falls back to the
    # dated rank-day evidence. With neither source available it leaves a dash.
    for day in [entry_day, rank_day]:
        path = directory / "market" / "sessions" / day / "bhavcopy.csv"
        path.write_bytes(path.read_bytes() + b"damaged")
        latest = a126_signals.detail(a126_snapshot.snapshot(tmp_path))
        assert (
            "Day move -20.00% " if day == entry_day else "Day move — · No verified price pair"
        ) in latest


def test_monthly_buy_move_does_not_compare_different_share_bases(tmp_path):
    cfg = json.loads(frozen_forward.REGISTRATION.read_bytes())
    directory = frozen_forward.folder(tmp_path, cfg)
    run = frozen_forward.RUN
    rules = execution_config()
    ranks = pd.DataFrame([{"isin": "A", "rank": 1}])
    quote = {"symbol": "A", "open": 100, "close": 100, "volume": 100}
    with closing(open_journal(directory / "journal.sqlite")) as db:
        frozen_forward.initialize(db, cfg)
        advance(db, run, "2026-11-30", cfg["anchor_session"], ranks, True, {"A": quote}, rules, {})
        advance(db, run, "2026-12-01", "2026-11-30", None, True, {"A": quote}, rules, {})
        rights = {**quote, "open": 80, "close": 80, "rights_issue": {"factor": 0.8}}
        advance(db, run, "2026-12-02", "2026-12-01", None, True, {"A": rights}, rules, {})
    body = a126_signals.detail(a126_snapshot.snapshot(tmp_path))
    assert "Move from buy fill — · Share basis changed" in body
    assert "-20.04%" not in body
