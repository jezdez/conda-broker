"""Provider authentication through a real broker and loopback HTTP server."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from conda_broker import Broker
from conda_broker.ipc import ServerInfo
from conda_broker.logs import LogManager
from conda_broker.models import CondaService, EndpointSpec, ProcessSpec

PROVIDER = """
import sys
from conda_broker.hookspec import hookimpl
from conda_broker.models import CondaService, EndpointSpec, HealthCheck, ProcessSpec

@hookimpl
def conda_broker_services():
    for name in ("private", "other", "public"):
        yield CondaService(
            name, "Local API", "test",
            process=ProcessSpec((sys.executable, "-m", "private_server")),
            authenticated=name != "public",
            endpoints=(EndpointSpec(protocol="http", port_env="PORT"),),
            health_check=HealthCheck(type="http", endpoint="default", interval_s=0.1),
        )
"""

SERVER = """
import os
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer

token = os.environ.get("CONDA_BROKER_SERVICE_TOKEN")
if token:
    print("credential", token, flush=True)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        value = self.headers.get("Authorization", "")
        allowed = not token or secrets.compare_digest(value, "Bearer " + token)
        self.send_response(200 if allowed else 401)
        self.end_headers()

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
"""


def test_authenticated_endpoint_must_be_local():
    with pytest.raises(ValueError, match="loopback"):
        CondaService(
            "example",
            "Example",
            "tests",
            process=ProcessSpec(("example",)),
            authenticated=True,
            endpoints=(EndpointSpec(host="0.0.0.0"),),
        )


def test_private_endpoint_rotates_credentials(tmp_path, service_paths, monkeypatch):
    metadata = tmp_path / "private_test-1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: private-test\nVersion: 1\n")
    (metadata / "entry_points.txt").write_text(
        "[conda_broker]\ntest = private_provider\n"
    )
    (tmp_path / "private_provider.py").write_text(PROVIDER)
    (tmp_path / "private_server.py").write_text(SERVER)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("CONDA_BROKER_SERVICE_TOKEN", "inherited")
    broker = Broker.current(service_paths)
    private = broker.service("private")
    assert private.token() is None
    assert not broker.running()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(token):
        endpoint = private.endpoint(ready=True)
        assert endpoint and endpoint.url
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            req = urllib.request.Request(endpoint.url, headers=headers)
            with opener.open(req, timeout=3) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    with broker.started(timeout_s=15, stop_timeout_s=15):
        broker.start_services(["private", "other", "public"])
        for name in ("private", "other", "public"):
            assert broker.wait(name, timeout_s=10).services[0].ready
        token = private.token()
        assert token and token != ServerInfo.read(service_paths.server_file).token
        assert broker.service("public").token() is None
        assert request(None) == 401
        other = broker.service("other").token()
        assert other and other != token
        assert request(other) == 401
        assert request(token) == 200
        broker.emit_event("example", message=token, data={"nested": [token]})
        assert token not in json.dumps(broker.list_services())
        assert token not in json.dumps(broker.status().to_dict())
        private.restart()
        assert private.wait(timeout_s=10).services[0].ready
        replacement = private.token()
        assert replacement and replacement != token
        assert request(token) == 401
        assert request(replacement) == 200
        private.stop()
        assert private.token() is None
        assert token not in json.dumps(broker.events())
    assert token not in broker.emit_event("offline", message=token).message
    for directory in (service_paths.runtime_dir, service_paths.log_dir):
        for path in directory.iterdir():
            if path.is_file():
                content = path.read_bytes()
                assert not any(t.encode() in content for t in (token, replacement))


def test_redact_credentials_split_across_reads(service_paths):
    logs = LogManager(service_paths)
    secret = "cbsvc_" + "z" * 43
    data = b"x" * (64 * 1024 - 15) + secret.encode() + b" ok\n"
    logs.capture("example", io.BytesIO(data), token=secret)
    assert logs.path_for("example").read_bytes().endswith(b"[redacted] ok\n")
