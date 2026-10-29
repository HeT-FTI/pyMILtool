# 热泵泳池机控制算法与双 FMU 闭环联合仿真虚拟实验室 (pyMILtool)

本项目是一个基于 Python 的**模型在环 (Model-in-the-Loop, MIL) 联合仿真虚拟实验室**。
它将以下三部分进行动态闭环联合仿真：
1. **控制算法 (Python)**：以蒸发器侧环境干球温度、湿球温度、冷凝器侧进水温度（泳池水温反馈）为输入，实时计算输出压缩机运行频率。
2. **热泵能力模型 FMU (`FMU_HP.fmu`)**：输入压缩机频率与外部运行工况，计算输出热泵产生的瞬时制热量 $Q_{HP}$。
3. **泳池模型 FMU (`FMU_Tank_Qhp.fmu`)**：输入热泵产生的制热量与泳池环境温度，求解水体热力学动态，输出泳池水温反馈。

---

## 1. 联合仿真闭环架构

```mermaid
flowchart LR
    Weather["气象环境工况<br/>(CSV时序 / 阶跃数据)<br/>Tamb_db, RH (0~100), Tamb_pool"]
    
    subgraph Controller_Block ["Python 控制算法 (MIL 核心)"]
        Controller["变频控制算法 / PID / 状态机<br/>输入: Tamb_db, RH (0~100), Twat_in<br/>输出: freq_Hz"]
    end

    subgraph FMU_HP_Block ["Dymola FMU 1: 热泵能力模型"]
        FMU_HP["FMU_HP_fit_byAI.fmu<br/>输入: Tamb_db_C, RH (0~100), T_wat_C, freq_Hz<br/>输出: Q_HP (W)"]
    end

    subgraph FMU_Tank_Block ["Dymola FMU 2: 泳池水体模型"]
        FMU_Tank["FMU_Tank_Qhp.fmu<br/>输入: Q_hp_W, Tamb_db_C, h_conv_in<br/>输出: Twat_C (℃)"]
    end

    Weather -->|Tamb_db, RH| Controller
    Weather -->|Tamb_db, RH| FMU_HP
    Weather -->|Tamb_pool| FMU_Tank

    Controller -->|freq_Hz| FMU_HP
    FMU_HP -->|Q_HP -> Q_hp_W| FMU_Tank
    FMU_Tank -->|水温反馈 Twat_C| Controller
    FMU_Tank -->|进水温反馈 Twat_C -> T_wat_C| FMU_HP
```

---

## 2. 两个 FMU 的变量接口对照表

经过对 `FMU_HP_fit_byAI.fmu` 和 `FMU_Tank_Qhp.fmu` 的 `modelDescription.xml` 进行严格解析，接口变量完全对齐：

| FMU 模型 | 变量名 | 因果关系 (Causality) | 物理含义 | 单位 | 默认初值 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **FMU_HP_fit_byAI.fmu** | `Tamb_db_C` | Input | 蒸发器侧环境干球温度 | ℃ | 25.0 |
| | `RH` | Input | 蒸发器侧相对湿度（范围 0~100） | % | 70.0 |
| | `T_wat_C` | Input | 冷凝器侧进水温度（来自泳池水温反馈） | ℃ | 35.0 |
| | `freq_Hz` | Input | 压缩机运行频率（来自 Python 控制算法） | Hz | 58.0 |
| | `Q_HP` | Output | 热泵产生的制热量 | W | - |
| **FMU_Tank_Qhp.fmu** | `Q_hp_W` | Input | 热泵制热量输入（对接 `Q_HP`） | W | 5000.0 |
| | `Tamb_db_C` | Input | 泳池所处环境干球温度 | ℃ | 25.0 |
| | `h_conv_in` | Input | 对流换热系数 | W/K | 20.0 |
| | `Twat_C` | Output | 泳池当前水温输出反馈 | ℃ | - |

---

## 3. 工程目录结构

```
pyMILtool/
├── FMU_HP.fmu                     # 热泵能力模型 FMU (Dymola 生成)
├── FMU_Tank_Qhp.fmu               # 泳池模型 FMU (Dymola 生成)
├── config/
│   └── simulation_config.yaml     # 仿真时长、步长、设定水温、控制参数配置
├── data/
│   └── weather_sample.csv         # 24小时动态昼夜温差气象工况数据
├── core/
│   ├── __init__.py
│   ├── fmu_adapter.py             # FMI 2.0 Co-Simulation 底层调度与生命周期管理
│   ├── weather_provider.py        # 工况时序读取与连续时间线性插值提供器
│   ├── controller.py              # 控制算法抽象基类与工业级热泵泳池变频控制模板
│   └── co_simulator.py            # 三者闭环联合仿真引擎
├── visualization/
│   ├── __init__.py
│   └── visualizer.py              # 仿真时序曲线绘制与综合性能指标评估
├── results/                       # 仿真时序 CSV 数据与高清曲线图输出目录
├── main.py                        # 虚拟实验室完整执行入口 (支持命令行与配置文件)
├── run_demo.py                    # 快速开箱即用的测试演示例程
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
    def __init__(self, target_temp: float = 28.0):
        self.target_temp = target_temp
        # 初始化您的算法参数与内部状态

    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """
        :param t: 当前仿真时间戳 (秒)
        :param Tamb_db: 蒸发器侧干球温度 (℃)
        :param RH: 蒸发器侧相对湿度 (%, 0~100)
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

        return freq
```

### 两种使用方式：
1. **直接替换法**：直接修改 [core/controller.py](core/controller.py) 中 `HeatPumpPoolController.step` 内部的逻辑代码。
2. **传参使用法**：在 [main.py](main.py) 或 [run_demo.py](run_demo.py) 中将您的控制器实例传入 `CoSimulator(..., controller=MyCustomController())` 即可。

---

## 5. 快速启动与仿真

### 5.1 快速体验示例
直接运行快速例程（默认运行 3600 秒闭环仿真）：
```powershell
python run_demo.py
```

### 5.2 运行完整虚拟实验室 (支持配置与参数覆盖)
读取 [config/simulation_config.yaml](config/simulation_config.yaml) 运行：
```powershell
python main.py
```

也可以通过命令行动态覆盖参数：
```powershell
# 仿真 4 小时 (14400s)，目标水温设为 28.5℃
python main.py --stop_time 14400 --target_temp 28.5
```

---

## 6. 仿真输出与分析

仿真完成后，系统会自动生成两类成果并输出到 [results/](results/) 目录：
1. **时序数据报表** [results/simulation_results.csv](results/simulation_results.csv)：
   - `time_s`, `time_h`：仿真时间戳
   - `Tamb_db_C`：环境干球温度 (℃)
   - `RH`：环境相对湿度 (%, 0~100)
   - `Twat_C`：泳池实际水温响应 (℃)
   - `target_temp_C`：目标水温设定
   - `temp_error_C`：水温跟踪误差
   - `freq_Hz`：压缩机输出频率
   - `Q_HP_W`, `Q_HP_kW`：热泵瞬时输出制热能力
2. **多物理量联合仿真曲线图** [results/simulation_plot.png](results/simulation_plot.png)：
   - 包含水温跟踪效果、气象动态、压缩机变频曲线、制热量曲线以及控制误差。
3. **控制台量化评估指标**：
   - 初始水温、终态水温、最终稳态误差、平均/最高制热量、压缩机变频统计等。
