import subprocess
from types import SimpleNamespace

import pytest

from pitstop import cli


def test_run_with_fix_passes_without_calling_ai(monkeypatch):
    calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (0, ""))
    monkeypatch.setattr(cli, "run_agy", lambda *args, **kwargs: calls.append((args, kwargs)) or "")

    cli.run_with_fix("pytest", max_attempts=2)
    assert calls == []


def test_run_with_fix_recovers_after_ai_edit(monkeypatch):
    outcomes = iter([(1, "E   AssertionError: boom"), (0, "")])
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: next(outcomes))
    monkeypatch.setattr(
        cli,
        "run_agy",
        lambda prompt, **kwargs: agy_calls.append((prompt, kwargs)) or "",
    )

    cli.run_with_fix("pytest", max_attempts=2)

    assert len(agy_calls) == 1
    prompt, kwargs = agy_calls[0]
    assert "AssertionError: boom" in prompt
    assert kwargs["allow_edits"] is True


def test_run_with_fix_stops_after_max_attempts(monkeypatch):
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (1, "lint error"))
    monkeypatch.setattr(
        cli,
        "run_agy",
        lambda prompt, **kwargs: agy_calls.append(prompt) or "",
    )

    with pytest.raises(SystemExit):
        cli.run_with_fix("ruff check .", max_attempts=2)

    assert len(agy_calls) == 2


def test_run_with_fix_zero_attempts_raises_called_process_error(monkeypatch):
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (2, "failed"))
    monkeypatch.setattr(cli, "run_agy", lambda *args, **kwargs: agy_calls.append(args) or "")

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        cli.run_with_fix("pytest", max_attempts=0)

    assert exc_info.value.returncode == 2
    assert agy_calls == []


def test_ai_review_fix_then_continue(monkeypatch):
    agy_calls = []
    fix_cmds = []
    answers = iter(["f", "y"])

    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()")

    def fake_run_agy(prompt, *, allow_edits=False, capture=False):
        agy_calls.append((prompt, allow_edits, capture))
        return "Bug found in x.py" if capture else ""

    monkeypatch.setattr(cli, "run_agy", fake_run_agy)
    monkeypatch.setattr(cli, "run_with_fix", lambda cmd, max_attempts=2: fix_cmds.append(cmd))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    cli.ai_review(max_fix_attempts=2)

    assert len(agy_calls) == 3
    assert agy_calls[0][1] is False and agy_calls[0][2] is True
    assert agy_calls[1][1] is True and "Bug found in x.py" in agy_calls[1][0]
    assert agy_calls[2][1] is False and agy_calls[2][2] is True
    assert fix_cmds == [cli.LINT_CMD, cli.TEST_CMD]


def test_push_branch_blocks_when_dirty(monkeypatch):
    run_calls = []

    monkeypatch.setattr(cli, "get_current_branch", lambda: "feature-1")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: True)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    with pytest.raises(SystemExit):
        cli.push_branch()

    assert run_calls == []


def test_run_capture_merges_output(monkeypatch):
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="out\n", stderr="err\n"),
    )
    code, output = cli.run_capture("echo test")
    assert code == 1
    assert output == "out\nerr"


def test_run_agy_builds_valid_cli_flags(monkeypatch):
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    out = cli.run_agy("hello", allow_edits=False, capture=True)
    assert out == "ok"
    assert recorded[0][0] == ["agy", "--disable-slash-commands", "-p", "hello"]
    assert recorded[0][1]["stdin"] == subprocess.DEVNULL

    out_edit = cli.run_agy("fix it", allow_edits=True, capture=False)
    assert out_edit == ""
    assert recorded[1][0] == [
        "agy",
        "--disable-slash-commands",
        "--mode",
        "accept-edits",
        "-p",
        "fix it",
    ]
    assert recorded[1][1]["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(
    ("branch", "base_branch"),
    [
        ("", "main"),
        ("main", "main"),
        ("master", "main"),
        ("develop", "develop"),
    ],
)
def test_ensure_feature_branch_blocks_protected_and_detached(monkeypatch, branch, base_branch):
    monkeypatch.setattr(cli, "get_current_branch", lambda: branch)

    with pytest.raises(SystemExit) as exc_info:
        cli.ensure_feature_branch(base_branch)

    assert "git switch -c" in str(exc_info.value)


def test_ensure_feature_branch_allows_feature(monkeypatch):
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feature-1")
    assert cli.ensure_feature_branch("main") == "feature-1"


def test_get_base_branch_detects_origin_head_and_falls_back(monkeypatch):
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="origin/master\n"),
    )
    assert cli.get_base_branch() == "master"

    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    assert cli.get_base_branch() == "main"


def test_rebase_stage_fetches_only_base_branch(monkeypatch):
    run_calls = []
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    stages = dict(cli.build_stages(2, "master"))
    stages["rebase"]()

    assert run_calls == ["git fetch origin master && git rebase origin/master"]
