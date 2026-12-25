"""Run the real site on this machine with a made-up race card.

Nothing real is touched: a throwaway SQLite file, and every outside call from
the site is refused, except Ladbrokes, which gets made-up prices. Start it
through check.sh, not directly.

Prints one JSON line when ready: the address, the login cookie and page paths.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[4]
WORK = tempfile.mkdtemp(prefix='formanalyst-preview-')
# Set before app.py is imported, so the live database can never be used.
os.environ['DATABASE_URL'] = f'sqlite:///{WORK}/preview.db'
os.environ['PUNTINGFORM_API_KEY'] = 'preview'
os.environ['SECRET_KEY'] = 'preview-secret-key'
for name in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID', 'ANTHROPIC_API_KEY', 'RAILWAY_ENVIRONMENT'):
    os.environ.pop(name, None)
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

TRACK = 'Example Park'
TODAY = datetime.now(ZoneInfo('Australia/Melbourne')).date()
LADBROKES = {}      # race number -> payload


def _offline(self, method, url, params=None, **_kwargs):
    if 'api-affiliates.ladbrokes.com.au' not in url:
        raise requests.ConnectionError(f'preview: outside calls are off ({url.split("?")[0]})')
    if url.endswith('/racing/meetings'):
        today = (params or {}).get('date_from') == TODAY.isoformat()
        data = {'meetings': [] if not today else [{'name': TRACK, 'category': 'T', 'country': 'AUS', 'races': [
            {'id': f'preview-{number}', 'race_number': number, 'status': 'Open',
             'start_time': race['race']['start_time']} for number, race in LADBROKES.items()]}]}
    else:
        data = LADBROKES[int(url.rsplit('-', 1)[1])]
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response._content = json.dumps({'data': data}).encode()
    return response


requests.Session.request = _offline

import app as site  # noqa: E402
import first_starters  # noqa: E402
import ladbrokes  # noqa: E402
from models import Horse, Meeting, OraclePick, Prediction, Race, Result, UnratedRunner, User, db  # noqa: E402

# (name, analyzer score, ML chance, Ladbrokes price). A chance of None is a
# first starter; a price of 0 is a scratched horse.
RACES = [
    # 1: an ordinary race. The top pick is also the favourite, so Best Bets has a pick.
    ('Benchmark 64', '1200', [
        ('Copper Lantern', 96, .36, 2.6), ('Quiet Harbour', 81, .20, 4.8), ('Second Verse', 74, .15, 6.5),
        ('Paper Kite', 66, .10, 9), ('Salt And Smoke', 52, .08, 13), ('Old Tin Roof', 45, .06, 19),
        ('Gone Fishing', 38, .04, 0), ('Last Drinks', 20, .01, 101)]),
    # 2: first starters mixed in, one of them the favourite.
    ('Maiden', '1000', [
        ('River Stone', 88, .34, 4.2), ('Blue Verandah', 71, .27, 6), ('Slow Sunday', 55, .22, 9),
        ('Plain Sailing', 30, .17, 15), ('Brand New Star', None, None, 2.5), ('Late Scratching', 80, .25, 0),
        ('Second New Star', None, None, 3.6), ('Never Seen Before', None, None, 41)]),
    # 3: nobody has raced before.
    ('Maiden', '900', [
        ('First Timer A', None, None, 2.2), ('First Timer B', None, None, 4.5), ('First Timer C', None, None, 8),
        ('First Timer D', None, None, 21)]),
    # 4: a big field, long names and missing details, to stress the layout.
    ('Group 3 Three Year Old Fillies Set Weights', '1600',
     [(f'Extraordinarily Long Name {chr(65 + n)}', 95 - 5 * n, round((17 - n) / 153, 4), round(3.5 + 1.8 * n, 1))
      for n in range(16)]),
]


def _seed():
    db.create_all()
    user = User(username='preview', email='preview@example.com', password_hash='x', is_admin=True)
    db.session.add(user)
    db.session.flush()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ids = {}
    for label, day in (('past', TODAY - timedelta(days=1)), ('today', TODAY)):
        meeting = Meeting(user_id=user.id, meeting_name=f'{day:%y%m%d}_{TRACK}', track=TRACK, date=day)
        db.session.add(meeting)
        db.session.flush()
        ids[label] = meeting.id
        for number, (race_class, distance, runners) in enumerate(RACES, 1):
            start = now + timedelta(minutes=45 * number) - (timedelta(days=1) if label == 'past' else timedelta())
            ratings = [{'raceNo': number, 'tabNo': tab, 'pfaiRank': tab, 'timeRank': tab, 'weightClassRank': tab}
                       for tab in range(1, len(runners) + 1)]
            race = Race(meeting_id=meeting.id, race_number=number, race_class=race_class, distance=distance,
                        track_condition='good', start_time_utc=start.replace(tzinfo=None),
                        ratings_json={'payLoad': ratings})
            db.session.add(race)
            db.session.flush()
            ours, market = [], []
            top = max([r[2] for r in runners if r[2] is not None], default=0)
            for tab, (name, score, chance, price) in enumerate(runners, 1):
                bare = 'Long Name P' in name         # one runner with no jockey, trainer or notes
                rider, stable = (None, None) if bare else ('J Rider', 'T Trainer')
                market.append({'name': name, 'runner_number': tab, 'is_scratched': price == 0, 'barrier': tab,
                               'weight': '57.5', 'jockey': rider, 'trainer_name': stable,
                               'last_twenty_starts': '' if chance is None else '4x21',
                               'breeding': '3 g LONGISH SIRE NAME (IRE)-LONGISH DAM NAME (AUS)',
                               'flucs': [round(price * 1.1, 2), price] if price else [],
                               'favourite': price == min(r[3] for r in runners if r[3]),
                               'odds': {'fixed_win': price or None, 'fixed_place': round(1 + (price or 1) / 4, 2)}})
                if chance is None:
                    continue
                horse = Horse(race_id=race.id, horse_name=name, barrier=tab, weight=57.5, jockey=rider,
                              trainer=stable, form='4x21', is_scratched=price == 0,
                              csv_data={'horse number': str(tab), 'horse age': '3', 'horse sex': 'Gelding',
                                        'horse last10': '4x21'})
                db.session.add(horse)
                db.session.flush()
                ours.append({'name': name, 'tab': tab})
                db.session.add(Prediction(
                    horse_id=horse.id, score=score, analyzer_raw_score=score, pfai_score=score,
                    ml_score=round(100 * chance / top, 1), ml_win_probability=chance,
                    ml_scored_at=start.replace(tzinfo=None) - timedelta(hours=2),
                    predicted_odds='$%.2f' % (1 / max(chance, .005)), win_probability='%.1f%%' % (100 * chance),
                    notes=None if bare else '+20.0 : Jockey hot form\n+10.0 : Ran 2nd at this distance last start',
                    points_breakdown='[]' if bare else '[["Jockey - Hot Form (L100 25%+ SR)", 34.7], ["Form Price - Outsider ($15+)", -16.2]]'))
                if label == 'past':
                    db.session.add(Result(horse_id=horse.id, finish_position=0 if price == 0 else min(tab, 5),
                                          sp=price or None))
            db.session.commit()
            payload = {'race': {'status': 'Open', 'start_time': start.isoformat().replace('+00:00', 'Z')},
                       'runners': market}
            LADBROKES[number] = payload        # today is done last, so its start times are the ones kept
            first_starters.save(db.engine, race.id, ladbrokes.fetch_race_odds(f'preview-{number}'), ours,
                                datetime.utcnow())
            if label == 'past':          # first starters' results, saved apart from ours
                for n, r in enumerate(UnratedRunner.query.filter_by(race_id=race.id).order_by(UnratedRunner.id)):
                    r.finish_position, r.sp = [(1, r.price), (5, r.price), (0, None), (None, None)][n % 4]
                db.session.commit()
    today = datetime.utcnow().date()     # Oracle's paper bets, one of each skeptic answer
    for n, (verdict, reason, status, profit) in enumerate((
            ('keep', 'No late news found against it.', 'won', 2.4),
            ('drop', 'Horses we cannot rate, mostly first starters, hold 41% of the market.', 'lost', -1.0),
            ('recheck', 'Punters are leaving it: $3.00 out to $4.20.', 'pending', None),
            ('unchecked', 'The check took too long.', 'void', 0.0), (None, None, 'lost', -1.0))):
        db.session.add(OraclePick(pick_key=f'preview{n}', tipster='Oracle', sport='Racing', event=f'Preview Park R{n + 1}',
                                  event_date=today, selection=f'Paper Horse {n + 1}', odds=3.4, bookmaker='Ladbrokes',
                                  chance=0.33, status=status, profit_units=profit, skeptic_verdict=verdict,
                                  skeptic_reason=reason))
    db.session.commit()
    return user.get_id(), ids


def main():
    with site.app.app_context():
        user_id, ids = _seed()
    client = site.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = user_id
        session['_fresh'] = True
    name = site.app.config['SESSION_COOKIE_NAME']
    from werkzeug.serving import make_server
    server = make_server('127.0.0.1', 0, site.app, threaded=True)
    print(json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'cookie_name': name,
                      'cookie': client.get_cookie(name).value,
                      'today': ids['today'], 'past': ids['past']}), flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
