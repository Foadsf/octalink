"""Modelica models and FMUs as OctaLink blocks: finding JModelica, compiling, caching.

JModelica (https://github.com/JModelica/JModelica) is optional. Only a block with
Modelica source needs it; a block with an .fmu file does not. Nothing here
changes or patches it: models are compiled with ``pymodelica.compile_fmu`` in a
separate process, or with the bundle's own compiler when a bundle has no Python
package.

A block's parameters are ``model file``, ``model class``, ``extra outputs`` and
``interface``, plus one entry per Modelica parameter that differs from its default.
Modelica names cannot contain a space, so the first three never collide with one of
the model's. ``extra outputs`` names internal variables that get an output port too.
``interface`` is what the last compilation found (ports, states, parameters),
which is why a diagram opens and can be edited on a computer without JModelica.
"""
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ElementTree
import zipfile
from pathlib import Path

BLOCK_TYPE = "Modelica Model"
OUTPUT_TYPE = "Modelica Output"     # one scalar output of such a block, made by the compiler
FILE_KEY, CLASS_KEY, EXTRA_KEY, INTERFACE_KEY = "model file", "model class", "extra outputs", "interface"
OWN_KEYS = (FILE_KEY, CLASS_KEY, EXTRA_KEY, INTERFACE_KEY)
CACHE_FORMAT = 1
CACHE_ENTRIES = 100
MAX_FMU_BYTES = 2 * 1024 ** 3
MAX_PORTS = 64
INSTALL_HINT = ("JModelica was not found. Install it with\n"
                "  pip install --no-index --find-links https://github.com/JModelica/JModelica/releases/"
                "expanded_assets/2.15.0-rc1 jmodelica\n"
                "or unpack a bundle and set OCTALINK_JMODELICA to its directory. "
                "Blocks with an .fmu file work without it.")


class ModelicaError(ValueError):
    """A Modelica block that cannot be compiled, read or simulated, and why."""


# ---------------------------------------------------------------- discovery

class JModelica:
    def __init__(self, home, package, source):
        self.home, self.package, self.source = Path(home), package and Path(package), source

    @property
    def version(self):
        try:
            return (self.home / "version.txt").read_text(encoding="utf-8").split()[0]
        except (OSError, IndexError):
            return "unknown"

    def __repr__(self):
        return f"JModelica {self.version} ({self.source}): {self.home}"


def _installation(path, source):
    """The installation a user means by ``path``: a bundle, an unpacked wheel or its launcher."""
    path = Path(path).expanduser()
    if path.is_file():
        path = path.resolve().parent.parent        # bin/jmodelica
    for home, package in ((path, None), (path / "pymodelica" / "home", path), (path / "home", path.parent)):
        if (home / "lib" / "Compiler.jar").is_file():
            if package is None and home.name == "home" and (home.parent / "compiler.py").is_file():
                package = home.parent.parent       # the inside of a wheel, given directly
            return JModelica(home.resolve(), package and package.resolve(), source)
    return None


def discover_jmodelica(path=None):
    """The JModelica to compile with, or None.

    In order: ``path``, OCTALINK_JMODELICA, JMODELICA_HOME, the ``jmodelica`` wheel
    of this Python, a ``jmodelica`` command on PATH, and bundles unpacked in the
    usual places. The first three are explicit and never fall back to the rest.
    """
    for explicit, source in ((path, "chosen"), (os.environ.get("OCTALINK_JMODELICA"), "OCTALINK_JMODELICA"),
                             (os.environ.get("JMODELICA_HOME"), "JMODELICA_HOME")):
        if explicit:
            return _installation(explicit, source)
    with contextlib.suppress(ImportError, ValueError):
        spec = importlib.util.find_spec("pymodelica")
        if spec and spec.origin:
            found = _installation(Path(spec.origin).parent.parent, "Python package")
            if found:
                return found
    command = shutil.which("jmodelica")
    if command:
        found = _installation(Path(command).resolve(), "PATH")
        if found:
            return found
    roots = [Path.home(), Path("/opt")]
    if os.name == "nt":
        roots = [Path.home()] + [Path(os.environ[v]) / "Programs" if v == "LOCALAPPDATA" else Path(os.environ[v])
                                 for v in ("LOCALAPPDATA", "ProgramFiles") if os.environ.get(v)]
    for root in roots:
        with contextlib.suppress(OSError):
            for candidate in sorted(root.glob("jmodelica-*"), reverse=True):
                found = _installation(candidate, "unpacked bundle")
                if found:
                    return found
    return None


def require_jmodelica(path=None):
    found = discover_jmodelica(path)
    if found:
        return found
    for variable in ("OCTALINK_JMODELICA", "JMODELICA_HOME"):
        if not path and os.environ.get(variable):
            raise ModelicaError(f"{variable} is set to {os.environ[variable]!r}, which is not a JModelica "
                                "installation. Correct it or unset it.")
    if path:
        raise ModelicaError(f"{path} is not a JModelica installation.")
    raise ModelicaError(INSTALL_HINT)


def missing_c_compiler(install):
    """Why this computer cannot compile a model's C code, or an empty string."""
    if os.name == "nt":
        chosen = os.environ.get("MINGW_HOME")
        root = Path(chosen) if chosen else install.home / "ucrt64"
        if (root / "bin" / "gcc.exe").is_file():
            return ""
        return (f"MINGW_HOME is {chosen!r}, where there is no bin/gcc.exe." if chosen else
                f"JModelica's own C compiler is missing from {root}. Install JModelica again.")
    if sys.platform == "darwin":
        # /usr/bin/gcc always exists and opens an install dialog when the tools are missing.
        found = subprocess.run(["xcode-select", "-p"], capture_output=True).returncode == 0
        return "" if found else ("The Xcode command line tools are missing. "
                                 "Install them with: xcode-select --install")
    missing = [name for name in ("gcc", "g++", "make") if not shutil.which(name)]
    return "" if not missing else (f"Compiling a Modelica model needs a C compiler, and {', '.join(missing)} "
                                   "was not found. On Debian or Ubuntu: sudo apt install build-essential")


# -------------------------------------------------------------------- cache

def cache_root():
    chosen = os.environ.get("OCTALINK_CACHE")
    if chosen:
        return Path(chosen).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "OctaLink" / "cache" / "fmu"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "OctaLink" / "fmu"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "octalink" / "fmu"


def _file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_files(source):
    """Every file whose change makes a compiled model outdated."""
    if source.is_dir():
        return sorted(p for p in source.rglob("*") if p.is_file())
    resources = source.parent / "Resources"        # external C code of the model
    return [source] + (sorted(p for p in resources.rglob("*") if p.is_file()) if resources.is_dir() else [])


def _compile_key(source, model_class, install):
    digest = hashlib.sha256()

    def add(*items):
        for item in items:
            digest.update(str(item).encode("utf-8") + b"\0")
    add("modelica", CACHE_FORMAT, install.version, sys.platform, os.uname().machine if hasattr(os, "uname") else "",
        model_class, os.environ.get("JMODELICA_JAVA_OPTS", ""))
    if source is not None:
        base = source if source.is_dir() else source.parent
        for path in _source_files(source):
            add(path.relative_to(base).as_posix(), _file_hash(path))
    for library in filter(None, os.environ.get("MODELICAPATH", "").split(os.pathsep)):
        add(library)
        for path in sorted(Path(library).rglob("*.mo")):
            state = path.stat()
            add(path, state.st_size, state.st_mtime_ns)
    return digest.hexdigest()


def _publish(key, fmu):
    """Unpack ``fmu`` into the cache as ``key``; safe against other processes doing the same."""
    root = cache_root()
    final = root / key
    if (final / "modelDescription.xml").is_file():
        os.utime(final)
        return final
    staging = root / f"new-{uuid.uuid4().hex}"
    try:
        with zipfile.ZipFile(fmu) as archive:
            members = archive.infolist()
            if sum(m.file_size for m in members) > MAX_FMU_BYTES:
                raise ModelicaError(f"{Path(fmu).name} unpacks to more than 2 GB.")
            for member in members:
                target = (staging / member.filename).resolve()
                if not target.is_relative_to(staging.resolve()):
                    raise ModelicaError(f"{Path(fmu).name} contains an unsafe path: {member.filename!r}.")
            if "modelDescription.xml" not in archive.namelist():
                raise ModelicaError(f"{Path(fmu).name} is not an FMU: it has no modelDescription.xml.")
            staging.mkdir(parents=True)
            archive.extractall(staging)
        (staging / "resources").mkdir(exist_ok=True)
        try:
            staging.rename(final)
        except OSError:
            if not (final / "modelDescription.xml").is_file():
                raise
    except zipfile.BadZipFile:
        raise ModelicaError(f"{Path(fmu).name} is not an FMU: it is not a ZIP archive.") from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    entries = sorted((p for p in root.iterdir() if re.fullmatch(r"[0-9a-f]{64}", p.name)),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    for old in entries[CACHE_ENTRIES:]:
        shutil.rmtree(old, ignore_errors=True)
    return final


# ------------------------------------------------------------- compilation

def _stop_tree(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        import signal
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=10)


def _compiler_worker(request_path):
    """Runs in its own process: compile one model and write the outcome as JSON."""
    request_path = Path(request_path)
    request = json.loads(request_path.read_text(encoding="utf-8"))
    files = [request["source"]] if request["source"] else []
    try:
        if request["package"]:
            os.environ["JMODELICA_HOME"] = request["home"]
            sys.path.insert(0, request["package"])
            from pymodelica import compile_fmu
            result = compile_fmu(request["class"], files, target="me", version="2.0", compile_to=request["target"])
            outcome = {"warnings": [str(w) for w in getattr(result, "warnings", [])]}
        else:
            outcome = _compile_with_bundle(request, files)
    except Exception as exc:
        outcome = {"error": str(exc).strip() or type(exc).__name__}
    request_path.with_suffix(".out").write_text(json.dumps(outcome), encoding="utf-8")
    return 0


def _compile_with_bundle(request, files):
    """What the bundle's bin/jmodelica does, without a shell between the arguments."""
    home = Path(request["home"])
    environment = dict(os.environ, JMODELICA_HOME=str(home), JAVA_HOME=str(home / "runtime"))
    environment["MODELICAPATH"] = os.pathsep.join(filter(None, [str(home / "ThirdParty" / "MSL"),
                                                                os.environ.get("MODELICAPATH")]))
    if os.name == "nt":
        environment.setdefault("MINGW_HOME", str(home / "ucrt64"))
        environment["PATH"] = str(Path(environment["MINGW_HOME"]) / "bin") + os.pathsep + environment.get("PATH", "")
    java = home / "runtime" / "bin" / ("java.exe" if os.name == "nt" else "java")
    process = subprocess.run(
        [str(java), "-Xss32m", *environment.get("JMODELICA_JAVA_OPTS", "").split(), "-cp", str(home / "lib" / "*"),
         "org.jmodelica.modelica.compiler.ModelicaCompiler", "-log=w", "-target=me", "-version=2.0",
         "-out=" + request["target"], ",".join(files), request["class"]],
        env=environment, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
    text = "\n".join(filter(None, (process.stdout.strip(), process.stderr.strip())))
    if process.returncode != 0 or not Path(request["target"]).is_file():
        return {"error": text or f"The compiler stopped with exit code {process.returncode}."}
    return {"warnings": [text] if text else []}


def _compile(source, model_class, install, target, cancel_check=None):
    problem = missing_c_compiler(install)
    if problem:
        raise ModelicaError(problem)
    if source is not None and "," in str(source) or "," in str(target):
        raise ModelicaError(f"JModelica cannot read a path with a comma: {source}. Move the model.")
    timeout = _seconds("OCTALINK_COMPILE_TIMEOUT", 900)
    request = target.parent / "request.json"
    request.write_text(json.dumps({"home": str(install.home), "package": str(install.package or ""),
                                   "source": str(source) if source is not None else "",
                                   "class": model_class, "target": str(target)}), encoding="utf-8")
    log = target.parent / "log.txt"
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    with open(log, "wb") as stream:
        process = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--compile", str(request)],
                                   cwd=target.parent, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, **options)
        started = time.monotonic()
        try:
            while process.poll() is None:
                if cancel_check is not None and cancel_check():
                    from octalink_engine_support import SimulationCancelled
                    raise SimulationCancelled("Modelica compilation cancelled.")
                if time.monotonic() - started > timeout:
                    raise ModelicaError(f"Compiling {model_class} took more than {timeout:g} s (OCTALINK_COMPILE_TIMEOUT).")
                time.sleep(.05)
        finally:
            _stop_tree(process)
    printed = log.read_text(encoding="utf-8", errors="replace").strip()
    outcome_path = request.with_suffix(".out")
    if not outcome_path.is_file():
        raise ModelicaError(f"The Modelica compiler stopped unexpectedly:\n{printed[-4000:]}")
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    if "error" in outcome:
        raise ModelicaError(f"JModelica could not compile {model_class}:\n{outcome['error'][-8000:]}")
    if not target.is_file():
        raise ModelicaError(f"JModelica wrote no FMU for {model_class}:\n{printed[-4000:]}")
    return outcome["warnings"]


def _seconds(variable, default):
    try:
        value = float(os.environ.get(variable, default))
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 < value <= 86400:
        raise ValueError(f"{variable} must be a number of seconds up to 86400.")
    return value


def _plan(file, model_class, jmodelica=None):
    """What a block refers to: ``(source, class, installation, cache key)``; no installation for an .fmu."""
    file, model_class = str(file or "").strip(), str(model_class or "").strip()
    if not file and not model_class:
        raise ModelicaError("choose a Modelica file and class, or an .fmu file.")
    source = Path(file).expanduser() if file else None
    if source is not None:
        source = Path(os.path.abspath(source))
        if not source.exists():
            raise ModelicaError(f"{source} does not exist.")
    if source is not None and source.suffix.lower() == ".fmu":
        return source, "", None, _file_hash(source)
    if source is not None and source.suffix.lower() == ".mop":
        raise ModelicaError("Optimica (.mop) files are not supported; use a .mo or .fmu file.")
    if source is not None and not source.is_dir() and source.suffix.lower() != ".mo":
        raise ModelicaError(f"{source.name} is not a .mo or .fmu file.")
    if source is not None and source.name == "package.mo":
        source = source.parent                     # a library stored as a directory
    if not re.fullmatch(r"(\w+|'[^',]+')(\.(\w+|'[^',]+'))*", model_class):
        raise ModelicaError("name the Modelica class to simulate, for example Package.Model.")
    install = require_jmodelica(jmodelica)
    return source, model_class, install, _compile_key(source, model_class, install)


def _is_built(key):
    return (cache_root() / key / "modelDescription.xml").is_file()


def build(file, model_class="", cancel_check=None, jmodelica=None, extra=""):
    """The unpacked FMU of a .mo file and class, or of an .fmu file: ``(directory, description)``.

    Compiled models are kept, keyed by the content of everything that went into
    them, so an unchanged model is compiled once.
    """
    source, model_class, install, key = _plan(file, model_class, jmodelica)
    directory = cache_root() / key
    if _is_built(key):
        os.utime(directory)                        # least recently used entries go first
        return directory, describe(directory, extra)
    if install is None:
        directory = _publish(key, source)
        return directory, describe(directory, extra)
    cache_root().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="compile-", dir=cache_root(), ignore_cleanup_errors=True) as work:
        target = Path(work) / (re.sub(r"\W", "_", model_class, flags=re.ASCII)[-60:] + ".fmu")
        _compile(source, model_class, install, target, cancel_check)
        directory = _publish(key, target)
    return directory, describe(directory, extra)


def save_fmu(directory, path):
    """Pack an unpacked FMU from the cache into an .fmu file again."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for member in sorted(Path(directory).rglob("*")):
            if member.is_file():
                archive.write(member, member.relative_to(directory).as_posix())


# --------------------------------------------------------------- interface

def names_in(text):
    """Variable names in a comma-separated list; ``a[1,2]`` and quoted names may contain a comma."""
    names = re.findall(r"(?:'(?:\\.|[^'\\])*'|\[[^\]]*\]|[^,'\[])+", str(text or ""))
    return [name.strip() for name in names if name.strip()]


def _typed(variable):
    """``(element, type)`` of a ScalarVariable."""
    typed = next((c for c in variable if c.tag in ("Real", "Integer", "Boolean", "String", "Enumeration")), None)
    return typed, "String" if typed is None else typed.tag.replace("Enumeration", "Integer")


def _state_names(root, variables):
    states = set()
    for unknown in root.iterfind("ModelStructure/Derivatives/Unknown"):
        typed, _ = _typed(variables[int(unknown.get("index")) - 1])
        if typed is not None and typed.get("derivative"):
            states.add(variables[int(typed.get("derivative")) - 1].get("name"))
    return states


def internal_variables(directory):
    """Variables of an unpacked FMU that ``extra outputs`` can name: ``(name, is a state)``."""
    root = ElementTree.parse(Path(directory) / "modelDescription.xml").getroot()
    variables = root.findall("ModelVariables/ScalarVariable")
    states = _state_names(root, variables)
    return [(v.get("name"), v.get("name") in states) for v in variables
            if v.get("causality", "local") == "local" and _typed(v)[1] != "String"
            and v.get("variability", "continuous") in ("continuous", "discrete")
            and not re.match(r"_|der\(|temp_\d+$", v.get("name"))]       # the last ones are the compiler's own


def describe(directory, extra=""):
    """Ports, states and parameters of an unpacked FMU, from its modelDescription.xml.

    ``extra`` names internal variables to add to the outputs.
    """
    try:
        root = ElementTree.parse(Path(directory) / "modelDescription.xml").getroot()
    except ElementTree.ParseError as exc:
        raise ModelicaError(f"the FMU's modelDescription.xml is not valid: {exc}") from None
    version = root.get("fmiVersion", "")
    if version != "2.0":
        raise ModelicaError(f"this is an FMI {version or 'unknown'} FMU; only FMI 2.0 is supported.")
    exchange = root.find("ModelExchange")
    if exchange is None:
        raise ModelicaError("this FMU supports co-simulation only. OctaLink needs model exchange, because it "
                            "integrates the model's states together with the rest of the diagram. "
                            "Export it for model exchange (target=\"me\").")
    if exchange.get("needsExecutionTool", "false") == "true":
        raise ModelicaError("this FMU needs the tool that created it, which is not supported.")
    units = {t.get("name"): next((child.get("unit", "") for child in t), "")
             for t in root.iterfind("TypeDefinitions/SimpleType")}
    from_jmodelica = "JModelica" in root.get("generationTool", "")
    variables = root.findall("ModelVariables/ScalarVariable")
    inputs, outputs, parameters, position, output_position = [], [], [], {}, {}
    for index, variable in enumerate(variables, 1):
        causality = variable.get("causality", "local")
        if causality not in ("input", "output", "parameter"):
            continue
        name = variable.get("name")
        typed, kind = _typed(variable)
        record = {"name": name, "type": kind, "reference": int(variable.get("valueReference"))}
        if causality == "parameter":
            # Names with an underscore are JModelica's own solver options.
            if kind != "String" and not (from_jmodelica and name.startswith("_")):
                start = typed.get("start", "0")
                record.update(start={"true": "1", "false": "0"}.get(start, start),
                              unit=typed.get("unit") or units.get(typed.get("declaredType"), ""),
                              description=variable.get("description", ""))
                parameters.append(record)
            continue
        if kind == "String":
            raise ModelicaError(f"the {causality} {name} is a String, which OctaLink signals cannot carry.")
        if causality == "input":
            record["discrete"] = variable.get("variability", "continuous") != "continuous"
            start = typed.get("start", "0")
            record["start"] = {"true": 1.0, "false": 0.0}.get(start) if kind == "Boolean" else float(start)
            position[index] = len(inputs)
            inputs.append(record)
        else:
            output_position[index] = record
            outputs.append(record)
    for record in outputs:
        record["depends"] = list(range(len(inputs)))       # the standard's default when nothing is declared
    for unknown in root.iterfind("ModelStructure/Outputs/Unknown"):
        record = output_position.get(int(unknown.get("index")))
        if record is not None and unknown.get("dependencies") is not None:
            record["depends"] = sorted({position[int(i)] for i in unknown.get("dependencies").split()
                                        if int(i) in position})
    if extra:
        by_name, states = {v.get("name"): v for v in variables}, _state_names(root, variables)
        for name in names_in(extra):
            variable = by_name.get(name)
            if variable is None:
                raise ModelicaError(f"the model has no variable {name!r} to use as an extra output.")
            if any(name == port["name"] for port in outputs):
                raise ModelicaError(f"{name} is already an output.")
            kind = _typed(variable)[1]
            if kind == "String":
                raise ModelicaError(f"{name} is a String, which OctaLink signals cannot carry.")
            # Nothing is declared for these. A state cannot depend on an input directly; the rest may.
            outputs.append({"name": name, "type": kind, "reference": int(variable.get("valueReference")),
                            "depends": [] if name in states else list(range(len(inputs)))})
    for label, ports in (("inputs", inputs), ("outputs", outputs)):
        if len(ports) > MAX_PORTS:
            raise ModelicaError(f"the model has {len(ports)} {label}; a block has at most {MAX_PORTS}.")
    return {"identifier": exchange.get("modelIdentifier"), "guid": root.get("guid"),
            "states": len(root.findall("ModelStructure/Derivatives/Unknown")),
            "indicators": int(root.get("numberOfEventIndicators") or 0),
            "inputs": inputs, "outputs": outputs, "parameters": parameters}


def stored_interface(description):
    """The part of a description that a diagram keeps, as text for the block's parameters."""
    def keep(records, *keys):
        return [{key: record[key] for key in keys if record[key] not in ("", False)} for record in records]
    return json.dumps({"states": description["states"], "indicators": description["indicators"],
                       "inputs": keep(description["inputs"], "name", "type", "discrete"),
                       "outputs": keep(description["outputs"], "name", "type", "depends"),
                       "parameters": keep(description["parameters"], "name", "type", "start", "unit", "description")},
                      ensure_ascii=False, separators=(",", ":"))


def read_interface(params):
    """The block's stored interface with its defaults filled in; empty before the first compilation."""
    text = str(params.get(INTERFACE_KEY, "") or "").strip()
    if not text:
        return {"states": 0, "indicators": 0, "inputs": [], "outputs": [], "parameters": []}
    try:
        data = json.loads(text)
        count = len(data["inputs"])
        for port in data["inputs"]:
            port.setdefault("discrete", False)
        for port in data["outputs"]:
            port.setdefault("depends", [])
            if any(type(i) is not int or not 0 <= i < count for i in port["depends"]):
                raise ValueError
        for parameter in data["parameters"]:
            parameter.setdefault("unit", "")
            parameter.setdefault("description", "")
        for record in data["inputs"] + data["outputs"] + data["parameters"]:
            if not isinstance(record["name"], str) or record["type"] not in ("Real", "Integer", "Boolean"):
                raise ValueError
        if any(type(data[key]) is not int or not 0 <= data[key] <= 100000 for key in ("states", "indicators")):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ModelicaError("the stored interface of this Modelica block is damaged; refresh it.") from None
    return data


def port_names(params):
    data = read_interface(params)
    return [p["name"] for p in data["inputs"]], [p["name"] for p in data["outputs"]]


def configure(params, cancel_check=None, jmodelica=None):
    """Compile the block's model and return its parameters with an up-to-date interface.

    Values given for parameters the model no longer has are an error, not dropped.
    """
    _, description = build(params.get(FILE_KEY), params.get(CLASS_KEY), cancel_check, jmodelica, params.get(EXTRA_KEY))
    updated = dict(params, **{INTERFACE_KEY: stored_interface(description)})
    check_parameter_names(updated, description)
    return updated


def check_parameter_names(params, description):
    known = {p["name"] for p in description["parameters"]}
    unknown = [key for key in params if key not in OWN_KEYS and key not in known]
    if unknown:
        raise ModelicaError(f"the model has no parameter {', '.join(unknown)}. "
                            f"It has: {', '.join(sorted(known)[:40]) or 'none'}.")


def parameter_values(params, description, evaluate):
    """Numeric values for the parameters the block changes; ``evaluate`` resolves an expression."""
    check_parameter_names(params, description)
    values = []
    for parameter in description["parameters"]:
        if parameter["name"] not in params:
            continue
        text = str(params[parameter["name"]]).strip()
        try:
            value = {"true": 1.0, "false": 0.0}.get(text.lower())
            value = evaluate(text) if value is None else value
        except ValueError as exc:
            raise ModelicaError(f"invalid {parameter['name']}: {exc}") from None
        if parameter["type"] == "Boolean" and value not in (0.0, 1.0):
            raise ModelicaError(f"{parameter['name']} is a Boolean; use true or false.")
        if parameter["type"] == "Integer" and value != math.floor(value):
            raise ModelicaError(f"{parameter['name']} is an Integer and cannot be {value:g}.")
        values.append({"name": parameter["name"], "value": value})
    return values


def changed_ports(stored, description):
    """How the compiled model's ports differ from the block's, or an empty string."""
    for key in ("inputs", "outputs"):
        old = [(p["name"], p["type"]) for p in stored[key]]
        new = [(p["name"], p["type"]) for p in description[key]]
        if old != new:
            def show(ports):
                return ", ".join(f"{name} ({kind})" for name, kind in ports) or "none"
            return f"the model's {key} changed from {show(old)} to {show(new)}"
    return ""


def resolve_blocks(scene, cancel_check=None):
    """Compile every Modelica block of a diagram and attach the result as ``block.modelica``."""
    for block in scene.blocks:
        if block.block_type == "Subsystem":
            resolve_blocks(block.sub_scene, cancel_check)
        elif block.block_type == BLOCK_TYPE:
            try:
                directory, description = build(block.params.get(FILE_KEY), block.params.get(CLASS_KEY), cancel_check,
                                               extra=block.params.get(EXTRA_KEY))
                if not str(block.params.get(INTERFACE_KEY, "")).strip():
                    raise ModelicaError("the model has not been compiled yet; open the block and refresh its interface.")
                difference = changed_ports(read_interface(block.params), description)
                if difference:
                    raise ModelicaError(difference + "; refresh the block's interface and check its wires.")
            except ModelicaError as exc:
                raise ModelicaError(f"{block.name}: {exc}") from None
            block.modelica = dict(description, directory=str(directory))


def check_toolchain(scene):
    """Raise when a block's model still has to be compiled and this computer cannot do it."""
    for block in scene.blocks:
        if block.block_type == "Subsystem":
            check_toolchain(block.sub_scene)
        elif block.block_type == BLOCK_TYPE:
            try:
                _, _, install, key = _plan(block.params.get(FILE_KEY), block.params.get(CLASS_KEY))
                problem = missing_c_compiler(install) if install and not _is_built(key) else ""
                if problem:
                    raise ModelicaError(problem)
            except ModelicaError as exc:
                raise ModelicaError(f"{block.name}: {exc}") from None


def host_job(block, values, name=None):
    """What fmu_host needs to run ``block`` with these parameter values."""
    description = block.modelica
    references = {p["name"]: p for p in description["parameters"]}
    return {"name": name or block.name, "directory": description["directory"],
            "identifier": description["identifier"], "guid": description["guid"],
            "states": description["states"], "indicators": description["indicators"],
            "inputs": description["inputs"], "outputs": description["outputs"],
            "parameters": [{"name": v["name"], "value": v["value"], "type": references[v["name"]]["type"],
                            "reference": references[v["name"]]["reference"]} for v in values],
            "timeout": _seconds("OCTALINK_FMU_TIMEOUT", 60)}


def host_command(job_path):
    python = os.environ.get("OCTALINK_FMU_PYTHON") or sys.executable
    if not shutil.which(python):
        raise ModelicaError(f"OCTALINK_FMU_PYTHON is set to {python!r}, which is not a program.")
    return [python, "-I", str(Path(__file__).resolve().with_name("fmu_host.py")), str(job_path)]


# ---------------------------------------------------------- diagram files

def update_block(scene, entry, params, cancel_check=None):
    """Give a block of a diagram document new parameters, compile it, and keep its wires by port name.

    ``scene`` is the ``{"blocks", "wires"}`` record that holds ``entry``. Returns the
    names of ports whose wires had to go.
    """
    params = configure(params, cancel_check)
    old, new = port_names(entry["params"]), port_names(params)
    kept, lost = [], []
    for wire in scene.get("wires", []):
        wire = dict(wire)
        for side, block_key, port_key in ((0, "to_block", "to_port"), (1, "from_block", "from_port")):
            if wire[block_key] == entry["id"]:
                name = old[side][wire[port_key]]
                if name not in new[side]:
                    lost.append(name)
                    break
                wire[port_key] = new[side].index(name)
        else:
            kept.append(wire)
    scene["wires"], entry["params"] = kept, params
    return lost


def _each_block(record):
    for entry in record.get("blocks", []):
        if entry.get("type") == BLOCK_TYPE:
            yield entry
        if isinstance(entry.get("sub_scene"), dict):
            yield from _each_block(entry["sub_scene"])


def make_paths_absolute(document, directory):
    """Resolve model files relative to the diagram that names them (after reading it)."""
    for entry in _each_block(document.get("root", document)):
        file = str(entry.get("params", {}).get(FILE_KEY, "")).strip()
        if file and not Path(file).is_absolute():
            entry["params"][FILE_KEY] = str(Path(os.path.abspath(Path(directory) / file)))


def make_paths_relative(document, directory):
    """Store model files that lie below the diagram relative to it, so both can be moved."""
    for entry in _each_block(document.get("root", document)):
        file = str(entry.get("params", {}).get(FILE_KEY, "")).strip()
        if file and Path(file).is_absolute():
            # As written, then with links and short Windows names resolved on both sides.
            for spelled in (os.path.abspath, os.path.realpath):
                with contextlib.suppress(ValueError):
                    entry["params"][FILE_KEY] = Path(spelled(file)).relative_to(spelled(directory)).as_posix()
                    break


# -------------------------------------------------------- classes in a file

_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[A-Za-z_]\w*|\S', re.DOTALL)
_CLASS_WORDS = {"model", "block", "class", "package", "connector", "record", "type", "function"}


def classes_in(text):
    """Qualified names of the models a .mo file defines and that can be simulated."""
    tokens = [t for t in _TOKEN.findall(text) if not t.startswith(("//", "/*", '"'))]
    names, stack, prefix, i = [], [], "", 0
    if tokens[:1] == ["within"]:
        end = tokens.index(";") if ";" in tokens else 0
        prefix = "".join(tokens[1:end])
        i = end + 1
    while i < len(tokens):
        token = tokens[i]
        if token == "end" and i + 1 < len(tokens) and stack and tokens[i + 1] == stack[-1]:
            stack.pop()
            i += 2
            continue
        following = tokens[i + 1] if i + 1 < len(tokens) else ""
        if token in _CLASS_WORDS and re.match(r"[A-Za-z_']", following):
            if following == "extends":
                i += 1
                following = tokens[i + 1] if i + 1 < len(tokens) else ""
            if token in ("model", "block", "class") and "partial" not in tokens[max(0, i - 2):i]:
                names.append(".".join(filter(None, [prefix, *stack, following])))
            if tokens[i + 2:i + 3] != ["="]:       # "model A = B;" has no body and no end
                stack.append(following)
            i += 2
            continue
        i += 1
    return names


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--compile":
        sys.exit(_compiler_worker(sys.argv[2]))
    sys.exit("usage: modelica_support.py --compile REQUEST.json")
