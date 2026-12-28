#!/bin/sh
# Run Alembic migrations then start uvicorn.
set -e
cd /app/services/case-engine
alembic -c alembic.ini upgrade head
exec uvicorn services.case_engine.main:app --host 0.0.0.0 --port 8000
