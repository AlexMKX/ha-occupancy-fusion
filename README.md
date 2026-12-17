# Occupancy Fusion (Home Assistant custom integration)

**Occupancy Fusion** is a lingering-occupancy sensor: per group it exposes
`binary_sensor.<group>_lingering_occupancy`, which stays on while the
room is occupied and for a configurable delay after the last activity,
then turns off. The countdown survives a restart and a lamp switched on
manually is guaranteed its full delay. The integration switches nothing
itself; react to the sensor in an automation. See
[custom_components/occupancy_fusion/README.md](custom_components/occupancy_fusion/README.md)
for details.

Requires Home Assistant 2026.12.0 or newer.

Successor of [AlexMKX/ha_auto_off](https://github.com/AlexMKX/ha_auto_off);
can run alongside it.

## Installation

### HACS

1. Add `https://github.com/AlexMKX/ha-occupancy-fusion` to HACS as a
   Custom Repository (category: Integration).
2. Install **Occupancy Fusion**.
3. Restart Home Assistant.
4. Settings → Devices & services → Add integration → **Occupancy Fusion**.

### Manual

Copy `custom_components/occupancy_fusion/` into
`<config>/custom_components/` and restart Home Assistant.

## Quick start

1. Settings → Devices & services → Occupancy Fusion → **Add group**: pick
   a presence sensor (a motion or occupancy binary sensor), the activity
   (the room's lights, an area or a label) and a delay.
2. Add a branch to your room automation on the group's sensor: trigger
   `occupancy.cleared` on `binary_sensor.<group>_lingering_occupancy`,
   then turn the lights off. See
   [Reacting to the sensor](custom_components/occupancy_fusion/README.md#reacting-to-the-sensor).

## Development

Unit and end-to-end tests run in Docker via `ha-test-kit`; see
[doc/e2e.md](doc/e2e.md).
