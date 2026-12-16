import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

LINT_CHECK_CMD = "ruff check ."
LINT_FIX_CMD = "ruff check --fix ."
TEST_CMD = "pytest"
STAGE_NAMES = ("rebase", "lint", "test", "review", "push", "pr")
PROTECTED_BRANCHES = ("main", "master")
AGENT_NAMES = ("agy", "codex")
MAX_CONTEXT_CHARS = 100_000
AGENT_TIMEOUT_SECONDS = 330
AGY_PRINT_TIMEOUT = "5m"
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
                for key in ("response", "text"):
                    val = result.get(key)
                    if isinstance(val, str) and val:
                        fallback = val
                        break
    return "".join(chunks) or fallback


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


def _run_agy(prompt: str, *, allow_edits: bool = False, capture: bool = False) -> str:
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


def _run_codex(prompt: str, *, allow_edits: bool = False, capture: bool = False) -> str:
    """Запускает codex exec, передавая промпт обычным текстом через stdin ('-')."""
    cmd = (
        ["codex", "exec", "--full-auto", "-"]
        if allow_edits
        else ["codex", "exec", "-s", "read-only", "-"]
    )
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


def run_agent(
    prompt: str,
    *,
    agent: str = "agy",
    allow_edits: bool = False,
    capture: bool = False,
) -> str:
    """Запускает выбранный AI-агент, передавая промпт через stdin."""
    try:
        if agent == "agy":
            return _run_agy(prompt, allow_edits=allow_edits, capture=capture)
        if agent == "codex":
            return _run_codex(prompt, allow_edits=allow_edits, capture=capture)
    except subprocess.TimeoutExpired:
        sys.exit(
            f"\n❌ Агент '{agent}' не ответил за {AGENT_TIMEOUT_SECONDS} сек (таймаут)."
        )
    raise ValueError(f"Unsupported agent: {agent}")


def run_with_fix(cmd: str, max_attempts: int = 2, agent: str = "agy") -> None:
    """Запускает команду и при ошибке просит AI-агента исправить код, затем повторяет."""
    returncode, output = run_capture(cmd)

    for attempt in range(1, max_attempts + 1):
        if returncode == 0:
            return
        print(f"\n🔧 Попытка автоисправления {attempt}/{max_attempts} через {agent}...")
        truncated = truncate_text(output, keep_tail=True)
        fix_prompt = (
            f"Команда `{cmd}` завершилась с ошибкой:\n\n"
            f"```\n{truncated}\n```\n\n"
            "Внеси минимальные правки в файлы проекта, чтобы исправить эту ошибку. "
            "Не запускай shell-команды самостоятельно — pitstop перезапустит проверку сразу после твоих правок."
        )
        run_agent(fix_prompt, agent=agent, allow_edits=True)
        returncode, output = run_capture(cmd)

    if returncode != 0:
        if max_attempts == 0:
            raise subprocess.CalledProcessError(returncode, cmd)
        sys.exit(
            f"\n❌ Команда '{cmd}' не прошла после {max_attempts} попыток автоисправления."
        )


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


def ai_review(
    max_fix_attempts: int = 2,
    base_branch: str = "main",
    agent: str = "agy",
) -> None:
    """Проводит AI-ревью diff и при выборе 'f' исправляет замечания с повторной проверкой."""
    review_prompt = (
        "Сделай краткое код-ревью этого diff. Укажи только реальные баги и риски."
    )

    while True:
        diff = get_diff(base_branch)
        if not diff.strip():
            print(f"Нет изменений относительно origin/{base_branch}.")
            return

        truncated_diff = truncate_text(diff)
        print(f"\n🤖 Запускаю AI-ревью через {agent}...")
        review = run_agent(
            f"{review_prompt}\n\n```diff\n{truncated_diff}\n```",
            agent=agent,
            capture=True,
        )
        if not review.strip():
            sys.exit(
                f"\n❌ Агент '{agent}' вернул пустой ответ "
                "(возможно, изменился формат вывода или произошёл сбой)."
            )
        print(review)

        prompt_text = (
            f"\nДальше? [y — продолжить / f — исправить через {agent} / N — стоп]: "
            if max_fix_attempts > 0
            else "\nДальше? [y — продолжить / N — стоп]: "
        )
        try:
            answer = input(prompt_text).strip().lower()
        except EOFError:
            sys.exit(
                "\nОстановлено на стадии review: нет интерактивного ввода. "
                "Запусти в обычном терминале."
            )
        except KeyboardInterrupt:
            sys.exit("\nОстановлено пользователем на стадии review.")

        if answer == "y":
            return

        if answer == "f" and max_fix_attempts > 0:
            fix_prompt = (
                "По результатам код-ревью ниже исправь только реальные баги и риски "
                "минимальными правками в файлах проекта. "
                "Не запускай shell-команды самостоятельно.\n\n"
                f"{review}"
            )
            run_agent(fix_prompt, agent=agent, allow_edits=True)
            run_with_fix(get_lint_cmd(max_fix_attempts), max_fix_attempts, agent)
            run_with_fix(TEST_CMD, max_fix_attempts, agent)
            continue

        sys.exit("Остановлено пользователем на стадии review.")


def push_branch(base_branch: str = "main") -> None:
    """Отправляет ветку в origin, требуя фича-ветку и чистое рабочее дерево."""
    ensure_feature_branch(base_branch)
    if has_uncommitted_changes():
        sys.exit(
            "\n⚠️ Есть незакоммиченные правки (возможно, после автофикса). "
            "Проверь 'git diff', закоммить их и продолжи: pitstop run --from push"
        )
    run(["git", "push", "--force-with-lease", "-u", "origin", "HEAD"])


def create_pr() -> None:
    """Создаёт PR через gh, либо пропускает стадию, если gh нет или PR уже открыт."""
    if not shutil.which("gh"):
        print(
            "\n⏭ Пропуск стадии pr: утилита 'gh' не найдена "
            "(открой PR по ссылке из вывода git push выше или установи gh)."
        )
        return

    view = subprocess.run(
        ["gh", "pr", "view", "--json", "url,state"],
        text=True,
        errors="replace",
        capture_output=True,
        check=False,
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

    run(["gh", "pr", "create", "--fill"])


def build_stages(
    max_fix_attempts: int,
    base_branch: str = "main",
    agent: str = "agy",
) -> list[tuple[str, Callable[[], None]]]:
    """Собирает список стадий пайплайна в порядке выполнения."""
    return [
        ("rebase", lambda: rebase_branch(base_branch)),
        ("lint", lambda: run_with_fix(get_lint_cmd(max_fix_attempts), max_fix_attempts, agent)),
        ("test", lambda: run_with_fix(TEST_CMD, max_fix_attempts, agent)),
        ("review", lambda: ai_review(max_fix_attempts, base_branch, agent)),
        ("push", lambda: push_branch(base_branch)),
        ("pr", create_pr),
    ]


def get_version() -> str:
    """Возвращает установленную версию пакета pitstop."""
    try:
        return version("pitstop")
    except PackageNotFoundError:
        return "0.0.0-dev"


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
        "--agent",
        choices=AGENT_NAMES,
        default=None,
        help="AI-агент: agy или codex (по умолчанию автоопределение)",
    )
    return parser


def main() -> None:
    """Точка входа CLI pitstop."""
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None:
        parser.print_help(sys.stderr)
        sys.exit(2)
    if args.command != "run":
        sys.exit(f"Неизвестная команда: {args.command}")

    os.chdir(get_repo_root())
    ensure_no_rebase_in_progress()
    base_branch = get_base_branch()
    ensure_feature_branch(base_branch)

    max_fix = 0 if args.no_fix else max(0, args.max_fix)
    agent = "agy" if args.start_from in ("push", "pr") else resolve_agent(args.agent)

    started = False
    for name, fn in build_stages(max_fix, base_branch, agent):
        if name == args.start_from:
            started = True
        if not started:
            continue
        if args.local and name in ("push", "pr"):
            print(f"\n⏭ Пропуск стадии {name} (--local)")
            continue
        print(f"\n=== Стадия: {name} ===")
        try:
            fn()
        except subprocess.CalledProcessError as err:
            sys.exit(
                f"\n❌ Стадия '{name}' упала (код {err.returncode}). "
                f"Продолжить после правки: pitstop run --from {name}"
            )

    print("\n✅ Все стадии пройдены.")
    if args.local and has_uncommitted_changes():
        print("\n💡 Есть незакоммиченные автоправки — проверь их через 'git diff' и закоммить.")


if __name__ == "__main__":
    main()
