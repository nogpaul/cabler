"""The cost model: its checks, its parameters and how a version is stored once."""

import dataclasses
import json
from typing import Any

import pytest

from cabler.core import CoreError
from cabler.costmodel import (
    BARRIER,
    DEFAULT_COST_MODEL,
    LAND_USE_CLASSES,
    CostModel,
    LineClass,
    register_cost_model,
)


def changed(**values: Any) -> CostModel:
    return dataclasses.replace(DEFAULT_COST_MODEL, **values)


def test_the_default_model_is_valid_and_farmland_is_one() -> None:
    assert DEFAULT_COST_MODEL.problems() == []
    assert DEFAULT_COST_MODEL.land_use["agriculture"] == 1
    assert DEFAULT_COST_MODEL.land_use["path"] < 1
    assert DEFAULT_COST_MODEL.land_use["lake"] == BARRIER
    assert sorted(DEFAULT_COST_MODEL.land_use) == sorted(LAND_USE_CLASSES)


def test_parameters_hold_every_field_but_the_version_as_json() -> None:
    parameters = DEFAULT_COST_MODEL.parameters()
    names = {f.name for f in dataclasses.fields(CostModel)} - {"version"}
    assert set(parameters) == names
    assert parameters["lines"]["road"]["motorway"] == {"factor": 20, "width_m": 30}
    assert parameters["slope_steps"][0] == [0, 1.0]
    assert json.loads(json.dumps(parameters)) == parameters


@pytest.mark.parametrize(
    ("values", "problem"),
    [
        ({"version": "1.0"}, "version must look like 1.0.0"),
        ({"land_use": {"agriculture": 1}}, "land use classes missing"),
        ({"land_use": {**DEFAULT_COST_MODEL.land_use, "agriculture": 0}}, "agriculture: 0"),
        ({"land_use": {**DEFAULT_COST_MODEL.land_use, "moon": 1}}, "unknown"),
        ({"protected": {"nature_reserve": 0.5}}, "below 1 would never win"),
        ({"protected": {"castle": 2}}, "protected: unknown key castle"),
        ({"water_zone": {"I": "no"}}, "water_zone.I"),
        ({"flood_zone": 0.5}, "flood_zone must be a factor of at least 1"),
        ({"lines": {"road": {"motorway": LineClass(20, 0.1)}}}, "width must be 0.5 to 100 m"),
        ({"lines": {"road": {"motorway": LineClass(0.5, 10)}}}, "factor must be in [1, 1000]"),
        ({"lines": {"air": {}}}, "lines: unknown kind air"),
        ({"waterway_free_on": ("ocean",)}, "waterway_free_on: unknown"),
        ({"slope_steps": ((5, 1.0),)}, "slope steps must start at 0"),
        ({"slope_steps": ((0, 1.0), (10, 20.0))}, "never blocks"),
        ({"levels_m": (15,)}, "level 15 m does not fit"),
        ({"block_m": 300}, "must divide each other"),
        ({"floor": 0}, "floor must lie in (0, 1)"),
        ({"min_inside_share": 0}, "min_inside_share"),
        ({"halo_cells": 1}, "halo needs at least 2 cells"),
    ],
)
def test_a_wrong_model_is_refused_with_the_reason(values: dict[str, Any], problem: str) -> None:
    with pytest.raises(ValueError, match="cost model") as caught:
        changed(**values)
    assert problem in str(caught.value)


def test_a_level_of_half_cells_is_allowed_but_not_one_finer() -> None:
    assert changed(levels_m=(25,)).problems() == []  # 25 m = 12.5 cells of 2 m, cut in quarters
    with pytest.raises(ValueError, match="level 1 m"):
        changed(levels_m=(1,), cell_m=4, block_m=100)


def test_line_class_lookup() -> None:
    assert DEFAULT_COST_MODEL.line_class("railway", "rail") == LineClass(20, 8)
    assert DEFAULT_COST_MODEL.line_class("road", "footway") is None


class Stored:
    """A fake connection holding the parameters stored for one version."""

    def __init__(self, stored: dict[str, Any] | None) -> None:
        self.stored = stored
        self.sql: list[str] = []

    def execute(self, sql: str, params: tuple[Any, ...]) -> "Stored":
        self.sql.append(sql)
        if sql.startswith("INSERT") and self.stored is None:
            self.stored = json.loads(params[1])
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return None if self.stored is None else (self.stored,)


def test_a_version_is_stored_once_and_may_be_registered_again() -> None:
    conn = Stored(None)
    register_cost_model(conn, DEFAULT_COST_MODEL)  # type: ignore[arg-type]
    register_cost_model(conn, DEFAULT_COST_MODEL)  # type: ignore[arg-type]
    assert conn.stored == DEFAULT_COST_MODEL.parameters()
    assert "ON CONFLICT (version) DO NOTHING" in conn.sql[0]


def test_a_version_stored_with_other_numbers_is_refused() -> None:
    conn = Stored(changed(floor=0.2).parameters())
    with pytest.raises(CoreError, match="exists with other parameters"):
        register_cost_model(conn, DEFAULT_COST_MODEL)  # type: ignore[arg-type]
