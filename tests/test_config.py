from pathlib import Path

import pytest

from pitstop import config


def test_load_config_valid_full_and_partial(tmp_path: Path):
    cfg_file = tmp_path / config.CONFIG_FILENAME
    cfg_file.write_text(
        "[commands]\n"
        'lint = "uv run ruff check ."\n'
        'lint_fix = "uv run ruff check --fix ."\n'
        'test = "uv run pytest"\n'
        "\n"
        "[pr]\n"
        'lang = "ru"\n'
        "\n"
        "[pipeline]\n"
        'skip = ["rebase", "review"]\n',
        encoding="utf-8",
    )

    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.path == cfg_file
    assert loaded.commands.lint == "uv run ruff check ."
    assert loaded.commands.lint_fix == "uv run ruff check --fix ."
    assert loaded.commands.test == "uv run pytest"
    assert loaded.commands.resolve_lint(0) == "uv run ruff check ."
    assert loaded.commands.resolve_lint(2) == "uv run ruff check --fix ."
    assert loaded.pr.lang == "ru"
    assert loaded.pr.draft is None
    assert loaded.pipeline.skip == frozenset({"rebase", "review"})

    cfg_file.write_text(
        "[pr]\n"
        "draft = true\n",
        encoding="utf-8",
    )
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.pr.lang is None
    assert loaded.pr.draft is True

    cfg_file.write_text(
        "[pr]\n"
        'lang = "en"\n'
        "draft = false\n",
        encoding="utf-8",
    )
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.pr.lang == "en"
    assert loaded.pr.draft is False

    cfg_file.write_text('[commands]\nlint = "make lint"\n', encoding="utf-8")
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.commands.resolve_lint(0) == "make lint"
    assert loaded.commands.resolve_lint(2) == "make lint"
    assert loaded.commands.test is None
    assert loaded.pr.lang is None
    assert loaded.pipeline.skip == frozenset()


def test_load_config_allows_pr_or_pipeline_without_commands(tmp_path: Path):
    cfg_file = tmp_path / config.CONFIG_FILENAME
    cfg_file.write_text('[pr]\nlang = "EN"\n', encoding="utf-8")
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.pr.lang == "en"
    assert loaded.commands == config.CommandsConfig()
    assert loaded.pipeline.skip == frozenset()

    cfg_file.write_text('[pipeline]\nskip = ["lint", "test"]\n', encoding="utf-8")
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.pipeline.skip == frozenset({"lint", "test"})


@pytest.mark.parametrize("raw", ["lint = false", "test = false", "lint = true"])
def test_load_config_rejects_boolean_command_values_with_skip_hint(
    tmp_path: Path, raw: str
):
    (tmp_path / config.CONFIG_FILENAME).write_text(
        f"[commands]\n{raw}\n",
        encoding="utf-8",
    )

    with pytest.raises(config.ConfigError) as exc_info:
        config.load_config(tmp_path)
    assert "[pipeline] skip" in str(exc_info.value)


@pytest.mark.parametrize("raw", ["lint_fix = false", 'lint_fix = ""'])
def test_load_config_lint_fix_error_suggests_removing_key_not_skip(
    tmp_path: Path, raw: str
):
    (tmp_path / config.CONFIG_FILENAME).write_text(
        f'[commands]\nlint = "ruff check ."\n{raw}\n',
        encoding="utf-8",
    )

    with pytest.raises(config.ConfigError) as exc_info:
        config.load_config(tmp_path)
    msg = str(exc_info.value)
    assert "удали этот ключ" in msg
    assert 'skip = ["lint_fix"]' not in msg


def test_load_config_missing_required_vs_optional(tmp_path: Path):
    assert config.load_config(tmp_path, required=False) is None

    with pytest.raises(config.ConfigError) as exc_info:
        config.load_config(tmp_path, required=True)

    msg = str(exc_info.value)
    assert "pitstop init" in msg
    assert "--skip lint,test" in msg


@pytest.mark.parametrize(
    "content",
    [
        "",
        "# only comment\n",
        "[commands\nlint = 'ruff'",
        "[other]\nfoo = 1\n",
        '[commands]\nlint = "ruff"\n[extra]\nx = 1\n',
        '[commands]\nlnt = "ruff"\n',
        '[commands]\nlint = "   "\n',
        '[commands]\nlint = false\nlint_fix = "ruff --fix"\n',
        '[commands]\nlint_fix = "ruff --fix"\n',
        'commands = "not-a-table"\n',
        'pr = "not-a-table"\n',
        '[pr]\nextra = "x"\n',
        '[pr]\nlang = "fr"\n',
        "[pr]\nlang = 123\n",
        '[pr]\ndraft = "true"\n',
        "[pr]\ndraft = 1\n",
        'pipeline = "not-a-table"\n',
        '[pipeline]\nextra = []\n',
        '[pipeline]\nskip = "rebase"\n',
        "[pipeline]\nskip = [123]\n",
        '[pipeline]\nskip = ["unknown"]\n',
    ],
)
def test_load_config_invalid_fails_even_when_optional(tmp_path: Path, content: str):
    (tmp_path / config.CONFIG_FILENAME).write_text(content, encoding="utf-8")

    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path, required=False)


def test_render_init_template_detects_project_type_and_parses(tmp_path: Path):
    uv_dir = tmp_path / "uv_repo"
    uv_dir.mkdir()
    (uv_dir / "uv.lock").write_text("", encoding="utf-8")
    uv_tpl = config.render_init_template(uv_dir)
    assert 'lint = "uv run ruff check ."' in uv_tpl
    assert 'lint_fix = "uv run ruff check --fix ."' in uv_tpl
    assert 'test = "uv run pytest"' in uv_tpl
    assert '\n[pr]\n# lang = "en"\n' in uv_tpl
    assert "# draft = true" in uv_tpl
    assert "Default:" not in uv_tpl
    assert "= false" not in uv_tpl
    assert '\n[pipeline]\n# skip = ["rebase", "review"]\n' in uv_tpl
    assert "pitstop run --skip rebase,review" in uv_tpl
    (uv_dir / config.CONFIG_FILENAME).write_text(uv_tpl, encoding="utf-8")
    assert config.load_config(uv_dir) is not None

    py_dir = tmp_path / "py_repo"
    py_dir.mkdir()
    (py_dir / "requirements-dev.txt").write_text("pytest\n", encoding="utf-8")
    py_tpl = config.render_init_template(py_dir)
    assert 'lint = "ruff check ."' in py_tpl
    assert 'test = "pytest"' in py_tpl
    assert '\n[pr]\n# lang = "en"\n' in py_tpl
    assert '\n[pipeline]\n# skip = ["rebase", "review"]\n' in py_tpl
    assert '\n[review]\n# context = ["README.md"]\n' in py_tpl
    assert "Default:" not in py_tpl
    assert "= false" not in py_tpl
    (py_dir / config.CONFIG_FILENAME).write_text(py_tpl, encoding="utf-8")
    assert config.load_config(py_dir) is not None

    other_dir = tmp_path / "other_repo"
    other_dir.mkdir()
    (other_dir / "package.json").write_text("{}", encoding="utf-8")
    other_tpl = config.render_init_template(other_dir)
    assert "= false" not in other_tpl
    assert "Default:" not in other_tpl
    assert '\n[pr]\n# lang = "en"\n' in other_tpl
    assert '\n[pipeline]\n# skip = ["rebase", "review"]\n' in other_tpl
    assert '\n[review]\n# context = ["README.md"]\n' in other_tpl
    assert "npm run lint" in other_tpl
    (other_dir / config.CONFIG_FILENAME).write_text(other_tpl, encoding="utf-8")
    loaded_other = config.load_config(other_dir)
    assert loaded_other is not None
    assert loaded_other.pipeline.skip == frozenset()
    assert loaded_other.commands == config.CommandsConfig()


def test_init_config_refuses_overwrite_without_force(tmp_path: Path):
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    created = config.init_config(tmp_path)
    assert created == tmp_path / config.CONFIG_FILENAME
    assert 'test = "uv run pytest"' in created.read_text(encoding="utf-8")

    created.write_text('[pipeline]\nskip = ["lint"]\n', encoding="utf-8")
    with pytest.raises(config.ConfigError) as exc_info:
        config.init_config(tmp_path, force=False)
    assert "--force" in str(exc_info.value)

    config.init_config(tmp_path, force=True)
    assert 'test = "uv run pytest"' in created.read_text(encoding="utf-8")


def test_load_config_invalid_utf8_raises_config_error(tmp_path: Path):
    (tmp_path / config.CONFIG_FILENAME).write_bytes(b"\xff\xfe\x00invalid")

    with pytest.raises(config.ConfigError) as exc_info:
        config.load_config(tmp_path, required=False)
    assert "Не удалось прочитать" in str(exc_info.value)


def test_load_config_directory_and_broken_symlink_raise_config_error(tmp_path: Path):
    dir_repo = tmp_path / "dir_repo"
    dir_repo.mkdir()
    (dir_repo / config.CONFIG_FILENAME).mkdir()

    for required in (True, False):
        with pytest.raises(config.ConfigError) as exc_info:
            config.load_config(dir_repo, required=required)
        assert "не является обычным файлом" in str(exc_info.value)

    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / config.CONFIG_FILENAME).symlink_to(sym_repo / "missing.toml")

    for required in (True, False):
        with pytest.raises(config.ConfigError) as exc_info:
            config.load_config(sym_repo, required=required)
        assert "не является обычным файлом" in str(exc_info.value)


def test_init_config_handles_directory_broken_symlink_and_write_error(
    tmp_path: Path, monkeypatch
):
    dir_repo = tmp_path / "dir_repo"
    dir_repo.mkdir()
    (dir_repo / config.CONFIG_FILENAME).mkdir()

    with pytest.raises(config.ConfigError) as exc_info:
        config.init_config(dir_repo, force=True)
    assert "директория" in str(exc_info.value)

    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / config.CONFIG_FILENAME).symlink_to(sym_repo / "missing.toml")

    with pytest.raises(config.ConfigError) as exc_info:
        config.init_config(sym_repo, force=False)
    assert "--force" in str(exc_info.value)

    err_repo = tmp_path / "err_repo"
    err_repo.mkdir()

    def raise_perm(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "write_text", raise_perm)
    with pytest.raises(config.ConfigError) as exc_info:
        config.init_config(err_repo, force=True)
    assert "Не удалось записать" in str(exc_info.value)


def test_init_config_force_unlinks_symlink_without_modifying_target(tmp_path: Path):
    target_file = tmp_path / "external.toml"
    target_file.write_text("KEEP = 1\n", encoding="utf-8")

    live_repo = tmp_path / "live_repo"
    live_repo.mkdir()
    (live_repo / "uv.lock").write_text("", encoding="utf-8")
    live_cfg = live_repo / config.CONFIG_FILENAME
    live_cfg.symlink_to(target_file)

    config.init_config(live_repo, force=True)
    assert not live_cfg.is_symlink()
    assert live_cfg.is_file()
    assert 'test = "uv run pytest"' in live_cfg.read_text(encoding="utf-8")
    assert target_file.read_text(encoding="utf-8") == "KEEP = 1\n"

    broken_repo = tmp_path / "broken_repo"
    broken_repo.mkdir()
    missing_target = broken_repo / "missing.toml"
    broken_cfg = broken_repo / config.CONFIG_FILENAME
    broken_cfg.symlink_to(missing_target)

    config.init_config(broken_repo, force=True)
    assert not broken_cfg.is_symlink()
    assert broken_cfg.is_file()
    assert not missing_target.exists()


def test_is_python_repo_falls_back_when_git_missing(tmp_path: Path, monkeypatch):
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")

    def raise_missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(config.subprocess, "run", raise_missing)
    tpl = config.render_init_template(tmp_path)
    assert 'lint = "ruff check ."' in tpl
    assert 'test = "pytest"' in tpl


def test_init_config_preserves_symlink_if_template_render_fails(
    tmp_path: Path, monkeypatch
):
    target_file = tmp_path / "external.toml"
    target_file.write_text("KEEP = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_path = repo / config.CONFIG_FILENAME
    cfg_path.symlink_to(target_file)

    def boom(_root):
        raise RuntimeError("render failed")

    monkeypatch.setattr(config, "render_init_template", boom)
    with pytest.raises(RuntimeError, match="render failed"):
        config.init_config(repo, force=True)

    assert cfg_path.is_symlink()
    assert target_file.read_text(encoding="utf-8") == "KEEP = 1\n"


def test_get_user_config_path_respects_xdg_config_home(monkeypatch, tmp_path: Path):
    custom = tmp_path / "custom-xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom))
    assert config.get_user_config_path() == custom / "pitstop" / "config.toml"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert config.get_user_config_path() == Path.home() / ".config" / "pitstop" / "config.toml"


def test_load_user_config_missing_empty_and_valid(tmp_path: Path):
    cfg_path = tmp_path / "pitstop" / "config.toml"
    assert config.load_user_config(cfg_path) is None

    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(config.render_global_init_template(), encoding="utf-8")
    loaded_empty = config.load_user_config(cfg_path)
    assert loaded_empty is not None
    assert loaded_empty.agents.default == ()
    assert loaded_empty.agents.review == ()
    assert loaded_empty.pr.lang is None

    cfg_path.write_text(
        "[agents]\n"
        'default = ["agy", "codex", "agy"]\n'
        'review = ["codex", "agy"]\n'
        "\n"
        "[pr]\n"
        'lang = "ru"\n',
        encoding="utf-8",
    )
    loaded = config.load_user_config(cfg_path)
    assert loaded is not None
    assert loaded.agents.default == ("agy", "codex")
    assert loaded.agents.review == ("codex", "agy")
    assert loaded.pr.lang == "ru"
    assert loaded.pr.draft is None

    cfg_path.write_text("[pr]\ndraft = true\n", encoding="utf-8")
    loaded_draft = config.load_user_config(cfg_path)
    assert loaded_draft is not None
    assert loaded_draft.pr.draft is True


@pytest.mark.parametrize(
    "content",
    [
        "[commands]\nlint = 'ruff'\n",
        "[unknown]\nfoo = 1\n",
        'agents = "bad"\n',
        "[agents]\nextra = ['agy']\n",
        "[agents]\ndefault = []\n",
        '[agents]\ndefault = "agy"\n',
        '[agents]\nreview = ["unknown"]\n',
        "[agents]\nreview = [123]\n",
        '[pr]\nlang = "de"\n',
        '[pr]\ndraft = "yes"\n',
        "[pr]\ndraft = 0\n",
    ],
)
def test_load_user_config_rejects_invalid_content(tmp_path: Path, content: str):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(content, encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load_user_config(cfg_path)


def test_init_user_config_creates_parents_options_commented_and_respects_force(
    tmp_path: Path,
):
    cfg_path = tmp_path / "nested" / "pitstop" / "config.toml"
    created = config.init_user_config(cfg_path)
    assert created == cfg_path
    text = created.read_text(encoding="utf-8")
    active_lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert active_lines == ["[agents]", "[pr]"]
    assert '# default = ["agy", "codex"]' in text
    assert '# review = ["codex", "agy"]' in text
    assert '# lang = "en"' in text
    assert "# draft = true" in text
    loaded = config.load_user_config(created)
    assert loaded is not None
    assert loaded.agents.default == ()
    assert loaded.agents.review == ()
    assert loaded.pr.lang is None
    assert loaded.pr.draft is None

    with pytest.raises(config.ConfigError) as exc_info:
        config.init_user_config(cfg_path, force=False)
    assert "--global --force" in str(exc_info.value)

    config.init_user_config(cfg_path, force=True)
    assert created.read_text(encoding="utf-8") == text


def test_load_config_review_context_valid_and_dedup(tmp_path: Path):
    (tmp_path / config.CONFIG_FILENAME).write_text(
        "[review]\n"
        'context = ["docs/plan.md", " README.md ", "docs/plan.md"]\n',
        encoding="utf-8",
    )
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.review.context == ("docs/plan.md", "README.md")


@pytest.mark.parametrize(
    "content",
    [
        'review = "bad"\n',
        "[review]\nextra = ['a.md']\n",
        '[review]\ncontext = "a.md"\n',
        "[review]\ncontext = [123]\n",
        '[review]\ncontext = ["   "]\n',
        '[review]\ncontext = ["/abs/path.md"]\n',
        '[review]\ncontext = ["~/notes.md"]\n',
        '[review]\ncontext = ["../escape.md"]\n',
        '[review]\ncontext = [".git/config"]\n',
        '[review]\ncontext = ["sub/.git/HEAD"]\n',
    ],
)
def test_load_config_rejects_invalid_review_section(tmp_path: Path, content: str):
    (tmp_path / config.CONFIG_FILENAME).write_text(content, encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path)
