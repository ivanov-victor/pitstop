import argparse
import subprocess
import sys
from collections.abc import Callable

LINT_CMD = "ruff check --fix ."
TEST_CMD = "pytest"
STAGE_NAMES = ("rebase", "lint", "test", "review", "push", "pr")
PROTECTED_BRANCHES = ("main", "master")


def run(cmd: str) -> None:
    """Выполняет shell-команду и останавливается при ошибке."""
    print(f"\n▶ {cmd}")
    subprocess.run(cmd, shell=True, check=True)


def run_capture(cmd: str) -> tuple[int, str]:
    """Запускает shell-команду, печатает вывод и возвращает (код_возврата, вывод)."""
    print(f"\n▶ {cmd}")
    result = subprocess.run(cmd, shell=True, text=True, capture_output=True, check=False)
    output = (result.stdout + result.stderr).strip()
    if output:
        print(output)
    return result.returncode, output


def run_agy(prompt: str, *, allow_edits: bool = False, capture: bool = False) -> str:
    """Запускает agy в неинтерактивном режиме (-p), передавая промпт аргументом -p."""
    cmd = ["agy", "--disable-slash-commands"]
    if allow_edits:
        cmd.extend(["--mode", "accept-edits"])
    cmd.extend(["-p", prompt])

    if capture:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, text=True, capture_output=True, check=False
        )
        if res.returncode != 0:
            if res.stdout:
                print(res.stdout, end="")
            if res.stderr:
                print(res.stderr, end="", file=sys.stderr)
            raise subprocess.CalledProcessError(res.returncode, cmd)
        return res.stdout

    subprocess.run(cmd, stdin=subprocess.DEVNULL, text=True, check=True)
    return ""


def run_with_fix(cmd: str, max_attempts: int = 2) -> None:
    """Запускает команду и при ошибке просит agy исправить код, затем повторяет."""
    returncode, output = run_capture(cmd)

    for attempt in range(1, max_attempts + 1):
        if returncode == 0:
            return
        print(f"\n🔧 Попытка автоисправления {attempt}/{max_attempts} через agy...")
        fix_prompt = (
            f"Команда `{cmd}` завершилась с ошибкой:\n\n"
            f"```\n{output}\n```\n\n"
            "Внеси минимальные правки в файлы проекта, чтобы исправить эту ошибку. "
            "Не запускай shell-команды самостоятельно — pitstop перезапустит проверку сразу после твоих правок."
        )
        run_agy(fix_prompt, allow_edits=True)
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


def get_diff(base_branch: str = "main") -> str:
    """Возвращает diff относительно точки ответвления от origin/<base_branch> (включая рабочие правки)."""
    base = subprocess.check_output(
        ["git", "merge-base", f"origin/{base_branch}", "HEAD"], text=True
    ).strip()
    return subprocess.check_output(["git", "diff", base], text=True)


def ai_review(max_fix_attempts: int = 2, base_branch: str = "main") -> None:
    """Проводит AI-ревью diff и при выборе 'f' исправляет замечания с повторной проверкой."""
    review_prompt = (
        "Сделай краткое код-ревью этого diff. Укажи только реальные баги и риски."
    )

    while True:
        diff = get_diff(base_branch)
        if not diff.strip():
            print(f"Нет изменений относительно origin/{base_branch}.")
            return

        print("\n🤖 Запускаю AI-ревью через agy...")
        review = run_agy(f"{review_prompt}\n\n```diff\n{diff}\n```", capture=True)
        if review:
            print(review)

        answer = input(
            "\nДальше? [y — продолжить / f — исправить через agy / N — стоп]: "
        ).strip().lower()

        if answer == "y":
            return

        if answer == "f":
            fix_prompt = (
                "По результатам код-ревью ниже исправь только реальные баги и риски "
                "минимальными правками в файлах проекта. "
                "Не запускай shell-команды самостоятельно.\n\n"
                f"{review}"
            )
            run_agy(fix_prompt, allow_edits=True)
            run_with_fix(LINT_CMD, max_fix_attempts)
            run_with_fix(TEST_CMD, max_fix_attempts)
            continue

        sys.exit("Остановлено пользователем на стадии review.")


def push_branch(base_branch: str = "main") -> None:
    """Отправляет ветку в origin, требуя фича-ветку и чистое рабочее дерево."""
    ensure_feature_branch(base_branch)
    if has_uncommitted_changes():
        sys.exit(
            "\n⚠️ Есть незакоммиченные правки (возможно, после автофикса). "
            "Проверь 'git diff', закоммить их и продолжи: uv run pitstop --from push"
        )
    run("git push --force-with-lease -u origin HEAD")


def build_stages(
    max_fix_attempts: int, base_branch: str = "main"
) -> list[tuple[str, Callable[[], None]]]:
    """Собирает список стадий пайплайна в порядке выполнения."""
    return [
        ("rebase", lambda: run(f"git fetch origin {base_branch} && git rebase origin/{base_branch}")),
        ("lint", lambda: run_with_fix(LINT_CMD, max_fix_attempts)),
        ("test", lambda: run_with_fix(TEST_CMD, max_fix_attempts)),
        ("review", lambda: ai_review(max_fix_attempts, base_branch)),
        ("push", lambda: push_branch(base_branch)),
        ("pr", lambda: run("gh pr create --fill")),
    ]


def main() -> None:
    """Точка входа CLI pitstop."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--from",
        dest="start_from",
        default=STAGE_NAMES[0],
        choices=STAGE_NAMES,
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Пропустить push и создание PR",
    )
    parser.add_argument(
        "--no-fix",
        action="store_true",
        help="Отключить AI-автоисправление при ошибках",
    )
    parser.add_argument(
        "--max-fix",
        type=int,
        default=2,
        help="Максимум попыток автоисправления на стадию (по умолчанию 2)",
    )
    args = parser.parse_args()

    base_branch = get_base_branch()
    ensure_feature_branch(base_branch)

    max_fix = 0 if args.no_fix else max(0, args.max_fix)

    started = False
    for name, fn in build_stages(max_fix, base_branch):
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
                f"Продолжить после правки: uv run pitstop --from {name}"
            )

    print("\n✅ Все стадии пройдены.")
    if args.local and has_uncommitted_changes():
        print("\n💡 Есть незакоммиченные автоправки — проверь их через 'git diff' и закоммить.")


if __name__ == "__main__":
    main()
