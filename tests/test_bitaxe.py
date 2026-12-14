"""AxeOS v2.15.4 contract checks, without accessing hardware."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import unittest
from unittest.mock import Mock, call, patch

from telemetry import TelemetryError
from thermal_key import bitaxe, cli


def status(**changes):
    info = {
        "version": "v2.15.4", "hashRate": 1234.5, "hashRate_1m": 1100,
        "temp": 55.2, "temp2": 0, "vrTemp": 47, "power": 18.5,
        "fanrpm": 3200, "fan2rpm": 0, "uptimeSeconds": 120,
        "overheat_mode": 0, "miningPaused": False,
        "isUsingFallbackStratum": 1,
        "stratumURL": "primary.example", "fallbackStratumURL": "fallback.example",
        "stratumUser": "worker-marker", "stratumPassword": "password-marker",
        "ssid": "network-marker", "macAddr": "identifier-marker",
    }
    info.update(changes)
    return 200, json.dumps(info).encode()


class BitaxeTests(unittest.TestCase):
    def setUp(self):
        self.client = bitaxe.BitaxeClient("192.168.10.10")

    def test_normalizes_current_api_without_forwarding_raw_status(self):
        with patch.object(self.client, "_request", return_value=status()) as request:
            data = self.client.read_snapshot()
        request.assert_called_once_with("GET", "/api/system/info")
        self.assertEqual(datetime.fromisoformat(data["observed_at"]).utcoffset().total_seconds(), 0)
        self.assertTrue(data["capabilities"]["pause_resume"])
        self.assertEqual(data["metrics"], {
            "hashrate_th_s": 1.2345, "hashrate_1m_th_s": 1.1,
            "asic_temperature_avg_c": 55.2, "asic_temperature2_avg_c": None,
            "vr_temperature_c": 47, "power_w": 18.5, "fan_rpm": 3200, "fan2_rpm": 0,
            "uptime_s": 120, "mining_paused": False, "overheat_mode": False,
            "selected_pool_host": "fallback.example",
        })
        self.assertNotIn("-marker", json.dumps(data))

    def test_derived_firmware_and_missing_fields_are_read_only(self):
        info = {"version": "v1.0.0-derivative", "hashRate": 0, "temp": -1, "stratumURL": "example.org"}
        with patch.object(self.client, "_request", return_value=(200, json.dumps(info).encode())) as request:
            snapshot = self.client.read_snapshot()
            result = self.client.set_paused(True)
        self.assertEqual(snapshot["metrics"]["hashrate_th_s"], 0)
        for field in ("mining_paused", "asic_temperature_avg_c", "selected_pool_host"):
            self.assertIsNone(snapshot["metrics"][field])
        self.assertFalse(snapshot["capabilities"]["pause_resume"])
        self.assertEqual(result.status, "not_sent")
        self.assertEqual(request.call_args_list, [call("GET", "/api/system/info")] * 2)

    def test_unusable_status_and_invalid_input_fail_closed(self):
        for host in ("8.8.8.8", "localhost", "http://10.0.0.1", "10.0.0.1/path", "192.0.2.1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                bitaxe.BitaxeClient(host)
        for reply in ((302, b""), (200, b"[]"), (200, b"{\xff"),
                      (200, b" " * (bitaxe._MAX_INFO_BYTES + 1)), status(version=None),
                      status(hashRate=True, temp=0, power="nan")):
            with patch.object(self.client, "_request", return_value=reply), self.assertRaises(TelemetryError):
                self.client.read_snapshot()

    def test_http_transport_is_direct_and_never_follows_redirects(self):
        response = Mock(status=302)
        with patch.object(bitaxe, "HTTPConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value = response
            with self.assertRaisesRegex(TelemetryError, "HTTP 302"):
                self.client.read_snapshot()
        connect.assert_called_once_with("192.168.10.10", 80, timeout=3)
        conn.request.assert_called_once_with("GET", "/api/system/info", body=None,
                                            headers={"Accept": "application/json"})
        response.read.assert_not_called()
        conn.close.assert_called_once()

    def test_pause_resume_each_use_one_post_and_fresh_readback(self):
        for paused in (False, True):
            with self.subTest(paused=paused), patch.object(self.client, "_request", side_effect=[
                status(miningPaused=not paused), (200, b""), status(miningPaused=paused),
            ]) as request:
                result = self.client.set_paused(paused)
            self.assertTrue(result.ok)
            self.assertEqual(result.status, "confirmed")
            self.assertIs(result.mining_paused, paused)
            self.assertEqual(request.call_args_list, [call("GET", "/api/system/info"),
                call("POST", "/api/system/" + ("pause" if paused else "resume")),
                call("GET", "/api/system/info")])

    def test_preflight_suppresses_redundant_and_unsafe_operations(self):
        for reply, target, outcome in (
            (status(), False, "already_set"),
            (status(miningPaused=True), True, "already_set"),
            (status(version="v2.15.4-fork"), True, "not_sent"),
            (status(miningPaused=0), True, "not_sent"),
            (status(miningPaused=True, overheat_mode=1), False, "not_sent"),
            (status(miningPaused=True, overheat_mode=None), False, "not_sent"),
            (status(miningPaused=True, temp=0), False, "not_sent"),
            ((500, b""), True, "not_sent"),
        ):
            with self.subTest(target=target, outcome=outcome), patch.object(self.client, "_request", return_value=reply) as request:
                self.assertEqual(self.client.set_paused(target).status, outcome)
            request.assert_called_once_with("GET", "/api/system/info")

    def test_uncertain_or_rejected_writes_are_not_repeated(self):
        for remaining, expected in (
            ([(401, b"")], "rejected"), ([(302, b"")], "unconfirmed"),
            ([TelemetryError("timeout")], "unconfirmed"),
            ([(200, b""), TelemetryError("unavailable")], "unconfirmed"),
            ([(200, b""), status()], "unconfirmed"),
            ([(200, b""), status(miningPaused=True, version="v2.15.5")], "unconfirmed"),
        ):
            with self.subTest(expected=expected), patch.object(self.client, "_request", side_effect=[status(), *remaining]) as request:
                self.assertEqual(self.client.set_paused(True).status, expected)
            self.assertEqual([args for args in request.call_args_list if args[0][0] == "POST"],
                             [call("POST", "/api/system/pause")])

    def test_cli_requires_apply_and_reports_unconfirmed_with_exit_code(self):
        args = ["bitaxe", "--host", "10.0.0.1", "pause"]
        with patch.object(bitaxe, "BitaxeClient") as client, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cli.main(args)
        self.assertEqual(caught.exception.code, 2)
        client.assert_not_called()

        with patch.object(bitaxe, "BitaxeClient") as client, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            client.return_value.set_paused.return_value = bitaxe.MiningResult("unconfirmed", "Read status first")
            self.assertEqual(cli.main(args + ["--apply"]), 1)
        client.return_value.set_paused.assert_called_once_with(True)
        self.assertEqual(json.loads(out.getvalue())["status"], "unconfirmed")
        self.assertIn("unconfirmed: Read status first", err.getvalue())
