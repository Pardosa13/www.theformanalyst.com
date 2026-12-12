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
        finally:
            db.session.remove()
            db.drop_all()
            db.create_all()   # later test files expect the tables
