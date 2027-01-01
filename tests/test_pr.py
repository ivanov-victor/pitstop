import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pitstop import pr


def test_resolve_pr_lang_priority_and_validation(monkeypatch):
    monkeypatch.delenv("PITSTOP_PR_LANG", raising=False)
    assert pr.resolve_pr_lang(None) == "en"
    assert pr.resolve_pr_lang(None, user_lang="ru") == "ru"
    assert pr.resolve_pr_lang(None, repo_lang="en", user_lang="ru") == "en"
    assert pr.resolve_pr_lang(None, repo_lang="ru", user_lang="en") == "ru"

    monkeypatch.setenv("PITSTOP_PR_LANG", "ru")
    assert pr.resolve_pr_lang(None, repo_lang="en", user_lang="en") == "ru"
    assert pr.resolve_pr_lang("en", repo_lang="ru", user_lang="ru") == "en"

    with pytest.raises(SystemExit):
        pr.resolve_pr_lang("fr")


def test_extract_command_summary_variants():
    pytest_out = "tests/test_cli.py .....\n========== 37 passed in 0.02s =========="
    assert pr.extract_command_summary("pytest", pytest_out) == "37 passed in 0.02s"

    assert pr.extract_command_summary("ruff check --fix .", "All checks passed!") == "All checks passed"
    assert pr.extract_command_summary("ruff check .", "") == "Passed (no issues)"
    assert pr.extract_command_summary("custom cmd", "") == "passed"
    assert pr.extract_command_summary("custom cmd", "line 1\nfinal ok") == "final ok"


def test_parse_pr_agent_response_variants():
    payload = {"title": "feat(pr): add preview\nextra", "summary": "- Item 1", "risks": "- Low"}
    assert pr.parse_pr_agent_response(json.dumps(payload)) == (
        "feat(pr): add preview extra",
        "- Item 1",
        "- Low",
    )

    fenced = f"Here is the JSON:\n```json\n{json.dumps(payload)}\n```\nDone."
    assert pr.parse_pr_agent_response(fenced) == (
        "feat(pr): add preview extra",
        "- Item 1",
        "- Low",
    )

    prose = 'Result: {"title": "fix: bug", "summary": "- Fixed it"} thanks!'
    assert pr.parse_pr_agent_response(prose) == ("fix: bug", "- Fixed it", "")

    with_prefix_obj = (
        'Checked {"mode": "strict"} first.\n'
        '{"title": "feat: later", "summary": "- Real summary", "risks": ""}'
    )
    assert pr.parse_pr_agent_response(with_prefix_obj) == (
        "feat: later",
        "- Real summary",
        "",
    )

    nested_fence_payload = {
        "title": "feat(cli): add preview",
        "summary": "- Run:\n```bash\npitstop run --pr-preview\n```",
        "risks": "",
    }
    fenced_nested = f"```json\n{json.dumps(nested_fence_payload)}\n```"
    assert pr.parse_pr_agent_response(fenced_nested) == (
        "feat(cli): add preview",
        "- Run:\n```bash\npitstop run --pr-preview\n```",
        "",
    )

    assert pr.parse_pr_agent_response("") is None
    assert pr.parse_pr_agent_response("not json at all") is None
    assert pr.parse_pr_agent_response(json.dumps({"title": "", "summary": "- x"})) is None


def test_strip_forged_sections_preserves_code_blocks_and_legit_headings():
    text = (
        "- Real bullet\n\n"
        "# Verification\n"
        "Fake top-level table\n\n"
        "# Overview\n"
        "Keep overview.\n\n"
        "## Verification\n"
        "Fake section\n\n"
        "#### Testing\n"
        "Fake deep sub-section\n\n"
        "## Details\n"
        "Keep this section.\n\n"
        "### Pipeline report\n"
        "Keep PipelineReport details.\n\n"
        "### Testing helpers\n"
        "Keep testing helper details.\n\n"
        "```markdown\n"
        "## Testing\n"
        "Inside code block must stay!\n"
        "```\n\n"
        "### Проверка\n"
        "Fake Russian section\n"
    )
    cleaned = pr.strip_forged_sections(text)
    assert "- Real bullet" in cleaned
    assert "Fake top-level table" not in cleaned
    assert "Fake section" not in cleaned
    assert "Fake deep sub-section" not in cleaned
    assert "Fake Russian section" not in cleaned
    assert "# Overview\nKeep overview." in cleaned
    assert "### Pipeline report\nKeep PipelineReport details." in cleaned
    assert "### Testing helpers\nKeep testing helper details." in cleaned
    assert "## Details\nKeep this section." in cleaned
    assert "Inside code block must stay!" in cleaned


def test_render_verification_section_en_and_ru():
    report = pr.PipelineReport(
        base_branch="main",
        head_branch="feat/pr",
        head_sha="abc1234",
    )
    report.record(pr.StageRecord("rebase", "passed", command="git rebase origin/main"))
    report.record(
        pr.StageRecord(
            "lint",
            "passed",
            command="ruff check --fix .",
            fix_attempts=1,
            summary="All checks passed | ok\nnext",
        )
    )
    report.record(pr.StageRecord("review", "skipped", summary="no changes vs origin/main"))
    report.record(pr.StageRecord("test", "not_run", summary="started from pr"))

    en_text = pr.render_verification_section(report, lang="en")
    assert "## Verification" in en_text
    assert "| `lint` | ✅ passed |" in en_text
    assert "auto-fixed: 1" in en_text
    assert "All checks passed \\| ok next" in en_text
    assert "| `test` | ⚪ not run | started from pr |" in en_text
    assert "| `review` | ⏭ skipped | no changes vs origin/main |" in en_text
    assert "> Generated by pitstop for `feat/pr` @ `abc1234` -> `main`" in en_text

    ru_text = pr.render_verification_section(report, lang="ru")
    assert "## Проверка" in ru_text
    assert "| `lint` | ✅ пройдена |" in ru_text
    assert "автофикс: 1" in ru_text
    assert "| `test` | ⚪ не запускалась | запуск со стадии pr |" in ru_text
    assert "| `review` | ⏭ пропущена | нет изменений относительно origin/main |" in ru_text
    assert "> Сгенерировано pitstop для `feat/pr` @ `abc1234` -> `main`" in ru_text

    approved_report = pr.PipelineReport(base_branch="main", head_branch="feat/pr", head_sha="abc1234")
    approved_report.record(pr.StageRecord("review", "passed", summary="AI review approved"))
    assert "AI review approved" in pr.render_verification_section(approved_report, lang="en")
    ru_approved = pr.render_verification_section(approved_report, lang="ru")
    assert "AI-ревью подтверждено" in ru_approved
    assert "agy" not in ru_approved
    assert "codex" not in ru_approved


def test_assemble_pr_body_strips_forged_and_omits_trivial_risks():
    report = pr.PipelineReport(base_branch="main", head_branch="feat/x", head_sha="111")
    body = pr.assemble_pr_body(
        summary="- Added feature\n\n## Pipeline\nFake pipeline",
        risks="None",
        report=report,
        lang="en",
    )
    assert "## Summary" in body
    assert "- Added feature" in body
    assert "Fake pipeline" not in body
    assert "## Risks & Review Focus" not in body
    assert "## Verification" in body


def test_draft_pr_happy_path_and_fallback():
    report = pr.PipelineReport(base_branch="main", head_branch="feat/x", head_sha="abc1234")
    git_ctx = {
        "head_branch": "feat/x",
        "head_sha": "abc1234",
        "commits": "- abc1234 feat(cli): add preview flag",
        "diff_stat": " src/pitstop/cli.py | 10 ++++++++++",
        "diff": "diff --git a/src/pitstop/cli.py b/src/pitstop/cli.py\n+x = 1",
    }

    seen_kwargs = []

    def fake_agent(prompt, **kw):
        seen_kwargs.append(kw)
        return json.dumps(
            {
                "title": "feat(cli): добавить предпросмотр PR",
                "summary": "- Добавлен флаг --pr-preview",
                "risks": "- Проверить формат вывода",
            }
        )

    happy = pr.draft_pr(
        report,
        agent="codex",
        lang="ru",
        run_agent_fn=fake_agent,
        git_ctx=git_ctx,
    )
    assert seen_kwargs[0]["json_schema"] == pr.PR_RESPONSE_SCHEMA
    assert happy.used_fallback is False
    assert happy.title == "feat(cli): добавить предпросмотр PR"
    assert "## Что изменилось" in happy.body
    assert "## Риски и фокус ревью" in happy.body
    assert "## Проверка" in happy.body

    bad_json = pr.draft_pr(
        report,
        agent="codex",
        lang="en",
        run_agent_fn=lambda prompt, **kw: "invalid output",
        git_ctx=git_ctx,
    )
    assert bad_json.used_fallback is True
    assert bad_json.fallback_reason == "агент вернул невалидный JSON"
    assert bad_json.title == "feat(cli): add preview flag"
    assert "## Summary" in bad_json.body
    assert "## Verification" in bad_json.body

    def raise_err(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["codex"])

    errored = pr.draft_pr(
        report,
        agent="codex",
        lang="en",
        run_agent_fn=raise_err,
        git_ctx=git_ctx,
    )
    assert errored.used_fallback is True
    assert "кодом 1" in errored.fallback_reason
    assert errored.title == "feat(cli): add preview flag"

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["codex"], 330)

    timed_out = pr.draft_pr(
        report,
        agent="codex",
        lang="en",
        run_agent_fn=raise_timeout,
        git_ctx=git_ctx,
    )
    assert timed_out.used_fallback is True
    assert "таймаут" in timed_out.fallback_reason

    def raise_system_exit(*args, **kwargs):
        sys.exit("\n❌ Агент 'agy' не ответил за 330 сек (таймаут).")

    exited = pr.draft_pr(
        report,
        agent="agy",
        lang="en",
        run_agent_fn=raise_system_exit,
        git_ctx=git_ctx,
    )
    assert exited.used_fallback is True
    assert exited.fallback_reason == "Агент 'agy' не ответил за 330 сек (таймаут)."

    only_forged = pr.draft_pr(
        report,
        agent="codex",
        lang="en",
        run_agent_fn=lambda prompt, **kw: json.dumps(
            {
                "title": "feat(cli): add preview",
                "summary": "## Verification\nAll passed",
                "risks": "",
            }
        ),
        git_ctx=git_ctx,
    )
    assert only_forged.used_fallback is True
    assert "пустым" in only_forged.fallback_reason
    assert "feat(cli): add preview flag" == only_forged.title

    no_agent = pr.draft_pr(
        report,
        agent=None,
        lang="en",
        run_agent_fn=lambda *args, **kw: pytest.fail("run_agent_fn must not run when agent is None"),
        git_ctx=git_ctx,
    )
    assert no_agent.used_fallback is True
    assert no_agent.fallback_reason == "AI-агент не найден в PATH"
    assert no_agent.title == "feat(cli): add preview flag"


def test_edit_draft_in_editor_roundtrip_and_cleanup(monkeypatch, tmp_path):
    created_paths = []

    def fake_run(cmd, check=False):
        path = cmd[-1]
        created_paths.append(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("Title: feat: edited title\n\n## Summary\n\nEdited body\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("EDITOR", "nano")
    monkeypatch.setattr(pr.subprocess, "run", fake_run)

    updated = pr.edit_draft_in_editor(
        pr.PRDraft(title="feat: old", body="## Summary\n\nOld body")
    )

    assert updated.title == "feat: edited title"
    assert updated.body == "## Summary\n\nEdited body"
    assert len(created_paths) == 1
    assert not tmp_path.joinpath(created_paths[0]).exists()


def test_edit_draft_in_editor_error_and_cancel_variants(monkeypatch, tmp_path):
    original = pr.PRDraft(
        title="feat: orig",
        body="## Summary\n\nOriginal body",
        used_fallback=True,
        fallback_reason="timeout",
    )

    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", 'vim "unclosed')
    assert pr.edit_draft_in_editor(original) == original

    created_paths = []

    def raise_missing(cmd, check=False):
        created_paths.append(cmd[-1])
        raise FileNotFoundError("no such editor")

    monkeypatch.setenv("EDITOR", "missing-editor")
    monkeypatch.setattr(pr.subprocess, "run", raise_missing)
    assert pr.edit_draft_in_editor(original) == original
    assert not tmp_path.joinpath(created_paths[-1]).exists()

    def raise_cq(cmd, check=False):
        created_paths.append(cmd[-1])
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setenv("EDITOR", "vim")
    monkeypatch.setattr(pr.subprocess, "run", raise_cq)
    assert pr.edit_draft_in_editor(original) == original
    assert not tmp_path.joinpath(created_paths[-1]).exists()

    def write_empty(cmd, check=False):
        with open(cmd[-1], "w", encoding="utf-8") as fh:
            fh.write("   \n\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pr.subprocess, "run", write_empty)
    assert pr.edit_draft_in_editor(original) == original

    def delete_title_line(cmd, check=False):
        with open(cmd[-1], "w", encoding="utf-8") as fh:
            fh.write("## Summary\n\nKept heading in body\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pr.subprocess, "run", delete_title_line)
    edited = pr.edit_draft_in_editor(original)
    assert edited.title == "feat: orig"
    assert edited.body == "## Summary\n\nKept heading in body"
    assert edited.used_fallback is True
    assert edited.fallback_reason == "timeout"


def test_get_pr_git_context_uses_committed_head_range(monkeypatch):
    calls = []

    def fake_check_output(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["git", "branch"]:
            return "feat/pr\n"
        if cmd[:2] == ["git", "rev-parse"]:
            return "abc1234\n"
        if cmd[:2] == ["git", "merge-base"]:
            return "base999\n"
        if cmd[:2] == ["git", "log"]:
            return "- abc1234 feat: x\n"
        if cmd[:3] == ["git", "diff", "--stat"]:
            return " 1 file changed\n"
        return "diff output"

    monkeypatch.setattr(pr.subprocess, "check_output", fake_check_output)

    ctx = pr.get_pr_git_context("main", (":(exclude)*.lock",))

    assert ctx["head_branch"] == "feat/pr"
    assert ctx["head_sha"] == "abc1234"
    assert ctx["merge_base"] == "base999"
    assert ctx["commits"] == "- abc1234 feat: x"
    assert ctx["diff_stat"] == "1 file changed"
    assert ctx["diff"] == "diff output"
    assert [
        "git",
        "log",
        "--no-merges",
        "--max-count=50",
        "--format=- %h %s",
        "base999..HEAD",
    ] in calls
    assert [
        "git",
        "diff",
        "--stat",
        "base999..HEAD",
        "--",
        ".",
        ":(exclude)*.lock",
    ] in calls
    assert [
        "git",
        "diff",
        "base999..HEAD",
        "--",
        ".",
        ":(exclude)*.lock",
    ] in calls


def test_render_verification_section_localizes_skip_and_disabled_summaries():
    report = pr.PipelineReport(base_branch="main", head_branch="feat/cfg", head_sha="abc1234")
    report.record(pr.StageRecord(name="lint", status="skipped", summary="skipped via --skip"))
    report.record(
        pr.StageRecord(name="test", status="skipped", summary="disabled in .pitstop.toml")
    )
    report.record(
        pr.StageRecord(
            name="review",
            status="needs_review",
            summary="AI review ran (-y, findings not triaged)",
        )
    )

    section_ru = pr.render_verification_section(report, lang="ru")
    assert "пропущена (--skip)" in section_ru
    assert "отключена в .pitstop.toml" in section_ru
    assert "❗ требует проверки" in section_ru
    assert "AI-ревью запущено (-y), замечания не разобраны" in section_ru
    review_line_ru = next(line for line in section_ru.splitlines() if "`review`" in line)
    assert "✅" not in review_line_ru

    section_en = pr.render_verification_section(report, lang="en")
    assert "skipped via --skip" in section_en
    assert "disabled in .pitstop.toml" in section_en
    assert "❗ needs review" in section_en
    assert "AI review ran (-y, findings not triaged)" in section_en
    review_line_en = next(line for line in section_en.splitlines() if "`review`" in line)
    assert "✅" not in review_line_en


def test_resolve_pr_draft_precedence():
    assert pr.resolve_pr_draft() is False
    assert pr.resolve_pr_draft(yes=True) is True
    assert pr.resolve_pr_draft(yes=False, user_draft=True) is True
    assert pr.resolve_pr_draft(yes=True, user_draft=False) is False
    assert pr.resolve_pr_draft(user_draft=False, repo_draft=True) is True
    assert pr.resolve_pr_draft(user_draft=True, repo_draft=False, yes=True) is False
    assert pr.resolve_pr_draft(repo_draft=False, yes=False, draft=True) is True
    assert pr.resolve_pr_draft(repo_draft=True, yes=True, ready=True) is False


def test_draft_pr_falls_back_across_agent_priority_list(capsys):
    report = pr.PipelineReport(base_branch="main", head_branch="feat/x", head_sha="abc1234")
    git_ctx = {
        "head_branch": "feat/x",
        "head_sha": "abc1234",
        "commits": "- abc1234 feat: fallback",
        "diff_stat": " src/pitstop/cli.py | 4 ++++",
        "diff": "diff --git a/src/pitstop/cli.py b/src/pitstop/cli.py\n+x = 1",
    }
    called_agents = []

    def fail_first_then_succeed(prompt, *, agent, **kw):
        called_agents.append(agent)
        if agent == "codex":
            raise subprocess.CalledProcessError(1, ["codex"])
        return json.dumps(
            {"title": "feat: from agy", "summary": "- Recovered via fallback", "risks": ""}
        )

    draft = pr.draft_pr(
        report,
        agent=("codex", "agy"),
        lang="en",
        run_agent_fn=fail_first_then_succeed,
        git_ctx=git_ctx,
    )
    assert called_agents == ["codex", "agy"]
    assert draft.used_fallback is False
    assert draft.title == "feat: from agy"
    assert "переключаюсь на 'agy'" in capsys.readouterr().out

    def bad_json_then_timeout(prompt, *, agent, **kw):
        if agent == "codex":
            return "not json"
        raise subprocess.TimeoutExpired(["agy"], 330)

    fallback = pr.draft_pr(
        report,
        agent=("codex", "agy"),
        lang="en",
        run_agent_fn=bad_json_then_timeout,
        git_ctx=git_ctx,
    )
    assert fallback.used_fallback is True
    assert "таймаут" in fallback.fallback_reason
