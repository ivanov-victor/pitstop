from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

STAGE_NAMES = ("rebase", "lint", "test", "review", "push", "pr")
AGENT_NAMES = ("agy", "codex")
PR_LANGS = ("en", "ru")
DEFAULT_PR_LANG = "en"

CONFIG_FILENAME = ".pitstop.toml"
USER_CONFIG_RELPATH = Path("pitstop") / "config.toml"

ALLOWED_TOP_KEYS = frozenset({"commands", "pr", "pipeline", "review"})
ALLOWED_COMMAND_KEYS = frozenset({"lint", "lint_fix", "test"})
ALLOWED_PR_KEYS = frozenset({"lang", "draft"})
ALLOWED_PIPELINE_KEYS = frozenset({"skip"})
ALLOWED_REVIEW_KEYS = frozenset({"context"})
ALLOWED_USER_TOP_KEYS = frozenset({"agents", "pr"})
ALLOWED_AGENTS_KEYS = frozenset({"default", "review"})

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
    """Ошибка загрузки или валидации конфигурации pitstop."""


@dataclass(frozen=True)
class CommandsConfig:
    """Команды проверок, заданные в секции [commands] файла .pitstop.toml."""

    lint: str | None = None
    lint_fix: str | None = None
    test: str | None = None

    def resolve_lint(self, max_fix_attempts: int) -> str | None:
        """Возвращает команду линтинга с учётом режима автофикса или None, если команда не задана."""
        if self.lint is None:
            return None
        if max_fix_attempts > 0 and self.lint_fix is not None:
            return self.lint_fix
        return self.lint


@dataclass(frozen=True)
class PRConfig:
    """Настройки генерации PR из секции [pr]."""

    lang: str | None = None
    draft: bool | None = None


@dataclass(frozen=True)
class PipelineConfig:
    """Настройки пайплайна из секции [pipeline]."""

    skip: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ReviewConfig:
    """Настройки AI-ревью из секции [review]."""

    context: tuple[str, ...] = ()


@dataclass(frozen=True)
class PitstopConfig:
    """Загруженная конфигурация репозитория (.pitstop.toml)."""

    commands: CommandsConfig
    path: Path
    pr: PRConfig = field(default_factory=PRConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)


@dataclass(frozen=True)
class AgentsConfig:
    """Порядок приоритетов AI-агентов из секции [agents] пользовательского конфига."""

    default: tuple[str, ...] = ()
    review: tuple[str, ...] = ()


@dataclass(frozen=True)
class UserConfig:
    """Глобальная пользовательская конфигурация (~/.config/pitstop/config.toml)."""

    agents: AgentsConfig = field(default_factory=AgentsConfig)
    pr: PRConfig = field(default_factory=PRConfig)
    path: Path | None = None


def get_user_config_path() -> Path:
    """Возвращает путь к глобальному пользовательскому конфигу с учётом $XDG_CONFIG_HOME."""
    xdg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_home) if xdg_home else Path.home() / ".config"
    return base / USER_CONFIG_RELPATH


def _command_disable_hint(key: str) -> str:
    """Возвращает подсказку по отключению команды в [commands]."""
    if key == "lint_fix":
        return "удали этот ключ, если команда автофикса не нужна"
    return f'для отключения этапа используй [pipeline] skip = ["{key}"]'


def _parse_command_value(key: str, raw: object) -> str:
    """Валидирует одно значение из секции [commands] (непустая строка)."""
    if isinstance(raw, bool):
        raise ConfigError(
            f"Значение commands.{key} в {CONFIG_FILENAME} должно быть строкой "
            f"({_command_disable_hint(key)})."
        )
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ConfigError(
                f"Значение commands.{key} в {CONFIG_FILENAME} не может быть пустой строкой "
                f"({_command_disable_hint(key)})."
            )
        return cleaned
    raise ConfigError(
        f"Значение commands.{key} в {CONFIG_FILENAME} должно быть строкой."
    )


def _parse_commands_section(raw: object) -> CommandsConfig:
    """Валидирует секцию [commands] в .pitstop.toml."""
    if not isinstance(raw, dict):
        raise ConfigError(f"Секция [commands] в {CONFIG_FILENAME} должна быть таблицей.")
    unknown_cmds = sorted(set(raw.keys()) - ALLOWED_COMMAND_KEYS)
    if unknown_cmds:
        raise ConfigError(
            f"Неизвестные ключи в [commands] ({CONFIG_FILENAME}): {', '.join(unknown_cmds)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_COMMAND_KEYS))}."
        )

    lint = _parse_command_value("lint", raw["lint"]) if "lint" in raw else None
    lint_fix = (
        _parse_command_value("lint_fix", raw["lint_fix"])
        if "lint_fix" in raw
        else None
    )
    test = _parse_command_value("test", raw["test"]) if "test" in raw else None

    if lint_fix is not None and lint is None:
        raise ConfigError(
            f"Нельзя задавать commands.lint_fix без commands.lint в {CONFIG_FILENAME}."
        )
    return CommandsConfig(lint=lint, lint_fix=lint_fix, test=test)


def _parse_pr_section(raw: object, source_name: str) -> PRConfig:
    """Валидирует секцию [pr]."""
    if not isinstance(raw, dict):
        raise ConfigError(f"Секция [pr] в {source_name} должна быть таблицей.")
    unknown = sorted(set(raw.keys()) - ALLOWED_PR_KEYS)
    if unknown:
        raise ConfigError(
            f"Неизвестные ключи в [pr] ({source_name}): {', '.join(unknown)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_PR_KEYS))}."
        )
    lang: str | None = None
    if "lang" in raw:
        raw_lang = raw["lang"]
        if not isinstance(raw_lang, str):
            raise ConfigError(
                f"Значение pr.lang в {source_name} должно быть строкой: {', '.join(PR_LANGS)}."
            )
        lang = raw_lang.strip().lower()
        if lang not in PR_LANGS:
            raise ConfigError(
                f"Неизвестное значение pr.lang '{raw_lang}' в {source_name}. "
                f"Доступны: {', '.join(PR_LANGS)}."
            )
    draft: bool | None = None
    if "draft" in raw:
        raw_draft = raw["draft"]
        if not isinstance(raw_draft, bool):
            raise ConfigError(
                f"Значение pr.draft в {source_name} должно быть булевым (true или false)."
            )
        draft = raw_draft
    return PRConfig(lang=lang, draft=draft)


def _parse_pipeline_section(raw: object, source_name: str) -> PipelineConfig:
    """Валидирует секцию [pipeline]."""
    if not isinstance(raw, dict):
        raise ConfigError(f"Секция [pipeline] в {source_name} должна быть таблицей.")
    unknown = sorted(set(raw.keys()) - ALLOWED_PIPELINE_KEYS)
    if unknown:
        raise ConfigError(
            f"Неизвестные ключи в [pipeline] ({source_name}): {', '.join(unknown)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_PIPELINE_KEYS))}."
        )
    if "skip" not in raw:
        return PipelineConfig()
    raw_skip = raw["skip"]
    if not isinstance(raw_skip, list):
        raise ConfigError(
            f"Значение pipeline.skip в {source_name} должно быть списком строк."
        )
    stages: set[str] = set()
    for item in raw_skip:
        if not isinstance(item, str):
            raise ConfigError(
                f"Все элементы pipeline.skip в {source_name} должны быть строками."
            )
        stage = item.strip()
        if stage not in STAGE_NAMES:
            raise ConfigError(
                f"Неизвестная стадия '{item}' в pipeline.skip ({source_name}). "
                f"Доступны: {', '.join(STAGE_NAMES)}."
            )
        stages.add(stage)
    return PipelineConfig(skip=frozenset(stages))


def _parse_review_section(raw: object, source_name: str) -> ReviewConfig:
    """Валидирует секцию [review]."""
    if not isinstance(raw, dict):
        raise ConfigError(f"Секция [review] в {source_name} должна быть таблицей.")
    unknown = sorted(set(raw.keys()) - ALLOWED_REVIEW_KEYS)
    if unknown:
        raise ConfigError(
            f"Неизвестные ключи в [review] ({source_name}): {', '.join(unknown)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_REVIEW_KEYS))}."
        )
    if "context" not in raw:
        return ReviewConfig()
    raw_context = raw["context"]
    if not isinstance(raw_context, list):
        raise ConfigError(
            f"Значение review.context в {source_name} должно быть списком строк."
        )
    paths: list[str] = []
    for item in raw_context:
        if not isinstance(item, str):
            raise ConfigError(
                f"Все элементы review.context в {source_name} должны быть строками."
            )
        cleaned = item.strip()
        if not cleaned:
            raise ConfigError(
                f"Элементы review.context в {source_name} не могут быть пустыми строками."
            )
        rel = Path(cleaned)
        if rel.is_absolute() or cleaned.startswith("~") or ".." in rel.parts:
            raise ConfigError(
                f"Недопустимый путь '{item}' в review.context ({source_name}): "
                "разрешены только относительные пути внутри репозитория без '~' и '..'."
            )
        if ".git" in rel.parts:
            raise ConfigError(
                f"Недопустимый путь '{item}' в review.context ({source_name}): "
                "доступ к директории .git запрещён."
            )
        paths.append(cleaned)
    return ReviewConfig(context=tuple(dict.fromkeys(paths)))


def _parse_agent_priority_list(
    key: str, raw: object, source_name: str
) -> tuple[str, ...]:
    """Валидирует непустой список приоритетов агентов."""
    if not isinstance(raw, list) or not raw:
        raise ConfigError(
            f"Значение agents.{key} в {source_name} должно быть непустым списком строк "
            f"({', '.join(AGENT_NAMES)})."
        )
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise ConfigError(
                f"Все элементы agents.{key} в {source_name} должны быть строками."
            )
        agent = entry.strip()
        if agent not in AGENT_NAMES:
            raise ConfigError(
                f"Неизвестный AI-агент '{entry}' в agents.{key} ({source_name}). "
                f"Доступны: {', '.join(AGENT_NAMES)}."
            )
        items.append(agent)
    return tuple(dict.fromkeys(items))


def _parse_agents_section(raw: object, source_name: str) -> AgentsConfig:
    """Валидирует секцию [agents] глобального конфига."""
    if not isinstance(raw, dict):
        raise ConfigError(f"Секция [agents] в {source_name} должна быть таблицей.")
    unknown = sorted(set(raw.keys()) - ALLOWED_AGENTS_KEYS)
    if unknown:
        raise ConfigError(
            f"Неизвестные ключи в [agents] ({source_name}): {', '.join(unknown)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_AGENTS_KEYS))}."
        )
    default_order = (
        _parse_agent_priority_list("default", raw["default"], source_name)
        if "default" in raw
        else ()
    )
    review_order = (
        _parse_agent_priority_list("review", raw["review"], source_name)
        if "review" in raw
        else ()
    )
    return AgentsConfig(default=default_order, review=review_order)


def _read_toml_file(cfg_path: Path, display_name: str) -> dict[str, object]:
    """Читает обычный файл и парсит TOML, выбрасывая ConfigError при любых проблемах."""
    if not cfg_path.is_file():
        raise ConfigError(
            f"Путь {display_name} ({cfg_path}) не является обычным файлом."
        )
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ConfigError(f"Не удалось прочитать {cfg_path}: {err}") from err
    try:
        return tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(
            f"Ошибка синтаксиса TOML в {display_name}: {err}"
        ) from err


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

    data = _read_toml_file(cfg_path, CONFIG_FILENAME)
    if not data:
        raise ConfigError(
            f"В {CONFIG_FILENAME} должна присутствовать хотя бы одна секция: "
            f"{', '.join(sorted(ALLOWED_TOP_KEYS))}."
        )

    unknown_top = sorted(set(data.keys()) - ALLOWED_TOP_KEYS)
    if unknown_top:
        raise ConfigError(
            f"Неизвестные секции/ключи в {CONFIG_FILENAME}: {', '.join(unknown_top)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_TOP_KEYS))}."
        )

    commands = (
        _parse_commands_section(data["commands"])
        if "commands" in data
        else CommandsConfig()
    )
    pr_cfg = (
        _parse_pr_section(data["pr"], CONFIG_FILENAME) if "pr" in data else PRConfig()
    )
    pipeline_cfg = (
        _parse_pipeline_section(data["pipeline"], CONFIG_FILENAME)
        if "pipeline" in data
        else PipelineConfig()
    )
    review_cfg = (
        _parse_review_section(data["review"], CONFIG_FILENAME)
        if "review" in data
        else ReviewConfig()
    )

    return PitstopConfig(
        commands=commands,
        path=cfg_path,
        pr=pr_cfg,
        pipeline=pipeline_cfg,
        review=review_cfg,
    )


def load_user_config(config_path: Path | None = None) -> UserConfig | None:
    """Загружает и строго валидирует глобальный конфиг ~/.config/pitstop/config.toml."""
    cfg_path = config_path or get_user_config_path()
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return None

    display_name = str(cfg_path)
    data = _read_toml_file(cfg_path, display_name)
    unknown_top = sorted(set(data.keys()) - ALLOWED_USER_TOP_KEYS)
    if unknown_top:
        raise ConfigError(
            f"Неизвестные секции/ключи в {display_name}: {', '.join(unknown_top)}. "
            f"Допустимы: {', '.join(sorted(ALLOWED_USER_TOP_KEYS))}."
        )

    agents = (
        _parse_agents_section(data["agents"], display_name)
        if "agents" in data
        else AgentsConfig()
    )
    pr_cfg = _parse_pr_section(data["pr"], display_name) if "pr" in data else PRConfig()
    return UserConfig(agents=agents, pr=pr_cfg, path=cfg_path)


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
            "\n"
            '# Pull request description language ("en" or "ru").\n'
            "[pr]\n"
            '# lang = "en"\n'
            "# Create pull requests as drafts by default.\n"
            "# draft = true\n"
            "\n"
            "# Skip pipeline stages permanently for this repo.\n"
            "# Stages: rebase, lint, test, review, push, pr\n"
            "# One-off skip via CLI: pitstop run --skip rebase,review\n"
            "[pipeline]\n"
            '# skip = ["rebase", "review"]\n'
            "\n"
            "# Optional context files for AI review (relative paths inside this repo).\n"
            "[review]\n"
            '# context = ["README.md"]\n'
        )
    if _is_python_repo(repo_root):
        return (
            "[commands]\n"
            'lint = "ruff check ."\n'
            'lint_fix = "ruff check --fix ."\n'
            'test = "pytest"\n'
            "\n"
            '# Pull request description language ("en" or "ru").\n'
            "[pr]\n"
            '# lang = "en"\n'
            "# Create pull requests as drafts by default.\n"
            "# draft = true\n"
            "\n"
            "# Skip pipeline stages permanently for this repo.\n"
            "# Stages: rebase, lint, test, review, push, pr\n"
            "# One-off skip via CLI: pitstop run --skip rebase,review\n"
            "[pipeline]\n"
            '# skip = ["rebase", "review"]\n'
            "\n"
            "# Optional context files for AI review (relative paths inside this repo).\n"
            "[review]\n"
            '# context = ["README.md"]\n'
        )
    return (
        "# Configure check commands for your project, e.g.:\n"
        '#   lint = "npm run lint"\n'
        '#   test = "npm test"\n'
        '#   lint = "golangci-lint run"\n'
        '#   test = "go test ./..."\n'
        "[commands]\n"
        "\n"
        '# Pull request description language ("en" or "ru").\n'
        "[pr]\n"
        '# lang = "en"\n'
        "# Create pull requests as drafts by default.\n"
        "# draft = true\n"
        "\n"
        "# Skip pipeline stages permanently for this repo.\n"
        "# Stages: rebase, lint, test, review, push, pr\n"
        "# One-off skip via CLI: pitstop run --skip rebase,review\n"
        "[pipeline]\n"
        '# skip = ["rebase", "review"]\n'
        "\n"
        "# Optional context files for AI review (relative paths inside this repo).\n"
        "[review]\n"
        '# context = ["README.md"]\n'
    )


def render_global_init_template() -> str:
    """Возвращает стартовый шаблон глобального пользовательского конфига."""
    return (
        "# Global personal defaults for pitstop (applies to all repositories).\n"
        "# Order defines fallback priority if an agent is missing, fails, or hits limits.\n"
        "[agents]\n"
        '# default = ["agy", "codex"]\n'
        '# review = ["codex", "agy"]\n'
        "\n"
        '# Fallback pull request description language ("en" or "ru") when not set in .pitstop.toml.\n'
        "[pr]\n"
        '# lang = "en"\n'
        "# Fallback draft mode for created PRs when not set in .pitstop.toml.\n"
        "# draft = true\n"
    )


def _write_config_template(
    cfg_path: Path,
    template: str,
    *,
    force: bool,
    force_hint: str,
    display_name: str,
) -> Path:
    """Безопасно записывает шаблон конфига с учётом --force, директорий и симлинков."""
    if (cfg_path.exists() or cfg_path.is_symlink()) and not force:
        raise ConfigError(
            f"Файл {display_name} уже существует ({cfg_path}). "
            f"Используй '{force_hint}' для перезаписи."
        )
    if not cfg_path.is_symlink() and cfg_path.is_dir():
        raise ConfigError(
            f"Не удалось перезаписать {cfg_path}: по этому пути находится директория."
        )
    if cfg_path.is_symlink():
        try:
            cfg_path.unlink()
        except OSError as err:
            raise ConfigError(
                f"Не удалось удалить симлинк {cfg_path}: {err}"
            ) from err
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(template, encoding="utf-8")
    except OSError as err:
        raise ConfigError(f"Не удалось записать {cfg_path}: {err}") from err
    return cfg_path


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
    return _write_config_template(
        cfg_path,
        template,
        force=force,
        force_hint="pitstop init --force",
        display_name=CONFIG_FILENAME,
    )


def init_user_config(config_path: Path | None = None, *, force: bool = False) -> Path:
    """Создаёт стартовый глобальный конфиг ~/.config/pitstop/config.toml."""
    cfg_path = config_path or get_user_config_path()
    if (cfg_path.exists() or cfg_path.is_symlink()) and not force:
        raise ConfigError(
            f"Файл {cfg_path} уже существует. "
            "Используй 'pitstop init --global --force' для перезаписи."
        )
    if not cfg_path.is_symlink() and cfg_path.is_dir():
        raise ConfigError(
            f"Не удалось перезаписать {cfg_path}: по этому пути находится директория."
        )
    template = render_global_init_template()
    return _write_config_template(
        cfg_path,
        template,
        force=force,
        force_hint="pitstop init --global --force",
        display_name=str(cfg_path),
    )
