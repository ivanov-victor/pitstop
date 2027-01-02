# pitstop

Local zero-dependency CLI pipeline for feature branches: `rebase → lint → test → review → push → pr`.
Rebases your branch, runs checks with bounded AI fixes, runs AI diff review, and opens a clean Pull Request.

**Requirements:** Python `>= 3.12`, `git`, `uv`, `agy` or `codex` in `PATH` (for AI stages), and `gh` (for PR creation).

## Install

```bash
uv tool install git+https://github.com/ivanov-victor/pitstop.git
```

## Quick Start

```bash
pitstop init      # create .pitstop.toml in the repo root
pitstop run       # interactive pipeline
pitstop run -y    # non-interactive mode (no prompts, Draft PR by default)
```

## Configuration (`.pitstop.toml`)

```toml
[commands]
lint = "uv run ruff check ."
lint_fix = "uv run ruff check --fix ."
test = "uv run pytest"

[pr]
lang = "en"    # "en" or "ru"
draft = true

[pipeline]
skip = ["rebase", "review"]

[review]
context = ["docs/plan.md"]
```

## Common Flags (`pitstop run`)

| Flag | Description |
| --- | --- |
| `-y`, `--yes` | Non-interactive run: skips `input()`, disables `gh`/git prompts, auto-commits tracked autofixes from a clean start, creates a Draft PR by default |
| `--draft` / `--ready` | Force Draft or ready-for-review PR |
| `--from <stage>` | Start from `rebase`, `lint`, `test`, `review`, `push`, or `pr` |
| `--skip <stage>` | Skip stage(s) (repeatable or comma-separated) |
| `--local` | Run checks and review without pushing or creating a PR |
| `--pr-preview` | Print the generated PR draft without pushing or opening it |
| `--no-fix` | Disable AI auto-fixing |
| `--agent` / `--review-agent` | Choose `agy` or `codex` (globally or just for `review`) |
| `--context <file>` / `--note <text>` | Pass task context files or short notes to AI review (repeatable; branch commits are included automatically) |
| `--pr-lang <en\|ru>` | Set PR description language |

Run `pitstop run --help` for the full flag list.

## Agent Skill

Install the bundled [SKILL.md](src/pitstop/SKILL.md) once (auto-updates when `pitstop` is upgraded unless you edit it manually):

```bash
pitstop skill install
```
