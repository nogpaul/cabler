# Method notes: cost surface and routing

Plain-language record of the method decisions behind the cost surface (v0.26.0) and the routing
(v0.27.0), with the technical terms they correspond to. The binding decisions are in the ADRs;
this page explains them and keeps the reasoning in one place.

Status: proposed on 2026-12-09, agreed on 2026-12-12; built in v0.26.0 (ADR-0031, docs/cost-surface.md).

## 1. Two separate ideas: cell size and cost value

Every cell of the grid has both.

| | Cell size (resolution) | Cost value |
|---|---|---|
| What it says | How large the cell is on the ground | How expensive it is to lay a cable through it |
| Examples | 2 m, 10 m, 25 m | farmland 1, forest 10, residential 30, building = barrier |
| A small number means | finer detail | cheaper ground |

The land is known exactly (cadastre, buildings, water law, protected areas, OSM lines). The cell
size decides how sharply that knowledge is copied onto the grid: at 25 m a narrow gap between two
houses disappears, at 2 m it remains. The cost value is the price of each cell. The routing finds
the path whose prices add up to the least.

The values are costs, not suitability: higher always means worse, as in ArcGIS Spatial Analyst
(Cost Distance, Optimal Path). Farmland is the reference (1) because it is the easiest ground to dig
and real underground cables mostly run through it. Settlements are expensive because of other
utilities in the ground, paving, traffic, many owners and permits; protected areas and drinking
water zones are expensive because digging there is legally restricted. A factor of 30 means one
metre through a village costs as much as 30 metres of field, so a detour shorter than that is
taken. The order of the classes is standard; the exact sizes are assumptions tested by the
uncertainty analysis (R3).

## 2. Cost-surface decisions (v0.26.0)

| # | Decision | Reason |
|---|---|---|
| D1 | Every input gets a spatial resistance class (Raumwiderstandsklasse, as in German grid planning); each class has a relative factor per metre, farmland = 1; the factors live in a versioned, append-only cost model | Follows recognised planning practice instead of invented numbers; a model never changes silently |
| D2 | Barrier wins; otherwise cost = land-use base x the largest protection or water-law factor x slope factor x own-constraint factor, capped at 1000 | Designations overlap (a nature reserve is often also FFH and LSG); a product would count the same land several times |
| D3 | Any area is snapped to the official 1 km grid; tiles are built once per cost model and data version, cached with a checksum; 2 m up to about 400 km2, larger areas 10/25 m only; areas outside the state data are refused | Bounded memory, reuse between areas, byte-identical rebuilds, no guessed data |
| D4 | Slope raises the cost but never blocks | Road embankments and ditch banks are steeper than 35 degrees over a few metres; a slope barrier would block nearly every crossing |
| D5 | Lines and barriers are drawn 4-connected | A route that may step diagonally slips through a line one cell wide without paying for it |
| D6 | 10 m and 25 m cells hold the mean cost of their passable 2 m cells and the passable share; a coarse cell is a barrier only when all its fine cells are; a complexity score per 100 m block (cost variation, barriers, crossings) | Narrow gaps stay open at coarse levels; the score marks where fine cells matter |
| D7 | Every tile records its lowest and highest cost and its passable regions | A safe estimate for A* and a fast reachability check (section 5) |

Crossings of roads, railways and rivers are cost bands in v0.26.0; a cost paid once per crossing
(drilling, culverts) is part of the cable cost model R1 (v0.28.0).

Two refinements came out of the build (ADR-0031):

- **A line multiplies, it does not join the maximum.** The maximum in D2 is for designations, which
  overlap (one field can be a nature reserve, FFH area and landscape area at once). A road or a
  railway is a different thing, a crossing, so its factor multiplies: a motorway through a reserve
  costs more than the reserve alone.
- **A waterway line adds nothing on water.** On the first quick-look of Hamburg the centre line of
  the Alster doubled the cost of the river surface that the cadastre already holds (10 x 10 = 100).
  A stream across a field still counts.

## 3. Terms

| Idea | Technical term |
|---|---|
| Cell size | spatial resolution, grain |
| Copying outlines onto the grid | rasterisation, discretisation |
| A gap vanishing in large cells | aliasing, loss of detail |
| Results change with cell size or grid | modifiable areal unit problem (MAUP), scale effect |
| The same map at 2, 10 and 25 m | multi-resolution (image) pyramid |
| A coarse cell made from fine ones | aggregation, downsampling |
| The grid of cost values | cost, friction or resistance surface (Raumwiderstand), impedance |
| Combining layers | multi-criteria decision analysis (MCDA): weighted linear combination vs maximum operator |
| The whole method | least-cost path analysis (LCPA), accumulated cost / cost distance |
| The maths underneath | shortest path on a weighted graph: cells are nodes, steps are edges with weights |
| Straight or diagonal steps | 4- or 8-connectivity (von Neumann or Moore neighbourhood) |
| Diagonal slip through a thin line | 4/8 connectivity duality of digital topology; corner cutting, leakage |
| Coarse first, then fine | hierarchical path planning (HPA*), corridor refinement |
| Fine cells only where needed | adaptive refinement, related to adaptive mesh refinement (AMR) |
| What the complexity score measures | spatial heterogeneity, local variance |

The route P minimises the sum over its steps (a to b) of d(a,b) x (c_a + c_b) / 2, where c is the
cost value of a cell and d the step length (1 cell straight, square root of 2 diagonal), the same
formula Spatial Analyst uses.

In one sentence: a multi-resolution resistance surface for hierarchical least-cost path analysis,
with adaptive refinement driven by local heterogeneity.

## 4. Choice of the routing algorithm (v0.27.0)

| Family | Examples | Use here |
|---|---|---|
| Exact graph search (classical AI: informed or heuristic search) | Dijkstra, A* (Hart, Nilsson and Raphael, 1968), HPA*, Theta* (any angle), D* Lite (re-planning) | A* with an admissible estimate: exact, fast, comparable with Spatial Analyst |
| Metaheuristics | ant colony optimisation, genetic algorithms, simulated annealing | Not for a single route: slower and no guarantee of the optimum; possibly for networks of many turbines |
| Machine learning | learned heuristics (neural A*), reinforcement learning, learning cost weights from real routes (inverse optimisation) | Not used. Learning the weights needs many real underground cable routes, which are not open data; named as future work |

A* explores cells in the order of cost so far plus an estimate of the remaining cost. The estimate
is the straight-line distance to the goal x the lowest cost in the grid; it never overestimates
(admissible), so the route found is the cheapest one.

## 5. Known drawbacks of A* and how each is checked

| # | Drawback | Check |
|---|---|---|
| 1 | An estimate that overestimates returns a route that is not the cheapest | The estimate uses the lowest cost present in the grid at run time (D7); a test with a 0.5 prefer area asserts optimality |
| 2 | A weak estimate explores almost as much as Dijkstra | Every run logs cells explored, time and memory; efficiency = A* cells / Dijkstra cells |
| 3 | Memory at 2 m over long distances | Coarse-to-fine corridor; peak memory measured against a limit |
| 4 | Many equally cheap routes (ties) | Fixed tie-breaking, identical reruns; compare costs first, geometry second |
| 5 | Grid bias: 8 directions make routes up to 8% longer (metrication error) | Length on a uniform grid vs the straight line; Theta* or 16 directions if needed |
| 6 | No route exists (a terminal inside a building, or enclosed by barriers) | Reachability check from the passable regions (D7); terminals snap to the nearest passable cell, distance recorded; clear "unreachable" result |
| 7 | The coarse corridor misses the best route | Full 2 m search without a corridor on the benchmark sites; the difference is the hybrid gap |
| 8 | Rounding in long sums | 64-bit sums, a stated tolerance |

Testing method: an independent Dijkstra and Spatial Analyst as oracles (differential testing);
property-based tests on random small grids (A* cost = Dijkstra cost, no barrier entered, the route
is unbroken, its recomputed cost equals the reported one); hand-made cases with known answers
(uniform grid, wall with one gap, diagonal wall, unreachable goal, terminal inside a building);
measurements stored with every run.

## 6. What the first surfaces showed (v0.26.0)

- **Speed.** A 100 km2 benchmark site at 2 m (25 million cells) takes 7 to 26 s with 8 processes;
  Hamburg is slowest because it has the most buildings (19.8 % of its cells cannot be crossed).
- **Any area works.** Two wind units that are not benchmark sites (Lichtenau in NRW, Ochsenwerder
  in Hamburg) were built with their nearest strict substation in 8 and 13 s.
- **Repeatable.** A tile deleted and built again came out byte for byte the same.
- **Sizes.** Half of all wind units need at most 30 km2 to reach their nearest strict substation,
  95 % at most 120 km2; one needs 1,974 km2 (36.6 km), more than the 400 km2 built at 2 m.
- **A tool fault found by a test.** The geometry library of the database (GEOS 3.9.0) loses a
  line that runs exactly east-west or north-south when it lies wholly inside the box it is cut
  by. A test motorway drawn exactly east-west inside one tile vanished; the surface clips with a
  different function, and since v0.27.0 the site packages do too. This is why the
  test worlds are built by hand with exact values in every kind of place.

## 7. Routing (v0.27.0)

Decisions E1 to E8 were agreed on 2026-12-13; ADR-0032 records them, docs/routing.md shows how to
run them. What the measurements on the three benchmark sites (6 test pairs each) and the two real
pairs showed:

- **A* is exact.** A* and Dijkstra found the same cost on every pair; A* looked at 25 to 99 % of
  the cells Dijkstra looked at (fewer where the ground is cheap and even). Where their lines
  differ, they are two equally cheap routes (drawback 4).
- **The same as Spatial Analyst.** ArcGIS Spatial Analyst Cost Distance, given the same 2 m
  surface and the same end cells, found the same cost on every pair (the largest difference
  0.00005 %, on all 18 pairs); the agreed tolerance was 0.1 %. The engine took 1 to 18 s per
  route, Spatial Analyst 29 to 106 s. Distance Accumulation, which is not bound to 8 directions,
  found routes 0.9 to 4.1 % cheaper: that is the grid bias of 8 directions (drawback 5), now
  measured. (Its line tool, Optimal Path As Line, stopped short of the start on 3 of 18 pairs;
  those runs are marked "line incomplete", their accumulated cost is unaffected.)
- **Coarse cells are not enough.** Routes searched on 25 or 10 m cells and costed again on the
  2 m surface were on average 79 to 3,215 % dearer: a 25 m cell hides the house, wall or ditch a
  route then crosses (up to 493 blocked 2 m cells), and the narrow farm track it could have
  used.
- **1 m cells add nothing that matters.** On the farmland site the route found on 1 m cells
  cost between 0.34 % less and 0.16 % more than the 2 m route, on average 1 to 8 m away from it.
  2 m stays the working resolution.
- **The agreed corridor lost routes; the cost band does not.** A 150 m buffer (500 m on complex
  ground) around a 25 m route was up to 22 % dearer than the full 2 m search in the hilly forest
  and in Hamburg, and 29.6 % on the Lichtenau pair: the cheap way ran along a parallel valley or
  street the coarse route never touched (drawback 7). Widening it helped only at 600 m and more.
  The corridor is now a cost band: every 25 m cell on a coarse route at most 20 % dearer than the
  best one (the sum of the cost distances from both ends, as in ArcGIS Corridor), padded by
  150 m. It found exactly the full 2 m cost on all 18 test pairs and both real pairs, searching
  20 to 39 % of a site. On a 100 km2 site that saves little time (the full search takes 2 to 8 s);
  its use is the memory of large pair areas, up to 2,000 km2.
- **Weights matter where the ground offers a choice.** Halving or doubling the forest factor moved
  two of six forest routes by up to 2.3 km and changed their cost by up to 43 %; residential and
  motorway factors moved no route there (the routes do not meet them). In Hamburg the residential
  factor changed costs by up to 3.5 % and moved routes by at most 13 m; forest and motorway did
  nothing. The factors are planning assumptions (section 2): the ranking of routes is stable for
  most pairs, and where it is not, the report says so.
- **A machine fault found on the way.** The disk image of the Linux system under Windows grows
  with every write and never shrinks; unpacking the 1.5 GB Hamburg terrain zip again for every
  run filled the disk. Unpacked terrain is now kept and reused.
