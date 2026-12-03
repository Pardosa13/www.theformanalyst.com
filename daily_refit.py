"""Daily refit: the champion model, retrained every morning on every race up to yesterday.

Why (Dec 2026 diagnostics, `fresh` test, last 4 weeks, 1,148 races):
retraining before every race day beat retraining once a week. The daily
model's top picks that beat the price lost 7.0% at SP on 764 bets, the weekly
one's 13.2% on 787. Also, the weekly champion is fitted on the OLDEST 80% of
races only (the newest 20%, about six weeks, is held back to judge it), so
the live model never saw the latest form. The refit sees all of it.

What it does NOT do: choose a model. The weekly run (backtest.py) still picks
the champion: its type, settings, inputs and market blend. This refits that
exact recipe on fresh data, nothing else. Every setting and stamp on the
champion (blend weights, market offset, missing-value handling) is copied.

Safety: the refit is saved only for the champion it was made from and only
used by live scoring while it is fresh (ml_predict.load_model). It is marked
unusable, and live scoring keeps the weekly champion, when any check fails:
  - the inputs differ from the champion's
  - it gives a race a missing or impossible probability
  - its top picks on recent races agree with the champion's less than
    MIN_TOP_PICK_AGREEMENT of the time (a big jump means something broke,
    not that it learned a lot overnight)
Live scoring also saves the weekly champion's probability beside it
(Prediction.ml_weekly_win_probability), so the two can be compared on the
same races before the jump.

Runs from backtest.py's main() (see ML_JOB_MODE there), or on its own:
    python daily_refit.py
"""
import io
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

log = logging.getLogger('daily_refit')

MELBOURNE_TZ = ZoneInfo('Australia/Melbourne')
MIN_TOP_PICK_AGREEMENT = float(os.environ.get('ML_REFIT_MIN_AGREEMENT', '0.5'))
CHECK_RECENT_RACES = 400
REFIT_MAX_AGE_HOURS = 36
ATTR_PREFIX = '_form_analyst_'


def melbourne_today():
    return datetime.now(MELBOURNE_TZ).date()


def ensure_table(engine):
    from sqlalchemy import text
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS ml_daily_refit (
                id SERIAL PRIMARY KEY,
                champion_id INTEGER NOT NULL,
                trained_through DATE NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                training_rows INTEGER,
                training_races INTEGER,
                is_usable BOOLEAN NOT NULL DEFAULT FALSE,
                checks TEXT,
                pkl_data BYTEA
            )
        """))


def load_champion(engine):
    """(champion id, fitted model) for the active champion, or (None, None)."""
    import joblib
    from sqlalchemy import text
    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT id, pkl_data FROM backtest_best_model
            WHERE is_active = TRUE AND pkl_data IS NOT NULL
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
    if not row:
        return None, None
    return int(row[0]), joblib.load(io.BytesIO(bytes(row[1])))


def champion_features(model):
    names = getattr(model, 'feature_names_in_', None)
    if names is None:
        names = getattr(model, ATTR_PREFIX + 'expected_features', None)
    return [str(n) for n in names] if names is not None else None


def copy_stamps(source, target):
    """Every setting the weekly run stamped on the champion (blend weights,
    market offset flag, missing-value handling, version labels)."""
    for name, value in vars(source).items():
        if name.startswith(ATTR_PREFIX):
            setattr(target, name, value)
    return target


def training_frame(X, y_won, sp_values, race_ids, meeting_dates, through):
    """Rows dated up to and including `through`, oldest first. Undated rows
    cannot be placed in time and are left out, as in the weekly run."""
    dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    keep = np.flatnonzero((dates.notna() & (dates.dt.date <= through)).to_numpy())
    order = keep[np.argsort(dates.iloc[keep].to_numpy(), kind='stable')]
    return (X.iloc[order].reset_index(drop=True),
            pd.Series(y_won).iloc[order].reset_index(drop=True).astype(int),
            [sp_values[i] for i in order], [race_ids[i] for i in order])


def build_inputs(model, X, sp_values, race_ids):
    """The champion's own inputs, in its own order, prepared the way it was trained."""
    from backtest import _training_medians, _with_market_column
    from model_classes import MARKET_OFFSET_COL, NATIVE_MISSING_ATTR
    features = champion_features(model)
    if not features:
        raise ValueError("champion carries no input list")
    if MARKET_OFFSET_COL in features:
        X = _with_market_column(X, sp_values, race_ids)
    missing = [f for f in features if f not in X.columns]
    if missing:
        raise ValueError(f"training set lacks {len(missing)} champion inputs, e.g. {missing[:5]}")
    X = X[features].copy()
    medians = None
    if not getattr(model, NATIVE_MISSING_ATTR, False):
        # Gaps filled with this training set's own medians, as the weekly run
        # does. The market column stays as it is: the model fills it itself.
        cols = [c for c in features if c != MARKET_OFFSET_COL]
        medians = _training_medians(X[cols])
        X[cols] = X[cols].fillna(medians)
    return X, medians


def refit(champion, X, y, race_ids):
    from sklearn.base import clone
    from backtest import _fit_candidate
    model = clone(champion)
    _fit_candidate(model, X, y, race_ids=race_ids)
    return model


def check_refit(champion, model, X, race_ids):
    """Compare the refit with the champion on the most recent races."""
    from backtest import _predict_win_scores
    checks = {'inputs_match': champion_features(champion) == champion_features(model)}
    seen, recent = set(), []
    for rid in reversed(race_ids):
        if rid not in seen:
            seen.add(rid)
            recent.append(rid)
        if len(recent) >= CHECK_RECENT_RACES:
            break
    rows = np.flatnonzero(pd.Series(race_ids).isin(set(recent)).to_numpy())
    r = [race_ids[i] for i in rows]
    new = np.asarray(_predict_win_scores(model, X.iloc[rows], race_ids=r), dtype=float)
    old = np.asarray(_predict_win_scores(champion, X.iloc[rows], race_ids=r), dtype=float)
    checks['recent_races'] = len(recent)
    checks['probabilities_valid'] = bool(np.isfinite(new).all() and (new >= 0).all() and (new <= 1).all())
    frame = pd.DataFrame({'rid': r, 'new': new, 'old': old})
    top_new = frame.loc[frame.groupby('rid')['new'].idxmax()].index
    top_old = frame.loc[frame.groupby('rid')['old'].idxmax()].index
    agreement = float(np.mean(np.asarray(top_new) == np.asarray(top_old))) if len(top_new) else 0.0
    checks['top_pick_agreement'] = round(agreement, 3)
    checks['mean_abs_change'] = round(float(np.mean(np.abs(new - old))), 5) if len(new) else None
    checks['usable'] = bool(checks['inputs_match'] and checks['probabilities_valid']
                            and agreement >= MIN_TOP_PICK_AGREEMENT)
    return checks


def save(engine, champion_id, through, model, checks, rows, races):
    import joblib
    from sqlalchemy import text
    buf = io.BytesIO()
    joblib.dump(model, buf)
    with engine.begin() as conn:
        new_id = conn.execute(text("""
            INSERT INTO ml_daily_refit
                (champion_id, trained_through, training_rows, training_races, is_usable, checks, pkl_data)
            VALUES (:cid, :through, :rows, :races, :usable, :checks, :pkl)
            RETURNING id
        """), {'cid': champion_id, 'through': through, 'rows': rows, 'races': races,
               'usable': bool(checks.get('usable')), 'checks': json.dumps(checks, default=str),
               'pkl': buf.getvalue()}).scalar()
        # Keep the last two weeks of artifacts; older ones are no use to anyone.
        conn.execute(text("""
            UPDATE ml_daily_refit SET pkl_data = NULL
            WHERE created_at < NOW() - INTERVAL '14 days' AND pkl_data IS NOT NULL
        """))
    return new_id


def main():
    from backtest import build_training_set, engine, load_historical_data
    started = datetime.utcnow()
    through = melbourne_today() - timedelta(days=1)
    log.info("DAILY_REFIT start: training on races up to %s (Melbourne)", through)
    ensure_table(engine)
    champion_id, champion = load_champion(engine)
    if champion is None:
        log.info("DAILY_REFIT skipped: no active champion")
        return None
    df, strike_rate_data = load_historical_data()
    X, _y_roi, y_won, sp_values, race_ids, _horse_ids, meeting_dates = build_training_set(df, strike_rate_data)
    X, y, sp, rids = training_frame(X, y_won, sp_values, race_ids, meeting_dates, through)
    X_in, medians = build_inputs(champion, X, sp, rids)
    model = refit(champion, X_in, y, rids)
    copy_stamps(champion, model)
    if medians is not None:
        model._form_analyst_feature_medians = medians.to_dict()
    model._form_analyst_training_date = str(through)
    model._form_analyst_refit_of = champion_id
    checks = check_refit(champion, model, X_in, rids)
    refit_id = save(engine, champion_id, through, model, checks, len(X_in), len(set(rids)))
    log.info("DAILY_REFIT done id=%s champion=%s rows=%s races=%s usable=%s checks=%s seconds=%s",
             refit_id, champion_id, len(X_in), len(set(rids)), checks.get('usable'), checks,
             round((datetime.utcnow() - started).total_seconds()))
    return refit_id


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
    main()
