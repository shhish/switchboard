---
name: switchboard-routines
description: "Draft home automations, activate low-risk routines with owner-granted permission, and request a Server app tap for routines that need owner approval."
---

Switchboard checks each YAML routine and gives the pending version a hash.
Use that hash to activate it or request approval. A proposal leaves the version pending.

## Workflow

1. Find devices with `home_list`. Refer to them as `Room/Name`, by id, or by
   `{room: Hall, type: motion}` (all motion sensors in the Hall).
2. Write the YAML. Call `routines_plan {yaml}` to see resolved devices, the next
   scheduled time, current variable values, whether conditions pass, and the calls it would make.
   Include `model_hash` to preview against a pending house model alongside the active one.
3. Call `routines_propose {yaml}` and review its `risk`, `scopes` and `warnings`.
   When risk is low, call `routines_activate {routine, hash}` if the owner has
   granted `routines:activate` through a Slate permission ask. The owner gets a
   digest entry when a self-activation succeeds. For owner-level risk, the
   proposal files a one-tap approval on Slate and returns the ask ID under
   `request_approval`. Use `routines_request_approval {routine, hash, card?}` to
   request a tap manually or retry on an open card when automatic filing fails.
4. After activation, check behaviour with `routines_list` (last run, last skip
   reason) and `routines_runs {run_id}` (each journaled step).
5. Turn it off with `routines_disable {routine, reason}` and back on with
   `routines_enable {routine, hash}`. Use the disabled version's hash.
   Re-enable checks the current targets and the author's scopes. It requires
   `routines:activate`. Higher-risk versions and versions disabled by the circuit
   breaker require one owner tap. The breaker restriction follows the version
   hash through re-proposal. Approval checks the same device, characteristic
   and scene IDs that the ask captured.

## Language

Routines have a dotted lowercase name, `triggers`, `steps`, and optional
`conditions`, `until`, `cooldown`, `mode`, `max_runs`, `max_runtime` and
`on_error`. Modes are `single`
(default), `restart`, `queued` and `parallel`. An `until` condition stops a running run.

**Triggers** (each may have an `id:` for `trigger:` conditions):
- `device: {device, to, from, above, below}`: a change. `above`/`below` fire on crossing.
- `held: {device, is|above|below, for: 15m}`: true continuously for the duration; fires once per hold. Unknown time (unreachable) never counts.
- `reachability: {device, reachable: false, for: 10m}`
- `time: "07:00"` or `time: {at: "07:00", days: weekdays}` (local time, DST-safe)
- `every: 30m`
- `sun: {event: sunset, offset: -30m, days: weekends}` (sunrise, sunset, dawn, dusk)
- `manual`: runnable with `routines_run` (conditions are skipped then).
- `event: {name: service.down, service: homerelay}`: Switchboard's monitor confirmed an
  outage (or `service.recovered`). Silenced outages don't fire.
- `event: {name: returned}` fires while Home Presence is off when the engine
  sees a qualifying manual action, an outside unlock of the configured door, or
  Phone on Wi-Fi turn on. It also fires during departure grace while
  `person_home` still reads `home`.
- `variable: {name: house_mode, from: Home, to: Away}`: a value change. Both filters are optional.
  Transitions involving `unknown` appear in the journal and history. For a room, an outage is a
  gap: the change is compared with what the room was before it, so walking in afterwards still
  runs the routine. To trigger on the outage itself, set `to: unknown` or `from: unknown`.
- `event: {name: leaving}`: a named event from the active house model.

**Conditions** (`all`, `any`, `not` to combine): `device` with `is`/`above`/`below` (and `for`);
`reachable`; `time: {after: "22:00", before: "06:00", days}` (wraps midnight);
`sun: day|night` or `sun: {elevation_below: 5}`;
`history: {device, window: 10m, on: {above: 0}}` (also `mean`, `min`, `max`, `changes`);
`weather: {temp_f: {below: 32}, conditions: rain, alert: true}` (also `temp_c`,
`humidity_percent`, `wind_mph`, `cloud_cover_percent`; stale NWS data is unknown);
`variable: {name: house_mode, in: [Home, Sleep]}` (also `is`, or `above`/`below` for settings);
`calendar: busy|free` (inside a timed event now);
`trigger: <id>`. A device that's unreachable or never seen is **unknown**, which
fails `all` and is reported as the skip reason. A selector naming several
devices needs all of them; add `match: any` to need any.

**Steps:** `home.set {device, on, <value>: …}` (value names as HomeRelay shows,
e.g. `brightness`, `targetTemperature`); `home.set_secure {device, target: closed|locked|…}`
(asks the owner every run); `scene.run: {scene: evening, toggle: true}` for a house
model scene; `home.scene: Movie` for a HomeRelay scene; `state.set: {state: Guest mode, on: true}`; `call: {tool, args}` (any
Switchboard tool the routine's scopes allow; management and approval tools are excluded);
`variable.set: {name: guests, value: true, until: 2h}`; `variable.reset: guests`;
`event.fire: bedtime`;
`notify: {title, message, tier: urgent|normal|digest, key?, cooldown?}`;
`wait: 5m`; `wait_until: {condition, for, timeout, on_timeout: continue|stop}`;
`if: <condition>` with `then:` and `else:`; `repeat: 3` with `steps:`; `stop`.

- Use `toggle: true` in `home.set` without an explicit `on`. If any selected
  device is on, all selected devices turn off. If all are off, they all turn on.
  Relative values such as `brightness: {by: -20}` also work for
  `colorTemperature`, `targetTemperature` and `rotationSpeed`. They clamp per
  device using HomeRelay bounds and step sizes. The engine needs a reading from
  each selected device and lists unknown readings together. It saves the
  absolute targets before writing and resumes from those targets after restart.
- Scope a house model scene with
  `scene.run: {scene: evening, rooms: [Living Room, Kitchen], only_on: true, toggle: false}`.
  `rooms` takes a non-empty list of names defined by the scene or its variants.
  With `only_on: true`, the step applies the scene's actions only to devices
  currently on, including any action that turns one off. The default is false.
  The plan shows eligible devices. When those devices match, toggle restores
  their values from the latest snapshot that includes any of them.
  `home_scene_run` accepts the same options.
- Use `choose:` for an ordered list of `{when, steps}` branches and an optional
  sibling `otherwise:`. The first match runs. The journal records the chosen
  branch and any unknown conditions it evaluated.
- `wait_until: {time: "07:00", days: weekdays}` and
  `wait_until: {sun: sunrise, offset: -15m}` save the next local occurrence across
  restarts. Both accept `days`. Omit `timeout` for clock and sun targets.
- `repeat: {while: <condition>, max: 10}` with `steps:` checks the condition
  before each pass. Use `until` to stop on a match, including before the first
  pass. The default cap is 100 passes
  and the maximum is 1000. `break` exits the innermost repeat.
- Set `continue_on_error: true` alongside a step to journal its failure and
  continue. Use `on_error: {notify: true, timeout: 2m, steps: [...]}` to include
  step details in the digest and run cleanup. Cleanup has a separate deadline
  of 2 minutes by default and at most 15 minutes. A newer run skips or stops
  older cleanup, and the journal records why. Cleanup stops on its first
  unhandled failure. `max_runtime: 2h` counts elapsed time including waits across restarts. When it
  expires, the run is stopped with `max_runtime` and cleanup runs. The limit is
  optional and accepts a duration setting up to seven days.
- `notify` defaults to `normal`. Urgent notices use high ntfy priority, normal
  notices wait during quiet hours, and digest items wait for the daily push.
  Routine failures and self-activations use the digest. A configured front
  door lock that is unlocked after departure or at Night sends an urgent
  notice. Lights left on while away go to the digest. Use a key and cooldown
  to group suppressions in the digest.

**States** are HomeRelay's virtual switches and sensors (`home_states`; create
one with `home_state_create`). In triggers and conditions they're devices in a
room called States: `device: States/Guest mode`, `is: on`. A State named
**Routines paused** that's on pauses routine runs and steps. House variables
keep updating.

**Values by word:** `contact` closed/open, `doorState` open/closed/opening/closing/stopped,
`lockState` unlocked/locked/jammed, `motion`/`occupancy`/`leakDetected`/`smoke`
detected/clear, `on`/`active` on/off, `buttonEvent` single/double/long.

**Templates** in `notify` and `call` args: `{{ trigger.accessory }}`,
`{{ trigger.value }}`, `{{ trigger.duration }}` (held), `{{ routine.name }}`, `{{ run.id }}`,
and `{{ var.house_mode }}`. Use `{var: kitchen_off_delay}` for a duration in `wait`,
`wait_until.for`, `wait_until.timeout`, `max_runtime` or either `cooldown`, or a number/percent setting
in `home.set` values. The engine resolves these at runtime. Use literal names
in `home_variable_history` calls to register a model dependency. Template-based
history names are checked at runtime only.

## House model

Plan with `home_model_plan {yaml}`, propose with `home_model_propose {yaml}`, and
review with `home_model_get`. Activate with `routines_activate {routine: house.model, hash}`
or request an owner tap. Active routines must still resolve their variables and
events after a model change. Activate the model before a routine that depends on it.

- **Period** picks the latest boundary by local time and weekday. `start` takes
  `at`, `sun` (with an optional signed `offset`), `dark: {below, cloudy_below}`
  or `light: {above, cloudy_above}`. `earliest` and `latest` take a clock string
  or a sun rule. Predictions use current cloud cover or the midpoint when unavailable.
- **Choice** selects a named value. **Switch** holds true/false. Both can
  expire back to their default after a duration, at a clock time or at a zoned ISO time.
- **Setting** holds a `duration`, `number` or `percent` with optional limits.
  **Occupancy** combines motion and presence sensors with a clear hold. It is
  `occupied`, `empty` or `unknown`. Unknown is indeterminate in conditions.
  Sensors count after their first report. A sensor that was unreachable needs a
  fresh report before it counts again.
  Rooms keep their last value while HomeRelay reconnects. With a reconciled
  snapshot, a clear occupied room starts a fresh hold and an empty room waits for
  detection. A previously known room becomes unknown after all its sensors have
  been confirmed unreachable for more than two minutes on the reconciled connection.
- `home_variables` shows current values, period times and occupancy evidence.
  `home_variable_history` reads changes. Use `home_variable_set` to set a value,
  `home_variable_reset` to restore the default or schedule, and `home_event_fire`
  for momentary events. Period overrides last until the next boundary by
  default, or until a supplied duration or clock time.

### Notifications and vacation replay

Set `notifications: {quiet: {from: "23:00", to: "07:00"}, digest_at: "20:00"}` to
change the default local hours. Use `home_notifications` for the last 30 days
of notices and `home_digest_preview` for the next digest.

```yaml
vacation_replay:
  when: {variable: house_mode, is: Vacation}
  rooms: [Living Room, Kitchen]
  jitter: 15m
  require_away: true
```

Replay looks for a source day when someone was home for more than half of
18:00–00:00 and Vacation, guests and maintenance were inactive. It tries the same
weekday one, two and three weeks back, then the most recent matching day type
within 28 days. The model author needs `home:control`.
Replay shifts whole on/off sessions of light services, preserving order and
duration. The journal records sessions that cannot fit within the jitter
window. An explicit `lights: [Kitchen/Main light]` list overrides `rooms`.
`require_away` defaults to true. Arrival, unknown presence, the **Routines paused**
State or a mode change ends replay immediately. Final offs are scheduled
30 minutes after the last event or at 01:00 local time, whichever comes first.
An overdue final off still runs for a light replay owns while replay is
eligible. Actions from both dates run in time order around midnight. After a
gap longer than two minutes, replay skips missed simulation writes. If it
cannot verify a light's intervening HomeRelay history, it drops ownership.

Use `home_replay_preview {date?}` to check the source day and timing.
`home_journal {kinds: [replay]}` shows starts, stops and action outcomes.

### Dog walks and window advice

Walk inference can use the single `door_lock` source in `person_home` and the
single motion sensor in `foyer_occupied`. Use explicit selectors to override
either on another layout. Window advice starts disabled. Enable it with
`advisors: {window: {enabled: true}}`. It reads thermostats and Ecobee-named
temperature sensors by default. Use `sensors` to choose specific indoor devices.

```yaml
variables:
  dog_walk_gap: {label: Dog walk gap, type: setting, unit: duration, value: 6h}
  sitter_deadline: {label: Sitter deadline, type: setting, unit: duration, value: 12h}
advisors:
  dog_walk: {lock: Entry/Front lock, foyer: Entry/Motion}
  window:
    enabled: true
    sensors: [Bedroom/Temperature, Kitchen/Thermostat]
```

The sitter deadline is local time expressed as hours and minutes after
midnight. The defaults are a 6-hour gap and a noon deadline. The engine
reminds the owner in Home mode during Morning, Afternoon or Evening with a
3-hour cooldown. For rain notices, it clusters walk starts within an hour and
uses the median of the next weekday or weekend slot from the last 21 days.
One rain reminder per slot date is allowed when the slot overlaps an hourly
rain probability of at least 60% in the next three hours. The reminder expires
at the slot. The vacation sitter notice needs continuous lock reachability
since local midnight, an observed current lock state with HomeRelay
`reported_at` and `provenance`, and no observed door activity. When coverage
is missing or the relay is too old, Switchboard records one
`sitter_check_unavailable` insight for the day.

`home_journal {kinds: [walk_signal]}` shows walk inputs. Inference uses observed
lock state or physical door transitions 5 minutes to 3 hours apart, with
arrival motion within 2 minutes.
Raw HomeRelay history supplements the recent journal. A quiet departure can
qualify at low confidence. High confidence requires foyer activity before
departure, an outside-attributed relock and observed lock state at return.
HomeRelay's outside attribution covers Apple Home, Siri and physical actions.
Guests, Vacation and known away presence exclude a pair. Walk inference does
not update presence or house mode. Rejections keep the original times and
duration. A rejected walk within 30 minutes of the same weekday or weekend
slot and 5 minutes of the same duration lowers later inference confidence
for 21 days. Each digest records the walk IDs it includes. Walks inferred after
the cutoff carry into the next digest.

Window advice requires a reachable sensor with a recent HomeRelay report in
each selected room and a fresh NWS observation. Indoor reports must be at most
65 minutes old. Switchboard accepts HomeRelay's report, readback or write
provenance with an observation timestamp, or the receipt time of a live
notification on older HomeRelay releases. Archive samples supply no freshness.
NWS observations must be at most 60 minutes old. Open advice requires an
indoor temperature above 24 °C and outdoor temperature at least 3 °C cooler
for 30 minutes, plus two contiguous forecast hours cooler than the room.
Starting 30 minutes after confirmed open delivery, close advice can follow for a 60%
rain probability within 75 minutes or outdoor warmth at least 1 °C above
the warmest room. Each notice is capped at one per local day. Sleep sends
the advice to the digest. Away and Vacation pause new window advice. Advisors
check eligibility before creating an ordinary routine notification. The digest
omits advice past its expiry.

### Engine scenes

Define `scenes` in `house.model`. Plan against the current inventory with
`home_model_plan` and inspect the active looks with `home_scenes`.

```yaml
scenes:
  evening:
    label: Evening
    sync_to_home: true
    adaptive: true
    fade: 4s
    rooms:
      Living Room:
        default:
          on: true
          brightness: {curve: dusk, from: 70, to: 40}
          colorTemperature: {curve: dusk, from: 300, to: 400}
        lights:
          Floor Lamp: {brightness: {var: night_brightness}}
          Reading Light: {adaptive_owner: homekit}
          Ceiling: skip
    variants:
      by: time_of_day
      Night:
        rooms:
          Living Room: {default: {on: true, brightness: {var: night_brightness}}}
```

Room defaults apply to lights, switches, outlets and fans. Override a device by
its name, stable ID or `Room/Name`. `skip` explicitly excludes a device.
Unsupported characteristics appear in the plan notes. `dusk` interpolates from
+6° to −6° of solar elevation. A variant can replace the room looks or delegate
to another scene with `use: night`. `only_if_on: true` adjusts devices already
on and omits power writes. Brightness fades take up to five steps over at most
ten seconds.

Runs save the previous state in `home_journal` as `scene_snapshot`, with a
seven-day restore window. Use `toggle: true` to restore when the current look
matches, or call `home_scene_undo` explicitly. Each scene write gets one attempt.
Direct run, undo and toggle calls report device IDs in `applied`, `skipped`, and
`interrupted` and return `partial` if a device is interrupted. In a routine,
interrupted devices fail the scene step and the step log keeps all device results.
`home_issues` lists one low-severity
`scene_coverage` issue per scene with gaps. `home_scenes` also lists lights
missing from every scene.

While a scene is active in a room, `adaptive: true` adjusts dynamic brightness
and colour temperature every five minutes on lights that are on. Manual changes
and other Apple Home scenes end adaptive follow in the rooms they touch. Scoped
runs follow only the devices they adjust and interrupt only overlapping fades.
Undo restores the devices saved in the snapshot. Use
`adaptive_owner: homekit` to leave a bulb's colour temperature to HomeKit when its
adaptive characteristic is hidden.

`sync_to_home: true` projects a low-risk look to Apple Home with the same label.
Sync requires the model author's `home:control` scope and the Home allowlists.
Switchboard checks the existing scene's kind and every target before editing,
and journals its original actions as `scene_sync_backup`. If policy requires
explicit scene entries, allowlist its label for creation and its ID for editing.
Use `home_scene_sync_restore {scene}` to restore the backup and pause sync
until the model changes.

Sync checks the current variant and updates changing values on a 15-minute
interval. Protected scenes appear as plan problems. Apple Home stores a static
set of actions, so an `only_if_on` scene there uses the eligible devices at the
last sync. Switchboard starts adaptive follow from HomeRelay's scene-origin
events. HomeKit exposes direct Home app and Siri runs as accessory changes
without identifying the scene.

### Room occupancy and person presence

Models using only `sensors` and `hold` keep the all-clear timer. Add `purpose`,
`evidence` or `max_without_evidence` to use the current weekday or weekend
15-minute rhythm and decaying evidence. A detection from `sensors` makes the
room occupied immediately. The learned rhythm adjusts the evidence score with a
prior between 0.05 and 0.25, with 0.20 as the default. A room with clear sensors
and no active evidence starts its clear hold. Weighted evidence enters at probability 0.50 and
holds occupancy until probability stays below 0.30 for `hold`. Evidence weights
range from 0 to 1. A device can contribute motion, occupancy, contact, door or
lock activity. `manual_lights` uses observed manual light and switch changes in
the room. Routine and automation writes don’t count as manual.

The default half-life is 8m30s. Use `purpose` to choose `passage` (45s), `kitchen`
(4m), `bathroom` (7m30s), `living` (8m30s), `office` (10m), `bedroom` (20m) or
`utility` (90s). Set `decay` on an evidence item to override it. Set
`max_without_evidence` to flag a continuously detected sensor as `stuck_sensor`
in `home_issues` after the configured interval without fresh evidence. A clear
reading resolves the issue and lets the next detection count.

Top-level `person_home` adds a read-only variable with `home`, `away` and
`unknown` values. A State reports on for home and off for away. A variable source
such as `{variable: house_mode, away_values: [Away, Vacation]}` reports away for
the listed values. Any maintained home signal takes precedence. Away requires the
configured grace interval (default 10m). `door_lock: Room/Name` can report home
immediately after a recent outside unlock while away. `manual_actions: true` can
do the same after an observed manual change. These observations last for the grace
interval or two minutes, whichever is longer, if no maintained source reports home.

Rooms default to `person_gate: true` when the built-in variable is configured.
While away, gated rooms stay empty and journal motion as `dog` activity with a
room and duration. Use `person_gate: false` to opt out for a room. An unknown
person state leaves regular occupancy detection in effect.

Use `home_occupancy_hold {room: Kitchen, on: true, until: 45m}` with `routines:run`
to hold a room occupied across restarts. `until` is optional and accepts a
duration, local clock time or ISO time with a time zone. Release with `on: false`.
The hold also ends at expiry or when `person_home` becomes away. `home_variables`
shows the current `probability`, up to five evidence labels with ages in seconds,
`held_by`, `held_until` and `gate`.

```yaml
model: house.model
variables:
  time_of_day:
    label: Time of day
    type: period
    values: [Day, Night]
    schedule:
      - {value: Day, start: {sun: sunrise, earliest: "06:30"}}
      - {value: Night, start: {at: "22:30"}}
  house_mode: {label: House mode, type: choice, values: [Home, Sleep], default: Home}
  kitchen_off_delay:
    {label: Kitchen off delay, type: setting, unit: duration, value: 2m30s, min: 30s, max: 30m}
  night_brightness: {label: Night brightness, type: setting, unit: percent, value: 20}
  kitchen_occupied:
    label: Kitchen
    type: occupancy
    sensors: [Kitchen/Motion, Kitchen/Presence]
    hold: {var: kitchen_off_delay}
    purpose: kitchen
    evidence:
      - {manual_lights: true, weight: 0.9}
    max_without_evidence: 2h
person_home:
  sources:
    - {state: States/Person home}
    - {manual_actions: true}
  grace: 10m
events:
  bedtime: {label: Bedtime}
```

```yaml
routine: home.kitchen_lights
mode: restart
triggers:
  - variable: {name: kitchen_occupied}
steps:
  - if: {variable: {name: kitchen_occupied, is: occupied}}
    then:
      - if:
          any:
            - variable: {name: time_of_day, is: Night}
            - variable: {name: house_mode, is: Sleep}
        then:
          - home.set: {device: Kitchen/Sink bulb, on: true, brightness: {var: night_brightness}}
        else:
          - home.set: {device: Kitchen/Main light, on: true}
  - if: {variable: {name: kitchen_occupied, is: empty}}
    then:
      - home.set: {device: {room: Kitchen, type: light}, on: false}
```

## Safety the engine enforces

- Low-risk activation covers writes to lights, switches, outlets and fans,
  including scenes with verified low-risk targets. It also covers house
  variables, events and States. Secure controls, other accessory categories,
  opaque scenes and `call` steps need an owner tap. Switchboard checks device
  and scene targets again when a self-activated routine writes.

- Every step runs through Switchboard as the routine's author, with policy,
  allowlists and audit, limited to the scopes the owner approved. Revoking the
  author's scope stops the routine at its next step.
- Writes carry the run as their cause: a routine never re-triggers itself;
  chains stop at depth 3; at most 20 writes a minute per device; five failed
  runs in a row turn a routine off and tell the owner. Partial failures and
  `max_runtime` stops count toward the breaker.
- Runs, waits and approvals survive restarts. Reactivation starts a new
  generation for that hash and ends runs from earlier generations. An
  interrupted non-repeatable step, including cleanup, marks the run
  `indeterminate`.
- `routines_pause` (owner) stops everything at the next step.
- Keep anything safety-critical (leak → shut the water) as an Apple Home
  automation too: routines pause while HomeRelay or Switchboard is down.

## If it fails

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `routines_plan` or `routines_propose` returns `invalid_routine` | The YAML breaks the language (unknown device, trigger or field) | Read the listed problems, fix the YAML and run `routines_plan` again until it resolves every device |
| `home_unavailable` from a plan | HomeRelay is unreachable, so devices can't be resolved | Check `ops_service_status {"service": "homerelay"}`; plan again once it answers. Don't propose blind |
| `routines_run` returns `blocked` | A condition or cooldown skipped the run | Read `last_skip` in `routines_list` for the reason; adjust conditions only through a new proposal |
| Calls return `paused` or `routines_unavailable` | The owner paused routines, or the engine isn't running | Don't work around it: report it; only the owner resumes (`routines_pause` is owner-only) |
| A routine turned itself off | Five failed runs in a row | Read `routines_runs {run_id}` for the failing step, fix the definition and propose the new version for approval |
| `not_found` for an approval hash | The hash is unknown or the version is no longer pending | Check `routines_get` and request approval for the pending version |

## Journal and suggested changes

Use `home_journal {routine, kinds?, since?, until?, cursor?}` to trace a routine's
runs, skips and overrides. An override records a manual change within 15 minutes
of a routine write in the same room. A `false_off` records renewed occupancy
within five minutes of a routine turning off a light. The learner groups at
least three such returns within 14 days under the same historical hold. It adds
the 90th-percentile gap and 30 seconds to that hold, then rounds up to 30 seconds.
An unattributed report matching the accessory, characteristic and value of
an accepted routine write within 60 seconds is journaled with
`attribution: inferred`. Each accepted write can explain one report. A report
with a different value can still provide manual evidence.

Run `python3 scripts/journal_misattribution_report.py --since <ISO> --until <ISO>`
from the checkout to estimate how many past overrides match this rule.
The estimate uses the routine write summaries and device rows from the
read-only `home_journal` tool.

Use `home_insights` to see patterns with journal evidence and
`home_suggestions {status: new}` to find proposed changes. The learner runs at
03:40 local. `home_learn_now` can refresh findings once every 10 minutes.
`home_suggestion_update {id, status, note?}` accepts, dismisses or snoozes a
suggestion. Dismissal suppresses the same pattern for 60 days unless its
evidence doubles. Accepted patterns need fresh evidence before they can
return. Snoozing hides a suggestion for seven days. Accepted, dismissed and
superseded suggestions are kept for 180 days.

Accepting applies a setting through `home_variable_set` or proposes a full
routine or house model version. Low-risk versions can activate with
`routines:activate`. Other versions use the ordinary approval ask. A change
summary records a decision for follow-up and needs a concrete edit before
anything can change in the home.
