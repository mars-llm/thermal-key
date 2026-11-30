"""Offline fleet monitoring transitions and transport guard."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from guardian import GuardianMiner, TargetMonitor, main
from thermal import CommandOutcome, CommandResult


def current(**overrides):
    stats = {"worklevel": 0, "workmode": 1, "hashrate": 10, "uptime": 100,
             "temp": 50, "fan_rpms": [2000], "fan_error": 0, "reject_rate": 0,
             "hw_errors": 0, "ping_ms": 10, "rssi": -50, "net_failures_total": 0}
    return "current", "mini3", {**stats, **overrides}


class GuardianTests(unittest.TestCase):
    def test_outage_reports_once_and_recovery_recalibrates(self):
        outage = ("unavailable", None, None)
        samples = iter([current()] * 4 + [outage, outage, current(hashrate=2, uptime=101)])
        monitor = TargetMonitor(1, lambda: next(samples))
        self.assertEqual(monitor.poll()["health"], "OK")
        self.assertIsNone(monitor.poll())
        self.assertIsNone(monitor.poll())
        self.assertEqual(monitor.poll()["baseline_state"], "tracking")
        unavailable = monitor.poll()
        self.assertEqual((unavailable["availability"], unavailable["health"]), ("unavailable", "UNKNOWN"))
        self.assertIsNone(monitor.poll())
        recovered = monitor.poll()
        self.assertEqual(recovered["previous_availability"], "unavailable")
        self.assertEqual(recovered["baseline_state"], "calibrating")
        self.assertEqual(recovered["issues"], [])

    def test_mode_change_and_restart_start_new_baselines(self):
        for change in ({"workmode": 2}, {"uptime": 1}):
            samples = iter([current()] * 4 + [current(hashrate=2, **change)])
            monitor = TargetMonitor(1, lambda: next(samples))
            for _ in range(4):
                monitor.poll()
            shifted = monitor.poll()
            self.assertEqual(shifted["baseline_state"], "calibrating")
            self.assertEqual(shifted["issues"], [])

    def test_incomplete_telemetry_preserves_warning_but_cannot_show_ok(self):
        samples = iter([current(temp=None), current(temp=None, reject_rate=10),
                        current(temp=None, reject_rate=11)])
        monitor = TargetMonitor(1, lambda: next(samples))
        unknown = monitor.poll()
        self.assertEqual(unknown["health"], "UNKNOWN")
        self.assertIn("temperature", unknown["missing_metrics"])
        warned = monitor.poll()
        self.assertEqual(warned["health"], "WARN")
        self.assertEqual(warned["issues"], [{"code": "reject_rate", "severity": "warning"}])
        self.assertIsNone(monitor.poll())

    def test_write_cannot_reach_transport_on_either_public_path(self):
        client = GuardianMiner("miner.invalid")
        with patch("thermal.socket.socket") as socket:
            for operation in (client.cmd, client.submit_command):
                for request in (("setpool", "value"), ("version", "extra"), ("ascset", "0,voltage,2500")):
                    with self.assertRaises(ValueError):
                        operation(*request)
            socket.assert_not_called()

    def test_snapshot_requires_confirmed_reads_and_keeps_only_normalized_data(self):
        client = GuardianMiner("miner.invalid")
        replies = [
            {"STATUS": [{"STATUS": "S"}], "VERSION": [{"PROD": "Avalon Mini 3", "DNA": "synthetic-marker"}]},
            {"STATUS": [{"STATUS": "S"}], "STATS": [{"MM ID0": "GHSavg[10000] WORKMODE[1]"}]},
            {"STATUS": [{"STATUS": "E"}], "SUMMARY": [{"Pool Rejected%": 1}]},
        ]
        with patch("thermal.Miner.submit_command", side_effect=map(CommandResult.from_response, replies)) as send:
            event = TargetMonitor(1, client.read_snapshot).poll()
        self.assertEqual(event["availability"], "current")
        self.assertEqual(event["health"], "UNKNOWN")
        self.assertIn("reject_rate", event["missing_metrics"])
        self.assertNotIn("synthetic-marker", json.dumps(event))
        self.assertEqual([call.args for call in send.call_args_list],
                         [("version", None), ("stats", None), ("summary", None)])

    def test_one_unavailable_target_does_not_hide_other_results(self):
        def replies(command, _parameter):
            return CommandResult(CommandOutcome.OUTCOME_UNKNOWN)

        with patch.object(GuardianMiner, "read_snapshot", side_effect=[("unavailable", None, None), current()]), \
                patch("thermal.Miner.submit_command", side_effect=replies) as send, redirect_stdout(io.StringIO()) as out:
            status = main(["--host", "first.invalid", "--host", "second.invalid", "--host", "first.invalid", "--once"])
        self.assertEqual(status, 1)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([event["target"] for event in events], [1, 2])
        self.assertEqual({event["availability"] for event in events}, {"current", "unavailable"})
        self.assertNotIn(".invalid", out.getvalue())
        send.assert_not_called()
