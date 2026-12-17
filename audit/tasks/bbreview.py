"""How is each Best Bets rule really going? (17 Dec 2026)

1. RECORDED: the picks the Best Bets page stored before the jump
   (Prediction.best_bet_routes), one line per rule plus the Super Bet.
   Win rules paid at the starting price and at Betfair after 8% commission;
   the lay rule per $1 risked at Betfair.
2. BACKFILL: the ML's top pick in every settled race the ML scored before the
   jump, run through the site's own rule code (best_bet_rules.track_line_keys)
   on the last Ladbrokes price before the jump. Every back rule, the Super
   Bet, each Super Bet pairing, price bands, and the result split by period
   so a rule that only won in one patch shows up.
"""
import sys
from collections import defaultdict
from types import SimpleNamespace

from audit.run_audit import emit

sys.path.insert(0, "/app")
import best_bet_rules as bbr  # noqa: E402

COMM = 0.08
PRICE = ("(SELECT o.odds FROM live_odds_snapshots o WHERE o.race_id = rc.id AND o.horse_id = h.id "
         "AND o.odds > 1 AND o.captured_at < rc.start_time_utc ORDER BY o.captured_at DESC LIMIT 1)")
PERIODS = (('a 16Oct-16Nov', '2026-10-16', '2026-11-17'),
           ('b 17Nov-3Dec', '2026-11-17', '2026-12-04'),
           ('c 4Dec-on', '2026-12-04', '2099-01-01'))


def _win(bets):
    """bets: (won, sp, bsp). -> bets, won, win%, avg sp, roi sp, n bsp, roi bsp."""
    n = len(bets)
    if not n:
        return (0, 0, None, None, None, 0, None)
    won = sum(1 for b in bets if b[0])
    roi_sp = 100.0 * sum((b[1] - 1) if b[0] else -1 for b in bets) / n
    priced = [b for b in bets if b[2] and b[2] > 1]
    roi_bf = (100.0 * sum(((b[2] - 1) * (1 - COMM)) if b[0] else -1 for b in priced) / len(priced)
              if priced else None)
    return (n, won, round(100.0 * won / n, 1), round(sum(b[1] for b in bets) / n, 2),
            round(roi_sp, 1), len(priced), round(roi_bf, 1) if roi_bf is not None else None)


WIN_COLS = ['line', 'bets', 'won', 'win%', 'avg_sp', 'roi_sp%', 'n_bf', 'roi_bf%']


def recorded(ctx):
    cols, rows = ctx.rows(
        "SELECT p.best_bet_routes, r.finish_position, r.sp, r.bsp, rc.start_time_utc "
        "FROM predictions p JOIN horses h ON h.id = p.horse_id JOIN races rc ON rc.id = h.race_id "
        "JOIN results r ON r.horse_id = h.id "
        "WHERE COALESCE(p.best_bet_routes, '') <> '' AND r.finish_position > 0 "
        "AND rc.results_incomplete IS NOT TRUE AND p.best_bet_qualified_at IS NOT NULL "
        "AND rc.start_time_utc IS NOT NULL AND p.best_bet_qualified_at < rc.start_time_utc")
    lines = defaultdict(list)
    lays = []
    for routes, fin, sp, bsp, start in rows:
        keys = [k.strip() for k in routes.split(',') if k.strip()]
        won = fin == 1
        for rule in bbr.LAY_RULES:
            if rule.key in keys:
                lays.append((won, bsp, start))
        if sp is None:
            continue
        b = (won, float(sp), float(bsp) if bsp else None)
        for rule in bbr.RULES:
            if rule.key in keys:
                lines[rule.key].append(b)
        if bbr.is_super_bet(keys):
            lines['super_bet'].append(b)
    out = [(k,) + _win(v) for k, v in lines.items()]
    ctx.table('rec.win', WIN_COLS, sorted(out, key=lambda r: -r[1]))
    priced = [bbr.lay_return(w, float(p)) for w, p, _ in lays if p and p > 1]
    ctx.table('rec.lay', ['bets', 'horse_won', 'n_bf', 'roi_per_$1_risked%'],
              [(len(lays), sum(1 for l in lays if l[0]), len(priced),
                round(100.0 * sum(priced) / len(priced), 1) if priced else None)])


def backfill(ctx):
    cols, rows = ctx.rows(f"""
        SELECT rc.id, rc.start_time_utc, h.id, p.ml_score, p.ml_win_probability, p.score,
               r.finish_position, r.sp, r.bsp, {PRICE}
        FROM predictions p JOIN horses h ON h.id = p.horse_id JOIN races rc ON rc.id = h.race_id
        JOIN results r ON r.horse_id = h.id
        WHERE p.ml_score IS NOT NULL AND p.ml_scored_at IS NOT NULL AND rc.start_time_utc IS NOT NULL
          AND p.ml_scored_at < rc.start_time_utc AND rc.results_incomplete IS NOT TRUE
          AND COALESCE(h.is_scratched, FALSE) = FALSE AND r.finish_position > 0 AND r.sp IS NOT NULL
          AND rc.start_time_utc >= '2026-10-16'
        ORDER BY rc.start_time_utc, rc.id, h.id""")
    emit('bf', f'#runners {len(rows)}')
    races = {}
    for race_id, start, hid, ml, mlp, a, fin, sp, bsp, price in rows:
        races.setdefault(race_id, {'start': start, 'runners': []})['runners'].append({
            'horse_id': hid, 'ml_score': ml, 'mlp': mlp, 'a_score': a, 'fin': fin,
            'sp': float(sp), 'bsp': float(bsp) if bsp else None, 'price': float(price) if price else None})
    tops = {rid: max(r['runners'], key=lambda x: x['ml_score'])['horse_id'] for rid, r in races.items()}
    ids = list(races)
    ratings, csvs = {}, {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for rid, rn, rj in ctx.rows("SELECT id, race_number, ratings_json FROM races WHERE id = ANY(%s)",
                                    (chunk,))[1]:
            ratings[rid] = bbr.ratings_ranks(SimpleNamespace(race_number=rn, ratings_json=rj))
    hids = list(tops.values())
    for i in range(0, len(hids), 500):
        for hid, csv in ctx.rows("SELECT id, csv_data FROM horses WHERE id = ANY(%s)", (hids[i:i + 500],))[1]:
            csvs[hid] = bbr._tab(SimpleNamespace(csv_data=csv))

    lines = defaultdict(list)          # key -> bets
    by_period = defaultdict(list)      # (key, period) -> bets
    bands = defaultdict(list)          # (key, band) -> bets
    pairs = defaultdict(list)          # super bet's other rules -> bets
    for rid, race in races.items():
        ranks = ratings.get(rid, {})
        has = any('pf' in r for r in ranks.values())
        top, keys = bbr.track_line_keys(race['runners'], ranks.get(csvs.get(tops[rid]), {}), has)
        if not top or not keys:
            continue
        b = (top['fin'] == 1, top['sp'], top['bsp'])
        if bbr.is_super_bet(keys):
            keys = keys + ['super_bet']
            pairs['+'.join(sorted(k for k in keys if k not in ('agree_ml_2to3', 'super_bet')))].append(b)
        p = top['price']
        band = ('<2' if p < 2 else '2-3' if p < 3 else '3-4' if p < 4 else '4-7' if p < 7 else '7+') if p else 'none'
        day = str(race['start'])[:10]
        period = next((name for name, lo, hi in PERIODS if lo <= day < hi), '?')
        for k in keys:
            lines[k].append(b)
            by_period[(k, period)].append(b)
            bands[(k, band)].append(b)
    ctx.table('bf.all', WIN_COLS, sorted(((k,) + _win(v) for k, v in lines.items()), key=lambda r: -r[1]))
    ctx.table('bf.period', ['line_period'] + WIN_COLS[1:],
              [(f'{k}|{p}',) + _win(v) for (k, p), v in sorted(by_period.items())])
    ctx.table('bf.band', ['line_band'] + WIN_COLS[1:],
              [(f'{k}|{b}',) + _win(v) for (k, b), v in sorted(bands.items())])
    ctx.table('bf.superpairs', ['other_rules'] + WIN_COLS[1:],
              sorted(((k or 'none',) + _win(v) for k, v in pairs.items()), key=lambda r: -r[1]))


def run(ctx):
    recorded(ctx)
    backfill(ctx)
