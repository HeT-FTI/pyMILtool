# 热泵泳池机控制算法与联合模型 FMU 闭环联合仿真虚拟实验室 (pyMILtool)

本项目是一个基于 Python 的**模型在环 (Model-in-the-Loop, MIL) 联合仿真虚拟实验室**。
它将以下两部分进行动态闭环联合仿真：
1. **控制算法 (Python)**：以环境干球温度、相对湿度 RH (0~100)、冷凝器侧进水温度（泳池水温反馈）为输入，实时计算输出压缩机运行频率。
2. **联合模型 FMU (`FMU_HP_Tank_RLF.fmu`)**：输入压缩机频率、环境工况与换热参数，内部同时求解热泵性能与泳池水体热力学，输出泳池水温 `Twat_C`、制热量 `Q_HP_W` 与压缩机功率 `Power_HP_W`。

---

## 1. 联合仿真闭环架构

```mermaid
flowchart LR
    Weather["气象环境工况<br/>(CSV时序 / 阶跃数据)<br/>Tamb_db, RH (0~100)"]
    
    subgraph Controller_Block ["Python 控制算法 (MIL 核心)"]
        Controller["变频控制算法 / PID / 状态机<br/>输入: Tamb_db, RH (0~100), Twat_in<br/>输出: freq_Hz"]
    end

    subgraph FMU_Block ["Dymola FMU: 热泵 + 泳池联合模型"]
        FMU["FMU_HP_Tank_RLF.fmu<br/>输入: Tamb_db_C, RH_pct (0~100), freq_Hz, UA_in, Twat_init_C<br/>输出: Twat_C (℃), Q_HP_W (W), Power_HP_W (W)"]
    end

    Weather -->|Tamb_db, RH| Controller
    Weather -->|Tamb_db, RH| FMU

    Controller -->|freq_Hz| FMU
    FMU -->|水温反馈 Twat_C| Controller
```

> 说明：新 FMU 已把热泵与泳池合并，水温是 FMU 内部状态，不再需要把 `Twat_C` 回灌为热泵进水输入 `T_wat_C`。
> 初始水温通过 FMU 的 `Twat_init_C` 输入设定：Python 在 `enterInitializationMode()` 之前写入，
> 与目标温度一样在 `config/simulation_config.yaml` 中配置（见第 5 节）。

---

## 2. 联合模型 FMU 的变量接口

经过对 `FMU_HP_Tank_RLF.fmu` 的 `modelDescription.xml` 进行严格解析，接口变量如下：

| 变量名 | 因果关系 (Causality) | 物理含义 | 单位 | 默认初值 |
| :--- | :--- | :--- | :--- | :--- |
| `Tamb_db_C` | Input | 环境干球温度（热泵与泳池散热共用） | ℃ | 25.0 |
| `RH_pct` | Input | 环境相对湿度（范围 0~100） | % | 70.0 |
| `freq_Hz` | Input | 压缩机运行频率（来自 Python 控制算法） | Hz | 58.0 |
| `UA_in` | Input | 整机换热系数 UA（恒定输入） | W/K | 20.0 |
| `Twat_init_C` | Input | 初始水温（Python 在初始化前写入，见配置项） | ℃ | 25.0 |
| `Twat_C` | Output | 泳池当前水温反馈 | ℃ | - |
| `Q_HP_W` | Output | 热泵产生的制热量 | W | - |
| `Power_HP_W` | Output | 压缩机输入功率 | W | - |

> 注意：表中"默认初值"是 FMU `modelDescription.xml` 中声明的 `start` 值，实际运行时由配置决定
> （`UA_in`、`Twat_init_C` 取第 5 节 YAML 中的值）。
>
> **单位（2026-11-10 FMU 更新后）**：`Tamb_db_C`、`Twat_init_C`、`Twat_C` 已改为声明
> `unit="degC"`（`<Unit name="degC"><BaseUnit K="1" offset="273.15"/></Unit>`），
> `UA_in` 单位与 description 均为 `W/K`，`RH_pct` 的 description 标注 `0-100`。
> 旧版 FMU 曾把这三个变量标注为 `K`（与 ℃ 的实际语义不符），现已修正。
> 该改动只影响元数据：`fmpy` 仅在 `displayUnit` 换算时使用 `offset`，
> 写读变量本身不做偏移；已实测新旧 FMU 在 168 组工况（频率 × 环温 × 湿度）下输出完全一致。
>
> **接口改名（2026-11-10 第二次更新）**：输入变量 `h_conv_in` 更名为 `UA_in`
> （整机换热系数，单位 `W/K`、初值 `20.0`、description `W/K` 均未变），
> 其余 7 个变量的名称/因果/类型/单位/初值完全不变。
> 代码侧对应改为 `FMU_IN_UA = "UA_in"`、`CoSimulator(ua_in=...)`、`models.fmu.UA_in`。

---

## 3. 工程目录结构

```
pyMILtool/
├── FMU_HP_Tank_RLF.fmu            # 热泵 + 泳池联合模型 FMU (Dymola 生成)
├── dsfinal.txt                    # 该 FMU 的 Dymola 最终状态文件（模型变量/初值参照）
├── config/
│   └── simulation_config.yaml     # 全部仿真参数（时间段、步长、FMU、工况、控制、输出）
├── data/
│   └── weather_sample.csv         # 24小时动态昼夜温差气象工况数据
├── core/
│   ├── __init__.py
│   ├── fmu_adapter.py             # FMI 2.0 Co-Simulation 底层调度与生命周期管理
│   ├── weather_provider.py        # 工况时序读取与连续时间线性插值提供器
│   ├── controller.py              # 控制算法抽象基类与热泵泳池变频控制模板
│   └── co_simulator.py            # 环境-控制-联合 FMU 闭环仿真引擎
├── visualization/
│   ├── __init__.py
│   └── visualizer.py              # 仿真时序曲线绘制与综合性能指标评估
├── results/                       # 仿真时序 CSV 数据与高清曲线图输出目录
├── main.py                        # 唯一执行入口 (仅从 YAML 读取配置)
├── requirements.txt               # 项目依赖清单 (fmpy, pandas, numpy, matplotlib, pyyaml)
└── README.md                      # 工程设计文档与接入指南
```

---

## 4. 如何接入您自己编写的控制算法？

在 [core/controller.py](core/controller.py) 中，系统定义了标准的抽象基类 `BaseController`：

```python
from core.controller import BaseController

class MyCustomController(BaseController):
    """
    用户自定义控制算法接入示例
    """
    def __init__(self, target_temp: float, freq_init: float, **kwargs):
        # main.py 会额外传入 freq_min / freq_max / deadband / kp / ki / kd 等关键字参数，
        # 未用到的可以直接忽略
        self.target_temp = target_temp
        self.current_freq = freq_init   # 引擎会读取它作为初始频率
        # 初始化您的算法参数与内部状态

    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """
        :param t: 当前仿真时间戳 (秒)
        :param Tamb_db: 环境干球温度 (℃)
        :param RH: 环境相对湿度 (%, 0~100)
        :param Twat_in: 泳池当前水温 / 冷凝器进水温度 (℃)
        :return: 压缩机目标运行频率 freq_Hz (Hz)
        """
        # ================= 在此处放入您的算法逻辑 =================
        temp_diff = self.target_temp - Twat_in
        
        # 示例：根据温差调节频率
        if temp_diff > 2.0:
            freq = 80.0
        elif temp_diff > 0.5:
            freq = 60.0
        elif temp_diff > -0.2:
            freq = 40.0
        else:
            freq = 20.0  # 或停机 0.0

        self.current_freq = freq
        return freq
```

自定义控制器必须提供两个属性（引擎不提供默认值，缺失会直接报错）：
`target_temp`（目标水温，用于记录与误差计算）和 `current_freq`（当前频率，`reset()` 后等于初始频率）。

### 两种使用方式：
1. **直接替换法**：直接修改 [core/controller.py](core/controller.py) 中 `HeatPumpPoolController.step` 内部的逻辑代码。
2. **传参使用法**：在 [main.py](main.py) 中改用您的控制器实例，即 `CoSimulator(..., controller=MyCustomController(...))`。`main.py` 目前按 YAML 的 `controller:` 段以关键字参数构造控制器（`target_temp`、`freq_min`、`freq_max`、`freq_init`、`deadband`、`kp`、`ki`、`kd`、`max_ramp_rate`、`integral_min`、`integral_max`），请保证您的实现接受同名参数。

---

## 5. 快速启动与仿真

所有仿真参数（仿真时长、步长、控制周期、目标水温、初始水温、FMU 路径与换热系数等）**只**在
[config/simulation_config.yaml](config/simulation_config.yaml) 中配置，项目只有一个入口，且不提供任何命令行参数：

```powershell
python main.py
```

> YAML 是唯一的参数来源：代码中不重复定义任何默认值，缺少配置项时启动会立即报错并指出缺失的路径。

常用配置项：

| 配置项 | 含义 |
| :--- | :--- |
| `simulation.start_time` / `stop_time` / `step_size` / `control_period` | 仿真起始/结束时间、步长、控制周期（支持算式，如 `5.0*24.0*3600.0`） |
| `models.fmu.path` | 联合模型 FMU 路径 |
| `models.fmu.UA_in` | 整机换热系数 UA (W/K) |
| `models.fmu.Twat_init_C` | 初始水温 (℃) |
| `weather.source_type` / `csv_file` / `constant_condition` | 环境工况来源；`constant_condition` 仅在 `source_type: "constant"` 时使用 |
| `controller.*` | 目标水温、频率上下限、死区、PID 参数等 |
| `output.output_dir` / `save_csv` / `save_plot` | 结果输出目录与保存开关 |

> 初始水温 `Twat_init_C` 在 `enterInitializationMode()` 之前写入 FMU；实测在初始化模式内写入会被忽略。
> 若想沿用 FMU 自带的 `start` 值（当前 25℃），可在 Python 代码中向 `CoSimulator` 传 `initial_water_temp=None`。

---

## 6. 仿真输出与分析

仿真完成后，系统会输出时序数据、曲线图两类文件到 [results/](results/) 目录，并在控制台打印评估报告：
1. **时序数据报表** [results/simulation_results.csv](results/simulation_results.csv)：
   - `time_s`, `time_h`：仿真时间戳
   - `Tamb_db_C`：环境干球温度 (℃)
   - `RH`：环境相对湿度 (%, 0~100)
   - `Twat_C`：泳池实际水温响应 (℃)
   - `target_temp_C`：目标水温设定
   - `temp_error_C`：水温跟踪误差
   - `freq_Hz`：压缩机输出频率
   - `Q_HP_W`, `Q_HP_kW`：热泵瞬时输出制热能力
   - `Power_HP_W`, `Power_HP_kW`：压缩机瞬时输入功率
   - `COP`：瞬时能效比（`Q_HP_W / Power_HP_W`）
   > 新 FMU 不再单独接收泳池环境温度，原 `Tamb_pool_C` 记录列已移除。
2. **多物理量联合仿真曲线图** [results/simulation_plot.png](results/simulation_plot.png)：
   - 包含水温跟踪效果、气象动态、压缩机变频曲线、制热量曲线、压缩机功率/COP 以及控制误差。
3. **控制台量化评估指标**：
   - 初始水温、终态水温、最终稳态误差、平均/最高制热量、平均/最高输入功率、运行平均/整体 COP、压缩机变频统计等。
