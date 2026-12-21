"""Best Bets rules (best_bet_rules.py): the 9 Dec 2026 ML pick trials and the
LAY rule. The favourite rules and the ML pick that is not the favourite were
dropped on 17 Dec 2026."""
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
        assert key.startswith(('agree_', 'colt3_'))
        assert len(key) <= 30                      # several must fit Prediction.best_bet_routes (100 chars)
        assert not any(key != other and key in other for other in keys)
    assert len(','.join(keys)) <= 100
    for rule in bbr.RULES:
        assert rule.bet in ('win', 'place')


def test_rules_dropped_on_17_dec_2026_no_longer_pick():
    """Favourite + ML "quiet", the $2-$3 favourite + ML + PFAI and the ML pick
    that is not the favourite were all losing, so they were taken off."""
    assert _keys(bbr.RULES) == ['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap',
                                'colt3_fav', 'colt3_mltop', 'colt3_both']
    assert set(bbr.DROPPED_RULE_KEYS) == {'agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3', 'agree_ml_not_fav'}
    assert not set(bbr.DROPPED_RULE_KEYS) & set(_keys(bbr.ALL_RULES))
    for sig in (_sig(ml=True), _sig(ml=True, pf=True), _sig(ml=True, a=True)):
        for price in (2.0, 2.5, 3.0):
            assert bbr.rules_for(sig, True, price, 9) == []
        assert bbr.not_favourite_rules_for(sig, False) == []
    # Saved routes of the dropped rules are no longer read back as picks.
    assert bbr.recorded_rules('agree_ml_fav_quiet,agree_fav_ml_pf_2to3,agree_ml_not_fav') == []
    assert not hasattr(bbr, 'to_avoid') and not hasattr(bbr, 'AVOID_NOTE')


def test_no_saved_ratings_means_no_picks():
    assert bbr.rules_for(_sig(ml=True), True, 3.0, 12, has_ratings=False) == []


def test_race_signals_read_the_top_picks_and_the_saved_ratings():
    race = _race([(1, 1, 90, 10, False), (2, 2, 50, 80, False), (3, '3.0', 40, None, False), (4, 4, 99, 99, True)],
                 ratings=_ratings([(1, 2, 1, 1), (2, 1, 3, 2), (3, 3, 2, 3), (4, 1, 1, 1)]))
    signals, has_ratings = bbr.race_signals(race)
    assert has_ratings
    assert set(signals) == {1, 2, 3}                       # the scratched runner is left out
    assert signals[1] == {'a': True, 'ml': False, 'pf': False, 't': True, 'w': True, 'n4': 3, 'ml_other': True,
                          'ml_gap': None, 'colt3': False}
    assert signals[2] == {'a': False, 'ml': True, 'pf': True, 't': False, 'w': False, 'n4': 1, 'ml_other': False,
                          'ml_gap': None, 'colt3': False}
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
    both = bbr.recorded_rules('agree_ml_2to3,lay_fav_ml_other_3of4')
    assert _keys(both) == ['agree_ml_2to3', 'lay_fav_ml_other_3of4']
    assert bbr.bet_type(both) == 'lay'
    import betfair_check
    assert "NOT LIKE 'lay%'" in betfair_check._BEST_BET_BASE


def test_lay_return_risks_one_unit():
    assert bbr.lay_return(True, 3.0) == -1.0                 # the horse won: the unit risked is lost
    assert round(bbr.lay_return(False, 3.0), 4) == 0.46      # it lost: 0.92 / (3.0 - 1)
    assert round(bbr.lay_return(False, 1.5), 4) == 1.84


def test_recorded_rules_and_bet_type():
    rules = bbr.recorded_rules('agree_ml_gap,place_32_tdnowin')
    assert _keys(rules) == ['agree_ml_gap']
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
    pick_2to3, all3, gap, colt_fav, colt_ml, colt_both, super_a, super_b, super_bet, lay = out['series']
    assert [x['key'] for x in out['series']] == ['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap',
                                                 'colt3_fav', 'colt3_mltop', 'colt3_both', 'super_top',
                                                 'super_all3', 'super_bet', 'lay_fav_ml_other_3of4']
    # The 3yo colt trials draw their line from picks recorded before the jump only.
    assert all(not x.get('backfilled') and x['bets'] == 0 for x in (colt_fav, colt_ml, colt_both))
    # The 9 Dec trials take their line from every race the champion scored (track_chart):
    # with no champion there is none. Picks saved by dropped rules draw no line.
    assert all(x['backfilled'] and x['bets'] == 0 for x in (pick_2to3, all3, gap, super_a, super_b, super_bet))
    # Lay: the horse lost at Betfair $3 -> +$4.60. Then a horse won -> -$10, priced at the
    # starting price because the Betfair price has not loaded (an estimate).
    assert (lay['kind'], lay['bets'], lay['won'], lay['profit']) == ('lay', 2, 1, -5.4)
    assert [h['cumulative'] for h in lay['history']] == [4.6, -5.4]
    assert [h['estimate'] for h in lay['history']] == [False, True]
    assert lay['estimated'] == 1
    first = lay['history'][0]
    assert (first['date'], first['meeting'], first['race'], first['horse'], first['price'], first['won']) == \
        ('2026-11-16', 'Moe', 4, 'Bravo', 3.0, False)
    # The race's UTC start, for the graph's time buttons (Last 24 hours etc).
    assert first['start'] == '2026-11-16T05:00:00Z'
    s.c.execute("delete from predictions")
    assert all(x['bets'] == 0 and x['history'] == [] for x in bbr.chart(s)['series'])


def test_iso_utc_handles_postgres_and_sqlite_values():
    from datetime import datetime, timezone
    assert bbr._iso_utc(datetime(2026, 12, 18, 3, 5, tzinfo=timezone.utc)) == '2026-12-18T03:05:00Z'
    assert bbr._iso_utc(datetime(2026, 12, 18, 3, 5, 7, 123)) == '2026-12-18T03:05:07Z'
    assert bbr._iso_utc('2026-12-18 03:05:00.5') == '2026-12-18T03:05:00Z'
    assert bbr._iso_utc(None) == ''


def _runner(hid, ml, mlp, a, price):
    return {'horse_id': hid, 'ml_score': ml, 'mlp': mlp, 'a_score': a, 'price': price}


def test_track_lines_use_the_same_checks_as_the_page():
    # Top pick: favourite at $2.50, analyzer and PFAI top, 15 points clear.
    runners = [_runner(1, 0.9, 0.40, 80, 2.5), _runner(2, 0.5, 0.25, 70, 4.0), _runner(3, 0.2, 0.10, 60, 8.0)]
    top, keys = bbr.track_line_keys(runners, {'pf': 1, 't': 2, 'w': 3}, True)
    assert top['horse_id'] == 1
    assert keys == ['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap']
    assert bbr.is_super_bet(keys)
    # Only PFAI agrees: no longer "all 3", still $2-$3 and clear.
    top, keys = bbr.track_line_keys([_runner(1, 0.9, 0.40, 60, 2.5), _runner(2, 0.5, 0.25, 70, 4.0)],
                                    {'pf': 1}, True)
    assert keys == ['agree_ml_2to3', 'agree_ml_gap']
    # Not the favourite, $3.00, 5 points clear: no rule at all now.
    top, keys = bbr.track_line_keys([_runner(1, 0.9, 0.30, 70, 3.0), _runner(2, 0.5, 0.25, 80, 2.2)], {}, True)
    assert keys == [] and not bbr.is_super_bet(keys)
    # Not the favourite at $2-$3, 5 points clear: the $2-$3 rule alone, not a Super Bet
    # (the "not the favourite" banner no longer makes one).
    top, keys = bbr.track_line_keys([_runner(1, 0.9, 0.30, 70, 2.6), _runner(2, 0.5, 0.25, 80, 2.2)], {}, True)
    assert keys == ['agree_ml_2to3'] and not bbr.is_super_bet(keys)
    # No Ladbrokes prices: the page makes no picks, so neither does the line.
    assert bbr.track_line_keys([_runner(1, 0.9, 0.45, 80, None), _runner(2, 0.5, 0.30, 70, None)])[1] == []
    assert bbr.track_line_keys([]) == (None, [])


def test_super_bet_is_the_2to3_pick_with_all_3_agreeing():
    assert bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_all3'])
    assert bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap'])
    assert not bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_gap'])       # dropped 19 Dec 2026
    assert not bbr.is_super_bet(['agree_ml_2to3'])
    assert not bbr.is_super_bet(['agree_ml_all3', 'agree_ml_gap'])       # no $2-$3
    assert not bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_not_fav'])
    assert not bbr.is_super_bet(['agree_ml_2to3', 'agree_ml_fav_quiet'])
    assert not bbr.is_super_bet(['agree_ml_2to3', 'lay_fav_ml_other_3of4'])
    assert not bbr.is_super_bet(None)


def test_alert_reason_matches_each_kind_of_bet():
    assert bbr.alert_reason(['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap']).startswith(
        'Rules: \n\nProven Sweet Spot $2-$3')
    assert 'reviewed by a human' in bbr.alert_reason(['agree_ml_2to3', 'agree_ml_all3'])
    assert bbr.alert_reason(['lay_fav_ml_other_3of4'], lay=True).startswith('Why lay it:')
    assert bbr.alert_reason(['agree_ml_2to3', 'agree_ml_gap']) == 'Rules: ML pick $2-3; ML 10-20 pts clear'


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
    keys = [rule.key for rule in bbr.RULES if rule.backfilled] + ['super_top', 'super_all3', 'super_bet']
    assert [x['key'] for x in bbr.track_chart(s, None)] == keys
    assert all(x['bets'] == 0 for x in bbr.track_chart(s, None))
    out = {x['key']: x for x in bbr.track_chart(s, '2026-12-04 00:00:00')}
    assert list(out) == keys
    # Alpha fits all three rules: Super Bet A, not B.
    assert out['super_all3']['bets'] == 0
    for key in out:
        if key == 'super_all3':
            continue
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


def test_three_year_old_colt_rules():
    """21 Dec 2026: the 3yo colt that is the favourite, the ML top pick, or both."""
    colt = _sig(colt3=True)
    assert _keys(bbr.rules_for(colt, True, 2.5, 9)) == ['colt3_fav']           # favourite
    assert bbr.rules_for(colt, False, 2.5, 9) == []                             # not the favourite
    assert bbr.rules_for(_sig(), True, 2.5, 9) == []                            # not a colt
    ml_colt = _sig(ml=True, colt3=True)
    assert _keys(bbr.ml_pick_rules_for(ml_colt, False, 5.0)) == ['colt3_mltop']
    assert _keys(bbr.ml_pick_rules_for(ml_colt, True, 5.0)) == ['colt3_mltop', 'colt3_both']
    assert _keys(bbr.ml_pick_rules_for(ml_colt, True, 2.5)) == ['agree_ml_2to3', 'colt3_mltop', 'colt3_both']
    assert bbr.ml_pick_rules_for(_sig(colt3=True), True, 2.5) == []             # not the ML pick
    # The favourite that fits the LAY rule is never also a colt pick to back.
    wary = _sig(a=True, pf=True, t=True, ml_other=True, colt3=True)
    assert bbr.rules_for(wary, True, 2.5, 9) == []
    assert _keys(bbr.lay_rules_for(wary, True)) == ['lay_fav_ml_other_3of4']


def test_colt_rules_leave_super_bets_alone():
    assert not bbr.is_super_bet(['agree_ml_2to3', 'colt3_mltop', 'colt3_both'])
    keys = ['agree_ml_2to3', 'agree_ml_all3', 'colt3_mltop', 'colt3_both']
    assert bbr.is_super_bet(keys)
    # A Super Bet that is also a colt reads the same as any other Super Bet...
    assert bbr.alert_reason(keys) == bbr.ALL3_SUPER_RULES_TEXT
    assert bbr.alert_reason(keys + ['agree_ml_gap']) == bbr.TOP_SUPER_RULES_TEXT
    # ...and the colt reminder has its own plain words.
    colt_text = bbr.alert_reason(keys, kind='colt')
    assert 'not been gelded' in colt_text and 'favourite AND the ML top pick' in colt_text
    assert 'It is the ML top pick.' not in colt_text                          # 'both' already says it
    assert 'It is the favourite.' in bbr.alert_reason(['colt3_fav'], kind='colt')
    assert bbr.alert_reason(['agree_ml_2to3'], kind='colt') == ''
    assert bbr.is_colt_pick(['colt3_fav']) and not bbr.is_colt_pick(['agree_ml_2to3']) and not bbr.is_colt_pick(None)


def test_race_signals_mark_three_year_old_colts():
    def horse(hid, age, sex, ml):
        return SimpleNamespace(id=hid, csv_data={'horse number': hid, 'horse age': age, 'horse sex': sex},
                               is_scratched=False, prediction=SimpleNamespace(score=50, ml_score=ml))
    race = SimpleNamespace(race_number=3, ratings_json=None, horses=[
        horse(1, '3', 'Colt', 0.9), horse(2, '2', 'Colt', 0.5), horse(3, '3', 'Gelding', 0.4),
        horse(4, 3, ' colt ', 0.3)])
    signals, _ = bbr.race_signals(race)
    assert [signals[i]['colt3'] for i in (1, 2, 3, 4)] == [True, False, False, True]


def test_a_newer_ml_score_does_not_drop_the_colt_favourite():
    """The colt favourite does not need the ML; the ML colt rules do."""
    not_ml = _sig(ml_other=True, colt3=True)
    assert bbr.stale_rule_keys('colt3_fav', not_ml) == []
    assert sorted(bbr.stale_rule_keys('colt3_fav,colt3_mltop,colt3_both', not_ml)) == ['colt3_both', 'colt3_mltop']
    assert bbr.stale_rule_keys('colt3_fav', None) == ['colt3_fav']             # scratched
