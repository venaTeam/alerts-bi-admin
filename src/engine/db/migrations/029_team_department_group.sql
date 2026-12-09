-- A team's department and the group inside it, for the migration compass (decision 013).
-- Revisions 001-028 are unchanged.
--
-- Both are free text that an Icecream admin types on the team, as the team's level is. NULL is
-- every team that exists today, and a team may have a department and no group. Icecream trims
-- what it stores; the checks refuse a value that is empty or only spaces. Two spellings are two
-- departments: nothing here knows the company's list.
--
-- Neither column reaches the portal: the denial migration 023 put on teams covers them.
ALTER TABLE teams ADD
    department NVARCHAR(128) NULL CONSTRAINT ck_teams_department CHECK (department <> N''),
    team_group NVARCHAR(128) NULL CONSTRAINT ck_teams_team_group CHECK (team_group <> N'');
GO
