"""Every migration can be undone, on PostgreSQL (fork-only).

The migrations go up one revision at a time to head, down again to base, and up once more. Each
downgrade must put back the schema that the upgrade path had one revision below. Data is not
checked: the database is empty.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import asyncpg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import URL, make_url

from alembic import command

BACKEND = Path(__file__).resolve().parents[1]

# What a downgrade keeps on purpose, as substrings of `SCHEMA` lines; the migration says why.
# An entry that no longer matches anything fails, so the list only shrinks.
KEPT: dict[str, tuple[str, ...]] = {
    "137": ("column agent_tools.server ",),
    "138": ("column agent_tools.tool_name ",),
    "187": ("legacy_agorot_imports",),
}

# One line per object a migration can create, leaving out what belongs to an extension.
SCHEMA = """
SELECT concat_ws(' ', 'column', table_name || '.' || column_name, udt_name, character_maximum_length,
    numeric_precision, numeric_scale, is_nullable, column_default)
  FROM information_schema.columns WHERE table_schema = 'public' AND table_name <> 'alembic_version'
UNION ALL SELECT 'index ' || indexdef FROM pg_indexes
  WHERE schemaname = 'public' AND tablename <> 'alembic_version'
UNION ALL SELECT concat_ws(' ', 'constraint', conrelid::regclass, conname, pg_get_constraintdef(oid))
  FROM pg_constraint WHERE connamespace = 'public'::regnamespace
    AND conrelid <> 0 AND conrelid::regclass::text <> 'alembic_version'
UNION ALL SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal
UNION ALL SELECT 'function ' || pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace = 'public'::regnamespace
    AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE objid = pg_proc.oid AND deptype = 'e')
UNION ALL SELECT 'enum ' || enumtypid::regtype || ' ' || enumlabel FROM pg_enum
UNION ALL SELECT 'view ' || viewname || ' ' || definition FROM pg_views WHERE schemaname = 'public'
UNION ALL SELECT concat_ws(' ', 'policy', tablename, policyname, cmd, qual, with_check) FROM pg_policies
UNION ALL SELECT 'row security ' || relname FROM pg_class
  WHERE relrowsecurity AND relnamespace = 'public'::regnamespace
"""


def wrong(built: tuple[set[str], set[str]], found: tuple[set[str], set[str]]) -> list[str]:
    """What one downgrade got wrong, as `+line` for left behind and `-line` for lost.

    `built` is the upgrade path's schema at the revision and below it, `found` the schema before and
    after the downgrade. What an earlier downgrade left behind or lost is not reported again.
    """
    (at, below), (before, after) = built, found
    left = (after - below) - (before - at)
    lost = (below - after) - (at - before)
    return sorted([f"+{line}" for line in left] + [f"-{line}" for line in lost])


def unexplained(differences: list[str], kept: tuple[str, ...]) -> list[str]:
    problems = [line for line in differences if not any(part in line for part in kept)]
    problems += [f"KEPT entry matches nothing: {part!r}" for part in kept if not any(part in d for d in differences)]
    return problems


async def _read(url: str) -> set[str]:
    connection = await asyncpg.connect(url)
    try:
        return {row[0] for row in await connection.fetch(SCHEMA)}
    finally:
        await connection.close()


def walk(url: URL) -> list[str]:
    """Run in a process of its own: `alembic/env.py` reads `DATABASE_URL` once."""
    plain = url.set(drivername="postgresql").render_as_string(hide_password=False)
    config = Config()
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    revisions = ["base", *[r.revision for r in ScriptDirectory.from_config(config).walk_revisions()][::-1]]
    built = {"base": asyncio.run(_read(plain))}
    for revision in revisions[1:]:
        command.upgrade(config, revision)
        built[revision] = asyncio.run(_read(plain))
    before = built[revisions[-1]]
    problems: list[str] = []
    for below, revision in reversed(list(pairwise(revisions))):
        try:
            command.downgrade(config, below)
        except Exception as error:  # noqa: BLE001 -- the answer is which revision cannot be undone, whatever it raised
            return [*problems, f"downgrade of {revision} fails: {str(error).splitlines()[0]}"]
        after = asyncio.run(_read(plain))
        differences = wrong((built[revision], built[below]), (before, after))
        problems += [f"{revision}: {line}" for line in unexplained(differences, KEPT.get(revision, ()))]
        before = after
    command.upgrade(config, "head")
    again, head = asyncio.run(_read(plain)), built[revisions[-1]]
    problems += sorted([f"second upgrade: +{line}" for line in again - head])
    problems += sorted([f"second upgrade: -{line}" for line in head - again])
    return problems


@pytest.fixture
def empty_database() -> Iterator[URL]:
    configured = os.environ.get("POSTGRES_TEST_URL")
    if not configured:
        if os.environ.get("CI"):
            pytest.fail("CI must supply POSTGRES_TEST_URL for PostgreSQL tests")
        pytest.skip("isolated PostgreSQL not configured")
    server = make_url(configured)
    name = f"round_trip_{uuid.uuid4().hex}"

    async def run(statement: str) -> None:
        connection = await asyncpg.connect(server.set(drivername="postgresql").render_as_string(hide_password=False))
        try:
            await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(run(f'CREATE DATABASE "{name}"'))
    try:
        # Hundreds of small transactions on a database that is dropped right after.
        asyncio.run(run(f'ALTER DATABASE "{name}" SET synchronous_commit = off'))
        yield server.set(database=name)
    finally:
        asyncio.run(run(f'DROP DATABASE "{name}" WITH (FORCE)'))


def test_every_migration_can_be_undone(empty_database: URL) -> None:
    url = empty_database.render_as_string(hide_password=False)
    done = subprocess.run(
        [sys.executable, "-m", "tests.test_migration_round_trip_postgres"],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, f"{done.stdout[-6000:]}\n{done.stderr[-3000:]}"


@pytest.mark.parametrize(
    ("built", "found", "expected"),
    [
        (({"a", "b"}, {"a"}), ({"a", "b"}, {"a"}), []),
        (({"a", "b"}, {"a"}), ({"a", "b"}, {"a", "b"}), ["+b"]),
        (({"a"}, {"a", "b"}), ({"a"}, {"a"}), ["-b"]),
        (({"a", "b"}, {"a"}), ({"a", "b"}, set()), ["-a"]),
        (({"a"}, {"a"}), ({"a"}, {"a", "b"}), ["+b"]),
        (({"wide", "b"}, {"narrow"}), ({"wide", "b"}, {"wide"}), ["+wide", "-narrow"]),
        # Left behind or lost by a later revision's downgrade: reported there, not here.
        (({"a", "b"}, {"a"}), ({"a", "b", "old"}, {"a", "old"}), []),
        (({"a", "b"}, {"a"}), ({"b"}, set()), []),
        # A leftover that goes with its table is not a loss.
        (({"a"}, set()), ({"a", "old"}, set()), []),
    ],
)
def test_one_downgrade_answers_only_for_its_own_step(
    built: tuple[set[str], set[str]], found: tuple[set[str], set[str]], expected: list[str]
) -> None:
    assert wrong(built, found) == expected


@pytest.mark.parametrize(
    ("differences", "kept", "expected"),
    [
        (["+column t.a", "-column t.b"], ("t.a", "t.b"), []),
        (["+column t.a"], (), ["+column t.a"]),
        (["+column t.a", "+column t.c"], ("t.a",), ["+column t.c"]),
        ([], ("t.a",), ["KEPT entry matches nothing: 't.a'"]),
    ],
)
def test_a_kept_entry_excuses_only_what_it_names(
    differences: list[str], kept: tuple[str, ...], expected: list[str]
) -> None:
    assert unexplained(differences, kept) == expected


if __name__ == "__main__":
    found_problems = walk(make_url(os.environ["DATABASE_URL"]))
    print("\n".join(found_problems))  # noqa: T201 -- the report the test shows
    sys.exit(1 if found_problems else 0)
