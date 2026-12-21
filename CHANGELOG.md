# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.2] - 2026-12-21

### Fixed

- `cb --help` shows `--prefix PREFIX` again. 0.4.1 printed
  `--prefix BROKER_PREFIX`.

## [0.4.1] - 2026-12-21

### Fixed

- `cb start --wait` with several services exits with status 1 unless
  all of them are ready when it finishes. A service that became ready
  and then exited while the command waited for the others used to count
  as ready.
- `cb wait` and `cb start --wait` keep waiting when a service exits and
  its restart policy allows another attempt. They used to fail if the
  exit came before the broker had scheduled the restart.
- `cb logs --follow` prints each new line as soon as it is written. It
  used to hold back a burst of output until it had read all of it.
- `--json` output stays valid when a provider prints messages while
  services are discovered without a running broker. Those messages now
  go to stderr.
- `cb dev validate` reports a working directory that is a file.
- A service named `broker` writes its log to `_broker.log`. It used to
  share `broker.log` with the broker itself.
- `cb disable` before the first broker start keeps a service off, even
  when its provider sets `start_policy="enabled"`.
- A provider plugin's `services` commands use the one broker per user
  even when the plugin has its own `--prefix` option for the
  environment it manages. That option used to select a prefix broker as
  well, so each environment got a broker of its own.
- `Broker.current()` in a standalone Python program reads the broker
  directory settings from `.condarc`. It used to read them only when
  conda had already loaded its configuration.
- `Broker.emit_event()` writes each event once. It used to write an
  event twice when the broker recorded it but its reply got lost. Events
  now go straight to the event file, so writing one never needs the
  broker.
- HTTP health checks count a redirect as healthy, as documented for any
  status from 200 through 399, with or without a service token. A check
  without a token used to follow the redirect and judge the page it led
  to. Point the check at the final URL if that page is what matters.
- A restart that was still stopping the old process when the broker shut
  down no longer starts a replacement that keeps running after the
  broker exits.
- A start that fails partway and rolls back no longer cancels a restart
  the broker had already scheduled for one of its services.
- When stopping a service fails and its process is still running, the
  broker keeps monitoring it. The service used to stay in `stopping`
  for good.
- A dependency the broker started only for other services stops after
  the last of them stops. When two services shared it and their runs
  overlapped, it used to keep running.
- On Windows, stopping a service with `stop_signal="BREAK"` also stops
  worker processes that outlive it. They get the rest of the grace
  period and are then killed.

## [0.4.0] - 2026-12-20

### Changed

- On Windows, the broker now stops a service with `stop_signal="BREAK"`
  by sending it `CTRL_BREAK_EVENT`. Before, Windows refused the event
  because the broker had no console, and the service was killed with
  `taskkill`.

### Fixed

- On Windows, service processes, `exec` health checks and the `taskkill`
  that stops a service no longer open console windows. The broker ran
  without a console, so Windows gave each of them a window of its own,
  and a service kept its window for as long as it ran. The broker now
  starts with a hidden console that these programs share.
  `Broker.list_services()` for a stopped prefix broker no longer opens
  one when a GUI application calls it.

## [0.3.1] - 2026-12-19

### Added

- Each release also publishes a noarch conda package to the `jezdez`
  channel on anaconda.org: `conda install -c jezdez conda-broker`.
  0.3.1 is the first one there. Its code is the same as 0.3.0.

## [0.3.0] - 2026-12-19

### Added

- Python 3.15 support, tested in CI on Linux, macOS and Windows.
- `cb start SERVICE --wait` starts the services and waits until they are
  ready, like `cb wait`, and exits with status 1 if one is not ready in
  time. With `--wait`, `--timeout` defaults to 30 seconds per service.
  Provider plugin `services start` commands take `--wait` too.
- `cb status` takes several service names, like `cb start` and `cb stop`.

### Changed

- `cb doctor` exits with status 1 when a provider failed to load. It
  listed the provider errors but still exited 0.
- Every command shows the broker state as one line, such as
  `conda-broker: running`. `cb stop` and `cb restart` printed a table
  instead, and `cb status` printed `(started -)`. `(started now)` appears
  only when the command launched the broker. Scripts should read
  `--json` output, which did not change.
- `cb list` names its "Autostart" column "Start policy" and shows the
  provider's `start_policy` value, `manual` or `enabled`, so it no longer
  reads like a second "Enabled" column.
- Every `cb` option has help text, and `cb restart --help` says that
  leaving out the services restarts the broker.

### Fixed

- A service whose provider sets `start_policy="enabled"` is now enabled
  the first time a broker sees it. Before, provider defaults were applied
  only while the enabled-services file did not exist, so running
  `cb enable` before the first broker start, or installing a provider
  later, left those services disabled. Because 0.2.0 did not record which
  defaults it applied, a default service you disabled under 0.2.0 is
  enabled once more; run `cb disable` again to turn it off.
- `cb logs` with a misspelled service name reports "Unknown service" and
  exits with status 1. It used to print nothing and exit 0.
- Error messages no longer repeat the name, as in "conda-broker:
  conda-broker broker is not running".

## [0.2.0] - 2026-12-19

### Added

- Select a conda installation with `cb --prefix` or
  `Broker.current(prefix=...)`. Each prefix gets its own broker, runtime state
  and logs, and `cb status` uses that installation's Python to find providers
  even while its broker is stopped. Without a prefix, the per-user broker works
  as before.
- Providers can declare a service with `authenticated=True`. The broker gives
  it a new bearer token on every launch, keeps that token apart from its own
  management token and redacts it from captured output and events. Clients
  read the current token with `Service.token()`.
- Set the runtime and log directories in `.condarc` with `broker_runtime_dir`
  and `broker_log_dir`. Explicit paths and environment variables still win.
- `cb stop --timeout` sets how long a bare `cb stop` waits for the broker to
  shut down, on top of the time each running service may take to stop. The
  default is 30 seconds.

### Changed

- A `started()` context stops only the broker and service it launched, and on
  exit it stops the dependencies it started unless another service still needs
  them. Replacements started by someone else keep running.
- `cb events` reads the event journal directly, so a long history no longer
  goes through the broker. `--lines` limits only the first batch, and
  `--follow` keeps up with bursts and log rotation.
- Provider plugin commands use the same handlers as `cb`, so both can disable
  a service while the broker is offline. An incomplete `services` command
  prints its usage.
- Readiness waits read the state the broker's monitor keeps instead of running
  health checks themselves. During a service's start period, a failed health
  probe is retried within a second.
- Importing the plugin during conda's discovery no longer loads the broker
  API, registry or Rich rendering code.
- The quickstart starts from an installable heartbeat provider, and the plugin
  examples keep their own commands working when `conda-broker` is not
  installed.
- `cb stop --json` without service names always returns a `broker` object,
  also when the broker was running (it returned `{"stopping": true}`). A
  provider's `services stop --json` returns the same `broker` and `services`
  shape as its `services status --json`.
- `--json` output escapes non-ASCII characters, like `--follow --json`
  already did.
- Timeouts and line counts above 1,000,000 are rejected.
  `BrokerServiceCommands.positive_int` and `positive_float` moved to
  `conda_broker.cli.main`.
- Building a provider's plugin parser no longer imports the broker client or
  Rich, which made every conda command slower.
- The broker, and any service without a `cwd`, starts in the broker's runtime
  directory instead of the directory of the client that launched it.
- An HTTP health check bound to an endpoint now needs that endpoint to declare
  `protocol="http"`. Before, such a check failed on every probe and restarted
  the service forever.
- `Broker.stop_services()` and the broker's stop and restart requests reject
  an empty or missing service list. A request without services used to stop
  every running service, or restart every registered one.
- `cb status` drops the Ready column, which always matched State. On narrow
  terminals, long service names, endpoints and sources wrap onto more lines
  instead of being cut off, and State, Health, Enabled, PID and Restarts stay
  whole. `--json` output still includes `ready`.
- `stop_signal` accepts the same names on every OS: the POSIX signal names
  plus `BREAK`. A spec that names `HUP` now loads on Windows, and one that
  names `BREAK` loads on POSIX, where it sends `SIGTERM`. Platform-only names
  such as `PWR` or `RTMIN` are rejected.
- `cb dev` runs in its own temporary workspace, so its subcommands take only
  `--json`. `--prefix`, `--runtime-dir` and `--log-dir` are now rejected
  wherever they appear, instead of being silently ignored.
- `cb` and the broker read conda's settings only when no option or
  environment variable sets the runtime and log directories. Reading them
  imports every installed conda plugin, which made each `cb` command and
  every broker start slower.

### Removed

- Support for 0.1.x brokers and clients. A client rejects replies without
  the broker's instance ID, so it cannot reach a running 0.1.x broker, and
  the broker no longer answers the `events` request that 0.1.x clients sent.
  Run `cb stop` before upgrading.
- The undocumented helpers `Broker.validate_timeout()`,
  `Broker.service_names()` and `ServiceStatus.parse_int()`. Use the value
  types `Timeout(seconds)` and `ServiceNames(services)` from
  `conda_broker.models` instead.

### Fixed

- Stop and restart check every requested service before changing anything, so
  a rejected restart leaves running services alone.
- Stop and restart wait long enough for graceful shutdowns, and a slow reply
  is reported as a timeout rather than a lost connection.
- `conda --json broker status` behaves like `conda broker status --json`.
- Malformed broker connection metadata counts as a stopped broker instead of
  raising an error in optional integrations.
- The broker, its services and exec health checks no longer read the caller's
  stdin.
- On POSIX, workers left behind when a service's parent process exits are
  stopped, and a worker that holds stdout open no longer blocks status
  queries.
- A failed or interrupted broker start stops the broker process it launched.
- Services and exec health checks get the runtime and log directories of the
  broker that started them, so a development run keeps its events in its own
  workspace.
- Log and event text keeps Rich markup characters and emoji names as written,
  stays on one line, and replaces invalid UTF-8 the same way when reading or
  following logs.
- Invalid service names and NaN or infinite timeouts are rejected with the
  usual error message, also in JSON output.
- Service and process environments are validated in one place, which rejects
  invalid variable names and null bytes.
- Conformance reports fail when a service exits during observation and include
  its exit event.
- Concurrent broker starts on Windows no longer fail with `PermissionError`
  when the lock file is new.
- On macOS, stopping a service right after its process exited no longer fails
  with `PermissionError`, and a service that crashes during a health check is
  restarted as its restart policy says.
- HTTP health checks connect directly and ignore `HTTP_PROXY` and system proxy
  settings, so a proxy no longer marks local services unhealthy.
- A `started()` context stops the service it launched even after the broker
  restarted it, and it no longer claims a service that is waiting to restart.
- On Windows, a `BREAK` stop signal sends a console break when the service
  shares the supervisor's console, and falls back to `taskkill` otherwise.
- Broker directories are created with mode 0700 from the start, a failed log
  rotation keeps the previous log file, and state files are synced to disk
  before they replace the old ones.
- Conformance runs count an HTTP endpoint as reachable when it accepts a
  connection, so an authenticated service that answers 401 no longer fails
  `cb dev run`.
- Ctrl-C in `cb logs --follow` or `cb events --follow` exits with status 130
  instead of a traceback.
- A provider's `services stop` stops its registered services even when one of
  its services is not registered.
- `cb stop` and `cb restart` no longer print the raw broker dictionary after
  the broker table.
- Starting the broker no longer imports Python modules from the caller's
  current directory, such as a `psutil.py` in a project checkout.
- Using `--prefix` before the default broker no longer creates the shared
  broker directories with permissions that make the default broker refuse to
  start.
- Selecting the current prefix from inside a prefix broker's service reaches
  that broker instead of a nested directory no broker uses.
- `Broker.stop()`, `restart()` and context exits wait for services that take
  a while to stop, and leaving a `started()` context no longer fails when a
  dependency takes more than two seconds to stop.
- Starting or restarting an unknown service fails before a broker is
  launched, so a typo no longer leaves a broker running.
- Listing the services of another prefix gives up after 30 seconds.
- The broker rejects malformed dependency release requests.
- Clients no longer trust a process that takes over a dead broker's port. A
  reply must carry the broker's instance ID.
- A client that sends its request slowly is cut off after five seconds
  instead of holding a broker thread for as long as it likes.
- A broker started through a launcher, such as a Windows venv's `python.exe`,
  now counts as started by the client that launched it. `Broker.started()`
  and `Service.started()` stop it on exit, and a failed start stops the
  broker as well as the launcher.
- `cb logs SERVICE --follow` prints the last `--lines` lines first, as
  `cb events --follow` does, and reaches into the rotated file with
  `--previous`. A line written in two pieces, even one split inside a UTF-8
  character or across log rotation, shows up once and whole. Lines longer
  than 1 MiB are shown in 1 MiB pieces.
- Plugin service commands built with `BrokerServiceCommands` print errors on
  stderr, as `cb` does, so a script reading their stdout no longer gets the
  error text as output. `--json` errors still go to stdout.

## [0.1.1] - 2026-07-11

### Fixed

- Let service readiness waits use their requested timeout for broker IPC.

## [0.1.0] - 2026-07-11

### Added

- User-controlled supervision for long-running conda-adjacent services through
  `conda broker` and the compact `cb` command.
- Provider discovery, service readiness contracts, restart policies, health
  checks, structured events, logs, and a public `Broker` API.
- Plugin-owned broker-subcommand helpers and a provider conformance harness.
- Diataxis documentation: tutorials, how-to guides, reference, and
  explanations.
- Tag-driven, attested PyPI releases using trusted publishing and immutable
  GitHub Release assets.
