"""Explicit, read-back-verified pool configuration for supported ASIC miners."""

import ipaddress
import json
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from .telemetry import TelemetryError
    from .thermal import Miner, _valid_response_status, device_key_from_product
else:
    from telemetry import TelemetryError
    from thermal import Miner, _valid_response_status, device_key_from_product

POOL_ORDER = ("Ocean", "Braiins", "CKPool EU")
POOL_ENDPOINTS = {
    "Ocean": "stratum+tcp://mine.ocean.xyz:3334",
    "Braiins": "stratum+tcp://stratum.braiins.com:3333",
    "CKPool EU": "stratum+tcp://eusolo.ckpool.org:3333",
}


class PoolPlanError(TelemetryError):
    """A fail-closed pool-plan failure with a credential-safe phase marker."""

    def __init__(self, phase, target, error):
        self.phase = phase
        self.target = target
        self.step = getattr(error, "step", None)
        self.cause_type = getattr(error, "cause_type", type(error).__name__)
        self.acknowledgement = getattr(error, "acknowledgement", None)
        detail = f" ({self.step})" if self.step else ""
        ack = f" [{self.acknowledgement}]" if self.acknowledgement else ""
        super().__init__(f"Pool plan failed during {phase}{detail} for {target} ({self.cause_type}){ack}")


def _safe_acknowledgement(response):
    statuses = response.get("STATUS") if isinstance(response, dict) else None
    if not isinstance(statuses, list):
        return None
    for status in statuses:
        if not isinstance(status, dict) or status.get("STATUS") in ("S", "I"):
            continue
        state = status.get("STATUS")
        code = status.get("Code")
        message = status.get("Msg")
        if state not in {"E", "W"}:
            state = "unknown"
        if type(code) is not int or not 0 <= code <= 65535:
            code = None
        message = message.casefold() if isinstance(message, str) else ""
        prefix = "pool set error:"
        if message.startswith(prefix):
            message = message[len(prefix):].strip()
        if "username err" in message:
            category = "authentication_username"
        elif "userpass err" in message:
            category = "authentication_password"
        elif message.endswith("length is too long."):
            category = "parameter"
        elif any(word in message for word in (
            "password", "auth", "credential", "permission", "denied", "login",
        )):
            category = "authentication"
        elif any(word in message for word in (
            "parameter", "argument", "format", "invalid", "range", "index", "slot",
            "pool num must", "length is too long",
        )):
            category = "parameter"
        elif message == "the pool set error":
            category = "firmware_storage"
        elif any(word in message for word in ("unknown", "unsupported", "command")):
            category = "command"
        elif "pool" in message:
            category = "pool"
        else:
            category = "unclassified"
        result = f"status {state}" + (f", code {code}" if code is not None else "")
        return f"{result}, category {category}"
    return None


class PoolOperationError(TelemetryError):
    """A pool command failure identified without including device response data."""

    def __init__(self, step, cause=None, *, acknowledgement=None):
        self.step = step
        self.cause_type = type(cause).__name__ if cause is not None else "Rejected"
        self.acknowledgement = _safe_acknowledgement(acknowledgement)
        detail = f" [{self.acknowledgement}]" if self.acknowledgement else ""
        super().__init__(f"Pool operation was not confirmed at {step}{detail}")


def _valid_text(value, *, max_length=256):
    return (isinstance(value, str) and 0 < len(value) <= max_length
            and not any(char in value for char in ",\r\n\x00"))


def _worker_code(worker):
    return (isinstance(worker, str) and worker.isascii() and worker.isalnum()
            and len(worker) <= 32)


def pool_credentials(settings, worker):
    wallet = settings["payout_address"]
    account = settings["braiins_account"]
    password = settings["stratum_password"]
    if not all(_valid_text(value) for value in (wallet, account, password)):
        raise TelemetryError("Pool credentials are missing or invalid")
    if not _worker_code(worker):
        raise TelemetryError("Miner worker code is invalid")
    return [
        ("Ocean", POOL_ENDPOINTS["Ocean"], f"{wallet}.{worker}", password),
        ("Braiins", POOL_ENDPOINTS["Braiins"], f"{account}.{worker}", password),
        ("CKPool EU", POOL_ENDPOINTS["CKPool EU"], f"{wallet}.{worker}", password),
    ]


def validate_miner_settings(settings):
    if (not _valid_text(settings.get("web_username"))
            or not _valid_text(settings.get("web_password"))
            or not _worker_code(settings.get("worker"))):
        raise TelemetryError("Miner control settings are missing or invalid")


def _pool_label(url, port=None):
    value = f"{url}:{port}" if port is not None else url
    if isinstance(value, str) and "://" not in value:
        value = f"stratum+tcp://{value}"
    return next((name for name, endpoint in POOL_ENDPOINTS.items() if value == endpoint), "Other")


def nerdqx_pool_credentials(settings, worker):
    wallet, password = settings["payout_address"], settings["stratum_password"]
    if not _valid_text(wallet) or not _valid_text(password):
        raise TelemetryError("Pool values are missing or invalid")
    if not _worker_code(worker):
        raise TelemetryError("Miner worker code is invalid")
    return {
        "stratumURL": "mine.ocean.xyz", "stratumPort": 3334,
        "stratumUser": f"{wallet}.{worker}", "stratumPassword": password,
        "stratumTLS": False, "stratumEnonceSubscribe": True,
        "fallbackStratumURL": "eusolo.ckpool.org", "fallbackStratumPort": 3333,
        "fallbackStratumUser": f"{wallet}.{worker}",
        "fallbackStratumPassword": password, "fallbackStratumTLS": False,
        "fallbackStratumEnonceSubscribe": False,
    }


def _nerdqx_pool_fields(info):
    """Extract the configured slots exposed by the NerdQX info endpoint."""
    visible_fields = ("stratumURL", "stratumPort", "stratumUser", "stratumTLS",
                      "stratumEnonceSubscribe", "fallbackStratumURL", "fallbackStratumPort",
                      "fallbackStratumUser", "fallbackStratumTLS", "fallbackStratumEnonceSubscribe")
    if all(field in info for field in visible_fields):
        return {**{field: info[field] for field in visible_fields},
                "stratumPassword": None, "fallbackStratumPassword": None}
    raise TelemetryError("NerdQX pool data is missing or incomplete")


class NerdQXPoolController:
    """Use a local NerdQX HTTP API for its two failover slots."""

    def __init__(self, settings, gate_status):
        self.settings = settings
        self.gate_status = gate_status
        base = settings["url"].rstrip("/")
        parsed = urlsplit(base)
        try:
            local_host = ipaddress.ip_address(parsed.hostname)
        except (TypeError, ValueError):
            local_host = None
        if (parsed.scheme != "http" or local_host is None or not local_host.is_private
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise TelemetryError("NerdQX API must use a plain local HTTP base URL")
        self.info_url = f"{base}/api/system/info"
        self.update_url = f"{base}/api/system"

    def _request(self, url, method="GET", payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(url, data=data, method=method, headers={
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if data is not None else {}),
        })
        try:
            class NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, *_args, **_kwargs):
                    return None

            with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=5) as response:
                if response.status not in {200, 204}:
                    raise TelemetryError("NerdQX did not confirm the pool API request")
                body = response.read(65537)
                if len(body) > 65536:
                    raise TelemetryError("NerdQX API response exceeded its size limit")
                result = json.loads(body) if body else {}
        except (OSError, URLError, ValueError, json.JSONDecodeError) as error:
            raise TelemetryError("NerdQX pool API request failed; no retry was made") from error
        if not isinstance(result, dict):
            raise TelemetryError("NerdQX API returned invalid data")
        return result

    def _read_info(self):
        return self._request(self.info_url)

    def _validate_identity(self, info):
        if info.get("deviceModel") != "NerdQX":
            raise TelemetryError("NerdQX model identity did not match")
        stratum = info.get("stratum")
        if not isinstance(stratum, dict) or stratum.get("poolMode") != 0:
            raise TelemetryError("NerdQX is not in failover mode")

    def preflight(self):
        if self.gate_status() is not None:
            raise TelemetryError("NerdQX is not powered and monitored")
        self._validate_identity(self._read_info())
        if self.gate_status() is not None:
            raise TelemetryError("NerdQX power or monitoring changed during preflight")

    def inspect(self, desired):
        self.preflight()
        info = self._read_info()
        self._validate_identity(info)
        if self.gate_status() is not None:
            raise TelemetryError("NerdQX power or monitoring changed during readback")
        current = _nerdqx_pool_fields(info)
        worker_matches = all(current.get(field) == desired[field] for field in (
            "stratumUser", "fallbackStratumUser",
        ))
        visible = {field: value for field, value in desired.items()
                   if field not in {"stratumPassword", "fallbackStratumPassword"}}
        matches = all(current.get(field) == expected for field, expected in visible.items())
        order = [
            _pool_label(current.get("stratumURL"), current.get("stratumPort")),
            _pool_label(current.get("fallbackStratumURL"), current.get("fallbackStratumPort")),
        ]
        return {"matches": matches, "worker_matches": worker_matches, "pool_order": order,
                "password_readback_supported": False}

    def apply(self, desired):
        self.preflight()
        if self.gate_status() is not None:
            raise TelemetryError("NerdQX power or monitoring changed during pool configuration")
        self._request(self.update_url, "PATCH", desired)
        if self.gate_status() is not None:
            raise TelemetryError("NerdQX power or monitoring changed during pool configuration")
        info = self._read_info()
        self._validate_identity(info)
        current = _nerdqx_pool_fields(info)
        if any(current.get(field) != expected for field, expected in desired.items()
               if field not in {"stratumPassword", "fallbackStratumPassword"}):
            raise TelemetryError("NerdQX pool settings readback did not match")
        return ("Ocean", "CKPool EU")


class PoolWriteMiner(Miner):
    """Permit only pool readback and the reviewed pool-write commands."""

    def _decode_response(self, command, response):
        try:
            return super()._decode_response(command, response)
        except json.JSONDecodeError:
            if command != "setpool":
                raise
            # Canaan's successful setpool acknowledgement embeds unescaped LF.
            parsed = json.loads(response.decode(), strict=False)
            rows = parsed.get("STATUS") if isinstance(parsed, dict) else None
            row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
            msg = row.get("Msg") if isinstance(row, dict) else None
            if (not isinstance(msg, str) or row.get("Code") != 133 or row.get("STATUS") != "S"
                    or not msg.startswith("Pool set info: \npool ")
                    or not msg.endswith("\nPlease reboot miner to make config work.\n")):
                raise ValueError("Invalid setpool acknowledgement") from None
            return {"STATUS": [{"STATUS": "S", "Code": 133, "Msg": "Please reboot miner"}]}

    def cmd(self, command, param=None):
        if command in {"version", "pools"} and param is None:
            return super().cmd(command)
        if command in {"setpool", "poolpriority"} and isinstance(param, str):
            return super().cmd(command, param)
        raise TelemetryError("Unsupported pool-control command")


class CanaanPoolController:
    def __init__(self, coordinator, settings):
        self.coordinator = coordinator
        self.settings = settings
        self.miner = PoolWriteMiner(
            coordinator.settings["host"], coordinator.settings["port"],
            timeout=coordinator.settings["timeout"], retries=0,
        )

    def preflight(self):
        validate_miner_settings(self.settings)
        if self.coordinator.gate_status() is not None:
            raise PoolOperationError("power/monitor gate")
        try:
            version = self.miner.cmd("version")
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolOperationError("version request", error) from None
        if not isinstance(version, dict) or not _valid_response_status(version, required=True):
            raise PoolOperationError("version acknowledgement")
        rows = version.get("VERSION")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise PoolOperationError("version identity fields")
        product = rows[0].get("PROD") or rows[0].get("MODEL")
        expected_model = self.settings.get("model")
        if (not isinstance(expected_model, str)
                or device_key_from_product(product) != device_key_from_product(expected_model)):
            raise PoolOperationError("configured model identity")
        try:
            slot_indexes = set(self.read_slots())
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolOperationError("pool slot preflight", error) from None
        if slot_indexes != {0, 1, 2}:
            raise PoolOperationError("exactly three pool slots")

    def read_slots(self):
        response = self.miner.cmd("pools")
        if not isinstance(response, dict) or not _valid_response_status(response, required=True):
            raise TelemetryError("Miner pool readback failed")
        rows = response.get("POOLS")
        if not isinstance(rows, list) or len(rows) != 3:
            raise TelemetryError("Miner pool slot count is not three")
        slots = {}
        for row in rows:
            if not isinstance(row, dict):
                raise TelemetryError("Miner pool slot data is invalid")
            index = row.get("POOL")
            if type(index) is not int or index not in {0, 1, 2} or index in slots:
                raise TelemetryError("Miner pool slot indexes are invalid")
            url, user, priority = row.get("URL"), row.get("User"), row.get("Priority")
            if (not isinstance(url, str) or not isinstance(user, str)
                    or type(priority) is not int or priority not in {0, 1, 2}):
                raise TelemetryError("Miner pool slot readback is incomplete")
            slots[index] = (url, user, priority)
        return slots

    def inspect(self, desired):
        self.preflight()
        current = self.read_slots()
        expected = {index: (slot[1], slot[2], index) for index, slot in enumerate(desired)}
        endpoints_match = all(current[index][0] == expected[index][0] for index in range(3))
        worker_matches = all(current[index][1] == expected[index][1] for index in range(3))
        priorities_match = all(current[index][2] == expected[index][2] for index in range(3))
        pool_order = [_pool_label(url) for _, (url, _user, _priority) in
                      sorted(current.items(), key=lambda item: item[1][2])]
        return {"matches": endpoints_match and worker_matches and priorities_match,
                "pool_order": pool_order, "worker_matches": worker_matches,
                "priority_matches": priorities_match, "password_readback_supported": False}

    def apply(self, slot_settings):
        validate_miner_settings(self.settings)
        local_user, local_password = self.settings["web_username"], self.settings["web_password"]
        activation_pending = False
        # Stage fallbacks before replacing the working primary slot.
        for index in (1, 2, 0):
            if self.coordinator.gate_status() is not None:
                raise TelemetryError("Miner power or monitoring changed during pool configuration")
            _name, url, pool_user, pool_password = slot_settings[index]
            parameter = ",".join((local_user, local_password, str(index), url, pool_user, pool_password))
            try:
                response = self.miner.cmd("setpool", parameter)
            except (TelemetryError, OSError, ValueError) as error:
                raise PoolOperationError(f"setpool slot {index}", error) from None
            if not isinstance(response, dict) or not _valid_response_status(response, required=True):
                raise PoolOperationError(f"setpool slot {index} acknowledgement", acknowledgement=response)
            activation_pending |= any(
                entry.get("Code") == 133 and entry.get("STATUS") == "S"
                and isinstance(entry.get("Msg"), str) and "please reboot miner" in entry["Msg"].casefold()
                for entry in response["STATUS"]
            )
        if self.coordinator.gate_status() is not None:
            raise TelemetryError("Miner power or monitoring changed during pool configuration")
        readback = self._read_applied_slots(slot_settings, activation_pending)
        if all(readback[index][2] == index for index in range(3)):
            return tuple(slot[0] for slot in slot_settings)
        if self.coordinator.gate_status() is not None:
            raise TelemetryError("Miner power or monitoring changed during pool configuration")
        try:
            priority = self.miner.cmd("poolpriority", "0,1,2")
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolOperationError("poolpriority command", error) from None
        if not isinstance(priority, dict) or not _valid_response_status(priority, required=True):
            raise PoolOperationError("poolpriority acknowledgement", acknowledgement=priority)
        readback = self._read_applied_slots(slot_settings, False)
        if any(readback[index][2] != index for index in range(3)):
            raise PoolOperationError("pool priority readback mismatch")
        return tuple(slot[0] for slot in slot_settings)

    def _read_applied_slots(self, slot_settings, activation_pending):
        try:
            readback = self.read_slots()
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolOperationError("pool slot readback", error) from None
        if self.coordinator.gate_status() is not None:
            raise TelemetryError("Miner power or monitoring changed during pool readback")
        if any(readback[index][:2] != slot_settings[index][1:3] for index in range(3)):
            if activation_pending:
                raise PoolOperationError("firmware acknowledged slots; miner restart requested, activation not verified")
            raise PoolOperationError("pool slot readback mismatch")
        return readback


def apply_pool_plan(canaan_controllers, miner_settings, values, nerdqx_controller, nerdqx_desired):
    """Preflight the entire fleet, then apply each miner once with no retry."""
    ordered = sorted(canaan_controllers)
    for index, key in enumerate(ordered, start=1):
        try:
            canaan_controllers[key].preflight()
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolPlanError("Canaan preflight", f"unit {index}", error) from None
    try:
        nerdqx_controller.preflight()
    except (TelemetryError, OSError, ValueError) as error:
        raise PoolPlanError("NerdQX preflight", "NerdQX", error) from None

    for index, key in enumerate(ordered, start=1):
        try:
            slots = pool_credentials(values, miner_settings[key]["worker"])
            canaan_controllers[key].apply(slots)
        except (TelemetryError, OSError, ValueError) as error:
            raise PoolPlanError("Canaan apply", f"unit {index}", error) from None
    try:
        nerdqx_controller.apply(nerdqx_desired)
    except (TelemetryError, OSError, ValueError) as error:
        raise PoolPlanError("NerdQX apply", "NerdQX", error) from None
