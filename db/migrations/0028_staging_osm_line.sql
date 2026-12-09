-- Staging: roads, railways and waterways from OpenStreetMap, as lines with their class.
--
-- The areas of roads, railways and waters come from the cadastre (staging.land_use). What the
-- cadastre does not say in this form is the class of a road (motorway or farm track), whether a
-- line runs on a bridge or in a tunnel, and where small streams and ditches run; the cost of a
-- crossing depends on exactly that. Only OSM ways are kept (no points, no areas).

CREATE TABLE staging.osm_line_feature (
    feature_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id             text   NOT NULL REFERENCES meta.source (source_id),
    osm_key               text   NOT NULL CHECK (osm_key ~ '^w[0-9]+$'),
    valid_from_version_id bigint NOT NULL REFERENCES meta.source_version (version_id),
    valid_to_version_id   bigint REFERENCES meta.source_version (version_id),
    kind                  text   NOT NULL CHECK (kind IN ('road', 'railway', 'waterway')),
    class                 text   NOT NULL,
    name                  text,
    ref                   text,
    bridge                boolean NOT NULL DEFAULT false,
    tunnel                boolean NOT NULL DEFAULT false,
    level                 smallint,
    length_m              numeric,
    qa_flags              text[] NOT NULL DEFAULT '{}',
    osm_version           integer,
    osm_timestamp         timestamptz,
    geom                  geometry(Geometry, 25832) NOT NULL,
    UNIQUE (source_id, osm_key, valid_from_version_id),
    CHECK (valid_to_version_id IS NULL OR valid_to_version_id > valid_from_version_id)
);
CREATE UNIQUE INDEX osm_line_feature_current_uq
    ON staging.osm_line_feature (source_id, osm_key) WHERE valid_to_version_id IS NULL;
CREATE INDEX osm_line_feature_geom_idx
    ON staging.osm_line_feature USING gist (geom) WHERE valid_to_version_id IS NULL;
CREATE INDEX osm_line_feature_kind_idx
    ON staging.osm_line_feature (kind, class) WHERE valid_to_version_id IS NULL;

CREATE VIEW staging.osm_line_current AS
    SELECT * FROM staging.osm_line_feature WHERE valid_to_version_id IS NULL;

CREATE FUNCTION staging.osm_line_as_of(p_source_id text, p_version_id bigint)
    RETURNS SETOF staging.osm_line_feature
    LANGUAGE sql STABLE
    AS $$
        SELECT * FROM staging.osm_line_feature
        WHERE source_id = p_source_id
          AND valid_from_version_id <= p_version_id
          AND (valid_to_version_id IS NULL OR valid_to_version_id > p_version_id)
    $$;

COMMENT ON TABLE staging.osm_line_feature IS
    'Roads, railways and waterways from OpenStreetMap as lines (ways), EPSG:25832, one row per way version.';
COMMENT ON COLUMN staging.osm_line_feature.feature_id IS 'Row identifier.';
COMMENT ON COLUMN staging.osm_line_feature.source_id IS 'Source the way comes from.';
COMMENT ON COLUMN staging.osm_line_feature.osm_key IS 'OSM way id with the prefix w.';
COMMENT ON COLUMN staging.osm_line_feature.valid_from_version_id IS 'Snapshot in which this version of the way appeared.';
COMMENT ON COLUMN staging.osm_line_feature.valid_to_version_id IS 'Snapshot in which this version was replaced or removed; NULL while current.';
COMMENT ON COLUMN staging.osm_line_feature.kind IS 'road (tag highway), railway or waterway; a way with several of these tags counts as the first of them.';
COMMENT ON COLUMN staging.osm_line_feature.class IS 'Value of the tag that gave the kind, for example motorway, track, rail, tram, river or ditch.';
COMMENT ON COLUMN staging.osm_line_feature.name IS 'OSM name.';
COMMENT ON COLUMN staging.osm_line_feature.ref IS 'OSM ref, for example A 4 or L 264.';
COMMENT ON COLUMN staging.osm_line_feature.bridge IS 'True when the way runs on a bridge (tag bridge other than no).';
COMMENT ON COLUMN staging.osm_line_feature.tunnel IS 'True when the way runs in a tunnel or culvert (tag tunnel other than no).';
COMMENT ON COLUMN staging.osm_line_feature.level IS 'OSM layer tag (vertical order); NULL when absent or not a whole number.';
COMMENT ON COLUMN staging.osm_line_feature.length_m IS 'Length of the way in metres, from the geometry.';
COMMENT ON COLUMN staging.osm_line_feature.qa_flags IS 'Findings: level_unparsable, geometry_repaired.';
COMMENT ON COLUMN staging.osm_line_feature.osm_version IS 'Version number of the way in OSM.';
COMMENT ON COLUMN staging.osm_line_feature.osm_timestamp IS 'Time of the last edit of the way in OSM.';
COMMENT ON COLUMN staging.osm_line_feature.geom IS 'Line (or repaired geometry) in EPSG:25832.';
COMMENT ON VIEW staging.osm_line_current IS 'The current version of every OSM road, railway and waterway.';
COMMENT ON FUNCTION staging.osm_line_as_of(text, bigint) IS
    'The OSM lines of a source as they were when the given snapshot had just been applied.';
