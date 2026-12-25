from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime

db = SQLAlchemy()

class User(UserMixin, db.Model):
    """User accounts"""
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime)
    bet_tracker_starting_bankroll = db.Column(db.Float, default=0.0)  # Bet Tracker feature
    # Signed up from an invite link: may only view the four member pages
    # (MEMBER_PAGES in app.py) and may not change anything.
    member_only = db.Column(db.Boolean, default=False)
    
    # Relationships
    meetings = db.relationship('Meeting', backref='user', lazy=True, cascade='all, delete-orphan')
    
    def set_password(self, password):
        """Hash and set password"""
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        """Check if password matches"""
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        """Value stored in the login cookie: the account id and a password fingerprint.

        When the password changes the fingerprint changes, so every browser
        still signed in with the old password is logged out (load_user in
        app.py checks it).
        """
        from security import session_fingerprint
        return f"{self.id}:{session_fingerprint(self.password_hash)}"

    def __repr__(self):
        return f'<User {self.username}>'


class Invite(db.Model):
    """A sign-up link sent to one email address.

    Only a hash of the link's secret is stored, so a copy of the database
    cannot be used to sign up. Each link works once and runs out after a few
    days (invites.py).
    """
    __tablename__ = 'invites'

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)
    used_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    revoked_at = db.Column(db.DateTime)
    email_sent = db.Column(db.Boolean, default=False)


class Meeting(db.Model):
    """Racing meetings uploaded by users"""
    __tablename__ = 'meetings'
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    meeting_name = db.Column(db.String(200), nullable=False)
    track = db.Column(db.String(100))
    date = db.Column(db.Date)
    csv_data = db.Column(db.Text)  # Store original CSV
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    puntingform_id = db.Column(db.String(255))  # PuntingForm API meeting ID
    auto_imported = db.Column(db.Boolean, default=False)  # True if imported from API
    rail_position = db.Column(db.Integer, default=0)   # 0=True, 1-15 = metres out
    pace_bias = db.Column(db.Integer, default=0)        # -2 to +2 (neg=backmarkers, pos=leaders)
    # Daily automation (daily_run.py): True when the track rating or rail was
    # not available from PuntingForm and a fallback was used. condition_source
    # says where the rating came from: conditions / expected / default / manual.
    provisional = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    condition_source = db.Column(db.String(20), nullable=True)
    
    # Relationships
    races = db.relationship('Race', backref='meeting', lazy=True, cascade='all, delete-orphan')
    
    def __repr__(self):
        return f'<Meeting {self.meeting_name}>'


class Race(db.Model):
    """Individual races within a meeting"""
    __tablename__ = 'races'
    
    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey('meetings.id'), nullable=False)
    race_number = db.Column(db.Integer, nullable=False)
    distance = db.Column(db.String(50))
    race_class = db.Column(db.String(50))
    track_condition = db.Column(db.String(50))
    
    # NEW: PuntingForm V2 API data (richer than CSV)
    speed_maps_json = db.Column(db.JSON, nullable=True)
    ratings_json = db.Column(db.JSON, nullable=True)
    sectionals_json = db.Column(db.JSON, nullable=True)

    # Scheduled start (naive UTC). Filled from Ladbrokes or the CSV the first
    # time a rescore asks whether the race has started. See scoring_integrity.
    start_time_utc = db.Column(db.DateTime, nullable=True)
    # True when the race has some results but too few to trust (most manual
    # uploads only recorded the placegetters). Every stat, backtest and ML
    # training query skips these races. See refresh_results_incomplete_flags.
    results_incomplete = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Rail position and time used the last time this race's scores were
    # written (track_condition holds the rating used).
    scored_rail_position = db.Column(db.Integer, nullable=True)
    scored_at = db.Column(db.DateTime, nullable=True)
    
    horses = db.relationship('Horse', backref='race', lazy=True, cascade='all, delete-orphan')
    
    def __repr__(self):
        return f'<Race {self.meeting_id}-{self.race_number}>'


class Horse(db.Model):
    """Horses in each race with all their data"""
    __tablename__ = 'horses'
    
    id = db.Column(db.Integer, primary_key=True)
    race_id = db.Column(db.Integer, db.ForeignKey('races.id'), nullable=False)
    horse_name = db.Column(db.String(100), nullable=False)
    barrier = db.Column(db.Integer)
    weight = db.Column(db.Float)
    jockey = db.Column(db.String(100))
    trainer = db.Column(db.String(100))
    form = db.Column(db.String(50))
    
    # Store all CSV data as JSON for flexibility
    csv_data = db.Column(db.JSON)
    is_scratched = db.Column(db.Boolean, default=False)  # NEW LINE
    
    # Relationships
    prediction = db.relationship('Prediction', backref='horse', uselist=False, cascade='all, delete-orphan')
    
    def __repr__(self):
        return f'<Horse {self.horse_name}>'


class Prediction(db.Model):
    """Predictions/scores generated by your algorithm"""
    __tablename__ = 'predictions'
    
    id = db.Column(db.Integer, primary_key=True)
    horse_id = db.Column(db.Integer, db.ForeignKey('horses.id'), nullable=False)
    score = db.Column(db.Float, nullable=False)
    predicted_odds = db.Column(db.String(20))
    win_probability = db.Column(db.String(20))
    performance_component = db.Column(db.String(20))
    base_probability = db.Column(db.String(20))
    notes = db.Column(db.Text)
    calculated_at = db.Column(db.DateTime, default=datetime.utcnow)
    best_bet_flagged_at = db.Column(db.DateTime, nullable=True)  # NEW: Track when this appeared on Best Bets
    # Display ranking score: the model's probabilities stretched onto 0-100
    # within each race (top runner 100, bottom 0). For ordering only — never a
    # probability. See ml_win_probability.
    ml_score = db.Column(db.Float, nullable=True)
    # The model's own race win probability for this runner (0-1, summing to 1
    # across the race's field at scoring time, after any validated market
    # blend). The only number value edge, Kelly staking and the ML book may
    # read as "how likely is this horse to win". NULL for runners scored before
    # it was stored; those races are not priced until re-scored.
    ml_win_probability = db.Column(db.Float, nullable=True)
    # Snapshot of the live, pre-race Ladbrokes badges shown on Best Bets.  The
    # bit mask is 1=sweet spot, 2=full consensus and 4=20+ ML gap.
    ladbrokes_signal_mask = db.Column(db.Integer, nullable=False, default=0)
    ladbrokes_signal_price = db.Column(db.Float, nullable=True)
    ladbrokes_signals_captured_at = db.Column(db.DateTime, nullable=True)
    # Best Bets tracking: comma list of the routes that qualified the horse
    # (maiden, favourite, proven_edge) and a JSON map of badge -> signals.
    best_bet_routes = db.Column(db.String(100), nullable=True)
    best_bet_badges = db.Column(db.Text, nullable=True)
    best_bet_qualified_at = db.Column(db.DateTime, nullable=True)
    # ML Value Edge tracking: captured once, pre-race, the first time this horse's
    # model-vs-market edge cleared VALUE_EDGE_MIN_THRESHOLD_PCT (app.py). Never
    # overwritten afterwards, so this is an honest pre-race snapshot rather than
    # something reconstructed from the closing price/result.
    value_edge_pct = db.Column(db.Float, nullable=True)
    value_edge_ml_win_prob_pct = db.Column(db.Float, nullable=True)
    value_edge_price = db.Column(db.Float, nullable=True)
    value_edge_captured_at = db.Column(db.DateTime, nullable=True)
    # Fraction of bankroll the joint Kelly solver allocates to this runner,
    # computed against the live market price for the race and refreshed
    # whenever the ML meeting view is rendered pre-race. NULL or 0 means the
    # solver backed nothing here — the runner is not a value bet at that price.
    kelly_stake_pct = db.Column(db.Float, nullable=True)
    # When ml_score / ml_win_probability were last written.
    ml_scored_at = db.Column(db.DateTime, nullable=True)
    # The weekly champion's own win probability, saved beside
    # ml_win_probability when live scoring used the daily refit of it
    # (daily_refit.py), so the two can be compared on the same races before
    # the jump. Raw, like ml_win_probability.
    ml_weekly_win_probability = db.Column(db.Float, nullable=True)
    # The two inputs to `score`, kept apart so we can tell which one carries
    # an edge. analyzer_raw_score is analyzer.js's own points total before any
    # blending; pfai_score is PuntingForm's PFAI rating (NULL when missing).
    # `score` was 25% analyzer + 75% PFAI until 26 Dec 2026. Since then it is the
    # learned points total (analyzer_points.py), then rail/pace bias.
    analyzer_raw_score = db.Column(db.Float, nullable=True)
    pfai_score = db.Column(db.Float, nullable=True)
    # JSON [[component, points], ...] behind a learned `score`. NULL means the
    # score is an old one, from the hand-typed points and PFAI.
    points_breakdown = db.Column(db.Text, nullable=True)
    # Phase 4 calibration (calibrate.py): the analyzer's honest win probability
    # (race sums to 1, no margin) and the fair price 1/p. Shown only once a
    # calibration run passes its test-set check.
    calibrated_win_prob = db.Column(db.Float, nullable=True)
    calibrated_price = db.Column(db.Float, nullable=True)

    def __repr__(self):
        return f'<Prediction {self.horse_id}: {self.score}>'


class ScoreHistory(db.Model):
    """One row per change to a runner's score, rated price or ML score."""
    __tablename__ = 'score_history'

    id = db.Column(db.Integer, primary_key=True)
    horse_id = db.Column(db.Integer, nullable=False, index=True)
    race_id = db.Column(db.Integer, nullable=False, index=True)
    changed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # upload / scratching / pace_bias / rail / ml
    reason = db.Column(db.String(20), nullable=False)
    old_score = db.Column(db.Float, nullable=True)
    new_score = db.Column(db.Float, nullable=True)
    old_price = db.Column(db.Float, nullable=True)
    new_price = db.Column(db.Float, nullable=True)
    old_ml_score = db.Column(db.Float, nullable=True)
    new_ml_score = db.Column(db.Float, nullable=True)
    detail = db.Column(db.String(200), nullable=True)
        
class Result(db.Model):
    """Actual race results for tracking model performance
    
    finish_position codes:
    - 1, 2, 3, 4 = actual finishing positions
    - 5 = unplaced (ran but finished 5th or worse)
    - 0 = scratched (did not run)
    """
    __tablename__ = 'results'
    
    id = db.Column(db.Integer, primary_key=True)
    horse_id = db.Column(db.Integer, db.ForeignKey('horses.id'), nullable=False, unique=True)  # one result per horse
    finish_position = db.Column(db.Integer, nullable=False)  # 0=scratched, 1-4=placed, 5=unplaced
    sp = db.Column(db.Float, nullable=True)  # NULL for scratched horses
    # Betfair Starting Price, from the monthly Betfair data files (bsp_import.py).
    bsp = db.Column(db.Float, nullable=True)
    recorded_at = db.Column(db.DateTime, default=datetime.utcnow)
    recorded_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    
    # Relationships
    horse = db.relationship('Horse', backref=db.backref('result', uselist=False, cascade='all, delete-orphan'))
    user = db.relationship('User', backref='recorded_results')
    
    @property
    def is_scratched(self):
        """Check if this horse was scratched"""
        return self.finish_position == 0
    
    @property
    def actually_ran(self):
        """Check if this horse actually competed"""
        return self.finish_position > 0
    
    def __repr__(self):
        if self.finish_position == 0:
            return f'<Result {self.horse_id}: SCRATCHED>'
        return f'<Result {self.horse_id}: P{self.finish_position} @ ${self.sp}>'


class RaceDividend(db.Model):
    """Tote dividends for a race, as Ladbrokes published them (exotic_dividends.py).

    One row per bet type, tote and winning combination: Win, Place (one row
    per placegetter), Quinella, Exacta, Trifecta, First Four, and any other
    product Ladbrokes lists. `runners` is the winning runner (TAB) numbers in
    finishing order, joined by '-', e.g. '12-7-11'. Dividends are per $1.
    Only final dividends are saved.
    """
    __tablename__ = 'race_dividends'
    __table_args__ = (
        db.UniqueConstraint('race_id', 'product', 'tote', 'runners', name='uq_race_dividend'),
    )

    id = db.Column(db.Integer, primary_key=True)
    race_id = db.Column(db.Integer, db.ForeignKey('races.id', ondelete='CASCADE'), nullable=False, index=True)
    product = db.Column(db.String(40), nullable=False)   # Ladbrokes product_name, e.g. 'Trifecta'
    tote = db.Column(db.String(10), nullable=False, default='')  # NSW, VIC, QLD
    runners = db.Column(db.String(60), nullable=False, default='')
    dividend = db.Column(db.Float, nullable=True)
    pool_size = db.Column(db.Float, nullable=True)
    jackpot_size = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(20), nullable=True)
    ladbrokes_event_id = db.Column(db.String(64), nullable=True)
    source = db.Column(db.String(20), nullable=False, default='live')  # live, or backfill (saved file)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)


class UnratedRunner(db.Model):
    """A runner Ladbrokes has in one of our races that our card does not.

    Mostly first starters: PuntingForm's form file leaves out a horse that has
    never raced. Kept apart from `horses` so no score, record or training set
    ever counts them. Rewritten by odds_ingest.py on each poll until the
    market closes (first_starters.py).
    """
    __tablename__ = 'unrated_runners'

    id = db.Column(db.Integer, primary_key=True)
    race_id = db.Column(db.Integer, db.ForeignKey('races.id', ondelete='CASCADE'), nullable=False, index=True)
    tab_number = db.Column(db.Integer, nullable=True)
    horse_name = db.Column(db.String(100), nullable=False)
    barrier = db.Column(db.Integer, nullable=True)
    weight = db.Column(db.Float, nullable=True)
    jockey = db.Column(db.String(100), nullable=True)
    trainer = db.Column(db.String(100), nullable=True)
    breeding = db.Column(db.String(150), nullable=True)
    first_starter = db.Column(db.Boolean, nullable=False, default=False)  # no past starts listed
    price = db.Column(db.Float, nullable=True)
    place_price = db.Column(db.Float, nullable=True)
    market_chance = db.Column(db.Float, nullable=True)  # the market's fair win chance, 0-1
    # Filled in after the race by results_settle.py, same meaning as on Result:
    # 1-4 placing, 5 unplaced, 0 did not run, NULL no result yet.
    finish_position = db.Column(db.Integer, nullable=True)
    sp = db.Column(db.Float, nullable=True)
    captured_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class Component(db.Model):
    """Betting components with performance tracking for Best Bets feature"""
    __tablename__ = 'components'
    
    id = db.Column(db.Integer, primary_key=True)
    component_name = db.Column(db.String(200), unique=True, nullable=False)
    component_key = db.Column(db.String(120), index=True)  # Stable matching key for Best Bets
    is_active = db.Column(db.Boolean, default=True)  # Show on Best Bets page
    min_roi = db.Column(db.Float, default=10.0)  # Minimum ROI threshold
    min_appearances = db.Column(db.Integer, default=10)  # Minimum sample size
    
    # Display stats (manually updated by you from Data page)
    appearances = db.Column(db.Integer, default=0)
    wins = db.Column(db.Integer, default=0)
    strike_rate = db.Column(db.Float, default=0.0)
    roi_percentage = db.Column(db.Float, default=0.0)
    
    notes = db.Column(db.Text)  # Optional notes about this component
    last_updated = db.Column(db.DateTime, default=datetime.utcnow)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    def __repr__(self):
        return f'<Component {self.component_name}: {self.roi_percentage}% ROI>'
    
    @property
    def display_label(self):
        """Formatted label for display"""
        if self.appearances > 0:
            return f"{self.component_name} ({self.strike_rate:.1f}% SR, {self.roi_percentage:+.1f}% ROI, N={self.appearances})"
        return self.component_name


class StrikeRate(db.Model):
    """PuntingForm trainer/jockey strike-rate snapshots."""
    __tablename__ = 'strike_rates'

    id = db.Column(db.Integer, primary_key=True)
    type = db.Column(db.String(20), nullable=False, index=True)
    jurisdiction = db.Column(db.Integer, nullable=False, default=2, index=True)
    entity_id = db.Column(db.String(64), nullable=True, index=True)
    normalised_name = db.Column(db.String(255), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    start_date = db.Column(db.String(50))
    l100_wins = db.Column(db.Integer, default=0)
    l100_runs = db.Column(db.Integer, default=0)
    career_wins = db.Column(db.Integer, default=0)
    career_runs = db.Column(db.Integer, default=0)
    career_expected_wins = db.Column(db.Float)
    l100_expected_wins = db.Column(db.Float)
    career_actual_to_expected = db.Column(db.Float)
    last100_actual_to_expected = db.Column(db.Float)
    raw_csv_row = db.Column(db.JSON)
    raw_data = db.Column(db.JSON)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_strike_rates_entity_lookup', 'type', 'jurisdiction', 'entity_id'),
        db.Index('ix_strike_rates_name_lookup', 'type', 'jurisdiction', 'normalised_name'),
    )

    def __repr__(self):
        return f'<StrikeRate {self.type} {self.name}>'


class Bet(db.Model):
    """James's personal bet log across all sports (admin-only Bet Tracker feature)"""
    __tablename__ = 'bets'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    date_placed = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    sport = db.Column(db.String(30), nullable=False, default='Horse Racing')
    event_track = db.Column(db.String(200))  # race/track/fixture/event name
    selection = db.Column(db.String(200), nullable=False)  # horse/team/fighter/player backed
    bookie = db.Column(db.String(50))
    stake = db.Column(db.Float, nullable=False)
    odds = db.Column(db.Float, nullable=False)
    result = db.Column(db.String(20), nullable=False, default='pending')  # pending/won/lost/refunded
    payout = db.Column(db.Float, default=0.0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('bets', lazy=True, cascade='all, delete-orphan'))

    @property
    def profit(self):
        """Net profit/loss for this bet. Pending bets don't affect profit yet."""
        if self.result == 'won':
            return round((self.payout or 0.0) - self.stake, 2)
        if self.result == 'lost':
            return round(-self.stake, 2)
        return 0.0

    def __repr__(self):
        return f'<Bet {self.sport}: {self.selection} ({self.result})>'


class BudgetCategory(db.Model):
    """Budget Tracker fortnightly expense category. Shared between both accounts."""
    __tablename__ = 'budget_categories'

    id = db.Column(db.Integer, primary_key=True)
    group_name = db.Column(db.String(100), nullable=False)
    category_name = db.Column(db.String(100), nullable=False)
    default_allowance = db.Column(db.Float, nullable=False, default=0.0)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_debt_payment = db.Column(db.Boolean, default=False)  # feeds the debt_tracker payoff schedule

    def __repr__(self):
        return f'<BudgetCategory {self.group_name}/{self.category_name}>'


class BudgetFortnight(db.Model):
    """One row per fortnight period tracked in the Budget Tracker."""
    __tablename__ = 'budget_fortnights'

    id = db.Column(db.Integer, primary_key=True)
    fortnight_number = db.Column(db.Integer, unique=True, nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)

    def __repr__(self):
        return f'<BudgetFortnight #{self.fortnight_number} {self.start_date}–{self.end_date}>'


class BudgetEntry(db.Model):
    """Actual spend logged against a category for a given fortnight. Shared data — not per-user."""
    __tablename__ = 'budget_entries'

    id = db.Column(db.Integer, primary_key=True)
    fortnight_id = db.Column(db.Integer, db.ForeignKey('budget_fortnights.id'), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('budget_categories.id'), nullable=False)
    actual_spend = db.Column(db.Float, nullable=False, default=0.0)
    updated_by = db.Column(db.String(80))  # username of whoever last logged this entry
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    fortnight = db.relationship('BudgetFortnight', backref=db.backref('entries', lazy=True, cascade='all, delete-orphan'))
    category = db.relationship('BudgetCategory', backref=db.backref('entries', lazy=True, cascade='all, delete-orphan'))

    __table_args__ = (
        db.UniqueConstraint('fortnight_id', 'category_id', name='uq_budget_entry_fortnight_category'),
    )

    def __repr__(self):
        return f'<BudgetEntry fortnight={self.fortnight_id} category={self.category_id}: {self.actual_spend}>'


class DebtConfig(db.Model):
    """Editable assumptions for the credit card payoff tracker (single shared row)."""
    __tablename__ = 'debt_tracker_config'

    id = db.Column(db.Integer, primary_key=True)
    starting_balance = db.Column(db.Float, nullable=False, default=23000.0)
    annual_interest_rate = db.Column(db.Float, nullable=False, default=20.0)  # percent
    planned_fortnightly_payment = db.Column(db.Float, nullable=False, default=1455.14)
    updated_by = db.Column(db.String(80))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DebtTracker(db.Model):
    """Auto-generated credit card payoff schedule — one row per fortnight, recalculated on write."""
    __tablename__ = 'debt_tracker'

    id = db.Column(db.Integer, primary_key=True)
    fortnight_number = db.Column(db.Integer, unique=True, nullable=False)
    starting_balance = db.Column(db.Float, nullable=False)
    interest_rate = db.Column(db.Float, nullable=False)
    balance_start = db.Column(db.Float, nullable=False)
    interest = db.Column(db.Float, nullable=False)
    planned_payment = db.Column(db.Float, nullable=False)
    actual_paid = db.Column(db.Float, nullable=False)
    balance_end = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<DebtTracker #{self.fortnight_number}: {self.balance_start} -> {self.balance_end}>'


class ChatMessage(db.Model):
    """Chat messages between users and Claude AI assistant"""
    __tablename__ = 'chat_messages'
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # 'user' or 'assistant'
    content = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    session_id = db.Column(db.String(50))
    
    user = db.relationship('User', backref='chat_messages')
    
    def __repr__(self):
        return f'<ChatMessage {self.role}: {self.content[:30]}...>'


class PatternRule(db.Model):
    """A betting pattern found by pattern_finder.py.

    status: proven (passed the unseen-races test, now tracked live) or
    retired (stopped working on races run after it was proven). Retired
    rules are never brought back automatically.
    """
    __tablename__ = 'pattern_rules'

    id = db.Column(db.Integer, primary_key=True)
    # Sorted condition keys joined by ' & ': the same pattern always gets the same key.
    rule_key = db.Column(db.String(500), unique=True, nullable=False)
    conditions_json = db.Column(db.Text, nullable=False)
    label = db.Column(db.String(500), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='proven')
    proven_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Last race date in the data the rule was proven on. Live record = races after it.
    proven_through = db.Column(db.Date, nullable=True)
    retired_at = db.Column(db.DateTime, nullable=True)
    retire_reason = db.Column(db.String(300), nullable=True)
    # Frozen at proving: {"discovery": {...}, "test": {...}}
    history_json = db.Column(db.Text, nullable=True)
    # Refreshed every run: results on races after proven_through.
    live_json = db.Column(db.Text, nullable=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<PatternRule {self.id} {self.status}: {self.label[:40]}>'


class PatternFinderRun(db.Model):
    """One run of pattern_finder.py: what was searched and what came out."""
    __tablename__ = 'pattern_finder_runs'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    status = db.Column(db.String(20), nullable=False, default='complete')
    report_json = db.Column(db.Text, nullable=True)


class BetAlertSent(db.Model):
    """One Telegram reminder sent by bet_alerts.py, so a pick is never sent twice."""
    __tablename__ = 'bet_alerts_sent'
    __table_args__ = (db.UniqueConstraint('horse_id', 'kind', name='uq_bet_alert_horse_kind'),)

    id = db.Column(db.Integer, primary_key=True)
    horse_id = db.Column(db.Integer, db.ForeignKey('horses.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)   # 'super', 'colt' or 'lay', plus '_off'
    sent_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


# ── Oracle AI (oracle_bot.py) ────────────────────────────────────────────────

class OracleState(db.Model):
    """Oracle's settings (stage, bank, paused) and one row per job already done."""
    __tablename__ = 'oracle_state'

    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class OracleMessage(db.Model):
    """The owner's Telegram chat with Oracle, both sides."""
    __tablename__ = 'oracle_messages'

    id = db.Column(db.Integer, primary_key=True)
    update_id = db.Column(db.BigInteger, unique=True, nullable=True)   # Telegram's id, so nothing is answered twice
    role = db.Column(db.String(10), nullable=False)                    # user / assistant
    text = db.Column(db.Text, nullable=False, default='')
    photo_id = db.Column(db.String(300), nullable=True)
    status = db.Column(db.String(10), nullable=False, default='done')  # new / working / done / failed
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class OracleSpend(db.Model):
    """What each Claude call cost, in US dollars."""
    __tablename__ = 'oracle_spend'

    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.Date, nullable=False, index=True)               # Melbourne day
    purpose = db.Column(db.String(30), nullable=False)
    model = db.Column(db.String(60))
    cost_usd = db.Column(db.Float, nullable=False, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class OracleNote(db.Model):
    """Something Oracle chose to remember, or a change to the site it suggests."""
    __tablename__ = 'oracle_notes'

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, default='memory')  # memory / proposal
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class OracleIdea(db.Model):
    """A betting idea, frozen the day it is written down. Only later races count for it."""
    __tablename__ = 'oracle_ideas'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    bet_sql = db.Column(db.Text, nullable=False)                       # one row per bet: event_date, won, odds
    side = db.Column(db.String(4), nullable=False, default='back')     # back / lay
    price_basis = db.Column(db.String(20), nullable=False)             # sp / betfair / bookie
    counts_after = db.Column(db.Date, nullable=False)                  # only events after this day are the test
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    past_json = db.Column(db.Text)
    forward_json = db.Column(db.Text)
    checked_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class OraclePick(db.Model):
    """A bet on paper: Oracle's own, or a tip from someone it is keeping score on."""
    __tablename__ = 'oracle_picks'

    id = db.Column(db.Integer, primary_key=True)
    pick_key = db.Column(db.String(200), unique=True, nullable=False)  # the same pick is never stored twice
    tipster = db.Column(db.String(100), nullable=False, default='Oracle')
    sport = db.Column(db.String(20), nullable=False)                   # Racing / AFL / UFC
    event = db.Column(db.String(200), nullable=False)
    event_date = db.Column(db.Date, nullable=False)
    selection = db.Column(db.String(200), nullable=False)
    odds = db.Column(db.Float, nullable=False)
    bookmaker = db.Column(db.String(100))
    chance = db.Column(db.Float)                                       # 0-1; empty for a tipster's pick
    source = db.Column(db.String(500))
    horse_id = db.Column(db.Integer, db.ForeignKey('horses.id', ondelete='SET NULL'), nullable=True)
    ref_id = db.Column(db.Integer, nullable=True)                      # UFC fight id or AFL selection id
    status = db.Column(db.String(10), nullable=False, default='pending')  # pending / won / lost / void
    profit_units = db.Column(db.Float)
    settled_note = db.Column(db.String(500))
    # The skeptic's view before the start (oracle_skeptic.py): keep / drop / recheck / unchecked, or
    # checking while it looks. Empty for tips and for bets from before it existed.
    skeptic_verdict = db.Column(db.String(10))
    skeptic_reason = db.Column(db.String(500))
    price_at = db.Column(db.DateTime)                                  # when the odds were seen (UTC)
    starts_at = db.Column(db.DateTime)                                 # the real jump (UTC), racing only
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    settled_at = db.Column(db.DateTime)
