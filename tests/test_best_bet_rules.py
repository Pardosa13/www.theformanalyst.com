"""Best Bets rule from 15 Nov 2026: a favourite the ML also picks, where at
most one other rating agrees (best_bet_rules.py)."""
import json
from types import SimpleNamespace

import best_bet_rules as bbr


def _race(runners, ratings=None, race_number=3):
    """runners: (id, tab, analyzer score, ml score, scratched)."""
    horses = [SimpleNamespace(id=hid, csv_data={'horse number': tab}, is_scratched=scratched,
                              prediction=SimpleNamespace(score=score, ml_score=ml))
              for hid, tab, score, ml, scratched in runners]
    return SimpleNamespace(race_number=race_number, horses=horses, ratings_json=ratings)


def _ratings(rows, race_no=3):
    """rows: (tab, pfai rank, time rank, class rank)."""
    return {'payLoad': [{'raceNo': race_no, 'tabNo': tab, 'pfaiRank': pf, 'timeRank': t, 'weightClassRank': w}
                        for tab, pf, t, w in rows]}


def _sig(**on):
    s = {'a': False, 'ml': False, 'pf': False, 't': False, 'w': False, 'ml_other': False}
    s.update(on)
    s['n4'] = sum(1 for key in ('a', 'pf', 't', 'w') if s[key])
    return s


def _keys(rules):
    return [rule.key for rule in rules]


def test_rule_keys_are_unique_never_inside_each_other_and_not_place_routes():
    keys = [rule.key for rule in bbr.RULES]
    assert len(keys) == len(set(keys))
    for key in keys:
        # betfair_check counts every route that does not start with "place" as a win bet.
        assert key.startswith('agree_')
        assert len(key) <= 30                      # several must fit Prediction.best_bet_routes (100 chars)
        assert not any(key != other and key in other for other in keys)
    assert len(','.join(keys)) <= 100
    for rule in bbr.RULES:
        assert rule.bet in ('win', 'place')


def test_only_a_favourite_is_ever_picked():
    assert bbr.rules_for(_sig(ml=True), False, 2.8, 9) == []
    assert bbr.rules_for(_sig(ml=True), True, 2.8, 9) != []
    assert bbr.rules_for(None, True, 2.8, 9) == []


def test_ml_favourite_with_few_other_ratings():
    assert _keys(bbr.rules_for(_sig(ml=True), True, 3.0, 12)) == ['agree_ml_fav_quiet']
    assert _keys(bbr.rules_for(_sig(ml=True, a=True), True, 3.0, 12)) == ['agree_ml_fav_quiet']
    # Two other ratings on top: no longer "quiet".
    assert _keys(bbr.rules_for(_sig(ml=True, a=True, t=True), True, 3.0, 12)) == []
    # The ML picks another horse: not this rule.
    assert _keys(bbr.rules_for(_sig(a=True, ml_other=True), True, 3.0, 12)) == []


def test_rules_taken_off_the_page_no_longer_pick():
    """15 Nov 2026: ML + PFAI + favourite, 3+ ratings in 8-11 runners and 3+
    ratings under $2 were removed. 21 Nov 2026: the $2-$3 ML + PFAI trial was added.
    30 Nov 2026: the ML-pick-not-the-favourite trial was added."""
    assert _keys(bbr.RULES) == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3', 'agree_ml_not_fav',
                                'agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap']
    # $3.00 is outside the trial's $2-$3 band, so only the quiet rule fits.
    assert _keys(bbr.rules_for(_sig(ml=True, pf=True), True, 3.0, 12)) == ['agree_ml_fav_quiet']
    assert _keys(bbr.rules_for(_sig(ml=True, pf=True, t=True), True, 3.0, 12)) == []
    three = _sig(a=True, pf=True, t=True)
    assert bbr.rules_for(three, True, 2.6, 9) == []
    assert bbr.rules_for(three, True, 1.9, 12) == []
    assert not hasattr(bbr, 'to_avoid') and not hasattr(bbr, 'AVOID_NOTE')


def test_ml_and_pfai_favourite_at_two_to_three_dollars():
    """21 Nov 2026 trial: the favourite at $2-$3, top pick of the ML and PFAI, not of the analyzer."""
    both = _sig(ml=True, pf=True)
    assert _keys(bbr.rules_for(both, True, 2.0, 9)) == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3']
    assert _keys(bbr.rules_for(both, True, 2.99, 9)) == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3']
    # Time and class ratings also on top: no longer "quiet", but the trial still fits.
    assert _keys(bbr.rules_for(_sig(ml=True, pf=True, t=True, w=True), True, '2.40', 9)) == ['agree_fav_ml_pf_2to3']
    # Outside $2-$3, or no readable price: not the trial.
    for price in (1.99, 3.0, 4.5, None, '', 'SP'):
        assert 'agree_fav_ml_pf_2to3' not in _keys(bbr.rules_for(both, True, price, 9))
    # The analyzer also has it on top, PFAI does not, the ML does not, or not the favourite: not the trial.
    assert 'agree_fav_ml_pf_2to3' not in _keys(bbr.rules_for(_sig(ml=True, pf=True, a=True), True, 2.5, 9))
    assert 'agree_fav_ml_pf_2to3' not in _keys(bbr.rules_for(_sig(ml=True), True, 2.5, 9))
    assert bbr.rules_for(_sig(pf=True, ml_other=True), True, 2.5, 9) == []
    assert bbr.rules_for(both, False, 2.5, 9) == []
    assert bbr.rules_for(both, True, 2.5, 9, has_ratings=False) == []
    # Saved routes for both rules read back as two win rules.
    rules = bbr.recorded_rules('agree_ml_fav_quiet,agree_fav_ml_pf_2to3')
    assert _keys(rules) == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3'] and bbr.bet_type(rules) == 'win'


def test_no_saved_ratings_means_no_picks():
    assert bbr.rules_for(_sig(ml=True), True, 3.0, 12, has_ratings=False) == []


def test_race_signals_read_the_top_picks_and_the_saved_ratings():
    race = _race([(1, 1, 90, 10, False), (2, 2, 50, 80, False), (3, '3.0', 40, None, False), (4, 4, 99, 99, True)],
                 ratings=_ratings([(1, 2, 1, 1), (2, 1, 3, 2), (3, 3, 2, 3), (4, 1, 1, 1)]))
    signals, has_ratings = bbr.race_signals(race)
    assert has_ratings
    assert set(signals) == {1, 2, 3}                       # the scratched runner is left out
    assert signals[1] == {'a': True, 'ml': False, 'pf': False, 't': True, 'w': True, 'n4': 3, 'ml_other': True,
                          'ml_gap': None}
    assert signals[2] == {'a': False, 'ml': True, 'pf': True, 't': False, 'w': False, 'n4': 1, 'ml_other': False,
                          'ml_gap': None}
    assert signals[3]['n4'] == 0 and signals[3]['ml_other']


def test_ratings_are_this_race_only_and_survive_being_saved_as_text():
    blob = _ratings([(1, 1, 1, 1)], race_no=3)
    blob['payLoad'] += _ratings([(1, 5, 5, 5)], race_no=4)['payLoad']
    race = _race([(1, 1, 90, 10, False)], ratings=json.dumps(json.dumps(blob)))
    assert bbr.ratings_ranks(race) == {1: {'pf': 1, 't': 1, 'w': 1}}
    assert bbr.ratings_ranks(_race([], ratings=None)) == {}
    assert bbr.ratings_ranks(_race([], ratings='not json')) == {}
    signals, has_ratings = bbr.race_signals(_race([(1, 1, 90, 10, False)], ratings=None))
    assert not has_ratings and signals[1]['n4'] == 1


def test_no_ml_score_in_the_race():
    race = _race([(1, 1, 90, None, False), (2, 2, 50, None, False)], ratings=_ratings([(1, 1, 1, 2), (2, 2, 2, 1)]))
    signals, _has = bbr.race_signals(race)
    assert not signals[1]['ml'] and not signals[1]['ml_other']
    # The rule needs the ML's pick, so a race the ML has not scored has no picks.
    assert bbr.rules_for(signals[1], True, 2.4, 9) == []
    assert bbr.rules_for(signals[2], True, 2.4, 9) == []


def test_the_lay_rule_is_kept_apart_from_the_picks():
    wary = _sig(a=True, pf=True, t=True, ml_other=True)
    assert bbr.rules_for(wary, True, 2.9, 9) == []                    # never a horse to back
    lay = bbr.lay_rules_for(wary, True)
    assert _keys(lay) == ['lay_fav_ml_other_3of4']
    assert lay[0].bet == 'lay' and lay[0].name.startswith('LAY:')
    assert bbr.lay_rules_for(wary, False) == []                        # not the favourite
    assert bbr.lay_rules_for(wary, True, has_ratings=False) == []      # no saved ratings
    assert bbr.lay_rules_for(_sig(a=True, pf=True, ml_other=True), True) == []      # only two ratings
    assert bbr.lay_rules_for(_sig(a=True, pf=True, t=True, ml=True), True) == []    # the ML picks it
    assert bbr.lay_rules_for(_sig(a=True, pf=True, t=True), True) == []             # no ML pick in the race
    # No rule key is shared, and no lay key can be counted as a win bet.
    assert not set(_keys(bbr.RULES)) & set(_keys(bbr.LAY_RULES))
    for rule in bbr.LAY_RULES:
        assert rule.key.startswith('lay_') and rule.bet == 'lay'
    for rule in bbr.RULES:
        assert rule.bet != 'lay'


def test_a_lay_is_never_posted_as_a_bet_to_back():
    lay = bbr.recorded_rules('lay_fav_ml_other_3of4')
    assert bbr.bet_type(lay) == 'lay'
    # Even if the same horse was once listed as a pick, lay wins.
    both = bbr.recorded_rules('agree_ml_fav_quiet,lay_fav_ml_other_3of4')
    assert _keys(both) == ['agree_ml_fav_quiet', 'lay_fav_ml_other_3of4']
    assert bbr.bet_type(both) == 'lay'
    import betfair_check
    assert "NOT LIKE 'lay%'" in betfair_check._BEST_BET_BASE


def test_lay_return_risks_one_unit():
    assert bbr.lay_return(True, 3.0) == -1.0                 # the horse won: the unit risked is lost
    assert round(bbr.lay_return(False, 3.0), 4) == 0.46      # it lost: 0.92 / (3.0 - 1)
    assert round(bbr.lay_return(False, 1.5), 4) == 1.84


def test_recorded_rules_and_bet_type():
    rules = bbr.recorded_rules('agree_ml_fav_quiet,place_32_tdnowin')
    assert _keys(rules) == ['agree_ml_fav_quiet']
    assert bbr.bet_type(rules) == 'win'
    # Routes saved by rules that have since been removed are ignored.
    assert bbr.recorded_rules('agree_ml_pfai_fav,agree_fav_3of4_mid,agree_fav_3of4_odds_on') == []
    assert bbr.recorded_rules(None) == [] and bbr.recorded_rules('') == []


def test_chart_runs_a_line_per_rule_with_one_point_per_bet():
    """The Best Bets graph: $10 win bets for the picks, $10 risked for the lay bets,
    counting only bets listed before the jump, one point per bet in race order."""
    import sqlite3
    from types import SimpleNamespace

    class Session:
        def __init__(self):
            self.c = sqlite3.connect(':memory:')

        def execute(self, sql, params=None):
            rows = self.c.execute(str(sql), params or {}).fetchall()
            return SimpleNamespace(fetchall=lambda: rows)

    s = Session()
    s.c.executescript("""
        create table meetings(id integer primary key, date text, meeting_name text);
        create table races(id integer primary key, meeting_id int, race_number int, start_time_utc text, results_incomplete int);
        create table horses(id integer primary key, race_id int, horse_name text);
        create table predictions(id integer primary key, horse_id int, best_bet_routes text, best_bet_qualified_at text);
        create table results(id integer primary key, horse_id int, finish_position int, sp real, bsp real);
        insert into meetings values(1,'2026-11-16','Moe'),(2,'2026-11-17','Kyneton');
        insert into races values(1,1,4,'2026-11-16 05:00:00',null),(2,2,7,'2026-11-17 05:00:00',null);
        insert into horses values(1,1,'Alpha'),(2,1,'Bravo'),(3,2,'Charlie'),(4,2,'Delta'),(5,2,'Echo');
        insert into predictions values
          (1,1,'agree_ml_fav_quiet,agree_fav_ml_pf_2to3','2026-11-16 03:00:00'),
          (2,2,'lay_fav_ml_other_3of4','2026-11-16 03:00:00'),
          (3,3,'agree_ml_fav_quiet','2026-11-17 03:00:00'),
          (4,4,'lay_fav_ml_other_3of4','2026-11-17 03:00:00'),
          (5,5,'agree_ml_fav_quiet','2026-11-17 09:00:00');
        insert into results(horse_id,finish_position,sp,bsp) values
          (1,1,3.0,3.4),(2,5,3.0,3.0),(3,5,2.5,null),(4,1,2.0,null),(5,1,9.0,9.0);
    """)
    out = bbr.chart(s)
    quiet, trial, not_fav, pick_2to3, all3, gap, super_bet, lay = out['series']
    assert [x['key'] for x in out['series']] == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3', 'agree_ml_not_fav',
                                                 'agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap', 'super_bet',
                                                 'lay_fav_ml_other_3of4']
    # The 9 Dec trials take their line from every race the champion scored (track_chart):
    # with no champion there is none.
    assert all(x['backfilled'] and x['bets'] == 0 for x in (pick_2to3, all3, gap, super_bet))
    assert not_fav['bets'] == 0
    # Quiet rule: +$20 (won at $3), then -$10. The pick listed after the jump is left out.
    assert (quiet['kind'], quiet['bets'], quiet['won'], quiet['profit']) == ('pick', 2, 1, 10.0)
    assert [h['cumulative'] for h in quiet['history']] == [20.0, 10.0]
    assert [h['profit'] for h in quiet['history']] == [20.0, -10.0]
    first = quiet['history'][0]
    assert (first['date'], first['meeting'], first['race'], first['horse'], first['price'], first['won']) == \
        ('2026-11-16', 'Moe', 4, 'Alpha', 3.0, True)
    # A horse that fits both rules is a bet on each line.
    assert (trial['bets'], trial['won'], trial['profit']) == (1, 1, 20.0)
    assert trial['short'] == 'ML + PFAI favourite $2-3'
    # Lay: the horse lost at Betfair $3 -> +$4.60. Then a horse won -> -$10, priced at the
    # starting price because the Betfair price has not loaded (an estimate).
    assert (lay['kind'], lay['bets'], lay['won'], lay['profit']) == ('lay', 2, 1, -5.4)
    assert [h['cumulative'] for h in lay['history']] == [4.6, -5.4]
    assert [h['estimate'] for h in lay['history']] == [False, True]
    assert lay['estimated'] == 1 and quiet['estimated'] == 0
    s.c.execute("delete from predictions")
    assert all(x['bets'] == 0 and x['history'] == [] for x in bbr.chart(s)['series'])


def test_ml_pick_that_is_not_the_favourite():
    # Trial from 30 Nov 2026: the ML's top pick when the market has another horse first.
    assert _keys(bbr.not_favourite_rules_for(_sig(ml=True), False)) == ['agree_ml_not_fav']
    # The favourite never fits it; that is the favourite rules' job.
    assert bbr.not_favourite_rules_for(_sig(ml=True), True) == []
    # A runner the ML does not have on top never fits it.
    assert bbr.not_favourite_rules_for(_sig(a=True, ml_other=True), False) == []
    assert bbr.not_favourite_rules_for(None, False) == []
    # It is a win bet to back, never a lay.
    rule = bbr.RULES_BY_KEY['agree_ml_not_fav']
    assert rule.bet == 'win' and bbr.bet_type([rule]) == 'win'


def _runner(hid, ml, mlp, a, price):
    return {'horse_id': hid, 'ml_score': ml, 'mlp': mlp, 'a_score': a, 'price': price}


def test_track_lines_use_the_same_checks_as_the_page():
    # Top pick: favourite at $2.50, analyzer and PFAI top, 15 points clear.
    runners = [_runner(1, 0.9, 0.40, 80, 2.5), _runner(2, 0.5, 0.25, 70, 4.0), _runner(3, 0.2, 0.10, 60, 8.0)]
    top, keys = bbr.track_line_keys(runners, {'pf': 1, 't': 2, 'w': 3}, True)
    assert top['horse_id'] == 1
    # PFAI + analyzer on top -> not "quiet"; the analyzer has it -> not the $2-3 ML + PFAI rule.
    assert keys == ['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap']
    assert bbr.is_super_bet(keys)
    # Only PFAI agrees: the quiet favourite rule and the ML + PFAI $2-3 rule too.
    top, keys = bbr.track_line_keys([_runner(1, 0.9, 0.40, 60, 2.5), _runner(2, 0.5, 0.25, 70, 4.0)],
                                    {'pf': 1}, True)
    assert keys == ['agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3', 'agree_ml_2to3', 'agree_ml_gap']
    # Not the favourite, $3.00, 5 points clear: only "not the favourite". Not a Super Bet.
    top, keys = bbr.track_line_keys([_runner(1, 0.9, 0.30, 70, 3.0), _runner(2, 0.5, 0.25, 80, 2.2)], {}, True)
    assert keys == ['agree_ml_not_fav'] and not bbr.is_super_bet(keys)
    # No Ladbrokes prices: the page makes no picks, so neither does the line.
    assert bbr.track_line_keys([_runner(1, 0.9, 0.45, 80, None), _runner(2, 0.5, 0.30, 70, None)])[1] == []
    assert bbr.track_line_keys([]) == (None, [])


def test_super_bet_is_the_2to3_pick_plus_one_more_rule():
    assert bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_fav_quiet'])
    assert not bbr.is_super_bet(['agree_ml_2to3'])                       # one banner
    assert not bbr.is_super_bet(['agree_ml_fav_quiet', 'agree_ml_gap'])  # two banners, no $2-$3
    assert not bbr.is_super_bet(['agree_ml_2to3', 'lay_fav_ml_other_3of4'])
    assert not bbr.is_super_bet(None)


def test_track_chart_counts_the_champions_races_with_the_pre_jump_price():
    import sqlite3
    from types import SimpleNamespace

    class Session:
        def __init__(self):
            self.c = sqlite3.connect(':memory:')

        def execute(self, sql, params=None):
            rows = self.c.execute(str(sql), params or {}).fetchall()
            return SimpleNamespace(fetchall=lambda: rows)

        def rollback(self):
            pass

    ratings = json.dumps(_ratings([(1, 1, 2, 2), (2, 2, 1, 1)], race_no=1))
    s = Session()
    s.c.executescript("""
        create table meetings(id integer primary key, date text, meeting_name text);
        create table races(id integer primary key, meeting_id int, race_number int, start_time_utc text,
                           results_incomplete int, ratings_json text);
        create table horses(id integer primary key, race_id int, horse_name text, is_scratched int, csv_data text);
        create table predictions(id integer primary key, horse_id int, ml_score real, ml_win_probability real,
                                 score real, ml_scored_at text);
        create table results(id integer primary key, horse_id int, finish_position int, sp real);
        create table live_odds_snapshots(id integer primary key, race_id int, horse_id int, odds real,
                                         captured_at text);
        insert into meetings values(1,'2026-12-05','Moe');
        insert into horses values(1,1,'Alpha',0,'{"horse number": 1}'),(2,1,'Bravo',0,'{"horse number": 2}'),
                                 (3,2,'Charlie',0,'{}'),(4,2,'Delta',0,'{}'),(5,3,'Echo',0,'{}'),(6,3,'Foxtrot',0,'{}');
        insert into predictions values
          (1,1,0.9,0.40,80,'2026-12-05 04:00:00'),(2,2,0.5,0.25,70,'2026-12-05 04:00:00'),
          (3,3,0.9,0.40,80,'2026-12-03 04:00:00'),(4,4,0.5,0.25,70,'2026-12-05 04:00:00'),
          (5,5,0.9,0.40,80,'2026-12-03 04:00:00'),(6,6,0.5,0.25,70,'2026-12-03 04:00:00');
        insert into results(horse_id,finish_position,sp) values(1,1,3.4),(2,2,3.0),(3,1,2.0),(4,2,4.0),
                                                                (5,1,2.0),(6,2,4.0);
        -- Alpha: $2.60 before the jump, then $3.50 after it (ignored).
        insert into live_odds_snapshots(race_id,horse_id,odds,captured_at) values
          (1,1,2.6,'2026-12-05 04:55:00'),(1,2,3.2,'2026-12-05 04:55:00'),(1,1,3.5,'2026-12-05 05:01:00');
    """)
    # Race 1: scored by the champion; race 2 has a score from before it; race 3 ran before it.
    s.c.execute("insert into races values(1,1,1,'2026-12-05 05:00:00',null,?),(2,1,2,'2026-12-05 06:00:00',null,null),"
                "(3,1,3,'2026-12-03 06:00:00',null,null)", (ratings,))
    keys = [rule.key for rule in bbr.RULES if rule.backfilled] + ['super_bet']
    assert [x['key'] for x in bbr.track_chart(s, None)] == keys
    assert all(x['bets'] == 0 for x in bbr.track_chart(s, None))
    out = {x['key']: x for x in bbr.track_chart(s, '2026-12-04 00:00:00')}
    assert list(out) == keys
    for key in out:
        x = out[key]
        assert (x['kind'], x['backfilled'], x['bets'], x['won'], x['profit']) == ('pick', True, 1, 1, 24.0)
        h = x['history'][0]
        assert (h['horse'], h['price'], h['cumulative']) == ('Alpha', 3.4, 24.0)
    # With the odds table gone there is no favourite or price, so no picks at all.
    s.c.execute("drop table live_odds_snapshots")
    assert all(x['bets'] == 0 for x in bbr.track_chart(s, '2026-12-04 00:00:00'))


def test_ml_pick_trial_rules():
    price_in, price_out = 2.5, 3.0
    # The ML's top pick at $2-$3, not the favourite, 5 points clear: only the price rule.
    assert _keys(bbr.ml_pick_rules_for(_sig(ml=True, ml_gap=0.05), False, price_in)) == ['agree_ml_2to3']
    # Favourite, analyzer and PFAI top, 15 points clear, at $3: all three agree + gap.
    assert _keys(bbr.ml_pick_rules_for(_sig(ml=True, a=True, pf=True, ml_gap=0.15), True, price_out)) == \
        ['agree_ml_all3', 'agree_ml_gap']
    # Not the favourite: never "all three agree".
    assert _keys(bbr.ml_pick_rules_for(_sig(ml=True, a=True, pf=True, ml_gap=0.25), False, price_out)) == []
    # Not the ML's top pick: nothing.
    assert bbr.ml_pick_rules_for(_sig(a=True, pf=True, ml_gap=None), True, price_in) == []
    assert bbr.ml_pick_rules_for(None, True, price_in) == []


def test_race_signals_give_the_ml_gap_to_the_top_pick_only():
    horses = [SimpleNamespace(id=1, csv_data={'horse number': 1}, is_scratched=False,
                              prediction=SimpleNamespace(score=50, ml_score=0.9, ml_win_probability=0.40)),
              SimpleNamespace(id=2, csv_data={'horse number': 2}, is_scratched=False,
                              prediction=SimpleNamespace(score=60, ml_score=0.5, ml_win_probability=0.28))]
    signals, _ = bbr.race_signals(SimpleNamespace(race_number=3, horses=horses, ratings_json=None))
    assert round(signals[1]['ml_gap'], 2) == 0.12 and signals[2]['ml_gap'] is None
