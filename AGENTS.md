# mochad-mqtt-bridge Agent Instructions

The workspace `AGENTS.md` (one folder up, when this repository is checked out
inside the X10 workspace) defines safety, evidence, machine and Git
boundaries. This file adds bridge rules. It must not loosen the workspace
file.

The bridge connects mochad (TCP) to MQTT and Home Assistant. It owns MQTT
transport, discovery, device capabilities and named profiles, state inference,
retention and reconnect behavior. It never touches USB, the controller or X10
wire encoding.

- Code map: `bridge.py` (orchestration), `state.py` (state authority),
  `protocol/` (mochad text), `topics.py`, `discovery.py`, `mqtt_client.py`,
  `mochad_client.py`, `config.py`.
- Read first: `docs/mqtt-topics.md`, `docs/state-evidence.md`,
  `docs/configuration.md`, `docs/test-strategy.md`.
- Branches: `develop` is the default. Open PRs against `develop`.

## Invariants

- `state.py` is the state authority; the bridge executes typed actions.
- Protocol text handling stays in `protocol/`; topic construction in
  `topics.py`; discovery payloads in `discovery.py`.
- MQTT and mochad clients stay transport-focused.
- Device topics use immutable X10 addresses and the `command` suffix. Friendly
  names change display names only. Home Assistant unique IDs stay
  address-based.
- Generic capability profiles are explicit user-declared behavior. Named
  profiles need lifecycle and evidence gating.
- Transport success never means physical activation. Keep confidence,
  provenance, staleness and physical confirmation as separate facts.
- Keep existing generic switch, light and action-only behavior unless the task
  explicitly changes that contract.
- The bridge reads mochad's `HEALTH` reply (`usb_connected`). Coordinate any
  change with mochad-redux.

## Validation

`.validation/capabilities.json` selects the commands. Fast profile:

```sh
scripts/validate/shellcheck.sh
python3 -m compileall -q .
python3 -m pytest -m "not integration and not lifecycle and not tls and not container"
```

Start with the smallest targeted test. Run MQTT, lifecycle, TLS, container and
multiarchitecture checks only on an isolated runner or GitHub Actions; without
one they are `NOT RUN` locally.

CI note: the integration and lifecycle jobs fail on `ubuntu-latest` (26.04).
Pin runners to `ubuntu-24.04` (PR #24) until that is fixed.

## Prohibited

- Do not add USB access, controller lifecycle or X10 wire encoding.
- Do not publish to production topics, use production credentials, or enable
  test discovery in production Home Assistant.
- Do not silently fall back from a rejected named profile to generic behavior.
- Do not change MQTT topics, retention, discovery entity type, deduplication or
  optimistic state as incidental profile work.
- Do not promote research or experimental hardware without documented evidence
  and the required physical validation.
