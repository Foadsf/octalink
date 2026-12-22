"""Model exchange against co-simulation for a Modelica block inside a feedback loop.

    python tests/measure_modelica_coupling.py       (needs jmodelica and fmpy)

Compiles one model both ways, closes the same loops around each and prints the
largest error against the exact solution. The measured reason why OctaLink's
Modelica block uses model exchange; the results are in docs/MODELICA.md.
"""
import math
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MODEL = """model Plant
  input Real u;
  output Real y "strictly proper";
  output Real d "with direct feedthrough";
protected
  Real x(start = 0, fixed = true);
equation
  der(x) = 2*(u - x);
  y = x;
  d = x + 2*u;
end Plant;
"""
STOP = 2.0
# u = 1 - y gives x' = 2 - 4x; u = 1 - d gives u = (1 - x)/3 and x' = 2/3 - 8x/3.
LOOPS = {"y": lambda t: 0.5 * (1 - math.exp(-4 * t)), "d": lambda t: 0.25 * (1 - math.exp(-8 * t / 3))}


def model_exchange(source, output, dt):
    from modelica_support import configure, port_names
    from octalink_gui import BLOCK_SPECS
    from simulation_service import simulate_document
    params = configure({"model file": str(source), "model class": "Plant"})
    names = port_names(params)[1]

    def block(ident, kind, **values):
        return {"id": ident, "type": kind, "name": kind, "x": 0, "y": 0, "params": values}
    plant = block(3, "Modelica Model")
    plant["params"] = params

    def wire(start, port, end, to=0):
        return {"from_block": start, "from_port": port, "to_block": end, "to_port": to}
    document = {"version": "4.1", "stop_time": STOP, "dt": dt, "root": {
        "blocks": [block(1, "Constant", value="1"), block(2, "Sum", signs="+-"), plant, block(4, "Scope")],
        "wires": [wire(1, 0, 2), wire(3, names.index(output), 2, 1), wire(2, 0, 3), wire(3, names.index("y"), 4)]}}
    times, values, _ = simulate_document(document, BLOCK_SPECS)[4]
    return max(abs(row[0] - LOOPS[output](t)) for t, row in zip(times, values))


def co_simulation(fmu, output, dt):
    from fmpy import extract, read_model_description
    from fmpy.fmi2 import FMU2Slave
    description = read_model_description(fmu)
    reference = {v.name: v.valueReference for v in description.modelVariables}
    slave = FMU2Slave(guid=description.guid, unzipDirectory=extract(fmu),
                      modelIdentifier=description.coSimulation.modelIdentifier, instanceName="plant")
    slave.instantiate()
    slave.setupExperiment(startTime=0.0)
    slave.enterInitializationMode()
    slave.exitInitializationMode()
    worst = 0.0
    for step in range(round(STOP / dt)):
        # A step cannot be repeated (canGetAndSetFMUstate is false), so the input
        # comes from the outputs at the start of the step.
        u = 1 - slave.getReal([reference[output]])[0]
        slave.setReal([reference["u"]], [u])
        slave.doStep(step * dt, dt)
        worst = max(worst, abs(slave.getReal([reference["y"]])[0] - LOOPS[output]((step + 1) * dt)))
    slave.terminate()
    return worst


def main():
    from pymodelica import compile_fmu
    work = Path(tempfile.mkdtemp())
    source = work / "Plant.mo"
    source.write_text(MODEL, encoding="utf-8")
    fmu = str(compile_fmu("Plant", str(source), target="cs", compile_to=str(work / "PlantCS.fmu")))
    print(f"{'loop':28}{'dt':>8}{'model exchange':>17}{'co-simulation':>17}")
    for output, title in (("y", "through a state"), ("d", "algebraic, gain 2")):
        for dt in (0.1, 0.05, 0.025):
            print(f"{title:28}{dt:8}{model_exchange(source, output, dt):17.2e}{co_simulation(fmu, output, dt):17.2e}")
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
