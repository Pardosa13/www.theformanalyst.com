"""ML Data results count only the races the current champion scored."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import app as appmod
from conftest import session_id_for
from models import db, User, Meeting, Race, Horse, Prediction, Result
from sqlalchemy import text

PROMOTED = datetime(2026, 11, 17, 6, 0)


def _race(meeting, number, start, scored, field):
    """field: (ml_score, finish, sp) per runner, all scored at `scored`."""
    race = Race(meeting_id=meeting.id, race_number=number, start_time_utc=start)
    db.session.add(race)
    db.session.flush()
    for i, (ml, fin, sp) in enumerate(field):
        h = Horse(race_id=race.id, horse_name=f'R{number}H{i}', csv_data={})
        db.session.add(h)
        db.session.flush()
        db.session.add(Prediction(horse_id=h.id, score=50.0, ml_score=ml, ml_scored_at=scored))
        db.session.add(Result(horse_id=h.id, finish_position=fin, sp=sp))


def _setup():
    db.create_all()
    with db.engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS backtest_best_model "
                          "(id INTEGER PRIMARY KEY, is_active BOOLEAN, promoted_at TIMESTAMP)"))
        conn.execute(text("DELETE FROM backtest_best_model"))
        conn.execute(text("INSERT INTO backtest_best_model (id, is_active, promoted_at) "
                          "VALUES (1, 0, '2026-10-25 00:00:00'), (2, 1, :p)"), {'p': PROMOTED})
    user = User(username='cc', email='cc@example.com', password_hash='x', is_admin=True)
    db.session.add(user)
    db.session.flush()
    meeting = Meeting(user_id=user.id, meeting_name='Testville', uploaded_at=datetime(2026, 11, 10),
                      date=datetime(2026, 11, 10).date())
    db.session.add(meeting)
    db.session.flush()
    before = PROMOTED - timedelta(days=2)
    after = PROMOTED + timedelta(days=2)
    # Old champion's race: its pick won at $5. Must not count.
    _race(meeting, 1, before, before - timedelta(hours=1), [(0.9, 1, 5.0), (0.1, 2, 2.0)])
    # Current champion: pick is the favourite and loses.
    _race(meeting, 2, after, after - timedelta(hours=1), [(0.9, 3, 2.0), (0.1, 1, 4.0)])
    # Current champion: pick is not the favourite and wins at $4.
    _race(meeting, 3, after, after - timedelta(hours=1), [(0.9, 1, 4.0), (0.1, 2, 2.0)])
    db.session.commit()
    client = appmod.app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = session_id_for(user.id)
        sess['_fresh'] = True
    return client


def test_pnl_and_stats_count_only_the_current_champion():
    with appmod.app.app_context():
        try:
            client = _setup()
            assert appmod.current_champion_since() is not None

            data = client.get('/api/data/pnl-over-time?source=ml&limit=all&since_champion=1').get_json()
            assert data['total_races'] == 2
            assert data['total_profit'] == 20.0          # -10 then +30
            assert [p['not_fav'] for p in data['data_points']] == [False, True]
            assert data['since'].startswith('2026-11-17')

            every = client.get('/api/data/pnl-over-time?source=ml&limit=all').get_json()
            assert every['total_races'] == 3 and every['since'] is None

            stats = appmod.calculate_ml_performance_stats(since=appmod.current_champion_since())
            assert stats['selections'] == 2

            monthly = client.get('/api/data/monthly-performance?source=ml&limit=all&since_champion=1').get_json()
            assert sum(m['races'] for m in monthly['monthly']) == 2
        finally:
            db.session.remove()
            db.drop_all()
            with db.engine.begin() as conn:
                conn.execute(text("DROP TABLE IF EXISTS backtest_best_model"))
