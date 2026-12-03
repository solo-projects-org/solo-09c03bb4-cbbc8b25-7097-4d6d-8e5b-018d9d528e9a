"""Flask application factory."""

from __future__ import annotations

import os

from flask import Flask

from .db import close_db, connect, init_db, resolve_db_path
from .seed import is_database_empty, seed_sample_data


def create_app(config: dict | None = None, seed_sample: bool | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config.update(
        DB_PATH=resolve_db_path(os.environ.get("DB_PATH")),
        SECRET_KEY=os.environ.get("SECRET_KEY", "bag-review-local-dev-secret"),
        SESSION_COOKIE_HTTPONLY=True,
    )
    if config:
        app.config.update(config)

    # Schema first, then optional deterministic sample data on an empty DB.
    init_db(app.config["DB_PATH"])
    if seed_sample is None:
        seed_sample = os.environ.get("SEED_SAMPLE", "1").strip().lower() not in (
            "0", "false", "no", "off", ""
        )
    if seed_sample:
        conn = connect(app.config["DB_PATH"])
        try:
            if is_database_empty(conn):
                seed_sample_data(conn)
        finally:
            conn.close()

    app.teardown_appcontext(close_db)

    from .routes import bp

    app.register_blueprint(bp)
    app.json.ensure_ascii = False

    @app.template_filter("side_label")
    def side_label(side: str) -> str:
        return {"test": "试验", "control": "对照"}.get(side, side)

    @app.template_filter("pval")
    def pval(res: dict | None) -> str:
        if not res:
            return "—"
        return res.get("p_decimal") or "—"

    @app.template_filter("pct")
    def pct(value: float, digits: int = 2) -> str:
        return f"{value * 100:.{digits}f}%"

    return app
