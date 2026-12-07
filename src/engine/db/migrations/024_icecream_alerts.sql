-- The rows Icecream reads: one for each Grafana alert of a run, kept beside the run. Revisions
-- 001-023 are unchanged.
--
-- run_icecream_alerts is written in the run's own transaction (persist_run), so a run and its
-- rows are stored together or not at all, and a rerun replaces them. No row is written here:
-- past runs are filled from their stored findings by the same mapping the run uses.
--
-- alert_id is the SHA-256 of schema, application and key_field joined by the unit separator
-- (x1F), so the key is short however long key_field is. application, key_field and rule_uid
-- keep the binary collation (migrations 015-017): "Disk" and "disk" stay two alerts and a rule
-- uid keeps its case. No index names key_field.
--
-- problem_mask holds one bit for each problem: 1 heartbeat, 2 generic message, 4 critical with no
-- runbook, 8 stuck, 16 flapping, 32 hidden in a panel. checked is true when the model assessed
-- the alert. cycles and active_seconds are NULL for a past run, which did not keep them.
--
-- The views show a published week that has not been withdrawn, as portal_reviews does
-- (migration 020): icecream_alerts holds its rows and icecream_weeks lists the weeks. None of
-- it reaches the portal: the table and both views are denied to alerts_bi_reader, as migration
-- 023 does for the team tables, and none is named portal_*.
CREATE TABLE run_icecream_alerts (
    run_id          NVARCHAR(64)   NOT NULL,
    alert_id        BINARY(32)     NOT NULL,
    alert_schema    NVARCHAR(2)    NOT NULL,
    application     NVARCHAR(256)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    key_field       NVARCHAR(800)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    component       NVARCHAR(256)  NULL,
    node_name       NVARCHAR(256)  NULL,
    message         NVARCHAR(512)  NULL,
    severity        NVARCHAR(32)   NULL,
    rule_uid        NVARCHAR(64)   COLLATE Latin1_General_100_BIN2 NULL,
    rule_url        NVARCHAR(1024) NULL,
    problem_mask    INT            NOT NULL,
    checked         BIT            NOT NULL,
    cycles          INT            NULL,
    events          INT            NOT NULL,
    active_seconds  BIGINT         NULL,
    first_seen      DATETIME2(3)   NOT NULL,
    last_seen       DATETIME2(3)   NOT NULL,
    CONSTRAINT pk_run_icecream_alerts PRIMARY KEY (run_id, alert_id),
    CONSTRAINT fk_run_icecream_alerts_run FOREIGN KEY (run_id)
        REFERENCES runs (run_id) ON DELETE CASCADE,
    CONSTRAINT ck_run_icecream_alerts_schema CHECK (alert_schema IN (N'v1', N'v2')),
    CONSTRAINT ck_run_icecream_alerts_mask CHECK (problem_mask BETWEEN 0 AND 63)
);

CREATE INDEX ix_run_icecream_alerts_rule ON run_icecream_alerts (run_id, rule_uid)
    INCLUDE (alert_schema, problem_mask, checked, cycles, events, application);
GO

CREATE VIEW icecream_alerts AS
SELECT
    p.team_id,
    p.window_start,
    p.window_end,
    a.run_id,
    a.alert_id,
    a.alert_schema,
    a.application,
    a.key_field,
    a.component,
    a.node_name,
    a.message,
    a.severity,
    a.rule_uid,
    a.rule_url,
    a.problem_mask,
    a.checked,
    a.cycles,
    a.events,
    a.active_seconds,
    a.first_seen,
    a.last_seen
FROM run_icecream_alerts AS a
JOIN review_publications AS p ON p.run_id = a.run_id
JOIN runs AS r ON r.run_id = a.run_id
WHERE p.withdrawn_at IS NULL
  AND r.status = 'completed';
GO

CREATE VIEW icecream_weeks AS
SELECT p.team_id, p.run_id, p.window_start, p.window_end, p.published_at
FROM review_publications AS p
JOIN runs AS r ON r.run_id = p.run_id
WHERE p.withdrawn_at IS NULL
  AND r.status = 'completed';
GO

DENY SELECT, INSERT, UPDATE, DELETE ON run_icecream_alerts TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON icecream_alerts TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON icecream_weeks TO alerts_bi_reader;
