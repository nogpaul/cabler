"""The helpers of the water-law areas and the rules of the planner's own constraints.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import os
from typing import Any

import psycopg
import pytest

from cabler import db

pytestmark = pytest.mark.integration

if "CABLER_ENV" not in os.environ:
    pytest.skip("CABLER_ENV not set", allow_module_level=True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", "I"),
        ("2", "II"),
        ("3A", "IIIA"),
        ("3a1", "IIIA1"),
        ("Schutzzone 2", "II"),
        ("geplante Schutzzone 3", "III"),
        ("4", "IV"),
        ("A", None),
        ("5", None),
        ("", None),
        (None, None),
    ],
)
def test_water_protection_zones_are_written_in_roman_numerals(
    raw: str | None, expected: str | None
) -> None:
    with db.connect("ro") as conn:
        row = conn.execute("SELECT staging.water_zone(%s)", (raw,)).fetchone()
    assert row == (expected,)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2001-05-17", "2001-05-17"),
        ("2001-05-17T00:00:00", "2001-05-17"),
        ("2001/05/17", "2001-05-17"),
        ("17.05.2001", "2001-05-17"),
        ("31.02.2001", None),
        ("May 2001", None),
        (None, None),
    ],
)
def test_dates_are_read_in_the_forms_the_publishers_use(
    raw: str | None, expected: str | None
) -> None:
    with db.connect("ro") as conn:
        row = conn.execute("SELECT staging.parse_date_any(%s)::text", (raw,)).fetchone()
    assert row == (expected,)


INSERT = (
    "INSERT INTO core.user_constraint (effect, factor, reason, author, geom)"
    " VALUES (%s, %s, %s, 'planner',"
    " ST_Multi(ST_MakeEnvelope(330000, 5620000, 330100, 5620100, 25832)))"
    " RETURNING constraint_id"
)


def attempt(conn: psycopg.Connection[Any], sql: str, params: tuple[Any, ...]) -> str | None:
    """None when the statement went through, else the first line of the error."""
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except psycopg.Error as exc:
        return str(exc).splitlines()[0]
    return None


def new_constraint(conn: psycopg.Connection[Any], effect: str, factor: float | None) -> int:
    row = conn.execute(INSERT, (effect, factor, "gas pipeline")).fetchone()
    assert row is not None
    return int(row[0])


def test_a_constraint_is_never_changed_or_deleted_only_retired() -> None:
    with db.connect("app") as conn, conn.transaction(force_rollback=True):
        key = (new_constraint(conn, "avoid", 3),)
        change = "UPDATE core.user_constraint SET factor = 5 WHERE constraint_id = %s"
        assert "permission denied" in (attempt(conn, change, key) or "")
        delete = "DELETE FROM core.user_constraint WHERE constraint_id = %s"
        assert "permission denied" in (attempt(conn, delete, key) or "")
        no_reason = (
            "UPDATE core.user_constraint SET retired_by = 'planner' WHERE constraint_id = %s"
        )
        assert '"retire_complete"' in (attempt(conn, no_reason, key) or "")
        retire = (
            "UPDATE core.user_constraint SET retired_by = 'planner', retire_reason = 'moved'"
            " WHERE constraint_id = %s"
        )
        assert attempt(conn, retire, key) is None
        retired = conn.execute(
            "SELECT retired_at IS NOT NULL FROM core.user_constraint WHERE constraint_id = %s", key
        ).fetchone()
        assert retired == (True,)
        assert "is retired" in (attempt(conn, retire, key) or "")
        current = conn.execute(
            "SELECT count(*) FROM core.user_constraint_current WHERE constraint_id = %s", key
        ).fetchone()
        assert current == (0,)


def test_the_owner_cannot_change_a_constraint_either() -> None:
    with db.connect("owner") as conn, conn.transaction(force_rollback=True):
        key = (new_constraint(conn, "barrier", None),)
        change = "UPDATE core.user_constraint SET reason = 'x' WHERE constraint_id = %s"
        assert "cannot be changed" in (attempt(conn, change, key) or "")
        delete = "DELETE FROM core.user_constraint WHERE constraint_id = %s"
        assert "append-only" in (attempt(conn, delete, key) or "")


@pytest.mark.parametrize(
    ("effect", "factor"),
    [("barrier", 2), ("avoid", None), ("avoid", 0.5), ("prefer", 2), ("prefer", None)],
)
def test_the_factor_must_fit_the_effect(effect: str, factor: float | None) -> None:
    with db.connect("app") as conn, conn.transaction(force_rollback=True):
        message = attempt(conn, INSERT, (effect, factor, "x"))
    # the check has a name that says what it checks (migration 0030)
    assert 'violates check constraint "factor_fits_effect"' in (message or "")
