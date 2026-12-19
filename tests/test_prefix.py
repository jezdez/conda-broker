"""Exercise prefix selection with two Python installations and one service name."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from conda_broker import Broker
from conda_broker.paths import ServicePaths


def test_prefix_keeps_shared_directories_private(tmp_path):
    shared = ServicePaths(tmp_path / "run" / "broker", tmp_path / "log" / "broker")

    Broker.current(shared, prefix=tmp_path / "env").paths.ensure()

    Broker.current(shared).paths.ensure()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
def test_prefix_client_never_fails_on_construction(tmp_path):
    shared = ServicePaths(tmp_path / "run", tmp_path / "log")
    for path in (shared.runtime_dir, shared.log_dir):
        path.mkdir(mode=0o755)
        path.chmod(0o755)

    broker = Broker.current(shared, prefix=tmp_path / "env")

    assert broker.running() is False


def test_prefix_inside_prefix_broker_selects_same_paths(tmp_path, monkeypatch):
    shared = ServicePaths(tmp_path / "run", tmp_path / "log")
    broker = Broker.current(shared, prefix=tmp_path / "env")
    # A prefix broker hands its keyed directories to the services it starts.
    monkeypatch.setenv("CONDA_BROKER_RUNTIME_DIR", str(broker.paths.runtime_dir))
    monkeypatch.setenv("CONDA_BROKER_LOG_DIR", str(broker.paths.log_dir))

    assert Broker.current(prefix=tmp_path / "env").paths == broker.paths


def test_select_installation(tmp_path, service_paths, monkeypatch):
    monkeypatch.setenv("CONDA_BROKER_RUNTIME_DIR", str(service_paths.runtime_dir))
    monkeypatch.setenv("CONDA_BROKER_LOG_DIR", str(service_paths.log_dir))
    brokers = []
    for name in ("first", "second"):
        prefix = tmp_path / name
        venv.create(prefix, system_site_packages=True, with_pip=False)
        python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        site = Path(
            subprocess.check_output(
                [
                    python,
                    "-I",
                    "-c",
                    "import sysconfig; print(sysconfig.get_path('purelib'))",
                ],
                text=True,
            ).strip()
        )
        # Make the checkout visible even when the test runner uses an editable install.
        (site / "checkout.pth").write_text(
            str(Path(__file__).resolve().parents[1]) + "\n"
        )
        metadata = site / "example-1.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Name: example\nVersion: 1\n")
        (metadata / "entry_points.txt").write_text(
            "[conda_broker]\nexample = example_provider\n"
        )
        (site / "example_provider.py").write_text(f"""
import sys
from conda_broker.hookspec import hookimpl
from conda_broker.models import CondaService, ProcessSpec

@hookimpl
def conda_broker_services():
    yield CondaService("example", "Example", {name!r}, process=ProcessSpec((
        sys.executable, "-c", "import time; time.sleep(60)"
    )))
""")
        broker = Broker.current(prefix=prefix)
        assert not broker.running()
        assert broker.status("example").services[0].source == name
        assert not broker.running()
        assert not broker.paths.server_file.exists()
        brokers.append(broker)

    first, second = brokers
    assert first.paths.runtime_dir != second.paths.runtime_dir
    assert first.paths.log_dir != second.paths.log_dir
    assert Broker.current().paths == service_paths
    offline = subprocess.run(
        [
            sys.executable,
            "-m",
            "conda_broker",
            "status",
            "example",
            "--json",
            "--prefix",
            str(tmp_path / "second"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert json.loads(offline.stdout)["services"][0]["source"] == "second"
    assert not second.running()
    first.set_enabled("example", True)
    assert "example" not in second.list_services()["enabled"]
    try:
        first.start(timeout_s=15)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "conda_broker",
                "--prefix",
                str(tmp_path / "second"),
                "start",
                "example",
                "--timeout",
                "15",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert json.loads(result.stdout)["services"][0]["source"] == "second"
        for broker, name in zip(brokers, ("first", "second"), strict=True):
            info = next(
                s for s in broker.list_services()["services"] if s["name"] == "example"
            )
            assert info["source"] == name
            assert Path(info["process"]["argv"][0]).is_relative_to(tmp_path / name)
            assert broker.status("example").services[0].running
        second.stop()
        assert first.running()
        assert not second.running()
    finally:
        for broker in brokers:
            if broker.running():
                broker.stop()
