"""Routes: snapping, costing a line again, the corridor, the guide grids and whole routes."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cabler import routes, routing
from cabler.core import CoreError
from cabler.routing import SQRT2

X0, Y1 = 1000.0, 9000.0  # north-west corner of the test grids


def grid(values: np.ndarray, cell_m: float = 2.0) -> routes.Grid:
    return routes.Grid(values.astype(np.float32), X0, Y1, cell_m)


def test_cell_and_centre_are_inverse() -> None:
    g = grid(np.ones((10, 10)))
    assert g.cell(X0 + 5.0, Y1 - 3.0) == (1, 2)
    assert g.centre(1, 2) == (X0 + 5.0, Y1 - 3.0)


def test_a_point_on_a_passable_cell_snaps_to_it_with_its_distance() -> None:
    g = grid(np.ones((10, 10)))
    assert routes.snap_cell(g, X0 + 5.5, Y1 - 3.0) == (1, 2, pytest.approx(0.5))


def test_a_point_in_a_building_snaps_to_the_nearest_passable_cell() -> None:
    values = np.ones((10, 10))
    values[3:7, 3:7] = -1  # a building of 8 x 8 m
    r, c, distance = routes.snap_cell(grid(values), *grid(values).centre(4, 4))
    assert values[r, c] > 0
    assert distance == pytest.approx(4.0)  # two cells to the nearest free cell


def test_a_point_enclosed_by_barriers_beyond_the_limit_is_refused() -> None:
    values = -np.ones((300, 300))
    values[0, 0] = 1
    g = grid(values)
    with pytest.raises(CoreError, match="enclosed by barriers"):
        routes.snap_cell(g, *g.centre(150, 150))


def test_a_line_becomes_an_unbroken_chain_of_cells() -> None:
    g = grid(np.ones((20, 20)))
    cells = routes.line_cells(g, [g.centre(0, 0), g.centre(13, 19)])
    steps = np.abs(np.diff(cells, axis=0))
    assert tuple(cells[0]) == (0, 0)
    assert tuple(cells[-1]) == (13, 19)
    assert (steps <= 1).all()
    assert (steps.sum(axis=1) > 0).all()


def test_a_searched_route_costs_the_same_along_its_line() -> None:
    rng = np.random.default_rng(7)
    for _ in range(20):
        values = rng.uniform(0.5, 20.0, (60, 60))
        values[rng.random((60, 60)) < 0.15] = -1
        values[0, 0] = values[59, 59] = 1.0
        g = grid(values)
        found = routing.search(g.values, (0, 0), (59, 59), g.cell_m)
        if not found.reachable:
            continue
        cells = routes.line_cells(g, routes.polyline(g, found.cells))
        assert (cells == found.cells).all()
        assert routes.cost_along(g, cells, 1000.0)[0] == pytest.approx(found.cost, rel=1e-9)


def test_cost_along_counts_blocked_cells_at_the_cap() -> None:
    values = np.ones((1, 5))
    values[0, 2] = -1
    cost, blocked = routes.cost_along(grid(values), np.array([[0, c] for c in range(5)]), 1000.0)
    assert blocked == 1
    assert cost == pytest.approx(2.0 * (1 + 1 + (1 + 1000) / 2 * 2))  # 4 steps of 2 m


def test_a_polyline_keeps_only_the_turns() -> None:
    g = grid(np.ones((10, 10)))
    cells = np.array([[0, 0], [0, 1], [0, 2], [1, 3], [2, 4], [2, 5]])
    points = routes.polyline(g, cells)
    assert points == [g.centre(0, 0), g.centre(0, 2), g.centre(2, 4), g.centre(2, 5)]
    assert routes.length_of(points) == pytest.approx(2 * (2 + 2 * SQRT2 + 1))


def test_the_band_keeps_both_of_two_equally_cheap_valleys() -> None:
    values = np.full((100, 100), 50.0)  # 2 km of expensive ground at 20 m cells
    values[10:90, 20] = 1.0  # a western valley
    values[10:90, 80] = 1.0  # an eastern valley, as cheap
    values[10, 20:81] = values[89, 20:81] = 1.0  # joined at both ends
    fine = grid(values, 20.0)
    guide = grid(values, 20.0)
    mask, best = routes.band_mask(fine, guide, (10, 50), (89, 50), band=0.2, pad_m=0.0)
    assert math.isfinite(best)
    assert mask[50, 20]
    assert mask[50, 80]
    assert not mask[50, 50]  # straight through the expensive middle is far dearer


def test_the_band_is_empty_when_the_goal_cannot_be_reached() -> None:
    values = np.ones((20, 20))
    values[:, 10] = -1
    g = grid(values, 25.0)
    mask, best = routes.band_mask(g, g, (5, 2), (5, 17))
    assert not mask.any()
    assert math.isinf(best)


def test_dilate_grows_a_cell_into_a_square() -> None:
    mask = np.zeros((7, 7), dtype=bool)
    mask[3, 3] = True
    assert routes.dilate(mask, 2).sum() == 25


def test_a_guide_takes_the_10th_percentile_of_the_passable_cells() -> None:
    values = np.ones((25, 25))  # one 50 m guide cell when the guide is 50 m
    values[0, :] = 0.8  # a farm track
    values[1:, :] = 8.0  # forest
    values[5, 5] = -1
    fine = grid(values)
    assert routes.guide_grid(fine, "p10", 50).values[0, 0] == pytest.approx(8.0)
    assert routes.guide_grid(fine, "min", 50).values[0, 0] == pytest.approx(0.8)
    blocked = grid(-np.ones((25, 25)))
    assert routes.guide_grid(blocked, "p10", 50).values[0, 0] == -1


def test_a_25_m_guide_counts_the_quarters_of_2_m_cells() -> None:
    fine = grid(np.ones((25, 25)))
    guide = routes.guide_grid(fine, "mean", 25)
    assert guide.values.shape == (2, 2)  # 50 m of 2 m cells hold two 25 m cells
    assert guide.cell_m == 25.0


def synthetic() -> routes.Grids:
    """2 km x 2 km of farmland with a forest band and a track through it."""
    values = np.ones((1000, 1000))
    values[:, 450:550] = 8.0  # a forest band, north to south
    values[600:602, 450:550] = 0.8  # a 4 m track through it
    fine = grid(values)
    levels = {"2": fine}
    for m in (10, 25):
        levels[str(m)] = routes.guide_grid(fine, "mean", m)
    complexity = routes.Grid(np.zeros((20, 20), dtype=np.float32), X0, Y1, 100.0)
    return routes.Grids(levels, complexity)


def test_the_hybrid_route_finds_the_track_the_mean_hides() -> None:
    grids = synthetic()
    start, goal = (X0 + 100.0, Y1 - 1000.0), (X0 + 1900.0, Y1 - 1000.0)
    full = routes.route(grids, start, goal, "2")
    hybrid = routes.route(grids, start, goal, "hybrid")
    assert full.reachable
    assert hybrid.reachable
    assert hybrid.cost == pytest.approx(full.cost, rel=0.005)
    assert hybrid.allowed_cells < full.allowed_cells
    assert hybrid.corridor["guide"] == "min"


def test_coarse_routes_are_costed_again_on_2_m() -> None:
    grids = synthetic()
    start, goal = (X0 + 100.0, Y1 - 1000.0), (X0 + 1900.0, Y1 - 1000.0)
    coarse = routes.route(grids, start, goal, "25")
    assert coarse.reachable
    assert coarse.cost_2m is not None
    assert coarse.blocked_2m == 0
    assert coarse.cost_2m >= routes.route(grids, start, goal, "2").cost - 1e-6


def test_an_unknown_resolution_is_refused() -> None:
    with pytest.raises(CoreError, match="resolution 5"):
        routes.route(synthetic(), (X0 + 10, Y1 - 10), (X0 + 20, Y1 - 20), "5")


def test_a_wkt_line_has_two_points_at_least() -> None:
    assert routes.wkt([(1.0, 2.0)]) == "LINESTRING(1.00 2.00, 1.00 2.00)"
    assert math.isclose(routes.length_of([(0.0, 0.0), (3.0, 4.0)]), 5.0)


def test_a_sensitivity_model_changes_one_factor_under_its_own_version() -> None:
    base = routes.DEFAULT_COST_MODEL
    forest = routes.sensitivity_model(base, "forest", 2.0, 2)
    assert forest.version == "1.900.2"
    assert forest.land_use["forest"] == 2 * base.land_use["forest"]  # type: ignore[operator]
    assert {k: v for k, v in forest.land_use.items() if k != "forest"} == {
        k: v for k, v in base.land_use.items() if k != "forest"
    }
    motorway = routes.sensitivity_model(base, "motorway", 0.5, 5)
    assert motorway.lines["road"]["motorway"].factor == base.lines["road"]["motorway"].factor / 2
    assert motorway.lines["road"]["trunk"] == base.lines["road"]["trunk"]
    assert motorway.land_use == base.land_use


def test_a_barrier_has_no_factor_to_change() -> None:
    base = routes.DEFAULT_COST_MODEL
    barrier = next(k for k, v in base.land_use.items() if isinstance(v, str))
    with pytest.raises(CoreError, match="cannot be crossed"):
        routes.sensitivity_model(base, barrier, 2.0, 1)


def test_the_1_m_model_keeps_every_factor_and_the_halo_in_metres() -> None:
    base = routes.DEFAULT_COST_MODEL
    fine = routes.fine_model(base)
    assert fine.version == "1.901.0"
    assert fine.cell_m == 1
    assert fine.halo_cells * fine.cell_m == base.halo_cells * base.cell_m
    assert fine.parameters() | {"cell_m": 0, "halo_cells": 0} == base.parameters() | {
        "cell_m": 0,
        "halo_cells": 0,
    }


def study_row(**changes: Any) -> dict[str, Any]:
    row = {"run": 1, "pair": 1, "origin": "random", "distance_m": 5000, "resolution": "2",
           "method": "astar", "variant": "", "reachable": True, "cost": 100.0, "cost_2m": 100.0,
           "ref_cost": 100.0, "blocked_2m": 0, "length_m": 900.0, "explored": 1000,
           "allowed_cells": 10, "grid_cells": 10, "seconds": 0.5, "mean_dev_m": 0.0,
           "within_10m": 1.0, "max_dev_m": 0.0}  # fmt: skip
    return row | changes


class Built:
    build_id = 9


def test_the_study_table_shows_every_run_against_the_2_m_route() -> None:
    rows = [
        study_row(),
        study_row(run=2, resolution="25", cost_2m=150.0, blocked_2m=3, mean_dev_m=40.0),
        study_row(run=3, resolution="hybrid", variant="band=0.4"),
        study_row(run=4, resolution="hybrid", reachable=False),
    ]
    result = routes.StudyResult("itest", Built(), [], [1, 2, 3, 4], rows, Path("x.gpkg"))  # type: ignore[arg-type]
    lines = routes.format_study(result)
    assert "+50.00%" in lines[3]
    assert "astar band=0.4" in lines[4]
    assert lines[5].endswith("unreachable")
    assert lines[-1] == "routes: x.gpkg"


def test_the_sensitivity_table_shows_cost_change_and_cost_on_the_base_weights() -> None:
    rows = [
        study_row(base_cost=100.0, on_base=100.0),
        study_row(run=2, variant="forest x2", cost=120.0, base_cost=100.0, on_base=101.0),
        study_row(run=3, variant="forest x0.5", reachable=False),
    ]
    lines = routes.format_sensitivity(routes.SensitivityResult("itest", [1, 2, 3], rows))
    assert "base" in lines[2]
    assert "+20.00%" in lines[3]
    assert "+1.00%" in lines[3]
    assert lines[4].endswith("unreachable")


def test_the_1_m_table_compares_each_route_on_its_own_cells() -> None:
    rows = [
        study_row(),
        study_row(run=2, resolution="1", cost=99.0, cost_2m=1100.0, blocked_2m=1),
        study_row(run=3, pair=2),
    ]
    result = routes.StudyResult("itest", Built(), [], [], rows,  # type: ignore[arg-type]
                                Path("x"))  # fmt: skip
    lines = routes.format_reference_1m(result)
    assert "-1.00%" in lines[2]
    assert lines[3].endswith("no 1 m route")
