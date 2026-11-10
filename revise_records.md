# 修改记录（revise_records）

---

## 〇、2026-11-10 FMU 输入接口改名：`h_conv_in` → `UA_in`

> 变更来源：模型侧只把输入变量 `h_conv_in` 改名为 `UA_in`（整机换热系数，单位 `W/K`、
> 初值 `20.0`、description `W/K` 均未变），其余 7 个变量的名称/因果/类型/单位/初值完全不变。
> FMU guid：`ca2c7179-f127-4519-b1da-0bafffd6671e` → `05b11677-f127-4519-b1da-0bafffd6671e`。
> 验证状态：旧工程与新工程均全流程跑通，5 天闭环 13 列结果完全一致（末态水温 27.82 ℃）。

### 旧工程（`core/`、`main.py`、`config/`）改动清单

| 文件 | 位置 | 改动 |
|---|---|---|
| `core/co_simulator.py` | 文件头注释 | 输入变量清单 `h_conv_in` → `UA_in`，并注明原变量名 |
| `core/co_simulator.py` | 常量定义 | `FMU_IN_HCONV = "h_conv_in"` → `FMU_IN_UA = "UA_in"` |
| `core/co_simulator.py` | `_validate_variables()` | 必填变量清单同步改为 `FMU_IN_UA` |
| `core/co_simulator.py` | `CoSimulator.__init__` | 形参 `h_conv_in` → `ua_in`；属性 `self.h_conv_in` → `self.ua_in`；docstring 改为"整机换热系数 UA (W/K)" |
| `core/co_simulator.py` | 初始化写值 / 启动打印 / 循环注释 | `FMU_IN_UA: self.ua_in`；打印 `UA_in=... W/K` |
| `main.py` | `CoSimulator(...)` 调用 | `h_conv_in=_require(cfg, "models.fmu.h_conv_in")` → `ua_in=_require(cfg, "models.fmu.UA_in")` |
| `config/simulation_config.yaml` | `models.fmu` | 键 `h_conv_in: 200.0` → `UA_in: 200.0`，注释改为"整机换热系数 UA (W/K)" |

### 新工程（`pymil_blocks/`）改动清单

| 文件 | 改动 |
|---|---|
| `config/simulation_config.yaml` | `blocks.plant.inputs`：`h_conv_in: const:200.0` → `UA_in: const:200.0`（**引擎代码零改动**，FMU 变量名只在 YAML 出现一次） |

### 说明

- 参数值仍为 `200.0 W/K`，未做数值调整，因此仿真结果与改名前的 FMU 逐位一致。
- `dsfinal.txt` 为 Dymola 生成的最终状态文件，仍是改名前的版本（第 206、414 行仍为 `h_conv_in`），
  需要从 Dymola 重新导出后覆盖；它不参与仿真计算。

---

> 修改主题：修复 `core/co_simulator.py` 联合仿真引擎中已识别的 13 项问题，并同步修正 `config/simulation_config.yaml` 中的变量名与注释。
> 验证状态：已通过实测（重复运行一致性、控制周期对齐、越界步、变量校验报错、YAML 全流程）。

---

## 一、`core/co_simulator.py`

| # | 原问题 | 修改内容 |
|---|---|---|
| 1 | 变量名硬编码，写错只在循环里抛 `KeyError` | 文件顶部新增 `HP_IN_TAMB` / `HP_IN_TWAT`（`"T_wat_C"`）/ `HP_IN_RH` / `HP_IN_FREQ` / `HP_OUT_QHP` / `TANK_IN_QHP` / `TANK_IN_TAMB` / `TANK_IN_HCONV` / `TANK_OUT_TWAT` 常量；新增 `_validate_variables()`，在 `initialize()` **之前**校验，报错直接列出"实际可用变量清单"。已确认热泵 FMU 水温变量就是 `T_wat_C`（不是 `Twat_C`） |
| 2 | `control_period` 不整除 `step_size` 时实际周期抖动 | 新增 `_align_control_period()`：自动对齐为 `n × step_size` 并打印提示；新增 `control_step_interval`，控制触发由"时间比较 + `-1e9` 技巧"改为**按步数取模**（`step_count % control_step_interval == 0`），保证严格零阶保持（ZOH） |
| 3 | `while current_time <= stop_time` 会多跑一步并越过 `stopTime` | 改为 `while current_time < stop_time - 1e-9`；每步用 `dt = min(step_size, stop_time - current_time)`，最后一步自动收缩，**恰好停在 `stop_time`** |
| 4 | 记录的时间戳与数值错位（步末的数值标成步首时刻） | 改为"先步进 → `current_time += dt` → 再记录"；并在循环前补一条 `t = start_time` 的初始记录，曲线有起点且时间-数值严格对齐 |
| 5 | `initial_water_temp` 语义不清 | 保留原处理逻辑，仅补注释明确"只作为热泵进水与记录初值，不改泳池 FMU 内部状态"，为后续改由 FMU 输出参数定义预留位置 |
| 6 | 控制器状态不重置，同一实例二次运行会带旧积分 | `run()` 中 `initialize()` 后调用 `self.controller.reset()` |
| 7 | `Tamb_wb_C` 被当作 RH 使用 | 删除该冒充逻辑：有 `RH` 就写 `RH`；只有湿球时**仅在气象源真的提供湿球值时才写入**，并打印提示（湿球 ℃ 与相对湿度 % 不可互换） |
| 8 | 冗余导入 | 删除 `os`、`numpy`、`WeatherProvider` / `ConstantWeatherProvider` 及未使用的 `Dict` 项，改为 `Any, Dict, List, Optional` |
| 9 | 循环内重复 `getattr(controller, "target_temp")` | 提到循环外只取一次 `target_temp` |
| 10 | 恒定输入 `h_conv_in` 每步重复写入 | 改为初始化后**写入一次**（`continuous` input，恒定值无需每步设置） |
| 11 | 魔术数字 / 重复代码 | 抽出 `_make_record()` 统一构造记录字典，避免初始记录与循环记录字段不一致 |
| 12 | `__init__` 缺少参数合法性检查 | 新增 `step_size > 0`、`stop_time > start_time` 校验 |
| 13 | **实测发现的隐藏崩溃**：emoji `⚠️` 在 Windows GBK 控制台抛 `UnicodeEncodeError` | 全部替换为 `[警告]` 前缀（纯 ASCII 方括号标记，GBK 可编码） |

---

## 二、`config/simulation_config.yaml`

| # | 修改内容 |
|---|---|
| 1 | `T_wat_C: "Twat_C"` → `T_wat_C: "T_wat_C"`（与 FMU 实际变量名一致） |
| 2 | 在 `models:` 前补充说明：变量映射仅供文档参考，实际读写由 `co_simulator.py` 顶部常量决定，并在仿真启动时自动校验 |
| 3 | `control_period` 注释补充"必须是 `step_size` 的整数倍，否则启动时自动对齐并提示" |
| 4 | `h_conv_in` 注释补充"数值参数，仅初始化时写入一次" |
| 5 | `log_interval` 注释补充"当前版本未生效，打印间隔由总步数自动计算" |

---

## 三、验证结果

| 验证项 | 结果 |
|---|---|
| 120s / 步长 1 / 周期 2 | 121 行，`time_s` 由 0 → 120，末端不越界 ✅ |
| 同一 `CoSimulator` 连续两次 `run()` | 两个 `DataFrame` **完全相等**（控制器已复位）✅ |
| `control_period = 1.5`、步长 1 | 自动对齐为 2.0s，`control_step_interval = 2`，无编码崩溃 ✅ |
| `stop_time = 10.5`、步长 1 | 最后一步自动收缩为 0.5s，末时刻精确 10.5 ✅ |
| 故意传入错误 FMU | 抛出清晰报错：`热泵 FMU 缺少变量: T_wat_C, freq_Hz, Q_HP` + `实际可用变量: [...]` ✅ |
| YAML 全流程（读配置 → 建对象 → 跑仿真） | 61 行、11 列输出正常 ✅ |

---

## 四、遗留提醒（第 1、3 条已在第五、六节解决，此处保留原始记录）

1. ~~**`initial_water_temp` 仍不改变泳池初温**~~：已解决。新 FMU 提供 `Twat_init_C` 输入，现由 `CoSimulator` 在 `enterInitializationMode()` 之前写入，初温可正常设定（见第五节）。
2. **打印禁用 emoji**：Windows 中文控制台为 GBK，`print("⚠️...")` 会抛 `UnicodeEncodeError` 中断仿真，本仓库统一使用 `[警告]` 前缀。
3. ~~**仍不生效的配置项**：`simulation.log_interval` 与 `models.*.inputs/outputs`~~：均已删除（见第六节）。

---

## 五、2026-11-10：FMU 替换为 `FMU_HP_Tank_RLF.fmu`

> 修改主题：用单个 `FMU_HP_Tank_RLF.fmu` 替代原 `FMU_HP_fit_byAI.fmu` + `FMU_Tank_Qhp.fmu`，并同步更新联合仿真引擎、配置、入口与可视化。
> 验证状态：已通过 600s 烟测与 5 天完整流程实测。

| 文件 | 修改内容 |
|---|---|
| `core/co_simulator.py` | 常量改为 `FMU_IN_*` / `FMU_OUT_*`；`CoSimulator` 改为单 `fmu_path`；新增 `initial_water_temp`（写入 `Twat_init_C`）；单 FMU 单步推进；新增 `Power_HP_W` / `Power_HP_kW` / `COP` 记录；移除 `Tamb_pool_C` 记录 |
| `core/fmu_adapter.py` | `initialize()` 新增 `initial_values` 参数，在 `enterInitializationMode()` 前写入初值；抽出 `_write_real()` 供 `set_real()` 复用 |
| `config/simulation_config.yaml` | `hp_fmu` + `tank_fmu` 合并为 `fmu`；`h_conv_in` 400.0 → 20.0；新增 `Twat_init_C: 25.0`；`Tamb_pool_C` 标记 legacy |
| `main.py` | 读取 `models.fmu.path`、`h_conv_in`、`Twat_init_C`；`CoSimulator` 改传 `fmu_path`；删除全部命令行参数，仅保留 YAML 单一配置路径 |
| `run_demo.py` | 改为单 FMU 调用 |
| `visualization/visualizer.py` | 新增压缩机功率/COP 子图；新增平均/峰值功率、运行平均 COP、整体 Q/P 指标 |
| `README.md` | 同步单 FMU 架构、接口表、目录结构、输出字段与初始水温配置方式 |
| `core/__init__.py` | 模块说明“双FMU” → “单FMU” |

关键实现说明：

1. `Twat_init_C` 为初始水温输入，与目标温度一样在 YAML 中定义（`models.fmu.Twat_init_C`）。`main.py` 不再提供 `--initial_water_temp` 等命令行参数；直接调用 Python API 时仍可传 `CoSimulator(..., initial_water_temp=...)`，传 `None` 则沿用 FMU 的 start 值（当前 25℃）。
2. `h_conv_in` 为恒定输入，初始化完成后写入一次。
3. 新 FMU 的 `Tamb_db_C` 同时影响热泵与泳池散热，原 `Tamb_pool_C` 不再单独输入，已从结果记录中移除。
4. **实测注意**：`Twat_init_C` 若在 `enterInitializationMode()` 之后写入不会生效（写 30 仍输出 25）；必须在 `setupExperiment()` 之后、`enterInitializationMode()` 之前写入。实现已放在该位置。
5. XML 中 `Tamb_db_C`、`Twat_init_C` 标注单位 `K`，模型实际按 ℃ 解释；`h_conv_in` 描述为 `W/m2K`、单位为 `W/K`，取值需与模型标定一致。

验证结果：

| 验证项 | 结果 |
|---|---|
| 600s / 步长 10 / 控制周期 10 | 61 行，列含 `Twat_C`、`Q_HP_W`、`Power_HP_W`、`COP`，无 `Tamb_pool_C` ✅ |
| 5 天 / 步长 5 / 控制周期 10 | 86401 行，终态 28.28℃，运行平均 COP 6.90，整体 Q/P 6.60，耗时约 12.8s ✅ |
| 绘图 | 5 子图（水温、频率、制热量、功率/COP、误差）正常生成 ✅ |
| 初温设置 | `initial_water_temp` 分别取 None / 10 / 28 / 35，`Twat_C[0]` 依次为 25 / 10 / 28 / 35 ✅ |
| 配置与命令行 | YAML `Twat_init_C` 在 `main.py` 全流程生效；`main.py` 已无任何命令行参数 ✅ |

---

## 六、2026-11-10：清理冗余代码，参数只保留 YAML 单一来源

> 修改主题：删除死代码与重复定义，使每个仿真参数只在 `config/simulation_config.yaml` 中定义一次。
> 验证状态：pyflakes 无告警，`main.py` 5 天全流程实测通过。

### 1. 死代码

| 文件 | 问题 | 修改内容 |
|---|---|---|
| `main.py` | `import re`、`import pandas as pd` 从未使用（pyflakes 确认） | 删除 |
| `visualization/visualizer.py` | `import matplotlib`（只用 `matplotlib.pyplot`）、`import numpy as np` 从未使用 | 删除 |
| `run_demo.py` | 与 `main.py` 重复的第二个入口，且整套参数硬编码后又与 YAML 冲突（`freq_init=50` vs 55、初温 25 vs 15） | **整文件删除**，README 同步移除 |

### 2. 参数重复定义（同一参数存在 3 处，且互相不一致）

| 参数 | YAML | 旧 `main.py` 字面量 | 类构造函数默认值 |
|---|---|---|---|
| `stop_time` | 432000.0 | 7200.0 | 7200.0 |
| `step_size` | 5.0 | 1.0 | 1.0 |
| `freq_init` | 55.0 | 50.0 | 50.0 |
| `h_conv_in` | 200.0 | 20.0 | 20.0 |
| `Twat_init_C` | 15.0 | 25.0 | — |

修改内容：

- `main.py` 新增 `_require(cfg, "a.b.c")`，按路径读取**必填**配置项；缺失时抛
  `配置项缺失: models.fmu.h_conv_in（请检查 config/simulation_config.yaml）`。
- 删除 `main.py` 中全部 24 处 `.get(key, 字面量)` 兜底值，YAML 成为唯一参数来源。
- 类构造函数默认值（`HeatPumpPoolController` / `CoSimulator`）保留，仅作为 Python API 的默认参数；
  `main.py` 始终显式传入 YAML 值，不再与之构成第二套配置。

### 3. 死配置项

| 配置项 | 问题 | 修改内容 |
|---|---|---|
| `simulation.log_interval` | 代码从不读取（注释亦写明"未生效"） | 删除 |
| `models.fmu.inputs.{Tamb_db_C, RH_pct, freq_Hz}` | 代码从不读取，且与 `co_simulator.py` 的 `FMU_IN_*` 常量重复 | 删除 |
| `models.fmu.outputs.*` | 代码从不读取，且与 `FMU_OUT_*` 常量重复 | 删除 |
| `models.fmu.inputs.{h_conv_in, Twat_init_C}` | 嵌套层级仅为容纳上面那些无用映射 | 提升为 `models.fmu.h_conv_in` / `models.fmu.Twat_init_C` |

### 4. 验证结果

| 验证项 | 结果 |
|---|---|
| `pyflakes` 全仓库 | 无告警 ✅ |
| `python main.py`（YAML：5 天、步长 5、初始水温 15℃、h_conv 200） | 86401 步，初温 15.00℃，终态误差 0.180℃，运行平均 COP 6.32 ✅ |
| `_require` 缺失配置项 | 抛出 `配置项缺失: models.fmu.h_conv_in（请检查 config/simulation_config.yaml）` ✅ |

---

## 七、2026-11-10：清除 `co_simulator.py` 内残留的数值默认值

> 修改主题：`CoSimulator` 与引擎内部的数值兜底一律删除，数值只来自 YAML / 控制器实例。
> 验证状态：pyflakes 无告警，5 天全流程实测结果与前次完全一致。

| 位置 | 原默认值 | 处理 |
|---|---|---|
| `CoSimulator.__init__` 签名 | `start_time=0.0`、`stop_time=7200.0`、`step_size=1.0`、`control_period=1.0`、`h_conv_in=20.0` | 改为**必填**（与 YAML 的 `0/432000/5/10/200` 全部不一致，且 `main.py` 总是显式传入，属于永不生效的第二套参数） |
| `initial_water_temp` | `None` | 保留（语义为"沿用 FMU start 值"，不是重复数值） |
| `getattr(controller, "target_temp", 28.0)` | `28.0` | 改为 `_read_controller_attr("target_temp")`，缺失时报清晰错误 |
| `getattr(controller, "freq_init", 50.0)` | `50.0`（与 YAML 的 55.0 冲突） | 改为读取控制器状态 `current_freq`（`reset()` 后即为配置的初始频率），彻底消除第二个频率来源 |
| `weather.get("RH", 70.0)`（2 处） | `70.0` | 改为 `weather["RH"]`（两个内置 provider 必定返回该键） |

`BaseController` 的类文档补充说明引擎依赖 `target_temp` 与 `current_freq` 两个属性；
README 的自定义控制器示例同步加入 `current_freq`。

新增错误提示：

| 场景 | 输出 |
|---|---|
| 缺少必填参数 | `CoSimulator.__init__() missing 5 required positional arguments` |
| 自定义控制器缺属性 | `控制器 Bad 缺少属性 'target_temp'；自定义控制器需提供 target_temp 与 current_freq（reset() 后的当前频率）` |