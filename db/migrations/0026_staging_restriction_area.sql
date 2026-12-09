-- Staging: areas where a cable route is restricted by water law, and three more BfN area kinds.
--
-- Water protection zones and flood zones are not nature protection: they come from the water
-- authorities, have zones and a legal status of their own, and are kept in their own table. Nature
-- parks, biosphere-reserve zones and national natural monuments come from the same BfN service as
-- the other protected areas and join staging.protected_area. The history convention is the one of
-- the other staging tables: a row is current while valid_to_version_id is NULL.

-- Dates as the water authorities write them: 2019-07-02, 1995/11/10 00:00:00 or 02.07.2019.
CREATE FUNCTION staging.parse_date_any(raw text) RETURNS date
    LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
    AS $$
    DECLARE
        t text := btrim(raw);
    BEGIN
        IF t ~ '^[0-9]{4}[-/][0-9]{2}[-/][0-9]{2}' THEN
            RETURN to_date(left(t, 10), 'YYYY-MM-DD');
        ELSIF t ~ '^[0-9]{2}\.[0-9]{2}\.[0-9]{4}$' THEN
            RETURN to_date(t, 'DD.MM.YYYY');
        END IF;
        RETURN NULL;
    EXCEPTION WHEN others THEN
        RETURN NULL;
    END
    $$;
COMMENT ON FUNCTION staging.parse_date_any(text) IS
    'A date from text such as 2019-07-02, 1995/11/10 00:00:00 or 02.07.2019; NULL for anything else, an impossible date included.';

-- A zone label as delivered (1, 2B, 3A1, Schutzzone III) in Roman numerals (I, IIB, IIIA1, III).
CREATE FUNCTION staging.water_zone(raw text) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$
        SELECT CASE
            WHEN z ~ '^[1-4][A-C]?[0-9]?$' THEN
                (ARRAY['I', 'II', 'III', 'IV'])[left(z, 1)::int] || substr(z, 2)
            WHEN z ~ '^(I|II|III|IV)[A-C]?[0-9]?$' THEN z
        END
        FROM (SELECT upper(regexp_replace(btrim(raw), '^(GEPLANTE )?SCHUTZZONE ', '', 'i')) AS z) s
    $$;
COMMENT ON FUNCTION staging.water_zone(text) IS
    'A water protection zone label (1, 2B, 3A1, Schutzzone III) in Roman numerals (I, IIB, IIIA1, III); NULL when the label is not a numbered zone.';

CREATE TABLE staging.restriction_area (
    restriction_area_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id             text   NOT NULL REFERENCES meta.source (source_id),
    feature_key           text   NOT NULL CHECK (feature_key <> ''),
    valid_from_version_id bigint NOT NULL REFERENCES meta.source_version (version_id),
    valid_to_version_id   bigint REFERENCES meta.source_version (version_id),
    kind                  text   NOT NULL CHECK (kind IN ('water_protection', 'flood_zone')),
    status                text   NOT NULL CHECK (status IN (
        'designated', 'planned', 'provisional', 'determined', 'historical')),
    zone                  text,
    zone_label            text,
    purpose               text   CHECK (purpose IN ('drinking_water', 'spa_water')),
    name                  text,
    authority             text,
    legal_title           text,
    designated            date,
    valid_until           date,
    area_ha               numeric,
    qa_flags              text[] NOT NULL DEFAULT '{}',
    geom                  geometry(MultiPolygon, 25832),
    UNIQUE (source_id, feature_key, valid_from_version_id),
    CHECK (valid_to_version_id IS NULL OR valid_to_version_id > valid_from_version_id)
);
CREATE UNIQUE INDEX restriction_area_current_uq
    ON staging.restriction_area (source_id, feature_key) WHERE valid_to_version_id IS NULL;
CREATE INDEX restriction_area_geom_idx
    ON staging.restriction_area USING gist (geom)
    WHERE valid_to_version_id IS NULL AND geom IS NOT NULL;
CREATE INDEX restriction_area_kind_idx
    ON staging.restriction_area (kind, status) WHERE valid_to_version_id IS NULL;

CREATE VIEW staging.restriction_area_current AS
    SELECT * FROM staging.restriction_area WHERE valid_to_version_id IS NULL;

CREATE FUNCTION staging.restriction_area_as_of(p_source_id text, p_version_id bigint)
    RETURNS SETOF staging.restriction_area
    LANGUAGE sql STABLE
    AS $$
        SELECT * FROM staging.restriction_area
        WHERE source_id = p_source_id
          AND valid_from_version_id <= p_version_id
          AND (valid_to_version_id IS NULL OR valid_to_version_id > p_version_id)
    $$;

-- Three more BfN kinds; a biosphere reserve is delivered as its zones.
ALTER TABLE staging.protected_area DROP CONSTRAINT protected_area_kind_check;
ALTER TABLE staging.protected_area ADD CONSTRAINT protected_area_kind_check CHECK (kind IN (
    'nature_reserve', 'habitat_area', 'bird_area', 'national_park', 'landscape_area',
    'nature_park', 'biosphere_zone', 'natural_monument'));
ALTER TABLE staging.protected_area
    ADD COLUMN zone text CHECK (zone IN ('core', 'buffer', 'transition'));
-- The view was made with SELECT *, which fixed its columns; it gets the new one at the end.
CREATE OR REPLACE VIEW staging.protected_area_current AS
    SELECT * FROM staging.protected_area WHERE valid_to_version_id IS NULL;

COMMENT ON TABLE staging.protected_area IS
    'BfN protected areas of eight kinds, EPSG:25832, one row per area version.';
COMMENT ON COLUMN staging.protected_area.kind IS
    'nature_reserve, habitat_area (FFH), bird_area (SPA), national_park, landscape_area, nature_park, biosphere_zone or natural_monument (Nationales Naturmonument).';
COMMENT ON COLUMN staging.protected_area.zone IS
    'Zone of a biosphere reserve: core (Kernzone), buffer (Pflegezone) or transition (Entwicklungszone); NULL for every other kind.';

COMMENT ON TABLE staging.restriction_area IS
    'Water protection zones and flood zones from the water authorities of the states, EPSG:25832, one row per area version.';
COMMENT ON COLUMN staging.restriction_area.restriction_area_id IS 'Row identifier.';
COMMENT ON COLUMN staging.restriction_area.source_id IS 'Source the area comes from.';
COMMENT ON COLUMN staging.restriction_area.feature_key IS
    'Identifier of the area in its source: the object number or GML id, or the layer and row number where the publisher has none (a new release then re-keys every area of that layer).';
COMMENT ON COLUMN staging.restriction_area.valid_from_version_id IS 'Snapshot in which this version of the area appeared.';
COMMENT ON COLUMN staging.restriction_area.valid_to_version_id IS 'Snapshot in which this version was replaced or removed; NULL while current.';
COMMENT ON COLUMN staging.restriction_area.kind IS 'water_protection (Trinkwasser- or Heilquellenschutzgebiet) or flood_zone (Überschwemmungsgebiet).';
COMMENT ON COLUMN staging.restriction_area.status IS
    'designated (festgesetzt), planned (geplant), provisional (vorläufig gesichert), determined (ermittelt, not yet designated) or historical (Prussian survey).';
COMMENT ON COLUMN staging.restriction_area.zone IS
    'Water protection zone in Roman numerals (I is the strictest, around the well); NULL for flood zones and for labels that are not numbered zones.';
COMMENT ON COLUMN staging.restriction_area.zone_label IS 'Zone as delivered, for example 3A1 or Schutzzone II.';
COMMENT ON COLUMN staging.restriction_area.purpose IS 'drinking_water or spa_water for water protection zones; NULL for flood zones.';
COMMENT ON COLUMN staging.restriction_area.name IS 'Name of the area as delivered.';
COMMENT ON COLUMN staging.restriction_area.authority IS 'Authority responsible for the area, for example BR Köln.';
COMMENT ON COLUMN staging.restriction_area.legal_title IS 'Ordinance that designates the area, or its document, as delivered.';
COMMENT ON COLUMN staging.restriction_area.designated IS 'Date of designation or of the ordinance.';
COMMENT ON COLUMN staging.restriction_area.valid_until IS 'End of validity when the ordinance sets one; NULL for none (placeholders such as 9999-12-31 included).';
COMMENT ON COLUMN staging.restriction_area.area_ha IS 'Computed from the geometry, in hectares.';
COMMENT ON COLUMN staging.restriction_area.qa_flags IS
    'Findings: zone_unknown (a drinking-water zone whose label is not a numbered zone; spa-water zones may be lettered A to D), geometry_missing, geometry_repaired, geometry_empty.';
COMMENT ON COLUMN staging.restriction_area.geom IS 'Outline, MultiPolygon in EPSG:25832.';
COMMENT ON VIEW staging.restriction_area_current IS 'The current version of every restriction area.';
COMMENT ON FUNCTION staging.restriction_area_as_of(text, bigint) IS
    'The restriction areas of a source as they were when the given snapshot had just been applied.';
