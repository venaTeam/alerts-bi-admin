-- The audit of what Icecream does to a rule: one row for each edit or delete. Revisions 001-026
-- are unchanged.
--
-- A row says who changed which rule, when, and which fields. fields is a JSON array of the
-- names of the fields that changed, never their values: a rule's query or annotation may hold
-- text that must not be copied into an audit (NF-6). It is NULL for a delete.
--
-- action is edit_v1 or edit_v2 (an edit of a rule of that schema), delete (a rule removed) or
-- delete_original (the original removed after its copy was made). reopened_original_uid is set
-- when an edit of a copy reopened the original it had replaced.
--
-- Binary collation (migration 017) on every uid and on team_id, so "Abc" and "abc" stay two
-- rules and "Checkout" and "checkout" two teams, as in migrations 023 and 026. team_id is NULL
-- when the rule belongs to no team Icecream knows.
--
-- The rows are history, so the trigger refuses every UPDATE and DELETE, as finding_decisions
-- does (migration 002): a changed mind is a new row, never an edit (ICE-17). Nothing can clean
-- the table, so a test must use its own rule uids.
--
-- None of this reaches the portal: the table is denied to alerts_bi_reader, as migration 023
-- does for the team tables, and is not named portal_*.
CREATE TABLE rule_changes (
    id                    BIGINT IDENTITY(1, 1) NOT NULL,
    rule_uid              NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    rule_title            NVARCHAR(512) NOT NULL,
    folder_uid            NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    team_id               NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NULL,
    action                NVARCHAR(16)  NOT NULL,
    fields                NVARCHAR(MAX) NULL,
    reopened_original_uid NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NULL,
    changed_by            NVARCHAR(256) NOT NULL,
    changed_at            DATETIME2(3)  NOT NULL,
    CONSTRAINT pk_rule_changes PRIMARY KEY (id),
    CONSTRAINT ck_rule_changes_action
        CHECK (action IN (N'edit_v1', N'edit_v2', N'delete', N'delete_original'))
);

CREATE INDEX ix_rule_changes_rule ON rule_changes (rule_uid, changed_at);
GO

CREATE TRIGGER tr_rule_changes_append_only
ON rule_changes
INSTEAD OF UPDATE, DELETE
AS
BEGIN
    THROW 50027, 'rule_changes is append-only', 1;
END
GO

DENY SELECT, INSERT, UPDATE, DELETE ON rule_changes TO alerts_bi_reader;
