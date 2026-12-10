-- A backup of every alert rule Icecream deletes from Grafana, so an org admin can recreate it.
-- Revisions 001-029 are unchanged.
--
-- One row for each delete. definition is the whole rule as Icecream read it from Grafana's
-- provisioning API (GET /api/v1/provisioning/alert-rules/{uid}) just before deleting it, as JSON:
-- its queries, labels and annotations included, so that posting it back recreates the same rule.
-- The check refuses text that is not JSON. rule_uid, folder_uid and title are copied out of it so
-- an admin can find a backup without parsing the JSON.
--
-- Binary collation (migration 017) on every uid, so "Abc" and "abc" stay two rules, as in
-- migrations 026 and 027.
--
-- The rows are history, so the trigger refuses every UPDATE and DELETE, as rule_changes does
-- (migration 027): a rule deleted twice is two rows. Nothing can clean the table, so a test must
-- use its own rule uids.
--
-- Unlike rule_changes, which stores the names of the fields that changed and never their values,
-- a definition holds the rule's query and annotation text. None of it reaches the portal: the
-- table is denied to alerts_bi_reader and is not named portal_*; an admin reads it.
CREATE TABLE deleted_rule_backups (
    id         BIGINT IDENTITY(1, 1) NOT NULL,
    rule_uid   NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    folder_uid NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    title      NVARCHAR(512) NOT NULL,
    deleted_by NVARCHAR(256) NOT NULL,
    deleted_at DATETIME2(3)  NOT NULL,
    definition NVARCHAR(MAX) NOT NULL,
    CONSTRAINT pk_deleted_rule_backups PRIMARY KEY (id),
    CONSTRAINT ck_deleted_rule_backups_definition CHECK (ISJSON(definition) = 1)
);

CREATE INDEX ix_deleted_rule_backups_rule ON deleted_rule_backups (rule_uid, deleted_at);
GO

CREATE TRIGGER tr_deleted_rule_backups_append_only
ON deleted_rule_backups
INSTEAD OF UPDATE, DELETE
AS
BEGIN
    THROW 50030, 'deleted_rule_backups is append-only', 1;
END
GO

DENY SELECT, INSERT, UPDATE, DELETE ON deleted_rule_backups TO alerts_bi_reader;
