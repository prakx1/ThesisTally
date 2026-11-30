"""Dated price movement for swing calls. A planned entry is a tracking reference only."""

import io
import json
import math
from datetime import date, datetime
from functools import lru_cache

import pandas as pd

from . import market
from .paper_quotes import _newer_mark, quote_freshness


def _positive(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


@lru_cache(maxsize=3)
def _archive(folder, manifest_bytes, _files):
    """Use the final session's ISIN roster and the checked warm-up on its share basis."""
    manifest = json.loads(manifest_bytes)
    if manifest["day"] != folder.name:
        raise ValueError("Archive date differs")
    raw = {}
    for name in ("members.csv", "bars.parquet"):
        raw[name] = (folder / name).read_bytes()
        if market.sha(raw[name]) != manifest["sha256"][name]:
            raise ValueError("Archive checksum differs")
    members = market.read_members(raw["members.csv"])
    bars = pd.read_parquet(io.BytesIO(raw["bars.parquet"]), columns=["day", "symbol", "close"])
    # Duplicate rows cannot identify a single closing price.
    bars = bars.loc[~bars.duplicated(["day", "symbol"], keep=False)]
    prices = bars.set_index(["day", "symbol"]).close.astype(float)
    daily = _official_changes(folder, manifest, members)
    return dict(zip(members["isin"], members["symbol"], strict=True)), prices, daily


def _official_changes(folder, manifest, members):
    try:
        raw = (folder / "bhavcopy.csv").read_bytes()
        if market.sha(raw) != manifest["sha256"]["bhavcopy.csv"]:
            return {}
        ref = market.references(raw, date.fromisoformat(folder.name), members)
        previous = pd.to_numeric(ref.PrvsClsgPric, errors="coerce")
        close = pd.to_numeric(ref.ClsPric, errors="coerce")
        return {
            isin: (p, q)
            for isin, p, q in zip(ref.ISIN, close, previous, strict=True)
            if _positive(p) and _positive(q)
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError, market.MarketError):
        return {}


def _verified_archive(root, day):
    if day:
        try:
            folder = root / "sessions" / date.fromisoformat(day).isoformat()
            fingerprints = []
            for name in ("members.csv", "bars.parquet", "bhavcopy.csv"):
                try:
                    stat = (folder / name).stat()
                    fingerprints.append(
                        (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                    )
                except FileNotFoundError:
                    fingerprints.append(None)
            return _archive(folder, (folder / "manifest.json").read_bytes(), tuple(fingerprints))
        except (OSError, ValueError, TypeError, KeyError, market.MarketError):
            pass
    return {}, {}, {}


def inputs(db, run, root):
    """Read a consistent set of price references alongside this run's calls."""
    db.execute("BEGIN")
    last = db.execute("SELECT max(day) FROM scans WHERE run=?", (run,)).fetchone()[0]
    calls = [
        dict(row)
        for row in db.execute(
            """SELECT c.id,c.day,c.symbol,c.isin,c.strategy,c.sector,c.status,c.entry,c.stop,
                  c.target,c.size,c.allocation,c.outcome_r,c.net,c.action,c.buy,c.remaining,
                  c.rights_factor,p.state AS corp_state,m.close AS official_mark
           FROM calls c LEFT JOIN corporate_positions p ON p.call_id=c.id
           LEFT JOIN paper_position_marks m ON m.call_id=c.id AND m.day=?
           WHERE c.run=? ORDER BY c.day DESC,c.id""",
            (last, run),
        )
    ]
    if not calls:
        return calls
    roster, closes, daily = _verified_archive(root, last)
    last_day = date.fromisoformat(last) if last else None
    bonuses = {}
    for cid, raw in db.execute(
        "SELECT t.call_id,t.state FROM dip_bonus_tranches t JOIN calls c ON c.id=t.call_id "
        "WHERE c.run=?",
        (run,),
    ):
        bonuses[cid] = bonuses.get(cid, 1.0) * json.loads(raw)["factor"]
    exits = {}
    for cid, isin, price, day in db.execute(
        """SELECT f.call_id,coalesce(s.isin,c.isin),f.price,f.day FROM fills f
           JOIN calls c ON c.id=f.call_id LEFT JOIN fill_securities s ON s.fill_id=f.id
           WHERE c.run=? AND f.side='sell' AND c.status IN ('closed','awaiting_cash')
           ORDER BY f.id""",
        (run,),
    ):
        exits[cid] = (isin, price, day)
    delistings = {}
    for cid, day, raw in db.execute(
        """SELECT e.call_id,e.day,e.detail FROM events e JOIN calls c ON c.id=e.call_id
           WHERE c.run=? AND c.status IN ('closed','awaiting_cash') AND e.kind='corporate_action'
             AND json_extract(e.detail, '$.stage')='delisted'""",
        (run,),
    ):
        event = json.loads(raw)
        delistings[cid] = (event["predecessor_isin"], event["exit_price"], day)
    for c in calls:
        state = json.loads(c["corp_state"]) if c["corp_state"] else {}
        isin = state.get("isin", c["isin"])
        filled = c["buy"] is not None
        reference = c["buy"] if filled else c["entry"]
        if filled:
            reference *= state.get("level_factor", 1) * bonuses.get(c["id"], 1)
            if c["rights_factor"] != 1:
                # The paid fill stays on the pre-rights basis. The simulated holder
                # let the rights lapse, so a share-price multiple would be misleading.
                reference = None
        price, source, as_of = None, None, None
        observe = run == "observations"
        if c["status"] in {"closed", "awaiting_cash"}:
            observe = False
            exit_isin, exit_price, exit_day = exits.get(c["id"], (None, None, None))
            if c["id"] in delistings:
                settled_isin, settlement, when = delistings[c["id"]]
                if settled_isin == isin:
                    price, source, as_of = settlement, "Delisting settlement", when
            elif exit_isin == isin and state.get("phase", "trading") == "trading":
                price, source, as_of = exit_price, "Exit fill", exit_day
        elif c["status"] == "unmeasurable" or state.get("phase", "trading") != "trading":
            observe = False
        elif c["status"] == "active" and c["official_mark"] is not None:
            price, source, as_of = c["official_mark"], "EOD", last
        elif not state and c["id"] not in bonuses and (symbol := roster.get(isin)):
            # Legacy plans use the signal close. Comparing it to that date's close
            # in the final archive avoids presenting an unadjusted split as a loss.
            original = closes.get((date.fromisoformat(c["day"]), symbol))
            if (
                _positive(original)
                and abs(original - c["entry"]) <= market.TOLERANCE
                and _positive(final := closes.get((last_day, symbol)))
            ):
                price, source, as_of = float(final), "EOD", last
        c["move_mark"] = {
            "isin": isin,
            "reference": reference,
            "basis": "Fill" if filled else "Plan",
            "price": price,
            "source": source,
            "as_of": as_of,
            "observe": observe,
            "official_day": last,
            "official_prices": daily.get(isin),
        }
        del c["corp_state"], c["official_mark"], c["rights_factor"]
    return calls


def moves(calls, quote_data, *, now=None):
    now = (now or datetime.now(market.IST)).astimezone(market.IST)
    by_isin = {}
    for quote in quote_data.get("quotes", {}).values():
        if isin := quote.get("isin"):
            by_isin[isin] = None if isin in by_isin else quote
    result = {}
    for c in calls:
        m = c.get("move_mark") or {}
        reference, price = m.get("reference"), m.get("price")
        source, stamp = m.get("source"), m.get("as_of")
        quote = by_isin.get(m.get("isin")) if m.get("observe") else None
        tick_at = None
        if quote and _positive(quote.get("price")) and _positive(quote.get("previous_close")):
            try:
                at = datetime.fromisoformat(quote.get("timestamp"))
            except (ValueError, TypeError):
                at = None
            if at is not None and at.tzinfo is not None and at <= now:
                tick_at = at.astimezone(market.IST)
        tick_source = None
        if tick_at is not None:
            tick_source = quote_freshness(
                quote_data.get("provider", "nse"),
                tick_at,
                now,
                cached=bool(quote_data.get("error") or quote.get("cached")),
                interval=quote_data.get("interval", 120),
            )
        # The quote's daily move compares prices on its own security and share basis.
        # A stale journal close can prevent the separate comparison with a paper entry.
        day_pct = day_as_of = day_source = None
        official = m.get("official_prices")
        if m.get("observe") and official and m["official_day"] <= now.date().isoformat():
            day_pct = (official[0] / official[1] - 1) * 100
            day_as_of, day_source = m["official_day"], "EOD"
        if (
            tick_at is not None
            and tick_at.date() == now.date()
            and (day_as_of is None or tick_at.date().isoformat() > day_as_of)
        ):
            day_pct = (quote["price"] / quote["previous_close"] - 1) * 100
            day_as_of, day_source = tick_at.isoformat(), tick_source
        if tick_at is not None and _positive(price) and _newer_mark(quote, price, stamp, now):
            price, stamp, source = quote["price"], tick_at.isoformat(), tick_source
        pct = (price / reference - 1) * 100 if _positive(price) and _positive(reference) else None
        result[c["id"]] = {
            "pct": pct,
            "basis": m.get("basis"),
            "reference": reference,
            "price": price,
            "source": source,
            "as_of": stamp,
            "day_pct": day_pct,
            "day_as_of": day_as_of,
            "day_source": day_source,
        }
    return result
