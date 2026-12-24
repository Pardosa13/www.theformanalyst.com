"""UFC pretend bets: the paper's rule, saved once before the fight, settled from the stored winner."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

import ufc_price_test as upt

NOW = datetime(2026, 11, 14, 20, 0)


def _event(prices, start=NOW + timedelta(hours=3), home='Alpha One', away='Bravo Two'):
    """prices: {bookie key: (home price, away price)}"""
    return {'home_team': home, 'away_team': away, 'commence_time': f'{start:%Y-%m-%dT%H:%M:%SZ}',
            'bookmakers': [{'key': key, 'title': key.title(), 'markets': [{'key': 'h2h', 'outcomes': [
                {'name': home, 'price': h}, {'name': away, 'price': a}]}]} for key, (h, a) in prices.items()]}


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path}/ufc.db')
    with engine.begin() as c:
        c.execute(text('CREATE TABLE mma_events (id TEXT, name TEXT, date DATE, is_completed BOOLEAN)'))
        c.execute(text('CREATE TABLE mma_fights (id INTEGER, event_id TEXT, fighter_1_name TEXT, fighter_2_name TEXT,'
                       ' winner_name TEXT, is_active BOOLEAN)'))
        c.execute(text("INSERT INTO mma_events VALUES ('e', 'UFC Test', :d, 0)"), {'d': date(2026, 11, 14)})
        c.execute(text("INSERT INTO mma_fights VALUES (1, 'e', 'Alpha One', 'Bravo Two', NULL, 1)"))
    return engine


def test_the_rule_is_the_papers():
    # Average 2.10: the line is 1 / (1/2.10 - 0.05) = 2.346.
    assert upt.find_bets(_event({'draftkings': (2.0, 1.8), 'neds': (2.0, 1.8), 'sportsbet': (2.3, 1.8)})) == {}
    bet = upt.find_bets(_event({'draftkings': (2.0, 1.8), 'fanduel': (2.0, 1.8), 'neds': (2.0, 1.8),
                                'sportsbet': (2.5, 1.8)}))['au']
    assert (bet['fighter'], bet['odds'], bet['bookmaker'], bet['bookies']) == ('Alpha One', 2.5, 'Sportsbet', 4)
    assert bet['edge'] == pytest.approx((1 / 2.125 - 0.05) * 2.5 - 1)


def test_overseas_prices_count_for_the_average_but_not_the_australian_record():
    bets = upt.find_bets(_event({'draftkings': (2.6, 1.8), 'fanduel': (2.0, 1.8), 'neds': (2.0, 1.8), 'tab': (2.0, 1.8)}))
    assert set(bets) == {'any'}


def test_exchanges_and_thin_markets_are_left_out():
    assert upt.find_bets(_event({'betfair_ex_au': (3.0, 1.8), 'neds': (2.0, 1.8), 'tab': (2.0, 1.8), 'unibet': (2.0, 1.8)})) == {}
    assert upt.find_bets(_event({'neds': (2.0, 1.8), 'tab': (4.0, 1.8)})) == {}


GOOD = {'draftkings': (2.0, 1.8), 'fanduel': (2.0, 1.8), 'neds': (2.0, 1.8), 'sportsbet': (2.5, 1.8)}


def test_a_bet_is_saved_once_in_the_window_and_settles(engine):
    with engine.begin() as c:
        for hours in (0.5, 6):
            assert upt.record_bets(c, [_event(GOOD, NOW + timedelta(hours=hours))], NOW) == 0
        assert upt.record_bets(c, [_event(GOOD, home='Not Ours', away='Nor This')], NOW) == 0
        assert upt.record_bets(c, [_event(GOOD)], NOW) == 2                       # one for each record
        assert upt.record_bets(c, [_event({**GOOD, 'sportsbet': (2.9, 1.8)})], NOW) == 0
        assert upt.price_record(c)['au']['pending'] == 1
        c.execute(text("UPDATE mma_events SET is_completed = 1"))
        assert upt.price_record(c)['au']['void'] == 1                             # finished with no winner
        c.execute(text("UPDATE mma_fights SET winner_name = 'Alpha One'"))
        au = upt.price_record(c)['au']
        assert (au['bets'], au['wins'], au['profit_units'], au['roi_pct']) == (1, 1, 1.5, 150.0)
        c.execute(text("UPDATE mma_fights SET winner_name = 'Bravo Two'"))
        assert upt.price_record(c)['au']['profit_units'] == -1.0


def test_credits_are_only_used_when_one_of_our_fights_is_close(engine, monkeypatch):
    import mma_data
    asked, listed = [], []

    def fake_get(url, params):
        asked.append(url.rsplit('/', 1)[1])
        return listed if url.endswith('/events') else [_event(GOOD)]
    monkeypatch.setattr(mma_data, '_get', fake_get)
    upt.check(engine, 'k', now=NOW - timedelta(days=30))
    assert asked == []                                                            # no card, no request at all
    listed.append(_event({}, home='Not Ours', away='Nor This'))
    assert upt.check(engine, 'k', now=NOW) == 0 and asked == ['events']            # free request only
    listed.append(_event({}))
    assert upt.check(engine, 'k', now=NOW) == 2 and asked == ['events', 'events', 'odds']
