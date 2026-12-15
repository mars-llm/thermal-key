"""Bounded, read-only Avalon telemetry for monitoring consumers."""

import argparse
from datetime import datetime, timezone
import json
import math
import re
import sys

if __package__:
    from .thermal import (Miner, _valid_response_status, device_key_from_product, firmware_diagnostics,
                          mode_name, summarize_firmware_diagnostics)
else:
    from thermal import (Miner, _valid_response_status, device_key_from_product, firmware_diagnostics,
                         mode_name, summarize_firmware_diagnostics)

SCHEMA_VERSION = 1
CLIENT_VERSION = "1.0.0"


class TelemetryError(Exception):
    """The device did not provide a usable current snapshot."""


class ReadOnlyMiner(Miner):
    @staticmethod
    def _require_telemetry_read(command, param):
        if command not in {"version", "litestats", "summary"} or param is not None:
            raise TelemetryError("Unsupported telemetry command")

    def cmd(self, command, param=None):
        self._require_telemetry_read(command, param)
        return super().cmd(command)

    def submit_command(self, command, param=None):
        self._require_telemetry_read(command, param)
        return super().submit_command(command)


def _entry(response, section):
    if not isinstance(response, dict):
        raise TelemetryError("Telemetry request failed")
    statuses = response.get("STATUS")
    if not isinstance(statuses, list) or not statuses or any(
        not isinstance(row, dict) or row.get("STATUS") not in ("S", "I") for row in statuses
    ):
        raise TelemetryError("Device did not confirm telemetry response")
    rows = response.get(section)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise TelemetryError("Invalid telemetry section")
    return rows[0]


def _number(value, minimum=0, maximum=1e15):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) and minimum <= result <= maximum else None


def _integer(value, minimum=0, maximum=1e15):
    number = _number(value, minimum, maximum)
    return int(number) if number is not None and number.is_integer() else None


def _version(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,80}", value) else None


def _stats_text(stats):
    row = _entry(stats, "STATS")
    text = row.get("MM ID0:Summary") or row.get("MM ID0")
    if not isinstance(text, str) or not text or len(text) > 65536:
        raise TelemetryError("Invalid telemetry stats")
    return text


def _stats_field(text, key):
    matches = re.findall(r"(?<![A-Za-z0-9_])" + re.escape(key) + r"\[([^\]]*)\]", text)
    return matches[0].strip() if len(matches) == 1 else None


NANO3S_OPERATING_STATES = {
    "0": "Initializing", "1": "Working", "2": "Standby", "3": "Idle", "4": "Fault",
}


def nano3s_operating_metrics(stats):
    """Decode the Nano 3S compact read; its STATE enum differs from the Q's."""
    try:
        text = _stats_text(stats)
    except TelemetryError:
        text = ""  # Optional read; keep valid hashrate and pool telemetry.
    mode = _stats_field(text, "MODE")
    return {
        "work_mode": mode_name(int(mode), "nano3s") if mode in ("0", "1", "2") else None,
        "operating_state": NANO3S_OPERATING_STATES.get(_stats_field(text, "STATE")),
        "inlet_temperature_c": _number(_stats_field(text, "ITemp"), -40, 150),
    }


def mini3_operating_metrics(stats):
    """Decode the Mini 3 board row from a confirmed, detailed stats reply."""
    if not isinstance(stats, dict) or not _valid_response_status(stats, required=True):
        raise TelemetryError("Avalon Mini 3 status request failed")
    rows = stats.get("STATS")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TelemetryError("Invalid Avalon Mini 3 status section")
    boards = [row for row in rows if "MM ID0" in row or "MM ID0:Summary" in row]
    if len(boards) != 1:
        raise TelemetryError("Missing or ambiguous Avalon Mini 3 board data")
    text = boards[0].get("MM ID0", boards[0].get("MM ID0:Summary"))
    if not isinstance(text, str) or not text.strip() or len(text) > 65536:
        raise TelemetryError("Invalid Avalon Mini 3 board data")

    mode = _stats_field(text, "WORKMODE")

    def asic_temperature(key):
        value = _number(_stats_field(text, key), maximum=150)
        return value if value is not None and value > 0 else None  # Zero in Night is not a reading.

    return {
        "work_mode": mode_name(int(mode), "mini3") if mode in ("0", "1", "2") else None,
        "inlet_temperature_c": _number(_stats_field(text, "ITemp"), -40, 150),
        "asic_average_temperature_c": asic_temperature("TAvg"),
        "asic_max_temperature_c": asic_temperature("TMax"),
    }


def normalize_snapshot(version, stats, summary):
    """Normalize three confirmed responses without exposing raw response objects."""
    ver = _entry(version, "VERSION")
    product = ver.get("PROD") or ver.get("MODEL")
    if not isinstance(product, str) or device_key_from_product(product) != "q":
        raise TelemetryError("Unsupported telemetry model")
    text = _stats_text(stats)
    totals = _entry(summary, "SUMMARY")

    def field(key):
        return _stats_field(text, key)

    def temperature(key, chip=False):
        value = _number(field(key), -40, 150)
        return None if chip and value is not None and value <= 0 else value

    hashrate = _number(totals.get("MHS av"))
    recent = _number(totals.get("MHS 5s"))
    elapsed = _number(totals.get("Elapsed"))
    if hashrate is None or elapsed is None:
        raise TelemetryError("Missing summary measurements")
    mode = _integer(field("WORKMODE"), maximum=2)
    state = _integer(field("STATE"), maximum=3)
    metrics = {
        "hashrate_th_s": hashrate / 1_000_000,
        # The lifetime average stays positive after hashing stops.
        "hashrate_5s_th_s": recent / 1_000_000 if recent is not None else None,
        "device_epoch": _integer(summary["STATUS"][0].get("When")),
        "soft_off_epoch": _integer(field("SoftOffTime")),
        "soft_on_epoch": _integer(field("SoftOnTime")),
        "soft_off_reason": _integer(field("SoftOFF")),
        "instant_gh_s": _number(field("GHSspd")),
        "work_total_mh": _number(totals.get("Total MH")),
        "uptime_minutes": elapsed / 60,
        "inlet_temperature_c": temperature("ITemp"),
        "board_inlet_temperature_c": temperature("HBITemp", chip=True),
        "board_outlet_temperature_c": temperature("HBOTemp", chip=True),
        "asic_average_temperature_c": temperature("TAvg", chip=True),
        "asic_max_temperature_c": temperature("TMax", chip=True),
        "fan_speed_percent": _number((field("FanR") or "").rstrip("%"), maximum=100),
        "fan_error": _integer(field("FanErr"), maximum=65535),
        "wifi_rssi_dbm": _integer(field("RSSI"), minimum=-127, maximum=-1),
        "pool_latency_ms": _integer(field("PING"), minimum=1, maximum=65535),
        "work_mode": mode_name(mode, "q") if mode is not None else None,
        "operating_state": {0: "Initializing", 1: "Working", 2: "Standby", 3: "Fault"}.get(state),
        "accepted_shares": _integer(totals.get("Accepted")),
        "rejected_shares": _integer(totals.get("Rejected")),
        "hardware_errors": _integer(totals.get("Hardware Errors")),
    }
    for index in range(1, 5):
        metrics[f"fan_{index}_rpm"] = _integer(field(f"Fan{index}"), maximum=30000)
    diagnostic_fields = firmware_diagnostics(text, "q")
    diagnostics = {}
    if (diagnostic_fields["netfail_format"] != "missing" or diagnostic_fields["target_temp"] is not None
            or diagnostic_fields["pf_count"] is not None):
        diagnostics["diagnostics"] = summarize_firmware_diagnostics(diagnostic_fields)
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "model": "Avalon Q",
        "firmware_version": _version(ver.get("LVERSION")),
        "api_version": _version(ver.get("API")),
        "metrics": metrics,
        **diagnostics,
    }


class QTelemetryClient:
    def __init__(self, host, port=4028, timeout=3):
        if not isinstance(host, str) or not host.strip() or any(c.isspace() for c in host):
            raise ValueError("A single telemetry host is required")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid telemetry port")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 10:
            raise ValueError("Telemetry timeout must be between zero and ten seconds")
        self.miner = ReadOnlyMiner(host, port, timeout=timeout, retries=0)

    def read_snapshot(self):
        version = self.miner.cmd("version")
        ver = _entry(version, "VERSION")
        product = ver.get("PROD") or ver.get("MODEL")
        if not isinstance(product, str) or device_key_from_product(product) != "q":
            raise TelemetryError("Unsupported telemetry model")
        stats = self.miner.cmd("litestats")
        _entry(stats, "STATS")
        summary = self.miner.cmd("summary")
        return normalize_snapshot(version, stats, summary)


def main():
    parser = argparse.ArgumentParser(description="Read an Avalon Q telemetry snapshot as JSON")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=4028)
    parser.add_argument("--timeout", type=float, default=3)
    args = parser.parse_args()
    try:
        print(json.dumps(QTelemetryClient(args.host, args.port, args.timeout).read_snapshot(), allow_nan=False))
    except (TelemetryError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
