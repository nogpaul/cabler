-- Staging: actual land use (tatsächliche Nutzung) and buildings from the official cadastre (ALKIS).
--
-- Every German state keeps its cadastre in the same AAA data model, so the 26 land-use object types
-- are the same everywhere; only the delivery differs (NRW: one simplified GeoPackage per district
-- with names, Hamburg: NAS-GML with codes). The land use covers every square metre exactly once,
-- which is what a cost surface needs; CORINE (5 ha) and OSM (gaps) stay as cross-checks.

CREATE TABLE staging.land_use_class (
    class_code text PRIMARY KEY CHECK (class_code ~ '^[a-z_]+$'),
    alkis_type text NOT NULL UNIQUE CHECK (alkis_type ~ '^AX_[A-Za-z]+$'),
    name_de    text NOT NULL UNIQUE,
    name_en    text NOT NULL,
    land_group text NOT NULL CHECK (land_group IN ('settlement', 'traffic', 'vegetation', 'water'))
);
INSERT INTO staging.land_use_class (class_code, alkis_type, name_de, name_en, land_group) VALUES
    ('residential', 'AX_Wohnbauflaeche', 'Wohnbaufläche', 'Residential area', 'settlement'),
    ('industrial', 'AX_IndustrieUndGewerbeflaeche', 'Industrie- und Gewerbefläche', 'Industrial and commercial area', 'settlement'),
    ('spoil_heap', 'AX_Halde', 'Halde', 'Spoil heap', 'settlement'),
    ('mining', 'AX_Bergbaubetrieb', 'Bergbaubetrieb', 'Mining site', 'settlement'),
    ('quarry', 'AX_TagebauGrubeSteinbruch', 'Tagebau, Grube, Steinbruch', 'Open-cast mine, pit or quarry', 'settlement'),
    ('mixed_use', 'AX_FlaecheGemischterNutzung', 'Fläche gemischter Nutzung', 'Mixed-use area', 'settlement'),
    ('special_function', 'AX_FlaecheBesondererFunktionalerPraegung', 'Fläche besonderer funktionaler Prägung', 'Area of special function (public, military, utilities)', 'settlement'),
    ('recreation', 'AX_SportFreizeitUndErholungsflaeche', 'Sport-, Freizeit- und Erholungsfläche', 'Sports, leisure and recreation area', 'settlement'),
    ('cemetery', 'AX_Friedhof', 'Friedhof', 'Cemetery', 'settlement'),
    ('road', 'AX_Strassenverkehr', 'Straßenverkehr', 'Road traffic area', 'traffic'),
    ('path', 'AX_Weg', 'Weg', 'Path or farm track', 'traffic'),
    ('square', 'AX_Platz', 'Platz', 'Square or car park', 'traffic'),
    ('railway', 'AX_Bahnverkehr', 'Bahnverkehr', 'Railway area', 'traffic'),
    ('airfield', 'AX_Flugverkehr', 'Flugverkehr', 'Airfield', 'traffic'),
    ('shipping', 'AX_Schiffsverkehr', 'Schiffsverkehr', 'Shipping area', 'traffic'),
    ('agriculture', 'AX_Landwirtschaft', 'Landwirtschaft', 'Agriculture (arable, grassland, orchards)', 'vegetation'),
    ('forest', 'AX_Wald', 'Wald', 'Forest', 'vegetation'),
    ('woodland', 'AX_Gehoelz', 'Gehölz', 'Woody vegetation outside forest', 'vegetation'),
    ('heath', 'AX_Heide', 'Heide', 'Heath', 'vegetation'),
    ('bog', 'AX_Moor', 'Moor', 'Bog', 'vegetation'),
    ('marsh', 'AX_Sumpf', 'Sumpf', 'Marsh', 'vegetation'),
    ('bare_land', 'AX_UnlandVegetationsloseFlaeche', 'Unland/Vegetationslose Fläche', 'Bare or unused land', 'vegetation'),
    ('river', 'AX_Fliessgewaesser', 'Fließgewässer', 'Flowing water (river, stream, ditch)', 'water'),
    ('harbour', 'AX_Hafenbecken', 'Hafenbecken', 'Harbour basin', 'water'),
    ('lake', 'AX_StehendesGewaesser', 'Stehendes Gewässer', 'Standing water (lake, pond)', 'water'),
    ('sea', 'AX_Meer', 'Meer', 'Sea', 'water');

CREATE TABLE staging.land_use (
    land_use_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id             text   NOT NULL REFERENCES meta.source (source_id),
    feature_key           text   NOT NULL CHECK (feature_key <> ''),
    valid_from_version_id bigint NOT NULL REFERENCES meta.source_version (version_id),
    valid_to_version_id   bigint REFERENCES meta.source_version (version_id),
    class_code            text   REFERENCES staging.land_use_class (class_code),
    class_delivered       text,
    detail                text,
    detail_code           text,
    name                  text,
    updated               date,
    area_m2               numeric,
    qa_flags              text[] NOT NULL DEFAULT '{}',
    geom                  geometry(MultiPolygon, 25832),
    UNIQUE (source_id, feature_key, valid_from_version_id),
    CHECK (valid_to_version_id IS NULL OR valid_to_version_id > valid_from_version_id)
);
CREATE UNIQUE INDEX land_use_current_uq
    ON staging.land_use (source_id, feature_key) WHERE valid_to_version_id IS NULL;
CREATE INDEX land_use_geom_idx
    ON staging.land_use USING gist (geom) WHERE valid_to_version_id IS NULL AND geom IS NOT NULL;
CREATE INDEX land_use_class_idx
    ON staging.land_use (class_code) WHERE valid_to_version_id IS NULL;

CREATE VIEW staging.land_use_current AS
    SELECT * FROM staging.land_use WHERE valid_to_version_id IS NULL;

CREATE FUNCTION staging.land_use_as_of(p_source_id text, p_version_id bigint)
    RETURNS SETOF staging.land_use
    LANGUAGE sql STABLE
    AS $$
        SELECT * FROM staging.land_use
        WHERE source_id = p_source_id
          AND valid_from_version_id <= p_version_id
          AND (valid_to_version_id IS NULL OR valid_to_version_id > p_version_id)
    $$;

CREATE TABLE staging.building (
    building_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id             text   NOT NULL REFERENCES meta.source (source_id),
    feature_key           text   NOT NULL CHECK (feature_key <> ''),
    valid_from_version_id bigint NOT NULL REFERENCES meta.source_version (version_id),
    valid_to_version_id   bigint REFERENCES meta.source_version (version_id),
    category              text,
    function              text,
    function_code         text,
    name                  text,
    below_ground          boolean NOT NULL DEFAULT false,
    area_m2               numeric,
    qa_flags              text[] NOT NULL DEFAULT '{}',
    geom                  geometry(MultiPolygon, 25832),
    UNIQUE (source_id, feature_key, valid_from_version_id),
    CHECK (valid_to_version_id IS NULL OR valid_to_version_id > valid_from_version_id)
);
CREATE UNIQUE INDEX building_current_uq
    ON staging.building (source_id, feature_key) WHERE valid_to_version_id IS NULL;
CREATE INDEX building_geom_idx
    ON staging.building USING gist (geom) WHERE valid_to_version_id IS NULL AND geom IS NOT NULL;

CREATE VIEW staging.building_current AS
    SELECT * FROM staging.building WHERE valid_to_version_id IS NULL;

CREATE FUNCTION staging.building_as_of(p_source_id text, p_version_id bigint)
    RETURNS SETOF staging.building
    LANGUAGE sql STABLE
    AS $$
        SELECT * FROM staging.building
        WHERE source_id = p_source_id
          AND valid_from_version_id <= p_version_id
          AND (valid_to_version_id IS NULL OR valid_to_version_id > p_version_id)
    $$;

COMMENT ON TABLE staging.land_use_class IS
    'The 26 object types of actual land use in the AAA model of the German cadastre, with an English name and a group.';
COMMENT ON COLUMN staging.land_use_class.class_code IS 'Short English code of the class, used by the cost model.';
COMMENT ON COLUMN staging.land_use_class.alkis_type IS 'AAA object type, as in the NAS export (AX_Landwirtschaft, ...).';
COMMENT ON COLUMN staging.land_use_class.name_de IS 'German name of the class, as the NRW GeoPackage delivers it in the field nutzart.';
COMMENT ON COLUMN staging.land_use_class.name_en IS 'English name of the class.';
COMMENT ON COLUMN staging.land_use_class.land_group IS 'settlement, traffic, vegetation or water (the four AAA groups).';

COMMENT ON TABLE staging.land_use IS
    'Actual land use from ALKIS (tatsächliche Nutzung), EPSG:25832, one row per polygon version; the polygons of a source cover its area without gaps or overlaps.';
COMMENT ON COLUMN staging.land_use.land_use_id IS 'Row identifier.';
COMMENT ON COLUMN staging.land_use.source_id IS 'Source the polygon comes from.';
COMMENT ON COLUMN staging.land_use.feature_key IS 'Identifier of the polygon in its source: oid (NRW) or GML id (NAS).';
COMMENT ON COLUMN staging.land_use.valid_from_version_id IS 'Snapshot in which this version of the polygon appeared.';
COMMENT ON COLUMN staging.land_use.valid_to_version_id IS 'Snapshot in which this version was replaced or removed; NULL while current.';
COMMENT ON COLUMN staging.land_use.class_code IS 'Land-use class; NULL when the delivered class is not one of the 26 (flagged class_unknown).';
COMMENT ON COLUMN staging.land_use.class_delivered IS 'Class as delivered: the nutzart name (NRW) or the object type (NAS).';
COMMENT ON COLUMN staging.land_use.detail IS 'Finer use as text where the source names it (NRW field bez, for example Ackerland, Grünland, Graben).';
COMMENT ON COLUMN staging.land_use.detail_code IS 'Finer use as an AAA code where the source gives a code (NAS funktion or vegetationsmerkmal).';
COMMENT ON COLUMN staging.land_use.name IS 'Name of the area, for example of a river or road, where the source has one.';
COMMENT ON COLUMN staging.land_use.updated IS 'Date of the last update (NRW aktualit) or the start of the object version (NAS).';
COMMENT ON COLUMN staging.land_use.area_m2 IS 'Computed from the geometry, in square metres.';
COMMENT ON COLUMN staging.land_use.qa_flags IS 'Findings: class_unknown, geometry_missing, geometry_repaired, geometry_empty.';
COMMENT ON COLUMN staging.land_use.geom IS 'Outline, MultiPolygon in EPSG:25832.';
COMMENT ON VIEW staging.land_use_current IS 'The current version of every land-use polygon.';
COMMENT ON FUNCTION staging.land_use_as_of(text, bigint) IS
    'The land-use polygons of a source as they were when the given snapshot had just been applied.';

COMMENT ON TABLE staging.building IS
    'Buildings and other structures from ALKIS, EPSG:25832, one row per outline version.';
COMMENT ON COLUMN staging.building.building_id IS 'Row identifier.';
COMMENT ON COLUMN staging.building.source_id IS 'Source the outline comes from.';
COMMENT ON COLUMN staging.building.feature_key IS 'Identifier of the outline in its source: oid (NRW) or GML id (NAS).';
COMMENT ON COLUMN staging.building.valid_from_version_id IS 'Snapshot in which this version of the outline appeared.';
COMMENT ON COLUMN staging.building.valid_to_version_id IS 'Snapshot in which this version was replaced or removed; NULL while current.';
COMMENT ON COLUMN staging.building.category IS 'Kind of structure: Gebäude, Bauteil, Turm, Sonstiges Bauwerk ... (NRW gebnutzbez); building for NAS buildings.';
COMMENT ON COLUMN staging.building.function IS 'Use of the building as text where the source names it (NRW funktion, for example Wohngebäude).';
COMMENT ON COLUMN staging.building.function_code IS 'Use of the building as an AAA code where the source gives a code (NAS gebaeudefunktion).';
COMMENT ON COLUMN staging.building.name IS 'Name of the building, where the source has one.';
COMMENT ON COLUMN staging.building.below_ground IS 'True for a structure that lies below the ground (an underground car park), which does not block the surface.';
COMMENT ON COLUMN staging.building.area_m2 IS 'Computed from the geometry, in square metres.';
COMMENT ON COLUMN staging.building.qa_flags IS 'Findings: geometry_missing, geometry_repaired, geometry_empty.';
COMMENT ON COLUMN staging.building.geom IS 'Outline, MultiPolygon in EPSG:25832.';
COMMENT ON VIEW staging.building_current IS 'The current version of every building outline.';
COMMENT ON FUNCTION staging.building_as_of(text, bigint) IS
    'The building outlines of a source as they were when the given snapshot had just been applied.';
