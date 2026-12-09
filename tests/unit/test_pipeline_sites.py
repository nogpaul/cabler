"""The command-line side of the benchmark sites: what is printed, and when the exit code is 1.

The survey, the decisions and the package are replaced by canned results; no database is needed.
"""

from pathlib import Path
from typing import Any

import pytest
import rasterio.errors

from cabler import pipeline, sitepack, sites
from cabler.core import CoreError

PROPOSALS = [
    ("farm", 1, "E0331N5621_10k", "approved", 39, 1, 0.9, 0.04, 0.06, 0.08, 42.0, 13_024, "P"),
    ("farm", 2, "E0422N5741_10k", "waiting", 31, 2, 0.9, 0.06, 0.04, 0.07, None, 7_321, ""),
]


@pytest.fixture(autouse=True)
def wired(monkeypatch: pytest.MonkeyPatch, fake_connection: Any) -> None:
    conn = fake_connection()
    monkeypatch.setattr(pipeline.db, "connect", lambda role, environ=None: conn)
    monkeypatch.setattr(pipeline.sites, "proposal_rows", lambda conn: PROPOSALS)


def run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = pipeline.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def survey_result() -> sites.SurveyResult:
    counts = {"squares": 9, "cells_99": 16, "farm_passed_first": 0}
    counts.update({"farm_examined": 0, "farm_candidates": 0})
    return sites.SurveyResult(3, "ab" * 32, counts, {"itest": 1}, [])


def test_sites_surveys_from_one_snapshot_and_shows_the_proposals(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def survey(conn: Any, files: Any, **kwargs: Any) -> sites.SurveyResult:
        seen.update(kwargs, verify=files._verify)
        return survey_result()

    monkeypatch.setattr(pipeline.sites, "survey", survey)
    monkeypatch.setattr(
        pipeline.sites, "format_report", lambda result: [f"site survey {result.run_id}"]
    )
    code, out, _ = run(["sites", "dev"], capsys)
    assert code == 0
    # one snapshot; the tiles are not hashed for a survey (tiles --verify does that)
    assert seen == {"require_snapshot": True, "verify": False}
    assert "site survey 3" in out
    assert "farm                1 E0331N5621_10k   approved" in out
    assert "relief 42 m" in out
    assert "relief -" in out
    assert "(P)" in out


def test_list_shows_the_proposals_without_a_survey(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def survey(conn: Any, files: Any, **kwargs: Any) -> Any:
        raise AssertionError("no survey for --list")

    monkeypatch.setattr(pipeline.sites, "survey", survey)
    code, out, _ = run(["sites", "dev", "--list"], capsys)
    assert code == 0
    assert "proposals of the newest survey:" in out


def test_without_a_survey_the_list_says_what_to_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pipeline.sites, "proposal_rows", lambda conn: [])
    code, out, _ = run(["sites", "dev", "--list"], capsys)
    assert code == 0
    assert "no candidates (run: sites)" in out


def test_a_refused_survey_exits_with_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(conn: Any, files: Any, **kwargs: Any) -> Any:
        raise CoreError("no wind unit build; run: windcore")

    monkeypatch.setattr(pipeline.sites, "survey", refuse)
    code, _, err = run(["sites", "dev"], capsys)
    assert code == 1
    assert "ERROR sites: no wind unit build; run: windcore" in err


def test_an_unreadable_tile_ends_with_a_message_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unreadable(conn: Any, files: Any, **kwargs: Any) -> Any:
        raise rasterio.errors.RasterioIOError("t.tif: not recognized as a supported file format")

    monkeypatch.setattr(pipeline.sites, "survey", unreadable)
    code, _, err = run(["sites", "dev"], capsys)
    assert code == 1
    assert "ERROR sites: t.tif: not recognized" in err

    def full(*args: Any) -> Any:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pipeline.sitepack, "write_package", full)
    code, _, err = run(["site-package", "dev", "farm"], capsys)
    assert code == 1
    assert "ERROR site-package: [Errno 28] No space left on device" in err


def test_a_decision_is_recorded_and_the_proposals_of_its_profile_are_shown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def record(conn: Any, profile: str, key: str, decision: str, **kwargs: Any) -> int:
        seen.update(profile=profile, key=key, decision=decision, **kwargs)
        return 4

    monkeypatch.setattr(pipeline.sites, "record_decision", record)
    argv = ["site-decide", "dev", "farm", "E0331N5621_10k", "approved"]
    code, out, _ = run([*argv, "--reason", "flat farmland", "--reviewer", "P"], capsys)
    assert code == 0
    assert seen["reason"] == "flat farmland"
    assert "decision 4: farm/E0331N5621_10k -> approved" in out
    assert "E0422N5741_10k" in out


def test_a_refused_site_decision_exits_with_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> int:
        raise CoreError("profile farm already has an approved site (E0331N5621_10k); veto it first")

    monkeypatch.setattr(pipeline.sites, "record_decision", refuse)
    argv = ["site-decide", "dev", "farm", "E0422N5741_10k", "approved"]
    code, _, err = run([*argv, "--reason", "r", "--reviewer", "P"], capsys)
    assert code == 1
    assert "ERROR site-decide: profile farm already has an approved site" in err


def test_a_package_is_written_from_verified_tiles_into_the_data_folder(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def write(conn: Any, profile: str, env_dir: Path, files: Any) -> sitepack.PackageResult:
        seen.update(profile=profile, env_dir=env_dir, verify=files._verify)
        return sitepack.PackageResult(
            5, env_dir / "sites" / profile / "x", "cd" * 32, [], {"tiles": [], "cover": 0.0}, False
        )

    monkeypatch.setattr(pipeline.sitepack, "write_package", write)
    code, out, _ = run(["site-package", "dev", "farm"], capsys)
    assert code == 0
    assert seen["profile"] == "farm"
    assert seen["env_dir"].name == "dev"  # beside the raw snapshots of the environment
    assert seen["verify"] is True  # every tile of a package is checked against the catalogue
    assert "site package 5: written" in out


def test_a_refused_package_exits_with_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*args: Any) -> Any:
        raise CoreError("farm: no approved site; approve a candidate first (site-decide)")

    monkeypatch.setattr(pipeline.sitepack, "write_package", refuse)
    code, _, err = run(["site-package", "dev", "farm"], capsys)
    assert code == 1
    assert "ERROR site-package: farm: no approved site" in err
