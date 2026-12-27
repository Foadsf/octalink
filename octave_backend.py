"""GNU Octave subprocess backend and standalone .m export.

Python validates and compiles the detached graph. Octave evaluates the network,
all derivatives, discrete transitions, every RK4 or SDIRK4 state update and the
Newton iterations of algebraic loops. No Oct2Py,
shell, shared Octave session, or Python runtime is needed by exported scripts.
"""
import ast
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import numpy as np


def discover_octave(executable=None):
    """Find a local Octave executable; an explicit override never falls back."""
    override = executable if executable is not None else os.environ.get("OCTALINK_OCTAVE")
    if override:
        candidate = shutil.which(str(override)) or str(override)
        return str(Path(candidate).resolve()) if Path(candidate).is_file() else None
    for name in ("octave-cli", "octave"):
        candidate = shutil.which(name)
        if candidate:
            return candidate
    roots = []
    if os.name == "nt":
        for variable in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            value = os.environ.get(variable)
            if value:
                roots.append(Path(value))
        # AppContainer processes can have a redirected LOCALAPPDATA.
        roots.append(Path.home() / "AppData" / "Local")
        for root in roots:
            for pattern in ("Programs/GNU Octave/Octave-*/mingw64/bin/octave-cli.exe",
                            "GNU Octave/Octave-*/mingw64/bin/octave-cli.exe",
                            "GNU Octave/Octave-*/bin/octave-cli.exe"):
                candidates = sorted(root.glob(pattern), reverse=True)
                if candidates:
                    return str(candidates[0])
    else:
        for candidate in ("/opt/homebrew/bin/octave-cli", "/usr/local/bin/octave-cli",
                          "/usr/bin/octave-cli", "/Applications/Octave.app/Contents/Resources/usr/bin/octave-cli"):
            if Path(candidate).is_file():
                return candidate
    return None


def _number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Octave generation requires finite real numbers.")
    return format(value, ".17g")


def _matrix_literal(value):
    a = np.asarray(value, dtype=float)
    if not a.size:
        return "zeros(0,1)" if a.ndim == 1 else f"zeros({a.shape[0]},{a.shape[1]})"
    if a.ndim == 1:
        a = a.reshape(1, -1)
    return "[" + ";".join(",".join(_number(v) for v in row) for row in a) + "]"


def _string(value):
    # User labels/path strings are data, never Octave syntax. UTF-8 byte vectors
    # handle apostrophes, line breaks, and non-ASCII without source injection.
    return "char([" + ",".join(str(v) for v in str(value).encode("utf-8")) + "])"


def translate_expression(expression, signal="u_vec", variables=None):
    """Translate only the same bounded arithmetic AST accepted by the engine.

    Model Workspace variables are embedded as their resolved numeric values.
    """
    from octalink_engine_support import parse_expression
    variables = variables or {}
    tree = parse_expression(expression, allow_signal=True, variable_names=frozenset(variables))

    def emit(node):
        if isinstance(node, ast.Constant):
            code = _number(node.value)
        elif isinstance(node, ast.Name):
            builtin = {"u": f"{signal}(1)", "t": "t", "pi": "pi", "e": "exp(1)"}
            code = builtin[node.id] if node.id in builtin else _number(variables[node.id])
        elif isinstance(node, ast.Subscript):
            code = f"{signal}({node.slice.value + 1})"
        elif isinstance(node, ast.UnaryOp):
            code = f"({'-' if isinstance(node.op, ast.USub) else '+'}{emit(node.operand)})"
        elif isinstance(node, ast.BinOp):
            left, right = emit(node.left), emit(node.right)
            if isinstance(node.op, ast.Pow):
                literal = node.right.value if isinstance(node.right, ast.Constant) else None
                # A small positive integer power of a finite real stays real;
                # overflow is caught by the evaluator's vectorised check.
                code = (f"({left}^{right})" if type(literal) is int and 1 <= literal <= 8
                        else f"ol_power({left},{right})")
            elif isinstance(node.op, ast.Mod):
                code = f"ol_mod({left},{right})"
            elif isinstance(node.op, ast.Div):
                code = f"ol_chk({left}/{right})"
            else:
                operator = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}[type(node.op)]
                code = f"({left}{operator}{right})"
        else:
            name, args = node.func.id, [emit(a) for a in node.args]
            if name in ("min", "max"):
                if len(args) < 2:
                    raise ValueError(f"{name} requires at least two scalar arguments.")
                code = f"{name}([{','.join(args)}])"
            elif name == "log" and len(args) == 2:
                code = f"ol_chk(ol_chk(log({args[0]}))/ol_chk(log({args[1]})))"
            else:
                if len(args) != 1:
                    raise ValueError(f"{name} requires one argument.")
                code = f"{name}({args[0]})"
                if name in ("log", "sqrt", "asin", "acos", "exp"):
                    code = f"ol_chk({code})"
        # Operands are scalars by construction. Functions that can leave the
        # real domain, division and power are checked where they occur (as the
        # Python engine does); the evaluator's vectorised check covers the rest.
        return code
    return emit(tree)


def _compile(document, specs, cancel_check=None):
    # Deferred import avoids GUI/backend import cycles. The compiler itself
    # touches detached records only; no QWidget or Octave process is created.
    from mvp_model import detached_graph
    from octalink_gui import SimulationEngine
    from libresolve_support import resolve_blocks as resolve_lse_blocks
    from modelica_support import resolve_blocks
    engine = SimulationEngine()
    scene = detached_graph(document, specs)
    resolve_blocks(scene, cancel_check)
    resolve_lse_blocks(scene, cancel_check)
    compiled = engine.compile_graph(scene)
    blocks, sources, parsed, slices, ss, direct, order, nstates = compiled
    stop, dt = float(document.get("stop_time", 10)), float(document.get("dt", .01))
    max_intervals = 250000
    if not math.isfinite(stop / dt) or stop / dt > max_intervals:
        raise ValueError("Simulation exceeds 250000 time intervals; increase dt.")
    sinks = [b for b in blocks if b.block_type in ("Scope", "To CSV", "Display", "XY Graph", "To Workspace")]
    periods = {b: parsed[b]["sample_time"] for b in blocks
               if b.block_type in engine.DISCRETE_BLOCKS}
    times = [i * dt for i in range(int(math.floor(stop / dt)) + 1)] + [stop]
    for ts in set(periods.values()):
        ratio = stop / ts
        if not math.isfinite(ratio) or ratio > max_intervals:
            raise ValueError("Sample time requires more than 250000 intervals.")
        if len(times) + int(math.floor(ratio)) + 1 > 4 * max_intervals:
            raise ValueError("Combined sample schedule is too large.")
        times.extend(i * ts for i in range(int(math.floor(ratio)) + 1))
    events = engine.source_events(blocks, parsed, stop)
    times.extend(events)
    epsilon = 16 * np.finfo(float).eps * stop
    schedule = []
    for t in sorted(times):
        if t > stop:
            continue
        if not schedule or t - schedule[-1] > epsilon:
            schedule.append(t)
        elif t == stop or t in events:
            schedule[-1] = t
    if len(schedule) > max_intervals + 1:
        raise ValueError("Combined sample schedule exceeds 250000 intervals.")
    if len(schedule) * max(1, len(sinks)) > 2000000:
        raise ValueError("Scope result allocation is too large.")
    labels = {b.block_id: engine._resolve_scope_labels(b, sources) for b in sinks}
    return engine, compiled, schedule, periods, events, epsilon, sinks, labels


_HELPERS = r'''
function y = ol_power(a,b)
  if abs(b) > 1024, error('OctaLink: exponent magnitude exceeds 1024'); endif
  y = ol_chk(a^b);
endfunction
function y = ol_chk(y)
  if ~isreal(y) || ~isfinite(y)
    error('OctaLink: expression left the finite real domain');
  endif
endfunction
function ol_fail(t, names, values)
  % Called only after the vectorised check failed: name the first bad block.
  for k = 1:numel(values)
    if ~isreal(values{k}) || any(~isfinite(values{k}(:)))
      error('OctaLink: %s: non-finite or complex signal at t=%g; reduce dt or check model', names{k}, t);
    endif
  endfor
  error('OctaLink: non-finite or complex state derivative at t=%g; reduce dt or check model', t);
endfunction
function y = ol_mod(a,b)
  if b == 0, error('OctaLink: division by zero'); endif
  y = mod(a,b);
endfunction
function ol_finite(x)
  if ~isreal(x) || any(~isfinite(x(:)))
    error('OctaLink: non-finite or complex signal/state; reduce dt or check model');
  endif
endfunction
function y = ol_pulse(t,a,p,w,ph)
  % Same edge arithmetic as the Python engine and C export.
  if t < ph, y = 0; return; endif
  k = floor((t-ph)/p);
  if ph + k*p > t, k = k-1; elseif ph + (k+1)*p <= t, k = k+1; endif
  if t < ph + k*p + p*w/100, y = a; else y = 0; endif
endfunction
'''


def _sdirk4_helper():
    from octalink_engine_support import (SDIRK4_A, SDIRK4_C, SDIRK4_GAMMA, SQRT_EPS,
                                         STAGE_NEWTON_ITERATIONS, STAGE_NEWTON_TOLERANCE)
    rows = ", ".join("[" + ",".join(_number(a) for a in row) + "]" for row in SDIRK4_A)
    return f'''
function y = ol_sdirk4(t,x,z,hits,f0,h,t_end)
  % SDIRK4 (Hairer-Wanner, L-stable, stiffly accurate): the Python engine's
  % sdirk4_step, operation for operation. One numerical Jacobian per step.
  A = {{{rows}}};
  c = [{",".join(_number(v) for v in SDIRK4_C)}];
  n = numel(x); Jm = zeros(n);
  for j = 1:n
    xp = x; d = {_number(SQRT_EPS)}*max(1,abs(x(j))); xp(j) = xp(j) + d;
    Jm(:,j) = (ol_evaluate(t,xp,z,false,hits) - f0)/d;
  endfor
  gh = {_number(SDIRK4_GAMMA)}*h; M = eye(n) - gh*Jm;
  if any(~isfinite(M(:))) || rcond(M) < eps
    error('OctaLink: implicit SDIRK4 iteration matrix is singular at t=%g; reduce dt or check the model', t);
  endif
  K = zeros(n,numel(c)); prev = f0;
  for s = 1:numel(c)
    base = x;
    for j = 1:s-1, base = base + (h*A{{s}}(j))*K(:,j); endfor
    if s == numel(c), ts = t_end; else ts = t + c(s)*h; endif
    y = base + gh*prev; ok = false;
    for it = 1:{STAGE_NEWTON_ITERATIONS}
      inc = M\\(-(y - base - gh*ol_evaluate(ts,y,z,false,hits)));
      y = y + inc;
      if any(~isfinite(y)), break; endif
      if max(abs(inc)) <= {_number(STAGE_NEWTON_TOLERANCE)}*(1 + max(abs(y))), ok = true; break; endif
    endfor
    if any(~isfinite(y))
      error('OctaLink: non-finite implicit SDIRK4 stage at t=%g; reduce dt or check the model', t);
    elseif ~ok
      error('OctaLink: implicit SDIRK4 Newton iteration did not converge at t=%g; reduce dt', t);
    endif
    prev = (y - base)/gh; K(:,s) = prev;
  endfor
endfunction
'''


def _loop_helpers():
    from octalink_engine_support import (LOOP_MIN_STEP, LOOP_NEWTON_ITERATIONS, LOOP_STALL_TOLERANCE,
                                         LOOP_TOLERANCE, SQRT_EPS)
    return f'''
function z = ol_newton(f, z, name, t)
  % Newton on the loop-cut signals, as solve_algebraic_loop in the Python engine.
  r = f(z);
  if any(~isfinite(r)), error('OctaLink: algebraic loop at %s: non-finite residual at t=%g', name, t); endif
  for iteration = 1:{LOOP_NEWTON_ITERATIONS}
    scale = 1 + max(abs(z)); nr = max(abs(r));
    if nr <= {_number(LOOP_TOLERANCE)}*scale, return; endif
    n = numel(z); Jm = zeros(n);
    for j = 1:n
      zp = z; d = {_number(SQRT_EPS)}*max(1,abs(z(j))); zp(j) = zp(j) + d;
      Jm(:,j) = (f(zp) - r)/d;
    endfor
    if any(~isfinite(Jm(:))) || rcond(Jm) < eps
      error('OctaLink: algebraic loop at %s: the loop Jacobian is singular at t=%g; the loop has no unique solution', name, t);
    endif
    step = Jm\\(-r); fraction = 1;
    while true
      trial = z + fraction*step; tr = f(trial);
      if all(isfinite(tr)), tn = max(abs(tr)); else tn = Inf; endif
      if tn < nr || fraction <= {_number(LOOP_MIN_STEP)}, break; endif
      fraction = fraction/2;
    endwhile
    if ~(tn < nr)
      if nr <= {_number(LOOP_STALL_TOLERANCE)}*scale, return; endif
      error('OctaLink: algebraic loop at %s: Newton iteration stalled at t=%g (residual %g)', name, t, nr);
    endif
    z = trial; r = tr;
  endfor
  error('OctaLink: algebraic loop at %s: Newton iteration did not converge at t=%g', name, t);
endfunction
'''


def _ode45_helper():
    from octalink_engine_support import ODE45_ATOL, ODE45_MAX_SUBSTEPS, ODE45_RTOL
    return f'''
function r = ol_clamp_t(tv, t_target, t_lim)
  if tv >= t_target, r = t_lim; else r = tv; endif
endfunction
function x_cur = ol_ode45(t_start,x_start,z,hits,f_start,t_target,t_end_limit)
  % Adaptive Dormand-Prince RK4(5) matching MATLAB/Simulink ode45.
  t_cur = t_start; x_cur = x_start; k1 = f_start;
  span = t_target - t_start;
  if span <= 0, return; endif
  h = span; h_min = max(1e-12, span*1e-9);
  sub = 0;
  while t_cur < t_target - 1e-15*max(1, abs(t_target))
    sub = sub + 1;
    if sub > {ODE45_MAX_SUBSTEPS}
      error('OctaLink: adaptive ode45 exceeded max substeps at t=%g; switch to SDIRK4', t_cur);
    endif
    rem = t_target - t_cur;
    if h > rem, h = rem; endif
    te = @(tv) ol_clamp_t(tv, t_target, t_end_limit);
    k2 = ol_evaluate(te(t_cur + h/5), x_cur + h*(1/5)*k1, z, false, hits);
    k3 = ol_evaluate(te(t_cur + 3*h/10), x_cur + h*(3/40*k1 + 9/40*k2), z, false, hits);
    k4 = ol_evaluate(te(t_cur + 4*h/5), x_cur + h*(44/45*k1 - 56/15*k2 + 32/9*k3), z, false, hits);
    k5 = ol_evaluate(te(t_cur + 8*h/9), x_cur + h*(19372/6561*k1 - 25360/2187*k2 + 64448/6561*k3 - 212/729*k4), z, false, hits);
    k6 = ol_evaluate(te(t_cur + h), x_cur + h*(9017/3168*k1 - 355/33*k2 + 46732/5247*k3 + 49/176*k4 - 5103/18656*k5), z, false, hits);
    y5 = x_cur + h*(35/384*k1 + 500/1113*k3 + 125/192*k4 - 2187/6784*k5 + 11/84*k6);
    k7 = ol_evaluate(te(t_cur + h), y5, z, false, hits);
    y4 = x_cur + h*(5179/57600*k1 + 7571/16695*k3 + 393/640*k4 - 92097/339200*k5 + 187/2100*k6 + 1/40*k7);
    if any(~isfinite(y5)) || any(~isfinite(y4))
      h = h * 0.25;
      if h < h_min, error('OctaLink: non-finite ode45 stage at t=%g', t_cur); endif
      continue;
    endif
    sc = {_number(ODE45_ATOL)} + {_number(ODE45_RTOL)}*max(abs(x_cur), abs(y5));
    err = sqrt(mean(((y5 - y4)./sc).^2));
    if err <= 1 || h <= h_min
      t_cur = t_cur + h; x_cur = y5; k1 = k7;
      if err == 0, fac = 4; else fac = min(4, max(0.2, 0.9*(err^-0.2))); endif
      h = max(h_min, h*fac);
    else
      h = max(h_min, h*max(0.1, 0.9*(err^-0.2)));
    endif
  endwhile
endfunction
'''


def _ode23_helper():
    from octalink_engine_support import ODE45_MAX_SUBSTEPS
    return f'''
function r = ol_clamp_t(tv, t_target, t_lim)
  if tv >= t_target, r = t_lim; else r = tv; endif
endfunction
function x_cur = ol_ode23(t_start,x_start,z,hits,f_start,t_target,t_end_limit)
  % Adaptive Bogacki-Shampine RK2(3) matching MATLAB/Simulink ode23.
  t_cur = t_start; x_cur = x_start; k1 = f_start;
  span = t_target - t_start;
  if span <= 0, return; endif
  h = span; h_min = max(1e-12, span*1e-9);
  sub = 0;
  while t_cur < t_target - 1e-15*max(1, abs(t_target))
    sub = sub + 1;
    if sub > {ODE45_MAX_SUBSTEPS}
      error('OctaLink: adaptive ode23 exceeded max substeps at t=%g; switch to SDIRK4', t_cur);
    endif
    rem = t_target - t_cur;
    if h > rem, h = rem; endif
    te = @(tv) ol_clamp_t(tv, t_target, t_end_limit);
    k2 = ol_evaluate(te(t_cur + 0.5*h), x_cur + 0.5*h*k1, z, false, hits);
    k3 = ol_evaluate(te(t_cur + 0.75*h), x_cur + 0.75*h*k2, z, false, hits);
    y3 = x_cur + h*((2/9)*k1 + (1/3)*k2 + (4/9)*k3);
    k4 = ol_evaluate(te(t_cur + h), y3, z, false, hits);
    y2 = x_cur + h*((7/24)*k1 + (1/4)*k2 + (1/3)*k3 + (1/8)*k4);
    if any(~isfinite(y3)) || any(~isfinite(y2))
      h = h*0.25;
      if h < h_min, error('OctaLink: non-finite ode23 stage at t=%g', t_cur); endif
      continue;
    endif
    sc = 1e-7 + 1e-4*max(abs(x_cur), abs(y3));
    err = sqrt(mean(((y3 - y2)./sc).^2));
    if err <= 1 || h <= h_min
      t_cur = t_cur + h; x_cur = y3; k1 = k4;
      if err == 0, fac = 4; else fac = min(4, max(0.2, 0.9*(err^(-1/3)))); endif
      h = max(h_min, h*fac);
    else
      h = max(h_min, h*max(0.1, 0.9*(err^(-1/3))));
    endif
  endwhile
endfunction
'''


def _solver_step(solver):
    """Octave statements that advance x by one step of the solver, given k1."""
    if solver == "sdirk4":
        return ["x=ol_sdirk4(t,x,z,hits,k1,h,t_end);"]
    if solver == "ode45":
        return ["x=ol_ode45(t,x,z,hits,k1,tn,t_end);"]
    if solver == "ode23":
        return ["x=ol_ode23(t,x,z,hits,k1,tn,t_end);"]
    if solver == "ode1":
        return ["x=x+h*k1;"]
    if solver == "ode2":
        return ["k2=ol_evaluate(t_end,x+h*k1,z,false,hits);", "x=x+0.5*h*(k1+k2);"]
    return ["k2=ol_evaluate(t+h/2,x+h*k1/2,z,false,hits);",
            "k3=ol_evaluate(t+h/2,x+h*k2/2,z,false,hits);",
            "k4=ol_evaluate(t_end,x+h*k3,z,false,hits);",
            "x=x+h*(k1+2*k2+2*k3+k4)/6;"]


def _fmu_helpers(solver, epsilon):
    """Modelica blocks in Octave: the host protocol and the events of fmu_runtime.FmuSet.

    Octave integrates the FMU's states with everything else; the FMU itself runs
    in the same host process as for the Python engine, reached through popen2.
    """
    import fmu_runtime as runtime
    from fmu_host import ACCEPT, EVALUATE, EVENT, HOST_START_SECONDS, INITIALIZE
    step = "\n  ".join(_solver_step(solver))
    return f'''
function flag = ol_fmu_request(k, op, t, x, u)
  global OL_FMU
  f = OL_FMU{{k}};
  fwrite(f.in, [op; t; x(:); u(:)], 'double', 0, 'ieee-le'); fflush(f.in);
  flag = ol_fmu_receive(k, x, u, t);
endfunction
function r = ol_fmu_read(f, count)
  % popen2 gives a pipe that does not wait: no data yet looks like the end of the
  % file, and a long reply arrives in pieces that need not end between two numbers.
  r = zeros(0,1,'uint8'); polls = 0; ended = false; started = tic();
  while numel(r) < count
    more = fread(f.out, count - numel(r), 'uint8=>uint8');
    r = [r; more];
    if isempty(more)
      if ended
        error('OctaLink: %s: the FMU process ended', f.name);
      endif
      fclear(f.out); polls++;
      if polls > 2000
        pause(0.002);
        if mod(polls, 50) == 0, ended = ol_fmu_ended(f, started); endif
      endif
    endif
  endwhile
endfunction
function ended = ol_fmu_ended(f, started)
  if ~ispc()
    ended = waitpid(f.pid, WNOHANG) ~= 0;
  elseif exist(f.alive, 'file')
    % waitpid always waits on Windows. The host keeps this file open, and Windows
    % deletes a file only when no process has it open.
    ended = unlink(f.alive) == 0;
  else
    ended = toc(started) > {HOST_START_SECONDS};
  endif
endfunction
function flag = ol_fmu_receive(k, x, u, t)
  global OL_FMU
  f = OL_FMU{{k}}; r = typecast(ol_fmu_read(f, 8*f.size), 'double');
  if r(1) ~= 0
    error('OctaLink: %s: %s', f.name, char(ol_fmu_read(f, r(2))'));
  endif
  f.next = r(2); flag = r(3) ~= 0; n = 3;
  f.y = r(n+1:n+f.ny); n = n + f.ny;
  f.dx = r(n+1:n+f.nx); n = n + f.nx;
  f.z = r(n+1:n+f.nz); n = n + f.nz;
  f.x = r(n+1:n+f.nx); f.u = u(:); f.t = t;
  OL_FMU{{k}} = f;
endfunction
function ol_fmu_evaluate(k, t, x, u)
  global OL_FMU
  f = OL_FMU{{k}};
  if ~(isequal(t, f.t) && isequal(x, f.x) && isequal(u, f.u))
    ol_fmu_request(k, {EVALUATE}, t, x, u);
  endif
endfunction
function y = ol_fmu_output(k, t, x, port, which, values)
  % Inputs this output does not depend on keep their latest values.
  global OL_FMU
  u = OL_FMU{{k}}.u; u(which) = values;
  ol_fmu_evaluate(k, t, x, u);
  y = OL_FMU{{k}}.y(port);
endfunction
function dx = ol_fmu_derivatives(k, t, x, u)
  global OL_FMU
  ol_fmu_evaluate(k, t, x, u);
  dx = OL_FMU{{k}}.dx;
endfunction
function ol_fmu_settle(k)
  global OL_FMU
  OL_FMU{{k}}.above = OL_FMU{{k}}.z > 0;
  OL_FMU{{k}}.event_inputs = OL_FMU{{k}}.u(OL_FMU{{k}}.discrete);
  OL_FMU{{k}}.asked = false;
endfunction
function names = ol_fmu_names()
  global OL_FMU
  names = strjoin(cellfun(@(f) f.name, OL_FMU, 'UniformOutput', false), ', ');
endfunction
function x = ol_fmu_initialize(t, x, z, hits)
  % Initial states that agree with the inputs the diagram gives the models.
  global OL_FMU
  for iteration = 1:{runtime.INITIAL_ITERATIONS} + numel(OL_FMU)
    used = cell(size(OL_FMU));
    for k = 1:numel(OL_FMU)
      used{{k}} = OL_FMU{{k}}.u;
      ol_fmu_request(k, {INITIALIZE}, t, zeros(OL_FMU{{k}}.nx,1), used{{k}});
      ol_fmu_settle(k);
      x(OL_FMU{{k}}.states) = OL_FMU{{k}}.x;
    endfor
    ol_evaluate(t, x, z, true, hits);
    settled = true;
    for k = 1:numel(OL_FMU)
      settled = settled && all(abs(used{{k}} - OL_FMU{{k}}.u) <= {_number(runtime.INITIAL_TOLERANCE)}*(1 + abs(OL_FMU{{k}}.u)));
    endfor
    if settled, return; endif
  endfor
  error(['OctaLink: %s: the initial values of the Modelica blocks and of their inputs do not settle. ' ...
         'Give the model fixed start values or put a delay in the loop'], ol_fmu_names());
endfunction
function [x, changed] = ol_fmu_events(t, x)
  global OL_FMU
  changed = false;
  for k = 1:numel(OL_FMU)
    f = OL_FMU{{k}};
    if f.asked || f.next <= t + {_number(epsilon)} || any((f.z > 0) ~= f.above) || any(f.event_inputs ~= f.u(f.discrete))
      ol_fmu_request(k, {EVENT}, min(t, f.next), f.x, f.u);
      ol_fmu_settle(k);
      x(f.states) = OL_FMU{{k}}.x; changed = true;
    endif
  endfor
endfunction
function [k1, z, out, x] = ol_fmu_settled(t, x, z0, update, hits)
  % Evaluate at t and handle events until none is left. Every repetition starts
  % from the discrete values z0 held before this step.
  for iteration = 1:{runtime.EVENT_ITERATIONS}
    [k1, z, out] = ol_evaluate(t, x, z0, update, hits);
    [x, changed] = ol_fmu_events(t, x);
    if ~changed, return; endif
  endfor
  error('OctaLink: %s: events at t=%g do not settle after {runtime.EVENT_ITERATIONS} iterations', ol_fmu_names(), t);
endfunction
function x = ol_step(t, x, z, hits, k1, tn, t_end)
  h = tn - t;
  {step}
  ol_finite(x);
endfunction
function [values, changed] = ol_fmu_indicators()
  % Margins of all indicators: positive before an event, not after it.
  global OL_FMU
  values = zeros(0,1); changed = false(0,1);
  for k = 1:numel(OL_FMU)
    f = OL_FMU{{k}}; sides = 2*f.above - 1;
    values = [values; f.z.*sides]; changed = [changed; (f.z > 0) ~= f.above];
  endfor
endfunction
function x = ol_fmu_advance(t, x, z, hits, k1, tn, t_end)
  % From t to tn, stopping at every event of a model on the way.
  global OL_FMU
  t0 = t;
  for event = 1:{runtime.INTERVAL_EVENTS}
    target = tn; limit = t_end;
    next = min(cellfun(@(f) f.next, OL_FMU));
    if next < tn - {_number(epsilon)}, target = next; limit = next; endif
    low_z = ol_fmu_indicators();
    reached = ol_step(t, x, z, hits, k1, target, limit);
    ol_evaluate(limit, reached, z, false, hits);
    [high_z, changed] = ol_fmu_indicators();
    if any(changed)
      [located, reached] = ol_fmu_locate(t, x, z, hits, k1, target, reached, low_z, high_z, changed);
      if located < target, target = located; limit = located; endif
      ol_evaluate(limit, reached, z, false, hits);
    endif
    for k = 1:numel(OL_FMU)
      OL_FMU{{k}}.asked = ol_fmu_request(k, {ACCEPT}, limit, OL_FMU{{k}}.x, OL_FMU{{k}}.u);
    endfor
    x = reached;
    if target >= tn - {_number(epsilon)}, return; endif
    [k1, ~, ~, x] = ol_fmu_settled(target, x, z, false, hits);
    t = target;
  endfor
  error('OctaLink: %s: more than {runtime.INTERVAL_EVENTS} events between t=%g and t=%g; the model is chattering', ol_fmu_names(), t0, tn);
endfunction
function [high, state] = ol_fmu_locate(t, x, z, hits, k1, target, reached, low_z, high_z, changed)
  % First sign change of an indicator in (t, target], by the Illinois method.
  low = t; high = target; state = reached;
  low_weight = 1; high_weight = 1; side = 0;
  tolerance = {_number(runtime.LOCATE_TOLERANCE)}*max(1, abs(t));
  for iteration = 1:{runtime.LOCATE_ITERATIONS}
    if high - low <= tolerance, return; endif
    before = low_weight*min(low_z(changed)); after = high_weight*min(high_z(changed));
    if before > 0 && after < 0, fraction = before/(before - after); else fraction = 0.5; endif
    guard = min(0.1, 0.25*tolerance/(high - low));
    middle = low + min(1 - guard, max(guard, fraction))*(high - low);
    if ~(low < middle && middle < high), return; endif
    trial = ol_step(t, x, z, hits, k1, middle, middle);
    ol_evaluate(middle, trial, z, false, hits);
    [values, crossings] = ol_fmu_indicators();
    if any(crossings)
      high = middle; high_z = values; state = trial; changed = crossings;
      high_weight = 1; if side == 1, low_weight /= 2; else low_weight = 1; endif
      side = 1;
    else
      low = middle; low_z = values;
      low_weight = 1; if side == -1, high_weight /= 2; else high_weight = 1; endif
      side = -1;
    endif
  endfor
endfunction
'''


def _lse_helpers():
    """LibreSolvE Model blocks in Octave: persistent binary pipe host over popen2."""
    from libresolve_host import EVALUATE, HOST_START_SECONDS
    return f'''
function r = ol_lse_read(f, count)
  r = zeros(0,1,'uint8'); polls = 0; ended = false; started = tic();
  while numel(r) < count
    more = fread(f.out, count - numel(r), 'uint8=>uint8');
    r = [r; more];
    if isempty(more)
      if ended
        error('OctaLink: %s: the LibreSolvE host process ended', f.name);
      endif
      fclear(f.out); polls++;
      if polls > 2000
        pause(0.002);
        if mod(polls, 50) == 0, ended = ol_lse_ended(f, started); endif
      endif
    endif
  endwhile
endfunction
function ended = ol_lse_ended(f, started)
  if ~ispc()
    ended = waitpid(f.pid, WNOHANG) ~= 0;
  elseif exist(f.alive, 'file')
    ended = unlink(f.alive) == 0;
  else
    ended = toc(started) > {HOST_START_SECONDS};
  endif
endfunction
function ol_lse_ready(k)
  global OL_LSE
  f = OL_LSE{{k}};
  code = typecast(ol_lse_read(f, 8), 'double');
  if code ~= 0
    error('OctaLink: %s: %s', f.name, char(ol_lse_read(f, code)'));
  endif
endfunction
function y = ol_lse_output(k, t, port, values)
  global OL_LSE
  f = OL_LSE{{k}};
  u = values(:);
  if ~(f.evaluated && isequal(u, f.u))
    fwrite(f.in, [{EVALUATE}; t; u], 'double', 0, 'ieee-le'); fflush(f.in);
    r = typecast(ol_lse_read(f, 8 * (1 + f.ny)), 'double');
    if r(1) ~= 0
      error('OctaLink: %s: %s', f.name, char(ol_lse_read(f, r(2))'));
    endif
    f.y = r(2:end);
    f.u = u;
    f.evaluated = true;
    OL_LSE{{k}} = f;
  endif
  y = OL_LSE{{k}}.y(port);
endfunction'''


def _lse_setup(libresolve, jobs):
    """Octave statements that start one persistent host process per LibreSolvE block."""
    from libresolve_host import alive_path
    from libresolve_support import host_command, host_job
    lines = ["global OL_LSE", "OL_LSE = cell(1,%d);" % len(libresolve)]
    for k, block in enumerate(libresolve, 1):
        name = f"lse_{block.block_id}.json"
        job = host_job(block)
        jobs[name] = json.dumps(job)
        program, *arguments = host_command(name)
        lines += [
            f"[to_lse,from_lse,pid] = popen2({_string(program)}, {{{','.join(map(_string, arguments))}}});",
            f"f = struct('name',{_string(block.name)},'in',to_lse,'out',from_lse,'pid',pid,"
            f"'ny',{len(job['outputs'])},'alive',{_string(alive_path(name))},'u',[],'y',[],'evaluated',false);",
            f"OL_LSE{{{k}}} = f; ol_lse_ready({k});",
        ]
    return lines


def _fmu_setup(modelica, parsed, slices, jobs):
    """Octave statements that start one host process per Modelica block.

    ``jobs`` receives the files the hosts read, by name relative to the script.
    """
    from fmu_host import alive_path
    from modelica_support import host_command, host_job
    lines = ["global OL_FMU", "OL_FMU = cell(1,%d);" % len(modelica)]
    for k, block in enumerate(modelica, 1):
        description = block.modelica
        name = f"fmu_{block.block_id}.json"
        jobs[name] = json.dumps(host_job(block, parsed[block]["values"]))
        program, *arguments = host_command(name)
        states = slices.get(block, slice(0, 0))
        inputs = description["inputs"]
        discrete = [i for i, p in enumerate(inputs, 1) if p["type"] != "Real" or p["discrete"]]
        lines += [f"[to_fmu,from_fmu,pid] = popen2({_string(program)}, {{{','.join(map(_string, arguments))}}});",
                  f"f = struct('name',{_string(block.name)},'in',to_fmu,'out',from_fmu,'pid',pid,'nx',{description['states']},"
                  f"'ny',{len(description['outputs'])},'nz',{description['indicators']},"
                  f"'size',{3 + len(description['outputs']) + 2 * description['states'] + description['indicators']},"
                  f"'alive',{_string(alive_path(name))},'t',NaN,'y',[],'dx',[],'z',[],'x',[],'next',Inf,'asked',false,'above',[],'event_inputs',[]);",
                  f"f.u = {_matrix_literal([p['start'] for p in inputs])}(:); f.discrete = {_matrix_literal(discrete)}(:);",
                  f"f.states = ({states.start + 1}:{states.stop})';",
                  f"OL_FMU{{{k}}} = f; ol_fmu_receive({k}, zeros(f.nx,1), f.u, NaN);"]
    return lines


def _generate(document, specs, standalone=False, cancel_check=None, jobs=None):
    from octalink_engine_support import SOLVERS
    solver = document.get("solver", "rk4")
    if solver not in SOLVERS:
        raise ValueError(f"Solver must be one of: {', '.join(SOLVERS)}.")
    engine, compiled, schedule, periods, events, epsilon, sinks, labels = _compile(document, specs, cancel_check)
    blocks, sources, parsed, slices, ss, direct, order, nstates = compiled
    modelica = [b for b in blocks if b.block_type == "Modelica Model"]
    if modelica and standalone:
        raise ValueError(f"{', '.join(b.name for b in modelica)}: a standalone .m script cannot contain a Modelica block, "
                         "because the compiled model runs in a process of its own that needs Python. "
                         "Simulate the diagram with the GNU Octave engine instead.")
    libresolve = [b for b in blocks if b.block_type == "LibreSolvE Model"]
    if libresolve and standalone:
        raise ValueError(f"{', '.join(b.name for b in libresolve)}: a standalone .m script cannot contain a LibreSolvE block, "
                         "because the equation model is solved via the external lse CLI host. "
                         "Simulate the diagram with the GNU Octave engine instead.")
    fmu_index = {b: k for k, b in enumerate(modelica, 1)}
    lse_index = {b: k for k, b in enumerate(libresolve, 1)}
    index = {b: i + 1 for i, b in enumerate(blocks)}
    discrete_tf = ("Discrete Transfer Fcn", "Discrete Zero-Pole")
    # Discrete transfer states live in z after the per-block held values.
    dstate, offset = {}, len(blocks)
    for b in blocks:
        if b.block_type in discrete_tf:
            n = ss[b][0].shape[0]
            dstate[b] = (offset + 1, offset + n)
            offset += n

    def source(conn):
        # Signals are plain locals: scalars, or column vectors for Mux/vector
        # blocks. Widths were fixed by the compiler, so no runtime wrappers.
        b, port = conn
        value = f"v_{index[b]}"
        return value + f"({port + 1})" if b.block_type == "Demux" else value

    def state(b):
        sl = slices[b]
        return f"x({sl.start + 1}:{sl.stop})" if sl.stop - sl.start > 1 else f"x({sl.start + 1})"

    def fmu_states(b):
        return state(b) if b in slices else "zeros(0,1)"

    evaluated = [b for b in blocks if not direct[b]] + order
    loops = engine.algebraic_loops
    loop_of = {b: k for k, loop in enumerate(loops, 1) for b in loop.members}
    # Signals ol_run needs at major steps: sinks, and inputs captured by
    # Unit Delay / discrete transfer blocks at their sample hits.
    export_slot = {}
    for code in [f"v_{index[s]}" for s in sinks] + [source(sources[b][0]) for b in blocks
                                                   if b.block_type == "Unit Delay" or b in dstate]:
        export_slot.setdefault(code, len(export_slot) + 1)
    # Octave rebuilds a matrix literal on every evaluation; constant matrices
    # are created once in persistent variables (measured: the dominant cost).
    constants = []

    def _hoisted(value):
        a = np.asarray(value, dtype=float)
        if a.size == 1:
            return _number(a.ravel()[0])
        constants.append(_matrix_literal(a))
        return f"K{len(constants)}"

    def _inline(value):
        a = np.asarray(value, dtype=float)
        return _number(a.ravel()[0]) if a.size == 1 else _matrix_literal(a)

    lines = ["1; % OctaLink standalone script: GNU Octave 7+; all integration executes here.",
             "% Generated from the validated detached model; no Python required.", _HELPERS]
    if loops:
        lines.append(_loop_helpers())
    if solver == "sdirk4":
        lines.append(_sdirk4_helper())
    elif solver == "ode45":
        lines.append(_ode45_helper())
    elif solver == "ode23":
        lines.append(_ode23_helper())
    if modelica:
        lines.append(_fmu_helpers(solver, epsilon))
    if libresolve:
        lines.append(_lse_helpers())
    evaluate_lines = ["function [dx,z,out] = ol_evaluate(t,x,z,update,hits)",
                      "%CONSTANTS%",
                      f"dx = zeros({nstates},1);"]

    def emit(b, lines, target, _matrix):
        """Append block b's output computation, assigning it to ``target``."""
        i, kind, p = index[b], b.block_type, parsed[b]
        num = lambda key: _number(p[key])
        raw = [source(c) for c in sources[b]]
        u = raw[0] if raw else "0"
        if kind == "Step":
            lines.append(f"if t >= {num('step_time')}, {target}={num('final_val')}; else {target}={num('initial_val')}; endif")
            expression = None
        elif kind == "Sine Wave":
            expression = f"{num('amplitude')}*sin({num('frequency')}*t+{num('phase')})"
        elif kind == "Constant":
            expression = num("value")
        elif kind == "Pulse Generator":
            expression = (f"ol_pulse(t,{num('amplitude')},{num('period')},{num('pulse_width')},"
                          f"{num('phase_delay')})")
        elif kind == "Ramp":
            lines.append(f"if t >= ({num('start_time')}), {target}=({num('initial_output')})+({num('slope')})*(t-({num('start_time')})); else {target}=({num('initial_output')}); endif")
            expression = None
        elif kind == "Clock":
            expression = "t"
        elif kind == "Chirp Signal":
            t1_v = max(1e-9, p["t1"])
            k_c = (p["f1"] - p["f0"]) / t1_v
            expression = f"{num('amplitude')}*sin(2*pi*({num('f0')}*t+0.5*{_number(k_c)}*t*t))"
        elif kind == "Derivative":
            expression = f"({u}-{state(b)})/({num('tau')})"
        elif kind == "Dead Zone":
            lines.append(f"if {u}<({num('start')}), {target}={u}-({num('start')}); elseif {u}>({num('end')}), {target}={u}-({num('end')}); else {target}=0; endif")
            expression = None
        elif kind == "Abs":
            expression = f"abs({u})"
        elif kind == "Sign":
            expression = f"sign({u})"
        elif kind == "Bias":
            expression = f"({u}+{num('bias')})"
        elif kind == "MinMax":
            fn = "max" if p["function"].lower() == "max" else "min"
            expression = f"{fn}([" + ",".join(raw) + "])"
        elif kind == "Math Function":
            op = p["operator"].lower()
            op_map = {"exp": f"exp({u})", "log": f"log({u})", "log10": f"log10({u})",
                      "sqrt": f"sqrt({u})", "square": f"({u}^2)", "reciprocal": f"(1/{u})",
                      "floor": f"floor({u})", "ceil": f"ceil({u})"}
            if op not in op_map:
                raise ValueError(f"Unsupported Math Function operator: {op}")
            expression = op_map[op]
        elif kind == "Relational Operator":
            op_s = "~=" if p["operator"] == "!=" else p["operator"]
            expression = f"double({u} {op_s} {raw[1]})"
        elif kind == "Logical Operator":
            op = p["operator"].upper()
            bexpr = [f"({v}~=0)" for v in raw]
            if op == "NOT":
                expression = f"double(~{bexpr[0]})"
            elif op == "AND":
                expression = "double(" + " && ".join(bexpr) + ")"
            elif op == "OR":
                expression = "double(" + " || ".join(bexpr) + ")"
            elif op == "NAND":
                expression = "double(~(" + " && ".join(bexpr) + "))"
            elif op == "NOR":
                expression = "double(~(" + " || ".join(bexpr) + "))"
            elif op == "XOR":
                acc = bexpr[0]
                for item in bexpr[1:]:
                    acc = f"xor({acc},{item})"
                expression = f"double({acc})"
            else:
                raise ValueError(f"Unsupported Logical Operator: {op}")
        elif kind == "1-D Lookup Table":
            bp = _matrix_literal(p["breakpoints"])
            td = _matrix_literal(p["table_data"])
            expression = f"interp1({bp},{td},min(max({u},{_number(p['breakpoints'][0])}),{_number(p['breakpoints'][-1])}),'linear')"
        elif kind == "Manual Switch":
            expression = u if int(p["position"]) == 1 else raw[1]
        elif kind in ("Compare To Constant", "Compare To Zero"):
            op_s = "~=" if p["operator"] == "!=" else p["operator"]
            cval = num("const") if kind == "Compare To Constant" else "0"
            expression = f"double({u} {op_s} ({cval}))"
        elif kind == "Saturation Dynamic":
            expression = f"min(max({raw[1]},{raw[2]}),{raw[0]})"
        elif kind == "Quantizer":
            q = num("interval")
            expression = f"({q})*floor({u}/({q})+0.5)"
        elif kind == "Coulomb & Viscous Friction":
            lines.append(f"if {u}>0, {target}=({num('gain')})*{u}+({num('offset')}); elseif {u}<0, {target}=({num('gain')})*{u}-({num('offset')}); else {target}=0; endif")
            expression = None
        elif kind == "Wrap To Zero":
            lines.append(f"if {u}>({num('threshold')}), {target}=0; else {target}={u}; endif")
            expression = None
        elif kind == "Repeating Sequence":
            tv = _matrix_literal(p["time_values"])
            ov = _matrix_literal(p["output_values"])
            t0_v, per_v = _number(p["time_values"][0]), _number(p["time_values"][-1] - p["time_values"][0])
            expression = f"interp1({tv},{ov},({t0_v})+mod(t-({t0_v}),{per_v}),'linear')"
        elif kind == "Assertion":
            if p["enabled"] != 0.0:
                lines.append(f"if update && {u}==0, error('OctaLink: Assertion failed on {b.name} at t=%g', t); endif")
            expression = u
        elif kind in discrete_tf:
            A, B, C, D = ss[b]
            first, last = dstate.get(b, (0, -1))
            held = f"{_matrix(C)}*z({first}:{last})" if A.shape[0] else "0"
            if direct[b]:
                held += f"+{_number(D)}*{u}"
            lines.append(f"if update && hits({i}), z({i})={held}; endif")
            expression = f"z({i})"
        elif kind == "Integrator":
            expression = state(b)
        elif kind == "Modelica Model":
            expression = "0"        # its outputs are blocks of their own
        elif kind == "Modelica Output":
            owner = b.modelica_block
            which = ",".join(str(i + 1) for i in b.input_indices)
            expression = (f"ol_fmu_output({fmu_index[owner]},t,{fmu_states(owner)},{b.output_index + 1},"
                          f"[{which}],[{';'.join(raw)}])")
        elif kind == "LibreSolvE Model":
            expression = "0"        # its outputs are blocks of their own
        elif kind == "LibreSolvE Output":
            owner = b.libresolve_block
            expression = f"ol_lse_output({lse_index[owner]},t,{b.output_index + 1},[{';'.join(raw)}])"
        elif kind in ("Unit Delay", "Zero-Order Hold", "Relay"):
            expression = f"z({i})"
            if kind == "Zero-Order Hold":
                lines.append(f"if update && hits({i}), z({i})={u}; endif")
            elif kind == "Relay":
                lines.append(f"if update, if {u}>={num('switch_on_point')}, z({i})={num('on_val')}; elseif {u}<={num('switch_off_point')}, z({i})={num('off_val')}; endif; endif")
        elif kind == "Gain":
            gain = p["gain"]
            if isinstance(gain, float):
                expression = f"{num('gain')}*{u}"
            elif p["matrix_gain"]:
                expression = f"{_matrix(gain)}*{u}"
            else:
                expression = f"reshape({_matrix(gain)},[],1).*{u}"
        elif kind == "Sum":
            expression = "0" + "".join(f"{sign}{value}" for sign, value in zip(p["signs"], raw))
        elif kind == "Product":
            expression = "1"
            for op, value in zip(p["ops"], raw):
                if op == "/":
                    lines.append(f"if {value}==0, error('OctaLink: division by zero'); endif")
                expression = f"({expression}{op}{value})"
        elif kind == "Trig":
            expression = f"{p['operator']}({u})"
        elif kind == "Octave Function":
            lines.append(f"u_vec = {raw[0]};")
            expression = translate_expression(p["expression"], variables=engine.variables)
        elif kind == "Saturation":
            expression = f"min(max({u},{num('lower_limit')}),{num('upper_limit')})"
        elif kind == "Switch":
            lines.append(f"if {raw[1]} >= {num('threshold')}, {target}={u}; else {target}={raw[2]}; endif")
            expression = None
        elif kind == "PID Controller":
            sl = slices[b]
            expression = f"{num('Kp')}*{u}+{num('Ki')}*x({sl.start + 1})+{num('Kd')}*{num('N')}*({u}-x({sl.start + 2}))"
        elif kind in ("Transfer Fcn", "State-Space"):
            A, B, C, D = ss[b]
            expression = f"{_matrix(C)}*{state(b)}" if A.shape[0] else "0"
            if direct[b]:
                expression += f"+{_matrix(D) if isinstance(D, np.ndarray) else _number(D)}*{u}"
        elif kind == "Mux":
            expression = "[" + ";".join(raw) + "]"
        elif kind in ("Demux", "Scope", "To CSV", "Display", "Terminator", "To Workspace"):
            expression = raw[0]
        elif kind == "XY Graph":
            expression = f"[{raw[0]};{raw[1]}]"
        else:
            raise ValueError(f"Unsupported Octave block: {kind}")
        if expression is not None:
            lines.append(f"{target} = {expression};")

    # Each algebraic loop becomes a residual function of its cut guesses g:
    # cut outputs read g, the cut blocks' own outputs go to w_*, and the
    # residual is w - g. ol_newton solves it; a final call sets the members.
    # Octave passes z by value, so every trial starts from the same held values.
    header, loop_functions, loop_calls = lines, [], {}
    for k, loop in enumerate(loops, 1):
        members = set(loop.members)
        external = list(dict.fromkeys(f"v_{index[c[0]]}" for b in loop.members for c in sources[b]
                                      if c[0] not in members))
        outputs = ",".join(f"v_{index[b]}" for b in loop.members)
        loop_functions.append(f"function [r,z,{outputs}] = ol_loop_{k}({','.join(['t,x,z,update,hits,g'] + external)})")
        loop_functions += [f"v_{index[c]} = g({j});" for j, c in enumerate(loop.cuts, 1)]
        for b in loop.members:
            emit(b, loop_functions, f"w_{index[b]}" if b in loop.cut_set else f"v_{index[b]}", _inline)
        loop_functions += ["r = [" + ";".join(f"w_{index[c]}" for c in loop.cuts) + "] - g;", "endfunction"]
        rest = "".join("," + name for name in external)
        loop_calls[k] = [f"if isempty(ol_g{k}), ol_g{k} = zeros({len(loop.cuts)},1); endif",
                         f"ol_g{k} = ol_newton(@(g) ol_loop_{k}(t,x,z,update,hits,g{rest}), "
                         f"ol_g{k}, {_string(loop.name)}, t);",
                         f"[~,z,{outputs}] = ol_loop_{k}(t,x,z,update,hits,ol_g{k}{rest});"]
    for b in evaluated:
        k = loop_of.get(b)
        if k is None:
            emit(b, evaluate_lines, f"v_{index[b]}", _hoisted)
        elif k in loop_calls:
            evaluate_lines += loop_calls.pop(k)
    lines = header + loop_functions + evaluate_lines
    for b in modelica:
        # Also without states: the last request must see the final inputs,
        # because the model's event indicators are read from it.
        inputs = ";".join(source(c) for c in sources[b])
        target = f"dx({slices[b].start + 1}:{slices[b].stop}) = " if b in slices else ""
        lines.append(f"{target}ol_fmu_derivatives({fmu_index[b]},t,{fmu_states(b)},[{inputs}]);")
    for b, sl in slices.items():
        kind, p = b.block_type, parsed[b]
        if kind == "Modelica Model":
            continue
        u = source(sources[b][0])
        if kind == "Integrator":
            derivative = u
        elif kind == "Derivative":
            derivative = f"({u}-{state(b)})/{_number(p['tau'])}"
        elif kind == "PID Controller":
            derivative = f"[{u};{_number(p['N'])}*({u}-x({sl.start + 2}))]"
        else:
            A, B, C, D = ss[b]
            if not A.shape[0]:
                continue
            derivative = f"{_hoisted(A)}*{state(b)}+{_hoisted(B)}*{u}"
        target = f"dx({sl.start + 1})" if sl.stop - sl.start == 1 else f"dx({sl.start + 1}:{sl.stop})"
        lines.append(f"{target} = {derivative};")
    # One vectorised finiteness/realness check per evaluation; the slow
    # per-block search runs only when it has already failed.
    # Every vector signal is a column (Mux stacks with ';', C*x, K*u), so the
    # signals concatenate vertically without per-signal reshapes.
    signal_list = ";".join(f"v_{index[b]}" for b in evaluated)
    names = ",".join(_string(b.name) for b in evaluated)
    values = ",".join(f"v_{index[b]}" for b in evaluated)
    lines += [f"check = [{signal_list}; dx];",
              f"if ~isreal(check) || any(~isfinite(check)), ol_fail(t, {{{names}}}, {{{values}}}); endif",
              "if nargout > 2",
              f"out = {{{','.join(f'reshape({code},1,[])' for code in export_slot)}}};",
              "endif", "endfunction", "function results = ol_run()",
              f"times = {_matrix_literal(schedule)}';",
              f"x = {_matrix_literal(engine._initial_state_vector(slices, parsed, nstates))}';",
              f"z = zeros({offset},1); pending=z; has_pending=false(size(z));",
              "next_sample = zeros(size(z)); results=struct('id',{},'time',{},'values',{},'labels',{});"]
    for b in blocks:
        if b.block_type in ("Unit Delay", "Relay"):
            key = "initial_condition" if b.block_type == "Unit Delay" else "off_val"
            lines.append(f"z({index[b]})={_number(parsed[b][key])};")
    if modelica:
        lines += _fmu_setup(modelica, parsed, slices, {} if jobs is None else jobs)
    if libresolve:
        lines += _lse_setup(libresolve, {} if jobs is None else jobs)
    for s, b in enumerate(sinks, 1):
        lines.append(f"Y{s}=zeros(numel(times),{len(labels[b.block_id])});")
    lines += ["stride=max(1,floor(numel(times)/100));",
              "for step=1:numel(times)", "t=times(step); hits=false(size(z));"]
    for b, ts in periods.items():
        i = index[b]
        lines.append(f"if abs(t-next_sample({i})*{_number(ts)}) <= {_number(epsilon)}, hits({i})=true; next_sample({i})+=1; endif")
    delay_indices = [index[b] for b in blocks if b.block_type == "Unit Delay"]
    if delay_indices:
        lines += [f"delay_indices={_matrix_literal(delay_indices)};",
                  "commit=delay_indices(hits(delay_indices) & has_pending(delay_indices)); z(commit)=pending(commit);"]
    if modelica:
        lines += ["if step==1, x=ol_fmu_initialize(t,x,z,hits); endif",
                  "[k1,z,out,x]=ol_fmu_settled(t,x,z,true,hits);"]
    else:
        lines.append("[k1,z,out]=ol_evaluate(t,x,z,true,hits);")
    for s, b in enumerate(sinks, 1):
        lines.append(f"Y{s}(step,:)=out{{{export_slot[f'v_{index[b]}']}}};")
    for b in blocks:
        if b.block_type == "Unit Delay":
            i = index[b]
            lines.append(f"if hits({i}), pending({i})=out{{{export_slot[source(sources[b][0])]}}}; has_pending({i})=true; endif")
        elif b in dstate:
            # x[k+1] = A x[k] + B u[k]; the held output z(i) is unchanged.
            A, B, _, _ = ss[b]
            first, last = dstate[b]
            lines.append(f"if hits({index[b]}), z({first}:{last})={_matrix_literal(A)}*z({first}:{last})"
                         f"+{_matrix_literal(B)}*out{{{export_slot[source(sources[b][0])]}}}; ol_finite(z); endif")
    # Serialize IEEE nextafter endpoints so every time-dependent block sees
    # exactly the same left endpoint as Python, without an Octave package.
    lines += [f"if {nstates + len(modelica)}>0 && step<numel(times)", "tn=times(step+1); h=tn-t; t_end=tn;"]
    for event in sorted(events):
        lines.append(f"if tn == {_number(event)}, t_end={_number(math.nextafter(event,0))}; endif")
    if modelica:
        lines.append("x=ol_fmu_advance(t,x,z,hits,k1,tn,t_end); ol_finite(x); endif")
    else:
        *statements, last = _solver_step(solver)
        lines += [*statements, last + " ol_finite(x); endif"]
    lines += [
              "if mod(step-1,stride)==0 || step==numel(times), fprintf('OCTALINK_PROGRESS %.17g\\n',step/numel(times)); fflush(stdout); endif",
              "endfor"]
    for s, b in enumerate(sinks, 1):
        label_values = ",".join(_string(l) for l in labels[b.block_id])
        lines += [f"results({s}).id={b.block_id}; results({s}).time=times;",
                  f"results({s}).values=Y{s}; results({s}).labels={{{label_values}}};"]
    if modelica:
        # A later host inherits the pipes of the earlier ones, so no host sees the
        # end of its input before all are closed.
        lines += ["for k=1:numel(OL_FMU), fclose(OL_FMU{k}.in); fclose(OL_FMU{k}.out); endfor",
                  "for k=1:numel(OL_FMU), waitpid(OL_FMU{k}.pid); endfor"]
    if libresolve:
        lines += ["for k=1:numel(OL_LSE), fclose(OL_LSE{k}.in); fclose(OL_LSE{k}.out); endfor",
                  "for k=1:numel(OL_LSE), waitpid(OL_LSE{k}.pid); endfor"]
    lines += ["endfunction", "octalink_results=ol_run();",
              "outdir=fileparts(mfilename('fullpath'));",
              "for sink=1:numel(octalink_results)",
              "r=octalink_results(sink); target=fullfile(outdir,sprintf('octalink_sink_%d.csv',r.id));",
              "dlmwrite(target,[r.time,r.values],',','precision','%.17g');", "endfor"]
    if standalone:
        lines += ["% Interactive plotting is optional; headless runs can set OCTALINK_NO_PLOT=1.",
                  "if ~strcmp(getenv('OCTALINK_NO_PLOT'),'1')",
                  "for sink=1:numel(octalink_results)",
                  "r=octalink_results(sink); figure(); plot(r.time,r.values); grid on; xlabel('Time (s)'); ylabel('Signal'); legend(r.labels);",
                  "endfor", "endif"]
    lines.append("fprintf('OCTALINK_COMPLETE\\n'); fflush(stdout);")
    names = " ".join(f"K{i}" for i in range(1, len(constants) + 1))
    hoisted = ([f"persistent {names}", "if isempty(K1)"] +
               [f"K{i} = {literal};" for i, literal in enumerate(constants, 1)] + ["endif"]) if constants else []
    if loops:
        # Loop warm starts: the previous solution, as in the Python engine.
        hoisted.insert(0, "persistent " + " ".join(f"ol_g{k}" for k in range(1, len(loops) + 1)))
    position = lines.index("%CONSTANTS%")
    lines[position:position + 1] = hoisted
    return "\n".join(lines) + "\n", schedule, sinks, labels


def export_octave_script(document, specs, filepath):
    """Write a standalone GNU Octave .m script with plots and per-sink CSVs."""
    source, _, _, _ = _generate(document, specs, standalone=True)
    path = Path(filepath).resolve()
    path.write_text(source, encoding="utf-8", newline="\n")
    return path


def run_octave_simulation(document, specs, executable=None, cancel_check=None, progress_callback=None):
    """Run an isolated cancellable Octave job, publishing complete results only.

    OCTALINK_OCTAVE_TIMEOUT sets the wall-clock budget (default 600 seconds; Stop cancels sooner).
    Progress callbacks are monotone and execute in the calling thread. CSV
    sink destinations are published by the caller, after successful completion.
    """
    from octalink_engine_support import SimulationCancelled

    def check_cancelled():
        if cancel_check is not None and cancel_check():
            raise SimulationCancelled("Octave simulation cancelled.")

    check_cancelled()
    path = discover_octave(executable)
    if path is None:
        raise FileNotFoundError("GNU Octave was not found. Install Octave or set OCTALINK_OCTAVE to its executable.")
    timeout = float(os.environ.get("OCTALINK_OCTAVE_TIMEOUT", "600"))
    if not math.isfinite(timeout) or not 0 < timeout <= 86400:
        raise ValueError("OCTALINK_OCTAVE_TIMEOUT must be finite and in (0,86400].")
    modelica_jobs = {}
    source, schedule, sinks, labels = _generate(document, specs, cancel_check=cancel_check, jobs=modelica_jobs)
    check_cancelled()
    if progress_callback is not None:
        progress_callback(0.0)
    with tempfile.TemporaryDirectory(prefix="octalink-octave-",
                                     ignore_cleanup_errors=bool(modelica_jobs)) as directory:
        job = Path(directory)
        (job / "octalink_job.m").write_text(source, encoding="utf-8")
        for name, content in modelica_jobs.items():
            (job / name).write_text(content, encoding="utf-8")
        stdout_path, stderr_path = job / "stdout.txt", job / "stderr.txt"
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        start = time.monotonic()
        process = None
        try:
            with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
                process = subprocess.Popen([path, "--no-gui", "--quiet", "--no-init-file", "--no-site-file", "octalink_job.m"],
                                           cwd=job, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                           shell=False, creationflags=flags)
                last_progress, offset, remainder = 0.0, 0, ""
                while process.poll() is None:
                    check_cancelled()
                    if time.monotonic() - start > timeout:
                        raise TimeoutError(f"GNU Octave exceeded its {timeout:g} second timeout.")
                    if stdout_path.stat().st_size > 1_000_000 or stderr_path.stat().st_size > 1_000_000:
                        raise RuntimeError("GNU Octave exceeded its diagnostic output limit.")
                    if progress_callback is not None:
                        with stdout_path.open("r", encoding="utf-8", errors="replace") as progress:
                            progress.seek(offset)
                            chunk = progress.read()
                            offset = progress.tell()
                        complete = (remainder + chunk).split("\n")
                        remainder = complete.pop()
                        for line in complete:
                            if line.startswith("OCTALINK_PROGRESS "):
                                value = float(line.split()[1])
                                if math.isfinite(value) and last_progress < value < 1:
                                    last_progress = value
                                    progress_callback(value)
                    time.sleep(.03)
                check_cancelled()
            if stdout_path.stat().st_size > 1_000_000 or stderr_path.stat().st_size > 1_000_000:
                raise RuntimeError("GNU Octave exceeded its diagnostic output limit.")
            output = stdout_path.read_text(encoding="utf-8", errors="replace")
            error = stderr_path.read_text(encoding="utf-8", errors="replace")
            if process.returncode != 0 or "OCTALINK_COMPLETE\n" not in output:
                raise RuntimeError(f"GNU Octave simulation failed (exit {process.returncode}):\n{error[-12000:]}\n{output[-2000:]}")
            results = {}
            for b in sinks:
                check_cancelled()
                csv = job / f"octalink_sink_{b.block_id}.csv"
                width = 1 + len(labels[b.block_id])
                if not csv.is_file() or csv.stat().st_size > len(schedule) * width * 32:
                    raise RuntimeError("GNU Octave returned a missing or oversized result file.")
                data = np.loadtxt(csv, delimiter=",", ndmin=2)
                if data.shape != (len(schedule), width) or not np.all(np.isfinite(data)):
                    raise RuntimeError("GNU Octave returned invalid or non-finite results.")
                if not np.array_equal(data[:, 0], np.asarray(schedule)):
                    raise RuntimeError("GNU Octave returned an unexpected sample schedule.")
                results[b.block_id] = (data[:, 0].tolist(), data[:, 1:].tolist(), labels[b.block_id])
            check_cancelled()
            if progress_callback is not None:
                progress_callback(1.0)
            return results
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            if modelica_jobs and os.name == "nt":
                # After an error the FMU hosts end just behind Octave, and until
                # then Windows does not let their inherited files be deleted.
                for _ in range(100):
                    try:
                        stdout_path.unlink(missing_ok=True)
                        stderr_path.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        time.sleep(.05)
