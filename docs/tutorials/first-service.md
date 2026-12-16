# Register your first service

Start with the [heartbeat provider in the quickstart](../quickstart.md).
Install it and run `cb list` before the cleanup step. You can now trace
how a Python module becomes a running service.

## How discovery works

The `conda_broker` entry in `pyproject.toml` points to
`heartbeat_provider`. When you run `cb list`, the broker loads that
module and calls its `conda_broker_services()` hook. The name in
`CondaService` is the name you pass to `cb`.

The hook returns a process description. You can inspect it without
starting the process.

```bash
cb list --json
cb status heartbeat
```

## Start the process

```bash
cb wait heartbeat --start --timeout 10
cb logs heartbeat --lines 3
```

`sys.executable` runs the service with the broker's Python interpreter.
The `-u` option lets you see each heartbeat as soon as the process prints
it. With the default process check, ready means the process is running.

## Stop and start one service

```bash
cb stop heartbeat
cb status heartbeat
cb start heartbeat
```

Stopping one service leaves the broker running. It also leaves the
startup preference alone. Use the {ref}`quickstart cleanup steps <quickstart-cleanup>`
to disable the service, stop the example broker and uninstall the provider.
