# Integrate Conda Plugins

Use broker when a conda plugin benefits from preserving expensive runtime
state between commands. Keep ordinary validation, parsing, and one-shot
commands inline.

The [conda plugin docs](https://docs.conda.io/projects/conda/en/stable/dev-guide/plugins/index.html)
describe the host plugin system: packages register a module under
`[project.entry-points.conda]`, then expose hooks such as
`conda_subcommands()` and `conda_settings()`. The
[conda-plugins catalogue](https://github.com/conda-incubator/conda-plugins)
shows the common shapes: subcommands, solver hooks, auth helpers, telemetry,
channel tooling, environment specs, and environment/project helpers.

## Choose the Integration Shape

Broker is a good fit when the plugin has one of these properties:

- It starts a local API server or subprocess from conda hooks.
- It repeatedly builds the same package, channel, solver, or metadata cache.
- It has a background watcher or indexer that users should be able to inspect.
- It needs a shared local endpoint that several CLI commands can reuse.

Broker is usually not worth it when the plugin is just a pure subcommand, a
small guardrail hook, or a fast formatter.

From the current catalogue, these are the useful patterns:

| Plugin shape | Catalogue examples | Broker opportunity |
| --- | --- | --- |
| Local channel or repodata helpers | `conda-pypi-channel`, `conda-repodata` | Replace ad hoc `Popen` or hidden cache lifecycles with a visible broker service, HTTP health check, logs, events, and a stable endpoint. |
| Metadata and conversion cache | `conda-pypi`, `conda_index` | Keep one-shot commands, but optionally reuse a warm local cache or index service when it is already ready. |
| Solver or repoquery backend | `conda-libmamba-solver`, `conda-random-solver` | Query a ready cache/helper service before rebuilding expensive in-memory state; fall back to the normal solver path. |
| Completion, history, or environment metadata | `conda-completion`, `conda-history-d`, `conda-env-spec-v2`, `conda-lockfiles` | Keep lightweight hook work inline, but optionally defer heavier refresh or indexing work to a broker service. |
| Environment or project helpers | `conda-spawn`, `conda-global`, `conda-ops`, `conda-declarative` | Keep command execution explicit, but expose optional status and service controls if a plugin adds a persistent helper. |
| UI or assistant wrapper | `conda-tui`, `anaconda-assistant-mcp` | Display broker service checks and offer explicit user actions to start or stop plugin services. |
| Auth, telemetry, or request hooks | `anaconda-auth`, `conda-anaconda-telemetry`, `conda-dev-request-headers` | Keep credential and request decisions inline. Only add broker for optional event batching, report generation, or expensive background refresh work users can inspect. |
| Pure example or tree subcommands | `conda-tree`, `random-walk`, `conda-random-subcommand` | Do nothing unless profiling shows repeated commands need a warm helper process. |
| Browser/runtime-specific plugins | `conda-wasm` | Treat broker as host-only. Do not assume it exists inside restricted runtimes such as Emscripten. |

## Keep Broker Optional

Do not make every user install or start broker just because your plugin can
use it. Keep the conda plugin entry point lean, and put broker-specific
service definitions in a separate module.

```toml
[project]
name = "conda-my-plugin"
version = "0.1.0"

[project.optional-dependencies]
broker = ["conda-broker"]

[project.entry-points.conda]
"conda-my-plugin" = "conda_my_plugin.plugin"

[project.entry-points.conda_broker]
"conda-my-plugin" = "conda_my_plugin.broker"
```

Install the plugin in the environment that runs conda. Conda supplies
the plugin API. The `broker` extra adds `conda-broker` to that environment.

Import the client when you need it. Only skip the lookup if
`conda_broker` itself is missing. An import error inside an installed
package needs to reach the user.

```python
def broker_service():
    try:
        from conda_broker import Broker
    except ModuleNotFoundError as exc:
        if exc.name != "conda_broker":
            raise
        return None
    return Broker.current().service("conda-my-plugin.helper")
```

The broker provider module can use broker imports directly because it is only
loaded by broker discovery:

```python
import sys

from conda_broker.hookspec import hookimpl
from conda_broker.models import CondaService, EndpointSpec, HealthCheck, ProcessSpec


@hookimpl
def conda_broker_services():
    yield CondaService(
        name="conda-my-plugin.helper",
        summary="Local helper API for conda-my-plugin",
        source="conda-my-plugin",
        start_policy="manual",
        restart_policy="on-failure",
        endpoints=(EndpointSpec(protocol="http", path="/health", port_env="PORT"),),
        health_check=HealthCheck(type="http", endpoint="default"),
        process=ProcessSpec(
            argv=(sys.executable, "-m", "conda_my_plugin.helper"),
            env={"PYTHONUNBUFFERED": "1"},
        ),
    )
```

## Use a Ready Service Opportunistically

Plugin hooks that run during `conda install`, `conda create`, or `conda
update` should not silently start broker. They can query state and fall back:

```python
def maybe_use_helper(request):
    service = broker_service()
    if service is None:
        return run_inline(request)

    check = service.check()
    if check.ready and check.endpoint and check.endpoint.url:
        return call_helper_api(check.endpoint.url, request)

    from conda_broker.exceptions import CondaBrokerError

    try:
        service.emit_event(
            "conda-my-plugin.fallback",
            message=f"helper {check.reason or 'not ready'}, using inline path",
        )
    except (OSError, CondaBrokerError):
        pass
    return run_inline(request)
```

Observability must not turn an optional fast path into a failed conda command
when the runtime directory is unavailable.

That pattern keeps the integration invisible when it works and boring when it
does not. Users who never enabled the service still get the original plugin
behavior.

## Add Plugin CLI Status

Plugin CLIs should expose a status or doctor command when the broker service
materially affects behavior. Use `Service.check()` so the command can render
human output or JSON without starting anything:

```python
import json


def status_command(args):
    service = broker_service()
    if service is None:
        payload = {
            "broker_service": {
                "name": "conda-my-plugin.helper",
                "available": False,
                "running": False,
                "ready": False,
                "enabled": False,
                "state": "unknown",
                "health": "unknown",
                "endpoint": None,
                "reason": "conda-broker-not-installed",
            }
        }
    else:
        payload = {"broker_service": service.check().to_dict()}

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        check = payload["broker_service"]
        if check["ready"]:
            endpoint = check["endpoint"] or {}
            suffix = f" at {endpoint['url']}" if endpoint.get("url") else ""
            print(f"helper ready{suffix}")
        elif check["available"]:
            print(f"helper {check['state']}, using inline fallback")
        else:
            print(f"helper unavailable: {check['reason']}")
```

Use explicit startup from user-visible commands only:

```python
def start_helper_command(args):
    service = broker_service()
    if service is None:
        raise SystemExit("Install conda-my-plugin[broker] to enable the helper service.")
    service.start(timeout_s=args.timeout)
    if args.wait:
        service.wait(timeout_s=args.timeout)
```

For plugins with rich output, show the service check beside the plugin's own
checks. Keep the JSON field stable, for example `broker_service`, so users
can script against it.

## Add optional service commands

Put this function in your conda plugin module. Each example below uses
it to register commands only when `conda-broker` is installed.

```python
from conda import plugins


def service_commands(*names):
    try:
        from conda_broker.plugin_commands import BrokerServiceCommands
    except ModuleNotFoundError as exc:
        if exc.name != "conda_broker":
            raise
        return None
    return BrokerServiceCommands(services=names, source="conda-my-plugin")
```

### Plugins without an existing command

When the helper is the plugin's only command, skip registration if the
extra is missing. Other hooks keep working.

```python
@plugins.hookimpl
def conda_subcommands():
    commands = service_commands("conda-my-plugin.helper")
    if commands is not None:
        yield commands.conda_subcommand(
            "my-plugin",
            summary="Manage conda-my-plugin services.",
        )
```

With the extra installed, try `conda my-plugin services status`.

### Plugins with existing commands

Register your existing `run_command` first. The plugin can still run
`conda my-plugin run` when the service commands are absent.

```python
def configure_parser(parser):
    subcommands = parser.add_subparsers(dest="command", required=True)
    run = subcommands.add_parser("run")
    run.set_defaults(handler=run_command)

    commands = service_commands("conda-my-plugin.helper", "conda-my-plugin.worker")
    if commands is not None:
        commands.add_group_to_subparsers(subcommands)


def execute(args):
    return args.handler(args)


@plugins.hookimpl
def conda_subcommands():
    yield plugins.CondaSubcommand(
        name="my-plugin",
        summary="Run conda-my-plugin commands.",
        action=execute,
        configure_parser=configure_parser,
    )
```

### Custom services parser

If you want to supply your own help text for the group, replace the
`if commands is not None` block above with this code inside
`configure_parser`.

```python
if commands is not None:
    services = subcommands.add_parser("services", help="Manage my-plugin helpers.")
    commands.configure_commands_parser(services)
```

All generated service arguments are restricted to the plugin's service list.
For a single-service plugin, `start`, `stop`, `restart`, `enable`, `disable`,
`status`, `wait`, and `logs` can omit the service name. For a multi-service
plugin, commands that can sensibly target many services default to all plugin
services, while `wait` and `logs` ask for one.

Keep the group name stable unless the plugin has a strong domain-specific
reason to use another word. `services` is the default because users can learn
one shape across plugins.

Avoid starting broker from `conda_pre_commands()` or `conda_post_commands()`.
Those hooks run during ordinary conda operations and should keep using the
opportunistic query-and-fallback pattern.

## Document It for Users

User docs for optional broker integration should answer these questions:

- What improves when the service is ready?
- What happens when broker or the service is not installed?
- Which command shows status?
- Which explicit command starts, enables, disables, or stops the service?
- Where are logs and events stored?
- What data does the service keep locally?

Suggested wording:

```md
Install conda-my-plugin[broker] to add the services commands.
When the helper is ready, this plugin reuses the
local service for faster repeated commands. When it is stopped, unavailable,
or unhealthy, the plugin uses the normal inline implementation.

Check service state with:

    conda my-plugin services status

Manage the service with:

    conda my-plugin services start
    conda my-plugin services enable
    conda my-plugin services logs
```

## Avoid Surprises

Follow these rules for seamless integration:

- Query methods are safe in conda hooks: `service.check()`,
  `service.status()`, `service.running()`, `service.ready()`, and
  `service.endpoint(ready=True)`.
- Startup methods belong in explicit commands: `service.start()`,
  `service.wait(start=True)`, `service.started()`, and `Broker.start()`.
- Always keep the original inline path unless the plugin is explicitly a
  service-only plugin.
- Emit broker events for observability, but do not fail conda commands if the
  event cannot be delivered. Catch `CondaBrokerError` and `OSError` around
  optional event writes.
- Prefer localhost HTTP or TCP endpoints with health checks over implicit
  files or inherited process state.
