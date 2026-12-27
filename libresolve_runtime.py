"""Persistent LibreSolvE runtime for OctaLink's Local Python simulation engine.

Keeps one ``lse serve`` subprocess open per simulation so algebraic/thermodynamic/PDE
EES blocks evaluate in sub-millisecond warm time (~0.3 ms/call) instead of spawning a
new process per RK4/ode45/SDIRK4 stage. Caches results per ``(block, input_tuple)`` so
multi-output blocks solve once per stage even when feeding many downstream wires.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from libresolve_support import LibreSolvEError, require_libresolve

CALL_TIMEOUT_SECONDS = float(os.environ.get("OCTALINK_LIBRESOLVE_TIMEOUT", "60"))


class LibreSolvEClient:
    """Persistent JSON-lines stdio client speaking to ``lse serve``."""

    def __init__(self, executable: str | Path):
        self.executable = str(executable)
        self._proc: subprocess.Popen[str] | None = None
        self._serve_supported: bool | None = None

    def _ensure_started(self) -> bool:
        if self._serve_supported is False:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._proc = subprocess.Popen(
            [self.executable, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            reply = self._rpc({"op": "ping"})
            if reply.get("ok"):
                self._serve_supported = True
                return True
        except Exception:
            pass
        self.close()
        self._serve_supported = False
        return False

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = ""
            if self._proc.stderr is not None:
                err = self._proc.stderr.read().strip()
            raise LibreSolvEError(f"LibreSolvE server terminated unexpectedly. {err}".strip())
        return json.loads(line)

    def solve(
        self,
        source: str,
        overrides: dict[str, float] | None = None,
        outputs: list[str] | None = None,
        auto_units: bool = False,
        strict_units: bool = False,
        base_dir: str = "",
    ) -> dict[str, Any]:
        if self._ensure_started():
            req: dict[str, Any] = {
                "op": "solve",
                "source": source,
                "autoUnits": bool(auto_units),
                "strictUnits": bool(strict_units),
            }
            if overrides:
                req["overrides"] = {k: float(v) for k, v in overrides.items()}
            if outputs is not None:
                req["outputs"] = list(outputs)
            if base_dir:
                req["baseDir"] = base_dir
            reply = self._rpc(req)
            if not reply.get("ok"):
                raise LibreSolvEError(reply.get("error") or "LibreSolvE failed to solve.")
            return reply

        # Fallback for older lse binaries without `serve`
        return self._solve_oneshot(source, overrides or {}, outputs, auto_units, strict_units)

    def _solve_oneshot(
        self,
        source: str,
        overrides: dict[str, float],
        outputs: list[str] | None,
        auto_units: bool,
        strict_units: bool,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="ol_lse_") as tmp:
            src_path = Path(tmp) / "model.lse"
            src_path.write_text(source, encoding="utf-8")
            cmd = [self.executable, "-i", str(src_path), "--json"]
            if auto_units:
                cmd.append("--auto-units")
            if strict_units:
                cmd.append("--strict-units")
            for k, v in overrides.items():
                cmd += ["--set", f"{k}={v:.17g}"]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=CALL_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                raise LibreSolvEError((proc.stderr or proc.stdout or f"lse exited with code {proc.returncode}").strip())
            data = json.loads(proc.stdout)
            if not data.get("succeeded"):
                raise LibreSolvEError(data.get("failureMessage") or "LibreSolvE solve failed.")
            variables = data.get("variables", {})
            if outputs is not None:
                values = {}
                for name in outputs:
                    match = next((v["value"] for k, v in variables.items() if k.lower() == name.lower()), None)
                    if match is None:
                        raise LibreSolvEError(f"Requested output variable '{name}' not found.")
                    values[name] = float(match)
                return {"ok": True, "values": values, "unitSystem": data.get("unitSystem", "")}
            return {"ok": True, "variables": variables, "unitSystem": data.get("unitSystem", "")}

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.poll() is None and self._proc.stdin is not None:
                self._proc.stdin.write('{"op":"quit"}\n')
                self._proc.stdin.flush()
                self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            self._proc = None


class LibreSolvESet:
    """Manages all LibreSolvE Model blocks in a single OctaLink simulation run."""

    def __init__(self, blocks: list[Any]):
        self.blocks = list(blocks)
        self._client: LibreSolvEClient | None = None
        self._cache: dict[Any, tuple[tuple[float, ...], list[float]]] = {}
        if self.blocks:
            exe = getattr(self.blocks[0], "libresolve", {}).get("executable") or str(require_libresolve().executable)
            self._client = LibreSolvEClient(exe)

    def output(self, out_block: Any, t: float, inputs: list[float]) -> float:
        owner = out_block.libresolve_block
        info = owner.libresolve
        key = tuple(float(v) for v in inputs)
        cached = self._cache.get(owner)
        if cached is not None and cached[0] == key:
            return cached[1][out_block.output_index]

        if self._client is None:
            raise LibreSolvEError(f"{owner.name}: LibreSolvE runtime is not initialized.")

        overrides = {name: val for name, val in zip(info["inputs"], key)}
        try:
            reply = self._client.solve(
                source=info["source"],
                overrides=overrides,
                outputs=info["outputs"],
                auto_units=info["auto_units"],
                base_dir=info["base_dir"],
            )
        except LibreSolvEError as exc:
            raise LibreSolvEError(f"{owner.name} at t={t:g}: {exc}") from None

        values_map = reply.get("values", {})
        ordered: list[float] = []
        for name in info["outputs"]:
            val = values_map.get(name)
            if val is None:
                val = next((v for k, v in values_map.items() if k.lower() == name.lower()), None)
            if val is None or not math.isfinite(float(val)):
                raise LibreSolvEError(f"{owner.name}: non-finite or missing output '{name}' at t={t:g}.")
            ordered.append(float(val))
        self._cache[owner] = (key, ordered)
        return ordered[out_block.output_index]

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
