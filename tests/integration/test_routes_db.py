"""Routes against a real database: storage, the study query, test pairs and append-only tables.

The routes run on the made-up world of the cost surface tests (2 x 2 km at E 100 km, N 5000 km),
inside a transaction that is rolled back.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import os
from typing import Any

import psycopg
import pytest

from cabler import costsurface as cs
from cabler import routes
from cabler.core import CoreError

pytestmark = pytest.mark.integration

if "CABLER_ENV" not in os.environ:
    pytest.skip("CABLER_ENV not set", allow_module_level=True)

from test_costsurface_db import BOX, MODEL, X, Y, scene  # noqa: E402, F401

START, GOAL = (X + 300.0, Y + 300.0), (X + 1700.0, Y + 1600.0)


def built(scene: Any) -> tuple[psycopg.Connection[Any], cs.AreaResult, routes.Grids]:  # noqa: F811
    conn, files, data = scene
    area = cs.build_area(conn, data, BOX, files, model=MODEL)
    return conn, area, routes.Grids.of_area(area.folder / "areas" / area.area.key)


def test_routes_are_stored_with_their_line_and_figures(scene: Any) -> None:  # noqa: F811
    conn, area, grids = built(scene)
    conn.execute(routes.PAIR_INSERT_SQL, ("itest", "1", 1, "random", None, None, *START, *GOAL,
                                          2000.0))  # fmt: skip
    found = conn.execute("SELECT route_pair_id FROM core.route_pair WHERE profile = 'itest'")
    pair_id = found.fetchone()[0]  # type: ignore[index]
    ids = {}
    for resolution in ("25", "2", "hybrid"):
        run = routes.route(grids, START, GOAL, resolution, cap=MODEL.cap)
        assert run.reachable
        ids[resolution] = routes.store(conn, area.build_id, "test", run, pair_id=pair_id)
    row = conn.execute(
        "SELECT cost, cost_2m, blocked_2m, round(ST_Length(geom)::numeric, 1),"
        " round(length_m::numeric, 1), ST_SRID(geom), corridor ->> 'guide'"
        " FROM core.route_run WHERE route_run_id = %s",
        (ids["hybrid"],),
    ).fetchone()
    assert row is not None
    cost, cost_2m, blocked, line_length, length_m, srid, guide = row
    assert cost == pytest.approx(cost_2m)
    assert blocked == 0
    assert line_length == length_m
    assert srid == 25832
    assert guide == "min"
    rows = routes.study_rows(conn, list(ids.values()))
    by_resolution = {r["resolution"]: r for r in rows}
    assert by_resolution["2"]["mean_dev_m"] == pytest.approx(0.0, abs=1e-6)
    assert by_resolution["2"]["within_10m"] == pytest.approx(1.0)
    assert by_resolution["25"]["cost_2m"] >= by_resolution["2"]["cost_2m"] - 1e-6


def test_dijkstra_finds_the_same_cost_as_a_star_on_the_world(scene: Any) -> None:  # noqa: F811
    _, _, grids = built(scene)
    a_star = routes.route(grids, START, GOAL, "2", cap=MODEL.cap)
    dijkstra = routes.route(grids, START, GOAL, "2", method="dijkstra", cap=MODEL.cap)
    assert a_star.cost == pytest.approx(dijkstra.cost, rel=1e-9)
    assert a_star.explored <= dijkstra.explored


def test_a_run_must_agree_with_itself(scene: Any) -> None:  # noqa: F811
    conn, area, _ = built(scene)
    bad = (
        "INSERT INTO core.route_run (cost_build_id, request, resolution, method, start_geom,"
        " goal_geom, start_snap_m, goal_snap_m, reachable, cost, explored, grid_cells,"
        " allowed_cells, seconds, geom) VALUES (%s, 'test', '2', 'astar',"
        " ST_SetSRID(ST_MakePoint(0, 0), 25832), ST_SetSRID(ST_MakePoint(1, 1), 25832), 0, 0,"
        " true, 1, 1, 1, 1, 0, NULL)"
    )
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(bad, (area.build_id,))
    pair = (
        "INSERT INTO core.route_pair (profile, rule, ordinal, origin, unit_key, start_geom,"
        " goal_geom, distance_m) VALUES ('itest', '1', 1, 'wind_unit', 'SEE0', "
        " ST_SetSRID(ST_MakePoint(0, 0), 25832), ST_SetSRID(ST_MakePoint(1, 1), 25832), 1.4)"
    )
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(pair)  # a wind unit pair without its substation


def test_the_route_tables_are_append_only(scene: Any) -> None:  # noqa: F811
    conn, area, grids = built(scene)
    run_id = routes.store(conn, area.build_id, "test", routes.route(grids, START, GOAL, "25"))
    for sql in (
        "UPDATE core.route_run SET cost = 0 WHERE route_run_id = %s",
        "DELETE FROM core.route_run WHERE route_run_id = %s",
        "DELETE FROM core.route_pair WHERE route_pair_id = %s",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(sql, (run_id,))


def test_an_enclosed_point_is_refused_with_a_clear_message(scene: Any) -> None:  # noqa: F811
    _, _, grids = built(scene)
    with pytest.raises(CoreError, match=r"outside|enclosed"):
        routes.route(grids, (X - 5000.0, Y - 5000.0), GOAL, "2")
