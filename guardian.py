"""Read-only fleet health transitions for explicitly configured Avalon miners."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time
from types import MappingProxyType

if __package__:
    from .telemetry import SCHEMA_VERSION as TELEMETRY_SCHEMA_VERSION
    from .telemetry import _integer, _number
    from .thermal import (HealthTracker, Miner, _extract_reject_rate, _first_dict_entry,
                          _valid_response_status, device_key_from_product, summarize_firmware_diagnostics,
                          utc_timestamp)
else:
    from telemetry import SCHEMA_VERSION as TELEMETRY_SCHEMA_VERSION
    from telemetry import _integer, _number
    from thermal import (HealthTracker, Miner, _extract_reject_rate, _first_dict_entry,
                         _valid_response_status, device_key_from_product, summarize_firmware_diagnostics,
                         utc_timestamp)


SCHEMA_VERSION = 1
AVAILABILITY = frozenset({"current", "unavailable", "unsupported", "paused"})
SUPPORTED_MODELS = frozenset({"mini3", "nano3s", "q"})

ISSUE_METRICS = MappingProxyType({
    "fan_error": "fan_error",
    "fan_imbalance": "fan_rpms",
    "fan_stopped": "fan_rpms",
    "hardware_errors": "hardware_errors",
    "hashrate_drift": "hashrate",
    "latency": "latency",
    "network_failures": "network_failures",
    "reject_rate": "reject_rate",
    "rssi": "rssi",
    "temperature": "temperature",
})


class GuardianMiner(Miner):
    """Allow only the exact queries used by the existing status parser."""

    READS = frozenset({
        ("version", None), ("summary", None), ("stats", None), ("estats", None), ("devs", None),
        ("ascset", "0,voltage"), ("ascset", "0,work_mode_lvl,get"),
        ("ascset", "0,workmode,get"), ("ascset", "0,worklevel,get"),
    })

    def submit_command(self, command, param=None):
        if (command, param) not in self.READS:
            raise ValueError("Guardian accepts only its telemetry requests")
        return super().submit_command(command, param)

    def cmd(self, command, param=None):
        result = self.submit_command(command, param).response
        if isinstance(result, dict) and _valid_response_status(result, required=True):
            return result
        return None

    def read_snapshot(self):
        version = _first_dict_entry(self.cmd("version"), "VERSION")
        if not version:
            return "unavailable", None, None
        product = next((version.get(key) for key in ("PROD", "MODEL", "Model")
                        if isinstance(version.get(key), str) and version[key]), "")
        model = device_key_from_product(product)
        if model == "unknown":
            return "unsupported", None, None
        # parse_stats uses these dictionaries for telemetry, not device identity.
        stats = self.parse_stats(model, version_entry={"PROD": product})
        return ("current" if stats else "unavailable"), model, stats


@dataclass(frozen=True)
class GuardianState:
    availability: str
    model: str = ""
    health: str = "UNKNOWN"
    baseline: str = ""
    issues: tuple = ()
    missing: tuple = ()
    unassessed: tuple = ()
    assessment_scope: str = ""


class GuardianMonitor:
    """Track a single target without performing I/O. Feed accepted observations serially."""

    def __init__(self, target, *, clock=None):
        self.target = target
        self.health = HealthTracker()
        self.state = None
        self._last_observed = None
        self._last_request_started = None
        self._invalidated_at = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._diagnostics = None

    def _update(self, availability, model=None, stats=None, *, observed_at=None, started_at=None):
        request_started = started_at or observed_at
        if request_started is not None:
            # A late reply can have a newer completion timestamp than a newer poll.
            if ((self._last_request_started is not None and request_started <= self._last_request_started)
                    or (observed_at is not None and self._last_observed is not None and observed_at <= self._last_observed)
                    or (self._invalidated_at is not None and request_started <= self._invalidated_at)):
                return None
            self._last_request_started = request_started
        model = model if model in SUPPORTED_MODELS else ""
        if availability == "current" and not stats:
            availability = "unavailable"
        if availability == "current" and not model:
            availability = "unsupported"
        if availability != "current":
            self._diagnostics = None
            if self.state is not None and self.state.availability == "current":
                self.health = HealthTracker()
            now = self._clock()
            self._invalidated_at = max(now, self._invalidated_at or now)
            state = GuardianState(availability, model)
        else:
            observed_at = observed_at or self._clock()
            self._last_observed = observed_at
            if request_started is None:
                self._last_request_started = observed_at
            if self.state is not None and self.state.model != model:
                self.health = HealthTracker()
            # Legacy providers may still supply a sum of Q NETFAIL slots.
            safe_stats = {**stats, "net_failures_total": None} if model == "q" else stats
            self._diagnostics = summarize_firmware_diagnostics(safe_stats)
            health = self.health.evaluate(safe_stats, device_key=model)
            state = GuardianState(
                "current", model, health["status"], health["baseline_state"],
                tuple(sorted((issue["code"], issue["severity"]) for issue in health["issues"])),
                tuple(sorted(health["missing_metrics"])),
                tuple(sorted(health["unassessed_metrics"])), health["assessment_scope"],
            )
        if state == self.state:
            return None
        previous = self.state
        self.state = state
        return {
            **self.snapshot(),
            "timestamp": utc_timestamp(),
            "previous_availability": previous.availability if previous else None,
            "previous_health": previous.health if previous else None,
        }

    def _validate_time(self, value):
        if (not isinstance(value, datetime) or value.utcoffset() is None or value > self._clock()):
            raise ValueError("Guardian observation requires a valid, non-future timestamp with timezone")
        return value.astimezone(timezone.utc)

    def observe(self, availability, model=None, stats=None, *, started_at=None):
        """Consume a reading or a gate change; async readers pass their request start."""
        if not isinstance(availability, str) or availability not in AVAILABILITY:
            raise ValueError("Invalid Guardian availability")
        if model is not None and not isinstance(model, str):
            raise ValueError("Invalid Guardian model")
        if availability == "current" and not isinstance(stats, dict):
            raise ValueError("Current Guardian observation requires normalized stats")
        if started_at is not None:
            started_at = self._validate_time(started_at)
        return self._update(availability, model, stats, observed_at=started_at)

    def observe_telemetry(self, snapshot, *, started_at=None):
        """Consume a v1 telemetry.py snapshot without a second device request."""
        if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
                or snapshot["schema_version"] != TELEMETRY_SCHEMA_VERSION
                or not isinstance(snapshot.get("metrics"), dict)):
            raise ValueError("Expected a v1 Thermal Key telemetry snapshot")
        try:
            stamp = snapshot["observed_at"]
            if stamp.endswith("Z"):
                stamp = stamp[:-1] + "+00:00"
            observed = self._validate_time(datetime.fromisoformat(stamp))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ValueError("Telemetry observation requires a valid, non-future timestamp with timezone") from None
        if started_at is not None:
            started_at = self._validate_time(started_at)
            if started_at > observed:
                raise ValueError("Guardian observation cannot precede its request")
        if snapshot.get("model") != "Avalon Q":
            return self._update("unsupported", observed_at=observed, started_at=started_at)

        metrics = snapshot["metrics"]
        diagnostics = snapshot.get("diagnostics")
        diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
        target = _number(diagnostics.get("target_temperature_c"), minimum=1, maximum=200)
        netfail_format = diagnostics.get("netfail_format")
        minutes = _number(metrics.get("uptime_minutes"))
        mode = metrics.get("work_mode")
        stats = {
            "hashrate": _number(metrics.get("hashrate_th_s")),
            "uptime": round(minutes * 60) if minutes is not None else None,
            "workmode": {"Eco": 0, "Standard": 1, "Super": 2}.get(mode) if isinstance(mode, str) else None,
            "temp_max": _number(metrics.get("asic_max_temperature_c"), minimum=1, maximum=150),
            "temp_avg": _number(metrics.get("asic_average_temperature_c"), minimum=1, maximum=150),
            "target_temp": target,
            "target_temp_reference": "unverified" if target is not None else None,
            "netfail_format": netfail_format if netfail_format in ("unverified", "malformed") else "missing",
            "pf_count": _integer(diagnostics.get("reported_pf_count"), maximum=0xFFFFFFFF),
            "fan_rpms": [_integer(metrics.get(f"fan_{index}_rpm"), maximum=30000) for index in range(1, 5)],
            "fan_pct": _number(metrics.get("fan_speed_percent"), maximum=100),
            "fan_error": _integer(metrics.get("fan_error"), maximum=65535),
            "rssi": _integer(metrics.get("wifi_rssi_dbm"), minimum=-127, maximum=-1),
            "ping_ms": _integer(metrics.get("pool_latency_ms"), minimum=1, maximum=65535),
            "hw_errors": _integer(metrics.get("hardware_errors")),
            # These are lifetime pool share counts, not interval rates.
            "reject_rate": _extract_reject_rate({"Accepted": _integer(metrics.get("accepted_shares")),
                                               "Rejected": _integer(metrics.get("rejected_shares"))}),
        }
        return self._update("current", "q", stats, observed_at=observed, started_at=started_at)

    def snapshot(self):
        """Return current state even if the last observation emitted no transition."""
        state = self.state or GuardianState("unavailable")
        return {
            "schema_version": SCHEMA_VERSION, "target": self.target,
            "availability": state.availability, "model": state.model or None, "health": state.health,
            "observed_at": self._last_observed.isoformat() if state.availability == "current" else None,
            "baseline_state": state.baseline or None, "missing_metrics": list(state.missing),
            "unassessed_metrics": list(state.unassessed), "assessment_scope": state.assessment_scope or None,
            "issues": [{"code": code, "severity": level} for code, level in state.issues],
            "diagnostics": dict(self._diagnostics) if self._diagnostics is not None else None,
        }


class TargetMonitor(GuardianMonitor):
    def __init__(self, target, read_snapshot):
        super().__init__(target)
        self.read_snapshot = read_snapshot

    def poll(self):
        started_at = self._clock()
        return self.observe(*self.read_snapshot(), started_at=started_at)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    configure_cli(parser)
    return run_cli(parser.parse_args(argv), parser)


def configure_cli(parser):
    parser.add_argument("--host", action="append", required=True, help="Miner host; repeat for each target")
    parser.add_argument("--port", type=int, default=4028)
    parser.add_argument("--timeout", type=float, default=3, help="Seconds per telemetry request")
    parser.add_argument("--interval", type=int, default=15, help="Seconds between rounds")
    parser.add_argument("--once", action="store_true", help="Poll each target once and exit")


def run_cli(args, parser):
    if not (1 <= args.port <= 65535 and 0 < args.timeout <= 10 and args.interval >= 1):
        parser.error("require port 1-65535, timeout >0 and <=10, and interval >=1")
    hosts = tuple(dict.fromkeys(host.strip() for host in args.host))
    if any(not host or any(char.isspace() or char in ",/" for char in host) for host in hosts):
        parser.error("each --host must be a single hostname or address")
    monitors = [TargetMonitor(index, GuardianMiner(host, args.port, timeout=args.timeout).read_snapshot)
                for index, host in enumerate(hosts, start=1)]
    try:
        with ThreadPoolExecutor(max_workers=min(len(monitors), 8)) as executor:
            while True:
                for event in executor.map(TargetMonitor.poll, monitors):
                    if event is not None:
                        print(json.dumps(event), flush=True)
                if args.once:
                    return int(any(monitor.state.availability != "current" for monitor in monitors))
                time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
