"""Unified entry point for Avalon control and miner telemetry."""

import argparse
from dataclasses import dataclass
import json
import sys

import guardian
import mujina_telemetry
import telemetry
import thermal

from .access import resolve_avalon_password
from . import nano3s


@dataclass(frozen=True)
class TelemetryBackend:
    client: type
    port: int
    default_host: str = ""


BACKENDS = {
    "avalon-q": TelemetryBackend(telemetry.QTelemetryClient, 4028),
    "mujina": TelemetryBackend(mujina_telemetry.MujinaTelemetryClient, mujina_telemetry.DEFAULT_PORT, "127.0.0.1"),
}


class ThermalKeyParser(argparse.ArgumentParser):
    def error(self, message):
        # Don't echo an obsolete positional password pasted after `auth`.
        if message.startswith("unrecognized arguments:"):
            message = "unrecognized arguments (see --help)"
        super().error(message)


def _snapshot(args):
    backend = BACKENDS[args.backend]
    host = args.host if args.host is not None else backend.default_host
    if not host:
        args.command_parser.error("--host is required for Avalon Q telemetry")
    try:
        client = backend.client(host, backend.port if args.port is None else args.port, args.timeout)
        print(json.dumps(client.read_snapshot(), allow_nan=False))
    except (telemetry.TelemetryError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def _run_avalon(args):
    return thermal.run_cli(args, args.command_parser, resolve_password=resolve_avalon_password)


def _run_guardian(args):
    return guardian.run_cli(args, args.command_parser)


def main(argv=None):
    parser = ThermalKeyParser(prog="thermal-key", description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    avalon = commands.add_parser("avalon", help="Avalon status, watch, and controls")
    thermal.configure_cli(avalon, legacy_password=False)
    avalon.set_defaults(handler=_run_avalon, command_parser=avalon)

    nano = commands.add_parser("nano3s", help="Nano 3S capabilities and verified operator settings")
    nano3s.configure_cli(nano)
    nano.set_defaults(handler=nano3s.run_cli)

    snapshot = commands.add_parser("telemetry", help="One read-only JSON snapshot")
    snapshot.add_argument("--backend", choices=tuple(BACKENDS), required=True)
    snapshot.add_argument("--host")
    snapshot.add_argument("--port", type=int)
    snapshot.add_argument("--timeout", type=float, default=3)
    snapshot.set_defaults(handler=_snapshot, command_parser=snapshot)

    fleet = commands.add_parser("guardian", help="Read-only Avalon fleet transitions")
    guardian.configure_cli(fleet)
    fleet.set_defaults(handler=_run_guardian, command_parser=fleet)
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    return args.handler(args)
