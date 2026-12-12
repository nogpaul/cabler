"""The cost surface without a database: areas, the arithmetic of a tile, mosaics and reports."""

import dataclasses
import json
from collections import deque
from typing import Any

import numpy as np
import pytest
from defusedxml import ElementTree
from rasterio.transform import from_origin

from cabler import costsurface as cs
from cabler.core import CoreError
from cabler.costmodel import DEFAULT_COST_MODEL

M = DEFAULT_COST_MODEL


# ---------------------------------------------------------------- areas


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("site:nrw_farmland", ("site", "nrw_farmland")),
        ("pair: SEE900860141953 ", ("pair", "SEE900860141953")),
        ("box:1,2,3,4", ("box", "1,2,3,4")),
    ],
)
def test_requests_are_parsed(text: str, parsed: tuple[str, str]) -> None:
    assert cs.parse_request(text) == parsed


@pytest.mark.parametrize("text", ["nonsense", "site:", "road:a1", ""])
def test_a_wrong_request_names_the_three_forms(text: str) -> None:
    with pytest.raises(CoreError, match="site:<profile>, pair:<wind unit key> or box:"):
        cs.parse_request(text)


def test_snap_takes_whole_tiles_around_the_box() -> None:
    assert cs.snap(331_500, 5_621_000, 332_001, 5_621_999.5, 1000) == (
        331_000, 5_621_000, 333_000, 5_622_000,
    )  # fmt: skip


def test_tiles_run_south_to_north_and_west_to_east_with_their_keys() -> None:
    area = cs.Area("box", "x", 331_000, 5_621_000, 333_000, 5_623_000)
    corners = cs.tiles_of(area, 1000)
    assert corners[:3] == [(331_000, 5_621_000), (332_000, 5_621_000), (331_000, 5_622_000)]
    assert [cs.tile_key(x, y) for x, y in corners][-1] == "E0332N5622"
    assert area.km2 == 4.0


def test_an_area_key_keeps_only_safe_characters() -> None:
    assert cs.Area("box", "1,2,3,4", 0, 0, 1000, 1000).key == "box_1-2-3-4"
    assert cs.Area("pair", "SEE9../x y", 0, 0, 1000, 1000).key == "pair_SEE9..-x-y"


def test_a_pair_box_has_a_margin_of_at_least_the_minimum_and_grows_with_the_distance() -> None:
    near = cs.pair_box((100_200, 200_200), (100_700, 200_300), M)
    assert near == (99_000, 199_000, 102_000, 202_000)  # 1 km margin, snapped outwards
    far = cs.pair_box((100_000, 200_000), (120_000, 200_000), M)
    assert far == (95_000, 195_000, 125_000, 205_000)  # a quarter of 20 km


@pytest.mark.parametrize(
    ("ref", "message"),
    [("1,2,3", "four numbers"), ("a,b,c,d", "four numbers"), ("5,5,1,9", "must be larger")],
)
def test_a_wrong_box_is_refused(ref: str, message: str) -> None:
    with pytest.raises(CoreError, match=message):
        cs.parse_box(ref, 1000)


# ---------------------------------------------------------------- designations


@pytest.mark.parametrize(
    ("kind", "zone", "status", "factor"),
    [
        ("nature_reserve", None, None, 30),
        ("biosphere_zone", "core", None, 50),
        ("biosphere_zone", None, None, None),
        ("water_protection", "I", "designated", "barrier"),
        ("water_protection", "IIIA1", "designated", 2),
        ("water_protection", "I", "planned", 50),
        ("water_protection", "II", "historical", None),
        ("water_protection", None, "designated", None),
        ("flood_zone", None, "provisional", 2),
        ("flood_zone", None, "historical", None),
        ("castle", None, None, None),
    ],
)
def test_designation_factors(kind: str, zone: str | None, status: str | None, factor: Any) -> None:
    assert cs.designation_factor(M, kind, zone, status) == factor


def square(x0: float, y0: float, x1: float, y1: float) -> str:
    ring = [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
    return json.dumps({"type": "Polygon", "coordinates": [ring]})


def test_burn_keeps_the_largest_or_the_smallest_value_where_shapes_overlap() -> None:
    transform = from_origin(0, 10, 1, 1)
    items = [(square(0, 0, 6, 10), 30.0), (square(4, 0, 10, 10), 8.0)]
    largest = cs.burn(items, (10, 10), transform, fill=1.0)
    assert largest[5, 5] == 30
    assert largest[5, 8] == 8
    assert largest[5, 1] == 30
    smallest = cs.burn(items, (10, 10), transform, fill=1.0, keep="min")
    assert smallest[5, 5] == 8
    assert cs.burn([], (3, 3), transform, fill=1.0).tolist() == [[1.0] * 3] * 3


# ---------------------------------------------------------------- the diagonal check


def diagonal_only(mask: np.ndarray) -> bool:
    nw, ne, sw, se = mask[:-1, :-1], mask[:-1, 1:], mask[1:, :-1], mask[1:, 1:]
    return bool(((nw & se & ~ne & ~sw) | (ne & sw & ~nw & ~se)).any())


def test_two_cells_touching_at_a_corner_are_closed_on_both_diagonals() -> None:
    falling = np.array([[1, 0], [0, 1]], dtype=bool)
    assert cs.close_diagonals(falling).tolist() == [[True, True], [False, True]]
    rising = np.array([[0, 1], [1, 0]], dtype=bool)
    assert cs.close_diagonals(rising).tolist() == [[True, True], [True, False]]


def test_a_diagonal_wall_becomes_a_staircase_a_route_cannot_slip_through() -> None:
    wall = np.eye(8, dtype=bool)
    closed = cs.close_diagonals(wall)
    assert not diagonal_only(closed)
    assert (closed | ~wall).all()  # nothing that was blocked is opened


@pytest.mark.parametrize("seed", range(5))
def test_random_masks_settle_without_any_corner_contact(seed: int) -> None:
    mask = np.random.default_rng(seed).random((60, 60)) < 0.3
    closed = cs.close_diagonals(mask)
    assert not diagonal_only(closed)
    assert closed[mask].all()
    assert (cs.close_diagonals(closed) == closed).all()  # settled: nothing more to close


def eight_connected_count(passable: np.ndarray) -> int:
    seen = np.zeros(passable.shape, dtype=bool)
    count = 0
    rows, cols = passable.shape
    for start in zip(*np.nonzero(passable), strict=True):
        if seen[start]:
            continue
        count += 1
        queue = deque([start])
        seen[start] = True
        while queue:
            r, c = queue.popleft()
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    n = (r + dr, c + dc)
                    if 0 <= n[0] < rows and 0 <= n[1] < cols and passable[n] and not seen[n]:
                        seen[n] = True
                        queue.append(n)
    return count


@pytest.mark.parametrize("seed", range(3))
def test_after_the_check_four_and_eight_connected_regions_are_the_same(seed: int) -> None:
    blocked = cs.close_diagonals(np.random.default_rng(seed).random((40, 40)) < 0.4)
    labels, count = cs.regions(~blocked)
    assert count == eight_connected_count(~blocked)
    assert set(np.unique(labels[~blocked])) == set(range(1, count + 1))
    assert (labels[blocked] == 0).all()


def test_regions_are_four_connected_and_none_without_passable_cells() -> None:
    corner = np.array([[1, 0], [0, 1]], dtype=bool)
    labels, count = cs.regions(corner)
    assert count == 2
    assert labels[0, 0] != labels[1, 1]
    assert cs.regions(np.zeros((3, 3), dtype=bool))[1] == 0


# ---------------------------------------------------------------- slope and combination


def test_slope_of_a_plane_and_its_factor() -> None:
    x = np.arange(20, dtype="float32") * 2  # metres along a row, cells of 2 m
    plane = np.tile(x * 0.25, (20, 1))  # rises 25 cm per metre: 25 %
    slope = cs.slope_percent(plane, 2)
    assert np.allclose(slope, 25)
    factors = cs.slope_factor(np.array([0, 9.9, 10, 25, 70, np.nan]), M.slope_steps)
    assert factors.tolist() == pytest.approx([1.0, 1.0, 1.1, 1.3, 2.0, 1.0])


def layers(n: int = 6, **values: np.ndarray) -> cs.Layers:
    ones = np.ones((n, n), dtype="float32")
    no = np.zeros((n, n), dtype=bool)
    base: dict[str, Any] = {
        "base": ones.copy(), "base_barrier": no.copy(), "designation": ones.copy(),
        "designation_barrier": no.copy(), "lines": ones.copy(), "waterways": ones.copy(),
        "base_water": no.copy(), "buildings": no.copy(), "own_barrier": no.copy(),
        "own_avoid": ones.copy(), "own_prefer": ones.copy(),
        "height": np.zeros((n, n), dtype="float32"),
    }  # fmt: skip
    base.update(values)
    return cs.Layers(**base)


def test_combine_multiplies_designation_lines_and_own_factor_within_floor_and_cap() -> None:
    base = np.full((6, 6), 30, dtype="float32")
    designation = np.full((6, 6), 30, dtype="float32")
    lines = np.ones((6, 6), dtype="float32")
    lines[0, :] = 2
    prefer = np.full((6, 6), 0.5, dtype="float32")
    cost = cs.combine(layers(base=base, designation=designation, lines=lines,
                             own_prefer=prefer), M)  # fmt: skip
    assert cost[3, 3] == 450  # 30 x 30 x 0.5
    assert cost[0, 3] == 900
    capped = cs.combine(layers(base=base, designation=designation, lines=lines * 4), M)
    assert capped[0, 0] == 1000
    low = cs.combine(layers(base=np.full((6, 6), 0.8, dtype="float32"), own_prefer=prefer / 5), M)
    assert low[2, 2] == pytest.approx(M.floor)


def test_avoid_wins_over_prefer_where_both_lie() -> None:
    avoid = np.full((6, 6), 5, dtype="float32")
    prefer = np.full((6, 6), 0.5, dtype="float32")
    assert cs.combine(layers(own_avoid=avoid, own_prefer=prefer), M)[1, 1] == 5


def test_a_waterway_line_adds_nothing_on_water_but_does_on_land() -> None:
    waterways = np.full((6, 6), 10, dtype="float32")
    water = np.zeros((6, 6), dtype=bool)
    water[:, :3] = True
    base = np.where(water, 10, 1).astype("float32")
    cost = cs.combine(layers(base=base, waterways=waterways, base_water=water), M)
    assert cost[2, 1] == 10
    assert cost[2, 4] == 10


def test_barrier_wins_and_no_data_is_kept_apart() -> None:
    base = np.ones((6, 6), dtype="float32")
    base[0, 0] = np.nan  # no land use
    buildings = np.zeros((6, 6), dtype=bool)
    buildings[3, 3] = True
    designation = np.full((6, 6), 50, dtype="float32")
    cost = cs.combine(layers(base=base, buildings=buildings, designation=designation), M)
    assert cost[0, 0] == cs.NODATA
    assert cost[3, 3] == cs.BARRIER_VALUE
    assert cost[5, 5] == 50


def test_combine_closes_corner_contacts_of_barriers() -> None:
    buildings = np.zeros((6, 6), dtype=bool)
    buildings[2, 2] = buildings[3, 3] = True
    cost = cs.combine(layers(buildings=buildings), M)
    assert cost[2, 3] == cs.BARRIER_VALUE  # the upper right cell of the pair is closed
    assert not diagonal_only(cost <= 0)


def test_the_slope_raises_the_cost_but_never_blocks() -> None:
    height = np.tile(np.arange(6, dtype="float32") * 4, (6, 1))  # 4 m per 2 m cell: 200 %
    cost = cs.combine(layers(height=height), M)
    assert (cost == 2.0).all()


# ---------------------------------------------------------------- levels and complexity


def test_a_level_holds_the_mean_of_passable_cells_and_their_share() -> None:
    cost = np.ones((500, 500), dtype="float32")
    cost[:5, :5] = cs.BARRIER_VALUE  # the first 10 m cell is all barrier
    cost[:5, 5] = cs.BARRIER_VALUE  # the second loses one column
    cost[5:10, 5:10] = 3.0
    cost[-5:, -5:] = cs.NODATA
    mean, share = cs.level(cost, 2, 10)
    assert mean.shape == (100, 100)
    assert mean[0, 0] == cs.BARRIER_VALUE
    assert share[0, 0] == 0
    assert mean[0, 1] == 1
    assert share[0, 1] == pytest.approx(0.8)
    assert mean[1, 1] == 3
    assert share[1, 1] == 1
    assert mean[-1, -1] == cs.NODATA


def test_a_25_m_level_weighs_the_cut_cells_by_their_area() -> None:
    cost = np.ones((500, 500), dtype="float32")
    cost[:, 12] = 5.0  # metres 24 to 26: one metre of it lies in the first 25 m cell
    mean, share = cs.level(cost, 2, 25)
    assert mean.shape == (40, 40)
    assert mean[0, 0] == pytest.approx((24 * 1 + 1 * 5) / 25)
    assert mean[0, 1] == pytest.approx((24 * 1 + 1 * 5) / 25)
    assert mean[0, 2] == 1
    assert (share == 1).all()


def test_a_coarse_cell_with_one_passable_fine_cell_stays_open() -> None:
    cost = np.full((500, 500), cs.BARRIER_VALUE, dtype="float32")
    cost[2, 2] = 7.0
    mean, share = cs.level(cost, 2, 10)
    assert mean[0, 0] == 7
    assert share[0, 0] == pytest.approx(1 / 25)
    assert mean[0, 1] == cs.BARRIER_VALUE


def test_complexity_of_plain_half_blocked_crossed_and_mixed_blocks() -> None:
    cost = np.ones((100, 100), dtype="float32")  # 2 x 2 blocks of 100 m
    cost[:50, 50:][:, :25] = cs.BARRIER_VALUE  # block (0, 1): half barrier
    cost[50:, :50][::2] = 30.0  # block (1, 0): half the rows dear
    lines = np.ones((100, 100), dtype="float32")
    lines[75, 50:] = 20  # block (1, 1): a road across
    score = cs.complexity(cost, lines, 2, 100)
    assert score.shape == (4, 2, 2)
    assert score[:, 0, 0].tolist() == [0, 0, 0, 0]
    assert score[2, 0, 1] == pytest.approx(1.0)
    assert score[0, 0, 1] == pytest.approx(1.0)
    assert score[1, 1, 0] == pytest.approx(29 / 31)
    assert score[3, 1, 1] == 1.0


# ---------------------------------------------------------------- mosaics and reports


def test_a_mosaic_places_every_tile_at_its_offset() -> None:
    area = cs.Area("box", "x", 331_000, 5_621_000, 333_000, 5_622_000)
    root = ElementTree.fromstring(cs.vrt(area, M, "cost_10m", 10, 2, "Float32", cs.NODATA))
    assert (root.get("rasterXSize"), root.get("rasterYSize")) == ("200", "100")
    assert root.findtext("GeoTransform") == "331000, 10, 0, 5622000, 0, -10"
    bands = root.findall("VRTRasterBand")
    assert [b.get("band") for b in bands] == ["1", "2"]
    sources = bands[1].findall("SimpleSource")
    assert [s.findtext("SourceFilename") for s in sources] == [
        "../../E0331N5621/cost_10m.tif", "../../E0332N5621/cost_10m.tif",
    ]  # fmt: skip
    assert sources[1].find("DstRect").attrib == {  # type: ignore[union-attr]
        "xOff": "100", "yOff": "0", "xSize": "100", "ySize": "100",
    }  # fmt: skip
    assert "25832" in (root.findtext("SRS") or "")


def tile(key: str, built: bool, **stats: Any) -> cs.TileResult:
    figures = {
        "cells": 250_000, "nodata_share": 0.0, "barrier_share": 0.1, "passable_share": 0.9,
        "cost_min": 1.0, "cost_max": 30.0, "cost_mean": 2.0, "regions": 2,
        "complexity_mean": 0.2, "terrain_cover": 1.0, "seconds": 0.5,
    }  # fmt: skip
    figures.update(stats)
    return cs.TileResult(key, 0, 0, {}, figures, built)


def test_an_area_summary_weighs_tiles_and_times_per_km2() -> None:
    area = cs.Area("box", "x", 0, 0, 2000, 1000, "note")
    tiles = [
        tile("a", True),
        tile("b", False, barrier_share=0.3, passable_share=0.7, cost_min=0.8, regions=3),
    ]
    summary = cs.summarise(tiles, area, 4.0)
    assert summary["barrier_share"] == pytest.approx(0.2)
    assert summary["cost_min"] == 0.8
    assert summary["regions"] == 5
    assert summary["seconds_per_km2"] == 2.0
    assert summary["tile_seconds_per_km2"] == 0.5
    none = cs.summarise([tile("c", False, cost_min=None, cost_max=None)], area, 1.0)
    assert none["cost_min"] is None
    assert none["tile_seconds_per_km2"] is None


def test_reports_of_a_request_and_of_stored_areas() -> None:
    area = cs.Area("pair", "SEE1", 0, 0, 2000, 1000, "substation n1 at 1,500 m")
    tiles = [tile("a", True), tile("b", False)]
    result = cs.AreaResult(
        7, area, 3, cs.Path("/x"), 0.99, tiles, 2.0, 8, cs.summarise(tiles, area, 2.0)
    )
    lines = cs.format_report(result)
    assert lines[0] == "cost area 7: pair SEE1 (substation n1 at 1,500 m)"
    assert "2 tiles (1 built, 1 reused), 99.0% inside the states" in lines[1]
    assert "a tile alone 0.50 s" in lines[4]
    rows = [(7, "pair", "SEE1", "1.0.0", "f", 2, 1, 2.0, 8, 0.99, result.summary, None)]
    table = cs.format_rows(rows)
    assert table[1].split()[:4] == ["7", "pair:SEE1", "1.0.0", "2"]
    assert cs.format_rows([])[0].startswith("no cost surface yet")


def test_the_halo_is_large_enough_for_the_default_model() -> None:
    assert M.halo_cells >= 2
    small = dataclasses.replace(M, version="0.0.1")
    assert cs._shape_of(small) == (532, 532)  # 500 cells and 16 on every side
