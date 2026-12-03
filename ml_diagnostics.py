"""Two read-only questions about the ML (Dec 2026). Diagnostic only.

It never saves a model, never writes a score and never touches promotion.
It prints lines that start with `DIAG|` to the log.

1. Which inputs mislead the Market Offset model?
   The Market Offset model starts each runner at the market's price and
   learns only corrections. On 3 Dec 2026 it was still worse than the market
   in all 5 walk-forward windows. So something it learns from older races
   points the wrong way in newer ones. This trains it on the same folds with
   one input group removed at a time, and with one group alone. A group whose
   removal makes it better, or that makes it worse on its own, is the culprit.

2. Does the model beat the price you can actually bet?
   Training compares models with the starting price, the sharpest price there
   is. Bets are struck earlier, at the Ladbrokes price on the day. For races
   with saved Ladbrokes prices (from 31 Aug 2026), each fold's model is
   compared with the early price: the opening price, the price an hour out and
   the price 10 minutes out. The Market Offset model is given the early price
   as its starting point, the way live scoring gives it the live price. Bets
   on runners the model rates above the early price are settled at that price.

Run on the training service for one day only: set ML_DIAGNOSTICS_ON to
today's UTC date (YYYY-MM-DD) and start the job. backtest.main() then runs
this instead of training. A forgotten variable does nothing the next day.
Run anywhere with DATABASE_URL:  python ml_diagnostics.py
"""
import json
import logging
import os
import time
from datetime import datetime

import numpy as np
import pandas as pd

log = logging.getLogger('ml_diagnostics')

PRICE_POINTS = ('opening', 't60', 't10')
EDGE_RATIOS = (1.0, 1.1, 1.2, 1.3, 1.5)
BLEND_ALPHAS = (0.05, 0.1, 0.2, 0.3, 0.5)


def requested_today(today=None):
    """True when ML_DIAGNOSTICS_ON names today's UTC date."""
    value = (os.environ.get('ML_DIAGNOSTICS_ON') or '').strip()
    today = today or datetime.utcnow().date().isoformat()
    return bool(value) and value == today


def emit(block, payload):
    log.info("DIAG|%s|%s", block, json.dumps(payload, default=str))


def _offset_model(seed=42):
    from model_classes import MarketOffsetClassifier, RaceConditionalLogit
    return RaceConditionalLogit(MarketOffsetClassifier(random_state=seed))


def _form_model():
    from lightgbm import LGBMClassifier
    from model_classes import RaceConditionalLogit
    return RaceConditionalLogit(LGBMClassifier(
        n_estimators=180, max_depth=5, learning_rate=0.06, num_leaves=31,
        subsample=0.9, subsample_freq=1, colsample_bytree=0.9,
        random_state=42, n_jobs=-1, verbosity=-1,
    ))


def _ordered(X, y_won, sp_values, race_ids, horse_ids, meeting_dates):
    dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    keep = np.where(~dates.isna().values)[0]
    order = keep[np.argsort(dates.iloc[keep].values, kind='stable')]
    return (X.iloc[order].reset_index(drop=True),
            pd.Series(y_won).iloc[order].reset_index(drop=True),
            [sp_values[i] for i in order], [race_ids[i] for i in order],
            [horse_ids[i] for i in order], dates.iloc[order].reset_index(drop=True))


def _summary(walk_forward):
    gaps = [f['race_log_loss_vs_market'] for f in walk_forward.get('folds', [])
            if f.get('bets') and f.get('race_log_loss_vs_market') is not None]
    rois = [f['roi'] for f in walk_forward.get('folds', []) if f.get('bets')]
    return {
        'mean_gap': round(float(np.mean(gaps)), 5) if gaps else None,
        'fold_gaps': [round(g, 4) for g in gaps],
        'mean_top_pick_roi_sp': round(float(np.mean(rois)), 1) if rois else None,
    }


# ── 1. Market Offset ablation ───────────────────────────────────────────────
def offset_ablation(X_mkt, y, sp, rids):
    from backtest import _walk_forward_metrics_for_model
    from feature_ablation import FEATURE_GROUPS, RACE_RELATIVE_EXTRA_SUFFIXES
    from model_classes import MARKET_OFFSET_COL

    features = [c for c in X_mkt.columns if c != MARKET_OFFSET_COL]
    groups = {g: [c for c in cols if c in set(features)] for g, cols in FEATURE_GROUPS.items()}
    groups['race_relative_extras'] = [c for c in features if c.endswith(RACE_RELATIVE_EXTRA_SUFFIXES)]
    grouped = {c for cols in groups.values() for c in cols}
    groups['core_form'] = [c for c in features if c not in grouped]
    groups = {g: cols for g, cols in groups.items() if cols}
    coverage = {g: round(100.0 * float(X_mkt[cols].notna().any(axis=1).mean()), 1) for g, cols in groups.items()}
    emit('ablation_groups', {g: {'columns': len(cols), 'coverage_pct': coverage[g]} for g, cols in groups.items()})

    # A constant input gives the trees nothing to split on: the market alone,
    # passed through the same race-level calibration.
    X_const = pd.DataFrame({'const': np.zeros(len(X_mkt)), MARKET_OFFSET_COL: X_mkt[MARKET_OFFSET_COL]})
    variants = [('market_only', X_const, 42), ('all', X_mkt, 42), ('all seed2', X_mkt, 7)]
    for g, cols in groups.items():
        variants.append((f'all-{g}', X_mkt.drop(columns=cols), 42))
        variants.append((f'only-{g}', X_mkt[cols + [MARKET_OFFSET_COL]], 42))

    results = {}
    for name, Xv, seed in variants:
        started = time.time()
        try:
            wf = _walk_forward_metrics_for_model(_offset_model(seed), Xv, y, sp, rids)
            results[name] = _summary(wf)
        except Exception as exc:
            results[name] = {'error': str(exc)}
        results[name]['n_inputs'] = Xv.shape[1] - 1
        results[name]['seconds'] = round(time.time() - started)
        emit('ablation', {'variant': name, **results[name]})

    def gap(name):
        return (results.get(name) or {}).get('mean_gap')

    noise = abs(gap('all') - gap('all seed2')) if gap('all') is not None and gap('all seed2') is not None else None
    verdicts = {}
    for g in groups:
        removing = (gap('all') - gap(f'all-{g}')) if gap(f'all-{g}') is not None and gap('all') is not None else None
        alone = (gap(f'only-{g}') - gap('market_only')) if gap(f'only-{g}') is not None and gap('market_only') is not None else None
        verdicts[g] = {
            'coverage_pct': coverage[g],
            # Positive: the full model is worse WITH this group than without it.
            'harm_when_included': None if removing is None else round(removing, 5),
            # Positive: this group alone makes the market worse.
            'harm_on_its_own': None if alone is None else round(alone, 5),
        }
    emit('ablation_verdicts', {'noise_floor': noise, 'market_only_gap': gap('market_only'),
                               'all_gap': gap('all'), 'groups': verdicts})
    return results


# ── 2. Early-price test ─────────────────────────────────────────────────────
def load_early_prices(engine, horse_ids):
    """{horse_id: {'opening': odds, 't60': odds, 't10': odds}} from saved Ladbrokes snapshots."""
    from sqlalchemy import text
    ids = sorted({int(h) for h in horse_ids if h is not None})
    if not ids:
        return {}
    sql = text("""
        WITH s AS (
            SELECT o.horse_id, o.odds, o.captured_at, rc.start_time_utc AS st
            FROM live_odds_snapshots o
            JOIN races rc ON rc.id = o.race_id
            WHERE o.horse_id = ANY(:ids) AND o.odds > 1 AND COALESCE(o.is_scratched, FALSE) = FALSE
              AND rc.start_time_utc IS NOT NULL AND o.captured_at < rc.start_time_utc
        )
        SELECT horse_id,
          (ARRAY_AGG(odds ORDER BY captured_at ASC))[1] AS opening,
          (ARRAY_AGG(odds ORDER BY captured_at DESC) FILTER (WHERE captured_at <= st - INTERVAL '60 minutes'))[1] AS t60,
          (ARRAY_AGG(odds ORDER BY captured_at DESC) FILTER (WHERE captured_at <= st - INTERVAL '10 minutes'))[1] AS t10
        FROM s GROUP BY horse_id
    """)
    out = {}
    with engine.connect() as conn:
        for i in range(0, len(ids), 20000):
            for row in conn.execute(sql, {'ids': ids[i:i + 20000]}):
                out[int(row.horse_id)] = {'opening': row.opening, 't60': row.t60, 't10': row.t10}
    return out


def _race_ll(pred, won, rids):
    from model_classes import race_winner_log_loss
    value, races = race_winner_log_loss(np.asarray(pred, dtype=float), np.asarray(won, dtype=int), list(rids))
    return value, races


def early_price_test(X, X_mkt, y, sp, rids, hids, prices):
    from backtest import WALK_FORWARD_EMBARGO_ROWS, WALK_FORWARD_N_SPLITS, _safe_time_series_splits, _fit_candidate, \
        _predict_win_scores
    from market_probability import blend_probabilities_by_race, fair_probabilities_by_race
    from model_classes import MARKET_OFFSET_COL

    n = len(X)
    splits = _safe_time_series_splits(n, WALK_FORWARD_N_SPLITS, WALK_FORWARD_EMBARGO_ROWS)
    totals = {p: {'races': 0, 'll_price': 0.0, 'll_sp': 0.0, 'll_offset': 0.0,
                  **{f'll_blend_{a}': 0.0 for a in BLEND_ALPHAS},
                  'bets': {r: [0, 0, 0.0] for r in EDGE_RATIOS}} for p in PRICE_POINTS}
    for fold_idx, (train_idx, test_idx) in enumerate(splits):
        test = pd.DataFrame({'rid': [rids[i] for i in test_idx], 'hid': [hids[i] for i in test_idx],
                             'won': y.iloc[test_idx].to_numpy(dtype=int), 'sp': [sp[i] for i in test_idx]},
                            index=test_idx)
        for p in PRICE_POINTS:
            test[p] = [(prices.get(int(h)) or {}).get(p) if h is not None else None for h in test['hid']]
        # Only races where every runner has the early price at every point.
        complete = test.groupby('rid')[list(PRICE_POINTS)].apply(lambda g: bool(g.notna().all().all()))
        keep_races = set(complete[complete].index)
        sub = test[test['rid'].isin(keep_races)]
        if sub['rid'].nunique() < 30:
            emit('early_fold', {'fold': fold_idx, 'races_with_early_prices': int(sub['rid'].nunique()),
                                'skipped': 'fewer than 30 races'})
            continue
        y_train = y.iloc[train_idx]
        r_train = [rids[i] for i in train_idx]
        offset = _offset_model()
        _fit_candidate(offset, X_mkt.iloc[train_idx], y_train, race_ids=r_train)
        form = _form_model()
        _fit_candidate(form, X.iloc[train_idx], y_train, race_ids=r_train)

        idx = sub.index.to_numpy()
        srids = sub['rid'].tolist()
        won = sub['won'].to_numpy()
        sp_mkt, _ = fair_probabilities_by_race(sub['sp'].tolist(), srids)
        form_pred = _predict_win_scores(form, X.iloc[idx], race_ids=srids)
        fold_out = {'fold': fold_idx, 'races': int(sub['rid'].nunique()), 'runners': int(len(sub))}
        for p in PRICE_POINTS:
            mkt, _ = fair_probabilities_by_race(sub[p].tolist(), srids)
            mkt = np.array([np.nan if m is None else m for m in mkt], dtype=float)
            ok = np.isfinite(mkt)
            if not ok.all():
                # A race the Shin solve could not price: drop it from this point.
                bad = set(sub.loc[~ok, 'rid'])
                mask = ~sub['rid'].isin(bad).to_numpy()
            else:
                mask = np.ones(len(sub), dtype=bool)
            r = [x for x, k in zip(srids, mask) if k]
            X_at_p = X_mkt.iloc[idx[mask]].copy()
            X_at_p[MARKET_OFFSET_COL] = mkt[mask]
            off_pred = _predict_win_scores(offset, X_at_p, race_ids=r)
            ll_price, races = _race_ll(mkt[mask], won[mask], r)
            ll_sp, _ = _race_ll(np.array([0.0 if v is None else v for v in sp_mkt])[mask], won[mask], r)
            ll_off, _ = _race_ll(off_pred, won[mask], r)
            row = {'races': races, 'gap_sp_vs_price': round(ll_sp - ll_price, 5),
                   'gap_offset_vs_price': round(ll_off - ll_price, 5)}
            t = totals[p]
            t['races'] += races
            t['ll_price'] += ll_price * races
            t['ll_sp'] += ll_sp * races
            t['ll_offset'] += ll_off * races
            for a in BLEND_ALPHAS:
                blended = blend_probabilities_by_race(form_pred[mask], list(mkt[mask]), r, a)
                ll_b, _ = _race_ll(blended, won[mask], r)
                t[f'll_blend_{a}'] += ll_b * races
                row[f'gap_blend_{a}_vs_price'] = round(ll_b - ll_price, 5)
            # Money: back runners the offset model rates above the early price,
            # settled at that early price (fixed odds, no commission).
            odds = sub[p].to_numpy(dtype=float)[mask]
            ratio = off_pred / np.clip(mkt[mask], 1e-9, None)
            for edge in EDGE_RATIOS:
                pick = ratio >= edge
                pnl = np.where(won[mask][pick] == 1, odds[pick] - 1.0, -1.0)
                b = t['bets'][edge]
                b[0] += int(pick.sum()); b[1] += int(won[mask][pick].sum()); b[2] += float(pnl.sum())
            fold_out[p] = row
        emit('early_fold', fold_out)

    summary = {}
    for p, t in totals.items():
        if not t['races']:
            summary[p] = None
            continue
        races = t['races']
        summary[p] = {
            'races': races,
            'sp_vs_price': round((t['ll_sp'] - t['ll_price']) / races, 5),
            'offset_vs_price': round((t['ll_offset'] - t['ll_price']) / races, 5),
            **{f'blend_{a}_vs_price': round((t[f'll_blend_{a}'] - t['ll_price']) / races, 5) for a in BLEND_ALPHAS},
            'value_bets_at_this_price': {
                f'model/price>={e}': {'bets': b[0], 'won': b[1],
                                      'roi_pct': round(100.0 * b[2] / b[0], 1) if b[0] else None}
                for e, b in t['bets'].items()
            },
        }
    emit('early_summary', summary)
    return summary


def main():
    from backtest import _with_market_column, build_training_set, engine, load_historical_data
    started = time.time()
    emit('start', {'at': datetime.utcnow().isoformat()})
    df, strike_rate_data = load_historical_data()
    X, _y_roi, y_won, sp_values, race_ids, horse_ids, meeting_dates = build_training_set(df, strike_rate_data)
    X, y, sp, rids, hids, _dates = _ordered(X, y_won, sp_values, race_ids, horse_ids, meeting_dates)
    X_mkt = _with_market_column(X, sp, rids)
    emit('data', {'rows': len(X), 'races': len(set(rids)), 'inputs': X.shape[1]})

    try:
        offset_ablation(X_mkt, y, sp, rids)
    except Exception as exc:
        log.exception("DIAG offset ablation failed")
        emit('ablation_failed', {'error': str(exc)})
    try:
        prices = load_early_prices(engine, hids)
        emit('early_prices', {'runners_with_prices': len(prices)})
        early_price_test(X, X_mkt, y, sp, rids, hids, prices)
    except Exception as exc:
        log.exception("DIAG early-price test failed")
        emit('early_failed', {'error': str(exc)})
    emit('done', {'seconds': round(time.time() - started)})


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
    main()
