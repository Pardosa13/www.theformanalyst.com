"""Would exotics on our picks have paid? Shown on the ML Data and Data pages.

Ranks each race's runners three ways:
  ml        the ML win chance saved before the jump (ml_scored_at < start), so
            only what was known at the time. A race where any runner lacks a
            pre-jump ML chance is left out.
  score     the analyzer score.
  sp        starting price, favourite first. A yardstick only: it is known at
            the jump, not before.

Each bet is $1 a combination at the tote dividend Ladbrokes published
(race_dividends, saved by exotic_dividends.py; one tote, as all three pay the
same). Quaddies, Early Quaddies, Trebles and Doubles take the top 1-4 picks in
each leg; the legs are found by matching the dividend's winners to the
meeting's race winners. Ladbrokes runs no Duet pool, so there are no Duets.

The Quaddie tracker is a $10 flexi on the top 4 picks in each leg:
4x4x4x4 = 256 combinations, so 3.90625% of the dividend.

Dividends were first saved from 2 Dec 2026 (Ladbrokes keeps about two weeks).
"""
import itertools
import time
from collections import defaultdict
from datetime import date

from sqlalchemy import text

FIRST_DAY = date(2026, 12, 2)
QUADDIE_STAKE = 10.0
QUADDIE_PICKS = 4

SINGLE = ['Quinella top 2', 'Quinella box 3', 'Quinella box 4',
          'Exacta 1-2 straight', 'Exacta box 3', 'Exacta top pick over 2-4',
          'Trifecta 1-2-3 straight', 'Trifecta box 3', 'Trifecta box 4', 'Trifecta top pick 1st, 2-4 for 2nd/3rd',
          'First Four straight', 'First Four box 4', 'First Four top pick 1st, 2-5 for the rest', 'First Four box 5']
MULTI = {'Early Quadrella': 4, 'Quadrella': 4, 'Treble': 3, 'Running Double': 2, 'Daily Double': 2}
NAMES = {'Quadrella': 'Quaddie', 'Early Quadrella': 'Early Quaddie'}

# How each bet is described on the page, in plain words.
PLAIN = {
    'Quinella top 2': 'Quinella: top 2 picks (1 combination)',
    'Quinella box 3': 'Quinella: top 3 picks boxed (3)',
    'Quinella box 4': 'Quinella: top 4 picks boxed (6)',
    'Exacta 1-2 straight': 'Exacta: top pick 1st, 2nd pick 2nd (1)',
    'Exacta box 3': 'Exacta: top 3 picks boxed (6)',
    'Exacta top pick over 2-4': 'Exacta: top pick 1st, picks 2-4 2nd (3)',
    'Trifecta 1-2-3 straight': 'Trifecta: top 3 picks in order (1)',
    'Trifecta box 3': 'Trifecta: top 3 picks boxed (6)',
    'Trifecta box 4': 'Trifecta: top 4 picks boxed (24)',
    'Trifecta top pick 1st, 2-4 for 2nd/3rd': 'Trifecta: top pick 1st, picks 2-4 for 2nd and 3rd (6)',
    'First Four straight': 'First Four: top 4 picks in order (1)',
    'First Four box 4': 'First Four: top 4 picks boxed (24)',
    'First Four top pick 1st, 2-5 for the rest': 'First Four: top pick 1st, picks 2-5 for the rest (24)',
    'First Four box 5': 'First Four: top 5 picks boxed (120)',
}

RUNNERS_SQL = """
select r.id race_id, r.meeting_id, r.race_number, m.date::text race_day,
       coalesce(m.track, m.puntingform_id, m.meeting_name) track,
       h.csv_data->>'horse number' tab, res.finish_position fin, res.sp,
       case when p.ml_scored_at is not null and r.start_time_utc is not null
                 and p.ml_scored_at < r.start_time_utc then p.ml_win_probability end ml,
       p.score
from races r
join meetings m on m.id = r.meeting_id
join horses h on h.race_id = r.id
join results res on res.horse_id = h.id
left join lateral (select * from predictions pp where pp.horse_id = h.id order by pp.id desc limit 1) p on true
where m.date >= :first
  and res.finish_position > 0
  and not coalesce(h.is_scratched, false)
  and exists (select 1 from race_dividends d where d.race_id = r.id)
"""
DIVIDENDS_SQL = """
select d.race_id, d.product, d.runners, max(d.dividend) dividend
from race_dividends d join races r on r.id = d.race_id join meetings m on m.id = r.meeting_id
where m.date >= :first and d.dividend is not null
group by d.race_id, d.product, d.runners
"""


# ─────────────────────────────────────────────
# Picks and combinations
# ─────────────────────────────────────────────
def ranking(runners, field):
    """TAB numbers, best first, or None when a runner has no value for `field`."""
    xs = [x for x in runners if x[field] is not None]
    if len(xs) < len(runners) or len(xs) < 4:
        return None
    return [x['tab'] for x in sorted(xs, key=lambda x: x[field], reverse=(field != 'sp'))]


def combos(kind, rank):
    A, B, C, D = rank[:4]
    E = rank[4] if len(rank) > 4 else None
    P, Cm = itertools.permutations, itertools.combinations
    table = {
        'Quinella top 2': ('Quinella', [(A, B)]),
        'Quinella box 3': ('Quinella', list(Cm(rank[:3], 2))),
        'Quinella box 4': ('Quinella', list(Cm(rank[:4], 2))),
        'Exacta 1-2 straight': ('Exacta', [(A, B)]),
        'Exacta box 3': ('Exacta', list(P(rank[:3], 2))),
        'Exacta top pick over 2-4': ('Exacta', [(A, x) for x in (B, C, D)]),
        'Trifecta 1-2-3 straight': ('Trifecta', [(A, B, C)]),
        'Trifecta box 3': ('Trifecta', list(P(rank[:3], 3))),
        'Trifecta box 4': ('Trifecta', list(P(rank[:4], 3))),
        'Trifecta top pick 1st, 2-4 for 2nd/3rd': ('Trifecta', [(A,) + p for p in P((B, C, D), 2)]),
        'First Four straight': ('First Four', [(A, B, C, D)]),
        'First Four box 4': ('First Four', list(P(rank[:4], 4))),
    }
    if E is not None:
        table['First Four top pick 1st, 2-5 for the rest'] = ('First Four', [(A,) + p for p in P((B, C, D, E), 3)])
        table['First Four box 5'] = ('First Four', list(P(rank[:5], 4)))
    return table.get(kind, (None, []))


def collect(product, cs, pays):
    """What $1 on each combination returned."""
    got = 0.0
    for c in cs:
        if product == 'Quinella':
            got += sum(v for k, v in pays.items() if sorted(k) == sorted(c))
        else:
            got += pays.get(tuple(c), 0.0)
    return got


def multi_legs(rs, no, winners):
    """The races of a multi-race bet paid on race `no`: consecutive races whose winners match."""
    n = len(winners)
    for end in range(no, n - 1, -1):
        seq = [rs.get(end - n + 1 + i) for i in range(n)]
        if all(seq) and all(any(x['fin'] == 1 and x['tab'] == w for x in leg['runners'])
                            for leg, w in zip(seq, winners)):
            return seq
    return None


# ─────────────────────────────────────────────
# Bets
# ─────────────────────────────────────────────
def bets(races, divs, field):
    """Every bet: {kind: [(day, outlay, return), ...]}, $1 a combination."""
    out = defaultdict(list)
    for rid, race in races.items():
        rank = ranking(race['runners'], field)
        if not rank:
            continue
        for kind in SINGLE:
            product, cs = combos(kind, rank)
            pays = divs.get(rid, {}).get(product)
            if cs and pays:
                out[kind].append((race['day'], float(len(cs)), collect(product, cs, pays)))
    by_meeting = defaultdict(dict)
    for race in races.values():
        by_meeting[race['meeting_id']][race['race_number']] = race
    for product, n in MULTI.items():
        for rs in by_meeting.values():
            for no, race in rs.items():
                pays = divs.get(race['race_id'], {}).get(product)
                if not pays:
                    continue
                winners, div = next(iter(pays.items()))
                if len(winners) != n:
                    continue
                legs = multi_legs(rs, no, winners)
                if not legs:
                    continue
                ranks = [ranking(leg['runners'], field) for leg in legs]
                if any(r is None for r in ranks):
                    continue
                for k in (1, 2, 3, 4):
                    hit = all(w in r[:k] for w, r in zip(winners, ranks))
                    out[f'{product} top {k} each leg'].append((race['day'], float(k ** n), div if hit else 0.0))
    return out


def summarise(rows):
    """Totals for one bet type, plus the profit with its biggest collect taken out."""
    n = len(rows)
    outlay = sum(r[1] for r in rows)
    ret = sum(r[2] for r in rows)
    hits = sum(1 for r in rows if r[2] > 0)
    best = max((r[2] for r in rows), default=0.0)
    profit = ret - outlay
    return {
        'races': n, 'hits': hits, 'hit_pct': round(100 * hits / n, 1) if n else None,
        'outlay': round(outlay, 2), 'return': round(ret, 2), 'profit': round(profit, 2),
        'roi': round(100 * profit / outlay, 1) if outlay else None,
        'biggest': round(best, 2),
        'profit_without_biggest': round(profit - best, 2),
    }


def daily(rows):
    """Cumulative profit at the end of each day."""
    per_day = defaultdict(float)
    for day, outlay, ret in rows:
        per_day[day] += ret - outlay
    total, out = 0.0, []
    for day in sorted(per_day):
        total += per_day[day]
        out.append({'day': day, 'profit': round(total, 2)})
    return out


def label(kind):
    if kind in PLAIN:
        return PLAIN[kind]
    for product, n in MULTI.items():
        prefix = f'{product} top '
        if kind.startswith(prefix):
            k = int(kind[len(prefix)])
            return f"{NAMES.get(product, product)}: top {k} in each leg ({k ** n})"
    return kind


def quaddie_tracker(races, divs, field, k=QUADDIE_PICKS, stake=QUADDIE_STAKE):
    """Every Quaddie and Early Quaddie as a $stake flexi on the top k in each leg."""
    by_meeting = defaultdict(dict)
    for race in races.values():
        by_meeting[race['meeting_id']][race['race_number']] = race
    combos_n = k ** 4
    rows = []
    for rs in by_meeting.values():
        for no, race in rs.items():
            for product in ('Early Quadrella', 'Quadrella'):
                pays = divs.get(race['race_id'], {}).get(product)
                if not pays:
                    continue
                winners, div = next(iter(pays.items()))
                if len(winners) != 4:
                    continue
                legs = multi_legs(rs, no, winners)
                if not legs:
                    continue
                ranks = [ranking(leg['runners'], field) for leg in legs]
                if any(r is None for r in ranks):
                    continue
                spots = [r.index(w) + 1 if w in r else None for w, r in zip(winners, ranks)]
                hit = all(s is not None and s <= k for s in spots)
                ret = round(div * stake / combos_n, 2) if hit else 0.0
                rows.append({'day': race['day'], 'track': race['track'], 'bet': NAMES[product],
                             'legs': f"R{legs[0]['race_number']}-R{legs[-1]['race_number']}",
                             'winner_ranks': spots, 'dividend': round(div, 2), 'hit': hit,
                             'return': ret, 'profit': round(ret - stake, 2)})
    rows.sort(key=lambda r: (r['day'] or '', r['track'] or '', r['legs']))
    totals = {}
    for name in ('Early Quaddie', 'Quaddie', None):
        sel = [r for r in rows if name is None or r['bet'] == name]
        ret = sum(r['return'] for r in sel)
        best = max((r['return'] for r in sel), default=0.0)
        hits = [r for r in sel if r['hit']]
        totals[name or 'Both'] = {
            'bets': len(sel), 'hits': len(hits), 'outlay': round(stake * len(sel), 2),
            'return': round(ret, 2), 'profit': round(ret - stake * len(sel), 2),
            'biggest': round(best, 2), 'profit_without_biggest': round(ret - stake * len(sel) - best, 2),
            'hits_paying_less_than_stake': sum(1 for r in hits if r['return'] < stake),
        }
    curve = daily([(r['day'], stake, r['return']) for r in rows])
    return {'stake': stake, 'picks_per_leg': k, 'combinations': combos_n,
            'flexi_pct': round(100 * stake / combos_n, 5), 'totals': totals,
            'curve': curve, 'rows': rows}


# ─────────────────────────────────────────────
# Loading and the page report
# ─────────────────────────────────────────────
def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def build(runner_rows, dividend_rows):
    """races and divs from plain row dicts / tuples (shared with the audit task)."""
    races = {}
    for r in runner_rows:
        tab = _int(r['tab'])
        if tab is None:
            continue
        race = races.setdefault(r['race_id'], {'race_id': r['race_id'], 'meeting_id': r['meeting_id'],
                                               'race_number': r['race_number'], 'runners': [],
                                               'day': r['race_day'], 'track': r['track']})
        race['runners'].append({'tab': tab, 'fin': r['fin'], 'sp': r['sp'], 'ml': r['ml'], 'score': r['score']})
    # The same race saved twice: keep the copy with the most runners.
    best = {}
    for rid, race in races.items():
        key = (race['meeting_id'], race['race_number'])
        if key not in best or len(race['runners']) > len(races[best[key]]['runners']):
            best[key] = rid
    races = {rid: races[rid] for rid in best.values()}
    divs = defaultdict(lambda: defaultdict(dict))
    for race_id, product, runners, dividend in dividend_rows:
        tabs = tuple(_int(x) for x in str(runners).split('-') if x)
        divs[race_id][product][tabs] = float(dividend)
    return races, divs


def load(conn, first=FIRST_DAY):
    runner_rows = [dict(r) for r in conn.execute(text(RUNNERS_SQL), {'first': first}).mappings()]
    dividend_rows = [tuple(r) for r in conn.execute(text(DIVIDENDS_SQL), {'first': first})]
    return build(runner_rows, dividend_rows)


def report(races, divs, field):
    """Everything the page shows for one ranking ('ml' or 'score'), with favourites alongside."""
    ours = bets(races, divs, field)
    favs = bets(races, divs, 'sp')
    order = SINGLE + [f'{p} top {k} each leg' for p in MULTI for k in (1, 2, 3, 4)]
    table = []
    for kind in order:
        rows = ours.get(kind) or []
        if not rows:
            continue
        s = summarise(rows)
        s.update({'key': kind, 'bet': label(kind), 'curve': daily(rows),
                  'favourites_roi': summarise(favs[kind])['roi'] if favs.get(kind) else None})
        table.append(s)
    days = sorted({r['day'] for r in races.values() if r['day']})
    ready = sum(1 for r in races.values() if ranking(r['runners'], field))
    return {'ranking': field, 'first_day': days[0] if days else None, 'last_day': days[-1] if days else None,
            'races': ready, 'bets': table, 'quaddie': quaddie_tracker(races, divs, field)}


_CACHE = {}
CACHE_SECONDS = 600


def cached_report(engine, field):
    """report() for the page, cached for 10 minutes. Empty on SQLite (Postgres-only SQL)."""
    hit = _CACHE.get(field)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    if engine.dialect.name != 'postgresql':
        races, divs = {}, {}
    else:
        with engine.connect() as conn:
            races, divs = load(conn)
    value = report(races, divs, field)
    _CACHE[field] = (time.time(), value)
    return value
