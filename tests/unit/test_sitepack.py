"""The site package without a database: layer fields, the terrain mosaic and the report."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyogrio
import pyogrio.raw
import pytest
import rasterio
from rasterio.transform import from_origin

from cabler import sitepack
from cabler.core import CoreError
from cabler.sitepack import Site

TEXT, INTEGER, DOUBLE, BOOLEAN = 25, 20, 701, 16
POINT = bytes.fromhex("0101000000000000000000f03f0000000000000040")  # POINT (1 2)


def site(**changes: Any) -> Site:
    values: dict[str, Any] = {
        "profile": "farm",
        "decision_id": 12,
        "reviewer": "P",
        "reason": "flat farmland",
        "decided_at": datetime(2026, 11, 22, tzinfo=UTC).isoformat(),
        "site_run_id": 3,
        "key": "E0000N0000_2k",
        "state_key": "99",
        "rank": 1,
        "bounds": (0, 0, 2000, 2000),
        "rules_version": "9.0.0",
        "parameters": {"margin_m": 500, "terrain_sources": ["dgm"]},
        "measures": {},
    }
    values.update(changes)
    return Site(**values)


def test_the_layers_reach_the_margin_beyond_the_square() -> None:
    assert site().layer_bounds == (-500, -500, 2500, 2500)


def test_a_layer_keeps_its_field_types_and_its_nulls(tmp_path: Path) -> None:
    path = tmp_path / "site.gpkg"
    columns = [("name", TEXT), ("count", INTEGER), ("km", DOUBLE), ("ok", BOOLEAN)]
    rows = [("a", 1, 2.5, True, POINT), (None, None, None, False, POINT)]
    sitepack.write_layer(path, "things", "Point", columns, rows)
    _, _, _, fields = pyogrio.raw.read(path, layer="things")
    assert list(fields[0]) == ["a", None]
    assert fields[1][0] == 1
    assert np.isnan(fields[2][1])
    info = pyogrio.read_info(path, layer="things")
    assert list(info["fields"]) == ["name", "count", "km", "ok"]
    assert info["crs"] == "EPSG:25832"


def test_an_empty_layer_is_written_too(tmp_path: Path) -> None:
    path = tmp_path / "site.gpkg"
    sitepack.write_layer(path, "nothing", "Point", [("name", TEXT)], [])
    assert pyogrio.read_info(path, layer="nothing")["features"] == 0


def test_a_column_of_a_type_a_layer_cannot_hold_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CoreError, match="column area has a type a layer cannot hold"):
        sitepack.write_layer(tmp_path / "x.gpkg", "x", "Point", [("area", 1700)], [(1, POINT)])


class Tiles:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def execute(self, query: str, params: Any = None) -> Any:
        assert "FROM staging.terrain_tile_current" in query
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class Files:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def path(self, source_id: str, name: str, sha256: str) -> Path:
        return self.folder / name


def tile(folder: Path, x: int, y: int, value: float, nodata: float = -9999) -> tuple[Any, ...]:
    """A 1 km tile of 250 m pixels (4 x 4) whose south-west corner is given."""
    name = f"t_{x}_{y}.tif"
    with rasterio.open(
        folder / name,
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=1,
        dtype="float32",
        crs="EPSG:25832",
        transform=from_origin(x, y + 1000, 250, 250),
        nodata=nodata,
    ) as target:
        data = np.full((4, 4), value, dtype="float32")
        data[0, 0] = nodata
        target.write(data, 1)
    return ("dgm", name, "0" * 64, x, y, x + 1000, y + 1000, 250.0, 250.0)


def test_the_terrain_is_one_geotiff_with_no_data_where_a_tile_is_missing(tmp_path: Path) -> None:
    rows = [tile(tmp_path, 0, 0, 10.0), tile(tmp_path, 1000, 1000, 20.0, nodata=-1)]
    out = tmp_path / "terrain.tif"
    terrain = sitepack.write_terrain(Tiles(rows), out, site(), Files(tmp_path))  # type: ignore[arg-type]
    with rasterio.open(out) as result:
        data = result.read(1)
        assert (result.width, result.height, result.res) == (8, 8, (250.0, 250.0))
        assert result.nodata == -9999
        assert result.bounds == (0, 0, 2000, 2000)
    assert data[4, 0] == -9999  # the no-data pixel of the south-west tile stays no-data
    assert data[4, 1] == 10.0
    assert data[0, 4] == -9999  # the no-data of the other tile becomes the no-data of the package
    assert data[0, 5] == 20.0
    assert data[0, 0] == -9999  # the north-west kilometre has no tile
    assert terrain["cover"] == round(30 / 64, 6)
    assert [t["name"] for t in terrain["tiles"]] == ["t_0_0.tif", "t_1000_1000.tif"]


def test_a_square_without_tiles_or_with_too_little_terrain_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CoreError, match="no terrain tiles cover E0000N0000_2k"):
        sitepack.write_terrain(Tiles([]), tmp_path / "t.tif", site(), Files(tmp_path))  # type: ignore[arg-type]
    rows = [tile(tmp_path, 0, 0, 10.0), tile(tmp_path, 1000, 1000, 20.0)]
    parameters = {
        "margin_m": 500,
        "terrain_sources": ["dgm"],
        "profiles": [{"name": "farm", "minimum": {"terrain_cover": 0.5}}],
    }
    with pytest.raises(CoreError, match=r"the terrain covers 46\.88% of E0000N0000_2k"):
        sitepack.write_terrain(
            Tiles(rows),  # type: ignore[arg-type]
            tmp_path / "t.tif",
            site(parameters=parameters),
            Files(tmp_path),  # type: ignore[arg-type]
        )


def test_tiles_of_different_pixel_sizes_are_refused(tmp_path: Path) -> None:
    rows = [tile(tmp_path, 0, 0, 1.0), (*tile(tmp_path, 1000, 0, 1.0)[:7], 1.0, 1.0)]
    with pytest.raises(CoreError, match="one square pixel size"):
        sitepack.write_terrain(Tiles(rows), tmp_path / "t.tif", site(), Files(tmp_path))  # type: ignore[arg-type]


def test_the_report_names_the_folder_the_layers_and_the_terrain() -> None:
    result = sitepack.PackageResult(
        5,
        Path("/data/sandbox/sites/farm/E0000N0000_2k_abc"),
        "ab" * 32,
        [{"name": "parcels", "rows": 33_635, "sources": ["alkis_nrw"]}],
        {"tiles": [{}] * 100, "cover": 1.0},
        reused=True,
    )
    lines = sitepack.format_report(result)
    assert lines[0] == "site package 5: the same package exists"
    assert "parcels" in lines[3]
    assert "33,635 rows  alkis_nrw" in lines[3]
    assert "100 tiles, 100.00% with heights" in lines[4]
