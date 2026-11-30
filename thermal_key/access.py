"""Resolve a declared miner credential only for an explicit local target."""

from ipaddress import IPv4Address, ip_network
import os
from pathlib import Path
import shutil
import subprocess
import sys


PASSWORD_KEY = "MINER_WEB_PASSWORD"
MANIFEST = Path(__file__).with_name("secretspec.toml")
PRIVATE_NETWORKS = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
KEYRING_ENVIRONMENT = frozenset({
    "HOME", "USER", "LOGNAME", "USERPROFILE", "PATH", "LANG", "LC_ALL", "TMPDIR", "TEMP",
    "SYSTEMROOT", "SYSTEMDRIVE", "LOCALAPPDATA", "APPDATA", "XDG_RUNTIME_DIR", "XDG_STATE_HOME",
    "XDG_CONFIG_HOME", "DBUS_SESSION_BUS_ADDRESS", "SECURITYSESSIONID", "__CF_USER_TEXT_ENCODING",
})


class SecretSpecError(ValueError):
    """A user-safe credential resolution error."""


def _secret_cli():
    installed = Path.home() / ".local" / "bin" / "secretspec"
    if installed.is_file() and os.access(installed, os.X_OK):
        return str(installed)
    return shutil.which("secretspec")


def _get_password():
    binary = _secret_cli()
    if binary is None:
        raise SecretSpecError("SecretSpec is not installed or not on PATH")
    command = [
        binary, "--file", str(MANIFEST), "--reason", "Authenticate to an explicitly selected local miner",
        "--caller", "thermal-key", "get", PASSWORD_KEY, "--provider", "keyring", "--profile", "default",
    ]
    if sys.platform == "darwin":
        command = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", *command]
    environment = {key: os.environ[key] for key in KEYRING_ENVIRONMENT if key in os.environ}
    try:
        result = subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, timeout=10, env=environment)
        output = result.stdout
        # SecretSpec terminates get output with a newline; preserve password whitespace.
        if output.endswith(b"\r\n"):
            output = output[:-2]
        elif output.endswith(b"\n"):
            output = output[:-1]
        if len(output) > 4096:
            raise ValueError
        password = output.decode("utf-8")
        if not password or any(char in password for char in "\x00\r\n"):
            raise ValueError
        return password
    except (OSError, subprocess.SubprocessError, ValueError):
        raise SecretSpecError("SecretSpec could not read MINER_WEB_PASSWORD from the local keyring") from None


def resolve_avalon_password(host):
    """Check the target before contacting the keyring; no DNS or fleet credentials."""
    try:
        address = IPv4Address(host)
    except (ValueError, TypeError):
        raise SecretSpecError("SecretSpec authentication requires one literal local IPv4 address") from None
    if not (address.is_loopback or any(address in network for network in PRIVATE_NETWORKS)):
        raise SecretSpecError("SecretSpec authentication requires one literal local IPv4 address")
    return str(address), _get_password()
