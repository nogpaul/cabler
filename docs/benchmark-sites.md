# Benchmark sites

Three squares of 10 x 10 km on which the routing phases are run, compared with ArcGIS Spatial
Analyst and checked by hand. They are ranked by stored rules and approved or vetoed by a person
(ADR-0029).

## Steps

```bash
make sites ENV=dev            # survey, then show the proposals (two to three minutes)
make sites ENV=dev LIST=1     # only show the proposals of the newest survey
python -m cabler.pipeline site-decide dev nrw_farmland E0331N5621_10k approved \
    --reason "open farmland with wind farms, checked on the map" --reviewer "Paul"
make site-package ENV=dev PROFILE=nrw_farmland
```

A survey needs the newest substation and wind unit builds (`make core`, `make windcore`), the
applied land cover, boundaries, protected areas and parcels, and the terrain catalogue. A decision
is about a candidate of the newest survey; `vetoed` proposes the next candidate of the profile, and
a second approval in a profile is refused until the first is vetoed. An approved site that a later
survey no longer ranks can still be vetoed; until then no other candidate of its profile is proposed.

## Measurements

| measurement | stage | what it is |
| --- | --- | --- |
| `inside_share` | first | share of the square inside the state (district boundaries) |
| `artificial`, `agricultural`, `forest`, `water` | first | CORINE shares: 1xx, 2xx, 311 to 313, 4xx and 5xx |
| `wind_units`, `substations` | first | strict wind units and substations of the newest builds |
| `protected` | second | share inside at least one protected area |
| `parcels` | second | parcels that touch the square |
| `relief_m` | second | 95th minus 5th percentile of the terrain height, from 10 m means |
| `terrain_cover` | second | share of the square with terrain heights |

## Profiles of rules 1.0.0

| profile | state | ranked by | limits |
| --- | --- | --- | --- |
| `nrw_farmland` | 05 | `agricultural` | inside_share >= 0.99, wind_units >= 5, substations >= 1, parcels >= 1000, terrain_cover >= 0.99, forest <= 0.15, artificial <= 0.15, protected <= 0.3, relief_m <= 60 |
| `nrw_hilly_forest` | 05 | `forest` | inside_share >= 0.99, wind_units >= 3, substations >= 1, parcels >= 1000, terrain_cover >= 0.99, relief_m >= 150 |
| `hamburg_urban` | 02 | `artificial` | inside_share >= 0.99, wind_units >= 1, substations >= 1, parcels >= 1000, terrain_cover >= 0.99 |

Each profile keeps at most 5 candidates and examines at most 20 squares. A square is named by its
south-west corner in kilometres and its side: `E0331N5621_10k` starts at E 331 km, N 5621 km
(EPSG:25832).

## The package

Written to `<data>/<env>/sites/<profile>/<square>_<first 12 characters of the manifest checksum>/`:

| file | content |
| --- | --- |
| `site.gpkg` | layers `site`, `site_margin`, `wind_units`, `substations`, `power_lines`, `land_cover`, `protected_areas`, `parcels`, `municipalities`; everything but the square is clipped to the margin of 2 km |
| `terrain.tif` | the terrain of the square at 1 m, float32, no-data -9999, deflate |
| `manifest.json` | site, selection and approval, sources with snapshot, licence and credit line, layers with row counts, terrain tiles with checksums, file checksums |
| `SHA256SUMS` | checksums of the three files |

```bash
cd <package folder> && sha256sum -c SHA256SUMS
```

A package is refused when no terrain tile covers the square, or when less of it has heights than
its profile asks for (`terrain_cover`). Its files are read-only. QGIS and ArcGIS Pro open
`site.gpkg` and `terrain.tif` directly. The same data give the same bytes:
a second package of unchanged data is reported as the one that exists. The credit lines in
`manifest.json` (`attribution`) go on every map made from a package.
