"""A throwaway HOME and global git config for a test (Bug #2028).

``DeploymentExecutor.execute()`` runs the real ``git config --global``
safe.directory self-heal, so any test reaching it unpatched would rewrite the
developer's ``~/.gitconfig``.  The auto-update test directories bind both
``HOME`` and ``GIT_CONFIG_GLOBAL`` to a fresh directory per test through an
autouse fixture built on this helper.  The config carries a synthetic
identity, so tests that commit keep working without reading the real one.
"""

from __future__ import annotations

from pathlib import Path

import pytest

SYNTHETIC_IDENTITY = "[user]\n  name = Test User\n  email = test@example.invalid\n"


def bind_scratch_git_home(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``HOME`` at *directory* and ``GIT_CONFIG_GLOBAL`` at a fresh
    config inside it (both restored by *monkeypatch*); returns the config."""
    config = directory / ".gitconfig"
    config.write_text(SYNTHETIC_IDENTITY)
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    return config
