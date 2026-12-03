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
