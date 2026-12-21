import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import app as appmod
import bet_alerts
import best_bet_rules
from models import db, User, Meeting, Race, Horse, Prediction, BetAlertSent
from scoring_integrity import MELBOURNE_TZ

RULE = best_bet_rules.RULES_BY_KEY
LAY = best_bet_rules.LAY_RULES[0]


def _ladbrokes(monkeypatch, starts):
    """Stub Ladbrokes: starts maps race number -> real jump time (aware UTC)."""
    import ladbrokes
    monkeypatch.setattr(ladbrokes, 'match_race_info', lambda track, day, number: {
        'uuid': f'u{number}', 'start_time': starts[number].isoformat()} if number in starts else None)
    monkeypatch.setattr(ladbrokes, 'fetch_race_odds', lambda uuid: {'runners': []})


def _setup(now):
    user = User(username='ba', email='ba@example.com', password_hash='x')
    db.session.add(user)
    db.session.flush()
    meeting = Meeting(user_id=user.id, meeting_name='261211_Doomben', track='Doomben',
                      date=now.astimezone(MELBOURNE_TZ).date(), uploaded_at=datetime(2026, 12, 11))
    db.session.add(meeting)
    db.session.flush()
    naive = now.replace(tzinfo=None)
    soon = Race(meeting_id=meeting.id, race_number=3, distance='1200', start_time_utc=naive + timedelta(minutes=6))
    later = Race(meeting_id=meeting.id, race_number=4, start_time_utc=naive + timedelta(minutes=40))
    db.session.add_all([soon, later])
    db.session.flush()
    horses = {}
    for name in ('Super', 'Plain', 'Layme'):
        horse = Horse(race_id=soon.id, horse_name=name, barrier=2)
        db.session.add(horse)
        db.session.flush()
        db.session.add(Prediction(horse_id=horse.id, score=50))
        horses[name] = horse
    db.session.commit()
    return meeting, soon, later, horses


def test_only_super_and_lay_bets_are_sent_once(monkeypatch):
    now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)   # 6pm Melbourne
    with appmod.app.app_context():
        db.create_all()
        try:
            meeting, soon, later, horses = _setup(now)
            looked_at = []

            def fake_picks(m, race, info, odds):
                looked_at.append(race.race_number)
                pick = lambda h, rules, lay=False: {'horse': horses[h], 'rules': rules, 'signals': {},
                                                     'lb': {'ladbrokes_fixed_win_price': 2.6},
                                                     'runners': 8, 'lay': lay}
                second = next(r for k, r in RULE.items() if k != 'agree_ml_2to3')
                return [pick('Super', [RULE['agree_ml_2to3'], second]),
                        pick('Plain', [RULE['agree_ml_2to3']]),
                        pick('Layme', [LAY], lay=True)]

            sent = []
            monkeypatch.setattr(appmod, 'live_best_bet_picks', fake_picks)
            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: sent.append(text) or True)
            _ladbrokes(monkeypatch, {3: now + timedelta(minutes=6), 4: now + timedelta(minutes=40)})

            assert bet_alerts.run_pass(now) == 2
            assert looked_at == [3]          # race 4 is 40 minutes away: not yet
            assert 'SUPER BET' in sent[0] and 'Super' in sent[0] and 'Doomben R3 (1200m)' in sent[0]
            assert 'LAY BET' in sent[1] and 'Layme' in sent[1]
            assert '$2.60' in sent[0]

            # Next pass: nothing new to send.
            assert bet_alerts.run_pass(now + timedelta(minutes=1)) == 0
            assert BetAlertSent.query.count() == 2
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables


def test_a_failed_send_is_tried_again_next_pass(monkeypatch):
    now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)
    with appmod.app.app_context():
        db.create_all()
        try:
            meeting, soon, later, horses = _setup(now)
            monkeypatch.setattr(appmod, 'live_best_bet_picks', lambda m, race, info, odds: [
                {'horse': horses['Layme'], 'rules': [LAY], 'signals': {}, 'lb': {}, 'runners': 8, 'lay': True}])
            _ladbrokes(monkeypatch, {3: now + timedelta(minutes=6), 4: now + timedelta(minutes=40)})

            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: False)
            assert bet_alerts.run_pass(now) == 0
            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: True)
            assert bet_alerts.run_pass(now) == 1
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables


def test_perth_races_go_by_the_real_ladbrokes_jump_time(monkeypatch):
    """12 Dec 2026: the saved start is the PuntingForm time read as Melbourne
    time, so Perth races were sent about 3 hours early. Ladbrokes decides."""
    now = datetime(2026, 12, 12, 4, 0, tzinfo=timezone.utc)   # 3pm Melbourne, noon Perth
    with appmod.app.app_context():
        db.create_all()
        try:
            meeting, soon, later, horses = _setup(now)
            # Race 3 is saved as 6 minutes away but really jumps in 3 hours.
            # Race 4 is saved as 3 hours ago (Perth time read as Melbourne) but really jumps in 6 minutes.
            later.start_time_utc = (now - timedelta(hours=3) + timedelta(minutes=6)).replace(tzinfo=None)
            db.session.commit()
            _ladbrokes(monkeypatch, {3: now + timedelta(hours=3, minutes=6), 4: now + timedelta(minutes=6)})
            looked_at, sent = [], []

            def fake_picks(m, race, info, odds):
                looked_at.append(race.race_number)
                return [{'horse': horses['Layme'], 'rules': [LAY], 'signals': {}, 'lb': {}, 'runners': 8, 'lay': True}]

            monkeypatch.setattr(appmod, 'live_best_bet_picks', fake_picks)
            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: sent.append(text) or True)
            assert bet_alerts.run_pass(now) == 1
            assert looked_at == [4]
            assert 'jumps in 6 min' in sent[0] and '3:06pm Melb time' in sent[0]
            # The real jump time is saved, so the pick counts as made before the jump.
            db.session.refresh(later)
            assert later.start_time_utc == (now + timedelta(minutes=6)).replace(tzinfo=None)
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables


def test_a_saved_start_is_only_corrected_before_the_real_jump():
    from types import SimpleNamespace
    from scoring_integrity import correct_start_from_ladbrokes
    now = datetime(2026, 12, 12, 4, 0, tzinfo=timezone.utc)
    early = datetime(2026, 12, 12, 1, 0)
    race = SimpleNamespace(id=1, start_time_utc=early)
    info = {'start_time': '2026-12-12T04:30:00Z'}
    assert correct_start_from_ladbrokes(race, info, now) == datetime(2026, 12, 12, 4, 30)
    assert race.start_time_utc == datetime(2026, 12, 12, 4, 30)

    # Already jumped on Ladbrokes: the saved start stays as it was.
    race = SimpleNamespace(id=2, start_time_utc=early)
    correct_start_from_ladbrokes(race, {'start_time': '2026-12-12T03:59:00Z'}, now)
    assert race.start_time_utc == early
    # No Ladbrokes time: nothing changes.
    assert correct_start_from_ladbrokes(race, None, now) is None
    assert race.start_time_utc == early


def test_best_bets_page_keeps_a_perth_race_open_until_its_real_jump(monkeypatch):
    from types import SimpleNamespace
    saved = datetime.utcnow() - timedelta(hours=2)          # Perth time read as Melbourne
    real = datetime.now(timezone.utc) + timedelta(minutes=50)
    meeting = SimpleNamespace(date=datetime.now(MELBOURNE_TZ).date(), meeting_name='x_Ascot', track='Ascot')
    race = SimpleNamespace(id=9, race_number=5, start_time_utc=saved, meeting=meeting, horses=[])
    monkeypatch.setattr(appmod, 'match_race_info', lambda *a: {'start_time': real.isoformat()})
    assert appmod._still_to_run_on_ladbrokes(race, 'Ascot', '2026-12-12')
    assert race.start_time_utc == real.replace(tzinfo=None)

    # A race that really has jumped stays started.
    race = SimpleNamespace(id=10, race_number=6, start_time_utc=saved, meeting=meeting, horses=[])
    monkeypatch.setattr(appmod, 'match_race_info', lambda *a: {
        'start_time': (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()})
    assert not appmod._still_to_run_on_ladbrokes(race, 'Ascot', '2026-12-12')
    assert race.start_time_utc == saved


def test_picks_are_stored_from_30_minutes_out_and_reminders_only_3_to_10(monkeypatch):
    now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)
    with appmod.app.app_context():
        db.create_all()
        try:
            meeting, soon, later, horses = _setup(now)
            later.start_time_utc = (now + timedelta(minutes=20)).replace(tzinfo=None)
            db.session.commit()
            _ladbrokes(monkeypatch, {3: now + timedelta(minutes=6), 4: now + timedelta(minutes=20)})
            looked_at, sent = [], []

            def fake_picks(m, race, info, odds):
                looked_at.append(race.race_number)
                if race.race_number != 4:
                    return []
                return [{'horse': horses['Layme'], 'rules': [LAY], 'signals': {}, 'lb': {}, 'runners': 8, 'lay': True}]

            monkeypatch.setattr(appmod, 'live_best_bet_picks', fake_picks)
            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: sent.append(text) or True)
            assert bet_alerts.run_pass(now) == 0
            assert sorted(looked_at) == [3, 4]      # both checked and stored; race 4 is 20 minutes out: no message yet
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables


def test_a_horse_that_drifts_out_gets_one_off_message(monkeypatch):
    now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)
    with appmod.app.app_context():
        db.create_all()
        try:
            meeting, soon, later, horses = _setup(now)
            _ladbrokes(monkeypatch, {3: now + timedelta(minutes=6)})
            current = [[{'horse': horses['Layme'], 'rules': [LAY], 'signals': {}, 'lb': {}, 'runners': 8, 'lay': True}]]
            monkeypatch.setattr(appmod, 'live_best_bet_picks', lambda m, race, info, odds: current[0])
            sent = []
            monkeypatch.setattr(bet_alerts, 'send_telegram', lambda text: sent.append(text) or True)

            assert bet_alerts.run_pass(now) == 1 and 'LAY BET' in sent[0]
            current[0] = []                                           # drifted out
            assert bet_alerts.run_pass(now + timedelta(minutes=1)) == 1
            assert 'OFF: Layme is no longer a LAY bet' in sent[1]
            assert bet_alerts.run_pass(now + timedelta(minutes=2)) == 0  # said once
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables


def test_stored_picks_follow_the_latest_check_before_the_jump():
    """A pick that no longer fits is taken off; retired rule keys stay."""
    from types import SimpleNamespace
    old_rule = RULE['agree_ml_2to3']
    keep = SimpleNamespace(best_bet_routes='agree_ml_2to3,place_32_tdnowin', best_bet_qualified_at=datetime(2026, 12, 11),
                           best_bet_flagged_at=None)
    gone = SimpleNamespace(best_bet_routes='agree_ml_2to3', best_bet_qualified_at=datetime(2026, 12, 11),
                           best_bet_flagged_at=None)
    new = SimpleNamespace(best_bet_routes=None, best_bet_qualified_at=None, best_bet_flagged_at=None)
    h1, h2, h3 = (SimpleNamespace(id=i, prediction=p) for i, p in ((1, keep), (2, gone), (3, new)))
    race = SimpleNamespace(horses=[h1, h2, h3])
    appmod.set_race_best_bet_routes(race, [{'horse': h3, 'rules': [old_rule, LAY]}])
    assert keep.best_bet_routes == 'place_32_tdnowin'         # drifted out; the retired place key stays
    assert gone.best_bet_routes is None and gone.best_bet_qualified_at is None
    assert new.best_bet_routes == 'agree_ml_2to3,lay_fav_ml_other_3of4' and new.best_bet_qualified_at is not None


def test_send_telegram_goes_to_admin_and_premium_channel(monkeypatch):
    import bet_alerts
    sent = []

    class Ok:
        ok = True

    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:abc')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '111')
    monkeypatch.setenv('TELEGRAM_PREMIUM_CHANNEL_ID', '-100222')
    monkeypatch.setattr(bet_alerts.requests, 'post',
                        lambda url, json, timeout: sent.append(json['chat_id']) or Ok())
    assert bet_alerts.send_telegram('hi') is True
    assert sent == ['111', '-100222']


def test_send_telegram_without_premium_channel_sends_to_admin_only(monkeypatch):
    import bet_alerts
    sent = []

    class Ok:
        ok = True

    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:abc')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '111')
    monkeypatch.delenv('TELEGRAM_PREMIUM_CHANNEL_ID', raising=False)
    monkeypatch.setattr(bet_alerts.requests, 'post',
                        lambda url, json, timeout: sent.append(json['chat_id']) or Ok())
    assert bet_alerts.send_telegram('hi') is True
    assert sent == ['111']


def test_super_bet_on_all_three_rules_gets_its_own_wording():
    from types import SimpleNamespace as NS
    meeting = NS(track='Eagle Farm', meeting_name='261219_Eagle Farm')
    race = NS(race_number=7, distance='1200')
    now = datetime(2026, 12, 19, 5, 51, tzinfo=timezone.utc)
    start = now + timedelta(minutes=6)

    def pick(keys):
        return {'horse': NS(horse_name='Bavaria', barrier=4), 'lb': {'ladbrokes_fixed_win_price': 2.8},
                'rules': [RULE[k] for k in keys], 'lay': False}

    top = bet_alerts.message('super', meeting, race,
                             pick(['agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap']), now, start)
    assert top == ('⭐ SUPER BET: jumps in 6 min\n'
                   'Eagle Farm R7 (1200m), 4:57pm Melb time\n'
                   'Bavaria (barrier 4) at $2.80\n'
                   'Rules: \n\n'
                   'Proven Sweet Spot $2-$3 and Machine Learning Model agrees with PFAI and Analyzer Code. '
                   'And horse is 10-20 ML ranking points rated in 1st.')
    other = bet_alerts.message('super', meeting, race, pick(['agree_ml_2to3', 'agree_ml_gap']), now, start)
    assert other.endswith('Rules: ML pick $2-3; ML 10-20 pts clear')


def test_colt_picks_get_their_own_reminder_in_plain_words():
    from types import SimpleNamespace
    rules = [RULE['agree_ml_2to3'], RULE['colt3_mltop'], RULE['colt3_both']]
    pick = {'horse': SimpleNamespace(horse_name='Young Stud', barrier=4), 'rules': rules, 'signals': {},
            'lb': {'ladbrokes_fixed_win_price': 2.5}, 'runners': 9, 'lay': False}
    assert bet_alerts.alert_kinds(pick) == ['colt']          # not a Super Bet: no all 3 agree
    pick_super = dict(pick, rules=[RULE['agree_ml_2to3'], RULE['agree_ml_all3'], RULE['colt3_mltop']])
    assert bet_alerts.alert_kinds(pick_super) == ['super', 'colt']
    assert bet_alerts.alert_kinds(dict(pick, rules=[LAY], lay=True)) == ['lay']
    now = datetime(2026, 12, 21, 7, 0, tzinfo=timezone.utc)
    meeting = SimpleNamespace(track='Doomben', meeting_name='261221_Doomben')
    race = SimpleNamespace(race_number=5, distance='1400')
    text = bet_alerts.message('colt', meeting, race, pick, now, now + timedelta(minutes=6))
    assert text.startswith('\U0001f40e 3YO COLT BET: jumps in 6 min')
    assert 'not been gelded' in text and 'favourite AND the ML top pick' in text
    assert 'not a proven winner' in text
    # The Super Bet reminder for the same horse keeps the Super Bet words only.
    super_text = bet_alerts.message('super', meeting, race, pick_super, now, now + timedelta(minutes=6))
    assert best_bet_rules.ALL3_SUPER_RULES_TEXT in super_text and 'gelded' not in super_text
    off = bet_alerts.off_message('colt', meeting, race, pick['horse'], now, now + timedelta(minutes=4))
    assert 'no longer a 3yo colt bet' in off
