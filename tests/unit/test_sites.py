"""Benchmark sites without a database: the rules, the squares, the choice and the relief."""

import dataclasses
import json
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
import rasterio
from rasterio.transform import from_origin

from cabler import sites
from cabler.core import CoreError
from cabler.sites import Profile, SiteRules, Square

FARM = Profile("farm", "99", "agricultural", minimum={"wind_units": 1}, maximum={"relief_m": 50})


def rules(**changes: Any) -> SiteRules:
    values: dict[str, Any] = {
        "version": "9.0.0",
        "profiles": (FARM,),
        "size_m": 2000,
        "candidates": 2,
        "examine": 4,
        "relief_step_m": 500,
    }
    values.update(changes)
    return SiteRules(**values)


def test_a_profile_names_the_limits_that_fail_and_a_missing_value_fails() -> None:
    p = Profile("farm", "99", "agricultural", {"wind_units": 5, "relief_m": 100}, {"forest": 0.2})
    assert p.failed({"wind_units": 5, "relief_m": 100, "forest": 0.2}) == []
    assert p.failed({"wind_units": 4, "relief_m": None, "forest": 0.25}) == [
        "relief_m<100",
        "wind_units<5",
        "forest>0.2",
    ]
    # the first stage judges only its own measurements: relief comes later
    assert p.failed({"wind_units": 4, "forest": 0.1}, sites.FIRST) == ["wind_units<5"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"name": "Farm"}, "lower-case"),
        ({"rank_by": "relief_m"}, "rank_by"),
        ({"minimum": {"slope": 3}}, "unknown measurements slope"),
    ],
)
def test_a_profile_that_cannot_be_used_is_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(CoreError, match=message):
        dataclasses.replace(FARM, **changes)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cell_m": 500}, "cell_m"),
        ({"size_m": 2500}, "size_m"),
        ({"margin_m": -1}, "margin_m"),
        ({"candidates": 5}, "candidates"),
        ({"relief_step_m": 300}, "relief_step_m"),
        ({"profiles": (FARM, FARM)}, "same name"),
    ],
)
def test_rules_whose_grid_does_not_fit_are_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(CoreError, match=message):
        rules(**changes)


def test_every_field_of_the_rules_is_recorded() -> None:
    recorded = rules().parameters()
    fields = {f.name for f in dataclasses.fields(SiteRules)} - {"version"}
    assert set(recorded) == fields
    assert recorded["profiles"] == [
        {
            "name": "farm",
            "state_key": "99",
            "rank_by": "agricultural",
            "minimum": {"wind_units": 1},
            "maximum": {"relief_m": 50},
        }
    ]
    assert json.loads(json.dumps(recorded)) == recorded  # what the database stores and gives back


def test_a_square_is_named_by_its_corner_in_kilometres_and_its_side() -> None:
    assert sites.site_key(331_000, 5_621_000, 10_000) == "E0331N5621_10k"


def cell(inside: float = 1e6, **values: float) -> dict[str, float]:
    return {"inside": inside, **values}


def test_every_position_on_the_grid_is_a_square_measured_as_the_sum_of_its_cells() -> None:
    cells = {(x, y): cell(agricultural=5e5) for x in (0, 1000, 2000) for y in (0, 1000, 2000)}
    cells[(0, 0)]["wind_units"] = 2
    cells[(1000, 1000)]["substations"] = 1
    cells[(2000, 2000)]["inside"] = 5e5  # half of this cell lies outside the state
    found = {s.key: s for s in sites.squares("99", cells, rules())}
    assert sorted(found) == [
        "E0000N0000_2k",
        "E0000N0001_2k",
        "E0001N0000_2k",
        "E0001N0001_2k",
    ]
    corner = found["E0000N0000_2k"].metrics
    assert corner == {
        "inside_share": 1.0,
        "artificial": 0.0,
        "agricultural": 0.5,
        "forest": 0.0,
        "water": 0.0,
        "wind_units": 2,
        "substations": 1,
    }
    assert found["E0001N0001_2k"].metrics["inside_share"] == 0.875
    assert found["E0001N0001_2k"].metrics["wind_units"] == 0


def test_a_square_outside_the_state_is_no_square_and_shares_stay_between_0_and_1() -> None:
    cells = {(0, 0): cell(water=-1e-9, artificial=4.0001e6), (5000, 0): cell(inside=0.0)}
    found = sites.squares("99", cells, rules(size_m=1000))
    assert [s.key for s in found] == ["E0000N0000_1k"]
    assert str(found[0].metrics["water"]) == "0.0"  # not -0.0
    assert found[0].metrics["artificial"] == 1.0


def square(x: int, y: int, agricultural: float, wind_units: int = 3, state: str = "99") -> Square:
    metrics = {"agricultural": agricultural, "wind_units": wind_units}
    return Square(state, x, y, 2000, metrics)


def test_the_best_squares_are_examined_first_and_an_overlapping_one_is_skipped() -> None:
    found = [
        square(2000, 0, 0.7),
        square(0, 0, 0.9),
        square(1000, 0, 0.8),  # overlaps the best one
        square(0, 2000, 0.6),
    ]
    reliefs = {"E0000N0000_2k": 20.0, "E0002N0000_2k": 80.0, "E0000N0002_2k": 30.0}
    measured: list[str] = []

    def measure(s: Square) -> dict[str, float | None]:
        measured.append(s.key)
        return {"relief_m": reliefs[s.key]}

    passing, examined = sites.select(FARM, found, rules(), measure)
    assert passing == 4
    assert measured == ["E0000N0000_2k", "E0002N0000_2k", "E0000N0002_2k"]
    assert [(e.square.key, e.examined, e.rank, e.failed) for e in examined] == [
        ("E0000N0000_2k", 1, 1, ()),
        ("E0002N0000_2k", 2, None, ("relief_m>50",)),
        ("E0000N0002_2k", 3, 2, ()),
    ]
    assert examined[0].metrics["relief_m"] == 20.0


def test_a_profile_stops_at_its_number_of_candidates_or_of_examined_squares() -> None:
    found = [square(0, 0, 0.9), square(2000, 0, 0.8), square(4000, 0, 0.7)]
    _, examined = sites.select(FARM, found, rules(candidates=1), lambda s: {"relief_m": 1.0})
    assert [e.square.key for e in examined] == ["E0000N0000_2k"]
    _, examined = sites.select(FARM, found, rules(examine=2), lambda s: {"relief_m": 99.0})
    assert [e.rank for e in examined] == [None, None]


def test_the_state_and_the_first_limits_filter_before_anything_is_measured() -> None:
    found = [square(0, 0, 0.9, state="05"), square(2000, 0, 0.8, wind_units=0)]

    def measure(s: Square) -> dict[str, float | None]:
        raise AssertionError("nothing should be measured")

    assert sites.select(FARM, found, rules(), measure) == (0, [])


def test_ties_are_broken_by_the_key_so_the_order_never_depends_on_the_input() -> None:
    found = [square(4000, 0, 0.5), square(0, 0, 0.5)]
    _, examined = sites.select(FARM, found, rules(), lambda s: {"relief_m": 1.0})
    assert [e.square.key for e in examined] == ["E0000N0000_2k", "E0004N0000_2k"]


def test_the_hash_ignores_the_order_of_the_squares_and_sees_every_measurement() -> None:
    found = [square(0, 0, 0.9), square(2000, 0, 0.8)]
    _, examined = sites.select(FARM, found, rules(), lambda s: {"relief_m": 10.0})
    assert sites.content_hash(examined) == sites.content_hash(list(reversed(examined)))
    changed = [dataclasses.replace(examined[0], metrics={**examined[0].metrics, "relief_m": 11.0})]
    assert sites.content_hash(changed + examined[1:]) != sites.content_hash(examined)


class Files:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def path(self, source_id: str, name: str, sha256: str) -> Path:
        return self.folder / name


def tile(path: Path, x: int, y: int, values: np.ndarray[Any, Any]) -> tuple[Any, ...]:
    """A 1 km tile of 100 m pixels whose south-west corner is given."""
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="float32",
        crs="EPSG:25832",
        transform=from_origin(x, y + 1000, 100, 100),
        nodata=-9999,
    ) as target:
        target.write(values.astype("float32"), 1)
    return ("dgm", path.name, "0" * 64, x, y, x + 1000, y + 1000)


def test_relief_is_the_spread_of_the_heights_and_no_data_stays_out(tmp_path: Path) -> None:
    high = np.full((10, 10), 100.0)
    high[:5, :5] = -9999  # a whole block of 500 m without heights
    tiles = [
        tile(tmp_path / "a.tif", 0, 0, np.zeros((10, 10))),
        tile(tmp_path / "b.tif", 1000, 0, high),
    ]  # the northern half of the square has no tiles
    relief, cover = sites.relief(tiles, Square("99", 0, 0, 2000, {}), 500, Files(tmp_path))  # type: ignore[arg-type]
    assert cover == 0.4375  # 7 of the 16 means of 500 m
    assert relief == 100.0


def test_a_square_without_tiles_has_no_relief(tmp_path: Path) -> None:
    result = sites.relief([], Square("99", 0, 0, 2000, {}), 500, Files(tmp_path))  # type: ignore[arg-type]
    assert result == (None, 0.0)


class Answers:
    """A connection that gives a fixed answer per query, matched by a piece of its text."""

    def __init__(self, answers: dict[str, list[tuple[Any, ...]]]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def execute(self, query: str, params: Any = None) -> Any:
        self.calls.append(query)
        for piece, rows in self.answers.items():
            if piece in query:
                if isinstance(rows, Exception):
                    raise rows
                return _Result(rows)
        return _Result([])

    def transaction(self) -> Any:
        return _Block()


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class _Block:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def test_a_rules_version_stored_with_other_parameters_is_refused() -> None:
    conn = Answers({"SELECT parameters FROM core.site_rule_set": [({"cell_m": 1},)]})
    with pytest.raises(CoreError, match="exists with other parameters"):
        sites.register_site_rules(conn, rules())  # type: ignore[arg-type]
    same = Answers({"SELECT parameters FROM core.site_rule_set": [(rules().parameters(),)]})
    sites.register_site_rules(same, rules())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({"max(site_run_id)": [(None,)]}, "no site survey yet"),
        ({"max(site_run_id)": [(4,)]}, "was not examined by survey 4"),
        ({"max(site_run_id)": [(4,)], "SELECT rank FROM": [(None,)]}, "it is no candidate"),
    ],
)
def test_only_a_candidate_of_the_newest_survey_can_be_decided(
    answers: dict[str, list[tuple[Any, ...]]], message: str
) -> None:
    with pytest.raises(CoreError, match=message):
        sites.record_decision(
            Answers(answers),  # type: ignore[arg-type]
            "farm",
            "E0000N0000_2k",
            "approved",
            reason="flat farmland",
            reviewer="P",
        )


def test_a_square_that_is_no_candidate_any_more_can_still_be_vetoed() -> None:
    answers: dict[str, Any] = {
        "max(site_run_id)": [(9,)],
        "SELECT rank FROM": [(None,)],  # rejected by the newest survey
        "FROM core.site_decision_current": [(4,)],  # approved after survey 4
        "INSERT INTO core.site_decision": [(12,)],
    }
    conn = Answers(answers)
    decided = sites.record_decision(
        conn,  # type: ignore[arg-type]
        "farm",
        "E0000N0000_2k",
        "vetoed",
        reason="no longer flat",
        reviewer="P",
    )
    assert decided == 12
    with pytest.raises(CoreError, match="it is no candidate"):  # an approval still needs one
        sites.record_decision(
            Answers(answers),  # type: ignore[arg-type]
            "farm",
            "E0000N0000_2k",
            "approved",
            reason="r",
            reviewer="P",
        )


@pytest.mark.parametrize(
    ("decision", "reason", "message"),
    [("maybe", "r", "decision must be"), ("vetoed", " ", "a reason and a reviewer")],
)
def test_a_decision_needs_a_known_verdict_and_a_reason(
    decision: str, reason: str, message: str
) -> None:
    with pytest.raises(CoreError, match=message):
        sites.record_decision(
            Answers({}),  # type: ignore[arg-type]
            "farm",
            "E0000N0000_2k",
            decision,
            reason=reason,
            reviewer="P",
        )


def test_a_decision_the_database_refuses_becomes_a_message() -> None:
    refused = psycopg.errors.CheckViolation("profile farm already has an approved site")
    answers: dict[str, Any] = {
        "max(site_run_id)": [(4,)],
        "SELECT rank FROM": [(1,)],
        "INSERT INTO core.site_decision": refused,
    }
    with pytest.raises(CoreError, match="already has an approved site"):
        sites.record_decision(
            Answers(answers),  # type: ignore[arg-type]
            "farm",
            "E0000N0000_2k",
            "approved",
            reason="r",
            reviewer="P",
        )


def test_the_report_shows_candidates_with_their_measurements_and_why_others_failed() -> None:
    found = [square(0, 0, 0.9), square(2000, 0, 0.8)]
    reliefs = iter([20.0, 80.0])
    _, examined = sites.select(FARM, found, rules(), lambda s: {"relief_m": next(reliefs)})
    counts = {"squares": 9, "cells_99": 16, "farm_passed_first": 2}
    counts.update({"farm_examined": 2, "farm_candidates": 1})
    result = sites.SurveyResult(3, "ab" * 32, counts, {"itest": 1}, examined)
    lines = sites.format_report(result, rules())
    assert lines[0] == "site survey 3  hash abababababababab  rules 9.0.0"
    assert "farm: 2 squares pass the first limits; examined 2, candidates 1" in lines[3]
    assert "1 E0000N0000_2k  agricultural 0.90" in lines[4]
    assert "relief 20 m" in lines[4]
    assert lines[5] == "      - E0002N0000_2k  rejected: relief_m>50"
