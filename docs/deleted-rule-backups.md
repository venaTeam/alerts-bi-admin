# Recreating a rule Icecream deleted

Before Icecream deletes an alert rule from Grafana, it reads the rule from Grafana's provisioning
API (`GET /api/v1/provisioning/alert-rules/{uid}`) and stores it in the SQL table
`deleted_rule_backups` (migration 030). One row is written for each delete; rows are never
changed or removed. There is no restore screen: an org admin recreates a rule by hand, as below.

| Column | Holds |
| --- | --- |
| `rule_uid` | The deleted rule's uid (compared exactly: `Abc` and `abc` are two rules) |
| `folder_uid` | The folder it was in |
| `title` | Its title when it was deleted |
| `deleted_by` | Who deleted it in Icecream |
| `deleted_at` | When (UTC) |
| `definition` | The whole rule as JSON, exactly as Grafana returned it |

The definition holds the rule's queries, labels and annotations, not only the names of what
changed (as the `rule_changes` audit does). The table is therefore closed to the portal's role,
`alerts_bi_reader`: read it with an admin SQL login.

## 1. Find the backup

By uid, the latest backup of that rule:

```sql
SELECT TOP 1 definition
FROM deleted_rule_backups
WHERE rule_uid = N'kafka-consumer-lag-1'
ORDER BY deleted_at DESC;
```

By title, or everything deleted from one folder:

```sql
SELECT rule_uid, folder_uid, title, deleted_by, deleted_at
FROM deleted_rule_backups
WHERE title LIKE N'%PostgreSQL replication%'
ORDER BY deleted_at DESC;

SELECT rule_uid, title, deleted_by, deleted_at
FROM deleted_rule_backups
WHERE folder_uid = N'payments-folder'
ORDER BY deleted_at DESC;
```

To save a definition to a file with `sqlcmd` (`-y 0` keeps the JSON whole, `-h -1` drops the
header):

```bash
sqlcmd -S "$SQL_HOST" -U "$SQL_USER" -P "$SQL_PASSWORD" -d "$SQL_DATABASE" -C -h -1 -y 0 \
  -Q "SET NOCOUNT ON; SELECT TOP 1 definition FROM deleted_rule_backups
      WHERE rule_uid = N'kafka-consumer-lag-1' ORDER BY deleted_at DESC" > rule.json
```

## 2. Check before recreating

- **The folder still exists.** Icecream never creates folders; if `folderUID` in the JSON is
  gone, ask the folder's owners to recreate it, or change `folderUID` to an existing folder.
- **The uid is free.** Keep `uid` to bring the rule back under its old uid, so links to it keep
  working. If a rule with that uid exists again (`GET /api/v1/provisioning/alert-rules/{uid}`
  returns 200), remove `uid` as well and Grafana will assign a new one.

## 3. Recreate it in Grafana

Remove the fields Grafana sets itself (`id`, `updated`, `provenance`), then POST the rest.
`X-Disable-Provenance: true` keeps the rule editable in the Grafana UI.

```bash
GRAFANA_URL=https://grafana.example.com
GRAFANA_TOKEN=<service-account-token>   # a token allowed to write alert rules

jq 'del(.id, .updated, .provenance)' rule.json > rule-post.json

curl -sS -X POST "$GRAFANA_URL/api/v1/provisioning/alert-rules" \
  -H "Authorization: Bearer $GRAFANA_TOKEN" \
  -H "Content-Type: application/json" \
  -H "X-Disable-Provenance: true" \
  --data @rule-post.json
```

A `201` returns the recreated rule. The rule goes back into its rule group (`ruleGroup`); if the
group no longer exists in the folder, Grafana creates it; check its evaluation interval afterwards.

The recreated rule is not recorded by Icecream: the backup row stays as it is, and a later
delete of the same rule writes a new row.
