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


# ── In the site ──────────────────────────────────────────────────────────────

NOTES = ('+20.0 : Jockey hot form — 26.0% L100 SR (100 rides)\nDays since: 20\n=== PFAI BLEND ===\n'
         'Analyzer Score (normalized): 60.0 (25% weight)\nPFAI Score: 95.0 (75% weight)\n')


def test_apply_scores_each_race_and_drops_pfai():
    rows = [{'horse': {'race number': r}, 'score': 90, 'notes': n}
            for r, n in (('1', NOTES), ('1', ''), ('2', ''))]
    ap.apply(rows, {'Jockey - Hot Form (L100 25%+ SR)': 30.0})
    assert [r['score'] for r in rows] == [65.0, 35.0, 50.0]
    assert 'PFAI' not in rows[0]['notes'] and 'Jockey hot form' in rows[0]['notes']
    assert json.loads(rows[0]['breakdown']) == [['Jockey - Hot Form (L100 25%+ SR)', 30.0]]
    shown = ap.shown_notes(rows[0]['notes'], rows[0]['breakdown'])
    assert '+30.0  Jockey - Hot Form' in shown and '20.0' not in shown and 'Jockey hot form' in shown


def test_without_points_the_old_score_stands():
    rows = [{'horse': {'race number': '1'}, 'score': 90, 'notes': NOTES}]
    assert ap.apply(rows, None)[0]['score'] == 90 and 'breakdown' not in rows[0]
    assert ap.shown_notes(NOTES, None) == NOTES


def test_the_ml_reads_the_new_numbers():
    from analyzer_inputs import runner_features
    f = runner_features(65.0, NOTES, '[["A", 30.0], ["B", -4.0], ["C", 1.0]]')
    assert (f['an_score'], f['an_raw_score'], f['an_points_pos'], f['an_points_neg']) == (65, 65, 31, 4)
    old = runner_features(65.0, NOTES)
    assert (old['an_raw_score'], old['an_points_pos']) == (60, 20)


def test_learned_scores_are_priced_without_the_old_correction(monkeypatch):
    import scoring_integrity
    from types import SimpleNamespace as P
    monkeypatch.setattr(scoring_integrity, 'latest_calibration', lambda *a: ('power', {'b': 0.1}))
    preds = [P(score=s, points_breakdown='[]', calibrated_win_prob=None, calibrated_price=None) for s in (65.0, 50.0)]
    scoring_integrity.reprice_race(preds)
    assert preds[0].calibrated_win_prob == pytest.approx(np.e / (1 + np.e), abs=1e-5)


def test_points_are_learned_saved_and_read_back(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    engine = create_engine(f'sqlite:///{tmp_path}/t.db')
    monkeypatch.setattr(ap, 'MIN_RACES', 200)
    monkeypatch.setattr(ap, '_CACHE', {})
    assert ap.latest(engine) is None
    monkeypatch.setattr(ap, '_CACHE', {})
    rng = np.random.default_rng(3)
    with engine.begin() as conn:
        for sql in ('CREATE TABLE races (id INTEGER, results_incomplete BOOLEAN)',
                    'CREATE TABLE horses (id INTEGER, race_id INTEGER, is_scratched BOOLEAN)',
                    'CREATE TABLE results (horse_id INTEGER, finish_position INTEGER)',
                    'CREATE TABLE predictions (horse_id INTEGER, notes TEXT)'):
            conn.execute(text(sql))
        hid = 0
        for race in range(400):
            conn.execute(text('INSERT INTO races VALUES (:r, FALSE)'), {'r': race})
            hot = rng.random(5) < 0.4
            order = np.argsort(-(1.5 * hot + rng.gumbel(size=5)))
            for k in range(5):
                hid += 1
                conn.execute(text('INSERT INTO horses VALUES (:h, :r, FALSE)'), {'h': hid, 'r': race})
                conn.execute(text('INSERT INTO results VALUES (:h, :p)'), {'h': hid, 'p': int(np.where(order == k)[0][0]) + 1})
                conn.execute(text('INSERT INTO predictions VALUES (:h, :n)'), {'h': hid, 'n': NOTES if hot[k] else 'none'})
    fit = ap.update(engine)
    assert fit['races'] == 400 and fit['points']['Jockey - Hot Form (L100 25%+ SR)'] > 5
    assert ap.latest(engine) == fit['points']
