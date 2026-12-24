"""Migration 191: lovenest has `categories.is_income` already, so it changes nothing."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

(_MIGRATION_PATH,) = (Path(__file__).resolve().parent.parent / "alembic" / "versions").glob("191_category_is_income.py")
_SPEC = importlib.util.spec_from_file_location("category_is_income_migration", _MIGRATION_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)


@pytest.mark.parametrize("step", ["upgrade", "downgrade"])
def test_the_column_and_the_owners_choices_stay(step: str) -> None:
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE categories (name VARCHAR, is_income BOOLEAN NOT NULL)"))
            # One marked though it is no default, one default income name left unmarked.
            conn.execute(sa.text("INSERT INTO categories VALUES ('Gifts', 1), ('Salary & Income', 0)"))
            with Operations.context(MigrationContext.configure(conn)):
                getattr(migration, step)()
            rows = conn.execute(sa.text("SELECT name, is_income FROM categories ORDER BY name")).all()
    finally:
        engine.dispose()
    assert [tuple(row) for row in rows] == [("Gifts", 1), ("Salary & Income", 0)]
