"""Does a "perfect podium" record (placed in every start at the distance,
track, track+distance or today's going) make money? (Dec 2026)

15 of the 25 pattern-finder near misses on 3 Dec 2026 included one. Those
near misses mostly back the same horses, so this checks the idea itself on
every past race: each record type alone, by how many runs make up the
record, by price, and by quarter, at SP and at BSP after 8%.

Leak check: the record must be the one known before the race. If it already
held today's run, every perfect-podium horse would have placed today. The
placed % column shows whether that is happening.

Records come straight from the saved form file (Horse.csv_data,
"runs:wins-seconds-thirds"), the same fields analyzer.js reads.
"""
import json

import numpy as np
import pandas as pd

from audit.run_audit import emit

SQL = """
with ran as (
  select distinct on (h.race_id, lower(trim(h.horse_name)))
         h.id horse_id, h.race_id, h.csv_data, r.finish_position fin, r.sp, r.bsp
  from horses h join results r on r.horse_id = h.id
  where r.finish_position > 0
  order by h.race_id, lower(trim(h.horse_name)), h.is_scratched, h.id desc)
select ran.*, rc.track_condition, m.date meeting_date
from ran join races rc on rc.id = ran.race_id join meetings m on m.id = rc.meeting_id
where not rc.results_incomplete
"""
TYPES = {"distance": "horse record distance", "track": "horse record track",
         "track+distance": "horse record track distance"}
GOINGS = ("firm", "good", "soft", "heavy", "synthetic")


def _record(v):
    """(runs, podiums) from 'runs:w-s-t', or None."""
    try:
        parts = [int(float(x.strip())) for x in str(v).replace(":", "-").split("-")]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4 or parts[0] <= 0:
        return None
    return parts[0], sum(parts[1:])


def _load(v):
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v) if v else {}
    except (TypeError, ValueError):
        return {}


def _stats(g):
    won = (g.fin == 1).to_numpy()
    sp = g.sp.to_numpy(dtype=float)
    ok = np.isfinite(sp) & (sp > 1)
    bsp = g.bsp.to_numpy(dtype=float)
    hb = np.isfinite(bsp) & (bsp > 1)
    n = int(ok.sum())
    return (n, int(won[ok].sum()),
            round(100 * won[ok].mean(), 1) if n else None,
            round(100 * (g.fin <= 3).to_numpy()[ok].mean(), 1) if n else None,
            round(100 * np.where(won[ok], sp[ok] - 1, -1).mean(), 1) if n else None,
            int(hb.sum()),
            round(100 * np.where(won[hb], (bsp[hb] - 1) * 0.92, -1).mean(), 1) if hb.any() else None)


COLS = ["group", "bets", "wins", "win_pct", "placed_pct", "roi_sp_pct", "bsp_bets", "roi_bsp_pct"]


def run(ctx):
    d = ctx.df(SQL)
    cd = d.pop("csv_data").map(_load)
    d["date"] = pd.to_datetime(d.meeting_date)
    d["sp"] = pd.to_numeric(d.sp, errors="coerce")
    d["bsp"] = pd.to_numeric(d.bsp, errors="coerce")
    going = d.track_condition.fillna("").str.strip().str.split().str[0].str.lower()
    recs = {t: cd.map(lambda c, k=k: _record(c.get(k))) for t, k in TYPES.items()}
    recs["going"] = pd.Series([_record(c.get(f"horse record {g}")) if g in GOINGS else None
                               for c, g in zip(cd, going)], index=d.index)
    for t, s in recs.items():
        d[f"{t}_runs"] = s.map(lambda r: r[0] if r else np.nan)
        # Perfect podium only (not undefeated), as the analyzer labels it.
        d[f"{t}_pp"] = s.map(lambda r: bool(r and r[1] == r[0]))
        d[f"{t}_undef"] = False
    for t, k in TYPES.items():
        wins = cd.map(lambda c, k=k: _wins(c.get(k)))
        d[f"{t}_undef"] = (wins == d[f"{t}_runs"]) & d[f"{t}_pp"]
    d[f"going_undef"] = pd.Series([_wins(c.get(f"horse record {g}")) for c, g in zip(cd, going)],
                                  index=d.index).eq(d["going_runs"]) & d["going_pp"]
    emit("podium", f"runners={len(d)} races={d.race_id.nunique()} dates {d.date.min().date()}..{d.date.max().date()}")

    rows = [("everyone",) + _stats(d)]
    for t in recs:
        pp = d[d[f"{t}_pp"] & ~d[f"{t}_undef"]]
        rows.append((f"{t}: perfect podium, not unbeaten",) + _stats(pp))
        rows.append((f"{t}: unbeaten",) + _stats(d[d[f"{t}_undef"]]))
    any_pp = d[[f"{t}_pp" for t in recs]].any(axis=1)
    rows.append(("any perfect podium or unbeaten",) + _stats(d[any_pp]))
    rows.append(("no perfect record",) + _stats(d[~any_pp]))
    ctx.table("podium.by_type", COLS, rows)

    # The pattern-finder favourite: perfect podium at the distance.
    dist = d[d["distance_pp"] & ~d["distance_undef"]].copy()
    rows = []
    for lo, hi in ((1, 1), (2, 3), (4, 6), (7, 99)):
        rows.append((f"runs {lo}-{hi}",) + _stats(dist[(dist.distance_runs >= lo) & (dist.distance_runs <= hi)]))
    ctx.table("podium.distance_by_runs", COLS, rows)
    rows = []
    for lo, hi in ((1, 3), (3, 5), (5, 10), (10, 20), (20, 1000)):
        rows.append((f"SP ${lo}-${hi}",) + _stats(dist[(dist.sp >= lo) & (dist.sp < hi)]))
    ctx.table("podium.distance_by_price", COLS, rows)
    q = dist.date.dt.to_period("Q").astype(str)
    ctx.table("podium.distance_by_quarter", COLS, [(k,) + _stats(g) for k, g in dist.groupby(q)])
    # Base rate in the same price bands, to compare against.
    rows = []
    for lo, hi in ((1, 3), (3, 5), (5, 10), (10, 20), (20, 1000)):
        rows.append((f"SP ${lo}-${hi}",) + _stats(d[(d.sp >= lo) & (d.sp < hi)]))
    ctx.table("podium.everyone_by_price", COLS, rows)


def _wins(v):
    try:
        parts = [int(float(x.strip())) for x in str(v).replace(":", "-").split("-")]
    except (TypeError, ValueError):
        return np.nan
    return parts[1] if len(parts) == 4 and parts[0] > 0 else np.nan
