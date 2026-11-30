"""Mujina v0 snapshot and read-only transport contract tests."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import mujina_telemetry as mujina


def cpu_snapshot(**overrides):
    return {"uptime_secs": 120, "hashrate": 0, "shares_submitted": 0,
            "paused": False, "boards": [], "sources": [], **overrides}


class MujinaTests(unittest.TestCase):
    def test_cpu_backend_without_boards_or_pool(self):
        snapshot = mujina.normalize_snapshot(cpu_snapshot(paused=True))
        self.assertEqual(snapshot["backend"], "mujina")
        self.assertEqual(snapshot["api_version"], "v0")
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["metrics"], {"hashrate_th_s": 0, "uptime_minutes": 2,
                                               "paused": True, "shares_submitted": 0})
        self.assertEqual(snapshot["boards"], [])

    def test_normalizes_si_units_and_keeps_measurement_points_separate(self):
        snapshot = mujina.normalize_snapshot(cpu_snapshot(
            hashrate=1_250_000_000_000, shares_submitted=19,
            boards=[{"name": "synthetic-board-name", "model": "Bitaxe Gamma", "serial": "synthetic-serial",
                     "fans": [{"name": "synthetic-fan", "rpm": 0, "percent": 0, "target_percent": None}],
                     "temperatures": [{"name": "synthetic-sensor", "temperature_c": 49.5},
                                      {"temperature_c": None}],
                     "powers": [{"name": "synthetic-rail", "power_w": 18, "voltage_v": 5, "current_a": 3.6},
                                {"power_w": 9}], "threads": [{"name": "synthetic-thread"}]}],
            sources=[{"name": "synthetic-worker", "url": "stratum+tcp://synthetic.invalid"}],
        ))
        self.assertEqual(snapshot["metrics"]["hashrate_th_s"], 1.25)
        self.assertEqual(snapshot["metrics"]["shares_submitted"], 19)
        self.assertNotIn("accepted_shares", snapshot["metrics"])
        self.assertNotIn("reject_rate", snapshot["metrics"])
        board = snapshot["boards"][0]
        self.assertEqual(board["index"], 1)
        self.assertEqual(board["model"], "Bitaxe Gamma")
        self.assertEqual(board["fans"], [{"rpm": 0, "percent": 0, "target_percent": None}])
        self.assertEqual(board["temperatures_c"], [49.5, None])
        self.assertEqual([point["power_w"] for point in board["power_measurements"]], [18, 9])
        self.assertNotIn("synthetic", json.dumps(snapshot, allow_nan=False))

    def test_invalid_required_shape_fails_closed(self):
        for invalid in ([], cpu_snapshot(uptime_secs=-1), cpu_snapshot(hashrate=1.0),
                        cpu_snapshot(shares_submitted=1 << 64), cpu_snapshot(paused=1),
                        cpu_snapshot(boards=[None]), cpu_snapshot(sources={}),
                        cpu_snapshot(boards=[{"model": "Example", "fans": [], "powers": []}])):
            with self.subTest(invalid=invalid), self.assertRaises(mujina.TelemetryError):
                mujina.normalize_snapshot(invalid)

    def test_optional_sensor_values_fail_closed_without_dropping_valid_zero(self):
        board = mujina.normalize_snapshot(cpu_snapshot(boards=[{
            "fans": [{"rpm": True, "percent": 101, "target_percent": 12.5}],
            "temperatures": [{"temperature_c": "80"}, {"temperature_c": float("nan")},
                             {"temperature_c": -300}, {"temperature_c": 0}],
            "powers": [{"power_w": float("inf"), "voltage_v": 10**400, "current_a": 0}],
        }]))["boards"][0]
        self.assertEqual(board["fans"], [{"rpm": None, "percent": None, "target_percent": None}])
        self.assertEqual(board["temperatures_c"], [None, None, None, 0])
        self.assertEqual(board["power_measurements"], [{"voltage_v": None, "current_a": 0, "power_w": None}])

    def test_disallowed_destinations_are_rejected_before_transport(self):
        with patch("mujina_telemetry.HTTPConnection") as transport:
            for args in (("http://127.0.0.1",), ("user@127.0.0.1",), ("miner.example",),
                         ("169.254.169.254",), ("8.8.8.8",), ("0.0.0.0",),
                         ("127.0.0.1", 0), ("127.0.0.1", 1, float("nan"))):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    mujina.MujinaTelemetryClient(*args)
            transport.assert_not_called()

    def test_fixed_request_is_sent_once_and_closed(self):
        with patch("mujina_telemetry.HTTPConnection") as transport:
            connection = transport.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "application/json; charset=utf-8"
            response.read.return_value = json.dumps(cpu_snapshot()).encode()
            snapshot = mujina.MujinaTelemetryClient("localhost").read_snapshot()
        self.assertEqual(snapshot["backend"], "mujina")
        transport.assert_called_once_with("127.0.0.1", 7785, timeout=3)
        connection.request.assert_called_once_with("GET", "/api/v0/miner", headers={"Accept": "application/json"})
        response.read.assert_called_once_with(mujina.MAX_RESPONSE_BYTES + 1)
        response.close.assert_called_once()
        connection.close.assert_called_once()

    def test_redirect_bad_body_and_timeout_are_not_retried(self):
        for status, media, body in ((302, "application/json", b""),
                                    (200, "text/html", b""),
                                    (200, "application/json", b"{"),
                                    (200, "application/json", b"x" * 9)):
            with self.subTest(status=status, media=media, length=len(body)), \
                    patch("mujina_telemetry.HTTPConnection") as transport, \
                    patch("mujina_telemetry.MAX_RESPONSE_BYTES", 8):
                connection = transport.return_value
                response = connection.getresponse.return_value
                response.status = status
                response.getheader.return_value = media
                response.read.return_value = body
                with self.assertRaises(mujina.TelemetryError):
                    mujina.MujinaTelemetryClient().read_snapshot()
                connection.request.assert_called_once()
                response.close.assert_called_once()
                connection.close.assert_called_once()
                if status != 200 or media != "application/json":
                    response.read.assert_not_called()

        with patch("mujina_telemetry.HTTPConnection") as transport:
            connection = transport.return_value
            connection.getresponse.side_effect = TimeoutError("opaque detail")
            with self.assertRaises(mujina.TelemetryError) as caught:
                mujina.MujinaTelemetryClient().read_snapshot()
            self.assertNotIn("opaque detail", str(caught.exception))
            connection.request.assert_called_once()
            connection.close.assert_called_once()

    def test_ambiguous_json_fields_are_rejected(self):
        with patch("mujina_telemetry.HTTPConnection") as transport:
            response = transport.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "application/json"
            response.read.return_value = json.dumps(cpu_snapshot()).encode()[:-1] + b', "paused": true}'
            with self.assertRaises(mujina.TelemetryError):
                mujina.MujinaTelemetryClient().read_snapshot()

    def test_cli_failure_has_no_json_on_stdout(self):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(mujina.main(["--host", "miner.example"]), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("private IP address", stderr.getvalue())
