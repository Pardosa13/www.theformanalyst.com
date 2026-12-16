"""Tote dividends from Ladbrokes: parsing, matching our races, saving once."""
from datetime import date

import pytest
from sqlalchemy import create_engine, text

import exotic_dividends as ed

TRIFECTA = {'product_name': 'Trifecta', 'tote': 'VIC', 'status': 'Final', 'dividend': 846.5,
            'pool_size': 30305, 'jackpot_size': 0,
            'positions': [{'runner_number': 11, 'position': 3}, {'runner_number': 12, 'position': 1},
                          {'runner_number': 7, 'position': 2}]}


def test_parse_keeps_final_only_and_orders_runners():
    interim = dict(TRIFECTA, status='Interim', tote='NSW')
    rows = ed.parse_dividends([TRIFECTA, interim, TRIFECTA, {'status': 'Final'}])
    assert rows == [{'product': 'Trifecta', 'tote': 'VIC', 'runners': '12-7-11', 'dividend': 846.5,
                     'pool_size': 30305.0, 'jackpot_size': 0.0, 'status': 'Final'}]


def test_pick_meeting_prefers_exact_name():
    meetings = [{'name': 'Sandown Hillside'}, {'name': 'Sandown'}]
    assert ed.pick_meeting(meetings, 'Sandown')['name'] == 'Sandown'
    assert ed.pick_meeting(meetings, 'Sandown-Hillside')['name'] == 'Sandown Hillside'
    assert ed.pick_meeting(meetings, 'Flemington') is None


@pytest.fixture
def engine():
    from models import db
    eng = create_engine('sqlite://')
    db.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO meetings (id, user_id, meeting_name, date, track, uploaded_at) "
                          "VALUES (1, 1, '261215_Terang', '2026-12-15', 'Terang', '2026-12-15')"))
        for race_id, no in ((10, 1), (11, 2)):
            conn.execute(text("INSERT INTO races (id, meeting_id, race_number) VALUES (:i, 1, :n)"),
                         {'i': race_id, 'n': no})
            conn.execute(text("INSERT INTO horses (id, race_id, horse_name) VALUES (:i, :r, 'X')"),
                         {'i': race_id * 10, 'r': race_id})
        # Only race 1 has a result yet.
        conn.execute(text("INSERT INTO results (horse_id, finish_position) VALUES (100, 1)"))
    return eng


def _rows(eng):
    with eng.connect() as conn:
        return conn.execute(text("SELECT race_id, product, runners, source FROM race_dividends")).all()


def test_live_saves_final_dividends_once(engine):
    calls = []

    def meetings(day):
        assert day == '2026-12-15'
        return [{'name': 'Terang', 'races': [{'race_number': 1, 'id': 'ev1'}, {'race_number': 2, 'id': 'ev2'}]}]

    def event(uuid):
        calls.append(uuid)
        return {'dividends': [TRIFECTA]}

    s = ed.save_live(engine, today=date(2026, 12, 16), fetch_meetings=meetings, fetch_event=event)
    assert s['saved_races'] == 1 and calls == ['ev1']  # race 2 has no result yet
    assert _rows(engine) == [(10, 'Trifecta', '12-7-11', 'live')]
    ed.save_live(engine, today=date(2026, 12, 16), fetch_meetings=meetings, fetch_event=event)
    assert calls == ['ev1']  # already saved: not fetched again


def test_live_retries_race_that_is_not_final(engine):
    meetings = lambda day: [{'name': 'Terang', 'races': [{'race_number': 1, 'id': 'ev1'}]}]
    s = ed.save_live(engine, today=date(2026, 12, 16), fetch_meetings=meetings,
                     fetch_event=lambda u: {'dividends': [dict(TRIFECTA, status='Interim')]})
    assert s['not_final'] == 1 and _rows(engine) == []


def test_live_ignores_races_older_than_window(engine):
    s = ed.save_live(engine, days=3, today=date(2026, 12, 30), fetch_meetings=lambda d: [], fetch_event=lambda u: {})
    assert s['checked'] == 0


def test_backfill_matches_by_date_venue_and_race(engine):
    saved = [{'date': '2026-12-15', 'meeting_name': 'Terang', 'race_number': 1, 'event_id': 'ev1',
              'dividends': [TRIFECTA]},
             {'date': '2026-12-15', 'meeting_name': 'Bendigo', 'race_number': 1, 'event_id': 'x',
              'dividends': [TRIFECTA]}]
    s = ed.save_backfill(engine, saved)
    assert s == {'saved_races': 1, 'rows': 1}
    assert _rows(engine) == [(10, 'Trifecta', '12-7-11', 'backfill')]
    assert ed.save_backfill(engine, saved) == {'saved_races': 0, 'rows': 0}


def test_backfill_files_load():
    races = ed.load_backfill()
    assert races, 'the December 2026 backfill file should be in data/'
    assert all({'date', 'meeting_name', 'race_number', 'dividends'} <= set(r) for r in races)
