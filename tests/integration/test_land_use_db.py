"""Land use and buildings from the cadastre: read from the files of the parcel source, then staged.

The sources alkis_*_land_use and alkis_*_buildings fetch nothing; they share the snapshot of the
parcel source. A tiny Hamburg export (NAS XML) and a tiny NRW GeoPackage stand in for the files.

Run with:  CABLER_ENV=dev pytest -m integration   (after `python -m cabler.migrate up dev`)
"""

import dataclasses
import io
import os
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import psycopg
import pyogrio.raw
import pytest

from cabler import apply, db, diff, fetch, load, remote, sources

pytestmark = pytest.mark.integration

if "CABLER_ENV" not in os.environ:
    pytest.skip("CABLER_ENV not set", allow_module_level=True)

HEAD = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<AX_Bestandsdatenauszug xmlns="http://www.adv-online.de/namespaces/adv/gid/7.1"'
    ' xmlns:gml="http://www.opengis.net/gml/3.2"><enthaelt><gml:FeatureCollection>'
)
TAIL = "</gml:FeatureCollection></enthaelt></AX_Bestandsdatenauszug>"


def nas_object(kind: str, gml_id: str, x: float, values: str = "") -> str:
    ring = f"{x} 0 {x + 10} 0 {x + 10} 10 {x} 10 {x} 0"
    return (
        f'<member><{kind} gml:id="{gml_id}">'
        "<lebenszeitintervall><AA_Lebenszeitintervall><beginnt>2024-03-01T10:00:00Z</beginnt>"
        "</AA_Lebenszeitintervall></lebenszeitintervall>"
        '<position><gml:Surface srsName="urn:adv:crs:ETRS89_UTM32"><gml:patches>'
        "<gml:PolygonPatch><gml:exterior><gml:Ring><gml:curveMember><gml:Curve><gml:segments>"
        f"<gml:LineStringSegment><gml:posList>{ring}</gml:posList></gml:LineStringSegment>"
        "</gml:segments></gml:Curve></gml:curveMember></gml:Ring></gml:exterior>"
        "</gml:PolygonPatch></gml:patches></gml:Surface></position>"
        f"{values}</{kind}></member>"
    )


def nas_export(*members: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("part_1.xml", (HEAD + "".join(members) + TAIL).encode("utf-8"))
    return buffer.getvalue()


def square(x: float, size: float = 10.0) -> bytes:
    points = [(x, 0), (x + size, 0), (x + size, size), (x, size), (x, 0)]
    ring = struct.pack("<BIII", 1, 3, 1, len(points)) + b"".join(
        struct.pack("<dd", *p) for p in points
    )
    return struct.pack("<BII", 1, 6, 1) + ring


def write_layer(path: Path, layer: str, fields: list[str], rows: list[tuple[Any, ...]]) -> None:
    pyogrio.raw.write(
        path,
        geometry=np.array([r[0] for r in rows], dtype=object),
        field_data=[np.array([r[1 + i] for r in rows], dtype=object) for i in range(len(fields))],
        fields=fields,
        geometry_type="MultiPolygon",
        crs="EPSG:25832",
        driver="GPKG",
        layer=layer,
    )


def nrw_zip() -> bytes:
    """One district: a GeoPackage with the layers Nutzung and GebauedeBauwerk."""
    use = ["oid", "aktualit", "nutzart", "bez", "name"]
    build = ["oid", "aktualit", "gebnutzbez", "funktion", "gfkzshh", "rellage", "name", "anzahlgs"]
    buffer = io.BytesIO()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "district.gpkg"
        write_layer(
            path,
            "Nutzung",
            use,
            [
                (square(0), "U1", "2024-05-06", "Wohnbaufläche", None, "Am Bach"),
                (square(20), "U2", "2024-05-06", "Landwirtschaft", "Ackerland", None),
                (square(40), "U3", "2024-05-06", "Mondlandschaft", None, None),  # no such class
            ],
        )
        write_layer(
            path,
            "GebauedeBauwerk",
            build,
            [
                (
                    square(0, 5),
                    "G1",
                    "2023-01-02",
                    "Wohnen",
                    "Wohnhaus",
                    "31001_1000",
                    None,
                    None,
                    "2",
                ),
                (
                    square(20, 5),
                    "G2",
                    "2023-01-02",
                    "Verkehr",
                    "Tiefgarage",
                    "31001_2461",
                    "Unter der Erdoberfläche",
                    None,
                    None,
                ),
            ],
        )
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.write(path, "district/district.gpkg")
    return buffer.getvalue()


def client_for(body: bytes) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        headers = {"ETag": '"r1"', "Content-Length": str(len(body))}
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    return remote.make_client(httpx.MockTransport(handle))


def family(parent_id: str, child_ids: dict[str, str]) -> tuple[sources.SourceSpec, ...]:
    """The parent source renamed (and without tiles), and its sharing sources pointed at it."""
    specs = sources.load_all()
    parent = dataclasses.replace(
        specs[parent_id], source_id=f"itest_{parent_id}", tiles_kind=None, max_bytes=10_000_000
    )
    children = tuple(
        dataclasses.replace(
            specs[name], source_id=new_id, shares=parent.source_id, max_bytes=10_000_000
        )
        for name, new_id in child_ids.items()
    )
    return (parent, *children)


def staged(conn: psycopg.Connection[Any], sql: str, source_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(sql, (source_id,)).fetchall()


def test_hamburg_land_use_and_buildings_share_the_parcel_snapshot(tmp_path: Path) -> None:
    parent, land, houses = family(
        "alkis_hamburg",
        {"alkis_hamburg_land_use": "itest_hh_land_use", "alkis_hamburg_buildings": "itest_hh_bld"},
    )
    body = nas_export(
        nas_object("AX_Wohnbauflaeche", "L1", 0, "<name>Am Deich</name>"),
        nas_object("AX_Wald", "L2", 20, "<vegetationsmerkmal>1100</vegetationsmerkmal>"),
        nas_object("AX_Gebaeude", "B1", 40, "<gebaeudefunktion>2000</gebaeudefunktion>"),
        nas_object(
            "AX_Gebaeude",
            "B2",
            60,
            "<gebaeudefunktion>2461</gebaeudefunktion>"
            "<lageZurErdoberflaeche>1200</lageZurErdoberflaeche>",
        ),
    )
    with db.connect("app") as conn, conn.transaction(force_rollback=True):
        for spec in (parent, land, houses):
            sources.register(conn, spec)
        assert load.load_source(conn, land, tmp_path, parent).status == "skipped"  # nothing yet
        fetch.fetch_source(conn, client_for(body), parent, tmp_path)

        loaded = load.load_source(conn, land, tmp_path, parent)
        assert (loaded.status, loaded.counts) == ("loaded", {"land_use_nas": 2})
        shared = conn.execute(
            "SELECT s.remote_url, s.sha256 = p.sha256, s.local_path = p.local_path"
            " FROM meta.source_version s, meta.source_version p"
            " WHERE s.version_id = %s AND p.source_id = %s",
            (loaded.version_id, parent.source_id),
        ).fetchone()
        assert shared is not None
        assert shared[0].startswith(f"shared:{parent.source_id}/")
        assert shared[1:] == (True, True)
        assert load.load_source(conn, land, tmp_path, parent).status == "skipped"  # same files

        diff.diff_source(conn, land)
        (step,) = apply.apply_source(conn, land).steps
        assert step.kinds == {"residential": 1, "forest": 1}
        assert step.flags == {}
        rows = staged(
            conn,
            "SELECT feature_key, class_code, class_delivered, detail_code, name, updated::text,"
            " area_m2 FROM staging.land_use_current WHERE source_id = %s ORDER BY 1",
            land.source_id,
        )
        assert [r[:6] for r in rows] == [
            ("L1", "residential", "AX_Wohnbauflaeche", None, "Am Deich", "2024-03-01"),
            ("L2", "forest", "AX_Wald", "1100", None, "2024-03-01"),
        ]
        assert [float(r[6]) for r in rows] == [100.0, 100.0]

        assert load.load_source(conn, houses, tmp_path, parent).counts == {"building_nas": 2}
        diff.diff_source(conn, houses)
        (step,) = apply.apply_source(conn, houses).steps
        assert step.kinds == {"Gebäude": 1, "Gebäude (below ground)": 1}
        rows = staged(
            conn,
            "SELECT feature_key, category, function_code, below_ground"
            " FROM staging.building_current WHERE source_id = %s ORDER BY 1",
            houses.source_id,
        )
        assert rows == [
            ("B1", "Gebäude", "31001_2000", False),
            ("B2", "Gebäude", "31001_2461", True),
        ]


def test_nrw_land_use_and_buildings_come_from_the_district_geopackage(tmp_path: Path) -> None:
    parent, land, houses = family(
        "alkis_nrw",
        {"alkis_nrw_land_use": "itest_nw_land_use", "alkis_nrw_buildings": "itest_nw_bld"},
    )
    with db.connect("app") as conn, conn.transaction(force_rollback=True):
        for spec in (parent, land, houses):
            sources.register(conn, spec)
        fetch.fetch_source(conn, client_for(nrw_zip()), parent, tmp_path)

        assert load.load_source(conn, land, tmp_path, parent).counts == {"land_use": 3}
        diff.diff_source(conn, land)
        (step,) = apply.apply_source(conn, land).steps
        assert step.kinds == {"residential": 1, "agriculture": 1, "unknown": 1}
        assert step.flags == {"class_unknown": 1}
        rows = staged(
            conn,
            "SELECT feature_key, class_code, class_delivered, detail, name, updated::text"
            " FROM staging.land_use_current WHERE source_id = %s ORDER BY 1",
            land.source_id,
        )
        assert rows == [
            ("U1", "residential", "Wohnbaufläche", None, "Am Bach", "2024-05-06"),
            ("U2", "agriculture", "Landwirtschaft", "Ackerland", None, "2024-05-06"),
            ("U3", None, "Mondlandschaft", None, None, "2024-05-06"),
        ]

        assert load.load_source(conn, houses, tmp_path, parent).counts == {"building": 2}
        diff.diff_source(conn, houses)
        (step,) = apply.apply_source(conn, houses).steps
        assert step.kinds == {"Wohnen": 1, "Verkehr (below ground)": 1}
        rows = staged(
            conn,
            "SELECT feature_key, category, function, function_code, below_ground, area_m2"
            " FROM staging.building_current WHERE source_id = %s ORDER BY 1",
            houses.source_id,
        )
        assert [r[:5] for r in rows] == [
            ("G1", "Wohnen", "Wohnhaus", "31001_1000", False),
            ("G2", "Verkehr", "Tiefgarage", "31001_2461", True),
        ]
        assert [float(r[5]) for r in rows] == [25.0, 25.0]


def test_a_sharing_source_cannot_be_loaded_without_its_parent(tmp_path: Path) -> None:
    _, land, _ = family(
        "alkis_hamburg",
        {"alkis_hamburg_land_use": "itest_hh_land_use", "alkis_hamburg_buildings": "itest_hh_bld"},
    )
    with db.connect("app") as conn, pytest.raises(load.LoadError, match="shares"):
        load.load_source(conn, land, tmp_path)
