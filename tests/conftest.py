from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_user_config_and_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Изолирует тесты от реальных конфигов, ~/.agents/skills и env-переменных."""
    from pitstop import cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(
        cli,
        "get_skill_install_path",
        lambda: tmp_path / "agents" / "skills" / "pitstop" / "SKILL.md",
    )
    monkeypatch.delenv("PITSTOP_AGENT", raising=False)
    monkeypatch.delenv("PITSTOP_REVIEW_AGENT", raising=False)
    monkeypatch.delenv("PITSTOP_PR_LANG", raising=False)
