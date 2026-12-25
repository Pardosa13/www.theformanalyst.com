"""Oracle AI: private to its owner, stays in budget, keeps an honest record. No network calls."""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from flask import g

import app as appmod
import oracle_bot
import oracle_brain
import oracle_store as store
import oracle_tools as tools
from models import (Horse, Meeting, OracleIdea, OracleMessage, OraclePick, OracleSpend, Prediction, Race, Result, User,
                    db)
from scoring_integrity import MELBOURNE_TZ, melbourne_today

OWNER = 42


@pytest.fixture
def ctx():
    """A fresh in-memory database. Closing its connection is what clears it."""
    with appmod.app.app_context():
        assert str(db.engine.url) == 'sqlite:///:memory:'
        db.session.remove()
        db.engine.dispose()
        db.create_all()
        yield
        db.session.remove()
        db.engine.dispose()
        db.create_all()      # later test files expect the tables


class FakeTelegram:
    owner_id = OWNER

    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return True

    def call(self, method, **params):
        return {}

    def photo(self, file_id):
        return 'abc'


def usage(**kw):
    return NS(**{'input_tokens': 1000, 'output_tokens': 100, 'cache_creation_input_tokens': 0,
                 'cache_read_input_tokens': 0, 'server_tool_use': None, 'iterations': None, **kw})


def reply(stop='end_turn', content=None, words='Hello', container=None, **kw):
    return NS(model='claude-opus-5-6', stop_reason=stop, usage=usage(**kw), container=container,
              content=content if content is not None else [NS(type='text', text=words)])


class FakeClaude:
    """Plays back replies and keeps every request (messages copied as they were sent)."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.beta = NS(messages=NS(create=self.create))

    def create(self, **request):
        self.requests.append({**request, 'messages': list(request['messages'])})
        return self.replies.pop(0)


def update(n, text='hi', sender=OWNER, chat='private', **extra):
    return {'update_id': n, 'message': {'from': {'id': sender}, 'chat': {'id': sender, 'type': chat}, 'text': text, **extra}}


def bot(*replies):
    return oracle_bot.Oracle(appmod.app, FakeTelegram(), FakeClaude(*replies))


# ── Privacy ─────────────────────────────────────────────────────────────────

def test_only_the_owner_in_a_private_chat_is_heard(ctx):
    oracle = bot()
    oracle.take(update(1, sender=99))
    oracle.take(update(2, text='/stage 4', sender=99))
    oracle.take(update(3, chat='group'))
    assert OracleMessage.query.count() == 0 and oracle.telegram.sent == [] and store.stage() == 1
    oracle.take(update(4))
    oracle.take(update(4))                      # Telegram repeats itself
    assert OracleMessage.query.count() == 1


def test_a_group_can_never_be_the_owner(monkeypatch):
    monkeypatch.delenv('ORACLE_OWNER_ID', raising=False)
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '-100123')
    assert oracle_bot.owner_id() is None
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '42')
    assert oracle_bot.owner_id() == 42


def test_it_will_not_start_on_the_alerts_bot(monkeypatch):
    for name in ('ORACLE_BOT_TOKEN', 'TELEGRAM_BOT_TOKEN'):
        monkeypatch.setenv(name, 'same')
    monkeypatch.setenv('ORACLE_OWNER_ID', '42')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'x')
    assert oracle_bot.main([]) == 1


def test_private_tables_are_not_readable():
    for table in ('users', 'invites', 'bets', 'chat_messages', 'oracle_messages', 'budget_entries', 'debt_tracker'):
        assert table not in tools.READABLE_TABLES


# ── Conversation ────────────────────────────────────────────────────────────

def test_a_message_is_answered_and_remembered(ctx):
    oracle = bot(reply(words='All good.'), reply(words='Yes.'))
    oracle.take(update(1, 'Anything broken?'))
    assert oracle.work_once() and not oracle.work_once()
    oracle.take(update(2, 'Sure?'))
    oracle.work_once()
    assert oracle.telegram.sent == ['All good.', 'Yes.']
    second = oracle.client.requests[1]['messages']
    assert [m['role'] for m in second] == ['user', 'assistant', 'user']
    assert second[0]['content'] == 'Anything broken?' and second[2]['content'][-1]['text'] == 'Sure?'


def test_tools_run_and_the_history_only_grows(ctx):
    call = NS(type='tool_use', id='t1', name='site_health', input={})
    oracle = bot(reply('tool_use', [call], container=NS(id='c1')), reply('pause_turn', words='mid'), reply(words='Done'))
    oracle.take(update(1))
    oracle.work_once()
    one, two, three = oracle.client.requests
    assert two['messages'][:len(one['messages'])] == one['messages']
    assert three['messages'][:len(two['messages'])] == two['messages']
    result = two['messages'][-1]['content'][0]
    assert result['tool_use_id'] == 't1' and 'racing_today' in result['content'] and 'is_error' not in result
    assert 'container' not in one and two['container'] == three['container'] == 'c1'
    assert oracle.telegram.sent == ['Done']


def test_a_photo_reaches_claude(ctx):
    oracle = bot(reply())
    oracle.take(update(1, text=None, caption='Thoughts?', photo=[{'file_id': 'small', 'file_size': 10},
                                                                 {'file_id': 'big', 'file_size': 999}]))
    assert OracleMessage.query.one().photo_id == 'big'
    oracle.work_once()
    kinds = [c['type'] for c in oracle.client.requests[0]['messages'][-1]['content']]
    assert kinds == ['text', 'image', 'text']


def test_a_message_cut_off_by_a_restart_is_not_paid_for_twice(ctx):
    db.session.add(OracleMessage(role='user', text='x', status='working'))
    db.session.commit()
    oracle = bot()
    oracle.recover()
    assert 'Send it again' in oracle.telegram.sent[0] and not oracle.work_once()


def test_quiet_night_sends_nothing(ctx):
    oracle = bot(reply(words='NOTHING'))
    oracle.do_job('night')
    assert oracle.telegram.sent == [] and len(oracle.client.requests) == 1


# ── Money ───────────────────────────────────────────────────────────────────

def test_cost_of_a_reply():
    u = usage(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=1_000_000,
              cache_creation_input_tokens=100_000, server_tool_use=NS(web_search_requests=3))
    assert store.usage_cost('claude-opus-5-6', u) == pytest.approx(4 + 2 + 0.20 + 0.5 + 0.03)
    assert store.usage_cost('some-new-model', usage()) > store.usage_cost('claude-opus-5-6', usage())


def test_every_call_is_counted_and_the_daily_limit_stops_it(ctx, monkeypatch):
    monkeypatch.setenv('ORACLE_DAILY_LIMIT_USD', '2')
    oracle = bot(reply(), reply())
    oracle.take(update(1))
    oracle.work_once()
    assert store.spent_on() == pytest.approx(0.006)
    db.session.add(OracleSpend(day=melbourne_today(), purpose='chat', cost_usd=1.97))
    db.session.commit()
    oracle.take(update(2))
    oracle.work_once()
    assert len(oracle.client.requests) == 1                # Claude was not called again
    assert "today's spending limit" in oracle.telegram.sent[-1]
    # Yesterday's spending does not count against today.
    OracleSpend.query.update({'day': melbourne_today() - timedelta(days=1)})
    db.session.commit()
    oracle.take(update(3))
    oracle.work_once()
    assert len(oracle.client.requests) == 2


def test_it_wraps_up_when_money_runs_low(ctx):
    call = NS(type='tool_use', id='t1', name='list_nothing', input={})
    # 62c of the 80c for one question goes on the first look-up.
    oracle = bot(reply('tool_use', [call], input_tokens=110_000, output_tokens=9_000), reply(words='Short answer'))
    oracle.take(update(1))
    oracle.work_once()
    assert oracle.client.requests[1]['tool_choice'] == {'type': 'none'}
    assert oracle.telegram.sent == ['Short answer']


def test_a_pile_of_look_ups_still_gets_an_answer(ctx, monkeypatch):
    """Twenty big cards at once used to end in 'that needed more digging' with nothing to show."""
    monkeypatch.setattr(tools, 'run', lambda *a: {'card': 'x' * 50_000})
    calls = [NS(type='tool_use', id=f't{i}', name='race_card', input={}) for i in range(20)]
    oracle = bot(reply('tool_use', calls, input_tokens=90_000, output_tokens=5_000), reply(words='What I found'))
    oracle.take(update(1))
    oracle.work_once()
    sent = oracle.client.requests[1]['messages'][-1]['content']
    assert len(sent) == 20 and all('cut short' in r['content'] for r in sent)
    assert sum(len(r['content']) for r in sent) < oracle_brain.MAX_BATCH_CHARS + 1_000
    assert oracle.telegram.sent == ['What I found']


def test_small_look_ups_are_kept_whole_and_only_big_ones_cut():
    small, big = oracle_brain._fit(['a' * 100, 'b' * 90_000], 10_000)
    assert small == 'a' * 100
    assert big.startswith('b' * 9_900) and big.endswith('ask for less)')


def test_health_names_each_race_with_missing_results(ctx):
    day = melbourne_today() - timedelta(days=1)
    meeting = Meeting(meeting_name='Gaptown', user_id=1, date=day)
    db.session.add(meeting)
    db.session.flush()
    for number, finishes in ((1, []), (2, [(1, 3.0), (2, None)]), (3, [(1, 3.0), None])):
        race = Race(meeting_id=meeting.id, race_number=number, results_incomplete=True)
        db.session.add(race)
        db.session.flush()
        for n, finish in enumerate(finishes or [None]):
            horse = Horse(race_id=race.id, horse_name=f'H{number}{n}', csv_data={}, is_scratched=not finishes)
            db.session.add(horse)
            db.session.flush()
            if finish:
                db.session.add(Result(horse_id=horse.id, finish_position=finish[0], sp=finish[1]))
    db.session.commit()
    assert tools.site_health()['last_four_days_missing_results']['Gaptown'] == {
        'R1': 'every runner is marked scratched', 'R2': '1 of 2 finishers have no starting price',
        'R3': '1 of 2 runners have no finish'}


def test_health_says_when_a_first_starter_won(ctx):
    from models import UnratedRunner
    meeting = Meeting(meeting_name='Debutville', user_id=1, date=melbourne_today() - timedelta(days=1))
    db.session.add(meeting)
    db.session.flush()
    for number, ours, theirs in ((1, 2, 1), (2, 1, 3), (3, 2, None)):
        race = Race(meeting_id=meeting.id, race_number=number, results_incomplete=True)
        db.session.add(race)
        db.session.flush()
        horse = Horse(race_id=race.id, horse_name=f'Ours{number}', csv_data={})
        db.session.add(horse)
        db.session.flush()
        db.session.add(Result(horse_id=horse.id, finish_position=ours, sp=4.0))
        db.session.add(UnratedRunner(race_id=race.id, horse_name='Apollo Lad', first_starter=True,
                                     finish_position=theirs, sp=1.6 if theirs else None))
    db.session.commit()
    found = tools.site_health()['last_four_days_missing_results']['Debutville']
    assert found['R1'] == 'won by a first starter, Apollo Lad ($1.60)'
    assert found['R2'].startswith('1 runner(s) we do not rate')
    assert found['R3'] == 'no winner saved'


def test_health_counts_blank_card_fields(ctx):
    meeting = Meeting(meeting_name='Todayville', user_id=1, date=melbourne_today())
    db.session.add(meeting)
    db.session.flush()
    race = Race(meeting_id=meeting.id, race_number=1)
    db.session.add(race)
    db.session.flush()
    for name, barrier, data, notes in (('A', 1, {'runningposition': 'LEADER'}, 'fine'),
                                       ('B', None, {}, 'Jockey Not Found in strike rate data: X')):
        horse = Horse(race_id=race.id, horse_name=name, barrier=barrier, csv_data=data)
        db.session.add(horse)
        db.session.flush()
        db.session.add(Prediction(horse_id=horse.id, score=1.0, notes=notes))
    db.session.commit()
    row = next(m for m in tools.site_health()['racing_today'] if m['meeting'] == 'Todayville')
    assert (row['runners'], row['runners_without_barrier'], row['runners_without_speed_map'],
            row['runners_with_jockey_not_found'], row['runners_with_trainer_not_found']) == (2, 1, 1, 1, 0)


def test_commands_are_free(ctx):
    oracle = bot()
    for n, words in enumerate(['/start', '/record', '/ideas', '/notes', '/suggestions', '/spend', '/stage', '/bank 1,000',
                               '/towin $50', '/bank nan', '/pause', '/resume', '/stop', '/what']):
        oracle.take(update(n + 1, words))
    assert len(oracle.telegram.sent) == 14 and oracle.client.requests == []
    assert store.bankroll() == 1000 and store.to_win() == 50 and not store.paused()


# ── Stages ──────────────────────────────────────────────────────────────────

def test_each_stage_adds_tools(ctx):
    admin = NS(is_admin=True)
    names = {s: {t['name'] for t in tools.tool_definitions(s, admin)} for s in (1, 2, 3, 4)}
    assert 'site_health' in names[1] and 'web_search' not in names[1] and 'find_edges' not in names[1]
    assert {'web_search', 'price_bet', 'record_pick'} <= names[2] and 'query_database' not in names[2]
    assert {'query_database', 'write_down_idea'} <= names[3] and 'read_code' not in names[3]
    assert {'read_code', 'suggest_change'} <= names[4]
    assert 'error' in tools.run('query_database', {'sql': 'SELECT 1'}, 1, admin)
    for web in (t for t in tools.tool_definitions(4, admin) if t['name'].startswith('web_')):
        assert web['blocked_domains'] == tools.BLOCKED_SITES and 'racing.com' in web['blocked_domains']


def test_brief_runs_once_a_day_and_only_in_its_window(ctx):
    oracle = bot()
    oracle.next_racing = oracle.next_sports = float('inf')
    at = lambda h, m, day=23: datetime(2026, 12, day, h, m, tzinfo=MELBOURNE_TZ).astimezone(timezone.utc)
    oracle.tick(at(7, 59))
    assert oracle.jobs == []
    oracle.tick(at(8, 1))
    oracle.tick(at(8, 2))
    assert oracle.jobs == ['brief']
    oracle.jobs.clear()
    oracle.tick(at(21, 50))
    assert oracle.jobs == []            # night review waits for stage 3
    store.set_state('stage', 3)
    oracle.tick(at(21, 51))
    assert oracle.jobs == ['night']
    store.set_state('paused', '1')
    oracle.jobs.clear()
    oracle.tick(at(8, 5, day=24))
    assert oracle.jobs == []


# ── Bet maths ───────────────────────────────────────────────────────────────

def test_price_bet_sizes_both_ways():
    p = store.price_bet(0.341, 3.10, bank=1000, win_target=100)
    assert (p['fair_odds'], p['edge_pct'], p['verdict']) == (2.93, 5.7, 'bet')
    assert p['bank_stake'] == pytest.approx(1000 * 0.25 * 0.0571 / 2.10, abs=0.01)
    assert p['to_win_stake'] == pytest.approx(47.62)
    assert 0.341 * p['lowest_odds_to_take'] >= 1.03
    assert store.price_bet(0.30, 3.0, 1000, 100)['to_win_stake'] is None         # no edge, no stake
    assert store.price_bet(0.60, 3.0, 1000, 100)['verdict'] == 'recheck'
    assert store.price_bet(0.95, 1.2, 1000, 100)['bank_share_pct'] == 2.0         # never more than 2%
    with pytest.raises(ValueError):
        store.price_bet(1.2, 3, 1000, 100)


def test_records_do_not_oversell():
    assert store.score([])['bets'] == 0
    assert 'Too few' in store.score([1.0] * 99)['read']
    assert store.score([-1.0] * 60 + [1.0] * 50)['read'] == 'Losing'
    assert 'luck' in store.score([1.1, -1.0] * 60)['read']
    assert store.bet_profit(True, 3.0, 'back', 'betfair') == pytest.approx(1.84)
    assert store.bet_profit(True, 3.0, 'lay', 'betfair') == -2.0
    assert store.bet_profit(False, 3.0, 'lay', 'betfair') == pytest.approx(0.92)


# ── Tips and paper bets ─────────────────────────────────────────────────────

def _race(minutes=60):
    user = User(username='o', email='o@example.com', password_hash='x', is_admin=True)
    db.session.add(user)
    db.session.flush()
    meeting = Meeting(user_id=user.id, meeting_name='x_Doomben', track='Doomben', date=melbourne_today())
    db.session.add(meeting)
    db.session.flush()
    race = Race(meeting_id=meeting.id, race_number=3, start_time_utc=datetime.utcnow() + timedelta(minutes=minutes))
    db.session.add(race)
    db.session.flush()
    horses = [Horse(race_id=race.id, horse_name=n) for n in ("Milly's Star", 'Slow Coach')]
    db.session.add_all(horses)
    db.session.flush()
    db.session.add_all([Prediction(horse_id=h.id, score=50) for h in horses])
    db.session.commit()
    return race, horses


def _tip(**kw):
    return tools.record_pick(**{'tipster': 'Bazza', 'sport': 'Racing', 'event': 'x', 'selection': 'Millys Star', 'odds': 3.0,
                                'event_date': melbourne_today().isoformat(), 'track': 'doomben', 'race_number': 3, **kw})


def test_a_racing_tip_is_matched_stored_once_and_settled(ctx):
    race, (star, slow) = _race()
    assert _tip()['recorded'] and not _tip()['recorded']
    assert 'error' in _tip(selection='Not A Horse')
    db.session.add(Result(horse_id=star.id, finish_position=1, sp=2.8))
    race.results_incomplete = True
    db.session.commit()
    assert store.settle_picks() == 0                       # not from half-entered results
    race.results_incomplete = False
    db.session.commit()
    assert store.settle_picks() == 1
    pick = OraclePick.query.one()
    assert (pick.status, pick.profit_units) == ('won', 2.0)
    assert store.picks_record()[0]['tipster'] == 'Bazza'


def test_no_tip_after_the_start(ctx):
    _race(minutes=-5)
    assert 'error' in _tip()
    assert 'error' in _tip(sport='UFC', selection='A Fighter')     # same day: too late to be sure
    assert OraclePick.query.count() == 0


def test_an_edge_alert_is_sent_once_with_both_bet_sizes(ctx):
    race, (star, _) = _race()
    store.set_state('bankroll', 1000)
    oracle = bot()
    edge = {'sport': 'Racing', 'event': 'Doomben R3', 'event_date': melbourne_today(), 'selection': star.horse_name,
            'bookmaker': 'Ladbrokes', 'horse_id': star.id, 'race_id': race.id, 'price_seen': '2 minutes ago',
            'chance': 0.35, **store.price_bet(0.35, 3.1)}
    jump = datetime.now(timezone.utc) + timedelta(minutes=3)       # too close to wait for Claude
    oracle.edge_alert([edge], jump)
    oracle.edge_alert([edge], jump)
    oracle.edge_alert([{**edge, 'horse_id': 999, 'verdict': 'recheck'}])
    assert len(oracle.telegram.sent) == 1
    text = oracle.telegram.sent[0]
    assert "Milly's Star at $3.10" in text and 'Careful size' in text and 'To win $100' in text and 'Unproven' in text
    assert 'jumps in 3 min' in text and 'NOT CHECKED' in text


def test_racing_edges_use_the_top_pick_only(ctx, monkeypatch):
    import ml_predict
    race, (star, slow) = _race()
    monkeypatch.setattr(ml_predict, 'compute_live_market_edges_for_meeting', lambda *a: ({
        star.id: {'ml_fair_probability_pct': 40.0, 'market_price': 2.2, 'captured_at': datetime.utcnow()},
        slow.id: {'ml_fair_probability_pct': 10.0, 'market_price': 15.0, 'captured_at': datetime.utcnow()}}, {}))
    edges = tools.racing_edges()
    assert [e['selection'] for e in edges] == ["Milly's Star"] and edges[0]['verdict'] == 'no bet'


def test_racing_alerts_go_by_the_real_jump(ctx, monkeypatch):
    import ladbrokes
    race, _ = _race(minutes=5)
    now = datetime.now(timezone.utc)
    asked = []
    monkeypatch.setattr(tools, 'racing_edges', lambda day, ids: asked.append(ids) or [])
    for minutes in (180, 1, 6):
        monkeypatch.setattr(ladbrokes, 'match_race_info',
                            lambda *a, m=minutes: {'start_time': (now + timedelta(minutes=m)).isoformat()})
        bot().racing_alerts(now)
    assert asked == [{race.id}]


# ── Data questions and code ─────────────────────────────────────────────────

def test_only_a_single_select():
    assert tools.clean_select(' select 1; ') == 'select 1'
    for bad in ('delete from races', 'select 1; select 2', '', 'update x set y=1', 'selection'):
        with pytest.raises(ValueError):
            tools.clean_select(bad)


def test_data_questions_are_off_without_the_read_only_login(monkeypatch):
    monkeypatch.setattr(tools, '_reader', None)
    assert 'error' in tools.query_database('SELECT 1')
    assert tools.setup_reader('sqlite:///:memory:') is False


def test_an_idea_counts_only_later_bets(ctx, monkeypatch):
    seen = []

    def fake(sql, max_rows):
        seen.append(sql)
        return ['event_date', 'won', 'odds'], [(None, True, 3.0)] * (5 if '<=' in sql else 2)
    monkeypatch.setattr(tools, 'run_select', fake)
    out = tools.write_down_idea('t', 'r', 'SELECT 1', 'back', 'sp')
    assert out['before']['bets'] == 5 and out['since']['bets'] == 2 and 'flatters' in out['before']['read']
    assert all(re.search(r"(<=|>) DATE '\d{4}-\d\d-\d\d'", s) for s in seen)
    assert OracleIdea.query.one().counts_after == melbourne_today()


def test_code_reading_stays_inside_the_site():
    assert 'error' in tools.read_code('../../../etc/passwd')
    assert 'error' in tools.read_code('.env')
    assert tools.read_code('oracle_tools.py')['total_lines'] > 100


def test_bad_tool_input_is_an_error_not_a_crash(ctx):
    run = lambda name, raw: tools.run(name, raw, 4, NS(is_admin=True))
    assert 'error' in run('price_bet', {'chance_pct': '30', 'odds': 3})
    assert 'error' in run('price_bet', {'chance_pct': 30})
    assert 'error' in run('price_bet', {'chance_pct': 130, 'odds': 3})
    assert 'error' in run('find_edges', {'sport': 'Chess'})
    assert run('price_bet', {'chance_pct': 34.1, 'odds': 3.1})['fair_odds'] == 2.93


# ── Page ────────────────────────────────────────────────────────────────────

def test_the_page_is_for_admins_and_escapes_text(ctx):
    from conftest import session_id_for
    race, _ = _race()
    member = User(username='m', email='m@example.com', password_hash='y')
    db.session.add_all([member, OracleMessage(role='assistant', text='<script>bad()</script>')])
    db.session.commit()
    _tip()
    tools.save_note('Fix it', 'Body', 'proposal')
    for user_id, code in ((race.meeting.user_id, 200), (member.id, 302)):
        g.pop('_login_user', None)      # the shared app context would keep the last person
        client = appmod.app.test_client()
        with client.session_transaction() as s:
            s['_user_id'] = session_id_for(user_id)
            s['_fresh'] = True
        response = client.get('/oracle')
        assert response.status_code == code
        if code == 200:
            page = response.get_data(as_text=True)
            assert 'Bazza' in page and 'Fix it' in page and '<script>bad()' not in page
