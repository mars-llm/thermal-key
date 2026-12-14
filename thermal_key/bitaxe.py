"""Local AxeOS telemetry and verified pause/resume for Bitaxe."""

from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address, IPv4Network
import json
import math
import re
from typing import Optional

from telemetry import TelemetryError, _integer, _number, _version


_LOCAL_NETWORKS = tuple(IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
))
_INFO = "/api/system/info"
_WRITE_FIRMWARE = {"v2.15.4"}
_MAX_INFO_BYTES = 128 * 1024
_POOL_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")


@dataclass(frozen=True)
class MiningResult:
    status: str
    message: str
    mining_paused: Optional[bool] = None

    @property
    def ok(self):
        return self.status in {"confirmed", "already_set"}


def _flag(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def _th_s(value):
    number = _number(value)
    return number / 1000 if number is not None else None


def _snapshot(info):
    if not isinstance(info, dict):
        raise TelemetryError("AxeOS returned an invalid status object")
    version = _version(info.get("version"))
    hashrate = _th_s(info.get("hashRate"))
    temperature = _number(info.get("temp"), 1, 150)
    power = _number(info.get("power"))
    if not version or all(value is None for value in (hashrate, temperature, power)):
        raise TelemetryError("AxeOS status is missing firmware or usable measurements")

    paused = info.get("miningPaused")
    paused = paused if type(paused) is bool else None
    fallback = _flag(info.get("isUsingFallbackStratum"))
    pool = info.get("fallbackStratumURL" if fallback else "stratumURL")
    pool = pool if fallback is not None and isinstance(pool, str) and _POOL_HOST.fullmatch(pool) else None
    return {
        "schema_version": 1,
        "backend": "bitaxe",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "firmware_version": version,
        "capabilities": {"pause_resume": version in _WRITE_FIRMWARE and paused is not None},
        "metrics": {
            "hashrate_th_s": hashrate,
            "hashrate_1m_th_s": _th_s(info.get("hashRate_1m")),
            "asic_temperature_avg_c": temperature,
            "asic_temperature2_avg_c": _number(info.get("temp2"), 1, 150),
            "vr_temperature_c": _number(info.get("vrTemp"), 1, 150),
            "power_w": power,
            "fan_rpm": _integer(info.get("fanrpm")),
            "fan2_rpm": _integer(info.get("fan2rpm")),
            "uptime_s": _integer(info.get("uptimeSeconds")),
            "mining_paused": paused,
            "overheat_mode": _flag(info.get("overheat_mode")),
            "selected_pool_host": pool,
        },
    }


class BitaxeClient:
    """One direct HTTP connection per request; no discovery, proxies or redirects."""

    def __init__(self, host, port=80, timeout=3):
        try:
            address = IPv4Address(str(host))
        except ValueError:
            raise ValueError("Bitaxe requires an explicit private or loopback IPv4 address") from None
        if not any(address in net for net in _LOCAL_NETWORKS):
            raise ValueError("Bitaxe requires an explicit private or loopback IPv4 address")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Bitaxe port must be between 1 and 65535")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("Bitaxe timeout must be greater than 0 and at most 60 seconds")
        self.host, self.port, self.timeout = str(address), port, timeout

    def _request(self, method, path):
        conn = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, path, body=b"" if method == "POST" else None,
                         headers={"Accept": "application/json"})
            response = conn.getresponse()
            # A control response is not evidence that the mode changed.
            body = response.read(_MAX_INFO_BYTES + 1) if method == "GET" and response.status == 200 else b""
            return response.status, body
        except (HTTPException, OSError):
            raise TelemetryError("AxeOS HTTP request failed or timed out") from None
        finally:
            conn.close()

    def read_snapshot(self):
        status, body = self._request("GET", _INFO)
        if status != 200:
            raise TelemetryError(f"AxeOS status request returned HTTP {status}")
        if len(body) > _MAX_INFO_BYTES:
            raise TelemetryError("AxeOS status response exceeded the size limit")
        try:
            info = json.loads(body)
        except (ValueError, RecursionError):
            raise TelemetryError("AxeOS status was not valid JSON") from None
        return _snapshot(info)

    def set_paused(self, paused):
        """Send at most one control request and verify its pause flag by readback."""
        if type(paused) is not bool:
            raise ValueError("The requested pause state must be a boolean")
        try:
            before = self.read_snapshot()
        except TelemetryError as error:
            return MiningResult("not_sent", f"Preflight failed: {error}")
        metrics = before["metrics"]
        current = metrics["mining_paused"]
        if not before["capabilities"]["pause_resume"]:
            return MiningResult("not_sent", "Firmware or pause readback is not supported", current)
        if current is paused:
            return MiningResult("already_set", "Requested pause state is already set", current)
        if not paused and (metrics["overheat_mode"] is not False or metrics["asic_temperature_avg_c"] is None):
            return MiningResult("not_sent", "Resume requires valid ASIC temperature and inactive overheat protection", current)

        try:
            status, _ = self._request("POST", "/api/system/pause" if paused else "/api/system/resume")
            if status in (401, 403, 404, 405):
                return MiningResult("rejected", f"AxeOS rejected the control request (HTTP {status})")
            if status != 200:
                return MiningResult("unconfirmed", f"AxeOS returned HTTP {status}; read status before retrying")
            after = self.read_snapshot()
        except TelemetryError as error:
            return MiningResult("unconfirmed", f"{error}; read status before retrying")
        observed = after["metrics"]["mining_paused"]
        if after["firmware_version"] != before["firmware_version"] or observed is not paused:
            return MiningResult("unconfirmed", "AxeOS readback did not confirm the requested pause state", observed)
        return MiningResult("confirmed", "AxeOS readback confirmed the requested pause state", observed)
