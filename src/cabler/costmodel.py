"""The cost model: what one metre of cable route costs in every place, relative to farmland.

Every input gets a factor (a spatial resistance class, Raumwiderstandsklasse, as in German grid
planning): agriculture is 1, a farm track 0.8, a residential area 30, a building or a lake cannot
be crossed at all. The factors and every other number of the surface live in one versioned model;
a version is stored once and can never change, so every surface can be traced back to its model.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import psycopg

from cabler.core import CoreError

VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
BARRIER = "barrier"  # a factor that is not a number: the place cannot be crossed
LAND_USE_CLASSES = (
    "residential", "industrial", "spoil_heap", "mining", "quarry", "mixed_use",
    "special_function", "recreation", "cemetery", "road", "path", "square", "railway",
    "airfield", "shipping", "agriculture", "forest", "woodland", "heath", "bog", "marsh",
    "bare_land", "river", "harbour", "lake", "sea",
)  # fmt: skip
PROTECTED_KINDS = (
    "nature_reserve", "habitat_area", "bird_area", "national_park", "landscape_area",
    "nature_park", "natural_monument",
)  # fmt: skip
BIOSPHERE_ZONES = ("core", "buffer", "transition")
WATER_ZONES = ("I", "II", "III", "IV")
LINE_KINDS = ("road", "railway", "waterway")

Factor = float | str


def _is_factor(value: object, *, barrier: bool) -> bool:
    if value == BARRIER:
        return barrier
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 < value <= 1000


@dataclass(frozen=True)
class LineClass:
    """An OSM line class: its factor and the width it is drawn with (bridges and tunnels never)."""

    factor: float
    width_m: float

    def to_json(self) -> dict[str, float]:
        return {"factor": self.factor, "width_m": self.width_m}


@dataclass(frozen=True)
class CostModel:
    """One version of the cost model; see docs/method-notes.md for the reasons of the numbers."""

    version: str
    land_use: Mapping[str, Factor]
    protected: Mapping[str, Factor]
    biosphere: Mapping[str, Factor]
    water_zone: Mapping[str, Factor]
    water_zone_planned: Mapping[str, Factor]
    flood_zone: float
    lines: Mapping[str, Mapping[str, LineClass]]
    barrier_buildings: tuple[str, ...]
    # a waterway line on land use that is already water would count the same river twice
    waterway_free_on: tuple[str, ...]
    slope_steps: tuple[tuple[float, float], ...]  # (slope from, in per cent; factor), ascending
    cell_m: int = 2
    tile_m: int = 1000
    halo_cells: int = 16
    cap: float = 1000.0
    floor: float = 0.1
    max_area_km2: float = 400.0
    min_inside_share: float = 0.5
    pair_margin_m: int = 1000
    pair_margin_share: float = 0.25
    states: tuple[str, ...] = ("05", "02")
    land_use_sources: tuple[str, ...] = ("alkis_nrw_land_use", "alkis_hamburg_land_use")
    building_sources: tuple[str, ...] = ("alkis_nrw_buildings", "alkis_hamburg_buildings")
    protected_sources: tuple[str, ...] = ()
    restriction_sources: tuple[str, ...] = ()
    line_sources: tuple[str, ...] = ("osm_nrw_lines", "osm_hamburg_lines")
    terrain_sources: tuple[str, ...] = ("nrw_dgm1", "hamburg_dgm1")
    admin_source: str = "bkg_vg250"
    levels_m: tuple[int, ...] = (10, 25)
    block_m: int = 100

    def __post_init__(self) -> None:
        problems = self.problems()
        if problems:
            raise ValueError(f"cost model {self.version}: " + "; ".join(problems))

    def problems(self) -> list[str]:
        found: list[str] = []
        if not VERSION.match(self.version):
            found.append("version must look like 1.0.0")
        missing = [c for c in LAND_USE_CLASSES if c not in self.land_use]
        unknown = [c for c in self.land_use if c not in LAND_USE_CLASSES]
        if missing or unknown:
            found.append(f"land use classes missing {missing} or unknown {unknown}")
        tables: tuple[tuple[str, Mapping[str, Factor], tuple[str, ...]], ...] = (
            ("land_use", self.land_use, LAND_USE_CLASSES),
            ("protected", self.protected, PROTECTED_KINDS),
            ("biosphere", self.biosphere, BIOSPHERE_ZONES),
            ("water_zone", self.water_zone, WATER_ZONES),
            ("water_zone_planned", self.water_zone_planned, WATER_ZONES),
        )
        for name, table, known in tables:
            for key, value in table.items():
                if key not in known:
                    found.append(f"{name}: unknown key {key}")
                if not _is_factor(value, barrier=True):
                    found.append(f"{name}.{key}: {value!r} is neither a factor in (0, 1000] nor"
                                 f" {BARRIER!r}")  # fmt: skip
            numbers = [v for v in table.values() if _is_factor(v, barrier=False)]
            if name != "land_use" and any(float(v) < 1 for v in numbers):
                found.append(f"{name}: an overlay factor below 1 would never win the maximum")
        if not _is_factor(self.flood_zone, barrier=False) or self.flood_zone < 1:
            found.append("flood_zone must be a factor of at least 1")
        for kind, classes in self.lines.items():
            if kind not in LINE_KINDS:
                found.append(f"lines: unknown kind {kind}")
            for name, line in classes.items():
                if not _is_factor(line.factor, barrier=False) or line.factor < 1:
                    found.append(f"lines.{kind}.{name}: factor must be in [1, 1000]")
                if not 0.5 <= line.width_m <= 100:
                    found.append(f"lines.{kind}.{name}: width must be 0.5 to 100 m, so that a"
                                 " line is drawn without gaps")  # fmt: skip
        unknown_water = [c for c in self.waterway_free_on if c not in LAND_USE_CLASSES]
        if unknown_water:
            found.append(f"waterway_free_on: unknown land use classes {unknown_water}")
        steps = list(self.slope_steps)
        if not steps or steps[0][0] != 0 or steps != sorted(steps):
            found.append("slope steps must start at 0 per cent and rise")
        if any(not 1 <= f <= 10 for _, f in steps):
            found.append("a slope factor must lie in [1, 10]: slope raises the cost, never blocks")
        if self.tile_m % self.cell_m or self.block_m % self.cell_m or self.tile_m % self.block_m:
            found.append("cell, block and tile sizes must divide each other")
        for level in self.levels_m:
            # a level that does not hold whole cells is built from cells cut in two (1 m steps)
            if self.tile_m % level or (2 * level) % self.cell_m:
                found.append(f"level {level} m does not fit the tile and cell sizes")
        if not 0 < self.floor < 1 < self.cap <= 1000:
            found.append("floor must lie in (0, 1) and cap in (1, 1000]")
        if not 0 < self.min_inside_share <= 1 or self.max_area_km2 <= 0:
            found.append("min_inside_share must lie in (0, 1] and max_area_km2 above 0")
        if self.halo_cells < 2:
            found.append("the halo needs at least 2 cells for the slope and the diagonal check")
        return found

    def parameters(self) -> dict[str, Any]:
        """Every field but the version, as JSON values; stored once per version."""
        values: dict[str, Any] = {}
        for item in dataclasses.fields(self):
            if item.name == "version":
                continue
            value = getattr(self, item.name)
            if item.name == "lines":
                value = {k: {n: c.to_json() for n, c in v.items()} for k, v in value.items()}
            values[item.name] = json.loads(json.dumps(value, sort_keys=True))
        return values

    def line_class(self, kind: str, name: str) -> LineClass | None:
        return self.lines.get(kind, {}).get(name)


def _lines(**classes: tuple[float, float]) -> dict[str, LineClass]:
    return {name: LineClass(factor, width) for name, (factor, width) in classes.items()}


DEFAULT_COST_MODEL = CostModel(
    version="1.0.0",
    land_use={
        # low: open land, where cables are laid as a rule
        "agriculture": 1,
        "bare_land": 1,
        # preferred: along farm tracks and paths
        "path": 0.8,
        # medium
        "woodland": 3,
        "heath": 2,
        "recreation": 3,
        "road": 2,
        "square": 3,
        # high
        "forest": 8,
        "bog": 15,
        "marsh": 10,
        "railway": 10,
        "airfield": 10,
        "shipping": 10,
        "quarry": 10,
        "mining": 10,
        "spoil_heap": 5,
        "industrial": 8,
        "special_function": 10,
        "river": 10,
        "harbour": 15,
        # very high
        "residential": 30,
        "mixed_use": 30,
        "cemetery": 50,
        # cannot be crossed
        "lake": BARRIER,
        "sea": BARRIER,
    },
    protected={
        "nature_reserve": 30,
        "natural_monument": 30,
        "national_park": 50,
        "habitat_area": 8,
        "bird_area": 3,
        "landscape_area": 2,
        "nature_park": 1.2,
    },
    biosphere={"core": 50, "buffer": 8, "transition": 2},
    water_zone={"I": BARRIER, "II": 20, "III": 2, "IV": 1.5},
    water_zone_planned={"I": 50, "II": 20, "III": 2, "IV": 1.5},
    flood_zone=2,
    lines={
        "road": _lines(
            motorway=(20, 30),
            motorway_link=(10, 8),
            trunk=(15, 20),
            trunk_link=(8, 8),
            primary=(10, 12),
            primary_link=(6, 8),
            secondary=(6, 10),
            secondary_link=(4, 7),
            tertiary=(4, 8),
        ),
        "railway": _lines(rail=(20, 8), light_rail=(10, 6), tram=(5, 5), subway=(10, 6)),
        "waterway": _lines(
            river=(10, 10), canal=(10, 15), stream=(5, 3), ditch=(2, 2), drain=(2, 2)
        ),
    },
    barrier_buildings=(
        "Gebäude",
        "Turm",
        "Vorratsbehälter, Speicherbauwerk",
        "Bauwerk oder Anlage für Industrie und Gewerbe",
        "Historisches Bauwerk oder historische Einrichtung",
    ),
    waterway_free_on=("river", "harbour", "lake", "sea"),
    slope_steps=((0, 1.0), (10, 1.1), (20, 1.3), (35, 1.6), (60, 2.0)),
    protected_sources=(
        "bfn_naturschutzgebiete",
        "bfn_ffh_gebiete",
        "bfn_vogelschutzgebiete",
        "bfn_nationalparke",
        "bfn_lsg_nrw",
        "bfn_lsg_hamburg",
        "bfn_naturparke",
        "bfn_biosphaerenreservate_zonierung",
        "bfn_nationale_naturmonumente",
    ),
    restriction_sources=(
        "nrw_water_protection",
        "hamburg_water_protection",
        "nrw_flood_zones",
        "hamburg_flood_zones",
    ),
)

MODEL_INSERT_SQL = (
    "INSERT INTO core.cost_model (version, parameters) VALUES (%s, %s)"
    " ON CONFLICT (version) DO NOTHING"
)
MODEL_SQL = "SELECT parameters FROM core.cost_model WHERE version = %s"


def register_cost_model(conn: psycopg.Connection[Any], model: CostModel) -> None:
    """Store the model once; a version stored with other numbers is refused."""
    parameters = model.parameters()
    conn.execute(MODEL_INSERT_SQL, (model.version, json.dumps(parameters, sort_keys=True)))
    row = conn.execute(MODEL_SQL, (model.version,)).fetchone()
    if row is None or row[0] != parameters:
        msg = f"cost model {model.version} exists with other parameters; give it a new version"
        raise CoreError(msg)
