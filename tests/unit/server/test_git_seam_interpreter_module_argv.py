"""The git-seam guard reads ``[sys.executable, "-m", "<module>", ...]``.

The server's own interpreter running a literal module is never git, so such a
spawn is classified (not git) instead of reported as unknowable. Every other
interpreter shape -- ``-c`` code, a script path, a module chosen at runtime, an
interpreter other than ``sys.executable`` -- can run anything and stays
reported.
"""

from __future__ import annotations

import pytest

from tests.unit.server.test_git_seam_no_raw_subprocess import _scan_source

_REL = "server/services/synthetic.py"


def test_the_interpreter_running_a_literal_module_is_readable() -> None:
    src = (
        "import subprocess\n"
        "import sys\n"
        "def f(query, language):\n"
        '    cmd = [sys.executable, "-m", "code_indexer.cli", "query", query]\n'
        "    if language:\n"
        '        cmd.extend(["--language", language])\n'
        "    subprocess.run(cmd)\n"
        '    subprocess.run([sys.executable, "-m", "code_indexer.server.main"])\n'
    )
    violations, unknown = _scan_source(_REL, src)
    assert (violations, unknown) == ([], [])


@pytest.mark.parametrize(
    "argv",
    [
        '[sys.executable, "-c", code]',
        '[sys.executable, "-c", "import os"]',
        "[sys.executable, script]",
        '[sys.executable, "-m", module]',
        '[other.executable, "-m", "code_indexer.cli"]',
        "[sys.executable]",
    ],
)
def test_every_other_interpreter_shape_stays_unknowable(argv: str) -> None:
    src = (
        "import subprocess\n"
        "import sys\n"
        "def f(code, script, module, other):\n"
        f"    subprocess.run({argv})\n"
    )
    _, unknown = _scan_source(_REL, src)
    assert any("<dynamic-program>" in u for u in unknown), unknown
