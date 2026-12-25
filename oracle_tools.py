"""What Oracle can look at and write down.

It reads the site's data through the chat assistant's tools, a set of health
checks, the edge finder and (stage 3) SQL on a login that can only read the
tables in READABLE_TABLES. The only things it can write are its own notes,
ideas and paper bets. Nothing here places a bet or changes the site.

Stages, switched by the owner on Telegram:
    1  chat, site checks, memory, morning brief
    2  web news, bet pricing, edge alerts, paper bets and tipster scores
    3  its own questions of the data, idea testing, night review
    4  reads the site's code and suggests improvements
"""
import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, text

import oracle_store as store
from models import Meeting, OracleIdea, OracleNote, OraclePick, db
from scoring_integrity import MELBOURNE_TZ, melbourne_today

log = logging.getLogger('oracle')

# Sites whose own rules refuse bots or allow personal use only (terms and robots.txt read 22 Dec 2026).
BLOCKED_SITES = ['punters.com.au', 'racenet.com.au', 'racingaustralia.horse', 'racing.com', 'racingnsw.com.au']

READABLE_TABLES = (
    'meetings', 'races', 'horses', 'predictions', 'results', 'race_dividends', 'components', 'strike_rates',
    'strike_rate_snapshots', 'score_history', 'pattern_rules', 'pattern_finder_runs', 'live_odds_snapshots',
    'betfair_prices', 'calibration_runs', 'data_check_runs', 'horse_form_scores', 'ml_pipeline_alerts',
    'bet_alerts_sent', 'afl_games', 'afl_standings', 'afl_player_stats', 'afl_player_props', 'afl_match_markets',
    'afl_model_selections', 'afl_sync_log', 'afl_game_weather', 'mma_fighters', 'mma_events', 'mma_fights',
    'mma_predictions', 'mma_fight_odds', 'mma_tracked_edges', 'oracle_ideas', 'oracle_picks',
)
SQL_MAX_ROWS = 200
SQL_MAX_CELL = 300
SQL_TIMEOUT_MS = 20000
CODE_ROOT = Path(__file__).resolve().parent
CODE_SUFFIXES = {'.py', '.js', '.html', '.md', '.sql', '.css'}
EDGE_PRICE_MAX_AGE = timedelta(hours=24)


# ── Site health (watchdog) ──────────────────────────────────────────────────

def _age(moment):
    """'35 minutes ago' for a naive UTC time."""
    if moment is None:
        return 'never'
    if getattr(moment, 'tzinfo', None):
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    minutes = max(0, round((datetime.utcnow() - moment).total_seconds() / 60))
    if minutes < 120:
        return f'{minutes} minutes ago'
    return f'{minutes / 60:.0f} hours ago' if minutes < 72 * 60 else f'{minutes / 1440:.0f} days ago'


def site_health():
    """Facts about whether each part of the site is up to date. Claude judges them."""
    today = melbourne_today()
    out = {'checked_at_melbourne': datetime.now(MELBOURNE_TZ).strftime('%A %d %B %Y %H:%M')}

    def rows(sql, **params):
        return [dict(r) for r in db.session.execute(text(sql), params).mappings().all()]

    def check(name, fn):
        try:
            out[name] = fn()
        except Exception as exc:
            db.session.rollback()
            out[name] = f'could not check ({type(exc).__name__})'

    def racing_today():
        return rows("""
            SELECT m.meeting_name AS meeting, COUNT(DISTINCT rc.id) AS races,
                   SUM(CASE WHEN COALESCE(h.is_scratched, FALSE) THEN 0 ELSE 1 END) AS runners,
                   SUM(CASE WHEN COALESCE(h.is_scratched, FALSE) THEN 1 ELSE 0 END) AS scratched,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE) AND p.score IS NULL THEN 1 ELSE 0 END)
                       AS runners_without_analyzer_score,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE) AND p.ml_win_probability IS NULL THEN 1 ELSE 0 END)
                       AS runners_without_ml_chance,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE) AND h.barrier IS NULL THEN 1 ELSE 0 END)
                       AS runners_without_barrier,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE) AND COALESCE(
                       NULLIF(h.csv_data->>'runningPosition', ''), NULLIF(h.csv_data->>'runningposition', '')) IS NULL
                       THEN 1 ELSE 0 END) AS runners_without_speed_map,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE)
                       AND p.notes LIKE '%Jockey Not Found in strike rate data%' THEN 1 ELSE 0 END)
                       AS runners_with_jockey_not_found,
                   SUM(CASE WHEN NOT COALESCE(h.is_scratched, FALSE)
                       AND p.notes LIKE '%Trainer Not Found in strike rate data%' THEN 1 ELSE 0 END)
                       AS runners_with_trainer_not_found
            FROM meetings m JOIN races rc ON rc.meeting_id = m.id JOIN horses h ON h.race_id = rc.id
            LEFT JOIN predictions p ON p.horse_id = h.id
            WHERE m.date = :d GROUP BY m.meeting_name ORDER BY m.meeting_name""", d=today)

    def missing_results():
        found = rows("""
            SELECT rc.id AS race_id, m.date, m.meeting_name AS meeting, rc.race_number AS race,
                   SUM(CASE WHEN COALESCE(h.is_scratched, FALSE) OR r.finish_position = 0 THEN 0 ELSE 1 END) AS runners,
                   SUM(CASE WHEN r.finish_position >= 1 THEN 1 ELSE 0 END) AS with_finish,
                   SUM(CASE WHEN r.finish_position = 1 THEN 1 ELSE 0 END) AS winners,
                   SUM(CASE WHEN r.finish_position >= 1 AND COALESCE(r.sp, 0) <= 1 THEN 1 ELSE 0 END) AS without_sp
            FROM meetings m JOIN races rc ON rc.meeting_id = m.id
            LEFT JOIN horses h ON h.race_id = rc.id LEFT JOIN results r ON r.horse_id = h.id
            WHERE m.date >= :a AND m.date < :b
              AND EXISTS (SELECT 1 FROM horses h3 WHERE h3.race_id = rc.id)  -- not a race of first starters
              AND (COALESCE(rc.results_incomplete, FALSE) OR NOT EXISTS (
                SELECT 1 FROM horses h2 JOIN results r2 ON r2.horse_id = h2.id
                WHERE h2.race_id = rc.id AND r2.finish_position = 1))
            GROUP BY m.date, m.meeting_name, rc.id, rc.race_number
            ORDER BY m.date DESC, m.meeting_name, rc.race_number""", a=today - timedelta(days=4), b=today)
        import first_starters
        unrated = first_starters.for_races(db.session, [row['race_id'] for row in found])
        meetings = {}
        for row in found:
            ran = [r for r in unrated.get(row['race_id'], []) if r['finish_position']]
            winner = next((r for r in ran if r['finish_position'] == 1), None)
            if not row['with_finish']:
                why = 'no results' if row['runners'] else 'every runner is marked scratched'
            elif not row['winners'] and winner:
                why = (f"won by {'a first starter' if winner['first_starter'] else 'a horse with no form file'}, "
                       f"{winner['horse_name']}" + (f" (${winner['sp']:.2f})" if winner['sp'] else ''))
            elif not row['winners']:
                why = 'no winner saved'
            elif row['with_finish'] < row['runners']:
                why = f"{row['runners'] - row['with_finish']} of {row['runners']} runners have no finish"
            elif row['without_sp']:
                why = f"{row['without_sp']} of {row['with_finish']} finishers have no starting price"
            elif ran:
                why = f"{len(ran)} runner(s) we do not rate, mostly first starters, took part: left out of the stats"
            else:
                why = 'flagged incomplete: prices or finishes do not add up, or Betfair disagrees'
            meetings.setdefault(row['meeting'], {})[f"R{row['race']}"] = why
        return meetings or 'none missing'

    def saved_data_checks():
        import data_checks
        return data_checks.latest_failures(db.session) or 'all passed'

    check('racing_today', racing_today)
    check('last_four_days_missing_results', missing_results)
    check('saved_form_checks', saved_data_checks)
    check('racing_odds_last_saved', lambda: _age(db.session.execute(text(
        'SELECT MAX(captured_at) FROM live_odds_snapshots')).scalar()))
    check('last_best_bets_telegram_alert', lambda: _age(db.session.execute(text(
        'SELECT MAX(sent_at) FROM bet_alerts_sent')).scalar()))
    check('ml_model', lambda: rows(
        "SELECT model_name, model_type, updated_at FROM backtest_best_model WHERE is_active = TRUE") or 'NO ACTIVE MODEL')
    check('ml_daily_refit', lambda: rows(
        'SELECT trained_through, is_usable, created_at FROM ml_daily_refit ORDER BY id DESC LIMIT 1') or 'none')
    check('ml_open_alerts', lambda: rows(
        'SELECT severity, message, updated_at FROM ml_pipeline_alerts WHERE resolved_at IS NULL '
        'ORDER BY id DESC LIMIT 10') or 'none')
    check('ufc_odds_last_saved', lambda: _age(db.session.execute(text(
        'SELECT MAX(fetched_at) FROM mma_fight_odds')).scalar()))
    check('ufc_next_events', lambda: rows("""
        SELECT e.name, e.date, COUNT(f.id) AS fights, COUNT(p.id) AS fights_with_prediction
        FROM mma_events e JOIN mma_fights f ON f.event_id = e.id AND COALESCE(f.is_active, TRUE)
        LEFT JOIN mma_predictions p ON p.fight_id = f.id
        WHERE e.date >= :d GROUP BY e.id, e.name, e.date ORDER BY e.date LIMIT 3""", d=today) or 'none listed')
    check('afl_last_syncs', lambda: rows(
        'SELECT source, MAX(synced_at) AS last_sync FROM afl_sync_log GROUP BY source ORDER BY source'))
    out['good_to_know'] = ('Normal: racing odds are saved every 5 minutes only near races; UFC syncs weekly on '
                           'Monday; AFL syncs monthly out of season (October to February); no ML model means no ML picks. A race "won by a first starter", or left out because '
                           'first starters took part, has its results saved and needs no fixing.')
    return out


# ── Edges (racing, UFC, AFL) ────────────────────────────────────────────────

def racing_edges(day=None, race_ids=None):
    """The ML's top pick in each priced race, with the bet maths on the live price.

    Only the top pick: backing every horse the ML rated above its price lost
    20-35% in testing (docs/strategy-rethink-todo.md, 16 Oct 2026).
    """
    from ml_predict import MARKET_PROBABILITY_METHOD_SHIN, compute_live_market_edges_for_meeting
    out = []
    for meeting in Meeting.query.filter(Meeting.date == (day or melbourne_today())).all():
        races = [r for r in meeting.races if race_ids is None or r.id in race_ids]
        if not races:
            continue
        edges, _ = compute_live_market_edges_for_meeting(meeting.id, db.session)
        for race in races:
            rated = [(edges[h.id]['ml_fair_probability_pct'], h) for h in race.horses
                     if h.id in edges and edges[h.id].get('ml_fair_probability_pct')]
            if not rated:
                continue
            chance, horse = max(rated, key=lambda item: item[0])
            info = edges[horse.id]
            track = meeting.track or (meeting.meeting_name or '').split('_', 1)[-1]
            out.append({'sport': 'Racing', 'event': f'{track} R{race.race_number}', 'event_date': meeting.date,
                        'selection': horse.horse_name, 'bookmaker': 'Ladbrokes', 'horse_id': horse.id,
                        'race_id': race.id, 'price_seen': _age(info.get('captured_at')), 'chance': chance / 100,
                        'price_at': info.get('captured_at'),
                        'whole_field_priced': info.get('market_probability_method') == MARKET_PROBABILITY_METHOD_SHIN,
                        **store.price_bet(chance / 100, info['market_price'])})
    return out


def ufc_edges():
    """UFC picks the Edge Finder calls value, when the saved odds are under a day old."""
    import mma_tracking
    fetched = db.session.execute(text('SELECT MAX(fetched_at) FROM mma_fight_odds')).scalar()
    if fetched is None or datetime.utcnow() - fetched > EDGE_PRICE_MAX_AGE:
        return []
    bets, _ = mma_tracking.load_edge_bets(db.session)
    out = []
    for bet in bets:
        start = bet.get('_commence')
        if bet['recommendation'] != 'value' or start is None or start <= datetime.utcnow():
            continue
        out.append({'sport': 'UFC', 'event': f"{bet['event_name']}: {bet['fighter']} v {bet['opponent']}",
                    'event_date': start.replace(tzinfo=timezone.utc).astimezone(MELBOURNE_TZ).date(),
                    'selection': bet['fighter'], 'bookmaker': bet['bookmaker'], 'ref_id': bet['fight_id'],
                    'price_seen': _age(fetched), 'price_at': fetched, 'chance': bet['model_prob'] / 100,
                    **store.price_bet(bet['model_prob'] / 100, bet['odds'])})
    return out


def afl_edges():
    """AFL player picks the site has saved in the last day for games still to start."""
    import afl_calibration
    rows = db.session.execute(text("""
        SELECT id, created_at, commence_time, home_team, away_team, player_name, market, line_type, line, odds,
               bookmaker, model_prob
        FROM afl_model_selections
        WHERE COALESCE(result, 'pending') = 'pending' AND commence_time > :now AND created_at >= :since
          AND odds > 1 AND model_prob IS NOT NULL"""),
        {'now': datetime.utcnow(), 'since': datetime.utcnow() - EDGE_PRICE_MAX_AGE}).mappings().all()
    out = []
    for r in rows:
        chance = afl_calibration.apply(float(r['model_prob']) / 100, afl_calibration.coefficients(db, r['line_type']))
        what = str(r['market']).replace('player_', '').replace('_', ' ')
        out.append({'sport': 'AFL', 'event': f"{r['home_team']} v {r['away_team']}",
                    'event_date': r['commence_time'].replace(tzinfo=timezone.utc).astimezone(MELBOURNE_TZ).date(),
                    'selection': f"{r['player_name']} {str(r['line_type']).lower()} {r['line']:g} {what}",
                    'bookmaker': r['bookmaker'], 'ref_id': r['id'], 'price_seen': _age(r['created_at']),
                    'price_at': r['created_at'],
                    'chance': chance, **store.price_bet(chance, r['odds'])})
    return out


def find_edges(sport=None):
    out = {}
    for name, fn in (('Racing', racing_edges), ('UFC', ufc_edges), ('AFL', afl_edges)):
        if sport and sport != name:
            continue
        try:
            out[name] = sorted(fn(), key=lambda e: -e['edge_pct'])[:40]
        except Exception as exc:
            db.session.rollback()
            log.warning('Edges for %s failed: %s', name, type(exc).__name__)
            out[name] = f'could not work out ({type(exc).__name__})'
    out['how_to_read'] = ('verdict "bet" = chance x odds beats 1 by 3% to 30%; "recheck" = the gap is so big a '
                          'mistake is likely; "no bet" = price too short. Racing covers only the ML top pick in '
                          'races priced in the last 15 minutes.')
    return out


# ── Paper bets and tips ─────────────────────────────────────────────────────

def _find_runner(day, track, race_number, horse):
    from runner_names import clean_name, same_horse
    for meeting in Meeting.query.filter(Meeting.date == day).all():
        name = f"{meeting.track or ''} {meeting.meeting_name or ''}".lower()
        if track.lower().strip() not in name:
            continue
        for race in meeting.races:
            if race.race_number != race_number:
                continue
            wanted = clean_name(horse)
            exact = [h for h in race.horses if clean_name(h.horse_name) == wanted]
            for h in exact or [h for h in race.horses if same_horse(clean_name(h.horse_name), wanted)]:
                return meeting, race, h
    return None


def record_pick(tipster, sport, event, event_date, selection, odds, source=None, chance_pct=None,
                track=None, race_number=None, bookmaker=None):
    """Write down a tip or Oracle's own paper bet, before the event only."""
    from scoring_integrity import race_has_started
    try:
        day = date.fromisoformat(event_date)
    except ValueError:
        return {'error': 'event_date must be YYYY-MM-DD'}
    if not 1.01 <= odds <= 1000:
        return {'error': 'odds must be decimal odds between 1.01 and 1000'}
    if chance_pct is not None and not 0 < chance_pct < 100:
        return {'error': 'chance_pct must be between 0 and 100'}
    horse_id = None
    if sport == 'Racing':
        if not track or not race_number:
            return {'error': 'a racing tip needs track and race_number'}
        found = _find_runner(day, track, race_number, selection)
        if not found:
            return {'error': 'that runner is not on the site for that track, race and date; not recorded'}
        meeting, race, horse = found
        started, why = race_has_started(race, meeting, allow_network=True)
        if started or horse.is_scratched:
            return {'error': f"not recorded: {'scratched' if horse.is_scratched else why}"}
        horse_id, selection = horse.id, horse.horse_name
        event = f"{meeting.track or track} R{race_number}"
    elif day <= melbourne_today():
        return {'error': 'not recorded: AFL and UFC tips must be written down at least a day before the event'}
    who = 'Oracle' if tipster.strip().lower() == 'oracle' else tipster.strip()[:100]
    where = f'horse{horse_id}' if horse_id else f'{day}:{event}:{selection}'.lower()
    pick = store.add_pick(pick_key=f'{who.lower()}:{where}'[:200], tipster=who, sport=sport, event=event[:200],
                          event_date=day, selection=selection[:200], odds=odds,
                          chance=chance_pct / 100 if chance_pct else None, source=(source or '')[:500] or None,
                          horse_id=horse_id, bookmaker=(bookmaker or '')[:100] or None)
    return {'recorded': True, 'pick_id': pick.id} if pick else {'recorded': False, 'why': 'already written down'}


def settle_tip(pick_id, result, evidence):
    """AFL and UFC tips only; racing is settled from the site's own results."""
    pick = db.session.get(OraclePick, pick_id)
    if not pick or pick.status != 'pending':
        return {'error': 'no such unfinished pick'}
    if pick.horse_id or pick.ref_id:
        return {'error': 'this one is settled from the results on the site'}
    if pick.event_date >= melbourne_today():
        return {'error': 'too early to settle'}
    store.finish_pick(pick, result, evidence)
    db.session.commit()
    return {'settled': True}


def list_picks(status=None, tipster=None):
    q = OraclePick.query
    if status:
        q = q.filter_by(status=status)
    if tipster:
        q = q.filter(OraclePick.tipster.ilike(f'%{tipster}%'))
    return {'record': store.picks_record(), 'skeptic_record': store.skeptic_record(), 'picks': [{
        'id': p.id, 'tipster': p.tipster, 'sport': p.sport, 'event': p.event, 'date': p.event_date.isoformat(),
        'selection': p.selection, 'odds': p.odds, 'chance': p.chance, 'status': p.status,
        'profit': p.profit_units, 'source': p.source, 'skeptic': p.skeptic_verdict,
        'skeptic_reason': p.skeptic_reason} for p in q.order_by(OraclePick.id.desc()).limit(80).all()]}


# ── Read-only SQL and idea testing ──────────────────────────────────────────

_reader = None
READER_ROLE = 'oracle_reader'


def setup_reader(url):
    """Make a database login that can only read READABLE_TABLES, and connect with it.

    The password is new each start and never stored. Returns True when ready;
    without it the SQL tools stay off rather than use the main login.
    """
    global _reader
    from sqlalchemy.engine import make_url
    address = make_url(url)
    if not address.drivername.startswith('postgres'):
        return False
    password = secrets.token_urlsafe(32)      # letters, digits, - and _ only
    try:
        with db.engine.begin() as conn:
            conn.execute(text('SELECT pg_advisory_xact_lock(7243901)'))
            exists = conn.execute(text('SELECT 1 FROM pg_roles WHERE rolname = :r'), {'r': READER_ROLE}).scalar()
            conn.exec_driver_sql(f"{'ALTER' if exists else 'CREATE'} ROLE {READER_ROLE} WITH LOGIN NOSUPERUSER "
                                 f"NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 5 PASSWORD '{password}'")
            conn.exec_driver_sql(f'ALTER ROLE {READER_ROLE} SET default_transaction_read_only = on')
            conn.exec_driver_sql(f'GRANT USAGE ON SCHEMA public TO {READER_ROLE}')
            conn.exec_driver_sql(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {READER_ROLE}')
            for table in READABLE_TABLES:
                if conn.execute(text('SELECT to_regclass(:t)'), {'t': f'public.{table}'}).scalar():
                    conn.exec_driver_sql(f'GRANT SELECT ON public.{table} TO {READER_ROLE}')
        engine = create_engine(address.set(username=READER_ROLE, password=password), pool_size=1, max_overflow=1,
                               pool_pre_ping=True)
        with engine.connect() as conn:
            conn.execute(text('SELECT 1'))
    except Exception as exc:
        log.error('Oracle read-only login not available, SQL tools off: %s', type(exc).__name__)
        return False
    _reader = engine
    return True


def clean_select(sql):
    """One SELECT statement, or ValueError. The login's own limits are the real guard."""
    sql = (sql or '').strip().rstrip(';').strip()
    if not re.match(r'(?is)^(select|with)\b', sql):
        raise ValueError('only a SELECT is allowed')
    if ';' in sql:
        raise ValueError('one statement only, and no semicolons')
    return sql


def run_select(sql, max_rows=SQL_MAX_ROWS):
    """(columns, rows) on the read-only login."""
    if _reader is None:
        raise ValueError('data questions are not available here (no read-only database login)')
    sql = clean_select(sql)
    with _reader.connect() as conn:
        conn.exec_driver_sql('SET TRANSACTION READ ONLY')
        conn.exec_driver_sql(f'SET LOCAL statement_timeout = {SQL_TIMEOUT_MS}')
        # no_parameters: a % in the question (LIKE 'x%') is text, not a placeholder.
        result = conn.execution_options(no_parameters=True).exec_driver_sql(sql)
        columns, rows = list(result.keys()), result.fetchmany(max_rows + 1)
        conn.rollback()
    return columns, [tuple(r) for r in rows]


def query_database(sql):
    try:
        columns, rows = run_select(sql)
    except ValueError as exc:
        return {'error': str(exc)}
    except Exception as exc:
        return {'error': str(getattr(exc, 'orig', exc))[:500]}
    cell = lambda v: v if isinstance(v, (int, float, bool, type(None))) else str(v)[:SQL_MAX_CELL]
    return {'columns': columns, 'rows': [[cell(v) for v in r] for r in rows[:SQL_MAX_ROWS]],
            'more_rows_not_shown': len(rows) > SQL_MAX_ROWS}


def describe_table(table):
    if table not in READABLE_TABLES:
        return {'error': 'not a readable table', 'tables': list(READABLE_TABLES)}
    return query_database("SELECT column_name, data_type FROM information_schema.columns "
                          f"WHERE table_schema = 'public' AND table_name = '{table}' ORDER BY ordinal_position")


def _bets_from(sql, where, side, price_basis):
    columns, rows = run_select(f'SELECT event_date, won, odds FROM ({clean_select(sql)}\n) AS bets WHERE {where} '
                               'ORDER BY event_date', max_rows=20000)
    if len(rows) > 20000:
        raise ValueError('more than 20,000 bets: make the idea narrower')
    return [store.bet_profit(bool(won), float(odds), side, price_basis)
            for _, won, odds in rows if won is not None and odds is not None and float(odds) > 1]


def check_idea(idea):
    """Score an idea on the days up to when it was written down, and separately after."""
    split = f"DATE '{idea.counts_after.isoformat()}'"
    past = store.score(_bets_from(idea.bet_sql, f'CAST(event_date AS date) <= {split}', idea.side, idea.price_basis))
    since = store.score(_bets_from(idea.bet_sql, f'CAST(event_date AS date) > {split}', idea.side, idea.price_basis))
    past['read'] = 'Found by looking at these same bets, so this flatters it'
    idea.past_json, idea.forward_json, idea.checked_at = json.dumps(past), json.dumps(since), datetime.utcnow()
    return {'before': past, 'since': since}


def write_down_idea(title, reason, bet_sql, side, price_basis):
    idea = OracleIdea(title=title[:200], reason=reason, bet_sql=bet_sql, side=side, price_basis=price_basis,
                      counts_after=melbourne_today())
    try:
        result = check_idea(idea)
    except ValueError as exc:
        return {'error': str(exc)}
    except Exception as exc:
        return {'error': str(getattr(exc, 'orig', exc))[:500]}
    db.session.add(idea)
    db.session.commit()
    return {'idea_id': idea.id, **result, 'ideas_tried_so_far': OracleIdea.query.count()}


def check_all_ideas():
    """Bring every live idea's record up to date. Free: no Claude call."""
    done = 0
    for idea in OracleIdea.query.filter_by(is_active=True).all():
        try:
            check_idea(idea)
            done += 1
        except Exception as exc:
            log.warning('Idea %s could not be checked: %s', idea.id, type(exc).__name__)
    db.session.commit()
    return done


def drop_idea(idea_id, why):
    idea = db.session.get(OracleIdea, idea_id)
    if not idea:
        return {'error': 'no such idea'}
    idea.is_active = False
    idea.reason = f'{idea.reason}\nDropped {melbourne_today()}: {why}'
    db.session.commit()
    return {'dropped': True}


# ── Memory, suggestions, code ───────────────────────────────────────────────

def save_note(title, body, kind='memory'):
    note = OracleNote(kind=kind, title=title[:200], body=body[:3000])
    db.session.add(note)
    db.session.commit()
    return {'saved': True, 'note_id': note.id}


def forget_note(note_id):
    note = db.session.get(OracleNote, note_id)
    if not note:
        return {'error': 'no such note'}
    note.is_active = False
    db.session.commit()
    return {'forgotten': True}


def _code_files():
    for path in sorted(CODE_ROOT.rglob('*')):
        parts = path.relative_to(CODE_ROOT).parts
        if path.is_file() and not path.is_symlink() and path.suffix in CODE_SUFFIXES and not any(
                p.startswith('.') or p in ('node_modules', '__pycache__', 'data') for p in parts):
            yield path


def search_code(words):
    if len(words.strip()) < 3:
        return {'error': 'search for at least 3 characters'}
    hits = []
    for path in _code_files():
        for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1):
            if words.lower() in line.lower():
                hits.append(f'{path.relative_to(CODE_ROOT)}:{number}: {line.strip()[:160]}')
                if len(hits) >= 60:
                    return {'hits': hits, 'more': True}
    return {'hits': hits}


def read_code(path, start_line=1):
    wanted = (CODE_ROOT / path).resolve()
    if wanted not in set(_code_files()):
        return {'error': 'no such code file'}
    lines = wanted.read_text(errors='replace').splitlines()
    start = max(1, start_line)
    return {'path': path, 'total_lines': len(lines),
            'code': '\n'.join(f'{n}: {line[:300]}' for n, line in enumerate(lines[start - 1:start + 199], start))}


# ── Tool list ───────────────────────────────────────────────────────────────

def _tool(name, description, properties=None, required=()):
    return {'name': name, 'description': description, 'input_schema': {
        'type': 'object', 'properties': properties or {}, 'required': list(required)}}


S, I, N = {'type': 'string'}, {'type': 'integer'}, {'type': 'number'}
SPORT = {'type': 'string', 'enum': ['Racing', 'AFL', 'UFC']}

STAGE_TOOLS = {
    1: [
        (_tool('site_health', "Is every part of the site up to date: today's cards, scores, odds, results, models, "
               'UFC and AFL syncs.'), site_health),
        (_tool('save_note', 'Remember something for later days. Your notes are shown to you at the start of every '
               'conversation, so keep each short. Not for things the site already stores.',
               {'title': S, 'body': S}, ('title', 'body')), lambda title, body: save_note(title, body)),
        (_tool('forget_note', 'Remove a note that is wrong or out of date.', {'note_id': I}, ('note_id',)), forget_note),
    ],
    2: [
        (_tool('find_edges', 'Bets where the site\'s own chance beats the live price, with fair odds and both bet '
               'sizes, for Racing, UFC and AFL.', {'sport': SPORT}), find_edges),
        (_tool('price_bet', 'The maths for any bet: fair odds, edge, lowest odds to take, and bet sizes. Always use '
               'this instead of working it out yourself. The chance must come from a tool result, or be called a guess.',
               {'chance_pct': N, 'odds': N}, ('chance_pct', 'odds')),
         lambda chance_pct, odds: store.price_bet(chance_pct / 100, odds)),
        (_tool('record_pick', "Write down a public tip (to score the tipster) or your own paper bet (tipster "
               "'Oracle'), before the event. Only odds you saw in a tool result, on a page, or that the owner gave you.",
               {'tipster': S, 'sport': SPORT, 'event': S, 'event_date': {'type': 'string', 'description': 'YYYY-MM-DD'},
                'selection': S, 'odds': N, 'source': {'type': 'string', 'description': 'Web address, or "owner"'},
                'chance_pct': N, 'track': S, 'race_number': I, 'bookmaker': S},
               ('tipster', 'sport', 'event', 'event_date', 'selection', 'odds')), record_pick),
        (_tool('settle_tip', 'Mark an AFL or UFC tip as finished, with the page that shows the result.',
               {'pick_id': I, 'result': {'type': 'string', 'enum': ['won', 'lost', 'void']}, 'evidence': S},
               ('pick_id', 'result', 'evidence')), settle_tip),
        (_tool('list_picks', 'Paper bets and tips, the record of you and every tipster, and how bets went by what '
               'the skeptic said of them (keep, drop, recheck, unchecked).',
               {'status': {'type': 'string', 'enum': ['pending', 'won', 'lost', 'void']}, 'tipster': S}), list_picks),
    ],
    3: [
        (_tool('query_database', 'Ask the site\'s Postgres database anything with one SELECT. Read-only, 200 rows, '
               '20 seconds. Use describe_table first. Readable tables: ' + ', '.join(READABLE_TABLES) + '.',
               {'sql': S}, ('sql',)), query_database),
        (_tool('describe_table', 'The columns of one table.', {'table': S}, ('table',)), describe_table),
        (_tool('write_down_idea', 'Freeze a betting idea and test it. bet_sql is one SELECT giving one row per '
               'finished bet with columns event_date (date), won (true/false) and odds (decimal). It must use only '
               'what was known before the start (for ML scores: predictions.ml_scored_at < races.start_time_utc) and '
               'skip races.results_incomplete. Only days after today count as the test. It cannot be edited later.',
               {'title': S, 'reason': S, 'bet_sql': S, 'side': {'type': 'string', 'enum': ['back', 'lay']},
                'price_basis': {'type': 'string', 'enum': ['sp', 'betfair', 'bookie'],
                                'description': 'betfair takes 8% off winnings'}},
               ('title', 'reason', 'bet_sql', 'side', 'price_basis')), write_down_idea),
        (_tool('list_ideas', 'Your ideas and how each has gone before and since it was written down.'),
         lambda: {'ideas': store.ideas_summary()}),
        (_tool('drop_idea', 'Stop testing an idea.', {'idea_id': I, 'why': S}, ('idea_id', 'why')), drop_idea),
    ],
    4: [
        (_tool('search_code', "Find words in the site's own code.", {'words': S}, ('words',)), search_code),
        (_tool('read_code', "Read 200 lines of one of the site's code files.", {'path': S, 'start_line': I}, ('path',)),
         read_code),
        (_tool('suggest_change', 'Save a suggested improvement to the site for the owner to approve. You cannot change '
               'the site. Say what to change, why, which files, and how to check it worked.',
               {'title': S, 'body': S}, ('title', 'body')), lambda title, body: save_note(title, body, 'proposal')),
    ],
}

_TYPES = {'string': str, 'integer': int, 'number': (int, float)}


def own_tools(stage):
    return {definition['name']: (definition, fn) for level in range(1, stage + 1)
            for definition, fn in STAGE_TOOLS[level]}


def tool_definitions(stage, user):
    import chat_assistant
    site = [{k: v for k, v in t.items() if k != 'eager_input_streaming'} for t in chat_assistant.tools_for(user)]
    web = [] if stage < 2 else [
        {'type': 'web_search_20260318', 'name': 'web_search', 'max_uses': 4, 'blocked_domains': BLOCKED_SITES,
         'user_location': {'type': 'approximate', 'country': 'AU', 'timezone': 'Australia/Melbourne'}},
        {'type': 'web_fetch_20260318', 'name': 'web_fetch', 'max_uses': 4, 'blocked_domains': BLOCKED_SITES,
         'max_content_tokens': 12000},
    ]
    return site + [d for d, _ in own_tools(stage).values()] + web


def run(name, raw, stage, user):
    """Run one tool. Always returns a dict; a failure never ends the conversation."""
    import chat_assistant
    mine = own_tools(stage).get(name)
    if not mine:
        return chat_assistant.run_tool(name, raw, user, melbourne_today())
    schema, fn = mine[0]['input_schema'], mine[1]
    if not isinstance(raw, dict):
        return {'error': 'input must be an object'}
    args = {}
    for key, value in raw.items():
        prop = schema['properties'].get(key)
        if prop is None or value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, _TYPES[prop['type']]):
            return {'error': f"{key} must be a {prop['type']}"}
        if 'enum' in prop and value not in prop['enum']:
            return {'error': f"{key} must be one of {prop['enum']}"}
        args[key] = value
    missing = [k for k in schema['required'] if k not in args]
    if missing:
        return {'error': f"missing {', '.join(missing)}"}
    try:
        return fn(**args)
    except Exception as exc:
        db.session.rollback()
        log.exception('Oracle tool %s failed', name)
        return {'error': f'that failed ({type(exc).__name__})'}
