"""The per-run Icecream rows: one row for each Grafana alert, a bit for each problem."""

from __future__ import annotations

import itertools
from datetime import datetime
from hashlib import sha256
from typing import Any

import pytest
from src.engine.db.icecream_models import alert_id_of, build_icecream_alerts

RUN = "a" * 64
URL = "https://grafana.example/alerting/grafana/rule-uid-1/view"
FIRST = datetime(2026, 8, 20, 9, 0, 0)
LAST = datetime(2026, 8, 20, 12, 0, 0)


def finding(**overrides: Any) -> dict[str, Any]:
    return {
        "alert_schema": "v2",
        "application": "kafka-broker",
        "key_field": "broker-1:under-replicated",
        "component": "broker",
        "node_name": "node-1",
        "message": "Broker is under-replicated",
        "severity": "warning",
        "provider": "grafana",
        "alert_rule_url": URL,
        "row_count": 4,
        "first_seen": FIRST,
        "last_seen": LAST,
        "core_rule_ids": "",
        "readiness_rule_ids": "",
        "quality_state": "assessed_good",
        "llm_principle_id": "NONE",
        "llm_confidence": "high",
        "fire_pattern": None,
        "cycles": 3,
        "active_seconds": 5400,
        **overrides,
    }


def one(**overrides: Any) -> dict[str, Any]:
    rows = build_icecream_alerts(RUN, [finding(**overrides)])
    assert len(rows) == 1
    return rows[0]


def test_alert_id_is_the_sha256_of_the_unit_separated_parts() -> None:
    expected = sha256(b"v2\x1fkafka-broker\x1fbroker-1:lag").digest()
    assert alert_id_of("v2", "kafka-broker", "broker-1:lag") == expected
    assert len(expected) == 32
    assert alert_id_of("v2", "Kafka-Broker", "broker-1:lag") != expected
    assert alert_id_of("v2", "kafka-broker", "BROKER-1:lag") != expected
    # The separator keeps the join unambiguous.
    assert alert_id_of("v2", "ab", "c") != alert_id_of("v2", "a", "bc")


def test_a_row_carries_the_finding_and_its_run() -> None:
    row = one()
    assert row == {
        "run_id": RUN,
        "alert_id": alert_id_of("v2", "kafka-broker", "broker-1:under-replicated"),
        "alert_schema": "v2",
        "application": "kafka-broker",
        "key_field": "broker-1:under-replicated",
        "component": "broker",
        "node_name": "node-1",
        "message": "Broker is under-replicated",
        "severity": "warning",
        "rule_uid": "rule-uid-1",
        "rule_url": URL,
        "problem_mask": 0,
        "checked": True,
        "cycles": 3,
        "events": 4,
        "active_seconds": 5400,
        "first_seen": FIRST,
        "last_seen": LAST,
    }


@pytest.mark.parametrize("provider", ["api", "", None, "prometheus", "grafana-api"])
def test_only_grafana_alerts_give_a_row(provider: str | None) -> None:
    assert build_icecream_alerts(RUN, [finding(provider=provider)]) == []


@pytest.mark.parametrize("provider", ["Grafana", " grafana ", "GRAFANA"])
def test_the_provider_is_read_as_rule_r4_reads_it(provider: str) -> None:
    assert len(build_icecream_alerts(RUN, [finding(provider=provider)])) == 1


def test_other_providers_are_dropped_beside_grafana_ones() -> None:
    rows = build_icecream_alerts(
        RUN,
        [
            finding(key_field="one"),
            finding(key_field="two", provider="api"),
            finding(key_field="three"),
        ],
    )
    assert [r["key_field"] for r in rows] == ["one", "three"]


@pytest.mark.parametrize(
    ("overrides", "bit"),
    [
        ({"core_rule_ids": "R2"}, 1),
        ({"core_rule_ids": "R1"}, 2),
        (
            {"alert_schema": "v2", "readiness_rule_ids": "R9", "severity": "critical"},
            4,
        ),
        ({"fire_pattern": "stuck"}, 8),
        ({"fire_pattern": "flapping"}, 16),
        ({"core_rule_ids": "R5"}, 32),
    ],
)
def test_each_problem_sets_its_own_bit(overrides: dict[str, Any], bit: int) -> None:
    assert one(**overrides)["problem_mask"] == bit


def test_a_clean_alert_has_no_bit() -> None:
    assert one()["problem_mask"] == 0


def test_bits_combine_and_other_rules_add_nothing() -> None:
    row = one(
        core_rule_ids="R1,R2,R3,R4,R6,R7",
        readiness_rule_ids="R8,R10",
        fire_pattern="flapping",
    )
    assert row["problem_mask"] == 1 | 2 | 16
    everything = one(
        core_rule_ids="R5,R1,R2",
        readiness_rule_ids="R9",
        severity="critical",
        fire_pattern="stuck",
    )
    assert everything["problem_mask"] == 1 | 2 | 4 | 8 | 32


def test_rule_ids_are_matched_whole() -> None:
    # R10 is a readiness rule; it must not read as R1 or as R9.
    assert one(core_rule_ids="R10")["problem_mask"] == 0
    assert one(readiness_rule_ids="R10,R90", severity="critical")["problem_mask"] == 0


@pytest.mark.parametrize("severity", ["critical", "CRITICAL", "Critical"])
def test_critical_without_a_runbook_ignores_severity_case(severity: str) -> None:
    assert one(readiness_rule_ids="R9", severity=severity)["problem_mask"] == 4


@pytest.mark.parametrize("severity", ["warning", "error", "", None])
def test_a_runbook_gap_below_critical_sets_no_bit(severity: str | None) -> None:
    assert one(readiness_rule_ids="R9", severity=severity)["problem_mask"] == 0


def test_a_critical_alert_without_the_runbook_gap_sets_no_bit() -> None:
    assert one(readiness_rule_ids="R8", severity="critical")["problem_mask"] == 0


def test_a_v1_alert_never_sets_the_runbook_bit() -> None:
    row = one(alert_schema="v1", readiness_rule_ids="R9", severity="critical")
    assert row["problem_mask"] == 0


@pytest.mark.parametrize("pattern", ["spamming", None, ""])
def test_other_fire_patterns_set_neither_bit(pattern: str | None) -> None:
    assert one(fire_pattern=pattern)["problem_mask"] == 0


_CHECKED = {"llm_flagged", "needs_review", "assessed_good"}


@pytest.mark.parametrize(
    ("schema", "state", "principle", "confidence"),
    itertools.product(
        ("v1", "v2"),
        ("rule_flagged", "llm_flagged", "needs_review", "assessed_good", "unassessed"),
        (None, "P1", "NONE"),
        (None, "high", "medium", "low"),
    ),
)
def test_checked_follows_the_state_alone(
    schema: str, state: str, principle: str | None, confidence: str | None
) -> None:
    row = one(
        alert_schema=schema,
        quality_state=state,
        llm_principle_id=principle,
        llm_confidence=confidence,
    )
    assert row["checked"] is (state in _CHECKED)


def test_a_rule_flagged_alert_is_not_checked_even_with_a_model_verdict_on_file() -> None:
    row = one(
        quality_state="rule_flagged",
        core_rule_ids="R3",
        llm_principle_id="P1",
        llm_confidence="high",
    )
    assert row["checked"] is False


def test_rule_uid_comes_from_the_rule_link() -> None:
    assert (
        one(alert_rule_url="https://g.example/alerting/grafana/abc/edit?orgId=1")["rule_uid"]
        == "abc"
    )
    assert one(alert_rule_url="https://g.example/alerting/abc-1/view")["rule_uid"] == "abc-1"


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://g.example/d/xyz/dash",
        "https://g.example/alerting/list",
        "https://g.example/alerting/grafana/view",
    ],
)
def test_a_link_without_a_rule_uid_gives_none_and_keeps_the_link(url: str | None) -> None:
    row = one(alert_rule_url=url)
    assert row["rule_uid"] is None
    assert row["rule_url"] == url


def test_a_rule_uid_too_long_for_its_column_gives_none() -> None:
    fits = "u" * 64
    assert one(alert_rule_url=f"https://g.example/alerting/grafana/{fits}/view")["rule_uid"] == fits
    long = "https://g.example/alerting/grafana/" + "u" * 65 + "/view"
    row = one(alert_rule_url=long)
    assert row["rule_uid"] is None and row["rule_url"] == long
    # 33 emoji are 66 UTF-16 code units: too many for NVARCHAR(64) though only 33 characters.
    emoji = "https://g.example/alerting/grafana/" + "\U0001f525" * 33 + "/view"
    assert one(alert_rule_url=emoji)["rule_uid"] is None


def test_events_are_the_row_count() -> None:
    assert one(row_count=1234)["events"] == 1234


def test_message_is_cut_to_512_characters() -> None:
    assert one(message="x" * 600)["message"] == "x" * 512
    assert one(message="x" * 512)["message"] == "x" * 512
    assert one(message="short")["message"] == "short"
    assert one(message=None)["message"] is None


def test_message_is_cut_by_utf16_units_so_it_fits_the_column() -> None:
    # SQL Server counts UTF-16 code units: an emoji takes two, and half of one is not kept.
    cut = one(message="\U0001f525" * 300)["message"]
    assert cut == "\U0001f525" * 256
    assert len(cut.encode("utf-16-le")) // 2 <= 512
    odd = one(message="a" + "\U0001f525" * 300)["message"]
    assert odd == "a" + "\U0001f525" * 255


def test_cycles_and_active_time_are_null_for_a_stored_finding() -> None:
    row = one()
    stored = {k: v for k, v in finding().items() if k not in ("cycles", "active_seconds")}
    (backfilled,) = build_icecream_alerts(RUN, [stored])
    assert backfilled["cycles"] is None and backfilled["active_seconds"] is None
    assert {k: v for k, v in backfilled.items() if k not in ("cycles", "active_seconds")} == {
        k: v for k, v in row.items() if k not in ("cycles", "active_seconds")
    }


def test_keys_that_differ_only_in_case_are_two_rows_with_two_ids() -> None:
    rows = build_icecream_alerts(
        RUN, [finding(key_field="Disk:Full"), finding(key_field="disk:full")]
    )
    assert len(rows) == 2
    assert rows[0]["alert_id"] != rows[1]["alert_id"]
