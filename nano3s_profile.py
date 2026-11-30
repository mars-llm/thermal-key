"""Firmware-pinned access to the Nano 3S factory work modes."""

import re
from dataclasses import dataclass
from typing import Optional

if __package__:
    from .telemetry import TelemetryError, _entry, _number, _stats_field, nano3s_operating_metrics
    from .thermal import CommandOutcome, Miner, NANO3S_MODE_NAMES, _successful_status_msg
else:
    from telemetry import TelemetryError, _entry, _number, _stats_field, nano3s_operating_metrics
    from thermal import CommandOutcome, Miner, NANO3S_MODE_NAMES, _successful_status_msg


FACTORY_PROFILES = {name: index for index, name in NANO3S_MODE_NAMES.items()}


@dataclass(frozen=True)
class Nano3SRegulationSample:
    mode: Optional[int]
    active: bool
    asic_max_temperature_c: Optional[float]


class ProfileWriteError(TelemetryError):
    """A sanitized write outcome; acknowledgement is not active mode readback."""

    def __init__(self, outcome, phase):
        self.outcome = outcome
        self.phase = phase
        super().__init__(f"Nano 3S profile {phase}: {outcome.value}")


class Nano3SProfileClient:
    def __init__(self, host, port, timeout, *, firmware):
        if not isinstance(firmware, str) or not firmware.strip():
            raise ValueError("A verified Nano 3S firmware version is required")
        self.firmware = firmware
        self.miner = Miner(host, port, timeout, retries=0)

    def _verify_identity(self):
        version = _entry(self.miner.cmd("version"), "VERSION")
        product = version.get("PROD") or version.get("MODEL")
        if (not isinstance(product, str)
                or "".join(product.casefold().split()) not in {"avalonnano3s", "nano3s"}
                or version.get("LVERSION") != self.firmware):
            raise TelemetryError("Nano 3S profile mapping is not verified for this model and firmware")

    def read_mode(self):
        self._verify_identity()
        message = _successful_status_msg(self.miner.ascset("0,workmode,get"))
        match = re.fullmatch(r"(?:ASC 0 set info: )?workmode ([012])", message)
        if match is None:
            raise TelemetryError("Nano 3S work mode is unknown")
        return int(match[1])

    def _board_stats(self):
        response = self.miner.cmd("stats")
        rows = response.get("STATS") if isinstance(response, dict) else None
        if not isinstance(rows, list):
            raise TelemetryError("Nano 3S calibration data is unavailable")
        boards = [row for row in rows if isinstance(row, dict) and ("MM ID0" in row or "MM ID0:Summary" in row)]
        stats = _entry({**response, "STATS": boards}, "STATS")
        raw = stats.get("MM ID0") or stats.get("MM ID0:Summary")
        return raw if isinstance(raw, str) and len(raw) <= 65536 else ""

    @staticmethod
    def _is_calibrated(raw):
        markers = list(re.finditer(r"\bADJ\[", raw))
        return len(markers) == 1 and raw.startswith("1]", markers[0].end())

    def calibrated(self):
        return self._is_calibrated(self._board_stats())

    def _regulation_sample(self, raw):
        operating = nano3s_operating_metrics(self.miner.cmd("litestats"))
        return Nano3SRegulationSample(
            FACTORY_PROFILES.get(operating["work_mode"]), operating["operating_state"] == "Working",
            _number(_stats_field(raw, "TMax"), minimum=1, maximum=150),
        )

    def read_regulation_sample(self):
        """Read the hottest ASIC and whether the miner is actively working."""
        self._verify_identity()
        return self._regulation_sample(self._board_stats())

    def write_mode(self, mode, *, before_send=None, accept_sample=None):
        """Send once; optional guards check fresh device telemetry, then caller state."""
        if type(mode) is not int or mode not in FACTORY_PROFILES.values():
            raise ValueError("Only Nano 3S factory work modes may be written")
        phase = "model/firmware preflight"
        try:
            self._verify_identity()
            phase = "calibration preflight"
            raw = self._board_stats()
            if not self._is_calibrated(raw):
                raise TelemetryError("Nano 3S is not calibrated")
            if accept_sample is not None:
                phase = "regulation preflight"
                if accept_sample(self._regulation_sample(raw)) is not True:
                    raise TelemetryError("Nano 3S regulation conditions changed")
        except (TelemetryError, OSError, ValueError):
            raise ProfileWriteError(CommandOutcome.NOT_SENT, phase) from None
        if before_send is not None:
            try:
                allowed = before_send() is True
            except Exception:
                allowed = False
            if not allowed:
                raise ProfileWriteError(CommandOutcome.NOT_SENT, "caller gate")

        result = self.miner.submit_command("ascset", f"0,workmode,set,{mode}")
        if (result.outcome is CommandOutcome.NOT_SENT
                or result.outcome is CommandOutcome.DEVICE_REPORTED_FAILURE):
            raise ProfileWriteError(result.outcome, "submission")
        statuses = result.response.get("STATUS") if isinstance(result.response, dict) else None
        # This firmware also returns an informational status for this exact acknowledgement.
        if (isinstance(statuses, list) and len(statuses) == 1
                and _successful_status_msg(result.response) == "ASC 0 set OK"):
            return CommandOutcome.DEVICE_REPORTED_SUCCESS
        raise ProfileWriteError(CommandOutcome.OUTCOME_UNKNOWN, "submission")
