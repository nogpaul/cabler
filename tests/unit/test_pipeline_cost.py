"""The command-line side of the cost surface: what is printed, and when the exit code is 1.

The builder and the report rows are replaced by canned results; no database is needed.
"""

from pathlib import Path
from typing import Any

import pytest
import rasterio.errors

from cabler import costsurface, pipeline
from cabler.core import CoreError


@pytest.fixture(autouse=True)
def wired(monkeypatch: pytest.MonkeyPatch, fake_connection: Any) -> None:
    conn = fake_connection()
    monkeypatch.setattr(pipeline.db, "connect", lambda role, environ=None: conn)


def run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = pipeline.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def result() -> costsurface.AreaResult:
    area = costsurface.Area("site", "nrw_farmland", 0, 0, 1000, 1000)
    tile = costsurface.TileResult(
        "E0000N0000", 0, 0, {}, {"cells": 250_000, "seconds": 0.4, "regions": 1,
        "nodata_share": 0.0, "barrier_share": 0.0, "passable_share": 1.0, "cost_min": 1.0,
        "cost_max": 1.0, "cost_mean": 1.0, "complexity_mean": 0.0, "terrain_cover": 1.0}, True,
    )  # fmt: skip
    summary = costsurface.summarise([tile], area, 0.5)
    return costsurface.AreaResult(4, area, 1, Path("/c"), 1.0, [tile], 0.5, 8, summary)


def test_cost_builds_with_the_workers_asked_for_and_prints_the_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def build(conn: Any, data: Path, request: str, files: Any, **kwargs: Any) -> Any:
        seen.update(kwargs, request=request, data=data.name)
        return result()

    monkeypatch.setattr(pipeline.costsurface, "build_area", build)
    code, out, _ = run(["cost", "dev", "site:nrw_farmland", "--workers", "3"], capsys)
    assert code == 0
    assert seen["request"] == "site:nrw_farmland"
    assert (seen["workers"], seen["env"], seen["data"]) == (3, "dev", "dev")
    assert seen["raw"].name == "raw"
    assert out.startswith("cost area 4: site nrw_farmland")


@pytest.mark.parametrize(
    "error",
    [CoreError("too large"), rasterio.errors.RasterioError("bad tile"), OSError("disk full")],
)
def test_cost_turns_known_errors_into_exit_code_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    def build(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(pipeline.costsurface, "build_area", build)
    code, _, err = run(["cost", "dev", "box:0,0,1,1"], capsys)
    assert code == 1
    assert err.startswith("ERROR cost: ")


def test_cost_needs_at_least_one_worker(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="at least 1"):
        pipeline.main(["cost", "dev", "box:0,0,1,1", "--workers", "0"])


def test_cost_report_lists_the_newest_areas(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = result().summary
    rows = [(4, "site", "nrw_farmland", "1.0.0", "f", 1, 1, 0.5, 8, 1.0, summary, None)]
    monkeypatch.setattr(pipeline.costsurface, "report_rows", lambda conn, limit: rows)
    code, out, _ = run(["cost-report", "dev", "--limit", "5"], capsys)
    assert code == 0
    assert "site:nrw_farmland" in out.splitlines()[1]
