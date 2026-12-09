"""OpenStreetMap specifics: which themes we load and how their attributes map to raw columns."""

from __future__ import annotations

from cabler import db

OSM_CONFIG = db.REPO_ROOT / "config" / "osm" / "osmconf.ini"
LAYERS = ("points", "lines", "multipolygons")

# A theme is a filter on the promoted columns of osmconf.ini (OGR SQL syntax).
THEMES: dict[str, str] = {
    "power": "power IS NOT NULL",
    "transport": "highway IS NOT NULL OR railway IS NOT NULL",
    "water": "waterway IS NOT NULL OR \"natural\" = 'water'",
    "landuse": 'landuse IS NOT NULL OR "natural" IS NOT NULL',
    "buildings": "building IS NOT NULL",
}

# Themes read as lines (ways) only: their areas come from the cadastre, and points such as bus
# stops or crossings are of no use to a cable route. A source whose themes are all of these
# reads only the lines layer.
LINE_THEMES = frozenset({"transport", "water"})


def layers_for(themes: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """The OSM layers a source with these themes reads."""
    return ("lines",) if themes and set(themes) <= LINE_THEMES else LAYERS


# GDAL field name -> column of raw.osm_object (the order is the order of the INSERT).
# GDAL turns tag names such as "generator:source" into field names such as "generator_source".
PROMOTED: tuple[tuple[str, str], ...] = (
    ("name", "name"),
    ("ref", "ref"),
    ("operator", "operator"),
    ("power", "power"),
    ("voltage", "voltage"),
    ("cables", "cables"),
    ("circuits", "circuits"),
    ("generator_source", "generator_source"),
    ("generator_method", "generator_method"),
    ("generator_output_electricity", "generator_output_electricity"),
    ("highway", "highway"),
    ("railway", "railway"),
    ("waterway", "waterway"),
    ("natural", "natural"),
    ("landuse", "landuse"),
    ("building", "building"),
    ("other_tags", "other_tags"),
)
