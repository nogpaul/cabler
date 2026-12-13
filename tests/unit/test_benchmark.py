"""Benchmark R5: paths Windows can open and the methods the route table accepts."""

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import rasterio

from cabler import benchmark, routes
from cabler.core import CoreError

MIGRATION = Path(__file__).parents[2] / "db" / "migrations" / "0032_core_route.sql"


def test_a_wsl_folder_is_named_as_windows_sees_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    path = Path("/home/u/data/benchmark/site")
    assert benchmark.windows_path(path) == r"\\wsl.localhost\Ubuntu\home\u\data\benchmark\site"


def test_every_spatial_analyst_tool_is_a_method_the_route_table_accepts() -> None:
    text = MIGRATION.read_text()
    for method in benchmark.TOOLS.values():
        assert f"'{method}'" in text


def test_the_tolerance_is_a_tenth_of_a_percent() -> None:
    assert pytest.approx(0.001) == benchmark.TOLERANCE


def test_parts_written_in_any_order_are_joined_end_to_end_from_the_start() -> None:
    vertices = [
        (0, 0, 20.0, 0.0),
        (0, 1, 30.0, 0.0),  # the last part, written first
        (1, 0, 10.0, 0.0),
        (1, 1, 0.0, 0.0),  # the first part, written backwards
        (2, 0, 10.0, 0.0),
        (2, 1, 20.0, 0.0),
    ]
    assert benchmark.chain(vertices, (0.0, 0.0)) == [(0.0, 0.0), (10.0, 0.0), (20.0, 0.0),
                                                      (30.0, 0.0)]  # fmt: skip


class Area:
    build_id = 7
    folder = Path("1.0.0_abc")


def site(tmp_path: Path) -> tuple[routes.Grids, list[routes.Pair]]:
    values = np.ones((50, 50), dtype=np.float32)
    values[20:30, 20:30] = -1  # a building
    fine = routes.Grid(values, 1000.0, 9000.0, 2.0)
    grids = routes.Grids({"2": fine}, fine)
    pairs = [routes.Pair(11, 1, "random", (1005.0, 8995.0), (1095.0, 8905.0), None, None)]
    return grids, pairs


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    grids, pairs = site(tmp_path)
    folder = tmp_path / "benchmark" / "itest" / "1.0.0_abc"
    stored: list[routes.Run] = []

    def store(conn: Any, build_id: int, request: str, run: routes.Run, **_: Any) -> int:
        stored.append(run)
        return 100 + len(stored)

    monkeypatch.setattr(benchmark, "_site", lambda *a, **k: (Area(), grids, folder))
    monkeypatch.setattr(routes, "ensure_pairs", lambda *a: pairs)
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "reference_runs", lambda *a: [1])
    monkeypatch.setattr(routes, "study_rows", lambda conn, ids: [{"ids": ids, "reachable": True}])
    return {"folder": folder, "stored": stored, "grids": grids}


def test_an_export_writes_the_surface_the_end_cells_and_a_manifest(world: dict[str, Any]) -> None:
    done = benchmark.export(None, Path(), "itest", None)  # type: ignore[arg-type]
    folder = world["folder"]
    assert done.pairs == 1
    assert done.windows_folder.startswith("\\\\wsl.localhost\\")
    with rasterio.open(folder / "cost_2m.tif") as image:
        values = image.read(1)
        assert image.nodata == benchmark.NODATA
        assert values[25, 25] == benchmark.NODATA  # the building cannot be crossed
        assert values[0, 0] == 1.0
    row = (folder / "pairs.csv").read_text().splitlines()[1].split(",")
    assert [float(v) for v in row[2:]] == [1005.0, 8995.0, 1095.0, 8905.0]  # cell centres
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["cost_build_id"] == 7
    assert set(manifest["files"]) == {"cost_2m.tif", "pairs.csv"}


def write_results(folder: Path, tool: str = "cost_distance") -> None:
    (folder / "sa_results.csv").write_text(f"ordinal,tool,cost,seconds\n1,{tool},180.0,3.5\n")
    (folder / "sa_vertices.csv").write_text(
        "ordinal,tool,part,order,x,y\n"
        f"1,{tool},0,0,1005.0,8995.0\n1,{tool},0,1,1005.0,8905.0\n1,{tool},0,2,1095.0,8905.0\n"
    )


def test_an_import_stores_the_tool_routes_and_compares_them(world: dict[str, Any]) -> None:
    benchmark.export(None, Path(), "itest", None)  # type: ignore[arg-type]
    write_results(world["folder"])
    result = benchmark.import_results(None, Path(), "itest", None)  # type: ignore[arg-type]
    (run,) = world["stored"]
    assert run.method == "sa_cost_distance"
    assert run.cost == 180.0
    assert run.cost_2m == pytest.approx(180.0)  # 45 + 45 cells of 2 m at cost 1
    assert run.blocked_2m == 0
    assert run.length_m == pytest.approx(180.0)
    assert result.run_ids == [101]
    assert result.rows == [{"ids": [1, 101], "reachable": True}]


def test_an_import_refuses_changed_files_missing_results_and_unknown_tools(
    world: dict[str, Any],
) -> None:
    benchmark.export(None, Path(), "itest", None)  # type: ignore[arg-type]
    folder = world["folder"]
    with pytest.raises(CoreError, match="no Spatial Analyst results"):
        benchmark.import_results(None, Path(), "itest", None)  # type: ignore[arg-type]
    write_results(folder, tool="viewshed")
    with pytest.raises(CoreError, match="unknown tool"):
        benchmark.import_results(None, Path(), "itest", None)  # type: ignore[arg-type]
    (folder / "pairs.csv").write_text("changed\n")
    with pytest.raises(CoreError, match="changed since the export"):
        benchmark.import_results(None, Path(), "itest", None)  # type: ignore[arg-type]


def test_the_report_marks_cost_distance_within_the_tolerance() -> None:
    row = {"pair": 1, "ref_cost": 1000.0, "cost_2m": 1000.0, "length_m": 900.0,
           "mean_dev_m": 0.5, "max_dev_m": 4.0, "within_10m": 1.0, "seconds": 2.0}  # fmt: skip
    row["variant"] = ""
    rows = [
        {**row, "method": "astar", "cost": 1000.0},
        {**row, "method": "sa_cost_distance", "cost": 1000.5},
        {**row, "method": "sa_cost_distance", "cost": 1002.0},
        {**row, "method": "sa_distance_accumulation", "cost": 970.0},
        {**row, "method": "sa_distance_accumulation", "cost": 970.0, "variant": "line incomplete"},
    ]
    lines = benchmark.format_import(benchmark.Imported("itest", Path(), [], rows))
    assert lines[3].endswith(" ok")
    assert lines[4].endswith("OUTSIDE 0.1%")
    assert "-3.000%" in lines[5]
    assert lines[6].endswith("(line incomplete)")


def test_a_tool_line_that_stops_before_the_start_is_marked(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    variants: list[str] = []
    monkeypatch.setattr(routes, "store", lambda *a, variant="", **k: variants.append(variant) or 1)
    benchmark.export(None, Path(), "itest", None)  # type: ignore[arg-type]
    folder = world["folder"]
    (folder / "sa_results.csv").write_text(
        "ordinal,tool,cost,seconds\n1,distance_accumulation,1,1\n"
    )
    (folder / "sa_vertices.csv").write_text(
        "ordinal,tool,part,order,x,y\n"
        "1,distance_accumulation,0,0,1095.0,8905.0\n1,distance_accumulation,0,1,1095.0,8955.0\n"
    )
    benchmark.import_results(None, Path(), "itest", None)  # type: ignore[arg-type]
    assert variants == ["line incomplete"]
