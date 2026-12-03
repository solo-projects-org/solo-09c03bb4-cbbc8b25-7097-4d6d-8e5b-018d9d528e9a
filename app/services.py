"""Application services: valid-record assembly, analysis, imports and writes."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

from .seed import seed_sample_data
from .stats import ALPHA, TailAccumulator, exact_upper_tail
from .validation import (
    ValidationError,
    map_header,
    normalize_pair_code,
    normalize_side,
    parse_broken,
    parse_report_date,
)

# ---------------------------------------------------------------------------
# Incremental analysis state (keyed by absolute SQLite path)
# ---------------------------------------------------------------------------
#
# The first review builds both exact subset-sum DPs in full.  Afterwards the
# state below keeps the coefficient arrays for both exchange schemes and
# applies every committed single-report change by removing the old unit and
# adding the new one in place.  A change costs O(current sum span) per scheme,
# not a rebuild, and a batch of edits is simply replayed in order.
#
# A report write does not touch the state synchronously: it appends a pending
# change after its transaction commits.  The next review replays pending
# changes and checks the resulting slot table against the database, so a
# rolled-back / failed batch can never leak into the judgment.

_STATES: dict[str, "_AnalysisState"] = {}
_STATE_LOCK = threading.RLock()


@dataclass(frozen=True)
class _Change:
    pair_code: str
    report_date: str
    side: str
    old_broken: Optional[int]
    new_broken: Optional[int]
    old_id: Optional[int] = None
    new_id: Optional[int] = None


@dataclass
class _AnalysisState:
    rows: dict[tuple[str, str], dict[str, Optional[tuple[int, int]]]]
    pair_totals: dict[str, dict[str, int]]
    day_acc: TailAccumulator
    pair_acc: TailAccumulator
    report_rows: int
    pending: list[_Change] = field(default_factory=list)
    p_results: Optional[tuple[Any, Any]] = None

    # -- construction -----------------------------------------------------
    @classmethod
    def from_rows(
        cls,
        rows: dict[tuple[str, str], dict[str, Optional[tuple[int, int]]]],
    ) -> "_AnalysisState":
        pair_totals: dict[str, dict[str, int]] = {}
        day_deltas: list[int] = []
        for (pair_code, _day), slot in rows.items():
            test = slot["test"]
            control = slot["control"]
            if test is None or control is None:
                continue
            delta = control[1] - test[1]
            day_deltas.append(delta)
            pt = pair_totals.setdefault(pair_code, {
                "complete_days": 0, "control_total": 0, "test_total": 0})
            pt["complete_days"] += 1
            pt["control_total"] += control[1]
            pt["test_total"] += test[1]
        pair_deltas = [pt["control_total"] - pt["test_total"]
                       for pt in pair_totals.values()]
        return cls(
            rows=rows,
            pair_totals=pair_totals,
            day_acc=TailAccumulator.from_values(day_deltas),
            pair_acc=TailAccumulator.from_values(pair_deltas),
            report_rows=sum(
                1 for slot in rows.values()
                for entry in slot.values() if entry is not None),
        )

    # -- incremental application -----------------------------------------
    def _pair_diff(self, pair_code: str) -> Optional[int]:
        pt = self.pair_totals.get(pair_code)
        if pt is None or pt["complete_days"] == 0:
            return None
        return int(pt["control_total"]) - int(pt["test_total"])

    def apply(self, change: _Change) -> None:
        """Apply one committed insert / correction / delete to the state."""
        key = (change.pair_code, change.report_date)
        slot = self.rows.get(key)
        if slot is None:
            slot = {"test": None, "control": None}
            self.rows[key] = slot

        side = change.side
        old_entry = slot[side]

        # Replaying a change that is already reflected (e.g. a stale queue
        # entry after a concurrent rebuild) must be a no-op.
        if change.new_broken is None:
            if old_entry is None:
                return
        else:
            # A correction that lands on the same value/id is a no-op.
            if (old_entry is not None and old_entry[1] == int(change.new_broken)
                    and change.new_id is not None and old_entry[0] == int(change.new_id)):
                return

        old_complete = slot["test"] is not None and slot["control"] is not None

        # Exact old / new paired-day contribution, before mutating the slot.
        old_delta = None
        if old_complete:
            assert slot["test"] is not None and slot["control"] is not None
            old_delta = slot["control"][1] - slot["test"][1]

        if change.new_broken is None:
            assert old_entry is not None
            slot[side] = None
            self.report_rows -= 1
        else:
            slot[side] = (int(change.new_id or 0), int(change.new_broken))
            if old_entry is None:
                self.report_rows += 1

        new_complete = slot["test"] is not None and slot["control"] is not None
        new_delta = None
        if new_complete:
            assert slot["test"] is not None and slot["control"] is not None
            new_delta = slot["control"][1] - slot["test"][1]

        # Paired-day exchange scheme: the slot enters / leaves / changes.
        if old_complete and new_complete:
            self.day_acc.replace(old_delta, new_delta)
        elif old_complete:
            self.day_acc.remove(old_delta)
        elif new_complete:
            self.day_acc.add(new_delta)

        # Whole-pair exchange scheme: pair total enters / leaves / changes.
        pair_code = change.pair_code
        old_pair_diff = self._pair_diff(pair_code)
        pt = self.pair_totals.get(pair_code)
        if old_complete and new_complete:
            # Both sides stay present: only the edited side's value moves.
            assert pt is not None
            assert old_entry is not None and slot[side] is not None
            delta_side = slot[side][1] - old_entry[1]
            if side == "control":
                pt["control_total"] += delta_side
            else:
                pt["test_total"] += delta_side
        elif old_complete:
            # The edited side left the complete batch: drop both sides.
            assert pt is not None
            for s in ("test", "control"):
                entry = old_entry if s == side else slot[s]
                if entry is not None:
                    if s == "control":
                        pt["control_total"] -= entry[1]
                    else:
                        pt["test_total"] -= entry[1]
            pt["complete_days"] -= 1
        elif new_complete:
            # The edited side completed the day: take in both sides.
            pt = self.pair_totals.setdefault(pair_code, {
                "complete_days": 0, "control_total": 0, "test_total": 0})
            for s in ("test", "control"):
                entry = slot[s]
                assert entry is not None
                if s == "control":
                    pt["control_total"] += entry[1]
                else:
                    pt["test_total"] += entry[1]
            pt["complete_days"] += 1
        new_pair_diff = self._pair_diff(pair_code)

        if old_pair_diff is not None and new_pair_diff is not None:
            self.pair_acc.replace(old_pair_diff, new_pair_diff)
        elif old_pair_diff is not None:
            self.pair_acc.remove(old_pair_diff)
        elif new_pair_diff is not None:
            self.pair_acc.add(new_pair_diff)

        if pt is not None and pt["complete_days"] == 0:
            self.pair_totals.pop(pair_code, None)
        if slot["test"] is None and slot["control"] is None:
            self.rows.pop(key, None)

        self.p_results = None

    def analysis_p_results(self) -> tuple[Any, Any]:
        if self.p_results is None:
            self.p_results = (self.day_acc.result(), self.pair_acc.result())
        return self.p_results


def invalidate_analysis(db_path: Optional[str] = None) -> None:
    """Drop cached/incremental analysis state (after clear / reseed / schema
    replacing writes).  Ordinary report writes do not call this: they append
    an incremental change instead."""
    with _STATE_LOCK:
        if db_path is None:
            _STATES.clear()
        else:
            _STATES.pop(db_path, None)


def _note_change(db_path: Optional[str], change: _Change) -> None:
    """Queue one committed report change for incremental replay."""
    if not db_path:
        return
    with _STATE_LOCK:
        state = _STATES.get(db_path)
        if state is not None:
            state.pending.append(change)


def _rows_from_db(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Optional[tuple[int, int]]]]:
    rows: dict[tuple[str, str], dict[str, Optional[tuple[int, int]]]] = {}
    for r in conn.execute(
            "SELECT id, pair_code, report_date, side, broken FROM report"):
        slot = rows.setdefault((r["pair_code"], r["report_date"]),
                               {"test": None, "control": None})
        slot[r["side"]] = (int(r["id"]), int(r["broken"]))
    return rows


def _state_for(conn: sqlite3.Connection, db_path: str) -> _AnalysisState:
    state = _STATES.get(db_path)
    if state is None:
        state = _AnalysisState.from_rows(_rows_from_db(conn))
        _STATES[db_path] = state
        return state
    if state.pending:
        try:
            for change in state.pending:
                state.apply(change)
            state.pending.clear()
        except Exception:
            # A queued change did not match this state (e.g. a concurrent
            # rebuild).  Discard the queue and rebuild from committed rows
            # rather than trust a half-applied replay.
            state.pending.clear()
            state = _AnalysisState.from_rows(_rows_from_db(conn))
            _STATES[db_path] = state
            return state
    if state.rows != _rows_from_db(conn):
        # External writes (or a failed batch that slipped past rollback):
        # fall back to a full rebuild so the judgment always follows the
        # committed reports.
        state = _AnalysisState.from_rows(_rows_from_db(conn))
        _STATES[db_path] = state
    return state


def analysis_state_stats(db_path: str) -> Optional[dict[str, Any]]:
    """Observability for the incremental exact DPs (used by self-tests)."""
    with _STATE_LOCK:
        state = _STATES.get(db_path)
        if state is None:
            return None
        return {
            "pending": len(state.pending),
            "report_rows": state.report_rows,
            "daily_span": state.day_acc.span,
            "daily_last_ops": state.day_acc.last_ops,
            "daily_total_ops": state.day_acc.total_ops,
            "pair_span": state.pair_acc.span,
            "pair_last_ops": state.pair_acc.last_ops,
            "pair_total_ops": state.pair_acc.total_ops,
            "complete_days": state.day_acc.result().n_units,
        }


def get_analysis(conn: sqlite3.Connection, db_path: Optional[str] = None) -> dict[str, Any]:
    """Return the analysis dict.

    With a DB path, the exact DPs are kept between requests and updated
    incrementally; without one, a plain full computation is returned.
    """
    if not db_path:
        return compute_analysis(conn)
    with _STATE_LOCK:
        state = _state_for(conn, db_path)
        return _analysis_from_state(state, conn)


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


def _pair_meta(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        r["code"]: r
        for r in conn.execute("SELECT code, line_a, line_b FROM pair").fetchall()
    }


def _assemble(
    *,
    rows: dict[tuple[str, str], dict[str, Optional[tuple[int, int]]]],
    pair_totals: dict[str, dict[str, int]],
    p_results: Optional[tuple[Any, Any]],
    report_rows: int,
    pair_meta: dict[str, sqlite3.Row],
) -> dict[str, Any]:
    """Render the public analysis dict (same shape for full and incremental)."""
    all_keys = sorted(rows, key=lambda k: (natural_key(k[0]), k[1]))
    complete_keys = [
        k for k in all_keys
        if rows[k]["test"] is not None and rows[k]["control"] is not None
    ]

    incomplete: list[dict[str, Any]] = []
    for key in all_keys:
        slot = rows[key]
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
                "present_broken": present[1] if present else None,
                "present_id": present[0] if present else None,
            })

    base: dict[str, Any] = {
        "alpha": ALPHA,
        "report_rows": report_rows,
        "slot_count": len(rows),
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

    control_total = 0
    test_total = 0
    pair_map: dict[str, dict[str, Any]] = {}
    for pair_code, day in complete_keys:
        slot = rows[(pair_code, day)]
        c_entry = slot["control"]
        t_entry = slot["test"]
        assert c_entry is not None and t_entry is not None
        c, t = c_entry[1], t_entry[1]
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
        pm["diff"] += c - t

    pair_codes = sorted(pair_map, key=natural_key)

    if p_results is None:
        daily_res = exact_upper_tail([
            rows[(pc, day)]["control"][1] - rows[(pc, day)]["test"][1]
            for pc, day in complete_keys])
        pair_res = exact_upper_tail(
            pair_totals[code]["control_total"] - pair_totals[code]["test_total"]
            for code in pair_codes)
    else:
        daily_res, pair_res = p_results
    observed = daily_res.observed
    assert observed == pair_res.observed, "both schemes must share the same D"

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


def _analysis_from_state(state: _AnalysisState,
                         conn: sqlite3.Connection) -> dict[str, Any]:
    return _assemble(
        rows=state.rows,
        pair_totals=state.pair_totals,
        p_results=state.analysis_p_results(),
        report_rows=state.report_rows,
        pair_meta=_pair_meta(conn),
    )


def compute_analysis(conn: sqlite3.Connection) -> dict[str, Any]:
    """Full, stateless review computation (also the independent reference for
    the incremental state)."""
    state = _AnalysisState.from_rows(_rows_from_db(conn))
    return _analysis_from_state(state, conn)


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
                 source: str = "manual",
                 db_path: Optional[str] = None) -> dict[str, Any]:
    """Validate and persist one supplementary/correction report.

    Invalid payloads raise ``ValidationError`` and write nothing (the caller
    records a rejection audit row).  On success the committed change is queued
    for incremental DP replay, so the next review costs O(sum span) per
    scheme instead of a rebuild.
    """
    rec = validate_report_payload(data)
    rid, action, old = upsert_report_row(conn, source=source, **rec)
    conn.commit()
    if action == "insert":
        _note_change(db_path, _Change(
            rec["pair_code"], rec["report_date"], rec["side"],
            None, rec["broken"], None, rid))
    elif action == "update":
        _note_change(db_path, _Change(
            rec["pair_code"], rec["report_date"], rec["side"],
            old, rec["broken"], rid, rid))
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
                    source: str = "csv",
                    db_path: Optional[str] = None,
                    _fail_after: Optional[int] = None) -> dict[str, Any]:
    """Import CSV text as one atomic batch.

    Valid rows are upserted; invalid rows are skipped and reported.  The
    whole batch is committed together: the review judgment follows the
    committed report set, so a mid-batch failure rolls every row back and
    leaves the previous counts and p-values untouched.  Pending incremental
    changes are queued only after the commit succeeds.

    ``_fail_after`` is a test hook: after that many upserts have been applied
    to the transaction, raise a simulated write failure so the rollback path
    can be exercised end-to-end.
    """
    records, errors = parse_csv_text(text)
    inserted = updated = unchanged = 0
    pairs_seen: set[str] = set()
    changes: list[_Change] = []
    try:
        for index, rec in enumerate(records, start=1):
            if _fail_after is not None and index > _fail_after:
                raise sqlite3.OperationalError(
                    f"simulated CSV batch write failure after row {_fail_after}")
            pairs_seen.add(rec["pair_code"])
            rid, action, old = upsert_report_row(conn, source=source, **rec)
            if action == "insert":
                inserted += 1
                changes.append(_Change(
                    rec["pair_code"], rec["report_date"], rec["side"],
                    None, rec["broken"], None, rid))
            elif action == "update":
                updated += 1
                changes.append(_Change(
                    rec["pair_code"], rec["report_date"], rec["side"],
                    old, rec["broken"], rid, rid))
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

    for change in changes:
        _note_change(db_path, change)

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


def import_csv_bytes(conn: sqlite3.Connection, data: bytes,
                     db_path: Optional[str] = None,
                     _fail_after: Optional[int] = None) -> dict[str, Any]:
    return import_csv_text(conn, _decode_csv_bytes(data), db_path=db_path,
                           _fail_after=_fail_after)


# ---------------------------------------------------------------------------
# Delete / reset / reseed
# ---------------------------------------------------------------------------

def delete_report(conn: sqlite3.Connection, report_id: int,
                  db_path: Optional[str] = None) -> bool:
    row = conn.execute("SELECT * FROM report WHERE id=?", (report_id,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM report WHERE id=?", (report_id,))
    _audit(conn, "delete", pair_code=row["pair_code"], report_date=row["report_date"],
           side=row["side"], old_broken=row["broken"],
           message=f"删除报数 id={report_id}（{row['pair_code']} {row['report_date']} {row['side']}={row['broken']}）")
    conn.commit()
    _note_change(db_path, _Change(
        row["pair_code"], row["report_date"], row["side"],
        int(row["broken"]), None, int(row["id"]), None))
    return True


def clear_all_data(conn: sqlite3.Connection,
                   db_path: Optional[str] = None) -> None:
    conn.execute("DELETE FROM report")
    conn.execute("DELETE FROM pair")
    conn.execute("DELETE FROM audit_log")
    conn.execute("DELETE FROM meta")
    conn.execute(
        "INSERT INTO audit_log(action, message) VALUES('clear', '清空全部报数与产线对数据')"
    )
    conn.commit()
    invalidate_analysis(db_path)


def reseed_sample(conn: sqlite3.Connection,
                  db_path: Optional[str] = None) -> int:
    clear_all_data(conn, db_path)
    n = seed_sample_data(conn)
    invalidate_analysis(db_path)
    return n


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
