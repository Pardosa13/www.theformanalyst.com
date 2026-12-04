"""Do PFAI, the ML and the analyzer add anything together, on top of the market?

edge.py tried each signal alone with the market. This tries them in
combination, on the same races, using only ML scores made before the jump
(ml_scored_at < start, from 16 Oct 2026). A race-level (conditional logit)
blend is fitted on the earlier races:
    strength = a*log(market) + b*log(ML) + c*log(PFAI) + d*log(analyzer)
and judged on the later races: log loss per race against the market alone,
plus backing the blend's overlays and its top pick at BSP after 8%.
The market is the final BSP, so this is the best case for any blend.
"""
import os

import numpy as np
import pandas as pd

from audit.run_audit import emit
from audit.tasks import frame
from audit.tasks.edge import _norm, fit, probs

FORWARD_FROM = pd.Timestamp("2026-10-16")
TRAIN_SHARE = float(os.environ.get("BLENDS_TRAIN_SHARE", "0.6"))
SIGNALS = {"ml": "ml_p", "pfai": "pfai_p", "analyzer": "a_p"}
COMBOS = [("ml",), ("pfai",), ("analyzer",), ("ml", "pfai"), ("ml", "analyzer"),
          ("pfai", "analyzer"), ("ml", "pfai", "analyzer")]


def _overlays(x, p, rows, name):
    b, r, won = x.bsp.values, x.ret_bsp.values, x.won.values
    for th in (1.05, 1.1, 1.2, 1.3):
        m = p * b * 0.92 > th
        for lo, hi in ((1, 5), (5, 15), (15, 1000), (1, 1000)):
            mm = m & (b >= lo) & (b < hi)
            if mm.sum() >= 30:
                rows.append((name, th, f"{lo}-{hi}", int(mm.sum()), int(won[mm].sum()),
                             round(100 * r[mm].mean(), 1)))


def run(ctx):
    d = frame.build(ctx)
    d = d[d.date >= FORWARD_FROM].copy()
    d["ml_p"] = np.where(d.ml_fwd.astype("boolean").fillna(False).astype(bool), d.ml_prob, np.nan)
    d["pfai_p"] = np.where(d.pfai_price > 1, 1 / d.pfai_price, np.nan)
    d["a_p"] = d.a_prob
    # How many races per week have each number for every runner (finds gaps).
    wk = d.date.dt.to_period("W").astype(str)
    full = lambda c: d[c].notna().groupby(d.race_id).transform("all")
    cov = pd.DataFrame({"week": wk, "race_id": d.race_id, "bsp": full("mkt_p"),
                        "ml_before_jump": full("ml_p"), "pfai": full("pfai_p"), "analyzer": full("a_p")})
    cov = cov.drop_duplicates("race_id").groupby("week").agg(
        races=("race_id", "size"), bsp=("bsp", "sum"), ml_before_jump=("ml_before_jump", "sum"),
        pfai=("pfai", "sum"), analyzer=("analyzer", "sum")).reset_index()
    ctx.table("blends.coverage_by_week", list(cov.columns), [tuple(r) for r in cov.itertuples(index=False)])
    d = d[d.mkt_p.notna()].copy()
    # One common set of races: every runner has the market and all three signals.
    have = d[["ml_p", "pfai_p", "a_p"]].notna().all(axis=1) & (d[["ml_p", "pfai_p", "a_p"]] > 0).all(axis=1)
    d = d[have.groupby(d.race_id).transform("all")].copy()
    if d.race_id.nunique() < 300:
        emit("blends", f"too few races with all signals: {d.race_id.nunique()}")
        return
    for col in ("mkt_p", "ml_p", "pfai_p", "a_p"):
        d[col] = _norm(d, col)
    dates = np.sort(d.date.unique())
    split = pd.Timestamp(dates[int(len(dates) * TRAIN_SHARE)])
    tr = (d.date < split).values
    te = ~tr
    t = d[te]
    won = d.won.values.astype(float)
    n_te = t.race_id.nunique()
    ll = lambda p: -np.sum(won[te] * np.log(np.clip(p, 1e-9, 1))) / n_te
    base = ll(t.mkt_p.values)
    emit("blends", f"races train={d[tr].race_id.nunique()} test={n_te} split={split.date()} "
                   f"dates {pd.Timestamp(dates[0]).date()}..{pd.Timestamp(dates[-1]).date()} | market logloss/race={base:.4f}")
    for name, col in SIGNALS.items():
        emit("blends", f"{name} alone: logloss/race={ll(t[col].values):.4f} (market {base:.4f})")

    overlay_rows, top_rows = [], []
    _overlays(t, t.mkt_p.values, overlay_rows, "market")  # sanity: should lose ~8%
    for combo in COMBOS:
        cols = [SIGNALS[s] for s in combo]
        X = np.column_stack([np.log(d.mkt_p)] + [np.log(d[c]) for c in cols])
        w, _ = fit(X[tr], d.race_id.values[tr], won[tr])
        p = probs(X[te], w, d.race_id.values[te])
        name = "mkt+" + "+".join(combo)
        weights = " ".join(f"{k}={v:.3f}" for k, v in zip(["market"] + list(combo), w))
        emit("blends", f"{name}: weights {weights} | test logloss/race={ll(p):.4f} vs market {base:.4f} gap={ll(p) - base:+.4f}")
        _overlays(t, p, overlay_rows, name)
        tt = t.assign(bp=p)
        tt["edge"] = tt.bp * tt.bsp * 0.92
        top = tt.loc[tt.groupby("race_id")["bp"].idxmax()]
        top_rows.append((name, "top pick", len(top), int(top.won.sum()), round(100 * top.ret_bsp.mean(), 1)))
        top = top[top.edge > 1]
        top_rows.append((name, "top pick, price above blend", len(top), int(top.won.sum()),
                         round(100 * top.ret_bsp.mean(), 1) if len(top) else None))
    # Signals blended without the market, for comparison.
    X = np.column_stack([np.log(d[c]) for c in SIGNALS.values()])
    w, _ = fit(X[tr], d.race_id.values[tr], won[tr])
    p = probs(X[te], w, d.race_id.values[te])
    emit("blends", f"no market (ml+pfai+analyzer): weights {np.round(w, 3).tolist()} | test logloss/race={ll(p):.4f} gap={ll(p) - base:+.4f}")
    ctx.table("blends.overlays_test", ["blend", "edge_min", "bsp_band", "bets", "wins", "roi_bsp_pct"], overlay_rows)
    ctx.table("blends.top_picks_test", ["blend", "which", "bets", "wins", "roi_bsp_pct"], top_rows)
