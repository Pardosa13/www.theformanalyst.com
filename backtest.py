"""
backtest.py - Nightly backtesting and ML analysis for The Form Analyst

Runs as a Railway cron job (0 2 * * * = 2am every night)

Three parallel tracks + Grid Search:
  Track A: Random Forest feature importance - which raw horse features predict winners
  Track B: Component ROI analysis - which analyzer.js components help/hurt ROI
  Track C: Score momentum analysis - score trajectory bucketing and overlay %
  Track D: GRID SEARCH (NEW) - trains 1000+ RF models to find optimal hyperparams & feature sets

Results written to DB, viewable at /backtest in the web app.

CHANGELOG - 2026-05-11:
  * Added Track D: Grid search with 1000+ models
  * Grid search tests 4 n_estimators × 4 max_depth × 3 min_samples_leaf × 2 max_features × 4 feature subsets
  * Saves top 10 .pkl models
  * Compares grid search best model vs baseline analyzer.js performance
  * Keeps all existing Tracks A, B, C unchanged

CHANGELOG - 2026-07-21 (data audit + holdout-validated improvements):
  * Repair NULL meeting dates from the 'YYMMDD_Track' meeting_name prefix (185
    manually-uploaded meetings / 1,419 races). Their rows previously sorted as
    NaT into every date-quantile VALIDATION split and walk-forward tail fold,
    and their partial SP coverage (~3.9 priced runners/race, overround 0.74)
    inflated validation ROI for every candidate. Undated rows that cannot be
    repaired are now excluded from Track E entirely.
  * New features from previously unused columns, validated on a 75/25
    chronological holdout (dev walk-forward: lgbm -11.2%%->-6.0%%, catboost
    -14.8%%->-9.1%% mean fold ROI; untouched holdout: xgb -5.3%%->-1.2%%,
    lgbm -7.1%%->-4.7%% ROI, catboost/rf ~flat):
      - races.ratings_json / speed_maps_json (PuntingForm per-runner ratings:
        time/early-time/weight-class ranks, assessed price, predicted settle,
        run style, map/jockey actual-vs-expected)
      - meetings.rail_position
      - csv_data keys: 'form time' (last-start speed m/s), race number, start
        hour, weight type, age/sex restrictions, per-condition records,
        tab number, sectional time prices
      - sire/dam point-in-time win rates (computed strictly from earlier races)
      - strike_rates career/L100 actual-vs-expected + career runs (current
        snapshot only — no dated history exists for these yet)
  * New 'mlp' candidate in the Track E competition (StandardScaler + MLP
    64x32): best dev walk-forward mean ROI (-1.7%% vs -9.1%% catboost) and
    2nd-best untouched-holdout ROI (-3.5%%). Kept OUT of the consensus
    ensemble (only the standalone candidate was validated).
  * Tested and REJECTED on the same holdout methodology (not integrated):
    place/top-3 blending (win-bet ROI worse), importance pruning (single-window
    gain did not replicate across walk-forward folds), segment-specific models
    (0 of 17 tests survived Benjamini-Hochberg at q=0.10).
"""

import os
import sys

# ─────────────────────────────────────────────
# BOOT MARKERS (before anything heavy)
# ─────────────────────────────────────────────
# Railway shows "Starting Container" and then whatever the process writes. If
# this job dies during the numpy/pandas/sklearn import block — an OOM kill on a
# small container, or a broken wheel after a rebuild — it dies BEFORE
# logging.basicConfig() below runs, so a bare `log.info` design prints nothing
# at all and the deploy log stops at "Starting Container" with no clue why.
# These two markers go straight to stderr, unbuffered, so the last line that
# made it tells you exactly how far the process got.
def _boot(msg):
    sys.stderr.write(f"[boot] {msg}\n")
    sys.stderr.flush()


_boot(f"python {sys.version.split()[0]} — backtest.py entered, importing dependencies...")

import copy
import io
import json
import re
import logging
import pickle
import statistics
from datetime import date, datetime, timedelta
from itertools import product
from strike_rate_matching import (
    build_strike_rate_lookup, build_strike_rate_history_lookup,
    get_sr_win_pct, get_sr_win_pct_asof, log_match_stats, normalize_name,
)
from model_classes import (
    MARKET_BLEND_ALPHA_ATTR, MARKET_BLEND_BETA_ATTR, ConsensusRegressor, RaceConditionalLogit,
    MARKET_OFFSET_COL, USES_MARKET_OFFSET_ATTR, LeanLightGBMClassifier, MarketOffsetClassifier, NATIVE_MISSING_ATTR,
    RaceGroupedRanker, fit_benter_blend, model_blend_spec, race_winner_log_loss, set_race_context,
    solve_joint_kelly,
)
from book_quality import SUSPICIOUS_OVERROUND, unusable_race_ids
from point_in_time_rates import fill_point_in_time_rates, race_market_probabilities
from pf_form import (
    PF_FORM_FEATURES, PF_FORM_RELATIVE_COLS, PF_FORM_RELATIVE_LOWER_IS_BETTER,
    empty_pf_form_features, meeting_features as pf_meeting_features, snapshot_usable, tab_key,
)
from track_bias import TRACK_BIAS_FEATURES, empty_track_bias_features, point_in_time_features
from race_shape import RACE_SHAPE_FEATURES, add_race_shape_features
from analyzer_inputs import ANALYZER_FEATURES, NOTES_KEY as AN_NOTES_KEY, POINTS_KEY as AN_POINTS_KEY, SCORE_KEY as AN_SCORE_KEY, add_analyzer_features
from past_runs import (
    PAST_RUN_FEATURES, PAST_RUN_RELATIVE_COLS, PAST_RUN_RELATIVE_LOWER_IS_BETTER,
    empty_past_run_features, horse_key, past_run_features_for_meeting,
)
from market_probability import (
    blend_probabilities_by_race, blend_weights, fair_probabilities, fair_probabilities_by_race,
    summarise_z,
)
from notes_parsing import (
    parse_notes_components, parse_analyzer_score,
    is_scoring_component, NEGATIVE_COMPONENTS,
)

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.orm import sessionmaker

# ML
from collections import Counter, defaultdict
from sklearn.ensemble import RandomForestRegressor, RandomForestClassifier
from sklearn.base import clone
from sklearn.model_selection import TimeSeriesSplit, StratifiedKFold
from sklearn.preprocessing import LabelEncoder, StandardScaler
from sklearn.calibration import CalibratedClassifierCV
from sklearn.metrics import mean_squared_error, log_loss, brier_score_loss
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer
from sklearn.neural_network import MLPClassifier
import joblib
import warnings
warnings.filterwarnings('ignore')

_boot("dependencies imported")

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
# force=True so this configuration wins even if an imported module has already
# touched the root logger: basicConfig is a no-op when the root logger already
# has handlers, and silently losing every log line that way is precisely the
# failure this file must never have.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
log = logging.getLogger(__name__)
log.info("Logging initialised — backtest.py module loaded")

# ─────────────────────────────────────────────
# DB CONNECTION
# ─────────────────────────────────────────────
DATABASE_URL = os.environ.get('DATABASE_URL')
if not DATABASE_URL:
    # Also to stderr: a misconfigured cron service is the one case where the
    # only symptom is an instant, silent exit, so it must be impossible to miss.
    _boot("FATAL: DATABASE_URL not set — exiting immediately")
    log.error("DATABASE_URL not set. Exiting.")
    sys.exit(1)

if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
Session = sessionmaker(bind=engine)


# ─────────────────────────────────────────────
# ENSURE BACKTEST TABLES EXIST
# ─────────────────────────────────────────────
def ensure_tables():
    """Create backtest tables if they don't exist yet."""
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_runs (
                id SERIAL PRIMARY KEY,
                started_at TIMESTAMP DEFAULT NOW(),
                completed_at TIMESTAMP,
                status VARCHAR(20) DEFAULT 'running',
                total_races INTEGER,
                total_horses INTEGER,
                baseline_roi FLOAT,
                baseline_strike_rate FLOAT,
                grid_search_best_roi FLOAT,
                grid_search_best_sr FLOAT,
                grid_search_improvement FLOAT,
                best_model_rank INTEGER,
                notes TEXT,
                jockey_snapshot_coverage_pct FLOAT,
                trainer_snapshot_coverage_pct FLOAT
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_feature_importance (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                feature_name VARCHAR(100),
                importance_score FLOAT,
                importance_rank INTEGER,
                current_analyzer_weight VARCHAR(200),
                recommendation TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_component_analysis (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                component_name VARCHAR(200),
                appearances INTEGER,
                wins INTEGER,
                strike_rate FLOAT,
                roi FLOAT,
                avg_sp FLOAT,
                current_value FLOAT,
                suggested_value FLOAT,
                roi_delta FLOAT,
                verdict VARCHAR(20),
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_momentum_analysis (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                trajectory VARCHAR(20),
                scope VARCHAR(20) DEFAULT 'all_horses',
                appearances INTEGER,
                wins INTEGER,
                strike_rate FLOAT,
                roi FLOAT,
                avg_sp FLOAT,
                avg_slope FLOAT,
                avg_predicted_sp FLOAT,
                overlay_pct FLOAT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_rf_models (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                model_rank INTEGER,
                combined_score FLOAT,
                cv_roi_score FLOAT,
                cv_win_score FLOAT,
                n_features INTEGER,
                features TEXT,
                hyperparams TEXT,
                grid_name VARCHAR(50),
                subset_name VARCHAR(50),
                feature_importance TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_best_model (
                id SERIAL PRIMARY KEY,
                run_date DATE NOT NULL,
                combined_score FLOAT NOT NULL,
                pkl_data BYTEA NOT NULL,
                run_id INTEGER REFERENCES backtest_runs(id),
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW(),
                is_active BOOLEAN DEFAULT FALSE,
                promoted_at TIMESTAMP,
                promotion_reason TEXT,
                validation_roi FLOAT,
                validation_strike_rate FLOAT,
                validation_profit_units FLOAT,
                validation_bets INTEGER,
                validation_drawdown FLOAT,
                validation_longest_losing_streak INTEGER,
                validation_bankroll_growth FLOAT,
                validation_volatility FLOAT,
                model_type VARCHAR(50) DEFAULT 'random_forest',
                model_name VARCHAR(120) DEFAULT 'Random Forest',
                deactivated_at TIMESTAMP,
                retained_until TIMESTAMP,
                model_version VARCHAR(80),
                artifact_filename VARCHAR(255),
                expected_feature_count INTEGER,
                scoring_formula_version VARCHAR(80),
                selection_metrics TEXT
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_model_competition (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                model_type VARCHAR(50),
                model_name VARCHAR(120),
                validation_roi FLOAT,
                validation_profit_units FLOAT,
                validation_strike_rate FLOAT,
                validation_bets INTEGER,
                validation_drawdown FLOAT,
                validation_longest_losing_streak INTEGER,
                validation_bankroll_growth FLOAT,
                validation_volatility FLOAT,
                last_100 TEXT,
                last_250 TEXT,
                last_500 TEXT,
                agreement_summary TEXT,
                log_loss FLOAT,
                brier_score FLOAT,
                calibration TEXT,
                stability TEXT,
                walk_forward TEXT,
                selection_score FLOAT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        for ddl in [
            "ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS jockey_snapshot_coverage_pct FLOAT",
            "ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS trainer_snapshot_coverage_pct FLOAT",
            "ALTER TABLE backtest_best_model DROP CONSTRAINT IF EXISTS backtest_best_model_run_date_key",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT FALSE",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS promoted_at TIMESTAMP",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS promotion_reason TEXT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_roi FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_strike_rate FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_profit_units FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_bets INTEGER",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_drawdown FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_longest_losing_streak INTEGER",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_bankroll_growth FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS validation_volatility FLOAT",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS model_type VARCHAR(50) DEFAULT 'random_forest'",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS model_name VARCHAR(120) DEFAULT 'Random Forest'",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS deactivated_at TIMESTAMP",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS retained_until TIMESTAMP",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS model_version VARCHAR(80)",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS artifact_filename VARCHAR(255)",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS expected_feature_count INTEGER",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS scoring_formula_version VARCHAR(80)",
            "ALTER TABLE backtest_best_model ADD COLUMN IF NOT EXISTS selection_metrics TEXT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS validation_longest_losing_streak INTEGER",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS validation_bankroll_growth FLOAT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS validation_volatility FLOAT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS log_loss FLOAT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS brier_score FLOAT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS calibration TEXT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS stability TEXT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS walk_forward TEXT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS selection_score FLOAT",
            "ALTER TABLE backtest_model_competition ADD COLUMN IF NOT EXISTS kelly_staking TEXT",
        ]:
            conn.execute(text(ddl))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_model_promotions (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                old_champion_id INTEGER,
                new_champion_id INTEGER,
                model_type VARCHAR(50),
                promotion_reason TEXT,
                old_validation_metrics TEXT,
                new_validation_metrics TEXT,
                promoted_at TIMESTAMP DEFAULT NOW()
            )
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_data_repairs (
                repair_key VARCHAR(120) PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT NOW(),
                notes TEXT
            )
        """))

        # Durable, queryable flags for pipeline invariants that must not be
        # silently swallowed by a log line that scrolls off (e.g. an active
        # champion missing walk-forward validation, or a strike-rate match-rate
        # regression). record_pipeline_alert()/resolve_pipeline_alert() below
        # write to this table; an open (resolved_at IS NULL) row for a given
        # alert_key means the condition is still true as of the last check.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS ml_pipeline_alerts (
                id SERIAL PRIMARY KEY,
                alert_key VARCHAR(120) NOT NULL,
                severity VARCHAR(20) NOT NULL DEFAULT 'warning',
                message TEXT,
                run_id INTEGER,
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW(),
                resolved_at TIMESTAMP
            )
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_ml_pipeline_alerts_open
            ON ml_pipeline_alerts (alert_key)
            WHERE resolved_at IS NULL
        """))

        # Per-run jockey/trainer strike-rate match-rate history, so
        # check_match_rate_regression() can compare unmatched-row percentage
        # run over run and flag a regression instead of it only showing up in
        # a log line nobody is watching.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backtest_match_rate_history (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                total_horse_rows_checked INTEGER,
                jockey_unmatched_pct FLOAT,
                trainer_unmatched_pct FLOAT,
                jockey_stats TEXT,
                trainer_stats TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.execute(text("""
            UPDATE backtest_best_model
            SET is_active = TRUE,
                promoted_at = COALESCE(promoted_at, updated_at, created_at, NOW()),
                promotion_reason = COALESCE(promotion_reason, 'Initial champion from existing newest saved model'),
                model_type = COALESCE(model_type, 'random_forest'),
                model_name = COALESCE(model_name, 'Random Forest')
            WHERE id = (
                SELECT id FROM backtest_best_model
                ORDER BY COALESCE(updated_at, created_at) DESC, id DESC
                LIMIT 1
            )
              AND NOT EXISTS (SELECT 1 FROM backtest_best_model WHERE is_active = TRUE)
        """))

        conn.execute(text("""
            UPDATE backtest_best_model
            SET is_active = FALSE
            WHERE is_active = TRUE
              AND id <> (
                SELECT id FROM backtest_best_model
                WHERE is_active = TRUE
                ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
                LIMIT 1
              )
        """))
        repair_key = "restore_champion_52_after_run_107"
        repair_already_applied = conn.execute(text("""
            SELECT 1 FROM backtest_data_repairs WHERE repair_key = :repair_key
        """), {'repair_key': repair_key}).fetchone()
        champion_52_exists = conn.execute(text("""
            SELECT 1 FROM backtest_best_model WHERE id = 52
        """)).fetchone()
        if champion_52_exists and not repair_already_applied:
            conn.execute(text("""
                UPDATE backtest_best_model
                SET is_active = FALSE,
                    deactivated_at = COALESCE(deactivated_at, NOW()),
                    promotion_reason = CASE
                        WHEN id = 53 THEN 'Deactivated by one-time repair: run 107 negative-ROI challenger promotion was invalid'
                        ELSE promotion_reason
                    END,
                    updated_at = NOW()
                WHERE is_active = TRUE OR id = 53
            """))
            conn.execute(text("""
                UPDATE backtest_best_model
                SET is_active = TRUE,
                    promoted_at = COALESCE(promoted_at, NOW()),
                    deactivated_at = NULL,
                    retained_until = NULL,
                    promotion_reason = 'Restored by one-time repair: Champion 52 reactivated after invalid run 107 promotion',
                    updated_at = NOW()
                WHERE id = 52
            """))
            conn.execute(text("""
                INSERT INTO backtest_data_repairs (repair_key, notes)
                VALUES (:repair_key, 'Reactivated Champion 52 and deactivated challenger 53 after run 107 invalid promotion.')
            """), {'repair_key': repair_key})
            log.info("One-time repair applied: Champion 52 restored active and challenger 53 deactivated.")
        elif not champion_52_exists and not repair_already_applied:
            conn.execute(text("""
                INSERT INTO backtest_data_repairs (repair_key, notes)
                VALUES (:repair_key, 'Skipped because Champion 52 no longer exists.')
            """), {'repair_key': repair_key})
            log.info("One-time repair skipped: Champion 52 no longer exists.")

        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_backtest_best_model_active
            ON backtest_best_model (is_active)
            WHERE is_active = TRUE
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS horse_form_scores (
                horse_name VARCHAR(200) PRIMARY KEY,
                score FLOAT NOT NULL,
                updated_at TIMESTAMP DEFAULT NOW()
            )
        """))

        conn.commit()
    log.info("Backtest tables verified.")


def persist_form_scores(final_scores):
    """Overwrite the live opponent-quality-form snapshot.

    Current snapshot only, mirroring strike_rates rather than keeping dated
    history: live scoring only ever needs "where does this horse stand now",
    and the training-side scores are recomputed from full history each night.
    """
    if not final_scores:
        return
    with engine.connect() as conn:
        for name, score in final_scores.items():
            conn.execute(text("""
                INSERT INTO horse_form_scores (horse_name, score, updated_at)
                VALUES (:name, :score, NOW())
                ON CONFLICT (horse_name) DO UPDATE SET score = :score, updated_at = NOW()
            """), {'name': name, 'score': float(score)})
        conn.commit()
    log.info("Persisted %s horse_form_scores rows.", len(final_scores))


def ensure_component_analysis_table():
    """Create the nightly Component Analysis cache table if it doesn't exist yet."""
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS component_analysis_cache (
                id SERIAL PRIMARY KEY,
                run_id INTEGER REFERENCES backtest_runs(id),
                payload JSONB NOT NULL,
                computed_at TIMESTAMP DEFAULT NOW()
            )
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_component_analysis_cache_computed_at
            ON component_analysis_cache (computed_at DESC)
        """))
        conn.commit()
    log.info("component_analysis_cache table verified.")


# ─────────────────────────────────────────────
# STEP 1: LOAD ALL HISTORICAL DATA
# ─────────────────────────────────────────────
def load_historical_data():
    """
    Pull all races that have results recorded.
    Also loads strike rate data for jockey/trainer SR features.
    Returns a DataFrame with one row per horse per race.
    """
    log.info("Loading historical data from DB...")

    query = text("""
        SELECT
            h.id AS horse_id,
            h.race_id,
            h.horse_name,
            h.csv_data,
            h.is_scratched,
            r.finish_position,
            r.sp,
            rc.track_condition,
            rc.distance AS race_distance,
            rc.race_class,
            rc.meeting_id,
            m.date AS meeting_date,
            m.track AS meeting_track,
            m.meeting_name,
            m.rail_position,
            p.score AS analyzer_score,
            p.points_breakdown AS analyzer_points,
            p.notes AS analyzer_notes,
            p.predicted_odds
        FROM horses h
        JOIN races rc ON h.race_id = rc.id
        JOIN meetings m ON rc.meeting_id = m.id
        LEFT JOIN results r ON r.horse_id = h.id
        LEFT JOIN predictions p ON p.horse_id = h.id
        WHERE r.id IS NOT NULL
          AND r.finish_position > 0
          AND h.is_scratched = FALSE
          -- Races whose results only cover some runners (mostly manual
          -- uploads) are not trusted for training or backtests.
          AND rc.results_incomplete IS NOT TRUE
        ORDER BY m.date ASC, rc.id ASC, h.id ASC
    """)

    with engine.connect() as conn:
        result = conn.execute(query)
        rows = result.fetchall()
        columns = result.keys()

    df = pd.DataFrame(rows, columns=columns)
    log.info(f"Loaded {len(df)} horse-race records across {df['race_id'].nunique()} races.")

    df = repair_missing_meeting_dates(df)

    # Ingest fresh PuntingForm strike-rate data before loading jockey/trainer SR features.
    try:
        from puntingform_service import PuntingFormService
        PuntingFormService().ingest_strike_rates(jurisdiction=2)
    except Exception as e:
        log.error(
            "PuntingForm strike-rate ingestion raised before feature loading; continuing backtest: %s",
            e,
            exc_info=True,
        )

    # Load strike rate data for jockey/trainer SR features
    strike_rate_data = load_strike_rate_data()

    # PuntingForm per-runner ratings/speed-map lookups (races.ratings_json /
    # races.speed_maps_json — previously unused columns). Carried inside
    # strike_rate_data so load_historical_data()'s public signature stays
    # (df, strike_rate_data) for existing callers.
    pf_ratings_lookup, pf_speedmaps_lookup, pf_race_ids = load_pf_race_lookups()
    strike_rate_data['pf_ratings'] = pf_ratings_lookup
    strike_rate_data['pf_speedmaps'] = pf_speedmaps_lookup
    strike_rate_data['pf_race_ids'] = pf_race_ids

    # Past runs 2-10 from each meeting's saved form file (pr_* features).
    meeting_ids = df['meeting_id'].dropna().unique().tolist() if 'meeting_id' in df.columns else []
    strike_rate_data['past_runs'] = load_past_run_lookup(meeting_ids)
    strike_rate_data['pf_form'] = load_pf_form_lookup()

    return df, strike_rate_data


def load_pf_form_lookup():
    """{(meeting_id, race_no, tab_no): pf form features} from pf_form_snapshots.

    Only races whose saved copy was captured before the race started are used
    (pf_form.snapshot_usable). Empty until daily_run has saved some meetings;
    the features are then NaN and median-filled.
    """
    lookup = {}
    races_used = races_skipped = 0
    try:
        with engine.connect() as conn:
            starts = {}
            for meeting_id, race_number, start in conn.execute(text(
                "SELECT rc.meeting_id, rc.race_number, rc.start_time_utc FROM races rc "
                "JOIN pf_form_snapshots s ON s.meeting_id = rc.meeting_id"
            )):
                starts[(int(meeting_id), int(race_number))] = start
            result = conn.execute(text(
                "SELECT s.meeting_id, s.captured_at, s.form_json, s.conditions_json, m.date "
                "FROM pf_form_snapshots s JOIN meetings m ON m.id = s.meeting_id"
            ))
            for meeting_id, captured_at, form_json, conditions_json, meeting_date in result:
                try:
                    races = json.loads(form_json) if form_json else {}
                    conditions = json.loads(conditions_json) if conditions_json else None
                except Exception:
                    continue
                for race_no in races:
                    if not snapshot_usable(captured_at, starts.get((int(meeting_id), int(race_no)))):
                        races_skipped += 1
                        continue
                    races_used += 1
                    for tab, feats in pf_meeting_features(races, conditions, meeting_date, race_no).items():
                        lookup[(int(meeting_id), str(int(race_no)), tab)] = tuple(
                            feats[name] for name in PF_FORM_FEATURES)
        log.info("Loaded PF form-feed features: %s races used, %s skipped (saved after the start), "
                 "%s runners.", races_used, races_skipped, len(lookup))
    except Exception as e:
        log.info(f"No PF form-feed snapshots available yet (pf form features will be NaN): {e}")
    return lookup


def load_past_run_lookup(meeting_ids):
    """{(meeting_id, race_no, normalized horse name): pr_* features}.

    Reads meetings.csv_data (the saved PuntingForm form file, one row per
    past run per horse) one meeting at a time so the whole history never sits
    in memory at once.
    """
    lookup = {}
    if not meeting_ids:
        return lookup
    meetings_read = meetings_with_runs = 0
    try:
        with engine.connect() as conn:
            for start in range(0, len(meeting_ids), 50):
                batch = [int(m) for m in meeting_ids[start:start + 50]]
                result = conn.execute(
                    text("SELECT id, csv_data FROM meetings WHERE id IN :ids").bindparams(
                        bindparam('ids', expanding=True)),
                    {'ids': batch},
                )
                for meeting_id, csv_text in result:
                    meetings_read += 1
                    per_horse = past_run_features_for_meeting(csv_text)
                    if per_horse:
                        meetings_with_runs += 1
                    for (race_no, horse), feats in per_horse.items():
                        # Stored as a tuple (PAST_RUN_FEATURES order): ~100k
                        # horses as dicts would cost several times the memory.
                        lookup[(int(meeting_id), race_no, horse)] = tuple(
                            feats[name] for name in PAST_RUN_FEATURES)
        n_runs_at = PAST_RUN_FEATURES.index('pr_n_runs')
        with_runs = sum(1 for f in lookup.values() if (f[n_runs_at] or 0) > 0)
        log.info(
            "Loaded past-run features: %s meetings read, %s with a usable form file, "
            "%s horses, %s with at least one past run.",
            meetings_read, meetings_with_runs, len(lookup), with_runs,
        )
    except Exception as e:
        log.warning(f"Could not load past-run features (pr_* features will be NaN): {e}")
    return lookup


# Manually-uploaded meetings carry their date only in the meeting_name prefix
# ('251128_Mt Gambier' = 2025-11-28) and have meetings.date = NULL. Left
# unrepaired, those rows sort as NaT past every date-quantile cutoff, so they
# all land in the VALIDATION side of Track A/D/E splits and in the newest
# walk-forward folds — and because their SP coverage is fragmentary (~3.9
# priced runners per race, overround ~0.74), "betting" them fabricates profit
# and inflates every candidate's validation ROI.
_MEETING_NAME_DATE_RE = re.compile(r'^(\d{6})_')


def _meeting_date_from_name(meeting_name):
    m = _MEETING_NAME_DATE_RE.match(str(meeting_name or ''))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), '%y%m%d').date()
    except ValueError:
        return None


def _meeting_track_from_name(meeting_name):
    """Extract the track name from the meeting_name 'YYMMDD_Track' prefix
    (e.g. '251128_Mt Gambier' -> 'Mt Gambier'). meetings.track is empty for
    every row in the database, so this is the only reliable source for track
    name — mirrors _meeting_date_from_name's approach for the date half of
    the same string.
    """
    m = _MEETING_NAME_DATE_RE.match(str(meeting_name or ''))
    if not m:
        return None
    track = str(meeting_name or '')[m.end():].strip()
    return track or None


def repair_missing_meeting_dates(df):
    """Fill NULL meeting_date values from the meeting_name 'YYMMDD_' prefix."""
    if 'meeting_date' not in df.columns or df.empty:
        return df
    missing = df['meeting_date'].isna()
    if not missing.any():
        return df
    if 'meeting_name' in df.columns:
        repaired = df.loc[missing, 'meeting_name'].map(_meeting_date_from_name)
        # A typed (datetime64/arrow-string) column can reject date objects;
        # downstream consumers all coerce via pd.to_datetime anyway.
        if df['meeting_date'].dtype != object:
            df['meeting_date'] = df['meeting_date'].astype(object)
        df.loc[missing, 'meeting_date'] = repaired
    still_missing = int(df['meeting_date'].isna().sum())
    log.info(
        "Meeting-date repair: %s rows had NULL meeting_date; %s repaired from "
        "meeting_name prefix, %s still undated (undated rows are excluded from "
        "the Track E competition).",
        int(missing.sum()), int(missing.sum()) - still_missing, still_missing,
    )
    return df


def load_pf_race_lookups():
    """Parse races.ratings_json and races.speed_maps_json into per-runner
    lookups keyed by (PuntingForm raceId, tabNo).

    The raceId for a runner must come from the race it is running in TODAY,
    returned third as {(meeting_id, race_number): raceId}. csv_data's 'race id' column is NOT
    usable for this: in the form file it is the id of each row's past run, so
    on the latest-run row a horse carries its LAST START's race id. Keying on
    it meant training matched other runners from that old race and live
    scoring matched nothing.

    ratings_json: weight-class/time/early-time/last-N ranks+prices, predicted
    settle position, run style, pfai score/price/rank per runner.
    speed_maps_json: assessed price, speed/settle map position, map & jockey
    actual-vs-expected, rated run style per runner.
    (races.sectionals_json is a byte-identical duplicate of ratings_json in
    every race that has both, so it is deliberately not parsed.)
    """
    ratings_lookup = {}
    speedmaps_lookup = {}
    race_ids = {}
    try:
        with engine.connect() as conn:
            result = conn.execute(text(
                "SELECT meeting_id, race_number, ratings_json, speed_maps_json FROM races "
                "WHERE ratings_json IS NOT NULL OR speed_maps_json IS NOT NULL"
            ))
            for meeting_id, race_number, ratings_blob, speedmaps_blob in result:
                r_lookup, s_lookup, pf_race_id = parse_pf_race_blobs(
                    ratings_blob, speedmaps_blob, race_number=race_number)
                ratings_lookup.update(r_lookup)
                speedmaps_lookup.update(s_lookup)
                if pf_race_id is not None and meeting_id is not None and race_number is not None:
                    race_ids[(int(meeting_id), int(race_number))] = pf_race_id
        log.info(
            "Loaded PuntingForm race lookups: %s ratings entries, %s speed-map entries, %s races.",
            len(ratings_lookup), len(speedmaps_lookup), len(race_ids),
        )
    except Exception as e:
        log.warning(f"Could not load PuntingForm race lookups (pf_* features will be NaN): {e}")
    return ratings_lookup, speedmaps_lookup, race_ids


PF_LOOKUP_VERSION = 3


def parse_pf_race_blobs(ratings_blob, speedmaps_blob, race_number=None):
    """One race's ratings_json/speed_maps_json -> (ratings, speedmaps, raceId).

    ratings_json holds the WHOLE meeting's ratings (app.py stores the same
    meeting blob on every race), so the race's PuntingForm raceId must be
    picked by raceNo, never taken from the blob's first item: that is race
    1's id, and keying on it gave every later race race 1's runners.
    speed_maps_json is fetched per race, so its raceId is right on its own.
    Pass race_number; without it the raceId is only trusted from the speed map.

    Shared with ml_predict so training and live parse identically.
    """
    ratings_lookup, speedmaps_lookup = {}, {}
    ratings_race_id, speedmap_race_id = None, None
    try:
        race_no = int(float(race_number)) if race_number is not None else None
    except (TypeError, ValueError):
        race_no = None
    try:
        d = ratings_blob
        while isinstance(d, str):
            d = json.loads(d)
        for item in ((d or {}).get('payLoad') or []):
            ratings_lookup[(item.get('raceId'), item.get('tabNo'))] = item
            if ratings_race_id is None and race_no is not None:
                try:
                    if int(item.get('raceNo')) == race_no:
                        ratings_race_id = item.get('raceId')
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    try:
        d = speedmaps_blob
        while isinstance(d, str):
            d = json.loads(d)
        for race in ((d or {}).get('payLoad') or []):
            rid = race.get('raceId')
            try:
                matches = race_no is None or race.get('raceNo') is None or int(race.get('raceNo')) == race_no
            except (TypeError, ValueError):
                matches = False
            if matches and speedmap_race_id is None:
                speedmap_race_id = rid
            for item in (race.get('items') or []):
                speedmaps_lookup[(rid, item.get('tabNo'))] = item
    except Exception:
        pass
    race_id = ratings_race_id if ratings_race_id is not None else speedmap_race_id
    return ratings_lookup, speedmaps_lookup, race_id


def load_strike_rate_data():
    """
    Load the most recent jockey and trainer strike rate data from the DB, plus
    the dated snapshot history used for point-in-time training features.

    Returns dict: {
        'jockeys': {...current snapshot lookup, used for LIVE scoring...},
        'trainers': {...current snapshot lookup...},
        'jockeys_history': {...dated snapshot lookup, used for TRAINING...},
        'trainers_history': {...dated snapshot lookup...},
    }
    """
    log.info("Loading strike rate data...")
    sr_data = {'jockeys': {}, 'trainers': {}, 'jockeys_history': {}, 'trainers_history': {},
               'jockeys_extra': {}, 'trainers_extra': {}}

    try:
        with engine.connect() as conn:
            try:
                result = conn.execute(text("""
                    SELECT name, l100_wins, l100_runs
                    FROM strike_rates
                    WHERE type = 'jockey'
                    ORDER BY updated_at DESC
                """))
                rows = result.fetchall()
                sr_data['jockeys'] = build_strike_rate_lookup(rows)
                log.info(f"Loaded {len(rows)} jockey SR records.")
            except Exception:
                log.warning("No strike_rates table or jockey data — jockey_sr feature will be 0.")

            try:
                result = conn.execute(text("""
                    SELECT name, l100_wins, l100_runs
                    FROM strike_rates
                    WHERE type = 'trainer'
                    ORDER BY updated_at DESC
                """))
                rows = result.fetchall()
                sr_data['trainers'] = build_strike_rate_lookup(rows)
                log.info(f"Loaded {len(rows)} trainer SR records.")
            except Exception:
                log.warning("No strike_rates table or trainer data — trainer_sr feature will be 0.")

            # Point-in-time history for TRAINING only (live scoring correctly
            # keeps using the current snapshot above — a live race genuinely
            # wants "today's" jockey form). Applying today's snapshot to every
            # historical training row instead leaks each jockey/trainer's
            # future form into races run long before that form existed. This
            # table only starts accumulating snapshots once this fix ships, so
            # coverage grows over time rather than being retroactive.
            try:
                result = conn.execute(text("""
                    SELECT name, l100_wins, l100_runs, snapshot_date
                    FROM strike_rate_snapshots
                    WHERE type = 'jockey'
                    ORDER BY snapshot_date ASC
                """))
                rows = result.fetchall()
                sr_data['jockeys_history'] = build_strike_rate_history_lookup(rows)
                log.info(f"Loaded {len(rows)} dated jockey SR snapshot rows for point-in-time training.")
            except Exception:
                log.warning("No strike_rate_snapshots table or jockey history yet — jockey_sr will use the current snapshot for training too, until history accumulates.")

            try:
                result = conn.execute(text("""
                    SELECT name, l100_wins, l100_runs, snapshot_date
                    FROM strike_rate_snapshots
                    WHERE type = 'trainer'
                    ORDER BY snapshot_date ASC
                """))
                rows = result.fetchall()
                sr_data['trainers_history'] = build_strike_rate_history_lookup(rows)
                log.info(f"Loaded {len(rows)} dated trainer SR snapshot rows for point-in-time training.")
            except Exception:
                log.warning("No strike_rate_snapshots table or trainer history yet — trainer_sr will use the current snapshot for training too, until history accumulates.")

            # Career/L100 actual-vs-expected ratios and career run counts:
            # today's numbers only. Live scoring uses them as they are;
            # build_training_set replaces them on every training row with
            # values as they stood before that race (point_in_time_rates).
            # career_wins / career_expected_wins let build_training_set take
            # later runs back out of today's career totals (point_in_time_rates).
            for sr_type, key in (('jockey', 'jockeys_extra'), ('trainer', 'trainers_extra')):
                try:
                    result = conn.execute(text("""
                        SELECT name, career_actual_to_expected, last100_actual_to_expected, career_runs,
                               career_wins, career_expected_wins
                        FROM strike_rates
                        WHERE type = :sr_type
                        ORDER BY updated_at DESC
                    """), {'sr_type': sr_type})
                    lookup = {}
                    for name, career_a2e, l100_a2e, career_runs, career_wins, career_expected in result.fetchall():
                        norm = normalize_name(str(name or ''))
                        if norm and norm not in lookup:
                            lookup[norm] = {
                                'career_a2e': career_a2e, 'l100_a2e': l100_a2e,
                                'career_runs': career_runs, 'career_wins': career_wins,
                                'career_expected_wins': career_expected,
                            }
                    sr_data[key] = lookup
                    log.info(f"Loaded {len(lookup)} {sr_type} A2E/career extra records.")
                except Exception:
                    log.warning(f"No {sr_type} A2E extras in strike_rates — those features will be NaN.")

    except Exception as e:
        log.warning(f"Could not load strike rate data: {e}")

    return sr_data


# ─────────────────────────────────────────────
# STEP 2: EXTRACT FEATURES FROM CSV_DATA
# ─────────────────────────────────────────────
def parse_record(record_str):
    """Parse a record string like '10:2-1-1' into (runs, wins, seconds, thirds)."""
    if not record_str or not isinstance(record_str, str):
        return 0, 0, 0, 0
    record_str = str(record_str).strip().replace(' ', '')
    match = re.match(r'(\d+):(\d+)-(\d+)-(\d+)', record_str)
    if match:
        runs, wins, seconds, thirds = [int(x) for x in match.groups()]
        return runs, wins, seconds, thirds
    return 0, 0, 0, 0


def win_rate(record_str):
    runs, wins, _, _ = parse_record(record_str)
    return wins / runs if runs > 0 else 0.0


def podium_rate(record_str):
    runs, wins, seconds, thirds = parse_record(record_str)
    return (wins + seconds + thirds) / runs if runs > 0 else 0.0


def parse_last10(last10_str):
    """Extract features from last10 string like '1213x4521'."""
    if not last10_str:
        return {}
    s = str(last10_str).strip()
    runs = [c for c in s if c.lower() != 'x' and c.isdigit()]
    if not runs:
        return {
            'l10_runs': 0, 'l10_wins': 0, 'l10_win_rate': 0,
            'l10_places': 0, 'l10_place_rate': 0, 'l5_win_rate': 0,
            'l5_place_rate': 0, 'is_first_up': 0, 'is_second_up': 0,
            'last_position': 9, 'form_trend': 0
        }

    runs_list = [int(c) for c in runs]
    last5 = runs_list[-5:] if len(runs_list) >= 5 else runs_list
    last10 = runs_list[-10:] if len(runs_list) >= 10 else runs_list

    l10_wins = sum(1 for x in last10 if x == 1)
    l10_places = sum(1 for x in last10 if x in [1, 2, 3])
    l5_wins = sum(1 for x in last5 if x == 1)
    l5_places = sum(1 for x in last5 if x in [1, 2, 3])

    if len(runs_list) >= 4:
        mid = len(runs_list) // 2
        early_wr = sum(1 for x in runs_list[:mid] if x == 1) / mid
        recent_wr = sum(1 for x in runs_list[mid:] if x == 1) / (len(runs_list) - mid)
        trend = recent_wr - early_wr
    else:
        trend = 0.0

    is_first_up = 1 if s.lower().endswith('x') else 0
    is_second_up = 0
    if len(s) >= 2 and s[-2].lower() == 'x' and s[-1].isdigit():
        is_second_up = 1

    last_pos = runs_list[-1] if runs_list else 9

    return {
        'l10_runs': len(last10),
        'l10_wins': l10_wins,
        'l10_win_rate': l10_wins / len(last10) if last10 else 0,
        'l10_places': l10_places,
        'l10_place_rate': l10_places / len(last10) if last10 else 0,
        'l5_win_rate': l5_wins / len(last5) if last5 else 0,
        'l5_place_rate': l5_places / len(last5) if last5 else 0,
        'is_first_up': is_first_up,
        'is_second_up': is_second_up,
        'last_position': last_pos,
        'form_trend': trend,
    }


def parse_date_str(date_str):
    """Parse a date string in various formats. Returns datetime or None."""
    if not date_str:
        return None
    for fmt in ['%d/%m/%Y %H:%M:%S', '%d/%m/%Y', '%d/%m/%y', '%Y-%m-%d']:
        try:
            return datetime.strptime(str(date_str).split(' ')[0], fmt.split(' ')[0])
        except Exception:
            continue
    return None


def days_since_run(meeting_date_str, form_date_str):
    """Calculate days between race date and last run date."""
    try:
        race_date = parse_date_str(meeting_date_str)
        last_date = parse_date_str(form_date_str)
        if race_date and last_date:
            return (race_date - last_date).days
    except Exception:
        pass
    return -1


def calculate_class_score(class_string, prize_string):
    """
    Mirror of analyzer.js calculateClassScore — maps class/prize to 0-130 scale.
    Used to compute class_change feature.
    """
    if not class_string:
        return 50.0

    s = str(class_string).strip()

    gm = re.search(r'Group\s*([123])', s, re.IGNORECASE)
    if gm:
        level = int(gm.group(1))
        return {1: 130, 2: 122, 3: 115}.get(level, 100)

    if re.search(r'Listed', s, re.IGNORECASE):
        return 108.0

    bm = re.search(r'(?:Benchmark|Bench\.?|BM)\s*(\d+)', s, re.IGNORECASE)
    if bm:
        return min(100, max(1, int(bm.group(1))))

    cm = re.search(r'(?:Class|Cls)\s*(\d+)', s, re.IGNORECASE)
    if cm:
        fallback = {1: 40, 2: 55, 3: 65, 4: 75, 5: 85, 6: 92}
        return fallback.get(int(cm.group(1)), 60)

    if re.search(r'Maiden|Mdn', s, re.IGNORECASE):
        return 50.0

    if prize_string:
        pm = re.search(r'1st\s+\$([0-9,]+)', str(prize_string), re.IGNORECASE)
        if pm:
            prize = int(pm.group(1).replace(',', ''))
            if prize >= 100000: return 100.0
            if prize >= 60000:  return 88.0
            if prize >= 35000:  return 72.0
            if prize >= 18000:  return 56.0
            if prize >= 8000:   return 40.0
            return 32.0

    return 50.0




# ── Helpers for the 2026-07 audit features (unused-column extraction) ────────
# PuntingForm uses 900/25 as "no data" sentinels for prices/ranks.
PF_SENTINEL_PRICE = 900.0
PF_SENTINEL_RANK = 25.0
# runStyle strings in ratings_json, mapped front-runner-high like the existing
# running_position feature ('ldr' leader ... 'bm' backmarker).
PF_RUN_STYLE_MAP = {'ldr': 5.0, 'ld': 5.0, 'onp': 4.0, 'mid': 3.0, 'off': 2.0, 'bm': 1.0}


def _pf_price(value):
    """PuntingForm price, or NaN for the 900 'no data' sentinel/invalid."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return np.nan
    return np.nan if (v <= 0 or v >= PF_SENTINEL_PRICE) else v


def _pf_rank(value):
    """PuntingForm rank, or NaN for the 25 'no data' sentinel/invalid."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return np.nan
    return np.nan if (v <= 0 or v >= PF_SENTINEL_RANK) else v


def parse_form_time_seconds(value):
    """Parse a race time like '01:23.45' into seconds. None when unusable."""
    if not value:
        return None
    m = re.match(r'(\d+):(\d+(?:\.\d+)?)', str(value).strip())
    if not m:
        return None
    seconds = int(m.group(1)) * 60 + float(m.group(2))
    return seconds if seconds > 10 else None


def extract_features(row, jockey_sr_lookup=None, trainer_sr_lookup=None,
                      jockey_sr_history=None, trainer_sr_history=None, as_of_date=None,
                      pf_ratings_lookup=None, pf_speedmaps_lookup=None,
                      jockey_extra_lookup=None, trainer_extra_lookup=None,
                      past_run_lookup=None, pf_race_ids=None, pf_form_lookup=None):
    """
    Extract ML features from a horse's csv_data dict.
    Returns (features, jockey_used_dated_snapshot, trainer_used_dated_snapshot).
    features is a flat dict of ~45 features covering everything scored in
    analyzer.js, plus the 2026-07 audit features from previously unused columns
    (those default to NaN — not 0 — when their source is missing; every
    training track imputes NaNs with its own training-split median and
    persists that median on the model artifact, so live scoring fills them
    consistently).

    jockey_sr_history/trainer_sr_history + as_of_date (optional): when supplied,
    jockey_sr/trainer_sr are looked up as they stood on as_of_date (point-in-time)
    instead of the current snapshot in jockey_sr_lookup/trainer_sr_lookup, to
    avoid leaking a jockey/trainer's future form into older training rows. Falls
    back to the current snapshot when no dated entry exists yet for that
    name/date; build_training_set then replaces that fallback (and the A2E /
    career extras) with values rebuilt from earlier results only, so no
    training row keeps today's figure (see point_in_time_rates.py).

    jockey_used_dated_snapshot/trainer_used_dated_snapshot: whether that
    fallback happened for this row, so callers (build_training_set) can report
    what fraction of rows that actually made it into training got a real dated
    snapshot vs fell back to the current one — see log_match_stats-style
    coverage logging.
    """
    cd = row.get('csv_data') or {}
    if isinstance(cd, str):
        try:
            cd = json.loads(cd)
        except Exception:
            cd = {}

    features = {}

    # ── Basic horse attributes ──
    try:
        features['horse_age'] = float(cd.get('horse age', 0) or 0)
    except Exception:
        features['horse_age'] = 0.0

    sex_map = {'Gelding': 0, 'Mare': 1, 'Horse': 2, 'Colt': 3, 'Filly': 4, 'Rig': 0}
    features['horse_sex'] = sex_map.get(str(cd.get('horse sex', '')).strip(), 0)

    try:
        features['horse_weight'] = float(cd.get('horse weight', 57) or 57)
    except Exception:
        features['horse_weight'] = 57.0

    try:
        features['horse_claim'] = float(cd.get('horse claim', 0) or 0)
    except Exception:
        features['horse_claim'] = 0.0

    try:
        last_weight = float(cd.get('form weight', 0) or 0)
        curr_weight = features['horse_weight']
        if last_weight >= 49 and last_weight <= 65 and curr_weight >= 49:
            features['weight_change'] = curr_weight - last_weight
        else:
            features['weight_change'] = 0.0
    except Exception:
        features['weight_change'] = 0.0

    features['weight_vs_avg'] = 0.0  # placeholder, filled in build_training_set

    # ── Race context ──
    try:
        features['distance'] = float(str(cd.get('distance', 1400) or 1400).replace('m', ''))
    except Exception:
        features['distance'] = 1400.0

    condition_map = {'good': 0, 'soft': 1, 'heavy': 2, 'firm': 3, 'synthetic': 4}
    track_cond = str(row.get('track_condition', '') or '').lower().strip()
    for k in condition_map:
        if k in track_cond:
            features['track_condition'] = condition_map[k]
            break
    else:
        features['track_condition'] = 0

    # ── Career record ──
    features['career_win_rate'] = win_rate(cd.get('horse record', ''))
    features['career_podium_rate'] = podium_rate(cd.get('horse record', ''))
    try:
        career_runs_val, _, _, _ = parse_record(cd.get('horse record', ''))
        features['career_runs'] = float(career_runs_val)
    except Exception:
        features['career_runs'] = 0.0

    # ── Specialist records ──
    features['distance_win_rate'] = win_rate(cd.get('horse record distance', ''))
    features['track_win_rate'] = win_rate(cd.get('horse record track', ''))
    features['track_distance_win_rate'] = win_rate(cd.get('horse record track distance', ''))
    cond_key = track_cond.split()[0] if track_cond else 'good'
    features['condition_win_rate'] = win_rate(cd.get(f'horse record {cond_key}', ''))
    features['first_up_win_rate'] = win_rate(cd.get('horse record first up', ''))
    features['second_up_win_rate'] = win_rate(cd.get('horse record second up', ''))

    # ── Last 10 runs features ──
    l10_features = parse_last10(cd.get('horse last10', ''))
    features.update(l10_features)

    # ── Last start ──
    try:
        features['last_position'] = float(cd.get('form position', 5) or 5)
    except Exception:
        features['last_position'] = 5.0

    try:
        features['last_margin'] = float(cd.get('form margin', 10) or 10)
    except Exception:
        features['last_margin'] = 10.0

    try:
        features['last_sp'] = float(cd.get('form price', 10) or 10)
    except Exception:
        features['last_sp'] = 10.0

    # ── Distance change ──
    try:
        last_dist = float(cd.get('form distance', 0) or 0)
        curr_dist = features['distance']
        features['distance_change'] = curr_dist - last_dist if last_dist > 0 else 0.0
    except Exception:
        features['distance_change'] = 0.0

    # ── Class change ──
    try:
        today_class = calculate_class_score(
            cd.get('class restrictions', ''),
            cd.get('race prizemoney', '')
        )
        last_class = calculate_class_score(
            cd.get('form class', ''),
            cd.get('prizemoney', '')
        )
        features['class_change'] = today_class - last_class
    except Exception:
        features['class_change'] = 0.0

    # ── Days since last run ──
    features['days_since_run'] = float(days_since_run(
        cd.get('meeting date', ''),
        cd.get('form meeting date', '')
    ))

    # ── Market / PFAI ──
    try:
        features['pfai_score'] = float(cd.get('pfaiscore', 0) or cd.get('pfaiScore', 0) or 0)
    except Exception:
        features['pfai_score'] = 0.0

    # ── Sectionals ──
    try:
        features['last200_rank'] = float(cd.get('last200timerank', cd.get('last200TimeRank', 99)) or 99)
    except Exception:
        features['last200_rank'] = 99.0

    try:
        features['last400_rank'] = float(cd.get('last400timerank', cd.get('last400TimeRank', 99)) or 99)
    except Exception:
        features['last400_rank'] = 99.0

    try:
        features['last600_rank'] = float(cd.get('last600timerank', cd.get('last600TimeRank', 99)) or 99)
    except Exception:
        features['last600_rank'] = 99.0

    # ── Country ──
    country = str(cd.get('country', 'AUS') or 'AUS').strip().upper()
    country_score_map = {
        'AUS': 0, 'NZ': -1, 'IRE': -0.5, 'GB': 1, 'FR': -2, 'JPN': -2, 'GER': -2, 'USA': 0,
    }
    features['country_score'] = float(country_score_map.get(country, -0.5))
    features['is_aus_bred'] = 1.0 if country == 'AUS' else 0.0

    # ── Running position ──
    pos_map = {'LEADER': 3, 'ONPACE': 2, 'MIDFIELD': 1, 'BACKMARKER': 0}
    run_pos = str(cd.get('runningposition', cd.get('runningPosition', '')) or '').upper().strip()
    features['running_position'] = float(pos_map.get(run_pos, 1))

    # ── Running position × distance-context ──
    dist = features['distance']
    is_sprint  = dist <= 1200
    is_mile    = 1300 <= dist <= 1700
    is_middle  = 1800 <= dist <= 2200
    is_staying = dist > 2200

    features['leader_sprint']      = 1.0 if (run_pos == 'LEADER'     and is_sprint)  else 0.0
    features['leader_mile']        = 1.0 if (run_pos == 'LEADER'     and is_mile)    else 0.0
    features['leader_middle']      = 1.0 if (run_pos == 'LEADER'     and is_middle)  else 0.0
    features['leader_staying']     = 1.0 if (run_pos == 'LEADER'     and is_staying) else 0.0
    features['onpace_sprint']      = 1.0 if (run_pos == 'ONPACE'     and is_sprint)  else 0.0
    features['onpace_mile']        = 1.0 if (run_pos == 'ONPACE'     and is_mile)    else 0.0
    features['backmarker_sprint']  = 1.0 if (run_pos == 'BACKMARKER' and is_sprint)  else 0.0
    features['backmarker_staying'] = 1.0 if (run_pos == 'BACKMARKER' and is_staying) else 0.0

    # ── Jockey & Trainer L100 SR ──
    # Point-in-time lookup when history + a race date are available (training);
    # -1.0 means "no dated snapshot exists yet for this name/date" rather than
    # "unknown jockey", so fall back to the current snapshot in that case only
    # — this keeps behaviour unchanged for rows the snapshot history doesn't
    # cover yet (i.e. all pre-fix history) while point-in-time data phases in.
    jockey_name = str(cd.get('horse jockey', '') or '').strip()
    features['jockey_sr'] = -1.0
    if jockey_sr_history and as_of_date:
        features['jockey_sr'] = get_sr_win_pct_asof(jockey_name, jockey_sr_history, as_of_date)
    jockey_used_dated_snapshot = features['jockey_sr'] != -1.0
    if not jockey_used_dated_snapshot:
        features['jockey_sr'] = get_sr_win_pct(jockey_name, jockey_sr_lookup or {})

    trainer_name = str(cd.get('horse trainer', '') or '').strip()
    features['trainer_sr'] = -1.0
    if trainer_sr_history and as_of_date:
        features['trainer_sr'] = get_sr_win_pct_asof(trainer_name, trainer_sr_history, as_of_date)
    trainer_used_dated_snapshot = features['trainer_sr'] != -1.0
    if not trainer_used_dated_snapshot:
        features['trainer_sr'] = get_sr_win_pct(trainer_name, trainer_sr_lookup or {})

    # ── Barrier (gate draw) ──
    try:
        features['horse_barrier'] = float(cd.get('horse barrier', 0) or 0)
    except Exception:
        features['horse_barrier'] = 0.0

    try:
        features['form_barrier'] = float(cd.get('form barrier', 0) or 0)
    except Exception:
        features['form_barrier'] = 0.0

    try:
        b_curr = features['horse_barrier']
        b_last = features['form_barrier']
        features['barrier_change'] = (b_curr - b_last) if (b_curr > 0 and b_last > 0) else 0.0
    except Exception:
        features['barrier_change'] = 0.0

    # ── Career prize money ──
    try:
        prize = float(str(cd.get('horse prize money', 0) or 0).replace(',', '').replace('$', ''))
        features['horse_career_prize'] = float(np.log1p(prize))
    except Exception:
        features['horse_career_prize'] = 0.0

    try:
        pwon = float(str(cd.get('prizemoney won', 0) or 0).replace(',', '').replace('$', ''))
        features['prizemoney_won'] = float(np.log1p(pwon))
    except Exception:
        features['prizemoney_won'] = 0.0

    # ── Last start track condition ──
    form_cond = str(cd.get('form track condition', '') or '').lower().strip()
    for k, v in condition_map.items():
        if k in form_cond:
            features['form_track_condition'] = float(v)
            break
    else:
        features['form_track_condition'] = features['track_condition']  # assume same if unknown

    features['track_condition_change'] = features['track_condition'] - features['form_track_condition']

    # ── Field size last start ──
    try:
        features['form_field_size'] = float(cd.get('form other runners', 0) or 0)
    except Exception:
        features['form_field_size'] = 0.0

    # ── Jockey continuity (same rider as last start) ──
    form_jockey = str(cd.get('form jockey', '') or '').strip().lower()
    features['same_jockey'] = 1.0 if (form_jockey and form_jockey == jockey_name.lower()) else 0.0

    # ── Same track as last start ──
    today_track = str(cd.get('track', '') or '').strip().lower()
    form_track  = str(cd.get('form track', '') or '').strip().lower()
    features['same_track'] = 1.0 if (today_track and today_track == form_track) else 0.0

    # ── Apprentice/claim allowed ──
    # NOTE (2026-07 audit): the real values are 'Apprentices Can Claim' /
    # 'Apprentices Cannot Claim' etc., so this check never matches and the
    # feature is constant 0. A corrected parser was tested on the dev
    # walk-forward and did NOT hold up (lgbm +3.3pp / catboost -5.1pp mean
    # fold ROI — inconsistent), so the behaviour is deliberately left
    # unchanged to preserve the live feature contract.
    can_claim_raw = str(cd.get('jockeys can claim', '') or '').strip().lower()
    features['jockeys_can_claim'] = 1.0 if can_claim_raw in ('yes', 'true', '1', 'y') else 0.0

    # ═══ 2026-07 audit features from previously unused columns ═══
    # (holdout-validated as a set; see module CHANGELOG)

    # ── Last-start speed from unused 'form time' + 'form distance' ──
    form_seconds = parse_form_time_seconds(cd.get('form time'))
    try:
        form_dist = float(cd.get('form distance', 0) or 0)
    except Exception:
        form_dist = 0.0
    features['form_speed_mps'] = np.nan
    if form_seconds and 400 <= form_dist <= 4000:
        metres_per_second = form_dist / form_seconds
        if 12 <= metres_per_second <= 22:
            features['form_speed_mps'] = metres_per_second

    # ── Race-card context (race number, start hour, weight type) ──
    try:
        features['race_number'] = float(cd.get('race number') or np.nan)
    except Exception:
        features['race_number'] = np.nan
    start_time_match = re.search(r'(\d{1,2}):(\d{2})', str(cd.get('start time') or ''))
    features['start_hour'] = (
        float(start_time_match.group(1)) + float(start_time_match.group(2)) / 60.0
        if start_time_match else np.nan
    )
    features['is_handicap'] = 1.0 if 'handicap' in str(cd.get('weight type', '')).lower() else 0.0

    # ── Race restrictions (age/sex) ──
    age_restriction = str(cd.get('age restrictions') or '')
    age_match = re.match(r'(\d+)', age_restriction)
    features['race_min_age'] = float(age_match.group(1)) if age_match else np.nan
    features['race_age_open'] = 1.0 if '+' in age_restriction else 0.0
    sex_restriction = str(cd.get('sex restrictions') or '').strip().lower()
    features['race_sex_restricted'] = 1.0 if sex_restriction and sex_restriction not in ('no', 'none', 'nan') else 0.0

    # ── Per-condition records regardless of today's condition ──
    for cond_name in ('good', 'soft', 'heavy'):
        features[f'rec_{cond_name}_win_rate'] = win_rate(cd.get(f'horse record {cond_name}', ''))
    soft_runs, _, _, _ = parse_record(cd.get('horse record soft', ''))
    heavy_runs, _, _, _ = parse_record(cd.get('horse record heavy', ''))
    features['wet_track_runs'] = float(soft_runs + heavy_runs)

    # ── Tab number ──
    try:
        features['tab_number'] = float(cd.get('horse number') or np.nan)
    except Exception:
        features['tab_number'] = np.nan

    # ── Rail position (meetings.rail_position, previously unused) ──
    try:
        rail = row.get('rail_position')
        features['rail_position'] = float(rail) if rail is not None else np.nan
    except Exception:
        features['rail_position'] = np.nan

    # ── Sectional time PRICES (ranks were already used; prices were not) ──
    for n in (200, 400, 600):
        features[f'last{n}_price'] = _pf_price(cd.get(f'last{n}timeprice', cd.get(f'last{n}TimePrice')))

    # ── PuntingForm ratings_json per-runner features ──
    # Today's PuntingForm race id comes from the race row (pf_race_ids), never
    # from csv_data's 'race id' — that is the horse's last-start race.
    pf_race_id = None
    tab_no = None
    try:
        tab_no = int(cd.get('horse number'))
        pf_race_id = (pf_race_ids or {}).get((int(row.get('meeting_id')), int(float(cd.get('race number')))))
    except Exception:
        pass
    rating = (pf_ratings_lookup or {}).get((pf_race_id, tab_no)) if pf_race_id else None
    if rating:
        features['pf_time_rank'] = _pf_rank(rating.get('timeRank'))
        features['pf_time_price'] = _pf_price(rating.get('timePrice'))
        features['pf_early_time_rank'] = _pf_rank(rating.get('earlyTimeRank'))
        features['pf_weight_class_rank'] = _pf_rank(rating.get('weightClassRank'))
        features['pf_adj_weight_class_rank'] = _pf_rank(rating.get('timeAdjustedWeightClassRank'))
        features['pf_class_change'] = float(rating.get('classChange') or 0)
        predicted_settle = rating.get('predictedSettlePostion')
        features['pf_predicted_settle'] = float(predicted_settle) if predicted_settle not in (None, 0, 25) else np.nan
        avg_settle = rating.get('averageHistoricalSettlePosition')
        features['pf_avg_hist_settle'] = float(avg_settle) if avg_settle not in (None, 0, 101) else np.nan
        features['pf_run_style'] = PF_RUN_STYLE_MAP.get(str(rating.get('runStyle') or '').strip().lower(), np.nan)
        features['pf_is_reliable'] = 1.0 if rating.get('isReliable') else 0.0
        features['pfai_price'] = _pf_price(rating.get('pfaiPrice'))
        features['pfai_rank'] = _pf_rank(rating.get('pfaiRank'))
    else:
        # Same key INSERTION ORDER as the rating-present branch above (incl.
        # pf_is_reliable's position): pd.DataFrame(list-of-dicts) derives its
        # column order from the first row's key order, so the two branches
        # diverging would make the training column order depend on whether the
        # first extracted row happened to have a ratings entry.
        for key in ('pf_time_rank', 'pf_time_price', 'pf_early_time_rank', 'pf_weight_class_rank',
                    'pf_adj_weight_class_rank', 'pf_class_change', 'pf_predicted_settle',
                    'pf_avg_hist_settle', 'pf_run_style'):
            features[key] = np.nan
        features['pf_is_reliable'] = 0.0
        features['pfai_price'] = np.nan
        features['pfai_rank'] = np.nan

    # ── PuntingForm speed_maps_json per-runner features ──
    speedmap = (pf_speedmaps_lookup or {}).get((pf_race_id, tab_no)) if pf_race_id else None
    if speedmap:
        features['sm_assessed_price'] = _pf_price(speedmap.get('assessedPrice'))
        features['sm_speed'] = float(speedmap.get('speed') or 0)
        settle = speedmap.get('settle')
        features['sm_settle'] = float(settle) if settle not in (None, 25) else np.nan
        features['sm_map_a2e'] = float(speedmap.get('mapA2E') or 0) or np.nan
        jockey_a2e = speedmap.get('jockeyA2E')
        features['sm_jockey_a2e'] = float(jockey_a2e) if jockey_a2e not in (None, 0) else np.nan
        features['sm_rated_run_style'] = float(speedmap.get('ratedRunStyle') or 0)
        features['sm_rated_settle'] = float(speedmap.get('ratedSettle') or 0) or np.nan
    else:
        for key in ('sm_assessed_price', 'sm_speed', 'sm_settle', 'sm_map_a2e',
                    'sm_jockey_a2e', 'sm_rated_run_style', 'sm_rated_settle'):
            features[key] = np.nan
    assessed = features.get('sm_assessed_price')
    features['sm_assessed_prob'] = (1.0 / assessed) if (assessed and np.isfinite(assessed) and assessed > 1) else np.nan

    # ── Jockey/trainer career & L100 actual-vs-expected (strike_rates extras) ──
    jockey_extra = (jockey_extra_lookup or {}).get(normalize_name(jockey_name))
    trainer_extra = (trainer_extra_lookup or {}).get(normalize_name(trainer_name))
    for prefix, extra in (('jockey', jockey_extra), ('trainer', trainer_extra)):
        features[f'{prefix}_career_a2e'] = float(extra['career_a2e']) if extra and extra.get('career_a2e') is not None else np.nan
        features[f'{prefix}_l100_a2e'] = float(extra['l100_a2e']) if extra and extra.get('l100_a2e') is not None else np.nan
        features[f'{prefix}_career_runs'] = float(extra['career_runs']) if extra and extra.get('career_runs') else np.nan

    # ── Sire/dam point-in-time win rates ──
    # Placeholders: build_training_set() fills these after its row loop from
    # strictly-earlier races only (no future information); at live-scoring
    # time they are median-filled like every other NaN.
    features['sire_win_rate'] = np.nan
    features['dam_win_rate'] = np.nan

    # ── Opponent-quality form ──
    # Placeholder on the same terms as the breeding rates above:
    # build_training_set() fills it after the row loop from strictly-earlier
    # races. Its position in this dict is load-bearing — column order comes
    # from insertion order, and ml_predict.FEATURE_NAMES lists it here too.
    features['opponent_quality_form'] = np.nan

    # ── Past runs 2-10 (past_runs.py) — must stay last, after opponent_quality_form ──
    past = None
    if past_run_lookup:
        try:
            race_no, horse = horse_key(cd.get('race number'), cd.get('horse name') or row.get('horse_name'))
            past = past_run_lookup.get((int(row.get('meeting_id')), race_no, horse))
        except (TypeError, ValueError):
            past = None
    if isinstance(past, tuple):
        past = dict(zip(PAST_RUN_FEATURES, past))
    features.update(past or empty_past_run_features())

    # ── Ratings prices that were pulled but never used ──
    features['pf_early_time_price'] = _pf_price(rating.get('earlyTimePrice')) if rating else np.nan
    features['pf_weight_class_price'] = _pf_price(rating.get('weightClassPrice')) if rating else np.nan
    features['pf_adj_weight_class_price'] = (
        _pf_price(rating.get('timeAdjustedWeightClassPrice')) if rating else np.nan)

    # ── Track bias (track_bias.py): filled in by the caller from results
    # strictly before this meeting. NaN placeholders keep the column order.
    for name in TRACK_BIAS_FEATURES:
        features[name] = np.nan

    # ── PuntingForm v2 form feed (pf_form.py), saved before the jump ──
    pf_form = None
    if pf_form_lookup:
        try:
            pf_form = pf_form_lookup.get((int(row.get('meeting_id')), str(int(float(cd.get('race number')))),
                                          tab_key(cd.get('horse number'))))
        except (TypeError, ValueError):
            pf_form = None
    if isinstance(pf_form, tuple):
        pf_form = dict(zip(PF_FORM_FEATURES, pf_form))
    features.update(pf_form or empty_pf_form_features())

    return features, jockey_used_dated_snapshot, trainer_used_dated_snapshot



# Race-relative derivatives (rank within race + delta vs race average) for the
# 2026-07 audit features. Only rank/vs_avg are generated for these — exactly
# the derivative set that was holdout-validated — unlike relative_cols below
# which also get vs_best/percentile.
NEW_RELATIVE_COLS = [
    'form_speed_mps', 'pf_time_rank', 'pf_weight_class_rank', 'pfai_price',
    'sm_assessed_prob', 'sm_settle', 'pf_early_time_rank',
    'opponent_quality_form',
] + PAST_RUN_RELATIVE_COLS + ['tb_barrier_win_edge', 'tb_style_win_edge'] + PF_FORM_RELATIVE_COLS
NEW_RELATIVE_LOWER_IS_BETTER = {
    'pf_time_rank', 'pf_weight_class_rank', 'pfai_price', 'sm_settle',
    'pf_early_time_rank',
} | PAST_RUN_RELATIVE_LOWER_IS_BETTER | PF_FORM_RELATIVE_LOWER_IS_BETTER


# ─────────────────────────────────────────────
# 2026-07 AUDIT FEATURE ABLATION (diagnostic only)
# ─────────────────────────────────────────────
# The 61 columns commit 9491ea7 ("Add audit-validated features...", 2026-07-21)
# and 233ff6b (opponent_quality_form, 2026-08-19) added on top of the
# 146-feature era set. Setting ABLATE_AUDIT_FEATURES=1 drops exactly these
# from the training matrix and leaves EVERYTHING else identical — same data
# window, same undated-meeting repair, same chronological splits, same
# Champion Score formula. That isolates the features as a variable, which
# re-running the old backtest.py file cannot do: that file also carries the
# pre-repair undated-meeting bug and the v2 (0.5 * strike_rate) score.
#
# Inert unless the env var is set. Never set it for the nightly production run.
AUDIT_FEATURES_2026_07 = [
    'form_speed_mps', 'race_number', 'start_hour', 'is_handicap', 'race_min_age',
    'race_age_open', 'race_sex_restricted', 'rec_good_win_rate', 'rec_soft_win_rate',
    'rec_heavy_win_rate', 'wet_track_runs', 'tab_number', 'rail_position',
    'last200_price', 'last400_price', 'last600_price', 'pf_time_rank',
    'pf_time_price', 'pf_early_time_rank', 'pf_weight_class_rank',
    'pf_adj_weight_class_rank', 'pf_class_change', 'pf_predicted_settle',
    'pf_avg_hist_settle', 'pf_run_style', 'pf_is_reliable', 'pfai_price',
    'pfai_rank', 'sm_assessed_price', 'sm_speed', 'sm_settle', 'sm_map_a2e',
    'sm_jockey_a2e', 'sm_rated_run_style', 'sm_rated_settle', 'sm_assessed_prob',
    'jockey_career_a2e', 'jockey_l100_a2e', 'jockey_career_runs',
    'trainer_career_a2e', 'trainer_l100_a2e', 'trainer_career_runs',
    'sire_win_rate', 'dam_win_rate', 'opponent_quality_form',
    'form_speed_mps_race_rank', 'form_speed_mps_vs_race_avg',
    'pf_time_rank_race_rank', 'pf_time_rank_vs_race_avg',
    'pf_weight_class_rank_race_rank', 'pf_weight_class_rank_vs_race_avg',
    'pfai_price_race_rank', 'pfai_price_vs_race_avg',
    'sm_assessed_prob_race_rank', 'sm_assessed_prob_vs_race_avg',
    'sm_settle_race_rank', 'sm_settle_vs_race_avg',
    'pf_early_time_rank_race_rank', 'pf_early_time_rank_vs_race_avg',
    'opponent_quality_form_race_rank', 'opponent_quality_form_vs_race_avg',
]
ABLATE_AUDIT_FEATURES = os.environ.get('ABLATE_AUDIT_FEATURES', '').strip().lower() in ('1', 'true', 'yes')


def add_race_relative_features(feature_rows, race_ids):
    temp = pd.DataFrame(feature_rows)
    temp['race_id'] = race_ids

    relative_cols = [
        'pfai_score', 'last_sp', 'career_win_rate', 'career_podium_rate',
        'distance_win_rate', 'track_win_rate', 'track_distance_win_rate',
        'condition_win_rate', 'last_position', 'last_margin', 'horse_weight',
        'weight_vs_avg', 'jockey_sr', 'trainer_sr', 'last200_rank',
        'last400_rank', 'last600_rank', 'running_position',
        'horse_career_prize', 'prizemoney_won', 'barrier_change',
    ]

    lower_is_better = {
        'last_position', 'last_margin', 'last_sp',
        'last200_rank', 'last400_rank', 'last600_rank',
    }

    temp['field_size'] = temp.groupby('race_id')['race_id'].transform('count')

    for col in relative_cols:
        if col not in temp.columns:
            continue

        grouped = temp.groupby('race_id')[col]
        ascending = col in lower_is_better

        temp[f'{col}_race_rank'] = grouped.rank(method='min', ascending=ascending)
        temp[f'{col}_vs_race_avg'] = temp[col] - grouped.transform('mean')

        if ascending:
            temp[f'{col}_vs_race_best'] = temp[col] - grouped.transform('min')
        else:
            temp[f'{col}_vs_race_best'] = temp[col] - grouped.transform('max')

        denom = (temp['field_size'] - 1).replace(0, np.nan)
        temp[f'{col}_race_percentile'] = 1.0 - ((temp[f'{col}_race_rank'] - 1) / denom)
        temp[f'{col}_race_percentile'] = temp[f'{col}_race_percentile'].fillna(1.0)

    for col in NEW_RELATIVE_COLS:
        if col not in temp.columns:
            continue
        grouped = temp.groupby('race_id')[col]
        ascending = col in NEW_RELATIVE_LOWER_IS_BETTER
        temp[f'{col}_race_rank'] = grouped.rank(method='min', ascending=ascending)
        temp[f'{col}_vs_race_avg'] = temp[col] - grouped.transform('mean')

    add_race_shape_features(temp, race_key='race_id')
    add_analyzer_features(temp, race_key='race_id')
    return temp.drop(columns=['race_id']).to_dict('records')


MIN_BREEDING_RUNS_FOR_RATE = 3


def _fill_point_in_time_breeding_rates(feature_rows, sire_names, dam_names,
                                       meeting_dates, targets_won):
    """Fill sire_win_rate/dam_win_rate placeholders from strictly-earlier races.

    For each row, the sire/dam win rate is computed over that sire/dam's
    progeny runs on strictly earlier meeting dates ONLY (same-day runs are
    excluded from the accumulator until the date rolls over), so no future or
    same-race information leaks into the feature. Rows whose sire/dam has
    fewer than MIN_BREEDING_RUNS_FOR_RATE prior runs stay NaN.
    """
    from collections import defaultdict

    if not feature_rows:
        return
    norm_dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    norm_dates = norm_dates.fillna(pd.Timestamp.min)
    order = sorted(range(len(feature_rows)), key=lambda i: norm_dates.iloc[i])
    for name_list, feature_key in ((sire_names, 'sire_win_rate'), (dam_names, 'dam_win_rate')):
        runs = defaultdict(int)
        wins = defaultdict(int)
        pending = []
        last_date = None
        for i in order:
            date = norm_dates.iloc[i]
            if last_date is not None and date != last_date:
                for pending_name, pending_won in pending:
                    runs[pending_name] += 1
                    wins[pending_name] += pending_won
                pending = []
            last_date = date
            name = name_list[i]
            if name and runs[name] >= MIN_BREEDING_RUNS_FOR_RATE:
                feature_rows[i][feature_key] = wins[name] / runs[name]
            if name:
                pending.append((name, targets_won[i]))


FORM_SCORE_DEFAULT = 0.0


def _training_medians(X):
    """Per-column training medians used to fill gaps, never NaN themselves.

    A column with no values at all in the training rows (e.g. a newly saved
    data source that only exists for recent races) has a NaN median, and
    filling with NaN leaves the gaps in place — which models that cannot take
    missing values (the MLP) reject outright. Those columns are filled with 0,
    and the same 0 is what gets persisted for live scoring.
    """
    return X.median(numeric_only=False).fillna(0.0)


def _fill_point_in_time_track_bias(feature_rows, horse_ids, df_rows):
    """tb_* features from every resulted runner on EARLIER dates.

    Accumulates over all of df_rows (including races the book-quality gate
    keeps out of training: their finishing order is still real), the same
    population ml_predict._load_track_bias_stats counts live.
    """
    tb_rows, tb_ids = [], []
    for _, r in df_rows.iterrows():
        cd = r.get('csv_data') or {}
        if isinstance(cd, str):
            try:
                cd = json.loads(cd)
            except Exception:
                cd = {}
        when = pd.to_datetime(r.get('meeting_date'), errors='coerce')
        tb_rows.append((None if pd.isna(when) else when.date(), cd, r.get('finish_position')))
        tb_ids.append(r['horse_id'])
    by_horse = dict(zip(tb_ids, point_in_time_features(tb_rows)))
    for i, horse_id in enumerate(horse_ids):
        feature_rows[i].update(by_horse.get(horse_id) or empty_track_bias_features())


def _build_form_field_lookup(race_ids, horse_names, finish_positions):
    """race_id -> [(normalized_horse_name, finish_position), ...] for every
    runner in that race.

    horse_names must already be normalize_name()'d — the same identity
    convention sire_win_rate/dam_win_rate use, because `horses` rows are
    per-race-appearance records rather than a persistent cross-race horse id.
    """
    lookup = defaultdict(list)
    for race_id, name, position in zip(race_ids, horse_names, finish_positions):
        if name:
            lookup[race_id].append((name, position))
    return lookup


def _compute_point_in_time_form_scores(horse_names, race_ids, meeting_dates, field_lookup):
    """Pairwise opponent-quality form score from finish positions alone.

    A horse's score is the mean, over every opponent it met in its most recent
    race, of that opponent's own score plus the number of places it finished
    behind. Beating a well-rated field by several places therefore moves the
    score further than scraping past a weak one by a single place, which a raw
    finish-position average cannot express.

    Strictly point-in-time: races are walked in date order and a day's results
    are only folded into the accumulator once the date rolls over (the same
    same-day-exclusion pattern as _fill_point_in_time_breeding_rates), so no
    same-race or future information reaches a training row.

    Returns (per_row_scores, final_scores):
      per_row_scores: {(horse_name, race_id): score as it stood BEFORE that
                      race} — used to fill the training feature rows.
      final_scores:   {horse_name: score after the whole pass} — the live
                      snapshot persisted to horse_form_scores.
    """
    if not race_ids:
        return {}, {}

    norm_dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce').fillna(pd.Timestamp.min)
    order = sorted(range(len(race_ids)), key=lambda i: norm_dates.iloc[i])

    scores = defaultdict(lambda: FORM_SCORE_DEFAULT)
    per_row_scores = {}
    pending = []
    last_date = None

    def _apply_pending():
        # Every update in a batch is computed against the scores as they stood
        # BEFORE the batch and only applied afterwards. Writing straight into
        # `scores` while looping would let a runner read its own rivals' new
        # scores — derived from the very race being folded in — so a horse's
        # score would depend on the order rows happen to sit in.
        updates = {}
        for name, race_id in pending:
            field = field_lookup.get(race_id, [])
            positions = {opponent: position for opponent, position in field}
            own_position = positions.get(name)
            if own_position is None:
                continue
            contributions = [
                scores[opponent] + (position - own_position)
                for opponent, position in field
                if opponent != name
            ]
            if contributions:
                updates[name] = float(np.mean(contributions))
        scores.update(updates)

    for i in order:
        date = norm_dates.iloc[i]
        if last_date is not None and date != last_date:
            _apply_pending()
            pending = []
        last_date = date
        name, race_id = horse_names[i], race_ids[i]
        per_row_scores[(name, race_id)] = scores[name]
        pending.append((name, race_id))

    _apply_pending()
    return per_row_scores, dict(scores)


# ─────────────────────────────────────────────
# STEP 3: BUILD ML TRAINING SET
# ─────────────────────────────────────────────
def build_training_set(df, strike_rate_data=None):
    """
    Build one training row per horse per race.
    Also computes weight_vs_avg (requires race-level average, done here).
    Targets: ROI for legacy/grid-search tracks and binary winner labels for challenger models.
    """
    log.info("Building ML training set...")

    jockey_sr = (strike_rate_data or {}).get('jockeys', {})
    trainer_sr = (strike_rate_data or {}).get('trainers', {})
    jockey_sr_history = (strike_rate_data or {}).get('jockeys_history', {})
    trainer_sr_history = (strike_rate_data or {}).get('trainers_history', {})
    pf_ratings_lookup = (strike_rate_data or {}).get('pf_ratings', {})
    pf_speedmaps_lookup = (strike_rate_data or {}).get('pf_speedmaps', {})
    past_run_lookup = (strike_rate_data or {}).get('past_runs', {})
    pf_race_ids = (strike_rate_data or {}).get('pf_race_ids', {})
    pf_form_lookup = (strike_rate_data or {}).get('pf_form', {})
    jockey_extra_lookup = (strike_rate_data or {}).get('jockeys_extra', {})
    trainer_extra_lookup = (strike_rate_data or {}).get('trainers_extra', {})

    df_unique = df.sort_values('horse_id').drop_duplicates(
        subset=['race_id', 'horse_name'], keep='last'
    )

    # ── Pre-compute race average weights ──
    race_avg_weights = {}
    for race_id, group in df_unique.groupby('race_id'):
        weights = []
        for _, row in group.iterrows():
            cd = row.get('csv_data') or {}
            if isinstance(cd, str):
                try:
                    cd = json.loads(cd)
                except Exception:
                    cd = {}
            try:
                w = float(cd.get('horse weight', 0) or 0)
                if 49 <= w <= 65:
                    weights.append(w)
            except Exception:
                pass
        race_avg_weights[race_id] = sum(weights) / len(weights) if weights else 55.0

    # ── Book-quality gate ──────────────────────────────────────────────
    # Races whose starting-price data is incomplete must never become training
    # targets. In the 1,489 affected races a price exists for essentially only
    # the top-four finishers (100% of placegetters vs 1.2% of unplaced runners),
    # so the row-level SP filter below would keep exactly the horses that placed
    # and drop the rest — handing the model a field it cannot lose in. See
    # book_quality.py for the measurements behind the threshold.
    unusable_books = unusable_race_ids(
        (row['race_id'], row.get('sp'), row.get('finish_position'))
        for _, row in df_unique.iterrows()
    )
    if unusable_books:
        excluded_rows = int(df_unique['race_id'].isin(unusable_books).sum())
        suspicious = sum(1 for q in unusable_books.values() if q['suspicious_overround'])
        log.warning(
            "Book-quality gate: excluding %s races (%s rows) whose starting-price "
            "data is incomplete — median coverage %.0f%%, %s of them with a book "
            "summing under %.2f. These races cannot be scored honestly and are kept "
            "out of training and validation alike.",
            len(unusable_books), excluded_rows,
            100.0 * statistics.median([q['coverage'] for q in unusable_books.values()]),
            suspicious, SUSPICIOUS_OVERROUND,
        )

    feature_rows = []
    targets_roi = []
    targets_won = []
    sp_values = []
    race_ids = []
    horse_ids = []
    meeting_dates = []
    sire_names = []
    dam_names = []
    form_horse_names = []
    form_finish_positions = []
    jockey_names, trainer_names = [], []
    jockey_dated_flags, trainer_dated_flags = [], []
    snapshot_coverage_stats = {'jockey_total': 0, 'jockey_dated': 0, 'trainer_total': 0, 'trainer_dated': 0}

    for _, row in df_unique.iterrows():
        if row['race_id'] in unusable_books:
            continue
        try:
            features, jockey_used_dated_snapshot, trainer_used_dated_snapshot = extract_features(
                row, jockey_sr, trainer_sr,
                jockey_sr_history=jockey_sr_history, trainer_sr_history=trainer_sr_history,
                as_of_date=row.get('meeting_date'),
                pf_ratings_lookup=pf_ratings_lookup, pf_speedmaps_lookup=pf_speedmaps_lookup,
                jockey_extra_lookup=jockey_extra_lookup, trainer_extra_lookup=trainer_extra_lookup,
                past_run_lookup=past_run_lookup, pf_race_ids=pf_race_ids,
                pf_form_lookup=pf_form_lookup,
            )
            finish = int(row['finish_position'])
            sp = float(row['sp']) if row['sp'] else None

            if sp is None or not np.isfinite(sp) or sp <= 1.0:
                continue

            snapshot_coverage_stats['jockey_total'] += 1
            if jockey_used_dated_snapshot:
                snapshot_coverage_stats['jockey_dated'] += 1
            snapshot_coverage_stats['trainer_total'] += 1
            if trainer_used_dated_snapshot:
                snapshot_coverage_stats['trainer_dated'] += 1

            race_id = row['race_id']
            avg_w = race_avg_weights.get(race_id, 55.0)
            curr_w = features['horse_weight']
            if 49 <= curr_w <= 65:
                features['weight_vs_avg'] = avg_w - curr_w
            else:
                features['weight_vs_avg'] = 0.0

            roi = (sp - 1.0) if finish == 1 else -1.0
            won = 1 if finish == 1 else 0

            cd_row = row.get('csv_data') or {}
            if isinstance(cd_row, str):
                try:
                    cd_row = json.loads(cd_row)
                except Exception:
                    cd_row = {}
            sire_names.append(normalize_name(str(cd_row.get('horse sire') or '')))
            dam_names.append(normalize_name(str(cd_row.get('horse dam') or '')))
            form_horse_names.append(normalize_name(str(row['horse_name'])))
            form_finish_positions.append(finish)
            jockey_names.append(normalize_name(str(cd_row.get('horse jockey') or '')))
            trainer_names.append(normalize_name(str(cd_row.get('horse trainer') or '')))
            jockey_dated_flags.append(bool(jockey_used_dated_snapshot))
            trainer_dated_flags.append(bool(trainer_used_dated_snapshot))

            # The analyzer's score and notes, turned into an_* inputs by
            # add_analyzer_features (analyzer_inputs.py) with the race-relative ones.
            features[AN_SCORE_KEY] = row.get('analyzer_score')
            features[AN_NOTES_KEY] = row.get('analyzer_notes')
            features[AN_POINTS_KEY] = row.get('analyzer_points')
            feature_rows.append(features)
            targets_roi.append(roi)
            targets_won.append(won)
            sp_values.append(sp)
            race_ids.append(race_id)
            horse_ids.append(row['horse_id'])
            meeting_dates.append(row['meeting_date'])

        except Exception:
            continue

    _fill_point_in_time_breeding_rates(feature_rows, sire_names, dam_names, meeting_dates, targets_won)

    # Jockey/trainer form as it stood before each race. Without this, any row
    # with no dated PuntingForm copy kept TODAY's numbers, which already hold
    # the race being learned from and everything after it.
    market_probs = race_market_probabilities(race_ids, sp_values)
    point_in_time_stats = {}
    for prefix, names, dated_flags, extras in (
            ('jockey', jockey_names, jockey_dated_flags, jockey_extra_lookup),
            ('trainer', trainer_names, trainer_dated_flags, trainer_extra_lookup)):
        point_in_time_stats[prefix] = fill_point_in_time_rates(
            feature_rows, names, meeting_dates, targets_won, market_probs, prefix, dated_flags, extras)
        log.info("Point-in-time %s form: %s", prefix, point_in_time_stats[prefix])
    build_training_set.last_point_in_time_stats = point_in_time_stats
    _fill_point_in_time_track_bias(feature_rows, horse_ids, df_unique)

    field_lookup = _build_form_field_lookup(race_ids, form_horse_names, form_finish_positions)
    per_row_form_scores, final_form_scores = _compute_point_in_time_form_scores(
        form_horse_names, race_ids, meeting_dates, field_lookup
    )
    for i, name in enumerate(form_horse_names):
        feature_rows[i]['opponent_quality_form'] = per_row_form_scores.get(
            (name, race_ids[i]), FORM_SCORE_DEFAULT
        )
    # Stashed on the function object (same pattern as last_match_stats below)
    # so main() can persist the live snapshot without widening the return
    # tuple every caller unpacks.
    build_training_set.last_final_form_scores = final_form_scores

    feature_count_before = len(feature_rows[0]) if feature_rows else 0
    log.info(f"Features before race-relative features: {feature_count_before}")
    feature_rows = add_race_relative_features(feature_rows, race_ids)
    feature_count_after = len(feature_rows[0]) if feature_rows else 0
    log.info(f"Features after race-relative features: {feature_count_after}")
    log.info("field_size feature added")

    X = pd.DataFrame(feature_rows)
    if ABLATE_AUDIT_FEATURES:
        drop_cols = [c for c in AUDIT_FEATURES_2026_07 if c in X.columns]
        missing = [c for c in AUDIT_FEATURES_2026_07 if c not in X.columns]
        X = X.drop(columns=drop_cols)
        log.warning(
            "ABLATE_AUDIT_FEATURES=1: dropped %s of the %s 2026-07 audit features "
            "(%s not present in this matrix). Training matrix is now %s features, "
            "reproducing the pre-audit feature set under the CURRENT data repair "
            "and Champion Score formula. DIAGNOSTIC RUN — do not promote.",
            len(drop_cols), len(AUDIT_FEATURES_2026_07), len(missing), X.shape[1],
        )
    y_roi = pd.Series(targets_roi)
    y_won = pd.Series(targets_won)

    # NOTE: deliberately NOT calling X.fillna(X.median()) here. The original
    # feature set defaults every raw field to a concrete number, and the
    # 2026-07 audit features deliberately use NaN for "source data absent"
    # (e.g. no PuntingForm ratings entry for that runner) — but filling NaNs
    # with a median computed across the *whole* dataset (including rows that
    # fall on the future side of whatever train/val split a given track uses)
    # leaks a little future information into the past.
    # Each track below computes its own median from its own training-only rows
    # and persists it on the resulting model artifact so live scoring can reuse
    # the exact same fill values instead of a hardcoded 0 (see ml_predict.py).

    log.info(f"Training set: {len(X)} horses, {X.shape[1]} features, "
             f"{y_won.sum()} winners ({y_won.mean()*100:.1f}% win rate), "
             f"avg ROI: {y_roi.mean():.3f}")
    # Stashed on the function itself (rather than widening the return tuple,
    # which every caller would need to update) so main() can persist it and
    # raise a regression alert if unmatched-row percentage increases run over
    # run — see check_match_rate_regression() below.
    build_training_set.last_match_stats = log_match_stats(log, jockey_sr, trainer_sr)

    # strike_rate_snapshots only started accumulating on 2026-07-21, so rows
    # dated before a name's first snapshot have no dated PuntingForm figure.
    # Those rows used to keep TODAY's figure (a look-ahead leak); they now get
    # the rate rebuilt from our own earlier results by fill_point_in_time_rates
    # above. This coverage number still counts dated PuntingForm snapshots
    # only, so it keeps its meaning on backtest_runs and in the champion
    # comparison note; the rows it misses are no longer leaky.
    jockey_total = snapshot_coverage_stats['jockey_total']
    trainer_total = snapshot_coverage_stats['trainer_total']
    jockey_coverage_pct = (snapshot_coverage_stats['jockey_dated'] / jockey_total * 100.0) if jockey_total else 0.0
    trainer_coverage_pct = (snapshot_coverage_stats['trainer_dated'] / trainer_total * 100.0) if trainer_total else 0.0
    log.info(
        "Snapshot coverage: jockey=%.1f%% trainer=%.1f%% (rows with a dated snapshot vs fallback-to-current)",
        jockey_coverage_pct, trainer_coverage_pct,
    )
    build_training_set.last_snapshot_coverage = {
        'jockey_snapshot_coverage_pct': jockey_coverage_pct,
        'trainer_snapshot_coverage_pct': trainer_coverage_pct,
    }

    return X, y_roi, y_won, sp_values, race_ids, horse_ids, meeting_dates


# Regression alert fires if unmatched% rises by more than this many percentage
# points versus the previous run — small run-to-run noise (a handful of new
# jockey/trainer names) shouldn't page anyone; a real regression (e.g. a
# PuntingForm feed/schema change breaking matching) should.
MATCH_RATE_REGRESSION_TOLERANCE_PCT = float(os.environ.get('ML_MATCH_RATE_REGRESSION_TOLERANCE_PCT', '2.0'))

# How many percentage points of jockey/trainer snapshot-coverage gap between a
# challenger and the stored champion is tolerated before a promotion decision
# is flagged as comparing two runs with meaningfully different amounts of
# point-in-time leakage-closure (see build_training_set's "Snapshot coverage"
# log line). This does not block promotion — see _snapshot_coverage_gap_note.
SNAPSHOT_COVERAGE_GAP_TOLERANCE_PCT = float(os.environ.get('ML_SNAPSHOT_COVERAGE_GAP_TOLERANCE_PCT', '15.0'))


def check_match_rate_regression(run_id, match_stats):
    """Persist this run's jockey/trainer match-rate stats and raise a durable
    alert if unmatched-row percentage increased run over run (Section 2's
    "regression alert if unmatched-row percentage increases run over run").
    """
    if not match_stats:
        return
    jockey_unmatched_pct = match_stats.get('jockey', {}).get('unmatched_pct', 0.0)
    trainer_unmatched_pct = match_stats.get('trainer', {}).get('unmatched_pct', 0.0)

    with engine.connect() as conn:
        previous = conn.execute(text("""
            SELECT jockey_unmatched_pct, trainer_unmatched_pct
            FROM backtest_match_rate_history
            ORDER BY id DESC LIMIT 1
        """)).fetchone()

        conn.execute(text("""
            INSERT INTO backtest_match_rate_history
            (run_id, total_horse_rows_checked, jockey_unmatched_pct, trainer_unmatched_pct, jockey_stats, trainer_stats)
            VALUES (:run_id, :total, :jockey_pct, :trainer_pct, :jockey_stats, :trainer_stats)
        """), {
            'run_id': run_id,
            'total': match_stats.get('total_horse_rows_checked', 0),
            'jockey_pct': jockey_unmatched_pct,
            'trainer_pct': trainer_unmatched_pct,
            'jockey_stats': json.dumps(match_stats.get('jockey', {})),
            'trainer_stats': json.dumps(match_stats.get('trainer', {})),
        })

        regressed = []
        if previous:
            prev_jockey_pct, prev_trainer_pct = previous
            if prev_jockey_pct is not None and jockey_unmatched_pct > prev_jockey_pct + MATCH_RATE_REGRESSION_TOLERANCE_PCT:
                regressed.append(f"jockey unmatched% {prev_jockey_pct:.1f} -> {jockey_unmatched_pct:.1f}")
            if prev_trainer_pct is not None and trainer_unmatched_pct > prev_trainer_pct + MATCH_RATE_REGRESSION_TOLERANCE_PCT:
                regressed.append(f"trainer unmatched% {prev_trainer_pct:.1f} -> {trainer_unmatched_pct:.1f}")

        if regressed:
            message = f"Strike-rate match-rate regression run over run: {'; '.join(regressed)}"
            log.warning(message)
            record_pipeline_alert(conn, 'strike_rate_match_rate_regression', message=message, severity='warning', run_id=run_id)
        else:
            resolve_pipeline_alert(conn, 'strike_rate_match_rate_regression')

        conn.commit()


# ─────────────────────────────────────────────
# TRACK A — RANDOM FOREST (with grid search)
# ─────────────────────────────────────────────
def run_random_forest(X, y_roi, y_won, meeting_dates):
    """
    Track A: Train baseline Random Forest for feature importance.
    Uses time-series split (no future leakage).
    Returns feature importance dict sorted by importance descending.
    """
    log.info("Running Random Forest analysis (Track A)...")

    if len(X) < 100:
        log.warning("Not enough data for reliable RF analysis (need 100+ horses).")
        return {}

    feature_names = X.columns.tolist()

    rf_roi = RandomForestRegressor(
        n_estimators=200,
        max_depth=8,
        min_samples_leaf=20,
        max_features='sqrt',
        random_state=42,
        n_jobs=-1
    )

    rf_win = RandomForestClassifier(
        n_estimators=200,
        max_depth=8,
        min_samples_leaf=20,
        max_features='sqrt',
        random_state=42,
        n_jobs=-1,
        class_weight='balanced'
    )

    dates = pd.Series(meeting_dates)
    cutoff = dates.quantile(0.8)
    train_mask = dates <= cutoff
    test_mask  = dates > cutoff

    X_train, X_test = X[train_mask], X[test_mask]
    y_roi_train = y_roi[train_mask]
    y_won_train = y_won[train_mask]

    # Impute with the TRAINING split's own median only, then apply that same
    # value to the test split — never let X_test rows influence the fill value.
    train_median = _training_medians(X_train)
    X_train = X_train.fillna(train_median)
    X_test = X_test.fillna(train_median)

    log.info(f"Train set: {len(X_train)} horses | Test set: {len(X_test)} horses")

    rf_roi.fit(X_train, y_roi_train)
    rf_win.fit(X_train, y_won_train)

    roi_norm = rf_roi.feature_importances_ / rf_roi.feature_importances_.sum()
    win_norm = rf_win.feature_importances_ / rf_win.feature_importances_.sum()
    combined = roi_norm * 0.6 + win_norm * 0.4

    importance_dict = dict(zip(feature_names, combined))
    importance_sorted = dict(sorted(importance_dict.items(), key=lambda x: x[1], reverse=True))

    log.info("Top 15 most predictive features:")
    for i, (feat, imp) in enumerate(list(importance_sorted.items())[:15]):
        log.info(f"  {i+1:2d}. {feat:<40} {imp*100:.2f}%")

    return importance_sorted


# ─────────────────────────────────────────────
# TRACK D — GRID SEARCH (NEW)
# ─────────────────────────────────────────────
# Track D's original 384-combo grid (4 n_estimators × 4 max_depth × 3
# min_samples_leaf × 2 max_features × 4 feature subsets) moved the best
# combined score from 0.2913 to 0.2920 — effectively noise. RF has plateaued
# on the current feature set, so this defaults to a much smaller "reduced"
# grid and reallocates the saved compute budget to CatBoost/ensemble tuning
# (see the expanded CatBoost search space in _optional_classifier and
# ML_OPTUNA_TRIALS). Set ML_TRACK_D_GRID_SEARCH_MODE=full to restore the
# original grid, or =paused to skip Track D entirely.
TRACK_D_GRID_SEARCH_MODE = os.environ.get('ML_TRACK_D_GRID_SEARCH_MODE', 'reduced').strip().lower()


def run_grid_search(X, y_roi, y_won, meeting_dates):
    """
    Track D: Grid search across Random Forest hyperparameter combinations.
    Trains models with time-series CV (no future leakage).
    Returns: (results_df, top_10_models)
    """
    log.info("=" * 80)
    log.info("GRID SEARCH: Training Random Forest models (mode=%s)", TRACK_D_GRID_SEARCH_MODE)
    log.info("=" * 80)

    empty_results_df = pd.DataFrame(columns=[
        'rank', 'combined_score', 'roi_score', 'win_score', 'n_estimators', 'max_depth',
        'min_samples_leaf', 'max_features', 'subset', 'n_features', 'features', 'importance',
    ])
    if TRACK_D_GRID_SEARCH_MODE == 'paused':
        log.info(
            "Track D grid search is PAUSED (ML_TRACK_D_GRID_SEARCH_MODE=paused). RF plateaued on the current "
            "feature set (a 384-combo search previously moved the best combined score by only 0.0007); Track E's "
            "random_forest candidate falls back to its fixed default hyperparameters. Compute is reallocated to "
            "the CatBoost/ensemble search instead."
        )
        return empty_results_df, []

    dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    order = dates.argsort().values
    X = X.iloc[order].reset_index(drop=True)
    y_roi = y_roi.iloc[order].reset_index(drop=True)
    y_won = y_won.iloc[order].reset_index(drop=True)
    meeting_dates = [meeting_dates[i] for i in order]

    # Track D's final artifacts are always refit on 100% of X (no held-out split
    # of its own), so imputing with the median of this same X isn't a leak under
    # Track D's own methodology. Compute it once and persist it on every saved
    # model so live scoring (ml_predict.py) can reuse these exact fill values
    # instead of defaulting missing features to 0.
    grid_search_feature_medians = _training_medians(X).to_dict()
    X = X.fillna(grid_search_feature_medians)

    feature_names = X.columns.tolist()
    log.info(f"Total grid features available: {len(feature_names)}")

    # Hyperparameter grids. 'reduced' (default) trades grid resolution for
    # compute reallocated to CatBoost/ensemble tuning, since RF has plateaued;
    # 'full' restores the original exhaustive search for occasional audits.
    if TRACK_D_GRID_SEARCH_MODE == 'full':
        n_estimators_opts = [100, 150, 200, 250]
        max_depth_opts = [6, 8, 10, 12]
        min_samples_leaf_opts = [10, 15, 20]
        max_features_opts = ['sqrt', 'log2']
    else:
        n_estimators_opts = [150, 250]
        max_depth_opts = [8, 12]
        min_samples_leaf_opts = [15, 20]
        max_features_opts = ['sqrt', 'log2']

    # Feature subsets
    feature_subsets = {
        'core': ['pfai_score', 'last_sp', 'career_win_rate', 'distance_win_rate', 'track_win_rate'],
        'sectionals': ['pfai_score', 'last_sp', 'last200_rank', 'last400_rank', 'last600_rank'],
        'weight': ['pfai_score', 'last_sp', 'horse_weight', 'weight_change', 'weight_vs_avg'],
        'full': None,  # Use all features
    }

    results = []
    model_count = 0

    # Time-series split for CV. Same fold count/embargo constants as Track E's
    # walk-forward evaluation (see WALK_FORWARD_N_SPLITS/WALK_FORWARD_EMBARGO_ROWS)
    # so Track D and Track E results stay comparable rather than each track
    # silently using its own fold methodology.
    n_grid_rows = len(X)
    try:
        list(TimeSeriesSplit(n_splits=WALK_FORWARD_N_SPLITS, gap=WALK_FORWARD_EMBARGO_ROWS).split(np.arange(n_grid_rows)))
        tscv = TimeSeriesSplit(n_splits=WALK_FORWARD_N_SPLITS, gap=WALK_FORWARD_EMBARGO_ROWS)
    except Exception as e:
        log.warning(
            "Grid search embargo_rows=%s incompatible with dataset size (%s rows): %s; falling back to no embargo.",
            WALK_FORWARD_EMBARGO_ROWS, n_grid_rows, e,
        )
        tscv = TimeSeriesSplit(n_splits=WALK_FORWARD_N_SPLITS)

    log.info(f"Grid: {len(n_estimators_opts)} × {len(max_depth_opts)} × {len(min_samples_leaf_opts)} × {len(max_features_opts)} × {len(feature_subsets)} = {len(n_estimators_opts) * len(max_depth_opts) * len(min_samples_leaf_opts) * len(max_features_opts) * len(feature_subsets)} total combinations")

    for n_est in n_estimators_opts:
        for max_d in max_depth_opts:
            for min_leaf in min_samples_leaf_opts:
                for max_feat in max_features_opts:
                    for subset_name, features in feature_subsets.items():
                        if features is None:
                            X_subset = X
                            subset_features = feature_names
                        else:
                            subset_features = [f for f in features if f in X.columns]
                            X_subset = X[subset_features]

                        if X_subset.shape[1] < 3:
                            continue

                        try:
                            cv_roi_scores = []
                            cv_win_scores = []
                            importances = []

                            for train_idx, test_idx in tscv.split(X_subset):
                                X_train, X_test = X_subset.iloc[train_idx], X_subset.iloc[test_idx]
                                y_train_roi, y_test_roi = y_roi.iloc[train_idx], y_roi.iloc[test_idx]
                                y_train_won, y_test_won = y_won.iloc[train_idx], y_won.iloc[test_idx]

                                # ROI model
                                rf_roi = RandomForestRegressor(
                                    n_estimators=n_est,
                                    max_depth=max_d,
                                    min_samples_leaf=min_leaf,
                                    max_features=max_feat,
                                    random_state=42,
                                    n_jobs=-1
                                )
                                rf_roi.fit(X_train, y_train_roi)
                                roi_score = rf_roi.score(X_test, y_test_roi)
                                cv_roi_scores.append(roi_score)
                                importances.append(rf_roi.feature_importances_)

                                # Win model
                                rf_win = RandomForestClassifier(
                                    n_estimators=n_est,
                                    max_depth=max_d,
                                    min_samples_leaf=min_leaf,
                                    max_features=max_feat,
                                    class_weight='balanced',
                                    random_state=42,
                                    n_jobs=-1
                                )
                                rf_win.fit(X_train, y_train_won)
                                try:
                                    from sklearn.metrics import roc_auc_score
                                    win_score = roc_auc_score(y_test_won, rf_win.predict_proba(X_test)[:, 1])
                                except:
                                    win_score = rf_win.score(X_test, y_test_won)
                                cv_win_scores.append(win_score)

                            combined = np.mean(cv_roi_scores) * 0.6 + np.mean(cv_win_scores) * 0.4
                            avg_importance = np.mean(importances, axis=0)

                            results.append({
                                'rank': len(results) + 1,
                                'combined_score': combined,
                                'roi_score': np.mean(cv_roi_scores),
                                'win_score': np.mean(cv_win_scores),
                                'n_estimators': n_est,
                                'max_depth': max_d,
                                'min_samples_leaf': min_leaf,
                                'max_features': max_feat,
                                'subset': subset_name,
                                'n_features': X_subset.shape[1],
                                'features': list(X_subset.columns),
                                'importance': dict(zip(X_subset.columns, avg_importance))
                            })

                            model_count += 1
                            if model_count % 100 == 0:
                                best_so_far = max([r['combined_score'] for r in results])
                                log.info(f"Trained {model_count} models... Best combined score so far: {best_so_far:.4f}")

                        except Exception as e:
                            continue

    log.info(f"Completed {model_count} models")

    results_df = pd.DataFrame(results).sort_values('combined_score', ascending=False)

    # Save top 10 models as .pkl files
    log.info("\nSaving top 10 models as .pkl files...")
    output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models')
    os.makedirs(output_dir, exist_ok=True)

    top_10_models = []
    for idx, (i, row) in enumerate(results_df.head(10).iterrows(), 1):
        features = row['features']
        X_final = X[[f for f in features if f in X.columns]]

        # Train final model on all data
        rf_final = RandomForestRegressor(
            n_estimators=int(row['n_estimators']),
            max_depth=int(row['max_depth']),
            min_samples_leaf=int(row['min_samples_leaf']),
            max_features=row['max_features'],
            random_state=42,
            n_jobs=-1
        )
        rf_final.fit(X_final, y_roi)

        rf_final._form_analyst_algorithm = 'random_forest'
        rf_final._form_analyst_model_type = 'random_forest'
        rf_final._form_analyst_model_name = 'Random Forest grid-search'
        rf_final._form_analyst_model_version = MODEL_VERSION
        rf_final._form_analyst_training_run_id = None
        rf_final._form_analyst_feature_medians = {
            col: grid_search_feature_medians.get(col, 0.0) for col in X_final.columns
        }
        rf_final._form_analyst_selection_metrics = {
            'cv_roi_score': float(row['roi_score']),
            'cv_win_score': float(row['win_score']),
            'combined_score': float(row['combined_score']),
        }
        pkl_file = f'{output_dir}/form_analyst_rf_rank{idx:02d}_score{row["combined_score"]:.4f}.pkl'
        joblib.dump(rf_final, pkl_file)
        log.info(f"  Rank #{idx}: {pkl_file}")

        top_10_models.append({
            'rank': idx,
            'score': row['combined_score'],
            'roi_score': row['roi_score'],
            'win_score': row['win_score'],
            'pkl_file': pkl_file,
            'n_estimators': int(row['n_estimators']),
            'max_depth': int(row['max_depth']),
            'min_samples_leaf': int(row['min_samples_leaf']),
            'max_features': row['max_features'],
        })

    # Save rank #1 model with a stable filename for easy loading
    if top_10_models:
        best_pkl = top_10_models[0]['pkl_file']
        stable_path = os.path.join(output_dir, RF_BEST_ARTIFACT_NAME)
        import shutil
        shutil.copy2(best_pkl, stable_path)
        legacy_path = os.path.join(output_dir, LEGACY_RF_BEST_ARTIFACT_NAME)
        if os.path.exists(legacy_path):
            os.remove(legacy_path)
        log.info(f"  Best Random Forest model also saved as: {stable_path}")

    return results_df, top_10_models


# ─────────────────────────────────────────────
# TRACK B — COMPONENT ROI ANALYSIS
# ─────────────────────────────────────────────

COMPONENT_NAME_MAP = {
    'LEADER in Sprint': 'LEADER in Sprint',
    'LEADER in Mile': 'LEADER in Mile',
    'LEADER in Middle distance': 'LEADER in Middle distance',
    'LEADER in Staying race': 'LEADER in Staying race',
    'ONPACE in Sprint': 'ONPACE in Sprint',
    'ONPACE in Mile': 'ONPACE in Mile',
    'BACKMARKER in Sprint': 'BACKMARKER in Sprint',
    'BACKMARKER in Staying race': 'BACKMARKER in Staying race',
    'Sprint Leader Run Down Bonus': 'Sprint Leader Run Down Bonus',
    'Hidden Edge': 'Hidden Edge — Sprint leader + last start favoured',
    'Jockey hot form': 'Jockey hot form',
    'Jockey solid form': 'Jockey solid form',
    'Jockey average form': 'Jockey average form',
    'Jockey poor form': 'Jockey poor form',
    'Trainer hot form': 'Trainer hot form',
    'Trainer solid form': 'Trainer solid form',
    'Trainer average form': 'Trainer average form',
    'Trainer poor form': 'Trainer poor form',
    '5yo horse': '5yo horse (entire)',
    '5yo Mare': '5yo Mare',
    '6-7yo Mare': '6-7yo Mare',
    'Prime age (3yo)': 'Prime age (3yo)',
    'Old age (7-8yo': 'Old age (7-8yo)',
    '3yo COLT': '3yo COLT combo',
    'COLT base bonus': 'COLT base bonus',
    'Fast sectional + COLT combo': 'Fast sectional + COLT combo',
    'Quick backup': 'Quick backup',
    'Long absence': 'Long absence',
    'Fresh return': 'Fresh return',
    'Market Expectation': 'Market Expectation (A/E)',
    'Elite career win rate': 'Elite career win rate',
    'Poor career win rate': 'Poor career win rate',
    'Close loss last start': 'Close loss last start (0.5-2.5L)',
    'NZ-bred': 'NZ-bred penalty',
}


def normalize_component_name(name):
    """Normalize a component name extracted from notes."""
    if not name:
        return ''

    name = re.sub(r'\s*[\(\[]\+?-?[\d.]+%.*?[\)\]]$', '', name).strip()
    name = re.sub(r'\s*\([\d.]+%\s*SR.*$', '', name).strip()
    name = re.sub(r'\s*\(\d+\s*races?\)$', '', name).strip()
    name = re.sub(r'\s+', ' ', name).strip()
    name = name[:150]

    for key, canonical in COMPONENT_NAME_MAP.items():
        if name.startswith(key):
            return canonical

    return name


def parse_components_from_notes(notes_text):
    """Parse analyzer.js notes to extract components and their scores."""
    if not notes_text:
        return []

    components = []
    seen_names = set()
    lines = str(notes_text).split('\n')
    skip_section = False

    for line in lines:
        line = line.strip()
        if not line:
            continue

        if '===' in line:
            skip_section = ('PFAI BLEND' in line or 'SECTIONAL ANALYSIS' in line)
            if 'MARKET EXPECTATION' in line:
                skip_section = False
            continue

        if skip_section:
            continue

        if line.startswith('ℹ️') or line.startswith('⚠️') or line.startswith('📏'):
            continue

        if re.match(r'^=\s*[\d.]+', line):
            continue

        if line.startswith('└─') or 'HISTORY_' in line:
            continue

        match = re.match(r'^([+-]?\d+\.?\d*)\s*:\s*(.+)$', line)
        if not match:
            continue

        try:
            score = float(match.group(1))
            raw_name = match.group(2).strip()

            if score == 0:
                continue

            raw_name_lc = raw_name.lower()
            if (
                'weighted avg (z=' in raw_name_lc
                or 'sectional weighted' in raw_name_lc
                or raw_name_lc.startswith('weighted avg')
                or raw_name_lc.startswith('adj:')
            ):
                continue

            name = normalize_component_name(raw_name)

            if name and name not in seen_names:
                components.append((name, score))
                seen_names.add(name)

        except Exception:
            continue

    return components


def _shift_points(value, up, step):
    """Move a component's points up (better for the runner) or down by `step`
    of their size. A penalty moved up shrinks toward zero; moved down it grows."""
    value = float(value)
    factor = 1.0 + step if (value >= 0) == up else 1.0 - step
    return round(value * factor, 1)


def run_component_analysis(df):
    """
    Track B: Parse all prediction notes, calculate per-component ROI.
    Only analyses TOP PICK per race (the horse the model actually bets on).
    Returns (results_list, baseline_roi, baseline_sr, total_races, total_wins).
    """
    log.info("Running component ROI analysis (Track B)...")

    df_with_scores = df.dropna(subset=['analyzer_score']).copy()

    if df_with_scores.empty:
        log.warning("No analyzer scores found. Skipping Track B.")
        return [], 0.0, 0.0, 0, 0

    top_picks = df_with_scores.loc[
        df_with_scores.groupby('race_id')['analyzer_score'].idxmax()
    ].copy()

    log.info(f"Analysing {len(top_picks)} top picks")

    winners = top_picks[top_picks['finish_position'] == 1]
    total_staked = len(top_picks)
    total_returned = winners['sp'].sum() if not winners.empty else 0
    baseline_roi = ((total_returned - total_staked) / total_staked * 100) if total_staked > 0 else 0
    baseline_sr = len(winners) / total_staked * 100 if total_staked > 0 else 0

    log.info(f"Baseline: {total_staked} races, {len(winners)} wins, "
             f"{baseline_sr:.1f}% SR, {baseline_roi:.1f}% ROI")

    component_data = {}

    for _, row in top_picks.iterrows():
        components = parse_components_from_notes(row.get('analyzer_notes', ''))
        won = int(row['finish_position']) == 1
        raw_sp = row.get('sp')
        if raw_sp is None or pd.isna(raw_sp):
            continue
        try:
            sp = float(raw_sp)
        except (TypeError, ValueError):
            continue

        if not np.isfinite(sp) or sp <= 0:
            continue

        for comp_name, comp_score in components:
            if comp_name not in component_data:
                component_data[comp_name] = {
                    'appearances': 0,
                    'wins': 0,
                    'sps': [],
                    'scores': [],
                    'roi_contributions': []
                }
            component_data[comp_name]['appearances'] += 1
            component_data[comp_name]['wins'] += 1 if won else 0
            component_data[comp_name]['sps'].append(sp)
            component_data[comp_name]['scores'].append(comp_score)
            # Profit on a 1-unit bet: a winner returns the price less the stake.
            component_data[comp_name]['roi_contributions'].append(sp - 1.0 if won else -1.0)

    results = []

    for comp_name, data in component_data.items():
        appearances = data['appearances']
        if appearances < 50:  # Minimum 50 appearances for statistical significance
            continue

        wins = data['wins']
        strike_rate = wins / appearances * 100
        avg_sp = float(np.mean(data['sps']))
        if not np.isfinite(avg_sp):
            avg_sp = None

        roi = float(np.sum(data['roi_contributions']) / appearances * 100)
        current_value = float(np.mean(data['scores'])) if data['scores'] else 0.0

        roi_delta = roi - baseline_roi

        # BOOST means "rate these runners higher": more points for a bonus,
        # a smaller penalty for a penalty. REDUCE and MONITOR mean "rate them
        # lower": fewer points for a bonus, a bigger penalty for a penalty.
        if roi > 10:
            verdict = 'BOOST'
            suggested_value = _shift_points(current_value, up=True, step=0.3)
        elif roi < -10:
            verdict = 'REDUCE'
            suggested_value = _shift_points(current_value, up=False, step=0.5)
        elif roi < -5:
            verdict = 'MONITOR'
            suggested_value = _shift_points(current_value, up=False, step=0.25)
        else:
            verdict = 'OK'
            suggested_value = current_value
            roi_delta = 0.0

        results.append({
            'component_name': comp_name,
            'appearances': appearances,
            'wins': wins,
            'strike_rate': round(strike_rate, 1),
            'roi': round(roi, 1),
            'avg_sp': round(avg_sp, 2) if avg_sp is not None else None,
            'current_value': round(current_value, 1),
            'suggested_value': suggested_value,
            'roi_delta': round(roi_delta, 1),
            'verdict': verdict
        })

    results.sort(key=lambda x: abs(x['roi']), reverse=True)

    log.info(f"Analysed {len(results)} components.")
    log.info(f"  BOOST: {sum(1 for r in results if r['verdict'] == 'BOOST')} | "
             f"REDUCE: {sum(1 for r in results if r['verdict'] == 'REDUCE')} | "
             f"MONITOR: {sum(1 for r in results if r['verdict'] == 'MONITOR')} | "
             f"OK: {sum(1 for r in results if r['verdict'] == 'OK')}")

    return results, baseline_roi, baseline_sr, total_staked, len(winners)


# ─────────────────────────────────────────────
# TRACK C — SCORE MOMENTUM ANALYSIS
# ─────────────────────────────────────────────
def run_momentum_analysis(df):
    """
    Track C: Runs two parallel momentum analyses:
      - scope='all_horses': every horse with 3+ scored races
      - scope='top_pick': only the highest scored horse per race
    """
    log.info("Running score momentum analysis (Track C)...")

    df_scored = df.dropna(subset=['analyzer_score']).copy()
    df_scored = df_scored[df_scored['analyzer_score'] > 0]

    if df_scored.empty:
        log.warning("No scored horses found. Skipping Track C.")
        return []

    df_scored['meeting_date'] = pd.to_datetime(df_scored['meeting_date'], errors='coerce')
    df_scored = df_scored.dropna(subset=['meeting_date'])
    df_scored = df_scored.sort_values(['horse_name', 'meeting_date'])

    top_pick_ids = set(
        df_scored.groupby('race_id')['analyzer_score'].idxmax().values
    )

    BUCKETS = [
        ('Strong Fall',    None,  -5.0),
        ('Moderate Fall',  -5.0,  -2.5),
        ('Mild Fall',      -2.5,  -1.5),
        ('Flat',           -1.5,   1.5),
        ('Mild Rise',       1.5,   2.5),
        ('Moderate Rise',   2.5,   5.0),
        ('Strong Rise',     5.0,  None),
    ]

    def get_bucket(slope):
        for name, low, high in BUCKETS:
            if low is None and slope < high:
                return name
            if high is None and slope >= low:
                return name
            if low is not None and high is not None and low <= slope < high:
                return name
        return 'Flat'

    def empty_bucket_data():
        return {
            name: {
                'appearances': 0,
                'wins': 0,
                'roi_contributions': [],
                'sps': [],
                'slopes': [],
                'predicted_sps': [],
                'overlays': 0,
            }
            for name, _, _ in BUCKETS
        }

    all_horses_data = empty_bucket_data()
    top_pick_data   = empty_bucket_data()

    for horse_name, group in df_scored.groupby('horse_name'):
        group = group.sort_values('meeting_date')
        if len(group) < 3:
            continue

        scores         = group['analyzer_score'].tolist()
        positions      = group['finish_position'].tolist()
        sps            = group['sp'].tolist()
        predicted_odds = group['predicted_odds'].tolist() if 'predicted_odds' in group.columns else [None] * len(scores)
        idx_list       = group.index.tolist()

        for i in range(2, len(scores)):
            window_start  = max(0, i - 4)
            window_scores = scores[window_start:i + 1]

            if len(window_scores) < 3:
                continue

            try:
                sp_val = float(sps[i]) if sps[i] else None
            except Exception:
                sp_val = None

            if sp_val is None or sp_val <= 1.0:
                continue

            x      = list(range(len(window_scores)))
            slope  = float(np.polyfit(x, window_scores, 1)[0])
            won    = int(positions[i]) == 1
            bucket = get_bucket(slope)

            pred_sp = None
            try:
                raw_pred = predicted_odds[i]
                if raw_pred:
                    pred_sp = float(str(raw_pred).replace('$', '').strip())
            except Exception:
                pred_sp = None

            is_top_pick = idx_list[i] in top_pick_ids

            def _add(data):
                data[bucket]['appearances'] += 1
                if won:
                    data[bucket]['wins'] += 1
                data[bucket]['roi_contributions'].append(sp_val if won else -1.0)
                data[bucket]['sps'].append(sp_val)
                data[bucket]['slopes'].append(slope)
                if pred_sp and pred_sp > 0:
                    data[bucket]['predicted_sps'].append(pred_sp)
                    if sp_val > pred_sp:
                        data[bucket]['overlays'] += 1

            _add(all_horses_data)
            if is_top_pick:
                _add(top_pick_data)

    def build_results(bucket_data, scope):
        results = []
        for name, _, _ in BUCKETS:
            data = bucket_data[name]
            n = data['appearances']
            if n < 10:
                continue

            wins        = data['wins']
            strike_rate = wins / n * 100
            roi         = sum(data['roi_contributions']) / n * 100
            avg_sp      = float(np.mean(data['sps']))
            avg_slope   = float(np.mean(data['slopes']))

            pred_sps = data['predicted_sps']
            avg_predicted_sp = round(float(np.mean(pred_sps)), 2) if pred_sps else None
            overlay_pct      = round(data['overlays'] / len(pred_sps) * 100, 1) if pred_sps else None

            results.append({
                'trajectory':        name,
                'scope':             scope,
                'appearances':       n,
                'wins':              wins,
                'strike_rate':       round(strike_rate, 1),
                'roi':               round(roi, 1),
                'avg_sp':            round(avg_sp, 2),
                'avg_slope':         round(avg_slope, 2),
                'avg_predicted_sp':  avg_predicted_sp,
                'overlay_pct':       overlay_pct,
            })
        return results

    all_results      = build_results(all_horses_data, 'all_horses')
    top_pick_results = build_results(top_pick_data,   'top_pick')
    combined         = all_results + top_pick_results

    log.info(f"Momentum all_horses: {sum(1 for r in all_results if r['appearances'] > 0)} buckets")
    log.info(f"Momentum top_pick:   {sum(1 for r in top_pick_results if r['appearances'] > 0)} buckets")
    return combined


ANALYZER_WEIGHTS = {
    'last_margin': 'Up to ±25 pts',
    'last_sp': 'Up to ±50 pts',
    'last_position': 'Up to ±25 pts',
    'career_win_rate': '+10 pts if 40%+',
    'distance_change': '±8 pts',
    'class_change': 'Up to ±20 pts (capped)',
    'horse_weight': 'Up to ±15 pts vs race average',
    'weight_vs_avg': 'Up to ±15 pts',
    'weight_change': 'Up to ±15 pts',
    'running_position': 'Encoded 0-3',
    'jockey_sr': 'Up to +20/-12 pts',
    'trainer_sr': 'Up to +10/-10 pts',
    'horse_age': 'Up to ±60 pts',
    'horse_sex': 'Up to +25 pts (Colt system)',
    'pfai_score': 'Blended 30% into final score',
}


def generate_feature_recommendations(importance_sorted):
    """Compare RF feature importance with current analyzer weights."""
    recommendations = []

    for rank, (feature, importance) in enumerate(importance_sorted.items(), 1):
        current_weight = ANALYZER_WEIGHTS.get(feature, 'Not directly scored — new feature')

        if importance > 0.08:
            importance_label = 'VERY HIGH'
        elif importance > 0.05:
            importance_label = 'HIGH'
        elif importance > 0.03:
            importance_label = 'MEDIUM'
        elif importance > 0.01:
            importance_label = 'LOW'
        else:
            importance_label = 'VERY LOW'

        not_scored = 'Not directly scored' in current_weight

        if importance > 0.05 and not_scored:
            rec = 'HIGH IMPACT but not directly scored — consider adding explicit scoring'
        elif importance > 0.05:
            rec = 'High predictive power — current scoring appears appropriate'
        elif importance < 0.005 and not not_scored:
            rec = 'Low predictive power — consider reducing weight in analyzer'
        elif importance == 0.0 and not not_scored:
            rec = 'ZERO importance — feature may not be populated or fully redundant'
        else:
            rec = 'Moderate predictive power — current scoring reasonable'

        recommendations.append({
            'feature_name': feature,
            'importance_score': round(float(importance), 6),
            'importance_rank': rank,
            'importance_label': importance_label,
            'current_analyzer_weight': current_weight[:200],
            'recommendation': rec
        })

    return recommendations


MIN_VALIDATION_BETS = int(os.environ.get('ML_MIN_VALIDATION_BETS', '100'))
# How far a challenger must beat the Champion Score before it takes over.
# Champion Score (v9) is led by -1000 x race log loss vs the market, and the
# weekly ablation retrains the SAME model with a different random seed to see
# how far that number moves on luck alone: about 0.0028, i.e. 2.8 points
# (run 284, 10 Nov 2026). The old margin of 1.0 sat inside that noise, so a
# lucky retrain could replace the production model. 3.0 sits just above it.
PROMOTION_SELECTION_SCORE_EDGE = float(os.environ.get('ML_PROMOTION_SELECTION_SCORE_EDGE', '3.0'))
PROMOTION_ROI_EDGE_PCT = 3.0  # Legacy display only; promotion is Champion Score based.
PROMOTION_SR_TOLERANCE_PCT = 2.0
LARGE_PROMOTION_ROI_EDGE_PCT = float(os.environ.get('ML_LARGE_PROMOTION_ROI_EDGE_PCT', '10.0'))
CHAMPION_ROLLBACK_RETENTION_DAYS = int(os.environ.get('ML_CHAMPION_ROLLBACK_RETENTION_DAYS', '30'))
# 1.0% is below what even a random top-pick in a typical field would score, so it
# only ever rejected a totally broken model. Raised to a floor that's still well
# below normal top-pick strike rates (so genuine value/longshot-leaning models
# aren't blocked) but actually screens out degenerate models.
# Dec 2026: 0 by default. A 15% floor let a favourite-picker through and
# blocked a model backing $6-$8 value runners (they win 12-15% of the time).
# Champion Score already judges accuracy against the market.
MIN_PROMOTION_STRIKE_RATE_PCT = float(os.environ.get('ML_MIN_PROMOTION_STRIKE_RATE_PCT', '0.0'))
# Least weight a market blend may give the model's own view. A blend at 0 is
# the starting price with nothing of the model left in it: it scored a race
# log loss gap of exactly 0 and so beat every real model by default, which is
# how a pure market copy became champion on 17 Nov 2026.
MIN_MODEL_BLEND_WEIGHT = float(os.environ.get('ML_MIN_MODEL_BLEND_WEIGHT', '0.05'))
# Leave missing inputs as missing (Dec 2026). Filling them with the training
# median made "no data" look like "an average horse". Much of the data exists
# only for recent races (the PF form feed covers about a quarter of them), so
# old and new rows meant different things. The tree models read gaps
# natively; the neural net imputes inside its own pipeline.
NATIVE_MISSING = os.environ.get('ML_NATIVE_MISSING', '1').strip().lower() not in ('0', 'false', 'no', 'off')

# ── Walk-forward methodology constants (pipeline-wide, not per-run) ────────
# Every model compared against every other model (RF/XGBoost/LightGBM/CatBoost,
# the ensemble, and grid-search Track D) must use the SAME fold count and the
# same embargo, or roi_std / Champion Score comparisons across runs/models are
# not apples-to-apples. Fix these as constants instead of literals scattered
# across call sites so a future change to methodology can't silently apply to
# only some candidates in a run.
# 5 since Dec 2026: the Champion Score rested on 3 noisy numbers.
WALK_FORWARD_N_SPLITS = int(os.environ.get('ML_WALK_FORWARD_N_SPLITS', '5'))
# Row-count gap purged between a fold's training prefix and its test slice
# (sklearn TimeSeriesSplit's `gap`). Data is chronologically sorted one row
# per horse-per-race, so this approximates a purge/embargo window that keeps
# the same horse/trainer/jockey's adjacent-day form from leaking across the
# train/validation boundary within a fold.
WALK_FORWARD_EMBARGO_ROWS = int(os.environ.get('ML_WALK_FORWARD_EMBARGO_ROWS', '50'))
# A champion promoted before walk-forward scoring existed (or one whose
# history is missing folds for some other reason) must not keep "active
# champion" status indefinitely with an un-penalised score — see the
# walk_forward_fold_count invariant enforced in save_best_model_to_db.
MIN_WALK_FORWARD_FOLDS = int(os.environ.get('ML_MIN_WALK_FORWARD_FOLDS', '2'))
# Walk-forward gives only WALK_FORWARD_N_SPLITS (few, noisy) fold-level ROI
# samples, so a strict p<0.05 significance bar would reject almost every
# challenger on sample-size grounds alone. This is a deliberately permissive
# but real floor: it still blocks promotions whose fold-level improvement is
# statistically indistinguishable from noise, layered on top of (not instead
# of) the fixed Champion Score edge above.
PROMOTION_MAX_BOOTSTRAP_P_VALUE = float(os.environ.get('ML_PROMOTION_MAX_P_VALUE', '0.25'))
MODEL_VERSION = os.environ.get('ML_MODEL_VERSION', datetime.utcnow().strftime('%Y%m%d'))
SCORING_FORMULA_VERSION = 'champion_score_v9_log_loss_led'
# Sanity bound for a recomputed Champion Score, used only by the fallback
# promotion path. Every real score on record sits in the low-to-mid 40s, so
# this is roughly 4x headroom over anything legitimately observed — wide
# enough that no honest model is ever excluded, narrow enough that a
# corrupted metrics blob cannot win the fallback by sheer magnitude. Model 81
# scored 2,030,782,877.129 off one contaminated field and was promoted
# unopposed because "highest score wins" had no floor or ceiling under it.
PLAUSIBLE_CHAMPION_SCORE_RANGE = (-200.0, 200.0)
REQUIRED_SELECTION_METRIC_COMPONENTS = (
    'roi',
    'strike_rate',
    'log_loss',
    'race_log_loss',
    'brier_score',
    'calibration',
    'stability',
    'walk_forward',
)


class ChampionComparisonBlocked(RuntimeError):
    """Raised when a stored champion cannot be compared to current challengers."""


def _stamp_selection_metrics(metrics):
    stamped = dict(metrics or {})
    stamped['scoring_formula_version'] = SCORING_FORMULA_VERSION
    if stamped.get('selection_score') is None:
        score = _selection_score_from_metrics(stamped, force_recompute=True)
        if score is not None:
            stamped['selection_score'] = score
    return stamped


def _missing_selection_metric_components(metrics):
    return [key for key in REQUIRED_SELECTION_METRIC_COMPONENTS if key not in (metrics or {})]


def _assert_champion_comparable(champion_id, champion_metrics, run_id=None, conn=None):
    missing = _missing_selection_metric_components(champion_metrics)
    stored_version = (champion_metrics or {}).get('scoring_formula_version')
    errors = []
    if missing:
        errors.append(f"missing raw metric component(s): {', '.join(missing)}")
    if stored_version != SCORING_FORMULA_VERSION:
        errors.append(
            f"scoring_formula_version={stored_version or 'missing'} does not match current "
            f"{SCORING_FORMULA_VERSION}"
        )
    if errors:
        message = (
            f"Active champion id={champion_id} is not comparable to current challengers: "
            f"{'; '.join(errors)}. Run a full champion re-validation before making promotion decisions."
        )
        log.error(message)
        if conn is not None:
            record_pipeline_alert(
                conn, 'champion_scoring_formula_mismatch',
                message=message, severity='blocking', run_id=run_id,
            )
        raise ChampionComparisonBlocked(message)


def _model_era_mismatch(model_metrics, model_features, live_feature_names=None):
    """Why a stored model predates the current pipeline era, or None if it doesn't.

    A Champion Score is only meaningful against models scored by the same
    formula on the same feature contract. Every model on record before this
    release fails both tests: scoring_formula_version is NULL on all of them
    and their artifacts carry 146 features against today's live contract of
    207. Ranking those by combined_score and promoting the top one — which is
    all the fallback path does once it has a pool — compares numbers produced
    under rules that no longer exist, and the model it picks would then be
    median-filling ~60 features it was never trained on, on every live race.

    This is deliberately a hard exclusion rather than a penalty: an old-era
    model isn't a worse candidate, it's an unmeasured one, and the fallback
    path has no incumbent to beat and no edge bar to clear, so "unmeasured"
    must mean "ineligible". Any future promotion path that picks a model off
    the shelf rather than out of the current run should call this first.
    """
    reasons = []
    stored_version = (model_metrics or {}).get('scoring_formula_version')
    if stored_version != SCORING_FORMULA_VERSION:
        reasons.append(
            f"scoring_formula_version={stored_version or 'missing'} does not match the current "
            f"{SCORING_FORMULA_VERSION} (its stored score was produced by rules that no longer apply)"
        )
    if live_feature_names is None:
        live_feature_names = _live_scoring_feature_names()
    stored_features = [str(f) for f in (model_features or [])]
    if not stored_features:
        reasons.append("artifact has no persisted feature list, so it cannot score a live race at all")
    elif live_feature_names is not None:
        live_set = {str(name) for name in live_feature_names}
        stored_set = set(stored_features)
        missing = sorted(live_set - stored_set)
        unknown = sorted(stored_set - live_set - set(_live_optional_feature_names()))
        if missing or unknown:
            detail = (
                f"feature contract mismatch: artifact carries {len(stored_set)} feature(s) against the "
                f"current live contract's {len(live_set)}"
            )
            if missing:
                detail += f"; {len(missing)} live feature(s) it was never trained on, e.g. {missing[:3]}"
            if unknown:
                detail += f"; {len(unknown)} feature(s) live scoring cannot generate, e.g. {unknown[:3]}"
            reasons.append(detail)
    return '; '.join(reasons) or None


def record_pipeline_alert(conn, alert_key, message, severity='warning', run_id=None):
    """Open (or refresh) a durable pipeline alert. Idempotent: an already-open
    alert with the same alert_key just gets its message/timestamp refreshed
    rather than spawning a duplicate row, so a condition that persists across
    many nightly runs shows up as one ongoing alert, not one row per run."""
    existing = conn.execute(text("""
        SELECT id FROM ml_pipeline_alerts WHERE alert_key = :key AND resolved_at IS NULL LIMIT 1
    """), {'key': alert_key}).fetchone()
    if existing:
        conn.execute(text("""
            UPDATE ml_pipeline_alerts SET message = :message, severity = :severity, run_id = :run_id, updated_at = NOW()
            WHERE id = :id
        """), {'id': existing[0], 'message': message, 'severity': severity, 'run_id': run_id})
    else:
        conn.execute(text("""
            INSERT INTO ml_pipeline_alerts (alert_key, severity, message, run_id)
            VALUES (:key, :severity, :message, :run_id)
        """), {'key': alert_key, 'severity': severity, 'message': message, 'run_id': run_id})


def resolve_pipeline_alert(conn, alert_key):
    """Close any open alert for alert_key (no-op if none is open)."""
    conn.execute(text("""
        UPDATE ml_pipeline_alerts SET resolved_at = NOW(), updated_at = NOW()
        WHERE alert_key = :key AND resolved_at IS NULL
    """), {'key': alert_key})


def _walk_forward_fold_count(metrics):
    """Number of completed walk-forward folds recorded in a metrics dict, 0 if none."""
    if not metrics:
        return 0
    folds = (metrics.get('walk_forward') or {}).get('folds') or []
    return len([f for f in folds if f.get('bets', 0)])


def can_become_champion(model_metrics: dict) -> tuple[bool, str]:
    """A model may only become active champion if it already has enough
    walk-forward fold data on record. This makes the champion invariant a
    promotion-time gate rather than a warning discovered after activation.
    """
    fold_count = _walk_forward_fold_count(model_metrics)
    if fold_count < MIN_WALK_FORWARD_FOLDS:
        return False, (
            f"Cannot promote: model has {fold_count} walk-forward fold(s), "
            f"needs >= {MIN_WALK_FORWARD_FOLDS}. Run walk-forward evaluation "
            f"on this model before it can become champion."
        )
    return True, ""


def _validation_windows_overlap_note(challenger_window, champion_window):
    """Compare two models' stored validation_period ({'start','end','cutoff'}
    date-ISO-string dicts, as attached by run_model_competition) and report
    whether they cover overlapping date ranges.

    Returns (True, "") when comparable (either window is missing/unparseable,
    which just means "can't tell — assume comparable" rather than manufacture
    a false alarm; or the ranges genuinely overlap). Returns (False, note)
    when both windows are present, parseable, and provably disjoint — the
    Champion Score comparison is judging two models against non-overlapping
    slices of history, which the fixed Champion Score margin and bootstrap
    significance gate don't account for.
    """
    def _parse(window):
        if not window:
            return None
        start, end = window.get('start'), window.get('end')
        if not start or not end:
            return None
        try:
            return date.fromisoformat(start), date.fromisoformat(end)
        except (TypeError, ValueError):
            return None

    c = _parse(challenger_window)
    h = _parse(champion_window)
    if c is None or h is None:
        return True, ""
    c_start, c_end = c
    h_start, h_end = h
    if c_start > h_end or h_start > c_end:
        return False, (
            f"validation windows do not overlap: challenger={c_start.isoformat()}..{c_end.isoformat()} "
            f"champion={h_start.isoformat()}..{h_end.isoformat()} — scores were computed on non-comparable "
            "out-of-sample periods"
        )
    return True, ""


def _snapshot_coverage_gap_note(challenger_metrics, champion_metrics):
    """Compare a challenger's and the stored champion's jockey/trainer
    point-in-time snapshot coverage (jockey_snapshot_coverage_pct /
    trainer_snapshot_coverage_pct in selection_metrics — see
    build_training_set's "Snapshot coverage" log line) and report whether the
    gap is wide enough that comparing their validation ROI is misleading.

    strike_rate_snapshots only started accumulating on 2026-07-21, so the
    fraction of training rows getting a real dated jockey/trainer strike rate
    (vs falling back to the current snapshot) grows run over run. A challenger
    trained with much higher coverage than the champion it's being compared
    against saw meaningfully less look-ahead leakage, so an apparent ROI
    edge (or deficit) can be that closing gap rather than a genuinely better
    (or worse) model.

    Returns (True, "") when comparable (either side's coverage is missing —
    can't tell, not a false alarm — or both gaps are within
    SNAPSHOT_COVERAGE_GAP_TOLERANCE_PCT). Returns (False, note) otherwise.
    Same pattern as _validation_windows_overlap_note: this does not block
    promotion, it only makes a non-comparable comparison visible instead of
    silent.
    """
    def _get(metrics, key):
        val = (metrics or {}).get(key)
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    gaps = []
    for label, key in (('jockey', 'jockey_snapshot_coverage_pct'), ('trainer', 'trainer_snapshot_coverage_pct')):
        challenger_pct = _get(challenger_metrics, key)
        champion_pct = _get(champion_metrics, key)
        if challenger_pct is None or champion_pct is None:
            continue
        if abs(challenger_pct - champion_pct) > SNAPSHOT_COVERAGE_GAP_TOLERANCE_PCT:
            gaps.append(f"{label} coverage champion={champion_pct:.1f}% challenger={challenger_pct:.1f}%")

    if not gaps:
        return True, ""
    return False, (
        f"snapshot coverage differs by more than {SNAPSHOT_COVERAGE_GAP_TOLERANCE_PCT:.1f}pp: {'; '.join(gaps)} "
        "— jockey_sr/trainer_sr point-in-time coverage is still growing as strike_rate_snapshots backfills, "
        "so validation ROI is not directly comparable"
    )


def _paired_bootstrap_p_value(challenger_fold_rois, champion_fold_rois, n_resamples=2000, seed=42):
    """One-sided paired bootstrap p-value for "challenger's per-fold ROI is
    really higher than champion's", used as a statistical-significance gate
    alongside the fixed Champion Score margin (PROMOTION_SELECTION_SCORE_EDGE).

    Only meaningful when both fold-ROI series come from the SAME fold
    boundaries (guaranteed by WALK_FORWARD_N_SPLITS/WALK_FORWARD_EMBARGO_ROWS
    being pipeline-wide constants rather than per-run choices) and there are
    at least 2 paired folds; returns None otherwise, meaning "can't be
    computed" rather than "definitely not significant" — callers should treat
    None as "skip this gate", not as a rejection.
    """
    n = min(len(challenger_fold_rois or []), len(champion_fold_rois or []))
    if n < 2:
        return None
    a = np.asarray(challenger_fold_rois, dtype=float)
    b = np.asarray(champion_fold_rois, dtype=float)
    diff = a[:n] - b[:n]
    rng = np.random.default_rng(seed)
    resample_idx = rng.integers(0, n, size=(n_resamples, n))
    resampled_means = diff[resample_idx].mean(axis=1)
    # Fraction of bootstrap resamples where the mean improvement is <= 0 —
    # i.e. how often resampling the observed fold-level differences fails to
    # show any real improvement at all. Lower = more confident the challenger
    # genuinely beats the champion rather than winning on 1-2 lucky folds.
    return float(np.mean(resampled_means <= 0.0))


def _fold_market_skill(walk_forward):
    """Per-fold skill vs the market: minus race_log_loss_vs_market (higher = better).

    Folds with no bets or no log loss are skipped, keeping the order of the rest.
    """
    out = []
    for fold in ((walk_forward or {}).get('folds') or []):
        gap = fold.get('race_log_loss_vs_market')
        if fold.get('bets', 0) and gap is not None and np.isfinite(float(gap)):
            out.append(-float(gap))
    return out


def _selection_score_from_metrics(metrics, force_recompute=False):
    """Defined out-of-sample Champion Score; ROI alone must never promote.

    force_recompute=True skips the cached metrics['selection_score'] shortcut
    and rebuilds the score from its raw components under the CURRENT formula.
    Needed when comparing a stored champion (whose selection_score was frozen
    at promotion time, possibly under an older formula version) against a
    freshly-scored challenger — otherwise the champion keeps whatever number
    it was promoted with forever, even after the scoring rule changes.
    """
    if not metrics:
        return None
    # A recompute is only meaningful if we actually have the raw components
    # (roi, etc.) to rebuild from — some old/minimal records only ever stored
    # the final selection_score with nothing underneath it. In that case
    # "recomputing" would just zero everything out, which is worse than
    # trusting the one number we do have.
    can_recompute = 'roi' in metrics
    if metrics.get('selection_score') is not None and (not force_recompute or not can_recompute):
        return float(metrics['selection_score'])
    stability = metrics.get('stability') or {}
    calibration = metrics.get('calibration') or {}
    walk_forward = metrics.get('walk_forward') or {}
    holdout_roi = float(metrics.get('roi', 0.0) or 0.0)
    # A/E ratio replaces strike_rate in the score. Strike rate on its own
    # rewards hitting lots of short-priced winners regardless of whether
    # they were profitable. A/E (actual wins / expected wins from the
    # market's own odds) measures real edge instead. Neutral value is 1.0;
    # scaled by 10 so it sits on the same order of magnitude as ROI rather
    # than dominating it the way strike_rate (a 0-100 number) used to.
    a_e_ratio = metrics.get('a_e_ratio')
    a_e_component = ((float(a_e_ratio) - 1.0) * 10.0) if a_e_ratio is not None else 0.0
    stability_penalty = abs(float(stability.get('roi_last_100', holdout_roi) or holdout_roi) - holdout_roi) + abs(float(stability.get('roi_last_250', holdout_roi) or holdout_roi) - holdout_roi)
    # A single 80/20 chronological holdout is a thin, high-variance sample: a
    # real production run found every candidate showing +30-38% ROI on its
    # holdout while EVERY walk-forward fold on nearly the same tail-end data
    # (93% overlapping rows) was negative, because a handful of long-priced
    # winners near the split boundary can flip the whole holdout's sign. Trust
    # the average of several independent out-of-sample folds far more than the
    # single holdout number. When walk-forward data is missing entirely (e.g. a
    # champion promoted before this metric existed), do NOT fall back to the
    # holdout ROI as a stand-in — that would let an unvalidated model keep the
    # benefit of the one number we know is unreliable on its own. Assume no
    # demonstrated out-of-sample edge (0.0) instead, which is the conservative
    # prior for "we have no walk-forward evidence this holds up."
    fold_rois = [float(f.get('roi', 0.0) or 0.0) for f in (walk_forward.get('folds') or []) if f.get('bets', 0)]
    has_walk_forward = len(fold_rois) > 0
    walk_forward_mean_roi = float(np.mean(fold_rois)) if has_walk_forward else 0.0
    # When EVERY fold is negative, the holdout ROI has been actively
    # contradicted by every honest out-of-sample test we have, so it must not
    # buy the model any credit at all. Model 81 is the worked example: a
    # headline holdout ROI of +50.6% against folds of -2.7%, -14.3% and -6.8%
    # still collected 0.3 * 50.6 = +15.2 points of Champion Score, which was
    # most of the reason it looked promotable. The holdout keeps its weight
    # only where it can lower the score (min() below): a holdout WORSE than
    # the folds is agreeing with them, and dropping it there would launder a
    # bad number into a better score. So: the holdout can hurt, never help,
    # once every fold has disagreed with it. This is now the ONLY all-folds-
    # negative rule left anywhere in promotion: the hard vetoes that rejected
    # such a model outright — in save_best_model_to_db and in
    # ensure_champion_exists_after_run's fallback — have both been removed,
    # because in a pipeline where no candidate yet has an edge they rejected
    # the entire field, every night and from every path. This one is not a
    # veto and does not have that failure mode: it denies an all-negative-fold
    # model the credit of a rosy holdout, then lets it compete on its fold ROI
    # like anything else. It governs every comparison and the fallback path
    # too, which is why fold evidence still decides who wins even though fold
    # sign no longer disqualifies anyone.
    all_folds_negative = has_walk_forward and all(r <= 0.0 for r in fold_rois)
    if not has_walk_forward:
        blended_roi = 0.3 * holdout_roi
    elif all_folds_negative:
        blended_roi = min(walk_forward_mean_roi, (0.3 * holdout_roi) + (0.7 * walk_forward_mean_roi))
    else:
        blended_roi = (0.3 * holdout_roi) + (0.7 * walk_forward_mean_roi)
    walk_forward_penalty = float(walk_forward.get('roi_std', 0.0) or 0.0)
    # Probability quality is judged on whole races: how much of each race the
    # model gave the runner that actually won, measured against what the
    # FLB-corrected market gave that same runner (race_log_loss_vs_market,
    # nats per race; negative = better than the market). Per-horse log loss
    # scored every runner as its own yes/no question, which is not what a race
    # is — one winner, everyone else losing to it. It is still used for a
    # record that predates the race-level metric, so such a record is scored
    # by the rule it was measured under rather than handed a free zero; the
    # version bump means any such record is re-validated before it competes.
    # v9 (Oct 2026): accuracy against the market decides, ROI only nudges.
    #
    # ROI on a few hundred top-pick bets is mostly luck: the live Kelly table
    # and run 276's alpha grid (fold scores jumping several points between
    # neighbouring blend weights) both showed it. Race log loss vs the
    # FLB-corrected market uses every runner in every race, so it is far less
    # noisy, and it is the thing a model must win before any staking can work.
    #
    # Same out-of-sample rules as the ROI used to get: walk-forward folds count
    # 70%, the single holdout 30%; with no folds the holdout is shrunk toward
    # the market (x0.3); when every fold is worse than the market the holdout
    # may lower the score but never raise it.
    #
    # Scale: 0.01 nats per race better than the market = +10 points.
    # ROI is kept at a tenth (30% ROI = 3 points) so a tie still prefers the
    # model that made money. The Kelly simulation term is gone: it was ROI
    # noise compounded.
    fold_gaps = [
        float(f['race_log_loss_vs_market']) for f in (walk_forward.get('folds') or [])
        if f.get('bets', 0) and f.get('race_log_loss_vs_market') is not None
        and np.isfinite(float(f['race_log_loss_vs_market']))
    ]
    holdout_gap = metrics.get('race_log_loss_vs_market')
    holdout_gap = float(holdout_gap) if holdout_gap is not None and np.isfinite(float(holdout_gap)) else None
    calibration_penalty = float(calibration.get('expected_calibration_error', 0.0) or 0.0) * 100.0
    if fold_gaps or holdout_gap is not None:
        if fold_gaps:
            mean_fold_gap = float(np.mean(fold_gaps))
            if holdout_gap is None:
                gap = mean_fold_gap
            elif all(g > 0.0 for g in fold_gaps):
                gap = max(mean_fold_gap, (0.3 * holdout_gap) + (0.7 * mean_fold_gap))
            else:
                gap = (0.3 * holdout_gap) + (0.7 * mean_fold_gap)
        else:
            gap = 0.3 * holdout_gap
        gap_std = float(np.std(fold_gaps, ddof=0)) if len(fold_gaps) > 1 else 0.0
        return float(-1000.0 * gap - 500.0 * gap_std + 0.1 * blended_roi - calibration_penalty)
    # A record from before race-level log loss existed: score it the old way so
    # it is not handed a free zero (the version bump re-validates it anyway).
    probability_penalty = float(metrics.get('log_loss', 0.0) or 0.0) * 10.0
    legacy_penalty = probability_penalty + (float(metrics.get('brier_score', 0.0) or 0.0) * 25.0) + calibration_penalty
    return float(blended_roi + a_e_component - legacy_penalty - (0.05 * stability_penalty) - (1.0 * walk_forward_penalty))


def _promotion_rule_text():
    return (
        f"Promote only if the completed run's overall winner has at least {MIN_VALIDATION_BETS} validation bets, "
        f"strike rate >= {MIN_PROMOTION_STRIKE_RATE_PCT:.1f}%, a live-computable feature contract, at least "
        f"{MIN_WALK_FORWARD_FOLDS} walk-forward folds, and Champion Score "
        f"> active Champion Score + {PROMOTION_SELECTION_SCORE_EDGE:.3f}. "
        "Neither validation ROI nor any walk-forward fold is required to be positive: the best-scoring "
        "eligible candidate by Champion Score wins promotion whether its ROI and folds are positive or "
        "negative. "
        "Champion Score is stored internally as selection_score and (v9) equals "
        "-1000 x race-level log loss versus the FLB-corrected market (mean -log P(actual winner) per race, "
        "model minus market; 0.3 x holdout + 0.7 x mean walk-forward fold, the holdout only able to lower "
        "the score when every fold is worse than the market, and shrunk x0.3 with no folds) "
        "- 500 x the cross-fold std of that gap + 0.1 x ROI (0.3 x holdout + 0.7 x mean fold) "
        "- 100 x expected calibration error. 0.01 nats per race better than the market = +10 points. "
        "The paired bootstrap compares fold log loss vs the market (fold ROI only when log loss is missing). "
        "a model with no walk-forward evidence gets no credit for its holdout beyond a 0.3x weight. "
        "ROI alone is never sufficient, and a negative ROI is not by itself disqualifying."
    )
RF_BEST_ARTIFACT_NAME = 'form_analyst_best_random_forest.pkl'
LEGACY_RF_BEST_ARTIFACT_NAME = 'form_analyst_best.pkl'


def _predict_win_scores(model, X, race_ids=None):
    """Return comparable win-likelihood scores for classifiers or regressors.

    race_ids: which race each row of X belongs to. Only a race-grouped ranker
    needs it — its scores are softmaxed within a race — but it is passed
    wherever it is known, so no call site has to know which candidates are
    ranker-backed. set_race_context is a no-op for everything else.
    """
    if race_ids is not None:
        set_race_context(model, race_ids)
    try:
        if hasattr(model, 'predict_proba'):
            proba = np.asarray(model.predict_proba(X), dtype=float)
            if proba.ndim == 2 and proba.shape[1] > 1:
                return proba[:, 1]
            return proba.ravel()
        return np.asarray(model.predict(X), dtype=float)
    finally:
        if race_ids is not None:
            # The context describes one call's rows, not the model, so it must
            # not survive into the next call with a different X.
            set_race_context(model, None)


def _fit_candidate(model, X, y, race_ids=None):
    """Fit a candidate, giving a race-grouped ranker the grouping it needs.

    The ranker's fit() takes a group array the other candidates' do not, which
    is why it cannot share their fit call unchanged. Routing every fit through
    here means the difference is expressed once instead of at each of the five
    places a candidate gets fitted.
    """
    if race_ids is not None:
        set_race_context(model, race_ids)
    try:
        model.fit(X, y)
    finally:
        if race_ids is not None:
            set_race_context(model, None)
    return model



def _calibration_summary(y_true, pred, bins=10):
    frame = pd.DataFrame({'y': np.asarray(y_true, dtype=int), 'pred': np.asarray(pred, dtype=float)})
    frame['bin'] = pd.cut(frame['pred'], bins=np.linspace(0.0, 1.0, bins + 1), include_lowest=True)
    grouped = frame.groupby('bin', observed=False).agg(count=('y', 'size'), avg_pred=('pred', 'mean'), observed_rate=('y', 'mean'))
    grouped = grouped[grouped['count'] > 0].fillna(0.0)
    if grouped.empty:
        return {'expected_calibration_error': 0.0, 'max_calibration_error': 0.0, 'bins': []}
    errors = (grouped['avg_pred'] - grouped['observed_rate']).abs()
    weights = grouped['count'] / grouped['count'].sum()
    return {
        'expected_calibration_error': float((errors * weights).sum()),
        'max_calibration_error': float(errors.max()),
        'bins': [
            {
                'range': str(idx),
                'count': int(row['count']),
                'avg_pred': float(row['avg_pred']),
                'observed_rate': float(row['observed_rate']),
            }
            for idx, row in grouped.iterrows()
        ],
    }


def _attach_model_metadata(model, model_type, model_name, run_id, artifact_filename, feature_names, metrics):
    stamped_metrics = _stamp_selection_metrics(metrics or {})
    model._form_analyst_algorithm = model_type
    model._form_analyst_model_type = model_type
    model._form_analyst_model_name = model_name
    model._form_analyst_training_run_id = run_id
    model._form_analyst_artifact_filename = artifact_filename
    model._form_analyst_model_version = MODEL_VERSION
    model._form_analyst_build_metadata = {
        'artifact_filename': artifact_filename,
        'model_version': MODEL_VERSION,
        'scoring_formula_version': SCORING_FORMULA_VERSION,
        'training_run_id': run_id,
        'built_at': datetime.utcnow().isoformat(),
        # The validated market-blend weight, when this candidate has one. It is
        # already an attribute on the artifact (which is what ml_predict reads);
        # recording it here too means a stored build-metadata blob says on its
        # own face whether the model it describes blends with the market.
        'market_blend_alpha': getattr(model, MARKET_BLEND_ALPHA_ATTR, None),
        'market_blend_beta': getattr(model, MARKET_BLEND_BETA_ATTR, None),
    }
    model._form_analyst_expected_features = list(feature_names)
    # Trained with pf_* features keyed on today's race (see load_pf_race_lookups).
    # Live scoring only feeds real pf_* values to models carrying this.
    model._form_analyst_pf_lookup_version = PF_LOOKUP_VERSION
    model._form_analyst_selection_metrics = stamped_metrics
    # Same pattern as _form_analyst_feature_medians: stamp the training run's
    # jockey/trainer snapshot coverage onto the artifact itself so it travels
    # with the pkl, not just the DB row — see build_training_set's
    # "Snapshot coverage" log line for what these mean.
    model._form_analyst_snapshot_coverage = {
        'jockey_snapshot_coverage_pct': stamped_metrics.get('jockey_snapshot_coverage_pct'),
        'trainer_snapshot_coverage_pct': stamped_metrics.get('trainer_snapshot_coverage_pct'),
    }
    if getattr(model, 'feature_names_in_', None) is None:
        model.feature_names_in_ = np.asarray(list(feature_names))
    return model


def _live_optional_feature_names():
    """Inputs live scoring can generate that only some models use.

    The market-offset column is built from the live odds feed in ml_predict
    (from the starting price in training). A model may carry it or not; its
    absence never makes a model "missing" a live feature.
    """
    return [MARKET_OFFSET_COL]


def _live_scoring_feature_names():
    """Ordered feature names the LIVE scorer (ml_predict.py) can generate.

    This is the other half of the feature contract: training columns matching
    the artifact is necessary but not sufficient — a candidate whose features
    live scoring cannot compute would pass every training-side check and then
    fail (or median-fill its new signal away) on every real meeting. Returns
    None when ml_predict can't be imported (log-and-skip rather than fail the
    whole nightly run on an import quirk).
    """
    try:
        from ml_predict import FEATURE_NAMES as live_feature_names
        return [str(name) for name in live_feature_names]
    except Exception as e:
        log.warning(
            "Could not import the live scoring feature contract from ml_predict "
            "(%s); skipping the live-generatability check.", e,
        )
        return None


def _stored_feature_list(model):
    """The feature list persisted on an artifact, or None when it has none.

    An artifact with no (or an empty) stored feature list cannot score a
    single live race: ml_predict._assert_live_feature_contract raises
    "ML feature contract failed: model artifact has no persisted feature
    list" before it ever reaches predict(). Treat missing and empty
    identically — both are equally unusable in production.
    """
    stored = getattr(model, 'feature_names_in_', None)
    if stored is None:
        stored = getattr(model, '_form_analyst_expected_features', None)
    if stored is None:
        return None
    stored = list(stored)
    return stored or None


def _artifact_feature_contract_ok(model, feature_names):
    """True when the artifact's stored features match this run's training
    columns AND live scoring can actually generate every one of them.

    Live generation is checked as a set (live may lawfully generate a
    superset, and inference reindexes to the artifact's stored order), while
    the artifact-vs-training check stays exact-order.
    """
    stored = getattr(model, 'feature_names_in_', None)
    if stored is None:
        stored = getattr(model, '_form_analyst_expected_features', None)
    if stored is None:
        return False
    feature_names = [str(x) for x in list(feature_names)]
    if [str(x) for x in list(stored)] != feature_names:
        return False
    live_names = _live_scoring_feature_names()
    if live_names is None:
        return True
    live_allowed = set(live_names) | set(_live_optional_feature_names())
    not_live_computable = [name for name in feature_names if name not in live_allowed]
    if not_live_computable:
        log.error(
            "Feature contract failure: %s training feature(s) cannot be generated by live "
            "scoring (ml_predict.py) and would be silently median-filled on every real "
            "meeting: %s. Wire them into ml_predict.extract_features before letting a "
            "model trained on them compete for champion.",
            len(not_live_computable), not_live_computable,
        )
        return False
    return True

KELLY_FRACTION_MULTIPLIER = float(os.environ.get('ML_KELLY_FRACTION_MULTIPLIER', '0.5'))
# Cap on the TOTAL fraction of bankroll committed to a single race across every
# runner backed in it. The old ML_KELLY_MAX_STAKE_PCT capped one bet at a time,
# which no longer describes the allocation: the joint solver can back several
# runners in the same race, and what has to stay bounded is their sum.
KELLY_MAX_TOTAL_STAKE_PCT = float(os.environ.get('ML_KELLY_MAX_TOTAL_STAKE_PCT', '0.20'))


def _solve_joint_kelly(probs_odds, kelly_fraction_multiplier=KELLY_FRACTION_MULTIPLIER,
                       max_total_stake_pct=KELLY_MAX_TOTAL_STAKE_PCT):
    """Simultaneous Kelly allocation across the runners of one race.

    Thin wrapper over model_classes.solve_joint_kelly so nightly validation and
    ml_predict.py's live stake recommendations provably share one implementation
    of the maths — see the note above that function.
    """
    return solve_joint_kelly(probs_odds, kelly_fraction_multiplier, max_total_stake_pct)


def _simulate_joint_kelly_staking(eval_df, kelly_fraction_multiplier=KELLY_FRACTION_MULTIPLIER,
                                  max_total_stake_pct=KELLY_MAX_TOTAL_STAKE_PCT):
    """Bankroll simulation staking every runner the joint solver backs.

    The previous version bet a fixed fractional Kelly on the top pick alone,
    one race at a time. That is not what the staking plan actually is: runners
    in a race are mutually exclusive, so the correct allocation is solved
    across the whole field at once, and a race where nothing clears the
    solver's inclusion condition gets no bet at all. Runs alongside (not
    instead of) the flat-stake ROI metrics — a staking plan changes what those
    numbers mean in practice without changing model ranking.

    eval_df needs race_id, row_id, pred (win probability), sp (decimal odds)
    and won for EVERY runner, not just the per-race top pick.
    """
    bankroll = 1.0
    peak = 1.0
    max_drawdown_pct = 0.0
    ruined = False
    per_race_bet_counts = []

    if eval_df.empty:
        return {
            'bankroll_growth': 0.0, 'final_bankroll': 1.0, 'max_drawdown_pct': 0.0,
            'ruined': False, 'avg_horses_backed_per_race': 0.0, 'races_with_zero_bets': 0,
        }

    for _race_id, race_df in eval_df.groupby('race_id'):
        if bankroll <= 0.0:
            ruined = True
            break
        keyed = race_df.set_index('row_id')
        stakes = _solve_joint_kelly(
            list(zip(keyed.index, keyed['pred'], keyed['sp'])),
            kelly_fraction_multiplier, max_total_stake_pct,
        )
        per_race_bet_counts.append(len(stakes))
        if not stakes:
            continue
        race_profit = 0.0
        for row_id, stake_pct in stakes.items():
            row = keyed.loc[row_id]
            stake = bankroll * stake_pct
            race_profit += (stake * (row['sp'] - 1.0)) if row['won'] == 1 else -stake
        bankroll += race_profit
        peak = max(peak, bankroll)
        if peak > 0:
            max_drawdown_pct = max(max_drawdown_pct, (peak - bankroll) / peak)

    return {
        'bankroll_growth': float(bankroll - 1.0),
        'final_bankroll': float(bankroll),
        'max_drawdown_pct': float(max_drawdown_pct * 100.0),
        'ruined': bool(ruined),
        'avg_horses_backed_per_race': float(np.mean(per_race_bet_counts)) if per_race_bet_counts else 0.0,
        'races_with_zero_bets': int(sum(1 for count in per_race_bet_counts if count == 0)),
    }


# Every evaluation in this file reads the same closing SP as "the market", so
# the FLB correction is applied once, in one place, on the way in. Live scoring
# reads a live Ladbrokes snapshot instead — a different odds source through the
# same fair_probabilities() call, not a different correction.
def _flb_market_probabilities(eval_df):
    """FLB-corrected market win probability for every row of an eval frame.

    Returns a Series aligned to eval_df.index. Rows whose SP is missing or
    unusable come back as NaN — they contribute nothing to an expectation sum,
    which is the same treatment raw 1/SP gave a NaN price, so a partially
    priced race degrades exactly as it did before rather than failing.
    """
    probabilities, _z_values = fair_probabilities_by_race(
        eval_df['sp'].tolist(), eval_df['race_id'].tolist()
    )
    return pd.Series(
        [np.nan if p is None else p for p in probabilities],
        index=eval_df.index, dtype=float,
    )


def _log_flb_z_summary(sp_values, race_ids, label=""):
    """Summarise the Shin insider proportion across one set of races.

    Called once per Track E run rather than once per candidate: every
    candidate is scored on the same validation SPs, so their z values are the
    same numbers over and over and only the aggregate says anything.

    z near 0 on most races with occasional spikes is the healthy shape. A mean
    pinned at ~0 everywhere is the signature of prices that are not really a
    book — exactly the defect book_quality.py exists to gate — so
    market_probability.summarise_z warns on it here, at the point of
    measurement.
    """
    _probabilities, z_values = fair_probabilities_by_race(list(sp_values), list(race_ids))
    summary = summarise_z(z_values, label=label)
    if summary['races_solved']:
        log.info(
            "Favourite-longshot (Shin) correction%s: races_solved=%s mean_z=%.5f "
            "median_z=%.5f min_z=%.5f max_z=%.5f plausible_range=%.2f-%.2f in_range=%s",
            f" [{label}]" if label else "", summary['races_solved'], summary['mean_z'],
            summary['median_z'], summary['min_z'], summary['max_z'],
            summary['plausible_range'][0], summary['plausible_range'][1],
            summary.get('mean_z_in_plausible_range'),
        )
    else:
        log.info(
            "Favourite-longshot (Shin) correction%s: no race produced a solvable "
            "book (every race fell back to naive 1/SP normalisation).",
            f" [{label}]" if label else "",
        )
    return summary


# alpha for the model/market blend. NO_BLEND is the reference: at alpha = 1.0
# the market is ignored entirely and the candidate is exactly its unblended
# self, so it is handled by skipping the blend rather than by running a blend
# that would still renormalise the model's probabilities within each race.
NO_BLEND_ALPHA = 1.0


def _with_market_column(X, sp_values, race_ids):
    """X plus MARKET_OFFSET_COL: each runner's FLB-corrected market probability
    from its starting price (NaN where unpriced). Rows must align with
    sp_values and race_ids."""
    market, _z = fair_probabilities_by_race(list(sp_values), list(race_ids))
    out = X.copy()
    out[MARKET_OFFSET_COL] = np.array([np.nan if m is None else m for m in market], dtype=float)
    return out


def _blend_with_market(pred, fair_market_probs, race_ids, blend_alpha):
    """Apply the market blend to a model's raw per-runner probabilities.

    Returns `pred` unchanged when there is no blend to apply. Kept as one
    function so the holdout evaluation, the per-fold walk-forward evaluation
    and the selection-frame builder cannot drift apart on what "blended" means.

    The blend renormalises each race to sum to 1.0. Every candidate is now
    race-calibrated before it gets here (RaceConditionalLogit), so its own
    probabilities already sum to 1 and the renormalisation only absorbs the
    market's share — a blended variant differs from its base by the market and
    nothing else. An artifact from before that wrapper existed still emits
    per-horse numbers, and for it the renormalisation is doing both jobs.
    """
    if blend_weights(blend_alpha) is None:
        return pred
    return np.clip(
        blend_probabilities_by_race(pred, list(fair_market_probs), list(race_ids), blend_alpha),
        1e-6, 1 - 1e-6,
    )


def _race_level_log_loss_metrics(eval_df, fair_market_probs):
    """How much probability the model put on the horses that actually won.

    Per-horse log loss and Brier score treat every runner as its own yes/no
    question, which is not the question a race asks: exactly one runner wins,
    and a model is only as good as the share of the race it gave that runner.
    The race-level log loss is the mean of -log P(winner) over races, with each
    race renormalised first, so it is a proper scoring rule for "who wins this
    race" whatever scale the model's raw outputs are on.

    The same number is computed for the FLB-corrected market on the same races
    (those whose winner has a usable SP), and the difference is reported as
    race_log_loss_vs_market: below zero, the model's probabilities beat the
    market's own; above zero, they are worse. That difference is what the
    Champion Score reads, because the absolute number moves with field sizes
    and would otherwise favour whichever validation window had smaller fields.
    """
    race_log_loss, races = race_winner_log_loss(
        eval_df['pred'].to_numpy(dtype=float), eval_df['won'].to_numpy(dtype=int), eval_df['race_id'].tolist(),
    )
    out = {
        'race_log_loss': race_log_loss,
        'race_log_loss_races': races,
        'market_race_log_loss': None,
        'race_log_loss_vs_market': None,
        'race_log_loss_comparison_races': 0,
    }
    market = pd.Series(fair_market_probs, index=eval_df.index, dtype=float)
    winner_priced = eval_df['won'].eq(1) & market.notna()
    comparable_races = set(eval_df.loc[winner_priced, 'race_id'])
    if not comparable_races:
        return out
    keep = eval_df['race_id'].isin(comparable_races)
    subset = eval_df.loc[keep]
    model_log_loss, comparison_races = race_winner_log_loss(
        subset['pred'].to_numpy(dtype=float), subset['won'].to_numpy(dtype=int), subset['race_id'].tolist(),
    )
    # An unpriced runner is given (effectively) no market chance; the winner
    # of every race kept here is priced, so that cannot flatter the market.
    market_log_loss, _ = race_winner_log_loss(
        market.loc[keep].fillna(0.0).to_numpy(dtype=float), subset['won'].to_numpy(dtype=int),
        subset['race_id'].tolist(),
    )
    if model_log_loss is None or market_log_loss is None:
        return out
    out.update({
        'market_race_log_loss': market_log_loss,
        'race_log_loss_vs_market': float(model_log_loss - market_log_loss),
        'race_log_loss_comparison_races': comparison_races,
    })
    return out


def evaluate_model_on_validation(model, X_val, y_won_val, race_ids_val, sp_val, blend_alpha=None):
    """Evaluate top model selection in every validation race with betting metrics.

    blend_alpha: weight on the model's own probability when combined with the
    FLB-corrected market probability (see _blend_with_market). None or 1.0
    scores the model exactly as it stands — the reference every blended
    variant is measured against.
    """
    pred = np.clip(_predict_win_scores(model, X_val, race_ids=race_ids_val), 1e-6, 1 - 1e-6)
    eval_df = pd.DataFrame({
        'race_id': list(race_ids_val),
        'pred': pred,
        'won': np.asarray(y_won_val, dtype=int),
        'sp': np.asarray(sp_val, dtype=float),
    })
    # Stable per-runner key for the joint Kelly simulation, which allocates
    # across a whole race rather than picking a single row out of it.
    eval_df['row_id'] = range(len(eval_df))
    # Solved once for the whole frame and reused by the A/E ratio, the Kelly
    # simulation and the market blend, so none of the three can disagree about
    # what the market thinks of a runner.
    fair_market_probs = _flb_market_probabilities(eval_df)
    if blend_weights(blend_alpha) is not None:
        pred = _blend_with_market(pred, fair_market_probs, race_ids_val, blend_alpha)
        eval_df['pred'] = pred
    selections = eval_df.loc[eval_df.groupby('race_id')['pred'].idxmax()].copy()
    profits = np.where(selections['won'] == 1, selections['sp'] - 1.0, -1.0)
    bets = int(len(selections))
    wins = int(selections['won'].sum())
    cumulative = np.cumsum(profits)
    running_peak = np.maximum.accumulate(np.insert(cumulative, 0, 0.0))[1:]
    drawdown = abs(float(np.min(cumulative - running_peak))) if bets else 0.0
    longest_losing_streak = 0
    current_losing_streak = 0
    for won in selections['won'].astype(int):
        if won:
            current_losing_streak = 0
        else:
            current_losing_streak += 1
            longest_losing_streak = max(longest_losing_streak, current_losing_streak)
    bankroll_growth = float(np.prod(1.0 + (profits * 0.01)) - 1.0) if bets else 0.0
    volatility = float(np.std(profits, ddof=1)) if bets > 1 else 0.0

    def window_metrics(n):
        tail = selections.tail(n)
        if tail.empty:
            return {'bets': 0, 'roi': 0.0, 'strike_rate': 0.0, 'profit_units': 0.0}
        p = np.where(tail['won'] == 1, tail['sp'] - 1.0, -1.0)
        return {
            'bets': int(len(tail)),
            'roi': float(np.mean(p) * 100.0),
            'strike_rate': float(tail['won'].mean() * 100.0),
            'profit_units': float(np.sum(p)),
        }

    # A/E ratio: actual wins vs expected wins implied by the market. This is
    # what edge actually looks like — a model can win often on short prices
    # (strike rate high) with zero edge, or win rarely on overlays (strike
    # rate low) with real edge. A/E > 1.0 means the model's picks win more
    # than the market says they should.
    #
    # "What the market says" is the FLB-corrected probability, not 1/SP. Raw
    # 1/SP carries the bookmaker's whole overround (so it overstates EVERY
    # runner's chance, deflating A/E across the board) and carries the
    # favourite-longshot bias on top of that (so how much it overstates
    # depends on the price, which biases A/E differently for a model that
    # leans short than for one that leans long). Both distortions are removed
    # per race by market_probability.fair_probabilities before the expectation
    # is summed. See _flb_market_probabilities above for the fallbacks.
    expected_wins = float(fair_market_probs[selections.index].sum()) if bets else 0.0
    a_e_ratio = (wins / expected_wins) if expected_wins > 0 else None

    return {
        'roi': float(np.mean(profits) * 100.0) if bets else 0.0,
        'profit_units': float(np.sum(profits)) if bets else 0.0,
        'strike_rate': float(wins / bets * 100.0) if bets else 0.0,
        'a_e_ratio': a_e_ratio,
        'a_e_market_probability_method': 'shin_flb_corrected',
        'number_of_bets': bets,
        'winners': wins,
        'average_winner_sp': float(selections.loc[selections['won'] == 1, 'sp'].mean()) if wins else 0.0,
        'average_selection_sp': float(selections['sp'].mean()) if bets else 0.0,
        'average_predicted_probability': float(selections['pred'].mean()) if bets else 0.0,
        'average_winner_predicted_probability': float(selections.loc[selections['won'] == 1, 'pred'].mean()) if wins else 0.0,
        'average_loser_predicted_probability': float(selections.loc[selections['won'] == 0, 'pred'].mean()) if wins < bets else 0.0,
        'drawdown': drawdown,
        'longest_losing_streak': int(longest_losing_streak),
        'bankroll_growth': bankroll_growth,
        'volatility': volatility,
        'last_100': window_metrics(100),
        'last_250': window_metrics(250),
        'last_500': window_metrics(500),
        'kelly_staking': _simulate_joint_kelly_staking(eval_df),
        **_race_level_log_loss_metrics(eval_df, fair_market_probs),
        'log_loss': float(log_loss(np.asarray(y_won_val, dtype=int), pred, labels=[0, 1])),
        'brier_score': float(brier_score_loss(np.asarray(y_won_val, dtype=int), pred)),
        'calibration': _calibration_summary(y_won_val, pred),
        'stability': {
            'roi_last_100': window_metrics(100)['roi'],
            'roi_last_250': window_metrics(250)['roi'],
            'roi_last_500': window_metrics(500)['roi'],
            'strike_rate_last_100': window_metrics(100)['strike_rate'],
            'strike_rate_last_250': window_metrics(250)['strike_rate'],
            'strike_rate_last_500': window_metrics(500)['strike_rate'],
        },
    }


MIN_PER_CLASS_FOR_FOLD = 2


def _clone_for_fold_fit(model, fold_y_train, n_calib_splits=3):
    """Clone `model` for a single walk-forward fold fit.

    CalibratedClassifierCV's default `cv=TimeSeriesSplit(...)` re-splits the
    fold's own (already small) training prefix into further expanding-window
    slices for calibration. On a small/imbalanced fold, an early internal
    slice can end up with only one class, which makes the calibrated
    estimator's predict_proba return a single column later
    (`Got predict_proba of shape (n, 1), but need classifier with two
    classes`). Rebuilding the internal cv as a StratifiedKFold sized to this
    fold's minority-class count guarantees every internal split sees both
    classes.
    """
    cloned = clone(model)
    minority_count = int(pd.Series(fold_y_train).value_counts().min())
    k = max(2, min(n_calib_splits, minority_count))
    if isinstance(cloned, CalibratedClassifierCV):
        cloned.set_params(cv=StratifiedKFold(n_splits=k, shuffle=False))
    elif isinstance(cloned, RaceConditionalLogit) and isinstance(cloned.estimator, CalibratedClassifierCV):
        # Every candidate is now wrapped in the race-level conditional logit,
        # so the CalibratedClassifierCV this guard exists for sits one level
        # down. Same fix, reached through the wrapper's own parameter.
        cloned.set_params(estimator__cv=StratifiedKFold(n_splits=k, shuffle=False))
    return cloned


def _safe_time_series_splits(n_rows, n_splits, gap):
    """TimeSeriesSplit(gap=...) raises if the embargo leaves too few rows for
    the requested fold count. Fall back to gap=0 rather than letting a
    dataset-size edge case crash the whole walk-forward evaluation."""
    try:
        return list(TimeSeriesSplit(n_splits=n_splits, gap=gap).split(np.arange(n_rows)))
    except Exception as e:
        log.warning(
            "Walk-forward split with embargo_rows=%s, n_splits=%s failed (%s); falling back to no embargo.",
            gap, n_splits, e,
        )
        try:
            return list(TimeSeriesSplit(n_splits=n_splits).split(np.arange(n_rows)))
        except Exception as e2:
            log.warning("Walk-forward split fallback (no embargo) also failed: %s", e2)
            return []


def _walk_forward_metrics_for_model(model, X_all, y_won_all, sp_all, race_ids_all,
                                     n_splits=WALK_FORWARD_N_SPLITS, embargo_rows=WALK_FORWARD_EMBARGO_ROWS,
                                     blend_alpha=None):
    """Walk-forward stability for one model at one blend weight.

    Thin wrapper over _walk_forward_metrics_for_alphas, which does the work for
    a whole grid of blend weights off a single set of fold fits. Kept so the
    many call sites that want one number are not obliged to unpack a dict.
    """
    return _walk_forward_metrics_for_alphas(
        model, X_all, y_won_all, sp_all, race_ids_all,
        alphas=[blend_alpha], n_splits=n_splits, embargo_rows=embargo_rows,
    )[blend_alpha]


def _walk_forward_metrics_for_alphas(model, X_all, y_won_all, sp_all, race_ids_all,
                                     alphas=(None,), n_splits=WALK_FORWARD_N_SPLITS,
                                     embargo_rows=WALK_FORWARD_EMBARGO_ROWS, oof_sink=None):
    """Score ROI/strike-rate stability across chronological expanding-window folds.

    The headline validation metrics above come from a single 80/20 time-ordered
    holdout, which is a single noisy sample of a high-variance domain. This
    re-fits a fresh clone of `model` on each TimeSeriesSplit fold (train prefix
    only, never leaking a fold's own test rows) and scores it on that fold's
    test slice with the same one-bet-per-race rule, so a model that only looks
    good in one lucky/unlucky window (rather than consistently) can be
    penalised in the Champion Score instead of silently winning promotion.
    X_all/y_won_all/sp_all/race_ids_all must already be time-ordered.

    n_splits/embargo_rows default to the pipeline-wide WALK_FORWARD_N_SPLITS /
    WALK_FORWARD_EMBARGO_ROWS constants so every model in a run — and every
    run compared against another — uses identical fold boundaries. Both are
    also stored on the returned dict so it travels with each model's
    persisted metadata for cross-run auditing.

    `alphas` is the grid of market-blend weights to score. Every alpha shares
    ONE fit per fold: the fit is what a fold costs, and re-scoring an already
    fitted fold model at another blend weight is arithmetic. This is what makes
    fitting alpha out-of-sample affordable — the alternative, one walk-forward
    pass per alpha, would multiply the nightly run's training time by the size
    of the grid. Returns {alpha: walk_forward_result}, keyed by the exact
    values passed in (None included).

    oof_sink: optional list. When given, each scored fold appends its raw
    out-of-fold predictions ({'fold', 'pred', 'won', 'race_ids', 'sp'}) so a
    blend can be fitted on them afterwards without refitting (see
    _blended_candidate). Kept out of the returned metrics, which are persisted.
    """
    alphas = list(alphas) if alphas else [None]

    n = len(X_all)

    def _empty():
        return {
            'n_splits': 0, 'n_splits_requested': n_splits, 'folds': [],
            'roi_std': 0.0, 'strike_rate_std': 0.0, 'embargo_rows': embargo_rows,
        }

    if n < (n_splits + 1) * 20:
        return {alpha: _empty() for alpha in alphas}

    X_all = X_all.reset_index(drop=True)
    y_won_all = pd.Series(y_won_all).reset_index(drop=True)
    sp_array = np.asarray(sp_all, dtype=float)
    race_ids_list = list(race_ids_all)

    splits = _safe_time_series_splits(n, n_splits, embargo_rows)
    if not splits:
        return {alpha: _empty() for alpha in alphas}
    folds_by_alpha = {alpha: [] for alpha in alphas}
    for fold_idx, (train_idx, test_idx) in enumerate(splits):
        if len(test_idx) < 10 or len(train_idx) < 20:
            continue

        fold_y_train = y_won_all.iloc[train_idx]
        class_counts = fold_y_train.value_counts()
        if len(class_counts) < 2 or class_counts.min() < MIN_PER_CLASS_FOR_FOLD:
            log.warning(
                "Walk-forward fold %s skipped for %s: training slice has class counts %s "
                "(need both classes with >=%s rows each)",
                fold_idx, type(model).__name__, class_counts.to_dict(), MIN_PER_CLASS_FOR_FOLD,
            )
            continue

        try:
            # Impute with this fold's own training-prefix median only, matching
            # the same never-use-future-rows rule as the main train/val split.
            fold_X_train = X_all.iloc[train_idx]
            fold_X_test = X_all.iloc[test_idx]
            if not NATIVE_MISSING:
                fold_median = _training_medians(fold_X_train)
                fold_X_train = fold_X_train.fillna(fold_median)
                fold_X_test = fold_X_test.fillna(fold_median)

            fold_model = _clone_for_fold_fit(model, fold_y_train)
            # Race grouping is computed from THIS fold's own training slice,
            # after the chronological split — never once globally. A global
            # grouping would put runners of a race that straddles a fold
            # boundary into one group spanning both sides of it, which is a
            # leak of exactly the kind the embargo exists to prevent.
            _fit_candidate(
                fold_model, fold_X_train, fold_y_train,
                race_ids=[race_ids_list[i] for i in train_idx],
            )
            fold_race_ids = [race_ids_list[i] for i in test_idx]
            fold_sp = sp_array[test_idx]
            fold_y = y_won_all.iloc[test_idx]
            if oof_sink is not None:
                oof_sink.append({
                    'fold': fold_idx,
                    'pred': np.clip(_predict_win_scores(fold_model, fold_X_test, race_ids=fold_race_ids),
                                    1e-6, 1 - 1e-6),
                    'won': fold_y.to_numpy(dtype=int),
                    'race_ids': fold_race_ids,
                    'sp': fold_sp,
                })
            # One fit, every alpha. Fitting is what a fold costs; re-scoring
            # the same fitted model at another blend weight is a vector
            # operation, which is what makes an alpha grid affordable here at
            # all rather than multiplying the run's training time by 21.
            for alpha in alphas:
                fold_metrics = evaluate_model_on_validation(
                    fold_model, fold_X_test, fold_y, fold_race_ids, fold_sp, blend_alpha=alpha,
                )
                folds_by_alpha[alpha].append({
                    'bets': fold_metrics['number_of_bets'],
                    'roi': fold_metrics['roi'],
                    'strike_rate': fold_metrics['strike_rate'],
                    'race_log_loss': fold_metrics.get('race_log_loss'),
                    'race_log_loss_vs_market': fold_metrics.get('race_log_loss_vs_market'),
                    # Carried per fold so Kelly growth can be read for variance
                    # across folds, not just as one holdout number.
                    'kelly_staking': fold_metrics.get('kelly_staking'),
                })
        except Exception as e:
            log.warning(f"Walk-forward fold {fold_idx} failed for {type(model).__name__}: {e}")

    results = {}
    for alpha, folds in folds_by_alpha.items():
        roi_values = [f['roi'] for f in folds if f['bets'] > 0]
        sr_values = [f['strike_rate'] for f in folds if f['bets'] > 0]
        results[alpha] = {
            'n_splits': len(folds),
            'n_splits_requested': n_splits,
            'folds': folds,
            'roi_std': float(np.std(roi_values, ddof=0)) if len(roi_values) > 1 else 0.0,
            'strike_rate_std': float(np.std(sr_values, ddof=0)) if len(sr_values) > 1 else 0.0,
            'embargo_rows': embargo_rows,
        }
    return results


def _log_walk_forward_fold_composition(dates_all, tracks_all, n_splits=WALK_FORWARD_N_SPLITS,
                                        embargo_rows=WALK_FORWARD_EMBARGO_ROWS):
    """Log one compact line describing what each walk-forward test fold actually
    contains (date range + top tracks), so a fold that looks bad in the ROI/
    strike-rate numbers can be traced back to a specific period/venue mix
    without needing a DB query. Shared across all candidates (fold boundaries
    are identical for every model), so this runs once per Track E run rather
    than once per candidate, to keep log volume the same as before.

    Returns the same per-fold boundary summaries as a list of dicts so callers
    can attach them to every model's persisted walk_forward metadata — proof
    that any two models being compared used identical fold boundaries, not
    just a shared log line.
    """
    n = len(dates_all)
    if n < (n_splits + 1) * 20:
        return []
    dates_all = pd.to_datetime(pd.Series(dates_all).reset_index(drop=True), errors='coerce')
    tracks_all = pd.Series(tracks_all).reset_index(drop=True) if tracks_all is not None else pd.Series([None] * n)
    splits = _safe_time_series_splits(n, n_splits, embargo_rows)
    summaries = []
    boundaries = []
    for fold_idx, (_, test_idx) in enumerate(splits):
        fold_dates = dates_all.iloc[test_idx].dropna()
        fold_tracks = tracks_all.iloc[test_idx].dropna()
        date_start = fold_dates.min().date().isoformat() if len(fold_dates) else None
        date_end = fold_dates.max().date().isoformat() if len(fold_dates) else None
        date_range = f"{date_start}..{date_end}" if date_start else "unknown"
        top_tracks_counts = Counter(fold_tracks).most_common(3)
        top_tracks = ",".join(f"{t}x{c}" for t, c in top_tracks_counts) or "unknown"
        summaries.append(f"fold{fold_idx}=[{date_range} rows={len(test_idx)} top_tracks={top_tracks}]")
        boundaries.append({
            'fold': fold_idx, 'date_start': date_start, 'date_end': date_end,
            'rows': len(test_idx), 'top_tracks': [{'track': t, 'count': c} for t, c in top_tracks_counts],
        })
    log.info(
        "Walk-forward fold composition (shared by all candidates, n_splits=%s embargo_rows=%s): %s",
        n_splits, embargo_rows, " ".join(summaries),
    )
    return boundaries


def _optional_classifier(model_type, trial=None):
    if model_type == 'xgboost':
        from xgboost import XGBClassifier
        params = {
            'n_estimators': trial.suggest_int('n_estimators', 80, 300) if trial else 180,
            'max_depth': trial.suggest_int('max_depth', 2, 6) if trial else 4,
            'learning_rate': trial.suggest_float('learning_rate', 0.02, 0.2, log=True) if trial else 0.06,
            'subsample': trial.suggest_float('subsample', 0.7, 1.0) if trial else 0.9,
            'colsample_bytree': trial.suggest_float('colsample_bytree', 0.7, 1.0) if trial else 0.9,
            'random_state': 42,
            'n_jobs': -1,
            'objective': 'binary:logistic',
            'eval_metric': 'logloss',
        }
        return XGBClassifier(**params)
    if model_type == 'lightgbm':
        from lightgbm import LGBMClassifier
        params = {
            'n_estimators': trial.suggest_int('n_estimators', 80, 300) if trial else 180,
            'max_depth': trial.suggest_int('max_depth', 2, 8) if trial else 5,
            'learning_rate': trial.suggest_float('learning_rate', 0.02, 0.2, log=True) if trial else 0.06,
            'num_leaves': trial.suggest_int('num_leaves', 8, 64) if trial else 31,
            'subsample': trial.suggest_float('subsample', 0.7, 1.0) if trial else 0.9,
            'colsample_bytree': trial.suggest_float('colsample_bytree', 0.7, 1.0) if trial else 0.9,
            'random_state': 42,
            'n_jobs': -1,
            'verbosity': -1,
        }
        return LGBMClassifier(**params)
    if model_type == 'catboost':
        # CatBoost showed by far the best walk-forward stability of any
        # candidate (roi_std=0.45 vs 2.85-4.01 for RF/XGBoost/LightGBM), so its
        # search space is deliberately wider than the other two: a bigger
        # iterations/depth/learning_rate range plus l2_leaf_reg and
        # bagging_temperature (regularisation/row-sampling controls neither
        # xgboost nor lightgbm are tuned on here), reallocating the compute
        # freed up by reducing Track D's RF grid search.
        from catboost import CatBoostClassifier
        return CatBoostClassifier(
            iterations=trial.suggest_int('iterations', 80, 400) if trial else 200,
            depth=trial.suggest_int('depth', 3, 10) if trial else 6,
            learning_rate=trial.suggest_float('learning_rate', 0.01, 0.3, log=True) if trial else 0.06,
            l2_leaf_reg=trial.suggest_float('l2_leaf_reg', 1.0, 10.0, log=True) if trial else 3.0,
            bagging_temperature=trial.suggest_float('bagging_temperature', 0.0, 1.0) if trial else 1.0,
            loss_function='Logloss',
            random_seed=42,
            verbose=False,
        )
    raise ValueError(model_type)



def _top_selection_and_field(model, X_val, y_won_val, race_ids_val, sp_val, blend_alpha=None):
    """(top pick per race, whole field). The whole field feeds the any-runner
    value diagnostic; it is returned separately, never stored on the top-pick
    frame, because pandas compares frame attrs on concat and a DataFrame there
    makes every concat raise."""
    frame = pd.DataFrame({
        'race_id': list(race_ids_val),
        'row_id': range(len(race_ids_val)),
        'pred': _predict_win_scores(model, X_val, race_ids=race_ids_val),
        'won': np.asarray(y_won_val, dtype=int),
        'sp': np.asarray(sp_val, dtype=float),
    })
    # Solved over the WHOLE field before the top pick is taken: Shin's method
    # decomposes one race's book, so a runner's fair market probability is not
    # defined without its rivals. Carried on the selection rows so the
    # value-edge diagnostic measures edge against the same market reading the
    # A/E ratio and live value edge use.
    frame['market_prob'] = _flb_market_probabilities(frame)
    if blend_weights(blend_alpha) is not None:
        # The selection frame drives the RF-vs-challenger comparison and the
        # value-edge diagnostic, so a blended candidate has to be compared on
        # the picks it would actually make, not on its base model's.
        frame['pred'] = _blend_with_market(
            frame['pred'].to_numpy(dtype=float), frame['market_prob'],
            race_ids_val, blend_alpha,
        )
    top = frame.loc[frame.groupby('race_id')['pred'].idxmax()].set_index('race_id')
    return top, frame


def _top_selection_rows(model, X_val, y_won_val, race_ids_val, sp_val, blend_alpha=None):
    """Each race's top pick only. See _top_selection_and_field."""
    return _top_selection_and_field(model, X_val, y_won_val, race_ids_val, sp_val, blend_alpha)[0]


def _profit_from_selection_rows(rows):
    """Return one-unit win-bet profit for already-selected rows."""
    if rows.empty:
        return 0.0
    return float(np.where(rows['won'] == 1, rows['sp'] - 1.0, -1.0).sum())


# Candidate minimum-edge thresholds for the value/odds-aware filtering
# diagnostic below: "edge" = model's predicted win probability minus the
# FLB-corrected market probability of that same selection — the same market
# reading live value edge uses (ml_predict.live_market_probabilities). 0.0 is the
# current no-filter baseline (kept first so callers can read it as the
# reference row); the rest span from a small edge to a fairly demanding one.
VALUE_EDGE_THRESHOLDS = (0.0, 0.02, 0.03, 0.05, 0.08)


def _value_edge_backtest(selections):
    """Diagnostic-only: how would this model's own validation-set ROI change
    if a race were only bet when the top pick's edge over the market (model
    probability minus FLB-corrected market probability) clears a threshold,
    instead of always betting the single highest-probability runner in every
    race?

    Does NOT change `selections`, the model's selection_score, or which
    candidate wins the competition — this exists purely to quantify the
    "add value/odds-aware bet filtering" lever the diagnostic log below has
    been pointing at for several runs, so that decision can be made from
    numbers instead of eyeballing baseline vs grid-search ROI.
    """
    if selections is None or selections.empty:
        return {'thresholds': [], 'best_threshold': None}
    raw_implied_prob = 1.0 / selections['sp'].clip(lower=1.0001)
    if 'market_prob' in selections:
        # Fair (Shin) probability where the race could be solved; raw 1/SP
        # only for a selection whose own price was unusable.
        market_implied_prob = selections['market_prob'].fillna(raw_implied_prob)
    else:
        market_implied_prob = raw_implied_prob
    edge = selections['pred'] - market_implied_prob
    rows = []
    for threshold in VALUE_EDGE_THRESHOLDS:
        kept = selections[edge >= threshold]
        bets = int(len(kept))
        if bets == 0:
            rows.append({
                'min_edge': threshold, 'bets': 0, 'roi_pct': 0.0, 'strike_rate_pct': 0.0, 'profit_units': 0.0,
            })
            continue
        profit = np.where(kept['won'] == 1, kept['sp'] - 1.0, -1.0)
        rows.append({
            'min_edge': threshold,
            'bets': bets,
            'roi_pct': float(np.mean(profit) * 100.0),
            'strike_rate_pct': float(kept['won'].mean() * 100.0),
            'profit_units': float(np.sum(profit)),
        })
    # Best non-baseline threshold by ROI, requiring a minimum sample so a
    # threshold that only clears 3 lucky bets can't look like the standout.
    candidates = [r for r in rows if r['min_edge'] > 0.0 and r['bets'] >= MIN_VALIDATION_BETS]
    best_threshold = max(candidates, key=lambda r: r['roi_pct'])['min_edge'] if candidates else None
    return {'thresholds': rows, 'best_threshold': best_threshold}


def _field_value_backtest(field):
    """Diagnostic-only: bet EVERY runner whose edge over the market clears a
    threshold, not just each race's top pick. This is how value betting is
    done in practice: a 10/1 shot the model rates at 15% is a bet even when
    the favourite is the model's top pick.

    Edge is measured on race-normalised model probabilities against the same
    FLB-corrected market reading as _value_edge_backtest. Does NOT change the
    selection score or the champion decision.
    """
    if field is None or field.empty:
        return {'thresholds': []}
    sp = field['sp'].astype(float)
    usable = sp.gt(1.0) & np.isfinite(sp)
    field = field[usable]
    if field.empty:
        return {'thresholds': []}
    race_total = field.groupby('race_id')['pred'].transform('sum')
    pred = field['pred'] / race_total.where(race_total > 0)
    raw_implied_prob = 1.0 / field['sp'].clip(lower=1.0001)
    market = field['market_prob'].fillna(raw_implied_prob) if 'market_prob' in field else raw_implied_prob
    edge = pred - market
    rows = []
    for threshold in VALUE_EDGE_THRESHOLDS:
        if threshold <= 0.0:
            continue
        kept = field[edge >= threshold]
        bets = int(len(kept))
        if bets == 0:
            rows.append({'min_edge': threshold, 'bets': 0, 'races': 0, 'roi_pct': 0.0,
                         'strike_rate_pct': 0.0, 'profit_units': 0.0, 'avg_sp': 0.0})
            continue
        profit = np.where(kept['won'] == 1, kept['sp'] - 1.0, -1.0)
        rows.append({
            'min_edge': threshold,
            'bets': bets,
            'races': int(kept['race_id'].nunique()),
            'roi_pct': float(np.mean(profit) * 100.0),
            'strike_rate_pct': float(kept['won'].mean() * 100.0),
            'profit_units': float(np.sum(profit)),
            'avg_sp': float(kept['sp'].mean()),
        })
    return {'thresholds': rows}


def _load_active_champion_artifact():
    """(id, model) for the active champion, or None if there is none."""
    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT id, pkl_data FROM backtest_best_model
            WHERE is_active = TRUE
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
    if not row or not row[1]:
        return None
    return row[0], joblib.load(io.BytesIO(row[1]))


def _retest_champion_recipe(X, y_won, sp_values, race_ids, X_train, y_won_train, race_ids_train,
                            X_val, y_won_val, race_ids_val, sp_val, fold_boundaries, champion=None):
    """Score the active champion on tonight's data, the same way every
    challenger is scored.

    The champion's stored score was measured once, on the races and data it
    had back then. Tonight's challengers are measured on different races and
    cleaner data (results flags, recovered runners, one name matcher), so the
    two numbers are not comparable, and the paired fold test pairs different
    date ranges. This re-fits the champion's recipe on tonight's training
    split and folds, so both sides are judged on the same races.

    The artifact itself is never scored directly: it was trained on races that
    now sit inside tonight's holdout, so it would be marking its own homework.
    It keeps its stored market-blend weight, the one live scoring uses.

    Returns None when there is no champion, or its features no longer match
    tonight's columns (the stored score is then used, as before).
    """
    loaded = champion if champion is not None else _load_active_champion_artifact()
    if loaded is None:
        return None
    champion_id, model = loaded
    expected_features = _stored_feature_list(model)
    if expected_features is not None and list(expected_features) == list(X.columns) + [MARKET_OFFSET_COL]:
        # A market-offset champion: give it the market column, built the same
        # way as in the competition, on every split it is re-tested on.
        X = _with_market_column(X, sp_values, race_ids)
        X_train = X_train.copy()
        X_train[MARKET_OFFSET_COL] = X.loc[X_train.index, MARKET_OFFSET_COL].to_numpy()
        X_val = X_val.copy()
        X_val[MARKET_OFFSET_COL] = X.loc[X_val.index, MARKET_OFFSET_COL].to_numpy()
    if expected_features is None or list(expected_features) != list(X.columns):
        log.warning(
            "Champion re-test skipped for id=%s: its feature list does not match tonight's columns; "
            "the stored Champion Score is used instead.", champion_id,
        )
        return None
    # The blend the artifact carries: Benter's (a, b) pair, an old single
    # alpha, or none. blend_weights() normalises all three and rejects junk.
    weights = blend_weights(model_blend_spec(model))
    alpha = weights  # (a, b) or None; an old single alpha arrives as (alpha, 1 - alpha)

    recipe = _clone_for_fold_fit(model, y_won_train)
    _fit_candidate(recipe, X_train, y_won_train, race_ids=race_ids_train)
    metrics = evaluate_model_on_validation(recipe, X_val, y_won_val, race_ids_val, sp_val, blend_alpha=alpha)
    walk_forward = _walk_forward_metrics_for_model(recipe, X, y_won, sp_values, race_ids, blend_alpha=alpha)
    walk_forward['fold_boundaries'] = fold_boundaries
    metrics['walk_forward'] = walk_forward
    if weights is not None:
        metrics['market_blend_alpha'] = weights[0]
        metrics['market_blend_beta'] = weights[1]
    metrics = _stamp_selection_metrics(metrics)
    score = _selection_score_from_metrics(metrics, force_recompute=True)
    log.info(
        "Champion re-test on tonight's data: id=%s alpha=%s score=%.3f roi=%.1f%% sr=%.1f%% bets=%s fold_rois=%s",
        champion_id, str(weights) if weights is not None else "none", score, metrics['roi'],
        metrics['strike_rate'], metrics['number_of_bets'],
        [round(float(f.get('roi', 0.0)), 1) for f in walk_forward.get('folds', [])],
    )
    return {'champion_id': champion_id, 'score': score, 'metrics': metrics}


def _format_value_rows(rows):
    return " | ".join(
        "edge>={:.2f}: bets={} roi={:.1f}% sr={:.1f}%".format(
            r['min_edge'], r['bets'], r['roi_pct'], r['strike_rate_pct'])
        for r in rows
    )


def _compare_model_selections(reference_name, challenger_name, reference_selections, challenger_selections):
    """Compare two models' top picks on the same validation races."""
    joined = reference_selections[['row_id', 'won', 'sp']].join(
        challenger_selections[['row_id', 'won', 'sp']], how='inner', lsuffix='_reference', rsuffix='_challenger'
    )
    disagreements = joined[joined['row_id_reference'] != joined['row_id_challenger']]
    same_selection_races = int((joined['row_id_reference'] == joined['row_id_challenger']).sum())
    reference_winners = disagreements[disagreements['won_reference'] == 1]
    challenger_winners = disagreements[disagreements['won_challenger'] == 1]
    reference_disagreement_rows = disagreements.rename(columns={'won_reference': 'won', 'sp_reference': 'sp'})
    challenger_disagreement_rows = disagreements.rename(columns={'won_challenger': 'won', 'sp_challenger': 'sp'})
    return {
        'reference_model': reference_name,
        'challenger_model': challenger_name,
        'same_selection_races': same_selection_races,
        'different_selection_races': int(len(disagreements)),
        'challenger_wins_when_disagreed': int(disagreements['won_challenger'].sum()) if not disagreements.empty else 0,
        'random_forest_wins_when_disagreed': int(disagreements['won_reference'].sum()) if not disagreements.empty else 0,
        'challenger_only_winner_avg_sp': float(challenger_winners['sp_challenger'].mean()) if not challenger_winners.empty else 0.0,
        'random_forest_only_winner_avg_sp': float(reference_winners['sp_reference'].mean()) if not reference_winners.empty else 0.0,
        'challenger_disagreement_profit_units': _profit_from_selection_rows(challenger_disagreement_rows),
        'random_forest_disagreement_profit_units': _profit_from_selection_rows(reference_disagreement_rows),
    }


def _audit_validation_betting_pipeline(selection_frames, race_ids_val, sp_val):
    """Log validation/betting invariants without changing model scoring."""
    expected_races = set(race_ids_val)
    expected_race_count = len(expected_races)
    log.info(
        "ML competition betting audit: validation_rows=%s identical_validation_races=%s "
        "sp_values_source=preserved_historical_data betting_rule=one_unit_win_bet_on_highest_predicted_probability",
        len(race_ids_val), expected_race_count
    )
    sp_array = np.asarray(sp_val, dtype=float)
    sp_nan_count = int(np.isnan(sp_array).sum()) if len(sp_array) else 0
    sp_finite = sp_array[np.isfinite(sp_array)] if len(sp_array) else sp_array
    sp_finite_count = int(len(sp_finite))
    sp_min = float(np.min(sp_finite)) if sp_finite_count else 0.0
    sp_avg = float(np.mean(sp_finite)) if sp_finite_count else 0.0
    sp_max = float(np.max(sp_finite)) if sp_finite_count else 0.0
    log.info(
        "ML competition betting audit: identical_SP_vector_for_all_models=%s "
        "sp_total=%s sp_nan_count=%s sp_finite_count=%s "
        "sp_min_finite=%.2f sp_avg_finite=%.2f sp_max_finite=%.2f",
        True, len(sp_array), sp_nan_count, sp_finite_count, sp_min, sp_avg, sp_max
    )
    baseline_races = None
    for model_type, selections in sorted(selection_frames.items()):
        model_races = set(selections.index)
        missing = expected_races - model_races
        extra = model_races - expected_races
        duplicate_bets = int(selections.index.duplicated().sum())
        one_bet_per_race = len(selections) == expected_race_count and duplicate_bets == 0 and not missing and not extra
        if baseline_races is None:
            baseline_races = model_races
        log.info(
            "ML competition betting audit for %s: identical_validation_races=%s identical_betting_rules=%s "
            "one_bet_per_race=%s bets=%s expected_races=%s skipped_races=%s extra_races=%s duplicate_race_bets=%s "
            "pre_roi_filtering=none ranking=max_predicted_probability",
            model_type, model_races == expected_races and model_races == baseline_races, True,
            one_bet_per_race, len(selections), expected_race_count, len(missing), len(extra), duplicate_bets
        )

# ─────────────────────────────────────────────
# MARKET-BLENDED CANDIDATE VARIANTS
# ─────────────────────────────────────────────
# Benter's result: a model built from form and the market's own price are not
# rival opinions to choose between, they are two estimates to combine. alpha is
# the weight on the model's own opinion; alpha = 1.0 ignores the market.
#
# Which alpha is right is an empirical question, so it is fitted here rather
# than assumed — on the walk-forward folds, out-of-sample, scored by the same
# Champion Score everything else in this file is scored by. If alpha = 1.0 wins
# the grid then blending does not help this model, which is a finding worth
# logging, not a failure: no blended variant is added and the base candidate
# competes alone.
#
# Backtesting blends against CLOSING SP, which is what the rest of this
# pipeline already treats as "the market" everywhere (training targets, A/E,
# evaluate_model_on_validation). Live scoring blends against the latest
# Ladbrokes snapshot instead. Two odds sources, one fair_probabilities() call —
# no special-casing anywhere downstream.
MARKET_BLEND_ALPHA_GRID = tuple(round(0.05 * i, 2) for i in range(21))  # 0.00 .. 1.00


class _FixedPredictions:
    """Stands in for a fitted model whose predictions are already known.

    Lets evaluate_model_on_validation score saved out-of-fold predictions at a
    new blend without refitting the fold model.
    """

    def __init__(self, predictions):
        self.predictions = np.asarray(predictions, dtype=float)

    def predict_proba(self, X):
        return np.column_stack([1.0 - self.predictions, self.predictions])


def _fold_mean_gap(walk_forward):
    """Mean race log loss vs the market across scored folds, or None."""
    gaps = [-g for g in _fold_market_skill(walk_forward)]
    return float(np.mean(gaps)) if gaps else None


def _fold_gap_criterion(walk_forward):
    """What a blend is chosen on: mean fold gap + 0.5 x its spread (lower is better).

    The same trade the Champion Score makes (-1000 x gap - 500 x std), so the
    blend that wins here is the one that scores best there.
    """
    gaps = [-g for g in _fold_market_skill(walk_forward)]
    if not gaps:
        return None
    return float(np.mean(gaps)) + 0.5 * (float(np.std(gaps, ddof=0)) if len(gaps) > 1 else 0.0)


def _walk_forward_from_oof(oof_folds, blend_spec, template):
    """Walk-forward result for saved out-of-fold predictions at one blend."""
    folds = []
    for fold in oof_folds:
        fold_metrics = evaluate_model_on_validation(
            _FixedPredictions(fold['pred']), pd.DataFrame(index=range(len(fold['pred']))),
            pd.Series(fold['won']), fold['race_ids'], fold['sp'], blend_alpha=blend_spec,
        )
        folds.append({
            'bets': fold_metrics['number_of_bets'],
            'roi': fold_metrics['roi'],
            'strike_rate': fold_metrics['strike_rate'],
            'race_log_loss': fold_metrics.get('race_log_loss'),
            'race_log_loss_vs_market': fold_metrics.get('race_log_loss_vs_market'),
            'kelly_staking': fold_metrics.get('kelly_staking'),
        })
    roi_values = [f['roi'] for f in folds if f['bets'] > 0]
    sr_values = [f['strike_rate'] for f in folds if f['bets'] > 0]
    return {
        **{k: template.get(k) for k in ('n_splits_requested', 'embargo_rows')},
        'n_splits': len(folds),
        'folds': folds,
        'roi_std': float(np.std(roi_values, ddof=0)) if len(roi_values) > 1 else 0.0,
        'strike_rate_std': float(np.std(sr_values, ddof=0)) if len(sr_values) > 1 else 0.0,
    }


def _blended_candidate(result, walk_forward_by_alpha, fold_boundaries,
                       X_val, y_won_val, race_ids_val, sp_val, oof_folds=None):
    """Find the best way to combine one candidate with the market.

    Returns a `results`-shaped dict for the winning blend, or None when no
    blend beats the candidate on its own.

    Oct 2026: chosen on ACCURACY, not ROI. Two options compete, each judged on
    its mean walk-forward race log loss vs the market (lower is better):
      * the old single-weight grid (model weight a, market weight 1 - a);
      * Benter's two free weights (a, b), fitted by maximum likelihood on the
        pooled out-of-fold predictions. a + b < 1 flattens an overconfident
        model, which is the problem the live Kelly table showed (20+ point
        "edges" went 0 from 21).
    The fit uses the same fold predictions it is then scored on: two numbers
    fitted on thousands of races, so the optimism is negligible next to the
    noise of picking among 21 grid points on fold ROI, which is what this
    replaced. The holdout stays out of the choice.
    """
    model_type = result['model_type']
    search_rows = []
    no_blend_gap = _fold_gap_criterion(walk_forward_by_alpha.get(None) or walk_forward_by_alpha.get(NO_BLEND_ALPHA))
    best = None  # (mean_gap, spec, walk_forward, label)
    for alpha in MARKET_BLEND_ALPHA_GRID:
        walk_forward = walk_forward_by_alpha.get(alpha)
        if walk_forward is None:
            continue
        gap = _fold_gap_criterion(walk_forward)
        fold_rois = [f['roi'] for f in walk_forward.get('folds') or [] if f.get('bets', 0)]
        search_rows.append({
            'alpha': alpha,
            'walk_forward_mean_gap': gap,
            'walk_forward_mean_roi': float(np.mean(fold_rois)) if fold_rois else None,
        })
        if gap is None or alpha >= NO_BLEND_ALPHA:
            # alpha = 1.0 IS the unblended candidate: recorded, never chosen.
            continue
        if alpha < MIN_MODEL_BLEND_WEIGHT:
            # Too little of the model left to be a model: alpha = 0 is the
            # starting price alone. Recorded, never chosen.
            continue
        # <= walking upward: on a tie the higher alpha (less market) wins.
        if best is None or gap <= best[0]:
            best = (gap, alpha, walk_forward, 'grid')

    benter = None
    if oof_folds:
        try:
            pooled_pred, pooled_market, pooled_won, pooled_races = [], [], [], []
            for fold in oof_folds:
                market, _z = fair_probabilities_by_race(fold['sp'], fold['race_ids'])
                pooled_pred.extend(np.asarray(fold['pred'], dtype=float).tolist())
                pooled_market.extend(market)
                pooled_won.extend(np.asarray(fold['won'], dtype=int).tolist())
                # Fold-qualified so a race id can never merge across folds.
                pooled_races.extend(f"{fold['fold']}:{r}" for r in fold['race_ids'])
            benter = fit_benter_blend(pooled_pred, pooled_market, pooled_won, pooled_races)
            if benter.get('status') == 'fitted':
                spec = (benter['a'], benter['b'])
                if benter['a'] < MIN_MODEL_BLEND_WEIGHT:
                    log.info("Benter blend for %s gives the model weight %.4f, under the %.2f floor: "
                             "not a candidate.", model_type, benter['a'], MIN_MODEL_BLEND_WEIGHT)
                elif blend_weights(spec) is not None:
                    template = next(iter(walk_forward_by_alpha.values()), {}) or {}
                    walk_forward = _walk_forward_from_oof(oof_folds, spec, template)
                    gap = _fold_gap_criterion(walk_forward)
                    search_rows.append({'alpha': benter['a'], 'beta': benter['b'],
                                        'walk_forward_mean_gap': gap, 'fitted': 'benter'})
                    if gap is not None and (best is None or gap < best[0]):
                        best = (gap, spec, walk_forward, 'benter')
        except Exception as exc:
            log.warning("Benter blend fit failed for %s (non-fatal): %s", model_type, exc)

    log.info(
        "Market-blend search for %s (chosen on walk-forward log loss vs market, lower is better): "
        "no_blend=%s best=%s via=%s benter=%s grid=%s",
        model_type, f"{no_blend_gap:+.4f}" if no_blend_gap is not None else "n/a",
        f"{best[1]} gap={best[0]:+.4f}" if best else "none", best[3] if best else "-",
        {k: (round(v, 4) if isinstance(v, float) else v) for k, v in (benter or {}).items()},
        " ".join(f"a={r['alpha']:.2f}:{r['walk_forward_mean_gap']:+.4f}" for r in search_rows
                 if r.get('walk_forward_mean_gap') is not None and 'beta' not in r),
    )
    if best is None:
        return None
    if no_blend_gap is not None and best[0] >= no_blend_gap:
        log.info("Market blend does not help %s: no blend scored best on its folds. "
                 "This is a result, not a failure.", model_type)
        return None

    gap, spec, walk_forward, via = best
    weights = blend_weights(spec)
    metrics = evaluate_model_on_validation(
        result['model'], X_val, y_won_val, race_ids_val, sp_val, blend_alpha=spec,
    )
    metrics['walk_forward'] = {**walk_forward, 'fold_boundaries': fold_boundaries}
    # The blended variant is the SAME fitted estimator carrying validated
    # weights, not a separately trained model: live scoring reads them off the
    # artifact. A shallow copy keeps them off the base candidate.
    blended_model = copy.copy(result['model'])
    setattr(blended_model, MARKET_BLEND_ALPHA_ATTR, weights[0])
    setattr(blended_model, MARKET_BLEND_BETA_ATTR, weights[1])
    metrics['market_blend_alpha'] = weights[0]
    metrics['market_blend_beta'] = weights[1]
    metrics['market_blend_alpha_selected_on'] = (
        'benter_mle_on_walk_forward_oof' if via == 'benter' else 'walk_forward_mean_race_log_loss_vs_market'
    )
    metrics['market_blend_alpha_search'] = search_rows
    metrics['market_blend_benter_fit'] = benter
    metrics['market_blend_base_model_type'] = model_type
    if result['metrics'].get('race_calibration'):
        metrics['race_calibration'] = result['metrics']['race_calibration']
    metrics['market_blend_odds_source'] = 'closing_sp_shin_corrected'
    label = f"a={weights[0]:.2f}, b={weights[1]:.2f}"
    return {
        'model_type': f'{model_type}_blended',
        'model_name': f"{result['model_name']} (Market Blend {label})",
        'model': blended_model,
        'metrics': metrics,
        'blend_alpha': spec,
    }


def run_model_competition(X, y_roi, y_won, sp_values, race_ids, meeting_dates, df, grid_search_best_rf_params=None, baseline_roi=0.0,
                          lean_drop_columns=None):
    """Train RF, boosted candidates and consensus on one shared unseen validation set.

    grid_search_best_rf_params: optional hyperparams dict (n_estimators, max_depth,
    min_samples_leaf, max_features) from Track D's grid search. When provided, the
    random_forest candidate here — the one that actually competes for Champion —
    uses those tuned hyperparameters instead of a fixed guess, so the 1000+ models
    trained nightly in Track D actually influence the deployed model instead of
    being discarded.
    """
    dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    # Rows whose meeting date is unknown even after repair_missing_meeting_dates()
    # cannot be placed chronologically: argsort puts NaT LAST and `dates <=
    # cutoff` is False for NaT, so they would all silently land in the
    # validation split (and the newest walk-forward folds) regardless of when
    # the races actually ran. Exclude them from Track E entirely.
    undated_mask = dates.isna()
    if undated_mask.any():
        log.warning(
            "Track E: excluding %s rows with undated meetings from the model "
            "competition (they cannot be split chronologically and would all "
            "fall into the validation set).",
            int(undated_mask.sum()),
        )
        keep_idx = np.where(~undated_mask.values)[0]
        X = X.iloc[keep_idx].reset_index(drop=True)
        y_roi = y_roi.iloc[keep_idx].reset_index(drop=True)
        y_won = y_won.iloc[keep_idx].reset_index(drop=True)
        sp_values = [sp_values[i] for i in keep_idx]
        race_ids = [race_ids[i] for i in keep_idx]
        meeting_dates = [meeting_dates[i] for i in keep_idx]
        dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
    order = dates.argsort().values
    X = X.iloc[order].reset_index(drop=True)
    y_roi = y_roi.iloc[order].reset_index(drop=True)
    y_won = y_won.iloc[order].reset_index(drop=True)
    race_ids = [race_ids[i] for i in order]
    dates_ordered = dates.iloc[order].reset_index(drop=True)
    track_by_race_id = {}
    if 'meeting_name' in df.columns:
        # meetings.track is empty for every row in the database (confirmed:
        # SELECT track, COUNT(*) FROM meetings GROUP BY track returns only
        # NULL, 987) — so meeting_track is never usable as a track source.
        # meeting_name reliably carries the track after its 'YYMMDD_' date
        # prefix (e.g. '251128_Mt Gambier'), the same string the date repair
        # above already parses; reuse that same source here instead.
        df_tracks = df.drop_duplicates(subset=['race_id']).set_index('race_id')['meeting_name'].map(
            _meeting_track_from_name
        )
        track_by_race_id = {str(k): v for k, v in df_tracks.to_dict().items()}
    tracks_ordered = [track_by_race_id.get(str(rid)) for rid in race_ids]
    # Fold-composition logging (top_tracks=unknown) has no way to distinguish
    # "this fold genuinely has no track data" from "track lookup is broken for
    # every fold" — the latter previously showed up identically and silently.
    # Report the lookup's own health once per run so a systemic failure (e.g.
    # 'meeting_track' missing from df, or a race_id key mismatch) is visible
    # in the log instead of only ever manifesting as "unknown".
    non_null_tracks = sum(1 for t in tracks_ordered if t is not None and str(t).strip())
    if non_null_tracks == 0 and race_ids:
        message = (
            "Track lookup produced zero non-null tracks for %s race_id(s) "
            "('meeting_track' in df.columns=%s, track_by_race_id entries=%s) — "
            "walk-forward fold composition will show top_tracks=unknown for "
            "every fold. Check that df still carries 'meeting_track' and that "
            "its race_id dtype matches race_ids."
        )
        log.error(message, len(race_ids), 'meeting_track' in df.columns, len(track_by_race_id))
        raise RuntimeError(
            message % (len(race_ids), 'meeting_track' in df.columns, len(track_by_race_id))
        )
    cutoff = dates.iloc[order].quantile(0.8)
    train_mask = dates.iloc[order].reset_index(drop=True) <= cutoff
    val_mask = ~train_mask
    sp_values = pd.Series(sp_values).iloc[order].reset_index(drop=True)
    sp_val = sp_values[val_mask].values
    X_train, X_val = X[train_mask], X[val_mask]
    y_train, y_won_val = y_roi[train_mask], y_won[val_mask]
    race_ids_val = [r for r, keep in zip(race_ids, val_mask) if keep]
    # The training split's race ids, in the same row order as X_train. Only the
    # race-grouped ranker reads them, but they are threaded through every fit
    # and predict below so no call site has to know which candidate is which.
    race_ids_train = [r for r, keep in zip(race_ids, train_mask) if keep]

    # Impute with the TRAINING split's own median only — X_val must never
    # influence a fill value used to train or score against it. The same
    # median dict is persisted on every candidate below (_form_analyst_feature_medians)
    # so live scoring (ml_predict.py) reuses it instead of defaulting to 0.
    train_median = _training_medians(X_train)
    if not NATIVE_MISSING:
        X_train = X_train.fillna(train_median)
        X_val = X_val.fillna(train_median)
    log.info("Track E missing inputs: %s", "left as gaps (models read them natively)" if NATIVE_MISSING
             else "filled with the training median")

    rf_params = {
        'n_estimators': 250, 'max_depth': 10, 'min_samples_leaf': 15, 'max_features': 'sqrt',
    }
    rf_params_source = 'fixed_default'
    if grid_search_best_rf_params:
        try:
            rf_params = {
                'n_estimators': int(grid_search_best_rf_params['n_estimators']),
                'max_depth': int(grid_search_best_rf_params['max_depth']),
                'min_samples_leaf': int(grid_search_best_rf_params['min_samples_leaf']),
                'max_features': grid_search_best_rf_params['max_features'],
            }
            rf_params_source = 'track_d_grid_search'
        except (KeyError, TypeError, ValueError) as e:
            log.warning(f"Ignoring malformed grid_search_best_rf_params {grid_search_best_rf_params}: {e}")

    log.info("Track E random_forest hyperparameters source=%s params=%s", rf_params_source, rf_params)

    # Sanity-check the favourite-longshot correction on the exact prices every
    # candidate below will be scored against, before any model is fitted, so a
    # bad SP feed shows up as its own log line instead of as a puzzling A/E.
    flb_z_summary = _log_flb_z_summary(sp_val, race_ids_val, label='track_e_validation')

    candidates = {
        # Isotonic-calibrated: class_weight='balanced_subsample' (needed so the
        # forest actually splits on the ~12% winner class instead of always
        # predicting "loses") skews predict_proba far from true win frequency
        # — e.g. observed averaging ~0.63 on selected picks vs ~0.27-0.32 for
        # every boosted candidate on the same races. Ranking (ROI/strike rate)
        # is unaffected since that only needs relative order within a race, but
        # the raw probabilities are unusable wherever an absolute probability
        # matters (log-loss/Brier/ECE, ensemble averaging, EV-vs-market checks).
        # CalibratedClassifierCV rescales the output without touching what the
        # forest itself learned or how it ranks runners.
        #
        # Dec 2026: no class weighting and no isotonic wrapper. The wrapper
        # fitted the forest on time slices and averaged them, so the model that
        # shipped never saw all the data (the earliest slice saw about a
        # quarter). Unweighted forest probabilities are usable as they are, and
        # RaceConditionalLogit below fits the race-level calibration.
        'random_forest': RandomForestClassifier(random_state=42, n_jobs=-1, **rf_params),
    }
    log.info(
        "Track E split for random_forest: total_candidate_rows=%s train_rows=%s validation_rows=%s "
        "internal_tuning_train_rows=%s internal_tuning_eval_rows=%s",
        len(X), len(X_train), len(X_val), 0, 0
    )
    X_tune_train = X_tune_eval = y_tune_train = y_tune_eval = None
    try:
        import optuna
        optuna.logging.set_verbosity(optuna.logging.WARNING)
        X_train_reset = X_train.reset_index(drop=True)
        y_train_reset = y_won[train_mask].reset_index(drop=True)
        # Split the already time-ordered Track E training window by row position
        # for Optuna only.  A date-quantile mask can collapse to all-train/zero-
        # eval when many rows share the same meeting date around the cutoff; the
        # challenger final fit below must still use the full outer X_train window.
        tune_split_idx = int(len(X_train_reset) * 0.8)
        tune_split_idx = min(max(tune_split_idx, 1), max(len(X_train_reset) - 1, 1))
        X_tune_train = X_train_reset.iloc[:tune_split_idx]
        y_tune_train = y_train_reset.iloc[:tune_split_idx]
        X_tune_eval = X_train_reset.iloc[tune_split_idx:]
        y_tune_eval = y_train_reset.iloc[tune_split_idx:]
        race_ids_tune_train = race_ids_train[:tune_split_idx]
        race_ids_tune_eval = race_ids_train[tune_split_idx:]

        for mt in ('xgboost', 'lightgbm', 'catboost'):
            try:
                log.info(
                    "Track E split for %s: total_candidate_rows=%s train_rows=%s validation_rows=%s "
                    "internal_tuning_train_rows=%s internal_tuning_eval_rows=%s",
                    mt, len(X), len(X_train), len(X_val), len(X_tune_train), len(X_tune_eval)
                )
                if len(X_tune_train) < 50 or len(X_tune_eval) < 20:
                    raise ValueError("not enough training rows for safe internal tuning split")

                def objective(trial, model_type=mt):
                    model = _optional_classifier(model_type, trial)
                    model.fit(X_tune_train, y_tune_train)
                    scores = np.clip(_predict_win_scores(model, X_tune_eval), 1e-6, 1 - 1e-6)
                    # Tuned on what it is judged on: the share of each race
                    # given to the runner that won (Dec 2026; was per-horse
                    # yes/no log loss).
                    race_ll, _races = race_winner_log_loss(
                        scores, np.asarray(y_tune_eval, dtype=int), list(race_ids_tune_eval),
                    )
                    if race_ll is None:
                        return -float(log_loss(y_tune_eval, scores, labels=[0, 1]))
                    return -float(race_ll)

                # CatBoost gets a bigger trial budget by default (see the wider
                # search space in _optional_classifier above) — compute freed
                # up by reducing Track D's RF grid search is spent here rather
                # than split evenly across all three boosted candidates.
                default_trials = {'catboost': '24'}.get(mt, '12')
                study = optuna.create_study(direction='maximize')
                study.optimize(
                    objective,
                    n_trials=int(os.environ.get(f'ML_OPTUNA_TRIALS_{mt.upper()}', os.environ.get('ML_OPTUNA_TRIALS', default_trials))),
                    timeout=int(os.environ.get('ML_OPTUNA_TIMEOUT_SECONDS', '180')),
                    show_progress_bar=False
                )
                # Calibrate the tuned model itself, not just penalise its raw
                # log loss/Brier/ECE after the fact in the Champion Score.
                # Previously only random_forest above got isotonic calibration
                # via CalibratedClassifierCV — every boosted challenger trained
                # and shipped raw predict_proba output, so their probabilities
                # were never actually corrected, only scored down for being
                # uncalibrated. Same treatment as random_forest: calibration is
                # part of fitting the candidate, not a post-hoc score penalty.
                # Dec 2026: fitted once on the whole training window. The old
                # isotonic wrapper averaged fits on time slices; the race-level
                # conditional logit below does the calibration.
                candidates[mt] = _optional_classifier(mt, study.best_trial)
            except Exception as e:
                log.warning(f"Skipping {mt} challenger; training/tuning failed: {e}")
    except Exception as e:
        log.warning(f"Skipping boosted challengers; Optuna unavailable or failed to initialise: {e}")

    # Neural-net candidate (2026-07 audit): StandardScaler + MLP(64,32), the
    # exact configuration validated on the 75/25 holdout methodology (best dev
    # walk-forward mean ROI of any candidate: -1.7% vs -9.1% for tuned
    # CatBoost; 2nd-best untouched-holdout ROI at -3.5%). Left uncalibrated:
    # MLPClassifier trains directly on log-loss so its probabilities are not
    # skewed the way the class-weighted RF's are, and only this exact
    # configuration was validated. Not added to the consensus ensemble below —
    # only the standalone candidate was tested.
    candidates['mlp'] = Pipeline([
        # The only candidate that cannot read a gap: it fills its own, from
        # its own training rows, inside the artifact.
        ('impute', SimpleImputer(strategy='median', keep_empty_features=True)),
        ('scaler', StandardScaler()),
        ('mlp', MLPClassifier(
            hidden_layer_sizes=(64, 32), alpha=1e-3, batch_size=512,
            learning_rate_init=1e-3, max_iter=200, early_stopping=True,
            n_iter_no_change=10, validation_fraction=0.15, random_state=42,
        )),
    ])
    log.info(
        "Track E split for mlp: total_candidate_rows=%s train_rows=%s validation_rows=%s "
        "internal_tuning_train_rows=%s internal_tuning_eval_rows=%s",
        len(X), len(X_train), len(X_val), 0, 0
    )

    # Race-grouped ranking candidate. Every other candidate above is pointwise:
    # each horse carries its own win/loss label and is scored without reference
    # to the field it ran against. This one is trained on pairs WITHIN a race —
    # did the actual winner outrank the actual losers? — which is the structure
    # the problem actually has (exactly one winner per race) and the only thing
    # a bet ever depends on (the order within a race, never an absolute
    # probability).
    #
    # Its raw output is not a probability, so RaceGroupedRanker converts it with
    # a per-race softmax (the Plackett-Luce first-place probability) before
    # anything downstream sees it. A pairwise ranking loss never learns how
    # confident to be, so the spread of that softmax is arbitrary; the
    # RaceConditionalLogit wrapper applied to every candidate below fits it
    # against actual winners. Together they let it feed
    # evaluate_model_on_validation, Kelly staking, the market blend and the
    # consensus ensemble with no special-casing in any of them.
    #
    # Left untuned for its first run, like the mlp candidate: a fixed sensible
    # configuration competing on the same footing as everything else answers
    # "does ranking beat pointwise here at all" before any compute is spent
    # tuning it. LightGBM's LGBMRanker is the drop-in fallback if XGBoost's
    # ranker underperforms — same idea, also already a dependency.
    candidates['xgboost_ranker'] = RaceGroupedRanker(
        objective=os.environ.get('ML_RANKER_OBJECTIVE', 'rank:pairwise'),
        n_estimators=int(os.environ.get('ML_RANKER_N_ESTIMATORS', '200')),
        max_depth=int(os.environ.get('ML_RANKER_MAX_DEPTH', '4')),
        learning_rate=float(os.environ.get('ML_RANKER_LEARNING_RATE', '0.06')),
        subsample=0.9,
        colsample_bytree=0.9,
        random_state=42,
    )
    log.info(
        "Track E split for xgboost_ranker: total_candidate_rows=%s train_rows=%s validation_rows=%s "
        "internal_tuning_train_rows=%s internal_tuning_eval_rows=%s train_races=%s validation_races=%s",
        len(X), len(X_train), len(X_val), 0, 0,
        len(set(race_ids_train)), len(set(race_ids_val)),
    )

    # Race-level calibration for every candidate. Whatever a candidate emits —
    # an independent per-horse probability, or a ranker's softmax whose spread
    # nobody trained — becomes a race win probability through a conditional
    # logit whose beta is fitted on races that candidate never trained on
    # (model_classes.RaceConditionalLogit). From here on every candidate's
    # numbers sum to 1 within a race and are tuned against actual winners,
    # which is what the A/E ratio, the market blend and joint Kelly staking all
    # assume they are being given. Wrapped here, after tuning, so Optuna still
    # searches the bare model and every downstream path — the holdout, the
    # walk-forward folds, the ensembles, the saved artifact — gets the
    # calibrated one without knowing it.
    # Lean candidate (Oct 2026): the same idea as the others with far fewer
    # inputs. It drops the groups the last nightly ablation report marked DROP
    # and keeps the top ML_LEAN_TOP_K inputs by gain on its own training rows
    # (see model_classes.LeanLightGBMClassifier). Competes like any other.
    lean_top_k = int(os.environ.get('ML_LEAN_TOP_K', '60'))
    if lean_top_k > 0:
        lean_drop = tuple(c for c in (lean_drop_columns or ()) if c in set(X.columns))
        candidates['lightgbm_lean'] = LeanLightGBMClassifier(top_k=lean_top_k, drop_columns=lean_drop)
        log.info("Track E lightgbm_lean: top_k=%s, dropping %s input(s) the ablation report marked DROP",
                 lean_top_k, len(lean_drop))

    candidates = {mt: RaceConditionalLogit(model) for mt, model in candidates.items()}

    fitted = {}
    results = []
    selection_frames = {}
    field_frames = {}
    for mt, model in candidates.items():
        try:
            _fit_candidate(model, X_train, y_won[train_mask], race_ids=race_ids_train)
            metrics = evaluate_model_on_validation(model, X_val, y_won_val, race_ids_val, sp_val)
            metrics['race_calibration'] = dict(getattr(model, 'calibration_', None) or {})
            log.info(
                "Race-level conditional logit for %s: beta=%.3f status=%s calibration_races=%s "
                "winner_log_loss=%s (beta=1.0 would have been %s)",
                mt, float(getattr(model, 'beta_', 1.0)), metrics['race_calibration'].get('status'),
                metrics['race_calibration'].get('races'),
                metrics['race_calibration'].get('log_loss'), metrics['race_calibration'].get('identity_log_loss'),
            )
            selection_frames[mt], field_frames[mt] = _top_selection_and_field(model, X_val, y_won_val, race_ids_val, sp_val)
            fitted[mt] = model
            results.append({'model_type': mt, 'model_name': mt.replace('_', ' ').title(), 'model': model, 'metrics': metrics})
        except Exception as e:
            if mt == 'random_forest':
                raise
            log.warning(f"Skipping {mt} challenger; final fit/evaluation failed: {e}")

    # Walk-forward stability for each base candidate is computed here (before the
    # ensemble is built) so it can both (a) inform ensemble member weights below
    # and (b) avoid a second, redundant walk-forward pass over the same models later.
    fold_boundaries = []
    try:
        fold_boundaries = _log_walk_forward_fold_composition(dates_ordered, tracks_ordered)
    except Exception as e:
        log.warning(f"Walk-forward fold composition logging failed (non-fatal): {e}")

    walk_forward_by_model = {}
    blended_results = []
    for result in results:
        walk_forward_by_alpha = {}
        oof_folds = []
        try:
            # One walk-forward pass covers the unblended candidate AND every
            # blend weight in the grid: the folds are fitted once and re-scored
            # per alpha (see _walk_forward_metrics_for_alphas).
            walk_forward_by_alpha = _walk_forward_metrics_for_alphas(
                result['model'], X, y_won, sp_values, race_ids,
                alphas=[None] + list(MARKET_BLEND_ALPHA_GRID), oof_sink=oof_folds,
            )
            walk_forward = walk_forward_by_alpha[None]
        except Exception as e:
            log.warning(f"Walk-forward stability check failed for {result['model_type']}: {e}")
            walk_forward = {'n_splits': 0, 'n_splits_requested': WALK_FORWARD_N_SPLITS, 'folds': [], 'roi_std': 0.0, 'strike_rate_std': 0.0, 'embargo_rows': WALK_FORWARD_EMBARGO_ROWS}
        walk_forward['fold_boundaries'] = fold_boundaries
        result['metrics']['walk_forward'] = walk_forward
        walk_forward_by_model[result['model_type']] = walk_forward
        log.info(
            "Walk-forward stability for %s: folds=%s roi_std=%.2f strike_rate_std=%.2f fold_rois=%s",
            result['model_type'], walk_forward['n_splits'], walk_forward['roi_std'], walk_forward['strike_rate_std'],
            [round(f['roi'], 1) for f in walk_forward['folds']],
        )

        # Market-blended form of this same candidate, if the grid found a blend
        # weight that beats ignoring the market. Added as a separate entry in
        # `results` and left to win or lose on Champion Score like any other
        # challenger — the same shape as the ensemble variants below.
        if walk_forward_by_alpha:
            try:
                blended = _blended_candidate(
                    result, walk_forward_by_alpha, fold_boundaries,
                    X_val, y_won_val, race_ids_val, sp_val, oof_folds=oof_folds,
                )
                if blended is not None:
                    selection_frames[blended['model_type']], field_frames[blended['model_type']] = _top_selection_and_field(
                        blended['model'], X_val, y_won_val, race_ids_val, sp_val,
                        blend_alpha=blended['blend_alpha'],
                    )
                    blended_results.append(blended)
            except Exception as e:
                log.warning(f"Market-blend search failed for {result['model_type']} (non-fatal): {e}")
    results.extend(blended_results)

    # Market-offset candidate (Oct 2026): starts every runner at the market's
    # own FLB-corrected probability and learns only the correction. Same
    # holdout, same walk-forward folds, same scoring as everyone else; it just
    # needs the market column, which no other candidate sees. Not blended (the
    # market is already inside it) and not part of the consensus ensemble.
    if os.environ.get('ML_MARKET_OFFSET_CANDIDATE', '1').strip().lower() not in ('0', 'false', 'no', 'off'):
        try:
            X_mkt = _with_market_column(X, sp_values, race_ids)
            X_train_mkt = X_train.copy()
            X_train_mkt[MARKET_OFFSET_COL] = X_mkt.loc[X_train.index, MARKET_OFFSET_COL].to_numpy()
            X_val_mkt = X_val.copy()
            X_val_mkt[MARKET_OFFSET_COL] = X_mkt.loc[X_val.index, MARKET_OFFSET_COL].to_numpy()
            offset_model = RaceConditionalLogit(MarketOffsetClassifier())
            _fit_candidate(offset_model, X_train_mkt, y_won[train_mask], race_ids=race_ids_train)
            setattr(offset_model, USES_MARKET_OFFSET_ATTR, True)
            offset_metrics = evaluate_model_on_validation(offset_model, X_val_mkt, y_won_val, race_ids_val, sp_val)
            offset_metrics['race_calibration'] = dict(getattr(offset_model, 'calibration_', None) or {})
            offset_wf = _walk_forward_metrics_for_model(offset_model, X_mkt, y_won, sp_values, race_ids)
            offset_wf['fold_boundaries'] = fold_boundaries
            offset_metrics['walk_forward'] = offset_wf
            offset_metrics['market_offset'] = True
            selection_frames['market_offset_lgbm'], field_frames['market_offset_lgbm'] = _top_selection_and_field(
                offset_model, X_val_mkt, y_won_val, race_ids_val, sp_val,
            )
            results.append({
                'model_type': 'market_offset_lgbm',
                'model_name': 'Market Offset (LightGBM)',
                'model': offset_model,
                'metrics': offset_metrics,
                'feature_names': list(X_mkt.columns),
            })
            log.info(
                "Market-offset candidate: holdout race_log_loss_vs_market=%s fold gaps=%s beta=%.3f",
                offset_metrics.get('race_log_loss_vs_market'),
                [round(-g, 4) for g in _fold_market_skill(offset_wf)],
                float(getattr(offset_model, 'beta_', 1.0)),
            )
        except Exception as e:
            log.warning(f"Market-offset candidate failed (non-fatal): {e}")

    # Consensus ensemble is built from the RF/boosted/ranker members. The mlp
    # candidate competes standalone: only the standalone configuration was
    # holdout-validated, so it must not silently change ensemble behaviour.
    #
    # The ranker IS included. Every member is a RaceConditionalLogit, so every
    # member's probabilities already sum to 1 within a race and the weighted
    # average of them does too: the consensus is a mixture of race books, and
    # no member's vote is shrunk or inflated by the scale its raw outputs
    # happened to come out on.
    ensemble_eligible = {mt: model for mt, model in fitted.items() if mt not in ('mlp', 'lightgbm_lean')}
    if len(ensemble_eligible) > 1:
        ensemble_members = list(ensemble_eligible.items())
        ensemble_weights = []
        have_oos_tune_split = (
            X_tune_train is not None and X_tune_eval is not None
            and len(X_tune_train) > 0 and len(X_tune_eval) > 0
        )
        # Used for the fold-completion factor below: a member that completed
        # fewer walk-forward folds than the best-covered member in this run
        # (e.g. one fold skipped for a single-class training slice) is less
        # proven and gets discounted relative to that maximum.
        max_completed_folds = max(
            (int((walk_forward_by_model.get(mt) or {}).get('n_splits', 0) or 0) for mt, _ in ensemble_members),
            default=0,
        )
        for mt, model in ensemble_members:
            try:
                if have_oos_tune_split:
                    # Weight members by OUT-OF-SAMPLE error on a held-out slice of
                    # the training window (a shadow refit on X_tune_train, scored
                    # on X_tune_eval), never on the data the member was actually
                    # fit on. Weighting by in-sample/training error rewards
                    # overfitting: a member that just memorised X_train would
                    # look artificially good and dominate the ensemble.
                    oos_model = clone(model)
                    _fit_candidate(oos_model, X_tune_train, y_tune_train, race_ids=race_ids_tune_train)
                    oos_preds = _predict_win_scores(oos_model, X_tune_eval, race_ids=race_ids_tune_eval)
                    oos_mse = float(mean_squared_error(y_tune_eval, oos_preds))
                    base_weight = 1.0 / max(oos_mse, 0.0001)
                else:
                    base_weight = 1.0
            except Exception:
                base_weight = 1.0

            walk_forward = walk_forward_by_model.get(mt) or {}
            # Cross-fold walk-forward stability. Linear (not squared)
            # inverse-variance on purpose, so it nudges toward consistency
            # without letting it dominate the OOS-error signal above.
            roi_std = float(walk_forward.get('roi_std', 0.0) or 0.0)
            stability_factor = 1.0 / (roi_std + 1.0)

            # Performance factor: reward the *level* of walk-forward ROI, not
            # just its variance. Rewarding low roi_std alone lets a model that
            # is "consistently bad" (every fold worse than the market
            # baseline) out-score one that is "consistently good" simply for
            # having lower variance — that's exactly what happened to
            # random_forest in run #137 (folds -16.7%/-17.9% ROI, both worse
            # than the -13.6% baseline, yet it received the largest weight).
            fold_rois = [float(f.get('roi', 0.0) or 0.0) for f in (walk_forward.get('folds') or []) if f.get('bets', 0)]
            if not fold_rois:
                # No walk-forward data available for this member (e.g. dataset
                # too small) — stay neutral rather than penalising it.
                performance_factor = 1.0
            else:
                margin = float(np.mean(fold_rois)) - baseline_roi
                if margin > 0:
                    performance_factor = 1.0 + (margin / 100.0)
                else:
                    # Heavily discount (not zero — a bad-market run where every
                    # member trails baseline shouldn't collapse every weight
                    # to nothing) members that don't beat the market baseline.
                    performance_factor = 0.05

            # Fold-count-aware: discount members proportionally to how many
            # walk-forward folds they actually completed versus the
            # best-covered member, so a model that silently ran on fewer
            # folds isn't treated as equally reliable as one that ran on all
            # of them.
            completed_folds = int(walk_forward.get('n_splits', 0) or 0)
            fold_completion_factor = (completed_folds / max_completed_folds) if max_completed_folds > 0 else 1.0

            ensemble_weights.append(base_weight * stability_factor * performance_factor * fold_completion_factor)
        ensemble = ConsensusRegressor(ensemble_members, weights=ensemble_weights)
        _fit_candidate(ensemble, X_train, y_won[train_mask], race_ids=race_ids_train)
        metrics = evaluate_model_on_validation(ensemble, X_val, y_won_val, race_ids_val, sp_val)
        metrics['ensemble_weights'] = dict(zip([name for name, _ in ensemble_members], ensemble.weights_.tolist()))
        selection_frames['ensemble'], field_frames['ensemble'] = _top_selection_and_field(ensemble, X_val, y_won_val, race_ids_val, sp_val)
        results.append({'model_type': 'ensemble', 'model_name': 'Ensemble / Consensus', 'model': ensemble, 'metrics': metrics})
        log.info("Ensemble member weights (OOS-error x stability x performance x fold-completion): %s", metrics['ensemble_weights'])

        # Expand the ensemble configuration search beyond the single heuristic
        # weighting above: try alternative weighting schemes and let them
        # compete for Champion Score on the exact same validation races,
        # rather than assuming the heuristic weights are already optimal.
        # 'equal_weight' is the simple-averaging baseline the heuristic scheme
        # is meant to beat; 'catboost_weighted' emphasises CatBoost, which
        # showed by far the best walk-forward stability of any base candidate.
        ensemble_variants = {
            'ensemble_equal_weight': [1.0 for _ in ensemble_members],
        }
        if any(mt == 'catboost' for mt, _ in ensemble_members):
            ensemble_variants['ensemble_catboost_weighted'] = [
                (3.0 if mt == 'catboost' else 1.0) for mt, _ in ensemble_members
            ]
        for variant_name, variant_weights in ensemble_variants.items():
            try:
                variant = ConsensusRegressor(ensemble_members, weights=variant_weights)
                _fit_candidate(variant, X_train, y_won[train_mask], race_ids=race_ids_train)
                variant_metrics = evaluate_model_on_validation(variant, X_val, y_won_val, race_ids_val, sp_val)
                variant_metrics['ensemble_weights'] = dict(zip([name for name, _ in ensemble_members], variant.weights_.tolist()))
                selection_frames[variant_name], field_frames[variant_name] = _top_selection_and_field(variant, X_val, y_won_val, race_ids_val, sp_val)
                results.append({
                    'model_type': variant_name,
                    'model_name': f"Ensemble ({variant_name.replace('ensemble_', '').replace('_', ' ').title()})",
                    'model': variant, 'metrics': variant_metrics,
                })
                log.info("Ensemble variant %s weights: %s", variant_name, variant_metrics['ensemble_weights'])
            except Exception as e:
                log.warning(f"Skipping ensemble variant {variant_name}: {e}")

    # Walk-forward stability for the base candidates was already computed above
    # (before ensemble construction, so it could feed ensemble weighting too).
    # The ensemble variants didn't exist yet at that point, so score them now —
    # and search their blend weight too, so an ensemble competes in the same
    # two forms every base candidate does.
    ensemble_blended_results = []
    for result in list(results):
        if 'walk_forward' in result['metrics']:
            continue
        walk_forward_by_alpha = {}
        oof_folds = []
        try:
            walk_forward_by_alpha = _walk_forward_metrics_for_alphas(
                result['model'], X, y_won, sp_values, race_ids,
                alphas=[None] + list(MARKET_BLEND_ALPHA_GRID), oof_sink=oof_folds,
            )
            walk_forward = walk_forward_by_alpha[None]
        except Exception as e:
            log.warning(f"Walk-forward stability check failed for {result['model_type']}: {e}")
            walk_forward = {'n_splits': 0, 'n_splits_requested': WALK_FORWARD_N_SPLITS, 'folds': [], 'roi_std': 0.0, 'strike_rate_std': 0.0, 'embargo_rows': WALK_FORWARD_EMBARGO_ROWS}
        walk_forward['fold_boundaries'] = fold_boundaries
        result['metrics']['walk_forward'] = walk_forward
        log.info(
            "Walk-forward stability for %s: folds=%s roi_std=%.2f strike_rate_std=%.2f fold_rois=%s",
            result['model_type'], walk_forward['n_splits'], walk_forward['roi_std'], walk_forward['strike_rate_std'],
            [round(f['roi'], 1) for f in walk_forward['folds']],
        )
        if walk_forward_by_alpha:
            try:
                blended = _blended_candidate(
                    result, walk_forward_by_alpha, fold_boundaries,
                    X_val, y_won_val, race_ids_val, sp_val, oof_folds=oof_folds,
                )
                if blended is not None:
                    selection_frames[blended['model_type']], field_frames[blended['model_type']] = _top_selection_and_field(
                        blended['model'], X_val, y_won_val, race_ids_val, sp_val,
                        blend_alpha=blended['blend_alpha'],
                    )
                    # The ensemble's own weights describe the same estimator,
                    # so they belong on the blended entry too.
                    if 'ensemble_weights' in result['metrics']:
                        blended['metrics']['ensemble_weights'] = result['metrics']['ensemble_weights']
                    ensemble_blended_results.append(blended)
            except Exception as e:
                log.warning(f"Market-blend search failed for {result['model_type']} (non-fatal): {e}")
    results.extend(ensemble_blended_results)

    # Persist the exact training-split median used above on every candidate so
    # live inference (ml_predict.py) can fill missing/unseen features with the
    # same values the model was actually trained against, instead of 0. Runs
    # here, after the last candidate has been added, so nothing that competes
    # can reach an artifact without it.
    train_median_dict = train_median.to_dict()
    for result in results:
        result['model']._form_analyst_feature_medians = train_median_dict
        setattr(result['model'], NATIVE_MISSING_ATTR, NATIVE_MISSING)

    n_candidates = len(fitted)
    agreement_summary = {f'{n}_of_{n_candidates}': 0 for n in range(n_candidates, 0, -1)}
    if fitted:
        val_frame = pd.DataFrame({'race_id': race_ids_val, 'row_id': range(len(race_ids_val))})
        selections_by_model = {}
        for mt, model in fitted.items():
            temp = val_frame.copy()
            temp['pred'] = _predict_win_scores(model, X_val, race_ids=race_ids_val)
            selections_by_model[mt] = temp.loc[temp.groupby('race_id')['pred'].idxmax()].set_index('race_id')['row_id'].to_dict()
        for race_id in val_frame['race_id'].unique():
            chosen = [sel.get(race_id) for sel in selections_by_model.values()]
            max_agreement = max(chosen.count(row_id) for row_id in set(chosen))
            key = f'{max_agreement}_of_{n_candidates}'
            agreement_summary[key] = agreement_summary.get(key, 0) + 1
    for result in results:
        result['agreement_summary'] = agreement_summary

    _audit_validation_betting_pipeline(selection_frames, race_ids_val, sp_val)

    log.info("ML competition per-model metrics on identical validation races:")
    for result in sorted(results, key=lambda r: r['model_type']):
        m = result['metrics']
        log.info(
            "  %s | ROI=%.1f%% Profit=%.1fu Strike=%.1f%% Bets=%s Winners=%s "
            "AvgWinnerSP=%.2f AvgSelectionSP=%.2f AvgPredProb=%.4f "
            "AvgWinnerPredProb=%.4f AvgLoserPredProb=%.4f",
            result['model_name'], m['roi'], m['profit_units'], m['strike_rate'],
            m['number_of_bets'], m['winners'], m['average_winner_sp'],
            m['average_selection_sp'], m['average_predicted_probability'],
            m['average_winner_predicted_probability'], m['average_loser_predicted_probability']
        )

    if 'random_forest' in selection_frames:
        comparisons = {}
        for result in sorted(results, key=lambda r: r['model_type']):
            mt = result['model_type']
            if mt == 'random_forest' or mt not in selection_frames:
                continue
            comparison = _compare_model_selections(
                'random_forest', mt, selection_frames['random_forest'], selection_frames[mt]
            )
            comparisons[mt] = comparison
            result['rf_comparison'] = comparison
            result['agreement_summary'] = {**result.get('agreement_summary', {}), 'vs_random_forest': comparison}
            log.info(
                "RF vs %s selection comparison: same_horse_races=%s different_horse_races=%s "
                "challenger_wins_when_disagreed=%s random_forest_wins_when_disagreed=%s "
                "challenger_only_winner_avg_sp=%.2f random_forest_only_winner_avg_sp=%.2f "
                "challenger_disagreement_profit=%.1fu random_forest_disagreement_profit=%.1fu",
                mt, comparison['same_selection_races'], comparison['different_selection_races'],
                comparison['challenger_wins_when_disagreed'], comparison['random_forest_wins_when_disagreed'],
                comparison['challenger_only_winner_avg_sp'], comparison['random_forest_only_winner_avg_sp'],
                comparison['challenger_disagreement_profit_units'], comparison['random_forest_disagreement_profit_units']
            )
        for result in results:
            if result['model_type'] == 'random_forest':
                result['agreement_summary'] = {**result.get('agreement_summary', {}), 'challenger_comparisons': comparisons}

    all_negative = bool(results) and all(r['metrics']['roi'] < 0 for r in results)
    best_by_roi = max(results, key=lambda r: r['metrics']['roi']) if results else None
    log.info(
        "ML validation ROI diagnostic summary: all_models_negative=%s likely_cause=%s "
        "evaluation_audit=identical_races_sp_rules_one_bet_per_race_no_pre_roi_filtering best_validation_roi_model=%s "
        "most_likely_roi_improvement_change=%s",
        all_negative,
        "validation_period_or_top-pick_model_edge_at_recorded_SP_not_betting_evaluation" if all_negative else "model_selection_differences",
        best_by_roi['model_type'] if best_by_roi else None,
        "add_or_tune_value/odds-aware bet filtering after this diagnostics-only audit"
    )

    for result in results:
        m = result['metrics']
        stability_penalty = abs(m['stability']['roi_last_100'] - m['roi']) + abs(m['stability']['roi_last_250'] - m['roi'])
        calibration_penalty = (m['log_loss'] * 10.0) + (m['brier_score'] * 25.0) + (m['calibration']['expected_calibration_error'] * 100.0)
        result['selection_score'] = _selection_score_from_metrics({**m, 'selection_score': None})
    best = max(results, key=lambda r: (r['selection_score'], r['metrics']['roi'], r['metrics']['strike_rate']))
    blended_entries = [r for r in results if r['metrics'].get('market_blend_alpha') is not None]
    log.info(
        "Market blend summary: candidates_with_a_winning_blend=%s of %s scored | %s",
        len(blended_entries), len(results),
        ", ".join(
            f"{r['model_type']}(a={r['metrics']['market_blend_alpha']:.2f}, "
            f"b={(r['metrics'].get('market_blend_beta') if r['metrics'].get('market_blend_beta') is not None else 1 - r['metrics']['market_blend_alpha']):.2f}, "
            f"score={r['selection_score']:.2f})"
            for r in sorted(blended_entries, key=lambda r: -r['selection_score'])
        ) or "no candidate beat ignoring the market",
    )
    log.info(
        "ML model selection on untouched chronological test set: best=%s selection_score=%.3f roi=%.1f%% sr=%.1f%% log_loss=%.4f brier=%.4f ece=%.4f bets=%s",
        best['model_type'], best['selection_score'], best['metrics']['roi'], best['metrics']['strike_rate'],
        best['metrics']['log_loss'], best['metrics']['brier_score'],
        best['metrics']['calibration']['expected_calibration_error'], best['metrics']['number_of_bets']
    )
    val_dates = dates.iloc[order].reset_index(drop=True)[val_mask]
    validation_period = {
        'start': val_dates.min().date().isoformat() if len(val_dates) and pd.notna(val_dates.min()) else None,
        'end': val_dates.max().date().isoformat() if len(val_dates) and pd.notna(val_dates.max()) else None,
        'cutoff': cutoff.date().isoformat() if pd.notna(cutoff) else None,
    }
    # Same jockey/trainer point-in-time snapshot coverage build_training_set()
    # computed and logged for this run (all candidates here were trained on the
    # same X, so the coverage is identical across them) — carried into
    # selection_metrics so save_best_model_to_db can compare it against the
    # stored champion's coverage at promotion time.
    run_snapshot_coverage = getattr(build_training_set, 'last_snapshot_coverage', None) or {}
    for result in results:
        result['metrics']['selection_score'] = result['selection_score']
        result['metrics']['validation_period'] = validation_period
        result['metrics']['jockey_snapshot_coverage_pct'] = run_snapshot_coverage.get('jockey_snapshot_coverage_pct')
        result['metrics']['trainer_snapshot_coverage_pct'] = run_snapshot_coverage.get('trainer_snapshot_coverage_pct')
        # Identical for every candidate (same validation SPs), but stored per
        # model so a persisted metrics blob carries the evidence that its A/E
        # was measured against a sane book.
        result['metrics']['flb_z_summary'] = flb_z_summary
        result['metrics'] = _stamp_selection_metrics(result['metrics'])
        try:
            selections = selection_frames.get(result['model_type'])
            result['metrics']['value_edge_analysis'] = _value_edge_backtest(selections)
            field_analysis = _field_value_backtest(field_frames.get(result['model_type']))
            result['metrics']['field_value_analysis'] = field_analysis
            log.info(
                "Value filter table for %s (audit only) top-pick: %s",
                result['model_type'],
                _format_value_rows(result['metrics']['value_edge_analysis'].get('thresholds', [])),
            )
            log.info(
                "Value filter table for %s (audit only) any-runner: %s",
                result['model_type'], _format_value_rows(field_analysis.get('thresholds', [])),
            )
        except Exception as e:
            log.warning(f"Value-edge diagnostic failed for {result['model_type']} (non-fatal): {e}")

    try:
        retest = _retest_champion_recipe(
            X, y_won, sp_values, race_ids, X_train, y_won[train_mask], race_ids_train,
            X_val, y_won_val, race_ids_val, sp_val, fold_boundaries,
        )
        if retest is not None:
            retest['metrics']['validation_period'] = validation_period
            retest['metrics']['jockey_snapshot_coverage_pct'] = run_snapshot_coverage.get('jockey_snapshot_coverage_pct')
            retest['metrics']['trainer_snapshot_coverage_pct'] = run_snapshot_coverage.get('trainer_snapshot_coverage_pct')
            best['metrics']['champion_retest'] = retest
    except Exception as e:
        log.warning(f"Champion re-test on tonight's data failed (non-fatal, stored score used): {e}")

    best_analysis = (best['metrics'].get('value_edge_analysis') or {})
    baseline_row = next((r for r in best_analysis.get('thresholds', []) if r['min_edge'] == 0.0), None)
    best_threshold = best_analysis.get('best_threshold')
    best_threshold_row = next(
        (r for r in best_analysis.get('thresholds', []) if r['min_edge'] == best_threshold), None
    ) if best_threshold is not None else None
    if baseline_row and best_threshold_row:
        log.info(
            "Value/odds-aware bet filtering diagnostic for %s (no promotion/selection-score effect — audit only): "
            "no_filter roi=%.1f%% bets=%s vs min_edge=%.2f roi=%.1f%% bets=%s strike_rate=%.1f%%",
            best['model_type'], baseline_row['roi_pct'], baseline_row['bets'],
            best_threshold_row['min_edge'], best_threshold_row['roi_pct'], best_threshold_row['bets'],
            best_threshold_row['strike_rate_pct'],
        )
    return best, results


# ─────────────────────────────────────────────
# SAVE BEST MODEL TO DB (persists across container restarts)
# ─────────────────────────────────────────────
def save_best_model_to_db(pkl_file, combined_score, run_id, model_type='random_forest',
                          model_name='Random Forest', validation_metrics=None):
    """
    Store Challenger .pkl in the database and only activate it if it beats Champion.
    """
    today = datetime.utcnow().date()
    if validation_metrics:
        validation_metrics = _stamp_selection_metrics(validation_metrics)
    with open(pkl_file, 'rb') as f:
        pkl_bytes = f.read()

    saved_model = joblib.load(pkl_file)
    saved_features = getattr(saved_model, 'feature_names_in_', None)
    if saved_features is None:
        saved_features = getattr(saved_model, '_form_analyst_expected_features', [])
    expected_feature_count = len(list(saved_features)) if saved_features is not None else 0
    # An artifact with no persisted feature list is unusable in production no
    # matter how it scores, so it can never be promoted through this path.
    challenger_feature_list_missing = _stored_feature_list(saved_model) is None

    # Promotion-time half of the feature contract: every feature this artifact
    # was trained on must be generatable by live scoring (ml_predict.py), or a
    # "better" challenger would win the competition and then have its new
    # signal silently median-filled on every real meeting. main() already
    # blocks such candidates via _artifact_feature_contract_ok, but this gate
    # protects the actual promotion decision for artifacts saved through any
    # other path.
    live_feature_names = _live_scoring_feature_names()
    not_live_computable = []
    if live_feature_names is not None and saved_features is not None:
        live_set = set(live_feature_names) | set(_live_optional_feature_names())
        not_live_computable = [str(x) for x in list(saved_features) if str(x) not in live_set]

    with engine.connect() as conn:
        champion = conn.execute(text("""
            SELECT id, validation_roi, validation_strike_rate,
                   validation_profit_units, validation_bets, validation_drawdown,
                   validation_longest_losing_streak, validation_bankroll_growth, validation_volatility,
                   combined_score, selection_metrics
            FROM backtest_best_model
            WHERE is_active = TRUE
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
        val_roi = (validation_metrics or {}).get('roi')
        val_sr = (validation_metrics or {}).get('strike_rate')
        val_profit = (validation_metrics or {}).get('profit_units')
        val_bets = (validation_metrics or {}).get('number_of_bets', 0)
        val_drawdown = (validation_metrics or {}).get('drawdown')
        val_losing_streak = (validation_metrics or {}).get('longest_losing_streak')
        val_bankroll_growth = (validation_metrics or {}).get('bankroll_growth')
        val_volatility = (validation_metrics or {}).get('volatility')
        challenger_id = conn.execute(text("""
            INSERT INTO backtest_best_model
            (run_date, combined_score, pkl_data, run_id, is_active, validation_roi,
             validation_strike_rate, validation_profit_units, validation_bets, validation_drawdown,
             validation_longest_losing_streak, validation_bankroll_growth, validation_volatility,
             model_type, model_name, model_version, artifact_filename, expected_feature_count, scoring_formula_version,
             selection_metrics, promotion_reason)
            VALUES (:d, :score, :data, :run_id, FALSE, :val_roi, :val_sr, :val_profit, :val_bets,
                    :val_drawdown, :val_losing_streak, :val_bankroll_growth, :val_volatility,
                    :model_type, :model_name, :model_version, :artifact_filename,
                    :expected_feature_count, :scoring_formula_version, :selection_metrics,
                    'Saved as challenger pending champion comparison')
            RETURNING id
        """), {'d': today, 'score': combined_score, 'data': pkl_bytes, 'run_id': run_id,
               'val_roi': val_roi, 'val_sr': val_sr, 'val_profit': val_profit, 'val_bets': val_bets,
               'val_drawdown': val_drawdown, 'val_losing_streak': val_losing_streak,
               'val_bankroll_growth': val_bankroll_growth, 'val_volatility': val_volatility,
               'model_type': model_type, 'model_name': model_name,
               'model_version': MODEL_VERSION,
               'artifact_filename': os.path.basename(pkl_file),
               'expected_feature_count': expected_feature_count,
               'scoring_formula_version': (validation_metrics or {}).get('scoring_formula_version'),
               'selection_metrics': json.dumps(validation_metrics or {})}).fetchone()[0]

        promote = False
        reason = "Rejected: validation sample too small"
        champion_roi = float(champion[1]) if champion and champion[1] is not None else None
        champion_sr = float(champion[2]) if champion and champion[2] is not None else None
        champion_metrics = {}
        if champion and champion[10]:
            try:
                champion_metrics = json.loads(champion[10])
            except Exception:
                champion_metrics = {}
        champion_permanently_broken = bool(champion_metrics.get('permanently_incompatible'))
        if champion is not None and not champion_permanently_broken:
            _assert_champion_comparable(champion[0], champion_metrics, run_id=run_id, conn=conn)
            resolve_pipeline_alert(conn, 'champion_scoring_formula_mismatch')
        elif champion_permanently_broken:
            log.warning(
                "Active champion id=%s is permanently incompatible (feature contract predates the current "
                "feature set) — treating as no active champion so a validated challenger can be promoted "
                "on its own merits.", champion[0],
            )
        # Always recompute both scores from their raw metric components under
        # the CURRENT formula rather than trusting a stored/cached number —
        # otherwise a champion promoted under an older formula version (e.g.
        # before walk-forward scoring existed) keeps an artificial advantage
        # forever, since its frozen score would never reflect a later, harder
        # bar. Only fall back to the stored raw column if we have no metrics
        # at all to recompute from (very old rows with no selection_metrics).
        if champion_metrics:
            champion_score = _selection_score_from_metrics(champion_metrics, force_recompute=True)
        else:
            champion_score = float(champion[9]) if champion and champion[9] is not None else None

        # Tonight's re-test of the champion, on the same races and folds as this
        # challenger (see _retest_champion_recipe). When present it replaces the
        # stored numbers for the comparison only; the stored row is untouched.
        retest = (validation_metrics or {}).get('champion_retest') or {}
        champion_compare_metrics = champion_metrics
        if (champion is not None and not champion_permanently_broken
                and retest.get('champion_id') == champion[0] and retest.get('metrics')
                and _walk_forward_fold_count(retest['metrics']) >= MIN_WALK_FORWARD_FOLDS):
            log.info(
                "Champion id=%s compared on tonight's re-test: score %s -> %.3f",
                champion[0], f"{champion_score:.3f}" if champion_score is not None else "n/a", retest['score'],
            )
            champion_compare_metrics = retest['metrics']
            champion_score = retest['score']
            champion_roi = champion_compare_metrics.get('roi', champion_roi)
            champion_sr = champion_compare_metrics.get('strike_rate', champion_sr)

        # Hard invariant: an active champion must carry >= MIN_WALK_FORWARD_FOLDS
        # of walk-forward validation in its stored metadata (see Champion 74,
        # promoted before walk-forward evaluation existed, whose un-penalised
        # score was blocking every properly-validated challenger). A missing
        # WARNING log is easy to miss; this durably flags the condition in
        # ml_pipeline_alerts so it can't silently persist unnoticed, on top of
        # (not instead of) the existing 0.3x-weight/no-credit scoring penalty
        # that already lets a better-tested challenger outscore a stale champion.
        champion_fold_count = _walk_forward_fold_count(champion_metrics) if champion else None
        champion_is_stale = champion is not None and champion_fold_count < MIN_WALK_FORWARD_FOLDS
        if champion_is_stale:
            log.warning(
                "Active champion (id=%s) has only %s walk-forward fold(s) (< MIN_WALK_FORWARD_FOLDS=%s) — it was "
                "promoted before this check existed and has never been evaluated the way current challengers are. "
                "Its recomputed Champion Score %.3f reflects only a 0.3x-weighted holdout ROI with zero/partial "
                "walk-forward credit; recommend manually re-validating this model or triggering a rollback review.",
                champion[0], champion_fold_count, MIN_WALK_FORWARD_FOLDS,
                champion_score if champion_score is not None else -1.0,
            )
            champion_score_display = f"{champion_score:.3f}" if champion_score is not None else "n/a"
            record_pipeline_alert(
                conn, 'champion_missing_walk_forward_validation',
                message=(
                    f"Active champion id={champion[0]} has {champion_fold_count} walk-forward fold(s), below "
                    f"MIN_WALK_FORWARD_FOLDS={MIN_WALK_FORWARD_FOLDS}. Recomputed Champion Score under the current "
                    f"formula is {champion_score_display}. Run scripts/backfill_champion_walk_forward.py to backfill "
                    "its walk-forward metrics and, if a rejected challenger scores higher once the champion is "
                    "fairly evaluated, promote it."
                ),
                severity='blocking', run_id=run_id,
            )
        elif champion is not None:
            resolve_pipeline_alert(conn, 'champion_missing_walk_forward_validation')
        # No force_recompute here: validation_metrics was just produced by this
        # same run's run_model_competition, under the current formula — no
        # staleness risk. The champion (below) is the one loaded from a stored
        # DB row that may predate a scoring-rule change, which is why that side
        # needs the forced recompute.
        challenger_score = _selection_score_from_metrics(validation_metrics or {})
        challenger_roi = float(val_roi) if val_roi is not None else None
        challenger_sr = float(val_sr) if val_sr is not None else None
        challenger_sample_ok = int(val_bets or 0) >= MIN_VALIDATION_BETS
        # Deliberately no "validation ROI must be positive" flag here any more.
        # Promotion now picks the best-scoring ELIGIBLE candidate by Champion
        # Score, whether that score is built on a positive or a negative ROI:
        # a field in which every honest candidate loses money is still a field
        # with a best model in it, and refusing to promote it only pins live
        # scoring to an older model that is losing more. The sample-size,
        # strike-rate, feature-contract, walk-forward-fold and Champion-Score
        # edge gates below are untouched and still do the real filtering.
        challenger_sr_acceptable = challenger_sr is not None and challenger_sr >= MIN_PROMOTION_STRIKE_RATE_PCT

        # Statistical-significance gate, layered on top of the fixed Champion
        # Score margin: a challenger that only clears PROMOTION_SELECTION_SCORE_EDGE
        # because of one strong walk-forward fold out of WALK_FORWARD_N_SPLITS
        # shouldn't automatically win promotion — bootstrap the paired per-fold
        # ROI differences (challenger vs champion, same fold boundaries) and
        # require the improvement to be more than noise. None means "can't be
        # computed" (fewer than 2 comparable folds on either side) and is
        # treated as a pass-through, not a rejection, so this can't block
        # promotion when the champion has too little walk-forward history to
        # compare against in the first place (that case is already handled by
        # the stale-champion score penalty above).
        challenger_fold_rois = [
            float(f.get('roi', 0.0) or 0.0)
            for f in ((validation_metrics or {}).get('walk_forward') or {}).get('folds', [])
            if f.get('bets', 0)
        ]
        champion_fold_rois = [
            float(f.get('roi', 0.0) or 0.0)
            for f in (champion_compare_metrics.get('walk_forward') or {}).get('folds', [])
            if f.get('bets', 0)
        ]
        # v9: the paired test compares fold accuracy vs the market (negated so
        # higher = better), the same thing the score now leads on. Fold ROI is
        # the fallback only when either side has no fold log loss on record.
        challenger_fold_skill = _fold_market_skill((validation_metrics or {}).get('walk_forward'))
        champion_fold_skill = _fold_market_skill(champion_compare_metrics.get('walk_forward'))
        if len(challenger_fold_skill) >= 2 and len(champion_fold_skill) >= 2:
            bootstrap_p_value = _paired_bootstrap_p_value(challenger_fold_skill, champion_fold_skill)
        else:
            bootstrap_p_value = _paired_bootstrap_p_value(challenger_fold_rois, champion_fold_rois)
        # Deliberately no "at least one walk-forward fold must be positive"
        # veto here any more either. It was the last rule that could reject the
        # best-scoring eligible candidate purely on the SIGN of its results, and
        # it did exactly that on two consecutive nightly runs: every model this
        # pipeline currently produces loses money on every fold, so the veto
        # rejected the whole field each night and pinned live scoring to an
        # older, pre-fix champion indefinitely. Same reasoning as the removed
        # positive-ROI rule: a field in which every honest candidate loses money
        # still has a best model in it, and freezing an even worse champion in
        # place is not the safer outcome. Fold SIGN no longer gates promotion;
        # fold EVIDENCE still does, in the gates that remain: at least
        # MIN_WALK_FORWARD_FOLDS folds (can_become_champion), the Champion Score
        # edge over the incumbent, and the paired bootstrap above, all of which
        # compare a challenger against the champion on the same fold boundaries
        # rather than against zero. _selection_score_from_metrics also still
        # refuses to let a rosy holdout raise the score of an all-negative-fold
        # model, so such a challenger has to win on its fold ROI, not its
        # holdout slice.

        # Auditability: both sides' validation_period (start/end of the
        # out-of-sample date range each Champion Score was computed on) is
        # already persisted in selection_metrics by run_model_competition.
        # This run's challenger and the stored champion are each scored on
        # whatever the trailing 20%-by-date slice looked like AT THE TIME they
        # were produced — for a champion promoted a while ago, that window can
        # have fully rolled past by now, so a raw score comparison would be
        # judging the two models on non-comparable races without any visible
        # sign of it. This doesn't block promotion (the bootstrap significance
        # gate above already guards against noise) — it only makes a
        # non-overlapping comparison visible instead of silent.
        windows_comparable, window_note = _validation_windows_overlap_note(
            challenger_window=(validation_metrics or {}).get('validation_period'),
            champion_window=champion_compare_metrics.get('validation_period'),
        )
        if not windows_comparable:
            log.warning(
                "Challenger %s vs champion %s: %s", challenger_id, champion[0] if champion else None, window_note,
            )

        # Same visibility, for jockey/trainer point-in-time snapshot coverage
        # instead of validation-window overlap: strike_rate_snapshots is still
        # backfilling, so a challenger scored with much higher (or lower)
        # coverage than the stored champion isn't a fair apples-to-apples
        # comparison. Does not block promotion — see _snapshot_coverage_gap_note.
        coverage_comparable, coverage_note = _snapshot_coverage_gap_note(
            challenger_metrics=validation_metrics or {},
            champion_metrics=champion_metrics,
        )
        if not coverage_comparable:
            log.warning(
                "Challenger %s vs champion %s: %s", challenger_id, champion[0] if champion else None, coverage_note,
            )
        comparability_notes = [n for n in (
            None if windows_comparable else window_note,
            None if coverage_comparable else coverage_note,
        ) if n]
        comparability_note = "" if not comparability_notes else " [" + "; ".join(comparability_notes) + "]"

        if challenger_feature_list_missing:
            # Must precede not_live_computable: an EMPTY feature list yields an
            # empty not_live_computable list, so every downstream gate here
            # reads as "passed" for an artifact that cannot score a race at all.
            reason = (
                "Rejected: artifact has no persisted feature list and cannot generate live predictions "
                "(ml_predict raises 'model artifact has no persisted feature list' on every race)"
            )
        elif not_live_computable:
            reason = (
                f"Rejected: {len(not_live_computable)} trained feature(s) cannot be generated by live "
                f"scoring (ml_predict.py) and would be median-filled on every real meeting: "
                f"{not_live_computable[:10]}"
            )
        elif challenger_roi is None or challenger_sr is None or challenger_score is None:
            reason = "Rejected: challenger validation metrics or Champion Score missing"
        elif not challenger_sample_ok:
            reason = "Rejected: validation sample too small"
        elif not challenger_sr_acceptable:
            reason = "Rejected: challenger validation strike rate is below promotion gate"
        else:
            if champion is None or champion_permanently_broken:
                promote = True
                reason = "Promoted: no comparable active champion existed and challenger passed out-of-sample selection gates"
            elif champion_score is None:
                promote = True
                reason = "Promoted: active Champion Score missing, but challenger passed out-of-sample selection gates"
            elif challenger_score > champion_score + PROMOTION_SELECTION_SCORE_EDGE:
                if bootstrap_p_value is not None and bootstrap_p_value > PROMOTION_MAX_BOOTSTRAP_P_VALUE:
                    reason = (
                        f"Rejected: challenger Champion Score {challenger_score:.3f} beat Champion Score "
                        f"{champion_score:.3f}, but the walk-forward fold-level improvement is not statistically "
                        f"distinguishable from noise (paired bootstrap p={bootstrap_p_value:.3f} > "
                        f"{PROMOTION_MAX_BOOTSTRAP_P_VALUE:.3f})"
                    )
                else:
                    promote = True
                    stale_note = " (active champion was stale: rollback review — see ml_pipeline_alerts)" if champion_is_stale else ""
                    significance_note = f", bootstrap p={bootstrap_p_value:.3f}" if bootstrap_p_value is not None else ""
                    reason = (f"Promoted: challenger Champion Score {challenger_score:.3f} beat "
                              f"Champion Score {champion_score:.3f} under out-of-sample rule{significance_note}"
                              f"{stale_note}{comparability_note}")
            else:
                reason = (f"Rejected: challenger Champion Score {challenger_score:.3f} did not beat "
                          f"Champion Score {champion_score:.3f}{comparability_note}")

        if promote:
            ok, guard_reason = can_become_champion(validation_metrics or {})
            if not ok:
                log.warning("Challenger %s otherwise qualified but rejected: %s", challenger_id, guard_reason)
                promote = False
                reason = f"Rejected: {guard_reason}"

        if promote:
            old_champion_id = champion[0] if champion else None
            if champion_is_stale:
                # The stale champion is being replaced; only leave the alert
                # open if the incoming champion is ITSELF under-validated
                # (e.g. missing walk-forward data for some other reason) —
                # otherwise this promotion IS the rollback the alert asked for.
                if _walk_forward_fold_count(validation_metrics or {}) >= MIN_WALK_FORWARD_FOLDS:
                    resolve_pipeline_alert(conn, 'champion_missing_walk_forward_validation')
            conn.execute(text("""
                UPDATE backtest_best_model
                SET is_active = FALSE,
                    deactivated_at = NOW(),
                    retained_until = NOW() + (:retention_days * INTERVAL '1 day')
                WHERE is_active = TRUE
            """), {'retention_days': CHAMPION_ROLLBACK_RETENTION_DAYS})
            conn.execute(text("""
                UPDATE backtest_best_model
                SET is_active = TRUE, promoted_at = NOW(), promotion_reason = :reason, updated_at = NOW()
                WHERE id = :id
            """), {'id': challenger_id, 'reason': reason})
            conn.execute(text("""
                INSERT INTO backtest_model_promotions
                (run_id, old_champion_id, new_champion_id, model_type, promotion_reason,
                 old_validation_metrics, new_validation_metrics)
                VALUES (:run_id, :old_champion_id, :new_champion_id, :model_type, :reason,
                        :old_metrics, :new_metrics)
            """), {
                'run_id': run_id,
                'old_champion_id': old_champion_id,
                'new_champion_id': challenger_id,
                'model_type': model_type,
                'reason': reason,
                'old_metrics': json.dumps({
                    'roi': champion_roi,
                    'strike_rate': champion_sr,
                    'profit_units': float(champion[3]) if champion and champion[3] is not None else None,
                    'number_of_bets': int(champion[4]) if champion and champion[4] is not None else None,
                    'drawdown': float(champion[5]) if champion and champion[5] is not None else None,
                    'longest_losing_streak': int(champion[6]) if champion and champion[6] is not None else None,
                    'bankroll_growth': float(champion[7]) if champion and champion[7] is not None else None,
                    'volatility': float(champion[8]) if champion and champion[8] is not None else None,
                }),
                'new_metrics': json.dumps({**(validation_metrics or {}), 'promotion_rule': _promotion_rule_text()}),
            })
        else:
            conn.execute(text("""
                UPDATE backtest_best_model SET promotion_reason = :reason, updated_at = NOW()
                WHERE id = :id
            """), {'id': challenger_id, 'reason': reason})

        log.info("Champion/Challenger: champion_id=%s challenger_id=%s champion_score=%s challenger_score=%s champion_roi=%s champion_sr=%s challenger_roi=%.1f challenger_sr=%.1f promoted=%s reason=%s best_model=%s rule=%s",
                 champion[0] if champion else None, challenger_id,
                 f"{champion_score:.3f}" if champion_score is not None else "n/a",
                 f"{challenger_score:.3f}" if challenger_score is not None else "n/a",
                 f"{champion_roi:.1f}" if champion_roi is not None else "n/a",
                 f"{champion_sr:.1f}" if champion_sr is not None else "n/a",
                 val_roi or 0.0, val_sr or 0.0, promote, reason, model_type, _promotion_rule_text())

        conn.commit()


def rollback_to_champion(model_id, reason='Manual Champion rollback'):
    """Instantly reactivate a retained previous Champion without retraining."""
    with engine.connect() as conn:
        target = conn.execute(text("""
            SELECT id, retained_until, selection_metrics
            FROM backtest_best_model
            WHERE id = :id
              AND pkl_data IS NOT NULL
              AND (retained_until IS NULL OR retained_until >= NOW())
        """), {'id': model_id}).fetchone()
        if not target:
            raise ValueError(f"Model {model_id} is not available for rollback or retention has expired")
        target_metrics = {}
        if target[2]:
            try:
                target_metrics = json.loads(target[2])
            except Exception:
                target_metrics = {}
        ok, guard_reason = can_become_champion(target_metrics)
        if not ok:
            raise ValueError(f"Model {model_id} is not eligible for rollback champion activation: {guard_reason}")
        _assert_champion_comparable(model_id, target_metrics, conn=conn)
        # Last line of defence on the activation itself. can_become_champion and
        # _assert_champion_comparable both read selection_metrics only — neither
        # ever opens the artifact — so without this check a model with no
        # persisted feature list could still be made active through a direct or
        # manual rollback call, which is exactly how Champion 79 was promoted.
        # No model that cannot score a live race may be activated by any path.
        artifact_row = conn.execute(text("""
            SELECT pkl_data FROM backtest_best_model WHERE id = :id
        """), {'id': model_id}).fetchone()
        if not artifact_row or not artifact_row[0]:
            raise ValueError(f"Model {model_id} has no stored artifact and cannot be activated")
        try:
            target_model = joblib.load(io.BytesIO(artifact_row[0]))
        except Exception as e:
            raise ValueError(f"Model {model_id} artifact failed to load and cannot be activated: {e}")
        if _stored_feature_list(target_model) is None:
            raise ValueError(
                f"Model {model_id} has no persisted feature list and cannot generate live predictions "
                "(ml_predict would raise 'model artifact has no persisted feature list' on every race). "
                "Refusing to activate it as champion."
            )
        current = conn.execute(text("""
            SELECT id FROM backtest_best_model
            WHERE is_active = TRUE
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
        current_id = current[0] if current else None
        conn.execute(text("""
            UPDATE backtest_best_model
            SET is_active = FALSE,
                deactivated_at = NOW(),
                retained_until = COALESCE(retained_until, NOW() + (:retention_days * INTERVAL '1 day'))
            WHERE is_active = TRUE
        """), {'retention_days': CHAMPION_ROLLBACK_RETENTION_DAYS})
        conn.execute(text("""
            UPDATE backtest_best_model
            SET is_active = TRUE,
                promoted_at = NOW(),
                promotion_reason = :reason,
                updated_at = NOW(),
                deactivated_at = NULL,
                retained_until = NULL
            WHERE id = :id
        """), {'id': model_id, 'reason': reason})
        conn.execute(text("""
            INSERT INTO backtest_model_promotions
            (old_champion_id, new_champion_id, model_type, promotion_reason,
             old_validation_metrics, new_validation_metrics)
            SELECT :old_champion_id, id, model_type, :reason, NULL, NULL
            FROM backtest_best_model
            WHERE id = :id
        """), {'old_champion_id': current_id, 'id': model_id, 'reason': reason})
        conn.commit()
    log.info("Champion rollback complete: old_champion_id=%s new_champion_id=%s reason=%s",
             current_id, model_id, reason)


def _best_rejected_challenger(conn, exclude_id, expected_features=None, require_race_log_loss=True):
    """Best-scoring previously-rejected challenger, rescored under the CURRENT
    formula (mirrors save_best_model_to_db's force_recompute treatment of a
    stored champion) so this is a fair, up-to-date comparison rather than
    trusting whatever combined_score each row happened to be saved with.

    This only recomputes the SCORING FORMULA from each row's own stored
    walk_forward — it does not regenerate walk_forward itself (that would mean
    re-fitting every candidate, which is out of scope here). A candidate whose
    stored feature contract no longer matches today's feature set is skipped
    rather than trusted at face value: its walk_forward folds were computed
    against a feature set that predates changes since made, which is exactly
    the kind of staleness this rollback comparison must not silently rely on.
    """
    rows = conn.execute(text("""
        SELECT id, model_type, model_name, combined_score, selection_metrics, pkl_data
        FROM backtest_best_model
        WHERE is_active = FALSE AND id != :exclude_id AND pkl_data IS NOT NULL
        ORDER BY combined_score DESC
        LIMIT 20
    """), {'exclude_id': exclude_id}).fetchall()
    best = None
    skipped_stale_features = []
    for row in rows:
        metrics = {}
        if row[4]:
            try:
                metrics = json.loads(row[4])
            except Exception:
                metrics = {}
        if expected_features is not None and row[5]:
            try:
                candidate_model = joblib.load(io.BytesIO(row[5]))
            except Exception:
                candidate_model = None
            candidate_features = getattr(candidate_model, 'feature_names_in_', None) if candidate_model else None
            if candidate_features is None or list(candidate_features) != list(expected_features):
                skipped_stale_features.append(row[0])
                continue
        if require_race_log_loss and metrics and 'race_log_loss' not in metrics:
            # Measured before the race-level log loss existed, so the current
            # formula can only score it with the legacy per-horse term — a
            # different rule from the one every live challenger is held to.
            # Unmeasured under today's rule means not eligible to roll back to
            # on SCORE. Replacing a champion that cannot score at all is a
            # different question (any usable model beats an unusable one), so
            # that caller passes require_race_log_loss=False.
            log.info(
                "Rejected-challenger row id=%s skipped for rollback: no race-level log loss on record.",
                row[0],
            )
            continue
        score = _selection_score_from_metrics(metrics, force_recompute=True) if metrics else row[3]
        if score is None:
            continue
        ok, guard_reason = can_become_champion(metrics)
        if not ok:
            log.warning(
                "Rejected-challenger row id=%s otherwise scored well but is ineligible for rollback: %s",
                row[0], guard_reason,
            )
            continue
        if best is None or score > best['score']:
            best = {
                'id': row[0], 'model_type': row[1], 'model_name': row[2], 'score': score,
                'fold_count': _walk_forward_fold_count(metrics),
            }
    if skipped_stale_features:
        log.warning(
            "Excluded %s rejected-challenger row(s) from the rollback comparison because their stored feature "
            "contract predates the current feature set (walk_forward folds computed on old columns can't be "
            "trusted at face value): ids=%s",
            len(skipped_stale_features), skipped_stale_features,
        )
    return best


def _replace_unusable_champion(conn, champion_id, current_features, is_active, run_id=None):
    """Evict an active champion that cannot generate live predictions at all.

    Deliberately NOT score-gated. Everywhere else in this pipeline a sitting
    champion is only displaced by something that outscores it by
    PROMOTION_SELECTION_SCORE_EDGE. That rule is wrong here, because it
    silently assumes the incumbent is worth something: a champion with no
    persisted feature list produces ZERO predictions on every race, so any
    eligible model with an intact feature contract is strictly better than it
    no matter how the two Champion Scores compare. Applying the usual edge
    bar is what let Champion 79 survive run 172 — its recomputed score of
    -13.601 simply happened to be higher than everything else on the shelf.

    Order of preference:
      1. The best-scoring rejected challenger with an intact feature contract
         (score is used only to RANK usable candidates, never as a bar to clear).
      2. If none exists: deactivate outright and flag permanently_incompatible,
         leaving no active champion. Live scoring is already returning zero
         predictions in this state, so nothing is lost by making the DB honest
         about it — and save_best_model_to_db treats permanently_incompatible
         as "no active champion", so the next validated challenger promotes on
         its own merits with no bar to clear.
    """
    log.error(
        "Active champion id=%s has NO persisted feature list — it cannot score any live race "
        "(ml_predict raises 'model artifact has no persisted feature list' on every meeting). "
        "Evicting it regardless of its Champion Score.", champion_id,
    )

    best_challenger = _best_rejected_challenger(
        conn, exclude_id=champion_id, expected_features=current_features,
        require_race_log_loss=False,
    )

    if best_challenger and is_active:
        reason = (
            f"Unusable-champion eviction: champion {champion_id} has no persisted feature list and cannot "
            f"generate live predictions. Replaced by challenger {best_challenger['id']} "
            f"(Champion Score {best_challenger['score']:.3f}), which has an intact feature contract. "
            "Not score-gated: any usable model beats an unusable champion."
        )
        log.info(reason)
        # Same reason as the self-heal rollback path: _best_rejected_challenger
        # only recomputed this candidate's score in memory, so its stored row
        # may still carry a stale/missing scoring_formula_version that
        # rollback_to_champion's own comparability re-check would reject.
        target_row = conn.execute(text("""
            SELECT selection_metrics FROM backtest_best_model WHERE id = :id
        """), {'id': best_challenger['id']}).fetchone()
        target_metrics = {}
        if target_row and target_row[0]:
            try:
                target_metrics = json.loads(target_row[0])
            except Exception:
                target_metrics = {}
        stamped_target_metrics = _stamp_selection_metrics(target_metrics)
        conn.execute(text("""
            UPDATE backtest_best_model
            SET selection_metrics = :metrics, combined_score = :score,
                scoring_formula_version = :scoring_formula_version, updated_at = NOW()
            WHERE id = :id
        """), {
            'metrics': json.dumps(stamped_target_metrics),
            'score': stamped_target_metrics.get('selection_score', best_challenger['score']),
            'scoring_formula_version': SCORING_FORMULA_VERSION,
            'id': best_challenger['id'],
        })
        conn.commit()
        rollback_to_champion(best_challenger['id'], reason=reason)
        if best_challenger['fold_count'] >= MIN_WALK_FORWARD_FOLDS:
            with engine.connect() as conn2:
                resolve_pipeline_alert(conn2, 'champion_missing_walk_forward_validation')
                conn2.commit()
        return {
            'healed': True,
            'unusable_champion': True,
            'rolled_back_to': best_challenger['id'],
            'detail': (
                f"champion id={champion_id} had no persisted feature list and was replaced by "
                f"challenger id={best_challenger['id']} (Champion Score {best_challenger['score']:.3f})."
            ),
        }

    # No usable replacement anywhere — deactivate rather than leave a champion
    # active that is guaranteed to fail on every race.
    champion_row = conn.execute(text("""
        SELECT selection_metrics FROM backtest_best_model WHERE id = :id
    """), {'id': champion_id}).fetchone()
    existing_metrics = {}
    if champion_row and champion_row[0]:
        try:
            existing_metrics = json.loads(champion_row[0])
        except Exception:
            existing_metrics = {}
    flagged_metrics = {
        **existing_metrics,
        'permanently_incompatible': True,
        'unusable_missing_feature_list': True,
    }
    conn.execute(text("""
        UPDATE backtest_best_model
        SET is_active = FALSE,
            deactivated_at = NOW(),
            selection_metrics = :metrics,
            retained_until = COALESCE(retained_until, NOW() + (:retention_days * INTERVAL '1 day')),
            updated_at = NOW()
        WHERE id = :id
    """), {
        'metrics': json.dumps(flagged_metrics),
        'retention_days': CHAMPION_ROLLBACK_RETENTION_DAYS,
        'id': champion_id,
    })
    conn.commit()
    log.error(
        "Champion id=%s DEACTIVATED: no persisted feature list and no usable replacement available. "
        "There is now no active champion. Live scoring was already producing zero predictions in this "
        "state; the next validated challenger will be promoted on its own merits with no comparison bar.",
        champion_id,
    )
    return {
        'healed': False,
        'permanent': True,
        'unusable_champion': True,
        'deactivated': True,
        'already_flagged': True,
        'detail': (
            f"champion id={champion_id} has no persisted feature list and cannot generate live predictions. "
            "No rejected challenger with an intact feature contract was available to replace it, so it was "
            "deactivated and flagged permanently_incompatible. There is currently no active champion."
        ),
    }


def _heal_stale_champion(champion_id, champion_metrics, run_id=None):
    """Re-test a champion that's missing walk-forward validation the same way
    a challenger is tested, persist its real Champion Score, and roll back to
    a previously-rejected challenger if that score no longer holds up.

    This is the automated equivalent of running
    scripts/backfill_champion_walk_forward.py --apply by hand — folded
    directly into the nightly job so the condition can't sit unresolved
    waiting for a human to notice a log line and run the script themselves.

    Returns a dict describing what happened, always including 'healed' (bool)
    and 'detail' (str) for logging/alerting. 'healed' is only False when the
    champion's stored data doesn't contain enough to safely re-fit it (no
    stored artifact, or a feature contract that predates the current feature
    set) — those genuinely need a fresh model trained from scratch, not a
    re-validation of the existing artifact.
    """
    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT pkl_data, is_active FROM backtest_best_model WHERE id = :id
        """), {'id': champion_id}).fetchone()
        if not row or not row[0]:
            return {
                'healed': False,
                'detail': f"champion id={champion_id} has no stored pkl_data to re-fit for walk-forward folds.",
            }
        pkl_bytes, is_active = row[0], row[1]

        try:
            model = joblib.load(io.BytesIO(pkl_bytes))
        except Exception as e:
            return {'healed': False, 'detail': f"champion id={champion_id} artifact failed to load: {e}"}

        log.info("Self-heal: loading historical data to re-test champion id=%s...", champion_id)
        df, strike_rate_data = load_historical_data()
        X, y_roi, y_won, sp_values, race_ids, horse_ids, meeting_dates = build_training_set(
            df, strike_rate_data
        )
        dates = pd.to_datetime(pd.Series(meeting_dates), errors='coerce')
        order = dates.argsort().values
        X = X.iloc[order].reset_index(drop=True)
        y_won = y_won.iloc[order].reset_index(drop=True)
        sp_values = pd.Series(sp_values).iloc[order].reset_index(drop=True)
        race_ids = [race_ids[i] for i in order]
        dates_ordered = dates.iloc[order].reset_index(drop=True)

        expected_features = _stored_feature_list(model)
        if expected_features is not None and list(expected_features) == list(X.columns) + [MARKET_OFFSET_COL]:
            # A market-offset champion carries the market column on top of
            # tonight's features; build it the same way the competition does.
            X = _with_market_column(X, sp_values, race_ids)
        if expected_features is None:
            # HARD INVARIANT: a champion with no persisted feature list cannot
            # score a single live race (ml_predict raises before predict()).
            # This is disqualifying ON ITS OWN — it is emphatically NOT a
            # "re-score it and see if anything beats it" situation, which is
            # what used to happen here: the old guard read
            #   if expected_features is not None and list(...) != list(...)
            # so a MISSING list skipped the permanent-incompatibility branch
            # entirely, fell through to the re-scoring path below, and got
            # re-stamped with the current scoring_formula_version every night
            # — laundering an unusable champion into looking freshly
            # validated. Champion 79 sat active for days that way.
            return _replace_unusable_champion(
                conn, champion_id, list(X.columns), is_active, run_id=run_id,
            )

        if list(expected_features) != list(X.columns):
            return {
                'healed': False,
                'permanent': True,
                'detail': (
                    f"champion id={champion_id}'s stored feature contract does not match the current feature "
                    "set — it predates one or more feature-engineering changes and can't be safely re-fit on "
                    "today's columns. This needs a fresh model, not a walk-forward re-test."
                ),
            }

        # A champion with no raw metric components (roi, strike_rate, etc.) —
        # e.g. one promoted before selection_metrics existed, or that only
        # ever stored a frozen final score — can't have those numbers healed
        # by adding walk-forward folds alone. Score it exactly the way a
        # challenger is scored: the same chronological 80/20 holdout every
        # Track E candidate uses, via evaluate_model_on_validation. This is
        # the actual "full re-validation run" the earlier self-heal attempts
        # only ever logged as needed but never performed.
        # A champion carrying kelly_staking from before the joint solver is in
        # the same position: those numbers describe the old one-bet-per-race
        # staking plan, which no longer exists, so scoring the champion from
        # them against challengers measured on the joint allocation would
        # compare two different plans. Its whole metric set is rebuilt too.
        # avg_horses_backed_per_race only appears in joint-solver output. A
        # champion with no kelly_staking at all is left alone: it scores a
        # neutral zero for the Kelly term, which is no advantage to correct.
        stored_kelly = champion_metrics.get('kelly_staking') or {}
        stale_kelly_plan = bool(stored_kelly) and 'avg_horses_backed_per_race' not in stored_kelly
        # A champion measured before race-level log loss existed is in the same
        # position again: the Champion Score now reads a number it never had.
        missing_race_log_loss = 'race_log_loss' not in champion_metrics
        if 'roi' not in champion_metrics or stale_kelly_plan or missing_race_log_loss:
            log.info(
                "Self-heal: champion id=%s needs its raw metric components rebuilt "
                "(missing_raw_components=%s, kelly_staking_predates_joint_solver=%s, "
                "missing_race_log_loss=%s) — running a full "
                "out-of-sample re-validation (not just a walk-forward re-test) on the same "
                "chronological holdout Track E challengers use...",
                champion_id, 'roi' not in champion_metrics, stale_kelly_plan, missing_race_log_loss,
            )
            cutoff = dates_ordered.quantile(0.8)
            train_mask = dates_ordered <= cutoff
            val_mask = ~train_mask
            X_val = X[val_mask]
            y_won_val = y_won[val_mask]
            sp_val = sp_values[val_mask].values
            race_ids_val = [r for r, keep in zip(race_ids, val_mask) if keep]

            if not getattr(model, NATIVE_MISSING_ATTR, False):
                feature_medians = getattr(model, '_form_analyst_feature_medians', None) or {}
                if feature_medians:
                    X_val = X_val.fillna(pd.Series(feature_medians))
                X_val = X_val.fillna(0)

            try:
                full_metrics = evaluate_model_on_validation(model, X_val, y_won_val, race_ids_val, sp_val)
            except Exception as e:
                return {
                    'healed': False,
                    'detail': f"champion id={champion_id} full re-validation failed: {e}",
                }
            # Merge the real components in; anything champion_metrics already
            # had (e.g. an old frozen selection_score) gets overwritten by
            # the freshly-computed numbers.
            champion_metrics = {**champion_metrics, **full_metrics}

        log.info(
            "Self-heal: running walk-forward evaluation (n_splits=%s, embargo_rows=%s) on champion id=%s...",
            WALK_FORWARD_N_SPLITS, WALK_FORWARD_EMBARGO_ROWS, champion_id,
        )
        walk_forward = _walk_forward_metrics_for_model(model, X, y_won, sp_values, race_ids)

        updated_metrics = _stamp_selection_metrics({**champion_metrics, 'walk_forward': walk_forward})
        old_score = _selection_score_from_metrics(champion_metrics, force_recompute=True)
        new_score = _selection_score_from_metrics(updated_metrics, force_recompute=True)
        new_fold_count = _walk_forward_fold_count(updated_metrics)

        best_challenger = _best_rejected_challenger(conn, exclude_id=champion_id, expected_features=list(X.columns))

        conn.execute(text("""
            UPDATE backtest_best_model
            SET selection_metrics = :metrics, combined_score = :score,
                scoring_formula_version = :scoring_formula_version, updated_at = NOW()
            WHERE id = :id
        """), {
            'metrics': json.dumps(updated_metrics), 'score': new_score,
            'scoring_formula_version': SCORING_FORMULA_VERSION, 'id': champion_id,
        })

        rolled_back_to = None
        if is_active and best_challenger and best_challenger['score'] > new_score + PROMOTION_SELECTION_SCORE_EDGE:
            conn.commit()
            reason = (
                f"Self-heal rollback: champion {champion_id}'s re-tested Champion Score {new_score:.3f} "
                f"(now including {walk_forward['n_splits']} walk-forward fold(s)) no longer beats "
                f"previously-rejected challenger {best_challenger['id']}'s Champion Score "
                f"{best_challenger['score']:.3f}."
            )
            log.info(reason)
            # _best_rejected_challenger only recomputed this candidate's score
            # in memory to compare it — its stored row still carries whatever
            # (possibly missing) scoring_formula_version it was saved with.
            # rollback_to_champion re-checks comparability and would reject
            # the very candidate we just confirmed is the best one. Persist
            # the stamped, current-formula metrics before rolling back to it.
            target_row = conn.execute(text("""
                SELECT selection_metrics FROM backtest_best_model WHERE id = :id
            """), {'id': best_challenger['id']}).fetchone()
            target_metrics = {}
            if target_row and target_row[0]:
                try:
                    target_metrics = json.loads(target_row[0])
                except Exception:
                    target_metrics = {}
            stamped_target_metrics = _stamp_selection_metrics(target_metrics)
            conn.execute(text("""
                UPDATE backtest_best_model
                SET selection_metrics = :metrics, combined_score = :score,
                    scoring_formula_version = :scoring_formula_version, updated_at = NOW()
                WHERE id = :id
            """), {
                'metrics': json.dumps(stamped_target_metrics),
                'score': stamped_target_metrics.get('selection_score', best_challenger['score']),
                'scoring_formula_version': SCORING_FORMULA_VERSION,
                'id': best_challenger['id'],
            })
            conn.commit()
            rollback_to_champion(best_challenger['id'], reason=reason)
            rolled_back_to = best_challenger['id']
            if best_challenger['fold_count'] >= MIN_WALK_FORWARD_FOLDS:
                with engine.connect() as conn2:
                    resolve_pipeline_alert(conn2, 'champion_missing_walk_forward_validation')
                    conn2.commit()
        else:
            if is_active and new_fold_count >= MIN_WALK_FORWARD_FOLDS:
                resolve_pipeline_alert(conn, 'champion_missing_walk_forward_validation')
            conn.commit()

    detail = (
        f"champion id={champion_id} re-tested: Champion Score {old_score:.3f} -> {new_score:.3f} "
        f"({walk_forward['n_splits']} walk-forward fold(s))."
    )
    if rolled_back_to is not None:
        detail += f" Rolled back to previously-rejected challenger id={rolled_back_to}."
    return {
        'healed': True, 'detail': detail, 'old_score': old_score, 'new_score': new_score,
        'fold_count': new_fold_count, 'rolled_back_to': rolled_back_to,
    }


def check_active_champion_staleness(run_id=None):
    """Automated recurring (nightly) re-validation that the active champion
    isn't stale. save_best_model_to_db only re-checks this invariant when a
    new challenger is actually saved that run; this runs unconditionally at
    the start of every nightly run so a quiet night (e.g. every challenger
    path failed, or Track E was skipped) can't let a stale champion go
    unnoticed indefinitely between promotion attempts.

    Unlike a plain warning, a stale champion found here is repaired in the
    same run: it's re-tested with the same walk-forward procedure every
    challenger goes through, its record is updated with the real score, and
    if a previously-rejected challenger now scores better it's promoted in
    its place — all without anyone needing to notice a log line and run
    scripts/backfill_champion_walk_forward.py by hand.
    """
    with engine.connect() as conn:
        champion = conn.execute(text("""
            SELECT id, selection_metrics FROM backtest_best_model
            WHERE is_active = TRUE
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
        if not champion:
            conn.commit()
            return
        champion_metrics = {}
        if champion[1]:
            try:
                champion_metrics = json.loads(champion[1])
            except Exception:
                champion_metrics = {}
        fold_count = _walk_forward_fold_count(champion_metrics)
        champion_id = champion[0]
        missing_components = _missing_selection_metric_components(champion_metrics)
        version_mismatch = champion_metrics.get('scoring_formula_version') != SCORING_FORMULA_VERSION
        missing_feature_list = False
        champion_row = conn.execute(text("""
            SELECT pkl_data FROM backtest_best_model WHERE id = :id
        """), {'id': champion_id}).fetchone()
        if champion_row and champion_row[0]:
            try:
                champion_model = joblib.load(io.BytesIO(champion_row[0]))
                champion_features = getattr(champion_model, 'feature_names_in_', None)
                missing_feature_list = champion_features is None or len(list(champion_features)) == 0
            except Exception as e:
                log.warning("Could not load champion id=%s artifact to check feature list: %s", champion_id, e)
                missing_feature_list = True
        else:
            missing_feature_list = True

        is_stale = (
            fold_count < MIN_WALK_FORWARD_FOLDS
            or version_mismatch
            or bool(missing_components)
            or missing_feature_list
        )
        if is_stale:
            log.error(
                "Nightly champion validation check: active champion id=%s is not comparable "
                "(folds=%s, required_folds=%s, scoring_formula_version=%s, current_formula=%s, missing_components=%s). "
                "Attempting full re-validation before any promotion decisions.",
                champion_id, fold_count, MIN_WALK_FORWARD_FOLDS,
                champion_metrics.get('scoring_formula_version'), SCORING_FORMULA_VERSION, missing_components,
            )
        conn.commit()

    if not is_stale:
        with engine.connect() as conn:
            resolve_pipeline_alert(conn, 'champion_missing_walk_forward_validation')
            conn.commit()
        return

    try:
        result = _heal_stale_champion(champion_id, champion_metrics, run_id=run_id)
    except Exception as e:
        log.error("Self-heal of stale champion id=%s failed with an exception: %s", champion_id, e, exc_info=True)
        result = {'healed': False, 'detail': f"self-heal raised an exception: {e}"}

    with engine.connect() as conn:
        if result['healed']:
            # _heal_stale_champion already resolved (or deliberately left
            # open, if the re-test still came up short on folds) the
            # champion_missing_walk_forward_validation alert itself. This log
            # line is the durable record of what the self-heal actually did.
            log.info("Nightly staleness check: self-healed — %s", result['detail'])
        else:
            
            log.error("Nightly champion validation check: could not re-validate champion id=%s: %s", champion_id, result['detail'])
            record_pipeline_alert(
                conn, 'champion_missing_walk_forward_validation',
                message=(
                    f"Nightly check: active champion id={champion_id} has {fold_count} walk-forward fold(s), "
                    f"below MIN_WALK_FORWARD_FOLDS={MIN_WALK_FORWARD_FOLDS}. Automatic self-heal could not "
                    f"complete: {result['detail']}"
                ),
                severity='blocking', run_id=run_id,
            )
            if result.get('permanent') and not result.get('already_flagged'):
                # This champion can never be healed (e.g. its feature contract
                # predates the current feature set) — no future nightly run
                # will succeed here either. Persist an explicit, durable flag
                # on the champion's own row so save_best_model_to_db can treat
                # it as equivalent to "no active champion" instead of raising
                # ChampionComparisonBlocked forever on a condition that will
                # never resolve on its own.
                permanently_flagged_metrics = {**champion_metrics, 'permanently_incompatible': True}
                conn.execute(text("""
                    UPDATE backtest_best_model
                    SET selection_metrics = :metrics, updated_at = NOW()
                    WHERE id = :id
                """), {'metrics': json.dumps(permanently_flagged_metrics), 'id': champion_id})
        conn.commit()
        # Deliberately does not raise: a stale/unhealable champion is already
        # durably flagged in ml_pipeline_alerts above, and the actual
        # promotion path (_assert_champion_comparable in save_best_model_to_db
        # and rollback_to_champion) independently refuses to compare against
        # it. Raising here used to kill the entire nightly run — ingestion,
        # training, and grid search never got to run — over a condition that
        # only needs to block promotion, not the whole job.


def ensure_champion_exists_after_run(run_id=None):
    """Guarantee this run never finishes with zero active champions.

    Every ordinary promotion gate in this module (validation sample size,
    strike rate, walk-forward fold count, the Champion Score edge over
    the incumbent, statistical significance, "no comparable champion existed")
    is correct for ordinary promotion decisions. None of them is allowed to be
    the reason a night ends with NO active champion: check_active_champion_staleness
    may have just evicted an unusable incumbent (e.g. no persisted feature list)
    with no rejected challenger available to replace it, and then every fresh
    challenger trained this run can independently fail the strict bar above
    — leaving live scoring returning zero predictions with nobody notified
    beyond a log line.

    Call this once, at the very end of a run, after every ordinary promotion
    decision (check_active_champion_staleness, save_best_model_to_db) has
    already run. If a usable active champion exists, this is a no-op. If not,
    it promotes the best Champion Score among every valid, feature-complete,
    CURRENT-ERA candidate on record — this run's rejected fresh challenger(s)
    included — WITHOUT requiring it to clear the normal strict promotion bar.
    This is a fallback of last resort, not a substitute for real validation,
    so it is always logged and durably alerted as a distinct event: a model
    promoted this way must never be mistaken for one that earned promotion
    under the normal edge threshold.

    "Current-era" (_model_era_mismatch) is a hard eligibility gate, not a
    ranking input: a candidate scored under an older formula version, or
    trained on a feature set that isn't today's live contract, is excluded no
    matter how high its stored score is. Preferring no champion at all over an
    UNMEASURED one is the deliberate choice there — picks from a model whose
    score means something else entirely are indistinguishable from good ones
    until money is on them.

    That reasoning does NOT extend to a merely losing candidate, and the
    all-folds-negative exclusion that used to sit alongside it here has been
    removed. A model that loses on every fold is measured, not unmeasured: its
    score means exactly what it says. Excluding it assumed "no champion" was a
    cheap, temporary state, but while no model in this pipeline has an edge it
    would empty the whole candidate pool and hold live scoring at zero picks
    indefinitely — the stuck-champion problem again, with nothing showing at
    all instead of something stale. Fold count, era and feature contract still
    gate eligibility; fold sign does not.
    """
    with engine.connect() as conn:
        active = conn.execute(text("""
            SELECT id, selection_metrics FROM backtest_best_model
            WHERE is_active = TRUE
            ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
            LIMIT 1
        """)).fetchone()
        if active:
            active_metrics = {}
            if active[1]:
                try:
                    active_metrics = json.loads(active[1])
                except Exception:
                    active_metrics = {}
            if not active_metrics.get('permanently_incompatible'):
                return  # a usable champion is already active — nothing to do

        log.error(
            "End-of-run check (run_id=%s): there is NO usable active champion. Live scoring would return "
            "zero predictions for every race. Searching for the best-scoring valid, feature-complete "
            "candidate to promote under the fallback rule.", run_id,
        )

        live_feature_names = _live_scoring_feature_names()
        rows = conn.execute(text("""
            SELECT id, model_type, model_name, selection_metrics, pkl_data
            FROM backtest_best_model
            WHERE is_active = FALSE AND pkl_data IS NOT NULL AND selection_metrics IS NOT NULL
            ORDER BY id DESC
            LIMIT 200
        """)).fetchall()

        best = None
        skipped_stale = []
        for row_id, model_type, model_name, metrics_json, pkl_bytes in rows:
            try:
                row_metrics = json.loads(metrics_json) if metrics_json else {}
            except Exception:
                continue
            if not row_metrics:
                continue
            ok, _ = can_become_champion(row_metrics)
            if not ok:
                continue
            try:
                candidate_model = joblib.load(io.BytesIO(pkl_bytes))
            except Exception:
                continue
            candidate_features = _stored_feature_list(candidate_model)
            # Era check BEFORE scoring: the stamping this function does further
            # down rewrites a promoted candidate's scoring_formula_version to
            # the current one, so rollback_to_champion's own comparability
            # assertion can no longer catch a stale model here. This is the
            # only place the mismatch is still visible.
            era_mismatch = _model_era_mismatch(row_metrics, candidate_features, live_feature_names)
            if era_mismatch:
                log.error(
                    "Fallback promotion candidate id=%s excluded — it predates the current pipeline era: %s. "
                    "Its combined_score is not comparable to a model scored under today's rules, and it is not "
                    "safe to promote on the strength of it.",
                    row_id, era_mismatch,
                )
                skipped_stale.append(f"id={row_id} ({era_mismatch})")
                continue
            # No all-folds-negative exclusion here either — it is gone from
            # this fallback path for the same reason it is gone from
            # save_best_model_to_db. The argument for keeping it here was that
            # "no champion" is a cheap safe state: no picks, no stakes, nothing
            # lost. That is only true if the state is temporary, and it is not.
            # Every model this pipeline currently produces loses on every fold,
            # so the exclusion would reject the entire 200-row candidate pool
            # the first time an incumbent is evicted, and no amount of retraining
            # clears it until the models find an edge. The choice it actually
            # forces is not "known-losing champion vs. wait a night" but
            # "best model on record vs. an indefinite blackout with zero picks"
            # — which is the stuck-champion failure again, with a worse outcome.
            # A candidate still has to clear can_become_champion's fold-count
            # minimum, the era/feature-contract check, and the plausible-score
            # range below; it just no longer has to have won on a fold. The
            # fallback stays loudly logged and alerted as a distinct event, so a
            # model promoted this way is never mistaken for one that earned it.
            score = _selection_score_from_metrics(row_metrics, force_recompute=True)
            if score is None:
                continue
            # A fallback promotion has no incumbent to beat and no edge
            # threshold to clear, so the highest number simply wins — which
            # makes an implausible number the most dangerous thing that can be
            # on record here. Reject it outright rather than merely ranking it
            # below others: a score this far outside the observed range means
            # the stored metrics are corrupt, not that the model is excellent.
            if not (PLAUSIBLE_CHAMPION_SCORE_RANGE[0] <= score <= PLAUSIBLE_CHAMPION_SCORE_RANGE[1]):
                log.error(
                    "Fallback promotion candidate id=%s has implausible Champion Score %.3f "
                    "(outside %s) — excluding from fallback promotion, not treating as best. "
                    "Its stored selection_metrics are corrupt and need manual inspection.",
                    row_id, score, PLAUSIBLE_CHAMPION_SCORE_RANGE,
                )
                continue
            if best is None or score > best['score']:
                best = {
                    'id': row_id, 'model_type': model_type, 'model_name': model_name,
                    'score': score, 'metrics': row_metrics,
                }

        if best is None:
            message = (
                f"Run {run_id}: no active champion and no valid, feature-complete fallback candidate exists "
                "anywhere on record (candidates whose recomputed Champion Score fell outside "
                f"{PLAUSIBLE_CHAMPION_SCORE_RANGE} were excluded as corrupt, and candidates predating the "
                "current scoring formula or live feature contract were excluded as not comparable — see the "
                "errors logged above). Live scoring shows no picks rather than predictions from an "
                "unvalidated model. This is the intended safe state, but it needs a fresh model trained and "
                "scored under the current rules to clear: no manual promotion of a stored model can."
            )
            if skipped_stale:
                message += f" Excluded as old-era: {'; '.join(skipped_stale[:5])}."
            log.error(message)
            record_pipeline_alert(conn, 'no_active_champion', message=message, severity='blocking', run_id=run_id)
            conn.commit()
            return

        reason = (
            f"FALLBACK PROMOTION (not the normal edge-threshold rule): no usable active champion existed at "
            f"the end of run {run_id}, so model {best['id']} (Champion Score {best['score']:.3f}) was promoted "
            "as the best Champion Score among valid, feature-complete candidates on record, WITHOUT clearing "
            "the normal strict promotion bar (validation sample size / strike rate / walk-forward fold "
            "count / Champion Score edge over the incumbent / statistical significance). Flagged for "
            "manual review."
        )
        # rollback_to_champion re-checks comparability via _assert_champion_comparable,
        # which would reject the very candidate just chosen if its stored row still
        # carries a stale/missing scoring_formula_version (the same reason
        # _replace_unusable_champion and _heal_stale_champion re-stamp before rolling
        # back). Persist the stamped, current-formula metrics first.
        stamped_metrics = _stamp_selection_metrics(best['metrics'])
        conn.execute(text("""
            UPDATE backtest_best_model
            SET selection_metrics = :metrics, combined_score = :score,
                scoring_formula_version = :scoring_formula_version, updated_at = NOW()
            WHERE id = :id
        """), {
            'metrics': json.dumps(stamped_metrics),
            'score': stamped_metrics.get('selection_score', best['score']),
            'scoring_formula_version': SCORING_FORMULA_VERSION,
            'id': best['id'],
        })
        conn.commit()

    log.error(reason)
    rollback_to_champion(best['id'], reason=reason)

    with engine.connect() as conn:
        record_pipeline_alert(conn, 'fallback_champion_promotion', message=reason, severity='blocking', run_id=run_id)
        conn.commit()


# ─────────────────────────────────────────────
# STEP 6: WRITE RESULTS TO DB
# ─────────────────────────────────────────────
def write_results(run_id, feature_recommendations, component_results,
                  momentum_results, baseline_roi, baseline_sr, total_races, total_horses,
                  grid_search_df, top_10_models, best_challenger=None):
    """Write all backtest findings to the database."""
    log.info("Writing results to database...")

    with engine.connect() as conn:
        # Write feature importance (Track A)
        for rec in feature_recommendations:
            conn.execute(text("""
                INSERT INTO backtest_feature_importance
                (run_id, feature_name, importance_score, importance_rank,
                 current_analyzer_weight, recommendation)
                VALUES (:run_id, :feature_name, :importance_score, :importance_rank,
                        :current_analyzer_weight, :recommendation)
            """), {
                'run_id': run_id,
                'feature_name': rec['feature_name'],
                'importance_score': rec['importance_score'],
                'importance_rank': rec['importance_rank'],
                'current_analyzer_weight': rec['current_analyzer_weight'],
                'recommendation': f"[{rec['importance_label']}] {rec['recommendation']}"
            })

        # Write component analysis (Track B)
        for comp in component_results:
            conn.execute(text("""
                INSERT INTO backtest_component_analysis
                (run_id, component_name, appearances, wins, strike_rate, roi,
                 avg_sp, current_value, suggested_value, roi_delta, verdict)
                VALUES (:run_id, :component_name, :appearances, :wins, :strike_rate,
                        :roi, :avg_sp, :current_value, :suggested_value, :roi_delta, :verdict)
            """), {'run_id': run_id, **comp})

        # Write momentum analysis (Track C)
        for mom in momentum_results:
            conn.execute(text("""
                INSERT INTO backtest_momentum_analysis
                (run_id, trajectory, scope, appearances, wins, strike_rate, roi, avg_sp, avg_slope,
                 avg_predicted_sp, overlay_pct)
                VALUES (:run_id, :trajectory, :scope, :appearances, :wins, :strike_rate, :roi, :avg_sp, :avg_slope,
                        :avg_predicted_sp, :overlay_pct)
            """), {'run_id': run_id, **mom})

        # Write grid search models (Track D)
        for idx, (i, row) in enumerate(grid_search_df.head(10).iterrows(), 1):
            conn.execute(text("""
                INSERT INTO backtest_rf_models
                (run_id, model_rank, combined_score, cv_roi_score, cv_win_score, n_features,
                 features, hyperparams, grid_name, subset_name, feature_importance)
                VALUES (:run_id, :rank, :combined_score, :roi_score, :win_score, :n_features,
                        :features, :hyperparams, :grid_name, :subset_name, :importance)
            """), {
                'run_id': run_id,
                'rank': idx,
                'combined_score': row['combined_score'],
                'roi_score': row['roi_score'],
                'win_score': row['win_score'],
                'n_features': row['n_features'],
                'features': json.dumps(row['features']),
                'hyperparams': json.dumps({
                    'n_estimators': int(row['n_estimators']),
                    'max_depth': int(row['max_depth']),
                    'min_samples_leaf': int(row['min_samples_leaf']),
                    'max_features': row['max_features']
                }),
                'grid_name': 'grid_search',
                'subset_name': row['subset'],
                'importance': json.dumps(row['importance'])
            })

        # Update run record
        best_roi = top_10_models[0]['roi_score'] * 100 if top_10_models else 0.0
        best_sr = top_10_models[0]['win_score'] * 100 if top_10_models else 0.0
        improvement = (best_roi - baseline_roi) if baseline_roi != 0 else 0.0
        snapshot_coverage = getattr(build_training_set, 'last_snapshot_coverage', None) or {}

        conn.execute(text("""
            UPDATE backtest_runs
            SET completed_at = NOW(),
                status = 'complete',
                total_races = :total_races,
                total_horses = :total_horses,
                baseline_roi = :baseline_roi,
                baseline_strike_rate = :baseline_sr,
                grid_search_best_roi = :grid_best_roi,
                grid_search_best_sr = :grid_best_sr,
                grid_search_improvement = :improvement,
                best_model_rank = 1,
                jockey_snapshot_coverage_pct = :jockey_snapshot_coverage_pct,
                trainer_snapshot_coverage_pct = :trainer_snapshot_coverage_pct
            WHERE id = :run_id
        """), {
            'run_id': run_id,
            'total_races': total_races,
            'total_horses': total_horses,
            'baseline_roi': baseline_roi,
            'baseline_sr': baseline_sr,
            'grid_best_roi': best_roi,
            'grid_best_sr': best_sr,
            'improvement': improvement,
            'jockey_snapshot_coverage_pct': snapshot_coverage.get('jockey_snapshot_coverage_pct'),
            'trainer_snapshot_coverage_pct': snapshot_coverage.get('trainer_snapshot_coverage_pct'),
        })

        if best_challenger:
            for result in best_challenger.get('competition_results', []):
                metrics = result['metrics']
                conn.execute(text("""
                    INSERT INTO backtest_model_competition
                    (run_id, model_type, model_name, validation_roi, validation_profit_units,
                     validation_strike_rate, validation_bets, validation_drawdown,
                     validation_longest_losing_streak, validation_bankroll_growth,
                     validation_volatility, last_100, last_250, last_500, agreement_summary,
                     log_loss, brier_score, calibration, stability, walk_forward, selection_score,
                     kelly_staking)
                    VALUES (:run_id, :model_type, :model_name, :roi, :profit_units,
                            :strike_rate, :bets, :drawdown, :longest_losing_streak,
                            :bankroll_growth, :volatility, :last_100, :last_250,
                            :last_500, :agreement_summary, :log_loss, :brier_score,
                            :calibration, :stability, :walk_forward, :selection_score,
                            :kelly_staking)
                """), {
                    'run_id': run_id,
                    'model_type': result['model_type'],
                    'model_name': result['model_name'],
                    'roi': metrics['roi'],
                    'profit_units': metrics['profit_units'],
                    'strike_rate': metrics['strike_rate'],
                    'bets': metrics['number_of_bets'],
                    'drawdown': metrics['drawdown'],
                    'longest_losing_streak': metrics['longest_losing_streak'],
                    'bankroll_growth': metrics['bankroll_growth'],
                    'volatility': metrics['volatility'],
                    'last_100': json.dumps(metrics['last_100']),
                    'last_250': json.dumps(metrics['last_250']),
                    'last_500': json.dumps(metrics['last_500']),
                    'agreement_summary': json.dumps(result.get('agreement_summary', {})),
                    'log_loss': metrics.get('log_loss'),
                    'brier_score': metrics.get('brier_score'),
                    'calibration': json.dumps(metrics.get('calibration', {})),
                    'stability': json.dumps(metrics.get('stability', {})),
                    'walk_forward': json.dumps(metrics.get('walk_forward', {})),
                    'selection_score': result.get('selection_score'),
                    'kelly_staking': json.dumps(metrics.get('kelly_staking', {})),
                })

        conn.commit()

    # Persist rank-#1 model to database (survives container restarts without git)
    if best_challenger:
        best = best_challenger
        try:
            save_best_model_to_db(
                best['pkl_file'], best['score'], run_id,
                model_type=best['model_type'],
                model_name=best['model_name'],
                validation_metrics=best['metrics'],
            )
        except Exception as e:
            log.warning(f"Could not save challenger model to DB: {e}")
    elif top_10_models:
        # Track E (the actual champion-selection stage) failed outright, so there
        # are no out-of-sample validation metrics for this Track D model. It's
        # registered as a challenger for visibility/debugging only — with
        # validation_metrics=None, save_best_model_to_db's promotion gate always
        # rejects it (0 validation bets < MIN_VALIDATION_BETS), by design: we
        # never want to promote a model nobody has evaluated out-of-sample.
        best = top_10_models[0]
        try:
            save_best_model_to_db(best['pkl_file'], best['score'], run_id)
        except Exception as e:
            log.warning(f"Could not save best model to DB: {e}")

    # NOTE: model artifacts are no longer auto-committed/pushed to git from this
    # runtime job. The champion .pkl is already durably persisted in Postgres
    # (see save_best_model_to_db above), which is the source of truth ml_predict.py
    # reads from. Pushing binaries to git from a live process added an unnecessary
    # dependency on runtime git credentials and permanently bloated repo history
    # for artifacts that were already safe.

    log.info("Results written successfully.")


# ─────────────────────────────────────────────
# COMPONENT ANALYSIS (nightly, all history)
# Ported 1:1 from app.py's former api_component_analysis() live route —
# see notes_parsing.py for the shared notes-parsing / bucketing helpers.
# ─────────────────────────────────────────────
def load_ml_scores():
    """Return {horse_id: ml_score} for every prediction the ML model scored."""
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT p.horse_id, p.ml_score FROM predictions p "
            "JOIN horses h ON h.id = p.horse_id JOIN races r ON r.id = h.race_id "
            "WHERE p.ml_score IS NOT NULL "
            # Only ML scores written before the race started count.
            "AND p.ml_scored_at IS NOT NULL AND r.start_time_utc IS NOT NULL "
            "AND p.ml_scored_at < r.start_time_utc"
        )).fetchall()
    return {int(horse_id): float(ml_score) for horse_id, ml_score in rows}


def run_full_component_analysis(df, ml_scores=None):
    """Nightly component analysis over all settled races.

    With ml_scores ({horse_id: ml_score}) the analysis is the ML Data page's
    version: only ML-scored runners are included and they are ranked by ML
    score instead of analyzer score, as the live route did before it moved
    here. Components are still parsed from the analyzer notes.
    """
    use_ml = ml_scores is not None
    if use_ml:
        df = df[df['horse_id'].isin(ml_scores.keys())]
    log.info(
        "Running full component analysis (nightly, all history, source=%s)...",
        'ml' if use_ml else 'analyzer',
    )
    stake = 10.0

    # ── Group horse-races by race_id ────────────────────────────────────
    races = defaultdict(list)
    for row in df.itertuples(index=False):
        notes = row.analyzer_notes
        notes = notes if isinstance(notes, str) else ''

        if use_ml:
            ranking_score = ml_scores[int(row.horse_id)]
        else:
            parsed_score = parse_analyzer_score(notes)
            base_score = row.analyzer_score
            base_score = float(base_score) if pd.notna(base_score) else 0.0
            ranking_score = parsed_score if parsed_score is not None else base_score

        finish_pos = int(row.finish_position) if pd.notna(row.finish_position) else 0
        sp = float(row.sp) if pd.notna(row.sp) else 0.0

        races[row.race_id].append({
            'horse_name': row.horse_name,
            'score':      ranking_score,
            'notes':      notes,
            'finish_pos': finish_pos,
            'sp':         sp,
            'components': parse_notes_components(notes),
        })

    # ══════════════════════════════════════════════════════════════════
    # A — COMPONENT ROI STATS (all horses, ROI sorted)
    # ══════════════════════════════════════════════════════════════════
    comp_stats = defaultdict(lambda: {
        'appearances': 0, 'wins': 0, 'places': 0, 'profit': 0.0
    })

    for race_id, horses in races.items():
        for h in horses:
            won    = h['finish_pos'] == 1
            placed = h['finish_pos'] in (1, 2, 3)
            profit = (h['sp'] * stake - stake) if won else -stake
            for comp in h['components']:
                if comp.startswith('_'):
                    continue
                comp_stats[comp]['appearances'] += 1
                if won:
                    comp_stats[comp]['wins'] += 1
                    comp_stats[comp]['profit'] += profit
                else:
                    comp_stats[comp]['profit'] -= stake
                if placed:
                    comp_stats[comp]['places'] += 1

    components_list = []
    for name, stats in sorted(comp_stats.items(), key=lambda x: x[1]['profit'] / max(x[1]['appearances'], 1), reverse=True):
        n = stats['appearances']
        if n < 2:
            continue
        w = stats['wins']
        p = stats['places']
        roi = round(stats['profit'] / (n * stake) * 100, 1)
        components_list.append({
            'name':        name,
            'appearances': n,
            'wins':        w,
            'strike_rate': round(w / n * 100, 1),
            'places':      p,
            'place_rate':  round(p / n * 100, 1),
            'roi':         roi,
        })

    components_list.sort(key=lambda x: x['roi'], reverse=True)

    # ══════════════════════════════════════════════════════════════════
    # A (ENHANCED) — RACE-RELATIVE COMPONENT LIFT
    # ══════════════════════════════════════════════════════════════════
    comp_with    = defaultdict(lambda: {'races': 0, 'wins': 0})
    comp_without = defaultdict(lambda: {'races': 0, 'wins': 0})

    for race_id, horses in races.items():
        if len(horses) < 2:
            continue
        all_comps_in_race = set()
        for h in horses:
            all_comps_in_race.update(
                k for k in h['components'] if not k.startswith('_')
            )
        for comp in all_comps_in_race:
            for h in horses:
                has_comp = comp in h['components']
                won      = h['finish_pos'] == 1
                if has_comp:
                    comp_with[comp]['races'] += 1
                    if won:
                        comp_with[comp]['wins'] += 1
                else:
                    comp_without[comp]['races'] += 1
                    if won:
                        comp_without[comp]['wins'] += 1

    race_relative = []
    for comp in comp_with:
        with_r = comp_with[comp]['races']
        with_w = comp_with[comp]['wins']
        wo_r   = comp_without[comp]['races']
        wo_w   = comp_without[comp]['wins']
        if with_r < 10 or wo_r < 10:
            continue
        with_sr = round(with_w / with_r * 100, 1)
        wo_sr   = round(wo_w   / wo_r   * 100, 1)
        lift    = round(with_sr - wo_sr, 1)
        race_relative.append({
            'name':        comp,
            'with_races':  with_r,
            'with_wins':   with_w,
            'with_sr':     with_sr,
            'without_sr':  wo_sr,
            'lift':        lift,
        })

    race_relative.sort(key=lambda x: x['lift'], reverse=True)

    # ══════════════════════════════════════════════════════════════════
    # B — WINNER GAP ANALYSIS
    # ══════════════════════════════════════════════════════════════════
    gap_comp_counts = defaultdict(int)
    gap_total_races = 0
    top_pick_losses = 0

    for race_id, horses in races.items():
        if len(horses) < 2:
            continue
        top_pick = max(horses, key=lambda x: x['score'])
        winner   = next((h for h in horses if h['finish_pos'] == 1), None)
        if not winner:
            continue
        gap_total_races += 1
        if top_pick['horse_name'] == winner['horse_name']:
            continue
        top_comps    = set(k for k in top_pick['components'] if not k.startswith('_'))
        winner_comps = set(k for k in winner['components']   if not k.startswith('_'))
        missing      = winner_comps - top_comps
        top_pick_losses += 1
        for comp in missing:
            gap_comp_counts[comp] += 1

    winner_gap = [
        {
            'component':     comp,
            'count':         count,
            'pct_of_losses': round(count / top_pick_losses * 100, 1) if top_pick_losses else 0,
        }
        for comp, count in sorted(gap_comp_counts.items(), key=lambda x: x[1], reverse=True)
        if count >= 5
    ]

    # ══════════════════════════════════════════════════════════════════
    # C — COMPONENT STACKING
    # ══════════════════════════════════════════════════════════════════
    stacking_buckets = {
        '<0':    {'horses': 0, 'wins': 0, 'profit': 0.0},
        '0-4':   {'horses': 0, 'wins': 0, 'profit': 0.0},
        '5-9':   {'horses': 0, 'wins': 0, 'profit': 0.0},
        '10-14': {'horses': 0, 'wins': 0, 'profit': 0.0},
        '15-19': {'horses': 0, 'wins': 0, 'profit': 0.0},
        '20-24': {'horses': 0, 'wins': 0, 'profit': 0.0},
        '25-29': {'horses': 0, 'wins': 0, 'profit': 0.0},
        '30+':   {'horses': 0, 'wins': 0, 'profit': 0.0},
    }

    def get_stacking_bucket(n):
        if n < 0:     return '<0'
        elif n <= 4:  return '0-4'
        elif n <= 9:  return '5-9'
        elif n <= 14: return '10-14'
        elif n <= 19: return '15-19'
        elif n <= 24: return '20-24'
        elif n <= 29: return '25-29'
        else:         return '30+'

    for race_id, horses in races.items():
        for h in horses:
            pos_count = sum(
                1 for k in h['components']
                if is_scoring_component(k)
                and k not in NEGATIVE_COMPONENTS
            )
            neg_count = sum(
                1 for k in h['components']
                if is_scoring_component(k)
                and k in NEGATIVE_COMPONENTS
            )
            net_count = pos_count - neg_count
            won    = h['finish_pos'] == 1
            profit = (h['sp'] * stake - stake) if won else -stake
            bucket = get_stacking_bucket(net_count)
            stacking_buckets[bucket]['horses'] += 1
            if won:
                stacking_buckets[bucket]['wins'] += 1
            stacking_buckets[bucket]['profit'] += profit

    bucket_order = ['<0','0-4','5-9','10-14','15-19','20-24','25-29','30+']
    stacking_results = {}
    for bucket in bucket_order:
        data = stacking_buckets[bucket]
        n = data['horses']
        w = data['wins']
        stacking_results[bucket] = {
            'horses':      n,
            'wins':        w,
            'strike_rate': round(w / n * 100, 1) if n else 0,
            'roi':         round(data['profit'] / (n * stake) * 100, 1) if n else 0,
            'profit':      round(data['profit'], 2),
        }

    # ══════════════════════════════════════════════════════════════════
    # D — SCORING AUDIT (over/under scored)
    # ══════════════════════════════════════════════════════════════════
    comp_points_roi = defaultdict(lambda: {
        'total_points': 0.0,
        'appearances':  0,
        'wins':         0,
        'profit':       0.0
    })

    for race_id, horses in races.items():
        for h in horses:
            won    = h['finish_pos'] == 1
            profit = (h['sp'] * stake - stake) if won else -stake
            for comp, pts in h['components'].items():
                if comp.startswith('_'):
                    continue
                if not isinstance(pts, (int, float)):
                    continue
                comp_points_roi[comp]['total_points'] += pts
                comp_points_roi[comp]['appearances']  += 1
                if won:
                    comp_points_roi[comp]['wins']   += 1
                    comp_points_roi[comp]['profit'] += profit
                else:
                    comp_points_roi[comp]['profit'] -= stake

    scoring_audit = []
    for comp, data in comp_points_roi.items():
        n = data['appearances']
        if n < 10:
            continue
        avg_pts    = round(data['total_points'] / n, 1)
        roi        = round(data['profit'] / (n * stake) * 100, 1)
        sr         = round(data['wins'] / n * 100, 1)
        divergence = round(avg_pts - (roi / 10), 1)
        scoring_audit.append({
            'name':        comp,
            'appearances': n,
            'avg_pts':     avg_pts,
            'strike_rate': sr,
            'roi':         roi,
            'divergence':  divergence,
        })

    scoring_audit.sort(key=lambda x: x['divergence'], reverse=True)

    # Top pick per race — needed for the raw-factor mining pass below (E)
    # so it can accumulate top-pick-only stats (F2) in the same loop.
    top_picks = {}
    for race_id, horses in races.items():
        if horses:
            top_picks[race_id] = max(horses, key=lambda x: x['score'])['horse_name']

    # ══════════════════════════════════════════════════════════════════
    # E — RAW FACTOR MINING (csv_data fields not scored by analyzer)
    #     Also feeds F2 (top-pick-only raw factors) via the same pass —
    #     see _current_is_top_pick below.
    # ══════════════════════════════════════════════════════════════════
    raw_buckets    = defaultdict(lambda: {"wins": 0, "total": 0, "profit": 0.0, "category": ""})
    tp_raw_buckets = defaultdict(lambda: {"wins": 0, "total": 0, "profit": 0.0, "category": ""})
    _current_is_top_pick = [False]

    def _racc(key, category, won, sp):
        raw_buckets[key]["wins"]    += 1 if won else 0
        raw_buckets[key]["total"]   += 1
        raw_buckets[key]["profit"]  += (sp * stake - stake) if won else -stake
        raw_buckets[key]["category"] = category
        if _current_is_top_pick[0]:
            tp_raw_buckets[key]["wins"]    += 1 if won else 0
            tp_raw_buckets[key]["total"]   += 1
            tp_raw_buckets[key]["profit"]  += (sp * stake - stake) if won else -stake
            tp_raw_buckets[key]["category"] = category

    total_raw = len(df)
    raw_wins  = int((df['finish_position'] == 1).sum())
    raw_avg_wr = raw_wins / total_raw * 100 if total_raw else 0

    for row in df.itertuples(index=False):
        race_id = row.race_id
        horse_name = row.horse_name
        finish_pos = int(row.finish_position) if pd.notna(row.finish_position) else 0
        sp = float(row.sp) if pd.notna(row.sp) else 0.0
        won = finish_pos == 1

        csv = row.csv_data
        if isinstance(csv, str):
            try:
                csv = json.loads(csv)
            except Exception:
                csv = {}
        if not isinstance(csv, dict):
            csv = {}

        track_cond = row.track_condition if isinstance(row.track_condition, str) else ''
        meeting_name = row.meeting_name if isinstance(row.meeting_name, str) else ''

        _current_is_top_pick[0] = (top_picks.get(race_id) == horse_name)

        # Age + Sex
        age = csv.get("horse age")
        sex = csv.get("horse sex", "").strip()
        if age and sex:
            _racc(f"AgeSex:{age}yo {sex}", "Age / Sex", won, sp)
        if age:
            _racc(f"Age:{age}yo", "Age", won, sp)

        # Country
        country = csv.get("country", "").strip().upper()
        if country:
            label = ("AUS" if country in ("AUS","AUSTRALIA") else
                     "NZ"  if country in ("NZ","NEW ZEALAND") else
                     "IRE" if country in ("IRE","IRELAND")    else
                     "GB"  if country in ("GB","GBR","UK")    else
                     "Other")
            _racc(f"Country:{label}", "Country of Origin", won, sp)

        # Barrier
        try:
            b = int(str(csv.get("horse barrier","0") or 0).strip())
            if 1 <= b <= 20:
                bg = ("1" if b==1 else "2-3" if b<=3 else "4-6" if b<=6 else "7-9" if b<=9 else "10+")
                _racc(f"BarrierGroup:{bg}", "Barrier Group", won, sp)
        except (ValueError, TypeError):
            pass

        # Weight type
        wt = csv.get("weight type", "").strip()
        if wt:
            _racc(f"WeightType:{wt}", "Weight Type", won, sp)

        # Sex restrictions
        sr = csv.get("sex restrictions", "").strip()
        if sr:
            _racc(f"SexRestrict:{sr}", "Sex Restrictions", won, sp)

        # Apprentice claim
        try:
            claim = float(str(csv.get("horse claim","0") or 0).strip())
            if claim > 0:
                cb = ("1kg" if claim<=1 else "1.5kg" if claim<=1.5 else "2kg" if claim<=2 else "3kg+")
                _racc(f"Claim:{cb}", "Claim Allowance", won, sp)
                _racc("Claim:HasClaim", "Claim: Any", won, sp)
            else:
                _racc("Claim:NoClaim", "Claim: No Claim", won, sp)
        except (ValueError, TypeError):
            pass

        # Last start finish position
        fp_raw = csv.get("form position", "")
        try:
            fp = int(str(fp_raw).strip())
            label = ("1st" if fp==1 else "2nd" if fp==2 else "3rd" if fp==3 else
                     "4th-6th" if fp<=6 else "7th-10th" if fp<=10 else "11th+")
            _racc(f"LastPos:{label}", "Last Start Position", won, sp)
        except (ValueError, TypeError):
            _racc("LastPos:NoForm", "Last Start Position", won, sp)

        # Last start SP
        try:
            fpp = float(str(csv.get("form price","0") or 0).strip())
            if fpp > 0:
                pb = ("≤$2" if fpp<=2 else "$2-$4" if fpp<=4 else "$4-$8" if fpp<=8 else
                      "$8-$15" if fpp<=15 else "$15-$30" if fpp<=30 else "$30+")
                _racc(f"LastSP:{pb}", "Last Start SP", won, sp)
        except (ValueError, TypeError):
            pass

        # Last start margin
        try:
            fm  = float(str(csv.get("form margin","0") or 0).strip())
            won_last = str(fp_raw).strip() == "1"
            if won_last:
                ml = ("Won <0.5L" if fm<0.5 else "Won 0.5-2L" if fm<=2 else
                      "Won 2-5L" if fm<=5 else "Won 5L+")
            else:
                ml = ("Lost <1L" if fm<1 else "Lost 1-2L" if fm<=2 else
                      "Lost 2-4L" if fm<=4 else "Lost 4-8L" if fm<=8 else "Lost 8L+")
            _racc(f"LastMargin:{ml}", "Last Start Margin", won, sp)
        except (ValueError, TypeError):
            pass

        # Last start going
        ftc = csv.get("form track condition", "").strip()
        if ftc:
            going_base = ftc.split()[0].capitalize()
            _racc(f"LastGoing:{ftc}",          "Last Start Going (Full)",  won, sp)
            _racc(f"LastGoingBase:{going_base}","Last Start Going (Type)", won, sp)

        # Last start class type
        fc = csv.get("form class", "").strip().upper()
        if fc:
            cls_type = ("Maiden"    if "MAIDEN" in fc else
                        "Benchmark" if "BENCH"  in fc or "BM" in fc else
                        "Restricted" if "REST"  in fc else
                        "Class"     if "CLASS"  in fc else
                        "Open"      if "OPEN"   in fc else
                        "Group/Listed" if ("GROUP" in fc or "GR" in fc or "LIST" in fc) else "Other")
            _racc(f"LastClassType:{cls_type}", "Last Start Class Type", won, sp)

        # Distance change vs last start
        try:
            today_d = int(str(csv.get("distance","0") or 0).replace("m","").strip())
            form_d  = int(str(csv.get("form distance","0") or 0).replace("m","").strip())
            if today_d > 0 and form_d > 0:
                delta = today_d - form_d
                dl = ("Same ±200m"   if abs(delta)<=200 else
                      "Up 200-400m"  if 200<delta<=400  else
                      "Up 400m+"     if delta>400        else
                      "Down 200-400m" if -400<=delta<-200 else "Down 400m+")
                _racc(f"DistChange:{dl}", "Distance Change", won, sp)
        except (ValueError, TypeError):
            pass

        # Weight change vs last start
        try:
            hw  = float(str(csv.get("horse weight","0") or 0).strip())
            fmw = float(str(csv.get("form weight","0")  or 0).strip())
            if 49<=hw<=65 and 49<=fmw<=65:
                diff = fmw - hw
                wl = ("Same ±0.5kg"    if abs(diff)<0.5  else
                      "Lighter ≤1.5kg" if 0.5<=diff<=1.5 else
                      "Lighter >1.5kg" if diff>1.5        else
                      "Heavier ≤1.5kg" if diff>=-1.5     else "Heavier >1.5kg")
                _racc(f"WeightChange:{wl}", "Weight Change vs Last", won, sp)
        except (ValueError, TypeError):
            pass

        # Career win-rate bucket
        rec = csv.get("horse record","").strip()
        try:
            parts  = rec.replace("-",":").split(":")
            starts = int(parts[0]); wins_c = int(parts[1])
            if starts >= 3:
                cr = wins_c/starts*100
                cl = ("0 wins ever" if wins_c==0 else "<10% SR" if cr<10 else
                      "10-20% SR" if cr<20 else "20-33% SR" if cr<33 else
                      "33-50% SR" if cr<50 else "50%+ SR")
                _racc(f"CareerSR:{cl}", "Career Strike Rate", won, sp)
        except (ValueError, TypeError, IndexError):
            pass

        # Race prizemoney tier
        prize_raw = csv.get("race prizemoney","") or csv.get("prizemoney","")
        pm_match  = re.search(r"\$([\d,]+)", str(prize_raw))
        try:
            if pm_match:
                pv = int(pm_match.group(1).replace(",",""))
                pl = ("<$30k" if pv<30_000 else "$30k-$60k" if pv<60_000 else
                      "$60k-$100k" if pv<100_000 else "$100k-$200k" if pv<200_000 else "$200k+")
                _racc(f"Prizemoney:{pl}", "Race Prizemoney", won, sp)
        except (ValueError, TypeError):
            pass

        # Last start field size
        fsize_raw = csv.get("form other runners","")
        try:
            m2 = re.match(r"^(\d+)", str(fsize_raw).strip())
            if m2:
                total_runners = int(m2.group(1)) + 1
                fl = ("Small ≤7" if total_runners<=7 else "Mid 8-11" if total_runners<=11 else
                      "Large 12-15" if total_runners<=15 else "Big 16+")
                _racc(f"LastFieldSize:{fl}", "Last Start Field Size", won, sp)
        except (ValueError, TypeError):
            pass

        # Last start sectional (600m)
        sect_raw = csv.get("sectional","").strip()
        sect_match = re.match(r"([\d.]+)sec", sect_raw)
        try:
            if sect_match:
                sv = float(sect_match.group(1))
                if sv > 1:
                    sl = ("<33.5s" if sv<33.5 else "33.5-34.5s" if sv<34.5 else
                          "34.5-35.5s" if sv<35.5 else "35.5-36.5s" if sv<36.5 else ">36.5s")
                    _racc(f"LastSect600m:{sl}", "Last 600m Sectional", won, sp)
        except (ValueError, TypeError):
            pass

        # horse last10 form string
        last10 = csv.get("horse last10","").strip()
        if last10:
            digits = [c for c in last10 if c.isdigit()]
            if digits:
                wins_10 = digits.count("1")
                recent5 = digits[-5:]
                w5 = recent5.count("1")
                _racc(f"Last10Wins:{'4+' if wins_10>=4 else '2-3' if wins_10>=2 else '1' if wins_10==1 else '0'}",
                      "Last 10 Win Count", won, sp)
                _racc(f"Last5Wins:{'2+' if w5>=2 else '1' if w5==1 else '0'}",
                      "Last 5 Win Count", won, sp)

        # Same track as last start
        form_track    = csv.get("form track","").strip()
        meeting_track = meeting_name.split("_")[1] if "_" in meeting_name else meeting_name
        if form_track and meeting_track:
            same = form_track.lower() == meeting_track.lower()
            _racc(f"SameTrack:{'Yes' if same else 'No'}", "Same Track as Last Start", won, sp)

        # Unregistered jockey flag
        jock_id = csv.get("horse jockey id","").strip()
        _racc(f"JockeyReg:{'Unregistered' if not jock_id else 'Registered'}",
              "Jockey Registration", won, sp)

        # Age restrictions
        age_restr = csv.get("age restrictions","").strip()
        _racc(f"AgeRestriction:{age_restr if age_restr else 'Open Age'}", "Age Restrictions", won, sp)

        # Today's track condition type
        cond_base = (track_cond or "Unknown").split()[0].capitalize()
        _racc(f"ConditionType:{cond_base}", "Condition Type", won, sp)

        # Jockeys can claim
        jcc = csv.get("jockeys can claim","").strip()
        if jcc:
            _racc(f"JockeysCanClaim:{jcc}", "Jockeys Can Claim", won, sp)

        # ── PFAI SCORE ──
        pfai_raw = csv.get("pfaiScore", "").strip()
        try:
            pfai_val = float(pfai_raw)
            if pfai_val > 0:
                pfai_bucket = (
                    "85-100" if pfai_val >= 85 else
                    "75-84"  if pfai_val >= 75 else
                    "60-74"  if pfai_val >= 60 else
                    "40-59"  if pfai_val >= 40 else
                    "<40"
                )
                _racc(f"PFAI:{pfai_bucket}", "PFAI Score", won, sp)
        except (ValueError, TypeError):
            pass

        # ── RUNNING POSITION (speed map) ──
        rp = csv.get("runningPosition", "").strip().upper()
        if rp in ("LEADER", "ONPACE", "MIDFIELD", "BACKMARKER"):
            _racc(f"RunPos:{rp}", "Running Position", won, sp)

        # ── LAST 600m SECTIONAL RANK (field-relative) ──
        try:
            rank600 = int(str(csv.get("last600TimeRank", "") or "").strip())
            if rank600 > 0:
                r600_bucket = (
                    "Rank 1"   if rank600 == 1 else
                    "Rank 2-3" if rank600 <= 3 else
                    "Rank 4-6" if rank600 <= 6 else
                    "Rank 7+"
                )
                _racc(f"Rank600m:{r600_bucket}", "Last 600m Rank", won, sp)
        except (ValueError, TypeError):
            pass

        # ── LAST 400m SECTIONAL RANK ──
        try:
            rank400 = int(str(csv.get("last400TimeRank", "") or "").strip())
            if rank400 > 0:
                r400_bucket = (
                    "Rank 1"   if rank400 == 1 else
                    "Rank 2-3" if rank400 <= 3 else
                    "Rank 4-6" if rank400 <= 6 else
                    "Rank 7+"
                )
                _racc(f"Rank400m:{r400_bucket}", "Last 400m Rank", won, sp)
        except (ValueError, TypeError):
            pass

        # ── LAST 200m SECTIONAL RANK ──
        try:
            rank200 = int(str(csv.get("last200TimeRank", "") or "").strip())
            if rank200 > 0:
                r200_bucket = (
                    "Rank 1"   if rank200 == 1 else
                    "Rank 2-3" if rank200 <= 3 else
                    "Rank 4-6" if rank200 <= 6 else
                    "Rank 7+"
                )
                _racc(f"Rank200m:{r200_bucket}", "Last 200m Rank", won, sp)
        except (ValueError, TypeError):
            pass

        # ── LAST 600m RAW TIME ──
        try:
            time600 = float(str(csv.get("last600TimePrice", "") or "").strip())
            if time600 > 1:
                t600_bucket = (
                    "<33.5s"     if time600 < 33.5 else
                    "33.5-34.5s" if time600 < 34.5 else
                    "34.5-35.5s" if time600 < 35.5 else
                    ">35.5s"
                )
                _racc(f"Time600m:{t600_bucket}", "Last 600m Time", won, sp)
        except (ValueError, TypeError):
            pass

        # ── RUNNING POSITION × DISTANCE ──
        try:
            dist_int = int(str(csv.get("distance", "0") or "0").replace("m", "").strip())
            dist_type = (
                "Sprint"  if dist_int <= 1200 else
                "Mile"    if dist_int <= 1700 else
                "Middle"  if dist_int <= 2200 else
                "Staying"
            )
            if rp in ("LEADER", "ONPACE", "MIDFIELD", "BACKMARKER"):
                _racc(f"RunPosDist:{rp}_{dist_type}", "Running Position × Distance", won, sp)
        except (ValueError, TypeError):
            pass

    # Build raw_factors list — min 30 appearances, sorted by ROI
    min_raw_n = 30
    raw_factors = []
    for key, stats in raw_buckets.items():
        n = stats["total"]
        if n < min_raw_n:
            continue
        w   = stats["wins"]
        wr  = w / n * 100
        roi = stats["profit"] / (n * stake) * 100
        lift = wr - raw_avg_wr
        raw_factors.append({
            "key":      key,
            "category": stats["category"],
            "label":    key.split(":",1)[1] if ":" in key else key,
            "total":    n,
            "wins":     w,
            "win_rate": round(wr, 1),
            "roi":      round(roi, 1),
            "lift":     round(lift, 1),
            "profit":   round(stats["profit"], 2),
        })

    raw_factors.sort(key=lambda x: x["roi"], reverse=True)

    # ══════════════════════════════════════════════════════════════════
    # F — TOP PICK ONLY COMPONENT ANALYSIS
    #     F1: parsed notes components (mirror of A, top pick only)
    #     F2: raw CSV bucketed factors (mirror of E, top pick only) —
    #         accumulated above in the same pass as E, via tp_raw_buckets.
    # ══════════════════════════════════════════════════════════════════

    # ── F1: Parsed notes components — top pick only ─────────────────
    tp_comp_stats = defaultdict(lambda: {
        'appearances': 0, 'wins': 0, 'places': 0, 'profit': 0.0
    })

    for race_id, horses in races.items():
        for h in horses:
            if h['horse_name'] != top_picks.get(race_id):
                continue
            won    = h['finish_pos'] == 1
            placed = h['finish_pos'] in (1, 2, 3)
            profit = (h['sp'] * stake - stake) if won else -stake
            for comp in h['components']:
                if comp.startswith('_'):
                    continue
                tp_comp_stats[comp]['appearances'] += 1
                if won:
                    tp_comp_stats[comp]['wins']   += 1
                    tp_comp_stats[comp]['profit'] += profit
                else:
                    tp_comp_stats[comp]['profit'] -= stake
                if placed:
                    tp_comp_stats[comp]['places'] += 1

    tp_notes_list = []
    for name, stats in tp_comp_stats.items():
        n = stats['appearances']
        if n < 2:
            continue
        w   = stats['wins']
        p   = stats['places']
        roi = round(stats['profit'] / (n * stake) * 100, 1)
        tp_notes_list.append({
            'name':        name,
            'appearances': n,
            'wins':        w,
            'strike_rate': round(w / n * 100, 1),
            'places':      p,
            'place_rate':  round(p / n * 100, 1),
            'roi':         roi,
        })

    tp_notes_list.sort(key=lambda x: x['roi'], reverse=True)

    # Build F2 list
    tp_raw_list = []
    for key, stats in tp_raw_buckets.items():
        n = stats["total"]
        if n < 2:
            continue
        w   = stats["wins"]
        roi = round(stats["profit"] / (n * stake) * 100, 1)
        tp_raw_list.append({
            "key":        key,
            "category":   stats["category"],
            "label":      key.split(":",1)[1] if ":" in key else key,
            "appearances": n,
            "wins":       w,
            "strike_rate": round(w / n * 100, 1),
            "roi":        roi,
            "profit":     round(stats["profit"], 2),
        })

    tp_raw_list.sort(key=lambda x: x["roi"], reverse=True)

    raw_meta = {
        "total_horses":     total_raw,
        "overall_win_rate": round(raw_avg_wr, 1),
        "min_n":            min_raw_n,
    }

    log.info(
        "Full component analysis complete: %d components, %d raw factors, %d races.",
        len(components_list), len(raw_factors), len(races),
    )

    return {
        'components':      components_list,
        'race_relative':   race_relative,
        'winner_gap':      winner_gap,
        'winner_gap_meta': {
            'total_races':     gap_total_races,
            'top_pick_losses': top_pick_losses,
            'top_pick_wins':   gap_total_races - top_pick_losses,
            'top_pick_sr':     round((gap_total_races - top_pick_losses) / gap_total_races * 100, 1) if gap_total_races else 0,
        },
        'stacking':        stacking_results,
        'scoring_audit':   scoring_audit,
        'raw_factors':     raw_factors,
        'raw_meta':        raw_meta,
        'tp_notes':        tp_notes_list,
        'tp_raw':          tp_raw_list,
    }


def write_component_analysis_cache(payload, run_id):
    with engine.connect() as conn:
        conn.execute(text("""
            INSERT INTO component_analysis_cache (run_id, payload, computed_at)
            VALUES (:run_id, :payload, NOW())
        """), {'run_id': run_id, 'payload': json.dumps(payload)})
        conn.execute(text("""
            DELETE FROM component_analysis_cache
            WHERE id NOT IN (
                SELECT id FROM component_analysis_cache ORDER BY computed_at DESC LIMIT 5
            )
        """))
        conn.commit()
    log.info("Wrote component analysis cache (run_id=%s).", run_id)


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def job_mode(today=None):
    """'train' (the weekly competition, then a refit) or 'refit' (refit only).

    ML_JOB_MODE=train|refit forces one. Otherwise it is 'train' on the
    Melbourne weekday named by ML_TRAINING_WEEKDAY (default tue) and 'refit'
    on every other day, so the job can run every morning.
    """
    forced = (os.environ.get('ML_JOB_MODE') or '').strip().lower()
    if forced in ('train', 'refit'):
        return forced
    if today is None:
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo('Australia/Melbourne')).date()
    day = (os.environ.get('ML_TRAINING_WEEKDAY') or 'tue').strip().lower()[:3]
    training_day = WEEKDAYS.index(day) if day in WEEKDAYS else 1
    return 'train' if today.weekday() == training_day else 'refit'


def main():
    log.info("=" * 80)
    log.info("BACKTEST JOB STARTING")
    log.info(f"Time: {datetime.utcnow().isoformat()}")
    log.info("=" * 80)

    # One-day diagnostic instead of training (ml_diagnostics.py): set
    # ML_DIAGNOSTICS_ON to today's UTC date. Saves nothing, promotes nothing.
    import ml_diagnostics
    if ml_diagnostics.requested_today():
        log.info("ML_DIAGNOSTICS_ON is today: running ml_diagnostics instead of training.")
        ml_diagnostics.main()
        return

    # The analyzer's points, learned again from every settled race
    # (analyzer_points.py). Never fatal: scoring keeps the last saved points.
    try:
        import analyzer_points
        analyzer_points.update(engine)
    except Exception as e:
        log.error("Analyzer points update failed; keeping the last ones: %s", e, exc_info=True)

    # Daily refit (daily_refit.py): on days that are not the weekly training
    # day, refit the current champion on every race up to yesterday and stop.
    mode = job_mode()
    log.info("Job mode: %s", mode)
    if mode == 'refit':
        import daily_refit
        daily_refit.main()
        return

    ensure_tables()
    ensure_component_analysis_table()

    rollback_model_id = os.environ.get('ML_ROLLBACK_MODEL_ID')
    if rollback_model_id:
        rollback_to_champion(
            int(rollback_model_id),
            os.environ.get('ML_ROLLBACK_REASON', 'Manual Champion rollback via ML_ROLLBACK_MODEL_ID')
        )
        return

    with engine.connect() as conn:
        result = conn.execute(text(
            "INSERT INTO backtest_runs (status) VALUES ('running') RETURNING id"
        ))
        run_id = result.fetchone()[0]
        conn.commit()
    log.info(f"Backtest run ID: {run_id}")

    try:
        check_active_champion_staleness(run_id=run_id)
    except Exception as e:
        log.error("Nightly champion validation check failed; blocking promotion-capable backtest run: %s", e, exc_info=True)
        with engine.connect() as conn:
            conn.execute(text(
                "UPDATE backtest_runs SET status='failed', notes=:notes WHERE id=:id"
            ), {'id': run_id, 'notes': f'Champion validation check failed: {e}'})
            conn.commit()
        raise

    try:
        df, strike_rate_data = load_historical_data()

        try:
            component_analysis_payload = run_full_component_analysis(df)
            # The ML Data page's version, ranked by ML score. Stored inside the
            # same cache row so both pages always come from one nightly run.
            try:
                component_analysis_payload['ml_source'] = run_full_component_analysis(
                    df, ml_scores=load_ml_scores()
                )
            except Exception as e:
                log.warning(f"ML component analysis (nightly) failed (non-fatal): {e}", exc_info=True)
            write_component_analysis_cache(component_analysis_payload, run_id)
        except Exception as e:
            log.warning(f"Full component analysis (nightly) failed (non-fatal): {e}", exc_info=True)

        if len(df) < 50:
            log.warning("Not enough historical data (need 50+ races with results).")
            with engine.connect() as conn:
                conn.execute(text(
                    "UPDATE backtest_runs SET status='failed', notes='Insufficient data' WHERE id=:id"
                ), {'id': run_id})
                conn.commit()
            return

        X, y_roi, y_won, sp_values, race_ids, horse_ids, meeting_dates = build_training_set(
            df, strike_rate_data
        )
        try:
            persist_form_scores(getattr(build_training_set, 'last_final_form_scores', None))
        except Exception as e:
            log.warning(f"Persisting opponent-quality form scores failed (non-fatal): {e}")
        try:
            check_match_rate_regression(run_id, getattr(build_training_set, 'last_match_stats', None))
        except Exception as e:
            log.warning(f"Match-rate regression check failed (non-fatal): {e}")

        # Track A: Baseline RF feature importance
        importance_sorted = run_random_forest(X, y_roi, y_won, meeting_dates)
        feature_recommendations = generate_feature_recommendations(importance_sorted)

        # Track B: Component ROI analysis
        component_results, baseline_roi, baseline_sr, total_races, total_wins = run_component_analysis(df)

        # Track C: Score momentum analysis
        momentum_results = run_momentum_analysis(df)

        # Track D: Grid search (NEW)
        grid_search_df, top_10_models = run_grid_search(X, y_roi, y_won, meeting_dates)

        # Track E: Multi-model Challenger competition on the same unseen validation set.
        # This is additive only: if any challenger path breaks, the original RF grid-search
        # above has already completed and the cron continues with that RF artifact.
        best_challenger = None
        grid_search_best_rf_params = None
        if top_10_models:
            grid_search_best_rf_params = {
                'n_estimators': top_10_models[0]['n_estimators'],
                'max_depth': top_10_models[0]['max_depth'],
                'min_samples_leaf': top_10_models[0]['min_samples_leaf'],
                'max_features': top_10_models[0]['max_features'],
            }
        try:
            lean_drop_columns = []
            try:
                import feature_ablation
                lean_drop_columns = feature_ablation.latest_drop_columns(engine, X.columns)
            except Exception as e:
                log.warning(f"Could not read the last ablation report for the lean candidate: {e}")
            best_competitor, competition_results = run_model_competition(
                X, y_roi, y_won, sp_values, race_ids, meeting_dates, df,
                grid_search_best_rf_params=grid_search_best_rf_params,
                baseline_roi=baseline_roi, lean_drop_columns=lean_drop_columns,
            )
            output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models')
            os.makedirs(output_dir, exist_ok=True)
            saved_competition_artifacts = []
            for competitor in competition_results:
                artifact_name = f"form_analyst_candidate_{competitor['model_type']}_{run_id}.pkl"
                artifact_file = os.path.join(output_dir, artifact_name)
                # A candidate may carry its own input list (the market-offset
                # model adds the market column); everyone else uses X's.
                competitor_columns = list(competitor.get('feature_names') or X.columns)
                _attach_model_metadata(
                    competitor['model'], competitor['model_type'], competitor['model_name'],
                    run_id, artifact_name, competitor_columns, competitor['metrics']
                )
                if not _artifact_feature_contract_ok(competitor['model'], competitor_columns):
                    raise ValueError(f"Candidate {competitor['model_type']} feature contract does not match production features")
                joblib.dump(competitor['model'], artifact_file)
                competitor['pkl_file'] = artifact_file
                saved_competition_artifacts.append(artifact_file)
                log.info(
                    "Saved compatible model-competition artifact: model_type=%s artifact=%s feature_count=%s",
                    competitor['model_type'], artifact_file, len(competitor_columns)
                )
            challenger_file = best_competitor.get('pkl_file')
            best_challenger = {
                'pkl_file': challenger_file,
                'score': best_competitor['selection_score'],
                'model_type': best_competitor['model_type'],
                'model_name': best_competitor['model_name'],
                'metrics': best_competitor['metrics'],
                'competition_results': competition_results,
                'saved_artifacts': saved_competition_artifacts,
            }
        except Exception as e:
            log.warning(f"Multi-model challenger competition failed; continuing with RF grid-search artifact: {e}")

        total_horses = len(df)

        # Write all results
        write_results(
            run_id,
            feature_recommendations,
            component_results,
            momentum_results,
            baseline_roi,
            baseline_sr,
            total_races,
            total_horses,
            grid_search_df,
            top_10_models,
            best_challenger
        )

        # Last chance for this run to end with a champion: none of the
        # ordinary promotion gates evaluated above (validation sample size, the
        # Champion Score edge over the incumbent, "no comparable champion existed",
        # etc.) should be the reason live scoring ends the night with nothing
        # to serve — but two conditions still are, deliberately: a candidate
        # from an older scoring/feature era, and one that lost on every
        # walk-forward fold. Zero active champions is a supported end state
        # (live scoring shows no picks), not a pipeline failure.
        ensure_champion_exists_after_run(run_id=run_id)

        # The champion just chosen was fitted on the oldest 80% of races only.
        # Refit it on all of them before the day's racing. Never fatal: live
        # scoring keeps the weekly champion when there is no usable refit.
        try:
            import daily_refit
            daily_refit.main()
        except Exception as e:
            log.warning(f"Daily refit after training failed (live scoring keeps the weekly champion): {e}",
                        exc_info=True)

        # Final summary
        log.info("=" * 80)
        log.info("BACKTEST JOB COMPLETE")
        log.info(f"Run ID:               {run_id}")
        log.info(f"Races analysed:       {total_races}")
        log.info(f"Horses analysed:      {total_horses}")
        log.info(f"Baseline ROI:         {baseline_roi:.1f}%")
        log.info(f"Baseline SR:          {baseline_sr:.1f}%")
        if top_10_models:
            best = top_10_models[0]
            log.info(f"Grid Search Best ROI: {best['roi_score']*100:.1f}%")
            log.info(f"Grid Search Best SR:  {best['win_score']*100:.1f}%")
            log.info(f"Improvement:          {(best['roi_score'] - baseline_roi/100)*100:.1f}%")
        log.info(f"Features analysed:    {len(feature_recommendations)}")
        log.info(f"Components analysed:  {len(component_results)}")
        log.info(f"Grid models trained:  {len(grid_search_df)}")
        log.info(f"Best nightly model:   {best_challenger['model_type'] if best_challenger else 'random_forest_grid_fallback'}")
        log.info("=" * 80)

        # Diagnostic only: which groups of inputs help (feature_ablation.py).
        # Runs after everything that matters has been saved; never fatal and
        # never affects promotion. FEATURE_ABLATION=0 turns it off.
        try:
            import feature_ablation
            if feature_ablation.enabled():
                feature_ablation.run_feature_ablation(
                    X, y_won, sp_values, race_ids, meeting_dates, run_id=run_id, engine=engine,
                )
        except Exception as e:
            log.warning(f"Feature ablation report failed (diagnostic only): {e}")

        # Pattern Finder (pattern_finder.py): searches for betting patterns,
        # tests them on unseen races and retires ones that stop working.
        # Never fatal. PATTERN_FINDER=0 turns it off.
        try:
            import pattern_finder
            if pattern_finder.enabled():
                pattern_finder.run_and_save(engine)
        except Exception as e:
            log.warning(f"Pattern Finder failed: {e}")

    except Exception as e:
        log.error(f"Backtest failed: {e}", exc_info=True)
        with engine.connect() as conn:
            conn.execute(text("""
                UPDATE backtest_runs
                SET status='failed', notes=:notes, completed_at=NOW()
                WHERE id=:id
            """), {'id': run_id, 'notes': str(e)[:500]})
            conn.commit()
        sys.exit(1)


if __name__ == '__main__':
    _boot("entering main()")
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        # main() handles its own in-run failures; anything reaching here died
        # before or outside that guard (ensure_tables, the run_id INSERT, the
        # staleness check re-raise, a SIGTERM). Report it on stderr as well as
        # through logging so the cause is visible even if the logging stack is
        # the thing that is broken, and never exit 0 on a failed run.
        import traceback
        _boot("FATAL: unhandled exception — traceback follows")
        traceback.print_exc()
        sys.stderr.flush()
        raise
    finally:
        _boot("process exiting")
