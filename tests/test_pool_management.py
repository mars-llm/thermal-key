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

    def test_fleet_apply_preflights_every_device_before_any_write(self):
        events = []

        class Controller:
            def __init__(self, name, fail=False):
                self.name, self.fail = name, fail

            def preflight(self):
                events.append(("preflight", self.name))
                if self.fail:
                    raise TelemetryError("no details")

            def apply(self, _slots):
                events.append(("apply", self.name))

        class NerdQX(Controller):
            pass

        controllers = {"b": Controller("b"), "a": Controller("a")}
        nerdqx = NerdQX("nerdqx")
        pool_values = {**self.credentials}
        desired = pools.nerdqx_pool_credentials(pool_values, "nerdqx")
        pools.apply_pool_plan(controllers, {"a": {"worker": "nano3s"}, "b": {"worker": "mini3"}},
                              pool_values, nerdqx, desired)
        self.assertEqual(events, [
            ("preflight", "a"), ("preflight", "b"), ("preflight", "nerdqx"),
            ("apply", "a"), ("apply", "b"), ("apply", "nerdqx"),
        ])

    def test_fleet_apply_failure_reports_phase_without_retry_or_later_writes(self):
        events = []

        class Controller:
            def __init__(self, name, fail=False):
                self.name, self.fail = name, fail

            def preflight(self):
                events.append(("preflight", self.name))
                if self.fail:
                    raise TelemetryError("opaque")

            def apply(self, _slots):
                events.append(("apply", self.name))
                if self.fail:
                    raise TelemetryError("opaque")

        controllers = {"a": Controller("a", fail=True), "b": Controller("b")}
        nerdqx = Controller("nerdqx")
        with self.assertRaises(pools.PoolPlanError) as caught:
            pools.apply_pool_plan(controllers, {"a": {"worker": "nano3s"}, "b": {"worker": "mini3"}},
                                  self.credentials, nerdqx,
                                  pools.nerdqx_pool_credentials(self.credentials, "nerdqx"))
        self.assertEqual(str(caught.exception), "Pool plan failed during Canaan preflight for unit 1 (TelemetryError)")
        self.assertEqual(events, [("preflight", "a")])

    def test_canaan_write_error_identifies_slot_without_echoing_parameters(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Mini 3", "worker": "mini3", "web_username": "admin",
            "web_password": "local-secret",
        })
        calls = []

        def fail(command, parameter=None):
            calls.append(command)
            raise TelemetryError("transport failed")

        controller.miner.cmd = fail
        with self.assertRaises(pools.PoolOperationError) as caught:
            controller.apply(pools.pool_credentials(self.credentials, "mini3"))
        self.assertEqual(caught.exception.step, "setpool slot 1")
        self.assertEqual(caught.exception.cause_type, "TelemetryError")
        self.assertEqual(calls, ["setpool"])
        self.assertNotIn("wallet", str(caught.exception))
        self.assertNotIn("local-secret", str(caught.exception))

    def test_rejected_pool_ack_reports_only_safe_status_code(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Mini 3", "worker": "mini3", "web_username": "admin",
            "web_password": "local-secret",
        })
        controller.miner.cmd = lambda *_args: {
            "STATUS": [{"STATUS": "E", "Code": 14, "Msg": "private response must not be shown"}],
        }
        with self.assertRaises(pools.PoolOperationError) as caught:
            controller.apply(pools.pool_credentials(self.credentials, "mini3"))
        self.assertEqual(caught.exception.acknowledgement, "status E, code 14, category unclassified")
        self.assertNotIn("private response", str(caught.exception))

    def test_rejected_pool_ack_classifies_message_without_echoing_it(self):
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "password rejected"}],
        }), "status E, code 132, category authentication")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "Pool set error: username err"}],
        }), "status E, code 132, category authentication_username")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "Pool set error: userpass err"}],
        }), "status E, code 132, category authentication_password")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "Pool set error: The user password length is too long."}],
        }), "status E, code 132, category parameter")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "invalid parameter"}],
        }), "status E, code 132, category parameter")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "pool index invalid"}],
        }), "status E, code 132, category parameter")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "Pool set error: pool num must between 0 and 2"}],
        }), "status E, code 132, category parameter")
        self.assertEqual(pools._safe_acknowledgement({
            "STATUS": [{"STATUS": "E", "Code": 132, "Msg": "Pool set error: The pool set error"}],
        }), "status E, code 132, category firmware_storage")

    def test_canaan_staging_never_changes_runtime_priorities_on_stale_slots(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Mini 3", "worker": "mini3", "web_username": "admin",
            "web_password": "local-secret",
        })
        desired = pools.pool_credentials(self.credentials, "mini3")
        acknowledgement = {"STATUS": [{
            "STATUS": "S", "Code": 133, "Msg": "Worker is private. Please reboot miner to make config work.",
        }]}
        with patch.object(controller.miner, "cmd", side_effect=[
            acknowledgement, acknowledgement, acknowledgement, canaan_slots([("old", "old")] * 3),
        ]) as send:
            with self.assertRaisesRegex(pools.PoolOperationError, "activation not verified") as caught:
                controller.apply(desired)
        self.assertNotIn("Worker is private", str(caught.exception))
        self.assertEqual([call.args[0] for call in send.call_args_list], ["setpool"] * 3 + ["pools"])

    def test_canaan_does_not_write_priority_when_it_already_matches(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Q", "worker": "avalonq", "web_username": "admin",
            "web_password": "local-secret",
        })
        desired = pools.pool_credentials(self.credentials, "avalonq")
        applied = canaan_slots([(row[1], row[2]) for row in desired])
        with patch.object(controller.miner, "cmd", side_effect=[
            response("SETPOOL", []), response("SETPOOL", []), response("SETPOOL", []), applied,
        ]) as send:
            self.assertEqual(controller.apply(desired), pools.POOL_ORDER)
        self.assertEqual([call.args[0] for call in send.call_args_list], ["setpool"] * 3 + ["pools"])

    def test_canaan_accepts_only_the_documented_multiline_setpool_success(self):
        transport = pools.PoolWriteMiner("miner.invalid")
        raw = (b'{"STATUS":[{"STATUS":"S","Code":133,"Msg":"Pool set info: \n'
               b'pool 1 success set to url\nworker is synthetic\nworkerpassword is synthetic\n'
               b'Please reboot miner to make config work.\n"}],"id":1}')
        with patch("thermal.socket.socket") as socket:
            socket.return_value.recv.return_value = raw + b"\x00"
            decoded = transport.cmd("setpool", "synthetic")
        self.assertEqual(decoded, {"STATUS": [{"STATUS": "S", "Code": 133, "Msg": "Please reboot miner"}]})
        with self.assertRaises(ValueError):
            transport._decode_response("pools", raw)
        for altered in (raw.replace(b"133", b"132"), raw.replace(b"Pool set info:", b"Unknown:")):
            with self.assertRaises(ValueError):
                transport._decode_response("setpool", altered)

    def test_canaan_preflight_error_identifies_safe_checkpoint(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: "Powered off")
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Q", "worker": "avalonq", "web_username": "admin",
            "web_password": "local-secret",
        })
        with patch.object(controller.miner, "cmd") as send:
            with self.assertRaises(pools.PoolOperationError) as caught:
                controller.preflight()
        self.assertEqual(caught.exception.step, "power/monitor gate")
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
