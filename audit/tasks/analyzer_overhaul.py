"""Would an analyzer that learns its points from past races beat today's?

Part 1 (trend): do horses improving over their last three runs, by finishing
spot or by lengths beaten, win more often than their price says?

Part 2 (wf): score every race with several versions of the analyzer. Each month
is scored using only EARLIER months, so no version sees the races it is judged on.

  current      today's hand-set points (the "Analyzer Score" in the notes)
  table_strike every component worth its own past strike rate, added up
  table_roi    every component worth its own past ROI, added up
  learned      all components fitted together, so overlapping ones share credit
  learned+...  the same plus last-three-runs form inputs

Part 3 (points): what each component is worth when fitted on everything.
"""
import csv
import io
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from audit.run_audit import emit
from notes_parsing import is_scoring_component, parse_analyzer_score, parse_notes_components
from past_runs import class_level, horse_key, parse_date

SQL = """
with ran as (
  select distinct on (h.race_id, lower(trim(h.horse_name)))
         h.id horse_id, h.race_id, h.horse_name, r.finish_position fin, r.sp, r.bsp
  from horses h join results r on r.horse_id=h.id
  where r.finish_position>0
  order by h.race_id, lower(trim(h.horse_name)), h.is_scratched, h.id desc)
select ran.*, rc.meeting_id, rc.race_number, m.date, p.score, p.pfai_score, p.notes,
       (p.calculated_at < rc.start_time_utc) pre_race
from ran join races rc on rc.id=ran.race_id join meetings m on m.id=rc.meeting_id
join lateral (select * from predictions p where p.horse_id=ran.horse_id order by p.id desc limit 1) p on true
where not rc.results_incomplete
"""
FIELDS = ("race number", "horse name", "meeting date", "form meeting date", "form position",
          "form margin", "form class")
MIN_RUNNERS = 150          # a component needs this many past runners to get points
RIDGES = (30.0, 100.0, 300.0, 1000.0)
TREND = {
    "level": ["m1", "avg_m3", "avg_p3"],
    "spots": ["spots_up", "spots_down", "spots_slope"],
    "lengths": ["len_up", "len_down", "len_slope"],
    "class_lengths": ["perf_slope"],
    "won_after_improving": ["won_up"],
}


_JOB = None


def _run_job(i):
    return _JOB(i)


def read_notes(notes):
    """(component names, the analyzer's own 0-100 score) for one runner."""
    keep = {k for k in parse_notes_components(notes)
            if is_scoring_component(k) or k.startswith(("Country", "Ran places", "Form Tempo"))}
    return keep, parse_analyzer_score(notes)


def _num(v):
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except ValueError:
        return np.nan


def past_runs_for(ctx, d):
    """One dict per runner with its last three runs this campaign, newest first."""
    want = {}
    for i, (mid, rn, name) in enumerate(zip(d.meeting_id, d.race_number, d.horse_name)):
        want.setdefault(int(mid), {})[horse_key(rn, name)] = i
    out, ids, trials = [None] * len(d), list(want), 0
    dates = d.date.values
    for s in range(0, len(ids), 25):
        _, batch = ctx.rows("select id, csv_data from meetings where id = any(%s)", (ids[s:s + 25],))
        for mid, text in batch:
            rows = csv.reader(io.StringIO(text or ""))
            head = [str(h).strip().lower() for h in next(rows, [])]
            if any(f not in head for f in FIELDS):
                continue
            at = [head.index(f) for f in FIELDS]
            runs = {}
            for row in rows:
                if len(row) != len(head):
                    continue
                rn, name, _md, fd, pos, margin, cls = (row[j].strip() for j in at)
                i = want[mid].get(horse_key(rn, name))
                day = parse_date(fd)
                if i is None or day is None:
                    continue
                if "trial" in cls.lower():
                    trials += 1
                    continue
                p, m = _num(pos), abs(_num(margin))
                if not p > 0 or day >= pd.Timestamp(dates[i]).date():
                    continue
                if p > 30 or (p > 1 and not m > 0):   # "99th, beaten 0.0": did not finish or no result
                    trials += 1
                    continue
                runs.setdefault(i, {})[day] = (p, 0.0 if p == 1 else min(m, 20.0), class_level(cls))
            for i, by_day in runs.items():
                today, keep = pd.Timestamp(dates[i]).date(), []
                prev = today
                for day in sorted(by_day, reverse=True)[:3]:
                    if (prev - day).days >= 60:
                        break
                    keep.append(by_day[day])
                    prev = day
                out[i] = keep
    emit("trend", f"trial and no-result rows skipped={trials}")
    return out


def trend_frame(runs):
    rows = []
    for r in runs:
        f = dict.fromkeys(["m1", "m2", "m3", "p1", "p2", "p3", "perf_slope"], np.nan)
        r = r or []
        for k, (p, m, c) in enumerate(r, 1):
            f[f"p{k}"], f[f"m{k}"] = p, m
        if len(r) == 3 and all(x[2] is not None for x in r):
            # A run's worth: its class less 1.5 points a length beaten.
            f["perf_slope"] = np.clip((r[0][2] - 1.5 * r[0][1]) - (r[2][2] - 1.5 * r[2][1]), -40, 40)
        rows.append(f)
    t = pd.DataFrame(rows)
    t["avg_m3"] = t[["m1", "m2", "m3"]].mean(axis=1)
    t["avg_p3"] = t[["p1", "p2", "p3"]].mean(axis=1)
    has = t[["m1", "m2", "m3"]].notna().all(axis=1)
    t["has3"] = has
    t["spots_up"] = ((t.p3 > t.p2) & (t.p2 > t.p1)).astype(float)
    t["spots_down"] = ((t.p3 < t.p2) & (t.p2 < t.p1)).astype(float)
    t["len_up"] = ((t.m3 > t.m2) & (t.m2 > t.m1)).astype(float)
    t["len_down"] = ((t.m3 < t.m2) & (t.m2 < t.m1)).astype(float)
    t["won_up"] = ((t.len_up == 1) & (t.p1 == 1)).astype(float)
    t["spots_slope"] = (t.p3 - t.p1).clip(-10, 10)
    t["len_slope"] = (t.m3 - t.m1).clip(-12, 12)
    return t


def group_row(name, d, m):
    x = d[m & d.mkt_p.notna()]
    n = len(x)
    if n < 100:
        return (name, n) + (None,) * 8
    e, w = x.mkt_p.sum(), x.won.sum()
    z = (w - e) / np.sqrt((x.mkt_p * (1 - x.mkt_p)).sum())
    half = x.date >= d.date.quantile(0.5)
    ae = lambda q: round(q.won.sum() / q.mkt_p.sum(), 3) if len(q) else None
    return (name, n, round(100 * w / n, 1), round(100 * e / n, 1), round(w / e, 3), round(z, 2),
            ae(x[~half]), ae(x[half]), round(100 * x.ret_sp.mean(), 1), round(100 * x.ret_bsp.mean(), 1))


GCOLS = ["group", "runners", "win_%", "price_says_%", "wins_vs_price", "z", "1st_half", "2nd_half", "roi_sp", "roi_bsp"]


def trend_tables(ctx, d):
    h = d.has3
    up_s, dn_s, up_l, dn_l = (d[c] == 1 for c in ("spots_up", "spots_down", "len_up", "len_down"))
    g = [("all runners", d.won >= 0), ("has 3 runs this campaign", h),
         ("spots improving every run", h & up_s), ("spots worse every run", h & dn_s),
         ("spots neither", h & ~up_s & ~dn_s),
         ("lengths improving every run", h & up_l), ("lengths worse every run", h & dn_l),
         ("lengths neither", h & ~up_l & ~dn_l),
         ("both improving", h & up_s & up_l),
         ("both improving, not a last-start winner", h & up_s & up_l & (d.p1 > 1)),
         ("lengths improving, by 5+ overall", h & up_l & (d.len_slope >= 5)),
         ("lengths improving, by 9+ overall", h & up_l & (d.len_slope >= 9)),
         ("like 7th-4th-2nd (3rd-last 6th+, last 2nd/3rd)", h & up_s & (d.p3 >= 6) & d.p1.isin([2, 3])),
         ("like 11-7-2 lengths (first 8+, last under 3)", h & up_l & (d.m3 >= 8) & (d.m1 < 3))]
    # Same last run, different path to it: is the trend worth more than the last run alone?
    for lo, hi in ((0, 0.01), (0.01, 1), (1, 3), (3, 6), (6, 21)):
        b = h & (d.m1 >= lo) & (d.m1 < hi)
        lab = "won last start" if hi == 0.01 else f"last beaten {lo:g}-{hi:g}L"
        g += [(f"{lab}: improving", b & up_l), (f"{lab}: not improving", b & ~up_l)]
    ctx.table("trend.groups", GCOLS, [group_row(n, d, m) for n, m in g])


def softmax_ll(b, X, ridx, nr, win, lam):
    s = X @ b
    top = np.full(nr, -np.inf)
    np.maximum.at(top, ridx, s)
    e = np.exp(s - top[ridx])
    tot = np.bincount(ridx, e, nr)
    p = e / tot[ridx]
    ll = -np.sum(np.log(np.maximum(p[win == 1], 1e-12)))
    return ll + 0.5 * lam * b @ b, X.T @ (p - win) + lam * b


def fit(X, race, won, lam):
    _, ridx = np.unique(race, return_inverse=True)
    r = minimize(softmax_ll, np.zeros(X.shape[1]), args=(X, ridx, ridx.max() + 1, won, lam), jac=True,
                 method="L-BFGS-B", options={"maxiter": 400})
    if not np.any(r.x):      # an all-zero answer means the fit broke, not that nothing matters
        raise RuntimeError(f"fit returned all zeros: {r.message}")
    return r.x


def probs(s, race):
    s = pd.Series(s)
    e = np.exp(s - s.groupby(race).transform("max"))
    return (e / e.groupby(race).transform("sum")).values


def standard(X, tr):
    mu, sd = np.nanmean(X[tr], axis=0), np.nanstd(X[tr], axis=0)
    return np.nan_to_num((X - mu) / np.where(sd > 0, sd, 1.0))


def run(ctx):
    d = ctx.df(SQL)
    d["date"] = pd.to_datetime(d.date)
    d = d.sort_values(["date", "race_id"]).reset_index(drop=True)
    with ProcessPoolExecutor(max_workers=min(16, os.cpu_count() or 4)) as pool:
        comps, d["raw"] = map(list, zip(*pool.map(read_notes, d.pop("notes"), chunksize=500)))
    emit("data", f"notes read, cpus={os.cpu_count()}")
    d["raw"] = d["raw"].astype(float).fillna(d.score)
    for c in ("sp", "bsp", "pfai_score", "score"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["won"] = (d.fin == 1).astype(int)
    g = d.groupby("race_id")
    d["field"] = g.won.transform("size")
    ok = (g.won.transform("sum") == 1) & (d.field >= 4) & (g.sp.transform("count") == d.field) & (d.sp > 1)
    ok &= ok.groupby(d.race_id).transform("all")
    comps = [c for c, k in zip(comps, ok) if k]
    d = d[ok].reset_index(drop=True)
    g = d.groupby("race_id")
    full = g.bsp.transform("count") == d.field
    ip = 1 / d.bsp.where(full, d.sp)
    d["mkt_p"] = ip / ip.groupby(d.race_id).transform("sum")
    d["ret_sp"] = np.where(d.won == 1, d.sp - 1, -1.0)
    d["ret_bsp"] = np.where(d.bsp.isna(), np.nan, np.where(d.won == 1, (d.bsp - 1) * 0.92, -1.0))
    emit("data", f"runners={len(d)} races={d.race_id.nunique()} {d.date.min().date()}..{d.date.max().date()} "
                 f"scored before the race={100 * d.pre_race.fillna(False).astype(bool).mean():.0f}% bsp races={100 * full.mean():.0f}%")

    d = pd.concat([d, trend_frame(past_runs_for(ctx, d))], axis=1)
    trend_tables(ctx, d)

    # Left out: PFAI (a rating of its own), its agreement flag, and sires (switched off in March).
    names = pd.Series([c for s in comps for c in s if not c.startswith(("PFAI", "Signal", "Sire"))]).value_counts()
    names = list(names[names >= MIN_RUNNERS].index)
    col = {n: j for j, n in enumerate(names)}
    C = np.zeros((len(d), len(names)))
    for i, s in enumerate(comps):
        for c in s:
            if c in col:
                C[i, col[c]] = 1.0
    race, won = d.race_id.values, d.won.values
    month = d.date.dt.to_period("M").astype(str).values
    months = sorted(set(month))
    emit("data", f"components used={len(names)} runners by month=" + ", ".join(f"{m}:{(month == m).sum()}" for m in months))
    d["pf"] = d.pfai_score.fillna(0)

    sets = {"learned": [], "learned+level": ["level"], "learned+level+spots": ["level", "spots"],
            "learned+level+lengths": ["level", "lengths"], "learned+level+class_lengths": ["level", "class_lengths"],
            "learned+level+won_after_improving": ["level", "won_after_improving"],
            "learned+all_trend": list(TREND)}
    names_out = ["current", "table_strike", "table_roi", *sets, "pfai", "current_blend", "learned+pfai", "learned+all_trend+pfai"]
    P = {k: np.full(len(d), np.nan) for k in names_out}
    start = max(3, next((i for i in range(len(months)) if np.unique(race[month < months[i]]).size >= 2000), 3))

    def month_job(mi):
        P = {}
        tr, te = month < months[mi], month == months[mi]
        lt = month < months[mi - 1]
        va = month == months[mi - 1]

        def one(col_values):
            X = standard(np.asarray(col_values, float).reshape(len(d), -1), tr)
            b = fit(X[tr], race[tr], won[tr], 1.0)
            return X @ b

        def put(key, s):
            P[key] = probs(s[te], race[te])

        put("current", one(d.raw))
        put("pfai", one(d.pf))
        put("current_blend", one(d.score))
        n = C[tr].sum(axis=0)
        base = won[tr].mean()
        lift = (C[tr].T @ won[tr] + 50 * base) / (n + 50) - base
        put("table_strike", one(C @ lift))
        roi0 = d.ret_sp.values[tr].mean()
        roi = np.where(n >= 20, C[tr].T @ d.ret_sp.values[tr] / np.maximum(n, 1) - roi0, 0)
        put("table_roi", one(C @ roi))
        for key, groups in sets.items():
            extra = [c for gname in groups for c in TREND[gname]]
            X = standard(np.hstack([C, d[extra + (["has3"] if extra else [])].astype(float).values]), tr)
            if key == "learned":     # ridge strength picked on the last training month only
                def val(l):
                    q = probs(X[va] @ fit(X[lt], race[lt], won[lt], l), race[va])
                    return -np.log(np.maximum(q[won[va] == 1], 1e-12)).mean()
                lam = min(RIDGES, key=val)
            s = X @ fit(X[tr], race[tr], won[tr], lam)
            put(key, s)
            if key in ("learned", "learned+all_trend"):
                # The rating's scale on its own training races is flattering, so mix with PFAI on ranks' z-scores.
                put(f"{key}+pfai", one(np.column_stack([s, d.pf])))
        emit("wf", f"{months[mi]} done, trained on {np.unique(race[tr]).size} races, ridge={lam}")
        return te, P, lam

    global _JOB
    _JOB = month_job
    lam_used = []
    with multiprocessing.get_context("fork").Pool(4) as pool:
        for te, got, lam in pool.imap(_run_job, range(start, len(months))):
            lam_used.append(lam)
            for k, v in got.items():
                P[k][te] = v

    te = ~np.isnan(P["learned"])
    x = d[te]
    w = x.won.values == 1
    rid = x.race_id.values[w]
    ll = {k: pd.Series(-np.log(np.maximum(P[k][te][w], 1e-12)), index=rid) for k in P}
    ll["price"] = pd.Series(-np.log(x.mkt_p.values[w]), index=rid)
    P["price"] = d.mkt_p.values
    rows = []
    for k in names_out + ["price"]:
        t = x.assign(q=P[k][te])
        t = t.loc[t.groupby("race_id").q.idxmax()]
        diff = ll["learned"] - ll[k]
        se = diff.std() / np.sqrt(len(diff))
        rows.append((k, len(t), round(100 * t.won.mean(), 1), round(100 * (t.fin <= 3).mean(), 1), round(t.sp.median(), 2),
                     round(100 * t.ret_sp.mean(), 1), round(100 * t.ret_bsp.mean(), 1), round(ll[k].mean(), 4),
                     round(diff.mean() / se, 1) if se else 0.0))
    ctx.table("wf.versions", ["version", "races", "top_pick_win_%", "top_pick_place_%", "median_sp", "roi_sp", "roi_bsp",
                              "miss_score(lower=better)", "better_than_learned_z"], rows)
    base = ll["learned+level"]
    for k in ("learned+level+spots", "learned+level+lengths", "learned+level+class_lengths",
              "learned+level+won_after_improving", "learned+all_trend"):
        df = base - ll[k]
        emit("wf.trend_adds", f"{k}: gain per race={df.mean():+.5f} z={df.mean() / (df.std() / np.sqrt(len(df))):.2f}")
    pre = x.pre_race.fillna(False).astype(bool).values
    if 200 < pre[w].sum() < w.sum():
        emit("wf.pre_race_only", f"races={pre[w].sum()} " + ", ".join(f"{k}={ll[k].values[pre[w]].mean():.4f}" for k in ll))

    # Points for the site: fitted on everything. 1 point = 1% better odds of winning.
    tnames = [c for gname in TREND for c in TREND[gname]] + ["has3"]
    X = standard(np.hstack([C, d[tnames].astype(float).values]), np.ones(len(d), bool))
    b = fit(X, race, won, float(np.median(lam_used)))
    raw = np.hstack([C, d[tnames].astype(float).values])
    pts = 100 * b / np.nanstd(raw, axis=0)
    order = np.argsort(-pts)
    out = []
    for j in order:
        if j < len(names):
            m = C[:, j] == 1
            out.append((names[j], int(m.sum()), round(100 * won[m].mean(), 1), round(won[m].sum() / d.mkt_p.values[m].sum(), 3),
                        round(100 * d.ret_sp.values[m].mean(), 1), round(pts[j], 1)))
        else:
            out.append(("INPUT " + tnames[j - len(names)], len(d), None, None, None, round(pts[j], 2)))
    ctx.table("points", ["component", "runners", "win_%", "wins_vs_price", "roi_sp", "learned_points"], out, limit=400)
