# Home Management

An Indigo Domotics plugin providing room occupancy detection, zone aggregation, and time-of-day house modes.

> **Beta release.** Tested in daily use on the author's home, but the public release is new and rough edges are expected. Feedback welcome on the [Indigo forum](https://forums.indigodomo.com/) or via GitHub issues.

## What it does

Home Management adds three related device types to Indigo:

**Room Occupancy** — combines motion sensors, door sensors, window sensors, lights, and any other state-changing devices into a single per-room occupancy device. Handles the awkward edge cases that single-sensor automations get wrong: someone sitting still in the bathroom, someone leaving while the motion sensor is still in its stay-on period, doors closing behind people without anyone being inside.

**Zone Occupancy** — aggregates multiple Room Occupancy devices into a higher-level zone (e.g. "Upstairs", "Ground Floor"). Useful for whole-area automations like "if anywhere upstairs is occupied, keep the heating on".

**Home Mode Controller** — a per-day forward-only cycle through named modes (Morning, Day, Evening, Night, etc.) with both time-based and lux-based transitions, plus on-demand special modes (Cinema, Guest, Holiday) that can auto-end after a duration or at the next normal transition.

All three integrate with Indigo's native triggers, action groups, and HomeKit bridge.

## Concepts

### Room Occupancy

A room is configured with four kinds of sensors:

- **Trigger sensors** — devices whose activation makes the room occupied. Typically doors opening, light switches, buttons. State-change driven: opening a door once makes the room occupied; the door staying closed afterwards doesn't matter.
- **Presence sensors** — devices whose ongoing active state sustains occupancy. Typically PIR motion sensors and bed/chair occupancy sensors. While any presence sensor is active, the vacancy countdown is held; when they all clear, the countdown starts.
- **Door sensors** — perimeter doors. Used by logical assumptions (below).
- **Window sensors** — windows. Optionally configured to sustain occupancy while open.

When the room becomes occupied a configurable vacancy timer starts. Presence sensors activating cancel the timer; presence sensors all going inactive restart it. When the timer expires, the room becomes vacant.

While a timer is counting down, the device shows the time left in minutes (e.g. `Auto / 45m` or `Auto / 6h 49m`). The `timerRemaining` state stays in seconds so existing triggers keep working; its displayed value is in minutes. To keep load on the Indigo server down, the countdown states are written at most every 30 seconds — the timer itself still expires on the exact second.

### Logical Assumptions

The classic problem: you walk into the bathroom, close the door, sit still for 90 seconds — the motion sensor times out and the lights turn off. Logical assumptions solve this.

When a boundary door closes with the room occupied, a **trap** is armed. The trap fires (locking the room as occupied indefinitely until the door opens again) when:

1. A presence sensor freshly activates while the trap is armed — confirmation someone is moving inside, or
2. A presence sensor is continuously active past the configured *reaction time* — handles the case where you walk in and never let the PIR cool down between movements.

The reaction time should be set slightly higher than your motion sensor's hardware stay-on period (typically 1–2 seconds, default 3). If you have a sensor with a long stay-on, increase it.

A safety net (configurable, default 2 hours) force-vacates the room if a trap has been active too long — protects against stuck door sensors.

### Pre-Vacancy Warning

Per-room: fire an action group N seconds before the vacancy timer expires. Useful for flashing the lights as a heads-up before they turn off, giving you a chance to wave at the motion sensor if you're still there.

### Hold

Each room gets a companion Hold device. When the Hold is on, the room stays occupied regardless of sensors. Useful for "stop turning the lights off, I'm watching TV". Hold deactivates only when explicitly turned off or via a configured action group.

Each Hold device has a **Log hold deactivation** option (off by default). Tick it if you want "Occupancy hold deactivated" written to the Event Log when that hold is turned off.

### Force-Off Timeout

Per-room safety net: regardless of any sensor state, force the room vacant after this much time of no sensor activity (default 4 hours). Catches stuck sensors and forgotten Holds.

### Zone Occupancy

A Zone device aggregates one or more Room Occupancy devices. The zone is occupied if any member room is occupied. Configurable behaviour for the zone's on/off button:

- **Zone On**: `manual_on` (just mark zone occupied, don't touch rooms) or `force_occupied` (force all member rooms occupied).
- **Zone Off**: `mirror_members` (zone follows whatever the rooms do), `skip_with_presence` (force rooms vacant but skip any with active presence), or `force_off` (force all rooms vacant regardless).

### Home Mode Controller

A controller device with one Mode Switch device per mode. Modes are either **normal** (form the day's cycle, transition automatically by time or lux) or **special** (manually activated, optionally auto-end). Each mode has activation and deactivation action groups.

The cycle runs forward-only through the day. Transitions can happen by scheduled time, or earlier if a lux variable falls below the next mode's threshold (configurable pull-forward window). The first mode of the day acts as the day rollover.

Special modes don't disrupt the cycle — they overlay on top, and when they end, the normal mode resumes.

## Installation

1. Download the latest release from the [releases page](https://github.com/durosity/Indigo-Home-Management/releases).
2. Unzip it and double-click `Home Management.indigoPlugin`. Indigo will offer to install it.
3. Enable the plugin in Plugins → Home Management.
4. Configure the log level (Plugins → Home Management → Configure...). Default is Info; bump to Detailed or Debug if you're troubleshooting.

### Creating devices

In Indigo's device list, click "New..." and select Home Management as the plugin. Available device types:

- Room Occupancy
- Zone Occupancy
- Home Mode Controller (creates a controller plus one Mode Switch per mode you define)

Configure each from its device dialog. Help text in the dialog covers the per-field detail.

## Logging

Plugin → Configure → Log verbosity:

- **None** — silent (errors only)
- **Info** — state changes (room occupied/vacant, mode changed, etc.)
- **Detailed** — Info + the reasoning (which sensor triggered, why a transition happened)
- **Debug** — Detailed + plugin internals (trap armed/disarmed, sensor state changes, timer events)
- **Detailed Debug** — Debug + the firehose (every device update across the system). Only enable for troubleshooting specific issues.

## Known limitations

- Trap arm state is in-memory only. If Indigo restarts while a trap is armed (but not yet fired), the arm is lost. The vacancy timer continues running so the room behaves correctly; you just lose the trap for that cycle.
- Motion-based occupancy fundamentally can't distinguish "still occupant" from "empty room" — that's a sensor limitation, not a plugin one. The logical assumption trap is the workaround; tune your reaction time and vacancy timeout for each room's typical use.
- The trap activates only when a boundary door has closed with the room occupied. Rooms without a door (open-plan spaces) won't trigger the trap. For those, normal vacancy timers and pre-vacancy warnings still apply.

## Compatibility

Requires Indigo 2024.1 or later (Python 3 plugins). Tested on macOS Sonoma and Sequoia. No external Python dependencies beyond what ships with Indigo.

## License

MIT — see [LICENSE](LICENSE).

## Credits

Developed by [Durosity](https://github.com/Durosity), with assistance from Claude (Anthropic) during design and implementation.
