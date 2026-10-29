# 修改记录（revise_records）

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

## 四、遗留提醒

1. **`initial_water_temp` 仍不改变泳池初温**：实测 `Twat_C` 为 `output` 且 `start=None`，初始化读出的初值约 **10℃**。后续如要把初始水温做成 FMU 输入/参数，需在 FMU 侧定义初值变量（或在 `initialize` 前用 `set_real` 设参数），本模块已留好注释位置。
2. **打印禁用 emoji**：Windows 中文控制台为 GBK，`print("⚠️...")` 会抛 `UnicodeEncodeError` 中断仿真，本仓库统一使用 `[警告]` 前缀。
3. **仍不生效的配置项**：`simulation.log_interval` 与 `models.*.inputs/outputs` 的变量名映射（后者现仅作文档说明）。