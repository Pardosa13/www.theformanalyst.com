"""daily_refit: refits the champion's exact recipe on races up to yesterday,
checks it, and live scoring falls back to the weekly champion on any doubt."""
import io
import os
from datetime import date

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import joblib
import numpy as np
import pandas as pd

import backtest
import daily_refit
import ml_predict
from model_classes import MARKET_OFFSET_COL, MarketOffsetClassifier, RaceConditionalLogit


def _data(n_races=500, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for r in range(n_races):
        k = int(rng.integers(6, 11))
        true = rng.dirichlet(np.ones(k) * 2)
        winner = rng.choice(k, p=true)
        for i in range(k):
            rows.append({'race_id': r, 'won': int(i == winner), 'sp': 1 / (true[i] * 1.15),
                         'f1': np.log(true[i]) + rng.normal(0, 1), 'f2': rng.normal(),
                         'date': pd.Timestamp('2026-01-01') + pd.Timedelta(days=r // 8)})
    return pd.DataFrame(rows)


def _champion(df):
    X = backtest._with_market_column(df[['f1', 'f2']], df['sp'].tolist(), df['race_id'].tolist())
    model = RaceConditionalLogit(MarketOffsetClassifier(n_estimators=40))
    backtest._fit_candidate(model, X, df['won'], race_ids=df['race_id'].tolist())
    model._form_analyst_market_blend_alpha = 0.15
    model._form_analyst_uses_market_offset = True
    model._form_analyst_native_missing = True
    return model


def test_job_mode_trains_on_the_training_day_and_refits_otherwise(monkeypatch):
    monkeypatch.delenv('ML_JOB_MODE', raising=False)
    monkeypatch.delenv('ML_TRAINING_WEEKDAY', raising=False)
    assert backtest.job_mode(date(2026, 12, 8)) == 'train'    # a Tuesday
    assert backtest.job_mode(date(2026, 12, 9)) == 'refit'
    monkeypatch.setenv('ML_TRAINING_WEEKDAY', 'wed')
    assert backtest.job_mode(date(2026, 12, 9)) == 'train'
    monkeypatch.setenv('ML_JOB_MODE', 'refit')
    assert backtest.job_mode(date(2026, 12, 9)) == 'refit'


def test_training_frame_stops_at_yesterday_and_drops_undated():
    df = _data(80)
    dates = df['date'].tolist()
    dates[0] = None
    X, y, sp, rids = daily_refit.training_frame(df[['f1', 'f2']], df['won'], df['sp'].tolist(),
                                                df['race_id'].tolist(), dates, date(2026, 1, 5))
    assert len(X) == len(y) == len(sp) == len(rids)
    assert max(rids) == 39          # races dated 1-5 Jan are 0..39
    assert len(X) == int((df['date'] <= '2026-01-05').sum()) - 1


def test_refit_keeps_the_champion_recipe_and_passes_checks():
    df = _data()
    champion = _champion(df.iloc[: len(df) // 2])
    X, y, sp, rids = daily_refit.training_frame(df[['f1', 'f2']], df['won'], df['sp'].tolist(),
                                                df['race_id'].tolist(), df['date'].tolist(), date(2027, 1, 1))
    X_in, medians = daily_refit.build_inputs(champion, X, sp, rids)
    assert list(X_in.columns) == daily_refit.champion_features(champion)
    assert medians is None          # the champion reads gaps natively
    model = daily_refit.copy_stamps(champion, daily_refit.refit(champion, X_in, y, rids))
    assert model is not champion
    assert model._form_analyst_market_blend_alpha == 0.15
    assert model.estimator.n_estimators == 40
    checks = daily_refit.check_refit(champion, model, X_in, rids)
    assert checks['inputs_match'] and checks['probabilities_valid']
    assert checks['usable'] and checks['top_pick_agreement'] >= 0.5


def test_refit_is_marked_unusable_when_its_picks_move_too_far(monkeypatch):
    df = _data()
    champion = _champion(df)
    X, y, sp, rids = daily_refit.training_frame(df[['f1', 'f2']], df['won'], df['sp'].tolist(),
                                                df['race_id'].tolist(), df['date'].tolist(), date(2027, 1, 1))
    X_in, _ = daily_refit.build_inputs(champion, X, sp, rids)
    # Trained on form read backwards: its picks swing away from the champion's.
    flipped = daily_refit.refit(champion, X_in.assign(f1=-X_in['f1']), y, rids)
    checks = daily_refit.check_refit(champion, flipped, X_in, rids)
    assert checks['top_pick_agreement'] < 1.0
    monkeypatch.setattr(daily_refit, 'MIN_TOP_PICK_AGREEMENT', checks['top_pick_agreement'] + 0.01)
    assert not daily_refit.check_refit(champion, flipped, X_in, rids)['usable']


class _Conn:
    def __init__(self, row=None, error=None):
        self.row, self.error = row, error

    def execute(self, *_args, **_kwargs):
        if self.error:
            raise self.error
        return self

    def fetchone(self):
        return self.row


def test_live_scoring_uses_a_good_refit_and_falls_back_otherwise():
    df = _data(200)
    model = _champion(df)
    buf = io.BytesIO()
    joblib.dump(model, buf)
    row = (7, date(2026, 12, 2), buf.getvalue())
    n_inputs = len(daily_refit.champion_features(model))
    loaded = ml_predict._load_daily_refit(_Conn(row), 3, n_inputs)
    assert loaded is not None and loaded._form_analyst_refit_id == 7
    # Wrong input count, no refit, or a database error: the weekly champion.
    assert ml_predict._load_daily_refit(_Conn(row), 3, n_inputs + 1) is None
    assert ml_predict._load_daily_refit(_Conn(None), 3, n_inputs) is None
    assert ml_predict._load_daily_refit(_Conn(error=RuntimeError('no table')), 3, n_inputs) is None


def test_refit_can_be_switched_off(monkeypatch):
    monkeypatch.setenv('ML_USE_DAILY_REFIT', '0')
    assert not ml_predict.daily_refit_enabled()
    monkeypatch.delenv('ML_USE_DAILY_REFIT')
    assert ml_predict.daily_refit_enabled()
