-- Core: benchmark sites, chosen by stored rules and approved or vetoed by a person.
--
-- A site survey scores 10 km squares of the states and keeps, per profile (for example farmland
-- in NRW), a ranked list of candidates that do not overlap. The rules are a row of their own,
-- keyed by version, as for the wind units. A person approves or vetoes a candidate; a decision
-- follows the square (profile and key) across surveys, a veto moves the proposal to the next
-- candidate, and a profile has at most one approved site. Every package made of an approved site
-- is recorded with the checksums of its files. Rules, surveys, decisions and packages are
-- append-only: for the application role by privilege, for every role by trigger.

CREATE TABLE core.site_rule_set (
    version    text   PRIMARY KEY CHECK (version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    parameters jsonb  NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE core.site_run (
    site_run_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rules_version   text   NOT NULL REFERENCES core.site_rule_set (version),
    source_versions jsonb  NOT NULL,
    counts          jsonb  NOT NULL,
    content_hash    text   NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    isolation       text   NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- The squares a survey examined for a profile, in the order it examined them. A candidate passed
-- every limit and has a rank; a rejected square names the limits it failed.
CREATE TABLE core.site_candidate (
    site_run_id   bigint  NOT NULL REFERENCES core.site_run (site_run_id),
    profile       text    NOT NULL CHECK (profile ~ '^[a-z][a-z0-9_]*$'),
    site_key      text    NOT NULL CHECK (site_key ~ '^E[0-9]{4}N[0-9]{4}_[0-9]+k$'),
    examined      integer NOT NULL CHECK (examined > 0),
    rank          integer CHECK (rank > 0),
    failed        text[]  NOT NULL,
    state_key     text    NOT NULL,
    inside_share  numeric NOT NULL,
    artificial    numeric NOT NULL,
    agricultural  numeric NOT NULL,
    forest        numeric NOT NULL,
    water         numeric NOT NULL,
    wind_units    integer NOT NULL CHECK (wind_units >= 0),
    substations   integer NOT NULL CHECK (substations >= 0),
    protected     numeric NOT NULL,
    parcels       integer NOT NULL CHECK (parcels >= 0),
    relief_m      numeric,
    terrain_cover numeric NOT NULL,
    geom          geometry(Polygon, 25832) NOT NULL,
    PRIMARY KEY (site_run_id, profile, site_key),
    UNIQUE (site_run_id, profile, examined),
    CHECK ((rank IS NULL) = (cardinality(failed) > 0))
);

CREATE TABLE core.site_decision (
    decision_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile                text   NOT NULL,
    site_key               text   NOT NULL,
    decision               text   NOT NULL CHECK (decision IN ('approved', 'vetoed')),
    reason                 text   NOT NULL CHECK (btrim(reason) <> ''),
    reviewer               text   NOT NULL CHECK (btrim(reviewer) <> ''),
    site_run_id            bigint NOT NULL REFERENCES core.site_run (site_run_id),
    supersedes_decision_id bigint REFERENCES core.site_decision (decision_id),
    decided_at             timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (site_run_id, profile, site_key)
        REFERENCES core.site_candidate (site_run_id, profile, site_key)
);
CREATE INDEX site_decision_subject_idx ON core.site_decision (profile, site_key, decision_id DESC);

-- Decisions about the squares of one profile are taken one at a time: a decision replaces the
-- newest one about its square (or is the first), and an approval is refused while another square
-- of the profile is approved.
CREATE FUNCTION core.check_site_decision() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    newest bigint;
    other  text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('site/' || NEW.profile, 0));
    SELECT max(decision_id) INTO newest FROM core.site_decision
    WHERE profile = NEW.profile AND site_key = NEW.site_key;
    IF NEW.supersedes_decision_id IS DISTINCT FROM newest THEN
        RAISE EXCEPTION 'a decision about %/% must replace the newest one (%), not %',
            NEW.profile, NEW.site_key, newest, NEW.supersedes_decision_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.decision = 'approved' THEN
        SELECT d.site_key INTO other
        FROM (SELECT DISTINCT ON (site_key) site_key, decision FROM core.site_decision
              WHERE profile = NEW.profile ORDER BY site_key, decision_id DESC) d
        WHERE d.decision = 'approved' AND d.site_key <> NEW.site_key
        LIMIT 1;
        IF other IS NOT NULL THEN
            RAISE EXCEPTION 'profile % already has an approved site (%); veto it first',
                NEW.profile, other
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER site_decision_chain BEFORE INSERT ON core.site_decision
    FOR EACH ROW EXECUTE FUNCTION core.check_site_decision();

CREATE TABLE core.site_package (
    package_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    decision_id     bigint NOT NULL REFERENCES core.site_decision (decision_id),
    profile         text   NOT NULL,
    site_key        text   NOT NULL,
    folder          text   NOT NULL,
    manifest_sha256 text   NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    files           jsonb  NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER site_rule_set_append_only BEFORE UPDATE OR DELETE ON core.site_rule_set
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_rule_set_no_truncate BEFORE TRUNCATE ON core.site_rule_set
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_run_append_only BEFORE UPDATE OR DELETE ON core.site_run
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_run_no_truncate BEFORE TRUNCATE ON core.site_run
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_candidate_append_only BEFORE UPDATE OR DELETE ON core.site_candidate
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_candidate_no_truncate BEFORE TRUNCATE ON core.site_candidate
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_decision_append_only BEFORE UPDATE OR DELETE ON core.site_decision
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_decision_no_truncate BEFORE TRUNCATE ON core.site_decision
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_package_append_only BEFORE UPDATE OR DELETE ON core.site_package
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER site_package_no_truncate BEFORE TRUNCATE ON core.site_package
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
REVOKE UPDATE, DELETE, TRUNCATE
    ON core.site_rule_set, core.site_run, core.site_candidate, core.site_decision, core.site_package
    FROM cabler_app;

CREATE VIEW core.site_decision_current AS
    SELECT DISTINCT ON (profile, site_key) *
    FROM core.site_decision
    ORDER BY profile, site_key, decision_id DESC;

-- The candidates of the newest survey with the current decision about each and what follows from
-- it: the approved site of a profile, or else the best candidate that is not vetoed (proposed).
CREATE VIEW core.site_proposal AS
    WITH c AS (
        SELECT c.site_run_id, c.profile, c.site_key, c.rank, c.state_key, c.inside_share,
               c.artificial, c.agricultural, c.forest, c.water, c.wind_units, c.substations,
               c.protected, c.parcels, c.relief_m, c.terrain_cover, c.geom,
               d.decision_id, d.decision, d.reviewer, d.reason AS decision_reason
        FROM core.site_candidate c
        LEFT JOIN core.site_decision_current d
               ON d.profile = c.profile AND d.site_key = c.site_key
        WHERE c.site_run_id = (SELECT max(site_run_id) FROM core.site_run) AND c.rank IS NOT NULL
    ), s AS (
        SELECT c.*,
               coalesce(bool_or(c.decision = 'approved') OVER (PARTITION BY c.profile), false)
                   AS profile_approved,
               min(c.rank) FILTER (WHERE c.decision IS DISTINCT FROM 'vetoed')
                   OVER (PARTITION BY c.profile) AS first_open
        FROM c
    )
    SELECT site_run_id, profile, site_key, rank,
           CASE WHEN decision = 'approved' THEN 'approved'
                WHEN decision = 'vetoed' THEN 'vetoed'
                WHEN NOT profile_approved AND rank = first_open THEN 'proposed'
                ELSE 'waiting' END AS status,
           decision_id, reviewer, decision_reason, state_key, inside_share, artificial,
           agricultural, forest, water, wind_units, substations, protected, parcels, relief_m,
           terrain_cover, geom
    FROM s;

COMMENT ON TABLE core.site_rule_set IS
    'Numbered rules of the site surveys: profiles, limits, sizes and sources. A version is never changed.';
COMMENT ON COLUMN core.site_rule_set.version IS
    'Version of the rules (major.minor.patch); the key that every survey names.';
COMMENT ON COLUMN core.site_rule_set.parameters IS
    'Every parameter of the rules except the version: grid, square size, margin, profiles with their limits, sources.';
COMMENT ON COLUMN core.site_rule_set.created_at IS 'When the version was first used.';

COMMENT ON TABLE core.site_run IS
    'One site survey: the rules used, the inputs read and a hash of the squares it examined.';
COMMENT ON COLUMN core.site_run.site_run_id IS 'Identifier of the survey.';
COMMENT ON COLUMN core.site_run.rules_version IS
    'The version of the rules the survey used; its parameters are in core.site_rule_set.';
COMMENT ON COLUMN core.site_run.source_versions IS
    'The inputs the survey read: the newest snapshot of every source, the substation build and the wind unit build.';
COMMENT ON COLUMN core.site_run.counts IS
    'Summary counts: grid cells per state, squares that passed the first limits, squares examined, candidates per profile.';
COMMENT ON COLUMN core.site_run.content_hash IS
    'SHA-256 over the examined squares without database-generated numbers; a survey of the same data must give the same hash.';
COMMENT ON COLUMN core.site_run.isolation IS
    'The transaction isolation level of the survey: repeatable read means that every input was read from one snapshot.';
COMMENT ON COLUMN core.site_run.created_at IS 'When the survey was made.';

COMMENT ON TABLE core.site_candidate IS
    'The squares a survey examined for each profile, with their measurements; ranked candidates and rejected squares.';
COMMENT ON COLUMN core.site_candidate.site_run_id IS 'The survey the square belongs to.';
COMMENT ON COLUMN core.site_candidate.profile IS
    'The kind of site the square was examined for, for example nrw_farmland; defined in the rules.';
COMMENT ON COLUMN core.site_candidate.site_key IS
    'The square: E and N give its south-west corner in kilometres (EPSG:25832), the suffix its side, for example E0350N5700_10k.';
COMMENT ON COLUMN core.site_candidate.examined IS
    'Position in the order of examination: by the ranking measurement of the profile, best first.';
COMMENT ON COLUMN core.site_candidate.rank IS
    'Rank among the candidates of the profile, 1 best; NULL for a rejected square.';
COMMENT ON COLUMN core.site_candidate.failed IS
    'The limits of the profile the square failed, for example relief_m<150; empty for a candidate.';
COMMENT ON COLUMN core.site_candidate.state_key IS 'Two-digit key of the state the square lies in.';
COMMENT ON COLUMN core.site_candidate.inside_share IS
    'Share of the square inside the state (0 to 1), from the district boundaries.';
COMMENT ON COLUMN core.site_candidate.artificial IS
    'Share of the square covered by artificial surfaces (CORINE 1xx), 0 to 1.';
COMMENT ON COLUMN core.site_candidate.agricultural IS
    'Share of the square covered by agricultural areas (CORINE 2xx), 0 to 1.';
COMMENT ON COLUMN core.site_candidate.forest IS
    'Share of the square covered by forest (CORINE 311, 312, 313), 0 to 1.';
COMMENT ON COLUMN core.site_candidate.water IS
    'Share of the square covered by wetlands and water bodies (CORINE 4xx, 5xx), 0 to 1.';
COMMENT ON COLUMN core.site_candidate.wind_units IS
    'Wind units of the strict scenario (newest wind unit build) inside the square.';
COMMENT ON COLUMN core.site_candidate.substations IS
    'Substations of the strict scenario (newest substation build) inside the square.';
COMMENT ON COLUMN core.site_candidate.protected IS
    'Share of the square inside at least one protected area, 0 to 1.';
COMMENT ON COLUMN core.site_candidate.parcels IS 'Number of current parcels that touch the square.';
COMMENT ON COLUMN core.site_candidate.relief_m IS
    'Difference between the 95th and the 5th percentile of the terrain height in the square, in metres, from 10 m means of the 1 m model; NULL without terrain.';
COMMENT ON COLUMN core.site_candidate.terrain_cover IS
    'Share of the square with terrain heights (tiles present and values not no-data), 0 to 1.';
COMMENT ON COLUMN core.site_candidate.geom IS 'The square in EPSG:25832.';

COMMENT ON TABLE core.site_decision IS
    'Decisions of people about candidate sites. Append-only: a change of mind is a new row.';
COMMENT ON COLUMN core.site_decision.decision_id IS 'Identifier of the decision.';
COMMENT ON COLUMN core.site_decision.profile IS 'The profile of the square.';
COMMENT ON COLUMN core.site_decision.site_key IS
    'The square; a decision follows the square across surveys.';
COMMENT ON COLUMN core.site_decision.decision IS
    'approved: the site is used; vetoed: it is not, and the next candidate is proposed.';
COMMENT ON COLUMN core.site_decision.reason IS 'Why the person decided so, in words.';
COMMENT ON COLUMN core.site_decision.reviewer IS 'Who decided.';
COMMENT ON COLUMN core.site_decision.site_run_id IS 'The survey whose candidate the person looked at.';
COMMENT ON COLUMN core.site_decision.supersedes_decision_id IS
    'The decision this one replaces; NULL for the first decision about the square.';
COMMENT ON COLUMN core.site_decision.decided_at IS 'When the decision was recorded.';

COMMENT ON TABLE core.site_package IS
    'Packages made of approved sites: where they were written and the checksums of their files.';
COMMENT ON COLUMN core.site_package.package_id IS 'Identifier of the package.';
COMMENT ON COLUMN core.site_package.decision_id IS 'The approval the package was made from.';
COMMENT ON COLUMN core.site_package.profile IS 'The profile of the site.';
COMMENT ON COLUMN core.site_package.site_key IS 'The square of the site.';
COMMENT ON COLUMN core.site_package.folder IS
    'Folder of the package, relative to the data folder of the environment.';
COMMENT ON COLUMN core.site_package.manifest_sha256 IS 'SHA-256 of the manifest.json of the package.';
COMMENT ON COLUMN core.site_package.files IS
    'Every file of the package with its size in bytes and its SHA-256.';
COMMENT ON COLUMN core.site_package.created_at IS 'When the package was written.';

COMMENT ON FUNCTION core.check_site_decision() IS
    'Trigger function: a site decision must replace the newest one about its square, and a profile has at most one approved site.';

COMMENT ON VIEW core.site_decision_current IS 'The newest decision about every square that has one.';
COMMENT ON VIEW core.site_proposal IS
    'The candidates of the newest survey with their decision and status: approved, vetoed, proposed or waiting.';
COMMENT ON COLUMN core.site_proposal.site_run_id IS 'The survey of the candidate: always the newest one.';
COMMENT ON COLUMN core.site_proposal.profile IS
    'The kind of site the square was examined for, for example nrw_farmland; defined in the rules.';
COMMENT ON COLUMN core.site_proposal.site_key IS
    'The square: E and N give its south-west corner in kilometres (EPSG:25832), the suffix its side, for example E0331N5621_10k.';
COMMENT ON COLUMN core.site_proposal.status IS
    'approved or vetoed by a person; proposed: the best candidate of a profile without an approved site that is not vetoed; waiting: the others.';
COMMENT ON COLUMN core.site_proposal.decision_id IS
    'The current decision about the square; NULL when there is none.';
COMMENT ON COLUMN core.site_proposal.decision_reason IS 'Why the person decided so, in words.';
