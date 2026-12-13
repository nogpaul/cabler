"""Routes from a wind unit to its substation, and the resolution study of the benchmark sites.

The decisions are those of v0.27.0 (method notes, section 7):

- E2: start and end snap to the nearest passable cell within 200 m; the distance is recorded.
- E3: every benchmark site gets six test pairs by a stored rule: real wind units with their
  nearest strict substation where both lie in the site, topped up with seeded random points.
- E4: a route is searched at 25, 10 or 2 m, or hybrid; every route line is costed again on the
  2 m surface, so routes of different resolutions are compared on the same ground.
- E5: hybrid = a corridor found on a 25 m guide grid, and a 2 m search inside it only.

The corridor is a cost band, not a buffer around one coarse route: on the 25 m guide the least
cost from the start and from the goal is computed for every cell, and every cell whose sum lies
within BAND (20 %) of the best coarse route is kept, padded by 150 m. That keeps every coarse
route nearly as cheap as the best one, so a 2 m route through a parallel valley or street is not
lost (the sum of two cost distances is what ArcGIS Corridor computes). The guide cell takes the
cheapest of its passable 2 m cells, so a narrow track through forest is not averaged away.

The resolution study of v0.27.0 measured why: a 150 m buffer (500 m where the ground is complex)
around a 25 m route on cell means was up to 22 % dearer than the full 2 m search, and doubling it
three times was not always enough; the band with the minimum guide found the full 2 m cost on all
18 test pairs of the three sites. A band without a route is widened (BAND doubled) at most three
times, then the whole grid is searched.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
import os
import tempfile
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import rasterio
from numpy.typing import NDArray

from cabler import costsurface, routing, sitepack
from cabler.core import CoreError
from cabler.costmodel import DEFAULT_COST_MODEL, CostModel
from cabler.tilefiles import TileFiles

SNAP_M = 200.0
BAND = 0.2  # coarse cells on a route at most 20 % dearer than the best coarse route
PAD_M = 150.0  # the band is padded by this on every side
MAX_WIDENINGS = 3
GAP = 0.005  # E5: the study widens the band while a hybrid is dearer than this
RESOLUTIONS = ("25", "10", "2", "hybrid")
GUIDE_M = 25
GUIDES = ("min", "p10", "mean")  # how a 25 m guide cell is made of its passable 2 m cells
GUIDE = "min"
PAIR_RULE = "1"
PAIRS = 6
REAL_PAIRS = 3
REAL_MIN_M = 1000.0
RANDOM_MIN_M = 3000.0
RANDOM_MAX_M = 9000.0


# ---------------------------------------------------------------- grids and cells


@dataclass(frozen=True)
class Grid:
    """Cost values of an area at one cell size, north up."""

    values: NDArray[np.float32]
    x_min: float
    y_max: float
    cell_m: float

    @property
    def shape(self) -> tuple[int, int]:
        rows, cols = self.values.shape
        return int(rows), int(cols)

    def cell(self, x: float, y: float) -> tuple[int, int]:
        return (
            math.floor((self.y_max - y) / self.cell_m),
            math.floor((x - self.x_min) / self.cell_m),
        )

    def centre(self, row: int, col: int) -> tuple[float, float]:
        return (
            self.x_min + (col + 0.5) * self.cell_m,
            self.y_max - (row + 0.5) * self.cell_m,
        )


def read_grid(path: Path, band: int = 1) -> Grid:
    with rasterio.open(path) as source:
        values = source.read(band).astype(np.float32)
        transform = source.transform
    return Grid(values, float(transform.c), float(transform.f), float(transform.a))


def snap_cell(grid: Grid, x: float, y: float, within_m: float = SNAP_M) -> tuple[int, int, float]:
    """The passable cell nearest to a point, and its distance; refused beyond within_m."""
    rows, cols = grid.shape
    r0, c0 = grid.cell(x, y)
    k = math.ceil(within_m / grid.cell_m) + 1
    r1, r2 = max(0, r0 - k), min(rows, r0 + k + 1)
    c1, c2 = max(0, c0 - k), min(cols, c0 + k + 1)
    if r1 >= r2 or c1 >= c2:
        msg = f"the point ({x:,.0f}, {y:,.0f}) lies outside the grid"
        raise CoreError(msg)
    rr, cc = np.mgrid[r1:r2, c1:c2]
    cx = grid.x_min + (cc + 0.5) * grid.cell_m
    cy = grid.y_max - (rr + 0.5) * grid.cell_m
    distance = np.hypot(cx - x, cy - y)
    ok = (grid.values[r1:r2, c1:c2] > 0) & (distance <= within_m)
    if not ok.any():
        msg = (
            f"no passable {grid.cell_m:g} m cell within {within_m:g} m of"
            f" ({x:,.0f}, {y:,.0f}): the point is enclosed by barriers"
        )
        raise CoreError(msg)
    index = int(np.argmin(np.where(ok, distance, np.inf)))  # first of equals: row-major
    r, c = divmod(index, c2 - c1)
    return r1 + r, c1 + c, float(distance[r, c])


def line_cells(grid: Grid, points: list[tuple[float, float]]) -> NDArray[np.int64]:
    """The cells of a line as an unbroken 8-connected chain (Bresenham between its vertices).

    A route searched on this grid has its vertices on cell centres and runs straight or diagonal
    between them, so the chain is exactly the searched cells and costs the same; any other line
    gets the digital line of 8 directions closest to it.
    """
    cells: list[tuple[int, int]] = []
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        (r, c), (r1, c1) = grid.cell(x0, y0), grid.cell(x1, y1)
        dr, dc = abs(r1 - r), abs(c1 - c)
        sr, sc = (1 if r1 > r else -1), (1 if c1 > c else -1)
        err = dc - dr
        while True:
            if not cells or cells[-1] != (r, c):
                cells.append((r, c))
            if (r, c) == (r1, c1):
                break
            twice = 2 * err
            if twice > -dr:
                err -= dr
                c += sc
            if twice < dc:
                err += dc
                r += sr
    if len(points) == 1:
        cells.append(grid.cell(*points[0]))
    return np.array(cells, dtype=np.int64).reshape(-1, 2)


def cost_along(grid: Grid, cells: NDArray[np.int64], cap: float) -> tuple[float, int]:
    """Cost of a chain of cells; a cell that cannot be crossed counts at the cap of the model."""
    values = grid.values[cells[:, 0], cells[:, 1]].astype(np.float64)
    blocked = values <= 0
    values[blocked] = cap
    steps = np.abs(np.diff(cells, axis=0)).sum(axis=1)
    length = np.where(steps == 2, routing.SQRT2, 1.0)
    return float((length * (values[:-1] + values[1:]) * 0.5).sum() * grid.cell_m), int(
        blocked.sum()
    )


def polyline(grid: Grid, cells: NDArray[np.int64]) -> list[tuple[float, float]]:
    """Cell centres of a route, with the points dropped where the direction does not change."""
    points = [grid.centre(int(r), int(c)) for r, c in cells]
    if len(cells) < 3:
        return points
    moves = np.diff(cells, axis=0)
    keep = [0] + [i for i in range(1, len(cells) - 1) if (moves[i - 1] != moves[i]).any()]
    return [points[i] for i in keep] + [points[-1]]


def length_of(points: list[tuple[float, float]]) -> float:
    return float(sum(math.dist(a, b) for a, b in itertools.pairwise(points)))


def wkt(points: list[tuple[float, float]]) -> str:
    if len(points) == 1:
        points = [points[0], points[0]]
    return "LINESTRING(" + ", ".join(f"{x:.2f} {y:.2f}" for x, y in points) + ")"


def dilate(mask: NDArray[np.bool_], cells: int) -> NDArray[np.bool_]:
    """The mask grown by `cells` in the 8 directions (a square of side 2 x cells + 1)."""
    out = mask.copy()
    for _ in range(cells):
        rows = out.copy()  # north and south first, then east and west of that: a square
        rows[1:, :] |= out[:-1, :]
        rows[:-1, :] |= out[1:, :]
        out = rows.copy()
        out[:, 1:] |= rows[:, :-1]
        out[:, :-1] |= rows[:, 1:]
    return out


def band_mask(
    fine: Grid,
    guide: Grid,
    start: tuple[int, int],
    goal: tuple[int, int],
    band: float = BAND,
    pad_m: float = PAD_M,
) -> tuple[NDArray[np.bool_], float]:
    """The fine cells under the cost band of the guide, and the cost of the best coarse route.

    start and goal are guide cells. A guide cell is in the band when the least cost from the start
    to it plus the least cost from it to the goal is at most (1 + band) x the best coarse cost.
    """
    from_start = routing.distance_field(guide.values, start, guide.cell_m)
    from_goal = routing.distance_field(guide.values, goal, guide.cell_m)
    best = float(from_start[goal])
    if not math.isfinite(best):
        return np.zeros(fine.shape, dtype=np.bool_), best
    coarse = dilate((from_start + from_goal) <= (1 + band) * best,
                    math.ceil(pad_m / guide.cell_m))  # fmt: skip
    ratio = guide.cell_m / fine.cell_m  # both grids share their north-west corner
    rows = np.minimum((np.arange(fine.shape[0]) / ratio).astype(np.int64), coarse.shape[0] - 1)
    cols = np.minimum((np.arange(fine.shape[1]) / ratio).astype(np.int64), coarse.shape[1] - 1)
    return coarse[np.ix_(rows, cols)], best


# ---------------------------------------------------------------- one route


def guide_grid(fine: Grid, how: str, level_m: int = GUIDE_M) -> Grid:
    """A coarse grid made of the passable fine cells: their 10th percentile, minimum or mean.

    The fine cells are cut into quarters first when the coarse cell does not hold whole ones
    (25 m of 2 m cells), so every part counts by its area. A coarse cell without a passable fine
    cell cannot be crossed.
    """
    if how not in GUIDES:
        msg = f"guide {how}: give one of {', '.join(GUIDES)}"
        raise CoreError(msg)
    ratio = level_m / fine.cell_m
    values, k = (fine.values, int(ratio)) if ratio == int(ratio) else (
        np.repeat(np.repeat(fine.values, 2, axis=0), 2, axis=1), int(2 * ratio))  # fmt: skip
    n, m = values.shape[0] // k, values.shape[1] // k
    blocks = np.where(values > 0, values, np.nan)[: n * k, : m * k].reshape(n, k, m, k)
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a block without a passable cell
        if how == "p10":
            coarse = np.nanpercentile(blocks, 10, axis=(1, 3))
        elif how == "min":
            coarse = np.nanmin(blocks, axis=(1, 3))
        else:
            coarse = np.nanmean(blocks, axis=(1, 3))
    coarse = np.where(np.isnan(coarse), costsurface.BARRIER_VALUE, coarse).astype(np.float32)
    return Grid(coarse, fine.x_min, fine.y_max, float(level_m))


@dataclass(frozen=True)
class Grids:
    """The grids of one cost area: 2, 10 and 25 m cost, the 100 m complexity score, the guides."""

    levels: dict[str, Grid]
    complexity: Grid
    guides: dict[str, Grid] = field(default_factory=dict)

    @classmethod
    def of_area(cls, folder: Path) -> Grids:
        levels = {str(m): read_grid(folder / f"cost_{m}m.vrt") for m in (2, 10, 25)}
        return cls(levels, read_grid(folder / "complexity_100m.vrt"))

    def guide(self, how: str) -> Grid:
        if how not in self.guides:
            self.guides[how] = guide_grid(self.levels["2"], how)
        return self.guides[how]


@dataclass(frozen=True)
class Run:
    resolution: str
    method: str
    start: tuple[float, float]
    goal: tuple[float, float]
    start_snap_m: float
    goal_snap_m: float
    reachable: bool
    cost: float | None
    cost_2m: float | None
    blocked_2m: int | None
    length_m: float | None
    explored: int
    grid_cells: int
    allowed_cells: int
    seconds: float
    points: list[tuple[float, float]]
    corridor: dict[str, Any] = field(default_factory=dict)


def _unreachable(resolution: str, method: str, start: tuple[float, float],
                 goal: tuple[float, float], snaps: tuple[float, float], explored: int,
                 grid: Grid, allowed: int, seconds: float,
                 corridor: dict[str, Any]) -> Run:  # fmt: skip
    return Run(resolution, method, start, goal, snaps[0], snaps[1], False, None, None, None,
               None, explored, grid.values.size, allowed, seconds, [], corridor)  # fmt: skip


def route(
    grids: Grids,
    start: tuple[float, float],
    goal: tuple[float, float],
    resolution: str,
    *,
    method: str = "astar",
    cap: float = DEFAULT_COST_MODEL.cap,
    guide: str = GUIDE,
    band: float = BAND,
) -> Run:
    """Search one route at one resolution and cost its line again on the 2 m surface."""
    if resolution == "hybrid":
        return _hybrid(grids, start, goal, method=method, guide=guide, band=band)
    if resolution not in grids.levels and not resolution.startswith("guide:"):
        msg = f"resolution {resolution}: give one of {', '.join(RESOLUTIONS)}"
        raise CoreError(msg)
    fine = grids.levels["2"]
    if resolution.startswith("guide:"):
        grid = grids.guide(resolution.removeprefix("guide:"))
    else:
        grid = grids.levels[resolution]
    sr, sc, s_snap = snap_cell(grid, *start)
    gr, gc, g_snap = snap_cell(grid, *goal)
    began = time.perf_counter()
    found = routing.search(grid.values, (sr, sc), (gr, gc), grid.cell_m,
                           estimate=method == "astar")  # fmt: skip
    seconds = time.perf_counter() - began
    if not found.reachable:
        return _unreachable(resolution, method, start, goal, (s_snap, g_snap), found.explored,
                            grid, grid.values.size, seconds, {})  # fmt: skip
    points = polyline(grid, found.cells)
    if resolution == "2":
        cost_2m, blocked = found.cost, 0
    else:  # the line between the true 2 m end cells, through the coarse cell centres
        fr, fc, _ = snap_cell(fine, *start)
        tr, tc, _ = snap_cell(fine, *goal)
        line = [fine.centre(fr, fc), *points[1:-1], fine.centre(tr, tc)]
        cost_2m, blocked = cost_along(fine, line_cells(fine, line), cap)
    return Run(resolution, method, start, goal, s_snap, g_snap, True, found.cost, cost_2m,
               blocked, length_of(points), found.explored, grid.values.size, grid.values.size,
               seconds, points)  # fmt: skip


def _search_within(fine: Grid, start: tuple[int, int], goal: tuple[int, int],
                   allowed: NDArray[np.bool_], *, estimate: bool) -> routing.Search:  # fmt: skip
    """Search only the bounding box of the allowed cells: memory follows the band, not the area."""
    rows, cols = np.flatnonzero(allowed.any(axis=1)), np.flatnonzero(allowed.any(axis=0))
    r0, r1, c0, c1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    found = routing.search(np.ascontiguousarray(fine.values[r0:r1, c0:c1]),
                           (start[0] - r0, start[1] - c0), (goal[0] - r0, goal[1] - c0),
                           fine.cell_m, allowed=np.ascontiguousarray(allowed[r0:r1, c0:c1]),
                           estimate=estimate)  # fmt: skip
    if found.reachable:
        found = dataclasses.replace(found, cells=found.cells + np.array([r0, c0]))
    return found


def _hybrid(grids: Grids, start: tuple[float, float], goal: tuple[float, float], *,
            method: str, guide: str, band: float) -> Run:  # fmt: skip
    began = time.perf_counter()
    coarse, fine = grids.guide(guide), grids.levels["2"]
    sr, sc, s_snap = snap_cell(fine, *start)
    gr, gc, g_snap = snap_cell(fine, *goal)
    coarse_start, coarse_goal = snap_cell(coarse, *start)[:2], snap_cell(coarse, *goal)[:2]
    explored, width = 0, band
    for widenings in range(MAX_WIDENINGS + 2):
        whole = widenings > MAX_WIDENINGS
        if whole:  # the band found nothing: search the whole grid
            allowed, best = np.ones(fine.shape, dtype=np.bool_), math.nan
        else:
            allowed, best = band_mask(fine, coarse, coarse_start, coarse_goal, width)
        allowed[sr, sc] = allowed[gr, gc] = True
        found = _search_within(fine, (sr, sc), (gr, gc), allowed, estimate=method == "astar")
        explored += found.explored
        corridor = {"guide": guide, "guide_m": coarse.cell_m, "band": width, "pad_m": PAD_M,
                    "widenings": widenings, "whole_grid": whole,
                    "coarse_cost": None if math.isnan(best) else best}  # fmt: skip
        if found.reachable:
            points = polyline(fine, found.cells)
            return Run("hybrid", method, start, goal, s_snap, g_snap, True, found.cost,
                       found.cost, 0, length_of(points), explored, fine.values.size,
                       int(allowed.sum()), time.perf_counter() - began, points,
                       corridor)  # fmt: skip
        width *= 2
    return _unreachable("hybrid", method, start, goal, (s_snap, g_snap), explored, fine,
                        fine.values.size, time.perf_counter() - began, corridor)  # fmt: skip


# ---------------------------------------------------------------- storage

RUN_INSERT_SQL = """
INSERT INTO core.route_run (cost_build_id, request, route_pair_id, resolution, method, variant,
    start_geom, goal_geom, start_snap_m, goal_snap_m, reachable, cost, cost_2m, blocked_2m,
    length_m, explored, grid_cells, allowed_cells, corridor, seconds, geom)
VALUES (%s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 25832),
    ST_SetSRID(ST_MakePoint(%s, %s), 25832), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
    ST_GeomFromText(%s, 25832))
RETURNING route_run_id
"""
RUNS_SQL = """
SELECT route_run_id, request, route_pair_id, resolution, method, variant, reachable, cost,
       cost_2m, blocked_2m, length_m, explored, allowed_cells, seconds, ST_AsBinary(geom)
FROM core.route_run WHERE route_run_id = ANY(%s) AND geom IS NOT NULL ORDER BY route_run_id
"""


def store(conn: psycopg.Connection[Any], build_id: int, request: str, run: Run, *,
          pair_id: int | None = None, variant: str = "") -> int:  # fmt: skip
    row = conn.execute(
        RUN_INSERT_SQL,
        (build_id, request, pair_id, run.resolution, run.method, variant, *run.start, *run.goal,
         round(run.start_snap_m, 3), round(run.goal_snap_m, 3), run.reachable, run.cost,
         run.cost_2m, run.blocked_2m, run.length_m, run.explored, run.grid_cells,
         run.allowed_cells, json.dumps(run.corridor, sort_keys=True), round(run.seconds, 4),
         wkt(run.points) if run.reachable else None),
    ).fetchone()  # fmt: skip
    if row is None:
        raise CoreError("the route run was not stored")
    return int(row[0])


def write_routes(conn: psycopg.Connection[Any], path: Path, run_ids: list[int]) -> None:
    """A read-only GeoPackage of the routes of some runs, written to a scratch name first."""
    with conn.cursor() as cursor:
        cursor.execute(RUNS_SQL, (run_ids,))
        rows = cursor.fetchall()
        description = cursor.description or []
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, scratch = tempfile.mkstemp(suffix=".gpkg", dir=path.parent)
    os.close(handle)
    Path(scratch).unlink()
    fields = [(d.name, d.type_code) for d in description[:-1]]
    sitepack.write_layer(Path(scratch), "routes", "LineString", fields, rows)
    Path(scratch).chmod(0o444)
    os.replace(scratch, path)


# ---------------------------------------------------------------- a wind unit and its substation


@dataclass(frozen=True)
class RouteResult:
    request: str
    substation: str
    distance_m: float
    area: costsurface.AreaResult
    runs: list[tuple[int, Run]]
    package: Path


def route_unit(
    conn: psycopg.Connection[Any],
    data_dir: Path,
    unit_key: str,
    files: TileFiles,
    *,
    resolutions: tuple[str, ...] = ("hybrid",),
    model: CostModel = DEFAULT_COST_MODEL,
    workers: int = 1,
    env: str | None = None,
    raw: Path | None = None,
) -> RouteResult:
    """Route a wind unit to its nearest strict substation over the cost surface of the pair."""
    request = f"pair:{unit_key}"
    area = costsurface.build_area(conn, data_dir, request, files, model=model, workers=workers,
                                  env=env, raw=raw)  # fmt: skip
    unit = conn.execute(costsurface.UNIT_SQL, (unit_key,)).fetchone()
    station = None if unit is None else conn.execute(costsurface.NEAREST_SQL, unit).fetchone()
    if unit is None or station is None:
        msg = f"{request}: the wind unit or its substation is gone"
        raise CoreError(msg)
    grids = Grids.of_area(area.folder / "areas" / area.area.key)
    start, goal = (float(unit[0]), float(unit[1])), (float(station[1]), float(station[2]))
    runs = []
    for resolution in resolutions:
        run = route(grids, start, goal, resolution, cap=model.cap)
        runs.append((store(conn, area.build_id, request, run), run))
    ids = [i for i, _ in runs]
    package = data_dir / "routes" / area.area.key / f"routes_{ids[0]}-{ids[-1]}.gpkg"
    write_routes(conn, package, ids)
    return RouteResult(request, str(station[0]), math.dist(start, goal), area, runs, package)


def format_route(result: RouteResult) -> list[str]:
    lines = [
        f"route {result.request} to substation {result.substation}"
        f" ({result.distance_m:,.0f} m straight), cost build {result.area.build_id}",
        f"{'run':>6} {'res':>6} {'cost':>12} {'cost at 2 m':>12} {'blocked':>7} {'length m':>10}"
        f" {'explored':>12} {'seconds':>8}",
    ]
    for run_id, run in result.runs:
        if not run.reachable:
            lines.append(f"{run_id:>6} {run.resolution:>6}  unreachable")
            continue
        lines.append(
            f"{run_id:>6} {run.resolution:>6} {run.cost:>12,.1f} {run.cost_2m:>12,.1f}"
            f" {run.blocked_2m:>7} {run.length_m:>10,.0f} {run.explored:>12,} {run.seconds:>8.2f}"
        )
    lines.append(f"routes: {result.package}")
    return lines


# ---------------------------------------------------------------- test pairs of a site


@dataclass(frozen=True)
class Pair:
    pair_id: int
    ordinal: int
    origin: str
    start: tuple[float, float]
    goal: tuple[float, float]
    unit_key: str | None
    substation_key: str | None


PAIRS_SQL = """
SELECT route_pair_id, ordinal, origin, ST_X(start_geom), ST_Y(start_geom), ST_X(goal_geom),
       ST_Y(goal_geom), unit_key, substation_key
FROM core.route_pair WHERE profile = %s AND rule = %s ORDER BY ordinal
"""
REAL_SQL = """
SELECT u.unit_key, s.key, ST_X(u.geom), ST_Y(u.geom), s.x, s.y
FROM core.wind_unit_current u
CROSS JOIN LATERAL (
    SELECT coalesce(osm_key, feature_id::text) AS key, ST_X(location) AS x, ST_Y(location) AS y,
           location
    FROM core.substation_current WHERE in_strict AND location IS NOT NULL
    ORDER BY location <-> u.geom, feature_id LIMIT 1
) s
WHERE u.in_inclusive AND u.geom IS NOT NULL
  AND u.geom && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)
  AND s.location && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)
  AND ST_Distance(u.geom, s.location) >= %(min_m)s
ORDER BY u.unit_key
"""
PAIR_INSERT_SQL = """
INSERT INTO core.route_pair (profile, rule, ordinal, origin, unit_key, substation_key,
    start_geom, goal_geom, distance_m)
VALUES (%s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 25832),
    ST_SetSRID(ST_MakePoint(%s, %s), 25832), %s)
"""


def _passable(grid: Grid, point: tuple[float, float]) -> bool:
    try:
        snap_cell(grid, *point)
    except CoreError:
        return False
    return True


def choose_pairs(
    conn: psycopg.Connection[Any], profile: str, bounds: tuple[int, int, int, int], fine: Grid
) -> list[tuple[str, tuple[float, float], tuple[float, float], str | None, str | None]]:
    """Rule 1: up to three real pairs (one per substation), then seeded random points."""
    x0, y0, x1, y1 = (b + s * SNAP_M for b, s in zip(bounds, (1, 1, -1, -1), strict=True))
    chosen: list[tuple[str, tuple[float, float], tuple[float, float], str | None, str | None]]
    chosen, stations = [], set()
    rows = conn.execute(REAL_SQL, {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "min_m": REAL_MIN_M})
    for unit_key, station, ux, uy, sx, sy in rows.fetchall():
        if len(chosen) == REAL_PAIRS or station in stations:
            continue
        if _passable(fine, (ux, uy)) and _passable(fine, (sx, sy)):
            chosen.append(("wind_unit", (ux, uy), (sx, sy), str(unit_key), str(station)))
            stations.add(station)
    seed = int(hashlib.sha256(f"{profile}:{PAIR_RULE}".encode()).hexdigest()[:8], 16)
    rng = np.random.default_rng(seed)
    for _ in range(100_000):
        if len(chosen) == PAIRS:
            break
        sx, gx = rng.uniform(x0, x1, 2)
        sy, gy = rng.uniform(y0, y1, 2)
        start, goal = (
            (round(float(sx), 1), round(float(sy), 1)),
            (round(float(gx), 1), round(float(gy), 1)),
        )
        if not RANDOM_MIN_M <= math.dist(start, goal) <= RANDOM_MAX_M:
            continue
        if _passable(fine, start) and _passable(fine, goal):
            chosen.append(("random", start, goal, None, None))
    return chosen


def ensure_pairs(conn: psycopg.Connection[Any], profile: str, fine: Grid) -> list[Pair]:
    """The test pairs of a site: chosen once by the rule, then read back."""
    rows = conn.execute(PAIRS_SQL, (profile, PAIR_RULE)).fetchall()
    if not rows:
        bounds = sitepack.approved_site(conn, profile).bounds
        for ordinal, (origin, start, goal, unit, station) in enumerate(
            choose_pairs(conn, profile, bounds, fine), start=1
        ):
            conn.execute(PAIR_INSERT_SQL, (profile, PAIR_RULE, ordinal, origin, unit, station,
                                           *start, *goal, math.dist(start, goal)))  # fmt: skip
        rows = conn.execute(PAIRS_SQL, (profile, PAIR_RULE)).fetchall()
    return [
        Pair(
            int(r[0]),
            int(r[1]),
            str(r[2]),
            (float(r[3]), float(r[4])),
            (float(r[5]), float(r[6])),
            r[7],
            r[8],
        )
        for r in rows
    ]


# ---------------------------------------------------------------- the resolution study

STUDY_SQL = """
WITH runs AS (SELECT * FROM core.route_run WHERE route_run_id = ANY(%s)),
ref AS (
    SELECT DISTINCT ON (route_pair_id) route_pair_id, geom AS ref_geom, cost AS ref_cost
    FROM runs WHERE resolution = '2' AND method = 'astar' AND variant = '' AND reachable
    ORDER BY route_pair_id, route_run_id DESC
)
SELECT r.route_run_id, p.ordinal, p.origin, round(p.distance_m), r.resolution, r.method,
       r.variant, r.reachable, r.cost, r.cost_2m, ref.ref_cost, r.blocked_2m, r.length_m,
       r.explored, r.allowed_cells, r.grid_cells, r.seconds, d.mean_m, d.within,
       CASE WHEN r.reachable THEN ST_HausdorffDistance(r.geom, ref.ref_geom) END
FROM runs r
JOIN core.route_pair p USING (route_pair_id)
LEFT JOIN ref USING (route_pair_id)
LEFT JOIN LATERAL (
    SELECT avg(ST_Distance(q.geom, ref.ref_geom)) AS mean_m,
           avg((ST_Distance(q.geom, ref.ref_geom) <= 10)::int) AS within
    FROM ST_DumpPoints(ST_Segmentize(r.geom, 2)) q
) d ON r.reachable
ORDER BY p.ordinal, r.route_run_id
"""
STUDY_COLUMNS = (
    "run", "pair", "origin", "distance_m", "resolution", "method", "variant", "reachable", "cost",
    "cost_2m", "ref_cost", "blocked_2m", "length_m", "explored", "allowed_cells", "grid_cells",
    "seconds", "mean_dev_m", "within_10m", "max_dev_m",
)  # fmt: skip


@dataclass(frozen=True)
class StudyResult:
    profile: str
    area: costsurface.AreaResult
    pairs: list[Pair]
    run_ids: list[int]
    rows: list[dict[str, Any]]
    package: Path


def study_rows(conn: psycopg.Connection[Any], run_ids: list[int]) -> list[dict[str, Any]]:
    rows = conn.execute(STUDY_SQL, (run_ids,)).fetchall()
    return [dict(zip(STUDY_COLUMNS, row, strict=True)) for row in rows]


def run_study(
    conn: psycopg.Connection[Any],
    data_dir: Path,
    profile: str,
    files: TileFiles,
    *,
    model: CostModel = DEFAULT_COST_MODEL,
    workers: int = 1,
    env: str | None = None,
    raw: Path | None = None,
    dijkstra: bool = True,
) -> StudyResult:
    """Every test pair of a site at every resolution, and a 2 m Dijkstra to measure A*."""
    area = costsurface.build_area(conn, data_dir, f"site:{profile}", files, model=model,
                                  workers=workers, env=env, raw=raw)  # fmt: skip
    grids = Grids.of_area(area.folder / "areas" / area.area.key)
    pairs = ensure_pairs(conn, profile, grids.levels["2"])
    run_ids: list[int] = []
    for pair in pairs:
        request = f"study:{profile}:{pair.ordinal}"
        plan = [(r, "astar", GUIDE) for r in RESOLUTIONS] + [("hybrid", "astar", "p10")]
        plan += [("2", "dijkstra", GUIDE)] if dijkstra else []
        found: dict[tuple[str, str, str], Run] = {}
        for resolution, method, guide in plan:
            run = route(grids, pair.start, pair.goal, resolution, method=method, cap=model.cap,
                        guide=guide)  # fmt: skip
            found[resolution, method, guide] = run
            variant = "" if guide == GUIDE else f"guide={guide}"
            run_ids.append(store(conn, area.build_id, request, run, pair_id=pair.pair_id,
                                 variant=variant))  # fmt: skip
        # E5: a hybrid more than GAP dearer than the full 2 m route is searched again with a
        # band twice as wide, at most MAX_WIDENINGS times; the study keeps every attempt, so
        # the band a site needs can be read from the table.
        reference, hybrid = found["2", "astar", GUIDE], found["hybrid", "astar", GUIDE]
        width = BAND
        for _ in range(MAX_WIDENINGS):
            if not (reference.cost and hybrid.cost) or hybrid.cost <= reference.cost * (1 + GAP):
                break
            width *= 2
            hybrid = route(grids, pair.start, pair.goal, "hybrid", band=width)
            run_ids.append(store(conn, area.build_id, request, hybrid, pair_id=pair.pair_id,
                                 variant=f"band={width:g}"))  # fmt: skip
    package = data_dir / "routes" / area.area.key / f"study_{run_ids[0]}-{run_ids[-1]}.gpkg"
    write_routes(conn, package, run_ids)
    return StudyResult(profile, area, pairs, run_ids, study_rows(conn, run_ids), package)


def _pct(value: float | None, ref: float | None) -> str:
    if value is None or not ref:
        return "-"
    return f"{100 * (value - ref) / ref:+.2f}%"


def format_study(result: StudyResult) -> list[str]:
    lines = [
        f"resolution study {result.profile}: {len(result.pairs)} pairs, cost build"
        f" {result.area.build_id}",
        f"{'pair':>4} {'origin':>9} {'km':>5} {'res':>6} {'method':>24} {'cost at 2 m':>12}"
        f" {'vs 2 m':>8} {'blocked':>7} {'mean dev':>8} {'max dev':>8} {'<=10 m':>7}"
        f" {'explored':>12} {'seconds':>8}",
    ]
    for r in result.rows:
        method = r["method"] + (f" {r['variant']}" if r["variant"] else "")
        if not r["reachable"]:
            lines.append(f"{r['pair']:>4} {r['origin']:>9} {'':>5} {r['resolution']:>6}"
                         f" {method:>24}  unreachable")  # fmt: skip
            continue
        lines.append(
            f"{r['pair']:>4} {r['origin']:>9} {r['distance_m'] / 1000:>5.1f} {r['resolution']:>6}"
            f" {method:>24} {r['cost_2m']:>12,.1f} {_pct(r['cost_2m'], r['ref_cost']):>8}"
            f" {r['blocked_2m']:>7} {r['mean_dev_m']:>8.1f} {r['max_dev_m']:>8.1f}"
            f" {100 * r['within_10m']:>6.0f}% {r['explored']:>12,} {r['seconds']:>8.2f}"
        )
    lines.append(f"routes: {result.package}")
    return lines


# ---------------------------------------------------------------- sensitivity (E8)

SENSITIVITY = (
    ("forest", 0.5), ("forest", 2.0), ("residential", 0.5), ("residential", 2.0),
    ("motorway", 0.5), ("motorway", 2.0),
)  # fmt: skip
SENSITIVITY_MAJOR_MINOR = "1.900"  # models 1.900.n are the sensitivity variants of 1.0.0


def sensitivity_model(model: CostModel, kind: str, factor: float, number: int) -> CostModel:
    """The model with one factor multiplied, under a version of its own (1.900.number)."""
    version = f"{SENSITIVITY_MAJOR_MINOR}.{number}"
    if kind == "motorway":
        roads = dict(model.lines["road"])
        old = roads["motorway"]
        roads["motorway"] = dataclasses.replace(old, factor=old.factor * factor)
        return dataclasses.replace(model, version=version, lines={**model.lines, "road": roads})
    value = model.land_use[kind]
    if not isinstance(value, int | float):
        msg = f"sensitivity: {kind} cannot be crossed, so it has no factor to change"
        raise CoreError(msg)
    land_use = {**model.land_use, kind: value * factor}
    return dataclasses.replace(model, version=version, land_use=land_use)


@dataclass(frozen=True)
class SensitivityResult:
    profile: str
    run_ids: list[int]
    rows: list[dict[str, Any]]


def run_sensitivity(
    conn: psycopg.Connection[Any],
    data_dir: Path,
    profile: str,
    files: TileFiles,
    *,
    model: CostModel = DEFAULT_COST_MODEL,
    workers: int = 1,
    env: str | None = None,
    raw: Path | None = None,
) -> SensitivityResult:
    """The full 2 m route of every test pair under each variant, compared with the base route.

    Each variant route is also costed on the base surface: how much dearer the route the variant
    prefers is under the base weights.
    """
    build: dict[str, Any] = {"workers": workers, "env": env, "raw": raw}
    area = costsurface.build_area(conn, data_dir, f"site:{profile}", files, model=model, **build)
    base = Grids.of_area(area.folder / "areas" / area.area.key).levels["2"]
    pairs = ensure_pairs(conn, profile, base)
    runs: list[tuple[int, Run, Run]] = []  # run id, run, base run of its pair
    first: dict[int, Run] = {}
    for pair in pairs:
        run = route(Grids({"2": base}, base), pair.start, pair.goal, "2", cap=model.cap)
        first[pair.pair_id] = run
        runs.append((store(conn, area.build_id, f"sensitivity:{profile}:{pair.ordinal}", run,
                           pair_id=pair.pair_id), run, run))  # fmt: skip
    for number, (kind, factor) in enumerate(SENSITIVITY, start=1):
        variant = sensitivity_model(model, kind, factor, number)
        built = costsurface.build_area(conn, data_dir, f"site:{profile}", files, model=variant,
                                       **build)  # fmt: skip
        fine = Grids.of_area(built.folder / "areas" / built.area.key).levels["2"]
        for pair in pairs:
            run = route(Grids({"2": fine}, fine), pair.start, pair.goal, "2", cap=model.cap)
            run_id = store(conn, built.build_id, f"sensitivity:{profile}:{pair.ordinal}", run,
                           pair_id=pair.pair_id, variant=f"{kind} x{factor:g}")  # fmt: skip
            runs.append((run_id, run, first[pair.pair_id]))
    run_ids = [run_id for run_id, _, _ in runs]
    rows = study_rows(conn, run_ids)
    by_id = {run_id: (run, ref) for run_id, run, ref in runs}
    for row in rows:
        run, ref = by_id[row["run"]]
        row["cost"] = run.cost
        row["base_cost"] = ref.cost
        row["on_base"] = (
            cost_along(base, line_cells(base, run.points), model.cap)[0] if run.reachable else None
        )
    return SensitivityResult(profile, run_ids, rows)


def format_sensitivity(result: SensitivityResult) -> list[str]:
    lines = [
        f"sensitivity {result.profile}: full 2 m A* per pair, each factor x0.5 and x2",
        f"{'pair':>4} {'variant':>16} {'cost':>10} {'vs base':>8} {'on base':>8}"
        f" {'mean dev':>8} {'max dev':>8} {'<=10 m':>7}",
    ]
    for r in result.rows:
        if not r["reachable"]:
            lines.append(f"{r['pair']:>4} {r['variant'] or 'base':>16}  unreachable")
            continue
        lines.append(
            f"{r['pair']:>4} {r['variant'] or 'base':>16} {r['cost']:>10,.1f}"
            f" {_pct(r['cost'], r['base_cost']):>8} {_pct(r['on_base'], r['base_cost']):>8}"
            f" {r['mean_dev_m']:>8.1f} {r['max_dev_m']:>8.1f} {100 * r['within_10m']:>6.0f}%"
        )
    return lines


# ---------------------------------------------------------------- 1 m reference (E4)

FINE_VERSION = "1.901.0"  # model 1.0.0 at 1 m cells, the same halo in metres

REFERENCE_SQL = """
SELECT DISTINCT ON (route_pair_id) route_run_id FROM core.route_run
WHERE cost_build_id = %s AND route_pair_id = ANY(%s) AND resolution = '2' AND method = 'astar'
  AND variant = '' AND reachable
ORDER BY route_pair_id, route_run_id DESC
"""


def fine_model(model: CostModel) -> CostModel:
    """The model at 1 m cells under a version of its own; every factor is the same."""
    return dataclasses.replace(model, version=FINE_VERSION, cell_m=1,
                               halo_cells=model.halo_cells * model.cell_m)  # fmt: skip


def reference_runs(conn: psycopg.Connection[Any], build_id: int, pairs: list[Pair]) -> list[int]:
    """The newest 2 m A* run of every pair on a build (the reference of the comparisons)."""
    rows = conn.execute(REFERENCE_SQL, (build_id, [p.pair_id for p in pairs])).fetchall()
    return [int(row[0]) for row in rows]


def run_reference_1m(
    conn: psycopg.Connection[Any],
    data_dir: Path,
    profile: str,
    files: TileFiles,
    *,
    model: CostModel = DEFAULT_COST_MODEL,
    workers: int = 1,
    env: str | None = None,
    raw: Path | None = None,
) -> StudyResult:
    """The hybrid route of every test pair on the 1 m surface, compared with the 2 m reference.

    Both are least-cost routes of the same model, each on its own cells, so their own costs are
    compared, and their lines. Costing one route on the other's cells is not fair either way: a
    2 m cell centre lies on the corner of four 1 m cells, and a 1 m route passes gaps narrower
    than a 2 m cell, which count as blocked on 2 m (`cost_2m`, `blocked_2m` of the 1 m run).
    """
    build: dict[str, Any] = {"workers": workers, "env": env, "raw": raw}
    area = costsurface.build_area(conn, data_dir, f"site:{profile}", files, model=model, **build)
    base = Grids.of_area(area.folder / "areas" / area.area.key).levels["2"]
    pairs = ensure_pairs(conn, profile, base)
    ours = reference_runs(conn, area.build_id, pairs)
    if len(ours) < len(pairs):
        msg = f"not every pair has a 2 m route on build {area.build_id}; run: route-study {profile}"
        raise CoreError(msg)
    fine_area = costsurface.build_area(conn, data_dir, f"site:{profile}", files,
                                       model=fine_model(model), **build)  # fmt: skip
    grids = Grids.of_area(fine_area.folder / "areas" / fine_area.area.key)
    run_ids: list[int] = []
    for pair in pairs:
        run = route(grids, pair.start, pair.goal, "hybrid", cap=model.cap)
        if run.reachable:
            cost_2m, blocked = cost_along(base, line_cells(base, run.points), model.cap)
            run = dataclasses.replace(run, cost_2m=cost_2m, blocked_2m=blocked)
        run = dataclasses.replace(run, resolution="1")
        run_ids.append(store(conn, fine_area.build_id, f"study:{profile}:{pair.ordinal}", run,
                             pair_id=pair.pair_id))  # fmt: skip
    package = data_dir / "routes" / area.area.key / f"study_{run_ids[0]}-{run_ids[-1]}.gpkg"
    write_routes(conn, package, ours + run_ids)
    rows = study_rows(conn, ours + run_ids)
    return StudyResult(profile, fine_area, pairs, run_ids, rows, package)


def format_reference_1m(result: StudyResult) -> list[str]:
    lines = [
        f"1 m reference {result.profile}: each route's own cost on its own cells (build"
        f" {result.area.build_id})",
        f"{'pair':>4} {'2 m route':>11} {'1 m route':>11} {'1 m vs 2 m':>10} {'1 m on 2 m':>11}"
        f" {'blocked':>7} {'mean dev':>8} {'max dev':>8} {'<=10 m':>7} {'seconds':>8}",
    ]
    by_pair: dict[int, dict[str, dict[str, Any]]] = {}
    for r in result.rows:
        by_pair.setdefault(r["pair"], {})[r["resolution"]] = r
    for pair, runs in sorted(by_pair.items()):
        two, one = runs.get("2"), runs.get("1")
        if not (two and one and one["reachable"]):
            lines.append(f"{pair:>4}  no 1 m route")
            continue
        lines.append(
            f"{pair:>4} {two['cost']:>11,.1f} {one['cost']:>11,.1f}"
            f" {_pct(one['cost'], two['cost']):>10} {one['cost_2m']:>11,.1f}"
            f" {one['blocked_2m']:>7} {one['mean_dev_m']:>8.1f} {one['max_dev_m']:>8.1f}"
            f" {100 * one['within_10m']:>6.0f}% {one['seconds']:>8.2f}"
        )
    return lines
