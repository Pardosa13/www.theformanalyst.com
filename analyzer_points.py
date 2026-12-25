"""Points for the analyzer, learned from every settled race instead of typed in.

The analyzer's notes say which components fit a horse ("Jockey - Hot Form",
"Class Drop - Large"...). fit_points() looks at every past race and works out
what each component is really worth. score_race() adds them up for a new race.

- Points come from how often horses WIN, never from ROI: one long-priced winner
  can give a tiny group a huge ROI.
- All components are fitted together, inside each race. Overlapping ones (three
  different notes about the same close loss) share the credit, not triple it.
- Small samples are pulled towards 0 and components seen on fewer than
  MIN_RUNNERS horses get none, so a new or rare component cannot swing a score.
  Refitting daily hardly moves the ones with thousands of runners.
- No PFAI, no agreement flag that uses it, and no price for today's race.

Scale: a race averages 50. POINTS_PER_STEP matches analyzer.js and
scoring_integrity.reprice_race (exp(score / 15)), so prices worked out from
these scores are the fitted win chances, and every point shown is a real one.

update() refits every morning (backtest.main) and saves to analyzer_points_runs.
run_analyzer() in app.py scores with the newest saved points (apply). With none
saved yet, the old score is used.

A runner with Prediction.points_breakdown set was scored by this file.
"""
import json
import logging
import math
import re
import time

import numpy as np

from notes_parsing import is_scoring_component, parse_notes_components

log = logging.getLogger('analyzer_points')

POINTS_PER_STEP = 15.0
MIN_RUNNERS = 150
PULL_TO_ZERO = 300.0     # the test on real races picked 100 to 1000, month by month
MIN_RACES = 2000
AVERAGE_SCORE = 50.0

PFAI_LINES = '=== PFAI BLEND ==='
LEFT_OUT = ('PFAI', 'Signal', 'Sire')      # sires have been switched off since March 2026
EXTRA = ('Country', 'Ran places', 'Form Tempo')


def components(notes):
    """Names of the components that apply to one runner, from its analyzer notes."""
    return {name for name in parse_notes_components(notes)
            if (is_scoring_component(name) or name.startswith(EXTRA)) and not name.startswith(LEFT_OUT)}


def fit_points(races):
    """{'points': {component: points}, 'runners': {component: count}, 'races': n}

    races: iterable of (list of component sets, index of the winner), one entry
    per settled race with a single winner. Raises ValueError on too few races.
    """
    from scipy.optimize import minimize
    from scipy.sparse import csr_matrix

    races = [(runners, winner) for runners, winner in races if len(runners) >= 2]
    if len(races) < MIN_RACES:
        raise ValueError(f'{len(races)} races is too few to learn points from (need {MIN_RACES})')
    counts = {}
    for runners, _ in races:
        for names in runners:
            for name in names:
                counts[name] = counts.get(name, 0) + 1
    names = sorted(n for n, c in counts.items() if c >= MIN_RUNNERS)
    column = {name: j for j, name in enumerate(names)}

    rows, cols, race_of, won = [], [], [], []
    for r, (runners, winner) in enumerate(races):
        for k, found in enumerate(runners):
            row = len(race_of)
            for name in found:
                if name in column:
                    rows.append(row)
                    cols.append(column[name])
            race_of.append(r)
            won.append(k == winner)
    race_of, won = np.array(race_of), np.array(won, float)
    share = np.array([counts[n] for n in names]) / len(race_of)
    spread = np.sqrt(np.maximum(share * (1 - share), 1e-9))   # rare components are pulled in hardest
    X = csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(len(race_of), len(names)))
    n_races = len(races)

    def loss(b):
        s = X @ (b / spread)
        top = np.full(n_races, -np.inf)
        np.maximum.at(top, race_of, s)
        e = np.exp(s - top[race_of])
        p = e / np.bincount(race_of, e, n_races)[race_of]
        value = -np.log(np.maximum(p[won == 1], 1e-12)).sum() + 0.5 * PULL_TO_ZERO * b @ b
        return value, (X.T @ (p - won)) / spread + PULL_TO_ZERO * b

    fitted = minimize(loss, np.zeros(len(names)), jac=True, method='L-BFGS-B', options={'maxiter': 500})
    if not np.isfinite(fitted.x).all() or not fitted.x.any():
        raise ValueError(f'the fit failed: {fitted.message}')
    points = POINTS_PER_STEP * fitted.x / spread
    return {'points': {n: round(float(v), 3) for n, v in zip(names, points)},
            'runners': {n: counts[n] for n in names}, 'races': n_races}


def score_race(runners, points):
    """Component sets for every runner in a race -> [{'score', 'win_chance', 'why'}].

    'why' lists (component, points), biggest effect first.
    """
    if not runners:
        return []
    totals = [math.fsum(points.get(n, 0.0) for n in found) for found in runners]
    average = math.fsum(totals) / len(totals)
    weights = [math.exp((t - max(totals)) / POINTS_PER_STEP) for t in totals]
    out = []
    for found, total, weight in zip(runners, totals, weights):
        why = sorted(((n, points[n]) for n in found if points.get(n)), key=lambda x: (-abs(x[1]), x[0]))
        out.append({'score': min(100.0, max(0.0, AVERAGE_SCORE + total - average)),
                    'win_chance': weight / math.fsum(weights), 'why': why})
    return out


def apply(results, points):
    """Rescore analyzer.js results in place, race by race.

    'score' becomes the learned score, 'breakdown' the points behind it, and
    the PFAI lines come off the notes. Does nothing without points.
    """
    if not points:
        return results
    races = {}
    for result in results:
        races.setdefault(result['horse'].get('race number'), []).append(result)
    for runners in races.values():
        scored = score_race([components(r.get('notes')) for r in runners], points)
        for result, new in zip(runners, scored):
            result['score'] = round(new['score'], 1)
            result.pop('adjustedScore', None)
            result['notes'] = (result.get('notes') or '').split(PFAI_LINES)[0].rstrip()
            result['breakdown'] = json.dumps([[name, round(p, 1)] for name, p in new['why']])
    return results


_OLD_POINTS_RE = re.compile(r'(?m)^(\s*)[+\-−=]?\s*\d+(?:\.\d+)?\s*:\s*')


def shown_notes(notes, breakdown):
    """Notes as a page shows them: the points used, then what the form showed.

    The stored notes keep the old hand-typed points, because notes_parsing.py
    finds components by them. They no longer count, so they are not shown.
    """
    if not breakdown:
        return notes or ''
    lines = [f'{p:+5.1f}  {name}' for name, p in json.loads(breakdown)]
    form = _OLD_POINTS_RE.sub(r'\1', notes or '').strip()
    return ('Points (learned from past races, biggest first)\n' + '\n'.join(lines or ['none'])
            + '\n\nWhat the form showed\n' + form)


# ── Saved points ─────────────────────────────────────────────────────────────

_CACHE = {}
_CACHE_SECONDS = 600


def latest(engine):
    """Newest saved points, or None. Cached for 10 minutes. Never raises."""
    from sqlalchemy import text
    cached = _CACHE.get('points')
    if cached and time.time() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    points = None
    try:
        with engine.connect() as conn:
            row = conn.execute(text(
                'SELECT points FROM analyzer_points_runs ORDER BY created_at DESC LIMIT 1')).first()
        points = json.loads(row[0]) if row else None
    except Exception as exc:       # table not there yet
        log.warning('No learned analyzer points: %s', exc)
        points = cached[1] if cached else None
    _CACHE['points'] = (time.time(), points)
    return points


HISTORY_SQL = """
    SELECT h.race_id, res.finish_position, p.notes
    FROM horses h
    JOIN races r ON r.id = h.race_id
    JOIN results res ON res.horse_id = h.id
    JOIN predictions p ON p.horse_id = h.id
    WHERE res.finish_position > 0
      AND h.is_scratched = FALSE
      AND r.results_incomplete IS NOT TRUE
      AND p.notes IS NOT NULL
    ORDER BY h.race_id, h.id
"""


def update(engine):
    """Learn the points from every settled race and save them. Returns the fit."""
    import multiprocessing
    from datetime import datetime
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = conn.execute(text(HISTORY_SQL)).fetchall()
    notes = [row[2] for row in rows]
    with multiprocessing.get_context('spawn').Pool(min(8, multiprocessing.cpu_count())) as pool:
        found = pool.map(components, notes, chunksize=200)
    races = {}
    for row, names in zip(rows, found):
        runners, winners = races.setdefault(row[0], ([], []))
        if row[1] == 1:
            winners.append(len(runners))
        runners.append(names)
    fit = fit_points((runners, winners[0]) for runners, winners in races.values() if len(winners) == 1)
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS analyzer_points_runs (
                created_at TIMESTAMP PRIMARY KEY, races INTEGER NOT NULL,
                points TEXT NOT NULL, runners TEXT NOT NULL)
        """))
        conn.execute(text('INSERT INTO analyzer_points_runs (created_at, races, points, runners) '
                          'VALUES (:at, :races, :points, :runners)'),
                     {'at': datetime.utcnow(), 'races': fit['races'], 'points': json.dumps(fit['points']),
                      'runners': json.dumps(fit['runners'])})
    log.info('ANALYZER_POINTS saved: %s components from %s races', len(fit['points']), fit['races'])
    return fit


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
    from bsp_import import get_engine
    update(get_engine())
