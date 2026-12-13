# ADR-0031: The cost surface is built in fixed tiles from a versioned model

Status: accepted · Date: 2026-12-12

## Context
The router (v0.27.0) needs, for every place in an area, what one metre of cable route costs
there. The inputs are on disk since v0.25.0: land use and buildings from the cadastre, water law,
protected areas, OSM lines, terrain and the planner's own constraints. Three demands shape the
surface:

- **Any area.** Not only the three benchmark sites: any wind farm with its substation, or any box
  a planner draws, anywhere in NRW and Hamburg.
- **Traceable and repeatable.** Every number must be explainable from a stored model and stored
  data; building the same thing twice must give the same bytes.
- **Fine where it matters, coarse where it does not.** A 2 m grid shows a ditch or a gap between
  two houses; 400 km2 of it are 100 million cells. The router will search coarse first and refine
  only where the coarse answer can be wrong.

The method decisions D1 to D7 were agreed on 2026-12-12; docs/method-notes.md explains them in
plain language.

## Decision
1. **A versioned cost model** (`cabler.costmodel`, table `core.cost_model`). Every input has a
   factor relative to farmland (1), after the spatial resistance classes of German grid planning:
   a farm track 0.8, forest 8, residential land 30, a building, a lake or water protection zone I
   cannot be crossed (D1). The model also holds the slope steps, cell and tile sizes, the cap and
   the sources. A version is stored once; the same version with other numbers is refused.
2. **How factors combine** (D2). A barrier wins. Otherwise cost = land-use factor x the largest
   designation factor (protected areas and water law overlap, so only the largest counts) x line
   factor x slope factor x own-constraint factor, kept within [0.1, 1000]. The line factor of a
   road, railway or waterway multiplies, because a crossing is a different thing from a
   designation; where lines cross, the larger counts. A waterway line adds nothing on land use that
   is already water (it would count the river twice). Of the own constraints an avoid factor wins
   over a prefer factor.
3. **Fixed 1 km tiles, built once per build** (D3). A build is one model version applied to one
   state of the inputs (the newest applied snapshot of every source, the terrain catalogue and the
   own constraints in force), keyed by the SHA-256 of those inputs (`core.cost_build`). Every
   area is snapped to the official 1 km grid; tiles it lacks are built, tiles built before are
   reused after their checksums are checked (`core.cost_tile`). A lost or damaged tile is built
   again and must come out byte for byte as recorded, or the request fails. Areas above 400 km2 or
   with less than half of their area inside the states are refused.
4. **Slope raises the cost but never blocks** (D4), in steps from 1.0 (below 10 %) to 2.0 (60 %
   and more), from the terrain averaged onto the 2 m cells.
5. **No diagonal leaks** (D5). Lines are drawn as thin areas with every touched cell. Wherever two
   blocked cells touch only at a corner, one more cell is blocked, until none is left; after that
   the 4-connected and the 8-connected passable regions are the same.
6. **A pyramid and a complexity score** (D6). Per tile: 10 m and 25 m cells with the mean cost of
   their passable 2 m cells and the passable share (a coarse cell is a barrier only when no fine
   cell is passable; for 25 m the 2 m cells are cut into quarters, so every part weighs by its
   area), and per 100 m block a complexity score: the largest of cost spread, barrier mix and
   crossings.
7. **Figures for the router** (D7). Every tile records its lowest, highest and mean passable cost,
   its shares of passable, barrier and no-data cells, the number of passable regions (with a label
   file) and the terrain cover.
8. **Files and values.** Per tile five GeoTIFFs (deflate) under
   `data/<env>/cost/<model>_<inputs hash 12>/<tile>/`, read-only, written to a scratch name and
   renamed: `cost_2m` (cost; -1 barrier; -9999 no data), `regions_2m`, `cost_10m`, `cost_25m` (two
   bands each) and `complexity_100m` (four bands). Every request gets GDAL virtual rasters (VRT)
   that show its tiles as one image, and a row in `core.cost_area` with its figures and times.
9. **Commands.** `make cost AREA=site:<profile>|pair:<wind unit key>|box:x0,y0,x1,y1
   [WORKERS=8]` and `make cost-report`. A pair is a wind unit and its nearest strict substation
   with a margin of a quarter of their distance, at least 1 km. Tiles are built by separate
   processes, each with its own connection; the inputs are read again at the end, and data applied
   meanwhile refuses the request.

## Consequences
- Measured on 2026-12-12 in the sandbox, 8 worker processes: farmland site 100 km2 in 7.4 s,
  hilly forest 8.2 s, Hamburg urban 26.0 s (19.8 % barrier, 4,369 passable regions); two areas that
  are not benchmark sites: a wind unit near Lichtenau (NRW) with its substation 7.9 km away, 110 km2
  in 8.4 s, and one at Ochsenwerder (Hamburg), 21 km2 in 13.1 s. One process alone needs 0.4 s per
  km2 of farmland and up to 4.5 s per km2 in Hamburg. About 430 km2 take 55 MB.
- A rebuilt tile came out byte for byte as recorded in all three sites; the same request a second
  time reuses every tile.
- The database image has GEOS 3.9.0, whose `ST_Intersection` returns an empty line for a line
  that runs exactly east-west or north-south and lies wholly inside the box; lines that cross the
  edge, tilted lines and polygons come out right. The cost surface clips lines with
  `ST_ClipByBox2D`, which is right; the integration test found it with a motorway drawn exactly
  east-west inside one tile. The site packages of v0.24.0 clipped power lines with
  `ST_Intersection` too; they use `ST_ClipByBox2D` since v0.27.0. No released package lost a
  line: 8 of the 16,715 power lines of NRW and Hamburg run exactly along an axis, none of them in
  a package, and every packaged line comes out byte for byte the same with either function.
- Cells outside the state data are no data, and the router will treat them as impassable; a
  wind farm at a state border may lose a route through the neighbouring state.
- Crossings are cost bands of a width per road class. A cost paid once per crossing (drilling,
  culverts) belongs to the cable cost model (R1, v0.28.0).
- Larger areas than 400 km2 at 10 or 25 m only, without the 2 m tiles, are not built yet. Of the
  6,203 wind units of the inclusive scenario, the pair area of one exceeds 400 km2 (its nearest
  strict substation is 36.6 km away: 1,974 km2); the median pair area is 30 km2 and the 95th
  percentile 120 km2.
- The two table checks of the own constraints got names: `factor_fits_effect` and
  `retire_complete` (migration 0030).
