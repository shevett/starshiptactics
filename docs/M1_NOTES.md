# Milestone 1 implementation notes

Choices made where the spec was silent (tunables live in `rules/*.yaml`, not code):

- Orbits: node / periapsis default to 0 (warned); missing eccentricity/inclination default to 0 (warned);
  Triton's negative period is read as |period| (its 156.9 deg inclination already makes it retrograde).
  Inclinations are relative to the ecliptic, not the parent's orbit plane.
- Gravity acts on ships from all bodies of the types listed in the system file (spec 7.2, not full N-body).
- Guidance: `transit_to_point` flies a braking-curve profile and stops at the destination. A destination inside
  a body's exclusion zone is moved to 1.05x the zone boundary (event `destination_adjusted`). Group ships keep
  their formation offset so they do not converge onto one point. Local gravity is feed-forward compensated.
- Safety: each step, the "coast while turning, then brake to rest" path is checked against every body's
  exclusion sphere (moving bodies); a violation triggers brake + lateral avoidance. Ship-ship: straight-line
  closest approach within the prediction window; avoidance pushes apart. Avoidance overrides objectives.
- Ships reason about own-faction ships with truth state and about other factions only through light-delayed
  tracks (`sensors/lightdelay.py`). Own-faction comms delay is not modelled yet.
- Rotation uses the 2 deg/s simulation default; thrust is applied only when the axis is within the alignment
  tolerance, using the component of the command along the actual axis.

Known limitations: no path planning around bodies (a destination behind a planet can cause stop/start at the
zone edge); station standoff is configured but no stations exist to enforce it; hyper-limit arrival, damage,
missiles and grasers are not implemented (weapon objectives raise a ConfigError listing unresolved values).

## Orbits (added after the first milestone-1 pass)

Scenario syntax (`scenarios/earth_orbit/scenario.yaml` is a worked example; `body` is a key from `systems/*.yaml`):

```yaml
- group: blue_picket            # start already in orbit (replaces position_km / velocity_km_s)
  orbit:
    body: earth
    altitude_km: 20000          # or radius_km (from the centre)
    inclination_deg: 0          # relative to the ecliptic; also longitude_of_ascending_node_deg
    direction: prograde         # or retrograde
    phase_deg: 90               # optional; omitted = seeded random, derived from seed + group id
    spacing_km: 500             # optional along-track spacing (default: rules/simulation.yaml)

- group: red_bc_group           # fly there and enter orbit
  objective: {type: transit_to_orbit, body: earth, altitude_km: 30000, direction: prograde}
```

- Orbits are circular and use only the body's own gravitational parameter; the Sun and other bodies still act
  on the ships, so an orbit slowly drifts (blue, 20,000 km altitude: about 6 km in 6 h).
- An orbit inside the body's exclusion zone (x `exclusion_destination_margin`) is a ConfigError.
- `transit_to_orbit`: brake to rest relative to the body at an anchor point on the orbit sphere (fixed when the
  group first navigates, each ship keeping its formation offset), wait until the whole group is ready, then burn
  together to circular speed. Complete when the actual orbit's semi-major axis and eccentricity are within
  `orbit_radius_tolerance_frac` / `orbit_eccentricity_tolerance` (0.5% each), then the ships coast.
- The insertion approach point is the direction the group first sees the body from, not an optimised
  intercept; there is no choice of plane other than the `inclination_deg` / node given.
- Integration is now velocity Verlet with gravity re-evaluated at the new positions.
- Ship-ship prediction now extrapolates each ship with its current thrust (so braking ships are predicted to
  stop), acts only at the last responsible moment, and ignores groupmates unless they are within 1.5x the
  minimum separation. Unknown thrust of other factions' ships is taken as zero.

## Missiles and damage (first pass)

Scenario syntax (per group; default is `hold_fire`):

```yaml
engagement:
  mode: fire_at_will          # or hold_fire
  missile: standard_nuclear   # must be carried by the ship class; only nuclear warheads are implemented
  salvo_size: all             # optional: all (every launcher) or a number; default from rules/doctrine.yaml
```

- **Flight:** launched from the ship's position and velocity; burns at the class acceleration for `powered_duration_s`
  steering at the predicted intercept of the target *track* (light-delayed faction information, refreshed every
  step while missiles fly, extrapolated at constant velocity; no separate seeker or datalink delay). After burnout
  it coasts. Gravity on missiles is ignored. A missile that has not detonated is removed
  `ballistic_expiry_s` after burnout.
- **Detonation and damage:** at the point of closest approach, if within `damage_radius_km` (1 km) of a hostile ship:
  `damage = max_damage x (1 - range / damage_radius)`, `integrity *= (1 - damage) ^ (1 / toughness)`
  (`max_damage` 0.5). Toughness is the ship's mass over `toughness_reference_mass_kg` (800,000 t), so a ship twice as heavy
  needs twice the hits; the `damage` in a `detonation` event is what the ship actually lost. Integrity is
  1.0 undamaged, approaching 0 at complete structural failure. It is recorded in `state.jsonl`, `detonation`
  events and `metadata.json`, but does NOT yet change any ship capability (mapping damage to capability is open).
  Closest approach is solved exactly within each step because closing speeds are millions of m/s.
- **Firing (`rules/doctrine.yaml`, all PLACEHOLDERS):** each ready battery fires `salvo_size` (default `all`: every
  launcher; fewer when damaged or low on missiles) at the nearest hostile track inside `fire_range_fraction` (0.8) of the missile's powered reach,
  at most every `salvo_interval_s` (30 s, and >= the battery cycle time). A target is skipped while
  `max_missiles_in_flight_per_target` (40) x its toughness are already aimed at it (a salvo is never cut short to fit), or once its integrity is <=
  `assumed_dead_integrity` (0.05, using true integrity, i.e. perfect battle damage assessment).
- **Output:** `missiles.jsonl` (in-flight missiles every `missile_output_interval_s`, default 2 s) and events
  `missile_launch`, `missile_burnout`, `detonation`, `missile_expired`. The viewer draws missiles, detonation
  flashes and fades damaged ships.
- **Limits:** no evasion, point defence, defensive-field effect, or friendly fire; a target that thrusts hard
  after the missile's last track update will be missed (hits of the coasting/orbiting ships in the examples land
  within ~100 m). Only the missile's own warhead radius is used, so nothing else about the warhead is required.

## Missions and detection (see `docs/MISSIONS.md`)

- `SensorNet` has an optional detection range; contacts are gained inside it and lost beyond range x
  `lose_range_factor` (1.2). A lost contact's last track is kept so missiles already in flight can still steer.
  With no range set the behaviour is unchanged (everything is detectable once its light arrives).
- `simulator/doctrine/mission.py` classifies postures, evaluates reaction rules and keeps one engage behaviour per
  group; `engine._engage_command` flies it (braking-curve guidance in the target's frame, standoff range).
- `scenarios/incursion01/scenario.yaml` now gives red `profile: aggressive_transit` with a 10,000,000 km placeholder
  detection range; blue still holds its orbit and fires at will (no mission reactions).

## Hyper-limit departure

- `transit_to_hyper_limit` objective: full thrust along the heading (default radially away from the star), no braking
  curve; collision/exclusion safety still overrides it. Requires `hyper_limit` in the system file.
- A *departing* ship that reaches `cfg.hyper_limit_m` from the primary star emits `hyper_departure` (and
  `objective_complete`), is frozen in place, flagged `departed` in snapshots, ignored by sensors, fire control and
  missile impact tests (`SensorNet.departed` and the swarm's alive mask). Missiles already chasing it coast on.
- Arrival: a group with `arrival: {type: hyper_translation, time_s: <seconds>}` (default 0) drops out of hyperspace at
  its given position and velocity at that time. Until then its ships are off the field exactly like departed ships
  (held at the arrival state, not sensed, targeted or counted; flagged `departed` and `pending` in snapshots), and the
  scenario does not end on `all_objectives_complete` while any are still due. Each ship emits `hyper_arrival` (group,
  position, velocity, distance from the star, hyper limit). The arrival point is not required to be at the hyper
  limit; one inside it gives a warning. A group that starts in orbit cannot have an arrival.
  `stagger_s` spreads a group's arrivals: one number puts each ship that long after the one before, a list gives each
  ship its own delay after `time_s` (`stagger_s: [0, 2, 1]`). A later ship appears in its formation slot beside the
  earlier ones, not behind them. A ship appears on the first time step at or after its time, so with a 1 s step delays
  are whole seconds.
  `hold_s` (one number, or one per ship) makes each ship drift for that long after its own arrival before it gets under
  way: no thrust and no steering until then, then an `under_way` event (group, position, velocity). Ships with
  different holds move out one after another; nothing closes the gap afterwards, so they stay strung out along their
  course.
- `formation.offsets_km`: one `[x, y, z]` per ship, added to its formation slot (system axes), for example to lift one
  ship out of the plane. The group keeps these offsets while it holds formation.
- Leaving via a rule is the `withdraw` action (docs/MISSIONS.md); it reuses this mechanic.

## Withdrawal, strength and orbit objectives

- `simulator/doctrine/registry.py` declares the conditions and actions; `escape.py` plans a route to the hyper limit that
  stays outside hostile missile envelopes and returns the escape margin; `mission.py` evaluates rules and applies
  engage / withdraw behaviours.
- Ship `mass_kg` (tons) feeds `force_ratio_over`; missile powered reach feeds the hostile envelope.
- A `transit_to_orbit` objective is now satisfied immediately if the ship is already on that orbit (previously a ship
  starting in orbit braked to rest first). `reset_objective` re-establishes the orbit after a sortie or an abandoned
  withdrawal.
- `scenarios/incursion02/scenario.yaml`: five Reliants (cautious_defender) against three Majestics.
