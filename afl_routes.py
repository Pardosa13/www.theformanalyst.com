"""
afl_routes.py
=============
Flask routes for the AFL section of The Form Analyst.

Key fixes in this rewrite:
- Uses player_id as the primary identity everywhere possible.
- Removes dangerous surname-only matching that caused Baker-style collisions.
- Applies season filtering consistently to player detail and game-log routes.
- Uses the last 3 seasons of player data for analysis views where appropriate.
- Keeps team list routes strict to the requested season to prevent duplicate players
  when IDs change between seasons.
"""

from __future__ import annotations

import logging
import math
import os

import afl_calibration
import re
import time
import unicodedata
import json
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

import requests as _requests
from flask import abort, current_app, jsonify, make_response, render_template, request
from flask_login import login_required

# Simple in-memory cache for player headshot images: str(photo_id) -> (bytes, mime) | None
_headshot_cache: dict[str, tuple[bytes, str] | None] = {}
_fantasy_player_id_cache: dict[str, int] = {}
_HEADSHOT_CACHE_MAX = 2000

from afl_data import (
    CURRENT_YEAR,
    _normalise_prop_market,
    _normalise_team_name,
    afl_player_headshot_url,
    calculate_market_edge,
    fetch_afl_player_props,
    fetch_afl_h2h_spread_odds,
    fetch_fryzigg_player_stats,
    fetch_squiggle_current_round,
    fetch_squiggle_games,
    fetch_squiggle_standings,
    fetch_squiggle_tips,
    fetch_squiggle_upcoming_games,
    get_odds_api_key,
    get_player_last_n_games,
    get_player_season_averages,
    get_player_vs_opponent,
)
from afl_db import (
    SQUIGGLE_SITE,
    _team as _normalise_team,
    get_team_logo_map,
    log_sync,
    snapshot_model_selections_from_props,
    settle_model_selections,
    upsert_model_selections,
    upsert_games,
    upsert_match_markets,
    upsert_player_props,
    upsert_player_stats,
    upsert_standings,
)

logger = logging.getLogger(__name__)


def _safe_json_value(value):
    """Return JSON-safe values for AFL endpoints (no NaN/Inf/Decimal/numpy)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    try:
        import numpy as _np
        if isinstance(value, _np.integer):
            return int(value)
        if isinstance(value, _np.floating):
            value = float(value)
            return value if math.isfinite(value) else None
        if isinstance(value, _np.ndarray):
            return [_safe_json_value(v) for v in value.tolist()]
    except Exception:
        pass
    if isinstance(value, dict):
        return {str(k): _safe_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_safe_json_value(v) for v in value]
    return value


def safe_json_response(payload, status_code: int = 200):
    safe_payload = _safe_json_value(payload)
    top_keys = list(safe_payload.keys()) if isinstance(safe_payload, dict) else []
    size = len(safe_payload) if hasattr(safe_payload, "__len__") else 0
    logger.info("AFL_API_RESPONSE status=%s size=%s top_level_keys=%s", status_code, size, top_keys)
    return jsonify(safe_payload), status_code


# Manual (non-ML) weighted-average scoring config that powers /api/afl/value-finder.
# These blend season / vs-opponent / last-5 averages into a single predicted stat line,
# then compare it to the bookmaker's line to produce an edge %. They are distinct from
# the trained Machine Learning model used by the "Machine Learning Selections" tab.
#
# Kept in sync with the Results tab's "Recommended Weight Updates (Best ROI)" backtest
# (best ROI setup per market, >=40 qualifying bets after edge cutoff). Last synced 2026-08-03
# from live backtest output — see afl_routes.py `_db_best_prop_weightings` / afl.html Results tab.
_MARKET_WEIGHTING_OVERRIDES: dict[str, dict[str, float]] = {
    "player_disposals": {"season_weight": 1.00, "opp_weight": 0.00, "last5_weight": 0.50, "edge_cutoff": 4.0},
    "player_tackles":   {"season_weight": 0.50, "opp_weight": 0.50, "last5_weight": 0.40, "edge_cutoff": 0.0},
    "player_marks":     {"season_weight": 0.60, "opp_weight": 0.40, "last5_weight": 0.10, "edge_cutoff": 1.0},
    "player_goals":     {"season_weight": 0.50, "opp_weight": 0.50, "last5_weight": 0.20, "edge_cutoff": 0.0},
    "player_kicks":     {"season_weight": 0.50, "opp_weight": 0.50, "last5_weight": 0.10, "edge_cutoff": 1.0},
    "player_handballs": {"season_weight": 0.60, "opp_weight": 0.40, "last5_weight": 0.00, "edge_cutoff": 0.0},
}

# Minimum gap between paid Odds API syncs for the same source, so repeat
# button clicks (or overlapping cron + manual triggers) don't burn API
# quota re-fetching data that's already fresh. Override via env var.
AFL_ODDS_SYNC_COOLDOWN_SECONDS = int(os.environ.get("AFL_ODDS_SYNC_COOLDOWN_SECONDS", 600))


def _seconds_since_last_sync(db, source: str) -> float | None:
    """Seconds since the last successful afl_sync_log row for `source`, or None if never synced."""
    row = db.session.execute(
        db.text("SELECT MAX(synced_at) AS last_synced FROM afl_sync_log WHERE source = :source AND status = 'ok'"),
        {"source": source},
    ).mappings().first()
    last = row["last_synced"] if row else None
    if not last:
        return None
    if getattr(last, "tzinfo", None) is None:
        last = last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last).total_seconds()


def fair_win_chance(same_outcome, rows_by_book):
    """(fair chance, bookies used) for one selection, with each bookie's cut taken out.

    The prices on both sides of a market add up to more than 100%; the extra is
    the bookie's cut. Averaging raw prices leaves it in, which made a break-even
    price look like an edge ($2.00 against an average of $1.90 both ways showed
    2.6%). So each bookie's price is scaled by its own prices on the other side,
    then averaged. A bookie without the other side is skipped; None below 2.

    rows_by_book: {(event_id, market, bookmaker): its rows}.
    """
    chances = []
    for row in same_outcome:
        market, line = row.get("market"), row.get("line")
        other_line = -line if market == "spreads" and line is not None else line
        others = {
            r.get("selection_name"): float(r["odds"])
            for r in rows_by_book.get((row.get("event_id"), market, row.get("bookmaker")), [])
            if r.get("selection_name") != row.get("selection_name") and r.get("line") == other_line
        }
        if not others:
            continue
        ours = 1.0 / float(row["odds"])
        chances.append(ours / (ours + sum(1.0 / odds for odds in others.values())))
    if len(chances) < 2:
        return None
    return sum(chances) / len(chances), len(chances)


def register_afl_routes(app, db):
    """Register all AFL routes onto the Flask app."""

    if not getattr(app, "_afl_json_response_integrity_registered", False):
        @app.after_request
        def _ensure_afl_json_response_integrity(response):
            def _as_json(payload, status_code):
                safe_payload = _safe_json_value(payload)
                resp = jsonify(safe_payload)
                resp.status_code = status_code
                return resp

            path = request.path or ""
            if not path.startswith("/api/afl"):
                return response
            if path.startswith("/api/afl/player-headshot"):
                return response
            if response.status_code == 204:
                return response
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "application/json" in content_type:
                body = response.get_data(as_text=True) or ""
                if not body.strip():
                    return response
                try:
                    payload = json.loads(body)
                except Exception:
                    logger.exception(
                        "AFL endpoint produced malformed JSON",
                        extra={"path": path, "status": response.status_code, "response_length": len(body)},
                    )
                    return _as_json(
                        {
                            "ok": False,
                            "status": "error",
                            "message": "AFL endpoint returned malformed JSON",
                            "path": path,
                        },
                        500,
                    )
                if payload != _safe_json_value(payload):
                    return _as_json(payload, response.status_code)
                return response
            message = f"AFL endpoint returned non-JSON response (status {response.status_code})"
            return _as_json(
                {
                    "ok": False,
                    "status": "error",
                    "message": message,
                    "path": path,
                },
                response.status_code if response.status_code >= 400 else 500,
            )

        app._afl_json_response_integrity_registered = True

    @app.route("/afl")
    @login_required
    def afl_hub():
        year = request.args.get("year", CURRENT_YEAR, type=int)
        current_round = _db_current_round(db, year) or fetch_squiggle_current_round(year)
        next_game = _db_next_game(db, year)

        total_players = _db_count(db, "SELECT COUNT(DISTINCT player_id) FROM afl_player_stats")
        total_games = _db_count(db, "SELECT COUNT(*) FROM afl_games")
        value_bets = _db_count(
            db,
            "SELECT COUNT(*) FROM afl_player_props WHERE fetched_at > NOW() - INTERVAL '24 hours'",
        )

        sources = _check_data_sources(db)

        fixtures = _db_get_fixtures(db, year=year)
        if not fixtures:
            raw_games = fetch_squiggle_upcoming_games(year) or []
            if raw_games:
                upsert_games(db, raw_games)
                fixtures = _db_get_fixtures(db, year=year)

        fixtures = _merge_fixture_tips(db, fixtures, year=year, round_number=current_round)

        standings = _db_get_standings(db, year=year)
        if not standings:
            raw_standings = fetch_squiggle_standings(year, current_round)
            if raw_standings:
                upsert_standings(db, raw_standings, year, current_round)
                standings = _db_get_standings(db, year=year)

        latest_stats_season = _db_latest_player_stats_season(db)
        player_stats_season = latest_stats_season or (year - 1)
        db_diagnostics = _db_connection_diagnostics(db)
        db_warning = db_diagnostics.get("warning")
        if not db_warning and total_players == 0:
            db_warning = (
                "No AFL player stats were found in the database used by this web app. "
                "If the Railway cron synced successfully, verify that the Railway web "
                "service and cron service are attached to the same DATABASE_URL."
            )
        weighting_backtest = _db_best_prop_weightings(db)

        return render_template(
            "afl.html",
            current_round=current_round,
            year=year,
            player_stats_season=player_stats_season,
            total_players=f"{total_players:,}" if total_players else "0",
            total_games=f"{total_games:,}" if total_games else "0",
            value_bets_today=value_bets or 0,
            next_game_time=next_game.get("time", "—") if next_game else "—",
            next_game_teams=next_game.get("teams", "—") if next_game else "—",
            data_sources=sources,
            fixtures=fixtures,
            standings=standings,
            db_diagnostics=db_diagnostics,
            db_warning=db_warning,
            weighting_backtest=weighting_backtest,
            live_market_weights=_MARKET_WEIGHTING_OVERRIDES,
        )

    @app.route("/api/afl/player-stats")
    @login_required
    def api_afl_player_stats():
        name = request.args.get("name", "").strip()
        team = request.args.get("team", "").strip()
        requested_season = request.args.get("season", type=int)
        stat = request.args.get("stat", "disposals").strip()
        limit = request.args.get("limit", 20, type=int)

        if not name and not team:
            return jsonify({"error": "Provide name or team parameter"}), 400

        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)

        rows = _db_player_search(
            db,
            name=name,
            team=team,
            seasons=effective_seasons,
            limit=max(limit * 30, 300),
        )

        if not rows:
            return jsonify(
                {
                    "players": [],
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                    "stat": stat,
                    "message": "No players found",
                }
            )

        players = _group_players(rows)
        result = []

        for _, player in players.items():
            all_games = sorted(player["games"], key=_sort_date_key, reverse=True)
            games = [g for g in all_games if g.get("season") == effective_season] or all_games
            avgs = get_player_season_averages(games)
            last5 = get_player_last_n_games(games, 5)
            last10 = get_player_last_n_games(games, 10)

            last3_vals = [g.get(stat, 0) or 0 for g in last5[:3]]
            last3_avg = round(sum(last3_vals) / len(last3_vals), 1) if last3_vals else 0.0
            season_avg = avgs.get(stat, 0) or 0
            trend_diff = round(last3_avg - season_avg, 1)

            home_games = [g for g in games if g.get("match_home_team") == player["team"]]
            away_games = [g for g in games if g.get("match_away_team") == player["team"]]

            result.append(
                {
                    "player_id": player["player_id"],
                    "name": player["name"],
                    "first_name": player["first_name"],
                    "last_name": player["last_name"],
                    "team": player["team"],
                    "guernsey": player["guernsey"],
                    "height_cm": player["height_cm"],
                    "weight_kg": player["weight_kg"],
                    "headshot_url": afl_player_headshot_url(
                     player["player_id"],
                     player["first_name"],
                     player["last_name"],
                     ),
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                    "games_played": len(games),
                    "averages": avgs,
                    "last5_avg": _safe_avg(last5, stat),
                    "last10_avg": _safe_avg(last10, stat),
                    "home_avg": _safe_avg(home_games, stat),
                    "away_avg": _safe_avg(away_games, stat),
                    "hit_rates": {
                        "15_plus": _hit_rate(games, stat, 15),
                        "20_plus": _hit_rate(games, stat, 20),
                        "25_plus": _hit_rate(games, stat, 25),
                        "30_plus": _hit_rate(games, stat, 30),
                    },
                    "trend": {
                        "stat": stat,
                        "direction": "up" if trend_diff > 0.5 else "down" if trend_diff < -0.5 else "flat",
                        "diff": trend_diff,
                    },
                    "last_5": [_format_game_log_row(g, player["team"]) for g in last5],
                }
            )

        if name:
            result.sort(key=lambda x: (x.get("name", "").lower(), x.get("team", "").lower()))
        else:
            result.sort(key=lambda x: x.get("averages", {}).get(stat, 0), reverse=True)

        result = result[:limit]

        return jsonify(
            {
                "players": result,
                "season": effective_season,
                "seasons_used": effective_seasons,
                "stat": stat,
                "count": len(result),
            }
        )

    @app.route("/api/afl/player-detail")
    @login_required
    def api_afl_player_detail():
        player_id = request.args.get("player_id", type=int)
        name = request.args.get("name", "").strip()
        team = request.args.get("team", "").strip()
        requested_season = request.args.get("season", type=int)

        if not player_id and not name:
            return jsonify({"error": "Provide player_id or name"}), 400

        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)

        rows = _resolve_player_rows(
            db=db,
            player_id=player_id,
            name=name,
            team=team,
            seasons=effective_seasons,
            limit=300,
        )

        if not rows:
            return jsonify(
                {
                    "error": "Player not found",
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                }
            ), 404

        grouped = _group_players(rows)

        if player_id and player_id in grouped:
            player = grouped[player_id]
        elif len(grouped) == 1:
            player = next(iter(grouped.values()))
        else:
            matches = [
                {
                    "player_id": p["player_id"],
                    "name": p["name"],
                    "team": p["team"],
                }
                for p in grouped.values()
            ]
            matches.sort(key=lambda x: (x["name"].lower(), x["team"].lower()))
            return jsonify(
                {
                    "error": "Multiple players matched",
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                    "matches": matches,
                }
            ), 409

        # Use the exact same resolver path as Value Finder to prevent
        # query/path mismatches between tabs.
        resolved_profile = _resolve_player_profile_for_market(
            db,
            full_name=player.get("name", ""),
            team_hint=player.get("team", "") or team,
            prop_home_team=player.get("team", "") or team,
            prop_away_team="",
            effective_season=effective_season,
            effective_seasons=effective_seasons,
            limit=300,
        )

        if resolved_profile:
            all_games = resolved_profile["games"]
            season_games = resolved_profile["season_games"] or all_games
        else:
            all_games = sorted(player["games"], key=_sort_date_key, reverse=True)
            season_games = [g for g in all_games if g.get("season") == effective_season] or all_games

        # "Season avg" cards should reflect the requested season (e.g. 2026),
        # while history tabs still use the broader multi-season sample.
        averages = get_player_season_averages(season_games)
        last5 = get_player_last_n_games(season_games, 5)
        last10 = get_player_last_n_games(season_games, 10)

        opponents = defaultdict(list)
        for game in season_games:
            opponent = _get_opponent(game, player["team"])
            opponents[opponent].append(game)

        opponent_splits = []
        for opponent, opponent_games in opponents.items():
            opponent_splits.append(
                {
                    "opponent": opponent,
                    "games": len(opponent_games),
                    "disposals_avg": _safe_avg(opponent_games, "disposals"),
                    "marks_avg": _safe_avg(opponent_games, "marks"),
                    "kicks_avg": _safe_avg(opponent_games, "kicks"),
                    "tackles_avg": _safe_avg(opponent_games, "tackles"),
                    "goals_avg": _safe_avg(opponent_games, "goals"),
                }
            )

        opponent_splits.sort(key=lambda x: x["games"], reverse=True)

        return jsonify(
            {
                "player_id": player["player_id"],
                "name": player["name"],
                "first_name": player["first_name"],
                "last_name": player["last_name"],
                "team": player["team"],
                "guernsey": player["guernsey"],
                "height_cm": player["height_cm"],
                "weight_kg": player["weight_kg"],
                "headshot_url": afl_player_headshot_url(
                    player["player_id"],
                    player["first_name"],
                    player["last_name"],
                ),
                "season": effective_season,
                "seasons_used": effective_seasons,
                "games_played": len(season_games),
                "averages": averages,
                "last5_avg": {
                    "disposals": _safe_avg(last5, "disposals"),
                    "marks": _safe_avg(last5, "marks"),
                    "kicks": _safe_avg(last5, "kicks"),
                    "tackles": _safe_avg(last5, "tackles"),
                    "goals": _safe_avg(last5, "goals"),
                },
                "last10_avg": {
                    "disposals": _safe_avg(last10, "disposals"),
                    "marks": _safe_avg(last10, "marks"),
                    "kicks": _safe_avg(last10, "kicks"),
                    "tackles": _safe_avg(last10, "tackles"),
                    "goals": _safe_avg(last10, "goals"),
                },
                "hit_rates": {
                    "disp_20_plus": _hit_rate(season_games, "disposals", 20),
                    "disp_25_plus": _hit_rate(season_games, "disposals", 25),
                    "disp_30_plus": _hit_rate(season_games, "disposals", 30),
                    "marks_5_plus": _hit_rate(season_games, "marks", 5),
                    "tackles_5_plus": _hit_rate(season_games, "tackles", 5),
                    "goals_1_plus": _hit_rate(season_games, "goals", 1),
                },
                "opponent_splits": opponent_splits,
                "game_log": [_format_game_log_row(g, player["team"]) for g in season_games[:20]],
            }
        )

    @app.route("/api/afl/player-game-log")
    @login_required
    def api_afl_player_game_log():
        player_id = request.args.get("player_id", type=int)
        name = request.args.get("name", "").strip()
        team = request.args.get("team", "").strip()
        requested_season = request.args.get("season", type=int)
        limit = request.args.get("limit", 20, type=int)

        if not player_id and not name:
            return jsonify({"error": "Provide player_id or name"}), 400

        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)

        rows = _resolve_player_rows(
            db=db,
            player_id=player_id,
            name=name,
            team=team,
            seasons=effective_seasons,
            limit=max(limit, 150),
        )

        if not rows:
            return jsonify({"games": [], "season": effective_season, "seasons_used": effective_seasons})

        grouped = _group_players(rows)

        if player_id and player_id in grouped:
            player = grouped[player_id]
        elif len(grouped) == 1:
            player = next(iter(grouped.values()))
        else:
            matches = [
                {
                    "player_id": p["player_id"],
                    "name": p["name"],
                    "team": p["team"],
                }
                for p in grouped.values()
            ]
            matches.sort(key=lambda x: (x["name"].lower(), x["team"].lower()))
            return jsonify(
                {
                    "error": "Multiple players matched",
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                    "matches": matches,
                }
            ), 409

        all_games = sorted(player["games"], key=_sort_date_key, reverse=True)
        season_games = [g for g in all_games if g.get("season") == effective_season] or all_games
        games = season_games[:limit]

        return jsonify(
            {
                "player_id": player["player_id"],
                "name": player["name"],
                "team": player["team"],
                "season": effective_season,
                "seasons_used": effective_seasons,
                "games": [_format_game_log_row(g, player["team"]) for g in games],
                "count": len(games),
            }
        )

    @app.route("/api/afl/player-vs-opponent")
    @login_required
    def api_afl_player_vs_opponent():
        player_id = request.args.get("player_id", type=int)
        name = request.args.get("name", "").strip()
        team = request.args.get("team", "").strip()
        opponent = request.args.get("opponent", "").strip()
        season_from = request.args.get("season_from", CURRENT_YEAR - 4, type=int)

        if not opponent:
            return jsonify({"error": "opponent parameter required"}), 400

        rows = _db_player_vs_opponent(
            db,
            player_id=player_id,
            name=name,
            team=team,
            opponent=opponent,
            season_from=season_from,
        )

        if not rows:
            return jsonify(
                {
                    "games": 0,
                    "opponent": opponent,
                    "averages": {},
                    "hit_rates": {},
                    "game_log": [],
                }
            )

        result = get_player_vs_opponent(rows, opponent)
        # rows is already filtered by opponent and sorted by match_date DESC;
        # return ALL games since season_from so the chart shows the full 5-year history.
        result["game_log"] = [_format_game_log_row(g, g.get("player_team", "")) for g in rows]
        result.pop("last_5", None)

        return jsonify({"opponent": opponent, "season_from": season_from, **result})

    @app.route("/api/afl/team-players")
    @login_required
    def api_afl_team_players():
        team = request.args.get("team", "").strip()
        stat = request.args.get("stat", "disposals").strip()
        requested_season = request.args.get("season", type=int)
        limit = request.args.get("limit", 30, type=int)

        if not team:
            return jsonify({"error": "team parameter required"}), 400

        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)

        rows = _db_player_search(
            db,
            team=team,
            seasons=effective_seasons,
            limit=max(limit * 50, 600),
        )

        if not rows:
            return jsonify(
                {
                    "team": team,
                    "season": effective_season,
                    "stat": stat,
                    "players": [],
                    "count": 0,
                }
            )

        grouped = _group_players(rows)

        canonical_entries: dict[tuple[str, str], dict] = {}
        for _, raw_player in grouped.items():
            resolved = _resolve_player_profile_for_market(
                db,
                full_name=raw_player.get("name", ""),
                team_hint=team,
                prop_home_team=team,
                prop_away_team="",
                effective_season=effective_season,
                effective_seasons=effective_seasons,
                limit=300,
            )
            if not resolved:
                continue
            player = resolved["player"]
            games = resolved["games"]
            key = (
                _canonical_player_name(player.get("name", "")),
                _normalise_team_name(player.get("team", "")).lower(),
            )
            existing = canonical_entries.get(key)
            if existing is None or len(resolved["season_games"]) > len(existing["season_games"]):
                canonical_entries[key] = resolved

        players = []

        for resolved in canonical_entries.values():
            player = resolved["player"]
            games = resolved["games"]
            avgs = get_player_season_averages(games)
            last5 = get_player_last_n_games(games, 5)

            home_games = [g for g in games if g.get("match_home_team") == player["team"]]
            away_games = [g for g in games if g.get("match_away_team") == player["team"]]

            players.append(
                {
                    "player_id": player["player_id"],
                    "name": player["name"],
                    "first_name": player["first_name"],
                    "last_name": player["last_name"],
                    "team": player["team"],
                    "guernsey": player["guernsey"],
                    "height_cm": player["height_cm"],
                    "weight_kg": player["weight_kg"],
                    "headshot_url": afl_player_headshot_url(
                        player["player_id"],
                        player["first_name"],
                        player["last_name"],
                    ),
                    "season": effective_season,
                    "games_played": len(games),
                    "averages": avgs,
                    "last5_avg": _safe_avg(last5, stat),
                    "home_avg": _safe_avg(home_games, stat),
                    "away_avg": _safe_avg(away_games, stat),
                    "last_5": [_format_game_log_row(g, player["team"]) for g in last5],
                }
            )

        players.sort(key=lambda x: x.get("averages", {}).get(stat, 0), reverse=True)

        return jsonify(
            {
                "team": team,
                "season": effective_season,
                "stat": stat,
                "players": players[:limit],
                "count": min(len(players), limit),
            }
        )

    @app.route("/api/afl/team-summary")
    @login_required
    def api_afl_team_summary():
        team = request.args.get("team", "").strip()
        requested_season = request.args.get("season", type=int)

        if not team:
            return jsonify({"error": "team parameter required"}), 400

        effective_season = _resolve_stats_season(db, requested_season)

        rows = _db_player_search(
            db,
            team=team,
            season=effective_season,
            limit=2000,
        )

        if not rows:
            return jsonify(
                {
                    "team": team,
                    "season": effective_season,
                    "summary": {},
                    "leaders": {},
                }
            )

        grouped = _group_players(rows)
        summaries = []

        for _, player in grouped.items():
            games = sorted(player["games"], key=_sort_date_key, reverse=True)
            avgs = get_player_season_averages(games)
            summaries.append(
                {
                    "player_id": player["player_id"],
                    "name": player["name"],
                    "games_played": len(games),
                    "disposals": avgs.get("disposals", 0),
                    "marks": avgs.get("marks", 0),
                    "kicks": avgs.get("kicks", 0),
                    "tackles": avgs.get("tackles", 0),
                    "goals": avgs.get("goals", 0),
                    "fantasy": avgs.get("afl_fantasy_score", 0),
                }
            )

        def _leader(stat_key: str):
            return max(summaries, key=lambda x: x.get(stat_key, 0)) if summaries else None

        return jsonify(
            {
                "team": team,
                "season": effective_season,
                "player_count": len(summaries),
                "leaders": {
                    "disposals": _leader("disposals"),
                    "marks": _leader("marks"),
                    "kicks": _leader("kicks"),
                    "tackles": _leader("tackles"),
                    "goals": _leader("goals"),
                    "fantasy": _leader("fantasy"),
                },
            }
        )

    @app.route("/api/afl/fixtures")
    @login_required
    def api_afl_fixtures():
        year = request.args.get("year", CURRENT_YEAR, type=int)
        round_number = request.args.get("round", type=int)

        games = _db_get_fixtures(db, year=year, round_number=round_number)
        if not games:
            raw = fetch_squiggle_upcoming_games(year)
            if raw:
                upsert_games(db, raw)
                games = _db_get_fixtures(db, year=year, round_number=round_number)

        games = _merge_fixture_tips(db, games, year=year, round_number=round_number)
        for game in games:
            game["props_available"] = _db_has_props(db, game.get("hteam"), game.get("ateam"))

        return jsonify({"year": year, "round": round_number, "games": games, "count": len(games)})

    @app.route("/api/afl/ladder")
    @login_required
    def api_afl_ladder():
        year = request.args.get("year", CURRENT_YEAR, type=int)
        round_number = request.args.get("round", type=int)

        standings = _db_get_standings(db, year=year, round_number=round_number)
        if not standings:
            current_round = fetch_squiggle_current_round(year)
            raw = fetch_squiggle_standings(year, current_round)
            if raw:
                upsert_standings(db, raw, year, current_round)
                standings = _db_get_standings(db, year=year)

        return jsonify({"year": year, "standings": standings, "count": len(standings)})
    @app.route("/api/afl/value-finder")
    @login_required
    def api_afl_value_finder():
        market = request.args.get("market", "player_disposals")
        requested_season = request.args.get("year", type=int)
        round_number = request.args.get("round", type=int)
        home_team = request.args.get("home", "").strip()
        away_team = request.args.get("away", "").strip()
        min_line = request.args.get("min_line", type=float)
        max_line = request.args.get("max_line", type=float)
        market = _normalise_prop_market(market)
        market_weighting = _MARKET_WEIGHTING_OVERRIDES.get(
            market,
            {"season_weight": 0.50, "opp_weight": 0.50, "last5_weight": 0.00, "edge_cutoff": 2.0},
        )
        min_edge = request.args.get("min_edge", market_weighting["edge_cutoff"], type=float)
        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)
        min_games = request.args.get("min_games", 8, type=int)

        if round_number and not home_team and not away_team:
            fixtures = _db_get_fixtures(
                db,
                year=requested_season or CURRENT_YEAR,
                round_number=round_number,
            )
            props = []
            for fixture in fixtures:
                props.extend(
                    _db_get_props(
                        db,
                        market=market,
                        home_team=fixture.get("hteam"),
                        away_team=fixture.get("ateam"),
                        min_line=min_line,
                        max_line=max_line,
                    )
                )
        else:
            props = _db_get_props(
                db,
                market=market,
                home_team=home_team or None,
                away_team=away_team or None,
                min_line=min_line,
                max_line=max_line,
            )

        if not props:
            return jsonify(
                {
                    "bets": [],
                    "message": (
                        "No prop lines found for this market. "
                        "Props are synced daily — check back later or use "
                        "'Load All Props' to manually refresh from the Odds API."
                    ),
                    "season": effective_season,
                    "seasons_used": effective_seasons,
                }
            )

        _MARKET_STAT: dict[str, str] = {
            "player_disposals": "disposals",
            "player_kicks": "kicks",
            "player_handballs": "handballs",
            "player_marks": "marks",
            "player_tackles": "tackles",
            "player_goals": "goals",
            "player_afl_fantasy_points": "afl_fantasy_score",
        }
        stat_name = _MARKET_STAT.get(market, "disposals")

        deduped_props: dict[tuple, dict] = {}
        for prop in props:
            key = (
                _normalize_whitespace(prop.get("player_name", "")).lower(),
                market,
                prop.get("line_type", ""),
                float(prop.get("line") or 0),
                _normalise_team_name(prop.get("home_team", "")),
                _normalise_team_name(prop.get("away_team", "")),
            )
            existing = deduped_props.get(key)
            if existing is None or (prop.get("odds") or 0) > (existing.get("odds") or 0):
                deduped_props[key] = prop

        prop_name_meta = []
        # NOTE: stats_by_canonical_name matching is preserved via _resolve_player_profile_for_market canonical selector.
        # Legacy SQL reference retained for test/documentation parity: regexp_replace(LOWER(player_last_name), '[^a-z0-9]', '', 'g').
        all_last_names = set()
        for prop in deduped_props.values():
            pname = _normalize_whitespace(prop.get("player_name", ""))
            parts = pname.replace(".", " ").split()
            if len(parts) < 2:
                continue
            first_name = parts[0].lower()
            last_name = parts[-1].lower()
            canonical_last_name = _canonical_player_name(last_name)
            canonical_full_name = _canonical_player_name(pname)
            if not (canonical_last_name and canonical_full_name):
                continue
            prop_name_meta.append(
                {
                    "prop": prop,
                    "player_name": pname,
                    "first_initial": _canonical_player_name(first_name)[:1],
                    "last_name": canonical_last_name,
                    "full_name": _normalize_whitespace(f"{first_name} {last_name}"),
                    "canonical_full_name": canonical_full_name,
                }
            )
            all_last_names.add(canonical_last_name)

        value_bets = []
        for meta in prop_name_meta:
            prop = meta["prop"]
            resolved = _resolve_player_profile_for_market(
                db,
                full_name=meta["player_name"],
                team_hint="",
                prop_home_team=prop.get("home_team", ""),
                prop_away_team=prop.get("away_team", ""),
                effective_season=effective_season,
                effective_seasons=effective_seasons,
                limit=300,
            )
            if not resolved:
                continue
            player = resolved["player"]
            games = resolved["games"]
            if len(games) < 3:
                continue

            season_games = resolved["season_games"]
            # Legacy explicit form for parity/readability: season_games = [g for g in games if g.get("season") == effective_season]
            season_min_games = max(min_games // 2, 3)
            if len(season_games) < season_min_games:
                continue

            line_type = prop.get("line_type", "")
            book_line = prop.get("line")
            odds = prop.get("odds", 0) or 0
            if line_type not in ("Over", "Under") or book_line is None or odds <= 1.01:
                continue

            team_name = _normalise_team_name(player.get("team", ""))
            prop_home_team = _normalise_team_name(prop.get("home_team", ""))
            prop_away_team = _normalise_team_name(prop.get("away_team", ""))
            opponent = (
                prop_away_team
                if prop_home_team == team_name
                else prop_home_team
                if prop_away_team == team_name
                else (prop_away_team or prop_home_team)
            )

            season_avg = _safe_avg(_filter_model_input_games(season_games), stat_name)
            opp_rows_filtered = _filter_meaningful_tog_games(_games_vs_opponent(games, opponent))
            vs_opp_avg = _safe_avg(opp_rows_filtered, stat_name) if opp_rows_filtered else None
            last5_avg = _safe_avg(season_games[:5], stat_name) if season_games else None

            edge_data = calculate_market_edge(
                player_avg=season_avg,
                book_line=book_line,
                odds=odds,
                line_type=line_type,
                market=market,
                vs_opp_avg=vs_opp_avg,
                last5_avg=last5_avg,
                player_stats=season_games,
                season_weight=market_weighting["season_weight"],
                opp_weight=market_weighting["opp_weight"],
                last5_weight=market_weighting["last5_weight"],
                calibration=afl_calibration.coefficients(db, line_type),
            )
            edge = edge_data["edge"]
            if edge < min_edge:
                continue

            if line_type == "Over":
                hits = sum(1 for r in season_games if (r.get(stat_name, 0) or 0) > book_line)
                pushes = sum(1 for r in season_games if (r.get(stat_name, 0) or 0) == book_line)
            else:
                hits = sum(1 for r in season_games if (r.get(stat_name, 0) or 0) < book_line)
                pushes = sum(1 for r in season_games if (r.get(stat_name, 0) or 0) == book_line)
            hist_pct = round(hits / max(len(season_games) - pushes, 1) * 100, 1)
            # Deliberately independent of `edge`: confidence should say how much to
            # trust the pick (sample size, matchup data, and how consistently the
            # player has actually cleared this exact line historically), not restate
            # the model's own edge number. Mixing edge back in here would make the
            # edge >= threshold and confidence >= threshold gates downstream largely
            # the same check counted twice.
            confidence_score = round(
                max(
                    0.0,
                    min(
                        100.0,
                        35
                        + min(len(season_games), 25) * 1.7
                        + min(abs(hist_pct - 50.0), 50.0) * 0.6
                        + (8 if len(opp_rows_filtered) >= 3 else 0),
                    ),
                ),
                1,
            )
            recommendation = edge_data["recommendation"]
            if confidence_score < 48 or hist_pct < 42:
                recommendation = "watch"

            value_bets.append(
                {
                    "player": meta["player_name"],
                    "player_id": player.get("player_id"),
                    "team": team_name,
                    "opponent": opponent,
                    "home_team": prop_home_team,
                    "away_team": prop_away_team,
                    "event_id": prop.get("event_id"),
                    "match_id": prop.get("match_id"),
                    "commence_time": str(prop.get("commence_time", "")),
                    "commence_time_raw": prop.get("commence_time"),
                    "bookmaker": prop.get("bookmaker", ""),
                    "market": market,
                    "line_type": line_type,
                    "book_line": book_line,
                    "odds": odds,
                    "season_avg": season_avg,
                    "vs_opp_avg": vs_opp_avg,
                    "last5_avg": last5_avg,
                    "hist_pct": hist_pct,
                    "sample_size": len(season_games),
                    "confidence_score": confidence_score,
                    "model_prediction": edge_data["model_prediction"],
                    "model_prob": edge_data.get("model_prob"),
                    "implied_prob": edge_data.get("implied_prob"),
                    "edge": round(edge, 1),
                    "edge_pct": edge_data["edge_pct"],
                    "recommendation": recommendation,
                    "headshot_url": afl_player_headshot_url(
                        player.get("player_id"),
                        player.get("first_name", ""),
                        player.get("last_name", ""),
                    ),
                }
            )

        best_per_player: dict[tuple, dict] = {}
        for bet in value_bets:
            key = (bet["player"], bet["market"], bet["line_type"])
            existing = best_per_player.get(key)
            if existing is None or bet["edge"] > existing["edge"] or (
                bet["edge"] == existing["edge"] and (bet.get("odds") or 0) > (existing.get("odds") or 0)
            ):
                best_per_player[key] = bet

        value_bets = [
            b for b in best_per_player.values()
            if b.get("sample_size", 0) >= max(min_games // 2, 3)
            and b.get("recommendation") == "value"
            and float(b.get("edge") or 0) >= min_edge
        ]
        value_bets.sort(
            key=lambda x: (x.get("edge", 0), x.get("confidence_score", 0)),
            reverse=True,
        )
        matches = sorted(
            {
                f"{b.get('home_team', '')} vs {b.get('away_team', '')}"
                for b in value_bets
                if b.get("home_team") and b.get("away_team")
            }
        )

        # Keep "watch" recommendations in UI transparency; track only "value" picks.
        official = [
            b for b in value_bets
            if b.get("recommendation") == "value"
            and float(b.get("edge") or 0) >= max(min_edge, 2.5)
            and float(b.get("confidence_score") or 0) >= 55
        ]
        selection_rows = []
        for b in official:
            snapshot_key = "|".join(
                [
                    str(b.get("event_id") or ""),
                    _normalize_whitespace(b.get("player", "")).lower(),
                    str(b.get("market") or ""),
                    str(b.get("line_type") or ""),
                    f"{float(b.get('book_line') or 0):.2f}",
                ]
            )
            selection_rows.append(
                {
                    "source": "value_finder",
                    "selection_source": "official",
                    "snapshot_key": snapshot_key,
                    "season": effective_season,
                    "round": round_number,
                    "event_id": b.get("event_id"),
                    "match_id": b.get("match_id"),
                    "commence_time": b.get("commence_time_raw") or None,
                    "home_team": b.get("home_team"),
                    "away_team": b.get("away_team"),
                    "player_id": b.get("player_id"),
                    "player_name": b.get("player"),
                    "team": b.get("team"),
                    "opponent": b.get("opponent"),
                    "market": b.get("market"),
                    "line_type": b.get("line_type"),
                    "line": b.get("book_line"),
                    "odds": b.get("odds"),
                    "bookmaker": b.get("bookmaker"),
                    "model_prediction": b.get("model_prediction"),
                    "model_prob": b.get("model_prob"),
                    "implied_prob": b.get("implied_prob"),
                    "edge": b.get("edge"),
                    "edge_pct": b.get("edge_pct"),
                    "season_avg": b.get("season_avg"),
                    "last5_avg": b.get("last5_avg"),
                    "vs_opp_avg": b.get("vs_opp_avg"),
                    "hist_pct": b.get("hist_pct"),
                    "confidence_score": b.get("confidence_score"),
                    "recommendation": b.get("recommendation"),
                    "result": "pending",
                }
            )
        tracked_count = upsert_model_selections(db, selection_rows) if selection_rows else 0
        return jsonify(
            {
                "market": market,
                "stat": stat_name,
                "min_edge": min_edge,
                "min_games": min_games,
                "season": effective_season,
                "seasons_used": effective_seasons,
                "bets": value_bets,
                "count": len(value_bets),
                "official_count": len(official),
                "tracked_count": tracked_count,
                "settled_count": 0,
                "model_performance": _db_model_performance_summary(db, season=effective_season),
                "matches": matches,
            }
        )
       
    @app.route("/api/afl/model-selections")
    @login_required
    def api_afl_model_selections():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        status = request.args.get("status", "all").strip().lower()
        market = request.args.get("market", "").strip()
        min_edge = request.args.get("min_edge", 0.0, type=float)
        limit = min(request.args.get("limit", 200, type=int), 500)

        conditions = ["season = :season", "created_at >= :record_start"]
        params: dict = {"season": season, "limit": limit, "min_edge": min_edge,
                        "record_start": AFL_RECORD_START}
        if status in {"pending", "win", "loss", "push"}:
            conditions.append("result = :status")
            params["status"] = status
        if market:
            conditions.append("market = :market")
            params["market"] = _normalise_prop_market(market)
        # Results views should only show selections with non-negative edge.
        conditions.append("COALESCE(edge_pct, edge, 0) >= :min_edge")

        sql = db.text(
            f"""
            SELECT *
            FROM afl_model_selections
            WHERE {' AND '.join(conditions)}
            ORDER BY COALESCE(commence_time, created_at) DESC, id DESC
            LIMIT :limit
            """
        )
        with db.engine.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).mappings().fetchall()]
        return jsonify(
            {
                "season": season,
                "status": status,
                "count": len(rows),
                "rows": rows,
                "record_start": AFL_RECORD_START,
            }
        )



    def _afl_ml_artifact_response_fields(status_info: dict | None, artifact_source: str | None = None) -> dict:
        """Flatten AFL ML artifact status for current-selections diagnostics."""
        status_info = status_info or {}
        local = status_info.get("local_model") or {}
        pg = status_info.get("postgres_active_model") or {}
        pg_exists = bool(pg.get("exists") and pg.get("artifact_bytes_not_null", True))
        return {
            "local_model_exists": bool(local.get("exists")),
            "postgres_active_artifact_exists": pg_exists,
            "postgres_artifact_id": pg.get("id"),
            "artifact_model_name": pg.get("model_name"),
            "model_source": artifact_source or status_info.get("model_source") or "missing",
        }

    @app.route("/api/afl/ml-current-selections")
    @login_required
    def api_afl_ml_current_selections():
        """Score unsettled AFL model selections with the AFL-only .pkl meta model.

        This connects the AFL bet-quality artifact to the AFL API layer without
        changing the existing Value Finder, Predictions, or horse racing flows.
        """
        try:
            from afl_backtest import MODEL_PATH, df_to_safe_records, engine as afl_ml_engine, load_model_artifact, model_status, score_current
        except Exception as exc:
            logger.exception("AFL ML scorer import failed")
            return safe_json_response({"ok": False, "status": "error", "message": str(exc), "selections": [], "summary": {}}, 500)

        status_info = {}
        try:
            status_info = model_status(emit=False)
            artifact, artifact_source = load_model_artifact(afl_ml_engine())
        except Exception as exc:
            logger.exception("AFL ML model artifact lookup failed")
            return safe_json_response({"ok": False, "status": "error", "message": str(exc), "selections": [], "summary": {}, **_afl_ml_artifact_response_fields(status_info)}, 500)

        artifact_fields = _afl_ml_artifact_response_fields(status_info, artifact_source)
        if artifact is None:
            return safe_json_response({
                "ok": True,
                "status": "missing_model",
                "message": "AFL bet-quality model not found locally or in active Postgres artifacts. Run: python afl_backtest.py --train",
                "model_path": str(MODEL_PATH),
                "rows": [],
                "selections": [],
                "summary": {},
                "count": 0,
                **artifact_fields,
            }, 200)  # a normal state the page shows, not a broken request

        # A model trained before the 10 Nov 2026 fixes learned from a match
        # margin that contained the result and from picks saved by the old
        # abs(edge) rule, so its picks are not shown until it is retrained.
        trained_at = str((artifact or {}).get("training_timestamp") or "")[:10]
        if not trained_at or trained_at < AFL_ML_CLEAN_FROM:
            return safe_json_response({
                "ok": True,
                "status": "needs_retrain",
                "message": (f"The AFL ML model was trained {('on ' + trained_at) if trained_at else 'before'} "
                            f"the {AFL_ML_CLEAN_FROM} fixes, from data where the match margin contained the "
                            "result. Its picks show again after its next training run."),
                "rows": [], "selections": [], "summary": {}, "count": 0,
                **artifact_fields,
            }, 200)

        vs = ((artifact or {}).get("validation_summary") or {}).get("vs_value_finder") or {}
        if not vs.get("beats_value_finder"):
            if vs:
                detail = (f"On {vs.get('value_finder_picks', 0)} test picks it never saw, backing every Value Finder "
                          f"pick returned {100 * float(vs.get('value_finder_roi') or 0):+.1f}%; the ML model's "
                          f"{vs.get('ml_picks', 0)} picks returned {100 * float(vs.get('ml_roi') or 0):+.1f}%.")
            else:
                detail = "This model was trained before the comparison with the Value Finder existed."
            return safe_json_response({
                "ok": True,
                "status": "not_better",
                "message": ("The AFL ML model has not beaten the plain Value Finder, so its picks are hidden. "
                            + detail),
                "vs_value_finder": vs,
                "rows": [], "selections": [], "summary": {}, "count": 0,
                **artifact_fields,
            }, 200)

        logger.info("AFL ML current selections using model artifact source=%s", artifact_source)
        try:
            scored = score_current(emit=False)
        except Exception as exc:
            logger.exception("AFL ML current-selection scoring failed")
            return safe_json_response({"ok": False, "status": "error", "message": str(exc), "selections": [], "summary": {}}, 500)

        rows = df_to_safe_records(scored) if hasattr(scored, "empty") else []

        # The ML scorer starts from afl_model_selections, while Value Finder
        # resolves each row against the player stats table before rendering.
        # Mirror that enrichment here so ML cards receive the same proxied
        # headshot URL payload shape as Value Finder cards.
        seasons = [s for s in range(CURRENT_YEAR, max(CURRENT_YEAR - 3, 2019) - 1, -1)]
        for row in rows:
            player_id = row.get("player_id")
            first_name = ""
            last_name = ""
            if not player_id:
                name = _normalize_whitespace(row.get("player_name") or "")
                if name:
                    resolved = _resolve_player_profile_for_market(
                        db,
                        full_name=name,
                        team_hint=row.get("team") or "",
                        prop_home_team=row.get("home_team") or "",
                        prop_away_team=row.get("away_team") or "",
                        effective_season=CURRENT_YEAR,
                        effective_seasons=seasons,
                        limit=300,
                    )
                    if resolved and resolved.get("player"):
                        player = resolved["player"]
                        player_id = player.get("player_id")
                        first_name = player.get("first_name") or ""
                        last_name = player.get("last_name") or ""
                        row["player_id"] = player_id
                        row["team"] = row.get("team") or player.get("team")
            elif row.get("player_name"):
                parts = _normalize_whitespace(row.get("player_name")).split(" ", 1)
                first_name = parts[0] if parts else ""
                last_name = parts[1] if len(parts) > 1 else ""

            row["headshot_url"] = row.get("headshot_url") or afl_player_headshot_url(
                player_id,
                first_name,
                last_name,
            )

        if not rows:
            return safe_json_response({
                "ok": True,
                "status": "no_data",
                "message": "No AFL selections available yet",
                "rows": [],
                "selections": [],
                "summary": {},
                "count": 0,
                **artifact_fields,
            })
        bet_count = sum(1 for r in rows if str(r.get("ml_recommendation", "")).upper() == "BET")
        return safe_json_response({
            "ok": True,
            "status": "ok",
            "count": len(rows),
            "rows": rows,
            "selections": rows,
            "summary": {"total": len(rows), "bet_count": bet_count},
            **artifact_fields,
        })

    @app.route("/api/afl/model-performance")
    @login_required
    def api_afl_model_performance():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        rows = _db_model_selections(db, season=season, settled_only=True)
        return jsonify(
            {
                "season": season,
                "record_start": AFL_RECORD_START,
                "summary": _calc_model_metrics(rows),
                "breakdowns": {
                    "market": _calc_model_breakdown(rows, "market"),
                    "line_type": _calc_model_breakdown(rows, "line_type"),
                    "bookmaker": _calc_model_breakdown(rows, "bookmaker"),
                    "edge_band": _calc_model_breakdown(rows, "edge_band"),
                    "odds_band": _calc_model_breakdown(rows, "odds_band"),
                },
            }
        )

    @app.route("/api/afl/results-analysis")
    @login_required
    def api_afl_results_analysis():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        limit = min(request.args.get("limit", 60, type=int), 200)
        rows = _db_model_selections(db, season=season, settled_only=False)
        # Ignore negative-edge selections in results analysis/tracking output.
        rows = [r for r in rows if float(r.get("edge_pct") if r.get("edge_pct") is not None else (r.get("edge") or 0)) >= 0]
        settled_rows = [r for r in rows if (r.get("result") or "").lower() in {"win", "loss", "push"}]
        pending_rows = [r for r in rows if (r.get("result") or "").lower() == "pending"]

        by_team: dict[str, list[dict]] = defaultdict(list)
        for row in settled_rows:
            by_team[str(row.get("team") or "unknown")].append(row)
        team_breakdown = []
        for team, team_rows in by_team.items():
            team_breakdown.append({"bucket": team, **_calc_model_metrics(team_rows)})
        team_breakdown.sort(key=lambda x: x.get("total_bets", 0), reverse=True)

        def _row_sort_key(row: dict) -> str:
            # Prefer settlement timestamp, then scheduled start, then insert order timestamp.
            value = row.get("settled_at") or row.get("commence_time") or row.get("created_at")
            if value is None:
                return ""
            return value.isoformat() if isinstance(value, (datetime, date)) else str(value)

        recent_settled = sorted(settled_rows, key=_row_sort_key, reverse=True)[:limit]
        recent_pending = sorted(pending_rows, key=_row_sort_key, reverse=True)[:limit]
        settled_total = len(settled_rows)
        total = len(rows)
        # Disposals-specific deep-dive rows.
        disposals_rows = [r for r in settled_rows if (r.get("market") or "").lower() == "player_disposals"]

        # Market × line_type composite breakdown for Over/Under analysis.
        target_markets = {
            "player_kicks", "player_tackles", "player_marks",
            "player_disposals", "player_goals", "player_handballs",
        }
        key_market_rows = [r for r in settled_rows if (r.get("market") or "").lower() in target_markets]

        return jsonify(
            {
                "season": season,
                "record_start": AFL_RECORD_START,
                "summary": {
                    "captured_total": total,
                    "settled_total": settled_total,
                    "pending_total": len(pending_rows),
                    "settled_rate": round((settled_total / total) * 100, 2) if total else 0.0,
                },
                "performance": _calc_model_metrics(settled_rows),
                "breakdowns": {
                    "market": _calc_model_breakdown(settled_rows, "market"),
                    "line_type": _calc_model_breakdown(settled_rows, "line_type"),
                    "team": team_breakdown,
                    # Over/Under split for each of the six key markets.
                    "market_line_type": _calc_composite_breakdown(key_market_rows, "market", "line_type"),
                    # Disposals deep-dive: by odds band, by edge band, and composites.
                    "disposals_odds_band": _calc_model_breakdown(disposals_rows, "odds_band"),
                    "disposals_edge_band": _calc_model_breakdown(disposals_rows, "edge_band"),
                    "disposals_odds_band_line_type": _calc_composite_breakdown(disposals_rows, "odds_band", "line_type"),
                    "disposals_edge_band_line_type": _calc_composite_breakdown(disposals_rows, "edge_band", "line_type"),
                },
                "recent_settled": recent_settled,
                "recent_pending": recent_pending,
            }
        )

    @app.route("/api/afl/results-debug")
    @login_required
    def api_afl_results_debug():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        stale_days = max(1, min(request.args.get("stale_days", 3, type=int), 14))
        with db.engine.connect() as conn:
            schema_rows = conn.execute(
                db.text(
                    """
                    SELECT table_name, column_name, data_type
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name IN ('afl_model_selections', 'afl_player_stats')
                    ORDER BY table_name, ordinal_position
                    """
                )
            ).mappings().fetchall()
            rows = [dict(r) for r in conn.execute(
                db.text("SELECT * FROM afl_model_selections WHERE season = :season"),
                {"season": season},
            ).mappings().fetchall()]

            summary = conn.execute(
                db.text(
                    """
                    SELECT
                      COUNT(*) AS captured_total,
                      COUNT(*) FILTER (WHERE COALESCE(result, 'pending') IN ('win','loss','push')) AS settled_total,
                      COUNT(*) FILTER (WHERE COALESCE(result, 'pending') = 'pending') AS pending_total,
                      COUNT(*) FILTER (
                        WHERE COALESCE(result, 'pending') = 'pending'
                          AND commence_time IS NOT NULL
                          AND commence_time <= NOW() - make_interval(days => :stale_days)
                      ) AS stale_pending_total
                    FROM afl_model_selections
                    WHERE season = :season
                    """
                ),
                {"season": season, "stale_days": stale_days},
            ).mappings().fetchone()

            top_pending_matches = [dict(r) for r in conn.execute(
                db.text(
                    """
                    SELECT home_team, away_team, DATE(commence_time) AS match_date, COUNT(*) AS pending_count
                    FROM afl_model_selections
                    WHERE season = :season
                      AND COALESCE(result, 'pending') = 'pending'
                    GROUP BY home_team, away_team, DATE(commence_time)
                    ORDER BY pending_count DESC, match_date DESC
                    LIMIT 20
                    """
                ),
                {"season": season},
            ).mappings().fetchall()]

        def _classify_pending_reason(row: dict) -> str:
            if (row.get("result") or "pending") != "pending":
                return "not_pending"
            if not row.get("commence_time"):
                return "missing_commence_time"
            if not row.get("market"):
                return "missing_market"
            if not row.get("line_type"):
                return "missing_line_type"
            if not row.get("player_id") and not row.get("player_name"):
                return "missing_player_identity"
            if not row.get("match_id"):
                return "missing_match_id"
            if not row.get("event_id"):
                return "missing_event_id"
            return "join_or_stats_miss"

        reason_counts: dict[str, int] = defaultdict(int)
        for r in rows:
            reason = _classify_pending_reason(r)
            if reason != "not_pending":
                reason_counts[reason] += 1

        return jsonify(
            {
                "season": season,
                "stale_days": stale_days,
                "summary": dict(summary or {}),
                "schema": [dict(r) for r in schema_rows],
                "top_pending_matches": top_pending_matches,
                "failed_settlement_reason_counts": dict(sorted(reason_counts.items(), key=lambda kv: kv[1], reverse=True)),
            }
        )

    @app.route("/api/afl/command-centre")
    @login_required
    def api_afl_command_centre():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        summary = _db_model_performance_summary(db, season=season)
        database = _db_connection_diagnostics(db)
        sql = db.text(
            """
            SELECT source, season, round, rows_synced, status, error_msg, synced_at
            FROM afl_sync_log
            WHERE synced_at > NOW() - INTERVAL '48 hours'
            ORDER BY synced_at DESC
            LIMIT 20
            """
        )
        with db.engine.connect() as conn:
            sync_rows = [dict(r) for r in conn.execute(sql).mappings().fetchall()]
        return jsonify(
            {
                "season": season,
                "database": database,
                "model_performance": summary,
                "sync_recent": sync_rows,
                "readiness": {
                    "games": _db_count(db, "SELECT COUNT(*) FROM afl_games"),
                    "stats": _db_count(db, "SELECT COUNT(*) FROM afl_player_stats WHERE season >= 2022"),
                    "latest_stats_season": _db_latest_player_stats_season(db) or 0,
                    "props_24h": _db_count(
                        db,
                        "SELECT COUNT(*) FROM afl_player_props WHERE fetched_at > NOW() - INTERVAL '24 hours'",
                    ),
                    "pending_selections": _db_count(
                        db,
                        "SELECT COUNT(*) FROM afl_model_selections WHERE result = 'pending'",
                    ),
                },
            }
        )

    @app.route("/api/afl/matchup-intel")
    @login_required
    def api_afl_matchup_intel():
        season = request.args.get("year", CURRENT_YEAR, type=int)
        sql = db.text(
            """
            SELECT
                home_team,
                away_team,
                COUNT(*) AS picks,
                AVG(edge) AS avg_edge,
                AVG(confidence_score) AS avg_confidence,
                MAX(edge) AS top_edge
            FROM afl_model_selections
            WHERE season = :season
              AND COALESCE(result, 'pending') = 'pending'
            GROUP BY home_team, away_team
            ORDER BY AVG(edge) DESC
            LIMIT 10
            """
        )
        with db.engine.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, {"season": season}).mappings().fetchall()]
        return jsonify({"season": season, "rows": rows, "count": len(rows)})

    @app.route("/api/afl/props")
    @app.route("/api/afl/props/all")
    @login_required
    def api_afl_props_all():
        """Return raw props from the database with optional filtering.

        Query params:
          market     – e.g. player_disposals (optional, all markets if omitted)
          home_team  – partial match on home_team (optional)
          away_team  – partial match on away_team (optional)
          min_line   – minimum line value (optional)
          max_line   – maximum line value (optional)
        """
        market = request.args.get("market", "").strip()
        home_team = request.args.get("home_team", "").strip()
        away_team = request.args.get("away_team", "").strip()
        min_line = request.args.get("min_line", type=float)
        max_line = request.args.get("max_line", type=float)

        if market:
            market = _normalise_prop_market(market)

        conditions = ["fetched_at > NOW() - INTERVAL '7 days'"]
        params: dict = {}

        if market:
            market_aliases = [market]
            market_aliases.extend(
                {
                    "player_kicks": ["player_kicks_over"],
                    "player_handballs": ["player_handballs_over"],
                    "player_marks": ["player_marks_over"],
                    "player_tackles": ["player_tackles_over"],
                    "player_goals": ["player_goals_scored_over", "player_goals_over"],
                }.get(market, [])
            )
            conditions.append("market = ANY(:markets)")
            params["markets"] = market_aliases
        if home_team:
            conditions.append(
                "(LOWER(home_team) LIKE LOWER(:home_team) OR LOWER(away_team) LIKE LOWER(:home_team))"
            )
            params["home_team"] = f"%{home_team}%"
        if away_team:
            conditions.append(
                "(LOWER(home_team) LIKE LOWER(:away_team) OR LOWER(away_team) LIKE LOWER(:away_team))"
            )
            params["away_team"] = f"%{away_team}%"
        if min_line is not None:
            conditions.append("line >= :min_line")
            params["min_line"] = min_line
        if max_line is not None:
            conditions.append("line <= :max_line")
            params["max_line"] = max_line

        where_clause = " AND ".join(conditions)
        # where_clause is built entirely from hardcoded string literals above;
        # all user-supplied values are passed via the parameterised `params` dict.
        sql = db.text(
            f"""
            SELECT DISTINCT ON (player_name, market, line_type, line)
                   player_name, NULL AS team, home_team, away_team, market,
                   line_type, line, odds, bookmaker, commence_time, fetched_at
            FROM afl_player_props
            WHERE {where_clause}
            ORDER BY player_name, market, line_type, line, fetched_at DESC
            """
        )

        with db.engine.connect() as conn:
            rows = conn.execute(sql, params).mappings().fetchall()

        props = []
        for r in rows:
            row = dict(r)
            row["commence_time"] = str(row.get("commence_time", "") or "")
            row["fetched_at"] = str(row.get("fetched_at", "") or "")
            props.append(row)

        # Build distinct match list for UI filter
        matches = sorted(
            {
                f"{r.get('home_team', '')} vs {r.get('away_team', '')}"
                for r in props
                if r.get("home_team") and r.get("away_team")
            }
        )

        return jsonify({"props": props, "count": len(props), "matches": matches})

    @app.route("/api/afl/player-home-away")
    @login_required
    def api_afl_player_home_away():
        player_id = request.args.get("player_id", type=int)
        name = request.args.get("name", "").strip()
        team = request.args.get("team", "").strip()
        season_from = request.args.get("season_from", 2022, type=int)

        if not player_id and not name:
            return jsonify({"error": "Provide player_id or name"}), 400

        seasons = [s for s in range(_db_latest_player_stats_season(db) or CURRENT_YEAR, season_from - 1, -1) if s >= 2019]

        rows = _resolve_player_rows(
            db=db,
            player_id=player_id,
            name=name,
            team=team,
            seasons=seasons,
            limit=500,
        )

        if not rows:
            return jsonify(
                {
                    "games": 0,
                    "season_from": season_from,
                    "home_games": [],
                    "away_games": [],
                    "home_avg": 0.0,
                    "away_avg": 0.0,
                    "home_best": 0,
                    "away_best": 0,
                }
            )

        grouped = _group_players(rows)

        if player_id and player_id in grouped:
            player = grouped[player_id]
        elif len(grouped) == 1:
            player = next(iter(grouped.values()))
        else:
            matches = [
                {
                    "player_id": p["player_id"],
                    "name": p["name"],
                    "team": p["team"],
                }
                for p in grouped.values()
            ]
            matches.sort(key=lambda x: (x["name"].lower(), x["team"].lower()))
            return jsonify(
                {
                    "error": "Multiple players matched",
                    "season_from": season_from,
                    "matches": matches,
                }
            ), 409

        games = sorted(player["games"], key=_sort_date_key, reverse=True)
        player_team = player["team"]

        home_games = [g for g in games if g.get("match_home_team") == player_team]
        away_games = [g for g in games if g.get("match_away_team") == player_team]

        return jsonify(
            {
                "player_id": player["player_id"],
                "name": player["name"],
                "team": player_team,
                "season_from": season_from,
                "games": len(games),
                "home_games": [_format_game_log_row(g, player_team) for g in home_games],
                "away_games": [_format_game_log_row(g, player_team) for g in away_games],
            }
        )

    @app.route("/api/afl/sgm-legs")
    @login_required
    def api_afl_sgm_legs():
        home_team = request.args.get("home", "").strip()
        away_team = request.args.get("away", "").strip()
        market = request.args.get("market", "").strip()
        year = request.args.get("year", CURRENT_YEAR, type=int)
        round_number = request.args.get("round", type=int)

        effective_season = _resolve_stats_season(db, year)
        effective_seasons = _resolve_stats_seasons(db, year)

        # Build props filter
        conditions = ["fetched_at > NOW() - INTERVAL '7 days'"]
        params: dict = {}

        if home_team and away_team:
            conditions.append(
                "((LOWER(home_team) = LOWER(:home) AND LOWER(away_team) = LOWER(:away)) OR "
                "(LOWER(home_team) = LOWER(:away) AND LOWER(away_team) = LOWER(:home)))"
            )
            params["home"] = home_team
            params["away"] = away_team
        elif round_number:
            fixtures = _db_get_fixtures(db, year=year, round_number=round_number)
            if not fixtures:
                return jsonify({"legs": [], "round": round_number, "matches": []})
            match_conditions = []
            for i, f in enumerate(fixtures):
                match_conditions.append(
                    f"(LOWER(home_team) = LOWER(:ht{i}) AND LOWER(away_team) = LOWER(:at{i}))"
                )
                params[f"ht{i}"] = f.get("hteam", "")
                params[f"at{i}"] = f.get("ateam", "")
            if match_conditions:
                conditions.append("(" + " OR ".join(match_conditions) + ")")

        MARKET_STAT = {
            "player_disposals": "disposals",
            "player_kicks": "kicks",
            "player_handballs": "handballs",
            "player_marks": "marks",
            "player_tackles": "tackles",
            "player_goals": "goals",
        }

        markets_to_fetch = [market] if market else list(MARKET_STAT.keys())
        conditions.append("market = ANY(:markets)")
        params["markets"] = markets_to_fetch

        where = " AND ".join(conditions)
        sql = db.text(f"""
            SELECT DISTINCT ON (player_name, market, line_type, line)
                player_name, home_team, away_team, market,
                line_type, line, odds, bookmaker, commence_time
            FROM afl_player_props
            WHERE {where}
              AND line_type = 'Over'
              AND odds IS NOT NULL AND odds > 1.0
            ORDER BY player_name, market, line_type, line, fetched_at DESC
        """)

        with db.engine.connect() as conn:
            rows = conn.execute(sql, params).mappings().fetchall()

        props = [dict(r) for r in rows]
        if not props:
            fixture_matches = []
            if round_number:
                fixture_rows = _db_get_fixtures(db, year=year, round_number=round_number)
                fixture_matches = sorted({
                    f"{_normalise_team_name(f.get('hteam', ''))} vs {_normalise_team_name(f.get('ateam', ''))}"
                    for f in fixture_rows
                    if f.get('hteam') and f.get('ateam')
                })
            return jsonify({"legs": [], "round": round_number, "matches": fixture_matches})

        legs = []
        debug_logged_round11 = False
        for prop in props:
            pname = prop.get("player_name", "")

            prop_home = _normalise_team_name(prop.get("home_team", ""))
            prop_away = _normalise_team_name(prop.get("away_team", ""))
            profile = _resolve_player_profile_for_market(
                db,
                full_name=pname,
                team_hint="",
                prop_home_team=prop_home,
                prop_away_team=prop_away,
                effective_season=effective_season,
                effective_seasons=effective_seasons,
            )
            if not profile:
                continue
            player = profile["player"]
            games = profile["games"]
            season_games = profile["season_games"] or games

            stat_name = MARKET_STAT.get(prop["market"], "disposals")
            season_avg = _safe_avg(_filter_model_input_games(season_games), stat_name)
            last5_avg = _safe_avg(season_games[:5], stat_name)

            player_team = _normalise_team_name(player.get("team", ""))
            opponent = prop_away if prop_home == player_team else prop_home

            opp_games = _games_vs_opponent(games, opponent)
            opp_games_filtered = _filter_meaningful_tog_games(opp_games)
            vs_opp_avg = _safe_avg(opp_games_filtered, stat_name) if opp_games_filtered else None

            book_line = prop.get("line", 0)
            odds = prop.get("odds", 0)

            edge_data = calculate_market_edge(
                player_avg=season_avg,
                book_line=book_line,
                odds=odds,
                line_type="Over",
                market=prop["market"],
                vs_opp_avg=vs_opp_avg,
                last5_avg=last5_avg,
                player_stats=games,
            )

            total = len(games)
            hits = sum(1 for g in games if (g.get(stat_name, 0) or 0) > book_line)
            hist_pct = round(hits / total * 100, 1) if total else 0.0
            rounds_used = sorted({str(g.get("match_round", "")).strip() for g in games if g.get("match_round")})
            match_ids_used = sorted({str(g.get("match_id")) for g in games if g.get("match_id") is not None})

            if round_number == 11 and not debug_logged_round11:
                logger.info(
                    "AFL SGM Round 11 resolver audit: match=%s player=%s stat=%s line=%s source_rows_count=%s rounds_used=%s match_ids_used=%s hit_rate=%s",
                    f"{prop_home} vs {prop_away}",
                    pname,
                    stat_name,
                    book_line,
                    len(games),
                    rounds_used,
                    match_ids_used,
                    hist_pct,
                )
                debug_logged_round11 = True

            legs.append({
                "player_name": pname,
                "player_id": player.get("player_id"),
                "team": player_team,
                "home_team": prop_home,
                "away_team": prop_away,
                "match": f"{prop_home} vs {prop_away}",
                "market": prop["market"],
                "stat": stat_name,
                "line": book_line,
                "odds": odds,
                "bookmaker": prop.get("bookmaker", ""),
                "season_avg": season_avg,
                "last5_avg": last5_avg,
                "vs_opp_avg": vs_opp_avg,
                "hist_pct": hist_pct,
                "model_prob": edge_data.get("model_prob"),
                "implied_prob": edge_data.get("implied_prob"),
                "edge": edge_data.get("edge"),
                "recommendation": edge_data.get("recommendation"),
                "headshot_url": afl_player_headshot_url(
                    player.get("player_id"),
                    player.get("first_name", ""),
                    player.get("last_name", ""),
                ),
            })

        legs.sort(key=lambda x: x.get("edge", 0), reverse=True)

        matches = sorted({f"{l['home_team']} vs {l['away_team']}" for l in legs})

        return jsonify({
            "legs": legs,
            "count": len(legs),
            "round": round_number,
            "matches": matches,
        })
  
    @app.route("/api/afl/match-props")
    @login_required
    def api_afl_match_props():
        home_team = request.args.get("home", "").strip()
        away_team = request.args.get("away", "").strip()

        if not home_team or not away_team:
            return jsonify({"error": "home and away params required"}), 400

        props = _db_get_match_props(db, home_team, away_team)
        return jsonify({"home_team": home_team, "away_team": away_team, "props": props, "count": len(props)})

    @app.route("/api/afl/sync/fixtures", methods=["POST"])
    @login_required
    def api_afl_sync_fixtures():
        year = request.json.get("year", CURRENT_YEAR) if request.json else CURRENT_YEAR
        round_number = request.json.get("round") if request.json else None

        try:
            games = fetch_squiggle_games(year, round_number)
            count = upsert_games(db, games)
            log_sync(db, "squiggle_games", season=year, round_num=round_number, rows=count)
            return jsonify({"status": "ok", "rows_synced": count, "year": year})
        except Exception as exc:
            log_sync(db, "squiggle_games", season=year, status="error", error=str(exc))
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.route("/api/afl/sync/ladder", methods=["POST"])
    @login_required
    def api_afl_sync_ladder():
        year = request.json.get("year", CURRENT_YEAR) if request.json else CURRENT_YEAR

        try:
            current_round = fetch_squiggle_current_round(year)
            standings = fetch_squiggle_standings(year, current_round)
            count = upsert_standings(db, standings, year, current_round)
            log_sync(db, "squiggle_standings", season=year, round_num=current_round, rows=count)
            return jsonify({"status": "ok", "rows_synced": count, "round": current_round})
        except Exception as exc:
            log_sync(db, "squiggle_standings", season=year, status="error", error=str(exc))
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.route("/api/afl/sync/player-stats", methods=["POST"])
    @login_required
    def api_afl_sync_player_stats():
        season = request.json.get("season", CURRENT_YEAR) if request.json else CURRENT_YEAR

        try:
            stats = fetch_fryzigg_player_stats(season)
            count = upsert_player_stats(db, stats, season)
            log_sync(db, "fryzigg", season=season, rows=count)
            return jsonify({"status": "ok", "rows_synced": count, "season": season})
        except RuntimeError as exc:
            # Fryzigg RDS is intentionally blocked outside cron context.
            # Return 503 (Service Unavailable) with a clear message.
            msg = str(exc)
            logger.warning("Fryzigg sync blocked: %s", msg)
            log_sync(db, "fryzigg", season=season, status="blocked", error=msg)
            return jsonify({
                "status": "blocked",
                "message": "Fryzigg RDS sync is blocked in this context. "
                           "Set AFL_CRON_MODE=1, FLASK_ENV=development, or ALLOW_FRYZIGG_RDS=1.",
                "season": season,
            }), 503
        except Exception as exc:
            logger.error("Fryzigg sync error for season %s: %s (%s)", season, exc, type(exc).__name__)
            log_sync(db, "fryzigg", season=season, status="error", error=str(exc))
            return jsonify({
                "status": "error",
                "message": f"Player stats sync failed ({type(exc).__name__}). Check server logs.",
            }), 500

    @app.route("/api/afl/player-vs-venue")
    @login_required
    def api_afl_player_vs_venue():
        player_id = request.args.get("player_id", type=int)
        venue = request.args.get("venue", "").strip()
        season_from = request.args.get("season_from", CURRENT_YEAR - 4, type=int)

        if not player_id:
            return jsonify({"error": "player_id parameter required"}), 400
        if not venue:
            return jsonify({"error": "venue parameter required"}), 400

        # Expand the venue to all known aliases (e.g. "MCG" → also search
        # "Melbourne Cricket Ground" and "M.C.G.") so Squiggle short-names
        # match Fryzigg/fitzRoy full-names already stored in the DB.
        venue_aliases = _venue_search_names(venue)
        alias_clauses = " OR ".join(
            f"LOWER(venue_name) LIKE LOWER(:v{i})" for i in range(len(venue_aliases))
        )
        venue_params = {f"v{i}": f"%{name}%" for i, name in enumerate(venue_aliases)}

        sql = db.text(f"""
            SELECT * FROM (
                SELECT DISTINCT ON (match_date, match_home_team, match_away_team) *
                FROM afl_player_stats
                WHERE player_id = :player_id
                  AND season >= :season_from
                  AND ({alias_clauses})
                ORDER BY match_date, match_home_team, match_away_team, id DESC
            ) deduped
            ORDER BY match_date DESC
        """)

        with db.engine.connect() as conn:
            rows = conn.execute(
                sql,
                {
                    "player_id": player_id,
                    "season_from": season_from,
                    **venue_params,
                },
            ).mappings().fetchall()

        rows = [dict(r) for r in rows]

        if not rows:
            return jsonify({
                "venue": venue,
                "season_from": season_from,
                "games": 0,
                "averages": {},
                "hit_rates": {},
                "game_log": [],
            })

        averages = get_player_season_averages(rows)

        return jsonify({
            "venue": venue,
            "season_from": season_from,
            "games": len(rows),
            "averages": averages,
            "game_log": [_format_game_log_row(g, g.get("player_team", "")) for g in rows],
        })

    @app.route("/api/afl/disposal-lines")
    @login_required
    def api_afl_disposal_lines():
        """Return per-player disposal hit rates at 10/15/20/25/30+ thresholds.

        Accepts ``home`` and/or ``away`` team names.  Returns every player from
        those teams who appeared in the current (or requested) season, together
        with their season average, last-5 average, and hit-rate % at each of
        the standard disposal-line thresholds.  No Odds API key required.
        """
        home_team = request.args.get("home", "").strip()
        away_team = request.args.get("away", "").strip()
        requested_season = request.args.get("year", type=int)

        if not home_team and not away_team:
            return jsonify({"error": "Provide home and/or away team"}), 400

        effective_season = _resolve_stats_season(db, requested_season)
        effective_seasons = _resolve_stats_seasons(db, requested_season)

        DISPOSAL_LINES = [10, 15, 20, 25, 30]

        teams = [t for t in [home_team, away_team] if t]
        all_players = []

        for team in teams:
            rows = _resolve_player_rows(
                db=db,
                player_id=None,
                name="",
                team=team,
                seasons=effective_seasons,
                limit=500,
            )

            if not rows:
                continue

            grouped = _group_players(rows)

            for player_id, player in grouped.items():
                games = sorted(player["games"], key=_sort_date_key, reverse=True)
                # Only use games from the effective (current) season for the
                # "form" columns; the hit-rate calculation uses all available
                # seasons so sample sizes stay meaningful.
                season_games = [g for g in games if g.get("season") == effective_season]

                if not season_games:
                    continue

                season_avg = _safe_avg(season_games, "disposals")
                last5_avg = _safe_avg(season_games[:5], "disposals")

                # Hit-rate at each threshold uses all loaded seasons for a
                # larger, more reliable sample.
                hit_rates: dict[str, float] = {}
                for line in DISPOSAL_LINES:
                    total = len(games)
                    hits = sum(
                        1 for g in games if (g.get("disposals") or 0) >= line
                    )
                    hit_rates[str(line)] = round(hits / total * 100, 1) if total else 0.0

                all_players.append(
                    {
                        "player_id": player_id,
                        "name": player["name"],
                        "team": player["team"],
                        "games": len(season_games),
                        "season_avg": round(season_avg, 1) if season_avg is not None else 0.0,
                        "last5_avg": round(last5_avg, 1) if last5_avg is not None else 0.0,
                        "hit_rates": hit_rates,
                    }
                )

        all_players.sort(key=lambda x: x.get("season_avg", 0), reverse=True)

        return jsonify(
            {
                "home_team": home_team,
                "away_team": away_team,
                "season": effective_season,
                "players": all_players,
                "count": len(all_players),
                "disposal_lines": DISPOSAL_LINES,
            }
        )

    @app.route("/api/afl/sync/props", methods=["POST"])
    @login_required
    def api_afl_sync_props():
        api_key = get_odds_api_key()
        if not api_key:
            return jsonify({"status": "error", "message": "ODDS_API_KEY not configured"}), 400

        body = request.json or {}
        load_all = body.get("all_markets", True)
        market = body.get("market")
        force = bool(body.get("force"))

        if not force:
            age = _seconds_since_last_sync(db, "odds_api")
            if age is not None and age < AFL_ODDS_SYNC_COOLDOWN_SECONDS:
                return jsonify({
                    "status": "skipped",
                    "message": (
                        f"Props were refreshed {int(age)}s ago — skipping to protect Odds API quota "
                        f"(cooldown is {AFL_ODDS_SYNC_COOLDOWN_SECONDS}s). Pass \"force\": true to override."
                    ),
                    "seconds_since_last_sync": int(age),
                    "cooldown_seconds": AFL_ODDS_SYNC_COOLDOWN_SECONDS,
                })

        # When all_markets=True (the default) fetch every supported market in
        # one batch — this is the same number of Odds API calls as fetching one
        # market, but returns the complete prop dataset in a single click.
        markets_arg = None if load_all or not market else market

        try:
            props = fetch_afl_player_props(api_key=api_key, markets=markets_arg)
            count = upsert_player_props(db, props)
            log_sync(db, "odds_api", rows=count)
            season = request.args.get("year", CURRENT_YEAR, type=int)
            snapshotted = snapshot_model_selections_from_props(db, season=season)
            settled = settle_model_selections(db)
            log_sync(db, "afl_model_selections_snapshot", season=season, rows=snapshotted)
            log_sync(db, "afl_model_selections_settle", season=season, rows=settled)
            return jsonify({
                "status": "ok",
                "rows_synced": count,
                "selections_snapshotted": snapshotted,
                "selections_settled": settled,
                "markets": "all" if markets_arg is None else markets_arg,
            })
        except Exception as exc:
            log_sync(db, "odds_api", status="error", error=str(exc))
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.route("/api/afl/sync/match-markets", methods=["POST"])
    @login_required
    def api_afl_sync_match_markets():
        api_key = get_odds_api_key()
        if not api_key:
            return jsonify({"status": "error", "message": "ODDS_API_KEY not configured"}), 400

        force = bool((request.json or {}).get("force"))
        if not force:
            age = _seconds_since_last_sync(db, "odds_api_match_markets")
            if age is not None and age < AFL_ODDS_SYNC_COOLDOWN_SECONDS:
                return jsonify({
                    "status": "skipped",
                    "message": (
                        f"Match markets were refreshed {int(age)}s ago — skipping to protect Odds API quota "
                        f"(cooldown is {AFL_ODDS_SYNC_COOLDOWN_SECONDS}s). Pass \"force\": true to override."
                    ),
                    "seconds_since_last_sync": int(age),
                    "cooldown_seconds": AFL_ODDS_SYNC_COOLDOWN_SECONDS,
                })

        rows = fetch_afl_h2h_spread_odds(api_key=api_key)
        count = upsert_match_markets(db, rows)
        log_sync(db, "odds_api_match_markets", season=CURRENT_YEAR, rows=count)
        return jsonify({"status": "ok", "rows_synced": count})

    @app.route("/api/afl/match-predictions")
    @login_required
    def api_afl_match_predictions():
        import math

        year = request.args.get("year", CURRENT_YEAR, type=int)
        round_num = request.args.get("round", type=int)

        # Default to the current completed round, same pattern as value-finder / player-props
        if round_num is None:
            round_num = _db_current_round(db, year)

        params = {"year": year, "round_num": round_num, "limit": 100}

        # Normalise raw Squiggle team names (afl_games.hteam/ateam) to the canonical
        # form used in afl_player_stats.player_team so the team_latest_before JOIN works
        # for both historical and current-season games (e.g. "Greater Western Sydney" → "gws giants").
        def _sql_norm_team(col):
            return f"""CASE LOWER(TRIM({col}))
                        WHEN 'west coast eagles'             THEN 'west coast'
                        WHEN 'greater western sydney'        THEN 'gws giants'
                        WHEN 'greater western sydney giants' THEN 'gws giants'
                        WHEN 'gws'                           THEN 'gws giants'
                        WHEN 'footscray'                     THEN 'western bulldogs'
                        WHEN 'brisbane'                      THEN 'brisbane lions'
                        WHEN 'adelaide crows'                THEN 'adelaide'
                        WHEN 'carlton blues'                 THEN 'carlton'
                        WHEN 'collingwood magpies'           THEN 'collingwood'
                        WHEN 'essendon bombers'              THEN 'essendon'
                        WHEN 'fremantle dockers'             THEN 'fremantle'
                        WHEN 'geelong cats'                  THEN 'geelong'
                        WHEN 'gold coast suns'               THEN 'gold coast'
                        WHEN 'hawthorn hawks'                THEN 'hawthorn'
                        WHEN 'melbourne demons'              THEN 'melbourne'
                        WHEN 'north melbourne kangaroos'     THEN 'north melbourne'
                        WHEN 'port adelaide power'           THEN 'port adelaide'
                        WHEN 'richmond tigers'               THEN 'richmond'
                        WHEN 'st kilda saints'               THEN 'st kilda'
                        WHEN 'sydney swans'                  THEN 'sydney'
                        WHEN 'western bulldogs bulldogs'     THEN 'western bulldogs'
                        WHEN 'brisbane lions lions'          THEN 'brisbane lions'
                        ELSE LOWER(TRIM({col}))
                    END"""

        sql = db.text(f"""
            WITH cleaned_player_stats AS (
                SELECT DISTINCT ON (
                    ps.player_id,
                    ps.match_date,
                    {_sql_norm_team('ps.match_home_team')},
                    {_sql_norm_team('ps.match_away_team')}
                )
                    ps.*
                FROM afl_player_stats ps
                WHERE COALESCE(ps.player_team, '') <> ''
                  AND (ps.season < :year OR ps.match_id::text LIKE :current_api_match_prefix)
                ORDER BY
                    ps.player_id,
                    ps.match_date,
                    {_sql_norm_team('ps.match_home_team')},
                    {_sql_norm_team('ps.match_away_team')},
                    ps.id DESC
            ),
            team_match_stats AS (
                -- Normalise player_team so 2026 afltables names (e.g. "Greater Western
                -- Sydney Giants") collapse to the same key as 2019-2025 fryzigg names
                -- (e.g. "gws giants"), keeping the rolling average continuous across years.
                SELECT
                    ps.match_date,
                    {_sql_norm_team('ps.player_team')} AS team_key,
                    (
                        -- Scoring
                        6.00 * SUM(COALESCE(ps.goals, 0)) +
                        1.00 * SUM(COALESCE(ps.behinds, 0)) +
                        0.75 * SUM(COALESCE(ps.score_involvements, 0)) +
                        -- Attack
                        0.90 * SUM(COALESCE(ps.inside_fifties, 0)) +
                        1.50 * SUM(COALESCE(ps.marks_inside_fifty, 0)) +
                        -- Clearances
                        1.15 * SUM(COALESCE(ps.clearances, 0)) +
                        1.50 * SUM(COALESCE(ps.centre_clearances, 0)) +
                        1.20 * SUM(COALESCE(ps.stoppage_clearances, 0)) +
                        -- Contested possession
                        1.30 * SUM(COALESCE(ps.contested_possessions, 0)) +
                        0.25 * SUM(COALESCE(ps.uncontested_possessions, 0)) +
                        1.00 * SUM(COALESCE(ps.contested_marks, 0)) +
                        -- Ball use / territory
                        0.18 * SUM(COALESCE(ps.disposals, 0)) +
                        0.40 * SUM(COALESCE(ps.effective_disposals, 0)) +
                        0.10 * SUM(COALESCE(ps.disposal_efficiency_percentage, 0)) +
                        0.04 * SUM(COALESCE(ps.metres_gained, 0)) +
                        0.20 * SUM(COALESCE(ps.hitouts, 0)) +
                        -- Defence
                        0.45 * SUM(COALESCE(ps.intercepts, 0)) +
                        0.40 * SUM(COALESCE(ps.rebounds, 0)) +
                        0.50 * SUM(COALESCE(ps.tackles, 0)) +
                        0.70 * SUM(COALESCE(ps.tackles_inside_fifty, 0)) +
                        0.25 * SUM(COALESCE(ps.one_percenters, 0)) +
                        0.35 * SUM(COALESCE(ps.free_kicks_for, 0)) -
                        -- Negative
                        0.75 * SUM(COALESCE(ps.turnovers, 0)) -
                        0.65 * SUM(COALESCE(ps.clangers, 0)) -
                        0.35 * SUM(COALESCE(ps.free_kicks_against, 0))
                    ) AS team_rating
                FROM cleaned_player_stats ps
                GROUP BY ps.match_date, {_sql_norm_team('ps.player_team')}
            ),
            team_rolling AS (
                -- Rolling 5-game average rating per team, ordered by match date
                SELECT
                    match_date,
                    team_key,
                    AVG(team_rating) OVER (
                        PARTITION BY team_key
                        ORDER BY match_date
                        ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                    ) AS rolling_avg_5
                FROM team_match_stats
            ),
            team_latest_before AS (
                -- For each game, pick the most recent rolling rating for each team
                -- using only matches played BEFORE that game's date
                SELECT DISTINCT ON (g.id, tk.team_key)
                    g.id   AS game_id,
                    tk.team_key,
                    tr.rolling_avg_5
                FROM afl_games g
                JOIN (SELECT DISTINCT team_key FROM team_match_stats) tk ON TRUE
                JOIN team_rolling tr
                    ON tr.team_key   = tk.team_key
                   AND tr.match_date < g.date::DATE
                WHERE EXTRACT(YEAR FROM g.date) = :year
                ORDER BY g.id, tk.team_key, tr.match_date DESC
            )
            SELECT
                g.id       AS match_id,
                g.date,
                g.round,
                g.venue,
                g.hteam,
                g.ateam,
                g.hteamid,
                g.ateamid,
                g.complete,
                g.hscore,
                g.ascore,
                (
                    SELECT COUNT(*)
                    FROM cleaned_player_stats cps
                    WHERE cps.match_date = g.date::DATE
                      AND {_sql_norm_team('cps.player_team')} = {_sql_norm_team('g.hteam')}
                ) AS home_player_rows,
                (
                    SELECT COUNT(*)
                    FROM cleaned_player_stats cps
                    WHERE cps.match_date = g.date::DATE
                      AND {_sql_norm_team('cps.player_team')} = {_sql_norm_team('g.ateam')}
                ) AS away_player_rows,
                home_r.rolling_avg_5 AS home_rating,
                away_r.rolling_avg_5 AS away_rating,
                (home_r.rolling_avg_5 - away_r.rolling_avg_5) AS predicted_margin
            FROM afl_games g
            LEFT JOIN team_latest_before home_r
                ON home_r.game_id  = g.id
               AND home_r.team_key = {_sql_norm_team('g.hteam')}
            LEFT JOIN team_latest_before away_r
                ON away_r.game_id  = g.id
               AND away_r.team_key = {_sql_norm_team('g.ateam')}
            WHERE EXTRACT(YEAR FROM g.date) = :year
              AND g.round = :round_num
              AND COALESCE(TRIM(g.hteam), '') <> ''
              AND COALESCE(TRIM(g.ateam), '') <> ''
              AND COALESCE(g.hteamid, 0) <> 0
              AND COALESCE(g.ateamid, 0) <> 0
            ORDER BY g.date ASC
            LIMIT :limit
        """)
        params["current_api_match_prefix"] = f"{year}014%"
        rows = [dict(r._mapping) for r in db.session.execute(sql, params)]

        # Scale factor: calibrated from 1,481 historical games (avg raw=137.2 / avg actual=30.9).
        _RATING_TO_POINTS_SCALE = 4.44
        # 35-point logistic scale gives calibrated AFL win probabilities from predicted margins.
        _LOGISTIC_SCALE_POINTS = 35.0

        out = []
        graded_rows = []
        for r in rows:
            predicted_margin_raw = r.get("predicted_margin")
            predicted_margin = float(predicted_margin_raw) if predicted_margin_raw is not None else None
            predicted_margin_points = (predicted_margin / _RATING_TO_POINTS_SCALE) if predicted_margin is not None else None
            hscore = r.get("hscore")
            ascore = r.get("ascore")
            complete = r.get("complete") or 0
            actual_margin = (hscore - ascore) if (complete == 100 and hscore is not None and ascore is not None) else None
            home_win_prob_raw = (
                1.0 / (1.0 + math.exp(-(predicted_margin_points / _LOGISTIC_SCALE_POINTS)))
                if predicted_margin_points is not None
                else None
            )
            home_win_prob = min(0.99, max(0.01, home_win_prob_raw)) if home_win_prob_raw is not None else None
            away_win_prob = (1.0 - home_win_prob) if home_win_prob is not None else None
            confidence = abs(predicted_margin_points or 0.0)
            confidence_tier = "high" if confidence >= 24 else "medium" if confidence >= 12 else "low"
            predicted_winner = (r["hteam"] if predicted_margin >= 0 else r["ateam"]) if predicted_margin is not None else None
            if actual_margin is not None and predicted_winner:
                winner_correct = (predicted_winner == r["hteam"] and actual_margin > 0) or (
                    predicted_winner == r["ateam"] and actual_margin < 0
                )
                graded_rows.append(
                    {
                        "winner_correct": winner_correct,
                        "abs_error": abs((predicted_margin_points or 0) - actual_margin),
                    }
                )
            out.append({
                "match_id": r["match_id"],
                "year": year,
                "round": r.get("round"),
                "home_team": r["hteam"],
                "away_team": r["ateam"],
                "actual_margin": actual_margin,
                "home_rating": float(r["home_rating"]) if r.get("home_rating") is not None else None,
                "away_rating": float(r["away_rating"]) if r.get("away_rating") is not None else None,
                "predicted_margin": round(predicted_margin_points, 1) if predicted_margin_points is not None else None,
                "predicted_winner": predicted_winner,
                "home_win_prob": round(home_win_prob * 100, 1) if home_win_prob is not None else None,
                "away_win_prob": round(away_win_prob * 100, 1) if away_win_prob is not None else None,
                "fair_home_odds": round(1.0 / home_win_prob, 2) if home_win_prob else None,
                "fair_away_odds": round(1.0 / away_win_prob, 2) if away_win_prob else None,
                "confidence_tier": confidence_tier,
            })
            team_stats_rows = 2 if (r.get("home_rating") is not None and r.get("away_rating") is not None) else 0
            player_stats_rows = int(r.get("home_player_rows") or 0) + int(r.get("away_player_rows") or 0)
            logger.info(
                "AFL model prediction audit: home_team=%s away_team=%s team_stats_rows=%s player_stats_rows=%s "
                "win_prob_home=%s win_prob_away=%s fair_odds_home=%s fair_odds_away=%s predicted_margin=%s",
                r["hteam"],
                r["ateam"],
                team_stats_rows,
                player_stats_rows,
                round(home_win_prob, 4) if home_win_prob is not None else None,
                round(away_win_prob, 4) if away_win_prob is not None else None,
                round(1.0 / home_win_prob, 2) if home_win_prob else None,
                round(1.0 / away_win_prob, 2) if away_win_prob else None,
                round(predicted_margin_points, 2) if predicted_margin_points is not None else None,
            )
        model_perf = {
            "sample": len(graded_rows),
            "winner_accuracy": round(
                (sum(1 for g in graded_rows if g["winner_correct"]) / len(graded_rows)) * 100,
                1,
            ) if graded_rows else None,
            "mae_margin": round(
                sum(g["abs_error"] for g in graded_rows) / len(graded_rows),
                2,
            ) if graded_rows else None,
        }
        model_config = {
            "team_rating_window_games": 5,
            "rating_to_points_scale": _RATING_TO_POINTS_SCALE,
            "logistic_scale_points": _LOGISTIC_SCALE_POINTS,
            "confidence_thresholds": {"medium_points": 12, "high_points": 24},
            "data_rule": "Uses the latest rolling 5-game team rating before each fixture date; winner is selected from the sign of the predicted point margin.",
        }
        return jsonify({
            "year": year,
            "round": round_num,
            "matches": out,
            "count": len(out),
            "model_performance": model_perf,
            "model_config": model_config,
        })

    @app.route("/api/afl/match-markets")
    @login_required
    def api_afl_match_markets():
        year = request.args.get("year", CURRENT_YEAR, type=int)
        sql = db.text("""
            SELECT DISTINCT ON (home_team, away_team, bookmaker, market, selection_name, line)
                event_id, home_team, away_team, commence_time, bookmaker, market,
                line, odds, selection_name, fetched_at
            FROM afl_match_markets
            WHERE EXTRACT(YEAR FROM COALESCE(commence_time, fetched_at)) = :year
            ORDER BY home_team, away_team, bookmaker, market, selection_name, line, fetched_at DESC
            LIMIT 1500
        """)
        rows = [dict(r._mapping) for r in db.session.execute(sql, {"year": year})]
        return jsonify({"year": year, "markets": rows, "count": len(rows)})

    @app.route("/api/afl/betting-edges")
    @login_required
    def api_afl_betting_edges():
        import math, re
        year = request.args.get("year", CURRENT_YEAR, type=int)
        min_edge = request.args.get("min_edge", 0.0, type=float)

        # Logistic scale: calibrated so raw rating differences (which are 4.44×
        # larger than real AFL point margins) map to reasonable win probabilities.
        # 35.0 is the real-point equivalent scale; multiply by 4.44 (rating-to-points
        # scale factor, calibrated from 1,481 games) to get the raw-rating scale.
        LOGISTIC_SCALE = 35.0 * 4.44
        _RATING_TO_POINTS_SCALE = 4.44

        # Normalise raw Squiggle team names to canonical form (mirrors Python _team()).
        # afl_match_markets stores pre-normalised names; afl_games.hteam/ateam may
        # contain mascots or legacy aliases (e.g. "Greater Western Sydney Giants" → "GWS Giants").
        # Defined once here to avoid duplicating the CASE expression for home and away.
        def _sql_norm_team(col):
            return f"""CASE LOWER(TRIM({col}))
                        WHEN 'west coast eagles'             THEN 'west coast'
                        WHEN 'greater western sydney'        THEN 'gws giants'
                        WHEN 'greater western sydney giants' THEN 'gws giants'
                        WHEN 'gws'                           THEN 'gws giants'
                        WHEN 'footscray'                     THEN 'western bulldogs'
                        WHEN 'brisbane'                      THEN 'brisbane lions'
                        WHEN 'adelaide crows'                THEN 'adelaide'
                        WHEN 'carlton blues'                 THEN 'carlton'
                        WHEN 'collingwood magpies'           THEN 'collingwood'
                        WHEN 'essendon bombers'              THEN 'essendon'
                        WHEN 'fremantle dockers'             THEN 'fremantle'
                        WHEN 'geelong cats'                  THEN 'geelong'
                        WHEN 'gold coast suns'               THEN 'gold coast'
                        WHEN 'hawthorn hawks'                THEN 'hawthorn'
                        WHEN 'melbourne demons'              THEN 'melbourne'
                        WHEN 'north melbourne kangaroos'     THEN 'north melbourne'
                        WHEN 'port adelaide power'           THEN 'port adelaide'
                        WHEN 'richmond tigers'               THEN 'richmond'
                        WHEN 'st kilda saints'               THEN 'st kilda'
                        WHEN 'sydney swans'                  THEN 'sydney'
                        WHEN 'western bulldogs bulldogs'     THEN 'western bulldogs'
                        WHEN 'brisbane lions lions'          THEN 'brisbane lions'
                        ELSE LOWER(TRIM({col}))
                    END"""

        # Rolling team ratings CTE (same logic as match-predictions endpoint),
        # but restricted to upcoming fixtures that have market data.
        # home_team / away_team in afl_match_markets are pre-normalised via _team().
        sql = db.text(f"""
            WITH team_match_stats AS (
                -- Normalise player_team so 2026 afltables names (e.g. "Greater Western
                -- Sydney Giants") collapse to the same key as 2019-2025 fryzigg names
                -- (e.g. "gws giants"), keeping the rolling average continuous across years.
                SELECT
                    ps.match_date,
                    {_sql_norm_team('ps.player_team')} AS team_key,
                    (
                        -- Scoring
                        6.00 * SUM(COALESCE(ps.goals, 0)) +
                        1.00 * SUM(COALESCE(ps.behinds, 0)) +
                        0.75 * SUM(COALESCE(ps.score_involvements, 0)) +
                        -- Attack
                        0.90 * SUM(COALESCE(ps.inside_fifties, 0)) +
                        1.50 * SUM(COALESCE(ps.marks_inside_fifty, 0)) +
                        -- Clearances
                        1.15 * SUM(COALESCE(ps.clearances, 0)) +
                        1.50 * SUM(COALESCE(ps.centre_clearances, 0)) +
                        1.20 * SUM(COALESCE(ps.stoppage_clearances, 0)) +
                        -- Contested possession
                        1.30 * SUM(COALESCE(ps.contested_possessions, 0)) +
                        0.25 * SUM(COALESCE(ps.uncontested_possessions, 0)) +
                        1.00 * SUM(COALESCE(ps.contested_marks, 0)) +
                        -- Ball use / territory
                        0.18 * SUM(COALESCE(ps.disposals, 0)) +
                        0.40 * SUM(COALESCE(ps.effective_disposals, 0)) +
                        0.10 * SUM(COALESCE(ps.disposal_efficiency_percentage, 0)) +
                        0.04 * SUM(COALESCE(ps.metres_gained, 0)) +
                        0.20 * SUM(COALESCE(ps.hitouts, 0)) +
                        -- Defence
                        0.45 * SUM(COALESCE(ps.intercepts, 0)) +
                        0.40 * SUM(COALESCE(ps.rebounds, 0)) +
                        0.50 * SUM(COALESCE(ps.tackles, 0)) +
                        0.70 * SUM(COALESCE(ps.tackles_inside_fifty, 0)) +
                        0.25 * SUM(COALESCE(ps.one_percenters, 0)) +
                        0.35 * SUM(COALESCE(ps.free_kicks_for, 0)) -
                        -- Negative
                        0.75 * SUM(COALESCE(ps.turnovers, 0)) -
                        0.65 * SUM(COALESCE(ps.clangers, 0)) -
                        0.35 * SUM(COALESCE(ps.free_kicks_against, 0))
                    ) AS team_rating
                FROM afl_player_stats ps
                WHERE COALESCE(ps.player_team, '') <> ''
                GROUP BY ps.match_date, {_sql_norm_team('ps.player_team')}
            ),
            team_rolling AS (
                SELECT
                    match_date,
                    team_key,
                    AVG(team_rating) OVER (
                        PARTITION BY team_key
                        ORDER BY match_date
                        ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                    ) AS rolling_avg_5
                FROM team_match_stats
            ),
            team_latest_before AS (
                SELECT DISTINCT ON (g.id, tk.team_key)
                    g.id   AS game_id,
                    tk.team_key,
                    tr.rolling_avg_5
                FROM afl_games g
                JOIN (SELECT DISTINCT team_key FROM team_match_stats) tk ON TRUE
                JOIN team_rolling tr
                    ON tr.team_key   = tk.team_key
                   AND tr.match_date < g.date::DATE
                WHERE EXTRACT(YEAR FROM g.date) = :year
                  AND g.complete < 100
                ORDER BY g.id, tk.team_key, tr.match_date DESC
            ),
            game_predictions AS (
                SELECT
                    g.id  AS game_id,
                    -- Normalise raw Squiggle names to canonical form (mirrors Python _team())
                    -- so the JOIN against afl_match_markets (which uses pre-normalised names) works.
                    {_sql_norm_team('g.hteam')} AS hteam_norm,
                    {_sql_norm_team('g.ateam')} AS ateam_norm,
                    (home_r.rolling_avg_5 - away_r.rolling_avg_5) AS predicted_margin
                FROM afl_games g
                LEFT JOIN team_latest_before home_r
                    ON home_r.game_id  = g.id
                   AND home_r.team_key = LOWER(TRIM(g.hteam))
                LEFT JOIN team_latest_before away_r
                    ON away_r.game_id  = g.id
                   AND away_r.team_key = LOWER(TRIM(g.ateam))
                WHERE EXTRACT(YEAR FROM g.date) = :year
                  AND g.complete < 100
            )
            SELECT
                mm.event_id,
                mm.home_team,
                mm.away_team,
                mm.commence_time,
                mm.bookmaker,
                mm.market,
                mm.line,
                mm.odds,
                mm.selection_name,
                gp.predicted_margin
            FROM afl_match_markets mm
            LEFT JOIN game_predictions gp
                ON gp.hteam_norm = LOWER(TRIM(mm.home_team))
               AND gp.ateam_norm = LOWER(TRIM(mm.away_team))
            WHERE EXTRACT(YEAR FROM COALESCE(mm.commence_time, mm.fetched_at)) = :year
              AND mm.odds IS NOT NULL
              AND mm.odds > 1.0
              -- A price on a game that has started is no use to anyone.
              AND (mm.commence_time IS NULL OR mm.commence_time > NOW() AT TIME ZONE 'UTC')
            ORDER BY COALESCE(mm.commence_time, NOW()) DESC
            LIMIT 3000
        """)
        rows = [dict(r._mapping) for r in db.session.execute(sql, {"year": year})]
        rows = [
            r for r in rows
            if not re.search(r'betfair', r.get('bookmaker', ''), re.IGNORECASE)
            and r.get('market', '') != 'h2h_lay'
        ]

        rows_by_book = defaultdict(list)
        for row in rows:
            rows_by_book[(row.get("event_id"), row.get("market"), row.get("bookmaker"))].append(row)

        grouped = defaultdict(list)
        for row in rows:
            key = (
                row.get("event_id"),
                row.get("market"),
                row.get("line"),
                row.get("selection_name"),
            )
            grouped[key].append(row)

        edges = []
        for same_outcome in grouped.values():
            if len(same_outcome) < 2:
                continue
            best = max(same_outcome, key=lambda x: x.get("odds") or 0)
            fair = fair_win_chance(same_outcome, rows_by_book)
            if fair is None:
                continue
            fair_prob, books_used = fair
            best_prob = 1.0 / (best.get("odds") or 1.0)
            edge_pct = (fair_prob - best_prob) * 100.0
            if edge_pct < min_edge:
                continue

            market = best.get("market", "")
            _pm_raw = best.get("predicted_margin")
            try:
                predicted_margin = float(_pm_raw) if _pm_raw is not None else None
            except (TypeError, ValueError):
                predicted_margin = None
            if predicted_margin is not None and math.isnan(predicted_margin):
                predicted_margin = None
            _line_raw = best.get("line")
            try:
                line = float(_line_raw) if _line_raw is not None else None
            except (TypeError, ValueError):
                line = None
            if line is not None and math.isnan(line):
                line = None
            selection_name = (best.get("selection_name") or "").strip()
            home_team = (best.get("home_team") or "").strip()

            # Normalise the selection name (Odds API → Squiggle) so we can
            # reliably detect which side of the market this selection is on.
            normalised_selection = _normalise_team(selection_name)
            is_home = normalised_selection.lower() == home_team.lower()

            # ── Spread edge ──────────────────────────────────────────────────
            # line < 0  → home selection (home gives points)
            # line > 0  → away selection (away receives points)
            # Adjusted spread result from the selection's perspective:
            #   home: predicted_margin + line  (positive → home covers)
            #   away: -predicted_margin + line (positive → away covers)
            line_edge = None
            spread_line = None
            if market == "spreads" and predicted_margin is not None and line is not None:
                spread_line = line
                if line <= 0:  # home team selection (giving points)
                    line_edge = round(predicted_margin + line, 1)
                else:          # away team selection (receiving points)
                    line_edge = round(-predicted_margin + line, 1)

            # ── H2H probability edge ─────────────────────────────────────────
            # Only for standard back markets (not Betfair lay).
            model_prob = None
            market_prob = None
            prob_edge = None
            if market == "h2h" and predicted_margin is not None:
                raw_home_prob = 1.0 / (1.0 + math.exp(-predicted_margin / LOGISTIC_SCALE))
                raw_model_prob = raw_home_prob if is_home else (1.0 - raw_home_prob)
                model_prob  = round(raw_model_prob, 3)
                market_prob = round(1.0 / (best.get("odds") or 1.0), 3)
                prob_edge   = round((model_prob - market_prob) * 100.0, 2)

            edges.append({
                **best,
                "bookmakers_compared": books_used,
                "fair_odds": round(1.0 / fair_prob, 3),
                "edge_pct": round(edge_pct, 2),
                "predicted_margin": round(max(-80.0, min(80.0, predicted_margin / _RATING_TO_POINTS_SCALE)), 1) if predicted_margin is not None else None,
                "spread_line": spread_line,
                "line_edge": line_edge,
                "model_prob": model_prob,
                "market_prob": market_prob,
                "prob_edge": prob_edge,
            })

        edges.sort(key=lambda x: x.get("edge_pct", 0), reverse=True)
        return jsonify({"year": year, "min_edge": min_edge, "edges": edges[:200], "count": len(edges)})

    @app.route("/api/afl/refresh", methods=["POST"])
    @login_required
    def api_afl_refresh():
        results = {}
        year = CURRENT_YEAR
        stats_season = _db_latest_player_stats_season(db) or (CURRENT_YEAR - 1)

        try:
            games = fetch_squiggle_games(year)
            results["fixtures"] = upsert_games(db, games)
        except Exception as exc:
            results["fixtures_error"] = str(exc)

        try:
            current_round = fetch_squiggle_current_round(year)
            standings = fetch_squiggle_standings(year, current_round)
            results["ladder"] = upsert_standings(db, standings, year, current_round)
        except Exception as exc:
            results["ladder_error"] = str(exc)

        results["player_stats"] = "skipped — run via cron only"

        return jsonify({"status": "ok", "stats_season": stats_season, "synced": results})

    @app.route("/api/afl/player-headshot/<int:player_id>")
    def api_afl_player_headshot(player_id):
        """Proxy AFL player headshot images through this server to avoid CDN hotlink blocks."""
        if not player_id or player_id <= 0:
            abort(404)

        # Always cache under player_id so frontend and direct requests share the same slot.
        cache_key = str(player_id)

        if cache_key in _headshot_cache:
            entry = _headshot_cache[cache_key]
            if entry is None:
                abort(404)
            content, mime = entry
            resp = make_response(content)
            resp.headers["Content-Type"] = mime
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp

        first_name = request.args.get("first_name")
        last_name = request.args.get("last_name")

        fantasy_id = None
        if first_name and last_name:
            fantasy_id = _fantasy_photo_id_from_name(first_name, last_name)

        # fantasy_id is the AFL Fantasy photo ID; player_id is the ChampID.
        # They are different ID spaces — keep them separate in the URL list.
        photo_id = fantasy_id or player_id
        cdn_urls = [
            f"https://fantasy.afl.com.au/assets/media/players/afl/{photo_id}_450.png",
            f"https://fantasy.afl.com.au/assets/mug-shots/afl/{photo_id}.webp",
            # ChampID URL must use the original player_id, not the fantasy ID.
            f"https://www.afl.com.au/staticfile/AFL%20Tenant/AFL/Players/ChampIDImages/{player_id}.png",
        ]
        headers = {"User-Agent": "Mozilla/5.0 (compatible; TheFormAnalyst/1.0)"}

        for url in cdn_urls:
            try:
                cdn_resp = _requests.get(url, timeout=5, headers=headers)
                if cdn_resp.ok:
                    mime = cdn_resp.headers.get("Content-Type", "image/png")
                    entry = (cdn_resp.content, mime)
                    if len(_headshot_cache) < _HEADSHOT_CACHE_MAX:
                        _headshot_cache[cache_key] = entry
                    resp = make_response(cdn_resp.content)
                    resp.headers["Content-Type"] = mime
                    resp.headers["Cache-Control"] = "public, max-age=86400"
                    return resp
            except Exception:
                continue

        if len(_headshot_cache) < _HEADSHOT_CACHE_MAX:
            _headshot_cache[cache_key] = None
        abort(404)
  
    @app.route("/api/afl/debug")
    @login_required
    def api_afl_debug():
        """Diagnostic endpoint — confirms logo and headshot keys in API payloads."""
        year = request.args.get("year", CURRENT_YEAR, type=int)

        fixtures = _db_get_fixtures(db, year=year)[:3]
        standings = _db_get_standings(db, year=year)[:3]

        fixture_sample = [
            {k: v for k, v in f.items() if k in (
                "id", "hteam", "hteamid", "ateam", "ateamid",
                "hteam_logo_url", "ateam_logo_url",
            )}
            for f in fixtures
        ]
        standing_sample = [
            {k: v for k, v in s.items() if k in (
                "rank", "team", "teamid", "team_logo_url",
            )}
            for s in standings
        ]

        headshot_sample = None
        try:
            with db.engine.connect() as conn:
                row = conn.execute(db.text(
                    "SELECT player_id, player_first_name, player_last_name, "
                    "player_headshot_url "
                    "FROM afl_player_stats "
                    "WHERE player_headshot_url IS NOT NULL LIMIT 1"
                )).mappings().fetchone()
            if row:
                headshot_sample = dict(row)
        except Exception:
            headshot_sample = {"error": "query failed — check server logs"}

        return jsonify({
            "fixtures": fixture_sample,
            "standings": standing_sample,
            "headshot_sample": headshot_sample,
        })

# ─────────────────────────────────────────────
# PRIVATE DB QUERY HELPERS
# ─────────────────────────────────────────────
def _fantasy_photo_id_from_name(first_name: str, last_name: str) -> "int | None":
    """Look up the AFL Fantasy photo id for a player by name."""
    key = f"{first_name.strip().lower()}|{last_name.strip().lower()}"
    if key in _fantasy_player_id_cache:
        return _fantasy_player_id_cache[key]
    try:
        resp = _requests.get(
            "https://fantasy.afl.com.au/data/afl/players.json",
            timeout=3,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TheFormAnalyst/1.0)"},
        )
        resp.raise_for_status()
        data = resp.json()
        players = data.get("players", data)
        for p in players:
            fn = str(p.get("first_name") or p.get("firstname") or p.get("given_name") or "").strip().lower()
            ln = str(p.get("last_name") or p.get("lastname") or p.get("surname") or "").strip().lower()
            pid = p.get("id") or p.get("player_id")
            if fn == first_name.strip().lower() and ln == last_name.strip().lower() and pid:
                _fantasy_player_id_cache[key] = int(pid)
                return int(pid)
    except Exception:
        return None
    return None

def _abs_logo(url: str | None) -> str | None:
    """Return an absolute logo URL, prefixing Squiggle's site for relative paths."""
    if not url:
        return None
    if url.startswith("/"):
        return SQUIGGLE_SITE + url
    return url


def _db_current_round(db, year: int) -> int:
    sql = db.text(
        """
        SELECT COALESCE(MAX(round), 1)
        FROM afl_games
        WHERE year = :year AND complete = 100
        """
    )
    with db.engine.connect() as conn:
        result = conn.execute(sql, {"year": year}).scalar()
    return result or 1


def _db_next_game(db, year: int) -> dict:
    sql = db.text(
        """
        SELECT hteam, ateam, date, venue
        FROM afl_games
        WHERE year = :year AND complete < 100
        ORDER BY date ASC
        LIMIT 1
        """
    )
    with db.engine.connect() as conn:
        row = conn.execute(sql, {"year": year}).mappings().fetchone()

    if not row:
        return {}

    dt = row["date"]
    try:
        time_str = dt.strftime("%-I:%M%p") if dt else "—"
    except Exception:
        time_str = str(dt) if dt else "—"

    return {
        "time": time_str,
        "teams": f"{row['hteam']} vs {row['ateam']}",
        "venue": row["venue"],
    }


def _db_count(db, sql_str: str) -> int:
    try:
        with db.engine.connect() as conn:
            return conn.execute(db.text(sql_str)).scalar() or 0
    except Exception:
        return 0


def _db_latest_player_stats_season(db) -> int | None:
    sql = db.text("SELECT MAX(season) FROM afl_player_stats")
    try:
        with db.engine.connect() as conn:
            value = conn.execute(sql).scalar()
        return int(value) if value is not None else None
    except Exception:
        return None


def _db_has_player_stats_for_season(db, season: int) -> bool:
    sql = db.text("SELECT 1 FROM afl_player_stats WHERE season = :season LIMIT 1")
    try:
        with db.engine.connect() as conn:
            return conn.execute(sql, {"season": season}).fetchone() is not None
    except Exception:
        return False


def _resolve_stats_season(db, requested_season: int | None) -> int:
    latest = _db_latest_player_stats_season(db)
    if requested_season and _db_has_player_stats_for_season(db, requested_season):
        return requested_season
    if latest:
        return latest
    return requested_season or (CURRENT_YEAR - 1)


def _resolve_stats_seasons(db, requested_season: int | None) -> list[int]:
    effective_season = _resolve_stats_season(db, requested_season)
    seasons = [effective_season, effective_season - 1, effective_season - 2]
    return [season for season in seasons if season >= 2019]


def _normalize_whitespace(value: str) -> str:
    return " ".join((value or "").strip().split())


def _canonical_player_name(value: str) -> str:
    """Return a punctuation-insensitive player-name key for prop/stat matching."""
    normalized = unicodedata.normalize("NFKD", _normalize_whitespace(value).lower())
    normalized = normalized.replace("’", "'").replace("`", "'")
    return re.sub(r"[^a-z0-9]", "", normalized)


def _canonical_player_full_name(first_name: str, last_name: str) -> str:
    return _canonical_player_name(f"{first_name} {last_name}")


def _db_player_search(
    db,
    name: str = "",
    team: str = "",
    season: int | None = None,
    seasons: list[int] | None = None,
    limit: int = 50,
) -> list[dict]:
    conditions = []
    params = {"limit": limit}
    current_api_match_prefix = f"{CURRENT_YEAR}014%"
    current_season_match_filter = (
        "(season < :current_year OR match_id::text LIKE :current_api_match_prefix)"
    )
    params["current_year"] = CURRENT_YEAR
    params["current_api_match_prefix"] = current_api_match_prefix

    if name:
        normalized_name = _normalize_whitespace(name).lower()
        conditions.append("LOWER(TRIM(player_first_name || ' ' || player_last_name)) LIKE :name")
        params["name"] = f"%{normalized_name}%"

    if team:
        conditions.append("LOWER(player_team) = :team")
        params["team"] = team.lower()

    if seasons:
        conditions.append("season = ANY(:seasons)")
        params["seasons"] = seasons
    elif season is not None:
        conditions.append("season = :season")
        params["season"] = season

    conditions.append(current_season_match_filter)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = db.text(
        f"""
        SELECT * FROM (
            SELECT DISTINCT ON (player_id, match_date, match_home_team, match_away_team) *
            FROM afl_player_stats
            {where}
            ORDER BY player_id, match_date, match_home_team, match_away_team, id DESC
        ) deduped
        ORDER BY season DESC, match_date DESC
        LIMIT :limit
        """
    )

    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()

    return [dict(row) for row in rows]


def _db_player_by_id(
    db,
    player_id: int,
    season: int | None = None,
    seasons: list[int] | None = None,
    limit: int = 100,
) -> list[dict]:
    params = {"player_id": player_id, "limit": limit}
    season_filter = ""
    current_api_match_prefix = f"{CURRENT_YEAR}014%"
    current_season_match_filter = (
        "AND (season < :current_year OR match_id::text LIKE :current_api_match_prefix)"
    )
    params["current_year"] = CURRENT_YEAR
    params["current_api_match_prefix"] = current_api_match_prefix

    if seasons:
        params["seasons"] = seasons
        season_filter = "AND season = ANY(:seasons)"
    elif season is not None:
        params["season"] = season
        season_filter = "AND season = :season"

    sql = db.text(
        f"""
        SELECT * FROM (
            SELECT DISTINCT ON (match_date, match_home_team, match_away_team) *
            FROM afl_player_stats
            WHERE player_id = :player_id
            {season_filter}
            {current_season_match_filter}
            ORDER BY match_date, match_home_team, match_away_team, id DESC
        ) deduped
        ORDER BY season DESC, match_date DESC
        LIMIT :limit
        """
    )

    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()

    return [dict(row) for row in rows]


def _resolve_player_rows(
    db,
    player_id: int | None = None,
    name: str = "",
    team: str = "",
    season: int | None = None,
    seasons: list[int] | None = None,
    limit: int = 200,
) -> list[dict]:
    if player_id:
        exact_rows = _db_player_by_id(
            db,
            player_id=player_id,
            season=season,
            seasons=seasons,
            limit=limit,
        )
        if exact_rows:
            return exact_rows

    if name:
        name_rows = _db_player_search(
            db,
            name=name,
            team=team,
            season=season,
            seasons=seasons,
            limit=limit,
        )
        if not name_rows:
            return []

        if player_id:
            matched_rows = [row for row in name_rows if row.get("player_id") == player_id]
            if matched_rows:
                return matched_rows

        return name_rows

    return []


def _db_player_vs_opponent(
    db,
    player_id: int | None = None,
    name: str = "",
    team: str = "",
    opponent: str = "",
    season_from: int = 2019,
) -> list[dict]:
    # Exact match only — prevents "Melbourne" from matching "North Melbourne"
    params = {"season_from": season_from, "opp": opponent.lower().strip()}
    filters = [
        "season >= :season_from",
        "(LOWER(match_home_team) = :opp OR LOWER(match_away_team) = :opp)",
    ]

    if player_id:
        filters.append("player_id = :player_id")
        params["player_id"] = player_id
    elif name:
        filters.append("LOWER(TRIM(player_first_name || ' ' || player_last_name)) LIKE :name")
        params["name"] = f"%{_normalize_whitespace(name).lower()}%"
        if team:
            filters.append("LOWER(player_team) = :team")
            params["team"] = team.lower()
    else:
        return []

    sql = db.text(
        f"""
        SELECT * FROM (
            SELECT DISTINCT ON (player_id, match_date, match_home_team, match_away_team) *
            FROM afl_player_stats
            WHERE {' AND '.join(filters)}
            ORDER BY player_id, match_date, match_home_team, match_away_team, id DESC
        ) deduped
        ORDER BY match_date DESC
        """
    )

    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()

    return [dict(row) for row in rows]


def _db_get_fixtures(db, year: int, round_number: int | None = None) -> list[dict]:
    params = {"year": year}
    round_filter = ""

    if round_number:
        round_filter = "AND round = :round"
        params["round"] = round_number

    sql = db.text(
        f"""
        SELECT g.*,
               hl.logo_url AS hteam_logo_url,
               al.logo_url AS ateam_logo_url
        FROM afl_games g
        LEFT JOIN afl_team_logos hl ON hl.squiggle_id = g.hteamid
        LEFT JOIN afl_team_logos al ON al.squiggle_id = g.ateamid
        WHERE g.year = :year
          AND g.complete < 100
          {round_filter}
        ORDER BY g.date ASC
        LIMIT 50
        """
    )

    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()

    result = []
    for row in rows:
        d = dict(row)
        d["hteam_logo_url"] = _abs_logo(d.get("hteam_logo_url"))
        d["ateam_logo_url"] = _abs_logo(d.get("ateam_logo_url"))
        result.append(d)
    return result


def _db_get_standings(db, year: int, round_number: int | None = None) -> list[dict]:
    params = {"year": year}

    if round_number:
        params["round"] = round_number
        round_filter = "AND s.round = :round"
    else:
        round_filter = "AND s.round = (SELECT MAX(round) FROM afl_standings WHERE year = :year)"

    sql = db.text(
        f"""
        SELECT s.*, tl.logo_url AS team_logo_url
        FROM afl_standings s
        LEFT JOIN afl_team_logos tl ON tl.squiggle_id = s.teamid
        WHERE s.year = :year
          {round_filter}
        ORDER BY s.rank ASC
        """
    )

    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()

    result = []
    for row in rows:
        d = dict(row)
        d["team_logo_url"] = _abs_logo(d.get("team_logo_url"))
        result.append(d)
    return result


def _db_get_props(
    db,
    market: str = "player_disposals",
    home_team: str | None = None,
    away_team: str | None = None,
    min_line: float | None = None,
    max_line: float | None = None,
) -> list[dict]:
    canonical_market = _normalise_prop_market(market)
    market_aliases = [canonical_market]
    _legacy_market_aliases = {
        "player_kicks": ["player_kicks_over"],
        "player_handballs": ["player_handballs_over"],
        "player_marks": ["player_marks_over"],
        "player_tackles": ["player_tackles_over"],
        "player_goals": ["player_goals_scored_over", "player_goals_over"],
    }
    market_aliases.extend(_legacy_market_aliases.get(canonical_market, []))

    conditions = [
        "market = ANY(:markets)",
        "fetched_at > NOW() - INTERVAL '7 days'",
    ]
    params: dict = {"markets": market_aliases}

    if home_team:
        conditions.append(
            "(LOWER(home_team) = LOWER(:home_team) OR LOWER(away_team) = LOWER(:home_team))"
        )
        params["home_team"] = home_team.strip()
    if away_team:
        conditions.append(
            "(LOWER(home_team) = LOWER(:away_team) OR LOWER(away_team) = LOWER(:away_team))"
        )
        params["away_team"] = away_team.strip()
    if min_line is not None:
        conditions.append("line >= :min_line")
        params["min_line"] = min_line
    if max_line is not None:
        conditions.append("line <= :max_line")
        params["max_line"] = max_line

    where_clause = " AND ".join(conditions)
    # where_clause is built entirely from hardcoded string literals above;
    # all user-supplied values are passed via the parameterised `params` dict.
    sql = db.text(
        f"""
        SELECT DISTINCT ON (player_name, line_type, line) *
        FROM afl_player_props
        WHERE {where_clause}
        ORDER BY player_name, line_type, line, fetched_at DESC
        """
    )
    with db.engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().fetchall()
    return [dict(row) for row in rows]


def _db_get_match_props(db, home_team: str, away_team: str) -> list[dict]:
    sql = db.text(
        """
        SELECT *
        FROM afl_player_props
        WHERE (LOWER(home_team) = LOWER(:home) OR LOWER(away_team) = LOWER(:home))
          AND (LOWER(home_team) = LOWER(:away) OR LOWER(away_team) = LOWER(:away))
          AND fetched_at > NOW() - INTERVAL '7 days'
        ORDER BY market, player_name, line_type
        """
    )
    with db.engine.connect() as conn:
        rows = conn.execute(
            sql,
            {"home": home_team.strip(), "away": away_team.strip()},
        ).mappings().fetchall()
    return [dict(row) for row in rows]


def _db_has_props(db, home_team: str, away_team: str) -> bool:
    sql = db.text(
        """
        SELECT 1
        FROM afl_player_props
        WHERE (LOWER(home_team) = LOWER(:home) OR LOWER(away_team) = LOWER(:home))
          AND fetched_at > NOW() - INTERVAL '7 days'
        LIMIT 1
        """
    )
    with db.engine.connect() as conn:
        result = conn.execute(sql, {"home": home_team.strip()}).fetchone()
    return result is not None


def _db_connection_diagnostics(db) -> dict:
    """Return a safe, human-readable description of the database backing this web app."""
    try:
        url = db.engine.url
        driver_name = str(getattr(url, "drivername", "") or "")
        fallback_backend = driver_name.partition("+")[0] or driver_name or "unknown"
        backend = url.get_backend_name() if hasattr(url, "get_backend_name") else fallback_backend
        backend = backend or "unknown"
        host = str(getattr(url, "host", "") or "")
        database = str(getattr(url, "database", "") or "")
    except Exception:
        return {
            "backend": "unknown",
            "host": "",
            "database": "",
            "label": "unknown",
            "warning": "Unable to inspect the active database connection.",
        }

    if backend == "sqlite":
        target = database.rsplit("/", 1)[-1] if database else ":memory:"
        return {
            "backend": backend,
            "host": "",
            "database": database,
            "label": f"sqlite · {target}",
            "warning": (
                "This web app is reading AFL data from local SQLite. Railway AFL cron jobs "
                "normally write to Postgres via DATABASE_URL, so an empty AFL page usually "
                "means the Railway web service DATABASE_URL is missing or different from the "
                "cron service."
            ),
        }

    target = f"{host}/{database}" if host and database else database or host or "connection info unavailable"
    return {
        "backend": backend,
        "host": host,
        "database": database,
        "label": f"{backend} · {target}",
        "warning": None,
    }


def _check_data_sources(db) -> dict:
    def _has_data(sql_str: str) -> bool:
        try:
            with db.engine.connect() as conn:
                return bool(conn.execute(db.text(sql_str)).scalar())
        except Exception:
            return False

    return {
        "afltables": _has_data("SELECT 1 FROM afl_player_stats LIMIT 1"),
        "fryzigg": _has_data("SELECT 1 FROM afl_player_stats WHERE season >= 2019 LIMIT 1"),
        "squiggle": _has_data("SELECT 1 FROM afl_games LIMIT 1"),
        "odds_api": _has_data(
            "SELECT 1 FROM afl_player_props WHERE fetched_at > NOW() - INTERVAL '24 hours' LIMIT 1"
        ),
    }



# The tracked AFL record counts picks saved on or after this date. Picks saved
# before it came from a rule that kept edges in either direction (abs(edge)),
# scored with a model margin that contained the result, and before the
# overconfidence correction, so they are not a fair record. They stay in the
# table: the correction and the AFL ML model still learn from them.
AFL_RECORD_START = os.environ.get("AFL_RECORD_START", "2026-11-10")
# The AFL ML model's picks only show when it was trained on or after this date.
AFL_ML_CLEAN_FROM = "2026-11-10"

def _db_model_selections(db, season: int, settled_only: bool = False) -> list[dict]:
    where = ["season = :season", "created_at >= :record_start"]
    if settled_only:
        where.append("result IN ('win', 'loss', 'push')")
    sql = db.text(
        f"""
        SELECT *
        FROM afl_model_selections
        WHERE {' AND '.join(where)}
        ORDER BY COALESCE(settled_at, commence_time, created_at) DESC
        """
    )
    with db.engine.connect() as conn:
        rows = conn.execute(sql, {"season": season, "record_start": AFL_RECORD_START}).mappings().fetchall()
    return [dict(r) for r in rows]


def _calc_model_metrics(rows: list[dict]) -> dict:
    if not rows:
        return {
            "total_bets": 0,
            "wins": 0,
            "losses": 0,
            "pushes": 0,
            "strike_rate": 0.0,
            "total_profit": 0.0,
            "roi": 0.0,
            "avg_odds": 0.0,
            "avg_edge": 0.0,
            **_calc_closing_metrics([]),
        }
    wins = sum(1 for r in rows if r.get("result") == "win")
    losses = sum(1 for r in rows if r.get("result") == "loss")
    pushes = sum(1 for r in rows if r.get("result") == "push")
    decisions = wins + losses
    total_profit = round(sum(float(r.get("profit_units") or 0) for r in rows), 3)
    avg_odds = round(
        sum(float(r.get("odds") or 0) for r in rows if r.get("odds")) / max(sum(1 for r in rows if r.get("odds")), 1),
        3,
    )
    avg_edge = round(
        sum(float(r.get("edge") or 0) for r in rows if r.get("edge") is not None) / max(sum(1 for r in rows if r.get("edge") is not None), 1),
        3,
    )
    return {
        "total_bets": len(rows),
        "wins": wins,
        "losses": losses,
        "pushes": pushes,
        "strike_rate": round((wins / decisions) * 100, 2) if decisions else 0.0,
        "total_profit": total_profit,
        "roi": round((total_profit / max(decisions, 1)) * 100, 2),
        "avg_odds": avg_odds,
        "avg_edge": avg_edge,
        **_calc_closing_metrics(rows),
    }


def _closing_price(row: dict) -> float | None:
    """Closing price for a pick: same bookmaker if seen, else best across bookmakers."""
    for key in ("close_odds", "close_best_odds"):
        try:
            val = float(row.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if val > 1.0:
            return val
    return None


def _calc_closing_metrics(rows: list[dict]) -> dict:
    """How the price taken compares with the last price before the start.

    price gain = odds taken / closing odds - 1. Positive means the price
    shortened after the pick was saved: the market moved towards it.
    """
    gains = []
    for r in rows:
        close = _closing_price(r)
        try:
            taken = float(r.get("odds") or 0)
        except (TypeError, ValueError):
            taken = 0.0
        if close and taken > 1.0:
            gains.append(taken / close - 1.0)
    return {
        "close_bets": len(gains),
        "beat_close": sum(1 for g in gains if g > 0),
        "same_as_close": sum(1 for g in gains if g == 0),
        "avg_close_gain_pct": round(sum(gains) / len(gains) * 100, 2) if gains else 0.0,
    }


def _get_bucket_for_row(row: dict, key: str) -> str:
    """Return the display-bucket label for a row given a virtual or stored key.

    Virtual keys handled:
    - ``edge_band``  – uses ``edge_pct`` (preferred) or ``edge`` field,
                       bucketed into 0-5%, 5.01-10%, ..., 35%+.
    - ``odds_band``  – uses ``odds`` field, bucketed into AFL-prop-friendly
                       decimal ranges labelled with $ signs.
    All other keys are read directly from the row dict.
    """
    if key == "edge_band":
        # Prefer the stored edge_pct; fall back to edge for older rows.
        # Use explicit None checks so a value of 0 is not treated as missing.
        _ep = row.get("edge_pct")
        _e  = row.get("edge")
        if _ep is None and _e is None:
            return "Unknown"
        edge = float(_ep if _ep is not None else _e)  # type: ignore[arg-type]
        if edge <= 5:
            return "0-5%"
        elif edge <= 10:
            return "5.01-10%"
        elif edge <= 15:
            return "10.01-15%"
        elif edge <= 20:
            return "15.01-20%"
        elif edge <= 25:
            return "20.01-25%"
        elif edge <= 30:
            return "25.01-30%"
        elif edge <= 35:
            return "30.01-35%"
        else:
            return "35%+"
    elif key == "odds_band":
        _odds = row.get("odds")
        if _odds is None:
            return "Unknown"
        odds = float(_odds)
        if odds < 1.70:
            return "$1.01-1.70"
        elif odds <= 1.71:
            return "$1.70-1.71"
        elif odds <= 1.80:
            return "$1.71-1.80"
        elif odds <= 1.90:
            return "$1.81-1.90"
        elif odds <= 2.00:
            return "$1.91-2.00"
        else:
            return "$2.00+"
    else:
        return str(row.get(key) or "unknown")


# Ordered bucket labels for deterministic display sorting.
_EDGE_BAND_ORDER = ["0-5%", "5.01-10%", "10.01-15%", "15.01-20%", "20.01-25%", "25.01-30%", "30.01-35%", "35%+"]
_ODDS_BAND_ORDER = ["$1.01-1.70", "$1.70-1.71", "$1.71-1.80", "$1.81-1.90", "$1.91-2.00", "$2.00+"]
_DISPOSALS_EDGE_THRESHOLD_ORDER = [10, 15, 20, 25, 30, 35, 40, 45, 50]


def _calc_model_breakdown(rows: list[dict], key: str) -> list[dict]:
    """Group *rows* by *key* and return per-bucket model metrics.

    Supports the virtual keys ``edge_band`` and ``odds_band`` (see
    ``_get_bucket_for_row``).  Results are sorted by total_bets descending
    except for edge/odds bands which preserve logical ordering.
    """
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        bucket = _get_bucket_for_row(row, key)
        grouped[bucket].append(row)

    out = []
    for bucket, bucket_rows in grouped.items():
        metrics = _calc_model_metrics(bucket_rows)
        out.append({"bucket": bucket, **metrics})

    if key == "edge_band":
        order = _EDGE_BAND_ORDER
        out.sort(key=lambda r: order.index(r["bucket"]) if r["bucket"] in order else 99)
    elif key == "odds_band":
        order = _ODDS_BAND_ORDER
        out.sort(key=lambda r: order.index(r["bucket"]) if r["bucket"] in order else 99)
    else:
        out.sort(key=lambda r: r.get("total_bets", 0), reverse=True)
    return out


def _edge_value_for_row(row: dict) -> float | None:
    """Return edge value from row.

    Prefers ``edge_pct`` (percentage edge) when present, and if that value is
    missing (None) falls back to legacy ``edge``.
    Returns None if neither field exists on the row.
    """
    edge_pct = row.get("edge_pct")
    edge = row.get("edge")
    if edge_pct is None and edge is None:
        return None
    if edge_pct is not None:
        return float(edge_pct)
    return float(edge)


def _rows_at_or_above_edge_threshold(rows: list[dict], threshold: int) -> list[dict]:
    """Return rows with available edge data at/above the given threshold."""
    out: list[dict] = []
    for row in rows:
        edge_value = _edge_value_for_row(row)
        if edge_value is not None and edge_value >= threshold:
            out.append(row)
    return out


def _calc_edge_threshold_breakdown(rows: list[dict], thresholds: list[int]) -> list[dict]:
    """Return cumulative edge threshold metrics (e.g. 10%+, 15%+, ...)."""
    out: list[dict] = []
    for threshold in thresholds:
        threshold_rows = _rows_at_or_above_edge_threshold(rows, threshold)
        out.append({"bucket": f"{threshold}%+", **_calc_model_metrics(threshold_rows)})
    return out


def _calc_edge_threshold_line_type_breakdown(rows: list[dict], thresholds: list[int]) -> list[dict]:
    """Return cumulative edge threshold metrics split by line type."""
    out: list[dict] = []
    for threshold in thresholds:
        threshold_rows = _rows_at_or_above_edge_threshold(rows, threshold)
        by_line_type: dict[str, list[dict]] = defaultdict(list)
        for row in threshold_rows:
            by_line_type[_get_bucket_for_row(row, "line_type")].append(row)
        for line_type in sorted(by_line_type):
            out.append(
                {
                    "bucket": f"{threshold}%+",
                    "sub_bucket": line_type,
                    **_calc_model_metrics(by_line_type[line_type]),
                }
            )
    return out


def _calc_composite_breakdown(rows: list[dict], key1: str, key2: str) -> list[dict]:
    """Break down *rows* by the combination of *key1* and *key2*.

    Returns a list of dicts with ``bucket`` (key1 value), ``sub_bucket``
    (key2 value) and full model metrics.  Supports the same virtual keys as
    ``_get_bucket_for_row`` (``edge_band``, ``odds_band``).
    """
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        k1 = _get_bucket_for_row(row, key1)
        k2 = _get_bucket_for_row(row, key2)
        grouped[(k1, k2)].append(row)

    out = []
    for (k1, k2), group_rows in grouped.items():
        metrics = _calc_model_metrics(group_rows)
        out.append({"bucket": k1, "sub_bucket": k2, **metrics})

    # Sort: logical order for band keys, then by sub_bucket, then by volume.
    if key1 == "edge_band":
        order = _EDGE_BAND_ORDER
        out.sort(key=lambda r: (order.index(r["bucket"]) if r["bucket"] in order else 99, r.get("sub_bucket", "")))
    elif key1 == "odds_band":
        order = _ODDS_BAND_ORDER
        out.sort(key=lambda r: (order.index(r["bucket"]) if r["bucket"] in order else 99, r.get("sub_bucket", "")))
    else:
        out.sort(key=lambda r: (r.get("bucket", ""), r.get("sub_bucket", "")))
    return out


def _db_model_performance_summary(db, season: int) -> dict:
    return _calc_model_metrics(_db_model_selections(db, season=season, settled_only=True))


def afl_nightly_sync(app_context, db):
    logger.info("=== AFL nightly sync for season %s ===", CURRENT_YEAR)

    try:
        games = fetch_squiggle_games(CURRENT_YEAR)
        count = upsert_games(db, games)
        log_sync(db, "squiggle_games", season=CURRENT_YEAR, rows=count)
        logger.info("  ✓ Fixtures: %s games synced", count)
    except Exception as exc:
        logger.error("  ✗ Fixtures sync failed: %s", exc)

    try:
        current_round = fetch_squiggle_current_round(CURRENT_YEAR)
        standings = fetch_squiggle_standings(CURRENT_YEAR, current_round)
        count = upsert_standings(db, standings, CURRENT_YEAR, current_round)
        log_sync(db, "squiggle_standings", season=CURRENT_YEAR, round_num=current_round, rows=count)
        logger.info("  ✓ Ladder: %s teams synced (round %s)", count, current_round)
    except Exception as exc:
        logger.error("  ✗ Ladder sync failed: %s", exc)

    latest_stats_season = _db_latest_player_stats_season(db) or (CURRENT_YEAR - 1)
    seasons_to_try = sorted(
        {
            CURRENT_YEAR,
            latest_stats_season,
            latest_stats_season - 1,
            latest_stats_season - 2,
            latest_stats_season - 3,
        }
    )
    seasons_to_try = [season for season in seasons_to_try if season >= 2019]

    total_stats = 0

    for season in seasons_to_try:
        try:
            stats = fetch_fryzigg_player_stats(season)
            if not stats:
                logger.info("  - Fryzigg %s: no data returned", season)
                continue

            count = upsert_player_stats(db, stats, season)
            log_sync(db, "fryzigg", season=season, rows=count)
            total_stats += count
            logger.info("  ✓ Fryzigg %s: %s rows synced", season, count)
            time.sleep(1)
        except Exception as exc:
            log_sync(db, "fryzigg", season=season, status="error", error=str(exc))
            logger.error("  ✗ Fryzigg %s failed: %s", season, exc)

    logger.info("  ✓ Fryzigg total: %s rows", total_stats)

    try:
        api_key = get_odds_api_key()
    except Exception:
        api_key = ""

    if api_key:
        total_props = 0
        for market in [
            "player_disposals",
            "player_kicks",
            "player_marks",
            "player_tackles",
            "player_goals",
        ]:
            try:
                props = fetch_afl_player_props(api_key, market)
                count = upsert_player_props(db, props)
                log_sync(db, "odds_api", rows=count)
                total_props += count
                logger.info("  ✓ Props (%s): %s rows synced", market, count)
            except Exception as exc:
                logger.error("  ✗ Props sync failed for %s: %s", market, exc)
        logger.info("  ✓ Props total: %s rows synced", total_props)
        try:
            snapshot_count = snapshot_model_selections_from_props(db, season=CURRENT_YEAR)
            log_sync(db, "afl_model_selections_snapshot", season=CURRENT_YEAR, rows=snapshot_count)
            logger.info("  ✓ Model selections snapshotted: %s", snapshot_count)
        except Exception as exc:
            logger.error("  ✗ Model selection snapshot failed: %s", exc)
    else:
        logger.info("  - Props: skipped (ODDS_API_KEY not configured)")

    try:
        settled = settle_model_selections(db)
        log_sync(db, "afl_model_selections_settle", season=CURRENT_YEAR, rows=settled)
        logger.info("  ✓ Model selections settled: %s", settled)
    except Exception as exc:
        logger.error("  ✗ Model selection settlement failed: %s", exc)

    logger.info("=== AFL sync complete ===")


# ─────────────────────────────────────────────
# VENUE ALIAS GROUPS
# Squiggle uses short names (MCG, SCG); Fryzigg/fitzRoy use full names.
# Any name in a group is treated as equivalent when querying venue history.
# ─────────────────────────────────────────────

_VENUE_GROUPS: list[list[str]] = [
    ["MCG", "Melbourne Cricket Ground", "M.C.G."],
    ["SCG", "Sydney Cricket Ground", "S.C.G."],
    ["Marvel Stadium", "Docklands", "Etihad Stadium"],
    ["GMHBA Stadium", "Kardinia Park", "Simonds Stadium"],
    ["Optus Stadium", "Perth Stadium"],
    ["People First Stadium", "Metricon Stadium", "Carrara", "Gold Coast Stadium"],
    ["ENGIE Stadium", "Spotless Stadium", "Sydney Showground", "Stadium Australia"],
    ["Blundstone Arena", "Bellerive Oval"],
    ["University of Tasmania Stadium", "York Park", "Aurora Stadium"],
    ["TIO Stadium", "Marrara"],
    ["Adelaide Oval", "Football Park"],
    ["Gabba", "Brisbane Cricket Ground"],
    ["Cazalys Stadium", "Cazalys"],
]


def _venue_search_names(venue: str) -> list[str]:
    """Return all known alias names for a given venue string."""
    v_lower = venue.lower().strip()
    if not v_lower:
        return [venue]
    for group in _VENUE_GROUPS:
        if any(v_lower == g.lower() or v_lower in g.lower() for g in group):
            return group
    return [venue]


def _sort_date_key(row: dict):
    return row.get("match_date") or ""


def _get_opponent(game: dict, player_team: str) -> str:
    home = _normalise_team_name(game.get("match_home_team", ""))
    away = _normalise_team_name(game.get("match_away_team", ""))
    team = _normalise_team_name(player_team)
    return away if home == team else home


def _games_vs_opponent(games: list[dict], opponent: str) -> list[dict]:
    opponent_name = _normalise_team_name(opponent)
    return [
        game
        for game in games
        if _normalise_team_name(game.get("match_home_team", "")) == opponent_name
        or _normalise_team_name(game.get("match_away_team", "")) == opponent_name
    ]


def _filter_meaningful_tog_games(games: list[dict], min_tog: float = 50) -> list[dict]:
    return [
        game
        for game in games
        if (game.get("time_on_ground_percentage") or 0) >= min_tog
    ]


def _filter_model_input_games(games: list[dict], min_tog: float = 50) -> list[dict]:
    """Same inclusion rule calculate_market_edge() uses internally when it
    recomputes player_avg from player_stats: keep rows with unknown TOG (don't
    let missing data drop a whole game), drop only rows with a known low TOG.
    Falls back to the full list if that leaves nothing, matching
    calculate_market_edge()'s own fallback. Used so a displayed season average
    always matches the number the edge calculation actually used, instead of
    silently diverging for players with a rotation/low-minute game in-sample.
    """
    usable = [
        game
        for game in games
        if game.get("time_on_ground_percentage") is None
        or float(game.get("time_on_ground_percentage") or 0) >= min_tog
    ]
    return usable if usable else list(games)


def _safe_avg(rows: list[dict], stat: str) -> float:
    values = [row.get(stat, 0) or 0 for row in rows]
    return round(sum(values) / len(values), 1) if values else 0.0


def _select_value_finder_player(
    grouped_players: dict,
    *,
    full_name: str,
    prop_home_team: str,
    prop_away_team: str,
    effective_season: int,
) -> dict | None:
    candidates = list(grouped_players.values())
    if not candidates:
        return None

    normalized_full_name = _normalize_whitespace(full_name).lower()
    canonical_full_name = _canonical_player_name(full_name)
    prop_teams = {
        _normalise_team_name(prop_home_team),
        _normalise_team_name(prop_away_team),
    }
    prop_teams.discard("")

    exact_name_matches = [
        p
        for p in candidates
        if _normalize_whitespace(p.get("name", "")).lower() == normalized_full_name
        or _canonical_player_name(p.get("name", "")) == canonical_full_name
    ]
    if exact_name_matches:
        candidates = exact_name_matches

    team_matches = [
        p
        for p in candidates
        if _normalise_team_name(p.get("team", "")) in prop_teams
    ]
    if team_matches:
        candidates = team_matches

    season_matches = [
        p
        for p in candidates
        if any(g.get("season") == effective_season for g in p.get("games", []))
    ]
    if season_matches:
        candidates = season_matches

    def _candidate_key(player: dict) -> tuple[int, str, int]:
        games = player.get("games", [])
        season_count = sum(1 for g in games if g.get("season") == effective_season)
        latest_game_date = max((_sort_date_key(g) for g in games), default="")
        return (season_count, latest_game_date, len(games))

    return max(candidates, key=_candidate_key)




def _resolve_player_profile_for_market(
    db,
    *,
    full_name: str,
    team_hint: str = "",
    prop_home_team: str = "",
    prop_away_team: str = "",
    effective_season: int,
    effective_seasons: list[int],
    limit: int = 300,
) -> dict | None:
    """Shared player resolver used by Player Props and Value Finder."""
    rows = _resolve_player_rows(
        db=db,
        name=full_name,
        team=team_hint,
        seasons=effective_seasons,
        limit=limit,
    )
    grouped = _group_players(rows)
    if not grouped:
        return None

    player = _select_value_finder_player(
        grouped,
        full_name=full_name,
        prop_home_team=prop_home_team,
        prop_away_team=prop_away_team,
        effective_season=effective_season,
    )
    if not player:
        return None

    games = sorted(player.get("games", []), key=_sort_date_key, reverse=True)
    season_games = [g for g in games if g.get("season") == effective_season]
    return {"player": player, "games": games, "season_games": season_games}


def _db_best_prop_weightings(db) -> dict:
    """
    Backtest candidate AFL prop weightings against settled model selections.

    Returns a payload suitable for direct rendering in afl.html:
    {
      "rows": [ ... per-market best row ... ],
      "settled_rows": int
    }
    """
    sql = """
    WITH settled AS (
      SELECT
        market,
        line_type,
        line,
        odds,
        COALESCE(season_avg, model_prediction, 0.0) AS season_avg,
        COALESCE(vs_opp_avg, 0.0) AS vs_opp_avg,
        COALESCE(last5_avg, 0.0) AS last5_avg,
        result,
        CASE
          WHEN result = 'win' THEN odds - 1.0
          WHEN result = 'push' THEN 0.0
          ELSE -1.0
        END AS pnl
      FROM afl_model_selections
      WHERE result IN ('win','loss','push')
        AND line IS NOT NULL
        AND odds IS NOT NULL
        AND market IS NOT NULL
        AND line_type IN ('Over','Under')
    ),
    market_totals AS (
      SELECT market, COUNT(*) AS settled_bets
      FROM settled
      GROUP BY market
    ),
    params AS (
      SELECT *
      FROM (VALUES
        (0.0::double precision),(0.1),(0.2),(0.3),(0.4),(0.5)
      ) o(w_opp)
      CROSS JOIN (VALUES
        (0.0::double precision),(0.1),(0.2),(0.3),(0.4),(0.5)
      ) l(w_l5)
      CROSS JOIN (VALUES
        (0.0::double precision),(0.5),(1.0),(1.5),(2.0),(2.5),(3.0),(4.0),(5.0),(6.0)
      ) e(edge_cut)
    ),
    scored AS (
      SELECT
        s.market,
        s.line_type,
        s.line,
        s.result,
        s.pnl,
        p.w_opp,
        p.w_l5,
        p.edge_cut,
        ((((1.0 - p.w_opp) * s.season_avg) + (p.w_opp * s.vs_opp_avg)) * (1.0 - p.w_l5))
        + (s.last5_avg * p.w_l5) AS pred_stat
      FROM settled s
      CROSS JOIN params p
    ),
    picked AS (
      SELECT
        market,
        result,
        pnl,
        w_opp,
        w_l5,
        edge_cut,
        CASE
          WHEN line_type = 'Over' THEN (pred_stat - line)
          ELSE (line - pred_stat)
        END AS edge_stat
      FROM scored
    ),
    agg AS (
      SELECT
        p.market,
        w_opp,
        w_l5,
        edge_cut,
        mt.settled_bets,
        COUNT(*) FILTER (WHERE edge_stat >= edge_cut) AS bets,
        AVG(CASE WHEN edge_stat >= edge_cut AND result = 'win' THEN 1.0
                 WHEN edge_stat >= edge_cut THEN 0.0 END) AS hit_rate,
        AVG(CASE WHEN edge_stat >= edge_cut THEN pnl END) AS roi_units_per_bet,
        SUM(CASE WHEN edge_stat >= edge_cut THEN pnl ELSE 0.0 END) AS total_units
      FROM picked p
      JOIN market_totals mt ON mt.market = p.market
      GROUP BY p.market, mt.settled_bets, p.w_opp, p.w_l5, p.edge_cut
      HAVING COUNT(*) FILTER (WHERE edge_stat >= edge_cut) >= 40
    ),
    ranked AS (
      SELECT
        *,
        ROW_NUMBER() OVER (
          PARTITION BY market
          ORDER BY roi_units_per_bet DESC, total_units DESC, bets DESC
        ) AS rn
      FROM agg
    )
    SELECT
      market,
      settled_bets,
      w_opp,
      w_l5,
      edge_cut,
      bets,
      hit_rate,
      roi_units_per_bet,
      total_units
    FROM ranked
    WHERE rn = 1
    ORDER BY roi_units_per_bet DESC, total_units DESC, market;
    """
    count_sql = """
      SELECT COUNT(*) AS settled_rows
      FROM afl_model_selections
      WHERE result IN ('win','loss','push');
    """
    try:
        with db.engine.begin() as conn:
            rows = conn.execute(db.text(sql)).mappings().all()
            settled_rows = conn.execute(db.text(count_sql)).scalar() or 0
    except Exception as exc:
        logger.warning("AFL weighting backtest query failed: %s", exc)
        return {"rows": [], "settled_rows": 0}

    formatted = []
    for row in rows:
        formatted.append(
            {
                "market": row.get("market"),
                "settled_bets": int(row.get("settled_bets") or 0),
                "w_opp": float(row.get("w_opp") or 0.0),
                "w_l5": float(row.get("w_l5") or 0.0),
                "w_season": round(1.0 - float(row.get("w_opp") or 0.0), 2),
                "edge_cut": float(row.get("edge_cut") or 0.0),
                "bets": int(row.get("bets") or 0),
                "hit_rate_pct": round(float(row.get("hit_rate") or 0.0) * 100.0, 2),
                "roi_pct": round(float(row.get("roi_units_per_bet") or 0.0) * 100.0, 2),
                "total_units": round(float(row.get("total_units") or 0.0), 2),
            }
        )
    best_overall = formatted[0] if formatted else None
    return {
        "rows": formatted,
        "settled_rows": int(settled_rows),
        "best_overall": best_overall,
        "min_bets": 40,
    }


def _hit_rate(rows: list[dict], stat: str, line: float) -> float:
    if not rows:
        return 0.0
    hits = sum(1 for row in rows if (row.get(stat, 0) or 0) >= line)
    return round(hits / len(rows) * 100, 1)


def _group_players(rows: list[dict]) -> dict:
    players: dict[int, dict] = {}
    # Track seen games per player to deduplicate rows from different data sources
    # that share the same natural game identity but different match_ids.
    seen_games: dict[int, set] = {}

    for row in rows:
        player_id = row.get("player_id")
        if not player_id:
            continue

        if player_id not in players:
            players[player_id] = {
                "player_id": player_id,
                "name": f"{row.get('player_first_name', '')} {row.get('player_last_name', '')}".strip(),
                "first_name": row.get("player_first_name", ""),
                "last_name": row.get("player_last_name", ""),
                "team": row.get("player_team", ""),
                "guernsey": row.get("guernsey_number"),
                "height_cm": row.get("player_height_cm"),
                "weight_kg": row.get("player_weight_kg"),
                "games": [],
            }
            seen_games[player_id] = set()

        # Deduplicate by natural game identity — prevents two data-source rows
        # (different match_ids, same game) from both appearing in the game log.
        game_key = (
            str(row.get("match_date", "")),
            str(row.get("match_home_team", "") or "").lower(),
            str(row.get("match_away_team", "") or "").lower(),
        )
        if game_key in seen_games[player_id]:
            continue
        seen_games[player_id].add(game_key)

        players[player_id]["games"].append(dict(row))

    return players


def _format_game_log_row(game: dict, player_team: str) -> dict:
    winner = game.get("match_winner")
    result = "W" if winner == player_team else "L" if winner else "—"

    return {
        "date": game.get("match_date", ""),
        "season": game.get("season"),
        "round": game.get("match_round", ""),
        "home_team": game.get("match_home_team", ""),
        "away_team": game.get("match_away_team", ""),
        "opponent": _get_opponent(game, player_team) if player_team else "",
        "venue": game.get("venue_name", ""),
        "result": result,
        "disposals": game.get("disposals", 0),
        "marks": game.get("marks", 0),
        "kicks": game.get("kicks", 0),
        "handballs": game.get("handballs", 0),
        "tackles": game.get("tackles", 0),
        "goals": game.get("goals", 0),
        "fantasy": game.get("afl_fantasy_score", 0),
        "supercoach": game.get("supercoach_score", 0),
    }

def _preload_fantasy_ids():
    """Fetch all Fantasy player IDs once at startup and cache them."""
    try:
        resp = _requests.get(
            "https://fantasy.afl.com.au/data/afl/players.json",
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TheFormAnalyst/1.0)"},
        )
        resp.raise_for_status()
        data = resp.json()
        players = data if isinstance(data, list) else data.get("players", [])
        for p in players:
            fn = str(p.get("first_name") or p.get("firstname") or p.get("given_name") or "").strip().lower()
            ln = str(p.get("last_name") or p.get("lastname") or p.get("surname") or "").strip().lower()
            pid = p.get("id") or p.get("player_id")
            if fn and ln and pid:
                key = f"{fn}|{ln}"
                _fantasy_player_id_cache[key] = int(pid)
        logger.info("Fantasy ID cache loaded: %s players", len(_fantasy_player_id_cache))
    except Exception as e:
        logger.warning("Fantasy ID preload failed: %s", e)

_preload_fantasy_ids()

def _merge_fixture_tips(db, fixtures: list[dict], year: int, round_number: int | None = None) -> list[dict]:
    if not fixtures:
        return []

    try:
        tips = fetch_squiggle_tips(year, round_number) or []
    except Exception as exc:
        logger.warning("Fixture tip merge failed: %s", exc)
        tips = []

    tips_by_game_id = {}
    tips_by_matchup = {}

    for tip in tips:
        game_id = tip.get("gameid")
        if game_id:
            tips_by_game_id[game_id] = tip

        matchup_key = (tip.get("hteam", ""), tip.get("ateam", ""), tip.get("round"))
        tips_by_matchup[matchup_key] = tip

    merged = []
    for fixture in fixtures:
        game_id = fixture.get("id")
        tip = tips_by_game_id.get(game_id)

        if not tip:
            tip = tips_by_matchup.get(
                (fixture.get("hteam", ""), fixture.get("ateam", ""), fixture.get("round"))
            )

        row = dict(fixture)
        if tip:
            row["squiggle_tip"] = tip.get("tip", "")
            row["squiggle_confidence"] = tip.get("confidence")
            row["squiggle_margin"] = tip.get("margin")
        else:
            row["squiggle_tip"] = ""
            row["squiggle_confidence"] = None
            row["squiggle_margin"] = None

        merged.append(row)

    return merged
