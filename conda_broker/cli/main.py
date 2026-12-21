"""Argparse configuration and dispatch for ``conda broker``."""

from __future__ import annotations

import argparse
import sys
from contextlib import redirect_stdout
from dataclasses import dataclass
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from ..exceptions import CondaBrokerError

if TYPE_CHECKING:
    from rich.console import Console

MAX_NUMBER = 1_000_000


def positive_int(value: str) -> int:
    """Parse a count between 1 and ``MAX_NUMBER``."""
    parsed = int(value)
    if not 1 <= parsed <= MAX_NUMBER:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_NUMBER}")
    return parsed


def positive_float(value: str) -> float:
    """Parse seconds greater than 0 and at most ``MAX_NUMBER`` (rejects nan)."""
    parsed = float(value)
    if not 0 < parsed <= MAX_NUMBER:
        raise argparse.ArgumentTypeError(
            f"must be greater than 0 and at most {MAX_NUMBER}"
        )
    return parsed


@dataclass
class BrokerCLI:
    """Configure and dispatch the broker command line."""

    console: Console | None = None

    def add_common_options(
        self,
        parser: argparse.ArgumentParser,
        *,
        suppress_defaults: bool = False,
    ) -> None:
        path_default = argparse.SUPPRESS if suppress_defaults else None
        parser.add_argument(
            "--prefix",
            "-p",
            dest="broker_prefix",
            metavar="PREFIX",
            type=Path,
            default=argparse.SUPPRESS,
            help="Select the broker and providers installed in this conda prefix.",
        )
        parser.add_argument(
            "--runtime-dir",
            type=Path,
            default=path_default,
            help="Override the conda-broker runtime directory.",
        )
        parser.add_argument(
            "--log-dir",
            type=Path,
            default=path_default,
            help="Override the conda-broker log directory.",
        )
        self.add_json_option(parser)

    def add_json_option(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON.",
        )

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="cb",
            description="Manage long-running conda-adjacent services.",
        )
        self.configure(parser)
        return parser

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.description = "Manage long-running conda-adjacent services."
        self.add_common_options(parser)
        sub = parser.add_subparsers(dest="subcmd")

        start_parser = sub.add_parser(
            "start",
            help="Start the broker or selected services.",
        )
        self.add_common_options(start_parser, suppress_defaults=True)
        start_parser.add_argument(
            "services",
            nargs="*",
            help=(
                "Services to start. Omit to start the broker and services enabled "
                "for broker startup."
            ),
        )
        start_parser.add_argument(
            "--timeout",
            type=positive_float,
            default=None,
            help=(
                "Seconds to wait for broker startup, or with --wait for each "
                "service to become ready (default: 5, or 30 with --wait)."
            ),
        )
        start_parser.add_argument(
            "--wait",
            action="store_true",
            default=False,
            help="Wait until the services are ready, like cb wait.",
        )

        stop_parser = sub.add_parser("stop", help="Stop services or the broker.")
        self.add_common_options(stop_parser, suppress_defaults=True)
        stop_parser.add_argument(
            "services",
            nargs="*",
            help="Services to stop. Omit to stop all services and the broker.",
        )
        stop_parser.add_argument(
            "--timeout",
            type=positive_float,
            default=30.0,
            help="Seconds to wait for the broker to shut down when no services "
            "are named, on top of the time each running service may take to stop.",
        )

        restart_parser = sub.add_parser(
            "restart", help="Restart services or the broker."
        )
        self.add_common_options(restart_parser, suppress_defaults=True)
        restart_parser.add_argument(
            "services",
            nargs="*",
            help="Services to restart. Omit to restart the broker.",
        )
        restart_parser.add_argument(
            "--timeout",
            type=positive_float,
            default=5.0,
            help="Seconds to wait for the broker to stop and to start.",
        )

        status_parser = sub.add_parser("status", help="Show broker and service status.")
        self.add_common_options(status_parser, suppress_defaults=True)
        status_parser.add_argument(
            "services",
            nargs="*",
            help="Services to show. Omit to show every service.",
        )

        list_parser = sub.add_parser("list", help="List discovered services.")
        self.add_common_options(list_parser, suppress_defaults=True)

        endpoint_parser = sub.add_parser("endpoint", help="Show service endpoints.")
        self.add_common_options(endpoint_parser, suppress_defaults=True)
        endpoint_parser.add_argument("service")
        endpoint_parser.add_argument(
            "endpoint",
            nargs="?",
            default="default",
            help="Endpoint name (default: %(default)s).",
        )

        wait_parser = sub.add_parser("wait", help="Wait for a service to become ready.")
        self.add_common_options(wait_parser, suppress_defaults=True)
        wait_parser.add_argument("service")
        wait_parser.add_argument(
            "--timeout",
            type=positive_float,
            default=30.0,
            help="Seconds to wait for service readiness.",
        )
        wait_parser.add_argument(
            "--start",
            action="store_true",
            default=False,
            help="Start the broker and service before waiting.",
        )

        logs_parser = sub.add_parser("logs", help="Show service logs.")
        self.add_common_options(logs_parser, suppress_defaults=True)
        logs_parser.add_argument("service")
        logs_parser.add_argument(
            "--lines",
            type=positive_int,
            default=50,
            help="Number of recent lines to show (default: %(default)s).",
        )
        logs_parser.add_argument(
            "--previous",
            action="store_true",
            default=False,
            help="Also read the rotated log file, SERVICE.log.1.",
        )
        logs_parser.add_argument(
            "--follow",
            "-f",
            action="store_true",
            default=False,
            help="Keep printing lines as the service writes them.",
        )

        enable_parser = sub.add_parser(
            "enable", help="Enable services on broker start."
        )
        self.add_common_options(enable_parser, suppress_defaults=True)
        enable_parser.add_argument("services", nargs="+")
        enable_parser.add_argument(
            "--start",
            action="store_true",
            default=False,
            help="Start the services now as well.",
        )

        disable_parser = sub.add_parser(
            "disable", help="Disable services on broker start."
        )
        self.add_common_options(disable_parser, suppress_defaults=True)
        disable_parser.add_argument("services", nargs="+")
        disable_parser.add_argument(
            "--stop",
            action="store_true",
            default=False,
            help="Stop the services now as well.",
        )

        events_parser = sub.add_parser("events", help="Show broker events.")
        self.add_common_options(events_parser, suppress_defaults=True)
        events_parser.add_argument(
            "--lines",
            type=positive_int,
            default=50,
            help="Number of recent events to show (default: %(default)s).",
        )
        events_parser.add_argument(
            "--follow",
            "-f",
            action="store_true",
            default=False,
            help="Keep printing events as they happen.",
        )

        doctor_parser = sub.add_parser("doctor", help="Check conda-broker setup.")
        self.add_common_options(doctor_parser, suppress_defaults=True)

        dev_parser = sub.add_parser(
            "dev",
            help="Validate and exercise provider service definitions.",
        )
        self.add_json_option(dev_parser)
        dev_sub = dev_parser.add_subparsers(dest="devcmd", required=True)

        dev_validate = dev_sub.add_parser("validate", help="Validate one service spec.")
        self.add_json_option(dev_validate)
        dev_validate.add_argument("service")

        dev_run = dev_sub.add_parser(
            "run",
            help="Run one service in an isolated workspace.",
        )
        self.add_json_option(dev_run)
        dev_run.add_argument("service")
        dev_run.add_argument(
            "--duration",
            type=positive_float,
            default=3.0,
            help="Seconds to observe the running service.",
        )
        dev_run.add_argument(
            "--timeout",
            type=positive_float,
            default=5.0,
            help="Seconds to wait for each lifecycle transition.",
        )
        dev_run.add_argument(
            "--keep",
            action="store_true",
            default=False,
            help="Keep the temporary runtime/log workspace.",
        )

        dev_test = dev_sub.add_parser("test", help="Run a conformance scenario.")
        self.add_json_option(dev_test)
        dev_test.add_argument("service")
        dev_test.add_argument(
            "--scenario",
            choices=["start-stop", "health", "crash"],
            default="start-stop",
            help="Scenario to run.",
        )
        dev_test.add_argument(
            "--timeout",
            type=positive_float,
            default=5.0,
            help="Seconds to wait for each lifecycle transition.",
        )
        dev_test.add_argument(
            "--keep",
            action="store_true",
            default=False,
            help="Keep the temporary runtime/log workspace.",
        )

        dev_report = dev_sub.add_parser(
            "report", help="Run the full conformance report."
        )
        self.add_json_option(dev_report)
        dev_report.add_argument("service")
        dev_report.add_argument(
            "--timeout",
            type=positive_float,
            default=5.0,
            help="Seconds to wait for each lifecycle transition.",
        )
        dev_report.add_argument(
            "--keep",
            action="store_true",
            default=False,
            help="Keep temporary runtime/log workspaces.",
        )

    def execute(
        self,
        args: argparse.Namespace,
        *,
        parser: argparse.ArgumentParser | None = None,
    ) -> int:
        if not getattr(args, "subcmd", None):
            (parser or self.parser()).print_help()
            return 0
        args.json = getattr(args, "json", False)
        try:
            from .. import Broker
            from ..paths import ServicePaths

            prefix = getattr(args, "broker_prefix", None)
            if args.subcmd == "dev" and (
                prefix is not None or args.runtime_dir or args.log_dir
            ):
                raise CondaBrokerError(
                    "cb dev runs in its own temporary workspace and takes no "
                    "--prefix, --runtime-dir or --log-dir. To use another "
                    "installation, run its own cb dev."
                )
            args.broker = Broker.current(
                ServicePaths.resolve(args.runtime_dir, args.log_dir), prefix=prefix
            )
            # A dotted name would make find_spec import a parent package.
            spec = (
                find_spec(f"{__package__}.services.{args.subcmd}")
                if args.subcmd.isidentifier()
                else None
            )
            name = f"execute_{args.subcmd}"
            execute = getattr(import_module(spec.name), name, None) if spec else None
            if execute is None:
                raise CondaBrokerError(f"Unknown broker command: {args.subcmd}")
            if args.json:
                from rich.console import Console

                # Keep JSON on the caller's stream even if a provider prints.
                console = self.console or Console(file=sys.stdout, highlight=False)
                with redirect_stdout(sys.stderr):
                    return int(execute(args, console=console) or 0)
            return int(execute(args, console=self.console) or 0)
        except KeyboardInterrupt:
            return 130
        except (CondaBrokerError, OSError) as exc:
            return self.fail(args, exc)

    def fail(self, args: argparse.Namespace, exc: Exception) -> int:
        """Report a command error as JSON or on stderr and return status 1."""
        from rich.console import Console

        from .services.common import BrokerConsole

        if getattr(args, "json", False):
            BrokerConsole(self.console).json_line({"ok": False, "error": str(exc)})
        else:
            error_console = self.console or Console(stderr=True, highlight=False)
            BrokerConsole(error_console).error(exc)
        return 1


def generate_broker_parser() -> argparse.ArgumentParser:
    """Build the standalone ``cb`` argument parser."""
    return BrokerCLI().parser()


def configure_broker_parser(parser: argparse.ArgumentParser) -> None:
    """Configure the parser supplied by conda's subcommand hook."""
    BrokerCLI().configure(parser)


def execute_broker(
    args: argparse.Namespace,
    *,
    parser: argparse.ArgumentParser | None = None,
    console: Console | None = None,
) -> int:
    """Dispatch a parsed broker command."""
    return BrokerCLI(console).execute(args, parser=parser)
