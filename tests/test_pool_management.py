"""Pool plan and readback behavior, using synthetic miner responses."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pool_management as pools
from telemetry import TelemetryError
from thermal import CommandOutcome, CommandResult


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

    def canaan(self, model="Avalon Mini 3"):
        return pools.CanaanPoolController(
            SimpleNamespace(settings={"host": "miner.invalid", "port": 4028, "timeout": 1},
                            gate_status=lambda: None),
            {"model": model, "worker": "mini3", "web_username": "admin", "web_password": "synthetic"},
        )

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
        info["stratumTLS"] = 0
        self.assertFalse(controller.inspect(desired)["matches"])
        info["stratumTLS"] = False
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
        self.assertEqual(caught.exception.phase, "Canaan preflight")
        self.assertEqual(caught.exception.outcome, pools.PoolOutcome.NOT_SENT)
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

        controller.preflight = Mock()
        controller.miner.submit_command = fail
        with self.assertRaises(pools.PoolOperationError) as caught:
            controller.apply(pools.pool_credentials(self.credentials, "mini3"))
        self.assertEqual(caught.exception.step, "Canaan apply or readback")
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
        controller.preflight = Mock()
        controller.miner.submit_command = lambda *_args: CommandResult.from_response({
            "STATUS": [{"STATUS": "E", "Code": 14, "Msg": "private response must not be shown"}],
        })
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
        controller.preflight = Mock()
        with patch.object(controller.miner, "submit_command", return_value=CommandResult.from_response(acknowledgement)) as send, \
                patch.object(controller.miner, "cmd", return_value=canaan_slots([("old", "old")] * 3)):
            with self.assertRaisesRegex(pools.PoolOperationError, "activation not verified") as caught:
                controller.apply(desired)
        self.assertNotIn("Worker is private", str(caught.exception))
        self.assertEqual(caught.exception.outcome, pools.PoolOutcome.ACTIVATION_PENDING)
        self.assertEqual([call.args[0] for call in send.call_args_list], ["setpool"] * 3)
        self.assertEqual(caught.exception.acknowledged_steps, ("setpool slot 1", "setpool slot 2", "setpool slot 0"))

    def test_canaan_inspection_distinguishes_slot_index_from_failover_priority(self):
        controller = self.canaan()
        desired = pools.pool_credentials(self.credentials, "mini3")
        reply = canaan_slots([(row[1], row[2]) for row in desired])
        reply["POOLS"][0]["Priority"], reply["POOLS"][1]["Priority"] = 1, 0
        with patch.object(controller, "preflight"), patch.object(controller.miner, "cmd", return_value=reply):
            result = controller.inspect(desired)
        self.assertEqual(result["slot_order"], list(pools.POOL_ORDER))
        self.assertEqual(result["pool_order"], ["Braiins", "Ocean", "CKPool EU"])
        self.assertTrue(result["worker_matches"])
        self.assertFalse(result["priority_matches"])
        self.assertFalse(result["matches"])

    def test_canaan_does_not_write_priority_when_it_already_matches(self):
        coordinator = SimpleNamespace(settings={"host": "miner.invalid", "port": 4028,
                                                "timeout": 1}, gate_status=lambda: None)
        controller = pools.CanaanPoolController(coordinator, {
            "model": "Avalon Q", "worker": "avalonq", "web_username": "admin",
            "web_password": "local-secret",
        })
        desired = pools.pool_credentials(self.credentials, "avalonq")
        applied = canaan_slots([(row[1], row[2]) for row in desired])
        controller.preflight = Mock()
        with patch.object(controller.miner, "submit_command", return_value=CommandResult.from_response(response("SETPOOL", []))) as send, \
                patch.object(controller.miner, "cmd", return_value=applied):
            self.assertEqual(controller.apply(desired), pools.POOL_ORDER)
        self.assertEqual([call.args[0] for call in send.call_args_list], ["setpool"] * 3)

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

    def test_apply_checks_model_again_before_any_write(self):
        for current in ("Unknown device", "Avalon Q", []):
            with self.subTest(current=current):
                controller = self.canaan("Unknown" if current == "Unknown device" else "Avalon Mini 3")
                with patch.object(controller.miner, "cmd", return_value=response("VERSION", [{"PROD": current}])), \
                        patch.object(controller.miner, "submit_command") as send:
                    with self.assertRaises(pools.PoolOperationError) as caught:
                        controller.apply(pools.pool_credentials(self.credentials, "mini3"))
                    self.assertEqual(caught.exception.outcome, pools.PoolOutcome.NOT_SENT)
                    send.assert_not_called()

    def test_malformed_status_does_not_break_error_reporting(self):
        self.assertEqual(pools._safe_acknowledgement({"STATUS": [{"STATUS": []}]}),
                         "status unknown, category unclassified")

    def test_invalid_later_setting_stops_before_preflight_or_write(self):
        controllers = {"a": Mock(), "b": Mock()}
        nerdqx = Mock()
        desired = pools.nerdqx_pool_credentials(self.credentials, "nerdqx")
        for invalid_miners, invalid_desired in (
            ({"a": {"worker": "mini3"}, "b": {"worker": "bad worker"}}, desired),
            ({"a": {"worker": "mini3"}, "b": {"worker": "nano3s"}}, {**desired, "extra": True}),
        ):
            with self.assertRaises(pools.PoolPlanError) as caught:
                pools.apply_pool_plan(controllers, invalid_miners, self.credentials, nerdqx, invalid_desired)
            self.assertEqual(caught.exception.phase, "plan validation")
            self.assertEqual(caught.exception.outcome, pools.PoolOutcome.NOT_SENT)
        for controller in (*controllers.values(), nerdqx):
            self.assertEqual(controller.mock_calls, [])

    def test_partial_apply_reports_verified_targets_and_does_not_continue(self):
        controllers = {"a": Mock(), "b": Mock(), "c": Mock()}
        nerdqx = Mock()
        workers = {name: {"worker": name} for name in controllers}
        controllers["b"].apply.side_effect = pools.PoolOperationError("setpool slot 2")
        with self.assertRaises(pools.PoolPlanError) as caught:
            pools.apply_pool_plan(controllers, workers, self.credentials, nerdqx,
                                  pools.nerdqx_pool_credentials(self.credentials, "nerdqx"))
        self.assertEqual(caught.exception.outcome, pools.PoolOutcome.OUTCOME_UNKNOWN)
        self.assertEqual(caught.exception.completed, ("unit 1",))
        self.assertEqual(caught.exception.pending, ("unit 3", "NerdQX"))
        controllers["b"].apply.assert_called_once()
        controllers["c"].apply.assert_not_called()
        nerdqx.apply.assert_not_called()

    def test_canaan_uses_typed_transport_outcome_without_replay(self):
        for wire, outcome in ((CommandOutcome.NOT_SENT, pools.PoolOutcome.NOT_SENT),
                              (CommandOutcome.OUTCOME_UNKNOWN, pools.PoolOutcome.OUTCOME_UNKNOWN)):
            controller = self.canaan()
            controller.preflight = Mock()
            with patch.object(controller.miner, "submit_command", return_value=CommandResult(wire, detail="synthetic-secret")) as send:
                with self.assertRaises(pools.PoolOperationError) as caught:
                    controller.apply(pools.pool_credentials(self.credentials, "mini3"))
                self.assertEqual(caught.exception.outcome, outcome)
                self.assertNotIn("synthetic-secret", str(caught.exception))
                send.assert_called_once()

    def test_nerdqx_transport_disables_proxy_and_redirects(self):
        controller = pools.NerdQXPoolController({"url": "http://10.0.0.1"}, lambda: None)
        with patch.object(pools, "build_opener", wraps=pools.build_opener) as build, \
                patch("urllib.request.OpenerDirector.open") as request:
            reply = request.return_value.__enter__.return_value
            reply.status, reply.read.return_value = 204, b""
            controller._request(controller.update_url, "PATCH", {})
        proxies, redirects = build.call_args.args
        self.assertEqual(proxies.proxies, {})
        self.assertIsNone(redirects().redirect_request(None, None, 302, "", {}, "http://elsewhere.invalid"))
        request.assert_called_once()

    def test_nerdqx_rejects_malformed_url_and_wrong_mode_before_write(self):
        for url in ("http://@10.0.0.1", "http://10.0.0.1:65536", "http://10.0.0.1:0",
                    "http://192.0.2.10", "http://[fe80::1]", "http://0.0.0.0", "http://10.0.0.1\t"):
            with self.subTest(url=url), self.assertRaises(TelemetryError):
                pools.NerdQXPoolController({"url": url}, lambda: None)
        controller = pools.NerdQXPoolController({"url": "http://10.0.0.1"}, lambda: None)
        controller._request = Mock(return_value={"deviceModel": "NerdQX", "stratum": {"poolMode": False}})
        with self.assertRaises(pools.PoolOperationError) as caught:
            controller.apply(pools.nerdqx_pool_credentials(self.credentials, "nerdqx"))
        self.assertEqual(caught.exception.outcome, pools.PoolOutcome.NOT_SENT)
        controller._request.assert_called_once_with(controller.info_url)

    def test_nerdqx_supports_canonical_local_ipv6_endpoint(self):
        controller = pools.NerdQXPoolController({"url": "http://[FD00:0:0::1]:8080/"}, lambda: None)
        self.assertEqual(controller.info_url, "http://[fd00::1]:8080/api/system/info")

    def test_nerdqx_treats_deeply_nested_reply_as_failed_without_retry(self):
        controller = pools.NerdQXPoolController({"url": "http://127.0.0.1"}, lambda: None)
        with patch("urllib.request.OpenerDirector.open") as request, \
                patch.object(pools.json, "loads", side_effect=RecursionError):
            reply = request.return_value.__enter__.return_value
            reply.status = 200
            reply.read.return_value = b"[]"
            with self.assertRaisesRegex(TelemetryError, "no retry was made"):
                controller._request(controller.info_url)
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
