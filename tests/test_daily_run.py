"""Daily automation: reading PuntingForm's track rating and rail, and the safety rules."""
from pathlib import Path

import pytest

import daily_run as dr


@pytest.mark.parametrize('text_value, number, surface, expected', [
    ('Good 4', None, None, 'good'),
    (None, 3, None, 'good'),
    ('Soft 5', 5, None, 'soft'),
    ('Soft 7', None, None, 'soft'),
    ('Heavy 8', 8, None, 'heavy'),
    ('Firm 2', None, None, 'firm'),
    ('Synthetic', None, None, 'synthetic'),
    ('Good 4', 4, 'Polytrack', 'synthetic'),
    ('', None, None, None),
])
def test_rating_word(text_value, number, surface, expected):
    assert dr.rating_word(text_value, number, surface) == expected


@pytest.mark.parametrize('value, expected', [
    ('True', 0), ('true position entire circuit', 0), ('+3m', 3), ('Out 6m entire circuit', 6),
    (4, 4), ('', None), (None, None), ('n/a', None), ('TBC', None), ('3', 3), ('3m Entire', 3),
    # Part-circuit rails, as PuntingForm wrote them (logs, 5-11 Dec 2026): the biggest offset counts.
    ('+3m 900m-W/Post, True Remainder ', 3),                                   # Wagga
    ('+3m from 1100m to 450m, True Remainder', 3),                             # Hawkesbury
    ('+3m W/Post - 400m, +3m 1300 & 1600m Chutes, True Remainder', 3),         # Strathalbyn
    ('+2m 600m - 300m, True Remainder', 2),                                    # Dalby
    ('+3m 800m-350m; True Remainder', 3),                                      # Warren
    ('+8m 1000m-380m, +6m Remainder', 8),                                      # Canberra
    ('Out 8m 1700m - 800m, Out 10m Remainder', 10),                            # Geelong
    # Distances are not offsets.
    ('+12m Entire. Sectional 616m', 12),                                       # Morphettville
    ('True Entire Circuit', 0), ('+11m Entire', 11), ('+ 4m Entire', 4), ('Out 1m Entire Circuit', 1),
])
def test_rail_metres(value, expected):
    assert dr.rail_metres(value) == expected


def test_resolve_uses_conditions_when_complete(monkeypatch):
    monkeypatch.setattr(dr, 'expected_from_form', lambda *a: pytest.fail('should not need the fallback'))
    assert dr.resolve_conditions({'trackCondition': 'Soft 6', 'rail': '+2m'}, 'k', 1) == ('soft', 2, 'conditions')


def test_resolve_falls_back_to_expected_then_default(monkeypatch):
    monkeypatch.setattr(dr, 'expected_from_form', lambda *a: ('good', 3))
    assert dr.resolve_conditions(None, 'k', 1) == ('good', 3, 'expected')
    monkeypatch.setattr(dr, 'expected_from_form', lambda *a: (None, None))
    assert dr.resolve_conditions({'trackCondition': 'Heavy 9'}, 'k', 1) == ('heavy', 0, 'default')


def test_resolve_uses_last_known_rating_before_guessing_good(monkeypatch):
    from datetime import date
    monkeypatch.setattr(dr, 'expected_from_form', lambda *a: (None, 3))
    monkeypatch.setattr(dr, 'last_known_rating', lambda track, day: 'soft' if track == 'Cranbourne' else None)
    day = date(2026, 12, 11)
    assert dr.resolve_conditions(None, 'k', 1, 'Cranbourne', day) == ('soft', 3, 'last_known')
    assert dr.resolve_conditions(None, 'k', 1, 'Esperance', day) == ('good', 3, 'default')
    # A rating from the feed still wins over the last known one.
    assert dr.resolve_conditions({'trackCondition': 'Heavy 9'}, 'k', 1, 'Cranbourne', day) == ('heavy', 3, 'expected')


def test_last_known_rating_reads_the_track_this_past_week():
    import os
    from datetime import date
    os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
    import app as appmod
    from models import db, User, Meeting, Race
    with appmod.app.app_context():
        db.create_all()
        try:
            user = User(username='lk', email='lk@example.com', password_hash='x')
            db.session.add(user)
            db.session.flush()

            def meeting(day, track, *ratings):
                m = Meeting(user_id=user.id, meeting_name=f'{day:%y%m%d}_{track}', date=day, puntingform_id=track)
                db.session.add(m)
                db.session.flush()
                for n, rating in enumerate(ratings, 1):
                    db.session.add(Race(meeting_id=m.id, race_number=n, track_condition=rating))

            meeting(date(2026, 12, 1), 'Kyneton', 'heavy')                 # too old
            meeting(date(2026, 12, 8), 'Kyneton', 'good', 'soft')          # last race was soft
            meeting(date(2026, 12, 10), 'Ballarat', 'good')                # another track
            meeting(date(2026, 12, 9), 'Cranbourne', 'synthetic')          # other surface: skipped
            meeting(date(2026, 12, 11), 'Kyneton', 'firm')                 # today itself: not used
            db.session.commit()

            today = date(2026, 12, 11)
            assert dr.last_known_rating('Kyneton', today) == 'soft'
            assert dr.last_known_rating('Cranbourne', today) is None
            assert dr.last_known_rating('Sale', today) is None
            assert dr.last_known_rating('Kyneton', today, days=2) is None
        finally:
            db.session.rollback()
            db.drop_all()


def test_conditions_lookup_by_id_then_track():
    item = {'meetingId': 77, 'track': 'Flemington'}
    table = {'77': item, 'track:flemington': item}
    assert dr.conditions_for(table, 77, 'x') is item
    assert dr.conditions_for(table, 1, 'FLEMINGTON ') is item
    assert dr.conditions_for(table, 1, 'Randwick') is None


def test_abandoned_flag_reads_pf_spelling():
    assert dr.is_abandoned({'abandonded': True}) and dr.is_abandoned({'abandoned': 'true'})
    assert not dr.is_abandoned({'abandonded': False}) and not dr.is_abandoned(None)


def test_scratch_signature_changes_only_when_scratchings_change():
    v1 = lambda data, track: (set(data.get(track, [])), [], True)
    v2 = lambda items, track: (set(), [])
    a = dr.scratch_signature({'Scone': [(1, 3)]}, [], 'Scone', v1, v2)
    assert a == dr.scratch_signature({'Scone': [(1, 3)]}, [], 'Scone', v1, v2)
    assert a != dr.scratch_signature({'Scone': [(1, 3), (2, 5)]}, [], 'Scone', v1, v2)


def test_alert_without_chat_id_only_logs(monkeypatch):
    monkeypatch.delenv('TELEGRAM_ADMIN_CHAT_ID', raising=False)
    assert dr.alert('test') is False


def test_import_button_and_automation_share_one_import_function():
    source = Path('app.py').read_text()
    route = source[source.index('def api_import_meeting'):source.index('def import_meeting_from_pf')]
    assert 'import_meeting_from_pf(' in route
    core = source[source.index('def import_meeting_from_pf'):source.index('@app.route("/import-from-api")')]
    for web_only in ('request.', 'jsonify(', 'current_user'):
        assert web_only not in core


def test_rescore_uses_rating_of_races_still_to_run():
    source = Path('app.py').read_text()
    impl = source[source.index('def _update_scratchings_impl'):]
    impl = impl[:impl.index('\ndef ', 10)]
    assert 'all_races[0].track_condition if all_races else \'good\'' not in impl
    assert 'open_races' in impl


class _Resp:
    def __init__(self, ok, status, payload):
        self.ok, self.status_code, self._payload, self.text = ok, status, payload, str(payload)

    def json(self):
        return self._payload


def test_alert_logs_telegram_refusal_without_leaking_token(monkeypatch, caplog):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:SECRET')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '42')
    monkeypatch.setattr(dr.requests, 'post', lambda *a, **k: _Resp(False, 401, {'description': 'Unauthorized'}))
    with caplog.at_level('INFO'):
        assert dr.alert('hello') is False
    assert 'Unauthorized' in caplog.text and 'SECRET' not in caplog.text


def test_alert_reports_unresolved_reference(monkeypatch, caplog):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '${{www.theformanalyst.com.TELEGRAM_BOT_TOKEN}}')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '42')
    assert dr.alert('hello') is False
    assert 'no usable TELEGRAM_BOT_TOKEN' in caplog.text


def test_alert_network_error_does_not_log_url(monkeypatch, caplog):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:SECRET')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '42')

    def boom(*a, **k):
        raise ConnectionError('https://api.telegram.org/bot123:SECRET/sendMessage')
    monkeypatch.setattr(dr.requests, 'post', boom)
    assert dr.alert('hello') is False
    assert 'SECRET' not in caplog.text


def test_each_pass_reprices_scored_meetings_with_races_to_run():
    source = Path('daily_run.py').read_text()
    body = source[source.index('def run_pass('):]
    assert "elif needs_ml(db, races_to_run):\n                score_ml(db, meeting, summary)\n" in body
    assert "            else:\n                reprice_ml(db, meeting)" in body


def test_a_market_using_champion_is_rescored_not_repriced():
    """A blended or market-offset champion's saved probability is only as good
    as the prices when it was scored, so each pass re-scores it."""
    source = Path('daily_run.py').read_text()
    body = source[source.index('def run_pass('):]
    assert "rescore_for_market = market_rescore_enabled() and champion_uses_market()" in body
    assert "elif rescore_for_market:" in body
    branch = body[body.index("elif rescore_for_market:"):body.index("reprice_ml(db, meeting)")]
    assert "score_ml(db, meeting, summary)" in branch


def test_market_rescore_can_be_switched_off(monkeypatch):
    monkeypatch.setenv('DAILY_RUN_RESCORE_MARKET_MODELS', '0')
    assert dr.market_rescore_enabled() is False
    monkeypatch.setenv('DAILY_RUN_RESCORE_MARKET_MODELS', '1')
    assert dr.market_rescore_enabled() is True


def test_reprice_failure_is_logged_not_raised(monkeypatch, caplog):
    import sys
    import types
    fake = types.ModuleType('ml_shadow_routes')
    fake._reprice_meeting_market = lambda db, meeting_id: (0, 'no live market')
    monkeypatch.setitem(sys.modules, 'ml_shadow_routes', fake)
    meeting = types.SimpleNamespace(id=7, meeting_name='261017_Flemington')
    with caplog.at_level('WARNING'):
        dr.reprice_ml(None, meeting)
    assert 'ML re-price failed for 261017_Flemington: no live market' in caplog.text


def test_route_recording_failure_is_logged_not_raised(monkeypatch, caplog):
    import sys
    import types

    def boom(races):
        raise RuntimeError('db gone')
    fake_app = types.ModuleType('app')
    fake_app.record_best_bet_routes = boom
    monkeypatch.setitem(sys.modules, 'app', fake_app)
    rolled_back = []
    db = types.SimpleNamespace(session=types.SimpleNamespace(
        commit=lambda: None, rollback=lambda: rolled_back.append(True)))
    with caplog.at_level('ERROR'):
        dr.record_routes(db, [])
    assert rolled_back == [True]
    assert 'Recording Best Bets routes failed' in caplog.text


def test_only_meetings_with_a_ladbrokes_market_are_imported(monkeypatch):
    import ladbrokes
    monkeypatch.setattr(ladbrokes, 'fetch_todays_meetings',
                        lambda d: [{'name': 'Randwick'}, {'name': 'Wagga'}, {'name': 'Gold Coast'}])
    tracks = dr.fetch_bookie_tracks('2026-10-17')
    assert dr.offered_by_bookie('Randwick', tracks)
    assert dr.offered_by_bookie('Wagga', tracks)
    assert not dr.offered_by_bookie('Stanthorpe', tracks)
    assert not dr.offered_by_bookie('Yea', tracks)
    assert not dr.offered_by_bookie('Wondai', tracks)


def test_no_ladbrokes_list_means_wait_not_import_everything(monkeypatch):
    import ladbrokes
    monkeypatch.setattr(ladbrokes, 'fetch_todays_meetings', lambda d: [])
    assert dr.fetch_bookie_tracks('2026-10-17') is None
    body = Path('daily_run.py').read_text().split('def run_pass(')[1]
    assert body.index('if bookie_tracks is None') < body.index('import_meeting_from_pf(')
    assert body.index('offered_by_bookie(track, bookie_tracks)') < body.index('import_meeting_from_pf(')
