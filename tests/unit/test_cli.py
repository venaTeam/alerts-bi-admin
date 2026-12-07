"""Preserve required scope and withdrawal evidence at the CLI; it records no operator names."""

import json
from pathlib import Path

import pytest
from src.cli import build_parser, main


@pytest.mark.parametrize(
    "arguments",
    [["publish"], ["unpublish", "--run-id", "run"], ["decisions"], ["publications"]],
)
def test_operator_commands_require_their_scope_and_evidence(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(arguments)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["publish", "--run-id", "run", "--by", "alice"],
        ["unpublish", "--run-id", "run", "--reason", "wrong week", "--by", "alice"],
        ["serve", "--dev-user", "alice"],
    ],
)
def test_operator_names_and_dev_identities_are_no_longer_accepted(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(arguments)
    assert exc.value.code == 2


def test_publication_options_are_preserved() -> None:
    args = build_parser().parse_args(["publish", "--run-id", "run", "--replace", "--allow-gap"])
    assert args.run_id == "run"
    assert args.replace and args.allow_gap


def test_registry_check_accepts_shared_operators_and_non_slug_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "teams.json"
    registry.write_text(
        json.dumps(
            {
                "registry_version": "test",
                "teams": [
                    {
                        "team_id": team_id,
                        "display_name": team_id,
                        "v1_operators": ["shared", "shared"],
                        "v2_operator": "shared",
                    }
                    for team_id in ["Team_A", "Team B"]
                ],
            }
        ),
        encoding="utf-8",
    )
    assert main(["registry", "check", "--registry", str(registry)]) == 0
    output = capsys.readouterr()
    assert "is valid: 2 teams" in output.out
    assert "Team_A" in output.out and "Team B" in output.out
    assert not output.err


def test_teams_import_requires_a_registry_and_writes_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No default: the packaged mock teams would be imported once and could never be undone."""

    def no_connection(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("teams import opened a database connection")

    monkeypatch.delenv("ADMIN_REGISTRY_PATH", raising=False)
    monkeypatch.setattr("src.cli.connect", no_connection)

    with pytest.raises(SystemExit) as exc:
        main(["teams", "import"])

    output = capsys.readouterr()
    assert exc.value.code == 2
    assert "usage:" in output.err and "--registry" in output.err and not output.out


def test_teams_import_prints_the_count_and_exits_1_on_a_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real import runs in tests/engine/integration/test_teams_store.py; here only the CLI."""
    from contextlib import nullcontext

    from src.engine.db import teams as store

    registry = tmp_path / "teams.json"
    registry.write_text(
        json.dumps(
            {
                "registry_version": "test",
                "teams": [
                    {
                        "team_id": "a",
                        "display_name": "A",
                        "v1_operators": ["op"],
                        "v2_operator": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    outcomes: list[int | Exception] = [1, store.TeamsAlreadyImported()]

    def fake_import(db: object, loaded: object, *, actor: str) -> int:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert actor == "import"
        return outcome

    monkeypatch.setattr("src.cli.connect", lambda *_args, **_kwargs: nullcontext(object()))
    monkeypatch.setattr(store, "import_registry", fake_import)

    assert main(["teams", "import", "--registry", str(registry)]) == 0
    assert "imported 1 teams" in capsys.readouterr().out
    assert main(["teams", "import", "--registry", str(registry)]) == 1
    output = capsys.readouterr()
    assert "not imported" in output.err and not output.out
