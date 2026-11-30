import asyncio
from contextlib import closing
from datetime import datetime

from textual.widgets import DataTable

from thesistally import a126_signals, call_moves, market
from thesistally.dashboard import Dashboard
from thesistally.journal import journal
from thesistally.terminal import Detail, RadarTerminal


def test_calls_show_signed_moves_and_refresh_without_changing_the_entry(tmp_path, monkeypatch):
    isin = "INE000000001"
    now = datetime(2026, 12, 1, 11, tzinfo=market.IST)
    moves = call_moves.moves
    monkeypatch.setattr(call_moves, "moves", lambda rows, quotes: moves(rows, quotes, now=now))
    data = Dashboard(tmp_path, quote_provider="nse")
    monkeypatch.setattr(data, "start_automatic", lambda: None)
    monkeypatch.setattr(
        data,
        "archive",
        lambda: {
            "session": "2026-11-30",
            "members": [
                {"symbol": "DEMO", "isin": isin, "series": "EQ", "close": 100.0, "sector": "IT"}
            ],
        },
    )
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        db.execute("INSERT INTO runs VALUES('observations','r2',100000,100000)")
        db.execute(
            """INSERT INTO calls(run,day,symbol,isin,sector,strategy,revision,regime,features,
            entry,stop,target,size,allocation,status,buy,remaining)
            VALUES('observations','2026-11-26','DEMO',?,'IT','trend_pullback','r2','{}','{}',
            98,90,120,10,'portfolio','active',100,10)""",
            (isin,),
        )
        db.execute(
            "INSERT INTO fills(call_id,day,side,qty,price,fees) VALUES(1,'2026-11-27','buy',10,100,1)"
        )
        db.execute("INSERT INTO paper_position_marks VALUES(1,'2026-11-30','DEMO',10,100,1000,0)")
        db.execute("INSERT INTO scans VALUES('observations','2026-11-30','{}',0)")
    quote = {"isin": isin, "price": 105.0, "previous_close": 100.0, "timestamp": now.isoformat()}
    monkeypatch.setattr(
        data, "quotes", lambda: {"quotes": {"DEMO": quote}, "interval": 120, "requested": 1}
    )

    async def check():
        app = RadarTerminal(data)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("2")
            table = app.query_one("#calls-table", DataTable)
            move, day = table.get_row("1")[1:3]
            assert move.plain == "+5.00% fill" and day.plain == "+5.00%"
            quote["price"] = 98.0
            app.poll_quotes()
            await app.workers.wait_for_complete()
            move, day = table.get_row("1")[1:3]
            assert move.plain == "-2.00% fill" and day.plain == "-2.00%"
            assert move.style == "red"
            await pilot.press("enter")
            assert isinstance(app.screen, Detail)
            assert "Price move from paper fill -2.00%" in app.screen.body
            assert "₹100.00 to ₹98.00" in app.screen.body and "IST" in app.screen.body
            quote["price"] = 100
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert "Price move from paper fill 0.00%" in str(
                app.screen.query_one("#detail-body").content
            )

    asyncio.run(check())


def test_monthly_pending_day_move_updates_while_detail_is_open(tmp_path, monkeypatch):
    data = Dashboard(tmp_path, quote_provider="nse")
    monkeypatch.setattr(data, "start_automatic", lambda: None)
    isin = "INE000000001"
    now = datetime(2026, 12, 1, 11, tzinfo=market.IST)
    plan = {
        "day": "2026-11-30",
        "eligible": 1,
        "gate": True,
        "orders": [
            {
                "isin": isin,
                "symbol": "DEMO",
                "rank": 1,
                "reason": "new",
                "target_value": 10000,
                "pending": True,
                "pending_isin": isin,
                "outcome": None,
                "fills": [],
                "day_prices": {"day": "2026-11-30", "close": 100, "previous_close": 99},
            }
        ],
    }
    book = {
        "status": "available",
        "day": plan["day"],
        "latest_plan": plan,
        "positions": 0,
        "pending_orders": 1,
        "fills": 0,
        "holdings": [],
        "cash": 10000,
        "equity": 10000,
        "invested": 0,
        "pnl": 0,
        "next_rank_date": None,
    }
    monkeypatch.setattr(
        data,
        "paper_account",
        lambda: {"a126": book, "history": [], "trades": [], "comparisons": [], "capital": None},
    )
    quote = {"isin": isin, "price": 102.0, "previous_close": 100.0, "timestamp": now.isoformat()}
    monkeypatch.setattr(data, "quotes", lambda: {"quotes": {"DEMO": quote}, "requested": 1})
    detail = a126_signals.detail
    monkeypatch.setattr(a126_signals, "detail", lambda book, quotes: detail(book, quotes, now=now))

    async def check():
        app = RadarTerminal(data)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("2", "m")
            assert "Day move +2.00%" in app.screen.body
            quote["price"] = 96
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert "Day move -4.00%" in str(app.screen.query_one("#detail-body").content)
            assert "No entry fill" in app.screen.body and "Buy fill" not in app.screen.body

    asyncio.run(check())
