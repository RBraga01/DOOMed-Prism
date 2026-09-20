"""Self-defending guard for the "pewpew.voice imports no Qt" constraint
(plan Global Constraints, spec R16). Previously enforced only by convention
and manual grep (see the final whole-branch review's M6) -- this makes it a
test, the same way tests/test_publication_safety.py defends the publication
rules.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_VOICE_PACKAGE_DIR = Path(__file__).resolve().parent.parent / "src" / "pewpew" / "voice"
_QT_IMPORT_PATTERN = re.compile(r"^\s*(?:import|from)\s+(?:PySide6|Qt\w*)\b", re.MULTILINE)


def test_no_pewpew_voice_source_file_imports_qt() -> None:
    voice_source_files = sorted(_VOICE_PACKAGE_DIR.glob("*.py"))
    assert voice_source_files, "expected to find pewpew.voice source files"
    offenders = [
        path.name
        for path in voice_source_files
        if _QT_IMPORT_PATTERN.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"Qt import found in pewpew.voice: {offenders}"


def test_importing_voice_host_session_does_not_pull_in_qt() -> None:
    # Run in a fresh subprocess -- in-process, PySide6 is typically already
    # in sys.modules by the time this test runs (other test files import
    # it), which would make an in-process sys.modules check vacuous.
    probe = (
        "import sys\n"
        "import pewpew.voice.host_session\n"
        "import pewpew.voice.worker\n"
        "import pewpew.voice.fire_source\n"
        "import pewpew.voice.audio\n"
        "import pewpew.voice.raven_backend\n"
        "import pewpew.voice.grammar\n"
        "import pewpew.voice.asr\n"
        "qt = [n for n in sys.modules if n == 'PySide6' or n.startswith('PySide6.')]\n"
        "assert qt == [], f'Qt pulled in: {qt}'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
