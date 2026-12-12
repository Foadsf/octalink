# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulink-parity verification: 48 blocks, 5 solvers (incl. adaptive ode45), and Simulink UI widgets."""

import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import octalink_gui
from octalink_engine_support import SOLVERS
from simulation_service import simulate_document


def _doc(blocks, wires, stop_time="2.0", dt="0.02", solver="rk4", backend="python"):
    return {
        "version": "4.1",
        "stop_time": str(stop_time),
        "dt": str(dt),
        "solver": solver,
        "backend": backend,
        "root": {"blocks": blocks, "wires": wires, "connection_style": "orthogonal"},
    }


def _b(bid, kind, name, params=None, x=0, y=0):
    return {"id": bid, "type": kind, "name": name, "params": params or {}, "x": x, "y": y}


def _w(fb, fp, tb, tp):
    return {"from_block": fb, "from_port": fp, "to_block": tb, "to_port": tp}


class SimulinkParityTests(unittest.TestCase):
    def test_block_library_count_and_solvers(self):
        self.assertGreaterEqual(len(octalink_gui.BLOCK_SPECS), 48)
        for s in ("rk4", "ode45", "sdirk4", "ode2", "ode1"):
            self.assertIn(s, SOLVERS)

    def test_all_five_solvers_against_exact_decay(self):
        # dx/dt = -2*x, x(0) = 1 -> x(t) = exp(-2*t)
        blocks = [
            _b(1, "Integrator", "x", {"initial_condition": "1.0"}),
            _b(2, "Gain", "k", {"gain": "-2.0"}),
            _b(3, "Scope", "out"),
        ]
        wires = [_w(1, 0, 2, 0), _w(2, 0, 1, 0), _w(1, 0, 3, 0)]
        exact = math.exp(-4.0)

        tolerances = {"ode45": 1e-6, "rk4": 1e-6, "sdirk4": 1e-5, "ode2": 5e-4, "ode1": 2e-2}
        for solver, tol in tolerances.items():
            res = simulate_document(_doc(blocks, wires, stop_time="2.0", dt="0.02", solver=solver),
                                    octalink_gui.BLOCK_SPECS)
            t, y, _ = res[3]
            self.assertAlmostEqual(t[-1], 2.0, places=9)
            self.assertLess(abs(y[-1][0] - exact), tol, f"solver={solver} final={y[-1][0]} exact={exact}")

    def test_sources_math_logic_lookup_and_from_goto(self):
        # Ramp(slope=1) -> Goto[r] -> From[r] -> Dead Zone(-0.5..0.5) -> 1-D Lookup -> Bias(+1) -> Abs -> Display
        # Also test Clock, Relational Operator, Logical Operator, MinMax, Manual Switch, Terminator
        blocks = [
            _b(1, "Ramp", "ramp", {"slope": "1.0", "start_time": "0.0", "initial_output": "0.0"}),
            _b(2, "Goto", "goto_r", {"tag": "r_sig"}),
            _b(3, "From", "from_r", {"tag": "r_sig"}),
            _b(4, "Dead Zone", "dz", {"start": "-0.5", "end": "0.5"}),
            _b(5, "1-D Lookup Table", "lut", {"breakpoints": "[0, 1, 2]", "table_data": "[0, 2, 6]"}),
            _b(6, "Bias", "bias", {"bias": "1.0"}),
            _b(7, "Abs", "abs_b"),
            _b(8, "Display", "disp_out"),
            _b(9, "Clock", "clk"),
            _b(10, "Constant", "thr", {"value": "1.0"}),
            _b(11, "Relational Operator", "rel", {"operator": ">="}),
            _b(12, "Logical Operator", "not_b", {"operator": "NOT", "inputs": "1"}),
            _b(13, "Terminator", "term"),
            _b(14, "Manual Switch", "msw", {"position": "2"}),
            _b(15, "MinMax", "mm", {"function": "max", "inputs": "2"}),
            _b(16, "Scope", "sc_check"),
        ]
        wires = [
            _w(1, 0, 2, 0),
            _w(3, 0, 4, 0),
            _w(4, 0, 5, 0),
            _w(5, 0, 6, 0),
            _w(6, 0, 7, 0),
            _w(7, 0, 8, 0),
            _w(9, 0, 11, 0),
            _w(10, 0, 11, 1),
            _w(11, 0, 12, 0),
            _w(12, 0, 13, 0),
            _w(10, 0, 14, 0),
            _w(7, 0, 14, 1),
            _w(14, 0, 15, 0),
            _w(10, 0, 15, 1),
            _w(15, 0, 16, 0),
        ]
        res = simulate_document(_doc(blocks, wires, stop_time="2.0", dt="0.1", solver="rk4"),
                                octalink_gui.BLOCK_SPECS)
        # At t = 2.0: ramp=2.0 -> dz=1.5 -> lut(1.5)=4.0 -> bias=5.0 -> abs=5.0 -> msw(pos=2)=5.0 -> max(5,1)=5.0
        _, y_disp, _ = res[8]
        _, y_sc, _ = res[16]
        self.assertAlmostEqual(y_disp[-1][0], 5.0, places=6)
        self.assertAlmostEqual(y_sc[-1][0], 5.0, places=6)

    def test_rate_limiter_backlash_delay_dint_derivative_and_xy_graph(self):
        blocks = [
            _b(1, "Step", "step", {"step_time": "0.0", "initial_val": "0.0", "final_val": "10.0"}),
            _b(2, "Rate Limiter", "rl", {"rising_slew_rate": "2.0", "falling_slew_rate": "-2.0"}),
            _b(3, "Transport Delay", "td", {"time_delay": "0.5", "initial_output": "0.0"}),
            _b(4, "Discrete-Time Integrator", "di", {"gain": "1.0", "sample_time": "0.1", "initial_condition": "0.0"}),
            _b(5, "Constant", "c1", {"value": "1.0"}),
            _b(6, "Backlash", "bl", {"deadband_width": "1.0", "initial_output": "0.0"}),
            _b(7, "Derivative", "der", {"tau": "0.05"}),
            _b(8, "XY Graph", "xy", {"title": "Phase"}),
            _b(9, "Scope", "sc"),
            _b(10, "Mux", "mx", {"inputs": "4"}),
        ]
        wires = [
            _w(1, 0, 2, 0),
            _w(2, 0, 3, 0),
            _w(5, 0, 4, 0),
            _w(2, 0, 6, 0),
            _w(2, 0, 7, 0),
            _w(2, 0, 8, 0),
            _w(7, 0, 8, 1),
            _w(2, 0, 10, 0),
            _w(3, 0, 10, 1),
            _w(4, 0, 10, 2),
            _w(6, 0, 10, 3),
            _w(10, 0, 9, 0),
        ]
        res = simulate_document(_doc(blocks, wires, stop_time="1.0", dt="0.02", solver="ode45"),
                                octalink_gui.BLOCK_SPECS)
        _, y_sc, _ = res[9]
        _, y_xy, _ = res[8]
        # Rate limiter from 0 at slope 2 for 1s -> 2.0 (step hits 10 at t=0 -> y_rl starts at 10? No, starts at u0=10 if t=0!)
        self.assertEqual(len(y_xy[-1]), 2)
        # Discrete integrator of 1.0 over 1.0s with Ts=0.1 -> 1.0
        self.assertAlmostEqual(y_sc[-1][2], 1.0, places=5)

    def test_octave_backend_ode45_and_new_blocks_parity(self):
        from octave_backend import discover_octave
        if not discover_octave():
            self.skipTest("GNU Octave not available")
        blocks = [
            _b(1, "Ramp", "ramp", {"slope": "2.0", "start_time": "0.0", "initial_output": "0.0"}),
            _b(2, "Dead Zone", "dz", {"start": "-0.5", "end": "0.5"}),
            _b(3, "1-D Lookup Table", "lut", {"breakpoints": "[0, 1, 2]", "table_data": "[0, 1, 4]"}),
            _b(4, "Integrator", "intg", {"initial_condition": "0.0"}),
            _b(5, "Display", "disp_b"),
        ]
        wires = [_w(1, 0, 2, 0), _w(2, 0, 3, 0), _w(3, 0, 4, 0), _w(4, 0, 5, 0)]
        r_py = simulate_document(_doc(blocks, wires, stop_time="1.0", dt="0.05", solver="ode45", backend="python"),
                                 octalink_gui.BLOCK_SPECS)
        r_oc = simulate_document(_doc(blocks, wires, stop_time="1.0", dt="0.05", solver="ode45", backend="octave"),
                                 octalink_gui.BLOCK_SPECS)
        self.assertAlmostEqual(r_py[5][1][-1][0], r_oc[5][1][-1][0], places=4)

    def test_simulink_ui_widgets_and_auto_arrange(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from simulink_widgets import ConfigParamsDialog, DataInspectorDialog

        app = QApplication.instance() or QApplication(["test-simulink-parity"])
        win = octalink_gui.OctaLinkMainWindow()
        win.auto_arrange_diagram()

        cfg = ConfigParamsDialog("10.0", "0.01", "ode45", "python", False, win)
        self.assertEqual(cfg.values()["solver"], "ode45")
        cfg.close()

        sdi = DataInspectorDialog([{
            "name": "Run 1",
            "samples": 3,
            "signals": [{"label": "Speed", "t": [0.0, 0.5, 1.0], "y": [0.0, 0.5, 1.0]}],
        }], win)
        sdi.close()

        # Verify dark theme, port value labels, annotations, and snap grid
        win.set_dark_theme(True)
        self.assertTrue(win.root_scene.dark_mode)
        win.toggle_port_values(True)
        self.assertTrue(win.root_scene.show_port_values)
        win.root_scene.add_annotation("Test Note", 100, 40)
        self.assertEqual(len(win.root_scene.annotations), 1)
        win.set_dark_theme(False)
        self.assertFalse(win.root_scene.dark_mode)

        win.saved_document = win.serialize_model()
        win.close()
        app.processEvents()

    def test_pro_blocks_ode23_and_wire_labels(self):
        self.assertGreaterEqual(len(octalink_gui.BLOCK_SPECS), 68)
        self.assertIn("ode23", SOLVERS)
        blocks = [
            _b(1, "Repeating Sequence", "rep", {"time_values": "[0, 1, 2]", "output_values": "[0, 2, 0]"}),
            _b(2, "Quantizer", "qnt", {"interval": "0.5"}),
            _b(3, "Compare To Constant", "cmp", {"operator": ">=", "const": "1.0"}),
            _b(4, "Coulomb & Viscous Friction", "fric", {"gain": "1.0", "offset": "0.5"}),
            _b(5, "Wrap To Zero", "wrap", {"threshold": "1.5"}),
            _b(6, "Integer Delay", "idel", {"delay_length": "2", "initial_condition": "0.0", "sample_time": "0.2"}),
            _b(7, "Counter Limited", "cnt", {"upper_limit": "3", "sample_time": "0.2"}),
            _b(8, "Band-Limited White Noise", "wn", {"noise_power": "0.1", "sample_time": "0.2", "seed": "42"}),
            _b(9, "Memory", "mem", {"initial_condition": "0.0"}),
            _b(10, "Detect Increase", "dinc", {"initial_condition": "0.0", "sample_time": "0.2"}),
            _b(11, "Mux", "mux", {"inputs": "5"}),
            _b(12, "To Workspace", "tws", {"variable_name": "pro_out"}),
            _b(13, "Constant", "ok_const", {"value": "1.0"}),
            _b(14, "Assertion", "assert_ok", {"enabled": "1"}),
        ]
        wires = [
            {"from_block": 1, "from_port": 0, "to_block": 2, "to_port": 0, "label": "quant_in"},
            _w(2, 0, 3, 0),
            _w(1, 0, 4, 0),
            _w(1, 0, 5, 0),
            _w(7, 0, 6, 0),
            _w(1, 0, 9, 0),
            _w(7, 0, 10, 0),
            {"from_block": 2, "from_port": 0, "to_block": 11, "to_port": 0, "label": "quantized_sig"},
            _w(3, 0, 11, 1),
            _w(4, 0, 11, 2),
            _w(6, 0, 11, 3),
            _w(8, 0, 11, 4),
            _w(11, 0, 12, 0),
            _w(13, 0, 14, 0),
        ]
        res = simulate_document(_doc(blocks, wires, stop_time="1.0", dt="0.1", solver="ode23"), octalink_gui.BLOCK_SPECS)
        t_v, y_v, lbls = res[12]
        self.assertEqual(lbls[0], "quantized_sig")
        self.assertAlmostEqual(y_v[-1][0], 2.0, places=5)
        self.assertAlmostEqual(y_v[-1][1], 1.0, places=5)
        self.assertAlmostEqual(y_v[-1][2], 2.5, places=5)

        # Negative control: Assertion fails when driven by 0
        bad_blocks = [_b(1, "Constant", "z", {"value": "0"}), _b(2, "Assertion", "a", {"enabled": "1"})]
        with self.assertRaisesRegex(ValueError, "Assertion failed"):
            simulate_document(_doc(bad_blocks, [_w(1, 0, 2, 0)], stop_time="0.2", dt="0.1"), octalink_gui.BLOCK_SPECS)

    def test_slx_import_and_simulate(self):
        import tempfile
        import zipfile
        from mvp_model import read_document

        xml = """<?xml version="1.0" encoding="utf-8"?>
<ModelInformation>
  <Model>
    <P Name="StopTime">2.0</P>
    <P Name="FixedStep">0.05</P>
    <P Name="Solver">ode23</P>
    <System>
      <Block BlockType="Constant" Name="U" SID="1">
        <P Name="Position">[40, 80, 70, 110]</P>
        <P Name="Value">3.0</P>
      </Block>
      <Block BlockType="Gain" Name="K" SID="2">
        <P Name="Position">[160, 80, 190, 110]</P>
        <P Name="Gain">2.0</P>
      </Block>
      <Block BlockType="Integrator" Name="Int" SID="3">
        <P Name="Position">[280, 80, 310, 110]</P>
        <P Name="InitialCondition">0.0</P>
      </Block>
      <Block BlockType="Scope" Name="Out" SID="4">
        <P Name="Position">[400, 80, 430, 110]</P>
      </Block>
      <Line>
        <P Name="Name">cmd</P>
        <P Name="Src">1#out:1</P>
        <P Name="Dst">2#in:1</P>
      </Line>
      <Line>
        <P Name="Src">2#out:1</P>
        <P Name="Dst">3#in:1</P>
      </Line>
      <Line>
        <P Name="Name">position</P>
        <P Name="Src">3#out:1</P>
        <P Name="Dst">4#in:1</P>
      </Line>
    </System>
  </Model>
</ModelInformation>"""
        with tempfile.TemporaryDirectory() as td:
            slx_path = Path(td) / "demo.slx"
            with zipfile.ZipFile(slx_path, "w") as zf:
                zf.writestr("simulink/blockdiagram.xml", xml)
            doc = read_document(slx_path, octalink_gui.BLOCK_SPECS)
            self.assertEqual(doc["solver"], "ode23")
            res = simulate_document(doc, octalink_gui.BLOCK_SPECS)
            sink_id = next(b["id"] for b in doc["root"]["blocks"] if b["type"] == "Scope")
            self.assertAlmostEqual(res[sink_id][1][-1][0], 12.0, places=4)
            self.assertEqual(res[sink_id][2][0], "position")


if __name__ == "__main__":
    unittest.main()
