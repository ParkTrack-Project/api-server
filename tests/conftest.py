import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


@pytest.fixture(scope="module")
def engine():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    schema = f"api_test_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    database = create_engine(url, connect_args={"options": f"-c search_path={schema} -c timezone=Europe/Moscow"})
    try:
        with database.begin() as conn:
            for migration in sorted(MIGRATIONS.glob("*.up.sql")):
                conn.exec_driver_sql(migration.read_text(), execution_options={"no_parameters": True})
        yield database
    finally:
        database.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
