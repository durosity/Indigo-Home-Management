#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Home Management Plugin
# Author: Durosity

import indigo
import json
import math
import os
import threading
import time
import traceback
from datetime import datetime, timedelta

################################################################################
# CUSTOM LOGGING FUNCTION
################################################################################

# Log level ordering — higher number = more verbose
LOG_NONE           = 0
LOG_INFO           = 1
LOG_DETAILED       = 2
LOG_DEBUG          = 3
LOG_DETAILED_DEBUG = 4

LOG_LEVEL_NAMES = {
    "none":            LOG_NONE,
    "info":            LOG_INFO,
    "detailed":        LOG_DETAILED,
    "debug":           LOG_DEBUG,
    "detailed_debug":  LOG_DETAILED_DEBUG,
}

# Countdown/timer states are written to Indigo at most this often (seconds).
# The internal timers still run every second, so expiry and warnings stay exact.
COUNTDOWN_WRITE_INTERVAL = 30

# The run loop sleeps until the earliest pending deadline, or at most this long when idle.
IDLE_MAX_WAIT            = 60
# Safety-net sensor poll (deviceUpdated handles every change immediately; this only
# catches anything that was somehow missed).
HOUSEKEEPING_INTERVAL    = 30

def log(message, level="INFO"):
    indigo.server.log(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", level=level)

################################################################################
class Plugin(indigo.PluginBase):
    
    ########################################
    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super(Plugin, self).__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        
        # Resolve log level from preferences. Legacy: convert old "showDebugInfo" boolean
        # to the new logLevel scheme if logLevel isn't set.
        log_level_str = pluginPrefs.get("logLevel", None)
        if log_level_str is None:
            # Migrate from old showDebugInfo bool
            log_level_str = "debug" if pluginPrefs.get("showDebugInfo", False) else "info"
        self.log_level                 = LOG_LEVEL_NAMES.get(log_level_str, LOG_INFO)
        # Keep `self.debug` as a backwards-compat alias so any unmodified gates still work
        self.debug                     = self.log_level >= LOG_DEBUG
        
        # House Mode tracking
        self.mode_controllers          = {}  # {deviceId: controller_data}
        self.mode_switches             = {}  # {deviceId: switch_data}
        self.lux_timers               = {}  # {switch_deviceId: {start_time, condition_met}}
        self.active_specials           = {}  # {controller_deviceId: {mode_name: {switch_id, started_at, ends_at, end_type, auto, priority}}}
        self.condition_state           = {}  # {switch_deviceId: {"met": bool, "since": datetime}} for auto-switching special modes
        self.auto_suppressed           = set()  # switch IDs whose automatic switching is paused until their conditions clear
        self.light_pending             = {}  # {controller_deviceId: {"level": str, "since": datetime}}
        self._needs_priority_refresh   = False
        
        # Routines
        self.routines                  = set()  # routine device IDs
        self.routine_steps             = {}  # {step deviceId: routine deviceId}
        self.script_cache              = {}  # {path: (mtime, code object)}
        self.cycle_position            = {}  # {controller_deviceId: {date, last_activated_index, last_evaluation}}
        
        # Room Occupancy tracking
        self.occupancy_sensors         = {}  # {deviceId: sensor_data}
        self.occupancy_holds          = {}  # {deviceId: hold_data}
        self.occupancy_controls       = {}  # {deviceId: {parent_id}} for occupancyControl devices
        self.room_timers              = {}  # {deviceId: timer_object}
        self.room_warnings_fired      = set()  # device IDs whose pre-vacancy warning has already fired for the current timer
        self.suppress_occupancy_triggers = {}  # {deviceId: True} - devices that shouldn't trigger occupancy
        
        # State write throttling / de-duplication
        self.countdown_last_write     = {}  # {deviceId: monotonic time} last countdown state write
        self.light_value_last_write   = {}  # {controllerId: monotonic time} last lightValue write
        self.image_cache              = {}  # {deviceId: kStateImageSel} last state image sent
        self.pending_states           = {}  # {deviceId: [state updates]} merged into that device's next write
        
        # Deadline scheduler for the run loop
        self._wake_event              = threading.Event()  # set → loop wakes immediately
        self._pass_deadline           = None   # earliest deadline registered during the current pass
        self._ctrl_collect            = None   # deadlines registered while evaluating one controller
        self.controller_dirty         = set()  # controller IDs to evaluate on the next pass
        self.controller_next_eval     = {}     # {controllerId: datetime} next time a controller needs evaluating
        self._next_housekeeping       = 0.0    # monotonic time of next safety-net poll
        
        # In-memory watch lists so deviceUpdated / variableUpdated never walk everything
        self.sensor_rooms             = {}     # {sensorDeviceId: [roomId, ...]} (insertion order = room order)
        self.controller_watch_devs    = {}     # {deviceId: {controllerId, ...}}
        self.controller_watch_vars    = {}     # {variableId: {controllerId, ...}}
        self.room_watch_vars          = set()  # variable IDs used as room timeouts (%%v:id%%)
        self._watch_dirty             = True   # rebuild controller/variable watch lists on next pass
        self._vars_subscribed         = False
        
        # Zone Occupancy tracking
        self.zone_sensors              = {}  # {deviceId: zone_data}
        self.zone_internal_action      = set()  # Set of room IDs currently being changed by a zone action (suppress re-evaluation)
        
    ########################################
    def log_info(self, message):
        """Log if level is Info or higher."""
        if self.log_level >= LOG_INFO:
            log(message)
    
    def log_detail(self, message):
        """Log if level is Detailed or higher."""
        if self.log_level >= LOG_DETAILED:
            log(message)
    
    def log_debug(self, message):
        """Log if level is Debug or higher."""
        if self.log_level >= LOG_DEBUG:
            log(message)
    
    def log_trace(self, message):
        """Log only at Detailed Debug — the firehose level."""
        if self.log_level >= LOG_DETAILED_DEBUG:
            log(message)
    
    def log_error(self, message):
        """Errors are always logged regardless of level."""
        log(message, level="ERROR")
    
    ########################################
    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        """Re-read plugin preferences when the prefs dialog is closed."""
        if userCancelled:
            return
        log_level_str = valuesDict.get("logLevel", "info")
        self.log_level = LOG_LEVEL_NAMES.get(log_level_str, LOG_INFO)
        self.debug     = self.log_level >= LOG_DEBUG
        self.log_info(f"Log level set to: {log_level_str}")
        self._wake()
    
    ########################################
    def startup(self):
        log("Home Management Plugin started")
        
        # Subscribe to all device changes (enables deviceUpdated for external plugins)
        indigo.devices.subscribeToChanges()
        
    ########################################
    def shutdown(self):
        log("Home Management Plugin stopped")
        
    ########################################
    def parse_timeout_value(self, value_str):
        """Parse timeout value - either literal seconds or %%v:123456789%% format"""
        if not value_str:
            return 300  # Default
            
        value_str = str(value_str).strip()
        
        # Check for variable format: %%v:123456789%%
        if value_str.startswith("%%v:") and value_str.endswith("%%"):
            var_id_str = value_str[4:-2]  # Extract the number
            try:
                var_id = int(var_id_str)
                if var_id in indigo.variables:
                    return int(indigo.variables[var_id].value)
            except:
                pass
                
        # Try to parse as literal number
        try:
            return int(value_str)
        except:
            return 300  # Default fallback
        
    ########################################
    # STATE WRITE HELPERS
    ########################################
    
    @staticmethod
    def _same_value(current, new):
        """Loose equality between a stored Indigo state value and a value we want to write."""
        if current == new:
            return True
        if isinstance(current, bool) or isinstance(new, bool):
            return str(current).lower() == str(new).lower()
        if isinstance(current, (int, float)) or isinstance(new, (int, float)):
            try:
                return float(current) == float(new)
            except (TypeError, ValueError):
                pass
        return str(current) == str(new)
    
    @staticmethod
    def _format_minutes(seconds):
        """Countdown text in whole minutes, rounded up: '45m', '6h 48m'."""
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = 0
        minutes = int(math.ceil(max(0.0, seconds) / 60.0))
        if minutes < 60:
            return f"{minutes}m"
        hours, mins = divmod(minutes, 60)
        return f"{hours}h {mins:02d}m"
    
    def _queue_states(self, dev_id, updates):
        """Hold state updates so they go out with this device's next write (see _flush_pending)."""
        self.pending_states.setdefault(dev_id, []).extend(updates)
    
    def _flush_pending(self):
        """Write any queued updates that weren't picked up by another write."""
        for dev_id in list(self.pending_states.keys()):
            if dev_id in indigo.devices:
                self._push_states(indigo.devices[dev_id], [])
            else:
                self.pending_states.pop(dev_id, None)
    
    def _push_states(self, dev, updates, image=None, current=None):
        """Write state updates for one device in a single updateStatesOnServer() call,
        sending only the states whose value (or uiValue) differs from what Indigo holds.
        Queued updates for the device are merged in. Returns the list actually sent."""
        if dev is None:
            return []
        merged = {}
        for u in self.pending_states.pop(dev.id, []) + list(updates or []):
            merged[u["key"]] = u   # later entries win
        
        if current is None:
            try:
                current = indigo.devices[dev.id].states
            except Exception:
                current = dev.states
        
        changed = []
        for key, u in merged.items():
            if key not in current:
                if self.log_level >= LOG_DEBUG:
                    self.log_debug(f"{dev.name}: state '{key}' not defined, skipped")
                continue
            if not self._same_value(current.get(key), u["value"]):
                changed.append(u)
                continue
            if "uiValue" in u:
                cur_ui = current.get(f"{key}.ui")
                if cur_ui is None or str(cur_ui) != str(u["uiValue"]):
                    changed.append(u)
        
        if changed:
            dev.updateStatesOnServer(changed)
            if self.log_level >= LOG_DETAILED_DEBUG:
                self.log_trace(f"{dev.name}: wrote {', '.join(u['key'] for u in changed)}")
        
        if image is not None and self.image_cache.get(dev.id) != image:
            dev.updateStateImageOnServer(image)
            self.image_cache[dev.id] = image
        
        return changed
    
    ########################################
    def _live_timer_remaining(self, dev_id):
        """Seconds left on a room's in-memory vacancy timer (rounded up), or None if no timer."""
        timer = self.room_timers.get(dev_id)
        if timer is None:
            return None
        elapsed = (datetime.now() - timer["start_time"]).total_seconds()
        return max(0, int(math.ceil(timer["duration"] - elapsed)))
    
    ########################################
    def update_room_display(self, occupancy_dev, extra=None, force_timer=False):
        """Recalculate a room occupancy device's display and write it, together with
        any `extra` state updates, in ONE updateStatesOnServer() call (changed states only).
        
        Reads come from a fresh copy of the device with `extra` overlaid, so the display
        reflects the values being written in this same call.
        
        While a vacancy timer is running, timerRemaining is only included when
        COUNTDOWN_WRITE_INTERVAL has passed since the last countdown write (or
        force_timer is set). The display text is in whole minutes, so between those
        writes it rarely changes and nothing is sent.
        """
        extra = [dict(u) for u in (extra or [])]
        extra_map = {u["key"]: u["value"] for u in extra}
        
        try:
            fresh = indigo.devices[occupancy_dev.id]
        except Exception:
            fresh = occupancy_dev
        
        def st(key, default):
            return extra_map[key] if key in extra_map else fresh.states.get(key, default)
        
        auto_mode   = st("autoMode", True)
        occupied    = st("occupied", False)
        hold_active = st("holdActive", False)
        
        updates      = list(extra)
        now_m        = time.monotonic()
        live         = None if "timerRemaining" in extra_map else self._live_timer_remaining(occupancy_dev.id)
        
        if live is not None:
            timer_remaining = live
            if force_timer or now_m - self.countdown_last_write.get(occupancy_dev.id, 0) >= COUNTDOWN_WRITE_INTERVAL:
                updates.append({"key": "timerRemaining", "value": live})
        else:
            try:
                timer_remaining = int(st("timerRemaining", 0) or 0)
            except (TypeError, ValueError):
                timer_remaining = 0
        
        timer_text = self._format_minutes(timer_remaining) if timer_remaining > 0 else "0m"
        
        # Numeric timerRemaining stays in seconds (so existing triggers/conditions still work);
        # its uiValue shows minutes.
        for u in updates:
            if u["key"] == "timerRemaining":
                try:
                    secs = int(u["value"] or 0)
                except (TypeError, ValueError):
                    secs = 0
                u["uiValue"] = self._format_minutes(secs) if secs > 0 else "0m"
        
        # Determine display state, CP state, and UI value for State column.
        # Format: "Off / Manual" when in manual mode, "Auto / <state>" otherwise.
        # NOTE: the device's onOffState reflects auto-mode-on (the auto/manual switch),
        # NOT occupancy. The user-visible "occupied" view of the room is in the displayState.
        if not auto_mode:
            display    = "Off / Manual"
            display_cp = "manual"
            image      = indigo.kStateImageSel.SensorOff
        elif hold_active:
            display    = "Auto / Hold"
            display_cp = "hold"
            image      = indigo.kStateImageSel.SensorOn
        elif occupied:
            if timer_remaining > 0:
                display    = f"Auto / {timer_text}"
                display_cp = "countdown"
                image      = indigo.kStateImageSel.TimerOn
            else:
                display    = "Auto / Occupied"
                display_cp = "occupied"
                image      = indigo.kStateImageSel.SensorOn
        else:
            display    = "Auto / Vacant"
            display_cp = "vacant"
            image      = indigo.kStateImageSel.SensorOff
        
        # Timer remaining in readable format for control pages (whole minutes, rounded up)
        if timer_remaining > 0:
            mins = int(math.ceil(timer_remaining / 60.0))
            timer_cp = "1 min" if mins == 1 else f"{mins} mins"
        else:
            timer_cp = "0 mins"
        
        updates += [
            {"key": "onOffState",       "value": bool(auto_mode), "uiValue": display},
            {"key": "displayState",     "value": display},
            {"key": "displayStateCP",   "value": display_cp},
            {"key": "timerRemainingCP", "value": timer_cp},
        ]
        
        self._push_states(occupancy_dev, updates, image=image, current=fresh.states)
        
        if any(u["key"] == "timerRemaining" for u in updates):
            self.countdown_last_write[occupancy_dev.id] = now_m
        
        # Sync the linked Occupancy Control device's visible state so it stays
        # in step with the room regardless of which code path changed occupancy.
        # In auto mode the Control reflects the room's occupied state; in manual
        # mode it's forced off ("can't control a manual room").
        control_dev = self._find_linked_control_device(occupancy_dev.id)
        if control_dev is not None:
            target = bool(occupied) if auto_mode else False
            self._push_states(control_dev, [{"key": "onOffState", "value": target}])
        
    ########################################
    def getDeviceDisplayStateId(self, dev):
        """Return the state ID to display in the device list"""
        if dev.deviceTypeId == "roomOccupancy":
            return "displayState"
        if dev.deviceTypeId == "zoneOccupancy":
            return "displayState"
        return None
        
    ########################################
    def runConcurrentThread(self):
        """Deadline-driven loop.
        
        Each pass handles whatever is due, registers the next deadline of every pending
        timer/delay via _wake_at(), then waits on _wake_event until the earliest one
        (or IDLE_MAX_WAIT when nothing is pending). Anything that starts or changes a
        timer, and every relevant device/variable change, calls _wake() so the loop
        re-plans straight away. Timers fire on their deadline rather than on the next
        one-second tick.
        """
        try:
            while not self.stopThread:
                self._wake_event.clear()
                self._pass_deadline = None
                
                try:
                    if self._watch_dirty:
                        self._rebuild_watch_lists()
                    
                    # House mode (normal cycle, lux pull-forward, light level, specials)
                    self.evaluate_all_controllers()
                    
                    # Room vacancy timers, warnings, force-off and assumption limits
                    self.update_room_timers()
                    
                    # Safety-net sensor poll on its own slow deadline
                    now_m = time.monotonic()
                    if now_m >= self._next_housekeeping:
                        self.poll_occupancy_sensors()
                        self._next_housekeeping = now_m + HOUSEKEEPING_INTERVAL
                    self._wake_at(datetime.now() + timedelta(seconds=max(0.0, self._next_housekeeping - time.monotonic())))
                except self.StopThread:
                    raise
                except Exception as e:
                    self.log_error(f"Run loop error: {e}")
                    if self.log_level >= LOG_DEBUG:
                        self.log_error(traceback.format_exc())
                
                timeout = IDLE_MAX_WAIT
                if self._pass_deadline is not None:
                    # Small pad so we land just after the deadline rather than just before it
                    timeout = (self._pass_deadline - datetime.now()).total_seconds() + 0.005
                    timeout = min(IDLE_MAX_WAIT, max(0.01, timeout))
                self._wake_event.wait(timeout)
                
        except self.StopThread:
            pass
    
    def stopConcurrentThread(self):
        self.stopThread = True
        self._wake_event.set()
    
    ########################################
    # SCHEDULER HELPERS
    ########################################
    
    def _wake(self, controller_id=None):
        """Wake the run loop now (from any thread). Optionally mark a controller for evaluation."""
        if controller_id is not None:
            self.controller_dirty.add(controller_id)
        self._wake_event.set()
    
    def _wake_at(self, when):
        """Register a deadline (datetime) the run loop must wake for. Loop thread only."""
        if when is None:
            return
        if self._pass_deadline is None or when < self._pass_deadline:
            self._pass_deadline = when
        if self._ctrl_collect is not None:
            self._ctrl_collect.append(when)
    
    @staticmethod
    def _var_id_from(raw):
        """Return the variable ID from a '%%v:123%%' timeout value, else None."""
        raw = str(raw or "").strip()
        if raw.startswith("%%v:") and raw.endswith("%%"):
            try:
                return int(raw[4:-2])
            except ValueError:
                return None
        return None
    
    def _rebuild_sensor_rooms(self):
        """Reverse index: sensor/door/window device → rooms that use it. Cheap, in memory only."""
        index = {}
        for room_id, data in self.occupancy_sensors.items():
            for key in ("trigger_sensors", "presence_sensors", "door_sensors", "window_sensors"):
                for sid in data[key]:
                    rooms = index.setdefault(sid, [])
                    if room_id not in rooms:
                        rooms.append(room_id)
        self.sensor_rooms = index
    
    def _rebuild_watch_lists(self):
        """Work out which devices/variables each controller and room depends on, so
        deviceUpdated/variableUpdated can react to just those. Run on the loop thread
        after devices start/stop (not on every pass)."""
        self._watch_dirty = False
        devs, vars_ = {}, {}
        def add(store, item_id, cid):
            try:
                item_id = int(item_id)
            except (TypeError, ValueError):
                return
            if item_id > 0:
                store.setdefault(item_id, set()).add(cid)
        
        for cid in list(self.mode_controllers.keys()):
            if cid not in indigo.devices:
                continue
            add(devs, cid, cid)   # own lightLevel feeds lux pull-forward
            props = indigo.devices[cid].pluginProps
            if props.get("useLightLevel", False):
                source = props.get("lightSourceType", "numericDevice")
                if source == "darkFlags":
                    for i in props.get("darkFlagDevices") or []:
                        add(devs, i, cid)
                elif source == "numericVariable":
                    add(vars_, props.get("lightVariableId", 0), cid)
                else:
                    add(devs, props.get("lightDeviceId", 0), cid)
        
        for sw_id, data in list(self.mode_switches.items()):
            cid = data["controller_id"]
            if sw_id not in indigo.devices:
                continue
            props = indigo.devices[sw_id].pluginProps
            if props.get("useLuxSensor", False) and props.get("luxSource", "sensor") != "lightLevel":
                add(devs, props.get("luxSensorId", 0), cid)
            for n in (1, 2, 3):
                ctype = props.get(f"cond{n}Type", "none")
                if ctype == "devices":
                    for i in props.get(f"cond{n}Devices") or []:
                        add(devs, i, cid)
                elif ctype == "state":
                    add(devs, props.get(f"cond{n}Device", 0), cid)
                elif ctype == "variable":
                    add(vars_, props.get(f"cond{n}Variable", 0), cid)
        
        room_vars = set()
        for data in self.occupancy_sensors.values():
            for raw in (data.get("force_off_timeout_raw"), data.get("assumption_max_raw")):
                vid = self._var_id_from(raw)
                if vid:
                    room_vars.add(vid)
        
        self.controller_watch_devs = devs
        self.controller_watch_vars = vars_
        self.room_watch_vars       = room_vars
        
        if (vars_ or room_vars) and not self._vars_subscribed:
            indigo.variables.subscribeToChanges()
            self._vars_subscribed = True
        
        if self.log_level >= LOG_DEBUG:
            self.log_debug(f"Watching {len(devs)} device(s) and {len(vars_) + len(room_vars)} variable(s) for controllers/rooms")
    
    ########################################
    def variableUpdated(self, origVar, newVar):
        indigo.PluginBase.variableUpdated(self, origVar, newVar)
        cids = self.controller_watch_vars.get(newVar.id)
        if cids:
            self.controller_dirty.update(cids)
            self._wake_event.set()
        elif newVar.id in self.room_watch_vars:
            self._wake_event.set()
            
    ########################################
    # DEVICE LIFECYCLE
    ########################################
    
    def deviceStartComm(self, dev):
        self.log_debug(f"Starting device: {dev.name}")
        self.image_cache.pop(dev.id, None)
        self.countdown_last_write.pop(dev.id, None)
        
        if dev.deviceTypeId == "homeModeController":
            self.start_mode_controller(dev)
            
        elif dev.deviceTypeId == "modeSwitch":
            self.start_mode_switch(dev)
            
        elif dev.deviceTypeId == "roomOccupancy":
            self.start_room_occupancy(dev)
            
        elif dev.deviceTypeId == "occupancyHold":
            self.start_occupancy_hold(dev)
            
        elif dev.deviceTypeId == "occupancyControl":
            self.start_occupancy_control(dev)
            
        elif dev.deviceTypeId == "zoneOccupancy":
            self.start_zone_occupancy(dev)
            
        elif dev.deviceTypeId == "routine":
            self.routines.add(dev.id)
            self._push_states(dev, [{"key": "onOffState", "value": False}])
                
        elif dev.deviceTypeId == "routineStep":
            try:
                self.routine_steps[dev.id] = int(dev.pluginProps.get("routineId", 0) or 0)
            except ValueError:
                self.routine_steps[dev.id] = 0
        
        # Re-plan: new timers/controllers may exist, watch lists may have changed
        if dev.deviceTypeId in ("homeModeController", "modeSwitch", "roomOccupancy"):
            self._watch_dirty = True
            if dev.deviceTypeId == "homeModeController":
                self.controller_dirty.add(dev.id)
            elif dev.deviceTypeId == "modeSwitch":
                try:
                    self.controller_dirty.add(int(dev.pluginProps.get("controllerId", 0)))
                except (TypeError, ValueError):
                    pass
        self._wake()
            
    ########################################
    def deviceStopComm(self, dev):
        self.log_debug(f"Stopping device: {dev.name}")
        self.image_cache.pop(dev.id, None)
        self.countdown_last_write.pop(dev.id, None)
        self.light_value_last_write.pop(dev.id, None)
        self.pending_states.pop(dev.id, None)
        
        if dev.deviceTypeId == "homeModeController":
            if dev.id in self.mode_controllers:
                del self.mode_controllers[dev.id]
            if dev.id in self.cycle_position:
                del self.cycle_position[dev.id]
            self.active_specials.pop(dev.id, None)
            self.light_pending.pop(dev.id, None)
            self.controller_next_eval.pop(dev.id, None)
            self.controller_dirty.discard(dev.id)
            self._watch_dirty = True
                
        elif dev.deviceTypeId == "modeSwitch":
            if dev.id in self.mode_switches:
                del self.mode_switches[dev.id]
            if dev.id in self.lux_timers:
                del self.lux_timers[dev.id]
            self.condition_state.pop(dev.id, None)
            self.auto_suppressed.discard(dev.id)
            self._watch_dirty = True
                
        elif dev.deviceTypeId == "roomOccupancy":
            if dev.id in self.occupancy_sensors:
                del self.occupancy_sensors[dev.id]
            if dev.id in self.room_timers:
                del self.room_timers[dev.id]
            self._rebuild_sensor_rooms()
            self._watch_dirty = True
                
        elif dev.deviceTypeId == "occupancyHold":
            if dev.id in self.occupancy_holds:
                del self.occupancy_holds[dev.id]
                
        elif dev.deviceTypeId == "occupancyControl":
            if dev.id in self.occupancy_controls:
                del self.occupancy_controls[dev.id]
                
        elif dev.deviceTypeId == "zoneOccupancy":
            if dev.id in self.zone_sensors:
                del self.zone_sensors[dev.id]
                
        elif dev.deviceTypeId == "routine":
            self.routines.discard(dev.id)
            
        elif dev.deviceTypeId == "routineStep":
            self.routine_steps.pop(dev.id, None)
        
        self._wake()
                
    ########################################
    def deviceUpdated(self, oldDev, newDev):
        """Called for every device change in the house (subscribeToChanges), so it must
        be cheap: dictionary lookups only, no walks, no logging unless the level asks."""
        # Call parent class to properly register for cross-plugin updates
        indigo.PluginBase.deviceUpdated(self, oldDev, newDev)
        
        dev_id = newDev.id
        
        if newDev.pluginId == self.pluginId:
            if newDev.deviceTypeId == "routineStep" and dev_id in self.routine_steps:
                try:
                    self.routine_steps[dev_id] = int(newDev.pluginProps.get("routineId", 0) or 0)
                except ValueError:
                    pass
            
            # Re-evaluate any zone that includes this room as a member (only on occupied state change)
            elif newDev.deviceTypeId == "roomOccupancy":
                old_occupied = oldDev.states.get("occupied", False)
                new_occupied = newDev.states.get("occupied", False)
                if old_occupied != new_occupied:
                    # Skip if this change was caused by a zone action (avoid feedback loop)
                    if dev_id not in self.zone_internal_action:
                        for zone_id, zone_data in self.zone_sensors.items():
                            if dev_id in zone_data["member_rooms"]:
                                if self.log_level >= LOG_DEBUG:
                                    self.log_debug(f"Member room {newDev.name} changed (occupied={new_occupied}); re-evaluating zone {indigo.devices[zone_id].name}")
                                self.evaluate_zone_occupancy(indigo.devices[zone_id])
        elif self.log_level >= LOG_DETAILED_DEBUG:
            # Firehose-level log for every device update from external plugins
            self.log_trace(f"deviceUpdated CALLED: {newDev.name} (ID: {dev_id}, plugin: {newDev.pluginId})")
        
        # House mode controllers that depend on this device: evaluate now on the loop thread
        cids = self.controller_watch_devs.get(dev_id)
        if cids:
            self.controller_dirty.update(cids)
            self._wake_event.set()
        
        # Room sensors
        room_ids = self.sensor_rooms.get(dev_id)
        if not room_ids:
            return
        sensor_data = self.occupancy_sensors.get(room_ids[0])
        if sensor_data is None:
            return
        
        new_active = self.is_sensor_active(newDev)
        if self.log_level >= LOG_DETAILED_DEBUG:
            self.log_trace(f"Sensor update: {newDev.name}, old_active={self.is_sensor_active(oldDev)}, new_active={new_active}")
        
        # Get the previously stored state for this sensor (first room that uses it)
        prev_stored_state = sensor_data["last_sensor_states"].get(dev_id)
        
        # Process if:
        # 1. State actually changed from what we last saw (not just what oldDev shows)
        # 2. We haven't seen this sensor before (first time)
        if prev_stored_state is None or prev_stored_state != new_active:
            # State actually changed - update our tracking and process immediately
            sensor_data["last_sensor_states"][dev_id] = new_active
            if self.log_level >= LOG_DEBUG:
                self.log_debug(f"State changed for {newDev.name}: {prev_stored_state} -> {new_active}")
            self.check_occupancy_sensors(newDev)
            # Timers / activity times may have moved: re-plan the run loop
            self._wake_event.set()
        elif self.log_level >= LOG_DETAILED_DEBUG:
            self.log_trace(f"Ignoring duplicate state update for {newDev.name} (still {new_active})")
            
    ########################################
    # HOUSE MODE CONTROLLER
    ########################################
    
    # ----- Lifecycle -----
    
    def start_mode_controller(self, dev):
        """Initialize a house mode controller"""
        # Pick up new states added in later versions (lightLevel, activeSpecialModes…)
        try:
            dev.stateListOrDisplayStateIdChanged()
            dev = indigo.devices[dev.id]
        except Exception as e:
            self.log_error(f"State schema refresh failed for {dev.name}: {e}")
        normal_modes  = [m.strip() for m in dev.pluginProps.get("normalModes", "").split(",") if m.strip()]
        special_modes = [m.strip() for m in dev.pluginProps.get("specialModes", "").split(",") if m.strip()]
        
        self.mode_controllers[dev.id] = {
            "normal_modes": normal_modes,
            "special_modes": special_modes,
            "all_modes": normal_modes + special_modes
        }
        
        # Initialize cycle position state for this controller
        self.cycle_position[dev.id] = {
            "date": None,            # date string the cycle was last reset for
            "last_index": -1,        # highest index in normal_modes that has been activated today
        }
        
        # Initialize states if not set
        if not dev.states.get("currentMode"):
            if normal_modes:
                # Determine correct mode based on current time at startup (don't fire actions yet)
                initial_index = self._compute_startup_index(dev)
                if initial_index >= 0:
                    initial_mode = normal_modes[initial_index]
                    self.cycle_position[dev.id]["last_index"] = initial_index
                    self.cycle_position[dev.id]["date"] = datetime.now().strftime("%Y-%m-%d")
                else:
                    initial_mode = normal_modes[0]
                self._set_active_mode(dev, initial_mode, is_normal=True, fire_actions=False)
            else:
                log(f"No modes configured for {dev.name}", level="WARNING")
        else:
            # Controller already has states from a previous run.
            # Ensure bound variables reflect the current values (covers plugin restart
            # and the user binding a new variable to an existing controller).
            self._sync_mode_variables(
                dev,
                current_mode=dev.states.get("currentMode", "") or None,
                normal_mode=dev.states.get("normalMode", "") or None,
            )
                
        # Restore special modes that were active before a restart
        self._restore_specials(dev)
            
        # Auto-create mode switch devices if enabled
        if dev.pluginProps.get("autoCreateDevices", True):
            self.create_mode_switches(dev)
            
    ########################################
    def create_mode_switches(self, controller_dev):
        """Create mode switch devices for all configured modes"""
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return
            
        all_modes      = controller_data["all_modes"]
        normal_modes   = controller_data["normal_modes"]
        
        for mode_name in all_modes:
            device_name = f"{controller_dev.name} - {mode_name}"
            existing    = None
            
            for dev in indigo.devices.iter(filter="self"):
                if dev.deviceTypeId == "modeSwitch" and dev.name == device_name:
                    existing = dev
                    break
                    
            if not existing:
                props = {
                    "controllerId": str(controller_dev.id),
                    "modeName": mode_name,
                    "modeType": "normal" if mode_name in normal_modes else "special"
                }
                
                indigo.device.create(
                    protocol        = indigo.kProtocol.Plugin,
                    address         = mode_name.lower().replace(" ", "_"),
                    name            = device_name,
                    deviceTypeId    = "modeSwitch",
                    props           = props,
                    folder          = controller_dev.folderId
                )
                
                self.log_detail(f"Created mode switch: {device_name}")
                
    ########################################
    def start_mode_switch(self, dev):
        """Initialize a mode switch device"""
        # First-time upgrade: refresh device state schema if it's out of date
        try:
            if dev.stateListOrDisplayStateIdChanged():
                self.log_debug(f"Refreshing state schema for {dev.name}")
                dev.replacePluginPropsOnServer(dev.pluginProps)
                return
        except Exception as e:
            self.log_error(f"State schema refresh check failed for {dev.name}: {e}")
        
        controller_id = int(dev.pluginProps.get("controllerId", 0))
        mode_name     = dev.pluginProps.get("modeName", "")
        mode_type     = dev.pluginProps.get("modeType", "normal")
        
        self.mode_switches[dev.id] = {
            "controller_id": controller_id,
            "mode_name": mode_name,
            "mode_type": mode_type
        }
        
        # onOffState from whether this mode is currently active, plus auto-end states
        # (guaranteed to exist after the schema refresh above) — one write, changed values only
        updates = []
        if controller_id in indigo.devices:
            controller = indigo.devices[controller_id]
            is_active  = controller.states.get("currentMode", "") == mode_name
            updates.append({"key": "onOffState", "value": is_active})
        remaining = dev.states.get("autoEndRemaining", 0) or 0
        updates += [
            {"key": "autoEndAt",        "value": dev.states.get("autoEndAt", "") or ""},
            {"key": "autoEndRemaining", "value": remaining,
             "uiValue": self._format_minutes(remaining) if remaining else "0m"},
        ]
        self._push_states(dev, updates)
            
    # ----- Cycle helpers -----
    
    def _parse_schedule_time(self, time_str):
        """Parse 'HH:MM' string into a (hour, minute) tuple. Returns None if invalid."""
        try:
            parts = time_str.strip().split(":")
            if len(parts) != 2:
                return None
            return (int(parts[0]), int(parts[1]))
        except:
            return None
            
    def _normal_mode_switch(self, controller_dev, mode_name):
        """Find the modeSwitch device for a given mode name on this controller."""
        for switch_id, switch_data in self.mode_switches.items():
            if switch_data["controller_id"] == controller_dev.id and switch_data["mode_name"] == mode_name:
                return indigo.devices[switch_id]
        return None
        
    def _scheduled_minutes(self, switch_dev):
        """Return scheduled time as minutes since midnight, or None if not scheduled."""
        if not switch_dev or not switch_dev.pluginProps.get("useSchedule", False):
            return None
        parsed = self._parse_schedule_time(switch_dev.pluginProps.get("scheduleTime", ""))
        if not parsed:
            return None
        return parsed[0] * 60 + parsed[1]
        
    def _compute_startup_index(self, controller_dev):
        """Walk the normal-mode cycle to find which one should be active given the current time.
        Returns the index of the highest-indexed normal mode whose scheduled time has passed today,
        or -1 if none have."""
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return -1
        normal_modes = controller_data["normal_modes"]
        now          = datetime.now()
        now_minutes  = now.hour * 60 + now.minute
        
        last_passed = -1
        for i, mode_name in enumerate(normal_modes):
            switch = self._normal_mode_switch(controller_dev, mode_name)
            sched  = self._scheduled_minutes(switch)
            if sched is None:
                continue
            if now_minutes >= sched:
                last_passed = i
        return last_passed
        
    # ----- Main evaluation loop -----
    
    def evaluate_all_controllers(self):
        """Evaluate home mode controllers that need it.
        
        A controller is evaluated when it's been marked dirty (a device/variable it
        depends on changed, or a mode was changed) or when its next deadline arrives.
        Every controller gets a deadline at the next minute boundary (schedules, day
        rollover and pull-forward windows are minute-based); delays, timed special
        modes and countdown writes register earlier deadlines as needed.
        Otherwise it isn't touched — no device reads.
        """
        now = datetime.now()
        dirty, self.controller_dirty = self.controller_dirty, set()
        next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        
        for controller_id in list(self.mode_controllers.keys()):
            due = self.controller_next_eval.get(controller_id)
            if controller_id not in dirty and due is not None and now < due:
                self._wake_at(due)
                continue
            if controller_id not in indigo.devices:
                continue
            
            self._ctrl_collect = [next_minute]
            try:
                self.evaluate_controller(indigo.devices[controller_id])
            except Exception as e:
                log(f"Error evaluating controller {controller_id}: {e}", level="ERROR")
            finally:
                deadlines, self._ctrl_collect = self._ctrl_collect, None
            
            nxt = min(deadlines)
            self.controller_next_eval[controller_id] = nxt
            self._wake_at(nxt)
                
    def evaluate_controller(self, controller_dev):
        """Evaluate a single controller: day rollover, normal cycle, lux pull-forward, special auto-end."""
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return
        normal_modes = controller_data["normal_modes"]
        if not normal_modes:
            return
            
        cycle = self.cycle_position[controller_dev.id]
        now   = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        
        # Day rollover: reset when we cross the first normal mode's scheduled time
        first_switch = self._normal_mode_switch(controller_dev, normal_modes[0])
        first_sched  = self._scheduled_minutes(first_switch)
        now_minutes  = now.hour * 60 + now.minute
        
        if cycle["date"] != today_str:
            # New day. Reset the cycle if first mode's scheduled time has passed (or if there's no first schedule).
            if first_sched is None or now_minutes >= first_sched:
                cycle["last_index"] = -1
                cycle["date"]       = today_str
                self.log_debug(f"Cycle reset for {controller_dev.name} (new day)")
        
        # Step 1: evaluate the normal cycle (find the next mode that should activate)
        # Only walks forward from cycle["last_index"]
        next_index = self._find_next_normal_activation(controller_dev, now, now_minutes)
        
        if next_index is not None and next_index > cycle["last_index"]:
            target_mode = normal_modes[next_index]
            cycle["last_index"] = next_index
            
            # Update normalMode state regardless of whether a special is active
            old_normal = controller_dev.states.get("normalMode", "")
            self._push_states(controller_dev, [{"key": "normalMode", "value": target_mode}])
            
            # Sync the normal-mode variable (current-mode variable will be synced
            # by _set_active_mode below if no special is active)
            self._sync_mode_variables(controller_dev, normal_mode=target_mode)
            
            # Fire normalModeChanged trigger
            if old_normal != target_mode:
                for trigger in indigo.triggers.iter(filter="self.normalModeChanged"):
                    if int(trigger.pluginProps.get("controllerId", 0)) == controller_dev.id:
                        indigo.trigger.execute(trigger)
            
            # End any special modes set to finish at the next normal transition
            for mode_name, info in list(self.active_specials.get(controller_dev.id, {}).items()):
                if info.get("end_type") == "until_next_normal_transition":
                    self.log_detail(f"Ending special mode {mode_name} (next normal transition)")
                    self._end_special_mode(controller_dev, mode_name, reason="next_normal_transition", apply_effective=False)
            
            # Whatever is now in charge (a special, or the new normal mode) becomes the active mode
            self._apply_effective_mode(controller_dev)
        
        # Step 2: check special mode auto-end (timed)
        for mode_name, info in list(self.active_specials.get(controller_dev.id, {}).items()):
            if info.get("end_type") == "timed" and info.get("ends_at"):
                remaining = (info["ends_at"] - now).total_seconds()
                switch = self._normal_mode_switch(controller_dev, mode_name)
                # Expiry is checked every second; the countdown state is only written
                # every COUNTDOWN_WRITE_INTERVAL seconds (the end path below zeroes it).
                if switch and remaining > 0:
                    now_m = time.monotonic()
                    if now_m - self.countdown_last_write.get(switch.id, 0) >= COUNTDOWN_WRITE_INTERVAL:
                        secs = int(math.ceil(remaining))
                        self._push_states(switch, [{"key": "autoEndRemaining", "value": secs,
                                                    "uiValue": self._format_minutes(secs)}])
                        self.countdown_last_write[switch.id] = now_m
                    # Next countdown write, and the exact end time
                    self._wake_at(now + timedelta(seconds=max(0.0, COUNTDOWN_WRITE_INTERVAL - (time.monotonic() - self.countdown_last_write.get(switch.id, 0)))))
                if remaining > 0:
                    self._wake_at(info["ends_at"])
                if remaining <= 0:
                    self.log_detail(f"Special mode {mode_name} auto-ended (timer expired)")
                    self._end_special_mode(controller_dev, mode_name, reason="timer_expired")
        
        # Step 3: light level, then special modes that switch themselves on and off
        self._evaluate_light_level(controller_dev, now)
        self._evaluate_special_conditions(controller_dev, now)
                    
    def _find_next_normal_activation(self, controller_dev, now, now_minutes):
        """Determine if any normal mode should activate now, walking forward from the current cycle position.
        Returns the index of the mode to activate, or None.
        
        Rules:
          - Time eligibility: any later index whose scheduled time has passed today (highest such wins).
          - Lux eligibility: only the next-in-sequence mode, within its pull-forward window.
        """
        controller_data = self.mode_controllers[controller_dev.id]
        normal_modes    = controller_data["normal_modes"]
        cycle           = self.cycle_position[controller_dev.id]
        
        # Find time-eligible modes first: any later index whose scheduled time has passed.
        # Pick the highest index so multiple missed transitions catch up in one tick.
        time_eligible = -1
        for i in range(cycle["last_index"] + 1, len(normal_modes)):
            switch = self._normal_mode_switch(controller_dev, normal_modes[i])
            sched  = self._scheduled_minutes(switch)
            if sched is not None and now_minutes >= sched:
                time_eligible = i
        
        if time_eligible >= 0:
            return time_eligible
        
        # No time match. Check lux for the next-in-sequence mode only.
        next_idx = cycle["last_index"] + 1
        if next_idx >= len(normal_modes):
            return None
        next_switch = self._normal_mode_switch(controller_dev, normal_modes[next_idx])
        if not next_switch:
            return None
        if not next_switch.pluginProps.get("useLuxSensor", False):
            return None
        sched = self._scheduled_minutes(next_switch)
        if sched is None:
            return None  # Lux without a schedule has no window to pull forward into
        
        try:
            pull_forward = int(next_switch.pluginProps.get("luxPullForwardMinutes", 60) or 60)
        except:
            pull_forward = 60
        window_start = sched - pull_forward
        
        # Are we inside the pull-forward window?
        if now_minutes < window_start:
            return None
        if now_minutes >= sched:
            return next_idx  # Safety; time path should have caught this
        
        # Inside window. Check lux condition with delay.
        if self._lux_condition_held(next_switch, now):
            return next_idx
        return None
        
    def _lux_condition_held(self, switch_dev, now):
        """Check whether the lux condition has been continuously satisfied for the configured delay.
        The delay applies symmetrically: if the condition drops, the timer resets, preventing thrash."""
        if switch_dev.pluginProps.get("luxSource", "sensor") == "lightLevel":
            return self._light_level_condition_held(switch_dev, now)
        lux_sensor_id = int(switch_dev.pluginProps.get("luxSensorId", 0) or 0)
        if not lux_sensor_id or lux_sensor_id not in indigo.devices:
            return False
        lux_sensor = indigo.devices[lux_sensor_id]
        try:
            threshold = float(switch_dev.pluginProps.get("luxThreshold", 100))
        except:
            threshold = 100.0
        comparison = switch_dev.pluginProps.get("luxComparison", "below")
        try:
            delay = int(switch_dev.pluginProps.get("luxDelay", 300) or 300)
        except:
            delay = 300
        
        # Read lux value from common sensor state names
        lux_value = None
        if "brightnessLevel" in lux_sensor.states:
            try: lux_value = float(lux_sensor.states["brightnessLevel"])
            except: pass
        elif "sensorValue" in lux_sensor.states:
            try: lux_value = float(lux_sensor.states["sensorValue"])
            except: pass
        if lux_value is None:
            return False
            
        condition_met = (comparison == "below" and lux_value < threshold) or \
                        (comparison == "above" and lux_value > threshold)
        
        timer = self.lux_timers.setdefault(switch_dev.id, {"start_time": None})
        
        if not condition_met:
            timer["start_time"] = None
            return False
            
        if timer["start_time"] is None:
            timer["start_time"] = now
            self._wake_at(now + timedelta(seconds=delay))
            return False
            
        elapsed = (now - timer["start_time"]).total_seconds()
        if elapsed < delay:
            self._wake_at(timer["start_time"] + timedelta(seconds=delay))
            return False
        return True
        
    def _light_level_condition_held(self, switch_dev, now):
        """Lux pull-forward using the controller's own lightLevel state instead of a sensor."""
        try:
            controller = indigo.devices[int(switch_dev.pluginProps.get("controllerId", 0))]
        except Exception:
            return False
        level  = controller.states.get("lightLevel", "") or ""
        target = switch_dev.pluginProps.get("lightLevelTarget", "Dark")
        wanted = {"Dark": ("Dark",), "DullOrDark": ("Dull", "Dark"),
                  "Bright": ("Bright",), "DullOrBright": ("Dull", "Bright")}.get(target, ("Dark",))
        condition_met = level in wanted
        try:
            delay = int(switch_dev.pluginProps.get("luxDelay", 300) or 300)
        except Exception:
            delay = 300
        timer = self.lux_timers.setdefault(switch_dev.id, {"start_time": None})
        if not condition_met:
            timer["start_time"] = None
            return False
        if timer["start_time"] is None:
            timer["start_time"] = now
            self._wake_at(now + timedelta(seconds=delay))
            return False
        if (now - timer["start_time"]).total_seconds() < delay:
            self._wake_at(timer["start_time"] + timedelta(seconds=delay))
            return False
        return True
        
    # ----- Mode setting (low level) -----
    
    def _sync_mode_variables(self, controller_dev, current_mode=None, normal_mode=None):
        """Write current and/or normal mode names to bound Indigo variables.
        Pass None for either argument to leave that variable untouched."""
        if current_mode is not None:
            self._write_bound_variable(
                controller_dev.pluginProps.get("currentModeVariableId", ""),
                current_mode,
                controller_dev.name,
                label="current mode"
            )
        if normal_mode is not None:
            self._write_bound_variable(
                controller_dev.pluginProps.get("normalModeVariableId", ""),
                normal_mode,
                controller_dev.name,
                label="normal mode"
            )
            
    def _write_bound_variable(self, variable_id_str, value, controller_name, label="value"):
        """Write a value to an Indigo variable, ignoring blanks and the '-1' menu placeholder."""
        if not variable_id_str or variable_id_str in ("-1", "0", ""):
            return
        try:
            variable_id = int(variable_id_str)
        except (ValueError, TypeError):
            return
        if variable_id <= 0:
            return
        if variable_id not in indigo.variables:
            log(f"Bound {label} variable (id {variable_id}) for {controller_name} no longer exists", level="WARNING")
            return
        try:
            indigo.variable.updateValue(variable_id, str(value))
        except Exception as e:
            log(f"Failed to update {label} variable for {controller_name}: {e}", level="WARNING")
            
    def _set_active_mode(self, controller_dev, mode_name, is_normal=False, fire_actions=True):
        """Set the active mode on a controller, update switches, fire triggers and action groups.
        is_normal: whether this is a normal-cycle mode change (also updates normalMode state).
        fire_actions: whether to run On Activated/Deactivated action groups.
        """
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return
        if mode_name not in controller_data["all_modes"]:
            log(f"Invalid mode: {mode_name}", level="WARNING")
            return
            
        previous_mode = controller_dev.states.get("currentMode", "")
        if previous_mode == mode_name:
            return  # No change
        mode_type = "normal" if mode_name in controller_data["normal_modes"] else "special"
        
        # Update controller states
        states = [
            {"key": "currentMode", "value": mode_name},
            {"key": "previousMode", "value": previous_mode},
            {"key": "modeType", "value": mode_type},
        ]
        if is_normal:
            states.append({"key": "normalMode", "value": mode_name})
        self._push_states(controller_dev, states)
        
        # Sync bound variables
        self._sync_mode_variables(controller_dev, current_mode=mode_name,
                                  normal_mode=(mode_name if is_normal else None))
        
        # Fire On Deactivated for the previous mode's switch
        if fire_actions and previous_mode:
            prev_switch = self._normal_mode_switch(controller_dev, previous_mode)
            if prev_switch:
                self._run_mode_action(prev_switch, "deactivated")
        
        # Update all mode switches' onOffState
        self._update_mode_switches(controller_dev)
        
        # Fire On Activated for new mode's switch
        if fire_actions:
            new_switch = self._normal_mode_switch(controller_dev, mode_name)
            if new_switch:
                self._run_mode_action(new_switch, "activated")
        
        # Fire triggers
        self._trigger_mode_change(controller_dev, mode_name, mode_type, previous_mode)
        
        self._wake(controller_dev.id)
        self.log_info(f"Mode changed to: {mode_name} (type: {mode_type})")
        
    def _update_mode_switches(self, controller_dev):
        """Sync onOffState on all mode switch devices to match controller's currentMode."""
        current_mode = controller_dev.states.get("currentMode", "")
        for switch_id, switch_data in self.mode_switches.items():
            if switch_data["controller_id"] == controller_dev.id:
                switch_dev = indigo.devices[switch_id]
                is_active  = switch_data["mode_name"] == current_mode
                updates    = [{"key": "onOffState", "value": is_active}]
                # Clear auto-end UI if mode is no longer active
                if not is_active:
                    updates += [
                        {"key": "autoEndAt",        "value": ""},
                        {"key": "autoEndRemaining", "value": 0, "uiValue": "0m"},
                    ]
                self._push_states(switch_dev, updates)
                    
    def _run_mode_action(self, switch_dev, phase):
        """Run On Activated / On Deactivated action groups for a mode switch."""
        mode_type = switch_dev.pluginProps.get("modeType", "normal")
        if mode_type == "normal":
            prop = "onActivatedAction" if phase == "activated" else "onDeactivatedAction"
        else:
            prop = "onActivatedActionSpecial" if phase == "activated" else "onDeactivatedActionSpecial"
        action_group_id = switch_dev.pluginProps.get(prop, "")
        if action_group_id and action_group_id != "":
            try:
                indigo.actionGroup.execute(int(action_group_id))
            except Exception as e:
                log(f"Failed to run {phase} action group for {switch_dev.name}: {e}", level="WARNING")
                
    def _trigger_mode_change(self, controller_dev, mode_name, mode_type, previous_mode):
        """Fire Indigo triggers for mode transitions."""
        # Generic modeChanged
        for trigger in indigo.triggers.iter(filter="self.modeChanged"):
            if int(trigger.pluginProps.get("controllerId", 0)) == controller_dev.id:
                filter_mode = trigger.pluginProps.get("modeName", "").strip()
                if not filter_mode or filter_mode == mode_name:
                    indigo.trigger.execute(trigger)
                    
        # Special mode activated
        if mode_type == "special":
            for trigger in indigo.triggers.iter(filter="self.specialModeActivated"):
                if int(trigger.pluginProps.get("controllerId", 0)) == controller_dev.id:
                    filter_mode = trigger.pluginProps.get("modeName", "").strip()
                    if not filter_mode or filter_mode == mode_name:
                        indigo.trigger.execute(trigger)
                        
        # Special mode deactivated (previous was special, current is not)
        controller_data = self.mode_controllers.get(controller_dev.id, {})
        if previous_mode and previous_mode in controller_data.get("special_modes", []) and mode_type != "special":
            for trigger in indigo.triggers.iter(filter="self.specialModeDeactivated"):
                if int(trigger.pluginProps.get("controllerId", 0)) == controller_dev.id:
                    indigo.trigger.execute(trigger)
                    
    # ----- Special mode activation / ending -----
    
    def _special_priority(self, controller_dev, mode_name):
        switch = self._normal_mode_switch(controller_dev, mode_name)
        try:
            return int(switch.pluginProps.get("priority", 50)) if switch else 50
        except Exception:
            return 50
            
    def _effective_special(self, controller_dev):
        """The special mode in charge: highest priority, then the most recently started."""
        active = self.active_specials.get(controller_dev.id, {})
        if not active:
            return None
        return max(active.items(), key=lambda kv: (kv[1].get("priority", 50), kv[1].get("started_at") or datetime.min))[0]
        
    def _apply_effective_mode(self, controller_dev, fire_actions=True):
        """Make the active mode whatever should be in charge now: the top special mode, or the normal mode."""
        controller_dev = indigo.devices[controller_dev.id]
        special = self._effective_special(controller_dev)
        if special:
            self._set_active_mode(controller_dev, special, is_normal=False, fire_actions=fire_actions)
        else:
            normal_mode = controller_dev.states.get("normalMode", "")
            if normal_mode:
                self._set_active_mode(controller_dev, normal_mode, is_normal=True, fire_actions=fire_actions)
        self._persist_specials(controller_dev)
        
    def _persist_specials(self, controller_dev):
        """Store active special modes on the controller so they survive a plugin restart."""
        active = self.active_specials.get(controller_dev.id, {})
        data = {m: {"started_at": i["started_at"].isoformat() if i.get("started_at") else None,
                    "ends_at": i["ends_at"].isoformat() if i.get("ends_at") else None,
                    "end_type": i.get("end_type", "none"), "auto": bool(i.get("auto"))}
                for m, i in active.items()}
        names = ", ".join(m for m, _ in sorted(active.items(), key=lambda kv: -kv[1].get("priority", 50)))
        controller_dev = indigo.devices[controller_dev.id]
        updates = []
        if controller_dev.states.get("activeSpecialsData", "") != json.dumps(data):
            updates.append({"key": "activeSpecialsData", "value": json.dumps(data)})
        if controller_dev.states.get("activeSpecialModes", "") != names:
            updates.append({"key": "activeSpecialModes", "value": names})
        if updates:
            self._push_states(controller_dev, updates)
            
    def _restore_specials(self, controller_dev):
        """Rebuild active special modes from the controller's stored state after a restart."""
        specials = self.mode_controllers.get(controller_dev.id, {}).get("special_modes", [])
        parse = lambda v: datetime.fromisoformat(v) if v else None
        restored = {}
        raw = controller_dev.states.get("activeSpecialsData", "") or ""
        try:
            stored = json.loads(raw) if raw else {}
        except Exception:
            stored = {}
        for mode_name, info in stored.items():
            if mode_name in specials:
                restored[mode_name] = {"switch_id": None, "started_at": parse(info.get("started_at")) or datetime.now(),
                                       "ends_at": parse(info.get("ends_at")), "end_type": info.get("end_type", "none"),
                                       "auto": bool(info.get("auto")), "priority": 50}
        # Upgrading from 1.0.51 or earlier: a special mode was showing but nothing was stored
        current = controller_dev.states.get("currentMode", "")
        if not stored and current in specials:
            restored[current] = {"switch_id": None, "started_at": datetime.now(), "ends_at": None,
                                 "end_type": "none", "auto": False, "priority": 50}
        self.active_specials[controller_dev.id] = restored
        if restored:
            self.log_info(f"Restored special mode(s) on {controller_dev.name}: {', '.join(restored)}")
            self._needs_priority_refresh = True
            
    def activate_special_mode(self, controller_dev, mode_name, duration_override_minutes=None, auto=False):
        """Activate a special mode. With stacking, several can be active and the highest priority wins."""
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return
        if mode_name not in controller_data["special_modes"]:
            log(f"{mode_name} is not a special mode", level="WARNING")
            return
        active = self.active_specials.setdefault(controller_dev.id, {})
        
        # Legacy behaviour: only one special at a time
        if controller_dev.pluginProps.get("specialStacking", "stack") == "replace":
            for other in [m for m in active if m != mode_name]:
                self.log_detail(f"Replacing active special mode {other} with {mode_name}")
                self._end_special_mode(controller_dev, other, reason="replaced", apply_effective=False)
        
        switch_dev = self._normal_mode_switch(controller_dev, mode_name)
        end_type   = "none"
        ends_at    = None
        if switch_dev:
            updates  = [{"key": "autoActivated", "value": auto}]
            end_type = switch_dev.pluginProps.get("autoEndType", "none")
            if end_type == "timed":
                duration = duration_override_minutes
                if duration is None:
                    try:
                        duration = int(switch_dev.pluginProps.get("autoEndDurationMinutes", 60) or 60)
                    except:
                        duration = 60
                ends_at = datetime.now() + timedelta(minutes=duration)
                updates += [
                    {"key": "autoEndAt",        "value": ends_at.strftime("%Y-%m-%d %H:%M:%S")},
                    {"key": "autoEndRemaining", "value": duration * 60,
                     "uiValue": self._format_minutes(duration * 60)},
                ]
                self.countdown_last_write[switch_dev.id] = time.monotonic()
            self._push_states(switch_dev, updates)
            # Switching on by hand clears any pause on automatic switching
            if not auto and switch_dev.id in self.auto_suppressed:
                self._set_suppressed(switch_dev, False)
        
        active[mode_name] = {
            "switch_id": switch_dev.id if switch_dev else None,
            "started_at": datetime.now(),
            "ends_at": ends_at,
            "end_type": end_type,
            "auto": auto,
            "priority": self._special_priority(controller_dev, mode_name),
        }
        self._wake(controller_dev.id)
        self.log_info(f"Special mode on: {mode_name}" + (" (automatic)" if auto else ""))
        self._apply_effective_mode(controller_dev)
        
    def _end_special_mode(self, controller_dev, mode_name=None, reason="manual", apply_normal=True, apply_effective=None):
        """End a special mode (by default the one in charge), then hand over to whatever should be in charge."""
        if apply_effective is None:
            apply_effective = apply_normal
        active = self.active_specials.get(controller_dev.id, {})
        if mode_name is None:
            mode_name = self._effective_special(controller_dev)
        if not mode_name or mode_name not in active:
            return
        active.pop(mode_name)
        
        switch = self._normal_mode_switch(controller_dev, mode_name)
        if switch:
            self._push_states(switch, [
                {"key": "autoEndAt", "value": ""},
                {"key": "autoEndRemaining", "value": 0, "uiValue": "0m"},
                {"key": "autoActivated", "value": False},
            ])
            # Switched off by hand while its conditions still hold: don't switch straight back on.
            # Automatic switching resumes once the conditions have cleared.
            if reason.startswith("manual") and self._has_conditions(switch) and self._conditions_met(switch):
                self._set_suppressed(switch, True)
                self.log_info(f"{mode_name}: automatic switching paused until its conditions clear")
        
        self._wake(controller_dev.id)
        self.log_info(f"Special mode ended: {mode_name} (reason: {reason})")
        
        if apply_effective:
            self._apply_effective_mode(controller_dev)
        else:
            self._persist_specials(controller_dev)
            
    def _end_all_specials(self, controller_dev, reason="manual"):
        for mode_name in list(self.active_specials.get(controller_dev.id, {})):
            self._end_special_mode(controller_dev, mode_name, reason=reason, apply_effective=False)
        self._apply_effective_mode(controller_dev)
        
    # ----- Special modes that switch themselves on and off -----
    
    def _set_suppressed(self, switch_dev, value):
        if value:
            self.auto_suppressed.add(switch_dev.id)
        else:
            self.auto_suppressed.discard(switch_dev.id)
        self._push_states(switch_dev, [{"key": "autoSuppressed", "value": value}])
            
    def _has_conditions(self, switch_dev):
        return any(switch_dev.pluginProps.get(f"cond{n}Type", "none") not in ("", "none") for n in (1, 2, 3))
        
    @staticmethod
    def _truthy(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value > 0
        return str(value).strip().lower() in ("true", "on", "yes", "1", "open", "opened", "occupied", "home", "detected", "tripped")
        
    def _compare(self, value, op, target):
        if op == "true":
            return self._truthy(value)
        if op == "false":
            return not self._truthy(value)
        v, t = str(value).strip(), str(target or "").strip()
        if op in ("gt", "lt"):
            try:
                fv, ft = float(v), float(t)
            except (TypeError, ValueError):
                return False
            return fv > ft if op == "gt" else fv < ft
        if op == "eq":
            return v.lower() == t.lower()
        if op == "ne":
            return v.lower() != t.lower()
        if op == "contains":
            return t.lower() in v.lower()
        return False
        
    def _condition_result(self, props, n):
        """Evaluate one condition slot. Returns True / False, or None if the slot is unused."""
        ctype = props.get(f"cond{n}Type", "none")
        if ctype in ("", "none"):
            return None
        try:
            if ctype == "devices":
                ids = [int(i) for i in (props.get(f"cond{n}Devices") or []) if str(i).isdigit()]
                states = [bool(self.is_sensor_active(indigo.devices[i])) for i in ids if i in indigo.devices]
                if not states:
                    return False
                rule = props.get(f"cond{n}DevicesRule", "allOff")
                return {"allOff": not any(states), "allOn": all(states),
                        "anyOn": any(states), "anyOff": not all(states)}.get(rule, False)
            if ctype == "state":
                dev_id = int(props.get(f"cond{n}Device", 0) or 0)
                state = props.get(f"cond{n}State", "")
                if dev_id not in indigo.devices or not state:
                    return False
                dev = indigo.devices[dev_id]
                if state not in dev.states:
                    return False
                return self._compare(dev.states[state], props.get(f"cond{n}Op", "true"), props.get(f"cond{n}Value", ""))
            if ctype == "variable":
                var_id = int(props.get(f"cond{n}Variable", 0) or 0)
                if var_id not in indigo.variables:
                    return False
                return self._compare(indigo.variables[var_id].value, props.get(f"cond{n}Op", "true"), props.get(f"cond{n}Value", ""))
        except Exception as e:
            self.log_debug(f"Condition {n} could not be evaluated: {e}")
            return False
        return None
        
    def _conditions_met(self, switch_dev):
        props = switch_dev.pluginProps
        results = [r for r in (self._condition_result(props, n) for n in (1, 2, 3)) if r is not None]
        if not results:
            return False
        return all(results) if props.get("conditionMatch", "all") == "all" else any(results)
        
    def _evaluate_special_conditions(self, controller_dev, now):
        """Switch special modes on and off from their conditions, with delays so they don't flap."""
        if self._needs_priority_refresh:
            # Priorities of restored specials can only be read once the switch devices have started
            for mode_name, info in self.active_specials.get(controller_dev.id, {}).items():
                info["priority"] = self._special_priority(controller_dev, mode_name)
            self._needs_priority_refresh = False
            self._apply_effective_mode(controller_dev, fire_actions=False)
            
        active = self.active_specials.get(controller_dev.id, {})
        for switch_id, data in list(self.mode_switches.items()):
            if data["controller_id"] != controller_dev.id or data["mode_type"] != "special":
                continue
            if switch_id not in indigo.devices:
                continue
            switch = indigo.devices[switch_id]
            if not self._has_conditions(switch):
                continue
            mode_name = data["mode_name"]
            met = self._conditions_met(switch)
            st = self.condition_state.get(switch_id)
            if st is None or st["met"] != met:
                st = self.condition_state[switch_id] = {"met": met, "since": now}
                self._push_states(switch, [{"key": "conditionsMet", "value": met}])
                self.log_detail(f"{mode_name}: conditions {'met' if met else 'no longer met'}")
            held = (now - st["since"]).total_seconds()
            
            if switch_id in self.auto_suppressed:
                if not met:
                    self._set_suppressed(switch, False)
                    self.log_detail(f"{mode_name}: conditions cleared, automatic switching resumed")
                continue
            
            try:
                on_delay = int(switch.pluginProps.get("activateDelay", 60) or 0)
            except ValueError:
                on_delay = 60
            try:
                off_delay = int(switch.pluginProps.get("deactivateDelay", 120) or 0)
            except ValueError:
                off_delay = 120
                
            if met and mode_name not in active:
                if held >= on_delay:
                    self.activate_special_mode(controller_dev, mode_name, auto=True)
                else:
                    self._wake_at(st["since"] + timedelta(seconds=on_delay))
            elif (not met and mode_name in active and active[mode_name].get("auto")
                  and switch.pluginProps.get("autoDeactivate", True)):
                if held >= off_delay:
                    self._end_special_mode(controller_dev, mode_name, reason="conditions_cleared")
                else:
                    self._wake_at(st["since"] + timedelta(seconds=off_delay))
                
    # ----- Light level -----
    
    def _read_light_level(self, controller_dev):
        """Return (level, reading) from the configured source, or (None, None) if it can't be read."""
        props = controller_dev.pluginProps
        source = props.get("lightSourceType", "numericDevice")
        if source == "darkFlags":
            state = (props.get("darkFlagState", "isDark") or "isDark").strip()
            flags = []
            for i in props.get("darkFlagDevices") or []:
                try:
                    dev = indigo.devices[int(i)]
                except Exception:
                    continue
                if state in dev.states:
                    flags.append(self._truthy(dev.states[state]))
            if not flags:
                return None, None
            dark = sum(flags)
            level = "Dark" if dark == len(flags) else "Bright" if dark == 0 else "Dull"
            return level, f"{dark}/{len(flags)} dark"
        try:
            if source == "numericVariable":
                value = float(indigo.variables[int(props.get("lightVariableId", 0))].value)
            else:
                dev = indigo.devices[int(props.get("lightDeviceId", 0))]
                value = float(dev.states[props.get("lightStateName", "")])
        except Exception:
            return None, None
        try:
            dark_below = float(props.get("darkBelow", 30))
            bright_above = float(props.get("brightAbove", 300))
        except ValueError:
            dark_below, bright_above = 30.0, 300.0
        level = "Dark" if value < dark_below else "Bright" if value > bright_above else "Dull"
        return level, f"{value:g}"
        
    def _evaluate_light_level(self, controller_dev, now):
        props = controller_dev.pluginProps
        if not props.get("useLightLevel", False):
            return
        level, reading = self._read_light_level(controller_dev)
        if level is None:
            return
        controller_dev = indigo.devices[controller_dev.id]
        # The raw reading is informational and polled every second: write it at most
        # every COUNTDOWN_WRITE_INTERVAL seconds (and always alongside a level change below).
        if reading is not None and controller_dev.states.get("lightValue", "") != reading:
            now_m = time.monotonic()
            if now_m - self.light_value_last_write.get(controller_dev.id, 0) >= COUNTDOWN_WRITE_INTERVAL:
                self._push_states(controller_dev, [{"key": "lightValue", "value": reading}])
                self.light_value_last_write[controller_dev.id] = now_m
            else:
                # Throttled: come back when the write is allowed
                self._wake_at(now + timedelta(seconds=COUNTDOWN_WRITE_INTERVAL - (now_m - self.light_value_last_write.get(controller_dev.id, 0))))
        current = controller_dev.states.get("lightLevel", "") or ""
        if level == current:
            self.light_pending.pop(controller_dev.id, None)
            return
        pending = self.light_pending.get(controller_dev.id)
        if not pending or pending["level"] != level:
            self.light_pending[controller_dev.id] = {"level": level, "since": now}
            if current:   # the very first reading after setup applies straight away
                try:
                    delay = int(props.get("lightLevelDelay", 300) or 0)
                except ValueError:
                    delay = 300
                self._wake_at(now + timedelta(seconds=delay))
                return
        try:
            delay = int(props.get("lightLevelDelay", 300) or 0)
        except ValueError:
            delay = 300
        if current and (now - self.light_pending[controller_dev.id]["since"]).total_seconds() < delay:
            self._wake_at(self.light_pending[controller_dev.id]["since"] + timedelta(seconds=delay))
            return
        self.light_pending.pop(controller_dev.id, None)
        light_updates = [
            {"key": "lightLevel", "value": level},
            {"key": "lightLevelSince", "value": now.strftime("%Y-%m-%d %H:%M:%S")},
        ]
        if reading is not None:
            light_updates.append({"key": "lightValue", "value": reading})
            self.light_value_last_write[controller_dev.id] = time.monotonic()
        self._push_states(controller_dev, light_updates)
        self._write_bound_variable(props.get("lightLevelVariableId", ""), level, controller_dev.name, label="light level")
        self.log_info(f"Light level: {level} (reading {reading})")
        for trigger in indigo.triggers.iter(filter="self.lightLevelChanged"):
            try:
                if int(trigger.pluginProps.get("controllerId", 0)) != controller_dev.id:
                    continue
            except ValueError:
                continue
            want = trigger.pluginProps.get("lightLevel", "any")
            if want in ("", "any") or want == level:
                indigo.trigger.execute(trigger)
                
    # ----- Public API used by action callbacks and the mode-switch device -----
    
    def set_controller_mode(self, controller_dev, mode_name, is_normal=False):
        """Public: set a mode by name. Routes to special activation if it's a special mode."""
        controller_data = self.mode_controllers.get(controller_dev.id)
        if not controller_data:
            return
        if mode_name in controller_data["special_modes"]:
            self.activate_special_mode(controller_dev, mode_name)
        elif mode_name in controller_data["normal_modes"]:
            # Manual normal-mode change: end any active specials, then set
            for special in list(self.active_specials.get(controller_dev.id, {})):
                self._end_special_mode(controller_dev, special, reason="manual_normal", apply_effective=False)
            self._set_active_mode(controller_dev, mode_name, is_normal=True, fire_actions=True)
            self._persist_specials(controller_dev)
        else:
            log(f"Invalid mode: {mode_name}", level="WARNING")
            
    ########################################
    # ROUTINES
    ########################################
    
    def _subst(self, text):
        """Fill in %%d:ID:state%% and %%v:ID%% codes, leaving the text alone if Indigo can't."""
        if not text:
            return ""
        try:
            return self.substitute(text)
        except Exception:
            return text
            
    @staticmethod
    def _in_window(now, start_str, end_str):
        def mins(t):
            h, m = (int(x) for x in t.strip().split(":"))
            return h * 60 + m
        try:
            start, end = mins(start_str), mins(end_str)
        except Exception:
            return True
        cur = now.hour * 60 + now.minute
        return start <= cur < end if start <= end else (cur >= start or cur < end)
        
    def _steps_for(self, routine_id):
        steps = [indigo.devices[i] for i, r in self.routine_steps.items() if r == routine_id and i in indigo.devices]
        def order(d):
            try:
                return int(d.pluginProps.get("order", 10) or 10)
            except ValueError:
                return 10
        return sorted(steps, key=lambda d: (order(d), d.name.lower()))
        
    def run_routine(self, routine_dev, source="manual"):
        """Run every step of a routine and put the reply together."""
        props = routine_dev.pluginProps
        now = datetime.now()
        self._push_states(routine_dev, [{"key": "onOffState", "value": True}])
        
        if props.get("useTimeWindow", False) and not self._in_window(now, props.get("windowStart", "00:00"), props.get("windowEnd", "23:59")):
            self._finish_routine(routine_dev, self._subst(props.get("outsideWindowText", "")), "outside time window", now)
            return
            
        # Switch on the linked special mode first, so anything watching the mode reacts straight away
        ctrl_id = props.get("modeControllerId", "")
        mode_name = (props.get("modeName", "") or "").strip()
        if ctrl_id and mode_name:
            try:
                controller = indigo.devices[int(ctrl_id)]
                self.set_controller_mode(controller, mode_name)
            except Exception as e:
                self.log_error(f"{routine_dev.name}: couldn't switch on special mode {mode_name}: {e}")
                
        said = []
        ran = 0
        for step in self._steps_for(routine_dev.id):
            try:
                if self._run_step(step, routine_dev, said, now):
                    ran += 1
            except Exception as e:
                self.log_error(f"{routine_dev.name}: step {step.name} failed: {e}")
                
        body = " ".join(s.strip() for s in said if s and str(s).strip())
        if not body:
            body = self._subst(props.get("emptyText", ""))
        reply = " ".join(x for x in (self._subst(props.get("openingText", "")).strip(), body, self._subst(props.get("closingText", "")).strip()) if x)
        self._finish_routine(routine_dev, reply, f"ran {ran} step{'s' if ran != 1 else ''}", now)
        
    def _finish_routine(self, routine_dev, reply, result, now):
        self._push_states(routine_dev, [
            {"key": "summary", "value": reply},
            {"key": "lastRun", "value": now.strftime("%Y-%m-%d %H:%M:%S")},
            {"key": "lastResult", "value": result},
            {"key": "onOffState", "value": False},
        ])
        self._write_bound_variable(routine_dev.pluginProps.get("summaryVariableId", ""), reply, routine_dev.name, label="reply")
        self.log_info(f"{routine_dev.name}: {result}. Reply: {reply}")
        for trigger in indigo.triggers.iter(filter="self.routineFinished"):
            want = trigger.pluginProps.get("routineId", "")
            if want in ("", "any") or str(want) == str(routine_dev.id):
                indigo.trigger.execute(trigger)
                
    def _run_step(self, step, routine_dev, said, now):
        """Run one step. Returns True if it ran (its conditions were met)."""
        props = step.pluginProps
        met = self._conditions_met(step) if self._has_conditions(step) else True
        messages = []
        if met:
            self._run_step_action(step)
            text = self._subst(props.get("sayWhenMet", ""))
            if text:
                messages.append(text)
            var_id = props.get("sayVariableId", "")
            if var_id not in ("", "-1", "0", None):
                try:
                    text = str(indigo.variables[int(var_id)].value or "").strip()
                    if text:
                        messages.append(text)
                except Exception:
                    self.log_error(f"{step.name}: variable {var_id} no longer exists")
            if props.get("useScript", False):
                messages.extend(self._run_step_script(step, routine_dev, now))
        else:
            text = self._subst(props.get("sayOtherwise", ""))
            if text:
                messages.append(text)
        said.extend(messages)
        self._push_states(step, [
            {"key": "lastResult", "value": "ran" if met else "skipped"},
            {"key": "lastMessage", "value": " ".join(messages)},
            {"key": "lastRun", "value": now.strftime("%Y-%m-%d %H:%M:%S")},
        ])
        self.log_detail(f"{routine_dev.name} › {step.name}: {'ran' if met else 'skipped'}" + (f" — {' '.join(messages)}" if messages else ""))
        return met
        
    def _run_step_action(self, step):
        props = step.pluginProps
        kind = props.get("actionType", "none")
        if kind == "none":
            return
        try:
            if kind == "actionGroup":
                indigo.actionGroup.execute(int(props.get("actionGroupId", 0)))
                return
            dev_id = int(props.get("actionDeviceId", 0))
            if kind == "turnOn":
                indigo.device.turnOn(dev_id)
            elif kind == "turnOff":
                indigo.device.turnOff(dev_id)
            elif kind == "toggle":
                indigo.device.toggle(dev_id)
            elif kind == "setLevel":
                indigo.dimmer.setBrightness(dev_id, value=int(float(props.get("actionLevel", 50) or 50)))
        except Exception as e:
            self.log_error(f"{step.name}: action failed: {e}")
            
    def _run_step_script(self, step, routine_dev, now):
        """Run the step's script file. Returns whatever it passed to say()."""
        path = os.path.expanduser((step.pluginProps.get("scriptPath", "") or "").strip())
        if not path:
            return []
        try:
            mtime = os.path.getmtime(path)
            cached = self.script_cache.get(path)
            if not cached or cached[0] != mtime:
                with open(path, "r", encoding="utf-8") as f:
                    cached = (mtime, compile(f.read(), path, "exec"))
                self.script_cache[path] = cached
        except Exception as e:
            self.log_error(f"{step.name}: can't load script {path}: {e}")
            return []
        lines = []
        namespace = {
            "indigo": indigo,
            "say": lambda text: lines.append(str(text)),
            "log": lambda msg: self.log_info(f"[{step.name}] {msg}"),
            "routine": routine_dev,
            "step": step,
            "now": now,
            "datetime": datetime,
            "timedelta": timedelta,
        }
        try:
            exec(cached[1], namespace)
        except Exception:
            tb = traceback.format_exc().strip().splitlines()
            where = next((l.strip() for l in reversed(tb) if l.strip().startswith("File") and path in l), "")
            self.log_error(f"{step.name}: script error: {tb[-1]} {where}")
        return lines
        
    def runRoutineAction(self, action):
        dev_id = getattr(action, "deviceId", 0)
        if dev_id in indigo.devices and indigo.devices[dev_id].deviceTypeId == "routine":
            self.run_routine(indigo.devices[dev_id], source="action")
            
    def handle_routine_action(self, action, dev):
        if action.deviceAction in (indigo.kDeviceAction.TurnOn, indigo.kDeviceAction.Toggle):
            self.run_routine(dev, source="device")
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            self._push_states(dev, [{"key": "onOffState", "value": False}])
            
    def getRoutines(self, filter="", valuesDict=None, typeId="", targetId=0):
        items = [(str(d.id), d.name) for d in indigo.devices.iter(filter="self.routine")]
        if filter == "any":
            items.insert(0, ("any", "Any routine"))
        return items
        
    def getControllerDevicesOptional(self, filter="", valuesDict=None, typeId="", targetId=0):
        return [("", "— none —")] + [(str(d.id), d.name) for d in indigo.devices.iter(filter="self.homeModeController")]
        
    ########################################
    # ROOM OCCUPANCY
    ########################################
    
    def start_room_occupancy(self, dev):
        """Initialize a room occupancy sensor"""
        # First-time upgrade: if the device's stored state list doesn't match the
        # plugin's current state list (e.g. timerExpiresAt was added in v1.0.21),
        # refresh the device's state schema before doing anything else.
        # Indigo will re-call deviceStartComm after the refresh.
        try:
            if dev.stateListOrDisplayStateIdChanged():
                self.log_debug(f"Refreshing state schema for {dev.name}")
                # Force Indigo to reload the device with the new state list
                dev.replacePluginPropsOnServer(dev.pluginProps)
                return
        except Exception as e:
            self.log_error(f"State schema refresh check failed for {dev.name}: {e}")
        
        room_name = dev.pluginProps.get("roomName", dev.name)
        
        self.occupancy_sensors[dev.id] = {
            "room_name": room_name,
            "trigger_sensors": [int(x) for x in dev.pluginProps.get("triggerSensors", [])],
            "presence_sensors": [int(x) for x in dev.pluginProps.get("presenceSensors", [])],
            "door_sensors": [int(x) for x in dev.pluginProps.get("doorSensors", [])],
            "window_sensors": [int(x) for x in dev.pluginProps.get("windowSensors", [])],
            "hold_device_id": None,
            "logical_assumption_start": None,
            "last_activity_time": datetime.now(),
            "last_boundary_close": None,
            "last_sensor_states": {},  # Track last known state of each sensor
            # Cached config used by the run loop (props changes restart the device)
            "force_off_enabled":      bool(dev.pluginProps.get("useForceOffTimeout", False)),
            "force_off_timeout_raw":  dev.pluginProps.get("forceOffTimeout", "14400"),
            "use_assumptions":        bool(dev.pluginProps.get("useLogicalAssumptions", False)),
            "assumption_max_raw":     dev.pluginProps.get("logicalAssumptionMaxDuration", "7200"),
        }
        self._rebuild_sensor_rooms()
        
        self.log_debug(f"Room occupancy configured: {room_name}")
        self.log_detail(f"  Trigger sensors: {self.occupancy_sensors[dev.id]['trigger_sensors']}")
        self.log_detail(f"  Presence sensors: {self.occupancy_sensors[dev.id]['presence_sensors']}")
        self.log_detail(f"  Door sensors: {self.occupancy_sensors[dev.id]['door_sensors']}")
        self.log_detail(f"  Window sensors: {self.occupancy_sensors[dev.id]['window_sensors']}")
        
        # Decide whether to preserve previous state across plugin restart
        preserve_state    = dev.pluginProps.get("preserveStateOnRestart", True)
        was_occupied      = dev.states.get("occupied", False)
        prior_expires_at  = dev.states.get("timerExpiresAt", "")
        prior_duration    = dev.states.get("timerDuration", 0) or self.parse_timeout_value(dev.pluginProps.get("vacancyTimeout", "300"))
        prior_remaining   = dev.states.get("timerRemaining", 0)
        prior_trapped     = dev.states.get("logicallyTrapped", False)
        prior_hold        = dev.states.get("holdActive", False)
        prior_last_trigger = dev.states.get("lastTrigger", "None") or "None"
        prior_last_change  = dev.states.get("lastChange", "")
        prior_assumed_since = dev.states.get("assumedOccupiedSince", "")
        # autoMode defaults to True for new devices (and devices upgrading from
        # older versions where the state didn't exist). Preserved across restart.
        prior_auto_mode    = dev.states.get("autoMode", True)
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        
        restored = False
        
        if preserve_state and was_occupied:
            # Restore prior occupied state. Decide what to do with the timer.
            # Prefer timerExpiresAt (added in v1.0.21) for accurate downtime accounting.
            # Fallback to timerRemaining for devices upgrading from earlier versions
            # (less accurate — doesn't account for plugin downtime — but better than losing the timer entirely).
            timer_to_restore = None
            timer_expired_during_downtime = False
            
            if prior_expires_at:
                try:
                    expires_at_dt = datetime.strptime(prior_expires_at, "%Y-%m-%d %H:%M:%S")
                    if now >= expires_at_dt:
                        timer_expired_during_downtime = True
                    else:
                        # Reconstruct the timer with original start so countdown continues accurately
                        remaining = (expires_at_dt - now).total_seconds()
                        start_time = expires_at_dt - timedelta(seconds=prior_duration)
                        timer_to_restore = {
                            "start_time":   start_time,
                            "duration":     prior_duration,
                            "remaining":    int(remaining),
                            "expires_at":   prior_expires_at,
                        }
                except ValueError:
                    pass  # malformed timestamp — fall through to remaining-based recovery
            
            # Fallback for upgrade from older versions: no timerExpiresAt but timerRemaining is recorded
            if timer_to_restore is None and not timer_expired_during_downtime:
                try:
                    rem = int(prior_remaining)
                except (TypeError, ValueError):
                    rem = 0
                if rem > 0:
                    # Start a fresh timer with the remaining time as full duration
                    new_expires_at = now + timedelta(seconds=rem)
                    timer_to_restore = {
                        "start_time":   now,
                        "duration":     rem,
                        "remaining":    rem,
                        "expires_at":   new_expires_at.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    self.log_debug(f"Room {room_name}: legacy upgrade — restoring timer from timerRemaining ({rem}s)")
            
            if timer_expired_during_downtime:
                # Timer would have expired during plugin downtime — set occupied first
                # so vacant trigger sees the correct previous state, then go vacant.
                self.log_detail(f"Room {room_name}: timer expired during plugin downtime — setting vacant on startup")
                self.update_room_display(dev, extra=[
                    {"key": "occupied",              "value": True},
                    {"key": "autoMode",              "value": prior_auto_mode},
                    {"key": "timerRemaining",        "value": 0},
                    {"key": "timerRemainingCP",      "value": "0 mins"},
                    {"key": "timerDuration",         "value": prior_duration},
                    {"key": "timerExpiresAt",        "value": ""},
                    {"key": "holdActive",            "value": prior_hold},
                    {"key": "logicallyTrapped",     "value": prior_trapped},
                    {"key": "unoccupiedAssumption", "value": False},
                    {"key": "assumedOccupiedSince", "value": prior_assumed_since},
                    {"key": "lastTrigger",           "value": prior_last_trigger},
                    {"key": "lastChange",            "value": prior_last_change or now_str},
                    {"key": "lastSensorActivity",   "value": now_str},
                ])
                self._populate_startup_sensor_states(dev)
                self.trigger_room_vacant(dev)
                restored = True
                
            else:
                # Keep room occupied. Restore timer if there was one (and we're not trapped).
                if timer_to_restore:
                    self.log_debug(f"Room {room_name}: restoring occupied state with timer ({timer_to_restore['remaining']}s remaining)")
                elif prior_trapped:
                    self.log_debug(f"Room {room_name}: restoring occupied state (logically trapped, no timer)")
                else:
                    self.log_debug(f"Room {room_name}: restoring occupied state (no active timer)")
                
                # Rebuild in-memory timer first (if one was active and we're not trapped)
                # so the display write below shows the live countdown
                if timer_to_restore and not prior_trapped:
                    self.room_timers[dev.id] = {
                        "start_time": timer_to_restore["start_time"],
                        "duration":   timer_to_restore["duration"]
                    }
                    self.log_debug(f"Room {room_name}: in-memory timer restored, will continue countdown")
                
                self.update_room_display(dev, force_timer=True, extra=[
                    {"key": "occupied",              "value": True},
                    {"key": "autoMode",              "value": prior_auto_mode},
                    {"key": "timerDuration",         "value": prior_duration},
                    {"key": "timerExpiresAt",        "value": timer_to_restore["expires_at"] if timer_to_restore else ""},
                    {"key": "holdActive",            "value": prior_hold},
                    {"key": "logicallyTrapped",     "value": prior_trapped},
                    {"key": "unoccupiedAssumption", "value": False},
                    {"key": "assumedOccupiedSince", "value": prior_assumed_since},
                    {"key": "lastTrigger",           "value": prior_last_trigger},
                    {"key": "lastChange",            "value": prior_last_change or now_str},
                    {"key": "lastSensorActivity",   "value": now_str},
                ] + ([] if (timer_to_restore and not prior_trapped) else [{"key": "timerRemaining", "value": 0}]))
                    
                restored = True
                self._populate_startup_sensor_states(dev)
        
        if not restored:
            # Fresh initialisation — same as before. New devices default to auto mode on.
            states = [
                {"key": "occupied", "value": False},
                {"key": "autoMode", "value": True},
                {"key": "holdActive", "value": False},
                {"key": "lastTrigger", "value": "None"},
                {"key": "lastChange", "value": now_str},
                {"key": "timerRemaining", "value": 0},
                {"key": "timerDuration", "value": self.parse_timeout_value(dev.pluginProps.get("vacancyTimeout", "300"))},
                {"key": "timerExpiresAt", "value": ""},
                {"key": "logicallyTrapped", "value": False},
                {"key": "unoccupiedAssumption", "value": False},
                {"key": "assumedOccupiedSince", "value": ""},
                {"key": "lastSensorActivity", "value": now_str}
            ]
            self.update_room_display(dev, extra=states)
            self._populate_startup_sensor_states(dev)
        
        # Don't auto-create hold device - user will create manually
        
    ########################################
    def _populate_startup_sensor_states(self, dev):
        """Pre-populate sensor last-known states to honour suppress-on-startup settings."""
        suppress_triggers = dev.pluginProps.get("suppressTriggersOnStartup", True)
        suppress_presence = dev.pluginProps.get("suppressPresenceOnStartup", True)
        
        sensor_data = self.occupancy_sensors[dev.id]
        
        if suppress_triggers:
            for sensor_id in sensor_data["trigger_sensors"]:
                if sensor_id in indigo.devices:
                    sensor_dev = indigo.devices[sensor_id]
                    current_state = self.is_sensor_active(sensor_dev)
                    sensor_data["last_sensor_states"][sensor_id] = current_state
                    if current_state:
                        self.log_debug(f"Suppressing startup trigger: {sensor_dev.name} (already active)")
        
        if suppress_presence:
            for sensor_id in sensor_data["presence_sensors"]:
                if sensor_id in indigo.devices:
                    sensor_dev = indigo.devices[sensor_id]
                    current_state = self.is_sensor_active(sensor_dev)
                    sensor_data["last_sensor_states"][sensor_id] = current_state
                    if current_state:
                        self.log_debug(f"Suppressing startup presence: {sensor_dev.name} (already active)")
        
    ########################################
    def create_occupancy_hold(self, occupancy_dev):
        """Create occupancy hold device for a room"""
        device_name = f"{occupancy_dev.name} - Hold"
        existing    = None
        
        for dev in indigo.devices.iter(filter="self"):
            if dev.deviceTypeId == "occupancyHold" and dev.name == device_name:
                existing = dev
                break
                
        if not existing:
            props = {
                "occupancySensorId": str(occupancy_dev.id),
                "roomName": occupancy_dev.pluginProps.get("roomName", occupancy_dev.name)
            }
            
            new_dev = indigo.device.create(
                protocol        = indigo.kProtocol.Plugin,
                address         = f"{occupancy_dev.address}_hold",
                name            = device_name,
                deviceTypeId    = "occupancyHold",
                props           = props,
                folder          = occupancy_dev.folderId
            )
            
            # Link back to occupancy sensor
            self.occupancy_sensors[occupancy_dev.id]["hold_device_id"] = new_dev.id
            
            self.log_detail(f"Created occupancy hold device: {device_name}")
        else:
            self.occupancy_sensors[occupancy_dev.id]["hold_device_id"] = existing.id
            
    ########################################
    def start_occupancy_hold(self, dev):
        """Initialize an occupancy hold device"""
        occupancy_sensor_id = int(dev.pluginProps.get("occupancySensorId", 0))
        
        self.occupancy_holds[dev.id] = {
            "occupancy_sensor_id": occupancy_sensor_id
        }
        
        # Sync the hold device's onOffState with the linked room's holdActive
        if occupancy_sensor_id in indigo.devices:
            occupancy_dev = indigo.devices[occupancy_sensor_id]
            self._push_states(dev, [{"key": "onOffState", "value": bool(occupancy_dev.states.get("holdActive", False))}])
        else:
            self._push_states(dev, [{"key": "onOffState", "value": False}])
        
    ########################################
    def start_occupancy_control(self, dev):
        """Initialize a Room Occupancy Control device.
        
        The occupancyControl device provides direct on/off control of the linked
        room's occupied state when the room is in auto mode. Inert (and forced
        off) when the room is in manual mode.
        """
        parent_id = int(dev.pluginProps.get("parentOccupancyId", 0))
        
        self.occupancy_controls[dev.id] = {
            "parent_id": parent_id
        }
        
        # Sync onOffState to the parent's current state:
        # - If parent is in manual mode: Control must show off ("can't control a manual room").
        # - If parent is in auto mode: Control reflects the room's occupied state.
        if parent_id in indigo.devices:
            parent_dev   = indigo.devices[parent_id]
            in_auto_mode = parent_dev.states.get("autoMode", True)
            target       = bool(parent_dev.states.get("occupied", False)) if in_auto_mode else False
        else:
            target = False
        self._push_states(dev, [{"key": "onOffState", "value": target}])
        
    ########################################
    def check_occupancy_sensors(self, changed_dev):
        """Check if a device change affects any room occupancy.
        Only the rooms that actually use this device are looked at."""
        for sensor_id in list(self.sensor_rooms.get(changed_dev.id, ())):
            sensor_data = self.occupancy_sensors.get(sensor_id)
            if sensor_data is None or sensor_id not in indigo.devices:
                continue
            occupancy_dev = indigo.devices[sensor_id]
            
            # If the room is in manual mode, ignore all sensor changes entirely —
            # the room's occupied state is controlled exclusively by the linked
            # Occupancy Control device.
            if not occupancy_dev.states.get("autoMode", True):
                self.log_trace(f"Sensor change for {changed_dev.name} ignored — {occupancy_dev.name} is in manual mode")
                continue
            
            # Update last activity time ONLY when a trigger or presence sensor
            # for THIS room becomes active. This is what the unoccupied-assumption
            # logic compares against last_boundary_close to decide whether motion
            # has occurred since the door shut.
            is_motion_sensor_for_this_room = (
                changed_dev.id in sensor_data["trigger_sensors"]
                or changed_dev.id in sensor_data["presence_sensors"]
            )
            if is_motion_sensor_for_this_room and self.is_sensor_active(changed_dev):
                sensor_data["last_activity_time"] = datetime.now()
                # Queued so it goes out in the same write as any occupancy change below
                self._queue_states(occupancy_dev.id, [{"key": "lastSensorActivity", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}])
            
            # Skip if hold is active (unless force off will handle it)
            if occupancy_dev.states["holdActive"]:
                continue
            
            # Track whether this device has already been handled as a door so we
            # don't double-process it via the trigger-sensors path below.
            handled_as_door = False
            
            # Check if this is a door sensor
            if changed_dev.id in sensor_data["door_sensors"]:
                handled_as_door = True
                door_opened = self.is_sensor_active(changed_dev)
                
                if door_opened:
                    # Door opened. Clear any active assumption. Restart the
                    # vacancy timer from full (per the "open resets" rule) if
                    # the room is currently occupied.
                    if occupancy_dev.states["logicallyTrapped"]:
                        self.clear_logical_assumption(occupancy_dev)
                    if occupancy_dev.states.get("occupied", False):
                        if self.check_presence_sensors(occupancy_dev):
                            self.cancel_room_timer(occupancy_dev)
                        else:
                            self.start_room_timer(occupancy_dev)
                    
                    # Per-room option: also treat door-open as a trigger event,
                    # so opening the door makes the room occupied even with no
                    # other motion. Skips suppress lists for door — the door
                    # opening is the user's explicit signal.
                    if occupancy_dev.pluginProps.get("doorsActAsTriggers", False):
                        if not occupancy_dev.states.get("occupied", False):
                            # Door open is the trigger; never fires the assumption
                            # path even with useLogicalAssumptions on (you've just
                            # opened the door, so the room isn't sealed).
                            self.trigger_room_occupied(occupancy_dev, changed_dev.name)
                else:
                    # Door closed (this particular sensor). Only act if all doors
                    # are now closed, room is using assumptions, and room is
                    # currently occupied.
                    sensor_data["last_boundary_close"] = datetime.now()
                    
                    if (occupancy_dev.pluginProps.get("useLogicalAssumptions", False)
                            and occupancy_dev.states["occupied"]
                            and not occupancy_dev.states["logicallyTrapped"]
                            and self.are_all_doors_closed(occupancy_dev)):
                        # Restart the vacancy timer from full duration — this is
                        # the "countdown timer starts again" behaviour on door close.
                        self.start_room_timer(occupancy_dev)
                        # If presence is currently active, the timer just started
                        # but is immediately cancelled (presence sustains).
                        if self.check_presence_sensors(occupancy_dev):
                            self.cancel_room_timer(occupancy_dev)
                        
                        self.log_debug(f"All doors closed for {occupancy_dev.name}: timer restarted, watching for motion")
                        now_s = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        self.log_trace(f"[assumption] {occupancy_dev.name}: door closed at {now_s} via {changed_dev.name}; assumption armed for fresh motion")
            
            # Check if this is a window sensor
            if changed_dev.id in sensor_data["window_sensors"]:
                window_opened = self.is_sensor_active(changed_dev)
                
                # Check if windows should sustain occupancy
                if occupancy_dev.pluginProps.get("windowsSustainOccupancy", False):
                    if window_opened:
                        # Window opened - cancel timer and sustain occupancy
                        self.cancel_room_timer(occupancy_dev)
                        
                        # Mark as occupied if not already
                        if not occupancy_dev.states["occupied"]:
                            self.trigger_room_occupied(occupancy_dev, changed_dev.name)
                    else:
                        # Window closed - start timer if no other windows open or presence sensors active
                        if not self.check_windows_open(occupancy_dev) and not self.check_presence_sensors(occupancy_dev):
                            self.start_room_timer(occupancy_dev)
            
            # Check if this device is a presence sensor - CHECK FIRST (takes priority over trigger)
            if changed_dev.id in sensor_data["presence_sensors"]:
                self.log_debug(f"Presence sensor changed: {changed_dev.name}, active={self.is_sensor_active(changed_dev)}")
                
                if self.is_sensor_active(changed_dev):
                    # If logical assumptions are in play and all doors are closed,
                    # this fresh motion fires the assumption.
                    if (occupancy_dev.pluginProps.get("useLogicalAssumptions", False)
                            and not occupancy_dev.states["logicallyTrapped"]
                            and self.are_all_doors_closed(occupancy_dev)):
                        self.log_debug(f"Motion from {changed_dev.name}, doors closed — firing assumption")
                        self.activate_logical_assumption(occupancy_dev, f"{changed_dev.name} after door close")
                        continue
                    
                    # Presence sensor activated - cancel timer and sustain occupancy (no countdown)
                    self.log_debug(f"Presence sensor activated, canceling timer for {occupancy_dev.name}")
                    self.cancel_room_timer(occupancy_dev)
                    
                    # Mark as occupied if not already
                    if not occupancy_dev.states["occupied"]:
                        self.trigger_room_occupied(occupancy_dev, changed_dev.name)
                    else:
                        # Already occupied, just update display to show "Occupied" without timer
                        self.update_room_display(occupancy_dev)
                else:
                    # Presence sensor deactivated - start timer if no other presence sensors active
                    self.log_debug(f"Presence sensor deactivated, checking if timer should start for {occupancy_dev.name}")
                    if not self.check_presence_sensors(occupancy_dev) and not occupancy_dev.states["logicallyTrapped"]:
                        self.start_room_timer(occupancy_dev)
                
                # Don't process as trigger if in presence list
                continue
                            
            # Check if this device is a trigger sensor.
            # Skip if we already handled this device as a door — avoids double-fire
            # when the same device is listed in both door_sensors and trigger_sensors.
            if not handled_as_door and changed_dev.id in sensor_data["trigger_sensors"]:
                if self.is_sensor_active(changed_dev):
                    self.log_debug(f"Trigger sensor activated: {changed_dev.name} for room {occupancy_dev.name}")
                    
                    # Trigger sensors only fire occupancy when the room is currently
                    # vacant. Once the room is occupied (via any means — timer running,
                    # presence sustaining, or logical assumption active), trigger
                    # sensors reactivating is noise. This prevents action groups that
                    # touch trigger-listed devices (e.g. a pre-vacancy warning flashing
                    # lights) from re-triggering occupancy on the very room they're
                    # warning about.
                    if occupancy_dev.states.get("occupied", False):
                        self.log_debug(f"Trigger {changed_dev.name} ignored: {occupancy_dev.name} is already occupied")
                        continue
                    
                    # Check if this device is suppressed from triggering occupancy
                    if changed_dev.id in self.suppress_occupancy_triggers:
                        self.log_debug(f"Occupancy trigger suppressed for: {changed_dev.name}")
                        continue
                    
                    # If assumptions are on and all doors are closed, this fires
                    # the assumption (the room is sealed; this trigger is the
                    # "someone's still in there" confirmation).
                    if (occupancy_dev.pluginProps.get("useLogicalAssumptions", False)
                            and not occupancy_dev.states["logicallyTrapped"]
                            and self.are_all_doors_closed(occupancy_dev)):
                        self.log_debug(f"Trigger from {changed_dev.name}, doors closed — firing assumption")
                        self.activate_logical_assumption(occupancy_dev, f"{changed_dev.name} after door close")
                        continue
                    
                    # Normal trigger
                    self.trigger_room_occupied(occupancy_dev, changed_dev.name)
        
        # Write any queued updates (e.g. lastSensorActivity) that no state change picked up
        self._flush_pending()
                        
    ########################################
    def is_sensor_active(self, sensor_dev):
        """Check if a sensor is currently active"""
        # Check for garage door specific states first (open = active)
        if "doorStatus.open" in sensor_dev.states:
            return sensor_dev.states["doorStatus.open"]
        
        # Check for standard on/off state (DSC now provides this!)
        if "onOffState" in sensor_dev.states:
            return sensor_dev.states["onOffState"]
        
        # Check for onState (DSC alternative)
        elif "onState" in sensor_dev.states:
            return sensor_dev.states["onState"]
        
        # Check for occupied state (room occupancy devices)
        elif "occupied" in sensor_dev.states:
            return sensor_dev.states["occupied"]
        
        # Check for generic sensor value
        elif "sensorValue" in sensor_dev.states:
            return sensor_dev.states["sensorValue"]
        
        # Check for state.open (DSC Alarm zones - old style)
        elif "state.open" in sensor_dev.states:
            return sensor_dev.states["state.open"]
        
        # Check for DSC Alarm zone state string (fallback)
        elif "state" in sensor_dev.states:
            state_value = sensor_dev.states["state"]
            if state_value in ["open", "tripped", "openLatched"]:
                return True
            elif state_value in ["closed"]:
                return False
        
        return False
        
    ########################################
    def check_presence_sensors(self, occupancy_dev):
        """Check if any presence sensors are active"""
        sensor_data = self.occupancy_sensors.get(occupancy_dev.id)
        if not sensor_data:
            return False
            
        for sensor_id in sensor_data["presence_sensors"]:
            if sensor_id in indigo.devices:
                sensor = indigo.devices[sensor_id]
                if self.is_sensor_active(sensor):
                    return True
                    
        return False
        
    ########################################
    def are_all_doors_closed(self, occupancy_dev):
        """Check if all door sensors are closed"""
        sensor_data = self.occupancy_sensors.get(occupancy_dev.id)
        if not sensor_data:
            return False
            
        for sensor_id in sensor_data["door_sensors"]:
            if sensor_id in indigo.devices:
                sensor = indigo.devices[sensor_id]
                if self.is_sensor_active(sensor):
                    return False  # At least one door is open
                    
        return True  # All doors closed (or no door sensors)
        
    ########################################
    def check_windows_open(self, occupancy_dev):
        """Check if any windows are open"""
        sensor_data = self.occupancy_sensors.get(occupancy_dev.id)
        if not sensor_data:
            return False
            
        for sensor_id in sensor_data["window_sensors"]:
            if sensor_id in indigo.devices:
                sensor = indigo.devices[sensor_id]
                if self.is_sensor_active(sensor):
                    return True  # At least one window is open
                    
        return False  # No windows open
        
    ########################################
    def activate_logical_assumption(self, occupancy_dev, trigger_name):
        """Activate logical assumption - trapped in room"""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        was_occupied = occupancy_dev.states.get("occupied", False)
        
        sensor_data = self.occupancy_sensors.get(occupancy_dev.id)
        if sensor_data:
            sensor_data["logical_assumption_start"] = datetime.now()
        self._wake()
        
        # Cancel any running timer; its cleared values go out with the states below
        self.cancel_room_timer(occupancy_dev, refresh=False)
        
        # Update states and display in one write
        states = [
            {"key": "occupied", "value": True},
            {"key": "logicallyTrapped", "value": True},
            {"key": "assumedOccupiedSince", "value": now_str},
            {"key": "lastTrigger", "value": f"{trigger_name} (Logical)"},
            {"key": "lastChange", "value": now_str},
            {"key": "timerRemaining", "value": 0},
            {"key": "timerExpiresAt", "value": ""},
        ]
        self.update_room_display(occupancy_dev, extra=states)
        
        # Fire triggers
        self.fire_occupancy_triggers(occupancy_dev, "logical_assumption_activated")
        
        # If the room wasn't already occupied, this transition needs the same
        # downstream side effects as a normal occupancy event: fire the room's
        # on-occupied action group. (Control device sync happens inside
        # update_room_display, called above.)
        if not was_occupied:
            self.run_occupancy_action(occupancy_dev, "onOccupiedAction")
            self.fire_occupancy_triggers(occupancy_dev, "occupied")
        
        self.log_info(f"Logical assumption activated: {occupancy_dev.name} ({trigger_name})")
        
    ########################################
    def clear_logical_assumption(self, occupancy_dev):
        """Clear logical assumption - boundary opened"""
        sensor_data = self.occupancy_sensors.get(occupancy_dev.id)
        if sensor_data:
            sensor_data["logical_assumption_start"] = None
        
        # Update states
        states = [
            {"key": "logicallyTrapped", "value": False},
            {"key": "assumedOccupiedSince", "value": ""}
        ]
        self._push_states(occupancy_dev, states)
        
        # Fire triggers
        self.fire_occupancy_triggers(occupancy_dev, "logical_assumption_cleared")
        
        self.log_info(f"Logical assumption cleared: {occupancy_dev.name} (boundary opened)")
        
    ########################################
    def poll_occupancy_sensors(self):
        """Poll all configured sensors to catch state changes"""
        for sensor_id, sensor_data in list(self.occupancy_sensors.items()):
            if sensor_id not in indigo.devices:
                continue
            occupancy_dev = indigo.devices[sensor_id]
            
            # Skip if hold is active
            if occupancy_dev.states["holdActive"]:
                continue
            
            # Check all trigger sensors - only process if state CHANGED
            for trigger_id in sensor_data["trigger_sensors"]:
                if trigger_id in indigo.devices:
                    trigger_dev = indigo.devices[trigger_id]
                    
                    # Check current state
                    is_active = self.is_sensor_active(trigger_dev)
                    
                    # Get previous state
                    prev_state = sensor_data["last_sensor_states"].get(trigger_id, False)
                    
                    # Only process if state changed
                    if is_active != prev_state:
                        # Update stored state
                        sensor_data["last_sensor_states"][trigger_id] = is_active
                        
                        if is_active:
                            # Mark activity time
                            sensor_data["last_activity_time"] = datetime.now()
                            self._queue_states(occupancy_dev.id, [{"key": "lastSensorActivity", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}])
                            
                            # Trigger sensors only fire occupancy when the room
                            # is currently vacant (mirror the rule from
                            # check_occupancy_sensors).
                            if occupancy_dev.states.get("occupied", False):
                                self.log_debug(f"Polled trigger {trigger_dev.name} ignored: {occupancy_dev.name} already occupied")
                                continue
                            
                            # Check if this device is suppressed from triggering occupancy
                            if trigger_id in self.suppress_occupancy_triggers:
                                self.log_debug(f"Occupancy trigger suppressed for: {trigger_dev.name}")
                                continue
                            
                            # Trigger occupancy
                            if occupancy_dev.pluginProps.get("useLogicalAssumptions", False):
                                if self.are_all_doors_closed(occupancy_dev):
                                    self.activate_logical_assumption(occupancy_dev, trigger_dev.name)
                                else:
                                    self.trigger_room_occupied(occupancy_dev, trigger_dev.name)
                            else:
                                self.trigger_room_occupied(occupancy_dev, trigger_dev.name)
        
        self._flush_pending()
        
    ########################################
    def trigger_room_occupied(self, occupancy_dev, trigger_name, extra=None):
        """Trigger room occupied state. `extra` state updates are written in the same call."""
        was_occupied = occupancy_dev.states["occupied"]
        
        # Clear logical assumption if we have a real trigger
        if occupancy_dev.states["logicallyTrapped"]:
            self.clear_logical_assumption(occupancy_dev)
        
        states = list(extra or []) + [
            {"key": "occupied", "value": True},
            {"key": "lastTrigger", "value": trigger_name},
            {"key": "lastChange", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        ]
        
        # Decide whether to start the timer:
        # - If there's already an active timer, leave it alone: trigger sensors
        #   firing during an active countdown should not reset it.
        # - If presence sensors (or open windows, when configured) are sustaining
        #   occupancy, no timer is needed.
        # - Otherwise start a fresh timer. start_room_timer short-circuits on
        #   holdActive / logicallyTrapped and then returns False.
        # Either way the occupied states, timer states and display go out in one write.
        started = False
        if occupancy_dev.id not in self.room_timers:
            sustained = self.check_presence_sensors(occupancy_dev) or (
                occupancy_dev.pluginProps.get("windowsSustainOccupancy", False)
                and self.check_windows_open(occupancy_dev))
            if not sustained:
                started = self.start_room_timer(occupancy_dev, extra=states, fire_trigger=False)
        if not started:
            self.update_room_display(occupancy_dev, extra=states)
        
        # Fire triggers and action groups if state changed
        # (linked Occupancy Control device is synced inside update_room_display)
        if not was_occupied:
            self.fire_occupancy_triggers(occupancy_dev, "occupied")
            self.run_occupancy_action(occupancy_dev, "onOccupiedAction")
        if started:
            self.fire_occupancy_triggers(occupancy_dev, "timer_started")
            
        self._wake()
        self.log_info(f"Room occupied: {occupancy_dev.name} (trigger: {trigger_name})")
        
    ########################################
    def trigger_room_vacant(self, occupancy_dev, extra=None):
        """Trigger room vacant state. `extra` state updates are written in the same call."""
        # Don't process if already vacant
        if not occupancy_dev.states.get("occupied", False):
            if extra:
                self.update_room_display(occupancy_dev, extra=extra)
            return
        
        # Check if any windows are open
        windows_open = self.check_windows_open(occupancy_dev)
            
        # States, timer reset and display in one write
        # (linked Occupancy Control device is synced inside update_room_display)
        states = list(extra or []) + [
            {"key": "occupied", "value": False},
            {"key": "lastChange", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            {"key": "timerRemaining", "value": 0},
            {"key": "timerExpiresAt", "value": ""},
        ]
        self.update_room_display(occupancy_dev, extra=states)
        
        # Fire triggers and action groups
        self.fire_occupancy_triggers(occupancy_dev, "vacant")
        self.run_occupancy_action(occupancy_dev, "onVacantAction")
        
        # Fire window left open trigger if windows are open
        if windows_open:
            self.fire_occupancy_triggers(occupancy_dev, "window_left_open")
        
        self.log_info(f"Room vacant: {occupancy_dev.name}")
        
    ########################################
    def start_room_timer(self, occupancy_dev, extra=None, fire_trigger=True):
        """Start the vacancy countdown timer. Returns True if a timer was started.
        The timer states, any `extra` states and the display go out in one write."""
        extra_map = {u["key"]: u["value"] for u in (extra or [])}
        def st(key):
            return extra_map[key] if key in extra_map else occupancy_dev.states.get(key, False)
        
        # Don't start timer if logically trapped or hold is active
        if st("logicallyTrapped"):
            return False
        if st("holdActive"):
            return False
            
        # Drop any existing timer (its states are overwritten below)
        self.cancel_room_timer(occupancy_dev, refresh=False)
        
        # Get timeout value
        timeout = self.get_room_timeout(occupancy_dev)
        
        start_time = datetime.now()
        expires_at = start_time + timedelta(seconds=timeout)
        
        # Create new timer
        self.room_timers[occupancy_dev.id] = {
            "start_time": start_time,
            "duration": timeout
        }
        
        # Allow the pre-vacancy warning to fire for this fresh timer
        self.room_warnings_fired.discard(occupancy_dev.id)
        
        # Persist expiry for restart recovery; timerRemaining is written live (forced)
        self.update_room_display(occupancy_dev, force_timer=True, extra=list(extra or []) + [
            {"key": "timerDuration",  "value": timeout},
            {"key": "timerExpiresAt", "value": expires_at.strftime("%Y-%m-%d %H:%M:%S")},
        ])
        
        # New deadline: re-plan the run loop now
        self._wake()
        
        if fire_trigger:
            self.fire_occupancy_triggers(occupancy_dev, "timer_started")
        
        if self.log_level >= LOG_DEBUG:
            self.log_debug(f"Room timer started: {occupancy_dev.name} ({timeout}s)")
        return True
            
    ########################################
    def cancel_room_timer(self, occupancy_dev, refresh=True):
        """Cancel the vacancy countdown timer.
        refresh=False: only drop the in-memory timer; the caller writes timerRemaining=0 /
        timerExpiresAt="" itself as part of its own single state write."""
        had_timer = occupancy_dev.id in self.room_timers
        if had_timer:
            del self.room_timers[occupancy_dev.id]
            self._wake()
            if self.log_level >= LOG_DEBUG:
                self.log_debug(f"Room timer cancelled: {occupancy_dev.name}")
        # Always clear warning flag — even if the timer wasn't tracked in memory
        self.room_warnings_fired.discard(occupancy_dev.id)
        
        # Clear timer states and refresh display (one write) so stale countdown text is cleared
        if had_timer and refresh:
            self.update_room_display(occupancy_dev, extra=[
                {"key": "timerRemaining", "value": 0},
                {"key": "timerExpiresAt", "value": ""},
            ])
                
    ########################################
    def _maybe_fire_prevacancy_warning(self, occupancy_dev, remaining_seconds, timer_duration):
        """Fire the pre-vacancy warning action group if configured and threshold crossed.
        Each timer instance only fires once; flag cleared when timer starts or is cancelled."""
        # Already fired for this timer instance
        if occupancy_dev.id in self.room_warnings_fired:
            return
        
        # Parse warning configuration
        try:
            warning_seconds = int(occupancy_dev.pluginProps.get("warningSeconds", 0) or 0)
        except (ValueError, TypeError):
            return
        if warning_seconds <= 0:
            return
        
        action_id_str = occupancy_dev.pluginProps.get("warningActionId", "")
        if not action_id_str or action_id_str in ("-1", "0", ""):
            return
        try:
            action_id = int(action_id_str)
        except (ValueError, TypeError):
            return
        if action_id <= 0:
            return
        
        # Fire if we're inside the warning window.
        # If warning > duration (e.g. duration shrank since config save), fire immediately.
        threshold = max(0, timer_duration - warning_seconds)
        elapsed   = timer_duration - remaining_seconds
        if elapsed < threshold:
            return
        
        # Mark fired BEFORE executing to avoid re-fire on exception
        self.room_warnings_fired.add(occupancy_dev.id)
        
        if action_id not in indigo.actionGroups:
            self.log_error(f"Pre-vacancy warning action group (id {action_id}) for {occupancy_dev.name} no longer exists")
            return
        try:
            indigo.actionGroup.execute(action_id)
            # Optional log entry (independent of debug)
            if occupancy_dev.pluginProps.get("warningLogEnabled", False):
                self.log_info(f"Pre-vacancy warning: {occupancy_dev.name} will be vacant in {int(remaining_seconds)}s")
            else:
                self.log_debug(f"Pre-vacancy warning fired for {occupancy_dev.name} ({int(remaining_seconds)}s remaining)")
        except Exception as e:
            self.log_error(f"Failed to run pre-vacancy warning for {occupancy_dev.name}: {e}")
    
    ########################################
    def update_room_timers(self):
        """Handle room timers that are due and register the next deadline for every other one.
        
        Nothing is read from Indigo for a timer unless something on it is actually due
        (expiry, pre-vacancy warning, or the 30-second countdown write). Expiry and
        warnings are scheduled for their exact time.
        """
        expired_timers = []
        now            = datetime.now()
        now_m          = time.monotonic()
        
        # Create list copy to avoid "dictionary changed size during iteration" error
        for sensor_id, timer_data in list(self.room_timers.items()):
            expires_at = timer_data["start_time"] + timedelta(seconds=timer_data["duration"])
            if "warn_at" not in timer_data:
                timer_data["warn_at"] = self._timer_warn_at(sensor_id, timer_data)
            warn_at  = timer_data["warn_at"] if sensor_id not in self.room_warnings_fired else None
            write_at = now + timedelta(seconds=max(0.0, COUNTDOWN_WRITE_INTERVAL - (now_m - self.countdown_last_write.get(sensor_id, 0))))
            
            exp_due   = now >= expires_at
            warn_due  = warn_at is not None and now >= warn_at
            write_due = now >= write_at
            
            if not (exp_due or warn_due or write_due):
                # Nothing due — no device read, just schedule the next wake
                self._wake_at(expires_at)
                self._wake_at(warn_at)
                self._wake_at(write_at)
                continue
            
            if sensor_id not in indigo.devices:
                continue
            occupancy_dev = indigo.devices[sensor_id]
            
            # Skip if hold is active (unless force off includes holds).
            # No deadline is registered; turning the hold off wakes the loop.
            if occupancy_dev.states["holdActive"]:
                if not occupancy_dev.pluginProps.get("useForceOffTimeout", False):
                    continue
                if not occupancy_dev.pluginProps.get("forceOffIncludeHold", False):
                    continue
            
            if exp_due:
                # Timer expired — queue for vacant processing (which writes timerRemaining=0)
                expired_timers.append(sensor_id)
                continue
            
            remaining = max(0, timer_data["duration"] - (now - timer_data["start_time"]).total_seconds())
            
            if warn_due:
                self._maybe_fire_prevacancy_warning(occupancy_dev, remaining, timer_data["duration"])
                # Fired, or can't fire (bad config) — either way don't come back for it
                self.room_warnings_fired.add(sensor_id)
            if write_due:
                self.update_room_display(occupancy_dev)
            
            # Next deadlines for this timer
            self._wake_at(expires_at)
            if sensor_id not in self.room_warnings_fired:
                self._wake_at(timer_data["warn_at"])
            self._wake_at(now + timedelta(seconds=max(0.0, COUNTDOWN_WRITE_INTERVAL - (time.monotonic() - self.countdown_last_write.get(sensor_id, 0)))))
                
        # Process expired timers
        for sensor_id in expired_timers:
            occupancy_dev = indigo.devices[sensor_id]
            
            # Remove from timers dict first to prevent repeated processing
            if sensor_id in self.room_timers:
                del self.room_timers[sensor_id]
            
            # Check if any presence sensors are still active
            if not self.check_presence_sensors(occupancy_dev):
                self.fire_occupancy_triggers(occupancy_dev, "timer_expired")
                self.trigger_room_vacant(occupancy_dev)
            else:
                # Presence sensors still active, don't start a new timer.
                # Clear timer states and show "Occupied" (one write).
                self.update_room_display(occupancy_dev, extra=[
                    {"key": "timerRemaining", "value": 0},
                    {"key": "timerExpiresAt", "value": ""},
                ])
                
        # Check force off timeouts and logical assumption max durations
        self.check_force_off_timeouts()
        self.check_logical_assumption_durations()
        
    ########################################
    def _timer_warn_at(self, sensor_id, timer_data):
        """When this timer's pre-vacancy warning is due (datetime), or None if not configured.
        Read once per timer and cached in timer_data."""
        if sensor_id not in indigo.devices:
            return None
        props = indigo.devices[sensor_id].pluginProps
        try:
            warning_seconds = int(props.get("warningSeconds", 0) or 0)
        except (ValueError, TypeError):
            return None
        action_id_str = props.get("warningActionId", "")
        if warning_seconds <= 0 or not action_id_str or action_id_str in ("-1", "0", ""):
            return None
        threshold = max(0, timer_data["duration"] - warning_seconds)
        return timer_data["start_time"] + timedelta(seconds=threshold)
        
    ########################################
    def check_force_off_timeouts(self):
        """Force rooms vacant after a period of inactivity.
        Deadline-based: a room's device is only read once its deadline has passed."""
        now = datetime.now()
        for sensor_id, sensor_data in list(self.occupancy_sensors.items()):
            # Skip if force off not enabled (cached at device start)
            if not sensor_data.get("force_off_enabled"):
                continue
            
            force_off_timeout = self.parse_timeout_value(sensor_data.get("force_off_timeout_raw", "14400"))
            deadline = sensor_data["last_activity_time"] + timedelta(seconds=force_off_timeout)
            if now < deadline:
                self._wake_at(deadline)
                continue
            
            if sensor_id not in indigo.devices:
                continue
            occupancy_dev = indigo.devices[sensor_id]
                
            # Skip if room is vacant
            if not occupancy_dev.states["occupied"]:
                continue
                
            # Skip if hold is active (unless force off includes holds)
            if occupancy_dev.states["holdActive"]:
                if not occupancy_dev.pluginProps.get("forceOffIncludeHold", False):
                    continue
                    
            # Skip if logical assumption is active (unless force off includes assumptions)
            if occupancy_dev.states["logicallyTrapped"]:
                if not occupancy_dev.pluginProps.get("forceOffIncludeAssumptions", True):
                    continue
            
            time_since_activity = (now - sensor_data["last_activity_time"]).total_seconds()
            log(f"Force off timeout reached for {occupancy_dev.name} ({int(time_since_activity)}s of inactivity)", level="WARNING")
            
            # Clear logical assumption if active
            if occupancy_dev.states["logicallyTrapped"]:
                self.clear_logical_assumption(occupancy_dev)
                
            # Cancel timer (timer states are cleared by the vacant write)
            self.cancel_room_timer(occupancy_dev, refresh=False)
            
            # Force vacant
            self.trigger_room_vacant(occupancy_dev)
            
            # Fire force off trigger
            self.fire_occupancy_triggers(occupancy_dev, "force_off_activated")
                
    ########################################
    def check_logical_assumption_durations(self):
        """End logical assumptions that have exceeded their maximum duration.
        Deadline-based: only rooms with an active assumption are considered, and the
        device is only read once the deadline has passed."""
        now = datetime.now()
        for sensor_id, sensor_data in list(self.occupancy_sensors.items()):
            assumption_start = sensor_data.get("logical_assumption_start")
            if not assumption_start or not sensor_data.get("use_assumptions"):
                continue
            
            max_duration = self.parse_timeout_value(sensor_data.get("assumption_max_raw", "7200"))
            deadline     = assumption_start + timedelta(seconds=max_duration)
            if now < deadline:
                self._wake_at(deadline)
                continue
            
            if sensor_id not in indigo.devices:
                continue
            occupancy_dev = indigo.devices[sensor_id]
            
            # Not actually trapped any more — forget the start so it isn't rechecked
            if not occupancy_dev.states["logicallyTrapped"]:
                sensor_data["logical_assumption_start"] = None
                continue
            
            elapsed = (now - assumption_start).total_seconds()
            log(f"Logical assumption max duration reached for {occupancy_dev.name} ({int(elapsed)}s)", level="WARNING")
            
            # Clear logical assumption
            self.clear_logical_assumption(occupancy_dev)
            
            # Re-evaluate room state
            if not self.check_presence_sensors(occupancy_dev):
                self.start_room_timer(occupancy_dev)
                
    ########################################
    def get_room_timeout(self, occupancy_dev):
        """Get the timeout value for a room"""
        return self.parse_timeout_value(occupancy_dev.pluginProps.get("vacancyTimeout", "300"))
        
    ########################################
    def run_occupancy_action(self, occupancy_dev, action_prop):
        """Run an action group for occupancy change"""
        action_id = occupancy_dev.pluginProps.get(action_prop, "")
        if action_id and int(action_id) in indigo.actionGroups:
            indigo.actionGroup.execute(int(action_id))
            
    ########################################
    def fire_occupancy_triggers(self, occupancy_dev, trigger_type):
        """Fire occupancy triggers"""
        trigger_map = {
            "occupied": "roomBecameOccupied",
            "vacant": "roomBecameVacant",
            "timer_started": "roomTimerStarted",
            "timer_expired": "roomTimerExpired",
            "hold_activated": "roomHoldActivated",
            "hold_deactivated": "roomHoldDeactivated",
            "force_off_activated": "roomForceOffActivated",
            "logical_assumption_activated": "roomLogicalAssumptionActivated",
            "logical_assumption_cleared": "roomLogicalAssumptionCleared",
            "window_left_open": "windowLeftOpenVacant"
        }
        
        trigger_filter = trigger_map.get(trigger_type)
        if not trigger_filter:
            return
            
        for trigger in indigo.triggers.iter(filter=f"self.{trigger_filter}"):
            if int(trigger.pluginProps.get("occupancySensorId", 0)) == occupancy_dev.id:
                indigo.trigger.execute(trigger)
                
    ########################################
    # DEVICE ACTIONS
    ########################################
    
    def actionControlDevice(self, action, dev):
        """Handle device control actions"""
        if dev.deviceTypeId == "modeSwitch":
            self.handle_mode_switch_action(action, dev)
        elif dev.deviceTypeId == "occupancyHold":
            self.handle_occupancy_hold_action(action, dev)
        elif dev.deviceTypeId == "occupancyControl":
            self.handle_occupancy_control_action(action, dev)
        elif dev.deviceTypeId == "roomOccupancy":
            self.handle_room_occupancy_action(action, dev)
        elif dev.deviceTypeId == "zoneOccupancy":
            self.handle_zone_occupancy_action(action, dev)
        elif dev.deviceTypeId == "routine":
            self.handle_routine_action(action, dev)
            
    ########################################
    def handle_mode_switch_action(self, action, dev):
        """Handle mode switch device actions"""
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            # Activate this mode
            switch_data   = self.mode_switches.get(dev.id)
            if switch_data:
                controller_id  = switch_data["controller_id"]
                controller_dev = indigo.devices[controller_id]
                mode_name      = switch_data["mode_name"]
                
                self.set_controller_mode(controller_dev, mode_name)
                
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            # If this is a special mode and it's currently active, end it
            switch_data = self.mode_switches.get(dev.id)
            if switch_data and switch_data["mode_type"] == "special":
                controller_id  = switch_data["controller_id"]
                controller_dev = indigo.devices[controller_id]
                if switch_data["mode_name"] in self.active_specials.get(controller_id, {}):
                    self._end_special_mode(controller_dev, switch_data["mode_name"], reason="manual")
                else:
                    # Not active anyway — just sync state
                    self._push_states(dev, [{"key": "onOffState", "value": False}])
                    
        elif action.deviceAction == indigo.kDeviceAction.Toggle:
            if dev.onState:
                action.deviceAction = indigo.kDeviceAction.TurnOff
            else:
                action.deviceAction = indigo.kDeviceAction.TurnOn
            self.handle_mode_switch_action(action, dev)
                    
    ########################################
    def handle_occupancy_hold_action(self, action, dev):
        """Handle occupancy hold device actions"""
        hold_data = self.occupancy_holds.get(dev.id)
        if not hold_data:
            return
            
        occupancy_sensor_id = hold_data["occupancy_sensor_id"]
        if occupancy_sensor_id not in indigo.devices:
            return
            
        occupancy_dev = indigo.devices[occupancy_sensor_id]
        
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            # Reflect on/off on the hold device itself
            self._push_states(dev, [{"key": "onOffState", "value": True}])
            
            # Cancel timer; holdActive, the cleared timer states and the display
            # all go out to the room in one write
            self.cancel_room_timer(occupancy_dev, refresh=False)
            hold_states = [
                {"key": "holdActive",     "value": True},
                {"key": "timerRemaining", "value": 0},
                {"key": "timerExpiresAt", "value": ""},
            ]
            
            # Set room to occupied if not already
            if not occupancy_dev.states["occupied"]:
                self.trigger_room_occupied(occupancy_dev, "Hold Activated", extra=hold_states)
            else:
                self.update_room_display(occupancy_dev, extra=hold_states + [
                    {"key": "lastTrigger", "value": "Hold Activated"},
                ])
                
            self.fire_occupancy_triggers(occupancy_dev, "hold_activated")
            self.run_occupancy_action(occupancy_dev, "onHoldEnabledAction")
            
            self.log_info(f"Occupancy hold activated: {occupancy_dev.name}")
            
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            # Reflect on/off on the hold device itself
            self._push_states(dev, [{"key": "onOffState", "value": False}])
            
            # Deactivate hold on the linked room and re-evaluate in one write:
            # presence sensors active → stay occupied, otherwise start the timer
            hold_states = [{"key": "holdActive", "value": False}]
            started = False
            if not self.check_presence_sensors(occupancy_dev):
                started = self.start_room_timer(occupancy_dev, extra=hold_states, fire_trigger=False)
            if not started:
                self.update_room_display(occupancy_dev, extra=hold_states)
            
            self.fire_occupancy_triggers(occupancy_dev, "hold_deactivated")
            self.run_occupancy_action(occupancy_dev, "onHoldDisabledAction")
            if started:
                self.fire_occupancy_triggers(occupancy_dev, "timer_started")
                
            # Opt-in per hold device (default off, including existing devices without the prop)
            if dev.pluginProps.get("logHoldDeactivated", False):
                self.log_info(f"Occupancy hold deactivated: {occupancy_dev.name}")
            else:
                self.log_debug(f"Occupancy hold deactivated: {occupancy_dev.name}")
            
    ########################################
    def handle_room_occupancy_action(self, action, dev):
        """Handle Room Occupancy device on/off actions.
        
        The device's on/off button now controls AUTO MODE, not occupancy:
        - On  → auto mode (sensors drive everything, normal operation)
        - Off → manual mode (sensors ignored, occupancy controlled exclusively by
                 the linked Occupancy Control device)
        
        The room's occupied state is now controlled either by sensors (auto) or
        by the Occupancy Control device. Direct on/off of THIS device
        no longer sets the room occupied.
        """
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            if dev.states.get("autoMode", True):
                # Already in auto mode
                return
            self._enter_auto_mode(dev)
            
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            if not dev.states.get("autoMode", True):
                # Already in manual mode
                return
            self._enter_manual_mode(dev)
    
    ########################################
    def _enter_manual_mode(self, occupancy_dev):
        """Switch the room into manual mode.
        
        Manual mode means: room is frozen, nothing touches it. All sensors are
        ignored, the Occupancy Control device is inert, no timers run, no action
        groups fire. The room is set to vacant and the Control device to off so
        the visible state is clean ("you can't control something that is in
        manual mode" — the Control off-state reflects that).
        
        Action groups do NOT fire on this transition (going to manual is the
        user explicitly opting out of automation; they don't want side effects).
        """
        # Cancel timer and logical assumption — all sensor-driven state that's
        # no longer meaningful in manual mode.
        self.cancel_room_timer(occupancy_dev, refresh=False)
        
        # Set autoMode false AND force occupied false. The room is now frozen-vacant.
        # One write including the display ("Manual"); update_room_display also forces
        # the Occupancy Control device off — you can't control something in manual mode.
        self.update_room_display(occupancy_dev, extra=[
            {"key": "logicallyTrapped", "value": False},
            {"key": "autoMode",         "value": False},
            {"key": "occupied",         "value": False},
            {"key": "timerRemaining",   "value": 0},
            {"key": "timerExpiresAt",   "value": ""},
            {"key": "lastChange",       "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
        ])
        
        self.log_info(f"Manual mode: {occupancy_dev.name} (sensors and Control device ignored)")
    
    ########################################
    def _enter_auto_mode(self, occupancy_dev):
        """Switch the room into auto mode.
        
        Re-evaluates sensors fresh. Whatever sensors show now determines
        occupied state; action groups fire normally if state changes.
        """
        auto_states = [{"key": "autoMode", "value": True}]
        
        # Re-evaluate: presence sensors active → occupied; otherwise vacant.
        # autoMode goes out in the same write as the resulting state and display.
        # update_room_display also syncs the Occupancy Control device to the room.
        presence_active = self.check_presence_sensors(occupancy_dev)
        was_occupied    = occupancy_dev.states.get("occupied", False)
        
        if presence_active:
            if not was_occupied:
                self.trigger_room_occupied(occupancy_dev, "Auto mode re-engaged (presence active)", extra=auto_states)
            else:
                self.update_room_display(occupancy_dev, extra=auto_states)
        else:
            if was_occupied:
                self.trigger_room_vacant(occupancy_dev, extra=auto_states)
            else:
                self.update_room_display(occupancy_dev, extra=auto_states)
        
        self.log_info(f"Auto mode: {occupancy_dev.name} (sensors and Control device active)")
    
    ########################################
    def _find_linked_control_device(self, parent_id):
        """Return the occupancyControl device linked to a given room, or None."""
        for control_id, data in self.occupancy_controls.items():
            if data.get("parent_id") == parent_id:
                if control_id in indigo.devices:
                    return indigo.devices[control_id]
        return None
    
    ########################################
    def handle_occupancy_control_action(self, action, dev):
        """Handle Room Occupancy Control device on/off actions.
        
        Behaviour depends on the parent room's auto/manual mode:
        - Auto mode: acts like the old direct on/off on the room device.
          Turn On  → mark occupied, start vacancy timer (cancelled by presence),
                     fire on-occupied action group.
          Turn Off → force vacant (overriding presence if active), clear logical
                     assumption, fire on-vacant action group.
        - Manual mode: inert. Log entry, force device back to off, no other effect.
        """
        data = self.occupancy_controls.get(dev.id)
        if not data:
            return
        
        parent_id = data.get("parent_id", 0)
        if parent_id not in indigo.devices:
            return
        parent_dev = indigo.devices[parent_id]
        
        target_state = (action.deviceAction == indigo.kDeviceAction.TurnOn)
        
        # Manual mode: ignore + log + force device off.
        if not parent_dev.states.get("autoMode", True):
            self.log_info(
                f"Occupancy Control toggle ignored: {parent_dev.name} is in manual mode"
            )
            self._push_states(dev, [{"key": "onOffState", "value": False}])
            return
        
        # Auto mode: drive the room's occupied state, mirroring the old on/off semantics.
        was_occupied = parent_dev.states.get("occupied", False)
        
        # Reflect the user's intent on the Control device itself
        self._push_states(dev, [{"key": "onOffState", "value": target_state}])
        
        if target_state:
            # Turn on → mark occupied and (re)start the vacancy timer, unless presence
            # sensors / open windows are sustaining occupancy. One write to the room.
            states = [
                {"key": "occupied",    "value": True},
                {"key": "lastTrigger", "value": "Occupancy Control on"},
                {"key": "lastChange",  "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            ]
            sustained = self.check_presence_sensors(parent_dev) or (
                parent_dev.pluginProps.get("windowsSustainOccupancy", False)
                and self.check_windows_open(parent_dev))
            started = False
            if not sustained:
                started = self.start_room_timer(parent_dev, extra=states, fire_trigger=False)
            if not started:
                self.cancel_room_timer(parent_dev, refresh=False)
                self.update_room_display(parent_dev, extra=states + [
                    {"key": "timerRemaining", "value": 0},
                    {"key": "timerExpiresAt", "value": ""},
                ])
            
            if not was_occupied:
                self.fire_occupancy_triggers(parent_dev, "occupied")
                self.run_occupancy_action(parent_dev, "onOccupiedAction")
            if started:
                self.fire_occupancy_triggers(parent_dev, "timer_started")
            
            self.log_info(f"Room occupied: {parent_dev.name} (Occupancy Control on)")
        
        else:
            # Turn off → force vacant. Overrides active presence (same as old behaviour).
            if self.check_presence_sensors(parent_dev):
                self.log_info(
                    f"Forcing vacant despite active presence sensors: {parent_dev.name}"
                )
            self.cancel_room_timer(parent_dev, refresh=False)
            if parent_dev.states.get("logicallyTrapped", False):
                self.clear_logical_assumption(parent_dev)
            # trigger_room_vacant handles state update (incl. timer reset), display refresh,
            # action groups, and the Control device sync via _find_linked_control_device.
            if was_occupied:
                self.trigger_room_vacant(parent_dev)
            else:
                # Already vacant — just refresh display so Control device shows off.
                self.update_room_display(parent_dev, extra=[
                    {"key": "timerRemaining", "value": 0},
                    {"key": "timerExpiresAt", "value": ""},
                ])
            
    ########################################
    # ZONE OCCUPANCY
    ########################################
    
    def start_zone_occupancy(self, dev):
        """Initialize a zone occupancy sensor"""
        zone_name = dev.pluginProps.get("zoneName", dev.name)
        member_rooms = [int(x) for x in dev.pluginProps.get("memberRooms", [])]
        
        self.zone_sensors[dev.id] = {
            "zone_name": zone_name,
            "member_rooms": member_rooms,
            "on_behavior": dev.pluginProps.get("zoneOnBehavior", "manual_on"),
            "off_behavior": dev.pluginProps.get("zoneOffBehavior", "mirror_members"),
        }
        
        self.log_debug(f"Zone occupancy configured: {zone_name}")
        self.log_detail(f"  Member rooms: {member_rooms}")
        self.log_detail(f"  On behavior: {self.zone_sensors[dev.id]['on_behavior']}")
        self.log_detail(f"  Off behavior: {self.zone_sensors[dev.id]['off_behavior']}")
        
        # Initialize states (changed values only)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        states = [
            {"key": "occupied", "value": False},
            {"key": "onOffState", "value": False},
            {"key": "displayState", "value": "Vacant"},
            {"key": "occupiedRoomCount", "value": 0},
            {"key": "memberRoomCount", "value": len(member_rooms)},
            {"key": "occupiedRooms", "value": ""},
            {"key": "lastChange", "value": now_str},
        ]
        self._push_states(dev, states)
        
        # Evaluate initial state based on current member room states
        self.evaluate_zone_occupancy(dev)
        
    ########################################
    def update_zone_display(self, zone_dev, extra=None):
        """Update the display state for a zone occupancy device. `extra` state updates
        are written in the same call; only changed values are sent."""
        extra     = list(extra or [])
        extra_map = {u["key"]: u["value"] for u in extra}
        try:
            fresh = indigo.devices[zone_dev.id]
        except Exception:
            fresh = zone_dev
        def st(key, default):
            return extra_map[key] if key in extra_map else fresh.states.get(key, default)
        
        occupied         = st("occupied", False)
        occupied_count   = st("occupiedRoomCount", 0)
        member_count     = st("memberRoomCount", 0)
        
        if occupied:
            display = f"Occupied ({occupied_count}/{member_count})"
            image   = indigo.kStateImageSel.SensorOn
            ui_value = f"Occupied {occupied_count}/{member_count}"
        else:
            display = "Vacant"
            image   = indigo.kStateImageSel.SensorOff
            ui_value = "Vacant"
        
        self._push_states(zone_dev, extra + [
            {"key": "onOffState",   "value": bool(occupied), "uiValue": ui_value},
            {"key": "displayState", "value": display},
        ], image=image, current=fresh.states)
        
    ########################################
    def evaluate_zone_occupancy(self, zone_dev):
        """Evaluate zone occupancy based on member rooms (OR logic).
        Called whenever a member room's state changes, on startup, and after zone actions.
        """
        zone_data = self.zone_sensors.get(zone_dev.id)
        if not zone_data:
            return
            
        member_rooms = zone_data["member_rooms"]
        was_occupied = zone_dev.states.get("occupied", False)
        
        occupied_room_names = []
        valid_member_count  = 0
        
        for room_id in member_rooms:
            if room_id not in indigo.devices:
                log(f"Zone {zone_dev.name}: member room ID {room_id} no longer exists", level="WARNING")
                continue
            room_dev = indigo.devices[room_id]
            valid_member_count += 1
            if room_dev.states.get("occupied", False):
                occupied_room_names.append(room_dev.name)
        
        new_occupied  = len(occupied_room_names) > 0
        occupied_str  = ", ".join(occupied_room_names)
        
        # Update states
        states = [
            {"key": "occupied", "value": new_occupied},
            {"key": "occupiedRoomCount", "value": len(occupied_room_names)},
            {"key": "memberRoomCount", "value": valid_member_count},
            {"key": "occupiedRooms", "value": occupied_str},
        ]
        if was_occupied != new_occupied:
            states.append({"key": "lastChange", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        
        self.update_zone_display(zone_dev, extra=states)
        
        # Fire triggers and run action groups on state change
        if was_occupied != new_occupied:
            if new_occupied:
                self.log_info(f"Zone occupied: {zone_dev.name} ({occupied_str})")
                self.fire_zone_triggers(zone_dev, "occupied")
                self.run_zone_action(zone_dev, "onOccupiedAction")
            else:
                self.log_info(f"Zone vacant: {zone_dev.name}")
                self.fire_zone_triggers(zone_dev, "vacant")
                self.run_zone_action(zone_dev, "onVacantAction")
        
    ########################################
    def fire_zone_triggers(self, zone_dev, trigger_type):
        """Fire Indigo triggers for zone events"""
        trigger_map = {
            "occupied": "zoneBecameOccupied",
            "vacant":   "zoneBecameVacant",
        }
        trigger_id = trigger_map.get(trigger_type)
        if not trigger_id:
            return
            
        for trigger in indigo.triggers.iter("self"):
            if trigger.pluginTypeId == trigger_id and trigger.enabled:
                if int(trigger.pluginProps.get("zoneSensorId", 0)) == zone_dev.id:
                    indigo.trigger.execute(trigger)
                    
    ########################################
    def run_zone_action(self, zone_dev, action_prop):
        """Run an action group from zone props"""
        action_group_id = zone_dev.pluginProps.get(action_prop, "")
        if action_group_id and action_group_id != "":
            try:
                indigo.actionGroup.execute(int(action_group_id))
            except Exception as e:
                log(f"Failed to run action group for zone {zone_dev.name}: {e}", level="WARNING")
                
    ########################################
    def handle_zone_occupancy_action(self, action, dev):
        """Handle zone occupancy device on/off actions.
        Propagates the on/off to all member rooms according to configured behavior.
        """
        zone_data = self.zone_sensors.get(dev.id)
        if not zone_data:
            return
            
        member_rooms  = zone_data["member_rooms"]
        on_behavior   = zone_data["on_behavior"]
        off_behavior  = zone_data["off_behavior"]
        
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            self.log_detail(f"Zone {dev.name} turned ON (behavior: {on_behavior}); propagating to {len(member_rooms)} member room(s)")
            
            for room_id in member_rooms:
                if room_id not in indigo.devices:
                    continue
                room_dev = indigo.devices[room_id]
                
                # Mark this room as being changed by zone action (suppress feedback)
                self.zone_internal_action.add(room_id)
                try:
                    if on_behavior == "manual_on":
                        # Reuse existing room TurnOn path: fires triggers, runs action groups, starts timer
                        indigo.device.turnOn(room_id)
                    elif on_behavior == "force_occupied":
                        # Force occupied with no timer
                        was_occupied = room_dev.states.get("occupied", False)
                        states = [
                            {"key": "occupied", "value": True},
                            {"key": "lastTrigger", "value": f"Zone Force: {dev.name}"},
                            {"key": "lastChange", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                        ]
                        # Cancel any timer to keep it held; states + display in one write
                        self.cancel_room_timer(room_dev, refresh=False)
                        self.update_room_display(room_dev, extra=states + [
                            {"key": "timerRemaining", "value": 0},
                            {"key": "timerExpiresAt", "value": ""},
                        ])
                        if not was_occupied:
                            self.fire_occupancy_triggers(room_dev, "occupied")
                            self.run_occupancy_action(room_dev, "onOccupiedAction")
                        self.log_detail(f"  Room {room_dev.name}: force occupied (no timer)")
                finally:
                    self.zone_internal_action.discard(room_id)
            
            # Re-evaluate zone after propagation
            self.evaluate_zone_occupancy(dev)
            
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            self.log_detail(f"Zone {dev.name} turned OFF (behavior: {off_behavior}); propagating to {len(member_rooms)} member room(s)")
            
            for room_id in member_rooms:
                if room_id not in indigo.devices:
                    continue
                room_dev = indigo.devices[room_id]
                
                self.zone_internal_action.add(room_id)
                try:
                    presence_active = self.check_presence_sensors(room_dev)
                    
                    if off_behavior == "force_off":
                        # Override presence sensors entirely
                        if room_dev.states.get("occupied", False):
                            self.cancel_room_timer(room_dev, refresh=False)
                            if room_dev.states.get("logicallyTrapped", False):
                                self.clear_logical_assumption(room_dev)
                            self.trigger_room_vacant(room_dev)
                            self.log_detail(f"  Room {room_dev.name}: forced vacant (overriding presence)")
                        
                    elif off_behavior == "skip_with_presence":
                        # Skip presence-active rooms; turn the rest off
                        if presence_active:
                            log(f"  Room {room_dev.name}: skipped (presence sensors active)", level="WARNING")
                        else:
                            if room_dev.states.get("occupied", False):
                                self.cancel_room_timer(room_dev, refresh=False)
                                if room_dev.states.get("logicallyTrapped", False):
                                    self.clear_logical_assumption(room_dev)
                                self.trigger_room_vacant(room_dev)
                                
                    elif off_behavior == "mirror_members":
                        # Skip presence-active rooms; zone reflects whatever remains
                        if presence_active:
                            log(f"  Room {room_dev.name}: skipped (presence sensors active); zone will mirror", level="WARNING")
                        else:
                            if room_dev.states.get("occupied", False):
                                self.cancel_room_timer(room_dev, refresh=False)
                                if room_dev.states.get("logicallyTrapped", False):
                                    self.clear_logical_assumption(room_dev)
                                self.trigger_room_vacant(room_dev)
                finally:
                    self.zone_internal_action.discard(room_id)
            
            # Re-evaluate zone (truth always reflects member states)
            self.evaluate_zone_occupancy(dev)
            
    ########################################
    # PLUGIN ACTIONS
    ########################################
    
    def testSensor(self, action):
        """Test sensor action for debugging"""
        sensor_id = int(action.props.get("sensorId", 0))
        room_id   = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        if room_id not in indigo.devices:
            log("Invalid room ID", level="WARNING")
            return
            
        sensor_dev = indigo.devices[sensor_id]
        room_dev   = indigo.devices[room_id]
        
        log(f"=== Testing Sensor: {sensor_dev.name} ===")
        log(f"Device ID: {sensor_id}")
        log(f"Device Type: {sensor_dev.deviceTypeId}")
        log(f"Plugin: {sensor_dev.pluginId}")
        
        # Check if in sensor lists
        sensor_data = self.occupancy_sensors.get(room_id)
        if sensor_data:
            in_trigger  = sensor_id in sensor_data["trigger_sensors"]
            in_presence = sensor_id in sensor_data["presence_sensors"]
            in_boundary = sensor_id in sensor_data["boundary_sensors"]
            
            log(f"In trigger sensors: {in_trigger}")
            log(f"In presence sensors: {in_presence}")
            log(f"In boundary sensors: {in_boundary}")
        else:
            log("Room not found in occupancy_sensors!")
            
        # Check sensor state
        is_active = self.is_sensor_active(sensor_dev)
        log(f"Sensor is active: {is_active}")
        
        # Show all states
        log(f"All states:")
        for key, value in sensor_dev.states.items():
            log(f"  {key} = {value}")
            
        log(f"=== End Test ===")
        
    ########################################
    def setMode(self, action):
        """Set house mode action — works for both normal and special modes."""
        controller_id = self._action_controller_id(action)
        mode_name     = action.props.get("modeName", "").strip()
        
        if controller_id not in indigo.devices:
            log("Invalid controller ID", level="WARNING")
            return
            
        controller_dev  = indigo.devices[controller_id]
        controller_data = self.mode_controllers.get(controller_id)
        
        if not controller_data:
            log("Controller not initialized", level="WARNING")
            return
            
        if mode_name not in controller_data["all_modes"]:
            log(f"Invalid mode name: {mode_name}", level="WARNING")
            return
            
        self.set_controller_mode(controller_dev, mode_name)
        
    ########################################
    def setNormalMode(self, action):
        """Return to normal mode action — ends any active special and returns to current normalMode."""
        controller_id = self._action_controller_id(action)
        
        if controller_id not in indigo.devices:
            log("Invalid controller ID", level="WARNING")
            return
            
        controller_dev = indigo.devices[controller_id]
        
        if self.active_specials.get(controller_id):
            self._end_all_specials(controller_dev, reason="manual_action")
        else:
            normal_mode = controller_dev.states.get("normalMode", "")
            if normal_mode:
                self._set_active_mode(controller_dev, normal_mode, is_normal=True, fire_actions=True)
            
    ########################################
    def setSpecialMode(self, action):
        """Activate a special mode, with optional duration override (only used if mode's auto-end is 'timed')."""
        controller_id = self._action_controller_id(action)
        mode_name     = action.props.get("modeName", "").strip()
        duration_str  = action.props.get("durationOverrideMinutes", "").strip()
        
        if controller_id not in indigo.devices:
            log("Invalid controller ID", level="WARNING")
            return
        controller_dev = indigo.devices[controller_id]
        controller_data = self.mode_controllers.get(controller_id)
        if not controller_data:
            log("Controller not initialized", level="WARNING")
            return
        if mode_name not in controller_data["special_modes"]:
            log(f"{mode_name} is not a special mode on {controller_dev.name}", level="WARNING")
            return
            
        duration_override = None
        if duration_str:
            try:
                duration_override = int(duration_str)
            except:
                log(f"Invalid duration override '{duration_str}' — using mode default", level="WARNING")
                
        self.activate_special_mode(controller_dev, mode_name, duration_override_minutes=duration_override)
        
    ########################################
    def endSpecialMode(self, action):
        """End the currently-active special mode (if any) and return to normal."""
        controller_id = self._action_controller_id(action)
        
        if controller_id not in indigo.devices:
            log("Invalid controller ID", level="WARNING")
            return
        controller_dev = indigo.devices[controller_id]
        mode_name = (action.props.get("modeName", "") or "").strip() or None
        
        if mode_name and mode_name not in self.active_specials.get(controller_id, {}):
            log(f"{mode_name} isn't active on {controller_dev.name}")
        elif self.active_specials.get(controller_id):
            self._end_special_mode(controller_dev, mode_name, reason="manual_action")
        else:
            log(f"No special mode currently active on {controller_dev.name}")
            
    ########################################
    def setRoomOccupied(self, action):
        """Set room occupied action"""
        sensor_id = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        occupancy_dev = indigo.devices[sensor_id]
        self.trigger_room_occupied(occupancy_dev, "Manual Action")
        
    ########################################
    def setRoomVacant(self, action):
        """Set room vacant action — forces vacant even if presence sensors are active."""
        sensor_id = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        occupancy_dev = indigo.devices[sensor_id]
        
        if self.check_presence_sensors(occupancy_dev):
            log(f"Forcing vacant despite active presence sensors: {occupancy_dev.name}")
        
        # Cancel any running timer (timer states are cleared by the vacant write)
        self.cancel_room_timer(occupancy_dev, refresh=False)
        # Clear logical assumption if active
        if occupancy_dev.states.get("logicallyTrapped", False):
            self.clear_logical_assumption(occupancy_dev)
        self.trigger_room_vacant(occupancy_dev)
        
    ########################################
    def enableOccupancyHold(self, action):
        """Enable occupancy hold action"""
        sensor_id = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        sensor_data = self.occupancy_sensors.get(sensor_id)
        if not sensor_data:
            return
            
        hold_device_id = sensor_data.get("hold_device_id")
        if hold_device_id and hold_device_id in indigo.devices:
            hold_dev = indigo.devices[hold_device_id]
            indigo.device.turnOn(hold_dev)
            
    ########################################
    def disableOccupancyHold(self, action):
        """Disable occupancy hold action"""
        sensor_id = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        sensor_data = self.occupancy_sensors.get(sensor_id)
        if not sensor_data:
            return
            
        hold_device_id = sensor_data.get("hold_device_id")
        if hold_device_id and hold_device_id in indigo.devices:
            hold_dev = indigo.devices[hold_device_id]
            indigo.device.turnOff(hold_dev)
            
    ########################################
    def resetRoomTimer(self, action):
        """Reset room timer action"""
        sensor_id = int(action.props.get("occupancySensorId", 0))
        
        if sensor_id not in indigo.devices:
            log("Invalid sensor ID", level="WARNING")
            return
            
        occupancy_dev = indigo.devices[sensor_id]
        
        if occupancy_dev.states["occupied"]:
            self.start_room_timer(occupancy_dev)
            log(f"Room timer reset: {occupancy_dev.name}")
            
    ########################################
    # UI METHODS
    ########################################
    
    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        """Validate device configuration before save."""
        errors = indigo.Dict()
        
        if typeId == "roomOccupancy":
            # Parse warning seconds — must be a plain non-negative integer
            warning_raw = (valuesDict.get("warningSeconds", "0") or "0").strip()
            try:
                warning_seconds = int(warning_raw)
            except ValueError:
                errors["warningSeconds"] = "Must be a whole number of seconds (0 to disable)."
                return (False, valuesDict, errors)
            if warning_seconds < 0:
                errors["warningSeconds"] = "Must be 0 or greater (0 disables the warning)."
                return (False, valuesDict, errors)
            
            # If warning is enabled, the action group must be set too
            action_id_str = (valuesDict.get("warningActionId", "") or "").strip()
            warning_enabled = warning_seconds > 0
            action_set      = action_id_str not in ("", "-1", "0")
            
            if warning_enabled and not action_set:
                errors["warningActionId"] = "Select an action group, or set warning seconds to 0 to disable."
                return (False, valuesDict, errors)
            
            # Validate that warning < timeout. Timeout may be a literal or variable reference.
            if warning_enabled:
                timeout = self.parse_timeout_value(valuesDict.get("vacancyTimeout", "300"))
                if warning_seconds >= timeout:
                    errors["warningSeconds"] = (
                        f"Must be less than the vacancy timeout ({timeout}s). "
                        f"Got {warning_seconds}s."
                    )
                    return (False, valuesDict, errors)
            

        
        if typeId == "routine":
            if valuesDict.get("useTimeWindow", False):
                for field in ("windowStart", "windowEnd"):
                    if self._parse_schedule_time(valuesDict.get(field, "") or "") is None:
                        errors[field] = "Use HH:MM, e.g. 21:00."
                        return (False, valuesDict, errors)
            if valuesDict.get("modeControllerId", "") and not (valuesDict.get("modeName", "") or "").strip():
                errors["modeName"] = "Enter the special mode to switch on, or set the controller to none."
                return (False, valuesDict, errors)
                
        if typeId == "routineStep":
            if not valuesDict.get("routineId"):
                errors["routineId"] = "Pick the routine this step belongs to."
                return (False, valuesDict, errors)
            try:
                int(valuesDict.get("order", "10") or 10)
            except ValueError:
                errors["order"] = "Must be a whole number."
                return (False, valuesDict, errors)
            if valuesDict.get("useScript", False):
                p = os.path.expanduser((valuesDict.get("scriptPath", "") or "").strip())
                if not p or not os.path.isfile(p):
                    errors["scriptPath"] = "File not found. Use the full path to a .py file."
                    return (False, valuesDict, errors)
            kind = valuesDict.get("actionType", "none")
            if kind == "actionGroup" and not valuesDict.get("actionGroupId"):
                errors["actionGroupId"] = "Pick an action group."
                return (False, valuesDict, errors)
            if kind in ("turnOn", "turnOff", "toggle", "setLevel") and not valuesDict.get("actionDeviceId"):
                errors["actionDeviceId"] = "Pick a device."
                return (False, valuesDict, errors)
            for n in (1, 2, 3):
                ctype = valuesDict.get(f"cond{n}Type", "none")
                if ctype == "devices" and not valuesDict.get(f"cond{n}Devices"):
                    errors[f"cond{n}Devices"] = "Pick at least one device."
                    return (False, valuesDict, errors)
                if ctype == "state" and not valuesDict.get(f"cond{n}State"):
                    errors[f"cond{n}State"] = "Pick a device and one of its states."
                    return (False, valuesDict, errors)
                    
        if typeId == "homeModeController" and valuesDict.get("useLightLevel", False):
            if valuesDict.get("lightSourceType", "numericDevice") != "darkFlags":
                try:
                    lo, hi = float(valuesDict.get("darkBelow", "")), float(valuesDict.get("brightAbove", ""))
                except ValueError:
                    errors["darkBelow"] = "Enter numbers for both thresholds."
                    return (False, valuesDict, errors)
                if lo >= hi:
                    errors["brightAbove"] = "Bright must be above Dark."
                    return (False, valuesDict, errors)
            elif not valuesDict.get("darkFlagDevices"):
                errors["darkFlagDevices"] = "Pick at least one device."
                return (False, valuesDict, errors)
                
        if typeId == "modeSwitch" and valuesDict.get("modeType") == "special":
            for field in ("priority", "activateDelay", "deactivateDelay"):
                try:
                    int(valuesDict.get(field, "0") or 0)
                except ValueError:
                    errors[field] = "Must be a whole number."
                    return (False, valuesDict, errors)
            for n in (1, 2, 3):
                ctype = valuesDict.get(f"cond{n}Type", "none")
                if ctype == "devices" and not valuesDict.get(f"cond{n}Devices"):
                    errors[f"cond{n}Devices"] = "Pick at least one device."
                    return (False, valuesDict, errors)
                if ctype == "state" and not valuesDict.get(f"cond{n}State"):
                    errors[f"cond{n}State"] = "Pick a device and one of its states."
                    return (False, valuesDict, errors)
                if ctype == "variable" and valuesDict.get(f"cond{n}Variable", "") in ("", "-1"):
                    errors[f"cond{n}Variable"] = "Pick a variable."
                    return (False, valuesDict, errors)
        
        return (True, valuesDict)
    
    ########################################
    def _action_controller_id(self, action):
        """Controller for an action: the action's device, falling back to the hidden controllerId field."""
        dev_id = getattr(action, "deviceId", 0) or 0
        if dev_id in indigo.devices and indigo.devices[dev_id].deviceTypeId == "homeModeController":
            return dev_id
        try:
            return int(action.props.get("controllerId", 0) or 0)
        except (TypeError, ValueError):
            return 0
            
    def menuChanged(self, valuesDict, typeId=None, devId=None):
        """Lets dependent menus (such as state lists) refresh when a device is picked."""
        return valuesDict
        
    def getStateList(self, filter="", valuesDict=None, typeId="", targetId=0):
        """States of the device chosen in the field named by `filter`."""
        try:
            dev = indigo.devices[int((valuesDict or {}).get(filter, 0) or 0)]
        except Exception:
            return [("", "Choose a device first")]
        return [(k, f"{k}  ({str(v)[:30]})") for k, v in sorted(dev.states.items()) if not k.endswith(".ui")]
        
    def getControllerDevices(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Get list of home mode controller devices"""
        return [(str(dev.id), dev.name) for dev in indigo.devices.iter(filter="self.homeModeController")]
        
    ########################################
    def getOccupancySensors(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Get list of room occupancy sensor devices"""
        return [(str(dev.id), dev.name) for dev in indigo.devices.iter(filter="self.roomOccupancy")]

    ########################################
    def getZoneSensors(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Get list of zone occupancy sensor devices"""
        return [(str(dev.id), dev.name) for dev in indigo.devices.iter(filter="self.zoneOccupancy")]

    ########################################
    # MENU METHODS

    ########################################
    # MENU METHODS
    ########################################
    
    def getAllDevices(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Return list of all plugin devices for menu"""
        device_list = []
        for dev in indigo.devices.iter("self"):
            device_list.append((dev.id, dev.name))
        return device_list
        
    ########################################
    def showDeviceDetails(self, valuesDict, typeId):
        """Show detailed information about a device"""
        device_id = int(valuesDict.get("deviceToShow", 0))
        
        if device_id not in indigo.devices:
            log("Invalid device selected", level="ERROR")
            return
            
        dev = indigo.devices[device_id]
        
        log("=" * 80)
        log(f"DEVICE DETAILS: {dev.name}")
        log("=" * 80)
        
        # Basic info
        log(f"Device Type: {dev.deviceTypeId}")
        log(f"Device ID: {dev.id}")
        log(f"Address: {dev.address}")
        log("")
        
        # Show type-specific details
        if dev.deviceTypeId == "homeModeController":
            self.show_mode_controller_details(dev)
        elif dev.deviceTypeId == "modeSwitch":
            self.show_mode_switch_details(dev)
        elif dev.deviceTypeId == "roomOccupancy":
            self.show_room_occupancy_details(dev)
        elif dev.deviceTypeId == "occupancyHold":
            self.show_occupancy_hold_details(dev)
        
        log("=" * 80)
        
    ########################################
    def show_room_occupancy_details(self, dev):
        """Show detailed information about a room occupancy device"""
        sensor_data = self.occupancy_sensors.get(dev.id)
        
        # Current State
        log("CURRENT STATE:")
        occupied = dev.states.get('occupied', False)
        display = dev.states.get('displayState', 'Unknown')
        last_trigger = dev.states.get('lastTrigger', 'None')
        last_change = dev.states.get('lastChange', 'Never')
        hold_active = dev.states.get('holdActive', False)
        log_trapped = dev.states.get('logicallyTrapped', False)
        
        log(f"  Occupied: {occupied}")
        log(f"  Display: {display}")
        log(f"  Last Trigger: {last_trigger}")
        log(f"  Last Change: {last_change}")
        log(f"  Hold Active: {hold_active}")
        log(f"  Logically Trapped: {log_trapped}")
        log("")
        
        # Timer Info
        if dev.id in self.room_timers:
            timer_info = self.room_timers[dev.id]
            elapsed = (datetime.now() - timer_info['start_time']).total_seconds()
            remaining = timer_info['duration'] - elapsed
            log("TIMER:")
            log("  Running: Yes")
            log(f"  Duration: {timer_info['duration']}s")
            log(f"  Elapsed: {int(elapsed)}s")
            log(f"  Remaining: {int(remaining)}s")
        else:
            log("TIMER:")
            log("  Running: No")
        log("")
        
        # Configuration
        log("CONFIGURATION:")
        room_name = dev.pluginProps.get('roomName', dev.name)
        timeout = dev.pluginProps.get('vacancyTimeout', 'Not set')
        occ_assumptions = dev.pluginProps.get('useLogicalAssumptions', False)
        windows_sustain = dev.pluginProps.get('windowsSustainOccupancy', False)
        force_off = dev.pluginProps.get('enableForceOff', False)
        
        log(f"  Room Name: {room_name}")
        log(f"  Vacancy Timeout: {timeout}")
        log(f"  Logical Assumptions: {occ_assumptions}")
        if occ_assumptions:
            log(f"    Max assumption duration: {dev.pluginProps.get('logicalAssumptionMaxDuration', '7200')}s")
        log(f"  Windows Sustain: {windows_sustain}")
        log(f"  Force Off Enabled: {force_off}")
        log("")
        
        if sensor_data:
            # Trigger Sensors
            log("TRIGGER SENSORS:")
            if sensor_data['trigger_sensors']:
                for sensor_id in sensor_data['trigger_sensors']:
                    if sensor_id in indigo.devices:
                        sensor = indigo.devices[sensor_id]
                        active = self.is_sensor_active(sensor)
                        status = "ACTIVE" if active else "inactive"
                        log(f"  [{sensor_id}] {sensor.name}: {status}")
            else:
                log("  None configured")
            log("")
            
            # Presence Sensors
            log("PRESENCE SENSORS:")
            if sensor_data['presence_sensors']:
                for sensor_id in sensor_data['presence_sensors']:
                    if sensor_id in indigo.devices:
                        sensor = indigo.devices[sensor_id]
                        active = self.is_sensor_active(sensor)
                        status = "ACTIVE" if active else "inactive"
                        log(f"  [{sensor_id}] {sensor.name}: {status}")
            else:
                log("  None configured")
            log("")
            
            # Door Sensors
            log("DOOR SENSORS:")
            if sensor_data['door_sensors']:
                for sensor_id in sensor_data['door_sensors']:
                    if sensor_id in indigo.devices:
                        sensor = indigo.devices[sensor_id]
                        active = self.is_sensor_active(sensor)
                        status = "OPEN" if active else "closed"
                        log(f"  [{sensor_id}] {sensor.name}: {status}")
            else:
                log("  None configured")
            log("")
            
            # Window Sensors
            log("WINDOW SENSORS:")
            if sensor_data['window_sensors']:
                for sensor_id in sensor_data['window_sensors']:
                    if sensor_id in indigo.devices:
                        sensor = indigo.devices[sensor_id]
                        active = self.is_sensor_active(sensor)
                        status = "OPEN" if active else "closed"
                        log(f"  [{sensor_id}] {sensor.name}: {status}")
            else:
                log("  None configured")
            log("")
            
            # Activity Info
            log("ACTIVITY:")
            last_activity = dev.states.get('lastSensorActivity', 'Never')
            log(f"  Last Sensor Activity: {last_activity}")
            if sensor_data.get('last_boundary_close'):
                bc_time = sensor_data['last_boundary_close'].strftime("%Y-%m-%d %H:%M:%S")
                log(f"  Last Boundary Close: {bc_time}")
        
    ########################################
    def show_mode_controller_details(self, dev):
        """Show details for mode controller"""
        log("MODE CONTROLLER:")
        current_mode = dev.states.get('currentMode', 'Unknown')
        normal_mode = dev.states.get('normalMode', 'Unknown')
        mode_type = dev.states.get('modeType', 'Unknown')
        log(f"  Current Mode: {current_mode}")
        log(f"  Normal Mode: {normal_mode}")
        log(f"  Mode Type: {mode_type}")
        active = self.active_specials.get(dev.id, {})
        for m, i in sorted(active.items(), key=lambda kv: -kv[1].get("priority", 50)):
            ends = i["ends_at"].strftime("%H:%M") if i.get("ends_at") else "-"
            log(f"  Special: {m} (priority {i.get('priority', 50)}, {'automatic' if i.get('auto') else 'manual'}, ends {ends})")
        if dev.pluginProps.get("useLightLevel", False):
            log(f"  Light Level: {dev.states.get('lightLevel', '') or 'unknown'} (reading {dev.states.get('lightValue', '')})")
        
    ########################################
    def show_mode_switch_details(self, dev):
        """Show details for mode switch"""
        log("MODE SWITCH:")
        mode_name = dev.pluginProps.get('modeName', 'Unknown')
        log(f"  Mode Name: {mode_name}")
        log(f"  Active: {dev.onState}")
        
    ########################################
    def show_occupancy_hold_details(self, dev):
        """Show details for occupancy hold"""
        log("OCCUPANCY HOLD:")
        room_name = dev.pluginProps.get('roomName', 'Unknown')
        occupied = dev.states.get('occupied', False)
        log(f"  Linked Room: {room_name}")
        log(f"  Active: {occupied}")
    
    ########################################
    def suppressOccupancyTrigger(self, action):
        """Suppress a device from triggering occupancy"""
        device_id = int(action.props.get("deviceToSuppress", 0))
        
        if device_id not in indigo.devices:
            log("Invalid device ID", level="ERROR")
            return
            
        self.suppress_occupancy_triggers[device_id] = True
        device_name = indigo.devices[device_id].name
        self.log_detail(f"Occupancy trigger suppressed for: {device_name}")
        
    ########################################
    def enableOccupancyTrigger(self, action):
        """Enable a device to trigger occupancy (remove suppression)"""
        device_id = int(action.props.get("deviceToEnable", 0))
        
        if device_id in self.suppress_occupancy_triggers:
            del self.suppress_occupancy_triggers[device_id]
            if device_id in indigo.devices:
                device_name = indigo.devices[device_id].name
                self.log_detail(f"Occupancy trigger enabled for: {device_name}")
