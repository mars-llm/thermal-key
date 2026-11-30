"""Unit tests for extended health metrics and performance scoring."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import thermal


def _healthy_stats(**overrides):
    stats = {
        "hashrate": 50.0,
        "reject_rate": 1.0,
        "device_dh_percent": 20.0,
        "hw_errors": 0,
        "temp": 60,
        "temp_max": 65,
        "target_temp": 80,
        "fan_rpms": [1400, 1420, 1410, 1390],
        "fan_error": 0,
        "rssi": -55,
        "ping_ms": 120,
        "net_failures_total": 0,
        "workmode": 1,
        "worklevel": 0,
    }
    stats.update(overrides)
    return stats


class HealthScoreTests(unittest.TestCase):
    def test_healthy_snapshot_scores_100(self):
        health = thermal.evaluate_health(_healthy_stats())
        self.assertEqual(health["status"], "OK")
        self.assertEqual(health["score"], 100)
        self.assertEqual(health["issues"], [])
        self.assertIsNone(health["thermal_headroom"])
        self.assertEqual(health["missing_metrics"], [])

    def test_empty_and_missing_health_signals_are_unknown(self):
        empty = thermal.evaluate_health({})
        self.assertEqual(empty["status"], "UNKNOWN")
        self.assertIsNone(empty["score"])
        self.assertEqual(len(empty["missing_metrics"]), 9)
        for field, missing in (
            ("hashrate", "hashrate"), ("reject_rate", "reject_rate"),
            ("hw_errors", "hardware_errors"), ("fan_rpms", "fan_rpms"),
            ("fan_error", "fan_error"), ("rssi", "rssi"),
            ("ping_ms", "latency"), ("net_failures_total", "network_failures"),
        ):
            with self.subTest(field=field):
                health = thermal.evaluate_health(_healthy_stats(**{field: None}))
                self.assertEqual(health["status"], "UNKNOWN")
                self.assertIsNone(health["score"])
                self.assertIn(missing, health["missing_metrics"])
        health = thermal.evaluate_health(_healthy_stats(temp=None, temp_max=None))
        self.assertEqual(health["status"], "UNKNOWN")
        self.assertIn("temperature", health["missing_metrics"])

    def test_invalid_health_telemetry_cannot_report_ok(self):
        for changes, missing in (
            ({"hashrate": -1}, "hashrate"), ({"reject_rate": 101}, "reject_rate"),
            ({"hw_errors": -1}, "hardware_errors"), ({"temp": 201, "temp_max": 201}, "temperature"),
            ({"fan_rpms": [0, 0]}, "fan_rpms"), ({"fan_rpms": [1000, "bad"]}, "fan_rpms"),
            ({"fan_error": -1}, "fan_error"), ({"rssi": 1}, "rssi"),
            ({"ping_ms": -1}, "latency"), ({"net_failures_total": -1}, "network_failures"),
        ):
            with self.subTest(changes=changes):
                health = thermal.evaluate_health(_healthy_stats(**changes))
                self.assertNotEqual(health["status"], "OK")
                self.assertIsNone(health["score"])
                self.assertIn(missing, health["missing_metrics"])

    def test_incomplete_telemetry_preserves_detected_alerts(self):
        for reject_rate, expected in ((5, "WARN"), (20, "CRITICAL")):
            with self.subTest(expected=expected):
                health = thermal.evaluate_health(_healthy_stats(reject_rate=reject_rate, rssi=None))
                self.assertEqual(health["status"], expected)
                self.assertIsNone(health["score"])
                self.assertIn("rssi", health["missing_metrics"])
                self.assertEqual(health["issues"][0]["code"], "reject_rate")

    def test_missing_raw_counters_do_not_default_to_zero(self):
        stats = thermal.parse_mm_id0("GHSavg[1000] TMax[60]")
        self.assertIsNone(stats["hw_errors"])
        self.assertIsNone(stats["net_failures_total"])
        self.assertNotEqual(thermal.evaluate_health(stats)["status"], "OK")

    def test_reject_rate_thresholds(self):
        warning = thermal.evaluate_health(_healthy_stats(reject_rate=5.0))
        critical = thermal.evaluate_health(_healthy_stats(reject_rate=20.0))
        self.assertEqual(warning["status"], "WARN")
        self.assertEqual(warning["score"], 85)
        self.assertEqual(warning["issues"][0]["code"], "reject_rate")
        self.assertEqual(critical["status"], "CRITICAL")
        self.assertEqual(critical["score"], 65)

    def test_device_dh_diagnostic_is_not_treated_as_pool_rejection(self):
        health = thermal.evaluate_health(
            _healthy_stats(reject_rate=0.0, device_dh_percent=40.0)
        )
        self.assertEqual(health["status"], "OK")
        self.assertNotIn("reject_rate", {issue["code"] for issue in health["issues"]})

    def test_reject_rate_falls_back_to_difficulty_or_share_counters(self):
        difficulty = thermal._extract_reject_rate(
            {"Difficulty Accepted": 90, "Difficulty Rejected": 10, "Difficulty Stale": 0}
        )
        shares = thermal._extract_reject_rate({"Accepted": 3, "Rejected": 1, "Stale": 1})
        self.assertAlmostEqual(difficulty, 10.0)
        self.assertAlmostEqual(shares, 20.0)

    def test_reject_rate_rejects_invalid_counters_and_uses_valid_fallback(self):
        for key in ("Difficulty Accepted", "Difficulty Rejected", "Difficulty Stale"):
            for value in (-1, "nan", "invalid"):
                with self.subTest(key=key, value=value):
                    summary = {"Difficulty Accepted": 90, "Difficulty Rejected": 10,
                               "Difficulty Stale": 0, "Accepted": 9, "Rejected": 1}
                    summary[key] = value
                    self.assertAlmostEqual(thermal._extract_reject_rate(summary), 10.0)
        for key in ("Accepted", "Rejected", "Stale"):
            with self.subTest(key=key):
                summary = {"Accepted": 9, "Rejected": 1, "Stale": 0}
                summary[key] = -1
                self.assertIsNone(thermal._extract_reject_rate(summary))

    def test_reject_rate_handles_large_counters_without_overflow(self):
        self.assertAlmostEqual(
            thermal._extract_reject_rate({"Accepted": 1e308, "Rejected": 1e308}),
            50.0,
        )
        self.assertIsNone(thermal._extract_reject_rate({"Accepted": 0, "Rejected": 0}))
        self.assertEqual(thermal._extract_reject_rate({"Accepted": 10, "Rejected": 0}), 0.0)

    def test_thermal_fan_and_network_faults_are_explained(self):
        health = thermal.evaluate_health(
            _healthy_stats(
                temp_max=105,
                fan_rpms=[1400, 0, 1390, 1410],
                fan_error=1,
                rssi=-82,
                ping_ms=1200,
                net_failures_total=5,
            )
        )
        codes = {issue["code"] for issue in health["issues"]}
        self.assertEqual(health["status"], "CRITICAL")
        self.assertEqual(health["score"], 0)
        self.assertTrue(
            {"temperature", "fan_error", "fan_stopped", "rssi", "latency", "network_failures"}.issubset(codes)
        )

    def test_fan_setpoint_is_not_a_critical_temperature_limit(self):
        for measured, expected in ((72, "OK"), (96, "WARN"), (101, "CRITICAL")):
            with self.subTest(measured=measured):
                stats = _healthy_stats(temp_max=measured, target_temp=65, temp_avg=64)
                self.assertEqual(thermal.evaluate_health(stats)["status"], expected)
                self.assertEqual(thermal.HealthTracker().evaluate(stats)["status"], expected)

    def test_asic_average_is_used_if_maximum_is_a_boot_sentinel(self):
        health = thermal.evaluate_health(_healthy_stats(temp_max=0, temp_avg=103, temp=58))
        self.assertEqual(health["status"], "CRITICAL")
        self.assertEqual([issue["code"] for issue in health["issues"]], ["temperature"])

    def test_network_history_and_fan_delta_stay_diagnostic_in_jsonl(self):
        raw = ("TMax[94] TAvg[84] TarT[80] PFCnt[8] "
               "NETFAIL[1700000100 1700000110 0 0 0 0 0 0]")
        stats = thermal.parse_mm_id0(raw, device_key="nano3s")
        health = thermal.evaluate_health(stats)
        self.assertEqual([issue["code"] for issue in health["issues"]], ["temperature"])
        self.assertIn("network_failures", health["missing_metrics"])
        with patch("thermal.append_jsonl") as log:
            thermal.append_health_event("ignored", "miner", "watch", health, stats)
        event = log.call_args.args[1]
        self.assertEqual(event["diagnostics"]["fan_control_delta_c"], 4)
        self.assertEqual(event["diagnostics"]["pool_disconnect_count"], 8)
        self.assertEqual(event["diagnostics"]["pool_outage_history_size"], 1)
        self.assertEqual(event["diagnostics"]["pool_last_outage_duration_s"], 10)
        self.assertIsNone(event["net_failures_total"])
        self.assertNotIn("1700000100", json.dumps(event))

    def test_status_and_watch_label_reference_values_without_using_them_as_limits(self):
        class SampleMiner(thermal.Miner):
            def cmd(self, command, param=None):
                if command == "version":
                    return {"VERSION": [{"PROD": "Avalon Nano 3S"}]}
                if command == "stats":
                    return {"STATS": [{"MM ID0": "TAvg[84] TMax[96] TarT[80] PFCnt[8] "
                                      "GHSavg[5500] WORKMODE[0] "
                                      "NETFAIL[1700000100 1700000110 0 0 0 0 0 0]"}]}
                return {}

        class Args:
            interval = 1

        output = io.StringIO()
        with redirect_stdout(output), patch("thermal.time.sleep", side_effect=KeyboardInterrupt):
            self.assertTrue(thermal.do_status(SampleMiner("miner.invalid"), Args))
            self.assertTrue(thermal.do_watch(SampleMiner("miner.invalid"), Args))
        display = output.getvalue()
        self.assertIn("fan target (ASIC avg) 80C", display)
        self.assertIn("TAvg vs target +4C", display)
        self.assertIn("pool disconnects since process start 8", display)
        self.assertIn("last recorded outage 10s", display)
        self.assertIn("Health WARN", display)
        self.assertNotIn("CRITICAL", display)

    def test_explicit_baseline_detects_performance_drift(self):
        warning = thermal.evaluate_health(_healthy_stats(hashrate=80), baseline_hashrate=100)
        critical = thermal.evaluate_health(_healthy_stats(hashrate=60), baseline_hashrate=100)
        self.assertEqual(warning["status"], "WARN")
        self.assertAlmostEqual(warning["hashrate_drop_pct"], 20)
        self.assertEqual(critical["status"], "CRITICAL")
        self.assertAlmostEqual(critical["hashrate_drop_pct"], 40)

    def test_tracker_learns_baseline_and_resets_on_mode_change(self):
        tracker = thermal.HealthTracker(window=6, minimum_samples=3)
        for value in (100, 102, 98):
            health = tracker.evaluate(_healthy_stats(hashrate=value))
            self.assertIsNone(health["baseline_hashrate"])

        drift = tracker.evaluate(_healthy_stats(hashrate=60))
        self.assertEqual(drift["status"], "CRITICAL")
        self.assertAlmostEqual(drift["baseline_hashrate"], 100)

        reset = tracker.evaluate(_healthy_stats(hashrate=60, workmode=2))
        self.assertIsNone(reset["baseline_hashrate"])
        self.assertNotIn("hashrate_drift", {issue["code"] for issue in reset["issues"]})

    def test_tracker_baseline_does_not_learn_gradual_degradation(self):
        tracker = thermal.HealthTracker(window=4, minimum_samples=3)
        for value in (100, 100, 100):
            tracker.evaluate(_healthy_stats(hashrate=value))

        for value in (95, 90, 86):
            tracker.evaluate(_healthy_stats(hashrate=value))
        drift = tracker.evaluate(_healthy_stats(hashrate=80))

        self.assertAlmostEqual(drift["baseline_hashrate"], 100)
        self.assertAlmostEqual(drift["hashrate_drop_pct"], 20)
        self.assertEqual(drift["status"], "WARN")

    def test_tracker_expands_window_to_fit_required_calibration_samples(self):
        tracker = thermal.HealthTracker(window=2, minimum_samples=4)
        for value in (98, 99, 100, 101):
            tracker.evaluate(_healthy_stats(hashrate=value))

        health = tracker.evaluate(_healthy_stats(hashrate=100))

        self.assertEqual(tracker.samples.maxlen, 4)
        self.assertAlmostEqual(health["baseline_hashrate"], 99.5)

    def test_tracker_relearns_after_device_reboot_in_the_same_mode(self):
        tracker = thermal.HealthTracker()
        for uptime in (100, 105, 110, 115):
            tracker.evaluate(_healthy_stats(hashrate=100, uptime=uptime))
        self.assertEqual(tracker.baseline_hashrate, 100)
        health = tracker.evaluate(_healthy_stats(hashrate=10, uptime=1))
        self.assertIsNone(health["baseline_hashrate"])
        self.assertNotIn("hashrate_drift", {issue["code"] for issue in health["issues"]})
        self.assertEqual(list(tracker.samples), [10])

    def test_tracker_pauses_during_missing_known_mode_and_resumes(self):
        for missing in ("workmode", "worklevel"):
            with self.subTest(missing=missing):
                tracker = thermal.HealthTracker()
                for _ in range(4):
                    tracker.evaluate(_healthy_stats(hashrate=100))
                self.assertEqual(tracker.state, thermal.BaselineState.TRACKING)
                samples = list(tracker.samples)
                health = tracker.evaluate(_healthy_stats(hashrate=60, **{missing: None}))
                self.assertEqual(tracker.state, thermal.BaselineState.UNCERTAIN)
                self.assertEqual(health["baseline_state"], "uncertain")
                self.assertEqual(health["status"], "UNKNOWN")
                self.assertIsNone(health["score"])
                self.assertIn("baseline_context", health["missing_metrics"])
                self.assertIsNone(health["baseline_hashrate"])
                self.assertNotIn("hashrate_drift", {issue["code"] for issue in health["issues"]})
                self.assertEqual(list(tracker.samples), samples)
                self.assertEqual(tracker.baseline_hashrate, 100)
                recovered = tracker.evaluate(_healthy_stats(hashrate=60))
                self.assertEqual(tracker.state, thermal.BaselineState.TRACKING)
                self.assertEqual(recovered["baseline_hashrate"], 100)
                self.assertIn("hashrate_drift", {issue["code"] for issue in recovered["issues"]})

    def test_tracker_uncertainty_pauses_calibration_and_resumes(self):
        tracker = thermal.HealthTracker()
        tracker.evaluate(_healthy_stats(hashrate=100))
        tracker.evaluate(_healthy_stats(hashrate=200, worklevel=None))
        self.assertEqual(tracker.state, thermal.BaselineState.UNCERTAIN)
        self.assertEqual(list(tracker.samples), [100])
        tracker.evaluate(_healthy_stats(hashrate=100))
        self.assertEqual(tracker.state, thermal.BaselineState.CALIBRATING)
        self.assertEqual(list(tracker.samples), [100, 100])

    def test_uncertain_baseline_preserves_warning_and_critical(self):
        for reject_rate, expected in ((5, "WARN"), (20, "CRITICAL")):
            with self.subTest(expected=expected):
                tracker = thermal.HealthTracker()
                tracker.evaluate(_healthy_stats())
                health = tracker.evaluate(_healthy_stats(workmode=None, reject_rate=reject_rate))
                self.assertEqual(health["status"], expected)
                self.assertIsNone(health["score"])
                self.assertIn("baseline_context", health["missing_metrics"])

    def test_tracker_resets_when_mode_change_is_confirmed_after_missing(self):
        tracker = thermal.HealthTracker()
        for _ in range(4):
            tracker.evaluate(_healthy_stats(hashrate=100))
        health = tracker.evaluate(_healthy_stats(hashrate=60, workmode=None, fan_error=1))
        self.assertEqual(health["status"], "CRITICAL")
        self.assertIn("fan_error", {issue["code"] for issue in health["issues"]})
        tracker.evaluate(_healthy_stats(hashrate=60, workmode=2))
        self.assertEqual(tracker.state, thermal.BaselineState.CALIBRATING)
        self.assertIsNone(tracker.baseline_hashrate)
        self.assertEqual(list(tracker.samples), [60])

    def test_tracker_resets_on_change_or_reboot_during_uncertainty(self):
        for change in ({"workmode": 2, "worklevel": None, "uptime": 120},
                       {"workmode": 1, "worklevel": None, "uptime": 1}):
            with self.subTest(change=change):
                tracker = thermal.HealthTracker()
                for uptime in (100, 105, 110, 115):
                    tracker.evaluate(_healthy_stats(hashrate=100, uptime=uptime))
                tracker.evaluate(_healthy_stats(hashrate=60, **change))
                self.assertEqual(tracker.state, thermal.BaselineState.UNCERTAIN)
                self.assertIsNone(tracker.baseline_hashrate)
                self.assertEqual(list(tracker.samples), [])
                confirmed = tracker.evaluate(_healthy_stats(
                    hashrate=60, workmode=change["workmode"], uptime=change["uptime"] + 1
                ))
                self.assertEqual(tracker.state, thermal.BaselineState.CALIBRATING)
                self.assertIsNone(confirmed["baseline_hashrate"])
                self.assertEqual(list(tracker.samples), [60])

    def test_tracker_accepts_persistently_unavailable_mode_components(self):
        for missing in (("workmode",), ("worklevel",)):
            with self.subTest(missing=missing):
                tracker = thermal.HealthTracker()
                missing_values = {name: None for name in missing}
                for _ in range(4):
                    tracker.evaluate(_healthy_stats(hashrate=100, **missing_values))
                self.assertEqual(tracker.state, thermal.BaselineState.TRACKING)
                self.assertEqual(tracker.baseline_hashrate, 100)
                # A newly available component changes the signature and requires recalibration.
                tracker.evaluate(_healthy_stats(hashrate=60))
                self.assertEqual(tracker.state, thermal.BaselineState.CALIBRATING)
                self.assertIsNone(tracker.baseline_hashrate)

    def test_tracker_does_not_train_without_any_mode_component(self):
        tracker = thermal.HealthTracker()
        for _ in range(5):
            health = tracker.evaluate(_healthy_stats(hashrate=100, workmode=None, worklevel=None))
            self.assertEqual(tracker.state, thermal.BaselineState.UNCERTAIN)
            self.assertIsNone(health["baseline_hashrate"])
        self.assertEqual(list(tracker.samples), [])
        tracker.evaluate(_healthy_stats(hashrate=60, worklevel=None))
        self.assertEqual(tracker.state, thermal.BaselineState.CALIBRATING)
        self.assertEqual(list(tracker.samples), [60])

    def test_mm_mode_missing_is_not_fabricated_and_pauses_tracker(self):
        known = thermal.parse_mm_id0("GHSavg[100000] WORKMODE[1] WORKLVL[0]")
        missing = thermal.parse_mm_id0("GHSavg[60000] WORKMODE[1]")
        self.assertIsNone(missing["worklevel"])
        self.assertIsNone(thermal.parse_mm_id0("GHSavg[60000]")["workmode"])
        tracker = thermal.HealthTracker()
        for _ in range(4):
            tracker.evaluate(known)
        self.assertEqual(tracker.baseline_hashrate, 100)
        health = tracker.evaluate(missing)
        self.assertEqual(tracker.state, thermal.BaselineState.UNCERTAIN)
        self.assertIsNone(health["baseline_hashrate"])
        self.assertEqual(tracker.evaluate(known)["baseline_hashrate"], 100)

    def test_invalid_reject_percentage_falls_back_to_valid_counters(self):
        for value in (None, "not a number", "nan", "inf", -1, 101):
            with self.subTest(value=value):
                self.assertAlmostEqual(
                    thermal._extract_reject_rate({"Pool Rejected%": value, "Accepted": 9, "Rejected": 1}),
                    10,
                )

    def test_nonfinite_hashrate_cannot_poison_the_baseline(self):
        tracker = thermal.HealthTracker()
        for value in (float("inf"), float("nan")):
            tracker.evaluate(_healthy_stats(hashrate=value))
        self.assertEqual(list(tracker.samples), [])

    def test_watch_marks_missing_telemetry_and_recovers(self):
        class Miner:
            host = "miner"

            def cmd(self, command):
                return {"VERSION": [{"PROD": "Avalon Nano3s"}]}

            def parse_stats(self, *args, **kwargs):
                return next(self.snapshots)

        class Args:
            interval = 1
            log_jsonl = "watch.jsonl"

        miner = Miner()
        miner.snapshots = iter([_healthy_stats(), {}, _healthy_stats(hashrate=42)])
        output = io.StringIO()
        with patch("thermal.time.sleep", side_effect=[None, None, KeyboardInterrupt]), patch(
            "thermal.append_jsonl"
        ) as log, redirect_stdout(output):
            self.assertTrue(thermal.do_watch(miner, Args))
        self.assertIn("UNAVAILABLE (no current stats)", output.getvalue())
        self.assertIn("42.0 TH/s", output.getvalue())
        self.assertEqual(
            [call.args[1]["event"] for call in log.call_args_list],
            ["health", "watch_unavailable", "health"],
        )

    def test_watch_displays_unknown_for_incomplete_health(self):
        class Miner:
            host = "miner"

            def cmd(self, command):
                return {"VERSION": [{"PROD": "Avalon Nano3s"}]}

            def parse_stats(self, *args, **kwargs):
                return _healthy_stats(rssi=None)

        class Args:
            interval = 1

        output = io.StringIO()
        with patch("thermal.time.sleep", side_effect=KeyboardInterrupt), redirect_stdout(output):
            self.assertTrue(thermal.do_watch(Miner(), Args))
        self.assertIn("Health UNKNOWN UNKNOWN", output.getvalue())

    def test_watch_reports_baseline_state_and_uncertainty_in_jsonl(self):
        class Miner:
            host = "miner"

            def cmd(self, command):
                return {"VERSION": [{"PROD": "Avalon Nano3s"}]}

            def parse_stats(self, *args, **kwargs):
                return next(self.snapshots)

        class Args:
            interval = 1
            log_jsonl = "watch.jsonl"

        miner = Miner()
        miner.snapshots = iter([_healthy_stats(hashrate=100)] * 4 + [
            _healthy_stats(hashrate=60, worklevel=None), _healthy_stats(hashrate=100)
        ])
        output = io.StringIO()
        with patch("thermal.time.sleep", side_effect=[None] * 5 + [KeyboardInterrupt]), patch(
            "thermal.append_jsonl"
        ) as log, redirect_stdout(output):
            self.assertTrue(thermal.do_watch(miner, Args))
        events = [call.args[1] for call in log.call_args_list]
        self.assertEqual([event["baseline_state"] for event in events],
                         ["calibrating"] * 3 + ["tracking", "uncertain", "tracking"])
        self.assertEqual(events[0]["health_status"], "OK")
        self.assertEqual(events[4]["health_status"], "UNKNOWN")
        self.assertIsNone(events[4]["health_score"])
        self.assertEqual(events[4]["missing_metrics"], ["baseline_context"])
        self.assertIn("Baseline calibrating", output.getvalue())
        self.assertIn("Health UNKNOWN UNKNOWN | Baseline uncertain", output.getvalue())
        self.assertIn("Baseline tracking", output.getvalue())

    def test_health_event_is_structured_json(self):
        stats = _healthy_stats()
        health = thermal.evaluate_health(stats)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "health.jsonl")
            thermal.append_health_event(path, "miner", "status", health, stats)
            with open(path, encoding="utf-8") as handle:
                event = json.loads(handle.read())
        self.assertEqual(event["event"], "health")
        self.assertEqual(event["health_status"], "OK")
        self.assertEqual(event["health_score"], 100)
        self.assertEqual(event["issue_codes"], [])
        self.assertEqual(event["reject_rate"], 1.0)
        self.assertEqual(event["device_dh_percent"], 20.0)
        self.assertEqual(event["missing_metrics"], [])
        self.assertNotIn("baseline_state", event)

    def test_incomplete_health_event_records_null_score_and_missing_metrics(self):
        stats = _healthy_stats(rssi=None)
        with patch("thermal.append_jsonl") as log:
            thermal.append_health_event("ignored", "miner", "status", thermal.evaluate_health(stats), stats)
        event = log.call_args.args[1]
        self.assertEqual(event["health_status"], "UNKNOWN")
        self.assertIsNone(event["health_score"])
        self.assertEqual(event["missing_metrics"], ["rssi"])


if __name__ == "__main__":
    unittest.main()
