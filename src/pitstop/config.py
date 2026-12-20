from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILENAME = ".pitstop.toml"
ALLOWED_TOP_KEYS = frozenset({"commands"})
ALLOWED_COMMAND_KEYS = frozenset({"lint", "lint_fix", "test"})
PYTHON_PROJECT_MARKERS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "Pipfile",
    "poetry.lock",
    "uv.lock",
)


class ConfigError(ValueError):
    """Ошибка загрузки или валидации .pitstop.toml."""


@dataclass(frozen=True)
class CommandsConfig:
    """Команды проверок, заданные в секции [commands] файла .pitstop.toml."""

    lint: str | None = None
    lint_fix: str | None = None
    test: str | None = None

    def resolve_lint(self, max_fix_attempts: int) -> str | None:
        """Возвращает команду линтинга с учётом режима автофикса или None, если стадия выключена."""
        if self.lint is None:
            return None
        if max_fix_attempts > 0 and self.lint_fix is not None:
            return self.lint_fix
        return self.lint


@dataclass(frozen=True)
class PitstopConfig:
    """Загруженная конфигурация репозитория."""

    commands: CommandsConfig
    path: Path


def _parse_command_value(key: str, raw: object) -> str | None:
    """Валидирует одно значение из секции [commands] (непустая строка или false)."""
    if raw is False:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ConfigError(
                f"Значение commands.{key} в {CONFIG_FILENAME} не может быть пустой строкой "
                "(используй false для отключения)."
            )
        return cleaned
    raise ConfigError(
        f"Значение commands.{key} в {CONFIG_FILENAME} должно быть строкой или false."
    )


def _missing_config_message(cfg_path: Path) -> str:
    """Формирует сообщение об отсутствии .pitstop.toml с подсказкой и примером."""
    return (
        f"Не найден файл конфигурации {CONFIG_FILENAME} ({cfg_path}).\n"
        "Создай его командой 'pitstop init' или добавь вручную, например:\n\n"
        "  [commands]\n"
        '  lint = "uv run ruff check ."\n'
        '  lint_fix = "uv run ruff check --fix ."\n'
        '  test = "uv run pytest"\n\n'
        "Для разового запуска без проверок можно передать: --skip lint,test"
    )


def load_config(
    repo_root: Path | None = None, *, required: bool = True
) -> PitstopConfig | None:
    """Загружает и строго валидирует .pitstop.toml в корне репозитория."""
    root = repo_root or Path.cwd()
    cfg_path = root / CONFIG_FILENAME
    if not cfg_path.exists() and not cfg_path.is_symlink():
        if required:
            raise ConfigError(_missing_config_message(cfg_path))
        return None
    if not cfg_path.is_file():
        raise ConfigError(
            f"Путь {CONFIG_FILENAME} ({cfg_path}) не является обычным файлом."
        )

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ConfigError(f"Не удалось прочитать {cfg_path}: {err}") from err

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"Ошибка синтаксиса TOML в {CONFIG_FILENAME}: {err}") from err

    unknown_top = sorted(set(data.keys()) - ALLOWED_TOP_KEYS)
    if unknown_top:
        raise ConfigError(
            f"Неизвестные секции/ключи в {CONFIG_FILENAME}: {', '.join(unknown_top)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_TOP_KEYS))}."
        )

    if "commands" not in data or not isinstance(data["commands"], dict):
        raise ConfigError(
            f"В {CONFIG_FILENAME} должна присутствовать секция [commands]."
        )

    raw_commands = data["commands"]
    unknown_cmds = sorted(set(raw_commands.keys()) - ALLOWED_COMMAND_KEYS)
    if unknown_cmds:
        raise ConfigError(
            f"Неизвестные ключи в [commands] ({CONFIG_FILENAME}): {', '.join(unknown_cmds)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_COMMAND_KEYS))}."
        )

    lint = _parse_command_value("lint", raw_commands["lint"]) if "lint" in raw_commands else None
    lint_fix = (
        _parse_command_value("lint_fix", raw_commands["lint_fix"])
        if "lint_fix" in raw_commands
        else None
    )
    test = _parse_command_value("test", raw_commands["test"]) if "test" in raw_commands else None

    if lint_fix is not None and lint is None:
        raise ConfigError(
            f"Нельзя задавать commands.lint_fix без commands.lint в {CONFIG_FILENAME}."
        )

    return PitstopConfig(
        commands=CommandsConfig(lint=lint, lint_fix=lint_fix, test=test),
        path=cfg_path,
    )


def _is_python_repo(repo_root: Path) -> bool:
    """Определяет, похож ли репозиторий на Python-проект, для выбора шаблона pitstop init."""
    if any((repo_root / marker).is_file() for marker in PYTHON_PROJECT_MARKERS):
        return True
    if any(p.is_file() for p in repo_root.glob("requirements*.txt")):
        return True

    try:
        res = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*.py"],
            cwd=repo_root,
            text=True,
            errors="replace",
            capture_output=True,
            check=False,
        )
    except OSError:
        return any(p.is_file() for p in repo_root.glob("*.py"))
    if res.returncode == 0:
        return bool(res.stdout.strip())
    return any(p.is_file() for p in repo_root.glob("*.py"))


def render_init_template(repo_root: Path) -> str:
    """Возвращает стартовый шаблон .pitstop.toml под тип репозитория."""
    if (repo_root / "uv.lock").is_file():
        return (
            "[commands]\n"
            'lint = "uv run ruff check ."\n'
            'lint_fix = "uv run ruff check --fix ."\n'
            'test = "uv run pytest"\n'
        )
    if _is_python_repo(repo_root):
        return (
            "[commands]\n"
            'lint = "ruff check ."\n'
            'lint_fix = "ruff check --fix ."\n'
            'test = "pytest"\n'
        )
    return (
        "# Настрой команды проверок под свой проект (или оставь false для отключения стадии).\n"
        "# Примеры:\n"
        '#   lint = "npm run lint"\n'
        '#   test = "npm test"\n'
        '#   lint = "golangci-lint run"\n'
        '#   test = "go test ./..."\n'
        "[commands]\n"
        "lint = false\n"
        "test = false\n"
    )


def init_config(repo_root: Path | None = None, *, force: bool = False) -> Path:
    """Создаёт стартовый файл .pitstop.toml в корне репозитория."""
    root = repo_root or Path.cwd()
    cfg_path = root / CONFIG_FILENAME
    if (cfg_path.exists() or cfg_path.is_symlink()) and not force:
        raise ConfigError(
            f"Файл {CONFIG_FILENAME} уже существует ({cfg_path}). "
            "Используй 'pitstop init --force' для перезаписи."
        )
    if not cfg_path.is_symlink() and cfg_path.is_dir():
        raise ConfigError(
            f"Не удалось перезаписать {cfg_path}: по этому пути находится директория."
        )
    template = render_init_template(root)
    if cfg_path.is_symlink():
        try:
            cfg_path.unlink()
        except OSError as err:
            raise ConfigError(
                f"Не удалось удалить симлинк {cfg_path}: {err}"
            ) from err
    try:
        cfg_path.write_text(template, encoding="utf-8")
    except OSError as err:
        raise ConfigError(f"Не удалось записать {cfg_path}: {err}") from err
    return cfg_path
