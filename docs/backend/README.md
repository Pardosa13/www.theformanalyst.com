# Back end

A Flask app (`app.py`) on Railway, with Postgres. Scoring runs in Node
(`analyzer.js`); the ML models run in Python. Python modules sit in the
repository root because Railway starts the app from there (`gunicorn app:app`).

## Core

| File | Job |
|---|---|
| `app.py` | The Flask app: login, racing pages, analytics APIs, Best Bets, chat |
| `models.py` | Database tables (users, meetings, races, horses, predictions, results, bets) |
| `security.py` | HTTPS redirect, security headers, real visitor IP behind Railway, upload size caps, rate-limit keys, `SECURITY|` log lines |
| `invites.py` | Sign-up links: admin enters an email, the person picks a username and password. Emails through Resend when `RESEND_API_KEY` and `INVITE_FROM_EMAIL` are set. Accounts made this way are view-only members (`MEMBER_PAGES` in `app.py`) |
| `analyzer.js` | Finds the components that fit each runner, run by `app.py` through Node |
| `analyzer_points.py` | Learns each component's points from past results every morning and scores runners with them |
| `notes_parsing.py` | Turns analyzer notes into scoring components |
| `scoring_versions.py` | Keeps scores comparable across formula versions |
| `scratchings.py` | Scratching rules |
| `strike_rate_matching.py` | Jockey and trainer strike-rate matching |

## Racing data and odds

| File | Job |
|---|---|
| `puntingform_service.py` | PuntingForm API client (meetings, form, results) |
| `ladbrokes.py` | Ladbrokes live odds and Next To Go |
| `exotic_dividends.py` | Saves tote dividends (Win, Place, Quinella, Exacta, Trifecta, First Four, Quaddie and other multis) from Ladbrokes into `race_dividends`. Run by `results_settle.py`. Ladbrokes keeps about two weeks; `data/ladbrokes_dividends_2026-12.json` backfills from 2 Dec 2026. |
| `exotics_report.py` | Would exotics on our picks have paid: Quinella, Exacta, Trifecta, First Four, Quaddies, Doubles, Treble on the ML or analyzer top picks, at the saved tote dividends, plus a $10 flexi Quaddie tracker (top 4 in each leg). Shown on ML Data and Data (`/api/exotics-report`), and printed by the `exotics` audit task. |
| `odds_ingest.py` | Saves live pre-race odds, and the runners our card is missing (Railway cron, every 5 minutes) |
| `first_starters.py` | Horses with no form file (mostly first starters): finds them in the Ladbrokes field, gives them the market's chance, shrinks our runners' shown chances to fit. `results_settle.py` saves their finish and SP after the race |
| `bet_alerts.py` | Every 5 minutes (Railway cron), about one pass a minute: works out and stores the Best Bets picks of every race 1-30 minutes from its jump (the last check before the jump decides), Telegram reminder for each Super Bet, 3yo colt pick and LAY bet 3-10 minutes out, and an OFF message if one drops out |
| `oracle_bot.py` | Always on (its own Railway service, not a cron): Oracle AI on Telegram. Answers the owner only, sends the morning brief and night review, and watches live prices for the ML's top picks. `python oracle_bot.py --check` tests its settings and sends nothing |
| `oracle_brain.py` | Oracle's instructions and the Claude loop, with the cost cap on every call |
| `oracle_tools.py` | What Oracle can look at and write down, by stage (1-4). Database questions run on a login (`oracle_reader`) that can read only the tables in `READABLE_TABLES` |
| `oracle_skeptic.py` | Argues against each Oracle price alert before it is sent: free rules first, then a Claude look for late news inside its own daily cap (`ORACLE_SKEPTIC_LIMIT_USD`). Labels the paper bet keep, drop, recheck or unchecked. It never hides an alert or touches Best Bets |
| `oracle_store.py` | Oracle's settings, spending, bet maths, paper bets and records |
| `oracle_routes.py` | The admin-only `/oracle` page |
| `market_probability.py` | Market win chances, corrected for favourite-longshot bias |
| `book_quality.py` | Checks a race's price data is complete enough to learn from |
| `admin/betfair_mapping.py` | Betfair market mapping (see [betfair.md](betfair.md)) |

## Machine learning

| File | Job |
|---|---|
| `backtest.py` | Model training (Railway cron). On the training day (`ML_TRAINING_WEEKDAY`, default Tuesday, Melbourne) it runs the weekly competition and then the daily refit; on other days only the daily refit (`ML_JOB_MODE` forces either) |
| `daily_refit.py` | Refits the active champion on every race up to yesterday, checks it against the champion and saves it to `ml_daily_refit`. Live scoring uses a fresh usable refit, else the weekly champion |
| `point_in_time_rates.py` | Jockey/trainer form as it stood before each past race, so training never sees later results |
| `ml_predict.py` | Scores runners with the active champion model |
| `ml_shadow_routes.py` | Shadow ML pages and APIs |
| `model_classes.py` | Shared model classes and Kelly staking maths |
| `models/` | Saved model files |
| `pattern_finder.py` | Pattern Finder: searches past races for profitable betting patterns, tests them on unseen races and a luck check, retires ones that stop working (weekly, after the backtest) |
| `pattern_routes.py` | Pattern Finder page |

## Race Animations

`race_animation_routes.py` (page and APIs), `race_animation_scoring.py`
(prediction score), `race_animation_calibration.py` (fits the race to the
result), `race_animation_tuning.py` (picks weightings from history).

## AFL

| File | Job |
|---|---|
| `afl_routes.py` | AFL pages and APIs |
| `afl_db.py` | AFL tables and helpers |
| `afl_data.py` | AFL data sources |
| `afl_sync.py` | Nightly sync (Railway cron) |
| `afl_backtest.py` | AFL model training and scoring |
| `afl_weather.py` | Weather backfill |
| `afl_setup.py` | One-time setup |
| `afl_fix_2026_ids.py` | One-off 2026 player ID repair (run by a workflow) |
| `data/` | AFL stats CSVs |

## UFC / MMA

`mma_routes.py` (pages), `mma_models.py` (tables), `mma_data.py` (odds),
`mma_sync.py` (weekly sync), `mma_backtest.py` (accuracy report),
`mma_name_utils.py` (fighter names), `mma_seed.py` (one-time import),
`ufc_price_test.py` (every 3 hours at weekends: pretend bets on a bookie paying well above the average).

## Personal tools

`bet_tracker.py` (bet log, admin only) and `budget_tracker.py` (household budget).

## Scripts and jobs

| Where | What |
|---|---|
| `scripts/` | One-off audits, repairs and model promotion tools |
| `scripts/migrations/` | One-off database column and data repairs |
| `migrations/` | Alembic schema migrations |
| `.github/workflows/` | Tests on every push; odds ingest, MMA sync, AFL stats fetch |

## Tests

`tests/` holds the Python and Node tests. Run them with `python -m pytest tests`.
They also run on every push.
