# FormaCut 实验复现说明

本目录对应 `实验设计方案1.md` 中的 E1–E4，以及 T1–T6 的原始结果。
所有原始 CSV/JSON 写入 `reports/experiments/`。

## 一键运行

Linux / Docker：

```bash
bash experiments/run_all.sh
```

Windows PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File experiments\run_all.ps1
```

也可以只运行某一组：

```bash
python -B experiments/run_experiments.py --only e1   # T1/T2/T3（含仿真核查）
python -B experiments/run_experiments.py --only e3   # T4 深度敏感性
python -B experiments/run_experiments.py --only e4   # T5 故障模型/时间语义
python -B experiments/run_experiments.py --only versions
```

依赖：Yosys、SBY、Yices（以及本实验仿真用的 Icarus Verilog / vvp）。
`core/toolchain.py` 会自动探测 OSS CAD Suite；也可以用
`FORMACUT_TOOLCHAIN` 指定 `bin` 目录。当前记录的版本见
`reports/experiments/versions.json`。

## 实验口径

### T1

门数 = `yosys prep -top <top>; flatten` 后、扣除 FF cell 后的功能 cell 数
（不进行工艺映射）；FF 数 = FF cell 数；寄存器 bit 位点数 = FF 的 Q 位宽之和；故障数
N = 寄存器 bit 位点数 × 注错周期数。

### E1/T2

- **A 组（全故障仿真）**：对每个 `(cell, bit, cycle)` 故障实例，用 Yosys 生成一个
  不带断言的仿真 miter（golden/faulty 双副本，故障控制端口 `formacut_fault_en`），
  用 Icarus 编译并运行固定约束的 testbench；记录每次故障的墙钟耗时。
- **B 组（形式化筛减）**：运行
  `python core/main.py <circuit> <top> flip true --fault-timing transient --inject-cycles ... --depth 5 --timeout 600`。
  `T_B` 取整个 CLI 墙钟时间（解析、任务生成、SBY）；`formal_sum_sec` 是 CSV 中
  任务时间之和。
- **C 组（剩余故障仿真）**：只对 B 中非 `PASS` 的故障运行与 A 相同的仿真；
  `T_C = T_B + T_rem`，`加速比 = T_A / T_C`。
- 对注错周期 N 的故障，仿真窗口固定为 step `0..N+4`（即注错后 5 拍），与
  `--depth 5` 一致；A 组的全部 fault 和 C 组的剩余 fault 使用同一序列生成逻辑。

> 当前演示电路在 `use_constraints=true` 下只有 `clk/rst/en` 输入：`rst` 在
> step 0–2 为 1、之后为 0，`en=1`；没有自由数据输入，因此没有随机激励种子。
> 这是本轮初步实验的一个限制，重做时应加入带数据输入的时序电路并固定随机种子。
> 另外，本轮 `T_A`/`T_rem` 包含“每故障 Yosys 生成 miter + Icarus 编译 + vvp 运行”
> 的端到端时间，不是纯仿真运行时间；正式对比前应拆分生成/编译/运行时间并重复计时。

### E2/T3

对 E1 的 A 组仿真结果直接做全量核查：C2/C3 的故障空间只有 48/24 个实例，
因此采用 100% 仿真核查（而非 10% 抽样）；记录 PRUNED 中仿真出现差异的误筛数，
以及 KEEP 在仿真窗口内是否可观察。C1 因 N=0 无法核查。

### E3/T4

本轮选择 C3 `masked_counter` 的 `reset`（SA0）+ `permanent`，周期 0–5，
`--depth 1,2,4,8,16`。目的：利用 SA0 的可见性依赖计数器何时把对应 bit 置 1，
暴露“深度不足把有影响的故障判为 PRUNED”的有界性风险。原始结果见
`reports/experiments/e3_result.json` 和各 `e3_c3_sa0_depth*` 文件。

### E4/T5

C3 上运行：

```text
flip  + transient  cycles 0-5 (depth 5)
flip  + permanent  cycles 0-5 (depth 5)
set   + permanent  cycles 0-5 (depth 5)   # SA1 / const1
reset + permanent  cycles 0-5 (depth 5)   # SA0 / const0
```

结果见 `reports/experiments/e4_result.json` 和 `e4_c3_*_meta.json`。

## 结果文件

| 文件 | 内容 |
| --- | --- |
| `t1_circuits.json` | T1 电路规模与故障空间 |
| `e1_summary.json` | T1/T2/T3 的全量汇总（含每个故障的仿真观测结果） |
| `e1_C{1,2,3}_result.json` | 单电路 E1/E2 结果 |
| `e1_C2_formal_report.csv` / `e1_C3_formal_report.csv` | B 组逐故障 CSV |
| `e2_C{1,2,3}.json` | T3 核查汇总 |
| `e3_result.json` | T4 深度敏感性汇总 |
| `e4_result.json` | T5 模型/时间语义汇总 |
| `versions.json` | 工具版本 |
| `run_all.log` | 本轮一键运行日志 |

## 初步结论与限制

- C2/C3 的筛减结论和全量仿真核查（0 误筛）可以保留；C1 因无内部寄存器 N=0，
  不能作为有效组合电路对照，需要更换电路或扩展故障模型。
- 当前 T2 的 T_C 大于 T_A（加速比 0.545× / 0.508×），主要因为单任务启动开销和
  每故障重新编译；效率实验需要做并行化/批量化和计时口径重做，详见
  `实验设计方案1.md` 第 4.1 节。
