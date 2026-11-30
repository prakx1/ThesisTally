import asyncio
from datetime import datetime

from textual.widgets import DataTable, Static, TabbedContent

from thesistally import kite_session, market, terminal
from thesistally.a126_marks import a126_live_view
from thesistally.dashboard import Dashboard
from thesistally.paper_quotes import paper_live_view


def test_quote_poll_updates_paper_pnl_without_changing_the_close(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_QUOTE_PROVIDER", "kite")
    now = datetime(2026, 11, 23, 11, tzinfo=market.IST)
    monkeypatch.setattr(
        terminal,
        "paper_live_view",
        lambda account, quotes: paper_live_view(account, quotes, now=now),
    )
    data = Dashboard(tmp_path)
    monkeypatch.setattr(kite_session, "check_status", lambda: "Connected")
    monkeypatch.setattr(data, "start_automatic", lambda: None)
    history = {
        "day": "2026-11-20",
        "equity": 1010,
        "cash": 510,
        "invested": 500,
        "daily_pnl": 10,
        "total_pnl": 10,
    }
    trade = {
        "id": 1,
        "day": "2026-11-19",
        "symbol": "ABC",
        "isin": "INE000000001",
        "status": "active",
        "remaining": 5,
        "size": 5,
        "entry": 98,
        "buy": 98,
        "eod_close": 100,
        "marked_pnl": 10,
        "net": None,
        "pending_exit": None,
    }
    book = {
        "capital": 1000,
        "history": [history],
        "trades": [trade],
        "comparisons": [],
        "a126": {
            "status": "available",
            "day": "2026-11-19",
            "equity": 999950,
            "cash": 900000,
            "invested": 99950,
            "pnl": -50,
            "positions": 1,
            "pending_orders": 2,
            "fills": 3,
            "next_rank_date": "2026-11-30",
        },
    }
    monkeypatch.setattr(data, "paper_account", lambda: book)
    quote = {
        "timestamp": now.isoformat(),
        "price": 102,
        "previous_close": 100,
        "isin": trade["isin"],
    }
    feed = {"error": None, "quotes": {"ABC": quote}, "requested": 1, "fetched_at": now.isoformat()}
    monkeypatch.setattr(data, "quotes", lambda: feed)

    async def interact():
        app = terminal.RadarTerminal(data)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("4")
            trades = app.query_one("#paper-trades", DataTable)
            estimate = app.query_one("#paper-estimate", Static)
            balance = app.query_one("#paper-balance", Static)
            forward = app.query_one("#a126-heading", Static)
            summary = app.query_one("#a126-summary", Static)
            assert "Official close 2026-11-19 · Marked P&L ₹-50.00" in str(forward.content)
            assert "Equity ₹999,950.00 · Cash ₹900,000.00 · Invested ₹99,950.00" in str(
                summary.content
            )
            assert "Positions 1 · Pending orders 2 · Fills 3" in str(summary.content)
            assert "Next month-end rank 2026-11-30" in str(summary.content)
            await pilot.press("l")
            assert trades.region.height >= 2
            assert app.query_one("#paper-history").region.height >= 2
            previous = app.query_one("#paper-history", DataTable).get_row(history["day"])
            assert trades.get_row("1")[5:7] == ["102.00", "20.00"]
            assert "Live" in trades.get_row("1")[7]
            assert "Live estimate · Total P&L ₹20.00" in str(estimate.content)
            assert "Holdings at 2026-11-20 close" in str(estimate.content)
            assert "Recorded close 2026-11-20" in str(balance.content)

            quote["price"] = 105
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert trades.get_row("1")[5:7] == ["105.00", "35.00"]
            assert "Equity ₹1,035.00" in str(estimate.content)
            assert "Marked P&L ₹-50.00" in str(forward.content)

            feed["error"] = "Offline"
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert "Live" not in trades.get_row("1")[7]
            assert "Last quote" in str(estimate.content)

            feed["quotes"].clear()
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert trades.get_row("1")[5:7] == ["100.00", "10.00"]
            assert "EOD" in trades.get_row("1")[7]
            assert "No usable quote" in str(estimate.content)
            assert app.query_one("#paper-history", DataTable).get_row(history["day"]) == previous

            # The next scan can close all holdings and leave plans waiting for entry.
            settled = {**trade, "status": "closed", "remaining": 0, "net": 21}
            pending = {
                **trade,
                "id": 2,
                "status": "confirmed",
                "remaining": 0,
                "eod_close": None,
                "marked_pnl": None,
                "buy": None,
            }
            app.render_paper({**book, "trades": [settled, pending]})
            feed.update(error=None, quotes={"ABC": quote})
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert not estimate.display
            assert "1 funded plans awaiting entry" in str(
                app.query_one("#paper-status", Static).content
            )
            assert "Recorded close 2026-11-20" in str(balance.content)
            assert trades.get_row("1")[6] == "21.00"
            assert trades.get_row("2")[6] == "—"

            for status, message in (
                ("awaiting", "Awaiting the first official close."),
                ("unavailable", "The ledger could not be read."),
                ("not_installed", "No A126 ledger is installed."),
            ):
                app.render_paper({**book, "a126": {"status": status, "message": message}})
                assert str(forward.content) == "A126 monthly momentum"
                assert str(summary.content) == message
                assert "Recorded close 2026-11-20" in str(balance.content)

    asyncio.run(interact())


def test_a126_table_refreshes_filled_shares_with_independent_marks(tmp_path, monkeypatch):
    data = Dashboard(tmp_path, "nse")
    monkeypatch.setattr(data, "start_automatic", lambda: None)
    now = datetime(2026, 12, 2, 11, 0, tzinfo=market.IST)
    monkeypatch.setattr(
        terminal, "a126_live_view", lambda book, feed: a126_live_view(book, feed, now=now)
    )
    position = {
        "isin": "INE000000001",
        "symbol": "ACME",
        "qty": 8,
        "locked_qty": 0,
        "close": 110,
        "cost_basis": 820,
        "avg_cost": 102.5,
        "buy_price": 104.75,
        "buy_day": "2026-12-01",
        "frozen": False,
        "fills": [{"side": "buy", "day": "2026-12-01", "qty": 2, "price": 104.75, "fee": 1}],
    }
    locked = {**position, "isin": "LOCKED", "symbol": None, "qty": 0, "locked_qty": 2}
    book = {
        "status": "available",
        "day": "2026-12-01",
        "cash": 5000,
        "equity": 5880,
        "invested": 880,
        "pnl": 60,
        "positions": 2,
        "pending_orders": 1,
        "fills": 2,
        "holdings": [position, locked],
    }
    account = {"history": [], "trades": [], "comparisons": [], "a126": book}
    monkeypatch.setattr(data, "paper_account", lambda: account)
    quote = {
        "isin": position["isin"],
        "price": 115,
        "previous_close": 110,
        "timestamp": now.isoformat(),
    }
    feed = {"quotes": {"ACME": quote}, "interval": 120, "requested": 1}
    monkeypatch.setattr(data, "quotes", lambda: feed)

    async def interact():
        app = terminal.RadarTerminal(data)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("4")
            table = app.query_one("#a126-holdings", DataTable)
            status = app.query_one("#a126-status", Static)
            estimate = app.query_one("#a126-estimate", Static)
            official = app.query_one("#a126-heading", Static)
            assert table.has_focus and table.region.height >= 2 and table.region.bottom <= 24
            assert table.row_count == 1
            assert "LOCKED × 2" in str(status.content)
            row = table.get_row(position["isin"])
            assert row[:6] == ["ACME", "8", "104.75", "102.50", "115.00", "100.00"]
            assert row[6] == "Delayed · NSE Official · 02 Dec 11:00:00 IST"
            assert "Indicative equity ₹5,920.00 · Total P&L ₹100.00" in str(estimate.content)
            assert "Official close 2026-12-01 · Marked P&L ₹60.00" in str(official.content)
            await pilot.press("enter")
            assert isinstance(app.screen, terminal.Detail)
            assert (
                "Buy 2 at ₹104.75" in app.screen.body and "Average cost ₹102.50" in app.screen.body
            )
            await pilot.press("escape")

            quote.update(price=112, cached=True)
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert table.get_row(position["isin"])[4:6] == ["112.00", "76.00"]
            assert "Last quote" in table.get_row(position["isin"])[6]
            assert "Marked P&L ₹60.00" in str(official.content)

            quote["isin"] = "OTHER-SECURITY"
            app.poll_quotes()
            await app.workers.wait_for_complete()
            assert table.get_row(position["isin"])[4:] == ["—", "60.00", "EOD 2026-12-01"]
            assert "No usable exchange quote" in str(estimate.content)

            # The next official close has orders awaiting execution but no delivered shares.
            book.update(holdings=[], positions=0)
            app.render_paper(account)
            assert table.row_count == 0 and not estimate.display
            assert "No filled positions. Orders await execution." in str(status.content)
            await pilot.press("l")
            assert app.query_one("#paper-books", TabbedContent).active == "swing-book"
            await pilot.press("v")
            assert app.query_one("#entry-comparison", DataTable).has_focus
            await pilot.press("4")
            assert app.query_one("#paper-books", TabbedContent).active == "a126-book"

    asyncio.run(interact())
