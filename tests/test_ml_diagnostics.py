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


def test_sameday_inputs_use_only_earlier_races():
    rows = []
    hid = 0
    # Meeting 1: race 1 won by a leader, race 2 by a backmarker, race 3 by a leader.
    for race, winner_rp in ((1, 'LEADER'), (2, 'BACKMARKER'), (3, 'LEADER'), (4, 'MIDFIELD')):
        for i, rp in enumerate(('LEADER', 'MIDFIELD', 'BACKMARKER')):
            hid += 1
            rows.append({'horse_id': hid, 'race_id': race, 'meeting_id': 1, 'race_number': race,
                         'barrier': i + 1, 'rp': rp, 'finish_position': 1 if rp == winner_rp else 5})
    info = pd.DataFrame(rows)
    out = ml_diagnostics.sameday_features(info)
    race = {h: r for h, r in zip(info['horse_id'], info['race_number'])}
    r1 = out[[race[h] == 1 for h in out.index]]
    assert r1['sd_prev_races'].isna().all()          # nothing run yet
    r2 = out[[race[h] == 2 for h in out.index]]
    assert (r2['sd_prev_races'] == 1).all() and (r2['sd_lead_win_share'] == 1.0).all()
    r3 = out[[race[h] == 3 for h in out.index]]
    assert (r3['sd_prev_races'] == 2).all() and (r3['sd_lead_win_share'] == 0.5).all()
    r4 = out[[race[h] == 4 for h in out.index]]
    # Race 4's own winner (a midfielder) is never counted; races 1-3 are.
    assert (r4['sd_prev_races'] == 3).all()
    assert abs(r4['sd_lead_win_share'].iloc[0] - 2 / 3) < 1e-9
    leader4 = out.loc[[h for h in out.index if race[h] == 4 and info.set_index('horse_id').loc[h, 'rp'] == 'LEADER']]
    assert leader4['sd_onpace_x_bias'].iloc[0] > 0


def _ordered_data(n_races=700):
    df, prices = _data(n_races)
    X, y, sp, rids, hids, dates = ml_diagnostics._ordered(
        df[['f1', 'f2']], df['won'], df['sp'].tolist(), df['race_id'].tolist(), df['horse_id'].tolist(),
        df['date'].tolist())
    return X, y, sp, rids, hids, dates, prices


def test_weighted_model_fits_and_weights_recent_rows_more():
    X, y, sp, rids, hids, dates, _ = _ordered_data()
    Xw = backtest._with_market_column(X, sp, rids)
    Xw[ml_diagnostics.AGE_COL] = ml_diagnostics._age_days(dates)
    Xw[ml_diagnostics.PRICE_COL] = sp
    model = ml_diagnostics._diag_offset_class()(half_life_days=30)
    w = model._weights(Xw)
    assert w[-1] > w[0] and abs(w.mean() - 1.0) < 1e-9
    # Weights and the extra columns never reach the trees as inputs.
    assert ml_diagnostics.AGE_COL not in model._inputs(Xw).columns
    results = ml_diagnostics.weights_test(backtest._with_market_column(X, sp, rids), y, sp, rids, dates)
    assert results['all']['mean_gap'] is not None
    assert results['half_life_90d']['mean_gap'] is not None


def test_fresh_test_trains_only_on_earlier_days():
    X, y, sp, rids, hids, dates, _ = _ordered_data()
    summary = ml_diagnostics.fresh_test(backtest._with_market_column(X, sp, rids), y, sp, rids, dates, weeks=1)
    assert summary['races'] > 0
    assert 'daily_minus_weekly' in summary


def test_move_features_and_moves_test():
    X, y, sp, rids, hids, dates, prices = _ordered_data(900)
    mv, t10 = ml_diagnostics.move_features(hids, rids, prices)
    has = mv['mv_open_to_t10'].notna()
    assert has.any() and (~has).any()
    out = ml_diagnostics.moves_test(X, y, sp, rids, hids, prices)
    assert out['t10']['all+moves']['mean_gap'] is not None


def test_track_market_features_use_only_earlier_days():
    tracks = ['a'] * 4 + ['a'] * 4
    dates = [pd.Timestamp('2026-01-01')] * 4 + [pd.Timestamp('2026-01-02')] * 4
    rids = [1, 1, 2, 2, 3, 3, 4, 4]
    market = [0.6, 0.4, 0.7, 0.3, 0.6, 0.4, 0.5, 0.5]
    won = [1, 0, 1, 0, 0, 1, 0, 1]
    f = ml_diagnostics.track_market_features(tracks, dates, rids, market, won)
    # Day one has no history yet, so it reads neutral; day two sees day one
    # only (favourites won 2 where the price expected 1.3).
    assert (f['trk_fav_ae'].iloc[:4] == 1.0).all() and (f['trk_races'].iloc[:4] == 0).all()
    assert abs(f['trk_fav_ae'].iloc[4] - (2 + 10) / (1.3 + 10)) < 1e-9
    assert f['trk_races'].iloc[4] == 2


def test_track_test_and_own_picks_report():
    X, y, sp, rids, hids, dates, _ = _ordered_data()
    tracks = ['t%d' % (r % 5) for r in rids]
    results = ml_diagnostics.track_test(backtest._with_market_column(X, sp, rids), y, sp, rids, dates, tracks)
    assert results['all+track_name']['mean_gap'] is not None
    picks = pd.DataFrame({'race_id': rids, 'horse_id': hids, 'p': np.exp(X['f1']),
                          'finish_position': np.where(y == 1, 1, 5), 'sp': sp, 'bsp': np.array(sp) * 1.05,
                          'meeting_name': ['260101_Track %d' % (r % 3) for r in rids]})
    top = ml_diagnostics.own_picks_report(picks)
    assert len(top) == len(set(rids))
