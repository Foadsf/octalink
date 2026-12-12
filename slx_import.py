"""MathWorks Simulink .slx (Open Packaging Conventions XML) importer for OctaLink.

Parses ``simulink/blockdiagram.xml`` (and optional ``simulink/systems/system_*.xml``
used by newer R2020a+ modular SLX archives) into a validated OctaLink v4.1 model
document so real Simulink ``.slx`` diagrams open and simulate directly.
"""

from __future__ import annotations

from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile


# Map MathWorks Simulink BlockType / Reference SourceBlock -> OctaLink block type.
SLX_BLOCK_TYPE_MAP = {
    "Step": "Step",
    "Sin": "Sine Wave",
    "SineWave": "Sine Wave",
    "Constant": "Constant",
    "DiscretePulseGenerator": "Pulse Generator",
    "Ramp": "Ramp",
    "Clock": "Clock",
    "DigitalClock": "Clock",
    "Chirp": "Chirp Signal",
    "UniformRandomNumber": "Uniform Random",
    "RandomNumber": "Band-Limited White Noise",
    "Sum": "Sum",
    "Product": "Product",
    "Gain": "Gain",
    "Trigonometry": "Trig",
    "Fcn": "Octave Function",
    "MATLABFcn": "Octave Function",
    "Abs": "Abs",
    "Signum": "Sign",
    "Bias": "Bias",
    "MinMax": "MinMax",
    "Math": "Math Function",
    "Saturate": "Saturation",
    "SaturateDynamic": "Saturation Dynamic",
    "DeadZone": "Dead Zone",
    "RateLimiter": "Rate Limiter",
    "Backlash": "Backlash",
    "Relay": "Relay",
    "Quantizer": "Quantizer",
    "Integrator": "Integrator",
    "Derivative": "Derivative",
    "TransferFcn": "Transfer Fcn",
    "StateSpace": "State-Space",
    "TransportDelay": "Transport Delay",
    "Memory": "Memory",
    "UnitDelay": "Unit Delay",
    "Delay": "Integer Delay",
    "ZeroOrderHold": "Zero-Order Hold",
    "DiscreteIntegrator": "Discrete-Time Integrator",
    "DiscreteTransferFcn": "Discrete Transfer Fcn",
    "DiscreteZeroPole": "Discrete Zero-Pole",
    "Switch": "Switch",
    "ManualSwitch": "Manual Switch",
    "RelationalOperator": "Relational Operator",
    "Logic": "Logical Operator",
    "Lookup_n-D": "1-D Lookup Table",
    "Lookup": "1-D Lookup Table",
    "Mux": "Mux",
    "Demux": "Demux",
    "Goto": "Goto",
    "From": "From",
    "Inport": "Inport",
    "Outport": "Outport",
    "SubSystem": "Subsystem",
    "Scope": "Scope",
    "Display": "Display",
    "XYGraph": "XY Graph",
    "ToWorkspace": "To Workspace",
    "ToFile": "To CSV",
    "Terminator": "Terminator",
    "Assertion": "Assertion",
}

SLX_SOLVER_MAP = {
    "ode45": "ode45",
    "ode23": "ode23",
    "ode4": "rk4",
    "rk4": "rk4",
    "ode14x": "sdirk4",
    "ode15s": "sdirk4",
    "ode23s": "sdirk4",
    "ode2": "ode2",
    "ode1": "ode1",
    "VariableStepAuto": "ode45",
    "FixedStepAuto": "rk4",
}


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _p_dict(elem: ET.Element) -> dict[str, str]:
    out: dict[str, str] = {}
    for child in elem:
        if _strip_ns(child.tag) == "P" and "Name" in child.attrib:
            out[child.attrib["Name"]] = (child.text or "").strip()
    return out


def _parse_position(pos_text: str, idx: int) -> tuple[float, float]:
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", pos_text or "")]
    if len(nums) >= 2:
        return nums[0], nums[1]
    return 80.0 + (idx % 6) * 160.0, 80.0 + (idx // 6) * 110.0


def _map_params(octalink_type: str, raw_p: dict[str, str], specs: dict) -> dict[str, str]:
    defaults = dict(specs.get(octalink_type, {}).get("params", {}))
    if octalink_type == "Step":
        if "Time" in raw_p:
            defaults["step_time"] = raw_p["Time"]
        if "Before" in raw_p:
            defaults["initial_val"] = raw_p["Before"]
        if "After" in raw_p:
            defaults["final_val"] = raw_p["After"]
    elif octalink_type == "Sine Wave":
        if "Amplitude" in raw_p:
            defaults["amplitude"] = raw_p["Amplitude"]
        if "Frequency" in raw_p:
            defaults["frequency"] = raw_p["Frequency"]
        if "Phase" in raw_p:
            defaults["phase"] = raw_p["Phase"]
    elif octalink_type == "Constant":
        if "Value" in raw_p:
            defaults["value"] = raw_p["Value"]
    elif octalink_type == "Gain":
        if "Gain" in raw_p:
            defaults["gain"] = raw_p["Gain"]
    elif octalink_type == "Sum":
        if "Inputs" in raw_p:
            defaults["signs"] = raw_p["Inputs"].replace("|", "") or "+-"
    elif octalink_type == "Product":
        if "Inputs" in raw_p:
            defaults["ops"] = raw_p["Inputs"].replace("|", "") or "**"
    elif octalink_type == "Integrator":
        if "InitialCondition" in raw_p:
            defaults["initial_condition"] = raw_p["InitialCondition"]
    elif octalink_type == "Transfer Fcn":
        if "Numerator" in raw_p:
            defaults["numerator"] = raw_p["Numerator"]
        if "Denominator" in raw_p:
            defaults["denominator"] = raw_p["Denominator"]
    elif octalink_type == "State-Space":
        for k in ("A", "B", "C", "D"):
            if k in raw_p:
                defaults[k] = raw_p[k]
        if "X0" in raw_p:
            defaults["x0"] = raw_p["X0"]
    elif octalink_type == "Saturation":
        if "UpperLimit" in raw_p:
            defaults["upper"] = raw_p["UpperLimit"]
        if "LowerLimit" in raw_p:
            defaults["lower"] = raw_p["LowerLimit"]
    elif octalink_type == "Dead Zone":
        if "LowerValue" in raw_p:
            defaults["start"] = raw_p["LowerValue"]
        if "UpperValue" in raw_p:
            defaults["end"] = raw_p["UpperValue"]
    elif octalink_type == "Rate Limiter":
        if "RisingSlewLimit" in raw_p:
            defaults["rising_slew_rate"] = raw_p["RisingSlewLimit"]
        if "FallingSlewLimit" in raw_p:
            defaults["falling_slew_rate"] = raw_p["FallingSlewLimit"]
    elif octalink_type == "Unit Delay":
        if "InitialCondition" in raw_p:
            defaults["initial_condition"] = raw_p["InitialCondition"]
        if "SampleTime" in raw_p and raw_p["SampleTime"] not in ("-1", ""):
            defaults["sample_time"] = raw_p["SampleTime"]
    elif octalink_type == "Zero-Order Hold":
        if "SampleTime" in raw_p and raw_p["SampleTime"] not in ("-1", ""):
            defaults["sample_time"] = raw_p["SampleTime"]
    elif octalink_type == "Mux":
        if "Inputs" in raw_p:
            defaults["inputs"] = raw_p["Inputs"]
    elif octalink_type == "Demux":
        if "Outputs" in raw_p:
            defaults["outputs"] = raw_p["Outputs"]
    elif octalink_type in ("Goto", "From"):
        if "GotoTag" in raw_p:
            defaults["tag"] = raw_p["GotoTag"]
    elif octalink_type == "Bias":
        if "Bias" in raw_p:
            defaults["bias"] = raw_p["Bias"]
    elif octalink_type == "Quantizer":
        if "QuantizationInterval" in raw_p:
            defaults["interval"] = raw_p["QuantizationInterval"]
    elif octalink_type == "To Workspace":
        if "VariableName" in raw_p:
            defaults["variable_name"] = raw_p["VariableName"]
    elif octalink_type in ("Inport", "Outport"):
        if "Port" in raw_p:
            defaults["port_number"] = raw_p["Port"]
    elif octalink_type == "PID Controller":
        for src, dst in (("P", "P"), ("I", "I"), ("D", "D"), ("N", "N")):
            if src in raw_p:
                defaults[dst] = raw_p[src]
    return defaults


def _parse_system(system_elem: ET.Element, specs: dict, id_counter: list[int],
                  archive_systems: dict[str, ET.Element]) -> dict:
    blocks_out: list[dict] = []
    wires_out: list[dict] = []
    annotations_out: list[dict] = []
    sid_to_id: dict[str, int] = {}
    name_to_id: dict[str, int] = {}

    for idx, child in enumerate(system_elem):
        tag = _strip_ns(child.tag)
        if tag == "Annotation":
            ap = _p_dict(child)
            text = child.attrib.get("Name") or ap.get("Name") or ""
            if text:
                ax, ay = _parse_position(ap.get("Position", ""), idx)
                annotations_out.append({"text": text, "x": ax, "y": ay})
            continue
        if tag != "Block":
            continue

        raw_type = child.attrib.get("BlockType", "Gain")
        raw_name = child.attrib.get("Name", f"{raw_type}_{idx + 1}")
        sid = child.attrib.get("SID", "")
        raw_p = _p_dict(child)

        # Resolve masked Reference blocks (PID Controller, Ramp, Chirp, Compare To Constant, etc.)
        if raw_type == "Reference":
            src_blk = raw_p.get("SourceBlock", "")
            if "PID" in src_blk:
                otype = "PID Controller"
            elif "Ramp" in src_blk:
                otype = "Ramp"
            elif "Chirp" in src_blk:
                otype = "Chirp Signal"
            elif "Compare\nTo Constant" in src_blk or "Compare To Constant" in src_blk:
                otype = "Compare To Constant"
            elif "Compare\nTo Zero" in src_blk or "Compare To Zero" in src_blk:
                otype = "Compare To Zero"
            elif "Repeating\nSequence" in src_blk or "Repeating Sequence" in src_blk:
                otype = "Repeating Sequence"
            elif "Band-Limited" in src_blk:
                otype = "Band-Limited White Noise"
            elif "Coulomb" in src_blk:
                otype = "Coulomb & Viscous Friction"
            elif "Wrap To Zero" in src_blk:
                otype = "Wrap To Zero"
            elif "Counter\nLimited" in src_blk or "Counter Limited" in src_blk:
                otype = "Counter Limited"
            elif "Detect\nChange" in src_blk or "Detect Change" in src_blk:
                otype = "Detect Change"
            elif "Detect\nIncrease" in src_blk or "Detect Increase" in src_blk:
                otype = "Detect Increase"
            elif "Detect\nDecrease" in src_blk or "Detect Decrease" in src_blk:
                otype = "Detect Decrease"
            elif "XY Graph" in src_blk:
                otype = "XY Graph"
            else:
                otype = "Gain"
        else:
            otype = SLX_BLOCK_TYPE_MAP.get(raw_type, "Gain")

        if otype not in specs:
            otype = "Gain"

        bid = id_counter[0]
        id_counter[0] += 1
        bx, by = _parse_position(raw_p.get("Position", ""), idx)
        params = _map_params(otype, raw_p, specs)

        rec: dict = {
            "id": bid,
            "type": otype,
            "name": raw_name,
            "x": bx,
            "y": by,
            "params": params,
        }
        if otype == "Subsystem":
            sub_sys = None
            for sub_child in child:
                if _strip_ns(sub_child.tag) == "System":
                    ref = sub_child.attrib.get("Ref")
                    sub_sys = archive_systems.get(ref) if ref else sub_child
                    break
            if sub_sys is not None:
                rec["sub_scene"] = _parse_system(sub_sys, specs, id_counter, archive_systems)
            else:
                rec["sub_scene"] = {"blocks": [], "wires": []}
        blocks_out.append(rec)
        if sid:
            sid_to_id[sid] = bid
        name_to_id[raw_name] = bid

    def _resolve_endpoint(spec: str) -> tuple[int | None, int]:
        # Supports both "SID#out:1" (R2015a+ SLX) and "BlockName" + SrcPort
        if "#out:" in spec or "#in:" in spec:
            m = re.match(r"^([^#]+)#(?:out|in):(\d+)$", spec.strip())
            if m:
                bid = sid_to_id.get(m.group(1)) or name_to_id.get(m.group(1))
                return bid, max(0, int(m.group(2)) - 1)
        return sid_to_id.get(spec) or name_to_id.get(spec), 0

    def _collect_lines(line_elem: ET.Element, src_bid: int | None, src_port: int, inherited_label: str = "") -> None:
        lp = _p_dict(line_elem)
        label = lp.get("Name", "") or inherited_label
        if "Src" in lp:
            src_bid, src_port = _resolve_endpoint(lp["Src"])
        elif "SrcBlock" in lp:
            src_bid = name_to_id.get(lp["SrcBlock"]) or sid_to_id.get(lp["SrcBlock"])
            src_port = max(0, int(lp.get("SrcPort", "1")) - 1)

        if "Dst" in lp:
            dst_bid, dst_port = _resolve_endpoint(lp["Dst"])
            if src_bid and dst_bid:
                w = {"from_block": src_bid, "from_port": src_port, "to_block": dst_bid, "to_port": dst_port}
                if label:
                    w["label"] = label
                wires_out.append(w)
        elif "DstBlock" in lp:
            dst_bid = name_to_id.get(lp["DstBlock"]) or sid_to_id.get(lp["DstBlock"])
            dst_port = max(0, int(lp.get("DstPort", "1")) - 1)
            if src_bid and dst_bid:
                w = {"from_block": src_bid, "from_port": src_port, "to_block": dst_bid, "to_port": dst_port}
                if label:
                    w["label"] = label
                wires_out.append(w)

        for br in line_elem:
            if _strip_ns(br.tag) == "Branch":
                _collect_lines(br, src_bid, src_port, label)

    for child in system_elem:
        if _strip_ns(child.tag) == "Line":
            _collect_lines(child, None, 0)

    scene_dict: dict = {"blocks": blocks_out, "wires": wires_out}
    if annotations_out:
        scene_dict["annotations"] = annotations_out
    return scene_dict


def import_slx_document(slx_path: str | Path, specs: dict) -> dict:
    """Import a MathWorks Simulink ``.slx`` archive into an OctaLink v4.1 document."""
    path = Path(slx_path)
    if not path.is_file():
        raise FileNotFoundError(f"SLX file not found: {path}")

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "simulink/blockdiagram.xml" not in names:
            raise ValueError(f"{path.name} is not a valid Simulink .slx archive (missing simulink/blockdiagram.xml).")
        bd_root = ET.fromstring(zf.read("simulink/blockdiagram.xml"))
        archive_systems: dict[str, ET.Element] = {}
        for name in names:
            if name.startswith("simulink/systems/") and name.endswith(".xml"):
                key = Path(name).stem
                archive_systems[key] = ET.fromstring(zf.read(name))

    # Extract stop_time, dt, solver from ConfigurationSet if present
    stop_time = 10.0
    dt = 0.01
    solver = "ode45"
    for elem in bd_root.iter():
        if _strip_ns(elem.tag) == "P" and "Name" in elem.attrib:
            pname = elem.attrib["Name"]
            val = (elem.text or "").strip()
            if pname == "StopTime":
                try:
                    stop_time = max(1e-6, float(val))
                except ValueError:
                    pass
            elif pname in ("FixedStep", "MaxStep"):
                try:
                    v = float(val)
                    if v > 0:
                        dt = v
                except ValueError:
                    pass
            elif pname == "Solver":
                solver = SLX_SOLVER_MAP.get(val, solver)

    # Locate root <System>
    root_sys = None
    for elem in bd_root.iter():
        if _strip_ns(elem.tag) == "System":
            ref = elem.attrib.get("Ref")
            root_sys = archive_systems.get(ref) if ref else elem
            break
    if root_sys is None:
        root_sys = archive_systems.get("system_root")
    if root_sys is None:
        raise ValueError(f"{path.name}: no root <System> found in blockdiagram.xml.")

    id_counter = [1]
    root_scene = _parse_system(root_sys, specs, id_counter, archive_systems)
    return {
        "version": "4.1",
        "stop_time": stop_time,
        "dt": dt,
        "solver": solver,
        "backend": "python",
        "description": f"Imported from Simulink SLX: {path.name}",
        "root": root_scene,
    }
