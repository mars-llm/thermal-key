from types import SimpleNamespace
import unittest
from unittest.mock import patch

import nano3s_profile


class Nano3SProfileTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.version = {"PROD": "Avalon Nano3s", "LVERSION": "synthetic"}
        self.stats = "ADJ[1]"
        self.reported_mode = 1
        self.ack = "ASC 0 set OK"
        transport = SimpleNamespace(cmd=self.command, ascset=self.ascset)
        with patch.object(nano3s_profile, "Miner", return_value=transport) as miner:
            self.client = nano3s_profile.Nano3SProfileClient("miner.example", 4028, 3, firmware="synthetic")
        miner.assert_called_once_with("miner.example", 4028, 3, retries=0)

    def command(self, name):
        self.calls.append(name)
        return {"STATUS": [{"STATUS": "S"}], "VERSION": [self.version],
                "STATS": [{"ID": "host"}, {"MM ID0": self.stats}]}

    def ascset(self, value):
        self.calls.append(value)
        msg = f"ASC 0 set info: workmode {self.reported_mode}" if value.endswith(",get") else self.ack
        return {"STATUS": [{"STATUS": "I", "Msg": msg}]}

    def test_exact_medium_profile_command_and_readback(self):
        self.assertEqual(self.client.read_mode(), 1)
        self.assertTrue(self.client.calibrated())
        self.client.write_mode(nano3s_profile.FACTORY_PROFILES["Medium"])
        self.assertEqual(self.calls, ["version", "0,workmode,get", "stats", "0,workmode,set,1"])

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
        for raw in ("ADJ[0]", "ADJ[1] ADJ[0]", ""):
            self.stats = raw
            self.assertFalse(self.client.calibrated())
        self.ack = "Unexpected reply"
        with self.assertRaises(nano3s_profile.TelemetryError):
            self.client.write_mode(1)
        self.assertEqual(self.calls, ["stats", "stats", "stats", "0,workmode,set,1"])
