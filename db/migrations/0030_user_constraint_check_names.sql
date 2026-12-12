-- Core: the two table checks of the own constraints get names that say what they check.
--
-- PostgreSQL named them user_constraint_check and user_constraint_check1, so a refused row only
-- said "violates check constraint user_constraint_check". The names now tell the planner which
-- rule the row broke.

ALTER TABLE core.user_constraint RENAME CONSTRAINT user_constraint_check TO factor_fits_effect;
ALTER TABLE core.user_constraint RENAME CONSTRAINT user_constraint_check1 TO retire_complete;

COMMENT ON CONSTRAINT factor_fits_effect ON core.user_constraint IS
    'A barrier has no factor, avoid needs a factor above 1, prefer a factor below 1.';
COMMENT ON CONSTRAINT retire_complete ON core.user_constraint IS
    'A constraint is in force (no retire columns) or retired with time, person and reason.';
