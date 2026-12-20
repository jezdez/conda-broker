"""Argparse helpers for plugin-owned broker service commands."""

from __future__ import annotations

import argparse
import sys
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .cli.main import BrokerCLI, positive_float, positive_int
from .exceptions import CondaBrokerError
from .models import ServiceName

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

    from conda.plugins.types import CondaSubcommand
    from rich.console import Console

    from .api import Broker
    from .cli.services.common import BrokerConsole


_ACTION_ATTR = "_conda_broker_plugin_action"
_DEFAULT_COMMANDS = (
    "status",
    "start",
    "stop",
    "restart",
    "enable",
    "disable",
    "wait",
    "logs",
)


@dataclass(frozen=True, init=False)
class BrokerServiceCommands:
    """Install broker controls under another conda plugin's subcommand parser.

    The generated commands are scoped to the service names passed to the
    constructor. Positional service arguments use those names as argparse
    choices, and commands without explicit service arguments default to the same
    set. The default parser shape mounts broker controls under ``services``,
    producing commands like ``conda my-plugin services status``.
    """

    services: tuple[str, ...]
    source: str
    commands: tuple[str, ...]

    def __init__(
        self,
        services: Sequence[str],
        *,
        source: str = "",
        commands: Sequence[str] = _DEFAULT_COMMANDS,
    ) -> None:
        normalized = tuple(dict.fromkeys(services))
        if not normalized:
            raise ValueError("BrokerServiceCommands requires at least one service")
        for service in normalized:
            ServiceName(service)

        requested = tuple(dict.fromkeys(commands))
        unknown = sorted(set(requested) - set(_DEFAULT_COMMANDS))
        if unknown:
            raise ValueError(f"Unknown broker service commands: {', '.join(unknown)}")

        object.__setattr__(self, "services", normalized)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "commands", requested)

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        """Configure a parser with a ``services`` broker command group."""
        subcommands = parser.add_subparsers(dest="broker_command", required=True)
        self.add_group_to_subparsers(subcommands)

    def configure_commands_parser(self, parser: argparse.ArgumentParser) -> None:
        """Configure a parser whose subcommands are direct broker commands."""
        subcommands = parser.add_subparsers(dest="service_command", required=True)
        self.add_commands_to_subparsers(subcommands)

    def conda_subcommand(
        self,
        name: str,
        *,
        summary: str,
    ) -> CondaSubcommand:
        """Return a ``CondaSubcommand`` exposing this plugin's service group."""
        from conda.plugins.types import CondaSubcommand

        return CondaSubcommand(
            name=name,
            summary=summary,
            action=self.execute,
            configure_parser=self.configure_parser,
        )

    def add_commands_to_subparsers(self, subcommands) -> None:
        """Add direct broker commands to an existing subparser collection.

        Prefer ``configure_parser()`` or ``add_group_to_subparsers()`` for the
        standard ``services`` command group.
        """
        if "status" in self.commands:
            parser = subcommands.add_parser(
                "status",
                help="Show broker service status.",
            )
            self.add_common_options(parser)
            parser.add_argument(
                "services",
                nargs="*",
                type=self.service_argument,
                help="Services to inspect. Omit to inspect all plugin services.",
            )
            self.set_action(parser, "status")

        if "start" in self.commands:
            parser = subcommands.add_parser("start", help="Start broker services.")
            self.add_common_options(parser)
            parser.add_argument("services", nargs="*", type=self.service_argument)
            parser.add_argument(
                "--timeout",
                type=positive_float,
                default=None,
                help=(
                    "Seconds to wait for broker startup, or with --wait for each "
                    "service to become ready (default: 5, or 30 with --wait)."
                ),
            )
            parser.add_argument(
                "--wait",
                action="store_true",
                default=False,
                help="Wait until the services are ready.",
            )
            self.set_action(parser, "start")

        if "stop" in self.commands:
            parser = subcommands.add_parser("stop", help="Stop broker services.")
            self.add_common_options(parser)
            parser.add_argument("services", nargs="*", type=self.service_argument)
            self.set_action(parser, "stop")

        if "restart" in self.commands:
            parser = subcommands.add_parser("restart", help="Restart broker services.")
            self.add_common_options(parser)
            parser.add_argument("services", nargs="*", type=self.service_argument)
            parser.add_argument(
                "--timeout",
                type=positive_float,
                default=5.0,
                help="Seconds to wait for broker startup.",
            )
            self.set_action(parser, "restart")

        if "enable" in self.commands:
            parser = subcommands.add_parser(
                "enable",
                help="Enable broker services on broker start.",
            )
            self.add_common_options(parser)
            parser.add_argument("services", nargs="*", type=self.service_argument)
            parser.add_argument(
                "--start",
                action="store_true",
                default=False,
                help="Start the services now as well.",
            )
            self.set_action(parser, "enable")

        if "disable" in self.commands:
            parser = subcommands.add_parser(
                "disable",
                help="Disable broker services on broker start.",
            )
            self.add_common_options(parser)
            parser.add_argument("services", nargs="*", type=self.service_argument)
            parser.add_argument(
                "--stop",
                action="store_true",
                default=False,
                help="Stop the services now as well.",
            )
            self.set_action(parser, "disable")

        if "wait" in self.commands:
            parser = subcommands.add_parser(
                "wait",
                help="Wait for a broker service to become ready.",
            )
            self.add_common_options(parser)
            parser.add_argument("service", nargs="?", type=self.service_argument)
            parser.add_argument(
                "--timeout",
                type=positive_float,
                default=30.0,
                help="Seconds to wait for service readiness.",
            )
            parser.add_argument(
                "--start",
                action="store_true",
                default=False,
                help="Start the broker and service before waiting.",
            )
            self.set_action(parser, "wait")

        if "logs" in self.commands:
            parser = subcommands.add_parser("logs", help="Show broker service logs.")
            self.add_common_options(parser)
            parser.add_argument("service", nargs="?", type=self.service_argument)
            parser.add_argument(
                "--lines",
                type=positive_int,
                default=50,
                help="Number of recent lines to show (default: %(default)s).",
            )
            parser.add_argument(
                "--previous",
                action="store_true",
                default=False,
                help="Also read the rotated log file, SERVICE.log.1.",
            )
            parser.add_argument(
                "--follow",
                "-f",
                action="store_true",
                default=False,
                help="Keep printing lines as the service writes them.",
            )
            self.set_action(parser, "logs")

    def add_group_to_subparsers(
        self,
        subcommands,
        *,
        name: str = "services",
        help: str = "Manage broker services.",
        description: str | None = None,
    ) -> argparse.ArgumentParser:
        """Add broker commands under a named nested subcommand.

        This is the collision-free form for plugins that already own names such
        as ``status`` or ``start``. For example, mounting the default group
        creates commands like ``conda my-plugin services status``.
        """
        parser = subcommands.add_parser(name, help=help, description=description)
        parser.set_defaults(handler=self.execute)
        self.configure_commands_parser(parser)
        return parser

    def service_argument(self, value: str) -> str:
        if value not in self.services:
            choices = ", ".join(repr(service) for service in self.services)
            raise argparse.ArgumentTypeError(
                f"invalid choice: {value!r} (choose from {choices})"
            )
        return value

    def add_common_options(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--runtime-dir",
            type=Path,
            default=None,
            help="Override the conda-broker runtime directory.",
        )
        parser.add_argument(
            "--log-dir",
            type=Path,
            default=None,
            help="Override the conda-broker log directory.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON.",
        )

    def set_action(self, parser: argparse.ArgumentParser, action: str) -> None:
        parser.set_defaults(**{_ACTION_ATTR: action, "handler": self.execute})

    def execute(
        self,
        args: argparse.Namespace,
        *,
        console: Console | None = None,
    ) -> int:
        """Execute a scoped broker service command."""
        from .cli.services.common import BrokerConsole

        args.json = getattr(args, "json", False)
        return _BrokerServiceCommand(
            self, args, BrokerConsole(console), BrokerCLI(console)
        ).execute()


@dataclass
class _BrokerServiceCommand:
    """Execute broker commands within one plugin's service scope."""

    scope: BrokerServiceCommands
    args: argparse.Namespace
    output: BrokerConsole
    cli: BrokerCLI

    @property
    def broker(self) -> Broker:
        from .api import Broker
        from .paths import ServicePaths

        return Broker.current(
            ServicePaths.resolve(self.args.runtime_dir, self.args.log_dir)
        )

    @property
    def services(self) -> tuple[str, ...]:
        return self.scope.services

    @property
    def source(self) -> str:
        return self.scope.source

    def execute(self) -> int:
        action = getattr(self.args, _ACTION_ATTR, None)
        if action not in self.scope.commands:
            raise SystemExit("Choose a broker service command.")

        try:
            if action == "status":
                return self.status()
            if action == "stop":
                return self.stop()
            args = argparse.Namespace(**vars(self.args))
            args.subcmd = action
            if action in {"logs", "wait"}:
                args.service = self.selected_service()
            else:
                args.services = self.selected_services()
            return self.cli.execute(args)
        except (CondaBrokerError, OSError) as exc:
            return self.cli.fail(self.args, exc)

    def status(self) -> int:
        services = self.selected_services()
        payload = self.status_payload(services)
        self.output.emit(self.args, payload)
        return 0

    def stop(self) -> int:
        services = self.selected_services()
        payload = self.status_payload(services)
        known = [
            row["name"]
            for row in payload["services"]
            if row["state"] != "unknown-service"
        ]
        if known and self.broker.running():
            self.broker.stop_services(known)
            payload = self.status_payload(services)
        self.output.emit(self.args, payload)
        return 0

    def status_payload(
        self,
        services: tuple[str, ...],
    ) -> dict[str, Any]:
        with redirect_stdout(sys.stderr):
            payload = self.broker.status().to_dict()
        rows = [
            service
            for service in payload.get("services", [])
            if isinstance(service, dict) and service.get("name") in services
        ]
        found = {str(service.get("name")) for service in rows}
        for service in services:
            if service not in found:
                rows.append(self.missing_service_status(service))
        payload["services"] = rows
        return payload

    def missing_service_status(self, service: str) -> dict[str, Any]:
        return {
            "name": service,
            "summary": "",
            "source": self.source,
            "runtime": "",
            "enabled": False,
            "state": "unknown-service",
            "running": False,
            "pid": None,
            "exit_code": None,
            "started_at": None,
            "restart_count": 0,
            "health": "unknown",
            "ready": False,
            "endpoints": {},
        }

    def selected_services(self) -> tuple[str, ...]:
        services = tuple(getattr(self.args, "services", ()) or self.services)
        self.validate_selected_services(services)
        return services

    def selected_service(self) -> str:
        service = getattr(self.args, "service", None)
        if service is None:
            if len(self.services) == 1:
                return self.services[0]
            raise CondaBrokerError("Choose one broker service.")
        self.validate_selected_services((service,))
        return str(service)

    def validate_selected_services(self, services: tuple[str, ...]) -> None:
        invalid = sorted(set(services) - set(self.services))
        if invalid:
            raise CondaBrokerError(
                "Unknown broker service for this plugin: " + ", ".join(invalid)
            )
