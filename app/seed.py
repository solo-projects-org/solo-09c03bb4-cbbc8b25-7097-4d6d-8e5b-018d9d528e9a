"""Deterministic sample dataset for Docker Compose / first run.

The sample is deliberately constructed so that the two exchange algorithms
disagree exactly in the way the review page must flag:

* 10 line-pairs x 30 days (2026-11-01 .. 2026-11-30), both sides reported;
* the first 6 pairs show a small consistent control-minus-test difference
  (daily ``delta`` in {1,2,3}, test side slightly better) while the last
  4 pairs show the opposite tendency;
* consequently the day-independent swap test is strongly significant
  (exact p << 0.05) but the whole-pair swap test -- the scheme that matches
  the actual "pick one line per pair once" randomization -- is not
  (exact p > 0.05).  The page therefore marks this 试报.

A few one-sided rows (including a pair with no complete day at all) are added
to demonstrate the "same pair + same day, both sides required" filter.

All counts are deterministic (fixed RNG seeds) and stay within 0..100.
"""

from __future__ import annotations

import random
from datetime import date, timedelta
from typing import Any

PAIR_COUNT = 10
COMPLETE_DAYS = 30
POSITIVE_PAIRS = 6  # pairs whose observed daily delta is mostly positive
DELTA_SEED = 3      # tuned: p_pair ~= 0.196, p_day ~= 1.3e-4
COUNT_SEED = 20261203
START_DATE = date(2026, 11, 1)

SEED_VERSION = "sample-2026-11-v1"


def _dates(n: int = COMPLETE_DAYS) -> list[str]:
    return [(START_DATE + timedelta(days=i)).isoformat() for i in range(n)]


def build_sample_rows() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Return ``(pair_metadata, report_rows)`` for the sample dataset."""
    delta_rng = random.Random(DELTA_SEED)
    count_rng = random.Random(COUNT_SEED)
    dates = _dates()

    pairs: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []

    for i in range(PAIR_COUNT):
        code = f"P{i + 1:02d}"
        sign = 1 if i < POSITIVE_PAIRS else -1
        pairs.append({
            "code": code,
            "line_a": f"{2 * i + 1}号分拣线",
            "line_b": f"{2 * i + 2}号分拣线",
        })
        for day in dates:
            # Designed daily contribution delta = control - test.
            delta = sign * delta_rng.randint(1, 3)
            # A common daily shock hits both lines; the pair-specific base
            # keeps counts in a realistic low range (bag breaks per 100).
            base = count_rng.randint(4, 9)
            shock = count_rng.randint(0, 3)
            control = base + shock + max(delta, 0)
            test = base + shock + max(-delta, 0)
            rows.append({
                "pair_code": code,
                "report_date": day,
                "side": "control",
                "broken": control,
                "source": "seed",
                "note": "样例数据",
            })
            rows.append({
                "pair_code": code,
                "report_date": day,
                "side": "test",
                "broken": test,
                "source": "seed",
                "note": "样例数据",
            })

    # --- Incomplete / edge-case rows: only one side reported --------------
    # Extra dates outside the complete window.
    edge = [
        ("P01", "2026-12-01", "control", 7),
        ("P02", "2026-12-01", "test", 6),
        ("P03", "2026-12-02", "control", 9),
        ("P04", "2026-12-02", "test", 5),
        # P11 exists as a pair but has no complete paired day (two different
        # dates, one side each).
        ("P11", "2026-11-15", "test", 8),
        ("P11", "2026-11-16", "control", 10),
    ]
    pairs.append({"code": "P11", "line_a": "21号分拣线", "line_b": "22号分拣线"})
    for code, day, side, broken in edge:
        rows.append({
            "pair_code": code,
            "report_date": day,
            "side": side,
            "broken": broken,
            "source": "seed",
            "note": "样例-单侧报数（不计入复核）",
        })

    return pairs, rows


def seed_sample_data(conn) -> int:
    """Insert the sample dataset into an open SQLite connection.

    Returns the number of report rows inserted.  Caller controls the
    transaction; this function commits.
    """
    pairs, rows = build_sample_rows()
    for p in pairs:
        conn.execute(
            "INSERT OR IGNORE INTO pair(code, line_a, line_b) VALUES (:code,:line_a,:line_b)",
            p,
        )
    for r in rows:
        conn.execute(
            """
            INSERT OR IGNORE INTO report
                (pair_code, report_date, side, broken, source, note)
            VALUES (:pair_code,:report_date,:side,:broken,:source,:note)
            """,
            r,
        )
    conn.execute(
        "INSERT INTO meta(k, v) VALUES('seed_version', ?) "
        "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
        (SEED_VERSION,),
    )
    conn.execute(
        "INSERT INTO audit_log(action, message) VALUES('seed', ?)",
        (f"载入样例数据：{len(pairs)} 个产线对、{len(rows)} 条报数",),
    )
    conn.commit()
    return len(rows)


def is_database_empty(conn) -> bool:
    row = conn.execute("SELECT COUNT(*) AS c FROM report").fetchone()
    return int(row["c"]) == 0


def main() -> None:
    """``python -m app.seed`` : create schema and seed sample if empty."""
    from .db import connect, init_db, resolve_db_path

    path = resolve_db_path()
    init_db(path)
    conn = connect(path)
    try:
        if is_database_empty(conn):
            n = seed_sample_data(conn)
            print(f"seeded {n} sample report rows into {path}")
        else:
            print(f"database not empty, skipping seed: {path}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
