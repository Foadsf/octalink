# Modelica models in OctaLink

The **Modelica Model** block (Library Browser, User-Defined) puts a Modelica model, or a finished FMU, into a diagram. OctaLink compiles the model with [JModelica](https://github.com/JModelica/JModelica), reads its inputs, outputs, states and parameters, and integrates it together with the rest of the diagram, in the Local Python engine or in GNU Octave.

## Set up

JModelica is optional: only a block with Modelica source needs it. A block with an `.fmu` file works without it. The simplest installation is the wheel of [release 2.15.0-rc1](https://github.com/JModelica/JModelica/releases/tag/2.15.0-rc1), in the Python that runs OctaLink:

```text
pip install --no-index --find-links https://github.com/JModelica/JModelica/releases/expanded_assets/2.15.0-rc1 jmodelica
```

The unpacked archives of the same release work too. OctaLink uses the first of these that exists:

1. The directory chosen under **Modeling › JModelica Settings**, for the current session.
2. `OCTALINK_JMODELICA`, then `JMODELICA_HOME`: the directory of a bundle, or a directory with the unpacked wheel in it. When one of them is set and wrong, that is an error; OctaLink does not go on to look for another installation.
3. The `jmodelica` package of the Python that runs OctaLink.
4. A `jmodelica` command on `PATH`.
5. A directory `jmodelica-*` in the home directory, in `/opt`, or on Windows in `%LOCALAPPDATA%\Programs` or `%ProgramFiles%`.

Compiling a model also needs a C compiler. On Windows JModelica brings its own (or set `MINGW_HOME`). On Linux install `gcc`, `g++` and `make` (Debian and Ubuntu: `sudo apt install build-essential`). On macOS run `xcode-select --install`.

## Use

Open `examples/modelica_dc_motor.json` or `examples/modelica_bouncing_ball.json` and press **Run**, or start from an empty diagram:

1. Add a **Modelica Model** block and double-click it.
2. Choose a `.mo` file and one of its classes, or press **New…** for a small model to start from. With no file, a class of the Modelica Standard Library can be named directly, for example `Modelica.Blocks.Continuous.FirstOrder`. For a finished FMU, choose the `.fmu` file.
3. Press **Compile**. The block takes one input port for each top-level `input` and one output port for each top-level `output`.
4. Change parameters in the table, or later in the Property Inspector. Values can be expressions and Model Workspace variables. An empty field means the model's own value.

**Extra outputs** gives internal variables of the model an output port as well, for example `x, motor.phi`. Most stand-alone Modelica models declare no outputs, and this shows what happens inside them.

The **Source** tab edits the `.mo` file. **Compile** saves it first. When ports were added, removed or reordered, wires stay with the port of the same name, and OctaLink says which wires it removed.

The diagram stores the path of the model, relative to the diagram if the model lies below it, and the interface found by the last compilation. So a diagram opens, and can be edited, on a computer without JModelica. If the model file has changed since, it is compiled again before the simulation. If its ports changed, the simulation stops and asks for a refresh.

Compiled models are kept in `%LOCALAPPDATA%\OctaLink\cache\fmu`, `~/Library/Caches/OctaLink/fmu` or `~/.cache/octalink/fmu`, under a hash of the source, the class and the JModelica version. The directory can be deleted at any time.

## Limits

- FMI 2.0 for model exchange only. An FMU for co-simulation only, or for FMI 1.0 or 3.0, is refused.
- Ports are scalar `Real`, `Integer` or `Boolean` variables, at most 64 inputs and 64 outputs. `String` ports are refused. An array input appears as one port per element.
- The step size is the diagram's. A model much faster than the step needs a smaller step or the SDIRK4 solver.
- C export, the standalone `.m` export and linear analysis refuse a diagram with a Modelica block, and say so. An FMU is a compiled library for one platform, so neither export could still be the standalone source file it promises to be.
- Optimica (`.mop`) files are refused.
- An FMU holds native code and runs with your rights. Open only FMUs and models that you trust. A diagram that names a Modelica file compiles and runs it.
- An FMU runs only on the processor type it was built for. With an x86-64 FMU on an Arm computer, set `OCTALINK_FMU_PYTHON` to an x86-64 Python.

## How it works

### Model exchange, not co-simulation

FMI offers two ways to couple a model. With co-simulation the FMU brings its own solver and is told to advance by one step, during which its inputs are held. With model exchange the FMU only computes derivatives, and OctaLink's solver integrates the FMU's states together with all others. OctaLink uses model exchange. `tests/measure_modelica_coupling.py` measured both, with the same lag `der(x) = (u - x)/T` in a feedback loop and the largest error against the exact solution:

| Loop | Step | Model exchange (RK4) | Co-simulation |
| --- | --- | --- | --- |
| Through the state | 0.1 | 5.4e-5 | 2.2e-2 |
| | 0.05 | 2.9e-6 | 9.9e-3 |
| | 0.025 | 1.7e-7 | 4.8e-3 |
| Algebraic, loop gain 2 | 0.1 | 4.8e-6 | 1.6e5 |
| | 0.05 | 2.7e-7 | 8.8e10 |
| | 0.025 | 1.6e-8 | 5.0e22 |

Model exchange keeps the fourth order of the solver. Co-simulation is first order, because the input is one step old, and it diverges in an algebraic loop with a gain above one, for every step size. Iterating the step would repair that, but needs an FMU that can go back to a saved state, and JModelica's FMUs cannot (`canGetAndSetFMUstate="false"`).

### States, feedthrough and algebraic loops

Each output of a block is a signal of its own in the diagram, which depends on exactly the inputs that the FMU declares for it. A loop through an output that does not depend on the input is no algebraic loop. A real one is solved by Newton together with the diagram's other loops.

### Events

- **Time events** (`sample`, `time < 0.337`) are met exactly: the solver's step is cut at the announced instant.
- **State events** (a ball that hits the ground) are located by root finding on the FMU's event indicators, to 1e-12 s within the step, and the step is repeated up to that point. An indicator that crosses zero twice within one step is missed, as in every solver that looks at the ends of a step. A smaller step finds it.
- **Input events**: when an input jumps, all Modelica blocks iterate their equations at that instant until nothing changes.

More than 1000 events in one step, or an event iteration that does not settle, is an error that names the block.

### Processes

Each block's FMU runs in a small process of its own (`fmu_host.py`), which only needs the Python standard library. JModelica's FMUs allow one instance per process, so two blocks with the same model could not share one. It also means that a crash in a model's C code does not take the editor with it, and that both engines run the very same code: Local Python and GNU Octave speak to the process through pipes. Octave needs no MEX compiler for it.

A call to the process takes about 0.2 ms, so a run with RK4 and one block needs roughly one second per 1000 steps. If the process ends, or gives no answer for 60 s, the simulation stops with a message that names the block.

## Settings

| Variable | Meaning |
| --- | --- |
| `OCTALINK_JMODELICA` | JModelica installation to use |
| `OCTALINK_CACHE` | Directory for compiled models |
| `OCTALINK_COMPILE_TIMEOUT` | Longest compilation in seconds (900) |
| `OCTALINK_FMU_TIMEOUT` | Longest single call into an FMU in seconds (60) |
| `OCTALINK_FMU_PYTHON` | Python (3.10 or later) that loads the FMUs |

## Tests

`python -m unittest discover -s tests -p "test_modelica.py"` compiles real models with the installed JModelica and compares both engines with exact solutions: all solvers, algebraic loops, time and state events, typed inputs, initial equations, a DC motor under PI control and a bouncing ball. It also covers what must fail: no JModelica, no C compiler, a model that does not compile, an FMU for another processor, a model that stops, and a process that dies. Without JModelica the tests that compile are skipped; with `OCTALINK_REQUIRE_JMODELICA=1`, as in CI, they fail instead.
