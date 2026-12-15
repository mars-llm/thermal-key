"""Contract tests for model-aware labels and read-only JSON snapshots."""
import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import telemetry
import thermal


def responses(text=None):
    return [
        {"STATUS": [{"STATUS": "S"}], "VERSION": [{"PROD": "Avalon Q", "API": "3.7", "LVERSION": "1.2.3"}]},
        {"STATUS": [{"STATUS": "S"}], "STATS": [{"MM ID0:Summary": text or (
            "STATE[1] ITemp[24] HBITemp[55] HBOTemp[61] TAvg[60.5] TMax[66] "
            "Fan1[1200] Fan2[1210] Fan3[1220] Fan4[1230] FanR[40%] FanErr[0] WORKMODE[0]"
        )}]},
        {"STATUS": [{"STATUS": "S"}], "SUMMARY": [{"Elapsed": 120, "MHS av": 50_000_000,
          "Accepted": 5, "Rejected": 0, "Hardware Errors": 0}]},
    ]


class TelemetryTests(unittest.TestCase):
    def test_q_standby_keeps_average_separate_from_recent_work(self):
        frames = responses("STATE[2] WORKMODE[0]")
        summary = frames[2]["SUMMARY"][0]
        for rate, total, expected in [(None, None, None), ("bad", -1, None),
                                      (0, 123, 0), (55_000_000, 456, 55)]:
            summary.update({"MHS 5s": rate, "Total MH": total})
            metrics = telemetry.normalize_snapshot(*frames)["metrics"]
            self.assertEqual(metrics["operating_state"], "Standby")
            self.assertEqual(metrics["hashrate_th_s"], 50)
            self.assertEqual(metrics["hashrate_5s_th_s"], expected)
            self.assertEqual(metrics["work_total_mh"], total if expected is not None else None)

    def test_snapshot_units_and_exact_output_schema(self):
        result = telemetry.normalize_snapshot(*responses())
        self.assertEqual(set(result), {"schema_version", "observed_at", "model", "firmware_version", "api_version", "metrics"})
        values = result["metrics"]
        self.assertEqual(values["hashrate_th_s"], 50)
        self.assertEqual(values["uptime_minutes"], 2)
        self.assertEqual(values["work_mode"], "Eco")
        self.assertEqual(values["asic_average_temperature_c"], 60.5)
        self.assertEqual(values["fan_4_rpm"], 1230)
        self.assertEqual(values["fan_error"], 0)
        json.dumps(result, allow_nan=False)

    def test_missing_and_boot_sentinel_values_are_null_not_zero(self):
        result = telemetry.normalize_snapshot(*responses("STATE[0] HBITemp[-273] TAvg[0] FanR[101%]"))
        for field in ("inlet_temperature_c", "board_inlet_temperature_c", "asic_average_temperature_c", "work_mode", "fan_speed_percent"):
            self.assertIsNone(result["metrics"][field])
        self.assertEqual(result["metrics"]["operating_state"], "Initializing")

    def test_valid_zero_counters_survive(self):
        values = responses()
        values[2]["SUMMARY"][0].update({"MHS av": 0, "Elapsed": 0})
        metrics = telemetry.normalize_snapshot(*values)["metrics"]
        self.assertEqual(metrics["hashrate_th_s"], 0)
        self.assertEqual(metrics["uptime_minutes"], 0)
        self.assertEqual(metrics["rejected_shares"], 0)

    def test_invalid_required_responses_fail_closed(self):
        for index in range(3):
            for status in (None, [], [{}], [{"STATUS": []}], [{"STATUS": "E"}], [{"STATUS": "S"}, {"STATUS": "E"}]):
                values = responses()
                values[index]["STATUS"] = status
                with self.subTest(index=index, status=status), self.assertRaises(telemetry.TelemetryError):
                    telemetry.normalize_snapshot(*values)
        for value in (None, True, -1, float("nan"), float("inf")):
            values = responses()
            values[2]["SUMMARY"][0]["MHS av"] = value
            with self.subTest(value=value), self.assertRaises(telemetry.TelemetryError):
                telemetry.normalize_snapshot(*values)

    def test_extension_fields_do_not_change_output(self):
        values = responses()
        original = copy.deepcopy(values)
        values[0]["VERSION"][0].update({"DNA": "test-extension", "MAC": "test-extension"})
        values[1]["STATS"][0]["extra"] = {"arbitrary": "extension"}
        left, right = telemetry.normalize_snapshot(*values), telemetry.normalize_snapshot(*original)
        left.pop("observed_at")
        right.pop("observed_at")
        self.assertEqual(left, right)

    def test_duplicate_enum_or_temperature_fields_are_unknown(self):
        metrics = telemetry.normalize_snapshot(*responses("WORKMODE[0] WORKMODE[2] ITemp[20] ITemp[30]"))["metrics"]
        self.assertIsNone(metrics["work_mode"])
        self.assertIsNone(metrics["inlet_temperature_c"])

    def test_q_network_measurements_are_bounded_and_never_inferred(self):
        good = telemetry.normalize_snapshot(*responses("RSSI[-62] PING[210]"))["metrics"]
        self.assertEqual((good["wifi_rssi_dbm"], good["pool_latency_ms"]), (-62, 210))
        for stats in ("RSSI[0] PING[0]", "RSSI[-500] PING[999999]",
                      "RSSI[-62] RSSI[-65] PING[210] PING[220]", "RSSI[bad-62] PING[210ms]"):
            with self.subTest(stats=stats):
                invalid = telemetry.normalize_snapshot(*responses(stats))["metrics"]
                self.assertIsNone(invalid["wifi_rssi_dbm"])
                self.assertIsNone(invalid["pool_latency_ms"])

    def test_q_diagnostics_do_not_present_unknown_firmware_fields_as_counters(self):
        result = telemetry.normalize_snapshot(*responses(
            "TAvg[65] TMax[72] TarT[65] PFCnt[20] NETFAIL[1700000110 1700000120 0 0]"
        ))
        diag = result["diagnostics"]
        self.assertEqual(diag["target_temperature_reference"], "unverified")
        self.assertEqual(diag["target_temperature_c"], 65)
        self.assertEqual(diag["netfail_format"], "unverified")
        self.assertEqual(diag["reported_pf_count"], 20)
        self.assertIsNone(diag["pool_disconnect_count"])
        self.assertIsNone(diag["fan_control_delta_c"])
        self.assertNotIn("1700000110", json.dumps(result))

    def test_client_sends_only_three_allowed_reads_without_retry(self):
        client = telemetry.QTelemetryClient("miner.example")
        with patch.object(thermal.Miner, "cmd", side_effect=responses()) as send:
            self.assertEqual(client.read_snapshot()["metrics"]["work_mode"], "Eco")
        self.assertEqual([call.args for call in send.call_args_list], [("version",), ("litestats",), ("summary",)])
        self.assertEqual(client.miner.retries, 0)
        for command, param in (("ascset", "0,softoff,1"), ("restart", None), ("version", "extra"), ("pools", None)):
            with self.subTest(command=command), patch.object(thermal.Miner, "cmd") as send:
                with self.assertRaises(telemetry.TelemetryError):
                    client.miner.cmd(command, param)
                send.assert_not_called()

    def test_read_only_miner_refuses_command_submission_before_transport(self):
        miner = telemetry.ReadOnlyMiner("miner.example")
        for command, param in (("restart", None), ("ascset", "0,softoff,1"), ("summary", "extra")):
            with self.subTest(command=command), patch("thermal.socket.socket") as sock:
                with self.assertRaises(telemetry.TelemetryError):
                    miner.submit_command(command, param)
                sock.assert_not_called()

    def test_client_stops_at_first_failed_or_wrong_model_response(self):
        for response in (None, {"STATUS": [{"STATUS": "E"}]},
                         {"STATUS": [{"STATUS": "S"}], "VERSION": [{"PROD": "Avalon Mini3"}]}):
            with patch.object(thermal.Miner, "cmd", return_value=response) as send:
                with self.assertRaises(telemetry.TelemetryError):
                    telemetry.QTelemetryClient("miner.example").read_snapshot()
                self.assertEqual(send.call_count, 1)

    def test_invalid_configuration_rejected_before_connection(self):
        for args in (("",), ("two hosts",), ("miner", 0), ("miner", 4028, 0), ("miner", 4028, 11)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                telemetry.QTelemetryClient(*args)

    def test_q_and_mini_modes_are_separate(self):
        self.assertEqual([thermal.mode_name(i, "q") for i in range(3)], ["Eco", "Standard", "Super"])
        self.assertEqual([thermal.mode_name(i, "mini3") for i in range(3)], ["Heater", "Mining", "Night"])
        self.assertEqual(thermal.mode_abbreviation(2, "q"), "Su")
        self.assertEqual(thermal.mode_name(None, "q"), "UNKNOWN")

    def test_nano_mode_and_operating_state_are_distinct_and_model_specific(self):
        for code, state in enumerate(("Initializing", "Working", "Standby", "Idle", "Fault")):
            with self.subTest(state=state):
                metrics = telemetry.nano3s_operating_metrics(responses(f"STATE[{code}] MODE[2] ITemp[29]")[1])
                self.assertEqual(metrics, {"operating_state": state, "work_mode": "High", "inlet_temperature_c": 29})
        self.assertEqual([thermal.mode_name(i, "nano3s") for i in range(3)], ["Low", "Medium", "High"])

    def test_nano_missing_or_ambiguous_state_is_not_standby(self):
        for stats in (None, responses("MODE[0] MODE[2] STATE[2] STATE[4] ITemp[-273]")[1],
                      responses("WORKMODE[0] STATE[99]")[1], {"STATUS": [{"STATUS": "E"}]}):
            with self.subTest(stats=stats):
                self.assertTrue(all(value is None for value in telemetry.nano3s_operating_metrics(stats).values()))

    def test_mini3_night_does_not_substitute_other_temperatures_for_missing_asic_values(self):
        stats = {"STATUS": [{"STATUS": "S"}], "STATS": [
            {"Elapsed": 30}, {"MM ID0": "WORKMODE[2] TAvg[0] TMax[0] ITemp[31] HBTemp[25] TarT[80]"},
        ]}
        self.assertEqual(telemetry.mini3_operating_metrics(stats), {
            "work_mode": "Night", "inlet_temperature_c": 31,
            "asic_average_temperature_c": None, "asic_max_temperature_c": None,
        })

    def test_mini3_asic_values_keep_max_and_average_distinct(self):
        metrics = telemetry.mini3_operating_metrics(responses("WORKMODE[0] TAvg[72.5] TMax[79]")[1])
        self.assertEqual(metrics, {"work_mode": "Heater", "inlet_temperature_c": None,
                                  "asic_average_temperature_c": 72.5, "asic_max_temperature_c": 79})
        for invalid in ("NaN", "-12", "151", "72C", "78] TMax[79"):
            with self.subTest(invalid=invalid):
                stats = responses(f"WORKMODE[1] TAvg[69] TMax[{invalid}]")[1]
                metrics = telemetry.mini3_operating_metrics(stats)
                self.assertEqual(metrics["asic_average_temperature_c"], 69)
                self.assertIsNone(metrics["asic_max_temperature_c"])

    def test_mini3_rejects_malformed_and_ambiguous_board_replies(self):
        for rows in ({"MM ID0": "TMax[79]"}, [{"Elapsed": 1}], [None],
                     [{"MM ID0": " "}], [{"MM ID0": "x" * 65537}],
                     [{"MM ID0": "TMax[79]"}, {"MM ID0:Summary": "TMax[79]"}]):
            with self.subTest(row_type=type(rows)), self.assertRaises(telemetry.TelemetryError):
                telemetry.mini3_operating_metrics({"STATUS": [{"STATUS": "S"}], "STATS": rows})
        failed = responses("WORKMODE[0] TMax[79]")[1]
        failed["STATUS"].append({"STATUS": "E"})
        with self.assertRaises(telemetry.TelemetryError):
            telemetry.mini3_operating_metrics(failed)


class QTimerTests(unittest.TestCase):
    def setUp(self):
        clock = patch("thermal.time.time", return_value=1800000000)
        clock.start()
        self.addCleanup(clock.stop)
        v, s, t = responses("STATE[1] WORKMODE[0] FanErr[0] SoftOffTime[60] "
                            "SoftOnTime[0] SoftOFF[4] GHSspd[0.00] ITemp[22]")
        v["VERSION"][0]["LVERSION"] = "25052801_14a19a2"
        t["STATUS"][0]["When"] = 1800000000
        t["SUMMARY"][0]["Total MH"] = 123
        self.snapshot = telemetry.normalize_snapshot(v, s, t)
        self.m = self.snapshot["metrics"]

    def test_schedule_and_confirmation(self):
        cmd = thermal.QSchedule.prepare(self.snapshot, True)
        self.assertEqual(cmd.epoch, 1800000010)
        with patch("thermal.socket.create_connection") as connect:
            sock = connect.return_value.__enter__.return_value
            sock.recv.side_effect = [b"STATUS=I,When=1800000000,Code=118,Msg=ASC 0 set info: ",
                                     b"success softoff:1800000010,Description=cgminer|"]
            self.assertEqual(cmd.send("host", 4028, 3, before_send=lambda: True).outcome,
                             thermal.CommandOutcome.DEVICE_REPORTED_SUCCESS)
            sock.sendall.assert_called_once_with(b"ascset|0,softoff,1:1800000010")
        a = dict(self.m, device_epoch=cmd.epoch, operating_state="Standby", soft_off_epoch=cmd.epoch)
        b = dict(a, device_epoch=cmd.epoch+6)
        self.assertTrue(cmd.confirmed(a, b))
        self.assertFalse(cmd.confirmed(a, a))
        self.assertFalse(cmd.confirmed(a, dict(b, work_total_mh=124)))
        self.assertFalse(cmd.confirmed(a, dict(b, instant_gh_s=None)))

    def test_resume_only_expected_standby(self):
        self.m.update(operating_state="Standby")
        with self.assertRaises(ValueError):
            thermal.QSchedule.prepare(self.snapshot, False)
        cmd = thermal.QSchedule.prepare(self.snapshot, False, owned_off=60)
        a = dict(self.m, device_epoch=cmd.epoch, operating_state="Working", soft_on_epoch=cmd.epoch)
        b = dict(a, device_epoch=cmd.epoch+6)
        self.assertFalse(cmd.confirmed(a, b))
        self.assertTrue(cmd.confirmed(a, dict(b, work_total_mh=124)))
        for key, value in (("soft_off_reason", 3), ("device_epoch", 1), ("soft_on_epoch", 1800000010),
                           ("inlet_temperature_c", None), ("fan_error", 1), ("work_mode", "Standard")):
            with self.subTest(key=key), patch.dict(self.m, {key: value}), self.assertRaises(ValueError):
                thermal.QSchedule.prepare(self.snapshot, False, owned_off=60)

    def test_no_retry_or_false_success(self):
        cmd = thermal.QSchedule.prepare(self.snapshot, True)
        with patch("thermal.socket.create_connection") as connect:
            sock = connect.return_value.__enter__.return_value
            self.assertEqual(cmd.send("host", 4028, 3, before_send=lambda: False).outcome,
                             thermal.CommandOutcome.NOT_SENT)
            sock.sendall.assert_not_called()
            sock.recv.side_effect = TimeoutError()
            self.assertEqual(cmd.send("host", 4028, 3, before_send=lambda: True).outcome,
                             thermal.CommandOutcome.OUTCOME_UNKNOWN)
            sock.sendall.assert_called_once()


if __name__ == "__main__":
    unittest.main()
