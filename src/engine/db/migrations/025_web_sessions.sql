-- Icecream's sign-in sessions move into SQL, so a restart or a second replica keeps everyone
-- signed in. Revisions 001-024 are unchanged.
--
-- id_hash is the SHA-256 of the session id: the id itself is never stored. login, user_id and
-- org_role are what Grafana said about the person at sign-in, teams is the JSON array of the
-- team ids they may see, and last_verified_at is when Grafana last confirmed it. No column
-- can hold a password or a Grafana token.
--
-- None of this reaches the portal: the table is denied to alerts_bi_reader, as migration 023
-- does for the team tables, and is not named portal_*.
CREATE TABLE web_sessions (
    id_hash          BINARY(32)    NOT NULL,
    login            NVARCHAR(256) NOT NULL,
    user_id          INT           NOT NULL,
    org_role         NVARCHAR(32)  NOT NULL,
    teams            NVARCHAR(MAX) NOT NULL,
    created_at       DATETIME2(3)  NOT NULL,
    last_used_at     DATETIME2(3)  NOT NULL,
    last_verified_at DATETIME2(3)  NOT NULL,
    CONSTRAINT pk_web_sessions PRIMARY KEY (id_hash)
);

CREATE INDEX ix_web_sessions_last_used ON web_sessions (last_used_at);
GO

DENY SELECT, INSERT, UPDATE, DELETE ON web_sessions TO alerts_bi_reader;
