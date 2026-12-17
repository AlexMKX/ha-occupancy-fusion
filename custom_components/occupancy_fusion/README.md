# Occupancy Fusion

A lingering-occupancy sensor for Home Assistant. Each group exposes one
occupancy sensor that stays on while the room is occupied and for a
configurable `delay` after the last activity, and turns off when both
are over. The integration switches nothing itself: react to the sensor
in an automation (see [Reacting to the sensor](#reacting-to-the-sensor)).

Example: a light switched on manually in an empty room is guaranteed at
least `delay` of on-time, a motion sensor keeps the sensor on while the
room is occupied, and after the last motion the lights go off `delay`
later. The deadline survives a Home Assistant restart.

Requires Home Assistant 2026.12.0 or newer.

## Setup

Settings → Devices & services → Add integration → **Occupancy Fusion**.

## Groups

A group is one presence source, one activity source and a delay:

| Field | Meaning |
|---|---|
| `name` | Names the group and its entities (`<slug>` below). |
| `presence` | Target, binary sensors only. Any of them `on` means occupied; there is no countdown while occupied. |
| `activity` | Target, any domain. An entity switching `off → on` restarts the countdown. |
| `delay` | How long occupancy lingers after the last presence or activity. |

Both targets accept everything a Home Assistant target accepts: entities,
devices, areas, floors, labels and an `exclude` block. Group entities
(`light.*` groups, helper `group:`, Magic Areas light groups) are tracked
through their members, so switching on a second lamp of an already-on
group counts as activity.

Presence selected by device, area, floor or label includes **every
binary sensor** in that target, not only motion/occupancy sensors. An
open door/window or an active leak sensor can therefore keep a room
occupied. Use a dedicated presence label or explicit entity ids to avoid
including unrelated sensors.

Add a group either way; both write the same storage:

- Settings → Devices & services → Occupancy Fusion → **Add group** (the
  subentry row also offers **Reconfigure group**).
- The `occupancy_fusion.set_group` action (below).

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
- A group's own lingering sensor is never presence for itself, even when
  reached through an area or a label. Other groups' sensors are allowed
  as presence, so groups can chain (floor ← rooms).

### Restart

The countdown resumes where it was: a deadline in the future is kept, one
that passed while Home Assistant was down does not resurrect. On the very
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

Create or update a group. An existing `group_name` is replaced entirely.

```yaml
action: occupancy_fusion.set_group
data:
  group_name: kitchen
  presence:
    entity_id: binary_sensor.kitchen_motion
  activity:
    area_id: kitchen
    exclude:
      entity_id:
        - light.kitchen_night_light
  delay: "00:10:00"
```

Fields:

- `group_name` (non-blank string, required; surrounding whitespace is stripped).
- `presence` (target, required): at least one entity, area, device, floor
  or label; binary sensors only. An `exclude` block alone is not a target.
- `activity` (target, required): any domain.
- `delay` (duration, required): `HH:MM:SS`, or a dict
  `{hours: 0, minutes: 10, seconds: 0}`; `0` is allowed.

### `occupancy_fusion.delete_group`

Remove a group and its two entities. Field: `group_name`.

### `occupancy_fusion.dump_group`

Return a `set_group` action block that recreates the group. Response-only:
tick "Show response" in Developer Tools → Actions, or use
`response_variable`. The dump contains every field and can be pasted back
into `set_group` unchanged, which makes backup, edit and migrate a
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
  activity:
    area_id:
      - kitchen
    exclude:
      entity_id:
        - light.kitchen_night_light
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
- The minimum on-time guarantee holds only for lamps in the group's
  activity target: anything else can be turned off the moment the sensor
  clears, even if it was switched on a second ago. Use the same target
  for the automation as for the group.

## Development

Unit and end-to-end tests run in Docker via `ha-test-kit`; see
[doc/e2e.md](../../doc/e2e.md).
