"""Save tote dividends (Win, Place, Quinella, Exacta, Trifecta, First Four)
for our races, from Ladbrokes, into the race_dividends table.

Ladbrokes' race page (/racing/events/<id>) lists every dividend once a race is
final. It only keeps about two weeks of races, so dividends must be saved
while they are there.

Two sources:
  1. Live: each of our resulted races from the last LIVE_DAYS days that has
     no dividends saved yet is matched to its Ladbrokes race (venue, date,
     race number) and its final dividends are saved. Races that are not final
     yet are tried again on the next run.
  2. Backfill: data/ladbrokes_dividends_*.json files, captured from the same
     page, cover races from before this job existed (from 2 Dec 2026). Each
     run saves any of their races we still have no dividends for.

Only final dividends are saved, never interim ones. Each race is saved once.
results_settle.py runs this after settling results.

Run:  python exotic_dividends.py              # last 14 days + backfill files
      python exotic_dividends.py --days 3
      python exotic_dividends.py --no-backfill
"""
import argparse
import glob
import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta

from sqlalchemy import text

log = logging.getLogger('exotic_dividends')

LIVE_DAYS = 14
BACKFILL_GLOB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'ladbrokes_dividends_*.json')


# ─────────────────────────────────────────────
# Parsing
# ─────────────────────────────────────────────
def _num(value):
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def runners_key(positions):
    """'12-7-11' from Ladbrokes positions, in finishing (or leg) order."""
    items = []
    for p in positions or []:
        try:
            items.append((int(p.get('position') or 0), int(p.get('runner_number') or 0)))
        except (TypeError, ValueError, AttributeError):
            continue
    return '-'.join(str(n) for _, n in sorted(items))


def parse_dividends(dividends):
    """Final dividends as rows ready to save. Interim and empty ones are dropped."""
    rows, seen = [], set()
    for d in dividends or []:
        if not isinstance(d, dict):
            continue
        if str(d.get('status') or '').strip().lower() != 'final':
            continue
        product = str(d.get('product_name') or '').strip()[:40]
        if not product:
            continue
        row = {
            'product': product,
            'tote': str(d.get('tote') or '').strip()[:10],
            'runners': runners_key(d.get('positions'))[:60],
            'dividend': _num(d.get('dividend')),
            'pool_size': _num(d.get('pool_size')),
            'jackpot_size': _num(d.get('jackpot_size')),
            'status': 'Final',
        }
        key = (row['product'], row['tote'], row['runners'])
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    return rows


# ─────────────────────────────────────────────
# Matching our races to Ladbrokes
# ─────────────────────────────────────────────
def _clean_venue(name):
    s = str(name or '').lower().strip()
    s = re.sub(r"['\-]", ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def pick_meeting(lb_meetings, track):
    """The Ladbrokes meeting for our track: an exact name first, else the loose match."""
    from ladbrokes import _venues_match
    want = _clean_venue(track)
    if not want:
        return None
    for m in lb_meetings or []:
        if _clean_venue(m.get('name') or m.get('meeting_name')) == want:
            return m
    for m in lb_meetings or []:
        if _venues_match(m.get('name') or m.get('meeting_name') or '', track):
            return m
    return None


def track_of_meeting(row):
    """Same as app._track_from_meeting, for a plain row."""
    name = row.get('meeting_name') or ''
    return row.get('track') or row.get('puntingform_id') or (name.split('_', 1)[1] if '_' in name else name)


def _day_of(row):
    from bsp_import import meeting_day
    day = meeting_day(row.get('date'), row.get('meeting_name'))
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day[:10])
        except ValueError:
            return None
    return day


# ─────────────────────────────────────────────
# Database
# ─────────────────────────────────────────────
def ensure_table(engine):
    """The web app creates the table on start; cron jobs may run before it does."""
    from models import RaceDividend
    RaceDividend.__table__.create(bind=engine, checkfirst=True)


def races_without_dividends(conn, first_day, last_day):
    """Our resulted races between the two days (Melbourne) with no dividends saved."""
    rows = conn.execute(text("""
        SELECT r.id AS race_id, r.race_number, m.id AS meeting_id, m.meeting_name,
               m.date, m.track, m.puntingform_id
        FROM races r JOIN meetings m ON m.id = r.meeting_id
        WHERE NOT EXISTS (SELECT 1 FROM race_dividends d WHERE d.race_id = r.id)
          AND EXISTS (SELECT 1 FROM horses h JOIN results res ON res.horse_id = h.id
                      WHERE h.race_id = r.id AND res.finish_position > 0)
          AND (m.date IS NULL OR (m.date >= :first AND m.date <= :last))
    """), {'first': first_day, 'last': last_day}).mappings().all()
    picked = []
    for row in rows:
        row = dict(row)
        day = _day_of(row)
        if day and first_day <= day <= last_day:
            row['day'] = day
            picked.append(row)
    return picked


def save_race(conn, race_id, rows, event_id=None, source='live', now=None):
    """Insert a race's dividends. Returns how many rows were new."""
    now = now or datetime.utcnow()
    added = 0
    for row in rows:
        result = conn.execute(text("""
            INSERT INTO race_dividends (race_id, product, tote, runners, dividend, pool_size,
                                        jackpot_size, status, ladbrokes_event_id, source, fetched_at)
            VALUES (:race_id, :product, :tote, :runners, :dividend, :pool_size,
                    :jackpot_size, :status, :event_id, :source, :now)
            ON CONFLICT (race_id, product, tote, runners) DO NOTHING
        """), {**row, 'race_id': race_id, 'event_id': event_id, 'source': source, 'now': now})
        added += result.rowcount or 0
    return added


# ─────────────────────────────────────────────
# The two sources
# ─────────────────────────────────────────────
def _group_by_day_and_track(races):
    groups = {}
    for race in races:
        groups.setdefault((race['day'], track_of_meeting(race)), []).append(race)
    return groups


def save_live(engine, days=LIVE_DAYS, today=None, fetch_meetings=None, fetch_event=None):
    """Fetch and save dividends for recent races that have none. Returns a summary."""
    from scoring_integrity import melbourne_today
    if fetch_meetings is None or fetch_event is None:
        from ladbrokes import fetch_race_event, fetch_todays_meetings
        fetch_meetings = fetch_meetings or fetch_todays_meetings
        fetch_event = fetch_event or fetch_race_event
    today = today or melbourne_today()
    summary = {'checked': 0, 'saved_races': 0, 'rows': 0, 'not_final': 0, 'no_match': []}
    with engine.connect() as conn:
        races = races_without_dividends(conn, today - timedelta(days=days), today)
    for (day, track), group in sorted(_group_by_day_and_track(races).items(), key=lambda kv: (kv[0][0], kv[0][1] or '')):
        meeting = pick_meeting(fetch_meetings(day.isoformat()), track)
        for race in group:
            summary['checked'] += 1
            lb_race = None
            for r in (meeting or {}).get('races') or []:
                if r.get('race_number') == race['race_number']:
                    lb_race = r
                    break
            if not lb_race or not lb_race.get('id'):
                summary['no_match'].append(f"{day} {track} R{race['race_number']}")
                continue
            rows = parse_dividends((fetch_event(lb_race['id']) or {}).get('dividends'))
            if not rows:
                summary['not_final'] += 1
                continue
            with engine.begin() as conn:
                summary['rows'] += save_race(conn, race['race_id'], rows, lb_race['id'], 'live')
            summary['saved_races'] += 1
    return summary


def load_backfill(paths=None):
    """Races from the saved Ladbrokes files: [{date, meeting_name, race_number, event_id, dividends}]."""
    races = []
    for path in sorted(paths if paths is not None else glob.glob(BACKFILL_GLOB)):
        try:
            with open(path) as fh:
                races.extend(json.load(fh).get('races') or [])
        except (OSError, ValueError) as exc:
            log.warning('Could not read backfill file %s: %s', path, exc)
    return races


def save_backfill(engine, saved=None):
    """Save dividends from the backfill files for any of our races still without them."""
    saved = load_backfill() if saved is None else saved
    summary = {'saved_races': 0, 'rows': 0}
    days = sorted({s.get('date') for s in saved if s.get('date')})
    if not days:
        return summary
    by_day = {}
    for s in saved:
        by_day.setdefault(s.get('date'), []).append(s)
    with engine.connect() as conn:
        races = races_without_dividends(conn, date.fromisoformat(days[0]), date.fromisoformat(days[-1]))
    for (day, track), group in _group_by_day_and_track(races).items():
        entries = by_day.get(day.isoformat()) or []
        meetings = {}
        for e in entries:
            meetings.setdefault(e.get('meeting_name') or '', []).append(e)
        meeting = pick_meeting([{'name': n} for n in meetings], track)
        if not meeting:
            continue
        for race in group:
            entry = next((e for e in meetings[meeting['name']] if e.get('race_number') == race['race_number']), None)
            rows = parse_dividends((entry or {}).get('dividends'))
            if not rows:
                continue
            with engine.begin() as conn:
                summary['rows'] += save_race(conn, race['race_id'], rows, entry.get('event_id'), 'backfill')
            summary['saved_races'] += 1
    return summary


def run(engine, days=LIVE_DAYS, backfill=True):
    """Backfill first (cheap, no network), then live. Errors are logged, not raised."""
    try:
        ensure_table(engine)
    except Exception:
        log.exception('Could not create the race_dividends table')
        return
    if backfill:
        try:
            s = save_backfill(engine)
            log.info('Dividends backfill: %s races saved (%s rows)', s['saved_races'], s['rows'])
        except Exception:
            log.exception('Dividends backfill failed')
    try:
        s = save_live(engine, days=days)
        log.info('Dividends live: %s races checked, %s saved (%s rows), %s not final yet, %s not found on Ladbrokes',
                 s['checked'], s['saved_races'], s['rows'], s['not_final'], len(s['no_match']))
        for item in s['no_match'][:20]:
            log.info('   not found on Ladbrokes: %s', item)
    except Exception:
        log.exception('Dividends live fetch failed')


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', stream=sys.stdout)
    parser = argparse.ArgumentParser(description='Save tote dividends from Ladbrokes.')
    parser.add_argument('--days', type=int, default=LIVE_DAYS, help='Look back this many days (Melbourne).')
    parser.add_argument('--no-backfill', action='store_true', help='Skip the saved backfill files.')
    args = parser.parse_args(argv)
    from bsp_import import get_engine
    run(get_engine(), days=args.days, backfill=not args.no_backfill)


if __name__ == '__main__':
    main()
