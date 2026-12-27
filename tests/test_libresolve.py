"""Canonical integration tests for LibreSolvE Model blocks in OctaLink."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from c_export import export_c_model
from libresolve_runtime import LibreSolvEClient
from libresolve_support import (
    BLOCK_TYPE,
    LibreSolvEError,
    discover_libresolve,
    port_names,
    require_libresolve,
)
from linear_analysis import analyze_scene
from mvp_model import detached_graph, read_document, save_document
from octalink_gui import BLOCK_SPECS, SimulationEngine
from octave_backend import discover_octave, export_octave_script, run_octave_simulation

ROOT = Path(__file__).resolve().parent.parent


def _has_lse() -> bool:
    return discover_libresolve() is not None


def _require_lse_or_skip(test_case: unittest.TestCase) -> None:
    if not _has_lse():
        if os.environ.get("OCTALINK_REQUIRE_LIBRESOLVE") == "1":
            test_case.fail("OCTALINK_REQUIRE_LIBRESOLVE=1 is set, but LibreSolvE CLI ('lse') was not found.")
        test_case.skipTest("LibreSolvE CLI ('lse') not installed on this machine.")


def _simple_doc(equations: str, inputs: str, outputs: str, stop_time: float = 1.0, dt: float = 0.25) -> dict:
    return {
        "version": "4.1",
        "backend": "python",
        "solver": "rk4",
        "stop_time": stop_time,
        "dt": dt,
        "variables": {},
        "root": {
            "connection_style": "orthogonal",
            "blocks": [
                {"id": 1, "type": "Step", "name": "U_in", "x": 40, "y": 80,
                 "params": {"step_time": "0.5", "initial_val": "2.0", "final_val": "5.0"}},
                {"id": 2, "type": BLOCK_TYPE, "name": "EesBlock", "x": 220, "y": 80,
                 "params": {"model file": "", "equations": equations,
                            "inputs": inputs, "outputs": outputs, "auto units": "false"}},
                {"id": 3, "type": "Scope", "name": "OutScope", "x": 420, "y": 80, "params": {"title": "Out"}},
            ],
            "wires": [
                {"from_block": 1, "from_port": 0, "to_block": 2, "to_port": 0},
                {"from_block": 2, "from_port": 0, "to_block": 3, "to_port": 0},
            ],
        },
    }


class LibreSolvEIntegrationTests(unittest.TestCase):
    def test_explicit_env_override_does_not_fall_back(self):
        old = os.environ.get("OCTALINK_LIBRESOLVE")
        try:
            os.environ["OCTALINK_LIBRESOLVE"] = "/nonexistent/path/to/lse_missing"
            self.assertIsNone(discover_libresolve())
            with self.assertRaises(LibreSolvEError) as ctx:
                require_libresolve()
            self.assertIn("OCTALINK_LIBRESOLVE", str(ctx.exception))
        finally:
            if old is None:
                os.environ.pop("OCTALINK_LIBRESOLVE", None)
            else:
                os.environ["OCTALINK_LIBRESOLVE"] = old

    def test_port_names_validation(self):
        ins, outs = port_names({"inputs": "P_in, T_in", "outputs": "W_dot, h_out"})
        self.assertEqual(ins, ["P_in", "T_in"])
        self.assertEqual(outs, ["W_dot", "h_out"])
        with self.assertRaises(LibreSolvEError):
            port_names({"inputs": "x, X", "outputs": "y"})
        with self.assertRaises(LibreSolvEError):
            port_names({"inputs": "123bad", "outputs": "y"})

    def test_relative_path_roundtrip_on_save_and_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lse_dir = base / "models"
            lse_dir.mkdir()
            lse_file = lse_dir / "stage.lse"
            lse_file.write_text("y = 3 * u\n", encoding="utf-8")
            doc = _simple_doc("", "u", "y")
            doc["root"]["blocks"][1]["params"]["model file"] = str(lse_file)
            doc_path = base / "diagram.json"
            save_document(doc_path, doc, BLOCK_SPECS)
            saved_raw = json.loads(doc_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_raw["root"]["blocks"][1]["params"]["model file"], "models/stage.lse")
            loaded = read_document(doc_path, BLOCK_SPECS)
            self.assertEqual(Path(loaded["root"]["blocks"][1]["params"]["model file"]).resolve(), lse_file.resolve())

    def test_c_export_standalone_m_and_linear_analysis_refuse_libresolve(self):
        doc = _simple_doc("y = 2 * u", "u", "y")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as ctx1:
                export_c_model(doc, BLOCK_SPECS, 0.1, Path(tmp) / "out")
            self.assertIn("LibreSolvE", str(ctx1.exception))
            with self.assertRaises(ValueError) as ctx2:
                export_octave_script(doc, BLOCK_SPECS, Path(tmp) / "out.m")
            self.assertIn("LibreSolvE", str(ctx2.exception))
        scene = detached_graph(doc, BLOCK_SPECS)
        with self.assertRaises(ValueError) as ctx3:
            analyze_scene(scene, SimulationEngine(), t_stop=1.0, dt=0.1)
        self.assertIn("LibreSolvE", str(ctx3.exception))

    def test_persistent_serve_client(self):
        _require_lse_or_skip(self)
        install = require_libresolve()
        client = LibreSolvEClient(install.executable)
        try:
            r1 = client.solve("y = x^2 + 3", overrides={"x": 4.0}, outputs=["y"])
            r2 = client.solve("y = x^2 + 3", overrides={"x": 7.0}, outputs=["y"])
            self.assertAlmostEqual(r1["values"]["y"], 19.0, places=9)
            self.assertAlmostEqual(r2["values"]["y"], 52.0, places=9)
        finally:
            client.close()

    def test_python_and_octave_engines_match_on_nonlinear_feedback_and_iapws97(self):
        _require_lse_or_skip(self)
        doc_path = ROOT / "examples" / "libresolve_steam_turbine.json"
        doc = read_document(doc_path, BLOCK_SPECS)
        scene = detached_graph(doc, BLOCK_SPECS)
        engine = SimulationEngine()
        py_res = engine.run_simulation(scene, t_stop=doc["stop_time"], dt=doc["dt"], write_csv=False, solver="rk4")
        by_id_py = {b.block_id: v for b, v in py_res.items()}

        # Verify physical IAPWS-97 turbine power at P=6000 kPa vs P=10000 kPa (T=500 C, P_out=100 kPa)
        w_series = [row[0] for row in by_id_py[4]["values"]]
        h_series = [row[0] for row in by_id_py[5]["values"]]
        self.assertGreater(w_series[0], 6000.0)     # ~7 MW at 6 MPa
        self.assertGreater(w_series[-1], w_series[0])  # higher pressure -> higher enthalpy drop & power
        self.assertGreater(h_series[0], 2500.0)

        if discover_octave() is not None:
            oct_res = run_octave_simulation(doc, BLOCK_SPECS)
            for sid in (4, 5):
                py_y = np.asarray(by_id_py[sid]["values"], dtype=float)
                oct_y = np.asarray(oct_res[sid][1], dtype=float)
                self.assertEqual(py_y.shape, oct_y.shape)
                max_diff = float(np.max(np.abs(py_y - oct_y)))
                self.assertLess(max_diff, 1e-8, f"Scope {sid} Python vs Octave diff={max_diff}")

    def test_algebraic_loop_with_libresolve_block(self):
        _require_lse_or_skip(self)
        # Solve algebraic loop: z = 10 - 0.5 * y, where LibreSolvE computes y = z^2 / 4 (positive root: z^2/8 + z - 10 = 0 => z = -4 + sqrt(96) = 5.797958971)
        doc = {
            "version": "4.1",
            "backend": "python",
            "solver": "rk4",
            "stop_time": 0.2,
            "dt": 0.1,
            "variables": {},
            "root": {
                "connection_style": "orthogonal",
                "blocks": [
                    {"id": 1, "type": "Constant", "name": "Ref", "x": 40, "y": 80, "params": {"value": "10.0"}},
                    {"id": 2, "type": "Sum", "name": "LoopSum", "x": 160, "y": 80, "params": {"signs": "+-"}},
                    {"id": 3, "type": BLOCK_TYPE, "name": "NonlinearEES", "x": 300, "y": 80,
                     "params": {"model file": "", "equations": "y = z^2 / 4", "inputs": "z", "outputs": "y", "auto units": "false"}},
                    {"id": 4, "type": "Gain", "name": "Feedback", "x": 300, "y": 200, "params": {"gain": "0.5"}},
                    {"id": 5, "type": "Scope", "name": "ZScope", "x": 480, "y": 80, "params": {"title": "z"}},
                ],
                "wires": [
                    {"from_block": 1, "from_port": 0, "to_block": 2, "to_port": 0},
                    {"from_block": 4, "from_port": 0, "to_block": 2, "to_port": 1},
                    {"from_block": 2, "from_port": 0, "to_block": 3, "to_port": 0},
                    {"from_block": 3, "from_port": 0, "to_block": 4, "to_port": 0},
                    {"from_block": 2, "from_port": 0, "to_block": 5, "to_port": 0},
                ],
            },
        }
        scene = detached_graph(doc, BLOCK_SPECS)
        res = SimulationEngine().run_simulation(scene, t_stop=0.2, dt=0.1, write_csv=False, solver="rk4")
        z_val = list(res.values())[0]["values"][-1][0]
        expected = -4.0 + (96.0 ** 0.5)
        self.assertAlmostEqual(z_val, expected, places=7)


if __name__ == "__main__":
    unittest.main()
