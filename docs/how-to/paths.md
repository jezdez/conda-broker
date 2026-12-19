# Configure paths

By default, runtime and log data live under conda's application namespace:

- runtime: `platformdirs.user_runtime_dir("conda") / "broker"`
- logs: `platformdirs.user_log_dir("conda") / "broker"`

The exact platform base directory depends on the operating system.

Path resolution uses this precedence:

1. Explicit `--runtime-dir` and `--log-dir` CLI options, or explicit
   `ServicePaths` passed to the Python API.
2. `CONDA_BROKER_RUNTIME_DIR` and `CONDA_BROKER_LOG_DIR`.
3. Conda settings.
4. Platform defaults.

## CLI overrides

```bash
cb --runtime-dir /tmp/conda-broker-runtime --log-dir /tmp/conda-broker-logs status
cb status --runtime-dir /tmp/conda-broker-runtime --log-dir /tmp/conda-broker-logs
```

## Select a conda installation

By default, installations share one broker per user. To keep installations
separate, pass the prefix containing Python, `conda-broker` and your
providers. Use the same prefix for each command.

```bash
cb --prefix "$CONDA_PREFIX" list
cb --prefix "$CONDA_PREFIX" start
cb --prefix "$CONDA_PREFIX" status
cb --prefix "$CONDA_PREFIX" stop
```

```python
import os

from conda_broker import Broker

broker = Broker.current(prefix=os.environ["CONDA_PREFIX"])
snapshot = broker.status()
```

Each prefix gets a subdirectory under both resolved directories, including
explicit overrides. The name comes from a hash of the resolved prefix path.
Services of a prefix broker already get that subdirectory, so selecting the
same prefix from inside one reaches the same broker.
An offline list or status query runs provider discovery with the selected
Python and leaves the broker stopped. Choose an installation you trust
because discovery imports its installed providers.

Prefix selection does not run activation scripts. Run provider development
commands with the installation's own `cb dev` in its activated environment.

## Environment variables

```bash
export CONDA_BROKER_RUNTIME_DIR=/tmp/conda-broker-runtime
export CONDA_BROKER_LOG_DIR=/tmp/conda-broker-logs
```

## Conda settings

`conda-broker` registers these settings:

```yaml
plugins:
  broker_runtime_dir: /tmp/conda-broker-runtime
  broker_log_dir: /tmp/conda-broker-logs
```

Settings are loaded lazily with the conda plugin and do not start the broker.

Configured paths expand `~` and are normalized to absolute paths without
following a configured directory symlink. On POSIX, pre-existing runtime and
log directories must be owned by the current user with mode `0700`. Fix an
unsafe directory explicitly; the broker will not change permissions on a
directory it did not create.
