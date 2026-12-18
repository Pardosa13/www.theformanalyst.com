"""Closing price logging for tracked AFL picks (afl_db.record_closing_prices)."""

import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import afl_db  # noqa: E402

NOW = datetime(2026, 7, 4, 6, 0, 0)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE afl_model_selections (
                id INTEGER PRIMARY KEY, event_id TEXT, commence_time TIMESTAMP,
                player_name TEXT, market TEXT, line_type TEXT, line FLOAT,
                odds FLOAT, bookmaker TEXT, result TEXT DEFAULT 'pending',
                close_odds FLOAT, close_best_odds FLOAT, close_at TIMESTAMP
            )
        """))
        rows = [
            # id, event, starts, result
            (1, "ev1", NOW + timedelta(hours=2), "pending"),   # not started
            (2, "ev2", NOW - timedelta(hours=1), "pending"),   # already started
            (3, "ev1", NOW + timedelta(hours=2), "win"),       # already settled
        ]
        for rid, ev, start, res in rows:
            conn.execute(text("""
                INSERT INTO afl_model_selections
                (id, event_id, commence_time, player_name, market, line_type, line,
                 odds, bookmaker, result)
                VALUES (:id, :ev, :start, 'Nick Daicos', 'player_disposals', 'Over',
                        29.5, 1.90, 'Sportsbet', :res)
            """), {"id": rid, "ev": ev, "start": start, "res": res})
    return types.SimpleNamespace(engine=engine, text=text)


def _prop(event, book, odds, **kw):
    row = {
        "event_id": event, "bookmaker": book, "market": "player_disposals",
        "player_name": "Nick  Daicos", "line_type": "Over", "line": 29.5, "odds": odds,
    }
    row.update(kw)
    return row


def _row(db, rid):
    with db.engine.connect() as conn:
        return dict(conn.execute(
            text("SELECT * FROM afl_model_selections WHERE id = :id"), {"id": rid}
        ).mappings().one())


def test_records_same_book_and_best_price_before_start(db):
    props = [_prop("ev1", "Sportsbet", 1.75), _prop("ev1", "TAB", 1.80),
             _prop("ev2", "Sportsbet", 1.50)]
    assert afl_db.record_closing_prices(db, props, now=NOW) == 1
    row = _row(db, 1)
    assert row["close_odds"] == 1.75
    assert row["close_best_odds"] == 1.80
    assert row["close_at"] is not None


def test_started_and_settled_picks_are_never_touched(db):
    afl_db.record_closing_prices(db, [_prop("ev1", "Sportsbet", 1.75),
                                      _prop("ev2", "Sportsbet", 1.50)], now=NOW)
    assert _row(db, 2)["close_odds"] is None
    assert _row(db, 3)["close_odds"] is None


def test_later_fetch_overwrites_and_missing_book_keeps_old_price(db):
    afl_db.record_closing_prices(db, [_prop("ev1", "Sportsbet", 1.75)], now=NOW)
    later = NOW + timedelta(hours=1)
    afl_db.record_closing_prices(db, [_prop("ev1", "TAB", 1.70)], now=later)
    row = _row(db, 1)
    assert row["close_odds"] == 1.75      # Sportsbet not in the later fetch
    assert row["close_best_odds"] == 1.70


def test_other_lines_and_sides_do_not_match(db):
    props = [_prop("ev1", "Sportsbet", 1.40, line=24.5),
             _prop("ev1", "Sportsbet", 2.10, line_type="Under")]
    assert afl_db.record_closing_prices(db, props, now=NOW) == 0


def test_closing_metrics_count_price_gain():
    import afl_routes
    m = afl_routes._calc_closing_metrics([
        {"odds": 2.0, "close_odds": 1.8},                          # beat it
        {"odds": 1.9, "close_odds": None, "close_best_odds": 2.0}, # worse, best fallback
        {"odds": 1.9},                                             # no close seen
    ])
    assert m["close_bets"] == 2
    assert m["beat_close"] == 1
    assert m["avg_close_gain_pct"] == pytest.approx(((2 / 1.8 - 1) + (1.9 / 2 - 1)) / 2 * 100, abs=0.01)
