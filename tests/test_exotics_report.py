"""Exotics on ML and analyzer picks: the sums the ML Data and Data pages show."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from conftest import session_id_for

import exotics_report as er


def _race(rid, no, winner_order, day='2026-12-05'):
    """Seven runners. ML ranks 1,2,3... ; analyzer ranks 7,6,5...; SP favours 1,2,3..."""
    runners = []
    for tab in range(1, 8):
        fin = winner_order.index(tab) + 1 if tab in winner_order[:4] else 5
        runners.append({'tab': tab, 'fin': fin, 'sp': float(tab + 1), 'ml': 1 - tab / 10, 'score': float(tab)})
    return {'race_id': rid, 'meeting_id': 1, 'race_number': no, 'runners': runners, 'day': day, 'track': 'Test'}


def _meeting():
    races = {i: _race(i, i, [1, 2, 3, 4, 5, 6, 7]) for i in (1, 2, 3)}
    races[4] = _race(4, 4, [5, 1, 2, 3, 4, 6, 7], day='2026-12-06')
    divs = {1: {'Trifecta': {(1, 2, 3): 50.0}, 'Quinella': {(1, 2): 8.0}, 'Exacta': {(1, 2): 12.0}},
            4: {'Quadrella': {(1, 1, 1, 5): 2560.0}, 'Exacta': {(5, 1): 40.0}}}
    return races, divs


def test_ranking_needs_every_runner():
    race = _race(1, 1, [1, 2, 3, 4])
    assert er.ranking(race['runners'], 'ml')[:3] == [1, 2, 3]
    assert er.ranking(race['runners'], 'score')[:3] == [7, 6, 5]
    race['runners'][0]['ml'] = None
    assert er.ranking(race['runners'], 'ml') is None


def test_report_sums_single_race_bets():
    races, divs = _meeting()
    rep = er.report(races, divs, 'ml')
    by = {b['key']: b for b in rep['bets']}
    tri = by['Trifecta 1-2-3 straight']
    assert (tri['races'], tri['hits'], tri['outlay'], tri['return']) == (1, 1, 1.0, 50.0)
    box = by['Trifecta box 3']
    assert (box['outlay'], box['return'], box['profit']) == (6.0, 50.0, 44.0)
    assert box['profit_without_biggest'] == -6.0
    ex = by['Exacta 1-2 straight']
    assert (ex['races'], ex['hits'], ex['return']) == (2, 1, 12.0)  # race 4 came 5-1
    assert by['Exacta box 3']['curve'][-1]['day'] == '2026-12-06'


def test_quaddie_tracker_is_a_ten_dollar_flexi_on_top_four():
    races, divs = _meeting()
    q = er.report(races, divs, 'ml')['quaddie']
    assert q['combinations'] == 256 and q['flexi_pct'] == 3.90625
    (row,) = q['rows']
    assert row['winner_ranks'] == [1, 1, 1, 5] and not row['hit']  # winner 5 ranked 5th by the ML
    assert q['totals']['Both'] == {'bets': 1, 'hits': 0, 'outlay': 10.0, 'return': 0.0, 'profit': -10.0,
                                   'biggest': 0.0, 'profit_without_biggest': -10.0,
                                   'hits_paying_less_than_stake': 0}
    races[4]['runners'][4]['ml'] = 0.95  # now the ML has the leg 4 winner on top
    q = er.report(races, divs, 'ml')['quaddie']
    assert q['rows'][0]['hit'] and q['rows'][0]['return'] == 100.0  # 2560 x 10 / 256


def test_report_is_empty_without_data():
    rep = er.report({}, {}, 'score')
    assert rep['races'] == 0 and rep['bets'] == [] and rep['quaddie']['rows'] == []


def test_api_is_admin_only_and_answers_on_sqlite():
    import app as appmod
    from models import User, db

    with appmod.app.app_context():
        admin = User(username=f'ex-admin-{os.getpid()}', email=f'ex{os.getpid()}@example.com', is_admin=True)
        admin.set_password('x')
        user = User(username=f'ex-user-{os.getpid()}', email=f'exu{os.getpid()}@example.com', is_admin=False)
        user.set_password('x')
        db.session.add_all([admin, user])
        db.session.commit()
        admin_id, user_id = admin.id, user.id

    er._CACHE.clear()
    appmod.limiter.enabled = False
    try:
        with appmod.app.test_client() as c:
            with c.session_transaction() as sess:
                sess['_user_id'] = session_id_for(user_id)
            assert c.get('/api/exotics-report?ranking=ml').status_code == 403
            with c.session_transaction() as sess:
                sess['_user_id'] = session_id_for(admin_id)
            ml = c.get('/api/exotics-report?ranking=ml')
            analyzer = c.get('/api/exotics-report?ranking=analyzer')
            bad = c.get('/api/exotics-report?ranking=nope')
    finally:
        appmod.limiter.enabled = True
    assert ml.status_code == 200 and ml.get_json()['ranking'] == 'ml'
    assert analyzer.get_json()['ranking'] == 'score'
    assert bad.status_code == 400
