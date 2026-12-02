-- The team registry moves into SQL: one row per team, with its operators, Grafana folders and a
-- change trail. Revisions 001-022 are unchanged.
--
-- Binary collation (migration 017) on every uid and operator, so "Checkout" and "checkout"
-- stay different teams and an operator keeps its case. name_key is the lower-cased, trimmed
-- display name and is unique, so two teams cannot share a name. SCHEMA is a reserved word,
-- hence [schema] in team_operators and in the view.
--
-- An empty display name or operator is refused here: the registry is validated as a whole, so
-- one such row would fail every team's run.
--
-- panels holds the registry file's panels array as JSON. created_at is NULL for a team imported
-- from the file. team_operators allows the same operator twice in a position list. team_changes
-- has no foreign key: a team's history outlives the team.
--
-- None of this reaches the portal: the tables and the view are denied to alerts_bi_reader, as
-- migration 004 does for the audit tables. The view is named icecream_team_operators, not
-- portal_*, because the portal's role must not read it.
CREATE TABLE teams (
    team_id             NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    display_name        NVARCHAR(200) NOT NULL,
    name_key            NVARCHAR(200) NOT NULL,
    weekly_enabled      BIT           NOT NULL,
    v1_rule_effort_days FLOAT         NULL,
    panels              NVARCHAR(MAX) NOT NULL,
    version             INT           NOT NULL,
    created_at          DATETIME2(3)  NULL,
    updated_at          DATETIME2(3)  NOT NULL,
    updated_by          NVARCHAR(256) NOT NULL,
    CONSTRAINT pk_teams PRIMARY KEY (team_id),
    CONSTRAINT uq_teams_name_key UNIQUE (name_key),
    CONSTRAINT ck_teams_display_name CHECK (DATALENGTH(display_name) > 0)
);

CREATE TABLE team_operators (
    team_id    NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    [schema]   NVARCHAR(2)   NOT NULL,
    position   INT           NOT NULL,
    operator   NVARCHAR(256) COLLATE Latin1_General_100_BIN2 NOT NULL,
    CONSTRAINT pk_team_operators PRIMARY KEY (team_id, [schema], position),
    CONSTRAINT ck_team_operators_schema CHECK ([schema] IN (N'v1', N'v2')),
    CONSTRAINT ck_team_operators_operator CHECK (DATALENGTH(operator) > 0),
    CONSTRAINT fk_team_operators_team FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE team_folders (
    team_id     NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    position    INT            NOT NULL,
    folder_uid  NVARCHAR(64)   COLLATE Latin1_General_100_BIN2 NOT NULL,
    url         NVARCHAR(1024) NOT NULL,
    CONSTRAINT pk_team_folders PRIMARY KEY (team_id, position),
    CONSTRAINT uq_team_folders_uid UNIQUE (team_id, folder_uid),
    CONSTRAINT fk_team_folders_team FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE team_changes (
    id          INT IDENTITY(1, 1) NOT NULL,
    team_id     NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    changed_by  NVARCHAR(256)  NOT NULL,
    changed_at  DATETIME2(3)   NOT NULL,
    before      NVARCHAR(MAX)  NULL,
    after       NVARCHAR(MAX)  NOT NULL,
    CONSTRAINT pk_team_changes PRIMARY KEY (id)
);
GO

CREATE VIEW icecream_team_operators AS
SELECT team_id, [schema], position, operator FROM team_operators;
GO

DENY SELECT, INSERT, UPDATE, DELETE ON teams TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON team_operators TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON team_folders TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON team_changes TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON icecream_team_operators TO alerts_bi_reader;
