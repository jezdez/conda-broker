# Provider API

Provider plugins implement `conda_broker_services()` and return
`CondaService` objects. `ServiceRegistry` is a pluggy manager and the
validated service catalog.

## Hookspec

```{eval-rst}
.. automodule:: conda_broker.hookspec
   :members:
```

## Models

```{eval-rst}
.. automodule:: conda_broker.models
   :members:
```

### Health checks

`HealthCheck` supports four `type` values:

- `process`: child process is still alive.
- `tcp`: broker can open a TCP connection to `host` and `port`.
- `http`: broker can fetch `url`; status codes from 200 through 399 are
  healthy.
- `exec`: command exits with status code zero before `timeout_s`.

Each check runs every `interval_s` seconds while the service is running.
Failed checks during `start_period_s` keep the service in the `starting`
state. After that startup period, failed checks are restart triggers for
services with `restart_policy` set to `on-failure` or `always`.

TCP and HTTP health checks can reference a declared endpoint instead of
duplicating host and port values:

```python
HealthCheck(type="http", endpoint="default")
```

### Endpoints

`EndpointSpec` describes a local TCP or HTTP endpoint exposed by a service.
Static ports are allowed, but omitting `port` lets the broker allocate a free
local port at process start.

The supervisor injects automatic endpoint variables into the process
environment:

- `CONDA_BROKER_SERVICE_NAME`
- `CONDA_BROKER_ENDPOINT_<NAME>_PROTOCOL`
- `CONDA_BROKER_ENDPOINT_<NAME>_HOST`
- `CONDA_BROKER_ENDPOINT_<NAME>_PORT`
- `CONDA_BROKER_ENDPOINT_<NAME>_URL`

`port_env` and `url_env` add provider-chosen variable names for services that
already expect simple variables such as `PORT`.

Endpoint names must remain unique after conversion to their uppercase
environment-variable form. Custom endpoint variable names must also be
portable, unique, and distinct from broker-owned names.

### Authenticate a local endpoint

Set `authenticated=True` on a `CondaService` with a loopback endpoint.
The broker creates a token for that service each time it launches the
process. All endpoints of the service share it. A restart invalidates the
old token.

**The provider must check each request.** For example, an HTTP handler can
read the credential once at startup and reject requests before reading or
returning private data.

```python
import os
import secrets
from http.server import BaseHTTPRequestHandler

token = os.environ.pop("CONDA_BROKER_SERVICE_TOKEN")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        supplied = self.headers.get("Authorization", "").encode()
        if not secrets.compare_digest(supplied, f"Bearer {token}".encode()):
            self.send_error(401)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ready")
```

A client with access to the broker's management API can request the token
for a running service. Fetch it again after a restart. `Service.token()`
returns `None` if the broker or service is stopped or authentication is off.

```python
from http.client import HTTPConnection

from conda_broker import Broker

service = Broker.current().service("example")
endpoint = service.endpoint(ready=True)
token = service.token()
if endpoint and endpoint.port and token:
    connection = HTTPConnection(endpoint.host, endpoint.port, timeout=2)
    try:
        connection.request(
            "GET", endpoint.path, headers={"Authorization": f"Bearer {token}"}
        )
        with connection.getresponse() as response:
            print(response.status)
    finally:
        connection.close()
```

Use a direct connection and keep the token out of URLs and diagnostic
messages. The broker sends the header for HTTP health checks that name
a declared endpoint. It never forwards the header to a redirect target
or a separately configured health URL.

This feature lets the provider reject callers that lack the credential.
Any client with the user's broker management token can retrieve service
tokens. It does not isolate programs running as the same user.

### Runtimes and processes

Runtime names are open identifiers so future provider models remain
discoverable. The installed broker currently activates only
`runtime="process"`; starting any other runtime raises
`RuntimeUnavailableError`.

Process services validate their argv, environment names and values, stop
signal, and grace period when providers are collected. Exec health checks use
the same merged environment and working directory as the service, plus
resolved endpoint variables. A service without a `cwd` starts in the broker's
runtime directory.

`stop_signal` takes one of these names, with or without the `SIG` prefix:
`ABRT`, `ALRM`, `BUS`, `CHLD`, `CONT`, `FPE`, `HUP`, `ILL`, `INT`, `IO`,
`KILL`, `PIPE`, `PROF`, `QUIT`, `SEGV`, `STOP`, `SYS`, `TERM`, `TRAP`, `TSTP`,
`TTIN`, `TTOU`, `URG`, `USR1`, `USR2`, `VTALRM`, `WINCH`, `XCPU`, `XFSZ` or
`BREAK`. The same names are valid on every OS, and platform-only names such
as `PWR` or `RTMIN` are rejected. On POSIX, `BREAK` sends `SIGTERM`. On
Windows, `BREAK` sends `CTRL_BREAK_EVENT`. Services share the supervisor's
console (the broker's hidden console, or the terminal's under `cb dev`), so
the event reaches them. If Windows refuses the event, the service is stopped
with `taskkill`, as it is for every other name.

## Registry

```{eval-rst}
.. automodule:: conda_broker.registry
   :members:
```
