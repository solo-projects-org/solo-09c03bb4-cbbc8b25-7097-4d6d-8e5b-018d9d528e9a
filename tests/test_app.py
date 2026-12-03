"""Web / service layer tests: filtering, validation, recompute, import,
flag marking and the no-complete-day state."""

import io

import pytest


# ---------------------------------------------------------------------------
# Sample dataset / flag
# ---------------------------------------------------------------------------

def test_seed_sample_triggers_required_flag(seeded_client):
    a = seeded_client.get("/api/analysis").get_json()
    assert a["reviewable"] is True
    assert a["status"] == "flag_daily_only"
    assert a["trial_flag"] is True
    assert a["complete_days"] == 300
    assert a["pair_count"] == 10
    assert a["report_rows"] == 606
    assert a["incomplete_count"] == 6

    pair = a["pair_swap"]
    day = a["daily_swap"]
    # The exact condition from the task, checked with exact fractions.
    assert day["significant"] is True
    assert pair["significant"] is False
    assert day["tail_count"] * 20 <= day["total_count"]          # p_day <= 0.05
    assert pair["tail_count"] * 100 > pair["total_count"] * 5    # p_pair > 0.05
    # Both algorithms share the same observed statistic and valid batch.
    assert day["observed"] == pair["observed"] == a["observed_diff"]
    assert a["observed_diff"] == 133
    assert pair["units"] == 10
    assert day["units"] == 300


def test_index_page_renders_flag_and_p_values(seeded_client):
    html = seeded_client.get("/").get_data(as_text=True)
    assert "试报标记" in html
    assert 'id="trial-flag"' in html
    assert "整对交换（配对随机化口径）" in html
    assert "对内每天独立交换" in html
    assert "0.241211" in html and "0.000314" in html
    # 600 included rows + 6 excluded one-sided rows.
    assert html.count("已纳入") >= 600
    assert html.count("未纳入·单侧") == 6


def test_import_page_and_template(seeded_client):
    assert seeded_client.get("/import").status_code == 200
    tpl = seeded_client.get("/import/template.csv")
    assert tpl.status_code == 200
    assert "产线对" in tpl.get_data(as_text=True)
    assert "text/csv" in tpl.mimetype


# ---------------------------------------------------------------------------
# No complete paired day -> cannot review
# ---------------------------------------------------------------------------

def test_empty_database_shows_cannot_review(client):
    a = client.get("/api/analysis").get_json()
    assert a["reviewable"] is False
    assert a["reason"] == "no_complete_paired_day"
    page = client.get("/").get_data(as_text=True)
    assert "无法复核" in page
    assert 'id="cannot-review"' in page


def test_one_sided_rows_are_excluded(client):
    # Only a test-side row exists for P1 / 2026-01-01.
    r = client.post("/api/reports", json={
        "pair_code": "P1", "report_date": "2026-01-01",
        "side": "test", "broken": 5})
    assert r.status_code == 201
    a = client.get("/api/analysis").get_json()
    assert a["reviewable"] is False
    assert a["incomplete_count"] == 1
    assert a["incomplete"][0]["missing_side"] == "control"


# ---------------------------------------------------------------------------
# Validation / rejection keeps original records and judgments
# ---------------------------------------------------------------------------

INVALID_PAYLOADS = [
    {"pair_code": "P1", "report_date": "2026-01-01", "side": "test", "broken": 101},
    {"pair_code": "P1", "report_date": "2026-01-01", "side": "test", "broken": -1},
    {"pair_code": "P1", "report_date": "2026-01-01", "side": "test", "broken": 12.5},
    {"pair_code": "P1", "report_date": "2026-01-01", "side": "test", "broken": "abc"},
    {"pair_code": "P1", "report_date": "bad-date", "side": "test", "broken": 5},
    {"pair_code": "P1", "report_date": "2026-01-01", "side": "unknown", "broken": 5},
    {"pair_code": "", "report_date": "2026-01-01", "side": "test", "broken": 5},
]


@pytest.mark.parametrize("payload", INVALID_PAYLOADS)
def test_api_invalid_rejected_without_write(client, payload):
    before = client.get("/api/analysis").get_json()
    r = client.post("/api/reports", json=payload)
    assert r.status_code == 400
    body = r.get_json()
    assert body["ok"] is False and body["errors"][0]["message"]
    after = client.get("/api/analysis").get_json()
    assert after == before  # nothing changed (empty DB stays un-reviewable)


def test_invalid_manual_form_returns_page_and_keeps_judgment(seeded_client):
    before = seeded_client.get("/api/analysis").get_json()
    r = seeded_client.post("/reports/upsert", data={
        "pair_code": "P01", "report_date": "2026-11-01",
        "side": "control", "broken": "999"})
    assert r.status_code == 400
    assert "无效补报已退回" in r.get_data(as_text=True)
    after = seeded_client.get("/api/analysis").get_json()
    assert after["observed_diff"] == before["observed_diff"]
    assert after["pair_swap"]["tail_count"] == before["pair_swap"]["tail_count"]
    assert after["daily_swap"]["tail_count"] == before["daily_swap"]["tail_count"]
    # Original value untouched.
    rows = seeded_client.get("/api/reports?pair=P01&date=2026-11-01").get_json()["reports"]
    control = [x for x in rows if x["side"] == "control"][0]
    assert control["broken"] == before_p01_control(seeded_client)


def before_p01_control(client):
    rows = client.get("/api/reports?pair=P01&date=2026-11-01").get_json()["reports"]
    return [x for x in rows if x["side"] == "control"][0]["broken"]


# ---------------------------------------------------------------------------
# Valid supplement / correction recomputes both p-values from same batch
# ---------------------------------------------------------------------------

def test_supplement_then_correction_recomputes(client):
    # Complete one day: control=5, test=2 -> delta=3 -> both schemes p=1/2.
    r1 = client.post("/api/reports", json={
        "pair_code": "PA", "report_date": "2026-02-01", "side": "test", "broken": 2})
    r2 = client.post("/api/reports", json={
        "pair_code": "PA", "report_date": "2026-02-01", "side": "control", "broken": 5})
    assert (r1.status_code, r2.status_code) == (201, 201)

    a = client.get("/api/analysis").get_json()
    assert a["reviewable"] is True
    assert a["complete_days"] == 1 and a["pair_count"] == 1
    assert a["observed_diff"] == 3
    assert a["pair_swap"]["p_exact"] == "1/2"
    assert a["daily_swap"]["p_exact"] == "1/2"

    # Correct control 5 -> 9 (delta 3 -> 7); both results must move together.
    rc = client.post("/api/reports", json={
        "pair_code": "PA", "report_date": "2026-02-01", "side": "control", "broken": 9})
    assert rc.status_code == 200 and rc.get_json()["action"] == "update"
    a2 = client.get("/api/analysis").get_json()
    assert a2["observed_diff"] == 7
    assert a2["pair_swap"]["p_exact"] == "1/2"  # one unit: still 1/2
    assert a2["daily_swap"]["p_exact"] == "1/2"

    # Rejected correction must not alter the stored 9.
    bad = client.post("/api/reports", json={
        "pair_code": "PA", "report_date": "2026-02-01", "side": "control", "broken": 101})
    assert bad.status_code == 400
    rows = client.get("/api/reports?pair=PA&date=2026-02-01").get_json()["reports"]
    assert [x for x in rows if x["side"] == "control"][0]["broken"] == 9


def test_delete_report_recomputes(client):
    client.post("/api/reports", json={
        "pair_code": "P1", "report_date": "2026-03-01", "side": "test", "broken": 1})
    client.post("/api/reports", json={
        "pair_code": "P1", "report_date": "2026-03-01", "side": "control", "broken": 4})
    a = client.get("/api/analysis").get_json()
    assert a["complete_days"] == 1
    rid = [r for r in client.get("/api/reports").get_json()["reports"]
           if r["side"] == "control"][0]["id"]
    d = client.delete(f"/api/reports/{rid}")
    assert d.status_code == 200 and d.get_json()["ok"] is True
    a2 = client.get("/api/analysis").get_json()
    assert a2["reviewable"] is False  # only test side remains


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

CSV_TEXT = (
    "产线对,日期,试验或对照侧,破袋件数\n"
    "Q1,2026-12-05,试验,5\n"
    "Q1,2026-12-05,对照,7\n"
    "Q1,2026-12-06,试验,abc\n"
    "Q1,2026-12-06,对照,150\n"
    "Q2,2026-12-05,试验,3\n"
    "P01,2026/12/07,test,4\n"
    "P01,2026/12/07,control,6\n"
)


def test_api_csv_import_valid_and_invalid_rows(client):
    r = client.post("/api/import", json={"csv_text": CSV_TEXT})
    assert r.status_code == 200
    res = r.get_json()
    assert res["valid_rows"] == 5       # Q1 complete pair (2) + Q2 one-sided (1) + P01 pair (2)
    assert res["inserted"] == 5
    assert res["skipped"] == 2
    assert {(e["row"], e["field"]) for e in res["errors"]} == {(4, "broken"), (5, "broken")}

    a = client.get("/api/analysis").get_json()
    # Complete: Q1 12-05 and P01 12-07 -> 2 days, 2 pairs. Q2 stays one-sided.
    assert a["complete_days"] == 2
    assert a["pair_count"] == 2
    assert a["incomplete_count"] == 1
    assert a["incomplete"][0]["pair_code"] == "Q2"
    # Date normalization accepted 2026/12/07.
    rows = client.get("/api/reports?pair=P01").get_json()["reports"]
    assert any(r["report_date"] == "2026-12-07" for r in rows)


def test_csv_multipart_upload_route(client):
    data = {"csv_file": (io.BytesIO(CSV_TEXT.encode("utf-8")), "reports.csv")}
    r = client.post("/import/csv", data=data, content_type="multipart/form-data")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "导入结果" in body
    assert "退回无效行" in body


def test_csv_missing_header_returns_format_error(client):
    r = client.post("/api/import", json={"csv_text": "foo,bar\n1,2\n"})
    assert r.status_code == 400
    assert "缺少必需列" in r.get_json()["format_error"]


def test_csv_correction_upsert(client):
    client.post("/api/import", json={"csv_text":
        "产线对,日期,试验或对照侧,破袋件数\n"
        "P9,2026-05-01,试验,10\n"
        "P9,2026-05-01,对照,12\n"})
    r = client.post("/api/import", json={"csv_text":
        "产线对,日期,试验或对照侧,破袋件数\n"
        "P9,2026-05-01,试验,3\n"
        "P9,2026-05-01,对照,12\n"})
    res = r.get_json()
    assert res["inserted"] == 0 and res["updated"] == 1 and res["unchanged"] == 1
    a = client.get("/api/analysis").get_json()
    p9 = [p for p in a["pairs"] if p["pair_code"] == "P9"][0]
    assert p9["test_total"] == 3 and p9["control_total"] == 12 and p9["diff"] == 9


# ---------------------------------------------------------------------------
# Admin endpoints
# ---------------------------------------------------------------------------

def test_admin_reset_and_seed(client):
    r = client.post("/api/admin/seed")
    assert r.status_code == 200 and r.get_json()["rows"] == 606
    assert client.get("/api/analysis").get_json()["trial_flag"] is True
    r = client.post("/api/admin/reset")
    assert r.status_code == 200
    a = client.get("/api/analysis").get_json()
    assert a["reviewable"] is False
    # HTML dashboard switches to the cannot-review state.
    assert "无法复核" in client.get("/").get_data(as_text=True)


# ---------------------------------------------------------------------------
# Incremental exact DPs: single corrections and batches match a full rebuild
# ---------------------------------------------------------------------------

def _assert_matches_full(client, app):
    from app.db import connect
    from app import services

    conn = connect(app.config["DB_PATH"])
    try:
        full = services.compute_analysis(conn)
    finally:
        conn.close()
    incremental = client.get("/api/analysis").get_json()
    assert incremental == full
    return incremental


def test_single_correction_incremental_matches_full(seeded_client, seeded_app):
    before = seeded_client.get("/api/analysis").get_json()
    original = _broken(seeded_client, "P01", "2026-11-02", "control")
    new_value = (original + 25) % 101
    # Correct the control count on a complete pair-day.
    r = seeded_client.post("/api/reports", json={
        "pair_code": "P01", "report_date": "2026-11-02",
        "side": "control", "broken": new_value})
    assert r.status_code == 200 and r.get_json()["action"] == "update"
    after = _assert_matches_full(seeded_client, seeded_app)
    assert after["observed_diff"] == before["observed_diff"] + (new_value - original)
    assert after["control_total"] == before["control_total"] + (new_value - original)
    assert after["complete_days"] == 300

    # Correction back to the original value restores the judgment exactly.
    seeded_client.post("/api/reports", json={
        "pair_code": "P01", "report_date": "2026-11-02",
        "side": "control", "broken": original})
    restored = _assert_matches_full(seeded_client, seeded_app)
    assert restored["observed_diff"] == before["observed_diff"]
    assert restored["pair_swap"]["tail_count"] == before["pair_swap"]["tail_count"]
    assert restored["daily_swap"]["tail_count"] == before["daily_swap"]["tail_count"]


def _broken(client, pair, day, side):
    rows = client.get(f"/api/reports?pair={pair}&date={day}").get_json()["reports"]
    return [x for x in rows if x["side"] == side][0]["broken"]


def test_multiple_edits_before_one_review_match_full(seeded_client, seeded_app):
    # Make several corrections without reading the analysis in between; the
    # first read must replay them all and agree with a full recomputation.
    for broken in (3, 7, 2, 9):
        seeded_client.post("/api/reports", json={
            "pair_code": "P02", "report_date": "2026-11-03",
            "side": "test", "broken": broken})
    a = _assert_matches_full(seeded_client, seeded_app)
    assert [r for r in a["pairs"] if r["pair_code"] == "P02"][0]["test_total"] > 0
    assert a["complete_days"] == 300


def test_add_and_delete_side_changes_pair_membership(seeded_client, seeded_app):
    # One-sided row P11 2026-11-15 test: add the control side -> pair enters.
    before = seeded_client.get("/api/analysis").get_json()
    seeded_client.post("/api/reports", json={
        "pair_code": "P11", "report_date": "2026-11-15",
        "side": "control", "broken": 7})
    a = _assert_matches_full(seeded_client, seeded_app)
    assert a["complete_days"] == before["complete_days"] + 1
    assert a["pair_count"] == 11
    # Delete that same side -> the pair-day leaves both schemes again.
    rid = _report_id(seeded_client, "P11", "2026-11-15", "control")
    seeded_client.delete(f"/api/reports/{rid}")
    a2 = _assert_matches_full(seeded_client, seeded_app)
    assert a2["complete_days"] == before["complete_days"]
    assert a2["pair_count"] == before["pair_count"]


def _report_id(client, pair, day, side):
    rows = client.get(f"/api/reports?pair={pair}&date={day}").get_json()["reports"]
    return [x for x in rows if x["side"] == side][0]["id"]


def test_zero_diff_units_stay_in_denominator(seeded_client, seeded_app):
    # Make a pair-day's two sides equal: its delta becomes 0, but it must
    # still count as an exchange unit (denominator unchanged).
    test_broken = _broken(seeded_client, "P03", "2026-11-05", "test")
    seeded_client.post("/api/reports", json={
        "pair_code": "P03", "report_date": "2026-11-05",
        "side": "control", "broken": test_broken})
    a = _assert_matches_full(seeded_client, seeded_app)
    assert a["daily_swap"]["units"] == 300
    assert a["daily_swap"]["total_count"] == 2 ** 300
    assert a["daily_swap"]["nonzero_units"] == 299
    # Pair unit count also unchanged.
    assert a["pair_swap"]["units"] == 10


def test_incremental_state_reports_linear_op_count(seeded_client, seeded_app):
    from app import services
    path = seeded_app.config["DB_PATH"]
    seeded_client.get("/api/analysis")
    seeded_client.get("/api/analysis")
    before = services.analysis_state_stats(path)
    original = _broken(seeded_client, "P04", "2026-11-06", "control")
    seeded_client.post("/api/reports", json={
        "pair_code": "P04", "report_date": "2026-11-06",
        "side": "control", "broken": (original + 25) % 101})
    seeded_client.get("/api/analysis")
    stats = services.analysis_state_stats(path)
    # A correction is one remove + one add per scheme.  Each walk covers
    # that scheme's current sum window, so work is O(span) -- never 2^300.
    assert stats["daily_last_ops"] <= 2 * stats["daily_span"] + 4
    assert stats["pair_last_ops"] <= 2 * stats["pair_span"] + 4
    # The spans themselves are bounded by the possible value range.
    assert stats["daily_span"] <= 300 * 200 + 1
    assert stats["pair_span"] <= 10 * 30 * 100 * 2 + 1
    # Total work grew only by this one edit's walk, not by a full rebuild.
    assert stats["daily_total_ops"] - before["daily_total_ops"] <= \
        2 * stats["daily_span"] + 8
    assert stats["pair_total_ops"] - before["pair_total_ops"] <= \
        2 * stats["pair_span"] + 8



# ---------------------------------------------------------------------------
# CSV batch atomicity: a failed write keeps original counts and judgment
# ---------------------------------------------------------------------------

def test_csv_batch_failure_rolls_back_whole_batch(seeded_client, seeded_app, monkeypatch):
    from app import services

    before = seeded_client.get("/api/analysis").get_json()
    csv_text = (
        "产线对,日期,试验或对照侧,破袋件数\n"
        "P01,2026-11-02,对照,77\n"      # update of an existing count
        "P05,2026-11-07,试验,88\n"      # update of an existing count
        "Z9,2026-12-20,试验,3\n"        # insert a brand-new pair-day
        "Z9,2026-12-20,对照,6\n"
    )
    # The real rollback path: the third upsert raises, the transaction is
    # rolled back, and no pending incremental change may be queued.
    orig = services.upsert_report_row

    def failing(conn, **kwargs):
        if kwargs.get("pair_code") == "Z9":
            raise __import__("sqlite3").OperationalError("disk I/O error (simulated)")
        return orig(conn, **kwargs)

    monkeypatch.setattr(services, "upsert_report_row", failing)
    r = seeded_client.post("/api/import", json={"csv_text": csv_text})
    assert r.status_code == 500
    body = r.get_json()
    assert body["ok"] is False and body["rolled_back"] is True

    after = seeded_client.get("/api/analysis").get_json()
    assert after == before
    # No row from the failed batch exists.
    rows = seeded_client.get("/api/reports?pair=Z9").get_json()["reports"]
    assert rows == []
    p01 = seeded_client.get("/api/reports?pair=P01&date=2026-11-02").get_json()["reports"]
    control = [x for x in p01 if x["side"] == "control"][0]
    assert control["broken"] != 77  # the CSV's "correction" was rolled back


def test_csv_import_after_failed_batch_applies_normally(seeded_client, seeded_app):
    # A fresh import (the failure above was a simulated, transient error)
    # must apply the batch and produce incremental results equal to a rebuild.
    r = seeded_client.post("/api/import", json={"csv_text":
        "产线对,日期,试验或对照侧,破袋件数\nZ9,2026-12-20,试验,3\nZ9,2026-12-20,对照,6\n"})
    assert r.status_code == 200 and r.get_json()["inserted"] == 2
    a = _assert_matches_full(seeded_client, seeded_app)
    assert a["complete_days"] == 301 and any(
        p["pair_code"] == "Z9" for p in a["pairs"])


def test_csv_failed_batch_does_not_poison_incremental_state(seeded_client, seeded_app, monkeypatch):
    from app import services
    seeded_client.get("/api/analysis")
    path = seeded_app.config["DB_PATH"]
    before = seeded_client.get("/api/analysis").get_json()
    csv_text = ("产线对,日期,试验或对照侧,破袋件数\n"
                "P01,2026-11-02,对照,77\n"
                "BAD,2026-01-01,试验,999\n")
    # Force a failure on the *audit* write after the upsert succeeded: the
    # stored report must be rolled back too, and no pending change queued.
    orig_audit = services._audit

    def failing_audit(conn, action, **fields):
        if action == "import":
            raise __import__("sqlite3").OperationalError("audit write failed (simulated)")
        return orig_audit(conn, action, **fields)

    monkeypatch.setattr(services, "_audit", failing_audit)
    r = seeded_client.post("/api/import", json={"csv_text": csv_text})
    assert r.status_code == 500
    assert services.analysis_state_stats(path)["pending"] == 0
    after = seeded_client.get("/api/analysis").get_json()
    assert after == before
