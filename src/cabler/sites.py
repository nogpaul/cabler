"""Benchmark sites: squares of the states chosen by stored rules, approved or vetoed by a person.

A **survey** works in two stages. First, every square of ``size_m`` (10 km) whose corner lies on
the ``cell_m`` grid (1 km) is measured from a grid of cells: the share inside the state, the
land-cover shares (CORINE), and the wind units and substations of the strict scenarios of the
newest builds. Each cell is measured once and a square is the sum of its cells, so every position
on the grid is a square. Second, per profile, the squares that pass the first limits are examined
best first by the ranking measurement of the profile. A square that overlaps one examined before
is skipped, so the candidates are different places. An examined square gets the measurements that
cost more: the share under protected areas, the number of parcels and the relief of the terrain.
A square that passes every limit is a candidate with a rank; the others are kept as rejected, with
the limits they failed. A profile stops at ``candidates`` candidates or ``examine`` squares.

A person approves or vetoes candidates. A decision follows the square across surveys, a veto moves
the proposal of the profile to its next candidate, and a profile has at most one approved site.
The rules (by version), every survey with a hash of what it examined, every examined square and
every decision are stored.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import psycopg
import rasterio
from rasterio.enums import Resampling

from cabler import core
from cabler.core import CoreError
from cabler.db import ISOLATION_SQL, repeatable_read
from cabler.tilefiles import TileFiles

FIRST = (
    "inside_share",
    "artificial",
    "agricultural",
    "forest",
    "water",
    "wind_units",
    "substations",
)
SECOND = ("protected", "parcels", "relief_m", "terrain_cover")
METRICS = FIRST + SECOND
COVER = ("artificial", "agricultural", "forest", "water")
DECISIONS = ("approved", "vetoed")
PROFILE_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def _limit(value: float) -> str:
    return f"{value:g}"


@dataclass(frozen=True)
class Profile:
    """One kind of site: its state, the measurement that ranks its squares, and its limits."""

    name: str
    state_key: str
    rank_by: str
    minimum: dict[str, float] = field(default_factory=dict)
    maximum: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not PROFILE_NAME.match(self.name):
            msg = f"profile name {self.name!r}: use lower-case letters, digits and _"
            raise CoreError(msg)
        if self.rank_by not in FIRST:
            msg = f"profile {self.name}: rank_by must be one of {', '.join(FIRST)}"
            raise CoreError(msg)
        unknown = sorted((set(self.minimum) | set(self.maximum)) - set(METRICS))
        if unknown:
            msg = f"profile {self.name}: unknown measurements {', '.join(unknown)}"
            raise CoreError(msg)

    def failed(
        self, metrics: Mapping[str, float | None], names: Iterable[str] = METRICS
    ) -> list[str]:
        """The limits the measurements fail, for example ``relief_m<150``; no value fails."""
        wanted = set(names)
        out = []
        for name in sorted(self.minimum.keys() & wanted):
            value = metrics.get(name)
            if value is None or value < self.minimum[name]:
                out.append(f"{name}<{_limit(self.minimum[name])}")
        for name in sorted(self.maximum.keys() & wanted):
            value = metrics.get(name)
            if value is None or value > self.maximum[name]:
                out.append(f"{name}>{_limit(self.maximum[name])}")
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state_key": self.state_key,
            "rank_by": self.rank_by,
            "minimum": dict(sorted(self.minimum.items())),
            "maximum": dict(sorted(self.maximum.items())),
        }


@dataclass(frozen=True)
class SiteRules:
    """The parameters of one survey. A version is never changed; a change is a new version."""

    version: str
    profiles: tuple[Profile, ...] = ()
    cell_m: int = 1000
    size_m: int = 10_000
    margin_m: int = 2000  # the vector layers of a package reach this far beyond the square
    candidates: int = 5
    examine: int = 20
    relief_step_m: int = 10
    land_cover_source: str = "corine_clc5_2021"
    admin_source: str = "bkg_vg250"
    protected_sources: tuple[str, ...] = (
        "bfn_ffh_gebiete",
        "bfn_lsg_hamburg",
        "bfn_lsg_nrw",
        "bfn_nationalparke",
        "bfn_naturschutzgebiete",
        "bfn_vogelschutzgebiete",
    )
    parcel_sources: tuple[str, ...] = ("alkis_hamburg", "alkis_nrw")
    terrain_sources: tuple[str, ...] = ("hamburg_dgm1", "nrw_dgm1")
    power_sources: tuple[str, ...] = ("osm_hamburg", "osm_nrw")  # power lines of a package

    def __post_init__(self) -> None:
        if self.cell_m <= 0 or self.cell_m % 1000:
            msg = "cell_m must be a positive multiple of 1000 (keys are in kilometres)"
            raise CoreError(msg)
        if self.size_m < self.cell_m or self.size_m % self.cell_m:
            msg = "size_m must be a multiple of cell_m"
            raise CoreError(msg)
        if self.margin_m < 0:
            msg = "margin_m must not be negative"
            raise CoreError(msg)
        if not 0 < self.candidates <= self.examine:
            msg = "candidates must be positive and not larger than examine"
            raise CoreError(msg)
        if self.relief_step_m <= 0 or 1000 % self.relief_step_m:
            msg = "relief_step_m must divide 1000, the side of a terrain tile"
            raise CoreError(msg)
        names = [p.name for p in self.profiles]
        if len(set(names)) != len(names):
            msg = "two profiles have the same name"
            raise CoreError(msg)

    @property
    def states(self) -> list[str]:
        return sorted({p.state_key for p in self.profiles})

    def parameters(self) -> dict[str, Any]:
        """Every field except the version, so that no parameter can go unrecorded."""
        values = dataclasses.asdict(self)
        del values["version"]
        values["profiles"] = [p.to_json() for p in self.profiles]
        return {k: list(v) if isinstance(v, tuple) else v for k, v in values.items()}


DEFAULT_SITE_RULES = SiteRules(
    version="1.0.0",
    profiles=(
        Profile(
            "nrw_farmland",
            "05",
            "agricultural",
            minimum={
                "inside_share": 0.99,
                "wind_units": 5,
                "substations": 1,
                "parcels": 1000,
                "terrain_cover": 0.99,
            },
            maximum={"forest": 0.15, "artificial": 0.15, "protected": 0.3, "relief_m": 60},
        ),
        Profile(
            "nrw_hilly_forest",
            "05",
            "forest",
            minimum={
                "inside_share": 0.99,
                "wind_units": 3,
                "substations": 1,
                "parcels": 1000,
                "terrain_cover": 0.99,
                "relief_m": 150,
            },
        ),
        Profile(
            "hamburg_urban",
            "02",
            "artificial",
            minimum={
                "inside_share": 0.99,
                "wind_units": 1,
                "substations": 1,
                "parcels": 1000,
                "terrain_cover": 0.99,
            },
        ),
    ),
)


def site_key(x: int, y: int, size_m: int) -> str:
    """The name of a square: its south-west corner in kilometres and its side."""
    return f"E{x // 1000:04d}N{y // 1000:04d}_{size_m // 1000}k"


@dataclass(frozen=True)
class Square:
    state_key: str
    x: int
    y: int
    size_m: int
    metrics: dict[str, float]  # the measurements of the first stage

    @property
    def key(self) -> str:
        return site_key(self.x, self.y, self.size_m)

    @property
    def bounds(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.size_m, self.y + self.size_m)

    def overlaps(self, other: Square) -> bool:
        return abs(self.x - other.x) < self.size_m and abs(self.y - other.y) < self.size_m


GRID_NAMES = ("inside", *COVER, "wind_units", "substations")


def _share(value: float) -> float:
    """A share rounded to four places and kept between 0 and 1.

    0.0 comes first because max keeps the first of equal values: max(-0.0, 0.0) is -0.0.
    """
    return min(1.0, max(0.0, round(value, 4)))


def squares(
    state_key: str, cells: dict[tuple[int, int], dict[str, float]], rules: SiteRules
) -> list[Square]:
    """Every square of the state whose corner lies on the grid, measured as the sum of its cells.

    ``cells`` holds, per south-west corner, the area inside the state and the land-cover areas in
    square metres and the counts of wind units and substations.
    """
    if not cells:
        return []
    step, n = rules.cell_m, rules.size_m // rules.cell_m
    x0 = min(x for x, _ in cells)
    y0 = min(y for _, y in cells)
    nx = (max(x for x, _ in cells) - x0) // step + 1
    ny = (max(y for _, y in cells) - y0) // step + 1
    # a leading row and column of zeros, so that the sum of any square is four lookups
    grids = {name: np.zeros((nx + 1, ny + 1)) for name in GRID_NAMES}
    for (x, y), values in cells.items():
        i, j = (x - x0) // step + 1, (y - y0) // step + 1
        for name in GRID_NAMES:
            grids[name][i, j] = values.get(name, 0.0)
    sums = {name: grid.cumsum(axis=0).cumsum(axis=1) for name, grid in grids.items()}
    area = float(rules.size_m) ** 2
    out = []
    for i in range(max(nx - n + 1, 0)):
        for j in range(max(ny - n + 1, 0)):

            def total(name: str, i: int = i, j: int = j) -> float:
                s = sums[name]
                return float(s[i + n, j + n] - s[i, j + n] - s[i + n, j] + s[i, j])

            inside = total("inside") / area
            if inside <= 0:
                continue
            # shares are sums of clipped areas: rounding noise must not give -0.0 or 1.0001
            metrics = {"inside_share": _share(inside)}
            metrics.update({name: _share(total(name) / area) for name in COVER})
            metrics["wind_units"] = round(total("wind_units"))
            metrics["substations"] = round(total("substations"))
            out.append(Square(state_key, x0 + i * step, y0 + j * step, rules.size_m, metrics))
    return out


@dataclass(frozen=True)
class Examined:
    profile: str
    square: Square
    examined: int
    rank: int | None
    failed: tuple[str, ...]
    metrics: dict[str, float | None]  # every measurement, both stages

    def stable(self) -> list[Any]:
        """The content without any number the database generated."""
        return [
            self.profile,
            self.square.key,
            self.square.state_key,
            self.examined,
            self.rank,
            list(self.failed),
            [self.metrics.get(name) for name in METRICS],
        ]


Measure = Callable[[Square], dict[str, float | None]]


def select(
    profile: Profile, found: list[Square], rules: SiteRules, measure: Measure
) -> tuple[int, list[Examined]]:
    """The number of squares that pass the first limits, and the squares examined, best first."""
    passing = [
        s
        for s in found
        if s.state_key == profile.state_key and not profile.failed(s.metrics, FIRST)
    ]
    passing.sort(key=lambda s: (-s.metrics[profile.rank_by], s.key))
    examined: list[Examined] = []
    ranked = 0
    for square in passing:
        if len(examined) >= rules.examine or ranked >= rules.candidates:
            break
        if any(square.overlaps(e.square) for e in examined):
            continue
        metrics: dict[str, float | None] = {**square.metrics, **measure(square)}
        failed = tuple(profile.failed(metrics))
        rank = None
        if not failed:
            ranked += 1
            rank = ranked
        examined.append(Examined(profile.name, square, len(examined) + 1, rank, failed, metrics))
    return len(passing), examined


def content_hash(examined: list[Examined]) -> str:
    digest = hashlib.sha256()
    for item in sorted(examined, key=lambda e: (e.profile, e.examined)):
        digest.update(json.dumps(item.stable(), ensure_ascii=True).encode())
        digest.update(b"\n")
    return digest.hexdigest()


# The district polygons of a state, cut into small pieces, give the cells and their area inside the
# state. Districts do not overlap, so the areas of the pieces add up. ST_ClipByBox2D is the fast cut
# by a rectangle; its result may be invalid, but its area is right.
CELLS_SQL = """
WITH pieces AS MATERIALIZED (
    SELECT ST_Subdivide(geom, 64) AS geom
    FROM staging.admin_area_current
    WHERE source_id = %(admin_source)s AND level = 'district' AND state_key = %(state)s
      AND land_flag IN (3, 4) AND geom IS NOT NULL
), cells AS MATERIALIZED (
    SELECT DISTINCT gx * %(cell)s AS x, gy * %(cell)s AS y
    FROM pieces p
    CROSS JOIN LATERAL generate_series(
        floor(ST_XMin(p.geom) / %(cell)s)::int, ceil(ST_XMax(p.geom) / %(cell)s)::int - 1) gx
    CROSS JOIN LATERAL generate_series(
        floor(ST_YMin(p.geom) / %(cell)s)::int, ceil(ST_YMax(p.geom) / %(cell)s)::int - 1) gy
)
SELECT c.x, c.y, sum(ST_Area(ST_ClipByBox2D(p.geom, b.box)))
FROM cells c
CROSS JOIN LATERAL (
    SELECT ST_MakeEnvelope(c.x, c.y, c.x + %(cell)s, c.y + %(cell)s, 25832) AS box) b
JOIN pieces p ON p.geom && b.box
GROUP BY c.x, c.y
ORDER BY c.x, c.y
"""
# Some land-cover polygons have hundreds of thousands of vertices. Each is cut into small pieces
# once, and every piece is cut by the few cells its bounding box covers, so no large polygon is
# read again for every cell.
COVER_SQL = """
WITH pieces AS MATERIALIZED (
    SELECT l.clc_code, ST_Subdivide(l.geom, 256) AS geom
    FROM staging.land_cover_current l
    WHERE l.source_id = %(land_cover_source)s AND l.geom IS NOT NULL
      AND l.geom && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)
)
SELECT gx * %(cell)s AS x, gy * %(cell)s AS y,
       coalesce(sum(m.area) FILTER (WHERE p.clc_code LIKE '1%%'), 0),
       coalesce(sum(m.area) FILTER (WHERE p.clc_code LIKE '2%%'), 0),
       coalesce(sum(m.area) FILTER (WHERE p.clc_code IN ('311', '312', '313')), 0),
       coalesce(sum(m.area) FILTER (WHERE p.clc_code ~ '^[45]'), 0)
FROM pieces p
CROSS JOIN LATERAL generate_series(
    floor(ST_XMin(p.geom) / %(cell)s)::int, ceil(ST_XMax(p.geom) / %(cell)s)::int - 1) gx
CROSS JOIN LATERAL generate_series(
    floor(ST_YMin(p.geom) / %(cell)s)::int, ceil(ST_YMax(p.geom) / %(cell)s)::int - 1) gy
CROSS JOIN LATERAL (
    SELECT ST_Area(ST_ClipByBox2D(p.geom, ST_MakeEnvelope(
        gx * %(cell)s, gy * %(cell)s, (gx + 1) * %(cell)s, (gy + 1) * %(cell)s, 25832))) AS area
) m
GROUP BY gx, gy
"""
WIND_CELLS_SQL = """
SELECT floor(ST_X(geom) / %(cell)s)::bigint * %(cell)s,
       floor(ST_Y(geom) / %(cell)s)::bigint * %(cell)s,
       count(*)
FROM core.wind_unit_current WHERE in_strict AND geom IS NOT NULL
GROUP BY 1, 2
"""
SUBSTATION_CELLS_SQL = """
SELECT floor(ST_X(location) / %(cell)s)::bigint * %(cell)s,
       floor(ST_Y(location) / %(cell)s)::bigint * %(cell)s, count(*)
FROM core.substation_current WHERE in_strict
GROUP BY 1, 2
"""
BOX = "ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)"
PROTECTED_SQL = f"""
SELECT coalesce(ST_Area(ST_Union(ST_Intersection(p.geom, {BOX}))), 0)
FROM staging.protected_area_current p
WHERE p.source_id = ANY(%(sources)s) AND p.geom && {BOX} AND ST_Intersects(p.geom, {BOX})
"""  # noqa: S608 (constants only, every value is a bound parameter)
PARCELS_SQL = f"""
SELECT count(*) FROM staging.parcel_current p
WHERE p.source_id = ANY(%(sources)s) AND p.geom && {BOX} AND ST_Intersects(p.geom, {BOX})
"""  # noqa: S608 (constants only, every value is a bound parameter)
# Tiles that share more than an edge with the square.
TERRAIN_SQL = f"""
SELECT source_id, name, file_sha256, x_min, y_min, x_max, y_max
FROM staging.terrain_tile_current
WHERE source_id = ANY(%(sources)s) AND footprint && {BOX}
  AND x_min < %(x1)s AND x_max > %(x0)s AND y_min < %(y1)s AND y_max > %(y0)s
ORDER BY x_min, y_min, source_id, name
"""  # noqa: S608 (constants only, every value is a bound parameter)
VERSIONS_SQL = """
SELECT source_id, max(version_id) FROM meta.source_version
WHERE status = 'applied' AND source_id = ANY(%s)
GROUP BY source_id
"""
TILE_VERSIONS_SQL = """
SELECT source_id, max(tile_id) FROM staging.terrain_tile_current
WHERE source_id = ANY(%s) GROUP BY source_id
"""
BUILDS_SQL = """
SELECT (SELECT max(build_id) FROM core.build), (SELECT max(wind_build_id) FROM core.wind_build)
"""
RULE_INSERT_SQL = (
    "INSERT INTO core.site_rule_set (version, parameters) VALUES (%s, %s::jsonb)"
    " ON CONFLICT (version) DO NOTHING"
)
RULE_SQL = "SELECT parameters FROM core.site_rule_set WHERE version = %s"
RUN_SQL = """
INSERT INTO core.site_run (rules_version, source_versions, counts, content_hash, isolation)
VALUES (%s, %s::jsonb, %s::jsonb, %s, %s) RETURNING site_run_id
"""
CANDIDATE_SQL = """
INSERT INTO core.site_candidate
    (site_run_id, profile, site_key, examined, rank, failed, state_key, inside_share, artificial,
     agricultural, forest, water, wind_units, substations, protected, parcels, relief_m,
     terrain_cover, geom)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        ST_MakeEnvelope(%s, %s, %s, %s, 25832))
"""


def register_site_rules(conn: psycopg.Connection[Any], rules: SiteRules) -> None:
    """Store the rules version with its parameters; a version that exists with others is refused."""
    wanted = rules.parameters()
    conn.execute(RULE_INSERT_SQL, (rules.version, json.dumps(wanted)))
    row = conn.execute(RULE_SQL, (rules.version,)).fetchone()
    if row is None or row[0] != wanted:
        msg = f"site rules version {rules.version} exists with other parameters; use a new version"
        raise CoreError(msg)


def source_versions(conn: psycopg.Connection[Any], rules: SiteRules) -> dict[str, int]:
    """What the survey reads: the newest applied snapshots, the terrain catalogue and the builds."""
    vector = [rules.land_cover_source, rules.admin_source, *rules.protected_sources]
    vector += list(rules.parcel_sources)
    found = {str(s): int(v) for s, v in conn.execute(VERSIONS_SQL, (vector,)).fetchall()}
    for source in vector:
        if source not in found:
            msg = f"{source}: nothing is applied; run: fetch, load, diff, apply"
            raise CoreError(msg)
    tiles = conn.execute(TILE_VERSIONS_SQL, (list(rules.terrain_sources),)).fetchall()
    terrain = {str(s): int(v) for s, v in tiles}
    for source in rules.terrain_sources:
        if source not in terrain:
            msg = f"{source}: no tiles are catalogued; run: catalogue"
            raise CoreError(msg)
    builds = conn.execute(BUILDS_SQL).fetchone()
    if builds is None or builds[0] is None:
        msg = "no substation build; run: core"
        raise CoreError(msg)
    if builds[1] is None:
        msg = "no wind unit build; run: windcore"
        raise CoreError(msg)
    found.update({f"{source}_tiles": version for source, version in terrain.items()})
    found["core_build"] = int(builds[0])
    found["wind_build"] = int(builds[1])
    return dict(sorted(found.items()))


def measure_cells(
    conn: psycopg.Connection[Any], state_key: str, rules: SiteRules
) -> dict[tuple[int, int], dict[str, float]]:
    """Area inside the state, land-cover areas and point counts of every cell of a state."""
    params: dict[str, Any] = {
        "admin_source": rules.admin_source,
        "state": state_key,
        "cell": rules.cell_m,
        "land_cover_source": rules.land_cover_source,
    }
    cells: dict[tuple[int, int], dict[str, float]] = {}
    for x, y, inside in conn.execute(CELLS_SQL, params).fetchall():
        cells[(int(x), int(y))] = {"inside": float(inside)}
    if not cells:
        return cells
    params["x0"] = min(x for x, _ in cells)
    params["y0"] = min(y for _, y in cells)
    params["x1"] = max(x for x, _ in cells) + rules.cell_m
    params["y1"] = max(y for _, y in cells) + rules.cell_m
    for row in conn.execute(COVER_SQL, params).fetchall():
        cell = cells.get((int(row[0]), int(row[1])))
        if cell is not None:  # the box of the state holds cells of its neighbours too
            cell.update({name: float(value) for name, value in zip(COVER, row[2:], strict=True)})
    for sql, name in ((WIND_CELLS_SQL, "wind_units"), (SUBSTATION_CELLS_SQL, "substations")):
        for x, y, count in conn.execute(sql, params).fetchall():
            if (int(x), int(y)) in cells:
                cells[(int(x), int(y))][name] = float(count)
    return cells


def relief(
    tiles: list[tuple[Any, ...]], square: Square, step: int, files: TileFiles
) -> tuple[float | None, float]:
    """Relief (95th minus 5th percentile of the height) and the share of the square with heights.

    Each tile is read as means of ``step`` by ``step`` metres; no-data stays out of the means.
    """
    side = square.size_m // step
    heights = np.full((side, side), np.nan)
    north = square.y + square.size_m
    for source_id, name, sha256, x_min, y_min, x_max, y_max in tiles:
        cols, rows = round((x_max - x_min) / step), round((y_max - y_min) / step)
        with rasterio.open(files.path(source_id, name, sha256)) as tile:
            data = tile.read(1, out_shape=(rows, cols), resampling=Resampling.average, masked=True)
        values = np.ma.filled(data.astype("float64"), np.nan)
        col0, row0 = round((x_min - square.x) / step), round((north - y_max) / step)
        # the part of the tile inside the square
        c0, r0 = max(col0, 0), max(row0, 0)
        c1, r1 = min(col0 + cols, side), min(row0 + rows, side)
        if c0 < c1 and r0 < r1:
            heights[r0:r1, c0:c1] = values[r0 - row0 : r1 - row0, c0 - col0 : c1 - col0]
    valid = np.isfinite(heights)
    cover = round(float(valid.mean()), 4)
    if not valid.any():
        return None, cover
    low, high = np.percentile(heights[valid], [5, 95])
    return round(float(high - low), 1), cover


class Measurer:
    """The measurements of the second stage, each square measured once."""

    def __init__(self, conn: psycopg.Connection[Any], rules: SiteRules, files: TileFiles) -> None:
        self._conn = conn
        self._rules = rules
        self._files = files
        self._done: dict[str, dict[str, float | None]] = {}

    def __call__(self, square: Square) -> dict[str, float | None]:
        if square.key in self._done:
            return self._done[square.key]
        x0, y0, x1, y1 = square.bounds
        box = {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
        area = float(square.size_m) ** 2
        rules = self._rules
        protected = self._conn.execute(
            PROTECTED_SQL, {**box, "sources": list(rules.protected_sources)}
        ).fetchone()
        parcels = self._conn.execute(
            PARCELS_SQL, {**box, "sources": list(rules.parcel_sources)}
        ).fetchone()
        tiles = self._conn.execute(
            TERRAIN_SQL, {**box, "sources": list(rules.terrain_sources)}
        ).fetchall()
        relief_m, cover = relief(tiles, square, rules.relief_step_m, self._files)
        result: dict[str, float | None] = {
            "protected": round(float(protected[0]) / area, 4) if protected else 0.0,
            "parcels": int(parcels[0]) if parcels else 0,
            "relief_m": relief_m,
            "terrain_cover": cover,
        }
        self._done[square.key] = result
        return result


@dataclass(frozen=True)
class SurveyResult:
    run_id: int
    content_hash: str
    counts: dict[str, int]
    source_versions: dict[str, int]
    examined: list[Examined]
    isolation: str = "unknown"


def _candidate_values(run_id: int, e: Examined) -> tuple[Any, ...]:
    m = e.metrics
    return (
        run_id,
        e.profile,
        e.square.key,
        e.examined,
        e.rank,
        list(e.failed),
        e.square.state_key,
        *(m[name] for name in METRICS),
        *e.square.bounds,
    )


def survey(
    conn: psycopg.Connection[Any],
    files: TileFiles,
    rules: SiteRules = DEFAULT_SITE_RULES,
    *,
    require_snapshot: bool = False,
) -> SurveyResult:
    """Measure the squares of the states, examine the best per profile and store the survey."""
    if not rules.profiles:
        msg = "the rules name no profile"
        raise CoreError(msg)
    with repeatable_read(conn), conn.transaction():
        row = conn.execute(ISOLATION_SQL).fetchone()
        isolation = str(row[0]) if row else "unknown"
        if require_snapshot and isolation not in ("repeatable read", "serializable"):
            msg = f"the survey needs one snapshot, but its transaction runs at '{isolation}'"
            raise CoreError(msg)
        register_site_rules(conn, rules)
        versions = source_versions(conn, rules)
        found: list[Square] = []
        counts: dict[str, int] = {}
        for state_key in rules.states:
            cells = measure_cells(conn, state_key, rules)
            counts[f"cells_{state_key}"] = len(cells)
            found += squares(state_key, cells, rules)
        counts["squares"] = len(found)
        measure = Measurer(conn, rules, files)
        examined: list[Examined] = []
        for profile in rules.profiles:
            passing, chosen = select(profile, found, rules, measure)
            counts[f"{profile.name}_passed_first"] = passing
            counts[f"{profile.name}_examined"] = len(chosen)
            counts[f"{profile.name}_candidates"] = sum(e.rank is not None for e in chosen)
            examined += chosen
        digest = content_hash(examined)
        stored = conn.execute(
            RUN_SQL, (rules.version, json.dumps(versions), json.dumps(counts), digest, isolation)
        ).fetchone()
        run_id = core.returned_id(stored)
        with conn.cursor() as cursor:
            cursor.executemany(CANDIDATE_SQL, [_candidate_values(run_id, e) for e in examined])
    return SurveyResult(run_id, digest, counts, versions, examined, isolation)


NEWEST_RUN_SQL = "SELECT max(site_run_id) FROM core.site_run"
EXAMINED_SQL = """
SELECT rank FROM core.site_candidate WHERE site_run_id = %s AND profile = %s AND site_key = %s
"""
NEWEST_DECISION_SQL = """
SELECT max(decision_id) FROM core.site_decision WHERE profile = %s AND site_key = %s
"""
CURRENT_DECISION_SQL = """
SELECT site_run_id FROM core.site_decision_current WHERE profile = %s AND site_key = %s
"""
DECIDE_SQL = """
INSERT INTO core.site_decision
    (profile, site_key, decision, reason, reviewer, site_run_id, supersedes_decision_id)
VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING decision_id
"""


def record_decision(
    conn: psycopg.Connection[Any],
    profile: str,
    key: str,
    decision: str,
    *,
    reason: str,
    reviewer: str,
) -> int:
    """Record that a person approves or vetoes a candidate of the newest survey.

    A square that has a decision but is no longer a candidate of the newest survey (the data or
    the rules changed) can still be vetoed; the veto names the survey of the earlier decision.
    Without that, an approved site that dropped out would block every other approval.
    """
    if decision not in DECISIONS:
        msg = f"decision must be one of {', '.join(DECISIONS)}"
        raise CoreError(msg)
    if not reason.strip() or not reviewer.strip():
        msg = "a decision needs a reason and a reviewer"
        raise CoreError(msg)
    try:
        with conn.transaction():
            newest = conn.execute(NEWEST_RUN_SQL).fetchone()
            if newest is None or newest[0] is None:
                msg = "there is no site survey yet; run: sites"
                raise CoreError(msg)
            run_id = int(newest[0])
            row = conn.execute(EXAMINED_SQL, (run_id, profile, key)).fetchone()
            if row is None or row[0] is None:
                earlier = conn.execute(CURRENT_DECISION_SQL, (profile, key)).fetchone()
                if decision == "vetoed" and earlier is not None:
                    run_id = int(earlier[0])
                elif row is None:
                    msg = f"{profile}/{key} was not examined by survey {run_id}"
                    raise CoreError(msg)
                else:
                    msg = (
                        f"{profile}/{key} failed the limits of survey {run_id}; it is no candidate"
                    )
                    raise CoreError(msg)
            previous = conn.execute(NEWEST_DECISION_SQL, (profile, key)).fetchone()
            stored = conn.execute(
                DECIDE_SQL,
                (
                    profile,
                    key,
                    decision,
                    reason,
                    reviewer,
                    run_id,
                    previous[0] if previous else None,
                ),
            ).fetchone()
    except psycopg.errors.CheckViolation as exc:
        raise CoreError(exc.diag.message_primary or str(exc)) from exc
    return core.returned_id(stored)


PROPOSAL_SQL = """
SELECT profile, rank, site_key, status, wind_units, substations, agricultural, forest, artificial,
       protected, relief_m, parcels, coalesce(reviewer, '')
FROM core.site_proposal
ORDER BY profile, rank
"""


def proposal_rows(conn: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return conn.execute(PROPOSAL_SQL).fetchall()


def _metric(name: str, value: float | None) -> str:
    if value is None:
        return f"{name} -"
    if name in ("wind_units", "substations", "parcels"):
        return f"{name} {int(value):,}"
    if name == "relief_m":
        return f"relief {value:.0f} m"
    return f"{name} {value:.2f}"


SHOWN = (
    "agricultural",
    "forest",
    "artificial",
    "wind_units",
    "substations",
    "protected",
    "relief_m",
    "parcels",
)


def format_report(result: SurveyResult, rules: SiteRules = DEFAULT_SITE_RULES) -> list[str]:
    c = result.counts
    lines = [
        f"site survey {result.run_id}  hash {result.content_hash[:16]}  rules {rules.version}",
        f"    sources: {', '.join(f'{k} {v}' for k, v in result.source_versions.items())}",
        f"    squares {c['squares']:,} ("
        + ", ".join(f"state {s}: {c[f'cells_{s}']:,} cells" for s in rules.states)
        + ")",
    ]
    for profile in rules.profiles:
        name = profile.name
        lines.append(
            f"    {name}: {c[f'{name}_passed_first']:,} squares pass the first limits; "
            f"examined {c[f'{name}_examined']}, candidates {c[f'{name}_candidates']}"
        )
        for e in (e for e in result.examined if e.profile == name):
            mark = str(e.rank) if e.rank is not None else "-"
            if e.failed:
                lines.append(f"      {mark} {e.square.key}  rejected: {', '.join(e.failed)}")
                continue
            shown = "  ".join(_metric(m, e.metrics.get(m)) for m in SHOWN)
            lines.append(f"      {mark} {e.square.key}  {shown}")
    return lines
