---
name: pitstop
description: >-
  Run the local `pitstop` CLI pipeline (`rebase -> lint -> test -> review -> push -> pr`)
  to validate a feature branch, apply bounded AI fixes for lint/test failures, run AI diff
  review, and open a clean Pull Request (or Draft PR in `-y` mode).
---
# Pitstop — Local PR Pipeline Skill

Use `pitstop` whenever a branch is ready for validation, rebase, review, push, and PR creation.

## Preconditions

- Run inside a Git repository on a **feature branch** (never `main`, `master`, or detached HEAD).
- Ensure no rebase is currently in progress.
- Ensure `.pitstop.toml` exists in the repo root when `lint` or `test` stages (or interactive review autofix) will run; otherwise create it with `pitstop init` (or skip stages via `--skip`).
- Ensure the working tree is **clean** before running `pitstop run -y` with auto-commit enabled (default when `push` and at least one of `lint`/`test`/`review` are active and `max_fix > 0`).

## Common Commands

```bash
# Full non-interactive run (no input(), Draft PR by default, safe auto-commit)
pitstop run -y

# Local checks + review only (skip push and PR)
pitstop run -y --local

# Draft PR preview without pushing or calling GitHub
pitstop run --from pr --pr-preview

# Start from a specific stage or skip stages
pitstop run -y --from lint
pitstop run -y --skip rebase,review

# Control PR draft status and language explicitly
pitstop run -y --draft --pr-lang ru
pitstop run -y --ready

# Disable autofix or disable pre-push auto-commit
pitstop run -y --no-fix
pitstop run -y --no-auto-commit

# Override reviewer agent independently from fixer agent
pitstop run -y --review-agent codex

# Pass task context to AI review (repeatable; branch commits are included automatically)
pitstop run -y --context docs/plan.md --note "Intentional API break approved"
```

## Headless (`-y` / `--yes`) Contracts

Expect the following exact behavior when running non-interactively:

1. **No `input()` prompts:** `review` and `pr` never wait for terminal input.
2. **Draft PR by default:** precedence is `--draft` / `--ready` > `.pitstop.toml` `[pr] draft` > user config (`~/.config/pitstop/config.toml` or `$XDG_CONFIG_HOME/pitstop/config.toml`) > `-y` > `false`.
3. **Review status is honest:** in `-y` mode, `ai_review()` runs once, prints findings, does **not** auto-fix free-form review text, and records `status="needs_review"` (`needs review` / `требует проверки`). The final summary warns that manual review is required (exit code is still `0`).
4. **`--max-review-rounds` under `-y`:** currently ignored with a warning when `> 0` (applies only to interactive runs, where default is `--max-fix` and `0` disables review auto-fix).
5. **Safe auto-commit before `push`:**
   - Fails fast **before** running stages if the working tree is dirty when auto-commit is active.
   - Runs `git add -u` and commits `chore(pitstop): apply automated fixes` **only** after an actual autofix (a worktree fingerprint change during `lint` or `fix_attempts > 0`).
   - Fails closed and exits non-zero if any new non-ignored untracked or newly staged (`A`) file exists, if nothing gets staged while the tree is dirty, or if changes remain after commit (e.g., from a pre-commit hook).
6. **Non-interactive git and `gh`:**
   - `gh pr view` and `gh pr create` run with `stdin=DEVNULL` and `GH_PROMPT_DISABLED=1` (and `gh pr view` skips creating duplicate PRs when one is already `OPEN`).
   - Auto-commit git commands and `git push` run with `stdin=DEVNULL`, `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, and a 120s timeout without overriding `GIT_SSH_COMMAND`.

## Failure Recovery

- **Rebase conflict:** resolve conflicts, run `git add <resolved-files> && git rebase --continue` (or `git rebase --abort`), then resume with `pitstop run --from lint`.
- **Dirty tree at `-y` start:** inspect with `git status`, commit or stash intentional changes (or pass `--no-auto-commit`), then rerun.
- **New untracked or staged files before `push`:** inspect `git status`, commit or remove/gitignore the listed files manually, then resume with `pitstop run --from push`.
- **Missing `.pitstop.toml`:** run `pitstop init`, configure `[commands]`, or skip check stages with `--skip lint,test`.
- **Tool launch failure (exit 126/127 or `error: Failed to spawn:`):** `pitstop` fails fast without invoking AI autofix; fix the command in `.pitstop.toml` or install the missing tool.
- **Unchanged worktree during autofix:** `run_with_fix()` exits immediately and interactive `ai_review()` skips redundant lint/test/review re-runs when `_get_worktree_fingerprint()` shows no edits.

## Configuration Reference

- **Repo config (`.pitstop.toml`):** `[commands]` (`lint`, `lint_fix`, `test`), `[pr]` (`lang`, `draft`), `[pipeline]` (`skip`), `[review]` (`context`).
- **User config (`~/.config/pitstop/config.toml`):** `[agents]` (`default`, `review`), `[pr]` (`lang`, `draft`).
- **Environment variables:** `PITSTOP_AGENT`, `PITSTOP_REVIEW_AGENT`, `PITSTOP_PR_LANG`, `XDG_CONFIG_HOME`.
- **Init command:** `pitstop init [--force] [--global]`.
- **Skill command:** `pitstop skill install [--force]` / `pitstop skill auto-update on|off` / `pitstop skill show`.
