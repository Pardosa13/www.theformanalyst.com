"""First starters: horses Ladbrokes has that our PuntingForm-built card does not."""
from datetime import datetime
from types import SimpleNamespace

import pytest

import app as appmod
import first_starters
import ml_predict
import odds_ingest
from conftest import session_id_for
from models import Horse, Meeting, Prediction, Race, UnratedRunner, User, db


def _runner(name, win, number, **extra):
    return dict({'name': name, 'win': win, 'place': None, 'runner_number': number, 'last_starts': '4x21'}, **extra)


def _payload(*runners, status='Open'):
    return {'status': status, 'odds': {appmod.normalize_runner_name(r['name']): r for r in runners}}


NEW = _runner('Miles High', 2.9, 1, last_starts='', barrier=6, weight='57.5', jockey='A Rider',
              trainer='B Trainer', breeding='3 g SIRE-DAM')
OURS = [{'name': 'Alpha', 'tab': 2}, {'name': 'Beta', 'tab': 3}]
RACE = _payload(NEW, _runner('Alpha', 3.5, 2), _runner('Beta', 5.0, 3))


@pytest.fixture
def site():
    with appmod.app.app_context():
        db.create_all()
        try:
            user = User(username='fs', email='fs@example.com', password_hash='x', is_admin=True)
            db.session.add(user)
            db.session.flush()
            meeting = Meeting(user_id=user.id, meeting_name='261223_Ipswich', date=datetime(2026, 12, 23).date())
            db.session.add(meeting)
            db.session.flush()
            race = Race(meeting_id=meeting.id, race_number=2, race_class='Maiden')
            db.session.add(race)
            db.session.flush()
            for name, tab, score, chance in (('Alpha', 2, 90, 0.6), ('Beta', 3, 70, 0.4)):
                horse = Horse(race_id=race.id, horse_name=name, csv_data={'horse number': str(tab)})
                db.session.add(horse)
                db.session.flush()
                db.session.add(Prediction(horse_id=horse.id, score=score, ml_score=score, ml_win_probability=chance,
                                          predicted_odds='$2.00', win_probability='50.0%'))
            db.session.commit()
            yield user, meeting, race
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()


def test_only_runners_we_do_not_have_are_returned_with_the_markets_chance():
    rows = first_starters.unrated_from_payload(RACE, OURS)
    assert [r['horse_name'] for r in rows] == ['Miles High']
    row = rows[0]
    assert row['first_starter'] and row['price'] == 2.9 and row['barrier'] == 6 and row['weight'] == 57.5
    assert 0.35 < row['market_chance'] < 0.45      # 1/2.9 with the bookmaker's margin taken out
    assert first_starters.share(rows) == pytest.approx(row['market_chance'])


def test_scratched_runners_and_horses_with_starts_are_not_first_starters():
    gone = dict(NEW, is_scratched=True)
    assert first_starters.unrated_from_payload(_payload(gone, _runner('Alpha', 3.5, 2)), OURS) == []
    raced = first_starters.unrated_from_payload(_payload(dict(NEW, last_starts='x3'), _runner('Alpha', 3.5, 2)), OURS)
    assert raced[0]['first_starter'] is False


def test_our_horse_under_a_slightly_different_name_is_not_a_first_starter():
    rows = first_starters.unrated_from_payload(_payload(_runner("Alpha's Boy (NZ)", 3.5, 2)),
                                               [{'name': 'Alphas Boy', 'tab': 2}])
    assert rows == []


def test_saving_follows_the_market_and_keeps_the_last_view_once_it_closes(site):
    _user, _meeting, race = site
    now = datetime(2026, 12, 23, 3, 0)
    first_starters.save(db.engine, race.id, RACE, OURS, now)
    first_starters.save(db.engine, race.id, RACE, OURS, now)
    assert UnratedRunner.query.count() == 1        # replaced, never doubled
    assert first_starters.save(db.engine, race.id, dict(RACE, status='Final'), OURS, now) is None
    assert first_starters.save(db.engine, race.id, {'status': 'error', 'odds': {}}, OURS, now) is None
    assert UnratedRunner.query.count() == 1
    scratched = _payload(dict(NEW, is_scratched=True), _runner('Alpha', 3.5, 2))
    assert first_starters.save(db.engine, race.id, scratched, OURS, now) == 0
    assert UnratedRunner.query.count() == 0


def test_an_unraced_favourite_stops_the_second_favourite_being_called_the_favourite():
    horses = [SimpleNamespace(id=1, horse_name='Alpha', is_scratched=False, csv_data=None),
              SimpleNamespace(id=2, horse_name='Beta', is_scratched=False, csv_data=None)]
    market, state = appmod._rank_active_ladbrokes_market(RACE, horses)
    assert state['available'] and [r['horse_name'] for r in state['unrated']] == ['Miles High']
    assert market[1]['market_rank'] == 2 and not market[1]['is_favourite']
    # Without the unraced horse, Alpha is the favourite as before.
    market, _state = appmod._rank_active_ladbrokes_market(
        _payload(_runner('Alpha', 3.5, 2), _runner('Beta', 5.0, 3)), horses)
    assert market[1]['is_favourite']


def test_both_race_pages_show_the_first_starter_and_shrink_the_others(site):
    user, meeting, race = site
    first_starters.save(db.engine, race.id, RACE, OURS, datetime(2026, 12, 23, 3, 0))
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = session_id_for(user.id)
        session['_fresh'] = True
    market = UnratedRunner.query.one().market_chance
    chance = market ** 0.9 * 0.12 ** 0.1          # mostly the price, part the starting chance
    assert chance < market
    for path in (f'/meeting/{meeting.id}', f'/ml-meeting/{meeting.id}'):
        html = client.get(path, base_url='https://localhost').get_data(as_text=True)
        assert 'Miles High' in html and 'FIRST STARTER' in html and 'mostly from its price' in html, path
        assert '1 runner with no past runs to rate' in html and 'PFAI: ' not in html
    results = appmod.get_meeting_results(meeting.id)['races'][0]
    assert [h['horse_name'] for h in results['horses']] == ['Alpha', 'Beta']     # never mixed in with rated runners
    assert results['horses'][0]['win_probability'] == f'{50 * (1 - chance):.1f}%'
    assert results['horses'][0]['odds'] == f'${2 / (1 - chance):.2f}'
    # What is stored does not change.
    assert Prediction.query.first().ml_win_probability == 0.6


def test_value_edges_use_the_whole_field(site, monkeypatch):
    _user, meeting, race = site
    ids = {h.horse_name: h.id for h in race.horses}
    monkeypatch.setattr(ml_predict, '_load_latest_live_odds_for_meeting', lambda races, session: {
        ids['Alpha']: {'odds': 3.5, 'captured_at': None}, ids['Beta']: {'odds': 5.0, 'captured_at': None}})
    monkeypatch.setattr(ml_predict, 'champion_depends_on_market', lambda session: False)
    before, _ = ml_predict.compute_live_market_edges_for_meeting(meeting.id, db.session)
    first_starters.save(db.engine, race.id, RACE, OURS, datetime(2026, 12, 23, 3, 0))
    after, _ = ml_predict.compute_live_market_edges_for_meeting(meeting.id, db.session)
    chance = UnratedRunner.query.one().market_chance
    alpha_before, alpha = before[ids['Alpha']], after[ids['Alpha']]
    assert alpha_before['ml_fair_probability_pct'] == 60.0
    assert alpha['ml_fair_probability_pct'] == pytest.approx(60 * (1 - chance), abs=0.01)
    # Our two runners and the first starter make one 100% market.
    total = sum(e['market_implied_probability_pct'] for e in after.values()) + chance * 100
    assert total == pytest.approx(100, abs=0.05)


def test_a_missing_table_never_stops_a_race_being_priced(site):
    _user, _meeting, race = site
    UnratedRunner.__table__.drop(bind=db.engine)
    assert first_starters.for_races(db.session, [race.id]) == {}
    assert Race.query.count() == 1      # the session still works


def test_the_odds_job_saves_first_starters_and_survives_a_failure(site, monkeypatch):
    _user, _meeting, race = site
    from runner_names import FieldMatcher
    known = {'race_id': race.id, 'race_number': 2, 'track': 'Ipswich', 'runners': {}, 'field': FieldMatcher(OURS)}
    monkeypatch.setattr(odds_ingest, 'load_upcoming_races', lambda engine, day: [known])
    monkeypatch.setattr(odds_ingest, 'match_race_info', lambda *a: {'uuid': 'u'})
    monkeypatch.setattr(odds_ingest, 'fetch_race_odds', lambda uuid: RACE)
    monkeypatch.setattr(odds_ingest, 'store_snapshots', lambda engine, rows: len(rows))
    monkeypatch.setattr(odds_ingest, 'snapshot_rows_for_race', lambda *a: ([1, 2], []))
    day = datetime(2026, 12, 23).date()
    assert odds_ingest.run_once(db.engine, day)['unrated_saved'] == 1

    def broken(*args):
        raise RuntimeError('no table')
    monkeypatch.setattr(first_starters, 'save', broken)
    assert odds_ingest.run_once(db.engine, day)['rows_stored'] == 2     # prices still stored


def test_shown_prices_shrink():
    assert first_starters.shrink_shown('$2.50', '40.0%', 0.8) == ('$3.12', '32.0%')
    assert first_starters.shrink_shown('', '', 0.8) == ('', '')
    assert first_starters.shrink_shown('$2.50', '40.0%', 1.0) == ('$2.50', '40.0%')


def test_best_bets_are_held_back_when_first_starters_hold_too_much_of_the_market(site):
    _user, meeting, race = site
    prediction = race.horses[0].prediction
    key = appmod.best_bet_rules.ALL_RULES[0].key
    prediction.best_bet_routes = key
    db.session.commit()
    assert appmod.best_bets_hold_back_share(race, RACE) > 0.30
    assert appmod.live_best_bet_picks(meeting, race, {}, RACE) == []
    assert not prediction.best_bet_routes         # a pick saved earlier comes off
    outsider = _payload(dict(NEW, win=21.0), _runner('Alpha', 1.9, 2), _runner('Beta', 2.2, 3))
    assert appmod.best_bets_hold_back_share(race, outsider) is None


def test_first_starters_sit_where_their_win_chance_puts_them(site):
    user, meeting, race = site
    # Miles High is well above both, Longshot well below both.
    field = _payload(_runner('Miles High', 1.6, 1, last_starts=''), _runner('Alpha', 3.5, 2), _runner('Beta', 5.0, 3),
                     _runner('Longshot', 51.0, 4, last_starts=''))
    first_starters.save(db.engine, race.id, field, OURS, datetime(2026, 12, 23, 3, 0))
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = session_id_for(user.id)
        session['_fresh'] = True
    for path in (f'/meeting/{meeting.id}', f'/ml-meeting/{meeting.id}'):
        html = client.get(path, base_url='https://localhost').get_data(as_text=True)
        for marker in ('horse-name-label">', 'pg-horse">'):      # the page, then the printed guide
            order = sorted(('Miles High', 'Alpha', 'Beta', 'Longshot'), key=lambda n: html.index(marker + n))
            assert order == ['Miles High', 'Alpha', 'Beta', 'Longshot'], (path, marker)
            assert all(html.count(marker + n) == 1 for n in order), (path, marker)


def test_placing_skips_runners_with_no_chance_shown():
    rated = [{'horse_id': 1, 'p': '30.0%', 's': 100.0}, {'horse_id': 2, 'p': '', 's': 60.0},
             {'horse_id': 3, 'p': '10.0%', 's': 20.0}]
    runners = [{'chance': c} for c in (0.4, 0.2, 0.05, None)]
    first_starters.place_in_order(runners, rated, 'p', 's')
    assert [r['before'] for r in runners] == [1, 3, None, None]
    # The score a rated runner with that chance would have, never outside the race's own scale.
    assert [r['est_score'] for r in runners] == pytest.approx([100.0, 60.0, 20.0, 20.0])


def test_the_starting_chance_follows_the_field_size_and_the_price_mostly_replaces_it():
    for rated, chance in ((7, 0.12), (8, 0.09), (10, 0.09), (11, 0.06)):
        runner = {'market_chance': None}
        assert first_starters.set_chances([runner], rated) == pytest.approx(chance)
        assert runner['chance'] == pytest.approx(chance)
    fancied, outsider = {'market_chance': 0.4}, {'market_chance': 0.005}
    first_starters.set_chances([fancied, outsider], 10)
    assert 0.3 < fancied['chance'] < 0.4 and 0.005 < outsider['chance'] < 0.01
    # Nobody rated: they share 100%. A crowd of them never leaves the rated runners nothing.
    assert first_starters.set_chances([{'market_chance': None} for _ in range(4)], 0) == pytest.approx(1.0)
    assert first_starters.set_chances([{'market_chance': 0.33} for _ in range(3)], 1) <= first_starters.MAX_SHARE
    assert first_starters.set_chances([], 5) == 0.0


def test_the_estimate_does_not_touch_value_edge_or_stakes(site):
    _user, meeting, race = site
    first_starters.save(db.engine, race.id, RACE, OURS, datetime(2026, 12, 23, 3, 0))
    shown = appmod.get_meeting_results(meeting.id)['races'][0]
    assert shown['unrated_share'] == pytest.approx(UnratedRunner.query.one().market_chance)
    assert shown['unrated_shown'] != pytest.approx(shown['unrated_share'])


# ── PuntingForm's field list, before Ladbrokes is read ───────────────────────

MORNING = datetime(2026, 12, 23, 0, 0)


def _pf_runner(name, tab, starts=0, **extra):
    return dict({'name': name, 'tabNo': tab, 'careerStarts': starts, 'barrier': tab, 'weight': 55.5, 'age': 2,
                 'sex': 'Filly', 'sire': 'SIRE', 'dam': 'DAM', 'jockey': {'fullName': 'A Rider'},
                 'trainer': {'fullName': 'B Trainer'}}, **extra)


def _pf_race(number, *runners, start='2026-12-23T05:00:00Z'):
    return {'number': number, 'distance': 1000, 'raceClass': '2YO Maiden', 'startTimeUTC': start,
            'runners': list(runners)}


RACE_2 = _pf_race(2, _pf_runner('Miles High', 1), _pf_runner('Alpha', 2, 4), _pf_runner('Beta', 3, 6))
ALL_NEW = _pf_race(5, _pf_runner('Newbie One', 1), _pf_runner('Newbie Two', 2), _pf_runner('Out Today', 3))


def _add(meeting, *races, **kwargs):
    out = first_starters.add_from_fields(db, meeting, races, now=MORNING, **kwargs)
    db.session.commit()
    return out


def test_first_starters_show_from_the_puntingform_field_before_any_price(site):
    _user, meeting, race = site
    assert _add(meeting, RACE_2) == (0, 1)
    assert _add(meeting, RACE_2) == (0, 1)          # every pass rewrites, never doubles
    row = UnratedRunner.query.one()
    assert (row.horse_name, row.first_starter, row.price, row.market_chance) == ('Miles High', True, None, None)
    assert (row.jockey, row.trainer, row.breeding) == ('A Rider', 'B Trainer', '2 Filly SIRE-DAM')
    # No price yet: the starting chance for a field of 3, and the others make room for it.
    shown = appmod.get_meeting_results(meeting.id)['races'][0]
    assert shown['unrated'][0]['chance'] == 0.12 and shown['unrated_share'] == 0.0
    assert shown['horses'][0]['odds'] == f'${2 / 0.88:.2f}'


def test_a_race_of_only_first_starters_is_added_shown_and_never_scored(site):
    user, meeting, _race = site
    assert _add(meeting, RACE_2, ALL_NEW, scratched={(5, 3)}, track_condition='good') == (1, 3)
    race = Race.query.filter_by(race_number=5).one()
    assert race.horses == [] and race.distance == '1000' and race.start_time_utc == datetime(2026, 12, 23, 5, 0)
    assert _add(meeting, ALL_NEW, scratched={(5, 3)}) == (0, 2)      # not added twice

    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = session_id_for(user.id)
        session['_fresh'] = True
    for path in (f'/meeting/{meeting.id}', f'/ml-meeting/{meeting.id}'):
        response = client.get(path, base_url='https://localhost')
        html = response.get_data(as_text=True)
        assert response.status_code == 200 and 'Newbie One' in html and 'Newbie Two' in html
        assert 'Every horse in this race is having its first start' in html and 'Out Today' not in html
        assert html.count('first starter average') == 3 and '50.0%' in html      # race 5's two share 100%

    # Then Ladbrokes prices it: chances add to 100%, and Best Bets has nothing to pick.
    market = _payload(_runner('Newbie One', 1.8, 1, last_starts=''), _runner('Newbie Two', 2.1, 2, last_starts=''))
    first_starters.save(db.engine, race.id, market, [], MORNING)
    chances = [r.market_chance for r in UnratedRunner.query.filter_by(race_id=race.id)]
    assert sum(chances) == pytest.approx(1.0)
    assert appmod.live_best_bet_picks(meeting, race, {}, market) == []
    # From here PuntingForm leaves the race alone.
    assert _add(meeting, ALL_NEW) == (0, 0)
    assert UnratedRunner.query.filter_by(race_id=race.id, price=None).count() == 0


def test_only_true_first_starter_races_still_to_run_are_added(site):
    _user, meeting, _race = site
    raced = _pf_race(6, _pf_runner('Newbie One', 1), _pf_runner('Old Hand', 2, 12))
    started = dict(ALL_NEW, number=1, startTimeUTC='2026-12-22T23:00:00Z')
    no_time = dict(ALL_NEW, number=7, startTimeUTC=None)
    assert _add(meeting, raced, started, no_time) == (0, 0)
    assert Race.query.count() == 1


def test_the_daily_run_carries_on_when_the_fields_feed_fails(site, monkeypatch):
    import daily_run
    _user, meeting, _race = site

    def broken(*args, **kwargs):
        raise RuntimeError('HTTP 500')
    monkeypatch.setattr(first_starters, 'fetch_fields', broken)
    daily_run.add_first_starters(db, meeting, '123', set())
    assert Race.query.count() == 1


def test_the_fields_feed_is_read_and_its_errors_never_show_the_key(monkeypatch):
    reply = SimpleNamespace(ok=True, status_code=200, json=lambda: {'payLoad': {'races': [ALL_NEW]}})
    monkeypatch.setattr(first_starters.requests, 'get', lambda *a, **k: reply)
    assert first_starters.fetch_fields('secret-key', 1) == [ALL_NEW]
    reply.ok, reply.status_code = False, 401
    with pytest.raises(RuntimeError) as error:
        first_starters.fetch_fields('secret-key', 1)
    assert 'secret-key' not in str(error.value)


def test_both_race_pages_carry_the_phone_layout(site):
    """On a phone each runner is a block with score, odds, Ladbrokes and win % together. The layout
    labels the cells by position, so the columns must stay in this order."""
    user, meeting, _race = site
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = session_id_for(user.id)
        session['_fresh'] = True
    for path in (f'/meeting/{meeting.id}', f'/ml-meeting/{meeting.id}'):
        page = client.get(path).get_data(as_text=True)
        assert 'class="runner-table"' in page and '.runner-table thead { display: none; }' in page
        head = page.split('class="runner-table"', 1)[1].split('</thead>', 1)[0]
        columns = ['Pos', 'Horse', 'Score', 'Assessed Odds', 'Ladbrokes Price', 'Win %']
        places = [head.index(name) for name in columns]
        assert places == sorted(places)


def test_the_whole_field_is_scored_on_one_scale():
    """Two first starters ahead of our top pick used to show 100, the same as the pick (24 Dec 2026)."""
    rated = [{'p': '18.4%', 'ml_score': 100.0}, {'p': '8.1%', 'ml_score': 40.0}, {'p': '', 'ml_score': 10.0}]
    runners = [{'chance': 0.381}, {'chance': 0.197}]
    first_starters.score_whole_field(runners, rated, 'p', 'shown')
    assert [r['est_score'] for r in runners] == pytest.approx([100.0, 100 * 11.6 / 30.0])
    assert [h['shown'] for h in rated[:2]] == pytest.approx([100 * 10.3 / 30.0, 0.0])
    assert rated[2]['shown'] is None
    assert [h['ml_score'] for h in rated] == [100.0, 40.0, 10.0]      # the real scores are not touched


def test_the_ml_page_never_ties_a_first_starter_with_a_horse_it_beats(site):
    user, meeting, race = site
    first_starters.save(db.engine, race.id, RACE, OURS, datetime(2026, 12, 23, 3, 0))
    for p, chance in zip(Prediction.query.order_by(Prediction.id), (0.51, 0.49)):
        p.ml_win_probability = chance               # so the first starter is clearly the best chance
    gone = Horse(race_id=race.id, horse_name='Gone', csv_data={'horse number': '4'}, is_scratched=True)
    db.session.add(gone)
    db.session.flush()
    db.session.add(Prediction(horse_id=gone.id, score=80, ml_score=83.5, ml_win_probability=0.5))
    db.session.commit()
    before = {p.id: (p.score, p.ml_score, p.ml_win_probability) for p in Prediction.query}
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = session_id_for(user.id)
        session['_fresh'] = True
    page = client.get(f'/ml-meeting/{meeting.id}').get_data(as_text=True)
    table = page.split('class="runner-table"', 1)[1].split('</table>', 1)[0]
    assert table.count('100.0') == 1 and table.index('Miles High') < table.index('100.0') < table.index('Alpha')
    assert '83.5' not in page                       # a scratched runner's score is on the old scale
    db.session.expire_all()
    assert {p.id: (p.score, p.ml_score, p.ml_win_probability) for p in Prediction.query} == before
