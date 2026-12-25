"""Oracle's memory, scorecard and spending guard. No Claude or Telegram calls here."""
import json
import math
import os
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from models import OracleIdea, OracleMessage, OracleNote, OraclePick, OracleSpend, OracleState, Result, db
from scoring_integrity import melbourne_today

TOO_FEW_BETS = 100          # below this a record says nothing either way
BETFAIR_COMMISSION = 0.08
KELLY_SHARE = 0.25          # a quarter of full Kelly
KELLY_CAP = 0.02            # never more than 2% of the bank on one bet
MIN_EDGE = 0.03             # chance x odds must beat 1 by this much
RECHECK_EDGE = 0.30         # an "edge" this big is more likely a mistake than a gift
MAX_STAGE = 4


# ── Settings ────────────────────────────────────────────────────────────────

def get_state(key, default=None):
    row = db.session.get(OracleState, key)
    return row.value if row else default


def set_state(key, value):
    row = db.session.get(OracleState, key)
    if row:
        row.value = str(value)
    else:
        db.session.add(OracleState(key=key, value=str(value)))
    db.session.commit()


def claim(key):
    """True for the first caller only, so a job never runs twice (two copies can overlap during a deploy)."""
    try:
        db.session.add(OracleState(key=key, value='claimed'))
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def _number(value, default):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def stage():
    return max(1, min(MAX_STAGE, int(_number(get_state('stage'), 1))))


def paused():
    return get_state('paused') == '1'


def bankroll():
    return max(0.0, _number(get_state('bankroll'), 0.0))


def to_win():
    return max(1.0, _number(get_state('to_win'), 100.0))


# ── Spending ────────────────────────────────────────────────────────────────
# US dollars per million tokens: input, output, cache read. A cache write is 1.25x input.
PRICES = {
    'claude-opus-5-6': (4.0, 20.0, 0.20),
    'claude-opus-5-5': (4.0, 20.0, 0.40),
    'claude-sonnet-5-6': (2.0, 10.0, 0.20),
    'claude-haiku-5-5': (0.5, 2.5, 0.05),
}
DEAREST = (10.0, 50.0, 1.0)     # a model not listed (a fallback) is counted at the top price
WEB_SEARCH_USD = 0.01


def prices_for(model):
    return PRICES.get(model or '', DEAREST)


def usage_cost(model, usage):
    """US dollars for one Claude reply. Uses the dearer reading when a fallback model also ran."""
    def tokens(u, name_price):
        p_in, p_out, p_read = name_price
        get = lambda k: getattr(u, k, 0) or 0
        return (get('input_tokens') * p_in + get('cache_creation_input_tokens') * p_in * 1.25
                + get('cache_read_input_tokens') * p_read + get('output_tokens') * p_out) / 1e6
    cost = tokens(usage, prices_for(model))
    rounds = getattr(usage, 'iterations', None) or []
    if rounds:
        cost = max(cost, sum(tokens(r, prices_for(getattr(r, 'model', None) or model)) for r in rounds))
    searches = getattr(getattr(usage, 'server_tool_use', None), 'web_search_requests', 0) or 0
    return cost + searches * WEB_SEARCH_USD


def daily_limit():
    return max(0.0, _number(os.environ.get('ORACLE_DAILY_LIMIT_USD'), 2.0))


def spent_on(day=None):
    day = day or melbourne_today()
    return float(db.session.query(func.coalesce(func.sum(OracleSpend.cost_usd), 0.0))
                 .filter(OracleSpend.day == day).scalar() or 0.0)


def add_spend(purpose, model, cost):
    db.session.add(OracleSpend(day=melbourne_today(), purpose=purpose, model=model, cost_usd=cost))
    db.session.commit()


def spend_summary():
    today = melbourne_today()
    month = float(db.session.query(func.coalesce(func.sum(OracleSpend.cost_usd), 0.0))
                  .filter(OracleSpend.day >= today.replace(day=1)).scalar() or 0.0)
    return {'today': spent_on(today), 'month': month, 'limit': daily_limit()}


# ── Bet maths ───────────────────────────────────────────────────────────────

def price_bet(chance, odds, bank=None, win_target=None):
    """Is this price good enough, and how big a bet? chance is 0-1, odds are decimal."""
    chance, odds = float(chance), float(odds)
    if not (0 < chance < 1) or not (1 < odds < 10000):
        raise ValueError('chance must be between 0 and 1, and odds above 1')
    bank = bankroll() if bank is None else bank
    win_target = to_win() if win_target is None else win_target
    edge = chance * odds - 1
    kelly = max(0.0, edge / (odds - 1))
    share = min(KELLY_CAP, kelly * KELLY_SHARE)
    verdict = 'no bet' if edge < MIN_EDGE else 'recheck' if edge > RECHECK_EDGE else 'bet'
    is_bet = verdict == 'bet'
    return {
        'chance_pct': round(chance * 100, 1), 'odds': round(odds, 2),
        'fair_odds': round(1 / chance, 2), 'edge_pct': round(edge * 100, 1),
        'lowest_odds_to_take': math.ceil((1 + MIN_EDGE) / chance * 100 - 1e-9) / 100,
        'verdict': verdict,
        'bank_share_pct': round(share * 100, 2) if is_bet else 0.0,
        'bank_stake': round(share * bank, 2) if is_bet and bank else None,
        'to_win_target': win_target,
        'to_win_stake': round(win_target / (odds - 1), 2) if is_bet else None,
    }


def stake_lines(priced):
    """The two bet sizes in plain words."""
    bank = f"{priced['bank_share_pct']:.1f}% of your bank"
    if priced['bank_stake'] is not None:
        bank += f" (${priced['bank_stake']:.2f})"
    return (f"Careful size: {bank}\n"
            f"To win ${priced['to_win_target']:.0f}: bet ${priced['to_win_stake']:.2f}")


# ── Records ─────────────────────────────────────────────────────────────────

def score(profits):
    """A plain record from a list of profits, one per $1 bet."""
    n = len(profits)
    if not n:
        return {'bets': 0, 'profit_units': 0.0, 'return_pct': None, 'read': 'No finished bets yet'}
    total = sum(profits)
    mean = total / n
    if n < TOO_FEW_BETS:
        read = f'Too few bets to judge (needs {TOO_FEW_BETS})'
    else:
        spread = math.sqrt(sum((p - mean) ** 2 for p in profits) / (n - 1))
        strength = mean / (spread / math.sqrt(n)) if spread else 0.0
        read = ('Losing' if total <= 0 else
                'Ahead, and hard to put down to luck. Not proof' if strength >= 2.5 else
                'Ahead, but it could easily be luck')
    return {'bets': n, 'profit_units': round(total, 2), 'return_pct': round(mean * 100, 1), 'read': read}


def bet_profit(won, odds, side='back', price_basis='sp'):
    """Profit on $1 (back: $1 staked, lay: $1 taken), after Betfair's 8% where it applies."""
    keep = 1 - BETFAIR_COMMISSION if price_basis == 'betfair' else 1.0
    if side == 'lay':
        return -(odds - 1) if won else keep
    return (odds - 1) * keep if won else -1.0


def picks_record():
    """One line per tipster, Oracle first."""
    by = defaultdict(list)
    for pick in OraclePick.query.order_by(OraclePick.id).all():
        by[pick.tipster].append(pick)
    out = []
    for name, picks in by.items():
        done = [p for p in picks if p.status in ('won', 'lost')]
        chances = [p.chance for p in done if p.chance is not None]
        out.append({'tipster': name, 'pending': sum(p.status == 'pending' for p in picks),
                    'won': sum(p.status == 'won' for p in done), **score([p.profit_units or 0.0 for p in done]),
                    'expected_win_pct': round(100 * sum(chances) / len(chances), 1) if chances else None,
                    'actual_win_pct': round(100 * sum(p.status == 'won' for p in done) / len(done), 1) if done else None})
    return sorted(out, key=lambda r: (r['tipster'] != 'Oracle', -r['bets']))


SKEPTIC_WORDS = {'keep': 'Keep', 'drop': 'Drop', 'recheck': 'Recheck', 'unchecked': 'Not checked',
                 'checking': 'Checking'}


def skeptic_record():
    """How the price alerts went by what the skeptic said. Drops are bet on paper too, or it could not be judged."""
    by = defaultdict(list)
    for pick in OraclePick.query.filter(OraclePick.skeptic_verdict.in_(['keep', 'drop', 'recheck', 'unchecked'])).all():
        by[pick.skeptic_verdict].append(pick)
    out = []
    for verdict in ('keep', 'drop', 'recheck', 'unchecked'):
        picks = by.get(verdict)
        if not picks:
            continue
        done = [p for p in picks if p.status in ('won', 'lost')]
        out.append({'verdict': verdict, 'name': SKEPTIC_WORDS[verdict],
                    'pending': sum(p.status == 'pending' for p in picks),
                    'won': sum(p.status == 'won' for p in done), **score([p.profit_units or 0.0 for p in done])})
    return out


def finish_check(pick_id, verdict, reason):
    """Save the skeptic's answer. True for the first caller only, so one alert is never sent twice."""
    changed = OraclePick.query.filter_by(id=pick_id, skeptic_verdict='checking').update(
        {'skeptic_verdict': verdict, 'skeptic_reason': (reason or '')[:500] or None}, synchronize_session=False)
    db.session.commit()
    db.session.expire_all()
    return bool(changed)


def add_pick(**fields):
    """Store a paper bet once. Returns the new row, or None when it is already stored."""
    row = OraclePick(**fields)
    try:
        db.session.add(row)
        db.session.commit()
        return row
    except IntegrityError:
        db.session.rollback()
        return None


def finish_pick(pick, status, note=None):
    pick.status = status
    pick.profit_units = (0.0 if status == 'void' else bet_profit(status == 'won', pick.odds))
    pick.settled_note = (note or '')[:500] or None
    pick.settled_at = datetime.utcnow()


def settle_picks():
    """Mark finished paper bets from the results the site already stores. Returns how many."""
    from sqlalchemy import text
    settled = 0
    for pick in OraclePick.query.filter_by(status='pending').all():
        status = None
        if pick.sport == 'Racing' and pick.horse_id:
            result = Result.query.filter_by(horse_id=pick.horse_id).first()
            race = result.horse.race if result else None
            if result and result.finish_position == 0:
                status = 'void'
            elif result and not race.results_incomplete:
                status = 'won' if result.finish_position == 1 else 'lost'
        elif pick.sport in ('UFC', 'AFL') and pick.ref_id:
            try:
                if pick.sport == 'UFC':
                    row = db.session.execute(text(
                        "SELECT f.winner_name, e.is_completed, COALESCE(f.is_active, TRUE) FROM mma_fights f "
                        "JOIN mma_events e ON e.id = f.event_id WHERE f.id = :i"), {'i': pick.ref_id}).fetchone()
                    if row and row[1]:
                        from mma_data import names_match
                        status = 'void' if not row[0] else 'won' if names_match(pick.selection, row[0]) else 'lost'
                    elif row and not row[2]:
                        status = 'void'
                else:
                    result = db.session.execute(text(
                        "SELECT result FROM afl_model_selections WHERE id = :i"), {'i': pick.ref_id}).scalar()
                    status = {'win': 'won', 'loss': 'lost', 'push': 'void'}.get(result)
            except Exception:
                db.session.rollback()
                continue
        if status:
            finish_pick(pick, status, 'From the results on the site')
            settled += 1
    db.session.commit()
    return settled


# ── Text for Claude and Telegram ────────────────────────────────────────────

def recent_chat(limit=12, before_id=None):
    """The last few finished messages, oldest first, as (role, text)."""
    q = OracleMessage.query.filter(OracleMessage.status == 'done', OracleMessage.text != '',
                                   OracleMessage.created_at >= datetime.utcnow() - timedelta(days=3))
    if before_id:
        q = q.filter(OracleMessage.id < before_id)
    return [(m.role, m.text) for m in q.order_by(OracleMessage.id.desc()).limit(limit).all()[::-1]]


def notes(kind='memory', limit=40):
    return (OracleNote.query.filter_by(kind=kind, is_active=True)
            .order_by(OracleNote.id.desc()).limit(limit).all())


def ideas_summary():
    return [{'id': i.id, 'title': i.title, 'reason': i.reason, 'side': i.side, 'price': i.price_basis,
             'written_down': i.counts_after.isoformat(), 'active': i.is_active,
             'before_it_was_written_down': json.loads(i.past_json or 'null'),
             'since': json.loads(i.forward_json or 'null')}
            for i in OracleIdea.query.order_by(OracleIdea.is_active.desc(), OracleIdea.id.desc()).limit(50).all()]


def record_text():
    rows = picks_record()
    if not rows:
        return 'No paper bets yet.'
    lines = ['📒 Paper record ($1 a bet, no real money)']
    for r in rows:
        lines.append(f"\n{r['tipster']}: {r['bets']} finished, {r['won']} won, {r['pending']} to come")
        if r['bets']:
            lines.append(f"Profit {r['profit_units']:+.2f} on ${r['bets']} bet ({r['return_pct']:+.1f}%)")
            if r['expected_win_pct'] is not None:
                lines.append(f"Expected to win {r['expected_win_pct']}%, really won {r['actual_win_pct']}%")
        lines.append(r['read'])
    checked = skeptic_record()
    if checked:
        lines.append('\n🧐 My price alerts, by what the skeptic said')
        for r in checked:
            lines.append(f"{r['name']}: {r['bets']} finished, {r['won']} won, {r['pending']} to come"
                         + (f", {r['return_pct']:+.1f}%" if r['bets'] else ''))
        lines.append(f'It helps only if Keep beats Drop, over {TOO_FEW_BETS} or more of each.')
    return '\n'.join(lines)


def ideas_text():
    rows = [i for i in ideas_summary() if i['active']]
    if not rows:
        return 'No ideas being tested yet.'
    lines = [f'🔬 {len(rows)} idea(s) being tested. The more it tries, the more will look good by luck.']
    for i in rows:
        since = i['since'] or score([])
        lines.append(f"\n#{i['id']} {i['title']}\nSince {i['written_down']}: {since['bets']} bets"
                     + (f", {since['return_pct']:+.1f}%" if since['bets'] else '') + f"\n{since['read']}")
    return '\n'.join(lines)
