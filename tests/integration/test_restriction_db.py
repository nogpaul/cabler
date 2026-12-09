"""The helpers of the water-law areas.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import os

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
