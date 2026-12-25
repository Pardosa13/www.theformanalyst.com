# Updated 2025-11-26 to fix deployment
import os
import json
from scoring_versions import group_by_formula_version, scores_comparable
from book_quality import race_book_quality
import re
import subprocess
import csv
import io
import math
from flask import Flask, render_template, redirect, url_for, request, flash, jsonify, session, abort
from flask_login import LoginManager, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date
import requests
import tweepy
from anthropic import Anthropic
from flask_limiter import Limiter
from security import (
    init_security, rate_limit_key, default_rate_limit, login_username_key,
    log_security_event, session_fingerprint, client_ip,
)
from sqlalchemy import text, bindparam, func, or_, inspect as sa_inspect
from sqlalchemy.orm import defer
import uuid

from models import db, User, Meeting, Race, Horse, Prediction, Result, ChatMessage, Component, StrikeRate, Bet, Invite
import invites
from puntingform_service import PuntingFormService
from scratchings import compute_is_scratched_final, extract_debug_scratch_fields, resolve_official_scratched_set
from ladbrokes import match_race_uuid, match_race_info, fetch_race_odds, build_next_to_go_races, MELBOURNE_TZ, ODDS_CACHE_TTL
from afl_routes import register_afl_routes, afl_nightly_sync
from mma_routes import register_mma_routes
from race_animation_routes import register_race_animation_routes
from ml_shadow_routes import register_ml_shadow_routes
from pattern_routes import register_pattern_routes
from oracle_routes import register_oracle_routes
import place_bet
import best_bet_rules
import first_starters
from runner_names import clean_name
from bet_tracker import register_bet_tracker_routes
from budget_tracker import register_budget_tracker_routes, is_budget_tracker_allowed, is_julz
import analyzer_points
from notes_parsing import (
    normalize_component_key, component_display_name_for_key,
    parse_notes_components,
)

_PFAI_SCORE_RE = re.compile(r'PFAI Score:\s*([\d.]+)', re.IGNORECASE)

def parse_pfai_score_from_horse(horse, prediction=None):
    """Return the stored PFAI score for a horse, preferring CSV/API data over notes."""
    csv_data = getattr(horse, 'csv_data', None) or {}
    if isinstance(csv_data, dict):
        raw_pfai = csv_data.get('pfaiScore') or csv_data.get('PFAI Score') or csv_data.get('pfai_score')
        try:
            if raw_pfai not in (None, ''):
                return float(raw_pfai)
        except (TypeError, ValueError):
            pass

    notes = getattr(prediction, 'notes', None) if prediction else None
    if notes:
        match = _PFAI_SCORE_RE.search(notes)
        if match:
            try:
                return float(match.group(1))
            except (TypeError, ValueError):
                return None
    return None

def top_signal_horse_ids(horses):
    """Return race top-pick horse ids for analyzer, PFAI and ML signals."""
    active_horses = [horse for horse in horses if not getattr(horse, 'is_scratched', False) and getattr(horse, 'prediction', None)]
    analyzer_top = max(active_horses, key=lambda horse: horse.prediction.score or 0, default=None)

    pfai_candidates = []
    ml_candidates = []
    for horse in active_horses:
        pfai_score = parse_pfai_score_from_horse(horse, horse.prediction)
        if pfai_score is not None:
            pfai_candidates.append((pfai_score, horse))
        if horse.prediction.ml_score is not None:
            ml_candidates.append((horse.prediction.ml_score, horse))

    pfai_top = max(pfai_candidates, key=lambda item: item[0], default=(None, None))[1]
    ml_top = max(ml_candidates, key=lambda item: item[0], default=(None, None))[1]

    return {
        'analyzer': analyzer_top.id if analyzer_top else None,
        'pfai': pfai_top.id if pfai_top else None,
        'ml': ml_top.id if ml_top else None,
    }

def signals_all_agree_top(horse_id, signal_top_ids):
    """True when Analyzer, PFAI and ML all have top picks and select this horse."""
    top_ids = [signal_top_ids.get('analyzer'), signal_top_ids.get('pfai'), signal_top_ids.get('ml')]
    return all(top_id is not None for top_id in top_ids) and len(set(top_ids)) == 1 and top_ids[0] == horse_id

MAIDEN_RACE_CLASS_RE = re.compile(r'Maiden|Mdn', re.IGNORECASE)


def is_maiden_race(race_class):
    """Maiden = race class contains "Maiden" or "Mdn" (case-insensitive)."""
    return bool(MAIDEN_RACE_CLASS_RE.search(race_class or ''))


def merge_best_bet_tracking(prediction, routes, edge_badges):
    """Record which routes qualified this Best Bet and which badges it had.

    Values only ever grow (like ladbrokes_signal_mask), so a route seen
    pre-race is kept after the market closes.
    """
    old_routes = {r for r in (prediction.best_bet_routes or '').split(',') if r}
    new_routes = old_routes | set(routes)
    try:
        old_badges = json.loads(prediction.best_bet_badges or '{}')
    except (TypeError, ValueError):
        old_badges = {}
    new_badges = {label: list(signals) for label, signals in old_badges.items()}
    for label, signals in edge_badges.items():
        merged = new_badges.setdefault(label, [])
        merged.extend(s for s in signals if s not in merged)
    if new_routes != old_routes:
        prediction.best_bet_routes = ','.join(sorted(new_routes))
    if new_badges != old_badges:
        prediction.best_bet_badges = json.dumps(new_badges, ensure_ascii=False)
    if not prediction.best_bet_qualified_at:
        prediction.best_bet_qualified_at = datetime.utcnow()


def best_bet_routes_for_horse(horse, race=None, signal_top_ids=None, components=None):
    """Routes a runner can be given without the live market: none.

    From 15 Nov 2026 the Best Bets rules (best_bet_rules.RULES) are about the
    favourite, so they need live Ladbrokes prices. The Best Bets page works
    them out and records them when it is opened before the jump. The place
    rules (place_bet.RULES) no longer make Best Bets; their record stays on
    the ML Data page. Returns (routes, edge_badges, signal_agreement) for
    older callers; all three are always empty now.
    """
    return [], {}, False


def drop_stale_best_bet_routes(race):
    """Take Best Bets picks off runners the ML no longer backs (best_bet_rules.stale_rule_keys).

    Run on races still to run after each ML rescore, and once on settled
    races whose ML score was written before the start, so every pick counted
    fits the ML's last pre-race score. Returns how many runners lost a pick.
    The caller commits.
    """
    signals, _has_ratings = best_bet_rules.race_signals(race)
    dropped = 0
    for horse in race.horses:
        prediction = getattr(horse, 'prediction', None)
        if not prediction or not prediction.best_bet_routes:
            continue
        stale = best_bet_rules.stale_rule_keys(prediction.best_bet_routes, signals.get(horse.id))
        if stale:
            keep = [r for r in prediction.best_bet_routes.split(',') if r and r not in stale]
            prediction.best_bet_routes = ','.join(keep) or None
            if not keep and not prediction.best_bet_flagged_at:
                # betfair_check counts any runner with a qualified time as a bet.
                prediction.best_bet_qualified_at = None
            dropped += 1
    return dropped


BEST_BETS_RULES_FROM = datetime(2026, 11, 15)


def drop_stale_settled_best_bet_routes():
    """drop_stale_best_bet_routes for started races that hold a pick, from 15 Nov 2026.

    Only races where every runner's ML score was written before the start:
    then the saved score is the ML's last pre-race view. Safe to run often:
    a race already cleaned has nothing left to drop. Returns runners changed.
    The caller commits.
    """
    keys = [rule.key for rule in best_bet_rules.ALL_RULES]
    now = datetime.utcnow()
    race_ids = {row[0] for row in db.session.query(Horse.race_id).join(
        Prediction, Prediction.horse_id == Horse.id).join(Race, Race.id == Horse.race_id).filter(
        Race.start_time_utc >= BEST_BETS_RULES_FROM,
        or_(*[Prediction.best_bet_routes.like(f'%{key}%') for key in keys])).distinct()}
    dropped = 0
    for race in Race.query.filter(Race.id.in_(race_ids)).all() if race_ids else []:
        if race.start_time_utc > now:
            continue
        scored = [h.prediction.ml_scored_at for h in race.horses
                  if getattr(h, 'prediction', None) and h.prediction.ml_score is not None]
        if not scored or any(t is None or t >= race.start_time_utc for t in scored):
            continue
        dropped += drop_stale_best_bet_routes(race)
    return dropped


def record_best_bet_routes(races):
    """Save the Best Bets routes of every qualifying runner in `races`.

    Callers pass only races still to run, so every route saved is a pre-race
    one. Picks the ML no longer backs are dropped first. Returns how many
    runners qualified. The caller commits.
    """
    recorded = 0
    for race in races:
        drop_stale_best_bet_routes(race)
        for horse in race.horses:
            if getattr(horse, 'is_scratched', False) or not getattr(horse, 'prediction', None):
                continue
            routes, edge_badges, _agreement = best_bet_routes_for_horse(horse, race)
            if routes:
                merge_best_bet_tracking(horse.prediction, routes, edge_badges)
                recorded += 1
    return recorded

BEST_BETS_LADBROKES_STALE_SECONDS = max(90, ODDS_CACHE_TTL * 3)
LADBROKES_CLOSED_MARKET_STATUSES = {"closed", "final", "finalised", "abandoned", "resulted", "interim", "live", "jumped", "error"}
LADBROKES_UNAVAILABLE_RUNNER_STATUSES = {"scratched", "closed", "inactive", "unavailable", "late scratching"}

# Minimum edge (model fair win probability minus the market-implied probability
# from the live Ladbrokes price, in percentage points) required for a horse to
# qualify as an "ML Value Edge" bet. 8.0pp matches the 0.08 threshold that
# backtest.py's VALUE_EDGE_THRESHOLDS diagnostic found to be the strongest-
# performing cutoff. Single source of truth for the pre-race tracking capture
# and the ML Data page.
VALUE_EDGE_MIN_THRESHOLD_PCT = 8.0

# The edge the ML Data page marks as the bettable band in its edge buckets.
VALUE_EDGE_PROMOTE_TO_NORMAL_THRESHOLD_PCT = 10.0


def _coerce_price(value):
    try:
        price = float(value)
        return price if price > 0 else None
    except (TypeError, ValueError):
        return None


def _runners_to_match(horses):
    """Our runners as runner_names.FieldMatcher wants them: name and TAB number."""
    return [{'name': h.horse_name, 'tab': best_bet_rules._tab(h)} for h in horses or []]


def _rank_active_ladbrokes_market(odds_payload, internal_horses):
    """Match live Ladbrokes runners to internal horses and rank active fixed-win prices."""
    diagnostics = []
    status = str((odds_payload or {}).get('status') or '').strip().lower()
    if status in LADBROKES_CLOSED_MARKET_STATUSES:
        return {}, {'available': False, 'reason': 'closed-market', 'status': status}
    age = odds_payload.get('age_seconds') if isinstance(odds_payload, dict) else None
    if age is not None and age > BEST_BETS_LADBROKES_STALE_SECONDS:
        return {}, {'available': False, 'reason': 'stale-odds', 'status': status}

    by_norm = {normalize_runner_name(h.horse_name): h for h in internal_horses if normalize_runner_name(h.horse_name)}
    # Active runners our card does not have (first starters). They cannot be a
    # pick, but one of them can be the real favourite.
    unrated = first_starters.unrated_from_payload(odds_payload, _runners_to_match(internal_horses))
    matched = {}
    active_prices = [(r['price'], None) for r in unrated if r['price'] is not None]
    for name_norm, runner in ((odds_payload or {}).get('odds') or {}).items():
        horse = by_norm.get(name_norm)
        if not horse:
            diagnostics.append(f"Unmatched Ladbrokes runner: {runner.get('name') or name_norm}")
            continue
        price = _coerce_price(runner.get('win'))
        unavailable = (
            bool(runner.get('is_scratched'))
            or runner.get('is_available') is False
            or str(runner.get('status') or '').strip().lower() in LADBROKES_UNAVAILABLE_RUNNER_STATUSES
        )
        matched[horse.id] = {'runner': runner, 'price': price, 'unavailable': unavailable}
        if not getattr(horse, 'is_scratched', False) and not unavailable and price is not None:
            active_prices.append((price, horse.id))

    if not any(hid is not None for _price, hid in active_prices):
        return matched, {'available': False, 'reason': 'odds-unavailable', 'diagnostics': diagnostics, 'status': status}
    min_price = min(price for price, _ in active_prices)
    sorted_prices = sorted(set(price for price, _ in active_prices))
    rank_by_price = {price: idx + 1 for idx, price in enumerate(sorted_prices)}
    fav_ids = {hid for price, hid in active_prices if price == min_price}
    for price, hid in active_prices:
        if hid is None:
            continue
        matched[hid].update({
            'market_rank': rank_by_price[price],
            'is_favourite': price == min_price,
            'is_joint_favourite': price == min_price and len(fav_ids) > 1,
        })
    return matched, {'available': True, 'diagnostics': diagnostics, 'unrated': unrated,
                     'fetched_at': (odds_payload or {}).get('fetched_at')}


def evaluate_ladbrokes_best_bet_signals(race, meeting, odds_payload, race_match_info=None):
    """Return per-horse live Ladbrokes Best Bets fields; never uses post-race starting prices."""
    horses = list(getattr(race, 'horses', []) or [])
    active_with_pred = [h for h in horses if not getattr(h, 'is_scratched', False) and getattr(h, 'prediction', None)]
    analyzer_ranked = sorted(active_with_pred, key=lambda h: (h.prediction.score or 0), reverse=True)
    pfai_ranked = sorted([h for h in active_with_pred if parse_pfai_score_from_horse(h, h.prediction) is not None], key=lambda h: parse_pfai_score_from_horse(h, h.prediction), reverse=True)
    ml_ranked = sorted([h for h in active_with_pred if h.prediction.ml_score is not None], key=lambda h: h.prediction.ml_score, reverse=True)
    analyzer_rank = {h.id: i + 1 for i, h in enumerate(analyzer_ranked)}
    pfai_rank = {h.id: i + 1 for i, h in enumerate(pfai_ranked)}
    ml_rank = {h.id: i + 1 for i, h in enumerate(ml_ranked)}
    ml_gap = (ml_ranked[0].prediction.ml_score - ml_ranked[1].prediction.ml_score) if len(ml_ranked) > 1 else None
    market, market_state = _rank_active_ladbrokes_market(odds_payload, horses)
    # Market context only. The favourite badges (Sweet Spot, Full Model +
    # Market Consensus, 20 Gap, Elite) were removed on 16 Oct 2026: over all
    # history they lost 7-12%, no better than backing every favourite (-10%).
    out = {}
    for h in horses:
        m = market.get(h.id, {})
        out[h.id]={
            'ladbrokes_fixed_win_price': m.get('price'), 'ladbrokes_market_rank': m.get('market_rank'),
            'is_ladbrokes_favourite': bool(m.get('is_favourite')), 'is_joint_ladbrokes_favourite': bool(m.get('is_joint_favourite')),
            'ladbrokes_odds_updated_at': market_state.get('fetched_at') or (odds_payload or {}).get('fetched_at'),
            'analyzer_rank': analyzer_rank.get(h.id), 'pfai_rank': pfai_rank.get(h.id), 'ml_rank': ml_rank.get(h.id),
            'ml_score': h.prediction.ml_score if getattr(h, 'prediction', None) else None, 'ml_score_gap': ml_gap if ml_rank.get(h.id)==1 else None,
            'best_bet_reasons': [market_state.get('reason')] if not market_state.get('available') else [],
            'best_bet_badges': [],
        }
    return out

import logging
import statistics
import sys

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# ===== CSV HELPER FUNCTIONS FOR API SECTIONAL INJECTION =====
def parseCSV(csv_string):
    """Parse CSV string into list of dicts.

    Uses the csv module so quoted fields (a comma in a gear note, a comment or
    a name) stay in one column. The old split-on-every-comma version silently
    dropped any such row, and with it the runner.
    """
    import csv as _csv
    import io as _io
    text_value = (csv_string or '').strip()
    if not text_value:
        return []
    reader = _csv.reader(_io.StringIO(text_value))
    try:
        headers = [h.strip() for h in next(reader)]
    except StopIteration:
        return []
    rows = []
    for values in reader:
        if len(values) == len(headers):
            rows.append({h: v.strip() for h, v in zip(headers, values)})
    return rows

def rebuildCSV(rows):
    """Rebuild CSV string from list of dicts.

    Fields are quoted when they contain a comma or quote, and line breaks
    inside a field become spaces, so analyzer.js (one record per line) reads
    every row back.
    """
    import csv as _csv
    import io as _io
    if not rows:
        return ""
    headers = list(rows[0].keys())
    out = _io.StringIO()
    writer = _csv.writer(out, lineterminator='\n')
    writer.writerow(headers)
    for row in rows:
        writer.writerow([str(row.get(h, '') if row.get(h) is not None else '').replace('\r', ' ').replace('\n', ' ')
                         for h in headers])
    return out.getvalue().rstrip('\n')
# ===== END CSV HELPERS =====

app = Flask(__name__)

# Initialize Claude API client
client = Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))

# HTTPS redirect, security headers, real visitor IP behind Railway's proxy,
# request size caps and SECURITY| logging. See security.py.
init_security(app)

# Initialize rate limiter
# RATELIMIT_STORAGE_URI (e.g. a Redis URL) shares counts across gunicorn
# workers; the in-memory default gives each worker its own count.
# Members are counted per account, everyone else per IP address. Static files
# (icons, scripts) do not count.
limiter = Limiter(
    app=app,
    key_func=rate_limit_key,
    default_limits=[default_rate_limit],
    default_limits_exempt_when=lambda: request.endpoint == 'static',
    storage_uri=os.environ.get('RATELIMIT_STORAGE_URI', 'memory://'),
    swallow_errors=True,
)

# Checked against when a login names an unknown user, so a wrong username
# takes as long as a wrong password.
_DUMMY_PASSWORD_HASH = generate_password_hash(uuid.uuid4().hex)

# New and reset passwords must be at least this long.
MIN_PASSWORD_LENGTH = 10

# Configuration
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///formanalyst.db')

# A guessable secret key lets anyone forge a login cookie, so there is no
# public fallback. If SECRET_KEY is missing, derive one from DATABASE_URL:
# it is private (it holds the database password), and every worker and
# restart sees the same value, so logins keep working. The site must never
# fail to start over this; set SECRET_KEY in Railway to silence the warning.
_secret_key = os.environ.get('SECRET_KEY')
if not _secret_key:
    import hashlib as _hashlib
    _db_url = os.environ.get('DATABASE_URL')
    if _db_url:
        _secret_key = _hashlib.sha256(('flask-secret-key:' + _db_url).encode()).hexdigest()
        print('⚠ SECRET_KEY not set - using a key derived from DATABASE_URL. Set SECRET_KEY in Railway.')
    else:
        import secrets as _secrets
        _secret_key = _secrets.token_hex(32)
        print('⚠ SECRET_KEY not set - using a random key (sessions reset on restart)')
app.secret_key = _secret_key

_https_only = os.environ.get('SESSION_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes') or bool(os.environ.get('RAILWAY_ENVIRONMENT'))
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=_https_only,
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE='Lax',
    REMEMBER_COOKIE_SECURE=_https_only,
)


_UNSAFE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}


@app.before_request
def reject_cross_site_writes():
    """Block forged cross-site form posts and fetches.

    Browsers send Origin (or at least Referer) on every POST. If either names
    a different host than this site, another page is submitting on behalf of
    a logged-in user, so refuse it. Requests carrying neither header (scripts,
    the test client) are not browser-forged and pass through.
    """
    if request.method not in _UNSAFE_METHODS:
        return None
    from urllib.parse import urlparse
    source = request.headers.get('Origin') or request.headers.get('Referer')
    if not source:
        return None
    if source == 'null' or urlparse(source).netloc != request.host:
        return jsonify({'success': False, 'error': 'Cross-site request blocked'}), 403
    return None
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False


# Database connection pooling to reduce memory. SQLite (local dev, tests)
# uses its own pool that rejects these sizing options.
if not app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_size': int(os.environ.get('SQLALCHEMY_POOL_SIZE', 5)),
        'max_overflow': int(os.environ.get('SQLALCHEMY_MAX_OVERFLOW', 2)),
        'pool_recycle': 3600,
        'pool_pre_ping': True
    }

# Fix for postgres:// vs postgresql:// (Railway uses postgres://)
if app.config['SQLALCHEMY_DATABASE_URI'].startswith('postgres://'):
    app.config['SQLALCHEMY_DATABASE_URI'] = app.config['SQLALCHEMY_DATABASE_URI'].replace('postgres://', 'postgresql://', 1)
# Telegram Bot Configuration
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHANNEL = os.environ.get('TELEGRAM_CHANNEL', '-1003602052698')


def notify_admin_of_login(username, kind='logged in'):
    """Private Telegram message to the admin when a member logs in or signs up.

    Uses the same bot and chat as the daily_run alerts (TELEGRAM_ADMIN_CHAT_ID).
    Sent on a background thread so a slow Telegram never slows the login.
    Does nothing when the token or chat id is missing (tests, local runs).
    """
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    chat_id = os.environ.get('TELEGRAM_ADMIN_CHAT_ID')
    if not token or token.startswith('${{') or not chat_id:
        return
    when = datetime.now(MELBOURNE_TZ).strftime('%a %d %b %I:%M %p')
    text_msg = f'Form Analyst: {username} {kind} ({when})'

    def _send():
        try:
            requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                          json={'chat_id': chat_id, 'text': text_msg}, timeout=10)
        except Exception as exc:
            # The exception text can contain the URL, and the URL holds the token.
            logger.warning('Login alert to Telegram failed: %s', type(exc).__name__)

    import threading
    threading.Thread(target=_send, daemon=True).start()

# Twitter API Configuration
TWITTER_API_KEY = os.environ.get('TWITTER_API_KEY')
TWITTER_API_SECRET = os.environ.get('TWITTER_API_SECRET')
TWITTER_ACCESS_TOKEN = os.environ.get('TWITTER_ACCESS_TOKEN')
TWITTER_ACCESS_TOKEN_SECRET = os.environ.get('TWITTER_ACCESS_TOKEN_SECRET')

# Initialize Twitter client
twitter_client = None
if all([TWITTER_API_KEY, TWITTER_API_SECRET, TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_TOKEN_SECRET]):
    try:
        twitter_client = tweepy.Client(
            consumer_key=TWITTER_API_KEY,
            consumer_secret=TWITTER_API_SECRET,
            access_token=TWITTER_ACCESS_TOKEN,
            access_token_secret=TWITTER_ACCESS_TOKEN_SECRET
        )
        print("✓ Twitter client initialized successfully")
    except Exception as e:
        print(f"✗ Failed to initialize Twitter client: {e}")
        twitter_client = None

# Initialize extensions
db.init_app(app)

# Initialize PuntingForm API service
pf_service = PuntingFormService()

def _script_json(value):
    """Stored JSON text made safe to place inside a <script> block.

    `<`, `>` and `&` become \\u escapes, so text from an outside feed such
    as "</script>" cannot end the script block early.
    """
    text_value = value if isinstance(value, str) else json.dumps(value)
    if not text_value:
        return 'null'
    return (text_value.replace('<', '\\u003c').replace('>', '\\u003e')
            .replace('&', '\\u0026').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))


app.jinja_env.filters['script_json'] = _script_json

login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)

register_afl_routes(app, db)
register_mma_routes(app, db)
register_ml_shadow_routes(app, db)
register_pattern_routes(app, db)
register_oracle_routes(app)
register_bet_tracker_routes(app, db)
register_budget_tracker_routes(app, db)
register_race_animation_routes(app, db)
@login_manager.user_loader
def load_user(user_id):
    """Load the signed-in account from the login cookie.

    The cookie holds "<id>:<password fingerprint>" (User.get_id). A cookie
    from before the last password change, a cookie in the old bare-id format,
    or a deactivated account all count as logged out.
    """
    import hmac as _hmac
    raw_id, _, fingerprint = str(user_id or '').partition(':')
    try:
        uid = int(raw_id)
    except ValueError:
        return None
    user = db.session.get(User, uid)
    if not user or not user.is_active or not fingerprint:
        return None
    if not _hmac.compare_digest(fingerprint, session_fingerprint(user.password_hash)):
        return None
    return user


@login_manager.unauthorized_handler
def _login_needed():
    """Logged-out visitors: pages go to the login form, API calls get a 401."""
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'error': 'Please log in'}), 401
    return redirect(url_for('login'))

@app.context_processor
def inject_budget_tracker_context():
    return {
        'budget_tracker_allowed': is_budget_tracker_allowed(current_user),
        'julz_restricted': is_julz(current_user),
    }

@app.teardown_appcontext
def shutdown_session(exception=None):
    db.session.remove()
    import gc
    gc.collect()


# "changeme123" was the built-in admin password in Nov 2025 and can still be
# read in the public Git history.
LEAKED_DEFAULT_PASSWORDS = ('changeme123',)


def lock_leaked_default_admins(admin_password=None):
    """Close any admin account still using a password published in the code.

    Such an account is switched to ADMIN_PASSWORD when that is set, otherwise
    deactivated. To recover a deactivated account, set ADMIN_PASSWORD in
    Railway and redeploy. Returns how many accounts were changed.
    """
    changed = 0
    try:
        for user in User.query.filter_by(is_admin=True).all():
            if not any(user.check_password(p) for p in LEAKED_DEFAULT_PASSWORDS):
                continue
            if admin_password and admin_password not in LEAKED_DEFAULT_PASSWORDS:
                user.set_password(admin_password)
                user.is_active = True
                logger.warning("SECURITY|leaked-default-password|user_id=%s|action=set-to-ADMIN_PASSWORD", user.id)
            else:
                user.is_active = False
                logger.warning("SECURITY|leaked-default-password|user_id=%s|action=deactivated", user.id)
            changed += 1
        if changed:
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning("Leaked default password check skipped: %s", e)
    return changed


# Create tables and default admin user
with app.app_context():
    db.create_all()
    try:
        from ml_predict import NoActiveChampionError, active_production_model_metadata
        try:
            active_production_model_metadata(emit_log=True)
        except NoActiveChampionError as e:
            # Startup with no champion is a supported state, not a boot
            # failure: the app serves everything else and simply shows no ML
            # picks until a model earns promotion.
            logger.warning("ML_ACTIVE_PRODUCTION_MODEL_AUDIT no_active_champion=True — no ML picks will be generated: %s", e)
    except Exception as e:
        logger.warning("ML_ACTIVE_PRODUCTION_MODEL_AUDIT unavailable during startup: %s", e)
    
    # Migration: Add PuntingForm integration columns
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        meetings_columns = [col['name'] for col in inspector.get_columns('meetings')]
        
        if 'puntingform_id' not in meetings_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE meetings ADD COLUMN puntingform_id VARCHAR(255)'))
                conn.commit()
            print("✓ Added puntingform_id column to meetings table")
            
        if 'auto_imported' not in meetings_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE meetings ADD COLUMN auto_imported BOOLEAN DEFAULT FALSE'))
                conn.commit()
            print("✓ Added auto_imported column to meetings table")
            
    except Exception as e:
        print(f"PuntingForm migration check: {e}")

    # Migration: index the foreign keys that join meetings -> races -> horses ->
    # predictions. Postgres does not index foreign keys on its own. Without
    # these, deleting a raceday scanned the whole predictions table once per
    # runner and timed out. They also speed up every meeting page.
    if db.engine.dialect.name == 'postgresql':
        for index_name, table, column in (
            ('ix_races_meeting_id', 'races', 'meeting_id'),
            ('ix_horses_race_id', 'horses', 'race_id'),
            ('ix_predictions_horse_id', 'predictions', 'horse_id'),
        ):
            try:
                with db.engine.begin() as conn:
                    # Never hang startup: give up if the table is busy and retry next boot.
                    conn.execute(text("SET LOCAL lock_timeout = '20s'"))
                    conn.execute(text("SET LOCAL statement_timeout = '300s'"))
                    conn.execute(text(f'CREATE INDEX IF NOT EXISTS {index_name} ON {table} ({column})'))
            except Exception as e:
                logger.warning("Index %s not created this boot: %s", index_name, e)

    # Migration: Add Bet Tracker starting bankroll column
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        users_columns = [col['name'] for col in inspector.get_columns('users')]

        if 'bet_tracker_starting_bankroll' not in users_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE users ADD COLUMN bet_tracker_starting_bankroll FLOAT DEFAULT 0.0'))
                conn.commit()
            print("✓ Added bet_tracker_starting_bankroll column to users table")
    except Exception as e:
        print(f"Bet Tracker migration check: {e}")

    # Migration: accounts made from an invite link are view-only members
    try:
        from sqlalchemy import inspect, text
        users_columns = [col['name'] for col in inspect(db.engine).get_columns('users')]
        if 'member_only' not in users_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE users ADD COLUMN member_only BOOLEAN DEFAULT FALSE'))
                conn.commit()
            print("✓ Added member_only column to users table")
    except Exception as e:
        print(f"member_only migration check: {e}")
    
   # Migration: Add V2 API JSON columns to races table
    print("DEBUG: Starting V2 API migration check...")
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        races_columns = [col['name'] for col in inspector.get_columns('races')]
        print(f"DEBUG: Found races columns: {races_columns}")
        
        if 'speed_maps_json' not in races_columns:
            print("DEBUG: speed_maps_json not found, adding columns...")
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE races ADD COLUMN speed_maps_json JSON'))
                conn.execute(text('ALTER TABLE races ADD COLUMN ratings_json JSON'))
                conn.execute(text('ALTER TABLE races ADD COLUMN sectionals_json JSON'))
                conn.commit()
            print("✓ Added V2 API JSON columns to races table")
        else:
            print("DEBUG: V2 columns already exist, skipping")
            
    except Exception as e:
        print(f"V2 API migration ERROR: {e}")
        import traceback
        traceback.print_exc()
    
    # Migration: Add best_bet_flagged_at column if it doesn't exist
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = [col['name'] for col in inspector.get_columns('predictions')]
        
        if 'best_bet_flagged_at' not in predictions_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE predictions ADD COLUMN best_bet_flagged_at TIMESTAMP'))
                conn.commit()
            print("Added best_bet_flagged_at column to predictions table")
    except Exception as e:
        print(f"Best Bet migration check: {e}")

    # Persist live Ladbrokes badge snapshots so they can be settled later.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = {col['name'] for col in inspector.get_columns('predictions')}
        signal_columns = {
            'ladbrokes_signal_mask': 'INTEGER NOT NULL DEFAULT 0',
            'ladbrokes_signal_price': 'FLOAT',
            'ladbrokes_signals_captured_at': 'TIMESTAMP',
        }
        with db.engine.connect() as conn:
            changed = False
            for column_name, column_type in signal_columns.items():
                if column_name not in predictions_columns:
                    conn.execute(text(f'ALTER TABLE predictions ADD COLUMN {column_name} {column_type}'))
                    changed = True
            if changed:
                conn.commit()
                print("Added Ladbrokes signal snapshot columns to predictions table")
    except Exception as e:
        print(f"Ladbrokes signal migration check: {e}")

    # Best Bets route + badge tracking, so ROI can be split per route/badge.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = {col['name'] for col in inspector.get_columns('predictions')}
        tracking_columns = {
            'best_bet_routes': 'VARCHAR(100)',
            'best_bet_badges': 'TEXT',
            'best_bet_qualified_at': 'TIMESTAMP',
        }
        with db.engine.connect() as conn:
            changed = False
            for column_name, column_type in tracking_columns.items():
                if column_name not in predictions_columns:
                    conn.execute(text(f'ALTER TABLE predictions ADD COLUMN {column_name} {column_type}'))
                    changed = True
            if changed:
                conn.commit()
                print("Added Best Bets route/badge tracking columns to predictions table")
    except Exception as e:
        print(f"Best Bets tracking migration check: {e}")

    # Persist live ML Value Edge bet snapshots so they can be settled later,
    # same pattern as the Ladbrokes badge snapshot columns above.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = {col['name'] for col in inspector.get_columns('predictions')}
        value_edge_columns = {
            'value_edge_pct': 'FLOAT',
            'value_edge_ml_win_prob_pct': 'FLOAT',
            'value_edge_price': 'FLOAT',
            'value_edge_captured_at': 'TIMESTAMP',
        }
        with db.engine.connect() as conn:
            changed = False
            for column_name, column_type in value_edge_columns.items():
                if column_name not in predictions_columns:
                    conn.execute(text(f'ALTER TABLE predictions ADD COLUMN {column_name} {column_type}'))
                    changed = True
            if changed:
                conn.commit()
                print("Added ML Value Edge snapshot columns to predictions table")
    except Exception as e:
        print(f"ML Value Edge migration check: {e}")

    # Joint-Kelly stake recommendation, same snapshot-column pattern as above.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = {col['name'] for col in inspector.get_columns('predictions')}
        if 'kelly_stake_pct' not in predictions_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE predictions ADD COLUMN kelly_stake_pct FLOAT'))
                conn.commit()
            print("Added kelly_stake_pct column to predictions table")
    except Exception as e:
        print(f"Kelly stake migration check: {e}")

    # The model's own race win probability, stored beside ml_score so edge,
    # Kelly and the ML book never have to reconstruct it from the 0-100
    # display score. Same snapshot-column pattern as above.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        predictions_columns = {col['name'] for col in inspector.get_columns('predictions')}
        if 'ml_win_probability' not in predictions_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE predictions ADD COLUMN ml_win_probability FLOAT'))
                conn.commit()
            print("Added ml_win_probability column to predictions table")
    except Exception as e:
        print(f"ML win probability migration check: {e}")

    # Scoring integrity (Strategy Rethink Phase 1): race start times, the
    # incomplete-results flag, ML timestamp and the analyzer/PFAI split.
    # score_history itself is a new table, so db.create_all() above made it.
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        new_columns = {
            'races': {
                'start_time_utc': 'TIMESTAMP',
                'results_incomplete': 'BOOLEAN NOT NULL DEFAULT FALSE',
                'scored_rail_position': 'INTEGER',
                'scored_at': 'TIMESTAMP',
            },
            'meetings': {
                'provisional': 'BOOLEAN NOT NULL DEFAULT FALSE',
                'condition_source': 'VARCHAR(20)',
            },
            'results': {
                'bsp': 'FLOAT',
            },
            'unrated_runners': {
                'finish_position': 'INTEGER',
                'sp': 'FLOAT',
            },
            'oracle_picks': {
                'skeptic_verdict': 'VARCHAR(10)',
                'skeptic_reason': 'VARCHAR(500)',
                'price_at': 'TIMESTAMP',
                'starts_at': 'TIMESTAMP',
            },
            'predictions': {
                'ml_scored_at': 'TIMESTAMP',
                'analyzer_raw_score': 'FLOAT',
                'pfai_score': 'FLOAT',
                'points_breakdown': 'TEXT',
                'calibrated_win_prob': 'FLOAT',
                'calibrated_price': 'FLOAT',
                'ml_weekly_win_probability': 'FLOAT',
            },
        }
        with db.engine.connect() as conn:
            changed = False
            for table_name, columns in new_columns.items():
                existing = {col['name'] for col in inspector.get_columns(table_name)}
                for column_name, column_type in columns.items():
                    if column_name not in existing:
                        conn.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}'))
                        changed = True
            if changed:
                conn.commit()
                print("Added scoring integrity columns to races/predictions")
    except Exception as e:
        print(f"Scoring integrity migration check: {e}")

    # Close the warning about an unproven stand-in model once a model that
    # earned its place has taken over. Nothing else ever closed it.
    if db.engine.dialect.name == 'postgresql':
        try:
            from scoring_integrity import close_replaced_model_alerts
            with db.engine.begin() as conn:
                for alert in close_replaced_model_alerts(conn):
                    print(f"ML_ALERT_CLOSED id={alert['id']} last_updated={alert['updated_at']} "
                          f"replaced_by_model={alert['champion_id']} promoted_at={alert['promoted_at']} "
                          f"message={alert['message'][:200]}")
        except Exception as e:
            print(f"ML alert check failed: {e}")

    # Mark races whose results are too thin to trust. Only rows whose flag
    # actually changes are written, so after the first boot this is a read.
    if db.engine.dialect.name == 'postgresql':
        # One result row per horse: back up and remove duplicates once, then
        # a unique constraint keeps it that way (no-op once it exists).
        try:
            from scoring_integrity import dedupe_results
            with db.engine.begin() as conn:
                removed = dedupe_results(conn)
            if removed:
                print(f"Removed {removed} duplicate result row(s); copies kept in results_dedupe_backup")
        except Exception as e:
            print(f"Results dedupe failed: {e}")
        try:
            from scoring_integrity import refresh_results_incomplete_flags
            with db.engine.begin() as conn:
                flagged = refresh_results_incomplete_flags(conn)
            if flagged:
                print(f"Results-incomplete flag changed on {flagged} race(s)")
        except Exception as e:
            print(f"Results-incomplete flag refresh failed: {e}")

        # Scheduled start for every race that lacks one. ML stats only count
        # scores written before it (see scoring_integrity.ml_pre_race_sql).
        try:
            from scoring_integrity import backfill_race_start_times
            with db.engine.begin() as conn:
                filled = backfill_race_start_times(conn)
            if filled:
                print(f"Filled start_time_utc on {filled} race(s)")
        except Exception as e:
            print(f"Race start time backfill failed: {e}")

    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        horses_columns = [col['name'] for col in inspector.get_columns('horses')]
        
        if 'is_scratched' not in horses_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE horses ADD COLUMN is_scratched BOOLEAN DEFAULT FALSE'))
                conn.commit()
            print("Added is_scratched column to horses table")
    except Exception as e:
        print(f"Scratched migration check: {e}")

    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        meetings_columns = [col['name'] for col in inspector.get_columns('meetings')]

        if 'rail_position' not in meetings_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE meetings ADD COLUMN rail_position INTEGER DEFAULT 0'))
                conn.commit()
            print("Added rail_position column to meetings table")

        if 'pace_bias' not in meetings_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE meetings ADD COLUMN pace_bias INTEGER DEFAULT 0'))
                conn.commit()
            print("Added pace_bias column to meetings table")
    except Exception as e:
        print(f"Track bias migration check: {e}")

    # Migration: Create components table if it doesn't exist
    try:
        from models import Component
        db.create_all()

        inspector = inspect(db.engine)
        component_columns = [col['name'] for col in inspector.get_columns('components')]
        if 'component_key' not in component_columns:
            with db.engine.connect() as conn:
                conn.execute(text('ALTER TABLE components ADD COLUMN component_key VARCHAR(120)'))
                conn.commit()
            print("✓ Added component_key column to components table")
        existing_components = Component.query.all()
        keyed = 0
        for component in existing_components:
            desired_key = normalize_component_key(component.component_name)
            if not component.component_key or component.component_key != desired_key:
                component.component_key = desired_key
                keyed += 1
        if keyed:
            db.session.commit()
            print(f"✓ Backfilled stable keys for {keyed} components")
        
        component_count = Component.query.count()
        if component_count == 0:
            print("Seeding initial components...")
            
            starter_components = [
                {'component_name': 'Age/Sex - 5yo Horse (Entire)',                 'appearances': 21,   'wins': 6,   'strike_rate': 28.6, 'roi_percentage': 224.8, 'is_active': True},
                {'component_name': 'Days Since Run - Fresh Return (150-199 days)', 'appearances': 16,   'wins': 3,   'strike_rate': 18.8, 'roi_percentage': 193.1, 'is_active': True},
                {'component_name': 'Colt - Base Bonus',                            'appearances': 841,  'wins': 120, 'strike_rate': 14.3, 'roi_percentage': 66.1,  'is_active': True},
                {'component_name': 'Country: USA-bred',                            'appearances': 11,   'wins': 1,   'strike_rate': 9.1,  'roi_percentage': 63.6,  'is_active': True},
                {'component_name': 'Market Expectation - Worst in Field',          'appearances': 8,    'wins': 2,   'strike_rate': 25.0, 'roi_percentage': 62.5,  'is_active': True},
                {'component_name': 'Colt - 3yo Colt',                             'appearances': 2043, 'wins': 370, 'strike_rate': 18.1, 'roi_percentage': 49.2,  'is_active': True},
                {'component_name': 'Running Position - Leader Staying',            'appearances': 14,   'wins': 2,   'strike_rate': 14.3, 'roi_percentage': 42.9,  'is_active': True},
                {'component_name': 'Days Since Run - Too Fresh (250+ days)',       'appearances': 198,  'wins': 28,  'strike_rate': 14.1, 'roi_percentage': 31.8,  'is_active': True},
                {'component_name': 'Age/Sex - 3yo',                               'appearances': 286,  'wins': 55,  'strike_rate': 19.2, 'roi_percentage': 27.7,  'is_active': True},
            ]
            
            for comp_data in starter_components:
                comp_data.setdefault('component_key', normalize_component_key(comp_data['component_name']))
                component = Component(**comp_data)
                db.session.add(component)
            
            db.session.commit()
            print(f"Added {len(starter_components)} starter components")
        else:
            print(f"Components table already has {component_count} entries")
            
    except Exception as e:
        print(f"Component migration check: {e}")
    # Migration: Upsert profitable components into live DB
    try:
        from models import Component

        profitable_components = [
    # ── Original list ────────────────────────────────────────────────────────
    {'component_name': 'Age/Sex - 5yo Horse (Entire)',                          'appearances': 21,   'wins': 6,   'strike_rate': 28.6, 'roi_percentage': 224.8, 'is_active': True},
    {'component_name': 'Colt - Base Bonus',                                     'appearances': 841,  'wins': 120, 'strike_rate': 14.3, 'roi_percentage': 66.1,  'is_active': True},
    {'component_name': 'Colt - 3yo Colt',                                       'appearances': 2043, 'wins': 370, 'strike_rate': 18.1, 'roi_percentage': 49.2,  'is_active': True},
    {'component_name': 'Running Position - Leader Staying',                     'appearances': 14,   'wins': 2,   'strike_rate': 14.3, 'roi_percentage': 42.9,  'is_active': True},
    {'component_name': 'Days Since Run - Too Fresh (250+ days)',                'appearances': 198,  'wins': 28,  'strike_rate': 14.1, 'roi_percentage': 31.8,  'is_active': True},
    {'component_name': 'Age/Sex - 3yo',                                         'appearances': 286,  'wins': 55,  'strike_rate': 19.2, 'roi_percentage': 27.7,  'is_active': True},
    {'component_name': 'Pace Angle - Sprint Leader Run Down',                   'appearances': 123,  'wins': 32,  'strike_rate': 26.0, 'roi_percentage': 32.1,  'is_active': True},
    {'component_name': 'Undefeated on Condition',                               'appearances': 31,   'wins': 7,   'strike_rate': 22.6, 'roi_percentage': 34.0,  'is_active': True},
    # ── New — Top Pick Notes ROI ─────────────────────────────────────────────
    {'component_name': 'Running Position - Backmarker Staying',                 'appearances': 6,    'wins': 1,   'strike_rate': 16.7, 'roi_percentage': 333.3, 'is_active': True},
    {'component_name': 'Last Start - Photo Win (<0.5L)',                        'appearances': 212,  'wins': 48,  'strike_rate': 22.6, 'roi_percentage': 48.0,  'is_active': True},
    {'component_name': 'Specialist - Undefeated Distance',                      'appearances': 220,  'wins': 54,  'strike_rate': 24.5, 'roi_percentage': 43.3,  'is_active': True},
    {'component_name': 'Drop back in distance (200-400m)',                          'component_key': 'drop_back_distance_200_400', 'appearances': 45,   'wins': 11,  'strike_rate': 24.4, 'roi_percentage': 37.9,  'is_active': True},
    {'component_name': 'Running Position - Backmarker Middle',                  'appearances': 37,   'wins': 6,   'strike_rate': 16.2, 'roi_percentage': 31.6,  'is_active': True},
    {'component_name': 'Specialist - Undefeated Track+Distance',                'appearances': 146,  'wins': 43,  'strike_rate': 29.5, 'roi_percentage': 31.4,  'is_active': True},
    {'component_name': 'First Up - Specialist Undefeated',                      'appearances': 62,   'wins': 21,  'strike_rate': 33.9, 'roi_percentage': 27.7,  'is_active': True},
    {'component_name': 'Signal Agreement - Both Signals Agree',                 'appearances': 814,  'wins': 270, 'strike_rate': 33.2, 'roi_percentage': -15.1, 'is_active': True},
    {'component_name': 'Ran places: 2nd 2nd 3rd',                               'appearances': 0,    'wins': 0,   'strike_rate': 0.0,  'roi_percentage': 0.0,   'is_active': True},
    {'component_name': 'Ran places: 1st 1st 2nd',                               'appearances': 0,    'wins': 0,   'strike_rate': 0.0,  'roi_percentage': 0.0,   'is_active': True},
    {'component_name': 'Ran places: 2nd 1st 1st',                               'appearances': 0,    'wins': 0,   'strike_rate': 0.0,  'roi_percentage': 0.0,   'is_active': True},
    {'component_name': 'Ran places: 2nd 3rd 2nd',                               'appearances': 0,    'wins': 0,   'strike_rate': 0.0,  'roi_percentage': 0.0,   'is_active': True},
    {'component_name': '100% PODIUM at track (1/1) - specialist bonus',         'appearances': 0,    'wins': 0,   'strike_rate': 0.0,  'roi_percentage': 0.0,   'is_active': True},
]

        added = 0
        for comp_data in profitable_components:
            comp_key = comp_data.get('component_key') or normalize_component_key(comp_data['component_name'])
            existing = Component.query.filter_by(component_key=comp_key).first()
            if not existing:
                existing = Component.query.filter_by(component_name=comp_data['component_name']).first()
            if not existing:
                component = Component(**comp_data)
                component.component_key = comp_key
                db.session.add(component)
                added += 1
            else:
                existing.component_key   = comp_key
                existing.component_name  = comp_data['component_name']
                existing.appearances    = comp_data['appearances']
                existing.wins           = comp_data['wins']
                existing.strike_rate    = comp_data['strike_rate']
                existing.roi_percentage = comp_data['roi_percentage']

        db.session.commit()
        if added > 0:
            print(f"✓ Seeded {added} new profitable components")
        else:
            print("✓ Profitable components already present — stats updated")

    except Exception as e:
        db.session.rollback()
        print(f"Profitable component migration error: {e}")
    try:
        from afl_db import init_afl_tables
        init_afl_tables(db)
        print("✓ AFL tables initialised")
    except Exception as e:
        print(f"AFL table init: {e}")
    try:
        from mma_models import init_mma_tables
        init_mma_tables(db)
        print("✓ MMA tables initialised")
    except Exception as e:
        print(f"MMA table init: {e}")
    # Budget Tracker: seed default categories/debt config and ensure the current fortnight exists
    try:
        from budget_tracker import seed_budget_tracker_defaults, get_current_fortnight
        seed_budget_tracker_defaults(db)
        get_current_fortnight(db)
        print("✓ Budget Tracker defaults seeded")
    except Exception as e:
        print(f"Budget Tracker seed check: {e}")

    # Create default admin if doesn't exist. Never fall back to a known
    # password: without ADMIN_PASSWORD the account is simply not created.
    admin = User.query.filter_by(username='admin').first()
    admin_password = os.environ.get('ADMIN_PASSWORD')
    if not admin and admin_password:
        admin = User(
            username='admin',
            email='admin@theformanalyst.com',
            is_admin=True
        )
        admin.set_password(admin_password)
        db.session.add(admin)
        db.session.commit()
    elif not admin:
        print('⚠ No admin user and ADMIN_PASSWORD not set - default admin not created')

    lock_leaked_default_admins(admin_password)

# ----- Analyzer Integration -----
from scoring_integrity import (
    SAVED_START_EARLY_BY,
    correct_start_from_ladbrokes,
    latest_calibration,
    log_score_change,
    ml_pre_race_clause,
    ml_pre_race_sql,
    race_has_started,
    race_start_utc,
    refresh_meeting_results_flags,
    reprice_race,
    snapshot,
)


def _analyzer_display_price(pred):
    """(price, win %) shown on the meeting page: the calibrated fair price when there is one.

    Falls back to the raw 110%-book predicted_odds / win_probability for a
    runner the calibration has not reached (e.g. no calibration run yet).
    The stored raw fields stay as they are: stats and backtests read those.
    """
    if pred is None:
        return '', ''
    probability = getattr(pred, 'calibrated_win_prob', None)
    if probability and probability > 0:
        return f"${1 / probability:.2f}", f"{probability * 100:.1f}%"
    return pred.predicted_odds or '', pred.win_probability or ''


def _analyzer_split_fields(result):
    """analyzer_raw_score / pfai_score for a Prediction, from one analyzer.js result."""
    def _number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    pfai = _number(result.get('pfaiScore'))
    return {
        'analyzer_raw_score': _number(result.get('rawScore')),
        'pfai_score': pfai if pfai and pfai > 0 else None,
        'points_breakdown': result.get('breakdown'),
    }


def run_analyzer(csv_data, track_condition, is_advanced=False, strike_rate_data=None):
    input_data = {
        'csv_data': csv_data,
        'track_condition': track_condition,
        'is_advanced': is_advanced,
        'strike_rate_data': strike_rate_data or {'jockeys': {}, 'trainers': {}}
    }

    # Query par times (avg race time per track/distance/condition, min 30 samples)
    try:
        from sqlalchemy import text as _text
        _par_query = """
            SELECT
                csv_data->>'form track'           AS track,
                csv_data->>'form distance'        AS distance,
                csv_data->>'form track condition' AS condition,
                AVG(
                    (SPLIT_PART(csv_data->>'form time', ':', 1)::numeric * 60) +
                    SPLIT_PART(csv_data->>'form time', ':', 2)::numeric
                ) AS par_seconds
            FROM horses
            WHERE
                csv_data->>'form time' IS NOT NULL
                AND csv_data->>'form time' ~ '^\\d+:\\d+\\.\\d+$'
            GROUP BY
                csv_data->>'form track',
                csv_data->>'form distance',
                csv_data->>'form track condition'
            HAVING COUNT(*) >= 30
        """
        _par_rows = db.session.execute(_text(_par_query)).fetchall()
        par_times = {}
        for _row in _par_rows:
            if _row.track and _row.distance and _row.condition:
                _key = f"{_row.track.strip().lower()}|{str(_row.distance).strip()}|{_row.condition.strip().lower()}"
                par_times[_key] = float(_row.par_seconds)
        input_data['par_times'] = par_times
    except Exception:
        input_data['par_times'] = {}

    analyzer_path = os.path.join(os.path.dirname(__file__), 'analyzer.js')

    try:
        result = subprocess.run(
            ['node', analyzer_path],
            input=json.dumps(input_data),
            capture_output=True,
            text=True,
            timeout=60  # Increased timeout for large files
        )

        if result.returncode != 0:
            raise Exception(f"Analyzer error: {result.stderr}")

        results = json.loads(result.stdout)
        return analyzer_points.apply(results, analyzer_points.latest(db.engine))

    except subprocess.TimeoutExpired:
        raise Exception("Analysis timed out (>60 seconds)")
    except json.JSONDecodeError as e:
        raise Exception(f"Invalid analyzer output: {e}")
    except FileNotFoundError:
        raise Exception("Node.js not found.  Please ensure Node.js is installed.")
    except Exception as e:
        raise Exception(f"Analysis failed: {str(e)}")
        
def post_best_bets_to_telegram(best_bets, meeting_name):
    """
    Post best bets to Telegram channel
    """
    if not best_bets:
        logger.warning("No bets to post to Telegram")
        return False
    
    try:
        logger.info(f"Attempting to post {len(best_bets)} bets for {meeting_name} to Telegram")
        
        # Don't escape underscores - let them display naturally
        safe_meeting_name = meeting_name.replace('_', ' ')  # Convert to space instead
        
        # Build message with bold formatting
        message = "*BET ALERT:*\n\n"
        message += f"🏇 *{safe_meeting_name.upper()}*\n\n"
        
        for bet in best_bets:
            message += f"*R{bet['race_number']}: {bet['horse_name']}*\n"
            if bet.get('bet_type') == 'lay':
                message += "⛔ *LAY bet: bet AGAINST this horse (Betfair)*\n\n"
            elif bet.get('bet_type') == 'place' or bet.get('place_rules'):
                message += "🥉 *PLACE bet (not the win)*\n\n"
            elif bet.get('bet_type') == 'win':
                message += "🏆 *WIN bet*\n\n"
            else:
                message += f"💰 *Predicted Price: {bet['predicted_odds']}*\n\n"
        
        message += "⚠️ Think. Is this a bet you really want to place? Gamble Responsibly | 1800 858 858"
        
        # ... rest of your function code to actually send it
        
        # Send via Telegram Bot API directly
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            'chat_id': TELEGRAM_CHANNEL,
            'text': message,
            'parse_mode': 'Markdown'
        }
        
        logger.info(f"Sending POST request to Telegram API")
        response = requests.post(url, json=payload, timeout=10)
        
        if response.status_code == 200:
            logger.info(f"✓ Successfully posted {len(best_bets)} tips for {meeting_name} to Telegram")
            
            # ALSO POST TO TWITTER
            post_best_bets_to_twitter(best_bets, meeting_name)
            
            return True
        else:
            logger.error(f"✗ Telegram API error: {response.status_code} - {response.text}")
            return False
        
    except Exception as e:
        logger.error(f"✗ Telegram posting exception: {str(e)}", exc_info=True)
        return False

def post_best_bets_to_twitter(best_bets, meeting_name):
    """
    Post best bets to Twitter/X
    """
    logger.info("=" * 50)
    logger.info("TWITTER POSTING ATTEMPT STARTING")
    logger.info(f"Number of bets: {len(best_bets) if best_bets else 0}")
    logger.info(f"Meeting: {meeting_name}")
    logger.info(f"Twitter client exists: {twitter_client is not None}")
    
    if not best_bets:
        logger.warning("✗ No bets to post to Twitter")
        return False
        
    if not twitter_client:
        logger.error("✗ Twitter client not initialized - skipping Twitter post")
        logger.error(f"Twitter API Key set: {bool(TWITTER_API_KEY)}")
        logger.error(f"Twitter API Secret set: {bool(TWITTER_API_SECRET)}")
        logger.error(f"Twitter Access Token set: {bool(TWITTER_ACCESS_TOKEN)}")
        logger.error(f"Twitter Access Token Secret set: {bool(TWITTER_ACCESS_TOKEN_SECRET)}")
        return False
    
    try:
        logger.info(f"Building Twitter message for {len(best_bets)} bets...")
        
        # Build message - clean and concise format
        message = "BET ALERT:\n\n"
        message += f"🏇 {meeting_name.upper()}\n\n"
        
        for bet in best_bets:
            message += f"R{bet['race_number']}: {bet['horse_name']}\n"
            if bet.get('bet_type') == 'lay':
                message += "⛔ LAY bet: bet AGAINST this horse (Betfair)\n\n"
            elif bet.get('bet_type') == 'place' or bet.get('place_rules'):
                message += "🥉 PLACE bet (not the win)\n\n"
            elif bet.get('bet_type') == 'win':
                message += "🏆 WIN bet\n\n"
            else:
                message += f"💰 Predicted Price: {bet['predicted_odds']}\n\n"
        
        message += "⚠️ Think. Is this a bet you really want to place? Gamble Responsibly | 1800 858 858"
        
        logger.info(f"Message built. Length: {len(message)} chars")
        logger.info(f"Message preview: {message[:100]}...")
        
        # Check length (Twitter limit is 280 chars)
        if len(message) > 280:
            logger.warning(f"Message too long ({len(message)} chars), truncating...")
            message = message[:277] + "..."
        
        # Post to Twitter
        logger.info("Calling twitter_client.create_tweet()...")
        response = twitter_client.create_tweet(text=message)
        logger.info(f"Twitter API response received: {response}")
        
        if response.data:
            tweet_id = response.data.get('id', 'unknown')
            logger.info(f"✓ Successfully posted to Twitter! Tweet ID: {tweet_id}")
            logger.info(f"✓ Posted {len(best_bets)} tips for {meeting_name} to Twitter")
            logger.info("=" * 50)
            return True
        else:
            logger.error(f"✗ Twitter posting failed - no response data")
            logger.error(f"Full response: {response}")
            logger.info("=" * 50)
            return False
        
    except Exception as e:
        logger.error(f"✗ Twitter posting EXCEPTION occurred!")
        logger.error(f"Exception type: {type(e).__name__}")
        logger.error(f"Exception message: {str(e)}", exc_info=True)
        logger.info("=" * 50)
        return False
    # ----- PuntingForm V2 Data Extraction Helpers -----
def extract_race_speed_maps(speed_maps_data, race_number):
    """Extract speed map data for a specific race"""
    if not speed_maps_data:
        return None
    
    payload = speed_maps_data.get('payLoad', [])
    for race in payload:
        if race.get('raceNo') == int(race_number):
            return race  # Return the whole race speed map
    return None

def extract_race_ratings(ratings_data, race_number):
    """Extract ratings for a specific race"""
    if not ratings_data:
        return None
    
    payload = ratings_data.get('payLoad', [])
    race_ratings = []
    for runner in payload:
        if runner.get('raceNo') == int(race_number):
            race_ratings.append(runner)
    
    return race_ratings if race_ratings else None

def extract_race_sectionals(sectionals_data, race_number):
    """Extract sectionals for a specific race"""
    if not sectionals_data:
        return None
    
    payload = sectionals_data.get('payLoad', [])
    race_sectionals = []
    for runner in payload:
        if runner.get('raceNo') == int(race_number):
            race_sectionals.append(runner)
    
    return race_sectionals if race_sectionals else None

def normalize_runner_name(name: str) -> str:
    """
    Normalize runner names from different sources so lookups match.
    """
    if not name:
        return ''
    s = str(name).lower().strip()
    s = re.sub(r"[^a-z0-9\s]", " ", s)   # remove punctuation
    s = re.sub(r"\s+", " ", s).strip()  # collapse multiple spaces
    return s



def _scratch_update_item_is_scratched(item):
    """Return True for a PuntingForm scratch-update item only when explicit.

    The V2 Updates/Scratchings endpoint has historically behaved like a
    dedicated scratchings feed. If PuntingForm includes any status/scratch-like
    fields, however, we require an explicit SCR/SCRATCHED/Late Scratching value
    and never rely on non-empty string truthiness.
    """
    debug_fields = extract_debug_scratch_fields(item)
    if debug_fields:
        return compute_is_scratched_final(item)
    return True


def _normalised_track_matches(item_track, track_name):
    return str(item_track or '').strip().lower() == str(track_name or '').strip().lower()


def _extract_v1_scratchings_for_track(scratch_data, track_name):
    scratched_set = set()
    debug_rows = []
    v1_available = False
    if isinstance(scratch_data, list):
        scratch_items = scratch_data
    else:
        scratch_items = (scratch_data.get('Result') or
                        scratch_data.get('result') or
                        scratch_data.get('payLoad') or
                        scratch_data.get('Scratchings') or [])

    for item in scratch_items:
        if not isinstance(item, dict):
            continue
        item_track = str(item.get('TrackName') or item.get('trackName') or '').strip()
        if not _normalised_track_matches(item_track, track_name):
            continue
        v1_available = True
        for entry in item.get('Scratchings', []):
            try:
                parts = str(entry).split(',', 2)
                if len(parts) >= 2:
                    race_no = int(parts[0])
                    tab_no = int(parts[1])
                    scratched_set.add((race_no, tab_no))
                    debug_rows.append({
                        'source': 'v1_scratchings',
                        'track': item_track,
                        'raceNo': race_no,
                        'tabNo': tab_no,
                        'raw': entry,
                        'is_scratched_final': True,
                    })
            except (ValueError, TypeError):
                continue
        break
    return scratched_set, debug_rows, v1_available


def _extract_v1_scratched_set(scratch_data, track_name):
    scratched_set, debug_rows, _ = _extract_v1_scratchings_for_track(scratch_data, track_name)
    return scratched_set, debug_rows


def _extract_v2_scratched_set(items, track_name):
    scratched_set = set()
    debug_rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        track = item.get('track') or item.get('Track') or item.get('trackName') or item.get('TrackName')
        race_no = item.get('raceNo') or item.get('RaceNo') or item.get('raceNumber') or item.get('RaceNumber')
        tab_no = item.get('tabNo') or item.get('TabNo') or item.get('tabNumber') or item.get('TabNumber')

        if track is None or race_no is None or tab_no is None:
            continue
        if not _normalised_track_matches(track, track_name):
            continue

        try:
            rn = int(race_no)
            tn = int(tab_no)
        except Exception:
            continue

        is_scratched_final = _scratch_update_item_is_scratched(item)
        debug_rows.append({
            'source': 'v2_updates_scratchings',
            'track': str(track).strip(),
            'raceNo': rn,
            'tabNo': tn,
            'raw_scratch_fields': extract_debug_scratch_fields(item),
            'is_scratched_final': is_scratched_final,
        })
        if is_scratched_final:
            scratched_set.add((rn, tn))
    return scratched_set, debug_rows


def _is_later_form_row(row, current):
    """True when `row` is a more recent past start than `current` (or there is none)."""
    if current is None:
        return True
    from past_runs import parse_date
    new_date = parse_date(row.get('form meeting date'))
    old_date = parse_date(current.get('form meeting date'))
    if new_date is None:
        return False
    return old_date is None or new_date > old_date


def _scratch_key(race_number, horse_name):
    """Scratchings belong to one race. Key them by race number AND name, so a
    horse entered in two races at a meeting is only scratched where it was."""
    try:
        race_part = str(int(str(race_number).strip()))
    except (TypeError, ValueError):
        race_part = str(race_number or '').strip()
    return (race_part, normalize_runner_name(horse_name))


def _extract_v2_scratched_names(items, track_name, tab_name_lookup):
    scratched_names = set()
    debug_rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        track = item.get('track') or item.get('Track') or item.get('trackName') or item.get('TrackName')
        race_no = item.get('raceNo') or item.get('RaceNo') or item.get('raceNumber') or item.get('RaceNumber')
        tab_no = item.get('tabNo') or item.get('TabNo') or item.get('tabNumber') or item.get('TabNumber')

        if track is None or race_no is None or tab_no is None:
            continue
        if not _normalised_track_matches(track, track_name):
            continue

        try:
            rn = int(race_no)
            tn = int(tab_no)
        except Exception:
            continue

        is_scratched_final = _scratch_update_item_is_scratched(item)
        horse_name = tab_name_lookup.get((rn, tn), '')
        debug_rows.append({
            'source': 'v2_updates_scratchings',
            'track': str(track).strip(),
            'raceNo': rn,
            'tabNo': tn,
            'horseName': horse_name,
            'raw_scratch_fields': extract_debug_scratch_fields(item),
            'is_scratched_final': is_scratched_final,
        })
        if is_scratched_final and horse_name:
            scratched_names.add(_scratch_key(rn, horse_name))
    return scratched_names, debug_rows



def _current_deploy_debug_info():
    """Return lightweight build metadata to verify the deployed revision."""
    env_commit = (
        os.environ.get('RENDER_GIT_COMMIT')
        or os.environ.get('RAILWAY_GIT_COMMIT_SHA')
        or os.environ.get('HEROKU_SLUG_COMMIT')
        or os.environ.get('GIT_COMMIT')
        or os.environ.get('SOURCE_VERSION')
    )
    git_commit = None
    try:
        git_commit = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except Exception:
        git_commit = None

    return {
        'env_commit': env_commit,
        'git_commit': git_commit,
        'effective_commit': env_commit or git_commit,
    }


def _extract_tab_number_from_csv_data(csv_data):
    if not isinstance(csv_data, dict):
        return None
    for key in ('horse number', 'tab number', 'tabNo', 'TabNo', 'horse_number'):
        value = csv_data.get(key)
        if value in (None, ''):
            continue
        try:
            return int(str(value).strip())
        except Exception:
            return str(value).strip()
    return None


def _speedmap_tab_lookup_for_meeting(meeting):
    lookup = {}
    for race in meeting.races:
        if not race.speed_maps_json:
            continue
        try:
            sm = race.speed_maps_json if isinstance(race.speed_maps_json, dict) else json.loads(race.speed_maps_json)
        except Exception:
            continue
        for payload_entry in sm.get('payLoad', []) or []:
            for it in payload_entry.get('items', []) or []:
                runner_name = normalize_runner_name(it.get('runnerName') or '')
                if not runner_name:
                    continue
                try:
                    tab_no = int(it.get('tabNo', 0))
                except Exception:
                    tab_no = it.get('tabNo')
                lookup[(race.race_number, runner_name)] = tab_no
    return lookup


def _build_meeting_scratch_debug(meeting, target_horse_name=None):
    """Build runner scratch diagnostics used by both the page and API."""
    date_str = meeting.date.strftime('%Y-%m-%d') if meeting.date else None
    if not date_str and meeting.meeting_name and '_' in meeting.meeting_name:
        date_part = meeting.meeting_name.split('_')[0]
        date_str = f"20{date_part[:2]}-{date_part[2:4]}-{date_part[4:6]}"
    track_name = meeting.puntingform_id or (meeting.meeting_name.split('_', 1)[1] if meeting.meeting_name and '_' in meeting.meeting_name else '')
    target_norm = normalize_runner_name(target_horse_name or '')

    csv_lookup = {}
    v1_by_race_tab = {}
    v1_by_race_name = {}
    v2_by_race_tab = {}
    v2_by_race_name = {}
    v1_scratchings_available = False
    tab_name_lookup = {}
    speedmap_tab_lookup = _speedmap_tab_lookup_for_meeting(meeting)

    if date_str and track_name:
        try:
            csv_data = pf_service.get_fields_csv(track_name, date_str)
            for row in parseCSV(csv_data):
                horse_norm = normalize_runner_name(row.get('horse name', ''))
                race_no = str(row.get('race number', '')).strip()
                csv_lookup[(race_no, horse_norm)] = {
                    'tab_number': _extract_tab_number_from_csv_data(row),
                    'csv_data_scratch_status_fields': extract_debug_scratch_fields(row),
                    'csv_data_is_scratched_final': compute_is_scratched_final(row),
                }
        except Exception as e:
            logger.warning(f"Could not fetch scratch-debug CSV for {meeting.id}: {e}")

        for race in meeting.races:
            for horse in race.horses:
                key = (race.race_number, normalize_runner_name(horse.horse_name))
                tab_no = speedmap_tab_lookup.get(key) or _extract_tab_number_from_csv_data(horse.csv_data if isinstance(horse.csv_data, dict) else {})
                if tab_no is not None:
                    tab_name_lookup[(race.race_number, tab_no)] = horse.horse_name

        try:
            scratch_data = pf_service.get_scratchings()
            _, v1_debug_rows, v1_scratchings_available = _extract_v1_scratchings_for_track(scratch_data, track_name)
            for scratch_row in v1_debug_rows:
                race_no = scratch_row.get('raceNo')
                tab_no = scratch_row.get('tabNo')
                horse_name = tab_name_lookup.get((race_no, tab_no), '')
                scratch_row = {**scratch_row, 'horseName': horse_name}
                v1_by_race_tab[(race_no, tab_no)] = scratch_row
                horse_norm = normalize_runner_name(horse_name)
                if horse_norm:
                    v1_by_race_name[(race_no, horse_norm)] = scratch_row
        except Exception as e:
            logger.warning(f"Could not fetch scratch-debug V1 official scratch feed for {meeting.id}: {e}")

        try:
            response = requests.get(
                f"https://api.puntingform.com.au/v2/Updates/Scratchings?apiKey={pf_service.api_key}",
                headers={'accept': 'application/json'},
                timeout=30,
            )
            if response.ok:
                data = response.json()
                items = data.get('payLoad') if isinstance(data, dict) else data
                _, official_debug_rows = _extract_v2_scratched_names(items or [], track_name, tab_name_lookup)
                for scratch_row in official_debug_rows:
                    race_no = scratch_row.get('raceNo')
                    tab_no = scratch_row.get('tabNo')
                    horse_norm = normalize_runner_name(scratch_row.get('horseName', ''))
                    v2_by_race_tab[(race_no, tab_no)] = scratch_row
                    if horse_norm:
                        v2_by_race_name[(race_no, horse_norm)] = scratch_row
        except Exception as e:
            logger.warning(f"Could not fetch scratch-debug V2 official scratch feed for {meeting.id}: {e}")

    rows = []
    for race in meeting.races:
        for horse in race.horses:
            horse_norm = normalize_runner_name(horse.horse_name)
            if target_norm and horse_norm != target_norm:
                continue

            csv_data = horse.csv_data if isinstance(horse.csv_data, dict) else {}
            csv_debug = csv_lookup.get((str(race.race_number), horse_norm), {})
            tab_number = (
                speedmap_tab_lookup.get((race.race_number, horse_norm))
                or csv_debug.get('tab_number')
                or _extract_tab_number_from_csv_data(csv_data)
            )
            v1_match = v1_by_race_tab.get((race.race_number, tab_number)) or v1_by_race_name.get((race.race_number, horse_norm))
            v2_match = v2_by_race_tab.get((race.race_number, tab_number)) or v2_by_race_name.get((race.race_number, horse_norm))
            official_match = v1_match if v1_scratchings_available else v2_match
            db_is_scratched = bool(horse.is_scratched)
            csv_fields = extract_debug_scratch_fields(csv_data)
            final_render_decision = {
                'uses_horse_is_scratched_only': True,
                'row_class': 'horse-scratched' if db_is_scratched else '',
                'shows_scratched_badge': db_is_scratched,
                'shows_grey_scratched_style': db_is_scratched,
                'reason': 'template renders grey SCRATCHED only when horse.is_scratched is true',
            }
            rows.append({
                'horse_name': horse.horse_name,
                'race_number': race.race_number,
                'tab_number': tab_number,
                'horse_is_scratched': db_is_scratched,
                'score': horse.prediction.score if horse.prediction else None,
                'notes': horse.prediction.notes if horse.prediction else None,
                'csv_data_scratch_status_fields': csv_fields,
                'csv_data_is_scratched_final': compute_is_scratched_final(csv_data),
                'raw_puntingform_csv_scratch_status_fields': csv_debug.get('csv_data_scratch_status_fields', {}),
                'raw_puntingform_csv_is_scratched_final': csv_debug.get('csv_data_is_scratched_final', False),
                'v1_scratchings_available': v1_scratchings_available,
                'v1_scratch_match': v1_match,
                'v1_scratch_match_is_scratched_final': bool(v1_match and v1_match.get('is_scratched_final')),
                'v2_scratch_match': v2_match,
                'v2_scratch_match_is_scratched_final': bool(v2_match and v2_match.get('is_scratched_final')),
                'official_scratch_match': official_match,
                'official_scratch_match_is_scratched_final': bool(official_match and official_match.get('is_scratched_final')),
                'final_scratch_source': 'v1_scratchings' if v1_scratchings_available else 'v2_updates_scratchings',
                'final_render_decision': final_render_decision,
                'stale_db_scratch_suspected': db_is_scratched and not bool(official_match and official_match.get('is_scratched_final')),
                'refresh_hint': 'Run Update Scratchings on this meeting, or re-import the meeting, after deploying this commit.' if db_is_scratched and not bool(official_match and official_match.get('is_scratched_final')) else '',
            })

    return {
        'success': True,
        'meeting_id': meeting.id,
        'track': track_name,
        'date': date_str,
        'deploy': _current_deploy_debug_info(),
        'runners': rows,
    }

def apply_track_bias(speed_map_score, running_position, rail_position, pace_bias):
    """
    Adds rail and pace bias ON TOP of the existing speed map score
    already calculated by the analyzer (e.g. +6.0 LEADER in Mile).
    Rail applied once at import. Pace bias applied/updated live.
    """
    if not running_position:
        return round(speed_map_score, 1)

    # ── Rail modifier ──
    # Wider rail = narrower track = leaders harder to run down
    if rail_position >= 13:
        rail_mod = 3.0
    elif rail_position >= 10:
        rail_mod = 2.0
    elif rail_position >= 7:
        rail_mod = 1.2
    elif rail_position >= 4:
        rail_mod = 0.6
    elif rail_position >= 1:
        rail_mod = 0.3
    else:
        rail_mod = 0.0  # True rail — no adjustment

    # ── Pace bias modifier ──
    # pace_bias is -2..+2. Each step = 1.5 points base adjustment
    pace_mod = float(pace_bias) * 1.5

    # ── Apply by running position ──
    pos = running_position.strip().upper()

    if pos == 'LEADER':
        speed_map_score += rail_mod + pace_mod
    elif pos == 'ONPACE':
        speed_map_score += (rail_mod * 0.6) + (pace_mod * 0.6)
    elif pos == 'MIDFIELD':
        speed_map_score -= (rail_mod * 0.3) + (pace_mod * 0.3)
    elif pos == 'BACKMARKER':
        speed_map_score -= (rail_mod * 0.8) + (pace_mod * 0.8)

    return round(speed_map_score, 1)
    # ── Rail modifier ──
    # Wider rail = narrower track = leaders harder to run down
    if rail_position >= 13:
        rail_mod = 3.0
    elif rail_position >= 10:
        rail_mod = 2.0
    elif rail_position >= 7:
        rail_mod = 1.2
    elif rail_position >= 4:
        rail_mod = 0.6
    elif rail_position >= 1:
        rail_mod = 0.3
    else:
        rail_mod = 0.0   # True rail — no adjustment

    # ── Pace bias modifier ──
    # Each step = 1.5 points of base adjustment
    pace_mod = pace_bias * 1.5

    # ── Apply by running position ──
    pos = running_position.upper()

    if pos == 'LEADER':
        speed_map_score += rail_mod + pace_mod
    elif pos == 'ONPACE':
        speed_map_score += (rail_mod * 0.6) + (pace_mod * 0.6)
    elif pos == 'MIDFIELD':
        speed_map_score -= (rail_mod * 0.3) + (pace_mod * 0.3)
    elif pos == 'BACKMARKER':
        speed_map_score -= (rail_mod * 0.8) + (pace_mod * 0.8)

    return round(speed_map_score, 1)

def process_and_store_results(csv_data, filename, track_condition, user_id, 
                              is_advanced=False, puntingform_id=None,
                              speed_maps_data=None, ratings_data=None, 
                              sectionals_data=None, rail_position=0,
                              scratched_set=None, strike_rate_data=None, v1_scratchings_available=False,
                              v2_scratched_set=None, v2_scratchings_available=False, **kwargs):
    kwargs['rail_position'] = rail_position

    # ===== INJECT API SECTIONAL DATA INTO CSV =====
    parsed_csv = parseCSV(csv_data)

    if sectionals_data:
        sectionals_payload = sectionals_data.get('payLoad', [])
        logger.info(f"Injecting API data for {len(sectionals_payload)} runners")
        
        for row in parsed_csv:
            horse_name = row.get('horse name', '').strip()
            race_num = row.get('race number', '').strip()
            
            for runner in sectionals_payload:
                runner_name = runner.get('runnerName', '') or runner.get('name', '')
                if (str(runner.get('raceNo')) == str(race_num) and 
                    runner_name.strip().lower() == horse_name.lower()):
                    row['last200TimePrice'] = str(runner.get('last200TimePrice', ''))
                    row['last200TimeRank'] = str(runner.get('last200TimeRank', ''))
                    row['last400TimePrice'] = str(runner.get('last400TimePrice', ''))
                    row['last400TimeRank'] = str(runner.get('last400TimeRank', ''))
                    row['last600TimePrice'] = str(runner.get('last600TimePrice', ''))
                    row['last600TimeRank'] = str(runner.get('last600TimeRank', ''))
                    logger.debug(f"Injected API data for {horse_name} (R{race_num}): PFAI={runner.get('pfaiScore', 'N/A')}")
                    break

    # ===== INJECT PFAI SCORE FROM RATINGS DATA =====
    if ratings_data:
        ratings_payload = ratings_data.get('payLoad', [])
        logged_horses = set()

        for row in parsed_csv:
            row['pfaiScore'] = ''
            horse_name = row.get('horse name', '').strip()
            race_num = row.get('race number', '').strip()
            key = f"{horse_name}-{race_num}"

            for runner in ratings_payload:
                runner_name = runner.get('runnerName', '').strip()
                if (str(runner.get('raceNo')) == str(race_num) and
                    runner_name.lower() == horse_name.lower()):
                    row['pfaiScore'] = str(runner.get('pfaiScore', ''))
                    if key not in logged_horses:
                        logger.info(f"✅ PFAI injected: {horse_name} R{race_num} = {runner.get('pfaiScore')}")
                        logged_horses.add(key)
                    break

    # ===== INJECT RUNNING POSITION FROM SPEED MAP DATA =====
    if speed_maps_data:
        logger.info("✅ SPEEDMAP: starting runningPosition injection")

        for row in parsed_csv:
            row['runningPosition'] = ''

        speedmap_lookup = {}

        payload = speed_maps_data.get('payLoad', [])
        logger.info(f"✅ SPEEDMAP: payLoad races={len(payload)}")

        for race_sm in payload:
            race_no = str(race_sm.get('raceNo', '')).strip()

            for item in race_sm.get('items', []):
                runner_name = normalize_runner_name(item.get('runnerName') or '')
                settle_val = item.get('settle')
                try:
                    settle_num = int(str(settle_val).split('/')[0].strip())
                except Exception:
                    settle_num = None

                if settle_num == 1:
                    pos_category = 'LEADER'
                elif settle_num is not None and 2 <= settle_num <= 3:
                    pos_category = 'ONPACE'
                elif settle_num is not None and 4 <= settle_num <= 7:
                    pos_category = 'MIDFIELD'
                elif settle_num is not None:
                    pos_category = 'BACKMARKER'
                else:
                    pos_category = None

                if race_no and runner_name and pos_category:
                    speedmap_lookup[(race_no, runner_name)] = pos_category

        injected_count = 0
        for row in parsed_csv:
            horse_name = normalize_runner_name(row.get('horse name', ''))
            race_num = str(row.get('race number', '')).strip()
            key = (race_num, horse_name)
            if key in speedmap_lookup:
                row['runningPosition'] = speedmap_lookup[key]
                injected_count += 1

        logger.info(f"✅ SPEEDMAP: Injected running position for {injected_count} horses")

    # ==========================================
    # SPLIT OUT SCRATCHED HORSES BEFORE ANALYSIS
    # ==========================================
    scratched_rows = []
    official_scratched_set, scratch_source, conflicts_ignored_count = resolve_official_scratched_set(
        scratched_set,
        v2_scratched_set,
        v1_available=v1_scratchings_available,
        v2_available=v2_scratchings_available,
    )
    logger.info(
        "scratch_import_precedence explicit_v1_scratch_count=%s v2_scratch_count=%s conflicts_ignored_count=%s source=%s",
        len(scratched_set or set()),
        len(v2_scratched_set or set()),
        conflicts_ignored_count,
        scratch_source,
    )

    active_rows = []
    # The form CSV has one row per past start, so a scratched horse appears
    # many times. Save it once.
    scratched_keys = set()
    for row in parsed_csv:
        try:
            horse_num = int(str(row.get('horse number', '')).strip())
            race_num = int(str(row.get('race number', '')).strip())
        except (ValueError, TypeError):
            active_rows.append(row)
            continue

        row_key = (race_num, horse_num)
        if scratch_source in {'v1_scratchings', 'v2_updates_scratchings'}:
            row_is_scratched = row_key in official_scratched_set
        else:
            row_is_scratched = compute_is_scratched_final(row)

        if row_is_scratched:
            if row_key in scratched_keys:
                continue
            scratched_keys.add(row_key)
            scratched_rows.append(row)
            logger.info(f"✂️  Scratched: {row.get('horse name')} R{race_num} #{horse_num} source={scratch_source}")
        else:
            active_rows.append(row)
    parsed_csv = active_rows
    logger.info(f"✅ {len(scratched_rows)} scratched horses removed before analysis")

    # Rebuild CSV with active horses only
    csv_data = rebuildCSV(parsed_csv)
    logger.info("✅ Rebuilt CSV with API data injection")

    # Run the analyzer
    analysis_results = run_analyzer(csv_data, track_condition, is_advanced,
                                    strike_rate_data=strike_rate_data)
    
    if not analysis_results:
        raise Exception("No results returned from analyzer")
    
    # Create meeting record
    meeting = Meeting(
        user_id=user_id,
        meeting_name=filename.replace('.csv', ''),
        csv_data=csv_data,
        puntingform_id=puntingform_id,
        auto_imported=puntingform_id is not None,
        rail_position=rail_position
    )
    db.session.add(meeting)
    db.session.flush()

    # Group results by race
    races_data = {}
    for result in analysis_results:
        race_num = result['horse'].get('race number', '0')
        if not race_num or not str(race_num).isdigit():
            continue
        if race_num not in races_data:
            races_data[race_num] = []
        races_data[race_num].append(result)

    # Create race and horse records
    for race_num, horses_results in races_data.items():
        first_horse = horses_results[0]['horse'] if horses_results else {}
        
        race = Race(
            meeting_id=meeting.id,
            race_number=int(race_num) if race_num else 0,
            distance=first_horse.get('distance', ''),
            race_class=first_horse.get('class restrictions', ''),
            track_condition=track_condition,
            speed_maps_json=extract_race_speed_maps(speed_maps_data, race_num),
            ratings_json=extract_race_ratings(ratings_data, race_num),
            sectionals_json=extract_race_sectionals(sectionals_data, race_num) if sectionals_data else None,
            scored_rail_position=rail_position,
            scored_at=datetime.utcnow(),
        )
        db.session.add(race)
        db.session.flush()

        race_predictions = []
        for result in horses_results:
            horse_data = result['horse']
            
            horse = Horse(
                race_id=race.id,
                horse_name=horse_data.get('horse name', 'Unknown'),
                barrier=_barrier_number(horse_data),
                weight=float(horse_data.get('horse weight', 0)) if horse_data.get('horse weight') else None,
                jockey=horse_data.get('horse jockey', ''),
                trainer=horse_data.get('horse trainer', ''),
                form=horse_data.get('horse last10', ''),
                csv_data=horse_data,
                is_scratched=False
            )
            db.session.add(horse)
            db.session.flush()

            base_score = result.get('adjustedScore', result.get('score', 0))
            running_position = horse_data.get('runningposition', '')
            rail_pos = rail_position

            if running_position and rail_pos:
                base_score = apply_track_bias(base_score, running_position, rail_pos, 0)

            prediction = Prediction(
                horse_id=horse.id,
                score=base_score,
                predicted_odds=result.get('trueOdds', ''),
                win_probability=result.get('winProbability', ''),
                performance_component=result.get('performanceComponent', ''),
                base_probability=result.get('baseProbability', ''),
                notes=result.get('notes', ''),
                **_analyzer_split_fields(result),
            )
            db.session.add(prediction)
            race_predictions.append(prediction)

        # Price off the final score (after rail bias), then log the new scores.
        reprice_race(race_predictions)
        for prediction in race_predictions:
            log_score_change(db.session, prediction, race.id, 'upload', snapshot(None))
        db.session.flush()
        race_start_utc(race, meeting, allow_network=False)

    # ==========================================
    # SAVE SCRATCHED HORSES WITH ZERO SCORES
    # ==========================================
    if scratched_rows:
        race_id_lookup = {}
        for race_num_str in races_data.keys():
            race = Race.query.filter_by(
                meeting_id=meeting.id,
                race_number=int(race_num_str)
            ).first()
            if race:
                race_id_lookup[int(race_num_str)] = race.id

        for row in scratched_rows:
            try:
                s_race_num = int(str(row.get('race number', '')).strip())
            except (ValueError, TypeError):
                continue

            race_id = race_id_lookup.get(s_race_num)
            if not race_id:
                race = Race.query.filter_by(
                    meeting_id=meeting.id,
                    race_number=s_race_num
                ).first()
                if not race:
                    continue
                race_id = race.id

            s_horse = Horse(
                race_id=race_id,
                horse_name=row.get('horse name', 'Unknown'),
                barrier=int(row.get('horse barrier', 0)) if row.get('horse barrier') else None,
                weight=float(row.get('horse weight', 0)) if row.get('horse weight') else None,
                jockey=row.get('horse jockey', ''),
                trainer=row.get('horse trainer', ''),
                form=row.get('horse last10', ''),
                csv_data=row,
                is_scratched=True
            )
            db.session.add(s_horse)
            db.session.flush()

            s_prediction = Prediction(
                horse_id=s_horse.id,
                score=0.0,
                predicted_odds='',
                win_probability='',
                performance_component='',
                base_probability='',
                notes='Scratched'
            )
            db.session.add(s_prediction)

        logger.info(f"✅ Saved {len(scratched_rows)} scratched horses with zero scores")

    logger.info(
        "scratch_import_save_counts explicit_v1_scratch_count=%s v2_scratch_count=%s conflicts_ignored_count=%s final_saved_scratched_count=%s",
        len(scratched_set or set()),
        len(v2_scratched_set or set()),
        conflicts_ignored_count,
        len(scratched_rows),
    )

    db.session.commit()

    # CLEANUP
    csv_data = None
    analysis_results = None
    races_data = None
    import gc
    gc.collect()

    return meeting

def get_meeting_results(meeting_id):
    """
    Retrieve meeting results formatted for display
    """
    meeting = Meeting.query.get_or_404(meeting_id)
    races = Race.query.filter_by(meeting_id=meeting_id).order_by(Race.race_number).all()
    
    active_components = Component.query.filter_by(is_active=True).all()
    results = {
        'meeting_name': meeting.meeting_name,
        'uploaded_at': meeting.uploaded_at,
        'races': [],
        'active_filter_components': [
            {
                'key': component.component_key or normalize_component_key(component.component_name),
                'name': component_display_name_for_key(
                    component.component_key or normalize_component_key(component.component_name),
                    component.component_name,
                ),
            }
            for component in active_components
        ]
    }
    
    components_by_key = build_active_component_lookup(active_components)
    component_keys = set(components_by_key)
    jockey_ride_counts = {}
    meeting_horses = Horse.query.join(Race).filter(Race.meeting_id == meeting_id).all()
    for horse in meeting_horses:
        jockey = horse.jockey or ''
        if jockey:
            jockey_ride_counts[jockey] = jockey_ride_counts.get(jockey, 0) + 1

    unrated_by_race = first_starters.for_races(db.session, [race.id for race in races])

    for race in races:
        horses = Horse.query.filter_by(race_id=race.id).distinct(Horse.horse_name).all()
        # Runners our card lacks. One added to the card since the last poll is ours now.
        on_card = {clean_name(h.horse_name) for h in horses}
        unrated = [r for r in unrated_by_race.get(race.id, []) if clean_name(r['horse_name']) not in on_card]
        # What the market gives them (for value edge and stakes), and what the
        # page shows them at. The rated runners' shown chances make room for the latter.
        unrated_share = first_starters.share(unrated)
        unrated_shown = first_starters.set_chances(unrated, sum(not h.is_scratched for h in horses))
        unrated.sort(key=lambda r: -r['chance'])

        race_data = {
            'race_number': race.race_number,
            'distance': race.distance,
            'race_class': race.race_class,
            'track_condition': race.track_condition,
            'speed_maps_json': race.speed_maps_json,
            'ratings_json': race.ratings_json,
            'unrated': unrated,
            'unrated_share': unrated_share,
            'unrated_shown': unrated_shown,
            'horses': []
        }
        
        signal_top_ids = top_signal_horse_ids(horses)

        for horse in horses:
            pred = horse.prediction
            best_bet_reasons = []
            if pred:
                try:
                    win_probability_value = float(str(pred.win_probability or '0').replace('%', '').strip())
                except (ValueError, TypeError):
                    win_probability_value = 0.0

                components = parse_notes_component_matches(pred.notes)
                matched_components = [
                    {
                        'name': component_display_name_for_key(component_key, components_by_key[component_key].component_name),
                        'key': component_key,
                        'roi': components_by_key[component_key].roi_percentage,
                        'sr': components_by_key[component_key].strike_rate,
                        'appearances': components_by_key[component_key].appearances,
                    }
                    for component_key in (match['key'] for match in components.values())
                    if component_key in component_keys
                ]
                matched_components.sort(key=lambda x: x['roi'], reverse=True)
                matched_component_keys = [component['key'] for component in matched_components]

                if matched_components:
                    best_bet_reasons.append(
                        'Component: ' + ', '.join(component['name'] for component in matched_components[:2])
                    )
                    if len(matched_components) > 2:
                        best_bet_reasons[-1] += f" +{len(matched_components) - 2} more"
                if win_probability_value >= 80:
                    best_bet_reasons.append(f"High confidence: {win_probability_value:.0f}% win probability")
                if jockey_ride_counts.get(horse.jockey or '', 0) == 1:
                    best_bet_reasons.append('Jockey sole ride at meeting')

            is_best_bet = bool(best_bet_reasons) and signals_all_agree_top(horse.id, signal_top_ids)
            if is_best_bet:
                best_bet_reasons.append('Analyzer, PFAI and ML all agree top selection')
            display_odds, display_probability = first_starters.shrink_shown(
                *_analyzer_display_price(pred), 1.0 - unrated_shown)
            horse_data = {
                'horse_id': horse.id,
                'horse_name': horse.horse_name,
                'barrier': horse.barrier,
                'weight': horse.weight,
                'jockey': horse.jockey,
                'trainer': horse.trainer,
                'form': horse.form,
                'score': pred.score if pred else 0,
                'odds': display_odds,
                'win_probability': display_probability,
                'performance_component': pred.performance_component if pred else '',
                'base_probability': pred.base_probability if pred else '',
                'notes': analyzer_points.shown_notes(pred.notes, pred.points_breakdown) if pred else '',
                'ml_score': pred.ml_score if pred else None,
                # The model's stored race win probability (0-1). Distinct from
                # 'ml_win_probability', which the ML meeting view fills with the
                # formatted 110%-book display string.
                'ml_model_win_probability': getattr(pred, 'ml_win_probability', None) if pred else None,
                'is_scratched': horse.is_scratched,
                'is_best_bet': is_best_bet,
                'best_bet_reasons': best_bet_reasons if is_best_bet else [],
                'matched_component_keys': matched_component_keys if pred else [],
                'prediction': type('P', (), {
                    'score': pred.score if pred else 0,
                    'ml_score': pred.ml_score if pred else None,
                    'ml_win_probability': getattr(pred, 'ml_win_probability', None),
                    'predicted_odds': pred.predicted_odds if pred else '',
                    'win_probability': pred.win_probability if pred else '',
                    'notes': pred.notes if pred else '',
                })() if pred else None
            }
            race_data['horses'].append(horse_data)
        
        # Sort horses by score descending
        race_data['horses'].sort(key=lambda x: x['score'], reverse=True)
        first_starters.place_in_order(
            race_data['unrated'], [h for h in race_data['horses'] if not h.get('is_scratched')],
            'win_probability')
        first_starters.show_scores(race_data['unrated'], race_data['horses'], 'win_probability', 'score', 'shown_score')
        results['races'].append(race_data)
    
    return results


# ----- Routes -----
def default_landing_endpoint(user):
    """The endpoint a signed-in user lands on by default.

    Julz's account stays locked to the Budget Tracker, admins land on ML Race
    Meetings, and everyone else keeps the Meeting History page.
    """
    if is_julz(user):
        return "budget_tracker"
    if getattr(user, "is_admin", False):
        return "ml_meetings"
    return "history"


# Pages a member (an account made from an invite link) may open, and the
# read-only data calls those pages make. Members can view, never change.
MEMBER_PAGES = {
    'history',            # Race Meetings
    'view_meeting',
    'ml_meetings',        # ML Meetings
    'ml_view_meeting',
    'afl_hub',            # AFL
    'mma.mma_hub',        # UFC
}
MEMBER_DATA_CALLS = {
    'get_ladbrokes_race_map',
    'get_ladbrokes_odds',
    'get_meeting_sectionals',
    'api_ladbrokes_next_to_go',   # Next To Go banner
}
MEMBER_DATA_PREFIXES = ('/api/afl/', '/api/mma/')
MEMBER_CHAT_CALLS = {'chat', 'get_chat_history', 'new_chat_session'}


def is_member(user):
    return bool(getattr(user, 'is_authenticated', False)
                and getattr(user, 'member_only', False)
                and not getattr(user, 'is_admin', False))


def member_may_open(endpoint, path, method):
    """True if a member may make this request."""
    if endpoint in ('static', 'logout', 'login', 'signup', 'home'):
        return True
    # The chat assistant. It keeps its own admin-only limits (chat_assistant.py).
    if endpoint in MEMBER_CHAT_CALLS:
        return True
    if method not in ('GET', 'HEAD'):
        return False
    if endpoint in MEMBER_PAGES or endpoint in MEMBER_DATA_CALLS:
        return True
    return path.startswith(MEMBER_DATA_PREFIXES)


@app.before_request
def keep_members_to_their_pages():
    if not is_member(current_user):
        return None
    if member_may_open(request.endpoint or '', request.path, request.method):
        return None
    if request.path.startswith('/api/') or request.method not in ('GET', 'HEAD'):
        return jsonify({'success': False, 'error': 'Not available on your account'}), 403
    return redirect(url_for('history'))


@app.context_processor
def inject_member_flag():
    return {'member_restricted': is_member(current_user)}


@app.context_processor
def inject_default_landing():
    return {
        'default_landing_endpoint': default_landing_endpoint(current_user),
    }


@app.route("/")
def home():
    if current_user.is_authenticated:
        return redirect(url_for(default_landing_endpoint(current_user)))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute; 50 per hour", methods=["POST"])
# Also cap guesses at one account from many addresses.
@limiter.limit("20 per hour", key_func=login_username_key, methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for(default_landing_endpoint(current_user)))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()[:80]
        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))

        user = User.query.filter_by(username=username).first() if username else None

        if not user:
            # Spend the same time as a real password check, so the response
            # time does not reveal which usernames exist.
            check_password_hash(_DUMMY_PASSWORD_HASH, password)
        if not user or not user.check_password(password):
            log_security_event('login-failed', username=username)
            flash("Invalid username or password", "danger")
            return redirect(url_for("login"))

        if not user.is_active:
            log_security_event('login-deactivated', username=username)
            flash("Your account has been deactivated", "danger")
            return redirect(url_for("login"))

        # Update last login
        user.last_login = datetime.utcnow()
        db.session.commit()

        # Start from a clean session so nothing set before login carries over.
        session.clear()
        login_user(user, remember=remember)
        logger.info("SECURITY|login-ok|ip=%s|user_id=%s", client_ip(), user.id)
        if not user.is_admin:
            notify_admin_of_login(user.username)
        flash(f"Welcome back, {username}!", "success")
        return redirect(url_for(default_landing_endpoint(user)))
    
    # This handles GET requests - notice it's NOT indented under the if POST block
    return render_template("login.html")


@app.route("/signup/<token>", methods=["GET", "POST"])
@limiter.limit("10 per minute; 50 per hour", methods=["POST"])
def signup(token):
    """Finish an invite: the person picks a username and password.

    The admin sends the link from the admin panel (invites.py). The email
    address comes from the invite and cannot be changed here.
    """
    if current_user.is_authenticated:
        logout_user()
        session.clear()

    invite = invites.find_open_invite(token)
    if not invite:
        return render_template("signup.html", invite=None), 404

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        error = None
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{2,80}", username):
            error = "Username must be 2-80 letters, numbers or . _ - @"
        elif User.query.filter(func.lower(User.username) == username.lower()).first():
            error = "That username is taken. Pick another."
        elif len(password) < MIN_PASSWORD_LENGTH:
            error = f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
        elif password != confirm:
            error = "The two passwords do not match"
        elif User.query.filter(func.lower(User.email) == invite.email.lower()).first():
            error = "This email already has an account. Log in instead."
        if error:
            flash(error, "danger")
            return render_template("signup.html", invite=invite, username=username)

        user = User(username=username, email=invite.email, is_admin=False, member_only=True)
        user.set_password(password)
        user.last_login = datetime.utcnow()
        db.session.add(user)
        db.session.flush()
        invite.used_at = datetime.utcnow()
        invite.used_by_id = user.id
        db.session.commit()
        log_security_event('signup-from-invite', target=username, user_id=user.id)
        notify_admin_of_login(username, 'signed up (new account)')

        session.clear()
        login_user(user)
        flash(f"Welcome, {username}! Your account is ready.", "success")
        return redirect(url_for(default_landing_endpoint(user)))

    return render_template("signup.html", invite=invite)
    

def parse_notes_component_matches(notes):
    """Parse notes into structured component matches with stable keys.

    Existing predictions only persist analyzer notes, so this function still parses
    the saved notes text. Best Bets should consume the stable `key` values emitted
    here rather than comparing fragile display names.
    """
    parsed_components = parse_notes_components(notes)
    return {
        component_display_name_for_key(normalize_component_key(name), name): {
            'name': component_display_name_for_key(normalize_component_key(name), name),
            'legacy_name': name,
            'key': normalize_component_key(name),
            'score': score,
        }
        for name, score in parsed_components.items()
    }


def build_active_component_lookup(active_components):
    """Index active admin strategies by stable component key."""
    components_by_key = {}
    for component in active_components:
        component_key = component.component_key or normalize_component_key(component.component_name)
        # Keep the strongest configured component if duplicate aliases exist.
        existing = components_by_key.get(component_key)
        if not existing or (component.roi_percentage or 0) > (existing.roi_percentage or 0):
            components_by_key[component_key] = component
    return components_by_key


def aggregate_component_stats(all_results_data, stake=10.0):
    """
    Aggregate component statistics across all results.
    Returns dict of component_name -> {appearances, wins, places, total_score, avg_score, strike_rate, place_rate, roi}
    """
    component_stats = {}
    
    for entry in all_results_data:
        prediction = entry['prediction']
        result = entry['result']
        horse = entry['horse']
        
        if not prediction or not result:
            continue
        
        notes = prediction.notes or ''
        components = parse_notes_components(notes)
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        
        profit = (sp * stake - stake) if won else -stake
        
        if horse.csv_data:
            csv = horse.csv_data

            # ====== AGE/SEX DEMOGRAPHICS ======
            horse_age = csv.get('horse age')
            horse_sex = csv.get('horse sex')
            if horse_age and horse_sex:
                components[f"{horse_age}yo {horse_sex}"] = 1.0

            # ====== COUNTRY OF ORIGIN ======
            country = csv.get('country', '').strip()
            if country:
                components[f"Country: {country}"] = 1.0

            # ====== FORM POSITION (LAST START FINISH) ======
            form_pos_raw = csv.get('form position', '')
            try:
                form_pos = int(str(form_pos_raw).strip())
                if form_pos == 1:
                    components['Last Finish: 1st'] = 1.0
                elif form_pos <= 3:
                    components['Last Finish: 2nd-3rd'] = 1.0
                elif form_pos <= 6:
                    components['Last Finish: 4th-6th'] = 1.0
                elif form_pos <= 10:
                    components['Last Finish: 7th-10th'] = 1.0
                else:
                    components['Last Finish: 11th+'] = 1.0
            except (ValueError, TypeError):
                components['Last Finish: No Recent Form'] = 1.0

            # ====== FORM DISTANCE (LAST START vs TODAY) ======
            try:
                today_dist = int(str(csv.get('distance', '') or '').replace('m', '').strip())
                form_dist = int(str(csv.get('form distance', '') or '').replace('m', '').strip())
                dist_delta = today_dist - form_dist  # positive = stepping up

                if abs(dist_delta) <= 200:
                    components['Distance Last Start: Same (±200m)'] = 1.0
                elif dist_delta > 400:
                    components['Distance Last Start: Stepped Up 400m+'] = 1.0
                elif dist_delta > 200:
                    components['Distance Last Start: Stepped Up 200-400m'] = 1.0
                elif dist_delta < -400:
                    components['Distance Last Start: Dropped 400m+'] = 1.0
                else:
                    components['Distance Last Start: Dropped 200-400m'] = 1.0
            except (ValueError, TypeError):
                pass  # Skip if distance data missing

            # ====== WEIGHT CHANGE (LAST START vs TODAY) ======
            try:
                today_weight = float(str(csv.get('horse weight', '') or '').strip())
                form_weight = float(str(csv.get('form weight', '') or '').strip())

                # Validate sensible weight range
                if 49 <= today_weight <= 65 and 49 <= form_weight <= 65:
                    weight_delta = form_weight - today_weight  # positive = dropped weight

                    if weight_delta >= 5:
                        components['Weight Change: Dropped 5kg+'] = 1.0
                    elif weight_delta >= 3:
                        components['Weight Change: Dropped 3-5kg'] = 1.0
                    elif weight_delta >= 1:
                        components['Weight Change: Dropped 1-3kg'] = 1.0
                    elif weight_delta > -1:
                        components['Weight Change: Similar (±1kg)'] = 1.0
                    elif weight_delta > -3:
                        components['Weight Change: Up 1-3kg'] = 1.0
                    elif weight_delta > -5:
                        components['Weight Change: Up 3-5kg'] = 1.0
                    else:
                        components['Weight Change: Up 5kg+'] = 1.0
            except (ValueError, TypeError):
                pass  # Skip if weight data missing

            # ====== APPRENTICE CLAIM ======
            try:
                claim = float(str(csv.get('horse claim', '0') or '0').strip())
                if claim >= 3:
                    components['Apprentice Claim: 3kg+'] = 1.0
                elif claim >= 1:
                    components['Apprentice Claim: 1-2kg'] = 1.0
            except (ValueError, TypeError):
                pass  # No claim, skip
            # ====== WEIGHT TYPE ======
            weight_type = csv.get('weight type', '').strip()
            if weight_type:
                components[f"Weight Type: {weight_type}"] = 1.0

            # ====== SEX RESTRICTIONS ======
            sex_restrictions = csv.get('sex restrictions', '').strip()
            if sex_restrictions:
                components[f"Sex Restrictions: {sex_restrictions}"] = 1.0

            # ====== AGE RESTRICTIONS ======
            age_restrictions = csv.get('age restrictions', '').strip()
            if age_restrictions:
                components[f"Age Restrictions: {age_restrictions}"] = 1.0

            # ====== JOCKEYS CAN CLAIM ======
            can_claim = csv.get('jockeys can claim', '').strip()
            if can_claim:
                components[f"Jockeys Can Claim: {can_claim}"] = 1.0

            # ====== WEIGHT RESTRICTIONS ======
            weight_restrictions = csv.get('weight restrictions', '').strip()
            if weight_restrictions:
                components[f"Weight Restrictions: {weight_restrictions}"] = 1.0

            # ====== FORM MARGIN ======
            try:
                form_pos_check = str(csv.get('form position', '') or '').strip()
                form_margin = float(str(csv.get('form margin', '') or '').strip())
                if form_pos_check == '1':
                    if form_margin <= 0.5:
                        components['Last Start Margin: Won Short Head'] = 1.0
                    elif form_margin <= 2.0:
                        components['Last Start Margin: Won ≤2L'] = 1.0
                    elif form_margin <= 5.0:
                        components['Last Start Margin: Won 2-5L'] = 1.0
                    else:
                        components['Last Start Margin: Won 5L+'] = 1.0
                else:
                    if form_margin <= 0.5:
                        components['Last Start Margin: Beaten ≤0.5L'] = 1.0
                    elif form_margin <= 1.0:
                        components['Last Start Margin: Beaten 0.5-1L'] = 1.0
                    elif form_margin <= 2.0:
                        components['Last Start Margin: Beaten 1-2L'] = 1.0
                    elif form_margin <= 4.0:
                        components['Last Start Margin: Beaten 2-4L'] = 1.0
                    elif form_margin <= 8.0:
                        components['Last Start Margin: Beaten 4-8L'] = 1.0
                    else:
                        components['Last Start Margin: Beaten 8L+'] = 1.0
            except (ValueError, TypeError):
                pass

            # ====== FORM MEETING DATE (DAYS SINCE LAST RUN) ======
            try:
                from datetime import datetime as _dt
                form_date_raw = csv.get('form meeting date', '').strip()
                meeting_date_raw = csv.get('meeting date', '').strip()
                if form_date_raw and meeting_date_raw:
                    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y', '%d %b %Y'):
                        try:
                            form_date = _dt.strptime(form_date_raw, fmt)
                            meeting_date = _dt.strptime(meeting_date_raw, fmt)
                            days_since = (meeting_date - form_date).days
                            if days_since <= 7:
                                components['Days Since Run (Raw): ≤7'] = 1.0
                            elif days_since <= 14:
                                components['Days Since Run (Raw): 8-14'] = 1.0
                            elif days_since <= 21:
                                components['Days Since Run (Raw): 15-21'] = 1.0
                            elif days_since <= 28:
                                components['Days Since Run (Raw): 22-28'] = 1.0
                            elif days_since <= 60:
                                components['Days Since Run (Raw): 29-60'] = 1.0
                            elif days_since <= 120:
                                components['Days Since Run (Raw): 61-120'] = 1.0
                            elif days_since <= 200:
                                components['Days Since Run (Raw): 121-200'] = 1.0
                            else:
                                components['Days Since Run (Raw): 200+'] = 1.0
                            break
                        except ValueError:
                            continue
            except Exception:
                pass

            # ====== FORM OTHER RUNNERS ======
            try:
                form_runners = int(str(csv.get('form other runners', '') or '').strip())
                if form_runners >= 1:
                    if form_runners <= 7:
                        components['Last Start Field Size: Small (≤7)'] = 1.0
                    elif form_runners <= 11:
                        components['Last Start Field Size: Medium (8-11)'] = 1.0
                    elif form_runners <= 15:
                        components['Last Start Field Size: Large (12-15)'] = 1.0
                    else:
                        components['Last Start Field Size: Very Large (16+)'] = 1.0
            except (ValueError, TypeError):
                pass

            # ====== FORM PRICE ======
            try:
                form_price = float(str(csv.get('form price', '') or '').strip())
                if form_price > 0:
                    if form_price <= 2.0:
                        components['Last Start SP: ≤$2 Fav'] = 1.0
                    elif form_price <= 4.0:
                        components['Last Start SP: $2-$4'] = 1.0
                    elif form_price <= 8.0:
                        components['Last Start SP: $4-$8'] = 1.0
                    elif form_price <= 15.0:
                        components['Last Start SP: $8-$15'] = 1.0
                    elif form_price <= 30.0:
                        components['Last Start SP: $15-$30'] = 1.0
                    else:
                        components['Last Start SP: $30+'] = 1.0
            except (ValueError, TypeError):
                pass

            # ====== FORM TIME ======
            form_time = csv.get('form time', '').strip()
            if form_time:
                try:
                    form_time_val = float(form_time)
                    if form_time_val > 0:
                        components['Has Last Start Time'] = 1.0
                except (ValueError, TypeError):
                    pass

            # ====== HORSE RECORD (CAREER) ======
            horse_record = csv.get('horse record', '').strip()
            if horse_record:
                try:
                    # Format: "starts:wins-seconds-thirds" e.g. "20:5-3-2"
                    parts = horse_record.replace('-', ':').split(':')
                    if len(parts) >= 4:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts > 0:
                            career_sr = wins / starts * 100
                            if career_sr >= 40:
                                components['Career Record: Elite (40%+ SR)'] = 1.0
                            elif career_sr >= 25:
                                components['Career Record: Strong (25-40% SR)'] = 1.0
                            elif career_sr >= 15:
                                components['Career Record: Moderate (15-25% SR)'] = 1.0
                            elif career_sr >= 5:
                                components['Career Record: Low (5-15% SR)'] = 1.0
                            else:
                                components['Career Record: Poor (<5% SR)'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== HORSE RECORD DISTANCE ======
            record_dist = csv.get('horse record distance', '').strip()
            if record_dist:
                try:
                    parts = record_dist.replace('-', ':').split(':')
                    if len(parts) >= 2:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts == 0:
                            components['Distance Record: No Runs'] = 1.0
                        else:
                            sr = wins / starts * 100
                            if sr >= 33:
                                components['Distance Record: Strong (33%+)'] = 1.0
                            elif sr >= 15:
                                components['Distance Record: Moderate (15-33%)'] = 1.0
                            elif sr > 0:
                                components['Distance Record: Low (<15%)'] = 1.0
                            else:
                                components['Distance Record: No Wins'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass
            # ====== HORSE RECORD TRACK ======
            record_track = csv.get('horse record track', '').strip()
            if record_track:
                try:
                    parts = record_track.replace('-', ':').split(':')
                    if len(parts) >= 2:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts > 0:
                            sr = wins / starts * 100
                            if sr >= 33:
                                components['Track Record: Strong (33%+)'] = 1.0
                            elif sr >= 15:
                                components['Track Record: Moderate (15-33%)'] = 1.0
                            elif sr > 0:
                                components['Track Record: Low (<15%)'] = 1.0
                            else:
                                components['Track Record: No Wins'] = 1.0
                        else:
                            components['Track Record: No Runs'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== HORSE RECORD TRACK+DISTANCE ======
            record_td = csv.get('horse record track distance', '').strip()
            if record_td:
                try:
                    parts = record_td.replace('-', ':').split(':')
                    if len(parts) >= 2:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts > 0:
                            sr = wins / starts * 100
                            if sr >= 33:
                                components['Track+Dist Record: Strong (33%+)'] = 1.0
                            elif sr >= 15:
                                components['Track+Dist Record: Moderate (15-33%)'] = 1.0
                            elif sr > 0:
                                components['Track+Dist Record: Low (<15%)'] = 1.0
                            else:
                                components['Track+Dist Record: No Wins'] = 1.0
                        else:
                            components['Track+Dist Record: No Runs'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== GOING RECORDS ======
            for going, label in [
                ('horse record firm',    'Firm'),
                ('horse record good',    'Good'),
                ('horse record soft',    'Soft'),
                ('horse record heavy',   'Heavy'),
                ('horse record synthetic','Synthetic'),
            ]:
                rec = csv.get(going, '').strip()
                if rec:
                    try:
                        parts = rec.replace('-', ':').split(':')
                        if len(parts) >= 2:
                            starts = int(parts[0])
                            wins = int(parts[1])
                            if starts > 0:
                                sr = wins / starts * 100
                                if sr >= 33:
                                    components[f"{label} Record: Strong (33%+)"] = 1.0
                                elif sr >= 15:
                                    components[f"{label} Record: Moderate (15-33%)"] = 1.0
                                elif sr > 0:
                                    components[f"{label} Record: Low (<15%)"] = 1.0
                                else:
                                    components[f"{label} Record: No Wins"] = 1.0
                            else:
                                components[f"{label} Record: No Runs"] = 1.0
                    except (ValueError, TypeError, IndexError):
                        pass

            # ====== HORSE RECORD JUMPS ======
            record_jumps = csv.get('horse record jumps', '').strip()
            if record_jumps:
                try:
                    parts = record_jumps.replace('-', ':').split(':')
                    starts = int(parts[0])
                    if starts > 0:
                        components['Has Jumps Experience'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== HORSE RECORD FIRST UP ======
            record_fu = csv.get('horse record first up', '').strip()
            if record_fu:
                try:
                    parts = record_fu.replace('-', ':').split(':')
                    if len(parts) >= 2:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts > 0:
                            sr = wins / starts * 100
                            if sr >= 33:
                                components['First Up Record: Strong (33%+)'] = 1.0
                            elif sr >= 15:
                                components['First Up Record: Moderate (15-33%)'] = 1.0
                            elif sr > 0:
                                components['First Up Record: Low (<15%)'] = 1.0
                            else:
                                components['First Up Record: No Wins'] = 1.0
                        else:
                            components['First Up Record: No Runs'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== HORSE RECORD SECOND UP ======
            record_su = csv.get('horse record second up', '').strip()
            if record_su:
                try:
                    parts = record_su.replace('-', ':').split(':')
                    if len(parts) >= 2:
                        starts = int(parts[0])
                        wins = int(parts[1])
                        if starts > 0:
                            sr = wins / starts * 100
                            if sr >= 33:
                                components['Second Up Record: Strong (33%+)'] = 1.0
                            elif sr >= 15:
                                components['Second Up Record: Moderate (15-33%)'] = 1.0
                            elif sr > 0:
                                components['Second Up Record: Low (<15%)'] = 1.0
                            else:
                                components['Second Up Record: No Wins'] = 1.0
                        else:
                            components['Second Up Record: No Runs'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            # ====== HORSE LAST 10 FORM STRING ======
            last10 = csv.get('horse last10', '').strip()
            if last10:
                wins_in_10 = last10.count('1')
                places_in_10 = last10.count('2') + last10.count('3')
                if wins_in_10 >= 4:
                    components['Last 10: 4+ Wins'] = 1.0
                elif wins_in_10 >= 2:
                    components['Last 10: 2-3 Wins'] = 1.0
                elif wins_in_10 == 1:
                    components['Last 10: 1 Win'] = 1.0
                else:
                    components['Last 10: No Recent Wins'] = 1.0
                if places_in_10 >= 5:
                    components['Last 10: 5+ Places'] = 1.0
                elif places_in_10 >= 3:
                    components['Last 10: 3-4 Places'] = 1.0

            # ====== SECTIONAL ======
            sectional = csv.get('sectional', '').strip()
            if sectional:
                try:
                    sec_val = float(sectional)
                    if sec_val > 0:
                        components['Has Sectional Data'] = 1.0
                except (ValueError, TypeError):
                    pass

            # ====== IDs (existence checks only — no ROI signal expected) ======
            for id_field, label in [
                ('meeting id',    'Has Meeting ID'),
                ('race id',       'Has Race ID'),
                ('horse id',      'Has Horse ID'),
                ('horse trainer id', 'Has Trainer ID'),
                ('horse jockey id',  'Has Jockey ID'),
                ('form trainer id',  'Has Form Trainer ID'),
                ('form jockey id',   'Has Form Jockey ID'),
            ]:
                if csv.get(id_field, ''):
                    components[label] = 1.0

            # ====== START TIME ======
            start_time = csv.get('start time', '').strip()
            if start_time:
                try:
                    hour = int(start_time.split(':')[0])
                    if hour < 12:
                        components['Race Time: Morning'] = 1.0
                    elif hour < 14:
                        components['Race Time: Early Afternoon'] = 1.0
                    elif hour < 16:
                        components['Race Time: Mid Afternoon'] = 1.0
                    else:
                        components['Race Time: Late Afternoon'] = 1.0
                except (ValueError, TypeError, IndexError):
                    pass

            

            # ====== MEETING DATE ======
            meeting_date_raw = csv.get('meeting date', '').strip()
            if meeting_date_raw:
                try:
                    from datetime import datetime as _dt2
                    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y'):
                        try:
                            md = _dt2.strptime(meeting_date_raw, fmt)
                            components[f"Meeting Day: {md.strftime('%A')}"] = 1.0
                            break
                        except ValueError:
                            continue
                except Exception:
                    pass
        for component_name, score_value in components.items():
            if component_name not in component_stats:
                component_stats[component_name] = {
                    'appearances': 0,
                    'wins': 0,
                    'places': 0,
                    'total_score': 0,
                    'total_profit': 0,
                    'scores': []
                }
            
            stats = component_stats[component_name]
            stats['appearances'] += 1
            if won:
                stats['wins'] += 1
            if placed:
                stats['places'] += 1
            stats['total_score'] += score_value
            stats['total_profit'] += profit
            stats['scores'].append(score_value)
    
    # Calculate averages and rates
    for name, stats in component_stats.items():
        stats['avg_score'] = stats['total_score'] / stats['appearances'] if stats['appearances'] > 0 else 0
        stats['strike_rate'] = (stats['wins'] / stats['appearances'] * 100) if stats['appearances'] > 0 else 0
        stats['place_rate'] = (stats['places'] / stats['appearances'] * 100) if stats['appearances'] > 0 else 0
        stats['roi'] = (stats['total_profit'] / (stats['appearances'] * stake) * 100) if stats['appearances'] > 0 else 0
    
    return component_stats

def analyze_external_factors(all_results_data, races_data, stake=10.0):
    """
    Analyze external factors: jockeys, trainers, barriers, distances, tracks
    Returns dict with stats for each factor
    
    FIXED: Barriers, Distances, Track Conditions now count RACES (top picks only)
    just like Tracks do, instead of counting every horse.
    """
    
    jockeys = {}
    trainers = {}
    barriers = {'1-3': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                '4-6': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                '7-9': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                '10+': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}}
    distances = {'Sprint (≤1200m)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                 'Short (1300-1500m)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                 'Mile (1550-1700m)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                 'Middle (1800-2200m)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0},
                 'Staying (2400m+)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}}
    tracks = {}
    track_conditions = {}
    
    # Process jockeys and trainers (all horses that we picked)
    for entry in all_results_data:
        horse = entry['horse']
        result = entry['result']
        
        if not result:
            continue
        
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        # Get CSV data
        csv_data = horse.csv_data or {}
        
        # Jockey
        jockey = csv_data.get('horse jockey', '').strip()
        if jockey:
            if jockey not in jockeys:
                jockeys[jockey] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            jockeys[jockey]['runs'] += 1
            if won:
                jockeys[jockey]['wins'] += 1
            if placed:
                jockeys[jockey]['places'] += 1
            jockeys[jockey]['profit'] += profit
        
        # Trainer
        trainer = csv_data.get('horse trainer', '').strip()
        if trainer:
            if trainer not in trainers:
                trainers[trainer] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            trainers[trainer]['runs'] += 1
            if won:
                trainers[trainer]['wins'] += 1
            if placed:
                trainers[trainer]['places'] += 1
            trainers[trainer]['profit'] += profit

    # Sires Analysis (30+ appearances)
    sire_stats = {}
    for entry in all_results_data:
        horse = entry['horse']
        result = entry['result']
        
        if not result:
            continue
        
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        # Get CSV data
        csv_data = horse.csv_data or {}
        
        # Sire
        sire = csv_data.get('horse sire', '').strip()
        if sire:
            if sire not in sire_stats:
                sire_stats[sire] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            sire_stats[sire]['runs'] += 1
            if won:
                sire_stats[sire]['wins'] += 1
            if placed:
                sire_stats[sire]['places'] += 1
            sire_stats[sire]['profit'] += profit

    # Dams Analysis (30+ appearances)
    dam_stats = {}
    for entry in all_results_data:
        horse = entry['horse']
        result = entry['result']
        
        if not result:
            continue
        
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        # Get CSV data
        csv_data = horse.csv_data or {}
        
        # Dam
        dam = csv_data.get('horse dam', '').strip()
        if dam:
            if dam not in dam_stats:
                dam_stats[dam] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            dam_stats[dam]['runs'] += 1
            if won:
                dam_stats[dam]['wins'] += 1
            if placed:
                dam_stats[dam]['places'] += 1
            dam_stats[dam]['profit'] += profit
    
    # Process barriers, distances, track conditions, and tracks (TOP PICKS ONLY - by race)
    for race_key, horses in races_data.items():
        if not horses:
            continue
        
        horses_sorted = sorted(horses, key=lambda x: x['prediction'].score, reverse=True)
        top_pick = horses_sorted[0]
        
        result = top_pick['result']
        horse = top_pick['horse']
        race = top_pick['race']
        meeting = top_pick['meeting']
        
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        csv_data = horse.csv_data or {}
        
        # Barrier (top pick only)
        try:
            barrier = int(csv_data.get('horse barrier', 0))
            if barrier >= 1:
                if barrier <= 3:
                    bucket = '1-3'
                elif barrier <= 6:
                    bucket = '4-6'
                elif barrier <= 9:
                    bucket = '7-9'
                else:
                    bucket = '10+'
                barriers[bucket]['runs'] += 1
                if won:
                    barriers[bucket]['wins'] += 1
                if placed:
                    barriers[bucket]['places'] += 1
                barriers[bucket]['profit'] += profit
        except (ValueError, TypeError):
            pass
        
        # Distance (top pick only)
        try:
            dist = int(csv_data.get('distance', 0))
            if dist > 0:
                if dist <= 1200:
                    bucket = 'Sprint (≤1200m)'
                elif dist <= 1500:
                    bucket = 'Short (1300-1500m)'
                elif dist <= 1700:
                    bucket = 'Mile (1550-1700m)'
                elif dist <= 2200:
                    bucket = 'Middle (1800-2200m)'
                else:
                    bucket = 'Staying (2400m+)'
                distances[bucket]['runs'] += 1
                if won:
                    distances[bucket]['wins'] += 1
                if placed:
                    distances[bucket]['places'] += 1
                distances[bucket]['profit'] += profit
        except (ValueError, TypeError):
            pass
        
        # Track Condition (top pick only)
        condition = race.track_condition or 'Unknown'
        if condition:
            if condition not in track_conditions:
                track_conditions[condition] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            track_conditions[condition]['runs'] += 1
            if won:
                track_conditions[condition]['wins'] += 1
            if placed:
                track_conditions[condition]['places'] += 1
            track_conditions[condition]['profit'] += profit
        
        # Track (top pick only)
        meeting_name = meeting.meeting_name or ''
        if '_' in meeting_name:
            track = meeting_name.split('_')[1]
        else:
            track = meeting_name
        
        if track:
            if track not in tracks:
                tracks[track] = {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0}
            tracks[track]['runs'] += 1
            if won:
                tracks[track]['wins'] += 1
            if placed:
                tracks[track]['places'] += 1
            tracks[track]['profit'] += profit
    
    # Calculate rates for all categories
    def calc_rates(data_dict, stake):
        for key, stats in data_dict.items():
            if stats['runs'] > 0:
                stats['strike_rate'] = (stats['wins'] / stats['runs']) * 100
                stats['place_rate'] = (stats['places'] / stats['runs']) * 100
                stats['roi'] = (stats['profit'] / (stats['runs'] * stake)) * 100
            else:
                stats['strike_rate'] = 0
                stats['place_rate'] = 0
                stats['roi'] = 0
        return data_dict
    
    jockeys = calc_rates(jockeys, stake)
    trainers = calc_rates(trainers, stake)
    barriers = calc_rates(barriers, stake)
    distances = calc_rates(distances, stake)
    tracks = calc_rates(tracks, stake)
    track_conditions = calc_rates(track_conditions, stake)
    sire_stats = calc_rates(sire_stats, stake)
    dam_stats = calc_rates(dam_stats, stake)
    
    # Split jockeys into reliable (100+ runs)
    jockeys_reliable = {k: v for k, v in jockeys.items() if v['runs'] >= 100}
    jockeys_limited = {k: v for k, v in jockeys.items() if 3 <= v['runs'] < 100}

    # Sort by ROI
    jockeys_reliable = dict(sorted(jockeys_reliable.items(), key=lambda x: x[1]['roi'], reverse=True))
    jockeys_limited = dict(sorted(jockeys_limited.items(), key=lambda x: x[1]['roi'], reverse=True))

    # Split trainers into reliable (100+ runs)
    trainers_reliable = {k: v for k, v in trainers.items() if v['runs'] >= 100}
    trainers_limited = {k: v for k, v in trainers.items() if 5 <= v['runs'] < 100}

    # Sort by ROI
    trainers_reliable = dict(sorted(trainers_reliable.items(), key=lambda x: x[1]['roi'], reverse=True))
    trainers_limited = dict(sorted(trainers_limited.items(), key=lambda x: x[1]['roi'], reverse=True))

    # Filter and sort sires (100+ runs only)
    sires_reliable = {k: v for k, v in sire_stats.items() if v['runs'] >= 100}
    sires_reliable = dict(sorted(sires_reliable.items(), key=lambda x: x[1]['roi'], reverse=True))

    # Filter and sort dams (100+ runs only)
    dams_reliable = {k: v for k, v in dam_stats.items() if v['runs'] >= 100}
    dams_reliable = dict(sorted(dams_reliable.items(), key=lambda x: x[1]['roi'], reverse=True))
    print(f"DEBUG: Found {len(dams_reliable)} dams with 100+ runs")
    
    # Filter tracks with 2+ races
    tracks = {k: v for k, v in tracks.items() if v['runs'] >= 2}
    tracks = dict(sorted(tracks.items(), key=lambda x: x[1]['strike_rate'], reverse=True))
    
    return {
        'jockeys_reliable': jockeys_reliable,
        'jockeys_limited': jockeys_limited,
        'trainers_reliable': trainers_reliable,
        'trainers_limited': trainers_limited,
        'sires_reliable': sires_reliable,
        'dams_reliable': dams_reliable,
        'barriers': barriers,
        'distances': distances,
        'tracks': tracks,
        'track_conditions': track_conditions
    }
    
def analyze_race_classes(races_data, stake=10.0):
    """
    Analyze performance by race class (top picks only)
    Returns dict with stats for each class
    """
    class_stats = {}
    
    for race_key, horses in races_data.items():
        if not horses:
            continue
        
        # Sort by score to get top pick
        horses_sorted = sorted(horses, key=lambda x: x['prediction'].score, reverse=True)
        top_pick = horses_sorted[0]
        
        result = top_pick['result']
        race = top_pick['race']
        
        # Get race class
        race_class = race.race_class or 'Unknown'
        
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        # Initialize class if not seen before
        if race_class not in class_stats:
            class_stats[race_class] = {
                'runs': 0,
                'wins': 0,
                'places': 0,
                'profit': 0
            }
        
        # Update stats
        class_stats[race_class]['runs'] += 1
        if won:
            class_stats[race_class]['wins'] += 1
        if placed:
            class_stats[race_class]['places'] += 1
        class_stats[race_class]['profit'] += profit
    
    # Calculate rates
    for race_class, stats in class_stats.items():
        stats['strike_rate'] = (stats['wins'] / stats['runs'] * 100) if stats['runs'] > 0 else 0
        stats['place_rate'] = (stats['places'] / stats['runs'] * 100) if stats['runs'] > 0 else 0
        stats['roi'] = (stats['profit'] / (stats['runs'] * stake) * 100) if stats['runs'] > 0 else 0
    
    # Sort by ROI descending
    class_stats = dict(sorted(class_stats.items(), key=lambda x: x[1]['roi'], reverse=True))
    
    return class_stats
    
def analyze_class_drops(stake=10.0):
    """
    Analyze performance by class drop magnitude (ALL horses with results)
    Returns dict with stats for each class drop range
    """
    class_drop_stats = {}
    
    # Initialize all buckets from 100+ down to 0, in 10-point increments
    # Also include class rises
    buckets = ['100+', '90-99', '80-89', '70-79', '60-69', '50-59', '40-49', '30-39', 
               '20-29', '10-19', '0-9', 'Same Class', 'Rise 0-9', 'Rise 10-19', 
               'Rise 20-29', 'Rise 30+']
    
    for bucket in buckets:
        class_drop_stats[bucket] = {
            'runs': 0,
            'wins': 0,
            'places': 0,
            'profit': 0
        }
    
    # Query ALL horses with predictions AND results (regardless of if you backed them)
    all_horses = db.session.query(Horse, Prediction, Result).join(
        Prediction, Horse.id == Prediction.horse_id
    ).join(
        Result, Horse.id == Result.horse_id
    ).join(
        Race, Horse.race_id == Race.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
    ).all()
    
    for horse, prediction, result in all_horses:
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake
        
        # Parse class drop from notes
        notes = prediction.notes or ''
        class_points = None
        direction = None
        
        if 'Stepping DOWN' in notes or 'Stepping UP' in notes:
            import re
            match = re.search(r'Stepping (DOWN|UP) ([\d.]+) class points', notes)
            if match:
                direction = match.group(1)
                class_points = float(match.group(2))
        
        # Determine bucket
        if class_points is None:
            bucket = 'Same Class'
        elif direction == 'DOWN':
            if class_points >= 100:
                bucket = '100+'
            elif class_points >= 90:
                bucket = '90-99'
            elif class_points >= 80:
                bucket = '80-89'
            elif class_points >= 70:
                bucket = '70-79'
            elif class_points >= 60:
                bucket = '60-69'
            elif class_points >= 50:
                bucket = '50-59'
            elif class_points >= 40:
                bucket = '40-49'
            elif class_points >= 30:
                bucket = '30-39'
            elif class_points >= 20:
                bucket = '20-29'
            elif class_points >= 10:
                bucket = '10-19'
            else:
                bucket = '0-9'
        else:  # UP
            if class_points >= 30:
                bucket = 'Rise 30+'
            elif class_points >= 20:
                bucket = 'Rise 20-29'
            elif class_points >= 10:
                bucket = 'Rise 10-19'
            else:
                bucket = 'Rise 0-9'
        
        # Update stats
        class_drop_stats[bucket]['runs'] += 1
        if won:
            class_drop_stats[bucket]['wins'] += 1
        if placed:
            class_drop_stats[bucket]['places'] += 1
        class_drop_stats[bucket]['profit'] += profit
    
    # Calculate rates (OUTSIDE the loop - only run once after all horses processed)
    for bucket, stats in class_drop_stats.items():
        if stats['runs'] > 0:
            stats['strike_rate'] = (stats['wins'] / stats['runs']) * 100
            stats['place_rate'] = (stats['places'] / stats['runs']) * 100
            stats['roi'] = (stats['profit'] / (stats['runs'] * stake)) * 100
        else:
            stats['strike_rate'] = 0
            stats['place_rate'] = 0
            stats['roi'] = 0
    
    # Filter out buckets with no data
    class_drop_stats = {k: v for k, v in class_drop_stats.items() if v['runs'] > 0}

    del all_horses
    import gc
    gc.collect()

    return class_drop_stats
    
@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out", "info")
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    if not current_user.is_admin:
        flash("Access denied. Admin privileges required.", "danger")
        return redirect(url_for("history"))

    recent_meetings = Meeting.query\
        .order_by(Meeting.uploaded_at.desc())\
        .limit(5)\
        .all()

    # Upcoming best bets: flagged predictions with no result recorded yet
    upcoming_best_bets_count = db.session.query(Prediction).join(
        Horse, Prediction.horse_id == Horse.id
    ).outerjoin(
        Result, Result.horse_id == Horse.id
    ).filter(
        Prediction.best_bet_flagged_at.isnot(None),
        Result.id.is_(None)
    ).count()

    # Stats from the last 100 races with results
    from collections import defaultdict
    rows = db.session.query(
        Meeting.id,
        Race.race_number,
        Prediction.score,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id     == Meeting.id
    ).join(Horse,      Horse.race_id       == Race.id
    ).join(Prediction, Prediction.horse_id == Horse.id
    ).join(Result,     Result.horse_id     == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True)
    ).order_by(Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    race_map = defaultdict(list)
    race_keys = []
    for mid, rnum, score, fpos, sp in rows:
        key = (mid, rnum)
        if key not in race_map:
            race_keys.append(key)
        race_map[key].append({'score': score, 'finish_pos': fpos, 'sp': sp or 0})

    stake = 10.0
    total_races = top_pick_wins = top_pick_places = 0
    total_profit = 0.0
    for key in race_keys[:100]:
        horses = race_map[key]
        top = max(horses, key=lambda x: x['score'])
        total_races += 1
        if top['finish_pos'] in [1, 2, 3]:
            top_pick_places += 1
        if top['finish_pos'] == 1:
            top_pick_wins += 1
            total_profit += top['sp'] * stake - stake
        else:
            total_profit -= stake

    stats = {
        'last_100_strike_rate': f"{top_pick_wins / total_races * 100:.1f}%" if total_races else '—',
        'last_100_place_rate': f"{top_pick_places / total_races * 100:.1f}%" if total_races else '—',
        'last_100_roi': f"{total_profit / (total_races * stake) * 100:.1f}%" if total_races else '—',
        'races_total': len(race_keys),
    }

    # Best bets performance (flagged predictions that have results)
    best_bets_stats = None
    try:
        bb_rows = db.session.query(Prediction, Result).join(
            Horse, Prediction.horse_id == Horse.id
        ).join(
            Result, Horse.id == Result.horse_id
        ).join(
            Race, Horse.race_id == Race.id
        ).filter(
            Prediction.best_bet_flagged_at.isnot(None),
            Prediction.best_bet_flagged_at < Race.start_time_utc,
            Result.finish_position > 0,
            Race.results_incomplete.isnot(True),
        ).limit(500).all()

        if bb_rows:
            total_bets = len(bb_rows)
            wins = sum(1 for pred, res in bb_rows if res.finish_position == 1)
            total_staked = total_bets * stake
            total_return = sum(
                stake * res.sp for pred, res in bb_rows
                if res.finish_position == 1 and res.sp
            )
            profit = total_return - total_staked
            best_bets_stats = {
                'strike_rate': wins / total_bets * 100 if total_bets else 0,
                'roi': profit / total_staked * 100 if total_staked else 0,
            }
    except Exception as e:
        logger.error(f"Dashboard best_bets_stats error: {e}")

    ml_performance_stats = None
    ml_performance_windows = []
    try:
        ml_performance_windows = calculate_ml_performance_windows()
        ml_performance_stats = (
            next((w for w in ml_performance_windows if w.get('limit') == 50), None)
            or (ml_performance_windows[0] if ml_performance_windows else None)
        )
    except Exception as e:
        logger.error(f"Dashboard ML performance stats error: {e}")

    return render_template("dashboard.html",
        recent_meetings=recent_meetings,
        upcoming_best_bets_count=upcoming_best_bets_count,
        stats=stats,
        best_bets_stats=best_bets_stats,
        ml_performance_stats=ml_performance_stats,
        ml_performance_windows=ml_performance_windows,
    )



def _filter_ml_predictions(query):
    """Limit ML performance analytics to real ML scores written before the race started.

    With since_champion=1 on the request (the ML Data page sends it on every
    call), also keep only races the current champion scored, so no section
    mixes its record with the models it replaced. The query must already join
    Race.
    """
    query = query.filter(Prediction.ml_score.isnot(None), ml_pre_race_clause(Prediction, Race))
    return _limit_to_champion_if_asked(query)


def _limit_to_champion_if_asked(query):
    """Apply the current champion's start when the request asks for it."""
    from flask import has_request_context
    if not has_request_context():
        return query
    since = _since_champion_arg()
    return _filter_races_scored_since(query, since) if since else query

def current_champion_since():
    """When the live champion model was promoted, or None when there is no champion.

    The ML Data page's results (overview tiles, cumulative P&L, monthly table)
    count only races this champion scored, so its own record is not mixed with
    the models it replaced.
    """
    try:
        value = db.session.execute(text(
            "SELECT promoted_at FROM backtest_best_model WHERE is_active IS TRUE "
            "AND promoted_at IS NOT NULL ORDER BY promoted_at DESC LIMIT 1")).scalar()
    except Exception:
        db.session.rollback()
        return None
    if isinstance(value, str):  # SQLite returns text
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


def _filter_races_scored_since(query, since):
    """Keep races that start after `since` and where no runner's ML score is older than it.

    A race is counted whole or not at all, so its top pick always comes from
    one model. The query must already join Race.
    """
    old_scores = db.session.query(Horse.race_id).join(
        Prediction, Prediction.horse_id == Horse.id).filter(Prediction.ml_scored_at < since)
    return query.filter(Race.start_time_utc >= since, ~Race.id.in_(old_scores))


def _since_champion_arg():
    """The current champion's start when the request asks for since_champion=1, else None."""
    if request.args.get('since_champion') == '1':
        return current_champion_since()
    return None


def _join_ml_predictions_for_race_ids(query):
    """Limit race-id discovery to races with ML scores written before the race started
    (and, with since_champion=1, to races the current champion scored)."""
    query = query.join(Prediction, Prediction.horse_id == Horse.id).filter(
        Prediction.ml_score.isnot(None), ml_pre_race_clause(Prediction, Race)
    )
    return _limit_to_champion_if_asked(query)

def _build_ml_performance_race_results(track_filter="", date_from="", date_to="", since=None):
    """Return settled ML race results ordered exactly like the Machine Learning page.

    since: count only races the champion promoted at that time scored
    (see _filter_races_scored_since).
    """
    params = {}
    filters = []
    if since:
        filters.append("rc.start_time_utc >= :since AND NOT EXISTS (SELECT 1 FROM horses h3 "
                       "JOIN predictions p3 ON p3.horse_id = h3.id "
                       "WHERE h3.race_id = rc.id AND p3.ml_scored_at < :since)")
        params["since"] = since
    if track_filter:
        filters.append("LOWER(m.meeting_name) LIKE :track_filter")
        params["track_filter"] = f"%{track_filter.lower()}%"
    if date_from:
        filters.append("m.uploaded_at >= :date_from")
        params["date_from"] = date_from
    if date_to:
        filters.append("m.uploaded_at <= :date_to")
        params["date_to"] = date_to
    extra_where = " AND " + " AND ".join(filters) if filters else ""

    sql = f"""
        SELECT
            rc.id AS race_id,
            m.date AS meeting_date,
            m.uploaded_at AS meeting_uploaded_at,
            rc.race_number,
            rc.start_time_utc,
            MAX(r.recorded_at) OVER (PARTITION BY rc.id) AS latest_result_at,
            p.score AS analyzer_score,
            p.ml_score,
            h.id AS horse_id,
            r.finish_position,
            r.sp,
            r.place_bsp,
            s.starters
        FROM predictions p
        JOIN horses h ON h.id = p.horse_id
        JOIN races rc ON rc.id = h.race_id
        JOIN meetings m ON m.id = rc.meeting_id
        JOIN results r ON r.horse_id = h.id
        JOIN (SELECT h2.race_id, COUNT(*) AS starters FROM horses h2
              JOIN results r2 ON r2.horse_id = h2.id WHERE r2.finish_position > 0
              GROUP BY h2.race_id) s ON s.race_id = rc.id
        WHERE p.ml_score IS NOT NULL
          AND {ml_pre_race_sql('p', 'rc')}
          AND rc.results_incomplete IS NOT TRUE
          AND COALESCE(h.is_scratched, FALSE) = FALSE
          AND r.finish_position IS NOT NULL
          AND r.finish_position > 0
          AND r.sp IS NOT NULL
          {extra_where}
    """
    try:
        rows = db.session.execute(text(sql), params).fetchall()
    except Exception:
        # Before bsp_import has added results.place_bsp there is no place price.
        db.session.rollback()
        rows = db.session.execute(text(sql.replace('r.place_bsp', 'NULL AS place_bsp')), params).fetchall()

    from collections import defaultdict
    races = defaultdict(list)
    for row in rows:
        races[row.race_id].append(row)

    race_results = []
    for race_id, horses in races.items():
        if not horses:
            continue
        top_a = max(horses, key=lambda x: x.analyzer_score or 0)
        top_m = max(horses, key=lambda x: x.ml_score or 0)
        sort_value = top_m.meeting_date or top_m.latest_result_at or top_m.meeting_uploaded_at
        sort_key = sort_value.isoformat() if hasattr(sort_value, 'isoformat') else str(sort_value or '')
        race_results.append({
            'race_id': race_id,
            'race_number': top_m.race_number or 0,
            'sort_key': sort_key,
            'top_analyzer_horse_id': top_a.horse_id,
            'top_ml_horse_id': top_m.horse_id,
            'finish_position': top_m.finish_position,
            'sp': float(top_m.sp or 0),
            # Betfair place SP and whether the place bet won (3 places for 8+
            # runners, 2 for 5-7), for the $10 place bet on the same pick.
            'place_bsp': float(top_m.place_bsp) if top_m.place_bsp and top_m.place_bsp > 1 else None,
            'bf_placed': top_m.finish_position <= place_bet.places_paid(int(top_m.starters or 0)),
            'start': top_m.start_time_utc,
        })

    # Until the monthly Betfair file arrives, the last Ladbrokes fixed place
    # price before the jump stands in for the place price.
    unpriced = [{'race_id': r['race_id'], 'horse_id': r['top_ml_horse_id'], 'start': r['start']}
                for r in race_results if not r['place_bsp']]
    ladbrokes = place_bet.ladbrokes_place_prices(db.session, unpriced)
    for r in race_results:
        r['ladbrokes_place'] = None if r['place_bsp'] else ladbrokes.get(r['top_ml_horse_id'])

    race_results.sort(
        key=lambda r: (
            bool(r['sort_key']),
            r['sort_key'],
            r['race_number'],
            r['race_id'],
        ),
        reverse=True,
    )
    return race_results


ML_STORED_PROBABILITY_COLUMNS = [
    'ml_win_probability',
    'ml_probability',
    'ml_assessed_win_probability',
    'ml_calibrated_win_probability',
    'calibrated_ml_probability',
    'win_probability_ml',
]


def _existing_prediction_probability_column(candidates):
    """Return the first existing predictions probability column from candidates.

    The Prediction model only declares the Analyzer-generated ``win_probability``
    column today.  Some deployed databases may add a canonical stored ML
    probability before the model class is updated, so this helper inspects the
    physical table and lets ML staking reuse that stored field whenever present.
    """
    try:
        inspector = sa_inspect(db.engine)
        columns = {col['name'] for col in inspector.get_columns('predictions')}
    except Exception:
        columns = set(getattr(Prediction, '__table__').columns.keys())
    for column in candidates:
        if column in columns:
            return column
    return None


def _parse_probability_percent(value):
    """Parse stored probability values into a 0..1 float."""
    try:
        if value is None:
            return None
        if isinstance(value, str):
            value = value.replace('%', '').strip()
        prob = float(value)
        if prob > 1:
            prob /= 100.0
        return max(0.0, min(prob, 1.0))
    except (TypeError, ValueError):
        return None


def _staking_strategy_definitions():
    return [
        {'key': 'flat_10', 'name': 'Flat $10 stake', 'type': 'flat', 'amount': 10.0},
        {'key': 'win_10', 'name': 'Stake to win $10 profit', 'type': 'target_profit', 'profit': 10.0},
        {'key': 'flat_1_pct', 'name': 'Flat 1% bankroll', 'type': 'bankroll_pct', 'pct': 0.01},
        {'key': 'flat_2_pct', 'name': 'Flat 2% bankroll', 'type': 'bankroll_pct', 'pct': 0.02},
        {'key': 'quarter_kelly', 'name': 'Quarter Kelly', 'type': 'kelly', 'fraction': 0.25},
        {'key': 'one_third_kelly', 'name': 'One-third Kelly', 'type': 'kelly', 'fraction': 1/3},
        {'key': 'half_kelly', 'name': 'Half Kelly', 'type': 'kelly', 'fraction': 0.5},
        {'key': 'full_kelly', 'name': 'Full Kelly', 'type': 'kelly', 'fraction': 1.0},
        {'key': 'quarter_kelly_cap_2', 'name': 'Quarter Kelly capped at 2% bankroll', 'type': 'kelly', 'fraction': 0.25, 'cap_pct': 0.02},
        {'key': 'half_kelly_cap_2', 'name': 'Half Kelly capped at 2% bankroll', 'type': 'kelly', 'fraction': 0.5, 'cap_pct': 0.02},
        {'key': 'full_kelly_cap_5', 'name': 'Full Kelly capped at 5% bankroll', 'type': 'kelly', 'fraction': 1.0, 'cap_pct': 0.05},
    ]


def _normalise_probability_fraction(probability):
    """Return probability as a 0..1 fraction, accepting stored percentages defensively."""
    try:
        if probability is None:
            return None
        if isinstance(probability, str):
            probability = probability.replace('%', '').strip()
        p = float(probability)
    except (TypeError, ValueError):
        return None
    if p > 1.0:
        p /= 100.0
    return max(0.0, min(p, 1.0))


def calculate_kelly_fraction(probability, decimal_odds):
    """Return full Kelly bankroll fraction for decimal odds; negative means no edge."""
    p = _normalise_probability_fraction(probability)
    try:
        odds = float(decimal_odds)
    except (TypeError, ValueError):
        return 0.0
    if p is None:
        return 0.0
    b = odds - 1.0
    if p <= 0 or odds <= 1 or b <= 0:
        return 0.0
    return ((b * p) - (1.0 - p)) / b


def _staking_stake(strategy, pre_race_bankroll, selection, minimum_stake=0.0, maximum_stake=None):
    """Calculate the final capped stake from one local pre-race bankroll.

    All strategy calculations intentionally use ``pre_race_bankroll`` and the
    returned value is the actual stake placed after every cap has been applied.
    Kelly strategies use ``kelly_probability`` when supplied, leaving every
    non-Kelly staking strategy on its original stake-sizing input.
    """
    sp = float(selection.get('sp') or 0)
    bankroll = max(0.0, float(pre_race_bankroll or 0.0))
    if bankroll <= 0:
        return 0.0, None

    full_kelly_fraction = None
    if strategy['type'] == 'flat':
        stake = min(10.0, bankroll)
    elif strategy['type'] == 'target_profit':
        if sp <= 1:
            return 0.0, full_kelly_fraction
        stake = min(10.0 / (sp - 1.0), bankroll)
    elif strategy['type'] == 'bankroll_pct':
        stake = bankroll * strategy['pct']
    else:
        if sp <= 1:
            return 0.0, full_kelly_fraction
        full_kelly_fraction = max(0.0, calculate_kelly_fraction(selection.get('kelly_probability', selection.get('probability')), sp))
        if full_kelly_fraction == 0:
            return 0.0, full_kelly_fraction
        fraction = full_kelly_fraction * strategy.get('fraction', 1.0)
        if strategy.get('cap_pct') is not None:
            fraction = min(fraction, strategy['cap_pct'])
        stake = bankroll * fraction

    if maximum_stake is not None:
        stake = min(stake, float(maximum_stake))
    if stake < minimum_stake:
        return 0.0, full_kelly_fraction
    stake = max(0.0, min(stake, bankroll))
    return stake, full_kelly_fraction


def _assert_staking_replay_invariants(result, starting_bankroll):
    """Fail fast rather than return impossible staking summaries."""
    for strategy in result.get('strategies', []):
        key = strategy.get('key')
        curve = strategy.get('curve') or []
        max_pre_race_bankroll = float(starting_bankroll or 0.0)
        for point in curve:
            pre = float(point.get('bankroll_before') or 0.0)
            stake = float(point.get('stake') or 0.0)
            max_pre_race_bankroll = max(max_pre_race_bankroll, pre)
            if stake < -0.005 or stake - pre > 0.005:
                raise ValueError(f"Staking invariant failed for {key}: stake {stake} outside 0..{pre}")
            if float(point.get('bankroll') or 0.0) < -0.005:
                raise ValueError(f"Staking invariant failed for {key}: bankroll below zero")
            if key == 'flat_1_pct' and abs(stake - (pre * 0.01)) > 0.015:
                raise ValueError(f"Staking invariant failed for {key}: stake is not 1% of pre-race bankroll")
            if key == 'flat_2_pct' and abs(stake - (pre * 0.02)) > 0.015:
                raise ValueError(f"Staking invariant failed for {key}: stake is not 2% of pre-race bankroll")
            cap = {'quarter_kelly_cap_2': 0.02, 'half_kelly_cap_2': 0.02, 'full_kelly_cap_5': 0.05}.get(key)
            if cap is not None and pre > 0 and stake - (pre * cap) > 0.015:
                raise ValueError(f"Staking invariant failed for {key}: capped Kelly stake exceeds cap")
        stake_history = strategy.get('stake_history') or []
        stake_values = [float(row.get('stake') or 0.0) for row in stake_history]
        profit_values = [float(row.get('profit_loss') or 0.0) for row in stake_history]
        expected_total_staked = round(sum(stake_values), 2)
        expected_largest_stake = round(max(stake_values) if stake_values else 0.0, 2)
        expected_average_stake = round((sum(stake_values) / len(stake_values)) if stake_values else 0.0, 2)
        avg_profit = sum(profit_values) / len(profit_values) if profit_values else 0.0
        expected_volatility = round(math.sqrt(sum((profit - avg_profit) ** 2 for profit in profit_values) / len(profit_values)) if profit_values else 0.0, 2)
        if abs(float(strategy.get('total_staked') or 0.0) - expected_total_staked) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: total staked does not match replay stake history")
        if abs(float(strategy.get('largest_individual_stake') or 0.0) - expected_largest_stake) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: largest stake does not match replay stake history")
        if abs(float(strategy.get('average_stake') or 0.0) - expected_average_stake) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: average stake does not match replay stake history")
        if abs(float(strategy.get('volatility') or 0.0) - expected_volatility) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: volatility does not match replay profit/loss history")
        if float(strategy.get('average_stake') or 0.0) - float(strategy.get('largest_individual_stake') or 0.0) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: average stake exceeds largest stake")
        if float(strategy.get('largest_individual_stake') or 0.0) - max_pre_race_bankroll > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: largest stake exceeds max pre-race bankroll")
        expected_peak_bankroll = round(max([float(starting_bankroll or 0.0)] + [float(point.get('bankroll') or 0.0) for point in curve]), 2)
        if abs(float(strategy.get('peak_bankroll') or 0.0) - expected_peak_bankroll) > 0.005:
            raise ValueError(f"Staking invariant failed for {key}: peak bankroll does not match replay curve")
        for row in strategy.get('largest_stakes') or []:
            row_stake = float(row.get('stake') or 0.0)
            row_bankroll = float(row.get('bankroll') or 0.0)
            expected_pct = round((row_stake / row_bankroll * 100.0) if row_bankroll else 0.0, 4)
            if abs(float(row.get('stake_bankroll_pct') or 0.0) - expected_pct) > 0.005:
                raise ValueError(f"Staking invariant failed for {key}: largest stake percentage does not match pre-bet bankroll")
        expected_profit = float(strategy.get('final_bankroll') or 0.0) - float(starting_bankroll or 0.0)
        if abs(float(strategy.get('total_profit') or 0.0) - expected_profit) > 0.015:
            raise ValueError(f"Staking invariant failed for {key}: total profit does not reconcile to bankroll")

def replay_staking_strategies(selections, starting_bankroll=10000.0, minimum_stake=0.0, maximum_stake=None, probability_source='Assessed win probability', probability_source_field=None, probability_input='Original assessed probability'):
    """Replay chronological selections through every canonical staking strategy."""
    ordered = sorted(selections, key=lambda s: (s.get('sort_key') or '', s.get('race_number') or 0, s.get('race_id') or 0))
    strategies = _staking_strategy_definitions()
    days = 0
    if len(ordered) >= 2:
        try:
            d0 = datetime.fromisoformat(str(ordered[0].get('sort_key'))[:10]).date()
            d1 = datetime.fromisoformat(str(ordered[-1].get('sort_key'))[:10]).date()
            days = max((d1 - d0).days, 0)
        except Exception:
            days = 0
    results = []
    for strat in strategies:
        bankroll = float(starting_bankroll)
        peak = bankroll
        max_dd = 0.0
        stake_history=[]; curve=[]; wins=0; bets=0; losing=winning=max_losing=max_winning=0; largest_stakes=[]
        for i, sel in enumerate(ordered, start=1):
            bankroll_before = max(0.0, bankroll)
            stake, kelly_fraction = _staking_stake(strat, bankroll_before, sel, minimum_stake, maximum_stake)
            won = sel.get('finish_position') == 1
            sp = float(sel.get('sp') or 0)
            if won:
                post_race_bankroll = bankroll_before - stake + stake * sp
            else:
                post_race_bankroll = bankroll_before - stake
            bankroll = max(0.0, post_race_bankroll)
            profit = bankroll - bankroll_before
            if stake > 0:
                stake_history.append({
                    'stake': stake,
                    'profit_loss': profit,
                    'bankroll_before': bankroll_before,
                    'bankroll_after': bankroll,
                })
                bets += 1
                largest_stakes.append({
                    'bet': i,
                    'stake': round(stake, 2),
                    'bankroll': round(bankroll_before, 2),
                    'stake_bankroll_pct': round((stake / bankroll_before * 100.0) if bankroll_before else 0.0, 4),
                    'kelly_fraction': round(kelly_fraction, 6) if kelly_fraction is not None else None,
                    'race_id': sel.get('race_id'),
                    'race_number': sel.get('race_number'),
                    'sort_key': sel.get('sort_key'),
                    'sp': round(float(sel.get('sp') or 0), 4),
                    'probability': round(_normalise_probability_fraction(sel.get('probability')) or 0.0, 6),
                    'kelly_probability': round(_normalise_probability_fraction(sel.get('kelly_probability', sel.get('probability'))) or 0.0, 6),
                    'finish_position': sel.get('finish_position'),
                })
            if stake > 0 and won:
                wins += 1; winning += 1; losing = 0
            elif stake > 0:
                losing += 1; winning = 0
            max_losing=max(max_losing, losing); max_winning=max(max_winning, winning)
            peak=max(peak, bankroll)
            dd = ((peak-bankroll)/peak*100) if peak else 0.0
            max_dd=max(max_dd, dd)
            curve.append({'bet': i, 'bankroll': round(bankroll, 2), 'bankroll_before': round(bankroll_before, 2), 'stake': round(stake, 2), 'profit': round(profit, 2)})
        n=bets; final=bankroll; total_profit=final-float(starting_bankroll)
        stake_values = [row['stake'] for row in stake_history]
        profit_values = [row['profit_loss'] for row in stake_history]
        total_staked = sum(stake_values)
        largest_individual_stake = max(stake_values) if stake_values else 0.0
        average_stake = (total_staked / len(stake_values)) if stake_values else 0.0
        largest_stakes = sorted(largest_stakes, key=lambda r: r['stake'], reverse=True)[:5]
        avg_profit = sum(profit_values)/len(profit_values) if profit_values else 0.0
        variance = sum((x-avg_profit)**2 for x in profit_values)/len(profit_values) if profit_values else 0.0
        volatility = math.sqrt(variance)
        cagr = 0.0
        if days > 0 and final > 0 and starting_bankroll > 0:
            # Annualising a short-window return can raise the growth multiple to an
            # enormous exponent (e.g. an 80x return over 2 days -> exponent ~183),
            # which overflows a float via **.  Compute via log/exp instead and clamp
            # the exponent so extreme short backtests degrade to a large finite
            # percentage rather than crashing.
            scaled_log_growth = math.log(final / starting_bankroll) * (365.25 / days)
            cagr = (math.exp(min(scaled_log_growth, 700.0)) - 1) * 100
        risk_adjusted = (total_profit / max_dd) if max_dd > 0 else (total_profit if total_profit > 0 else 0.0)
        results.append({
            'key': strat['key'], 'name': strat['name'], 'final_bankroll': round(final,2), 'peak_bankroll': round(peak,2), 'total_profit': round(total_profit,2),
            'roi': round((total_profit/total_staked*100) if total_staked else 0.0,2), 'cagr': round(cagr,2), 'maximum_drawdown': round(max_dd,2),
            'largest_losing_streak': max_losing, 'largest_winning_streak': max_winning, 'largest_individual_stake': round(largest_individual_stake,2),
            'average_stake': round(average_stake,2), 'number_of_bets': n, 'number_of_winning_bets': wins,
            'strike_rate': round((wins/n*100) if n else 0.0,2), 'return_on_turnover': round((total_profit/total_staked*100) if total_staked else 0.0,2),
            'volatility': round(volatility,2), 'bankroll_growth_multiple': round((final/starting_bankroll) if starting_bankroll else 0.0,4),
            'total_staked': round(total_staked,2), 'risk_adjusted_return': round(risk_adjusted,4), 'largest_stakes': largest_stakes, 'stake_history': stake_history, 'curve': curve,
        })
    winners = {
        'highest_final_bankroll': max(results, key=lambda r: r['final_bankroll']) if results else None,
        'highest_profit': max(results, key=lambda r: r['total_profit']) if results else None,
        'best_risk_adjusted_return': max(results, key=lambda r: r['risk_adjusted_return']) if results else None,
        'smallest_maximum_drawdown': min(results, key=lambda r: r['maximum_drawdown']) if results else None,
    }
    summary = ''
    if results:
        fb = winners['highest_final_bankroll']['name']; dd = winners['smallest_maximum_drawdown']['name']
        if fb == dd:
            summary = f"Based on all historical selections, {fb} produced the highest ending bankroll and the lowest drawdown."
        elif fb == 'Flat $10 stake' and all(winners['highest_final_bankroll']['final_bankroll'] >= r['final_bankroll'] for r in results if 'Kelly' in r['name']):
            summary = 'Flat $10 staking outperformed all Kelly methods.'
        else:
            summary = f"Based on all historical selections, {fb} produced the highest ending bankroll while {dd} produced the lowest drawdown."
    payload = {
        'starting_bankroll': starting_bankroll, 'settings': {'probability_source': probability_source, 'probability_source_field': probability_source_field or probability_source, 'probability_input': probability_input, 'odds_source': 'Historical SP', 'kelly_formula': 'f = ((decimal_odds - 1) * p - (1 - p)) / (decimal_odds - 1)', 'bankroll': starting_bankroll, 'kelly_cap': 'Per strategy: uncapped, 2%, or 5%', 'minimum_stake': minimum_stake, 'maximum_stake': maximum_stake},
        'strategies': results, 'winners': {k: {'key': v['key'], 'name': v['name'], 'value': v.get({'highest_final_bankroll':'final_bankroll','highest_profit':'total_profit','best_risk_adjusted_return':'risk_adjusted_return','smallest_maximum_drawdown':'maximum_drawdown'}[k])} for k,v in winners.items() if v}, 'summary': summary,
    }
    _assert_staking_replay_invariants(payload, starting_bankroll)
    return payload


def _build_analyzer_staking_selections(track_filter='', min_score_filter=None, date_from='', date_to='', limit_param='all'):
    """Compatibility wrapper around the canonical Analyzer selection helper."""
    return _build_canonical_analyzer_selections(track_filter, min_score_filter, date_from, date_to, limit_param)


def _build_ml_staking_selections(track_filter='', date_from='', date_to='', limit_param='all'):
    base = _build_ml_performance_race_results(track_filter, date_from, date_to)
    if limit_param != 'all':
        base = base[:(int(limit_param) if str(limit_param).isdigit() else 200)]
    race_ids = [r['race_id'] for r in base]
    if not race_ids:
        return [], 'derived from ML 110% market probabilities', {'stored': 0, 'derived': 0}

    stored_probability_column = _existing_prediction_probability_column(ML_STORED_PROBABILITY_COLUMNS)
    stored_select = f", p.{stored_probability_column} AS stored_probability" if stored_probability_column else ", NULL AS stored_probability"
    ml_probability_sql = text(f"""
        SELECT rc.id AS race_id,
               p.ml_score,
               h.id AS horse_id
               {stored_select}
        FROM predictions p
        JOIN horses h ON h.id = p.horse_id
        JOIN races rc ON rc.id = h.race_id
        WHERE rc.id IN :race_ids
          AND p.ml_score IS NOT NULL
          AND {ml_pre_race_sql('p', 'rc')}
          AND COALESCE(h.is_scratched, FALSE) = FALSE
    """).bindparams(bindparam('race_ids', expanding=True))
    rows = db.session.execute(ml_probability_sql, {'race_ids': race_ids}).fetchall()

    from collections import defaultdict
    by = defaultdict(list)
    for row in rows:
        by[row.race_id].append({
            'ml_score': row.ml_score,
            'horse_id': row.horse_id,
            'stored_probability': getattr(row, 'stored_probability', None),
        })

    from ml_predict import PROBABILITY_SOURCE_MODEL

    out = []
    source_counts = {'stored': 0, 'derived': 0}
    for r in base:
        runners = by.get(r['race_id'], [])
        idx = next((i for i, h in enumerate(runners) if h['horse_id'] == r['top_ml_horse_id']), None)
        if idx is None:
            continue
        # The stored probabilities are the model's own race book, renormalised
        # over the runners still in the race. Only a race scored before they
        # were stored falls back to the share-of-ml_score book, and is counted
        # as derived so the response says how much of the replay rests on it.
        book = _derive_ml_race_book(
            runners, lambda h: h['ml_score'],
            probability_getter=lambda h: _parse_probability_percent(h.get('stored_probability')),
        )
        if idx not in book:
            continue
        if book[idx]['probability_source'] == PROBABILITY_SOURCE_MODEL:
            source_counts['stored'] += 1
            probability_source_field = f'predictions.{stored_probability_column}'
        else:
            source_counts['derived'] += 1
            probability_source_field = 'derived from ML 110% market probabilities'
        out.append({
            **r,
            'probability': book[idx]['ml_probability_110'],
            'kelly_probability': book[idx]['ml_fair_probability'],
            'probability_source_field': probability_source_field,
        })

    if stored_probability_column and source_counts['derived']:
        source = f'predictions.{stored_probability_column} where populated; derived from ML 110% market probabilities otherwise'
    elif stored_probability_column:
        source = f'predictions.{stored_probability_column}'
    else:
        source = 'derived from ML 110% market probabilities'
    return out, source, source_counts


def _summarise_ml_performance_races(race_results):
    """Summarise ML top-pick performance using $10 win-bet stakes."""
    stake = 10.0
    selections = len(race_results)
    wins = sum(1 for r in race_results if r['finish_position'] == 1)
    places = sum(1 for r in race_results if r['finish_position'] in [1, 2, 3])
    winning_sps = [r['sp'] for r in race_results if r['finish_position'] == 1 and r['sp']]
    total_return = sum(r['sp'] * stake for r in race_results if r['finish_position'] == 1)
    total_stake = float(selections) * stake
    total_profit = total_return - total_stake
    strike_rate = (wins / selections * 100) if selections else 0.0
    place_rate = (places / selections * 100) if selections else 0.0
    roi = (total_profit / total_stake * 100) if total_stake else 0.0
    agree = sum(1 for r in race_results if r['top_analyzer_horse_id'] == r['top_ml_horse_id'])

    # $10 place bet on the same pick. A loss is -$10 whatever the price. A
    # place pays at Betfair place SP after commission, or at the Ladbrokes
    # fixed place price until the Betfair file arrives. A place with neither
    # price is left out until one arrives.
    place_bets, place_profit, place_waiting, place_prices = 0, 0.0, 0, []
    for r in race_results:
        # Average only the prices that were actually paid out.
        price = r.get('place_bsp') or r.get('ladbrokes_place')
        if price and r.get('bf_placed'):
            place_prices.append(price)
        if not r.get('bf_placed'):
            place_bets += 1
            place_profit -= stake
        elif r.get('place_bsp'):
            place_bets += 1
            place_profit += (r['place_bsp'] - 1) * (1 - place_bet.COMMISSION) * stake
        elif r.get('ladbrokes_place'):
            place_bets += 1
            place_profit += (r['ladbrokes_place'] - 1) * stake
        else:
            place_waiting += 1
    place_staked = place_bets * stake

    return {
        'selections': selections,
        'races': selections,
        'wins': wins,
        'places': places,
        'strike_rate': strike_rate,
        'place_rate': place_rate,
        'total_stake': total_stake,
        'total_return': total_return,
        'total_profit': total_profit,
        'roi': roi,
        'agree_rate': (agree / selections * 100) if selections else 0.0,
        'avg_winner_sp': (sum(winning_sps) / len(winning_sps)) if winning_sps else 0.0,
        'place_bets': place_bets,
        'place_waiting': place_waiting,
        'place_profit': place_profit,
        'place_roi': (place_profit / place_staked * 100) if place_staked else None,
        'avg_place_price': (sum(place_prices) / len(place_prices)) if place_prices else None,
    }


def calculate_ml_performance_windows(track_filter="", date_from="", date_to=""):
    """Calculate ML performance windows matching /api/ml-shadow/global-stats."""
    race_results = _build_ml_performance_race_results(track_filter, date_from, date_to)
    windows = []
    for limit in (50, 100, 200, 500):
        if len(race_results) >= limit:
            windows.append({
                'label': f'Last {limit} races',
                'limit': limit,
                **_summarise_ml_performance_races(race_results[:limit]),
            })
    if race_results:
        windows.append({
            'label': 'All ML races',
            'limit': 'all',
            **_summarise_ml_performance_races(race_results),
        })
    return windows


def calculate_ml_performance_stats(track_filter="", date_from="", date_to="", limit_param="all", since=None):
    """Calculate ML top-pick performance using the Machine Learning page calculation."""
    race_results = _build_ml_performance_race_results(track_filter, date_from, date_to, since=since)
    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_results = race_results[:limit]
    return _summarise_ml_performance_races(race_results)


# Edge-size buckets for the ML Value Edge cohort breakdown: lower bound inclusive,
# upper bound exclusive, None on either side meaning unbounded. Every measured
# edge falls into exactly one bucket, including the ones no threshold would ever
# bet — that is the point. Only the buckets at or above
# VALUE_EDGE_PROMOTE_TO_NORMAL_THRESHOLD_PCT are shown on Best Bets, so the
# buckets underneath it are the evidence for whether that cutoff is right, too
# conservative or too aggressive. Answering that from results needs the strike rate and ROI at every
# edge level, not just at the levels that already qualify; the negative bucket is
# the control group — if the model's edge means anything, that cohort should be
# the worst of them.
VALUE_EDGE_BUCKETS = (
    ('below_0', 'below 0pp', None, 0.0),
    ('0_5', '0–5pp', 0.0, 5.0),
    ('5_10', '5–10pp', 5.0, 10.0),
    ('10_15', '10–15pp', 10.0, 15.0),
    ('15_20', '15–20pp', 15.0, 20.0),
    ('20_plus', '20pp+', 20.0, None),
)


# Notional bankroll the Kelly-staked cohort is settled against. Fixed rather
# than compounding, on purpose: a compounding bankroll makes every bet's stake
# depend on the order the bets are replayed in, and these rows are grouped by
# edge bucket rather than run in time order, so the same cohort would score
# differently depending on how it was sliced. Holding the bankroll constant
# makes each bet independent — exactly what the flat $10 cohort does — so the
# two tables differ only in how each bet was sized, which is the one question
# being asked.
KELLY_TRACKING_BANKROLL = float(os.environ.get('ML_KELLY_TRACKING_BANKROLL', '1000'))


def calculate_value_edge_performance(track_filter="", date_from="", date_to="", limit_param="all", stake=10.0):
    """Settle captured pre-race ML Value Edge bets, flat-staked and Kelly-staked.

    Tracked independently via Prediction.value_edge_captured_at rather than
    the qualitative ladbrokes_signal_mask badges.

    Every cohort is settled twice over the identical set of rows:

      * flat — one `stake` dollar win bet on every runner whose edge was
        measured, the existing cohort, unchanged; and
      * kelly — `predictions.kelly_stake_pct` of KELLY_TRACKING_BANKROLL on the
        runners the joint solver actually backed, and nothing at all on the
        rest.

    The Kelly numbers hang off each cohort as a nested `kelly` dict rather than
    living in a separate parallel structure, so the two tables cannot drift out
    of alignment: they are guaranteed to be the same rows, the same filters and
    the same buckets, differing only in how each bet was sized.

    A caveat worth stating, because it bounds what the comparison proves:
    kelly_stake_pct is overwritten every time a meeting is re-priced, so what is
    settled here is the stake at the LAST pre-race price seen, not at some
    canonical bet-placement moment. That is the same caveat value_edge_pct
    already carries, and it applies equally to both columns of the comparison.
    """
    query = db.session.query(Prediction, Result).join(Horse, Prediction.horse_id == Horse.id).join(
        Race, Horse.race_id == Race.id
    ).join(Meeting, Race.meeting_id == Meeting.id).join(Result, Result.horse_id == Horse.id).filter(
        Prediction.value_edge_captured_at.isnot(None),
        Race.start_time_utc.isnot(None),
        Prediction.value_edge_captured_at < Race.start_time_utc,
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Result.sp.isnot(None),
    )
    if track_filter:
        query = query.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        query = query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        query = query.filter(Meeting.uploaded_at <= date_to)
    rows = query.order_by(Meeting.uploaded_at.desc(), Race.id.desc()).all()
    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        rows = rows[:limit]

    def summarise_kelly(selections):
        """The same cohort, sized by the stake the joint solver actually set.

        A row with no stake is not a losing bet, it is a bet that was never
        placed, so it is excluded from bets/wins/staked entirely rather than
        counted at zero. That is the whole substance of the comparison: Kelly
        backs fewer runners than the flat cohort and sizes the ones it does back
        by how far the price is out, so its strike rate, its turnover and its ROI
        are all answers to a different staking plan over identical predictions.
        `no_bet` carries how many of the cohort's rows it declined, so a bucket
        with a strong flat ROI and almost no Kelly bets reads as what it is.
        """
        staked = [
            (prediction, result) for prediction, result in selections
            if prediction.kelly_stake_pct is not None and float(prediction.kelly_stake_pct) > 0
        ]
        bets = len(staked)
        wins = sum(result.finish_position == 1 for _, result in staked)
        total_staked = sum(
            float(prediction.kelly_stake_pct) * KELLY_TRACKING_BANKROLL for prediction, _ in staked
        )
        total_return = sum(
            float(prediction.kelly_stake_pct) * KELLY_TRACKING_BANKROLL * float(result.sp)
            for prediction, result in staked if result.finish_position == 1
        )
        profit = total_return - total_staked

        # The same runners Kelly backed, flat-staked. Without this the only
        # available comparison is Kelly's ROI against the flat cohort's, and
        # those two cover different sets of bets — the flat cohort also carries
        # every runner Kelly declined. Comparing against this number instead
        # holds the selections constant and isolates the one variable being
        # asked about: bet sizing.
        flat_staked_same_bets = bets * stake
        flat_return_same_bets = sum(
            stake * float(result.sp) for _, result in staked if result.finish_position == 1
        )
        flat_profit_same_bets = flat_return_same_bets - flat_staked_same_bets

        return {
            'bets': bets,
            'wins': wins,
            'no_bet': len(selections) - bets,
            'strike_rate': wins / bets * 100 if bets else 0.0,
            'total_staked': total_staked,
            'total_return': total_return,
            'profit': profit,
            'roi': profit / total_staked * 100 if total_staked else 0.0,
            'avg_stake': total_staked / bets if bets else 0.0,
            'avg_stake_pct': (
                sum(float(prediction.kelly_stake_pct) for prediction, _ in staked) / bets * 100
                if bets else 0.0
            ),
            'avg_edge_pct': (
                sum(float(prediction.value_edge_pct or 0) for prediction, _ in staked) / bets
                if bets else 0.0
            ),
            'flat_staked_same_bets': flat_staked_same_bets,
            'flat_roi_same_bets': (
                flat_profit_same_bets / flat_staked_same_bets * 100 if flat_staked_same_bets else 0.0
            ),
        }

    def summarise(selections):
        bets = len(selections)
        wins = sum(result.finish_position == 1 for _, result in selections)
        total_staked = bets * stake
        total_return = sum(stake * float(result.sp) for _, result in selections if result.finish_position == 1)
        profit = total_return - total_staked
        avg_edge_pct = sum(float(prediction.value_edge_pct or 0) for prediction, _ in selections) / bets if bets else 0.0
        return {
            'bets': bets,
            'wins': wins,
            'strike_rate': wins / bets * 100 if bets else 0.0,
            'total_staked': total_staked,
            'total_return': total_return,
            'profit': profit,
            'roi': profit / total_staked * 100 if total_staked else 0.0,
            'avg_edge_pct': avg_edge_pct,
            # Same rows, sized by Kelly instead of flat. Nested rather than
            # returned separately so the two tables are structurally incapable
            # of showing different cohorts.
            'kelly': summarise_kelly(selections),
        }

    buckets = []
    for key, label, lower, upper in VALUE_EDGE_BUCKETS:
        bucket_rows = [
            (prediction, result) for prediction, result in rows
            if prediction.value_edge_pct is not None
            and (lower is None or float(prediction.value_edge_pct) >= lower)
            and (upper is None or float(prediction.value_edge_pct) < upper)
        ]
        buckets.append({
            'key': key,
            'label': label,
            # Marks the bucket(s) Best Bets actually shows, so the table reads as
            # "here is what we bet, and here is what we passed on".
            'is_best_bets_bucket': lower is not None and lower >= VALUE_EDGE_PROMOTE_TO_NORMAL_THRESHOLD_PCT,
            **summarise(bucket_rows),
        })

    # Bets at or above the Best Bets threshold, as their own line: the cohort the
    # current cutoff would actually have backed, next to everything it skipped.
    at_threshold = [
        (prediction, result) for prediction, result in rows
        if prediction.value_edge_pct is not None
        and float(prediction.value_edge_pct) >= VALUE_EDGE_PROMOTE_TO_NORMAL_THRESHOLD_PCT
    ]
    return {
        'overall': summarise(rows),
        'buckets': buckets,
        'at_best_bets_threshold': summarise(at_threshold),
        'best_bets_threshold_pct': VALUE_EDGE_PROMOTE_TO_NORMAL_THRESHOLD_PCT,
        'flat_stake': stake,
        'kelly_bankroll': KELLY_TRACKING_BANKROLL,
        # How much of the tracked field the solver ever staked at all. Zero here
        # means the Kelly table is empty because no stake was ever persisted,
        # not because Kelly staking lost money — two very different findings.
        'kelly_rows_staked': sum(
            1 for prediction, _ in rows
            if prediction.kelly_stake_pct is not None and float(prediction.kelly_stake_pct) > 0
        ),
    }


# ----- PuntingForm API Routes -----

@app.route("/api/meetings/today")
@login_required
def api_get_todays_meetings():
    """Get list of today's meetings from PuntingForm API"""
    try:
        meetings_data = pf_service.get_meetings_list()
        
        return jsonify({
            'success': True, 
            'meetings': meetings_data['meetings']
        })
    except Exception as e:
        logger.error(f"Failed to fetch meetings: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route("/api/meetings/date/<date_str>")
@login_required
def api_get_meetings_by_date(date_str):
    """Get list of meetings for a specific date from PuntingForm API"""
    try:
        # Validate date format
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'success': False, 'error': 'Invalid date format. Use YYYY-MM-DD'}), 400
        
        meetings_data = pf_service.get_meetings_list(date=date_str)
        
        return jsonify({
            'success': True, 
            'meetings': meetings_data['meetings']
        })
    except Exception as e:
        logger.error(f"Failed to fetch meetings for {date_str}: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route("/api/meetings/<meeting_id>/speedmaps/<int:race_number>")
@login_required
def api_get_speedmaps(meeting_id, race_number):
    """Get speed maps for a specific race"""
    try:
        url = f"https://api.puntingform.com.au/v2/User/Speedmaps?meetingId={meeting_id}&raceNo={race_number}&apiKey={pf_service.api_key}"
        
        headers = {
            'accept': 'application/json'
        }
        
        response = requests.get(url, headers=headers, timeout=30)
        
        if not response.ok:
            return jsonify({'success': False, 'error': f'API error {response.status_code}'}), response.status_code
        
        return jsonify(response.json())
        
    except Exception as e:
        logger.error(f"Speed maps fetch failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route("/api/debug/meeting/<int:meeting_id>/positions", methods=["GET"])
@login_required
def debug_positions(meeting_id):
    if not current_user.is_admin:
        return jsonify({'error': 'Admin only'}), 403
    races = Race.query.filter_by(meeting_id=meeting_id).all()
    result = []
    for race in races:
        for h in race.horses[:3]:  # first 3 horses per race only
            csv_keys = list(h.csv_data.keys())[:10] if h.csv_data else []
            running_pos = h.csv_data.get('runningPosition', 'NOT FOUND') if h.csv_data else 'NO CSV_DATA'
            result.append({
                'horse': h.horse_name,
                'race': race.race_number,
                'runningPosition': running_pos,
                'csv_data_keys': csv_keys
            })
    return jsonify(result)

@app.route("/api/debug/horse/<int:horse_id>", methods=["GET"])
@login_required  
def debug_horse(horse_id):
    if not current_user.is_admin:
        return jsonify({'error': 'Admin only'}), 403
    try:
        horse = Horse.query.get_or_404(horse_id)
        result = {
            'horse_id': horse.id,
            'horse_name': horse.horse_name,
            'is_scratched': horse.is_scratched,
            'has_race_id': hasattr(horse, 'race_id'),
            'race_id': getattr(horse, 'race_id', 'NO RACE_ID ATTR'),
        }
        if hasattr(horse, 'race_id') and horse.race_id:
            race = Race.query.get(horse.race_id)
            result['race_found'] = race is not None
            if race:
                result['meeting_id'] = race.meeting_id
                result['active_horses_in_race'] = len([h for h in race.horses if not h.is_scratched])
                first_active = next((h for h in race.horses if not h.is_scratched), None)
                if first_active:
                    result['has_prediction'] = first_active.prediction is not None
                    result['prediction_attr'] = type(first_active.prediction).__name__
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e), 'type': type(e).__name__}), 500

@app.route("/api/race/<int:race_id>/pfai-sectionals")
@login_required
def api_get_pfai_sectionals(race_id):
    """Get PFAI sectional rankings for a specific race from stored data"""
    try:
        race = Race.query.get_or_404(race_id)
        
        if not race.sectionals_json:
            return jsonify({'success': False, 'error': 'No PFAI data available'}), 404
        
        # Parse the stored JSON
        sectionals_data = json.loads(race.sectionals_json) if isinstance(race.sectionals_json, str) else race.sectionals_json
        
        if not sectionals_data or 'payLoad' not in sectionals_data:
            return jsonify({'success': False, 'error': 'No PFAI data available'}), 404
        
        # Filter for this race only
        race_data = [
            runner for runner in sectionals_data.get('payLoad', [])
            if runner.get('raceNo') == race.race_number
        ]
        
        return jsonify({'success': True, 'runners': race_data})
        
    except Exception as e:
        logger.error(f"PFAI sectionals fetch failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
        
@app.route("/api/meetings/<meeting_id>/ratings")
@login_required
def api_get_ratings(meeting_id):
    """Get ratings for a meeting"""
    try:
        url = f"https://api.puntingform.com.au/v2/Ratings/MeetingRatings?meetingId={meeting_id}&apiKey={pf_service.api_key}"
        
        headers = {
            'accept': 'application/json'
        }
        
        response = requests.get(url, headers=headers, timeout=30)
        
        if not response.ok:
            return jsonify({'success': False, 'error': f'API error {response.status_code}'}), response.status_code
        
        return jsonify(response.json())
        
    except Exception as e:
        logger.error(f"Ratings fetch failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route("/api/meetings/<int:meeting_id>/strikerate")
@login_required
def api_get_strikerate(meeting_id):
    """Get jockey/trainer career and last 100 strike rate data"""
    try:
        entity_type = request.args.get('entityType', '2')  # 1=Trainer, 2=Jockey
        jurisdiction = request.args.get('jurisdiction', '2')
        
        url = f"https://api.puntingform.com.au/v2/form/strikerate/csv?entityType={entity_type}&jurisdiction={jurisdiction}&apiKey={pf_service.api_key}"
        
        response = requests.get(url, headers={'accept': 'text/plain'}, timeout=30)
        
        if not response.ok:
            return jsonify({'success': False, 'error': f'API error {response.status_code}'}), response.status_code
        
        return response.text, 200, {'Content-Type': 'text/plain'}
        
    except Exception as e:
        logger.error(f"Strikerate fetch failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
@app.route("/api/meeting/<int:meeting_id>/ladbrokes-map")
@login_required
def get_ladbrokes_race_map(meeting_id):
    """Return a mapping of race_number → Ladbrokes event UUID for all races in a meeting."""
    try:
        meeting = Meeting.query.get_or_404(meeting_id)

        # Resolve track name — prefer puntingform_id, fall back to meeting_name suffix
        track_name = meeting.puntingform_id
        if not track_name and '_' in (meeting.meeting_name or ''):
            track_name = meeting.meeting_name.split('_')[1]
        if not track_name:
            return jsonify({})

        # Resolve date string
        if meeting.date:
            date_str = meeting.date.strftime('%Y-%m-%d')
        elif meeting.meeting_name and len(meeting.meeting_name) >= 6:
            dp = meeting.meeting_name.split('_')[0]
            date_str = f"20{dp[:2]}-{dp[2:4]}-{dp[4:6]}"
        else:
            return jsonify({})

        races = Race.query.filter_by(meeting_id=meeting_id).order_by(Race.race_number).all()
        race_map = {}
        for race in races:
            uuid = match_race_uuid(track_name, date_str, race.race_number)
            if uuid:
                race_map[str(race.race_number)] = uuid

        return jsonify(race_map)

    except Exception as e:
        logger.warning(f"Ladbrokes race map failed for meeting {meeting_id}: {e}")
        return jsonify({})


def _slugify_anchor(value):
    slug = re.sub(r'[^a-z0-9]+', '-', str(value or '').lower()).strip('-')
    return slug or 'meeting'

def _normalise_track_name(value):
    text_value = re.sub(r'[^a-z0-9\s]', ' ', str(value or '').lower())
    words = [w for w in re.sub(r'\s+', ' ', text_value).strip().split(' ') if w]
    words = [w for w in words if w not in {'royal', 'the', 'racecourse', 'races'}]
    return ' '.join(words)

def _track_names_match(left, right):
    a = _normalise_track_name(left)
    b = _normalise_track_name(right)
    return bool(a and b and (a == b or a in b or b in a))

def _track_from_meeting(meeting):
    return meeting.track or meeting.puntingform_id or ((meeting.meeting_name or '').split('_', 1)[1] if '_' in (meeting.meeting_name or '') else meeting.meeting_name)

def _find_next_to_go_meeting(item, meetings):
    track = item.get('track')
    for meeting in meetings:
        if _track_names_match(track, _track_from_meeting(meeting)):
            return meeting
    return None

def _attach_internal_next_to_go_links(races):
    today = datetime.now(MELBOURNE_TZ).date()
    meetings = Meeting.query.filter(Meeting.date == today).all()
    for item in races:
        slug = _slugify_anchor(item.get('track'))
        item['track_slug'] = slug
        item['race_anchor'] = f"race-{slug}-{item.get('race_number')}"
        item['meeting_anchor'] = f"meeting-{slug}"
        item['clickable'] = False
        item['url'] = None
        meeting = _find_next_to_go_meeting(item, meetings)
        if not meeting:
            continue
        race = Race.query.filter_by(meeting_id=meeting.id, race_number=item.get('race_number')).first()
        if not race:
            continue
        has_ml_score = db.session.query(Prediction.id).join(Horse, Prediction.horse_id == Horse.id).filter(
            Horse.race_id == race.id,
            Prediction.ml_score.isnot(None)
        ).first() is not None
        if not has_ml_score:
            continue
        item['internal_meeting_id'] = meeting.id
        item['internal_race_id'] = race.id
        item['clickable'] = True
        item['url'] = url_for('ml_view_meeting', meeting_id=meeting.id) + f"#race-{item.get('race_number')}"
    return races

@app.route("/api/ladbrokes/next-to-go")
@login_required
def api_ladbrokes_next_to_go():
    """Return upcoming Australian thoroughbred races for the fixed Next To Go ticker."""
    try:
        payload = build_next_to_go_races(datetime.now(MELBOURNE_TZ).date().isoformat(), limit=20)
        payload['races'] = _attach_internal_next_to_go_links(payload.get('races', []))
        return jsonify(payload)
    except Exception as e:
        logger.warning(f"Ladbrokes next-to-go route failed: {e}")
        return jsonify({"status": "error", "races": [], "message": "Next To Go temporarily unavailable"}), 503

@app.route("/api/odds/ladbrokes/<race_uuid>")
@login_required
def get_ladbrokes_odds(race_uuid):
    """Proxy Ladbrokes live odds for a specific race UUID."""
    try:
        result = fetch_race_odds(race_uuid)
        return jsonify(result)
    except Exception as e:
        logger.warning(f"Ladbrokes odds route failed for {race_uuid}: {e}")
        return jsonify({"status": "error", "odds": {}})
        
@app.route("/api/meetings/<meeting_id>/scratchings")
@login_required
def api_get_scratchings(meeting_id):
    try:
        url = f"https://api.puntingform.com.au/v2/Updates/Scratchings?apiKey={pf_service.api_key}"
        response = requests.get(url, headers={'accept': 'application/json'}, timeout=30)

        if not response.ok:
            return jsonify({'success': False, 'error': f'API error {response.status_code}'}), response.status_code

        data = response.json()
        items = data.get('payLoad') or [] if isinstance(data, dict) else data if isinstance(data, list) else []

        # Build a tab->horseName lookup from stored speedmap data
        # meeting_id here is the DB meeting ID
        tab_name_lookup = {}  # { (raceNo, tabNo): horseName }
        try:
            db_meeting = Meeting.query.get(int(meeting_id))
            if db_meeting:
                for race in db_meeting.races:
                    if race.speed_maps_json:
                        sm = race.speed_maps_json if isinstance(race.speed_maps_json, dict) else json.loads(race.speed_maps_json)
                        for item in sm.get('payLoad', [{}])[0].get('items', []):
                            tab_name_lookup[(race.race_number, int(item.get('tabNo', 0)))] = item.get('runnerName', '')
        except Exception as e:
            logger.warning(f"Could not build tab lookup: {e}")

        scratchings = []
        for s in items:
            if not isinstance(s, dict):
                continue
            track = s.get('track') or s.get('Track') or s.get('trackName') or s.get('TrackName')
            race_no = s.get('raceNo') or s.get('RaceNo') or s.get('raceNumber') or s.get('RaceNumber')
            tab_no = s.get('tabNo') or s.get('TabNo') or s.get('tabNumber') or s.get('TabNumber')

            if track is None or race_no is None or tab_no is None:
                continue

            race_no_int = int(race_no) if str(race_no).isdigit() else race_no
            tab_no_int = int(tab_no) if str(tab_no).isdigit() else tab_no

            horse_name = tab_name_lookup.get((race_no_int, tab_no_int), '')

            scratchings.append({
                "track": str(track).strip(),
                "raceNo": race_no_int,
                "tabNo": tab_no_int,
                "horseName": horse_name  # Will be '' if not found in speedmap
            })

        return jsonify({"success": True, "scratchings": scratchings})

    except Exception as e:
        logger.error(f"Scratchings fetch failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
@app.route("/api/meetings/<meeting_id>/import", methods=["POST"])
@login_required
def api_import_meeting(meeting_id):
    """Import meeting from PuntingForm API with speed maps, ratings, AND sectionals"""
    try:
        date_str = request.form.get('date') or datetime.now().strftime('%Y-%m-%d')
        meeting = import_meeting_from_pf(
            meeting_id,
            date_str,
            track_condition=request.form.get('track_condition', 'good'),
            rail_position=int(request.form.get('rail_position', 0)),
            user_id=current_user.id,
        )
        return jsonify({
            'success': True,
            'meeting_id': meeting.id,
            'redirect_url': url_for('view_meeting', meeting_id=meeting.id)
        })
    except LookupError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Import failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _barrier_number(row):
    """Barrier from a PuntingForm row ('horse barrier'), or None if blank or unreadable."""
    try:
        return int(row.get('horse barrier') or row.get('barrier') or 0) or None
    except (TypeError, ValueError):
        return None


def _analyzer_strike_rates(date_str):
    """Jockey and trainer last-100 records for the analyzer: import and rescore both use this.

    PuntingForm is asked first; if it has nothing, the last saved records are used.
    """
    rates = {}
    for key, kind in (('jockeys', 'jockey'), ('trainers', 'trainer')):
        found = {}
        try:
            found = pf_service.get_strike_rates(date_str, kind) or {}
        except Exception as e:
            logger.warning(f"Strike rate fetch failed for {kind}s (non-fatal): {e}", exc_info=True)
        if not found:
            # A savepoint, so a failed read cannot undo a rescore in progress.
            try:
                with db.session.begin_nested():
                    rows = (StrikeRate.query.filter_by(type=kind, jurisdiction=2)
                            .order_by(StrikeRate.updated_at).all())
                    found = {r.normalised_name: {'L100Wins': r.l100_wins or 0, 'L100Runs': r.l100_runs or 0}
                             for r in rows if r.normalised_name}
                logger.warning(f"Using {len(found)} saved {kind} strike rates")
            except Exception as e:
                logger.warning(f"Saved {kind} strike rates unavailable: {e}")
        rates[key] = found
    logger.info(f"✅ Strike rates: {len(rates['jockeys'])} jockeys, {len(rates['trainers'])} trainers")
    return rates


def import_meeting_from_pf(meeting_id, date_str, track_condition='good', rail_position=0, user_id=None):
    """Import one PuntingForm meeting: fields, ratings, sectionals, speed maps, scratchings, scores.

    Shared by the dashboard import button and the daily automation
    (daily_run.py). Returns the new Meeting. Raises LookupError when the
    meeting is not in PuntingForm's list for that date and ValueError when it
    has no form data.
    """
    # Get meetings for the specified date
    meetings_response = pf_service.get_meetings_list(date=date_str)
    meetings = meetings_response.get('meetings', [])
    
    # Find the meeting by ID
    meeting_info = next((m for m in meetings if m['meeting_id'] == meeting_id), None)
    
    if not meeting_info:
        raise LookupError('Meeting not found')
    
    track_name = meeting_info['track_name']
    
    # Generate meeting name
    date_obj = datetime.strptime(date_str, '%Y-%m-%d')
    meeting_name = f"{date_obj.strftime('%y%m%d')}_{track_name}"

    # Never import the same meeting twice (the daily automation may already have).
    existing = Meeting.query.filter_by(meeting_name=meeting_name, puntingform_id=track_name).first()
    if existing:
        raise ValueError(f'{meeting_name} is already imported (meeting {existing.id}). '
                         'Use Update Scratchings or set the conditions on the meeting instead.')
    
    # ==========================================
    # FETCH V2 API DATA BEFORE PROCESSING
    # ==========================================
    headers = {
        'Authorization': f'Bearer {pf_service.api_key}',
        'Content-Type': 'application/json'
    }
    
    # Fetch sectionals/ratings (meeting-level)
    sectionals_data = None
    try:
        sectionals_url = f"https://api.puntingform.com.au/v2/Ratings/MeetingRatings?meetingId={meeting_id}&apiKey={pf_service.api_key}"
        logger.info(f"📡 Fetching sectionals/ratings for meeting {meeting_id}")
        
        sectionals_response = requests.get(sectionals_url, headers=headers, timeout=30)
        
        if sectionals_response.ok:
            sectionals_data = sectionals_response.json()
            logger.info(f"✅ Fetched sectionals data with {len(sectionals_data.get('payLoad', []))} runners")
        else:
            logger.warning(f"⚠️  Sectionals fetch failed: {sectionals_response.status_code}")
    except Exception as e:
        logger.warning(f"Could not fetch sectionals: {str(e)}")
    
    # ==========================================
    # FETCH CSV DATA
    # ==========================================
    csv_data = pf_service.get_fields_csv(track_name, date_str)
    if not csv_data:
        raise ValueError('No data available for this meeting')

    # ==========================================
    # PRE-FETCH STRIKE RATES
    # ==========================================
    strike_rate_data = _analyzer_strike_rates(date_str)
    # ==========================================

    # ==========================================
    # FETCH SCRATCHINGS BEFORE ANALYSIS
    # ==========================================
    scratched_set = set()
    v1_scratchings_available = False
    v2_scratched_set = set()
    v2_scratchings_available = False
    try:
        scratch_data = pf_service.get_scratchings()
        scratched_set, scratch_debug_rows, v1_scratchings_available = _extract_v1_scratchings_for_track(scratch_data, track_name)
        logger.info(
            "✅ Found %s explicit V1 scratchings for %s (available=%s): %s",
            len(scratched_set),
            track_name,
            v1_scratchings_available,
            scratch_debug_rows[:20],
        )
    except Exception as e:
        logger.warning(f"Could not fetch V1 scratchings: {e}")
        scratched_set = set()
        v1_scratchings_available = False

    try:
        v2_url = f"https://api.puntingform.com.au/v2/Updates/Scratchings?apiKey={pf_service.api_key}"
        v2_response = requests.get(v2_url, headers={'accept': 'application/json'}, timeout=30)
        if v2_response.ok:
            v2_scratchings_available = True
            v2_data = v2_response.json()
            v2_items = v2_data.get('payLoad') if isinstance(v2_data, dict) else v2_data
            v2_scratched_set, v2_debug_rows = _extract_v2_scratched_set(v2_items or [], track_name)
            logger.info(
                "✅ Found %s explicit V2 update scratchings for %s: %s",
                len(v2_scratched_set),
                track_name,
                v2_debug_rows[:20],
            )
        else:
            logger.warning(f"Could not fetch V2 scratchings: HTTP {v2_response.status_code}")
    except Exception as e:
        logger.warning(f"Could not fetch V2 scratchings: {e}")
        v2_scratched_set = set()
        v2_scratchings_available = False

    # ==========================================
    # PRE-FETCH SPEED MAPS (needed before analysis for running position injection)
    # ==========================================
    import io as _io
    import csv as _csv

    csv_reader = _csv.DictReader(_io.StringIO(csv_data))
    race_numbers = set()
    for csv_row in csv_reader:
        rn = csv_row.get('race number', '').strip()
        if rn and rn.isdigit():
            race_numbers.add(int(rn))

    combined_speedmap = {'payLoad': []}
    all_speedmap_data = {}  # race_number (int) -> raw speed data for DB storage

    for rn in sorted(race_numbers):
        try:
            speed_url = f"https://api.puntingform.com.au/v2/User/Speedmaps?meetingId={meeting_id}&raceNo={rn}&apiKey={pf_service.api_key}"
            logger.info(f"📡 Pre-fetching speed map for Race {rn}")
            speed_response = requests.get(speed_url, headers=headers, timeout=30)
            if speed_response.ok:
                speed_data = speed_response.json()
                if isinstance(speed_data, dict) and speed_data.get('payLoad'):
                    all_speedmap_data[rn] = speed_data
                    for item in speed_data.get('payLoad', []):
                        combined_speedmap['payLoad'].append(item)
                    logger.info(f"   ✅ Pre-fetched speed map for race {rn}")
                else:
                    logger.warning(f"   ⚠️  Empty speedmap payload for race {rn}")
            else:
                logger.error(f"   ❌ HTTP {speed_response.status_code} for race {rn}")
        except Exception as e:
            logger.warning(f"   ⚠️  Could not pre-fetch speedmap for race {rn}: {e}")

    # ==========================================
    # PROCESS AND STORE (with all V2 data including speedmaps)
    # ==========================================
    meeting = process_and_store_results(
        csv_data=csv_data,
        filename=meeting_name,
        track_condition=track_condition,
        user_id=user_id,
        is_advanced=False,
        puntingform_id=track_name,
        speed_maps_data=combined_speedmap if combined_speedmap['payLoad'] else None,
        ratings_data=sectionals_data,
        sectionals_data=sectionals_data,
        rail_position=rail_position,
        scratched_set=scratched_set,
        strike_rate_data=strike_rate_data,
        v1_scratchings_available=v1_scratchings_available,
        v2_scratched_set=v2_scratched_set,
        v2_scratchings_available=v2_scratchings_available
    )

    meeting.date = date_obj.date()
    meeting.rail_position = rail_position
    meeting.pace_bias = 0  # Always starts neutral
    db.session.commit()

    # ==========================================
    # STORE SPEED MAPS ON RACE RECORDS
    # ==========================================
    races = Race.query.filter_by(meeting_id=meeting.id).order_by(Race.race_number).all()

    for race in races:
        if race.race_number in all_speedmap_data:
            race.speed_maps_json = json.dumps(all_speedmap_data[race.race_number])
            logger.info(f"   ✅ Stored speed map for race {race.race_number}")

    # Store sectionals data on ALL races
    if sectionals_data and races:
        for race in races:
            race.sectionals_json = json.dumps(sectionals_data)
            race.ratings_json = json.dumps(sectionals_data)
        logger.info("✅ Stored sectionals/ratings data on all races")

    db.session.commit()
    
    # ==========================================
    # FETCH AND STORE SPEED MAPS PER RACE
    # ==========================================
    races = Race.query.filter_by(meeting_id=meeting.id).order_by(Race.race_number).all()
    
    for race in races:
        try:
            speed_url = f"https://api.puntingform.com.au/v2/User/Speedmaps?meetingId={meeting_id}&raceNo={race.race_number}&apiKey={pf_service.api_key}"
            
            logger.info(f"📡 Fetching speed map for Race {race.race_number}")
            
            speed_response = requests.get(speed_url, headers=headers, timeout=30)
            
            if speed_response.ok:
                speed_data = speed_response.json()
                
                if isinstance(speed_data, dict) and speed_data.get('payLoad'):
                    race.speed_maps_json = json.dumps(speed_data)
                    logger.info(f"   ✅ Stored speed map for race {race.race_number}")
            else:
                logger.error(f"   ❌ HTTP {speed_response.status_code} for race {race.race_number}")
                
        except Exception as e:
            logger.error(f"   ❌ Error for race {race.race_number}: {str(e)}")
    
    # Store sectionals data on ALL races
    if sectionals_data and races:
        for race in races:
            race.sectionals_json = json.dumps(sectionals_data)
            race.ratings_json = json.dumps(sectionals_data)
        logger.info("✅ Stored sectionals/ratings data on all races")
    
    db.session.commit()
    
    logger.info(f"✓ Imported {meeting_name} with V2 API data (speed maps, ratings, sectionals)")
    # Scratch state has already been resolved and saved inside
    # process_and_store_results using the final V1-over-V2 official set.
    # Do not run a second V2-only zeroing pass here, because it can
    # re-introduce stale scratched state for runners cleared by V1.
    return meeting


@app.route("/import-from-api")
@login_required
def import_from_api():
    """Page to import meetings from PuntingForm API"""
    from datetime import date
    today = date.today().strftime('%Y-%m-%d')
    return render_template("import_from_api.html", today=today)


@app.route("/api/meetings/<int:meeting_id>/scratch-debug", methods=["GET"])
@login_required
def meeting_scratch_debug(meeting_id):
    """Show raw scratch/status fields and final canonical scratch decisions."""
    try:
        meeting = Meeting.query.get_or_404(meeting_id)
        target_horse = request.args.get('horse')
        payload = _build_meeting_scratch_debug(meeting, target_horse_name=target_horse)
        logger.info("Scratch debug for meeting %s%s: %s", meeting_id, f" horse={target_horse}" if target_horse else "", payload.get('runners'))
        return jsonify(payload)
    except Exception as e:
        logger.error(f"Scratch debug failed: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route("/api/meetings/<int:meeting_id>/update-scratchings", methods=["POST"])
@login_required
def update_scratchings(meeting_id):
    """Re-fetch fresh CSV + V2 data, exclude scratched horses, re-run analyzer, upsert predictions."""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        return jsonify({'success': False, 'error': 'Only the meeting owner or an admin can update it'}), 403
    return _update_scratchings_impl(meeting_id)


@app.route("/api/meetings/<int:meeting_id>/set-conditions", methods=["POST"])
@login_required
def set_meeting_conditions(meeting_id):
    """Manual override: set track rating and rail by hand, then rescore races still to run.

    The daily automation never overwrites a rating set this way.
    """
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        return jsonify({'success': False, 'error': 'Only the meeting owner or an admin can change conditions'}), 403
    data = request.get_json(silent=True) or request.form
    rating = str(data.get('track_condition', '')).strip().lower()
    if rating not in ('firm', 'good', 'soft', 'heavy', 'synthetic'):
        return jsonify({'success': False, 'error': 'track_condition must be firm, good, soft, heavy or synthetic'}), 400
    try:
        rail = int(data.get('rail_position', meeting.rail_position or 0))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'rail_position must be a whole number of metres'}), 400
    if not 0 <= rail <= 15:
        return jsonify({'success': False, 'error': 'rail_position must be 0-15'}), 400
    meeting.rail_position = rail
    meeting.condition_source = 'manual'
    meeting.provisional = False
    db.session.commit()
    return _update_scratchings_impl(meeting_id, track_condition=rating)


def _update_scratchings_impl(meeting_id, track_condition=None):
    """Body of the Update Scratchings button, also called by daily_run.py.

    `track_condition`, when given, is the new rating for every race that has
    not started; it is stored on those races and used for the rescore. Returns
    a Flask JSON response (call inside an app/request context).
    """
    new_track_condition = track_condition
    try:
        meeting = Meeting.query.get_or_404(meeting_id)
        headers = {
            'Authorization': f'Bearer {pf_service.api_key}',
            'Content-Type': 'application/json'
        }

        # ── 1. Parse date and track from meeting name (format: YYMMDD_TrackName) ──
        if not meeting.meeting_name or '_' not in meeting.meeting_name:
            return jsonify({'success': False, 'error': 'Cannot determine meeting date from name'}), 400

        date_part = meeting.meeting_name.split('_')[0]
        date_str = f"20{date_part[:2]}-{date_part[2:4]}-{date_part[4:6]}"
        track_name = meeting.puntingform_id or ''

        # ── 2. Resolve puntingform meeting_id ──
        pf_meeting_id = None
        try:
            meetings_data = pf_service.get_meetings_list(date_str)
            for m in meetings_data.get('meetings', []):
                if m['track_name'].lower() == track_name.lower():
                    pf_meeting_id = m['meeting_id']
                    break
        except Exception as e:
            logger.warning(f"Could not resolve puntingform meeting_id: {e}")

        if not pf_meeting_id:
            return jsonify({'success': False, 'error': f'Could not find meeting ID for {track_name} on {date_str}'}), 400

        # ── 3. Fetch scratchings ──
        scratched_names = set()
        scratchings_snapshot_loaded = False
        try:
            url = f"https://api.puntingform.com.au/v2/Updates/Scratchings?apiKey={pf_service.api_key}"
            response = requests.get(url, headers={'accept': 'application/json'}, timeout=30)

            if response.ok:
                scratchings_snapshot_loaded = True
                data = response.json()
                items = data.get('payLoad') if isinstance(data, dict) else data
                items = items or []

                # build tab->horseName lookup from DB speedmaps
                tab_name_lookup = {}
                for race in meeting.races:
                    if race.speed_maps_json:
                        sm = race.speed_maps_json if isinstance(race.speed_maps_json, dict) else json.loads(race.speed_maps_json)
                        for it in sm.get('payLoad', [{}])[0].get('items', []):
                            tab_no = it.get('tabNo', 0)
                            try:
                                tab_no = int(tab_no)
                            except Exception:
                                tab_no = 0
                            tab_name_lookup[(race.race_number, tab_no)] = it.get('runnerName', '') or ''

                scratched_names, scratch_debug_rows = _extract_v2_scratched_names(items, track_name, tab_name_lookup)
                logger.info(
                    "✅ Loaded %s explicit V2 scratchings for %s during update; sample=%s",
                    len(scratched_names),
                    track_name,
                    scratch_debug_rows[:20],
                )

        except Exception as e:
            logger.warning(f"Could not fetch scratchings: {e}")

        # ── 4. Build effective scratched set ──
        all_races = Race.query.filter_by(meeting_id=meeting_id).all()

        # Prefer the official V1 scratchings snapshot when available because it
        # carries the explicit race/tab scratch list seen in production logs.
        # This makes the snapshot authoritative and clears stale DB scratches
        # for runners missing from the current official list.
        try:
            scratch_data = pf_service.get_scratchings()
            v1_scratched_set, v1_scratch_debug_rows = _extract_v1_scratched_set(scratch_data, track_name)
            v1_scratched_names = set()
            for race in all_races:
                for horse in race.horses:
                    tab_number = _extract_tab_number_from_csv_data(horse.csv_data if isinstance(horse.csv_data, dict) else {})
                    if (race.race_number, tab_number) in v1_scratched_set:
                        v1_scratched_names.add(_scratch_key(race.race_number, horse.horse_name))
            scratched_names = v1_scratched_names
            scratchings_snapshot_loaded = True
            logger.info(
                "✅ Loaded %s explicit V1 scratchings for %s during update; sample=%s",
                len(v1_scratched_set),
                track_name,
                v1_scratch_debug_rows[:20],
            )
        except Exception as e:
            logger.warning(f"Could not fetch authoritative V1 scratchings during update: {e}")

        existing_scratched_names = set()
        for race in all_races:
            for horse in race.horses:
                if horse.is_scratched:
                    existing_scratched_names.add(_scratch_key(race.race_number, horse.horse_name))

        # Important: when an API snapshot is available, treat it as source of
        # truth so previously-scratched horses can become active again. If all
        # snapshot fetches failed, preserve current DB scratch state.
        all_scratched_names = scratched_names.copy() if scratchings_snapshot_loaded else existing_scratched_names

        # ── 5. Mark ALL scratched horses in DB ──
        scratched_count = 0
        unscratched_count = 0
        for race in all_races:
            for horse in race.horses:
                was_scratched = horse.is_scratched
                horse.is_scratched = _scratch_key(race.race_number, horse.horse_name) in all_scratched_names
                if horse.is_scratched and not was_scratched:
                    scratched_count += 1
                elif was_scratched and not horse.is_scratched:
                    unscratched_count += 1
        db.session.flush()

        # ── 6. Fetch fresh CSV from PuntingForm ──
        csv_data = pf_service.get_fields_csv(track_name, date_str)
        if not csv_data:
            return jsonify({'success': False, 'error': 'No CSV data returned from PuntingForm'}), 400

        # ── 7. Fetch sectionals/ratings ──
        sectionals_data = None
        try:
            sec_url = f"https://api.puntingform.com.au/v2/Ratings/MeetingRatings?meetingId={pf_meeting_id}&apiKey={pf_service.api_key}"
            sec_response = requests.get(sec_url, headers=headers, timeout=30)
            if sec_response.ok:
                sectionals_data = sec_response.json()
                logger.info(f"✅ Fetched sectionals/ratings for meeting {pf_meeting_id}")
        except Exception as e:
            logger.warning(f"Could not fetch sectionals: {e}")

        # ── 8. Fetch speedmaps per race ──
        import io as _io
        import csv as _csv
        csv_reader = _csv.DictReader(_io.StringIO(csv_data))
        race_numbers = set()
        for csv_row in csv_reader:
            rn = csv_row.get('race number', '').strip()
            if rn and rn.isdigit():
                race_numbers.add(int(rn))

        combined_speedmap = {'payLoad': []}
        all_speedmap_data = {}

        for rn in sorted(race_numbers):
            try:
                speed_url = f"https://api.puntingform.com.au/v2/User/Speedmaps?meetingId={pf_meeting_id}&raceNo={rn}&apiKey={pf_service.api_key}"
                speed_response = requests.get(speed_url, headers=headers, timeout=30)
                if speed_response.ok:
                    speed_data = speed_response.json()
                    if isinstance(speed_data, dict) and speed_data.get('payLoad'):
                        all_speedmap_data[rn] = speed_data
                        for item in speed_data.get('payLoad', []):
                            combined_speedmap['payLoad'].append(item)
                        logger.info(f"   ✅ Fetched speedmap for race {rn}")
            except Exception as e:
                logger.warning(f"Could not fetch speedmap for race {rn}: {e}")

        # ── 9. Parse CSV and remove scratched horses for analysis ──
        parsed_csv = parseCSV(csv_data)
        active_csv = []
        fresh_csv_lookup = {}
        for row in parsed_csv:
            norm = normalize_runner_name(row.get('horse name', ''))
            race_num = str(row.get('race number', '')).strip()
            if race_num and norm:
                # One row per past start: keep the LATEST start, as the analyzer
                # does. Keeping the last row in the file stored an older run as
                # "last start" for most horses re-scored since March 2026.
                key = (race_num, norm)
                if _is_later_form_row(row, fresh_csv_lookup.get(key)):
                    fresh_csv_lookup[key] = row

            if scratchings_snapshot_loaded:
                # The official snapshot is authoritative. Do not let stale
                # scratch-like fields in the CSV keep a runner scratched after
                # the final official set has removed them.
                row_is_scratched = _scratch_key(race_num, norm) in all_scratched_names
            else:
                row_is_scratched = (_scratch_key(race_num, norm) in all_scratched_names
                                    or compute_is_scratched_final(row))

            if not row_is_scratched:
                active_csv.append(row)

        if not active_csv:
            return jsonify({'success': False, 'error': 'No active runners after scratchings'}), 400

        # ── 10. Inject sectionals (only for active horses) ──
        if sectionals_data:
            sectionals_payload = sectionals_data.get('payLoad', [])
            for row in active_csv:
                horse_name = row.get('horse name', '').strip()
                race_num = row.get('race number', '').strip()
                for runner in sectionals_payload:
                    runner_name = runner.get('runnerName', '') or runner.get('name', '')
                    if (str(runner.get('raceNo')) == str(race_num) and
                            runner_name.strip().lower() == horse_name.lower()):
                        row['last200TimePrice'] = str(runner.get('last200TimePrice', ''))
                        row['last200TimeRank'] = str(runner.get('last200TimeRank', ''))
                        row['last400TimePrice'] = str(runner.get('last400TimePrice', ''))
                        row['last400TimeRank'] = str(runner.get('last400TimeRank', ''))
                        row['last600TimePrice'] = str(runner.get('last600TimePrice', ''))
                        row['last600TimeRank'] = str(runner.get('last600TimeRank', ''))
                        break

        # ── 11. Inject PFAI scores (only for active horses) ──
        if sectionals_data:
            ratings_payload = sectionals_data.get('payLoad', [])
            for row in active_csv:
                row['pfaiScore'] = ''
                horse_name = row.get('horse name', '').strip()
                race_num = row.get('race number', '').strip()
                for runner in ratings_payload:
                    runner_name = runner.get('runnerName', '').strip()
                    if (str(runner.get('raceNo')) == str(race_num) and
                            runner_name.lower() == horse_name.lower()):
                        row['pfaiScore'] = str(runner.get('pfaiScore', ''))
                        break

        # ── 12. Inject running positions (only for active horses) ──
        speed_maps_data = combined_speedmap if combined_speedmap['payLoad'] else None
        if speed_maps_data:
            for row in active_csv:
                row['runningPosition'] = ''

            speedmap_lookup = {}
            payload = speed_maps_data.get('payLoad', [])
            for race_sm in payload:
                race_no = str(race_sm.get('raceNo', '')).strip()
                for item in race_sm.get('items', []):
                    runner_name = normalize_runner_name(item.get('runnerName') or '')
                    settle_val = item.get('settle')
                    try:
                        settle_num = int(str(settle_val).split('/')[0].strip())
                    except Exception:
                        settle_num = None
                    if settle_num == 1:
                        pos_category = 'LEADER'
                    elif settle_num is not None and 2 <= settle_num <= 3:
                        pos_category = 'ONPACE'
                    elif settle_num is not None and 4 <= settle_num <= 7:
                        pos_category = 'MIDFIELD'
                    elif settle_num is not None:
                        pos_category = 'BACKMARKER'
                    else:
                        pos_category = None
                    if race_no and runner_name and pos_category:
                        speedmap_lookup[(race_no, runner_name)] = pos_category

            for row in active_csv:
                horse_name = normalize_runner_name(row.get('horse name', ''))
                race_num = str(row.get('race number', '')).strip()
                key = (race_num, horse_name)
                if key in speedmap_lookup:
                    row['runningPosition'] = speedmap_lookup[key]

        # ── 13. Rebuild CSV and run analyzer (only active horses) ──
        fresh_csv = rebuildCSV(active_csv)
        # Score with the rating of the races still to run: race 1 has often
        # jumped by now and may carry the morning's rating.
        open_races = [r for r in all_races if not race_has_started(r, meeting)[0]]
        if new_track_condition:
            for race in open_races:
                race.track_condition = new_track_condition
        track_condition = (
            new_track_condition
            or next((r.track_condition for r in open_races if r.track_condition), None)
            or (all_races[0].track_condition if all_races else None)
            or 'good'
        )

        analysis_results = run_analyzer(fresh_csv, track_condition, False,
                                        strike_rate_data=_analyzer_strike_rates(date_str))
        if not analysis_results:
            return jsonify({'success': False, 'error': 'Analyzer returned no results'}), 500

        # ── 14. Group results by race ──
        races_data = {}
        for result in analysis_results:
            race_num = result['horse'].get('race number', '0')
            if not race_num or not str(race_num).isdigit():
                continue
            if race_num not in races_data:
                races_data[race_num] = []
            races_data[race_num].append(result)

        # ── 15. Update predictions IN PLACE, and only for races not yet started ──
        # Rows are never deleted: that used to wipe ml_score, best bet flags,
        # value edge and Ladbrokes snapshots. A race that has started keeps
        # exactly the scores it had at the jump.
        rail_pos = meeting.rail_position or 0
        pace_bias = meeting.pace_bias or 0
        races_updated = 0
        races_skipped = []

        for race in all_races:
            started, started_reason = race_has_started(race, meeting)
            if started:
                races_skipped.append({'race_number': race.race_number, 'reason': started_reason})
                continue

            race_num_str = str(race.race_number)
            horses_results = races_data.get(race_num_str, [])
            result_lookup = {}
            for r in horses_results:
                name = r.get('horse', {}).get('horse name', '')
                if name:
                    result_lookup[normalize_runner_name(name)] = r

            updated_any = False
            active_predictions = []
            before_by_horse = {}

            for horse in race.horses:
                horse_norm = normalize_runner_name(horse.horse_name)
                final_is_scratched = _scratch_key(race.race_number, horse.horse_name) in all_scratched_names

                # Actively persist the authoritative final scratch state for
                # every runner. This clears stale DB rows (is_scratched=True,
                # zero score, notes='Scratched') as soon as the final official
                # set says the runner is active again.
                horse.is_scratched = final_is_scratched

                r = None if final_is_scratched else result_lookup.get(horse_norm)
                if not final_is_scratched and not r:
                    logger.warning(
                        "No analyzer result for active runner %s R%s while refreshing scratchings",
                        horse.horse_name,
                        race.race_number,
                    )
                    # Keep its existing score in the race's pricing so the
                    # other runners' prices still add up correctly.
                    if horse.prediction is not None and (horse.prediction.score or 0) > 0:
                        before_by_horse[horse.id] = snapshot(horse.prediction)
                        active_predictions.append(horse.prediction)
                    continue

                pred = horse.prediction
                if pred is None:
                    pred = Prediction(horse_id=horse.id, score=0.0)
                    db.session.add(pred)
                    horse.prediction = pred
                before_by_horse[horse.id] = snapshot(pred)

                if final_is_scratched:
                    pred.score = 0.0
                    pred.predicted_odds = ''
                    pred.win_probability = ''
                    pred.performance_component = ''
                    pred.base_probability = ''
                    pred.notes = 'Scratched'
                    updated_any = True
                    continue

                horse_data = r.get('horse', {})
                fresh_row = fresh_csv_lookup.get((race_num_str, horse_norm)) or horse_data
                horse.csv_data = fresh_row
                barrier_value = fresh_row.get('barrier') or fresh_row.get('horse barrier')
                try:
                    horse.barrier = int(barrier_value) if barrier_value else None
                except (TypeError, ValueError):
                    horse.barrier = None
                try:
                    horse.weight = float(fresh_row.get('horse weight', 0)) if fresh_row.get('horse weight') else None
                except (TypeError, ValueError):
                    horse.weight = None
                horse.jockey = fresh_row.get('horse jockey', horse.jockey)
                horse.trainer = fresh_row.get('horse trainer', horse.trainer)
                horse.form = fresh_row.get('horse last10', horse.form)

                base_score = r.get('adjustedScore', r.get('score', 0))
                running_position = horse_data.get('runningposition', '')

                # Apply rail bias
                if running_position and rail_pos:
                    base_score = apply_track_bias(base_score, running_position, rail_pos, 0)

                # Apply current pace bias
                if running_position and pace_bias:
                    base_score = round(base_score + _bias_adjustment(running_position, rail_pos, pace_bias), 1)

                pred.score = base_score
                pred.performance_component = r.get('performanceComponent', '')
                pred.base_probability = r.get('baseProbability', '')
                pred.notes = r.get('notes', '')
                for field, value in _analyzer_split_fields(r).items():
                    setattr(pred, field, value)
                active_predictions.append(pred)
                updated_any = True

            # Price off the final scores, then log what moved.
            reprice_race(active_predictions)
            for horse in race.horses:
                if horse.prediction is not None and horse.id in before_by_horse:
                    log_score_change(db.session, horse.prediction, race.id, 'scratching',
                                     before_by_horse[horse.id])

            if updated_any:
                races_updated += 1
                race.scored_rail_position = rail_pos
                race.scored_at = datetime.utcnow()

        db.session.commit()

        import gc
        gc.collect()

        return jsonify({
            'success': True,
            'scratched_count': scratched_count,
            'unscratched_count': unscratched_count,
            'races_updated': races_updated,
            'total_scratched': len(all_scratched_names),
            'races_skipped_started': races_skipped,
            'message': (
                f'Updated {scratched_count} new scratching(s), {unscratched_count} unscratched, '
                f'repriced {races_updated} race(s). Total scratched: {len(all_scratched_names)}'
                + (f'. Skipped {len(races_skipped)} race(s) already started.' if races_skipped else '')
            ),
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"update_scratchings failed: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
    
@app.route("/results/<int:meeting_id>/fetch-auto", methods=["POST"])
@login_required
def fetch_automatic_results(meeting_id):
    """Auto-fetch results from PuntingForm API"""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        flash("Only the meeting owner or an admin can save its results", "danger")
        return redirect(url_for('view_meeting', meeting_id=meeting_id))
    
    if not meeting.puntingform_id:
        flash("⚠️ Meeting not imported from PuntingForm API", "warning")
        return redirect(url_for('results_entry', meeting_id=meeting_id))
    
    try:
        track_name = meeting.puntingform_id
        
        # Get date from meeting name (format: YYMMDD_Track)
        if meeting.meeting_name and '_' in meeting.meeting_name:
            date_part = meeting.meeting_name.split('_')[0]
            # Convert YYMMDD to YYYY-MM-DD
            year = '20' + date_part[:2]
            month = date_part[2:4]
            day = date_part[4:6]
            date_str = f"{year}-{month}-{day}"
        else:
            flash("⚠️ Could not determine meeting date", "warning")
            return redirect(url_for('results_entry', meeting_id=meeting_id))
        
        # Shared with the results cron (results_settle.py): V2 results matched
        # on TAB number, V1 fallback, missing SP stored as NULL not 0.
        from results_settle import settle_meeting
        summary = settle_meeting(db.session.connection(), {
            'id': meeting.id, 'meeting_name': meeting.meeting_name,
            'date': meeting.date, 'puntingform_id': track_name,
        }, pf_service, recorded_by=current_user.id)
        if not summary['races_resulted']:
            flash("⚠️ Results not yet available for this meeting", "warning")
            return redirect(url_for('results_entry', meeting_id=meeting_id))
        horses_updated = summary['saved']
        if summary['unmatched']:
            flash(f"⚠️ {len(summary['unmatched'])} result row(s) could not be matched to a runner: "
                  + '; '.join(summary['unmatched'][:5]), "warning")

        db.session.commit()
        db.session.expire_all()
        flash(f"✓ Auto-fetched results for {horses_updated} horses from PuntingForm", "success")

        # The feed does not always price every runner. Say so now, per race, so a
        # part-priced meeting is visible at import instead of quietly becoming
        # training data that no model can be scored honestly against.
        incomplete = []
        for race in meeting.races:
            rows = [(h.result.sp, h.result.finish_position)
                    for h in race.horses if h.result is not None]
            if not rows:
                continue
            if not race_book_quality(rows)['usable']:
                incomplete.append(race.race_number)
        if incomplete:
            flash(
                f"⚠️ {len(incomplete)} race(s) came back part-priced and will be "
                f"EXCLUDED from model training: race(s) "
                f"{', '.join(str(n) for n in sorted(incomplete))}. Add the missing "
                f"starting prices to make them usable.",
                "warning",
            )
        
    except Exception as e:
        logger.error(f"Auto-fetch error: {str(e)}", exc_info=True)
        flash(f"✗ Failed to fetch results: {str(e)}", "danger")
    
    return redirect(url_for('results_entry', meeting_id=meeting_id))

@app.route("/results/<int:meeting_id>/mark-scratched-and-complete", methods=["POST"])
@login_required
def mark_scratched_and_complete(meeting_id):
    """Mark all remaining horses as scratched and complete the meeting"""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        return jsonify({'success': False, 'error': 'Only the meeting owner or an admin can complete this meeting'}), 403
    
    try:
        scratched_count = 0
        
        # Get all races in this meeting
        races = Race.query.filter_by(meeting_id=meeting_id).all()
        
        for race in races:
            # Get all horses in this race
            horses = Horse.query.filter_by(race_id=race.id).all()
            
            for horse in horses:
                # If horse has no result, mark as scratched
                if not horse.result:
                    result = Result(
                        horse_id=horse.id,
                        finish_position=0,  # 0 = scratched
                        sp=None,
                        recorded_by=current_user.id
                    )
                    db.session.add(result)
                    scratched_count += 1
        
        refresh_meeting_results_flags(db.session, meeting_id)
        db.session.commit()
        flash(f"✓ Marked {scratched_count} horses as scratched and completed meeting", "success")
        
    except Exception as e:
        logger.error(f"Mark scratched error: {str(e)}", exc_info=True)
        flash(f"✗ Failed to complete meeting: {str(e)}", "danger")
    
    return redirect(url_for('view_meeting', meeting_id=meeting_id))

@app.route("/analyze", methods=["POST"])
@login_required
def analyze():
    """Handle CSV upload and run analysis"""
    csv_file = request.files.get("csv_file")
    
    if not csv_file or csv_file.filename == '':
        flash("Please select a CSV file", "danger")
        return redirect(url_for("dashboard"))
    
    if not csv_file.filename.lower().endswith('.csv'):
        flash("Please upload a CSV file", "danger")
        return redirect(url_for("dashboard"))
    
    track_condition = request.form.get("track_condition", "good")
    is_advanced = bool(request.form.get("advanced_mode"))
    
    try:
        # Read CSV data
        # A CSV is text. Anything that is not (an image, a zip, a program)
        # is refused here. Size is capped by MAX_CONTENT_LENGTH (security.py).
        try:
            csv_data = csv_file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            log_security_event('upload-refused', reason='not-text')
            flash("That file is not a readable CSV", "danger")
            return redirect(url_for("dashboard"))
        if '\x00' in csv_data:
            log_security_event('upload-refused', reason='binary')
            flash("That file is not a readable CSV", "danger")
            return redirect(url_for("dashboard"))
        
        # Process and store results
        meeting = process_and_store_results(
            csv_data=csv_data,
            filename=csv_file.filename,
            track_condition=track_condition,
            user_id=current_user.id,
            is_advanced=is_advanced
        )
        
        flash(f"{meeting.meeting_name} analyzed successfully!", "success")
        return redirect(url_for("view_meeting", meeting_id=meeting.id))
        
    except Exception as e:
        flash(f"Analysis failed: {str(e)}", "danger")
        return redirect(url_for("dashboard"))


@app.route('/history')
@login_required
def history():
    meetings = Meeting.query.order_by(Meeting.date.asc(), Meeting.uploaded_at.desc()).all()
    
    # Convert meetings to JSON for calendar view
    meetings_json = [{
        'id': m.id,
        'meeting_name': m.meeting_name,
        'user': m.user.username if m.user else 'unknown',
        'uploaded_at': m.uploaded_at.isoformat() if m.uploaded_at else None,
        'date': m.date.isoformat() if m.date else None
    } for m in meetings]
    
    import json
    return render_template('history.html', meetings=meetings, meetings_json=json.dumps(meetings_json))


def can_edit_meeting(meeting):
    """Everyone may view a meeting; only its owner or an admin may change it."""
    return current_user.is_admin or meeting.user_id == current_user.id


@app.route("/meeting/<int:meeting_id>")
@login_required
def view_meeting(meeting_id):
    """View analysis results for a meeting"""
    meeting = Meeting.query.get_or_404(meeting_id)
    
    # All logged-in users can view all meetings
    results = get_meeting_results(meeting_id)
    return render_template(
        "view_meeting.html",
        meeting=meeting,
        results=results,
    )
    
@app.route("/api/horse/<int:horse_id>/toggle-scratch", methods=["POST"])
@login_required
def toggle_horse_scratch(horse_id):
    """Toggle scratch status and recalculate remaining runners' odds/probabilities"""
    horse = Horse.query.get_or_404(horse_id)
    if not can_edit_meeting(horse.race.meeting):
        return jsonify({'success': False, 'error': 'Only the meeting owner or an admin can change scratchings'}), 403
    horse.is_scratched = not horse.is_scratched
    db.session.commit()

    # The scratching itself is a fact and is always saved. Prices are only
    # recalculated before the jump: after it, the race keeps its jump prices.
    started, started_reason = race_has_started(horse.race)
    if started:
        db.session.commit()  # keeps a start time looked up just now
        return jsonify({
            'success': True,
            'horse_id': horse_id,
            'is_scratched': horse.is_scratched,
            'horse_name': horse.horse_name,
            'repriced': False,
            'message': f'Scratching saved. Prices not recalculated: race {started_reason}.',
        })

    # Force fresh query — don't rely on cached relationship
    active_horses = Horse.query.filter_by(
        race_id=horse.race_id,
        is_scratched=False
    ).join(Prediction).all()

    if active_horses:
        race_horses = Horse.query.filter_by(race_id=horse.race_id).join(Prediction).all()
        before = {h.id: snapshot(h.prediction) for h in race_horses}
        reprice_race([h.prediction for h in active_horses])
        for h in race_horses:
            log_score_change(db.session, h.prediction, h.race_id, 'scratching', before[h.id],
                             detail=f'toggled {horse.horse_name}')

    db.session.commit()

    return jsonify({
        'success': True,
        'horse_id': horse_id,
        'is_scratched': horse.is_scratched,
        'horse_name': horse.horse_name,
        'repriced': bool(active_horses),
    })
@app.route("/api/meeting/<int:meeting_id>/update-bias", methods=["POST"])
@login_required
def update_meeting_bias(meeting_id):
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        return jsonify({'success': False, 'error': 'Only the meeting owner or an admin can change track bias'}), 403
    data = request.get_json()
    new_bias = int(data.get('pace_bias', 0))

    if new_bias not in [-2, -1, 0, 1, 2]:
        return jsonify({'success': False, 'error': 'pace_bias must be -2 to +2'}), 400

    old_bias = meeting.pace_bias or 0
    meeting.pace_bias = new_bias
    db.session.commit()

    races = Race.query.filter_by(meeting_id=meeting_id).all()
    updated_count = 0
    races_skipped = []

    for race in races:
        # A race that has started keeps the scores it had at the jump.
        started, started_reason = race_has_started(race, meeting)
        if started:
            races_skipped.append({'race_number': race.race_number, 'reason': started_reason})
            continue

        position_map = {}

        if race.speed_maps_json:
            try:
                smap = race.speed_maps_json
                if isinstance(smap, str):
                    import json
                    smap = json.loads(smap)

                items = smap.get('payLoad', [{}])[0].get('items', [])
                for item in items:
                    settle = item.get('settle', 99)
                    name = item.get('runnerName', '').strip().lower()
                    if settle <= 2:
                        pos = 'LEADER'
                    elif settle <= 4:
                        pos = 'ONPACE'
                    elif settle <= 8:
                        pos = 'MIDFIELD'
                    else:
                        pos = 'BACKMARKER'
                    position_map[name] = pos
            except Exception as e:
                logger.warning(f"Could not parse speedmap for race {race.id}: {e}")

        active_horses = [h for h in race.horses if not h.is_scratched and h.prediction]
        before = {h.id: snapshot(h.prediction) for h in active_horses}

        for h in active_horses:
            horse_name_norm = h.horse_name.strip().lower()
            running_position = position_map.get(horse_name_norm, '')

            if not running_position:
                continue

            old_adj = _bias_adjustment(running_position, meeting.rail_position or 0, old_bias)
            new_adj = _bias_adjustment(running_position, meeting.rail_position or 0, new_bias)
            diff = new_adj - old_adj

            if diff != 0:
                h.prediction.score = round(h.prediction.score + diff, 1)
                updated_count += 1

        reprice_race([h.prediction for h in active_horses])
        for h in active_horses:
            log_score_change(db.session, h.prediction, race.id, 'pace_bias', before[h.id],
                             detail=f'pace bias {old_bias} -> {new_bias}')

    db.session.commit()
    logger.info(f"✅ Updated pace_bias to {new_bias} for meeting {meeting_id}, adjusted {updated_count} horses")

    return jsonify({
        'success': True,
        'meeting_id': meeting_id,
        'pace_bias': new_bias,
        'updated_horses': updated_count,
        'races_skipped_started': races_skipped,
    })


def _bias_adjustment(running_position, rail_position, pace_bias):
    """
    Score adjustment based on rail position and pace bias.
    Rail position = metres the running rail is out from the fence.
    Wider rail = narrower track = leaders harder to run down.
    """
    # ── Rail modifier ──
    # True rail: no adjustment
    # +15m out: massive leader advantage — up to +15 points for leaders
    if rail_position >= 13:
        rail_mod = 15.0
    elif rail_position >= 10:
        rail_mod = 11.0
    elif rail_position >= 7:
        rail_mod = 7.0
    elif rail_position >= 4:
        rail_mod = 4.0
    elif rail_position >= 1:
        rail_mod = 1.5
    else:
        rail_mod = 0.0  # True rail

    # ── Pace bias modifier ──
    # Each step = 4.0 points base adjustment
    # -2 = strong backmarker, +2 = leaders paradise
    pace_mod = pace_bias * 4.0

    pos = running_position.upper()
    if pos == 'LEADER':
        return rail_mod + pace_mod
    elif pos == 'ONPACE':
        return (rail_mod * 0.65) + (pace_mod * 0.65)
    elif pos == 'MIDFIELD':
        return -((rail_mod * 0.35) + (pace_mod * 0.35))
    elif pos == 'BACKMARKER':
        return -((rail_mod * 0.85) + (pace_mod * 0.85))
    return 0.0

def purge_meetings(meetings):
    """Delete meetings with their races, runners, scores and side-table rows.

    Runs as a handful of bulk SQL statements, not one ORM delete per runner:
    a raceday has thousands of runners and the per-row version timed out.
    Side tables are matched on race_id, the leading column of their indexes.
    Betfair prices are raw market data, so they are kept and only unlinked.
    Does not commit.
    """
    meeting_ids = [m.id for m in meetings]
    if not meeting_ids:
        return 0
    if db.engine.dialect.name == 'postgresql':
        # Fail fast with a message instead of hanging the page if the daily
        # run is writing to these meetings at the same moment.
        db.session.execute(text("SET LOCAL lock_timeout = '30s'"))
    race_ids = [r for (r,) in db.session.query(Race.id).filter(Race.meeting_id.in_(meeting_ids)).all()]
    existing = set(sa_inspect(db.engine).get_table_names())

    def run(sql, ids):
        if ids:
            db.session.execute(text(sql).bindparams(bindparam('ids', expanding=True)), {'ids': ids})

    horses_in_races = 'SELECT id FROM horses WHERE race_id IN :ids'
    run(f'DELETE FROM results WHERE horse_id IN ({horses_in_races})', race_ids)
    run(f'DELETE FROM predictions WHERE horse_id IN ({horses_in_races})', race_ids)
    for table in ('score_history', 'live_odds_snapshots', 'unrated_runners'):
        if table in existing:
            run(f'DELETE FROM {table} WHERE race_id IN :ids', race_ids)
    if 'betfair_prices' in existing:
        run('UPDATE betfair_prices SET horse_id = NULL, race_id = NULL WHERE race_id IN :ids', race_ids)
    run('DELETE FROM horses WHERE race_id IN :ids', race_ids)
    run('DELETE FROM races WHERE id IN :ids', race_ids)
    if 'daily_run_state' in existing:
        run('DELETE FROM daily_run_state WHERE meeting_id IN :ids', meeting_ids)
    run('DELETE FROM meetings WHERE id IN :ids', meeting_ids)
    db.session.expunge_all()  # drop stale ORM copies of the deleted rows
    return len(meeting_ids)


@app.route("/meeting/<int:meeting_id>/delete", methods=["POST"])
@login_required
def delete_meeting(meeting_id):
    """Delete a meeting"""
    meeting = Meeting.query.get_or_404(meeting_id)

    if meeting.user_id != current_user.id and not current_user.is_admin:
        flash("You don't have permission to delete this meeting", "danger")
        return redirect(url_for("history"))

    name = meeting.meeting_name
    purge_meetings([meeting])
    db.session.commit()

    flash(f"Meeting '{name}' deleted", "success")
    return redirect(url_for("history"))


@app.route("/meetings/delete-day", methods=["POST"])
@login_required
def delete_meetings_for_day():
    """Admin only: delete every meeting on one raceday."""
    if not current_user.is_admin:
        flash("Only an admin can delete a whole raceday", "danger")
        return redirect(url_for("history"))
    try:
        day = datetime.strptime(request.form.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        flash("Pick a raceday first", "danger")
        return redirect(url_for("history"))

    meetings = Meeting.query.filter(Meeting.date == day).all()
    try:
        count = purge_meetings(meetings)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.exception("Raceday delete failed for %s", day)
        flash(f"Nothing deleted: the database was busy ({type(e).__name__}). Try again in a minute.", "danger")
        return redirect(url_for("history"))
    flash(f"Deleted {count} meeting(s) for {day:%d-%m-%y}", "success")
    return redirect(url_for("history"))


# ----- Results Tracking Routes -----

@app.route("/results")
@login_required
def results():
    if not current_user.is_admin:
        flash("Access denied. Admin privileges required.", "danger")
        return redirect(url_for("history"))
    """Show meetings needing results - complete ones load via AJAX"""
    from sqlalchemy import func
    
    # ONLY load meetings that need results - SUPER FAST
    needs_results_query = db.session.query(
        Meeting.id,
        Meeting.meeting_name,
        Meeting.uploaded_at,
        User.username,
        func.count(Race.id.distinct()).label('total_races'),
        func.count(Horse.id).label('total_horses'),
        func.count(Result.id).label('horses_with_results')
    ).join(
        User, Meeting.user_id == User.id
    ).outerjoin(
        Race, Meeting.id == Race.meeting_id
    ).outerjoin(
        Horse, Race.id == Horse.race_id
    ).outerjoin(
        Result, Horse.id == Result.horse_id
    ).group_by(
        Meeting.id, Meeting.meeting_name, Meeting.uploaded_at, User.username
    ).having(
        func.count(Horse.id) > func.count(Result.id)
    ).order_by(
        Meeting.uploaded_at.desc()
    ).limit(20).all()
    
    needs_results = []
    
    for row in needs_results_query:
        meeting = Meeting.query.get(row.id)
        races_complete = sum(1 for race in meeting.races 
                           if len(race.horses) > 0 and 
                           sum(1 for h in race.horses if h.result) == len(race.horses))
        
        needs_results.append({
            'id': row.id,
            'meeting_name': row.meeting_name,
            'uploaded_at': row.uploaded_at,
            'user': row.username,
            'total_races': row.total_races or 0,
            'races_complete': races_complete,
            'total_horses': row.total_horses or 0,
            'horses_with_results': row.horses_with_results or 0
        })
    
    return render_template("results.html", 
                          needs_results=needs_results, 
                          results_complete=[])
@app.route("/api/results/complete")
@login_required
def api_results_complete():
    """API endpoint to load completed results"""
    from flask import jsonify
    from sqlalchemy import func
    
    # Load complete meetings
    complete_query = db.session.query(
        Meeting.id,
        Meeting.meeting_name,
        Meeting.uploaded_at,
        User.username,
        func.count(Race.id.distinct()).label('total_races'),
        func.count(Horse.id).label('total_horses')
    ).join(
        User, Meeting.user_id == User.id
    ).outerjoin(
        Race, Meeting.id == Race.meeting_id
    ).outerjoin(
        Horse, Race.id == Horse.race_id
    ).outerjoin(
        Result, Horse.id == Result.horse_id
    ).group_by(
        Meeting.id, Meeting.meeting_name, Meeting.uploaded_at, User.username
    ).having(
        func.count(Horse.id) == func.count(Result.id)
    ).order_by(
        Meeting.uploaded_at.desc()
    ).all()
    
    results_complete = []
    for row in complete_query:
        results_complete.append({
            'id': row.id,
            'meeting_name': row.meeting_name,
            'uploaded_at': row.uploaded_at.isoformat(),
            'user': row.username,
            'total_races': row.total_races or 0,
            'total_horses': row.total_horses or 0
        })
    
    return jsonify(results_complete)

@app.route("/results/<int:meeting_id>")
@login_required
def results_entry(meeting_id):
    """Form to enter results for a meeting"""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        flash("You don't have permission to enter results for this meeting", "danger")
        return redirect(url_for("history"))
    results = get_meeting_results(meeting_id)
    
    # Add result data to each horse
    for race in results['races']:
        for horse in race['horses']:
            # Find the horse record to get any existing result
            horse_record = Horse.query.filter_by(
                race_id=Race.query.filter_by(
                    meeting_id=meeting_id, 
                    race_number=race['race_number']
                ).first().id,
                horse_name=horse['horse_name']
            ).first()
            
            if horse_record and horse_record.result:
                horse['result_finish'] = horse_record.result.finish_position
                horse['result_sp'] = horse_record.result.sp
            else:
                horse['result_finish'] = None
                horse['result_sp'] = None
            
            horse['horse_id'] = horse_record.id if horse_record else None
    
    return render_template("results_entry.html", meeting=meeting, results=results)


@app.route("/results/<int:meeting_id>/save", methods=["POST"])
@login_required
def save_results(meeting_id):
    """Save results for a race"""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not can_edit_meeting(meeting):
        flash("You don't have permission to enter results for this meeting", "danger")
        return redirect(url_for("history"))
    
    race_number = request.form.get('race_number', type=int)
    
    if not race_number:
        flash("No race specified", "danger")
        return redirect(url_for('results_entry', meeting_id=meeting_id))
    
    race = Race.query.filter_by(meeting_id=meeting_id, race_number=race_number).first()
    
    if not race:
        flash(f"Race {race_number} not found", "danger")
        return redirect(url_for('results_entry', meeting_id=meeting_id))
    
    # Collect all horse results from form
    errors = []
    results_to_save = []
    
    for horse in race.horses:
        finish_key = f"finish_{horse.id}"
        sp_key = f"sp_{horse.id}"
        
        finish = request.form.get(finish_key, type=int)
        sp = request.form.get(sp_key, type=float)
        
        if finish is None:
            errors.append(f"Missing finish position for {horse.horse_name}")
        elif finish not in [0, 1, 2, 3, 4, 5]:  # Added 0 for scratched
            errors.append(f"Invalid finish position for {horse.horse_name}")
        
        # Require SP for every horse that RAN, including unplaced ones (finish 5).
        #
        # This used to read `finish in [1, 2, 3, 4]`, so a price was only ever
        # demanded from the placegetters. That is the origin of the 1,489 broken
        # races: in them 100% of top-four finishers carry a price against 1.2% of
        # unplaced runners, which makes "has a price" almost the same fact as
        # "finished in the first four". Training then drops the unpriced rows and
        # learns from a field that already placed. Demanding the full book here is
        # what stops that data being created in the first place.
        if finish in [1, 2, 3, 4, 5]:
            if sp is None:
                errors.append(
                    f"Missing SP for {horse.horse_name}. Every runner needs a "
                    f"starting price, not just the placegetters — a part-priced "
                    f"race cannot be used to train or evaluate a model."
                )
            elif sp < 1.01 or sp > 999:
                errors.append(f"Invalid SP for {horse.horse_name} (must be $1.01 - $999)")
        
        if finish is not None:
            results_to_save.append({
                'horse': horse,
                'finish': finish,
                'sp': sp if finish > 0 else None  # NULL SP for scratched horses
            })
    
    if errors:
        for error in errors:
            flash(error, "danger")
        return redirect(url_for('results_entry', meeting_id=meeting_id))
    
    # All validation passed - save results
    for item in results_to_save:
        horse = item['horse']
        
        # Update existing or create new
        if horse.result:
            horse.result.finish_position = item['finish']
            horse.result.sp = item['sp']  # Will be None for scratched horses
            horse.result.recorded_at = datetime.utcnow()
            horse.result.recorded_by = current_user.id
        else:
            result = Result(
                horse_id=horse.id,
                finish_position=item['finish'],
                sp=item['sp'],  # Will be None for scratched horses
                recorded_by=current_user.id
            )
            db.session.add(result)
    
    refresh_meeting_results_flags(db.session, meeting_id)
    db.session.commit()
    flash(f"Race {race_number} results saved successfully", "success")

    # Report the saved book's quality. The validation above should keep every
    # race on the right side of this, so a warning here means something reached
    # the database by another route — worth seeing now rather than discovering it
    # in a backtest weeks later.
    book = race_book_quality(
        (item['sp'], item['finish']) for item in results_to_save
    )
    if not book['usable']:
        flash(
            f"⚠️ Race {race_number} will be EXCLUDED from model training: "
            f"{book['reason']}.",
            "warning",
        )
    elif book['suspicious_overround']:
        flash(
            f"⚠️ Race {race_number}'s prices sum to {book['overround']:.3f}. A "
            f"complete book sums above 1.0 — below that, backing every runner "
            f"would show a profit, so check these prices.",
            "warning",
        )
    
    # Check if all races are complete
    all_complete = True
    for r in meeting.races:
        for h in r.horses:
            if h.result is None:
                all_complete = False
                break
        if not all_complete:
            break
    
    if all_complete:
        flash(f"All results for {meeting.meeting_name} are now complete!", "success")
    
    return redirect(url_for('results_entry', meeting_id=meeting_id))


@app.route("/admin", methods=["GET", "POST"])
@login_required
def admin_panel():
    if not current_user.is_admin:
        flash("Access denied", "danger")
        return redirect(url_for("history"))
    
    from models import Component  # ADD THIS IMPORT
    
    if request.method == "POST":
        action = request.form.get("action")
        
        if action == "create_user":
            username = (request.form.get("username") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password") or ""
            is_admin = bool(request.form.get("is_admin"))
            
            if not username or not email or not password:
                flash("All fields are required", "danger")
            elif not re.fullmatch(r"[A-Za-z0-9_.@-]{2,80}", username):
                flash("Username must be 2-80 letters, numbers or . _ - @", "danger")
            elif len(email) > 120 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                flash("Enter a valid email address", "danger")
            elif User.query.filter_by(username=username).first():
                flash(f"Username '{username}' already exists", "danger")
            elif User.query.filter_by(email=email).first():
                flash(f"Email '{email}' already exists", "danger")
            elif len(password) < MIN_PASSWORD_LENGTH:
                flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters", "danger")
            else:
                new_user = User(username=username, email=email, is_admin=is_admin)
                new_user.set_password(password)
                db.session.add(new_user)
                db.session.commit()
                log_security_event('admin-create-user', target=username, admin=is_admin)
                flash(f"User '{username}' created successfully", "success")
        
        elif action == "invite_user":
            email = (request.form.get("email") or "").strip().lower()
            if len(email) > 120 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                flash("Enter a valid email address", "danger")
            elif User.query.filter(func.lower(User.email) == email).first():
                flash(f"'{email}' already has an account", "danger")
            else:
                # A fresh invite replaces any open one for the same address.
                for old_invite in invites.open_invites():
                    if old_invite.email == email:
                        old_invite.revoked_at = datetime.utcnow()
                db.session.commit()
                invite, token = invites.create_invite(email, created_by_id=current_user.id)
                link = url_for("signup", token=token, _external=True)
                sent = invites.send_invite_email(email, link)
                invite.email_sent = sent
                db.session.commit()
                log_security_event('admin-invite', target=email, emailed=sent)
                if sent:
                    flash(f"Sign-up link emailed to {email}", "success")
                else:
                    reason = ("Email is not set up yet" if not invites.email_configured()
                              else "The email failed to send")
                    flash(f"{reason}. Send {email} this link yourself: {link}", "warning")

        elif action == "revoke_invite":
            invite = db.session.get(Invite, request.form.get("invite_id", type=int) or 0)
            if invite and not invite.used_at:
                invite.revoked_at = datetime.utcnow()
                db.session.commit()
                log_security_event('admin-revoke-invite', target=invite.email)
                flash(f"Invite for {invite.email} cancelled", "success")
            else:
                flash("Invite not found", "danger")

        elif action == "delete_user":
            user_id = request.form.get("user_id")
            user = User.query.get(user_id)
            
            if not user:
                flash("User not found", "danger")
            elif user.id == current_user.id:
                flash("You cannot delete your own account", "danger")
            else:
                username = user.username
                db.session.delete(user)
                db.session.commit()
                log_security_event('admin-delete-user', target=username)
                flash(f"User '{username}' deleted", "success")
        
        elif action == "reset_password":
            user_id = request.form.get("user_id")
            new_password = request.form.get("new_password") or ""
            user = User.query.get(user_id)
            
            if not user:
                flash("User not found", "danger")
            elif len(new_password) < MIN_PASSWORD_LENGTH:
                flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters", "danger")
            else:
                user.set_password(new_password)
                db.session.commit()
                log_security_event('admin-reset-password', target_user_id=user.id)
                flash(f"Password reset for '{user.username}'", "success")
        
        elif action == "toggle_admin":
            user_id = request.form.get("user_id")
            user = User.query.get(user_id)
            
            if not user:
                flash("User not found", "danger")
            elif user.id == current_user.id:
                flash("You cannot change your own admin status", "danger")
            else:
                user.is_admin = not user.is_admin
                db.session.commit()
                status = "admin" if user.is_admin else "regular user"
                log_security_event('admin-toggle-admin', target_user_id=user.id, now=status)
                flash(f"'{user.username}' is now a {status}", "success")
        
        elif action == "toggle_active":
            user_id = request.form.get("user_id")
            user = User.query.get(user_id)
            
            if not user:
                flash("User not found", "danger")
            elif user.id == current_user.id:
                flash("You cannot deactivate your own account", "danger")
            else:
                user.is_active = not user.is_active
                db.session.commit()
                status = "activated" if user.is_active else "deactivated"
                log_security_event('admin-toggle-active', target_user_id=user.id, now=status)
                flash(f"'{user.username}' has been {status}", "success")
        
        elif action == "change_my_password":
            current_password = request.form.get("current_password")
            new_password = request.form.get("new_password") or ""
            confirm_password = request.form.get("confirm_password")
            
            if not current_user.check_password(current_password):
                flash("Current password is incorrect", "danger")
            elif len(new_password) < MIN_PASSWORD_LENGTH:
                flash(f"New password must be at least {MIN_PASSWORD_LENGTH} characters", "danger")
            elif new_password != confirm_password:
                flash("New passwords do not match", "danger")
            else:
                current_user.set_password(new_password)
                db.session.commit()
                # The new password changes the login fingerprint, which logs
                # out every other browser on this account. Sign this one back in.
                login_user(current_user._get_current_object())
                log_security_event('password-changed')
                flash("Your password has been changed successfully", "success")
        
        # NEW COMPONENT ACTIONS START HERE
        elif action == "create_component":
            comp_name = request.form.get("component_name")
            comp_key = request.form.get("component_key") or normalize_component_key(comp_name)
            appearances = request.form.get("appearances", type=int, default=0)
            wins = request.form.get("wins", type=int, default=0)
            roi = request.form.get("roi", type=float, default=0.0)
            is_active = bool(request.form.get("is_active"))
            notes = request.form.get("notes", "")
            
            if not comp_name:
                flash("Component name is required", "danger")
            elif Component.query.filter_by(component_name=comp_name).first():
                flash(f"Component '{comp_name}' already exists", "danger")
            else:
                strike_rate = (wins / appearances * 100) if appearances > 0 else 0.0
                
                new_component = Component(
                    component_name=comp_name,
                    component_key=comp_key,
                    appearances=appearances,
                    wins=wins,
                    strike_rate=strike_rate,
                    roi_percentage=roi,
                    is_active=is_active,
                    notes=notes
                )
                db.session.add(new_component)
                db.session.commit()
                flash(f"Component '{comp_name}' created successfully", "success")
        
        elif action == "edit_component":
            comp_id = request.form.get("component_id")
            component = Component.query.get(comp_id)
            
            if not component:
                flash("Component not found", "danger")
            else:
                component.component_name = request.form.get("component_name", component.component_name)
                component.component_key = request.form.get("component_key") or normalize_component_key(component.component_name)
                component.appearances = request.form.get("appearances", type=int, default=component.appearances)
                component.wins = request.form.get("wins", type=int, default=component.wins)
                component.roi_percentage = request.form.get("roi", type=float, default=component.roi_percentage)
                component.notes = request.form.get("notes", "")
                
                # Recalculate strike rate
                if component.appearances > 0:
                    component.strike_rate = (component.wins / component.appearances) * 100
                else:
                    component.strike_rate = 0.0
                
                component.last_updated = datetime.utcnow()
                db.session.commit()
                flash(f"Component '{component.component_name}' updated successfully", "success")
        
        elif action == "toggle_component":
            comp_id = request.form.get("component_id")
            component = Component.query.get(comp_id)
            
            if not component:
                flash("Component not found", "danger")
            else:
                component.is_active = not component.is_active
                component.last_updated = datetime.utcnow()
                db.session.commit()
                status = "activated" if component.is_active else "deactivated"
                flash(f"Component '{component.component_name}' has been {status}", "success")
        
        elif action == "delete_component":
            comp_id = request.form.get("component_id")
            component = Component.query.get(comp_id)
            
            if not component:
                flash("Component not found", "danger")
            else:
                comp_name = component.component_name
                db.session.delete(component)
                db.session.commit()
                flash(f"Component '{comp_name}' deleted", "success")
        # NEW COMPONENT ACTIONS END HERE
        
        return redirect(url_for("admin_panel"))
    
    # Get stats
    users = User.query.all()
    total_meetings = Meeting.query.count()
    
    users_data = []
    for user in users:
        meeting_count = Meeting.query.filter_by(user_id=user.id).count()
        users_data.append({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_admin': user.is_admin,
            'member_only': bool(getattr(user, 'member_only', False)),
            'is_active': user.is_active,
            'meeting_count': meeting_count,
            'last_login': user.last_login,
            'created_at': user.created_at
        })
    
    stats = {
        'total_users': len(users),
        'total_meetings': total_meetings,
        'users': users_data
    }
    
    # NEW: Get component stats
    components = Component.query.order_by(Component.roi_percentage.desc()).all()
    
    components_data = []
    for comp in components:
        components_data.append({
            'id': comp.id,
            'name': comp.component_name,
            'key': comp.component_key or normalize_component_key(comp.component_name),
            'is_active': comp.is_active,
            'appearances': comp.appearances,
            'wins': comp.wins,
            'strike_rate': comp.strike_rate,
            'roi': comp.roi_percentage,
            'notes': comp.notes,
            'last_updated': comp.last_updated
        })
    
    stats['components'] = components_data
    # END NEW

    stats['invites'] = invites.open_invites()
    stats['email_configured'] = invites.email_configured()

    return render_template("admin.html", stats=stats)



def _build_canonical_analyzer_selections(track_filter='', min_score_filter=None, date_from='', date_to='', limit_param='all'):
    """Return the Analyzer Data page's canonical historical top-pick selections.

    This is the single source of truth for Analyzer historical selections and
    flat $10 performance.  Consumers may change stake sizing, but must not
    rebuild their own Analyzer top-pick query.
    """
    q = db.session.query(
        Meeting.id,
        Meeting.uploaded_at,
        Meeting.date,
        Race.id,
        Race.race_number,
        Prediction.score,
        Prediction.win_probability,
        Result.finish_position,
        Result.sp,
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)

    rows = q.order_by(Meeting.uploaded_at.desc(), Race.id.desc()).all()

    from collections import defaultdict
    races = defaultdict(list)
    race_keys_ordered = []
    for meeting_id, uploaded, meeting_date, race_id, race_number, score, probability, finish_pos, sp in rows:
        key = (meeting_id, race_number)
        if key not in races:
            race_keys_ordered.append(key)
        sort_dt = meeting_date or uploaded or datetime.min
        races[key].append({
            'race_id': race_id,
            'race_number': race_number,
            'score': score or 0,
            'probability': _parse_probability_percent(probability),
            'probability_source_field': 'predictions.win_probability' if probability not in (None, '') else None,
            'finish_position': finish_pos,
            'sp': float(sp or 0),
            'sort_key': sort_dt.isoformat() if hasattr(sort_dt, 'isoformat') else str(sort_dt),
        })

    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_keys_ordered = race_keys_ordered[:limit]

    selections = []
    for key in race_keys_ordered:
        runners = races[key]
        race_probability_sum = sum(h['probability'] or 0.0 for h in runners)
        for runner in runners:
            runner['kelly_probability'] = (runner['probability'] / race_probability_sum) if race_probability_sum > 0 and runner['probability'] is not None else None
        top = max(runners, key=lambda h: h['score'])
        if min_score_filter and top['score'] < min_score_filter:
            continue
        selections.append(top)
    return selections


def _summarise_analyzer_selections(selections, stake=10.0):
    """Summarise canonical Analyzer selections using flat win-bet staking."""
    total_races = len(selections)
    top_pick_wins = sum(1 for sel in selections if sel.get('finish_position') == 1)
    top_pick_places = sum(1 for sel in selections if sel.get('finish_position') in [1, 2, 3])
    total_profit = 0.0
    winner_sps = []
    for sel in selections:
        won = sel.get('finish_position') == 1
        sp = float(sel.get('sp') or 0)
        if won:
            total_profit += (sp * stake - stake)
            if sp > 0:
                winner_sps.append(sp)
        else:
            total_profit -= stake
    return {
        'total_races': total_races,
        'top_pick_wins': top_pick_wins,
        'top_pick_places': top_pick_places,
        'strike_rate': (top_pick_wins / total_races * 100) if total_races else 0,
        'place_rate': (top_pick_places / total_races * 100) if total_races else 0,
        'roi': (total_profit / (total_races * stake) * 100) if total_races else 0,
        'total_profit': total_profit,
        'avg_winner_sp': (sum(winner_sps) / len(winner_sps)) if winner_sps else 0,
    }

def _all_track_names():
    """Every track ever uploaded, for the data page track dropdowns."""
    names = db.session.query(Meeting.meeting_name).distinct().all()
    out = set()
    for (n,) in names:
        if not n:
            continue
        out.add(n.split('_', 1)[1] if '_' in n else n)
    return sorted(out)


@app.route("/data")
@login_required
def data_analytics():
    if not current_user.is_admin:
        flash("Access denied. Admin privileges required.", "danger")
        return redirect(url_for("history"))

    track_filter = request.args.get('track', '')
    min_score_filter = request.args.get('min_score', type=float)
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')

    track_list = _all_track_names()

    canonical_selections = _build_canonical_analyzer_selections(
        track_filter=track_filter,
        min_score_filter=min_score_filter,
        date_from=date_from,
        date_to=date_to,
        limit_param=limit_param,
    )
    canonical_summary = _summarise_analyzer_selections(canonical_selections)
    total_races = canonical_summary['total_races']
    top_pick_wins = canonical_summary['top_pick_wins']
    top_pick_places = canonical_summary['top_pick_places']
    strike_rate = canonical_summary['strike_rate']
    place_rate = canonical_summary['place_rate']
    roi = canonical_summary['roi']
    total_profit = canonical_summary['total_profit']
    avg_winner_sp = canonical_summary['avg_winner_sp']

    # Best bets stats (already limited to 500, keep as-is)
    best_bets_stats = None
    try:
        best_bet_predictions = db.session.query(Prediction, Result, Horse).join(
            Horse, Prediction.horse_id == Horse.id
        ).join(
            Result, Horse.id == Result.horse_id
        ).join(
            Race, Horse.race_id == Race.id
        ).filter(
            Prediction.best_bet_flagged_at.isnot(None),
            Prediction.best_bet_flagged_at < Race.start_time_utc,
            Result.finish_position > 0,
            Race.results_incomplete.isnot(True),
        ).limit(500).all()

        if best_bet_predictions:
            total_bets = len(best_bet_predictions)
            wins = sum(1 for pred, res, horse in best_bet_predictions if res.finish_position == 1)
            places = sum(1 for pred, res, horse in best_bet_predictions if res.finish_position in [1, 2, 3])
            stake_per_bet = 10
            total_staked = total_bets * stake_per_bet
            total_return = sum(
                stake_per_bet * res.sp
                for pred, res, horse in best_bet_predictions
                if res.finish_position == 1 and res.sp
            )
            profit = total_return - total_staked
            bb_roi = (profit / total_staked * 100) if total_staked > 0 else 0

            component_performance = {}
            for pred, res, horse in best_bet_predictions:
                if pred.notes:
                    components = parse_notes_components(pred.notes)
                    for comp_name in components.keys():
                        if comp_name not in component_performance:
                            component_performance[comp_name] = {'bets': 0, 'wins': 0, 'staked': 0, 'return': 0}
                        component_performance[comp_name]['bets'] += 1
                        component_performance[comp_name]['staked'] += stake_per_bet
                        if res.finish_position == 1 and res.sp:
                            component_performance[comp_name]['wins'] += 1
                            component_performance[comp_name]['return'] += stake_per_bet * res.sp

            for comp in component_performance.values():
                comp['profit'] = comp['return'] - comp['staked']
                comp['roi'] = (comp['profit'] / comp['staked'] * 100) if comp['staked'] > 0 else 0
                comp['sr'] = (comp['wins'] / comp['bets'] * 100) if comp['bets'] > 0 else 0

            component_performance = dict(sorted(component_performance.items(), key=lambda x: x[1]['roi'], reverse=True))

            best_bets_stats = {
                'total_bets': total_bets,
                'wins': wins,
                'places': places,
                'strike_rate': (wins / total_bets * 100) if total_bets else 0,
                'place_rate': (places / total_bets * 100) if total_bets else 0,
                'total_staked': total_staked,
                'total_return': total_return,
                'profit': profit,
                'roi': bb_roi,
                'component_performance': component_performance
            }
    except Exception as e:
        print(f"Error calculating Best Bets stats: {e}")

    return render_template("data.html",
        total_races=total_races,
        strike_rate=strike_rate,
        place_rate=place_rate,
        top_pick_wins=top_pick_wins,
        top_pick_places=top_pick_places,
        roi=roi,
        total_profit=total_profit,
        avg_winner_sp=avg_winner_sp,
        track_list=track_list,
        best_bets_stats=best_bets_stats,
        filters={
            'track': track_filter,
            'min_score': min_score_filter,
            'date_from': date_from,
            'date_to': date_to,
            'limit': int(limit_param) if limit_param != 'all' else 'all'
        }
    )



# One column list for both the champion and the challenger panels: the whole
# point of showing ROI / strike rate on both cards is that the two are directly
# comparable, which they only are while they come from the same table and the
# same columns.
_ML_MODEL_SUMMARY_COLUMNS = """
            bm.id, bm.run_id, bm.model_type, bm.model_name, bm.combined_score,
            bm.validation_roi, bm.validation_strike_rate, bm.validation_bets,
            bm.selection_metrics, bm.promotion_reason, bm.is_active,
            bm.scoring_formula_version
"""


# Champion Score comparability lives in scoring_versions.py: pure functions,
# importable and testable without standing up Flask or a database.
champion_scores_comparable = scores_comparable
group_scores_by_formula_version = group_by_formula_version


def _current_scoring_formula_version():
    """The formula version this deployment's backtest.py would produce.

    Imported lazily: app.py must not pull backtest.py (and its ML stack) in at
    module import time just to render a page.
    """
    try:
        from backtest import SCORING_FORMULA_VERSION
        return SCORING_FORMULA_VERSION
    except Exception:
        return None


def _ml_model_summary_from_row(row):
    """Map one backtest_best_model row to the summary dict the panels render."""
    metrics = {}
    if row.selection_metrics:
        try:
            metrics = json.loads(row.selection_metrics)
        except Exception:
            metrics = {}
    # validation_roi / validation_strike_rate / validation_bets are written
    # straight from this same selection_metrics dict at save time (see
    # backtest.save_best_model_to_db), so reading the JSON when a column is
    # NULL reports the model's own numbers on older rows instead of a blank
    # field — and does it identically for champion and challenger.
    roi = row.validation_roi if row.validation_roi is not None else metrics.get('roi')
    strike_rate = (row.validation_strike_rate if row.validation_strike_rate is not None
                   else metrics.get('strike_rate'))
    bets = row.validation_bets if row.validation_bets is not None else metrics.get('number_of_bets')
    return {
        'model_id': row.id,
        'run_id': row.run_id,
        'model_type': row.model_type,
        'model_name': row.model_name,
        'champion_score': row.combined_score,
        'selection_score': row.combined_score,  # Backward-compatible alias for templates or clients.
        'roi': roi,
        'strike_rate': strike_rate,
        'bets': bets,
        'log_loss': metrics.get('log_loss'),
        # Race-level probability quality: mean -log P(actual winner) per race,
        # and the same relative to the FLB-corrected market (negative = the
        # model's race probabilities beat the market's). The v8 Champion Score
        # term. None on rows measured before it existed.
        'race_log_loss': metrics.get('race_log_loss'),
        'race_log_loss_vs_market': metrics.get('race_log_loss_vs_market'),
        'race_calibration_beta': (metrics.get('race_calibration') or {}).get('beta'),
        'brier_score': metrics.get('brier_score'),
        'calibration': metrics.get('calibration') or {},
        'validation_period': metrics.get('validation_period') or {},
        'promotion_reason': row.promotion_reason,
        'beat_champion': bool(row.is_active) or str(row.promotion_reason or '').lower().startswith('promoted:'),
        'completed_at': getattr(row, 'completed_at', None),
        # Which scoring rule produced champion_score. Carried through so no
        # panel, chart or client can compare two scores without knowing whether
        # they are the same unit.
        'scoring_formula_version': getattr(row, 'scoring_formula_version', None),
        'scoring_formula_is_current': (
            getattr(row, 'scoring_formula_version', None) is not None
            and getattr(row, 'scoring_formula_version', None) == _current_scoring_formula_version()
        ),
    }


def latest_ml_challenger_summary():
    """Return the newest completed run's overall winner and champion comparison."""
    try:
        row = db.session.execute(text(f"""
            SELECT {_ML_MODEL_SUMMARY_COLUMNS}, br.completed_at
            FROM backtest_best_model bm
            JOIN backtest_runs br ON br.id = bm.run_id
            WHERE br.status = 'complete'
            ORDER BY br.completed_at DESC NULLS LAST, bm.created_at DESC, bm.id DESC
            LIMIT 1
        """)).fetchone()
        if not row:
            return None
        return _ml_model_summary_from_row(row)
    except Exception as exc:
        logger.warning("Unable to load latest ML challenger summary: %s", exc)
        return {'error': str(exc)}


def champion_model_backtest_summary(model_id=None, run_id=None):
    """Return the active champion's own backtest metrics (ROI, strike rate, ...).

    Deliberately the same query and mapper as latest_ml_challenger_summary, run
    against the champion's own row instead of the newest completed run's, so the
    two panels report numbers produced the same way. Looks the row up by model
    id when the loaded artifact carries one, and otherwise by the champion's
    training/backtest run id (run 204 for the current champion).
    """
    if model_id is None and run_id is None:
        return None
    try:
        row = None
        if model_id is not None:
            row = db.session.execute(text(f"""
                SELECT {_ML_MODEL_SUMMARY_COLUMNS}, br.completed_at
                FROM backtest_best_model bm
                LEFT JOIN backtest_runs br ON br.id = bm.run_id
                WHERE bm.id = :model_id
                LIMIT 1
            """), {'model_id': model_id}).fetchone()
        if row is None and run_id is not None:
            # A promoting run saves a single backtest_best_model row, but order
            # by is_active anyway so the champion wins if a run ever saved more.
            row = db.session.execute(text(f"""
                SELECT {_ML_MODEL_SUMMARY_COLUMNS}, br.completed_at
                FROM backtest_best_model bm
                LEFT JOIN backtest_runs br ON br.id = bm.run_id
                WHERE bm.run_id = :run_id
                ORDER BY bm.is_active DESC, bm.combined_score DESC NULLS LAST, bm.id DESC
                LIMIT 1
            """), {'run_id': run_id}).fetchone()
        if row is None:
            return None
        return _ml_model_summary_from_row(row)
    except Exception as exc:
        logger.warning("Unable to load champion backtest summary (model_id=%s run_id=%s): %s",
                       model_id, run_id, exc)
        return {'error': str(exc)}


_ML_DATA_CACHE = {}
_ML_DATA_CACHE_SECONDS = 600


def _ml_data_cached(name, key, compute):
    """Run compute() at most once per 10 minutes per filter set, and log how long it took.

    The ML Data page runs many whole-history queries; the timings in the log
    (ML_DATA_TIMING) show which one is slow.
    """
    import time as _time
    cache_key = (name, key)
    hit = _ML_DATA_CACHE.get(cache_key)
    if hit and _time.time() - hit[0] < _ML_DATA_CACHE_SECONDS:
        return hit[1]
    started = _time.time()
    value = compute()
    logger.info("ML_DATA_TIMING section=%s seconds=%.2f", name, _time.time() - started)
    _ML_DATA_CACHE[cache_key] = (_time.time(), value)
    return value


@app.route("/ml-data")
@login_required
def ml_data_analytics():
    """ML-specific data analytics page, using ml_score as the primary selection metric."""
    if not current_user.is_admin:
        flash("Access denied. Admin privileges required.", "danger")
        return redirect(url_for("history"))

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    champion_since = current_champion_since()
    filter_key = (track_filter, date_from, date_to, limit_param, champion_since)
    import time as _time
    page_started = _time.time()

    track_list = _all_track_names()

    active_model_metadata = None
    active_model_metadata_error = None
    no_active_champion = False
    latest_challenger = _ml_data_cached('latest_challenger', (), latest_ml_challenger_summary)
    try:
        # Imported inside its own try so a NoActiveChampionError handler can
        # never reference an unbound name if the import itself fails.
        from ml_predict import NoActiveChampionError, active_production_model_metadata
        try:
            active_model_metadata = active_production_model_metadata()
            # The champion card shows ROI / strike rate from the champion's own
            # backtest run, read through the same helper the challenger card
            # uses, so the two cards can be compared line for line.
            champion_backtest = champion_model_backtest_summary(
                model_id=active_model_metadata.get('model_id'),
                run_id=active_model_metadata.get('training_backtest_run_id'),
            ) or {}
            if champion_backtest.get('error'):
                champion_backtest = {}
            # Set unconditionally (None when the champion's row has no metrics)
            # so the template always has the fields and renders 'Unknown'.
            active_model_metadata['roi'] = champion_backtest.get('roi')
            active_model_metadata['strike_rate'] = champion_backtest.get('strike_rate')
            active_model_metadata['bets'] = champion_backtest.get('bets')
            active_model_metadata['champion_score'] = champion_backtest.get('champion_score')
            active_model_metadata['race_log_loss'] = champion_backtest.get('race_log_loss')
            active_model_metadata['race_log_loss_vs_market'] = champion_backtest.get('race_log_loss_vs_market')
            active_model_metadata['race_calibration_beta'] = champion_backtest.get('race_calibration_beta')
            # The formula that produced champion_score, so the page can refuse to
            # present it as comparable with a challenger scored by another rule.
            active_model_metadata['scoring_formula_version'] = champion_backtest.get('scoring_formula_version')
            active_model_metadata['scoring_formula_is_current'] = champion_backtest.get('scoring_formula_is_current')
        except NoActiveChampionError as e:
            # Not an error to fix: the pipeline is deliberately running with no
            # champion, so the page says so in those words rather than showing a
            # broken-looking "metadata unavailable" line.
            no_active_champion = True
            active_model_metadata_error = (
                "No active champion model. No ML picks are being generated, on purpose — scoring stays "
                "off until a model trained and validated under the current rules earns promotion."
            )
            logger.warning("ML Data page: no active champion model — live ML scoring is producing no picks: %s", e)
    except Exception as e:
        active_model_metadata_error = str(e)
        logger.warning("Unable to inspect active production ML model for ML Data page: %s", e)

    logger.info("ML_DATA_TIMING section=champion_and_header seconds=%.2f", _time.time() - page_started)

    # The champion-metadata lookup above reads the DB inside a try/except. On
    # Postgres a statement that fails leaves the whole transaction aborted, and
    # every later query in this request raises InFailedSqlTransaction — which
    # each of the three blocks below catches and turns into an empty panel. The
    # page then reads "no settled Value Edge bets yet" when the truth is that
    # the query never ran, which is the same silent-empty-panel failure this
    # column has already been debugged for once. Nothing on this page writes,
    # so clearing the transaction here costs nothing and cannot lose work.
    db.session.rollback()

    ml_performance_stats = None
    try:
        ml_performance_stats = _ml_data_cached('ml_performance', filter_key, lambda: calculate_ml_performance_stats(
            track_filter=track_filter,
            date_from=date_from,
            date_to=date_to,
            limit_param=limit_param,
            since=champion_since,
        ))
    except Exception as e:
        # Rolled back for the same reason as above: whichever of these three
        # calculations fails, the two after it must still get a usable session
        # rather than inheriting an aborted transaction and blanking too.
        db.session.rollback()
        logger.warning("Error calculating ML performance stats: %s", e, exc_info=True)

    ablation_report = None
    try:
        import feature_ablation
        ablation_report = feature_ablation.latest_report(db.engine)
    except Exception as e:
        db.session.rollback()
        logger.info("No feature ablation report to show yet: %s", e)

    import data_checks
    data_check_failures = data_checks.latest_failures(db.session)
    logger.info("ML_DATA_TIMING section=page_total seconds=%.2f", _time.time() - page_started)

    return render_template("ml_data.html",
        champion_since=champion_since,
        data_check_failures=data_check_failures,
        ablation_report=ablation_report,
        champion_scores_comparable=champion_scores_comparable(
            active_model_metadata, latest_challenger),
        ml_performance_stats=ml_performance_stats,
        value_edge_min_threshold_pct=VALUE_EDGE_MIN_THRESHOLD_PCT,
        active_model_metadata=active_model_metadata,
        active_model_metadata_error=active_model_metadata_error,
        no_active_champion=no_active_champion,
        latest_challenger=latest_challenger,
        track_list=track_list,
        filters={
            'track': track_filter,
            'date_from': date_from,
            'date_to': date_to,
            'limit': int(limit_param) if limit_param != 'all' else 'all'
        }
    )


@app.route("/ml-meetings")
@login_required
def ml_meetings():
    """List of meetings that have ML scores, linking to the ML meeting view."""
    from sqlalchemy import text as sa_text
    scored_ids_rows = db.session.execute(sa_text("""
        SELECT DISTINCT rc.meeting_id
        FROM predictions p
        JOIN horses h ON h.id = p.horse_id
        JOIN races rc ON rc.id = h.race_id
        WHERE p.ml_score IS NOT NULL
    """)).fetchall()
    scored_ids = {r[0] for r in scored_ids_rows}

    meetings = Meeting.query.filter(Meeting.id.in_(scored_ids)).order_by(
        Meeting.date.asc(), Meeting.uploaded_at.desc()
    ).all()

    meetings_json = [{
        'id': m.id,
        'meeting_name': m.meeting_name,
        'user': m.user.username if m.user else 'unknown',
        'uploaded_at': m.uploaded_at.isoformat() if m.uploaded_at else None,
        'date': m.date.isoformat() if m.date else None
    } for m in meetings]

    import json
    return render_template('ml_meetings.html', meetings=meetings, meetings_json=json.dumps(meetings_json))




def _derive_ml_race_book(runners, score_getter, probability_getter=None):
    """Derive ML-only 110% book values for one race's runners.

    Returns a mapping of runner index to fair probability, 110% probability
    percentage, assessed odds and where the fair probability came from. This
    mirrors the ML meeting page logic and intentionally does not use Analyzer
    predicted_odds or win_probability.

    probability_getter returns a runner's stored race win probability
    (predictions.ml_win_probability, 0-1) or None. Those are the model's own
    probabilities and are used whenever the race has any; they are
    renormalised over the runners that have one, so a late scratching spreads
    its share over the field. Only a race scored before probabilities were
    stored falls back to each runner's share of ml_score, and its entries say
    so ('probability_source'): that share is not a probability, and nothing
    that sizes a stake or strikes a value edge may read it as one.
    """
    from ml_predict import race_fair_probabilities

    # One definition of "the model's fair win probability", shared with the
    # value edge and the Kelly solver in ml_predict, so the book shown on the
    # page and the edge/stake computed against it cannot drift apart.
    stored = [probability_getter(runner) for runner in runners] if probability_getter else [None] * len(runners)
    fair_probabilities_list, probability_source = race_fair_probabilities(
        stored, [score_getter(runner) for runner in runners],
    )

    book = {}
    for idx, fair_probability in enumerate(fair_probabilities_list):
        if fair_probability is None:
            continue
        probability_110 = fair_probability * 1.10
        probability_110_pct = probability_110 * 100.0
        book[idx] = {
            'ml_fair_probability': fair_probability,
            'ml_probability_110': probability_110,
            'ml_probability_110_pct': probability_110_pct,
            'ml_assessed_odds': (1 / probability_110) if probability_110 > 0 else None,
            'probability_source': probability_source,
        }
    return book


def _apply_stored_market_edges(results, meeting_id):
    """Attach the stored live market's value edge and Kelly stake to a meeting's races.

    This is the primary pricing path for the ML meeting page. It reads
    `live_odds_snapshots` — the table odds_ingest.py fills — through
    ml_predict, rather than fetching a bookmaker inside the request the way
    _apply_joint_kelly_stakes below has to. That matters because the direct
    fetch is the part that was failing: when it returned nothing, both columns
    stayed empty for the whole card and the page rendered as though the market
    simply had no opinion.

    Returns the set of race numbers that were priced, so the caller can fall
    back to the live-fetch path for races this one could not price. Every horse
    dict is given `value_edge_pct` and `kelly_stake_pct` keys either way, so the
    template never has to guess whether pricing was attempted.
    """
    from ml_predict import compute_live_market_edges_for_meeting, persist_live_market_edges

    for race in results['races']:
        race['kelly_market_available'] = False
        for horse in race['horses']:
            horse.setdefault('value_edge_pct', None)
            horse.setdefault('market_implied_probability_pct', None)
            horse.setdefault('ladbrokes_fixed_win_price', None)
            horse['kelly_stake_pct'] = None

    edges, _diagnostics = compute_live_market_edges_for_meeting(meeting_id, db.session)
    if not edges:
        return set()

    priced_race_numbers = set()
    for race in results['races']:
        race_priced = False
        for horse in race['horses']:
            fields = edges.get(horse.get('horse_id'))
            if not fields:
                continue
            race_priced = True
            horse['value_edge_pct'] = fields['value_edge_pct']
            horse['market_implied_probability_pct'] = fields['market_implied_probability_pct']
            horse['ladbrokes_fixed_win_price'] = fields['market_price']
            horse['kelly_stake_pct'] = fields['kelly_stake_pct']
        if race_priced:
            race['kelly_market_available'] = True
            priced_race_numbers.add(race.get('race_number'))

    persist_live_market_edges(edges, db.session)
    return priced_race_numbers


def _apply_joint_kelly_stakes(race, meeting, track_name, date_str):
    """Attach (and persist) joint-Kelly stake recommendations for one race.

    The stake for a runner depends on the whole field — runners are mutually
    exclusive, so the allocation is solved across the race at once rather than
    bet by bet. It needs two things together, which is why it happens here: the
    model's fair win probability (already derived above from ml_score) and a
    live market price for a race that has not been run. The only source of the
    latter in this codebase is the Ladbrokes fixed-win feed, the same feed and
    the same staleness/closed-market gating the Best Bets scan uses.

    Sets race['kelly_market_available'] so the template can tell "the market
    says nothing here is a value bet" apart from "we could not price the race".
    This never touches the model's ranking — only the stake beside it.
    """
    from types import SimpleNamespace
    from ml_predict import compute_kelly_stakes_for_race, live_market_probabilities

    race['kelly_market_available'] = False
    for horse in race['horses']:
        horse['kelly_stake_pct'] = None

    if not (track_name and date_str and race['horses']):
        return

    race_info = match_race_info(track_name, date_str, race['race_number'])
    if not (race_info and race_info.get('uuid')):
        return

    runners = [
        SimpleNamespace(id=horse.get('horse_id'), horse_name=horse.get('horse_name'),
                        is_scratched=horse.get('is_scratched'))
        for horse in race['horses']
    ]
    market, market_state = _rank_active_ladbrokes_market(fetch_race_odds(race_info['uuid']), runners)
    if not market_state.get('available'):
        return
    race['kelly_market_available'] = True

    # This live market may show first starters the odds job has not saved yet.
    keep = ((1.0 - first_starters.share(market_state.get('unrated')))
            / (1.0 - race.get('unrated_share', 0.0)))

    stakes = compute_kelly_stakes_for_race([
        {
            'horse_id': horse.get('horse_id'),
            'win_probability': (horse.get('ml_fair_probability_pct') or 0.0) / 100.0 * keep,
            'odds': (market.get(horse.get('horse_id')) or {}).get('price'),
        }
        for horse in race['horses']
        if not horse.get('is_scratched') and horse.get('ml_fair_probability_pct')
    ])

    # Every priced runner is written, backed or not, so a stake left over from
    # an earlier price cannot linger on a horse the market has since shortened.
    priced = {
        horse['horse_id']: float(stakes.get(horse['horse_id'], 0.0))
        for horse in race['horses']
        if not horse.get('is_scratched') and horse.get('horse_id') in market
    }
    # The same price that sized the stake also settles the value edge, so both
    # are derived here rather than leaving the edge to be filled in client-side
    # from a second fetch that may never land. The market side of the edge is
    # the market's FAIR probability — Shin-corrected over the whole active
    # field when every runner is priced, raw 100/price otherwise — the same
    # reading compute_live_market_edges_for_meeting and the nightly
    # validation use (ml_predict.live_market_probabilities).
    active_horses = [horse for horse in race['horses'] if not horse.get('is_scratched')]
    market_list, _market_method = live_market_probabilities([
        _coerce_price((market.get(horse.get('horse_id')) or {}).get('price'))
        for horse in active_horses
    ] + [runner['price'] for runner in market_state.get('unrated', [])])
    market_pct_by_horse = {
        horse.get('horse_id'): (probability * 100.0 if probability is not None else None)
        for horse, probability in zip(active_horses, market_list)
    }
    edges = {}
    for horse in race['horses']:
        horse_id = horse.get('horse_id')
        if horse_id in priced:
            horse['kelly_stake_pct'] = priced[horse_id]
        price = _coerce_price((market.get(horse_id) or {}).get('price'))
        fair_pct = horse.get('ml_fair_probability_pct')
        if price is None or fair_pct is None or horse.get('is_scratched'):
            continue
        implied_pct = market_pct_by_horse.get(horse_id)
        if implied_pct is None:
            continue
        horse['ladbrokes_fixed_win_price'] = price
        horse['market_implied_probability_pct'] = round(implied_pct, 2)
        horse['value_edge_pct'] = round(float(fair_pct) - implied_pct, 2)
        edges[horse_id] = (horse['value_edge_pct'], float(fair_pct), price)

    if not priced and not edges:
        return
    captured_at = datetime.utcnow()
    for prediction in Prediction.query.filter(
        Prediction.horse_id.in_(set(priced) | set(edges))
    ).all():
        if prediction.horse_id in priced:
            prediction.kelly_stake_pct = priced[prediction.horse_id]
        edge = edges.get(prediction.horse_id)
        if edge:
            prediction.value_edge_pct, prediction.value_edge_ml_win_prob_pct, prediction.value_edge_price = edge
            prediction.value_edge_captured_at = captured_at


@app.route("/ml-meeting/<int:meeting_id>")
@login_required
def ml_view_meeting(meeting_id):
    """View a meeting ranked by ML scores."""
    from ml_predict import PROBABILITY_SOURCE_MODEL

    meeting = Meeting.query.get_or_404(meeting_id)
    results = get_meeting_results(meeting_id)
    track_name = _track_from_meeting(meeting)
    date_str = meeting.date.strftime('%Y-%m-%d') if meeting.date else None

    # Value edge and Kelly stake for the whole meeting, priced off the stored
    # live market. One query for the card, before the per-race loop, because
    # both numbers are per-runner but the market read is per-meeting.
    try:
        priced_race_numbers = _apply_stored_market_edges(results, meeting_id)
    except Exception as e:
        # Rolled back so an aborted transaction cannot poison the rest of the
        # render, and logged at error, not warning: an empty Edge/Kelly column
        # with a warning buried in the log is exactly how this went unnoticed.
        db.session.rollback()
        priced_race_numbers = set()
        logger.error("Stored-market pricing failed for meeting %s: %s", meeting_id, e, exc_info=True)

    # Re-sort horses within each race by ml_score (highest first) and build
    # ML-only assessed prices/probabilities for the ML meeting view.  These
    # fields intentionally do not reuse Analyzer assessed odds or win %.
    ml_calibration = latest_calibration('ml')
    for race in results['races']:
        race['horses'].sort(
            key=lambda h: (h.get('ml_score') or 0),
            reverse=True
        )

        ml_book = _derive_ml_race_book(
            race['horses'],
            lambda h: None if h.get('is_scratched') else h.get('ml_score'),
            probability_getter=lambda h: None if h.get('is_scratched') else h.get('ml_model_win_probability'),
        )
        # Shown price: the calibrated fair price when an ML calibration exists
        # and the race has the model's own probabilities. Otherwise the 110% book.
        ml_display = None
        if ml_calibration is not None and any(
            entry['probability_source'] == PROBABILITY_SOURCE_MODEL for entry in ml_book.values()
        ):
            from calibrate import ml_calibrated
            ml_display = ml_calibrated(
                [(ml_book.get(idx) or {}).get('ml_fair_probability') for idx in range(len(race['horses']))],
                ml_calibration,
            )

        for idx, horse in enumerate(race['horses']):
            horse['ml_assessed_odds'] = ''
            horse['ml_win_probability'] = ''
            horse['ml_fair_probability_pct'] = None

            book_entry = ml_book.get(idx)
            if not book_entry:
                continue

            calibrated = ml_display[idx] if ml_display else None
            if calibrated:
                horse['ml_win_probability'] = f"{calibrated * 100:.1f}%"
                horse['ml_assessed_odds'] = f"${1 / calibrated:.2f}"
            else:
                horse['ml_win_probability'] = f"{book_entry['ml_probability_110_pct']:.1f}%"
                horse['ml_assessed_odds'] = f"${book_entry['ml_assessed_odds']:.2f}"
            # First starters take their share of the field.
            horse['ml_assessed_odds'], horse['ml_win_probability'] = first_starters.shrink_shown(
                horse['ml_assessed_odds'], horse['ml_win_probability'], 1.0 - race.get('unrated_shown', 0.0))
            # Raw (non-overround) fair win probability, used client-side to
            # compute this horse's edge and Kelly stake against the live market
            # once Ladbrokes odds are polled in — kept separate from
            # ml_win_probability above, which is inflated by the 110% book for
            # odds display. Only the model's own stored probability is handed
            # over: a race scored before those were stored shows its legacy
            # book for display, but quotes no edge and no stake off it.
            if book_entry['probability_source'] == PROBABILITY_SOURCE_MODEL:
                horse['ml_fair_probability_pct'] = round(
                    book_entry['ml_fair_probability'] * (1.0 - race.get('unrated_share', 0.0)) * 100.0, 2)

        first_starters.place_in_order(
            race.get('unrated'), [h for h in race['horses'] if not h.get('is_scratched')],
            'ml_win_probability')
        first_starters.show_scores(
            race.get('unrated'), race['horses'], 'ml_win_probability', 'ml_score', 'ml_shown_score')

        # Only races the stored market could not price fall back to fetching a
        # bookmaker live inside the request — the slower, less reliable path
        # that used to be the only one.
        if race.get('race_number') not in priced_race_numbers:
            try:
                _apply_joint_kelly_stakes(race, meeting, track_name, date_str)
            except Exception as e:
                logger.warning("Joint Kelly staking failed for meeting %s race %s: %s",
                               meeting_id, race.get('race_number'), e)

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning("Could not persist Kelly stakes for meeting %s: %s", meeting_id, e)

    return render_template(
        "MLRaceMeetings.html",
        meeting=meeting,
        results=results,
    )


JURISDICTION_TRACKS = {
    'NSW_ACT': [
        'Randwick', 'Randwick-Kensington', 'Rosehill', 'Warwick Farm', 'Canterbury', 'Newcastle', 'Beaumont',
        'Gosford', 'Wyong', 'Kembla Grange', 'Illawarra Grange', 'Hawkesbury', 'Scone', 'Muswellbrook',
        'Dubbo', 'Wagga', 'Grafton', 'Coffs Harbour', 'Port Macquarie', 'Tamworth', 'Armidale', 'Bathurst',
        'Albury', 'Orange', 'Mudgee', 'Nowra', 'Queanbeyan', 'Taree', 'Canberra', 'Goulburn', 'Moruya',
        'Ballina', 'Sapphire Coast', 'Quirindi', 'Tuncurry', 'Gunnedah', 'Corowa', 'Cowra', 'Wellington',
        'Moree', 'Narromine', 'Gundagai', 'Murwillumbah', 'Canberra Acton', 'Lismore', 'Kempsey', 'Inverell',
        'Wagga Riverside', 'Warren', 'Gilgandra', 'Parkes', 'Coonamble', 'Walcha'
    ],
    'VIC': [
        'Flemington', 'Caulfield', 'Caulfield Heath', 'Sandown', 'Sandown-Lakeside', 'Sandown-Hillside',
        'Moonee Valley', 'Pakenham', 'Cranbourne', 'Geelong', 'Ballarat', 'Bendigo', 'Sale', 'Warrnambool',
        'Mornington', 'Seymour', 'Kilmore', 'Donald', 'Ararat', 'Stawell', 'Hamilton', 'Wangaratta',
        'Echuca', 'Moe', 'Colac', 'Terang', 'Werribee', 'Kyneton', 'Yarra Glen', 'Wodonga', 'Swan Hill',
        'Stony Creek', 'Horsham', 'Towong', 'Bairnsdale', 'Avoca', 'Ballarat Synthetic', 'Pakenham Synthetic',
        'Tatura', 'Benalla', 'Mildura', 'Warracknabeal', 'Casterton'
    ],
    'QLD': [
        'Eagle Farm', 'Doomben', 'Ipswich', 'Gold Coast', 'Gold Coast Poly', 'Sunshine Coast',
        'Sunshine Coast Poly', 'Toowoomba', 'Rockhampton', 'Mackay', 'Townsville', 'Cairns', 'Bundaberg',
        'Roma', 'Dalby', 'Emerald', 'Warwick', 'Gatton', 'Kilcoy', 'Thangool', 'Beaudesert', 'Longreach',
        'Mt Isa'
    ],
    'SA': [
        'Morphettville', 'Morphettville Parks', 'Murray Bridge', 'Murray Bridge GH', 'Gawler', 'Balaklava',
        'Port Lincoln', 'Clare', 'Mount Gambier', 'Mt Gambier', 'Strathalbyn', 'Naracoorte', 'Oakbank',
        'Port Augusta', 'Bordertown', 'Penola', 'Kingscote'
    ],
    'WA': [
        'Ascot', 'Belmont', 'Belmont Park', 'Pinjarra', 'Pinjarra Scarpside', 'Bunbury', 'Albany',
        'Kalgoorlie', 'Geraldton', 'Northam', 'Esperance', 'York', 'Rockingham', 'Narrogin', 'Port Hedland',
        'Mt Barker', 'Carnarvon'
    ],
    'TAS': ['Hobart', 'Launceston', 'Devonport', 'Devonport Synthetic'],
    'NT': ['Darwin', 'Fannie Bay', 'Alice Springs', 'Pioneer Park'],
    'HK_INTL': ['Sha Tin']
}

AUSTRALIAN_JURISDICTION_STATES = {'NSW_ACT', 'VIC', 'QLD', 'SA', 'WA', 'TAS', 'NT'}
JURISDICTION_RESULT_DEBUG_TERMS = ['finish', 'position', 'result', 'place', 'margin', 'settle', 'sp', 'price', 'official']
SCRATCHED_FINISH_POSITION = 0


JURISDICTION_PRICE_DEBUG_TERMS = ['sp', 'price', 'starting price', 'fixed odds', 'official price', 'win price']


def _find_jurisdiction_price_column(fieldnames):
    """Find the most likely current-race decimal SP/price column for ROI calculations."""
    preferred_candidates = [
        'official sp', 'official starting price', 'starting price', 'start price',
        'sp', 'official price', 'win price', 'fixed odds', 'fixed odds price', 'price'
    ]
    detected = _find_csv_column(
        fieldnames,
        candidates=preferred_candidates,
        excluded_terms=['form', 'last', 'previous', 'prev', 'place', 'show', 'lay']
    )
    if detected:
        return detected

    # Prefer official/current SP-like columns before broader price columns.
    priority_groups = [
        ['official', 'sp'],
        ['official', 'starting price'],
        ['starting price'],
        ['sp'],
        ['official price'],
        ['win price'],
        ['fixed odds'],
        ['price'],
    ]
    for terms in priority_groups:
        for field in fieldnames or []:
            if not field:
                continue
            lowered = field.lower().strip()
            if any(term in lowered for term in ['form', 'last', 'previous', 'prev', 'place', 'show', 'lay']):
                continue
            if all(term in lowered for term in terms):
                return field
    return None


def _parse_decimal_price(value):
    """Return a valid decimal win price, excluding blanks, scratches, zeroes and non-decimal prices."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None
        return price if price > 0 else None

    text = str(value).strip().lower()
    if not text:
        return None
    if text in {'scr', 'scratched', 'late scratching', 'late scratched', 'n/a', 'na', 'null', 'none', '-', '--'}:
        return None
    if '/' in text:
        # Fractional prices are not decimal SPs for this ROI calculation.
        return None

    cleaned = text.replace('$', '').replace(',', '')
    match = re.search(r'(?<![a-z])\d+(?:\.\d+)?(?![a-z])', cleaned)
    if not match:
        return None
    try:
        price = float(match.group(0))
    except ValueError:
        return None
    return price if price > 0 else None


def _add_jurisdiction_roi(bucket, price, finish_position):
    """Apply a flat $1 win stake ROI update when a valid decimal price exists."""
    if price is None:
        return
    bucket['sp_total'] += price
    bucket['total_staked'] += 1
    if finish_position == 1:
        bucket['total_return'] += price


def _normalise_track_name(track_name):
    """Normalise track labels from the raw meeting CSV without relying on meetings.track."""
    if track_name is None:
        return ''
    text = str(track_name).strip()
    text = re.sub(r'\s+', ' ', text)
    text = re.sub(r'\s*[-–—]\s*', '-', text)
    text = re.sub(r'\s*\([^)]*\)\s*$', '', text).strip()
    return text


def _track_lookup_key(track_name):
    return re.sub(r'[^a-z0-9]+', '', _normalise_track_name(track_name).lower())


# Enough of a meeting CSV to hold the header and first runner row.
CSV_HEAD_CHARS = 50000


def _build_track_to_state():
    track_to_state = {}
    for state, tracks in JURISDICTION_TRACKS.items():
        for track in tracks:
            track_to_state[_track_lookup_key(track)] = state
    return track_to_state


def _find_csv_column(fieldnames, candidates=None, required_terms=None, excluded_terms=None):
    """Find a column defensively by exact candidate names first, then term matching."""
    if not fieldnames:
        return None

    fields = [field for field in fieldnames if field]
    normalised = {re.sub(r'[^a-z0-9]+', '', field.lower()): field for field in fields}

    if candidates:
        for candidate in candidates:
            key = re.sub(r'[^a-z0-9]+', '', candidate.lower())
            if key in normalised:
                return normalised[key]

    # No terms to match on: an exact candidate was the only way to match.
    # (Without this, the loop below returned the first column, e.g. "horse name".)
    if not required_terms:
        return None

    required_terms = [term.lower() for term in (required_terms or [])]
    excluded_terms = [term.lower() for term in (excluded_terms or [])]
    for field in fields:
        lowered = field.lower()
        if all(term in lowered for term in required_terms) and not any(term in lowered for term in excluded_terms):
            return field
    return None


def _find_current_race_finish_column(fieldnames):
    """Find a current-race finish/result column while avoiding historical form fields."""
    exact_candidates = [
        'finish position', 'finishing position', 'today finish position', 'official finish',
        'official position', 'official result', 'result finish', 'result_finish', 'result position',
        'today result', 'result', 'finish', 'position', 'place', 'placing'
    ]
    detected = _find_csv_column(
        fieldnames,
        candidates=exact_candidates,
        excluded_terms=['form', 'last', 'previous', 'prev', 'margin', 'settle', 'sp', 'price']
    )
    if detected:
        return detected

    for field in fieldnames or []:
        if not field:
            continue
        lowered = field.lower().strip()
        if any(term in lowered for term in ['form', 'last', 'previous', 'prev', 'margin', 'settle', 'sp', 'price']):
            continue
        if (
            'finish' in lowered
            or lowered in {'position', 'result', 'place', 'placing'}
            or 'official result' in lowered
            or 'official finish' in lowered
            or 'official position' in lowered
            or 'result position' in lowered
            or 'result finish' in lowered
        ):
            return field
    return None


def _collect_csv_headers_with_terms(fieldnames, terms):
    matches = []
    seen = set()
    for field in fieldnames or []:
        if not field:
            continue
        lowered = field.lower()
        if any(term in lowered for term in terms) and field not in seen:
            matches.append(field)
            seen.add(field)
    return matches


def _is_repeated_csv_header_row(row, current_track_column=None, previous_track_column=None):
    def _value(column_name):
        if not column_name:
            return ''
        return str(row.get(column_name, '') or '').strip().lower()

    horse_name_value = row.get('horse name')
    if horse_name_value is None:
        horse_name_value = row.get('Horse Name')

    if _value('track') == 'track':
        return True
    if _value('form track') == 'form track':
        return True
    if str(horse_name_value or '').strip().lower() == 'horse name':
        return True

    current_track = _value(current_track_column)
    previous_track = _value(previous_track_column)
    if current_track in {'track', 'form track'}:
        return True
    if previous_track in {'track', 'form track'}:
        return True
    return False


def _parse_finish_position(value):
    """Return today's finish position as an int when the CSV has it, else None."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {'scr', 'scratched', 'late scratching', 'late scratched'}:
        return 0
    match = re.search(r'\d+', text)
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


@app.route("/api/data/jurisdiction-strength")
@login_required
def api_jurisdiction_strength():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    use_ml = request.args.get('source', '') == 'ml'

    try:
        from collections import Counter, defaultdict

        track_to_state = _build_track_to_state()
        def _jurisdiction_bucket():
            return {
                'interstate_runs': 0,
                'horses': set(),
                'result_runs': 0,
                'wins': 0,
                'places': 0,
                'destination_state_breakdown': Counter(),
                'sp_total': 0.0,
                'total_staked': 0,
                'total_return': 0.0
            }

        stats = defaultdict(_jurisdiction_bucket)
        matrix_stats = defaultdict(_jurisdiction_bucket)
        unmapped_tracks = Counter()
        meetings_processed = 0
        rows_processed = 0
        interstate_rows = 0
        previous_track_column = None
        finish_position_column = None
        price_column = None
        results_source = None
        result_related_headers = []
        result_related_header_set = set()
        sample_headers_without_previous_track = []
        meeting_column_map = {}

        # Only the header row is read below, so fetch just the start of each
        # CSV instead of every meeting's whole file.
        meetings_query = db.session.query(
            Meeting.id, func.left(Meeting.csv_data, CSV_HEAD_CHARS)
        ).filter(Meeting.csv_data.isnot(None))
        if use_ml:
            # Pick ML meetings by id first; DISTINCT over the CSV text itself is slow.
            ml_meeting_ids = _filter_ml_predictions(
                db.session.query(Race.meeting_id)
                .join(Horse, Horse.race_id == Race.id)
                .join(Prediction, Prediction.horse_id == Horse.id)
            ).distinct()
            meetings_query = meetings_query.filter(Meeting.id.in_(ml_meeting_ids))
        meetings = meetings_query.all()

        for meeting_id, csv_data in meetings:
            if not csv_data or not str(csv_data).strip():
                continue

            meetings_processed += 1
            try:
                reader = csv.DictReader(io.StringIO(csv_data))
            except Exception as exc:
                logger.warning(f"Jurisdiction strength CSV reader failed for meeting {meeting_id}: {exc}")
                continue

            headers = reader.fieldnames or []
            current_track_column = _find_csv_column(headers, candidates=['track'])
            meeting_previous_track_column = _find_csv_column(
                headers,
                candidates=[
                    'previous-run track', 'previous run track', 'previous track', 'prev track',
                    'last-start track', 'last start track', 'last run track', 'last race track',
                    'form track'
                ],
                required_terms=['track'],
                excluded_terms=['condition']
            )
            meeting_finish_column = _find_current_race_finish_column(headers)
            meeting_price_column = _find_jurisdiction_price_column(headers)
            for header in _collect_csv_headers_with_terms(headers, JURISDICTION_RESULT_DEBUG_TERMS):
                if header not in result_related_header_set:
                    result_related_headers.append(header)
                    result_related_header_set.add(header)

            if meeting_previous_track_column == current_track_column:
                meeting_previous_track_column = _find_csv_column(headers, candidates=['form track'])

            if meeting_previous_track_column and meeting_previous_track_column != current_track_column:
                previous_track_column = previous_track_column or meeting_previous_track_column
            elif len(sample_headers_without_previous_track) < 5:
                sample_headers_without_previous_track.append({'meeting_id': meeting_id, 'headers': headers})
                logger.debug(
                    "Jurisdiction strength could not find previous-run track column for meeting %s. Headers: %s",
                    meeting_id,
                    headers
                )

            if meeting_finish_column:
                finish_position_column = finish_position_column or meeting_finish_column
            if meeting_price_column:
                price_column = price_column or meeting_price_column

            if not current_track_column or not meeting_previous_track_column or meeting_previous_track_column == current_track_column:
                continue

            meeting_column_map[meeting_id] = {
                'current_track_column': current_track_column,
                'previous_track_column': meeting_previous_track_column,
                'finish_column': meeting_finish_column,
                'price_column': meeting_price_column
            }

        horse_rows = db.session.query(
            Meeting.id,
            Horse.horse_name,
            Horse.csv_data,
            Horse.is_scratched,
            Result.finish_position,
            Result.sp
        ).join(
            Race, Race.meeting_id == Meeting.id
        ).join(
            Horse, Horse.race_id == Race.id
        ).outerjoin(
            Result, Result.horse_id == Horse.id
        ).filter(
            Race.results_incomplete.isnot(True)
        ).all()

        for meeting_id, horse_name, horse_csv_data, is_scratched, recorded_finish_position, sp in horse_rows:
            column_map = meeting_column_map.get(meeting_id)
            if not column_map or is_scratched:
                continue

            row = horse_csv_data or {}
            current_track_column = column_map['current_track_column']
            meeting_previous_track_column = column_map['previous_track_column']
            meeting_finish_column = column_map['finish_column']
            meeting_price_column = column_map.get('price_column')

            if _is_repeated_csv_header_row(row, current_track_column, meeting_previous_track_column):
                continue
            if recorded_finish_position == SCRATCHED_FINISH_POSITION:
                # Some scratches are only recorded in Result, so keep this separate from Horse.is_scratched.
                continue

            rows_processed += 1
            current_track = _normalise_track_name(row.get(current_track_column, ''))
            previous_track = _normalise_track_name(row.get(meeting_previous_track_column, ''))
            horse_name = (horse_name or row.get('horse name') or row.get('Horse Name') or row.get('horse') or '').strip()

            raw_current_state = track_to_state.get(_track_lookup_key(current_track))
            raw_previous_state = track_to_state.get(_track_lookup_key(previous_track))

            if current_track and not raw_current_state:
                unmapped_tracks[current_track] += 1
            if previous_track and not raw_previous_state:
                unmapped_tracks[previous_track] += 1

            current_state = raw_current_state if raw_current_state in AUSTRALIAN_JURISDICTION_STATES else None
            previous_state = raw_previous_state if raw_previous_state in AUSTRALIAN_JURISDICTION_STATES else None

            if not current_state or not previous_state or current_state == previous_state:
                continue

            interstate_rows += 1
            bucket = stats[previous_state]
            matrix_bucket = matrix_stats[(previous_state, current_state)]
            bucket['interstate_runs'] += 1
            matrix_bucket['interstate_runs'] += 1
            if horse_name:
                bucket['horses'].add(horse_name.upper())
                matrix_bucket['horses'].add(horse_name.upper())
            bucket['destination_state_breakdown'][current_state] += 1

            finish_position = None
            if recorded_finish_position is not None:
                finish_position = recorded_finish_position
                results_source = results_source or 'results_table'
            elif meeting_finish_column:
                finish_position = _parse_finish_position(row.get(meeting_finish_column))
                if finish_position is not None:
                    results_source = results_source or 'csv'

            price = _parse_decimal_price(sp)
            if price is None and meeting_price_column:
                price = _parse_decimal_price(row.get(meeting_price_column))

            if finish_position is None:
                continue

            bucket['result_runs'] += 1
            matrix_bucket['result_runs'] += 1
            if finish_position == 1:
                bucket['wins'] += 1
                matrix_bucket['wins'] += 1
            if finish_position in {1, 2, 3}:
                bucket['places'] += 1
                matrix_bucket['places'] += 1

            _add_jurisdiction_roi(bucket, price, finish_position)
            _add_jurisdiction_roi(matrix_bucket, price, finish_position)

        def _roi_fields(values):
            total_staked = values['total_staked']
            total_return = values['total_return']
            profit_loss = total_return - total_staked
            return {
                'avg_sp': round((values['sp_total'] / total_staked), 2) if total_staked > 0 else None,
                'total_staked': total_staked,
                'total_return': round(total_return, 2),
                'profit_loss': round(profit_loss, 2),
                'roi_percentage': round((profit_loss / total_staked * 100), 1) if total_staked > 0 else None
            }

        has_results = any(values['result_runs'] > 0 for values in stats.values())
        result_rows = []
        for origin_state, values in stats.items():
            interstate_runs = values['interstate_runs']
            result_runs = values['result_runs']
            destinations = dict(values['destination_state_breakdown'])
            top_destination_state = None
            if values['destination_state_breakdown']:
                top_destination_state = values['destination_state_breakdown'].most_common(1)[0][0]

            result_rows.append({
                'origin_state': origin_state,
                'interstate_runs': interstate_runs,
                'unique_horses': len(values['horses']),
                'result_runs': result_runs if has_results else None,
                'wins': values['wins'] if result_runs else None,
                'win_percentage': round((values['wins'] / result_runs * 100), 1) if result_runs > 0 else None,
                'places': values['places'] if result_runs else None,
                'place_percentage': round((values['places'] / result_runs * 100), 1) if result_runs > 0 else None,
                'destination_state_breakdown': destinations,
                'top_destination_state': top_destination_state,
                'has_results': bool(result_runs),
                **_roi_fields(values)
            })

        result_rows.sort(key=lambda item: item['interstate_runs'], reverse=True)

        matrix_rows = []
        for (origin_state, destination_state), values in matrix_stats.items():
            result_runs = values['result_runs']
            matrix_rows.append({
                'origin_state': origin_state,
                'destination_state': destination_state,
                'interstate_runs': values['interstate_runs'],
                'unique_horses': len(values['horses']),
                'wins': values['wins'] if result_runs else None,
                'win_percentage': round((values['wins'] / result_runs * 100), 1) if result_runs > 0 else None,
                'places': values['places'] if result_runs else None,
                'place_percentage': round((values['places'] / result_runs * 100), 1) if result_runs > 0 else None,
                'result_runs': result_runs if has_results else None,
                'has_results': bool(result_runs),
                **_roi_fields(values)
            })
        matrix_rows.sort(key=lambda item: (item['interstate_runs'], item['win_percentage'] or 0), reverse=True)

        debug = {
            'meetings_processed': meetings_processed,
            'rows_processed': rows_processed,
            'interstate_rows': interstate_rows,
            'previous_track_column_detected': previous_track_column,
            'finish_position_column_detected': finish_position_column,
            'price_column_detected': price_column,
            'has_results': has_results,
            'results_source': results_source,
            'result_related_headers': result_related_headers,
            'sample_headers_without_previous_track': sample_headers_without_previous_track
        }

        return jsonify({
            'summary': result_rows,
            'jurisdictions': result_rows,
            'matrix': matrix_rows,
            'finish_column': finish_position_column,
            'price_column': price_column,
            'has_results': has_results,
            'results_source': results_source,
            'unmapped_tracks': [
                {'track': track, 'count': count}
                for track, count in unmapped_tracks.most_common()
            ],
            'debug': debug,
            'meta': debug
        })
    except Exception as exc:
        logger.exception("Jurisdiction strength API failed")
        return jsonify({
            'error': 'Failed to calculate jurisdiction strength',
            'details': str(exc)
        }), 500


@app.route("/api/data/state-performance")
@login_required
def api_state_performance():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    min_score_filter = request.args.get('min_score', type=float)
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    use_ml = request.args.get('source', '') == 'ml'

    try:
        from collections import defaultdict

        track_to_state = _build_track_to_state()
        stake = 10.0

        meeting_state_by_id = {}
        # Only the header and first row are read, so skip the rest of each CSV.
        meeting_rows = db.session.query(
            Meeting.id, Meeting.meeting_name, func.left(Meeting.csv_data, CSV_HEAD_CHARS)
        ).all()
        for meeting_id, meeting_name, csv_data in meeting_rows:
            state = None
            if csv_data and str(csv_data).strip():
                try:
                    reader = csv.DictReader(io.StringIO(csv_data))
                    headers = reader.fieldnames or []
                    track_column = _find_csv_column(headers, candidates=['track'])
                    if track_column:
                        first_row = next(reader, None)
                        if first_row:
                            csv_track = _normalise_track_name(first_row.get(track_column, ''))
                            state = track_to_state.get(_track_lookup_key(csv_track))
                except Exception:
                    state = None

            if state not in AUSTRALIAN_JURISDICTION_STATES:
                fallback_track = meeting_name.split('_')[1] if meeting_name and '_' in meeting_name else (meeting_name or '')
                state = track_to_state.get(_track_lookup_key(_normalise_track_name(fallback_track)))

            if state in AUSTRALIAN_JURISDICTION_STATES:
                meeting_state_by_id[meeting_id] = state

        q = db.session.query(
            Meeting.id,
            Race.race_number,
            Prediction.score,
            Prediction.ml_score,
            Result.finish_position,
            Result.sp
        ).join(
            Race, Race.meeting_id == Meeting.id
        ).join(
            Horse, Horse.race_id == Race.id
        ).join(
            Prediction, Prediction.horse_id == Horse.id
        ).join(
            Result, Result.horse_id == Horse.id
        ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

        if use_ml:
            q = _filter_ml_predictions(q)
        if track_filter:
            q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
        if date_from:
            q = q.filter(Meeting.uploaded_at >= date_from)
        if date_to:
            q = q.filter(Meeting.uploaded_at <= date_to)

        q = q.order_by(Meeting.uploaded_at.desc(), Race.id.desc())
        rows = q.all()

        races = defaultdict(list)
        race_keys_ordered = []
        for meeting_id, race_num, score, ml_score, finish_pos, sp in rows:
            key = (meeting_id, race_num)
            if key not in races:
                race_keys_ordered.append(key)
            races[key].append({'score': score, 'ml_score': ml_score or 0, 'finish_pos': finish_pos, 'sp': sp or 0})

        if limit_param != 'all':
            limit = int(limit_param) if str(limit_param).isdigit() else 200
            race_keys_ordered = race_keys_ordered[:limit]

        state_stats = defaultdict(lambda: {'races': 0, 'wins': 0, 'staked': 0.0, 'returns': 0.0})
        sort_key = 'ml_score' if use_ml else 'score'

        for key in race_keys_ordered:
            horses = races[key]
            top = max(horses, key=lambda x: x[sort_key])
            if min_score_filter and top[sort_key] < min_score_filter:
                continue

            state = meeting_state_by_id.get(key[0])
            if not state:
                continue

            bucket = state_stats[state]
            bucket['races'] += 1
            bucket['staked'] += stake

            if top['finish_pos'] == 1:
                bucket['wins'] += 1
                if top['sp'] and top['sp'] > 0:
                    bucket['returns'] += float(top['sp']) * stake

        result_rows = []
        for state, values in state_stats.items():
            races_count = values['races']
            staked = values['staked']
            returns = values['returns']
            profit_loss = returns - staked
            result_rows.append({
                'state': state,
                'races': races_count,
                'wins': values['wins'],
                'strike_rate': round((values['wins'] / races_count * 100), 1) if races_count > 0 else 0.0,
                'staked': round(staked, 2),
                'returns': round(returns, 2),
                'profit_loss': round(profit_loss, 2),
                'roi': round((profit_loss / staked * 100), 1) if staked > 0 else 0.0
            })

        result_rows.sort(key=lambda item: item['roi'], reverse=True)
        return jsonify({'states': result_rows})
    except Exception as exc:
        logger.exception("State performance API failed")
        return jsonify({'error': 'Failed to calculate state performance', 'details': str(exc)}), 500


@app.route("/api/data/score-analysis")
@login_required
def api_score_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    min_score_filter = request.args.get('min_score', type=float)
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    use_ml = request.args.get('source', '') == 'ml'

    from collections import defaultdict

    q = db.session.query(
        Meeting.id,
        Race.race_number,
        Prediction.score,
        Prediction.ml_score,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if use_ml:
        q = _filter_ml_predictions(q)
    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        q = _filter_ml_predictions(q)

    q = q.order_by(Meeting.uploaded_at.desc(), Race.id.desc())
    rows = q.all()

    races = defaultdict(list)
    race_keys_ordered = []
    for meeting_id, race_num, score, ml_score, finish_pos, sp in rows:
        key = (meeting_id, race_num)
        if key not in races:
            race_keys_ordered.append(key)
        races[key].append({'score': score, 'ml_score': ml_score or 0, 'finish_pos': finish_pos, 'sp': sp or 0})

    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_keys_ordered = race_keys_ordered[:limit]

    stake = 10.0
    score_tiers = {t: {'races': 0, 'wins': 0, 'profit': 0} for t in
                   ['90-100','80-89','70-79','60-69','50-59','40-49','30-39','20-29','0-19']}
    score_gaps  = {g: {'races': 0, 'wins': 0, 'profit': 0} for g in
                   ['50+','40-49','30-39','20-29','10-19','<10']}

    sort_key = 'ml_score' if use_ml else 'score'
    for key in race_keys_ordered:
        horses = sorted(races[key], key=lambda x: x[sort_key], reverse=True)
        if not horses:
            continue
        top = horses[0]
        if min_score_filter and top[sort_key] < min_score_filter:
            continue

        s = top[sort_key]
        gap = s - (horses[1][sort_key] if len(horses) > 1 else 0)
        won = top['finish_pos'] == 1
        profit = (top['sp'] * stake - stake) if won else -stake

        tier = ('90-100' if s >= 90 else '80-89' if s >= 80 else '70-79' if s >= 70 else
                '60-69' if s >= 60 else '50-59' if s >= 50 else '40-49' if s >= 40 else
                '30-39' if s >= 30 else '20-29' if s >= 20 else '0-19')
        gap_bucket = ('50+' if gap >= 50 else '40-49' if gap >= 40 else '30-39' if gap >= 30 else
                      '20-29' if gap >= 20 else '10-19' if gap >= 10 else '<10')

        score_tiers[tier]['races'] += 1
        score_gaps[gap_bucket]['races'] += 1
        if won:
            score_tiers[tier]['wins'] += 1
            score_gaps[gap_bucket]['wins'] += 1
        score_tiers[tier]['profit'] += profit
        score_gaps[gap_bucket]['profit'] += profit

    for d in list(score_tiers.values()) + list(score_gaps.values()):
        d['strike_rate'] = (d['wins'] / d['races'] * 100) if d['races'] else 0
        d['roi'] = (d['profit'] / (d['races'] * stake) * 100) if d['races'] else 0

    return jsonify({'score_tiers': score_tiers, 'score_gaps': score_gaps})
    
def extract_sectional_history(notes):
    
    import re
    
    result = {}
    
    if not notes:
        return result
    
    # Unescape literal \n if stored that way in DB
    notes = notes.replace('\\n', '\n')
    
    # Extract HISTORY_ADJ array
    adj_match = re.search(r'HISTORY_ADJ:\s*\[([\d.,\s]+)\]', notes)
    if adj_match:
        result['history_adjusted'] = [float(x.strip()) for x in adj_match.group(1).split(',')]
    
    # Extract HISTORY_RAW array
    raw_match = re.search(r'HISTORY_RAW:\s*\[([\d.,\s]+)\]', notes)
    if raw_match:
        result['history_raw'] = [float(x.strip()) for x in raw_match.group(1).split(',')]
    
    # Extract best recent info: "best of last 5 (z=-0.54)" then "33.77s → 33.02s"
    best_match = re.search(r'best of last (\d+) \(z=([-\d.]+)\)\s+└─\s+([\d.]+)s\s*→\s*([\d.]+)s', notes)
    if best_match:
        result['best_recent'] = {
            'from_last': int(best_match.group(1)),
            'zscore': float(best_match.group(2)),
            'raw_time': float(best_match.group(3)),
            'adjusted_time': float(best_match.group(4))
        }
    
    # Extract weighted avg: "weighted avg (z=0.86, 3 runs)"
    wavg_match = re.search(r'weighted avg \(z=([-\d.]+),\s*(\d+)\s*runs?\)', notes)
    if wavg_match:
        result['weighted_avg'] = {
            'zscore': float(wavg_match.group(1)),
            'run_count': int(wavg_match.group(2))
        }
    
    # Extract consistency: "consistency - good (SD=0.44s)"
    cons_match = re.search(r'consistency - (\w+) \(SD=([\d.]+)s\)', notes)
    if cons_match:
        result['consistency'] = {
            'rating': cons_match.group(1),
            'std_dev': float(cons_match.group(2))
        }
    
    return result

@app.route("/api/meeting/<int:meeting_id>/sectionals")
@login_required
def get_meeting_sectionals(meeting_id):
    """
    Returns sectional times for each horse's last runs.
    Now includes PFAI API sectionals when available.
    """
    try:
        meeting = Meeting.query.get_or_404(meeting_id)
        races = Race.query.filter_by(meeting_id=meeting_id).all()
        
        if not races:
            return jsonify({}), 200
        
        races_data = {}
        
        for race in races:
            race_key = f"race_{race.race_number}"
            
            if race_key not in races_data:
                races_data[race_key] = []
            
            horses = Horse.query.filter_by(race_id=race.id).all()
            
            for horse in horses:
                prediction = Prediction.query.filter_by(horse_id=horse.id).first()
                
                if not prediction:
                    continue
                
                # Extract historical sectional times from notes
                sectional_data = extract_sectional_history(prediction.notes)
                
                # ✨ NEW: Add PFAI sectionals from race.sectionals_json if available
                pfai_sectionals = None
                if race.sectionals_json:
                    try:
                        sectionals_payload = json.loads(race.sectionals_json) if isinstance(race.sectionals_json, str) else race.sectionals_json
                        payload_runners = sectionals_payload.get('payLoad', []) if sectionals_payload else []

                        def _first_present(source, keys):
                            for key in keys:
                                if key in source and source.get(key) not in (None, ''):
                                    return source.get(key)
                            return None

                        def _as_positive_int(value):
                            try:
                                if value in (None, ''):
                                    return None
                                parsed = int(float(value))
                                return parsed if parsed > 0 else None
                            except (TypeError, ValueError):
                                return None

                        if payload_runners:
                            horse_key = horse.horse_name.strip().lower()
                            runner_match = None
                            for runner in payload_runners:
                                runner_name = (runner.get('runnerName', '') or runner.get('name', '')).strip().lower()
                                if runner_name == horse_key:
                                    runner_match = runner
                                    break

                            if runner_match:
                                last200_rank = _as_positive_int(_first_present(runner_match, ['last200TimeRank', 'rank_200m', 'rank_200', 'pfai_200m_rank', 'sectional_200_rank']))
                                last400_rank = _as_positive_int(_first_present(runner_match, ['last400TimeRank', 'rank_400m', 'rank_400', 'pfai_400m_rank', 'sectional_400_rank']))
                                last600_rank = _as_positive_int(_first_present(runner_match, ['last600TimeRank', 'rank_600m', 'rank_600', 'pfai_600m_rank', 'last_600_rank', 'sectional_600_rank']))

                                pfai_sectionals = {
                                    'last200_price': _first_present(runner_match, ['last200TimePrice', 'last200AdjustedTime', 'adjustedLast200']),
                                    'last200_rank': last200_rank,
                                    'last400_price': _first_present(runner_match, ['last400TimePrice', 'last400AdjustedTime', 'adjustedLast400']),
                                    'last400_rank': last400_rank,
                                    'last600_price': _first_present(runner_match, ['last600TimePrice', 'last600AdjustedTime', 'adjustedLast600']),
                                    'last600_rank': last600_rank
                                }

                                if pfai_sectionals['last600_price'] not in (None, '') and not pfai_sectionals['last600_rank']:
                                    comparable = []
                                    for runner in payload_runners:
                                        value = _first_present(runner, ['last600TimePrice', 'last600AdjustedTime', 'adjustedLast600'])
                                        try:
                                            if value not in (None, ''):
                                                comparable.append(float(value))
                                        except (TypeError, ValueError):
                                            continue

                                    target_time = None
                                    try:
                                        target_time = float(pfai_sectionals['last600_price'])
                                    except (TypeError, ValueError):
                                        target_time = None

                                    if target_time is not None and comparable:
                                        unique_sorted = sorted(set(comparable))
                                        pfai_sectionals['last600_rank'] = unique_sorted.index(target_time) + 1 if target_time in unique_sorted else None
                    except Exception as e:
                        print(f"Error parsing PFAI sectionals: {e}")
                
                horse_data = {
                    'horse_name': horse.horse_name,
                    'score': prediction.score,
                    'best_recent': sectional_data.get('best_recent'),
                    'weighted_avg': sectional_data.get('weighted_avg'),
                    'consistency': sectional_data.get('consistency'),
                    'history_adjusted': sectional_data.get('history_adjusted', []),
                    'history_raw': sectional_data.get('history_raw', []),
                    'pfai_sectionals': pfai_sectionals,  # ✨ NEW
                    'has_data': len(sectional_data.get('history_adjusted', [])) > 0 or pfai_sectionals is not None
                }
                
                races_data[race_key].append(horse_data)
        
        for race_key in races_data:
            races_data[race_key].sort(key=lambda x: x['score'], reverse=True)
        
        return jsonify(races_data)
    
    except Exception as e:
        print(f"Error in get_meeting_sectionals: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    
@app.route("/api/data/component-analysis")
@login_required
def api_component_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    row = db.session.execute(text("""
        SELECT payload, computed_at FROM component_analysis_cache
        ORDER BY computed_at DESC LIMIT 1
    """)).fetchone()

    empty = {
        'components': [], 'race_relative': [], 'winner_gap': [],
        'winner_gap_meta': {}, 'stacking': {}, 'scoring_audit': [],
        'raw_factors': [], 'raw_meta': {}, 'tp_notes': [], 'tp_raw': [],
        'last_updated': None,
    }
    if not row:
        return jsonify(empty)

    payload = row[0]
    if isinstance(payload, str):
        payload = json.loads(payload)

    # The ML Data page asks for source=ml: serve the nightly ML-ranked version,
    # never the analyzer one. Until the first nightly run that builds it,
    # return the empty shape rather than the wrong numbers.
    use_ml = request.args.get('source', '') == 'ml'
    if use_ml:
        ml_payload = payload.get('ml_source')
        if not ml_payload:
            return jsonify({**empty, 'pending': True})
        payload = ml_payload
    else:
        payload.pop('ml_source', None)

    payload['last_updated'] = row[1].isoformat() if row[1] else None
    return jsonify(payload)

@app.route("/api/data/review-angles")
@login_required
def api_review_angles():
    """Win and place record of the review angles (review_list.ANGLES).

    source=ml (the ML Data page) uses the ML top pick and only races the ML
    model scored before the jump.
    """
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403
    import review_list

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    use_ml = request.args.get('source', '') == 'ml'
    try:
        q = db.session.query(Race.id, Meeting.uploaded_at).join(
            Meeting, Race.meeting_id == Meeting.id
        ).join(Horse, Horse.race_id == Race.id
        ).join(Result, Result.horse_id == Horse.id
        ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))
        if track_filter:
            q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
        if date_from:
            q = q.filter(Meeting.uploaded_at >= date_from)
        if date_to:
            q = q.filter(Meeting.uploaded_at <= date_to)
        if use_ml:
            q = _join_ml_predictions_for_race_ids(q)
        q = q.distinct().order_by(Meeting.uploaded_at.desc(), Race.id.desc())
        if limit_param != 'all':
            q = q.limit(int(limit_param) if str(limit_param).isdigit() else 200)
        race_ids = [r[0] for r in q.all()]
        return jsonify(review_list.history(db.session, race_ids, source='ml' if use_ml else 'analyzer'))
    except Exception as e:
        db.session.rollback()
        logger.error("Review angles error: %s", e, exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500


@app.route("/api/data/people-form")
@login_required
def api_people_form():
    """Jockeys, trainers and pairs in form over the last N days (people_form.form)."""
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403
    import people_form
    try:
        return jsonify(people_form.form(db.session, days=request.args.get('days', default=30, type=int)))
    except Exception as e:
        db.session.rollback()
        logger.error("People form error: %s", e, exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500


@app.route("/api/data/external-factors")
@login_required
def api_external_factors():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    from collections import defaultdict

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    stake        = 10.0
    use_ml = request.args.get('source', '') == 'ml'

    # ── Lean race ID query ────────────────────────────────────────────
    race_id_q = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(Horse, Horse.race_id == Race.id
    ).join(Result, Result.horse_id == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        race_id_q = race_id_q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_q = race_id_q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_q = race_id_q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_q = _join_ml_predictions_for_race_ids(race_id_q)

    all_ids = race_id_q.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        race_ids = [r[0] for r in all_ids]
    else:
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_ids = [r[0] for r in all_ids[:limit]]

    if not race_ids:
        return jsonify({
            'jockeys_reliable': {}, 'jockeys_limited': {},
            'trainers_reliable': {}, 'trainers_limited': {},
            'sires_reliable': {}, 'dams_reliable': {},
            'barriers': {}, 'distances': {}, 'tracks': {},
            'track_conditions': {}, 'class_performance': {},
            'class_drops': {}
        })

    # ── Single lean query — columns only, no full ORM objects ────────
    rows = db.session.query(
        Meeting.meeting_name,
        Race.id,
        Race.race_number,
        Race.distance,
        Race.race_class,
        Race.track_condition,
        Horse.id,
        Horse.jockey,
        Horse.trainer,
        Horse.csv_data,
        Prediction.score,
        Prediction.notes,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(race_ids)
    )
    if use_ml:
        rows = _filter_ml_predictions(rows)
    rows = rows.all()

    # ── Group into races for top-pick analysis ────────────────────────
    races_map = defaultdict(list)
    for row in rows:
        key = (row[0], row[2])  # meeting_name, race_number
        races_map[key].append(row)

    # ── Accumulators ──────────────────────────────────────────────────
    jockeys   = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    trainers  = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    sires     = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    dams      = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})

    barriers = {
        '1-3': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        '4-6': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        '7-9': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        '10+': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
    }
    distances = {
        'Sprint (≤1200m)':   {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Short (1300-1500m)':{'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Mile (1550-1700m)': {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Middle (1800-2200m)':{'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Staying (2400m+)':  {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
    }
    tracks           = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    track_conditions = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    class_perf       = defaultdict(lambda: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0})

    # Class drops — all horses
    class_drop_buckets = {b: {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0} for b in [
        '100+','90-99','80-89','70-79','60-69','50-59','40-49','30-39',
        '20-29','10-19','0-9','Same Class','Rise 0-9','Rise 10-19','Rise 20-29','Rise 30+'
    ]}

    import re as _re

    # ── Single pass over all rows ─────────────────────────────────────
    for row in rows:
        meeting_name, race_id, race_num, distance, race_class, track_cond, \
        horse_id, jockey, trainer, csv_data, score, notes, finish_pos, sp = row

        won    = finish_pos == 1
        placed = finish_pos in (1, 2, 3)
        sp     = sp or 0
        profit = (sp * stake - stake) if won else -stake
        csv    = csv_data or {}

        # Jockey — all horses
        j = (jockey or '').strip()
        if j:
            jockeys[j]['runs']   += 1
            jockeys[j]['wins']   += 1 if won else 0
            jockeys[j]['places'] += 1 if placed else 0
            jockeys[j]['profit'] += profit

        # Trainer — all horses
        t = (trainer or '').strip()
        if t:
            trainers[t]['runs']   += 1
            trainers[t]['wins']   += 1 if won else 0
            trainers[t]['places'] += 1 if placed else 0
            trainers[t]['profit'] += profit

        # Sire — all horses
        sire = csv.get('horse sire', '').strip()
        if sire:
            sires[sire]['runs']   += 1
            sires[sire]['wins']   += 1 if won else 0
            sires[sire]['places'] += 1 if placed else 0
            sires[sire]['profit'] += profit

        # Dam — all horses
        dam = csv.get('horse dam', '').strip()
        if dam:
            dams[dam]['runs']   += 1
            dams[dam]['wins']   += 1 if won else 0
            dams[dam]['places'] += 1 if placed else 0
            dams[dam]['profit'] += profit

        # Class drops — all horses
        notes_str = notes or ''
        cd_bucket = None
        if 'Stepping DOWN' in notes_str or 'Stepping UP' in notes_str:
            m = _re.search(r'Stepping (DOWN|UP) ([\d.]+) class points', notes_str)
            if m:
                direction = m.group(1)
                pts = float(m.group(2))
                if direction == 'DOWN':
                    if pts >= 100: cd_bucket = '100+'
                    elif pts >= 90: cd_bucket = '90-99'
                    elif pts >= 80: cd_bucket = '80-89'
                    elif pts >= 70: cd_bucket = '70-79'
                    elif pts >= 60: cd_bucket = '60-69'
                    elif pts >= 50: cd_bucket = '50-59'
                    elif pts >= 40: cd_bucket = '40-49'
                    elif pts >= 30: cd_bucket = '30-39'
                    elif pts >= 20: cd_bucket = '20-29'
                    elif pts >= 10: cd_bucket = '10-19'
                    else: cd_bucket = '0-9'
                else:
                    if pts >= 30: cd_bucket = 'Rise 30+'
                    elif pts >= 20: cd_bucket = 'Rise 20-29'
                    elif pts >= 10: cd_bucket = 'Rise 10-19'
                    else: cd_bucket = 'Rise 0-9'
        else:
            cd_bucket = 'Same Class'

        if cd_bucket:
            class_drop_buckets[cd_bucket]['runs']   += 1
            class_drop_buckets[cd_bucket]['wins']   += 1 if won else 0
            class_drop_buckets[cd_bucket]['places'] += 1 if placed else 0
            class_drop_buckets[cd_bucket]['profit'] += profit

    # ── Top-pick only pass for barriers/distances/tracks/conditions/class ──
    for key, horse_list in races_map.items():
        if not horse_list:
            continue

        meeting_name = key[0]
        top = max(horse_list, key=lambda x: x[10] or 0)  # x[10] = score

        meeting_name, race_id, race_num, distance, race_class, track_cond, \
        horse_id, jockey, trainer, csv_data, score, notes, finish_pos, sp = top

        won    = finish_pos == 1
        placed = finish_pos in (1, 2, 3)
        sp     = sp or 0
        profit = (sp * stake - stake) if won else -stake
        csv    = csv_data or {}

        # Barrier
        try:
            b = int(str(csv.get('horse barrier', 0) or 0).strip())
            if b >= 1:
                bucket = '1-3' if b <= 3 else '4-6' if b <= 6 else '7-9' if b <= 9 else '10+'
                barriers[bucket]['runs']   += 1
                barriers[bucket]['wins']   += 1 if won else 0
                barriers[bucket]['places'] += 1 if placed else 0
                barriers[bucket]['profit'] += profit
        except (ValueError, TypeError):
            pass

        # Distance
        try:
            dist = int(str(csv.get('distance', 0) or 0).replace('m', '').strip())
            if dist > 0:
                if dist <= 1200:   db_ = 'Sprint (≤1200m)'
                elif dist <= 1500: db_ = 'Short (1300-1500m)'
                elif dist <= 1700: db_ = 'Mile (1550-1700m)'
                elif dist <= 2200: db_ = 'Middle (1800-2200m)'
                else:              db_ = 'Staying (2400m+)'
                distances[db_]['runs']   += 1
                distances[db_]['wins']   += 1 if won else 0
                distances[db_]['places'] += 1 if placed else 0
                distances[db_]['profit'] += profit
        except (ValueError, TypeError):
            pass

        # Track condition
        cond = (track_cond or 'Unknown').strip()
        track_conditions[cond]['runs']   += 1
        track_conditions[cond]['wins']   += 1 if won else 0
        track_conditions[cond]['places'] += 1 if placed else 0
        track_conditions[cond]['profit'] += profit

        # Track name
        track = meeting_name.split('_')[1] if '_' in meeting_name else meeting_name
        if track:
            tracks[track]['runs']   += 1
            tracks[track]['wins']   += 1 if won else 0
            tracks[track]['places'] += 1 if placed else 0
            tracks[track]['profit'] += profit

        # Race class
        rc = (race_class or 'Unknown').strip()
        class_perf[rc]['runs']   += 1
        class_perf[rc]['wins']   += 1 if won else 0
        class_perf[rc]['places'] += 1 if placed else 0
        class_perf[rc]['profit'] += profit

    # ── Calculate rates ───────────────────────────────────────────────
    def calc(d):
        for v in d.values():
            n = v['runs']
            v['strike_rate'] = round(v['wins'] / n * 100, 1) if n else 0
            v['place_rate']  = round(v['places'] / n * 100, 1) if n else 0
            v['roi']         = round(v['profit'] / (n * stake) * 100, 1) if n else 0
        return d

    calc(jockeys); calc(trainers); calc(sires); calc(dams)
    calc(barriers); calc(distances); calc(tracks)
    calc(track_conditions); calc(class_perf)

    for v in class_drop_buckets.values():
        n = v['runs']
        v['strike_rate'] = round(v['wins'] / n * 100, 1) if n else 0
        v['place_rate']  = round(v['places'] / n * 100, 1) if n else 0
        v['roi']         = round(v['profit'] / (n * stake) * 100, 1) if n else 0

    # ── Filter to 100+ runs only, sort by ROI ─────────────────────────
    def filter_sort(d, min_runs=100):
        return dict(sorted(
            {k: v for k, v in d.items() if v['runs'] >= min_runs}.items(),
            key=lambda x: x[1]['roi'], reverse=True
        ))

    # Tracks need 2+ races not 100+
    tracks_filtered = dict(sorted(
        {k: v for k, v in tracks.items() if v['runs'] >= 2}.items(),
        key=lambda x: x[1]['strike_rate'], reverse=True
    ))

    class_perf_filtered = {k: v for k, v in class_perf.items() if v['runs'] >= 2}
    class_drops_filtered = {k: v for k, v in class_drop_buckets.items() if v['runs'] > 0}

    db.session.expunge_all()
    db.session.remove()
    import gc; gc.collect()

    return jsonify({
        'jockeys_reliable':  filter_sort(jockeys),
        'jockeys_limited':   {},
        'trainers_reliable': filter_sort(trainers),
        'trainers_limited':  {},
        'sires_reliable':    filter_sort(sires),
        'dams_reliable':     filter_sort(dams),
        'barriers':          barriers,
        'distances':         distances,
        'tracks':            tracks_filtered,
        'track_conditions':  dict(sorted(track_conditions.items(), key=lambda x: x[1]['roi'], reverse=True)),
        'class_performance': class_perf_filtered,
        'class_drops':       class_drops_filtered,
    })



def _log_staking_response_metrics(analysis, endpoint_name):
    """Log replay-derived stake summary metrics immediately before JSON responses."""
    for strategy in analysis.get('strategies', []):
        stake_history = strategy.get('stake_history') or []
        stakes = [float(row.get('stake') or 0.0) for row in stake_history]
        expected_largest = round(max(stakes) if stakes else 0.0, 2)
        expected_average = round((sum(stakes) / len(stakes)) if stakes else 0.0, 2)
        expected_total = round(sum(stakes), 2)
        actual_largest = round(float(strategy.get('largest_individual_stake') or 0.0), 2)
        actual_average = round(float(strategy.get('average_stake') or 0.0), 2)
        actual_total = round(float(strategy.get('total_staked') or 0.0), 2)
        logger.info(
            "%s staking metrics key=%s largest_stake=%s average_stake=%s total_staked=%s stake_history_largest=%s stake_history_average=%s stake_history_total=%s",
            endpoint_name,
            strategy.get('key'),
            actual_largest,
            actual_average,
            actual_total,
            expected_largest,
            expected_average,
            expected_total,
        )
        if (actual_largest, actual_average, actual_total) != (expected_largest, expected_average, expected_total):
            raise ValueError(f"Staking response metrics diverged from replay stake_history for {strategy.get('key')}")

@app.route("/api/data/staking-strategy-analysis")
@login_required
def api_analyzer_staking_strategy_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403
    selections = _build_analyzer_staking_selections(
        track_filter=request.args.get('track', ''),
        min_score_filter=request.args.get('min_score', type=float),
        date_from=request.args.get('date_from', ''),
        date_to=request.args.get('date_to', ''),
        limit_param=request.args.get('limit', 'all'),
    )
    bankroll = request.args.get('bankroll', default=10000.0, type=float)
    analysis = replay_staking_strategies(selections, bankroll, probability_source='Analyzer assessed win probability', probability_source_field='predictions.win_probability', probability_input='Fair probability normalised from Analyzer 110% market.')
    _log_staking_response_metrics(analysis, 'api/data/staking-strategy-analysis')
    return jsonify(analysis)


@app.route("/api/exotics-report")
@login_required
def api_exotics_report():
    """Exotics (Quinella, Exacta, Trifecta, First Four, Quaddies) on ML or analyzer picks."""
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403
    field = {'ml': 'ml', 'analyzer': 'score'}.get(request.args.get('ranking', 'ml'))
    if not field:
        return jsonify({'error': 'ranking must be ml or analyzer'}), 400
    try:
        import exotics_report
        return jsonify(exotics_report.cached_report(db.engine, field))
    except Exception as e:
        db.session.rollback()
        logger.warning("Exotics report failed: %s", e, exc_info=True)
        return jsonify({'error': 'Could not work out the exotics report'}), 500


@app.route("/api/ml-data/staking-strategy-analysis")
@login_required
def api_ml_staking_strategy_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403
    selections, probability_source_field, source_counts = _build_ml_staking_selections(
        track_filter=request.args.get('track', ''),
        date_from=request.args.get('date_from', ''),
        date_to=request.args.get('date_to', ''),
        limit_param=request.args.get('limit', '200'),
    )
    bankroll = request.args.get('bankroll', default=10000.0, type=float)
    analysis = replay_staking_strategies(selections, bankroll, probability_source='ML calibrated assessed win probability', probability_source_field=probability_source_field)
    analysis['settings']['probability_source_counts'] = source_counts
    _log_staking_response_metrics(analysis, 'api/ml-data/staking-strategy-analysis')
    return jsonify(analysis)

@app.route("/api/data/probability-calibration")
@login_required
def api_probability_calibration():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    use_ml = request.args.get('source', '') == 'ml'

    from collections import defaultdict

    q = db.session.query(
        Meeting.id,
        Race.race_number,
        Prediction.win_probability,
        Prediction.ml_score,
        Prediction.ml_win_probability,
        Result.finish_position
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if not use_ml:
        q = q.filter(
            Prediction.win_probability.isnot(None),
            Prediction.win_probability != ''
        )

    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        q = _filter_ml_predictions(q)

    q = q.order_by(Meeting.uploaded_at.desc(), Race.id.desc())
    rows = q.all()

    races = defaultdict(list)
    race_keys_ordered = []
    for meeting_id, race_num, win_prob, ml_score, ml_win_probability, finish_pos in rows:
        key = (meeting_id, race_num)
        if key not in races:
            race_keys_ordered.append(key)
        races[key].append({
            'win_prob': win_prob, 'ml_score': ml_score,
            'ml_win_probability': ml_win_probability, 'finish_pos': finish_pos,
        })

    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        allowed = set(race_keys_ordered[:limit])
    else:
        allowed = set(race_keys_ordered)

    bucket_defs = [
        ('50%+',   50, 100),
        ('40-50%', 40, 50),
        ('30-40%', 30, 40),
        ('20-30%', 20, 30),
        ('15-20%', 15, 20),
        ('10-15%', 10, 15),
        ('5-10%',  5,  10),
        ('<5%',    0,  5),
    ]
    buckets = {label: {'label': label, 'min': mn, 'max': mx, 'horses': 0, 'wins': 0}
               for label, mn, mx in bucket_defs}

    total_horses = 0
    skipped = 0

    for key, horse_list in races.items():
        if key not in allowed:
            continue
        ml_book = _derive_ml_race_book(
            horse_list, lambda h: h['ml_score'], probability_getter=lambda h: h['ml_win_probability'],
        ) if use_ml else {}
        for idx, h in enumerate(horse_list):
            if use_ml:
                book_entry = ml_book.get(idx)
                if not book_entry:
                    skipped += 1
                    continue
                wp = book_entry['ml_probability_110_pct']
            else:
                try:
                    wp = float(str(h['win_prob']).replace('%', '').strip())
                except (ValueError, TypeError):
                    skipped += 1
                    continue
            won = h['finish_pos'] == 1
            total_horses += 1
            for label, mn, mx in bucket_defs:
                if mn <= wp < mx or (label == '50%+' and wp >= 50):
                    buckets[label]['horses'] += 1
                    if won:
                        buckets[label]['wins'] += 1
                    break

    results_list = []
    for label, mn, mx in bucket_defs:
        b = buckets[label]
        if b['horses'] == 0:
            continue
        actual_sr = (b['wins'] / b['horses']) * 100
        midpoint = 55 if label == '50%+' else (mn + min(mx, 60)) / 2
        difference = actual_sr - midpoint
        results_list.append({
            'label': label,
            'horses': b['horses'],
            'wins': b['wins'],
            'predicted_midpoint': round(midpoint, 1),
            'actual_strike_rate': round(actual_sr, 1),
            'difference': round(difference, 1),
            'calibrated': abs(difference) <= 5
        })

    if results_list:
        mae = sum(abs(r['difference']) for r in results_list) / len(results_list)
        calibration_grade = 'Excellent' if mae <= 3 else 'Good' if mae <= 6 else 'Fair' if mae <= 10 else 'Poor'
    else:
        mae = None
        calibration_grade = 'No Data'

    return jsonify({
        'buckets': results_list,
        'total_horses': total_horses,
        'skipped': skipped,
        'mae': round(mae, 2) if mae else None,
        'calibration_grade': calibration_grade
    })
@app.route("/api/data/price-analysis")
@login_required
def api_price_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter     = request.args.get('track', '')
    min_score_filter = request.args.get('min_score', type=float)
    date_from        = request.args.get('date_from', '')
    date_to          = request.args.get('date_to', '')
    limit_param      = request.args.get('limit', '200')
    top_n            = request.args.get('top_n', 1, type=int)  # how many top-ranked runners to test
    use_ml = request.args.get('source', '') == 'ml'

    # ── Race ID subquery (no hardcoded date) ──────────────────────────────────
    race_id_query = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(
        Horse, Horse.race_id == Race.id
    ).join(
        Result, Result.horse_id == Horse.id
    ).filter(
        Result.finish_position > 0,   # scratches already excluded here
        Race.results_incomplete.isnot(True),
    )

    if track_filter:
        race_id_query = race_id_query.filter(
            Meeting.meeting_name.ilike(f'%{track_filter}%')
        )
    if date_from:
        race_id_query = race_id_query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_query = race_id_query.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_query = _join_ml_predictions_for_race_ids(race_id_query)

    race_id_query = race_id_query.add_columns(Meeting.uploaded_at) \
        .distinct() \
        .order_by(Meeting.uploaded_at.desc(), Race.id.desc())

    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_id_query = race_id_query.limit(limit)

    recent_race_ids = [r[0] for r in race_id_query.all()]

    if not recent_race_ids:
        return jsonify({'error': 'No races found'}), 404

    # ── Main query ────────────────────────────────────────────────────────────
    base_query = db.session.query(
        Horse, Prediction, Result, Race, Meeting
    ).options(
        # Skip the raw CSV blobs: they are unused here and loading the
        # meeting's whole CSV on every runner row made this time out.
        defer(Horse.csv_data), defer(Meeting.csv_data)
    ).join(
        Prediction, Horse.id == Prediction.horse_id
    ).join(
        Result, Horse.id == Result.horse_id
    ).join(
        Race, Horse.race_id == Race.id
    ).join(
        Meeting, Race.meeting_id == Meeting.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(recent_race_ids)
    )

    if use_ml:
        base_query = _filter_ml_predictions(base_query)

    if min_score_filter is not None:
        score_column = Prediction.ml_score if use_ml else Prediction.score
        base_query = base_query.filter(score_column >= min_score_filter)

    all_results = base_query.all()

    # ── Group by race ─────────────────────────────────────────────────────────
    races_data = {}
    for horse, pred, result, race, meeting in all_results:
        race_key = (meeting.id, race.race_number)
        if race_key not in races_data:
            races_data[race_key] = []
        races_data[race_key].append({
            'horse':      horse,
            'prediction': pred,
            'result':     result
        })

    stake = 10.0

    # ── Threshold levels to test ──────────────────────────────────────────────
    thresholds = [0, 5, 10, 15, 20, 25, 30, 40, 50]

    # Accumulators
    # top_n picks overlay tiers (existing buckets)
    overlay_tiers = {
        'overlay_10_20': {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_20_30': {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_30_50': {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_50_plus': {'count': 0, 'wins': 0, 'profit': 0},
        'total_overlays': {'count': 0, 'wins': 0, 'profit': 0},
    }

    # Threshold tuning: top_n picks
    topn_thresholds  = {t: {'count': 0, 'wins': 0, 'profit': 0} for t in thresholds}
    # Threshold tuning: all runners
    all_thresholds   = {t: {'count': 0, 'wins': 0, 'profit': 0} for t in thresholds}

    # All-horse overlay tiers (mirrors overlay_tiers but for every runner)
    all_horse_tiers = {
        'overlay_10_20':  {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_20_30':  {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_30_50':  {'count': 0, 'wins': 0, 'profit': 0},
        'overlay_50_plus':{'count': 0, 'wins': 0, 'profit': 0},
        'total_overlays': {'count': 0, 'wins': 0, 'profit': 0},
    }

    total_compared  = 0
    skipped         = 0
    overlay_examples = []

    for race_key, horses in races_data.items():

        # Full SP coverage check (scratches already excluded by query)
        valid_sp = [h for h in horses if h['result'].sp and h['result'].sp > 0]
        if len(valid_sp) != len(horses):
            skipped += 1
            continue

        # Sort by the requested model score descending
        horses_sorted = sorted(
            horses,
            key=lambda x: ((x['prediction'].ml_score or 0) if use_ml else (x['prediction'].score or 0)),
            reverse=True
        )

        ml_book = _derive_ml_race_book(
            horses_sorted, lambda h: h['prediction'].ml_score,
            probability_getter=lambda h: getattr(h['prediction'], 'ml_win_probability', None),
        ) if use_ml else {}

        # ── Top-N picks overlay ───────────────────────────────────────────────
        for rank_idx, runner in enumerate(horses_sorted[:top_n]):
            pred   = runner['prediction']
            result = runner['result']

            if use_ml:
                book_entry = ml_book.get(rank_idx)
                if not book_entry or not book_entry.get('ml_assessed_odds'):
                    continue
                assessed_odds = book_entry['ml_assessed_odds']
            else:
                try:
                    assessed_odds = float((pred.predicted_odds or '').replace('$', '').strip())
                except (ValueError, AttributeError):
                    continue

            sp = result.sp
            if not sp or sp <= 0 or assessed_odds <= 0:
                continue

            total_compared += 1
            won    = result.finish_position == 1
            profit = (sp * stake - stake) if won else -stake
            edge   = ((sp - assessed_odds) / assessed_odds) * 100

            # Existing tier buckets (top pick only — rank 0)
            if rank_idx == 0:
                if edge >= 10:
                    if edge >= 50:
                        tier = 'overlay_50_plus'
                    elif edge >= 30:
                        tier = 'overlay_30_50'
                    elif edge >= 20:
                        tier = 'overlay_20_30'
                    else:
                        tier = 'overlay_10_20'

                    overlay_tiers[tier]['count']  += 1
                    overlay_tiers[tier]['wins']   += (1 if won else 0)
                    overlay_tiers[tier]['profit'] += profit

                    overlay_tiers['total_overlays']['count']  += 1
                    overlay_tiers['total_overlays']['wins']   += (1 if won else 0)
                    overlay_tiers['total_overlays']['profit'] += profit

                    overlay_examples.append({
                        'horse':       runner['horse'].horse_name,
                        'score':       (pred.ml_score if use_ml else pred.score),
                        'ml_assessed_odds' if use_ml else 'your_price': assessed_odds,
                        'sp':          sp,
                        'ml_overlay_pct' if use_ml else 'overlay_pct': round(edge, 1),
                        'won':         won,
                        'profit':      profit,
                        'race_id':     race_key[0],
                        'race_number': race_key[1]
                    })

            # Threshold tuning for top-n
            for t in thresholds:
                if edge >= t:
                    topn_thresholds[t]['count']  += 1
                    topn_thresholds[t]['wins']   += (1 if won else 0)
                    topn_thresholds[t]['profit'] += profit

        # ── All runners overlay ───────────────────────────────────────────────
        for all_rank_idx, runner in enumerate(horses_sorted):
            pred_all   = runner['prediction']
            result_all = runner['result']

            if use_ml:
                book_entry_all = ml_book.get(all_rank_idx)
                if not book_entry_all or not book_entry_all.get('ml_assessed_odds'):
                    continue
                assessed_odds_all = book_entry_all['ml_assessed_odds']
            else:
                try:
                    assessed_odds_all = float((pred_all.predicted_odds or '').replace('$', '').strip())
                except (ValueError, AttributeError):
                    continue

            sp_all = result_all.sp
            if not sp_all or sp_all <= 0 or assessed_odds_all <= 0:
                continue

            won_all    = result_all.finish_position == 1
            profit_all = (sp_all * stake - stake) if won_all else -stake
            edge_all   = ((sp_all - assessed_odds_all) / assessed_odds_all) * 100

            # All-horse tier buckets
            if edge_all >= 10:
                if edge_all >= 50:
                    tier_all = 'overlay_50_plus'
                elif edge_all >= 30:
                    tier_all = 'overlay_30_50'
                elif edge_all >= 20:
                    tier_all = 'overlay_20_30'
                else:
                    tier_all = 'overlay_10_20'

                all_horse_tiers[tier_all]['count']  += 1
                all_horse_tiers[tier_all]['wins']   += (1 if won_all else 0)
                all_horse_tiers[tier_all]['profit'] += profit_all

                all_horse_tiers['total_overlays']['count']  += 1
                all_horse_tiers['total_overlays']['wins']   += (1 if won_all else 0)
                all_horse_tiers['total_overlays']['profit'] += profit_all

            # Threshold tuning for all runners
            for t in thresholds:
                if edge_all >= t:
                    all_thresholds[t]['count']  += 1
                    all_thresholds[t]['wins']   += (1 if won_all else 0)
                    all_thresholds[t]['profit'] += profit_all

    # ── Calculate rates ───────────────────────────────────────────────────────
    def _calc(d, stake):
        for v in d.values():
            n = v['count']
            v['strike_rate'] = round(v['wins'] / n * 100, 1) if n else 0
            v['roi']         = round(v['profit'] / (n * stake) * 100, 1) if n else 0

    _calc(overlay_tiers, stake)
    _calc(all_horse_tiers, stake)

    def _calc_threshold(d, stake):
        result_list = []
        for t in thresholds:
            v = d[t]
            n = v['count']
            result_list.append({
                'threshold':   t,
                'count':       n,
                'wins':        v['wins'],
                'strike_rate': round(v['wins'] / n * 100, 1) if n else 0,
                'roi':         round(v['profit'] / (n * stake) * 100, 1) if n else 0,
                'profit':      round(v['profit'], 2)
            })
        return result_list

    # ── Finalise overlay examples ─────────────────────────────────────────────
    overlay_examples.sort(key=lambda x: (x['race_id'], x['race_number']), reverse=True)
    overlay_examples = overlay_examples[:10]
    for ex in overlay_examples:
        ex.pop('race_id', None)
        ex.pop('race_number', None)

    payload = {
        # Existing tier buckets (top pick)
        **overlay_tiers,
        'total_compared':          total_compared,
        'skipped_incomplete_races': skipped,
        'overlay_examples':        overlay_examples,

        # All-horse tier breakdown (NEW — was a single aggregate before)
        'all_horse_tiers':         all_horse_tiers,

        # Threshold tuning tables (NEW)
        'threshold_tuning': {
            'top_n':      top_n,
            'top_n_picks': _calc_threshold(topn_thresholds, stake),
            'all_runners': _calc_threshold(all_thresholds, stake),
        }
    }

    result = jsonify(payload)
    del all_results, races_data, overlay_tiers, all_horse_tiers
    del topn_thresholds, all_thresholds, overlay_examples
    import gc
    gc.collect()
    db.session.expunge_all()
    db.session.remove()

    return result
@app.route("/api/data/pnl-over-time")
@login_required
def api_pnl_over_time():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    use_ml = request.args.get('source', '') == 'ml'

    # SINGLE QUERY — no IN clause, only fetch what we need
    q = db.session.query(
        Meeting.id,
        Meeting.uploaded_at,
        Meeting.meeting_name,
        Race.race_number,
        Prediction.score,
        Prediction.ml_score,
        Result.finish_position,
        Result.sp
    ).join(Race,      Race.meeting_id      == Meeting.id
    ).join(Horse,     Horse.race_id        == Race.id
    ).join(Prediction,Prediction.horse_id  == Horse.id
    ).join(Result,    Result.horse_id      == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    since = None
    if use_ml:
        q = _filter_ml_predictions(q)
        since = _since_champion_arg()
        if since:
            q = _filter_races_scored_since(q, since)
    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)

    q = q.order_by(Meeting.uploaded_at.asc(), Race.race_number.asc())

    rows = q.all()

    # Group by race, then apply limit AFTER grouping
    from collections import defaultdict
    races = defaultdict(list)
    race_meta = {}
    for meeting_id, uploaded_at, meeting_name, race_num, score, ml_score, finish_pos, sp in rows:
        key = (meeting_id, race_num)
        races[key].append({'score': score, 'ml_score': ml_score or 0, 'finish_pos': finish_pos, 'sp': sp or 0})
        if key not in race_meta:
            race_meta[key] = (uploaded_at, meeting_name, race_num)

    # Apply limit by taking last N races chronologically
    all_keys = list(races.keys())
    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        all_keys = all_keys[-limit:]

    stake = 10.0
    cumulative = 0.0
    data_points = []
    monthly = {}
    sort_key = 'ml_score' if use_ml else 'score'

    for key in all_keys:
        horses = races[key]
        top = max(horses, key=lambda x: x[sort_key])
        priced = [h['sp'] for h in horses if h['sp'] > 0]
        # The pick is not the favourite (shortest starting price of the runners counted).
        not_fav = bool(priced) and top['sp'] > min(priced)
        won   = top['finish_pos'] == 1
        sp    = top['sp']
        profit = (sp * stake - stake) if won else -stake
        cumulative += profit

        uploaded_at, meeting_name, race_num = race_meta[key]
        date_str  = uploaded_at.strftime('%Y-%m-%d') if uploaded_at else ''
        month_key = uploaded_at.strftime('%Y-%m')    if uploaded_at else 'Unknown'

        data_points.append({
            'date': date_str, 'meeting': meeting_name, 'race': race_num,
            'profit': round(profit, 2), 'cumulative': round(cumulative, 2), 'won': won,
            'not_fav': not_fav, 'sp': sp
        })

        if month_key not in monthly:
            monthly[month_key] = {'races': 0, 'wins': 0, 'profit': 0.0}
        monthly[month_key]['races'] += 1
        if won:
            monthly[month_key]['wins'] += 1
        monthly[month_key]['profit'] += profit

    monthly_list = []
    for month, s in sorted(monthly.items()):
        monthly_list.append({
            'month': month,
            'races': s['races'],
            'wins':  s['wins'],
            'roi':   round(s['profit'] / (s['races'] * stake) * 100, 1) if s['races'] else 0,
            'strike_rate': round(s['wins'] / s['races'] * 100, 1) if s['races'] else 0,
            'profit': round(s['profit'], 2)
        })

    return jsonify({
        'data_points': data_points,
        'monthly': monthly_list,
        'total_profit': round(cumulative, 2),
        'total_races': len(data_points),
        'since': since.isoformat() if since else None,
    })

@app.route("/api/data/sole-leader-analysis")
@login_required
def api_sole_leader_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    import json as _json
    from collections import defaultdict

    stake = 10.0

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    use_ml = request.args.get('source', '') == 'ml'

    race_id_query = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(
        Horse, Horse.race_id == Race.id
    ).join(
        Result, Result.horse_id == Horse.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.speed_maps_json.isnot(None)
    )

    if track_filter:
        race_id_query = race_id_query.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_query = race_id_query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_query = race_id_query.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_query = _join_ml_predictions_for_race_ids(race_id_query)

    all_race_ids = race_id_query.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        recent_race_ids = [r[0] for r in all_race_ids]
    else:
        limit = int(limit_param) if limit_param.isdigit() else 200
        recent_race_ids = [r[0] for r in all_race_ids[:limit]]

    all_results = db.session.query(
        Horse, Prediction, Result, Race, Meeting
    ).options(
        # Skip the raw CSV blobs: they are unused here and loading the
        # meeting's whole CSV on every runner row made this time out.
        defer(Horse.csv_data), defer(Meeting.csv_data)
    ).join(
        Prediction, Horse.id == Prediction.horse_id
    ).join(
        Result, Horse.id == Result.horse_id
    ).join(
        Race, Horse.race_id == Race.id
    ).join(
        Meeting, Race.meeting_id == Meeting.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(recent_race_ids)
    ).all()

    races_data = {}
    for horse, pred, result, race, meeting in all_results:
        race_key = (meeting.id, race.race_number)
        if race_key not in races_data:
            races_data[race_key] = []
        races_data[race_key].append({
            'horse':      horse,
            'prediction': pred,
            'result':     result,
            'race':       race,
            'meeting':    meeting
        })

    results = {
        'sole_leader':      {'races': 0, 'wins': 0, 'profit': 0.0, 'examples': []},
        'contested_leader': {'races': 0, 'wins': 0, 'profit': 0.0},
        'no_leader':        {'races': 0, 'wins': 0, 'profit': 0.0},
    }
    dist_breakdown       = defaultdict(lambda: {'races': 0, 'wins': 0, 'profit': 0.0})
    field_size_breakdown = defaultdict(lambda: {'races': 0, 'wins': 0, 'profit': 0.0})
    sp_breakdown         = defaultdict(lambda: {'races': 0, 'wins': 0, 'profit': 0.0})
    pick_is_leader_breakdown = {
        'yes': {'races': 0, 'wins': 0, 'profit': 0.0},
        'no':  {'races': 0, 'wins': 0, 'profit': 0.0},
    }

    for race_key, horses in races_data.items():
        if not horses:
            continue

        race = horses[0]['race']

        try:
            smap = race.speed_maps_json
            if isinstance(smap, str):
                smap = _json.loads(smap)
            items = smap.get('payLoad', [{}])[0].get('items', [])
        except Exception:
            continue

        leaders = []
        for item in items:
            try:
                settle = int(str(item.get('settle', 99)).split('/')[0].strip())
            except (ValueError, TypeError):
                continue
            if settle == 1:
                leaders.append(normalize_runner_name(item.get('runnerName', '')))

        if len(leaders) == 0:
            bucket = 'no_leader'
        elif len(leaders) == 1:
            bucket = 'sole_leader'
        else:
            bucket = 'contested_leader'

        horses_sorted = sorted(horses, key=lambda x: x['prediction'].score, reverse=True)
        top = horses_sorted[0]

        won    = top['result'].finish_position == 1
        sp     = top['result'].sp or 0
        profit = (sp * stake - stake) if won else -stake

        results[bucket]['races']  += 1
        results[bucket]['wins']   += 1 if won else 0
        results[bucket]['profit'] += profit

        if bucket == 'sole_leader':

            # Distance
            try:
                dist = int(str(race.distance or '0').replace('m', '').strip())
                if dist <= 1200:   dl = 'Sprint (≤1200m)'
                elif dist <= 1700: dl = 'Mile (1300-1700m)'
                elif dist <= 2200: dl = 'Middle (1800-2200m)'
                else:              dl = 'Staying (2400m+)'
            except (ValueError, TypeError):
                dl = 'Unknown'
            dist_breakdown[dl]['races']  += 1
            dist_breakdown[dl]['wins']   += 1 if won else 0
            dist_breakdown[dl]['profit'] += profit

            # Field size
            field_size = len(horses)
            if field_size <= 7:    fs_label = 'Small (≤7)'
            elif field_size <= 11: fs_label = 'Medium (8-11)'
            elif field_size <= 15: fs_label = 'Large (12-15)'
            else:                  fs_label = 'Very Large (16+)'
            field_size_breakdown[fs_label]['races']  += 1
            field_size_breakdown[fs_label]['wins']   += 1 if won else 0
            field_size_breakdown[fs_label]['profit'] += profit

            # SP bracket
            if sp <= 0:     sp_label = 'No SP'
            elif sp < 2.0:  sp_label = 'Odds-on (<$2)'
            elif sp < 3.0:  sp_label = '$2-$2.99'
            elif sp < 5.0:  sp_label = '$3-$4.99'
            elif sp < 8.0:  sp_label = '$5-$7.99'
            elif sp < 15.0: sp_label = '$8-$14.99'
            else:           sp_label = '$15+'
            sp_breakdown[sp_label]['races']  += 1
            sp_breakdown[sp_label]['wins']   += 1 if won else 0
            sp_breakdown[sp_label]['profit'] += profit

            # Pick is leader
            top_norm       = normalize_runner_name(top['horse'].horse_name)
            pick_is_leader = top_norm in leaders
            pk = 'yes' if pick_is_leader else 'no'
            pick_is_leader_breakdown[pk]['races']  += 1
            pick_is_leader_breakdown[pk]['wins']   += 1 if won else 0
            pick_is_leader_breakdown[pk]['profit'] += profit

            # Examples
            if len(results['sole_leader']['examples']) < 10:
                results['sole_leader']['examples'].append({
                    'meeting':            top['meeting'].meeting_name,
                    'race':               race.race_number,
                    'top_pick':           top['horse'].horse_name,
                    'top_pick_is_leader': pick_is_leader,
                    'leader':             leaders[0] if leaders else '',
                    'won':                won,
                    'sp':                 sp,
                })

    for bucket in results.values():
        n = bucket['races']
        bucket['strike_rate'] = round(bucket['wins'] / n * 100, 1) if n else 0
        bucket['roi']         = round(bucket['profit'] / (n * stake) * 100, 1) if n else 0
        bucket['profit']      = round(bucket['profit'], 2)

    def build_list(breakdown, order):
        out = []
        for label in order:
            stats = breakdown.get(label)
            if not stats or stats['races'] == 0:
                continue
            n = stats['races']
            out.append({
                'label':       label,
                'races':       n,
                'wins':        stats['wins'],
                'strike_rate': round(stats['wins'] / n * 100, 1),
                'roi':         round(stats['profit'] / (n * stake) * 100, 1),
                'profit':      round(stats['profit'], 2),
            })
        return out

    dist_list = build_list(dist_breakdown, ['Staying (2400m+)', 'Mile (1300-1700m)', 'Sprint (≤1200m)', 'Middle (1800-2200m)', 'Unknown'])
    dist_list.sort(key=lambda x: x['roi'], reverse=True)

    fs_list = build_list(field_size_breakdown, ['Small (≤7)', 'Medium (8-11)', 'Large (12-15)', 'Very Large (16+)'])

    sp_list = build_list(sp_breakdown, ['Odds-on (<$2)', '$2-$2.99', '$3-$4.99', '$5-$7.99', '$8-$14.99', '$15+', 'No SP'])

    pick_list = []
    for label, key, desc in [
        ('✅ Pick IS Leader',     'yes', 'Your top pick is the sole leader'),
        ('❌ Pick is NOT Leader', 'no',  'Sole leader is a different horse'),
    ]:
        stats = pick_is_leader_breakdown[key]
        n = stats['races']
        if n == 0:
            continue
        pick_list.append({
            'label':       label,
            'desc':        desc,
            'races':       n,
            'wins':        stats['wins'],
            'strike_rate': round(stats['wins'] / n * 100, 1),
            'roi':         round(stats['profit'] / (n * stake) * 100, 1),
            'profit':      round(stats['profit'], 2),
        })

    del all_results, races_data
    import gc
    gc.collect()
    db.session.expunge_all()
    db.session.remove()

    return jsonify({
        'buckets':                    results,
        'distance_breakdown':         dist_list,
        'field_size_breakdown':       fs_list,
        'sp_breakdown':               sp_list,
        'pick_is_leader_breakdown':   pick_list,
        'total_races_with_speedmaps': len(recent_race_ids),
    })
@app.route("/api/data/field-size")
@login_required
def api_field_size():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    use_ml = request.args.get('source', '') == 'ml'

    race_id_query = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(
        Horse, Horse.race_id == Race.id
    ).join(
        Result, Result.horse_id == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        race_id_query = race_id_query.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_query = race_id_query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_query = race_id_query.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_query = _join_ml_predictions_for_race_ids(race_id_query)

    all_race_ids = race_id_query.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        recent_race_ids = [r[0] for r in all_race_ids]
    else:
        limit = int(limit_param) if limit_param.isdigit() else 200
        recent_race_ids = [r[0] for r in all_race_ids[:limit]]

    q = db.session.query(
        Horse, Prediction, Result, Race, Meeting
    ).options(
        # Skip the raw CSV blobs: they are unused here and loading the
        # meeting's whole CSV on every runner row made this time out.
        defer(Horse.csv_data), defer(Meeting.csv_data)
    ).join(
        Prediction, Horse.id == Prediction.horse_id
    ).join(
        Result, Horse.id == Result.horse_id
    ).join(
        Race, Horse.race_id == Race.id
    ).join(
        Meeting, Race.meeting_id == Meeting.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(recent_race_ids)
    )
    if use_ml:
        q = _filter_ml_predictions(q)
    all_results = q.all()

    races_data = {}
    for horse, pred, result, race, meeting in all_results:
        race_key = (meeting.id, race.race_number)
        if race_key not in races_data:
            races_data[race_key] = []
        races_data[race_key].append({'horse': horse, 'prediction': pred, 'result': result})

    stake = 10.0
    buckets = {
        'Small (≤7)':       {'races': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Medium (8-11)':    {'races': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Large (12-15)':    {'races': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Very Large (16+)': {'races': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
    }

    for race_key, horses in races_data.items():
        active = [h for h in horses if h['result'].finish_position > 0]
        field_size = len(active)

        if field_size <= 7:
            bucket = 'Small (≤7)'
        elif field_size <= 11:
            bucket = 'Medium (8-11)'
        elif field_size <= 15:
            bucket = 'Large (12-15)'
        else:
            bucket = 'Very Large (16+)'

        if use_ml:
            horses_sorted = sorted(active, key=lambda x: (x['prediction'].ml_score or 0), reverse=True)
        else:
            horses_sorted = sorted(active, key=lambda x: x['prediction'].score, reverse=True)
        top = horses_sorted[0]
        won = top['result'].finish_position == 1
        placed = top['result'].finish_position in [1, 2, 3]
        sp = top['result'].sp or 0
        profit = (sp * stake - stake) if won else -stake

        buckets[bucket]['races'] += 1
        if won:
            buckets[bucket]['wins'] += 1
        if placed:
            buckets[bucket]['places'] += 1
        buckets[bucket]['profit'] += profit

    result_list = []
    for label, stats in buckets.items():
        if stats['races'] > 0:
            result_list.append({
                'label': label,
                'races': stats['races'],
                'wins': stats['wins'],
                'places': stats['places'],
                'strike_rate': round(stats['wins'] / stats['races'] * 100, 1),
                'place_rate': round(stats['places'] / stats['races'] * 100, 1),
                'profit': round(stats['profit'], 2),
                'roi': round(stats['profit'] / (stats['races'] * stake) * 100, 1)
            })

    result = jsonify({'field_sizes': result_list})
    del all_results, races_data, result_list
    import gc
    gc.collect()
    db.session.expunge_all()
    db.session.remove()
    return result


@app.route("/api/data/days-since-run")
@login_required
def api_days_since_run():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    use_ml = request.args.get('source', '') == 'ml'

    race_id_query = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(
        Horse, Horse.race_id == Race.id
    ).join(
        Result, Result.horse_id == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        race_id_query = race_id_query.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_query = race_id_query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_query = race_id_query.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_query = _join_ml_predictions_for_race_ids(race_id_query)

    all_race_ids = race_id_query.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        recent_race_ids = [r[0] for r in all_race_ids]
    else:
        limit = int(limit_param) if limit_param.isdigit() else 200
        recent_race_ids = [r[0] for r in all_race_ids[:limit]]

    all_results = db.session.query(
        Horse, Prediction, Result
    ).join(
        Prediction, Horse.id == Prediction.horse_id
    ).join(
        Result, Horse.id == Result.horse_id
    ).join(
        Race, Horse.race_id == Race.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(recent_race_ids)
    ).all()

    import re as _re
    stake = 10.0
    buckets = {
        'First Start':          {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Quick Back-up (≤7d)':  {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Short (8-14d)':        {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Normal (15-21d)':      {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Normal (22-28d)':      {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Fresh (29-44d)':       {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Fresh (45-59d)':       {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Resuming (60-89d)':    {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Spell (90-119d)':      {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Spell (120-149d)':     {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Long Spell (150-199d)':{'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Long Spell (200-249d)':{'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Extended (250-364d)':  {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Extended (365d+)':     {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
        'Unknown':              {'runs': 0, 'wins': 0, 'places': 0, 'profit': 0.0},
    }

    for horse, pred, result in all_results:
        won = result.finish_position == 1
        placed = result.finish_position in [1, 2, 3]
        sp = result.sp or 0
        profit = (sp * stake - stake) if won else -stake

        days = None
        csv_data = horse.csv_data or {}
        raw_days = csv_data.get('days since last run', '') or csv_data.get('days_since_run', '')
        if raw_days:
            try:
                days = int(float(str(raw_days).strip()))
            except (ValueError, TypeError):
                pass

        if days is None and pred.notes:
            match = _re.search(r'(\d+)\s*days?\s*since\s*(last\s*)?run', pred.notes, _re.IGNORECASE)
            if match:
                try:
                    days = int(match.group(1))
                except ValueError:
                    pass

        if days is None:
            bucket = 'Unknown'
        elif days == 0:
            bucket = 'First Start'
        elif days <= 7:
            bucket = 'Quick Back-up (≤7d)'
        elif days <= 14:
            bucket = 'Short (8-14d)'
        elif days <= 21:
            bucket = 'Normal (15-21d)'
        elif days <= 28:
            bucket = 'Normal (22-28d)'
        elif days <= 44:
            bucket = 'Fresh (29-44d)'
        elif days <= 59:
            bucket = 'Fresh (45-59d)'
        elif days <= 89:
            bucket = 'Resuming (60-89d)'
        elif days <= 119:
            bucket = 'Spell (90-119d)'
        elif days <= 149:
            bucket = 'Spell (120-149d)'
        elif days <= 199:
            bucket = 'Long Spell (150-199d)'
        elif days <= 249:
            bucket = 'Long Spell (200-249d)'
        elif days <= 364:
            bucket = 'Extended (250-364d)'
        else:
            bucket = 'Extended (365d+)'

        buckets[bucket]['runs'] += 1
        if won:
            buckets[bucket]['wins'] += 1
        if placed:
            buckets[bucket]['places'] += 1
        buckets[bucket]['profit'] += profit

    result_list = []
    for label, stats in buckets.items():
        if stats['runs'] > 0:
            result_list.append({
                'label': label,
                'runs': stats['runs'],
                'wins': stats['wins'],
                'places': stats['places'],
                'strike_rate': round(stats['wins'] / stats['runs'] * 100, 1),
                'place_rate': round(stats['places'] / stats['runs'] * 100, 1),
                'profit': round(stats['profit'], 2),
                'roi': round(stats['profit'] / (stats['runs'] * stake) * 100, 1)
            })

    result = jsonify({'buckets': result_list})
    del all_results, result_list
    import gc
    gc.collect()
    db.session.expunge_all()
    db.session.remove()
    return result




ML_BREAKDOWN_SQL_DESCRIPTION = """
Canonical ML settled-result breakdown helper.
- One race and one ML top selection per observation.
- Settled runners are results.finish_position > 0 with non-null SP; scratches are excluded by settled-result logic.
- Missing SP observations are excluded because returns, favourite rank and market agreement cannot be calculated.
- Equal favourites are handled with DENSE_RANK() over SP; any runner with market_rank = 1 is a favourite, so ML agrees when its selection is joint/co-favourite.
- ML top ties are resolved deterministically by ml_score DESC, horse_id ASC to keep one observation per race.
"""

def _sample_label(bets):
    if bets < 30:
        return 'Low confidence (<30 bets)'
    if bets < 100:
        return 'Developing (30-99 bets)'
    return 'Stronger sample (100+ bets)'

def _blank_perf():
    return {'bets': 0, 'wins': 0, 'total_staked': 0.0, 'total_return': 0.0, 'profit': 0.0,
            'winner_sp_sum': 0.0, 'winner_sps': []}

def _finalise_perf(s, stake=10.0):
    bets = int(s.get('bets') or 0)
    wins = int(s.get('wins') or 0)
    total_staked = round(float(s.get('total_staked') or bets * stake), 2)
    total_return = round(float(s.get('total_return') or 0), 2)
    profit = round(float(s.get('profit') or 0), 2)
    winner_sps = sorted([float(x) for x in s.get('winner_sps', [])], reverse=True)
    largest = winner_sps[0] if winner_sps else 0.0
    profit_ex = round(profit - ((largest * stake) - stake), 2) if largest else profit
    staked_ex = total_staked - (stake if largest else 0)
    return {
        'bets': bets, 'wins': wins, 'strike_rate_pct': round(wins / bets * 100, 2) if bets else 0,
        'total_staked': total_staked, 'total_return': total_return, 'profit': profit,
        'roi_pct': round(profit / total_staked * 100, 2) if total_staked else 0,
        'avg_winner_sp': round(sum(winner_sps) / wins, 2) if wins else 0,
        'largest_winner_sp': round(largest, 2), 'profit_ex_largest_winner': profit_ex,
        'roi_ex_largest_winner_pct': round(profit_ex / staked_ex * 100, 2) if staked_ex else 0,
        'sample_warning': _sample_label(bets),
    }

def _acc_perf(bucket, obs, stake=10.0):
    bucket['bets'] += 1
    bucket['total_staked'] += stake
    won = int(obs['finish_position']) == 1
    if won:
        bucket['wins'] += 1
        ret = stake * float(obs['sp'])
        bucket['total_return'] += ret
        bucket['profit'] += ret - stake
        bucket['winner_sps'].append(float(obs['sp']))
    else:
        bucket['profit'] -= stake

def _bucket_label(kind, obs):
    sp = float(obs['sp'])
    ml = float(obs['ml_score'] or 0)
    gap = obs.get('ml_score_gap')
    fs = int(obs.get('field_size') or 0)
    dist = obs.get('distance_m')
    if kind == 'price_bracket':
        return 'Under $2.50' if sp < 2.5 else '$2.50–$2.99' if sp < 3 else '$3.00–$3.99' if sp < 4 else '$4.00–$5.99' if sp < 6 else '$6.00–$9.99' if sp < 10 else '$10.00–$14.99' if sp < 15 else '$15.00+'
    if kind == 'market_rank':
        r = int(obs.get('market_rank') or 0)
        return 'Favourite' if r == 1 else 'Second favourite' if r == 2 else 'Third favourite' if r == 3 else 'Fourth favourite' if r == 4 else 'Fifth favourite or worse'
    if kind == 'ml_score_bracket':
        return '90+' if ml >= 90 else '80–89.99' if ml >= 80 else '70–79.99' if ml >= 70 else '60–69.99' if ml >= 60 else '50–59.99' if ml >= 50 else 'Under 50'
    if kind == 'ml_score_gap':
        if gap is None: return 'Unknown'
        gap = float(gap)
        return 'Under 2' if gap < 2 else '2–4.99' if gap < 5 else '5–9.99' if gap < 10 else '10–19.99' if gap < 20 else '20+'
    if kind == 'field_size':
        return '1–6' if fs <= 6 else '7–9' if fs <= 9 else '10–12' if fs <= 12 else '13–16' if fs <= 16 else '17+'
    if kind == 'jurisdiction':
        return obs.get('jurisdiction') or 'Unknown'
    if kind == 'distance':
        if dist is None: return 'Unknown'
        d = int(dist)
        return 'Under 1000m' if d < 1000 else '1000–1199m' if d < 1200 else '1200–1399m' if d < 1400 else '1400–1599m' if d < 1600 else '1600–1999m' if d < 2000 else '2000m+'
    if kind == 'race_class':
        return obs.get('race_class') or 'Unknown'
    if kind == 'day_of_week':
        return obs.get('day_of_week') or 'Unknown'
    if kind == 'favourite_status':
        return 'Triple agreement selection is the market favourite' if int(obs.get('market_rank') or 0) == 1 else 'Triple agreement selection is not the market favourite'
    return 'Unknown'

def _get_ml_top_selection_observations(track_filter='', date_from='', date_to='', limit_param='all'):
    params = {}
    filters = []
    if track_filter:
        filters.append("LOWER(m.meeting_name) LIKE :track_filter")
        params['track_filter'] = f"%{track_filter.lower()}%"
    if date_from:
        filters.append("m.uploaded_at >= :date_from")
        params['date_from'] = date_from
    if date_to:
        filters.append("m.uploaded_at <= :date_to")
        params['date_to'] = date_to
    extra_where = " AND " + " AND ".join(filters) if filters else ""
    limit_clause = ""
    if limit_param != 'all':
        params['race_limit'] = int(limit_param) if str(limit_param).isdigit() else 200
        limit_clause = "LIMIT :race_limit"
    sql = text(f"""
        WITH eligible_races AS (
          SELECT r.id race_id, MAX(COALESCE(m.date::timestamp, m.uploaded_at)) race_date, MAX(r.race_number) race_number
          FROM races r JOIN meetings m ON m.id=r.meeting_id JOIN horses h ON h.race_id=r.id
          JOIN predictions p ON p.horse_id=h.id JOIN results res ON res.horse_id=h.id
          WHERE res.finish_position > 0 AND res.sp IS NOT NULL AND p.ml_score IS NOT NULL AND r.results_incomplete IS NOT TRUE AND {ml_pre_race_sql('p', 'r')} {extra_where}
          GROUP BY r.id ORDER BY race_date DESC NULLS LAST, race_number DESC, race_id DESC {limit_clause}
        ), ranked AS (
          SELECT r.id race_id, m.meeting_name, COALESCE(m.track, m.meeting_name) jurisdiction,
            TO_CHAR(COALESCE(m.date::timestamp,m.uploaded_at),'FMDay') day_of_week,
            r.race_number, r.race_class, substring(COALESCE(r.distance,'') from '(\\d+)')::int distance_m,
            h.id horse_id, h.horse_name, p.score analyzer_score, p.ml_score,
            NULLIF(COALESCE(h.csv_data ->> 'pfaiscore', h.csv_data ->> 'pfaiScore', h.csv_data ->> 'PFAI Score', h.csv_data ->> 'pfai_score'), '')::numeric pfai_score,
            res.finish_position, res.sp::numeric sp,
            COUNT(*) OVER (PARTITION BY r.id) field_size,
            ROW_NUMBER() OVER (PARTITION BY r.id ORDER BY p.ml_score DESC NULLS LAST, h.id ASC) ml_rank,
            ROW_NUMBER() OVER (PARTITION BY r.id ORDER BY p.score DESC NULLS LAST, h.id ASC) analyzer_rank,
            ROW_NUMBER() OVER (PARTITION BY r.id ORDER BY NULLIF(COALESCE(h.csv_data ->> 'pfaiscore', h.csv_data ->> 'pfaiScore', h.csv_data ->> 'PFAI Score', h.csv_data ->> 'pfai_score'), '')::numeric DESC NULLS LAST, h.id ASC) pfai_rank,
            DENSE_RANK() OVER (PARTITION BY r.id ORDER BY res.sp::numeric ASC) market_rank,
            LEAD(p.ml_score) OVER (PARTITION BY r.id ORDER BY p.ml_score DESC NULLS LAST, h.id ASC) second_ml_score
          FROM eligible_races er JOIN races r ON r.id=er.race_id JOIN meetings m ON m.id=r.meeting_id
          JOIN horses h ON h.race_id=r.id JOIN predictions p ON p.horse_id=h.id JOIN results res ON res.horse_id=h.id
          WHERE res.finish_position > 0 AND res.sp IS NOT NULL AND p.ml_score IS NOT NULL AND r.results_incomplete IS NOT TRUE AND {ml_pre_race_sql('p', 'r')} {extra_where}
        )
        SELECT *, (ml_score - second_ml_score) ml_score_gap FROM ranked WHERE ml_rank=1
        ORDER BY race_id DESC
    """)
    return [dict(r) for r in db.session.execute(sql, params).mappings().all()]

def _build_ml_performance_breakdowns(observations, dimensions):
    headline = _blank_perf(); groups = {d: {} for d in dimensions}
    for obs in observations:
        _acc_perf(headline, obs)
        for d in dimensions:
            lab = _bucket_label(d, obs)
            groups[d].setdefault(lab, _blank_perf())
            _acc_perf(groups[d][lab], obs)
    return {
        'headline': _finalise_perf(headline),
        'breakdowns': {d: [{'label': k, **_finalise_perf(v)} for k, v in vals.items()] for d, vals in groups.items()},
        'reconciliation': {d: {'headline_bets': headline['bets'], 'row_bets': sum(v['bets'] for v in vals.values()), 'reconciles': headline['bets'] == sum(v['bets'] for v in vals.values())} for d, vals in groups.items()}
    }

@app.route("/api/data/market-divergence")
@login_required
def api_market_divergence():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', '200')
    use_ml = request.args.get('source', '') == 'ml'  # ML page route always uses ML source; helper SQL requires Prediction.ml_score.isnot(None).

    # SQL is centralized in _get_ml_top_selection_observations (eligible_races AS); it uses WHERE res.finish_position IS NOT NULL / res.finish_position > 0 / res.sp IS NOT NULL and intentionally avoids stale horses.is_scratched flags.
    # avg_winner_sp is returned from the finalized canonical headline below.
    observations = _get_ml_top_selection_observations(track_filter, date_from, date_to, limit_param)
    agree_obs = [o for o in observations if int(o.get('market_rank') or 0) == 1]
    disagree_obs = [o for o in observations if int(o.get('market_rank') or 0) != 1]
    dims = ['price_bracket', 'market_rank', 'ml_score_bracket', 'ml_score_gap', 'field_size', 'jurisdiction', 'distance', 'race_class']
    agree = _build_ml_performance_breakdowns(agree_obs, dims)
    disagree = _build_ml_performance_breakdowns(disagree_obs, dims)

    return jsonify({
        'market_divergence': {
            'agree': {**agree['headline'], 'races': agree['headline']['bets'], 'strike_rate': agree['headline']['strike_rate_pct'], 'roi': agree['headline']['roi_pct']},
            'disagree': {**disagree['headline'], 'races': disagree['headline']['bets'], 'strike_rate': disagree['headline']['strike_rate_pct'], 'roi': disagree['headline']['roi_pct']},
        },
        'analysis': {'agree': agree, 'disagree': disagree},
        'skipped_races': 0,
        'handling_notes': ML_BREAKDOWN_SQL_DESCRIPTION,
        'backend_helper': '_get_ml_top_selection_observations + _build_ml_performance_breakdowns',
        'sql_logic': ML_BREAKDOWN_SQL_DESCRIPTION,
    })

@app.route("/api/data/monthly-performance")
@login_required
def api_monthly_performance():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    from collections import defaultdict

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '500')
    stake        = 10.0
    use_ml = request.args.get('source', '') == 'ml'

    q = db.session.query(
        Meeting.id,
        Meeting.uploaded_at,
        Meeting.date,
        Race.race_number,
        Prediction.score,
        Prediction.ml_score,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id       == Meeting.id
    ).join(Horse,      Horse.race_id         == Race.id
    ).join(Prediction, Prediction.horse_id   == Horse.id
    ).join(Result,     Result.horse_id       == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if use_ml:
        q = _filter_ml_predictions(q)
        since = _since_champion_arg()
        if since:
            q = _filter_races_scored_since(q, since)
    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)

    q = q.order_by(Meeting.uploaded_at.asc(), Race.id.asc())

    rows = q.all()

    # Group into races first
    races = defaultdict(list)
    race_keys_ordered = []
    for meeting_id, uploaded_at, meeting_date, race_num, score, ml_score, finish_pos, sp in rows:
        key = (meeting_id, race_num)
        if key not in races:
            race_keys_ordered.append(key)

        try:
            if meeting_date:
                period = meeting_date.strftime('%Y-%m')
            elif uploaded_at:
                period = uploaded_at.strftime('%Y-%m')
            else:
                continue
        except Exception:
            continue

        races[key].append({
            'period':     period,
            'score':      score,
            'ml_score':   ml_score or 0,
            'finish_pos': finish_pos,
            'sp':         sp or 0
        })

    # Apply limit by race count
    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 500
        race_keys_ordered = race_keys_ordered[:limit]

    monthly = defaultdict(lambda: {'races': 0, 'wins': 0, 'places': 0, 'profit': 0.0})
    sort_key = 'ml_score' if use_ml else 'score'

    for key in race_keys_ordered:
        race_data = races[key]
        top    = max(race_data, key=lambda x: x[sort_key])
        period = top['period']
        won    = top['finish_pos'] == 1
        placed = top['finish_pos'] in [1, 2, 3]
        sp     = top['sp']
        profit = (sp * stake - stake) if won else -stake

        monthly[period]['races']  += 1
        monthly[period]['wins']   += (1 if won else 0)
        monthly[period]['places'] += (1 if placed else 0)
        monthly[period]['profit'] += profit

    result_list = []
    for period in sorted(monthly.keys()):
        s = monthly[period]
        n = s['races']
        result_list.append({
            'period':      period,
            'races':       n,
            'wins':        s['wins'],
            'places':      s['places'],
            'strike_rate': round(s['wins']   / n * 100, 1) if n else 0,
            'place_rate':  round(s['places'] / n * 100, 1) if n else 0,
            'roi':         round(s['profit'] / (n * stake) * 100, 1) if n else 0,
            'profit':      round(s['profit'], 2),
        })

    return jsonify({'monthly': result_list})


@app.route("/api/data/ml-signal-agreement")
@login_required
def api_ml_signal_agreement():
    """Summarise races where Analyzer, PFAI and ML all rank the same runner first."""
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter = request.args.get('track', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    limit_param = request.args.get('limit', 'all')
    # SQL is centralized in _get_ml_top_selection_observations (eligible_races AS).
    # WHERE res.finish_position IS NOT NULL AND res.finish_position > 0 AND res.sp IS NOT NULL
    # ), agreed_picks AS equivalent is applied below by filtering analyzer_rank = pfai_rank = ml_rank = 1.
    # Do not filter on COALESCE(h.is_scratched, FALSE) = FALSE / horses.is_scratched; settled Result rows are canonical.
    # avg_winner_sp is included in the unpacked headline response.
    observations = _get_ml_top_selection_observations(track_filter, date_from, date_to, limit_param)
    triple = [o for o in observations if int(o.get('analyzer_rank') or 0) == 1 and int(o.get('pfai_rank') or 0) == 1 and o.get('pfai_score') is not None]
    dims = ['price_bracket', 'ml_score_bracket', 'ml_score_gap', 'field_size', 'jurisdiction', 'distance', 'day_of_week', 'market_rank', 'favourite_status']
    analysis = _build_ml_performance_breakdowns(triple, dims)
    headline = analysis['headline']
    # Maiden split: same agreement bets, with and without maiden races.
    is_maiden = lambda o: is_maiden_race(o.get('race_class'))
    maiden_split = {}
    for key, subset in (('without_maiden', [o for o in triple if not is_maiden(o)]),
                        ('maiden_only', [o for o in triple if is_maiden(o)])):
        perf = _blank_perf()
        for o in subset:
            _acc_perf(perf, o)
        maiden_split[key] = _finalise_perf(perf)
    latest_result_at = None
    return jsonify({
        **headline,
        'latest_result_at': latest_result_at,
        'analysis': analysis,
        'maiden_split': maiden_split,
        'backend_helper': '_get_ml_top_selection_observations + _build_ml_performance_breakdowns',
        'sql_logic': ML_BREAKDOWN_SQL_DESCRIPTION + '\nTriple agreement filter: analyzer_rank = 1, pfai_rank = 1, ml_rank = 1 on the same selected horse.',
        'handling_notes': ML_BREAKDOWN_SQL_DESCRIPTION,
        'filters_applied': {
            'track': track_filter or 'All tracks',
            'date_from': date_from or 'No start date',
            'date_to': date_to or 'No end date',
            'selection_limit': limit_param if limit_param == 'all' else int(limit_param) if str(limit_param).isdigit() else 200,
            'meeting_name_cutoff': 'Not applied',
            'canonical_logic': 'Settled runners with finish_position > 0, SP, ML score and PFAI score where Analyzer rank = PFAI rank = ML rank = 1',
        },
    })

@app.route("/api/data/pfai-analysis")
@login_required
def api_pfai_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    import re
    use_ml = request.args.get('source', '') == 'ml'

    from collections import defaultdict

    PFAI_RE = re.compile(
        r'Analyzer Score \(normalized\): ([\d.]+).*?'
        r'PFAI Score: ([\d.]+).*?'
        r'Final Blended Score: ([\d.]+)',
        re.DOTALL
    )

    # Pull only PFAI era records — filter at SQL level first
    rows = db.session.query(
        Meeting.id,
        Race.id,
        Race.race_number,
        Horse.horse_name,
        Prediction.score,
        Prediction.notes,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id     == Meeting.id
    ).join(Horse,      Horse.race_id       == Race.id
    ).join(Prediction, Prediction.horse_id == Horse.id
    ).join(Result,     Result.horse_id     == Horse.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Prediction.notes.like('%=== PFAI BLEND ===%')
    )
    if use_ml:
        rows = _filter_ml_predictions(rows)
    rows = rows.order_by(Meeting.uploaded_at.desc(), Race.id.desc()).all()

    # Group by race, parse blend scores from notes
    races = defaultdict(list)
    race_keys_ordered = []

    for meeting_id, race_id, race_num, horse_name, score, notes, finish_pos, sp in rows:
        key = (meeting_id, race_id)
        if key not in races:
            race_keys_ordered.append(key)

        match = PFAI_RE.search(notes or '')
        if not match:
            # Mark race as incomplete — will be excluded
            races[key].append(None)
            continue

        analyzer_norm = float(match.group(1))
        pfai_score    = float(match.group(2))
        blended_final = float(match.group(3))

        races[key].append({
            'horse_name':    horse_name,
            'analyzer_norm': analyzer_norm,
            'pfai_score':    pfai_score,
            'blended_final': blended_final,
            'finish_pos':    finish_pos,
            'sp':            sp or 0
        })

    # Exclude any race where even one horse is missing the blend block
    clean_race_keys = [
        k for k in race_keys_ordered
        if all(h is not None for h in races[k]) and len(races[k]) >= 2
    ]

    # ── WEIGHT SIMULATIONS ──────────────────────────────────────────────
    weightings = [
    ('100/0  (Pure Analyzer)', 1.0,   0.0  ),
    ('95/5',                   0.95,  0.05 ),
    ('90/10',                  0.9,   0.1  ),
    ('85/15',                  0.85,  0.15 ),
    ('80/20',                  0.8,   0.2  ),
    ('75/25',                  0.75,  0.25 ),
    ('70/30  (Current)',       0.7,   0.3  ),
    ('65/35',                  0.65,  0.35 ),
    ('60/40',                  0.6,   0.4  ),
    ('55/45',                  0.55,  0.45 ),
    ('50/50',                  0.5,   0.5  ),
    ('45/55',                  0.45,  0.55 ),
    ('40/60',                  0.4,   0.6  ),
    ('35/65',                  0.35,  0.65 ),
    ('30/70',                  0.3,   0.7  ),
    ('25/75',                  0.25,  0.75 ),
    ('20/80',                  0.2,   0.8  ),
    ('15/85',                  0.15,  0.85 ),
    ('10/90',                  0.1,   0.9  ),
    ('5/95',                   0.05,  0.95 ),
    ('0/100  (Pure PFAI)',     0.0,   1.0  ),
]

    stake = 10.0
    weight_results = {}

    for label, w_analyzer, w_pfai in weightings:
        races_count = 0
        wins        = 0
        profit      = 0.0
        winner_sps  = []

        for key in clean_race_keys:
            horses = races[key]

            # Simulate score for this weighting
            for h in horses:
                h['sim_score'] = (h['analyzer_norm'] * w_analyzer) + (h['pfai_score'] * w_pfai)

            top = max(horses, key=lambda x: x['sim_score'])
            races_count += 1

            if top['finish_pos'] == 1:
                wins += 1
                profit += (top['sp'] * stake - stake)
                if top['sp'] > 0:
                    winner_sps.append(top['sp'])
            else:
                profit -= stake

        weight_results[label] = {
            'races':        races_count,
            'wins':         wins,
            'strike_rate':  round(wins / races_count * 100, 1) if races_count else 0,
            'roi':          round(profit / (races_count * stake) * 100, 1) if races_count else 0,
            'profit':       round(profit, 2),
            'avg_winner_sp': round(sum(winner_sps) / len(winner_sps), 2) if winner_sps else 0,
        }

    # ── AGREEMENT + DISAGREEMENT ANALYSIS ─────────────────────────────
    analyzer_right = 0
    pfai_right     = 0
    both_wrong     = 0
    disagreements  = 0
    
    agree_races  = 0
    agree_wins   = 0
    agree_profit = 0.0
    agree_sps    = []

    for key in clean_race_keys:
        horses = races[key]

        analyzer_top = max(horses, key=lambda x: x['analyzer_norm'])
        pfai_top     = max(horses, key=lambda x: x['pfai_score'])
        blended_top  = max(horses, key=lambda x: x['blended_final'])

        if analyzer_top['horse_name'] == pfai_top['horse_name']:
            # Signals agree
            agree_races += 1
            if blended_top['finish_pos'] == 1:
                agree_wins += 1
                agree_profit += (blended_top['sp'] * stake - stake)
                if blended_top['sp'] > 0:
                    agree_sps.append(blended_top['sp'])
            else:
                agree_profit -= stake
        else:
            # Signals disagree
            disagreements += 1
            analyzer_won = analyzer_top['finish_pos'] == 1
            pfai_won     = pfai_top['finish_pos'] == 1

            if analyzer_won:
                analyzer_right += 1
            elif pfai_won:
                pfai_right += 1
            else:
                both_wrong += 1

    agree_strike  = round(agree_wins / agree_races * 100, 1) if agree_races else 0
    agree_roi     = round(agree_profit / (agree_races * stake) * 100, 1) if agree_races else 0
    agree_avg_sp  = round(sum(agree_sps) / len(agree_sps), 2) if agree_sps else 0

    disagreement_results = {
        'total_disagreements':  disagreements,
        'analyzer_right':       analyzer_right,
        'pfai_right':           pfai_right,
        'both_wrong':           both_wrong,
        'analyzer_right_pct':   round(analyzer_right / disagreements * 100, 1) if disagreements else 0,
        'pfai_right_pct':       round(pfai_right     / disagreements * 100, 1) if disagreements else 0,
        'both_wrong_pct':       round(both_wrong     / disagreements * 100, 1) if disagreements else 0,
        'agree_races':          agree_races,
        'agree_wins':           agree_wins,
        'agree_strike':         agree_strike,
        'agree_roi':            round(agree_roi, 1),
        'agree_profit':         round(agree_profit, 2),
        'agree_avg_sp':         agree_avg_sp,
    }

    # ── PFAI SCORE BAND ANALYSIS ────────────────────────────────────────
    # Does high PFAI confidence on the top blended pick produce better results?
    pfai_bands = {
        'Low (0-40)':   {'races': 0, 'wins': 0, 'profit': 0.0},
        'Mid (40-70)':  {'races': 0, 'wins': 0, 'profit': 0.0},
        'High (70-100)':{'races': 0, 'wins': 0, 'profit': 0.0},
    }

    for key in clean_race_keys:
        horses = races[key]
        # Use current blended score to identify top pick (as per live system)
        top = max(horses, key=lambda x: x['blended_final'])
        pfai = top['pfai_score']

        band = ('High (70-100)' if pfai >= 70 else 'Mid (40-70)' if pfai >= 40 else 'Low (0-40)')
        pfai_bands[band]['races'] += 1

        if top['finish_pos'] == 1:
            pfai_bands[band]['wins'] += 1
            pfai_bands[band]['profit'] += (top['sp'] * stake - stake)
        else:
            pfai_bands[band]['profit'] -= stake

    for band in pfai_bands.values():
        r = band['races']
        band['strike_rate'] = round(band['wins'] / r * 100, 1) if r else 0
        band['roi']         = round(band['profit'] / (r * stake) * 100, 1) if r else 0
        band['profit']      = round(band['profit'], 2)

    # ── OVERVIEW ────────────────────────────────────────────────────────
    total_horses = sum(len(races[k]) for k in clean_race_keys)

    return jsonify({
        'overview': {
            'total_horses': total_horses,
            'total_races':  len(clean_race_keys),
        },
        'weight_simulation': weight_results,
        'disagreements':     disagreement_results,
        'pfai_bands':        pfai_bands,
    })

@app.route("/api/data/combination-analysis")
@login_required
def api_combination_analysis():
    """
    Finds positive-ROI single factors across ALL horses (not just top picks),
    then identifies combinations of 2-5 factors that produce positive ROI.

    Purpose: discover what your scoring model is MISSING — factors that predict
    winners but aren't being weighted heavily enough in the analyzer.
    """
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    track_filter    = request.args.get('track', '')
    date_from       = request.args.get('date_from', '')
    date_to         = request.args.get('date_to', '')
    limit_param     = request.args.get('limit', 'all')
    min_appearances = int(request.args.get('min_appearances', 10))
    stake           = 10.0
    use_ml = request.args.get('source', '') == 'ml'

    # ── 1. Pull ALL horse rows across all races ────────────────────────────────
    q = db.session.query(
        Meeting.id,
        Meeting.meeting_name,
        Meeting.uploaded_at,
        Race.id.label('race_id'),
        Race.race_number,
        Race.distance,
        Race.race_class,
        Race.track_condition,
        Horse.id.label('horse_id'),
        Horse.horse_name,
        Horse.jockey,
        Horse.trainer,
        Horse.csv_data,
        Prediction.score,
        Prediction.ml_score,
        Prediction.win_probability,
        Prediction.predicted_odds,
        Prediction.notes,
        Result.finish_position,
        Result.sp
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        q = q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        q = q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        q = q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        q = _filter_ml_predictions(q)

    q = q.order_by(Meeting.uploaded_at.desc(), Race.id.desc())
    rows = q.all()

    from collections import defaultdict
    import itertools
    import re as _re

    # Group by race so we can apply the race limit
    races_map = defaultdict(list)
    race_keys_ordered = []
    for row in rows:
        key = (row.id, row.race_number)
        if key not in races_map:
            race_keys_ordered.append(key)
        races_map[key].append(row)

    if limit_param != 'all':
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_keys_ordered = race_keys_ordered[:limit]

    # Flatten back to only the horses in the limited race set
    all_horse_rows = []
    for key in race_keys_ordered:
        all_horse_rows.extend(races_map[key])

    # ── Notes cache — parse once per horse ────────────────────────────────────
    notes_cache = {}
    for row in all_horse_rows:
        notes_cache[row.horse_id] = parse_notes_components(row.notes or '')

    # ── 2. Helper functions ────────────────────────────────────────────────────
    def _accum(bucket, won, sp):
        bucket['races']  += 1
        bucket['wins']   += (1 if won else 0)
        bucket['profit'] += ((sp * stake - stake) if won else -stake)

    def empty_bucket():
        return {'races': 0, 'wins': 0, 'profit': 0.0}

    def _score_tier(s):
        if s >= 90: return '90-100'
        if s >= 80: return '80-89'
        if s >= 70: return '70-79'
        if s >= 60: return '60-69'
        if s >= 50: return '50-59'
        if s >= 40: return '40-49'
        if s >= 30: return '30-39'
        return '<30'

    def _dist_bucket(d):
        try:
            d = int(d)
        except (ValueError, TypeError):
            return None
        if d <= 1200: return 'Sprint (≤1200m)'
        if d <= 1500: return 'Short (1300-1500m)'
        if d <= 1700: return 'Mile (1550-1700m)'
        if d <= 2200: return 'Middle (1800-2200m)'
        return 'Staying (2400m+)'

    def _barrier_bucket(b):
        try:
            b = int(b)
        except (ValueError, TypeError):
            return None
        if b <= 3:  return '1-3'
        if b <= 6:  return '4-6'
        if b <= 9:  return '7-9'
        return '10+'

    def _days_bucket(days):
        if days is None:  return 'Unknown'
        if days == 0:     return 'First Start'
        if days <= 7:     return 'Quick Back-up (≤7d)'
        if days <= 14:    return 'Short (8-14d)'
        if days <= 21:    return 'Normal (15-21d)'
        if days <= 28:    return 'Normal (22-28d)'
        if days <= 44:    return 'Fresh (29-44d)'
        if days <= 59:    return 'Fresh (45-59d)'
        if days <= 89:    return 'Resuming (60-89d)'
        if days <= 119:   return 'Spell (90-119d)'
        if days <= 149:   return 'Spell (120-149d)'
        if days <= 199:   return 'Long Spell (150-199d)'
        if days <= 249:   return 'Long Spell (200-249d)'
        if days <= 364:   return 'Extended (250-364d)'
        return 'Extended (365d+)'

    def _weight_bucket(w):
        try:
            w = float(str(w).strip())
        except (ValueError, TypeError):
            return None
        if w <= 54:  return '54kg or less'
        if w <= 57:  return '55-57kg'
        if w <= 60:  return '58-60kg'
        return '61kg+'

    def _claim_bucket(c):
        try:
            c = float(str(c).strip())
        except (ValueError, TypeError):
            return None
        if c == 0:    return 'No Claim'
        if c <= 1.5:  return 'Claim 1-1.5kg'
        if c <= 3:    return 'Claim 2-3kg'
        return 'Claim 3kg+'

    def _form_price_bucket(p):
        try:
            p = float(str(p).strip())
        except (ValueError, TypeError):
            return None
        if p <= 2.0:   return 'Last Start Fav (≤$2)'
        if p <= 4.0:   return 'Last Start Favoured ($2-$4)'
        if p <= 8.0:   return 'Last Start Mid ($4-$8)'
        if p <= 15.0:  return 'Last Start Roughie ($8-$15)'
        return 'Last Start Long Shot ($15+)'

    def _weight_change_bucket(form_w, horse_w):
        try:
            fw = float(str(form_w).strip())
            hw = float(str(horse_w).strip())
            diff = hw - fw  # positive = carrying more today
        except (ValueError, TypeError):
            return None
        if diff <= -2:   return 'Weight Drop 2kg+'
        if diff < 0:     return 'Weight Drop <2kg'
        if diff == 0:    return 'Same Weight'
        if diff <= 2:    return 'Weight Rise <2kg'
        return 'Weight Rise 2kg+'

    def _track_from_name(meeting_name):
        if '_' in meeting_name:
            return meeting_name.split('_')[1]
        return meeting_name

    def _parse_days(row):
        csv_data = row.csv_data or {}
        raw = csv_data.get('days since last run', '') or csv_data.get('days_since_run', '')
        if raw:
            try:
                return int(float(str(raw).strip()))
            except (ValueError, TypeError):
                pass
        if row.notes:
            m = _re.search(r'(\d+)\s*days?\s*since\s*(last\s*)?run', row.notes, _re.IGNORECASE)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
        return None

    # ── 3. First pass: accumulate single-factor buckets across ALL horses ──────
    score_buckets         = defaultdict(empty_bucket)
    dist_buckets          = defaultdict(empty_bucket)
    cond_buckets          = defaultdict(empty_bucket)
    barrier_buckets       = defaultdict(empty_bucket)
    track_buckets         = defaultdict(empty_bucket)
    class_buckets         = defaultdict(empty_bucket)
    jockey_buckets        = defaultdict(empty_bucket)
    trainer_buckets       = defaultdict(empty_bucket)
    sire_buckets          = defaultdict(empty_bucket)
    dam_buckets           = defaultdict(empty_bucket)
    days_buckets          = defaultdict(empty_bucket)
    age_sex_buckets       = defaultdict(empty_bucket)
    age_buckets           = defaultdict(empty_bucket)
    sex_buckets           = defaultdict(empty_bucket)
    component_buckets     = defaultdict(empty_bucket)
    weight_buckets        = defaultdict(empty_bucket)
    claim_buckets         = defaultdict(empty_bucket)
    country_buckets       = defaultdict(empty_bucket)
    sex_restrict_buckets  = defaultdict(empty_bucket)
    weight_type_buckets   = defaultdict(empty_bucket)
    form_price_buckets    = defaultdict(empty_bucket)
    form_weight_buckets   = defaultdict(empty_bucket)
    weight_change_buckets = defaultdict(empty_bucket)

    for row in all_horse_rows:
        won      = row.finish_position == 1
        sp       = row.sp or 0
        csv_data = row.csv_data or {}

        # Score tier
        _accum(score_buckets[_score_tier((row.ml_score if use_ml else row.score) or 0)], won, sp)

        # Distance
        db_val = _dist_bucket(csv_data.get('distance') or row.distance)
        if db_val:
            _accum(dist_buckets[db_val], won, sp)

        # Track condition
        cond = row.track_condition or 'Unknown'
        _accum(cond_buckets[cond], won, sp)

        # Barrier
        bb = _barrier_bucket(csv_data.get('horse barrier') or csv_data.get('barrier'))
        if bb:
            _accum(barrier_buckets[bb], won, sp)

        # Track
        track = _track_from_name(row.meeting_name)
        _accum(track_buckets[track], won, sp)

        # Race class
        rc = row.race_class or 'Unknown'
        _accum(class_buckets[rc], won, sp)

        # Jockey
        j = (row.jockey or '').strip()
        if j:
            _accum(jockey_buckets[j], won, sp)

        # Trainer
        t = (row.trainer or '').strip()
        if t:
            _accum(trainer_buckets[t], won, sp)

        # Sire
        s = csv_data.get('horse sire', '').strip()
        if s:
            _accum(sire_buckets[s], won, sp)

        # Dam
        dam = csv_data.get('horse dam', '').strip()
        if dam:
            _accum(dam_buckets[dam], won, sp)

        # Days since run
        days = _parse_days(row)
        db_days = _days_bucket(days)
        if db_days:
            _accum(days_buckets[db_days], won, sp)

        # Age / Sex — combined and separate
        age = csv_data.get('horse age')
        sex = csv_data.get('horse sex', '').strip()
        if age and sex:
            _accum(age_sex_buckets[f"{age}yo {sex}"], won, sp)
        if age:
            _accum(age_buckets[f"{age}yo"], won, sp)
        if sex:
            _accum(sex_buckets[sex], won, sp)

        # Horse weight
        hw = csv_data.get('horse weight')
        wb = _weight_bucket(hw)
        if wb:
            _accum(weight_buckets[wb], won, sp)

        # Claiming allowance
        claim = csv_data.get('horse claim')
        cb = _claim_bucket(claim)
        if cb:
            _accum(claim_buckets[cb], won, sp)

        # Country
        country = csv_data.get('country', '').strip()
        if country:
            if country.upper() in ('AUS', 'AUSTRALIA'):
                country_label = 'AUS'
            elif country.upper() in ('NZ', 'NEW ZEALAND'):
                country_label = 'NZ'
            else:
                country_label = 'Other'
            _accum(country_buckets[country_label], won, sp)

        # Sex restrictions
        sex_restrict = csv_data.get('sex restrictions', '').strip()
        if sex_restrict:
            _accum(sex_restrict_buckets[sex_restrict], won, sp)

        # Weight type
        wt = csv_data.get('weight type', '').strip()
        if wt:
            _accum(weight_type_buckets[wt], won, sp)

        # Form price (last start market price)
        fp = csv_data.get('form price')
        fpb = _form_price_bucket(fp)
        if fpb:
            _accum(form_price_buckets[fpb], won, sp)

        # Form weight (last start weight carried)
        fw = csv_data.get('form weight')
        fwb = _weight_bucket(fw)
        if fwb:
            _accum(form_weight_buckets[fwb], won, sp)

        # Weight change (form weight vs today's horse weight)
        wcb = _weight_change_bucket(fw, hw)
        if wcb:
            _accum(weight_change_buckets[wcb], won, sp)

        # Components from notes
        for cname, val in notes_cache[row.horse_id].items():
            if val:
                _accum(component_buckets[cname], won, sp)

    # ── 4. Derive positive-ROI sets (min appearances to trust signal) ──────────
    def _positive_keys(bucket_dict, min_races=10):
        return {
            k for k, v in bucket_dict.items()
            if v['races'] >= min_races
            and (v['profit'] / (v['races'] * stake) * 100) > 0
        }

    pos_scores        = _positive_keys(score_buckets,         min_races=20)
    pos_dists         = _positive_keys(dist_buckets,          min_races=20)
    pos_conds         = _positive_keys(cond_buckets,          min_races=20)
    pos_barriers      = _positive_keys(barrier_buckets,       min_races=20)
    pos_tracks        = _positive_keys(track_buckets,         min_races=10)
    pos_classes       = _positive_keys(class_buckets,         min_races=10)
    pos_jockeys       = _positive_keys(jockey_buckets,        min_races=min_appearances)
    pos_trainers      = _positive_keys(trainer_buckets,       min_races=min_appearances)
    pos_sires         = _positive_keys(sire_buckets,          min_races=min_appearances)
    pos_dams          = _positive_keys(dam_buckets,           min_races=min_appearances)
    pos_days          = _positive_keys(days_buckets,          min_races=20)
    pos_age_sex       = _positive_keys(age_sex_buckets,       min_races=20)
    pos_age           = _positive_keys(age_buckets,           min_races=20)
    pos_sex           = _positive_keys(sex_buckets,           min_races=20)
    pos_components    = _positive_keys(component_buckets,     min_races=20)
    pos_weights       = _positive_keys(weight_buckets,        min_races=20)
    pos_claims        = _positive_keys(claim_buckets,         min_races=20)
    pos_countries     = _positive_keys(country_buckets,       min_races=20)
    pos_sex_restrict  = _positive_keys(sex_restrict_buckets,  min_races=20)
    pos_weight_types  = _positive_keys(weight_type_buckets,   min_races=20)
    pos_form_prices   = _positive_keys(form_price_buckets,    min_races=20)
    pos_form_weights  = _positive_keys(form_weight_buckets,   min_races=20)
    pos_weight_change = _positive_keys(weight_change_buckets, min_races=20)

    # ── 5. Tag every horse with its positive factors ───────────────────────────
    tagged_horses = []

    for row in all_horse_rows:
        won      = row.finish_position == 1
        sp       = row.sp or 0
        csv_data = row.csv_data or {}
        factors  = set()

        # Score tier
        st = _score_tier((row.ml_score if use_ml else row.score) or 0)
        if st in pos_scores:
            factors.add(f"{'ML Score' if use_ml else 'Score'}: {st}")

        # Distance
        db_val = _dist_bucket(csv_data.get('distance') or row.distance)
        if db_val and db_val in pos_dists:
            factors.add(f"Distance: {db_val}")

        # Track condition
        cond = row.track_condition or 'Unknown'
        if cond in pos_conds:
            factors.add(f"Condition: {cond}")

        # Barrier
        bb = _barrier_bucket(csv_data.get('horse barrier') or csv_data.get('barrier'))
        if bb and bb in pos_barriers:
            factors.add(f"Barrier: {bb}")

        # Track
        track = _track_from_name(row.meeting_name)
        if track in pos_tracks:
            factors.add(f"Track: {track}")

        # Race class
        rc = row.race_class or 'Unknown'
        if rc in pos_classes:
            factors.add(f"Class: {rc}")

        # Days since run
        days = _parse_days(row)
        db_days = _days_bucket(days)
        if db_days and db_days in pos_days:
            factors.add(f"Days: {db_days}")

        # Jockey
        j = (row.jockey or '').strip()
        if j and j in pos_jockeys:
            factors.add(f"Jockey: {j}")

        # Trainer
        t = (row.trainer or '').strip()
        if t and t in pos_trainers:
            factors.add(f"Trainer: {t}")

        # Sire
        s = csv_data.get('horse sire', '').strip()
        if s and s in pos_sires:
            factors.add(f"Sire: {s}")

        # Dam
        dam = csv_data.get('horse dam', '').strip()
        if dam and dam in pos_dams:
            factors.add(f"Dam: {dam}")

        # Age / Sex — combined and separate
        age = csv_data.get('horse age')
        sex = csv_data.get('horse sex', '').strip()
        if age and sex:
            agesex = f"{age}yo {sex}"
            if agesex in pos_age_sex:
                factors.add(f"AgeSex: {agesex}")
        if age and f"{age}yo" in pos_age:
            factors.add(f"Age: {age}yo")
        if sex and sex in pos_sex:
            factors.add(f"Sex: {sex}")

        # Horse weight
        hw = csv_data.get('horse weight')
        wb = _weight_bucket(hw)
        if wb and wb in pos_weights:
            factors.add(f"Weight: {wb}")

        # Claiming allowance
        claim = csv_data.get('horse claim')
        cb = _claim_bucket(claim)
        if cb and cb in pos_claims:
            factors.add(f"Claim: {cb}")

        # Country
        country = csv_data.get('country', '').strip()
        if country:
            if country.upper() in ('AUS', 'AUSTRALIA'):
                country_label = 'AUS'
            elif country.upper() in ('NZ', 'NEW ZEALAND'):
                country_label = 'NZ'
            else:
                country_label = 'Other'
            if country_label in pos_countries:
                factors.add(f"Country: {country_label}")

        # Sex restrictions
        sex_restrict = csv_data.get('sex restrictions', '').strip()
        if sex_restrict and sex_restrict in pos_sex_restrict:
            factors.add(f"SexRestrict: {sex_restrict}")

        # Weight type
        wt = csv_data.get('weight type', '').strip()
        if wt and wt in pos_weight_types:
            factors.add(f"WeightType: {wt}")

        # Form price
        fp = csv_data.get('form price')
        fpb = _form_price_bucket(fp)
        if fpb and fpb in pos_form_prices:
            factors.add(f"FormPrice: {fpb}")

        # Form weight
        fw = csv_data.get('form weight')
        fwb = _weight_bucket(fw)
        if fwb and fwb in pos_form_weights:
            factors.add(f"FormWeight: {fwb}")

        # Weight change
        wcb = _weight_change_bucket(fw, hw)
        if wcb and wcb in pos_weight_change:
            factors.add(f"WeightChange: {wcb}")

        # Components
        for cname, val in notes_cache[row.horse_id].items():
            if val and cname in pos_components:
                factors.add(f"Component: {cname}")

        if len(factors) >= 2:
            tagged_horses.append({
                'factors': factors,
                'won':     won,
                'sp':      sp,
                'horse':   row.horse_name,
            })

    # ── 6. Count all 2, 3, 4 and 5 factor combinations ────────────────────────
    # This runs ~800 times per runner, so count runs in bulk with Counter
    # and track wins and returns for winners only. Profit is rebuilt below as
    # (winners' returns) - (stake per losing run).
    from collections import Counter
    combo_races      = Counter()
    combo_wins       = Counter()
    combo_win_profit = defaultdict(float)

    for horse in tagged_horses:
        factors = sorted(horse['factors'])
        # Cap to 12 most specific factors to avoid combinatorial explosion
        if len(factors) > 12:
            priority = [f for f in factors if any(f.startswith(p) for p in (
                'Component:', 'Jockey:', 'Trainer:', 'Sire:', 'Dam:', 'AgeSex:', 'FormPrice:'
            ))]
            generic  = [f for f in factors if f not in priority]
            factors  = (priority + generic)[:12]

        combos = itertools.chain(
            itertools.combinations(factors, 2),
            itertools.combinations(factors, 3),
            itertools.combinations(factors, 4),
        )
        if horse['won']:
            combos = list(combos)
            win_profit = horse['sp'] * stake - stake
            combo_wins.update(combos)
            for combo in combos:
                combo_win_profit[combo] += win_profit
        combo_races.update(combos)

    # ── 7. Filter: positive ROI, tiered minimum appearances, sort by ROI ───────
    # A combo with no winners can't show a profit, so it is skipped.
    results_list = []
    for combo, n in combo_races.items():
        wins = combo_wins.get(combo)
        if not wins:
            continue
        factor_count = len(combo)
        min_n        = {2: 10, 3: 10, 4: 15, 5: 20}.get(factor_count, 10)
        if n < min_n:
            continue
        profit = combo_win_profit[combo] - stake * (n - wins)
        roi = profit / (n * stake) * 100
        if roi <= 0:
            continue
        sr = wins / n * 100
        results_list.append({
            'factors':      list(combo),
            'factor_count': factor_count,
            'races':        n,
            'wins':         wins,
            'strike_rate':  round(sr, 1),
            'roi':          round(roi, 1),
            'profit':       round(profit, 2),
        })

    # Sort: highest factor count first, then by ROI descending
    results_list.sort(key=lambda x: (-x['factor_count'], -x['roi']))
    results_list = results_list[:300]

    # ── 7b. Hidden edge combinations ──────────────────────────────────────────
    # Tag every horse with ALL factors regardless of individual ROI
    # Then find pairs/triples that flip positive despite both being negative alone
    all_neg_tagged = []

    for row in all_horse_rows:
        won      = row.finish_position == 1
        sp       = row.sp or 0
        csv_data = row.csv_data or {}
        factors  = set()

        # Score tier — tag all
        factors.add(f"{'ML Score' if use_ml else 'Score'}: {_score_tier((row.ml_score if use_ml else row.score) or 0)}")

        # Distance
        db_val = _dist_bucket(csv_data.get('distance') or row.distance)
        if db_val:
            factors.add(f"Distance: {db_val}")

        # Track condition
        factors.add(f"Condition: {row.track_condition or 'Unknown'}")

        # Barrier
        bb = _barrier_bucket(csv_data.get('horse barrier') or csv_data.get('barrier'))
        if bb:
            factors.add(f"Barrier: {bb}")

        # Track
        factors.add(f"Track: {_track_from_name(row.meeting_name)}")

        # Race class
        factors.add(f"Class: {row.race_class or 'Unknown'}")

        # Days since run
        days = _parse_days(row)
        db_days = _days_bucket(days)
        if db_days:
            factors.add(f"Days: {db_days}")

        # Jockey
        j = (row.jockey or '').strip()
        if j:
            factors.add(f"Jockey: {j}")

        # Trainer
        t = (row.trainer or '').strip()
        if t:
            factors.add(f"Trainer: {t}")

        # Sire
        s = csv_data.get('horse sire', '').strip()
        if s:
            factors.add(f"Sire: {s}")

        # Age / Sex
        age = csv_data.get('horse age')
        sex = csv_data.get('horse sex', '').strip()
        if age and sex:
            factors.add(f"AgeSex: {age}yo {sex}")
        if age:
            factors.add(f"Age: {age}yo")
        if sex:
            factors.add(f"Sex: {sex}")

        # Weight
        hw = csv_data.get('horse weight')
        wb = _weight_bucket(hw)
        if wb:
            factors.add(f"Weight: {wb}")

        # Claim
        claim = csv_data.get('horse claim')
        cb = _claim_bucket(claim)
        if cb:
            factors.add(f"Claim: {cb}")

        # Country
        country = csv_data.get('country', '').strip()
        if country:
            if country.upper() in ('AUS', 'AUSTRALIA'):
                factors.add('Country: AUS')
            elif country.upper() in ('NZ', 'NEW ZEALAND'):
                factors.add('Country: NZ')
            else:
                factors.add('Country: Other')

        # Weight type
        wt = csv_data.get('weight type', '').strip()
        if wt:
            factors.add(f"WeightType: {wt}")

        # Form price
        fp = csv_data.get('form price')
        fpb = _form_price_bucket(fp)
        if fpb:
            factors.add(f"FormPrice: {fpb}")

        # Weight change
        fw = csv_data.get('form weight')
        wcb = _weight_change_bucket(fw, hw)
        if wcb:
            factors.add(f"WeightChange: {wcb}")

        # Components — tag all regardless of ROI
        for cname, val in notes_cache[row.horse_id].items():
            if val:
                factors.add(f"Component: {cname}")

        # Cap to 15 factors to avoid explosion
        if len(factors) > 15:
            priority = [f for f in factors if any(f.startswith(p) for p in (
                'Component:', 'Jockey:', 'Trainer:', 'Sire:', 'AgeSex:', 'FormPrice:'
            ))]
            generic  = [f for f in factors if f not in priority]
            factors  = set((priority + generic)[:15])

        all_neg_tagged.append({
            'factors': factors,
            'won':     won,
            'sp':      sp,
        })

    # Build single factor ROI lookup across ALL factors
    all_single_buckets = defaultdict(lambda: {'races': 0, 'wins': 0, 'profit': 0.0})
    for horse in all_neg_tagged:
        won    = horse['won']
        sp     = horse['sp']
        profit = (sp * stake - stake) if won else -stake
        for f in horse['factors']:
            all_single_buckets[f]['races']  += 1
            all_single_buckets[f]['wins']   += 1 if won else 0
            all_single_buckets[f]['profit'] += profit

    # Identify factors that are NOT positive ROI individually (negative or neutral)
    def _is_not_positive(factor):
        b = all_single_buckets[factor]
        if b['races'] < 20:
            return True  # too small to trust — treat as non-positive
        roi = b['profit'] / (b['races'] * stake) * 100
        return roi <= 0

    # Count all pairs and triples across all_neg_tagged
    hidden_combo_stats = defaultdict(lambda: {'races': 0, 'wins': 0, 'profit': 0.0})

    for horse in all_neg_tagged:
        factors = sorted(horse['factors'])
        won     = horse['won']
        sp      = horse['sp']
        profit  = (sp * stake - stake) if won else -stake

        # Only count pairs where BOTH factors are individually non-positive,
        # so drop the positive ones before pairing (order is kept).
        non_positive = [f for f in factors if _is_not_positive(f)]
        win = 1 if won else 0
        for pair in itertools.combinations(non_positive, 2):
            stats = hidden_combo_stats[pair]
            stats['races']  += 1
            stats['wins']   += win
            stats['profit'] += profit

    # Filter: 50+ races, positive ROI, sort by ROI
    hidden_list = []
    for combo, stats in hidden_combo_stats.items():
        n = stats['races']
        if n < 50:
            continue
        roi = stats['profit'] / (n * stake) * 100
        if roi <= 0:
            continue
        sr = stats['wins'] / n * 100
        hidden_list.append({
            'factors':      list(combo),
            'factor_count': len(combo),
            'races':        n,
            'wins':         stats['wins'],
            'strike_rate':  round(sr, 1),
            'roi':          round(roi, 1),
            'profit':       round(stats['profit'], 2),
        })

    hidden_list.sort(key=lambda x: (-x['factor_count'], -x['roi']))
    hidden_list = hidden_list[:200]

    # ── 8. Pace angle analysis (bypasses positive ROI gate entirely) ──────────
    leader_patterns = {
        'Sprint':  'Running Position - Leader Sprint',
        'Mile':    'Running Position - Leader Mile',
        'Middle':  'Running Position - Leader Middle',
        'Staying': 'Running Position - Leader Staying',
    }
    narrow_loss_patterns = [
        'Last Start - Narrow Loss (≤1L)',
        'Last Start - Close Loss 2nd (1-2L)',
        'Last Start - Close Loss 3rd (1-2L)',
        'Last Start - Competitive Effort (≤3L)',
    ]

    def _empty_pace():
        return {'races': 0, 'wins': 0, 'profit': 0.0}

    pace_buckets = {
        'leader_only':      _empty_pace(),
        'narrow_loss_only': _empty_pace(),
        'both':             _empty_pace(),
        'neither':          _empty_pace(),
        'both_sprint':      _empty_pace(),
        'both_mile':        _empty_pace(),
        'both_middle':      _empty_pace(),
        'both_staying':     _empty_pace(),
    }

    for row in all_horse_rows:
        won    = row.finish_position == 1
        sp     = row.sp or 0
        profit = (sp * stake - stake) if won else -stake
        comps  = notes_cache[row.horse_id]

        is_leader      = any(p in comps for p in leader_patterns.values())
        is_narrow_loss = any(p in comps for p in narrow_loss_patterns)

        if is_leader and is_narrow_loss:
            key = 'both'
        elif is_leader:
            key = 'leader_only'
        elif is_narrow_loss:
            key = 'narrow_loss_only'
        else:
            key = 'neither'

        pace_buckets[key]['races']  += 1
        pace_buckets[key]['wins']   += 1 if won else 0
        pace_buckets[key]['profit'] += profit

        # Distance sub-breakdown — only for 'both'
        if is_leader and is_narrow_loss:
            for dist_label, pattern in leader_patterns.items():
                if pattern in comps:
                    sub_key = f'both_{dist_label.lower()}'
                    pace_buckets[sub_key]['races']  += 1
                    pace_buckets[sub_key]['wins']   += 1 if won else 0
                    pace_buckets[sub_key]['profit'] += profit

    def _fmt_pace(b, min_races=0):
        n = b['races']
        if n < min_races:
            return None
        if n == 0:
            return {'races': 0, 'wins': 0, 'strike_rate': 0, 'roi': 0, 'profit': 0}
        return {
            'races':       n,
            'wins':        b['wins'],
            'strike_rate': round(b['wins'] / n * 100, 1),
            'roi':         round(b['profit'] / (n * stake) * 100, 1),
            'profit':      round(b['profit'], 2),
        }

    pace_angle = {
        # These four always show regardless of sample size
        'leader_only':      _fmt_pace(pace_buckets['leader_only']),
        'narrow_loss_only': _fmt_pace(pace_buckets['narrow_loss_only']),
        'both':             _fmt_pace(pace_buckets['both']),
        'neither':          _fmt_pace(pace_buckets['neither']),
        # Distance sub-buckets only show if 50+ races
        'both_sprint':      _fmt_pace(pace_buckets['both_sprint'],  min_races=50),
        'both_mile':        _fmt_pace(pace_buckets['both_mile'],    min_races=50),
        'both_middle':      _fmt_pace(pace_buckets['both_middle'],  min_races=50),
        'both_staying':     _fmt_pace(pace_buckets['both_staying'], min_races=50),
    }

    import gc
    gc.collect()
    db.session.expunge_all()
    db.session.remove()

    return jsonify({
        'combinations':          results_list,
        'hidden_edges':          hidden_list,
        'total_found':           len(results_list),
        'total_horses_analysed': len(all_horse_rows),
        'pace_angle':            pace_angle,
        'positive_single_factors': {
            'score_tiers':   sorted(pos_scores),
            'distances':     sorted(pos_dists),
            'conditions':    sorted(pos_conds),
            'barriers':      sorted(pos_barriers),
            'tracks':        sorted(pos_tracks),
            'classes':       sorted(pos_classes),
            'days_buckets':  sorted(pos_days),
            'jockeys':       sorted(pos_jockeys),
            'trainers':      sorted(pos_trainers),
            'sires':         sorted(pos_sires),
            'dams':          sorted(pos_dams),
            'age_sex':       sorted(pos_age_sex),
            'ages':          sorted(pos_age),
            'sexes':         sorted(pos_sex),
            'components':    sorted(pos_components),
            'weights':       sorted(pos_weights),
            'claims':        sorted(pos_claims),
            'countries':     sorted(pos_countries),
            'sex_restrict':  sorted(pos_sex_restrict),
            'weight_types':  sorted(pos_weight_types),
            'form_prices':   sorted(pos_form_prices),
            'form_weights':  sorted(pos_form_weights),
            'weight_change': sorted(pos_weight_change),
        }
    })

# ----- ML Data Export Route -----
@app.route("/data/export")
@login_required
def export_ml_data():
    """Export all race data with parsed scoring components AND raw CSV data for ML analysis"""
    if not current_user.is_admin:
        flash('Access denied. Admin privileges required to download ML training data.', 'error')
        return redirect(url_for('history'))
    import csv
    from io import StringIO
    from flask import make_response

    track_filter     = request.args.get('track', '')
    min_score_filter = request.args.get('min_score', type=float)
    date_from        = request.args.get('date_from', '')
    date_to          = request.args.get('date_to', '')

    base_query = db.session.query(
        Meeting.date,
        Meeting.meeting_name,
        Race.race_number,
        Race.distance,
        Race.race_class,
        Race.track_condition,
        Horse.id,
        Horse.horse_name,
        Horse.barrier,
        Horse.weight,
        Horse.jockey,
        Horse.trainer,
        Horse.form,
        Horse.csv_data,
        Prediction.score,
        Prediction.predicted_odds,
        Prediction.win_probability,
        Prediction.notes,
        Result.finish_position,
        Result.sp
    ).join(Race,       Horse.race_id        == Race.id)\
     .join(Meeting,    Race.meeting_id      == Meeting.id)\
     .join(Prediction, Horse.id             == Prediction.horse_id)\
     .join(Result,     Horse.id             == Result.horse_id)\
     .filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        base_query = base_query.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        base_query = base_query.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        base_query = base_query.filter(Meeting.uploaded_at <= date_to)

    query_results = base_query.order_by(Meeting.date.desc(), Race.race_number.asc()).limit(50000).all()

    # First pass: collect all unique CSV field names
    all_csv_fields = set()
    for row in query_results:
        csv_data = row[13]
        if csv_data and isinstance(csv_data, dict):
            all_csv_fields.update(csv_data.keys())
    csv_field_names = sorted(list(all_csv_fields))

    si = StringIO()
    writer = csv.writer(si)

    component_columns = [
        # Form
        'ran_places',
        # Jockey
        'jockey_elite', 'jockey_strong', 'jockey_profitable', 'jockey_poor',
        # Trainer
        'trainer_elite', 'trainer_strong', 'trainer_profitable', 'trainer_poor',
        # Track record
        'track_win_exceptional', 'track_win_strong', 'track_win_good', 'track_win_moderate', 'track_win_low',
        'track_no_wins', 'track_no_runs',
        'track_podium_elite', 'track_podium_excellent', 'track_podium_strong', 'track_podium_good',
        'track_podium_moderate', 'track_poor',
        # Track+Distance
        'td_win_exceptional', 'td_win_strong', 'td_win_good', 'td_win_moderate', 'td_win_low',
        'td_no_wins', 'td_no_runs',
        'td_podium_elite', 'td_podium_excellent', 'td_podium_strong', 'td_podium_good',
        'td_podium_moderate', 'td_poor',
        # Distance record
        'dist_win_exceptional', 'dist_win_strong', 'dist_win_good', 'dist_win_moderate', 'dist_win_low',
        'dist_no_wins', 'dist_no_runs',
        'dist_podium_elite', 'dist_podium_excellent', 'dist_podium_strong', 'dist_podium_good',
        'dist_podium_moderate', 'dist_poor',
        # Condition
        'cond_win_exceptional', 'cond_win_strong', 'cond_win_good', 'cond_win_moderate', 'cond_win_low',
        'cond_no_wins', 'cond_no_runs',
        'cond_podium_elite', 'cond_podium_excellent', 'cond_podium_strong', 'cond_podium_good',
        'cond_podium_moderate', 'cond_poor',
        # Distance change
        'dist_change_step_up_large', 'dist_change_step_up_moderate',
        'dist_change_drop_large', 'dist_change_drop_moderate',
        # Class change
        'class_drop', 'class_rise',
        # Last start
        'ls_dominant_win', 'ls_comfortable_win', 'ls_narrow_win', 'ls_photo_win',
        'ls_narrow_loss', 'ls_close_loss_2nd', 'ls_close_loss_3rd',
        'ls_competitive_effort', 'ls_beaten_clearly', 'ls_beaten_badly',
        'ls_well_beaten_class_drop', 'ls_beaten_dropping', 'ls_beaten_clearly_dropping',
        'ls_well_beaten', 'ls_demolished',
        # Days since run
        'days_quick_backup', 'days_fresh_return', 'days_too_fresh_200',
        'days_too_fresh_250', 'days_too_fresh_1yr',
        # Form price
        'form_price_very_short', 'form_price_short', 'form_price_backed',
        'form_price_slight_value', 'form_price_outsider',
        # First/Second up
        'first_up_winner', 'first_up_podium', 'second_up_winner', 'second_up_podium',
        'first_up_undefeated', 'second_up_undefeated', 'spell_unclear',
        # Weight vs field
        'weight_well_below', 'weight_below', 'weight_slightly_below', 'weight_marginally_below',
        'weight_near_avg', 'weight_marginally_above', 'weight_above',
        'weight_well_above_2kg', 'weight_well_above_3kg',
        # Weight change
        'weight_dropped_3kg', 'weight_dropped_2kg', 'weight_dropped_1kg',
        'weight_up_1kg', 'weight_up_2kg', 'weight_up_3kg',
        # Career win rate
        'career_win_elite', 'career_win_strong', 'career_win_poor',
        # Age/Sex
        'age_5yo_entire', 'age_8yo_mare', 'age_3yo', 'age_4yo',
        'age_5yo_mare_penalty', 'age_67yo_mare_penalty',
        'age_78yo_penalty', 'age_9yo_penalty', 'age_10yo_penalty',
        'age_11yo_penalty', 'age_12yo_penalty', 'age_13yo_penalty',
        # Colt
        'colt_3yo', 'colt_base', 'colt_fast_sectional',
        # Sire
        'sire_elite_roi', 'sire_strong_roi', 'sire_positive_roi', 'sire_negative_roi',
        # Specialist
        'specialist_undefeated_td', 'specialist_undefeated_track',
        'specialist_undefeated_dist', 'specialist_undefeated_cond',
        'specialist_podium_td', 'specialist_podium_track',
        'specialist_podium_dist', 'specialist_podium_cond',
        # Historical sectionals
        'sectional_weighted_avg', 'sectional_best_recent',
        'sectional_consistency_excellent', 'sectional_consistency_good',
        'sectional_consistency_fair', 'sectional_consistency_poor',
        # API sectionals
        'api_200m_elite', 'api_200m_very_good', 'api_200m_good', 'api_200m_average', 'api_200m_poor',
        'api_400m_elite', 'api_400m_very_good', 'api_400m_good', 'api_400m_average', 'api_400m_poor',
        'api_600m_elite', 'api_600m_very_good', 'api_600m_good', 'api_improving_trend',
        # Running position
        'pos_leader_sprint', 'pos_onpace_sprint', 'pos_midfield_sprint', 'pos_backmarker_sprint',
        'pos_leader_mile', 'pos_onpace_mile', 'pos_midfield_mile', 'pos_backmarker_mile',
        'pos_leader_middle', 'pos_onpace_middle', 'pos_midfield_middle', 'pos_backmarker_middle',
        'pos_leader_staying', 'pos_onpace_staying', 'pos_midfield_staying', 'pos_backmarker_staying',
        # Pace angle
        'pace_sprint_leader_rundown',
        # Interstate state move
        'interstate_nsw_act_qld', 'interstate_vic_nsw_act', 'interstate_nsw_act_vic',
        'interstate_vic_sa', 'interstate_qld_nsw_act', 'interstate_sa_vic',
        'interstate_vic_qld', 'interstate_nsw_act_sa', 'interstate_qld_vic',
        'interstate_vic_tas', 'interstate_tas_vic', 'interstate_vic_wa',
        'interstate_unknown', 'interstate_same_state',
        # Hidden edges
        'hidden_short_price_competitive', 'hidden_600m_elite_marginally_below',
        'hidden_400m_elite_competitive', 'hidden_400m_elite_marginally_below',
        'hidden_600m_elite_competitive', 'hidden_condition_win_narrow_win',
        'hidden_short_price_slightly_below', 'hidden_short_price_best_sectional',
        # PFAI
        'pfai_90plus', 'pfai_80_89', 'pfai_70_79', 'pfai_60_69', 'pfai_sub60',
        # Market expectation
        'me_best_in_field', 'me_chronic_over', 'me_strong_over', 'me_moderate_out', 'me_above_avg',
        'me_worst_in_field', 'me_chronic_under', 'me_significant_under', 'me_mild_under',
        'me_below_avg', 'me_neutral',
    ]

    header = [
        'date', 'meeting_name', 'track', 'race_number', 'distance', 'race_class', 'track_condition',
        'horse_name', 'barrier', 'weight', 'jockey', 'trainer', 'form',
        'total_score', 'predicted_odds', 'win_probability',
        'finish_position', 'sp', 'won', 'placed', 'roi',
    ] + component_columns + csv_field_names

    writer.writerow(header)

    for row in query_results:
        date, meeting_name, race_num, distance, race_class, track_cond, \
        horse_id, horse_name, barrier, weight, jockey, trainer, form, csv_data, \
        score, pred_odds, win_prob, notes, finish_pos, sp = row

        track = ''
        if meeting_name:
            if '_' in meeting_name:
                parts = meeting_name.split('_')
                track = parts[1] if len(parts) > 1 else meeting_name
            else:
                track = meeting_name

        date_str = date.strftime('%Y-%m-%d') if date else ''

        try:
            pred_odds_clean = str(pred_odds or '').replace('$', '').strip()
        except:
            pred_odds_clean = ''

        won    = 1 if finish_pos == 1 else 0
        placed = 1 if finish_pos <= 3 else 0

        try:
            roi = ((float(sp) - 1) * 100) if (finish_pos == 1 and sp) else -100
        except (ValueError, TypeError):
            roi = -100

        components = parse_notes_components(notes or '')

        component_values = {
            'ran_places':                         components.get('Ran Places', 0),
            'jockey_elite':                       components.get('Jockey - Elite (50%+ ROI)', 0),
            'jockey_strong':                      components.get('Jockey - Strong Value (20-50% ROI)', 0),
            'jockey_profitable':                  components.get('Jockey - Profitable (0-20% ROI)', 0),
            'jockey_poor':                        components.get('Jockey - Poor Value', 0),
            'trainer_elite':                      components.get('Trainer - Elite (50%+ ROI)', 0),
            'trainer_strong':                     components.get('Trainer - Strong Value (20-50% ROI)', 0),
            'trainer_profitable':                 components.get('Trainer - Profitable (0-20% ROI)', 0),
            'trainer_poor':                       components.get('Trainer - Poor Value', 0),
            'track_win_exceptional':              components.get('Track Win Rate - Exceptional (51%+)', 0),
            'track_win_strong':                   components.get('Track Win Rate - Strong (36-50%)', 0),
            'track_win_good':                     components.get('Track Win Rate - Good (26-35%)', 0),
            'track_win_moderate':                 components.get('Track Win Rate - Moderate (16-25%)', 0),
            'track_win_low':                      components.get('Track Win Rate - Low (1-15%)', 0),
            'track_no_wins':                      components.get('Track Win Rate - No Wins', 0),
            'track_no_runs':                      components.get('Track - No Runs', 0),
            'track_podium_elite':                 components.get('Track Podium Rate - Elite (85%+)', 0),
            'track_podium_excellent':             components.get('Track Podium Rate - Excellent (70-84%)', 0),
            'track_podium_strong':                components.get('Track Podium Rate - Strong (55-69%)', 0),
            'track_podium_good':                  components.get('Track Podium Rate - Good (40-54%)', 0),
            'track_podium_moderate':              components.get('Track Podium Rate - Moderate (25-39%)', 0),
            'track_poor':                         components.get('Track - Poor Performance', 0),
            'td_win_exceptional':                 components.get('Track+Distance Win Rate - Exceptional', 0),
            'td_win_strong':                      components.get('Track+Distance Win Rate - Strong', 0),
            'td_win_good':                        components.get('Track+Distance Win Rate - Good', 0),
            'td_win_moderate':                    components.get('Track+Distance Win Rate - Moderate', 0),
            'td_win_low':                         components.get('Track+Distance Win Rate - Low', 0),
            'td_no_wins':                         components.get('Track+Distance Win Rate - No Wins', 0),
            'td_no_runs':                         components.get('Track+Distance - No Runs', 0),
            'td_podium_elite':                    components.get('Track+Distance Podium Rate - Elite', 0),
            'td_podium_excellent':                components.get('Track+Distance Podium Rate - Excellent', 0),
            'td_podium_strong':                   components.get('Track+Distance Podium Rate - Strong', 0),
            'td_podium_good':                     components.get('Track+Distance Podium Rate - Good', 0),
            'td_podium_moderate':                 components.get('Track+Distance Podium Rate - Moderate', 0),
            'td_poor':                            components.get('Track+Distance - Poor Performance', 0),
            'dist_win_exceptional':               components.get('Distance Win Rate - Exceptional (51%+)', 0),
            'dist_win_strong':                    components.get('Distance Win Rate - Strong (36-50%)', 0),
            'dist_win_good':                      components.get('Distance Win Rate - Good (26-35%)', 0),
            'dist_win_moderate':                  components.get('Distance Win Rate - Moderate (16-25%)', 0),
            'dist_win_low':                       components.get('Distance Win Rate - Low (1-15%)', 0),
            'dist_no_wins':                       components.get('Distance Win Rate - No Wins', 0),
            'dist_no_runs':                       components.get('Distance - No Runs', 0),
            'dist_podium_elite':                  components.get('Distance Podium Rate - Elite (85%+)', 0),
            'dist_podium_excellent':              components.get('Distance Podium Rate - Excellent (70-84%)', 0),
            'dist_podium_strong':                 components.get('Distance Podium Rate - Strong (55-69%)', 0),
            'dist_podium_good':                   components.get('Distance Podium Rate - Good (40-54%)', 0),
            'dist_podium_moderate':               components.get('Distance Podium Rate - Moderate (25-39%)', 0),
            'dist_poor':                          components.get('Distance - Poor Performance', 0),
            'cond_win_exceptional':               components.get('Condition Win Rate - Exceptional (51%+)', 0),
            'cond_win_strong':                    components.get('Condition Win Rate - Strong (36-50%)', 0),
            'cond_win_good':                      components.get('Condition Win Rate - Good (26-35%)', 0),
            'cond_win_moderate':                  components.get('Condition Win Rate - Moderate (16-25%)', 0),
            'cond_win_low':                       components.get('Condition Win Rate - Low (1-15%)', 0),
            'cond_no_wins':                       components.get('Condition Win Rate - No Wins', 0),
            'cond_no_runs':                       components.get('Condition - No Runs', 0),
            'cond_podium_elite':                  components.get('Condition Podium Rate - Elite (85%+)', 0),
            'cond_podium_excellent':              components.get('Condition Podium Rate - Excellent (70-84%)', 0),
            'cond_podium_strong':                 components.get('Condition Podium Rate - Strong (55-69%)', 0),
            'cond_podium_good':                   components.get('Condition Podium Rate - Good (40-54%)', 0),
            'cond_podium_moderate':               components.get('Condition Podium Rate - Moderate (25-39%)', 0),
            'cond_poor':                          components.get('Condition - Poor Performance', 0),
            'dist_change_step_up_large':          components.get('Distance Change - Step Up Large (400m+)', 0),
            'dist_change_step_up_moderate':       components.get('Distance Change - Step Up Moderate (200-400m)', 0),
            'dist_change_drop_large':             components.get('Distance Change - Drop Back Large (400m+)', 0),
            'dist_change_drop_moderate':          components.get('Drop back in distance (200-400m)', components.get('Distance Change - Drop Back Moderate (200-400m)', 0)),
            'class_drop':                         components.get('Class Drop', 0),
            'class_rise':                         components.get('Class Rise', 0),
            'ls_dominant_win':                    components.get('Last Start - Dominant Win (5L+)', 0),
            'ls_comfortable_win':                 components.get('Last Start - Comfortable Win (2-5L)', 0),
            'ls_narrow_win':                      components.get('Last Start - Narrow Win (0.5-2L)', 0),
            'ls_photo_win':                       components.get('Last Start - Photo Win (<0.5L)', 0),
            'ls_narrow_loss':                     components.get('Last Start - Narrow Loss (≤1L)', 0),
            'ls_close_loss_2nd':                  components.get('Last Start - Close Loss 2nd (1-2L)', 0),
            'ls_close_loss_3rd':                  components.get('Last Start - Close Loss 3rd (1-2L)', 0),
            'ls_competitive_effort':              components.get('Last Start - Competitive Effort (≤3L)', 0),
            'ls_beaten_clearly':                  components.get('Last Start - Beaten Clearly (3-6L)', 0),
            'ls_beaten_badly':                    components.get('Last Start - Beaten Badly Placed', 0),
            'ls_well_beaten_class_drop':          components.get('Last Start - Well Beaten + Class Drop', 0),
            'ls_beaten_dropping':                 components.get('Last Start - Beaten + Dropping Class', 0),
            'ls_beaten_clearly_dropping':         components.get('Last Start - Beaten Clearly + Dropping', 0),
            'ls_well_beaten':                     components.get('Last Start - Well Beaten (6-10L)', 0),
            'ls_demolished':                      components.get('Last Start - Demolished (10L+)', 0),
            'days_quick_backup':                  components.get('Days Since Run - Quick Backup (≤7 days)', 0),
            'days_fresh_return':                  components.get('Days Since Run - Fresh Return (150-199 days)', 0),
            'days_too_fresh_200':                 components.get('Days Since Run - Too Fresh (200+ days)', 0),
            'days_too_fresh_250':                 components.get('Days Since Run - Too Fresh (250+ days)', 0),
            'days_too_fresh_1yr':                 components.get('Days Since Run - Too Fresh (1+ year)', 0),
            'form_price_very_short':              components.get('Form Price - Very Short ($1-$2)', 0),
            'form_price_short':                   components.get('Form Price - Short ($2-$5)', 0),
            'form_price_backed':                  components.get('Form Price - Backed ($5-$13)', 0),
            'form_price_slight_value':            components.get('Form Price - Slight Value ($12-$14)', 0),
            'form_price_outsider':                components.get('Form Price - Outsider ($15+)', 0),
            'first_up_winner':                    components.get('First Up - Has Won First Up', 0),
            'first_up_podium':                    components.get('First Up - Strong Podium Rate', 0),
            'second_up_winner':                   components.get('Second Up - Has Won Second Up', 0),
            'second_up_podium':                   components.get('Second Up - Strong Podium Rate', 0),
            'first_up_undefeated':                components.get('First Up - Specialist Undefeated', 0),
            'second_up_undefeated':               components.get('Second Up - Specialist Undefeated', 0),
            'spell_unclear':                      components.get('Spell Status - Unclear', 0),
            'weight_well_below':                  components.get('Weight vs Field - Well Below (3kg+)', 0),
            'weight_below':                       components.get('Weight vs Field - Below (2-3kg)', 0),
            'weight_slightly_below':              components.get('Weight vs Field - Slightly Below (1-2kg)', 0),
            'weight_marginally_below':            components.get('Weight vs Field - Marginally Below (0.5-1kg)', 0),
            'weight_near_avg':                    components.get('Weight vs Field - Near Average', 0),
            'weight_marginally_above':            components.get('Weight vs Field - Marginally Above', 0),
            'weight_above':                       components.get('Weight vs Field - Above (1-2kg)', 0),
            'weight_well_above_2kg':              components.get('Weight vs Field - Well Above (2-3kg)', 0),
            'weight_well_above_3kg':              components.get('Weight vs Field - Well Above (3kg+)', 0),
            'weight_dropped_3kg':                 components.get('Weight Change - Dropped 3kg+', 0),
            'weight_dropped_2kg':                 components.get('Weight Change - Dropped 2-3kg', 0),
            'weight_dropped_1kg':                 components.get('Weight Change - Dropped 1-2kg', 0),
            'weight_up_1kg':                      components.get('Weight Change - Up 1-2kg', 0),
            'weight_up_2kg':                      components.get('Weight Change - Up 2-3kg', 0),
            'weight_up_3kg':                      components.get('Weight Change - Up 3kg+', 0),
            'career_win_elite':                   components.get('Career Win Rate - Elite 40%+', 0),
            'career_win_strong':                  components.get('Career Win Rate - Strong 30-40%', 0),
            'career_win_poor':                    components.get('Career Win Rate - Poor <10%', 0),
            'age_5yo_entire':                     components.get('Age/Sex - 5yo Horse (Entire)', 0),
            'age_8yo_mare':                       components.get('Age/Sex - 8yo Mare', 0),
            'age_3yo':                            components.get('Age/Sex - 3yo', 0),
            'age_4yo':                            components.get('Age/Sex - 4yo', 0),
            'age_5yo_mare_penalty':               components.get('Age/Sex - 5yo Mare Penalty', 0),
            'age_67yo_mare_penalty':              components.get('Age/Sex - 6-7yo Mare Penalty', 0),
            'age_78yo_penalty':                   components.get('Age/Sex - 7-8yo Penalty', 0),
            'age_9yo_penalty':                    components.get('Age/Sex - 9yo Penalty', 0),
            'age_10yo_penalty':                   components.get('Age/Sex - 10yo Penalty', 0),
            'age_11yo_penalty':                   components.get('Age/Sex - 11yo Penalty', 0),
            'age_12yo_penalty':                   components.get('Age/Sex - 12yo Penalty', 0),
            'age_13yo_penalty':                   components.get('Age/Sex - 13+yo Penalty', 0),
            'colt_3yo':                           components.get('Colt - 3yo Colt', 0),
            'colt_base':                          components.get('Colt - Base Bonus', 0),
            'colt_fast_sectional':                components.get('Colt - Fast Sectional + Colt', 0),
            'sire_elite_roi':                     components.get('Sire - Elite ROI (50%+)', 0),
            'sire_strong_roi':                    components.get('Sire - Strong ROI (20-50%)', 0),
            'sire_positive_roi':                  components.get('Sire - Positive ROI (0-20%)', 0),
            'sire_negative_roi':                  components.get('Sire - Negative ROI', 0),
            'specialist_undefeated_td':           components.get('Specialist - Undefeated Track+Distance', 0),
            'specialist_undefeated_track':        components.get('Specialist - Undefeated Track', 0),
            'specialist_undefeated_dist':         components.get('Specialist - Undefeated Distance', 0),
            'specialist_undefeated_cond':         components.get('Specialist - Undefeated Condition', 0),
            'specialist_podium_td':               components.get('Specialist - Perfect Podium Track+Distance', 0),
            'specialist_podium_track':            components.get('Specialist - Perfect Podium Track', 0),
            'specialist_podium_dist':             components.get('Specialist - Perfect Podium Distance', 0),
            'specialist_podium_cond':             components.get('Specialist - Perfect Podium Condition', 0),
            'sectional_weighted_avg':             components.get('Sectional History - Weighted Avg', 0),
            'sectional_best_recent':              components.get('Sectional History - Best Recent', 0),
            'sectional_consistency_excellent':    components.get('Sectional Consistency - Excellent', 0),
            'sectional_consistency_good':         components.get('Sectional Consistency - Good', 0),
            'sectional_consistency_fair':         components.get('Sectional Consistency - Fair', 0),
            'sectional_consistency_poor':         components.get('Sectional Consistency - Poor', 0),
            'api_200m_elite':                     components.get('API Sectional - Last 200m Elite', 0),
            'api_200m_very_good':                 components.get('API Sectional - Last 200m Very Good', 0),
            'api_200m_good':                      components.get('API Sectional - Last 200m Good', 0),
            'api_200m_average':                   components.get('API Sectional - Last 200m Average', 0),
            'api_200m_poor':                      components.get('API Sectional - Last 200m Poor', 0),
            'api_400m_elite':                     components.get('API Sectional - Last 400m Elite', 0),
            'api_400m_very_good':                 components.get('API Sectional - Last 400m Very Good', 0),
            'api_400m_good':                      components.get('API Sectional - Last 400m Good', 0),
            'api_400m_average':                   components.get('API Sectional - Last 400m Average', 0),
            'api_400m_poor':                      components.get('API Sectional - Last 400m Poor', 0),
            'api_600m_elite':                     components.get('API Sectional - Last 600m Elite', 0),
            'api_600m_very_good':                 components.get('API Sectional - Last 600m Very Good', 0),
            'api_600m_good':                      components.get('API Sectional - Last 600m Good', 0),
            'api_improving_trend':                components.get('API Sectional - Improving Trend', 0),
            'pos_leader_sprint':                  components.get('Running Position - Leader Sprint', 0),
            'pos_onpace_sprint':                  components.get('Running Position - OnPace Sprint', 0),
            'pos_midfield_sprint':                components.get('Running Position - Midfield Sprint', 0),
            'pos_backmarker_sprint':              components.get('Running Position - Backmarker Sprint', 0),
            'pos_leader_mile':                    components.get('Running Position - Leader Mile', 0),
            'pos_onpace_mile':                    components.get('Running Position - OnPace Mile', 0),
            'pos_midfield_mile':                  components.get('Running Position - Midfield Mile', 0),
            'pos_backmarker_mile':                components.get('Running Position - Backmarker Mile', 0),
            'pos_leader_middle':                  components.get('Running Position - Leader Middle', 0),
            'pos_onpace_middle':                  components.get('Running Position - OnPace Middle', 0),
            'pos_midfield_middle':                components.get('Running Position - Midfield Middle', 0),
            'pos_backmarker_middle':              components.get('Running Position - Backmarker Middle', 0),
            'pos_leader_staying':                 components.get('Running Position - Leader Staying', 0),
            'pos_onpace_staying':                 components.get('Running Position - OnPace Staying', 0),
            'pos_midfield_staying':               components.get('Running Position - Midfield Staying', 0),
            'pos_backmarker_staying':             components.get('Running Position - Backmarker Staying', 0),
            'pace_sprint_leader_rundown':         components.get('Pace Angle - Sprint Leader Run Down', 0),
            'interstate_nsw_act_qld':             components.get('Interstate State Move - NSW_ACT → QLD', 0),
            'interstate_vic_nsw_act':             components.get('Interstate State Move - VIC → NSW_ACT', 0),
            'interstate_nsw_act_vic':             components.get('Interstate State Move - NSW_ACT → VIC', 0),
            'interstate_vic_sa':                  components.get('Interstate State Move - VIC → SA', 0),
            'interstate_qld_nsw_act':             components.get('Interstate State Move - QLD → NSW_ACT', 0),
            'interstate_sa_vic':                  components.get('Interstate State Move - SA → VIC', 0),
            'interstate_vic_qld':                 components.get('Interstate State Move - VIC → QLD', 0),
            'interstate_nsw_act_sa':              components.get('Interstate State Move - NSW_ACT → SA', 0),
            'interstate_qld_vic':                 components.get('Interstate State Move - QLD → VIC', 0),
            'interstate_vic_tas':                 components.get('Interstate State Move - VIC → TAS', 0),
            'interstate_tas_vic':                 components.get('Interstate State Move - TAS → VIC', 0),
            'interstate_vic_wa':                  components.get('Interstate State Move - VIC → WA', 0),
            'interstate_unknown':                 components.get('Interstate State Move - Unknown Interstate', 0),
            'interstate_same_state':              components.get('Interstate State Move - Same State', 0),
            'hidden_short_price_competitive':     components.get('Hidden Edge - Short Price + Competitive Effort', 0),
            'hidden_600m_elite_marginally_below': components.get('Hidden Edge - Elite 600m + Marginally Below Weight', 0),
            'hidden_400m_elite_competitive':      components.get('Hidden Edge - Elite 400m + Competitive Effort', 0),
            'hidden_400m_elite_marginally_below': components.get('Hidden Edge - Elite 400m + Marginally Below Weight', 0),
            'hidden_600m_elite_competitive':      components.get('Hidden Edge - Elite 600m + Competitive Effort', 0),
            'hidden_condition_win_narrow_win':    components.get('Hidden Edge - Good Condition WR + Narrow Win', 0),
            'hidden_short_price_slightly_below':  components.get('Hidden Edge - Short Price + Slightly Below Weight', 0),
            'hidden_short_price_best_sectional':  components.get('Hidden Edge - Short Price + Best Recent Sectional', 0),
            'pfai_90plus':                        components.get('PFAI Score - 90+', 0),
            'pfai_80_89':                         components.get('PFAI Score - 80-89', 0),
            'pfai_70_79':                         components.get('PFAI Score - 70-79', 0),
            'pfai_60_69':                         components.get('PFAI Score - 60-69', 0),
            'pfai_sub60':                         components.get('PFAI Score - <60', 0),
            'me_best_in_field':                   components.get('Market Expectation - Best in Field', 0),
            'me_chronic_over':                    components.get('Market Expectation - Chronic Overperformer', 0),
            'me_strong_over':                     components.get('Market Expectation - Strong Overperformer', 0),
            'me_moderate_out':                    components.get('Market Expectation - Moderate Outperformer', 0),
            'me_above_avg':                       components.get('Market Expectation - Above Average', 0),
            'me_worst_in_field':                  components.get('Market Expectation - Worst in Field', 0),
            'me_chronic_under':                   components.get('Market Expectation - Chronic Underperformer', 0),
            'me_significant_under':               components.get('Market Expectation - Significant Underperformer', 0),
            'me_mild_under':                      components.get('Market Expectation - Mild Underperformer', 0),
            'me_below_avg':                       components.get('Market Expectation - Below Average', 0),
            'me_neutral':                         components.get('Market Expectation - Neutral', 0),
        }

        data_row = [
            date_str,
            meeting_name or '',
            track,
            race_num or '',
            distance or '',
            race_class or '',
            track_cond or '',
            horse_name or '',
            barrier or '',
            weight or '',
            jockey or '',
            trainer or '',
            form or '',
            score or 0,
            pred_odds_clean,
            win_prob or '',
            finish_pos or '',
            sp or '',
            won,
            placed,
            roi,
        ]

        for col in component_columns:
            data_row.append(component_values.get(col, 0))

        csv_data_dict = csv_data if isinstance(csv_data, dict) else {}
        for field_name in csv_field_names:
            data_row.append(csv_data_dict.get(field_name, ''))

        writer.writerow(data_row)

    output = make_response(si.getvalue())
    filename = f"ml_complete_data_{datetime.now().strftime('%Y%m%d')}"
    if track_filter:
        filename += f"_{track_filter}"
    if min_score_filter:
        filename += f"_min{int(min_score_filter)}"
    filename += ".csv"

    output.headers["Content-Disposition"] = f"attachment; filename={filename}"
    output.headers["Content-type"] = "text/csv"

    del query_results
    del si
    del writer
    import gc
    gc.collect()

    return output

@app.route("/api/data/betting-filters")
@login_required
def api_betting_filters():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    from collections import defaultdict
    import re as _re

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    stake        = 10.0
    use_ml = request.args.get('source', '') == 'ml'

    # ── Race ID subquery ──────────────────────────────────────────────
    race_id_q = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(Horse, Horse.race_id == Race.id
    ).join(Result, Result.horse_id == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        race_id_q = race_id_q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_q = race_id_q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_q = race_id_q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_q = _join_ml_predictions_for_race_ids(race_id_q)

    all_ids = race_id_q.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        race_ids = [r[0] for r in all_ids]
    else:
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_ids = [r[0] for r in all_ids[:limit]]

    if not race_ids:
        return jsonify({'day_of_week': {}, 'win_prob_filter': [], 'confidence_filter': [], 'confidence_tiers': {}})

    # ── Main data pull ────────────────────────────────────────────────
    rows = db.session.query(
        Meeting.date,
        Meeting.uploaded_at,
        Meeting.id,
        Race.race_number,
        Prediction.score,
        Prediction.win_probability,
        Prediction.predicted_odds,
        Result.finish_position,
        Result.sp,
        Prediction.ml_score,
        Prediction.ml_win_probability
    ).join(Race,       Race.meeting_id      == Meeting.id
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(race_ids)
    )
    if use_ml:
        rows = _filter_ml_predictions(rows)
    rows = rows.all()

    # ── Group by race ─────────────────────────────────────────────────
    from collections import defaultdict
    races_map = defaultdict(list)
    for row in rows:
        key = (row[2], row[3])  # meeting_id, race_number
        races_map[key].append(row)

    # ── A: Day of week ────────────────────────────────────────────────
    DAYS = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday']
    day_stats = {d: {'races': 0, 'wins': 0, 'profit': 0.0} for d in DAYS}

    for key, horses in races_map.items():
        top = max(horses, key=lambda x: (x.ml_score or 0) if use_ml else x.score)
        row = top
        # Determine date
        date_val = row[0]  # Meeting.date
        if not date_val:
            ts = row[1]    # Meeting.uploaded_at
            date_val = ts.date() if ts else None
        if not date_val:
            continue
        day_name = DAYS[date_val.weekday()]
        won    = row[7] == 1
        sp     = row[8] or 0
        profit = (sp * stake - stake) if won else -stake
        day_stats[day_name]['races']  += 1
        day_stats[day_name]['wins']   += 1 if won else 0
        day_stats[day_name]['profit'] += profit

    day_result = {}
    for day, s in day_stats.items():
        n = s['races']
        if n == 0:
            continue
        day_result[day] = {
            'races':       n,
            'wins':        s['wins'],
            'strike_rate': round(s['wins'] / n * 100, 1),
            'roi':         round(s['profit'] / (n * stake) * 100, 1),
            'profit':      round(s['profit'], 2),
        }

    # ── B: Win probability as betting filter ──────────────────────────
    thresholds_wp = [0, 10, 15, 20, 25, 30, 35, 40, 50, 60, 70, 80, 90]
    wp_accum = {t: {'count': 0, 'wins': 0, 'profit': 0.0} for t in thresholds_wp}

    for key, horses in races_map.items():
        top = max(horses, key=lambda x: (x.ml_score or 0) if use_ml else (x[4] or 0))
        if use_ml:
            ml_book = _derive_ml_race_book(
                horses, lambda h: h.ml_score, probability_getter=lambda h: h.ml_win_probability,
            )
            top_idx = horses.index(top)
            book_entry = ml_book.get(top_idx)
            if not book_entry:
                continue
            wp_raw = book_entry['ml_probability_110_pct']
        else:
            wp_raw = top[5]  # Analyzer win_probability
        sp     = top[8] or 0
        won    = top[7] == 1
        profit = (sp * stake - stake) if won else -stake
        try:
            wp = float(str(wp_raw).replace('%','').strip())
        except (ValueError, TypeError):
            continue
        for t in thresholds_wp:
            if wp >= t:
                wp_accum[t]['count']  += 1
                wp_accum[t]['wins']   += 1 if won else 0
                wp_accum[t]['profit'] += profit

    wp_result = []
    for t in thresholds_wp:
        v = wp_accum[t]
        n = v['count']
        if n == 0:
            continue
        wp_result.append({
            'threshold':   t,
            'count':       n,
            'wins':        v['wins'],
            'strike_rate': round(v['wins'] / n * 100, 1),
            'roi':         round(v['profit'] / (n * stake) * 100, 1),
            'profit':      round(v['profit'], 2),
        })

    # ── C: Race confidence (score gap) as betting filter ─────────────
    gap_thresholds = [0, 5, 10, 15, 20, 25, 30, 40, 50]
    gap_accum = {t: {'count': 0, 'wins': 0, 'profit': 0.0} for t in gap_thresholds}

    # Also tier breakdown
    tier_defs = ([
        ('Strong ML gap (30+)', 30, 9999),
        ('Medium ML gap (20-29)', 20, 29),
        ('Small ML gap (10-19)', 10, 19),
        ('Low ML gap (<10)', 0, 9),
    ] if use_ml else [
        ('Dominant (50+ gap)',   50, 9999),
        ('Clear (30-49 gap)',    30,   49),
        ('Comfortable (20-29)', 20,   29),
        ('Moderate (15-19)',    15,   19),
        ('Marginal (10-14)',    10,   14),
        ('Slim (5-9)',           5,    9),
        ('Tight (<5)',           0,    4),
    ])
    tier_stats = {label: {'count': 0, 'wins': 0, 'profit': 0.0} for label, _, _ in tier_defs}

    for key, horses in races_map.items():
        sorted_horses = sorted(horses, key=lambda x: (x.ml_score or 0) if use_ml else (x[4] or 0), reverse=True)
        top    = sorted_horses[0]
        second = sorted_horses[1] if len(sorted_horses) > 1 else None
        top_score = (top.ml_score or 0) if use_ml else (top[4] or 0)
        second_score = ((second.ml_score or 0) if use_ml else (second[4] or 0)) if second else 0
        gap    = top_score - second_score
        sp     = top[8] or 0
        won    = top[7] == 1
        profit = (sp * stake - stake) if won else -stake

        for t in gap_thresholds:
            if gap >= t:
                gap_accum[t]['count']  += 1
                gap_accum[t]['wins']   += 1 if won else 0
                gap_accum[t]['profit'] += profit

        for label, lo, hi in tier_defs:
            if lo <= gap <= hi:
                tier_stats[label]['count']  += 1
                tier_stats[label]['wins']   += 1 if won else 0
                tier_stats[label]['profit'] += profit
                break

    gap_result = []
    for t in gap_thresholds:
        v = gap_accum[t]
        n = v['count']
        if n == 0:
            continue
        gap_result.append({
            'threshold':   t,
            'count':       n,
            'wins':        v['wins'],
            'strike_rate': round(v['wins'] / n * 100, 1),
            'roi':         round(v['profit'] / (n * stake) * 100, 1),
            'profit':      round(v['profit'], 2),
        })

    tier_result = {}
    for label, _, _ in tier_defs:
        s = tier_stats[label]
        n = s['count']
        if n == 0:
            continue
        tier_result[label] = {
            'count':       n,
            'wins':        s['wins'],
            'strike_rate': round(s['wins'] / n * 100, 1),
            'roi':         round(s['profit'] / (n * stake) * 100, 1),
            'profit':      round(s['profit'], 2),
        }

    db.session.expunge_all()
    db.session.remove()

    return jsonify({
        'day_of_week':       day_result,
        'win_prob_filter':   wp_result,
        'confidence_filter': gap_result,
        'confidence_tiers':  tier_result,
    })

# ─────────────────────────────────────────────────────────────
# BACKTEST DASHBOARD ROUTES
# Replace the existing backtest routes in app.py with these
# ─────────────────────────────────────────────────────────────

@app.route('/backtest')
@login_required
def backtest():
    """Backtest dashboard - shows latest RF + component analysis + grid search results."""
    if not current_user.is_admin:
        flash('Admin access required.', 'danger')
        return redirect(url_for('dashboard'))
    
    from sqlalchemy import text, bindparam
    import json
    
    # Get latest completed run
    latest_run = db.session.execute(text("""
        SELECT * FROM backtest_runs
        ORDER BY id DESC LIMIT 1
    """)).fetchone()
    
    run_count = db.session.execute(text(
        "SELECT COUNT(*) FROM backtest_runs"
    )).scalar() or 0
    
    all_runs = db.session.execute(text("""
        SELECT * FROM backtest_runs ORDER BY id DESC LIMIT 20
    """)).fetchall()
    
    feature_results = []
    component_results = []
    momentum_results_all = []
    momentum_results_tp = []
    grid_search_models = []
    
    if latest_run and latest_run.status == 'complete':
        feature_results = db.session.execute(text("""
            SELECT * FROM backtest_feature_importance
            WHERE run_id = :run_id
            ORDER BY importance_rank ASC
        """), {'run_id': latest_run.id}).fetchall()
        
        component_results = db.session.execute(text("""
            SELECT * FROM backtest_component_analysis
            WHERE run_id = :run_id
            ORDER BY ABS(roi) DESC
        """), {'run_id': latest_run.id}).fetchall()
        
        momentum_results_all = db.session.execute(text("""
            SELECT * FROM backtest_momentum_analysis
            WHERE run_id = :run_id AND scope = 'all_horses'
            ORDER BY roi DESC
        """), {'run_id': latest_run.id}).fetchall()
        
        momentum_results_tp = db.session.execute(text("""
            SELECT * FROM backtest_momentum_analysis
            WHERE run_id = :run_id AND scope = 'top_pick'
            ORDER BY roi DESC
        """), {'run_id': latest_run.id}).fetchall()
        
        # Get grid search models (Track D) and parse hyperparams JSON
        grid_search_rows = db.session.execute(text("""
            SELECT * FROM backtest_rf_models
            WHERE run_id = :run_id
            ORDER BY model_rank ASC
        """), {'run_id': latest_run.id}).fetchall()
        
        for row in grid_search_rows:
            model_dict = {
                'model_rank': row.model_rank,
                'combined_score': row.combined_score,
                'cv_roi_score': row.cv_roi_score,
                'cv_win_score': row.cv_win_score,
                'n_features': row.n_features,
                'subset_name': row.subset_name,
            }
            # Parse hyperparams JSON string
            try:
                hyperparams = json.loads(row.hyperparams)
                model_dict['hyperparams'] = hyperparams
            except:
                model_dict['hyperparams'] = {}
            grid_search_models.append(model_dict)
    
    return render_template(
        'backtest.html',
        latest_run=latest_run,
        run_count=run_count,
        all_runs=all_runs,
        feature_results=feature_results,
        component_results=component_results,
        momentum_results_all=momentum_results_all,
        momentum_results_tp=momentum_results_tp,
        grid_search_models=grid_search_models
    )


@app.route('/backtest/run-now', methods=['POST'])
@login_required
def backtest_run_now():
    """Trigger a manual backtest run (admin only)."""
    import subprocess
    import threading
    
    if not current_user.is_admin:
        flash('Admin access required.', 'danger')
        return redirect(url_for('backtest'))
    
    def run_backtest():
        try:
            subprocess.run(['python', 'backtest.py'], timeout=3600, check=True)
        except Exception as e:
            app.logger.error(f"Manual backtest failed: {e}")
    
    thread = threading.Thread(target=run_backtest, daemon=True)
    thread.start()
    
    flash('Backtest started in the background. Results will appear here when complete (may take several minutes).', 'info')
    return redirect(url_for('backtest'))

def _recent_best_bet_meetings(hours_back):
    """Today's meetings, plus any uploaded in the last `hours_back` hours,
    with races, runners and predictions.

    Today's meetings always count: they load early in the morning, so a
    12-hour window on upload time alone emptied the page in the evening.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from sqlalchemy import or_
    from sqlalchemy.orm import load_only, selectinload
    cutoff = datetime.utcnow() - timedelta(hours=hours_back)
    today = datetime.now(ZoneInfo('Australia/Sydney')).date()
    return (
        Meeting.query
        .options(
            load_only(Meeting.id, Meeting.meeting_name, Meeting.uploaded_at, Meeting.track, Meeting.date, Meeting.puntingform_id),
            selectinload(Meeting.races)
            .load_only(Race.id, Race.meeting_id, Race.race_number, Race.distance, Race.race_class,
                       Race.track_condition, Race.start_time_utc, Race.ratings_json)
            .selectinload(Race.horses)
            .load_only(Horse.id, Horse.race_id, Horse.horse_name, Horse.barrier, Horse.weight, Horse.jockey,
                       Horse.trainer, Horse.form, Horse.csv_data, Horse.is_scratched)
            .selectinload(Horse.prediction)
            .load_only(Prediction.id, Prediction.horse_id, Prediction.score, Prediction.predicted_odds,
                       Prediction.win_probability, Prediction.notes, Prediction.ml_score,
                       Prediction.pfai_score,
                       Prediction.best_bet_routes, Prediction.best_bet_badges, Prediction.best_bet_qualified_at),
        )
        .filter(or_(Meeting.uploaded_at >= cutoff, Meeting.date == today))
        .order_by(Meeting.meeting_name.asc())
        .all()
    )


def _still_to_run_on_ladbrokes(race, track_name, date_str):
    """True when a race that looks started by its saved time has not jumped on Ladbrokes.

    The saved start is read as Melbourne time, so a Perth race looks started
    up to 3 hours early. Only races saved as starting in the last 3.5 hours are
    checked. When it is still to run, the saved start is corrected.
    """
    saved = getattr(race, 'start_time_utc', None)
    if not (saved and track_name and date_str):
        return False
    if saved < datetime.utcnow() - SAVED_START_EARLY_BY:
        return False
    try:
        race_info = match_race_info(track_name, date_str, race.race_number)
    except Exception as e:
        logger.warning("Best Bets: Ladbrokes start time unavailable for %s R%s: %s", track_name, race.race_number, e)
        return False
    real = correct_start_from_ladbrokes(race, race_info)
    return real is not None and race.start_time_utc == real and not race_has_started(race, allow_network=False)[0]


def best_bets_hold_back_share(race, odds):
    """The unrated runners' share of the live market when it is big enough to hold
    Best Bets back in this race (first_starters.HOLD_BACK_SHARE), else None."""
    share = first_starters.share(first_starters.unrated_from_payload(odds, _runners_to_match(race.horses)))
    return share if share >= first_starters.HOLD_BACK_SHARE else None


def live_best_bet_picks(meeting, race, race_info, odds):
    """The Best Bets rules for one race still to run, on live Ladbrokes prices.

    Saves the race's picks as exactly these (set_race_best_bet_routes; the
    caller commits) and returns one dict per pick: horse, rules, signals, lb (live Ladbrokes
    fields), runners, lay (True for a bet against the horse). Used by the Best
    Bets page and by bet_alerts.py, so both always agree.

    No picks at all when first starters hold too much of the market.
    """
    if best_bets_hold_back_share(race, odds) is not None:
        set_race_best_bet_routes(race, [])
        return []
    market = evaluate_ladbrokes_best_bet_signals(race, meeting, odds, race_info)
    signals, has_ratings = best_bet_rules.race_signals(race)
    runners = len(signals)
    has_favourite = any(v.get('is_ladbrokes_favourite') for v in market.values())
    picks = []

    def _pick(horse, rules, sig, lb, lay=False):
        picks.append({'horse': horse, 'rules': rules, 'signals': sig, 'lb': lb, 'runners': runners, 'lay': lay})

    for horse in race.horses:
        sig = signals.get(horse.id)
        lb = market.get(horse.id, {})
        if not sig:
            continue
        price = lb.get('ladbrokes_fixed_win_price')
        if not lb.get('is_ladbrokes_favourite'):
            # The ML's top pick when the market has another horse first (trial rules).
            if has_favourite and price:
                rules = (best_bet_rules.not_favourite_rules_for(sig, False)
                         + best_bet_rules.ml_pick_rules_for(sig, False, price))
                if rules:
                    _pick(horse, rules, sig, lb)
            continue
        rules = (best_bet_rules.rules_for(sig, True, price, runners, has_ratings)
                 + best_bet_rules.ml_pick_rules_for(sig, True, price))
        if rules:
            _pick(horse, rules, sig, lb)
            continue
        lay_rules = best_bet_rules.lay_rules_for(sig, True, has_ratings)
        if lay_rules:
            _pick(horse, lay_rules, sig, lb, lay=True)
    set_race_best_bet_routes(race, picks)
    return picks


def set_race_best_bet_routes(race, picks):
    """Make the saved picks of a race still to run exactly the picks just found.

    A pick that no longer fits (the price drifted, the favourite changed, the
    ML moved) is taken off; a new one is added. So the last check before the
    jump decides what is stored. Keys of retired rules are left alone, except
    the ones dropped on 17 Dec 2026 (DROPPED_RULE_KEYS): a race still to run
    loses those, so they are never counted as a bet. The first time a runner
    becomes a pick is kept as best_bet_qualified_at. The caller commits.
    """
    current = {rule.key for rule in best_bet_rules.ALL_RULES}
    dropped = set(best_bet_rules.DROPPED_RULE_KEYS)
    picked = {}
    for pick in picks:
        picked.setdefault(pick['horse'].id, set()).update(rule.key for rule in pick['rules'])
    for horse in race.horses:
        prediction = getattr(horse, 'prediction', None)
        if prediction is None:
            continue
        old = {r for r in (prediction.best_bet_routes or '').split(',') if r}
        new = {r for r in old if r not in current and r not in dropped} | picked.get(horse.id, set())
        if new != old:
            prediction.best_bet_routes = ','.join(sorted(new)) or None
        if new & current and not prediction.best_bet_qualified_at:
            prediction.best_bet_qualified_at = datetime.utcnow()
        elif not new and not prediction.best_bet_flagged_at:
            # betfair_check counts any runner with a qualified time as a bet.
            prediction.best_bet_qualified_at = None


@app.route("/best-bets")
@login_required
def best_bets():
    """Best Bets: the ML model's picks, with and against the favourite (best_bet_rules.RULES).

    The rules need the live Ladbrokes market, so a pick is made and recorded
    only while the race is still to run. Once a race has started, the picks
    recorded for it earlier still show.
    """
    if not current_user.is_admin:
        flash("Access denied. Admin privileges required.", "danger")
        return redirect(url_for("history"))

    hours_back = request.args.get('hours', default=12, type=int)
    recent_meetings = _recent_best_bet_meetings(hours_back)

    total_horses_scanned = 0
    open_races, started_races = [], []
    for meeting in recent_meetings:
        track_name = _track_from_meeting(meeting)
        date_str = meeting.date.strftime('%Y-%m-%d') if meeting.date else None
        for race in meeting.races:
            total_horses_scanned += len(race.horses)
            if race_has_started(race, meeting, allow_network=False)[0] and not _still_to_run_on_ladbrokes(
                    race, track_name, date_str):
                started_races.append((meeting, race))
            else:
                open_races.append((meeting, race, track_name, date_str))

    # Live Ladbrokes prices decide the favourite. Fetched for all races at
    # once: one at a time took 10-50 seconds.
    def _ladbrokes_for(item):
        meeting, race, track_name, date_str = item
        if not (track_name and date_str):
            return None, None
        try:
            race_info = match_race_info(track_name, date_str, race.race_number)
            if race_info and race_info.get('uuid'):
                return race_info, fetch_race_odds(race_info['uuid'])
        except Exception as e:
            logger.warning("Best Bets: Ladbrokes odds unavailable for %s R%s: %s", track_name, race.race_number, e)
        return None, None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=12) as pool:
        odds_by_race = list(pool.map(_ladbrokes_for, open_races))

    best_bets = []
    lay_bets = []          # favourites to bet AGAINST: listed apart, never mixed with the picks
    races_without_prices = 0
    held_back = []         # races left alone because first starters hold too much of the market

    def _bb_reason(rules):
        # The same words as the Telegram reminders: the Super Bet or LAY text,
        # then the 3yo colt text when it is a colt pick too.
        keys = [rule.key for rule in rules]
        lay = bool(rules) and best_bet_rules.bet_type(rules) == 'lay'
        parts = []
        if lay or best_bet_rules.is_super_bet(keys):
            parts.append(best_bet_rules.alert_reason(keys, lay))
        if not lay and best_bet_rules.is_colt_pick(keys):
            parts.append(best_bet_rules.alert_reason(keys, kind='colt'))
        return '\n\n'.join(parts) or best_bet_rules.alert_reason(keys, lay)

    def _row(meeting, race, horse, rules, signals, runners, race_started, lb):
        csv_data = place_bet._csv(horse)
        return {
            'meeting_id': meeting.id,
            'meeting_name': meeting.meeting_name,
            'uploaded_at': meeting.uploaded_at,
            'race_id': race.id,
            'race_number': race.race_number,
            'distance': race.distance,
            'race_class': race.race_class,
            'track_condition': race.track_condition,
            'horse_id': horse.id,
            'horse_name': horse.horse_name,
            'barrier': horse.barrier,
            'weight': horse.weight,
            'jockey': horse.jockey,
            'trainer': horse.trainer,
            'last10': csv_data.get('horse last10') or horse.form or '',
            'last_pos': place_bet.last_start_position(csv_data),
            'last_margin': place_bet.last_start_margin(csv_data),
            'last_date': csv_data.get('form meeting date'),
            'rules': [{'key': rule.key, 'name': rule.name, 'short': rule.short, 'bet': rule.bet} for rule in rules],
            'bet_type': best_bet_rules.bet_type(rules) if rules else None,
            'best_bet_routes': [rule.key for rule in rules],
            'super': best_bet_rules.is_super_bet([rule.key for rule in rules]),
            'colt': best_bet_rules.is_colt_pick([rule.key for rule in rules]),
            'reason': _bb_reason(rules),
            'on_top': [label for key, label in (('ml', 'ML'), ('a', 'Analyzer'), ('pf', 'PFAI'),
                                                ('t', 'Time rating'), ('w', 'Class rating'))
                       if signals and signals.get(key)],
            'runners': runners,
            'places_paid': place_bet.places_paid(runners),
            'no_place_market': runners < 5,
            'race_started': race_started,
            'ladbrokes_fixed_win_price': lb.get('ladbrokes_fixed_win_price'),
            'ladbrokes_market_rank': lb.get('ladbrokes_market_rank'),
            'ladbrokes_odds_updated_at': lb.get('ladbrokes_odds_updated_at'),
        }

    for (meeting, race, _track, _date), (race_info, odds) in zip(open_races, odds_by_race):
        drop_stale_best_bet_routes(race)
        if race_info is None:
            races_without_prices += 1
            continue
        correct_start_from_ladbrokes(race, race_info)
        held_share = best_bets_hold_back_share(race, odds)
        if held_share is not None:
            held_back.append(f"{meeting.meeting_name} R{race.race_number} ({held_share * 100:.0f}%)")
        for pick in live_best_bet_picks(meeting, race, race_info, odds):
            row = _row(meeting, race, pick['horse'], pick['rules'], pick['signals'], pick['runners'], False, pick['lb'])
            (lay_bets if pick['lay'] else best_bets).append(row)

    # Started races: show what was recorded before the jump. Never recorded now.
    for meeting, race in started_races:
        recorded = [(h, best_bet_rules.recorded_rules(h.prediction.best_bet_routes)) for h in race.horses
                    if not getattr(h, 'is_scratched', False) and getattr(h, 'prediction', None)]
        recorded = [(h, rules) for h, rules in recorded if rules]
        if not recorded:
            continue
        signals, _has_ratings = best_bet_rules.race_signals(race)
        for horse, rules in recorded:
            row = _row(meeting, race, horse, rules, signals.get(horse.id), len(signals), True, {})
            (lay_bets if row['bet_type'] == 'lay' else best_bets).append(row)

    db.session.commit()
    # The page lists what Telegram sends (19 Dec 2026): Super Bets and, from
    # 21 Dec 2026, 3yo colt picks, plus the LAY box. Other picks are still
    # stored for the records, just not listed.
    best_bets = [b for b in best_bets if b['super'] or b['colt']]
    best_bets.sort(key=lambda b: (b['meeting_name'], b['race_number'], b['horse_name']))
    lay_bets.sort(key=lambda b: (b['meeting_name'], b['race_number'], b['horse_name']))

    meetings_with_bets = {}
    for bet in best_bets:
        meeting = meetings_with_bets.setdefault(bet['meeting_name'], {
            'meeting_id': bet['meeting_id'], 'meeting_name': bet['meeting_name'],
            'uploaded_at': bet['uploaded_at'], 'races': {}})
        race = meeting['races'].setdefault(bet['race_number'], {
            'race_number': bet['race_number'], 'distance': bet['distance'], 'race_class': bet['race_class'],
            'track_condition': bet['track_condition'], 'runners': bet['runners'],
            'places_paid': bet['places_paid'], 'no_place_market': bet['no_place_market'], 'horses': []})
        race['horses'].append(bet)

    # Live record of each rule's picks as win bets (betfair_check counts every
    # route that does not start with "place").
    # The record, the LAY record and the graph restart with the current ML
    # champion: these rules ride on its picks, so older models' bets are left out.
    record_since = current_champion_since()

    live_record = {}
    try:
        import betfair_check
        for row in betfair_check.best_bets_record(db.session, since=record_since).get('by_route', []):
            live_record[row['key']] = row
    except Exception as e:
        db.session.rollback()
        logger.warning("Best Bets live record unavailable: %s", e, exc_info=True)

    lay_record = {}
    try:
        lay_record = best_bet_rules.lay_record(db.session, since=record_since)
    except Exception as e:
        db.session.rollback()
        logger.warning("Best Bets lay record unavailable: %s", e, exc_info=True)

    record_chart = {'series': []}
    try:
        record_chart = best_bet_rules.chart(db.session, since=record_since)
        # Graph lines match what Telegram sends (19 Dec 2026): Super Bets A and B,
        # both together, the three 3yo colt rules (21 Dec 2026) and the LAY bets.
        # The old per-rule lines are not shown.
        shown = set(best_bet_rules.SUPER_LINE_KEYS) | set(best_bet_rules.COLT_RULE_KEYS)
        record_chart['series'] = [s for s in record_chart.get('series', [])
                                  if s.get('key') in shown or s.get('kind') == 'lay']
    except Exception as e:
        db.session.rollback()
        logger.warning("Best Bets graph unavailable: %s", e, exc_info=True)

    import data_checks
    data_check_failures = data_checks.latest_failures(db.session)

    return render_template("best_bets.html",
        record_since=record_since,
        data_check_failures=data_check_failures,
        record_chart=record_chart,
        rules=best_bet_rules.RULES,
        live_record=live_record,
        lay_rules=best_bet_rules.LAY_RULES,
        lay_bets=lay_bets,
        lay_record=lay_record,
        races_without_prices=races_without_prices,
        held_back=held_back,
        best_bets=best_bets,
        meetings_with_bets=meetings_with_bets,
        total_bets=len(best_bets),
        total_horses_scanned=total_horses_scanned,
        hours_back=hours_back,
    )


@app.route("/best-bets/post", methods=["POST"])
@login_required
def post_best_bets_manual():
    """Manually post selected best bets to Telegram and Twitter"""
    if not current_user.is_admin:
        flash("Admin only", "danger")
        return redirect(url_for("best_bets"))
    
    try:
        # Get the selected horse IDs from the form
        horse_ids = request.form.getlist('bet_ids[]')
        
        if not horse_ids:
            flash("No bets selected", "warning")
            return redirect(url_for("best_bets"))
        
        # Group selected bets by meeting
        bets_by_meeting = {}
        
        for horse_id in horse_ids:
            horse = Horse.query.get(int(horse_id))
            if not horse or not horse.prediction:
                continue
            
            race = Race.query.get(horse.race_id)
            meeting = Meeting.query.get(race.meeting_id)
            
            # Mark as flagged, but only before the jump: a pick posted after
            # the race started must not count in the Best Bets record.
            if (not horse.prediction.best_bet_flagged_at
                    and not race_has_started(race, meeting, allow_network=False)[0]):
                horse.prediction.best_bet_flagged_at = datetime.utcnow()
                db.session.add(horse.prediction)
            
            # Build bet data structure matching what Telegram expects
            meeting_name = meeting.meeting_name
            if meeting_name not in bets_by_meeting:
                bets_by_meeting[meeting_name] = []
            
            # Win or place: from the Best Bets rules recorded for this horse.
            rules = best_bet_rules.recorded_rules(horse.prediction.best_bet_routes)
            bets_by_meeting[meeting_name].append({
                'race_number': race.race_number,
                'horse_name': horse.horse_name,
                'predicted_odds': _analyzer_display_price(horse.prediction)[0],
                'bet_type': best_bet_rules.bet_type(rules) if rules else None,
            })
        
        db.session.commit()
        
        # Post to Telegram and Twitter
        posted_count = 0
        for meeting_name, meeting_bets in bets_by_meeting.items():
            success = post_best_bets_to_telegram(meeting_bets, meeting_name)
            if success:
                posted_count += 1
        
        flash(f"✓ Posted {posted_count} meeting(s) to Telegram and Twitter", "success")
        
    except Exception as e:
        logger.error(f"Failed to post best bets: {str(e)}", exc_info=True)
        flash(f"✗ Failed to post: {str(e)}", "danger")
    
    return redirect(url_for("best_bets"))
@app.route("/test-telegram")
@login_required
def test_telegram():
    """Test Telegram connection"""
    if not current_user.is_admin:
        flash("Admin only", "danger")
        return redirect(url_for("dashboard"))
    
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            'chat_id': TELEGRAM_CHANNEL,
            'text': '🧪 Test message from The Form Analyst\n\nIf you see this, the connection works!',
            'parse_mode': 'Markdown'
        }
        
        response = requests.post(url, json=payload, timeout=10)
        
        if response.status_code == 200:
            flash("✓ Test message sent to Telegram successfully!", "success")
        else:
            flash(f"✗ Telegram API error: {response.status_code} - {response.text}", "danger")
    except Exception as e:
        flash(f"✗ Error: {e}", "danger")
    
    return redirect(url_for("admin_panel"))
        
    # ----- CHAT SYSTEM ROUTES -----

CHAT_MODEL = os.environ.get('CHAT_MODEL', 'claude-opus-5-5')

EDGE_AI_SYSTEM = (
    "You review betting-factor results for an Australian horse racing model. "
    "Each factor shows how horses with that trait performed at SP on $10 level stakes: "
    "appearances, wins, strike rate and ROI. Write a short plain-English read for the "
    "model's owner: which factors look like a real edge, which look like noise from small "
    "samples, which losing factors to avoid, and one or two combinations worth testing. "
    "Treat any factor under about 50 appearances as unproven. Use short headings and "
    "bullet points. Keep it under 300 words. Do not invent numbers that are not in the data."
)


@app.route('/api/analytics/edge-discovery/ai-analysis', methods=['POST'])
@login_required
@limiter.limit("10 per hour")
def api_edge_discovery_ai_analysis():
    """Ask Claude to summarise the factor table from Component Analysis ("Ask Claude" button)."""
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    body = request.get_json(silent=True) or {}
    factors = body.get('factors')
    if not isinstance(factors, list) or not factors:
        return jsonify({'analysis': 'No factors to analyse.'}), 400
    payload = json.dumps(
        {'factors': factors[:50], 'metadata': body.get('metadata') or {}},
        default=str,
    )[:60000]

    try:
        response = client.beta.messages.create(
            model=CHAT_MODEL, max_tokens=16000, system=EDGE_AI_SYSTEM,
            output_config={'effort': 'low'},
            betas=['server-side-fallback-2026-07-01'], fallbacks='default',
            messages=[{'role': 'user', 'content': f'Factor results (JSON):\n{payload}'}],
        )
    except Exception:
        logger.exception('Edge discovery AI analysis failed')
        return jsonify({'analysis': 'Claude is unavailable right now. Try again shortly.'}), 502

    if response.stop_reason == 'refusal':
        return jsonify({'analysis': 'Claude declined to analyse this data.'})
    text_out = ''.join(b.text for b in response.content if b.type == 'text').strip()
    return jsonify({'analysis': text_out or 'No response'})


def _chat_today():
    return datetime.now(MELBOURNE_TZ).date()


@app.route('/api/chat', methods=['POST'])
@limiter.limit("10 per minute")
def chat():
    """Stream the assistant's reply as Server-Sent Events.

    Events are JSON lines: {"type": "text"|"status"|"error"|"done", ...}.
    """
    import chat_assistant
    from flask import Response, stream_with_context

    if not current_user.is_authenticated:
        return jsonify({'error': 'Please log in to use chat'}), 401

    user_message = ((request.get_json(silent=True) or {}).get('message') or '').strip()
    if not user_message:
        return jsonify({'error': 'Message cannot be empty'}), 400
    if len(user_message) > 1000:
        return jsonify({'error': 'Message too long (max 1000 characters)'}), 400

    user = current_user._get_current_object()
    if 'chat_session_id' not in session:
        session['chat_session_id'] = _latest_chat_session_id(user.id) or str(uuid.uuid4())
    chat_session_id = session['chat_session_id']

    db.session.add(ChatMessage(user_id=user.id, role='user', content=user_message, session_id=chat_session_id))
    db.session.commit()

    history = [(m.role, m.content) for m in reversed(
        ChatMessage.query.filter_by(user_id=user.id, session_id=chat_session_id)
        .order_by(ChatMessage.timestamp.desc(), ChatMessage.id.desc())
        .limit(chat_assistant.HISTORY_MESSAGES).all()
    )]
    today = _chat_today()

    def sse(event):
        return f"data: {json.dumps(event)}\n\n"

    def generate():
        reply = []
        try:
            for event in chat_assistant.stream_reply(client, CHAT_MODEL, history, user, today):
                if event['type'] == 'text':
                    reply.append(event['text'])
                yield sse(event)
        except Exception as e:
            logger.error(f"Chat error: {e}", exc_info=True)
            yield sse({'type': 'error', 'text': 'Sorry, something went wrong. Please try again.'})
        text_reply = ''.join(reply).strip()
        if text_reply:
            try:
                db.session.add(ChatMessage(user_id=user.id, role='assistant', content=text_reply,
                                           session_id=chat_session_id))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                logger.error(f"Chat save failed: {e}", exc_info=True)
        yield sse({'type': 'done'})

    return Response(stream_with_context(generate()), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def _latest_chat_session_id(user_id):
    """The user's most recent conversation, so chat history survives logging out."""
    latest = (ChatMessage.query.filter_by(user_id=user_id)
              .filter(ChatMessage.session_id.isnot(None))
              .order_by(ChatMessage.timestamp.desc(), ChatMessage.id.desc()).first())
    return latest.session_id if latest else None


@app.route('/api/chat/history', methods=['GET'])
def get_chat_history():
    if not current_user.is_authenticated:
        return jsonify({'error': 'Please log in'}), 401
    
    user_id = current_user.id
    chat_session_id = session.get('chat_session_id') or _latest_chat_session_id(user_id)

    if not chat_session_id:
        return jsonify({'messages': []})
    session['chat_session_id'] = chat_session_id

    # The latest 20 messages, oldest first.
    messages = list(reversed(ChatMessage.query.filter_by(
        user_id=user_id,
        session_id=chat_session_id
    ).order_by(ChatMessage.timestamp.desc(), ChatMessage.id.desc()).limit(20).all()))
    
    return jsonify({
        'messages': [{
            'role': msg.role,
            'content': msg.content,
            'timestamp': msg.timestamp.isoformat()
        } for msg in messages]
    })

@app.route('/api/chat/new', methods=['POST'])
def new_chat_session():
    if not current_user.is_authenticated:
        return jsonify({'error': 'Please log in'}), 401
    
    session['chat_session_id'] = str(uuid.uuid4())
    return jsonify({'message': 'New conversation started'})

# ===== POSTGRES FULL RAW DATABASE EXPORT =====
@app.route('/export-all-data')
@login_required
def export_all_data():
    if not current_user.is_admin:
        abort(403)
    import io
    import csv
    import zipfile
    from flask import send_file as flask_send_file
    
    tables = ['chat_messages', 'components', 'horses', 'meetings', 
              'predictions', 'races', 'results', 'users']
    
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
        for table in tables:
            result = db.session.execute(db.text(f'SELECT * FROM "{table}"'))
            rows = result.fetchall()
            columns = list(result.keys())
            # Password hashes never leave the database, even for admins.
            secret = [i for i, c in enumerate(columns) if c == 'password_hash']
            if secret:
                columns = [c for i, c in enumerate(columns) if i not in secret]
                rows = [[v for i, v in enumerate(r) if i not in secret] for r in rows]
            
            csv_buffer = io.StringIO()
            writer = csv.writer(csv_buffer)
            writer.writerow(columns)
            writer.writerows(rows)
            
            zip_file.writestr(f'{table}.csv', csv_buffer.getvalue())
    
    zip_buffer.seek(0)
    return flask_send_file(zip_buffer, mimetype='application/zip',
                     as_attachment=True, download_name='database_export.zip')

@app.route('/form_analyst_best_random_forest.pkl')
@login_required
def download_best_model():
    """Download the best RF model — loaded from DB, filesystem fallback."""
    if not current_user.is_admin:
        abort(403)
    import io
    from flask import send_file
    from sqlalchemy import text as sa_text

    # Try DB first (active Champion only; never blindly serve the newest nightly Challenger)
    try:
        with db.engine.connect() as conn:
            row = conn.execute(sa_text("""
                SELECT pkl_data, run_date, combined_score
                FROM backtest_best_model
                WHERE is_active = TRUE
                ORDER BY promoted_at DESC NULLS LAST, updated_at DESC, id DESC
                LIMIT 1
            """)).fetchone()
        if row and row[0]:
            buf = io.BytesIO(bytes(row[0]))
            buf.seek(0)
            return send_file(buf, as_attachment=True,
                             download_name='form_analyst_active_champion.pkl',
                             mimetype='application/octet-stream')
    except Exception:
        pass  # fall through to filesystem

    # Filesystem fallback (local dev or first-run before any DB entry)
    models_dir = os.path.join(os.path.dirname(__file__), 'models')
    pkl_file = os.path.join(models_dir, 'form_analyst_best_random_forest.pkl')
    if not os.path.exists(pkl_file):
        abort(404)
    return send_file(pkl_file, as_attachment=True, download_name='form_analyst_best_random_forest.pkl')

@app.route("/api/data/race-tempo-analysis")
@login_required
def api_race_tempo_analysis():
    if not current_user.is_admin:
        return jsonify({'error': 'Admin access required'}), 403

    from collections import defaultdict

    track_filter = request.args.get('track', '')
    date_from    = request.args.get('date_from', '')
    date_to      = request.args.get('date_to', '')
    limit_param  = request.args.get('limit', '200')
    stake        = 10.0
    use_ml = request.args.get('source', '') == 'ml'

    # Build par time lookup from historical horses table
    par_query = """
        SELECT
            csv_data->>'form track'           AS track,
            csv_data->>'form distance'        AS distance,
            csv_data->>'form track condition' AS condition,
            COUNT(*)                          AS sample_size,
            AVG(
                (SPLIT_PART(csv_data->>'form time', ':', 1)::numeric * 60) +
                SPLIT_PART(csv_data->>'form time', ':', 2)::numeric
            )                                 AS par_seconds
        FROM horses
        WHERE
            csv_data->>'form time' IS NOT NULL
            AND csv_data->>'form time' ~ '^\\d+:\\d+\\.\\d+$'
        GROUP BY
            csv_data->>'form track',
            csv_data->>'form distance',
            csv_data->>'form track condition'
        HAVING COUNT(*) >= 30
    """
    from sqlalchemy import text, bindparam
    par_rows = db.session.execute(text(par_query)).fetchall()

    par_lookup = {}
    for row in par_rows:
        if row.track and row.distance and row.condition:
            key = (row.track.strip().lower(), str(row.distance).strip(), row.condition.strip().lower())
            par_lookup[key] = float(row.par_seconds)

    if not par_lookup:
        return jsonify({'error': 'No par time data available yet'}), 404

    # Get race results
    race_id_q = db.session.query(Race.id).join(
        Meeting, Race.meeting_id == Meeting.id
    ).join(Horse, Horse.race_id == Race.id
    ).join(Result, Result.horse_id == Horse.id
    ).filter(Result.finish_position > 0, Race.results_incomplete.isnot(True))

    if track_filter:
        race_id_q = race_id_q.filter(Meeting.meeting_name.ilike(f'%{track_filter}%'))
    if date_from:
        race_id_q = race_id_q.filter(Meeting.uploaded_at >= date_from)
    if date_to:
        race_id_q = race_id_q.filter(Meeting.uploaded_at <= date_to)
    if use_ml:
        race_id_q = _join_ml_predictions_for_race_ids(race_id_q)

    all_ids = race_id_q.add_columns(Meeting.uploaded_at).distinct().order_by(
        Meeting.uploaded_at.desc(), Race.id.desc()
    ).all()

    if limit_param == 'all':
        race_ids = [r[0] for r in all_ids]
    else:
        limit = int(limit_param) if str(limit_param).isdigit() else 200
        race_ids = [r[0] for r in all_ids[:limit]]

    if not race_ids:
        return jsonify({'buckets': [], 'par_coverage': 0, 'total_horses': 0})

    rows = db.session.query(
        Race.id,
        Meeting.id,
        Race.race_number,
        Horse.csv_data,
        Prediction.score,
        Result.finish_position,
        Result.sp
    ).join(Horse,      Horse.race_id        == Race.id
    ).join(Meeting,    Race.meeting_id      == Meeting.id
    ).join(Prediction, Prediction.horse_id  == Horse.id
    ).join(Result,     Result.horse_id      == Horse.id
    ).filter(
        Result.finish_position > 0,
        Race.results_incomplete.isnot(True),
        Race.id.in_(race_ids)
    )
    if use_ml:
        rows = _filter_ml_predictions(rows)
    rows = rows.all()

    # Group by race for top-pick analysis
    races_map = defaultdict(list)
    for row in rows:
        key = (row[1], row[2])  # meeting_id, race_number
        races_map[key].append(row)

    buckets = {
        'Very Fast (2s+ faster)':    {'races': 0, 'wins': 0, 'profit': 0.0},
        'Fast (1-2s faster)':        {'races': 0, 'wins': 0, 'profit': 0.0},
        'Above Par (0.3-1s faster)': {'races': 0, 'wins': 0, 'profit': 0.0},
        'Par (±0.3s)':               {'races': 0, 'wins': 0, 'profit': 0.0},
        'Below Par (0.3-1s slow)':   {'races': 0, 'wins': 0, 'profit': 0.0},
        'Slow (1-2s slower)':        {'races': 0, 'wins': 0, 'profit': 0.0},
        'Very Slow (2s+ slower)':    {'races': 0, 'wins': 0, 'profit': 0.0},
        'No Par Data':               {'races': 0, 'wins': 0, 'profit': 0.0},
    }

    total_horses = 0
    par_matched  = 0

    def parse_form_time(t):
        if not t or ':' not in t:
            return None
        try:
            parts = str(t).split(':')
            return float(parts[0]) * 60 + float(parts[1])
        except (ValueError, IndexError):
            return None

    def get_tempo_bucket(delta):
        if delta >= 2.0:   return 'Very Fast (2s+ faster)'
        if delta >= 1.0:   return 'Fast (1-2s faster)'
        if delta >= 0.3:   return 'Above Par (0.3-1s faster)'
        if delta >= -0.3:  return 'Par (±0.3s)'
        if delta >= -1.0:  return 'Below Par (0.3-1s slow)'
        if delta >= -2.0:  return 'Slow (1-2s slower)'
        return 'Very Slow (2s+ slower)'

    for key, horse_list in races_map.items():
        top = max(horse_list, key=lambda x: x[4] or 0)  # x[4] = score
        csv  = top[3] or {}
        won  = top[5] == 1
        sp   = top[6] or 0
        profit = (sp * stake - stake) if won else -stake
        total_horses += 1

        form_time_raw = csv.get('form time', '').strip()
        form_track    = (csv.get('form track') or '').strip().lower()
        form_dist     = str(csv.get('form distance', '') or '').strip()
        form_cond     = (csv.get('form track condition') or '').strip().lower()
        form_seconds  = parse_form_time(form_time_raw)

        bucket = 'No Par Data'

        if form_seconds and form_track and form_dist and form_cond:
            par_key = (form_track, form_dist, form_cond)
            par_seconds = par_lookup.get(par_key)
            if par_seconds:
                delta = par_seconds - form_seconds  # positive = horse's race was faster
                bucket = get_tempo_bucket(delta)
                par_matched += 1

        buckets[bucket]['races']  += 1
        buckets[bucket]['wins']   += 1 if won else 0
        buckets[bucket]['profit'] += profit

    result_list = []
    bucket_order = [
        'Very Fast (2s+ faster)', 'Fast (1-2s faster)', 'Above Par (0.3-1s faster)',
        'Par (±0.3s)',
        'Below Par (0.3-1s slow)', 'Slow (1-2s slower)', 'Very Slow (2s+ slower)',
        'No Par Data',
    ]
    for label in bucket_order:
        s = buckets[label]
        n = s['races']
        if n == 0:
            continue
        result_list.append({
            'label':       label,
            'races':       n,
            'wins':        s['wins'],
            'strike_rate': round(s['wins'] / n * 100, 1),
            'roi':         round(s['profit'] / (n * stake) * 100, 1),
            'profit':      round(s['profit'], 2),
        })

    db.session.expunge_all()
    db.session.remove()

    return jsonify({
        'buckets':      result_list,
        'total_horses': total_horses,
        'par_coverage': round(par_matched / total_horses * 100, 1) if total_horses else 0,
        'par_tracks':   len(par_lookup),
    })


# ----- Rate limits on buttons that spend paid API credit or start heavy jobs -----
# Every route above exists by now. Each member may press these a limited
# number of times an hour, so a stolen login or a stuck script cannot run up
# PuntingForm / Odds API bills or tie up the workers.
_COSTLY_ENDPOINT_LIMITS = {
    'api_afl_sync_fixtures': '30 per hour',
    'api_afl_sync_ladder': '30 per hour',
    'api_afl_sync_player_stats': '30 per hour',
    'api_afl_sync_props': '30 per hour',
    'api_afl_sync_match_markets': '30 per hour',
    'api_afl_refresh': '30 per hour',
    'mma.api_mma_sync_odds': '30 per hour',
    'api_import_meeting': '60 per hour',
    'update_scratchings': '60 per hour',
    'fetch_automatic_results': '60 per hour',
    'backtest_run_now': '5 per hour',
    'pattern_finder_run': '10 per hour',
}
for _endpoint, _limit in _COSTLY_ENDPOINT_LIMITS.items():
    if _endpoint in app.view_functions:
        app.view_functions[_endpoint] = limiter.limit(_limit, methods=['POST'])(app.view_functions[_endpoint])
