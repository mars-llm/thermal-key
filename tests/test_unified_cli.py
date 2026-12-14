"""The public CLI, provider dispatch, and SecretSpec boundary."""

import io
import json
from pathlib import Path
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from thermal_key import access, cli
from thermal_key.cli import TelemetryBackend
from thermal import CommandOutcome, CommandResult, Miner


class UnifiedCliTests(unittest.TestCase):
    def test_help_lists_all_commands_without_touching_a_device_or_keyring(self):
        with patch("thermal.socket.socket") as socket, patch("thermal_key.access.subprocess.run") as resolve, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([]), 0)
        for name in ("avalon", "bitaxe", "telemetry", "guardian"):
            self.assertIn(name, out.getvalue())
        socket.assert_not_called()
        resolve.assert_not_called()

    def test_backends_share_one_telemetry_command(self):
        for name, argv, expected in (
            ("mujina", [], ("127.0.0.1", 7785, 3)),
            ("avalon-q", ["--host", "192.0.2.1", "--timeout", "2", "--port", "4029"], ("192.0.2.1", 4029, 2)),
            ("bitaxe", ["--host", "10.0.0.1"], ("10.0.0.1", 80, 3)),
        ):
            original = cli.BACKENDS[name]
            client = Mock()
            client.return_value.read_snapshot.return_value = {"metrics": {}, "backend": name}
            replacement = TelemetryBackend(client, original.port, original.default_host)
            with self.subTest(name=name), patch.dict(cli.BACKENDS, {name: replacement}), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["telemetry", "--backend", name, *argv]), 0)
            client.assert_called_once_with(*expected)
            self.assertEqual(json.loads(out.getvalue())["backend"], name)

    def test_avalon_and_guardian_reuse_their_existing_runners(self):
        with patch("thermal.run_cli", return_value=7) as run:
            self.assertEqual(cli.main(["avalon", "-H", "192.0.2.1", "status"]), 7)
        self.assertEqual(run.call_args.args[0].cmd, "status")
        with patch("guardian.run_cli", return_value=1) as run:
            self.assertEqual(cli.main(["guardian", "--host", "192.0.2.1", "--once"]), 1)
        self.assertTrue(run.call_args.args[0].once)

    def test_auth_uses_secret_in_memory_and_never_prints_session_credentials(self):
        password = "synthetic-password-marker"
        cookie = "synthetic-cookie-marker"
        with patch("thermal_key.access._get_password", return_value=password) as resolve, \
                patch("thermal.Miner") as miner, redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            miner.return_value.request_web_auth.return_value = CommandResult(
                CommandOutcome.DEVICE_REPORTED_SUCCESS, detail=cookie,
            )
            self.assertEqual(cli.main(["avalon", "-H", "10.0.0.1", "auth"]), 0)
        resolve.assert_called_once_with()
        miner.return_value.request_web_auth.assert_called_once_with(password)
        output = out.getvalue() + err.getvalue()
        self.assertIn("acknowledged", output)
        self.assertNotIn(password, output)
        self.assertNotIn(cookie, output)

    def test_auth_fails_before_connect_if_resolver_or_target_fails(self):
        with patch("thermal_key.access._get_password", side_effect=access.SecretSpecError("Keyring unavailable")) as resolve, \
                patch("thermal.Miner") as miner, redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["avalon", "-H", "8.8.8.8", "auth"]), 1)
            self.assertEqual(cli.main(["avalon", "-H", "10.0.0.1,10.0.0.2", "auth"]), 1)
            resolve.assert_not_called()
            self.assertEqual(cli.main(["avalon", "-H", "10.0.0.1", "auth"]), 1)
        resolve.assert_called_once_with()
        miner.assert_not_called()

    def test_auth_does_not_use_argv_passwords_or_show_secrets(self):
        for words in (["avalon", "-H", "10.0.0.1", "auth", "synthetic"],
                      ["avalon", "-H", "10.0.0.1", "--show-secrets", "auth"]):
            with patch("thermal_key.access._get_password") as resolve, redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as caught:
                cli.main(words)
            self.assertEqual(caught.exception.code, 2)
            self.assertNotIn("synthetic", err.getvalue())
            resolve.assert_not_called()

    def test_failed_auth_does_not_echo_raw_exception(self):
        with patch("thermal_key.access._get_password", return_value="synthetic"), patch("thermal.Miner") as miner, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            miner.return_value.request_web_auth.side_effect = ValueError("synthetic-error-marker")
            self.assertEqual(cli.main(["avalon", "-H", "10.0.0.1", "auth"]), 1)
        self.assertNotIn("synthetic", out.getvalue() + err.getvalue())

    def test_auth_sends_once_and_does_not_fetch_session(self):
        for outcome, exit_code, message in (
            (CommandOutcome.DEVICE_REPORTED_SUCCESS, 0, "acknowledged"),
            (CommandOutcome.OUTCOME_UNKNOWN, 1, "check the miner before trying again"),
            (CommandOutcome.NOT_SENT, 1, "command not sent"),
            (CommandOutcome.DEVICE_REPORTED_FAILURE, 1, "miner rejected"),
        ):
            reply = CommandResult(outcome, detail="opaque-device-reply")
            with self.subTest(outcome=outcome), patch("thermal_key.access._get_password", return_value="synthetic"), \
                    patch.object(Miner, "get_dna", return_value="fixture-dna"), \
                    patch.object(Miner, "submit_command", return_value=reply) as submit, \
                    patch("thermal.urllib.request.urlopen") as fetch, \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["avalon", "-H", "10.0.0.1", "--retries", "3", "auth"]), exit_code)
                submit.assert_called_once()
                self.assertEqual(submit.call_args.args[0], "ascset")
                fetch.assert_not_called()
                output = out.getvalue() + err.getvalue()
                self.assertIn(message, output)
                self.assertNotIn(reply.detail, output)


class SecretSpecTests(unittest.TestCase):
    def test_only_declared_keyring_command_and_minimal_environment(self):
        with patch("thermal_key.access._secret_cli", return_value="/example/secretspec"), \
                patch("thermal_key.access.sys.platform", "darwin"), \
                patch.dict("thermal_key.access.os.environ", {"SECRETSPEC_PROVIDER": "environment", "UNRELATED_TOKEN": "opaque"}), \
                patch("thermal_key.access.subprocess.run", return_value=Mock(stdout=b"  synthetic  \n")) as child:
            host, value = access.resolve_avalon_password("10.0.0.1")
        self.assertEqual(host, "10.0.0.1")
        self.assertEqual(value, "  synthetic  ")
        cmd, = child.call_args.args
        self.assertEqual(cmd[:4], ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", "/example/secretspec"])
        self.assertEqual(cmd[-6:], ["get", "MINER_WEB_PASSWORD", "--provider", "keyring", "--profile", "default"])
        self.assertTrue(Path(cmd[5]).is_file())
        self.assertNotIn("SECRETSPEC_PROVIDER", child.call_args.kwargs["env"])
        self.assertNotIn("UNRELATED_TOKEN", child.call_args.kwargs["env"])
        self.assertNotIn(host, cmd)

    def test_failed_child_never_reports_child_stderr_or_stdout(self):
        for failure in (
            subprocess.CalledProcessError(1, [], output=b"opaque", stderr=b"opaque"),
            subprocess.TimeoutExpired([], 10, output=b"opaque"),
        ):
            with patch("thermal_key.access._secret_cli", return_value="/example/secretspec"), \
                    patch("thermal_key.access.subprocess.run", side_effect=failure), self.assertRaises(access.SecretSpecError) as caught:
                access.resolve_avalon_password("10.0.0.1")
            self.assertNotIn("opaque", str(caught.exception))

    def test_invalid_or_missing_secret_does_not_fall_back(self):
        with patch("thermal_key.access._secret_cli", return_value=None), \
                patch("thermal_key.access.subprocess.run") as child:
            with self.assertRaises(access.SecretSpecError):
                access.resolve_avalon_password("10.0.0.1")
            child.assert_not_called()
        with patch("thermal_key.access._secret_cli", return_value="/example/secretspec"):
            for value in (b"", b"first\nsecond", b"bad\x00secret", b"\xff", b"a" * 4098):
                with self.subTest(length=len(value)), patch("thermal_key.access.subprocess.run", return_value=Mock(stdout=value)), \
                        self.assertRaises(access.SecretSpecError):
                    access.resolve_avalon_password("10.0.0.1")
