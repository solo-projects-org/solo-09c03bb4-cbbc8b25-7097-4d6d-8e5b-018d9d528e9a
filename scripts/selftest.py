#!/usr/bin/env python3
"""Standalone self-test for the bag-breakage review application.

Runs without pytest:
  1. exact p-value core against brute-force sign enumeration;
  2. Flask test-client end-to-end flows (seed flag, rejection, recompute,
     CSV import, reset / reseed);
  3. maximum supported scale: 40 pairs x 30 days = 1200 complete pair-days,
     with the daily DP cross-checked against an independent DP implementation.

Usage:  python scripts/selftest.py
Exit code 0 = all checks passed.
"""

from __future__ import annotations

import itertools
import random
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# 1. stats core
# ---------------------------------------------------------------------------

def test_stats_core() -> None:
    from app.stats import exact_upper_tail

    rng = random.Random(20261203)
    for trial in range(60):
        n = rng.randint(1, 9)
        deltas = [rng.randint(-6, 6) for _ in range(n)]
        res = exact_upper_tail(deltas)
        observed = sum(deltas)
        ref = sum(
            1 for signs in itertools.product((1, -1), repeat=n)
            if sum(e * v for e, v in zip(signs, deltas)) >= observed
        )
        if res.tail_count != ref or res.total_count != 2 ** n:
            check(f"stats brute-force #{trial}", False,
                  f"{deltas}: dp={res.tail_count} brute={ref}")
            return
    check("stats DP vs brute-force sign enumeration (60 random cases)", True)

    res = exact_upper_tail([1] * 10)
    check("all-positive 10 units p=1/1024 with equality",
          res.tail_count == 1 and res.p.numerator == 1 and res.p.denominator == 1024,
          f"tail={res.tail_count}/{res.total_count}")

    zero = exact_upper_tail([0, 0, 0])
    check("all-zero units p=1", zero.tail_count == zero.total_count == 8)


# ---------------------------------------------------------------------------
# 2. web flows
# ---------------------------------------------------------------------------

def test_web_flows() -> None:
    from app.factory import create_app

    db = Path(tempfile.mkdtemp(prefix="bag-selftest-")) / "selftest.db"
    app = create_app(config={"DB_PATH": str(db), "TESTING": True}, seed_sample=True)
    client = app.test_client()

    a = client.get("/api/analysis").get_json()
    check("sample seeded & reviewable", a["reviewable"] is True)
    check("sample triggers required flag",
          a["trial_flag"] is True and a["status"] == "flag_daily_only",
          f"pair p={a['pair_swap']['p_decimal']}, day p={a['daily_swap']['p_decimal']}")
    check("sample scale 10x30=300 days / 10 pairs / 6 one-sided",
          a["complete_days"] == 300 and a["pair_count"] == 10 and
          a["report_rows"] == 606 and a["incomplete_count"] == 6)
    check("exact flag condition",
          a["daily_swap"]["significant"] and not a["pair_swap"]["significant"] and
          a["daily_swap"]["tail_count"] * 20 <= a["daily_swap"]["total_count"] and
          a["pair_swap"]["tail_count"] * 100 > a["pair_swap"]["total_count"] * 5)

    html = client.get("/").get_data(as_text=True)
    check("dashboard renders flag banner and both p cards",
          'id="trial-flag"' in html and "整对交换" in html and "对内每天独立交换" in html)

    # Invalid supplementary report via form and API.
    r = client.post("/reports/upsert", data={
        "pair_code": "P01", "report_date": "2026-11-01",
        "side": "control", "broken": "101"})
    check("invalid form 补报 rejected (400)", r.status_code == 400 and
          "无效补报已退回" in r.get_data(as_text=True))
    before = client.get("/api/analysis").get_json()
    r = client.post("/api/reports", json={
        "pair_code": "P01", "report_date": "2026-11-01",
        "side": "test", "broken": "x"})
    check("invalid API 补报 rejected (400)", r.status_code == 400)
    after = client.get("/api/analysis").get_json()
    check("rejected reports leave records & judgments unchanged",
          after["observed_diff"] == before["observed_diff"] and
          after["pair_swap"]["tail_count"] == before["pair_swap"]["tail_count"])

    # Valid supplement + correction recompute.
    client.post("/api/reports", json={"pair_code": "T1", "report_date": "2026-06-01",
                                      "side": "test", "broken": 2})
    client.post("/api/reports", json={"pair_code": "T1", "report_date": "2026-06-01",
                                      "side": "control", "broken": 5})
    a2 = client.get("/api/analysis").get_json()
    check("valid supplement creates complete day and recomputes",
          a2["complete_days"] == 301 and any(p["pair_code"] == "T1" for p in a2["pairs"]))
    rc = client.post("/api/reports", json={"pair_code": "T1", "report_date": "2026-06-01",
                                          "side": "control", "broken": 9})
    a3 = client.get("/api/analysis").get_json()
    t1 = [p for p in a3["pairs"] if p["pair_code"] == "T1"][0]
    check("correction updates and both results recompute",
          rc.status_code == 200 and rc.get_json()["action"] == "update" and
          t1["control_total"] == 9 and t1["diff"] == 7)

    # CSV import with bad rows.
    csv_text = ("产线对,日期,试验或对照侧,破袋件数\n"
                "C1,2026-06-02,试验,4\nC1,2026-06-02,对照,6\n"
                "C1,2026-06-03,试验,bad\nC1,2026-06-03,对照,200\n")
    r = client.post("/api/import", json={"csv_text": csv_text})
    res = r.get_json()
    check("CSV import valid rows in, invalid rows reported",
          r.status_code == 200 and res["valid_rows"] == 2 and res["skipped"] == 2,
          f"errors={[e['row'] for e in res['errors']]}")

    # Whole-batch failure: no row from the batch may survive, and the
    # judgment must stay exactly on the pre-failure counts.
    from app.db import connect as db_connect
    from app import services as svc
    before_fail = client.get("/api/analysis").get_json()
    fail_text = ("产线对,日期,试验或对照侧,破袋件数\n"
                 "T1,2026-06-02,对照,99\n"
                 "Z1,2026-06-04,试验,3\nZ1,2026-06-04,对照,5\n")
    fail_conn = db_connect(app.config["DB_PATH"])
    try:
        try:
            svc.import_csv_text(fail_conn, fail_text, db_path=app.config["DB_PATH"],
                                _fail_after=2)
        except Exception:
            pass
        after_fail = client.get("/api/analysis").get_json()
        rows = client.get("/api/reports?pair=Z1").get_json()["reports"]
        check("failed CSV batch rolls back rows & judgment",
              after_fail == before_fail and rows == [])
    finally:
        fail_conn.close()

    # Reset -> cannot review; reseed -> flag back.
    client.post("/api/admin/reset")
    a4 = client.get("/api/analysis").get_json()
    page = client.get("/").get_data(as_text=True)
    check("reset yields 无法复核 state",
          a4["reviewable"] is False and a4["reason"] == "no_complete_paired_day" and
          'id="cannot-review"' in page)
    client.post("/api/admin/seed")
    a5 = client.get("/api/analysis").get_json()
    check("reseed restores deterministic flagged sample",
          a5["trial_flag"] is True and a5["report_rows"] == 606)


# ---------------------------------------------------------------------------
# 3. max scale 40 pairs x 30 days
# ---------------------------------------------------------------------------

def independent_copy_dp(values):
    """Plain copy-array DP used as an independent cross-check."""
    lo = sum(v for v in values if v < 0)
    hi = sum(v for v in values if v > 0)
    off = -lo
    dp = [0] * (hi - lo + 1)
    dp[off] = 1
    clo = chi = 0
    for d in values:
        ndp = dp.copy()
        for s in range(clo, chi + 1):
            c = dp[s + off]
            if c:
                ndp[s + d + off] += c
        dp = ndp
        clo += min(0, d)
        chi += max(0, d)
    return sum(dp[:off + 1]), 1 << len(values)


def test_scale_40x30() -> None:
    from app.db import connect, init_db
    from app import services

    db = Path(tempfile.mkdtemp(prefix="bag-scale-")) / "scale.db"
    init_db(str(db))
    conn = connect(str(db))
    rng = random.Random(99)
    daily = [rng.randint(-100, 100) for _ in range(40 * 30)]
    try:
        for p in range(40):
            code = f"P{p + 1:02d}"
            conn.execute("INSERT INTO pair(code) VALUES (?)", (code,))
            for day in range(30):
                d = daily[p * 30 + day]
                c, t = max(d, 0), max(-d, 0)
                conn.execute(
                    "INSERT INTO report(pair_code,report_date,side,broken,source) "
                    "VALUES (?,?, 'control', ?, 'scale')",
                    (code, f"2026-01-{day + 1:02d}" if day < 28 else f"2026-02-{day - 27:02d}", c))
                conn.execute(
                    "INSERT INTO report(pair_code,report_date,side,broken,source) "
                    "VALUES (?,?, 'test', ?, 'scale')",
                    (code, f"2026-01-{day + 1:02d}" if day < 28 else f"2026-02-{day - 27:02d}", t))
        conn.commit()

        t0 = time.time()
        a = services.compute_analysis(conn)
        elapsed = time.time() - t0

        check("scale analysis reviewable 40x30",
              a["reviewable"] and a["complete_days"] == 1200 and a["pair_count"] == 40)
        check("scale cold full build acceptable (<20s)", elapsed < 20, f"{elapsed:.2f}s")

        # Independent DP cross-check for the daily scheme.
        ref_tail, ref_total = independent_copy_dp(daily)
        day = a["daily_swap"]
        check("scale daily DP matches independent DP",
              day["tail_count"] == ref_tail and day["total_count"] == ref_total,
              f"p={day['p_decimal']}")

        pair_deltas = [sum(daily[p * 30:(p + 1) * 30]) for p in range(40)]
        ref_pair_tail, ref_pair_total = independent_copy_dp(pair_deltas)
        pair = a["pair_swap"]
        check("scale pair DP matches independent DP",
              pair["tail_count"] == ref_pair_tail and pair["total_count"] == ref_pair_total,
              f"p={pair['p_decimal']}")
        check("scale statistics consistent",
              a["observed_diff"] == sum(daily) == pair["observed"] == day["observed"])

        # ---- single correction: incremental vs full rebuild ---------------
        services.get_analysis(conn, str(db))   # build the incremental state
        state0 = services.analysis_state_stats(str(db))
        target = conn.execute(
            "SELECT id, pair_code, report_date, side, broken FROM report "
            "WHERE pair_code='P20' AND report_date='2026-01-15' AND side='control'"
        ).fetchone()
        old = int(target["broken"])
        new = (old + 37) % 101 if (old + 37) % 101 != old else (old + 38) % 101
        t0 = time.time()
        services.submit_report(conn, {
            "pair_code": "P20", "report_date": "2026-01-15",
            "side": "control", "broken": new}, db_path=str(db))
        submit_s = time.time() - t0
        t0 = time.time()
        inc = services.get_analysis(conn, str(db))
        review_s = time.time() - t0
        t0 = time.time()
        full = services.compute_analysis(conn)
        full_s = time.time() - t0
        state1 = services.analysis_state_stats(str(db))
        check("scale single correction matches full rebuild",
              inc["pair_swap"]["tail_count"] == full["pair_swap"]["tail_count"] and
              inc["daily_swap"]["tail_count"] == full["daily_swap"]["tail_count"] and
              inc["observed_diff"] == full["observed_diff"] == a["observed_diff"] + (new - old),
              f"D {a['observed_diff']} -> {inc['observed_diff']}")
        check("scale single correction review much faster than rebuild",
              review_s < full_s / 5,
              f"incremental {review_s * 1000:.0f} ms vs full {full_s * 1000:.0f} ms")
        check("scale per-edit DP operations bounded by span",
              state1["daily_last_ops"] <= 2 * state0["daily_span"] + 4 and
              state1["pair_last_ops"] <= 2 * state0["pair_span"] + 4,
              f"daily ops {state1['daily_last_ops']} (span {state1['daily_span']}), "
              f"pair ops {state1['pair_last_ops']} (span {state1['pair_span']})")

        # ---- several corrections queued before one review -------------------
        for i, broken in enumerate((11, 22, 33)):
            row = conn.execute(
                "SELECT pair_code, report_date, side, broken FROM report "
                "WHERE pair_code=? AND report_date='2026-01-05' AND side='test'",
                (f"P{i + 3:02d}",)).fetchone()
            services.submit_report(conn, {
                "pair_code": row["pair_code"], "report_date": row["report_date"],
                "side": "test", "broken": broken}, db_path=str(db))
        pending_state = services.analysis_state_stats(str(db))
        multi = services.get_analysis(conn, str(db))
        full_multi = services.compute_analysis(conn)
        check("scale 3 queued edits replayed before review match full",
              multi == full_multi and pending_state["pending"] == 3,
              f"pending at read={pending_state['pending']}")

        # ---- failed CSV batch leaves counts & judgment intact --------------
        before_fail = services.get_analysis(conn, str(db))
        csv_bad = ("产线对,日期,试验或对照侧,破袋件数\n"
                   "P01,2026-01-02,对照,99\n"
                   "ZZ,2026-03-01,试验,4\n"
                   "ZZ,2026-03-01,对照,9\n")
        try:
            services.import_csv_text(conn, csv_bad, db_path=str(db), _fail_after=2)
        except Exception:
            pass
        else:
            check("scale CSV batch failure raised", False)
        after_fail = services.get_analysis(conn, str(db))
        check("scale failed CSV batch keeps original counts and judgment",
              after_fail == before_fail and
              conn.execute("SELECT COUNT(*) c FROM report WHERE pair_code='ZZ'")
              .fetchone()["c"] == 0 and
              services.analysis_state_stats(str(db))["pending"] == 0)
    finally:
        conn.close()


def main() -> int:
    print("=" * 72)
    print("Bag-breakage review — standalone self-test")
    print("=" * 72)
    test_stats_core()
    test_web_flows()
    test_scale_40x30()
    print("=" * 72)
    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"TOTAL {len(CHECKS)} checks, {len(CHECKS) - len(failed)} passed, {len(failed)} failed")
    if failed:
        print("FAILED:")
        for name in failed:
            print("  -", name)
        return 1
    print("ALL SELF-TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
