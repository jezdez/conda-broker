"""Tests for demo sources and tracked render assets."""

from __future__ import annotations

import subprocess
import sys


def test_demo_assets_and_fixture_are_valid() -> None:
    result = subprocess.run(
        [sys.executable, "demos/check.py"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "validated 6 demo tapes" in result.stdout


def test_recorder_owns_and_cleans_each_workspace(monkeypatch, tmp_path):
    import runpy
    import tempfile
    from pathlib import Path

    import pytest

    record = runpy.run_path("demos/record.py")["main"]
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    runs = []
    stopped = []

    def run(command, *, env, **kwargs):
        root = Path(env["CONDA_BROKER_RUNTIME_DIR"]).parent
        assert root.parent == tmp_path
        assert root.is_dir()
        assert Path(env["CONDA_BROKER_LOG_DIR"]).parent == root
        if command[0] == "vhs":
            runs.append(root)
            if len(runs) == 2:
                raise subprocess.CalledProcessError(1, command)
        else:
            assert command[-1] == "stop"
            stopped.append(root)

    monkeypatch.setattr(subprocess, "run", run)
    assert record("quickstart") == 0
    with pytest.raises(subprocess.CalledProcessError):
        record("quickstart")
    assert len(set(runs)) == 2
    assert stopped == runs
    assert not any(root.exists() for root in runs)
