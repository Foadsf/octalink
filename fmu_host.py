"""One FMI 2.0 model-exchange FMU in its own process, driven over stdin/stdout.

Started by the Python engine (``fmu_runtime``) and by generated Octave jobs as
``python -I fmu_host.py job.json``. Standard library only, so any Python of the
FMU's architecture can run it.

A separate process per block, because JModelica's FMUs declare
canBeInstantiatedOnlyOncePerProcess, and because a crash inside a model must not
take the editor down with it.

Every message is little-endian float64. All requests have one size, all replies
another, so the Octave side needs a single fread per call:

    request  [op, t, x(nx), u(nu)]
    reply    [status, next_event_time, flag, y(ny), dx(nx), z(nz), x(nx)]

A nonzero status puts the length of a UTF-8 message in the second slot, and the
message follows the reply. ``flag`` is 1 when the FMU asks for an event. The
host sends one reply before the first request, to report that the FMU loaded.
"""
import array
import ctypes as ct
import json
import math
import os
import platform
import struct
import sys
import sysconfig
import threading
import time
from pathlib import Path

INITIALIZE, EVALUATE, EVENT, ACCEPT = 1, 2, 3, 4
MAX_EVENT_ITERATIONS = 100
HOST_START_SECONDS = 60
OK, WARNING = 0, 1
MACHINES = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64",
            "x86": "x86", "i386": "x86", "i686": "x86", "win32": "x86"}


class HostError(RuntimeError):
    pass


def alive_path(job_path):
    """A file this process holds open for as long as it runs (see octave_backend.ol_fmu_read)."""
    return str(job_path) + ".alive"


def process_machine():
    """Architecture of this process, which under emulation is not the computer's."""
    if os.name == "nt":
        name = sysconfig.get_platform().split("-")[-1]
    else:
        name = platform.machine()
    return MACHINES.get(name.lower(), name.lower())


def binary_machines(path):
    """Architectures a shared library contains; empty when the format is unknown."""
    with open(path, "rb") as stream:
        head = stream.read(4096)
    if head[:2] == b"MZ" and len(head) >= 64:
        offset = struct.unpack_from("<I", head, 60)[0]
        if offset + 6 <= len(head) and head[offset:offset + 4] == b"PE\0\0":
            code = struct.unpack_from("<H", head, offset + 4)[0]
            return {0x8664: {"x86_64"}, 0xAA64: {"arm64"}, 0x14C: {"x86"}}.get(code, set())
    elif head[:4] == b"\x7fELF":
        code = struct.unpack_from("<H", head, 18)[0]
        return {62: {"x86_64"}, 183: {"arm64"}, 3: {"x86"}}.get(code, set())
    elif head[:4] == b"\xcf\xfa\xed\xfe":
        code = struct.unpack_from("<I", head, 4)[0]
        return {0x01000007: {"x86_64"}, 0x0100000C: {"arm64"}}.get(code, set())
    elif head[:4] == b"\xca\xfe\xba\xbe":
        found = set()
        for i in range(min(8, struct.unpack_from(">I", head, 4)[0])):
            code = struct.unpack_from(">I", head, 8 + 20 * i)[0]
            found |= {0x01000007: {"x86_64"}, 0x0100000C: {"arm64"}}.get(code, set())
        return found
    return set()


def find_binary(directory, identifier):
    """The FMU's shared library for this process, or a HostError that says why not."""
    system = {"win32": "win", "darwin": "darwin"}.get(sys.platform, "linux")
    suffix = {"win": ".dll", "darwin": ".dylib"}.get(system, ".so")
    machine = process_machine()
    bits = 8 * struct.calcsize("P")
    names = [f"{system}{bits}"] + [f"{cpu}-{'windows' if system == 'win' else system}"
                                   for cpu in ({"arm64": ("aarch64", "arm64")}.get(machine, (machine,)))]
    root = Path(directory) / "binaries"
    refused = set()
    for name in names:
        candidate = root / name / (identifier + suffix)
        if not candidate.is_file():
            continue
        machines = binary_machines(candidate)
        if not machines or machine in machines:
            return candidate
        refused |= machines
    if refused:
        raise HostError(f"the FMU is built for {', '.join(sorted(refused))}, and this Python is {machine}. "
                        "Set OCTALINK_FMU_PYTHON to a Python of the FMU's architecture.")
    available = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    raise HostError(f"the FMU has no binary for {names[0]} ({machine}). It contains: "
                    f"{', '.join(available) or 'no binaries, only source code'}.")


class EventInfo(ct.Structure):
    _fields_ = [("newDiscreteStatesNeeded", ct.c_int), ("terminateSimulation", ct.c_int),
                ("nominalsOfContinuousStatesChanged", ct.c_int),
                ("valuesOfContinuousStatesChanged", ct.c_int),
                ("nextEventTimeDefined", ct.c_int), ("nextEventTime", ct.c_double)]


# The logger is variadic: JModelica calls it with "%s" and one string. That string
# is the next argument, except on Apple silicon, where variadic arguments go on
# the stack: three unused arguments fill the remaining registers there.
UNUSED_REGISTERS = 3 if sys.platform == "darwin" and process_machine() == "arm64" else 0
LOGGER = ct.CFUNCTYPE(None, ct.c_void_p, ct.c_char_p, ct.c_int, ct.c_char_p, ct.c_char_p,
                      *[ct.c_void_p] * (UNUSED_REGISTERS + 1))
ALLOCATE = ct.CFUNCTYPE(ct.c_void_p, ct.c_size_t, ct.c_size_t)
FREE = ct.CFUNCTYPE(None, ct.c_void_p)


class Callbacks(ct.Structure):
    _fields_ = [("logger", LOGGER), ("allocateMemory", ALLOCATE), ("freeMemory", FREE),
                ("stepFinished", ct.c_void_p), ("componentEnvironment", ct.c_void_p)]


class Fmu:
    """The model-exchange calls of one instance, with typed inputs and outputs."""

    def __init__(self, job):
        self.job = job
        self.messages = []
        self.nx, self.nz = job["states"], job["indicators"]
        self.instance = None
        path = find_binary(job["directory"], job["identifier"])
        if os.name == "nt":
            os.add_dll_directory(str(path.parent))
        try:
            self.library = ct.CDLL(str(path))
        except OSError as exc:
            raise HostError(f"the FMU's binary could not be loaded: {exc}") from None
        self._bind()
        self.continuous = [(i, v) for i, v in enumerate(job["inputs"]) if v["type"] == "Real" and not v["discrete"]]
        self.discrete = [(i, v) for i, v in enumerate(job["inputs"]) if v["type"] != "Real" or v["discrete"]]
        self.set_continuous = self._setter([v for _, v in self.continuous])
        self.set_discrete = self._setter([v for _, v in self.discrete])
        self.read_outputs = self._getter(job["outputs"])
        self.x = (ct.c_double * max(1, self.nx))()
        self.dx = (ct.c_double * max(1, self.nx))()
        self.z = (ct.c_double * max(1, self.nz))()
        self.next_event = math.inf
        self._instantiate()

    def _bind(self):
        reference, size = ct.POINTER(ct.c_uint), ct.c_size_t
        component, doubles = ct.c_void_p, ct.POINTER(ct.c_double)
        flag = ct.POINTER(ct.c_int)
        table = {
            "Instantiate": (component, [ct.c_char_p, ct.c_int, ct.c_char_p, ct.c_char_p,
                                        ct.POINTER(Callbacks), ct.c_int, ct.c_int]),
            "FreeInstance": (None, [component]),
            "Reset": (ct.c_int, [component]),
            "SetupExperiment": (ct.c_int, [component, ct.c_int, ct.c_double, ct.c_double, ct.c_int, ct.c_double]),
            "EnterInitializationMode": (ct.c_int, [component]),
            "ExitInitializationMode": (ct.c_int, [component]),
            "EnterEventMode": (ct.c_int, [component]),
            "NewDiscreteStates": (ct.c_int, [component, ct.POINTER(EventInfo)]),
            "EnterContinuousTimeMode": (ct.c_int, [component]),
            "CompletedIntegratorStep": (ct.c_int, [component, ct.c_int, flag, flag]),
            "SetTime": (ct.c_int, [component, ct.c_double]),
            "SetContinuousStates": (ct.c_int, [component, doubles, size]),
            "GetContinuousStates": (ct.c_int, [component, doubles, size]),
            "GetDerivatives": (ct.c_int, [component, doubles, size]),
            "GetEventIndicators": (ct.c_int, [component, doubles, size]),
        }
        for kind, c_type in (("Real", ct.c_double), ("Integer", ct.c_int), ("Boolean", ct.c_int)):
            for verb in ("Get", "Set"):
                table[verb + kind] = (ct.c_int, [component, reference, size, ct.POINTER(c_type)])
        self.functions = {}
        for name, (result, arguments) in table.items():
            try:
                function = getattr(self.library, "fmi2" + name)
            except AttributeError:
                raise HostError(f"the FMU's binary has no fmi2{name}; it does not support model exchange.") from None
            function.restype, function.argtypes = result, arguments
            self.functions[name] = function

    def log_message(self, _environment, _instance, status, _category, message, *arguments):
        if status <= OK:
            return
        text = (message or b"").decode("utf-8", "replace")
        if text == "%s":
            text = ct.string_at(arguments[-1]).decode("utf-8", "replace") if arguments[-1] else ""
        if text.strip():
            self.messages.append(text.strip())
            del self.messages[:-20]

    def _instantiate(self):
        runtime = ct.CDLL("msvcrt" if os.name == "nt" else None)
        runtime.calloc.restype, runtime.calloc.argtypes = ct.c_void_p, [ct.c_size_t, ct.c_size_t]
        runtime.free.restype, runtime.free.argtypes = None, [ct.c_void_p]
        # Kept alive with the instance: the FMU stores the pointers.
        self.callbacks = Callbacks(LOGGER(self.log_message), ALLOCATE(lambda n, size: runtime.calloc(n or 1, size or 1)),
                                   FREE(lambda pointer: runtime.free(pointer)), None, None)
        resources = (Path(self.job["directory"]) / "resources").resolve().as_uri()
        self.instance = self.functions["Instantiate"](
            self.job["name"].encode("utf-8"), 0, self.job["guid"].encode("utf-8"),
            resources.encode("ascii"), ct.byref(self.callbacks), 0, 1)
        if not self.instance:
            raise HostError("the FMU could not be instantiated." + self.log_text())
        self.fresh = True

    def log_text(self):
        return "".join("\n" + message for message in self.messages)

    def call(self, name, *arguments):
        status = self.functions[name](self.instance, *arguments)
        if status > WARNING:
            raise HostError(f"fmi2{name} failed." + self.log_text())

    def _setter(self, variables):
        """A function that writes a list of floats to variables of mixed types."""
        groups = []
        for kind, c_type in (("Real", ct.c_double), ("Integer", ct.c_int), ("Boolean", ct.c_int)):
            chosen = [(i, v) for i, v in enumerate(variables) if v["type"] == kind]
            if chosen:
                references = (ct.c_uint * len(chosen))(*(v["reference"] for _, v in chosen))
                groups.append((kind, [i for i, _ in chosen], references, (c_type * len(chosen))()))

        def write(values):
            for kind, positions, references, buffer in groups:
                for slot, position in enumerate(positions):
                    value = values[position]
                    if kind == "Boolean":
                        value = int(value != 0)
                    elif kind == "Integer":
                        if value != math.floor(value) or abs(value) > 2147483647:
                            raise HostError(f"{variables[position]['name']} is an Integer and cannot be {value:g}.")
                        value = int(value)
                    buffer[slot] = value
                self.call("Set" + kind, references, len(positions), buffer)
        return write

    def _getter(self, variables):
        groups = []
        for kind, c_type in (("Real", ct.c_double), ("Integer", ct.c_int), ("Boolean", ct.c_int)):
            chosen = [(i, v) for i, v in enumerate(variables) if v["type"] == kind]
            if chosen:
                references = (ct.c_uint * len(chosen))(*(v["reference"] for _, v in chosen))
                groups.append((kind, [i for i, _ in chosen], references, (c_type * len(chosen))()))

        def read():
            values = [0.0] * len(variables)
            for kind, positions, references, buffer in groups:
                self.call("Get" + kind, references, len(positions), buffer)
                for slot, position in enumerate(positions):
                    values[position] = float(buffer[slot])
            return values
        return read

    def apply_inputs(self, u, discrete):
        if self.continuous:
            self.set_continuous([u[i] for i, _ in self.continuous])
        if discrete and self.discrete:
            self.set_discrete([u[i] for i, _ in self.discrete])

    def iterate_events(self):
        """newDiscreteStates until stable; leaves the FMU in continuous-time mode."""
        info = EventInfo(newDiscreteStatesNeeded=1)
        for _ in range(MAX_EVENT_ITERATIONS):
            info.newDiscreteStatesNeeded = 1
            self.call("NewDiscreteStates", ct.byref(info))
            if info.terminateSimulation:
                raise HostError("the model ended the simulation with terminate()." + self.log_text())
            if not info.newDiscreteStatesNeeded:
                break
        else:
            raise HostError(f"the event iteration did not settle after {MAX_EVENT_ITERATIONS} iterations.")
        self.next_event = info.nextEventTime if info.nextEventTimeDefined else math.inf
        self.call("EnterContinuousTimeMode")

    def initialize(self, t, u):
        """Solve the initial equations for these inputs; can be repeated with others.

        JModelica solves them inside fmi2EnterInitializationMode, so the inputs
        have to be there before it.
        """
        if not self.fresh:
            self.call("Reset")
        self.fresh = False
        self.call("SetupExperiment", 0, 0.0, t, 0, 0.0)
        self._setter(self.job["parameters"])([p["value"] for p in self.job["parameters"]])
        self.apply_inputs(u, True)
        self.call("EnterInitializationMode")
        self.call("ExitInitializationMode")
        self.iterate_events()
        if self.nx:
            self.call("GetContinuousStates", self.x, self.nx)
        return self.report()

    def move_to(self, t, x, u):
        self.call("SetTime", t)
        if self.nx:
            for i, value in enumerate(x):
                self.x[i] = value
            self.call("SetContinuousStates", self.x, self.nx)
        self.apply_inputs(u, False)

    def evaluate(self, t, x, u):
        self.move_to(t, x, u)
        return self.report()

    def event(self, t, x, u):
        self.move_to(t, x, u)
        self.call("EnterEventMode")
        self.apply_inputs(u, True)
        self.iterate_events()
        if self.nx:
            self.call("GetContinuousStates", self.x, self.nx)
        return self.report()

    def accept(self, t, x, u):
        self.move_to(t, x, u)
        report = self.report()
        event, terminate = ct.c_int(0), ct.c_int(0)
        self.call("CompletedIntegratorStep", 1, ct.byref(event), ct.byref(terminate))
        if terminate.value:
            raise HostError("the model ended the simulation with terminate()." + self.log_text())
        report[2] = float(bool(event.value))
        return report

    def report(self):
        if self.nx:
            self.call("GetDerivatives", self.dx, self.nx)
        outputs = self.read_outputs()
        if self.nz:
            self.call("GetEventIndicators", self.z, self.nz)
        return [0.0, self.next_event, 0.0, *outputs, *self.dx[:self.nx], *self.z[:self.nz], *self.x[:self.nx]]


class Watchdog(threading.Thread):
    """Ends the process when one call runs too long, so a stuck model cannot outlive its simulation."""

    def __init__(self, limit):
        super().__init__(daemon=True)
        self.limit, self.started = limit, None

    def run(self):
        while True:
            time.sleep(min(1.0, self.limit / 4))
            started = self.started
            if started is not None and time.monotonic() - started > self.limit:
                os.write(2, f"OctaLink: an FMU call exceeded {self.limit:g} s "
                            "(OCTALINK_FMU_TIMEOUT).\n".encode())
                os._exit(3)


def main():
    # The model may print. Keep the pipe for the protocol and send whatever the
    # FMU writes to stdout to stderr.
    channel = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    requests = sys.stdin.buffer
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(channel.fileno(), os.O_BINARY)
    alive = open(alive_path(sys.argv[1]), "w")      # noqa: SIM115 - closed by the end of the process
    alive.write(str(os.getpid()))
    with open(sys.argv[1], encoding="utf-8") as stream:
        job = json.load(stream)
    nx, nu, ny, nz = job["states"], len(job["inputs"]), len(job["outputs"]), job["indicators"]
    reply_length = 3 + ny + nx + nz + nx
    watchdog = Watchdog(float(job["timeout"]))
    watchdog.start()

    def send(values, message=b""):
        data = array.array("d", values)
        payload = memoryview(data.tobytes() + message)
        while payload:
            payload = payload[channel.write(payload):]

    def fail(exc):
        text = str(exc).encode("utf-8")[:60000]
        send([1.0, float(len(text))] + [0.0] * (reply_length - 2), text)

    fmu = None
    watchdog.started = time.monotonic()
    try:
        fmu = Fmu(job)
        send([0.0] * reply_length)
    except (HostError, OSError) as exc:
        fail(exc)
        return 1
    watchdog.started = None
    size = 8 * (2 + nx + nu)
    while True:
        data = requests.read(size)
        if len(data) < size:
            return 0            # The simulation ended or was stopped.
        values = array.array("d", data)
        operation, t, x, u = int(values[0]), values[1], values[2:2 + nx], values[2 + nx:]
        watchdog.started = time.monotonic()
        try:
            if operation == INITIALIZE:
                report = fmu.initialize(t, u)
            elif operation == EVALUATE:
                report = fmu.evaluate(t, x, u)
            elif operation == EVENT:
                report = fmu.event(t, x, u)
            elif operation == ACCEPT:
                report = fmu.accept(t, x, u)
            else:
                raise HostError(f"unknown request {operation}.")
            send(report)
        except HostError as exc:
            fail(exc)
        watchdog.started = None


if __name__ == "__main__":
    sys.exit(main())
