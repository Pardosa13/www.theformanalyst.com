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

3. Does the model learn today's track pattern? (Dec 2026)
   Adds "today so far" inputs, built only from earlier races at the same
   meeting: how many have been run, the share won by leaders or on-pace
   runners, by backmarkers and by inside barriers, and how this runner fits
   that pattern. Then trains the Market Offset model with and without them on
   the same folds. Also scores the simple rule (back leaders and on-pace
   runners after leaders won 75%+ of 3+ earlier races) on the same races.

4-8. How the model learns (Dec 2026): see the "Learning tests" section.
   weights (recent races / big prices count more), fresh (retrain every race
   day vs once a week), moves (price moves as inputs), track (knowing the
   track), ownbets (where the live model's own top picks were overconfident).

ML_DIAGNOSTICS_TESTS picks which to run (comma list of ablation, early,
sameday, weights, fresh, moves, track, ownbets, wetday, formblend, history;
default all).
ML_DIAG_FRESH_WEEKS sets how many recent weeks the fresh test replays (4).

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


SAMEDAY_FEATURES = (
    'sd_prev_races', 'sd_lead_win_share', 'sd_back_win_share', 'sd_inside_win_share',
    'sd_runner_onpace', 'sd_runner_back', 'sd_runner_inside',
    'sd_onpace_x_bias', 'sd_back_x_bias', 'sd_inside_x_bias',
)
ONPACE = ('LEADER', 'ONPACE')
ALL_TESTS = ('ablation', 'early', 'sameday', 'weights', 'fresh', 'moves', 'track', 'ownbets', 'wetday',
             'formblend', 'history')
FORM_WEIGHTS = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.7, 1.0)


def tests_requested():
    value = (os.environ.get('ML_DIAGNOSTICS_TESTS') or ','.join(ALL_TESTS)).lower()
    return {t.strip() for t in value.split(',') if t.strip()}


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


# ── 3. Today's track pattern ────────────────────────────────────────────────
def load_runner_day_info(engine):
    """One row per runner: meeting, race order, speed-map position, barrier, finish."""
    from sqlalchemy import text
    sql = text("""
        SELECT h.id AS horse_id, rc.id AS race_id, rc.meeting_id, rc.race_number,
               h.barrier, UPPER(COALESCE(h.csv_data->>'runningPosition', '')) AS rp,
               r.finish_position
        FROM horses h
        JOIN races rc ON rc.id = h.race_id
        LEFT JOIN results r ON r.horse_id = h.id
        WHERE h.is_scratched = FALSE
    """)
    with engine.connect() as conn:
        return pd.DataFrame(conn.execute(sql).fetchall(),
                            columns=['horse_id', 'race_id', 'meeting_id', 'race_number', 'barrier', 'rp',
                                     'finish_position'])


def sameday_features(info):
    """{horse_id: {feature: value}} built only from EARLIER races at the same meeting.

    A race's own result and later races never feed it. An earlier race counts
    only when its winner is known and had a speed-map position.
    """
    info = info.copy()
    info['onpace'] = info['rp'].isin(ONPACE)
    info['back'] = info['rp'].eq('BACKMARKER')
    info['inside'] = info['barrier'].between(1, 4)
    winners = info[(info['finish_position'] == 1) & (info['rp'] != '')]
    per_race = (winners.groupby(['meeting_id', 'race_number'])
                .agg(lead_win=('onpace', 'max'), back_win=('back', 'max'), inside_win=('inside', 'max'))
                .reset_index().sort_values(['meeting_id', 'race_number']))
    g = per_race.groupby('meeting_id')
    per_race['prev'] = g.cumcount()
    for col in ('lead_win', 'back_win', 'inside_win'):
        per_race[f'prev_{col}'] = g[col].cumsum() - per_race[col].astype(int)
    races = info[['meeting_id', 'race_number']].drop_duplicates()
    # For every race, the last race with a known winner that ran BEFORE it.
    rows = []
    for meeting_id, grp in per_race.groupby('meeting_id'):
        nums = grp['race_number'].to_numpy()
        prev_counts = (grp['prev'] + 1).to_numpy()
        cum = {c: (grp[f'prev_{c}'] + grp[c].astype(int)).to_numpy() for c in ('lead_win', 'back_win', 'inside_win')}
        for rn in races.loc[races['meeting_id'] == meeting_id, 'race_number']:
            k = int(np.searchsorted(nums, rn, side='left')) - 1
            if k < 0:
                continue
            n = int(prev_counts[k])
            rows.append((meeting_id, rn, n, cum['lead_win'][k] / n, cum['back_win'][k] / n, cum['inside_win'][k] / n))
    day = pd.DataFrame(rows, columns=['meeting_id', 'race_number', 'n', 'day_lead', 'day_back', 'day_inside'])
    merged = info.merge(day, on=['meeting_id', 'race_number'], how='left')
    has_map = merged['rp'] != ''
    weight = (merged['n'].clip(upper=5) / 5.0)
    out = pd.DataFrame({
        'horse_id': merged['horse_id'],
        'sd_prev_races': merged['n'],
        'sd_lead_win_share': merged['day_lead'],
        'sd_back_win_share': merged['day_back'],
        'sd_inside_win_share': merged['day_inside'],
        'sd_runner_onpace': np.where(has_map, merged['onpace'].astype(float), np.nan),
        'sd_runner_back': np.where(has_map, merged['back'].astype(float), np.nan),
        'sd_runner_inside': np.where(merged['barrier'].fillna(0) > 0, merged['inside'].astype(float), np.nan),
    })
    # Centred on a normal day (about 40% of winners lead or sit handy, 15% come
    # from the back, 45% from inside barriers) and scaled by how many races
    # back the reading, so 1 race of evidence counts for less than 5.
    out['sd_onpace_x_bias'] = out['sd_runner_onpace'] * (out['sd_lead_win_share'] - 0.40) * weight
    out['sd_back_x_bias'] = out['sd_runner_back'] * (out['sd_back_win_share'] - 0.15) * weight
    out['sd_inside_x_bias'] = out['sd_runner_inside'] * (out['sd_inside_win_share'] - 0.45) * weight
    return out.set_index('horse_id')


def sameday_test(X_mkt, y, sp, rids, hids, feats):
    from backtest import WALK_FORWARD_EMBARGO_ROWS, WALK_FORWARD_N_SPLITS, _safe_time_series_splits, \
        _walk_forward_metrics_for_model
    from model_classes import MARKET_OFFSET_COL

    sd = feats.reindex([int(h) if h is not None else -1 for h in hids])[list(SAMEDAY_FEATURES)].reset_index(drop=True)
    coverage = {c: round(100.0 * float(sd[c].notna().mean()), 1) for c in SAMEDAY_FEATURES}
    emit('sameday_coverage', coverage)
    X_plus = pd.concat([X_mkt.reset_index(drop=True), sd], axis=1)
    X_only = pd.concat([sd, X_mkt[[MARKET_OFFSET_COL]].reset_index(drop=True)], axis=1)
    X_const = pd.DataFrame({'const': np.zeros(len(X_mkt)), MARKET_OFFSET_COL: X_mkt[MARKET_OFFSET_COL].to_numpy()})
    variants = [('market_only', X_const, 42), ('all', X_mkt, 42), ('all+sameday', X_plus, 42),
                ('all+sameday seed2', X_plus, 7), ('all seed2', X_mkt, 7), ('only-sameday', X_only, 42)]
    results = {}
    for name, Xv, seed in variants:
        try:
            wf = _walk_forward_metrics_for_model(_offset_model(seed), Xv, y, sp, rids)
            results[name] = _summary(wf)
        except Exception as exc:
            results[name] = {'error': str(exc)}
        emit('sameday', {'variant': name, **results[name]})

    # The simple rule on the same test windows, at the starting price.
    splits = _safe_time_series_splits(len(X_mkt), WALK_FORWARD_N_SPLITS, WALK_FORWARD_EMBARGO_ROWS)
    rule = []
    won = y.to_numpy(dtype=int)
    spa = np.asarray(sp, dtype=float)
    for fold_idx, (_tr, test_idx) in enumerate(splits):
        t = sd.iloc[test_idx]
        pick = ((t['sd_prev_races'] >= 3) & (t['sd_lead_win_share'] >= 0.75) & (t['sd_runner_onpace'] == 1)).to_numpy()
        idx = np.asarray(test_idx)[pick]
        pnl = np.where(won[idx] == 1, spa[idx] - 1.0, -1.0)
        rule.append({'fold': fold_idx, 'bets': int(len(idx)), 'won': int(won[idx].sum()),
                     'roi_sp_pct': round(100.0 * float(pnl.mean()), 1) if len(idx) else None})
    emit('sameday_rule', rule)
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


# ── 4-9. Learning tests (Dec 2026) ──────────────────────────────────────────
# Five questions about how the model learns, each answered the same honest
# way: train on older races, score on newer ones it never saw, and compare
# with the market on the same races (gap below zero = better than the market).
#   weights : should recent races count more? should big-price runners count more?
#   fresh   : does retraining every race day beat retraining once a week?
#   moves   : do price moves (opening -> 1 hour out -> 10 minutes out) help?
#   track   : does the model gain from knowing which track it is at?
#   ownbets : where was the live model overconfident in its own picks?
# (Letting the model drop inputs that do not help is the `ablation` test.)
AGE_COL = '__diag_age_days'
PRICE_COL = '__diag_sp'
DIAG_COLS = (AGE_COL, PRICE_COL)
HALF_LIVES = (45, 90, 180, 365)
PRICE_POWERS = (0.5, 1.0)
MOVE_FEATURES = ('mv_open_to_t10', 'mv_t60_to_t10', 'mv_open_to_t60', 'mv_rank_in_race', 'mv_snapshots')
TRACK_MARKET_FEATURES = ('trk_races', 'trk_fav_ae', 'trk_long_ae', 'trk_runner_ae')
TRACK_PRIOR_WINS = 10.0


def _diag_offset_class():
    """A Market Offset model that can weight its training rows. Diagnostic only,
    never saved, so it can live here rather than in model_classes."""
    from model_classes import MARKET_OFFSET_COL, MarketOffsetClassifier

    class DiagOffset(MarketOffsetClassifier):
        def __init__(self, half_life_days=None, price_power=0.0, cat_cols=(), n_estimators=300,
                     learning_rate=0.03, num_leaves=15, min_child_samples=200, subsample=0.8,
                     colsample_bytree=0.6, reg_lambda=10.0, random_state=42):
            super().__init__(n_estimators=n_estimators, learning_rate=learning_rate, num_leaves=num_leaves,
                             min_child_samples=min_child_samples, subsample=subsample,
                             colsample_bytree=colsample_bytree, reg_lambda=reg_lambda, random_state=random_state)
            self.half_life_days = half_life_days
            self.price_power = price_power
            self.cat_cols = cat_cols

        def _inputs(self, X):
            out = X.drop(columns=[c for c in (MARKET_OFFSET_COL,) + DIAG_COLS if c in X.columns])
            for c in self.cat_cols:
                if c in out.columns:
                    out[c] = out[c].astype('category')
            return out

        def _weights(self, X):
            w = np.ones(len(X))
            if self.half_life_days and AGE_COL in X.columns:
                age = np.asarray(X[AGE_COL], dtype=float)
                # Days before the newest training race, so each fold weighs
                # its own past, never the races it is tested on.
                w *= 0.5 ** ((np.nanmax(age) - age) / float(self.half_life_days))
            if self.price_power and PRICE_COL in X.columns:
                sp = np.asarray(X[PRICE_COL], dtype=float)
                sp = np.where(np.isfinite(sp) & (sp > 1), sp, np.nan)
                sp = np.where(np.isnan(sp), np.nanmedian(sp) if np.isfinite(sp).any() else 5.0, sp)
                w *= np.clip(sp, 1.01, 100.0) ** float(self.price_power)
            return w / w.mean()

        def fit(self, X, y):
            from lightgbm import LGBMClassifier
            self.feature_names_in_ = np.asarray(list(X.columns))
            self.model_ = LGBMClassifier(
                n_estimators=self.n_estimators, learning_rate=self.learning_rate,
                num_leaves=self.num_leaves, min_child_samples=self.min_child_samples,
                subsample=self.subsample, subsample_freq=1, colsample_bytree=self.colsample_bytree,
                reg_lambda=self.reg_lambda, random_state=self.random_state, n_jobs=-1, verbosity=-1,
            )
            self.model_.fit(self._inputs(X), np.asarray(y, dtype=int), init_score=self._offset(X),
                            sample_weight=self._weights(X))
            self.classes_ = np.array([0, 1])
            return self

    return DiagOffset


def _diag_model(seed=42, **kwargs):
    from model_classes import RaceConditionalLogit
    return RaceConditionalLogit(_diag_offset_class()(random_state=seed, **kwargs))


def _run_variants(block, variants, y, sp, rids):
    """variants: [(name, X, model)]. Emits and returns {name: summary}."""
    from backtest import _walk_forward_metrics_for_model
    results = {}
    for name, Xv, model in variants:
        started = time.time()
        try:
            results[name] = _summary(_walk_forward_metrics_for_model(model, Xv, y, sp, rids))
        except Exception as exc:
            log.exception("DIAG %s variant %s failed", block, name)
            results[name] = {'error': str(exc)}
        results[name]['seconds'] = round(time.time() - started)
        emit(block, {'variant': name, **results[name]})
    return results


def _verdict(block, results, base='all', noise_pair=('all', 'all seed2')):
    """Each variant's gap minus the base's. Negative = it helped. The two seeds
    of the same model show how much of a difference is just chance."""
    def gap(n):
        return (results.get(n) or {}).get('mean_gap')
    a, b = gap(noise_pair[0]), gap(noise_pair[1])
    noise = round(abs(a - b), 5) if a is not None and b is not None else None
    vs_base = {n: round(gap(n) - gap(base), 5) for n in results
               if n != base and gap(n) is not None and gap(base) is not None}
    emit(f'{block}_verdict', {'base_gap': gap(base), 'noise_floor': noise, 'change_vs_base': vs_base})


def _age_days(dates):
    d = pd.to_datetime(pd.Series(dates).reset_index(drop=True), errors='coerce')
    return ((d - d.min()).dt.days).astype(float).to_numpy()


# ── 4. Recent races and big prices ──────────────────────────────────────────
def weights_test(X_mkt, y, sp, rids, dates):
    Xw = X_mkt.reset_index(drop=True).copy()
    Xw[AGE_COL] = _age_days(dates)
    Xw[PRICE_COL] = np.asarray(sp, dtype=float)
    variants = [('all', Xw, _diag_model(42)), ('all seed2', Xw, _diag_model(7))]
    for hl in HALF_LIVES:
        variants.append((f'half_life_{hl}d', Xw, _diag_model(42, half_life_days=hl)))
    for pw in PRICE_POWERS:
        variants.append((f'price_power_{pw}', Xw, _diag_model(42, price_power=pw)))
    variants.append(('half_life_180d+price_0.5', Xw, _diag_model(42, half_life_days=180, price_power=0.5)))
    results = _run_variants('weights', variants, y, sp, rids)
    _verdict('weights', results)
    return results


# ── 5. Retrain every race day vs once a week ────────────────────────────────
def fresh_test(X_mkt, y, sp, rids, dates, weeks=None):
    from backtest import _fit_candidate, _predict_win_scores
    from market_probability import fair_probabilities_by_race
    weeks = int(weeks or os.environ.get('ML_DIAG_FRESH_WEEKS', '4'))
    d = pd.to_datetime(pd.Series(dates).reset_index(drop=True), errors='coerce').dt.normalize()
    X_mkt = X_mkt.reset_index(drop=True)
    y = pd.Series(y).reset_index(drop=True)
    spa = np.asarray(sp, dtype=float)
    last = d.max()
    test_days = sorted(pd.Timestamp(x) for x in d.dropna().unique() if x > last - pd.Timedelta(days=7 * weeks))
    totals = {'races': 0, 'll_market': 0.0, 'll_weekly': 0.0, 'll_daily': 0.0,
              'weekly_bets': [0, 0, 0.0], 'daily_bets': [0, 0, 0.0]}
    weekly_models = {}

    def fit_before(cutoff):
        tr = np.flatnonzero((d < cutoff).to_numpy())
        model = _diag_model(42)
        _fit_candidate(model, X_mkt.iloc[tr], y.iloc[tr], race_ids=[rids[i] for i in tr])
        return model

    for day in test_days:
        te = np.flatnonzero((d == day).to_numpy())
        r = [rids[i] for i in te]
        if len(set(r)) < 5:
            continue
        week_start = day - pd.Timedelta(days=int(pd.Timestamp(day).weekday()))
        if week_start not in weekly_models:
            weekly_models[week_start] = fit_before(week_start)
        daily = fit_before(day)
        won = y.iloc[te].to_numpy(dtype=int)
        mkt, _ = fair_probabilities_by_race(list(spa[te]), r)
        mkt = np.array([0.0 if m is None else m for m in mkt], dtype=float)
        ll_m, races = _race_ll(mkt, won, r)
        if not races:
            continue
        row = {'day': str(pd.Timestamp(day).date()), 'races': races,
               'days_since_weekly_fit': int((day - week_start).days)}
        for name, model in (('weekly', weekly_models[week_start]), ('daily', daily)):
            pred = _predict_win_scores(model, X_mkt.iloc[te], race_ids=r)
            ll, _ = _race_ll(pred, won, r)
            totals[f'll_{name}'] += ll * races
            row[f'gap_{name}'] = round(ll - ll_m, 5)
            # Top pick in each race when the model rates it above the price, at SP.
            frame = pd.DataFrame({'rid': r, 'p': pred, 'm': mkt, 'won': won, 'sp': spa[te]})
            top = frame.loc[frame.groupby('rid')['p'].idxmax()]
            top = top[(top['m'] > 0) & (top['p'] > top['m']) & np.isfinite(top['sp'])]
            b = totals[f'{name}_bets']
            b[0] += len(top); b[1] += int(top['won'].sum())
            b[2] += float(np.where(top['won'] == 1, top['sp'] - 1.0, -1.0).sum())
        totals['races'] += races
        totals['ll_market'] += ll_m * races
        emit('fresh_day', row)
    n = totals['races']
    summary = {'test_days': len(test_days), 'races': n}
    if n:
        for name in ('weekly', 'daily'):
            b = totals[f'{name}_bets']
            summary[name] = {'gap_vs_market': round((totals[f'll_{name}'] - totals['ll_market']) / n, 5),
                             'top_pick_beats_price': {'bets': b[0], 'won': b[1],
                                                      'roi_sp_pct': round(100.0 * b[2] / b[0], 1) if b[0] else None}}
        summary['daily_minus_weekly'] = round((totals['ll_daily'] - totals['ll_weekly']) / n, 5)
    emit('fresh_summary', summary)
    return summary


# ── 6. Price moves ──────────────────────────────────────────────────────────
def load_price_moves(engine, horse_ids):
    """early prices plus how many snapshots each runner has."""
    from sqlalchemy import text
    prices = load_early_prices(engine, horse_ids)
    ids = sorted(prices)
    if not ids:
        return prices
    sql = text("""
        SELECT o.horse_id, COUNT(*) AS n
        FROM live_odds_snapshots o JOIN races rc ON rc.id = o.race_id
        WHERE o.horse_id = ANY(:ids) AND o.odds > 1 AND rc.start_time_utc IS NOT NULL
          AND o.captured_at <= rc.start_time_utc - INTERVAL '10 minutes'
        GROUP BY o.horse_id
    """)
    with engine.connect() as conn:
        for i in range(0, len(ids), 20000):
            for row in conn.execute(sql, {'ids': ids[i:i + 20000]}):
                prices[int(row.horse_id)]['snapshots'] = int(row.n)
    return prices


def move_features(hids, rids, prices):
    """Price-move inputs, all from prices known 10 minutes before the jump.
    Positive = the price shortened (money came for it)."""
    p = pd.DataFrame([(prices.get(int(h)) or {}) if h is not None else {} for h in hids])
    for c in ('opening', 't60', 't10', 'snapshots'):
        if c not in p.columns:
            p[c] = np.nan
    o, h, t = (pd.to_numeric(p[c], errors='coerce') for c in ('opening', 't60', 't10'))
    out = pd.DataFrame({
        'mv_open_to_t10': np.log(o / t),
        'mv_t60_to_t10': np.log(h / t),
        'mv_open_to_t60': np.log(o / h),
        'mv_snapshots': pd.to_numeric(p['snapshots'], errors='coerce'),
    })
    out['mv_rank_in_race'] = out.groupby(pd.Series(list(rids)))['mv_open_to_t10'].rank(ascending=False, pct=True)
    return out[list(MOVE_FEATURES)], pd.to_numeric(p['t10'], errors='coerce').to_numpy()


def moves_test(X, y, sp, rids, hids, prices):
    from backtest import _with_market_column
    X = X.reset_index(drop=True)
    mv, t10 = move_features(hids, rids, prices)
    frame = pd.DataFrame({'rid': list(rids), 'ok': mv[['mv_open_to_t10', 'mv_t60_to_t10']].notna().all(axis=1)})
    full = frame.groupby('rid')['ok'].transform('all').to_numpy()
    idx = np.flatnonzero(full)
    emit('moves_coverage', {'runners': int(len(idx)), 'races': int(len(set(rids[i] for i in idx)))})
    if len(set(rids[i] for i in idx)) < 300:
        emit('moves_skipped', {'reason': 'fewer than 300 races with saved prices'})
        return None
    r = [rids[i] for i in idx]
    ys = pd.Series(y).iloc[idx].reset_index(drop=True)
    out = {}
    # The price you can bet (10 minutes out) is both the starting point and
    # the price bets are settled at. The starting price version is a check.
    for label, price in (('t10', list(t10[idx])), ('sp', [sp[i] for i in idx])):
        base = _with_market_column(X.iloc[idx].reset_index(drop=True), price, r)
        plus = pd.concat([base, mv.iloc[idx].reset_index(drop=True)], axis=1)
        const = pd.DataFrame({'const': np.zeros(len(idx)), MARKET_COL(): base[MARKET_COL()].to_numpy()})
        only = pd.concat([mv.iloc[idx].reset_index(drop=True), base[[MARKET_COL()]]], axis=1)
        variants = [('market_only', const, _offset_model(42)), ('all', base, _offset_model(42)),
                    ('all seed2', base, _offset_model(7)), ('all+moves', plus, _offset_model(42)),
                    ('all+moves seed2', plus, _offset_model(7)), ('only-moves', only, _offset_model(42))]
        res = _run_variants(f'moves_{label}', variants, ys, price, r)
        _verdict(f'moves_{label}', res)
        out[label] = res
    return out


def MARKET_COL():
    from model_classes import MARKET_OFFSET_COL
    return MARKET_OFFSET_COL


# ── 7. Per track ────────────────────────────────────────────────────────────
def race_tracks(df, rids):
    from backtest import _meeting_track_from_name
    from track_bias import track_key
    if 'meeting_name' not in df.columns:
        return [None] * len(rids)
    m = df.drop_duplicates(subset=['race_id']).set_index('race_id')['meeting_name']
    lookup = {str(k): track_key(_meeting_track_from_name(v)) or None for k, v in m.items()}
    return [lookup.get(str(r)) for r in rids]


def track_market_features(tracks, dates, rids, market, won):
    """How favourites and long shots have gone against their price at this
    track, from races on EARLIER days only. A/E = winners / winners the price
    expected; 1.0 = exactly as the price said. Pulled towards 1.0 when the
    track has little history."""
    f = pd.DataFrame({'track': tracks, 'date': pd.to_datetime(pd.Series(dates).reset_index(drop=True)).dt.normalize(),
                      'rid': list(rids), 'p': np.asarray(market, dtype=float), 'won': np.asarray(won, dtype=int)})
    f['p'] = f['p'].where(np.isfinite(f['p']), np.nan)
    rank = f.groupby('rid')['p'].rank(ascending=False, method='first')
    f['grp'] = np.where(rank == 1, 'fav', np.where(f['p'] < 0.09, 'long', 'mid'))
    f.loc[f['p'].isna(), 'grp'] = 'none'

    def prior(keys):
        daily = (f[f['p'].notna()].groupby(keys + ['date'])
                 .agg(W=('won', 'sum'), E=('p', 'sum')).reset_index().sort_values('date'))
        g = daily.groupby(keys)
        daily['W'] = g['W'].cumsum() - daily['W']
        daily['E'] = g['E'].cumsum() - daily['E']
        return daily

    def ae(frame):
        return (frame['W'] + TRACK_PRIOR_WINS) / (frame['E'] + TRACK_PRIOR_WINS)

    by_grp = prior(['track', 'grp'])
    by_grp['ae'] = ae(by_grp)
    out = f[['track', 'date', 'grp']].copy()
    for name, grp in (('trk_fav_ae', 'fav'), ('trk_long_ae', 'long')):
        sub = by_grp[by_grp['grp'] == grp][['track', 'date', 'ae']].rename(columns={'ae': name})
        out = out.merge(sub, on=['track', 'date'], how='left')
    out = out.merge(by_grp[['track', 'grp', 'date', 'ae']].rename(columns={'ae': 'trk_runner_ae'}),
                    on=['track', 'grp', 'date'], how='left')
    races = (f.drop_duplicates('rid').groupby(['track', 'date']).size().rename('n').reset_index()
             .sort_values('date'))
    races['trk_races'] = races.groupby('track')['n'].cumsum() - races['n']
    out = out.merge(races[['track', 'date', 'trk_races']], on=['track', 'date'], how='left')
    # A day with no earlier history at that track reads 1.0 (as the price says)
    # with trk_races 0.
    return out[list(TRACK_MARKET_FEATURES)].reset_index(drop=True)


def track_test(X_mkt, y, sp, rids, dates, tracks):
    from track_bias import TRACK_BIAS_FEATURES
    base = X_mkt.reset_index(drop=True)
    names = sorted({t for t in tracks if t})
    code = pd.Series([names.index(t) if t else np.nan for t in tracks], dtype=float)
    tm = track_market_features(tracks, dates, rids, base[MARKET_COL()].to_numpy(), pd.Series(y).to_numpy())
    emit('track_coverage', {'tracks': len(names), 'runners_with_track': int(code.notna().sum()),
                            **{c: round(100.0 * float(tm[c].notna().mean()), 1) for c in TRACK_MARKET_FEATURES}})
    with_code = base.assign(trk_code=code.to_numpy())
    with_mkt = pd.concat([base, tm], axis=1)
    with_both = pd.concat([with_code, tm], axis=1)
    no_bias = base.drop(columns=[c for c in TRACK_BIAS_FEATURES if c in base.columns])
    cat = ('trk_code',)
    variants = [('all', base, _diag_model(42)), ('all seed2', base, _diag_model(7)),
                ('all-trackbias', no_bias, _diag_model(42)),
                ('all+track_name', with_code, _diag_model(42, cat_cols=cat)),
                ('all+track_market', with_mkt, _diag_model(42)),
                ('all+track_market seed2', with_mkt, _diag_model(7)),
                ('all+both', with_both, _diag_model(42, cat_cols=cat))]
    results = _run_variants('track', variants, y, sp, rids)
    _verdict('track', results)
    return results


# ── 8. The live model's own picks ───────────────────────────────────────────
def load_own_picks(engine):
    """Every runner the live ML scored before the jump, in clean finished races."""
    from sqlalchemy import text
    sql = text("""
        SELECT rc.id AS race_id, h.id AS horse_id, p.ml_win_probability AS p, r.finish_position, r.sp, r.bsp,
               m.meeting_name
        FROM predictions p
        JOIN horses h ON h.id = p.horse_id
        JOIN races rc ON rc.id = h.race_id
        JOIN meetings m ON m.id = rc.meeting_id
        JOIN results r ON r.horse_id = h.id
        WHERE p.ml_win_probability IS NOT NULL AND p.ml_scored_at IS NOT NULL
          AND rc.start_time_utc IS NOT NULL AND p.ml_scored_at < rc.start_time_utc
          AND COALESCE(rc.results_incomplete, FALSE) = FALSE
          AND r.finish_position > 0 AND r.sp IS NOT NULL AND r.sp > 1
    """)
    with engine.connect() as conn:
        return pd.DataFrame(conn.execute(sql).fetchall(),
                            columns=['race_id', 'horse_id', 'p', 'finish_position', 'sp', 'bsp', 'meeting_name'])


def own_picks_report(picks):
    """Where was the live model too sure of itself? Its top pick per race,
    grouped by how far it rated the runner above the price. A/E below 1 means
    those picks won less often than the model said."""
    from backtest import _meeting_track_from_name
    from market_probability import fair_probabilities_by_race
    from track_bias import track_key
    if picks is None or picks.empty:
        emit('ownbets_skipped', {'reason': 'no forward ML scores with results'})
        return None
    f = picks.copy()
    f['won'] = (f['finish_position'] == 1).astype(int)
    f['p'] = f['p'] / f.groupby('race_id')['p'].transform('sum')
    mkt, _ = fair_probabilities_by_race(f['sp'].tolist(), f['race_id'].tolist())
    f['m'] = [np.nan if v is None else v for v in mkt]
    one_winner = f.groupby('race_id')['won'].transform('sum') == 1
    f = f[one_winner & f['m'].notna()]
    top = f.loc[f.groupby('race_id')['p'].idxmax()].copy()
    top['edge'] = top['p'] / top['m']
    top['band'] = pd.cut(top['edge'], [0, 0.8, 1.0, 1.1, 1.25, 1.5, 2.0, np.inf], right=False).astype(str)
    top['price'] = pd.cut(top['sp'], [1, 2, 3, 5, 8, 13, np.inf], right=False).astype(str)
    bsp_net = np.where(top['won'] == 1, (top['bsp'] - 1.0) * 0.92, -1.0)
    top['pnl_sp'] = np.where(top['won'] == 1, top['sp'] - 1.0, -1.0)
    top['pnl_bsp'] = np.where(top['bsp'].notna() & (top['bsp'] > 1), bsp_net, np.nan)
    top['track'] = top['meeting_name'].map(lambda n: track_key(_meeting_track_from_name(n)))

    def table(key, min_bets=1):
        rows = []
        for k, g in top.groupby(key):
            if len(g) < min_bets:
                continue
            rows.append({key: k, 'bets': int(len(g)), 'won': int(g['won'].sum()),
                         'model_expected': round(float(g['p'].sum()), 1),
                         'price_expected': round(float(g['m'].sum()), 1),
                         'ae_vs_model': round(float(g['won'].sum() / g['p'].sum()), 2),
                         'roi_sp_pct': round(100.0 * float(g['pnl_sp'].mean()), 1),
                         'bsp_bets': int(g['pnl_bsp'].notna().sum()),
                         'roi_bsp_after_8pct': (round(100.0 * float(g['pnl_bsp'].mean()), 1)
                                                if g['pnl_bsp'].notna().any() else None)})
        return rows

    emit('ownbets_total', {'races': int(len(top)), 'won': int(top['won'].sum()),
                           'model_expected': round(float(top['p'].sum()), 1),
                           'price_expected': round(float(top['m'].sum()), 1)})
    emit('ownbets_by_edge', table('band'))
    emit('ownbets_by_price', table('price'))
    emit('ownbets_by_track', sorted(table('track', min_bets=30), key=lambda r: -r['bets']))
    return top


# ── 9. Today's meeting: wet-track and leader patterns, live ─────────────────
# On a heavy day, are horses with wet form (or by wet-track sires) winning
# more than their share of the field? On a leaders' day, are on-pace runners?
# Each reading is built only from EARLIER races at the same meeting, so live
# scoring can update it after every result. Unlike the `sameday` test, a
# day's pattern is measured against the field that ran, not a fixed average.
WETDAY_FEATURES = (
    'wd_is_wet', 'wd_prev_races', 'wd_wet_winner_edge', 'wd_lead_winner_edge',
    'wd_runner_wetform', 'wd_runner_heavy_wins', 'wd_runner_onpace',
    'wd_sire_wet_rate', 'wd_sire_wet_edge',
    'wd_wetform_x_day', 'wd_sire_x_day', 'wd_onpace_x_day',
)
WET_WORDS = ('soft', 'heavy')
SIRE_PRIOR_RUNS = 30.0
SIRE_BASE_WIN_RATE = 0.10


def _csv(value):
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def meeting_runner_frame(df):
    """One row per runner from the training rows (finished, clean races)."""
    from backtest import parse_record
    rows = []
    for r in df.drop_duplicates(subset=['horse_id']).itertuples(index=False):
        cd = _csv(getattr(r, 'csv_data', None))
        soft = parse_record(cd.get('horse record soft', ''))
        heavy = parse_record(cd.get('horse record heavy', ''))
        rp = str(cd.get('runningposition', cd.get('runningPosition', '')) or '').upper().strip()
        try:
            race_number = int(float(cd.get('race number')))
        except (TypeError, ValueError):
            race_number = None
        rows.append({
            'horse_id': int(r.horse_id), 'race_id': r.race_id, 'meeting_id': r.meeting_id,
            'date': r.meeting_date, 'race_number': race_number,
            'is_wet': float(any(w in str(r.track_condition or '').lower() for w in WET_WORDS)),
            'won': int(r.finish_position == 1),
            'wetform': float(soft[1] + heavy[1] > 0), 'heavy_wins': float(heavy[1]),
            'onpace': (float(rp in ONPACE) if rp else np.nan),
            'sire': str(cd.get('horse sire') or '').strip().lower() or None,
        })
    return pd.DataFrame(rows)


def _sire_rates(f):
    """Point-in-time sire win rate on wet tracks and overall, from earlier days."""
    f = f.copy()
    f['date'] = pd.to_datetime(f['date'], errors='coerce').dt.normalize()
    s = f[f['sire'].notna() & f['date'].notna()]

    def running(sub, tag):
        # Totals up to and including each day the sire had runners.
        daily = sub.groupby(['sire', 'date']).agg(R=('won', 'size'), W=('won', 'sum')).reset_index()
        daily = daily.sort_values('date')
        g = daily.groupby('sire')
        daily[f'R_{tag}'] = g['R'].cumsum().astype(float)
        daily[f'W_{tag}'] = g['W'].cumsum().astype(float)
        return daily[['sire', 'date', f'R_{tag}', f'W_{tag}']].sort_values('date')

    # For each day, the totals from the sire's last day STRICTLY before it,
    # so a day's own results never count.
    days = s[['sire', 'date']].drop_duplicates().sort_values('date')
    out = days
    for tag, sub in (('wet', s[s['is_wet'] == 1]), ('all', s)):
        out = pd.merge_asof(out.sort_values('date'), running(sub, tag), on='date', by='sire',
                            direction='backward', allow_exact_matches=False)
    for c in ('R_wet', 'W_wet', 'R_all', 'W_all'):
        out[c] = out[c].fillna(0.0)
    m, b = SIRE_PRIOR_RUNS, SIRE_BASE_WIN_RATE
    out['wd_sire_wet_rate'] = (out['W_wet'] + m * b) / (out['R_wet'] + m)
    out['wd_sire_wet_edge'] = out['wd_sire_wet_rate'] / ((out['W_all'] + m * b) / (out['R_all'] + m))
    return out[['sire', 'date', 'wd_sire_wet_rate', 'wd_sire_wet_edge']]


def wetday_features(f):
    """{horse_id: features} using only earlier races at the same meeting."""
    f = f.copy()
    f['date'] = pd.to_datetime(f['date'], errors='coerce').dt.normalize()
    f = f.merge(_sire_rates(f), on=['sire', 'date'], how='left')
    f['wd_sire_wet_rate'] = f['wd_sire_wet_rate'].fillna(SIRE_BASE_WIN_RATE)
    f['wd_sire_wet_edge'] = f['wd_sire_wet_edge'].fillna(1.0)
    f['sire_good_wet'] = (f['wd_sire_wet_edge'] > 1.0).astype(float)

    # Per race: did the winner have the trait, and what share of the field had it?
    # Winner minus field share = how much the trait beat its fair share.
    races = f[f['race_number'].notna()].groupby(['meeting_id', 'race_number'])
    per = pd.DataFrame({
        'one_winner': races['won'].sum() == 1,
        'wet_edge': races.apply(lambda g: float((g['wetform'] * g['won']).sum() - g['wetform'].mean())),
        'sire_edge': races.apply(lambda g: float((g['sire_good_wet'] * g['won']).sum() - g['sire_good_wet'].mean())),
        'lead_edge': races.apply(lambda g: float((g['onpace'] * g['won']).sum() - g['onpace'].mean())
                                 if g['onpace'].notna().all() else np.nan),
    }).reset_index()
    per = per[per['one_winner']].sort_values(['meeting_id', 'race_number'])
    g = per.groupby('meeting_id')
    per['n'] = g.cumcount() + 1
    for c in ('wet_edge', 'sire_edge'):
        per[f'cum_{c}'] = g[c].cumsum() / per['n']
    per['lead_n'] = g['lead_edge'].transform(lambda s: s.notna().cumsum())
    per['cum_lead_edge'] = g['lead_edge'].transform(lambda s: s.fillna(0).cumsum()) / per['lead_n'].replace(0, np.nan)

    # For each race, the reading after the last finished race BEFORE it.
    f['race_number'] = pd.to_numeric(f['race_number'], errors='coerce').astype(float)
    per['race_number'] = per['race_number'].astype(float)
    target = f[['meeting_id', 'race_number']].dropna().drop_duplicates()
    target = target.assign(rn_before=target['race_number'] - 1e-6).sort_values('rn_before')
    reading = pd.merge_asof(target, per.sort_values('race_number').rename(columns={'race_number': 'rn_before'})
                            [['meeting_id', 'rn_before', 'n', 'cum_wet_edge', 'cum_sire_edge', 'cum_lead_edge']],
                            on='rn_before', by='meeting_id', direction='backward')
    f = f.merge(reading[['meeting_id', 'race_number', 'n', 'cum_wet_edge', 'cum_sire_edge', 'cum_lead_edge']],
                on=['meeting_id', 'race_number'], how='left')
    weight = f['n'].clip(upper=4).fillna(0) / 4.0
    out = pd.DataFrame({
        'horse_id': f['horse_id'],
        'wd_is_wet': f['is_wet'],
        'wd_prev_races': f['n'].fillna(0),
        'wd_wet_winner_edge': f['cum_wet_edge'],
        'wd_lead_winner_edge': f['cum_lead_edge'],
        'wd_runner_wetform': f['wetform'],
        'wd_runner_heavy_wins': f['heavy_wins'],
        'wd_runner_onpace': f['onpace'],
        'wd_sire_wet_rate': f['wd_sire_wet_rate'],
        'wd_sire_wet_edge': f['wd_sire_wet_edge'],
    })
    out['wd_wetform_x_day'] = (f['wetform'] - 0.5) * f['cum_wet_edge'] * weight
    out['wd_sire_x_day'] = (f['wd_sire_wet_edge'] - 1.0) * f['cum_sire_edge'] * weight
    out['wd_onpace_x_day'] = (f['onpace'] - 0.5) * f['cum_lead_edge'] * weight
    return out.set_index('horse_id')


def wetday_test(X_mkt, y, sp, rids, hids, feats):
    from backtest import WALK_FORWARD_EMBARGO_ROWS, WALK_FORWARD_N_SPLITS, _safe_time_series_splits

    wd = feats.reindex([int(h) if h is not None else -1 for h in hids])[list(WETDAY_FEATURES)].reset_index(drop=True)
    wet_rows = wd['wd_is_wet'] == 1
    emit('wetday_coverage', {
        'runners': int(len(wd)), 'wet_day_runners': int(wet_rows.sum()),
        'with_reading_from_earlier_races': int((wd['wd_prev_races'] > 0).sum()),
        'with_leader_reading': int(wd['wd_lead_winner_edge'].notna().sum()),
        'runners_with_wet_win': int((wd['wd_runner_wetform'] == 1).sum()),
    })
    X_plus = pd.concat([X_mkt.reset_index(drop=True), wd], axis=1)
    X_only = pd.concat([wd, X_mkt[[MARKET_COL()]].reset_index(drop=True)], axis=1)
    X_const = pd.DataFrame({'const': np.zeros(len(X_mkt)), MARKET_COL(): X_mkt[MARKET_COL()].to_numpy()})
    variants = [('market_only', X_const, _offset_model(42)), ('all', X_mkt, _offset_model(42)),
                ('all seed2', X_mkt, _offset_model(7)), ('all+meeting', X_plus, _offset_model(42)),
                ('all+meeting seed2', X_plus, _offset_model(7)), ('only-meeting', X_only, _offset_model(42))]
    results = _run_variants('wetday', variants, y, sp, rids)
    _verdict('wetday', results)

    # Simple rules on the same test windows, at the starting price.
    splits = _safe_time_series_splits(len(X_mkt), WALK_FORWARD_N_SPLITS, WALK_FORWARD_EMBARGO_ROWS)
    won = pd.Series(y).to_numpy(dtype=int)
    spa = np.asarray(sp, dtype=float)
    three = wd['wd_prev_races'] >= 3
    rules = {
        'wet day, wet-form winners beat their share, back wet-form runners':
            wet_rows & three & (wd['wd_wet_winner_edge'] >= 0.25) & (wd['wd_runner_wetform'] == 1),
        'wet day, same but runners with NO wet win (should lose)':
            wet_rows & three & (wd['wd_wet_winner_edge'] >= 0.25) & (wd['wd_runner_wetform'] == 0),
        'wet day, wet-sire winners beat their share, back wet-sire runners':
            wet_rows & three & (wd['wd_sire_x_day'] > 0.02),
        'leaders beat their share, back on-pace runners':
            three & (wd['wd_lead_winner_edge'] >= 0.25) & (wd['wd_runner_onpace'] == 1),
    }
    out = {}
    for name, mask in rules.items():
        per_fold = []
        for fold_idx, (_tr, test_idx) in enumerate(splits):
            idx = np.asarray(test_idx)[mask.to_numpy()[test_idx]]
            idx = idx[np.isfinite(spa[idx]) & (spa[idx] > 1)]
            pnl = np.where(won[idx] == 1, spa[idx] - 1.0, -1.0)
            per_fold.append({'fold': fold_idx, 'bets': int(len(idx)), 'won': int(won[idx].sum()),
                             'roi_sp_pct': round(100.0 * float(pnl.mean()), 1) if len(idx) else None})
        out[name] = per_fold
    emit('wetday_rules', out)
    return results


# ── 10. Form-only model blended with the market (Dec 2026) ─────────────────
# The live model starts from the market's price, so its top pick is nearly
# always the favourite. This trains a model that never sees today's price
# (form, ratings, jockey, trainer, speed map) and mixes it with the market:
#     strength = (1 - w) * log(market) + w * log(form model)
# w = 0 is the market alone, w = 1 the form model alone. Each fold trains on
# older races only and is scored on newer ones. "chosen ahead" uses, in each
# fold, the weight that did best in the earlier folds, so it is a weight a
# punter could really have picked. Bets settle at SP (fixed odds, no
# commission); the market is the SP with the favourite-longshot bias removed.

def _mix(market, form, w, rids):
    m = np.log(np.clip(market, 1e-9, 1.0))
    f = np.log(np.clip(form, 1e-9, 1.0))
    s = pd.Series((1.0 - w) * m + w * f)
    g = pd.Series(list(rids))
    e = np.exp(s - s.groupby(g).transform('max'))
    return (e / e.groupby(g).transform('sum')).to_numpy()


def _new_book():
    return {'races': 0, 'll': 0.0, 'fav_top': 0, 'top': [0, 0, 0.0], 'value_top': [0, 0, 0.0],
            **{f'edge_{e}': [0, 0, 0.0] for e in EDGE_RATIOS}}


def _settle(book, pick, won, odds):
    book[0] += int(pick.sum())
    book[1] += int(won[pick].sum())
    book[2] += float(np.where(won[pick] == 1, odds[pick] - 1.0, -1.0).sum())


def _score_mix(book, p, mkt, won, odds, rids):
    ll, races = _race_ll(p, won, rids)
    book['races'] += races
    book['ll'] += ll * races
    frame = pd.DataFrame({'rid': list(rids), 'p': p, 'm': mkt})
    top = np.zeros(len(p), dtype=bool)
    top[frame.groupby('rid')['p'].idxmax().to_numpy()] = True
    fav = np.zeros(len(p), dtype=bool)
    fav[frame.groupby('rid')['m'].idxmax().to_numpy()] = True
    book['fav_top'] += int((top & fav).sum())
    _settle(book['top'], top, won, odds)
    ratio = p / np.clip(mkt, 1e-9, None)
    _settle(book['value_top'], top & (ratio > 1.0), won, odds)
    for e in EDGE_RATIOS:
        _settle(book[f'edge_{e}'], ratio >= e, won, odds)


def _book_out(book, ll_market):
    if not book['races']:
        return None
    roi = lambda b: {'bets': b[0], 'won': b[1], 'roi_sp_pct': round(100.0 * b[2] / b[0], 1) if b[0] else None}
    return {'races': book['races'],
            'gap_vs_market': round(book['ll'] / book['races'] - ll_market, 5),
            'top_pick_is_favourite_pct': round(100.0 * book['fav_top'] / book['races'], 1),
            'top_pick': roi(book['top']),
            'top_pick_above_market': roi(book['value_top']),
            **{f'rated_{e}x_market': roi(book[f'edge_{e}']) for e in EDGE_RATIOS}}


def formblend_test(X, y, sp, rids):
    from backtest import WALK_FORWARD_EMBARGO_ROWS, WALK_FORWARD_N_SPLITS, _safe_time_series_splits, _fit_candidate, \
        _predict_win_scores
    from market_probability import fair_probabilities_by_race

    splits = _safe_time_series_splits(len(X), WALK_FORWARD_N_SPLITS, WALK_FORWARD_EMBARGO_ROWS)
    books = {w: _new_book() for w in FORM_WEIGHTS}
    ahead = _new_book()
    ahead_market = [0.0, 0]
    ll_market_total, races_total = 0.0, 0
    fold_gaps = {w: [] for w in FORM_WEIGHTS}
    for fold_idx, (train_idx, test_idx) in enumerate(splits):
        form = _form_model()
        _fit_candidate(form, X.iloc[train_idx], y.iloc[train_idx], race_ids=[rids[i] for i in train_idx])
        t_rids = [rids[i] for i in test_idx]
        mkt, _ = fair_probabilities_by_race([sp[i] for i in test_idx], t_rids)
        mkt = np.array([np.nan if v is None else v for v in mkt], dtype=float)
        odds = np.array([np.nan if sp[i] is None else float(sp[i]) for i in test_idx], dtype=float)
        bad = set(r for r, m, o in zip(t_rids, mkt, odds) if not (np.isfinite(m) and np.isfinite(o) and o > 1))
        keep = np.array([r not in bad for r in t_rids])
        if keep.sum() == 0:
            continue
        idx = np.asarray(test_idx)[keep]
        r = [x for x, k in zip(t_rids, keep) if k]
        mkt, odds = mkt[keep], odds[keep]
        won = y.iloc[idx].to_numpy(dtype=int)
        form_p = np.asarray(_predict_win_scores(form, X.iloc[idx], race_ids=r), dtype=float)
        ll_m, races = _race_ll(mkt, won, r)
        ll_market_total += ll_m * races
        races_total += races
        out = {'fold': fold_idx, 'races': races}
        for w in FORM_WEIGHTS:
            p = _mix(mkt, form_p, w, r)
            _score_mix(books[w], p, mkt, won, odds, r)
            gap = _race_ll(p, won, r)[0] - ll_m
            out[f'gap_w{w}'] = round(gap, 5)
        # The weight that did best in earlier folds, used on this fold.
        if fold_idx and any(fold_gaps[w] for w in FORM_WEIGHTS):
            best = min(FORM_WEIGHTS, key=lambda w: float(np.mean(fold_gaps[w])))
            out['chosen_ahead_w'] = best
            _score_mix(ahead, _mix(mkt, form_p, best, r), mkt, won, odds, r)
            ahead_market[0] += ll_m * races
            ahead_market[1] += races
        for w in FORM_WEIGHTS:
            fold_gaps[w].append(out[f'gap_w{w}'])
        emit('formblend_fold', out)
    if not races_total:
        emit('formblend_summary', {'error': 'no races scored'})
        return None
    ll_market = ll_market_total / races_total
    summary = {f'form_weight_{w}': _book_out(books[w], ll_market) for w in FORM_WEIGHTS}
    for name, value in summary.items():
        emit('formblend_weight', {'blend': name, **(value or {})})
    # Compared with the market on the same (later) folds the weight was used on.
    ahead_ll = ahead_market[0] / ahead_market[1] if ahead_market[1] else None
    emit('formblend_chosen_ahead', {'note': 'weight picked from earlier folds only', **(_book_out(ahead, ahead_ll) or {})})
    emit('formblend_summary', {'races': races_total, 'market_logloss_per_race': round(ll_market, 5),
                               'fold_gaps': {str(w): [round(g, 4) for g in v] for w, v in fold_gaps.items()}})
    return summary


# ── 11. Every saved model, replayed on races after it was trained (Dec 2026) ─
# Lists every model ever saved (backtest_best_model, ml_daily_refit), then
# scores each one that can still be loaded on the races dated AFTER its run
# date, so it never sees a race it was trained or judged on. It is scored the
# way live scoring would: its own inputs, its own medians, its own market
# blend. The market it is given is the starting price, which is sharper than
# the price a bettor gets earlier, so these are a best case.
# Reports, per model: log loss vs the market, how often its top pick is the
# favourite, and its top pick and value bets at BSP after 8% (races where
# every runner has a BSP) and at SP. Plus top pick at BSP by month, so models
# can be compared on the same months.

HISTORY_VALUE_EDGES = (1.1, 1.2, 1.3)


def load_model_list(engine):
    from sqlalchemy import text
    with engine.connect() as conn:
        models = [dict(r._mapping) for r in conn.execute(text("""
            SELECT id, run_date, model_name, model_type, model_version, is_active, promoted_at,
                   deactivated_at, expected_feature_count, validation_bets, validation_roi,
                   validation_strike_rate, combined_score, promotion_reason,
                   (pkl_data IS NOT NULL AND length(pkl_data) > 0) AS has_file
            FROM backtest_best_model ORDER BY id
        """))]
        try:
            refits = [dict(r._mapping) for r in conn.execute(text("""
                SELECT id, champion_id, trained_through, is_usable, pkl_data IS NOT NULL AS has_file, checks
                FROM ml_daily_refit ORDER BY id
            """))]
        except Exception:
            refits = []
    return models, refits


def load_bsp(engine, horse_ids):
    from sqlalchemy import text
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT horse_id, bsp FROM results WHERE bsp IS NOT NULL AND bsp > 1")).fetchall()
    return {int(h): float(b) for h, b in rows}


def _load_saved(engine, model_id):
    import io
    import joblib
    from sqlalchemy import text
    with engine.connect() as conn:
        blob = conn.execute(text("SELECT pkl_data FROM backtest_best_model WHERE id = :i"), {'i': model_id}).scalar()
    return joblib.load(io.BytesIO(bytes(blob))) if blob else None


def _model_inputs(model, X, X_mkt):
    """The model's own inputs, gaps filled as it was trained. Returns
    (frame, missing input names)."""
    from daily_refit import champion_features
    from model_classes import MARKET_OFFSET_COL, NATIVE_MISSING_ATTR
    features = champion_features(model)
    if not features:
        raise ValueError('model carries no input list')
    base = X_mkt if MARKET_OFFSET_COL in features else X
    missing = [f for f in features if f not in base.columns]
    out = base.reindex(columns=features)
    if not getattr(model, NATIVE_MISSING_ATTR, False):
        cols = [c for c in features if c != MARKET_OFFSET_COL]
        medians = getattr(model, '_form_analyst_feature_medians', None) or {}
        fill = {c: medians.get(c) for c in cols}
        fill = {c: v for c, v in fill.items() if v is not None}
        out[cols] = out[cols].fillna(fill)
        out[cols] = out[cols].fillna(out[cols].median()).fillna(0.0)
    return out, missing


def _per_race_norm(p, rids):
    s = pd.Series(np.clip(np.asarray(p, dtype=float), 1e-12, None))
    return (s / s.groupby(pd.Series(list(rids))).transform('sum')).to_numpy()


def _bets(pick, won, odds, commission=0.0):
    n = int(pick.sum())
    if not n:
        return {'bets': 0, 'won': 0, 'roi_pct': None}
    pnl = np.where(won[pick] == 1, (odds[pick] - 1.0) * (1.0 - commission), -1.0)
    return {'bets': n, 'won': int(won[pick].sum()), 'roi_pct': round(100.0 * float(pnl.mean()), 1)}


def replay_model(model, X, X_mkt, y, sp, rids, hids, dates, bsp, after):
    """Score one saved model on races dated after `after`."""
    from backtest import _predict_win_scores
    from market_probability import blend_probabilities_by_race, fair_probabilities_by_race
    from model_classes import model_blend_spec
    keep = np.flatnonzero((dates.dt.date > after).to_numpy())
    if not len(keep):
        return {'skipped': 'no races after its run date'}
    Xi, missing = _model_inputs(model, X.iloc[keep], X_mkt.iloc[keep])
    if len(missing) > 0.2 * Xi.shape[1]:
        return {'skipped': f'{len(missing)} of {Xi.shape[1]} inputs no longer exist', 'missing_examples': missing[:5]}
    r = [rids[i] for i in keep]
    raw = np.asarray(_predict_win_scores(model, Xi, race_ids=r), dtype=float)
    mkt, _ = fair_probabilities_by_race([sp[i] for i in keep], r)
    mkt = np.array([np.nan if m is None else m for m in mkt], dtype=float)
    spec = model_blend_spec(model)
    if spec is not None:
        filled = np.where(np.isfinite(mkt), mkt, np.nan)
        raw = blend_probabilities_by_race(raw, list(filled), r, spec)
    frame = pd.DataFrame({'rid': r, 'p': _per_race_norm(raw, r), 'won': y.iloc[keep].to_numpy(dtype=int),
                          'sp': np.array([np.nan if sp[i] is None else float(sp[i]) for i in keep]),
                          'bsp': np.array([bsp.get(int(hids[i]), np.nan) if hids[i] is not None else np.nan for i in keep]),
                          'month': dates.iloc[keep].dt.strftime('%Y-%m').to_numpy(), 'mkt': mkt})
    frame = frame[frame.groupby('rid')['mkt'].transform(lambda s: s.notna().all())].reset_index(drop=True)
    if frame.empty:
        return {'skipped': 'no priced races after its run date'}
    won = frame.won.to_numpy()
    top = np.zeros(len(frame), dtype=bool)
    top[frame.groupby('rid')['p'].idxmax().to_numpy()] = True
    fav = np.zeros(len(frame), dtype=bool)
    fav[frame.groupby('rid')['mkt'].idxmax().to_numpy()] = True
    ll_model, races = _race_ll(frame.p.to_numpy(), won, frame.rid.tolist())
    ll_mkt, _ = _race_ll(frame.mkt.to_numpy(), won, frame.rid.tolist())
    out = {'races': races, 'first_race': frame.month.min(), 'last_race': frame.month.max(),
           'inputs_missing': len(missing), 'market_blend': str(spec),
           'gap_vs_market': round(ll_model - ll_mkt, 5),
           'top_pick_is_favourite_pct': round(100.0 * (top & fav).sum() / races, 1),
           'top_pick_sp': _bets(top, won, frame.sp.to_numpy())}
    full_bsp = frame.groupby('rid')['bsp'].transform(lambda s: s.notna().all()).to_numpy()
    b = frame[full_bsp].reset_index(drop=True)
    if len(b):
        bw = b.won.to_numpy()
        bmkt = _per_race_norm(1.0 / b.bsp.to_numpy(), b.rid.tolist())
        btop = np.zeros(len(b), dtype=bool)
        btop[b.groupby('rid')['p'].idxmax().to_numpy()] = True
        out['bsp_races'] = int(b.rid.nunique())
        out['top_pick_bsp'] = _bets(btop, bw, b.bsp.to_numpy(), 0.08)
        ratio = b.p.to_numpy() / np.clip(bmkt, 1e-9, None)
        for e in HISTORY_VALUE_EDGES:
            out[f'rated_{e}x_bsp'] = _bets(ratio >= e, bw, b.bsp.to_numpy(), 0.08)
        out['top_pick_bsp_by_month'] = {
            m: _bets(btop & (b.month.to_numpy() == m), bw, b.bsp.to_numpy(), 0.08)
            for m in sorted(b.month.unique())}
    return out


def history_test(engine, X, X_mkt, y, sp, rids, hids, dates):
    models, refits = load_model_list(engine)
    for m in models:
        emit('history_model', {k: (str(v) if v is not None and not isinstance(v, (int, float, bool)) else v)
                               for k, v in m.items()})
    emit('history_counts', {'models': len(models), 'with_file': sum(1 for m in models if m['has_file']),
                            'daily_refits': len(refits),
                            'refits_usable': sum(1 for r in refits if r.get('is_usable'))})
    for r in refits:
        emit('history_refit', {k: str(v) for k, v in r.items()})
    bsp = load_bsp(engine, hids)
    emit('history_bsp', {'runners_with_bsp': len(bsp)})
    for m in models:
        if not m['has_file']:
            continue
        started = time.time()
        try:
            model = _load_saved(engine, m['id'])
            after = pd.Timestamp(m['run_date']).date()
            out = replay_model(model, X, X_mkt, y, sp, rids, hids, dates, bsp, after)
        except Exception as exc:
            log.exception("DIAG history replay failed for model %s", m['id'])
            out = {'error': f'{type(exc).__name__}: {exc}'[:300]}
        finally:
            model = None
        emit('history_replay', {'id': m['id'], 'name': m['model_name'], 'run_date': str(m['run_date']),
                                'was_active': bool(m['is_active'] or m['promoted_at']),
                                'seconds': round(time.time() - started), **out})


def main():
    from backtest import _with_market_column, build_training_set, engine, load_historical_data
    started = time.time()
    emit('start', {'at': datetime.utcnow().isoformat()})
    df, strike_rate_data = load_historical_data()
    X, _y_roi, y_won, sp_values, race_ids, horse_ids, meeting_dates = build_training_set(df, strike_rate_data)
    X, y, sp, rids, hids, dates = _ordered(X, y_won, sp_values, race_ids, horse_ids, meeting_dates)
    X_mkt = _with_market_column(X, sp, rids)
    emit('data', {'rows': len(X), 'races': len(set(rids)), 'inputs': X.shape[1]})

    tests = tests_requested()
    emit('tests', sorted(tests))
    if 'ablation' in tests:
        try:
            offset_ablation(X_mkt, y, sp, rids)
        except Exception as exc:
            log.exception("DIAG offset ablation failed")
            emit('ablation_failed', {'error': str(exc)})
    if 'early' in tests:
        try:
            prices = load_early_prices(engine, hids)
            emit('early_prices', {'runners_with_prices': len(prices)})
            early_price_test(X, X_mkt, y, sp, rids, hids, prices)
        except Exception as exc:
            log.exception("DIAG early-price test failed")
            emit('early_failed', {'error': str(exc)})
    if 'sameday' in tests:
        try:
            feats = sameday_features(load_runner_day_info(engine))
            sameday_test(X_mkt, y, sp, rids, hids, feats)
        except Exception as exc:
            log.exception("DIAG same-day test failed")
            emit('sameday_failed', {'error': str(exc)})
    learning = (
        ('weights', lambda: weights_test(X_mkt, y, sp, rids, dates)),
        ('fresh', lambda: fresh_test(X_mkt, y, sp, rids, dates)),
        ('moves', lambda: moves_test(X, y, sp, rids, hids, load_price_moves(engine, hids))),
        ('track', lambda: track_test(X_mkt, y, sp, rids, dates, race_tracks(df, rids))),
        ('ownbets', lambda: own_picks_report(load_own_picks(engine))),
        ('wetday', lambda: wetday_test(X_mkt, y, sp, rids, hids, wetday_features(meeting_runner_frame(df)))),
        ('formblend', lambda: formblend_test(X, y, sp, rids)),
        ('history', lambda: history_test(engine, X, X_mkt, y, sp, rids, hids, dates)),
    )
    for name, run in learning:
        if name not in tests:
            continue
        try:
            run()
        except Exception as exc:
            log.exception("DIAG %s test failed", name)
            emit(f'{name}_failed', {'error': str(exc)})
    emit('done', {'seconds': round(time.time() - started)})


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
    main()
