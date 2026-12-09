-- Core: constraints a planner draws by hand (in QGIS), with their history.
--
-- Some things that matter for a cable route are in no open dataset: a pipeline the operator knows
-- of, a landowner who refuses, a planned building area, a preferred corridor along a field edge.
-- A planner draws them as polygons with an effect and a reason. Nothing is ever changed or
-- deleted: a constraint that no longer holds is retired (once, with who and why), and a corrected
-- one is drawn anew, so every route can be traced back to the constraints that were in force.

CREATE TABLE core.user_constraint (
    constraint_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    effect         text   NOT NULL CHECK (effect IN ('barrier', 'avoid', 'prefer')),
    factor         numeric CHECK (factor > 0 AND factor <= 1000),
    reason         text   NOT NULL CHECK (btrim(reason) <> ''),
    author         text   NOT NULL CHECK (btrim(author) <> ''),
    created_at     timestamptz NOT NULL DEFAULT now(),
    retired_at     timestamptz,
    retired_by     text,
    retire_reason  text,
    geom           geometry(MultiPolygon, 25832) NOT NULL CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom)),
    -- coalesce: a comparison with NULL is NULL, and a CHECK lets NULL pass
    CHECK (effect = 'barrier' AND factor IS NULL
           OR effect = 'avoid' AND coalesce(factor > 1, false)
           OR effect = 'prefer' AND coalesce(factor < 1, false)),
    CHECK (retired_at IS NULL AND retired_by IS NULL AND retire_reason IS NULL
           OR retired_at IS NOT NULL AND coalesce(btrim(retired_by), '') <> ''
              AND coalesce(btrim(retire_reason), '') <> '')
);
CREATE INDEX user_constraint_geom_idx ON core.user_constraint USING gist (geom) WHERE retired_at IS NULL;

-- An update may only retire a constraint that is in force: it sets the three retire columns and
-- nothing else. The time is the database's, not the client's.
CREATE FUNCTION core.check_user_constraint_update() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.retired_at IS NOT NULL THEN
        RAISE EXCEPTION 'constraint % is retired; draw a new one instead', OLD.constraint_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.constraint_id, NEW.effect, NEW.factor, NEW.reason, NEW.author, NEW.created_at)
           IS DISTINCT FROM
       (OLD.constraint_id, OLD.effect, OLD.factor, OLD.reason, OLD.author, OLD.created_at)
       OR NOT ST_OrderingEquals(NEW.geom, OLD.geom) THEN
        RAISE EXCEPTION 'constraint % cannot be changed; retire it and draw a new one',
            OLD.constraint_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    NEW.retired_at := now();
    RETURN NEW;
END
$$;
CREATE TRIGGER user_constraint_retire_only BEFORE UPDATE ON core.user_constraint
    FOR EACH ROW EXECUTE FUNCTION core.check_user_constraint_update();
CREATE TRIGGER user_constraint_no_delete BEFORE DELETE ON core.user_constraint
    FOR EACH ROW EXECUTE FUNCTION core.refuse_change();
CREATE TRIGGER user_constraint_no_truncate BEFORE TRUNCATE ON core.user_constraint
    FOR EACH STATEMENT EXECUTE FUNCTION core.refuse_change();
REVOKE UPDATE, DELETE, TRUNCATE ON core.user_constraint FROM cabler_app;
GRANT UPDATE (retired_at, retired_by, retire_reason) ON core.user_constraint TO cabler_app;

CREATE VIEW core.user_constraint_current AS
    SELECT constraint_id, effect, factor, reason, author, created_at, geom
    FROM core.user_constraint WHERE retired_at IS NULL;

COMMENT ON TABLE core.user_constraint IS
    'Constraints drawn by a planner: barrier, avoid or prefer areas with a reason; never changed or deleted, only retired.';
COMMENT ON COLUMN core.user_constraint.constraint_id IS 'Row identifier.';
COMMENT ON COLUMN core.user_constraint.effect IS
    'barrier (a route may not enter), avoid (costs more by factor) or prefer (costs less by factor).';
COMMENT ON COLUMN core.user_constraint.factor IS
    'Multiplier of the cost inside the area: above 1 for avoid, below 1 for prefer, NULL for barrier.';
COMMENT ON COLUMN core.user_constraint.reason IS 'Why the constraint exists, in one sentence.';
COMMENT ON COLUMN core.user_constraint.author IS 'Who drew it.';
COMMENT ON COLUMN core.user_constraint.created_at IS 'When it was drawn.';
COMMENT ON COLUMN core.user_constraint.retired_at IS 'When it was retired (set by the database); NULL while in force.';
COMMENT ON COLUMN core.user_constraint.retired_by IS 'Who retired it.';
COMMENT ON COLUMN core.user_constraint.retire_reason IS 'Why it was retired.';
COMMENT ON COLUMN core.user_constraint.geom IS 'Area, MultiPolygon in EPSG:25832; a line feature such as a pipeline is drawn as a narrow polygon.';
COMMENT ON VIEW core.user_constraint_current IS 'The constraints in force.';
COMMENT ON FUNCTION core.check_user_constraint_update() IS
    'Refuses every change of a user constraint except retiring one that is in force; sets the time of retiring.';
