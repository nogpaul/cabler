"""Least-cost routes over the cost surface: A* on a grid of cells (decision E1 of v0.27.0).

A route steps from a cell to one of its 8 neighbours. A step from a to b costs
d(a, b) x (c_a + c_b) / 2 x cell size, with d = 1 straight and sqrt(2) diagonal: the formula of
Spatial Analyst's Cost Distance, so one metre across farmland (cost 1) costs 1. A cell with a
cost of 0 or less (barrier -1, no data -9999) is never entered.

A* explores cells in the order of cost so far plus an estimate of the cost still to come: the
octile distance (the shortest 8-direction path on an empty grid) x the cell size x the lowest cost
of the grid. No route can be cheaper, so the estimate never overestimates and the route found is
the cheapest one. Ties are broken by the estimate and then by the cell number, so a run is the
same every time. With the estimate switched off the same code is Dijkstra's algorithm.

The search runs in machine code compiled by Numba; the heap is an indexed binary heap with a
decrease-key step, so memory grows with the grid (about 33 bytes a cell), not with the number
of steps tried.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from numba import njit
from numpy.typing import NDArray

SQRT2 = math.sqrt(2.0)
# row and column offsets of the 8 neighbours: straight ones first, then the diagonals
D_ROW = np.array([-1, 0, 1, 0, -1, -1, 1, 1], dtype=np.int64)
D_COL = np.array([0, 1, 0, -1, -1, 1, 1, -1], dtype=np.int64)
D_LEN = np.array([1.0, 1.0, 1.0, 1.0, SQRT2, SQRT2, SQRT2, SQRT2])

Grid = NDArray[np.float32]


@dataclass(frozen=True)
class Search:
    """The outcome of one search on one grid."""

    cells: NDArray[np.int64]  # (n, 2) row and column of every cell of the route, start first
    cost: float  # accumulated cost at the goal (inf when unreachable)
    explored: int  # cells taken from the heap
    reachable: bool


@njit(cache=True)
def _less(f: NDArray[np.float64], h: NDArray[np.float64], a: int, b: int) -> bool:
    """Heap order: lower f, then lower estimate (nearer the goal), then lower cell number."""
    if f[a] != f[b]:
        return bool(f[a] < f[b])
    if h[a] != h[b]:
        return bool(h[a] < h[b])
    return a < b


@njit(cache=True)
def _up(heap, pos, f, h, i):  # type: ignore[no-untyped-def]
    node = heap[i]
    while i > 0:
        parent = (i - 1) // 2
        other = heap[parent]
        if not _less(f, h, node, other):
            break
        heap[i] = other
        pos[other] = i
        i = parent
    heap[i] = node
    pos[node] = i


@njit(cache=True)
def _down(heap, pos, f, h, i, size):  # type: ignore[no-untyped-def]
    node = heap[i]
    while True:
        child = 2 * i + 1
        if child >= size:
            break
        if child + 1 < size and _less(f, h, heap[child + 1], heap[child]):
            child += 1
        other = heap[child]
        if not _less(f, h, other, node):
            break
        heap[i] = other
        pos[other] = i
        i = child
    heap[i] = node
    pos[node] = i


@njit(cache=True)
def _search(  # type: ignore[no-untyped-def]
    cost, allowed, start, goal, cell_m, weight, d_row, d_col, d_len
):
    """A* (weight > 0) or Dijkstra (weight 0) from start to goal (flat cell numbers)."""
    rows, cols = cost.shape
    n = rows * cols
    g = np.full(n, np.inf)
    f = np.full(n, np.inf)
    h = np.zeros(n)
    parent = np.full(n, -1, dtype=np.int32)
    pos = np.full(n, -1, dtype=np.int32)  # place in the heap; -2 once settled
    heap = np.empty(n, dtype=np.int32)
    goal_r, goal_c = goal // cols, goal % cols
    size = 0
    explored = 0

    g[start] = 0.0
    dr, dc = abs(start // cols - goal_r), abs(start % cols - goal_c)
    h[start] = weight * (max(dr, dc) + (SQRT2 - 1.0) * min(dr, dc))
    f[start] = h[start]
    heap[0] = start
    pos[start] = 0
    size = 1
    while size > 0:
        node = heap[0]
        size -= 1
        pos[node] = -2
        if size > 0:
            heap[0] = heap[size]
            pos[heap[0]] = 0
            _down(heap, pos, f, h, 0, size)
        explored += 1
        if node == goal:
            break
        r, c = node // cols, node % cols
        here = np.float64(cost[r, c])  # 64-bit sums (drawback 8)
        for k in range(8):
            rr, cc = r + d_row[k], c + d_col[k]
            if rr < 0 or rr >= rows or cc < 0 or cc >= cols:
                continue
            there = np.float64(cost[rr, cc])
            if there <= 0.0 or not allowed[rr, cc]:
                continue
            nxt = rr * cols + cc
            if pos[nxt] == -2:
                continue
            step = d_len[k] * (here + there) * 0.5 * cell_m
            new = g[node] + step
            if new < g[nxt]:
                g[nxt] = new
                parent[nxt] = node
                if pos[nxt] == -1:
                    dr, dc = abs(rr - goal_r), abs(cc - goal_c)
                    h[nxt] = weight * (max(dr, dc) + (SQRT2 - 1.0) * min(dr, dc))
                    f[nxt] = new + h[nxt]
                    heap[size] = nxt
                    pos[nxt] = size
                    size += 1
                    _up(heap, pos, f, h, size - 1)
                else:
                    f[nxt] = new + h[nxt]
                    _up(heap, pos, f, h, pos[nxt])
    return g, parent, explored


def distance_field(
    cost: Grid, start: tuple[int, int], cell_m: float, *, allowed: NDArray[np.bool_] | None = None
) -> NDArray[np.float64]:
    """The least cost from start to every cell (Dijkstra without a goal); inf where unreachable."""
    rows, cols = cost.shape
    r, c = start
    if not (0 <= r < rows and 0 <= c < cols) or cost[r, c] <= 0:
        msg = f"start {start} is outside the grid or cannot be crossed"
        raise ValueError(msg)
    mask = np.ones(cost.shape, dtype=np.bool_) if allowed is None else allowed
    g, _, _ = _search(cost, mask, r * cols + c, -1, float(cell_m), 0.0, D_ROW, D_COL, D_LEN)
    return np.asarray(g).reshape(rows, cols)


def search(
    cost: Grid,
    start: tuple[int, int],
    goal: tuple[int, int],
    cell_m: float,
    *,
    allowed: NDArray[np.bool_] | None = None,
    estimate: bool = True,
) -> Search:
    """The cheapest route from start to goal (row, column); only cells in `allowed` are entered.

    With estimate=False the search is Dijkstra's algorithm: the same route cost, more cells.
    """
    grid = np.ascontiguousarray(cost, dtype=np.float32)
    rows, cols = grid.shape
    for name, (r, c) in (("start", start), ("goal", goal)):
        if not (0 <= r < rows and 0 <= c < cols):
            msg = f"the {name} cell {(r, c)} lies outside the grid of {rows} x {cols}"
            raise ValueError(msg)
        if grid[r, c] <= 0:
            msg = f"the {name} cell {(r, c)} cannot be crossed (cost {grid[r, c]:g})"
            raise ValueError(msg)
    mask = np.ones(grid.shape, dtype=np.bool_) if allowed is None else allowed
    if mask.shape != grid.shape:
        raise ValueError("the allowed cells do not have the shape of the grid")
    passable = grid[grid > 0]
    weight = float(passable.min()) * cell_m if estimate else 0.0
    s, t = start[0] * cols + start[1], goal[0] * cols + goal[1]
    g, parent, explored = _search(
        grid, np.ascontiguousarray(mask), s, t, float(cell_m), weight, D_ROW, D_COL, D_LEN
    )
    total = g[t]
    if not math.isfinite(total):
        return Search(np.empty((0, 2), dtype=np.int64), math.inf, int(explored), False)
    path = [t]
    while path[-1] != s:
        path.append(int(parent[path[-1]]))
    flat = np.array(path[::-1], dtype=np.int64)
    cells = np.stack([flat // cols, flat % cols], axis=1)
    return Search(cells, float(total), int(explored), True)


def route_cost(cost: Grid, cells: NDArray[np.int64], cell_m: float) -> float:
    """The cost of a route given as cells, summed again step by step (the check of a search).

    Refuses a route that enters a barrier or jumps by more than one cell.
    """
    if len(cells) == 0:
        return math.inf
    values = cost[cells[:, 0], cells[:, 1]].astype(np.float64)
    if (values <= 0).any():
        raise ValueError("the route enters a cell that cannot be crossed")
    steps = np.abs(np.diff(cells, axis=0))
    if (steps > 1).any() or (steps.sum(axis=1) == 0).any():
        raise ValueError("the route is broken: a step is not to a neighbouring cell")
    length = np.where(steps.sum(axis=1) == 2, SQRT2, 1.0)
    return float((length * (values[:-1] + values[1:]) * 0.5).sum() * cell_m)
