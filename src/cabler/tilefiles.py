"""Local files of catalogued terrain tiles, for the stages that read heights.

A tile of a tile set (fetched one by one) is a file of its own under the raw folder. The tiles of
a snapshot zip, or of the one zip inside it (Hamburg delivers that), are unpacked into a scratch
folder the first time they are needed. An unpacked tile is always compared with the SHA-256 that
the catalogue recorded; a tile-set file only with ``verify``, because hashing every file of a large
survey costs more than reading it (``tiles --verify`` checks them all).

The scratch folder may be kept between runs: an inner zip already there is reused when its size is
the size the outer zip records, an unpacked tile when its SHA-256 is the catalogued one. Files are
written under a temporary name and renamed, so a run never reads a file another is still writing.
A kept folder matters on WSL: its disk image grows with every write and never shrinks, and the
inner zip of Hamburg is 1.5 GB.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Any

import psycopg

from cabler import load, terrain
from cabler.tiles import is_safe_name

# A tile that changed keeps its older rows (superseded, corrupt) beside the one that is fetched:
# that one is the file, and only when there is none does the newest row say why.
TILE_SQL = """
SELECT local_path, status FROM meta.tile WHERE source_id = %s AND name = %s
ORDER BY status = 'fetched' DESC, remote_timestamp DESC LIMIT 1
"""


class TileError(Exception):
    """A tile that cannot be found, or whose file differs from the catalogue."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 22):
            digest.update(chunk)
    return digest.hexdigest()


class TileFiles:
    """Paths of tile files by source, name and checksum; close it to release the zips."""

    def __init__(
        self, conn: psycopg.Connection[Any], raw: Path, scratch: Path, *, verify: bool
    ) -> None:
        self._conn = conn
        self._raw = raw
        self._scratch = scratch
        self._verify = verify
        self._paths: dict[tuple[str, str], Path] = {}
        self._zips: dict[str, tuple[zipfile.ZipFile, dict[str, str]]] = {}
        self._open: list[zipfile.ZipFile] = []

    def __enter__(self) -> TileFiles:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        for archive in reversed(self._open):
            archive.close()
        self._open.clear()
        self._zips.clear()

    def path(self, source_id: str, name: str, sha256: str) -> Path:
        """The local file of one catalogued tile."""
        known = self._paths.get((source_id, name))
        if known is not None:
            return known
        if not is_safe_name(name):
            msg = f"{name!a}: not a plain file name"
            raise TileError(msg)
        row = self._conn.execute(TILE_SQL, (source_id, name)).fetchone()
        if row is not None and row[1] != "fetched":
            msg = f"{source_id}/{name}: the tile is marked {row[1]}; run tiles"
            raise TileError(msg)
        if row is not None:
            path = self._raw / str(row[0])
            if not path.is_file():
                msg = f"{source_id}/{name}: the file is missing; run tiles --verify"
                raise TileError(msg)
            if self._verify and sha256_of(path) != sha256:
                msg = f"{source_id}/{name}: the file differs from the catalogue; run tiles --verify"
                raise TileError(msg)
        else:
            path = self._unpack(source_id, name, sha256)
        self._paths[(source_id, name)] = path
        return path

    def _archive(self, source_id: str) -> tuple[zipfile.ZipFile, dict[str, str]]:
        """The zip that holds the tiles of a snapshot, and its members by file name."""
        if source_id in self._zips:
            return self._zips[source_id]
        row = self._conn.execute(terrain.SNAPSHOT_SQL, (source_id,)).fetchone()
        if row is None:
            msg = f"{source_id}: nothing was fetched"
            raise TileError(msg)
        outer = zipfile.ZipFile(load.snapshot_file(self._raw, str(row[0])))
        self._open.append(outer)
        archive = outer
        if not terrain.tif_members(outer):
            inner = terrain.inner_zip(outer, source_id)
            if outer.getinfo(inner).file_size > terrain.MAX_INNER_ZIP_BYTES:
                msg = (
                    f"{inner}: the zip inside is larger than {terrain.MAX_INNER_ZIP_BYTES:,} bytes"
                )
                raise TileError(msg)
            unpacked = self._scratch / source_id / PurePosixPath(inner).name
            size = outer.getinfo(inner).file_size
            if not (unpacked.exists() and unpacked.stat().st_size == size):
                with outer.open(inner) as source:
                    _write_new(unpacked, lambda target: shutil.copyfileobj(source, target, 1 << 22))
            archive = zipfile.ZipFile(unpacked)
            self._open.append(archive)
        members = {PurePosixPath(m).name: m for m, _ in terrain.tif_members(archive)}
        self._zips[source_id] = (archive, members)
        return archive, members

    def _unpack(self, source_id: str, name: str, sha256: str) -> Path:
        archive, members = self._archive(source_id)
        member = members.get(name)
        if member is None:
            msg = f"{source_id}/{name}: not in the snapshot; run catalogue"
            raise TileError(msg)
        target = self._scratch / source_id / "tiles" / name
        if target.exists() and sha256_of(target) == sha256:
            return target
        digest = hashlib.sha256()

        def copy(handle: Any) -> None:
            with archive.open(member) as source:
                while chunk := source.read(1 << 22):
                    digest.update(chunk)
                    handle.write(chunk)
            if digest.hexdigest() != sha256:
                msg = f"{source_id}/{name}: the file differs from the catalogue"
                raise TileError(msg)

        _write_new(target, copy)
        return target


def _write_new(path: Path, fill: Any) -> None:
    """Write a file under a temporary name beside it, then rename it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as target:
            fill(target)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
