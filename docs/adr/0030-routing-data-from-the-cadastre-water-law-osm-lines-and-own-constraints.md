# ADR-0030: Routing data from the cadastre, water law, OSM lines and the planner's own constraints

Status: accepted · Date: 2026-12-09

## Context
Phase 1 delivered what the site selection needed: grid, wind units, terrain, CORINE land cover,
protected areas, parcels and boundaries. A cost surface for cable routes needs more:

- **What lies on the ground**, at the scale of a trench: buildings, roads, railways, waters, the
  kind of each field and wood. CORINE has a minimum mapping unit of 5 ha and no buildings.
- **Where the law restricts digging**: drinking-water protection zones and flood zones (water law),
  and the protected categories that Phase 1 did not read (nature parks, the zones of biosphere
  reserves, national natural monuments).
- **What a crossing costs**: the class of a road or railway, whether it runs on a bridge or in a
  tunnel, where small streams and ditches run.
- **What no open dataset knows**: a pipeline the operator knows of, a landowner who refuses, a
  preferred corridor.

Two sources could give the ground cover: OpenStreetMap areas or the official cadastre (ALKIS
actual land use and buildings). The cadastre is complete, without gaps or overlaps, has one
classification (26 object types of the AAA model) in every state and is already on disk with the
parcels. OSM areas are uneven between regions and overlap. OSM is better than the cadastre only
for lines: road classes, bridges, tunnels and small watercourses.

## Decision
- **Land use and buildings come from the cadastre.** Hamburg's exchange file (NAS) and NRW's
  district GeoPackages are read by the same two readers as the parcels. Land use goes to
  `staging.land_use` with one of 26 classes in `staging.land_use_class` (both states map to the
  same list; an unknown class is kept and flagged), buildings to `staging.building` with their
  function code and a flag for buildings below ground.
- **A source can share the files of another.** `alkis_*_land_use` and `alkis_*_buildings` declare
  `[shares] source = "alkis_*"`: they fetch nothing, and on load the newest snapshot of the parent
  is recorded as their own (same files, same checksum, `remote_url = 'shared:<parent>/<id>'`). Each
  keeps its own load, diff and apply history. The registry refuses a parent that does not exist,
  shares itself or has another download URL; fetch, check and tiles skip a sharing source.
- **The NAS reader handles what the Hamburg buildings contain**: multi-surfaces (one polygon per
  surface), full circles (as two arcs, within 5 mm of the circle), and slivers made of a very flat
  arc and one line, which keep the middle point of the arc instead of collapsing to nothing.
  Reader errors become load errors inside the load transaction, so a bad file leaves no half load.
- **Water law goes to its own table.** `staging.restriction_area` holds water protection and flood
  zones of NRW (statewide shapefiles) and Hamburg (WFS), with status (designated, planned,
  provisional, determined, historical), the zone in Roman numerals (`staging.water_zone`), purpose,
  authority, legal title and dates. It is a table of its own, not more kinds of protected area,
  because its questions differ: a zone, a status in a procedure, a purpose.
- **Nature parks, biosphere zones and national natural monuments** (BfN) join
  `staging.protected_area` as three new kinds; biosphere reserves keep their zone (core, buffer,
  transition), since only the core zone is a strong restriction.
- **OSM gives only lines.** `osm_*_lines` share the OSM extract, read only the lines layer for the
  themes transport and water, and go to `staging.osm_line_feature` with kind, class, bridge,
  tunnel and vertical layer.
- **The planner's own constraints** are polygons in `core.user_constraint`, drawn in QGIS: effect
  (barrier, avoid with a factor above 1, prefer with a factor below 1), reason and author. A
  constraint is never changed or deleted; it is retired once, with who and why, and the database
  sets the time. A trigger and the privileges of the application role enforce it, so every route
  can be traced to the constraints in force when it was computed.
- **Every new layer is in the exit check** (`restriction_area`, `land_use` with a check for unknown
  classes, `building`, `osm_line`) and every new table and column has a comment in the dictionary.

## Known limits (data group C)
These matter for a cable route but are not read, because they are not open, statewide and in one
form for both states. They are drawn as own constraints where known for a site:

- underground utilities and pipelines (operators give them on request for a given corridor);
- planned building areas from local development plans (one source per municipality);
- archaeological and listed monuments with their extent;
- soil value and drainage of farmland;
- military areas and their safety zones;
- existing easements and cable corridors on private land.

## Consequences
- Staging grows by an order of magnitude: Hamburg has 104,919 land-use objects and 382,145
  buildings; NRW has 4,999,892 land-use objects and 12,514,214 buildings and structures, of which
  10,053,986 are buildings and the rest building parts, walls, towers, tanks and the like, kept
  with their category. For NRW, land use takes 13 minutes to load and 14 to apply, buildings 19
  and 28; statistics are refreshed after each apply (ADR-0015). Both states use 25 of the 26
  land-use classes, and no object has an unknown class.
- The cadastre is the reference for areas, OSM for lines; where they disagree on the course of a
  road, the cost surface uses the cadastre for the area and OSM only for class and crossings.
- The hint rules and the site survey are unchanged: they read their sources by name, so the new
  sources do not change the survey hash of the approved sites.
- A shared snapshot is a second row for the same files. The files belong to the parent; deleting
  them affects both, which the snapshot-file check of the exit check reports for each.
