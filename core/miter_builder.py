"""Build one Yosys-native miter task per internal register bit.

The miter is constructed entirely with Yosys built-ins:

* ``mutate`` injects a single-bit fault into the faulty copy (``-portbit``);
* ``mutate -mode none -ctrl`` (or ``add -input``) gives the golden copy the
  same control port so both copies have identical interfaces;
* ``design -stash`` / ``design -copy-from`` keep both RTLIL copies in one
  Yosys session;
* ``miter -equiv -make_assert`` creates the standard double-copy comparator
  *and* the equality assertion (the ``$assert`` cell is created by Yosys, not
  by Python);
* ``setundef -init -zero`` gives both copies the same deterministic power-on
  state.

The fault is controlled by a ``formacut_fault_en`` input.  The wrapper drives
that input low during the initialisation/reset window and high afterwards, so
both copies are guaranteed to be equivalent before the fault is injected.  The
assertion can therefore only fail after injection, never because the two
copies started from different states.

Two timing models are supported:

* ``permanent``: the control signal goes high at the injection cycle and stays
  high.  This models a persistent bit-flip / stuck-at / inverted stuck-at.
* ``transient``: the control signal is a one-cycle pulse at the injection
  cycle.  This models a single-event transient on the register Q output.  If
  the register's next-state logic reads Q, the corrupted value can be latched
  and persist; otherwise the visible effect is limited to the injection cycle.
"""

import os
import re
import shutil

try:  # Support both "python core/main.py" and "import core.miter_builder".
    from .extractor import normalize_files
except ImportError:  # pragma: no cover - script execution path
    from extractor import normalize_files


FAULT_MODES = {
    "flip": "inv",
    "inv": "inv",
    "seu": "inv",
    "set": "const1",
    "sa1": "const1",
    "const1": "const1",
    "reset": "const0",
    "sa0": "const0",
    "const0": "const0",
}

FAULT_LABELS = {
    "inv": "SEU / bit-flip (inv)",
    "const1": "stuck-at-1 (const1)",
    "const0": "stuck-at-0 (const0)",
}

FAULT_TIMINGS = {"permanent", "transient", "auto"}

FAULT_TIMING_LABELS = {
    "permanent": "永久翻转（从注错拍起持续有效）",
    "transient": "瞬时翻转（只在注错拍有效 1 拍）",
    "auto": "自动（SEU/inv 用瞬时，SA0/SA1 用永久）",
}

# Number of cycles during which the fault is held inactive.  The faulty and
# golden copies use the same inputs and the same deterministic initial state,
# so they are equivalent during this window.
INIT_CYCLES = 3


def _project_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _rel_posix(path, project_root):
    rel = os.path.relpath(path, project_root)
    return rel.replace("\\", "/")


def _find_port(inputs, names):
    for port in inputs:
        if port["name"].lower() in names:
            return port
    return None


def _choose_ctrl_name(inputs):
    """Pick a control-port name that cannot collide with a design port."""
    reserved = {p["name"] for p in inputs}
    reserved.update({"clk", "rst", "en", "miter_trigger", "init_counter"})
    name = "formacut_fault_en"
    while name in reserved:
        name += "_"
    return name


def _bin_literal(value, width):
    """Render a zero-padded Verilog binary literal of the requested width."""
    return "{}'b{}".format(width, format(value, "0{}b".format(width)))


def parse_cycle_spec(spec, default=INIT_CYCLES):
    """Parse an injection-cycle specification.

    Accepted forms::

        4                 -> [4]
        "4"               -> [4]
        "3,4,5"           -> [3, 4, 5]
        "3-5"             -> [3, 4, 5]
        "0,3-5"           -> [0, 3, 4, 5]
        [3, 4, 5]         -> [3, 4, 5]

    Cycle 0 is allowed so the fault space can include the common
    initialisation/reset window; such faults may be masked by reset.
    """
    if spec is None:
        values = [default]
    elif isinstance(spec, int):
        values = [spec]
    elif isinstance(spec, (list, tuple, set)):
        values = [int(v) for v in spec]
    else:
        text = str(spec).strip()
        values = []
        if not text:
            values = [default]
        else:
            for token in text.split(","):
                token = token.strip()
                if not token:
                    continue
                if token.startswith("-") or token.endswith("-"):
                    raise ValueError("非法的注错周期范围: {}".format(token))
                if "-" in token:
                    start_text, end_text = token.split("-", 1)
                    try:
                        start = int(start_text)
                        end = int(end_text)
                    except ValueError:
                        raise ValueError("非法的注错周期范围: {}".format(token))
                    if end < start:
                        raise ValueError("注错周期范围起点大于终点: {}".format(token))
                    values.extend(range(start, end + 1))
                else:
                    try:
                        values.append(int(token))
                    except ValueError:
                        raise ValueError("非法的注错周期: {}".format(token))

    values = sorted(set(values))
    if not values:
        values = [default]
    if any(value < 0 for value in values):
        raise ValueError("注错周期不能为负数: {}".format(values))
    return values


def _safe_task_name(reg_name, bit_index, inject_cycle, used_names):
    base = re.sub(r"[^0-9A-Za-z_]+", "_", reg_name).strip("_") or "reg"
    base = "task_{}_bit{}_cyc{}".format(base, bit_index, inject_cycle)
    name = base
    suffix = 2
    while name in used_names:
        name = "{}_{}".format(base, suffix)
        suffix += 1
    used_names.add(name)
    return name


def _wrapper_port_decl(port):
    if port["width"] > 1:
        return "    input wire [{}:0] {}".format(port["width"] - 1, port["name"])
    return "    input wire {}".format(port["name"])


def _mentions(custom_assume, port):
    if not custom_assume or port is None:
        return False
    return re.search(r"\b{}\b".format(re.escape(port["name"])),
                     custom_assume, re.IGNORECASE) is not None


def _custom_expressions(custom_assume):
    """Split a user constraint into bare assumption expressions.

    Accepts both ``"mode == 1'b1"`` and the old ``"assume(mode == 1'b1);"``
    form, and allows several statements separated by semicolons.
    """
    if not custom_assume:
        return []
    expressions = []
    for part in custom_assume.split(";"):
        expr = part.strip()
        if not expr:
            continue
        lowered = expr.lower()
        if lowered.startswith("assume(") and expr.endswith(")"):
            expr = expr[len("assume("):-1].strip()
        if expr:
            expressions.append(expr)
    return expressions


def _build_wrapper(inputs, use_constraints, custom_assume, ctrl_name,
                   fault_timing="permanent", inject_cycle=INIT_CYCLES):
    """Create the harness around ``miter_circuit``.

    ``miter -equiv`` renames every input to ``in_<name>``.  The wrapper keeps
    the original port names so user supplied assumptions such as
    ``"mode == 1'b1"`` can be pasted in unchanged.

    The equality assertion is generated by Yosys (``miter -make_assert``), so
    this wrapper only provides:

    * the common initialisation/reset window;
    * the fault-enable waveform for the requested injection cycle;
    * optional input assumptions.
    """
    clk = _find_port(inputs, {"clk", "clock", "clk_i", "clock_i"})
    rst = _find_port(inputs, {"rst", "reset"})
    en = _find_port(inputs, {"en", "enable"})
    is_seq = clk is not None

    custom = (custom_assume or "").strip()
    custom_exprs = _custom_expressions(custom)
    auto_rst = (use_constraints and rst is not None
                and not _mentions(custom, rst) and is_seq)
    auto_en = (use_constraints and en is not None
               and not _mentions(custom, en))
    transient = fault_timing == "transient"

    # The harness counter has to reach the larger of the injection cycle and
    # the common init/reset window.  A wider cycle can be requested without
    # changing the reset window.
    max_cycle = max(inject_cycle, INIT_CYCLES) if is_seq else 0
    cycle_width = max(1, max_cycle.bit_length())
    cycle_max_lit = _bin_literal(max_cycle, cycle_width)
    init_max_lit = _bin_literal(INIT_CYCLES, cycle_width)
    inject_lit = _bin_literal(inject_cycle, cycle_width)
    pre_inject_lit = _bin_literal(max(0, inject_cycle - 1), cycle_width)
    zero_lit = _bin_literal(0, cycle_width)

    lines = [
        "// Auto-generated by FormaCut.",
        "// miter -equiv prefixes every design input with 'in_'.",
        "// The equality assertion is created by:",
        "//   miter -equiv -flatten -make_assert ... miter_circuit",
        "// Injection cycle: {} (absolute, zero based)".format(inject_cycle),
        "// Timing model: {}".format(fault_timing),
        "module miter_wrapper(",
    ]
    port_lines = [_wrapper_port_decl(p) for p in inputs]
    if port_lines:
        lines.append(",\n".join(port_lines) + ",")
    lines.append("    output wire miter_trigger")
    lines.append(");")

    if is_seq:
        lines.extend([
            "    // Common initialisation/reset window: first {} cycles.".format(
                INIT_CYCLES),
            "    // The fault is inactive here, so no assertion can fail before",
            "    // the requested injection cycle.",
            "    reg [{}:0] cycle_counter = {};".format(
                cycle_width - 1, zero_lit),
        ])
        if transient and inject_cycle == 0:
            lines.extend([
                "    // Transient fault at cycle 0: high for exactly cycle 0.",
                "    always @(posedge {}) begin".format(clk["name"]),
                "        if (cycle_counter < {}) begin".format(cycle_max_lit),
                "            cycle_counter <= cycle_counter + 1'b1;",
                "        end",
                "    end",
                "    wire {} = (cycle_counter == {});".format(
                    ctrl_name, zero_lit),
            ])
        elif transient:
            lines.extend([
                "    // Transient fault: pulse exactly at the injection cycle.",
                "    reg fault_pulse = 1'b0;",
                "    always @(posedge {}) begin".format(clk["name"]),
                "        if (cycle_counter < {}) begin".format(cycle_max_lit),
                "            cycle_counter <= cycle_counter + 1'b1;",
                "        end",
                "        fault_pulse <= (cycle_counter == {});".format(
                    pre_inject_lit),
                "    end",
                "    wire {} = fault_pulse;".format(ctrl_name),
            ])
        else:
            lines.extend([
                "    // Permanent fault: active from the injection cycle onward.",
                "    always @(posedge {}) begin".format(clk["name"]),
                "        if (cycle_counter < {}) begin".format(cycle_max_lit),
                "            cycle_counter <= cycle_counter + 1'b1;",
                "        end",
                "    end",
                "    wire {} = (cycle_counter >= {});".format(
                    ctrl_name, inject_lit),
            ])
    else:
        lines.extend([
            "    // Combinational design: no cycle dimension, activate at time 0.",
            "    wire {} = 1'b1;".format(ctrl_name),
        ])
    lines.append("")

    lines.append("    miter_circuit inst_miter (")
    for port in inputs:
        lines.append("        .in_{}({}),".format(port["name"], port["name"]))
    lines.append("        .in_{}({}),".format(ctrl_name, ctrl_name))
    lines.append("        .trigger(miter_trigger)")
    lines.append("    );")
    lines.append("")

    has_assumptions = auto_rst or auto_en or bool(custom_exprs)
    if has_assumptions:
        lines.append("    always @(*) begin")
        if auto_rst:
            lines.extend([
                "        if (cycle_counter < {}) begin".format(init_max_lit),
                "            assume({} == 1'b1);".format(rst["name"]),
                "        end else begin",
                "            assume({} == 1'b0);".format(rst["name"]),
                "        end",
            ])
        if auto_en:
            lines.append("        assume({} == 1'b1);".format(en["name"]))
        for expr in custom_exprs:
            lines.append("        assume({});".format(expr))
        lines.append("    end")
    lines.append("endmodule")
    lines.append("")

    return "\n".join(lines)


def _build_ys(files, top_module, cell_name, bit_index, mutate_mode,
              ctrl_name, fault_timing="permanent",
              inject_cycle=INIT_CYCLES, wrapper_basename="miter_wrapper.v"):
    basenames = [os.path.basename(f) for f in files]
    read_lines = ["read_verilog {}".format(name) for name in basenames]

    lines = [
        "# ------------------------------------------------------------",
        "# FormaCut mutation task (Yosys built-in mutate + miter -equiv)",
        "#   top    : {}".format(top_module),
        "#   cell   : {} [{}]".format(cell_name, bit_index),
        "#   mode   : {}".format(mutate_mode),
        "#   timing : {}".format(fault_timing),
        "#   cycle  : {}".format(inject_cycle),
        "#   ctrl   : {}".format(ctrl_name),
        "# ------------------------------------------------------------",
        "",
        "# 1. Faulty copy.  This is the first 'prep' in this Yosys",
        "#    process, so its generated cell names match extractor.py.",
    ]
    lines.extend(read_lines)
    lines.extend([
        "prep -top {}".format(top_module),
        "flatten",
        "mutate -mode {} -module {} -cell {} -port Q -portbit {} -ctrl {} 1 1".format(
            mutate_mode, top_module, cell_name, bit_index, ctrl_name),
        "# Make the power-on state deterministic before the two copies meet.",
        "setundef -init -zero",
        "rename {} faulty_top".format(top_module),
        "design -stash faulty",
        "",
        "# 2. Golden copy.  The extra control input is unused here, but it",
        "#    gives both copies the same interface for miter -equiv.",
    ])
    lines.extend(read_lines)
    lines.extend([
        "prep -top {}".format(top_module),
        "flatten",
        "add -input {} 1 {}".format(ctrl_name, top_module),
        "setundef -init -zero",
        "rename {} golden_top".format(top_module),
        "design -stash golden",
        "",
        "# 3. Standard Yosys double-copy miter + generated equality assert.",
        "design -reset",
        "design -copy-from golden golden_top",
        "design -copy-from faulty faulty_top",
        "miter -equiv -flatten -make_assert golden_top faulty_top miter_circuit",
        "",
        "# 4. Harness: init window, injection cycle, input assumptions.",
        "read_verilog -sv {}".format(wrapper_basename),
        "prep -top miter_wrapper",
        "flatten",
        "async2sync",
        "dffunmap",
        "",
    ])
    return "\n".join(lines)


def _build_sby(ys_basename, file_paths, project_root, depth):
    files = []
    for path in file_paths:
        rel = _rel_posix(path, project_root)
        if rel not in files:
            files.append(rel)

    lines = [
        "[options]",
        "mode bmc",
        "depth {}".format(depth),
        "",
        "[engines]",
        "smtbmc yices",
        "",
        "[script]",
        "script {}".format(ys_basename),
        "",
        "[files]",
    ]
    lines.extend(files)
    lines.append("")
    return "\n".join(lines)


def build_miter(v_files, top_module, inputs, outputs, internal_regs,
                fault_effect="flip", use_constraints=True, custom_assume=None,
                depth=5, fault_timing="permanent", inject_cycles=None):
    project_root = _project_root()
    files = normalize_files(v_files)
    tasks_dir = os.path.join(project_root, "workspace", "tasks")

    basenames = [os.path.basename(f) for f in files]
    if len(set(basenames)) != len(basenames):
        raise ValueError(
            "多个源文件使用了相同的文件名，SBY 复制到 src/ 时会冲突: {}".format(
                basenames))

    fault_key = str(fault_effect).lower()
    if fault_key not in FAULT_MODES:
        raise ValueError(
            "未知故障类型 '{}'，支持: flip/SEU, set/SA1, reset/SA0".format(
                fault_effect))
    mutate_mode = FAULT_MODES[fault_key]

    timing_key = str(fault_timing).lower()
    if timing_key not in FAULT_TIMINGS:
        raise ValueError(
            "未知故障时间语义 '{}'，支持: auto, permanent, transient".format(
                fault_timing))
    if timing_key == "auto":
        # SEU/bit-flip is a transient event; stuck-at faults are persistent.
        timing_key = "transient" if mutate_mode == "inv" else "permanent"

    if not outputs:
        print("⚠️  顶层没有输出端口，所有故障都会被判定为不可观察（PASS）。")

    if os.path.exists(tasks_dir):
        shutil.rmtree(tasks_dir)
    os.makedirs(tasks_dir)

    tasks = []
    if not internal_regs:
        print("⚠️  没有发现内部寄存器，无法生成故障注入任务。")
        return tasks

    clk = _find_port(inputs, {"clk", "clock", "clk_i", "clock_i"})
    is_seq = clk is not None
    ctrl_name = _choose_ctrl_name(inputs)

    cycles = parse_cycle_spec(inject_cycles)
    if not is_seq and cycles != [0]:
        print("⚠️  组合逻辑没有时钟，注错周期固定为 0（忽略 {}）".format(cycles))
        cycles = [0]

    total_bits = sum(reg.get("width", 1) for reg in internal_regs)
    used_names = set()

    for cycle in cycles:
        wrapper_basename = "miter_wrapper_cyc{}.v".format(cycle)
        wrapper_path = os.path.join(tasks_dir, wrapper_basename)
        wrapper_code = _build_wrapper(
            inputs, use_constraints, custom_assume, ctrl_name,
            timing_key, cycle)
        with open(wrapper_path, "w", encoding="utf-8") as f:
            f.write(wrapper_code)

        # ``depth`` is the number of cycles *after* injection.  The total SBY
        # depth must also cover the injection cycle itself.
        sby_depth = depth + cycle

        for reg in internal_regs:
            reg_name = reg["name"]
            reg_width = reg.get("width", 1)

            for bit_index in range(reg_width):
                task_name = _safe_task_name(
                    reg_name, bit_index, cycle, used_names)
                ys_path = os.path.join(tasks_dir, "{}.ys".format(task_name))
                sby_path = os.path.join(tasks_dir, "{}.sby".format(task_name))

                ys_code = _build_ys(
                    files, top_module, reg_name, bit_index,
                    mutate_mode, ctrl_name, timing_key,
                    cycle, wrapper_basename)
                with open(ys_path, "w", encoding="utf-8") as f:
                    f.write(ys_code)

                sby_code = _build_sby(
                    os.path.basename(ys_path),
                    files + [wrapper_path, ys_path],
                    project_root,
                    sby_depth,
                )
                with open(sby_path, "w", encoding="utf-8") as f:
                    f.write(sby_code)

                tasks.append({
                    "task": task_name,
                    "sby": sby_path,
                    "ys": ys_path,
                    "cell": reg_name,
                    "bit": bit_index,
                    "fault": mutate_mode,
                    "fault_timing": timing_key,
                    "depth": sby_depth,
                    "inject_cycle": cycle,
                })

    print("✅ 已用 Yosys 内置 mutate + miter -equiv -make_assert 生成 {} 个故障任务".format(
        len(tasks)))
    print("   故障模型: {}".format(FAULT_LABELS.get(mutate_mode, mutate_mode)))
    print("   时间语义: {}".format(
        FAULT_TIMING_LABELS.get(timing_key, timing_key)))
    print("   注错周期: {}".format(cycles))
    print("   故障空间: {} 个 bit 位点 × {} 个注错周期 = {} 个故障实例".format(
        total_bits, len(cycles), len(tasks)))
    print("   任务目录: {}".format(tasks_dir))
    if is_seq:
        if timing_key == "transient":
            enable_note = "每个周期 N：只在第 N 拍为 1（单拍脉冲）"
        else:
            enable_note = "每个周期 N：第 N 拍起为 1（持续有效）"
    else:
        enable_note = "组合逻辑，时间 0 起为 1"
    print("   故障使能: {}".format(enable_note))
    print("   BMC 深度: 每任务 {} 拍（注错后观察窗口），"
          "总深度范围 {}–{}".format(
              depth, depth + min(cycles), depth + max(cycles)))
    init_note = "setundef -init -zero"
    if use_constraints:
        init_note += " + reset 序列（存在 rst/reset 时）"
    print("   初态对齐: {}".format(init_note))
    return tasks
