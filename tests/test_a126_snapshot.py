import json
from contextlib import closing
from datetime import date

import pandas as pd
import pytest

from thesistally import a126_snapshot
from thesistally import frozen_forward as frozen
from thesistally.dashboard import Dashboard
from thesistally.steady_momentum import advance, open_journal, seed
from thesistally.steady_replay import execution_config


def journal_path(root):
    cfg = json.loads(frozen.REGISTRATION.read_bytes())
    return frozen.folder(root, cfg) / "journal.sqlite", cfg


def test_installed_book_advances_independently_of_swing_journal(tmp_path):
    data = tmp_path / "paper data #1"
    journal, cfg = journal_path(data)
    pointer = tmp_path / "forward" / "installation.json"
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"data_root": str(data), "tag": cfg["tag"]}))
    dashboard = Dashboard(tmp_path)
    run = frozen.RUN
    rules = execution_config()
    rank = pd.DataFrame([{"isin": "A", "rank": 1}])
    quote = {"A": {"symbol": "A", "open": 100, "close": 106, "volume": 100}}
    with closing(open_journal(journal)) as db:
        frozen.initialize(db, cfg)
        db.execute(
            "UPDATE books SET initial_state=json_set(initial_state, '$.cash', 50000) WHERE run=?",
            (run,),
        )
        # Another book in the same database has its own positions and fills.
        seed(db, "other", cfg["anchor_session"], rank, True, cfg)
        advance(db, "other", "2026-11-27", cfg["anchor_session"], None, True, quote, rules, {})
        seeded = dashboard.paper_account()
        assert seeded["history"] == [] and not (tmp_path / "journal.sqlite").exists()
        assert seeded["a126"]["status"] == "awaiting"
        assert seeded["a126"]["day"] is None
        assert seeded["a126"]["cash"] == 50_000

        advance(db, run, "2026-11-27", cfg["anchor_session"], None, True, quote, rules, {})
        assert dashboard.paper_account()["a126"] == {
            "status": "available",
            "message": None,
            "day": "2026-11-27",
            "cash": 50_000,
            "equity": 50_000,
            "invested": 0,
            "pnl": 0,
            "positions": 0,
            "holdings": [],
            "pending_orders": 0,
            "latest_plan": None,
            "fills": 0,
            "next_rank_date": "2026-11-30",
        }
        advance(db, run, "2026-11-30", "2026-11-27", rank, True, quote, rules, {})
        pending = dashboard.paper_account()["a126"]
        assert (pending["pending_orders"], pending["fills"]) == (1, 0)
        assert pending["holdings"] == []
        assert pending["next_rank_date"] == "2026-12-31"
        advance(db, run, "2026-12-01", "2026-11-30", rank.iloc[:0], True, quote, rules, {})
        holding = dashboard.paper_account()["a126"]
        assert (holding["positions"], holding["pending_orders"], holding["fills"]) == (1, 1, 1)
        (row,) = holding["holdings"]
        (fill,) = row["fills"]
        assert fill["day"] == row["buy_day"] == "2026-12-01"
        assert fill["signal"] == "2026-11-30" and fill["side"] == "buy"
        assert row["buy_price"] == fill["price"] == pytest.approx(100.05)
        assert row["avg_cost"] == pytest.approx(fill["price"] + fill["fee"] / fill["qty"])
        assert row["cost_basis"] == pytest.approx(fill["price"] * fill["qty"] + fill["fee"])
        assert (row["isin"], row["symbol"], row["locked_qty"], row["frozen"]) == (
            "A",
            "A",
            0,
            False,
        )
        assert row["qty"] == fill["qty"] and row["close"] == 106
        assert holding["invested"] > 0
        assert holding["pnl"] == pytest.approx(holding["equity"] - 50_000)
        advance(db, run, "2026-12-02", "2026-12-01", None, True, quote, rules, {})
    before = (journal.stat().st_mtime_ns, journal.read_bytes(), set(journal.parent.iterdir()))
    closed = dashboard.paper_account()["a126"]
    assert (closed["positions"], closed["pending_orders"], closed["fills"]) == (0, 0, 2)
    assert closed["holdings"] == []
    assert closed["pnl"] < 0 and closed["equity"] == closed["cash"]
    assert before == (
        journal.stat().st_mtime_ns,
        journal.read_bytes(),
        set(journal.parent.iterdir()),
    )


def test_missing_and_invalid_installations_return_unknowns(tmp_path):
    assert Dashboard(tmp_path).paper_account()["a126"]["status"] == "not_installed"
    assert list(tmp_path.iterdir()) == []
    pointer = tmp_path / "forward" / "installation.json"
    pointer.parent.mkdir()
    journal, cfg = journal_path(tmp_path)
    for body in (
        "{",
        json.dumps({"tag": "different", "data_root": str(tmp_path)}),
        json.dumps({"tag": cfg["tag"], "data_root": "relative"}),
        json.dumps({"tag": cfg["tag"], "data_root": str(tmp_path)}),
    ):
        pointer.write_text(body)
        info = a126_snapshot.snapshot(tmp_path)
        assert info["status"] == "unavailable" and info["message"]
        assert all(value is None for key, value in info.items() if key not in {"status", "message"})
        assert not journal.exists()


def test_unreadable_locked_or_mismatched_book_preserves_swing_view(tmp_path):
    journal, cfg = journal_path(tmp_path)
    journal.parent.mkdir(parents=True)
    journal.write_bytes(b"Invalid SQLite")
    dashboard = Dashboard(tmp_path)
    assert dashboard.paper_account()["a126"]["status"] == "unavailable"
    journal.unlink()
    with closing(open_journal(journal)) as db:
        frozen.initialize(db, cfg)
        db.execute("BEGIN EXCLUSIVE")
        assert dashboard.paper_account()["a126"]["status"] == "unavailable"
        db.rollback()
        assert dashboard.paper_account()["a126"]["status"] == "awaiting"
        db.execute("UPDATE books SET definition='{}'")
        assert dashboard.paper_account()["a126"]["equity"] is None
        db.execute("DROP TABLE books")
        assert dashboard.paper_account()["a126"]["status"] == "unavailable"


def test_broken_committed_session_chain_cannot_supply_an_official_mark(tmp_path):
    journal, cfg = journal_path(tmp_path)
    rules = execution_config()
    with closing(open_journal(journal)) as db:
        frozen.initialize(db, cfg)
        advance(db, frozen.RUN, "2026-11-23", cfg["anchor_session"], None, False, {}, rules, {})
        advance(db, frozen.RUN, "2026-11-25", "2026-11-23", None, False, {}, rules, {})
        db.execute("DELETE FROM sessions WHERE run=? AND day=?", (frozen.RUN, "2026-11-23"))
    result = a126_snapshot.snapshot(tmp_path)
    assert result["status"] == "unavailable" and result["day"] is result["equity"] is None


def test_rank_date_observes_installed_exchange_calendar_and_handles_missing_year(tmp_path):
    journal, cfg = journal_path(tmp_path)
    with closing(open_journal(journal)) as db:
        frozen.initialize(db, cfg)
        advance(
            db,
            frozen.RUN,
            "2026-11-27",
            cfg["anchor_session"],
            None,
            False,
            {},
            execution_config(),
            {},
        )
    market = journal.parent / "market"
    folder = market / "calendars"
    folder.mkdir(parents=True)
    (folder / "2026.json").write_text(
        json.dumps(
            {
                "issued": "2025-12-12",
                "holidays": ["2026-11-30"],
                "special_sessions": ["2026-11-28"],
            }
        )
    )
    assert a126_snapshot.snapshot(tmp_path)["next_rank_date"] == "2026-11-28"
    assert a126_snapshot._next_rank_date(market, date(2026, 12, 31)) is None
    (folder / "2027.json").write_text(
        json.dumps({"issued": "2026-12-10", "holidays": [], "special_sessions": []})
    )
    assert a126_snapshot._next_rank_date(market, date(2026, 12, 31)) == "2027-01-29"


def test_unpublished_calendar_keeps_valuation_and_omits_rank_date(tmp_path):
    journal, cfg = journal_path(tmp_path)
    folder = tmp_path / "calendars"
    folder.mkdir()
    (folder / "2026.json").write_text(
        json.dumps({"issued": "2026-12-01", "holidays": [], "special_sessions": []})
    )
    with closing(open_journal(journal)) as db:
        frozen.initialize(db, cfg)
        advance(
            db,
            frozen.RUN,
            "2026-11-27",
            cfg["anchor_session"],
            None,
            False,
            {},
            execution_config(),
            {},
        )
    result = a126_snapshot.snapshot(tmp_path)
    assert result["status"] == "available" and result["equity"] == result["cash"]
    assert result["next_rank_date"] is None
