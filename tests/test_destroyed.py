import tempfile
import unittest
from pathlib import Path

import numpy as np

from simulator.config import load_config
from simulator.engine import Simulation

from .helpers import REPO, unit, write_scenario
from .test_core import states
from .test_hyper import ship


class Hulk(unittest.TestCase):
    def test_destroyed_ship_drifts_on_its_momentum(self):
        far = (5.0e10, 0, 0)
        with tempfile.TemporaryDirectory() as d:
            units = [unit("dead", "red", pos=far, vel=(2000, 0, 0), objective={"type": "transit_to_point", "destination_km": [1e7, 1e7, 0]}),
                     unit("live", "blue", pos=(0, 5.0e10, 0), vel=(2000, 0, 0), objective={"type": "transit_to_point", "destination_km": [1e7, 1e7, 0]})]
            cfg = load_config(write_scenario(d, scenario={"duration_s": 300}, units=units), REPO)
            sim = Simulation(cfg)
            sim.destroyed[0] = True
            out = Path(d) / "o"
            sim.run(out)
            rows = states(out)
            dead0, dead1 = ship(rows[0], sim.ids[0]), ship(rows[-1], sim.ids[0])
            live1 = ship(rows[-1], sim.ids[1])
            self.assertTrue(np.allclose(dead0["velocity_m_s"], dead1["velocity_m_s"], rtol=1e-3))   # no thrust: only gravity acts
            self.assertTrue(dead1.get("destroyed"))
            self.assertGreater(np.linalg.norm(np.array(live1["velocity_m_s"]) - [2.0e6, 0, 0]), 1.0e5)   # live ship manoeuvres

    def test_survivors_make_orbit_without_waiting_for_a_hulk(self):
        def settled(formation=None):
            with tempfile.TemporaryDirectory() as d:
                units = [unit("r", "red", count=2, pos=(147.4e6, 0, 0), vel=(0, 30, 0), objective={"type": "transit_to_orbit", "body": "earth", "altitude_km": 20000})]
                cfg = load_config(write_scenario(d, scenario={"duration_s": 2400, "orbital_phase_deg": {"earth": 0}}, units=units), REPO)
                sim = Simulation(cfg)
                sim.destroyed[0] = True
                sim.orbit_group_wait = np.inf
                if formation:
                    sim._formation = formation
                sim.run(Path(d) / "o")
                return sim.objs[1]["complete"]
        self.assertTrue(settled())
        self.assertFalse(settled(lambda i: [0, 1]))               # counting the hulk, the survivor would wait for ever

    def test_ships_in_place_wait_only_so_long_for_a_straggler(self):
        with tempfile.TemporaryDirectory() as d:
            units = [unit("r", "red", count=2, pos=(147.4e6, 0, 0), vel=(0, 30, 0), objective={"type": "transit_to_orbit", "body": "earth", "altitude_km": 20000})]
            cfg = load_config(write_scenario(d, scenario={"duration_s": 2700, "orbital_phase_deg": {"earth": 0}}, units=units), REPO)
            sim = Simulation(cfg)
            sim.amax[0] = sim.amax0[0] = 1.0                       # alive, but going nowhere
            sim.orbit_group_wait = 300.0
            sim.run(Path(d) / "o")
            self.assertTrue(sim.objs[1]["complete"])
            self.assertFalse(sim.objs[0]["complete"])


class BreakOff(unittest.TestCase):
    def test_a_crippled_ship_leaves_its_group_and_runs_for_the_limit(self):
        hit = lambda t: {"ship_index": 0, "damage": 0.8, "t": t, "missile_id": "m", "launcher_id": "x", "range_m": 200.0,
                         "position_m": np.zeros(3), "missile_class": "standard_nuclear"}
        for floor, leaves in ((0.3, True), (0.0, False)):
            with tempfile.TemporaryDirectory() as d:
                orders = {"type": "transit_to_point", "destination_km": [3.7e8, 0, 0]}
                cfg = load_config(write_scenario(d, scenario={"duration_s": 1500}, units=[unit("r", "red", count=2, pos=(3.79e8, 0, 0), objective=orders)]), REPO)
                sim = Simulation(cfg)
                sim.doc["break_off_integrity"] = floor
                emit, log = sim.emit, []
                def spy(t, kind, actor, data, emit=emit, sim=sim, log=log):
                    log.append((t, kind, actor))
                    emit(t, kind, actor, data)
                sim.emit = spy
                struck = []
                def strike(t, sim=sim, struck=struck):              # stands in for fire control: one hard hit at t = 5 s
                    if t >= 5 and not struck:
                        struck.append(t)
                        sim._resolve_missile_events([hit(t)], [], [])
                sim._fire = strike
                sim.run(Path(d) / "o")
                self.assertEqual([a for _, k, a in log if k == "break_off"], [sim.ids[0]] if leaves else [])
                self.assertEqual(bool(sim.departed[0]), leaves)
                self.assertFalse(sim.departed[1])                  # its sound groupmate carries on
                self.assertEqual(sim.objs[1]["type"], "transit_to_point")


class PartialDamage(unittest.TestCase):
    def _sim(self, d, integrity):
        units = [unit("a", "red", pos=(5.0e10, 0, 0), vel=(0, 0, 0), objective={"type": "transit_to_point", "destination_km": [1e9, 0, 0]})]
        cfg = load_config(write_scenario(d, scenario={"duration_s": 120}, units=units), REPO)
        sim = Simulation(cfg)
        sim.integrity[0] = integrity
        sim._apply_damage(0)
        return sim

    def test_curves_scale_the_limits(self):
        with tempfile.TemporaryDirectory() as d:
            sim = self._sim(d, 1.0)
            self.assertAlmostEqual(sim.capability("thrust", 1.0), 1.0)
            self.assertAlmostEqual(sim.capability("thrust", 0.3), 0.5)
            self.assertAlmostEqual(sim.capability("thrust", 0.45), 0.675)       # linear between points
            self.assertAlmostEqual(sim.capability("thrust", 0.0), 0.1)           # end values hold outside the range
            full = sim.amax0[0]
            dam = self._sim(d, 0.3)
            self.assertAlmostEqual(dam.amax[0], 0.5 * full)
            self.assertLess(dam.rate[0], dam.rate0[0])
            self.assertLess(dam.fire_f[0], 1.0)

    def test_a_damaged_ship_accelerates_less(self):
        speeds = []
        for integ in (1.0, 0.3):
            with tempfile.TemporaryDirectory() as d:
                sim = self._sim(d, integ)
                out = Path(d) / "o"
                sim.run(out)
                row = states(out)[-1]
                speeds.append(float(np.linalg.norm(ship(row, sim.ids[0])["velocity_m_s"])))
        self.assertLess(speeds[1], 0.7 * speeds[0])
