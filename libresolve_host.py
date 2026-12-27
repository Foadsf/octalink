"""Binary pipe host bridging GNU Octave (popen2) to persistent ``lse serve``.

Uses the exact same IEEE-754 little-endian double pipe protocol and Windows ``.alive``
lockfile convention as ``fmu_host.py`` so GNU Octave evaluates LibreSolvE Model blocks
across Windows, Linux, and macOS with zero MEX compilation and sub-millisecond latency.

Protocol (stdin -> host):
  [op, t, u_0, ..., u_{nu-1}]  (double[2 + nu])
    op == 1.0 : evaluate
    op == 0.0 : quit cleanly

Protocol (host -> stdout):
  On success: [0.0, y_0, ..., y_{ny-1}]            (double[1 + ny])
  On error  : [1.0, err_byte_len, 0.0, ...]       (double[1 + ny]) followed by utf-8 bytes
"""
from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path

from libresolve_runtime import LibreSolvEClient

EVALUATE = 1.0
QUIT = 0.0
HOST_START_SECONDS = 30.0


def alive_path(job_file: str) -> str:
    return f"{job_file}.alive"


def _read_exact(stream, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            return b""
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _send_error(out, ny: int, message: str) -> None:
    payload = message.encode("utf-8", errors="replace")
    header = [1.0, float(len(payload))] + [0.0] * max(0, ny - 1)
    out.write(struct.pack(f"<{1 + ny}d", *header[: 1 + ny]))
    out.write(payload)
    out.flush()


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print("Usage: libresolve_host.py <job.json>", file=sys.stderr)
        return 2

    job_file = args[0]
    alive = alive_path(job_file)
    alive_handle = None
    client: LibreSolvEClient | None = None
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    try:
        alive_handle = open(alive, "wb")
        job = json.loads(Path(job_file).read_text(encoding="utf-8"))
        inputs: list[str] = list(job["inputs"])
        outputs: list[str] = list(job["outputs"])
        nu, ny = len(inputs), len(outputs)
        source: str = job["source"]
        base_dir: str = job.get("base_dir", "")
        auto_units: bool = bool(job.get("auto_units", False))

        client = LibreSolvEClient(job["lse"])
        # Ready handshake: 1 double (0.0 = ready)
        stdout.write(struct.pack("<d", 0.0))
        stdout.flush()

        req_fmt = f"<{2 + nu}d"
        req_bytes = 8 * (2 + nu)
        res_fmt = f"<{1 + ny}d"

        while True:
            raw = _read_exact(stdin, req_bytes)
            if not raw:
                break
            vals = struct.unpack(req_fmt, raw)
            op = vals[0]
            if op == QUIT:
                break
            u_vals = vals[2:]
            overrides = {name: float(val) for name, val in zip(inputs, u_vals)}
            try:
                reply = client.solve(
                    source=source,
                    overrides=overrides,
                    outputs=outputs,
                    auto_units=auto_units,
                    base_dir=base_dir,
                )
                vmap = reply.get("values", {})
                ys = []
                for name in outputs:
                    v = vmap.get(name)
                    if v is None:
                        v = next((val for k, val in vmap.items() if k.lower() == name.lower()), None)
                    if v is None:
                        raise RuntimeError(f"Output '{name}' missing from LibreSolvE result.")
                    ys.append(float(v))
                stdout.write(struct.pack(res_fmt, 0.0, *ys))
                stdout.flush()
            except Exception as exc:
                _send_error(stdout, ny, str(exc) or type(exc).__name__)
    except Exception as exc:
        try:
            payload = (str(exc) or type(exc).__name__).encode("utf-8", errors="replace")
            stdout.write(struct.pack("<d", float(len(payload))))
            stdout.write(payload)
            stdout.flush()
        except Exception:
            pass
        return 1
    finally:
        if client is not None:
            client.close()
        if alive_handle is not None:
            try:
                alive_handle.close()
            except Exception:
                pass
        try:
            if os.path.exists(alive):
                os.remove(alive)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
