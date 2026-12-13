# ADR-0032: Routes are searched with A* in a cost-band corridor

Status: accepted · Date: 2026-12-13

## Context
The cost surface (ADR-0031) gives, for every 2 m cell of an area, what one metre of cable route
costs there. The router turns it into the cheapest route from a wind unit to its substation. Four
demands shape it:

- **Exact and checkable.** A planner must be able to trust that the route is the cheapest on the
  surface, and a reviewer must be able to reproduce it with a standard GIS (benchmark R5: ArcGIS
  Spatial Analyst).
- **Any pair.** Pair areas are 30 km2 in the median, 120 km2 at the 95th percentile and up to
  about 2,000 km2 for one wind unit 36.6 km from its substation; at 2 m that is up to 500 million
  cells.
- **Measured, not assumed.** Whether 2 m cells are needed at all, and what a coarse-to-fine
  shortcut loses, is measured on the three benchmark sites (farmland, hilly forest, urban).
- **Repeatable.** The same request gives the same route, and every run is kept with its figures.

## Decision
1. **Engine.** Own A* over 8 neighbours with an indexed binary heap, compiled with Numba; Dijkstra
   is the same loop without the estimate. A step costs `d x (c_a + c_b) / 2 x cell size` (`d` 1
   or sqrt 2), the formula of Spatial Analyst Cost Distance. The estimate is the octile distance x
   cell size x the lowest cost in the grid, so it never overestimates. Sums in 64 bits. Ties are
   broken by cost, estimate, cell number. Cells that cannot be crossed or have no data are never
   entered. No routing library: pgRouting works on networks, not rasters, and scikit-image's
   MCP has no admissible estimate or corridor; the loop is about 150 lines and fully tested.
2. **Ends.** Start and goal snap to the nearest passable cell centre within 200 m; the distance is
   stored. No passable cell within 200 m: refused, with the reason.
3. **Hybrid corridor.** On a 25 m guide grid whose cell is the cheapest of its passable 2 m cells,
   the least cost from start and from goal is computed for every cell (two Dijkstra fields). The
   corridor is every guide cell whose sum is at most 1.2 x the best coarse cost, padded by 150 m;
   the 2 m A* searches only there, on the bounding box of the corridor. A corridor without a route
   doubles its band at most three times, then the whole grid is searched. This replaces the
   agreed buffer around one 25 m route (150 m, 500 m on complex ground), see Consequences.
4. **Test pairs.** Six per benchmark site by stored rule 1 (`core.route_pair`): up to three real
   wind units with their nearest strict substation inside the site, one per substation, then
   seeded random pairs 3 to 9 km apart.
5. **Study.** Every pair at 25, 10 and 2 m and hybrid with A*, and at 2 m with Dijkstra; every line
   is costed again on the 2 m surface; deviation from the 2 m route as mean distance, Hausdorff
   distance and share within 10 m. A hybrid more than 0.5 % dearer than the full 2 m route is run
   again with a doubled band, at most three times. 1 m reference on the farmland site (model
   1.901.0, the same factors at 1 m). Sensitivity: forest, residential and motorway factors x0.5
   and x2 on the hilly forest site (models 1.900.1 to 1.900.6).
6. **Benchmark R5.** `benchmark-export` writes the 2 m surface as a GeoTIFF (cells that cannot be
   crossed as NoData) and the snapped ends; an adapter run with the Python of ArcGIS Pro (`-s`,
   so packages of a Windows-user Python stay out) runs Cost Distance + Cost Path As Polyline and
   Distance Accumulation + Optimal Path As Line; `benchmark-import` stores those routes as runs
   (methods `sa_cost_distance`, `sa_distance_accumulation`) and compares. Cost Distance must agree
   within 0.1 %.
7. **Storage.** `core.route_pair` and `core.route_run` are append-only (the application role
   cannot update or delete; triggers refuse the owner too). A run keeps its build, request, pair,
   resolution, method, variant, snapped ends, cost, cost on 2 m, blocked cells, length, explored
   and allowed cells, corridor parameters, seconds and line. Every request also writes a
   read-only GeoPackage of its routes.

## Consequences
- **Exact and checked twice.** A* and Dijkstra agree on every pair; Spatial Analyst Cost Distance
  agrees with the engine on all 18 benchmark pairs (largest difference 0.00005 %, tolerance
  0.1 %); the engine is 6 to 60 times faster on these sites.
  The Numba loop is also run as plain Python in the tests and must give the same cells.
- **Grid bias is known, not removed.** Distance Accumulation finds routes 0.9 to 4.1 % cheaper
  than any 8-direction route. Costs are comparable with Cost Distance, not with Distance
  Accumulation; an any-angle search (Theta*) is future work.
- **2 m is the resolution.** 25 and 10 m routes were on average 79 to 3,215 % dearer on the 2 m
  surface; 1 m routes on the farmland site differed from 2 m routes by -0.34 to +0.16 % in cost
  and 1 to 8 m in place.
- **Change to the agreed E5.** The buffer around one 25 m route (150 m, 500 m on complex ground)
  was replaced after the study: it was up to 22 % dearer than the full 2 m search (29.6 % on the
  Lichtenau pair). The cost band found the full 2 m cost on all 18 test pairs and both real pairs.
  The 100 m complexity score is no longer used by the router (it stays in the surface). The band
  is a measured choice, not a proof: the study keeps checking it, and v0.32.0 checks it again on
  a third state and on random squares.
- **The hybrid buys memory, not speed, on benchmark sites.** It searches 20 to 39 % of a site and
  takes 0.4 to 0.9 of the time of the full 2 m search; on a 100 km2 site both take seconds. Its
  use is pair areas far above the median of 30 km2.
- **Every run is kept.** Route runs and test pairs cannot be changed or deleted; the study, the
  benchmark and the sensitivity check are queries over them, and every request leaves a
  GeoPackage that opens in QGIS beside the surface.
- **Sensitivity.** The forest factor decides routes in the hilly forest (x0.5 or x2 moved two of
  six routes by up to 2.3 km, cost up to 43 %); residential (Hamburg, up to 3.5 %, 13 m) and
  motorway (no route touched) matter far less on these sites.
- **Unpacked terrain is kept.** Copying the 1.5 GB Hamburg terrain zip into a new temporary folder
  for every run, and for every worker of a build, filled the disk of the development machine
  (the WSL disk image grows with every write and never shrinks). Route and cost commands now keep
  unpacked terrain under `data/<env>/scratch/tiles`, reuse it when it still matches the
  catalogue, and write it under a temporary name first.
