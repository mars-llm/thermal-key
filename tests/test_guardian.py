"""Offline fleet monitoring transitions and transport guard."""

import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from guardian import ISSUE_METRICS, GuardianMiner, GuardianMonitor, TargetMonitor, main
from thermal import HEALTH_SCORE_PENALTIES, CommandOutcome, CommandResult, evaluate_health


def current(**overrides):
    stats = {"worklevel": 0, "workmode": 1, "hashrate": 10, "uptime": 100,
             "temp": 50, "fan_rpms": [2000], "fan_error": 0, "reject_rate": 0,
             "hw_errors": 0, "ping_ms": 10, "rssi": -50, "net_failures_total": 0}
    return "current", "mini3", {**stats, **overrides}


def q_snapshot(second, **overrides):
    return {
        "schema_version": 1, "model": "Avalon Q", "observed_at": f"2026-01-01T00:00:{second:02d}Z",
        "metrics": {"hashrate_th_s": 50, "uptime_minutes": 10, "work_mode": "Standard",
                    "asic_max_temperature_c": 70, "fan_error": 0, "hardware_errors": 0,
                    "accepted_shares": 100, "rejected_shares": 0,
                    **{f"fan_{index}_rpm": 2000 for index in range(1, 5)}, **overrides},
    }


class GuardianTests(unittest.TestCase):
    def test_readonly_consumer_uses_existing_q_telemetry_without_network(self):
        monitor = GuardianMonitor("unit_q")
        with patch("thermal.socket.socket") as socket:
            first = monitor.observe_telemetry(q_snapshot(1))
            self.assertIsNone(monitor.observe_telemetry(q_snapshot(2)))
            socket.assert_not_called()
        state = monitor.snapshot()
        self.assertEqual(first["target"], "unit_q")
        self.assertEqual(state["availability"], "current")
        self.assertEqual(state["health"], "UNKNOWN")
        self.assertEqual(state["observed_at"], "2026-01-01T00:00:02+00:00")
        self.assertEqual(state["missing_metrics"], ["latency"])
        self.assertEqual(state["unassessed_metrics"], ["network_failures", "rssi"])
        self.assertEqual(state["assessment_scope"], "operational")
        self.assertEqual(state["issues"], [])
        state["missing_metrics"].clear()
        self.assertIn("latency", monitor.snapshot()["missing_metrics"])

    def test_duplicate_or_older_q_snapshot_cannot_train_or_reanimate(self):
        now = datetime(2026, 1, 1, 0, 0, 3, 500000, tzinfo=timezone.utc)
        monitor = GuardianMonitor(1, clock=lambda: now)
        first = q_snapshot(3)
        monitor.observe_telemetry(first)
        for sample in (first, q_snapshot(2), first):
            self.assertIsNone(monitor.observe_telemetry(sample))
        self.assertEqual(list(monitor.health.samples), [50])
        paused = monitor.observe("paused", "q")
        self.assertEqual(paused["previous_availability"], "current")
        self.assertIsNone(paused["observed_at"])
        self.assertEqual(paused["issues"], [])
        self.assertIsNone(monitor.observe("paused", "q"))
        self.assertIsNone(monitor.observe_telemetry(first))
        self.assertEqual(monitor.snapshot()["availability"], "paused")
        now += timedelta(seconds=1)
        current_event = monitor.observe_telemetry(q_snapshot(4))
        self.assertEqual(current_event["baseline_state"], "calibrating")
        self.assertEqual(list(monitor.health.samples), [50])

    def test_gate_invalidates_buffered_readings_from_both_adapters(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for gate in ("paused", "unavailable"):
            with self.subTest(gate=gate):
                now = start + timedelta(seconds=3)
                monitor = GuardianMonitor(1, clock=lambda: now)
                monitor.observe_telemetry(q_snapshot(1))
                monitor.observe(gate, "q")
                now += timedelta(seconds=3)
                # Newer than the last accepted sample, but still from before the gate.
                self.assertIsNone(monitor.observe_telemetry(q_snapshot(2)))
                # A poll crossed the gate and stamped completion after it.
                self.assertIsNone(monitor.observe_telemetry(q_snapshot(5), started_at=start + timedelta(seconds=2)))
                self.assertIsNone(monitor.observe(*current(), started_at=start + timedelta(seconds=2)))
                self.assertEqual(monitor.snapshot()["availability"], gate)
                fresh = monitor.observe(*current(), started_at=start + timedelta(seconds=4))
                self.assertEqual(fresh["availability"], "current")
                self.assertEqual(fresh["baseline_state"], "calibrating")

    def test_older_request_cannot_replace_newer_q_sample_even_if_it_finishes_later(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        monitor = GuardianMonitor(1, clock=lambda: start + timedelta(seconds=10))
        monitor.observe_telemetry(q_snapshot(5), started_at=start + timedelta(seconds=3))
        self.assertIsNone(monitor.observe_telemetry(q_snapshot(7, hashrate_th_s=1),
                                                   started_at=start + timedelta(seconds=2)))
        self.assertEqual(list(monitor.health.samples), [50])
        self.assertEqual(monitor.snapshot()["observed_at"], "2026-01-01T00:00:05+00:00")

        # A newer request may already have been in flight when the prior one finished.
        monitor.observe_telemetry(q_snapshot(8, hashrate_th_s=45), started_at=start + timedelta(seconds=4))
        self.assertEqual(list(monitor.health.samples), [50, 45])

    def test_issue_metric_lookup_stays_in_sync_with_health_rules(self):
        self.assertEqual(set(ISSUE_METRICS), set(HEALTH_SCORE_PENALTIES))
        self.assertEqual(ISSUE_METRICS["latency"], "latency")
        monitor = GuardianMonitor(1)
        event = monitor.observe(*current(ping_ms=2000))
        self.assertIn({"code": "latency", "severity": "critical"}, event["issues"])
        cleared = monitor.observe(*current())
        self.assertNotIn(ISSUE_METRICS["latency"], cleared["missing_metrics"])
        self.assertFalse(cleared["issues"])

    def test_guardian_does_not_promote_unverified_counter_or_temperature_target(self):
        monitor = GuardianMonitor(1)
        _, _, stats = current(temp=65, temp_max=72, target_temp=65, net_failures_total=7_000_000_000,
                              fan_rpms=[2000] * 4)
        event = monitor.observe("current", "q", stats)
        self.assertEqual(event["health"], "OK")
        self.assertEqual(event["missing_metrics"], [])
        self.assertEqual(event["unassessed_metrics"], ["network_failures"])
        self.assertEqual(event["issues"], [])
        for model, temp, expected in (("nano3s", 96, "WARN"), ("q", 101, "CRITICAL")):
            with self.subTest(model=model):
                event = monitor.observe("current", model, {**stats, "temp_max": temp, "net_failures_total": 0})
                self.assertEqual(event["health"], expected)
                self.assertEqual(event["issues"][0]["code"], "temperature")

    def test_zero_chip_reading_does_not_mask_valid_temperature(self):
        event = GuardianMonitor(1).observe(*current(temp=102, temp_max=0))
        self.assertEqual(event["health"], "CRITICAL")
        self.assertEqual(event["issues"][0]["code"], "temperature")

    def test_q_diagnostics_round_trip_without_becoming_an_alarm(self):
        monitor = GuardianMonitor(1)
        snapshot = q_snapshot(1)
        snapshot["diagnostics"] = {"target_temperature_c": 60, "reported_pf_count": 50,
                                   "netfail_format": "unverified", "net_failures_total": 7_000_000_000}
        first = monitor.observe_telemetry(snapshot)
        self.assertEqual(first["issues"], [])
        self.assertEqual(first["diagnostics"]["target_temperature_reference"], "unverified")
        self.assertEqual(first["diagnostics"]["reported_pf_count"], 50)
        self.assertIn("network_failures", first["unassessed_metrics"])
        newer = {**q_snapshot(2), "diagnostics": {**snapshot["diagnostics"], "reported_pf_count": 51}}
        self.assertIsNone(monitor.observe_telemetry(newer))
        self.assertEqual(monitor.snapshot()["diagnostics"]["reported_pf_count"], 51)
        self.assertIsNone(monitor.observe("paused")["diagnostics"])

    def test_q_consumer_preserves_real_warning_and_relearns_after_mode_switch(self):
        monitor = GuardianMonitor(1)
        for second in range(1, 5):
            monitor.observe_telemetry(q_snapshot(second))
        self.assertEqual(monitor.snapshot()["baseline_state"], "tracking")
        next_event = monitor.observe_telemetry(q_snapshot(5, hashrate_th_s=10, work_mode="Eco",
                                                        rejected_shares=10))
        self.assertEqual(next_event["baseline_state"], "calibrating")
        self.assertEqual(next_event["issues"], [{"code": "reject_rate", "severity": "warning"}])

    def test_q_passes_through_pool_latency_and_wifi_to_operational_health(self):
        monitor = GuardianMonitor(1)
        first = monitor.observe_telemetry(q_snapshot(1, pool_latency_ms=210, wifi_rssi_dbm=-62))
        self.assertEqual(first["health"], "OK")
        self.assertEqual(first["unassessed_metrics"], ["network_failures"])
        self.assertFalse(first["missing_metrics"])
        next_event = monitor.observe_telemetry(q_snapshot(2, pool_latency_ms=1200, wifi_rssi_dbm=-76))
        self.assertEqual(next_event["health"], "CRITICAL")
        self.assertEqual({issue["code"] for issue in next_event["issues"]}, {"latency", "rssi"})
        no_fan = monitor.observe_telemetry(q_snapshot(3, pool_latency_ms=210, fan_1_rpm=None))
        self.assertEqual(no_fan["health"], "UNKNOWN")
        self.assertIn("fan_rpms", no_fan["missing_metrics"])

    def test_mini3_distinguishes_parked_missing_and_stalled_fan(self):
        _, _, stats = current(workmode=2, fan_rpms=[0], fan_pct=0, fan_error=None, rssi=None,
                              net_failures_total=None)
        for overrides, expected, missing in (
            ({}, "OK", []),
            ({"workmode": 1}, "UNKNOWN", ["fan_rpms"]),
            ({"fan_rpms": []}, "UNKNOWN", ["fan_rpms"]),
            ({"fan_pct": None}, "UNKNOWN", ["fan_rpms"]),
            ({"fan_pct": 40}, "CRITICAL", []),
        ):
            with self.subTest(overrides=overrides):
                result = GuardianMonitor(1).observe("current", "mini3", {**stats, **overrides})
                self.assertEqual(result["health"], expected)
                self.assertEqual(result["missing_metrics"], missing)
                self.assertIn("fan_error", result["unassessed_metrics"])
                if expected == "OK":
                    self.assertIn("fan_rpms", result["unassessed_metrics"])
                if expected == "CRITICAL":
                    self.assertIn({"code": "fan_stopped", "severity": "critical"}, result["issues"])

    def test_scoped_ok_never_turns_partial_coverage_into_a_perfect_score(self):
        _, _, stats = current(workmode=2, fan_rpms=[0], fan_pct=0, fan_error=None, rssi=None,
                              net_failures_total=None)
        scoped = evaluate_health(stats, device_key="mini3")
        self.assertEqual(scoped["status"], "OK")
        self.assertEqual(scoped["assessment_scope"], "operational")
        self.assertIsNone(scoped["score"])
        self.assertEqual(evaluate_health(stats)["status"], "UNKNOWN")

    def test_bad_telemetry_envelope_does_not_change_monitor(self):
        monitor = GuardianMonitor(1)
        for sample in ({**q_snapshot(1), "schema_version": True}, {**q_snapshot(1), "schema_version": 2},
                       {**q_snapshot(1), "observed_at": "2026-01-01T00:00:01"},
                       {**q_snapshot(1), "observed_at": "2099-01-01T00:00:01Z"}):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                monitor.observe_telemetry(sample)
        self.assertEqual(monitor.snapshot()["availability"], "unavailable")
        event = monitor.observe_telemetry({**q_snapshot(1), "model": "opaque device label"})
        self.assertEqual(event["availability"], "unsupported")
        self.assertIsNone(event["model"])

    def test_malformed_metrics_do_not_count_as_observations(self):
        monitor = GuardianMonitor(1)
        observed = monitor.observe_telemetry(q_snapshot(1, hashrate_th_s=True, work_mode=[],
                                                       asic_max_temperature_c=0, fan_error=True))
        self.assertEqual(observed["health"], "UNKNOWN")
        self.assertTrue({"hashrate", "temperature", "fan_error", "baseline_context"}
                        <= set(observed["missing_metrics"]))
        self.assertEqual(observed["issues"], [])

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
