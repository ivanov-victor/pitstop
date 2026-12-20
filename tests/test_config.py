from pathlib import Path

import pytest

from pitstop import config


def test_load_config_valid_full_and_partial(tmp_path: Path):
    cfg_file = tmp_path / config.CONFIG_FILENAME
    cfg_file.write_text(
        "[commands]\n"
        'lint = "uv run ruff check ."\n'
        'lint_fix = "uv run ruff check --fix ."\n'
        'test = "uv run pytest"\n',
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

    cfg_file.write_text('[commands]\nlint = "make lint"\n', encoding="utf-8")
    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.commands.resolve_lint(0) == "make lint"
    assert loaded.commands.resolve_lint(2) == "make lint"
    assert loaded.commands.test is None


def test_load_config_allows_false_to_disable_stages(tmp_path: Path):
    (tmp_path / config.CONFIG_FILENAME).write_text(
        "[commands]\nlint = false\ntest = false\n",
        encoding="utf-8",
    )

    loaded = config.load_config(tmp_path)
    assert loaded is not None
    assert loaded.commands.lint is None
    assert loaded.commands.resolve_lint(2) is None
    assert loaded.commands.test is None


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
        "[commands\nlint = 'ruff'",
        "[other]\nfoo = 1\n",
        '[commands]\nlint = "ruff"\n[extra]\nx = 1\n',
        '[commands]\nlnt = "ruff"\n',
        '[commands]\nlint = "   "\n',
        "[commands]\nlint = true\n",
        '[commands]\nlint = false\nlint_fix = "ruff --fix"\n',
        '[commands]\nlint_fix = "ruff --fix"\n',
    ],
)
def test_load_config_invalid_fails_even_when_optional(tmp_path: Path, content: str):
    (tmp_path / config.CONFIG_FILENAME).write_text(content, encoding="utf-8")

    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path, required=False)


def test_render_init_template_detects_project_type(tmp_path: Path):
    uv_dir = tmp_path / "uv_repo"
    uv_dir.mkdir()
    (uv_dir / "uv.lock").write_text("", encoding="utf-8")
    uv_tpl = config.render_init_template(uv_dir)
    assert 'lint = "uv run ruff check ."' in uv_tpl
    assert 'lint_fix = "uv run ruff check --fix ."' in uv_tpl
    assert 'test = "uv run pytest"' in uv_tpl

    py_dir = tmp_path / "py_repo"
    py_dir.mkdir()
    (py_dir / "requirements-dev.txt").write_text("pytest\n", encoding="utf-8")
    py_tpl = config.render_init_template(py_dir)
    assert 'lint = "ruff check ."' in py_tpl
    assert 'test = "pytest"' in py_tpl

    other_dir = tmp_path / "other_repo"
    other_dir.mkdir()
    (other_dir / "package.json").write_text("{}", encoding="utf-8")
    other_tpl = config.render_init_template(other_dir)
    assert "lint = false" in other_tpl
    assert "test = false" in other_tpl
    assert "npm run lint" in other_tpl


def test_init_config_refuses_overwrite_without_force(tmp_path: Path):
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    created = config.init_config(tmp_path)
    assert created == tmp_path / config.CONFIG_FILENAME
    assert 'test = "uv run pytest"' in created.read_text(encoding="utf-8")

    created.write_text("[commands]\nlint = false\n", encoding="utf-8")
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
