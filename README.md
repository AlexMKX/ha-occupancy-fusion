# Occupancy Fusion (Home Assistant custom integration)

**Occupancy Fusion** is a lingering-occupancy sensor: per group it exposes
`binary_sensor.<group>_lingering_occupancy`, which stays on while the
room is occupied and for a configurable delay after the last activity,
then turns off. A tracked lamp switched on manually gets its full delay,
including across clean restarts. The integration switches nothing
itself; react to the sensor in an automation. See
[custom_components/occupancy_fusion/README.md](custom_components/occupancy_fusion/README.md)
for details and the [unclean shutdown caveat](custom_components/occupancy_fusion/README.md#restart).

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
   a presence target and a delay. Areas, devices, floors and labels count
   only binary sensors with device class `occupancy`, `motion` or
   `presence`. Explicit entity IDs can select binary sensors of any class,
   including those with no class.
   Optionally set **Activity: lights** (`activity_lights`) and/or
   **Activity: switches** (`activity_switches`). Pick an Area and exclude
   any entities you don't want to track, for example:

   ```yaml
   activity_lights: {area_id: kitchen, exclude: {entity_id: light.kitchen_night}}
   ```

   Only lights and switches in their respective targets count as activity.
   For other domains, call `occupancy_fusion.ping` from an automation to
   extend a running countdown.

2. Add a branch to your room automation on the group's sensor: trigger
   `occupancy.cleared` on `binary_sensor.<group>_lingering_occupancy`,
   then turn the lights off. See
   [Reacting to the sensor](custom_components/occupancy_fusion/README.md#reacting-to-the-sensor).

## Development

Unit and end-to-end tests run in Docker via `ha-test-kit`; see
[doc/e2e.md](doc/e2e.md).
