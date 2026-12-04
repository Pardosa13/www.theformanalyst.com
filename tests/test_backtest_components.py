import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import backtest  # noqa: E402


def test_shift_points_moves_bonus_and_penalty_the_right_way():
    assert backtest._shift_points(10.0, up=True, step=0.3) == 13.0
    assert backtest._shift_points(10.0, up=False, step=0.5) == 5.0
    # A penalty on runners that win money shrinks; on losers it grows.
    assert backtest._shift_points(-15.0, up=True, step=0.3) == -10.5
    assert backtest._shift_points(-15.0, up=False, step=0.5) == -22.5


def test_component_roi_counts_profit_not_full_return():
    import pandas as pd
    # Two races, the same component on both top picks: one wins at $3, one loses.
    df = pd.DataFrame({
        'race_id': [1, 1, 2, 2],
        'analyzer_score': [90, 10, 90, 10],
        'finish_position': [1, 2, 3, 1],
        'sp': [3.0, 5.0, 4.0, 2.0],
        'analyzer_notes': ['+20.0 : LEADER in Sprint\n', '', '+20.0 : LEADER in Sprint\n', ''],
    })
    df = pd.concat([df] * 25, ignore_index=True)
    df['race_id'] = [i // 2 for i in range(len(df))]
    results, baseline_roi, *_ = backtest.run_component_analysis(df)
    row = next(r for r in results if 'LEADER' in r['component_name'])
    # 50 bets, 25 winners at $3: profit 25*2 - 25 = +25 units = +50%.
    assert row['roi'] == 50.0
    assert row['roi'] == round(baseline_roi, 1)
