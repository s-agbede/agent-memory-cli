"""The optional voice entry point fails with useful installation guidance."""

import subprocess
import sys
from pathlib import Path


def test_help_works_without_credentials(tmp_path: Path) -> None:
    import pytest

    pytest.importorskip("livekit.agents")
    result = subprocess.run(
        [sys.executable, "-m", "trip_agent.voice_cli", "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )
    assert result.returncode == 0, result.stderr
    assert "console" in result.stdout
    assert "dev" in result.stdout
    assert "start" in result.stdout
    assert "download-files" in result.stdout


def test_missing_extra_reports_install_command(tmp_path: Path) -> None:
    # Block only the optional package so this also runs in CI with LiveKit installed.
    script = """
import importlib.abc
import sys
class BlockLiveKit(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'livekit':
            raise ModuleNotFoundError('No module named livekit', name='livekit')
sys.meta_path.insert(0, BlockLiveKit())
from trip_agent.voice_cli import main
main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )
    assert result.returncode == 1
    assert "uv sync --extra livekit" in result.stderr
    assert "Traceback" not in result.stderr
