"""Fixed-step simulation loop."""
import json
import math
from pathlib import Path

import numpy as np

from . import __version__
from .navigation import guidance, orbits, safety
from .physics.dynamics import FORWARD, gravity, normalize, quat_between, rotate, slew_toward
from .physics.orbits import Ephemeris
from .paths import code_hash
from .units import G0
from .doctrine import escape
from .doctrine.mission import MissionControl
from .sensors.lightdelay import History, SensorNet
from .weapons.missiles import MissileSwarm


def _r(v, nd):
    return [round(float(x), nd) for x in v]


class Simulation:
    def __init__(self, cfg):
        self.cfg = cfg
        self.eph = Ephemeris(cfg.bodies, cfg.seed, cfg.phase_strategy, cfg.phase_overrides, cfg.start_time_s)
        simd = cfg.sim["simulation"]
        nav = cfg.nav["navigation"]
        nd = simd["navigation_defaults"]
        self.min_sep = nav["ship_separation"]["minimum_km"] * 1000.0
        self.avoid_on = nav["collision_avoidance"]["enabled"]
        self.window = float(nav["collision_avoidance"]["prediction_window_s"])
        self.margin = nd["braking_margin"]
        self.dest_margin = nd["exclusion_destination_margin"]
        self.n_seg = int(nd["body_path_segments"])
        self.tau = max(float(nd["velocity_gain_time_s"]), cfg.time_step_s)
        self.orbit_tol = {"radius": nd["orbit_radius_tolerance_frac"], "ecc": nd["orbit_eccentricity_tolerance"]}
        self.orbit_group_wait = float(nd["orbit_group_wait_s"])
        self.tol_pos = nd["arrival_position_tolerance_km"] * 1000.0
        self.tol_vel = nd["arrival_speed_tolerance_m_s"]
        self.align_tol = math.radians(simd["attitude_control"]["alignment_tolerance_deg"])
        types = set(cfg.gravity_types)
        gm = np.array([b.type in types if types else True for b in cfg.bodies])
        self.grav_mask = gm if gm.any() else np.ones(len(cfg.bodies), bool)
        self.excl = np.array([b.radius_m + b.clearance_m for b in cfg.bodies])
        self.events = []
        self.swarm = MissileSwarm()
        self.doc = cfg.doctrine.get("doctrine", {}).get("engagement", {})
        self.missile_specs = (cfg.missile_classes.get("missiles") or {})
        self.stats = {"launched": 0, "detonated": 0, "burned_out": 0, "expired": 0}
        self._build_ships()

    # ------------------------------------------------------------------ setup
    def _build_ships(self):
        cfg = self.cfg
        ids, fac, cls, grp, objs, offs, eng, bats = [], [], [], [], [], [], [], []
        arrive, hold = [], []
        P, V, Q = [], [], []
        bp0, bv0 = self.eph.at(0.0)
        min_sep = cfg.nav["navigation"]["ship_separation"]["minimum_km"] * 1000.0
        default_slot = cfg.sim["simulation"]["navigation_defaults"]["default_orbit_slot_spacing_km"] * 1000.0   # placement only
        for g in cfg.groups:
            if g.orbit:                                   # start on a circular orbit around a body
                b = self.eph.index[g.orbit["body"]]
                slots = orbits.initial_orbit_states(g.orbit, self.eph.mu[b], g.count, cfg.seed, g.id, default_slot)
                slot_pos = [bp0[b] + rel for rel, _ in slots]
                slot_vel = [bv0[b] + w for _, w in slots]
                offs_g = [np.zeros(3)] * g.count
                fwd_g = [normalize(np.array(g.forward, float)) if g.forward else normalize(w) for _, w in slots]
            else:
                f = normalize(np.array(g.forward, float))
                v = np.array(g.velocity, float)
                lateral = np.cross(f, [0, 0, 1.0])
                if np.linalg.norm(lateral) < 1e-9:
                    lateral = np.array([0, 1.0, 0])
                lateral = normalize(lateral)
                offs_g = [lateral * ((k - (g.count - 1) / 2.0) * g.spacing_m if g.formation == "line_abreast" else 0.0)
                          for k in range(g.count)]
                if g.slot_offsets:
                    offs_g = [o + np.array(x) for o, x in zip(offs_g, g.slot_offsets)]
                slot_pos = [np.array(g.position, float) + o for o in offs_g]
                slot_vel = [v.copy()] * g.count
                fwd_g = [f] * g.count
            for k in range(g.count):
                ids.append(f"{g.id}-{k + 1:03d}")
                fac.append(g.faction); cls.append(g.class_id); grp.append(g.id)
                objs.append({**g.objective, "complete": False, "phase": "approach"})
                eng.append(g.engagement)
                bats.append([{"id": b["id"], "tubes": b["tubes"], "cycle": float(b["cycle_time_s"]),
                              "compatible": list(b.get("compatible_missiles", [])),
                              "magazine": int(b["magazine_capacity"]), "next_ready": 0.0}
                             for b in ((cfg.ship_classes[g.class_id].raw.get("weapons") or {}).get("missile_batteries") or [])]
                            if g.engagement and g.engagement["mode"] == "fire_at_will" else [])
                offs.append(offs_g[k])
                arrive.append((g.arrival["time_s"] + g.arrival["delays"][k], g.arrival["delays"][k]) if g.arrival else (np.nan, 0.0))
                hold.append(g.arrival["time_s"] + g.arrival["delays"][k] + g.arrival["holds"][k] if g.arrival and g.arrival["holds"][k] > 0 else np.nan)
                P.append(slot_pos[k]); V.append(np.array(slot_vel[k], float)); Q.append(quat_between(FORWARD, fwd_g[k]))
        self.ids, self.fac, self.cls, self.grp, self.objs = ids, fac, cls, grp, objs
        self.engage, self.batteries = eng, bats
        self.integrity = np.ones(len(ids))          # 1 = undamaged, 0 = complete structural failure
        self.P, self.V, self.Q = np.array(P).reshape(-1, 3), np.array(V).reshape(-1, 3), np.array(Q).reshape(-1, 4)
        self.offset = np.array(offs).reshape(-1, 3)   # formation slot relative to group centre
        # Ships that start spread along an orbit have no formation offsets. Remember their order and spacing along the
        # group's line so a group coming back to orbit can re-form it (otherwise all ships aim at one point).
        self.slot_d = np.zeros(len(ids))
        for g in set(grp):
            m = [k for k, x in enumerate(grp) if x == g]
            if len(m) > 1:
                lay = self.P[m] - self.P[m].mean(axis=0)
                far = lay[int(np.argmax(np.linalg.norm(lay, axis=1)))]
                if np.linalg.norm(far) > 0:
                    self.slot_d[m] = lay @ (far / np.linalg.norm(far))
        self.A = np.zeros_like(self.P)
        self.thrust_prev = np.zeros_like(self.P)      # last step's thrust acceleration (for path prediction)
        self.amax = np.array([cfg.ship_classes[c].max_accel for c in cls])
        self.rate = np.array([cfg.ship_classes[c].max_rotation_rate for c in cls])
        self.amax0, self.rate0 = self.amax.copy(), self.rate.copy()      # undamaged values; self.amax / self.rate are degraded
        self.fire_f = np.ones(len(ids))
        dmg = cfg.doctrine.get("doctrine", {}).get("damage") or {}
        self.curves = {k: sorted((float(a), float(b)) for a, b in dmg.get(k, [])) for k in ("thrust", "rotation", "fire")}
        self.mode = [None] * len(ids)
        self.mass = np.array([float(cfg.ship_classes[c].raw.get("mass_kg") or np.nan) for c in cls])   # kg (nan = unknown)
        self.reach = np.array([float((self._missile_envelope(c) or {}).get("powered_range_m", 0.0)) for c in cls])
        self.departed = np.zeros(len(ids), bool)      # left the field through the hyper limit (frozen, untargetable)
        self.destroyed = np.zeros(len(ids), bool)     # structurally dead: a drifting hulk (no thrust, steering or fire)
        self.departing = np.zeros(len(ids), bool)     # currently trying to leave; crossing the limit then removes the ship
        # how many times the hits of a reference-mass ship each one takes for the same harm (doctrine toughness_reference_mass_kg)
        ref = self.doc.get("toughness_reference_mass_kg")
        self.toughness = np.ones(len(ids)) if ref is None else np.where(np.isnan(self.mass), 1.0, self.mass / float(ref))
        self.broken_off = np.zeros(len(ids), bool)    # too badly hurt to go on: left its group, running for the hyper limit alone
        self.run_heading = {}                         # ship -> (time planned, heading), for those
        # ships arriving from hyperspace: off the field (held at their arrival state, like a departed ship) until arrive_t
        self.arrive_t, self.arrive_delay = np.array(arrive, float).reshape(-1, 2).T.copy()
        self.pending = ~np.isnan(self.arrive_t)
        self.hold_until = np.array(hold, float)       # an arrived ship drifts (no thrust, no steering) until then; nan: no hold
        self.departed[self.pending] = True
        self.star = next((k for k, b in enumerate(self.cfg.bodies) if b.type == "star" and b.parent is None), None)
        self.anchors = {}
        self.avoid_reason = [None] * len(ids)
        self.adjusted = [set() for _ in ids]

    def emit(self, t, etype, actor, data):
        self.events.append({"t": round(float(t), 6), "type": etype, "actor_id": actor,
                            "event_id": f"evt-{len(self.events) + 1:08d}", "data": data})

    # ------------------------------------------------------------------ navigation
    def _effective_destination(self, i, dest, bp):
        """Push a group destination lying inside a body's exclusion zone out to its boundary.

        Works on the formation centre so every ship in a group agrees on the adjusted point.
        """
        d = dest.copy()
        centre = self.P[i] - self.offset[i]
        for b in range(len(self.excl)):
            off = d - bp[b]
            dist = np.linalg.norm(off)
            limit = self.excl[b] * self.dest_margin
            if dist < limit:
                direction = normalize(off) if dist > 1 else normalize(centre - bp[b])
                d = bp[b] + direction * limit
                key = self.eph.bodies[b].id
                if key not in self.adjusted[i]:
                    self.adjusted[i].add(key)
                    self.pending_adjust.append((i, key, d.copy()))
        return d

    def _navigate(self, i, t, bp, bv, others, grav_i):
        """Return (desired_acceleration, mode, avoidance_reason)."""
        amax, pos, vel = self.amax[i], self.P[i], self.V[i]
        f = rotate(self.Q[i], FORWARD)
        speed = np.linalg.norm(vel)
        angle_to_brake = math.acos(np.clip(np.dot(f, -vel / speed), -1, 1)) if speed > 1e-6 else 0.0
        react = angle_to_brake / self.rate[i]

        # 1. hard safety rules take precedence over the objective
        if self.avoid_on:
            hit = safety.body_conflict(pos, vel, amax, react, bp, bv, self.excl, self.n_seg)
            if hit is not None:
                b, vec = hit
                return (safety.body_avoidance(pos, vel, amax, bp[b], vec), "avoidance",
                        f"body:{self.eph.bodies[b].id}")
            if len(others[0]):
                c = safety.ship_conflict(pos, vel, self.thrust_prev[i], others[0], others[1], others[3], self.min_sep, self.window)
                if c is not None:
                    k, miss, tca = c
                    rel_v = vel - others[1][k]
                    sign = 1.0 if self.ids[i] < others[2][k] else -1.0
                    a_av = safety.ship_avoidance(miss, rel_v, amax, sign)
                    # act at the last responsible moment: other ships may well change course before then
                    need = max(1.5 * self.min_sep - float(np.linalg.norm(miss)), 0.0)
                    turn = math.acos(np.clip(np.dot(f, a_av / amax), -1, 1)) / self.rate[i]
                    if tca <= 2.0 * (math.sqrt(2.0 * need / amax) + turn) + 2.0 * self.dt:
                        return a_av, "avoidance", f"ship:{others[2][k]}"

        # 2. mission behaviour (engage) takes precedence over the objective; the objective resumes when it ends
        beh = self._group_behavior(i)
        if beh is not None:
            cmd = (self._withdraw_command(i, beh) if beh["kind"] == "withdraw"
                   else self._engage_command(i, beh, t, grav_i))
            if cmd is not None:
                return cmd

        # 3. ordinary objective
        obj = self.objs[i]
        otype = obj.get("type")
        if otype == "transit_to_point":
            dest = self._effective_destination(i, np.array(obj["destination_m"], float), bp) + self.offset[i]
            a = guidance.transit_command(pos, vel, dest, amax, self.tau, math.pi / self.rate[i],
                                         self.margin, obj.get("max_speed_m_s"))
            if not obj["complete"] and np.linalg.norm(dest - pos) < self.tol_pos and speed < self.tol_vel:
                obj["complete"] = True
                self.emit(t, "objective_complete", self.ids[i], {"objective": "transit_to_point",
                                                                  "position_m": _r(pos, 3)})
        elif otype == "transit_to_orbit":
            return self._orbit_command(i, t, bp, bv, grav_i)
        elif otype == "transit_to_hyper_limit":
            return self._departure_command(i, t, bp, bv, obj)
        elif otype == "hold_position":
            a = guidance.velocity_tracking(vel, np.zeros(3), self.tau, amax)
            if not obj["complete"] and speed < self.tol_vel:
                obj["complete"] = True
                self.emit(t, "objective_complete", self.ids[i], {"objective": "hold_position",
                                                                  "position_m": _r(pos, 3)})
        else:
            return np.zeros(3), "coast", None
        an = np.linalg.norm(a)
        # small corrections are 'trim' and not reported as maneuvers (avoids event spam on final approach)
        mode = "trim" if an < 0.05 * amax else ("accelerate" if np.dot(a, vel) >= 0 else "brake")
        return a - grav_i, mode, None      # feed-forward: cancel local gravity so ships can hold a position

    def _departure_command(self, i, t, bp, bv, obj):
        """Burn flat out away from the star (or along the objective's fixed heading) until the hyper limit is crossed.

        Nothing has to stop at the limit, so there is no braking curve: the ship turns, then thrusts. Collision and
        exclusion-zone safety (step 1 of _navigate) still takes precedence over this command."""
        self.departing[i] = True
        if self.broken_off[i]:
            d = self._run_heading(i, t, bp, bv)
        elif obj.get("heading") is not None:
            d = np.array(obj["heading"], float)
        else:
            d = normalize(self.P[i] - bp[self.star])
        return d * self.amax[i], "accelerate", None

    def _group_behavior(self, i):
        """What ship i's group is doing instead of its objective (engage / withdraw), or None. Not for a ship that has broken off."""
        return self.mission.behavior.get(self.grp[i]) if self.mission and not self.broken_off[i] else None

    def _break_off(self, i, t):
        """Ship i is too badly hurt to go on (doctrine break_off_integrity): it leaves its group and runs for the hyper limit."""
        if self.broken_off[i] or self.cfg.hyper_limit_m is None or self.star is None or self.objs[i].get("type") == "transit_to_hyper_limit":
            return
        self.broken_off[i] = True
        self.emit(t, "break_off", self.ids[i], {"group": self.grp[i], "integrity": round(float(self.integrity[i]), 6),
                                                "abandoned": self.objs[i].get("type")})
        self.objs[i] = {"type": "transit_to_hyper_limit", "complete": False, "phase": "approach"}

    def _run_heading(self, i, t, bp, bv):
        """Heading for a ship running for the limit alone: the quickest way out that keeps clear of the hostiles its side can
        see, else the quickest way out at all, else straight away from the star. Planned afresh now and then."""
        cfg = self.cfg.doctrine["doctrine"]["escape"]
        old = self.run_heading.get(i)
        if old and t - old[0] < float(cfg["update_interval_s"]) - 1e-9:
            return old[1]
        heads = escape.candidate_headings(int(cfg["ring_headings"]), float(cfg["elevation_deg"]))
        foes = [(p, v, float(self.reach[j]) * float(cfg["envelope_factor"])) for j, p, v in self.sensors.known_others(self.fac[i], t)
                if self.integrity[j] > self.doc["assumed_dead_integrity"]]
        for hostiles in (foes, []):
            res = escape.assess(self.P[i], self.V[i], bp[self.star], self.cfg.hyper_limit_m, float(self.amax[i]), float(self.rate[i]),
                                rotate(self.Q[i], FORWARD), hostiles, heads, float(cfg["sample_step_s"]), float(cfg["max_path_s"]),
                                float(cfg["margin_cap_s"]), bodies=(bp, bv, self.excl * float(cfg.get("body_margin", 1.1))))
            if res["exists"]:
                break
        d = res["heading"] if res["exists"] else normalize(self.P[i] - bp[self.star])
        self.run_heading[i] = (t, d)
        return d

    def _withdraw_command(self, i, beh):
        """Burn flat out along the heading the group's escape assessment chose (it is refreshed while a route exists)."""
        self.departing[i] = True
        return beh["heading"] * self.amax[i], "accelerate", None

    def reset_objective(self, group):
        """Re-establish an orbit objective after the group left it (a sortie, an engagement, a withdrawal that was abandoned)."""
        for i, g in enumerate(self.grp):
            obj = self.objs[i]
            if g == group and obj.get("type") == "transit_to_orbit" and not self.departed[i]:
                obj["complete"], obj["phase"] = False, "approach"
                obj.pop("ready", None)
                obj.pop("ready_t", None)
        for i, g in enumerate(self.grp):
            if g == group and not self.broken_off[i]:
                self.departing[i] = False                  # an abandoned withdrawal must not still count as a departure
        self.anchors = {k: v for k, v in self.anchors.items() if k[0] != group}

    def _check_arrivals(self, t, star_pos):
        """A ship whose arrival time has come drops out of hyperspace at its start state (event hyper_arrival)."""
        arrived = []
        for i in np.nonzero(self.pending & (self.arrive_t <= t + 1e-9))[0]:
            self.pending[i] = False
            self.departed[i] = False
            self.P[i] = self.P[i] + self.V[i] * self.arrive_delay[i]      # a later ship appears in its slot beside the earlier ones
            data = {"group": self.grp[i], "position_m": _r(self.P[i], 1), "velocity_m_s": _r(self.V[i], 3)}
            if star_pos is not None:
                data["distance_from_star_m"] = round(float(np.linalg.norm(self.P[i] - star_pos)), 1)
            if self.cfg.hyper_limit_m is not None:
                data["hyper_limit_m"] = round(self.cfg.hyper_limit_m, 1)
            self.emit(t, "hyper_arrival", self.ids[i], data)
            arrived.append(i)
        if (self.cfg.scenario.get("sensors") or {}).get("hyper_arrivals_anywhere"):
            for i in arrived:
                self.sensors.hyper_footprint(t, i, self.P)

    def _check_departures(self, t, star_pos):
        """A departing ship that has reached the hyper limit leaves the field (event hyper_departure)."""
        limit = self.cfg.hyper_limit_m
        if limit is None or self.star is None:
            return
        for i in np.nonzero(self.departing & ~self.departed)[0]:
            dist = float(np.linalg.norm(self.P[i] - star_pos))
            if dist >= limit:
                self.departed[i] = True
                self.A[i] = 0.0
                self.thrust_prev[i] = 0.0
                self.emit(t, "hyper_departure", self.ids[i], {
                    "position_m": _r(self.P[i], 1), "velocity_m_s": _r(self.V[i], 3),
                    "distance_from_star_m": round(dist, 1), "hyper_limit_m": round(limit, 1)})
                obj = self.objs[i]
                if obj.get("type") == "transit_to_hyper_limit" and not obj["complete"]:
                    obj["complete"] = True
                    self.emit(t, "objective_complete", self.ids[i], {"objective": "transit_to_hyper_limit",
                                                                      "distance_from_star_m": round(dist, 1)})

    def _engage_command(self, i, beh, t, grav_i):
        """Close on the group's target track and hold `standoff_m` from it, at rest relative to it.

        Works in the target's frame (position and velocity relative to the extrapolated track), so it is the same
        braking-curve guidance as a transit, aimed at a point on the line from the target toward the group.
        Ships keep their formation offset, perpendicular to that line. Gravity needs no compensation: target and
        ship fall together, so the relative acceleration is the commanded one (an approximation that is fine
        while the standoff is small compared with the distance to the nearest body)."""
        st = self.sensors.known_target(self.fac[i], beh["target"], t)
        if st is None:
            return None
        tp, tv = st
        centre = self.mission.centre[self.grp[i]][0]
        u = normalize(centre - tp)
        slot = self.offset[i] - np.dot(self.offset[i], u) * u
        rel, w = self.P[i] - tp, self.V[i] - tv
        a = guidance.transit_command(rel, w, u * beh["standoff_m"] + slot, self.amax[i], self.tau,
                                     math.pi / self.rate[i], self.margin)
        an = np.linalg.norm(a)
        mode = "trim" if an < 0.05 * self.amax[i] else ("accelerate" if np.dot(a, w) >= 0 else "brake")
        return a, mode, None

    def _formation(self, i):
        """The ships that ship i manoeuvres with: its group, less hulks, ships that have broken off and ships that have left
        through the hyper limit (nobody waits for those). Ships still due out of hyperspace count: they are coming."""
        return [j for j in range(len(self.ids)) if self.grp[j] == self.grp[i]
                and not self.destroyed[j] and not self.broken_off[j] and (self.pending[j] or not self.departed[j])]

    def _orbit_command(self, i, t, bp, bv, grav_i):
        """Two phases: brake to rest relative to the body at the orbit radius, then burn to circular speed."""
        obj = self.objs[i]
        if obj["complete"]:
            return np.zeros(3), "coast", None                 # in orbit: gravity does the rest
        o = obj["orbit"]
        b = self.eph.index[o["body"]]
        amax, tol = self.amax[i], self.orbit_tol
        rel, w = self.P[i] - bp[b], self.V[i] - bv[b]
        n = orbits.plane_normal(o["inclination_rad"], o["node_rad"])
        u = orbits.capture_direction(rel, n)
        mu = self.eph.mu[b]
        r_orb, rmag = o["radius_m"], float(np.linalg.norm(rel))
        vc = orbits.circular_speed(mu, r_orb)
        mu_others = self.eph.mu.copy(); mu_others[b] = 0.0
        g_frame = gravity(bp[b:b + 1], bp, mu_others * self.grav_mask)[0]   # how the body itself is accelerating
        sma, ecc = self._orbit_elements(rel, w, mu)
        if obj["phase"] == "approach" and not obj.get("ready") and abs(sma - r_orb) < tol["radius"] * r_orb and ecc < tol["ecc"]:
            self._orbit_done(i, t, o, rmag, w, vc, sma, ecc)             # already on the wanted orbit: nothing to fly
            return np.zeros(3), "coast", None
        if obj["phase"] == "approach":
            # The group aims at an anchor point on the orbit sphere, fixed when the group first navigates (so
            # ships do not chase a target that moves with them); each ship keeps its formation offset.
            key = (self.grp[i], o["body"])
            if key not in self.anchors:
                members = self._formation(i)
                mean_rel = np.mean([self.P[j] for j in members], axis=0) - bp[b]
                self.anchors[key] = orbits.capture_direction(mean_rel, n)
            u_c = self.anchors[key]
            if np.linalg.norm(self.offset[i]) > 0:
                slot = self.offset[i] - np.dot(self.offset[i], u_c) * u_c    # keep the offset tangential
            else:                                                            # orbit-start group: spread along the orbit
                slot = self.slot_d[i] * orbits.tangent(n, u_c, 1)
            a = guidance.transit_command(rel, w, u_c * r_orb + slot, amax, self.tau, math.pi / self.rate[i], self.margin)
            if abs(rmag - r_orb) < max(self.tol_pos, 0.5 * tol["radius"] * r_orb) and np.linalg.norm(w) < 0.1 * vc:
                obj["ready"] = True
                obj.setdefault("ready_t", t)
            # the whole group burns together: a ship that started early would drive into its neighbour
            members = self._formation(i)
            # ... but not for ever: a cripple may be an hour behind, so after a while those who are here go without it
            here = [j for j in members if self.objs[j].get("ready") or self.objs[j]["complete"]]
            waited = max([t - self.objs[j]["ready_t"] for j in here if not self.objs[j]["complete"] and "ready_t" in self.objs[j]] or [0.0])
            if len(here) == len(members) or waited >= self.orbit_group_wait:
                for j in here:
                    if self.objs[j]["phase"] == "approach" and not self.objs[j]["complete"]:
                        self.objs[j]["phase"] = "insertion"
                        self.emit(t, "maneuver_command", self.ids[j], {"mode": "orbit_insertion", "body": o["body"]})
            an = np.linalg.norm(a)
            mode = "trim" if an < 0.05 * amax else ("accelerate" if np.dot(a, w) >= 0 else "brake")
            return a - (grav_i - g_frame), mode, None
        v_circ = orbits.circular_speed(mu, max(rmag, 1.0)) * orbits.tangent(n, u, o["direction"])
        v_des = v_circ - u * float(np.clip((rmag - r_orb) / 60.0, -0.1 * vc, 0.1 * vc))      # trim radius toward r_orb
        a = guidance.velocity_tracking(w, v_des, self.tau, amax)
        # done when the orbit we are actually on is close to the wanted one (semi-major axis and eccentricity)
        if abs(sma - r_orb) < tol["radius"] * r_orb and ecc < tol["ecc"]:
            self._orbit_done(i, t, o, rmag, w, vc, sma, ecc)
        return a, "orbit_insertion", None

    @staticmethod
    def _orbit_elements(rel, w, mu):
        """(semi-major axis, eccentricity) of the orbit a body-relative position and velocity are actually on."""
        rmag = float(np.linalg.norm(rel))
        sma = 1.0 / (2.0 / rmag - float(np.dot(w, w)) / mu) if 2.0 / rmag > np.dot(w, w) / mu else float("inf")
        ecc = float(np.linalg.norm(np.cross(w, np.cross(rel, w)) / mu - rel / rmag))
        return sma, ecc

    def _orbit_done(self, i, t, o, rmag, w, vc, sma, ecc):
        self.objs[i]["complete"] = True
        self.emit(t, "objective_complete", self.ids[i], {
            "objective": "transit_to_orbit", "body": o["body"], "radius_m": round(rmag, 3),
            "speed_m_s": round(float(np.linalg.norm(w)), 3), "circular_speed_m_s": round(vc, 3),
            "semi_major_axis_m": round(sma, 3), "eccentricity": round(ecc, 6)})

    def _others_for(self, i, t):
        """Ships this ship may reason about: own faction (truth) + light-delayed tracks of others."""
        pos, vel, acc, ids = [], [], [], []
        for j in range(len(self.ids)):
            if j != i and self.fac[j] == self.fac[i] and not self.departed[j]:
                # Formation slots already guarantee separation within a group, and extrapolating two ships'
                # slightly different thrust axes over minutes produces phantom crossings. So groupmates only
                # count as obstacles once they are actually close.
                if self.grp[j] == self.grp[i] and np.linalg.norm(self.P[j] - self.P[i]) > 1.5 * self.min_sep:
                    continue
                pos.append(self.P[j]); vel.append(self.V[j]); acc.append(self.thrust_prev[j]); ids.append(self.ids[j])
        for j, p, v in self.sensors.known_others(self.fac[i], t):
            pos.append(p); vel.append(v); acc.append(np.zeros(3)); ids.append(self.ids[j])     # other factions' thrust is unknown
        return np.array(pos).reshape(-1, 3), np.array(vel).reshape(-1, 3), ids, np.array(acc).reshape(-1, 3)

    # ------------------------------------------------------------------ main loop
    def run(self, out_dir):
        cfg = self.cfg
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        self.dt = dt = cfg.time_step_s
        n_steps = int(round(cfg.duration_s / dt))
        snap_every = int(round(cfg.snapshot_interval_s / dt))
        stop_at = [x.get("at_s") for x in cfg.terminations if x.get("type") == "scripted_stop"]
        all_complete = any(x.get("type") == "all_objectives_complete" for x in cfg.terminations)
        # linger_s: keep going this long after everything has settled, so the ending can be watched (ships in their
        # orbits, not a cut on the second the last one arrives). If something stirs in that time the wait starts over.
        linger = max([float(x.get("linger_s") or 0.0) for x in cfg.terminations if x.get("type") == "all_objectives_complete"] or [0.0])
        settled_at = None
        nships = len(self.ids)
        hist = History(n_steps, nships, dt, self.P, self.V)
        interval = cfg.sim["simulation"]["sensors"]["observation_interval_s"]
        obs_every = max(1, int(round(interval / dt)))
        sens_cfg = cfg.sim["simulation"]["sensors"]
        det_km = (cfg.scenario.get("sensors") or {}).get("detection_range_km", sens_cfg.get("detection_range_km"))
        self.sensors = SensorNet(hist, self.ids, self.fac, cfg.factions, interval, self.emit,
                                 detection_range_m=None if det_km is None else float(det_km) * 1000.0,
                                 lose_range_factor=float(sens_cfg.get("lose_range_factor", 1.2)))
        self.sensors.departed = self.departed
        self.sensors.destroyed = self.destroyed
        missions = {g.id: g.mission for g in cfg.groups if g.mission and g.mission["reactions"]}
        self.mission = MissionControl(self, missions, cfg.doctrine["doctrine"]["contact"], cfg.doctrine["doctrine"]["escape"],
                                      self.doc["assumed_dead_integrity"], self.emit) if missions else None
        bmu = self.eph.mu * self.grav_mask
        self.pending_adjust = []
        state_f = open(out_dir / "state.jsonl", "w")
        missile_f = open(out_dir / "missiles.jsonl", "w")
        missile_every = max(1, int(round(cfg.sim["simulation"]["output"]["missile_output_interval_s"] / dt)))
        t_end = 0.0
        next_bodies, grav = None, None
        try:
            for step in range(n_steps + 1):
                t = step * dt
                t_end = t
                bp, bv = next_bodies if next_bodies is not None else self.eph.at(t)
                if self.pending.any():
                    self._check_arrivals(t, None if self.star is None else bp[self.star])
                hist.record(step, self.P, self.V)
                if nships and (step % obs_every == 0 or len(self.swarm)):     # missiles need fresh tracks every step
                    self.sensors.update(t, self.P, emit_events=(step % obs_every == 0))
                terminate = (step == n_steps) or any(s is not None and t >= s for s in stop_at)
                if all_complete:
                    active = [o for i, o in enumerate(self.objs) if not self.destroyed[i] and not self.departed[i] and o.get("type") in ("transit_to_point", "hold_position", "transit_to_orbit",
                                                                  "transit_to_hyper_limit")]
                    busy = {g for g, b in self.mission.behavior.items()} if self.mission else set()    # engaging / withdrawing
                    settled = all(o["complete"] and self.grp[i] not in busy for i, o in enumerate(self.objs) if o in active)
                    if bool(active) and settled and not self.pending.any():                              # not while ships are still due
                        settled_at = t if settled_at is None else settled_at
                        terminate = terminate or t - settled_at >= linger
                    else:
                        settled_at = None
                if step % snap_every == 0 or terminate:
                    state_f.write(json.dumps(self._snapshot(t, bp, bv), separators=(",", ":")) + "\n")
                if terminate:
                    break

                # decisions
                if self.mission:
                    self.mission.update(t, bp, bv)
                thrust = np.zeros_like(self.P)
                if grav is None:
                    grav = gravity(self.P, bp, bmu)
                for i in range(nships):
                    if self.departed[i] or self.destroyed[i]:
                        continue                                   # departed: frozen; destroyed: ballistic hulk
                    if not np.isnan(self.hold_until[i]):
                        if t < self.hold_until[i] - 1e-9:
                            continue                               # just out of hyperspace: drifting, drive not yet pushing
                        self.hold_until[i] = np.nan
                        self.emit(t, "under_way", self.ids[i], {"group": self.grp[i], "position_m": _r(self.P[i], 1), "velocity_m_s": _r(self.V[i], 3)})
                    a_cmd, mode, reason = self._navigate(i, t, bp, bv, self._others_for(i, t), grav[i])
                    while self.pending_adjust:
                        k, body, d = self.pending_adjust.pop(0)
                        self.emit(t, "maneuver_command", self.ids[k],
                                  {"mode": "destination_adjusted", "reason": f"inside exclusion zone of {body}",
                                   "destination_m": _r(d, 3)})
                    if reason != self.avoid_reason[i]:
                        if reason:
                            self.emit(t, "avoidance_maneuver", self.ids[i], {"reason": reason})
                        self.avoid_reason[i] = reason
                    if mode not in ("avoidance", "trim") and mode != self.mode[i]:
                        self.emit(t, "maneuver_command", self.ids[i],
                                  {"mode": mode, "objective": (self._group_behavior(i) or {}).get("kind", self.objs[i].get("type"))})
                    if mode not in ("avoidance", "trim"):
                        self.mode[i] = mode
                    an = float(np.linalg.norm(a_cmd))
                    if an > self.amax[i]:                       # class acceleration limit is a hard rule
                        a_cmd = a_cmd / an * self.amax[i]; an = self.amax[i]
                    if an > 1e-9:
                        # orientation first: slew toward the requested thrust direction, thrust only when aligned
                        q, remaining = slew_toward(self.Q[i], a_cmd / an, self.rate[i] * dt)
                        self.Q[i] = q
                        f = rotate(q, FORWARD)
                        if remaining <= self.align_tol:
                            thrust[i] = f * max(float(np.dot(a_cmd, f)), 0.0)

                self._fire(t)
                if len(self.swarm):
                    if step % missile_every == 0:
                        missile_f.write(json.dumps({"t": round(t, 6), "missiles": self.swarm.snapshot()}, separators=(",", ":")) + "\n")
                    mthrust = self.swarm.thrust(t, lambda fac, j: self.sensors.known_target(fac, j, t))
                    a_ship = thrust + grav
                    det, burnouts, expired = self.swarm.advance(t, dt, mthrust, self.P, self.V, a_ship, self.fac,
                                                                ~self.departed)
                    self._resolve_missile_events(det, burnouts, expired)

                # integrate (constant acceleration over the step)
                # velocity Verlet: gravity is re-evaluated at the new positions and body ephemeris time
                self.thrust_prev = thrust
                a_old = thrust + grav
                P_new = self.P + self.V * dt + 0.5 * a_old * dt * dt
                next_bodies = self.eph.at(t + dt)
                grav = gravity(P_new, next_bodies[0], bmu)
                self.A = thrust + grav
                self.A[self.departed] = 0.0
                V_new = self.V + 0.5 * (a_old + self.A) * dt
                P_new[self.departed] = self.P[self.departed]          # departed ships stay where they left
                V_new[self.departed] = self.V[self.departed]
                self.V, self.P = V_new, P_new
                if self.departing.any() and self.star is not None:
                    self._check_departures(t + dt, next_bodies[0][self.star])
        finally:
            state_f.close()
            missile_f.close()
        self._write_outputs(out_dir, t_end, n_steps)
        return out_dir

    # ------------------------------------------------------------------ output
    def _snapshot(self, t, bp, bv):
        objs = []
        for i, b in enumerate(self.eph.bodies):
            objs.append({"id": b.id, "kind": "body", "position_m": _r(bp[i], 1), "velocity_m_s": _r(bv[i], 6)})
        for i, sid in enumerate(self.ids):
            objs.append({"id": sid, "kind": "ship", "position_m": _r(self.P[i], 3),
                         "velocity_m_s": _r(self.V[i], 6), "acceleration_m_s2": _r(self.A[i], 6),
                         "orientation_xyzw": _r(self.Q[i], 9), "integrity": round(float(self.integrity[i]), 6),
                         **({"departed": True} if self.departed[i] else {}),
                         **({"pending": True} if self.pending[i] else {}),
                         **({"destroyed": True} if self.destroyed[i] else {})})
        row = {"t": round(t, 6), "objects": objs}
        tracks = {}
        for f, tr in self.sensors.tracks.items():
            if tr:
                tracks[f] = [{"id": x["id"], "observed_t": round(x["observed_t"], 6),
                              "position_m": _r(x["position_m"], 3), "velocity_m_s": _r(x["velocity_m_s"], 6)}
                             for x in tr.values()]
        if tracks:
            row["tracks"] = tracks
        return row

    def _fire(self, t):
        """fire_at_will: each ready battery fires a salvo at the nearest hostile track inside its reach."""
        for i, eng in enumerate(self.engage):
            if not eng or eng["mode"] != "fire_at_will" or self.departed[i] or self.destroyed[i]:
                continue
            tracks = None
            for bat in self.batteries[i]:
                if bat["magazine"] <= 0 or t < bat["next_ready"] - 1e-9 or eng["missile"] not in bat["compatible"]:
                    continue
                spec = self.missile_specs[eng["missile"]]
                reach = 0.5 * spec["acceleration_g"] * G0 * spec["powered_duration_s"] ** 2 * self.doc["fire_range_fraction"]
                if tracks is None:
                    tracks = self.sensors.known_others(self.fac[i], t)
                best = None
                primary = self.mission.engage_target(self.grp[i]) if self.mission else None
                for j, p, _v in tracks:
                    d = float(np.linalg.norm(p - self.P[i]))
                    if d > reach or self.integrity[j] <= self.doc["assumed_dead_integrity"]:
                        continue
                    aimed = sum(1 for f, tg in zip(self.swarm.faction, self.swarm.target) if f == self.fac[i] and tg == j)
                    enough = aimed >= self.doc["max_missiles_in_flight_per_target"] * self.toughness[j]
                    key = (j != primary, d)                     # the group's primary target first, then nearest
                    if not enough and (best is None or key < best[2]):
                        best = (d, j, key)
                if best is None:
                    continue
                f = float(self.fire_f[i])                       # damaged ships fire from fewer tubes
                n = min(math.ceil(min(eng["salvo_size"] or bat["tubes"], bat["tubes"]) * f), bat["magazine"])
                for _ in range(n):
                    mid = self.swarm.launch(t, self.ids[i], self.fac[i], i, best[1], self.P[i], self.V[i],
                                            eng["missile"], spec, self.doc["ballistic_expiry_s"])
                    self.stats["launched"] += 1
                    self.emit(t, "missile_launch", self.ids[i], {
                        "missile_id": mid, "missile_class": eng["missile"], "battery_id": bat["id"],
                        "target_id": self.ids[best[1]], "track_range_m": round(best[0], 1)})
                bat["magazine"] -= n
                bat["next_ready"] = t + max(bat["cycle"], float(self.doc["salvo_interval_s"]))

    def capability(self, kind, integrity):
        """Fraction (0-1) of a capability a ship keeps at this hull integrity, from the doctrine.damage curves."""
        c = self.curves.get(kind)
        if not c:
            return 1.0
        return float(np.interp(integrity, [a for a, _ in c], [b for _, b in c]))

    def _apply_damage(self, k):
        """Re-derive ship k's degraded limits from its integrity (called whenever it is hit)."""
        x = float(self.integrity[k])
        self.amax[k] = self.amax0[k] * self.capability("thrust", x)
        self.rate[k] = self.rate0[k] * self.capability("rotation", x)
        self.fire_f[k] = self.capability("fire", x)

    def _resolve_missile_events(self, det, burnouts, expired):
        for b in burnouts:
            self.stats["burned_out"] += 1
            self.emit(b["t"], "missile_burnout", b["missile_id"], {"launcher_id": b["launcher_id"]})
        for d in det:
            k = d["ship_index"]
            before = float(self.integrity[k])
            damage = 1.0 - (1.0 - d["damage"]) ** (1.0 / self.toughness[k])     # n x as tough: n such hits do what one would
            self.integrity[k] = before * (1.0 - damage)
            self._apply_damage(k)
            self.stats["detonated"] += 1
            self.emit(d["t"], "detonation", d["missile_id"], {
                "launcher_id": d["launcher_id"], "target_id": self.ids[k], "range_m": round(d["range_m"], 3),
                "damage": round(damage, 6), "integrity_before": round(before, 6),
                "integrity_after": round(float(self.integrity[k]), 6), "position_m": _r(d["position_m"], 1),
                "missile_class": d["missile_class"]})
            if not self.destroyed[k] and self.integrity[k] <= self.doc["destroyed_integrity"]:
                self.destroyed[k] = True
                self.emit(d["t"], "ship_destroyed", self.ids[k], {
                    "integrity": round(float(self.integrity[k]), 6), "by_launcher": d["launcher_id"]})
            elif not self.destroyed[k] and self.integrity[k] <= self.doc.get("break_off_integrity", 0.0):
                self._break_off(k, d["t"])
        for e in expired:
            self.stats["expired"] += 1
            self.emit(e["t"], "missile_expired", e["missile_id"], {"launcher_id": e["launcher_id"]})

    def _missile_envelope(self, class_id):
        """Powered-flight reach of the best compatible missile, from configured values only (None if unresolved).

        range = 1/2 a t^2 from rest relative to the launcher; missiles then coast, so this is the powered
        envelope, not a maximum range.
        """
        best = None
        raw = self.cfg.ship_classes[class_id].raw
        for bat in (raw.get("weapons") or {}).get("missile_batteries", []) or []:
            for name in bat.get("compatible_missiles", []):
                m = (self.cfg.missile_classes.get("missiles") or {}).get(name) or {}
                g, tb = m.get("acceleration_g"), m.get("powered_duration_s")
                if g is None or tb is None:
                    continue
                a = g * G0
                env = {"missile": name, "acceleration_g": g, "powered_duration_s": tb,
                       "powered_range_m": 0.5 * a * tb * tb, "burnout_speed_m_s": a * tb}
                if best is None or env["powered_range_m"] > best["powered_range_m"]:
                    best = env
        return best

    def _write_outputs(self, out_dir, t_end, n_steps):
        cfg = self.cfg
        with open(out_dir / "events.jsonl", "w") as f:
            for e in self.events:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")
        objects = [{"id": b.id, "kind": "body", "type": b.type, "parent": b.parent, "radius_m": b.radius_m,
                    "mu_m3_s2": b.mu,
                    "exclusion_radius_m": b.radius_m + b.clearance_m}
                   for b in self.eph.bodies]
        for i, sid in enumerate(self.ids):
            objects.append({"id": sid, "kind": "ship", "faction": self.fac[i], "class": self.cls[i],
                            "group": self.grp[i], "max_acceleration_m_s2": self.amax[i],
                            "missile_envelope": self._missile_envelope(self.cls[i])})
        meta = {
            "simulator_version": __version__,
            "scenario_id": cfg.scenario["id"],
            "system": cfg.scenario["system"],
            "random_seed": cfg.seed,
            "orbital_phase_strategy": cfg.phase_strategy,
            "orbital_mean_anomaly_rad": self.eph.phases,
            "units": {"position": "m", "velocity": "m/s", "acceleration": "m/s^2", "time": "s", "angle": "rad",
                      "orientation": "quaternion xyzw, body-forward = +x"},
            "time_step_s": cfg.time_step_s,
            "snapshot_interval_s": cfg.snapshot_interval_s,
            "start_time_s": cfg.start_time_s,
            "end_time_s": cfg.start_time_s + t_end,
            "elapsed_s": t_end,
            "steps": int(round(t_end / cfg.time_step_s)),
            "min_ship_separation_m": self.min_sep,
            "factions": cfg.factions,
            "hyper_limit_m": cfg.hyper_limit_m,
            "orbits": [{"group": g.id, "body": (g.orbit or g.objective.get("orbit"))["body"],
                        "radius_m": (g.orbit or g.objective.get("orbit"))["radius_m"]}
                       for g in cfg.groups if g.orbit or g.objective.get("orbit")],
            "objects": objects,
            "source_file_sha256": cfg.file_hashes,
            "code_sha256": code_hash(),
            "warnings": cfg.warnings,
            "event_count": len(self.events),
            "missiles": dict(self.stats),
            "missile_output_interval_s": cfg.sim["simulation"]["output"]["missile_output_interval_s"],
            "final_integrity": {sid: round(float(self.integrity[i]), 6) for i, sid in enumerate(self.ids)},
        }
        with open(out_dir / "metadata.json", "w") as f:
            json.dump(meta, f, indent=2)
            f.write("\n")
