#!/usr/bin/env python3
"""Preliminary experiment runner for 实验设计方案1.md.

The script produces data for E1-E5 and writes raw results under
``reports/experiments/``.  It intentionally keeps the simulation methodology
simple and explicit:

* formal pruning: ``python core/main.py ...`` (Yosys + SBY + Yices)
* full simulation: per fault, build a Yosys miter (without an assertion),
  compile it with Icarus Verilog and run a fixed constrained testbench
* for a fault injected at cycle N and observation depth D, the simulation
  checks steps 0..N+D-1, i.e. exactly the bounded window used by the formal
  run for that fault

Run with the OSS CAD Suite on PATH or set FORMACUT_TOOLCHAIN; the toolchain
helper in core/toolchain.py already knows the common install locations.
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from extractor import FF_CELL_TYPES, extract_ports  # noqa: E402
from toolchain import find_tool, get_env  # noqa: E402

EXP_DIR = ROOT / "reports" / "experiments"
SCRATCH_DIR = ROOT / "experiments" / "scratch"
CTRL = "formacut_fault_en"

CIRCUITS = {
    "C1": {
        "circuit": "circuits/comb_adder/adder.v",
        "top": "adder",
        "kind": "comb",
        "cycles": "0",
        "cycle_list": [0],
        "note": "4-bit combinational adder",
    },
    "C2": {
        "circuit": "circuits/seq_counter/tmr_demo.v",
        "top": "tmr_demo",
        "kind": "seq",
        "cycles": "3-5",
        "cycle_list": [3, 4, 5],
        "note": "TMR + unprotected raw counter",
    },
    "C3": {
        "circuit": "circuits/seq_counter/masked_counter.v",
        "top": "masked_counter",
        "kind": "seq",
        "cycles": "0-5",
        "cycle_list": [0, 1, 2, 3, 4, 5],
        "note": "counter with rst output mask",
    },
}


def ensure_dirs():
    EXP_DIR.mkdir(parents=True, exist_ok=True)
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)


def run_cmd(cmd, cwd=ROOT, timeout=None, env=None):
    start = time.perf_counter()
    try:
        res = subprocess.run(
            cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL)
        elapsed = time.perf_counter() - start
        return res.returncode, elapsed, (res.stdout or "") + "\n" + (res.stderr or "")
    except subprocess.TimeoutExpired:
        elapsed = time.perf_counter() - start
        return 124, elapsed, "TIMEOUT"


def read_csv(path):
    if not Path(path).exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def read_json(path):
    if not Path(path).exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def circuit_stats(cid):
    info = CIRCUITS[cid]
    inputs, outputs, regs = extract_ports([info["circuit"]], info["top"])
    info["inputs"] = inputs
    info["outputs"] = outputs
    info["regs"] = regs
    json_path = ROOT / "workspace" / "json" / ("%s.json" % info["top"])
    netlist = read_json(json_path)
    top = netlist.get("modules", {}).get(info["top"], {})
    cells = top.get("cells", {})
    ff_cells = [c for c in cells.values() if c.get("type") in FF_CELL_TYPES]
    reg_bits = sum(len(c.get("connections", {}).get("Q", []))
                   for c in ff_cells)
    return {
        "id": cid,
        "circuit": info["circuit"],
        "top": info["top"],
        "kind": info["kind"],
        "cycles": info["cycles"],
        "cycle_count": len(info["cycle_list"]),
        "inputs": inputs,
        "outputs": outputs,
        "regs": regs,
        "gate_cells_yosys": len(cells) - len(ff_cells),
        "total_cells_yosys": len(cells),
        "ff_cells": len(ff_cells),
        "reg_bits": reg_bits,
        "fault_total": reg_bits * len(info["cycle_list"]),
        "output_ports": len(outputs),
        "note": info["note"],
    }


def run_t1():
    stats = {cid: circuit_stats(cid) for cid in CIRCUITS}
    write_json(EXP_DIR / "t1_circuits.json", stats)
    print("[T1] " + ", ".join(
        "%s: cells=%d ff=%d bits=%d N=%d" % (
            cid, s["total_cells_yosys"], s["ff_cells"], s["reg_bits"],
            s["fault_total"])
        for cid, s in stats.items()))
    return stats


def run_formal(exp_id, cid, fault="flip", timing="transient",
               cycles=None, depth=5, timeout=600):
    info = CIRCUITS[cid]
    cycles = cycles if cycles is not None else info["cycles"]
    env = get_env()
    report = ROOT / "reports" / ("%s_report.csv" % info["top"])
    summary = ROOT / "reports" / ("%s_summary.json" % info["top"])
    for p in (report, summary):
        if p.exists():
            p.unlink()
    cmd = [
        sys.executable, "-B", str(ROOT / "core" / "main.py"),
        info["circuit"], info["top"], fault, "true",
        "--fault-timing", timing,
        "--inject-cycles", str(cycles),
        "--depth", str(depth),
        "--timeout", str(timeout),
    ]
    rc, wall, output = run_cmd(cmd, cwd=ROOT, timeout=timeout * 200 + 120,
                               env=env)
    rows = read_csv(report)
    summ = read_json(summary)
    raw_report = EXP_DIR / ("%s_report.csv" % exp_id)
    raw_summary = EXP_DIR / ("%s_summary.json" % exp_id)
    if report.exists():
        shutil.copy2(report, raw_report)
    if summary.exists():
        shutil.copy2(summary, raw_summary)
    sby_sum = 0.0
    try:
        sby_sum = float(summ.get("formal_time_sec", 0.0))
    except (TypeError, ValueError):
        pass
    meta = {
        "exp_id": exp_id,
        "circuit_id": cid,
        "circuit": info["circuit"],
        "top": info["top"],
        "fault": fault,
        "fault_timing": timing,
        "inject_cycles": cycles,
        "depth": depth,
        "timeout": timeout,
        "returncode": rc,
        "wall_sec": round(wall, 3),
        "formal_sum_sec": round(sby_sum, 3),
        "generation_overhead_sec": round(max(0.0, wall - sby_sum), 3),
        "rows": len(rows),
        "summary": summ,
        "report": str(raw_report.relative_to(ROOT)) if raw_report.exists() else "",
        "summary_path": str(raw_summary.relative_to(ROOT)) if raw_summary.exists() else "",
        "output_tail": "\n".join(output.splitlines()[-20:]),
    }
    write_json(EXP_DIR / ("%s_meta.json" % exp_id), meta)
    counts = {"PASS": 0, "FAIL": 0, "UNKNOWN": 0, "ERROR": 0}
    for row in rows:
        counts[row.get("status", "ERROR")] = counts.get(row.get("status", "ERROR"), 0) + 1
    meta["counts"] = counts
    return {"meta": meta, "rows": rows, "reachable": meta}


def build_sim_miter(cid, row, out_v):
    info = CIRCUITS[cid]
    circuit = info["circuit"]
    top = info["top"]
    cell = row["cell"]
    bit = row["bit"]
    fault = row["fault"]
    if not out_v:
        out_v = SCRATCH_DIR / "miter_sim.v"
    out_v = Path(out_v)
    out_v.parent.mkdir(parents=True, exist_ok=True)
    ys = out_v.with_suffix(".ys")
    script = "\n".join([
        "read_verilog %s" % circuit,
        "prep -top %s" % top,
        "flatten",
        "mutate -mode %s -module %s -cell %s -port Q -portbit %s -ctrl %s 1 1" % (
            fault, top, cell, bit, CTRL),
        "setundef -init -zero",
        "rename %s faulty_top" % top,
        "design -stash faulty",
        "",
        "read_verilog %s" % circuit,
        "prep -top %s" % top,
        "flatten",
        "add -input %s 1 %s" % (CTRL, top),
        "setundef -init -zero",
        "rename %s golden_top" % top,
        "design -stash golden",
        "",
        "design -reset",
        "design -copy-from golden golden_top",
        "design -copy-from faulty faulty_top",
        "miter -equiv -flatten golden_top faulty_top miter_circuit",
        "write_verilog -noattr %s" % out_v.as_posix(),
        "",
    ])
    ys.write_text(script, encoding="utf-8")
    rc, _, out = run_cmd([find_tool("yosys"), "-q", "-s", str(ys)], cwd=ROOT,
                         env=get_env())
    if rc != 0 or not out_v.exists():
        raise RuntimeError("simulation miter build failed: %s" % out[-1000:])
    return out_v


def tb_code(cid, row, depth):
    info = CIRCUITS[cid]
    inputs = info["inputs"]
    n = int(row["inject_cycle"])
    timing = row["fault_timing"]
    last = n + int(depth) - 1
    lines = [
        "`timescale 1ns/1ps",
        "module tb;",
        "  reg clk = 0;",
        "  always #5 clk = ~clk;",
    ]
    for p in inputs:
        name = p["name"]
        if name == "clk":
            continue
        if p.get("width", 1) > 1:
            lines.append("  reg [%d:0] %s;" % (p["width"] - 1, name))
        else:
            lines.append("  reg %s;" % name)
    lines += [
        "  reg fault_en;",
        "  wire trigger;",
        "  integer step;",
        "  integer first;",
        "  miter_circuit dut(",
        "    .in_clk(clk),",
    ]
    for p in inputs:
        if p["name"] == "clk":
            continue
        lines.append("    .in_%s(%s)," % (p["name"], p["name"]))
    lines += [
        "    .in_%s(fault_en)," % CTRL,
        "    .trigger(trigger)",
        "  );",
        "  initial begin",
        "    step = 0; first = -1;",
        "    fault_en = ((%d) == 0);" % n,
    ]
    for p in inputs:
        name = p["name"]
        if name == "clk":
            continue
        if name == "rst" or name == "reset":
            lines.append("    %s = 1'b1;" % name)
        elif name == "en" or name == "enable":
            lines.append("    %s = 1'b1;" % name)
        else:
            lines.append("    %s = 0;" % name)
    lines += [
        "    #1;",
        "    if (trigger === 1'b1) first = 0;",
        "    repeat (%d) begin" % last,
        "      @(posedge clk); #1; step = step + 1;",
        "      @(negedge clk);",
        "      %s = (step < 3) ? 1'b1 : 1'b0;" % (
            "rst" if any(p["name"] == "rst" for p in inputs)
            else ("reset" if any(p["name"] == "reset" for p in inputs) else "rst_missing")),
    ]
    if any(p["name"] in ("en", "enable") for p in inputs):
        en_name = "en" if any(p["name"] == "en" for p in inputs) else "enable"
        lines.append("      %s = 1'b1;" % en_name)
    if timing == "transient":
        lines.append("      fault_en = (step == %d) ? 1'b1 : 1'b0;" % n)
    else:
        lines.append("      fault_en = (step >= %d) ? 1'b1 : 1'b0;" % n)
    lines += [
        "      #1;",
        "      if (trigger === 1'b1 && first < 0) first = step;",
        "    end",
        '    $display("RESULT observable=%0d first_step=%0d", (first >= 0) ? 1 : 0, first);',
        "    $finish;",
        "  end",
        "endmodule",
        "",
    ]
    return "\n".join(lines)


def run_sim_fault(cid, row, depth, tag):
    out_v = SCRATCH_DIR / ("sim_%s_%s.v" % (tag, row.get("task", "fault")))
    start = time.perf_counter()
    build_sim_miter(cid, row, out_v)
    tb = out_v.with_name(out_v.stem + "_tb.v")
    tb.write_text(tb_code(cid, row, depth), encoding="utf-8")
    vvp_out = out_v.with_suffix(".vvp")
    env = get_env()
    rc, _, out = run_cmd([find_tool("iverilog"), "-g2005", "-o", str(vvp_out),
                          str(out_v), str(tb)], cwd=ROOT, env=env)
    if rc != 0:
        raise RuntimeError("iverilog failed: %s" % out[-1000:])
    rc2, _, out2 = run_cmd([find_tool("vvp"), str(vvp_out)], cwd=ROOT, env=env)
    if rc2 != 0:
        raise RuntimeError("vvp failed: %s" % out2[-1000:])
    elapsed = time.perf_counter() - start
    m = re.search(r"RESULT observable=([01]) first_step=(-?\d+)", out2)
    if not m:
        raise RuntimeError("simulation result parse failed: %s" % out2[-1000:])
    return {
        "sim_observable": int(m.group(1)),
        "sim_first_step": int(m.group(2)),
        "sim_sec": round(elapsed, 4),
    }


def run_e1_e2():
    all_results = {}
    for cid in ("C1", "C2", "C3"):
        info = CIRCUITS[cid]
        if cid == "C1":
            # C1 has no internal registers; run the CLI once to measure the
            # empty fault-space handling.
            formal = run_formal("e1_%s_formal" % cid, cid, "flip", "transient",
                                info["cycles"], 5, 600)
            sim_rows = []
            t_a = 0.0
            t_rem = 0.0
            for r in formal["rows"]:
                sim_rows.append(r)
            result = {
                "cid": cid,
                "formal": formal["meta"],
                "sim_rows": sim_rows,
                "t_a": round(t_a, 3),
                "t_rem": round(t_rem, 3),
                "note": "no internal registers -> N=0, no fault space",
            }
            write_json(EXP_DIR / ("e1_%s_result.json" % cid), result)
            all_results[cid] = result
            print("[%s] N=0, formal wall=%.2fs (no fault tasks)" % (
                cid, formal["meta"]["wall_sec"]))
            continue

        formal = run_formal("e1_%s_formal" % cid, cid, "flip", "transient",
                            info["cycles"], 5, 600)
        rows = formal["rows"]
        sim_rows = []
        t_a = 0.0
        t_rem = 0.0
        for idx, row in enumerate(rows, 1):
            sim = run_sim_fault(cid, row, 5, "e1_%s_%d" % (cid, idx))
            sim_rows.append(dict(row, **sim))
            t_a += sim["sim_sec"]
            if row.get("status") != "PASS":
                t_rem += sim["sim_sec"]
            if idx % 10 == 0 or idx == len(rows):
                print("[%s] simulated %d/%d" % (cid, idx, len(rows)))
        t_b = formal["meta"]["wall_sec"]
        t_c = t_b + t_rem
        result = {
            "cid": cid,
            "formal": formal["meta"],
            "sim_rows": sim_rows,
            "t_a": round(t_a, 3),
            "t_b": round(t_b, 3),
            "t_rem": round(t_rem, 3),
            "t_c": round(t_c, 3),
            "speedup": round(t_a / t_c, 3) if t_c > 0 else None,
        }
        write_json(EXP_DIR / ("e1_%s_result.json" % cid), result)
        all_results[cid] = result
        print("[%s] formal=%.2fs sim_total=%.2fs sim_rem=%.2fs speedup=%.3f" % (
            cid, t_b, t_a, t_rem, result["speedup"] or 0.0))
    write_json(EXP_DIR / "e1_summary.json", all_results)

    # E2 soundness check from the same exhaustive simulations.
    for cid, result in all_results.items():
        rows = result["sim_rows"]
        pruned = [r for r in rows if r.get("status") == "PASS"]
        keeps = [r for r in rows if r.get("status") == "FAIL"]
        false_prune = [r for r in pruned if r.get("sim_observable") == 1]
        keep_obs = [r for r in keeps if r.get("sim_observable") == 1]
        conservative = [r for r in keeps if r.get("sim_observable") == 0]
        e2 = {
            "cid": cid,
            "pruned_total": len(pruned),
            "pruned_sampled": len(pruned),
            "false_prune": len(false_prune),
            "false_prune_rate": (len(false_prune) / len(pruned)
                                 if pruned else 0.0),
            "keep_total": len(keeps),
            "keep_observable": len(keep_obs),
            "conservative_keep": len(conservative),
            "note": "small spaces -> exhaustive simulation (100% sampling)",
        }
        write_json(EXP_DIR / ("e2_%s.json" % cid), e2)
        print("[E2-%s] pruned=%d false=%d keep=%d keep_obs=%d conservative=%d" % (
            cid, len(pruned), len(false_prune), len(keeps), len(keep_obs),
            len(conservative)))
    return all_results


def run_e3():
    rows = []
    for depth in (1, 2, 4, 8, 16):
        exp_id = "e3_c3_sa0_depth%d" % depth
        res = run_formal(exp_id, "C3", "reset", "permanent", "0-5",
                         depth, 600)
        meta = res["meta"]
        counts = meta["counts"]
        total = sum(counts.values())
        pruned = counts.get("PASS", 0)
        rows.append({
            "depth": depth,
            "pruned": pruned,
            "keep": counts.get("FAIL", 0),
            "timeout": counts.get("UNKNOWN", 0),
            "error": counts.get("ERROR", 0),
            "rate": round(pruned / total * 100, 2) if total else 0.0,
            "formal_wall_sec": meta["wall_sec"],
            "formal_sum_sec": meta["formal_sum_sec"],
        })
        print("[E3] depth=%d pruned=%d keep=%d timeout=%d wall=%.2fs" % (
            depth, pruned, counts.get("FAIL", 0), counts.get("UNKNOWN", 0),
            meta["wall_sec"]))
    write_json(EXP_DIR / "e3_result.json", rows)
    return rows


def run_e4():
    rows = []
    # flip transient is normally the E1 C3 result; if E1 was not run in this
    # invocation, run it here so `--only e4` still gives the full T5 matrix.
    e1_c3 = read_json(EXP_DIR / "e1_C3_result.json")
    if e1_c3:
        rows.append({
            "circuit": "C3", "fault": "flip", "timing": "transient",
            "cycles": "0-5", "meta": e1_c3.get("formal", {}),
        })
    else:
        res = run_formal("e4_c3_flip_transient", "C3", "flip", "transient",
                         "0-5", 5, 600)
        rows.append({
            "circuit": "C3", "fault": "flip", "timing": "transient",
            "cycles": "0-5", "meta": res["meta"],
        })
        c = res["meta"]["counts"]
        print("[E4] flip transient: PASS=%d FAIL=%d UNKNOWN=%d wall=%.2fs" % (
            c.get("PASS", 0), c.get("FAIL", 0), c.get("UNKNOWN", 0),
            res["meta"]["wall_sec"]))
    for exp_id, fault, timing in (
        ("e4_c3_flip_permanent", "flip", "permanent"),
        ("e4_c3_set_permanent", "set", "permanent"),
        ("e4_c3_reset_permanent", "reset", "permanent"),
    ):
        res = run_formal(exp_id, "C3", fault, timing, "0-5", 5, 600)
        rows.append({
            "circuit": "C3", "fault": fault, "timing": timing,
            "cycles": "0-5", "meta": res["meta"],
        })
        c = res["meta"]["counts"]
        print("[E4] %s %s: PASS=%d FAIL=%d UNKNOWN=%d wall=%.2fs" % (
            fault, timing, c.get("PASS", 0), c.get("FAIL", 0),
            c.get("UNKNOWN", 0), res["meta"]["wall_sec"]))
    write_json(EXP_DIR / "e4_result.json", rows)
    return rows


def versions():
    env = get_env()
    out = {}
    for name, cmd in (
        ("yosys", [find_tool("yosys"), "-V"]),
        ("sby", [find_tool("sby"), "--version"]),
        ("yices", [find_tool("yices-smt2"), "--version"]),
        ("z3", [find_tool("z3"), "--version"]),
        ("iverilog", [find_tool("iverilog"), "-V"]),
    ):
        rc, _, text = run_cmd(cmd, cwd=ROOT, env=env, timeout=30)
        out[name] = " ".join(text.split())[:500]
    out["python"] = sys.version.split()[0]
    write_json(EXP_DIR / "versions.json", out)
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="all",
                        help="comma separated: e1,e2,e3,e4,versions")
    args = parser.parse_args()
    ensure_dirs()
    only = args.only.lower()
    if only in ("all", "versions"):
        print("Versions:", json.dumps(versions(), ensure_ascii=False))
    if only in ("all", "e1"):
        run_t1()
        run_e1_e2()
    if only in ("all", "e3"):
        run_e3()
    if only in ("all", "e4"):
        run_e4()


if __name__ == "__main__":
    main()
