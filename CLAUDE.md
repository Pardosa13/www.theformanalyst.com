# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

The Form Analyst (theformanalyst.com): an invite-only Flask site for Australian
horse racing analysis, with AFL and UFC hubs and two personal tools (bet
tracker, household budget). It runs on Railway with Postgres. Pushing to `main`
deploys the live site.

`docs/backend/README.md` and `docs/frontend/README.md` say what each Python
file and each page does. Read those rather than guessing from file names.
`docs/strategy-rethink-todo.md` holds the decisions log and parked work.

## Commands

CI uses Python 3.12 and Node 20. Use Python 3.12: the pinned `numpy==1.26.4`
does not install on 3.13.

```
pip install -r requirements.txt pytest
python -m pytest tests -q                              # everything
python -m pytest tests/test_best_bet_rules.py -q       # one file
python -m pytest tests/test_place_bet.py -k some_name  # one test
node --test tests/race-animation-engine.test.js        # Node suites on their own
python app.py                                          # run locally
```

- Tests need no secrets and no Postgres. `tests/conftest.py` forces an in-memory
  SQLite database, because many tests drop every table: never remove that line.
  They use SQLite and stubbed network
  calls. `tests/conftest.py` sets placeholder `PUNTINGFORM_API_KEY` and
  `SECRET_KEY`, because importing `app.py` fails without them.
- The Node suites (`tests/*.test.js`) are run by pytest through
  `tests/test_race_animation_engine.py`. They are skipped, not failed, when
  `node` is missing.
- There is no linter and no build step. `package.json` exists only for
  `papaparse`, which `analyzer.js` uses.
- With no `DATABASE_URL` the app falls back to a local SQLite file. Some
  queries are Postgres-only (JSON operators such as `csv_data->>'...'`,
  `SPLIT_PART`) and are wrapped in `try/except` so they return empty on SQLite.

## Before saying it is done

Use the `verify` skill (`.claude/skills/verify/`) after any change to the site.
It opens the changed pages on a phone and a desktop with a made-up race card,
runs the tests away from the live database, and lists the checks after a deploy.

## Going live

The owner's standing rule (24 Dec 2026). Pushing to `main` is going live.

**Put it live without asking, then tell the owner**: wording, layout and
display changes, once every test and the `verify` skill pass. That means
changes to how something looks or reads, not to how any number is worked out.

**Always ask first**: anything that touches scoring or the ML, bet rules or
picks, stakes, the database, logins or who can see what, or spending money.
Also ask for anything not clearly on the first list, and for a change that
mixes both.

- Push only the work the owner asked for in this session. Never sweep in other
  branches or unfinished work.
- After it goes live, check the site. If something broke, tell the owner at once.
- This covers pushing to `main` only. It is not a yes to deleting things,
  changing Railway settings or posting anything in public.

## Architecture

### Flat layout, one big app

Every Python module sits in the repository root because Railway starts
`gunicorn app:app` from there (`Procfile`). Do not move modules into packages.

`app.py` is about 12,000 lines: login, racing pages, analytics APIs, Best Bets,
chat. Other areas attach through `register_*_routes(app, ...)` functions
(`afl_routes`, `mma_routes`, `race_animation_routes`, `ml_shadow_routes`,
`pattern_routes`, `bet_tracker`, `budget_tracker`), not Flask blueprints. Search
`app.py` by function name; do not read it top to bottom.

### Database changes happen at startup, not through Alembic

`app.py` runs `db.create_all()` on import, then a long series of
"if the column is missing, `ALTER TABLE ... ADD COLUMN`" blocks. To add a
column: add it to the model in `models.py` **and** add a matching guarded
`ALTER TABLE` block in `app.py`. `migrations/` and `scripts/migrations/` are
old one-offs and are not part of the deploy.

AFL tables live in `afl_db.py` and UFC tables in `mma_models.py`, not in
`models.py`.

### Three ratings per runner

1. **Analyzer** (`analyzer.js` + `analyzer_points.py`): `run_analyzer()` in
   `app.py` pipes JSON to `node analyzer.js` over stdin and reads JSON back. Its
   free-text `notes` are turned into components by `notes_parsing.py`. Since
   26 Dec 2026 the score is the sum of each component's points, learned from win
   rates over every settled race and refitted each morning by `backtest.py`
   (table `analyzer_points_runs`); a race averages 50. No PFAI, no price for
   today's race. `Prediction.points_breakdown` is set on these scores and NULL on
   older ones (hand-typed points, 75% PFAI). The points typed in the notes only
   identify components now. Do not change their wording or numbers without
   `notes_parsing.py`. The ML reads the analyzer score and points as inputs.
2. **PFAI**: PuntingForm's own score, read from the CSV/API data stored on
   `Horse.csv_data`.
3. **ML** (`ml_predict.py`): the active "champion" model, blended with the
   market. `backtest.py` trains challengers weekly and promotes a champion;
   `daily_refit.py` refits that champion every morning on all races up to
   yesterday, and live scoring uses the refit when its checks pass
   (`ML_USE_DAILY_REFIT=0` turns that off).
   Having no active champion is a supported state: the site then shows no ML
   picks.

Data model: `Meeting` → `Race` → `Horse` → `Prediction` (scores, prices, ML
fields, Best Bets tracking) and `Result`.

### Rules that keep the numbers honest

These exist because each one was broken before. Keep them intact.

- **No look-ahead.** Training and stats may only use what was known before the
  race. `point_in_time_rates.py` rebuilds jockey/trainer form as it stood then.
  ML is judged only on forward data (`ml_scored_at` before the start); ML scores
  from before 16 Oct 2026 were computed after the race.
- **Started races are never rescored.** See `scoring_integrity.py` and the
  rescore path in `daily_run.py`.
- **Champion Scores from different formula versions are not comparable.** Use
  `scoring_versions.py` helpers before putting scores on one chart or table.
- **Races with incomplete results are excluded** from training and stats
  (`Race.results_incomplete`, `book_quality.py`).
- **Model classes must live in `model_classes.py`**, never inside
  `backtest.py`. A class defined in a script pickles as `__main__.X` and then
  fails to load under gunicorn.
- **One horse-name matcher:** `runner_names.py`. Do not add another name
  cleaner for a new import.
- **Stored raw fields stay raw** (`predicted_odds`, `win_probability`,
  `ml_win_probability`). Pages show calibrated fair prices worked out at
  display time; stats, value edge and Kelly read the raw fields.

### First starters

PuntingForm's form file leaves out horses that have never raced, so they are
not in `horses`. `odds_ingest.py` saves them from Ladbrokes into
`unrated_runners` (`first_starters.py`). Before Ladbrokes is read,
`daily_run.py` fills them from PuntingForm's "fields" feed with no price, and
adds a race where nobody has raced as a `Race` with no `horses`: code that
loops over races must cope with that. The race pages show them in
win-chance order with an estimated chance (`set_chances`): the average for a
first starter in that field size (12% / 9% / 6%) until there is a price, then
90% price and 10% that average. Their score is marked "estimate". A race with first
starters is scored as one field on both race pages and the printed guide
(`show_scores`: best win chance 100, worst 0), so our runners' *shown* scores
change too (`shown_score`, `ml_shown_score`); other races show the real score. None of it is stored. After the race
`results_settle.py` saves their finish and SP on their own `unrated_runners` rows,
never in `results`, so no stat or training set reads them. Our runners'
*shown* chances make room for the estimate (`unrated_shown`), but value edge and
Kelly use the market's own share (`unrated_share`). Stored scores and
probabilities are not changed. The favourite is worked out over the whole field.
Best Bets makes no picks in a race where they hold `HOLD_BACK_SHARE` or more.

### Best Bets

`best_bet_rules.py` holds the current rules (three trials on the ML's top
pick, three 3yo colt trials added 21 Dec 2026, plus one LAY rule; three losing rules were dropped on 17 Dec 2026 and
their keys kept in `DROPPED_RULE_KEYS`). They need live Ladbrokes prices. `bet_alerts.py` (a Railway cron, every 5
minutes, about one pass a minute) works out and stores the picks of every race
1-30 minutes from its real Ladbrokes jump, whether or not anyone is logged on.
Each check sets the race's picks to exactly what fits then
(`set_race_best_bet_routes`), so the last check before the jump decides what is
stored. Opening the Best Bets page does the same check. A saved pick is
dropped when the ML's newer pre-race score no longer backs it
(`drop_stale_best_bet_routes` in `app.py`, run by the page, `daily_run.py`
and, for started races, each daily-run pass). Route keys are
stored in `Prediction.best_bet_routes` and counted by prefix in
`betfair_check.py` (`place*`, `lay*`, everything else is a win bet), so a new
key must not be a substring of another. `place_bet.py` still holds the retired
place rules and place-price helpers used elsewhere; its record is no longer
shown on the ML Data page.

### Jobs that run outside the web app

Each is a root script with a `__main__` block, run as its own Railway cron
service: `daily_run.py` (every 30 minutes: import, score, rescore, re-price),
`odds_ingest.py` (live odds every 5 minutes), `bet_alerts.py` (stores Best Bets picks before each jump and sends Telegram reminders for Super Bets, 3yo colt picks and LAY bets, every 5 minutes), `backtest.py` (weekly training, daily refit on other days),
`pattern_finder.py`, `calibrate.py`, `results_settle.py`, `afl_sync.py`,
`mma_sync.py`, `ufc_price_test.py` (every 3 hours on UTC weekends: pretend UFC bets). GitHub Actions run the tests, fetch AFL stats with R twice a day
(committing `data/afl_2026_stats.csv` back to the repository), and run a weekly
MMA sync.

### Oracle AI

`oracle_bot.py` is an always-on Railway worker: a Claude agent the owner talks to
on its own Telegram bot. It never places bets or changes the site; it writes only
to its `oracle_*` tables. The owner switches on stages 1-4 from Telegram. Every
Claude call is counted against `ORACLE_DAILY_LIMIT_USD`. Ideas are frozen when
written down and judged only on later days. `oracle_skeptic.py` labels each price
alert (keep, drop, recheck, unchecked) on paper only: dropped bets are still sent
and scored, because that is the test of whether it helps. `BLOCKED_SITES` in `oracle_tools.py`
lists sites whose terms refuse bots: do not remove one without permission from
that site.

### Read-only audits

`audit/` is a separate Railway job with its own `Dockerfile`. It opens Postgres
read-only, runs the tasks named in `AUDIT_TASKS` (files in `audit/tasks/`, `.py`
or `.sql`), and prints each row to the logs as `AUD|<run id>|...`. It is the way
to ask questions of production data. A task that imports a root module needs
that module added to the `COPY` lines in `audit/Dockerfile`.

## Front end rules

Pages are Jinja templates extending `templates/base.html`, with Bootstrap 5 and
page-specific CSS and JS inline in each template.

- Use the colour tokens in `base.html` `:root` (`--accent`, `--text-muted`),
  not raw hex values. Do not darken `--text-muted`; it is tuned for contrast.
- Outside libraries load from a CDN with a pinned version and an `integrity`
  hash.
- Anything that changes data must be a `POST`. A `before_request` hook in
  `app.py` blocks cross-site posts by checking `Origin`/`Referer`.
- `security.py` sets a Content-Security-Policy. A new outside script, style or
  font host must be added there, or the browser will refuse to load it.
- The login cookie holds the user id plus a password fingerprint
  (`User.get_id`). Tests that fake a login use `session_id_for()` from
  `tests/conftest.py`, not the bare id.
- Escape data before putting it into `innerHTML` (each page has an `esc()`
  helper).
- Analytics pages, results entry, database export and model download are admin
  only.

## House style

- Text shown on the site is written in plain words for a punter, not in
  statistics jargon. Say what a number counts.
- Commit subjects read `Area: what changed in plain words`, for example
  `Best Bets: add a LAY box, kept apart from the picks`.
- Betting findings are reported with the number of bets and the price they were
  measured at (Betfair after 8% commission, or starting price). No rule here is
  described as a proven profit.
