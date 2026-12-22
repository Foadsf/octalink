"""Model-exchange FMUs inside the Local Python engine.

The FMU's continuous states are part of the diagram's state vector, so OctaLink's
solver integrates them together with everything else and algebraic loops through a
block are solved exactly. Between two entries of the engine's schedule a model may
have events of its own: ``FmuSet.advance`` stops at time events, finds state events
by the sign change of an indicator, and restarts the integration after each.

The Octave backend generates the same algorithm (``octave_backend._fmu_helpers``);
the constants are shared.
"""
import array
import contextlib
import copy
import json
import math
import subprocess
import tempfile
from pathlib import Path

from fmu_host import ACCEPT, EVALUATE, EVENT, INITIALIZE
from modelica_support import BLOCK_TYPE, ModelicaError, host_command, host_job

EVENT_ITERATIONS = 50           # restarts of one instant until no block asks for another event
INTERVAL_EVENTS = 1000          # events inside one step of the schedule
LOCATE_ITERATIONS = 60
LOCATE_TOLERANCE = 1e-12        # of max(1, |t|): how precisely a state event is located
INITIAL_ITERATIONS = 30
INITIAL_TOLERANCE = 1e-10       # of 1 + |u|: agreement of the inputs used to initialize


class FmuInstance:
    """One block's host process. ``x`` and ``u`` are what it was last asked about."""

    def __init__(self, block, values, directory):
        description = block.modelica
        self.name = block.name
        self.nx, self.nz = description["states"], description["indicators"]
        self.nu, self.ny = len(description["inputs"]), len(description["outputs"])
        self.discrete = [i for i, p in enumerate(description["inputs"]) if p["type"] != "Real" or p["discrete"]]
        self.u = [p["start"] for p in description["inputs"]]
        self.key, self.asked, self.event_inputs = None, False, None
        self.above, self.next_event = [], math.inf
        self.y, self.dx, self.z, self.x = [], [], [], []
        self.reply_bytes = 8 * (3 + self.ny + 2 * self.nx + self.nz)
        job = Path(directory) / f"fmu_{block.block_id}.json"
        job.write_text(json.dumps(host_job(block, values)), encoding="utf-8")
        self.log = open(job.with_suffix(".log"), "w+b")
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
        try:
            self.process = subprocess.Popen(host_command(job), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.log, **flags)
        except BaseException:
            self.log.close()
            raise
        try:
            self._receive()
        except BaseException:
            self.close()
            raise

    def close(self):
        with contextlib.suppress(OSError):
            self.process.stdin.close()      # the host ends when its input does
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.process.stdout.close()
        self.log.close()

    def _receive(self):
        data = self.process.stdout.read(self.reply_bytes)
        if len(data) < self.reply_bytes:
            self.process.wait(timeout=10)
            self.log.seek(0)
            printed = self.log.read()[-4000:].decode("utf-8", "replace").strip()
            raise ModelicaError(f"{self.name}: the FMU's process ended (exit code {self.process.returncode})."
                                + (f"\n{printed}" if printed else ""))
        values = array.array("d", data)
        if values[0] != 0:
            message = self.process.stdout.read(int(values[1])).decode("utf-8", "replace")
            raise ModelicaError(f"{self.name}: {message}")
        return values

    def _request(self, operation, t, x, u):
        try:
            self.process.stdin.write(array.array("d", [operation, t, *x, *u]).tobytes())
            self.process.stdin.flush()
        except OSError:
            pass                            # reading the reply reports why the host is gone
        values = self._receive()
        self.next_event = values[1]
        y, dx, z = 3 + self.ny, 3 + self.ny + self.nx, 3 + self.ny + self.nx + self.nz
        self.y, self.dx, self.z, self.x = values[3:y], values[y:dx], values[dx:z], values[z:]
        self.key, self.u = (t, tuple(self.x), tuple(u)), list(u)
        return values[2]

    def evaluate(self, t, x, u):
        """Outputs, derivatives and indicators at a point, with discrete behaviour held."""
        key = (t, tuple(x), tuple(u))
        if key != self.key:
            self._request(EVALUATE, t, x, u)

    def output(self, t, x, index, inputs):
        """One output. Inputs it does not depend on keep their latest values."""
        u = self.u
        if inputs:
            u = list(u)
            for i, value in inputs:
                u[i] = value
        self.evaluate(t, x, u)
        return self.y[index]

    def initialize(self, t):
        self._request(INITIALIZE, t, [0.0] * self.nx, self.u)
        self.settle()

    def settle(self):
        """Take the present indicators and discrete inputs as the reference for later events."""
        self.above = [value > 0 for value in self.z]
        self.event_inputs = [self.u[i] for i in self.discrete]
        self.asked = False

    def crossed(self):
        return [i for i, value in enumerate(self.z) if (value > 0) != self.above[i]]

    def needs_event(self, t, epsilon):
        return (self.asked or self.next_event <= t + epsilon or bool(self.crossed())
                or self.event_inputs != [self.u[i] for i in self.discrete])

    def handle_event(self, t):
        # A time event has to be handled at exactly the time the FMU announced.
        self._request(EVENT, min(t, self.next_event), self.x, self.u)
        self.settle()
        return self.x

    def accept(self, t):
        """Tell the FMU that the point it was last evaluated at is part of the solution."""
        self.asked = bool(self._request(ACCEPT, t, self.x, self.u))


class FmuSet:
    """All FMU blocks of one simulation, and the event handling around the solver."""

    def __init__(self, blocks, parsed, state_slices, epsilon):
        self.slices, self.epsilon = state_slices, epsilon
        self.instances, self.directory = {}, None
        modelica = [block for block in blocks if block.block_type == BLOCK_TYPE]
        if not modelica:
            return
        self.directory = tempfile.TemporaryDirectory(prefix="octalink-fmu-", ignore_cleanup_errors=True)
        try:
            for block in modelica:
                self.instances[block] = FmuInstance(block, parsed[block]["values"], self.directory.name)
        except BaseException:
            self.close()
            raise

    def __bool__(self):
        return bool(self.instances)

    def close(self):
        for instance in self.instances.values():
            with contextlib.suppress(Exception):
                instance.close()
        if self.directory is not None:
            self.directory.cleanup()

    def _states(self, block, X):
        return X[self.slices[block]].tolist() if block in self.slices else []

    def output(self, port, t, X, inputs):
        block = port.modelica_block
        return self.instances[block].output(t, self._states(block, X), port.output_index,
                                            list(zip(port.input_indices, inputs)))

    def derivatives(self, block, t, X, inputs):
        instance = self.instances[block]
        instance.evaluate(t, self._states(block, X), inputs)
        return instance.dx

    def initialize(self, t, X, evaluate):
        """Initial states of every FMU, consistent with the inputs the diagram gives them.

        An FMU solves its initial equations for given inputs, and those may depend on
        its own outputs, so this repeats until the inputs no longer change.
        """
        for _ in range(INITIAL_ITERATIONS + len(self.instances)):
            used = {}
            for block, instance in self.instances.items():
                instance.initialize(t)
                used[block] = list(instance.u)
                if block in self.slices:
                    X[self.slices[block]] = instance.x
            evaluate(t, X)
            if all(abs(a - b) <= INITIAL_TOLERANCE * (1 + abs(b))
                   for block, instance in self.instances.items() for a, b in zip(used[block], instance.u)):
                return X
        names = ", ".join(block.name for block in self.instances)
        raise ModelicaError(f"{names}: the initial values of the Modelica blocks and of their inputs do not settle. "
                            "Give the model fixed start values or put a delay in the loop.")

    def handle_events(self, t, X):
        """Run due events at ``t``; True when anything changed and the diagram must be evaluated again."""
        changed = False
        for block, instance in self.instances.items():
            if instance.needs_event(t, self.epsilon):
                states = instance.handle_event(t)
                if block in self.slices:
                    X[self.slices[block]] = states
                changed = True
        return changed

    def settle(self, t, X, evaluate):
        """Evaluate at ``t`` and handle events until none is left; returns the last evaluation."""
        for _ in range(EVENT_ITERATIONS):
            result = evaluate(t, X)
            if not self.handle_events(t, X):
                return result
        raise ModelicaError(f"{', '.join(b.name for b in self.instances)}: events at t={t:g} do not settle "
                            f"after {EVENT_ITERATIONS} iterations.")

    def _crossings(self):
        return [(instance, i) for instance in self.instances.values() for i in instance.crossed()]

    def advance(self, t, X, k1, t_next, t_end, integrate, evaluate):
        """Integrate from ``t`` to ``t_next``, stopping at every event of an FMU on the way.

        ``integrate(t, X, k1, t_next, t_end)`` is one step of the diagram's solver;
        ``t_end`` is the left limit of ``t_next`` when a source jumps there.
        """
        for _ in range(INTERVAL_EVENTS):
            target, limit = t_next, t_end
            event = min(instance.next_event for instance in self.instances.values())
            if event < t_next - self.epsilon:
                target = limit = event
            start = [(instance, list(instance.z)) for instance in self.instances.values()]
            reached = integrate(t, X, k1, target, limit)
            evaluate(limit, reached)
            if self._crossings():
                located, state = self._locate(t, X, k1, target, limit, reached, dict(start), integrate, evaluate)
                if located < target:
                    target = limit = located
                reached = state
                evaluate(limit, reached)
            for instance in self.instances.values():
                instance.accept(limit)
            if target >= t_next - self.epsilon:
                return reached              # events here are handled with the diagram's own
            X = reached
            _, k1 = self.settle(target, X, evaluate)
            t = target
        raise ModelicaError(f"{', '.join(b.name for b in self.instances)}: more than {INTERVAL_EVENTS} events "
                            f"between t={t:g} and t={t_next:g}; the model is chattering.")

    def _locate(self, t, X, k1, target, limit, reached, start, integrate, evaluate):
        """First sign change of an indicator in ``(t, target]``: the earliest known point after it.

        The Illinois variant of regula falsi on the smallest margin of the
        indicators that changed, each trial being one solver step from ``t``.
        """
        def margin(values, changed):
            # Positive before the event, negative after it.
            return min((values[id(instance)][i] if instance.above[i] else -values[id(instance)][i])
                       for instance, i in changed)
        low, low_z = t, {id(instance): z for instance, z in start.items()}
        high, state = target, reached
        changed = self._crossings()
        high_z = {id(instance): list(instance.z) for instance in self.instances.values()}
        low_weight = high_weight = 1.0
        side = 0
        tolerance = LOCATE_TOLERANCE * max(1.0, abs(t))
        for _ in range(LOCATE_ITERATIONS):
            if high - low <= tolerance:
                break
            before, after = low_weight * margin(low_z, changed), high_weight * margin(high_z, changed)
            fraction = before / (before - after) if before > 0 > after else 0.5
            # Stay off the ends, so that the bracket closes from both sides.
            guard = min(0.1, 0.25 * tolerance / (high - low))
            middle = low + min(1 - guard, max(guard, fraction)) * (high - low)
            if not low < middle < high:
                break
            trial = integrate(t, X, k1, middle, middle)
            evaluate(middle, trial)
            values = {id(instance): list(instance.z) for instance in self.instances.values()}
            crossings = self._crossings()
            if crossings:
                high, high_z, state, changed = middle, values, trial, crossings
                high_weight, low_weight = 1.0, (low_weight / 2 if side == 1 else 1.0)
                side = 1
            else:
                low, low_z = middle, values
                low_weight, high_weight = 1.0, (high_weight / 2 if side == -1 else 1.0)
                side = -1
        return high, state


class HeldValues:
    """Discrete values an evaluation at a sample hit may change, so that it can be repeated."""

    def __init__(self, stores):
        self.saved = [(store, copy.deepcopy(list(store.values()))) for store in stores]

    def restore(self):
        for store, values in self.saved:
            for key, value in zip(list(store), copy.deepcopy(values)):
                store[key] = value
