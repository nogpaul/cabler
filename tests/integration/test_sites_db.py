"""Benchmark sites against a real database: survey, decisions, append-only tables and the package.

Every test builds a small made-up world far outside Germany (4 x 4 km at E 100 km, N 5000 km) with
sources of its own and newest builds without units, inside a transaction that is rolled back.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import dataclasses
import errno
import hashlib
import json
import os
import shutil
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
import rasterio
from psycopg import sql
from rasterio.transform import from_origin

from cabler import db, sitepack, sites, sources
from cabler.core import CoreError
from cabler.sites import Profile, SiteRules
from cabler.tilefiles import TileError, TileFiles

pytestmark = pytest.mark.integration

if "CABLER_ENV" not in os.environ:
    pytest.skip("CABLER_ENV not set", allow_module_level=True)

X, Y = 100_000, 5_000_000
RULES = SiteRules(
    version="901.0.0",
    profiles=(
        Profile("itest_farm", "99", "agricultural", {"inside_share": 0.99}, {"protected": 0.4}),
        Profile("itest_forest", "99", "forest", {"relief_m": 100}),
    ),
    size_m=2000,
    margin_m=500,
    candidates=2,
    examine=4,
    relief_step_m=100,
    land_cover_source="itest_cover",
    admin_source="itest_admin",
    protected_sources=("itest_protected",),
    parcel_sources=("itest_parcels",),
    terrain_sources=("itest_dgm",),
    power_sources=("itest_osm",),
)
TABLES = ("site_rule_set", "site_run", "site_candidate", "site_decision", "site_package")
# the same world, but forest with a relief of at most 150 m: the eastern squares drop out
LATER = dataclasses.replace(
    RULES,
    version="901.0.1",
    profiles=(RULES.profiles[0], Profile("itest_forest", "99", "forest", {}, {"relief_m": 150})),
)


def register(conn: psycopg.Connection[Any], source_id: str) -> int:
    base = sources.load_all()["corine_clc5_2021"]
    sources.register(conn, dataclasses.replace(base, source_id=source_id))
    row = conn.execute(
        "INSERT INTO meta.source_version (source_id, remote_url, sha256, status)"
        " VALUES (%s, 'https://example.org/itest', repeat('0', 64), 'applied')"
        " RETURNING version_id",
        (source_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def terrain_tile(conn: psycopg.Connection[Any], raw: Path, col: int, row: int) -> None:
    """A 1 km tile of 100 m pixels: 50 m high in the west half, 100 and 300 m in the east."""
    x, y = X + col * 1000, Y + row * 1000
    height = {0: 50.0, 1: 50.0, 2: 100.0, 3: 300.0}[col]
    name = f"itest_{col}_{row}.tif"
    path = raw / "itest_dgm" / "tiles" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="float32",
        crs="EPSG:25832",
        transform=from_origin(x, y + 1000, 100, 100),
        nodata=-9999,
    ) as target:
        target.write(np.full((10, 10), height, dtype="float32"), 1)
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
        " VALUES ('itest_dgm', %s, %s, %s, 25832, 10, 10, 100, 100, %s, %s, %s, %s, 32, 3, 1,"
        " '-9999', '{}', ST_MakeEnvelope(%s, %s, %s, %s, 25832), true)",
        (name, digest, size, x, y, x + 1000, y + 1000, x, y, x + 1000, y + 1000),
    )


def world(conn: psycopg.Connection[Any], raw: Path) -> None:
    """A district of 4 x 4 km: farmland in the west, forest in the east, a reserve at the edge."""
    admin, cover = register(conn, "itest_admin"), register(conn, "itest_cover")
    protected, parcels = register(conn, "itest_protected"), register(conn, "itest_parcels")
    base = sources.load_all()["nrw_dgm1"]
    sources.register(conn, dataclasses.replace(base, source_id="itest_dgm"))
    for level, key in (("district", "99001"), ("municipality", "99001001")):
        conn.execute(
            "INSERT INTO staging.admin_area (source_id, feature_key, valid_from_version_id, level,"
            " area_key, name, land_flag, state_key, qa_flags, geom) VALUES ('itest_admin', %s,"
            " %s, %s, %s, 'Itest', 4, '99', '{}',"
            " ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (f"{level}-1", admin, level, key, X, Y, X + 4000, Y + 4000),
        )
    for key, code, x0 in (("west", "211", X), ("east", "311", X + 2000)):
        conn.execute(
            "INSERT INTO staging.land_cover (source_id, feature_key, valid_from_version_id,"
            " clc_code, qa_flags, geom) VALUES ('itest_cover', %s, %s, %s, '{}',"
            " ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (key, cover, code, x0, Y, x0 + 2000, Y + 4000),
        )
    conn.execute(
        "INSERT INTO staging.protected_area (source_id, feature_key, valid_from_version_id, kind,"
        " name, qa_flags, geom) VALUES ('itest_protected', 'r1', %s, 'nature_reserve', 'Reserve',"
        " '{}', ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
        (protected, X, Y, X + 1000, Y + 4000),
    )
    corners = ((X, Y), (X + 2000, Y), (X, Y + 2000), (X + 2000, Y + 2000))
    for number, (x0, y0) in enumerate(corners):
        conn.execute(
            "INSERT INTO staging.parcel (source_id, feature_key, valid_from_version_id, qa_flags,"
            " geom) VALUES ('itest_parcels', %s, %s, '{}',"
            " ST_Multi(ST_MakeEnvelope(%s, %s, %s, %s, 25832)))",
            (f"p{number + 1}", parcels, x0 + 10, y0 + 10, x0 + 1990, y0 + 1990),
        )
    for col in range(4):
        for row in range(4):
            terrain_tile(conn, raw, col, row)
    # newest builds without units: no real substation or wind unit can reach this world
    conn.execute(
        "INSERT INTO core.rule_set (version, parameters) VALUES ('901.0.0', '{}')"
        " ON CONFLICT (version) DO NOTHING"
    )
    conn.execute(
        "INSERT INTO core.build (rule_set_id, source_versions, decisions_through, counts,"
        " content_hash) SELECT rule_set_id, '{}', 0, '{}', repeat('a', 64)"
        " FROM core.rule_set WHERE version = '901.0.0'"
    )
    conn.execute(
        "INSERT INTO core.wind_rule_set (version, parameters) VALUES ('901.0.0', '{}')"
        " ON CONFLICT (version) DO NOTHING"
    )
    conn.execute(
        "INSERT INTO core.wind_build (rules_version, source_versions, counts, content_hash)"
        " VALUES ('901.0.0', '{}', '{}', repeat('b', 64))"
    )


@pytest.fixture
def scene(tmp_path: Path) -> Iterator[tuple[psycopg.Connection[Any], TileFiles, Path]]:
    raw = tmp_path / "data" / "raw"
    with db.connect("app") as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with conn.transaction(force_rollback=True):
            world(conn, raw)
            scratch = tmp_path / "scratch"
            scratch.mkdir()
            with TileFiles(conn, raw, scratch, verify=True) as files:
                yield conn, files, raw


def test_a_survey_measures_ranks_and_stores_the_squares(scene: Any) -> None:
    conn, files, _ = scene
    result = sites.survey(conn, files, RULES)
    assert result.isolation == "repeatable read"
    assert result.counts == {
        "cells_99": 16,
        "squares": 9,
        "itest_farm_passed_first": 9,
        "itest_farm_examined": 4,
        "itest_farm_candidates": 2,
        "itest_forest_passed_first": 9,
        "itest_forest_examined": 2,
        "itest_forest_candidates": 2,
    }
    rows = conn.execute(
        "SELECT profile, site_key, examined, rank, failed, inside_share::float8,"
        " agricultural::float8, forest::float8, protected::float8, parcels, relief_m::float8,"
        " terrain_cover::float8, ST_AsText(geom) FROM core.site_candidate WHERE site_run_id = %s"
        " ORDER BY profile, examined",
        (result.run_id,),
    ).fetchall()
    assert [r[:5] for r in rows] == [
        # the farmland of the west lies in the reserve; squares that overlap them are skipped
        ("itest_farm", "E0100N5000_2k", 1, None, ["protected>0.4"]),
        ("itest_farm", "E0100N5002_2k", 2, None, ["protected>0.4"]),
        ("itest_farm", "E0102N5000_2k", 3, 1, []),
        ("itest_farm", "E0102N5002_2k", 4, 2, []),
        ("itest_forest", "E0102N5000_2k", 1, 1, []),
        ("itest_forest", "E0102N5002_2k", 2, 2, []),
    ]
    assert rows[0][5:12] == (1.0, 1.0, 0.0, 0.5, 1, 0.0, 1.0)
    assert rows[4][5:12] == (1.0, 0.0, 1.0, 0.0, 1, 200.0, 1.0)  # heights of 100 and 300 m
    assert (
        rows[4][12]
        == "POLYGON((102000 5000000,102000 5002000,104000 5002000,104000 5000000,102000 5000000))"
    )
    stored = conn.execute(
        "SELECT rules_version, content_hash, source_versions ? 'itest_dgm_tiles'"
        " FROM core.site_run WHERE site_run_id = %s",
        (result.run_id,),
    ).fetchone()
    assert stored == ("901.0.0", result.content_hash, True)


def test_a_survey_of_the_same_data_gives_the_same_hash(scene: Any) -> None:
    conn, files, _ = scene
    first, second = sites.survey(conn, files, RULES), sites.survey(conn, files, RULES)
    assert second.run_id > first.run_id
    assert second.content_hash == first.content_hash


def status(conn: psycopg.Connection[Any], profile: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT site_key, status FROM core.site_proposal WHERE profile = %s ORDER BY rank",
        (profile,),
    ).fetchall()


def test_a_veto_moves_the_proposal_and_a_profile_has_one_approved_site(scene: Any) -> None:
    conn, files, _ = scene
    sites.survey(conn, files, RULES)
    first, second = "E0102N5000_2k", "E0102N5002_2k"
    assert status(conn, "itest_forest") == [(first, "proposed"), (second, "waiting")]

    def decide(key: str, decision: str) -> int:
        return sites.record_decision(
            conn, "itest_forest", key, decision, reason="itest", reviewer="itest"
        )

    decide(first, "vetoed")
    assert status(conn, "itest_forest") == [(first, "vetoed"), (second, "proposed")]
    decide(second, "approved")
    assert status(conn, "itest_forest") == [(first, "vetoed"), (second, "approved")]
    with pytest.raises(CoreError, match="already has an approved site"):
        decide(first, "approved")
    decide(second, "vetoed")  # a change of mind replaces the newest decision about the square
    decide(first, "approved")
    assert status(conn, "itest_forest") == [(first, "approved"), (second, "vetoed")]
    with pytest.raises(CoreError, match="it is no candidate"):
        sites.record_decision(
            conn, "itest_farm", "E0100N5000_2k", "approved", reason="r", reviewer="r"
        )


def test_an_approved_site_that_drops_out_still_blocks_others_and_can_be_vetoed(
    scene: Any,
) -> None:
    conn, files, _ = scene
    sites.survey(conn, files, RULES)
    approved_key = "E0102N5000_2k"
    sites.record_decision(conn, "itest_forest", approved_key, "approved", reason="r", reviewer="r")
    sites.survey(conn, files, LATER)  # the approved square is now rejected (relief 200 m)
    # the approval of the earlier survey still counts: nothing else is proposed
    assert status(conn, "itest_forest") == [
        ("E0100N5000_2k", "waiting"),
        ("E0100N5002_2k", "waiting"),
    ]
    with pytest.raises(CoreError, match="already has an approved site"):
        sites.record_decision(
            conn, "itest_forest", "E0100N5000_2k", "approved", reason="r", reviewer="r"
        )
    sites.record_decision(conn, "itest_forest", approved_key, "vetoed", reason="r", reviewer="r")
    assert status(conn, "itest_forest")[0] == ("E0100N5000_2k", "proposed")
    sites.record_decision(
        conn, "itest_forest", "E0100N5000_2k", "approved", reason="r", reviewer="r"
    )


def test_a_decision_that_does_not_replace_the_newest_one_is_refused(scene: Any) -> None:
    conn, files, _ = scene
    result = sites.survey(conn, files, RULES)
    sites.record_decision(conn, "itest_forest", "E0102N5000_2k", "vetoed", reason="r", reviewer="r")
    with pytest.raises(psycopg.errors.CheckViolation, match="must replace the newest one"):
        conn.execute(
            "INSERT INTO core.site_decision (profile, site_key, decision, reason, reviewer,"
            " site_run_id) VALUES ('itest_forest', 'E0102N5000_2k', 'approved', 'r', 'r', %s)",
            (result.run_id,),
        )


def test_the_application_role_cannot_change_surveys_or_decisions(scene: Any) -> None:
    conn, files, _ = scene
    sites.survey(conn, files, RULES)
    sites.record_decision(conn, "itest_forest", "E0102N5000_2k", "vetoed", reason="r", reviewer="r")
    for table in TABLES:
        for statement in ("DELETE FROM core.{}", "TRUNCATE core.{}"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql.SQL(statement).format(sql.Identifier(table)))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
        conn.execute("UPDATE core.site_decision SET decision = 'approved'")


def test_the_owner_is_refused_too_by_a_trigger() -> None:
    with db.connect("owner") as conn, conn.transaction(force_rollback=True):
        conn.execute("INSERT INTO core.site_rule_set (version, parameters) VALUES ('0.0.9', '{}')")
        run = conn.execute(
            "INSERT INTO core.site_run (rules_version, source_versions, counts, content_hash,"
            " isolation) VALUES ('0.0.9', '{}', '{}', repeat('a', 64), 'read committed')"
            " RETURNING site_run_id"
        ).fetchone()
        assert run is not None
        conn.execute(
            "INSERT INTO core.site_candidate (site_run_id, profile, site_key, examined, rank,"
            " failed, state_key, inside_share, artificial, agricultural, forest, water,"
            " wind_units, substations, protected, parcels, terrain_cover, geom)"
            " VALUES (%s, 'p', 'E0000N0000_1k', 1, 1, '{}', '99', 1, 0, 0, 0, 0, 0, 0, 0, 0, 0,"
            " ST_MakeEnvelope(0, 0, 1000, 1000, 25832))",
            run,
        )
        decision = conn.execute(
            "INSERT INTO core.site_decision (profile, site_key, decision, reason, reviewer,"
            " site_run_id) VALUES ('p', 'E0000N0000_1k', 'approved', 'r', 'r', %s)"
            " RETURNING decision_id",
            run,
        ).fetchone()
        assert decision is not None
        conn.execute(
            "INSERT INTO core.site_package (decision_id, profile, site_key, folder,"
            " manifest_sha256, files)"
            " VALUES (%s, 'p', 'E0000N0000_1k', 'f', repeat('a', 64), '{}')",
            decision,
        )
        columns = ("parameters", "counts", "rank", "reason", "folder")
        for table, column in zip(TABLES, columns, strict=True):
            for statement in (
                "UPDATE core.{0} SET {1} = {1}",
                "DELETE FROM core.{0}",
                "TRUNCATE core.{0} CASCADE",
            ):
                query = sql.SQL(statement).format(sql.Identifier(table), sql.Identifier(column))
                with (
                    pytest.raises(psycopg.errors.RestrictViolation, match="append-only"),
                    conn.transaction(),
                ):
                    conn.execute(query)


def approved(conn: psycopg.Connection[Any], files: TileFiles) -> None:
    sites.survey(conn, files, RULES)
    sites.record_decision(
        conn, "itest_forest", "E0102N5000_2k", "approved", reason="relief", reviewer="itest"
    )


def test_a_package_holds_the_layers_the_terrain_and_a_manifest_that_checks_out(
    scene: Any, tmp_path: Path
) -> None:
    conn, files, raw = scene
    approved(conn, files)
    result = sitepack.write_package(conn, "itest_forest", raw.parent, files)
    assert not result.reused
    folder = result.folder
    assert folder.parent == raw.parent / "sites" / "itest_forest"
    assert folder.name == f"E0102N5000_2k_{result.manifest_sha256[:12]}"
    for line in (folder / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o444
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["site"] == {
        "profile": "itest_forest",
        "key": "E0102N5000_2k",
        "state_key": "99",
        "bounds": [102_000, 5_000_000, 104_000, 5_002_000],
        "margin_m": 500,
        "layer_bounds": [101_500, 4_999_500, 104_500, 5_002_500],
    }
    assert manifest["selection"]["decision"]["reason"] == "relief"
    rows = {layer["name"]: layer["rows"] for layer in manifest["layers"]}
    assert rows == {
        "wind_units": 0,
        "substations": 0,
        "power_lines": 0,
        "land_cover": 2,  # both halves reach into the margin
        "protected_areas": 0,  # the reserve ends 500 m before the margin
        "parcels": 4,
        "municipalities": 1,
    }
    licences = {s["source_id"]: s["licence_id"] for s in manifest["sources"]}
    assert set(licences) == {"itest_admin", "itest_cover", "itest_parcels", "itest_dgm"}
    assert len(manifest["terrain"]["tiles"]) == 4
    with rasterio.open(folder / "terrain.tif") as terrain:
        heights = terrain.read(1)
        assert terrain.bounds == (102_000, 5_000_000, 104_000, 5_002_000)
    assert (heights[:, :10] == 100).all()
    assert (heights[:, 10:] == 300).all()
    recorded = conn.execute(
        "SELECT folder, manifest_sha256 FROM core.site_package WHERE package_id = %s",
        (result.package_id,),
    ).fetchone()
    assert recorded == (str(folder.relative_to(raw.parent)), result.manifest_sha256)

    again = sitepack.write_package(conn, "itest_forest", raw.parent, files)
    assert (again.reused, again.package_id, again.folder) == (True, result.package_id, folder)


POWER_LINE_SQL = """
INSERT INTO staging.osm_power_feature
    (source_id, layer, osm_key, valid_from_version_id, kind, power, geom, location)
VALUES ('itest_osm', 'lines', %(key)s, %(version)s, 'line', 'line',
        ST_GeomFromText(%(wkt)s, 25832), ST_PointOnSurface(ST_GeomFromText(%(wkt)s, 25832)))
"""


def test_power_lines_parallel_to_an_axis_are_cut_at_the_box_and_kept(scene: Any) -> None:
    conn, _, _ = scene
    version = register(conn, "itest_osm")
    lines = {
        "w1": "LINESTRING(100500 5001000, 101500 5001000)",  # east-west, wholly inside
        "w2": "LINESTRING(101000 5000500, 101000 5000700, 101000 5001500)",  # north-south, inside
        "w3": "LINESTRING(99000 5001500, 103000 5001500)",  # east-west, through the box
        "w4": "LINESTRING(100500 5000500, 101500 5001500)",  # diagonal, wholly inside
        "w5": "LINESTRING(99000 5002000, 103000 5002000)",  # only touches: along the top edge
        "w6": "LINESTRING(99000 5004000, 103000 5004000)",  # outside
    }
    for key, wkt in lines.items():
        conn.execute(POWER_LINE_SQL, {"key": key, "version": version, "wkt": wkt})
    layer = next(layer for layer in sitepack.LAYERS if layer.name == "power_lines")
    params = {"x0": X, "y0": Y, "x1": X + 2000, "y1": Y + 2000, "sources": ["itest_osm"]}
    rows = conn.execute(layer.sql, params).fetchall()
    lengths = {
        str(row[1]): conn.execute("SELECT ST_Length(ST_GeomFromWKB(%s))", (row[-1],)).fetchone()
        for row in rows
    }
    # with GEOS 3.9.0, ST_Intersection turns w1 and w2 into empty lines (ADR-0031)
    assert {key: round(value[0]) for key, value in lengths.items() if value} == {
        "w1": 1000,
        "w2": 1000,
        "w3": 2000,
        "w4": 1414,
    }


def package_rows(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute(
        "SELECT count(*) FROM core.site_package WHERE profile = 'itest_forest'"
    ).fetchone()
    return int(row[0]) if row else 0


def test_a_package_that_cannot_be_moved_into_place_is_not_recorded(
    scene: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, files, raw = scene
    approved(conn, files)

    def refuse(source: Path, target: Path) -> None:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(sitepack.os, "rename", refuse)
    with pytest.raises(CoreError, match="could not be moved into place"):
        sitepack.write_package(conn, "itest_forest", raw.parent, files)
    assert package_rows(conn) == 0  # the row went back with the transaction
    assert not list((raw.parent / "sites" / "itest_forest").iterdir())


def test_a_package_written_at_the_same_time_by_another_run_ends_with_a_message(
    scene: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, files, raw = scene
    approved(conn, files)

    def other_run_first(source: Path, target: Path) -> None:
        shutil.copytree(source, target)  # the other run moved the same package in just before
        raise OSError(errno.ENOTEMPTY, "Directory not empty")

    monkeypatch.setattr(sitepack.os, "rename", other_run_first)
    with pytest.raises(CoreError, match=r"another run wrote .* at the same time"):
        sitepack.write_package(conn, "itest_forest", raw.parent, files)
    assert package_rows(conn) == 0  # recorded by the other run, not twice


def test_scratch_folders_left_by_a_killed_run_are_removed(scene: Any) -> None:
    conn, files, raw = scene
    approved(conn, files)
    root = raw.parent / "sites" / "itest_forest"
    old, fresh = root / ".partial-old", root / ".partial-fresh"
    old.mkdir(parents=True)
    fresh.mkdir()
    an_hour_and_more = time.time() - sitepack.STALE_S - 60
    os.utime(old, (an_hour_and_more, an_hour_and_more))
    sitepack.write_package(conn, "itest_forest", raw.parent, files)
    assert not old.exists()
    assert fresh.exists()  # a run that may still be busy keeps its folder


def test_the_fetched_file_of_a_tile_is_found_beside_its_older_rows(scene: Any) -> None:
    conn, files, raw = scene
    for status, age in (("superseded", "2 days"), ("corrupt", "1 day")):
        conn.execute(
            "INSERT INTO meta.tile (source_id, name, remote_timestamp, size, sha256, local_path,"
            " status) VALUES ('itest_dgm', 'itest_0_0.tif', now() - %s::interval, 1,"
            " repeat('0', 64), 'itest_dgm/old/itest_0_0.tif', %s)",
            (age, status),
        )
    # a re-fetch updates the row, and an updated row is read after the older ones
    conn.execute(
        "UPDATE meta.tile SET size = size"
        " WHERE source_id = 'itest_dgm' AND name = 'itest_0_0.tif' AND status = 'fetched'"
    )
    sha = conn.execute(
        "SELECT file_sha256 FROM staging.terrain_tile_current WHERE name = 'itest_0_0.tif'"
    ).fetchone()
    assert sha is not None
    path = files.path("itest_dgm", "itest_0_0.tif", sha[0])
    assert path == raw / "itest_dgm" / "tiles" / "itest_0_0.tif"
    conn.execute(
        "UPDATE meta.tile SET status = 'removed'"
        " WHERE source_id = 'itest_dgm' AND name = 'itest_0_0.tif' AND status = 'fetched'"
    )
    with (
        TileFiles(conn, raw, raw.parent / "again", verify=True) as fresh,
        pytest.raises(TileError, match="the tile is marked removed"),
    ):
        fresh.path("itest_dgm", "itest_0_0.tif", sha[0])


def test_a_package_needs_an_approved_site(scene: Any) -> None:
    conn, files, raw = scene
    sites.survey(conn, files, RULES)
    with pytest.raises(CoreError, match="no approved site"):
        sitepack.write_package(conn, "itest_forest", raw.parent, files)


def test_a_tile_that_differs_from_the_catalogue_stops_the_package(
    scene: Any, tmp_path: Path
) -> None:
    conn, files, raw = scene
    approved(conn, files)
    damaged = raw / "itest_dgm" / "tiles" / "itest_2_0.tif"
    damaged.write_bytes(damaged.read_bytes() + b"\0")
    with (
        TileFiles(conn, raw, tmp_path / "again", verify=True) as fresh,
        pytest.raises(TileError, match="differs from the catalogue"),
    ):
        sitepack.write_package(conn, "itest_forest", raw.parent, fresh)
    assert not list((raw.parent / "sites" / "itest_forest").iterdir())  # nothing half-written
