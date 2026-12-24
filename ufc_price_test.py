"""ufc_price_test.py: pretend UFC bets on a bookie paying well above the average price.

The rule is from "Beating the bookies with their own numbers" (Kaunitz, Zhong
and Kreiner, 2017), used as written, so its settings are not tuned to our results:

    bet when  best price > 1 / (1 / average price - 0.05)

with at least 3 bookies quoting, 1 to 5 hours before the fight, one bet a
fight, the same stake each time. Nothing here places a bet.

Two records are kept for the same rule:
    au   the best price at an Australian bookie (one the owner could use)
    any  the best price at any bookie, as in the paper
The average always uses every bookie. Betting exchanges and prediction markets
are left out: their prices are before commission.

    python ufc_price_test.py          one check. Railway runs it every 3 hours on weekends (UTC): 0 */3 * * 6,0

A check costs nothing unless a UFC fight on our card starts in the next 1 to 5
hours. Then it makes one Odds API request (4 credits: 4 regions, 1 market).
Bets settle from mma_fights.winner_name, like the Edge Finder picks.
"""
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text

from mma_name_utils import names_match, pairs_match

logger = logging.getLogger(__name__)

MARGIN = 0.05              # the paper's setting
MIN_BOOKIES = 3
WINDOW_HOURS = (1, 5)
REGIONS = 'us,au,uk,eu'

EXCHANGES = ('betfair_ex', 'matchbook', 'smarkets', 'betopenly', 'kalshi', 'limitless', 'novig', 'polymarket',
             'prophetx')
AU_BOOKIES = {'betr_au', 'betright', 'bet365_au', 'dabble_au', 'ladbrokes_au', 'neds', 'picklebet_au', 'playup',
              'pointsbetau', 'sportsbet', 'swiftbet', 'tab', 'tabtouch', 'unibet'}
TRACKS = ('au', 'any')


def _utc(value):
    """A naive UTC datetime from a datetime or an Odds API time."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def in_window(start, now):
    return start is not None and timedelta(hours=WINDOW_HOURS[0]) <= start - now <= timedelta(hours=WINDOW_HOURS[1])


def fighter_prices(event):
    """{fighter: [(price, bookie key, bookie name)]} from one Odds API event."""
    prices = {}
    for book in event.get('bookmakers') or []:
        if str(book.get('key', '')).startswith(EXCHANGES):
            continue
        for market in book.get('markets') or []:
            if market.get('key') != 'h2h':
                continue
            for outcome in market.get('outcomes') or []:
                if outcome.get('name') in (event.get('home_team'), event.get('away_team')) \
                        and (outcome.get('price') or 0) > 1:
                    prices.setdefault(outcome['name'], []).append(
                        (float(outcome['price']), book['key'], book.get('title') or book['key']))
    return prices


def find_bets(event):
    """{track: bet} for the tracks where a price passes the rule. One fighter at most per track."""
    bets = {}
    for fighter, quotes in fighter_prices(event).items():
        if len(quotes) < MIN_BOOKIES:
            continue
        average = sum(q[0] for q in quotes) / len(quotes)
        chance = 1 / average - MARGIN
        if chance <= 0:
            continue
        for track in TRACKS:
            usable = [q for q in quotes if track == 'any' or q[1] in AU_BOOKIES]
            if not usable:
                continue
            odds, _, bookie = max(usable)
            edge = chance * odds - 1
            if edge > 0 and edge > bets.get(track, {}).get('edge', 0):
                bets[track] = {'fighter': fighter, 'odds': odds, 'bookmaker': bookie, 'average_odds': average,
                               'bookies': len(quotes), 'edge': edge}
    return bets


UPCOMING_SQL = """
    SELECT f.id, f.fighter_1_name, f.fighter_2_name, e.name AS event_name, e.date AS event_date
    FROM mma_fights f JOIN mma_events e ON e.id = f.event_id
    WHERE f.winner_name IS NULL AND COALESCE(f.is_active, TRUE)
      AND e.date BETWEEN :first AND :last
"""


def our_fight(event, fights):
    """The fight on our UFC card this Odds API event is for, or None."""
    return next((f for f in fights if pairs_match(f.fighter_1_name, f.fighter_2_name,
                                                  event.get('home_team'), event.get('away_team'))), None)


def upcoming_fights(conn, now):
    # A card's date is its local date, so it can differ from the UTC date by a day.
    day = now.date()
    return conn.execute(text(UPCOMING_SQL), {'first': day - timedelta(days=1), 'last': day + timedelta(days=1)}).fetchall()


def ensure_table(conn):
    dialect = getattr(conn, 'dialect', None) or conn.get_bind().dialect
    id_col = 'INTEGER PRIMARY KEY AUTOINCREMENT' if dialect.name == 'sqlite' else 'SERIAL PRIMARY KEY'
    conn.execute(text(f"""
        CREATE TABLE IF NOT EXISTS mma_price_bets (
            id {id_col},
            fight_id INTEGER NOT NULL,
            track VARCHAR(10) NOT NULL,
            fighter_name VARCHAR(200) NOT NULL,
            opponent_name VARCHAR(200),
            event_name VARCHAR(300),
            commence_time TIMESTAMP NOT NULL,
            odds FLOAT NOT NULL,
            bookmaker VARCHAR(200),
            average_odds FLOAT NOT NULL,
            bookies INTEGER NOT NULL,
            edge FLOAT NOT NULL,
            captured_at TIMESTAMP NOT NULL,
            UNIQUE (fight_id, track)
        )
    """))


def record_bets(conn, events, now):
    """Save each bet once, the first time it passes. Returns how many were new."""
    ensure_table(conn)
    fights = upcoming_fights(conn, now)
    saved = 0
    for event in events:
        start = _utc(event.get('commence_time'))
        fight = our_fight(event, fights) if in_window(start, now) else None
        if fight is None:
            continue
        for track, bet in find_bets(event).items():
            opponent = event['away_team'] if bet['fighter'] == event['home_team'] else event['home_team']
            saved += conn.execute(text("""
                INSERT INTO mma_price_bets (fight_id, track, fighter_name, opponent_name, event_name, commence_time,
                                            odds, bookmaker, average_odds, bookies, edge, captured_at)
                VALUES (:fight_id, :track, :fighter, :opponent, :event_name, :start,
                        :odds, :bookmaker, :average_odds, :bookies, :edge, :now)
                ON CONFLICT (fight_id, track) DO NOTHING
            """), {**bet, 'fight_id': fight.id, 'track': track, 'opponent': opponent,
                   'event_name': fight.event_name, 'start': start, 'now': now}).rowcount or 0
    return saved


def price_record(conn, recent=40):
    """{track: settled and waiting bets, newest first}, 1 unit a bet."""
    ensure_table(conn)
    rows = conn.execute(text("""
        SELECT b.*, f.winner_name, e.is_completed, COALESCE(f.is_active, TRUE) AS is_active
        FROM mma_price_bets b
        LEFT JOIN mma_fights f ON f.id = b.fight_id
        LEFT JOIN mma_events e ON e.id = f.event_id
        ORDER BY b.commence_time DESC, b.id DESC
    """)).fetchall()
    out = {}
    for track in TRACKS:
        items = []
        for r in (r for r in rows if r.track == track):
            if r.is_completed and r.winner_name:
                won = names_match(r.fighter_name, r.winner_name)
                status, profit = ('won', r.odds - 1) if won else ('lost', -1.0)
            elif r.is_completed or not r.is_active:
                status, profit = 'void', 0.0          # draw, no contest or cancelled
            else:
                status, profit = 'pending', None
            items.append({'date': str(r.commence_time)[:10], 'fighter': r.fighter_name, 'opponent': r.opponent_name,
                          'odds': r.odds, 'bookmaker': r.bookmaker, 'average_odds': round(r.average_odds, 2),
                          'bookies': r.bookies, 'status': status, 'profit': profit})
        settled = [i for i in items if i['status'] in ('won', 'lost')]
        profit = sum(i['profit'] for i in settled)
        wins = sum(i['status'] == 'won' for i in settled)
        out[track] = {
            'bets': len(settled), 'wins': wins, 'profit_units': round(profit, 2),
            'strike_rate': round(100 * wins / len(settled), 1) if settled else None,
            'roi_pct': round(100 * profit / len(settled), 1) if settled else None,
            'pending': sum(i['status'] == 'pending' for i in items),
            'void': sum(i['status'] == 'void' for i in items),
            'recent': items[:recent],
        }
    return out


def check(engine, api_key, now=None):
    """One pass. Asks for prices only when a UFC fight of ours is in the window."""
    from mma_data import MMA_SPORT_KEY, ODDS_API_BASE, _get
    now = now or datetime.utcnow()
    window = {'commenceTimeFrom': f'{now + timedelta(hours=WINDOW_HOURS[0]):%Y-%m-%dT%H:%M:%SZ}',
              'commenceTimeTo': f'{now + timedelta(hours=WINDOW_HOURS[1]):%Y-%m-%dT%H:%M:%SZ}'}
    url = f'{ODDS_API_BASE}/sports/{MMA_SPORT_KEY}'
    with engine.connect() as conn:
        fights = upcoming_fights(conn, now)
    if not fights:
        logger.info('UFC price test: no UFC card today, no request made')
        return 0
    listed = _get(f'{url}/events', {'api_key': api_key, **window}) or []       # free
    if not any(our_fight(event, fights) for event in listed):
        logger.info('UFC price test: no UFC fight starts in the next 1 to 5 hours, no credits used')
        return 0
    events = _get(f'{url}/odds', {'api_key': api_key, 'regions': REGIONS, 'markets': 'h2h',
                                  'oddsFormat': 'decimal', **window}) or []
    with engine.begin() as conn:
        saved = record_bets(conn, events, now)
    logger.info('UFC price test: %d fights priced, %d new pretend bets', len(events), saved)
    return saved


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    from mma_data import get_odds_api_key
    url, key = os.environ.get('DATABASE_URL', ''), get_odds_api_key()
    if not url or not key:
        sys.exit('DATABASE_URL and ODDS_API_KEY are both needed')
    check(create_engine(url.replace('postgres://', 'postgresql://', 1)), key)


if __name__ == '__main__':
    main()
