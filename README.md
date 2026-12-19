# pyMILtool Block 版：可插拔算法的 MIL 联合仿真框架

在原有"单 FMU + 单控制器"引擎的基础上重写的**统一 Block 架构**版本。

核心变化：物理模型、控制算法、乃至将来接入的任何算法，都实现同一套 Block 协议，
由 YAML 描述"有哪些节点、谁连谁、按什么顺序算、结果出哪些列"。
因此**换算法、换模型、加算法对比都只改配置，不改引擎代码**。

---

## 1. 架构

```mermaid
flowchart LR
    Weather["weather 信号源<br/>CSV 时序 / 常数工况"]

    subgraph Graph["仿真图 (YAML 描述)"]
        direction LR
        Algo["algo<br/>type: python<br/>任意 Python 算法类"]
        Plant["plant<br/>type: fmu<br/>FMI 2.0 Co-Simulation"]
    end

    Weather -->|"weather.Tamb_db_C / weather.RH"| Algo
    Algo -->|"algo.freq_Hz"| Plant
    Plant -->|"plant.Twat_C (上一周期值)"| Algo
    Plant --> Columns["columns<br/>结果列 (信号 + 算式)"]
    Algo --> Columns
    Columns --> Out["CSV / 曲线 / 指标"]
```

调度器只认 Block 协议（`initialize / set_inputs / do_step / get_outputs`），
不关心节点背后是 Python 类还是 FMU。所以"把算法换成 FMU"只是
`type: python` → `type: fmu`，调度层零改动。

---

## 2. 目录结构

```
pymil_blocks/
├── main.py                       # 入口：读 YAML -> 建图 -> 仿真 -> 输出
├── config/
│   ├── simulation_config.yaml    # PID 基线配置
│   └── simulation_config_aipump.yaml  # AIpump AI 算法 MIL 配置
├── core/
│   ├── config.py                 # YAML 加载、必填校验、相对路径解析
│   ├── expr.py                   # 安全算式求值（列定义、YAML 算式）
│   ├── signals.py                # 信号文法 time / const / weather / block.port
│   ├── scheduler.py              # 建图 -> 校验 -> 调度 -> 结果表
│   ├── fmu_adapter.py            # FMI 2.0 CS 底层封装（fmpy）
│   ├── weather_provider.py       # CSV 插值 / 常数工况源
│   └── blocks/
│       ├── base.py               # Block 协议
│       ├── fmu_block.py          # FMU 节点
│       └── python_block.py       # Python 算法节点（签名自适应）
├── AIpump/                       # 热泵泳池 AI 算法原始实现
│   ├── control.py                # 预热 / k_loss 标定 / 反向 DP / 下发编排
│   ├── pump.py                   # 制热/耗电四维表
│   ├── pool.py                   # 水池散热模型（五路天气 + 室内/室外）
│   ├── pool_installation.py      # 室内/室外安装方式自动辨识
│   ├── link.py                   # 原 TCP 寄存器协议层（MIL 不使用）
│   └── sim.py                    # 原仿真器进程接口（MIL 不使用）
├── algorithms/
│   ├── base.py                   # BaseController（可选）
│   ├── heatpump_pid.py           # 变频恒温 PID 算法模板
│   ├── example_ratio.py          # 同事风格算法示例（字典签名 + 返回 dict）
│   ├── pool_plant.py             # 泳池集总热容 plant（与 pool 同构，T7 闭环用）
│   └── aipump_controller.py      # AIpump -> PythonBlock 适配器
├── visualization/visualizer.py   # 曲线与指标
├── tests/smoke_test.py           # 框架自检（19 项，含 AIpump MIL 冒烟）
├── data/
│   ├── weather_sample.csv        # PID 基线工况
│   ├── weather_aipump.csv        # AIpump MIL 工况（5 天，20~23℃）
│   ├── weather_sunny.csv         # T7 户外晴天（含 wind/rain/solar）
│   ├── weather_rain.csv          # T7 户外连雨
│   ├── weather_indoor.csv        # T7 室内机房（无日照、静风）
│   ├── weather_indoor_sunroom.csv# T7 室内阳光房（透射日照 30%）
│   └── price_sample.csv          # 24 h 分时电价曲线
└── results/                      # 输出目录
```

物理模型 FMU 直接引用工程根目录下的二进制（不复制）。两代：

| FMU | 输入端口 | 用途 |
| :--- | :--- | :--- |
| `FMU_HP_Tank_RLF_weather.fmu` | `Tamb_db_C / RH_pct / freq_Hz / Twat_init_C / wind_ms / rain_mm_h / solar_W_m2` | **默认**（`config/simulation_config_aipump.yaml`），带天气端口 |
| `FMU_HP_Tank_RLF.fmu` | `Tamb_db_C / RH_pct / freq_Hz / UA_in / Twat_init_C` | 旧版，无风/雨/辐照端口，仅用于复现 v1 报告 |

`tests/run_aipump_sweep.py` 用用例字段 `plant_fmu: weather|legacy` 选择（默认 weather；
`m1_ua*`、`s12_regression` 用 legacy）。配置里的相对路径一律相对**工程根目录**解析，与启动目录无关。

---

## 3. 快速开始

```bash
cd pymil_blocks
pip install -r requirements.txt
python main.py                # 5 天闭环仿真，输出 results/*.csv 与 *.png
python main.py --config config/simulation_config_aipump.yaml
                              # AIpump AI 算法 + 同一 FMU 的 5 天 MIL
python tests/smoke_test.py    # 框架自检
```

> 注：Dymola 生成的 FMU 每次运行会在**当前目录**写入 `dsfinal.txt`（模型的最终状态文件），
> 属于运行副产物，已加入 `.gitignore`；工程根目录那份才是参考资料。

---

## 4. 配置说明

顶层只有五块：`simulation` / `weather` / `blocks` / `execution_order` / `columns`（+`output`）。

### 4.1 Block 节点

| 字段 | 适用 | 说明 |
| :--- | :--- | :--- |
| `type` | 全部 | `fmu` 或 `python` |
| `sample_time` | 全部 | 采样周期，必须是 `simulation.step_size` 的整数倍，否则自动对齐并打印 `[警告]` |
| `inputs` | 全部 | 端口名 -> 信号（见 4.3） |
| `outputs` | 全部 | `[端口]` 或 `{端口: 后端名字}`；端口名可被其它节点和结果列引用 |
| `path` / `init` | fmu | `.fmu` 文件；`init` 在 `enterInitializationMode()` **之前**写入（初值/参数） |
| `instance_name` | fmu | FMU 实例名，默认取节点名 |
| `module` / `class` / `params` | python | 算法类位置与构造参数（按 `__init__` 形参校验） |
| `state` | python | 只读状态映射 `{别名: 属性名}`，供结果列引用 |
| `initial_outputs` | python | 首次计算前的输出初值：数值或 `"state:<属性名>"` |

### 4.2 因果顺序

`execution_order` 必须列出所有节点且不重复。同一节拍内按此顺序推进；
**引用排在自己后面的节点，等于使用该节点的上一周期值（零阶保持）**，
启动时会打印 `[信息] ... 为后置引用`。这是控制闭环的天然因果，不做代数环求解。

### 4.3 信号文法

| 写法 | 含义 |
| :--- | :--- |
| `time` | 当前仿真时间 |
| `const:200.0` | 常量（引擎只在数值变化时写入 FMU） |
| `weather.RH` | 工况源的键 |
| `plant.Twat_C` | 其它节点的输出端口或 `state` 别名 |
| `{src: weather.RH, scale: 1.0, offset: 0.0}` | 带单位换算：`value * scale + offset`（RH 0~100 与 0~1、℃ 与 K 在此统一） |

### 4.4 结果列 `columns`

按声明顺序输出。值可以是信号，也可以是算式：
可引用前面已算出的列和 `time`，可用 `safe_div(a, b)`（除零返回 0.0）、`min/max/abs/round`。

```yaml
columns:
  time_s: time
  Twat_C: plant.Twat_C
  target_temp_C: algo.target_temp
  temp_error_C: "target_temp_C-Twat_C"
  COP: "safe_div(Q_HP_W, Power_HP_W)"
```

因此可视化只依赖列名，算法额外输出可加 `algo_xxx` 列而不影响原有图。

---

## 5. 接入同事的算法（最常见场景）

只做两步：把 `.py` 放到 `algorithms/`，在 YAML 里把 `blocks.algo` 指过去。

### 5.1 支持的四种 `step()` 写法

```python
def step(self, t, Tamb_db, RH, Twat_in) -> float   # 关键字形参（本项目 PID 用的是这种）
def step(self, t, **inputs) -> dict                # 推荐：输入名与 YAML 端口名一致
def step(self, t, inputs) -> dict                  # 形参名为 inputs/signals/u 等
def step(self, inputs) -> dict                     # 不关心时间
```

返回值可以是 `dict`（键名通过 `outputs` 映射）或单个数值（只有一个输出端口时）。
形参与 YAML 声明不一致时会在**初始化阶段**直接报错，并列出实际形参名。

### 5.2 示例：字典风格、无 `target_temp`、返回 dict

`algorithms/example_ratio.py` 就是这种写法，配置只需：

```yaml
  algo:
    type: python
    module: algorithms.example_ratio
    class: RatioController
    sample_time: 10.0
    params: {setpoint: 28.0, gain: 12.0, freq_bias: 40.0, freq_min: 20.0, freq_max: 90.0}
    inputs: {Twat: plant.Twat_C, Tamb: weather.Tamb_db_C}
    outputs: {freq_Hz: freq}                    # 端口名: 返回字典的键
    state: {setpoint: setpoint}                 # 结果列可写 algo.setpoint
    initial_outputs: {freq_Hz: "state:current_freq"}
```

### 5.3 三个容易踩的坑（框架已处理/已提示）

1. **首步前的输出**：`plant` 在首步就要 `algo.freq_Hz`，而算法还没算过。
   用 `initial_outputs` 指定初值（如 `state:current_freq`，即 `reset()` 后的初始频率）。
   忘了写会得到明确报错，而不是拿到 0 频率。
2. **`params` 拼写**：会按算法 `__init__` 的形参名校验，多写/漏写必填项都会在启动时报错。
3. **状态别名**：引擎不再强制算法叫 `target_temp` / `current_freq`，
   用 `state` 映射即可，结果列写 `algo.<别名>`。

### 5.4 想直接用 FMU 承载算法？

```yaml
  algo:
    type: fmu
    path: "../ControlAlgo.fmu"
    sample_time: 10.0
    inputs: {Twat_in: plant.Twat_C, Tamb_db_C: weather.Tamb_db_C}
    outputs: [freq_Hz]
```

端口存在性、可写性（input/output 因果）在初始化前校验，
报错会直接列出 FMU 的实际变量清单。

### 5.5 多算法对比

同一张图里放两个算法 + 两个被控对象，各自闭环，结果列分别取 `algo_a.freq_Hz`、`algo_b.freq_Hz` 即可。调度器天然支持，无需改代码。

### 5.6 AIpump 热泵泳池 AI 算法（MIL 示例）

`AIpump/` 是热泵泳池的 AI 控制算法原始实现：输入环境温度、进水温度、气象
预报与分时电价，经「满频预热 → 散热系数 `k_loss` 在线标定 → 反向 DP 规划」
输出压缩机频率。它原本通过 TCP 寄存器与独立 simulator 交互；本工程用
`algorithms/aipump_controller.py` 把它接到统一 Block 协议上，**不需要启动
AIpump 自带的 simulator 进程**：

| AIpump 原始量 | MIL 中的来源 |
| :--- | :--- |
| 1200 进水温度 / 1206 环境温度 | `inputs.Twat_in: plant.Twat_C` / `inputs.Tamb_db: weather.Tamb_db_C` |
| 1348~1467 气象预报（5 组 × 24 点 × 2 h） | `params.weather_csv`（CSV 插值，缺列用默认值） |
| 1300~1347 电价 48 点 × 1 h | `params.price_csv`（`hour,price` 日曲线或绝对时序） |
| 1003 目标 / 1049 面积 / 1038 深度 / 1050 预算 | `params.target_temp / area_m2 / depth_m / ramp_h` |
| 5000 频率命令 | `outputs.freq_Hz -> plant.freq_Hz` |

> `area_m2=20`、`depth_m=1.5` 对应本 FMU 约 30 m³ 的水体热容；换用其它
> 物理模型时，应按实际池体几何修改这两个参数，`k_loss` 标定才有意义。

适配器复用的是 `AIpump/pump.py`（制热/耗电表）、`AIpump/pool.py`（散热模型）
和 `AIpump/control.py` 的 DP/标定函数；`link.py` 的 TCP 通信与 `sim.py` 的
仿真器进程接口不参与 MIL（仅作为模块依赖被加载，不会建立连接或启动进程）。

```yaml
algo:
  type: python
  module: algorithms.aipump_controller
  class: AIPumpController
  sample_time: 3600.0          # AIpump 控制步长固定 1 h
  params:
    target_temp: 28.0
    ramp_h: 120.0              # 1050 到温预算
    area_m2: 20.0
    depth_m: 1.5
    freq_min: 27.0             # AIpump 制热表频率轴下限
    freq_max: 90.0
    warmup_min: 60.0
    weather_csv: data/weather_aipump.csv
    price_csv: data/price_sample.csv
    calibrate: true
```

MIL 相关的开关（`blocks.algo.params`）：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `strict` | `false` | `false` 时标定/规划失败只告警并继续（MIL 需要跑完）；`true` 复现 AIpump 的 fail-fast |
| `reached_latch` | `false` | `true` 复现"到温即退出"；`false` 按回差重新进入规划 |
| `reached_deadband` | `0.2` | 到温后重新加热的回差 (℃) |
| `smooth_alpha` | `null` | 频率平滑系数；`null` = 用 AIpump 默认 0.6 |
| `forecast_csv` | `""` | 规划用预报源；空 = 与 `weather_csv` 同源（完美预报） |
| `noise_twat_c` / `noise_tamb_c` / `noise_rh_pct` | `0` | 传感器白噪声标准差（只作用于算法输入，不写回 FMU） |
| `quantize_twat_c` / `quantize_tamb_c` / `quantize_rh_pct` | `0` | 传感器量化步长 |
| `seed` | `0` | 噪声种子，固定即可逐位复现 |
| `domain_check` | `off` | `off` 静默钳位（原程序行为）/ `warn` 每类工况只告警一次 / `error` 直接抛错 |

`domain_check` 的量程取自 AIpump 的制热表轴（环温 20~40 ℃、RH 0.5~0.9、
水温 15~35 ℃）。这几项默认关闭，因此默认行为与接入时完全一致。

#### 5.6.1 散热模型：五路天气与室内/室外

`AIpump/pool.py` 的散热不再是"一个系数的 UA 模型"，而是按物理通道拆开：

```
net_loss_W = k_loss * loss_pos + gain_neg - solar
loss_pos   = 对流 conv + 蒸发 evap + 长波 rad + 降雨 rain + 土壤 soil   (只取正值部分)
gain_neg   = 同一组通道里使水体得热的负值部分（水温低于环境时）
solar      = alpha * (1 - 遮挡) * GHI * area_m2
```

| 通道 | 依赖的天气项 | 说明 |
| :--- | :--- | :--- |
| 对流 `conv` | 气温、风速 | `h = 5.7 + 3.8·v`（室外），室内取 `LOSS_WIND_INDOOR_MS = 0.1` |
| 蒸发 `evap` | 气温、湿度、风速 | `h_mass ∝ h_conv`，用 Stull 湿球温度算水面饱和比湿 |
| 长波 `rad` | 气温、云量 | `εσ(T_w⁴ - T_surf⁴)`，`T_surf = T_air + t_wall_offset_k` |
| 降雨 `rain` | 降水强度 | 雨滴从湿球温度升到水温的显热 |
| 土壤 `soil` | （常数） | `T_soil_c = 20 ℃` 与池壁的导热 |
| 日照 `solar` | 太阳辐照度 | 吸收率 `solar_absorptivity = 0.90` |

室内/室外差异全部由 `pool_installation.py` **自动辨识**（协议不提供这一位）：
用最近的观测窗口分别以"室内假设"和"室外假设"做能量平衡回归，比较 RMSE 与
拟合可行性，得到 `installation ∈ {0=室外, 1=室内, None=未定}` 与置信度。
室外假设用了 1206 环温；室内假设用 `1206 + room_offset_c`（默认 +5 K）作为
室内空气温度，湿度取 `indoor_rh = 0.6`、风速取静风、降水为 0、日照乘
`indoor_solar_fraction`（默认 0.3，阳光房）。辨识结果需连续
`INSTALL_SWITCH_CONFIRM = 2` 次一致才切换，切换后锁存
`installation_latch_h`（默认 72 h），期间不再翻转。

判据是**两条都要过**，否则返回"未定"、保持先验：

1. `RMSE_best / RMSE_other ≤ 0.80`；
2. 胜者自己不需要超过 `20% × 平均制热功率` 的常数截距（那是热泵表偏差，属被控对象，
   不是散热模型的自由度）；靠大截距把残差压下去不算"更解释数据"。

水温 `< MIN_WATER_C = 20 ℃` 的区间不参与辨识（M2 未在该段标定）。
回归式与两个候选的自由度完全相同，`(k, b)` 一律自由解 —— 不要再用"截距越界就只解 k"
的办法做选择，那是悬崖，会让"谁先越界"取代模型比较（`s6` 回摆的根因，
见 `AIpump_s6_ident_fix.md`）。

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `installation` | `"auto"` | `auto` / `outdoor` / `indoor`；给出确定值时跳过辨识 |
| `room_offset_c` | `5.0` | 室内空气温度 = 1206 + 该偏移 (K) |
| `indoor_rh` | `0.60` | 室内相对湿度（分数，0~1） |
| `wind_shelter` | `1.0` | CSV 风速乘到水面风速的系数（背风/有围挡可给 0.3~0.6） |
| `indoor_solar_fraction` | `0.0` | 室内透射日照占比（0 = 无窗机房，0.3 ≈ 阳光房） |
| `t_wall_offset_k` | `0.0` | 长波辐射用的围护结构温度偏移 (K) |
| `solar_absorptivity` | `0.90` | 水面短波吸收率 |
| `cloud_frac` | `0.3` | 云量（晴空长波修正用） |
| `t_soil_c` | `20.0` | 土壤/池壁温度 (℃) |
| `covered` | `0` | 保温盖：`1` = 太阳遮挡 0.95、蒸发 0.05、UA 0.30、降雨 0 |
| `installation_min_confidence` | `0.20` | 低于该置信度不切换 |
| `installation_latch_h` | `72.0` | 切换后锁存时长 (h) |
| `installation_protect_h` | `24.0` | 辨识保护期 (h)：期内不做不可行停机判定 |
| `calibration_mode` | `"window_ls"` | `window_ls`（12 h 窗口最小二乘）/ `legacy`（1 h + 0.7/0.3 平滑，对齐历史结果） |
| `calibration_window_h` | `12.0` | 标定窗口长度 (h) |
| `calibration_policy` | `"keep_last"` | 标定失败时：`keep_last` 保留旧值 / `default` 回落初值 / `strict` 抛错 |
| `calibration_min_dt_c` | `0.05` | 参与回归的最小 |ΔT| (℃) |
| `q_bias_max_frac` | `0.20` | 功率偏置 `b` 的上限（相对平均制热功率），越界判为模型不适配 |
| `feasibility_margin_c` | `0.3` | 可行性判据的保守余量 (K) |
| `infeasible_confirm_steps` | `2` | 连续判"不可行"多少步才停机 |
| `capacity_check` | `"warn"` | 等效容积自检：`off` / `warn` / `error` |

#### 5.6.2 `k_loss` 窗口最小二乘标定

原实现用"1 h 窗口 + 0.1 ℃ 温升门限 + 0.7/0.3 平滑"反解单点 `k`，在低频/大
热容/小温差下几乎失效（见测试报告 F-4）。现在改为：

```
对最近 CALIBRATION_WINDOW_H = 12 h 内每个采样区间 i：
  y_i = H_i + S_i - G_i - cap·ΔT_i          # 净"应散热"能量 (Wh)
  L_i = loss_pos_i                          # 名义散热能量 (Wh)
  y_i = k·L_i - b·(Δt_i/1000)               # b 为功率偏置 (W)
最小二乘求 (k, b)，剔除 |ΔT| < 0.05 ℃ 与净得热区间
```

返回 `(k, ok, reason)`：区间数 < `CALIBRATION_MIN_INTERVALS`（6）、名义散热总量 <
`CALIBRATION_MIN_LOSS_KWH`（1 kWh）、激励不足（`std/mean < 0.03`）、窗口整体是"净得热"
（模型通道多为得热，`k` 没有物理意义）、`b` 超过平均制热功率的 `q_bias_max_frac`
（默认 20%）、或相对标准误 `k_se/k > CALIBRATION_MAX_REL_SE`（0.30）时 `ok=false`，
**保留旧值并上报原因**，不再把结构误差塞进 `k`。`k` 单步变化限制在
`CALIBRATION_MAX_STEP_FRAC`（20%）以内。

三个必要前提（都在实测中踩过，代码里已有对应防护）：

| 防护 | 原因 |
| :--- | :--- |
| **不做单窗口"退化点估计"** | 1~2 个区间的点估计不是辨识：`n2` 在到温保持阶段曾被它把 `k` 从 1.0 推到 2.53（10 h），比不标定更危险 |
| **截距 `b` 只在激励足够时才拟合** | 1 h 定步长下 `Δt` 列近似常数，与 `L` 高度共线；`std(L)/mean(L) < 0.30` 时 `(k,b)` 分不开，`se` 放大约 1000 倍 |
| **净得热窗口拒绝标定** | 水温低于环境时 `loss_pos` 趋近 0，`k` 要覆盖"不随 ΔT 消失"的真实失热，会一路顶到上限 5.0 |
`calibration_mode` 可选 `window_ls`（默认，新口径）/ `legacy`（1 h + 0.7/0.3 平滑，
用于与历史结果逐位对齐）。

可行性判据同时改用 `k_hi = k + 2·k_se + feasibility_margin_c` 的保守值，并新增
`estimate_capacity()`：用预热段实测温升反推等效容积，与配置的
`area_m2 × depth_m` 比值超出 `[0.5, 2.0]` 时告警（对应 F-8）。

适配器同时把这些量暴露为 `state`，可直接写进 `columns` 画图：
`k_loss_se`、`q_bias_w`、`k_loss_stale_h`、`installation`、`installation_confidence`、
`inst_switches`、`capacity_ratio`、`solar_w_m2`、`q_loss_pos_w`、`q_gain_neg_w`、`q_solar_w`。

#### 5.6.3 天气 CSV 数据契约

`weather_csv` / `forecast_csv` 的列：

| 列 | 必需 | 单位 | 缺省 |
| :--- | :--- | :--- | :--- |
| `time_s` | ✅ | s | — |
| `Tamb_db_C` | ✅ | ℃ | — |
| `RH_pct` 或 `RH` | ✅ | % | — |
| `wind_ms` | ❌ | m/s | `1.0` |
| `rain_mm_h` | ❌ | mm/h | `0.0` |
| `solar_w_m2` | ❌ | W/m² | `0.0` |
| `Tamb_pool_C` | ❌ | ℃ | 取 `Tamb_db_C` |

缺列不会报错，但对应的散热通道会退化为"无风/无雨/无日照"。`weather_provider`
会把 `wind_ms / rain_mm_h / solar_w_m2 / cloud_frac` 一并透传给算法；
`link.py` 的物理量程校验（环温 −20~50 ℃、RH 0.01~1.0）与制热表的"外推钳位"
已分离，因此域外天气数据不会再被静默钳进表格轴。

#### 5.6.4 Python plant（T7 闭环）

`algorithms/pool_plant.py` 提供与被控算法**同构**的集总热容 plant：
`step(t, freq, Tamb_db, RH, wind_ms, rain_mm_h, solar_w_m2)`，内部用
`pump.heat_q` 取制热量、`pool.loss_q_terms` 取散热分项，`k_plant` 为"真值"。
它用于验证"天气 → 散热 → 辨识 → 决策"整条链路的自洽性：
plant 侧物理与算法侧模型一致时，`k_loss` 应能回到 `k_plant`；两侧不一致
（例如 plant 是室内、算法以为是室外）时，辨识器应能识别出来。

```yaml
plant:
  type: python
  module: algorithms.pool_plant
  class: PoolPlant
  sample_time: 5.0
  params: {area_m2: 20.0, depth_m: 1.5, Twat_init_C: 24.0,
           k_plant: 0.57, installation: 0, room_offset_c: 5.0}
```

#### 5.6.5 与 `FMU_HP_Tank_RLF_weather.fmu` 的一致性（2026-12-01 实测）

weather FMU 与 `pool.py` **同结构、不同系数**。在 22 个稳态工况（`freq=0` 自由冷却；
水温 22~30 ℃、环温 16~26 ℃、RH 40~95%、风 0~8 m/s、GHI 0~800、雨 0~20 mm/h）上回归：

| 拟合方式 | 结果 | RMS 残差（平均失热 7.6 kW） |
| :--- | :--- | ---: |
| 模型原样 | — | 4173 W（54.7%） |
| 只缩放单系数 `k_loss` | `k = 1.423` | 2998 W（39.3%） |
| 只标定蒸发系数 | `× 4.90` | 776 W（10.2%） |
| 5 通道各自一个系数 | `conv+soil -0.54 / evap 8.48 / rad 2.29 / rain 0.77 / solar 0.89` | 125 W（1.6%） |

`conv` 与 `soil` 在 `Ta = 20 ℃` 附近完全共线（`soil = 238·(Tw-20)`、`conv = h·A·(Tw-Ta)`），
所以那个 -0.54 不能单独解释；有意义的是"这组基函数能张开 FMU 的曲线，残差 1.6%"。

**当前系数下不要用 weather FMU 的闭环数字评价算法**：`k_loss` 最好也只能把失配压到
39%，而可行性判据会把这个误差外推到目标温度（实测 24 ℃ 标定 `k≈2.1`，外推到 28 ℃
高估散热 42%，把可达工况判成不可行）。复算见 `AIpump_MIL_Test_Report_v2.md` §3/§5；
把 `LOSS_EVAP_C1/C2` 乘 4.9 后 n1 到温、`k=0.98`、标定有效率 70.6%。

FMU 侧的两个硬事实（用于对照）：热容 1.252e8 J/K（30 m³ 水，与旧 FMU 相同）；
`Q_loss ≈ 2430 W + 745 W/K·(Tw-20)`（`Ta=20 ℃`），即存在约 2.4 kW 与 ΔT 无关的失热，
而 `pool.py` 同区间是 `0.44 kW + 0.64 kW/K·ΔT`。

#### 5.6.6 M2 散热模型（水体 + 池壁双状态，可上控制板）

`pool.py`（0 维单状态）的硬伤是"池壁永远等于土壤温度"，于是 `Tw = Ta` 时仍有 2.7 kW
凭空失热、48 h 自由冷却终点偏差 +0.8~+3.3 K，单 `k_loss` 最多只能把残差压到 39%。
M2 把池壁拆成独立的慢状态（τ ≈ 40 h），蒸发改用 Lewis 关系绑定到对流系数，方程全部
是标量加减乘除。

| 文件 | 作用 |
| :--- | :--- |
| `AIpump/pool_model.py` | M2 参考实现（`loss_q_terms` 与 `pool.py` 同签名，多一个 `t_wall`） |
| `firmware/pool_loss.h` / `.c` | C99 实现，无 libm / 无 malloc / 无全局状态；`-DPOOL_USE_FLOAT` 切 float32 |
| `tools/fit_pool_params.py` | 从 weather FMU 反辨识 6 个组合量，输出 `tools/pool_params.json` |
| `tests/test_pool_loss_parity.py` | Python ↔ C 逐点对比（double 与 float32 两档） |

选择与开关：

```yaml
blocks:
  algo:
    params:
      loss_model: m2        # m2（默认）/ legacy（0 维，用于逐位复现历史结果）
      m2_params: {f_evap: 1.194}   # 可选：覆盖 pool_model.M2_DEFAULT_PARAMS 里的任意项
```

精度（对标 weather FMU，实测见 `AIpump_Speedup_and_HeatModel_Plan.md` §2.4.1）：

| 指标 | 0 维 `pool.py` | M2 |
| :--- | ---: | ---: |
| 96 h 自由冷却轨迹 RMSE | 0.50~2.95 K | 0.12~0.68 K |
| 48 h 留出轨迹终点误差 | −0.90 / +2.95 K | **+0.04 / +0.09 K** |
| 32 点稳态网格 RMS | 3443 W（57.7%） | **625 W（10.5%）** |
| 单因子（湿度/风/雨/辐照）灵敏度偏差 | — | −4%~+13% |

板端：`pool_step(&param, &state, &in, flags, dt_s, q_hp_w)` 一个调用推进 60 s，
每步约 45 次乘加 + 12 点查表；float32 与 double 的 240 步（4 h）轨迹差 0.0001 K
（`python tests/test_pool_loss_parity.py` 可复现，需要本机有 MSVC 或 gcc）。

两个标定中确认的**事实**（写在这里避免再次误判）：
① weather FMU 的等效雨温 ≈ 气温而非湿球温度（4 个工况误差 < 5%），所以 M2 默认
`t_rain = t_air`，`rain_c` 入口留给现场实测；
② `T_soil`/`C_b`/`R_bo` 在当前数据上只支持"池壁=20 ℃ 附近的慢汇"这一组合，
不要把这 3 个数当物理真值往现场套。

### 5.7 批量用例执行

`tests/run_aipump_sweep.py` 按测试计划派生用例，逐个跑 Block 引擎并汇总指标
（不改仓库里的两份 YAML）：

```bash
python tests/run_aipump_sweep.py --set S           # 6 例冒烟，<1 min
python tests/run_aipump_sweep.py --set M           # 22 例代表，约 2.5 min
python tests/run_aipump_sweep.py --set L           # 50 例回归，约 5.6 min
python tests/run_aipump_sweep.py --set X           # 全部 72 例，约 7 min
python tests/run_aipump_sweep.py --set L --incremental   # 只跑配置/源码变过的用例
python tests/run_aipump_sweep.py --only n1,w3 --merge    # 单点，合并进汇总
python tests/run_aipump_sweep.py --probes-only     # 只跑 P0 参数辨识/一致性探针
python tests/run_aipump_sweep.py --keep-csv n1     # 额外保留逐点 CSV
python tests/run_aipump_sweep.py --only s12_regression --exact --no-merge  # 逐位复现
```

- 8 进程并行；天气默认 60 s 零阶保持（`--exact` 关掉，用于与历史数字逐位对齐）。
- **输出目录**用环境变量 `AIPUMP_SWEEP_OUT` 指定（默认 `results/sweep`），
  适合"每次验证一个独立结论"时把结果与报告放到自己的文件夹：
  `$env:AIPUMP_SWEEP_OUT = "results/m2_weather_20261201"`（PowerShell）。
- `--only/--set` 默认**合并**进已有 `summary.csv`（`--no-merge` 强制覆盖）；
  内容完全相同的用例只跑一次，其余行沿用结果并标 `alias_of`。
- `--incremental` 用"用例配置哈希 + 源码指纹"判断能否复用 `metrics.json`，
  L 集全命中时 5.6 min → 8 s。

产物在 `results/sweep/`：`summary.csv`（汇总指标）、`probes.json`、
以及每用例的 `config.yaml` / `metrics.json` / `run.log` / `simulation_plot.png`
/ `results_hourly.csv`（1 h 抽稀，约 30 KB，便于重绘）。

**`results/` 下的东西不进 git**（`.gitignore` 里 `results/**` + 两条白名单）：
只有 `summary.csv` 和 `*.md` 报告会被提交，每用例目录、图、`_data` 变体、
`probes.json`、逐点 CSV 全部忽略 —— 它们随时可用 `tests/run_aipump_sweep.py`
复现。实测一个 72 例的 sweep 目录 ≈ 179 MB / 340 个文件，全进 git 会让仓库每次验证
都胖一圈。`--plot` 生成的图同理，报告里引用的是本地路径。

- 加 `--plot` 会在每个用例目录输出 `simulation_plot.png`（标准 5 屏：水温跟踪、
  频率、制热量、功率与 COP、温差误差；AIpump 用例再追加「k_loss + AI 状态」
  与「计划电费 + 倒计时」两屏）。
- 逐点 CSV 约 20 MB/用例，默认只保留少量关键用例；`results_hourly.csv` 始终输出。

本轮 61 个用例的结论、失效清单与整改优先级见
[`AIpump_MIL_Test_Report.md`](./AIpump_MIL_Test_Report.md)，用例设计见
[`AIpump_MIL_Test_Plan.md`](./AIpump_MIL_Test_Plan.md)。

运行结果（`results/aipump/`，5 天 × 5 s）：

| 指标 | 结果 |
| :--- | :--- |
| 初始 / 终态水温 | 24.00 ℃ / 27.73 ℃（回差循环，峰值 28.03 ℃） |
| 首次到温 | 约 61.8 h（之后按 0.2 ℃ 回差恒温循环） |
| 频率范围 | 0（到温停机）~ 90 Hz；规划段最低 27 Hz |
| `k_loss` 标定 | 1.0 → 0.655 → 0.573（1 h 温升不足 0.1 ℃ 后保持） |
| 总耗电 / 总制热 | 35.78 kWh / 399.83 kWh |

> `data/weather_aipump.csv` 是 5 天合成工况（20.0~23.0 ℃、RH 62%~77%），
> 特意保持在 AIpump 制热表环境轴 [20, 40] ℃ 内，并让水温始终高于环温，
> 以便 `k_loss` 的能量平衡有意义。换成其它工况只需改 CSV 与 `params`。
>
> 规划视界超过 AIpump 的 48 h 数据覆盖（24 点 × 2 h 预报、48 点 × 1 h 电价）时，
> 原始算法会打印一次 `[WARN]` 并把最后 24 h 的数据循环延展；这是 AIpump 的
> 既定行为，不影响 MIL 闭环。

---

## 6. 调度语义（与旧引擎等价）

| 语义 | 实现 |
| :--- | :--- |
| 最小时节拍 | `simulation.step_size`，最后一步自动收缩，恰好停在 `stop_time` |
| 采样周期 | 每个 Block 的 `sample_time`，非整数倍自动向上对齐并提示 |
| 推进顺序 | `execution_order`，按步数到期执行，未到期节点保持输出（零阶保持） |
| 首行采样 | 初始化后**先写入首周期输入再采样**，与旧引擎一致（制热量/功率依赖已写入的输入） |
| 记录时刻 | 时钟推进后记录，行内气象值取本节拍开始时刻的工况 |
| 资源释放 | 逆序 `terminate()`，FMU 解压临时目录逐个清理 |

---

## 7. 校验与报错

启动阶段即失败，不留到循环里：

- `execution_order` 重复 / 引用未定义节点 / 漏排节点
- 端口引用未声明（报错列出该节点可用端口）
- FMU 变量名写错（报错列出 FMU 全部变量）、把 output 当 input 写
- `params` 与构造形参不匹配、`state` 属性不存在、`initial_outputs` 端口不存在
- 结果列引用不存在的 Block/端口；算式中出现未知列名（列出可用列）
- `step_size <= 0`、`stop_time <= start_time`

---

## 8. 一致性验证

改造前后用同一时程（24 h，17281 个数据点）逐列对比：

```
逐列最大绝对偏差: time_s/time_h/Tamb_db_C/RH/Twat_C/target_temp_C/
                 temp_error_C/freq_Hz/Q_HP_W/Q_HP_kW/Power_HP_W/
                 Power_HP_kW/COP 均为 0.0
[PASS] 13 列全部逐位一致 (|diff| <= 1e-9)
```

`tests/smoke_test.py` 另覆盖：可重复性（同配置两次运行完全相同）、采样周期自动对齐、
未知端口/错误 FMU 变量报错、字典风格算法接入、常数工况源、单位换算 `scale/offset`、
`state` 别名写错时报错、AIpump 适配器 + FMU 短时程 MIL、散热分通道符号与量级、
`k_loss` 窗口最小二乘能复原真值、室内/室外辨识（含带日照的室外不被误判）、
单窗口退化估计限速、`PoolPlant` 能量平衡、DP 批量路径与标量路径逐位一致（共 20 项）。

`tests/test_pool_loss_parity.py` 单独验证 M2 的 Python ↔ C 一致性（需要本机有 cl/gcc，
找不到编译器时自动跳过）：double 版逐点相对偏差 < 1e-12、240 步轨迹 < 1e-9 K；
float32 版单点 1.26e-6、240 步 0.0001 K。

### 8.1 FMU 版本更新后的复验（2026-11-10）

FMU 由 `FMU_HP_Tank_RLF.fmu` 更新（guid `368006b8…` → `ca2c7179…`）。接口名与因果未变，
**配置无需任何改动**；`init`/`inputs`/`outputs` 声明的端口全部命中。

| 复核项 | 结果 |
| :--- | :--- |
| 变量名 / 因果 / 类型 | 完全一致（5 input + 3 output + 4 local） |
| 单位声明 | `Tamb_db_C`、`Twat_init_C`、`Twat_C` 由 `K` 改为 `degC`；`UA_in`（原名 `h_conv_in`）description 由 `W/m2K` 改为 `W/K`；`RH_pct` 标注 `0-100` |
| 单位改动是否影响数值 | 否。fmpy 只在 `displayUnit` 换算时使用 `offset`（`if unit in display_units`），写读变量不做偏移 |
| 168 组工况扫频（7 频率 × 6 环温 × 4 湿度） | `Twat_C`/`Q_HP_W`/`Power_HP_W` 相对偏差全为 **0.000e+00** |
| 5 天闭环：旧工程 vs 新工程（同一新 FMU） | 13 列逐位一致 |
| 5 天闭环：新工程 新 FMU vs 旧 FMU | 13 列逐位一致 |
| 末态水温 | 三者均为 27.819668 ℃ |

结论：本次 FMU 更新为元数据修正 + 重新编译，物理行为未变，可平滑替换。

### 8.2 输入接口改名（2026-11-10 第二次更新）

FMU guid `ca2c7179…` → `05b11677…`，**唯一变化**是输入变量 `h_conv_in` 更名为 `UA_in`
（整机换热系数；单位 `W/K`、初值 `20.0`、description `W/K` 均未变），
其余 7 个变量的名称/因果/类型/单位/初值完全一致。

改动范围：

| 位置 | 改动 |
| :--- | :--- |
| `config/simulation_config.yaml` `blocks.plant.inputs` | `h_conv_in: const:200.0` → `UA_in: const:200.0` |
| 引擎代码 | **无需改动**（FMU 变量名只在 YAML 出现一次，旧工程那种写死常量的问题已不存在） |
| 参数值校验 | 仍为 200.0 W/K，未做数值调整 |

也就是说：在旧工程里这次改名要动 `FMU_IN_*` 常量、构造函数形参、`main.py`、YAML 共 4 处；
在本工程只需改 YAML 的 1 行。

---

## 9. 后续扩展路线

1. **进程外算法**：新增 `ProcessBlock`（stdin/stdout NDJSON 或本地 HTTP），
   复用 `PythonBlock` 的签名适配思路即可，解决同事算法的依赖冲突与崩溃隔离。
2. **算法并行**：多算法对比时各 Block 独立，可按需改为多进程推进。
3. **更多信号源**：在 `weather_provider` 之外增加"阶跃/文件回放"等源，只需实现 `get_weather(t)`。
