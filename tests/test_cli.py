import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pitstop import cli


def test_run_with_fix_passes_without_calling_ai(monkeypatch):
    calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (0, ""))
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: calls.append((args, kwargs)) or "")

    cli.run_with_fix("pytest", max_attempts=2)
    assert calls == []


def test_run_with_fix_recovers_after_ai_edit(monkeypatch):
    outcomes = iter([(1, "E   AssertionError: boom"), (0, "")])
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: next(outcomes))
    monkeypatch.setattr(
        cli,
        "run_agent",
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
        "run_agent",
        lambda prompt, **kwargs: agy_calls.append(prompt) or "",
    )

    with pytest.raises(SystemExit):
        cli.run_with_fix("ruff check .", max_attempts=2)

    assert len(agy_calls) == 2


def test_run_with_fix_zero_attempts_raises_called_process_error(monkeypatch):
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (2, "failed"))
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: agy_calls.append(args) or "")

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        cli.run_with_fix("pytest", max_attempts=0)

    assert exc_info.value.returncode == 2
    assert agy_calls == []


def test_ai_review_fix_then_continue(monkeypatch):
    agy_calls = []
    fix_cmds = []
    answers = iter(["f", "y"])

    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()")

    def fake_run_agent(prompt, *, agent="agy", allow_edits=False, capture=False):
        agy_calls.append((prompt, agent, allow_edits, capture))
        return "Bug found in x.py" if capture else ""

    monkeypatch.setattr(cli, "run_agent", fake_run_agent)
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts=2, agent="agy": fix_cmds.append(cmd),
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    cli.ai_review(max_fix_attempts=2)

    assert len(agy_calls) == 3
    assert agy_calls[0][2] is False and agy_calls[0][3] is True
    assert agy_calls[1][2] is True and "Bug found in x.py" in agy_calls[1][0]
    assert agy_calls[2][2] is False and agy_calls[2][3] is True
    assert fix_cmds == [cli.LINT_FIX_CMD, cli.TEST_CMD]


def test_push_branch_blocks_when_dirty(monkeypatch):
    run_calls = []

    monkeypatch.setattr(cli, "get_current_branch", lambda: "feature-1")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: True)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    with pytest.raises(SystemExit):
        cli.push_branch()

    assert run_calls == []


def test_run_capture_merges_output(monkeypatch):
    recorded = {}

    def fake_run(*args, **kwargs):
        recorded["kwargs"] = kwargs
        return SimpleNamespace(returncode=1, stdout="out\nerr\n", stderr=None)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    code, output = cli.run_capture("echo test")
    assert code == 1
    assert output == "out\nerr"
    assert recorded["kwargs"]["stdout"] == subprocess.PIPE
    assert recorded["kwargs"]["stderr"] == subprocess.STDOUT
    assert recorded["kwargs"]["errors"] == "replace"


def test_run_agent_agy_uses_stream_json_stdin(monkeypatch):
    recorded = []
    ndjson_out = "\n".join(
        [
            json.dumps({"event": "init", "session": "1"}),
            json.dumps({"event": "step_update", "step_update": {"text_delta": "Hel"}}),
            json.dumps({"event": "step_update", "step_update": {"text_delta": "lo!"}}),
            json.dumps({"event": "result", "result": {"status": "SUCCESS"}}),
        ]
    )

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout=ndjson_out, stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    out = cli.run_agent("review diff", agent="agy", allow_edits=False, capture=True)
    assert out == "Hello!"
    cmd0, kw0 = recorded[0]
    assert cmd0 == [
        "agy",
        "--disable-slash-commands",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode",
        "plan",
        "--print-timeout",
        cli.AGY_PRINT_TIMEOUT,
    ]
    assert kw0["timeout"] == cli.AGENT_TIMEOUT_SECONDS
    assert "review diff" not in " ".join(cmd0)
    assert json.loads(kw0["input"]) == {
        "event": "user",
        "message": {"content": "review diff"},
    }

    out_edit = cli.run_agent("fix it", agent="agy", allow_edits=True, capture=False)
    assert out_edit == ""
    assert recorded[1][0] == [
        "agy",
        "--disable-slash-commands",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode",
        "accept-edits",
        "--print-timeout",
        cli.AGY_PRINT_TIMEOUT,
    ]
    assert recorded[1][1]["timeout"] == cli.AGENT_TIMEOUT_SECONDS


def test_run_agent_codex_uses_plain_stdin(monkeypatch):
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="codex review", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    out = cli.run_agent("review diff", agent="codex", allow_edits=False, capture=True)
    assert out == "codex review"
    assert recorded[0][0] == ["codex", "exec", "-s", "read-only", "-"]
    assert recorded[0][1]["input"] == "review diff"
    assert recorded[0][1]["timeout"] == cli.AGENT_TIMEOUT_SECONDS

    out_edit = cli.run_agent("fix bug", agent="codex", allow_edits=True, capture=False)
    assert out_edit == ""
    assert recorded[1][0] == ["codex", "exec", "--full-auto", "-"]
    assert recorded[1][1]["input"] == "fix bug"
    assert recorded[1][1]["timeout"] == cli.AGENT_TIMEOUT_SECONDS


def test_truncate_text_head_and_tail():
    assert cli.truncate_text("abc", limit=5) == "abc"

    head = cli.truncate_text("abcdefghij", limit=4, keep_tail=False)
    assert head.startswith("abcd")
    assert "первые 4 из 10" in head

    tail = cli.truncate_text("abcdefghij", limit=4, keep_tail=True)
    assert tail.endswith("ghij")
    assert "последние 4 из 10" in tail


def test_get_diff_excludes_lock_files(monkeypatch):
    calls = []

    def fake_check_output(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["git", "merge-base"]:
            return "abc123\n"
        return "diff output"

    monkeypatch.setattr(cli.subprocess, "check_output", fake_check_output)

    diff = cli.get_diff("main")
    assert diff == "diff output"
    assert calls[1] == ["git", "diff", "abc123", "--", ".", *cli.DIFF_EXCLUDES]


def test_resolve_agent_priority_and_detection(monkeypatch):
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}" if name == "codex" else None)
    assert cli.resolve_agent(None) == "codex"

    monkeypatch.setenv("PITSTOP_AGENT", "agy")
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    assert cli.resolve_agent(None) == "agy"
    assert cli.resolve_agent("codex") == "codex"

    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        cli.resolve_agent(None)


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
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    stages = dict(cli.build_stages(2, "master"))
    stages["rebase"]()

    assert run_calls == [
        ["git", "fetch", "origin", "master"],
        ["git", "rebase", "origin/master"],
    ]


def test_rebase_branch_blocks_when_rebase_in_progress(monkeypatch):
    run_calls = []
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: True)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    with pytest.raises(SystemExit) as exc_info:
        cli.rebase_branch("main")

    msg = str(exc_info.value)
    assert "git rebase --continue" in msg
    assert "--from lint" in msg
    assert run_calls == []


def test_rebase_branch_blocks_when_dirty(monkeypatch):
    run_calls = []
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: True)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    with pytest.raises(SystemExit) as exc_info:
        cli.rebase_branch("main")

    assert "git stash" in str(exc_info.value)
    assert run_calls == []


def test_rebase_branch_shows_conflict_recovery_instructions(monkeypatch):
    states = iter([False, True])
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: next(states))
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)

    def fake_run(cmd):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(cli, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        cli.rebase_branch("main")

    msg = str(exc_info.value)
    assert "git rebase --continue" in msg
    assert "git rebase --abort" in msg
    assert "--from lint" in msg


def test_create_pr_skips_when_gh_missing(monkeypatch, capsys):
    run_calls = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    cli.create_pr()

    assert run_calls == []
    assert "gh" in capsys.readouterr().out


def test_create_pr_skips_when_open_pr_exists(monkeypatch, capsys):
    run_calls = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout='{"url": "https://github.com/u/r/pull/1", "state": "OPEN"}',
        ),
    )
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    cli.create_pr()

    assert run_calls == []
    assert "https://github.com/u/r/pull/1" in capsys.readouterr().out


def test_create_pr_creates_when_missing_or_closed(monkeypatch):
    run_calls = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))

    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    cli.create_pr()

    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout='{"url": "https://github.com/u/r/pull/1", "state": "CLOSED"}',
        ),
    )
    cli.create_pr()

    assert run_calls == [
        ["gh", "pr", "create", "--fill"],
        ["gh", "pr", "create", "--fill"],
    ]


def test_ai_review_no_fix_hides_and_rejects_f(monkeypatch):
    prompts = []
    agent_calls = []

    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x")
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agent_calls.append(kwargs) or "Some review",
    )

    def fake_input(prompt_text):
        prompts.append(prompt_text)
        return "f"

    monkeypatch.setattr("builtins.input", fake_input)

    with pytest.raises(SystemExit):
        cli.ai_review(max_fix_attempts=0)

    assert len(prompts) == 1
    assert "f —" not in prompts[0]
    assert len(agent_calls) == 1


def test_ai_review_handles_eof_cleanly(monkeypatch):
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x")
    monkeypatch.setattr(cli, "run_agent", lambda prompt, **kwargs: "Some review")
    monkeypatch.setattr("builtins.input", lambda _: (_ for _ in ()).throw(EOFError()))

    with pytest.raises(SystemExit) as exc_info:
        cli.ai_review()

    assert "нет интерактивного ввода" in str(exc_info.value)


def test_ai_review_handles_keyboard_interrupt_cleanly(monkeypatch):
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x")
    monkeypatch.setattr(cli, "run_agent", lambda prompt, **kwargs: "Some review")
    monkeypatch.setattr("builtins.input", lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))

    with pytest.raises(SystemExit) as exc_info:
        cli.ai_review()

    assert "Остановлено пользователем" in str(exc_info.value)


def test_main_checks_rebase_before_detached_head(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--local"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: Path("."))
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: True)
    monkeypatch.setattr(cli, "get_current_branch", lambda: "")

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    msg = str(exc_info.value)
    assert "git rebase --continue" in msg
    assert "git switch -c" not in msg


def test_get_repo_root_exits_outside_git_repo(monkeypatch):
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=128, stdout=""),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.get_repo_root()

    assert "git-репозиторием" in str(exc_info.value)


def test_ai_review_exits_on_empty_agent_response(monkeypatch):
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x")
    monkeypatch.setattr(cli, "run_agent", lambda prompt, **kwargs: "   ")
    monkeypatch.setattr(
        "builtins.input",
        lambda _: pytest.fail("input() should not be called on empty review"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.ai_review()

    assert "пустой ответ" in str(exc_info.value)


def test_run_agent_handles_timeout_cleanly(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(["agy"], 330)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        cli.run_agent("review", agent="agy")

    assert "таймаут" in str(exc_info.value)


def test_build_stages_lint_respects_no_fix(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts=2, agent="agy": recorded.append((cmd, max_attempts)),
    )

    dict(cli.build_stages(0))["lint"]()
    dict(cli.build_stages(2))["lint"]()

    assert recorded == [(cli.LINT_CHECK_CMD, 0), (cli.LINT_FIX_CMD, 2)]


def test_run_uses_argv_without_shell(monkeypatch):
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append((cmd, kwargs))

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    cli.run(["git", "status"])

    assert recorded == [(["git", "status"], {"check": True})]
    assert "shell" not in recorded[0][1]


def test_main_without_subcommand_prints_help_and_does_not_run(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pitstop"])
    monkeypatch.setattr(
        cli,
        "get_repo_root",
        lambda: pytest.fail("get_repo_root should not run without 'run' subcommand"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "usage: pitstop" in err
    assert "run" in err


def test_cli_version_flag(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pitstop", "--version"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    assert f"pitstop {cli.get_version()}" in capsys.readouterr().out


def test_build_parser_run_subcommand_flags():
    parser = cli.build_parser()
    args = parser.parse_args(
        ["run", "--from", "review", "--local", "--no-fix", "--max-fix", "1", "--agent", "codex"]
    )
    assert args.command == "run"
    assert args.start_from == "review"
    assert args.local is True
    assert args.no_fix is True
    assert args.max_fix == 1
    assert args.agent == "codex"
