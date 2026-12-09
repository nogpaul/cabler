# ADR-0029: Benchmark sites are chosen by stored rules and approved by a person

Status: accepted · Date: 2026-12-04

## Context
The routing phases are compared with ArcGIS Spatial Analyst and checked by hand, which needs small,
fixed study areas: three squares of 10 x 10 km (farmland in NRW, hilly forest in NRW, a city in
Hamburg) on which every later phase runs. How they are chosen decides how much a result on them
says. Three ways were considered:

- **Picked by hand on a map.** Rejected. Nobody can repeat the choice, and a person who already
  knows the routing results may pick the squares that flatter them.
- **Chosen by a program alone.** Rejected. The data cannot know everything (a military area, a
  quarry, an extract that ends early); a person must be able to say no.
- **Ranked by stored rules, approved or vetoed by a person.** Chosen. The rules make the choice
  repeatable, the person checks it, and both are recorded.

## Decision
- **Two stages.** A survey measures every 1 km cell of a state once: area inside the state,
  land-cover shares (CORINE), the strict wind units and substations of the newest builds. A square
  is the sum of its 100 cells, so every position on the 1 km grid is a candidate square. Per
  profile, the squares that pass the first limits are examined best first by the ranking
  measurement; an examined square gets the share under protected areas, the number of parcels and
  the relief of the terrain (95th minus 5th percentile of 10 m means of the 1 m model).
- **Different places.** A square that overlaps one examined before is skipped. A square that fails
  a limit is kept as rejected with the limits it failed, so the record shows why the second-best
  place is not the site.
- **Rules are data.** The profiles, limits, sizes and sources are a dataclass whose fields are all
  stored under a version in `core.site_rule_set`; a version that exists with other parameters is
  refused. A survey stores the inputs it read and a hash of what it examined; the same data give
  the same hash.
- **A person decides.** `site-decide` approves or vetoes a candidate of the newest survey, with a
  reason. A decision follows the square across surveys, a veto proposes the next candidate, and a
  profile has at most one approved site; a trigger enforces both, one decision per profile at a
  time. Rules, surveys, candidates, decisions and packages are append-only.
- **A package per approved site.** `site.gpkg` holds every layer clipped to the square and a margin
  of 2 km, read only from the sources the rules name; `terrain.tif` is the 1 m model of the square;
  `manifest.json` names the site, its selection and approval, every source with its snapshot,
  licence and credit line, the layers with their row counts, the terrain tiles with their
  checksums and the checksums of the files; `SHA256SUMS` serves `sha256sum -c`. The manifest holds
  no time and the GeoPackage gets a fixed time of change, so the same data give the same bytes. The
  folder is named after the square and its manifest checksum, written beside its place and moved
  in one step, its files read-only, and recorded in `core.site_package`. A package never enters git.
- **Raster work uses rasterio.** It reads the tiles at 10 m for the relief and writes the GeoTIFF;
  it is a new dependency and brings its own GDAL.

## Consequences
- The rules were set after looking at the spread of the measurements over the 27,901 squares of
  NRW and the 143 of Hamburg that lie inside their state. The limits are a judgement, recorded and
  versioned; a change is a new version and a new survey.
- Hamburg is small: every square inside the city overlaps the best one, so the Hamburg profile has
  one candidate. If it is vetoed, the next proposal needs a new rules version (a lower share inside
  the state, accepting parcels missing beyond the border).
- The forest squares of NRW lie 89 to 97 per cent in protected areas (mostly landscape protection);
  the profile does not limit it, because that is what hilly forest in NRW is like, and the cost
  surface of Phase 2 has to deal with it.
- A survey takes about two and a half minutes on the full data; a package 15 to 30 seconds. A
  package is 150 to 270 MB, most of it the terrain (Hamburg's model compresses least).

## Amendment (v0.24.1, after the review of the release)
- An approved site that a later survey no longer ranks can still be vetoed (the veto names the
  survey of the approval), and while it is approved no other candidate of its profile is proposed
  (migration 0025). Before, the profile could get stuck.
- A package is recorded before its folder is moved into place, so a failed move leaves no record;
  a package without terrain, or with less cover than its profile asks for, is refused; scratch
  folders of killed runs are removed after an hour.
- Package files stay read-only for everyone (0o444), as snapshot, tile and tile-set files are:
  they hold public open data, and read-only is the point. A code-scanning alert that called the
  mode too permissive was dismissed with this reason.
