"""A Best Bets pick is dropped when the ML's newer score no longer backs it.

2 Dec 2026: picks were saved when the page was first opened, hours before
the jump. The ML scored again near the start and often moved to the
favourite, but the old pick stayed and was counted. None of the 16 'not the
favourite' picks to 2 Dec was still the ML's top pick at the jump.
"""
import os
from datetime import datetime, timedelta

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import app as appmod
import best_bet_rules
from models import db, User, Meeting, Race, Horse, Prediction


def _sig(ml, ml_other):
    return {'a': False, 'ml': ml, 'pf': False, 't': False, 'w': False, 'n4': 0, 'ml_other': ml_other}


def test_stale_rule_keys():
    routes = 'agree_ml_gap,agree_ml_2to3,place_32_tdnowin'
    assert best_bet_rules.stale_rule_keys(routes, _sig(True, False)) == []
    assert best_bet_rules.stale_rule_keys(routes, _sig(False, True)) == ['agree_ml_2to3', 'agree_ml_gap']
    # Scratched (no signals): every current rule goes; an old retired key is left alone.
    assert best_bet_rules.stale_rule_keys(routes, None) == ['agree_ml_2to3', 'agree_ml_gap']
    lay = 'lay_fav_ml_other_3of4'
    assert best_bet_rules.stale_rule_keys(lay, _sig(False, True)) == []
    assert best_bet_rules.stale_rule_keys(lay, _sig(True, False)) == [lay]


def _runner(race, name, ml, routes=None, scored_at=None, qualified_at=None):
    horse = Horse(race_id=race.id, horse_name=name, csv_data={})
    db.session.add(horse)
    db.session.flush()
    db.session.add(Prediction(horse_id=horse.id, score=50, ml_score=ml, best_bet_routes=routes,
                              ml_scored_at=scored_at, best_bet_qualified_at=qualified_at))
    return horse


def test_old_picks_are_dropped_when_the_ml_moves():
    with appmod.app.app_context():
        db.create_all()
        try:
            user = User(username='sb', email='sb@example.com', password_hash='x')
            db.session.add(user)
            db.session.flush()
            start = datetime.utcnow() - timedelta(hours=2)
            meeting = Meeting(user_id=user.id, meeting_name='261201_Test', uploaded_at=start,
                              date=start.date())
            db.session.add(meeting)
            db.session.flush()
            race = Race(meeting_id=meeting.id, race_number=1, start_time_utc=start)
            db.session.add(race)
            db.session.flush()
            early = start - timedelta(hours=8)
            final = start - timedelta(minutes=10)
            # Picked early as the ML's top pick; the last pre-race score moved to the favourite.
            old = _runner(race, 'Old pick', 60, 'agree_ml_gap', final, early)
            fav = _runner(race, 'Favourite', 100, 'agree_ml_2to3', final, early)
            db.session.commit()

            assert appmod.drop_stale_settled_best_bet_routes() == 1
            db.session.commit()
            assert old.prediction.best_bet_routes is None
            assert old.prediction.best_bet_qualified_at is None
            assert fav.prediction.best_bet_routes == 'agree_ml_2to3'
            # Nothing left to drop on the next pass.
            assert appmod.drop_stale_settled_best_bet_routes() == 0

            # A race scored after the start is left alone: its score is not the pre-race one.
            race2 = Race(meeting_id=meeting.id, race_number=2, start_time_utc=start)
            db.session.add(race2)
            db.session.flush()
            late = _runner(race2, 'Late', 10, 'agree_ml_gap', start + timedelta(hours=1), early)
            _runner(race2, 'Top', 100, None, start + timedelta(hours=1))
            db.session.commit()
            assert appmod.drop_stale_settled_best_bet_routes() == 0
            assert late.prediction.best_bet_routes == 'agree_ml_gap'
        finally:
            db.session.remove()
            db.drop_all()


def test_dropped_rule_keys_are_cleared_from_races_still_to_run():
    """17 Dec 2026: a race still to run that was saved with a dropped rule loses
    that key, so it is never counted as a bet. Other retired keys stay."""
    from types import SimpleNamespace as NS
    t = datetime(2026, 12, 17, 1, 0)
    quiet = NS(id=1, prediction=NS(best_bet_routes='agree_ml_fav_quiet', best_bet_qualified_at=t,
                                   best_bet_flagged_at=None))
    mixed = NS(id=2, prediction=NS(best_bet_routes='agree_ml_not_fav,place_32_tdnowin', best_bet_qualified_at=t,
                                   best_bet_flagged_at=None))
    gap = NS(id=3, prediction=NS(best_bet_routes='agree_fav_ml_pf_2to3', best_bet_qualified_at=None,
                                 best_bet_flagged_at=None))
    race = NS(horses=[quiet, mixed, gap])
    appmod.set_race_best_bet_routes(race, [{'horse': gap, 'rules': [best_bet_rules.RULES_BY_KEY['agree_ml_gap']]}])
    assert quiet.prediction.best_bet_routes is None and quiet.prediction.best_bet_qualified_at is None
    assert mixed.prediction.best_bet_routes == 'place_32_tdnowin'
    assert gap.prediction.best_bet_routes == 'agree_ml_gap' and gap.prediction.best_bet_qualified_at is not None
