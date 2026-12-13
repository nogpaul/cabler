# Routing

The least-cost cable route between a wind unit and a substation over the cost surface
(docs/cost-surface.md). The decisions behind it are in ADR-0032; docs/method-notes.md section 7
explains them in plain language.

## Route one wind unit

```bash
make route UNIT=SEE900860141953                  # hybrid route to the nearest strict substation
make route UNIT=SEE900860141953 RES=25,10,2,hybrid   # every resolution, for comparison
make route-study SITE=nrw_farmland               # the resolution study of a benchmark site
```

`route` builds (or reuses) the cost area of the pair, snaps both ends, searches, stores every run
in `core.route_run` and writes the routes to
`data/<env>/routes/<area>/routes_<first run>-<last run>.gpkg` (read-only; open it in QGIS next to
the `cost_2m.vrt` of the area).

## How a route is found

1. **Ends.** The wind unit and the substation point are snapped to the nearest passable cell
   centre within 200 m (a substation point often lies on its building). The distance is stored
   (`start_snap_m`, `goal_snap_m`). No passable cell within 200 m: the request is refused with the
   message that the point is enclosed by barriers.
2. **Search.** A* over the 8 neighbours of a cell. A step costs its length times the mean of the
   two cell costs: `d x (c_a + c_b) / 2 x cell size`, with `d = 1` straight and `sqrt 2`
   diagonal, the formula of ArcGIS Cost Distance. Sums are kept in 64 bits. The estimate is the
   octile distance times the cell size times the lowest cost of the grid, so it never
   overestimates and the route found is a least-cost route. Equal candidates are taken by cost,
   then estimate, then cell number, so a run repeats exactly. Cells that cannot be crossed and
   cells without data are never entered. The search loop is compiled with Numba.
3. **Dijkstra.** The same search without the estimate. Both are run in the study; their costs
   must be equal (tests: 40 random grids and the study pairs), the explored cells show what the
   estimate saves.
4. **Hybrid (the default).** A corridor is found on a 25 m guide grid; the 2 m search runs
   inside it only:
   - a guide cell takes the cheapest of its passable 2 m cells, so a narrow track through a
     forest is not averaged away;
   - on the guide, the least cost from the start and from the goal is computed for every cell;
     a cell is in the corridor when the two add up to at most 1.2 x the best coarse route (a
     cost band: every coarse route at most 20 % dearer than the best one), padded by 150 m.
     This is the sum ArcGIS Corridor computes; it keeps parallel alternatives that a buffer
     around one coarse route loses;
   - a band without a route is doubled, at most three times, then the whole grid is searched.
   Every hybrid run records its guide, band, padding, widenings and the coarse cost in
   `corridor`.
5. **Costed again.** A route searched at 25 or 10 m is costed again along its line on the 2 m
   surface (`cost_2m`, cells that cannot be crossed counted in `blocked_2m` at the cap of 1000),
   so every resolution is compared on the same surface.

## The study

`make route-study SITE=<profile>` chooses the test pairs of a site once (rule 1, stored in
`core.route_pair`): up to three real wind units with their nearest strict substation inside the
site, one per substation, then seeded random pairs 3 to 9 km apart until there are six. For every
pair it runs A* at 25, 10 and 2 m, the hybrid (minimum guide and, for comparison, 10th percentile
guide) and Dijkstra at 2 m. Where the hybrid is more than 0.5 % dearer than the full 2 m route,
it is run again with a band twice as wide, at most three times (`variant` `band=0.4` and so on).
Every run is compared with the 2 m A* route of its pair: cost difference on the 2 m surface, mean
and largest distance (Hausdorff) between the lines, and the share of the route within 10 m of it.

```bash
make route-study SITE=nrw_hilly_forest SENSITIVITY=1   # forest, residential, motorway x0.5 and x2
```

The sensitivity check builds the site under six variant models (versions 1.900.1 to 1.900.6, one
factor changed each), searches the full 2 m route of every pair under each, and reports how much
the route moves and how much dearer it is under the base weights.

```bash
make route-study SITE=nrw_farmland FINE=1    # the 1 m reference (cost model 1.901.0, 1 m cells)
```

## Benchmark R5: ArcGIS Spatial Analyst

```bash
make benchmark-export SITE=nrw_farmland      # writes data/<env>/benchmark/<site>/<build>/
```

The folder holds `cost_2m.tif` (cells that cannot be crossed are NoData), `pairs.csv` (the snapped
end cells of the test pairs) and `manifest.json` (build and checksums). The command prints the
line to run on Windows with the Python of ArcGIS Pro (Spatial Analyst licence needed):

```powershell
& "C:\Program Files\ArcGIS\Pro\bin\Python\scripts\propy.bat" -s adapters\arcgis\sa_benchmark.py <folder>
```

`-s` keeps packages of a Python installed for the Windows user out of the ArcGIS environment.
The adapter runs Cost Distance + Cost Path As Polyline (same formula as the engine) and Distance
Accumulation + Optimal Path As Line (not bound to 8 directions) for every pair and writes
`sa_results.csv` and `sa_vertices.csv`. Then:

```bash
make benchmark-import SITE=nrw_farmland      # stores the tool routes as runs and compares
```

The import refuses a folder whose surface or pairs changed since the export. Cost Distance must
agree with the engine within 0.1 %.

## What comes out

| Where | What |
|---|---|
| `core.route_pair` | the test pairs of every site and rule (append-only) |
| `core.route_run` | every run: build, request, pair, resolution, method, variant, snapped ends and snap distances, cost, cost on 2 m, blocked cells, length, explored and allowed cells, corridor parameters, seconds, line (append-only) |
| `data/<env>/routes/<area>/*.gpkg` | the routes of one request, read-only, for QGIS |
| `data/<env>/benchmark/<site>/<build>/` | the Spatial Analyst exchange folder |

## Measured (sandbox, 2026-12-13, cost model 1.0.0, 6 test pairs per site)

| | Farmland | Hilly forest | Hamburg |
|---|---|---|---|
| 25 m route, dearer on 2 m (mean / max) | 79 / 372 % | 336 / 609 % | 3,215 / 5,385 % |
| 10 m route, dearer on 2 m (mean / max) | 105 / 389 % | 227 / 343 % | 1,560 / 2,984 % |
| Hybrid, dearer than full 2 m | 0.00 % | 0.00 % | 0.00 % |
| Hybrid: share of the site searched | 24 % | 39 % | 20 % |
| Full 2 m A*: seconds (mean) | 2.4 | 7.6 | 4.7 |
| Hybrid: seconds (mean) | 2.2 | 5.1 | 2.0 |
| Dijkstra: cells explored / A* | 3.6 x | 1.1 x | 1.5 x |
| Spatial Analyst Cost Distance vs engine | 0.000 % | 0.000 % | 0.000 % |
| Spatial Analyst Cost Distance: seconds | 29 - 61 | 71 - 106 | 74 - 89 |
| Distance Accumulation vs engine | -1.2 to -4.0 % | -0.9 to -3.0 % | -2.8 to -4.1 % |

Real pairs: Lichtenau (NRW, 7.9 km) costs 12,446.1 at 2 m and in the hybrid (the first buffer
corridor gave 16,129.4, 29.6 % more); Ochsenwerder (Hamburg, 3.9 km) 10,646.4 in both. 1 m on the
farmland site: -0.34 to +0.16 % against 2 m, lines 1 to 8 m apart on average, about 3 GB of memory
and 7 to 14 s per route. Sensitivity: see docs/method-notes.md section 7.
