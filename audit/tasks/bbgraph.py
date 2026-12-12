"""Best Bets the way the page graph counts them.

The graph's backfilled lines (ML $2-3, ML + all 3, ML 10-20 clear, Super Bet)
take the ML's top pick in every race the current champion scored before the
jump, choose rules on the last Ladbrokes price before the jump, and pay at
the starting price. This task runs the site's own track_chart to print the
graph totals, then prints one row per race (the top pick, every back rule it
fitted, track, prices, result) so the breakdown by state and by rule mix can
be done from the logs.
"""
import os
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from audit.run_audit import emit

import best_bet_rules as bbr


def run(ctx):
    url = os.environ["DATABASE_URL"].replace("postgres://", "postgresql://", 1)
    eng = create_engine(url, connect_args={"options": "-c default_transaction_read_only=on -c statement_timeout=300000"})
    with Session(eng) as s:
        since = s.execute(text(
            "SELECT promoted_at FROM backtest_best_model WHERE is_active IS TRUE "
            "AND promoted_at IS NOT NULL ORDER BY promoted_at DESC LIMIT 1")).scalar()
        emit("bbgraph.since", since)
        for line in bbr.track_chart(s, since):
            emit("bbgraph.graph", f"{line['key']} | bets={line['bets']} | won={line['won']} | profit={line['profit']}")

        sql = """
            SELECT rc.id, to_char(m.date,'YYYY-MM-DD') AS day,
                   coalesce(nullif(m.track,''), split_part(m.meeting_name,'_',2)) AS trk,
                   rc.race_number, h.id, h.horse_name, p.ml_score, p.ml_win_probability, p.score,
                   r.finish_position, r.sp, r.bsp, {price} AS price
            FROM predictions p
            JOIN horses h ON h.id = p.horse_id
            JOIN races rc ON rc.id = h.race_id
            JOIN meetings m ON m.id = rc.meeting_id
            JOIN results r ON r.horse_id = h.id
            WHERE p.ml_score IS NOT NULL
              AND p.ml_scored_at IS NOT NULL AND rc.start_time_utc IS NOT NULL
              AND p.ml_scored_at < rc.start_time_utc
              AND rc.results_incomplete IS NOT TRUE
              AND COALESCE(h.is_scratched, FALSE) = FALSE
              AND r.finish_position > 0 AND r.sp IS NOT NULL
              AND rc.start_time_utc >= :since
              AND NOT EXISTS (SELECT 1 FROM horses h3 JOIN predictions p3 ON p3.horse_id = h3.id
                              WHERE h3.race_id = rc.id AND p3.ml_scored_at < :since)
            ORDER BY rc.start_time_utc, rc.id, h.id
        """.format(price=bbr._PRE_JUMP_PRICE)
        races = {}
        for row in s.execute(text(sql), {"since": since}).fetchall():
            (race_id, day, trk, rn, hid, horse, ml, mlp, a, fin, sp, bsp, price) = tuple(row)
            races.setdefault(race_id, []).append({
                "day": day, "trk": trk, "race": rn, "horse_id": hid, "horse": horse, "ml_score": ml,
                "mlp": mlp, "a_score": a, "fin": fin, "sp": sp, "bsp": bsp,
                "price": float(price) if price else None})
        tops = {rid: max((r for r in rs if r["ml_score"] is not None), key=lambda r: r["ml_score"])
                for rid, rs in races.items()}
        ratings = bbr._rows_by_id(s, "SELECT id, race_number, ratings_json FROM races WHERE id IN ({ids})", list(races))
        horses = bbr._rows_by_id(s, "SELECT id, csv_data FROM horses WHERE id IN ({ids})",
                                 [t["horse_id"] for t in tops.values()])
        emit("bbgraph.rows", "#cols day | trk | race | horse | keys | runners | price | fin | sp | bsp")
        for rid, runners in races.items():
            rr = ratings.get(rid)
            ranks = bbr.ratings_ranks(SimpleNamespace(race_number=rr[1], ratings_json=rr[2])) if rr else {}
            hr = horses.get(tops[rid]["horse_id"])
            tab = bbr._tab(SimpleNamespace(csv_data=hr[1])) if hr else None
            has_ratings = any("pf" in r for r in ranks.values())
            top, keys = bbr.track_line_keys(runners, ranks.get(tab, {}), has_ratings)
            if top is None:
                continue
            if bbr.is_super_bet(keys):
                keys = keys + [bbr.SUPER_BET_KEY]
            emit("bbgraph.rows", " | ".join(str(v) for v in (
                top["day"], top["trk"], top["race"], (top["horse"] or "").replace("|", "/"),
                "+".join(keys) or "-", len(runners), top["price"] or "-", top["fin"], top["sp"],
                top["bsp"] or "-")))
