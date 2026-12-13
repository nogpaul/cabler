"""Local tile files: tile sets, zips and zips inside zips, always held against the catalogue."""

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from cabler.tilefiles import TileError, TileFiles

TILE = b"II*\x00 a tile"
SHA = hashlib.sha256(TILE).hexdigest()


class Catalogue:
    """Answers the two queries of TileFiles: a tile-set row, or the newest snapshot."""

    def __init__(
        self, tile_path: str | None = None, snapshot: str | None = None, status: str = "fetched"
    ) -> None:
        self.tile_path = tile_path
        self.snapshot = snapshot
        self.status = status

    def execute(self, query: str, params: Any = None) -> Any:
        if "FROM meta.tile" in query:
            return Rows([(self.tile_path, self.status)] if self.tile_path else [])
        assert "FROM meta.source_version" in query
        return Rows([(self.snapshot,)] if self.snapshot else [])


class Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None


def files(tmp_path: Path, conn: Catalogue, verify: bool = True) -> TileFiles:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return TileFiles(conn, tmp_path / "raw", scratch, verify=verify)  # type: ignore[arg-type]


def test_a_tile_of_a_tile_set_is_its_own_file_checked_when_asked(tmp_path: Path) -> None:
    path = tmp_path / "raw" / "dgm" / "tiles" / "a.tif"
    path.parent.mkdir(parents=True)
    path.write_bytes(TILE)
    with files(tmp_path, Catalogue("dgm/tiles/a.tif")) as found:
        assert found.path("dgm", "a.tif", SHA) == path
    path.write_bytes(TILE + b"!")
    with files(tmp_path, Catalogue("dgm/tiles/a.tif"), verify=False) as found:
        assert found.path("dgm", "a.tif", SHA) == path  # a survey trusts tiles --verify
    with (
        files(tmp_path, Catalogue("dgm/tiles/a.tif")) as found,
        pytest.raises(TileError, match="differs from the catalogue"),
    ):
        found.path("dgm", "a.tif", SHA)


def test_a_tile_that_is_not_fetched_is_named_with_its_status(tmp_path: Path) -> None:
    with (
        files(tmp_path, Catalogue("dgm/tiles/a.tif", status="corrupt")) as found,
        pytest.raises(TileError, match=r"dgm/a\.tif: the tile is marked corrupt; run tiles"),
    ):
        found.path("dgm", "a.tif", SHA)


def test_a_missing_tile_file_is_reported(tmp_path: Path) -> None:
    with (
        files(tmp_path, Catalogue("dgm/tiles/a.tif")) as found,
        pytest.raises(TileError, match="the file is missing"),
    ):
        found.path("dgm", "a.tif", SHA)


def snapshot(tmp_path: Path, members: dict[str, bytes], inner: bool) -> str:
    """A snapshot folder with its manifest and a zip, or a zip that holds one zip."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    folder = tmp_path / "raw" / "hh" / "snap"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"file": "hh.zip"}))
    with zipfile.ZipFile(folder / "hh.zip", "w") as outer:
        if inner:
            outer.writestr("dgm1_hh/inner.zip", buffer.getvalue())
        else:
            for name, body in members.items():
                outer.writestr(name, body)
    return "hh/snap"


@pytest.mark.parametrize("inner", [False, True])
def test_a_tile_in_a_zip_is_unpacked_and_checked(tmp_path: Path, inner: bool) -> None:
    local = snapshot(tmp_path, {"dgm1_hh/a.tif": TILE, "dgm1_hh/b.tif": b"other"}, inner)
    with files(tmp_path, Catalogue(snapshot=local)) as found:
        path = found.path("hh", "a.tif", SHA)
        assert path.read_bytes() == TILE
        assert found.path("hh", "a.tif", SHA) == path  # unpacked once
        with pytest.raises(TileError, match="differs from the catalogue"):
            found.path("hh", "b.tif", SHA)
        with pytest.raises(TileError, match="not in the snapshot"):
            found.path("hh", "c.tif", SHA)


def test_a_kept_scratch_folder_is_reused_and_a_damaged_tile_written_again(
    tmp_path: Path,
) -> None:
    local = snapshot(tmp_path, {"dgm1_hh/a.tif": TILE}, inner=True)
    with files(tmp_path, Catalogue(snapshot=local)) as found:
        path = found.path("hh", "a.tif", SHA)
    inner = tmp_path / "scratch" / "hh" / "inner.zip"
    first = (inner.stat().st_mtime_ns, path.stat().st_mtime_ns)
    with files(tmp_path, Catalogue(snapshot=local)) as found:
        assert found.path("hh", "a.tif", SHA) == path
    assert (inner.stat().st_mtime_ns, path.stat().st_mtime_ns) == first  # nothing written
    path.write_bytes(b"damaged")
    with files(tmp_path, Catalogue(snapshot=local)) as found:
        assert found.path("hh", "a.tif", SHA).read_bytes() == TILE
    assert sorted(p.name for p in path.parent.iterdir()) == ["a.tif"]  # no temporary file left


def test_a_tile_that_differs_leaves_no_file_behind(tmp_path: Path) -> None:
    local = snapshot(tmp_path, {"dgm1_hh/b.tif": b"other"}, inner=False)
    with files(tmp_path, Catalogue(snapshot=local)) as found, pytest.raises(TileError):
        found.path("hh", "b.tif", SHA)
    assert list((tmp_path / "scratch" / "hh" / "tiles").iterdir()) == []


def test_a_source_without_a_snapshot_or_with_an_unsafe_name_is_refused(tmp_path: Path) -> None:
    with files(tmp_path, Catalogue()) as found:
        with pytest.raises(TileError, match="nothing was fetched"):
            found.path("hh", "a.tif", SHA)
        with pytest.raises(TileError, match="not a plain file name"):
            found.path("hh", "../a.tif", SHA)
