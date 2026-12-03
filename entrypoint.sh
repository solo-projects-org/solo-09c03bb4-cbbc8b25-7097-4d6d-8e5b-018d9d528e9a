#!/bin/sh
# Container entrypoint: prepare SQLite, seed sample on first run, then serve.
set -e

mkdir -p "$(dirname "$DB_PATH")"

# Creates the schema and loads the deterministic sample dataset when the
# database has no reports yet. Safe to run on every start.
python -m app.seed

exec python wsgi.py
