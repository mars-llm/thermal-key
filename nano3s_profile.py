"""Firmware-pinned access to the Nano 3S factory work modes."""

import re

if __package__:
    from .telemetry import TelemetryError, _entry
    from .thermal import Miner, _successful_status_msg, device_key_from_product
else:
    from telemetry import TelemetryError, _entry
    from thermal import Miner, _successful_status_msg, device_key_from_product


FACTORY_PROFILES = {"Low": 0, "Medium": 1, "High": 2}


class Nano3SProfileClient:
    def __init__(self, host, port, timeout, *, firmware):
        self.firmware = firmware
        self.miner = Miner(host, port, timeout, retries=0)

    def read_mode(self):
        version = _entry(self.miner.cmd("version"), "VERSION")
        if (device_key_from_product(version.get("PROD") or version.get("MODEL")) != "nano3s"
                or version.get("LVERSION") != self.firmware):
            raise TelemetryError("Nano 3S profile mapping is not verified for this model and firmware")
        message = _successful_status_msg(self.miner.ascset("0,workmode,get"))
        match = re.fullmatch(r"(?:ASC 0 set info: )?workmode ([012])", message)
        if match is None:
            raise TelemetryError("Nano 3S work mode is unknown")
        return int(match[1])

    def calibrated(self):
        response = self.miner.cmd("stats")
        rows = response.get("STATS") if isinstance(response, dict) else None
        if not isinstance(rows, list):
            raise TelemetryError("Nano 3S calibration data is unavailable")
        boards = [row for row in rows if isinstance(row, dict) and ("MM ID0" in row or "MM ID0:Summary" in row)]
        stats = _entry({**response, "STATS": boards}, "STATS")
        raw = stats.get("MM ID0") or stats.get("MM ID0:Summary")
        return isinstance(raw, str) and re.findall(r"\bADJ\[(\d+)\]", raw) == ["1"]

    def write_mode(self, mode):
        """Send one request after the caller verifies model, firmware and calibration."""
        if type(mode) is not int or mode not in FACTORY_PROFILES.values():
            raise ValueError("Only Nano 3S factory work modes may be written")
        result = self.miner.ascset(f"0,workmode,set,{mode}")
        if _successful_status_msg(result) != "ASC 0 set OK":
            raise TelemetryError("Nano 3S profile request was not acknowledged")
