"""Read-only beta client for the Mujina v0 miner snapshot."""

import argparse
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address, ip_network
import json
import math
import re
import sys

if __package__:
    from .telemetry import TelemetryError
else:
    from telemetry import TelemetryError


SCHEMA_VERSION = 1
DEFAULT_PORT = 7785
SNAPSHOT_PATH = "/api/v0/miner"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_U64 = (1 << 64) - 1
MAX_F32 = 3.4028234663852886e38
PRIVATE_NETWORKS = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


def _local_ip(host):
    # Accept literal addresses only: no DNS lookups, URLs, or scope identifiers.
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ip_address(host) if isinstance(host, str) and "%" not in host else None
    except ValueError:
        address = None
    if address is None or not (address.is_loopback or any(address in net for net in PRIVATE_NETWORKS)):
        raise ValueError("Mujina host must be localhost or a private IP address")
    return str(address)


def _u64(value):
    return _unsigned(value, MAX_U64)


def _number(value, low=-MAX_F32, high=MAX_F32):
    if type(value) not in (int, float) or not low <= value <= high:
        return None
    return value if math.isfinite(value) else None


def _unsigned(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else None


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate snapshot field")
    return result


def _rows(payload, key):
    rows = payload.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TelemetryError(f"Invalid Mujina {key} section")
    return rows


def _model(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,63}", value):
        return value
    return None


def _board_snapshot(board, index):
    return {
        "index": index,
        "model": _model(board.get("model")),
        "fans": [
            {
                "rpm": _unsigned(fan.get("rpm"), 0xFFFFFFFF),
                "percent": _unsigned(fan.get("percent"), 100),
                "target_percent": _unsigned(fan.get("target_percent"), 100),
            }
            for fan in _rows(board, "fans")
        ],
        "temperatures_c": [_number(sensor.get("temperature_c"), -273.15)
                           for sensor in _rows(board, "temperatures")],
        "power_measurements": [
            {
                "voltage_v": _number(point.get("voltage_v")),
                "current_a": _number(point.get("current_a")),
                "power_w": _number(point.get("power_w")),
            }
            for point in _rows(board, "powers")
        ],
    }


def normalize_snapshot(payload):
    """Normalize the v0 contract without exporting source URLs, names, or serials."""
    if not isinstance(payload, dict) or type(payload.get("paused")) is not bool:
        raise TelemetryError("Invalid Mujina miner snapshot")
    uptime = _u64(payload.get("uptime_secs"))
    hashrate = _u64(payload.get("hashrate"))
    shares = _u64(payload.get("shares_submitted"))
    if any(value is None for value in (uptime, hashrate, shares)):
        raise TelemetryError("Invalid Mujina miner counters")
    boards = [_board_snapshot(board, index) for index, board in enumerate(_rows(payload, "boards"), start=1)]
    _rows(payload, "sources")  # Validate the contract but do not export URLs or names.
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "backend": "mujina",
        "api_version": "v0",
        "metrics": {
            "hashrate_th_s": hashrate / 10**12,
            "uptime_minutes": uptime / 60,
            "paused": payload["paused"],
            "shares_submitted": shares,
        },
        "boards": boards,
    }


class MujinaTelemetryClient:
    def __init__(self, host="127.0.0.1", port=DEFAULT_PORT, timeout=3):
        self._host = _local_ip(host)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid Mujina port")
        if type(timeout) not in (int, float) or not 0 < timeout <= 10:
            raise ValueError("Mujina timeout must be between zero and ten seconds")
        self._port = port
        self._timeout = timeout

    def read_snapshot(self):
        # Direct HTTPConnection has no proxy lookup, redirect handling, or retries.
        connection = HTTPConnection(self._host, self._port, timeout=self._timeout)
        response = None
        try:
            connection.request("GET", SNAPSHOT_PATH, headers={"Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise TelemetryError("Mujina did not return a snapshot")
            media_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                raise TelemetryError("Mujina did not return JSON")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise TelemetryError("Mujina snapshot exceeds the size limit")
            return normalize_snapshot(json.loads(raw, object_pairs_hook=_unique_object))
        except (OSError, HTTPException, ValueError, RecursionError):
            raise TelemetryError("Mujina snapshot request failed") from None
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=3, help="Socket timeout in seconds")
    args = parser.parse_args(argv)
    try:
        snapshot = MujinaTelemetryClient(args.host, args.port, args.timeout).read_snapshot()
        print(json.dumps(snapshot, allow_nan=False))
    except (TelemetryError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
