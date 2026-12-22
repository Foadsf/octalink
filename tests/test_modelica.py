"""Modelica blocks: real models compiled with the real JModelica, against known solutions.

Every simulation runs in the Local Python engine and in GNU Octave. Without
JModelica the tests that compile are skipped; with OCTALINK_REQUIRE_JMODELICA=1,
as in CI, its absence is a failure. OCTALINK_TEST_CACHE names a directory in which
compiled models are kept between runs.
"""
import json
import math
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np

import fmu_host
import modelica_support as support
from c_export import export_c_model
from linear_analysis import analyze_model
from modelica_support import ModelicaError, classes_in, configure, port_names, read_interface
from mvp_model import detached_graph, read_document, save_document, validate_document
from octalink_engine_support import SOLVERS, SimulationCancelled
from octalink_gui import BLOCK_SPECS, SimulationEngine
from octave_backend import discover_octave, export_octave_script
from simulation_service import simulate_document

JMODELICA = support.discover_jmodelica()
OCTAVE = discover_octave()
REQUIRED = os.environ.get("OCTALINK_REQUIRE_JMODELICA") == "1"

MODELS = {
    "Lag": """
  parameter Real k = 1 "Gain"; parameter Real T(unit = "s") = 0.5 "Time constant";
  input Real u; output Real y; output Real through "depends directly on u";
protected
  Real x(start = 0, fixed = true);
equation
  T*der(x) = k*u - x; y = x; through = x + 2*u;""",
    # Slope +1 until 0.337, then -1: a time event that is not on the diagram's grid.
    "TimeEvent": """
  output Real y;
protected
  Real x(start = 0, fixed = true);
equation
  der(x) = if time < 0.337 then 1 else -1; y = x;""",
    "Sampler": """
  input Real u; output Real held; output Integer count(start = 0, fixed = true);
equation
  when sample(0, 0.25) then held = u; count = pre(count) + 1; end when;""",
    "Threshold": """
  input Real u; output Integer rises(start = 0, fixed = true); output Boolean high;
equation
  high = u > 0.5;
  when high then rises = pre(rises) + 1; end when;""",
    "Switched": """
  input Boolean on; input Integer n; output Real y;
protected
  Real x(start = 0, fixed = true);
equation
  der(x) = if on then n else 0; y = x;""",
    "SteadyStart": """
  input Real u; output Real y;
protected
  Real x;
initial equation
  der(x) = 0;
equation
  der(x) = u - 2*x; y = x;""",
    # No states, and an equation the FMU has to solve itself.
    "Implicit": """
  input Real u; output Real y(start = 1);
equation
  y + y^3 = u;""",
    "Options": """
  parameter Integer n = 2; parameter Boolean negate = false; parameter Real a = 1;
  output Real y;
equation
  y = (if negate then -1 else 1)*n*a;""",
    # Its replies are longer than what a pipe takes in one piece.
    "Many": """
  input Real u; output Real y;
protected
  Real x[1500](each start = 0, each fixed = true);
equation
  der(x[1]) = u; for i in 2:1500 loop der(x[i]) = u*i; end for;
  y = x[1500];""",
    "Delayed": """
  input Real u; output Real y;
equation
  y = delay(u, 0.105);""",
    "Fails": """
  output Real y(start = 0, fixed = true);
equation
  der(y) = 1; assert(y < 0.5, "the tank overflows");""",
    "Stops": """
  output Real y(start = 0, fixed = true);
equation
  der(y) = 1; when y > 0.5 then terminate("done"); end when;""",
}


def source_text(name):
    return f"model {name}{MODELS[name]}\nend {name};\n"


def setUpModule():
    global WORK, FILES, saved_cache
    # A space and a letter outside ASCII, because both occur in real home directories.
    WORK = Path(tempfile.mkdtemp(prefix="octalink modelica ")) / "Modèles"
    WORK.mkdir()
    saved_cache = os.environ.get("OCTALINK_CACHE")
    os.environ["OCTALINK_CACHE"] = os.environ.get("OCTALINK_TEST_CACHE") or str(WORK.parent / "cache")
    FILES = {}
    for name in MODELS:
        FILES[name] = WORK / f"{name}.mo"
        FILES[name].write_text(source_text(name), encoding="utf-8")
    if JMODELICA is None:
        if REQUIRED:
            raise AssertionError("JModelica is required (OCTALINK_REQUIRE_JMODELICA=1) and was not found.")
        return
    print(f"Compiling {len(MODELS)} models with {JMODELICA}")
    with ThreadPoolExecutor(max_workers=max(2, min(4, (os.cpu_count() or 2) // 2))) as pool:
        list(pool.map(lambda name: support.build(FILES[name], name), MODELS))


def tearDownModule():
    os.environ.pop("OCTALINK_CACHE")
    if saved_cache is not None:
        os.environ["OCTALINK_CACHE"] = saved_cache
    shutil.rmtree(WORK.parent, ignore_errors=True)


def modelica(name, **values):
    return configure({"model file": str(FILES[name]), "model class": name, **values})


class Diagram:
    """Blocks by name and wires as "source[/port]" -> "target[/port]"."""

    def __init__(self, stop=1.0, dt=0.01, **settings):
        self.data = {"version": "4.1", "stop_time": stop, "dt": dt, **settings, "root": {"blocks": [], "wires": []}}
        self.ids, self.params = {}, {}

    def add(self, name, kind, **params):
        return self.add_params(name, kind, params)

    def add_params(self, name, kind, params):
        self.ids[name] = len(self.ids) + 1
        self.params[name] = params
        self.data["root"]["blocks"].append({"id": self.ids[name], "type": kind, "name": name, "x": 0, "y": 0,
                                            "params": params})
        return self

    def wire(self, *pairs):
        for start, end in pairs:
            ends = []
            for text, side in ((start, 1), (end, 0)):
                name, _, port = text.partition("/")
                ends += [self.ids[name], 0 if not port else int(port) if port.isdigit()
                         else port_names(self.params[name])[side].index(port)]
            self.data["root"]["wires"].append(dict(zip(("from_block", "from_port", "to_block", "to_port"), ends)))
        return self

    def scope(self, *signals):
        self.add("M", "Mux", inputs=str(max(2, len(signals)))).add("S", "Scope")
        self.wire(*((signal, f"M/{i}") for i, signal in enumerate(signals * (2 if len(signals) == 1 else 1))), ("M", "S"))
        return self

    def run(self, backend, **options):
        times, values, labels = simulate_document(self.data, BLOCK_SPECS, backend=backend, **options)[self.ids["S"]]
        self.labels = labels
        return np.array(times), np.array(values)


@unittest.skipUnless(JMODELICA, "JModelica is not installed")
class KnownSolutions(unittest.TestCase):
    def check(self, diagram, expected, tolerance, times=None):
        """The scope against ``expected(t)`` in both engines, and the engines against each other."""
        if not OCTAVE:
            self.fail("GNU Octave is required for these tests.")
        results = {}
        for backend in ("python", "octave"):
            t, y = diagram.run(backend)
            truth = np.array([np.atleast_1d(expected(value)) for value in t])
            error = np.max(np.abs(y[:, :truth.shape[1]] - truth))
            print(f"MEASUREMENT: {self._testMethodName} {diagram.data.get('solver', 'rk4')} {backend}: error {error:.2e}")
            self.assertLessEqual(error, tolerance, backend)
            results[backend] = y
        np.testing.assert_allclose(results["python"], results["octave"], rtol=1e-12, atol=1e-11)

    def test_first_order_lag_with_every_solver(self):
        for solver, tolerance in (("rk4", 5e-9), ("ode45", 1e-9), ("ode23", 1e-6), ("sdirk4", 1e-9),
                                  ("ode2", 2e-4), ("ode1", 3e-2)):
            with self.subTest(solver=solver):
                # k and T come from the Model Workspace and an expression.
                d = Diagram(solver=solver, variables={"K0": "3"}).add("u", "Step", step_time="0.3")
                d.add_params("P", "Modelica Model", modelica("Lag", k="K0", T="1/2")).wire(("u", "P")).scope("P/y", "P/through")
                self.check(d, lambda t: (0, 0) if t < .3 else
                           (3 * (1 - math.exp(-2 * (t - .3))), 3 * (1 - math.exp(-2 * (t - .3))) + 2), tolerance)
        self.assertEqual({"rk4", "ode45", "ode23", "sdirk4", "ode2", "ode1"}, set(SOLVERS))

    def test_feedback_through_a_state_converges_at_fourth_order(self):
        errors = []
        for dt in (0.1, 0.05):
            d = Diagram(dt=dt).add("r", "Constant", value="1").add("e", "Sum", signs="+-")
            d.add_params("P", "Modelica Model", modelica("Lag")).wire(("r", "e/0"), ("P/y", "e/1"), ("e", "P")).scope("P/y")
            t, y = d.run("python")
            errors.append(np.max(np.abs(y[:, 0] - 0.5 * (1 - np.exp(-4 * t)))))
        print(f"MEASUREMENT: errors {errors}, order {math.log2(errors[0] / errors[1]):.2f}")
        self.assertGreater(math.log2(errors[0] / errors[1]), 3.7)

    def test_algebraic_loop_through_the_model(self):
        # u = 1 - (x + 2u) gives u = (1 - x)/3.
        d = Diagram().add("r", "Constant", value="1").add("e", "Sum", signs="+-")
        d.add_params("P", "Modelica Model", modelica("Lag"))
        d.wire(("r", "e/0"), ("P/through", "e/1"), ("e", "P")).scope("P/y", "e")
        self.check(d, lambda t: (0.25 * (1 - math.exp(-8 * t / 3)), (1 - 0.25 * (1 - math.exp(-8 * t / 3))) / 3), 1e-8)
        engine = SimulationEngine()
        engine.compile_graph(detached_graph(d.data, BLOCK_SPECS))
        self.assertEqual(len(engine.algebraic_loops), 1)
        # Only the output that depends on u makes a loop.
        d.data["root"]["wires"][1]["from_port"] = port_names(d.params["P"])[1].index("y")
        engine.compile_graph(detached_graph(d.data, BLOCK_SPECS))
        self.assertEqual(engine.algebraic_loops, [])

    def test_time_event_between_grid_points(self):
        d = Diagram(dt=0.05).add_params("P", "Modelica Model", modelica("TimeEvent")).scope("P")
        self.check(d, lambda t: t if t < .337 else .674 - t, 1e-12)

    def test_state_events_of_a_bouncing_ball(self):
        d = Diagram(stop=2.0).add("f", "Constant", value="0")
        params = configure({"model file": str(ROOT / "examples/modelica/BouncingBall.mo"), "model class": "BouncingBall"})
        d.add_params("B", "Modelica Model", params).wire(("f", "B")).scope("B/h", "B/impacts")
        self.check(d, ball_height, 1e-10)

    def test_sampled_input_and_counter(self):
        d = Diagram(dt=0.02).add("u", "Sine Wave", amplitude="1", frequency="3")
        d.add_params("P", "Modelica Model", modelica("Sampler")).wire(("u", "P")).scope("P/held", "P/count")
        self.check(d, lambda t: (math.sin(3 * .25 * math.floor(t / .25 + 1e-9)), math.floor(t / .25 + 1e-9) + 1), 1e-12)

    def test_input_that_jumps_triggers_the_model_at_that_instant(self):
        d = Diagram(dt=0.1, stop=2.0).add("u", "Pulse Generator", period="0.5", pulse_width="50", phase_delay="0.13")
        d.add_params("P", "Modelica Model", modelica("Threshold")).wire(("u", "P")).scope("P/rises", "P/high", "u")
        for backend in ("python", "octave"):
            t, y = d.run(backend)
            np.testing.assert_array_equal(y[:, 1], y[:, 2])
            np.testing.assert_array_equal(y[:, 0], np.floor((t - .13) / .5 + 1e-9) + 1)

    def test_boolean_and_integer_inputs(self):
        d = Diagram().add("on", "Step", step_time="0.255").add("n", "Constant", value="3")
        d.add_params("P", "Modelica Model", modelica("Switched")).wire(("on", "P/on"), ("n", "P/n")).scope("P")
        self.check(d, lambda t: 3 * max(0, t - .255), 1e-12)
        d.data["root"]["blocks"][1]["params"]["value"] = "2.5"
        for backend in ("python", "octave"):
            with self.assertRaisesRegex(Exception, "n is an Integer and cannot be 2.5"):
                d.run(backend)

    def test_initial_equations_see_the_real_inputs(self):
        d = Diagram().add("u", "Constant", value="3").add_params("P", "Modelica Model", modelica("SteadyStart"))
        d.add_params("Q", "Modelica Model", modelica("SteadyStart")).wire(("u", "P"), ("P", "Q")).scope("P", "Q")
        self.check(d, lambda t: (1.5, .75), 1e-9)

    def test_model_without_states(self):
        d = Diagram().add("u", "Ramp", slope="10", start_time="0", initial_output="0")
        d.add_params("P", "Modelica Model", modelica("Implicit")).wire(("u", "P")).scope("P", "u")
        for backend in ("python", "octave"):
            t, y = d.run(backend)
            np.testing.assert_allclose(y[:, 0] + y[:, 0] ** 3, 10 * t, atol=1e-7)

    def test_many_states(self):
        d = Diagram(stop=.1).add("u", "Constant", value="2")
        d.add_params("P", "Modelica Model", modelica("Many")).wire(("u", "P")).scope("P")
        self.check(d, lambda t: 3000 * t, 1e-9)

    def test_delay_inside_the_model(self):
        d = Diagram().add("u", "Ramp", slope="2", start_time="0", initial_output="0")
        d.add_params("P", "Modelica Model", modelica("Delayed")).wire(("u", "P")).scope("P")
        self.check(d, lambda t: 2 * max(0, t - .105), 1e-9)

    def test_parameter_types_and_two_instances(self):
        d = Diagram(stop=.1).add_params("P", "Modelica Model", modelica("Options", n="4", negate="true", a="pi/2"))
        d.add_params("Q", "Modelica Model", modelica("Options")).scope("P", "Q")
        self.check(d, lambda t: (-2 * math.pi, 2), 1e-14)
        for values, message in (({"n": "2.5"}, "n is an Integer"), ({"negate": "2"}, "negate is a Boolean"),
                                ({"a": "undefined"}, "invalid a"), ({"b": "1"}, "no parameter b")):
            bad = Diagram().add_params("P", "Modelica Model", dict(modelica("Options"), **values)).scope("P")
            with self.assertRaisesRegex(ValueError, "P: .*" + message):
                bad.run("python")

    def test_internal_variables_as_extra_outputs(self):
        params = modelica("Lag", **{"extra outputs": "x, der(x)"})
        ports = read_interface(params)["outputs"]
        self.assertEqual([(p["name"], p["depends"]) for p in ports[2:]], [("x", []), ("der(x)", [0])])
        d = Diagram().add("u", "Constant", value="1").add_params("P", "Modelica Model", params)
        d.wire(("u", "P")).scope("P/x", "P/der(x)")
        self.check(d, lambda t: (1 - math.exp(-2 * t), 2 * math.exp(-2 * t)), 1e-8)
        directory, _ = support.build(FILES["Lag"], "Lag")
        self.assertIn(("x", True), support.internal_variables(directory))
        for names, message in (("nothing", "no variable 'nothing'"), ("y", "y is already an output")):
            with self.assertRaisesRegex(ModelicaError, message):
                modelica("Lag", **{"extra outputs": names})
        self.assertEqual(support.names_in(" a[1,2], 'odd, name'.x ,b,"), ["a[1,2]", "'odd, name'.x", "b"])

    def test_packed_fmu_works_without_its_source(self):
        directory, _ = support.build(FILES["TimeEvent"], "TimeEvent")
        support.save_fmu(directory, WORK / "packed.fmu")
        d = Diagram().add_params("P", "Modelica Model", configure({"model file": str(WORK / "packed.fmu")})).scope("P")
        self.check(d, lambda t: t if t < .337 else .674 - t, 1e-12)

    def test_inside_a_subsystem(self):
        block = {"id": 11, "type": "Modelica Model", "name": "Lag", "x": 0, "y": 0, "params": modelica("Lag")}
        y = port_names(block["params"])[1].index("y")
        inner = {"blocks": [{"id": 10, "type": "Inport", "name": "In", "x": 0, "y": 0, "params": {"port_number": "1"}}, block,
                            {"id": 12, "type": "Outport", "name": "Out", "x": 0, "y": 0, "params": {"port_number": "1"}}],
                 "wires": [{"from_block": 10, "from_port": 0, "to_block": 11, "to_port": 0},
                           {"from_block": 11, "from_port": y, "to_block": 12, "to_port": 0}]}
        d = Diagram().add("u", "Constant", value="1").add("Sub", "Subsystem")
        d.data["root"]["blocks"][-1]["sub_scene"] = inner
        d.wire(("u", "Sub")).scope("Sub")
        self.check(d, lambda t: 1 - math.exp(-2 * t), 1e-8)

    def test_shipped_examples(self):
        for backend in ("python", "octave"):
            results = simulate_document(read_document(ROOT / "examples/modelica_dc_motor.json", BLOCK_SPECS),
                                        BLOCK_SPECS, backend=backend)
            times, speed, _ = results[6]
            current = results[7][1]
            # States: current, speed, integral of the error. R=1 L=.5 k=.1 J=.01 b=.1, Kp=2 Ki=4.
            A = np.array([[-2, -.2 - 4, 8], [10, -10, 0], [0, -1, 0]])
            poles, vectors = np.linalg.eig(A)
            steady = np.linalg.solve(A, -np.array([4, 0, 1]))
            weights = np.linalg.solve(vectors, -steady)
            truth = np.array([np.zeros(3) if t < .5 else
                              (steady + (vectors * np.exp(poles * (t - .5))) @ weights).real for t in times])
            errors = (np.max(np.abs(np.array(speed)[:, 1] - truth[:, 1])),
                      np.max(np.abs(np.array(current)[:, 0] - truth[:, 0])))
            print(f"MEASUREMENT: DC motor {backend}: speed error {errors[0]:.2e}, current error {errors[1]:.2e}")
            self.assertLess(max(errors), 1e-7)
            ball = simulate_document(read_document(ROOT / "examples/modelica_bouncing_ball.json", BLOCK_SPECS),
                                     BLOCK_SPECS, backend=backend)
            self.assertLess(max(abs(y[0] - ball_height(t)[0]) for t, y in zip(ball[3][0], ball[3][1])), 1e-10)


def ball_height(t, g=9.81, e=0.7):
    start, speed, impacts = math.sqrt(2 / g), e * math.sqrt(2 * g), 0
    if t < start:
        return 1 - g * t * t / 2, 0
    while t >= start:
        impacts += 1
        began, launch = start, speed
        start, speed = start + 2 * speed / g, speed * e
    return launch * (t - began) - g * (t - began) ** 2 / 2, impacts


@unittest.skipUnless(JMODELICA, "JModelica is not installed")
class Failures(unittest.TestCase):
    def test_model_that_does_not_compile(self):
        bad = WORK / "Bad.mo"
        bad.write_text("model Bad\n  Real x;\nequation\n  x = missing;\nend Bad;\n", encoding="utf-8")
        with self.assertRaisesRegex(ModelicaError, r"(?s)could not compile Bad:.*line 4.*missing"):
            configure({"model file": str(bad), "model class": "Bad"})
        with self.assertRaisesRegex(ModelicaError, "(?s)could not compile Other"):
            configure({"model file": str(bad), "model class": "Other"})

    def test_no_c_compiler(self):
        source = WORK / "Fresh.mo"
        source.write_text("model Fresh\n  output Real y = time;\nend Fresh;\n", encoding="utf-8")
        with tempfile.TemporaryDirectory() as empty:
            if os.name == "nt":
                changes, message = {"MINGW_HOME": empty}, "MINGW_HOME"
            elif sys.platform == "darwin":
                self.skipTest("the Xcode tools cannot be hidden from one process")
            else:
                changes, message = {"PATH": empty}, "needs a C compiler"
            with patch.dict(os.environ, changes):
                with self.assertRaisesRegex(ModelicaError, message):
                    configure({"model file": str(source), "model class": "Fresh"})
                # A model that is already compiled does not need one.
                support.build(FILES["Lag"], "Lag")

    def test_model_error_and_termination_reach_the_user(self):
        for name, message in (("Fails", "the tank overflows"), ("Stops", r"terminate\(\)")):
            d = Diagram().add_params("P", "Modelica Model", modelica(name)).scope("P")
            for backend in ("python", "octave"):
                with self.subTest(model=name, backend=backend), self.assertRaisesRegex(Exception, "(?s)P: .*" + message):
                    d.run(backend)

    def test_host_that_dies_is_reported(self):
        d = Diagram().add_params("P", "Modelica Model", modelica("TimeEvent")).scope("P")
        dying = WORK / "dying_host.py"
        text = (ROOT / "fmu_host.py").read_text(encoding="utf-8")
        marker = "            elif operation == EVENT:\n"
        self.assertEqual(text.count(marker), 1)
        dying.write_text(text.replace(marker, marker + "                os._exit(7)\n"), encoding="utf-8")
        with patch("octave_backend.os.environ", os.environ), patch.object(support, "host_command", lambda job: [
                sys.executable, "-I", str(dying), str(job)]), patch("fmu_runtime.host_command", lambda job: [
                    sys.executable, "-I", str(dying), str(job)]):
            for backend in ("python", "octave"):
                with self.subTest(backend=backend), self.assertRaisesRegex(Exception, "P: the FMU.* process ended"):
                    d.run(backend)

    def test_cancelling_a_compilation(self):
        source = WORK / "Slow.mo"
        source.write_text("model Slow\n  output Real y = 2*time;\nend Slow;\n", encoding="utf-8")
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        with patch.dict(os.environ, {"OCTALINK_CACHE": str(WORK / "cancelled")}):
            with self.assertRaises(SimulationCancelled):
                support.build(source, "Slow", cancel.is_set)
            self.assertEqual(list(support.cache_root().iterdir()), [])

    def test_changed_source_is_compiled_again_and_changed_ports_are_refused(self):
        source = WORK / "Edited.mo"
        source.write_text("model Edited\n  output Real y = 1;\nend Edited;\n", encoding="utf-8")
        d = Diagram(stop=.1).add_params("P", "Modelica Model",
                                        configure({"model file": str(source), "model class": "Edited"})).scope("P")
        self.assertEqual(d.run("python")[1][-1, 0], 1)
        source.write_text("model Edited\n  output Real y = 5;\nend Edited;\n", encoding="utf-8")
        self.assertEqual(d.run("python")[1][-1, 0], 5)
        source.write_text("model Edited\n  output Real z = 5;\nend Edited;\n", encoding="utf-8")
        with self.assertRaisesRegex(ModelicaError, r"P: the model's outputs changed from y \(Real\) to z \(Real\)"):
            d.run("python")

    def test_new_model_in_a_document_keeps_wires_by_name(self):
        d = Diagram().add("u", "Constant").add_params("P", "Modelica Model", modelica("Lag"))
        d.wire(("u", "P")).scope("P/through", "P/y")
        entry = d.data["root"]["blocks"][1]
        lost = support.update_block(d.data["root"], entry, dict(modelica("SteadyStart"), **{"extra outputs": "x"}))
        self.assertEqual(lost, ["through"])
        self.assertEqual(port_names(entry["params"]), (["u"], ["y", "x"]))
        self.assertEqual([(w["from_port"], w["to_port"]) for w in d.data["root"]["wires"]
                          if entry["id"] in (w["from_block"], w["to_block"])], [(0, 0), (0, 1)])

    def test_no_process_or_file_is_left_after_a_failure(self):
        import subprocess
        started = []
        real = subprocess.Popen

        def record(*args, **options):
            started.append(real(*args, **options))
            return started[-1]
        d = Diagram().add_params("A", "Modelica Model", modelica("TimeEvent")).add("on", "Constant", value="1")
        d.add("n", "Constant", value="2.5").add_params("P", "Modelica Model", modelica("Switched"))
        d.wire(("on", "P/on"), ("n", "P/n")).scope("A", "P")
        with patch("fmu_runtime.subprocess.Popen", record), self.assertRaisesRegex(ModelicaError, "cannot be 2.5"):
            d.run("python")
        self.assertEqual(len(started), 2)
        self.assertTrue(all(process.poll() is not None and process.stdout.closed for process in started))

    def test_installation_without_python_package(self):
        bundle = support.JModelica(JMODELICA.home, None, "bundle")
        source = WORK / "ByBundle.mo"
        source.write_text("model ByBundle\n  output Real y = 3*time;\nend ByBundle;\n", encoding="utf-8")
        with patch.object(support, "discover_jmodelica", lambda path=None: bundle):
            params = configure({"model file": str(source), "model class": "ByBundle"})
            source.write_text("model ByBundle\n  output Real y = nothing;\nend ByBundle;\n", encoding="utf-8")
            with self.assertRaisesRegex(ModelicaError, "(?s)could not compile ByBundle.*nothing"):
                configure(params)

    def test_library_class_without_a_file(self):
        params = configure({"model file": "", "model class": "Modelica.Blocks.Continuous.FirstOrder", "T": "0.5"})
        self.assertEqual(port_names(params), (["u"], ["y"]))
        d = Diagram().add("u", "Constant", value="1").add_params("P", "Modelica Model", params).wire(("u", "P")).scope("P")
        t, y = d.run("python")
        np.testing.assert_allclose(y[:, 0], 1 - np.exp(-2 * t), atol=1e-8)

    def test_unsupported_uses_are_refused(self):
        d = Diagram().add("u", "Step").add_params("P", "Modelica Model", modelica("Lag")).wire(("u", "P")).scope("P/y")
        with self.assertRaisesRegex(ValueError, "P: C export does not support Modelica blocks"):
            export_c_model(d.data, BLOCK_SPECS, .01, WORK / "refused")
        with self.assertRaisesRegex(ValueError, "P: a standalone .m script cannot contain a Modelica block"):
            export_octave_script(d.data, BLOCK_SPECS, WORK / "refused.m")
        with self.assertRaisesRegex(ValueError, "P: linear analysis does not support Modelica blocks"):
            analyze_model(d.data, BLOCK_SPECS)
        self.assertEqual(list(WORK.glob("refused*")), [])


def fmu(path, description, binary=b"", folder="linux64"):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modelDescription.xml", description)
        if binary:
            for suffix in (".so", ".dll", ".dylib"):
                archive.writestr(f"binaries/{folder}/M{suffix}", binary)
    return path


DESCRIPTION = """<fmiModelDescription fmiVersion="2.0" modelName="M" guid="g" numberOfEventIndicators="0">
<ModelExchange modelIdentifier="M"/><ModelVariables>
<ScalarVariable name="a" valueReference="1" causality="input"><Real start="2"/></ScalarVariable>
<ScalarVariable name="b" valueReference="2" causality="input" variability="discrete"><Boolean start="true"/></ScalarVariable>
<ScalarVariable name="p" valueReference="3" causality="parameter" description="Mass"><Real start="4" unit="kg"/></ScalarVariable>
<ScalarVariable name="y" valueReference="4" causality="output"><Real/></ScalarVariable>
<ScalarVariable name="z" valueReference="5" causality="output"><Real/></ScalarVariable>
</ModelVariables><ModelStructure><Outputs><Unknown index="4" dependencies="1"/><Unknown index="5"/></Outputs>
</ModelStructure></fmiModelDescription>"""


class WithoutJModelica(unittest.TestCase):
    """What has to work, or fail clearly, on a computer that has no JModelica."""

    def test_fmu_interface(self):
        data = read_interface(configure({"model file": str(fmu(WORK / "m.fmu", DESCRIPTION))}))
        self.assertEqual([(p["name"], p["type"], p["discrete"]) for p in data["inputs"]],
                         [("a", "Real", False), ("b", "Boolean", True)])
        # Without declared dependencies an output depends on every input.
        self.assertEqual([p["depends"] for p in data["outputs"]], [[0], [0, 1]])
        self.assertEqual(data["parameters"], [{"name": "p", "type": "Real", "start": "4", "unit": "kg", "description": "Mass"}])

    def test_files_that_cannot_be_used(self):
        other = WORK / "other.fmu"
        other.write_bytes(b"not a zip")
        escaping = WORK / "escaping.fmu"
        with zipfile.ZipFile(escaping, "w") as archive:
            archive.writestr("modelDescription.xml", DESCRIPTION)
            archive.writestr("../../escaped.txt", "x")
        empty = WORK / "empty.fmu"
        with zipfile.ZipFile(empty, "w") as archive:
            archive.writestr("readme.txt", "x")
        (WORK / "notes.txt").write_text("x")
        (WORK / "problem.mop").write_text("x")
        co_simulation = DESCRIPTION.replace("ModelExchange", "CoSimulation")
        string = DESCRIPTION.replace("<Boolean start=\"true\"/>", "<String/>")
        for path, message in ((other, "not a ZIP archive"), (escaping, "unsafe path"), (empty, "no modelDescription.xml"),
                              (WORK / "absent.mo", "does not exist"), (WORK / "notes.txt", "not a .mo or .fmu file"),
                              (WORK / "problem.mop", "Optimica"),
                              (fmu(WORK / "cs.fmu", co_simulation), "co-simulation only"),
                              (fmu(WORK / "v1.fmu", DESCRIPTION.replace('"2.0"', '"1.0"')), "FMI 1.0"),
                              (fmu(WORK / "string.fmu", string), "b is a String")):
            with self.subTest(file=path.name), self.assertRaisesRegex(ModelicaError, message):
                configure({"model file": str(path), "model class": "M"})
        self.assertFalse((WORK.parent / "escaped.txt").exists())
        with self.assertRaisesRegex(ModelicaError, "choose a Modelica file"):
            configure({"model file": "", "model class": ""})

    def test_binary_for_another_processor(self):
        elf = b"\x7fELF" + bytes(14) + struct.pack("<H", 243) + bytes(100)       # RISC-V: known format, unknown here
        arm = b"\x7fELF" + bytes(14) + struct.pack("<H", 183) + bytes(100)
        intel = b"\x7fELF" + bytes(14) + struct.pack("<H", 62) + bytes(100)
        (WORK / "library").write_bytes(elf)
        self.assertEqual(fmu_host.binary_machines(WORK / "library"), set())
        foreign, name = (arm, "arm64") if fmu_host.process_machine() == "x86_64" else (intel, "x86_64")
        folder = {"win32": "win64", "darwin": "darwin64"}.get(sys.platform, "linux64")
        d = Diagram().add("u", "Constant").add_params(
            "P", "Modelica Model", configure({"model file": str(fmu(WORK / "foreign.fmu", DESCRIPTION, foreign, folder))}))
        d.wire(("u", "P/a"), ("u", "P/b")).scope("P/y")
        for backend in ("python", "octave") if OCTAVE else ("python",):
            with self.subTest(backend=backend), self.assertRaisesRegex(
                    Exception, f"P: the FMU is built for {name}.*OCTALINK_FMU_PYTHON"):
                d.run(backend)
        d.data["root"]["blocks"][1]["params"]["model file"] = str(fmu(WORK / "none.fmu", DESCRIPTION, foreign, "vax"))
        with self.assertRaisesRegex(ModelicaError, "P: the FMU has no binary for .*It contains: vax"):
            d.run("python")

    def test_missing_jmodelica_is_explained_and_never_replaced(self):
        source = WORK / "Uncompiled.mo"
        source.write_text("model Uncompiled\n  output Real y = 7*time;\nend Uncompiled;\n", encoding="utf-8")
        params = {"model file": str(source), "model class": "Uncompiled"}
        clean = {k: v for k, v in os.environ.items() if k not in ("OCTALINK_JMODELICA", "JMODELICA_HOME", "PATH")}
        with patch.dict(os.environ, dict(clean, PATH=""), clear=True), \
                patch.object(support.importlib.util, "find_spec", return_value=None), \
                patch.object(support.Path, "home", return_value=WORK), patch.dict(os.environ, {"LOCALAPPDATA": str(WORK)}):
            with self.assertRaisesRegex(ModelicaError, "JModelica was not found. Install it"):
                configure(params)
        for variable in ("OCTALINK_JMODELICA", "JMODELICA_HOME"):
            others = {k: v for k, v in os.environ.items() if k not in ("OCTALINK_JMODELICA", "JMODELICA_HOME")}
            with patch.dict(os.environ, dict(others, **{variable: str(WORK / "nowhere")}), clear=True):
                self.assertIsNone(support.discover_jmodelica())
                with self.assertRaisesRegex(ModelicaError, f"{variable} is set to .*nowhere"):
                    configure(params)
        with patch.dict(os.environ, {"OCTALINK_FMU_PYTHON": str(WORK / "no-python")}), \
                self.assertRaisesRegex(ModelicaError, "OCTALINK_FMU_PYTHON"):
            support.host_command("job.json")

    def test_diagram_keeps_the_interface_and_a_relative_path(self):
        folder = WORK / "project"
        (folder / "models").mkdir(parents=True)
        fmu(folder / "models" / "m.fmu", DESCRIPTION)
        d = Diagram().add("u", "Constant").add_params(
            "P", "Modelica Model", configure({"model file": str(folder / "models" / "m.fmu"), "p": "5"}))
        d.wire(("u", "P/a"), ("u", "P/b")).scope("P/y")
        save_document(folder / "d.json", d.data, BLOCK_SPECS)
        stored = json.loads((folder / "d.json").read_text(encoding="utf-8"))["root"]["blocks"][1]["params"]
        self.assertEqual(stored["model file"], "models/m.fmu")
        # The same when the directory is reached through a link.
        link = WORK / "link"
        try:
            link.symlink_to(folder, target_is_directory=True)
        except OSError:
            pass                            # Windows asks for a privilege
        else:
            data = {"blocks": [dict(d.data["root"]["blocks"][1], params={"model file": str(link / "models" / "m.fmu")})]}
            support.make_paths_relative(data, folder)
            self.assertEqual(data["blocks"][0]["params"]["model file"], "models/m.fmu")
        moved = WORK / "moved"
        folder.rename(moved)
        data = read_document(moved / "d.json", BLOCK_SPECS)
        self.assertEqual(Path(data["root"]["blocks"][1]["params"]["model file"]), moved / "models" / "m.fmu")
        self.assertEqual(data["root"]["blocks"][1]["params"]["p"], "5")
        # It opens, and its wiring is checked, without the model.
        shutil.rmtree(moved / "models")
        SimulationEngine().compile_graph(detached_graph(read_document(moved / "d.json", BLOCK_SPECS), BLOCK_SPECS))
        # A file outside the diagram's directory keeps its full path.
        d.params["P"]["model file"] = str(WORK / "m.fmu")
        save_document(moved / "d.json", d.data, BLOCK_SPECS)
        self.assertEqual(json.loads((moved / "d.json").read_text(encoding="utf-8"))["root"]["blocks"][1]["params"]["model file"],
                         str(WORK / "m.fmu"))

    def test_damaged_interface_is_refused(self):
        for text in ("{", "[]", '{"inputs":[],"outputs":[{"name":"y","type":"Real","depends":[3]}],"parameters":[],'
                     '"states":0,"indicators":0}', '{"inputs":[],"outputs":[],"parameters":[],"states":-1,"indicators":0}'):
            d = Diagram().add_params("P", "Modelica Model", {"interface": text})
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "interface of this Modelica block is damaged"):
                validate_document(d.data, BLOCK_SPECS)

    def test_classes_in_a_file(self):
        text = '''within Lib.Sub; // model Commented
        package P "model Quoted" /* model Hidden end Hidden; */
          partial model Base Real x; end Base;
          model A extends Base; equation x = if time > 1 then 1 else 2; end A;
          block B Real y; equation when time > 1 then y = 1; end when; end B;
          model Short = A(x(start = 1)); type T = Real; function f algorithm for i in 1:2 loop end for; end f;
          package Q model C end C; end Q;
        end P;
        model 'odd name' end 'odd name';'''
        self.assertEqual(classes_in(text), ["Lib.Sub.P.A", "Lib.Sub.P.B", "Lib.Sub.P.Short", "Lib.Sub.P.Q.C",
                                            "Lib.Sub.'odd name'"])


@unittest.skipUnless(JMODELICA, "JModelica is not installed")
class Editor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import octalink_gui as gui
        from PyQt6.QtWidgets import QApplication
        cls.gui, cls.app = gui, QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = self.gui.OctaLinkMainWindow()

    def tearDown(self):
        from PyQt6.QtCore import QCoreApplication, QEvent
        self.window.saved_document = self.window.serialize_model()      # closes without a question
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def compile_in_dialog(self, dialog):
        from PyQt6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        dialog.compile()
        dialog.worker.finished.connect(loop.quit)
        QTimer.singleShot(240000, loop.quit)
        loop.exec()
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def test_choose_compile_and_set_parameters(self):
        from modelica_dialog import ModelicaBlockDialog
        block = self.window.insert_block("Modelica Model")
        self.assertEqual((len(block.in_ports), len(block.out_ports)), (0, 0))
        dialog = ModelicaBlockDialog(block.name, block.params, self.window)
        dialog.set_file(str(FILES["Lag"]))
        self.assertEqual(dialog.class_combo.currentText(), "Lag")
        dialog.accept()
        self.assertIn("Compile it first", dialog.status.toPlainText())
        self.compile_in_dialog(dialog)
        self.assertIn("Inputs: u. Outputs: through, y. 1 continuous state", dialog.status.toPlainText())
        rows = {dialog.table.item(r, 0).text(): r for r in range(dialog.table.rowCount())}
        self.assertEqual(set(rows), {"k", "T"})
        dialog.table.item(rows["k"], 1).setText("4")
        dialog.name_edit.setText("Plant")
        dialog.accept()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        self.assertTrue(self.window.apply_block_parameters(block, dialog.name, dialog.params))
        self.assertEqual(block.modelica_ports(), (["u"], ["through", "y"]))
        self.assertEqual((block.name, block.params["k"]), ("Plant", "4"))
        self.assertNotIn("T", block.params)
        # The inspector offers the model's parameters, and an emptied field means its default.
        self.window.show_properties()
        self.assertEqual(set(self.window.property_edits), {"k", "T"})
        self.window.property_edits["k"].setText("")
        self.window.property_edits["T"].setText("2")
        self.window.apply_properties()
        self.assertNotIn("k", block.params)
        self.assertEqual(block.params["T"], "2")
        self.window.property_edits["T"].setText("nonsense")
        self.window.apply_properties()
        self.assertEqual(block.params["T"], "2")
        self.assertIn("invalid T", self.window.diagnostics.toPlainText())

    def test_edited_source_keeps_the_wires_of_ports_that_remain(self):
        from modelica_dialog import ModelicaBlockDialog
        source = WORK / "Ports.mo"
        source.write_text("model Ports\n  input Real a; input Real b;\n  output Real y = a + b;\nend Ports;\n", encoding="utf-8")
        scene = self.window.root_scene
        block = scene.add_sim_block("Modelica Model", 0, 0, name="P",
                                    params=configure({"model file": str(source), "model class": "Ports"}))
        one, two = scene.add_sim_block("Constant", 0, 0, name="one"), scene.add_sim_block("Constant", 0, 0, name="two")
        scope = scene.add_sim_block("Scope", 0, 0, name="view")
        scene.connect_ports(one.out_ports[0], block.in_ports[0])
        scene.connect_ports(two.out_ports[0], block.in_ports[1])
        scene.connect_ports(block.out_ports[0], scope.in_ports[0])
        dialog = ModelicaBlockDialog(block.name, block.params, self.window)
        dialog.source.setPlainText("model Ports\n  input Real b; input Real c;\n  output Real x = b; output Real y = c;\nend Ports;\n")
        self.compile_in_dialog(dialog)
        self.assertIn("input Real c", source.read_text(encoding="utf-8"))
        dialog.accept()
        self.assertTrue(self.window.apply_block_parameters(block, dialog.name, dialog.params))
        self.assertEqual(block.modelica_ports(), (["b", "c"], ["x", "y"]))
        self.assertEqual([[w.start_port.parent_block.name for w in p.wires] for p in block.in_ports], [["two"], []])
        self.assertEqual([[w.end_port.parent_block.name for w in p.wires] for p in block.out_ports], [[], ["view"]])
        self.assertIn("removed the wires of ports the model no longer has: a", self.window.diagnostics.toPlainText())
        dialog = ModelicaBlockDialog(block.name, block.params, self.window)
        dialog.source.setPlainText("model Ports\n  input Real b\nend Ports;\n")
        self.compile_in_dialog(dialog)
        self.assertIn("could not compile Ports", dialog.status.toPlainText())

    def test_open_check_and_paint_an_example(self):
        from PyQt6.QtGui import QImage, QPainter
        self.window.load_model_from_file(ROOT / "examples" / "modelica_dc_motor.json")
        self.assertTrue(self.window.check_model(), self.window.diagnostics.toPlainText())
        image = QImage(900, 400, QImage.Format.Format_RGB32)
        image.fill(0xFFFFFFFF)
        painter = QPainter(image)
        self.window.root_scene.render(painter)
        painter.end()
        before = self.window.serialize_model()
        self.assertEqual(before, self.window.saved_document)
        with patch.dict(os.environ, {"OCTALINK_JMODELICA": str(WORK)}):
            self.assertFalse(self.window.check_model())
        self.assertIn("OCTALINK_JMODELICA is set to", self.window.diagnostics.toPlainText())


if __name__ == "__main__":
    unittest.main()
