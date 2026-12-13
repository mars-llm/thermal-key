"""Verify the documented Nano 3S wire contract without issuing hardware writes."""
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from thermal import CommandOutcome, CommandResult
from thermal_key import cli, nano3s


FIRMWARE = "fixture-firmware"
HELP = "help|workmode|worklevel|work_mode_lvl|fan-spd|ledmode|ledset|nightlamp|filter-clean|extra|"


def response(section, row):
    return {"STATUS": [{"STATUS": "S"}], section: [row]}


def status(message, code="I"):
    return {"STATUS": [{"STATUS": code, "Msg": message}]}


class FixtureMiner:
    def __init__(self):
        self.responses = {
            "version": response("VERSION", {"PROD": "Avalon Nano3s", "LVERSION": FIRMWARE}),
            "stats": response("STATS", {"MM ID0": "TMax[75] ADJ[1]"}),
            "litestats": response("STATS", {"MM ID0:Summary":
                "STATE[1] MODE[0] LEVEL[-2] ITemp[26] Filter[89] LED[0-5] LEDUser[5-50-23-255-16-0] "
                "LcdOnoff[1] LcdSwitch[2] LcdBright[64]"}),
            "0,help": status(nano3s.INFO + HELP),
            "0,workmode,get": status(nano3s.INFO + "workmode 0"),
            "0,worklevel,get": status(nano3s.INFO + "worklevel -2"),
            "0,work_mode_lvl,get": status(nano3s.INFO + "workmode 0 worklevel -2"),
        }
        self.reads = []
        self.writes = []
        self.result = CommandResult(CommandOutcome.DEVICE_REPORTED_SUCCESS, status(nano3s.ACK, "S"))
        self.updates = {}

    def cmd(self, command):
        self.reads.append(command)
        return self.responses[command]

    def ascset(self, parameter):
        return self.cmd(parameter)

    def submit_command(self, command, parameter):
        self.writes.append((command, parameter))
        self.responses.update(self.updates)
        return self.result


class Nano3SSettingsTests(unittest.TestCase):
    def setUp(self):
        self.client = nano3s.Nano3SSettingsClient("miner.example")
        self.miner = self.client.miner = FixtureMiner()

    def apply(self, setting, *values):
        return self.client.change(setting, values, firmware=FIRMWARE, apply=True)

    def test_catalog_distinguishes_reference_and_advertised_options(self):
        result = self.client.capabilities()
        self.assertEqual(result["firmware"], FIRMWARE)
        self.assertFalse(result["standby_control"])
        self.assertTrue(result["options"]["workmode"]["advertised"])
        self.assertFalse(result["options"]["wallpaper"]["advertised"])
        self.assertEqual(result["additional_advertised"], ["extra"])
        self.assertEqual(self.miner.reads, ["version", "0,help"])
        self.assertEqual(self.miner.writes, [])

    def test_low_is_working_and_actual_standby_is_separate(self):
        result = self.client.settings()
        self.assertEqual(result["operating_state"], "Working")
        self.assertEqual(result["work_mode"], "Low")
        self.assertEqual(result["work_level"], -2)
        self.assertEqual(result["asic_max_temperature_c"], 75)
        self.assertEqual(result["day_led"], (5, 50, 23, 255, 16, 0))
        self.assertTrue(result["lcd_on"])
        self.miner.responses["litestats"] = response("STATS", {"MM ID0": "STATE[2] MODE[0]"})
        self.miner.responses["stats"] = response("STATS", {"MM ID0": "TMax[0] TarT[100]"})
        result = self.client.settings()
        self.assertEqual(result["operating_state"], "Standby")
        self.assertIsNone(result["asic_max_temperature_c"])
        self.assertIsNone(result["day_led"])
        self.assertEqual(self.miner.writes, [])

    def test_rejects_unscoped_or_invalid_writes_before_sending(self):
        for setting, values in (("standby", []), ("fan", ["14"]), ("work-mode", ["Night"]),
                                ("work-level", ["128"]), ("led-mode", ["1,raw"]),
                                ("day-led", ["1", "60", "20", "256", "0", "0"]),
                                ("night-lamp", ["off", "65536"]), ("filter-clean", ["0"])):
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                self.apply(setting, *values)
        with self.assertRaises(ValueError):
            self.client.change("filter-clean", [], firmware=FIRMWARE)
        self.assertEqual(self.miner.reads, [])
        self.assertEqual(self.miner.writes, [])

    def test_model_firmware_and_advertised_option_are_enforced(self):
        for version in ({"PROD": "Avalon Nano 3", "LVERSION": FIRMWARE},
                        {"PROD": "Avalon Nano 3S", "LVERSION": "other"}):
            self.miner.responses["version"] = response("VERSION", version)
            with self.assertRaises(nano3s.TelemetryError):
                self.apply("filter-clean")
        self.miner.responses["version"] = response("VERSION", {"PROD": "Nano3S", "LVERSION": FIRMWARE})
        self.miner.responses["0,help"] = status(nano3s.INFO + "help|workmode")
        with self.assertRaisesRegex(nano3s.TelemetryError, "nothing sent"):
            self.apply("filter-clean")
        self.assertEqual(self.miner.writes, [])

    def test_proven_performance_write_requires_readback_and_is_never_replayed(self):
        self.miner.updates["0,work_mode_lvl,get"] = status(nano3s.INFO + "workmode 1 worklevel -2")
        self.assertEqual(self.apply("work-mode-level", "Medium", "-2")["outcome"], "confirmed")
        self.assertEqual(self.apply("work-mode-level", "Medium", "-2")["outcome"], "already_set")
        self.assertEqual(self.miner.writes, [("ascset", "0,work_mode_lvl,set,1,-2")])
        self.miner.updates.clear()
        with patch.object(nano3s, "sleep"), self.assertRaisesRegex(nano3s.TelemetryError, "not retried"):
            self.apply("work-mode", "High")
        self.assertEqual(self.miner.writes.count(("ascset", "0,workmode,set,2")), 1)

    def test_hot_unmeasured_and_uncalibrated_performance_changes_never_send(self):
        for raw in ("TMax[90] ADJ[1]", "TMax[0] ADJ[1]", "TMax[75] ADJ[0]"):
            with self.subTest(raw=raw):
                self.miner.responses["stats"] = response("STATS", {"MM ID0": raw})
                with self.assertRaisesRegex(nano3s.TelemetryError, "nothing sent"):
                    self.apply("work-mode", "Medium")
        self.assertEqual(self.miner.writes, [])

    def test_ack_only_and_rejected_actions_are_distinct(self):
        self.assertEqual(self.apply("filter-clean")["outcome"], "acknowledged_not_verified")
        self.miner.result = CommandResult(CommandOutcome.DEVICE_REPORTED_FAILURE, status("private-data", "E"))
        with self.assertRaisesRegex(nano3s.TelemetryError, "rejected") as caught:
            self.apply("fan", "auto")
        self.assertNotIn("private-data", str(caught.exception))
        self.assertEqual(self.miner.writes, [("ascset", "0,filter-clean,1"), ("ascset", "0,fan-spd,-1")])

    def test_light_preconditions_and_acknowledgement_are_exact(self):
        with self.assertRaisesRegex(nano3s.TelemetryError, "dark light mode"):
            self.apply("night-lamp", "on", "90")
        self.miner.responses["litestats"] = response("STATS", {"MM ID0": "LED[1-0]"})
        self.miner.result = CommandResult(CommandOutcome.OUTCOME_UNKNOWN, status(nano3s.INFO + "success set:1 90"))
        self.assertEqual(self.apply("night-lamp", "on", "90")["outcome"], "acknowledged_not_verified")
        with self.assertRaises(nano3s.TelemetryError):
            self.apply("night-lamp", "on", "91")
        self.assertEqual(self.miner.writes, [("ascset", "0,nightlamp,1-90"), ("ascset", "0,nightlamp,1-91")])

    def test_cli_writes_require_explicit_opt_in_and_displays_only_normalized_json(self):
        with patch.object(nano3s, "Miner", return_value=self.miner), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["nano3s", "--host", "miner.example", "capabilities"]), 0)
        self.assertFalse(json.loads(output.getvalue())["standby_control"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cli.main(["nano3s", "--host", "miner.example", "set", "--firmware", FIRMWARE, "filter-clean"])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.miner.writes, [])


if __name__ == "__main__":
    unittest.main()
