import json
from contextlib import closing
from datetime import date, datetime

import pandas as pd
import pytest

from thesistally import call_moves, market
from thesistally.dashboard import Dashboard
from thesistally.journal import journal

NOW = datetime.fromisoformat("2026-11-30T10:02:00+05:30")
PREV = "2026-11-27"
FIRST = "2026-11-20"
ISIN = "IN0000000001"


def quote(price, prior, *, when="2026-11-30T10:00:00+05:30", isin=ISIN, cached=False):
    return {
        "price": price,
        "previous_close": prior,
        "timestamp": when,
        "isin": isin,
        "cached": cached,
    }


def row(observe=True):
    return {
        "id": 1,
        "move_mark": {
            "isin": ISIN,
            "price": 104,
            "as_of": PREV,
            "source": "EOD",
            "reference": 100,
            "basis": "Fill",
            "observe": observe,
        },
    }


def movement(ticks, call=None, now=NOW):
    return call_moves.moves([call or row()], {"provider": "nse", "quotes": ticks}, now=now)[1]


def test_signed_movements_have_independent_price_bases_and_dates():
    up = movement({"OLD": quote(102, 104, cached=True)})
    assert up["pct"] == pytest.approx(2) and up["day_pct"] == pytest.approx(-1.9230769)
    assert up["source"] == up["day_source"] == "Last quote"
    assert up["as_of"] == up["day_as_of"] == "2026-11-30T10:00:00+05:30"
    stale = movement({"NEW": quote(107, 108)})
    assert stale["day_pct"] == pytest.approx(-0.9259259)
    assert stale["source"] == "EOD" and stale["as_of"] == PREV and stale["pct"] == pytest.approx(4)
    old = movement({"S": quote(106, 104, when="2026-11-28T10:00:00+05:30")})
    assert (
        old["day_pct"] is None and old["source"] == "Last quote" and old["pct"] == pytest.approx(6)
    )
    same = movement({"S": quote(104, 104)})
    assert same["day_pct"] == 0
    historical = movement({"S": quote(106, 104)}, row(False))
    assert historical["pct"] == pytest.approx(4) and historical["day_pct"] is None


@pytest.mark.parametrize(
    "ticks",
    [
        {"OLD": quote(120, 104, isin="OTHER")},
        {"ONE": quote(102, 104), "TWO": quote(99, 104)},
        {"S": quote(105, 104, when="2026-11-30T10:03:00+05:30")},
        {"S": quote(105, 104, when="unknown")},
        {"S": quote(0, 104)},
        {"S": quote(105, 0)},
        {"S": quote(105, float("inf"))},
    ],
)
def test_unusable_ticks_preserve_dated_close_and_leave_day_unknown(ticks):
    m = movement(ticks)
    assert m["pct"] == pytest.approx(4) and m["as_of"] == PREV and m["day_pct"] is None


def archive(root, *, signal_close=100):
    folder = root / "sessions" / PREV
    folder.mkdir(parents=True)
    members = ["Symbol,Industry,Series,ISIN Code"]
    tape = ["TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric"]
    for i in range(200):
        members.append(f"S{i},IT,EQ,IN{i:010d}")
        tape.append(f"{PREV},S{i},EQ,IN{i:010d},104,103")
    (folder / "members.csv").write_text("\n".join(members))
    (folder / "bhavcopy.csv").write_text("\n".join(tape))
    pd.DataFrame(
        {
            "day": [date.fromisoformat(FIRST), date.fromisoformat(PREV)],
            "symbol": ["S1"] * 2,
            "close": [signal_close, 104],
        }
    ).to_parquet(folder / "bars.parquet")
    sums = {f.name: market.sha(f.read_bytes()) for f in folder.iterdir()}
    (folder / "manifest.json").write_text(json.dumps({"day": PREV, "sha256": sums}))


def add_call(db, run, status, buy=None, symbol="S1", isin=ISIN, remaining=0):
    return db.execute(
        """INSERT INTO calls(run,day,symbol,isin,sector,strategy,revision,regime,features,
              entry,stop,target,size,allocation,status,buy,remaining)
           VALUES(?,?,?,?,'IT','trend_pullback','r1','{}','{}',100,90,120,10,'shadow',?,?,?)""",
        (run, FIRST, symbol, isin, status, buy, remaining),
    ).lastrowid


def add_run(db, name):
    db.execute("INSERT INTO runs VALUES(?,'r1',1000,1000)", (name,))
    db.execute("INSERT INTO scans VALUES(?,?,'{}',0)", (name, PREV))


def test_planned_tracking_uses_checked_adjusted_close_and_isin(tmp_path):
    archive(tmp_path)
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        for run in ("observations", "past"):
            add_run(db, run)
            add_call(db, run, "missed")
    data = Dashboard(tmp_path)
    current = data.calls("observations")["calls"][0]
    past = data.calls("past")["calls"][0]
    tick = {"provider": "nse", "quotes": {"S1": quote(99, 104)}}
    m = call_moves.moves([current, past], tick, now=NOW)
    assert m[current["id"]]["pct"] == pytest.approx(-1) and m[current["id"]]["basis"] == "Plan"
    assert m[past["id"]]["pct"] == pytest.approx(4) and m[past["id"]]["day_pct"] is None
    mark = call_moves.moves([current], {}, now=datetime.fromisoformat(PREV + "T18:00:00+05:30"))[
        current["id"]
    ]
    assert mark["day_pct"] == pytest.approx((104 / 103 - 1) * 100) and mark["day_source"] == "EOD"
    assert current["net"] is None and current["buy"] is None


def test_rebased_signal_and_changed_isin_cannot_fabricate_return(tmp_path):
    archive(tmp_path, signal_close=50)
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        add_run(db, "observations")
        changed = add_call(db, "observations", "invalidated", isin="IN0123456789")
        rebased = add_call(db, "observations", "missed")
    rows = Dashboard(tmp_path).calls("observations")["calls"]
    m = call_moves.moves(rows, {"quotes": {"S1": quote(99, 104)}}, now=NOW)
    assert m[changed]["pct"] is None and m[changed]["day_pct"] is None
    assert m[rebased]["pct"] is None and m[rebased]["day_pct"] == pytest.approx(
        (99 / 104 - 1) * 100
    )


def test_closed_open_frozen_and_delisted_marks_use_execution_basis(tmp_path):
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        closed, opened, frozen, settled = "sold", "open", "frozen", "cash"
        for run in (closed, opened, frozen, settled):
            add_run(db, run)
            cid = add_call(
                db,
                run,
                "active" if run in (opened, frozen) else "closed",
                buy=102,
                remaining=10 if run in (opened, frozen) else 0,
            )
            if run in (closed, settled):
                db.execute("UPDATE calls SET net=-100,outcome_r=-1 WHERE id=?", (cid,))
            if run == settled:
                db.execute(
                    "insert into events(call_id,day,kind,detail) values(?,?,'corporate_action',?)",
                    (
                        cid,
                        PREV,
                        json.dumps(
                            {"stage": "delisted", "predecessor_isin": ISIN, "exit_price": 91}
                        ),
                    ),
                )
                continue
            state = {
                "isin": "NEW",
                "level_factor": 0.5,
                "phase": "suspended" if run == frozen else "trading",
            }
            db.execute("insert into corporate_positions values(?,?)", (cid, json.dumps(state)))
            if run in (opened, frozen):
                db.execute(
                    "insert into paper_position_marks values(?,?,'NEW',10,52,520,10)", (cid, PREV)
                )
            else:
                for price, day, qty in ((58, FIRST, 4), (47, PREV, 16)):
                    fill = db.execute(
                        "insert into fills(call_id,day,side,qty,price,fees) values(?,?,'sell',?,?,1)",
                        (cid, day, qty, price),
                    )
                    db.execute("insert into fill_securities values(?,'NEW')", (fill.lastrowid,))
    data = Dashboard(tmp_path)

    def m(run):
        c = data.calls(run)["calls"][0]
        return call_moves.moves([c], {"quotes": {"NEW": quote(90, 52, isin="NEW")}}, now=NOW)[
            c["id"]
        ]

    assert (
        m(closed)["price"] == 47
        and m(closed)["reference"] == 51
        and m(closed)["source"] == "Exit fill"
    )
    assert m(opened)["pct"] == pytest.approx((52 / 51 - 1) * 100) and m(opened)["day_pct"] is None
    assert m(frozen)["pct"] is None
    assert (
        m(settled)["pct"] == pytest.approx((91 / 102 - 1) * 100)
        and m(settled)["source"] == "Delisting settlement"
    )


def test_checked_archive_revalidates_after_replacement(tmp_path):
    archive(tmp_path)
    folder = tmp_path / "sessions" / PREV
    assert call_moves._verified_archive(tmp_path, PREV)[2][ISIN] == (104, 103)
    # A missing optional tape removes only the day change.
    (folder / "bhavcopy.csv").unlink()
    roster, prices, daily = call_moves._verified_archive(tmp_path, PREV)
    assert roster[ISIN] == "S1" and len(prices) and not daily
    (folder / "bars.parquet").write_bytes(b"changed")
    assert call_moves._verified_archive(tmp_path, PREV) == ({}, {}, {})


def test_rights_after_buy_hide_incomparable_price_move_but_keep_daily_change(tmp_path):
    archive(tmp_path)
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        add_run(db, "observations")
        cid = add_call(db, "observations", "active", buy=100, remaining=10)
        db.execute("UPDATE calls SET rights_factor=0.8 WHERE id=?", (cid,))
        db.execute("insert into paper_position_marks values(?,?,'S1',10,80,800,-200)", (cid, PREV))
    data = Dashboard(tmp_path)
    call = data.calls("observations")["calls"][0]
    m = call_moves.moves([call], {}, now=NOW)[cid]
    assert m["pct"] is None and m["reference"] is None
    assert m["day_pct"] == pytest.approx((104 / 103 - 1) * 100)
    assert m["day_as_of"] == PREV and m["day_source"] == "EOD"
    with closing(journal(tmp_path / "journal.sqlite")) as db, db:
        # A pre-entry rebase has already translated entry/stop. The actual fill has its own basis.
        db.execute("UPDATE calls SET entry=80,buy=79,rights_factor=1 WHERE id=?", (cid,))
    c = data.calls("observations")["calls"][0]
    assert call_moves.moves([c], {}, now=NOW)[cid]["pct"] == pytest.approx((80 / 79 - 1) * 100)
