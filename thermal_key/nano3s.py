"""Model-checked access to the published Avalon Nano 3S operator controls."""

import json
import re
import sys
from time import sleep

from nano3s_profile import FACTORY_PROFILES, Nano3SProfileClient
from telemetry import (TelemetryError, _entry, _integer, _number, _stats_field, _stats_text, _version,
                       nano3s_operating_metrics)
from thermal import CommandOutcome, Miner, TEMPERATURE_WARNING_C, _successful_status_msg


REFERENCE = "04c84d312a4e38c1efa437b086bbcb297749e77a"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,40}")
ACK = "ASC 0 set OK"
INFO = "ASC 0 set info: "
LED_MODES = {"day": 0, "dark": 1}
SETTINGS = ("work-mode", "work-level", "work-mode-level", "fan", "led-mode", "day-led", "night-lamp",
            "filter-clean")
REFERENCE_OPTIONS = {
    "help": "capabilities", "workmode": "settings / set work-mode", "worklevel": "settings / set work-level",
    "work_mode_lvl": "settings / set work-mode-level", "fan-spd": "set fan",
    "ledmode": "settings / set led-mode", "ledset": "settings / set day-led",
    "nightlamp": "set night-lamp", "filter-clean": "settings / set filter-clean",
    "lcd": "settings (readback only; selector IDs are not documented)",
    "wallpaper": "vendor tooling (signed payloads)", "voltage": "avalon status (readback only)",
    "volt-adjust-switch": "advanced tuning; no typed write",
    "frequency": "advanced tuning; no typed write", "reboot": "avalon reboot",
    "loop": "reference read-only option; no typed write", "hash-sn-read": "vendor service tooling (hardware identity)",
    "facopts": "vendor service tooling (factory configuration)", "faclock": "vendor service tooling (factory access)",
    "password": "vendor account tooling", "qr_auth": "vendor account tooling",
}
VALUE_COUNTS = dict(zip(SETTINGS, (1, 1, 2, 1, 1, 6, 2, 0)))


def _bounded(value, lower, upper):
    if not re.fullmatch(r"-?[0-9]{1,6}", value) or not lower <= int(value) <= upper:
        raise ValueError(f"Expected an integer between {lower} and {upper}")
    return int(value)


def _choice(value, choices):
    if value not in choices:
        raise ValueError("Expected one of: " + ", ".join(choices))
    return choices[value]


def encode_setting(setting, values):
    """Validate arity and fields before any network request; never forward raw input."""
    if setting not in VALUE_COUNTS or len(values) != VALUE_COUNTS[setting]:
        raise ValueError("Wrong number of values for the Nano 3S setting")
    if setting == "work-mode":
        mode = _choice(values[0].title(), FACTORY_PROFILES)
        return "workmode", f"set,{mode}", mode
    if setting == "work-level":
        level = _bounded(values[0], -128, 127)
        return "worklevel", f"set,{level}", level
    if setting == "work-mode-level":
        mode = _choice(values[0].title(), FACTORY_PROFILES)
        level = _bounded(values[1], -128, 127)
        return "work_mode_lvl", f"set,{mode},{level}", (mode, level)
    if setting == "fan":
        speed = -1 if values[0] == "auto" else _bounded(values[0], 15, 100)
        return "fan-spd", str(speed), speed
    if setting == "led-mode":
        mode = _choice(values[0], LED_MODES)
        return "ledmode", str(mode), mode
    if setting == "day-led":
        bounds = (5, 100, 100, 255, 255, 255)
        fields = tuple(_bounded(value, 0, high) for value, high in zip(values, bounds))
        return "ledset", "-".join(map(str, fields)), fields
    if setting == "night-lamp":
        mode = _choice(values[0], {"off": 0, "on": 1})
        duration = _bounded(values[1], 0, 65535)
        return "nightlamp", f"{mode}-{duration}", (mode, duration)
    return "filter-clean", "1", None


def _led_fields(text, key, count):
    value = _stats_field(text, key) or ""
    if not re.fullmatch(r"[0-9]{1,5}(?:-[0-9]{1,5}){" + str(count - 1) + r"}", value):
        return None
    return tuple(map(int, value.split("-")))


def decode_settings(compact, board):
    led = _led_fields(compact, "LED", 2)
    day_led = _led_fields(compact, "LEDUser", 6)
    lcd = _integer(_stats_field(compact, "LcdOnoff"), maximum=1)
    return {
        "light_mode": next((key for key, value in LED_MODES.items() if led and value == led[0]), None),
        "day_led": day_led,
        "lcd_on": bool(lcd) if lcd is not None else None,
        "lcd_view": _integer(_stats_field(compact, "LcdSwitch"), maximum=65535),
        "lcd_brightness_raw": _integer(_stats_field(compact, "LcdBright"), maximum=65535),
        "filter": _integer(_stats_field(compact, "Filter")),
        "work_level": _integer(_stats_field(compact, "LEVEL"), minimum=-128, maximum=127),
        "asic_max_temperature_c": _number(_stats_field(board, "TMax"), minimum=1, maximum=150),
    }


class Nano3SSettingsClient:
    def __init__(self, host, port=4028, timeout=3):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", host) or not 1 <= port <= 65535 or not 0 < timeout <= 5:
            raise ValueError("Expected one device host, a valid port, and a timeout up to five seconds")
        self.host, self.port, self.timeout = host, port, timeout
        self.miner = Miner(host, port, timeout, retries=0)

    def _identity(self):
        version = _entry(self.miner.cmd("version"), "VERSION")
        product = version.get("PROD") or version.get("MODEL") or version.get("Model")
        if not isinstance(product, str) or "".join(product.casefold().split()) not in {"avalonnano3s", "nano3s"}:
            raise TelemetryError("The target did not identify itself as an Avalon Nano 3S")
        firmware = _version(version.get("LVERSION"))
        if firmware is None:
            raise TelemetryError("The Nano 3S did not report a valid firmware identity")
        return firmware

    def _options(self):
        message = _successful_status_msg(self.miner.ascset("0,help"))
        if not message.startswith(INFO) or len(message) > 4096:
            raise TelemetryError("The device did not confirm its Nano 3S command list")
        names = [name.strip() for name in message[len(INFO):].split("|") if name.strip()]
        if "help" not in names or not all(NAME.fullmatch(name) for name in names):
            raise TelemetryError("The device returned a malformed Nano 3S command list")
        return set(names)

    def capabilities(self):
        firmware, advertised = self._identity(), self._options()
        return {
            "firmware": firmware, "reference_revision": REFERENCE,
            "options": {name: {"advertised": name in advertised, "support": REFERENCE_OPTIONS[name]}
                        for name in sorted(REFERENCE_OPTIONS)},
            "additional_advertised": sorted(advertised - REFERENCE_OPTIONS.keys()),
            "standby_control": False,
        }

    def _compact(self):
        return _stats_text(self.miner.cmd("litestats"))

    def _profile(self, firmware):
        profile = Nano3SProfileClient(self.host, self.port, self.timeout, firmware=firmware)
        profile.miner = self.miner
        return profile

    def settings(self):
        firmware = self._identity()
        compact = self.miner.cmd("litestats")
        text = _stats_text(compact)
        board = self._profile(firmware)._board_stats()
        return {"firmware": firmware, **nano3s_operating_metrics(compact), **decode_settings(text, board)}

    def _readback(self, option):
        if option in ("ledmode", "ledset"):
            text = self._compact()
            fields = _led_fields(text, "LED" if option == "ledmode" else "LEDUser", 2 if option == "ledmode" else 6)
            return fields[0] if fields and option == "ledmode" else fields
        if option not in ("workmode", "worklevel", "work_mode_lvl"):
            return None
        message = _successful_status_msg(self.miner.ascset(f"0,{option},get"))
        patterns = {"workmode": r"workmode ([0-2])", "worklevel": r"worklevel (-?[0-9]{1,3})",
                    "work_mode_lvl": r"workmode ([0-2]) worklevel (-?[0-9]{1,3})"}
        match = re.fullmatch(re.escape(INFO) + patterns[option], message)
        if not match:
            raise TelemetryError("The setting readback was not confirmed")
        values = tuple(map(int, match.groups()))
        return values[0] if len(values) == 1 else values

    def change(self, setting, values, *, firmware, apply=False):
        option, payload, expected = encode_setting(setting, values)
        if not apply or not _version(firmware):
            raise ValueError("Writes require --apply and an exact --firmware value")
        if self._identity() != firmware or option not in self._options():
            raise TelemetryError("The approved firmware or required Nano 3S option was not verified; nothing sent")
        performance = option in ("workmode", "worklevel", "work_mode_lvl")
        if performance or (option == "fan-spd" and expected not in (-1, 100)):
            profile = self._profile(firmware)
            board = profile._board_stats()
            sample = profile._regulation_sample(board)
            if not sample.active or sample.asic_max_temperature_c is None or sample.asic_max_temperature_c >= TEMPERATURE_WARNING_C:
                raise TelemetryError("A working miner with a cool measured ASIC is required; nothing sent")
            if performance and not profile._is_calibrated(board):
                raise TelemetryError("The Nano 3S is not calibrated; nothing sent")
        if option in ("ledset", "nightlamp") and self._readback("ledmode") != (0 if option == "ledset" else 1):
            raise TelemetryError("The required day or dark light mode was not verified; nothing sent")
        readable = option in ("workmode", "worklevel", "work_mode_lvl", "ledmode", "ledset")
        if readable and self._readback(option) == expected:
            return {"setting": setting, "outcome": "already_set"}
        reply = self.miner.submit_command("ascset", f"0,{option},{payload}")
        if reply.outcome is CommandOutcome.NOT_SENT:
            raise TelemetryError("The Nano 3S did not receive the command; it was not retried")
        if reply.outcome is CommandOutcome.DEVICE_REPORTED_FAILURE:
            raise TelemetryError("The Nano 3S rejected the command; it was not retried")
        message = _successful_status_msg(reply.response)
        expected_ack = f"{INFO}success set:{expected[0]} {expected[1]}" if option == "nightlamp" else ACK
        if readable:
            try:
                for delay in (0, 1, 2):
                    if delay:
                        sleep(delay)
                    if self._readback(option) == expected:
                        return {"setting": setting, "outcome": "confirmed"}
            except TelemetryError:
                pass
        elif message == expected_ack:
            return {"setting": setting, "outcome": "acknowledged_not_verified"}
        raise TelemetryError("Device did not confirm the requested setting; the write was not retried")


def configure_cli(parser):
    parser.add_argument("--host", required=True, help="Single Nano 3S host")
    parser.add_argument("--port", type=int, default=4028)
    parser.add_argument("--timeout", type=float, default=3)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("capabilities", help="Compare the device's options with the official reference")
    commands.add_parser("settings", help="Read operating state and available settings as JSON")
    setter = commands.add_parser("set", help="Explicitly apply one supported setting")
    setter.add_argument("--firmware", required=True, help="Exact firmware from capabilities")
    setter.add_argument("--apply", action="store_true", required=True)
    setter.add_argument("setting", choices=SETTINGS)
    setter.add_argument("values", nargs="*")


def run_cli(args):
    try:
        client = Nano3SSettingsClient(args.host, args.port, args.timeout)
        if args.action == "set":
            output = client.change(args.setting, args.values, firmware=args.firmware, apply=args.apply)
        else:
            output = getattr(client, args.action)()
        print(json.dumps(output, allow_nan=False, sort_keys=True))
    except (TelemetryError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2 if isinstance(error, ValueError) else 1
    return 0
