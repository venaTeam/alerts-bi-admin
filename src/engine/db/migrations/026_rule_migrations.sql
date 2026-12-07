-- The migration registry moves into SQL: which Grafana rule became which, kept by Icecream
-- and, once, by the old migration tool. Revisions 001-025 are unchanged.
--
-- Binary collation (migration 017) on every uid and on team_id, so "Abc" and "abc" stay two
-- rules and "Checkout" and "checkout" two teams, as in the team tables (migration 023).
--
-- A row records one step, and not every step has every part. original_uid and original_title
-- are NULL for a rule made from scratch (the old tool's 'create' rows) and for an audit row of
-- a deleted rule; created_uid and created_title are NULL when the copy is not known;
-- migrated_by is NULL for a pair found by scanning a folder ('seed'), which nobody migrated.
-- folder_uid is NULL-able because the old tool's own file (SQLite) allows it, its contents in
-- production cannot be checked, and the import of that file is one transaction that a single
-- row without a folder would fail. team_id is NULL for the old tool's rows.
--
-- source says who wrote the row. For a row of the old tool, source_id is its own id for the
-- row, so importing the old file twice writes each row once: (source, source_id) is unique
-- where source_id is set. A row of Icecream has none.
--
-- rule_migration_seed_scans holds a folder once it has been scanned for pairs made before the
-- registry existed, so each folder is scanned once.
--
-- None of this reaches the portal: the tables are denied to alerts_bi_reader, as migration 023
-- does for the team tables, and none is named portal_*.
CREATE TABLE rule_migrations (
    id               BIGINT IDENTITY(1, 1) NOT NULL,
    original_uid     NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NULL,
    original_title   NVARCHAR(512) NULL,
    created_uid      NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NULL,
    created_title    NVARCHAR(512) NULL,
    folder_uid       NVARCHAR(64)  COLLATE Latin1_General_100_BIN2 NULL,
    deleted_original BIT           NOT NULL,
    created_via      NVARCHAR(32)  NOT NULL,
    migrated_by      NVARCHAR(256) NULL,
    migrated_at      DATETIME2(3)  NOT NULL,
    team_id          NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NULL,
    source           NVARCHAR(16)  NOT NULL,
    source_id        NVARCHAR(64)  NULL,
    CONSTRAINT pk_rule_migrations PRIMARY KEY (id),
    CONSTRAINT ck_rule_migrations_source CHECK (source IN (N'icecream', N'old tool'))
);

CREATE INDEX ix_rule_migrations_original ON rule_migrations (original_uid);
CREATE INDEX ix_rule_migrations_created ON rule_migrations (created_uid);
CREATE INDEX ix_rule_migrations_team ON rule_migrations (team_id);
CREATE INDEX ix_rule_migrations_folder ON rule_migrations (folder_uid);
CREATE UNIQUE INDEX ux_rule_migrations_source ON rule_migrations (source, source_id)
    WHERE source_id IS NOT NULL;

CREATE TABLE rule_migration_seed_scans (
    folder_uid  NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
    seeded_at   DATETIME2(3) NOT NULL,
    pairs_found INT          NOT NULL,
    CONSTRAINT pk_rule_migration_seed_scans PRIMARY KEY (folder_uid)
);
GO

DENY SELECT, INSERT, UPDATE, DELETE ON rule_migrations TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON rule_migration_seed_scans TO alerts_bi_reader;
