"""The skeptic labels Oracle's price alerts. It never hides one, sends one twice or overspends. No network calls."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest
from flask import g

import app as appmod
import oracle_skeptic as skeptic
import oracle_store as store
from models import OraclePick, OracleSpend, UnratedRunner, db
from scoring_integrity import melbourne_today
from test_oracle import _race, bot, ctx, reply  # noqa: F401  (ctx is a fixture)


def edge_for(race, horse, **kw):
    return {'sport': 'Racing', 'event': 'Doomben R3', 'event_date': melbourne_today(), 'selection': horse.horse_name,
            'bookmaker': 'Ladbrokes', 'horse_id': horse.id, 'race_id': race.id, 'price_at': datetime.utcnow(),
            'whole_field_priced': True, 'chance': 0.35, **store.price_bet(0.35, 3.1), **kw}


def sport_edge(n, **kw):
    return {'sport': 'UFC', 'event': f'UFC: A{n} v B', 'event_date': melbourne_today() + timedelta(days=2),
            'selection': f'A{n}', 'bookmaker': 'Sportsbet', 'ref_id': n, 'price_at': datetime.utcnow(),
            'chance': 0.35, **store.price_bet(0.35, 3.1), **kw}


def verdicts(*rows, searched=True, stop='tool_use', **kw):
    content = [NS(type='web_search_tool_result', content=[NS()] if searched else NS(error_code='unavailable'))]
    content.append(NS(type='tool_use', name='give_verdicts', id='t', input={
        'verdicts': [{'bet': b, 'verdict': v, 'reason': r} for b, v, r in rows]}))
    return reply(stop, content=content, **kw)


def soon(minutes=10):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def run_waiting(oracle):
    while not oracle.to_check.empty():
        oracle.check(oracle.to_check.get())


def _prices(horse, *odds):
    db.session.execute(db.text('CREATE TABLE IF NOT EXISTS live_odds_snapshots (horse_id INTEGER, odds FLOAT, captured_at TIMESTAMP)'))
    for n, price in enumerate(odds):
        db.session.execute(db.text('INSERT INTO live_odds_snapshots VALUES (:h, :o, :t)'),
                           {'h': horse.id, 'o': price, 't': datetime.utcnow() - timedelta(minutes=60 - n)})
    db.session.commit()


# ── Free checks ─────────────────────────────────────────────────────────────

def test_the_free_checks(ctx):
    race, (star, _) = _race()
    assert skeptic.quick_check(edge_for(race, star)) is None        # also with no price table at all
    star.csv_data = {'horse record': '12:3-2-1'}
    _prices(star, 3.0, 3.1)
    assert skeptic.quick_check(edge_for(race, star)) is None
    old = datetime.utcnow() - timedelta(minutes=11)
    assert 'old' in skeptic.quick_check(edge_for(race, star, price_at=old))[1]
    assert 'no price' in skeptic.quick_check(edge_for(race, star, whole_field_priced=False))[1]
    assert '$3.00 out to $4.00' in skeptic.quick_check(edge_for(race, star, odds=4.0))[1]
    star.csv_data = {'horse record': '1:0-0-0'}
    assert skeptic.quick_check(edge_for(race, star)) == ('recheck', 'Only 1 start to judge it on.')
    db.session.add(UnratedRunner(race_id=race.id, horse_name='New One', first_starter=True, market_chance=0.4))
    db.session.commit()
    assert skeptic.quick_check(edge_for(race, star))[0] == 'drop'
    assert skeptic.quick_check(sport_edge(1)) is None
    assert skeptic.quick_check(sport_edge(1, price_at=datetime.utcnow() - timedelta(hours=13)))[0] == 'recheck'


def test_a_free_objection_costs_nothing_and_is_still_sent(ctx):
    race, (star, _) = _race()
    oracle = bot()
    oracle.edge_alert([edge_for(race, star, whole_field_priced=False)], soon())
    assert oracle.to_check.empty() and OracleSpend.query.count() == 0
    assert 'Skeptic: RECHECK. Some runners' in oracle.telegram.sent[0]


def test_a_broken_free_check_does_not_lose_the_alert(ctx, monkeypatch):
    race, (star, _) = _race()
    monkeypatch.setattr(skeptic, 'quick_check', lambda e: 1 / 0)
    oracle = bot(verdicts((1, 'keep', 'Nothing found.')))
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    assert 'Skeptic: KEEP' in oracle.telegram.sent[0]


# ── Claude's check ──────────────────────────────────────────────────────────

def test_a_dropped_bet_is_sent_once_with_the_reason_and_still_scored(ctx):
    race, (star, _) = _race()
    oracle = bot(verdicts((1, 'drop', 'Jockey stood down, says 7News.')))
    oracle.edge_alert([edge_for(race, star)], soon())
    assert oracle.telegram.sent == []                               # waits for the answer
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    oracle.check_late()
    assert len(oracle.telegram.sent) == 1 and len(oracle.client.requests) == 1
    assert 'Skeptic: DROP. Jockey stood down' in oracle.telegram.sent[0]
    pick = OraclePick.query.one()
    assert (pick.status, pick.skeptic_verdict) == ('pending', 'drop')
    store.finish_pick(pick, 'won')
    db.session.commit()
    row, = store.skeptic_record()
    assert (row['verdict'], row['bets'], row['won']) == ('drop', 1, 1) and 'Too few' in row['read']
    assert 'Drop: 1 finished, 1 won' in store.record_text()


def test_the_request_is_one_claude_accepts(ctx):
    race, (star, _) = _race()
    oracle = bot(verdicts((1, 'keep', 'Nothing found.')))
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    request = oracle.client.requests[0]
    assert 'tool_choice' not in request and 'thinking' not in request     # both are refused by this model
    assert 'punters.com.au' in request['tools'][0]['blocked_domains']
    assert "Milly's Star" in request['messages'][0]['content']


@pytest.mark.parametrize('answer', [
    verdicts((1, 'keep', 'Fine.'), searched=False),                 # never actually looked
    verdicts((1, 'maybe', 'Hmm.')), verdicts((7, 'keep', 'Wrong bet.')), verdicts((1, 'keep', '')),
    verdicts((1, 'keep', 'Cut off.'), stop='max_tokens'), reply(words='It looks good'), reply('refusal')])
def test_anything_but_a_real_check_is_marked_not_checked(ctx, answer):
    race, (star, _) = _race()
    oracle = bot(answer)
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    assert OraclePick.query.one().skeptic_verdict == 'unchecked'
    assert 'NOT CHECKED' in oracle.telegram.sent[0]


def test_a_paused_search_is_resumed_once(ctx):
    race, (star, _) = _race()
    searching = [NS(type='web_search_tool_result', content=[NS()])]
    answer = verdicts((1, 'keep', 'Nothing found.'))
    answer.content = answer.content[1:]                             # the search was in the first half
    oracle = bot(reply('pause_turn', content=searching, container=NS(id='c1')), answer)
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    second = oracle.client.requests[1]
    assert second['container'] == 'c1' and second['messages'][-1]['role'] == 'assistant'
    assert OraclePick.query.one().skeptic_verdict == 'keep'


def test_a_slow_check_goes_out_unchecked_and_the_late_answer_is_ignored(ctx):
    race, (star, _) = _race()
    oracle = bot(verdicts((1, 'drop', 'Too late.')))
    oracle.edge_alert([edge_for(race, star)], soon())
    oracle.check_late()
    assert oracle.telegram.sent == []
    pick = OraclePick.query.one()
    slow = oracle.client.create

    def answers_late(**request):
        OraclePick.query.one().created_at = datetime.utcnow() - timedelta(minutes=2)
        db.session.commit()
        oracle.check_late()
        return slow(**request)
    oracle.client.beta.messages.create = answers_late
    run_waiting(oracle)
    assert len(oracle.telegram.sent) == 1 and 'NOT CHECKED' in oracle.telegram.sent[0]
    assert db.session.get(OraclePick, pick.id).skeptic_verdict == 'unchecked'


def test_a_raced_bet_or_quiet_mode_sends_nothing_but_stays_on_paper(ctx):
    race, (star, slow) = _race()
    oracle = bot()
    oracle.edge_alert([edge_for(race, star, whole_field_priced=False)], soon(-1))
    store.set_state('paused', '1')
    oracle.edge_alert([edge_for(race, slow, whole_field_priced=False)], soon())
    assert oracle.telegram.sent == [] and OraclePick.query.count() == 2


def test_many_sports_bets_are_one_check_of_five(ctx):
    oracle = bot(verdicts(*[(n, 'keep', 'Nothing found.') for n in range(1, 5)]))      # says nothing of bet 5
    oracle.edge_alert([sport_edge(n) for n in range(1, 8)])
    run_waiting(oracle)
    assert len(oracle.client.requests) == 1
    assert [p.skeptic_verdict for p in OraclePick.query.order_by(OraclePick.id)] == ['keep'] * 4 + ['unchecked'] * 3
    assert len(oracle.telegram.sent) == 2                           # two at once, then the five


# ── Money ───────────────────────────────────────────────────────────────────

def test_money_is_set_aside_first_and_corrected_after(ctx):
    race, (star, _) = _race()
    oracle = bot(verdicts((1, 'keep', 'Nothing found.')))
    seen, create = [], oracle.client.create
    oracle.client.beta.messages.create = lambda **r: seen.append(store.spent_on()) or create(**r)
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    assert seen == [skeptic.RESERVE_USD]
    assert store.spent_on() == pytest.approx(0.006)


@pytest.mark.parametrize('own, spent, purpose, thinking', [
    ('0', 0, 'chat', False), ('0.80', 0.60, 'skeptic', False), ('0.80', 1.80, 'chat', False),
    ('0.80', 1.10, 'chat', True)])                                  # a chat answer may still need its 80 cents
def test_no_call_without_money(ctx, monkeypatch, own, spent, purpose, thinking):
    monkeypatch.setenv('ORACLE_SKEPTIC_LIMIT_USD', own)
    monkeypatch.setenv('ORACLE_DAILY_LIMIT_USD', '2')
    store.add_spend(purpose, 'x', spent)
    race, (star, _) = _race()
    oracle = bot()
    oracle.thinking = thinking
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    assert oracle.client.requests == [] and 'money for checks is spent' in oracle.telegram.sent[0]


def test_a_claude_failure_still_sends_the_alert(ctx):
    race, (star, slow) = _race()
    oracle = bot()
    request = httpx2.Request('POST', 'https://api.anthropic.com')
    errors = [anthropic.InternalServerError('x', response=httpx2.Response(500, request=request), body=None),
              anthropic.APIConnectionError(request=request)]

    def fail(**kw):
        raise errors.pop(0)
    oracle.client.beta.messages.create = fail
    for horse, spent in ((star, 0), (slow, skeptic.RESERVE_USD)):   # a lost reply may have been charged
        oracle.edge_alert([edge_for(race, horse)], soon())
        run_waiting(oracle)
        assert 'NOT CHECKED' in oracle.telegram.sent[-1] and store.spent_on() == spent


# ── Page ────────────────────────────────────────────────────────────────────

def test_the_page_shows_the_verdict_and_escapes_the_reason(ctx):
    from conftest import session_id_for
    race, (star, _) = _race()
    oracle = bot(verdicts((1, 'drop', '<script>bad()</script>')))
    oracle.edge_alert([edge_for(race, star)], soon())
    run_waiting(oracle)
    g.pop('_login_user', None)
    client = appmod.app.test_client()
    with client.session_transaction() as s:
        s['_user_id'] = session_id_for(race.meeting.user_id)
        s['_fresh'] = True
    page = client.get('/oracle').get_data(as_text=True)
    assert 'Is the skeptic any good?' in page and 'Skeptic: <strong>Drop</strong>' in page and '<script>bad()' not in page
