"""Would exotics on our picks have paid? Every resulted race from 2 Dec 2026 (Dec 2026).

For three rankings of each race's runners:
  ML        the ML win chance saved before the jump (ml_scored_at < start),
            so only what was known at the time. Races where any runner lacks
            a pre-jump ML chance are left out.
  analyzer  the analyzer score.
  SP        starting price, favourite first. A yardstick only: it is known
            at the jump, not before.

Each bet type below is checked as $1 a combination against the tote dividend
Ladbrokes published (race_dividends; one tote, as all three paid the same).
Quaddies, Early Quaddies, Doubles and Trebles use the top 1, 2, 3 or 4 picks in
each leg; the legs are found by matching the dividend's winners to the
meeting's race winners. Ladbrokes runs no Duet pool, so Duets are not here.

Also lists every Quaddie as a $10 flexi on the top 4 ML picks in each leg
(256 combinations, 3.90625%): return = dividend x 10 / 256.

Prints one table per ranking: races bet, hits, outlay, return, profit, ROI
and the biggest single collect.
"""
import itertools
from collections import defaultdict

from audit.run_audit import emit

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
where m.date >= date '2026-12-02'
  and res.finish_position > 0
  and not coalesce(h.is_scratched, false)
  and exists (select 1 from race_dividends d where d.race_id = r.id)
"""
DIVIDENDS_SQL = """
select d.race_id, d.product, d.runners, max(d.dividend) dividend
from race_dividends d join races r on r.id = d.race_id join meetings m on m.id = r.meeting_id
where m.date >= date '2026-12-02' and d.dividend is not null
group by d.race_id, d.product, d.runners
"""

SINGLE = ['Quinella top 2', 'Quinella box 3', 'Quinella box 4',
          'Exacta 1-2 straight', 'Exacta box 3', 'Exacta top pick over 2-4',
          'Trifecta 1-2-3 straight', 'Trifecta box 3', 'Trifecta box 4', 'Trifecta top pick 1st, 2-4 for 2nd/3rd',
          'First Four straight', 'First Four box 4', 'First Four top pick 1st, 2-5 for the rest', 'First Four box 5']
MULTI = {'Quadrella': 4, 'Early Quadrella': 4, 'Treble': 3, 'Running Double': 2, 'Daily Double': 2}


def ranking(runners, field):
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


def analyse(races, divs, field):
    """races: {race_id: {meeting_id, race_number, runners}}; divs: {race_id: {product: {(tabs): dividend}}}."""
    out = {}
    for kind in SINGLE:
        s = [0, 0, 0.0, 0.0, 0.0]
        for rid, race in races.items():
            rank = ranking(race['runners'], field)
            if not rank:
                continue
            product, cs = combos(kind, rank)
            pays = divs.get(rid, {}).get(product)
            if not cs or not pays:
                continue
            got = collect(product, cs, pays)
            s[0] += 1; s[2] += len(cs); s[3] += got
            if got:
                s[1] += 1; s[4] = max(s[4], got)
        out[kind] = s
    by_meeting = defaultdict(dict)
    for rid, race in races.items():
        by_meeting[race['meeting_id']][race['race_number']] = race
    for product, n in MULTI.items():
        for k in (1, 2, 3, 4):
            s = [0, 0, 0.0, 0.0, 0.0]
            for rs in by_meeting.values():
                for no, race in rs.items():
                    pays = divs.get(race['race_id'], {}).get(product)
                    if not pays:
                        continue
                    winners, div = next(iter(pays.items()))
                    if len(winners) != n:
                        continue
                    legs = None
                    for end in range(no, n - 1, -1):
                        seq = [rs.get(end - n + 1 + i) for i in range(n)]
                        if all(seq) and all(any(x['fin'] == 1 and x['tab'] == w for x in leg['runners'])
                                            for leg, w in zip(seq, winners)):
                            legs = seq
                            break
                    if not legs:
                        continue
                    ranks = [ranking(leg['runners'], field) for leg in legs]
                    if any(r is None for r in ranks):
                        continue
                    s[0] += 1; s[2] += k ** n
                    if all(w in r[:k] for w, r in zip(winners, ranks)):
                        s[1] += 1; s[3] += div; s[4] = max(s[4], div)
            out[f'{product} top {k} each leg'] = s
    return out


def quaddie_detail(races, divs, field='ml', k=4, stake=10.0):
    """Every Quaddie and Early Quaddie: did the top k in each leg cover all four winners?"""
    by_meeting = defaultdict(dict)
    for race in races.values():
        by_meeting[race['meeting_id']][race['race_number']] = race
    rows = []
    for rs in by_meeting.values():
        for no, race in sorted(rs.items()):
            for product in ('Early Quadrella', 'Quadrella'):
                pays = divs.get(race['race_id'], {}).get(product)
                if not pays:
                    continue
                winners, div = next(iter(pays.items()))
                if len(winners) != 4:
                    continue
                legs = None
                for end in range(no, 3, -1):
                    seq = [rs.get(end - 3 + i) for i in range(4)]
                    if all(seq) and all(any(x['fin'] == 1 and x['tab'] == w for x in leg['runners'])
                                        for leg, w in zip(seq, winners)):
                        legs = seq
                        break
                if not legs:
                    continue
                ranks = [ranking(leg['runners'], field) for leg in legs]
                if any(r is None for r in ranks):
                    continue
                spots = [r.index(w) + 1 if w in r else 99 for w, r in zip(winners, ranks)]
                combos = k ** 4
                hit = all(sp <= k for sp in spots)
                rows.append([race['day'], race['track'], product, f"R{legs[0]['race_number']}-R{legs[-1]['race_number']}",
                             '-'.join(map(str, winners)), '/'.join(map(str, spots)), round(div, 2),
                             'WIN' if hit else '', round(div * stake / combos, 2) if hit else 0])
    return sorted(rows)


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def load(ctx):
    cols, rows = ctx.rows(RUNNERS_SQL)
    races = {}
    for row in rows:
        r = dict(zip(cols, row))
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
    cols, rows = ctx.rows(DIVIDENDS_SQL)
    divs = defaultdict(lambda: defaultdict(dict))
    for race_id, product, runners, dividend in rows:
        tabs = tuple(_int(x) for x in str(runners).split('-') if x)
        divs[race_id][product][tabs] = float(dividend)
    return races, divs


def run(ctx):
    races, divs = load(ctx)
    emit('exotics', f'#races with dividends {len(races)}; ML ready {sum(1 for r in races.values() if ranking(r["runners"], "ml"))}; '
                    f'analyzer ready {sum(1 for r in races.values() if ranking(r["runners"], "score"))}')
    for label, field in (('ML', 'ml'), ('analyzer', 'score'), ('SP favourites', 'sp')):
        res = analyse(races, divs, field)
        title = f'exotics_{label.replace(" ", "_")}'
        rows = []
        for kind, (bets, hits, cost, ret, best) in res.items():
            if bets:
                rows.append([kind, bets, hits, f'{100 * hits / bets:.1f}%', round(cost), round(ret),
                             round(ret - cost), f'{100 * (ret - cost) / cost:.1f}%', round(best)])
        ctx.table(title, ['bet', 'races', 'hits', 'hit%', 'outlay', 'return', 'profit', 'ROI', 'biggest'], rows)
    # $10 flexi on the top 4 ML picks in every leg (4x4x4x4 = 256 combinations, 3.9%).
    detail = quaddie_detail(races, divs)
    ctx.table('quaddie_ml_top4_10dollar', ['day', 'track', 'bet', 'legs', 'winners', 'ML rank of each winner',
                                           'dividend $1', 'hit', 'return on $10'], detail, limit=500)
    for product in ('Early Quadrella', 'Quadrella', None):
        rows = [r for r in detail if product is None or r[2] == product]
        if rows:
            ret = sum(r[8] for r in rows)
            emit('quaddie_ml_top4_10dollar', f"#total {product or 'both'}: {len(rows)} bets, {sum(1 for r in rows if r[7])} hits, "
                                             f"outlay ${10 * len(rows)}, return ${ret:.2f}, profit ${ret - 10 * len(rows):.2f}")
