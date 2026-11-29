"""Pool plan and readback behavior, using synthetic miner responses."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pool_management as pools
from telemetry import TelemetryError


def response(section, rows):
    return {"STATUS": [{"STATUS": "S"}], section: rows}


def canaan_slots(rows):
    return response("POOLS", [
        {"POOL": i, "Priority": i, "URL": url, "User": user}
        for i, (url, user) in enumerate(rows)
    ])


class PoolManagementTests(unittest.TestCase):
    def setUp(self):
        self.credentials = {"payout_address": "wallet", "braiins_account": "account",
                            "stratum_password": "opaque"}

    def test_pool_order_and_worker_names_are_deterministic(self):
        result = pools.pool_credentials(self.credentials, "nano3s")
        self.assertEqual([row[0] for row in result], list(pools.POOL_ORDER))
        self.assertEqual([row[2] for row in result], [
            "wallet.nano3s", "account.nano3s", "wallet.nano3s",
        ])

    def test_invalid_worker_or_delimited_value_fails_closed(self):
        with self.assertRaises(TelemetryError):
            pools.pool_credentials(self.credentials, "bad worker")
        with self.assertRaises(TelemetryError):
            pools.pool_credentials({**self.credentials, "payout_address": "wallet,evil"}, "mini3")

    def test_canaan_preflight_is_model_based_not_household_key_based(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Nano 3S", "worker": "nano3s", "web_username": "admin",
            "web_password": "local", 
        })
        with patch.object(controller.miner, "cmd", side_effect=[
            response("VERSION", [{"PROD": "Avalon Nano 3S"}]),
            canaan_slots([("url", "user")] * 3),
        ]) as send:
            controller.preflight()
        self.assertEqual([call.args[0] for call in send.call_args_list], ["version", "pools"])

    def test_nerdqx_live_shape_matches_visible_values_without_password_readback(self):
        controller = pools.NerdQXPoolController({"url": "http://192.168.1.10"}, lambda: None)
        desired = pools.nerdqx_pool_credentials(self.credentials, "nerdqx")
        info = {"deviceModel": "NerdQX", "stratum": {"poolMode": 0, "pools": [{"connected": True}]},
                **{key: value for key, value in desired.items()
                   if key not in {"stratumPassword", "fallbackStratumPassword"}}}
        controller._request = lambda *_args, **_kwargs: info
        result = controller.inspect(desired)
        self.assertEqual(result, {"matches": True, "worker_matches": True,
                                  "pool_order": ["Ocean", "CKPool EU"],
                                  "password_readback_supported": False})
        self.assertNotIn("wallet", repr(result))

    def test_nerdqx_password_fields_are_never_claimed_as_read_back(self):
        controller = pools.NerdQXPoolController({"url": "http://192.168.1.10"}, lambda: None)
        desired = pools.nerdqx_pool_credentials(self.credentials, "nerdqx")
        info = {"deviceModel": "NerdQX", "stratum": {"poolMode": 0},
                **{key: value for key, value in desired.items()
                   if key not in {"stratumPassword", "fallbackStratumPassword"}}}
        controller._request = lambda *_args, **_kwargs: info
        self.assertTrue(controller.inspect(desired)["matches"])
        info["fallbackStratumUser"] = "wrong"
        self.assertFalse(controller.inspect(desired)["matches"])


if __name__ == "__main__":
    unittest.main()
