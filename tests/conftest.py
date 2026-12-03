"""Pytest fixtures: each test gets an isolated SQLite database."""

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def app(tmp_path):
    from app.factory import create_app

    db_path = tmp_path / "review.db"
    application = create_app(
        config={"DB_PATH": str(db_path), "TESTING": True,
                "SECRET_KEY": "pytest-secret"},
        seed_sample=False,
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def seeded_app(tmp_path):
    from app.factory import create_app

    db_path = tmp_path / "seeded.db"
    application = create_app(
        config={"DB_PATH": str(db_path), "TESTING": True,
                "SECRET_KEY": "pytest-secret"},
        seed_sample=True,
    )
    yield application


@pytest.fixture()
def seeded_client(seeded_app):
    return seeded_app.test_client()
