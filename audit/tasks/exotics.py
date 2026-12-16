"""Would exotics on our picks have paid? Every resulted race from 2 Dec 2026 (Dec 2026).

The sums live in exotics_report.py, which the ML Data and Data pages also
show. This prints the same numbers to the logs: one table per ranking (ML,
analyzer, SP favourites) and the $10 flexi Quaddie tracker on the top 4 ML
picks in each leg.
"""
import exotics_report as er
from audit.run_audit import emit

FIRST = "date '2026-12-02'"


def run(ctx):
    cols, rows = ctx.rows(er.RUNNERS_SQL.replace(':first', FIRST))
    runner_rows = [dict(zip(cols, r)) for r in rows]
    _, dividend_rows = ctx.rows(er.DIVIDENDS_SQL.replace(':first', FIRST))
    races, divs = er.build(runner_rows, dividend_rows)
    emit('exotics', f'#races with dividends {len(races)}')
    for name, field in (('ML', 'ml'), ('analyzer', 'score'), ('SP_favourites', 'sp')):
        rep = er.report(races, divs, field)
        ctx.table(f'exotics_{name}',
                  ['bet', 'races', 'hits', 'hit%', 'outlay', 'return', 'profit', 'ROI', 'biggest', 'profit without biggest'],
                  [[b['bet'], b['races'], b['hits'], b['hit_pct'], b['outlay'], b['return'], b['profit'], b['roi'],
                    b['biggest'], b['profit_without_biggest']] for b in rep['bets']])
        for bet, t in rep['quaddie']['totals'].items():
            emit(f'quaddie_{name}_top4_10dollar', f"#{bet}: {t}")
