# Migration compass — built 2026-12-09, waiting for the product owner's review

On 2026-12-08 the product owner asked for a company-wide view of the V1 to V2 migration: where
every team stands, what the company gets wrong most, and a page per team showing what it does
well and where it struggles. It is for the BI team first and for company forums after. They
accepted the known gaps ("start with what we have") and set two limits: no reads of production
Grafana, and it must fit the pipeline's scale.

They decided:

- "Junk" alerts are heartbeat, generic message and placeholder identity (R1, R2, R3).
- "Panels without commented-out or filtered-out alerts" is shown as the count of alerts no
  panel of the team shows (R5). A view per panel waits for the parked panel-reading work.
- The old and the new standard are two time graphs side by side; alerts that need fixing can
  be filtered by reason; alerts that meet the standard have their own graph.

On 2026-12-09, after the first feedback round, they decided:

- The page order is: the V1 and V2 graphs, then the numbers grouped under the standard they
  belong to (need fixing, junk and hidden under V1; meet the standard, still to fix and rules
  migrated under V2), then where teams are and the departments, then the rest.
- A team has a department and a group inside it. Admins set both on the team in Icecream, as
  they set its level (migration 029, `teams.department` and `teams.team_group`, free text).
  The company page opens a department, a department opens a group.
- A "technology" is an application: the progress table lists applications, so the alerts of
  one application count together whichever LVL2 or LVL3 team they reach.

- Grafana versus direct: an alert is Grafana's when its source field says so or it carries an
  alert rule link; every other alert was sent directly to the pipeline. The product owner
  pointed at Elasticsearch for it; the weekly run already saves both fields with each alert
  (`run_alert_list.provider`, `alert_rule_url`), so the pie counts those rows in SQL for the
  week on screen and matches the other numbers. No Elasticsearch read was added.

The assistant chose, and this records, how it is built. These are open to the review:

- It lives in the admin console at `/compass` and `/compass/teams/{team}`, because the console
  already reads every table it needs and has no team-facing audience.
- It reads published weeks only: one saved summary row per team and week (primary-key read),
  the migration log grouped by team and day, each team's level, department and group, team
  links, and open requests. The application table reads the per-application counts the same
  summary rows hold, for the one week on screen, summed in SQL. It reads no alerts, no
  Elasticsearch and no Grafana, and changes no engine code. Measured on SQL Server with 300
  teams, 12 weeks each and 60,000 logged migrations
  (`tests/integration/test_compass.py::test_cost_at_many_teams`, which prints the times; the
  same test counts 300,000 listed alerts of one week for the pie).
- Every count is of distinct alerts that fired in the published week. A silent rule is not
  counted, and a team with no published week that week is left out of that week's totals.
- "Meet the standard" is V2 alerts with no finding and no readiness gap. "Need fixing" is
  alerts with at least one finding; filtered by a reason it is the alerts failing that check,
  so an alert failing two checks appears under both.
- Junk and hidden count V1 alerts only, since they sit under the old standard. "Need fixing"
  under V1 is V1 alerts with a finding; "still to fix" under V2 is every V2 alert that does
  not meet the standard, so the two V2 numbers add up to the V2 total.
- An application row shows alerts, V2 share and the share that need fixing. It has no rules
  migrated, pace or status: the migration log knows the team, not the application. The team
  table with those columns is one link away ("Show teams"). At most 50 applications are
  listed.
- A department or group is matched exactly as typed; two spellings are two departments. Teams
  with none are shown together as "No department set".
- "Stalled" is a team whose V1 alerts still fire and that migrated no rule in the last four
  weeks in view.
- A migration is counted as Icecream counts it (clone, clone-and-delete, assistant, request).
  A row of the old tool has no team: it takes its folder's team, or counts for the company
  only. Icecream's own team page also matches such rows by the alerts that fired, so the two
  can differ slightly for old-tool rows.
- "Hide team names" replaces names with numbers and removes the links to team pages. The
  console has no login, so this is a presentation aid and not access control.

## Window: week, month or quarter (product owner, 2026-12-13)

After the first test deploy the product owner asked to look over time, not one week at a time,
and chose "average per week over a month or more than a month":

- A Window choice: Week, Month or Quarter. A month or a quarter holds the published weeks that
  start in it; the charts show one point per week, month or quarter.
- By month or quarter every alert number is a week's average: each team's average over the
  weeks it published in the period, summed over teams. The applications table divides by the
  period's published weeks, and where alerts come from by each team's weeks. Averages round half
  up, as SQL Server's ROUND does. Rules migrated stay the period's exact total; the pace is still
  rules a week over the last four weeks.
- Each window reads only the history it draws: the newest 12 weeks, 26 weeks (6 months) or 52
  weeks (a year). At 300 teams a year of rows costs about 2 s of SQL; every page stays under 5 s
  (`tests/integration/test_compass.py::test_cost_at_many_teams`).
- The tree page stays weekly.

Left out, each needing its own decision: a weekly count of V1
rules left, and a projected finish date (the weekly summary page already shows one).

Admin owns the change. Portal views, shared and operations libraries and outputs are
unchanged; migration 029 adds the two team columns. Nothing is pushed or merged to main before the review.
