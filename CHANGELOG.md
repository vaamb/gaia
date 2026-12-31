# Changelog

---

## Unreleased

### Changed
- The traceback is now logged, in addition to the error message, when a subroutine fails to
  start, stop or refresh, when refreshing the ecosystems after a config change fails, and
  when a CRUD request fails (#569)
- An actuator is now put in its safe state (off) when the last subroutine using it stops,
  even if it was turned on by hand: nobody could have turned it off until Gaia was
  stopped (#574)

### Fixed
- An actuator held on (by hand or by a weather event) while Climate or Light stops no longer
  goes back to their last request, with nothing regulating it, once the hold ends (#574)
- Turning a dimmer "off" by hand no longer sets it to 100 %: its level is now set
  to 0, whatever level comes with the request (#575)
- An actuator edited in, or added to, a group that is on is now turned on, rather
  than staying off while Gaia reports it as on (#577)
- A config change no longer cancels the retry of a failed actuator command (#577)
- A WebSocket device sending an invalid message or losing its connection no longer stops
  Gaia from hearing its responses, nor makes its actuators raise. Requests pending when the
  connection drops fail right away rather than after 60 s, and reading the status or level
  of an unreachable actuator raises a `DeviceError` rather than returning "off" or 100 % (#570)
- WebSocket actuators are turned off before being disconnected when they are terminated,
  rather than after, when the command could not reach them anymore. A device that doesn't
  answer delays it by 5 s at most (#573)
- The config files and the chaos memory are written to a temporary file which then replaces
  the former one. A power cut or an error while saving no longer leaves empty or
  truncated files (#567)
- An error while saving a YAML config file no longer makes all the following saves write an
  empty file, until Gaia is restarted (#566)

### Development
- Tests: climate and weather parameters are parametrized with per-test configs, as hardware
  already was, rather than always present (#568)

---

## 0.12.0 — 2026-12-26
_Contracts: gaia ↔ ouranos-core v2_

### Added
- Climate and weather parameters can now have any name (lowercase letters, digits and `_`)
  rather than being picked from a closed list, and Climate regulates every configured
  parameter but `light`, provided it is measured and has an actuator. Unknown names in get,
  update and delete requests get a "did you mean" hint (#532)
- `gaia.hardware.get_hardware_specs()` and its `dump-hardware-specs` command list the
  hardware models available with their interface and capabilities (#500)
- Two weather parameters using the same actuator group are now reported with a warning,
  when loading `ecosystems.cfg` and when setting a weather parameter, as their events
  must not overlap. The config is still accepted: comparing cron patterns is left to the
  user. New `EcosystemConfig.check_weather_actuator_conflict()` (#538)

### Changed
- **Configs that used to load may now be refused**: an actuator group can only serve one
  climate parameter and direction, and a hardware can only belong to one group with such a
  role, as two PIDs would otherwise fight over the same actuators. Checked when loading
  `ecosystems.cfg` and when setting a climate parameter or a hardware (#534, #537, #539)
- A climate parameter that no sensor measures, or without any hardware in its actuator
  groups, is reported with a warning rather than refused, so parameters, sensors and
  actuators can be added in any order (#534, #536)
- **Weather events now use the default actuator groups `rainer` (rain), `fogger` (fog) and
  `fan` (wind gust)** when they have no linked actuator, instead of a group named after the
  event (#531)
- `Ecosystem.turn_actuator()` takes an `actuator_group`, and the `turn_light` event is
  deprecated in favour of `turn_actuator` (#547)
- The master `pyproject.toml`, in the installation directory, is now generated once and is
  the source of truth for the environment: updates no longer overwrite it and sync the
  environment to it exactly, so packages it doesn't declare are removed. Existing
  installations are migrated by the update script (#513)
- The virtual environment uses the system Python and its site packages, so packages only
  available through `apt`, like `picamera2`, can be imported (#484, #516)
- `logs/gaia.log` is now rotated weekly, keeping 4 backups, rather than by size (#482)
- The `camera` extra now installs `opencv-python-headless` instead of `opencv-python` (#492)
- **The chaos `intensity` is now what is added to the targets at the peak of a chaotic event**
  (`0.2` for +20 %) rather than the peak factor itself (`1.2`) (#525)
- `gaia.config.from_files` is split into `engine_config`, `ecosystem_config`, `models` and
  `helpers` (#526)
- `gaia.config.default_actuators` is renamed `gaia.config.defaults`, and its
  `weather_to_group_mapping` is keyed by weather parameter rather than by
  `(parameter, "increase")` (#540, #549, #550)
- The `EcosystemConfig.managements` and `chaos_config` setters are replaced by
  `set_managements()` and `set_chaos_config()` (#527)
- `ActuatorHandler.reset_timer()`, `increase_countdown()` and `decrease_countdown()` no longer
  need to be called within an `update_status_transaction()` (#543)
- `logs/stdout` no longer grows for as long as Gaia runs: when started in the background,
  its output goes through `scripts/utils/ring_log.sh`, which keeps only the last 20 lines.
  The full logs remain available in the rotated `logs/gaia.log`. `gaia stdout` now redraws
  the file with `watch` rather than `tail -f`-ing it, as it is rewritten in place (#483)
- Optional dependencies (`camera`, `database`, `dispatcher`) are now lazy-loaded from a
  single `gaia.dependencies` module: a PEP 562 `__getattr__` resolves `np`, `cv2`,
  `SerializableImage`, `SerializableImagePayload` and the dispatcher classes on first
  access. The per-group `dependencies/{camera,database,dispatcher}.py` modules are
  removed and `check_dependencies()` now takes a single module group rather than
  `Module | list[Module]` (#478)
- `cv2` and `numpy` are no longer imported at startup when no camera is configured.
  `import gaia` plus the engine, subroutines and hardware drops from ~83 MB to ~47 MB
  RSS (#478)
- Loading `ecosystems.cfg` now goes through three named steps: `validate_*` for the
  structure (pydantic), `normalize_*` to bring the config to the form Gaia works with, then
  `check_*` for the logic. `EcosystemConfig.validate_nycthemeral_method()` is renamed
  `check_nycthemeral_method()`, and `validate_hardware_dict()` no longer takes
  `addresses_used`: the address conflict check moved to the new
  `EcosystemConfig.check_hardware_address()`. New `EcosystemConfig.normalize_config_dict()`
  and `check_config_logic()` run the last two steps on a raw ecosystem dict (#533)
- Hardware addresses are now stored in their normalized form once `ecosystems.cfg` is
  loaded (`BOARD_7` becomes `GPIO_4`, a `default` I2C address becomes the address of the
  model), and are written that way at the next save (#533)
- `ActuatorHandler` no longer decides when it should be on: Climate and Light compute the
  status and level they want from their PID and hand them over with the new
  `ActuatorHandler.set_automatic_target()`, which replaces `compute_expected_status()`.
  The target is applied right away in automatic mode and stored otherwise; switching back
  to automatic applies the latest one (status *and* level), and `reset()` clears it (#541)
- `ActuatorHandler` is now a plain group of actuators: it no longer has a `direction` nor
  an `associated_pid`, and `ActuatorHub` no longer looks up which parameter a group serves.
  Climate and Light reset their PIDs themselves when a handler's mode changes.
  `EcosystemConfig.get_climate_direction()` and `get_weather_directions()` are 
  removed (#541)
- `ActuatorHub` now owns the lifecycle of the `ActuatorHandler`s: a handler is mounted for
  every group of an active, non-failing actuator when the ecosystem starts or is refreshed,
  and unmounted (its last state logged and sent) once its group has no hardware left and
  no subroutine uses it, or when the ecosystem stops. `ActuatorHub.get_handler()` no longer
  creates handlers, and the new `Ecosystem.refresh()` orders the refresh steps: hardware,
  handlers mounting, subroutines, handlers unmounting, lighting hours.
  `Ecosystem.terminate_actuator_hub()` is now async and called by `stop()` (#545)
- Actuator groups are now the groups of the active actuators in `ecosystems.cfg` rather
  than the ones of the climate and weather mappings: `EcosystemConfig.get_valid_actuator_groups()`
  is renamed `get_actuator_groups()`. `ActuatorHandler` no longer has a `type`, its records
  carry `gv.HardwareType.actuator` (#545)
- The actuators state sent to Ouranos and logged in the database now covers every mounted
  handler, weather groups included, instead of the default climate groups padded with
  default states (#545)
- `GAIA_CONTRACT` bumped to 2: actuator records now always have `type=actuator` and only
  list the mounted groups, which Ouranos instances on contract 1 can't handle. Registration
  to them is refused (#545)
- Climate, Light and Weather now track the actuator group they activated rather than the
  handler itself (#545)
- Subroutines now select their hardware by capability with the new
  `Ecosystem.get_hardware_with_capability()`. `SubroutineTemplate.hardware` is now an
  abstract property that each subroutine implements.
  `SubroutineTemplate.get_hardware_needed_uid()` is removed, as are
  `SubroutineTemplate.hardware_choices` and the `_hardware_choices` class attribute
  each subroutine had to define (#551, #552, #557)
- `Ecosystem.get_hardware_group_uids()` is replaced by `Ecosystem.get_actuators()`, which
  returns the mounted actuators of an actuator group, and is used by the subroutines and
  `ActuatorHandler` alike (#553)
- Climate's `linked_actuators: {increase, decrease}` is flattened into
  `linked_actuator_group_increase` / `linked_actuator_group_decrease`, and weather's
  `linked_actuator` is renamed `linked_actuator_group`. Each one takes a group name, `None`
  for no actuator, or `gv.DEFAULT` (the default) for the parameter's default group, so a
  single direction can now be set alone. `ecosystems.cfg` files using the old keys still
  load (a weather `linked_actuator: null` becomes `DEFAULT`); CRUD payloads must use the
  new ones. Part of contract 2 (#555)
- Default actuator groups are no longer written into the config when loading
  `ecosystems.cfg` or setting a parameter: they are resolved when read, and
  `get_climate_config()` / `get_weather_config()`, hence the payloads sent to Ouranos,
  return the resolved groups. `DEFAULT` is left out of the saved file, and the weather
  config is now saved without its default values, like climate, hardware and plants (#555)
- `gaia-validators` is pinned version 0.15.0. Its PEP 661 sentinels are required: 
  "no data" is now the `gv.EMPTY` sentinel, checked by identity, instead of 
  `gv.Empty()` / `gv.is_empty()` (#555, #563)
- A climate parameter's `linked_measure` now defaults to `gv.DEFAULT` (a `None` still
  loads as `DEFAULT`) and, like the actuator groups, is resolved when read:
  `get_climate_config()`, the parameter name is used by default (#556)
- Two climate parameters regulated on the same measure are now refused, when loading
  `ecosystems.cfg` and when setting a climate parameter, as their PIDs would fight to
  reach different targets (#556)
- The database and the message broker are now called "services" rather than "plugins", to
  free the term for an upcoming plugin system. `Engine.plugins_needed`,
  `plugins_initialized`, `init_plugins()` and `stop_plugins()` are renamed
  `services_needed`, `services_initialized`, `init_services()` and `stop_services()` (#558)
- `Events.send_ecosystems_info()` now sends the hardware before the climate and weather, as
  both refer to its groups. The nycthemeral info is also sent before the chaos parameters
  (#559)

### Removed
- `gaia.array_utils`: its functions are now part of `gaia_validators.image.SerializableImage`
  (#477)
- `config.helpers.remove_missing()`: nothing produced a `gv.MissingValue` any more, and
  absent keys are already handled by the typed update kwargs (#555)

### Fixed
- Weather events no longer leave their actuator on, in manual mode, when the subroutine is
  stopped or when the event is triggered again while still running. Stopping now restores
  the state from before the event, and a new trigger extends the event (#561)
- Actuator states logged in the database, and those buffered for Ouranos, now have their
  actuator group and level. The group was the numeric value of the hardware type and the
  level was always empty (#560)
- Lighting hours: the `fixed` span and lighting methods are now respected even when sun
  times are available (#479), `elongate` works during polar nights (#530), and `mimic`
  borrows the day length of its target on local hours, rather than its sun times converted
  to the local time zone (#529)
- A refused nycthemeral cycle update is no longer partially applied (#528)
- Light no longer fails when none of its sensors answers (#509), and turns its actuators off
  when it stops (#515)
- A sensor failing to answer no longer discards the readings of all the others (#512)
- Climate no longer treats an average of `0` as missing data (#522), nor counts an empty
  reading as two misses (#510), either of which could stop it. It also handles parameters
  added after it started (#535)
- The warning about an invalid lighting or nycthemeral span method now names the right one of
  the two (#481)
- Mounting or unmounting a hardware no longer logs spurious warnings about the mounted hardware
  being out of date (#496)
- Alarms for values over the limit are no longer always `critical` (#502)
- The TVOC level of `ENS160` is given in `ppb` rather than `ppm` (#501, #508)
- Actuators that failed to switch are now retried, with an increasing delay, until they
  reach the wanted state (#523)
- A stopped ecosystem can be started again: its hardware is now released when it stops (#490)
- A hardware that failed to mount is given a new chance once its config changes, rather than
  being ignored until restart (#491)
- Deactivating a mounted hardware no longer makes the refresh treat it as outdated on top of
  removing it (#518)
- Health turns the lights back to their previous state even if taking a picture fails (#511),
  and Pictures compares pictures of the same dimension as their background (#485)
- Several ecosystems can use the same weather parameter: their scheduled jobs shared the
  same id (#521)
- CRUD requests: an ecosystem can be disabled (`status: False` was ignored) (#517), changes
  to places are saved (#520), and the config can't be saved or reloaded halfway through a
  change (#524)
- Chaos no longer has an effect outside of its time window, whose dates now follow the local
  time (#525)
- The engine no longer refreshes the ecosystems one last time while stopping (#519)
- The start and stop scripts recognise an instance that is still starting up, and no longer
  mistake a recycled PID for Gaia (#474)
- An ecosystem failing to set up, start, stop or refresh no longer aborts the engine's
  management of the other ecosystems: the failure is logged and the engine moves on to the
  next one. `Engine.stop()` now completes (stopping the watchdog and saving the configs) even
  if an ecosystem fails to stop. Ecosystems that failed to initialize are logged as errors
  and, as failing hardware already was, given a new chance once their config changes rather
  than being ignored until restart (#495)
- Config file changes detected while the engine was refreshing the ecosystems were ignored
  until the next change (#497)
- The initialization data sent to Ouranos could reflect the config rather than the actual
  state (e.g. actuators not yet set up), as the message broker was started before the
  ecosystems. `Engine.start()` now starts the database, sets up and starts the ecosystems,
  then connects to the message broker (#546)
- `Engine.terminate()` now stops the config files watchdog, which kept running when
  `Engine.start()` failed after starting it (#499)
- The `Pictures` subroutine now checks its camera dependencies when computing whether it
  is manageable, as `Health` already did, so a missing `camera` extra disables it with a
  clear warning instead of failing later in the picture loop (#478)
- `copy_scripts` in the install and update scripts targeted `${OURANOS_DIR}`
  instead of `${GAIA_DIR}` (#476)
- WebSocket hardware now picks up a (re)connecting device right away. It used to poll for
  it, backing off up to 32 s, so a device coming back after an outage could stay unused for
  that long (#505)
- Two hardware using the same pin under different names (`BOARD_7` and `GPIO_4`) are now
  refused when loading `ecosystems.cfg`, whatever their order in the file. Addresses used
  to be compared as written, so the conflict could go unnoticed (#533)
- Climate and Light no longer overwrite the level of an actuator turned on manually: they
  set it to their PID output at every loop (#541)
- Changing the actuator group of a climate or weather parameter, or of the light, is now
  picked up when the ecosystem is refreshed: the old group's handler is released and the
  new one activated. Climate and Weather used to keep the old handler, and Light switched
  handlers without deactivating the previous one (#545)
- Light now uses its configured actuator group to decide whether it is manageable and in
  `turn_light()`, instead of the hard-coded `light` group (#545)
- Resetting an `ActuatorHandler` whose actuators are all gone no longer raises, so a
  subroutine can release a handler whose hardware was removed (#545)
- A non-actuator hardware (e.g. a sensor) placed in an actuator group no longer makes that
  group available to Climate, Light, Weather or its `ActuatorHandler`, nor counts as one of
  their hardware (#552)
- When a weather event ends on an actuator group in automatic mode, the group now goes back
  to what Climate last asked for, rather than to the status and level it had before the
  event (#541)
- An actuator handler created before its group got a climate role (or before the role
  changed) kept the direction and PID it was created with, and failed Climate's loop
  (#541)
- Sensor alarms now apply to the measure a climate parameter is regulated on. The limits
  were looked up by parameter name, so a parameter with a `linked_measure` (e.g.
  `humidity` → `absolute_humidity`) never raised its alarm (#556)

### Development
- Tests: shorter sleeps (#503), readable ids for the tests parametrized by hardware (#504), a
  `websocket_manager` fixture (#506), warnings treated as errors (#507) and a fix for a flaky
  leaked-hardware check (#544). The scripts have their own GitHub workflow (#514)
- Sandbox script (`scripts/utils/sandbox.sh`) to run the install and update
  scripts in an isolated throwaway environment, leaving the real install,
  `~/.profile` and systemd untouched (#476)
- Tests for `gv.DEFAULT` in `ecosystems.cfg`: left out of the saved file while `None` is
  kept, old `linked_actuators` / `linked_actuator` keys flattened at load, and the
  `<DEFAULT>` YAML token read back as `gv.DEFAULT` (#555)
- Snapshots of the payloads sent by `Events.send_ecosystems_info()` are committed in
  `tests/contract`, as Ouranos receives them. `uv run python -m tests.contract.snapshots`
  rewrites them, and `tests/events/test_payload_snapshots.py` fails as long as they differ
  from what Gaia sends, so a payload change shows up as a diff to review before bumping
  `GAIA_CONTRACT`. The list of payloads sent is now `gaia.events.ECOSYSTEMS_INFO_PAYLOADS`.
  The testing config is now built by `tests.utils.set_testing_config()` (#559)
- Internal clean-ups: database and message broker guards (#498), weather parameter typing
  (#542) and config payloads built from the `EcosystemConfig` getters (#554)
- `ruff` pinned to 0.15.x (#475) and `ty` bumped to 1.0.0 (#493, #548)
- `gaia-validators` (#486, #548, #563) and `event-dispatcher` (#487) bumped
- `AGENTS.md` (#494), a copyright notice (#489), readme badges (#488) and a tidier
  `.gitignore` (#480)

---

## 0.11.0 — 2026-07-19
_Contracts: gaia ↔ ouranos-core v1_

### Added
- DS18B20 (1-Wire temperature sensor) and WebSocket hardware models
- `gaia config create` — generate default config files
- `gaia config check` — validate configuration files
- Alembic for database schema migrations
- Weather subroutine for punctual, cron-style actuator commands (event renamed from
  `weather_parameter` to `weather_event`)
- Hardware can be inactivated without being removed from config
- Live hardware reload: `Ecosystem.refresh_hardware()` remounts any hardware whose
  config has changed without requiring a full restart
- `Hardware.groups` for multi-group membership; `Ecosystem.get_hardware_group_uids()`
- `Hardware._on_initialize()` / `_on_terminate()` lifecycle hooks
- `Engine` lifecycle tracked by `EngineState` enum
  (`INITIALIZED → RUNNING → PAUSED → STOPPED → TERMINATED`)
- `--check-requirements` flag on the `validate-configs` CLI (#460)
- Gaia–Ouranos contract version sent at registration (`GAIA_CONTRACT`); registration
  aborts when Ouranos reports a contract mismatch in the `registration_ack` (#472)

### Changed
- **Hardware — major refactor**: mixin-based composition replaces the old class
  hierarchy — address mixins (`gpioAddressMixin`, `i2cAddressMixin`,
  `OneWireAddressMixin`, `WebSocketAddressMixin`, `PiCameraAddressMixin`) and type
  mixins (`SensorMixin`, `ActuatorMixin`, `SwitchMixin`, `DimmerMixin`, `CameraMixin`)
  are the two required composition axes; `Hardware.__init_subclass__` enforces these
  constraints at class-definition time; `__slots__` removed
- Hardware no longer holds a reference upward to its ecosystem
- Hardware reorganised into dedicated sub-modules: camera (`hardware/camera/`),
  multiplexer (`hardware/multiplexer/`); compatibility devices renamed with a `Device`
  suffix
- Secondary hardware address removed — hardware now has a single address only
- New Hardware API: `Switch.get_status()`, `Dimmer.get_pwm_level()`;
  `turn_on()` / `turn_off()` and `set_pwm_level()` now return a boolean indicating
  success; `WebSocketHardware._execute_action()` can return a data payload
- Hardware instances renamed from `create/shutdown` to `initialize/terminate`
- `ActuatorHandler` and `HystericalPID` storage converted to lazy-initialised weak
  references; registration moved to factory methods on `ActuatorHub`
  (`get_pid()` / `get_handler()`)
- Actuators managed by named groups rather than hardware type; light subroutine
  accepts a custom actuator group via config
- `Climate` subroutine allows choosing which sensor measures drive each climate
  parameter; `EcosystemConfig.update_{...}` methods support partial updates
- `virtualActuator` subclasses push state directly into `VirtualEcosystem`; `VirtualDevice`
  uses `ecosystem_uid` instead of an `Ecosystem` instance
- `EngineConfig._get_dir()` promoted to `GaiaConfig.get_path()` with a `_paths` cache;
  config watchdog extracted to `ConfigWatchdog`, checksum tracking to `ChecksumTracker`
- `SensorRead` named tuple introduced as the output type of `BaseSensor.get_data()`;
  `Health{Buffer,Record}` merged into `Sensor{Buffer,Record}`; `Ecosystem.subroutines`
  made private
- Config file dump is more compact: climate, hardware, and plants sections shortened
- Production logging switched to a less verbose format
- `EcosystemConfig.lighting_hours` setter removed — set via config files only
- `Engine` loop made robust to exceptions; `Engine` state management improved (#444, #445)
- Subroutine `refresh()` logic unified through a template method; `Hardware` instance
  caching restored (#446, #447)
- Hardware and multiplexer requirements checked at startup rather than at materialization
  (#452, #454)
- Ecosystems initialized at engine start, and hardware at ecosystem start, rather than at
  their own initialization (#456, #458)
- One hardware or ecosystem failing to initialize no longer aborts the mounting of the
  others (#451, #459)
- Climatic target computation centralized in `EcosystemConfig` (#471)
- Start and stop scripts aligned with Ouranos and hardened; installation messaging switched
  to `uv` (#441, #448, #450, #453)

### Fixed
- `gpioSwitch` now initializes its linked pin before acting on it (#435)
- `AHT20` library import (#437)
- Subroutine-management issues in `Ecosystem` (#442)
- `Light` and `Sensors` futures no longer outlive the subroutine's stop (#463, #464, #465)
- `ActuatorHandler.level` defaults to 0, and `_level` is restricted to `float` (#438, #434)

### Development
- `gaia-validators` (0.11.0), `event-dispatcher` (0.8.1), `sqlalchemy-wrapper` (0.4.0),
  `pydantic` (2.12), `pytest` (9.0), and `pytest-asyncio` (1.3) bumped
- `uv` replaces the previous virtual environment manager
- `ty` (Astral) type checking added to the GitHub Actions workflow; version pinned and
  newly flagged type errors fixed (#436, #440)
- Test suite reworked: `caplog` replaces the custom `logs_content` fixture, the aggressive
  test-wide `patch` fixture removed, and subroutine/hardware tests parametrized with
  per-test configs (#457, #461, #462, #466, #467, #468, #469, #470)

---

## 0.10.0 — 2025-08-29

### Added
- `@validate_payload` decorator replacing the `Events.validate_payload()` method
- "plants" event to communicate plant health data to Ouranos
- `gaia logs` now uses `gaia.log` as its source; `gaia stdout` restored
- `start.sh` `--foreground` option for use with systemd

### Changed
- Installation and update scripts improved

### Removed
- Deprecated "environmental_parameters" event (superseded by the split events from 0.9.0)

### Fixed
- `Hardware` instances no longer materialised during config validation
- `hardware.Address` error messages improved for invalid address formats

---

## 0.9.0 — 2025-07-02

### Added
- Python 3.13 added to the test matrix

### Changed
- "nycthemeral_cycle" and "light_data" events merged into a single "nycthemeral_info" event
- "environmental_parameters" event split into three focused events for finer granularity
- `ActuatorHandler.turn_to()` uses an async timer with callback when a countdown is set
- Buffered data exchange made more resilient: subroutines buffer data even when the
  sending task times out
- `HystericalPID.update_pid()` now accepts `None` as input

### Fixed
- Actuator status correctly updated when transitioning from "manual" to "automatic" mode
- "actuators_data" event was dispatched to the wrong dispatcher
- `ActuatorHandler`'s `Timer` was reset before finishing its task

---

## 0.8.0 — 2024-11-28

### Added
- `Pictures` subroutine (periodic camera captures)
- `Camera` hardware with lazy device initialisation
- `Health` subroutine rewritten with real image analysis using spectral vegetation
  indices (MPRI, NDRGI, NDVI, VARI)

### Changed
- Camera images posted to Ouranos' aggregator file server instead of through the
  message broker (avoids saturating the broker with large payloads); pictures can be
  resized and compressed before sending
- `virtualHardware` falls back to compatibility devices when no `VirtualEcosystem` is
  reachable; hardware models automatically promoted to their `virtual{...}` equivalent
  when virtualization is enabled
- Multiplexer now instantiated once per address and cached at the `Hardware` level;
  `@` used as separator between multiplexer and device address; `&` for primary and
  secondary hardware addresses
- Hardware validates that multiplexed addresses are only used with I2C multiplexers
- PID reset when `ActuatorHandler` mode changes
- Actuator data logged with UTC-based timestamps; `ActuatorHandler.as_record()` now
  requires a timestamp
- Ping sent indefinitely once connected to the message broker
- Python 3.9 and 3.10 support dropped

### Removed
- `scikit-image` dependency; OpenCV replaces it for image processing

### Fixed
- `Picamera2` could be initialised twice; camera usability on raspi0 improved
- `Light.compute_level()` no longer set to `500_000.0` when no dimmable lights are
  available, preventing flickering

### Development
- `ruff` added to the CI pipeline
- In-memory SQLite database used during tests; coverage added to the CI pipeline

---

## 0.7.1 — 2024-07-31

### Changed
- Gaia–Ouranos initial handshake improved: ecosystem data is now fully acknowledged
  before background jobs are scheduled; retry mechanism added for missed initialisation
  data
- Actuator state changes logged

### Fixed
- `ActuatorHandler`s now properly activated before transactions (regression from 0.7.0)

---

## 0.7.0 — 2024-06-23

### Added
- Sensor alarms (creation, management, and event dispatching)
- `update_ecosystem` CRUD event
- ENS160 virtual hardware
- Ecosystems can mimic the lighting schedule of an arbitrary target location: sun times
  are cached per place, allowing non-fixed lighting methods to follow any configured
  coordinates rather than just the home location

### Changed
- **Gaia is now fully async** (`asyncio`/`async`/`await` throughout; `gevent` and
  `ThreadPoolExecutor` removed)
- Sun times computed locally instead of downloaded from an external service
- `Sensors.send_data`, `Light.routine()`, and `Events.ping()` run as async `Task`s,
  decoupling upload from acquisition
- `Climate` subroutine triggered by `Sensors.routine` to always operate on fresh data
- `EcosystemConfig.lighting_hours` used as the single source of truth for lighting
  computations
- Sensor data automatically sent to Ouranos after each update
- Ping event now includes the list of ecosystem UIDs and their status
- Data logged to disk in TSV format instead of JSON
- Measure info now includes units

---

## 0.6.3 — 2024-01-23

### Added
- `ActuatorHub`: actuator management extracted from a plain dict into a dedicated class
- Click-based CLI (`gaia` command)
- `SingletonMeta.detach_instance()`
- `Engine` pause/resume: `stop()`, `resume()`, and `shutdown()` now distinct, with
  `_running_event` / `_cleaning_up_event` to track state separately

### Changed
- PIDs moved from subroutines into `ActuatorHandler`, co-located with the actuators
  they control
- `VirtualEcosystem` moved inside `Ecosystem`; `VirtualWorld` moved inside `Engine`;
  all sensors and actuators now supported in virtualization
- `VirtualEcosystem` configurable from `GaiaConfig`
- Background loop for `Climate` routine
- Chaos configuration moved into `EngineConfig` and `EcosystemConfig`

### Fixed
- Database now loaded before the message broker to prevent race conditions where a
  registration acknowledgment could arrive before the database was ready

---

## 0.6.2 — 2023-07-23

### Added
- Optional dependencies: `camera`, `database`, `dispatcher` — Gaia degrades gracefully
  when they are absent
- ENS160 sensor (CO₂ / TVOC)
- Buffered sensor data sent to Ouranos after reconnection

### Changed
- Pydantic upgraded to v2
- Python 3.7 and 3.8 support dropped

---

## 0.6.1 — 2023-07-12

### Changed
- CRUD events extended with per-section config methods (introduced in 0.6.0); only
  the modified config section is now sent after each CRUD operation
- Config file access and modification secured

### Fixed
- `ActuatorHandler` status setter was not updating the internal `_actuators_state`
  dict, causing the in-memory state to diverge from the actual actuator state

---

## 0.6.0 — 2023-06-30

First release tracked in git (earlier versions were managed by hand).

The centrepiece of this release is a **complete overhaul** of the codebase: `gaiaEngine`
renamed to `Gaia`, `enginesManager` to `Engine`, the old per-ecosystem `Engine` to
`Ecosystem`, all `gaia[Subroutine]` to `[Subroutine]`;
`SubroutineTemplate` made an abstract base class; Socket.IO namespace extracted
into an `Events` class usable with both Socket.IO and the `event-dispatcher` broker.
Most importantly, the `Climate` subroutine becomes **fully functional** for the
first time — it was only a stub in 0.5.x — with PID-based regulation of heaters,
coolers, humidifiers, dehumidifiers and fans. `Sensors` now returns **average values**
across all sensors of the same type rather than raw per-sensor readings.

### Added
- `ActuatorHandler`: centralises ecosystem actuator state with automatic mode and timer
  management; actuator status changes now emitted to Ouranos from `ActuatorHandler`
  rather than from individual subroutines
- `actuator_data` event to send actuator state to Ouranos
- First version of CRUD events for remote config management; config changes in
  `ecosystems.cfg` / `private.cfg` sent to Ouranos automatically
- `gaia-validators` package for data types shared between Gaia and Ouranos
- SQLAlchemy-based database logging: sensor data saved to a `sensors_history` table
- TCA9548A I2C multiplexer support
- AHT20 and VCNL4040 sensors
- Gaia can now be run as a system service

### Changed
- Pydantic used for ecosystem and private config validation
- Hardware objects are now singletons keyed by uid, allowing multiple subroutines to
  share the same hardware instance
- Lighting info (`light_info`, `light_method`) moved from `Light` subroutine to
  `Ecosystem`

---

## 0.5.1

### Changed
- Config file changes detected by the watchdog now automatically sync light schedules
  across all ecosystems
- Socket.IO events refactored to go through namespace handlers rather than raw
  `emit()` calls

### Fixed
- Config data always read fresh from the singleton rather than stored as instance
  references, avoiding stale values after a config reload

---

## 0.5.0

First standalone Gaia release. Gaia and Ouranos were previously a single combined
project (versions 0.0.1–0.4.0); 0.5.0 is the split, taking the `gaiaEngine` part
as its own project.

### Added
- `enginesManager` / `Engine` architecture: the manager is a singleton that
  orchestrates one `Engine` per configured ecosystem, enforcing a
  single-engine-per-ecosystem constraint and hosting the scheduler, sun time cache,
  and config watchdog
- Socket.IO `retryClient` with exponential backoff reconnection for communication
  with Ouranos
- Physics-based simulation: `VirtualWorld` models daily and seasonal cycles using
  sin/cos temperature curves; `VirtualEcosystem` simulates a contained environment
  with heat capacity, insulation U-values and air/water ratios — actuators drive
  the internal state directly
- Hardware compatibility layer for running on non-Raspberry Pi platforms
- All subroutines present: Sensors, Light, Health; Climate functional stubs only,
  no database logging yet

---

*Versions 0.1.0–0.4.0 are from the combined Gaia + Ouranos era. Only the gaiaEngine
parts are described below.*

---

## 0.4.0 — March 2020

### Added
- Database abstraction layer (`gaiaDatabase`): centralised MySQL operations with
  automatic table creation, connection pooling, and a consistent schema
- Hardware abstraction (`gaiaTools`): GPIO pin translation utilities (BCM ↔ BOARD)
- System resource monitoring (CPU / RAM / disk via `psutil`)
- Light control with twilight window calculations (`twilight_begin` / `twilight_end`)

### Changed
- Per-module logger instances replace the global logging config

### Removed
- Web layer (`gaiaWeb` / Flask) removed from the core engine

---

## 0.3.0 — February 2020

### Added
- APScheduler for background task scheduling (replaces manual threading)
- Multi-ecosystem support: config system refactored to manage multiple ecosystem
  instances
- Stub subsystems for future expansion: `gaiaHealth`, `gaiaNotification`, `gaiaORM`
- Flask-based web layer (`gaiaWeb`) introduced as a separate module

### Changed
- **Major refactor to a class-based, modular architecture**: `gaiaEngine` becomes the
  central orchestrator; subroutines split into independent classes (`gaiaLight`,
  `gaiaSensors`, `gaiaWeather`)

---

## 0.2.0 — December 2019

### Added
- YAML-based configuration (`ruamel.yaml`); `gaiaConfig` class introduced
- Database operations extracted to a dedicated `sensors_to_db` module
- Weather/sunrise data fetched from an external API and cached (`sunrise_to_cache`)

---

## 0.1.0 — September 2019

Initial version, a single combined Gaia + Ouranos project:

### Added
- Single-file monolithic prototype (`Gaia.py`) with INI config and direct RPi.GPIO calls
- DHT22 sensor support with inline database scripts
- `Chaos` randomisation system for simulating natural environment variation
