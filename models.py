"""
models.py

Core data models for the MQTT <-> mochad bridge.

These models intentionally contain no application logic.
"""

from __future__ import annotations

import json
import re
from abc import ABC
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum, auto

###############################################################################
# Enumerations
###############################################################################


class Direction(Enum):
    """Direction of an X10 event."""

    RX = auto()
    TX = auto()


class Transport(Enum):
    """Transport used for an X10 event."""

    RF = auto()
    PL = auto()
    RFSEC = auto()
    RFCAM = auto()
    UNKNOWN = auto()


class Command(Enum):
    """Supported X10 commands."""

    ON = auto()
    OFF = auto()

    DIM = auto()
    BRIGHT = auto()

    ALL_LIGHTS_ON = auto()
    ALL_LIGHTS_OFF = auto()
    ALL_UNITS_OFF = auto()

    STATUS_REQUEST = auto()
    STATUS_ON = auto()
    STATUS_OFF = auto()

    UNKNOWN = auto()


class DeviceType(Enum):
    """Home Assistant entity type."""

    SWITCH = auto()
    LIGHT = auto()
    CHIME = auto()

class DeviceCapability(Enum):
    """Capabilities supported by an X10 device."""

    ACTION = auto()

    ON_OFF = auto()

    DIM = auto()

    STATUS = auto()

    ALL_LIGHTS = auto()

    ALL_UNITS = auto()


class OperationMode(Enum):
    """How a device behaves after receiving a command."""

    CONTINUOUS = auto()
    MOMENTARY = auto()
    ACTION = auto()
    SENSOR = auto()
    ALARM_SEQUENCE = auto()


class ChannelKind(Enum):
    """Secondary address/channel semantics for multi-address X10 devices."""

    MOTION = auto()
    DUSK_DAWN = auto()
    SENSOR = auto()
    FLOODLIGHT = auto()
    INTERNAL_OUTLET = auto()
    GROUPED_ADDRESS = auto()
    SECURITY_RF = auto()


class RfIdentity(Enum):
    """RF identity family used by mochad-redux event normalization."""

    STANDARD = auto()
    SECURITY = auto()

class BridgeHealth(Enum):
    """Overall bridge health."""

    STARTING = auto()

    MQTT_DISCONNECTED = auto()

    MOCHAD_DISCONNECTED = auto()

    SYNCHRONIZING = auto()

    ONLINE = auto()

    STOPPING = auto()


class BridgeCommand(Enum):
    """Supported bridge control commands."""

    STATUS = auto()
    SYNC = auto()
    REDISCOVER = auto()
    PRUNE_DISCOVERY = auto()
    RESET_DISCOVERY = auto()
    PING = auto()


class StateConfidence(str, Enum):
    """Why the bridge currently believes a device state."""

    UNKNOWN = "unknown"
    ASSUMED = "assumed"
    INFERRED = "inferred"
    REPORTED = "reported"
    OBSERVED = "observed"


class StateProvenance(str, Enum):
    """Source used to derive the current device state."""

    UNKNOWN = "unknown"
    MQTT_COMMAND = "mqtt_command"
    PROFILE_INFERENCE = "profile_inference"
    DEVICE_EVENT = "device_event"
    STATUS_SYNC = "status_sync"
    TRANSMITTED_EVENT = "transmitted_event"
    INDEPENDENT_RETURN = "independent_return"


class PhysicalConfirmation(str, Enum):
    """Independent physical observation of the current device outcome."""

    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"
    UNAVAILABLE = "unavailable"
    NOT_OBSERVED = "not_observed"
    OBSERVED = "observed"
    CONTRADICTED = "contradicted"


###############################################################################
# Configuration
###############################################################################


@dataclass(slots=True, frozen=True)
class SecondaryChannel:
    """Additional X10 address behavior derived from one configured address."""

    kind: ChannelKind
    offset: int = 0
    description: str = ""
    enabled_by_default: bool = True


@dataclass(slots=True, frozen=True)
class CommandSequence:
    """Intentional repeated or grouped command pattern."""

    name: str
    commands: tuple[Command, ...]
    repeatable: bool = True
    description: str = ""


@dataclass(slots=True, frozen=True)
class DeviceConfig:

    address: str

    name: str

    entity_type: DeviceType = DeviceType.SWITCH

    profile: str | None = None

    capabilities: frozenset[DeviceCapability] = field(
        default_factory=lambda: frozenset(
            {
                DeviceCapability.ON_OFF,
            }
        )
    )

    command_repeats: int = 1

    command_repeat_delay_ms: int = 150

    supported_commands: frozenset[Command] = field(default_factory=frozenset)

    stateful: bool = True

    repeatable_actions: frozenset[Command] = field(default_factory=frozenset)

    all_lights_on_response: bool = False

    all_lights_off_response: bool = False

    all_units_off_response: bool = True

    learned_addressing: bool = False

    secondary_channels: tuple[SecondaryChannel, ...] = ()

    exclusive_groups: frozenset[str] = field(default_factory=frozenset)

    operation_mode: OperationMode = OperationMode.CONTINUOUS

    command_sequences: tuple[CommandSequence, ...] = ()

    rf_identity: RfIdentity = RfIdentity.STANDARD

    def __post_init__(self) -> None:
        if self.entity_type == DeviceType.CHIME and not self.supported_commands:
            object.__setattr__(
                self,
                "capabilities",
                frozenset({DeviceCapability.ACTION}),
            )
            object.__setattr__(
                self,
                "supported_commands",
                frozenset({Command.ON}),
            )
            object.__setattr__(self, "stateful", False)
            object.__setattr__(
                self,
                "repeatable_actions",
                frozenset({Command.ON}),
            )
            object.__setattr__(self, "operation_mode", OperationMode.ACTION)
            return

        if self.supported_commands:
            return

        if self.entity_type == DeviceType.LIGHT:
            commands = frozenset(
                {
                    Command.ON,
                    Command.OFF,
                    Command.DIM,
                    Command.BRIGHT,
                }
            )
            capabilities = frozenset(
                {
                    DeviceCapability.ON_OFF,
                    DeviceCapability.DIM,
                }
            )
            all_lights_on_response = True
            all_lights_off_response = True
        else:
            commands = frozenset({Command.ON, Command.OFF})
            capabilities = frozenset({DeviceCapability.ON_OFF})
            all_lights_on_response = False
            all_lights_off_response = False

        object.__setattr__(self, "supported_commands", commands)
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(
            self,
            "all_lights_on_response",
            all_lights_on_response,
        )
        object.__setattr__(
            self,
            "all_lights_off_response",
            all_lights_off_response,
        )

###############################################################################
# Runtime State
###############################################################################


@dataclass(slots=True)
class DeviceState:
    """
    Current known state of a device.
    """

    address: str

    current_state: Command | None = None

    previous_state: Command | None = None

    last_seen: datetime | None = None

    last_changed: datetime | None = None

    pending_command: Command | None = None

    pending_request: SendDeviceCommandAction | None = None

    discovered: bool = False

    available: bool = False

    confidence: StateConfidence = StateConfidence.UNKNOWN

    provenance: StateProvenance = StateProvenance.UNKNOWN

    updated_at: datetime | None = None

    observed_at: datetime | None = None

    expires_at: datetime | None = None

    stale: bool = False

    physical_confirmation: PhysicalConfirmation = PhysicalConfirmation.UNKNOWN

    last_command_sent: Command | None = None

    @property
    def value(self) -> Command | None:
        """Backward-compatible state value alias."""

        return self.current_state


###############################################################################
# Events
###############################################################################


@dataclass(slots=True, frozen=True)
class BridgeEvent:
    """
    One parsed event from mochad.
    """

    timestamp: datetime

    direction: Direction

    transport: Transport

    command: Command


@dataclass(slots=True, frozen=True)
class DeviceEvent(BridgeEvent):
    """
    Event affecting a specific device.

    Example:

        Tx RF HouseUnit: A1 Func: On
    """

    address: str


@dataclass(slots=True, frozen=True)
class HouseEvent(BridgeEvent):
    """
    Event affecting an entire house code.

    Example:

        Tx PL House: A Func: All units off
    """

    house: str

@dataclass(slots=True, frozen=True)
class IgnoredRfEvent:
    raw: str


@dataclass(slots=True, frozen=True)
class UnknownEvent:

    timestamp: datetime

    raw: str

###############################################################################
# Status Snapshot
###############################################################################


@dataclass(slots=True)
class StatusSnapshot:
    """
    Result of parsing an 'st' response.
    """

    devices: dict[str, Command] = field(
        default_factory=dict
    )

    completed: bool = False


@dataclass(slots=True)
class MochadDiagnostics:
    """
    Latest diagnostic details reported by mochad-redux TCP diagnostics.
    """

    daemon: str | None = None

    version: str | None = None

    upstream_base: str | None = None

    diagnostics: bool | None = None

    json: bool | None = None

    single_line: bool | None = None

    raw_data: bool | None = None

    commands: tuple[str, ...] = ()

    legacy_commands: tuple[str, ...] = ()

    uptime_seconds: int | None = None

    usb_connected: bool | None = None

    controller: str | None = None

    endpoints_ready: bool | None = None

    transfers_ready: bool | None = None

    clients_total: int | None = None

    listeners: dict = field(default_factory=dict)

    last_updated: float | None = None

    health_last_updated: float | None = None

    health_updated_monotonic: float | None = None


class ConnectionState(Enum):
    """Connection state for MQTT and mochad."""

    DISCONNECTED = auto()
    CONNECTING = auto()
    CONNECTED = auto()
    SYNCHRONIZED = auto()

###############################################################################
# Bridge Statistics
###############################################################################


@dataclass(slots=True)
class BridgeStatistics:
    """
    Runtime statistics.
    """

    events_received: int = 0

    commands_sent: int = 0

    duplicates: int = 0

    state_changes: int = 0

    mqtt_connections: int = 0

    mqtt_disconnects: int = 0

    mqtt_reconnects: int = 0

    mochad_reconnects: int = 0

    discovery_messages: int = 0

    status_syncs: int = 0

    unknown_packets: int = 0


BridgeStats = BridgeStatistics


###############################################################################
# MQTT Payloads
###############################################################################


class JSONPayload:
    """Base class for MQTT JSON payloads."""

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

@dataclass(slots=True, frozen=True)
class DiscoveryPayload(JSONPayload):
    """
    Home Assistant MQTT Discovery payload.
    """

    name: str
    unique_id: str

    command_topic: str
    state_topic: str
    availability_topic: str

    payload_on: str = "ON"
    payload_off: str = "OFF"

    retain: bool = True

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


@dataclass(slots=True, frozen=True)
class DiscoveryMessage:
    """
    Home Assistant discovery message ready for MQTT transport.
    """

    topic: str

    payload: dict | str

    retain: bool = True


@dataclass(slots=True, frozen=True)
class EventPayload(JSONPayload):
    """
    MQTT event payload published to x10/<device>/event.
    """

    timestamp: str

    direction: str

    transport: str

    device: str

    command: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


@dataclass(slots=True, frozen=True)
class AvailabilityPayload(JSONPayload):
    """
    Bridge availability payload.
    """

    status: str

    def to_json(self) -> str:
        return self.status


@dataclass(slots=True, frozen=True)
class StatePayload(JSONPayload):
    """
    Device state payload.
    """

    state: str

    def to_json(self) -> str:
        return self.state

###############################################################################
# Bridge Actions
###############################################################################


@dataclass(slots=True, frozen=True)
class BridgeAction(ABC):
    """Base class for actions emitted by StateManager."""


@dataclass(slots=True, frozen=True)
class PublishStateAction(BridgeAction):

    address: str

    state: Command

    retain: bool = True


@dataclass(slots=True, frozen=True)
class PublishEventAction(BridgeAction):

    event: DeviceEvent


@dataclass(slots=True, frozen=True)
class PublishCommandEventAction(BridgeAction):

    address: str

    payload: dict

    retain: bool = False


@dataclass(slots=True, frozen=True)
class PublishAttributesAction(BridgeAction):

    address: str

    payload: dict

    retain: bool = True


@dataclass(slots=True, frozen=True)
class PublishDiscoveryAction(BridgeAction):

    address: str


@dataclass(slots=True, frozen=True)
class PublishAvailabilityAction(BridgeAction):

    online: bool


@dataclass(slots=True, frozen=True)
class PublishStatusAction(BridgeAction):

    status: str

    mqtt_connected: bool

    mochad_connected: bool

    retain: bool = True


@dataclass(slots=True, frozen=True)
class PublishBridgeResponseAction(BridgeAction):

    command: BridgeCommand | None

    success: bool

    message: str

    payload: dict = field(default_factory=dict)

    retain: bool = False


@dataclass(slots=True, frozen=True)
class SendMochadCommandAction(BridgeAction):

    command: str


@dataclass(slots=True, frozen=True)
class SendDeviceCommandAction(BridgeAction):

    address: str

    command: Command

    received_at: float

    stateful: bool


@dataclass(slots=True, frozen=True)
class RequestStatusAction(BridgeAction):
    """Issue an 'st' command."""


@dataclass(slots=True, frozen=True)
class LogUnknownEventAction(BridgeAction):

    event: UnknownEvent

@dataclass(
	slots=True,
	frozen=True,
	order=True,
)
class X10Address:
	"""
	Immutable normalized X10 device address.

	Examples

	    A1

	    P16
	"""

	house: str

	unit: int

	def __post_init__(self) -> None:

		object.__setattr__(
			self,
			"house",
			self.house.upper(),
		)

		if len(self.house) != 1:
			raise ValueError(
				f"Invalid house '{self.house}'."
			)

		if self.house < "A" or self.house > "P":
			raise ValueError(
				f"Invalid house '{self.house}'."
			)

		if self.unit < 1 or self.unit > 16:
			raise ValueError(
				f"Invalid unit '{self.unit}'."
			)

	def __str__(
		self,
	) -> str:

		return f"{self.house}{self.unit}"

	@property
	def topic(
		self,
	) -> str:
		"""
		MQTT-safe representation.
		"""

		return str(self)

	@classmethod
	def parse(
		cls,
		value: str,
	) -> X10Address:

		value = value.strip().upper()

		match = re.fullmatch(
			r"(?P<house>[A-P])(?P<unit>[1-9]|1[0-6])",
			value,
		)

		if match is None:
			raise ValueError(
				f"Invalid X10 address '{value}'."
			)

		return cls(
			house=match.group("house"),
			unit=int(match.group("unit")),
		)
