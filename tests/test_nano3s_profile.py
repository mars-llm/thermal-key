from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

import nano3s_profile
from thermal import CommandOutcome, CommandResult


class Nano3SProfileTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.version = {"PROD": "Avalon Nano3s", "LVERSION": "synthetic"}
        self.stats = "ADJ[1]"
        self.reported_mode = 1
        self.compact_stats = "MODE[1] STATE[1]"
        self.ack = "ASC 0 set OK"
        transport = SimpleNamespace(cmd=self.command, ascset=self.ascset, submit_command=self.submit)
        with patch.object(nano3s_profile, "Miner", return_value=transport) as miner:
            self.client = nano3s_profile.Nano3SProfileClient("miner.example", 4028, 3, firmware="synthetic")
        miner.assert_called_once_with("miner.example", 4028, 3, retries=0)

    def command(self, name):
        self.calls.append(name)
        if name == "litestats":
            return {"STATUS": [{"STATUS": "S"}], "STATS": [{"MM ID0": self.compact_stats}]}
        return {"STATUS": [{"STATUS": "S"}], "VERSION": [self.version],
                "STATS": [{"ID": "host"}, {"MM ID0": self.stats}]}

    def ascset(self, value):
        self.calls.append(value)
        msg = f"ASC 0 set info: workmode {self.reported_mode}" if value.endswith(",get") else self.ack
        return {"STATUS": [{"STATUS": "I", "Msg": msg}]}

    def submit(self, command, value):
        self.assertEqual(command, "ascset")
        return CommandResult.from_response(self.ascset(value))

    def test_exact_medium_profile_command_and_readback(self):
        self.assertEqual(self.client.read_mode(), 1)
        self.assertTrue(self.client.calibrated())
        self.assertEqual(self.client.write_mode(nano3s_profile.FACTORY_PROFILES["Medium"]),
                         CommandOutcome.DEVICE_REPORTED_SUCCESS)
        self.assertEqual(self.calls, ["version", "0,workmode,get", "stats", "version", "stats", "0,workmode,set,1"])

    def test_unsupported_values_and_firmware(self):
        for value in (3, True, "1"):
            with self.assertRaises(ValueError):
                self.client.write_mode(value)
        self.assertEqual(self.calls, [])
        self.reported_mode = 3
        with self.assertRaises(nano3s_profile.TelemetryError):
            self.client.read_mode()
        self.version["LVERSION"] = "unreviewed"
        with self.assertRaises(nano3s_profile.TelemetryError):
            self.client.read_mode()
        self.assertEqual(self.calls, ["version", "0,workmode,get", "version"])

    def test_calibration_and_negative_acknowledgement(self):
        for raw in ("ADJ[0]", "ADJ[1] ADJ[0]", "ADJ[1] ADJ[broken]", ""):
            self.stats = raw
            self.assertFalse(self.client.calibrated())
        with self.assertRaises(nano3s_profile.ProfileWriteError) as blocked:
            self.client.write_mode(1)
        self.assertEqual(blocked.exception.outcome, CommandOutcome.NOT_SENT)
        self.assertEqual(blocked.exception.phase, "calibration preflight")
        self.assertNotIn("0,workmode,set,1", self.calls)
        self.stats = "ADJ[1]"
        self.ack = "Unexpected reply"
        with self.assertRaises(nano3s_profile.ProfileWriteError) as unconfirmed:
            self.client.write_mode(1)
        self.assertEqual(unconfirmed.exception.outcome, CommandOutcome.OUTCOME_UNKNOWN)
        self.assertEqual(self.calls[-3:], ["version", "stats", "0,workmode,set,1"])

    def test_direct_write_rejects_wrong_model_or_firmware_before_stats(self):
        cases = (
            {"PROD": "Avalon Nano 3", "LVERSION": "synthetic"},
            {"PROD": "Avalon Q", "LVERSION": "synthetic"},
            {"PROD": [], "LVERSION": "synthetic"},
            {"PROD": "Avalon Nano3s", "LVERSION": "different"},
        )
        for version in cases:
            with self.subTest(version=version):
                self.version = version
                self.calls.clear()
                with self.assertRaises(nano3s_profile.ProfileWriteError) as caught:
                    self.client.write_mode(1)
                self.assertEqual(caught.exception.outcome, CommandOutcome.NOT_SENT)
                self.assertEqual(self.calls, ["version"])

    def test_lost_write_ack_is_not_replayed_by_real_transport(self):
        client = nano3s_profile.Nano3SProfileClient("miner.invalid", 4028, 1, firmware="synthetic")
        with patch("thermal.socket.socket") as socket:
            sock = socket.return_value
            sock.recv.side_effect = [
                json.dumps(self.command("version")).encode() + b"\x00",
                json.dumps(self.command("stats")).encode() + b"\x00",
                b"",
            ]
            with self.assertRaises(nano3s_profile.ProfileWriteError) as caught:
                client.write_mode(1)
        self.assertEqual(caught.exception.outcome, CommandOutcome.OUTCOME_UNKNOWN)
        payloads = [json.loads(call.args[0]) for call in sock.sendall.call_args_list]
        self.assertEqual(payloads, [{"command": "version"}, {"command": "stats"},
                                    {"command": "ascset", "parameter": "0,workmode,set,1"}])

    def test_submit_outcomes_suppress_raw_firmware_text(self):
        rejected = CommandResult.from_response(
            {"STATUS": [{"STATUS": "S", "Msg": "ASC 0 set OK"}, {"STATUS": "E", "Msg": "opaque-marker"}]}
        )
        for result in (rejected, CommandResult(CommandOutcome.NOT_SENT, detail="opaque-marker")):
            with patch.object(self.client.miner, "submit_command", return_value=result) as send:
                with self.assertRaises(nano3s_profile.ProfileWriteError) as caught:
                    self.client.write_mode(1)
            self.assertEqual(caught.exception.outcome, result.outcome)
            self.assertNotIn("opaque-marker", str(caught.exception))
            send.assert_called_once()

    def test_caller_gate_is_checked_after_reads_and_before_send(self):
        def reject():
            self.assertEqual(self.calls, ["version", "stats"])
            return False

        with self.assertRaises(nano3s_profile.ProfileWriteError) as caught:
            self.client.write_mode(1, before_send=reject)
        self.assertEqual(caught.exception.outcome, CommandOutcome.NOT_SENT)
        self.assertEqual(caught.exception.phase, "caller gate")
        self.assertEqual(self.calls, ["version", "stats"])

    def test_regulation_uses_hotspot_not_room_average_or_fan_target(self):
        self.stats = "ADJ[1] ITemp[27] TAvg[89] TMax[95] TarT[90]"
        sample = self.client.read_regulation_sample()
        self.assertTrue(sample.active)
        self.assertEqual(sample.mode, 1)
        self.assertEqual(sample.asic_max_temperature_c, 95)
        for self.stats in ("TAvg[90]", "TMax[-273]", "TMax[95] TMax[70]"):
            self.assertIsNone(self.client.read_regulation_sample().asic_max_temperature_c)

    def test_regulated_write_rechecks_operating_state_before_sending(self):
        self.compact_stats = "MODE[1] STATE[2]"
        with self.assertRaises(nano3s_profile.ProfileWriteError) as caught:
            self.client.write_mode(0, accept_sample=lambda sample: sample.active)
        self.assertEqual(caught.exception.outcome, CommandOutcome.NOT_SENT)
        self.assertEqual(caught.exception.phase, "regulation preflight")
        self.assertEqual(self.calls, ["version", "stats", "litestats"])
