"""Read-only fleet health transitions for explicitly configured Avalon miners."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import time

if __package__:
    from .thermal import (HealthTracker, Miner, _first_dict_entry, _valid_response_status,
                          device_key_from_product, utc_timestamp)
else:
    from thermal import (HealthTracker, Miner, _first_dict_entry, _valid_response_status,
                         device_key_from_product, utc_timestamp)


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


class TargetMonitor:
    def __init__(self, target, read_snapshot):
        self.target = target
        self.read_snapshot = read_snapshot
        self.health = HealthTracker()
        self.state = None

    def poll(self):
        availability, model, stats = self.read_snapshot()
        if availability != "current" or not stats:
            if self.state is not None and self.state.availability == "current":
                self.health = HealthTracker()
            state = GuardianState("unsupported" if availability == "unsupported" else "unavailable", model or "")
        else:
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
            "schema_version": 1, "timestamp": utc_timestamp(), "target": self.target,
            "availability": state.availability, "previous_availability": previous.availability if previous else None,
            "model": state.model or None, "health": state.health, "previous_health": previous.health if previous else None,
            "baseline_state": state.baseline or None, "missing_metrics": state.missing,
            "issues": [{"code": code, "severity": level} for code, level in state.issues],
        }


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
