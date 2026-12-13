"""Benchmark R5: the test routes of a site against ArcGIS Spatial Analyst (decision E6 of v0.27.0).

export writes a folder Spatial Analyst can read: cost_2m.tif (the 2 m surface of the site, cells
that cannot be crossed as NoData), pairs.csv (the start and end cell centres the engine snapped
to, so both tools start in the same cells) and manifest.json (the build and the checksums). The
adapter adapters/arcgis/sa_benchmark.py runs on Windows with the Python of ArcGIS Pro and writes
sa_results.csv and sa_vertices.csv into the folder; import stores those routes as route runs next
to the engine's own, so the same query compares costs, lengths and geometry.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import rasterio
from rasterio.transform import from_origin

from cabler import costsurface, routes
from cabler.core import CoreError
from cabler.costmodel import DEFAULT_COST_MODEL, CostModel
from cabler.tilefiles import TileFiles

NODATA = -9999.0
TOOLS = {"cost_distance": "sa_cost_distance", "distance_accumulation": "sa_distance_accumulation"}
TOLERANCE = 0.001  # Cost Distance and the engine use the same formula: 0.1 % at most
# Optimal Path As Line sometimes stops before the start; the accumulated cost is still right.
INCOMPLETE = "line incomplete"


@dataclass(frozen=True)
class Export:
    profile: str
    folder: Path
    windows_folder: str
    pairs: int


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def windows_path(path: Path) -> str:
    """The folder as Windows sees it through WSL (\\\\wsl.localhost\\<distro>\\...)."""
    distro = os.environ.get("WSL_DISTRO_NAME", "Ubuntu")
    return "\\\\wsl.localhost\\" + distro + str(path).replace("/", "\\")


Site = tuple[costsurface.AreaResult, routes.Grids, Path]


def _site(conn: psycopg.Connection[Any], data_dir: Path, profile: str, files: TileFiles,
          model: CostModel, **build: Any) -> Site:  # fmt: skip
    area = costsurface.build_area(conn, data_dir, f"site:{profile}", files, model=model, **build)
    grids = routes.Grids.of_area(area.folder / "areas" / area.area.key)
    return area, grids, data_dir / "benchmark" / profile / area.folder.name


def export(conn: psycopg.Connection[Any], data_dir: Path, profile: str, files: TileFiles, *,
           model: CostModel = DEFAULT_COST_MODEL, **build: Any) -> Export:  # fmt: skip
    """Write the folder for Spatial Analyst; an export of the same build is written again."""
    area, grids, folder = _site(conn, data_dir, profile, files, model, **build)
    fine = grids.levels["2"]
    pairs = routes.ensure_pairs(conn, profile, fine)
    folder.mkdir(parents=True, exist_ok=True)
    values = np.where(fine.values > 0, fine.values, NODATA).astype(np.float32)
    rows, cols = values.shape
    with rasterio.open(
        folder / "cost_2m.tif", "w", driver="GTiff", width=cols, height=rows, count=1,
        dtype="float32", crs="EPSG:25832", nodata=NODATA, compress="deflate", tiled=True,
        transform=from_origin(fine.x_min, fine.y_max, fine.cell_m, fine.cell_m),
    ) as target:  # fmt: skip
        target.write(values, 1)
    with (folder / "pairs.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ordinal", "pair_id", "start_x", "start_y", "goal_x", "goal_y"])
        for pair in pairs:
            sr, sc, _ = routes.snap_cell(fine, *pair.start)
            gr, gc, _ = routes.snap_cell(fine, *pair.goal)
            writer.writerow([pair.ordinal, pair.pair_id, *fine.centre(sr, sc),
                             *fine.centre(gr, gc)])  # fmt: skip
    manifest = {
        "profile": profile,
        "cost_build_id": area.build_id,
        "build_folder": area.folder.name,
        "model_version": model.version,
        "pair_rule": routes.PAIR_RULE,
        "files": {name: _sha256(folder / name) for name in ("cost_2m.tif", "pairs.csv")},
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return Export(profile, folder, windows_path(folder), len(pairs))


@dataclass(frozen=True)
class Imported:
    profile: str
    folder: Path
    run_ids: list[int]
    rows: list[dict[str, Any]]


def import_results(conn: psycopg.Connection[Any], data_dir: Path, profile: str, files: TileFiles,
                   *, model: CostModel = DEFAULT_COST_MODEL, **build: Any) -> Imported:  # fmt: skip
    """Store the Spatial Analyst routes as route runs and compare them with the engine's."""
    area, grids, folder = _site(conn, data_dir, profile, files, model, **build)
    manifest = json.loads((folder / "manifest.json").read_text())
    for name, digest in manifest["files"].items():
        if _sha256(folder / name) != digest:
            msg = f"{folder / name} changed since the export; export again"
            raise CoreError(msg)
    results_path, vertices_path = folder / "sa_results.csv", folder / "sa_vertices.csv"
    if not results_path.exists() or not vertices_path.exists():
        msg = f"no Spatial Analyst results in {folder}; run adapters/arcgis/sa_benchmark.py there"
        raise CoreError(msg)
    fine = grids.levels["2"]
    pairs = {p.ordinal: p for p in routes.ensure_pairs(conn, profile, fine)}
    lines: dict[tuple[int, str], list[tuple[int, int, float, float]]] = {}
    with vertices_path.open(newline="") as handle:
        for v in csv.DictReader(handle):
            key = (int(v["ordinal"]), v["tool"])
            lines.setdefault(key, []).append(
                (int(v["part"]), int(v["order"]), float(v["x"]), float(v["y"]))
            )
    run_ids = []
    with results_path.open(newline="") as handle:
        for r in csv.DictReader(handle):
            ordinal, tool = int(r["ordinal"]), r["tool"]
            if tool not in TOOLS or ordinal not in pairs:
                msg = f"sa_results.csv: unknown tool {tool!a} or pair {ordinal}"
                raise CoreError(msg)
            points = chain(lines.get((ordinal, tool), []), pairs[ordinal].start)
            if len(points) < 2:
                msg = f"sa_vertices.csv: no route for pair {ordinal} with {tool}"
                raise CoreError(msg)
            cost_2m, blocked = routes.cost_along(fine, routes.line_cells(fine, points), model.cap)
            pair = pairs[ordinal]
            snaps = routes.snap_cell(fine, *pair.start)[2], routes.snap_cell(fine, *pair.goal)[2]
            run = routes.Run(
                "2", TOOLS[tool], pair.start, pair.goal, *snaps, True, float(r["cost"]),
                cost_2m, blocked, routes.length_of(points), 0, fine.values.size,
                fine.values.size, float(r["seconds"]), points,
            )  # fmt: skip
            request = f"study:{profile}:{ordinal}"
            reach = 2 * fine.cell_m  # the line must start and end in the snapped end cells
            ends = (fine.centre(*routes.snap_cell(fine, *pair.start)[:2]),
                    fine.centre(*routes.snap_cell(fine, *pair.goal)[:2]))  # fmt: skip
            whole = {min(math.dist(end, points[0]), math.dist(end, points[-1])) <= reach
                     for end in ends} == {True}  # fmt: skip
            variant = "" if whole else INCOMPLETE
            run_ids.append(routes.store(conn, area.build_id, request, run, pair_id=pair.pair_id,
                                        variant=variant))  # fmt: skip
    ours = routes.reference_runs(conn, area.build_id, list(pairs.values()))
    if not ours:
        msg = f"no 2 m routes of the engine on this build; run: route-study {profile}"
        raise CoreError(msg)
    rows = [r for r in routes.study_rows(conn, ours + run_ids) if r["reachable"]]
    return Imported(profile, folder, run_ids, rows)


def chain(
    vertices: list[tuple[int, int, float, float]], start: tuple[float, float]
) -> list[tuple[float, float]]:
    """One line from the parts a tool wrote (part, order, x, y), joined end to end from start.

    Optimal Path As Line may write a route as several features in no particular order; each part
    is taken in the direction that continues the line, nearest end first.
    """
    parts: dict[int, list[tuple[float, float]]] = {}
    for part, _, x, y in sorted(vertices):
        parts.setdefault(part, []).append((x, y))
    left = list(parts.values())
    line: list[tuple[float, float]] = []
    here = start
    while left:
        best = min(range(len(left)), key=lambda i: min(math.dist(here, left[i][0]),
                                                       math.dist(here, left[i][-1])))  # fmt: skip
        piece = left.pop(best)
        if math.dist(here, piece[-1]) < math.dist(here, piece[0]):
            piece = piece[::-1]
        line += piece if not line or line[-1] != piece[0] else piece[1:]
        here = line[-1]
    return line


def format_import(result: Imported) -> list[str]:
    """Spatial Analyst's own accumulated cost against the engine's 2 m A* cost of each pair.

    Cost Distance uses the formula of the engine, so it must agree within TOLERANCE. Distance
    Accumulation is not bound to 8 directions; its cost shows the grid bias of 8 directions.
    """
    lines = [
        f"benchmark {result.profile}: Spatial Analyst against the engine (2 m, A*)",
        f"{'pair':>4} {'tool':>24} {'own cost':>12} {'vs engine':>10} {'cost at 2 m':>12}"
        f" {'length m':>9} {'mean dev':>8} {'max dev':>8} {'<=10 m':>7} {'seconds':>8}",
    ]
    for r in result.rows:
        own = r["ref_cost"]
        verdict = ""
        if r["method"] == "sa_cost_distance" and own:
            verdict = " ok" if abs(r["cost"] - own) / own <= TOLERANCE else " OUTSIDE 0.1%"
        if r["variant"] == INCOMPLETE:
            verdict += f" ({INCOMPLETE})"
        lines.append(
            f"{r['pair']:>4} {r['method']:>24} {r['cost']:>12,.1f} {_pct(r['cost'], own):>10}"
            f" {r['cost_2m']:>12,.1f} {r['length_m']:>9,.0f} {r['mean_dev_m']:>8.1f}"
            f" {r['max_dev_m']:>8.1f} {100 * r['within_10m']:>6.0f}% {r['seconds']:>8.2f}{verdict}"
        )
    return lines


def _pct(value: float | None, ref: float | None) -> str:
    if value is None or not ref:
        return "-"
    return f"{100 * (value - ref) / ref:+.3f}%"
