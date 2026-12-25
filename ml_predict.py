"""
ml_predict.py - Shadow ML scoring using the active champion model artifact.

Usage:
    from ml_predict import predict_meeting
    scores = predict_meeting(meeting_id, db_session)
    # Returns: {horse_id: ml_score, ...}

Drop this file in the same directory as app.py.
It uses the exact same extract_features() logic as backtest.py.
"""

import os
import json
import re
import logging
from collections import Counter, defaultdict
import numpy as np
from strike_rate_matching import build_strike_rate_lookup, get_sr_win_pct, normalize_name
# Bump together with backtest.PF_LOOKUP_VERSION.
PF_LOOKUP_VERSION = 3

from pf_form import (
    PF_FORM_FEATURES, PF_FORM_RELATIVE_COLS, PF_FORM_RELATIVE_LOWER_IS_BETTER,
    empty_pf_form_features, load_snapshot as load_pf_form_snapshot,
    meeting_features as pf_meeting_features, snapshot_usable, tab_key,
)
from track_bias import TRACK_BIAS_FEATURES, TrackBiasStats, runner_inputs
from race_shape import RACE_SHAPE_FEATURES, add_race_shape_features
from analyzer_inputs import ANALYZER_FEATURES, NOTES_KEY as AN_NOTES_KEY, POINTS_KEY as AN_POINTS_KEY, SCORE_KEY as AN_SCORE_KEY, add_analyzer_features
from past_runs import (
    PAST_RUN_FEATURES, PAST_RUN_RELATIVE_COLS, PAST_RUN_RELATIVE_LOWER_IS_BETTER,
    empty_past_run_features, horse_key, past_run_features_for_meeting,
)
import pandas as pd
from datetime import datetime, timezone

from sqlalchemy import text

# Importing this registers ConsensusRegressor (and any future shared custom
# estimator classes) on this process's __main__ module, so joblib.load()
# below can unpickle both new artifacts (module path 'model_classes') and
# artifacts saved before this class moved out of backtest.py's __main__
# (module path '__main__') — see model_classes.py for why. Must happen
# before load_model() is ever called.
import model_classes  # noqa: F401
from model_classes import (
    MARKET_BLEND_ALPHA_ATTR, MARKET_BLEND_BETA_ATTR, MARKET_OFFSET_COL, NATIVE_MISSING_ATTR, RaceConditionalLogit,
    model_uses_market, race_conditional_logit, solve_joint_kelly,
)
import first_starters
from market_probability import blend_probabilities, blend_weights, fair_probabilities

log = logging.getLogger(__name__)

# The model version this serving process believes it is running, for the
# artifact-vs-code check in _live_feature_contract_predicates.
#
# backtest.py stamps every artifact with its own MODEL_VERSION, which is
# `os.environ.get('ML_MODEL_VERSION', <UTC date at training>)`. That default is
# a BUILD DATE, not a code revision, so it only means something here when both
# sides are pinned to the same deliberate value. Left unset, there is nothing
# to compare against — which is reported as None ("not configured"), never as
# a mismatch. Deliberately read straight from the environment rather than
# imported from backtest.py, which pulls in sklearn/catboost/xgboost.
SERVING_MODEL_VERSION = os.environ.get('ML_MODEL_VERSION')


class NoActiveChampionError(RuntimeError):
    """Raised when the model DB is reachable but has no active champion row.

    Distinct from FileNotFoundError ("no artifact anywhere"): this state is
    normal and expected between a champion being deactivated and a fresh one
    legitimately winning promotion. The correct response is to show no picks,
    NOT to score races with whatever model happens to be on disk — see
    load_model() for why that fallback is unsafe here.
    """


class UnusableActiveChampionError(NoActiveChampionError):
    """The active champion row exists but cannot be trusted to score races.

    A subclass because the safe response is identical: no picks. Callers that
    handle "no champion" already handle this, and the distinction is kept only
    so the message can say which of the two it is.
    """

# ── Feature extraction (mirrors backtest.py exactly) ──────────────────────────

def parse_record(record_str):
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
    # Mirror backtest.parse_last10 exactly: a MISSING last10 string returns {}
    # so the l10_*/l5_* features are simply absent from that horse's row and
    # get the training-median fill downstream — the same treatment training
    # rows get — rather than hardcoded zeros the model never saw at fit time.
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
    last5  = runs_list[-5:]  if len(runs_list) >= 5  else runs_list
    last10 = runs_list[-10:] if len(runs_list) >= 10 else runs_list
    l10_wins   = sum(1 for x in last10 if x == 1)
    l10_places = sum(1 for x in last10 if x in [1, 2, 3])
    l5_wins    = sum(1 for x in last5  if x == 1)
    l5_places  = sum(1 for x in last5  if x in [1, 2, 3])
    if len(runs_list) >= 4:
        mid = len(runs_list) // 2
        early_wr  = sum(1 for x in runs_list[:mid] if x == 1) / mid
        recent_wr = sum(1 for x in runs_list[mid:] if x == 1) / (len(runs_list) - mid)
        trend = recent_wr - early_wr
    else:
        trend = 0.0
    is_first_up  = 1 if s.lower().endswith('x') else 0
    is_second_up = 0
    if len(s) >= 2 and s[-2].lower() == 'x' and s[-1].isdigit():
        is_second_up = 1
    last_pos = runs_list[-1] if runs_list else 9
    return {
        'l10_runs': len(last10), 'l10_wins': l10_wins,
        'l10_win_rate': l10_wins / len(last10) if last10 else 0,
        'l10_places': l10_places,
        'l10_place_rate': l10_places / len(last10) if last10 else 0,
        'l5_win_rate': l5_wins / len(last5) if last5 else 0,
        'l5_place_rate': l5_places / len(last5) if last5 else 0,
        'is_first_up': is_first_up, 'is_second_up': is_second_up,
        'last_position': last_pos, 'form_trend': trend,
    }

def parse_date_str(date_str):
    if not date_str:
        return None
    for fmt in ['%d/%m/%Y %H:%M:%S', '%d/%m/%Y', '%d/%m/%y', '%Y-%m-%d']:
        try:
            return datetime.strptime(str(date_str).split(' ')[0], fmt.split(' ')[0])
        except Exception:
            continue
    return None

def days_since_run(meeting_date_str, form_date_str):
    try:
        race_date = parse_date_str(meeting_date_str)
        last_date = parse_date_str(form_date_str)
        if race_date and last_date:
            return (race_date - last_date).days
    except Exception:
        pass
    return -1

def calculate_class_score(class_string, prize_string):
    if not class_string:
        return 50.0
    s = str(class_string).strip()
    gm = re.search(r'Group\s*([123])', s, re.IGNORECASE)
    if gm:
        return {1: 130, 2: 122, 3: 115}.get(int(gm.group(1)), 100)
    if re.search(r'Listed', s, re.IGNORECASE):
        return 108.0
    bm = re.search(r'(?:Benchmark|Bench\.?|BM)\s*(\d+)', s, re.IGNORECASE)
    if bm:
        return min(100, max(1, int(bm.group(1))))
    cm = re.search(r'(?:Class|Cls)\s*(\d+)', s, re.IGNORECASE)
    if cm:
        return {1: 40, 2: 55, 3: 65, 4: 75, 5: 85, 6: 92}.get(int(cm.group(1)), 60)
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


# ── Helpers for the 2026-07 audit features (mirror backtest.py exactly) ──────
# PuntingForm uses 900/25 as "no data" sentinels for prices/ranks.
PF_SENTINEL_PRICE = 900.0
PF_SENTINEL_RANK = 25.0
# runStyle strings in ratings_json, mapped front-runner-high like the existing
# running_position feature ('ldr' leader ... 'bm' backmarker).
PF_RUN_STYLE_MAP = {'ldr': 5.0, 'ld': 5.0, 'onp': 4.0, 'mid': 3.0, 'off': 2.0, 'bm': 1.0}

# A sire/dam needs at least this many prior runs before its win rate is used.
MIN_BREEDING_RUNS_FOR_RATE = 3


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


def extract_features(cd, track_condition, jockey_sr_lookup=None, trainer_sr_lookup=None,
                     rail_position=None, pf_ratings_lookup=None, pf_speedmaps_lookup=None,
                     jockey_extra_lookup=None, trainer_extra_lookup=None,
                     sire_rates=None, dam_rates=None, opponent_quality_form=None,
                     past_run_lookup=None, pf_race_id=None, pf_form_lookup=None):
    """
    Extract the same raw features backtest.py trains on.
    cd = horse.csv_data dict
    track_condition = race.track_condition string
    rail_position = meetings.rail_position for this meeting (metres out, 0 = true)
    pf_ratings_lookup / pf_speedmaps_lookup = per-runner dicts keyed by
        (PuntingForm raceId, tabNo), parsed from races.ratings_json /
        races.speed_maps_json
    jockey_extra_lookup / trainer_extra_lookup = normalised-name dicts of
        career/L100 actual-vs-expected extras from strike_rates
    sire_rates / dam_rates = normalised-name -> historical progeny win rate
        (only names with >= MIN_BREEDING_RUNS_FOR_RATE prior runs are present)
    opponent_quality_form = this horse's current opponent-quality form score,
        already looked up from the horse_form_scores snapshot by the caller.
        Unlike training, live scoring does not recompute the pairwise pass —
        the nightly job does that once over full history.

    The 2026-07 audit features default to NaN — not 0 — when their source is
    missing; _fill_missing_features() then imputes them with the training-split
    medians persisted on the model artifact, matching training behaviour.
    """
    features = {}

    try:    features['horse_age']    = float(cd.get('horse age', 0) or 0)
    except: features['horse_age']    = 0.0

    sex_map = {'Gelding': 0, 'Mare': 1, 'Horse': 2, 'Colt': 3, 'Filly': 4, 'Rig': 0}
    features['horse_sex'] = sex_map.get(str(cd.get('horse sex', '')).strip(), 0)

    try:    features['horse_weight'] = float(cd.get('horse weight', 57) or 57)
    except: features['horse_weight'] = 57.0

    try:    features['horse_claim']  = float(cd.get('horse claim', 0) or 0)
    except: features['horse_claim']  = 0.0

    try:
        lw = float(cd.get('form weight', 0) or 0)
        cw = features['horse_weight']
        # Same guard as backtest.extract_features (no upper bound on current
        # weight) so training and live values match on heavy-weight carriers.
        features['weight_change'] = (cw - lw) if (49 <= lw <= 65 and cw >= 49) else 0.0
    except:
        features['weight_change'] = 0.0

    features['weight_vs_avg'] = 0.0  # filled below after race avg computed

    try:    features['distance'] = float(str(cd.get('distance', 1400) or 1400).replace('m', ''))
    except: features['distance'] = 1400.0

    condition_map = {'good': 0, 'soft': 1, 'heavy': 2, 'firm': 3, 'synthetic': 4}
    tc = str(track_condition or '').lower().strip()
    for k, v in condition_map.items():
        if k in tc:
            features['track_condition'] = v
            break
    else:
        features['track_condition'] = 0

    features['career_win_rate']    = win_rate(cd.get('horse record', ''))
    features['career_podium_rate'] = podium_rate(cd.get('horse record', ''))
    try:
        r, _, _, _ = parse_record(cd.get('horse record', ''))
        features['career_runs'] = float(r)
    except:
        features['career_runs'] = 0.0

    features['distance_win_rate']       = win_rate(cd.get('horse record distance', ''))
    features['track_win_rate']          = win_rate(cd.get('horse record track', ''))
    features['track_distance_win_rate'] = win_rate(cd.get('horse record track distance', ''))
    cond_key = tc.split()[0] if tc else 'good'
    features['condition_win_rate']  = win_rate(cd.get(f'horse record {cond_key}', ''))
    features['first_up_win_rate']   = win_rate(cd.get('horse record first up', ''))
    features['second_up_win_rate']  = win_rate(cd.get('horse record second up', ''))

    features.update(parse_last10(cd.get('horse last10', '')))

    try:    features['last_position'] = float(cd.get('form position', 5) or 5)
    except: features['last_position'] = 5.0
    try:    features['last_margin']   = float(cd.get('form margin', 10) or 10)
    except: features['last_margin']   = 10.0
    try:    features['last_sp']       = float(cd.get('form price', 10) or 10)
    except: features['last_sp']       = 10.0

    try:
        ld = float(cd.get('form distance', 0) or 0)
        features['distance_change'] = features['distance'] - ld if ld > 0 else 0.0
    except:
        features['distance_change'] = 0.0

    try:
        today_class = calculate_class_score(cd.get('class restrictions', ''), cd.get('race prizemoney', ''))
        last_class  = calculate_class_score(cd.get('form class', ''), cd.get('prizemoney', ''))
        features['class_change'] = today_class - last_class
    except:
        features['class_change'] = 0.0

    features['days_since_run'] = float(days_since_run(
        cd.get('meeting date', ''), cd.get('form meeting date', '')
    ))

    try:    features['pfai_score'] = float(cd.get('pfaiscore', 0) or cd.get('pfaiScore', 0) or 0)
    except: features['pfai_score'] = 0.0

    try:    features['last200_rank'] = float(cd.get('last200timerank', cd.get('last200TimeRank', 99)) or 99)
    except: features['last200_rank'] = 99.0
    try:    features['last400_rank'] = float(cd.get('last400timerank', cd.get('last400TimeRank', 99)) or 99)
    except: features['last400_rank'] = 99.0
    try:    features['last600_rank'] = float(cd.get('last600timerank', cd.get('last600TimeRank', 99)) or 99)
    except: features['last600_rank'] = 99.0

    country = str(cd.get('country', 'AUS') or 'AUS').strip().upper()
    country_score_map = {'AUS': 0, 'NZ': -1, 'IRE': -0.5, 'GB': 1, 'FR': -2, 'JPN': -2, 'GER': -2, 'USA': 0}
    features['country_score'] = float(country_score_map.get(country, -0.5))
    features['is_aus_bred']   = 1.0 if country == 'AUS' else 0.0

    pos_map = {'LEADER': 3, 'ONPACE': 2, 'MIDFIELD': 1, 'BACKMARKER': 0}
    run_pos = str(cd.get('runningposition', cd.get('runningPosition', '')) or '').upper().strip()
    features['running_position'] = float(pos_map.get(run_pos, 1))

    dist = features['distance']
    is_sprint  = dist <= 1200
    is_mile    = 1300 <= dist <= 1700
    is_middle  = 1800 <= dist <= 2200
    is_staying = dist > 2200

    features['leader_sprint']      = 1.0 if run_pos == 'LEADER'     and is_sprint  else 0.0
    features['leader_mile']        = 1.0 if run_pos == 'LEADER'     and is_mile    else 0.0
    features['leader_middle']      = 1.0 if run_pos == 'LEADER'     and is_middle  else 0.0
    features['leader_staying']     = 1.0 if run_pos == 'LEADER'     and is_staying else 0.0
    features['onpace_sprint']      = 1.0 if run_pos == 'ONPACE'     and is_sprint  else 0.0
    features['onpace_mile']        = 1.0 if run_pos == 'ONPACE'     and is_mile    else 0.0
    features['backmarker_sprint']  = 1.0 if run_pos == 'BACKMARKER' and is_sprint  else 0.0
    features['backmarker_staying'] = 1.0 if run_pos == 'BACKMARKER' and is_staying else 0.0

    jockey_name = str(cd.get('horse jockey', '') or '').strip()
    features['jockey_sr'] = get_sr_win_pct(jockey_name, jockey_sr_lookup or {})

    trainer_name = str(cd.get('horse trainer', '') or '').strip()
    features['trainer_sr'] = get_sr_win_pct(trainer_name, trainer_sr_lookup or {})

    try:    features['horse_barrier'] = float(cd.get('horse barrier', 0) or 0)
    except: features['horse_barrier'] = 0.0
    try:    features['form_barrier']  = float(cd.get('form barrier', 0) or 0)
    except: features['form_barrier']  = 0.0

    bc = features['horse_barrier']
    bl = features['form_barrier']
    features['barrier_change'] = (bc - bl) if (bc > 0 and bl > 0) else 0.0

    try:
        prize = float(str(cd.get('horse prize money', 0) or 0).replace(',', '').replace('$', ''))
        features['horse_career_prize'] = float(np.log1p(prize))
    except:
        features['horse_career_prize'] = 0.0

    try:
        pwon = float(str(cd.get('prizemoney won', 0) or 0).replace(',', '').replace('$', ''))
        features['prizemoney_won'] = float(np.log1p(pwon))
    except:
        features['prizemoney_won'] = 0.0

    form_cond = str(cd.get('form track condition', '') or '').lower().strip()
    for k, v in condition_map.items():
        if k in form_cond:
            features['form_track_condition'] = float(v)
            break
    else:
        features['form_track_condition'] = features['track_condition']

    features['track_condition_change'] = features['track_condition'] - features['form_track_condition']

    try:    features['form_field_size'] = float(cd.get('form other runners', 0) or 0)
    except: features['form_field_size'] = 0.0

    form_jockey = str(cd.get('form jockey', '') or '').strip().lower()
    features['same_jockey'] = 1.0 if (form_jockey and form_jockey == jockey_name.lower()) else 0.0

    today_track = str(cd.get('track', '') or '').strip().lower()
    form_track  = str(cd.get('form track', '') or '').strip().lower()
    features['same_track'] = 1.0 if (today_track and today_track == form_track) else 0.0

    can_claim_raw = str(cd.get('jockeys can claim', '') or '').strip().lower()
    features['jockeys_can_claim'] = 1.0 if can_claim_raw in ('yes', 'true', '1', 'y') else 0.0

    # ═══ 2026-07 audit features (mirrors backtest.py extract_features) ═══

    # ── Last-start speed from 'form time' + 'form distance' ──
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

    # ── Rail position (meetings.rail_position) ──
    try:
        features['rail_position'] = float(rail_position) if rail_position is not None else np.nan
    except Exception:
        features['rail_position'] = np.nan

    # ── Sectional time PRICES (ranks are used above; prices are separate) ──
    for n in (200, 400, 600):
        features[f'last{n}_price'] = _pf_price(cd.get(f'last{n}timeprice', cd.get(f'last{n}TimePrice')))

    # ── PuntingForm ratings_json per-runner features ──
    # pf_race_id is today's PuntingForm race id, passed in from the race row.
    # csv_data's 'race id' is the horse's last-start race and must not be used.
    tab_no = None
    try:
        tab_no = int(cd.get('horse number'))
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
    jockey_name_norm = normalize_name(str(cd.get('horse jockey', '') or '').strip())
    trainer_name_norm = normalize_name(str(cd.get('horse trainer', '') or '').strip())
    jockey_extra = (jockey_extra_lookup or {}).get(jockey_name_norm)
    trainer_extra = (trainer_extra_lookup or {}).get(trainer_name_norm)
    for prefix, extra in (('jockey', jockey_extra), ('trainer', trainer_extra)):
        features[f'{prefix}_career_a2e'] = float(extra['career_a2e']) if extra and extra.get('career_a2e') is not None else np.nan
        features[f'{prefix}_l100_a2e'] = float(extra['l100_a2e']) if extra and extra.get('l100_a2e') is not None else np.nan
        features[f'{prefix}_career_runs'] = float(extra['career_runs']) if extra and extra.get('career_runs') else np.nan

    # ── Sire/dam historical progeny win rates ──
    # At live-scoring time every recorded result is strictly earlier than the
    # race being scored, so a plain aggregate over recorded results matches the
    # strictly-earlier point-in-time accumulation used in training.
    sire_name = normalize_name(str(cd.get('horse sire') or ''))
    dam_name = normalize_name(str(cd.get('horse dam') or ''))
    sire_rate = (sire_rates or {}).get(sire_name) if sire_name else None
    dam_rate = (dam_rates or {}).get(dam_name) if dam_name else None
    features['sire_win_rate'] = float(sire_rate) if sire_rate is not None else np.nan
    features['dam_win_rate'] = float(dam_rate) if dam_rate is not None else np.nan

    # ── Opponent-quality form ──
    # Must stay immediately after dam_win_rate: column order comes from dict
    # insertion order here and from the matching placeholder in
    # backtest.extract_features, and a mismatch misaligns every feature
    # downstream without raising anything.
    features['opponent_quality_form'] = (
        float(opponent_quality_form) if opponent_quality_form is not None else np.nan
    )

    # ── Past runs 2-10 (past_runs.py) — must stay last, matching backtest.py ──
    past = None
    if past_run_lookup:
        past = past_run_lookup.get(horse_key(cd.get('race number'), cd.get('horse name')))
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

    # ── PuntingForm v2 form feed (pf_form.py) — keyed (race_no, tab_no) ──
    pf_form = None
    if pf_form_lookup:
        try:
            pf_form = pf_form_lookup.get((str(int(float(cd.get('race number')))), tab_key(cd.get('horse number'))))
        except (TypeError, ValueError):
            pf_form = None
    features.update(pf_form or empty_pf_form_features())

    return features

# Race-relative derivatives (rank within race + delta vs race average) for the
# 2026-07 audit features. Only rank/vs_avg are generated for these — exactly
# the derivative set that was holdout-validated — unlike relative_cols below
# which also get vs_best/percentile. Mirrors backtest.py.
NEW_RELATIVE_COLS = [
    'form_speed_mps', 'pf_time_rank', 'pf_weight_class_rank', 'pfai_price',
    'sm_assessed_prob', 'sm_settle', 'pf_early_time_rank',
    'opponent_quality_form',
] + PAST_RUN_RELATIVE_COLS + ['tb_barrier_win_edge', 'tb_style_win_edge'] + PF_FORM_RELATIVE_COLS
NEW_RELATIVE_LOWER_IS_BETTER = {
    'pf_time_rank', 'pf_weight_class_rank', 'pfai_price', 'sm_settle',
    'pf_early_time_rank',
} | PAST_RUN_RELATIVE_LOWER_IS_BETTER | PF_FORM_RELATIVE_LOWER_IS_BETTER


def add_race_relative_features(feature_rows):
    temp = pd.DataFrame(feature_rows)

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

    temp['field_size'] = len(temp)
    denom = (temp['field_size'] - 1).replace(0, np.nan)

    # Build every new column first, then join them in one go. Adding columns
    # one at a time makes pandas print "DataFrame is highly fragmented".
    new = {}
    for col in relative_cols:
        if col not in temp.columns:
            continue

        ascending = col in lower_is_better

        rank = temp[col].rank(method='min', ascending=ascending)
        new[f'{col}_race_rank'] = rank
        new[f'{col}_vs_race_avg'] = temp[col] - temp[col].mean()

        if ascending:
            new[f'{col}_vs_race_best'] = temp[col] - temp[col].min()
        else:
            new[f'{col}_vs_race_best'] = temp[col] - temp[col].max()

        new[f'{col}_race_percentile'] = (1.0 - ((rank - 1) / denom)).fillna(1.0)

    for col in NEW_RELATIVE_COLS:
        if col not in temp.columns:
            continue
        ascending = col in NEW_RELATIVE_LOWER_IS_BETTER
        new[f'{col}_race_rank'] = temp[col].rank(method='min', ascending=ascending)
        new[f'{col}_vs_race_avg'] = temp[col] - temp[col].mean()

    if new:
        temp = pd.concat([temp.drop(columns=[c for c in new if c in temp.columns]),
                          pd.DataFrame(new, index=temp.index)], axis=1)

    add_race_shape_features(temp)
    add_analyzer_features(temp)
    return temp.to_dict('records')

# ── Expected feature order (must match pkl training order) ────────────────────

FEATURE_NAMES = [
    'horse_age', 'horse_sex', 'horse_weight', 'horse_claim', 'weight_change',
    'weight_vs_avg', 'distance', 'track_condition', 'career_win_rate',
    'career_podium_rate', 'career_runs', 'distance_win_rate', 'track_win_rate',
    'track_distance_win_rate', 'condition_win_rate', 'first_up_win_rate',
    'second_up_win_rate', 'l10_runs', 'l10_wins', 'l10_win_rate', 'l10_places',
    'l10_place_rate', 'l5_win_rate', 'l5_place_rate', 'is_first_up', 'is_second_up',
    'last_position', 'form_trend', 'last_margin', 'last_sp', 'distance_change',
    'class_change', 'days_since_run', 'pfai_score', 'last200_rank', 'last400_rank',
    'last600_rank', 'country_score', 'is_aus_bred', 'running_position',
    'leader_sprint', 'leader_mile', 'leader_middle', 'leader_staying',
    'onpace_sprint', 'onpace_mile', 'backmarker_sprint', 'backmarker_staying',
    'jockey_sr', 'trainer_sr', 'horse_barrier', 'form_barrier', 'barrier_change',
    'horse_career_prize', 'prizemoney_won', 'form_track_condition',
    'track_condition_change', 'form_field_size', 'same_jockey', 'same_track',
    'jockeys_can_claim',
    # 2026-07 audit features (same insertion order as backtest.extract_features)
    'form_speed_mps', 'race_number', 'start_hour', 'is_handicap',
    'race_min_age', 'race_age_open', 'race_sex_restricted',
    'rec_good_win_rate', 'rec_soft_win_rate', 'rec_heavy_win_rate',
    'wet_track_runs', 'tab_number', 'rail_position',
    'last200_price', 'last400_price', 'last600_price',
    'pf_time_rank', 'pf_time_price', 'pf_early_time_rank', 'pf_weight_class_rank',
    'pf_adj_weight_class_rank', 'pf_class_change', 'pf_predicted_settle',
    'pf_avg_hist_settle', 'pf_run_style', 'pf_is_reliable', 'pfai_price', 'pfai_rank',
    'sm_assessed_price', 'sm_speed', 'sm_settle', 'sm_map_a2e',
    'sm_jockey_a2e', 'sm_rated_run_style', 'sm_rated_settle', 'sm_assessed_prob',
    'jockey_career_a2e', 'jockey_l100_a2e', 'jockey_career_runs',
    'trainer_career_a2e', 'trainer_l100_a2e', 'trainer_career_runs',
    'sire_win_rate', 'dam_win_rate', 'opponent_quality_form',
] + PAST_RUN_FEATURES + [
    'pf_early_time_price', 'pf_weight_class_price', 'pf_adj_weight_class_price',
] + TRACK_BIAS_FEATURES + PF_FORM_FEATURES

RACE_RELATIVE_BASE_COLS = [
    'pfai_score', 'last_sp', 'career_win_rate', 'career_podium_rate',
    'distance_win_rate', 'track_win_rate', 'track_distance_win_rate',
    'condition_win_rate', 'last_position', 'last_margin', 'horse_weight',
    'weight_vs_avg', 'jockey_sr', 'trainer_sr', 'last200_rank',
    'last400_rank', 'last600_rank', 'running_position',
    'horse_career_prize', 'prizemoney_won', 'barrier_change',
]

RACE_RELATIVE_FEATURES = []
for col in RACE_RELATIVE_BASE_COLS:
    RACE_RELATIVE_FEATURES.extend([
        f'{col}_race_rank',
        f'{col}_vs_race_avg',
        f'{col}_vs_race_best',
        f'{col}_race_percentile',
    ])

NEW_RELATIVE_FEATURES = []
for col in NEW_RELATIVE_COLS:
    NEW_RELATIVE_FEATURES.extend([f'{col}_race_rank', f'{col}_vs_race_avg'])

# field_size sits between the raw features and the race-relative derivatives —
# the same column order build_training_set()/add_race_relative_features()
# produce in backtest.py, so this list can stand in for a training contract.
FEATURE_NAMES = FEATURE_NAMES + ['field_size'] + RACE_RELATIVE_FEATURES + NEW_RELATIVE_FEATURES + RACE_SHAPE_FEATURES + ANALYZER_FEATURES


def _model_feature_names(model):
    """Return feature names persisted on the trained estimator, if available."""
    names = getattr(model, 'feature_names_in_', None)
    if names is None:
        names = getattr(model, '_form_analyst_expected_features', None)
    if names is None:
        return None
    return [str(name) for name in list(names)]


def _fill_missing_features(model, X):
    """Fill missing/null feature values the same way training did.

    Training (backtest.py) imputes NaNs with each feature's training-split
    median and persists that exact median dict on the model as
    _form_analyst_feature_medians. Previously live scoring filled every gap
    with a hardcoded 0 regardless of what training did, which is a real
    train/serve skew: 0 is rarely close to the median for features like
    last_sp, jockey_sr, or days_since_run, so any horse missing one of those
    fields got fed an out-of-distribution value the model never saw zero-filled
    at train time. Falls back to 0 only for models saved before this fix (no
    stored medians) or for a feature the stored medians don't cover.
    """
    if getattr(model, NATIVE_MISSING_ATTR, False):
        # Trained with gaps left as gaps (Dec 2026): pass them through the
        # same way. Filling here would be the very skew this guards against.
        return X
    feature_medians = getattr(model, '_form_analyst_feature_medians', None) or {}
    if feature_medians:
        X = X.fillna(pd.Series(feature_medians))
    return X.fillna(0)


def _feature_defaulted_to_zero_summary(expected_features, raw_X):
    """Return feature names/counts that live scoring will fill with zero."""
    if not expected_features:
        return {}

    defaulted_columns = Counter(name for name in expected_features if name not in raw_X.columns)
    null_defaulted = raw_X.reindex(columns=expected_features).isna().sum()
    for col, count in null_defaulted.items():
        if count:
            defaulted_columns[col] += int(count)

    return dict(defaulted_columns)


def _log_prediction_feature_diagnostics(model, meeting_id, race, raw_X):
    """Log the live feature contract immediately before model scoring."""
    model_features = _model_feature_names(model)
    generated_features = [str(name) for name in list(raw_X.columns)]
    expected_feature_count = len(model_features) if model_features is not None else None
    generated_feature_count = len(generated_features)

    if model_features is None:
        missing_feature_names = []
        extra_feature_names = []
        feature_counts_match = False
        feature_order_matches = False
        features_defaulted_to_zero = {}
        model_first_10_features = []
    else:
        missing_feature_names = [name for name in model_features if name not in raw_X.columns]
        extra_feature_names = [name for name in generated_features if name not in model_features]
        feature_counts_match = expected_feature_count == generated_feature_count
        feature_order_matches = generated_features == model_features
        features_defaulted_to_zero = _feature_defaulted_to_zero_summary(model_features, raw_X)
        model_first_10_features = model_features[:10]

    predict_method = 'predict_proba' if hasattr(model, 'predict_proba') else 'predict'

    log.info(
        "ML_PREDICTION_FEATURE_DIAGNOSTICS "
        "meeting=%s race=%s model_id=%s model_type=%s model_class=%s "
        "predict_method=%s expected_feature_count=%s generated_feature_count=%s "
        "feature_counts_match=%s feature_order_matches=%s missing_feature_names=%s "
        "extra_feature_names=%s features_defaulted_to_zero=%s "
        "model_first_10_feature_names=%s generated_first_10_feature_names=%s",
        meeting_id,
        getattr(race, 'race_number', None),
        getattr(model, '_form_analyst_model_id', None),
        getattr(model, '_form_analyst_model_type', None),
        type(model).__name__,
        predict_method,
        expected_feature_count,
        generated_feature_count,
        feature_counts_match,
        feature_order_matches,
        missing_feature_names,
        extra_feature_names,
        features_defaulted_to_zero,
        model_first_10_features,
        generated_features[:10],
    )

def _feature_contract_hash(feature_names):
    """Return a stable hash for an ordered feature-name contract."""
    import hashlib

    return hashlib.sha256(json.dumps(list(feature_names), separators=(',', ':')).encode('utf-8')).hexdigest()


def _live_feature_contract_predicates(model, raw_X, final_X):
    """Return individually named live feature-contract predicate values."""
    stored_features = _model_feature_names(model)
    final_features = [str(name) for name in list(final_X.columns)]
    raw_features = [str(name) for name in list(raw_X.columns)]
    expected_feature_count = getattr(model, '_form_analyst_expected_feature_count', None)
    if expected_feature_count is None and stored_features is not None:
        expected_feature_count = len(stored_features)
    try:
        expected_feature_count_int = int(expected_feature_count) if expected_feature_count is not None else None
    except (TypeError, ValueError):
        expected_feature_count_int = None

    model_n_features_in = getattr(model, 'n_features_in_', None)
    try:
        model_n_features_in_int = int(model_n_features_in) if model_n_features_in is not None else None
    except (TypeError, ValueError):
        model_n_features_in_int = None

    if stored_features is None:
        stored_features = []
        missing_features = []
        extra_features = raw_features
        names_match = False
        order_matches = False
    else:
        stored_features = [str(name) for name in stored_features]
        missing_features = [name for name in stored_features if name not in raw_X.columns]
        # Live extraction may generate a SUPERSET of an older artifact's stored
        # contract (e.g. the 204-feature generator scoring a 146-feature
        # champion): extra generated columns are simply dropped by the reindex
        # to the stored contract, so they are reported (extra_features /
        # extra_features_empty) but do NOT fail the contract. What must still
        # hold exactly: every stored feature is generated, and the final matrix
        # equals the stored contract in names and order.
        extra_features = [name for name in raw_features if name not in stored_features]
        names_match = not missing_features and set(final_features) == set(stored_features)
        order_matches = final_features == stored_features

    duplicate_features = [name for name, count in Counter(final_features).items() if count > 1]
    stored_count_matches = len(stored_features) == expected_feature_count_int if expected_feature_count_int is not None else bool(stored_features)
    final_count_matches = len(final_features) == len(stored_features) if stored_features else False
    missing_features_empty = not missing_features
    extra_features_empty = not extra_features
    duplicate_features_empty = not duplicate_features
    model_n_features_matches = model_n_features_in_int is None or model_n_features_in_int == len(final_features)
    expected_feature_count_matches = expected_feature_count_int is None or expected_feature_count_int == len(final_features)
    expected_feature_count_matches_stored = expected_feature_count_int is None or expected_feature_count_int == len(stored_features)
    feature_hash_matches = bool(stored_features) and _feature_contract_hash(stored_features) == _feature_contract_hash(final_features)
    # None (not False) when ML_MODEL_VERSION is unset: nothing was compared, so
    # claiming a mismatch would be a lie, and a False here lands in
    # failed_predicates and sends a real contract diagnosis down the wrong path.
    artifact_model_version = getattr(model, '_form_analyst_model_version', None)
    metadata_version_matches = (
        None if SERVING_MODEL_VERSION is None
        else artifact_model_version == SERVING_MODEL_VERSION
    )
    contains_nan = bool(final_X.isna().any().any())
    numeric_values = final_X.select_dtypes(include=[np.number])
    contains_infinity = bool(np.isinf(numeric_values.to_numpy(dtype=float)).any()) if not numeric_values.empty else False
    dtype_check_passes = all(pd.api.types.is_numeric_dtype(dtype) for dtype in final_X.dtypes)

    genuine_contract_matches = (
        final_count_matches
        and names_match
        and order_matches
        and model_n_features_matches
        and expected_feature_count_matches
    )
    legacy_failure_expression = "not live_count_matches or not order_matches or missing_from_live or extra_live or not stored_matches_code"

    return {
        'stored_features': stored_features,
        'final_features': final_features,
        'expected_feature_count': expected_feature_count,
        'expected_feature_count_int': expected_feature_count_int,
        'model_n_features_in': model_n_features_in,
        'missing_features': missing_features,
        'extra_features': extra_features,
        'duplicate_features': duplicate_features,
        'stored_count_matches': stored_count_matches,
        'final_count_matches': final_count_matches,
        'names_match': names_match,
        'order_matches': order_matches,
        'missing_features_empty': missing_features_empty,
        'extra_features_empty': extra_features_empty,
        'duplicate_features_empty': duplicate_features_empty,
        'model_n_features_matches': model_n_features_matches,
        'expected_feature_count_matches': expected_feature_count_matches,
        'expected_feature_count_matches_stored': expected_feature_count_matches_stored,
        'feature_hash_matches': feature_hash_matches,
        'metadata_version_matches': metadata_version_matches,
        'contains_nan': contains_nan,
        'contains_infinity': contains_infinity,
        'dtype_check_passes': dtype_check_passes,
        'genuine_contract_matches': genuine_contract_matches,
        'failure_expression': "not (final_count_matches and names_match and order_matches and model_n_features_matches and expected_feature_count_matches)",
        'legacy_failure_expression': legacy_failure_expression,
        'legacy_stored_matches_code': stored_features == FEATURE_NAMES,
    }


def _log_live_feature_audit(model, meeting_id, race, feature_rows, raw_X, final_X):
    """
    Compare live scoring features against the active Champion model contract.

    Training builds the same raw/race-relative feature columns and applies only
    pandas median imputation before fitting; live scoring must therefore pass the
    same named columns in the same order and default missing/null values using
    the same stored training medians (see _fill_missing_features), not 0.
    """
    model_id = getattr(model, '_form_analyst_model_id', None)
    contract = _live_feature_contract_predicates(model, raw_X, final_X)

    if not contract['stored_features']:
        log.error(
            "ML_FEATURE_AUDIT meeting=%s race=%s model_id=%s status=failed reason=missing_model_feature_names expected_features=%s",
            meeting_id, getattr(race, 'race_number', None), model_id, contract['expected_feature_count'],
        )
        raise RuntimeError("ML feature contract failed: model artifact has no persisted feature list")

    log.info(
        "ML_FEATURE_CONTRACT_PREDICATES meeting=%s race=%s model_id=%s "
        "stored_count_matches=%s final_count_matches=%s names_match=%s order_matches=%s "
        "missing_features_empty=%s extra_features_empty=%s duplicate_features_empty=%s "
        "model_n_features_matches=%s expected_feature_count_matches=%s feature_hash_matches=%s "
        "metadata_version_matches=%s contains_nan=%s contains_infinity=%s dtype_check_passes=%s "
        "model_n_features_in=%s expected_feature_count=%s failure_expression=%s legacy_failure_expression=%s "
        "legacy_stored_matches_code=%s stored_features=%s final_features=%s",
        meeting_id, getattr(race, 'race_number', None), model_id,
        contract['stored_count_matches'], contract['final_count_matches'], contract['names_match'], contract['order_matches'],
        contract['missing_features_empty'], contract['extra_features_empty'], contract['duplicate_features_empty'],
        contract['model_n_features_matches'], contract['expected_feature_count_matches'], contract['feature_hash_matches'],
        contract['metadata_version_matches'], contract['contains_nan'], contract['contains_infinity'], contract['dtype_check_passes'],
        contract['model_n_features_in'], contract['expected_feature_count'], contract['failure_expression'], contract['legacy_failure_expression'],
        contract['legacy_stored_matches_code'], contract['stored_features'], contract['final_features'],
    )

    if not contract['genuine_contract_matches']:
        failed_predicates = [
            name for name in (
                'stored_count_matches', 'final_count_matches', 'names_match', 'order_matches',
                'missing_features_empty', 'extra_features_empty', 'duplicate_features_empty',
                'model_n_features_matches', 'expected_feature_count_matches', 'feature_hash_matches',
                'metadata_version_matches', 'dtype_check_passes',
            )
            if contract[name] is False
        ]
        failed_predicates.extend(
            name for name in ('contains_nan', 'contains_infinity') if contract[name]
        )
        log.error(
            "ML_FEATURE_AUDIT meeting=%s race=%s model_id=%s status=failed failed_predicates=%s missing_features=%s extra_features=%s duplicate_features=%s",
            meeting_id, getattr(race, 'race_number', None), model_id, failed_predicates,
            contract['missing_features'], contract['extra_features'], contract['duplicate_features'],
        )
        raise RuntimeError(
            f"ML feature contract failed for meeting={meeting_id} race={getattr(race, 'race_number', None)}: "
            f"failed_predicates={failed_predicates} stored={len(contract['stored_features'])} final={len(contract['final_features'])} "
            f"order_matches={contract['order_matches']} names_match={contract['names_match']} "
            f"model_n_features_matches={contract['model_n_features_matches']} "
            f"expected_feature_count_matches={contract['expected_feature_count_matches']} "
            f"missing={contract['missing_features']} extra={contract['extra_features']} duplicate={contract['duplicate_features']}"
        )

    has_stored_medians = bool(getattr(model, '_form_analyst_feature_medians', None))
    log.info(
        "ML_FEATURE_AUDIT meeting=%s race=%s model_id=%s status=passed feature_count=%s order_matches=%s "
        "preprocessing=training_fillna_median live_fillna=%s scaling=none",
        meeting_id, getattr(race, 'race_number', None), model_id, final_X.shape[1], contract['order_matches'],
        'stored_training_median_fallback_zero' if has_stored_medians else 'zero_no_stored_medians_on_this_artifact',
    )

    defaulted_columns = Counter(contract['missing_features'])
    null_defaulted = raw_X.reindex(columns=contract['stored_features']).isna().sum()
    for col, count in null_defaulted.items():
        if count:
            defaulted_columns[col] += int(count)

    defaulted_summary = dict(defaulted_columns)
    if defaulted_summary:
        log.warning(
            "ML_FEATURE_DEFAULTS meeting=%s race=%s model_id=%s default_value=0 columns=%s",
            meeting_id, getattr(race, 'race_number', None), model_id, defaulted_summary,
        )

    source_missing_summary = {}
    for feature_name in FEATURE_NAMES:
        count = sum(1 for row in feature_rows if feature_name not in row)
        if count:
            source_missing_summary[feature_name] = count
    if source_missing_summary:
        log.warning(
            "ML_FEATURE_MISSING_SOURCE meeting=%s race=%s model_id=%s columns=%s",
            meeting_id, getattr(race, 'race_number', None), model_id, source_missing_summary,
        )

def daily_refit_enabled():
    """ML_USE_DAILY_REFIT=0 makes live scoring ignore daily refits."""
    return os.environ.get('ML_USE_DAILY_REFIT', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _load_daily_refit(conn, champion_id, expected_feature_count):
    """The newest usable refit of this champion made in the last
    REFIT_MAX_AGE_HOURS hours (daily_refit.py), or None. Any problem means
    None: the weekly champion is always the fallback."""
    import io, joblib
    from sqlalchemy import text
    from daily_refit import REFIT_MAX_AGE_HOURS, champion_features
    try:
        row = conn.execute(text("""
            SELECT id, trained_through, pkl_data FROM ml_daily_refit
            WHERE champion_id = :cid AND is_usable = TRUE AND pkl_data IS NOT NULL
              AND created_at > NOW() - make_interval(hours => :hours)
            ORDER BY created_at DESC, id DESC LIMIT 1
        """), {'cid': champion_id, 'hours': REFIT_MAX_AGE_HOURS}).fetchone()
    except Exception as exc:
        log.info("No daily refit available (%s); using the weekly champion.", exc)
        return None
    if not row:
        return None
    try:
        model = joblib.load(io.BytesIO(bytes(row[2])))
    except Exception as exc:
        log.warning("Daily refit id=%s could not be loaded (%s); using the weekly champion.", row[0], exc)
        return None
    count = len(champion_features(model) or [])
    if expected_feature_count and count != int(expected_feature_count):
        log.warning("Daily refit id=%s has %s inputs, champion expects %s; using the weekly champion.",
                    row[0], count, expected_feature_count)
        return None
    model._form_analyst_refit_id = row[0]
    model._form_analyst_refit_trained_through = row[1]
    return model


def load_model(use_refit=True):
    """Load only the active Champion model from DB, with filesystem fallback for local dev.

    use_refit: when a fresh, checked daily refit of the champion exists
    (daily_refit.py), return that instead: the same model, retrained on every
    race up to yesterday. Pass False for the weekly champion itself."""
    try:
        from sqlalchemy import create_engine, text
        import io, joblib
        db_url = os.environ.get('DATABASE_URL', '')
        if db_url.startswith('postgres://'):
            db_url = db_url.replace('postgres://', 'postgresql://', 1)
        eng = create_engine(db_url, pool_pre_ping=True)
        with eng.connect() as conn:
            row = conn.execute(text(
                """
                SELECT id, run_id, run_date, combined_score, updated_at, pkl_data,
                       model_type, model_name, is_active, model_version,
                       artifact_filename, expected_feature_count, selection_metrics
                FROM backtest_best_model
                WHERE is_active = TRUE
                ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
                LIMIT 1
                """
            )).fetchone()
            if row and row[5]:
                model = None
                if use_refit and daily_refit_enabled():
                    model = _load_daily_refit(conn, row[0], row[11])
                if model is None:
                    model = joblib.load(io.BytesIO(bytes(row[5])))
                build_metadata = getattr(model, '_form_analyst_build_metadata', {}) or {}
                model._form_analyst_model_id = row[0]
                model._form_analyst_run_id = row[1]
                model._form_analyst_model_type = row[6]
                model._form_analyst_model_name = row[7]
                model._form_analyst_training_date = row[2]
                model._form_analyst_is_active = row[8]
                model._form_analyst_model_version = (
                    row[9] or build_metadata.get('model_version') or getattr(model, '_form_analyst_model_version', None)
                )
                model._form_analyst_artifact_path = f"db://backtest_best_model/{row[0]}"
                model._form_analyst_artifact_filename = (
                    row[10] or build_metadata.get('artifact_filename') or getattr(model, '_form_analyst_artifact_filename', None)
                )
                model._form_analyst_expected_feature_count = row[11]
                try:
                    model._form_analyst_selection_metrics = json.loads(row[12]) if row[12] else getattr(model, '_form_analyst_selection_metrics', {})
                except Exception:
                    model._form_analyst_selection_metrics = getattr(model, '_form_analyst_selection_metrics', {})
                feature_count = len(_model_feature_names(model) or [])
                if row[11] and feature_count and int(row[11]) != feature_count:
                    # Raised as an UnusableActiveChampionError rather than a
                    # bare RuntimeError so it propagates instead of being
                    # swallowed by the except below and quietly answered with
                    # the on-disk artifact. A champion whose stored feature
                    # count disagrees with its own artifact is exactly the kind
                    # of mismatch that must stop scoring, not reroute it to an
                    # unvalidated model.
                    raise UnusableActiveChampionError(
                        f"Active champion id={row[0]} is unusable: feature count mismatch "
                        f"db_expected={row[11]} artifact={feature_count}. Live ML scoring is producing no "
                        "picks rather than falling back to the on-disk artifact, which has not passed promotion."
                    )
                if getattr(model, '_form_analyst_refit_id', None):
                    model._form_analyst_artifact_path = (
                        f"db://ml_daily_refit/{model._form_analyst_refit_id}"
                    )
                    log.info("ML_DAILY_REFIT_IN_USE refit_id=%s champion_id=%s trained_through=%s",
                             model._form_analyst_refit_id, row[0], model._form_analyst_refit_trained_through)
                log.info(
                    "ML_ACTIVE_MODEL_LOADED source=db active_algorithm=%s artifact_path=%s artifact_filename=%s training_run_id=%s training_date=%s model_version=%s feature_count=%s selected_overall_champion=%s selection_metrics=%s class=%s",
                    row[6], model._form_analyst_artifact_path, model._form_analyst_artifact_filename,
                    row[1], row[2], model._form_analyst_model_version, feature_count, bool(row[8]),
                    model._form_analyst_selection_metrics, type(model).__name__,
                )
                return model
            # DB reached, query ran, and there is no active champion (or the
            # active row has no artifact). Do NOT fall through to the
            # filesystem artifact: that pkl is whatever was last written to
            # disk by a training run — not a model that ever passed the
            # promotion bar, and quite possibly the very model just
            # deactivated for being untrustworthy. "No active champion" is a
            # deliberate state the pipeline puts itself in (see
            # backtest.ensure_champion_exists_after_run) and the only safe
            # reading of it is no picks tonight. Silently scoring races from
            # an unvalidated artifact is the exact failure the deactivation
            # was meant to prevent.
            raise NoActiveChampionError(
                "No active champion model: backtest_best_model has no row with is_active = TRUE "
                "(or the active row has no stored artifact). Live ML scoring is intentionally "
                "producing no picks until a model trained and scored under the current rules earns "
                "promotion. Not falling back to the on-disk artifact, which has not passed promotion."
            )
    except NoActiveChampionError:
        raise
    except Exception as e:
        log.warning(f"Could not load model from DB: {e}")

    model_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models', 'form_analyst_best_random_forest.pkl')
    if os.path.exists(model_path):
        import joblib
        model = joblib.load(model_path)
        model._form_analyst_artifact_path = model_path
        model._form_analyst_artifact_filename = os.path.basename(model_path)
        log.warning(
            "ML_ACTIVE_MODEL_LOADED source=filesystem_fallback active_algorithm=%s artifact_path=%s artifact_filename=%s training_run_id=%s training_date=%s model_version=%s feature_count=%s selected_overall_champion=%s selection_metrics=%s class=%s",
            getattr(model, '_form_analyst_model_type', type(model).__name__), model_path,
            os.path.basename(model_path), getattr(model, '_form_analyst_training_run_id', None),
            getattr(model, '_form_analyst_training_date', None), getattr(model, '_form_analyst_model_version', None),
            len(_model_feature_names(model) or []), getattr(model, '_form_analyst_is_active', False),
            getattr(model, '_form_analyst_selection_metrics', {}), type(model).__name__,
        )
        return model

    raise FileNotFoundError("No trained model found. Run backtest.py first.")


def _display_algorithm(model):
    """Return the production algorithm label from active model metadata."""
    raw_name = getattr(model, '_form_analyst_model_name', None)
    if raw_name:
        return raw_name

    raw_type = str(getattr(model, '_form_analyst_model_type', '') or '').lower()
    labels = {
        'random_forest': 'Random Forest',
        'catboost': 'CatBoost',
        'lightgbm': 'LightGBM',
        'xgboost': 'XGBoost',
        'ensemble': 'Ensemble',
    }
    for key, label in labels.items():
        if key in raw_type:
            return label

    class_name = type(model).__name__.lower()
    if 'catboost' in class_name:
        return 'CatBoost'
    if 'lgbm' in class_name or 'lightgbm' in class_name:
        return 'LightGBM'
    if 'xgb' in class_name or 'xgboost' in class_name:
        return 'XGBoost'
    if 'ensemble' in class_name or 'voting' in class_name or 'stacking' in class_name:
        return 'Ensemble'
    if 'forest' in class_name:
        return 'Random Forest'
    return type(model).__name__


def active_production_model_metadata(emit_log=False):
    """Inspect the exact artifact loaded by production ML inference.

    This deliberately calls ``load_model()`` so the website and startup audit use
    the same DB-first / filesystem-fallback path as live prediction scoring —
    including raising NoActiveChampionError when there is no active champion,
    so the audit and the ML Data page report that state instead of describing
    an on-disk artifact that is not actually scoring anything.
    """
    model = load_model()
    feature_names = _model_feature_names(model) or []
    expected_feature_count = getattr(model, '_form_analyst_expected_feature_count', None) or len(feature_names) or None
    selected_overall = bool(getattr(model, '_form_analyst_is_active', False))
    metadata = {
        'active_algorithm': _display_algorithm(model),
        # Row id of the champion in backtest_best_model, so callers can read the
        # champion's own validation metrics (ROI / strike rate) back off exactly
        # the row this artifact was loaded from.
        'model_id': getattr(model, '_form_analyst_model_id', None),
        'model_type': getattr(model, '_form_analyst_model_type', None),
        'model_artifact_filename': getattr(model, '_form_analyst_artifact_filename', None),
        'model_artifact_path': getattr(model, '_form_analyst_artifact_path', None),
        'training_backtest_run_id': getattr(model, '_form_analyst_run_id', None) or getattr(model, '_form_analyst_training_run_id', None),
        'training_date': str(getattr(model, '_form_analyst_training_date', '') or '') or None,
        'expected_feature_count': expected_feature_count,
        'model_version': getattr(model, '_form_analyst_model_version', None),
        'selected_overall_champion': selected_overall,
        'champion_status': 'Selected overall champion' if selected_overall else 'Best model for its algorithm type / fallback artifact',
        'model_class': type(model).__name__,
        # Which PuntingForm ratings matching the model was trained with. Below
        # PF_LOOKUP_VERSION it learned those inputs from mismatched runners and
        # is served blanks for them live.
        'pf_lookup_version': getattr(model, '_form_analyst_pf_lookup_version', 1),
        'pf_lookup_current': getattr(model, '_form_analyst_pf_lookup_version', 1) >= PF_LOOKUP_VERSION,
    }
    if emit_log:
        log.info(
            "ML_ACTIVE_PRODUCTION_MODEL_AUDIT active_algorithm=%s artifact_filename=%s artifact_path=%s training_run_id=%s training_date=%s expected_feature_count=%s model_version=%s selected_overall_champion=%s champion_status=%s model_class=%s",
            metadata['active_algorithm'], metadata['model_artifact_filename'], metadata['model_artifact_path'],
            metadata['training_backtest_run_id'], metadata['training_date'], metadata['expected_feature_count'],
            metadata['model_version'], metadata['selected_overall_champion'], metadata['champion_status'],
            metadata['model_class'],
        )
    return metadata


def _predict_raw_scores(model, X):
    """Return raw model scores and the prediction method used."""
    if hasattr(model, 'predict_proba'):
        probabilities = model.predict_proba(X)
        return probabilities[:, 1], 'predict_proba'

    return model.predict(X), 'predict'


def race_win_probabilities(model, raw_outputs):
    """One race's win probabilities from the champion's raw per-runner outputs.

    Returns `(probabilities, source)`; the probabilities sum to 1.0 across the
    runners passed in, which must be exactly one race's active field.

    A champion trained with the race-level conditional logit
    (model_classes.RaceConditionalLogit) has already produced them, with the
    beta it was validated with. An older champion has not: its outputs are
    per-horse numbers that do not sum to 1, and the only reading of them that
    needs nothing it does not have is the conditional logit at beta = 1.0 —
    each output divided by the race total. Either way the result is the
    model's own probability, with nothing stretched or re-scaled for display.
    """
    outputs = np.asarray(raw_outputs, dtype=float)
    # For a RaceConditionalLogit this renormalisation is a no-op up to
    # rounding (its output is already a race book) and guards the sum-to-1
    # invariant the stake solver relies on; for anything older it IS the
    # conversion.
    source = 'conditional_logit' if isinstance(model, RaceConditionalLogit) else 'renormalised_legacy_artifact'
    return race_conditional_logit(outputs, ['__race__'] * len(outputs), 1.0), source


# ── Live lookups for the 2026-07 audit features ──────────────────────────────

def _rollback_after_failed_query(db_session, what):
    """Clear a failed query off the session so the NEXT query can still run.

    Every lookup below is optional: a failure is meant to cost that one
    feature and nothing else. On PostgreSQL that promise is not kept by
    catching the exception alone. A statement that errors inside a
    transaction poisons the whole transaction, and every subsequent
    statement on the same connection comes back with

        current transaction is aborted, commands ignored until end of
        transaction block

    until someone rolls back. That is how a missing live_odds_snapshots
    table took meeting 1962 from "score without live odds" to zero picks:
    the optional lookup failed, the transaction stayed aborted, and the
    mandatory "load this race's horses" query inherited the failure.

    So the rollback is part of degrading gracefully, not error-handling
    hygiene, and it is unconditional: a timeout, a dropped connection, a
    permissions error and a missing table all leave the same poison
    behind. Failing to roll back is itself swallowed — the session may be
    a plain object in a test, or already unusable — because a broken
    rollback must not become the exception that takes the meeting down.
    """
    rollback = getattr(db_session, 'rollback', None)
    if rollback is None:
        return
    try:
        rollback()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("Rollback after failed %s query did not succeed: %s", what, e)


def _load_live_strike_rate_lookups(db_session):
    """Load jockey/trainer strike-rate lookups + A2E extras from strike_rates.

    Mirrors backtest.load_strike_rate_data()'s live-scoring (current snapshot)
    path: at prediction time "today's" snapshot is the correct point-in-time
    value, unlike training where dated history is needed.
    Returns {'jockeys': ..., 'trainers': ..., 'jockeys_extra': ..., 'trainers_extra': ...}
    with empty dicts for anything that fails to load.
    """
    from sqlalchemy import text

    lookups = {'jockeys': {}, 'trainers': {}, 'jockeys_extra': {}, 'trainers_extra': {}}
    for sr_type, lookup_key, extra_key in (('jockey', 'jockeys', 'jockeys_extra'),
                                           ('trainer', 'trainers', 'trainers_extra')):
        try:
            rows = db_session.execute(text("""
                SELECT name, l100_wins, l100_runs,
                       career_actual_to_expected, last100_actual_to_expected, career_runs
                FROM strike_rates
                WHERE type = :sr_type
                ORDER BY updated_at DESC
            """), {'sr_type': sr_type}).fetchall()
        except Exception as e:
            log.warning("Could not load %s strike-rate data for live scoring (%s_sr and "
                        "%s A2E features will use their unmatched/median fallbacks): %s",
                        sr_type, sr_type, sr_type, e)
            _rollback_after_failed_query(db_session, 'strike_rates')
            continue
        lookups[lookup_key] = build_strike_rate_lookup([(r[0], r[1], r[2]) for r in rows])
        extra = {}
        for name, _wins, _runs, career_a2e, l100_a2e, career_runs in rows:
            norm = normalize_name(str(name or ''))
            if norm and norm not in extra:
                extra[norm] = {'career_a2e': career_a2e, 'l100_a2e': l100_a2e,
                               'career_runs': career_runs}
        lookups[extra_key] = extra
        log.info("Live scoring loaded %s %s strike-rate records (with A2E extras).",
                 len(rows), sr_type)
    return lookups


def _load_pf_race_lookups_for_meeting(races):
    """Parse ratings_json/speed_maps_json off this meeting's race rows into
    per-runner lookups keyed by (PuntingForm raceId, tabNo), plus
    {race.id: PuntingForm raceId} for today's races. Mirrors
    backtest.load_pf_race_lookups() but scoped to one meeting's races.
    """
    ratings_lookup = {}
    speedmaps_lookup = {}
    race_ids = {}
    for race in races:
        r_lookup, s_lookup, pf_race_id = _parse_pf_race_blobs(
            getattr(race, 'ratings_json', None), getattr(race, 'speed_maps_json', None),
            race_number=getattr(race, 'race_number', None))
        ratings_lookup.update(r_lookup)
        speedmaps_lookup.update(s_lookup)
        if pf_race_id is not None:
            race_ids[getattr(race, 'id', None)] = pf_race_id
    return ratings_lookup, speedmaps_lookup, race_ids


def _parse_pf_race_blobs(ratings_blob, speedmaps_blob, race_number=None):
    """One race's ratings_json/speed_maps_json -> (ratings, speedmaps, raceId).

    ratings_json holds the WHOLE meeting's ratings (app.py stores the same
    meeting blob on every race), so the race's PuntingForm raceId must be
    picked by raceNo, never taken from the blob's first item: that is race
    1's id, and keying on it gave every later race race 1's runners.
    speed_maps_json is fetched per race, so its raceId is right on its own.
    Pass race_number; without it the raceId is only trusted from the speed map.

    Same parse as backtest.parse_pf_race_blobs (kept local: backtest pulls
    in the heavy training stack).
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


# ── Live pre-race market odds ────────────────────────────────────────────────
# odds_ingest.py writes one insert-only row per runner per observation into
# live_odds_snapshots. Scoring only wants the newest row per runner, but the
# whole path is kept there because it cannot be reconstructed later.

# A price captured longer ago than this is not "the market right now". The
# poller's default interval is 180s, so this tolerates a few missed passes
# while still refusing to score a race off an hour-old board.
LIVE_ODDS_MAX_AGE_SECONDS = float(os.environ.get('ML_LIVE_ODDS_MAX_AGE_SECONDS', '900'))


def _load_latest_live_odds_for_meeting(races, db_session):
    """Newest usable live price per runner across this meeting's races.

    Returns {horse_id: {'odds', 'captured_at', 'source', 'age_seconds'}} for
    every runner with a fresh, unscratched price. A runner with no snapshot,
    only stale snapshots, or a scratched-at-capture snapshot is simply absent —
    callers must treat "no live price" as normal, because it is: the poller may
    not have reached this meeting, and a meeting being re-scored days later has
    no live market at all.

    Missing table, missing column, unreachable database: all return {} with a
    warning. Live scoring predates this table and must keep working without it.
    """
    race_ids = [race.id for race in (races or [])]
    if not race_ids:
        return {}
    try:
        # DISTINCT ON is the direct expression of "newest row per runner" and
        # is served by ix_live_odds_snapshots_latest without a sort.
        rows = db_session.execute(text("""
            SELECT DISTINCT ON (horse_id)
                   horse_id, odds, source, captured_at, is_scratched
            FROM live_odds_snapshots
            WHERE race_id = ANY(:race_ids)
            ORDER BY horse_id, captured_at DESC
        """), {'race_ids': race_ids}).mappings().all()
    except Exception as e:
        log.warning(
            "Could not read live_odds_snapshots (%s); scoring this meeting without "
            "live market odds. Has odds_ingest.py run against this database?", e,
        )
        _rollback_after_failed_query(db_session, 'live_odds_snapshots')
        return {}

    now = datetime.now(timezone.utc)
    out = {}
    stale = 0
    for row in rows:
        if row['is_scratched'] or row['odds'] is None:
            continue
        captured_at = row['captured_at']
        if captured_at is None:
            continue
        # captured_at is stored as a naive UTC timestamp (NOW() on a UTC
        # container); treat a naive value as UTC rather than as local time.
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=timezone.utc)
        age_seconds = (now - captured_at).total_seconds()
        if age_seconds > LIVE_ODDS_MAX_AGE_SECONDS:
            stale += 1
            continue
        out[row['horse_id']] = {
            'odds': float(row['odds']),
            'source': row['source'],
            'captured_at': captured_at,
            'age_seconds': age_seconds,
        }
    log.info(
        "ML_LIVE_ODDS_LOADED races=%s runners_with_fresh_price=%s stale_dropped=%s max_age_seconds=%s",
        len(race_ids), len(out), stale, LIVE_ODDS_MAX_AGE_SECONDS,
    )
    return out


def _load_track_bias_stats(db_session, meeting_date):
    """Track bias counts from every resulted runner dated before this meeting.

    Same population as backtest._fill_point_in_time_track_bias: unscratched,
    finish recorded, race results complete. Empty stats (tb_* -> NaN ->
    training median) if the query fails.
    """
    from sqlalchemy import text

    stats = TrackBiasStats()
    try:
        rows = db_session.execute(text("""
            SELECT h.csv_data->>'track', h.csv_data->>'distance',
                   h.csv_data->>'horse barrier', h.csv_data->>'runningposition',
                   COUNT(*),
                   SUM(CASE WHEN r.finish_position = 1 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END)
            FROM horses h
            JOIN results r ON r.horse_id = h.id
            JOIN races rc ON rc.id = h.race_id
            JOIN meetings m ON m.id = rc.meeting_id
            WHERE r.finish_position > 0
              AND rc.results_incomplete IS NOT TRUE
              AND COALESCE(h.is_scratched, FALSE) = FALSE
              AND (m.date IS NULL OR :meeting_date IS NULL OR m.date < :meeting_date)
            GROUP BY 1, 2, 3, 4
        """), {'meeting_date': meeting_date}).fetchall()
    except Exception as e:
        log.warning("Could not load track bias history for live scoring "
                    "(tb_* features stay NaN -> training-median fill): %s", e)
        _rollback_after_failed_query(db_session, 'track bias')
        return stats
    for track, distance, barrier, style, starts, wins, places in rows:
        stats.add_counts(track, distance, barrier, style, starts, wins, places)
    return stats


def _load_breeding_win_rates(db_session):
    """Historical sire/dam progeny win rates from recorded results.

    Aggregates over the same row population training uses (unscratched runners
    with a recorded finish and a real SP > 1.0). Every recorded result is
    strictly earlier than the race being scored, so this matches the
    strictly-earlier accumulation in backtest._fill_point_in_time_breeding_rates.
    Names with fewer than MIN_BREEDING_RUNS_FOR_RATE runs are omitted (feature
    stays NaN -> training-median fill). Returns (sire_rates, dam_rates).
    """
    from sqlalchemy import text

    rates = []
    for key in ('horse sire', 'horse dam'):
        merged = defaultdict(lambda: [0, 0])  # norm name -> [runs, wins]
        try:
            rows = db_session.execute(text(f"""
                SELECT h.csv_data->>'{key}' AS name,
                       COUNT(*) AS runs,
                       SUM(CASE WHEN r.finish_position = 1 THEN 1 ELSE 0 END) AS wins
                FROM horses h
                JOIN results r ON r.horse_id = h.id
                JOIN races rc ON rc.id = h.race_id
                WHERE r.finish_position > 0
                  AND rc.results_incomplete IS NOT TRUE
                  AND r.sp IS NOT NULL AND r.sp > 1.0
                  AND COALESCE(h.is_scratched, FALSE) = FALSE
                  AND h.csv_data->>'{key}' IS NOT NULL
                GROUP BY 1
            """)).fetchall()
        except Exception as e:
            log.warning("Could not load %s progeny win rates for live scoring "
                        "(feature stays NaN -> training-median fill): %s", key, e)
            _rollback_after_failed_query(db_session, 'breeding win rates')
            rates.append({})
            continue
        for name, runs, wins in rows:
            norm = normalize_name(str(name or ''))
            if norm:
                merged[norm][0] += int(runs or 0)
                merged[norm][1] += int(wins or 0)
        rates.append({
            norm: wins / runs
            for norm, (runs, wins) in merged.items()
            if runs >= MIN_BREEDING_RUNS_FOR_RATE
        })
    return rates[0], rates[1]


def _load_form_scores(db_session):
    """Current opponent-quality-form snapshot, keyed by normalised horse name.

    Written once a night by backtest.persist_form_scores from a single
    strictly-earlier pass over full history, so a plain read of the current
    snapshot is the correct point-in-time value for a race yet to be run. The
    table does not exist until the first nightly run after deploy; until then
    this returns {} and the feature is median-filled like any other gap.
    """
    from sqlalchemy import text

    try:
        rows = db_session.execute(text(
            "SELECT horse_name, score FROM horse_form_scores"
        )).fetchall()
    except Exception as e:
        log.warning("Could not load horse_form_scores for live scoring "
                    "(opponent_quality_form stays NaN -> training-median fill): %s", e)
        _rollback_after_failed_query(db_session, 'horse_form_scores')
        return {}
    return {normalize_name(str(name or '')): float(score) for name, score in rows if name}


# ── Market blend weight carried on the champion artifact ─────────────────────
# alpha travels with the model the same way _form_analyst_feature_medians does:
# stamped onto the artifact at training time by backtest.run_model_competition,
# so live scoring uses the exact weight that won validation for THIS champion
# rather than a constant that could drift away from what was tested.
MODEL_MARKET_ALPHA_ATTR = MARKET_BLEND_ALPHA_ATTR
# A champion trained before the blend existed has no alpha. 1.0 = "ignore the
# market", i.e. behave exactly as the pipeline did before the blend.
DEFAULT_MARKET_ALPHA = 1.0


def active_champion_uses_market():
    """True when the live champion's probabilities depend on the live price
    (a market blend, or a market-offset model). Such a champion must be
    re-scored, not just re-priced, as prices move: the saved probability was
    only as good as the prices available when it was scored. False when there
    is no champion or it cannot be loaded."""
    try:
        model = load_model()
    except Exception as exc:
        log.warning("Could not load the champion to check its market use: %s", exc)
        return False
    return model is not None and model_uses_market(model)


def model_market_alpha(model):
    """Validated market-blend weight stamped on a model artifact.

    Returns DEFAULT_MARKET_ALPHA for any model without one, or with one that
    is not a usable number in [0, 1] — a corrupted attribute must degrade to
    "pure model", never to an extrapolated blend nobody validated.
    """
    raw = getattr(model, MODEL_MARKET_ALPHA_ATTR, None)
    if raw is None:
        return DEFAULT_MARKET_ALPHA
    beta = getattr(model, MARKET_BLEND_BETA_ATTR, None)
    if beta is not None:
        # Benter's two free weights (backtest._blended_candidate). Returned as
        # the (a, b) pair every blend helper understands; unusable -> no blend.
        weights = blend_weights((raw, beta))
        if weights is None:
            log.warning("Ignoring unusable market blend weights (%r, %r) on active champion.", raw, beta)
            return DEFAULT_MARKET_ALPHA
        return weights
    try:
        alpha = float(raw)
    except (TypeError, ValueError):
        log.warning("Ignoring non-numeric market blend alpha %r on active champion.", raw)
        return DEFAULT_MARKET_ALPHA
    if not np.isfinite(alpha) or not (0.0 <= alpha <= 1.0):
        log.warning("Ignoring out-of-range market blend alpha %r on active champion.", raw)
        return DEFAULT_MARKET_ALPHA
    return alpha


def _blend_race_with_live_market(raw_preds, horse_ids, live_odds, blend_alpha):
    """Blend one race's model probabilities with the live market's.

    Returns `(probabilities, diagnostics)`. `diagnostics` is None when no blend
    was attempted at all (this champion has no validated alpha), so the caller
    can stay quiet rather than logging a no-op per race.

    The whole race is corrected together: Shin's method decomposes one book, so
    a runner's fair market probability is not defined without its rivals. A
    runner with no live price keeps its own model probability and the priced
    runners around it still blend — a partly-priced race is common (a late
    scratching, a runner the feed has not opened) and must not cost the rest of
    the field its market information.

    Falls back to the unblended probabilities whenever the market cannot supply
    a real book: fewer than two priced runners is not a market, and blending
    against a one-horse "book" would hand that runner probability 1.0.
    """
    if blend_weights(blend_alpha) is None:
        return raw_preds, None

    race_odds = [(live_odds.get(horse_id) or {}).get('odds') for horse_id in horse_ids]
    priced = sum(1 for odds in race_odds if odds)
    if priced < 2:
        return raw_preds, {'priced_runners': priced, 'applied': False}

    market_probs = fair_probabilities(race_odds)
    blended = blend_probabilities(list(np.asarray(raw_preds, dtype=float)), market_probs, blend_alpha)
    out = np.asarray(
        [
            blended[i] if (blended[i] is not None and np.isfinite(blended[i])) else float(raw_preds[i])
            for i in range(len(horse_ids))
        ],
        dtype=float,
    )
    return out, {'priced_runners': priced, 'applied': True}


def predict_meeting(meeting_id, db_session, strike_rate_data=None, return_probabilities=False, use_refit=True):
    """
    Generate ML scores for all non-scratched horses in a meeting.

    Args:
        meeting_id: int
        db_session: SQLAlchemy session
        strike_rate_data: optional dict {'jockeys': {...}, 'trainers': {...}}
        return_probabilities: also return each race's win probabilities
        use_refit: score with the champion's daily refit when a checked one
            exists (load_model). False scores with the weekly champion.

    Returns:
        dict {horse_id: ml_score}  — higher = model likes this horse more
        Also returns {race_id: {horse_id: ml_score}} for per-race ranking
        With return_probabilities=True, a third value
        {race_id: {horse_id: win_probability}}: the model's own race win
        probabilities (0-1, summing to 1 per race), after the validated market
        blend. These — never ml_score — are what value edge and Kelly staking
        must be computed from: ml_score is stretched onto 0-100 per race for
        display, which pins the last runner to 0 and inflates the leaders.
    """
    from models import Meeting, Race, Horse

    def _empty():
        return ({}, {}, {}) if return_probabilities else ({}, {})

    meeting = db_session.query(Meeting).get(meeting_id)
    if not meeting:
        log.error(f"Meeting {meeting_id} not found.")
        return _empty()

    try:
        model = load_model(use_refit=use_refit)
    except NoActiveChampionError:
        # Deliberately propagated, unlike FileNotFoundError below: callers must
        # be able to tell "no champion, show no picks" apart from "scored zero
        # horses", because those look identical downstream and only one of them
        # is a healthy state that needs saying out loud.
        log.error(
            "ML_NO_ACTIVE_CHAMPION meeting=%s — no picks generated. There is no active champion model; "
            "live scoring stays silent until a fresh model earns promotion.", meeting_id,
        )
        raise
    except FileNotFoundError as e:
        log.error(str(e))
        return _empty()
    model_features = _model_feature_names(model) or FEATURE_NAMES
    log.info(
        "ML_PREDICTION_ACTIVE_MODEL meeting=%s model_id=%s training_run_id=%s active_algorithm=%s model_name=%s active=%s class=%s has_predict_proba=%s feature_count=%s artifact_path=%s model_version=%s selection_metrics=%s",
        meeting_id,
        getattr(model, '_form_analyst_model_id', None),
        getattr(model, '_form_analyst_run_id', None),
        getattr(model, '_form_analyst_model_type', None),
        getattr(model, '_form_analyst_model_name', None),
        getattr(model, '_form_analyst_is_active', None),
        type(model).__name__,
        hasattr(model, 'predict_proba'),
        len(model_features),
        getattr(model, '_form_analyst_artifact_path', None),
        getattr(model, '_form_analyst_model_version', None),
        getattr(model, '_form_analyst_selection_metrics', {}),
    )

    strike_rate_data = dict(strike_rate_data or {})
    # Anything the caller didn't supply is loaded from the DB directly, so the
    # jockey_sr/trainer_sr features and the strike_rates A2E extras are always
    # computed from real current-snapshot data instead of silently defaulting.
    if not all(strike_rate_data.get(key) for key in
               ('jockeys', 'trainers', 'jockeys_extra', 'trainers_extra')):
        for key, value in _load_live_strike_rate_lookups(db_session).items():
            if not strike_rate_data.get(key):
                strike_rate_data[key] = value
    jockey_sr  = strike_rate_data.get('jockeys', {})
    trainer_sr = strike_rate_data.get('trainers', {})
    jockey_extra  = strike_rate_data.get('jockeys_extra', {})
    trainer_extra = strike_rate_data.get('trainers_extra', {})

    rail_position = getattr(meeting, 'rail_position', None)
    sire_rates, dam_rates = _load_breeding_win_rates(db_session)
    form_scores = _load_form_scores(db_session)
    past_run_lookup = past_run_features_for_meeting(getattr(meeting, 'csv_data', None))
    track_bias_stats = _load_track_bias_stats(db_session, getattr(meeting, 'date', None))
    try:
        pf_form_races, pf_form_conditions, pf_form_captured_at = load_pf_form_snapshot(db_session, meeting_id)
    except Exception as e:
        log.info("No saved PF form feed for meeting %s (pf form features stay NaN): %s", meeting_id, e)
        _rollback_after_failed_query(db_session, 'pf form snapshot')
        pf_form_races, pf_form_conditions, pf_form_captured_at = None, None, None

    all_scores   = {}   # horse_id -> ml_score
    by_race      = {}   # race_id  -> {horse_id: ml_score}
    probabilities_by_race = {}   # race_id -> {horse_id: race win probability}

    races = db_session.query(Race).filter_by(meeting_id=meeting_id).all()

    pf_ratings_lookup, pf_speedmaps_lookup, pf_race_ids = _load_pf_race_lookups_for_meeting(races)
    if getattr(model, '_form_analyst_pf_lookup_version', 1) < PF_LOOKUP_VERSION:
        # Models trained before a race-id fix learned pf_* from mismatched
        # rows (v1: csv 'race id'; v2: every race keyed to race 1's raceId).
        # Serve them blanks (median) rather than inputs they never saw.
        log.info("ML_PF_LOOKUP_LEGACY meeting=%s: model predates the pf race-id fix; "
                 "pf_* features left blank as before.", meeting_id)
        pf_race_ids = {}
    # The live market's own opinion of this meeting, captured by odds_ingest.py.
    # Read once for the whole meeting rather than per race: one query beats one
    # per race, and a meeting with no snapshots at all should cost one round
    # trip to discover.
    live_odds = _load_latest_live_odds_for_meeting(races, db_session)
    blend_alpha = model_market_alpha(model)
    log.info(
        "ML_PREDICTION_LIVE_LOOKUPS meeting=%s rail_position=%s pf_ratings_entries=%s "
        "pf_speedmap_entries=%s jockey_sr_loaded=%s trainer_sr_loaded=%s "
        "jockey_extras=%s trainer_extras=%s sire_rates=%s dam_rates=%s form_scores=%s past_runs=%s "
        "live_odds_runners=%s",
        meeting_id, rail_position, len(pf_ratings_lookup), len(pf_speedmaps_lookup),
        bool(jockey_sr), bool(trainer_sr), len(jockey_extra), len(trainer_extra),
        len(sire_rates), len(dam_rates), len(form_scores), len(past_run_lookup), len(live_odds),
    )
    log.info(
        "ML_LIVE_MARKET_BLEND_CONFIG meeting=%s weights=%s blending=%s "
        "(no blend means this champion won validation without the market)",
        meeting_id, blend_weights(blend_alpha), blend_weights(blend_alpha) is not None,
    )

    for race in races:
        active_horses = [h for h in race.horses if not h.is_scratched]
        if not active_horses:
            continue

        # Same rule as training: the saved form feed only counts for a race it
        # was captured before.
        pf_form_lookup = {}
        if pf_form_races and snapshot_usable(pf_form_captured_at, getattr(race, 'start_time_utc', None)):
            race_no = str(race.race_number)
            pf_form_lookup = {
                (race_no, tab): feats
                for tab, feats in pf_meeting_features(
                    pf_form_races, pf_form_conditions, getattr(meeting, 'date', None), race_no).items()
            }

        weights = []
        for h in active_horses:
            cd = h.csv_data or {}
            try:
                w = float(cd.get('horse weight', 0) or 0)
                if 49 <= w <= 65:
                    weights.append(w)
            except Exception:
                pass
        race_avg_weight = sum(weights) / len(weights) if weights else 55.0

        feature_rows = []
        horse_ids    = []

        for horse in active_horses:
            cd = horse.csv_data or {}
            try:
                feats = extract_features(
                    cd, race.track_condition, jockey_sr, trainer_sr,
                    rail_position=rail_position,
                    pf_ratings_lookup=pf_ratings_lookup,
                    pf_speedmaps_lookup=pf_speedmaps_lookup,
                    pf_race_id=pf_race_ids.get(race.id),
                    jockey_extra_lookup=jockey_extra,
                    trainer_extra_lookup=trainer_extra,
                    sire_rates=sire_rates,
                    dam_rates=dam_rates,
                    # horses.horse_name is the column backtest.build_training_set
                    # normalises for this feature, so the same source is used here.
                    opponent_quality_form=form_scores.get(
                        normalize_name(str(horse.horse_name or ''))
                    ),
                    past_run_lookup=past_run_lookup,
                    pf_form_lookup=pf_form_lookup,
                )

                feats.update(track_bias_stats.features(*runner_inputs(cd)))

                curr_w = feats['horse_weight']
                feats['weight_vs_avg'] = (race_avg_weight - curr_w) if 49 <= curr_w <= 65 else 0.0
                prediction = getattr(horse, 'prediction', None)
                feats[AN_SCORE_KEY] = getattr(prediction, 'score', None)
                feats[AN_NOTES_KEY] = getattr(prediction, 'notes', None)
                feats[AN_POINTS_KEY] = getattr(prediction, 'points_breakdown', None)

                feature_rows.append(feats)
                horse_ids.append(horse.id)
            except Exception as ex:
                log.warning(f"Feature extraction failed for horse {horse.id}: {ex}")
                continue

        if not feature_rows:
            continue

        feature_rows = add_race_relative_features(feature_rows)
        X_raw = pd.DataFrame(feature_rows)
        offset_without_market = False
        if MARKET_OFFSET_COL in model_features:
            # A market-offset champion starts from the live market's
            # FLB-corrected probability (the starting price played that part
            # in training). With fewer than two priced runners there is no
            # book to read, so the column stays blank and every runner starts
            # level; the daily run re-scores once prices arrive.
            prices = [(live_odds.get(horse_id) or {}).get('odds') for horse_id in horse_ids]
            if sum(1 for price in prices if price) >= 2:
                market = fair_probabilities(prices)
            else:
                market = [None] * len(prices)
                offset_without_market = True
            X_raw[MARKET_OFFSET_COL] = [np.nan if m is None else float(m) for m in market]
        # Leave gaps as NaN here (no fill_value) so the median-based fill below
        # applies uniformly to columns X_raw is missing entirely *and* individual
        # null cells in columns it does have.
        X = X_raw.reindex(columns=model_features)
        _log_live_feature_audit(model, meeting_id, race, feature_rows, X_raw, X)
        X = _fill_missing_features(model, X)

        try:
            _log_prediction_feature_diagnostics(model, meeting_id, race, X_raw)
            raw_preds, prediction_method = _predict_raw_scores(model, X)
        except Exception as ex:
            log.error(f"Model prediction failed for race {race.race_number}: {ex}")
            continue

        # The model's race win probabilities: one number per runner, summing to
        # 1 across this race's active field. Everything that means "how likely
        # is this horse to win" — the ML book, value edge, Kelly stakes — is
        # read from these, never from ml_score below.
        win_probabilities, probability_source = race_win_probabilities(model, raw_preds)

        # Blend the model's opinion with the market's, if this champion won
        # validation with a blend. This is the ONLY place the live blend is
        # applied: everything downstream (the displayed book, Kelly staking,
        # value edge) reads these probabilities, so blending again anywhere
        # else would apply the market twice.
        win_probabilities, blend_diagnostics = _blend_race_with_live_market(
            win_probabilities, horse_ids, live_odds, blend_alpha,
        )
        win_probabilities = np.asarray(win_probabilities, dtype=float)
        if blend_diagnostics:
            log.info(
                "ML_LIVE_MARKET_BLEND meeting=%s race=%s weights=%s runners=%s priced=%s applied=%s",
                meeting_id, race.race_number, blend_weights(blend_alpha), len(horse_ids),
                blend_diagnostics['priced_runners'], blend_diagnostics['applied'],
            )

        # ml_score: a 0-100 ranking score for display and sorting only. The
        # min-max stretch puts the top runner at 100 and the bottom at 0, which
        # is fine for ordering a race and meaningless as a probability — which
        # is why the probabilities above are returned and stored separately.
        raw_preds = win_probabilities
        min_p = raw_preds.min()
        max_p = raw_preds.max()
        if max_p > min_p:
            normalised = ((raw_preds - min_p) / (max_p - min_p)) * 100
        else:
            normalised = np.full_like(raw_preds, 50.0)
            log.warning(
                "ML predict race %s meeting %s assigned constant 50.0 scores because raw prediction min equals max (%s)",
                race.race_number, meeting_id, min_p,
            )
        log.info(
            "ML predict race %s meeting %s method=%s probability_source=%s probability_sum=%.6f "
            "raw_min=%s raw_max=%s normalised_min=%s normalised_max=%s runners=%s",
            race.race_number,
            meeting_id,
            prediction_method,
            probability_source,
            float(win_probabilities.sum()),
            float(min_p),
            float(max_p),
            float(normalised.min()),
            float(normalised.max()),
            len(horse_ids),
        )

        race_scores = {}
        race_probabilities = {}
        for horse_id, score, probability in zip(horse_ids, normalised, win_probabilities):
            ml_score = round(float(score), 2)
            all_scores[horse_id]  = ml_score
            race_scores[horse_id] = ml_score
            # A market-offset model with no market to start from was never
            # trained for that case: its numbers rank the field but are not
            # probabilities. Store none, so nothing prices an edge or a Kelly
            # stake off them; the next pass with live prices re-scores the race.
            race_probabilities[horse_id] = None if offset_without_market else float(probability)
        if offset_without_market:
            log.info("ML_MARKET_OFFSET_NO_PRICE meeting=%s race=%s: scored for ranking only, "
                     "no win probability stored until live prices arrive", meeting_id, race.race_number)

        by_race[race.id] = race_scores
        probabilities_by_race[race.id] = race_probabilities

    if return_probabilities:
        return all_scores, by_race, probabilities_by_race
    return all_scores, by_race


# ── Live joint Kelly staking ─────────────────────────────────────────────────

KELLY_FRACTION_MULTIPLIER = float(os.environ.get('ML_KELLY_FRACTION_MULTIPLIER', '0.5'))
KELLY_MAX_TOTAL_STAKE_PCT = float(os.environ.get('ML_KELLY_MAX_TOTAL_STAKE_PCT', '0.20'))


def compute_kelly_stakes_for_race(predictions, market_alpha=None):
    """Stake recommendations for one race, as fractions of bankroll.

    predictions: iterable of dicts with 'horse_id', 'win_probability' (0-1, the
    model's fair win probability — NOT the 110%-book display probability) and
    'odds' (live decimal market price).

    market_alpha: blend weight on the model's own probability when combining it
    with the FLB-corrected market probability. None (the default) applies NO
    blend, because the probabilities reaching this function have normally been
    blended already.

    That is deliberate, and it is the one thing to get right here: the blend
    belongs at the single point where the model's probabilities are produced
    (predict_meeting), not at each place they are consumed. Blending here as
    well would apply the market twice — once inside the stored probability the
    caller read, and once more on the way in — which is not a
    stronger blend, it is a different and unvalidated one. Pass an explicit
    alpha only when handing in RAW model probabilities that have not been
    through predict_meeting.

    Returns {horse_id: stake_fraction} for the runners the joint solver backs;
    every other runner in the race gets no stake and is simply absent, and an
    empty dict means the race has no value bet at all. The same
    model_classes.solve_joint_kelly the nightly validation simulates with, so
    the displayed plan and the validated plan cannot drift apart.

    When a blend IS requested, the race's odds go through
    market_probability.fair_probabilities first: a price is only a probability
    once the overround and the favourite-longshot bias are out of it. Only the
    probability reading is corrected — the payoff odds handed to the solver
    stay the price actually offered, because that is what a winning bet is
    settled at.

    This never reorders or filters the model's own ranking — which horse is
    shown as the top pick is untouched; only the stake attached to it changes.
    """
    usable = []
    for prediction in predictions or []:
        odds = prediction.get('odds')
        probability = prediction.get('win_probability')
        if odds is None or probability is None:
            continue
        try:
            odds = float(odds)
            probability = float(probability)
        except (TypeError, ValueError):
            continue
        if odds <= 1.0:
            continue
        usable.append((prediction.get('horse_id'), probability, odds))

    if not usable:
        return {}

    if blend_weights(market_alpha) is None:
        # No blend: the probabilities go to the solver exactly as they arrive.
        # Running them through the blend at alpha=1.0 would still renormalise
        # them, and `predictions` is only the PRICED runners — a subset of the
        # field — so renormalising it to 1.0 would silently inflate every
        # probability and therefore every stake. Passing through is the honest
        # no-op.
        probs_odds = list(usable)
    else:
        # The whole priced race goes through the solve at once — Shin's
        # correction is a per-race decomposition of one book, so a runner's
        # fair probability is not defined without its rivals.
        market_probs = fair_probabilities([odds for _, _, odds in usable])
        blended = blend_probabilities(
            [probability for _, probability, _ in usable], market_probs, market_alpha,
        )
        probs_odds = [
            (horse_id, blended[i] if blended[i] is not None else probability, odds)
            for i, (horse_id, probability, odds) in enumerate(usable)
        ]
    return solve_joint_kelly(probs_odds, KELLY_FRACTION_MULTIPLIER, KELLY_MAX_TOTAL_STAKE_PCT)


# ── Value edge + Kelly stake against the stored live market ──────────────────
#
# WHY THIS LIVES HERE
# -------------------
# Both numbers need the same two inputs — the model's fair win probability for
# a runner and a live pre-race price for its race — and both were previously
# computed only inside a request handler that fetched Ladbrokes directly
# (app.py's `_apply_joint_kelly_stakes` and `evaluate_ladbrokes_best_bet_signals`).
# That direct fetch is a separate, far less reliable path than the one
# odds_ingest.py already writes to `live_odds_snapshots`, so whenever it came
# back empty both columns silently stayed NULL/0 for the whole card: the
# exceptions were caught and logged at warning level and the page rendered
# anyway.
#
# Computing them here, off `live_odds_snapshots`, puts them on the same source
# predict_meeting already blends with — the one confirmed to be flowing — and
# lets the ML scoring path persist them in the same pass that writes ml_score.


def derive_ml_fair_probabilities(scores):
    """LEGACY: each runner's share of the race's total ml_score.

    Kept only for races scored before the model's own probabilities were
    stored (predictions.ml_win_probability), where nothing better exists. It
    is NOT a win probability: ml_score is min-max stretched per race, which
    pins the bottom runner to 0 and hands its share to the leaders — a 28%
    favourite in a ten-runner field comes out near 33%, a 40% favourite in a
    five-runner field near 53%. Use race_fair_probabilities, which prefers
    the stored probabilities and only falls back to this.

    Returns a list aligned with `scores`; a non-positive or unusable score
    yields None and is left out of the denominator.
    """
    cleaned = []
    for score in scores:
        try:
            value = float(score)
        except (TypeError, ValueError):
            cleaned.append(None)
            continue
        cleaned.append(value if np.isfinite(value) and value > 0 else None)

    total = sum(value for value in cleaned if value is not None)
    if total <= 0:
        return [None] * len(cleaned)
    return [(value / total) if value is not None else None for value in cleaned]


# Where a race's fair probabilities came from. Only MODEL probabilities may
# size a stake or strike a value edge; the legacy share exists so pages showing
# races scored before this change still have something to display.
PROBABILITY_SOURCE_MODEL = 'model'
PROBABILITY_SOURCE_LEGACY = 'legacy_ml_score_share'


def _positive_probability(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if np.isfinite(value) and value > 0 else None


def race_fair_probabilities(probabilities, scores=None):
    """The model's fair win probabilities for one race's runners.

    probabilities: the stored race win probabilities
    (predictions.ml_win_probability), aligned with the runners; None for a
    runner with none (scratched, or scored before probabilities were stored).
    scores: the same runners' ml_score values, used only when NO runner has a
    stored probability.

    Returns `(fair_probabilities, source)`. With stored probabilities they are
    renormalised over the runners that have one — which is exactly how a
    conditional logit treats a late scratching: the scratched runner's share is
    spread over the field in proportion. source is PROBABILITY_SOURCE_MODEL,
    PROBABILITY_SOURCE_LEGACY when only ml_score was available, or None when
    neither was.
    """
    cleaned = [_positive_probability(value) for value in (probabilities or [])]
    total = sum(value for value in cleaned if value is not None)
    if total > 0:
        return [(value / total) if value is not None else None for value in cleaned], PROBABILITY_SOURCE_MODEL
    if scores is None:
        return [None] * len(cleaned), None
    legacy = derive_ml_fair_probabilities(scores)
    if any(value is not None for value in legacy):
        return legacy, PROBABILITY_SOURCE_LEGACY
    return legacy, None


def _market_implied_probability_pct(price):
    """Raw 100/price, in percentage points — the bookmaker's margin included."""
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    return (100.0 / price) if price > 1.0 else None


MARKET_PROBABILITY_METHOD_SHIN = 'shin_flb_corrected'
MARKET_PROBABILITY_METHOD_NORMALISED = 'normalised_underround'
MARKET_PROBABILITY_METHOD_RAW = 'raw_implied_incomplete_book'


def live_market_probabilities(prices):
    """The market's fair win probability for each of one race's ACTIVE runners.

    prices: live decimal prices aligned with the race's active (unscratched)
    runners; None where a runner has no usable price.

    Returns `(probabilities, method)` with probabilities as fractions (None
    where unpriced). When EVERY active runner is priced, the whole book goes
    through market_probability.fair_probabilities — Shin's correction, which
    takes out the bookmaker's margin and the favourite-longshot bias, the same
    reading of a price the nightly validation uses for A/E, the market blend
    and the value-edge diagnostic. That is what makes a live edge and a
    validated edge the same quantity.

    When the book is incomplete it falls back to raw 1/price, deliberately.
    Shin decomposes ONE book: run on a partial one, the missing runners' share
    is handed to the priced ones and every priced runner looks likelier than
    the market really thinks it is. Raw 1/price still carries the margin, so
    an edge measured against it is understated — the safe direction to be
    wrong in while a race is only partly priced.
    """
    prices = list(prices or [])
    raw = []
    for price in prices:
        implied_pct = _market_implied_probability_pct(price)
        raw.append(None if implied_pct is None else implied_pct / 100.0)
    if len(prices) < 2 or any(value is None for value in raw):
        return raw, MARKET_PROBABILITY_METHOD_RAW
    fair, z = fair_probabilities([float(price) for price in prices], return_z=True)
    if any(value is None for value in fair):
        return raw, MARKET_PROBABILITY_METHOD_RAW
    method = MARKET_PROBABILITY_METHOD_SHIN if z is not None else MARKET_PROBABILITY_METHOD_NORMALISED
    return [float(value) for value in fair], method


# A champion whose probabilities depend on the live price (market blend or
# market offset) can only be priced against the price it was scored with, or
# close to it: against a later price, its "edge" is just the price move.
# Daily-run passes re-score every 30 minutes, so 35 minutes keeps every pass.
MARKET_SCORE_MAX_LAG_SECONDS = float(os.environ.get('ML_MARKET_SCORE_MAX_LAG_SECONDS', '2100'))
_CHAMPION_MARKET_CACHE = {'value': None, 'at': 0.0}
_CHAMPION_MARKET_CACHE_SECONDS = 300.0


def champion_depends_on_market(db_session):
    """Does the active champion's probability depend on the live price?

    Read from the champion row's metadata (no artifact load), cached for five
    minutes. False when there is no champion or the row cannot be read.
    """
    import json as _json
    import time as _time
    from sqlalchemy import text as _text
    now = _time.time()
    if _CHAMPION_MARKET_CACHE['value'] is not None and now - _CHAMPION_MARKET_CACHE['at'] < _CHAMPION_MARKET_CACHE_SECONDS:
        return _CHAMPION_MARKET_CACHE['value']
    value = False
    try:
        row = db_session.execute(_text(
            "SELECT model_type, selection_metrics FROM backtest_best_model WHERE is_active = TRUE "
            "ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC LIMIT 1"
        )).first()
        if row is not None:
            metrics = row[1]
            if isinstance(metrics, str):
                metrics = _json.loads(metrics or '{}')
            metrics = metrics or {}
            alpha, beta = metrics.get('market_blend_alpha'), metrics.get('market_blend_beta')
            spec = (alpha, beta) if alpha is not None and beta is not None else alpha
            value = (
                'market_offset' in str(row[0] or '')
                or bool(metrics.get('market_offset'))
                or blend_weights(spec) is not None
            )
    except Exception as exc:
        log.warning("Could not read whether the champion uses the market: %s", exc)
        try:
            db_session.rollback()
        except Exception:
            pass
    _CHAMPION_MARKET_CACHE.update(value=value, at=now)
    return value


def _naive_utc(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def compute_live_market_edges_for_meeting(meeting_id, db_session, scores_by_race=None,
                                          probabilities_by_race=None):
    """Per-runner value edge and joint-Kelly stake for every race in a meeting.

    Reads the live market from `live_odds_snapshots` (what odds_ingest.py
    writes) rather than fetching a bookmaker directly, so this works wherever
    the ingest cron reaches — which is the only place a live price is known to
    exist for this deployment.

    `probabilities_by_race` is predict_meeting's third return value (with
    return_probabilities=True): the model's own race win probabilities. Pass it
    to price what was just scored; omit it to price the probabilities already
    persisted on `predictions.ml_win_probability` (used when re-pricing a
    meeting that was scored earlier). `scores_by_race` is accepted for callers
    that still pass it, and is only used to report — never to price — a race
    scored before probabilities were stored.

    A race with no stored model probabilities is NOT priced off ml_score: its
    priced runners still get rows, with no edge and a zero stake, so a stake
    left over from an earlier (wrong) pricing is cleared rather than kept.
    Re-scoring the meeting gives it real probabilities.

    Returns `(edges, diagnostics)`.

    `edges` is {horse_id: {...}} covering every runner with a live price, with:
        ml_fair_probability_pct   model's fair win probability, percentage points
        market_implied_probability_pct  the market's fair probability, in points:
                                  Shin-corrected when every active runner is
                                  priced, raw 100/price otherwise (see
                                  live_market_probabilities)
        market_probability_method which of those two it is
        value_edge_pct            the first minus the second, in points; the
                                  number the Best Bets threshold and the ML Data
                                  buckets are both defined on
        market_price              the live decimal price the edge was struck at
        kelly_stake_pct           fraction of bankroll the joint solver allocates,
                                  0.0 for a priced runner it declines to back
        captured_at               when that price was observed

    Runners with no live price are absent — that is the normal state for a
    meeting the poller has not reached, or one being re-scored days later, and
    it must stay distinguishable from "priced, and worth nothing".

    Raises nothing of its own: a race that cannot be priced is skipped and
    counted in `diagnostics`, so a single bad race cannot cost the rest of the
    card its numbers.
    """
    from models import Race

    races = db_session.query(Race).filter_by(meeting_id=meeting_id).all()
    diagnostics = {
        'races': len(races),
        'races_priced': 0,
        'runners_priced': 0,
        'runners_with_edge': 0,
        'runners_backed': 0,
        'races_failed': 0,
        'races_without_model_probabilities': 0,
        'races_market_shin_corrected': 0,
        'races_scored_too_long_before_price': 0,
    }
    if not races:
        return {}, diagnostics
    # Only stored probabilities can be stale: ones passed in were just scored.
    check_score_age = probabilities_by_race is None and champion_depends_on_market(db_session)

    live_odds = _load_latest_live_odds_for_meeting(races, db_session)
    if not live_odds:
        log.warning(
            "ML_VALUE_EDGE_NO_LIVE_MARKET meeting=%s — no fresh rows in live_odds_snapshots for "
            "any race in this meeting, so value_edge_pct and kelly_stake_pct cannot be computed. "
            "Is odds_ingest.py running against this database, and is this meeting still pre-race?",
            meeting_id,
        )
        return {}, diagnostics

    # Runners the market has but our card does not (first starters). They are
    # part of the book, and their share comes off our own runners' chances.
    unrated_by_race = first_starters.for_races(db_session, [race.id for race in races])

    edges = {}
    for race in races:
        try:
            active = [horse for horse in race.horses if not horse.is_scratched]
            if not active:
                continue

            race_probabilities = (probabilities_by_race or {}).get(race.id) or {}
            race_scores = (scores_by_race or {}).get(race.id) or {}
            horse_ids = []
            probabilities = []
            scores = []
            for horse in active:
                prediction = getattr(horse, 'prediction', None)
                probability = race_probabilities.get(horse.id)
                if probability is None and not race_probabilities:
                    probability = getattr(prediction, 'ml_win_probability', None) if prediction else None
                score = race_scores.get(horse.id)
                if score is None:
                    score = getattr(prediction, 'ml_score', None) if prediction else None
                horse_ids.append(horse.id)
                probabilities.append(probability)
                scores.append(score)

            fair_probabilities_list, probability_source = race_fair_probabilities(probabilities, scores)
            if probability_source != PROBABILITY_SOURCE_MODEL:
                if probability_source == PROBABILITY_SOURCE_LEGACY:
                    diagnostics['races_without_model_probabilities'] += 1
                    log.warning(
                        "ML_VALUE_EDGE_NO_MODEL_PROBABILITIES meeting=%s race=%s — scored before win "
                        "probabilities were stored, so no edge or stake is quoted (ml_score is a display "
                        "ranking, not a probability). Re-score the meeting to price it.",
                        meeting_id, getattr(race, 'race_number', None),
                    )
                fair_probabilities_list = [None] * len(horse_ids)

            if check_score_age and probability_source == PROBABILITY_SOURCE_MODEL:
                scored = [_naive_utc(getattr(getattr(h, 'prediction', None), 'ml_scored_at', None)) for h in active]
                seen = [_naive_utc((live_odds.get(h) or {}).get('captured_at')) for h in horse_ids]
                scored = [t for t in scored if t is not None]
                seen = [t for t in seen if t is not None]
                lag = (max(seen) - min(scored)).total_seconds() if scored and seen else None
                if lag is None or lag > MARKET_SCORE_MAX_LAG_SECONDS:
                    # The champion's probability already contains the price it
                    # was scored with; against a much later price the "edge" is
                    # just the market's move. Price nothing until re-scored.
                    diagnostics['races_scored_too_long_before_price'] += 1
                    log.info(
                        "ML_VALUE_EDGE_STALE_SCORE meeting=%s race=%s lag_seconds=%s max=%s — "
                        "market-dependent champion, so no edge or stake until the race is re-scored",
                        meeting_id, getattr(race, 'race_number', None),
                        None if lag is None else round(lag), MARKET_SCORE_MAX_LAG_SECONDS,
                    )
                    fair_probabilities_list = [None] * len(horse_ids)

            prices = [(live_odds.get(horse_id) or {}).get('odds') for horse_id in horse_ids]
            unrated = unrated_by_race.get(race.id, [])
            market_list, market_method = live_market_probabilities(
                prices + [runner['price'] for runner in unrated])
            keep = 1.0 - first_starters.share(unrated)
            fair_probabilities_list = [
                None if value is None else value * keep for value in fair_probabilities_list]

            priced = []
            for horse_id, fair_probability, price, market_probability in zip(
                horse_ids, fair_probabilities_list, prices, market_list,
            ):
                if market_probability is None:
                    continue
                priced.append((horse_id, fair_probability, float(price), market_probability * 100.0))

            if not priced:
                continue
            diagnostics['races_priced'] += 1
            diagnostics['runners_priced'] += len(priced)
            if market_method == MARKET_PROBABILITY_METHOD_SHIN:
                diagnostics['races_market_shin_corrected'] += 1

            # Only runners the model can quote a probability for can be staked;
            # an unquotable runner still gets its row so a stake left over from
            # an earlier price cannot linger on it.
            stakes = compute_kelly_stakes_for_race([
                {'horse_id': horse_id, 'win_probability': fair_probability, 'odds': price}
                for horse_id, fair_probability, price, _ in priced
                if fair_probability is not None
            ])

            for horse_id, fair_probability, price, implied_pct in priced:
                fair_pct = round(fair_probability * 100.0, 2) if fair_probability is not None else None
                value_edge_pct = (
                    round(fair_pct - implied_pct, 2) if fair_pct is not None else None
                )
                stake = float(stakes.get(horse_id, 0.0))
                if value_edge_pct is not None:
                    diagnostics['runners_with_edge'] += 1
                if stake > 0:
                    diagnostics['runners_backed'] += 1
                edges[horse_id] = {
                    'ml_fair_probability_pct': fair_pct,
                    'market_implied_probability_pct': round(implied_pct, 2),
                    'market_probability_method': market_method,
                    'value_edge_pct': value_edge_pct,
                    'market_price': price,
                    'kelly_stake_pct': stake,
                    'captured_at': (live_odds.get(horse_id) or {}).get('captured_at'),
                }
        except Exception:
            # One unpriceable race must not cost the rest of the card its
            # numbers, but it is never swallowed silently: the stack trace goes
            # to the log and the count comes back to the caller, which reports
            # it to whoever pressed the button.
            diagnostics['races_failed'] += 1
            log.exception(
                "ML_VALUE_EDGE_RACE_FAILED meeting=%s race=%s — this race has no value edge or "
                "Kelly stake; the rest of the meeting is unaffected.",
                meeting_id, getattr(race, 'race_number', None),
            )

    log.info(
        "ML_VALUE_EDGE_COMPUTED meeting=%s races=%s races_priced=%s runners_priced=%s "
        "runners_with_edge=%s runners_backed=%s races_failed=%s "
        "races_without_model_probabilities=%s races_market_shin_corrected=%s",
        meeting_id, diagnostics['races'], diagnostics['races_priced'],
        diagnostics['runners_priced'], diagnostics['runners_with_edge'],
        diagnostics['runners_backed'], diagnostics['races_failed'],
        diagnostics['races_without_model_probabilities'], diagnostics['races_market_shin_corrected'],
    )
    return edges, diagnostics


def persist_live_market_edges(edges, db_session):
    """Write computed value edges and Kelly stakes onto their `predictions` rows.

    Returns the number of prediction rows updated. Adds nothing to the session
    and does NOT commit — the caller owns the transaction, because this runs
    inside the same unit of work that persists ml_score and the two must land
    together or not at all.

    Every priced runner is written, including a zero stake and a negative edge:
    "the model rates this one below the market" is a real answer the ML Data
    buckets need, and a runner whose price has since shortened must lose the
    stake it had at the old price rather than keep it.

    The edge snapshot is refreshed on every run rather than captured once. What
    made capture-once necessary on the Best Bets path — a direct bookmaker fetch
    that could return a post-race price — does not apply here: a snapshot only
    reaches this function after `_load_latest_live_odds_for_meeting` has dropped
    anything older than LIVE_ODDS_MAX_AGE_SECONDS, and odds_ingest.py stops
    polling a race shortly after its scheduled jump, so what is stored is a
    pre-race price by construction. Refreshing means the numbers reflect the
    market as it stands when the button is pressed, which is the whole point of
    pressing it.
    """
    from models import Prediction

    if not edges:
        return 0

    horse_ids = list(edges)
    updated = 0
    captured_at = datetime.utcnow()
    for prediction in db_session.query(Prediction).filter(Prediction.horse_id.in_(horse_ids)).all():
        fields = edges.get(prediction.horse_id)
        if not fields:
            continue
        prediction.kelly_stake_pct = fields['kelly_stake_pct']
        if fields['value_edge_pct'] is not None:
            prediction.value_edge_pct = fields['value_edge_pct']
            prediction.value_edge_ml_win_prob_pct = fields['ml_fair_probability_pct']
            prediction.value_edge_price = fields['market_price']
            # When the PRICE was seen, not when it was written: a re-price just
            # after the jump can still read a pre-race price (up to
            # LIVE_ODDS_MAX_AGE_SECONDS old), and stamping it "now" would make a
            # pre-race edge look post-race to every tracker that checks.
            price_seen_at = fields.get('captured_at')
            if isinstance(price_seen_at, datetime):
                if price_seen_at.tzinfo is not None:
                    price_seen_at = price_seen_at.astimezone(timezone.utc).replace(tzinfo=None)
                prediction.value_edge_captured_at = price_seen_at
            else:
                prediction.value_edge_captured_at = captured_at
        updated += 1

    log.info(
        "ML_VALUE_EDGE_PERSISTED predictions_updated=%s runners_priced=%s",
        updated, len(horse_ids),
    )
    return updated
