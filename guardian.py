"""Read-only fleet health transitions for explicitly configured Avalon miners."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time

if __package__:
    from .telemetry import SCHEMA_VERSION as TELEMETRY_SCHEMA_VERSION
    from .telemetry import _integer, _number
    from .thermal import (HealthTracker, Miner, _extract_reject_rate, _first_dict_entry,
                          _valid_response_status, device_key_from_product, utc_timestamp)
else:
    from telemetry import SCHEMA_VERSION as TELEMETRY_SCHEMA_VERSION
    from telemetry import _integer, _number
    from thermal import (HealthTracker, Miner, _extract_reject_rate, _first_dict_entry,
                         _valid_response_status, device_key_from_product, utc_timestamp)


SCHEMA_VERSION = 1
AVAILABILITY = frozenset({"current", "unavailable", "unsupported", "paused"})
SUPPORTED_MODELS = frozenset({"mini3", "nano3s", "q"})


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


class GuardianMonitor:
    """Track a single target without performing I/O. Feed accepted observations serially."""

    def __init__(self, target):
        self.target = target
        self.health = HealthTracker()
        self.state = None
        self._last_observed = None

    def _update(self, availability, model=None, stats=None, *, observed_at=None):
        model = model if model in SUPPORTED_MODELS else ""
        if availability != "current" or not stats:
            if self.state is not None and self.state.availability == "current":
                self.health = HealthTracker()
            state = GuardianState(availability if availability != "current" else "unavailable", model)
        else:
            if not model:
                return self._update("unsupported")
            observed_at = observed_at or datetime.now(timezone.utc)
            if self._last_observed is not None and observed_at <= self._last_observed:
                return None
            self._last_observed = observed_at
            if self.state is not None and self.state.model != model:
                self.health = HealthTracker()
            health = self.health.evaluate(stats)
            state = GuardianState(
                "current", model, health["status"], health["baseline_state"],
                tuple(sorted((issue["code"], issue["severity"]) for issue in health["issues"])),
                tuple(sorted(health["missing_metrics"])),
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

    def observe(self, availability, model=None, stats=None):
        """Consume a GuardianMiner reading or mark a target paused/unavailable."""
        if not isinstance(availability, str) or availability not in AVAILABILITY:
            raise ValueError("Invalid Guardian availability")
        if model is not None and not isinstance(model, str):
            raise ValueError("Invalid Guardian model")
        if availability == "current" and not isinstance(stats, dict):
            raise ValueError("Current Guardian observation requires normalized stats")
        return self._update(availability, model, stats)

    def observe_telemetry(self, snapshot):
        """Consume a v1 telemetry.py snapshot without a second device request."""
        if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
                or snapshot["schema_version"] != TELEMETRY_SCHEMA_VERSION
                or not isinstance(snapshot.get("metrics"), dict)):
            raise ValueError("Expected a v1 Thermal Key telemetry snapshot")
        if snapshot.get("model") != "Avalon Q":
            return self._update("unsupported")
        try:
            stamp = snapshot["observed_at"]
            if stamp.endswith("Z"):
                stamp = stamp[:-1] + "+00:00"
            observed = datetime.fromisoformat(stamp)
            if observed.utcoffset() is None or observed > datetime.now(timezone.utc):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ValueError("Telemetry observation requires a valid, non-future timestamp with timezone") from None

        metrics = snapshot["metrics"]
        minutes = _number(metrics.get("uptime_minutes"))
        mode = metrics.get("work_mode")
        stats = {
            "hashrate": _number(metrics.get("hashrate_th_s")),
            "uptime": round(minutes * 60) if minutes is not None else None,
            "workmode": {"Eco": 0, "Standard": 1, "Super": 2}.get(mode) if isinstance(mode, str) else None,
            "temp_max": _number(metrics.get("asic_max_temperature_c"), minimum=1, maximum=150),
            "temp": _number(metrics.get("asic_average_temperature_c"), minimum=1, maximum=150),
            "fan_rpms": [_integer(metrics.get(f"fan_{index}_rpm"), maximum=30000) for index in range(1, 5)],
            "fan_error": _integer(metrics.get("fan_error"), maximum=65535),
            "hw_errors": _integer(metrics.get("hardware_errors")),
            # These are lifetime pool share counts, not interval rates.
            "reject_rate": _extract_reject_rate({"Accepted": _integer(metrics.get("accepted_shares")),
                                               "Rejected": _integer(metrics.get("rejected_shares"))}),
        }
        return self._update("current", "q", stats, observed_at=observed.astimezone(timezone.utc))

    def snapshot(self):
        """Return current state even if the last observation emitted no transition."""
        state = self.state or GuardianState("unavailable")
        return {
            "schema_version": SCHEMA_VERSION, "target": self.target,
            "availability": state.availability, "model": state.model or None, "health": state.health,
            "observed_at": self._last_observed.isoformat() if state.availability == "current" else None,
            "baseline_state": state.baseline or None, "missing_metrics": list(state.missing),
            "issues": [{"code": code, "severity": level} for code, level in state.issues],
        }


class TargetMonitor(GuardianMonitor):
    def __init__(self, target, read_snapshot):
        super().__init__(target)
        self.read_snapshot = read_snapshot

    def poll(self):
        return self.observe(*self.read_snapshot())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", action="append", required=True, help="Miner host; repeat for each target")
    parser.add_argument("--port", type=int, default=4028)
    parser.add_argument("--timeout", type=float, default=3, help="Seconds per telemetry request")
    parser.add_argument("--interval", type=int, default=15, help="Seconds between rounds")
    parser.add_argument("--once", action="store_true", help="Poll each target once and exit")
    args = parser.parse_args(argv)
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
