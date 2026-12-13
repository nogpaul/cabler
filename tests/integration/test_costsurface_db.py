"""The cost surface against a real database: cell values, cache, repeatability and refusals.

Every test builds a small made-up world far outside Germany (2 x 2 km at E 100 km, N 5000 km) with
sources of its own, inside a transaction that is rolled back; the tile files go to a temporary
folder.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import dataclasses
import hashlib
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
import rasterio
from rasterio.transform import from_origin

from cabler import costsurface as cs
from cabler import db, sources
from cabler.core import CoreError
from cabler.costmodel import DEFAULT_COST_MODEL, register_cost_model
from cabler.tilefiles import TileFiles

pytestmark = pytest.mark.integration

if "CABLER_ENV" not in os.environ:
    pytest.skip("CABLER_ENV not set", allow_module_level=True)

X, Y = 100_000, 5_000_000
MODEL = dataclasses.replace(
    DEFAULT_COST_MODEL,
    version="901.0.0",
    states=("99",),
    land_use_sources=("itest_land",),
    building_sources=("itest_buildings",),
    protected_sources=("itest_protected",),
    restriction_sources=("itest_restriction",),
    line_sources=("itest_lines",),
    terrain_sources=("itest_dgm",),
    admin_source="itest_admin",
)
BOX = f"box:{X},{Y},{X + 2000},{Y + 2000}"


def register(conn: psycopg.Connection[Any], source_id: str, like: str = "corine_clc5_2021") -> int:
    sources.register(conn, dataclasses.replace(sources.load_all()[like], source_id=source_id))
    row = conn.execute(
        "INSERT INTO meta.source_version (source_id, remote_url, sha256, status)"
        " VALUES (%s, 'https://example.org/itest', repeat('0', 64), 'applied')"
        " RETURNING version_id",
        (source_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def terrain(conn: psycopg.Connection[Any], raw: Path) -> None:
    """One flat tile of 10 m pixels over the whole world, 50 m high."""
    name = "itest_flat.tif"
    path = raw / "itest_dgm" / "tiles" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path, "w", driver="GTiff", width=200, height=200, count=1, dtype="float32",
        crs="EPSG:25832", transform=from_origin(X, Y + 2000, 10, 10), nodata=-9999,
    ) as target:  # fmt: skip
        target.write(np.full((200, 200), 50.0, dtype="float32"), 1)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    size = path.stat().st_size
    conn.execute(
        "INSERT INTO meta.tile (source_id, name, remote_timestamp, size, sha256, local_path,"
        " status) VALUES ('itest_dgm', %s, now(), %s, %s, %s, 'fetched')",
        (name, size, digest, f"itest_dgm/tiles/{name}"),
    )
    conn.execute(
        "INSERT INTO staging.terrain_tile (source_id, name, file_sha256, file_size, epsg, width_px,"
        " height_px, pixel_x, pixel_y, x_min, y_min, x_max, y_max, bits_per_sample, sample_format,"
        " compression, nodata, qa_flags, footprint, is_current)"
        " VALUES ('itest_dgm', %s, %s, %s, 25832, 200, 200, 10, 10, %s, %s, %s, %s, 32, 3, 1,"
        " '-9999', '{}', ST_MakeEnvelope(%s, %s, %s, %s, 25832), true)",
        (name, digest, size, X, Y, X + 2000, Y + 2000, X, Y, X + 2000, Y + 2000),
    )


def world(conn: psycopg.Connection[Any], raw: Path) -> None:
    """Farmland in the west with a lake, a river and a stream; houses in the east."""
    admin = register(conn, "itest_admin")
    conn.execute(
        "INSERT INTO staging.admin_area (source_id, feature_key, valid_from_version_id, level,"
        " area_key, name, land_flag, state_key, qa_flags, geom) VALUES ('itest_admin', 'm1', %s,"
        " 'municipality', '99001001', 'Itest', 4, '99', '{}', "
        "ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
        (admin, X, Y, X + 2000, Y + 2000),
    )
    land = register(conn, "itest_land")
    for key, code, box in (
        ("west", "agriculture", (X, Y, X + 1000, Y + 2000)),
        ("east", "residential", (X + 1000, Y, X + 2000, Y + 2000)),
        ("lake", "lake", (X + 200, Y + 200, X + 260, Y + 260)),
        ("river", "river", (X + 500, Y, X + 520, Y + 2000)),
    ):
        conn.execute(
            "INSERT INTO staging.land_use (source_id, feature_key, valid_from_version_id,"
            " class_code, qa_flags, geom) VALUES ('itest_land', %s, %s, %s, '{}',"
            " ST_Multi(ST_Difference(ST_MakeEnvelope(%s, %s, %s, %s, 25832),"
            " ST_Union(ST_MakeEnvelope(%s, %s, %s, %s, 25832),"
            " ST_MakeEnvelope(%s, %s, %s, %s, 25832)))))",
            (key, land, code, *box,
             *((X + 200, Y + 200, X + 260, Y + 260) if key == "west" else (0, 0, 1, 1)),
             *((X + 500, Y, X + 520, Y + 2000) if key == "west" else (0, 0, 1, 1))),
        )  # fmt: skip
    buildings = register(conn, "itest_buildings")
    for key, category, x0 in (("house", "Gebäude", 1500), ("roof", "Sonstiges Bauwerk", 1600)):
        conn.execute(
            "INSERT INTO staging.building (source_id, feature_key, valid_from_version_id,"
            " category, qa_flags, geom) VALUES ('itest_buildings', %s, %s, %s, '{}', "
            "ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (key, buildings, category, X + x0, Y + 1500, X + x0 + 20, Y + 1520),
        )
    protected = register(conn, "itest_protected")
    for key, kind in (("r1", "nature_reserve"), ("f1", "habitat_area")):
        conn.execute(
            "INSERT INTO staging.protected_area (source_id, feature_key, valid_from_version_id,"
            " kind, qa_flags, geom) VALUES ('itest_protected', %s, %s, %s, '{}', "
            "ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (key, protected, kind, X, Y + 1000, X + 400, Y + 2000),
        )
    restriction = register(conn, "itest_restriction")
    for key, status, zone, box in (
        ("w1", "designated", "I", (X + 800, Y + 800, X + 840, Y + 840)),
        ("w3", "planned", "IIIA", (X, Y, X + 150, Y + 150)),
    ):
        conn.execute(
            "INSERT INTO staging.restriction_area (source_id, feature_key, valid_from_version_id,"
            " kind, status, zone, qa_flags, geom) VALUES ('itest_restriction', %s, %s,"
            " 'water_protection', %s, %s, '{}', ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (key, restriction, status, zone, *box),
        )
    lines = register(conn, "itest_lines", like="osm_nrw_lines")
    for key, kind, cls, line in (
        ("w1", "road", "motorway", (X, Y + 500, X + 1000, Y + 500)),
        ("w2", "waterway", "river", (X + 510, Y, X + 510, Y + 2000)),
        ("w3", "waterway", "stream", (X + 700, Y, X + 700, Y + 2000)),
        ("w4", "road", "footway", (X + 900, Y, X + 900, Y + 2000)),
    ):
        conn.execute(
            "INSERT INTO staging.osm_line_feature (source_id, osm_key, valid_from_version_id,"
            " kind, class, geom) VALUES ('itest_lines', %s, %s, %s, %s,"
            " ST_SetSRID(ST_MakeLine(ST_MakePoint(%s, %s), ST_MakePoint(%s, %s)), 25832))",
            (key, lines, kind, cls, *line),
        )
    sources.register(
        conn, dataclasses.replace(sources.load_all()["nrw_dgm1"], source_id="itest_dgm")
    )
    terrain(conn, raw)


@pytest.fixture
def scene(tmp_path: Path) -> Iterator[tuple[psycopg.Connection[Any], TileFiles, Path]]:
    raw = tmp_path / "data" / "raw"
    with db.connect("app") as conn, conn.transaction(force_rollback=True):
        world(conn, raw)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with TileFiles(conn, raw, scratch, verify=True) as files:
            yield conn, files, tmp_path / "data"


def cost_at(result: cs.AreaResult, x: float, y: float, name: str = "cost_2m") -> float:
    tx, ty = int(x // 1000 * 1000), int(y // 1000 * 1000)
    with rasterio.open(result.folder / cs.tile_key(tx, ty) / f"{name}.tif") as tile:
        row, col = tile.index(x, y)
        return float(tile.read(1)[row, col])


def test_an_area_is_built_with_the_value_of_every_kind_of_place(scene: Any) -> None:
    conn, files, data = scene
    result = cs.build_area(conn, data, BOX, files, model=MODEL)
    assert (len(result.tiles), result.inside) == (4, 1.0)
    assert all(t.built for t in result.tiles)
    expected = {
        (X + 300, Y + 700): 1,  # farmland
        (X + 1300, Y + 300): 30,  # residential
        (X + 1510, Y + 1510): cs.BARRIER_VALUE,  # a building
        (X + 1610, Y + 1610): 30,  # a roof is no barrier
        (X + 230, Y + 230): cs.BARRIER_VALUE,  # a lake
        (X + 820, Y + 820): cs.BARRIER_VALUE,  # water protection zone I
        (X + 300, Y + 1500): 30,  # reserve and FFH area: the larger, not the product
        (X + 100, Y + 100): 2,  # a planned zone III
        (X + 100, Y + 500): 20,  # the motorway across the farmland
        (X + 505, Y + 700): 10,  # the river: its line adds nothing to its water
        (X + 700, Y + 700): 5,  # a stream in the farmland
        (X + 900, Y + 700): 1,  # a footway is not in the model
    }
    found = {xy: cost_at(result, *xy) for xy in expected}
    assert found == pytest.approx(expected)
    rows = conn.execute(
        "SELECT tile_key, files, cost_min, regions, terrain_cover FROM core.cost_tile"
        " WHERE cost_build_id = %s ORDER BY tile_key",
        (result.build_id,),
    ).fetchall()
    assert [r[0] for r in rows] == ["E0100N5000", "E0100N5001", "E0101N5000", "E0101N5001"]
    assert all(set(r[1]) == set(cs.FILES) and r[4] == 1.0 for r in rows)
    assert rows[0][2] == 1.0
    assert rows[3][3] >= 1
    for tile in result.tiles:  # no two blocked cells meet only at a corner anywhere
        with rasterio.open(result.folder / tile.key / "cost_2m.tif") as f:
            blocked = f.read(1) <= 0
        nw, ne, sw, se = blocked[:-1, :-1], blocked[:-1, 1:], blocked[1:, :-1], blocked[1:, 1:]
        assert not ((nw & se & ~ne & ~sw) | (ne & sw & ~nw & ~se)).any()
    area = conn.execute(
        "SELECT kind, tiles, tiles_built, summary FROM core.cost_area WHERE cost_area_id = %s",
        (result.area_id,),
    ).fetchone()
    assert area[:3] == ("box", 4, 4)
    assert area[3]["km2"] == 4.0
    mosaic = result.folder / "areas" / result.area.key
    with rasterio.open(mosaic / "cost_2m.vrt") as vrt:
        assert (vrt.width, vrt.height) == (1000, 1000)
        assert float(next(vrt.sample([(X + 1300, Y + 300)]))[0]) == 30
    with rasterio.open(mosaic / "cost_25m.vrt") as vrt:
        assert vrt.count == 2
        assert vrt.res == (25.0, 25.0)


def test_a_second_request_reuses_every_tile(scene: Any) -> None:
    conn, files, data = scene
    first = cs.build_area(conn, data, BOX, files, model=MODEL)
    again = cs.build_area(conn, data, f"box:{X + 10},{Y + 10},{X + 1990},{Y + 990}", files,
                          model=MODEL)  # fmt: skip
    assert again.build_id == first.build_id
    assert [t.built for t in again.tiles] == [False, False]


def test_a_lost_tile_is_built_again_byte_for_byte(scene: Any) -> None:
    conn, files, data = scene
    first = cs.build_area(conn, data, BOX, files, model=MODEL)
    lost = first.folder / "E0101N5001"
    for path in lost.iterdir():
        path.chmod(0o644)
    shutil.rmtree(lost)
    again = cs.build_area(conn, data, BOX, files, model=MODEL)
    rebuilt = [t for t in again.tiles if t.built]
    assert [t.key for t in rebuilt] == ["E0101N5001"]
    stored = {t.key: t.files for t in first.tiles}
    assert rebuilt[0].files == stored["E0101N5001"]


def test_a_damaged_tile_file_is_built_again(scene: Any) -> None:
    conn, files, data = scene
    first = cs.build_area(conn, data, BOX, files, model=MODEL)
    tile = first.folder / "E0100N5000" / "cost_2m.tif"
    tile.chmod(0o644)
    tile.write_bytes(b"damaged")
    again = cs.build_area(conn, data, BOX, files, model=MODEL)  # damaged: rebuilt, same bytes
    assert [t.key for t in again.tiles if t.built] == ["E0100N5000"]
    assert hashlib.sha256(tile.read_bytes()).hexdigest() == first.tiles[0].files["cost_2m"]


def test_a_new_own_constraint_makes_a_new_build(scene: Any) -> None:
    conn, files, data = scene
    first = cs.build_area(conn, data, BOX, files, model=MODEL)
    conn.execute(
        "INSERT INTO core.user_constraint (effect, reason, author, geom)"
        " VALUES ('barrier', 'a pipeline', 'itest', "
        "ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
        (X + 300, Y + 600, X + 340, Y + 640),
    )
    second = cs.build_area(conn, data, BOX, files, model=MODEL)
    assert second.build_id != first.build_id
    assert cost_at(first, X + 320, Y + 620) == 1
    assert cost_at(second, X + 320, Y + 620) == cs.BARRIER_VALUE


def test_a_new_writer_version_makes_a_new_build(
    scene: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, files, data = scene
    first = cs.build_area(conn, data, BOX, files, model=MODEL)
    monkeypatch.setattr(cs, "WRITER_VERSION", cs.WRITER_VERSION + 1)
    second = cs.build_area(conn, data, BOX, files, model=MODEL)
    assert second.build_id != first.build_id
    assert second.folder != first.folder


@pytest.mark.parametrize(
    ("request_text", "message"),
    [
        (f"box:{X + 50_000},{Y},{X + 52_000},{Y + 2000}", "lies in the states of the model"),
        (f"box:{X},{Y},{X + 30_000},{Y + 30_000}", "more than the 400 km2"),
        ("pair:itest-no-such-unit", "no located wind unit has this key"),
        ("site:itest_no_profile", "itest_no_profile"),
    ],
)
def test_requests_that_cannot_be_built_are_refused(
    scene: Any, request_text: str, message: str
) -> None:
    conn, files, data = scene
    with pytest.raises(CoreError, match=message):
        cs.build_area(conn, data, request_text, files, model=MODEL)


def test_missing_inputs_are_named(scene: Any) -> None:
    conn, files, data = scene
    model = dataclasses.replace(MODEL, line_sources=("itest_lines", "itest_absent"))
    with pytest.raises(CoreError, match="nothing is applied for itest_absent"):
        cs.build_area(conn, data, BOX, files, model=model)


def test_the_tables_are_append_only_and_a_version_keeps_its_numbers(scene: Any) -> None:
    conn, files, data = scene
    result = cs.build_area(conn, data, BOX, files, model=MODEL)
    for sql in (
        "UPDATE core.cost_tile SET seconds = 0 WHERE cost_build_id = %s",
        "DELETE FROM core.cost_area WHERE cost_build_id = %s",
        "UPDATE core.cost_build SET folder = folder WHERE cost_build_id = %s",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(sql, (result.build_id,))
    with pytest.raises(CoreError, match="exists with other parameters"):
        register_cost_model(conn, dataclasses.replace(MODEL, floor=0.2))
    stored = conn.execute(
        "SELECT parameters FROM core.cost_model WHERE version = %s", (MODEL.version,)
    ).fetchone()
    assert stored is not None
    assert stored[0] == json.loads(json.dumps(MODEL.parameters()))
