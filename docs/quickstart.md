# Quickstart

A fresh installation can show an empty `cb list`. Each service comes from
a provider installed alongside `conda-broker`. This example creates the
`heartbeat` service from the recording.

![quickstart demo](../demos/quickstart.gif)

## Install a provider

Use a fresh shell with `cb`, Python and pip in the same environment.
For a Pixi project, run `pixi shell` first. The shell commands below use
Bash or Zsh.

```bash
mkdir heartbeat-example
cd heartbeat-example
```

Save this as `pyproject.toml`.

```toml
[build-system]
requires = ["setuptools>=64"]
build-backend = "setuptools.build_meta"

[project]
name = "heartbeat-example"
version = "0.1.0"
dependencies = ["conda-broker"]

[project.entry-points.conda_broker]
heartbeat = "heartbeat_provider"

[tool.setuptools]
py-modules = ["heartbeat_provider"]
```

Save this as `heartbeat_provider.py` in the same directory.

```python
from __future__ import annotations

import sys

from conda_broker.hookspec import hookimpl
from conda_broker.models import CondaService, ProcessSpec


@hookimpl
def conda_broker_services():
    yield CondaService(
        name="heartbeat",
        summary="Print a heartbeat every second",
        source="heartbeat-example",
        process=ProcessSpec(
            argv=(
                sys.executable,
                "-u",
                "-c",
                "import time\nwhile True:\n    print('heartbeat')\n    time.sleep(1)",
            ),
        ),
    )
```

Install the provider. Give the example its own directories so `cb stop`
only stops the example broker.

```bash
python -m pip install .
export CONDA_BROKER_RUNTIME_DIR="$PWD/runtime"
export CONDA_BROKER_LOG_DIR="$PWD/logs"
cb list
```

## Run heartbeat

`cb list` should show `heartbeat`. Enabling it saves your choice for the
next broker startup. `cb start --wait` starts the broker and the service,
then waits up to ten seconds for the service to be ready.

```bash
cb enable heartbeat
cb start heartbeat --wait --timeout 10
cb status heartbeat
cb logs heartbeat --lines 3
cb events
```

The log grows by one line per second. Try `cb logs heartbeat --follow`
and press Ctrl+C to stop following it.

(quickstart-cleanup)=
## Clean up

```bash
cb disable heartbeat --stop
cb stop
unset CONDA_BROKER_RUNTIME_DIR CONDA_BROKER_LOG_DIR
cd ..
python -m pip uninstall -y heartbeat-example
```

The example directory still contains your source files, state and logs.
[Register your first service](tutorials/first-service.md) explains how
discovery and process startup work.
