"""Runners for every resulted race from 2 Dec 2026, for the exotics check (Dec 2026).

Prints one line per race: date, track, race number, then every runner as
tab:finish:sp:ml:score. The exotics breakdown (ML and analyzer picks against
Quinella, Exacta, Trifecta, First Four and Quaddie dividends) is worked out
from these lines and the saved Ladbrokes dividends.

ml is only filled when the ML score was saved before the jump
(ml_scored_at < start), so it is what was known at the time. Scratched
runners are left out. Also prints how many dividend rows are saved, by source.
"""
from audit.run_audit import emit

SQL = """
select r.id race_id, coalesce(m.date::text, '') as race_day, coalesce(m.track, m.puntingform_id, m.meeting_name) track,
       r.race_number, r.start_time_utc,
       h.csv_data->>'horse number' tab, res.finish_position fin, res.sp,
       case when p.ml_scored_at is not null and r.start_time_utc is not null
                 and p.ml_scored_at < r.start_time_utc then p.ml_win_probability end ml,
       p.score
from races r
join meetings m on m.id = r.meeting_id
join horses h on h.race_id = r.id
join results res on res.horse_id = h.id
left join lateral (select * from predictions pp where pp.horse_id = h.id order by pp.id desc limit 1) p on true
where m.date >= date '2026-12-02'
  and res.finish_position > 0
  and not coalesce(h.is_scratched, false)
order by r.id, h.id
"""


def run(ctx):
    ctx.q('dividends_saved', "select source, count(distinct race_id) races, count(*) rows "
                             "from race_dividends group by source")
    cols, rows = ctx.rows(SQL)
    races = {}
    for row in rows:
        rec = dict(zip(cols, row))
        races.setdefault(rec['race_id'], {'head': rec, 'runners': []})['runners'].append(rec)
    emit('exotics', f'#races {len(races)}')
    for race_id, race in races.items():
        h = race['head']
        parts = []
        for r in race['runners']:
            ml = '' if r['ml'] is None else f"{r['ml']:.4f}"
            sp = '' if r['sp'] is None else f"{r['sp']:g}"
            score = '' if r['score'] is None else f"{r['score']:.1f}"
            parts.append(f"{r['tab'] or ''}:{r['fin']}:{sp}:{ml}:{score}")
        start = h['start_time_utc'].strftime('%Y-%m-%dT%H:%M') if h['start_time_utc'] else ''
        emit('exotics', f"{race_id}|{h['race_day']}|{h['track']}|{h['race_number']}|{start}|{' '.join(parts)}")
