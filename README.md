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
├── main.py                       # 命令行入口：读 YAML -> 建图 -> 仿真 -> 输出
├── gui_app.py                    # GUI 入口：本地 Web 服务 + 打开浏览器
├── pyMILtool.spec                # PyInstaller 打包配置（免安装 exe）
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
├── gui/                          # 图形界面（本地 Web GUI）
│   ├── server.py                 # 标准库 HTTP 服务 + JSON API
│   ├── auto_wire.py              # FMU/Python 接口识别、自动接线、配置生成
│   ├── sim_runner.py             # 后台仿真任务（进度/日志/CSV/曲线/指标）
│   ├── batch_runner.py           # 批量测试（xlsx 模板/解析校验/批处理/汇总对比）
│   ├── app_paths.py              # 源码/打包两种运行路径的只读资源与工作区
│   └── static/                   # 前端页面（index.html / app.js / style.css）
├── AIpump/                       # 热泵泳池 AI 算法原始实现
│   ├── control.py                # 预热 / k_loss 标定 / 反向 DP / 下发编排
│   ├── pump.py                   # 制热/耗电四维表
│   ├── pool.py                   # 水池散热模型
│   ├── link.py                   # 原 TCP 寄存器协议层（MIL 不使用）
│   └── sim.py                    # 原仿真器进程接口（MIL 不使用）
├── algorithms/
│   ├── base.py                   # BaseController（可选）
│   ├── heatpump_pid.py           # 变频恒温 PID 算法模板
│   ├── example_ratio.py          # 同事风格算法示例（字典签名 + 返回 dict）
│   └── aipump_controller.py      # AIpump -> PythonBlock 适配器
├── visualization/visualizer.py   # 曲线与指标
├── tests/
│   ├── smoke_test.py             # 框架自检（含 AIpump MIL 冒烟）
│   └── test_gui.py               # GUI 接口识别、配置生成与 HTTP 服务测试
├── data/
│   ├── weather_sample.csv        # PID 基线工况
│   ├── weather_aipump.csv        # AIpump MIL 工况（5 天，20~23℃）
│   └── price_sample.csv          # 24 h 分时电价曲线
└── results/                      # 命令行输出目录（GUI 输出在 results/gui/）
```

物理模型 FMU 直接引用上级目录的 `../FMU_HP_Tank_RLF.fmu`（不复制二进制）。
配置里的相对路径一律相对**工程根目录**解析，与启动目录无关。

---

## 3. 快速开始

```bash
cd pymil_blocks
pip install -r requirements.txt
python gui_app.py             # 推荐：启动图形界面（本地 Web），见第 4 节
python main.py                # 命令行：5 天闭环仿真，输出 results/*.csv 与 *.png
python main.py --config config/simulation_config_aipump.yaml
                              # AIpump AI 算法 + 同一 FMU 的 5 天 MIL
python tests/smoke_test.py    # 框架自检
```

> 注：Dymola 生成的 FMU 每次运行会在**当前目录**写入 `dsfinal.txt`（模型的最终状态文件），
> 属于运行副产物，已加入 `.gitignore`；工程根目录那份才是参考资料。

---

## 4. GUI 联合仿真工作台（本地 Web）

`gui_app.py` 启动一个只监听 `127.0.0.1` 的本地 HTTP 服务并自动打开浏览器，
模型与数据都不离开本机。图形界面完成四件事：

1. **导入模块**：被控对象支持 `.fmu`（FMI 2.0 Co-Simulation）或带 `step()` 的
   `.py` 模型；控制器支持带 `step()` 的 `.py` 算法类。单个文件、**多个 `.py`**
   或**整个文件夹**（含子包）均可拖入或选择导入，文件写入同一个 `imports/<id>/`
   目录并保留相对目录结构：
   - 同目录相对导入 `from .helper import ...`、包内相对导入
     `from ..utils import ...` / `from .sub.ctrl import ...` 与标准包语义一致；
   - 多文件上传后界面列出全部文件，并自动推荐入口文件（带 `step()` 的算法类所在
     文件），可在「入口文件」下拉框中手动切换；
   - 内置算法（如 `heatpump_pid.py`、`aipump_controller.py`）单独选中上传后也能
     直接检测运行：缺失的同目录相对依赖（如 `from .base import ...`）会回退到
     内置 `algorithms/` 目录解析，`AIpump/` 与 `data/` 按资源根目录定位，不依赖
     上传副本所在位置。
2. **自动识别接口**：读 FMU 的 `modelDescription`，反射 Python 类的构造参数、
   `step()` 入参/返回值（结合 AST 静态分析），自动拆出输入、输出、初始化参数与状态。
3. **自动接线**：按变量名与领域同义词（温度/湿度/频率/目标等）自动把
   「控制器输入 ← 工况/对象输出」「对象输入 ← 控制器输出/工况/常量」连起来，
   每一行都可手动改接；并自动推导首步输出初值（`state:属性名` 或数值）。
4. **运行与结果**：后台线程跑闭环仿真，实时回传进度、关键量与日志，
   完成后给出 CSV、曲线 PNG、指标卡与配置 YAML，可一键下载。
5. **批量测试（第 05 节）**：用一张 xlsx 定义多组边界条件，一次批量运行并对比差异，
   详见下文「4.1 批量测试」。

四个内置示例（PID 恒温、AIpump 智能控制、字典接口比例控制）对应
`algorithms/` 下三个算法，点「快速开始」即可看到自动识别与映射效果。
界面生成的最终配置字典与 `core.scheduler` 完全兼容（见 `gui/auto_wire.py`
的 `build_run_config`），因此**换算法、换模型只改导入文件，不改引擎**。

启动方式：

```bash
python gui_app.py                 # 默认 http://127.0.0.1:8765/
python gui_app.py --port 9000     # 指定起始端口（被占用自动顺延）
python gui_app.py --no-browser    # 只起服务，不自动开浏览器
```

页面右上角「退出程序」会停止本地服务；关闭页面本身不会结束服务。

界面入口与关键文件：

| 文件 | 职责 |
| :--- | :--- |
| `gui_app.py` | 入口：起服务、开浏览器、退出 |
| `gui/server.py` | 标准库 HTTP 服务 + JSON API（上传/检测/运行/下载/退出/批量） |
| `gui/auto_wire.py` | FMU/Python 接口识别、自动接线、配置生成与覆盖项校验 |
| `gui/sim_runner.py` | 单次仿真任务：进度、日志、CSV、曲线、指标 |
| `gui/batch_runner.py` | 批量测试：xlsx 模板生成与解析校验、后台批处理、汇总与对比图 |
| `gui/static/` | 前端页面（`index.html` / `app.js` / `style.css`） |

### 4.1 批量测试（xlsx 边界条件扫描）

允许用一张 xlsx 表一次定义多组边界条件（控制器参数、对象参数、FMU 初始化参数、
仿真时程、工况源与恒定工况等），每个 case 的结果自动保存到同一个批次文件夹并生成汇总与对比。

**操作流程（界面第 05 节）**：

1. 先在第 01~03 节加载模块并调好「基准配置」（单次仿真的当前参数值）。
2. 点「下载模板 xlsx」：后端按当前界面参数生成 `pyMILtool_batch_template.xlsx`，
   `cases` 工作表每行一个 case，默认给 3 行（`CASE_01`~`CASE_03`，值均预填当前界面参数），
   同时附带「说明」工作表（字段表、类型、分组、默认值与填写规则）。
3. 在 Excel 中修改或新增行后另存为 `.xlsx`，回到界面点「选择用例表 .xlsx」上传；
   系统逐行解析并校验，在界面上显示校验结果（问题定位到具体行与字段）与参数预览表。
4. 校验通过后点「开始批量测试」：后台线程按行顺序运行所有 `enabled=1` 的有效 case，
   界面实时显示整体进度、当前 case 进度与每行状态（成功 / 失败 / 跳过）。
5. 批量结束后在界面查看对比：执行状态表（含每个 case 的 CSV / 曲线 / 配置 / 日志下载）、
   指标对比表（相对首个成功用例「基准」的差值）、用例参数表、可切换信号的叠加对比曲线，
   以及汇总表 `summary.xlsx` / `summary.csv` 下载。

**用例表列约定（`cases` 工作表）**：

| 列 | 说明 |
| :--- | :--- |
| `case_id` | 用例标识，同表内必须唯一；留空按行号自动命名；用作结果子目录名（序号_清洗后的case_id） |
| `enabled` | `1/0` 或 `TRUE/FALSE`，`0` 的 case 跳过且不创建结果目录 |
| 控制器参数名（如 `target_temp`、`kp`） | 直接以参数名作列名，值覆盖控制器 `__init__` 参数 |
| `plant_param.<名>` | Python 被控对象构造参数（仅 Python 模型） |
| `plant_init.<名>` | FMU 初始化参数（如 `plant_init.Twat_init_C`） |
| `sim.<名>` | `start_time` / `stop_time` / `step_size` / `plant_sample_time` / `algo_sample_time` |
| `weather.source_type` | `csv` 或 `constant` |
| `weather.csv_file` | CSV 工况文件，可写绝对路径或相对 xlsx 所在目录的路径 |
| `weather.Tamb_db_C` / `RH` / `Tamb_pool_C` | `constant` 模式下的恒定工况值 |
| `note`（或 `备注` / `comment`） | 备注，仅展示与写入汇总 |

规则与边界：

* **单元格留空表示沿用 GUI 当前设置**；填值才覆盖。模板生成时已把当前值全部填入，
  所以只想改某几个参数时直接改对应单元格即可。
* 未知列名、表头重复、`case_id` 重复、数值/布尔/枚举类型错误、启用 case 的覆盖项通不过
  `build_run_config` 校验（如时间参数不合法、必填参数缺失）都会在校验阶段报错并定位到行；
  `enabled=0` 的行即使填错只给提示不会阻塞。
* 单个 case 在运行期抛异常只标记该 case 为 `failed` 并记录日志，不影响整批其余用例。
* 数值列请填数字（避免带单位与公式）；布尔填 `TRUE/FALSE` 或 `1/0`；JSON 类型参数填合法 JSON。
* 批量运行期间单次仿真按钮禁用，反之亦然；可随时点「停止批量测试」，当前步结束后剩余用例标记为已停止。

**输出目录结构**（工作目录 `results/batch/<批次号>/`）：

```
results/batch/<批次号>/
├── <原始用例表>.xlsx             # 本次使用的用例表副本
├── summary.xlsx                  # 汇总：case × 参数 × 指标
├── summary.csv                   # 同内容 CSV（UTF-8 BOM）
├── batch_meta.json               # 批次元数据（状态、耗时、每 case 参数/指标/错误）
├── compare/<信号>.png            # 界面选择的叠加对比曲线（首次查看时生成并缓存）
└── cases/
    ├── 01_CASE_01/
    │   ├── simulation_config.yaml
    │   ├── simulation_results.csv
    │   ├── simulation_plot.png
    │   └── run_log.txt
    └── ...
```

汇总指标：初始/终态/峰值水温、设定目标、终态误差、平均/最低/最高频率、平均/峰值制热功率、
平均输入功率、运行平均 COP、仿真时长、仿真点数；无 `Twat_C` 的通用模型退化为前 6 个数值列的末值/峰值。

**相关 API**（本地 HTTP，供界面调用）：`POST /api/batch/template`（生成模板）、
`POST /api/batch/validate`（校验用例表，返回 `valid` 与逐行 `errors/warnings`）、
`POST /api/batch/start`（启动批次返回 `batch_id`）、`GET /api/batch/<id>`（轮询快照）、
`POST /api/batch/<id>/cancel`（停止）、`GET /api/batch/<id>/summary.xlsx|summary.csv`、
`GET /api/batch/<id>/cases/<idx>/csv|plot|config|log`、`GET /api/batch/<id>/compare/<列名>.png`。

---

## 5. 打包免安装 exe

用 PyInstaller 把图形界面打成免安装的单目录程序，双击即用、无需 Python 环境：

```bash
pip install pyinstaller
pyinstaller pyMILtool.spec
```

产物在 `dist/pyMILtool/`，双击 `pyMILtool.exe` 即启动并自动打开浏览器。
打包时会把内置 FMU（`FMU_HP_Tank_RLF.fmu`）、`algorithms/`、`AIpump/`、
`data/`、`config/` 与前端静态资源一并放入只读资源区；用户导入的文件与
仿真结果写在与 exe 同级的 `imports/`、`results/gui/`、`results/batch/` 下（不可写时回退到
`%LOCALAPPDATA%\pyMILtool`）。

几点说明：

* 保留控制台窗口作为「宿主窗口」，显示访问地址与运行日志；**关闭该窗口即退出
  本地服务**，也可在页面右上角点「退出程序」。
* 打包只纳入 `fmpy` 的 FMI 核心子模块（`fmi1/fmi2/fmi3`、`model_description`、
  `simulation`、`util`），排除了依赖 dash/plotly/PySide 的 `fmpy.gui/webapp` 与
  仅在 `fmpy.util` 惰性引用的 `scipy`，单目录体积约 140 MB。
* 若要改成单文件 exe（`--onefile`），在 `.spec` 里把 `COLLECT` 换成把
  `a.binaries`、`a.datas` 并进 `EXE`，代价是启动变慢、首启需解压到临时目录。

---

## 6. 配置说明

顶层只有五块：`simulation` / `weather` / `blocks` / `execution_order` / `columns`（+`output`）。

### 6.1 Block 节点

| 字段 | 适用 | 说明 |
| :--- | :--- | :--- |
| `type` | 全部 | `fmu` 或 `python` |
| `sample_time` | 全部 | 采样周期，必须是 `simulation.step_size` 的整数倍，否则自动对齐并打印 `[警告]` |
| `inputs` | 全部 | 端口名 -> 信号（见 6.3） |
| `outputs` | 全部 | `[端口]` 或 `{端口: 后端名字}`；端口名可被其它节点和结果列引用 |
| `path` / `init` | fmu | `.fmu` 文件；`init` 在 `enterInitializationMode()` **之前**写入（初值/参数） |
| `instance_name` | fmu | FMU 实例名，默认取节点名 |
| `module` / `class` / `params` | python | 算法类位置与构造参数（按 `__init__` 形参校验） |
| `state` | python | 只读状态映射 `{别名: 属性名}`，供结果列引用 |
| `initial_outputs` | python | 首次计算前的输出初值：数值或 `"state:<属性名>"` |

### 6.2 因果顺序

`execution_order` 必须列出所有节点且不重复。同一节拍内按此顺序推进；
**引用排在自己后面的节点，等于使用该节点的上一周期值（零阶保持）**，
启动时会打印 `[信息] ... 为后置引用`。这是控制闭环的天然因果，不做代数环求解。

### 6.3 信号文法

| 写法 | 含义 |
| :--- | :--- |
| `time` | 当前仿真时间 |
| `const:200.0` | 常量（引擎只在数值变化时写入 FMU） |
| `weather.RH` | 工况源的键 |
| `plant.Twat_C` | 其它节点的输出端口或 `state` 别名 |
| `{src: weather.RH, scale: 1.0, offset: 0.0}` | 带单位换算：`value * scale + offset`（RH 0~100 与 0~1、℃ 与 K 在此统一） |

### 6.4 结果列 `columns`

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

## 7. 接入同事的算法（最常见场景）

只做两步：把 `.py` 放到 `algorithms/`，在 YAML 里把 `blocks.algo` 指过去。

### 7.1 支持的四种 `step()` 写法

```python
def step(self, t, Tamb_db, RH, Twat_in) -> float   # 关键字形参（本项目 PID 用的是这种）
def step(self, t, **inputs) -> dict                # 推荐：输入名与 YAML 端口名一致
def step(self, t, inputs) -> dict                  # 形参名为 inputs/signals/u 等
def step(self, inputs) -> dict                     # 不关心时间
```

返回值可以是 `dict`（键名通过 `outputs` 映射）或单个数值（只有一个输出端口时）。
形参与 YAML 声明不一致时会在**初始化阶段**直接报错，并列出实际形参名。

### 7.2 示例：字典风格、无 `target_temp`、返回 dict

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

### 7.3 三个容易踩的坑（框架已处理/已提示）

1. **首步前的输出**：`plant` 在首步就要 `algo.freq_Hz`，而算法还没算过。
   用 `initial_outputs` 指定初值（如 `state:current_freq`，即 `reset()` 后的初始频率）。
   忘了写会得到明确报错，而不是拿到 0 频率。
2. **`params` 拼写**：会按算法 `__init__` 的形参名校验，多写/漏写必填项都会在启动时报错。
3. **状态别名**：引擎不再强制算法叫 `target_temp` / `current_freq`，
   用 `state` 映射即可，结果列写 `algo.<别名>`。

### 7.4 想直接用 FMU 承载算法？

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

### 7.5 多算法对比

同一张图里放两个算法 + 两个被控对象，各自闭环，结果列分别取 `algo_a.freq_Hz`、`algo_b.freq_Hz` 即可。调度器天然支持，无需改代码。

### 7.6 AIpump 热泵泳池 AI 算法（MIL 示例）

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

MIL 相关的两个开关：

* `strict`：默认 `false`。低频运行时 1 h 温升可能小于 AIpump 的标定门限
  （0.1 ℃），或 DP 判定不可行；MIL 中打印警告并沿用上次 `k_loss`/停机，
  保证联合仿真继续。设为 `true` 则完全复现 AIpump 的 fail-fast。
* `reached_latch` / `reached_deadband`：AIpump 原程序到温后退出、由主控接管。
  MIL 中没有主控，默认到温后输出 0，水温跌破「目标 - 回差（0.2 ℃）」后重新
  进入规划，形成恒温循环；`reached_latch: true` 可改成到温即永久退出。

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

## 8. 调度语义（与旧引擎等价）

| 语义 | 实现 |
| :--- | :--- |
| 最小时节拍 | `simulation.step_size`，最后一步自动收缩，恰好停在 `stop_time` |
| 采样周期 | 每个 Block 的 `sample_time`，非整数倍自动向上对齐并提示 |
| 推进顺序 | `execution_order`，按步数到期执行，未到期节点保持输出（零阶保持） |
| 首行采样 | 初始化后**先写入首周期输入再采样**，与旧引擎一致（制热量/功率依赖已写入的输入） |
| 记录时刻 | 时钟推进后记录，行内气象值取本节拍开始时刻的工况 |
| 资源释放 | 逆序 `terminate()`，FMU 解压临时目录逐个清理 |

---

## 9. 校验与报错

启动阶段即失败，不留到循环里：

- `execution_order` 重复 / 引用未定义节点 / 漏排节点
- 端口引用未声明（报错列出该节点可用端口）
- FMU 变量名写错（报错列出 FMU 全部变量）、把 output 当 input 写
- `params` 与构造形参不匹配、`state` 属性不存在、`initial_outputs` 端口不存在
- 结果列引用不存在的 Block/端口；算式中出现未知列名（列出可用列）
- `step_size <= 0`、`stop_time <= start_time`

---

## 10. 一致性验证

改造前后用同一时程（24 h，17281 个数据点）逐列对比：

```
逐列最大绝对偏差: time_s/time_h/Tamb_db_C/RH/Twat_C/target_temp_C/
                 temp_error_C/freq_Hz/Q_HP_W/Q_HP_kW/Power_HP_W/
                 Power_HP_kW/COP 均为 0.0
[PASS] 13 列全部逐位一致 (|diff| <= 1e-9)
```

`tests/smoke_test.py` 另覆盖：可重复性（同配置两次运行完全相同）、采样周期自动对齐、
未知端口/错误 FMU 变量报错、字典风格算法接入、常数工况源、单位换算 `scale/offset`、
`state` 别名写错时报错、AIpump 适配器 + FMU 短时程 MIL（共 10 项）。

### 10.1 FMU 版本更新后的复验（2026-11-10）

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

### 10.2 输入接口改名（2026-11-10 第二次更新）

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

## 11. 后续扩展路线

1. **进程外算法**：新增 `ProcessBlock`（stdin/stdout NDJSON 或本地 HTTP），
   复用 `PythonBlock` 的签名适配思路即可，解决同事算法的依赖冲突与崩溃隔离。
2. **算法并行**：多算法对比时各 Block 独立，可按需改为多进程推进。
3. **更多信号源**：在 `weather_provider` 之外增加"阶跃/文件回放"等源，只需实现 `get_weather(t)`。
