# Cost surface

What one metre of cable route costs in every 2 m cell of an area, relative to farmland (1). The
decisions behind it are in ADR-0031; docs/method-notes.md explains them in plain language.

## Make one

```bash
make cost AREA=site:nrw_farmland            # an approved benchmark site
make cost AREA=pair:SEE900860141953         # a wind unit and its nearest strict substation
make cost AREA=box:331000,5621000,335000,5625000 WORKERS=4   # a drawn box, EPSG:25832
make cost-report                            # the newest areas with their figures
```

An area is snapped to the official 1 km grid. A pair gets a margin of a quarter of the distance
between wind unit and substation, at least 1 km. Refused: areas above 400 km2, areas with less
than half of their area inside NRW and Hamburg, unknown wind units or profiles, and requests whose
input data change while they run.

## What comes out

Under `data/<env>/cost/<model version>_<inputs hash 12>/`:

| File (per 1 km tile) | Cells | Bands | Values |
|---|---|---|---|
| `<tile>/cost_2m.tif` | 2 m | 1 | cost; -1 cannot be crossed; -9999 no data |
| `<tile>/regions_2m.tif` | 2 m | 1 | label of the passable region in the tile (0 none) |
| `<tile>/cost_10m.tif`, `<tile>/cost_25m.tif` | 10 m, 25 m | 2 | mean cost of the passable fine cells; their share |
| `<tile>/complexity_100m.tif` | 100 m | 4 | score, cost spread, barrier mix, crossings (0 to 1) |
| `areas/<kind>_<ref>/*.vrt` | | | the tiles of one request as one image each (open in QGIS) |

Terrain tiles that sit inside a zip (Hamburg delivers its 1.5 GB of tiles as a zip inside the
download) are unpacked once into `data/<env>/scratch/tiles` and reused by later builds and routes
while they still match the catalogue.

The database keeps the model (`core.cost_model`), the build and its inputs (`core.cost_build`),
every tile with the checksums of its files and its figures (`core.cost_tile`) and every request
(`core.cost_area`). A tile is built once per build and reused by every later request.

## How a cell gets its cost

1. No land use: no data (outside the states).
2. A building (Gebäude, tower, tank, industrial or historic structure, above ground), a lake or
   the sea, water protection zone I, or an own barrier: cannot be crossed.
3. Otherwise: land-use factor x largest designation factor x line factor x slope factor x own
   factor, kept within [0.1, 1000].

| Land use | Factor | | Designation | Factor |
|---|---|---|---|---|
| agriculture, bare land | 1 | | national park, biosphere core zone | 50 |
| path or farm track | 0.8 | | nature reserve, national natural monument | 30 |
| heath, road | 2 | | water protection zone II | 20 |
| woodland, recreation, square | 3 | | FFH area, biosphere buffer zone | 8 |
| spoil heap | 5 | | bird area (SPA) | 3 |
| forest, industrial | 8 | | landscape area, zone III, flood zone, biosphere transition | 2 |
| marsh, railway, airfield, shipping, quarry, mining, special function, river | 10 | | zone IV | 1.5 |
| bog, harbour | 15 | | nature park | 1.2 |
| residential, mixed use | 30 | | planned zone I | 50 |
| cemetery | 50 | | | |
| lake, sea | barrier | | water protection zone I | barrier |

| Line (OSM, drawn with its width; bridges and tunnels left out) | Factor | Width |
|---|---|---|
| motorway / trunk / primary / secondary / tertiary | 20 / 15 / 10 / 6 / 4 | 30 / 20 / 12 / 10 / 8 m |
| rail / light rail, subway / tram | 20 / 10 / 5 | 8 / 6 / 5 m |
| river, canal / stream / ditch, drain | 10 / 5 / 2 | 10–15 / 3 / 2 m |

A waterway line adds nothing on land use that is already water. Slope: 1.0 below 10 %, 1.1 from
10 %, 1.3 from 20 %, 1.6 from 35 %, 2.0 from 60 %. Own constraints: avoid (its factor) wins over
prefer (its factor).

## Measured (sandbox, 2026-12-12, cost model 1.0.0, 8 worker processes)

| Area | km2 | Time | Passable | Barrier | No data | Complexity | Regions |
|---|---|---|---|---|---|---|---|
| site nrw_farmland (Zülpich) | 100 | 7.4 s | 98.8 % | 1.2 % | 0.0 % | 0.24 | 415 |
| site nrw_hilly_forest (Eifel) | 100 | 8.2 s | 99.0 % | 0.9 % | 0.1 % | 0.38 | 154 |
| site hamburg_urban | 100 | 26.0 s | 80.2 % | 19.8 % | 0.0 % | 0.85 | 4,369 |
| pair Lichtenau (NRW), substation 7.9 km | 110 | 8.4 s | 99.1 % | 0.9 % | 0.0 % | 0.35 | 193 |
| pair Ochsenwerder (Hamburg), substation 3.9 km | 21 | 13.1 s | 89.3 % | 8.8 % | 1.9 % | 0.68 | 187 |

One process alone: 0.4 s per km2 of farmland, up to 4.5 s per km2 in Hamburg. About 430 km2 take
55 MB. A tile deleted and built again came out byte for byte as recorded.
