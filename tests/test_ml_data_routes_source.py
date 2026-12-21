from pathlib import Path

APP_SOURCE = Path('app.py').read_text()

ML_DATA_ROUTES = [
    'api_jurisdiction_strength',
    'api_state_performance',
    'api_score_analysis',
    'api_external_factors',
    'api_probability_calibration',
    'api_price_analysis',
    'api_pnl_over_time',
    'api_sole_leader_analysis',
    'api_field_size',
    'api_days_since_run',
    'api_market_divergence',
    'api_monthly_performance',
    'api_pfai_analysis',
    'api_combination_analysis',
    'api_betting_filters',
    'api_race_tempo_analysis',
]


def _function_source(name: str) -> str:
    start = APP_SOURCE.index(f'def {name}(')
    next_route = APP_SOURCE.find('\n@app.route(', start + 1)
    return APP_SOURCE[start:] if next_route == -1 else APP_SOURCE[start:next_route]


def test_ml_data_api_routes_honor_source_ml():
    for route_name in ML_DATA_ROUTES:
        source = _function_source(route_name)
        assert "request.args.get('source', '') == 'ml'" in source, route_name
        assert (
            '_filter_ml_predictions(' in source
            or '_join_ml_predictions_for_race_ids(' in source
            or 'Prediction.ml_score.isnot(None)' in source
        ), route_name


def test_ml_data_page_always_requests_ml_source():
    template = Path('templates/ml_data.html').read_text()
    assert "source: 'ml'" in template


def test_ml_performance_stats_accepts_filters_and_limits():
    stats_source = _function_source('calculate_ml_performance_stats')
    helper_source = _function_source('_build_ml_performance_race_results')
    assert 'track_filter=""' in stats_source
    assert 'limit_param="all"' in stats_source
    assert 'LOWER(m.meeting_name) LIKE :track_filter' in helper_source
    assert 'race_results = race_results[:limit]' in stats_source


def test_ml_specific_analytics_use_ml_score_for_ranking():
    # Component analysis is built nightly by backtest.py; the route serves
    # the ML-ranked copy (payload['ml_source']) when source=ml.
    component_source = _function_source('api_component_analysis')
    assert "request.args.get('source', '') == 'ml'" in component_source
    assert "payload.get('ml_source')" in component_source
    backtest_source = Path('backtest.py').read_text()
    assert 'ranking_score = ml_scores[int(row.horse_id)]' in backtest_source
    assert "component_analysis_payload['ml_source'] = run_full_component_analysis(" in backtest_source

    price_source = _function_source('api_price_analysis')
    assert 'Prediction.ml_score if use_ml else Prediction.score' in price_source
    assert "x['prediction'].ml_score" in price_source


def test_ml_performance_stats_have_no_meeting_date_cutoff():
    """ML Data counts every ML prediction ever made, not just recent meetings."""
    source = Path('app.py').read_text()
    assert "ML_PERFORMANCE_MEETING_NAME_CUTOFF" not in source
    assert "_ml_performance_meeting_name_sql" not in source
    assert "_filter_verified_ml_performance_meetings" not in source
    assert "LEFT(m.meeting_name, 6) >=" not in _function_source('_build_ml_performance_race_results')


def test_ml_data_page_passes_filters_to_overview_stats():
    source = _function_source('ml_data_analytics')
    assert 'calculate_ml_performance_stats(' in source
    assert 'track_filter=track_filter' in source
    assert 'date_from=date_from' in source
    assert 'date_to=date_to' in source
    assert 'limit_param=limit_param' in source


def test_best_bets_records_routes_not_favourite_badges():
    # The rules run in live_best_bet_picks, shared with bet_alerts.py.
    assert 'live_best_bet_picks(' in _function_source('best_bets')
    assert 'for (meeting, race, _track, _date), (race_info, odds) in zip(open_races, odds_by_race):' in _function_source('best_bets')
    source = _function_source('live_best_bet_picks')

    # The favourite badges are no longer captured; the Best Bets rules' routes are,
    # and only for races still to run (started races are shown, never recorded).
    assert 'horse.prediction.ladbrokes_signal_mask =' not in source
    assert 'best_bet_rules.rules_for(' in source
    # The race's stored picks are set to exactly the picks found (drifters come off).
    assert 'set_race_best_bet_routes(race, picks)' in source
    # The 9 Dec 2026 ML top pick trials are listed and recorded for favourites and non-favourites.
    assert 'best_bet_rules.ml_pick_rules_for(sig, False, price)' in source
    assert 'best_bet_rules.ml_pick_rules_for(sig, True, price)' in source
    # Super Bet and 3yo colt badges, and the page lists only Super Bets and
    # 3yo colt picks (what Telegram sends).
    source = _function_source('best_bets')
    assert "'super': best_bet_rules.is_super_bet([rule.key for rule in rules])" in source
    assert "'colt': best_bet_rules.is_colt_pick([rule.key for rule in rules])" in source
    assert "best_bets = [b for b in best_bets if b['super'] or b['colt']]" in source
    template = Path('templates/best_bets.html').read_text()
    assert 'bet.super' in template and 'bet.colt' in template and 'bet.reason' in template
    assert 'id="superOnly"' not in template and 'id="ruleToggles"' not in template
    # Every graph line has a button, even before its first settled bet, so the
    # 3yo colt lines are on the graph from day one.
    assert '{% set chart_series = record_chart.series %}' in template
    assert 's.history.length);' not in template



def test_ml_signal_agreement_dashboard_includes_average_winner_price():
    route_source = _function_source('api_ml_signal_agreement')
    template = Path('templates/ml_data.html').read_text()
    assert 'avg_winner_sp' in route_source
    assert 'latest_result_at' in route_source
    assert 'filters_applied' in route_source
    assert 'meeting_name_cutoff' in route_source
    assert "limit_param = request.args.get('limit', 'all')" in route_source
    assert 'eligible_races AS' in route_source
    assert 'Analyzer + PFAI + ML Agreement Results' in template
    assert 'loadMlSignalAgreement' in template
    assert 'Avg Price of Winners' in template
    assert 'Active agreement-result filters' in template


def test_ml_signal_agreement_reloads_on_every_expand():
    template = Path('templates/ml_data.html').read_text()
    assert "mlSignalAgreement.addEventListener('show.bs.collapse', function() { loadMlSignalAgreement(); })" in template
    assert "params.delete('limit')" not in template
    assert 'race-count window' in template
    assert "params.set('_', Date.now().toString())" in template
    assert "Latest included result" in template


def test_ml_signal_agreement_uses_result_status_not_stale_horse_scratch_flag():
    route_source = _function_source('api_ml_signal_agreement')
    where_start = route_source.index('WHERE res.finish_position IS NOT NULL')
    cte_end = route_source.index('), agreed_picks AS', where_start)
    race_picks_where = route_source[where_start:cte_end]

    assert 'res.finish_position > 0' in race_picks_where
    assert 'res.sp IS NOT NULL' in race_picks_where
    assert 'COALESCE(h.is_scratched, FALSE) = FALSE' not in race_picks_where
    assert 'horses.is_scratched' in route_source


def test_ml_signal_agreement_includes_maiden_split():
    route_source = _function_source('api_ml_signal_agreement')
    template = Path('templates/ml_data.html').read_text()
    assert "'maiden_split'" in route_source
    assert 'without_maiden' in route_source
    assert 'maiden_only' in route_source
    assert 'renderMlMaidenSplit' in template
    assert 'WITHOUT maiden races' in template
    assert 'Maiden races ONLY' in template
