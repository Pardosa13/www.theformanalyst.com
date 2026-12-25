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

Not used by the live site yet.
"""
import math

import numpy as np

from notes_parsing import is_scoring_component, parse_notes_components

POINTS_PER_STEP = 15.0
MIN_RUNNERS = 150
PULL_TO_ZERO = 300.0     # the test on real races picked 100 to 1000, month by month
MIN_RACES = 2000
AVERAGE_SCORE = 50.0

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
