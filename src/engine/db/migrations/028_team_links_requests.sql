-- Team levels, the links between an LVL3 team and the LVL2 teams that serve it, and the requests
-- an LVL2 team sends to ask the owner of a V1 rule to migrate it. Revisions 001-027 are
-- unchanged.
--
-- teams.team_level is L2, L3 or NULL; NULL is every team that exists today, and a team with no
-- level takes no part in links or requests. Whether a link joins an L3 team to an L2 team is
-- checked by Icecream when it saves, not here.
--
-- team_links holds one row for each pair: l3_team_id is the team that owns the rules, l2_team_id
-- the team that serves it; ix_team_links_l2 finds a team's links by its LVL2 side, so a save that
-- reads the links of either side seeks them rather than scanning the table, which narrows the
-- window in which two saves at once deadlock. team_link_applications lists the applications of a link, in the order
-- they were typed; a link with none serves every application. name_key is the trimmed,
-- lower-cased application, written by Icecream, and is unique within an L3 team, so one
-- application cannot go to two L2 teams of that team. It has the binary collation, so the index
-- compares exactly what Icecream lower-cased: two names that differ only under a case-insensitive
-- collation ("strasse" and "straße") are two applications and cannot fail an insert. Deleting a link deletes its applications (ON DELETE CASCADE), so no
-- application of a removed link can keep its name_key from being given to another L2 team.
-- Neither table keeps a history of its own: an edit of a team that changes them will record the
-- change in team_changes (migration 023), as every other edit of a team does.
--
-- migration_requests holds one row for each request. asked is the draft as the L2 team sent it
-- and is never changed; final is what the owner approved, NULL until then. At most one request
-- for a rule is open: the filtered unique index refuses a second row in state requested. A
-- request is history, so it has no foreign key: it outlives a link and a team, and the rows of
-- an approved, declined or withdrawn request stay.
--
-- Binary collation (migration 017) on every uid and team id, so "Abc" and "abc" stay two rules
-- and "Checkout" and "checkout" two teams, as in migrations 023 and 026.
--
-- None of this reaches the portal: the three tables are denied to alerts_bi_reader, as migration
-- 023 does for the team tables, and none is named portal_*. The new column of teams is covered
-- by the denial that migration already put on the table.
ALTER TABLE teams ADD team_level NVARCHAR(2) NULL
    CONSTRAINT ck_teams_team_level CHECK (team_level IN (N'L2', N'L3'));
GO

CREATE TABLE team_links (
    l3_team_id NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    l2_team_id NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    CONSTRAINT pk_team_links PRIMARY KEY (l3_team_id, l2_team_id),
    CONSTRAINT fk_team_links_l3 FOREIGN KEY (l3_team_id) REFERENCES teams(team_id),
    CONSTRAINT fk_team_links_l2 FOREIGN KEY (l2_team_id) REFERENCES teams(team_id)
);

CREATE TABLE team_link_applications (
    l3_team_id  NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    l2_team_id  NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
    position    INT           NOT NULL,
    application NVARCHAR(200) NOT NULL,
    name_key    NVARCHAR(200) COLLATE Latin1_General_100_BIN2 NOT NULL,
    CONSTRAINT pk_team_link_applications PRIMARY KEY (l3_team_id, l2_team_id, position),
    CONSTRAINT uq_team_link_applications_name UNIQUE (l3_team_id, name_key),
    CONSTRAINT fk_team_link_applications_link FOREIGN KEY (l3_team_id, l2_team_id)
        REFERENCES team_links (l3_team_id, l2_team_id) ON DELETE CASCADE
);

CREATE TABLE migration_requests (
    id           BIGINT IDENTITY(1, 1) NOT NULL,
    rule_uid     NVARCHAR(64)   COLLATE Latin1_General_100_BIN2 NOT NULL,
    rule_title   NVARCHAR(512)  NOT NULL,
    folder_uid   NVARCHAR(64)   COLLATE Latin1_General_100_BIN2 NOT NULL,
    from_team_id NVARCHAR(128)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    to_team_id   NVARCHAR(128)  COLLATE Latin1_General_100_BIN2 NOT NULL,
    state        NVARCHAR(16)   NOT NULL,
    asked        NVARCHAR(MAX)  NOT NULL,
    final        NVARCHAR(MAX)  NULL,
    note         NVARCHAR(2000) NULL,
    requested_by NVARCHAR(256)  NOT NULL,
    requested_at DATETIME2(3)   NOT NULL,
    decided_by   NVARCHAR(256)  NULL,
    decided_at   DATETIME2(3)   NULL,
    reason       NVARCHAR(2000) NULL,
    copy_uid     NVARCHAR(64)   COLLATE Latin1_General_100_BIN2 NULL,
    CONSTRAINT pk_migration_requests PRIMARY KEY (id),
    CONSTRAINT ck_migration_requests_state
        CHECK (state IN (N'requested', N'approved', N'declined', N'withdrawn'))
);

CREATE INDEX ix_team_links_l2 ON team_links (l2_team_id);
CREATE UNIQUE INDEX ux_migration_requests_open ON migration_requests (rule_uid)
    WHERE state = N'requested';
CREATE INDEX ix_migration_requests_to ON migration_requests (to_team_id, state);
CREATE INDEX ix_migration_requests_from ON migration_requests (from_team_id, state);
GO

DENY SELECT, INSERT, UPDATE, DELETE ON team_links TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON team_link_applications TO alerts_bi_reader;
DENY SELECT, INSERT, UPDATE, DELETE ON migration_requests TO alerts_bi_reader;
