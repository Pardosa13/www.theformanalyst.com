"""An old 'please review this stand-in model' alert closes once another model takes over."""
from sqlalchemy import create_engine, text

from scoring_integrity import close_replaced_model_alerts


def _db(champion_id, promoted_at):
    engine = create_engine('sqlite://')
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE ml_pipeline_alerts (id INTEGER, alert_key TEXT, message TEXT, '
                          'updated_at TEXT, resolved_at TEXT)'))
        conn.execute(text('CREATE TABLE backtest_best_model (id INTEGER, is_active BOOLEAN, promoted_at TEXT)'))
        conn.execute(text("INSERT INTO ml_pipeline_alerts VALUES "
                          "(1, 'fallback_champion_promotion', 'so model 79 (Champion Score 1.0)', '2026-08-10', NULL), "
                          "(2, 'strike_rate_match_rate_regression', 'other', '2026-08-10', NULL)"))
        conn.execute(text('INSERT INTO backtest_best_model VALUES (:i, TRUE, :p)'), {'i': champion_id, 'p': promoted_at})
    return engine


def _open(engine):
    with engine.begin() as conn:
        closed = [a['id'] for a in close_replaced_model_alerts(conn)]
        return closed, [r[0] for r in conn.execute(text(
            'SELECT id FROM ml_pipeline_alerts WHERE resolved_at IS NULL ORDER BY id'))]


def test_closes_only_the_stand_in_alert_once_replaced():
    engine = _db(216, '2026-10-28')
    assert _open(engine) == ([1], [2])
    assert _open(engine) == ([], [2])


def test_stays_open_while_the_stand_in_is_in_use():
    assert _open(_db(79, '2026-08-09')) == ([], [1, 2])
    assert _open(_db(79, '2026-10-28')) == ([], [1, 2])     # the same model promoted again


def test_no_tables_is_fine():
    with create_engine('sqlite://').begin() as conn:
        assert close_replaced_model_alerts(conn) == []
