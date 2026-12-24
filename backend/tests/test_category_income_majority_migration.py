"""Migration 192: a category's credits outweighing its debits changes no income flag."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

(_MIGRATION_PATH,) = (Path(__file__).resolve().parent.parent / "alembic" / "versions").glob(
    "*_category_income_credit_majority.py"
)
_SPEC = importlib.util.spec_from_file_location("category_income_majority_migration", _MIGRATION_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)


def test_a_category_the_owner_left_unmarked_stays_so() -> None:
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE categories (id VARCHAR PRIMARY KEY, is_income BOOLEAN NOT NULL)"))
            conn.execute(sa.text("CREATE TABLE transactions (category_id VARCHAR, type VARCHAR, amount NUMERIC)"))
            conn.execute(sa.text("INSERT INTO categories VALUES ('reimbursed', 0), ('salary', 1)"))
            conn.execute(sa.text("INSERT INTO transactions VALUES ('reimbursed', 'credit', 90)"))
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.downgrade()
            marked = conn.scalars(sa.text("SELECT id FROM categories WHERE is_income")).all()
    finally:
        engine.dispose()
    assert marked == ["salary"]
