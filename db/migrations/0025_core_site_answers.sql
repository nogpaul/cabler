-- Core: answers to the review of the benchmark sites.
--
-- An approval from an earlier survey still counts. While a profile has an approved site, no other
-- candidate is proposed, even when the approved square is no longer a candidate of the newest
-- survey; such a square can still be vetoed (cabler.sites.record_decision). The proposals follow
-- the newest survey of any rules version, which is said in the description; one rules version is
-- in use. The description of the files of a package now names what is recorded.

CREATE OR REPLACE VIEW core.site_proposal AS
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
               EXISTS (
                   SELECT 1 FROM core.site_decision_current a
                   WHERE a.profile = c.profile AND a.decision = 'approved'
               ) AS profile_approved,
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

COMMENT ON VIEW core.site_proposal IS
    'The candidates of the newest survey (of any rules version) with their decision and status: approved, vetoed, proposed or waiting.';
COMMENT ON COLUMN core.site_proposal.status IS
    'approved or vetoed by a person; proposed: the best candidate that is not vetoed, of a profile without an approved site in any survey; waiting: the others.';
COMMENT ON COLUMN core.site_package.files IS
    'site.gpkg and terrain.tif with their size in bytes and SHA-256; the manifest is in manifest_sha256, and SHA256SUMS lists all three.';
