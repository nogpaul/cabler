-- Core: the cost surface, its model, its builds, its tiles and the areas it was asked for.
--
-- The surface is cut into fixed 1 km tiles of the official grid. A tile is built once per model
-- version and data version (a build) and then reused by every area that needs it; its files lie
-- outside the database, read-only, and the database keeps their checksums and figures. Every
-- table is append-only: a new model or new data gives a new build, nothing is overwritten.

CREATE TABLE core.cost_model (
    version    text   PRIMARY KEY CHECK (version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    parameters jsonb  NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE core.cost_build (
    cost_build_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_version text   NOT NULL REFERENCES core.cost_model (version),
    inputs        jsonb  NOT NULL,
    inputs_hash   text   NOT NULL CHECK (inputs_hash ~ '^[0-9a-f]{64}$'),
    folder        text   NOT NULL CHECK (folder ~ '^[0-9]+\.[0-9]+\.[0-9]+_[0-9a-f]{12}$'),
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (model_version, inputs_hash)
);

CREATE TABLE core.cost_tile (
    cost_build_id    bigint  NOT NULL REFERENCES core.cost_build (cost_build_id),
    tile_key         text    NOT NULL CHECK (tile_key ~ '^E[0-9]{4}N[0-9]{4}$'),
    x_min            integer NOT NULL,
    y_min            integer NOT NULL,
    files            jsonb   NOT NULL,
    cells            integer NOT NULL CHECK (cells > 0),
    nodata_share     double precision NOT NULL CHECK (nodata_share BETWEEN 0 AND 1),
    barrier_share    double precision NOT NULL CHECK (barrier_share BETWEEN 0 AND 1),
    passable_share   double precision NOT NULL CHECK (passable_share BETWEEN 0 AND 1),
    cost_min         double precision CHECK (cost_min > 0),
    cost_max         double precision CHECK (cost_max >= cost_min),
    cost_mean        double precision,
    regions          integer NOT NULL CHECK (regions >= 0),
    complexity_mean  double precision CHECK (complexity_mean BETWEEN 0 AND 1),
    terrain_cover    double precision NOT NULL CHECK (terrain_cover BETWEEN 0 AND 1),
    seconds          double precision NOT NULL CHECK (seconds >= 0),
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (cost_build_id, tile_key),
    CHECK ((cost_min IS NULL) = (passable_share = 0))
);

CREATE TABLE core.cost_area (
    cost_area_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cost_build_id bigint  NOT NULL REFERENCES core.cost_build (cost_build_id),
    kind          text    NOT NULL CHECK (kind IN ('site', 'pair', 'box')),
    ref           text    NOT NULL CHECK (btrim(ref) <> ''),
    area_key      text    NOT NULL CHECK (area_key ~ '^[a-z]+_[A-Za-z0-9_.-]+$'),
    x_min         integer NOT NULL,
    y_min         integer NOT NULL,
    x_max         integer NOT NULL,
    y_max         integer NOT NULL,
    inside_share  double precision NOT NULL CHECK (inside_share BETWEEN 0 AND 1),
    tiles         integer NOT NULL CHECK (tiles > 0),
    tiles_built   integer NOT NULL CHECK (tiles_built BETWEEN 0 AND tiles),
    seconds       double precision NOT NULL CHECK (seconds >= 0),
    workers       integer NOT NULL CHECK (workers > 0),
    summary       jsonb   NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK (x_max > x_min AND y_max > y_min)
);
CREATE INDEX cost_area_key_idx ON core.cost_area (area_key, cost_area_id);

CREATE TRIGGER cost_model_append_only BEFORE UPDATE OR DELETE ON core.cost_model
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_model_no_truncate BEFORE TRUNCATE ON core.cost_model
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_build_append_only BEFORE UPDATE OR DELETE ON core.cost_build
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_build_no_truncate BEFORE TRUNCATE ON core.cost_build
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_tile_append_only BEFORE UPDATE OR DELETE ON core.cost_tile
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_tile_no_truncate BEFORE TRUNCATE ON core.cost_tile
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_area_append_only BEFORE UPDATE OR DELETE ON core.cost_area
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER cost_area_no_truncate BEFORE TRUNCATE ON core.cost_area
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
REVOKE UPDATE, DELETE, TRUNCATE
    ON core.cost_model, core.cost_build, core.cost_tile, core.cost_area FROM cabler_app;

COMMENT ON TABLE core.cost_model IS
    'Versions of the cost model: the factor of every land use, designation and line class, the slope steps, the cell and tile sizes; append-only.';
COMMENT ON COLUMN core.cost_model.version IS
    'Version of the model (1.0.0); a version is stored once and never changes.';
COMMENT ON COLUMN core.cost_model.parameters IS
    'Every number of the model as JSON; a different set of numbers needs a new version.';
COMMENT ON COLUMN core.cost_model.created_at IS
    'When the version was first stored.';

COMMENT ON TABLE core.cost_build IS
    'One cost model applied to one state of the input data; its tiles lie in one folder; append-only.';
COMMENT ON COLUMN core.cost_build.cost_build_id IS
    'Identifier of the build.';
COMMENT ON COLUMN core.cost_build.model_version IS
    'The cost model of the build.';
COMMENT ON COLUMN core.cost_build.inputs IS
    'What the build reads: the newest applied snapshot of every vector source, the terrain catalogue state and the own constraints in force.';
COMMENT ON COLUMN core.cost_build.inputs_hash IS
    'SHA-256 of the inputs as sorted JSON; the same model and inputs always give the same build.';
COMMENT ON COLUMN core.cost_build.folder IS
    'Folder of the tiles under data/<env>/cost: the model version and the first 12 characters of the inputs hash.';
COMMENT ON COLUMN core.cost_build.created_at IS
    'When the build was first used.';

COMMENT ON TABLE core.cost_tile IS
    'The 1 km tiles of a build, with the checksums of their files and the figures a router needs (D7); append-only.';
COMMENT ON COLUMN core.cost_tile.cost_build_id IS
    'The build the tile belongs to.';
COMMENT ON COLUMN core.cost_tile.tile_key IS
    'The tile in the official 1 km grid: E and N of its lower left corner in km (E0331N5621).';
COMMENT ON COLUMN core.cost_tile.x_min IS
    'Easting of the lower left corner in EPSG:25832, a multiple of 1000.';
COMMENT ON COLUMN core.cost_tile.y_min IS
    'Northing of the lower left corner in EPSG:25832, a multiple of 1000.';
COMMENT ON COLUMN core.cost_tile.files IS
    'The files of the tile (cost_2m, regions_2m, cost_10m, cost_25m, complexity_100m) with their SHA-256.';
COMMENT ON COLUMN core.cost_tile.cells IS
    'Number of 2 m cells of the tile (250,000 for 1 km).';
COMMENT ON COLUMN core.cost_tile.nodata_share IS
    'Share of the cells without land use: outside the state data.';
COMMENT ON COLUMN core.cost_tile.barrier_share IS
    'Share of the cells that cannot be crossed (buildings, lakes, water protection zone I, own barriers).';
COMMENT ON COLUMN core.cost_tile.passable_share IS
    'Share of the cells a route may use.';
COMMENT ON COLUMN core.cost_tile.cost_min IS
    'Lowest cost of a passable cell; NULL when no cell is passable. The lowest over an area times the straight distance is a safe A* estimate.';
COMMENT ON COLUMN core.cost_tile.cost_max IS
    'Highest cost of a passable cell; NULL when no cell is passable.';
COMMENT ON COLUMN core.cost_tile.cost_mean IS
    'Mean cost of the passable cells; NULL when no cell is passable.';
COMMENT ON COLUMN core.cost_tile.regions IS
    'Number of passable regions in the tile (4-connected); the regions_2m file holds their labels.';
COMMENT ON COLUMN core.cost_tile.complexity_mean IS
    'Mean complexity score of the 100 m blocks of the tile (0 plain to 1 complex).';
COMMENT ON COLUMN core.cost_tile.terrain_cover IS
    'Share of the cells with a terrain height; where it is missing the slope adds nothing.';
COMMENT ON COLUMN core.cost_tile.seconds IS
    'Time the tile took to build.';
COMMENT ON COLUMN core.cost_tile.created_at IS
    'When the tile was built.';

COMMENT ON TABLE core.cost_area IS
    'Every area a cost surface was made for: a benchmark site, a wind unit with its substation, or a drawn box; append-only.';
COMMENT ON COLUMN core.cost_area.cost_area_id IS
    'Identifier of the request.';
COMMENT ON COLUMN core.cost_area.cost_build_id IS
    'The build whose tiles make up the area.';
COMMENT ON COLUMN core.cost_area.kind IS
    'site (an approved benchmark site), pair (a wind unit and its nearest strict substation) or box (drawn corners).';
COMMENT ON COLUMN core.cost_area.ref IS
    'What was asked for: the site profile, the wind unit key or the four corners.';
COMMENT ON COLUMN core.cost_area.area_key IS
    'Name of the folder of the mosaic files of the area.';
COMMENT ON COLUMN core.cost_area.x_min IS
    'West edge in EPSG:25832, snapped to the 1 km grid.';
COMMENT ON COLUMN core.cost_area.y_min IS
    'South edge in EPSG:25832, snapped to the 1 km grid.';
COMMENT ON COLUMN core.cost_area.x_max IS
    'East edge in EPSG:25832, snapped to the 1 km grid.';
COMMENT ON COLUMN core.cost_area.y_max IS
    'North edge in EPSG:25832, snapped to the 1 km grid.';
COMMENT ON COLUMN core.cost_area.inside_share IS
    'Share of the area inside the states of the model; an area below the model limit is refused.';
COMMENT ON COLUMN core.cost_area.tiles IS
    'Number of 1 km tiles of the area.';
COMMENT ON COLUMN core.cost_area.tiles_built IS
    'Tiles built for this request; the others were reused from earlier requests.';
COMMENT ON COLUMN core.cost_area.seconds IS
    'Time the request took.';
COMMENT ON COLUMN core.cost_area.workers IS
    'Number of processes that built tiles.';
COMMENT ON COLUMN core.cost_area.summary IS
    'Figures of the whole area: shares, lowest and highest cost, complexity, seconds per km2.';
COMMENT ON COLUMN core.cost_area.created_at IS
    'When the request finished.';
