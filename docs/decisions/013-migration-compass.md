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

The assistant chose, and this records, how it is built. These are open to the review:

- It lives in the admin console at `/compass` and `/compass/teams/{team}`, because the console
  already reads every table it needs and has no team-facing audience.
- It reads published weeks only: one saved summary row per team and week (primary-key read),
  the migration log grouped by team and day, team levels and links, and open requests. It
  reads no alerts, no Elasticsearch and no Grafana, and adds no table, migration or engine
  change. Measured on SQL Server with 300 teams, 12 weeks each and 60,000 logged migrations:
  about 1.5 s for the overview and 0.9 s for a team page
  (`tests/integration/test_compass.py::test_cost_at_many_teams`).
- Every count is of distinct alerts that fired in the published week. A silent rule is not
  counted, and a team with no published week that week is left out of that week's totals.
- "Meet the standard" is V2 alerts with no finding and no readiness gap. "Need fixing" is
  alerts with at least one finding; filtered by a reason it is the alerts failing that check,
  so an alert failing two checks appears under both.
- "Stalled" is a team whose V1 alerts still fire and that migrated no rule in the last four
  weeks in view.
- A migration is counted as Icecream counts it (clone, clone-and-delete, assistant, request).
  A row of the old tool has no team: it takes its folder's team, or counts for the company
  only. Icecream's own team page also matches such rows by the alerts that fired, so the two
  can differ slightly for old-tool rows.
- "Hide team names" replaces names with numbers and removes the links to team pages. The
  console has no login, so this is a presentation aid and not access control.

Left out, each needing its own decision: the Grafana-versus-direct split (the run does not
save that count), progress by branch and section (teams carry neither), a weekly count of V1
rules left, and a projected finish date (the weekly summary page already shows one).

Admin owns the change. Portal views, shared and operations libraries, migrations and outputs
are unchanged. Nothing is pushed or merged to main before the review.
