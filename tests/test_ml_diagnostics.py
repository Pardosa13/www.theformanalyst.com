"""ml_diagnostics: runs only on the day it is asked for, and both tests run end to end."""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import numpy as np
import pandas as pd

import backtest
import ml_diagnostics


def test_runs_only_on_the_named_day(monkeypatch):
    monkeypatch.setenv('ML_DIAGNOSTICS_ON', '2026-12-03')
    assert ml_diagnostics.requested_today('2026-12-03')
    assert not ml_diagnostics.requested_today('2026-12-04')
    monkeypatch.delenv('ML_DIAGNOSTICS_ON')
    assert not ml_diagnostics.requested_today('2026-12-03')


def _data(n_races=700, seed=0):
    rng = np.random.default_rng(seed)
    rows, prices = [], {}
    hid = 0
    for r in range(n_races):
        k = int(rng.integers(6, 11))
        true = rng.dirichlet(np.ones(k) * 2)
        winner = rng.choice(k, p=true)
        for i in range(k):
            hid += 1
            rows.append({'race_id': r, 'horse_id': hid, 'won': int(i == winner),
                         'sp': 1 / (true[i] * 1.15), 'f1': np.log(true[i]) + rng.normal(0, 1),
                         'f2': rng.normal() if rng.random() > 0.3 else np.nan,
                         'date': pd.Timestamp('2025-01-01') + pd.Timedelta(days=r // 8)})
            if r > n_races // 2:
                noisy = true[i] * np.exp(rng.normal(0, 0.3))
                prices[hid] = {'opening': 1 / (noisy * 1.2), 't60': 1 / (noisy * 1.18), 't10': 1 / (true[i] * 1.16)}
    return pd.DataFrame(rows), prices


def test_both_diagnostics_run(caplog):
    df, prices = _data()
    X = df[['f1', 'f2']]
    X, y, sp, rids, hids, _ = ml_diagnostics._ordered(
        X, df['won'], df['sp'].tolist(), df['race_id'].tolist(), df['horse_id'].tolist(), df['date'].tolist())
    X_mkt = backtest._with_market_column(X, sp, rids)
    results = ml_diagnostics.offset_ablation(X_mkt, y, sp, rids)
    assert results['market_only']['mean_gap'] is not None
    assert results['all']['mean_gap'] is not None
    summary = ml_diagnostics.early_price_test(X, X_mkt, y, sp, rids, hids, prices)
    assert summary['t10'] is not None and summary['t10']['races'] > 0
    # The opening price here is noisier than the starting price.
    assert summary['opening']['sp_vs_price'] < 0
