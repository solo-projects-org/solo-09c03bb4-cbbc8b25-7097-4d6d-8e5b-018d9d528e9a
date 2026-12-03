"""HTTP routes: review dashboard, import / supplementary report pages, JSON API."""

from __future__ import annotations

from flask import (
    Blueprint, Response, flash, jsonify, redirect, render_template,
    request, url_for, current_app,
)

from . import services
from .db import get_db
from .validation import ValidationError

bp = Blueprint("main", __name__)


def _db_path() -> str:
    return current_app.config["DB_PATH"]


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@bp.route("/")
def index():
    db = get_db()
    analysis = services.get_analysis(db, _db_path())
    pair_filter = request.args.get("pair", "").strip()
    reports = services.list_reports(db, pair_code=pair_filter or None)
    pairs = services.list_pairs(db)
    return render_template(
        "index.html",
        a=analysis,
        reports=reports,
        pairs=pairs,
        pair_filter=pair_filter,
        active_nav="index",
    )


@bp.route("/import", methods=["GET"])
def import_page():
    db = get_db()
    edit_id = request.args.get("edit", type=int)
    edit = None
    if edit_id is not None:
        row = db.execute("SELECT * FROM report WHERE id=?", (edit_id,)).fetchone()
        if row is not None:
            edit = dict(row)
    return render_template(
        "import.html",
        pairs=services.list_pairs(db),
        edit=edit,
        import_result=None,
        format_error=None,
        write_error=None,
        form_data=None,
        form_errors=None,
        active_nav="import",
    )


@bp.route("/import/template.csv")
def template_csv():
    # UTF-8 BOM so Excel renders Chinese headers correctly.
    content = (
        "﻿产线对,日期,试验或对照侧,破袋件数\r\n"
        "P99,2026-12-01,试验,6\r\n"
        "P99,2026-12-01,对照,8\r\n"
        "P99,2026-12-02,试验,5\r\n"
        "P99,2026-12-02,对照,7\r\n"
    )
    return Response(
        content,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=bag_review_template.csv"},
    )


@bp.route("/import/csv", methods=["POST"])
def csv_import():
    db = get_db()
    upload = request.files.get("csv_file")
    if upload is not None and bool(upload.filename):
        text = services._decode_csv_bytes(upload.read())
        source_name = upload.filename
    else:
        text = request.form.get("csv_text", "")
        source_name = "粘贴文本"

    format_error = None
    write_error = None
    result = None
    try:
        result = services.import_csv_text(db, text, db_path=_db_path())
    except services.CsvFormatError as exc:
        format_error = str(exc)
    except Exception as exc:  # pragma: no cover - exercised via test hook
        write_error = str(exc)

    if result is not None:
        if result["skipped"]:
            flash(
                f"CSV「{source_name}」导入完成：有效 {result['valid_rows']} 行已处理，"
                f"退回无效行 {result['skipped']} 行（原记录与判定不变）。",
                "warning",
            )
        else:
            flash(
                f"CSV「{source_name}」导入完成：新增 {result['inserted']} 条、"
                f"更正 {result['updated']} 条、无变化 {result['unchanged']} 条。",
                "success",
            )
    elif write_error:
        flash(
            f"CSV「{source_name}」整批写入失败，已全部回滚：原报数与复核判定保持不变。"
            f"（{write_error}）",
            "error",
        )
    else:
        flash(f"CSV 未导入：{format_error}", "error")

    return render_template(
        "import.html",
        pairs=services.list_pairs(db),
        edit=None,
        import_result=result,
        format_error=format_error,
        write_error=write_error,
        form_data=None,
        form_errors=None,
        active_nav="import",
    )


@bp.route("/reports/upsert", methods=["POST"])
def report_upsert():
    db = get_db()
    data = {
        "pair_code": request.form.get("pair_code", ""),
        "report_date": request.form.get("report_date", ""),
        "side": request.form.get("side", ""),
        "broken": request.form.get("broken", ""),
        "note": request.form.get("note", ""),
    }
    try:
        out = services.submit_report(db, data, source="manual", db_path=_db_path())
    except ValidationError as exc:
        # Invalid supplementary report: reject, persist a rejection audit,
        # and keep every original record and judgment untouched.
        services.log_rejection(db, data, exc)
        flash(f"无效补报已退回：{exc.message}。原记录与复核判定保持不变。", "error")
        return render_template(
            "import.html",
            pairs=services.list_pairs(db),
            edit=None,
            import_result=None,
            format_error=None,
            write_error=None,
            form_data=data,
            form_errors={"field": exc.field, "message": exc.message},
            active_nav="import",
        ), 400

    action_text = {"insert": "已补报", "update": "已更正",
                   "unchanged": "报数与原记录一致"}[out["action"]]
    rec = out["record"]
    flash(
        f"{action_text}：{rec['pair_code']} {rec['report_date']} "
        f"{'试验' if rec['side'] == 'test' else '对照'}侧 破袋 {rec['broken']} 件；"
        "两种 p 值已按同一批有效记录重算。",
        "success",
    )
    return redirect(url_for("main.import_page") + "#manual")


@bp.route("/reports/<int:report_id>/delete", methods=["POST"])
def report_delete(report_id: int):
    db = get_db()
    ok = services.delete_report(db, report_id, db_path=_db_path())
    if ok:
        flash("该报数已删除，复核结果已按剩余有效记录重算。", "success")
    else:
        flash("未找到要删除的报数记录。", "error")
    return redirect(request.referrer or url_for("main.index"))


@bp.route("/admin/clear", methods=["POST"])
def admin_clear():
    services.clear_all_data(get_db(), db_path=_db_path())
    flash("已清空全部产线对与报数；当前页面将显示“无法复核”，可重新导入或载入样例。", "warning")
    return redirect(url_for("main.index"))


@bp.route("/admin/reseed", methods=["POST"])
def admin_reseed():
    n = services.reseed_sample(get_db(), db_path=_db_path())
    flash(f"已重置并重新载入样例数据（{n} 条报数）。", "success")
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------

@bp.get("/api/health")
def api_health():
    return jsonify({
        "ok": True,
        "service": "bag-breakage-trial-review",
        "db_path": _db_path(),
    })


@bp.get("/api/analysis")
def api_analysis():
    return jsonify(services.get_analysis(get_db(), _db_path()))


@bp.get("/api/pairs")
def api_pairs():
    return jsonify({"pairs": services.list_pairs(get_db())})


@bp.get("/api/reports")
def api_reports():
    pair_code = request.args.get("pair", "").strip() or None
    report_date = request.args.get("date", "").strip() or None
    limit = request.args.get("limit", type=int)
    return jsonify({"reports": services.list_reports(
        get_db(), pair_code=pair_code, report_date=report_date, limit=limit)})


@bp.post("/api/reports")
def api_create_report():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "errors": [
            {"field": "body", "message": "请求体须为 JSON 对象"}]}), 400
    try:
        out = services.submit_report(get_db(), data, source="api",
                                     db_path=_db_path())
    except ValidationError as exc:
        services.log_rejection(get_db(), data, exc)
        return jsonify({"ok": False, "errors": [
            {"field": exc.field, "message": exc.message}]}), 400
    return jsonify({"ok": True, **out}), 201 if out["action"] == "insert" else 200


@bp.post("/api/import")
def api_import():
    if request.content_type and "multipart/form-data" in request.content_type:
        upload = request.files.get("csv_file")
        if upload is None or not upload.filename:
            return jsonify({"ok": False, "errors": [
                {"field": "csv_file", "message": "未上传 CSV 文件"}]}), 400
        text = services._decode_csv_bytes(upload.read())
    else:
        payload = request.get_json(silent=True) or {}
        text = payload.get("csv_text", "") if isinstance(payload, dict) else ""
    try:
        result = services.import_csv_text(get_db(), text, db_path=_db_path())
    except services.CsvFormatError as exc:
        return jsonify({"ok": False, "format_error": str(exc)}), 400
    except Exception as exc:  # batch failure: everything rolled back
        return jsonify({"ok": False, "write_error": str(exc),
                        "rolled_back": True}), 500
    return jsonify(result)


@bp.delete("/api/reports/<int:report_id>")
def api_delete_report(report_id: int):
    ok = services.delete_report(get_db(), report_id, db_path=_db_path())
    return (jsonify({"ok": True, "deleted": report_id}), 200) if ok else \
           (jsonify({"ok": False, "error": "report not found"}), 404)


@bp.post("/api/admin/reset")
def api_admin_reset():
    services.clear_all_data(get_db(), db_path=_db_path())
    return jsonify({"ok": True, "reviewable": False})


@bp.post("/api/admin/seed")
def api_admin_seed():
    n = services.reseed_sample(get_db(), db_path=_db_path())
    return jsonify({"ok": True, "rows": n})
