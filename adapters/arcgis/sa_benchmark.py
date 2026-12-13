"""Benchmark R5: the test routes of one site with ArcGIS Spatial Analyst (run on Windows).

Run with the Python of ArcGIS Pro, on a folder written by `make benchmark-export`:

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\scripts\\propy.bat" -s sa_benchmark.py FOLDER

-s keeps packages of a Python installed for the Windows user (for example a NumPy 2 in
%APPDATA%\\Python\\Python311) out of the ArcGIS environment, whose own modules need its NumPy.

The folder holds cost_2m.tif (cells that cannot be crossed are NoData) and pairs.csv (the start
and end cell centres the engine used). For every pair two tools are run:

- cost_distance: Cost Distance and Cost Path As Polyline, 8 directions and the formula of the
  engine, so the costs should agree within 0.1 %;
- distance_accumulation: Distance Accumulation and Optimal Path As Line, the newer tool whose
  paths are not bound to 8 directions, as a reference for the grid bias of 8 directions.

It writes sa_results.csv (pair, tool, cost, seconds) and sa_vertices.csv (pair, tool, part,
order, x, y) into the same folder; `make benchmark-import` reads them back. Nothing else is
changed, and the scratch rasters go to the memory workspace.
"""

from __future__ import annotations

import csv
import sys
import time
from pathlib import Path

import arcpy  # type: ignore[import-not-found]
from arcpy import sa  # type: ignore[import-not-found]

TOOLS = ("cost_distance", "distance_accumulation")


def point_layer(name: str, x: float, y: float, spatial_reference: object) -> str:
    path = f"memory\\{name}"
    if arcpy.Exists(path):
        arcpy.management.Delete(path)
    arcpy.management.CreateFeatureclass(
        "memory", name, "POINT", spatial_reference=spatial_reference
    )
    with arcpy.da.InsertCursor(path, ["SHAPE@XY"]) as cursor:
        cursor.insertRow([(x, y)])
    return path


def vertices(feature_class: str) -> list[tuple[int, int, float, float]]:
    out = []
    parts = 0  # every part of every feature gets a number of its own
    with arcpy.da.SearchCursor(feature_class, ["SHAPE@"]) as cursor:
        for (shape,) in cursor:
            for part in shape:
                part_no, parts = parts, parts + 1
                for order, point in enumerate(part):
                    if point is not None:
                        out.append((part_no, order, point.X, point.Y))
    return out


def cell_value(raster: object, x: float, y: float) -> float:
    text = arcpy.management.GetCellValue(raster, f"{x} {y}").getOutput(0)
    return float(str(text).replace(",", "."))


def main(folder: Path) -> int:
    if arcpy.CheckExtension("Spatial") != "Available":
        print("ERROR: the Spatial Analyst licence is not available", file=sys.stderr)
        return 1
    arcpy.CheckOutExtension("Spatial")
    cost_path = str(folder / "cost_2m.tif")
    cost = sa.Raster(cost_path)
    reference = arcpy.Describe(cost_path).spatialReference
    arcpy.env.overwriteOutput = True
    arcpy.env.snapRaster = cost_path
    arcpy.env.cellSize = cost_path
    arcpy.env.extent = cost_path
    arcpy.env.outputCoordinateSystem = reference
    with (folder / "pairs.csv").open(newline="") as handle:
        pairs = list(csv.DictReader(handle))
    results, points = [], []
    for pair in pairs:
        ordinal = int(pair["ordinal"])
        sx, sy = float(pair["start_x"]), float(pair["start_y"])
        gx, gy = float(pair["goal_x"]), float(pair["goal_y"])
        source = point_layer("source", sx, sy, reference)
        target = point_layer("target", gx, gy, reference)

        began = time.perf_counter()
        backlink = "memory\\backlink"
        accumulated = sa.CostDistance(source, cost, out_backlink_raster=backlink)
        path = "memory\\cost_path"
        sa.CostPathAsPolyline(target, accumulated, backlink, path)
        seconds = time.perf_counter() - began
        results.append((ordinal, "cost_distance", cell_value(accumulated, gx, gy), seconds))
        points += [(ordinal, "cost_distance", *v) for v in vertices(path)]

        began = time.perf_counter()
        back = "memory\\back_direction"
        accumulation = sa.DistanceAccumulation(
            source, in_cost_raster=cost, out_back_direction_raster=back
        )
        line = "memory\\optimal_path"
        sa.OptimalPathAsLine(target, accumulation, back, line)
        seconds = time.perf_counter() - began
        results.append(
            (ordinal, "distance_accumulation", cell_value(accumulation, gx, gy), seconds)
        )
        points += [(ordinal, "distance_accumulation", *v) for v in vertices(line)]
        print(f"pair {ordinal}: " + ", ".join(f"{t} {c:,.1f} in {s:.1f} s"
                                             for _, t, c, s in results[-2:]))  # fmt: skip
        arcpy.management.Delete("memory")

    with (folder / "sa_results.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ordinal", "tool", "cost", "seconds"])
        writer.writerows(results)
    with (folder / "sa_vertices.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ordinal", "tool", "part", "order", "x", "y"])
        writer.writerows(points)
    version = arcpy.GetInstallInfo()["Version"]
    print(f"written: {folder / 'sa_results.csv'} and sa_vertices.csv (ArcGIS Pro {version})")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: propy.bat sa_benchmark.py FOLDER", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1])))
