# 单 bit 瞬时/永久翻转与注错周期改造说明

## 1. 目标与故障空间

原来的实现只有一种时间语义（从固定第 3 拍开始持续翻转）和一个固定注错拍。
本次改造把故障空间扩展为：

```text
故障空间 = 寄存器 bit 位 × 注错周期 × 时间语义 × 故障模型
```

- **寄存器 bit 位**：`mutate -port Q -portbit N`，每个任务只改一个 bit；
- **注错周期**：`--inject-cycle` / `--inject-cycles`，支持单值、列表和区间；
- **时间语义**：`--fault-timing auto|permanent|transient`；`auto`（默认）让
  `flip`/`inv`（SEU）使用瞬时模型，`set`/`reset`（SA0/SA1）使用永久模型；也可以显式覆盖；
- **故障模型**：`flip`/`inv`、`set`/`const1`、`reset`/`const0`。

例如：

```bash
# 1 个 bit 位点 × 1 个注错周期
python core/main.py circuits/seq_counter/masked_counter.v masked_counter \
    flip true --fault-timing transient --inject-cycle 4

# 4 个 bit 位点 × 6 个注错周期 = 24 个故障实例
python core/main.py circuits/seq_counter/masked_counter.v masked_counter \
    flip true --fault-timing transient --inject-cycles 0-5

# 16 个 bit 位点 × 3 个注错周期 = 48 个故障实例
python core/main.py circuits/seq_counter/tmr_demo.v tmr_demo \
    flip false --fault-timing transient --inject-cycles 3,4,5
```

## 2. 注错周期定义

`--fault-timing auto`（默认）按故障模型选择：`flip`/`inv`（SEU）使用
`transient`，`set`/`reset`（SA0/SA1）使用 `permanent`。需要固定语义时显式
传 `--fault-timing permanent` 或 `--fault-timing transient`。

### 2.1 绝对周期与共同初态窗口

- 注错周期 `N` 是 **0-based 绝对周期**，对应 SBY trace 的 `step N`；
- 默认 `N = 3`，即 3 拍共同初态窗口之后；
- 允许 `N < 3`：此时故障注入发生在共同初态/复位窗口内，可能被复位或输出掩码屏蔽，这本身是有意义的故障实例；
- `cycle_counter` 的宽度按 `max(N, INIT_CYCLES)` 计算，保证计数器既能到达注错拍，也能完成 3 拍复位窗口；
- 复位假设仍为：`cycle_counter < 3` 时 `rst = 1`，之后 `rst = 0`。

### 2.2 永久翻转（permanent）

```verilog
reg [W-1:0] cycle_counter = 0;

always @(posedge clk) begin
    if (cycle_counter < MAX_CYCLE)
        cycle_counter <= cycle_counter + 1'b1;
end

wire formacut_fault_en = (cycle_counter >= INJECT_CYCLE);
```

从第 `N` 拍起一直有效。适合永久 bit-flip / 固化 SA0/SA1。

### 2.3 瞬时翻转（transient）

`N = 0` 时：

```verilog
wire formacut_fault_en = (cycle_counter == 0);
```

`N > 0` 时：

```verilog
reg fault_pulse = 1'b0;

always @(posedge clk) begin
    if (cycle_counter < MAX_CYCLE)
        cycle_counter <= cycle_counter + 1'b1;
    fault_pulse <= (cycle_counter == INJECT_CYCLE - 1);
end

wire formacut_fault_en = fault_pulse;
```

只在第 `N` 拍为 1，第 `N+1` 拍回到 0。

### 2.4 波形对照

| 拍数 | counter (N=3) | permanent N=3 | transient N=3 | counter (N=5) | transient N=5 |
| --- | --- | --- | --- | --- | --- |
| 0 | 0 | 0 | 0 | 0 | 0 |
| 1 | 1 | 0 | 0 | 1 | 0 |
| 2 | 2 | 0 | 0 | 2 | 0 |
| 3 | 3 | 1 | 1 | 3 | 0 |
| 4 | 3 | 1 | 0 | 4 | 0 |
| 5 | 3 | 1 | 0 | 5 | 1 |
| 6 | 3（饱和） | 1 | 0 | 5（饱和） | 0 |

> 周期 0–2 属于共同初态/复位窗口；周期 3 起为复位释放后的观察窗口。

## 3. 代码修改点与具体功能

### 3.1 core/miter_builder.py

| 修改点 | 具体功能 |
| --- | --- |
| 新增 `parse_cycle_spec()` | 解析 `4`、`3,4,5`、`0-5`、`3-5,7` 等注错周期规格 |
| 新增 `_bin_literal()` | 生成与 `cycle_counter` 位宽匹配的 Verilog 二进制字面量 |
| `_build_wrapper(..., inject_cycle)` | 按注错周期生成 permanent/transient 波形；计数器宽度随最大周期变化 |
| `_build_ys(..., inject_cycle, wrapper_basename)` | 每个任务读取对应周期的 `miter_wrapper_cycN.v` |
| `_safe_task_name(..., inject_cycle)` | 任务名加入 `_cycN`，区分同一 bit 的不同注错周期 |
| `build_miter(..., inject_cycles=None)` | 遍历所有周期；总任务数 = bit 位点数 × 周期数；每个任务深度 = `depth + N` |
| `fault_timing="auto"` 解析 | `flip`/`inv` → `transient`；`set`/`reset` → `permanent`；显式参数优先 |
| 任务元数据 | 每个任务携带 `inject_cycle`、`depth`、`fault_timing` |

生成的任务文件示例：

```text
workspace/tasks/miter_wrapper_cyc3.v
workspace/tasks/miter_wrapper_cyc4.v
workspace/tasks/miter_wrapper_cyc5.v
workspace/tasks/task_procdff_31_bit0_cyc3.ys
workspace/tasks/task_procdff_31_bit0_cyc3.sby
...
```

### 3.2 core/main.py

| 修改点 | 具体功能 |
| --- | --- |
| `run_pipeline(..., inject_cycles=None)` | 把周期规格传给 `build_miter` |
| `--inject-cycle` / `--inject-cycles` | 新增 CLI 参数，默认 `3`；单值/列表/区间 |
| `--fault-timing {auto,permanent,transient}` | 默认 `auto`；显式覆盖时间语义 |
| 启动日志 | 打印时间语义、注错周期、深度和超时 |

### 3.3 core/runner.py、core/reporter.py

| 修改点 | 具体功能 |
| --- | --- |
| `runner.run_all_tasks` | 每个 result 携带 `inject_cycle`、`depth`、`fault_timing` |
| `reporter.save_reports` | CSV 逐任务写入 `inject_cycle`、`depth`；summary 写入 `inject_cycles` 列表和最大 `bmc_depth` |

CSV 目前为：

```text
task,cell,bit,fault,fault_timing,status,decision,time,depth,inject_cycle
```

JSON summary 中包含：

```json
{
  "fault_model": "inv",
  "fault_timing": "transient",
  "total_faults": 48,
  "bmc_depth": 10,
  "inject_cycles": [3, 4, 5]
}
```

### 3.4 测试电路

- `circuits/seq_counter/tmr_demo.v`：TMR + 无保护输出，单周期时 12 PRUNED / 4 KEEP；
- 新增 `circuits/seq_counter/masked_counter.v`：`out = rst ? 0 : count`。
  - 周期 0–2 的瞬时故障被 `rst` 输出掩码屏蔽；
  - 周期 3–5 的瞬时故障在复位释放后可见；
  - 用于直观展示“同一 bit、不同注错周期”可以有不同筛减结论。

## 4. 实测结果

### 4.1 TMR 演示：16 bit × 周期 3,4,5（瞬时）

```bash
python core/main.py circuits/seq_counter/tmr_demo.v tmr_demo \
    flip false --fault-timing transient --inject-cycles 3-5
```

结果：

```text
故障空间: 16 bit × 3 周期 = 48 个故障实例
PASS/PRUNED: 36
FAIL/KEEP:   12
缩减率: 75.00%
BMC 深度: 8–10（每任务 depth=5，总深度 = 5 + N）
```

raw 位的失败点分别出现在 `step 3`、`step 4`、`step 5`，证明每个任务确实在指定周期注错。

### 4.2 masked_counter：4 bit × 周期 0–5（瞬时）

```bash
python core/main.py circuits/seq_counter/masked_counter.v masked_counter \
    flip true --fault-timing transient --inject-cycles 0-5
```

结果：

```text
故障空间: 4 bit × 6 周期 = 24 个故障实例
cycle 0,1,2: 12 PASS/PRUNED（复位窗口内被 out 掩码）
cycle 3,4,5: 12 FAIL/KEEP（复位释放后可见）
缩减率: 50.00%
```

### 4.3 masked_counter：4 bit × 周期 0–5（永久）

```bash
python core/main.py circuits/seq_counter/masked_counter.v masked_counter \
    flip true --fault-timing permanent --inject-cycles 0-5
```

结果：

```text
故障空间: 4 bit × 6 周期 = 24 个故障实例
PASS/PRUNED: 0
FAIL/KEEP:   24
缩减率: 0.00%
```

永久故障即使注入在复位窗口内，复位释放后仍持续有效，因此全部保留。
这与瞬时模式的 50% 缩减形成对比，说明“注错周期 + 时间语义”必须一起建模。

当前保留的对照报表：

- `reports/tmr_demo_report.csv`：瞬时、周期 3–5，48 个实例；
- `reports/masked_counter_report.csv`：瞬时、周期 0–5，24 个实例；
- `reports/masked_counter_permanent_report.csv`：永久、周期 0–5，24 个实例。

### 4.4 单周期回归

| 用例 | 时间语义 | 结果 |
| --- | --- | --- |
| `tmr_demo flip false --inject-cycle 3` | transient | 12 PRUNED / 4 KEEP，75% |
| `counter reset true "en == 1'b0"` | permanent（auto，const0） | 4/4 PRUNED，100% |
| `observer_test flip false` | transient（auto，inv） | 2/2 PRUNED，100% |
| `tmr_counter flip false` | transient（auto，inv） | 12/12 PRUNED，100% |
| `safe_counter reset true "mode == 1'b1"` | permanent（auto，const0） | 4/4 PRUNED，100% |

## 5. 如何验证周期确实生效

1. **看失败 step**：对 raw 位的失败日志，`--inject-cycles 3-5` 的三个任务分别在
   `step 3`、`step 4`、`step 5` 报 `failed assertion`。
2. **看 VCD**：每个任务的 `engine_0/trace.vcd` 中 `formacut_fault_en` /
   `fault_pulse` 只在对应周期为 1。
3. **看 CSV**：每行都有 `inject_cycle`，同一 `cell,bit` 会出现多行，对应不同周期。
4. **看任务名**：任务名带 `_cycN`，`.ys` 注释中也有 `cycle : N`。

## 6. 语义边界与后续工作

1. **瞬时翻转是 Q 端单拍脉冲**：如果寄存器 D 逻辑读取 Q（如计数器），被污染的值
   可能在下一个时钟沿锁存并持续；如果 D 与 Q 无关，可见影响主要局限于注错拍。
2. **不是直接改写 FF 状态位**：当前 `mutate` 作用在 Q 端线网上。若论文要求
   “严格翻转存储状态位、且与 D 无关也持续”，需要做状态级注入（shadow register
   或 next-state 注入），可与 uArchiFI 的时序故障模型对比。
3. **周期 0–2**：属于共同初态/复位窗口；是否被筛掉取决于设计的复位和输出掩码，
   这是有意义的环境相关结论，不应简单视为“越早越容易被筛掉”。
4. **组合逻辑**：没有时钟维度，注错周期固定为 0；工具会忽略用户给出的非零周期并提示。
5. **深度**：`--depth` 仍是注错后的观察拍数；总 SBY 深度 = `--depth + N`。

## 7. 修改文件清单

| 文件 | 修改内容 |
| --- | --- |
| `core/miter_builder.py` | 周期解析、per-cycle wrapper、任务命名、故障空间遍历 |
| `core/main.py` | `--inject-cycle` / `--inject-cycles`，参数传递 |
| `core/runner.py` | 结果携带 `inject_cycle`、`depth` |
| `core/reporter.py` | CSV 逐任务周期；summary `inject_cycles` 列表 |
| `readme.md` | 使用说明、参数、结果 |
| `circuits/seq_counter/tmr_demo.v` | TMR + 无保护输出演示 |
| `circuits/seq_counter/masked_counter.v` | 复位窗口输出掩码演示 |
| `docs/fault_timing_changes.md` | 本文档 |
