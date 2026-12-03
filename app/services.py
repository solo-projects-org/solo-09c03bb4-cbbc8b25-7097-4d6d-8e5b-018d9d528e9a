"""Application services: valid-record assembly, analysis, imports and writes."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from typing import Any, Optional

from .seed import seed_sample_data
from .stats import ALPHA, exact_upper_tail
from .validation import (
    ValidationError,
    map_header,
    normalize_pair_code,
    normalize_side,
    parse_broken,
    parse_report_date,
)

# ---------------------------------------------------------------------------
# Analysis cache (keyed by absolute SQLite path; invalidated on every write)
# ---------------------------------------------------------------------------

_ANALYSIS_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}


def invalidate_analysis(db_path: Optional[str] = None) -> None:
    if db_path is None:
        _ANALYSIS_CACHE.clear()
    else:
        _ANALYSIS_CACHE.pop(db_path, None)


def _signature(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT pair_code, report_date, side, broken FROM report "
        "ORDER BY pair_code, report_date, side"
    ).fetchall()
    payload = json.dumps([tuple(r) for r in rows], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_analysis(conn: sqlite3.Connection, db_path: Optional[str] = None) -> dict[str, Any]:
    """Return the analysis dict, memoized on the full report snapshot."""
    key = db_path or f"conn:{id(conn)}"
    sig = _signature(conn)
    cached = _ANALYSIS_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    result = compute_analysis(conn)
    _ANALYSIS_CACHE[key] = (sig, result)
    return result


def natural_key(code: str) -> list[Any]:
    """Sort pair codes with embedded numbers numerically (P2 before P10)."""
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", str(code)) if part != ""]


def _serialize_result(res, method: str, label: str) -> dict[str, Any]:
    return {
        "method": method,
        "label": label,
        "observed": res.observed,
        "units": res.n_units,
        "nonzero_units": res.n_nonzero,
        "tail_count": res.tail_count,
        "total_count": res.total_count,
        "p_exact": f"{res.p.numerator}/{res.p.denominator}",
        "p": res.p_float,
        "p_decimal": res.p_decimal,
        "significant": res.significant_at(ALPHA),
        "alpha": ALPHA,
        "tail_rule": "D* >= D_observed（含等于实测差）",
    }


def compute_analysis(conn: sqlite3.Connection) -> dict[str, Any]:
    """Build the review result from the same valid paired-day batch for both
    exchange algorithms."""
    rows = conn.execute(
        "SELECT id, pair_code, report_date, side, broken, source FROM report"
    ).fetchall()

    # slot[(pair, date)] = {"test": Row|None, "control": Row|None}
    slots: dict[tuple[str, str], dict[str, Optional[sqlite3.Row]]] = {}
    for r in rows:
        slot = slots.setdefault((r["pair_code"], r["report_date"]),
                                {"test": None, "control": None})
        slot[r["side"]] = r

    all_keys = sorted(slots, key=lambda k: (natural_key(k[0]), k[1]))
    complete_keys = [
        k for k in all_keys
        if slots[k]["test"] is not None and slots[k]["control"] is not None
    ]

    incomplete: list[dict[str, Any]] = []
    for key in all_keys:
        slot = slots[key]
        if slot["test"] is None or slot["control"] is None:
            if slot["test"] is None:
                missing, present_side = "test", "control"
            else:
                missing, present_side = "control", "test"
            present = slot[present_side]
            incomplete.append({
                "pair_code": key[0],
                "report_date": key[1],
                "missing_side": missing,
                "present_side": present_side,
                "present_broken": present["broken"] if present else None,
                "present_id": present["id"] if present else None,
            })

    base: dict[str, Any] = {
        "alpha": ALPHA,
        "report_rows": len(rows),
        "slot_count": len(slots),
        "incomplete_count": len(incomplete),
        "incomplete": incomplete,
        "complete_keys": [[pc, day] for pc, day in complete_keys],
    }

    if not complete_keys:
        return {
            **base,
            "reviewable": False,
            "reason": "no_complete_paired_day",
            "message": "无法复核：尚没有“同对同日试验侧与对照侧都已报数”的完整配对日。",
            "complete_days": 0,
            "pair_count": 0,
            "all_pair_count": 0,
            "control_total": 0,
            "test_total": 0,
            "observed_diff": 0,
            "trial_flag": False,
            "status": "no_complete_day",
            "pair_swap": None,
            "daily_swap": None,
            "pairs": [],
        }

    day_deltas: list[int] = []
    pair_map: dict[str, dict[str, Any]] = {}
    control_total = 0
    test_total = 0

    for pair_code, day in complete_keys:
        slot = slots[(pair_code, day)]
        c_row = slot["control"]
        t_row = slot["test"]
        assert c_row is not None and t_row is not None
        c = int(c_row["broken"])
        t = int(t_row["broken"])
        delta = c - t
        day_deltas.append(delta)
        control_total += c
        test_total += t
        pm = pair_map.setdefault(pair_code, {
            "pair_code": pair_code,
            "complete_days": 0,
            "control_total": 0,
            "test_total": 0,
            "diff": 0,
        })
        pm["complete_days"] += 1
        pm["control_total"] += c
        pm["test_total"] += t
        pm["diff"] += delta

    pair_codes = sorted(pair_map, key=natural_key)
    pair_deltas = [int(pair_map[code]["diff"]) for code in pair_codes]

    daily_res = exact_upper_tail(day_deltas)
    pair_res = exact_upper_tail(pair_deltas)
    observed = daily_res.observed
    assert observed == pair_res.observed, "both schemes must share the same D"

    pair_meta = {
        r["code"]: r
        for r in conn.execute("SELECT code, line_a, line_b FROM pair").fetchall()
    }
    pair_rows: list[dict[str, Any]] = []
    for code in pair_codes:
        pm = pair_map[code]
        meta_row = pair_meta.get(code)
        pm["line_a"] = meta_row["line_a"] if meta_row else None
        pm["line_b"] = meta_row["line_b"] if meta_row else None
        pair_rows.append(pm)

    daily_sig = daily_res.significant_at(ALPHA)
    pair_sig = pair_res.significant_at(ALPHA)
    trial_flag = daily_sig and not pair_sig
    if trial_flag:
        status = "flag_daily_only"
    elif daily_sig and pair_sig:
        status = "both_significant"
    elif pair_sig and not daily_sig:
        status = "pair_only_significant"
    else:
        status = "not_significant"

    return {
        **base,
        "reviewable": True,
        "status": status,
        "trial_flag": trial_flag,
        "complete_days": len(complete_keys),
        "pair_count": len(pair_codes),
        "all_pair_count": len(pair_meta),
        "control_total": control_total,
        "test_total": test_total,
        "observed_diff": observed,
        "pair_swap": _serialize_result(
            pair_res, "whole_pair", "整对交换（每对整体交换试验/对照）"),
        "daily_swap": _serialize_result(
            daily_res, "within_pair_day", "对内每天独立交换"),
        "pairs": pair_rows,
    }


# ---------------------------------------------------------------------------
# Validation / writing
# ---------------------------------------------------------------------------

def validate_report_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a report payload (form or JSON). Raises ValidationError."""
    return {
        "pair_code": normalize_pair_code(data.get("pair_code")),
        "report_date": parse_report_date(data.get("report_date")),
        "side": normalize_side(data.get("side")),
        "broken": parse_broken(data.get("broken")),
        "note": (str(data["note"]).strip() or None) if data.get("note") else None,
    }


def _audit(conn: sqlite3.Connection, action: str, **fields: Any) -> None:
    conn.execute(
        """
        INSERT INTO audit_log(action, pair_code, report_date, side,
                              old_broken, new_broken, message)
        VALUES (:action,:pair_code,:report_date,:side,
                :old_broken,:new_broken,:message)
        """,
        {
            "action": action,
            "pair_code": fields.get("pair_code"),
            "report_date": fields.get("report_date"),
            "side": fields.get("side"),
            "old_broken": fields.get("old_broken"),
            "new_broken": fields.get("new_broken"),
            "message": fields.get("message"),
        },
    )


def upsert_report_row(
    conn: sqlite3.Connection,
    *,
    pair_code: str,
    report_date: str,
    side: str,
    broken: int,
    source: str = "manual",
    note: Optional[str] = None,
) -> tuple[int, str, Optional[int]]:
    """Insert or correct the unique (pair, date, side) report.

    Returns ``(report_id, action, old_broken)`` where action is one of
    ``insert`` / ``update`` / ``unchanged``.
    """
    conn.execute("INSERT OR IGNORE INTO pair(code) VALUES (?)", (pair_code,))
    existing = conn.execute(
        "SELECT id, broken FROM report WHERE pair_code=? AND report_date=? AND side=?",
        (pair_code, report_date, side),
    ).fetchone()

    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO report(pair_code, report_date, side, broken, source, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pair_code, report_date, side, broken, source, note),
        )
        rid = int(cur.lastrowid)
        _audit(conn, "insert", pair_code=pair_code, report_date=report_date,
               side=side, new_broken=broken,
               message=f"新增报数 {pair_code} {report_date} {side}={broken}")
        return rid, "insert", None

    rid = int(existing["id"])
    old_broken = int(existing["broken"])
    if old_broken == broken:
        return rid, "unchanged", old_broken

    conn.execute(
        """
        UPDATE report
           SET broken=?, source=?, note=COALESCE(?, note),
               updated_at=datetime('now','localtime')
         WHERE id=?
        """,
        (broken, source, note, rid),
    )
    _audit(conn, "update", pair_code=pair_code, report_date=report_date,
           side=side, old_broken=old_broken, new_broken=broken,
           message=f"更正报数 {pair_code} {report_date} {side}: {old_broken} -> {broken}")
    return rid, "update", old_broken


def submit_report(conn: sqlite3.Connection, data: dict[str, Any],
                 source: str = "manual") -> dict[str, Any]:
    """Validate and persist one supplementary/correction report.

    Invalid payloads raise ``ValidationError`` and write nothing (the caller
    records a rejection audit row).
    """
    rec = validate_report_payload(data)
    rid, action, old = upsert_report_row(conn, source=source, **rec)
    conn.commit()
    return {"id": rid, "action": action, "old_broken": old, "record": rec}


def log_rejection(conn: sqlite3.Connection, raw: dict[str, Any],
                  error: ValidationError) -> None:
    _audit(
        conn, "reject",
        pair_code=raw.get("pair_code") if isinstance(raw, dict) else None,
        report_date=raw.get("report_date") if isinstance(raw, dict) else None,
        side=raw.get("side") if isinstance(raw, dict) else None,
        new_broken=raw.get("broken") if isinstance(raw, dict) else None,
        message=f"无效补报退回（{error.field}）：{error.message}",
    )
    conn.commit()


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = ("pair_code", "report_date", "side", "broken")
CANONICAL_LABELS = {
    "pair_code": "产线对",
    "report_date": "日期",
    "side": "试验或对照侧",
    "broken": "破袋件数",
}


class CsvFormatError(ValueError):
    pass


def _decode_csv_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_csv_text(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse CSV text into normalized valid records and per-row errors."""
    if text and text.startswith("﻿"):
        text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CsvFormatError("CSV 内容为空或缺少表头行")

    header_to_field: dict[str, str] = {}
    for header in reader.fieldnames:
        if header is None:
            continue
        field = map_header(header)
        if field is not None and field not in header_to_field.values():
            header_to_field[header] = field

    missing = [f for f in REQUIRED_FIELDS if f not in header_to_field.values()]
    if missing:
        wanted = "、".join(CANONICAL_LABELS[f] for f in missing)
        raise CsvFormatError(
            f"CSV 缺少必需列：{wanted}。支持的表头示例："
            "产线对,日期,试验或对照侧,破袋件数"
        )

    field_header = {field: header for header, field in header_to_field.items()}
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for line_no, row in enumerate(reader, start=2):
        raw = {f: (row.get(field_header[f]) if field_header.get(f) else None)
               for f in REQUIRED_FIELDS}
        # DictReader may park extra/unkeyed columns under None.
        try:
            rec = validate_report_payload(raw)
        except ValidationError as e:
            errors.append({
                "row": line_no,
                "field": e.field,
                "message": e.message,
                "raw": {k: (str(v) if v is not None else "") for k, v in raw.items()},
            })
            continue
        records.append(rec)

    return records, errors


def import_csv_text(conn: sqlite3.Connection, text: str,
                    source: str = "csv") -> dict[str, Any]:
    """Import CSV text. Valid rows are upserted; invalid rows are skipped and
    reported. Invalid rows never block the valid batch."""
    records, errors = parse_csv_text(text)
    inserted = updated = unchanged = 0
    pairs_seen: set[str] = set()
    try:
        for rec in records:
            pairs_seen.add(rec["pair_code"])
            _rid, action, _old = upsert_report_row(
                conn, source=source, **rec)
            if action == "insert":
                inserted += 1
            elif action == "update":
                updated += 1
            else:
                unchanged += 1
        _audit(
            conn, "import",
            message=(f"CSV 导入：有效 {len(records)} 行（新增 {inserted}，"
                     f"更正 {updated}，无变化 {unchanged}），退回无效行 {len(errors)}"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "ok": True,
        "valid_rows": len(records),
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": len(errors),
        "errors": errors,
        "pairs": sorted(pairs_seen, key=natural_key),
    }


def import_csv_bytes(conn: sqlite3.Connection, data: bytes) -> dict[str, Any]:
    return import_csv_text(conn, _decode_csv_bytes(data))


# ---------------------------------------------------------------------------
# Delete / reset / reseed
# ---------------------------------------------------------------------------

def delete_report(conn: sqlite3.Connection, report_id: int) -> bool:
    row = conn.execute("SELECT * FROM report WHERE id=?", (report_id,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM report WHERE id=?", (report_id,))
    _audit(conn, "delete", pair_code=row["pair_code"], report_date=row["report_date"],
           side=row["side"], old_broken=row["broken"],
           message=f"删除报数 id={report_id}（{row['pair_code']} {row['report_date']} {row['side']}={row['broken']}）")
    conn.commit()
    return True


def clear_all_data(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM report")
    conn.execute("DELETE FROM pair")
    conn.execute("DELETE FROM audit_log")
    conn.execute("DELETE FROM meta")
    conn.execute(
        "INSERT INTO audit_log(action, message) VALUES('clear', '清空全部报数与产线对数据')"
    )
    conn.commit()


def reseed_sample(conn: sqlite3.Connection) -> int:
    clear_all_data(conn)
    return seed_sample_data(conn)


def list_reports(conn: sqlite3.Connection, pair_code: Optional[str] = None,
                 report_date: Optional[str] = None,
                 limit: Optional[int] = None) -> list[dict[str, Any]]:
    sql = ("SELECT r.*, p.line_a, p.line_b FROM report r "
           "LEFT JOIN pair p ON p.code = r.pair_code WHERE 1=1")
    args: list[Any] = []
    if pair_code:
        sql += " AND r.pair_code=?"
        args.append(pair_code)
    if report_date:
        sql += " AND r.report_date=?"
        args.append(report_date)
    sql += " ORDER BY r.report_date DESC, r.pair_code, r.side"
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def list_pairs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = [dict(r) for r in conn.execute(
        "SELECT code, line_a, line_b, created_at FROM pair"
    ).fetchall()]
    rows.sort(key=lambda p: natural_key(p["code"]))
    return rows
