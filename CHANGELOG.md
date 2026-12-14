# Changelog

## 1.0.58

Fix release. 11 actions couldn't run from triggers, schedules or Action Groups because they weren't wired to their handlers (Indigo logs "plugin does not have a <CallbackMethod> specified"). Now fixed: Set House Mode, Set Normal Mode, Set Special Mode, End Special Mode, Set Room Occupied, Set Room Vacant, Enable/Disable Occupancy Hold, Reset Room Timer, Suppress/Enable Occupancy Trigger.

## 1.0.57

Performance release. If the Indigo client was getting sluggish with Home Management installed, this is for you.

### Fewer state updates
- Room countdowns now show minutes instead of seconds (`Auto / 45m`, `Auto / 6h 49m`), and the countdown states (`timerRemaining`, `displayState`, `timerRemainingCP`) are written at most every 30 seconds instead of every second. Previously a counting-down room could send nearly three updates a second.
- `timerRemaining` is still in seconds, so existing triggers and conditions are unaffected; its displayed (`.ui`) value is in minutes.
- Mode switch `autoEndRemaining` and the light controller's `lightValue` get the same 30-second limit.
- All state changes for a device now go out in a single `updateStatesOnServer()` call, and only states whose value has actually changed are sent.
- Real changes (occupied/vacant, hold on/off, mode changes, timer start/cancel) are still written immediately.

### Lower idle CPU
- The run loop no longer wakes every second. It sleeps until the next timer, warning, delay or countdown write is due (or 60 seconds when nothing is pending) and is woken instantly by any relevant event.
- Vacancy timers, pre-vacancy warnings, force-off, logical-assumption limits, light-level delays and timed special modes now fire on their exact deadline rather than on the next one-second tick.
- Device updates are matched to rooms and controllers with in-memory lookups instead of walking every room on every device change in the house. Variables are only subscribed to when a controller or room actually uses one.
- Debug and trace messages are no longer built unless that log level is enabled.
- The backup sensor poll now runs every 30 seconds instead of every second. Sensor changes are still handled immediately as they arrive.

### Hold devices
- New **Log hold deactivation** option on each Hold device, off by default (including existing devices). When off, the "Occupancy hold deactivated" message only appears at Debug level.

### Fixes
- When presence sensors or open windows are sustaining occupancy, the plugin no longer starts and immediately cancels a vacancy timer, which used to fire a spurious "Room Timer Started" trigger.
- Turning a hold off while presence is active now updates the display from "Hold" to "Occupied" straight away.

### Upgrading
The plugin ID (`com.durosity.indigoplugin.homemanagement`) is unchanged, so your devices and settings carry on as before. If you installed an interim build numbered 2026.11.30.001, Indigo will see 1.0.57 as older: remove that build first, then install this one.

## 1.0.42

First public (beta) release.
