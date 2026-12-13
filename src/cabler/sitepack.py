"""The package of an approved site: its layers, its terrain and a manifest with checksums.

A package holds ``site.gpkg`` (every vector layer clipped to the square and its margin),
``terrain.tif`` (the terrain model of the square at its own resolution, 1 m) and ``manifest.json``
(the site, how it was chosen and approved, every source with its snapshot, licence and credit
line, the layers with their row counts, the terrain tiles with their checksums and the checksums
of the files). ``SHA256SUMS`` lists the three files for ``sha256sum -c``.

The manifest holds no time of writing and the GeoPackage is written with a fixed time of change,
so the same data give the same bytes. The folder of a package is named after the square and the
start of the SHA-256 of its manifest: a package of unchanged data is found to be the one that
exists, and a package of changed data gets a folder of its own. A package is written into a
scratch folder beside its place and moved there in one step, so a half-written package never
appears; its files are made read-only, and it is recorded in core.site_package.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pyogrio
import pyogrio.raw
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from cabler import core
from cabler.core import CoreError
from cabler.db import repeatable_read
from cabler.tilefiles import TileFiles, sha256_of

FORMAT = "cabler-site-package/1"
GPKG_TIME = "2000-01-01T00:00:00.000Z"  # the time of change a GeoPackage records, fixed
NODATA = -9999.0
FILES = ("site.gpkg", "terrain.tif", "manifest.json")
STALE_S = 3600  # a scratch folder this old was left by a run that was killed

APPROVED_SQL = """
SELECT d.decision_id, d.reviewer, d.reason, d.decided_at, c.site_run_id, c.site_key, c.state_key,
       c.rank, ST_XMin(c.geom)::int, ST_YMin(c.geom)::int, ST_XMax(c.geom)::int,
       ST_YMax(c.geom)::int, r.rules_version, s.parameters,
       c.inside_share::float8, c.artificial::float8, c.agricultural::float8, c.forest::float8,
       c.water::float8, c.wind_units, c.substations, c.protected::float8, c.parcels,
       c.relief_m::float8, c.terrain_cover::float8
FROM core.site_decision_current d
JOIN core.site_candidate c
  ON c.site_run_id = d.site_run_id AND c.profile = d.profile AND c.site_key = d.site_key
JOIN core.site_run r ON r.site_run_id = c.site_run_id
JOIN core.site_rule_set s ON s.version = r.rules_version
WHERE d.profile = %s AND d.decision = 'approved'
"""
MEASURES = (
    "inside_share",
    "artificial",
    "agricultural",
    "forest",
    "water",
    "wind_units",
    "substations",
    "protected",
    "parcels",
    "relief_m",
    "terrain_cover",
)
BOX = "ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)"


@dataclass(frozen=True)
class Layer:
    name: str
    geometry_type: str
    sql: str  # the last column is the geometry as WKB, the others are fields
    rule: str | None = None  # the parameter of the rules that names the sources of the layer


def _clipped(
    name: str,
    kind: str,
    columns: str,
    source: str,
    rule: str,
    where: str = "",
    order: str = "t.source_id, t.feature_key",
) -> Layer:
    """A layer of lines or polygons cut at the edge of the box; what only touches it is left out.

    Only the sources that the rules of the survey name are read.
    """
    # Lines are cut with ST_ClipByBox2D: with GEOS 3.9.0, ST_Intersection returns an empty line
    # for a line that runs exactly east-west or north-south wholly inside the box (ADR-0031).
    # Polygons keep ST_Intersection, because ST_ClipByBox2D may return invalid polygons.
    dimension = 2 if kind == "MultiLineString" else 3
    cut = "ST_ClipByBox2D" if dimension == 2 else "ST_Intersection"
    clip = f"ST_Multi(ST_CollectionExtract({cut}(t.geom, {BOX}), {dimension}))"
    sql = (
        f"SELECT {columns}, ST_AsBinary(k.geom) FROM {source} t "  # noqa: S608 (constants only)
        f"CROSS JOIN LATERAL (SELECT {clip} AS geom) k "
        f"WHERE t.source_id = ANY(%(sources)s) AND {where} t.geom && {BOX} "
        f"AND ST_Intersects(t.geom, {BOX}) AND NOT ST_IsEmpty(k.geom) "
        f"ORDER BY {order}"
    )
    return Layer(name, kind, sql, rule)


# Every column is cast to text, an integer, a double or a boolean, the types a layer field takes.
LAYERS: tuple[Layer, ...] = (
    Layer(
        "wind_units",
        "Point",
        f"""
        SELECT t.wind_build_id, t.source_id, t.unit_key, t.status, t.status_group, t.name,
               t.wind_farm, t.gross_kw::float8, t.hub_height_m::float8,
               t.rotor_diameter_m::float8, t.commissioned::text, t.position_class, t.reason,
               t.in_strict, t.in_likely, t.in_inclusive, t.osm_key, t.osm_distance_m::float8,
               ST_AsBinary(t.geom)
        FROM core.wind_unit_current t
        WHERE t.geom && {BOX} AND ST_Intersects(t.geom, {BOX})
        ORDER BY t.source_id, t.unit_key
        """,  # noqa: S608 (constants only, every value is a bound parameter)
    ),
    Layer(
        "substations",
        "Point",
        f"""
        SELECT t.build_id, t.source_id, t.layer AS osm_layer, t.osm_key, t.name, t.operator,
               t.substation_type, t.voltage_v, t.voltage_source, t.hint, t.decision,
               t.in_strict, t.in_likely, t.in_inclusive, t.reason, t.municipality,
               ST_AsBinary(t.location)
        FROM core.substation_current t
        WHERE t.location && {BOX} AND ST_Intersects(t.location, {BOX})
        ORDER BY t.source_id, t.layer, t.osm_key
        """,  # noqa: S608 (constants only, every value is a bound parameter)
    ),
    _clipped(
        "power_lines",
        "MultiLineString",
        "t.source_id, t.osm_key, t.kind, t.name, t.operator, t.voltage_v, t.voltage_class",
        "staging.osm_power_current",
        "power_sources",
        "t.kind IN ('line', 'cable', 'minor_line') AND",
        "t.source_id, t.layer, t.osm_key",
    ),
    _clipped(
        "land_cover",
        "MultiPolygon",
        "t.source_id, t.feature_key, t.clc_code, t.class_name, t.class_group",
        "staging.land_cover_current",
        "land_cover_source",
    ),
    _clipped(
        "protected_areas",
        "MultiPolygon",
        "t.source_id, t.feature_key, t.kind, t.name, t.site_code, t.iucn_category, "
        "t.designated::text",
        "staging.protected_area_current",
        "protected_sources",
    ),
    _clipped(
        "parcels",
        "MultiPolygon",
        "t.source_id, t.feature_key, t.municipality_key, t.cadastral_district_key, t.field, "
        "t.number_numerator, t.number_denominator, t.area_official_m2::float8, "
        "array_to_string(t.qa_flags, ',') AS qa_flags",
        "staging.parcel_current",
        "parcel_sources",
    ),
    _clipped(
        "municipalities",
        "MultiPolygon",
        "t.source_id, t.feature_key, t.area_key, t.name, t.land_flag::int",
        "staging.admin_area_current",
        "admin_source",
        "t.level = 'municipality' AND",
    ),
)
# psycopg type codes of the columns a layer may have
KINDS: dict[int, str] = {16: "bool", 20: "int", 21: "int", 23: "int", 700: "float", 701: "float"}
KINDS.update(dict.fromkeys((25, 1043), "str"))

TILES_SQL = """
SELECT source_id, name, file_sha256, x_min, y_min, x_max, y_max, pixel_x, pixel_y
FROM staging.terrain_tile_current
WHERE source_id = ANY(%(sources)s)
  AND footprint && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 25832)
  AND x_min < %(x1)s AND x_max > %(x0)s AND y_min < %(y1)s AND y_max > %(y0)s
ORDER BY x_min, y_min, source_id, name
"""
SOURCES_SQL = """
SELECT s.source_id, s.title, s.publisher, s.licence_id, s.licence_url, s.attribution,
       (SELECT max(v.version_id) FROM meta.source_version v
        WHERE v.source_id = s.source_id AND v.status = 'applied'),
       (SELECT max(t.tile_id) FROM staging.terrain_tile_current t WHERE t.source_id = s.source_id)
FROM meta.source s WHERE s.source_id = ANY(%s) ORDER BY s.source_id
"""
INPUTS_SQL = """
SELECT (SELECT max(build_id) FROM core.build), (SELECT max(wind_build_id) FROM core.wind_build),
       (SELECT max(version) FROM meta.schema_migration)
"""
BOX_SQL = "SELECT ST_AsBinary(ST_MakeEnvelope(%s, %s, %s, %s, 25832))"
EXISTING_SQL = (
    "SELECT package_id FROM core.site_package WHERE folder = %s ORDER BY package_id LIMIT 1"
)
PACKAGE_SQL = """
INSERT INTO core.site_package (decision_id, profile, site_key, folder, manifest_sha256, files)
VALUES (%s, %s, %s, %s, %s, %s::jsonb) RETURNING package_id
"""


@dataclass(frozen=True)
class Site:
    profile: str
    decision_id: int
    reviewer: str
    reason: str
    decided_at: str
    site_run_id: int
    key: str
    state_key: str
    rank: int
    bounds: tuple[int, int, int, int]
    rules_version: str
    parameters: dict[str, Any]
    measures: dict[str, Any]

    @property
    def margin_m(self) -> int:
        return int(self.parameters["margin_m"])

    @property
    def layer_bounds(self) -> tuple[int, int, int, int]:
        x0, y0, x1, y1 = self.bounds
        m = self.margin_m
        return (x0 - m, y0 - m, x1 + m, y1 + m)


def approved_site(conn: psycopg.Connection[Any], profile: str) -> Site:
    row = conn.execute(APPROVED_SQL, (profile,)).fetchone()
    if row is None:
        msg = f"{profile}: no approved site; approve a candidate first (site-decide)"
        raise CoreError(msg)
    return Site(
        profile=profile,
        decision_id=int(row[0]),
        reviewer=str(row[1]),
        reason=str(row[2]),
        decided_at=row[3].isoformat(),
        site_run_id=int(row[4]),
        key=str(row[5]),
        state_key=str(row[6]),
        rank=int(row[7]),
        bounds=(int(row[8]), int(row[9]), int(row[10]), int(row[11])),
        rules_version=str(row[12]),
        parameters=dict(row[13]),
        measures=dict(zip(MEASURES, row[14:], strict=True)),
    )


def _field(
    kind: str, values: list[Any]
) -> tuple[np.ndarray[Any, Any], np.ndarray[Any, Any] | None]:
    """A field as an array and its mask of nulls (None when nothing is null)."""
    mask = np.array([v is None for v in values], dtype=bool)
    if kind == "str":
        array = np.array(["" if v is None else str(v) for v in values], dtype=object)
    elif kind == "int":
        array = np.array([0 if v is None else int(v) for v in values], dtype=np.int64)
    elif kind == "float":
        array = np.array([np.nan if v is None else float(v) for v in values], dtype=np.float64)
    else:
        array = np.array([bool(v) for v in values], dtype=bool)
    return array, (mask if mask.any() else None)


def write_layer(
    path: Path, name: str, geometry_type: str, columns: list[tuple[str, int]], rows: list[Any]
) -> None:
    """Write one layer: ``columns`` names every field and its type code, then the geometry."""
    data, masks, names = [], [], []
    for index, (column, type_code) in enumerate(columns):
        kind = KINDS.get(type_code)
        if kind is None:
            msg = f"layer {name}: column {column} has a type a layer cannot hold ({type_code})"
            raise CoreError(msg)
        array, mask = _field(kind, [r[index] for r in rows])
        data.append(array)
        masks.append(mask)
        names.append(column)
    geometry = np.array([bytes(r[-1]) for r in rows], dtype=object)
    pyogrio.raw.write(
        str(path),
        geometry,
        data,
        names,
        field_mask=masks,
        layer=name,
        driver="GPKG",
        geometry_type=geometry_type,
        crs="EPSG:25832",
        append=path.exists(),
    )


def _site_layers(conn: psycopg.Connection[Any], path: Path, site: Site) -> None:
    def box(bounds: tuple[int, int, int, int]) -> bytes:
        row = conn.execute(BOX_SQL, bounds).fetchone()
        return bytes(row[0]) if row else b""

    text, integer = 25, 20
    columns = [("profile", text), ("site_key", text), ("rank", integer), ("decision_id", integer)]
    row = (site.profile, site.key, site.rank, site.decision_id, box(site.bounds))
    write_layer(path, "site", "Polygon", columns, [row])
    margin = [("margin_m", integer)]
    write_layer(path, "site_margin", "Polygon", margin, [(site.margin_m, box(site.layer_bounds))])


def write_gpkg(
    conn: psycopg.Connection[Any], path: Path, site: Site
) -> tuple[list[dict[str, Any]], set[str]]:
    """Write every layer; the rows and sources of each, and every source the layers name."""
    x0, y0, x1, y1 = site.layer_bounds
    params: dict[str, Any] = {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
    before = pyogrio.get_gdal_config_option("OGR_CURRENT_DATE")
    pyogrio.set_gdal_config_options({"OGR_CURRENT_DATE": GPKG_TIME})
    layers: list[dict[str, Any]] = []
    sources: set[str] = set()
    try:
        _site_layers(conn, path, site)
        for layer in LAYERS:
            if layer.rule is not None:
                named = site.parameters[layer.rule]
                params["sources"] = [named] if isinstance(named, str) else list(named)
            with conn.cursor() as cursor:
                cursor.execute(layer.sql, params)
                rows = cursor.fetchall()
                description = cursor.description or []
            fields = [(d.name, d.type_code) for d in description[:-1]]
            write_layer(path, layer.name, layer.geometry_type, fields, rows)
            column = [name for name, _ in fields].index("source_id")  # every layer names it
            names = sorted({str(r[column]) for r in rows})
            sources.update(names)
            layers.append(
                {
                    "name": layer.name,
                    "geometry": layer.geometry_type,
                    "rows": len(rows),
                    "sources": names,
                }
            )
    finally:
        pyogrio.set_gdal_config_options({"OGR_CURRENT_DATE": before})
    return layers, sources


def write_terrain(
    conn: psycopg.Connection[Any], path: Path, site: Site, files: TileFiles
) -> dict[str, Any]:
    """Copy the terrain tiles of the square into one GeoTIFF; places without a tile stay no-data."""
    x0, y0, x1, y1 = site.bounds
    sources = list(site.parameters["terrain_sources"])
    tiles = conn.execute(
        TILES_SQL, {"sources": sources, "x0": x0, "y0": y0, "x1": x1, "y1": y1}
    ).fetchall()
    sizes = {(float(t[7]), float(t[8])) for t in tiles}
    if len(sizes) > 1 or any(px != py for px, py in sizes):
        msg = f"the terrain tiles of {site.key} need one square pixel size, not {sorted(sizes)}"
        raise CoreError(msg)
    if not tiles:
        msg = f"no terrain tiles cover {site.key}; run: catalogue"
        raise CoreError(msg)
    pixel = sizes.pop()[0]
    width, height = round((x1 - x0) / pixel), round((y1 - y0) / pixel)
    profile = {
        "driver": "GTiff",
        "width": width,
        "height": height,
        "count": 1,
        "dtype": "float32",
        "crs": "EPSG:25832",
        "transform": from_origin(x0, y1, pixel, pixel),
        "nodata": NODATA,
        "tiled": True,
        "blockxsize": 512,
        "blockysize": 512,
        "compress": "deflate",
        "predictor": 3,
        "BIGTIFF": "IF_SAFER",
    }
    used, valid = [], 0
    with rasterio.open(path, "w", **profile) as target:
        for source_id, name, sha256, tx0, _ty0, _tx1, ty1, _px, _py in tiles:
            with rasterio.open(files.path(source_id, name, sha256)) as tile:
                data = tile.read(1).astype("float32")
                tile_nodata = tile.nodata
            if tile_nodata is not None and tile_nodata != NODATA:
                data[data == tile_nodata] = NODATA
            col0, row0 = round((tx0 - x0) / pixel), round((y1 - ty1) / pixel)
            c0, r0 = max(col0, 0), max(row0, 0)
            c1 = min(col0 + data.shape[1], width)
            r1 = min(row0 + data.shape[0], height)
            if c0 >= c1 or r0 >= r1:
                continue
            part = data[r0 - row0 : r1 - row0, c0 - col0 : c1 - col0]
            target.write(part, 1, window=Window(c0, r0, c1 - c0, r1 - r0))
            valid += int(np.count_nonzero(part != NODATA))
            used.append({"source_id": source_id, "name": name, "sha256": sha256})
    cover = round(valid / float(width * height), 6)
    limit = terrain_limit(site)
    if cover < limit:
        msg = (
            f"the terrain covers {cover:.2%} of {site.key}, less than the {limit:.0%} of its rules"
        )
        raise CoreError(msg)
    return {
        "file": "terrain.tif",
        "pixel_m": pixel,
        "nodata": NODATA,
        "cover": cover,
        "tiles": used,
    }


def terrain_limit(site: Site) -> float:
    """The smallest terrain cover the profile of the site accepts (0 when it names none)."""
    for profile in site.parameters.get("profiles", []):
        if profile.get("name") == site.profile:
            return float(profile.get("minimum", {}).get("terrain_cover", 0.0))
    return 0.0


def remove_stale(root: Path) -> None:
    """Remove the scratch folders of runs that were killed before they could clean up."""
    for folder in root.glob(".partial-*"):
        if folder.is_dir() and time.time() - folder.stat().st_mtime > STALE_S:
            shutil.rmtree(folder, ignore_errors=True)


def _describe(path: Path) -> dict[str, Any]:
    return {"bytes": path.stat().st_size, "sha256": sha256_of(path)}


@dataclass(frozen=True)
class PackageResult:
    package_id: int
    folder: Path
    manifest_sha256: str
    layers: list[dict[str, Any]]
    terrain: dict[str, Any]
    reused: bool


def write_package(
    conn: psycopg.Connection[Any], profile: str, env_dir: Path, files: TileFiles
) -> PackageResult:
    """Write the package of the approved site of a profile under ``env_dir/sites``."""
    with repeatable_read(conn), conn.transaction():
        site = approved_site(conn, profile)
        root = env_dir / "sites" / profile
        root.mkdir(parents=True, exist_ok=True)
        remove_stale(root)
        scratch = Path(tempfile.mkdtemp(prefix=".partial-", dir=root))
        try:
            layers, names = write_gpkg(conn, scratch / "site.gpkg", site)
            terrain = write_terrain(conn, scratch / "terrain.tif", site, files)
            names.update(t["source_id"] for t in terrain["tiles"])
            manifest = _manifest(conn, site, layers, terrain, names, scratch)
            body = (
                json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
            ).encode()
            (scratch / "manifest.json").write_bytes(body)
            digest = hashlib.sha256(body).hexdigest()
            sums = "".join(f"{_describe(scratch / f)['sha256']}  {f}\n" for f in FILES)
            (scratch / "SHA256SUMS").write_text(sums, encoding="ascii")
            final = root / f"{site.key}_{digest[:12]}"
            folder = str(final.relative_to(env_dir))
            if final.exists():
                if (final / "manifest.json").read_bytes() != body:
                    msg = f"{folder} exists with another manifest"
                    raise CoreError(msg)
                existing = conn.execute(EXISTING_SQL, (folder,)).fetchone()
                if existing is None:
                    msg = f"{folder} exists but is not recorded; move it away and write it again"
                    raise CoreError(msg)
                return PackageResult(int(existing[0]), final, digest, layers, terrain, reused=True)
            # the row first: if the move fails, the transaction takes the row back with it
            stored = conn.execute(
                PACKAGE_SQL,
                (
                    site.decision_id,
                    profile,
                    site.key,
                    folder,
                    digest,
                    json.dumps(manifest["files"]),
                ),
            ).fetchone()
            for name in (*FILES, "SHA256SUMS"):
                os.chmod(scratch / name, 0o444)
            try:
                os.rename(scratch, final)
            except OSError as exc:
                if final.exists():
                    msg = f"another run wrote {folder} at the same time; it is the same package"
                else:
                    msg = f"{folder}: the package could not be moved into place: {exc}"
                raise CoreError(msg) from exc
        finally:
            if scratch.exists():
                shutil.rmtree(scratch)
    return PackageResult(core.returned_id(stored), final, digest, layers, terrain, reused=False)


def _manifest(
    conn: psycopg.Connection[Any],
    site: Site,
    layers: list[dict[str, Any]],
    terrain: dict[str, Any],
    names: set[str],
    folder: Path,
) -> dict[str, Any]:
    sources = []
    for row in conn.execute(SOURCES_SQL, (sorted(names),)).fetchall():
        sources.append(
            {
                "source_id": row[0],
                "title": row[1],
                "publisher": row[2],
                "licence_id": row[3],
                "licence_url": row[4],
                "attribution": row[5],
                "version_id": row[6],
                "newest_tile_id": row[7],
            }
        )
    missing = names - {s["source_id"] for s in sources}
    if missing:
        msg = f"sources without a catalogue entry: {', '.join(sorted(missing))}"
        raise CoreError(msg)
    inputs = conn.execute(INPUTS_SQL).fetchone() or (None, None, None)
    return {
        "format": FORMAT,
        "crs": "EPSG:25832",
        "site": {
            "profile": site.profile,
            "key": site.key,
            "state_key": site.state_key,
            "bounds": list(site.bounds),
            "margin_m": site.margin_m,
            "layer_bounds": list(site.layer_bounds),
        },
        "selection": {
            "site_run_id": site.site_run_id,
            "rules_version": site.rules_version,
            "rank": site.rank,
            "measurements": site.measures,
            "decision": {
                "decision_id": site.decision_id,
                "reviewer": site.reviewer,
                "reason": site.reason,
                "decided_at": site.decided_at,
            },
        },
        "inputs": {"core_build": inputs[0], "wind_build": inputs[1], "schema_migration": inputs[2]},
        "sources": sources,
        "attribution": sorted({s["attribution"] for s in sources}),
        "layers": layers,
        "terrain": terrain,
        "files": {name: _describe(folder / name) for name in FILES[:2]},
    }


def format_report(result: PackageResult) -> list[str]:
    state = "the same package exists" if result.reused else "written"
    lines = [
        f"site package {result.package_id}: {state}",
        f"    {result.folder}",
        f"    manifest sha256 {result.manifest_sha256}",
    ]
    for layer in result.layers:
        lines.append(
            f"    {layer['name']:<16} {layer['rows']:>8,} rows  {', '.join(layer['sources'])}"
        )
    t = result.terrain
    lines.append(f"    terrain          {len(t['tiles']):>8,} tiles, {t['cover']:.2%} with heights")
    return lines
