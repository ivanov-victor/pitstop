import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from pathlib import Path

from pitstop.config import (
    AGENT_NAMES,
    CONFIG_FILENAME,
    DEFAULT_PR_LANG,
    PR_LANGS,
    STAGE_NAMES,
    CommandsConfig,
    ConfigError,
    get_user_config_path,
    init_config,
    init_user_config,
    load_config,
    load_user_config,
)
from pitstop.pr import (
    PRE_PR_STAGES,
    PipelineReport,
    StageRecord,
    draft_pr,
    edit_draft_in_editor,
    extract_command_summary,
    format_pr_preview,
    get_pr_git_context,
    resolve_pr_draft,
    resolve_pr_lang,
)
from pitstop.review import (
    ReviewContextError,
    ReviewContextFile,
    ReviewInput,
    build_review_fix_prompt,
    build_review_prompt_with_meta,
    get_review_commits,
    load_review_context_files,
)

LINT_CHECK_CMD = "ruff check ."
LINT_FIX_CMD = "ruff check --fix ."
TEST_CMD = "pytest"
MAX_UNTRACKED_HASH_BYTES = 50 * 1024 * 1024
PROTECTED_BRANCHES = ("main", "master")
MAX_CONTEXT_CHARS = 100_000
AGENT_TIMEOUT_SECONDS = 330
AGY_PRINT_TIMEOUT = "5m"
GIT_NON_INTERACTIVE_TIMEOUT_SECONDS = 120
AUTO_COMMIT_MESSAGE = "chore(pitstop): apply automated fixes"
SKILL_META_FILENAME = ".pitstop-skill.json"
DIFF_EXCLUDES = (
    ":(exclude)*.lock",
    ":(exclude)package-lock.json",
    ":(exclude)pnpm-lock.yaml",
    ":(exclude)yarn.lock",
)


def get_lint_cmd(max_fix_attempts: int) -> str:
    """Возвращает команду линтера с автофиксом или только проверку при --no-fix."""
    return LINT_FIX_CMD if max_fix_attempts > 0 else LINT_CHECK_CMD


def run(cmd: list[str] | str) -> None:
    """Выполняет внешнюю команду (без shell для списка аргументов) и останавливается при ошибке."""
    if isinstance(cmd, list):
        print(f"\n▶ {shlex.join(cmd)}")
        subprocess.run(cmd, check=True)
        return
    print(f"\n▶ {cmd}")
    subprocess.run(cmd, shell=True, check=True)


def _run_non_interactive(
    cmd: list[str], *, timeout: int = GIT_NON_INTERACTIVE_TIMEOUT_SECONDS
) -> None:
    """Выполняет внешнюю команду без интерактивного ввода и git-промптов."""
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    }
    print(f"\n▶ {shlex.join(cmd)}")
    try:
        subprocess.run(
            cmd,
            check=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        sys.exit(
            f"\n❌ Команда '{shlex.join(cmd)}' не завершилась за {timeout} сек "
            "(возможно, ожидает интерактивный ввод SSH/GPG или зависла сеть)."
        )


def run_capture(cmd: str) -> tuple[int, str]:
    """Запускает shell-команду, печатает вывод и возвращает (код_возврата, вывод)."""
    print(f"\n▶ {cmd}")
    result = subprocess.run(
        cmd,
        shell=True,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    output = (result.stdout or "").strip()
    if output:
        print(output)
    return result.returncode, output


def truncate_text(
    text: str, limit: int = MAX_CONTEXT_CHARS, *, keep_tail: bool = False
) -> str:
    """Обрезает слишком длинный diff или лог, сохраняя начало или конец."""
    if len(text) <= limit:
        return text
    if keep_tail:
        return f"... [обрезано: показаны последние {limit} из {len(text)} символов]\n\n{text[-limit:]}"
    return f"{text[:limit]}\n\n... [обрезано: показаны первые {limit} из {len(text)} символов]"


def parse_agy_stream(raw_stdout: str) -> str:
    """Собирает итоговый текст ответа из NDJSON-потока agy (--output-format stream-json)."""
    chunks: list[str] = []
    fallback = ""
    structured_output = ""
    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        event = obj.get("event")
        if event == "step_update":
            step_update = obj.get("step_update")
            if isinstance(step_update, dict):
                delta = step_update.get("text_delta")
                if isinstance(delta, str):
                    chunks.append(delta)
        elif event == "result":
            result = obj.get("result")
            if isinstance(result, dict):
                structured = result.get("structured_output")
                if isinstance(structured, dict):
                    structured_output = json.dumps(structured, ensure_ascii=False)
                for key in ("response", "text"):
                    val = result.get(key)
                    if isinstance(val, str) and val:
                        fallback = val
                        break
    return structured_output or "".join(chunks) or fallback


def detect_agent() -> str:
    """Находит первый доступный в PATH AI-агент из AGENT_NAMES."""
    for name in AGENT_NAMES:
        if shutil.which(name):
            return name
    sys.exit(f"\n❌ Не найден ни один AI-агент ({', '.join(AGENT_NAMES)}).")


def resolve_agent(requested: str | None) -> str:
    """Определяет AI-агента: флаг --agent > PITSTOP_AGENT > автоопределение."""
    agent = requested or os.environ.get("PITSTOP_AGENT") or detect_agent()
    if agent not in AGENT_NAMES:
        sys.exit(
            f"\n❌ Неизвестный AI-агент '{agent}'. Доступны: {', '.join(AGENT_NAMES)}."
        )
    if not shutil.which(agent):
        sys.exit(f"\n❌ Команда '{agent}' не найдена в PATH.")
    return agent


def resolve_optional_agent(requested: str | None) -> str | None:
    """Пробует определить AI-агент, возвращая None при автоопределении без агента в PATH."""
    explicit = requested or os.environ.get("PITSTOP_AGENT")
    if explicit:
        return resolve_agent(explicit)
    try:
        return resolve_agent(None)
    except SystemExit:
        return None


def _normalize_agents(agent: str | Sequence[str] | None) -> tuple[str, ...]:
    """Приводит описание агента(ов) к кортежу имён."""
    if not agent:
        return ()
    if isinstance(agent, str):
        return (agent,)
    return tuple(str(item) for item in agent if item)


def _collapse_agents(agents: tuple[str, ...]) -> str | tuple[str, ...] | None:
    """Компактно представляет цепочку агентов (None / str / tuple)."""
    if not agents:
        return None
    if len(agents) == 1:
        return agents[0]
    return agents


def resolve_agent_chain(
    requested: str | None,
    *,
    env_var: str = "PITSTOP_AGENT",
    priority: Sequence[str] | None = None,
    optional: bool = False,
) -> tuple[str, ...]:
    """Возвращает упорядоченную цепочку доступных AI-агентов для запуска с fallback."""
    if requested:
        return (resolve_agent(requested),)
    env_value = os.environ.get(env_var)
    if env_value:
        return (resolve_agent(env_value),)
    if env_var != "PITSTOP_AGENT":
        general_env_value = os.environ.get("PITSTOP_AGENT")
        if general_env_value:
            return (resolve_agent(general_env_value),)
    if priority:
        found = tuple(dict.fromkeys(name for name in priority if shutil.which(name)))
        if found:
            return found
        if optional:
            return ()
        sys.exit(f"\n❌ Не найден ни один AI-агент ({', '.join(priority)}).")

    first = resolve_optional_agent(None) if optional else resolve_agent(None)
    if first is None:
        return ()
    return (first,)


def _run_agy(
    prompt: str,
    *,
    allow_edits: bool = False,
    capture: bool = False,
    json_schema: dict[str, object] | None = None,
) -> str:
    """Запускает agy, передавая промпт через stdin в формате stream-json."""
    cmd = [
        "agy",
        "--disable-slash-commands",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode",
        "accept-edits" if allow_edits else "plan",
        "--print-timeout",
        AGY_PRINT_TIMEOUT,
    ]
    if json_schema is not None:
        cmd.extend(["--json-schema", json.dumps(json_schema, ensure_ascii=False)])

    payload = (
        json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
        + "\n"
    )
    res = subprocess.run(
        cmd,
        input=payload,
        text=True,
        errors="replace",
        capture_output=True,
        timeout=AGENT_TIMEOUT_SECONDS,
        check=False,
    )
    text = parse_agy_stream(res.stdout)
    if res.returncode != 0:
        err_out = text or res.stdout
        if err_out:
            print(err_out, end="" if err_out.endswith("\n") else "\n")
        if res.stderr:
            print(res.stderr, end="", file=sys.stderr)
        raise subprocess.CalledProcessError(res.returncode, cmd)

    if capture:
        return text
    if text:
        print(text)
    return ""


def _run_codex(
    prompt: str,
    *,
    allow_edits: bool = False,
    capture: bool = False,
    json_schema: dict[str, object] | None = None,
) -> str:
    """Запускает codex exec, передавая промпт обычным текстом через stdin ('-')."""
    cmd = (
        ["codex", "exec", "--full-auto"]
        if allow_edits
        else ["codex", "exec", "-s", "read-only"]
    )
    schema_path: Path | None = None
    try:
        if json_schema is not None:
            fd, tmp_name = tempfile.mkstemp(prefix="pitstop-schema-", suffix=".json")
            schema_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(json_schema, fh, ensure_ascii=False)
            cmd.extend(["--output-schema", str(schema_path)])
        cmd.append("-")

        if capture:
            res = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                errors="replace",
                capture_output=True,
                timeout=AGENT_TIMEOUT_SECONDS,
                check=False,
            )
            if res.returncode != 0:
                if res.stdout:
                    print(res.stdout, end="")
                if res.stderr:
                    print(res.stderr, end="", file=sys.stderr)
                raise subprocess.CalledProcessError(res.returncode, cmd)
            return res.stdout

        subprocess.run(
            cmd,
            input=prompt,
            text=True,
            errors="replace",
            timeout=AGENT_TIMEOUT_SECONDS,
            check=True,
        )
        return ""
    finally:
        if schema_path is not None:
            schema_path.unlink(missing_ok=True)


def run_agent(
    prompt: str,
    *,
    agent: str = "agy",
    allow_edits: bool = False,
    capture: bool = False,
    json_schema: dict[str, object] | None = None,
) -> str:
    """Запускает выбранный AI-агент, передавая промпт через stdin."""
    try:
        if agent == "agy":
            return _run_agy(
                prompt,
                allow_edits=allow_edits,
                capture=capture,
                json_schema=json_schema,
            )
        if agent == "codex":
            return _run_codex(
                prompt,
                allow_edits=allow_edits,
                capture=capture,
                json_schema=json_schema,
            )
    except subprocess.TimeoutExpired:
        sys.exit(
            f"\n❌ Агент '{agent}' не ответил за {AGENT_TIMEOUT_SECONDS} сек (таймаут)."
        )
    raise ValueError(f"Unsupported agent: {agent}")


def run_agent_with_fallback(
    prompt: str,
    *,
    agents: str | Sequence[str],
    allow_edits: bool = False,
    capture: bool = False,
    json_schema: dict[str, object] | None = None,
    require_non_empty: bool = False,
) -> tuple[str, str]:
    """Запускает AI-агента с автоматическим переключением на следующего из списка при сбое."""
    chain = _normalize_agents(agents)
    if not chain:
        sys.exit(f"\n❌ Не найден ни один AI-агент ({', '.join(AGENT_NAMES)}).")

    for idx, candidate in enumerate(chain):
        has_next = idx + 1 < len(chain)
        fp_before = _get_worktree_fingerprint() if (allow_edits and has_next) else None
        call_kwargs: dict[str, object] = {
            "agent": candidate,
            "allow_edits": allow_edits,
            "capture": capture,
        }
        if json_schema is not None:
            call_kwargs["json_schema"] = json_schema
        try:
            output = run_agent(prompt, **call_kwargs)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, SystemExit, OSError):
            if not has_next:
                raise
            if allow_edits:
                fp_after = _get_worktree_fingerprint()
                if fp_before is None or fp_after is None or fp_after != fp_before:
                    raise
            print(
                f"\n⚠️ Агент '{candidate}' недоступен или завершился с ошибкой — "
                f"переключаюсь на '{chain[idx + 1]}'..."
            )
            continue

        if require_non_empty and not output.strip():
            if has_next:
                print(
                    f"\n⚠️ Агент '{candidate}' вернул пустой ответ — "
                    f"переключаюсь на '{chain[idx + 1]}'..."
                )
                continue
            sys.exit(
                f"\n❌ Агент '{candidate}' вернул пустой ответ "
                "(возможно, изменился формат вывода или произошёл сбой)."
            )
        return candidate, output

    raise RuntimeError("Unreachable fallback loop state")


def _check_non_fixable_exit(cmd: str, returncode: int, output: str = "") -> None:
    """Останавливает пайплайн без вызова AI при ошибках запуска самой команды (126/127 или uv spawn)."""
    if returncode == 127:
        sys.exit(
            f"\n❌ Команда '{cmd}' не найдена (код 127) — AI-автоисправление здесь не поможет.\n"
            f"Проверь команду в {CONFIG_FILENAME}, установи инструмент или пропусти стадию через --skip."
        )
    if returncode == 126:
        sys.exit(
            f"\n❌ Нет прав на запуск команды '{cmd}' (код 126) — AI-автоисправление здесь не поможет."
        )
    if returncode == 2 and "error: Failed to spawn:" in output:
        sys.exit(
            f"\n❌ Не удалось запустить инструмент в команде '{cmd}' (код 2) — "
            "AI-автоисправление здесь не поможет.\n"
            f"Проверь команду в {CONFIG_FILENAME}, установи инструмент в проект "
            "или пропусти стадию через --skip."
        )


def _get_worktree_fingerprint() -> str | None:
    """Возвращает хеш текущего состояния рабочего дерева git или None, если git недоступен."""
    try:
        top_res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if top_res.returncode != 0:
        return None
    repo_root = Path(os.fsdecode(top_res.stdout.rstrip(b"\r\n")))

    try:
        status_res = subprocess.run(
            ["git", "status", "--porcelain=v1", "-uall", "-z"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if status_res.returncode != 0:
        return None

    hasher = hashlib.sha256()
    hasher.update(status_res.stdout)

    try:
        head_res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    hasher.update(b"\0")
    hasher.update(head_res.stdout if head_res.returncode == 0 else b"<unborn>")

    for diff_cmd in (
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--binary"],
        ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary"],
    ):
        try:
            diff_res = subprocess.run(
                diff_cmd,
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            return None
        if diff_res.returncode != 0:
            return None
        hasher.update(b"\0")
        hasher.update(diff_res.stdout)

    remaining_budget = MAX_UNTRACKED_HASH_BYTES
    tokens = status_res.stdout.split(b"\0")
    idx = 0
    while idx < len(tokens) and tokens[idx]:
        entry = tokens[idx]
        if len(entry) >= 2 and (
            entry[0:1] in (b"R", b"C") or entry[1:2] in (b"R", b"C")
        ):
            idx += 2
        else:
            idx += 1

        if not entry.startswith(b"?? "):
            continue
        raw_path = entry[3:]
        file_path = repo_root / Path(os.fsdecode(raw_path))
        hasher.update(b"\0")
        hasher.update(raw_path)
        hasher.update(b"\0")
        try:
            if file_path.is_symlink():
                hasher.update(b"symlink:")
                hasher.update(os.fsencode(os.readlink(file_path)))
            elif file_path.is_file():
                st = file_path.stat()
                if st.st_size <= remaining_budget:
                    remaining_budget -= st.st_size
                    with file_path.open("rb") as fh:
                        hasher.update(hashlib.file_digest(fh, "sha256").digest())
                else:
                    hasher.update(f"large:{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
        except OSError:
            pass

    return hasher.hexdigest()


def run_with_fix(
    cmd: str, max_attempts: int = 2, agent: str | Sequence[str] = "agy"
) -> tuple[int, str]:
    """Запускает команду и при ошибке просит AI-агента исправить код, затем повторяет."""
    chain = _normalize_agents(agent)
    returncode, output = run_capture(cmd)
    _check_non_fixable_exit(cmd, returncode, output)

    for attempt in range(1, max_attempts + 1):
        if returncode == 0:
            return attempt - 1, output
        if not chain:
            sys.exit(
                "\n❌ Агент для автоисправления не найден — "
                "проверь [agents] default в ~/.config/pitstop/config.toml или передай --agent."
            )
        print(
            f"\n🔧 Попытка автоисправления {attempt}/{max_attempts} через {chain[0]}..."
        )
        truncated = truncate_text(output, keep_tail=True)
        fix_prompt = (
            f"Команда `{cmd}` завершилась с ошибкой:\n\n"
            f"```\n{truncated}\n```\n\n"
            "Внеси минимальные правки в файлы проекта, чтобы исправить эту ошибку. "
            "Не запускай shell-команды самостоятельно — pitstop перезапустит проверку сразу после твоих правок."
        )
        before = _get_worktree_fingerprint()
        used_agent, _ = run_agent_with_fallback(
            fix_prompt, agents=chain, allow_edits=True
        )
        after = _get_worktree_fingerprint()
        if before is not None and after == before:
            sys.exit(
                f"\n❌ Агент '{used_agent}' не внёс правок в файлы — "
                f"повторный запуск '{cmd}' не имеет смысла."
            )
        returncode, output = run_capture(cmd)
        _check_non_fixable_exit(cmd, returncode, output)

    if returncode != 0:
        if max_attempts == 0:
            raise subprocess.CalledProcessError(returncode, cmd)
        sys.exit(
            f"\n❌ Команда '{cmd}' не прошла после {max_attempts} попыток автоисправления."
        )
    return max_attempts, output


def _run_checked_stage(
    name: str,
    cmd: str,
    max_fix_attempts: int,
    agent: str | Sequence[str],
    report: PipelineReport | None = None,
) -> None:
    """Запускает проверку через run_with_fix и фиксирует результат в PipelineReport."""
    res = run_with_fix(cmd, max_fix_attempts, agent)
    if report is None:
        return
    if isinstance(res, tuple) and len(res) == 2:
        attempts, output = res
    else:
        attempts, output = 0, ""
    prev = report.get(name)
    total_attempts = (prev.fix_attempts if prev is not None else 0) + attempts
    report.record(
        StageRecord(
            name=name,
            status="passed",
            command=cmd,
            fix_attempts=total_attempts,
            summary=extract_command_summary(cmd, output),
        )
    )


def _run_lint_stage(
    max_fix_attempts: int,
    agent: str | Sequence[str],
    report: PipelineReport | None = None,
    *,
    commands: CommandsConfig | None = None,
) -> None:
    """Выполняет стадию lint по .pitstop.toml (или пропускает, если команда не задана)."""
    if commands is not None:
        cmd = commands.resolve_lint(max_fix_attempts)
        if cmd is None:
            print(f"\n⏭ Пропуск стадии lint (отключена в {CONFIG_FILENAME})")
            if report is not None:
                report.record(
                    StageRecord(
                        name="lint",
                        status="skipped",
                        summary=f"disabled in {CONFIG_FILENAME}",
                    )
                )
            return
    else:
        cmd = get_lint_cmd(max_fix_attempts)
    _run_checked_stage("lint", cmd, max_fix_attempts, agent, report)


def _run_test_stage(
    max_fix_attempts: int,
    agent: str | Sequence[str],
    report: PipelineReport | None = None,
    *,
    commands: CommandsConfig | None = None,
) -> None:
    """Выполняет стадию test по .pitstop.toml (или пропускает, если команда не задана)."""
    if commands is not None:
        cmd = commands.test
        if cmd is None:
            print(f"\n⏭ Пропуск стадии test (отключена в {CONFIG_FILENAME})")
            if report is not None:
                report.record(
                    StageRecord(
                        name="test",
                        status="skipped",
                        summary=f"disabled in {CONFIG_FILENAME}",
                    )
                )
            return
    else:
        cmd = TEST_CMD
    _run_checked_stage("test", cmd, max_fix_attempts, agent, report)


def get_base_branch() -> str:
    """Определяет базовую ветку origin (main/master) через origin/HEAD."""
    res = subprocess.run(
        ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0:
        ref = res.stdout.strip()
        if ref.startswith("origin/"):
            return ref.removeprefix("origin/")
    return "main"


def get_current_branch() -> str:
    """Возвращает имя текущей git-ветки или пустую строку при detached HEAD."""
    return subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()


def ensure_feature_branch(base_branch: str) -> str:
    """Запрещает запуск pitstop на базовой/защищённой ветке или detached HEAD."""
    branch = get_current_branch()
    if not branch:
        sys.exit(
            "\n❌ Репозиторий в состоянии detached HEAD. "
            "Создай ветку: git switch -c <имя-ветки>"
        )
    if branch == base_branch or branch in PROTECTED_BRANCHES:
        sys.exit(
            f"\n❌ Нельзя запускать pitstop на ветке '{branch}'. "
            "Создай фича-ветку: git switch -c <имя-ветки>"
        )
    return branch


def has_uncommitted_changes() -> bool:
    """Проверяет, есть ли незакоммиченные изменения в рабочем дереве."""
    return bool(subprocess.check_output(["git", "status", "--porcelain"], text=True).strip())


def is_rebase_in_progress() -> bool:
    """Проверяет, находится ли репозиторий в состоянии незавершённого rebase."""
    for marker in ("rebase-merge", "rebase-apply"):
        res = subprocess.run(
            ["git", "rev-parse", "--git-path", marker],
            text=True,
            capture_output=True,
            check=False,
        )
        path_str = res.stdout.strip()
        if res.returncode == 0 and path_str and Path(path_str).exists():
            return True
    return False


def get_repo_root() -> Path:
    """Возвращает корень git-репозитория или завершает работу, если мы вне git-репо."""
    res = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        text=True,
        errors="replace",
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        sys.exit(
            "\n❌ Текущая папка не является git-репозиторием. "
            "Запусти pitstop внутри проекта с git."
        )
    return Path(res.stdout.strip())


def ensure_no_rebase_in_progress() -> None:
    """Останавливает скрипт, если в репозитории уже висит незавершённый rebase."""
    if is_rebase_in_progress():
        sys.exit(
            "\n⚠️ В репозитории уже идёт незавершённый rebase.\n"
            "Заверши его: git add . && git rebase --continue "
            "(или отмени: git rebase --abort),\n"
            "затем продолжи: pitstop run --from lint"
        )


def rebase_branch(base_branch: str = "main") -> None:
    """Обновляет origin/<base_branch> и перебазирует текущую ветку с проверками."""
    ensure_no_rebase_in_progress()
    if has_uncommitted_changes():
        sys.exit(
            "\n⚠️ Есть незакоммиченные правки — rebase их не примет.\n"
            "Закоммить их или спрячь через 'git stash', затем перезапусти: pitstop run"
        )

    run(["git", "fetch", "origin", base_branch])
    try:
        run(["git", "rebase", f"origin/{base_branch}"])
    except subprocess.CalledProcessError:
        if is_rebase_in_progress():
            sys.exit(
                "\n❌ Конфликт при rebase. Реши конфликты в файлах и выполни:\n"
                "  git add . && git rebase --continue\n"
                "  (или отмени: git rebase --abort)\n"
                "После завершения rebase продолжи: pitstop run --from lint"
            )
        raise


def get_diff(base_branch: str = "main") -> str:
    """Возвращает diff относительно точки ответвления от origin/<base_branch>, исключая lock-файлы."""
    base = subprocess.check_output(
        ["git", "merge-base", f"origin/{base_branch}", "HEAD"],
        text=True,
        errors="replace",
    ).strip()
    return subprocess.check_output(
        ["git", "diff", base, "--", ".", *DIFF_EXCLUDES],
        text=True,
        errors="replace",
    )


def resolve_max_review_rounds(
    requested: int | None, *, max_fix: int, yes: bool = False
) -> int:
    """Определяет максимум раундов автоисправления на стадии review."""
    if max_fix <= 0 or yes:
        return 0
    if requested is not None:
        return max(0, requested)
    return max_fix


def _prompt_review_action(prompt_text: str) -> str:
    """Читает выбор пользователя на стадии review с обработкой EOF/Ctrl+C."""
    try:
        return input(prompt_text).strip().lower()
    except EOFError:
        sys.exit(
            "\nОстановлено на стадии review: нет интерактивного ввода. "
            "Запусти в обычном терминале."
        )
    except KeyboardInterrupt:
        sys.exit("\nОстановлено пользователем на стадии review.")


def _format_truncation_ratio(shown: int, total: int) -> str:
    """Коротко форматирует долю показанных символов для таблицы PR (например, 100k/125k)."""
    if shown < 1000:
        return f"{shown}/{total}"
    shown_k = shown // 1000
    total_k = max(shown_k + 1, round(total / 1000))
    return f"{shown_k}k/{total_k}k"


def ai_review(
    max_fix_attempts: int = 2,
    base_branch: str = "main",
    agent: str | Sequence[str] = "agy",
    report: PipelineReport | None = None,
    *,
    skip_stages: frozenset[str] = frozenset(),
    commands: CommandsConfig | None = None,
    fix_agent: str | Sequence[str] | None = None,
    yes: bool = False,
    max_review_rounds: int | None = None,
    context_files: Sequence[ReviewContextFile] = (),
    notes: Sequence[str] = (),
) -> None:
    """Проводит AI-ревью diff и при выборе 'f' исправляет замечания с повторной проверкой."""
    review_agents = _normalize_agents(agent)
    if not review_agents:
        sys.exit(f"\n❌ Не найден ни один AI-агент ({', '.join(AGENT_NAMES)}).")
    fix_agents = _normalize_agents(fix_agent) if fix_agent is not None else review_agents
    effective_review_rounds = resolve_max_review_rounds(
        max_review_rounds, max_fix=max_fix_attempts, yes=yes
    )
    cleaned_notes = tuple(note.strip() for note in notes if note.strip())
    ctx_tuple = tuple(context_files)
    fix_rounds = 0

    while True:
        diff = get_diff(base_branch)
        if not diff.strip():
            print(f"Нет изменений относительно origin/{base_branch}.")
            if report is not None:
                report.record(
                    StageRecord(
                        name="review",
                        status="skipped",
                        fix_attempts=fix_rounds,
                        summary=f"no changes vs origin/{base_branch}",
                    )
                )
            return

        commits = get_review_commits(base_branch)
        built = build_review_prompt_with_meta(
            ReviewInput(
                diff=diff,
                commits=commits,
                context_files=ctx_tuple,
                notes=cleaned_notes,
            )
        )
        context_summary_parts: list[str] = []
        if ctx_tuple:
            labels = ", ".join(item.label for item in ctx_tuple)
            context_summary_parts.append(f"файлы ({labels})")
        if cleaned_notes:
            context_summary_parts.append(f"заметки ({len(cleaned_notes)})")
        if commits:
            commit_count = len([line for line in commits.splitlines() if line.strip()])
            context_summary_parts.append(f"коммиты ветки ({commit_count})")
        if context_summary_parts:
            print(f"📎 Контекст ревью: {', '.join(context_summary_parts)}")
        if built.truncated:
            details = ", ".join(
                f"{sec.name} ({f'{sec.shown:,}'.replace(',', ' ')} "
                f"из {f'{sec.total:,}'.replace(',', ' ')} симв.)"
                for sec in built.truncated
            )
            print(f"⚠️ Для AI-ревью часть данных обрезана: {details}.")
        trunc_compact = ", ".join(
            f"{sec.name} {_format_truncation_ratio(sec.shown, sec.total)}"
            for sec in built.truncated
        )

        print(f"\n🤖 Запускаю AI-ревью через {review_agents[0]}...")
        _, review = run_agent_with_fallback(
            built.prompt,
            agents=review_agents,
            capture=True,
            require_non_empty=True,
        )
        print(review)

        if yes:
            print("\nℹ️ Режим -y: интерактивное подтверждение review пропущено.")
            if report is not None:
                summary = (
                    f"AI review ran (-y, findings not triaged; truncated: {trunc_compact})"
                    if trunc_compact
                    else "AI review ran (-y, findings not triaged)"
                )
                report.record(
                    StageRecord(
                        name="review",
                        status="needs_review",
                        fix_attempts=fix_rounds,
                        summary=summary,
                    )
                )
            return

        can_fix = effective_review_rounds > 0 and fix_rounds < effective_review_rounds
        if can_fix and not fix_agents:
            print(
                "\n⚠️ Автоисправление (f) недоступно: "
                "агент из [agents] default не найден в PATH."
            )
            prompt_text = "\nДальше? [y — продолжить / N — стоп]: "
        elif can_fix:
            prompt_text = (
                f"\nДальше? [y — продолжить / f — исправить через {fix_agents[0]} "
                f"({fix_rounds + 1}/{effective_review_rounds}) / N — стоп]: "
            )
        else:
            if effective_review_rounds > 0 and fix_rounds >= effective_review_rounds:
                print(
                    f"\n⚠️ Достигнут лимит раундов автоисправления review "
                    f"({fix_rounds}/{effective_review_rounds})."
                )
            prompt_text = "\nДальше? [y — продолжить / N — стоп]: "

        answer = _prompt_review_action(prompt_text)

        if answer == "y":
            if report is not None:
                summary = (
                    f"AI review approved (truncated: {trunc_compact})"
                    if trunc_compact
                    else "AI review approved"
                )
                report.record(
                    StageRecord(
                        name="review",
                        status="passed",
                        fix_attempts=fix_rounds,
                        summary=summary,
                    )
                )
            return

        if answer == "f" and can_fix:
            if not fix_agents:
                sys.exit(
                    "\n❌ Агент для исправлений не найден — "
                    "проверь [agents] default в ~/.config/pitstop/config.toml или передай --agent."
                )
            print(
                f"\n🔧 Раунд автоисправления review "
                f"{fix_rounds + 1}/{effective_review_rounds} через {fix_agents[0]}..."
            )
            fix_prompt = build_review_fix_prompt(review)
            before = _get_worktree_fingerprint()
            used_agent, _ = run_agent_with_fallback(
                fix_prompt, agents=fix_agents, allow_edits=True
            )
            after = _get_worktree_fingerprint()
            if before is not None and after == before:
                print(
                    f"\n⚠️ Агент '{used_agent}' не внёс правок в файлы — "
                    "повторный запуск проверок и AI-ревью пропущен."
                )
                follow_up = _prompt_review_action(
                    "\nДальше? [y — продолжить / N — стоп]: "
                )
                if follow_up == "y":
                    if report is not None:
                        summary = (
                            f"AI review approved (truncated: {trunc_compact})"
                            if trunc_compact
                            else "AI review approved"
                        )
                        report.record(
                            StageRecord(
                                name="review",
                                status="passed",
                                fix_attempts=fix_rounds,
                                summary=summary,
                            )
                        )
                    return
                sys.exit("Остановлено пользователем на стадии review.")

            fix_rounds += 1
            if "lint" not in skip_stages:
                _run_lint_stage(max_fix_attempts, fix_agents, report, commands=commands)
            if "test" not in skip_stages:
                _run_test_stage(max_fix_attempts, fix_agents, report, commands=commands)
            continue

        sys.exit("Остановлено пользователем на стадии review.")


def should_auto_commit(
    *,
    yes: bool,
    no_auto_commit: bool,
    max_fix: int,
    active_stages: set[str],
) -> bool:
    """Определяет, включён ли безопасный автокоммит автоправок перед push."""
    if not yes or no_auto_commit or max_fix <= 0:
        return False
    if "push" not in active_stages:
        return False
    return bool(active_stages & {"lint", "test", "review"})


def list_new_files() -> list[str]:
    """Возвращает новые (неотслеживаемые и добавленные в индекс) файлы в рабочем дереве."""
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"],
        text=True,
        errors="replace",
    ).splitlines()
    staged_added = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=A"],
        text=True,
        errors="replace",
    ).splitlines()
    return list(dict.fromkeys(line for line in (*untracked, *staged_added) if line))


def auto_commit_autofixes() -> bool:
    """Коммитит изменения, внесённые автофиксом, в отслеживаемых файлах."""
    if not has_uncommitted_changes():
        return False
    new_files = list_new_files()
    if new_files:
        preview = ", ".join(new_files[:5])
        if len(new_files) > 5:
            preview += f" (+ ещё {len(new_files) - 5})"
        sys.exit(
            f"\n⚠️ Обнаружены новые файлы ({preview}) — "
            "автокоммит их не добавляет, чтобы случайно не отправить артефакты или секреты.\n"
            "Проверь 'git status', добавь и закоммить нужные файлы вручную, "
            "затем продолжи: pitstop run --from push"
        )
    print("\n💾 Автокоммит автоправок перед push...")
    _run_non_interactive(["git", "add", "-u"])
    staged_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if staged_check.returncode == 0:
        if has_uncommitted_changes():
            sys.exit(
                "\n⚠️ Не удалось подготовить изменения к автокоммиту — "
                "проверь 'git status' и закоммить вручную."
            )
        return False
    if staged_check.returncode != 1:
        raise subprocess.CalledProcessError(
            staged_check.returncode, ["git", "diff", "--cached", "--quiet"]
        )
    _run_non_interactive(["git", "commit", "-m", AUTO_COMMIT_MESSAGE])
    if has_uncommitted_changes():
        sys.exit(
            "\n⚠️ После автокоммита остались незакоммиченные изменения "
            "(возможно, сработал pre-commit hook). "
            "Проверь 'git status', закоммить их и продолжи: pitstop run --from push"
        )
    return True


def push_branch(
    base_branch: str = "main",
    *,
    auto_commit: bool = False,
    non_interactive: bool = False,
) -> None:
    """Отправляет ветку в origin, требуя фича-ветку и чистое рабочее дерево."""
    ensure_feature_branch(base_branch)
    if has_uncommitted_changes():
        if auto_commit:
            auto_commit_autofixes()
        else:
            sys.exit(
                "\n⚠️ Есть незакоммиченные правки (возможно, после автофикса). "
                "Проверь 'git diff', закоммить их и продолжи: pitstop run --from push"
            )
    push_cmd = ["git", "push", "--force-with-lease", "-u", "origin", "HEAD"]
    if non_interactive:
        _run_non_interactive(push_cmd)
    else:
        run(push_cmd)


def run_gh_pr_create(
    base_branch: str,
    title: str,
    body: str,
    *,
    draft: bool = False,
    non_interactive: bool = False,
) -> None:
    """Создаёт PR через gh, передавая тело через временный файл (не занимая stdin)."""
    fd, tmp_name = tempfile.mkstemp(prefix="pitstop-pr-body-", suffix=".md")
    body_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        cmd = [
            "gh",
            "pr",
            "create",
            "--base",
            base_branch,
            "--title",
            title,
            "--body-file",
            str(body_path),
        ]
        if draft:
            cmd.append("--draft")
        run_kwargs: dict[str, object] = {}
        if non_interactive:
            run_kwargs["stdin"] = subprocess.DEVNULL
            run_kwargs["env"] = {**os.environ, "GH_PROMPT_DISABLED": "1"}
        print(f"\n▶ {shlex.join(cmd)}")
        subprocess.run(cmd, check=True, **run_kwargs)
    finally:
        body_path.unlink(missing_ok=True)


def create_pr(
    base_branch: str = "main",
    agent: str | Sequence[str] | None = "agy",
    report: PipelineReport | None = None,
    *,
    pr_lang: str = DEFAULT_PR_LANG,
    preview_only: bool = False,
    yes: bool = False,
    draft: bool = False,
) -> None:
    """Генерирует структурированный PR, показывает превью и создаёт PR через gh."""
    if not preview_only:
        if not shutil.which("gh"):
            print(
                "\n⏭ Пропуск стадии pr: утилита 'gh' не найдена "
                "(открой PR по ссылке из вывода git push выше или установи gh)."
            )
            return

        view_kwargs: dict[str, object] = {
            "text": True,
            "errors": "replace",
            "capture_output": True,
        }
        if yes:
            view_kwargs["stdin"] = subprocess.DEVNULL
            view_kwargs["env"] = {**os.environ, "GH_PROMPT_DISABLED": "1"}
        view = subprocess.run(
            ["gh", "pr", "view", "--json", "url,state"],
            check=False,
            **view_kwargs,
        )
        if view.returncode == 0:
            try:
                pr_info = json.loads(view.stdout)
            except json.JSONDecodeError:
                pr_info = None
            if isinstance(pr_info, dict) and pr_info.get("state") == "OPEN":
                url = pr_info.get("url")
                print(f"\nℹ️ PR уже открыт: {url}" if url else "\nℹ️ PR уже открыт.")
                return

    if has_uncommitted_changes():
        print(
            "\n⚠️ Есть незакоммиченные правки — они не учтены в описании PR "
            "(берутся только коммиты до HEAD)."
        )

    git_ctx = get_pr_git_context(base_branch, DIFF_EXCLUDES)
    agents = _normalize_agents(agent)
    if report is None:
        report = PipelineReport(
            base_branch=base_branch,
            started_from="pr",
        )
    if not report.head_branch:
        report.head_branch = git_ctx.get("head_branch", "")
    if not report.head_sha:
        report.head_sha = git_ctx.get("head_sha", "")

    if not git_ctx.get("diff", "").strip() and not git_ctx.get("commits", "").strip():
        print(f"\n⏭ Пропуск стадии pr: нет изменений относительно origin/{base_branch}.")
        return

    if agents:
        print(f"\n📝 Генерирую описание PR ({pr_lang}) через {agents[0]}...")
    else:
        print(f"\n📝 Генерирую описание PR ({pr_lang})...")
    pr_draft = draft_pr(
        report,
        agent=agent,
        lang=pr_lang,
        run_agent_fn=run_agent,
        git_ctx=git_ctx,
        truncate_fn=truncate_text,
    )
    if pr_draft.used_fallback:
        if pr_draft.fallback_reason:
            print(
                f"\n⚠️ Использован детерминированный черновик PR "
                f"(причина: {pr_draft.fallback_reason})."
            )
        else:
            print("\n⚠️ Использован детерминированный черновик PR.")
    print(format_pr_preview(pr_draft))

    if preview_only:
        pr_label = "Draft PR" if draft else "PR"
        print(f"\nℹ️ Режим --pr-preview: {pr_label} не отправлен на GitHub.")
        return

    if yes:
        print("\n🚀 Режим -y: создаю Draft PR..." if draft else "\n🚀 Режим -y: создаю PR...")
        run_gh_pr_create(
            base_branch,
            pr_draft.title,
            pr_draft.body,
            draft=draft,
            non_interactive=True,
        )
        return

    prompt_text = (
        "\nСоздать Draft PR? [y — создать / e — редактировать / f — gh --fill / N — отмена]: "
        if draft
        else "\nСоздать PR? [y — создать / e — редактировать / f — gh --fill / N — отмена]: "
    )
    while True:
        try:
            answer = input(prompt_text).strip().lower()
        except EOFError:
            sys.exit(
                "\nОстановлено на стадии pr: нет интерактивного ввода. "
                "Запусти в обычном терминале."
            )
        except KeyboardInterrupt:
            sys.exit("\nСоздание PR отменено пользователем.")

        if answer == "y":
            run_gh_pr_create(
                base_branch,
                pr_draft.title,
                pr_draft.body,
                draft=draft,
            )
            return
        if answer == "e":
            pr_draft = edit_draft_in_editor(pr_draft)
            print(format_pr_preview(pr_draft))
            continue
        if answer == "f":
            fill_cmd = ["gh", "pr", "create", "--base", base_branch, "--fill"]
            if draft:
                fill_cmd.append("--draft")
            run(fill_cmd)
            return

        sys.exit("Создание PR отменено пользователем.")


def _run_rebase_stage(base_branch: str, report: PipelineReport | None) -> None:
    """Выполняет стадию rebase и при наличии report фиксирует факт её прохождения."""
    rebase_branch(base_branch)
    if report is not None:
        report.record(
            StageRecord(
                name="rebase",
                status="passed",
                command=f"git rebase origin/{base_branch}",
            )
        )


def parse_skip_stages(raw_values: list[str] | None) -> frozenset[str]:
    """Разбирает значения --skip (поддерживает повтор флага и список через запятую)."""
    if not raw_values:
        return frozenset()
    result: set[str] = set()
    for raw in raw_values:
        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue
            if item not in STAGE_NAMES:
                sys.exit(
                    f"\n❌ Неизвестная стадия в --skip: '{item}'. "
                    f"Доступны: {', '.join(STAGE_NAMES)}."
                )
            result.add(item)
    return frozenset(result)


def build_stages(
    max_fix_attempts: int,
    base_branch: str = "main",
    agent: str | Sequence[str] | None = "agy",
    report: PipelineReport | None = None,
    *,
    pr_lang: str = DEFAULT_PR_LANG,
    pr_preview: bool = False,
    skip_stages: frozenset[str] = frozenset(),
    commands: CommandsConfig | None = None,
    review_agent: str | Sequence[str] | None = None,
    yes: bool = False,
    pr_draft: bool = False,
    max_review_rounds: int | None = None,
    auto_commit: bool | Callable[[], bool] = False,
    review_context: Sequence[ReviewContextFile] = (),
    review_notes: Sequence[str] = (),
) -> list[tuple[str, Callable[[], None]]]:
    """Собирает список стадий пайплайна в порядке выполнения."""
    active_agents = _normalize_agents(agent)
    active_agent_arg: str | tuple[str, ...] = _collapse_agents(active_agents) or ()
    active_review_agents = (
        _normalize_agents(review_agent) if review_agent is not None else active_agents
    )
    active_review_arg: str | tuple[str, ...] = _collapse_agents(active_review_agents) or ()
    return [
        ("rebase", lambda: _run_rebase_stage(base_branch, report)),
        (
            "lint",
            lambda: _run_lint_stage(
                max_fix_attempts,
                active_agent_arg,
                report,
                commands=commands,
            ),
        ),
        (
            "test",
            lambda: _run_test_stage(
                max_fix_attempts,
                active_agent_arg,
                report,
                commands=commands,
            ),
        ),
        (
            "review",
            lambda: ai_review(
                max_fix_attempts,
                base_branch,
                active_review_arg,
                report=report,
                skip_stages=skip_stages,
                commands=commands,
                fix_agent=active_agent_arg,
                yes=yes,
                max_review_rounds=max_review_rounds,
                context_files=review_context,
                notes=review_notes,
            ),
        ),
        (
            "push",
            lambda: push_branch(
                base_branch,
                auto_commit=bool(auto_commit()) if callable(auto_commit) else auto_commit,
                non_interactive=yes,
            ),
        ),
        (
            "pr",
            lambda: create_pr(
                base_branch,
                agent,
                report,
                pr_lang=pr_lang,
                preview_only=pr_preview,
                yes=yes,
                draft=pr_draft,
            ),
        ),
    ]


def get_version() -> str:
    """Возвращает установленную версию пакета pitstop."""
    try:
        return version("pitstop")
    except PackageNotFoundError:
        return "0.0.0-dev"


def get_skill_install_path() -> Path:
    """Возвращает путь установки встроенного SKILL.md."""
    return Path.home() / ".agents" / "skills" / "pitstop" / "SKILL.md"


def get_skill_meta_path(skill_path: Path | None = None) -> Path:
    """Возвращает путь файла метаданных (sha256 и auto_update) рядом со SKILL.md."""
    return (skill_path or get_skill_install_path()).parent / SKILL_META_FILENAME


def _sha256_bytes(data: bytes) -> str:
    """Возвращает hex-хеш SHA-256 для переданных байтов."""
    return hashlib.sha256(data).hexdigest()


def _read_skill_meta(meta_path: Path) -> dict[str, object] | None:
    """Читает JSON-метаданные скилла или возвращает None, если файл отсутствует или повреждён."""
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_bytes(
    path: Path, data: bytes, *, replace_symlink: bool = False
) -> None:
    """Атомарно записывает байты в файл (без CRLF-преобразования и обхода симлинков)."""
    if not path.is_symlink() and path.is_dir():
        raise ValueError(
            f"Не удалось перезаписать {path}: по этому пути находится директория."
        )
    if path.is_symlink() and not replace_symlink:
        raise ValueError(
            f"Не удалось записать {path}: по этому пути находится симлинк."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.tmp-")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_skill_meta(
    meta_path: Path, *, sha256: str, auto_update: bool, replace_symlink: bool = False
) -> None:
    """Атомарно сохраняет JSON-метаданные установленного скилла."""
    payload = (
        json.dumps({"sha256": sha256, "auto_update": auto_update}, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(meta_path, payload, replace_symlink=replace_symlink)


def get_bundled_skill_text() -> str:
    """Читает текст встроенного SKILL.md из пакета pitstop."""
    return files("pitstop").joinpath("SKILL.md").read_text(encoding="utf-8")


def install_skill(
    target_path: Path | None = None, *, force: bool = False
) -> tuple[Path, bool]:
    """Устанавливает встроенный SKILL.md и включает автообновление; возвращает (путь, обновлён)."""
    dest = target_path or get_skill_install_path()
    meta_path = get_skill_meta_path(dest)
    bundled_bytes = get_bundled_skill_text().encode("utf-8")
    bundled_hash = _sha256_bytes(bundled_bytes)

    if not dest.is_symlink() and dest.is_dir():
        raise ValueError(
            f"Не удалось перезаписать {dest}: по этому пути находится директория."
        )
    if dest.is_file() and not dest.is_symlink():
        try:
            existing_hash = _sha256_bytes(dest.read_bytes())
        except OSError:
            existing_hash = None
        if existing_hash == bundled_hash:
            _write_skill_meta(
                meta_path,
                sha256=bundled_hash,
                auto_update=True,
                replace_symlink=force,
            )
            return dest, False
        meta = _read_skill_meta(meta_path)
        is_unmodified_previous = (
            meta is not None
            and isinstance(meta.get("sha256"), str)
            and existing_hash == meta["sha256"]
        )
        if not force and not is_unmodified_previous:
            raise ValueError(
                f"Файл скилла уже существует и отличается от встроенной версии ({dest}). "
                "Используй 'pitstop skill install --force' для перезаписи."
            )
    elif (dest.exists() or dest.is_symlink()) and not force:
        raise ValueError(
            f"Файл скилла уже существует и отличается от встроенной версии ({dest}). "
            "Используй 'pitstop skill install --force' для перезаписи."
        )
    _atomic_write_bytes(dest, bundled_bytes, replace_symlink=force)
    _write_skill_meta(
        meta_path,
        sha256=bundled_hash,
        auto_update=True,
        replace_symlink=force,
    )
    return dest, True


def set_skill_auto_update(enabled: bool, target_path: Path | None = None) -> Path:
    """Включает или выключает автообновление установленного SKILL.md."""
    dest = target_path or get_skill_install_path()
    meta_path = get_skill_meta_path(dest)
    if not dest.is_file() or dest.is_symlink():
        raise ValueError(
            "Скилл pitstop не установлен. Сначала выполни 'pitstop skill install'."
        )
    meta = _read_skill_meta(meta_path)
    if meta is not None and isinstance(meta.get("sha256"), str):
        sha = meta["sha256"]
    else:
        current_hash = _sha256_bytes(dest.read_bytes())
        bundled_hash = _sha256_bytes(get_bundled_skill_text().encode("utf-8"))
        if current_hash != bundled_hash:
            raise ValueError(
                f"Метаданные скилла отсутствуют или повреждены, а {dest} отличается от встроенной версии. "
                "Выполни 'pitstop skill install --force'."
            )
        sha = bundled_hash
    _write_skill_meta(meta_path, sha256=sha, auto_update=enabled, replace_symlink=False)
    return dest


def sync_installed_skill(target_path: Path | None = None) -> str:
    """Тихо обновляет установленный SKILL.md, если включено автообновление и файл не правился."""
    try:
        dest = target_path or get_skill_install_path()
        meta_path = get_skill_meta_path(dest)
        if not meta_path.exists() and not meta_path.is_symlink():
            return "not_installed"
        meta = _read_skill_meta(meta_path)
        if meta is None or meta.get("auto_update") is not True:
            return "disabled"

        bundled_bytes = get_bundled_skill_text().encode("utf-8")
        bundled_hash = _sha256_bytes(bundled_bytes)
        if dest.is_symlink() or not dest.is_file():
            print(
                f"⚠️ Автообновление скилла пропущено: {dest} изменён или заменён. "
                "Проверь и выполни 'pitstop skill install --force'.",
                file=sys.stderr,
            )
            return "skipped"

        current_hash = _sha256_bytes(dest.read_bytes())
        if current_hash == bundled_hash:
            if meta.get("sha256") != bundled_hash:
                _write_skill_meta(
                    meta_path, sha256=bundled_hash, auto_update=True, replace_symlink=False
                )
            return "up_to_date"
        if current_hash == meta.get("sha256"):
            _atomic_write_bytes(dest, bundled_bytes, replace_symlink=False)
            _write_skill_meta(
                meta_path, sha256=bundled_hash, auto_update=True, replace_symlink=False
            )
            print(f"ℹ️ Скилл pitstop обновлён: {dest}", file=sys.stderr)
            return "updated"

        print(
            f"⚠️ Автообновление скилла пропущено: {dest} изменён вручную. "
            "Проверь и выполни 'pitstop skill install --force'.",
            file=sys.stderr,
        )
        return "skipped"
    except (OSError, ValueError):
        return "error"


def build_parser() -> argparse.ArgumentParser:
    """Создаёт парсер аргументов CLI с подкомандой run и флагом --version."""
    parser = argparse.ArgumentParser(
        prog="pitstop",
        description="Локальный пайплайн проверок, AI-ревью и создания PR",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {get_version()}",
    )
    subparsers = parser.add_subparsers(dest="command")
    run_parser = subparsers.add_parser(
        "run",
        help="Запустить пайплайн проверок и создания PR",
    )
    run_parser.add_argument(
        "--from",
        dest="start_from",
        default=STAGE_NAMES[0],
        choices=STAGE_NAMES,
    )
    run_parser.add_argument(
        "--local",
        action="store_true",
        help="Пропустить push и создание PR",
    )
    run_parser.add_argument(
        "--no-fix",
        action="store_true",
        help="Отключить AI-автоисправление при ошибках",
    )
    run_parser.add_argument(
        "--max-fix",
        type=int,
        default=2,
        help="Максимум попыток автоисправления на стадию (по умолчанию 2)",
    )
    run_parser.add_argument(
        "--max-review-rounds",
        type=int,
        default=None,
        help="Максимум раундов автоисправления на стадии review (по умолчанию --max-fix; 0 отключает; в режиме -y не применяется)",
    )
    run_parser.add_argument(
        "--agent",
        choices=AGENT_NAMES,
        default=None,
        help="AI-агент для всех стадий запуска (по умолчанию из конфига или автоопределение)",
    )
    run_parser.add_argument(
        "--review-agent",
        choices=AGENT_NAMES,
        default=None,
        help="AI-агент только для стадии review (переопределяет --agent и конфиг)",
    )
    run_parser.add_argument(
        "--context",
        action="append",
        default=[],
        metavar="FILE",
        help="Файл с контекстом задачи для AI-ревью (можно повторять флаг)",
    )
    run_parser.add_argument(
        "--note",
        action="append",
        default=[],
        metavar="TEXT",
        help="Короткая текстовая заметка о цели задачи для AI-ревью (можно повторять флаг)",
    )
    run_parser.add_argument(
        "--pr-lang",
        choices=PR_LANGS,
        default=None,
        help="Язык описания PR: en или ru (по умолчанию из конфига или en)",
    )
    run_parser.add_argument(
        "--pr-preview",
        action="store_true",
        help="Сгенерировать и показать черновик PR без push и без отправки на GitHub",
    )
    run_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Неинтерактивный режим без input(); по умолчанию создаёт Draft PR",
    )
    draft_group = run_parser.add_mutually_exclusive_group()
    draft_group.add_argument(
        "--draft",
        action="store_true",
        help="Создать PR в статусе Draft",
    )
    draft_group.add_argument(
        "--ready",
        action="store_true",
        help="Создать обычный (не Draft) PR, даже с -y или [pr] draft = true",
    )
    run_parser.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="STAGE",
        help="Пропустить стадию (можно повторять флаг или указывать через запятую)",
    )
    run_parser.add_argument(
        "--no-auto-commit",
        action="store_true",
        help="Отключить автокоммит автоправок перед push в режиме -y",
    )
    init_parser = subparsers.add_parser(
        "init",
        help=f"Создать стартовый {CONFIG_FILENAME} в корне репозитория",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать существующий файл конфигурации",
    )
    init_parser.add_argument(
        "--global",
        dest="is_global",
        action="store_true",
        help="Создать глобальный пользовательский конфиг (~/.config/pitstop/config.toml)",
    )
    skill_parser = subparsers.add_parser(
        "skill",
        help="Установить или показать встроенный SKILL.md для AI-агентов",
    )
    skill_subparsers = skill_parser.add_subparsers(dest="skill_command")
    skill_install_parser = skill_subparsers.add_parser(
        "install",
        help="Установить SKILL.md в ~/.agents/skills/pitstop/SKILL.md",
    )
    skill_install_parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать существующий SKILL.md",
    )
    skill_subparsers.add_parser(
        "show",
        help="Вывести встроенный SKILL.md в stdout",
    )
    skill_auto_parser = skill_subparsers.add_parser(
        "auto-update",
        help="Включить или выключить автообновление SKILL.md",
    )
    skill_auto_parser.add_argument(
        "state",
        choices=("on", "off"),
        help="Режим автообновления: on или off",
    )
    return parser


def _compute_active_stages(
    start_from: str,
    skip_stages: frozenset[str],
    *,
    local: bool,
    pr_preview: bool,
) -> set[str]:
    """Вычисляет множество стадий, которые реально будут запущены."""
    start_idx = STAGE_NAMES.index(start_from)
    active: set[str] = set()
    for stage_name in STAGE_NAMES[start_idx:]:
        if stage_name in skip_stages:
            continue
        if stage_name == "push" and (local or pr_preview):
            continue
        if stage_name == "pr" and local and not pr_preview:
            continue
        active.add(stage_name)
    return active


def _resolve_run_agents(
    args: argparse.Namespace,
    active_stages: set[str],
    max_fix: int,
    commands: CommandsConfig | None,
    user_agents: tuple[tuple[str, ...], tuple[str, ...]] = ((), ()),
    *,
    max_review_rounds: int | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Определяет цепочки агентов (default_agents, review_agents) для активных стадий."""
    default_priority, review_priority = user_agents
    effective_default_prio = default_priority or None
    effective_review_prio = review_priority or default_priority or None

    lint_runs = "lint" in active_stages and (
        commands is None or commands.resolve_lint(max_fix) is not None
    )
    test_runs = "test" in active_stages and (
        commands is None or commands.test is not None
    )
    need_default_required = max_fix > 0 and (lint_runs or test_runs)
    need_review = "review" in active_stages
    effective_review_rounds = (
        max_fix if max_review_rounds is None else max_review_rounds
    )

    if need_default_required or args.agent:
        default_agents = resolve_agent_chain(
            args.agent,
            env_var="PITSTOP_AGENT",
            priority=effective_default_prio,
            optional=False,
        )
    elif (
        "review" in active_stages and effective_review_rounds > 0
    ) or "pr" in active_stages:
        default_agents = resolve_agent_chain(
            args.agent,
            env_var="PITSTOP_AGENT",
            priority=effective_default_prio,
            optional=True,
        )
    else:
        default_agents = ()

    if need_review or args.review_agent:
        review_agents = resolve_agent_chain(
            args.review_agent or args.agent,
            env_var="PITSTOP_REVIEW_AGENT",
            priority=effective_review_prio,
            optional=False,
        )
    else:
        review_agents = default_agents

    return default_agents, review_agents


def main() -> None:
    """Точка входа CLI pitstop."""
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None:
        parser.print_help(sys.stderr)
        sys.exit(2)
    if args.command == "skill":
        if args.skill_command is None:
            parser.parse_args(["skill", "-h"])
            sys.exit(2)
        if args.skill_command == "show":
            print(get_bundled_skill_text(), end="")
            return
        if args.skill_command == "install":
            try:
                dest, changed = install_skill(force=args.force)
            except (ValueError, OSError) as err:
                sys.exit(f"\n❌ {err}")
            if changed:
                print(f"✅ Скилл установлен: {dest}")
            else:
                print(f"✅ Скилл уже актуален: {dest}")
            return
        if args.skill_command == "auto-update":
            enabled = args.state == "on"
            try:
                dest = set_skill_auto_update(enabled)
            except (ValueError, OSError) as err:
                sys.exit(f"\n❌ {err}")
            status_label = "включено" if enabled else "выключено"
            print(f"✅ Автообновление скилла {status_label}: {dest}")
            return
    sync_installed_skill()
    if args.command == "init":
        if args.is_global:
            try:
                cfg_path = init_user_config(force=args.force)
            except ConfigError as err:
                sys.exit(f"\n❌ {err}")
            preview = cfg_path.read_text(encoding="utf-8").strip()
            print(
                f"✅ Создан {cfg_path}\n\n{preview}\n\n"
                "Раскомментируй нужные параметры для личных настроек по умолчанию."
            )
            return

        repo_root = get_repo_root()
        try:
            cfg_path = init_config(repo_root, force=args.force)
        except ConfigError as err:
            sys.exit(f"\n❌ {err}")
        preview = cfg_path.read_text(encoding="utf-8").strip()
        print(
            f"✅ Создан {cfg_path}\n\n{preview}\n\n"
            "При необходимости отредактируй команды под свой проект."
        )
        global_path = get_user_config_path()
        if not global_path.exists() and not global_path.is_symlink():
            print(
                "\n💡 Личные настройки агентов можно создать командой: "
                "pitstop init --global"
            )
        return
    if args.command != "run":
        sys.exit(f"Неизвестная команда: {args.command}")

    caller_cwd = Path.cwd()
    repo_root = get_repo_root()
    os.chdir(repo_root)
    ensure_no_rebase_in_progress()
    base_branch = get_base_branch()
    branch = ensure_feature_branch(base_branch)

    try:
        user_config = load_user_config()
    except ConfigError as err:
        sys.exit(f"\n❌ {err}")

    if args.pr_lang or os.environ.get("PITSTOP_PR_LANG"):
        resolve_pr_lang(args.pr_lang)

    user_agents = (
        (user_config.agents.default, user_config.agents.review)
        if user_config is not None
        else ((), ())
    )
    max_fix = 0 if args.no_fix else max(0, args.max_fix)
    max_review_rounds = resolve_max_review_rounds(
        args.max_review_rounds, max_fix=max_fix, yes=args.yes
    )
    if args.yes and args.max_review_rounds is not None and args.max_review_rounds > 0:
        print(
            "\n⚠️ В режиме -y автоисправление review не запускается — "
            "--max-review-rounds проигнорирован."
        )
    cli_skip = parse_skip_stages(args.skip)

    try:
        pre_config = load_config(repo_root, required=False)
    except ConfigError as err:
        sys.exit(f"\n❌ {err}")

    pre_config_skip = pre_config.pipeline.skip if pre_config is not None else frozenset()
    pre_skip = cli_skip | pre_config_skip
    pre_active_stages = _compute_active_stages(
        args.start_from, pre_skip, local=args.local, pr_preview=args.pr_preview
    )

    report = PipelineReport(
        base_branch=base_branch,
        head_branch=branch,
        started_from=args.start_from,
    )

    if "rebase" in pre_active_stages and (
        args.agent or args.review_agent or "review" in pre_active_stages
    ):
        pre_commands = pre_config.commands if pre_config is not None else None
        _resolve_run_agents(
            args,
            pre_active_stages,
            max_fix,
            pre_commands,
            user_agents,
            max_review_rounds=max_review_rounds,
        )

    ran_rebase = False
    if "rebase" in pre_active_stages:
        print("\n=== Стадия: rebase ===")
        try:
            _run_rebase_stage(base_branch, report)
        except subprocess.CalledProcessError as err:
            sys.exit(
                f"\n❌ Стадия 'rebase' упала (код {err.returncode}). "
                "Продолжить после правки: pitstop run --from rebase"
            )
        ran_rebase = True

    try:
        config = (
            load_config(repo_root, required=False) if ran_rebase else pre_config
        )
    except ConfigError as err:
        sys.exit(f"\n❌ {err}")

    config_skip = config.pipeline.skip if config is not None else frozenset()
    skip_stages = cli_skip | config_skip
    active_stages = _compute_active_stages(
        args.start_from, skip_stages, local=args.local, pr_preview=args.pr_preview
    )

    needs_config = (
        ("lint" in active_stages)
        or ("test" in active_stages)
        or (
            "review" in active_stages
            and max_review_rounds > 0
            and ("lint" not in skip_stages or "test" not in skip_stages)
        )
    )
    if config is None and needs_config:
        try:
            config = load_config(repo_root, required=True)
        except ConfigError as err:
            sys.exit(f"\n❌ {err}")

    commands = config.commands if config is not None else None
    pr_lang = resolve_pr_lang(
        args.pr_lang,
        repo_lang=config.pr.lang if config is not None else None,
        user_lang=user_config.pr.lang if user_config is not None else None,
    )
    pr_draft = resolve_pr_draft(
        draft=args.draft,
        ready=args.ready,
        yes=args.yes,
        repo_draft=config.pr.draft if config is not None else None,
        user_draft=user_config.pr.draft if user_config is not None else None,
    )

    default_agents, review_agents = _resolve_run_agents(
        args,
        active_stages,
        max_fix,
        commands,
        user_agents,
        max_review_rounds=max_review_rounds,
    )
    review_context: tuple[ReviewContextFile, ...] = ()
    review_notes: tuple[str, ...] = ()
    if "review" in active_stages:
        try:
            review_context = load_review_context_files(
                args.context,
                config_paths=config.review.context if config is not None else (),
                repo_root=repo_root,
                cli_base_dir=caller_cwd,
            )
        except ReviewContextError as err:
            sys.exit(f"\n❌ {err}")
        review_notes = tuple(note.strip() for note in args.note if note.strip())

    auto_commit_enabled = should_auto_commit(
        yes=args.yes,
        no_auto_commit=args.no_auto_commit,
        max_fix=max_fix,
        active_stages=active_stages,
    )
    if auto_commit_enabled and has_uncommitted_changes():
        sys.exit(
            "\n⚠️ Рабочее дерево содержит незакоммиченные изменения до запуска pitstop.\n"
            "В режиме -y с автокоммитом дерево должно быть чистым перед стартом, "
            "чтобы не закоммитить лишние файлы.\n"
            "Закоммить или спрячь правки ('git stash'), либо передай --no-auto-commit."
        )

    lint_autofix_changed = False

    def _can_auto_commit() -> bool:
        return auto_commit_enabled and (
            lint_autofix_changed
            or any(stage.fix_attempts > 0 for stage in report.stages)
        )

    started = False
    for name, fn in build_stages(
        max_fix,
        base_branch,
        _collapse_agents(default_agents),
        report,
        pr_lang=pr_lang,
        pr_preview=args.pr_preview,
        skip_stages=skip_stages,
        commands=commands,
        review_agent=_collapse_agents(review_agents),
        yes=args.yes,
        pr_draft=pr_draft,
        max_review_rounds=max_review_rounds,
        auto_commit=_can_auto_commit,
        review_context=review_context,
        review_notes=review_notes,
    ):
        if name == args.start_from:
            started = True
        if name == "rebase" and ran_rebase:
            continue
        if not started:
            if name in PRE_PR_STAGES:
                report.record(
                    StageRecord(
                        name=name,
                        status="not_run",
                        summary=f"started from {args.start_from}",
                    )
                )
            continue
        if name in cli_skip:
            print(f"\n⏭ Пропуск стадии {name} (--skip)")
            if name in PRE_PR_STAGES:
                report.record(
                    StageRecord(
                        name=name,
                        status="skipped",
                        summary="skipped via --skip",
                    )
                )
            continue
        if name in config_skip:
            print(f"\n⏭ Пропуск стадии {name} (отключена в {CONFIG_FILENAME})")
            if name in PRE_PR_STAGES:
                report.record(
                    StageRecord(
                        name=name,
                        status="skipped",
                        summary=f"disabled in {CONFIG_FILENAME}",
                    )
                )
            continue
        if name == "push" and (args.local or args.pr_preview):
            reason = "--pr-preview" if args.pr_preview else "--local"
            print(f"\n⏭ Пропуск стадии {name} ({reason})")
            continue
        if name == "pr" and args.local and not args.pr_preview:
            print(f"\n⏭ Пропуск стадии {name} (--local)")
            continue
        print(f"\n=== Стадия: {name} ===")
        fp_before = (
            _get_worktree_fingerprint()
            if name == "lint" and auto_commit_enabled
            else None
        )
        try:
            fn()
        except subprocess.CalledProcessError as err:
            sys.exit(
                f"\n❌ Стадия '{name}' упала (код {err.returncode}). "
                f"Продолжить после правки: pitstop run --from {name}"
            )
        if name == "lint" and auto_commit_enabled:
            fp_after = _get_worktree_fingerprint()
            if fp_before is not None and fp_after is not None and fp_after != fp_before:
                lint_autofix_changed = True

    if any(stage.status == "needs_review" for stage in report.stages):
        print("\n⚠️ Пайплайн завершён, но AI-ревью требует ручной проверки замечаний.")
    else:
        print("\n✅ Все стадии пройдены.")
    if (args.local or args.pr_preview) and has_uncommitted_changes():
        print("\n💡 Есть незакоммиченные автоправки — проверь их через 'git diff' и закоммить.")


if __name__ == "__main__":
    main()
