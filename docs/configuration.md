# Configuration

Runtime configuration is environment-based, with supported device settings
also persisted in `/config/bridge.json`.

## Upgrade notes

Check the deployment settings before you upgrade. The bridge now rejects
invalid topic prefixes and unknown log levels at startup.

- Set `MQTT_BASE_TOPIC` to one level, such as `x10`. Remove all slashes.
  Update command publishers and subscriptions to use the same base.
- `MQTT_DISCOVERY_PREFIX` can contain multiple levels. Remove leading,
  trailing and repeated slashes.
- Neither setting can start with `$` or contain whitespace, NUL, `+` or `#`.
- Set `LOG_LEVEL` to `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`.
  The bridge accepts uppercase and lowercase letters.

## Environment Variables

```text
MOCHAD_HOST
MOCHAD_PORT
MOCHAD_IDLE_TIMEOUT_SECONDS
PUID
PGID
TZ
UMASK
ALLOW_ROOT
MQTT_HOST
MQTT_PORT
MQTT_USERNAME
MQTT_PASSWORD
MQTT_PASSWORD_FILE
MQTT_TLS_ENABLED
MQTT_TLS_CA_FILE
MQTT_TLS_CERT_FILE
MQTT_TLS_KEY_FILE
MQTT_TLS_KEY_PASSWORD
MQTT_TLS_KEY_PASSWORD_FILE
MQTT_BASE_TOPIC
MQTT_DISCOVERY_PREFIX
MQTT_DISCOVERY_ENABLED
BRIDGE_CONFIG_FILE
BRIDGE_CONFIG_RELOAD_INTERVAL_SECONDS
BRIDGE_COMMAND_QUEUE_TTL_SECONDS
BRIDGE_HEALTH_MAX_AGE_SECONDS
BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS
BRIDGE_HEALTH_REQUIRE_CONNECTED
DISCOVERY_CLEANUP
DISCOVERY_REGISTRY_PATH
ENABLE_MAINTENANCE_BUTTONS
ALLOW_EXPERIMENTAL_PROFILES
X10_DEVICES
X10_USE_FRIENDLY_NAMES
X10_HOUSECODES
LOG_LEVEL
BRIDGE_DEBUG_WIRE
```

### Container health check

The bridge writes a JSON health record (`BRIDGE_HEALTH_FILE`) with a temporary
file and an atomic rename. It holds `status`, `timestamp`, `mqtt_connected`,
`mochad_connected`, `disconnected_since`, `usb_ready`, `usb_health_age_seconds`,
`last_event_timestamp`, and the dropped-publish and dropped-command counts.

`healthcheck.py` fails when the record is missing, stopped, or older than
`BRIDGE_HEALTH_MAX_AGE_SECONDS` (default 30). It also fails when MQTT or mochad
has been down longer than `BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS` (default
120). Set `BRIDGE_HEALTH_REQUIRE_CONNECTED=false` to check liveness only. The
older `<status> <timestamp>` file format is still read and counts as liveness
only.

These values correspond to the runtime parser in `config.py`; use
[`.env.example`](../.env.example) as the deployment template.

## Device Configuration

Compact device entries use:

```text
address:name:type:command_repeats:command_repeat_delay_ms
```

Example:

```text
X10_DEVICES=A1:Living Room Lamp:light:3:150,A2:Coffee Maker:switch:1:150
```

Repeat count defaults to `1`, delay defaults to `150` milliseconds, and only
`ON` and `OFF` repeat.

`BRIDGE_CONFIG_FILE` defaults to `/config/bridge.json`. When absent, it is
created from active environment-derived device settings. Existing files are
not overwritten. The bridge polls it at
`BRIDGE_CONFIG_RELOAD_INTERVAL_SECONDS`.

`MOCHAD_IDLE_TIMEOUT_SECONDS` (default `120`) must be finite and positive.
After a periodic health poll, the bridge reconnects if no data arrives within
this interval. A short timeout does not apply between polls. Quiet legacy
servers use TCP keepalive alone. Failed connections and immediate EOFs use
exponential backoff with jitter from 5 to 60 seconds. Incoming data resets it.

`BRIDGE_COMMAND_QUEUE_TTL_SECONDS` (default `60`) must be finite and positive.
Age starts at callback receipt. The bridge checks age and USB readiness before
each send, including repeats. The worker accepts up to 256 waiting callbacks.
It drops excess work and discards stale callbacks when the connection changes.
Offline, it keeps the latest stateful ON/OFF per address. Action-only requests
and relative changes such as DIM stay in order, subject to the same deadline
and 100-command limit. Overflow drops the oldest request. A successful first
TCP write triggers optimistic state or an unconfirmed action event. It does
not confirm physical activation. Expired unsent requests produce a failed
bridge response. Status includes `expired_device_commands`,
`coalesced_device_commands` and `queued_device_command_oldest_age_seconds`.

```json
{
  "profiles": {
    "allow_experimental": false
  },
  "use_friendly_names": true,
  "devices": [
    {
      "address": "A1",
      "name": "Living Room Lamp",
      "type": "light",
      "command_repeats": 3,
      "command_repeat_delay_ms": 150
    },
    {
      "address": "A2",
      "name": "Coffee Maker",
      "type": "switch"
    }
  ]
}
```

The file may instead use the compact `x10_devices` string. Set
`X10_USE_FRIENDLY_NAMES=false` to display stable addresses as names.

`X10_HOUSECODES` restricts accepted house codes. Supported forms include `A`,
`ACF`, `A,C,F`, and `A-D`. Filtered events do not create state or discovery.

## Container Permissions

Defaults are `PUID=911`, `PGID=911`, `TZ=UTC`, and `UMASK=022`. The container
prepares `/config`, then permanently drops privileges. Application files stay
owned by `root:root`.

Compose `user:` bypasses this initialization. Pre-own volumes and provide
required groups in that externally managed mode.

## MQTT Authentication and TLS

The bridge supports direct and file-based broker passwords. Never configure
both `MQTT_PASSWORD` and `MQTT_PASSWORD_FILE`.

Enable TLS explicitly:

```text
MQTT_TLS_ENABLED=true
MQTT_PORT=8883
```

Without `MQTT_TLS_CA_FILE`, Python uses the system trust store. A private CA
can be mounted under `/run/secrets`:

```text
MQTT_TLS_CA_FILE=/run/secrets/mqtt_ca.crt
```

Mutual TLS requires both certificate and private key:

```text
MQTT_TLS_CERT_FILE=/run/secrets/mqtt_client.crt
MQTT_TLS_KEY_FILE=/run/secrets/mqtt_client.key
MQTT_TLS_KEY_PASSWORD_FILE=/run/secrets/mqtt_client_key_password
```

The bridge rejects insecure hostname verification and never falls back to
plaintext. TLS file settings while TLS is disabled are configuration errors.

`docker-compose.secrets.yml` demonstrates top-level Compose secrets mounted
under `/run/secrets`. Real files under `secrets/` are ignored by Git and are
never copied into `/config`.

## Discovery and Maintenance

`MQTT_DISCOVERY_ENABLED` controls whether Home Assistant discovery messages are
generated and published. It does not disable core MQTT event transport.
Disabling discovery also pauses discovery cleanup and registry updates, which
preserves the registry for cleanup after discovery is enabled again.

Discovery registry state defaults to
`/config/discovery_registry.json`. `DISCOVERY_CLEANUP=true` prunes stale
discovery topics during startup.

Safe Home Assistant buttons for `SYNC` and `REDISCOVER` are enabled by default.
Destructive maintenance controls require
`ENABLE_MAINTENANCE_BUTTONS=true`.

## Debugging

Bridge timestamps include milliseconds and a UTC offset. Existing `TZ`
defaults are unchanged; set the same `TZ` for both containers if you want
matching local times. Mochad protocol timestamps remain in its local time.

For servers that advertise `health` (or return a health response), the bridge
requests fresh USB readiness every 30 seconds. After 60 seconds without a
valid health response, readiness is unknown and commands wait in the existing
bounded queue. A fresh ready response resumes queued commands. Legacy servers
without health diagnostics retain their existing behavior. Retained bridge
status includes `mochad.health.last_updated` and `mochad.health.fresh`.
These are transport observations, not physical device confirmation.

Unchanged health responses do not republish discovery. MQTT reconnect and
explicit `REDISCOVER` still republish discovery. Raw received lines and parser
classification are DEBUG logs; USB readiness changes remain INFO.
Replayable status/availability updates deferred before MQTT connects do not
count as dropped events; actual lost event publications still do.

The Compose example uses `json-file` log rotation: three 10 MB files per
container. Recreate containers after changing this policy. Preserve relevant
logs separately before rotation removes them.

Set `BRIDGE_DEBUG_WIRE=true` to log mochad TCP reads and MQTT sends. Passwords,
private keys, and secret contents are never logged.

The `tools/ha_mqtt_discovery_cleanup.py` maintenance tool also reads
`MQTT_PASSWORD_FILE` and the same `MQTT_TLS_*` settings. Use a secret file
instead of `--password`; command-line passwords can appear in process lists.
The tool rejects conflicting password settings and invalid TLS configuration.
