"""Learned analyzer points (analyzer_points.py) and the analyzer.js bug fixes."""
import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

import analyzer_points as ap

ROOT = Path(__file__).resolve().parent.parent


def _races(n=3000, seed=1):
    """GOOD really helps (+0.8), COPY always comes with it, NOISE does nothing."""
    rng = np.random.default_rng(seed)
    races = []
    for _ in range(n):
        good, noise = rng.random(8) < 0.3, rng.random(8) < 0.3
        winner = int(np.argmax(0.8 * good + rng.gumbel(size=8)))
        races.append(([{x for x, on in (('GOOD', g), ('COPY', g), ('NOISE', z)) if on}
                       for g, z in zip(good, noise)], winner))
    races[0][0][races[0][1]].add('LUCKY')      # one runner, one win
    return races


def test_points_find_what_wins_and_overlaps_share_credit():
    fit = ap.fit_points(_races())
    p = fit['points']
    assert p['GOOD'] + p['COPY'] == pytest.approx(0.8 * ap.POINTS_PER_STEP, abs=1.5)
    assert p['GOOD'] == pytest.approx(p['COPY'], abs=0.1)
    assert abs(p['NOISE']) < 1.5
    assert 'LUCKY' not in p


def test_one_more_day_barely_moves_the_points():
    races = _races(3100)
    before, after = ap.fit_points(races[:3080])['points'], ap.fit_points(races)['points']
    assert all(abs(before[k] - after[k]) < 0.3 for k in before)


def test_too_few_races_is_refused():
    with pytest.raises(ValueError):
        ap.fit_points(_races(50))


def test_scores_average_50_and_agree_with_the_sites_pricing():
    from scoring_integrity import ANALYZER_STEEPNESS_K
    out = ap.score_race([{'A'}, {'A', 'B'}, set(), {'UNKNOWN'}], {'A': 6.0, 'B': -3.0})
    assert np.mean([r['score'] for r in out]) == pytest.approx(50)
    assert sum(r['win_chance'] for r in out) == pytest.approx(1)
    w = np.exp(np.array([r['score'] for r in out]) / ANALYZER_STEEPNESS_K)
    np.testing.assert_allclose(w / w.sum(), [r['win_chance'] for r in out])
    assert out[1]['why'] == [('A', 6.0), ('B', -3.0)]
    assert ap.score_race([], {}) == []


def test_pfai_never_counts():
    notes = '+20.0 : Jockey hot form — 26.0% L100 SR (100 rides)\nPFAI Score: 95.0 (75% weight)\n** SIGNALS AGREE'
    found = ap.components(notes)
    assert found and not any('PFAI' in c or 'Signal' in c for c in found)


# ── analyzer.js ──────────────────────────────────────────────────────────────

def _analyze(rows, **extra):
    fields = sorted({k for r in rows for k in r})
    text = '\n'.join([','.join(fields)] + [','.join(str(r.get(f, '')) for f in fields) for r in rows])
    return subprocess.run(['node', str(ROOT / 'analyzer.js')], capture_output=True, text=True, timeout=30,
                          input=json.dumps({'csv_data': text, 'track_condition': 'good', **extra}))


def _run(day, position=5, margin=4.0, sectional='00.00sec 0m', name='Alpha', **extra):
    return {'race number': 1, 'horse name': name, 'distance': 1400, 'horse weight': 57, 'horse last10': '555',
            'meeting date': '20/12/2026', 'form meeting date': day, 'form position': position, 'form margin': margin,
            'form distance': 1400, 'form weight': 57, 'form class': 'Benchmark 64', 'sectional': sectional, **extra}


def test_past_sectionals_are_put_in_date_order():
    rows = [_run('29/11/26', sectional='33.00sec 600m'), _run('05/11/26', sectional='35.00sec 600m'),
            _run('12/10/26', sectional='37.00sec 600m')]
    for order in ([0, 1, 2], [2, 1, 0], [1, 2, 0]):
        notes = json.loads(_analyze([rows[i] for i in order]).stdout)[0]['notes']
        assert 'HISTORY_RAW: [37.00, 35.00, 33.00]' in notes


def test_a_run_with_no_result_is_not_a_competitive_effort():
    assert 'Competitive effort' not in json.loads(_analyze([_run('29/11/26', position=99, margin='0.0')]).stdout)[0]['notes']
    assert 'Competitive effort' in json.loads(_analyze([_run('29/11/26', position=5, margin=2)]).stdout)[0]['notes']


def test_a_scoring_error_is_reported_not_returned_as_no_horses():
    bad = _analyze([_run('29/11/26', **{'horse last10': '1' * 100})])
    assert bad.returncode != 0 and bad.stdout == ''
