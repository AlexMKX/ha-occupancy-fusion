# Occupancy Fusion

A lingering-occupancy sensor for Home Assistant. Each group exposes one
occupancy sensor that stays on while the room is occupied and for a
configurable `delay` after the last activity, and turns off when both
are over. The integration switches nothing itself: react to the sensor
in an automation (see [Reacting to the sensor](#reacting-to-the-sensor)).

Example: a tracked light switched on manually in an empty room is guaranteed at
least `delay` of on-time, a motion sensor keeps the sensor on while the
room is occupied, and after the last motion the lights go off `delay`
later. The deadline survives a clean Home Assistant restart.

Requires Home Assistant 2026.12.0 or newer.

## Setup

Settings → Devices & services → Add integration → **Occupancy Fusion**.

## Groups

A group has a required presence target and delay, plus optional activity targets:

| Field | Meaning |
|---|---|
| `name` | Names the group and its entities (`<slug>` below). |
| `presence` | Target, binary sensors only. Any of them `on` means occupied; there is no countdown while occupied. |
| `activity_lights` | Optional target for lights. A tracked light switching `off → on` restarts the countdown. |
| `activity_switches` | Optional target for switches. A tracked switch switching `off → on` restarts the countdown. |
| `delay` | How long occupancy lingers after the last presence or activity. |

All targets accept entities, devices, areas, floors, labels and an
`exclude` block. In either activity field, pick an Area and exclude
anything you don't want to track, such as the kitchen night light in the
example below. Only lights and switches in their respective activity
targets count, even if the Area contains other domains. Leave both fields
blank for a presence-only group. For other domains, use `occupancy_fusion.ping`
from an automation to extend a running countdown.

Either activity field can select old-style `group.*` entities. Group
targets are expanded to their members, so switching on a second lamp in
an already-on light group counts as activity.

Presence selected by device, area, floor or label counts only binary
sensors with device class `occupancy`, `motion` or `presence`. To use a
binary sensor of another class or with no class, select it explicitly by
entity ID (`entity_id`). Exclusions still apply.

To add an individual group:

- Settings → Devices & services → Occupancy Fusion → **Add group** (the
  subentry row also offers **Reconfigure group**).
- The `occupancy_fusion.set_group` action (below).

### Create groups from areas

Go to Settings → Devices & services → Occupancy Fusion → **Configure** and
select one or more areas. The form creates a group named after each selected
area. Each group tracks that area's presence sensors. By default, it also
tracks lights (not switches) and lingers for five minutes. Turn off both
activity checkboxes to create presence-only groups.

The summary lists what was created and what was skipped. Existing groups
with the same name are left unchanged, even if they track a different area.
Renaming an area later does not rename its group.

### What counts

- Only the state `on` counts. `unavailable`, `unknown` and missing
  entities are not on.
- Activity is a real `off → on` transition. An entity that comes back
  `on` after a restart or a reconnect is not activity, so a restored
  countdown is not pushed forward. A group entity's own on/off state
  never counts: only its non-excluded leaf members do. Groups stay
  tracked for membership changes.
- The deadline is only ever extended, never shortened. Turning entities
  off does not cancel or shorten a running countdown.
- Occupancy Fusion sensors and presence groups that contain them, even
  through nested groups, do not count as presence. The integration cannot
  detect feedback through template sensors; do not use a template that
  reads an Occupancy Fusion sensor as a presence source.

### Restart

On a clean restart the countdown resumes where it was: a deadline in the
future is kept, one that passed while Home Assistant was down does not
resurrect. After an unclean shutdown the restored deadline can be up to
about 15 minutes old (Home Assistant's RestoreState interval), so the
minimum on-time guarantee holds across clean restarts only. On the very
first start with no saved state, occupancy gets a full `delay`
unconditionally, even if all activity entities are off, unknown or
missing. MQTT devices may publish their states only after startup; this
protects already-on lamps at deploy time. An empty room may consequently
stay occupied for one delay after creating a group.

## Entities per group

Device `Occupancy Fusion: <name>`:

- `binary_sensor.<slug>_lingering_occupancy` — `device_class: occupancy`.
  `on` while presence is on or the deadline is in the future. Attributes
  `deadline` (ISO 8601 or `None`) and `presence_on`.
- `sensor.<slug>_lingering_until` — `device_class: timestamp`. The
  deadline while a countdown runs; `unknown` while occupied or off.

## Actions

### `occupancy_fusion.ping`

Extend a running countdown by `delay` from now. A no-op while presence
is on or when no countdown is running, so it never starts occupancy by
itself. Entity service on `binary_sensor.<slug>_lingering_occupancy`: call
it on the entity, an area or a label, for example from an automation that
has no entity switching on to count as activity (a media player starting
to play, an MQTT-only device).

### `occupancy_fusion.set_group`

Admin only. Create or update a group. An existing `group_name` is replaced entirely.

```yaml
action: occupancy_fusion.set_group
data:
  group_name: kitchen
  presence:
    entity_id: binary_sensor.kitchen_motion
  activity_lights: {area_id: kitchen, exclude: {entity_id: light.kitchen_night}}
  delay: "00:10:00"
```

Fields:

- `group_name` (non-blank string, required; surrounding whitespace is stripped).
- `presence` (target, required): at least one entity, area, device, floor
  or label; binary sensors only. An `exclude` block alone is not a target.
- `activity_lights`, `activity_switches` (targets, optional): the same
  target syntax as `presence`, filtered to lights and switches respectively.
- `delay` (duration, required): `HH:MM:SS`, or a dict
  `{hours: 0, minutes: 10, seconds: 0}`; at least one whole second.

### `occupancy_fusion.delete_group`

Admin only. Remove a group and its two entities. Field: `group_name`.

### `occupancy_fusion.dump_group`

Admin only. Return a `set_group` action block that recreates the group. Response-only:
tick "Show response" in Developer Tools → Actions, or use
`response_variable`. The dump omits unset activity fields and can be pasted
back into `set_group` unchanged, which makes backup, edit and migrate a
dump → edit → set round trip.

```yaml
action: occupancy_fusion.dump_group
data:
  group_name: kitchen
response_variable: dumped
```

```yaml
# dumped
action: occupancy_fusion.set_group
data:
  group_name: kitchen
  presence:
    entity_id:
      - binary_sensor.kitchen_motion
  activity_lights:
    area_id:
      - kitchen
    exclude:
      entity_id:
        - light.kitchen_night
  delay: "00:10:00"
```

## Reacting to the sensor

The integration switches nothing itself: add a branch to your own room
automation that turns the lights off once the group's sensor clears.

```yaml
triggers:
  - trigger: occupancy.cleared
    target: {entity_id: binary_sensor.kitchen_lingering_occupancy}
actions:
  - action: light.turn_off
    target:
      area_id: kitchen
```

- `occupancy.*` triggers and conditions take a `target:` block (not a
  flat `entity_id:`); a plain `trigger: state` with `to: "off"` also
  works if you prefer that.
- With area, label or device targets use the domain action
  (`light.turn_off`), not `homeassistant.turn_off`: the retry
  integration splits a target into entities and would retry the
  non-switchable ones too.
- Delivery assurance: a clear that arrives while a lamp is unreachable
  is not retried by this integration. Use the
  [retry](https://github.com/amitfin/retry) integration for that:

  ```yaml
  triggers:
    - trigger: occupancy.cleared
      target: {entity_id: binary_sensor.kitchen_lingering_occupancy}
  actions:
    - action: retry.action
      data:
        action: light.turn_off
        expected_state: "off"
      target:
        area_id: kitchen
  ```

  Retry's default `retry_id` is the entity id, so a manual turn-on of a
  lamp cancels its running turn-off retry.
- The minimum on-time guarantee applies only to entities tracked by the
  group's `activity_lights` or `activity_switches` target. Anything else can
  be turned off the moment the sensor clears, even if it was switched on a
  second ago. Match each automation target to its activity field.

## Development

Unit and end-to-end tests run in Docker via `ha-test-kit`; see
[doc/e2e.md](../../doc/e2e.md).
