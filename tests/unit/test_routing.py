"""The routing engine: hand-made cases with known answers and random grids against a plain Dijkstra.

The plain Dijkstra below is written separately on purpose, in ordinary Python with heapq, so a
mistake in the engine is not repeated in its check (differential testing).
"""

from __future__ import annotations

import heapq
import math

import numpy as np
import pytest

from cabler import routing
from cabler.routing import SQRT2, route_cost, search

STEPS = [(-1, 0, 1.0), (0, 1, 1.0), (1, 0, 1.0), (0, -1, 1.0)] + [
    (dr, dc, SQRT2) for dr in (-1, 1) for dc in (-1, 1)
]


def plain_dijkstra(cost: np.ndarray, start: tuple[int, int], goal: tuple[int, int]) -> float:
    rows, cols = cost.shape
    best = {start: 0.0}
    queue = [(0.0, start)]
    done: set[tuple[int, int]] = set()
    while queue:
        g, (r, c) = heapq.heappop(queue)
        if (r, c) in done:
            continue
        if (r, c) == goal:
            return g
        done.add((r, c))
        for dr, dc, length in STEPS:
            rr, cc = r + dr, c + dc
            if 0 <= rr < rows and 0 <= cc < cols and cost[rr, cc] > 0:
                new = g + length * (float(cost[r, c]) + float(cost[rr, cc])) / 2
                if new < best.get((rr, cc), math.inf):
                    best[(rr, cc)] = new
                    heapq.heappush(queue, (new, (rr, cc)))
    return math.inf


def test_a_straight_route_on_a_uniform_grid_costs_its_length() -> None:
    cost = np.ones((5, 9), dtype=np.float32)
    result = search(cost, (2, 0), (2, 8), cell_m=2.0)
    assert result.cost == pytest.approx(16.0)  # 8 steps of 2 m on farmland
    assert [tuple(cell) for cell in result.cells] == [(2, c) for c in range(9)]


def test_a_diagonal_route_takes_diagonal_steps() -> None:
    cost = np.ones((6, 6), dtype=np.float32)
    result = search(cost, (0, 0), (5, 5), cell_m=1.0)
    assert result.cost == pytest.approx(5 * SQRT2)
    assert len(result.cells) == 6


def test_a_wall_is_passed_through_its_one_gap() -> None:
    cost = np.ones((7, 7), dtype=np.float32)
    cost[:, 3] = -1  # a wall of barriers
    cost[6, 3] = 1  # with one gap at the bottom
    result = search(cost, (0, 0), (0, 6), cell_m=1.0)
    assert result.reachable
    assert (6, 3) in [tuple(cell) for cell in result.cells]
    assert result.cost == pytest.approx(plain_dijkstra(cost, (0, 0), (0, 6)))


def test_a_closed_diagonal_wall_cannot_be_slipped_through() -> None:
    cost = np.ones((4, 4), dtype=np.float32)
    for r, c in [(0, 0), (1, 1), (2, 2), (3, 3), (0, 1), (1, 2), (2, 3)]:  # closed staircase
        cost[r, c] = -1
    result = search(cost, (3, 0), (0, 3), cell_m=1.0)
    assert not result.reachable
    assert result.cost == math.inf
    assert len(result.cells) == 0


def test_cheap_ground_is_preferred_to_the_straight_line() -> None:
    cost = np.full((5, 11), 8.0, dtype=np.float32)  # forest
    cost[0, :] = 0.8  # a farm track along the top
    result = search(cost, (2, 0), (2, 10), cell_m=1.0)
    assert result.cost < 8.0 * 10  # cheaper than straight through the forest
    assert any(cell[0] == 0 for cell in result.cells)


def test_a_prefer_area_below_1_keeps_the_route_optimal() -> None:
    # drawback 1: the estimate uses the lowest cost present, so it never overestimates
    cost = np.ones((9, 9), dtype=np.float32)
    cost[4, :] = 0.5
    result = search(cost, (0, 0), (8, 8), cell_m=1.0)
    assert result.cost == pytest.approx(plain_dijkstra(cost, (0, 0), (8, 8)))


def test_only_the_allowed_cells_are_entered() -> None:
    cost = np.ones((5, 5), dtype=np.float32)
    allowed = np.zeros((5, 5), dtype=bool)
    allowed[0, :] = allowed[:, 4] = True
    result = search(cost, (0, 0), (4, 4), cell_m=1.0, allowed=allowed)
    assert all(allowed[r, c] for r, c in result.cells)
    assert result.cost == pytest.approx(3 + SQRT2 + 3)  # along the edge, one corner cut


@pytest.mark.parametrize(
    ("start", "message"), [((0, 9), "outside the grid"), ((1, 1), "cannot be crossed")]
)
def test_a_start_outside_the_grid_or_in_a_barrier_is_refused(
    start: tuple[int, int], message: str
) -> None:
    cost = np.ones((3, 3), dtype=np.float32)
    cost[1, 1] = -1
    with pytest.raises(ValueError, match=message):
        search(cost, start, (2, 2), cell_m=1.0)


def test_a_run_is_the_same_every_time() -> None:
    cost = np.ones((30, 30), dtype=np.float32)  # many equally cheap routes (drawback 4)
    first = search(cost, (0, 0), (29, 17), cell_m=2.0)
    for _ in range(3):
        again = search(cost, (0, 0), (29, 17), cell_m=2.0)
        assert np.array_equal(again.cells, first.cells)
        assert again.cost == first.cost


def test_route_cost_refuses_a_broken_route_or_one_through_a_barrier() -> None:
    cost = np.ones((3, 3), dtype=np.float32)
    with pytest.raises(ValueError, match="broken"):
        route_cost(cost, np.array([[0, 0], [2, 2]]), 1.0)
    cost[1, 1] = -1
    with pytest.raises(ValueError, match="cannot be crossed"):
        route_cost(cost, np.array([[0, 0], [1, 1], [2, 2]]), 1.0)


@pytest.mark.parametrize("seed", range(40))
def test_random_grids_agree_with_a_plain_dijkstra(seed: int) -> None:
    rng = np.random.default_rng(seed)
    rows, cols = rng.integers(5, 40, size=2)
    cost = rng.choice([0.8, 1, 3, 8, 30], size=(rows, cols)).astype(np.float32)
    cost[rng.random((rows, cols)) < 0.25] = -1  # a quarter barriers
    cost[rng.random((rows, cols)) < 0.05] = -9999  # some no data
    passable = np.argwhere(cost > 0)
    start, goal = (tuple(int(v) for v in passable[i]) for i in rng.choice(len(passable), 2))
    expected = plain_dijkstra(cost, start, goal)

    astar = search(cost, start, goal, cell_m=1.0)
    dijkstra = search(cost, start, goal, cell_m=1.0, estimate=False)
    if math.isinf(expected):
        assert not astar.reachable
        assert not dijkstra.reachable
        return
    assert astar.cost == pytest.approx(expected, rel=1e-9)
    assert dijkstra.cost == pytest.approx(expected, rel=1e-9)
    assert route_cost(cost, astar.cells, 1.0) == pytest.approx(astar.cost, rel=1e-9)
    assert tuple(astar.cells[0]) == start
    assert tuple(astar.cells[-1]) == goal
    assert astar.explored <= dijkstra.explored


def test_the_compiled_search_equals_its_plain_python_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Numba loop is run as plain Python too: same cost, same route, same cells explored.

    This also lets coverage see the loop, which it cannot follow once compiled.
    """
    for name in ("_less", "_up", "_down"):
        monkeypatch.setattr(routing, name, getattr(routing, name).py_func)
    plain = routing._search.py_func
    rng = np.random.default_rng(11)
    for _ in range(5):
        cost = rng.uniform(0.5, 9.0, (25, 30)).astype(np.float32)
        cost[rng.random((25, 30)) < 0.2] = -1
        cost[0, 0] = cost[24, 29] = 1.0
        allowed = np.ones(cost.shape, dtype=np.bool_)
        for weight in (0.0, 0.5 * 2.0):
            args = (cost, allowed, 0, 24 * 30 + 29, 2.0, weight, routing.D_ROW, routing.D_COL,
                    routing.D_LEN)  # fmt: skip
            g_plain, parent_plain, explored_plain = plain(*args)
            g_fast, parent_fast, explored_fast = routing._search(*args)
            assert np.array_equal(g_plain, g_fast)
            assert np.array_equal(parent_plain, parent_fast)
            assert explored_plain == explored_fast
