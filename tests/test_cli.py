import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pitstop import cli, pr


def test_run_with_fix_passes_without_calling_ai(monkeypatch):
    calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (0, ""))
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: calls.append((args, kwargs)) or "")

    cli.run_with_fix("pytest", max_attempts=2)
    assert calls == []


def test_run_with_fix_recovers_after_ai_edit(monkeypatch):
    outcomes = iter([(1, "E   AssertionError: boom"), (0, "")])
    fingerprints = iter(["state-0", "state-1"])
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: next(outcomes))
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))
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
    fingerprints = iter(["state-0", "state-1", "state-2", "state-3"])

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (1, "lint error"))
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agy_calls.append(prompt) or "",
    )

    with pytest.raises(SystemExit):
        cli.run_with_fix("ruff check .", max_attempts=2)

    assert len(agy_calls) == 2


@pytest.mark.parametrize("code", [127, 126])
def test_run_with_fix_fails_fast_on_non_fixable_exit_codes(monkeypatch, code):
    agy_calls = []

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (code, "command error"))
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda *args, **kwargs: agy_calls.append(args) or "",
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.run_with_fix("ruff check --fix .", max_attempts=2)

    assert str(code) in str(exc_info.value)
    assert "AI-автоисправление здесь не поможет" in str(exc_info.value)
    assert agy_calls == []


def test_run_with_fix_fails_fast_on_uv_failed_to_spawn(monkeypatch):
    agy_calls = []
    uv_err = (
        "error: Failed to spawn: ruff\n"
        "  cause: No such file or directory (os error 2)"
    )

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (2, uv_err))
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda *args, **kwargs: agy_calls.append(args) or "",
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.run_with_fix("uv run ruff check --fix .", max_attempts=2)

    assert "AI-автоисправление здесь не поможет" in str(exc_info.value)
    assert agy_calls == []

    # Regular exit code 2 (e.g. pytest collection error) still invokes AI autofix.
    outcomes = iter([(2, "ERROR collecting tests/test_x.py"), (0, "1 passed")])
    fingerprints = iter(["s0", "s1"])
    monkeypatch.setattr(cli, "run_capture", lambda cmd: next(outcomes))
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))
    cli.run_with_fix("uv run pytest", max_attempts=2)
    assert len(agy_calls) == 1


def test_run_with_fix_stops_when_agent_makes_no_edits(monkeypatch):
    capture_calls = []
    agy_calls = []

    def fake_capture(cmd):
        capture_calls.append(cmd)
        return (1, "some failure")

    monkeypatch.setattr(cli, "run_capture", fake_capture)
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: "same-hash")
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agy_calls.append(prompt) or "",
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.run_with_fix("pytest", max_attempts=2)

    assert "не внёс правок" in str(exc_info.value)
    assert len(agy_calls) == 1
    assert len(capture_calls) == 1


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
    fingerprints = iter(["state-0", "state-1"])

    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()")
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))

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

    report = pr.PipelineReport(base_branch="main")
    cli.ai_review(max_fix_attempts=2, agent="agy", report=report)

    assert len(agy_calls) == 3
    assert agy_calls[0][2] is False and agy_calls[0][3] is True
    assert agy_calls[1][2] is True and "Bug found in x.py" in agy_calls[1][0]
    assert agy_calls[2][2] is False and agy_calls[2][3] is True
    assert fix_cmds == [cli.LINT_FIX_CMD, cli.TEST_CMD]
    review_rec = report.get("review")
    assert review_rec is not None
    assert review_rec.status == "passed"
    assert review_rec.fix_attempts == 1
    assert review_rec.summary == "AI review approved"
    assert "agy" not in review_rec.summary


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


def test_run_agent_passes_json_schema_and_cleans_temp_file(monkeypatch):
    agy_cmds = []
    structured_out = json.dumps(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "structured_output": {
                    "title": "feat: structured",
                    "summary": "- Sum",
                    "risks": "",
                },
            },
        }
    )

    def fake_agy_run(cmd, **kwargs):
        agy_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout=structured_out, stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_agy_run)

    out = cli.run_agent(
        "draft pr",
        agent="agy",
        allow_edits=False,
        capture=True,
        json_schema=pr.PR_RESPONSE_SCHEMA,
    )
    assert json.loads(out)["title"] == "feat: structured"
    assert "--json-schema" in agy_cmds[0]
    schema_idx = agy_cmds[0].index("--json-schema")
    assert json.loads(agy_cmds[0][schema_idx + 1]) == pr.PR_RESPONSE_SCHEMA

    codex_records = []

    def fake_codex_run(cmd, **kwargs):
        schema_arg_idx = cmd.index("--output-schema")
        schema_file = Path(cmd[schema_arg_idx + 1])
        assert schema_file.exists()
        assert json.loads(schema_file.read_text(encoding="utf-8")) == pr.PR_RESPONSE_SCHEMA
        codex_records.append((cmd, schema_file))
        if len(codex_records) == 2:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout='{"title":"t","summary":"s","risks":""}', stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_codex_run)

    codex_out = cli.run_agent(
        "draft pr",
        agent="codex",
        allow_edits=False,
        capture=True,
        json_schema=pr.PR_RESPONSE_SCHEMA,
    )
    assert json.loads(codex_out)["title"] == "t"
    assert codex_records[0][0][-1] == "-"
    assert not codex_records[0][1].exists()

    with pytest.raises(subprocess.CalledProcessError):
        cli.run_agent(
            "draft pr",
            agent="codex",
            allow_edits=False,
            capture=True,
            json_schema=pr.PR_RESPONSE_SCHEMA,
        )
    assert not codex_records[1][1].exists()


def test_parse_agy_stream_prefers_structured_output_over_text():
    stream = "\n".join(
        [
            json.dumps({"event": "step_update", "step_update": {"text_delta": "Проверяю diff..."}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "Проверяю diff...",
                        "structured_output": {
                            "title": "feat(pr): add preview",
                            "summary": "- Added --pr-preview",
                            "risks": "",
                        },
                    },
                }
            ),
        ]
    )

    parsed = json.loads(cli.parse_agy_stream(stream))
    assert parsed == {
        "title": "feat(pr): add preview",
        "summary": "- Added --pr-preview",
        "risks": "",
    }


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
    gh_creates = []
    answers = iter(["y", "y"])

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/pr",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: improve pr",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: improve pr", "summary": "- Updated x.py", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda base_branch, title, body, *, draft=False, **kwargs: gh_creates.append(
            (base_branch, title, body, draft)
        ),
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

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

    assert len(gh_creates) == 2
    assert gh_creates[0][0] == "main"
    assert gh_creates[0][1] == "feat: improve pr"
    assert "## Summary" in gh_creates[0][2]
    assert "## Verification" in gh_creates[0][2]


def test_run_gh_pr_create_uses_temp_body_file_and_cleans_up(monkeypatch):
    recorded = []

    def fake_run(cmd, **kwargs):
        body_file = Path(cmd[cmd.index("--body-file") + 1])
        assert body_file.exists()
        assert body_file.read_text(encoding="utf-8") == "## Summary\n\nBody text"
        assert "input" not in kwargs
        recorded.append((cmd, body_file))
        if len(recorded) == 2:
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    cli.run_gh_pr_create("main", "feat: temp file", "## Summary\n\nBody text")
    assert recorded[0][0][:6] == ["gh", "pr", "create", "--base", "main", "--title"]
    assert recorded[0][0][6] == "feat: temp file"
    assert not recorded[0][1].exists()

    with pytest.raises(subprocess.CalledProcessError):
        cli.run_gh_pr_create("main", "feat: temp file", "## Summary\n\nBody text")
    assert not recorded[1][1].exists()


def test_create_pr_fallback_fill_option(monkeypatch):
    run_calls = []

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/pr",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: x",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(cli, "run_agent", lambda prompt, **kwargs: "not json")
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))
    monkeypatch.setattr("builtins.input", lambda _: "f")

    cli.create_pr()
    cli.create_pr(base_branch="master")

    assert run_calls == [
        ["gh", "pr", "create", "--base", "main", "--fill"],
        ["gh", "pr", "create", "--base", "master", "--fill"],
    ]


def test_run_checked_stage_accumulates_fix_attempts(monkeypatch):
    outcomes = iter([(1, "All checks passed!"), (0, "All checks passed!"), (2, "All checks passed!")])
    monkeypatch.setattr(cli, "run_with_fix", lambda cmd, max_attempts, agent: next(outcomes))
    report = pr.PipelineReport(base_branch="main")

    cli._run_checked_stage("lint", cli.LINT_FIX_CMD, 2, "agy", report)
    assert report.get("lint").fix_attempts == 1

    cli._run_checked_stage("lint", cli.LINT_FIX_CMD, 2, "agy", report)
    assert report.get("lint").fix_attempts == 1

    cli._run_checked_stage("lint", cli.LINT_FIX_CMD, 2, "agy", report)
    assert report.get("lint").fix_attempts == 3


def test_create_pr_edit_then_create(monkeypatch):
    gh_creates = []
    answers = iter(["e", "y"])

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/pr",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: x",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: initial", "summary": "- Old summary", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        cli,
        "edit_draft_in_editor",
        lambda draft: pr.PRDraft(title="feat: edited", body="## Summary\n\nEdited body"),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda base_branch, title, body, *, draft=False, **kwargs: gh_creates.append(
            (base_branch, title, body, draft)
        ),
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    cli.create_pr()

    assert gh_creates == [("main", "feat: edited", "## Summary\n\nEdited body", False)]


@pytest.mark.parametrize(
    "user_action",
    [
        lambda _: "n",
        lambda _: (_ for _ in ()).throw(EOFError()),
        lambda _: (_ for _ in ()).throw(KeyboardInterrupt()),
    ],
)
def test_create_pr_cancels_cleanly(monkeypatch, user_action):
    gh_creates = []

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/pr",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: x",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: x", "summary": "- Sum", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda *args, **kwargs: gh_creates.append(args),
    )
    monkeypatch.setattr("builtins.input", user_action)

    with pytest.raises(SystemExit):
        cli.create_pr()

    assert gh_creates == []


def test_create_pr_preview_only_skips_gh_and_input(monkeypatch, capsys):
    gh_creates = []

    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/preview",
            "head_sha": "def5678",
            "merge_base": "000111",
            "commits": "- def5678 feat: preview",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 2",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: preview", "summary": "- Added preview", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _: pytest.fail("input() must not be called in preview_only mode"),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda *args, **kwargs: gh_creates.append(args),
    )

    cli.create_pr(preview_only=True)

    out = capsys.readouterr().out
    assert "Title: feat: preview" in out
    assert "--pr-preview" in out
    assert gh_creates == []


@pytest.mark.parametrize("dirty", [True, False])
def test_create_pr_warns_on_uncommitted_changes(monkeypatch, capsys, dirty):
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: dirty)
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/preview",
            "head_sha": "def5678",
            "merge_base": "000111",
            "commits": "- def5678 feat: preview",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 2",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: preview", "summary": "- Added preview", "risks": ""}
        ),
    )

    cli.create_pr(preview_only=True)

    out = capsys.readouterr().out
    if dirty:
        assert "незакоммиченные правки" in out
    else:
        assert "незакоммиченные правки" not in out


def test_create_pr_falls_back_with_reason_on_agent_timeout(monkeypatch, capsys):
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/preview",
            "head_sha": "def5678",
            "merge_base": "000111",
            "commits": "- def5678 feat: timeout fallback",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 2",
        },
    )

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["agy"], 330)

    monkeypatch.setattr(cli.subprocess, "run", raise_timeout)

    cli.create_pr(agent="agy", preview_only=True)

    out = capsys.readouterr().out
    assert "причина: Агент 'agy' не ответил за 330 сек (таймаут)." in out
    assert "Title: feat: timeout fallback" in out


def test_main_from_pr_with_preview_resolves_agent_and_skips_push(monkeypatch):
    resolved_agents = []
    executed_stages = []
    captured_reports = []

    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "pr", "--pr-preview", "--pr-lang", "ru"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: Path("."))
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: f"/bin/{name}" if name == "codex" else None,
    )
    monkeypatch.setattr(
        cli,
        "resolve_agent",
        lambda requested: resolved_agents.append(requested) or "codex",
    )

    def fake_create_pr(
        base_branch="main",
        agent="agy",
        report=None,
        *,
        pr_lang="en",
        preview_only=False,
        yes=False,
        draft=False,
    ):
        executed_stages.append(("pr", base_branch, agent, pr_lang, preview_only))
        captured_reports.append(report)

    monkeypatch.setattr(cli, "create_pr", fake_create_pr)
    monkeypatch.setattr(
        cli,
        "push_branch",
        lambda *args, **kwargs: pytest.fail("push_branch should be skipped with --pr-preview"),
    )

    cli.main()

    assert resolved_agents == [None]
    assert executed_stages == [("pr", "main", "codex", "ru", True)]
    report = captured_reports[0]
    assert [s.name for s in report.stages] == ["rebase", "lint", "test", "review"]
    assert all(s.status == "not_run" for s in report.stages)


def test_main_from_push_runs_without_agent_in_path(monkeypatch):
    pushed = []
    pr_calls = []

    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "push"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: Path("."))
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli, "push_branch", lambda base_branch, **kwargs: pushed.append(base_branch)
    )
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base_branch="main", agent="agy", report=None, *, pr_lang="en", preview_only=False, yes=False, draft=False: pr_calls.append(
            (base_branch, agent, pr_lang, preview_only)
        ),
    )

    cli.main()

    assert pushed == ["main"]
    assert pr_calls == [("main", None, "en", False)]


def test_main_from_push_fails_when_explicit_agent_missing(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "push", "--agent", "codex"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: Path("."))
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli,
        "push_branch",
        lambda base_branch: pytest.fail("push_branch should not run with missing explicit --agent"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert "codex" in str(exc_info.value)


def test_main_from_push_fails_when_env_agent_invalid(monkeypatch):
    monkeypatch.setenv("PITSTOP_AGENT", "codeex")
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "push"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: Path("."))
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}" if name == "agy" else None)
    monkeypatch.setattr(
        cli,
        "push_branch",
        lambda base_branch: pytest.fail("push_branch should not run with invalid PITSTOP_AGENT"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert "codeex" in str(exc_info.value)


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
        [
            "run",
            "--from",
            "review",
            "--local",
            "--no-fix",
            "--max-fix",
            "1",
            "--agent",
            "codex",
            "--pr-lang",
            "ru",
            "--pr-preview",
        ]
    )
    assert args.command == "run"
    assert args.start_from == "review"
    assert args.local is True
    assert args.no_fix is True
    assert args.max_fix == 1
    assert args.agent == "codex"
    assert args.pr_lang == "ru"
    assert args.pr_preview is True


def test_parse_skip_stages_variants_and_validation():
    assert cli.parse_skip_stages(None) == frozenset()
    assert cli.parse_skip_stages([]) == frozenset()
    assert cli.parse_skip_stages(["lint"]) == frozenset({"lint"})
    assert cli.parse_skip_stages(["lint", "test"]) == frozenset({"lint", "test"})
    assert cli.parse_skip_stages(["lint, test", "review"]) == frozenset(
        {"lint", "test", "review"}
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.parse_skip_stages(["lint,unknown"])
    assert "unknown" in str(exc_info.value)


def test_main_init_creates_and_respects_force(monkeypatch, tmp_path: Path, capsys):
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)

    monkeypatch.setattr(sys, "argv", ["pitstop", "init"])
    cli.main()
    cfg_path = tmp_path / cli.CONFIG_FILENAME
    assert cfg_path.is_file()
    init_out = capsys.readouterr().out
    assert "Создан" in init_out
    assert "pitstop init --global" in init_out

    cfg_path.write_text('[pipeline]\nskip = ["lint"]\n', encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "--force" in str(exc_info.value)

    monkeypatch.setattr(sys, "argv", ["pitstop", "init", "--force"])
    cli.main()
    assert 'lint = "uv run ruff check ."' in cfg_path.read_text(encoding="utf-8")


def test_main_init_global_creates_outside_git_repo_and_hides_hint(
    monkeypatch, tmp_path: Path, capsys
):
    monkeypatch.setattr(
        cli,
        "get_repo_root",
        lambda: pytest.fail("init --global must not require a git repo"),
    )
    monkeypatch.setattr(sys, "argv", ["pitstop", "init", "--global"])
    cli.main()
    global_path = cli.get_user_config_path()
    assert global_path.is_file()
    assert "Создан" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "--global --force" in str(exc_info.value)

    monkeypatch.setattr(sys, "argv", ["pitstop", "init", "--global", "--force"])
    cli.main()
    assert '# review = ["codex", "agy"]' in global_path.read_text(encoding="utf-8")

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setattr(cli, "get_repo_root", lambda: repo_dir)
    monkeypatch.setattr(sys, "argv", ["pitstop", "init"])
    cli.main()
    assert "pitstop init --global" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["pitstop", "run", "--from", "lint", "--local"],
        ["pitstop", "run", "--from", "test", "--local"],
        ["pitstop", "run", "--from", "review", "--local"],
    ],
)
def test_main_fails_closed_when_config_missing_and_checks_may_run(
    monkeypatch, tmp_path: Path, argv: list[str]
):
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "rebase_branch", lambda base_branch: None)
    monkeypatch.setattr(cli, "resolve_agent", lambda requested: pytest.fail("agent should not run"))

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    msg = str(exc_info.value)
    assert ".pitstop.toml" in msg
    assert "pitstop init" in msg


@pytest.mark.parametrize(
    "argv",
    [
        ["pitstop", "run", "--local"],
        ["pitstop", "run", "--skip", "lint,test,review", "--local", "--agent", "codex"],
    ],
)
def test_main_validates_agent_before_rebase(monkeypatch, tmp_path: Path, argv: list[str]):
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli,
        "rebase_branch",
        lambda base_branch: pytest.fail("rebase must not run when required agent is missing"),
    )

    with pytest.raises(SystemExit):
        cli.main()


def test_main_loads_config_after_rebase(monkeypatch, tmp_path: Path):
    events = []

    def fake_rebase(base_branch):
        events.append(("rebase", base_branch))
        (tmp_path / cli.CONFIG_FILENAME).write_text(
            '[commands]\nlint = "rebased-lint"\ntest = "rebased-test"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(
        sys, "argv", ["pitstop", "run", "--local", "--no-fix", "--skip", "review"]
    )
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "rebase_branch", fake_rebase)
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: events.append(("cmd", cmd)) or (0, "ok"),
    )

    cli.main()
    assert events == [
        ("rebase", "main"),
        ("cmd", "rebased-lint"),
        ("cmd", "rebased-test"),
    ]


def test_main_allows_missing_config_when_lint_and_test_skipped(
    monkeypatch, tmp_path: Path
):
    executed = []
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--skip", "lint,test,review", "--local"],
    )
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli, "rebase_branch", lambda base_branch: executed.append(("rebase", base_branch))
    )
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)

    cli.main()
    assert executed == [("rebase", "main")]


def test_main_allows_missing_config_from_pr_but_rejects_broken_config(
    monkeypatch, tmp_path: Path
):
    called = []
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "pr", "--pr-preview"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli, "create_pr", lambda *args, **kwargs: called.append("pr")
    )

    cli.main()
    assert called == ["pr"]

    (tmp_path / cli.CONFIG_FILENAME).write_text("[broken", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "TOML" in str(exc_info.value)


def test_main_uses_configured_commands_and_handles_disabled_and_skip(
    monkeypatch, tmp_path: Path
):
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        "[commands]\n"
        'lint = "custom-lint"\n'
        'lint_fix = "custom-lint --fix"\n'
        "\n"
        "[pipeline]\n"
        'skip = ["test"]\n',
        encoding="utf-8",
    )
    run_cmds = []
    captured_reports = []

    monkeypatch.setattr(
        sys, "argv", ["pitstop", "run", "--from", "lint", "--pr-preview"]
    )
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "resolve_agent", lambda requested: "agy")
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: run_cmds.append(cmd) or (0, "ok"),
    )
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda *args, **kwargs: kwargs["report"].record(
            pr.StageRecord(name="review", status="passed", summary="AI review approved")
        ),
    )
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base_branch, agent, report, **kwargs: captured_reports.append(report),
    )

    cli.main()
    assert run_cmds == ["custom-lint --fix"]
    report = captured_reports[0]
    assert report.get("lint").command == "custom-lint --fix"
    assert report.get("test").status == "skipped"
    assert report.get("test").summary == "disabled in .pitstop.toml"

    captured_reports.clear()
    run_cmds.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "lint", "--skip", "lint", "--pr-preview"],
    )
    cli.main()
    assert run_cmds == []
    assert captured_reports[0].get("lint").status == "skipped"
    assert captured_reports[0].get("lint").summary == "skipped via --skip"


def test_ai_review_fix_respects_skip_stages_and_commands(monkeypatch):
    fix_cmds = []
    answers = iter(["f", "y"])
    fingerprints = iter(["state-0", "state-1"])
    commands = cli.CommandsConfig(
        lint="make lint",
        lint_fix="make lint-fix",
        test="make test",
    )

    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()"
    )
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: "Fix me")
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts=2, agent="agy": fix_cmds.append(cmd),
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    cli.ai_review(
        max_fix_attempts=2,
        agent="agy",
        skip_stages=frozenset({"test"}),
        commands=commands,
    )
    assert fix_cmds == ["make lint-fix"]


def test_get_worktree_fingerprint_handles_non_ascii_binary_and_head_changes(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init"], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], check=True)

    # Non-ASCII untracked file with spaces
    cyrillic = tmp_path / "новый файл.py"
    cyrillic.write_text("x = 1\n", encoding="utf-8")
    fp1 = cli._get_worktree_fingerprint()
    cyrillic.write_text("x = 2\n", encoding="utf-8")
    fp2 = cli._get_worktree_fingerprint()
    assert fp1 is not None and fp2 is not None
    assert fp1 != fp2

    # Repeated edits to a tracked binary file
    bin_file = tmp_path / "data.bin"
    bin_file.write_bytes(b"\x00\x01\x02\x03")
    subprocess.run(["git", "add", "data.bin"], check=True)
    subprocess.run(["git", "commit", "-m", "init"], check=True, capture_output=True)
    cyrillic.unlink()

    bin_file.write_bytes(b"\x00\x01\x02\x04")
    bin_fp1 = cli._get_worktree_fingerprint()
    bin_file.write_bytes(b"\x00\x01\x02\x05")
    bin_fp2 = cli._get_worktree_fingerprint()
    assert bin_fp1 is not None and bin_fp2 is not None
    assert bin_fp1 != bin_fp2

    # Clean worktree fingerprint changes when HEAD advances
    subprocess.run(["git", "add", "data.bin"], check=True)
    subprocess.run(["git", "commit", "-m", "bin1"], check=True, capture_output=True)
    head_fp1 = cli._get_worktree_fingerprint()
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "note.txt"], check=True)
    subprocess.run(["git", "commit", "-m", "bin2"], check=True, capture_output=True)
    head_fp2 = cli._get_worktree_fingerprint()
    assert head_fp1 is not None and head_fp2 is not None
    assert head_fp1 != head_fp2


def test_get_worktree_fingerprint_returns_none_on_missing_git_or_diff_error(monkeypatch):
    def raise_missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(cli.subprocess, "run", raise_missing)
    assert cli._get_worktree_fingerprint() is None

    def fail_diff(cmd, **kwargs):
        if cmd[:2] == ["git", "diff"]:
            return SimpleNamespace(returncode=128, stdout=b"")
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(cli.subprocess, "run", fail_diff)
    assert cli._get_worktree_fingerprint() is None


def test_main_non_ai_run_ignores_missing_env_agent_but_validates_explicit_flag(
    monkeypatch, tmp_path: Path
):
    executed = []
    monkeypatch.setenv("PITSTOP_AGENT", "codex")
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli, "rebase_branch", lambda base_branch: executed.append(("rebase", base_branch))
    )
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)

    monkeypatch.setattr(
        sys, "argv", ["pitstop", "run", "--skip", "lint,test,review", "--local"]
    )
    cli.main()
    assert executed == [("rebase", "main")]

    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--skip", "lint,test,review", "--local", "--agent", "codex"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "codex" in str(exc_info.value)


def test_get_worktree_fingerprint_uses_repo_root_and_total_budget(
    tmp_path: Path, monkeypatch
):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subdir = tmp_path / "sub"
    subdir.mkdir()
    monkeypatch.chdir(subdir)

    target = tmp_path / "root_note.txt"
    target.write_text("v1\n", encoding="utf-8")
    fp1 = cli._get_worktree_fingerprint()
    target.write_text("v2\n", encoding="utf-8")
    fp2 = cli._get_worktree_fingerprint()
    assert fp1 is not None and fp2 is not None
    assert fp1 != fp2

    # Exhaust total budget across multiple untracked files (not per file).
    monkeypatch.setattr(cli, "MAX_UNTRACKED_HASH_BYTES", 5)
    target.unlink()
    f_a = tmp_path / "a.txt"
    f_b = tmp_path / "b.txt"
    f_a.write_bytes(b"1234")  # 4 bytes <= 5 remaining -> hashed; 1 byte left
    f_b.write_bytes(b"abcd")  # 4 bytes > 1 remaining -> metadata only
    digest_calls = []
    real_file_digest = cli.hashlib.file_digest

    def tracking_digest(fh, algo):
        digest_calls.append(Path(fh.name).name)
        return real_file_digest(fh, algo)

    monkeypatch.setattr(cli.hashlib, "file_digest", tracking_digest)
    assert cli._get_worktree_fingerprint() is not None
    assert digest_calls == ["a.txt"]


def test_get_worktree_fingerprint_disables_ext_diff_and_textconv(
    tmp_path: Path, monkeypatch
):
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "--show-toplevel"]:
            return SimpleNamespace(returncode=0, stdout=str(tmp_path).encode() + b"\n")
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli._get_worktree_fingerprint() is not None

    diff_cmds = [cmd for cmd in recorded if cmd[:2] == ["git", "diff"]]
    assert diff_cmds == [
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--binary"],
        ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary"],
    ]


def test_main_pipeline_skip_skips_rebase_and_combines_with_cli_skip(
    monkeypatch, tmp_path: Path
):
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        "[commands]\n"
        'lint = "echo lint"\n'
        'test = "echo test"\n'
        "\n"
        "[pipeline]\n"
        'skip = ["rebase", "review"]\n',
        encoding="utf-8",
    )
    captured_reports = []
    run_cmds = []

    monkeypatch.setattr(
        sys, "argv", ["pitstop", "run", "--skip", "test", "--pr-preview", "--no-fix"]
    )
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli,
        "rebase_branch",
        lambda base_branch: pytest.fail("rebase must be skipped via [pipeline] skip"),
    )
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: run_cmds.append(cmd) or (0, "ok"),
    )
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base_branch, agent, report, **kwargs: captured_reports.append(report),
    )

    cli.main()
    assert run_cmds == ["echo lint"]
    report = captured_reports[0]
    assert report.get("rebase").status == "skipped"
    assert report.get("rebase").summary == "disabled in .pitstop.toml"
    assert report.get("test").status == "skipped"
    assert report.get("test").summary == "skipped via --skip"
    assert report.get("review").status == "skipped"
    assert report.get("review").summary == "disabled in .pitstop.toml"


def test_main_pr_lang_precedence_with_repo_and_user_configs(
    monkeypatch, tmp_path: Path
):
    global_path = cli.get_user_config_path()
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text('[pr]\nlang = "ru"\n', encoding="utf-8")

    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)

    seen_langs = []
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base_branch, agent, report, *, pr_lang, preview_only, **kwargs: seen_langs.append(
            pr_lang
        ),
    )

    # User config applies when repo config has no [pr]
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "pr", "--pr-preview"])
    cli.main()

    # Repo config overrides user config
    (tmp_path / cli.CONFIG_FILENAME).write_text('[pr]\nlang = "en"\n', encoding="utf-8")
    cli.main()

    # Env overrides repo config
    monkeypatch.setenv("PITSTOP_PR_LANG", "ru")
    cli.main()

    # CLI overrides env
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "pr", "--pr-preview", "--pr-lang", "en"],
    )
    cli.main()

    assert seen_langs == ["ru", "en", "ru", "en"]


def test_main_cross_agent_review_and_default_from_user_config(
    monkeypatch, tmp_path: Path
):
    global_path = cli.get_user_config_path()
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text(
        "[agents]\n"
        'default = ["agy", "codex"]\n'
        'review = ["codex", "agy"]\n',
        encoding="utf-8",
    )
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        '[commands]\nlint = "echo lint"\n[pipeline]\nskip = ["rebase", "test"]\n',
        encoding="utf-8",
    )
    recorded = {}

    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--pr-preview"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: recorded.setdefault("lint_agent", agent)
        and (0, "ok"),
    )
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda max_fix, base, agent, **kwargs: recorded.update(
            {"review_agent": agent, "fix_agent": kwargs.get("fix_agent")}
        ),
    )
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base, agent, report, **kwargs: recorded.update({"pr_agent": agent}),
    )

    cli.main()
    assert recorded["lint_agent"] == ("agy", "codex")
    assert recorded["review_agent"] == ("codex", "agy")
    assert recorded["fix_agent"] == ("agy", "codex")
    assert recorded["pr_agent"] == ("agy", "codex")


def test_main_explicit_review_agent_and_env_override_without_fallback(
    monkeypatch, tmp_path: Path
):
    global_path = cli.get_user_config_path()
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text(
        '[agents]\ndefault = ["agy", "codex"]\nreview = ["codex", "agy"]\n',
        encoding="utf-8",
    )
    seen = {}
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda max_fix, base, agent, **kwargs: seen.update(
            {"review_agent": agent, "fix_agent": kwargs.get("fix_agent")}
        ),
    )

    monkeypatch.setenv("PITSTOP_REVIEW_AGENT", "agy")
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "review", "--skip", "lint,test", "--local"],
    )
    cli.main()
    assert seen["review_agent"] == "agy"
    assert seen["fix_agent"] == ("agy", "codex")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pitstop",
            "run",
            "--from",
            "review",
            "--skip",
            "lint,test",
            "--local",
            "--agent",
            "agy",
            "--review-agent",
            "codex",
        ],
    )
    cli.main()
    assert seen["review_agent"] == "codex"
    assert seen["fix_agent"] == "agy"


def test_ai_review_falls_back_on_error_and_empty_response(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x"
    )

    def fake_agent(prompt, *, agent, allow_edits=False, capture=False):
        calls.append(agent)
        if agent == "codex":
            raise subprocess.CalledProcessError(1, ["codex"])
        return "Looks good from agy"

    monkeypatch.setattr(cli, "run_agent", fake_agent)
    monkeypatch.setattr("builtins.input", lambda _: "y")

    cli.ai_review(agent=("codex", "agy"))
    assert calls == ["codex", "agy"]
    assert "переключаюсь на 'agy'" in capsys.readouterr().out

    calls.clear()

    def empty_then_ok(prompt, *, agent, allow_edits=False, capture=False):
        calls.append(agent)
        return "   " if agent == "codex" else "Valid review"

    monkeypatch.setattr(cli, "run_agent", empty_then_ok)
    cli.ai_review(agent=("codex", "agy"))
    assert calls == ["codex", "agy"]
    assert "пустой ответ" in capsys.readouterr().out


def test_run_with_fix_fallback_only_when_worktree_unchanged(monkeypatch):
    # Case 1: failed agent did not edit files -> fallback succeeds
    capture_outcomes = iter([(1, "err"), (0, "ok")])
    calls = []

    def fail_no_edit(prompt, *, agent, allow_edits=False, **kwargs):
        calls.append(agent)
        if agent == "agy":
            raise subprocess.TimeoutExpired(["agy"], 330)
        return ""

    fp_seq = iter(["s0", "s0", "s0", "s1"])
    monkeypatch.setattr(cli, "run_capture", lambda cmd: next(capture_outcomes))
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fp_seq))
    monkeypatch.setattr(cli, "run_agent", fail_no_edit)

    attempts, _ = cli.run_with_fix("pytest", max_attempts=2, agent=("agy", "codex"))
    assert attempts == 1
    assert calls == ["agy", "codex"]

    # Case 2: failed agent already modified files -> must NOT switch to fallback
    calls.clear()
    fp_dirty = iter(["before", "before", "after-dirty"])

    def fail_after_edit(prompt, *, agent, allow_edits=False, **kwargs):
        calls.append(agent)
        raise subprocess.CalledProcessError(1, [agent])

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (1, "err"))
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fp_dirty))
    monkeypatch.setattr(cli, "run_agent", fail_after_edit)

    with pytest.raises(subprocess.CalledProcessError):
        cli.run_with_fix("pytest", max_attempts=2, agent=("agy", "codex"))
    assert calls == ["agy"]


def test_main_cli_agent_overrides_user_config_review_agent(monkeypatch, tmp_path: Path):
    global_path = cli.get_user_config_path()
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text(
        '[agents]\ndefault = ["agy", "codex"]\nreview = ["agy", "codex"]\n',
        encoding="utf-8",
    )
    seen = {}
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda max_fix, base, agent, **kwargs: seen.update(
            {"review_agent": agent, "fix_agent": kwargs.get("fix_agent")}
        ),
    )

    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "review", "--skip", "lint,test", "--local", "--agent", "codex"],
    )
    cli.main()
    assert seen["review_agent"] == "codex"
    assert seen["fix_agent"] == "codex"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pitstop",
            "run",
            "--from",
            "review",
            "--skip",
            "lint,test",
            "--local",
            "--agent",
            "agy",
            "--review-agent",
            "codex",
        ],
    )
    cli.main()
    assert seen["review_agent"] == "codex"
    assert seen["fix_agent"] == "agy"


def test_main_recomputes_agents_after_rebase_changes_pipeline_skip(
    monkeypatch, tmp_path: Path
):
    global_path = cli.get_user_config_path()
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text(
        '[agents]\ndefault = ["agy"]\nreview = ["codex"]\n',
        encoding="utf-8",
    )
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        '[commands]\nlint = "echo lint"\n[pipeline]\nskip = ["lint", "test"]\n',
        encoding="utf-8",
    )

    def fake_rebase(base_branch):
        (tmp_path / cli.CONFIG_FILENAME).write_text(
            '[commands]\nlint = "echo lint"\ntest = "echo test"\n',
            encoding="utf-8",
        )

    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--local"])
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "rebase_branch", fake_rebase)
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: f"/bin/{name}" if name == "codex" else None
    )
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda *args, **kwargs: pytest.fail("lint must not run without required default agent"),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "agy" in str(exc_info.value)


def test_build_stages_and_ai_review_do_not_fallback_to_agy_when_default_missing(
    monkeypatch, capsys
):
    captured = {}
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda max_fix, base, agent, **kwargs: captured.update(
            {"review_agent": agent, "fix_agent": kwargs.get("fix_agent")}
        ),
    )
    dict(cli.build_stages(2, "main", None, review_agent="codex"))["review"]()
    assert captured == {"review_agent": "codex", "fix_agent": ()}

    monkeypatch.undo()
    prompts = []
    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x"
    )
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: "Review note")
    monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or "f")

    with pytest.raises(SystemExit) as exc_info:
        cli.ai_review(max_fix_attempts=2, agent="codex", fix_agent=())

    assert "Агент для исправлений не найден" in str(exc_info.value)
    assert "agy" not in prompts[0]
    assert "f —" not in prompts[0]
    assert "Автоисправление (f) недоступно" in capsys.readouterr().out

    monkeypatch.setattr(cli, "run_capture", lambda cmd: (1, "boom"))
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda *args, **kwargs: pytest.fail("run_agent must not run with empty agent"),
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.run_with_fix("pytest", max_attempts=1, agent=())
    assert "Агент для автоисправления не найден" in str(exc_info.value)


def test_resolve_agent_chain_only_enables_fallback_with_explicit_priority(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")

    assert cli.resolve_agent_chain(None) == ("agy",)
    assert cli.resolve_agent_chain(None, priority=("agy", "codex")) == ("agy", "codex")
    assert cli.resolve_agent_chain(None, priority=("codex", "agy")) == ("codex", "agy")


def test_build_parser_yes_draft_and_ready_flags():
    parser = cli.build_parser()
    assert parser.parse_args(["run", "-y"]).yes is True
    assert parser.parse_args(["run", "--yes"]).yes is True
    assert parser.parse_args(["run", "--draft"]).draft is True
    assert parser.parse_args(["run", "--ready"]).ready is True
    default_args = parser.parse_args(["run"])
    assert default_args.yes is False
    assert default_args.draft is False
    assert default_args.ready is False

    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--draft", "--ready"])


def test_ai_review_yes_skips_input_and_records_completion(monkeypatch, capsys):
    agent_calls = []
    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x = 1"
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agent_calls.append(kwargs) or "Looks ok",
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _: pytest.fail("input() must not be called with yes=True"),
    )

    report = pr.PipelineReport(base_branch="main")
    cli.ai_review(max_fix_attempts=2, agent="agy", report=report, yes=True)

    assert len(agent_calls) == 1
    assert agent_calls[0]["allow_edits"] is False
    rec = report.get("review")
    assert rec is not None
    assert rec.status == "needs_review"
    assert rec.fix_attempts == 0
    assert rec.summary == "AI review ran (-y, findings not triaged)"
    assert "Режим -y" in capsys.readouterr().out


def test_run_gh_pr_create_draft_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or SimpleNamespace(returncode=0),
    )

    cli.run_gh_pr_create("main", "feat: ready", "body", draft=False)
    cli.run_gh_pr_create(
        "main",
        "feat: draft",
        "body",
        draft=True,
        non_interactive=True,
    )

    assert "--draft" not in calls[0][0]
    assert "--head" not in calls[0][0]
    assert "stdin" not in calls[0][1]
    assert "env" not in calls[0][1]

    assert "--draft" in calls[1][0]
    assert "--head" not in calls[1][0]
    assert calls[1][1]["stdin"] is subprocess.DEVNULL
    assert calls[1][1]["env"]["GH_PROMPT_DISABLED"] == "1"


@pytest.mark.parametrize("draft_flag", [True, False])
def test_create_pr_yes_creates_without_input(monkeypatch, draft_flag):
    gh_calls = []
    view_kwargs = []

    def fake_subprocess_run(cmd, **kwargs):
        view_kwargs.append((cmd, kwargs))
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/headless",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: headless",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: headless", "summary": "- Added -y", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda base_branch, title, body, *, draft=False, non_interactive=False: gh_calls.append(
            (base_branch, title, draft, non_interactive)
        ),
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _: pytest.fail("input() must not be called with yes=True"),
    )

    cli.create_pr(yes=True, draft=draft_flag)
    assert view_kwargs[0][1]["stdin"] is subprocess.DEVNULL
    assert view_kwargs[0][1]["env"]["GH_PROMPT_DISABLED"] == "1"
    assert gh_calls == [("main", "feat: headless", draft_flag, True)]


def test_create_pr_preview_only_with_yes_and_draft_skips_gh_and_input(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: pytest.fail("gh must not be checked in preview_only"),
    )
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/preview",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: preview",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: preview", "summary": "- Preview", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _: pytest.fail("input() must not be called in preview_only"),
    )

    cli.create_pr(preview_only=True, yes=True, draft=True)
    out = capsys.readouterr().out
    assert "Draft PR не отправлен" in out


def test_create_pr_interactive_draft_passes_flag_on_y_and_f(monkeypatch):
    gh_calls = []
    run_calls = []
    prompts = []
    answers = iter(["y", "f"])

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    monkeypatch.setattr(
        cli,
        "get_pr_git_context",
        lambda base_branch, excludes: {
            "head_branch": "feat/draft",
            "head_sha": "abc1234",
            "merge_base": "000111",
            "commits": "- abc1234 feat: draft",
            "diff_stat": " 1 file changed",
            "diff": "diff --git a/x.py b/x.py\n+x = 1",
        },
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: json.dumps(
            {"title": "feat: draft", "summary": "- Draft", "risks": ""}
        ),
    )
    monkeypatch.setattr(
        cli,
        "run_gh_pr_create",
        lambda base_branch, title, body, *, draft=False, **kwargs: gh_calls.append(draft),
    )
    monkeypatch.setattr(cli, "run", lambda cmd: run_calls.append(cmd))
    monkeypatch.setattr(
        "builtins.input", lambda p: prompts.append(p) or next(answers)
    )

    cli.create_pr(draft=True)
    cli.create_pr(draft=True)

    assert all("Draft PR?" in p for p in prompts)
    assert gh_calls == [True]
    assert run_calls == [["gh", "pr", "create", "--base", "main", "--fill", "--draft"]]


@pytest.mark.parametrize(
    ("argv", "config_text", "expected_yes", "expected_draft"),
    [
        (["pitstop", "run", "--from", "pr", "-y"], None, True, True),
        (["pitstop", "run", "--from", "pr", "-y", "--ready"], None, True, False),
        (
            ["pitstop", "run", "--from", "pr", "-y"],
            "[pr]\ndraft = false\n",
            True,
            False,
        ),
        (["pitstop", "run", "--from", "pr", "--draft"], None, False, True),
    ],
)
def test_main_resolves_yes_and_pr_draft(
    monkeypatch, tmp_path: Path, argv, config_text, expected_yes, expected_draft
):
    if config_text is not None:
        (tmp_path / cli.CONFIG_FILENAME).write_text(config_text, encoding="utf-8")

    captured = []
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        cli,
        "create_pr",
        lambda base_branch="main", agent="agy", report=None, **kwargs: captured.append(
            (kwargs.get("yes"), kwargs.get("draft"))
        ),
    )

    cli.main()
    assert captured == [(expected_yes, expected_draft)]


def test_main_final_message_reflects_needs_review(monkeypatch, tmp_path: Path, capsys):
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        '[pipeline]\nskip = ["lint", "test"]\n', encoding="utf-8"
    )
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "resolve_agent_chain", lambda *args, **kwargs: ("agy",))

    def fake_review_needs(max_fix, base, agent, report=None, **kwargs):
        if report is not None:
            report.record(
                pr.StageRecord(
                    name="review",
                    status="needs_review",
                    summary="AI review ran (-y, findings not triaged)",
                )
            )

    monkeypatch.setattr(cli, "ai_review", fake_review_needs)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "review", "--local", "-y"])
    cli.main()
    out_needs = capsys.readouterr().out
    assert "AI-ревью требует ручной проверки" in out_needs
    assert "Все стадии пройдены" not in out_needs

    def fake_review_passed(max_fix, base, agent, report=None, **kwargs):
        if report is not None:
            report.record(
                pr.StageRecord(
                    name="review",
                    status="passed",
                    summary="AI review approved",
                )
            )

    monkeypatch.setattr(cli, "ai_review", fake_review_passed)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "--from", "review", "--local"])
    cli.main()
    out_ok = capsys.readouterr().out
    assert "Все стадии пройдены" in out_ok


def test_resolve_max_review_rounds():
    assert cli.resolve_max_review_rounds(None, max_fix=2, yes=False) == 2
    assert cli.resolve_max_review_rounds(None, max_fix=2, yes=True) == 0
    assert cli.resolve_max_review_rounds(3, max_fix=2, yes=True) == 0
    assert cli.resolve_max_review_rounds(0, max_fix=2, yes=False) == 0
    assert cli.resolve_max_review_rounds(3, max_fix=2, yes=False) == 3
    assert cli.resolve_max_review_rounds(-2, max_fix=2, yes=False) == 0
    assert cli.resolve_max_review_rounds(3, max_fix=0, yes=False) == 0


def test_build_parser_max_review_rounds():
    parser = cli.build_parser()
    assert parser.parse_args(["run"]).max_review_rounds is None
    assert parser.parse_args(["run", "--max-review-rounds", "0"]).max_review_rounds == 0
    assert parser.parse_args(["run", "--max-review-rounds", "3"]).max_review_rounds == 3


def test_ai_review_enforces_max_review_rounds_limit(monkeypatch, capsys):
    prompts = []
    fix_cmds = []
    fingerprints = iter(["state-0", "state-1"])
    answers = iter(["f", "f"])

    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()"
    )
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(cli, "run_agent", lambda *args, **kwargs: "Still needs fix")
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts=2, agent="agy": fix_cmds.append(cmd),
    )
    monkeypatch.setattr(
        "builtins.input", lambda p: prompts.append(p) or next(answers)
    )

    with pytest.raises(SystemExit):
        cli.ai_review(max_fix_attempts=2, agent="agy", max_review_rounds=1)

    assert len(prompts) == 2
    assert "(1/1)" in prompts[0]
    assert "f —" not in prompts[1]
    assert fix_cmds == [cli.LINT_FIX_CMD, cli.TEST_CMD]
    assert "лимит раундов автоисправления review (1/1)" in capsys.readouterr().out

    # Continuing with 'y' at the limit records fix_attempts == 1
    prompts.clear()
    fingerprints = iter(["state-0", "state-1"])
    answers = iter(["f", "y"])
    report = pr.PipelineReport(base_branch="main")
    cli.ai_review(
        max_fix_attempts=2, agent="agy", report=report, max_review_rounds=1
    )
    rec = report.get("review")
    assert rec is not None
    assert rec.status == "passed"
    assert rec.fix_attempts == 1


def test_ai_review_zero_review_rounds_hides_and_rejects_f(monkeypatch):
    prompts = []
    agent_calls = []

    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+x"
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agent_calls.append(kwargs) or "Some review",
    )
    monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or "f")

    with pytest.raises(SystemExit):
        cli.ai_review(max_fix_attempts=2, max_review_rounds=0)

    assert len(prompts) == 1
    assert "f —" not in prompts[0]
    assert len(agent_calls) == 1


@pytest.mark.parametrize("follow_up", ["y", "n"])
def test_ai_review_skips_rechecks_when_fixer_makes_no_edits(
    monkeypatch, capsys, follow_up
):
    agent_calls = []
    fix_cmds = []
    answers = iter(["f", follow_up])

    monkeypatch.setattr(
        cli, "get_diff", lambda base_branch="main": "diff --git a/x.py b/x.py\n+bad()"
    )
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: "same-hash")
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: agent_calls.append(kwargs) or "Bug note",
    )
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts=2, agent="agy": fix_cmds.append(cmd),
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    report = pr.PipelineReport(base_branch="main")
    if follow_up == "y":
        cli.ai_review(max_fix_attempts=2, agent="agy", report=report)
        rec = report.get("review")
        assert rec is not None
        assert rec.status == "passed"
        assert rec.fix_attempts == 0
    else:
        with pytest.raises(SystemExit):
            cli.ai_review(max_fix_attempts=2, agent="agy", report=report)

    assert len(agent_calls) == 2
    assert agent_calls[0]["allow_edits"] is False
    assert agent_calls[1]["allow_edits"] is True
    assert fix_cmds == []
    assert "не внёс правок в файлы" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "expected_rounds", "expect_warning"),
    [
        (["pitstop", "run", "--from", "review", "--local", "-y"], 0, False),
        (
            [
                "pitstop",
                "run",
                "--from",
                "review",
                "--local",
                "-y",
                "--max-review-rounds",
                "3",
            ],
            0,
            True,
        ),
        (
            [
                "pitstop",
                "run",
                "--from",
                "review",
                "--local",
                "--no-fix",
                "--max-review-rounds",
                "3",
            ],
            0,
            False,
        ),
        (["pitstop", "run", "--from", "review", "--local"], 2, False),
        (
            [
                "pitstop",
                "run",
                "--from",
                "review",
                "--local",
                "--max-review-rounds",
                "3",
            ],
            3,
            False,
        ),
    ],
)
def test_main_passes_resolved_max_review_rounds_and_skips_config_when_zero(
    monkeypatch, tmp_path: Path, capsys, argv, expected_rounds, expect_warning
):
    seen = []
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/demo")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "resolve_agent_chain", lambda *args, **kwargs: ("agy",))
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda max_fix, base, agent, **kwargs: seen.append(
            kwargs.get("max_review_rounds")
        ),
    )
    if expected_rounds > 0:
        (tmp_path / cli.CONFIG_FILENAME).write_text(
            '[pipeline]\nskip = ["lint", "test"]\n', encoding="utf-8"
        )

    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    out = capsys.readouterr().out
    assert seen == [expected_rounds]
    if expect_warning:
        assert "--max-review-rounds проигнорирован" in out
    else:
        assert "--max-review-rounds проигнорирован" not in out

    # Explicit --max-review-rounds 0 does not require .pitstop.toml
    seen.clear()
    (tmp_path / cli.CONFIG_FILENAME).unlink(missing_ok=True)
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "review", "--max-review-rounds", "0", "--local"],
    )
    cli.main()
    assert seen == [0]


@pytest.mark.parametrize(
    ("yes", "no_auto_commit", "max_fix", "active_stages", "expected"),
    [
        (True, False, 2, {"rebase", "lint", "test", "review", "push", "pr"}, True),
        (True, False, 2, {"lint", "test", "review", "push", "pr"}, True),
        (True, False, 2, {"push", "pr"}, False),
        (True, False, 0, {"lint", "test", "push", "pr"}, False),
        (True, False, 2, {"lint", "test", "review"}, False),
        (True, False, 2, {"lint", "test", "pr"}, False),
        (True, True, 2, {"lint", "test", "push", "pr"}, False),
        (False, False, 2, {"lint", "test", "push", "pr"}, False),
        (True, False, 2, {"rebase", "push", "pr"}, False),
    ],
)
def test_should_auto_commit_matrix(
    yes, no_auto_commit, max_fix, active_stages, expected
):
    assert (
        cli.should_auto_commit(
            yes=yes,
            no_auto_commit=no_auto_commit,
            max_fix=max_fix,
            active_stages=active_stages,
        )
        is expected
    )


def test_build_parser_no_auto_commit_flag():
    parser = cli.build_parser()
    assert parser.parse_args(["run"]).no_auto_commit is False
    assert parser.parse_args(["run", "--no-auto-commit"]).no_auto_commit is True


def test_auto_commit_autofixes_real_git_repo(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init"], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], check=True)
    (tmp_path / ".gitignore").write_text(".env\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "app.py"], check=True)
    subprocess.run(["git", "commit", "-m", "init"], check=True, capture_output=True)

    # Clean tree -> no-op
    assert cli.auto_commit_autofixes() is False

    # Dirty tracked + ignored secret -> commits only tracked file
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    assert cli.auto_commit_autofixes() is True
    assert not cli.has_uncommitted_changes()
    subject = subprocess.check_output(
        ["git", "log", "-1", "--format=%s"], text=True
    ).strip()
    assert subject == cli.AUTO_COMMIT_MESSAGE
    committed_files = subprocess.check_output(
        ["git", "show", "--name-only", "--format="], text=True
    ).splitlines()
    assert set(committed_files) == {"app.py"}
    assert ".env" not in committed_files

    # Non-ignored untracked file -> fails closed without committing or staging
    (tmp_path / "helper.py").write_text("y = 3\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.auto_commit_autofixes()
    msg = str(exc_info.value)
    assert "Обнаружены новые файлы" in msg
    assert "helper.py" in msg
    assert "добавь и закоммить нужные файлы вручную" in msg
    status_out = subprocess.check_output(
        ["git", "status", "--porcelain"], text=True
    )
    assert "?? helper.py" in status_out

    # Staged new file (git add) -> still fails closed without committing
    commits_before = subprocess.check_output(
        ["git", "rev-list", "--count", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "add", "helper.py"], check=True)
    with pytest.raises(SystemExit) as exc_info:
        cli.auto_commit_autofixes()
    msg_staged = str(exc_info.value)
    assert "Обнаружены новые файлы" in msg_staged
    assert "helper.py" in msg_staged
    commits_after = subprocess.check_output(
        ["git", "rev-list", "--count", "HEAD"], text=True
    ).strip()
    assert commits_after == commits_before


def test_auto_commit_autofixes_exits_when_unstaged_or_dirty_after_commit(monkeypatch):
    dirty_states = iter([True, True])
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: next(dirty_states))
    monkeypatch.setattr(cli, "list_new_files", list)
    monkeypatch.setattr(cli, "_run_non_interactive", lambda cmd: None)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0),
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.auto_commit_autofixes()
    assert "Не удалось подготовить изменения" in str(exc_info.value)

    dirty_states = iter([True, True])
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=1),
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.auto_commit_autofixes()
    assert "После автокоммита остались незакоммиченные изменения" in str(
        exc_info.value
    )


def test_push_branch_auto_commit_and_non_interactive(monkeypatch):
    events = []
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/auto")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: True)
    monkeypatch.setattr(
        cli, "auto_commit_autofixes", lambda: events.append("auto_commit") or True
    )
    monkeypatch.setattr(
        cli,
        "_run_non_interactive",
        lambda cmd: events.append(("non_interactive", cmd)),
    )
    monkeypatch.setattr(
        cli,
        "run",
        lambda cmd: pytest.fail("run() must not be called when non_interactive=True"),
    )

    cli.push_branch("main", auto_commit=True, non_interactive=True)
    assert events == [
        "auto_commit",
        ("non_interactive", ["git", "push", "--force-with-lease", "-u", "origin", "HEAD"]),
    ]

    # Verify _run_non_interactive sets DEVNULL, non-prompt git/ssh env vars, and timeout
    monkeypatch.undo()
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    recorded = []
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: recorded.append((cmd, kwargs))
        or SimpleNamespace(returncode=0),
    )
    cli._run_non_interactive(["git", "push"])
    assert recorded[0][1]["stdin"] is subprocess.DEVNULL
    assert recorded[0][1]["timeout"] == cli.GIT_NON_INTERACTIVE_TIMEOUT_SECONDS
    assert recorded[0][1]["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert recorded[0][1]["env"]["GCM_INTERACTIVE"] == "never"
    assert "GIT_SSH_COMMAND" not in recorded[0][1]["env"]

    # Respects existing custom GIT_SSH_COMMAND
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /custom/key")
    cli._run_non_interactive(["git", "push"])
    assert recorded[1][1]["env"]["GIT_SSH_COMMAND"] == "ssh -i /custom/key"

    # Timeout exits cleanly
    def raise_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(cli.subprocess, "run", raise_timeout)
    with pytest.raises(SystemExit) as exc_info:
        cli._run_non_interactive(["git", "push"], timeout=10)
    assert "не завершилась за 10 сек" in str(exc_info.value)


def test_main_auto_commit_fails_fast_on_dirty_tree_before_stages(
    monkeypatch, tmp_path: Path
):
    (tmp_path / cli.CONFIG_FILENAME).write_text(
        '[commands]\nlint = "ruff check ."\n\n[pipeline]\nskip = ["test", "review"]\n',
        encoding="utf-8",
    )
    events = []
    monkeypatch.setattr(cli, "get_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/auto")
    monkeypatch.setattr(cli, "resolve_agent_chain", lambda *args, **kwargs: ("agy",))
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: events.append(("lint", cmd)) or (0, "ok"),
    )
    monkeypatch.setattr(
        cli,
        "push_branch",
        lambda base_branch, **kwargs: events.append(
            ("push", kwargs.get("auto_commit"), kwargs.get("non_interactive"))
        ),
    )
    monkeypatch.setattr(cli, "create_pr", lambda *args, **kwargs: events.append("pr"))

    # Dirty start with -y fails before lint runs
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: True)
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "-y", "--from", "lint"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "дерево должно быть чистым" in str(exc_info.value)
    assert events == []

    # --no-auto-commit bypasses clean-start guard and runs lint with auto_commit=False
    monkeypatch.setattr(
        sys, "argv", ["pitstop", "run", "-y", "--from", "lint", "--no-auto-commit"]
    )
    cli.main()
    assert events == [("lint", "ruff check ."), ("push", False, True), "pr"]

    # Clean start with -y and NO autofix edits -> push gets auto_commit=False
    events.clear()
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: "same-fp")
    monkeypatch.setattr(sys, "argv", ["pitstop", "run", "-y", "--from", "lint"])
    cli.main()
    assert events == [("lint", "ruff check ."), ("push", False, True), "pr"]

    # Clean start with -y and lint fingerprint change (e.g. ruff --fix) -> auto_commit=True
    events.clear()
    fps = iter(["fp-before", "fp-after"])
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: next(fps))
    cli.main()
    assert events == [("lint", "ruff check ."), ("push", True, True), "pr"]

    # Clean start with -y and fix_attempts > 0 -> auto_commit=True
    events.clear()
    monkeypatch.setattr(cli, "_get_worktree_fingerprint", lambda: "same-fp")
    monkeypatch.setattr(
        cli,
        "run_with_fix",
        lambda cmd, max_attempts, agent: events.append(("lint", cmd)) or (1, "fixed"),
    )
    cli.main()
    assert events == [("lint", "ruff check ."), ("push", True, True), "pr"]


def test_get_bundled_skill_text():
    text = cli.get_bundled_skill_text()
    assert text.startswith("---\n")
    assert "name: pitstop" in text
    assert "pitstop skill install" in text


def test_main_skill_show_outside_git_repo(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "get_repo_root",
        lambda: pytest.fail("skill show must not require a git repo"),
    )
    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "show"])
    cli.main()
    assert capsys.readouterr().out == cli.get_bundled_skill_text()


def test_main_skill_without_subcommand_exits_cleanly(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pitstop", "skill"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 0


def test_install_skill_idempotent_force_dir_and_symlink(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(
        cli,
        "get_repo_root",
        lambda: pytest.fail("skill install must not require a git repo"),
    )
    dest = cli.get_skill_install_path()

    # Fresh install via CLI
    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "install"])
    cli.main()
    assert dest.read_text(encoding="utf-8") == cli.get_bundled_skill_text()
    assert "Скилл установлен" in capsys.readouterr().out

    # Second call is idempotent
    cli.main()
    assert "уже актуален" in capsys.readouterr().out

    # Modified file refuses overwrite without --force, overwrites with --force
    dest.write_text("custom edit\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "--force" in str(exc_info.value)

    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "install", "--force"])
    cli.main()
    assert dest.read_text(encoding="utf-8") == cli.get_bundled_skill_text()

    # Symlink refuses without --force, replaced cleanly with --force
    external = tmp_path / "external.md"
    external.write_text("EXTERNAL\n", encoding="utf-8")
    dest.unlink()
    dest.symlink_to(external)
    with pytest.raises(ValueError, match="--force"):
        cli.install_skill(dest, force=False)
    assert dest.is_symlink()

    _, changed = cli.install_skill(dest, force=True)
    assert changed is True
    assert not dest.is_symlink()
    assert dest.read_text(encoding="utf-8") == cli.get_bundled_skill_text()
    assert external.read_text(encoding="utf-8") == "EXTERNAL\n"

    # Directory at target fails cleanly
    dir_target = tmp_path / "dir_skill"
    dir_target.mkdir()
    with pytest.raises(ValueError, match="директория"):
        cli.install_skill(dir_target, force=True)


def test_sync_installed_skill_auto_update_and_conflicts(
    monkeypatch, tmp_path: Path, capsys
):
    dest = tmp_path / "agents" / "pitstop" / "SKILL.md"
    meta_path = cli.get_skill_meta_path(dest)

    # Not installed -> no-op
    assert cli.sync_installed_skill(dest) == "not_installed"
    assert not meta_path.exists()

    # Install v1
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: "---\nname: pitstop\n---\nv1\n")
    installed, changed = cli.install_skill(dest)
    assert installed == dest and changed is True
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["auto_update"] is True
    assert cli.sync_installed_skill(dest) == "up_to_date"

    # Upgrade to v2 -> auto-updates silently with stderr notice
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: "---\nname: pitstop\n---\nv2\n")
    assert cli.sync_installed_skill(dest) == "updated"
    assert dest.read_text(encoding="utf-8").endswith("v2\n")
    assert "обновлён" in capsys.readouterr().err

    # Unmodified older skill also upgrades cleanly via install_skill without --force
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: "---\nname: pitstop\n---\nv3\n")
    _, changed = cli.install_skill(dest, force=False)
    assert changed is True
    assert dest.read_text(encoding="utf-8").endswith("v3\n")

    # Manual edit -> skipped with warning, never overwritten
    dest.write_text("user edited skill\n", encoding="utf-8")
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: "---\nname: pitstop\n---\nv4\n")
    assert cli.sync_installed_skill(dest) == "skipped"
    assert dest.read_text(encoding="utf-8") == "user edited skill\n"
    assert "изменён вручную" in capsys.readouterr().err

    # Re-install with --force restores and keeps auto_update on
    _, changed = cli.install_skill(dest, force=True)
    assert changed is True
    assert dest.read_text(encoding="utf-8").endswith("v4\n")

    # Symlink replacement -> skipped with warning
    ext = tmp_path / "ext.md"
    ext.write_text("EXT\n", encoding="utf-8")
    dest.unlink()
    dest.symlink_to(ext)
    assert cli.sync_installed_skill(dest) == "skipped"
    assert dest.is_symlink()
    assert "изменён или заменён" in capsys.readouterr().err

    # Restore real file and toggle auto-update via CLI
    monkeypatch.setattr(cli, "get_skill_install_path", lambda: dest)
    cli.install_skill(dest, force=True)
    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "auto-update", "off"])
    cli.main()
    assert "выключено" in capsys.readouterr().out
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: "---\nname: pitstop\n---\nv5\n")
    assert cli.sync_installed_skill(dest) == "disabled"
    assert dest.read_text(encoding="utf-8").endswith("v4\n")

    # String "false" in meta must be treated as disabled, not truthy
    meta_path.write_text(
        json.dumps(
            {
                "sha256": cli._sha256_bytes(dest.read_bytes()),
                "auto_update": "false",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert cli.sync_installed_skill(dest) == "disabled"
    assert dest.read_text(encoding="utf-8").endswith("v4\n")

    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "auto-update", "on"])
    cli.main()
    assert "включено" in capsys.readouterr().out
    assert cli.sync_installed_skill(dest) == "updated"
    assert dest.read_text(encoding="utf-8").endswith("v5\n")

    # auto-update before install fails cleanly
    missing = tmp_path / "missing" / "SKILL.md"
    monkeypatch.setattr(cli, "get_skill_install_path", lambda: missing)
    monkeypatch.setattr(sys, "argv", ["pitstop", "skill", "auto-update", "on"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "pitstop skill install" in str(exc_info.value)

    # OSError in sync is swallowed gracefully
    def raise_oserror():
        raise OSError("disk error")

    monkeypatch.setattr(cli, "get_bundled_skill_text", raise_oserror)
    assert cli.sync_installed_skill(dest) == "error"


def test_skill_safety_meta_symlink_missing_meta_bytes_and_atomic_write(
    monkeypatch, tmp_path: Path
):
    dest = tmp_path / "agents" / "pitstop" / "SKILL.md"
    meta_path = cli.get_skill_meta_path(dest)
    bundled_text = "---\nname: pitstop\n---\nline1\nline2\n"
    monkeypatch.setattr(cli, "get_bundled_skill_text", lambda: bundled_text)

    # 1. Exact LF byte fidelity
    cli.install_skill(dest)
    assert dest.read_bytes() == bundled_text.encode("utf-8")

    # 2. Missing/corrupted meta refuses auto-update on manually modified file
    meta_path.write_text("{broken json", encoding="utf-8")
    dest.write_text("user edit\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Метаданные скилла отсутствуют или повреждены"):
        cli.set_skill_auto_update(True, dest)
    assert dest.read_text(encoding="utf-8") == "user edit\n"

    # Missing meta succeeds when file matches bundled bytes
    meta_path.unlink()
    dest.write_bytes(bundled_text.encode("utf-8"))
    cli.set_skill_auto_update(True, dest)
    assert json.loads(meta_path.read_text(encoding="utf-8"))["auto_update"] is True

    # 3. Symlink at meta path is refused without --force and never touches target
    external_meta = tmp_path / "external.json"
    external_meta.write_text("KEEP ME\n", encoding="utf-8")
    meta_path.unlink()
    meta_path.symlink_to(external_meta)

    with pytest.raises(ValueError, match="симлинк"):
        cli.install_skill(dest, force=False)
    assert external_meta.read_text(encoding="utf-8") == "KEEP ME\n"

    with pytest.raises(ValueError, match="симлинк"):
        cli.set_skill_auto_update(False, dest)
    assert external_meta.read_text(encoding="utf-8") == "KEEP ME\n"

    # --force replaces symlink with real file, leaving target intact
    cli.install_skill(dest, force=True)
    assert not meta_path.is_symlink()
    assert external_meta.read_text(encoding="utf-8") == "KEEP ME\n"

    # 4. Atomic write rollback preserves existing file and cleans up temp file
    dest.write_bytes(b"ORIGINAL\n")

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(cli.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        cli._atomic_write_bytes(dest, b"PARTIAL")
    assert dest.read_bytes() == b"ORIGINAL\n"
    leftovers = [p.name for p in dest.parent.iterdir() if ".tmp-" in p.name]
    assert leftovers == []


def test_build_parser_review_context_and_note_repeatable():
    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "run",
            "--context",
            "docs/plan.md",
            "--context",
            "notes.md",
            "--note",
            "First note",
            "--note",
            "Second note",
        ]
    )
    assert args.context == ["docs/plan.md", "notes.md"]
    assert args.note == ["First note", "Second note"]


def test_ai_review_includes_context_notes_and_commits(monkeypatch, capsys):
    prompts: list[str] = []
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "+x = 1\n")
    monkeypatch.setattr(
        cli,
        "get_review_commits",
        lambda base_branch="main": "- abc1234 feat: deliberate tradeoff",
    )
    monkeypatch.setattr(
        cli,
        "run_agent",
        lambda prompt, **kwargs: prompts.append(prompt) or "No blocking bugs",
    )

    cli.ai_review(
        max_fix_attempts=2,
        agent="agy",
        yes=True,
        context_files=(
            cli.ReviewContextFile(label="docs/plan.md", content="Keep API flat."),
        ),
        notes=("Approved by team",),
    )

    assert len(prompts) == 1
    assert "<context>" in prompts[0]
    assert "### docs/plan.md" in prompts[0]
    assert "Keep API flat." in prompts[0]
    assert "- Approved by team" in prompts[0]
    assert "<commits>" in prompts[0]
    assert "- abc1234 feat: deliberate tradeoff" in prompts[0]
    assert "<diff>\n+x = 1\n\n</diff>" in prompts[0] or "<diff>\n+x = 1\n</diff>" in prompts[0]
    out = capsys.readouterr().out
    assert "📎 Контекст ревью:" in out
    assert "docs/plan.md" in out
    assert "заметки (1)" in out
    assert "коммиты ветки (1)" in out


def test_main_loads_review_context_from_caller_cwd_and_fails_fast(
    monkeypatch, tmp_path: Path
):
    repo = tmp_path / "repo"
    subdir = repo / "sub"
    docs = repo / "docs"
    subdir.mkdir(parents=True)
    docs.mkdir(parents=True)
    (docs / "plan.md").write_text("Repo plan\n", encoding="utf-8")
    (subdir / "task.md").write_text("Subdir task\n", encoding="utf-8")
    (repo / cli.CONFIG_FILENAME).write_text(
        '[commands]\nlint = "echo ok"\ntest = "echo ok"\n'
        '[review]\ncontext = ["docs/plan.md"]\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(subdir)
    monkeypatch.setattr(cli, "get_repo_root", lambda: repo)
    monkeypatch.setattr(cli, "is_rebase_in_progress", lambda: False)
    monkeypatch.setattr(cli, "get_base_branch", lambda: "main")
    monkeypatch.setattr(cli, "get_current_branch", lambda: "feat/ctx")
    monkeypatch.setattr(cli, "has_uncommitted_changes", lambda: False)
    monkeypatch.setattr(cli, "resolve_agent_chain", lambda *a, **kw: ("agy",))

    seen = {}
    monkeypatch.setattr(
        cli,
        "ai_review",
        lambda *a, **kw: seen.update(
            context_files=kw.get("context_files"), notes=kw.get("notes")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pitstop",
            "run",
            "--from",
            "lint",
            "--local",
            "--context",
            "task.md",
            "--note",
            "  Keep simple  ",
            "--note",
            "   ",
        ],
    )
    monkeypatch.setattr(cli, "_run_lint_stage", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_run_test_stage", lambda *a, **kw: None)

    cli.main()
    assert [item.label for item in seen["context_files"]] == [
        "docs/plan.md",
        "sub/task.md",
    ]
    assert seen["notes"] == ("Keep simple",)

    # Missing --context fails fast before lint/test run
    monkeypatch.chdir(subdir)
    stage_ran = []
    monkeypatch.setattr(
        cli, "_run_lint_stage", lambda *a, **kw: stage_ran.append("lint")
    )
    monkeypatch.setattr(
        cli, "_run_test_stage", lambda *a, **kw: stage_ran.append("test")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["pitstop", "run", "--from", "lint", "--local", "--context", "missing.md"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert "Не удалось открыть файл контекста" in str(exc_info.value)
    assert stage_ran == []


def test_ai_review_warns_and_records_truncation_in_report(monkeypatch, capsys):
    big_diff = "D" * 124_500
    big_ctx = cli.ReviewContextFile(label="docs/big.md", content="C" * 41_180)
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": big_diff)
    monkeypatch.setattr(cli, "get_review_commits", lambda base_branch="main": "")
    monkeypatch.setattr(cli, "run_agent", lambda prompt, **kwargs: "Looks fine")

    report = pr.PipelineReport(base_branch="main")
    cli.ai_review(
        max_fix_attempts=2,
        agent="agy",
        report=report,
        yes=True,
        context_files=(big_ctx,),
    )
    out = capsys.readouterr().out
    assert "⚠️ Для AI-ревью часть данных обрезана:" in out
    assert "context (25 000 из 41 196 симв.)" in out
    assert "diff (100 000 из 124 500 симв.)" in out
    rec = report.get("review")
    assert rec is not None
    assert (
        rec.summary
        == "AI review ran (-y, findings not triaged; truncated: context 25k/41k, diff 100k/124k)"
    )

    # Interactive approval also records compact k truncation ratios
    monkeypatch.setattr("builtins.input", lambda _: "y")
    approved_report = pr.PipelineReport(base_branch="main")
    cli.ai_review(
        max_fix_attempts=2,
        agent="agy",
        report=approved_report,
        yes=False,
        context_files=(big_ctx,),
    )
    approved_rec = approved_report.get("review")
    assert approved_rec is not None
    assert approved_rec.summary == "AI review approved (truncated: context 25k/41k, diff 100k/124k)"

    # Within limits: no warning and original summary string
    capsys.readouterr()
    monkeypatch.setattr(cli, "get_diff", lambda base_branch="main": "+x = 1\n")
    clean_report = pr.PipelineReport(base_branch="main")
    cli.ai_review(
        max_fix_attempts=2,
        agent="agy",
        report=clean_report,
        yes=True,
    )
    assert "обрезана" not in capsys.readouterr().out
    clean_rec = clean_report.get("review")
    assert clean_rec is not None
    assert clean_rec.summary == "AI review ran (-y, findings not triaged)"
