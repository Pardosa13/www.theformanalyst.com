"""Best Bets rules: trials on the ML model's top pick, three 3yo colt trials, plus one LAY rule.

21 Dec 2026: three 3yo colt trials added (COLT_RULE_KEYS). A colt is a male
horse that has not been gelded. A read-only check of every settled race
(about 82,000 runners, Feb-Dec 2026, starting price) found:
- every 3yo colt, backed blind: 786 bets, -25.7% (no edge on its own);
- a 3yo colt that is the favourite: 127 bets, 47% won, +9.9% (+10.7% at
  Betfair after 8% on 117 of them), where other favourites lost 9-15%;
- a 3yo colt that is the ML top pick (16 Oct - 20 Dec 2026): 38 bets, 50%
  won, +25.3%;
- both the favourite and the ML top pick: 30 bets, 57% won, about +30%.
The favourite there was the starting-price favourite; live, it is the
Ladbrokes favourite before the jump. Picked after seeing the results and
on few bets, so not proven. 2yo colts were checked too and left out: as
favourite they lost 41% (25 bets).

17 Dec 2026: the three rules below that this history describes (favourite +
ML "quiet", the $2-$3 favourite + ML + PFAI, and the ML pick that is not the
favourite) were dropped after a read-only check found them losing; see
DROPPED_RULE_KEYS. The rules left are the 9 Dec 2026 ML pick trials and the
LAY rule.

From 21 Nov 2026 a second, narrower rule runs as a trial: the favourite at
$2-$3 that the ML and PFAI both have on top, where the analyzer does not.

This replaced the place rules on the Best Bets page (place_bet.py still keeps
the place rules' record for the ML Data page). It is a short-list for a
person to check against race replays, not a proven winner.

Where it came from: a read-only sweep on 15 Nov 2026 of every mix of the
favourite and five top picks (analyzer, ML, PFAI, time rating, weight-class
rating) over about 77,000 runners, Feb-Nov 2026, at Betfair prices after 8%
commission. What it found:

- More ratings agreeing made a favourite WORSE, not better: none of the four
  non-ML ratings -3.4%, three or more -8.1%, all four -12.0%. When everything
  lines up the price is already too short.
- The ML model is the exception. A favourite the ML also picks about broke
  even (+0.7% on 1,889 bets), and did best when the other ratings mostly
  did NOT agree (+4.0% on 1,061 bets): the one rule kept.
- Nothing here is a proven profit. The rule loses at the starting price.
  Before 16 Oct 2026 the ML scores were worked out after the race, so the
  ML figures may flatter it.

The rule needs the live market (who is favourite), so picks are made and
recorded when the Best Bets page is opened before the jump. Route keys
start with "agree_" or "colt3_": betfair_check.py counts every route that does not
start with "place" or "lay" in the win record.

The page also lists one LAY bet (LAY_RULES): a favourite to bet AGAINST.
"""
import json
from dataclasses import dataclass
from types import SimpleNamespace


@dataclass(frozen=True)
class Rule:
    key: str        # stored in Prediction.best_bet_routes; never a substring of another key
    name: str       # plain words, shown on the page
    short: str      # toggle button
    bet: str        # 'win' or 'place': the bet the sweep found closer to break even
    bets: int       # bets in the sweep
    win_pct: float
    place_pct: float    # None when the sweep did not measure it
    win_roi: float      # Betfair price after commission
    place_roi: float    # Betfair place price after commission; None when not measured
    note: str = ''
    # True: the graph line counts every race since the current ML model took
    # over, worked out from stored prices (track_chart), not just the picks
    # recorded on the page.
    backfilled: bool = False
    # False for a rule that does not need the runner to be the ML's top pick
    # (the 3yo colt favourite), so a newer ML score never takes it off.
    needs_ml_top: bool = True


RULES = (
    # Added 9 Dec 2026 from a read-only look at the current champion's first
    # 238 top picks (4-9 Dec 2026). Tested figures are the ML's top pick in
    # every race it scored, chosen on the last Ladbrokes price before the
    # jump and paid at the starting price.
    Rule('agree_ml_2to3',
         'ML top pick at $2-$3 (favourite or not)',
         'ML pick $2-3', 'win', 80, 47.5, None, 15.9, None,
         'Added 9 Dec 2026 as a trial. 80 bets 4-9 Dec 2026: 38 won, +15.9% at the starting price. '
         'Under $2 and over $3 lost. Six days of races: too few to trust.', backfilled=True),
    Rule('agree_ml_all3',
         'ML top pick that is also the favourite, the analyzer top pick and the PFAI top pick',
         'ML + all 3 agree', 'win', 44, 47.7, None, 8.5, None,
         'Added 9 Dec 2026 as a trial. 44 bets 4-9 Dec 2026: 21 won, +8.5% at the starting price. '
         'Wins often but at short prices. Too few bets to trust.', backfilled=True),
    Rule('agree_ml_gap',
         "ML top pick 10-20 points clear of the ML's second pick (win chance)",
         'ML 10-20 pts clear', 'win', 56, 41.1, None, 2.0, None,
         'Added 9 Dec 2026 as a trial. 56 bets 4-9 Dec 2026: 23 won, +2.0% at the starting price. '
         'Under 2 points clear lost 39%; 20+ points clear lost 24% (prices too short).', backfilled=True),
    # 3yo colt trials, added 21 Dec 2026 (see the module notes). Tested
    # figures are at the starting price. A horse can fit more than one.
    Rule('colt3_fav',
         '3yo colt that is the favourite',
         '3yo colt favourite', 'win', 127, 47.2, None, 9.9, None,
         'Added 21 Dec 2026 as a trial. A colt is a male horse that has not been gelded. '
         '127 bets Feb-Dec 2026: 60 won, +9.9% at the starting price (+10.7% at Betfair after 8%). '
         'Other favourites lost 9-15% over the same races. Too few bets to trust.',
         needs_ml_top=False),
    Rule('colt3_mltop',
         'ML top pick that is a 3yo colt',
         '3yo colt ML pick', 'win', 38, 50.0, None, 25.3, None,
         'Added 21 Dec 2026 as a trial. 38 bets 16 Oct-20 Dec 2026: 19 won, +25.3% at the starting price. '
         "The ML's other top picks lost 9-24% over the same weeks. Nine weeks of races: too few to trust."),
    Rule('colt3_both',
         '3yo colt that is both the favourite and the ML top pick',
         '3yo colt fav + ML pick', 'win', 30, 56.7, None, 30.0, None,
         'Added 21 Dec 2026 as a trial. 30 bets 16 Oct-20 Dec 2026: 17 won, about +30% at the starting price. '
         'The strongest of the three colt rules but the fewest bets. A horse here also fits the other two.'),
)
COLT_RULE_KEYS = ('colt3_fav', 'colt3_mltop', 'colt3_both')
RULES_BY_KEY = {rule.key: rule for rule in RULES}
ROUTE_KEYS = tuple(rule.key for rule in RULES)

# LAY bets: bet AGAINST the horse on Betfair. Kept apart from RULES so a lay
# is never shown, counted or posted as a horse to back. For a lay rule,
# win_pct is how often the horse WON (the lay lost) and win_roi is the lay
# return per $1 risked; the place figures are unused.
# The best of 32 lay ideas checked read-only on 15 Nov 2026: 269 lay bets,
# +8.4% per $1 risked (+16.0% Feb-Jun, +5.2% Jul-Oct), against -3.2% for
# laying every favourite. Picked with hindsight, so it is flattered.
LAY_RULES = (
    Rule('lay_fav_ml_other_3of4',
         'LAY: Favourite the ML does not pick, but 3 or more ratings do',
         'LAY: ML against it', 'lay', 269, 27.1, 0.0, 8.4, 0.0,
         'The horse won 27% of the time; any favourite wins 34%. Ahead in both halves of the year '
         '(+16.0%, +5.2%). On races the ML scored before the jump: 39 lay bets, +16.9%.'),
)
LAY_RULES_BY_KEY = {rule.key: rule for rule in LAY_RULES}
ALL_RULES = RULES + LAY_RULES
ALL_RULES_BY_KEY = {rule.key: rule for rule in ALL_RULES}

# Rules that made picks for a short time and were taken off the page. Their
# keys stay reserved so an old saved route is never mistaken for a new rule.
#   agree_ml_pfai_fav       favourite + ML + PFAI (15 Nov 2026 only)
#   agree_fav_3of4_mid      favourite, 3+ ratings, 8-11 runners (15 Nov 2026 only)
#   agree_fav_3of4_odds_on  favourite under $2, 3+ ratings (15 Nov 2026 only)
# Dropped 17 Dec 2026 after a read-only check of every pick since 16 Oct 2026
# (recorded picks at the starting price unless named):
#   agree_ml_fav_quiet      favourite + ML, at most one other rating: 569 bets,
#                           -13.4% at SP, +2.0% at Betfair (241 bets)
#   agree_fav_ml_pf_2to3    $2-$3 favourite + ML + PFAI: 35 bets, 10 won, -33.1%
#   agree_ml_not_fav        ML pick that is not the favourite: 50 bets, 6 won,
#                           -58.4%; every race since 16 Oct: 482 bets, -22.9%.
#                           As a Super Bet with $2-$3: 43 bets, -38.8%
DROPPED_RULE_KEYS = ('agree_ml_fav_quiet', 'agree_fav_ml_pf_2to3', 'agree_ml_not_fav')


def _load(value):
    while isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value


def _whole(value):
    """'3', 3 or '3.0' -> 3; anything else -> None."""
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return int(number) if number == int(number) else None


def ratings_ranks(race):
    """{tab number: {'pf': rank, 't': rank, 'w': rank}} from the race's saved PuntingForm ratings.

    pf = PFAI, t = time rating, w = weight-class rating. The saved blob can
    hold the whole meeting, so only this race's runners are kept.
    """
    blob = _load(getattr(race, 'ratings_json', None))
    items = (blob.get('payLoad') or []) if isinstance(blob, dict) else []
    out = {}
    for item in items:
        if not isinstance(item, dict) or str(item.get('raceNo')) != str(getattr(race, 'race_number', None)):
            continue
        tab = _whole(item.get('tabNo'))
        if tab is None:
            continue
        ranks = out.setdefault(tab, {})
        for key, field in (('pf', 'pfaiRank'), ('t', 'timeRank'), ('w', 'weightClassRank')):
            rank = _whole(item.get(field))
            if rank is not None and (key not in ranks or rank < ranks[key]):
                ranks[key] = rank
    return out


def is_three_year_old_colt(horse):
    """True when the horse's form data says it is a 3yo colt (male, not gelded)."""
    csv_data = _load(getattr(horse, 'csv_data', None))
    if not isinstance(csv_data, dict):
        return False
    sex = str(csv_data.get('horse sex') or '').strip().lower()
    return sex == 'colt' and _whole(csv_data.get('horse age')) == 3


def _tab(horse):
    csv_data = _load(getattr(horse, 'csv_data', None))
    return _whole(csv_data.get('horse number')) if isinstance(csv_data, dict) else None


def race_signals(race):
    """Which top picks each runner holds: {horse_id: signals}, has_ratings.

    signals: a (analyzer top), ml (ML top), pf / t / w (PFAI, time and
    weight-class rank 1), n4 (how many of a, pf, t, w), ml_other (the ML's
    top pick is a different runner) and colt3 (the runner is a 3yo colt). Scratched runners are left out.
    has_ratings is False when the race has no saved PFAI ranks: the rules
    count ratings, so they make no picks there.
    """
    active = [h for h in getattr(race, 'horses', []) or []
              if not getattr(h, 'is_scratched', False) and getattr(h, 'prediction', None)]
    ranks = ratings_ranks(race)
    by_horse = {h.id: ranks.get(_tab(h), {}) for h in active}
    has_ratings = any('pf' in r for r in by_horse.values())

    a_top = max(active, key=lambda h: h.prediction.score or 0).id if active else None
    with_ml = [h for h in active if h.prediction.ml_score is not None]
    ml_top = max(with_ml, key=lambda h: h.prediction.ml_score).id if with_ml else None
    ml_gap = None
    if len(with_ml) > 1:
        first, second = sorted(with_ml, key=lambda h: h.prediction.ml_score, reverse=True)[:2]
        p1 = getattr(first.prediction, 'ml_win_probability', None)
        p2 = getattr(second.prediction, 'ml_win_probability', None)
        if p1 is not None and p2 is not None:
            ml_gap = p1 - p2

    signals = {}
    for h in active:
        r = by_horse[h.id]
        s = {'a': h.id == a_top, 'ml': h.id == ml_top,
             'pf': r.get('pf') == 1, 't': r.get('t') == 1, 'w': r.get('w') == 1}
        s['n4'] = sum(1 for key in ('a', 'pf', 't', 'w') if s[key])
        s['ml_other'] = ml_top is not None and h.id != ml_top
        s['ml_gap'] = ml_gap if s['ml'] else None
        s['colt3'] = is_three_year_old_colt(h)
        signals[h.id] = s
    return signals, has_ratings


def rules_for(signals, is_favourite, price, starters, has_ratings=True):
    """Rules a runner fits, in RULES order. signals: one entry of race_signals().

    price is the live Ladbrokes win price of the favourite. starters is not
    used yet; it stays so a rule that needs it can be added without touching
    the callers.

    The two favourite rules were dropped on 17 Dec 2026 (see the retired
    keys above). The one left is the 3yo colt favourite (21 Dec 2026). A
    favourite that fits the LAY rule is never also a colt pick: a horse is
    never listed both to back and to bet against. The favourite can also fit
    the ML pick rules (ml_pick_rules_for).
    """
    if not signals or not is_favourite or not signals.get('colt3'):
        return []
    if lay_rules_for(signals, True, has_ratings):
        return []
    return [RULES_BY_KEY['colt3_fav']]


def not_favourite_rules_for(signals, is_favourite):
    """Rules for a runner that is NOT the favourite. The only one, the ML pick
    that is not the favourite, was dropped on 17 Dec 2026: it lost (see the
    retired keys above). The ML pick rules still cover such a runner."""
    return []


def ml_pick_rules_for(signals, is_favourite, price):
    """Trial rules for the ML's top pick (9 Dec 2026), favourite or not.

    price is its live Ladbrokes win price. ML pick at $2-$3; ML pick that is
    also the favourite and the analyzer and PFAI top pick; ML pick 10-20
    points clear of the ML's second pick. Then the 3yo colt trials (21 Dec
    2026): the ML pick that is a 3yo colt, and one that is also the favourite.
    """
    if not signals or not signals.get('ml'):
        return []
    keys = []
    if _in_band(price, 2.0, 3.0):
        keys.append('agree_ml_2to3')
    if is_favourite and signals.get('a') and signals.get('pf'):
        keys.append('agree_ml_all3')
    gap = signals.get('ml_gap')
    if gap is not None and 0.10 <= gap < 0.20:
        keys.append('agree_ml_gap')
    if signals.get('colt3'):
        keys.append('colt3_mltop')
        if is_favourite:
            keys.append('colt3_both')
    return [RULES_BY_KEY[key] for key in keys]


def _in_band(price, low, high):
    """True when low <= price < high. A missing or unreadable price is never in the band."""
    try:
        price = float(price)
    except (TypeError, ValueError):
        return False
    return low <= price < high


def lay_rules_for(signals, is_favourite, has_ratings=True):
    """Lay rules a runner fits: the favourite, top pick of 3+ ratings, and the ML picks another horse."""
    if not signals or not is_favourite or not has_ratings:
        return []
    if signals['n4'] >= 3 and signals['ml_other']:
        return [LAY_RULES_BY_KEY['lay_fav_ml_other_3of4']]
    return []


def stale_rule_keys(routes, signals):
    """Saved rule keys a runner no longer fits on the ML's newest score.

    A pick is saved the first time it fits, often hours before the jump. The
    ML scores each race again close to the start and its top pick can change.
    Every back rule but the 3yo colt favourite needs the runner to be the
    ML's top pick; the lay rule needs the ML to pick another runner. signals is None for a scratched
    runner, which keeps no pick. The market is not checked here: who is
    favourite can only be read from live prices.
    """
    saved = {r.strip() for r in str(routes or '').split(',') if r.strip()}
    stale = []
    for rule in ALL_RULES:
        if rule.key not in saved:
            continue
        if not signals:
            stale.append(rule.key)
        elif rule.bet == 'lay' and not signals['ml_other']:
            stale.append(rule.key)
        elif rule.bet != 'lay' and rule.needs_ml_top and not signals['ml']:
            stale.append(rule.key)
    return stale


def recorded_rules(routes):
    """Rules named in a saved Prediction.best_bet_routes value: back rules, then lay rules."""
    saved = {r.strip() for r in str(routes or '').split(',')}
    return [rule for rule in ALL_RULES if rule.key in saved]


def bet_type(rules):
    """'lay' when any rule is a lay rule; else 'win' when any is a win rule; else 'place'.

    Lay comes first on purpose: a horse must never be posted as a bet to
    back when it was listed as one to bet against.
    """
    if any(rule.bet == 'lay' for rule in rules):
        return 'lay'
    return 'win' if any(rule.bet == 'win' for rule in rules) else 'place'


def lay_return(won, betfair_price, commission=0.08):
    """Return of a lay risking 1 unit: -1 when the horse wins, else the backer's stake less commission."""
    return -1.0 if won else (1 - commission) / (betfair_price - 1)


def lay_record(session, since=None):
    """Live record of each lay rule: picks recorded on Best Bets before the jump.

    since: count only races starting at or after it.

    {key: {'bets', 'priced', 'horse_lost_rate', 'roi'}}. roi is the return
    per 100 risked at the Betfair price, over the bets that have one.
    """
    from sqlalchemy import text
    out = {}
    for rule in LAY_RULES:
        rows = session.execute(text(
            "SELECT r.finish_position AS fin, r.bsp FROM predictions p "
            "JOIN horses h ON h.id = p.horse_id JOIN races rc ON rc.id = h.race_id "
            "JOIN results r ON r.horse_id = h.id "
            "WHERE p.best_bet_routes LIKE :route AND r.finish_position > 0 "
            "AND rc.results_incomplete IS NOT TRUE AND p.best_bet_qualified_at IS NOT NULL "
            "AND rc.start_time_utc IS NOT NULL AND p.best_bet_qualified_at < rc.start_time_utc"
            + _since_sql(since)),
            _params(rule, since)).fetchall()
        priced = [lay_return(row[0] == 1, row[1]) for row in rows if row[1] and row[1] > 1]
        out[rule.key] = {
            'bets': len(rows),
            'priced': len(priced),
            'horse_lost_rate': 100.0 * sum(1 for row in rows if row[0] != 1) / len(rows) if rows else None,
            'roi': 100.0 * sum(priced) / len(priced) if priced else None,
        }
    return out


CHART_STAKE = 10.0


def _since_sql(since):
    return " AND rc.start_time_utc >= :since" if since else ""


def _params(rule, since):
    params = {'route': f'%{rule.key}%'}
    if since:
        params['since'] = since
    return params


def _iso_utc(value):
    """A race's UTC start as 'YYYY-MM-DDTHH:MM:SSZ' for the graph's time
    filter (Postgres gives a datetime, SQLite a string). '' when unknown."""
    if not value:
        return ''
    text_value = value.isoformat() if hasattr(value, 'isoformat') else str(value)
    text_value = text_value.replace(' ', 'T').split('.')[0].split('+')[0]
    return text_value.rstrip('Z') + 'Z'


def chart(session, since=None):
    """Running profit of each rule, one point per bet, for the Best Bets graph.

    Only bets listed on the Best Bets page before the jump count, in the
    order the races started.
    - Picks: a $10 win bet at the starting price.
    - Lay bets: risking $10 at the Betfair price. Until the monthly Betfair
      price loads, the starting price stands in and the bet is marked as an
      estimate (the Betfair price is usually a little higher, so an estimated
      lay win is a little too big).

    Returns {'series': [{'key', 'name', 'short', 'kind', 'bets', 'won',
    'profit', 'estimated', 'history': [{'date', 'meeting', 'race', 'horse',
    'price', 'won', 'profit', 'cumulative', 'estimate'} per bet]}]}.
    A horse that fits two rules is a bet on each rule's line.
    since: count only races starting at or after it.
    Rules with backfilled=True take their line from track_chart instead:
    every race since the current ML model took over.
    """
    from sqlalchemy import text
    series = []
    backfilled = {}
    if any(rule.backfilled for rule in ALL_RULES):
        try:
            backfilled = {s['key']: s for s in track_chart(session, since)}
        except Exception:
            # Keep the rest of the graph when these lines cannot be worked out.
            session.rollback()
    for rule in ALL_RULES:
        if rule.bet == 'lay' and SUPER_BET_KEY not in [x['key'] for x in series]:
            for k in SUPER_LINE_KEYS:
                series.append(backfilled.get(k) or _empty_series(key=k))
        if rule.backfilled:
            series.append(backfilled.get(rule.key) or _empty_series(rule))
            continue
        rows = session.execute(text(
            "SELECT m.date AS day, m.meeting_name AS meeting, rc.race_number AS race, h.horse_name AS horse, "
            "r.finish_position AS fin, r.sp, r.bsp, rc.start_time_utc AS start "
            "FROM predictions p JOIN horses h ON h.id = p.horse_id JOIN races rc ON rc.id = h.race_id "
            "JOIN meetings m ON m.id = rc.meeting_id JOIN results r ON r.horse_id = h.id "
            "WHERE p.best_bet_routes LIKE :route AND r.finish_position > 0 "
            "AND rc.results_incomplete IS NOT TRUE AND p.best_bet_qualified_at IS NOT NULL "
            "AND rc.start_time_utc IS NOT NULL AND p.best_bet_qualified_at < rc.start_time_utc"
            + _since_sql(since) + " ORDER BY rc.start_time_utc, h.id"),
            _params(rule, since)).fetchall()
        lay = rule.bet == 'lay'
        history, good, profit, estimated = [], 0, 0.0, 0
        for day, meeting, race, horse, fin, sp, bsp, start in rows:
            won = fin == 1
            estimate = False
            if lay:
                price = bsp if bsp and bsp > 1 else sp
                if not price or price <= 1:
                    continue                      # no price at all yet: cannot be settled
                estimate = not (bsp and bsp > 1)
                result = lay_return(won, price) * CHART_STAKE
                good += 0 if won else 1           # a lay is a good result when the horse loses
            else:
                price = sp
                if won and not sp:
                    continue
                result = ((sp - 1) if won else -1.0) * CHART_STAKE
                good += 1 if won else 0
            estimated += 1 if estimate else 0
            profit += result
            history.append({'date': str(day)[:10] if day else '', 'start': _iso_utc(start),
                            'meeting': meeting or '', 'race': race,
                            'horse': horse or '', 'price': price, 'won': won,
                            'profit': round(result, 2), 'cumulative': round(profit, 2), 'estimate': estimate})
        series.append({'key': rule.key, 'name': rule.name, 'short': rule.short, 'kind': 'lay' if lay else 'pick',
                       'bets': len(history), 'won': good, 'profit': round(profit, 2), 'estimated': estimated,
                       'history': history})
    return {'series': series}


# Backfilled graph lines (rules with backfilled=True): the ML's top pick in
# every race the current champion scored (the same races as the ML Data
# page), worked out from stored data, so the line starts with the champion
# and grows each day whether or not the page was opened. "Favourite" and the
# price are the last Ladbrokes price before the jump (live_odds_snapshots),
# never the starting price. Each bet is paid at the starting price like the
# other picks.
BACKFILLED_RULES = tuple(rule for rule in RULES if rule.backfilled)


# Super Bet (9 Dec 2026): the ML pick at $2-$3 that also fits the "all 3
# agree" rule (with or without 10-20 points clear). Narrowed 19 Dec 2026: the
# $2-$3 + 10-20 clear pairing without all 3 agree was taken off after this
# champion's recorded picks 10-19 Dec lost: 73 bets, 25 won, -$147 on $10 at
# the starting price. Same run: $2-$3 + all 3 + 10-20 clear 22 bets, +$103;
# $2-$3 + all 3 agree alone 32 bets, -$13. Too few bets to trust.
# First version's notes: Not a rule of its own: a badge
# on the pick and a line on the graph. On the champion's first 238 races
# (4-9 Dec 2026, starting price): 79 bets, 38 won, +17.3%. Two or more
# banners WITHOUT the $2-$3 one lost (15 bets, 4 won, -30.3%).
# The 3yo colt rules (21 Dec 2026) play no part in it.
SUPER_BET_KEY = 'super_bet'
SUPER_BET_NAME = 'Super Bets A and B together: ML top pick at $2-$3 that the favourite, analyzer and PFAI agree on'
SUPER_BET_SHORT = '\u2b50 Super Bets A + B'
# Each kind of Super Bet also gets its own graph line (19 Dec 2026), named as
# on Telegram. Graph keys only, never saved as routes.
SUPER_TOP_KEY = 'super_top'
SUPER_TOP_NAME = 'Super Bet A: $2-$3 + all 3 agree + 10-20 points clear'
SUPER_TOP_SHORT = '\u2b50 Super Bet A: all 3 + 10-20 clear'
SUPER_ALL3_KEY = 'super_all3'
SUPER_ALL3_NAME = 'Super Bet B: $2-$3 + all 3 agree, not 10-20 points clear'
SUPER_ALL3_SHORT = '\u2b50 Super Bet B: all 3 only'
SUPER_LINE_KEYS = (SUPER_TOP_KEY, SUPER_ALL3_KEY, SUPER_BET_KEY)


def is_super_bet(keys):
    """True when the saved back-rule keys hold both the $2-$3 ML pick and the all 3 agree rule."""
    back = set(keys or ())
    return 'agree_ml_2to3' in back and 'agree_ml_all3' in back


def super_kind_key(keys):
    """SUPER_TOP_KEY (A) or SUPER_ALL3_KEY (B) for a Super Bet's rule keys, else None."""
    if not is_super_bet(keys):
        return None
    return SUPER_TOP_KEY if 'agree_ml_gap' in set(keys) else SUPER_ALL3_KEY


# What the Telegram reminder says under the horse (bet_alerts.message), and
# what the Best Bets page shows beside each pick, so the two always match.
# Set 19 Dec 2026 by the owner.
TOP_SUPER_KEYS = frozenset({'agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap'})
TOP_SUPER_RULES_TEXT = ('Rules: \n\n'
                        'Proven Sweet Spot $2-$3 and Machine Learning Model agrees with PFAI and Analyzer Code. '
                        'And horse is 10-20 ML ranking points rated in 1st.')
ALL3_SUPER_KEYS = frozenset({'agree_ml_2to3', 'agree_ml_all3'})
ALL3_SUPER_RULES_TEXT = ('Rules: \n\n'
                         'Sweet Spot $2-$3 and Machine Learning Model agrees with PFAI and Analyzer Code '
                         '(and it is the favourite). These picks are close to break even so far: '
                         'have the form reviewed by a human before betting.')
LAY_WHY_TEXT = ('Why lay it:\n\n'
                'Favourite the Machine Learning Model does NOT rate as the winner, even though 3 or more '
                'of the other ratings (PFAI, Analyzer Code, time, weight-class) have it on top. '
                'Back this horse to lose on Betfair.')


def is_colt_pick(keys):
    """True when the saved keys hold any 3yo colt rule."""
    return any(key in COLT_RULE_KEYS for key in keys or ())


# What each 3yo colt rule means (21 Dec 2026), for Telegram and the page.
# A horse that fits colt3_both also fits the other two, so 'both' says it all.
COLT_WHAT_TEXT = 'A 3yo colt: a 3-year-old male horse that has not been gelded.'
COLT_MEANING = {
    'colt3_fav': 'It is the favourite. Tested: 127 bets, won 47%, +$10 per $100 (Feb-Dec 2026).',
    'colt3_mltop': 'It is the ML top pick. Tested: 38 bets, won 50%, +$25 per $100 (16 Oct-20 Dec 2026).',
    'colt3_both': ('It is the favourite AND the ML top pick. Tested: 30 bets, won 57%, '
                   '+$30 per $100 (16 Oct-20 Dec 2026).'),
}
COLT_CAVEAT_TEXT = 'Tested at the starting price. A trial on few bets, not a proven winner. Win bet.'


def colt_reason(keys):
    """The 3yo colt "Rules:" text for a pick's rule keys, or '' when it fits no colt rule."""
    keys = set(keys or ())
    colt = [key for key in COLT_RULE_KEYS if key in keys]
    if not colt:
        return ''
    if 'colt3_both' in colt:
        colt = ['colt3_both']
    return '\n'.join(['3yo colt rules:', '', COLT_WHAT_TEXT] + [COLT_MEANING[key] for key in colt]
                     + [COLT_CAVEAT_TEXT])


def alert_reason(keys, lay=False, kind=None):
    """The "Rules:" / "Why lay it:" text for a pick's rule keys.

    kind='colt' gives the 3yo colt text only (the colt Telegram reminder).
    Otherwise the colt keys are left out, so a Super Bet that is also a colt
    reads the same as any other Super Bet.
    """
    if kind == 'colt':
        return colt_reason(keys)
    keys = set(keys or ()) - set(COLT_RULE_KEYS)
    if lay and 'lay_fav_ml_other_3of4' in keys:
        return LAY_WHY_TEXT
    if not lay and TOP_SUPER_KEYS <= keys:
        return TOP_SUPER_RULES_TEXT
    if not lay and keys == ALL3_SUPER_KEYS:
        return ALL3_SUPER_RULES_TEXT
    rules = [ALL_RULES_BY_KEY[k] for k in ALL_RULES_BY_KEY if k in keys]
    return 'Rules: ' + '; '.join(rule.short for rule in rules)


def track_line_keys(runners, top_ranks=None, has_ratings=False):
    """Back rules the ML's top pick fitted in one race, the same checks the page makes live.

    runners: dicts with horse_id, ml_score, mlp (raw ML win chance), a_score
    and price (last Ladbrokes price before the jump, or None). top_ranks: the
    top pick's PuntingForm ranks {'pf', 't', 'w'}; has_ratings: the race has
    saved PFAI ranks. Returns (top pick, rule keys).
    """
    with_ml = [r for r in runners if r.get('ml_score') is not None]
    if not with_ml:
        return None, []
    order = sorted(with_ml, key=lambda r: r['ml_score'], reverse=True)
    top = order[0]
    price = top.get('price')
    priced = [r['price'] for r in runners if r.get('price') and r['price'] > 1]
    is_fav = bool(price and priced and price <= min(priced))
    a_best = max((r['a_score'] for r in runners if r.get('a_score') is not None), default=None)
    ranks = top_ranks or {}
    sig = {'a': a_best is not None and top.get('a_score') == a_best, 'ml': True,
           'pf': ranks.get('pf') == 1, 't': ranks.get('t') == 1, 'w': ranks.get('w') == 1, 'ml_other': False}
    sig['n4'] = sum(1 for key in ('a', 'pf', 't', 'w') if sig[key])
    sig['ml_gap'] = None
    if len(order) > 1 and top.get('mlp') is not None and order[1].get('mlp') is not None:
        sig['ml_gap'] = top['mlp'] - order[1]['mlp']
    if is_fav:
        rules = rules_for(sig, True, price, len(runners), has_ratings) + ml_pick_rules_for(sig, True, price)
    elif priced and price:
        rules = not_favourite_rules_for(sig, False) + ml_pick_rules_for(sig, False, price)
    else:
        rules = []
    return top, [rule.key for rule in rules]


def _rows_by_id(session, sql, ids):
    """{id: row} for `sql` (which holds {ids}) over the ids, a chunk at a time."""
    from sqlalchemy import text
    out, ids = {}, sorted(set(ids))
    for first in range(0, len(ids), 500):
        chunk = ids[first:first + 500]
        params = {f'i{n}': value for n, value in enumerate(chunk)}
        for row in session.execute(text(sql.format(ids=', '.join(f':i{n}' for n in range(len(chunk))))),
                                   params).fetchall():
            out[row[0]] = row
    return out


# The last Ladbrokes price taken before the jump, for one runner.
_PRE_JUMP_PRICE = ("(SELECT o.odds FROM live_odds_snapshots o WHERE o.race_id = rc.id AND o.horse_id = h.id "
                   "AND o.odds > 1 AND o.captured_at < rc.start_time_utc ORDER BY o.captured_at DESC LIMIT 1)")


def _empty_series(rule=None, key=SUPER_BET_KEY):
    """An empty backfilled line for a rule, or for a Super Bet line (key) when rule is None."""
    names = {SUPER_BET_KEY: (SUPER_BET_NAME, SUPER_BET_SHORT), SUPER_TOP_KEY: (SUPER_TOP_NAME, SUPER_TOP_SHORT),
             SUPER_ALL3_KEY: (SUPER_ALL3_NAME, SUPER_ALL3_SHORT)}
    key, name, short = (rule.key, rule.name, rule.short) if rule else (key,) + names[key]
    return {'key': key, 'name': name, 'short': short, 'kind': 'pick', 'backfilled': True,
            'bets': 0, 'won': 0, 'profit': 0.0, 'estimated': 0, 'history': []}


def track_chart(session, since):
    """Graph series for BACKFILLED_RULES and the Super Bet: a $10 win bet at the
    starting price on the ML's top pick in each settled race the champion
    promoted at `since` scored before the jump. No champion (since None):
    empty lines."""
    if not since:
        return [_empty_series(rule) for rule in BACKFILLED_RULES] + [_empty_series(key=k) for k in SUPER_LINE_KEYS]
    from sqlalchemy import text
    sql = """
        SELECT rc.id AS race_id, m.date AS day, m.meeting_name AS meeting, rc.race_number AS race,
               rc.start_time_utc AS start, h.id AS horse_id, h.horse_name AS horse, p.ml_score, p.ml_win_probability AS mlp,
               p.score AS a_score, r.finish_position AS fin, r.sp,
               {price} AS price
        FROM predictions p
        JOIN horses h ON h.id = p.horse_id
        JOIN races rc ON rc.id = h.race_id
        JOIN meetings m ON m.id = rc.meeting_id
        JOIN results r ON r.horse_id = h.id
        WHERE p.ml_score IS NOT NULL
          AND p.ml_scored_at IS NOT NULL AND rc.start_time_utc IS NOT NULL
          AND p.ml_scored_at < rc.start_time_utc
          AND rc.results_incomplete IS NOT TRUE
          AND COALESCE(h.is_scratched, FALSE) = FALSE
          AND r.finish_position > 0 AND r.sp IS NOT NULL
          AND rc.start_time_utc >= :since
          AND NOT EXISTS (SELECT 1 FROM horses h3 JOIN predictions p3 ON p3.horse_id = h3.id
                          WHERE h3.race_id = rc.id AND p3.ml_scored_at < :since)
        ORDER BY rc.start_time_utc, rc.id, h.id
    """
    try:
        rows = session.execute(text(sql.format(price=_PRE_JUMP_PRICE)), {'since': since}).fetchall()
    except Exception:
        # No odds table yet (a fresh database): no prices, so no favourite and no $2-$3.
        session.rollback()
        rows = session.execute(text(sql.format(price='NULL')), {'since': since}).fetchall()

    races = {}
    for row in rows:
        (race_id, day, meeting, race, start, horse_id, horse, ml_score, mlp, a_score, fin, sp, price) = tuple(row)
        races.setdefault(race_id, []).append({
            'day': day, 'start': start, 'meeting': meeting, 'race': race, 'horse_id': horse_id, 'horse': horse,
            'ml_score': ml_score, 'mlp': mlp, 'a_score': a_score,
            'fin': fin, 'sp': sp, 'price': float(price) if price else None})

    # PuntingForm ranks: the race's saved ratings and each top pick's tab number.
    tops = {race_id: max((r for r in runners if r['ml_score'] is not None), key=lambda r: r['ml_score'])
            for race_id, runners in races.items()}
    ratings = _rows_by_id(session, "SELECT id, race_number, ratings_json FROM races WHERE id IN ({ids})", list(races))
    horses = _rows_by_id(session, "SELECT id, csv_data FROM horses WHERE id IN ({ids})",
                         [top['horse_id'] for top in tops.values()])

    lines = {rule.key: _empty_series(rule) for rule in BACKFILLED_RULES}
    for k in SUPER_LINE_KEYS:
        lines[k] = _empty_series(key=k)
    for race_id, runners in races.items():          # already in race start order
        rating_row = ratings.get(race_id)
        ranks = ratings_ranks(SimpleNamespace(race_number=rating_row[1], ratings_json=rating_row[2])) \
            if rating_row else {}
        horse_row = horses.get(tops[race_id]['horse_id'])
        tab = _tab(SimpleNamespace(csv_data=horse_row[1])) if horse_row else None
        has_ratings = any('pf' in r for r in ranks.values())
        top, keys = track_line_keys(runners, ranks.get(tab, {}), has_ratings)
        if is_super_bet(keys):
            keys = keys + [super_kind_key(keys), SUPER_BET_KEY]
        for key in keys:
            s = lines.get(key)
            if s is None:                           # a rule whose line comes from the recorded picks
                continue
            won = top['fin'] == 1
            result = ((top['sp'] - 1) if won else -1.0) * CHART_STAKE
            s['profit'] += result
            s['won'] += 1 if won else 0
            s['history'].append({'date': str(top['day'])[:10] if top['day'] else '', 'start': _iso_utc(top['start']),
                                 'meeting': top['meeting'] or '',
                                 'race': top['race'], 'horse': top['horse'] or '', 'price': top['sp'], 'won': won,
                                 'profit': round(result, 2), 'cumulative': round(s['profit'], 2),
                                 'estimate': False})
    out = []
    for s in lines.values():
        s['bets'] = len(s['history'])
        s['profit'] = round(s['profit'], 2)
        out.append(s)
    return out
