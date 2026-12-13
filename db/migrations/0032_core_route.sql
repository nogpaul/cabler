-- Core: least-cost routes over the cost surface and the start and end points they were asked for.
--
-- A route run is one search on one cost build at one resolution; the test pairs of the benchmark
-- sites are chosen once by a stored rule and then reused by every run. Both tables are
-- append-only: a new search is a new row, nothing is overwritten.

CREATE TABLE core.route_pair (
    route_pair_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile        text    NOT NULL CHECK (btrim(profile) <> ''),
    rule           text    NOT NULL CHECK (btrim(rule) <> ''),
    ordinal        integer NOT NULL CHECK (ordinal >= 1),
    origin         text    NOT NULL CHECK (origin IN ('wind_unit', 'random')),
    unit_key       text,
    substation_key text,
    start_geom     geometry(Point, 25832) NOT NULL,
    goal_geom      geometry(Point, 25832) NOT NULL,
    distance_m     double precision NOT NULL CHECK (distance_m > 0),
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (profile, rule, ordinal),
    CHECK ((origin = 'wind_unit') = (unit_key IS NOT NULL AND substation_key IS NOT NULL))
);

CREATE TABLE core.route_run (
    route_run_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cost_build_id bigint  NOT NULL REFERENCES core.cost_build (cost_build_id),
    request       text    NOT NULL CHECK (btrim(request) <> ''),
    route_pair_id bigint  REFERENCES core.route_pair (route_pair_id),
    resolution    text    NOT NULL CHECK (resolution IN ('1', '2', '10', '25', 'hybrid')),
    method        text    NOT NULL CHECK (
        method IN ('astar', 'dijkstra', 'sa_cost_distance', 'sa_distance_accumulation')
    ),
    variant       text    NOT NULL DEFAULT '',
    start_geom    geometry(Point, 25832) NOT NULL,
    goal_geom     geometry(Point, 25832) NOT NULL,
    start_snap_m  double precision NOT NULL CHECK (start_snap_m >= 0),
    goal_snap_m   double precision NOT NULL CHECK (goal_snap_m >= 0),
    reachable     boolean NOT NULL,
    cost          double precision CHECK (cost > 0),
    cost_2m       double precision CHECK (cost_2m > 0),
    blocked_2m    integer CHECK (blocked_2m >= 0),
    length_m      double precision CHECK (length_m > 0),
    explored      bigint  NOT NULL CHECK (explored >= 0),
    grid_cells    bigint  NOT NULL CHECK (grid_cells > 0),
    allowed_cells bigint  NOT NULL CHECK (allowed_cells BETWEEN 0 AND grid_cells),
    corridor      jsonb   NOT NULL DEFAULT '{}',
    seconds       double precision NOT NULL CHECK (seconds >= 0),
    geom          geometry(LineString, 25832),
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK (reachable = (geom IS NOT NULL)),
    CHECK (reachable = (cost IS NOT NULL)),
    CHECK ((cost_2m IS NULL) = (blocked_2m IS NULL))
);
CREATE INDEX route_run_pair_idx ON core.route_run (route_pair_id, route_run_id);
CREATE INDEX route_run_request_idx ON core.route_run (request, route_run_id);

CREATE TRIGGER route_pair_append_only BEFORE UPDATE OR DELETE ON core.route_pair
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER route_pair_no_truncate BEFORE TRUNCATE ON core.route_pair
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER route_run_append_only BEFORE UPDATE OR DELETE ON core.route_run
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER route_run_no_truncate BEFORE TRUNCATE ON core.route_run
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
REVOKE UPDATE, DELETE, TRUNCATE ON core.route_pair, core.route_run FROM cabler_app;

COMMENT ON TABLE core.route_pair IS
    'Start and end points of the test routes of a benchmark site, chosen once by a stored rule; append-only.';
COMMENT ON COLUMN core.route_pair.route_pair_id IS 'Number of the pair.';
COMMENT ON COLUMN core.route_pair.profile IS 'Benchmark site profile the pair belongs to.';
COMMENT ON COLUMN core.route_pair.rule IS 'Version of the rule that chose the pairs; the same rule on the same data gives the same pairs.';
COMMENT ON COLUMN core.route_pair.ordinal IS 'Place of the pair in the set of its site and rule (1, 2, ...).';
COMMENT ON COLUMN core.route_pair.origin IS 'wind_unit: a real wind unit and its nearest strict substation; random: seeded random points.';
COMMENT ON COLUMN core.route_pair.unit_key IS 'Wind unit key (MaStR) for a real pair, otherwise empty.';
COMMENT ON COLUMN core.route_pair.substation_key IS 'Substation key (OSM) for a real pair, otherwise empty.';
COMMENT ON COLUMN core.route_pair.start_geom IS 'Start point (EPSG:25832).';
COMMENT ON COLUMN core.route_pair.goal_geom IS 'End point (EPSG:25832).';
COMMENT ON COLUMN core.route_pair.distance_m IS 'Straight-line distance between start and end in metres.';
COMMENT ON COLUMN core.route_pair.created_at IS 'When the pair was chosen.';

COMMENT ON TABLE core.route_run IS
    'One least-cost search on one cost build at one resolution, with its route and measurements; append-only.';
COMMENT ON COLUMN core.route_run.route_run_id IS 'Number of the run.';
COMMENT ON COLUMN core.route_run.cost_build_id IS 'Cost build (model and data version) the route was searched on.';
COMMENT ON COLUMN core.route_run.request IS 'What was asked for: pair:<wind unit key> or study:<profile>:<pair ordinal>.';
COMMENT ON COLUMN core.route_run.route_pair_id IS 'Test pair of a benchmark site, or empty for a wind unit request.';
COMMENT ON COLUMN core.route_run.resolution IS 'Cell size searched (1, 2, 10, 25 m) or hybrid (25 m route, then 2 m inside its corridor).';
COMMENT ON COLUMN core.route_run.method IS 'astar (with the estimate), dijkstra (without it, to measure what the estimate saves), or a Spatial Analyst tool of the benchmark: sa_cost_distance, sa_distance_accumulation.';
COMMENT ON COLUMN core.route_run.variant IS 'Empty for the cost model as built; otherwise the change tried, such as forest x2 in the sensitivity check.';
COMMENT ON COLUMN core.route_run.start_geom IS 'Start point as asked for (EPSG:25832).';
COMMENT ON COLUMN core.route_run.goal_geom IS 'End point as asked for (EPSG:25832).';
COMMENT ON COLUMN core.route_run.start_snap_m IS 'Distance in metres from the start point to the passable cell the route starts in.';
COMMENT ON COLUMN core.route_run.goal_snap_m IS 'Distance in metres from the end point to the passable cell the route ends in.';
COMMENT ON COLUMN core.route_run.reachable IS 'Whether a route exists between the two cells within the cells allowed.';
COMMENT ON COLUMN core.route_run.cost IS 'Accumulated cost of the route on the grid it was searched on (1 = one metre of farmland).';
COMMENT ON COLUMN core.route_run.cost_2m IS 'Cost of the same route line on the 2 m surface, cells that cannot be crossed counted at the cap; makes resolutions comparable.';
COMMENT ON COLUMN core.route_run.blocked_2m IS 'Number of 2 m cells on the route line that cannot be crossed (0 for a route searched at 2 m).';
COMMENT ON COLUMN core.route_run.length_m IS 'Length of the route in metres.';
COMMENT ON COLUMN core.route_run.explored IS 'Cells the search took from its queue: the work it did.';
COMMENT ON COLUMN core.route_run.grid_cells IS 'Cells of the grid searched.';
COMMENT ON COLUMN core.route_run.allowed_cells IS 'Cells the search was allowed to enter: the corridor for hybrid, the whole grid otherwise.';
COMMENT ON COLUMN core.route_run.corridor IS 'Corridor parameters and the widenings needed (hybrid only).';
COMMENT ON COLUMN core.route_run.seconds IS 'Time of the search in seconds, without reading the grid.';
COMMENT ON COLUMN core.route_run.geom IS 'The route through the centres of its cells (EPSG:25832); empty when unreachable.';
COMMENT ON COLUMN core.route_run.created_at IS 'When the run was made.';
