"""
config.py

Configuration loading and validation.

This module is the ONLY place that reads environment variables.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from device_registry import (
    PROFILE_SCHEMA_VERSION,
    RESEARCH_PROFILE_IDS,
    apply_profile,
    registered_profile_ids,
)
from models import DeviceConfig, DeviceType

###############################################################################
# Defaults
###############################################################################

DEFAULT_MOCHAD_HOST = "mochad"
DEFAULT_MOCHAD_PORT = 1099

DEFAULT_MQTT_HOST = "mosquitto"
DEFAULT_MQTT_PORT = 1883

DEFAULT_DISCOVERY_PREFIX = "homeassistant"
DEFAULT_DISCOVERY_REGISTRY_PATH = "/config/discovery_registry.json"
DEFAULT_CONFIG_FILE = "/config/bridge.json"
DEFAULT_BASE_TOPIC = "x10"
DEFAULT_CONFIG_RELOAD_INTERVAL_SECONDS = 5.0
DEFAULT_MOCHAD_IDLE_TIMEOUT_SECONDS = 120.0
DEFAULT_COMMAND_QUEUE_TTL_SECONDS = 60.0
DEFAULT_COMMAND_REPEATS = 1
DEFAULT_COMMAND_REPEAT_DELAY_MS = 150
MAX_COMMAND_REPEATS = 5
MAX_COMMAND_REPEAT_DELAY_MS = 5000

DEFAULT_LOG_LEVEL = "INFO"

LOG_FORMAT = (
    "%(asctime)s "
    "%(name)s "
    "[%(levelname)s]: "
    "%(message)s"
)


###############################################################################
# Configuration Exception
###############################################################################


class ConfigError(RuntimeError):
    """Raised when configuration is invalid."""


class ConfigFileWriteError(RuntimeError):
    """Raised when an optional runtime config file cannot be created."""


###############################################################################
# Main Configuration
###############################################################################


@dataclass(slots=True, frozen=True)
class MqttTlsConfig:
    """MQTT TLS settings parsed from the environment."""

    enabled: bool = False
    ca_file: str | None = None
    cert_file: str | None = None
    key_file: str | None = None
    key_password: str | None = field(default=None, repr=False)


@dataclass(slots=True, frozen=True)
class Config:

    mochad_host: str
    mochad_port: int

    mqtt_host: str
    mqtt_port: int

    mqtt_username: str | None
    mqtt_password: str | None = field(repr=False)
    mqtt_tls: MqttTlsConfig

    mqtt_base_topic: str
    mqtt_discovery_prefix: str

    log_level: str

    config_file: str | None = None

    config_reload_interval_seconds: float = (
        DEFAULT_CONFIG_RELOAD_INTERVAL_SECONDS
    )

    command_queue_ttl_seconds: float = DEFAULT_COMMAND_QUEUE_TTL_SECONDS

    mochad_idle_timeout_seconds: float = DEFAULT_MOCHAD_IDLE_TIMEOUT_SECONDS

    use_friendly_names: bool = True

    allow_experimental_profiles: bool = False

    devices: dict[str, DeviceConfig] = field(default_factory=dict)

    optimistic_updates: bool = True

    status_refresh_on_connect: bool = True

    discovery_enabled: bool = True

    discovery_republish: bool = True

    discovery_cleanup: bool = False

    discovery_registry_path: str = DEFAULT_DISCOVERY_REGISTRY_PATH

    enable_maintenance_buttons: bool = False

    x10_housecodes: frozenset[str] | None = None

    debug_wire: bool = False


###############################################################################
# Environment Helpers
###############################################################################


def _get_env(
    name: str,
    default: str | None = None,
) -> str | None:
    """
    Read an environment variable.

    Empty strings are treated as unset.
    """

    value = os.getenv(name)

    if value is None:
        return default

    value = value.strip()

    if value == "":
        return default

    return value


def _get_int(
    name: str,
    default: int,
) -> int:

    value = _get_env(name)

    if value is None:
        return default

    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(
            f"{name} must be an integer. Got '{value}'."
        ) from exc


def _get_bool(
    name: str,
    default: bool = False,
) -> bool:

    value = _get_env(name)

    if value is None:
        return default

    normalized = value.strip().lower()

    if normalized in {"1", "true", "yes", "on"}:
        return True

    if normalized in {"0", "false", "no", "off"}:
        return False

    raise ConfigError(
        f"{name} must be a boolean. Got '{value}'."
    )


def _get_float(
    name: str,
    default: float,
) -> float:

    value = _get_env(name)

    if value is None:
        return default

    try:
        parsed = float(value)
    except ValueError as exc:
        raise ConfigError(
            f"{name} must be a number. Got '{value}'."
        ) from exc

    if not math.isfinite(parsed) or parsed <= 0:
        raise ConfigError(
            f"{name} must be greater than zero. Got '{value}'."
        )

    return parsed


def _get_secret(
    name: str,
    file_name: str,
) -> str | None:
    """
    Read a secret value directly or from a Docker-secret-compatible file.

    The secret contents are never logged. Files commonly include a trailing
    newline, so only line endings are removed.
    """

    value = _get_env(name)
    file_path = _get_env(file_name)

    if value is not None and file_path is not None:
        raise ConfigError(
            f"Set only one of {name} or {file_name}."
        )

    if file_path is None:
        return value

    try:
        secret = Path(file_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(
            f"{file_name} points to an unreadable file '{file_path}': {exc}"
        ) from exc

    secret = secret.rstrip("\r\n")

    if secret == "":
        return None

    return secret


def _load_mqtt_tls_config() -> MqttTlsConfig:
    enabled = _get_bool("MQTT_TLS_ENABLED", False)
    ca_file = _get_env("MQTT_TLS_CA_FILE")
    cert_file = _get_env("MQTT_TLS_CERT_FILE")
    key_file = _get_env("MQTT_TLS_KEY_FILE")
    key_password = _get_secret(
        "MQTT_TLS_KEY_PASSWORD",
        "MQTT_TLS_KEY_PASSWORD_FILE",
    )

    tls_settings_configured = any(
        (
            ca_file,
            cert_file,
            key_file,
            key_password,
        )
    )

    if tls_settings_configured and not enabled:
        raise ConfigError(
            "MQTT_TLS_ENABLED must be true when MQTT TLS settings are configured."
        )

    if not enabled:
        return MqttTlsConfig()

    if bool(cert_file) != bool(key_file):
        raise ConfigError(
            "MQTT_TLS_CERT_FILE and MQTT_TLS_KEY_FILE must be set together."
        )

    if key_password is not None and key_file is None:
        raise ConfigError(
            "MQTT_TLS_KEY_PASSWORD requires MQTT_TLS_KEY_FILE."
        )

    return MqttTlsConfig(
        enabled=True,
        ca_file=ca_file,
        cert_file=cert_file,
        key_file=key_file,
        key_password=key_password,
    )


###############################################################################
# Device Parsing
###############################################################################


DEVICE_RE = re.compile(r"^[A-P](?:[1-9]|1[0-6])$", re.IGNORECASE)
HOUSE_CODE_RE = re.compile(r"^[A-P]$", re.IGNORECASE)


def _normalize_address(address: str) -> str:

    address = address.strip().upper()

    if not DEVICE_RE.fullmatch(address):
        raise ConfigError(
            f"Invalid X10 address '{address}'."
        )

    return address


def _parse_device_type(value: str) -> DeviceType:

    value = value.strip().lower()

    if value == "light":
        return DeviceType.LIGHT

    if value == "switch":
        return DeviceType.SWITCH

    if value == "chime":
        return DeviceType.CHIME

    raise ConfigError(
        f"Unknown device type '{value}'."
    )


def _parse_device_type_and_profile(value: str) -> tuple[DeviceType, str | None]:
    normalized = value.strip().lower()

    if normalized in {"light", "switch", "chime"}:
        return _parse_device_type(value), None

    if (
        normalized in registered_profile_ids()
        or normalized in RESEARCH_PROFILE_IDS
    ):
        # Profile selection and lifecycle validation happen in apply_profile().
        # The placeholder type is replaced atomically only after validation.
        return DeviceType.SWITCH, normalized

    return _parse_device_type(value), None


def _display_name(
    address: str,
    name: str | None,
    use_friendly_names: bool,
) -> str:
    if not use_friendly_names:
        return address

    if name is None:
        return address

    name = name.strip()

    return name if name else address


def _parse_bounded_int(
    value: object,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"{field_name} must be an integer. Got '{value}'."
        ) from exc

    if parsed < minimum or parsed > maximum:
        raise ConfigError(
            f"{field_name} must be between {minimum} and {maximum}. "
            f"Got '{value}'."
        )

    return parsed


def _parse_command_repeats(
    value: object,
) -> int:
    return _parse_bounded_int(
        value,
        "command_repeats",
        1,
        MAX_COMMAND_REPEATS,
    )


def _parse_command_repeat_delay_ms(
    value: object,
) -> int:
    return _parse_bounded_int(
        value,
        "command_repeat_delay_ms",
        0,
        MAX_COMMAND_REPEAT_DELAY_MS,
    )


def _device_config(
    address: str,
    name: str,
    entity_type: DeviceType = DeviceType.SWITCH,
    command_repeats: object = DEFAULT_COMMAND_REPEATS,
    command_repeat_delay_ms: object = DEFAULT_COMMAND_REPEAT_DELAY_MS,
    profile: str | None = None,
    allow_experimental_profiles: bool = False,
) -> DeviceConfig:
    device = DeviceConfig(
        address=address,
        name=name,
        entity_type=entity_type,
        command_repeats=_parse_command_repeats(command_repeats),
        command_repeat_delay_ms=_parse_command_repeat_delay_ms(
            command_repeat_delay_ms
        ),
    )

    if profile is None:
        return device

    try:
        return apply_profile(
            device,
            profile,
            allow_experimental=allow_experimental_profiles,
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def parse_devices(
    raw: str | None,
    use_friendly_names: bool = True,
    allow_experimental_profiles: bool = False,
) -> dict[str, DeviceConfig]:

    devices: dict[str, DeviceConfig] = {}

    if not raw:
        return devices

    for entry in raw.split(","):

        entry = entry.strip()

        if not entry:
            continue

        parts = [x.strip() for x in entry.split(":")]

        #
        # Supported formats:
        #
        # A1
        #
        # A1:Living Room Lamp
        #
        # A1:Living Room Lamp:light
        #
        # A1:Living Room Lamp:light:3:150
        #

        if len(parts) == 1:

            address = _normalize_address(parts[0])

            devices[address] = _device_config(
                address=address,
                name=address,
            )

            continue

        if len(parts) == 2:

            address = _normalize_address(parts[0])

            devices[address] = _device_config(
                address=address,
                name=_display_name(
                    address,
                    parts[1],
                    use_friendly_names,
                ),
            )

            continue

        if len(parts) in {3, 4, 5}:

            address = _normalize_address(parts[0])

            repeats = (
                parts[3]
                if len(parts) >= 4 and parts[3]
                else DEFAULT_COMMAND_REPEATS
            )
            repeat_delay_ms = (
                parts[4]
                if len(parts) >= 5 and parts[4]
                else DEFAULT_COMMAND_REPEAT_DELAY_MS
            )

            entity_type, profile = _parse_device_type_and_profile(parts[2])

            devices[address] = _device_config(
                address=address,
                name=_display_name(
                    address,
                    parts[1],
                    use_friendly_names,
                ),
                entity_type=entity_type,
                command_repeats=repeats,
                command_repeat_delay_ms=repeat_delay_ms,
                profile=profile,
                allow_experimental_profiles=allow_experimental_profiles,
            )

            continue

        raise ConfigError(
            f"Invalid X10_DEVICES entry '{entry}'."
        )

    return devices


def parse_device_config(
    raw: object,
    use_friendly_names: bool = True,
    allow_experimental_profiles: bool = False,
) -> dict[str, DeviceConfig]:
    """
    Parse device configuration from the optional JSON config file.

    Supported forms:

    - "A1:Living Room Lamp:light,A2:Coffee Maker:switch"
    - [{"address": "A1", "name": "Living Room Lamp", "type": "light"}]
    - {"A1": "Living Room Lamp", "A2": {"name": "Coffee Maker", "type": "switch"}}
    """

    if raw is None:
        return {}

    if isinstance(raw, str):
        return parse_devices(
            raw,
            use_friendly_names=use_friendly_names,
            allow_experimental_profiles=allow_experimental_profiles,
        )

    if isinstance(raw, list):
        return _parse_device_list(
            raw,
            use_friendly_names,
            allow_experimental_profiles,
        )

    if isinstance(raw, dict):
        return _parse_device_mapping(
            raw,
            use_friendly_names,
            allow_experimental_profiles,
        )

    raise ConfigError(
        "Config file field 'devices' must be a string, list, or object."
    )


def _parse_device_list(
    raw: list,
    use_friendly_names: bool,
    allow_experimental_profiles: bool,
) -> dict[str, DeviceConfig]:
    devices: dict[str, DeviceConfig] = {}

    for item in raw:
        if not isinstance(item, dict):
            raise ConfigError(
                "Config file device list entries must be objects."
            )

        address = _normalize_address(str(item.get("address", "")))
        name = item.get("name")
        entity_type = item.get("type", item.get("entity_type", "switch"))
        profile = item.get("profile")
        if profile is None:
            entity_type, profile = _parse_device_type_and_profile(
                str(entity_type)
            )
        else:
            entity_type = _parse_device_type(str(entity_type))
        repeats = item.get(
            "command_repeats",
            item.get("repeats", DEFAULT_COMMAND_REPEATS),
        )
        repeat_delay_ms = item.get(
            "command_repeat_delay_ms",
            item.get("repeat_delay_ms", DEFAULT_COMMAND_REPEAT_DELAY_MS),
        )

        devices[address] = _device_config(
            address=address,
            name=_display_name(
                address,
                None if name is None else str(name),
                use_friendly_names,
            ),
            entity_type=entity_type,
            command_repeats=repeats,
            command_repeat_delay_ms=repeat_delay_ms,
            profile=None if profile is None else str(profile),
            allow_experimental_profiles=allow_experimental_profiles,
        )

    return devices


def _parse_device_mapping(
    raw: dict,
    use_friendly_names: bool,
    allow_experimental_profiles: bool,
) -> dict[str, DeviceConfig]:
    devices: dict[str, DeviceConfig] = {}

    for raw_address, value in raw.items():
        address = _normalize_address(str(raw_address))

        if isinstance(value, str):
            devices[address] = _device_config(
                address=address,
                name=_display_name(
                    address,
                    value,
                    use_friendly_names,
                ),
            )
            continue

        if isinstance(value, dict):
            name = value.get("name")
            entity_type = value.get(
                "type",
                value.get("entity_type", "switch"),
            )
            profile = value.get("profile")
            if profile is None:
                entity_type, profile = _parse_device_type_and_profile(
                    str(entity_type)
                )
            else:
                entity_type = _parse_device_type(str(entity_type))
            repeats = value.get(
                "command_repeats",
                value.get("repeats", DEFAULT_COMMAND_REPEATS),
            )
            repeat_delay_ms = value.get(
                "command_repeat_delay_ms",
                value.get("repeat_delay_ms", DEFAULT_COMMAND_REPEAT_DELAY_MS),
            )
            devices[address] = _device_config(
                address=address,
                name=_display_name(
                    address,
                    None if name is None else str(name),
                    use_friendly_names,
                ),
                entity_type=entity_type,
                command_repeats=repeats,
                command_repeat_delay_ms=repeat_delay_ms,
                profile=None if profile is None else str(profile),
                allow_experimental_profiles=allow_experimental_profiles,
            )
            continue

        raise ConfigError(
            "Config file device object values must be strings or objects."
        )

    return devices


def parse_housecodes(raw: str | None) -> frozenset[str] | None:
    if not raw:
        return None

    value = raw.strip().upper()

    if value in {"*", "A-P", "A...P"}:
        return None

    housecodes: set[str] = set()

    for part in re.split(r"[\s,]+", value):
        if not part:
            continue

        if "-" in part:
            start, end = _parse_housecode_range(part)
            housecodes.update(
                chr(code)
                for code in range(ord(start), ord(end) + 1)
            )
            continue

        for character in part:
            if not HOUSE_CODE_RE.fullmatch(character):
                raise ConfigError(
                    f"Invalid X10 house code '{character}' in X10_HOUSECODES."
                )

            housecodes.add(character)

    if not housecodes:
        return None

    return frozenset(sorted(housecodes))


def _parse_housecode_range(value: str) -> tuple[str, str]:
    parts = value.split("-")

    if len(parts) != 2:
        raise ConfigError(
            f"Invalid X10_HOUSECODES range '{value}'."
        )

    start = parts[0].strip()
    end = parts[1].strip()

    if (
        len(start) != 1
        or len(end) != 1
        or not HOUSE_CODE_RE.fullmatch(start)
        or not HOUSE_CODE_RE.fullmatch(end)
        or start > end
    ):
        raise ConfigError(
            f"Invalid X10_HOUSECODES range '{value}'."
        )

    return start, end


###############################################################################
# Loader
###############################################################################


def _load_config_file(path: str | None) -> dict:
    if path is None:
        return {}

    config_path = Path(path)
    if not config_path.exists():
        return {}

    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(
            f"BRIDGE_CONFIG_FILE points to an unreadable file '{path}': {exc}"
        ) from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"BRIDGE_CONFIG_FILE '{path}' is not valid JSON: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ConfigError(
            f"BRIDGE_CONFIG_FILE '{path}' must contain a JSON object."
        )

    _validate_profile_schema_version(data)
    return data


def _validate_profile_schema_version(data: dict) -> None:
    """Accept historical v1 selection syntax and the current v2 syntax."""

    version = data.get("profile_schema_version", 1)
    if type(version) is not int:
        raise ConfigError(
            "Config file field 'profile_schema_version' must be integer 1 or 2."
        )
    if version not in {1, PROFILE_SCHEMA_VERSION}:
        raise ConfigError(
            "Config file field 'profile_schema_version' is unsupported: "
            f"{version!r}."
        )


def _device_to_file_payload(device: DeviceConfig) -> dict:
    payload = {
        "address": device.address,
        "name": device.name,
        "type": device.entity_type.name.lower(),
        "command_repeats": device.command_repeats,
        "command_repeat_delay_ms": device.command_repeat_delay_ms,
    }

    if device.profile is not None:
        payload["profile"] = device.profile

    return payload


def _config_file_payload(config: Config) -> dict:
    payload: dict[str, object] = {
        "profile_schema_version": PROFILE_SCHEMA_VERSION,
        "profiles": {
            "allow_experimental": config.allow_experimental_profiles,
        },
        "use_friendly_names": config.use_friendly_names,
        "devices": [
            _device_to_file_payload(device)
            for device in sorted(
                config.devices.values(),
                key=lambda item: item.address,
            )
        ],
    }

    return payload


def create_config_file_if_missing(config: Config) -> bool:
    """
    Create the optional editable bridge config file from active config.

    Only bridge-owned device settings are written. Transport credentials,
    passwords, TLS key paths, and broker settings stay environment-only.
    """

    if config.config_file is None:
        return False

    config_path = Path(config.config_file)
    if config_path.exists():
        return False

    payload = _config_file_payload(config)
    temporary_path = config_path.with_suffix(config_path.suffix + ".tmp")

    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(config_path)
    except OSError as exc:
        raise ConfigFileWriteError(
            f"Could not create bridge config file {config_path}: {exc}"
        ) from exc

    return True


def _file_bool(
    data: dict,
    key: str,
    default: bool,
) -> bool:
    if key not in data:
        return default

    value = data[key]

    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        normalized = value.strip().lower()

        if normalized in {"1", "true", "yes", "on"}:
            return True

        if normalized in {"0", "false", "no", "off"}:
            return False

    raise ConfigError(
        f"Config file field '{key}' must be a boolean."
    )


def _devices_from_sources(
    file_config: dict,
    use_friendly_names: bool,
    allow_experimental_profiles: bool,
) -> dict[str, DeviceConfig]:
    has_devices = "devices" in file_config
    has_x10_devices = "x10_devices" in file_config

    if has_devices and has_x10_devices:
        raise ConfigError(
            "Set only one of 'devices' or 'x10_devices' in BRIDGE_CONFIG_FILE."
        )

    if has_devices:
        return parse_device_config(
            file_config["devices"],
            use_friendly_names=use_friendly_names,
            allow_experimental_profiles=allow_experimental_profiles,
        )

    if has_x10_devices:
        return parse_devices(
            str(file_config["x10_devices"]),
            use_friendly_names=use_friendly_names,
            allow_experimental_profiles=allow_experimental_profiles,
        )

    return parse_devices(
        _get_env("X10_DEVICES"),
        use_friendly_names=use_friendly_names,
        allow_experimental_profiles=allow_experimental_profiles,
    )


def _allow_experimental_profiles(file_config: dict) -> bool:
    profile_options = file_config.get("profiles", {})
    if not isinstance(profile_options, dict):
        raise ConfigError(
            "Config file field 'profiles' must be an object."
        )

    return _file_bool(
        profile_options,
        "allow_experimental",
        _get_bool("ALLOW_EXPERIMENTAL_PROFILES", False),
    )


def load_config() -> Config:
    config_file = _get_env("BRIDGE_CONFIG_FILE", DEFAULT_CONFIG_FILE)
    file_config = _load_config_file(config_file)
    use_friendly_names = _file_bool(
        file_config,
        "use_friendly_names",
        _get_bool("X10_USE_FRIENDLY_NAMES", True),
    )
    allow_experimental_profiles = _allow_experimental_profiles(file_config)

    config = Config(

        mochad_host=_get_env(
            "MOCHAD_HOST",
            DEFAULT_MOCHAD_HOST,
        ),

        mochad_port=_get_int(
            "MOCHAD_PORT",
            DEFAULT_MOCHAD_PORT,
        ),

        mqtt_host=_get_env(
            "MQTT_HOST",
            DEFAULT_MQTT_HOST,
        ),

        mqtt_port=_get_int(
            "MQTT_PORT",
            DEFAULT_MQTT_PORT,
        ),

        mqtt_username=_get_env(
            "MQTT_USERNAME",
        ),

        mqtt_password=_get_secret(
            "MQTT_PASSWORD",
            "MQTT_PASSWORD_FILE",
        ),

        mqtt_tls=_load_mqtt_tls_config(),

        mqtt_base_topic=_get_env(
            "MQTT_BASE_TOPIC",
            DEFAULT_BASE_TOPIC,
        ),

        mqtt_discovery_prefix=_get_env(
            "MQTT_DISCOVERY_PREFIX",
            DEFAULT_DISCOVERY_PREFIX,
        ),

        log_level=_get_env(
            "LOG_LEVEL",
            DEFAULT_LOG_LEVEL,
        ),

        config_file=config_file,

        config_reload_interval_seconds=_get_float(
            "BRIDGE_CONFIG_RELOAD_INTERVAL_SECONDS",
            DEFAULT_CONFIG_RELOAD_INTERVAL_SECONDS,
        ),

        command_queue_ttl_seconds=_get_float(
            "BRIDGE_COMMAND_QUEUE_TTL_SECONDS",
            DEFAULT_COMMAND_QUEUE_TTL_SECONDS,
        ),

        mochad_idle_timeout_seconds=_get_float(
            "MOCHAD_IDLE_TIMEOUT_SECONDS",
            DEFAULT_MOCHAD_IDLE_TIMEOUT_SECONDS,
        ),

        use_friendly_names=use_friendly_names,

        allow_experimental_profiles=allow_experimental_profiles,

        devices=_devices_from_sources(
            file_config,
            use_friendly_names,
            allow_experimental_profiles,
        ),

        discovery_enabled=_get_bool(
            "MQTT_DISCOVERY_ENABLED",
            True,
        ),

        discovery_cleanup=_get_bool(
            "DISCOVERY_CLEANUP",
            False,
        ),

        discovery_registry_path=_get_env(
            "DISCOVERY_REGISTRY_PATH",
            DEFAULT_DISCOVERY_REGISTRY_PATH,
        ),

        enable_maintenance_buttons=_get_bool(
            "ENABLE_MAINTENANCE_BUTTONS",
            False,
        ),

        x10_housecodes=parse_housecodes(
            _get_env("X10_HOUSECODES")
        ),

        debug_wire=_get_bool(
            "BRIDGE_DEBUG_WIRE",
            False,
        ),
    )

    _validate_config(config)
    return config


VALID_LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


def _validate_port(name: str, value: int) -> None:
    if not 1 <= value <= 65535:
        raise ConfigError(f"{name} must be between 1 and 65535, got {value}.")


def _validate_topic_prefix(name: str, value: str) -> None:
    if not value or not value.strip():
        raise ConfigError(f"{name} must not be empty.")
    if "+" in value or "#" in value:
        raise ConfigError(
            f"{name} must not contain MQTT wildcards (+ or #): {value!r}."
        )
    if value.startswith("/") or value.endswith("/"):
        raise ConfigError(
            f"{name} must not start or end with a slash: {value!r}."
        )
    if value.startswith("$"):
        raise ConfigError(
            f"{name} must not start with $ (reserved for the broker): {value!r}."
        )
    if "//" in value or any(ch.isspace() or ch == "\0" for ch in value):
        raise ConfigError(
            f"{name} must not contain empty levels, spaces or NUL: {value!r}."
        )


def _validate_config(config: Config) -> None:
    _validate_port("MOCHAD_PORT", config.mochad_port)
    _validate_port("MQTT_PORT", config.mqtt_port)
    _validate_topic_prefix("MQTT_BASE_TOPIC", config.mqtt_base_topic)
    if "/" in config.mqtt_base_topic:
        raise ConfigError("MQTT_BASE_TOPIC must contain exactly one topic level.")
    _validate_topic_prefix("MQTT_DISCOVERY_PREFIX", config.mqtt_discovery_prefix)
    if config.log_level.strip().upper() not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"LOG_LEVEL must be one of {', '.join(VALID_LOG_LEVELS)}, "
            f"got {config.log_level!r}."
        )


###############################################################################
# Logging
###############################################################################


class TimestampFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        from datetime import datetime

        return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")


def configure_logging(config: Config) -> None:

    handler = logging.StreamHandler()
    handler.setFormatter(TimestampFormatter(LOG_FORMAT))
    logging.basicConfig(
        level=getattr(
            logging,
            config.log_level.upper(),
        ),
        handlers=[handler],
    )
