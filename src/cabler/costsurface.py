"""The cost surface: what every 2 m cell of an area costs a cable route, in fixed 1 km tiles.

An area (an approved benchmark site, a wind unit with its nearest strict substation, or a drawn
box) is snapped to the official 1 km grid. Every tile is built once per cost model and data state
(a build) and reused by every later area; its files lie read-only under data/<env>/cost/<build>/
and the database keeps their checksums and figures (core.cost_tile). A tile holds:

- cost_2m: the cost of every cell, relative to farmland (1); -1 cannot be crossed; -9999 no data
- regions_2m: labels of the passable regions (4-connected; after the diagonal check the same as
  8-connected)
- cost_10m, cost_25m: mean cost of the passable fine cells and their share (decision D6)
- complexity_100m: score, cost spread, barrier mix and crossings per 100 m block

The decisions D1 to D7 behind the numbers are in docs/method-notes.md and ADR-0031.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import warnings
from collections.abc import Iterable, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import numpy as np
import psycopg
import rasterio
from numpy.typing import NDArray
from rasterio import features
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.errors import WindowError
from rasterio.transform import Affine, from_origin
from rasterio.warp import reproject
from rasterio.windows import Window

from cabler import db, sitepack
from cabler.core import CoreError
from cabler.costmodel import BARRIER, DEFAULT_COST_MODEL, CostModel, register_cost_model
from cabler.tilefiles import TileFiles

Array = NDArray[Any]
NODATA = -9999.0
BARRIER_VALUE = -1.0
KINDS = ("site", "pair", "box")
FILES = ("cost_2m", "regions_2m", "cost_10m", "cost_25m", "complexity_100m")
COMPLEXITY_BANDS = ("score", "spread", "barrier_mix", "crossing")
# Raised whenever the bytes a tile is written as change (format, compression, layout): the version
# is part of the build key, so old builds keep their recorded checksums and a change gives a new
# build instead of failing the byte-for-byte check (decision E8 of v0.27.0).
WRITER_VERSION = 1
ROMAN = re.compile(r"^(IV|III|II|I)")
SAFE = re.compile(r"[^A-Za-z0-9_.-]")
CRS_25832 = CRS.from_epsg(25832)


# ---------------------------------------------------------------- areas and the grid


@dataclass(frozen=True)
class Area:
    """An area snapped to the tile grid; what was asked for is kept in kind and ref."""

    kind: str
    ref: str
    x_min: int
    y_min: int
    x_max: int
    y_max: int
    note: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}_{SAFE.sub('-', self.ref)}"

    @property
    def km2(self) -> float:
        return (self.x_max - self.x_min) * (self.y_max - self.y_min) / 1e6


def parse_request(text: str) -> tuple[str, str]:
    """site:<profile>, pair:<wind unit key> or box:<x_min>,<y_min>,<x_max>,<y_max>."""
    kind, _, ref = text.partition(":")
    if kind not in KINDS or not ref.strip():
        msg = (
            f"{text!a}: give site:<profile>, pair:<wind unit key> or"
            " box:<x_min>,<y_min>,<x_max>,<y_max> (EPSG:25832)"
        )
        raise CoreError(msg)
    return kind, ref.strip()


def snap(x0: float, y0: float, x1: float, y1: float, tile_m: int) -> tuple[int, int, int, int]:
    """The smallest box of whole tiles that holds the given one."""
    return (
        int(math.floor(x0 / tile_m) * tile_m),
        int(math.floor(y0 / tile_m) * tile_m),
        int(math.ceil(x1 / tile_m) * tile_m),
        int(math.ceil(y1 / tile_m) * tile_m),
    )


def tile_key(x: int, y: int) -> str:
    return f"E{x // 1000:04d}N{y // 1000:04d}"


def tiles_of(area: Area, tile_m: int) -> list[tuple[int, int]]:
    """Lower left corners of the tiles of an area, south to north, west to east."""
    return [
        (x, y)
        for y in range(area.y_min, area.y_max, tile_m)
        for x in range(area.x_min, area.x_max, tile_m)
    ]


def pair_box(
    unit: tuple[float, float], station: tuple[float, float], model: CostModel
) -> tuple[int, int, int, int]:
    """Box around a wind unit and its substation with a margin of a share of their distance."""
    distance = math.dist(unit, station)
    margin = max(float(model.pair_margin_m), model.pair_margin_share * distance)
    return snap(
        min(unit[0], station[0]) - margin,
        min(unit[1], station[1]) - margin,
        max(unit[0], station[0]) + margin,
        max(unit[1], station[1]) + margin,
        model.tile_m,
    )


def parse_box(ref: str, tile_m: int) -> tuple[int, int, int, int]:
    parts = ref.split(",")
    try:
        x0, y0, x1, y1 = (float(p) for p in parts)
    except ValueError:
        msg = f"box:{ref}: give four numbers x_min,y_min,x_max,y_max in EPSG:25832"
        raise CoreError(msg) from None
    if not (x1 > x0 and y1 > y0):
        msg = f"box:{ref}: x_max and y_max must be larger than x_min and y_min"
        raise CoreError(msg)
    return snap(x0, y0, x1, y1, tile_m)


UNIT_SQL = """
SELECT ST_X(geom), ST_Y(geom) FROM core.wind_unit_current
WHERE unit_key = %s AND geom IS NOT NULL ORDER BY source_id LIMIT 1
"""
NEAREST_SQL = """
SELECT coalesce(osm_key, feature_id::text), ST_X(location), ST_Y(location)
FROM core.substation_current WHERE in_strict AND location IS NOT NULL
ORDER BY location <-> ST_SetSRID(ST_MakePoint(%s, %s), 25832), feature_id LIMIT 1
"""
INSIDE_SQL = """
WITH box AS (SELECT ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832) AS g)
SELECT coalesce(ST_Area(ST_Union(ST_Intersection(a.geom, box.g))) / ST_Area(box.g), 0)
FROM box LEFT JOIN staging.admin_area a
  ON a.source_id = %(source)s AND a.level = 'municipality' AND a.valid_to_version_id IS NULL
 AND a.state_key = ANY(%(states)s) AND a.geom && box.g
GROUP BY box.g
"""


def resolve_area(conn: psycopg.Connection[Any], model: CostModel, request: str) -> Area:
    """The snapped area of a request; refused when too large or mostly outside the states."""
    kind, ref = parse_request(request)
    note = ""
    if kind == "site":
        bounds = sitepack.approved_site(conn, ref).bounds
        x0, y0, x1, y1 = snap(*bounds, model.tile_m)
    elif kind == "pair":
        unit = conn.execute(UNIT_SQL, (ref,)).fetchone()
        if unit is None:
            msg = f"pair:{ref}: no located wind unit has this key; see core.wind_unit_current"
            raise CoreError(msg)
        station = conn.execute(NEAREST_SQL, (unit[0], unit[1])).fetchone()
        if station is None:
            msg = "no strict substation in the core; run: core"
            raise CoreError(msg)
        x0, y0, x1, y1 = pair_box((unit[0], unit[1]), (station[1], station[2]), model)
        distance = math.dist((unit[0], unit[1]), (station[1], station[2]))
        note = f"substation {station[0]} at {distance:,.0f} m"
    else:
        x0, y0, x1, y1 = parse_box(ref, model.tile_m)
    area = Area(kind, ref, x0, y0, x1, y1, note)
    if area.km2 > model.max_area_km2:
        msg = (
            f"{request}: {area.km2:,.0f} km2 is more than the {model.max_area_km2:,.0f} km2 the"
            f" model builds at {model.cell_m} m; choose a smaller area"
        )
        raise CoreError(msg)
    return area


def inside_share(conn: psycopg.Connection[Any], model: CostModel, area: Area) -> float:
    row = conn.execute(
        INSIDE_SQL,
        {
            "x0": area.x_min,
            "y0": area.y_min,
            "x1": area.x_max,
            "y1": area.y_max,
            "source": model.admin_source,
            "states": list(model.states),
        },
    ).fetchone()
    return round(float(row[0]) if row is not None and row[0] is not None else 0.0, 6)


# ---------------------------------------------------------------- inputs and builds

VERSIONS_SQL = """
SELECT source_id, max(version_id) FROM meta.source_version
WHERE status = 'applied' AND source_id = ANY(%s) GROUP BY source_id
"""
TERRAIN_STATE_SQL = """
SELECT source_id, max(tile_id), count(*) FROM staging.terrain_tile_current
WHERE source_id = ANY(%s) GROUP BY source_id
"""
OWN_STATE_SQL = """
SELECT count(*), coalesce(max(constraint_id), 0), coalesce(max(retired_at)::text, '')
FROM core.user_constraint
"""
BUILD_INSERT_SQL = """
INSERT INTO core.cost_build (model_version, inputs, inputs_hash, folder) VALUES (%s, %s, %s, %s)
ON CONFLICT (model_version, inputs_hash) DO NOTHING
"""
BUILD_SQL = """
SELECT cost_build_id, folder FROM core.cost_build WHERE model_version = %s AND inputs_hash = %s
"""


def vector_sources(model: CostModel) -> list[str]:
    return [
        *model.land_use_sources, *model.building_sources, *model.protected_sources,
        *model.restriction_sources, *model.line_sources, model.admin_source,
    ]  # fmt: skip


def read_inputs(conn: psycopg.Connection[Any], model: CostModel) -> dict[str, Any]:
    """What a build reads: snapshots, terrain catalogue state, own constraints, writer version."""
    wanted = vector_sources(model)
    found: dict[str, Any] = {
        str(s): int(v) for s, v in conn.execute(VERSIONS_SQL, (wanted,)).fetchall()
    }
    missing = [s for s in wanted if s not in found]
    if missing:
        msg = f"nothing is applied for {', '.join(missing)}; run: fetch, load, diff, apply"
        raise CoreError(msg)
    rows = conn.execute(TERRAIN_STATE_SQL, (list(model.terrain_sources),)).fetchall()
    terrain = {str(s): f"{int(t)}:{int(n)}" for s, t, n in rows}
    for source in model.terrain_sources:
        if source not in terrain:
            msg = f"{source}: no tiles are catalogued; run: catalogue"
            raise CoreError(msg)
    found.update({f"{s}_tiles": v for s, v in terrain.items()})
    own = conn.execute(OWN_STATE_SQL).fetchone()
    if own is None:  # an aggregate always returns a row
        raise CoreError("the own constraints could not be counted")
    found["own_constraints"] = f"{int(own[0])}:{int(own[1])}:{own[2]}"
    found["writer"] = WRITER_VERSION
    return dict(sorted(found.items()))


def inputs_hash(inputs: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def ensure_build(
    conn: psycopg.Connection[Any], model: CostModel, inputs: Mapping[str, Any]
) -> tuple[int, str]:
    digest = inputs_hash(inputs)
    folder = f"{model.version}_{digest[:12]}"
    conn.execute(
        BUILD_INSERT_SQL, (model.version, json.dumps(inputs, sort_keys=True), digest, folder)
    )
    row = conn.execute(BUILD_SQL, (model.version, digest)).fetchone()
    if row is None:
        msg = f"cost build {folder} was not stored"
        raise CoreError(msg)
    return int(row[0]), str(row[1])


# ---------------------------------------------------------------- reading one tile

BOX = "ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)"
CLIPPED = f"""
SELECT {{columns}}, ST_AsGeoJSON(g, 2) FROM (
    SELECT {{columns}}, {{geometry}} AS g, {{order}} AS o
    FROM {{table}}
    WHERE {{where}} AND geom && {BOX}
) s WHERE g IS NOT NULL AND NOT ST_IsEmpty(g) ORDER BY o
"""  # noqa: S608 (constants of this module)
LAND_SQL = CLIPPED.format(
    columns="class_code",
    geometry=f"ST_ClipByBox2D(geom, {BOX})",
    order="source_id || '/' || feature_key",
    table="staging.land_use",
    where="valid_to_version_id IS NULL AND source_id = ANY(%(sources)s) AND class_code IS NOT NULL",
)
BUILDING_SQL = CLIPPED.format(
    columns="category",
    geometry=f"ST_ClipByBox2D(geom, {BOX})",
    order="source_id || '/' || feature_key",
    table="staging.building",
    where="valid_to_version_id IS NULL AND source_id = ANY(%(sources)s) AND NOT below_ground"
    " AND category = ANY(%(categories)s)",
)
PROTECTED_SQL = CLIPPED.format(
    columns="kind, zone",
    geometry=f"ST_ClipByBox2D(geom, {BOX})",
    order="source_id || '/' || feature_key",
    table="staging.protected_area",
    where="valid_to_version_id IS NULL AND source_id = ANY(%(sources)s)",
)
RESTRICTION_SQL = CLIPPED.format(
    columns="kind, status, zone",
    geometry=f"ST_ClipByBox2D(geom, {BOX})",
    order="source_id || '/' || feature_key",
    table="staging.restriction_area",
    where="valid_to_version_id IS NULL AND source_id = ANY(%(sources)s)",
)
LINE_SQL = CLIPPED.format(
    columns="kind, class",
    # ST_ClipByBox2D, not ST_Intersection: GEOS 3.9.0 (in the database image) returns an empty
    # line for a line that runs exactly east-west or north-south wholly inside the box
    geometry=f"ST_Buffer(ST_ClipByBox2D(geom, {BOX}), w.half, 'quad_segs=2')",
    order="source_id || '/' || osm_key",
    table="staging.osm_line_feature JOIN jsonb_to_recordset(%(widths)s::jsonb)"
    " AS w(k text, c text, half float8) ON w.k = kind AND w.c = class",
    where="valid_to_version_id IS NULL AND source_id = ANY(%(sources)s)"
    " AND NOT bridge AND NOT tunnel",
)
OWN_SQL = CLIPPED.format(
    columns="effect, factor",
    geometry="geom",
    order="constraint_id",
    table="core.user_constraint_current",
    where="true",
)
TERRAIN_SQL = f"""
SELECT source_id, name, file_sha256 FROM staging.terrain_tile_current
WHERE source_id = ANY(%(sources)s) AND footprint && {BOX}
ORDER BY source_id, name
"""  # noqa: S608 (constants of this module)


@dataclass
class Layers:
    """The inputs of one tile with its halo, cell by cell."""

    base: Array  # land-use factor; NaN where no land use (or where the land use is a barrier)
    base_barrier: Array
    designation: Array  # largest factor of protection and water law, 1 where none
    designation_barrier: Array
    lines: Array  # largest factor of a road or railway, 1 where none
    waterways: Array  # largest factor of a waterway, 1 where none
    base_water: Array  # land use on which a waterway line adds nothing (model.waterway_free_on)
    buildings: Array
    own_barrier: Array
    own_avoid: Array  # largest avoid factor, 1 where none
    own_prefer: Array  # smallest prefer factor, 1 where none
    height: Array  # metres; NaN where no terrain


def _shape_of(model: CostModel) -> tuple[int, int]:
    side = model.tile_m // model.cell_m + 2 * model.halo_cells
    return side, side


def burn(
    items: Iterable[tuple[str, float]],
    shape: tuple[int, int],
    transform: Affine,
    *,
    fill: float,
    keep: str = "max",
    all_touched: bool = False,
) -> Array:
    """Draw GeoJSON shapes with a value each; where they overlap the largest (or smallest) wins."""
    shapes = [(json.loads(g), v) for g, v in items]
    if not shapes:
        return np.full(shape, fill, dtype="float32")
    # stable sort: the painter's order makes the last value win, so sort so that it is the wanted
    shapes.sort(key=lambda s: s[1], reverse=keep == "min")
    burned: Array = features.rasterize(
        shapes, out_shape=shape, transform=transform, fill=fill, dtype="float32",
        all_touched=all_touched,
    )  # fmt: skip
    return burned


def designation_factor(model: CostModel, kind: str, zone: str | None, status: str | None) -> Any:
    """The factor of a protected or restricted area under the model; None when it adds nothing."""
    if kind == "biosphere_zone":
        return model.biosphere.get(zone or "")
    if kind == "water_protection":
        match = ROMAN.match(zone or "")
        if match is None or status == "historical":
            return None
        table = model.water_zone_planned if status == "planned" else model.water_zone
        return table.get(match.group(1))
    if kind == "flood_zone":
        return model.flood_zone if status in ("designated", "provisional", "determined") else None
    return model.protected.get(kind)


def read_layers(
    conn: psycopg.Connection[Any], files: TileFiles, model: CostModel, x: int, y: int
) -> Layers:
    """Everything one tile needs, with a halo of model.halo_cells cells on every side."""
    pad = model.halo_cells * model.cell_m
    box = {"x0": x - pad, "y0": y - pad, "x1": x + model.tile_m + pad, "y1": y + model.tile_m + pad}
    shape = _shape_of(model)
    transform = from_origin(box["x0"], box["y1"], model.cell_m, model.cell_m)

    classes = list(model.land_use)
    land = conn.execute(LAND_SQL, {**box, "sources": list(model.land_use_sources)}).fetchall()
    # the cadastre does not overlap, so the order only matters on shared edges: by key, as read
    index = _burn_in_order(land, classes, shape, transform)
    factors = np.array(
        [np.nan] + [np.nan if model.land_use[c] == BARRIER else model.land_use[c] for c in classes],
        dtype="float32",
    )
    barriers = np.array([False] + [model.land_use[c] == BARRIER for c in classes])

    designated: list[tuple[str, float]] = []
    designated_barrier: list[tuple[str, float]] = []
    params = {**box, "sources": list(model.protected_sources)}
    for kind, zone, g in conn.execute(PROTECTED_SQL, params).fetchall():
        _sort_factor(designation_factor(model, kind, zone, None), g, designated, designated_barrier)
    params = {**box, "sources": list(model.restriction_sources)}
    for kind, status, zone, g in conn.execute(RESTRICTION_SQL, params).fetchall():
        factor = designation_factor(model, kind, zone, status)
        _sort_factor(factor, g, designated, designated_barrier)

    widths = [
        {"k": kind, "c": name, "half": line.width_m / 2}
        for kind, classes_ in model.lines.items()
        for name, line in classes_.items()
    ]
    params = {**box, "sources": list(model.line_sources), "widths": json.dumps(widths)}
    found = conn.execute(LINE_SQL, params).fetchall()
    lines = [(g, float(model.lines[k][c].factor)) for k, c, g in found if k != "waterway"]
    waterways = [(g, float(model.lines[k][c].factor)) for k, c, g in found if k == "waterway"]
    water = np.array([False] + [c in model.waterway_free_on for c in classes])
    params = {
        **box, "sources": list(model.building_sources),
        "categories": list(model.barrier_buildings),
    }  # fmt: skip
    buildings = [(g, 1.0) for _, g in conn.execute(BUILDING_SQL, params).fetchall()]
    own = conn.execute(OWN_SQL, box).fetchall()

    return Layers(
        base=factors[index],
        base_barrier=barriers[index],
        designation=burn(designated, shape, transform, fill=1.0),
        designation_barrier=burn(designated_barrier, shape, transform, fill=0.0) > 0,
        # lines are drawn as thin areas with every touched cell: no gap a diagonal step slips by
        lines=burn(lines, shape, transform, fill=1.0, all_touched=True),
        waterways=burn(waterways, shape, transform, fill=1.0, all_touched=True),
        base_water=water[index],
        buildings=burn(buildings, shape, transform, fill=0.0) > 0,
        own_barrier=burn(
            ((g, 1.0) for e, _, g in own if e == "barrier"), shape, transform, fill=0.0
        )
        > 0,
        own_avoid=burn(
            ((g, float(f)) for e, f, g in own if e == "avoid"), shape, transform, fill=1.0
        ),
        own_prefer=burn(
            ((g, float(f)) for e, f, g in own if e == "prefer"),
            shape,
            transform,
            fill=1.0,
            keep="min",
        ),
        height=read_height(conn, files, model, box, shape),
    )


def _burn_in_order(
    land: list[tuple[Any, ...]], classes: list[str], shape: tuple[int, int], transform: Affine
) -> Array:
    shapes = [(json.loads(g), classes.index(c) + 1) for c, g in land if c in classes]
    if not shapes:
        return np.zeros(shape, dtype="int16")
    burned: Array = features.rasterize(
        shapes, out_shape=shape, transform=transform, fill=0, dtype="int16"
    )
    return burned


def _sort_factor(
    factor: Any, geometry: str, numbers: list[tuple[str, float]], barriers: list[tuple[str, float]]
) -> None:
    if factor == BARRIER:
        barriers.append((geometry, 1.0))
    elif factor is not None:
        numbers.append((geometry, float(factor)))


def read_height(
    conn: psycopg.Connection[Any],
    files: TileFiles,
    model: CostModel,
    box: Mapping[str, int],
    shape: tuple[int, int],
) -> Array:
    """Terrain heights averaged onto the cells; NaN where no tile covers a cell."""
    height = np.full(shape, np.nan, dtype="float32")
    transform = from_origin(box["x0"], box["y1"], model.cell_m, model.cell_m)
    rows = conn.execute(TERRAIN_SQL, {**box, "sources": list(model.terrain_sources)}).fetchall()
    for source_id, name, sha256 in rows:
        with rasterio.open(files.path(source_id, name, sha256)) as tile:
            window = tile.window(box["x0"], box["y0"], box["x1"], box["y1"])
            try:
                window = (
                    window.round_offsets()
                    .round_lengths()
                    .intersection(Window(0, 0, tile.width, tile.height))
                )
            except WindowError:  # the tile only touches the box
                continue
            data = tile.read(1, window=window).astype("float32")
            nodata = tile.nodata
            src_transform = tile.window_transform(window)
        if nodata is not None:
            data[data == nodata] = np.nan
        reproject(
            data, height, src_transform=src_transform, src_crs=CRS_25832, src_nodata=np.nan,
            dst_transform=transform, dst_crs=CRS_25832, dst_nodata=np.nan,
            resampling=Resampling.average, init_dest_nodata=False,
        )  # fmt: skip
    return height


# ---------------------------------------------------------------- the arithmetic of a tile


def close_diagonals(mask: Array, limit: int = 10_000) -> Array:
    """Close every place where two blocked cells meet only at a corner (decision D5).

    A route that may step diagonally passes between two cells that touch only at a corner. Of the
    two free cells of such a 2 x 2 block one more is blocked (the upper right one, or the upper left
    one for the other diagonal), until no such block is left.
    """
    a = mask.astype(bool).copy()
    for _ in range(limit):
        nw, ne, sw, se = a[:-1, :-1], a[:-1, 1:], a[1:, :-1], a[1:, 1:]
        falling = nw & se & ~ne & ~sw
        rising = ne & sw & ~nw & ~se
        if not falling.any() and not rising.any():
            return a
        a[:-1, 1:] |= falling
        a[:-1, :-1] |= rising
    msg = "the diagonal check did not settle"  # cannot happen: every round blocks a cell
    raise CoreError(msg)


def slope_percent(height: Array, cell_m: float) -> Array:
    """Slope in per cent from heights; NaN next to a missing height."""
    dy, dx = np.gradient(height.astype("float64"), cell_m)
    return np.asarray(100.0 * np.hypot(dx, dy), dtype="float32")


def slope_factor(slope: Array, steps: Iterable[tuple[float, float]]) -> Array:
    """The factor of the highest step at or below the slope; 1 where the slope is unknown."""
    starts = np.array([s for s, _ in steps], dtype="float64")
    factors = np.array([f for _, f in steps], dtype="float32")
    known = np.isfinite(slope)
    found = np.ones(slope.shape, dtype="float32")
    found[known] = factors[np.searchsorted(starts, slope[known], side="right") - 1]
    return found


def combine(layers: Layers, model: CostModel) -> Array:
    """Decision D2: barrier wins; else base x designation x line x slope x own, in [floor, cap].

    Designations overlap, so of them only the largest counts; a road, railway or waterway is a
    different thing (a crossing), so its factor multiplies. A waterway line adds nothing on land
    use that is already water: the river would count twice.
    """
    nodata = np.isnan(layers.base) & ~layers.base_barrier
    barrier = (
        layers.base_barrier | layers.buildings | layers.designation_barrier | layers.own_barrier
    )
    blocked = close_diagonals(barrier | nodata)
    barrier = blocked & ~nodata
    own = np.where(layers.own_avoid > 1, layers.own_avoid, layers.own_prefer)
    line = np.maximum(layers.lines, np.where(layers.base_water, 1.0, layers.waterways))
    slope = slope_factor(slope_percent(layers.height, model.cell_m), model.slope_steps)
    with np.errstate(invalid="ignore"):
        product = layers.base * layers.designation * line * slope * own
    cost: Array = np.clip(product, model.floor, model.cap).astype("float32")
    cost[barrier] = BARRIER_VALUE
    cost[nodata] = NODATA
    return cost


def level(cost: Array, cell_m: int, level_m: int) -> tuple[Array, Array]:
    """Decision D6: mean cost of the passable fine cells and their share, per coarse cell.

    A coarse cell is a barrier only when none of its fine cells is passable, and no data only when
    all of them are. When a coarse cell does not hold whole fine cells (25 m of 2 m cells) the fine
    cells are cut into quarters first, which weighs every part by its area.
    """
    if level_m % cell_m == 0:
        fine, k = cost, level_m // cell_m
    else:
        fine, k = np.repeat(np.repeat(cost, 2, axis=0), 2, axis=1), 2 * level_m // cell_m
    n = fine.shape[0] // k
    blocks = fine.reshape(n, k, n, k)
    passable = blocks > 0
    count = passable.sum(axis=(1, 3))
    total = np.where(passable, blocks, 0).sum(axis=(1, 3), dtype="float64")
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(count > 0, total / count, BARRIER_VALUE).astype("float32")
    mean[(blocks == NODATA).all(axis=(1, 3))] = NODATA
    return mean, (count / float(k * k)).astype("float32")


def complexity(cost: Array, lines: Array, cell_m: int, block_m: int) -> Array:
    """Score, spread, barrier mix and crossings per block (decision D6), all in [0, 1].

    spread: (p90 - p10) / (p90 + p10) of the passable costs; barrier mix: 4 b (1 - b) for the
    barrier share b of the cells with data (1 for half blocked, 0 for none or all); crossings: cells
    on a road, railway or waterway per block side, at most 1. The score is the largest of the three.
    """
    k = block_m // cell_m
    n = cost.shape[0] // k
    blocks = cost.reshape(n, k, n, k).transpose(0, 2, 1, 3).reshape(n, n, k * k)
    values = np.where(blocks > 0, blocks, np.nan).astype("float64")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a block without passable cells
        p10, p90 = np.nanpercentile(values, [10, 90], axis=2)
    with np.errstate(invalid="ignore", divide="ignore"):
        spread = np.nan_to_num((p90 - p10) / (p90 + p10))
        data = (blocks != NODATA).sum(axis=2)
        b = np.where(data > 0, (blocks == BARRIER_VALUE).sum(axis=2) / data, 0.0)
    mix = 4 * b * (1 - b)
    on_line = lines.reshape(n, k, n, k).transpose(0, 2, 1, 3).reshape(n, n, k * k) > 1
    crossing = np.minimum(1.0, on_line.sum(axis=2) / k)
    score = np.maximum(np.maximum(spread, mix), crossing)
    return np.stack([score, spread, mix, crossing]).astype("float32")


def regions(passable: Array) -> tuple[Array, int]:
    """Labels of the 4-connected passable regions (1, 2, ...) and their number."""
    labels = np.zeros(passable.shape, dtype="int32")
    if not passable.any():
        return labels, 0
    shapes = [
        (geometry, number)
        for number, (geometry, _) in enumerate(
            features.shapes(
                passable.astype("uint8"),
                mask=passable,
                connectivity=4,
                transform=Affine.identity(),
            ),
            start=1,
        )
    ]
    labels = features.rasterize(
        shapes, out_shape=passable.shape, transform=Affine.identity(), fill=0, dtype="int32"
    )
    return labels, len(shapes)


# ---------------------------------------------------------------- writing one tile


@dataclass(frozen=True)
class TileResult:
    key: str
    x: int
    y: int
    files: dict[str, str]
    stats: dict[str, Any]
    built: bool


def _write(path: Path, data: Array, transform: Affine, nodata: float, predictor: int) -> str:
    bands = data if data.ndim == 3 else data[np.newaxis]
    profile = {
        "driver": "GTiff", "width": bands.shape[2], "height": bands.shape[1],
        "count": bands.shape[0], "dtype": str(bands.dtype), "crs": CRS_25832,
        "transform": transform, "nodata": nodata, "compress": "deflate", "predictor": predictor,
    }  # fmt: skip
    if bands.shape[1] >= 256:
        profile.update(tiled=True, blockxsize=256, blockysize=256)
    fd, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".partial")
    os.close(fd)
    try:
        with rasterio.open(scratch, "w", **profile) as target:
            target.write(bands)
        Path(scratch).chmod(0o444)
        os.replace(scratch, path)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_tile(
    conn: psycopg.Connection[Any], files: TileFiles, model: CostModel, x: int, y: int, root: Path
) -> TileResult:
    """Build one tile into root/<tile key>/ and return its checksums and figures."""
    start = time.perf_counter()
    layers = read_layers(conn, files, model, x, y)
    h = model.halo_cells
    cost = combine(layers, model)[h:-h, h:-h]
    lines = np.maximum(layers.lines, layers.waterways)[h:-h, h:-h]
    height = layers.height[h:-h, h:-h]
    passable = cost > 0
    labels, count = regions(passable)
    score = complexity(cost, lines, model.cell_m, model.block_m)

    key = tile_key(x, y)
    folder = root / key
    folder.mkdir(parents=True, exist_ok=True)
    top = y + model.tile_m
    written = {
        "cost_2m": _write(
            folder / "cost_2m.tif", cost, from_origin(x, top, model.cell_m, model.cell_m), NODATA, 3
        ),
        "regions_2m": _write(
            folder / "regions_2m.tif", labels, from_origin(x, top, model.cell_m, model.cell_m), 0, 2
        ),
    }
    for size in model.levels_m:
        mean, share = level(cost, model.cell_m, size)
        written[f"cost_{size}m"] = _write(
            folder / f"cost_{size}m.tif", np.stack([mean, share]), from_origin(x, top, size, size),
            NODATA, 3,
        )  # fmt: skip
    written[f"complexity_{model.block_m}m"] = _write(
        folder / f"complexity_{model.block_m}m.tif", score,
        from_origin(x, top, model.block_m, model.block_m), NODATA, 3,
    )  # fmt: skip

    cells = int(cost.size)
    values = cost[passable].astype("float64")
    stats = {
        "cells": cells,
        "nodata_share": round(float((cost == NODATA).sum()) / cells, 6),
        "barrier_share": round(float((cost == BARRIER_VALUE).sum()) / cells, 6),
        "passable_share": round(float(passable.sum()) / cells, 6),
        "cost_min": round(float(values.min()), 6) if values.size else None,
        "cost_max": round(float(values.max()), 6) if values.size else None,
        "cost_mean": round(float(values.mean()), 6) if values.size else None,
        "regions": count,
        "complexity_mean": round(float(score[0].mean()), 6),
        "terrain_cover": round(float(np.isfinite(height).sum()) / cells, 6),
        "seconds": round(time.perf_counter() - start, 3),
    }
    return TileResult(key, x, y, dict(sorted(written.items())), stats, True)


# ---------------------------------------------------------------- the worker processes

_WORKER: dict[str, Any] = {}


def worker_scratch(raw: Path) -> Path:
    """The scratch folder the worker processes share and keep (see cabler.tilefiles).

    A folder of its own per worker was never removed and held a copy of the 1.5 GB inner zip of
    the Hamburg terrain each; on WSL that grows the disk image for good.
    """
    return raw.parent / "scratch" / "tiles"


def _start_worker(env: str, raw: str) -> None:
    conn = db.connect("app", environ={"CABLER_ENV": env})
    files = TileFiles(conn, Path(raw), worker_scratch(Path(raw)), verify=False)
    _WORKER.update(conn=conn, files=files)


def _work(model: CostModel, x: int, y: int, root: str) -> TileResult:
    return build_tile(_WORKER["conn"], _WORKER["files"], model, x, y, Path(root))


# ---------------------------------------------------------------- an area

TILE_ROWS_SQL = """
SELECT tile_key, files, cells, nodata_share, barrier_share, passable_share, cost_min, cost_max,
       cost_mean, regions, complexity_mean, terrain_cover, seconds
FROM core.cost_tile WHERE cost_build_id = %s AND tile_key = ANY(%s)
"""
STAT_NAMES = (
    "cells", "nodata_share", "barrier_share", "passable_share", "cost_min", "cost_max",
    "cost_mean", "regions", "complexity_mean", "terrain_cover", "seconds",
)  # fmt: skip
TILE_INSERT_SQL = f"""
INSERT INTO core.cost_tile (cost_build_id, tile_key, x_min, y_min, files, {", ".join(STAT_NAMES)})
VALUES (%s, %s, %s, %s, %s, {", ".join(["%s"] * len(STAT_NAMES))})
"""  # noqa: S608 (constants of this module)
AREA_INSERT_SQL = """
INSERT INTO core.cost_area (cost_build_id, kind, ref, area_key, x_min, y_min, x_max, y_max,
    inside_share, tiles, tiles_built, seconds, workers, summary)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING cost_area_id
"""


def _intact(folder: Path, files: Mapping[str, str]) -> bool:
    for name, digest in files.items():
        path = folder / f"{name}.tif"
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            return False
    return True


@dataclass(frozen=True)
class AreaResult:
    area_id: int
    area: Area
    build_id: int
    folder: Path
    inside: float
    tiles: list[TileResult]
    seconds: float
    workers: int
    summary: dict[str, Any]


def summarise(tiles: list[TileResult], area: Area, seconds: float) -> dict[str, Any]:
    """Figures of a whole area, weighted by cells, with the time per km2."""
    cells = int(sum(t.stats["cells"] for t in tiles))

    def weighted(name: str) -> float:
        return round(float(sum(t.stats[name] * t.stats["cells"] for t in tiles)) / cells, 6)

    mins = [t.stats["cost_min"] for t in tiles if t.stats["cost_min"] is not None]
    maxs = [t.stats["cost_max"] for t in tiles if t.stats["cost_max"] is not None]
    built = [t for t in tiles if t.built]
    built_seconds = sum(t.stats["seconds"] for t in built)
    return {
        "km2": round(area.km2, 3),
        "cells": cells,
        "nodata_share": weighted("nodata_share"),
        "barrier_share": weighted("barrier_share"),
        "passable_share": weighted("passable_share"),
        "cost_min": min(mins) if mins else None,
        "cost_max": max(maxs) if maxs else None,
        "complexity_mean": weighted("complexity_mean"),
        "terrain_cover": weighted("terrain_cover"),
        "regions": sum(t.stats["regions"] for t in tiles),
        "seconds_per_km2": round(seconds / area.km2, 3),
        "tile_seconds_per_km2": round(built_seconds / len(built), 3) if built else None,
        "note": area.note,
    }


def build_area(
    conn: psycopg.Connection[Any],
    data_dir: Path,
    request: str,
    files: TileFiles,
    *,
    model: CostModel = DEFAULT_COST_MODEL,
    workers: int = 1,
    env: str | None = None,
    raw: Path | None = None,
) -> AreaResult:
    """Make the cost surface of an area: build the tiles it lacks, then write its mosaics.

    With more than one worker the tiles are built by separate processes, each with a connection of
    its own (env and raw are needed then); they read only committed data. The inputs are read
    again at the end: data applied meanwhile refuses the request, as its tiles might mix states.
    """
    start = time.perf_counter()
    register_cost_model(conn, model)
    area = resolve_area(conn, model, request)
    inside = inside_share(conn, model, area)
    if inside < model.min_inside_share:
        msg = (
            f"{request}: only {inside:.1%} of the area lies in the states of the model"
            f" ({', '.join(model.states)}); at least {model.min_inside_share:.0%} is needed"
        )
        raise CoreError(msg)
    inputs = read_inputs(conn, model)
    build_id, folder_name = ensure_build(conn, model, inputs)
    root = data_dir / "cost" / folder_name
    root.mkdir(parents=True, exist_ok=True)

    corners = tiles_of(area, model.tile_m)
    keys = [tile_key(x, y) for x, y in corners]
    known = {
        str(r[0]): (dict(r[1]), dict(zip(STAT_NAMES, r[2:], strict=True)))
        for r in conn.execute(TILE_ROWS_SQL, (build_id, keys)).fetchall()
    }
    results: dict[str, TileResult] = {}
    todo: list[tuple[int, int]] = []
    for x, y in corners:
        key = tile_key(x, y)
        if key in known and _intact(root / key, known[key][0]):
            results[key] = TileResult(key, x, y, known[key][0], known[key][1], False)
        else:
            todo.append((x, y))

    if workers > 1 and len(todo) > 1:
        if env is None or raw is None:
            msg = "building with several workers needs the environment and the raw folder"
            raise CoreError(msg)
        with ProcessPoolExecutor(
            max_workers=min(workers, len(todo)), mp_context=get_context("spawn"),
            initializer=_start_worker, initargs=(env, str(raw)),
        ) as pool:  # fmt: skip
            jobs = [pool.submit(_work, model, x, y, str(root)) for x, y in todo]
            built = [job.result() for job in jobs]
    else:
        built = [build_tile(conn, files, model, x, y, root) for x, y in todo]

    for tile in built:
        if tile.key in known and known[tile.key][0] != tile.files:
            msg = f"tile {tile.key} was rebuilt with other files than recorded: not repeatable"
            raise CoreError(msg)
        results[tile.key] = tile
        if tile.key not in known:
            conn.execute(
                TILE_INSERT_SQL,
                (build_id, tile.key, tile.x, tile.y, json.dumps(tile.files),
                 *(tile.stats[n] for n in STAT_NAMES)),
            )  # fmt: skip
    if read_inputs(conn, model) != inputs:
        msg = "the input data changed while the tiles were built; run the request again"
        raise CoreError(msg)

    tiles = [results[k] for k in keys]
    write_mosaics(root / "areas" / area.key, area, model)
    seconds = round(time.perf_counter() - start, 3)
    summary = summarise(tiles, area, seconds)
    row = conn.execute(
        AREA_INSERT_SQL,
        (build_id, area.kind, area.ref, area.key, area.x_min, area.y_min, area.x_max, area.y_max,
         inside, len(tiles), len(built), seconds, max(1, workers), json.dumps(summary)),
    ).fetchone()  # fmt: skip
    if row is None:
        raise CoreError("the cost area was not stored")
    return AreaResult(int(row[0]), area, build_id, root, inside, tiles, seconds, workers, summary)


# ---------------------------------------------------------------- mosaics of an area


def vrt(area: Area, model: CostModel, name: str, pixel_m: int, bands: int, dtype: str,
        nodata: float) -> str:  # fmt: skip
    """A GDAL virtual raster that shows the tiles of an area as one image."""
    width = (area.x_max - area.x_min) // pixel_m
    height = (area.y_max - area.y_min) // pixel_m
    side = model.tile_m // pixel_m
    lines = [
        f'<VRTDataset rasterXSize="{width}" rasterYSize="{height}">',
        f"  <SRS>{escape(CRS_25832.to_wkt())}</SRS>",
        f"  <GeoTransform>{area.x_min}, {pixel_m}, 0, {area.y_max}, 0, -{pixel_m}</GeoTransform>",
    ]
    for band in range(1, bands + 1):
        lines += [
            f'  <VRTRasterBand dataType="{dtype}" band="{band}">',
            f"    <NoDataValue>{nodata:g}</NoDataValue>",
        ]
        for x, y in tiles_of(area, model.tile_m):
            col = (x - area.x_min) // pixel_m
            row = (area.y_max - y - model.tile_m) // pixel_m
            lines += [
                "    <SimpleSource>",
                f'      <SourceFilename relativeToVRT="1">../../{tile_key(x, y)}/{name}.tif'
                "</SourceFilename>",
                f"      <SourceBand>{band}</SourceBand>",
                f'      <SrcRect xOff="0" yOff="0" xSize="{side}" ySize="{side}"/>',
                f'      <DstRect xOff="{col}" yOff="{row}" xSize="{side}" ySize="{side}"/>',
                "    </SimpleSource>",
            ]
        lines.append("  </VRTRasterBand>")
    lines.append("</VRTDataset>")
    return "\n".join(lines) + "\n"


def write_mosaics(folder: Path, area: Area, model: CostModel) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    plan = [("cost_2m", model.cell_m, 1, "Float32", NODATA),
            ("regions_2m", model.cell_m, 1, "Int32", 0)]  # fmt: skip
    plan += [(f"cost_{s}m", s, 2, "Float32", NODATA) for s in model.levels_m]
    plan.append((f"complexity_{model.block_m}m", model.block_m, 4, "Float32", NODATA))
    for name, pixel, bands, dtype, nodata in plan:
        (folder / f"{name}.vrt").write_text(
            vrt(area, model, name, pixel, bands, dtype, nodata), encoding="utf-8"
        )


# ---------------------------------------------------------------- reports


def _share(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def format_report(result: AreaResult) -> list[str]:
    s = result.summary
    a = result.area
    built = sum(1 for t in result.tiles if t.built)
    lines = [
        f"cost area {result.area_id}: {a.kind} {a.ref}" + (f" ({a.note})" if a.note else ""),
        f"  box E {a.x_min}-{a.x_max} N {a.y_min}-{a.y_max}: {s['km2']:g} km2,"
        f" {len(result.tiles)} tiles ({built} built, {len(result.tiles) - built} reused),"
        f" {result.inside:.1%} inside the states",
        f"  cells: passable {_share(s['passable_share'])}, barrier {_share(s['barrier_share'])},"
        f" no data {_share(s['nodata_share'])}; terrain {_share(s['terrain_cover'])}",
        f"  cost: lowest {s['cost_min']}, highest {s['cost_max']};"
        f" complexity mean {s['complexity_mean']:.3f}; {s['regions']} passable regions",
        f"  time: {result.seconds:.1f} s with {result.workers} worker(s),"
        f" {s['seconds_per_km2']:.2f} s per km2"
        + (
            f" (a tile alone {s['tile_seconds_per_km2']:.2f} s)"
            if s["tile_seconds_per_km2"]
            else ""
        ),
        f"  files: {result.folder}/areas/{a.key}/*.vrt",
    ]
    return lines


REPORT_SQL = """
SELECT a.cost_area_id, a.kind, a.ref, b.model_version, b.folder, a.tiles, a.tiles_built,
       a.seconds, a.workers, a.inside_share, a.summary, a.created_at
FROM core.cost_area a JOIN core.cost_build b USING (cost_build_id)
ORDER BY a.cost_area_id DESC LIMIT %s
"""


def report_rows(conn: psycopg.Connection[Any], limit: int = 20) -> list[tuple[Any, ...]]:
    return list(conn.execute(REPORT_SQL, (limit,)).fetchall())


def format_rows(rows: list[tuple[Any, ...]]) -> list[str]:
    if not rows:
        return ["no cost surface yet; run: make cost AREA=site:nrw_farmland"]
    lines = [
        f"{'id':>4} {'area':<28} {'model':<7} {'km2':>6} {'tiles':>9} {'s/km2':>6}"
        f" {'pass':>6} {'barr':>6} {'nodata':>6} {'min':>5} {'max':>6} {'cplx':>5}"
    ]
    for area_id, kind, ref, version, _folder, tiles, built, _s, _w, _inside, s, _at in rows:
        name = f"{kind}:{ref}"[:28]
        lowest = "-" if s["cost_min"] is None else f"{s['cost_min']:g}"
        highest = "-" if s["cost_max"] is None else f"{s['cost_max']:g}"
        lines.append(
            f"{area_id:>4} {name:<28} {version:<7} {s['km2']:>6g} {f'{built}/{tiles}':>9}"
            f" {s['seconds_per_km2']:>6.2f} {_share(s['passable_share']):>6}"
            f" {_share(s['barrier_share']):>6} {_share(s['nodata_share']):>6}"
            f" {lowest:>5} {highest:>6} {s['complexity_mean']:>5.3f}"
        )
    return lines
