"""A rescore must score jockeys and trainers the same way the import does."""
import json
import re
import shutil
from datetime import datetime, timedelta

import pytest

import app as appmod
import scoring_integrity
from app import app, db
from models import Horse, Meeting, Prediction, Race, StrikeRate

HEADER = 'race number,horse name,horse jockey,horse trainer,distance,horse barrier,horse weight,form price'
CSV = HEADER + '\n1,Test Horse,Jye McNeil,J E McConachy,1200,3,57,5\n1,Other Horse,Mikayla Weir,C D Widdison,1200,4,57,6\n'
JOCKEYS = {'jye mcneil': {'L100Wins': 30, 'L100Runs': 100}, 'mikayla weir': {'L100Wins': 13, 'L100Runs': 100}}
TRAINERS = {'j e mcconachy': {'L100Wins': 23, 'L100Runs': 100}, 'c d widdison': {'L100Wins': 7, 'L100Runs': 100}}


@pytest.fixture(autouse=True)
def _tables():
    # Other test files drop every table when they finish.
    with app.app_context():
        db.create_all()


class _Down:
    ok = False
    status_code = 500


def _rescore(monkeypatch, rates):
    # This reads the database on a second connection. Tests share one in-memory
    # connection, so closing the second would undo the rescore's unsaved writes.
    monkeypatch.setattr(scoring_integrity, 'latest_calibration', lambda *a, **k: None)
    day = datetime.utcnow() + timedelta(days=2)
    name = f"{day:%y%m%d}_Testville"
    monkeypatch.setattr(appmod.pf_service, 'get_meetings_list',
                        lambda d: {'meetings': [{'track_name': 'Testville', 'meeting_id': 1}]})
    monkeypatch.setattr(appmod.pf_service, 'get_scratchings', lambda: [])
    monkeypatch.setattr(appmod.pf_service, 'get_fields_csv', lambda t, d: CSV)
    monkeypatch.setattr(appmod.pf_service, 'get_strike_rates', rates)
    monkeypatch.setattr(appmod.requests, 'get', lambda *a, **k: _Down())
    with app.test_request_context():
        meeting = Meeting(meeting_name=name, puntingform_id='Testville', user_id=1, date=day.date())
        db.session.add(meeting)
        db.session.flush()
        race = Race(meeting_id=meeting.id, race_number=1, track_condition='good',
                    start_time_utc=day)
        db.session.add(race)
        db.session.flush()
        for horse_name in ('Test Horse', 'Other Horse'):
            horse = Horse(race_id=race.id, horse_name=horse_name, csv_data={})
            db.session.add(horse)
            db.session.flush()
            db.session.add(Prediction(horse_id=horse.id, score=1.0))
        db.session.commit()
        try:
            response = appmod._update_scratchings_impl(meeting.id)
            body = (response[0] if isinstance(response, tuple) else response).get_json()
            assert body.get('success'), json.dumps(body)
            db.session.expire_all()
            return {h.horse_name: h.prediction.notes for h in Race.query.get(race.id).horses}
        finally:
            db.session.rollback()
            db.session.delete(Meeting.query.get(meeting.id))
            StrikeRate.query.delete()
            db.session.commit()


needs_node = pytest.mark.skipif(shutil.which('node') is None, reason='node is missing')


@needs_node
def test_rescore_keeps_jockey_and_trainer_points(monkeypatch):
    notes = _rescore(monkeypatch, lambda d, kind: JOCKEYS if kind == 'jockey' else TRAINERS)
    assert 'Jockey hot form' in notes['Test Horse']
    assert re.search(r'Trainer .*23\.0% L100', notes['Test Horse'])
    assert not any('Not Found in strike rate data' in n for n in notes.values())


@needs_node
def test_rescore_uses_saved_rates_when_puntingform_has_none(monkeypatch):
    with app.app_context():
        db.session.add(StrikeRate(type='jockey', jurisdiction=2, normalised_name='jye mcneil',
                                  name='Jye McNeil', l100_wins=30, l100_runs=100))
        db.session.commit()
    notes = _rescore(monkeypatch, lambda d, kind: {})
    assert 'Jockey hot form' in notes['Test Horse']
