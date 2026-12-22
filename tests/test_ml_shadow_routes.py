from pathlib import Path


def test_unsettled_meetings_query_does_not_require_ml_scores():
    source = Path("ml_shadow_routes.py").read_text()
    start = source.index("def _unsettled_puntingform_meetings_sql")
    end = source.index("def register_ml_shadow_routes", start)
    helper_source = source[start:end].lower()

    assert "left join results" in helper_source
    assert "r.id is null" in helper_source
    assert "m.puntingform_id is not null" in helper_source
    assert "predictions" not in helper_source
    assert "ml_score" not in helper_source


def test_bulk_ml_score_route_reuses_single_meeting_scorer_without_settlement():
    source = Path("ml_shadow_routes.py").read_text()
    start = source.index("def ml_shadow_score_visible")
    end = source.index("@app.route('/api/ml-shadow/results", start)
    route_source = source[start:end]

    assert "_visible_ml_shadow_meetings_query().all()" in route_source
    assert "_ml_scored_meeting_ids(db)" in route_source
    assert "_score_meeting_ml(db, meeting.id)" in route_source
    assert "_settle_meeting_results" not in route_source
    assert "Result(" not in route_source
    assert "results_created" not in route_source
    assert "Checked {checked} meetings. Generated ML scores for {generated} meetings. Skipped {skipped} already scored." in route_source


def test_ml_shadow_bulk_button_calls_score_visible_not_settle_all():
    source = Path("templates/ml_shadow.html").read_text()
    assert "onclick=\"scoreVisibleMeetings()\"" in source
    assert "fetch('/api/ml-shadow/score-visible', { method: 'POST' })" in source
    assert "location.reload()" in source

    start = source.index("async function scoreVisibleMeetings")
    end = source.index("async function loadMeeting", start)
    function_source = source[start:end]
    assert "/api/ml-shadow/settle-all" not in function_source


def test_ml_shadow_global_stats_has_no_meeting_date_cutoff():
    source = Path('ml_shadow_routes.py').read_text()
    assert "ML_PERFORMANCE_MEETING_NAME_CUTOFF" not in source
    assert "_ml_performance_meeting_name_sql" not in source
    assert "LEFT(m.meeting_name, 6) >=" not in source


def test_meeting_scorer_reports_no_picks_instead_of_failing_without_a_champion():
    """With no active champion, live scoring raises NoActiveChampionError
    rather than scoring races from an unvalidated on-disk artifact. The shadow
    scorer must turn that into an ordinary "no picks" result: it is the same
    expected answer for every meeting on the card, so it should read as a
    deliberate state, not as a page of red per-meeting failures."""
    source = Path("ml_shadow_routes.py").read_text()
    start = source.index("def _score_meeting_ml")
    end = source.index("def _visible_ml_shadow_meetings_query", start)
    scorer_source = source[start:end]

    # Asserted on the imported names rather than one exact import line: the
    # scorer also imports the value-edge/Kelly helpers, so the import spans
    # several lines and its formatting is not what this test is about.
    assert "from ml_predict import" in scorer_source
    assert "NoActiveChampionError" in scorer_source
    assert "predict_meeting" in scorer_source
    assert "except NoActiveChampionError:" in scorer_source
    assert "'no_active_champion': True" in scorer_source
    assert "NO_ACTIVE_CHAMPION_REASON" in scorer_source

    bulk_start = source.index("def ml_shadow_score_visible")
    bulk_end = source.index("@app.route('/api/ml-shadow/results", bulk_start)
    assert "'no_picks' if score_result.get('no_active_champion') else 'error'" in source[bulk_start:bulk_end]


def test_startup_does_not_alter_predictions_when_the_column_is_there():
    """A no-op ALTER still queues behind long jobs, and blocks every page that reads the table."""
    from flask import Flask
    from sqlalchemy import create_engine, event, text
    from types import SimpleNamespace
    import ml_shadow_routes

    for columns, alters in (('id INTEGER, ml_score FLOAT', 0), ('id INTEGER', 1)):
        engine = create_engine('sqlite:///:memory:')
        with engine.begin() as conn:
            conn.execute(text(f'CREATE TABLE predictions ({columns})'))
        seen = []
        event.listen(engine, 'before_cursor_execute', lambda c, cur, sql, *a: seen.append(sql))
        ml_shadow_routes.register_ml_shadow_routes(Flask('x'), SimpleNamespace(engine=engine))
        assert sum('ALTER TABLE' in sql for sql in seen) == alters
