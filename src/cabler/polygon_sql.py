"""SQL of the apply stage for polygon sources: CORINE land cover and the BfN protected areas.

Both are generic features (``raw.feature``) with a polygon geometry. They are reprojected to
EPSG:25832, made valid when they are not (and flagged), and stored as MultiPolygon with history.
A geometry that is missing or empty after repair is kept as such and flagged, not dropped.
"""

from __future__ import annotations

PROTECTED_KINDS = (
    "nature_reserve",
    "habitat_area",
    "bird_area",
    "national_park",
    "landscape_area",
    "nature_park",
    "biosphere_zone",
    "natural_monument",
)
_KIND_LIST = ", ".join(f"'{kind}'" for kind in PROTECTED_KINDS)

# Reprojects f.geom, repairs it if needed and exposes g.geom (MultiPolygon) and g.repaired.
_GEOMETRY = """
CROSS JOIN LATERAL (SELECT ST_Transform(f.geom, 25832) AS t) r
CROSS JOIN LATERAL (
    SELECT r.t IS NOT NULL AND NOT ST_IsValid(r.t) AS repaired,
           CASE WHEN r.t IS NULL THEN NULL
                WHEN ST_IsValid(r.t) THEN ST_Multi(r.t)
                ELSE ST_Multi(ST_CollectionExtract(ST_MakeValid(r.t), 3)) END AS geom
) g"""
_GEOMETRY_FLAGS = """CASE WHEN g.geom IS NULL THEN 'geometry_missing'
                WHEN ST_IsEmpty(g.geom) THEN 'geometry_empty' END,
           CASE WHEN g.repaired THEN 'geometry_repaired' END"""

# The area stated in the register and the area of the outline differ by rounding, by the projection
# (about 0.05 per cent) and, now and then, for real. One finding at most, the larger one first:
# over 10 per cent and 25 m2 is worth a look, over 1 per cent and 1 m2 is only counted.
_AREA_FLAG = """CASE WHEN g.geom IS NOT NULL AND official.v IS NOT NULL
                 AND abs(ST_Area(g.geom) - official.v) > greatest(25.0, 0.10 * official.v)
                THEN 'area_mismatch_large'
                WHEN g.geom IS NOT NULL AND official.v IS NOT NULL
                 AND abs(ST_Area(g.geom) - official.v) > greatest(1.0, 0.01 * official.v)
                THEN 'area_mismatch' END"""

LAND_COVER_CLOSE_SQL = """
UPDATE staging.land_cover u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer = 'land_cover'
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.feature_key = c.feature_key
  AND u.valid_to_version_id IS NULL
"""
LAND_COVER_OPEN_SQL = f"""
INSERT INTO staging.land_cover
    (source_id, feature_key, valid_from_version_id, clc_code, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s, f.attributes ->> 'CLC21',
       array_remove(ARRAY[
           CASE WHEN k.code IS NULL THEN 'clc_code_unknown' END,
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key
LEFT JOIN staging.clc_class k ON k.code = f.attributes ->> 'CLC21'{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer = 'land_cover'
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
LAND_COVER_CURRENT_SQL = """
SELECT count(*) FROM staging.land_cover
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
LAND_COVER_KINDS_SQL = """
SELECT coalesce(c.level1, 'unknown'), count(*)
FROM staging.land_cover l LEFT JOIN staging.clc_class c ON c.code = l.clc_code
WHERE l.source_id = %s AND l.valid_to_version_id IS NULL
GROUP BY 1
"""
LAND_COVER_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.land_cover, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

PROTECTED_CLOSE_SQL = f"""
UPDATE staging.protected_area u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer IN ({_KIND_LIST})
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.kind = c.layer
  AND u.feature_key = c.feature_key
  AND u.valid_to_version_id IS NULL
"""  # noqa: S608 (the fragments are constants of this module)
PROTECTED_OPEN_SQL = f"""
INSERT INTO staging.protected_area
    (source_id, feature_key, valid_from_version_id, kind, name, state_code, site_code,
     iucn_category, designated, legal_title, zone, area_ha, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s, f.layer,
       f.attributes ->> 'NAME', f.attributes ->> 'BL', f.attributes ->> 'SITECODE',
       f.attributes ->> 'IUCN_KAT', staging.parse_date(f.attributes ->> 'LEG_DATE'),
       f.attributes ->> 'LEG_TITEL',
       CASE f.attributes ->> 'ZONIERUNG' WHEN 'Kernzone' THEN 'core' WHEN 'Pflegezone' THEN 'buffer'
            WHEN 'Entwicklungszone' THEN 'transition' END,
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric / 10000, 2) END,
       array_remove(ARRAY[
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer IN ({_KIND_LIST})
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)


def _parcel_close_sql(layer: str) -> str:
    return f"""
UPDATE staging.parcel u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer = '{layer}'
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.feature_key = c.feature_key
  AND u.valid_to_version_id IS NULL
"""  # noqa: S608 (the layer is a constant of this module)


PARCEL_CLOSE_SQL = _parcel_close_sql("parcel")
PARCEL_OPEN_SQL = f"""
INSERT INTO staging.parcel
    (source_id, feature_key, valid_from_version_id, state_key, district, municipality,
     municipality_key, cadastral_district, cadastral_district_key, field, number_numerator,
     number_denominator, location_text, area_official_m2, area_geometry_m2, updated, qa_flags,
     geom)
SELECT %(source)s, f.feature_key, %(version)s, f.attributes ->> 'landschl',
       f.attributes ->> 'kreis', f.attributes ->> 'gemeinde', f.attributes ->> 'gmdschl',
       f.attributes ->> 'gemarkung', f.attributes ->> 'gemaschl', f.attributes ->> 'flur',
       f.attributes ->> 'flstnrzae', f.attributes ->> 'flstnrnen', f.attributes ->> 'lagebeztxt',
       official.v,
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric, 2) END,
       staging.parse_date(f.attributes ->> 'aktualit'),
       array_remove(ARRAY[
           {_GEOMETRY_FLAGS},
           {_AREA_FLAG},
           CASE WHEN official.v IS NULL THEN 'area_missing' END
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key
CROSS JOIN LATERAL (
    SELECT staging.parse_number(f.attributes ->> 'flaeche') AS v
) official{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer = 'parcel'
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
PARCEL_NAS_CLOSE_SQL = _parcel_close_sql("parcel_nas")
# Hamburg's NAS export names things differently and has codes where NRW has names.
PARCEL_NAS_OPEN_SQL = f"""
INSERT INTO staging.parcel
    (source_id, feature_key, valid_from_version_id, state_key, municipality_key,
     cadastral_district_key, number_numerator, number_denominator, area_official_m2,
     area_geometry_m2, updated, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s, f.attributes ->> 'land', f.attributes ->> 'gemeinde',
       f.attributes ->> 'gemarkungsnummer', f.attributes ->> 'zaehler', f.attributes ->> 'nenner',
       official.v,
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric, 2) END,
       staging.parse_date(f.attributes ->> 'beginnt'),
       array_remove(ARRAY[
           {_GEOMETRY_FLAGS},
           {_AREA_FLAG},
           CASE WHEN official.v IS NULL THEN 'area_missing' END
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key
CROSS JOIN LATERAL (
    SELECT staging.parse_number(f.attributes ->> 'amtlicheFlaeche') AS v
) official{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer = 'parcel_nas'
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
PARCEL_NAS_KINDS_SQL = """
SELECT coalesce(state_key, 'unknown'), count(*) FROM staging.parcel
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY 1
"""
PARCEL_CURRENT_SQL = """
SELECT count(*) FROM staging.parcel
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
PARCEL_KINDS_SQL = """
SELECT coalesce(district, 'unknown'), count(*) FROM staging.parcel
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY 1
"""
PARCEL_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.parcel, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

ADMIN_LEVELS = ("municipality", "district")
_LEVEL_LIST = ", ".join(f"'{level}'" for level in ADMIN_LEVELS)

ADMIN_CLOSE_SQL = f"""
UPDATE staging.admin_area u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer IN ({_LEVEL_LIST})
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.level = c.layer
  AND u.feature_key = c.feature_key
  AND u.valid_to_version_id IS NULL
"""  # noqa: S608 (the fragments are constants of this module)
ADMIN_OPEN_SQL = f"""
INSERT INTO staging.admin_area
    (source_id, feature_key, valid_from_version_id, level, area_key, regional_key, name,
     designation, land_flag, state_key, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s, f.layer, f.attributes ->> 'AGS',
       f.attributes ->> 'ARS', f.attributes ->> 'GEN', f.attributes ->> 'BEZ',
       CASE WHEN f.attributes ->> 'GF' ~ '^[1-4]$' THEN (f.attributes ->> 'GF')::smallint END,
       f.attributes ->> 'SN_L',
       array_remove(ARRAY[
           CASE WHEN f.layer = 'municipality' AND f.attributes ->> 'AGS' !~ '^[0-9]{{8}}$'
                  OR f.layer = 'district' AND f.attributes ->> 'AGS' !~ '^[0-9]{{5}}$'
                  OR f.attributes ->> 'AGS' IS NULL THEN 'key_malformed' END,
           CASE WHEN f.attributes ->> 'GEN' IS NULL THEN 'name_missing' END,
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer IN ({_LEVEL_LIST})
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
ADMIN_CURRENT_SQL = """
SELECT count(*) FROM staging.admin_area
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
ADMIN_KINDS_SQL = """
SELECT level, count(*) FROM staging.admin_area
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY level
"""
ADMIN_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.admin_area, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

# Water law: water protection zones and flood zones. Each layer is one legal status of one state.
RESTRICTION_LAYERS = (
    "water_protection_nrw",
    "flood_designated_nrw",
    "flood_provisional_nrw",
    "flood_determined_nrw",
    "flood_historical_nrw",
    "water_protection_hh",
    "flood_zone_hh",
)
_RESTRICTION_LIST = ", ".join(f"'{layer}'" for layer in RESTRICTION_LAYERS)
# NRW numbers its five government districts (Bezirksregierungen) 1 to 9 in the flood files.
_NRW_DISTRICT = """CASE f.attributes ->> 'BR' WHEN '1' THEN 'BR Düsseldorf' WHEN '3' THEN 'BR Köln'
                 WHEN '5' THEN 'BR Münster' WHEN '7' THEN 'BR Detmold'
                 WHEN '9' THEN 'BR Arnsberg' END"""

RESTRICTION_CLOSE_SQL = f"""
UPDATE staging.restriction_area u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer IN ({_RESTRICTION_LIST})
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.feature_key = c.layer || ':' || c.feature_key
  AND u.valid_to_version_id IS NULL
"""  # noqa: S608 (the fragments are constants of this module)
RESTRICTION_OPEN_SQL = f"""
INSERT INTO staging.restriction_area
    (source_id, feature_key, valid_from_version_id, kind, status, zone, zone_label, purpose, name,
     authority, legal_title, designated, valid_until, area_ha, qa_flags, geom)
SELECT %(source)s, c.layer || ':' || c.feature_key, %(version)s, v.kind, v.status,
       staging.water_zone(v.zone_label), v.zone_label, v.purpose, v.name, v.authority,
       v.legal_title, v.designated,
       CASE WHEN v.valid_until < DATE '2900-01-01' THEN v.valid_until END,
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric / 10000, 2) END,
       array_remove(ARRAY[
           CASE WHEN v.purpose = 'drinking_water' AND staging.water_zone(v.zone_label) IS NULL
                THEN 'zone_unknown' END,
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key
CROSS JOIN LATERAL (
    SELECT
        CASE WHEN c.layer LIKE 'water_protection%%' THEN 'water_protection'
             ELSE 'flood_zone' END AS kind,
        CASE c.layer
            WHEN 'water_protection_nrw' THEN
                CASE f.attributes ->> 'areastatus' WHEN 'F' THEN 'designated' ELSE 'planned' END
            WHEN 'water_protection_hh' THEN
                CASE WHEN f.attributes ->> 'schutzzone' ILIKE 'geplant%%'
                       OR f.attributes ->> 'rechtsgrundlage' ILIKE 'noch nicht%%'
                     THEN 'planned' ELSE 'designated' END
            WHEN 'flood_provisional_nrw' THEN 'provisional'
            WHEN 'flood_determined_nrw' THEN 'determined'
            WHEN 'flood_historical_nrw' THEN 'historical'
            WHEN 'flood_zone_hh' THEN
                CASE WHEN f.attributes ->> 'status' = 'festgesetzt' THEN 'designated'
                     ELSE 'provisional' END
            ELSE 'designated' END AS status,
        CASE c.layer
            WHEN 'water_protection_nrw' THEN f.attributes ->> 'wsg_zone'
            WHEN 'water_protection_hh' THEN f.attributes ->> 'schutzzone' END AS zone_label,
        CASE c.layer
            WHEN 'water_protection_nrw' THEN
                CASE f.attributes ->> 'prot_type' WHEN 'S' THEN 'spa_water'
                     ELSE 'drinking_water' END
            WHEN 'water_protection_hh' THEN 'drinking_water' END AS purpose,
        coalesce(f.attributes ->> 'name', f.attributes ->> 'NAME',
                 f.attributes ->> 'gebietsname') AS name,
        CASE WHEN c.layer = 'water_protection_nrw' THEN f.attributes ->> 'behoerde'
             WHEN c.layer LIKE '%%_nrw' THEN {_NRW_DISTRICT}
             ELSE 'BUKEA Hamburg' END AS authority,
        coalesce(f.attributes ->> 'UESG_PDF', f.attributes ->> 'rechtsgrundlage') AS legal_title,
        staging.parse_date_any(coalesce(
            f.attributes ->> 'guelt_seit', f.attributes ->> 'DATUM',
            f.attributes ->> 'ausweisung', f.attributes ->> 'verordnung')) AS designated,
        staging.parse_date_any(f.attributes ->> 'guelt_bis') AS valid_until
) v{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer IN ({_RESTRICTION_LIST})
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
RESTRICTION_CURRENT_SQL = """
SELECT count(*) FROM staging.restriction_area
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
RESTRICTION_KINDS_SQL = """
SELECT kind || ':' || status, count(*) FROM staging.restriction_area
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY 1
"""
RESTRICTION_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.restriction_area, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

# ALKIS actual land use and buildings: NRW GeoPackage (names) and NAS (codes), one table each.
LAND_USE_LAYERS = ("land_use", "land_use_nas")
BUILDING_LAYERS = ("building", "building_nas")
_LAND_USE_LIST = ", ".join(f"'{layer}'" for layer in LAND_USE_LAYERS)
_BUILDING_LIST = ", ".join(f"'{layer}'" for layer in BUILDING_LAYERS)


def _close_sql(table: str, layers: str) -> str:
    return f"""
UPDATE {table} u
SET valid_to_version_id = %(version)s
FROM raw.feature_change c
WHERE c.version_id = %(version)s
  AND c.layer IN ({layers})
  AND c.change IN ('changed', 'removed')
  AND u.source_id = %(source)s
  AND u.feature_key = c.feature_key
  AND u.valid_to_version_id IS NULL
"""  # noqa: S608 (constants of this module)


LAND_USE_CLOSE_SQL = _close_sql("staging.land_use", _LAND_USE_LIST)
LAND_USE_OPEN_SQL = f"""
INSERT INTO staging.land_use
    (source_id, feature_key, valid_from_version_id, class_code, class_delivered, detail,
     detail_code, name, updated, area_m2, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s, k.class_code, v.delivered,
       f.attributes ->> 'bez',
       coalesce(f.attributes ->> 'funktion', f.attributes ->> 'vegetationsmerkmal'),
       f.attributes ->> 'name',
       staging.parse_date(coalesce(f.attributes ->> 'aktualit', f.attributes ->> 'beginnt')),
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric, 2) END,
       array_remove(ARRAY[
           CASE WHEN k.class_code IS NULL THEN 'class_unknown' END,
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key
CROSS JOIN LATERAL (
    SELECT CASE c.layer WHEN 'land_use' THEN f.attributes ->> 'nutzart'
                        ELSE f.attributes ->> 'objektart' END AS delivered
) v
LEFT JOIN staging.land_use_class k
  ON k.name_de = v.delivered OR k.alkis_type = v.delivered{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer IN ({_LAND_USE_LIST})
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
LAND_USE_CURRENT_SQL = """
SELECT count(*) FROM staging.land_use
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
LAND_USE_KINDS_SQL = """
SELECT coalesce(class_code, 'unknown'), count(*) FROM staging.land_use
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY 1
"""
LAND_USE_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.land_use, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

# NAS codes: lageZurErdoberflaeche 1200 is below the ground; a building function code is prefixed
# with the object type 31001 so that it reads like the NRW field gfkzshh (31001_1000).
BUILDING_CLOSE_SQL = _close_sql("staging.building", _BUILDING_LIST)
BUILDING_OPEN_SQL = f"""
INSERT INTO staging.building
    (source_id, feature_key, valid_from_version_id, category, function, function_code, name,
     below_ground, area_m2, qa_flags, geom)
SELECT %(source)s, f.feature_key, %(version)s,
       CASE c.layer WHEN 'building' THEN f.attributes ->> 'gebnutzbez' ELSE 'Gebäude' END,
       f.attributes ->> 'funktion',
       coalesce(f.attributes ->> 'gfkzshh', '31001_' || (f.attributes ->> 'gebaeudefunktion')),
       f.attributes ->> 'name',
       coalesce(f.attributes ->> 'rellage' = 'Unter der Erdoberfläche'
                OR f.attributes ->> 'lageZurErdoberflaeche' = '1200', false),
       CASE WHEN g.geom IS NOT NULL THEN round(ST_Area(g.geom)::numeric, 2) END,
       array_remove(ARRAY[
           {_GEOMETRY_FLAGS}
       ], NULL),
       g.geom
FROM raw.feature_change c
JOIN raw.feature f
  ON f.version_id = c.version_id AND f.layer = c.layer AND f.feature_key = c.feature_key{_GEOMETRY}
WHERE c.version_id = %(version)s
  AND c.layer IN ({_BUILDING_LIST})
  AND c.change IN ('added', 'changed')
"""  # noqa: S608 (the fragments are constants of this module)
BUILDING_CURRENT_SQL = """
SELECT count(*) FROM staging.building
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
BUILDING_KINDS_SQL = """
SELECT coalesce(category, 'unknown') || CASE WHEN below_ground THEN ' (below ground)' ELSE '' END,
       count(*)
FROM staging.building
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY 1
"""
BUILDING_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.building, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""

PROTECTED_CURRENT_SQL = """
SELECT count(*) FROM staging.protected_area
WHERE source_id = %s AND valid_to_version_id IS NULL
"""
PROTECTED_KINDS_SQL = """
SELECT kind, count(*) FROM staging.protected_area
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY kind
"""
PROTECTED_FLAGS_SQL = """
SELECT flag, count(*)
FROM staging.protected_area, unnest(qa_flags) AS flag
WHERE source_id = %s AND valid_to_version_id IS NULL
GROUP BY flag
"""
