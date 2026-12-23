"""Runners the market has that our cards do not: mostly first starters.

Race cards are built from PuntingForm's past-form file, and a horse that has
never raced has no past form, so it was missing from the card altogether.
Ladbrokes lists every runner. odds_ingest.py saves the ones we do not have
into unrated_runners each time it polls a race, and:

- the race pages show them under the rated runners, marked "First starter";
- their chance is the market's (no form score is made up for them);
- our own runners' shown chances shrink so the whole field adds up to 100%.

Stored scores and win probabilities are never changed. The shrink is worked
out when a page, value edge or stake is worked out.
"""
import logging
from datetime import datetime, timezone

import requests
from sqlalchemy import bindparam, inspect, text

from market_probability import fair_probabilities
from runner_names import FieldMatcher, clean_name, to_tab

log = logging.getLogger(__name__)

# Same statuses odds_ingest.py treats as "the market is gone", plus a failed fetch.
_NO_MARKET = {'abandoned', 'closed', 'final', 'finalised', 'interim', 'resulted', 'paying', 'error'}
_GONE = {'scratched', 'closed', 'inactive', 'unavailable', 'late scratching'}
# However much of the market is unrated, never shrink a rated runner to nothing.
MAX_SHARE = 0.95

# Best Bets are held back once unrated runners hold this much of the market.
# A caution line, not a proven money saver. Betfair starting prices, 1 Feb -
# 30 Nov 2026: at 30% or more the real favourite was a horse we do not rate in
# 318 of 498 races (64%), against 26 of 405 at 15-30% and none below that.
# Too few ML picks ran in those races (101) to say whether they win or lose.
HOLD_BACK_SHARE = 0.30

COLUMNS = ('tab_number', 'horse_name', 'barrier', 'weight', 'jockey', 'trainer', 'breeding',
           'first_starter', 'price', 'place_price', 'market_chance')


def _price(value):
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price > 1.0 else None


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _is_gone(runner):
    return (bool(runner.get('is_scratched')) or runner.get('is_available') is False
            or str(runner.get('status') or '').strip().lower() in _GONE)


def unrated_from_payload(payload, our_runners):
    """Active Ladbrokes runners that match none of ours, as dicts keyed by COLUMNS.

    our_runners: every runner we hold for the race, scratched or not, as dicts
    or objects with name and tab, or a ready FieldMatcher. market_chance is
    the market's fair chance (0-1) over the whole field, None with no price.
    """
    runners = [r for r in ((payload or {}).get('odds') or {}).values()
               if clean_name(r.get('name')) and not _is_gone(r)]
    if not runners:
        return []
    field = our_runners if isinstance(our_runners, FieldMatcher) else FieldMatcher(our_runners)
    prices = [_price(r.get('win')) for r in runners]
    fair = fair_probabilities(prices) if sum(p is not None for p in prices) >= 2 else [None] * len(prices)

    out = []
    for runner, price, chance in zip(runners, prices, fair):
        if field.match(runner.get('name'), runner.get('runner_number'))[0] is not None:
            continue
        starts = runner.get('last_starts')
        barrier = _number(runner.get('barrier'))
        out.append({
            'tab_number': to_tab(runner.get('runner_number')),
            'horse_name': str(runner.get('name')).strip()[:100],
            'barrier': int(barrier) if barrier else None,
            'weight': _number(runner.get('weight')),
            'jockey': str(runner.get('jockey') or '').strip()[:100],
            'trainer': str(runner.get('trainer') or '').strip()[:100],
            'breeding': str(runner.get('breeding') or '').strip()[:150],
            # Ladbrokes leaves the last-starts text blank for a horse yet to race.
            'first_starter': starts is not None and not str(starts).strip(),
            'price': price,
            'place_price': _price(runner.get('place')),
            'market_chance': float(chance) if chance is not None else None,
        })
    return out


def share(unrated):
    """How much of the market (0-1) the unrated runners hold."""
    total = sum(r.get('market_chance') or 0.0 for r in unrated or [])
    return min(max(total, 0.0), MAX_SHARE)


def ensure_table(engine):
    from models import UnratedRunner
    UnratedRunner.__table__.create(bind=engine, checkfirst=True)


def save(engine, race_id, payload, our_runners, captured_at):
    """Make the saved unrated runners of one race exactly what Ladbrokes shows now.

    A closed market or failed fetch changes nothing, so the last pre-race view
    stays. Returns how many are saved, or None when nothing was touched.
    """
    status = str((payload or {}).get('status') or '').strip().lower()
    if status in _NO_MARKET or not (payload or {}).get('odds'):
        return None
    rows = unrated_from_payload(payload, our_runners)
    names = ', '.join(('race_id', 'captured_at') + COLUMNS)
    slots = ', '.join(f':{c}' for c in ('race_id', 'captured_at') + COLUMNS)
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM unrated_runners WHERE race_id = :r'), {'r': race_id})
        if rows:
            conn.execute(text(f'INSERT INTO unrated_runners ({names}) VALUES ({slots})'),
                         [dict(row, race_id=race_id, captured_at=captured_at) for row in rows])
    return len(rows)


def for_races(session, race_ids):
    """{race_id: [saved unrated runners]}, shortest price first.

    Returns {} if they cannot be read: nothing that prices a race may fail
    because this table is missing. The query runs in a savepoint so a failure
    leaves the caller's transaction usable.
    """
    if not race_ids:
        return {}
    try:
        from models import UnratedRunner
        out = {}
        with session.begin_nested():
            for row in session.query(UnratedRunner).filter(UnratedRunner.race_id.in_(list(race_ids))).all():
                out.setdefault(row.race_id, []).append({c: getattr(row, c) for c in COLUMNS})
    except Exception as exc:
        log.warning('Could not read unrated runners: %s', exc)
        return {}
    for runners in out.values():
        runners.sort(key=lambda r: (r['price'] is None, r['price'] or 0, r['horse_name']))
    return out


def place_in_order(unrated, rated, percent_key):
    """Mark where each unrated runner sits among the rated ones: by win chance.

    rated: the race's runners in the order the page shows them. Sets 'before'
    on each unrated runner to the horse_id of the first active rated runner
    with a smaller shown chance, or None for the bottom of the table (nobody
    is smaller, or it has no market chance yet).
    """
    shown = []
    for horse in rated:
        try:
            shown.append((horse['horse_id'], float(str(horse.get(percent_key)).replace('%', ''))))
        except ValueError:
            continue      # scratched, or no chance shown
    for runner in unrated or []:
        chance = (runner.get('market_chance') or 0.0) * 100.0
        runner['before'] = next((hid for hid, percent in shown if percent < chance), None) if chance else None


def shrink_shown(odds_text, percent_text, keep):
    """The shown price and win % of a rated runner once unrated runners take their share.

    keep is 1 minus that share. ('$2.50', '40.0%', 0.8) -> ('$3.12', '32.0%').
    Text that is not a price or a percentage comes back unchanged.
    """
    if keep >= 1.0 or keep <= 0:
        return odds_text, percent_text
    try:
        odds_text = f"${float(str(odds_text).replace('$', '').replace(',', '')) / keep:.2f}"
    except ValueError:
        pass
    try:
        percent_text = f"{float(str(percent_text).replace('%', '')) * keep:.1f}%"
    except ValueError:
        pass
    return odds_text, percent_text


# ── Early: PuntingForm's own list of the field ───────────────────────────────
# Ladbrokes is only read within 6 hours of a race. PuntingForm's "fields" feed
# lists every runner, unraced ones included, as soon as the card is out, so the
# daily run uses it until Ladbrokes takes over. It has no market price.

FIELDS_URL = 'https://api.puntingform.com.au/v2/form/fields'


def fetch_fields(api_key, pf_meeting_id, timeout=60):
    """PuntingForm's races for one meeting, each with its full list of runners."""
    response = requests.get(FIELDS_URL, params={'meetingId': pf_meeting_id, 'raceNumber': 0, 'apiKey': api_key},
                            headers={'accept': 'application/json'}, timeout=timeout)
    if not response.ok:
        # Not raise_for_status: its text holds the URL, and the URL holds the key.
        raise RuntimeError(f'PuntingForm fields feed answered HTTP {response.status_code}')
    payload = (response.json() or {}).get('payLoad') or {}
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    return payload.get('races') or []


def _full_name(person):
    return str((person or {}).get('fullName') or '').strip()[:100]


def unrated_from_fields(race, our_runners, scratched_tabs=()):
    """Runners in one PuntingForm race that match none of ours, keyed by COLUMNS. No prices."""
    field = FieldMatcher(our_runners)
    out = []
    for runner in race.get('runners') or []:
        tab = to_tab(runner.get('tabNo'))
        if not clean_name(runner.get('name')) or tab in scratched_tabs or runner.get('emergencyIndicator'):
            continue
        if field.match(runner.get('name'), tab)[0] is not None:
            continue
        barrier = _number(runner.get('barrier'))
        parents = [str(runner.get(k) or '').strip() for k in ('sire', 'dam')]
        about = ' '.join(str(runner[k]) for k in ('age', 'sex') if runner.get(k))
        out.append({
            'tab_number': tab,
            'horse_name': str(runner.get('name')).strip()[:100],
            'barrier': int(barrier) if barrier else None,
            'weight': _number(runner.get('weight')),
            'jockey': _full_name(runner.get('jockey')),
            'trainer': _full_name(runner.get('trainer')),
            'breeding': f"{about} {'-'.join(p for p in parents if p)}".strip()[:150],
            'first_starter': str(runner.get('careerStarts')) == '0',
            'price': None, 'place_price': None, 'market_chance': None,
        })
    return out


def _start_utc(race):
    try:
        start = datetime.fromisoformat(str(race.get('startTimeUTC')).replace('Z', '+00:00'))
    except ValueError:
        return None
    return start.astimezone(timezone.utc).replace(tzinfo=None) if start.tzinfo else start


def add_from_fields(db, meeting, races, scratched=(), track_condition=None, now=None):
    """Put PuntingForm's unrated runners on one meeting's card. Returns (races added, runners shown).

    A race with no horse that has raced is not in the form file, so it is not
    in our database at all: it is added here with no rated runners. Races
    already read from Ladbrokes, or already started, are left alone.
    scratched: {(race number, TAB number)}. The caller commits.
    """
    from models import Horse, Race, UnratedRunner
    now = now or datetime.utcnow()
    ours = {r.race_number: r for r in Race.query.filter_by(meeting_id=meeting.id)}
    known_ids = [r.id for r in ours.values()]
    from_ladbrokes = {race_id for (race_id,) in db.session.query(UnratedRunner.race_id).filter(
        UnratedRunner.race_id.in_(known_ids), UnratedRunner.price.isnot(None))}
    if inspect(db.engine).has_table('live_odds_snapshots'):      # made by the odds job's first run
        from_ladbrokes |= {race_id for (race_id,) in db.session.execute(text(
            'SELECT DISTINCT race_id FROM live_odds_snapshots WHERE race_id IN :ids'
        ).bindparams(bindparam('ids', expanding=True)), {'ids': known_ids or [-1]})}

    added = shown = 0
    for pf_race in races:
        number = to_tab(pf_race.get('number'))
        start = _start_utc(pf_race)
        race = ours.get(number)
        if not number or (race is not None and race.id in from_ladbrokes):
            continue
        if (start or (race.start_time_utc if race else None) or now) <= now:
            continue          # started, or no start time to go by
        horses = Horse.query.filter_by(race_id=race.id).all() if race else []
        rows = unrated_from_fields(
            pf_race, [{'name': h.horse_name, 'tab': (h.csv_data or {}).get('horse number')} for h in horses],
            {tab for race_no, tab in scratched if race_no == number})
        if race is None:
            if not rows:
                continue
            # The form file leaves a race out only when nobody in it has raced.
            # Anything else is a feed fault: not ours to paper over.
            if not all(r['first_starter'] for r in rows):
                log.warning('%s R%s is not on our card but has horses that have raced: left out',
                            meeting.meeting_name, number)
                continue
            race = Race(meeting_id=meeting.id, race_number=number, distance=str(pf_race.get('distance') or ''),
                        race_class=str(pf_race.get('raceClass') or '')[:50], track_condition=track_condition,
                        start_time_utc=start)
            db.session.add(race)
            db.session.flush()
            added += 1
        UnratedRunner.query.filter_by(race_id=race.id).delete()
        db.session.add_all([UnratedRunner(race_id=race.id, captured_at=now, **row) for row in rows])
        shown += len(rows)
    return added, shown
