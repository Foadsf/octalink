"""LibreSolvE (EES superset) equation models as OctaLink blocks: discovery, parsing, paths.

LibreSolvE (https://github.com/Foadsf/LibreSolvE) is optional. Only a block of type
``LibreSolvE Model`` needs the ``lse`` CLI executable. Nothing here modifies or patches
LibreSolvE: OctaLink communicates with the unmodified ``lse`` CLI via its persistent
``lse serve`` JSON-lines stdio protocol (falling back cleanly to one-shot ``lse --json``).

A block's parameters are:
- ``model file``: optional path to a ``.lse`` or ``.ees`` file (relative to the diagram on save)
- ``equations``: optional inline EES / LibreSolvE equations (used when ``model file`` is empty)
- ``inputs``: comma-separated variable names fed from upstream OctaLink wires
- ``outputs``: comma-separated variable names emitted to downstream OctaLink wires
- ``auto units``: ``true`` / ``false`` (enables LibreSolvE coherent-SI Auto-Units mode)
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

BLOCK_TYPE = "LibreSolvE Model"
OUTPUT_TYPE = "LibreSolvE Output"
FILE_KEY = "model file"
EQUATIONS_KEY = "equations"
INPUTS_KEY = "inputs"
OUTPUTS_KEY = "outputs"
AUTO_UNITS_KEY = "auto units"
OWN_KEYS = (FILE_KEY, EQUATIONS_KEY, INPUTS_KEY, OUTPUTS_KEY, AUTO_UNITS_KEY)
MAX_PORTS = 64
INSTALL_HINT = (
    "LibreSolvE CLI ('lse') was not found. Download the monolithic portable executable from\n"
    "  https://github.com/Foadsf/LibreSolvE/releases\n"
    "and place 'lse' on PATH, or set OCTALINK_LIBRESOLVE to the executable path "
    "(or run 'libresolve install' in OctaLab)."
)

_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\[[0-9,\s]+\])?\$?$")
_VER_RE = re.compile(r"v?(\d+\.\d+\.\d+)")


class LibreSolvEError(ValueError):
    """A LibreSolvE block that cannot be discovered, validated, or evaluated, and why."""


class LibreSolvEInstall:
    def __init__(self, executable: Path, source: str, version: str | None = None):
        self.executable = Path(executable).resolve()
        self.source = source
        self._version = version

    @property
    def version(self) -> str:
        if self._version is None:
            self._version = probe_version(self.executable)
        return self._version

    def __repr__(self) -> str:
        return f"LibreSolvE {self.version} ({self.source}): {self.executable}"


def _exe_names() -> tuple[str, ...]:
    if os.name == "nt":
        return ("lse.exe", "lse-win-x64.exe", "lse-win-arm64.exe", "lse.bat", "lse.cmd")
    return ("lse", "lse-linux-x64", "lse-linux-arm64", "lse-osx-arm64", "lse-osx-x64")


def _candidate_executable(path: str | Path, source: str) -> LibreSolvEInstall | None:
    p = Path(path).expanduser()
    if p.is_file():
        return LibreSolvEInstall(p, source)
    if p.is_dir():
        for sub in (p, p / "bin", p / "LibreSolvE.CLI" / "bin" / "Release" / "net8.0"):
            for name in _exe_names():
                cand = sub / name
                if cand.is_file():
                    return LibreSolvEInstall(cand, source)
    return None


def probe_version(executable: Path) -> str:
    try:
        proc = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        m = _VER_RE.search((proc.stdout or "") + "\n" + (proc.stderr or ""))
        if m:
            return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def discover_libresolve(path: str | Path | None = None) -> LibreSolvEInstall | None:
    """Locate the LibreSolvE CLI executable (``lse``), or None.

    Priority:
    1. Explicit ``path`` argument
    2. ``OCTALINK_LIBRESOLVE`` environment variable
    3. ``LIBRESOLVE_HOME`` environment variable
    4. ``lse`` on ``PATH``
    5. Standard OctaLab tools & user binary directories
    Explicit overrides (1-3) never silently fall back to later tiers.
    """
    for explicit, source in (
        (path, "chosen"),
        (os.environ.get("OCTALINK_LIBRESOLVE"), "OCTALINK_LIBRESOLVE"),
        (os.environ.get("LIBRESOLVE_HOME"), "LIBRESOLVE_HOME"),
    ):
        if explicit:
            return _candidate_executable(explicit, source)

    for cmd_name in ("lse", "lse.exe"):
        found_cmd = shutil.which(cmd_name)
        if found_cmd:
            inst = _candidate_executable(found_cmd, "PATH")
            if inst:
                return inst

    roots: list[Path] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            roots += [
                Path(local_app) / "OctaLab" / "tools" / "libresolve",
                Path(local_app) / "Programs" / "LibreSolvE",
            ]
        prog = os.environ.get("ProgramFiles")
        if prog:
            roots.append(Path(prog) / "LibreSolvE")
    elif sys.platform == "darwin":
        roots += [
            Path.home() / "Library" / "Application Support" / "OctaLab" / "tools" / "libresolve",
            Path("/usr/local/bin"),
            Path("/opt/homebrew/bin"),
        ]
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        roots += [
            Path(xdg) / "octalab" / "tools" / "libresolve",
            Path.home() / ".local" / "bin",
            Path("/opt/libresolve"),
        ]

    for root in roots:
        with contextlib.suppress(OSError):
            inst = _candidate_executable(root, "tools")
            if inst:
                return inst
    return None


def require_libresolve(path: str | Path | None = None) -> LibreSolvEInstall:
    found = discover_libresolve(path)
    if found:
        return found
    for variable in ("OCTALINK_LIBRESOLVE", "LIBRESOLVE_HOME"):
        if not path and os.environ.get(variable):
            raise LibreSolvEError(
                f"{variable} is set to {os.environ[variable]!r}, which is not a LibreSolvE CLI executable. "
                "Correct it or unset it."
            )
    if path:
        raise LibreSolvEError(f"{path} is not a LibreSolvE CLI executable.")
    raise LibreSolvEError(INSTALL_HINT)


def parse_port_names(raw: Any) -> list[str]:
    """Parse comma/semicolon/whitespace separated variable names into a validated list."""
    text = str(raw or "").strip()
    if not text:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\n]+", text):
        item = part.strip()
        if not item:
            continue
        if not _IDENT_RE.match(item):
            raise LibreSolvEError(f"Invalid EES variable name {item!r}.")
        low = item.lower()
        if low in seen:
            raise LibreSolvEError(f"Duplicate port variable {item!r}.")
        seen.add(low)
        names.append(item)
    if len(names) > MAX_PORTS:
        raise LibreSolvEError(f"LibreSolvE blocks support at most {MAX_PORTS} ports per side.")
    return names


def port_names(params: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return ``(input_names, output_names)`` for a LibreSolvE Model block."""
    inputs = parse_port_names(params.get(INPUTS_KEY, ""))
    outputs = parse_port_names(params.get(OUTPUTS_KEY, ""))
    return inputs, outputs


def parse_bool_param(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def resolve_model_source(params: dict[str, Any], base_dir: Path | None = None) -> tuple[str, Path | None]:
    """Resolve ``(ees_source_text, base_directory)`` from either ``model file`` or inline ``equations``."""
    raw_file = str(params.get(FILE_KEY, "") or "").strip()
    inline = str(params.get(EQUATIONS_KEY, "") or "").strip()
    if raw_file:
        p = Path(raw_file).expanduser()
        if not p.is_absolute() and base_dir is not None:
            p = (base_dir / p).resolve()
        if not p.is_file():
            raise LibreSolvEError(f"Model file not found: {p}")
        return p.read_text(encoding="utf-8-sig"), p.parent
    if inline:
        return inline, base_dir
    raise LibreSolvEError("Specify a .lse/.ees model file or inline EES equations.")


def read_interface(params: dict[str, Any]) -> dict[str, Any]:
    """Build normalized block interface metadata used by SimulationEngine & Octave backend."""
    inputs, outputs = port_names(params)
    if not outputs:
        raise LibreSolvEError("Specify at least one output variable in 'outputs'.")
    return {
        "inputs": inputs,
        "outputs": outputs,
        "auto_units": parse_bool_param(params.get(AUTO_UNITS_KEY, "false")),
    }


def host_job(block: Any) -> dict[str, Any]:
    """Build the JSON job configuration passed to ``libresolve_host.py`` for Octave backend."""
    install = require_libresolve()
    info = read_interface(block.params)
    source, base_dir = resolve_model_source(block.params)
    return {
        "name": block.name,
        "lse": str(install.executable),
        "source": source,
        "base_dir": str(base_dir) if base_dir else "",
        "inputs": info["inputs"],
        "outputs": info["outputs"],
        "auto_units": info["auto_units"],
    }


def host_command(job_file: str) -> list[str]:
    host = Path(__file__).resolve().with_name("libresolve_host.py")
    py = os.environ.get("OCTALINK_FMU_PYTHON") or sys.executable
    return [py, "-u", str(host), job_file]


def resolve_blocks(root_scene: Any, cancel_check=None) -> list[Any]:
    """Validate all LibreSolvE Model blocks in a scene before simulation starts."""
    found_blocks: list[Any] = []

    def walk(scene: Any) -> None:
        for block in getattr(scene, "blocks", []):
            if block.block_type == BLOCK_TYPE:
                found_blocks.append(block)
            elif block.block_type == "Subsystem" and getattr(block, "sub_scene", None) is not None:
                walk(block.sub_scene)

    walk(root_scene)
    if not found_blocks:
        return []
    install = require_libresolve()
    for block in found_blocks:
        if cancel_check is not None and cancel_check():
            break
        try:
            info = read_interface(block.params)
            source, base_dir = resolve_model_source(block.params)
            block.libresolve = {
                **info,
                "executable": str(install.executable),
                "source": source,
                "base_dir": str(base_dir) if base_dir else "",
            }
        except LibreSolvEError as exc:
            raise LibreSolvEError(f"{block.name}: {exc}") from None
    return found_blocks


def _iter_blocks(scene: dict[str, Any]):
    for block in scene.get("blocks", []):
        yield block
        if block.get("type") == "Subsystem" and isinstance(block.get("sub_scene"), dict):
            yield from _iter_blocks(block["sub_scene"])


def make_paths_relative(document: dict[str, Any], directory: Path) -> None:
    """Convert absolute LibreSolvE model paths inside ``directory`` to relative paths on save."""
    root = document.get("root", document)
    base = Path(directory).resolve()
    for block in _iter_blocks(root):
        if block.get("type") != BLOCK_TYPE:
            continue
        raw = str(block.get("params", {}).get(FILE_KEY, "") or "").strip()
        if not raw:
            continue
        p = Path(raw)
        if not p.is_absolute():
            continue
        with contextlib.suppress(ValueError, OSError):
            rel = p.resolve().relative_to(base)
            block["params"][FILE_KEY] = rel.as_posix()


def make_paths_absolute(document: dict[str, Any], directory: Path) -> None:
    """Resolve relative LibreSolvE model paths against ``directory`` on load."""
    root = document.get("root", document)
    base = Path(directory).resolve()
    for block in _iter_blocks(root):
        if block.get("type") != BLOCK_TYPE:
            continue
        raw = str(block.get("params", {}).get(FILE_KEY, "") or "").strip()
        if not raw:
            continue
        p = Path(raw)
        if not p.is_absolute():
            block["params"][FILE_KEY] = str((base / p).resolve())
