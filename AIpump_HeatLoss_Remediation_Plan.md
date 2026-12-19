# AIpump 散热模型修改计划（v4，已实施 P1/P1b/P2）

| 项目 | 内容 |
| :--- | :--- |
| 版本 | v4（2026-11-30）：确认 Q6~Q10；FMU 增加 `wind_ms/rain_mm_h`；`+5 K` 改为长期代理；雨温重基线；土壤固定 20 ℃；**v4.1（2026-12-02）：P1/P1b/P2 已落地，补实施状态** |
| 依据 | `AIpump_MIL_Test_Report.md`（v2，2026-11-30）F-10、§6.2、§7.1；本文所有行号以当前工作区代码为准 |
| 目标 | ① 让协议中的气温、湿度、风速、太阳辐照度、降水五项都进入散热计算；② 能区分室内/室外并按对应物理假设计算散热 |
| 范围 | `AIpump/pool.py`、`AIpump/control.py`、`algorithms/aipump_controller.py`、`AIpump/link.py`、`core/weather_provider.py`、MIL 配置/用例/文档 |
| 不在本次范围 | DP 结构（F-5）、`eco_level`（F-11）、停机兜底（F-1）、热泵表重拟合（F-6）、协议收发层（F-15） |
| 代码状态 | P1（模型+接线）、P1b（`k_loss` 窗口最小二乘）、P2（Python plant + T7 用例 + 自动辨识 + 冒烟）**已完成**；P3（Dymola 新 FMU 与 P0 重基线）**未开始**，属外部依赖 |

> **决策记录（2026-11-30，用户确认）**
> - **D1 FMU**：走方案 A —— Dymola 增加端口并重编译；Python plant 只作为 Phase 2 预验证，不作为产品交付。
> - **D2 协议**：不新增 `1054`；协议不变，室内/室外必须由散热模型**自动辨识**；显式 `installation` 只用于 MIL 给真值/调试。
> - **D3 室内空气**：`1206` 装在室外机；室内池边空气取 `T_1206 + 5 K`，室内 RH 取 60%。**按 Q10=B 作为长期代理**，暂不加室温传感器；这是模型假设，必须带低置信标记，并在报告中限定。
> - **D4 默认模式**：`installation` 出厂默认 `auto`；先验为 outdoor，但**辨识完成前不得做永久不可行判定**。
> - **D5 保温盖**：`1052` 纳入本次。
> - **D6 k_loss**：12 h 窗口、加 `q_bias`、预热辨识 C、不拟合 η、生产 strict+故障码、可行性 `k+2se`+0.3 K。
> - **D7 FMU 接口**：`T_room_C`、`Q_solar_W`、`wind_ms`、`rain_mm_h` 全部增加；FMU 侧实现与 `pool.loss_q_terms` 同构的池边散热。
> - **D8 其他**：Q6 接受 `m3_rain20` 重基线（雨温=湿球）；Q7 室外土壤固定 20 ℃，不做慢滤波。

---

## 0. 一页结论

1. **散热模型的结构缺口不是"少一路风"，而是"少一层物理"**：现有 `pool.loss_q` 有对流、蒸发、长波、降雨、土壤五项（`pool.py:58-103`），但没有短波太阳得热；同时 `solar_w_m2` 已经从协议读到、已经写进 `forecast` 字典（`control.py:229-234`），却在 5 处 `loss_q` 调用中一次都没传（`control.py:286-287`、`:545-548`、`:657-660`、`:692-695`）。
2. **室内/室外目前没有任何可用的判据**：协议设置区没有"安装环境"寄存器；`1052` 泳池保温盖只被读入 `settings["covered"]`（`link.py:90`、`:457`、`:469`），全项目 0 处使用；`1206` 环境温度又被绑死在制热表轴 20~40 ℃（`link.py:505-509`），室内 15 ℃ 的机房会直接 `FAULT_SENSOR`。
3. **只改算法、不改被控对象，闭环会自相矛盾**：`FMU_HP_Tank_RLF.fmu` 只有 `Tamb_db_C / RH_pct / freq_Hz / UA_in / Twat_init_C` 五个输入，水箱方程只经 `UA_in` 与 `Tamb` 耦合；没有辐照、风速、降雨端口。算法认为"太阳在加热水池"、FMU 不升，`k_loss` 只能把日照吸进散热系数 —— 报告 §6.2 的方案 B 已经指出这一点。
4. **建议的最小可交付（Phase 1+2）**：模型与接线先落地；被控对象用 **Python 集总热容 plant** 做闭环验证（不依赖 Dymola）；FMU 增加 `Q_solar_W` 端口作为 Phase 3 的外部依赖并行推进。这样"五路天气"和"室内/室外辨识"都能被闭环复现，而不是只做静态审查。
5. **已确认的边界**：FMU 走 A，并增加 `T_room_C + Q_solar_W + wind_ms + rain_mm_h`；协议不加 1054，室内/室外必须自动辨识；`1206` 在室外机，室内空气**长期**取 `1206+5 K`；默认 `auto`；保温盖纳入；k_loss 口径（§12.7 KQ1~KQ6）已确认；Q6/Q7 已确认。计划已具备开工条件，等你明确说"开工"。

---

## 1. 现状核对（事实、证据与量级）

### 1.1 数据链路：协议有 5 路天气，算法只用 4 路

| 环节 | 现状 | 证据 |
| :--- | :--- | :--- |
| 协议 | 1348~1467 共 5 组 × 24 点 × 2 h：气温、降水、**辐照**、风速、湿度 | `link.py:124-135`、`:550-579` |
| 适配器 | CSV → `_series_at()` 已解出 `t_env/rh/wind_ms/rain_mm_h/solar_w_m2`；`_forecast()` 5 路都写进字典 | `aipump_controller.py:619-638`、`:654-666` |
| 算法 | `forecast_conditions()` 返回 5 路 | `control.py:214-234` |
| 散热模型 | `loss_q(t_water, t_env, rh, wind_ms, area, depth, k_loss, cloud, rain, t_soil)`，**没有 solar 形参** | `pool.py:58-103` |
| 调用点 | 5 处都不传 `solar_w_m2`；`make_sample()` 也不记录 solar | `control.py:281-299`、`:346-352`、`:514-575`、`:635-668`、`:669-707` |
| 被控对象 | FMU 无辐照/风速/降雨端口 | `modelDescription.xml`（5 个 input） |

**事实**：在 CSV 里加一列 `solar_w_m2`，当前仿真结果不会变 —— 它只进入 `forecast` 字典，不进入任何 `loss_q`。

### 1.2 现有五项散热的量级

20 m² 水面、水深 1.5 m、水温 28 ℃、环温 20 ℃、RH 0.70、风速 1 m/s、云量 0.3、土壤 20 ℃（用当前 `pool.loss_q_terms` 实算）：

| 通道 | 功率 W | 占比 | 说明 |
| :--- | ---: | ---: | :--- |
| 对流 | 1520 | 26.5% | `(5.7+3.8v)·A·ΔT` |
| 蒸发 | 920 | 16.1% | `(13+8.5v)·A·(psat(Tw)-RH·psat(Ta))` |
| 长波 | 1388 | 24.2% | 天空温度 `Ta-6(1-0.8c)=15.4 ℃` |
| 降雨 | 0 | 0% | 无雨 |
| 土壤/池壁 | 1902 | 33.2% | `T_soil=20 ℃` 固定 |
| **合计（k=1）** | **5731** | 100% | 等效 UA ≈ 716 W/K |
| 合计（报告典型 `k=0.57`） | 3267 | — | 等效 UA ≈ 408 W/K，与 FMU `UA_in=400 W/K` 对齐 |

**判断**：数量级是对的，结构是缺的。土壤项占 1/3 且对 `T_soil` 极敏感：同一工况把 `T_soil` 从 20 改到 27，土壤项从 1902 W 降到 238 W，总散热从 5.73 kW 降到 4.07 kW —— 这说明"室内用室内土壤温度"不是修辞，是 1.6 kW 的差。

### 1.3 太阳得热的量级

GHI 与水面得热（A=20 m²、吸收率 0.9）：

| GHI W/m² | 得热 kW | 对照 |
| ---: | ---: | :--- |
| 100 | 1.80 | 约等于 27 Hz 制热（4.24 kW）的 42% |
| 300 | 5.40 | 已超过 28→20 ℃ 的总散热（k=0.57 时 3.27 kW） |
| 500 | 9.00 | 约等于 90 Hz 制热（11.40 kW）的 79% |
| 800 | 14.40 | 正午可让水池净得热 5~11 kW |

**推断**：室外泳池在晴天正午，太阳得热可以覆盖当天大部分散热；按 500 W/m² × 6 h 计，日得热约 54 kWh，而 28→20 ℃ 工况日散热约 78 kWh，日照可顶掉约 69%。报告全部 61 个用例是"无日照"结论，这个偏差不是几个百分点，而是"到温时间/节能率"量级的变化。

### 1.4 室内/室外：现状没有任何判据

| 事实 | 证据 | 后果 |
| :--- | :--- | :--- |
| 设置区没有"安装环境"寄存器；1000~1053 全部有明确语义 | `link.py:81-91`、`:436-475` | 产品侧无法知道泳池在室内还是户外 |
| `1052` 保温盖读入 `settings["covered"]`，但 `control.py`/`pool.py` 0 处使用 | `link.py:90`、`:457`；全项目 grep 无第二处 | 保温盖是死参数 |
| `1206` 环境温度校验范围 = 制热表轴 20~40 ℃ | `link.py:505-509` | 室内机房 15 ℃ 会直接 `FAULT_SENSOR`，算法看不到真实室温 |
| 规划用 `forecast` 的 `t_env`，校准用 `frame["t_env"]` | `control.py:285-287`、`:543-548` | 室内若用室外预报规划，会把冬季室外 5 ℃ 当成池边空气 |
| `Tamb_pool_C` 在 CSV 里有、`WeatherProvider` 也返回，但仿真引擎不读 | `weather_provider.py:1-6`（模块说明）、`:50`、`:60-66` | 目前不能拿它当"室内空气"用 |

**量化**（用当前模型实算）：

| 场景 | 散热（k=1） | 散热（k=0.57） | 27 Hz 制热 4.24 kW 是否够 |
| :--- | ---: | ---: | :--- |
| 室外 28/20 ℃、RH0.7、风1 | 5.73 kW | 3.27 kW | 够（净 +0.97 kW） |
| 室内 28/27 ℃、RH0.6、风0.1、土壤27 | 1.45 kW | 0.83 kW | 远够（净 +3.41 kW） |
| 室外同气温 28/27 ℃、RH0.6、风1、土壤27 | 1.77 kW | 1.01 kW | 够（净 +3.23 kW） |
| **室内误用室外冬季 5 ℃ 计算** | 10.46 kW | **5.96 kW** | **不够 → 判不可行 → 停机** |

**判断**：室内/室外误判的主要代价不是"多算 20%"，而是"把 0.83 kW 算成 5.96 kW"，直接把可行工况判成不可行，落到 F-1 的永久停机路径。这是本项需求必须优先修的原因。

### 1.5 `k_loss` 与新增项耦合：不能把 solar 放进 `k_loss` 的括号里

当前 `loss_q` 是 `return k_loss * (q_conv + q_evap + q_rad + q_rain + q_soil)`（`pool.py:102`）。如果直接把 `- q_solar` 加进括号，`k_loss` 会把太阳得热一起缩放：晴天标定出的 `k` 会变小，再用这个 `k` 去乘夜间散热，夜间散热被系统性低估。

**建议**：`k_loss` 只乘失热通道，太阳得热单独作为负项：

```
Q_net_loss = k_loss * Q_loss_pos + Q_gain_neg - Q_solar
```

其中 `Q_loss_pos = Σmax(Q_i,0)`、`Q_gain_neg = Σmin(Q_i,0)`（拆分原因见 §12 K1）。

对应地，标定公式从 `k = (E_heat - E_meas) / E_loss` 改为：

```
k_raw = (E_heat + E_solar - E_meas) / E_loss_pos
```

其中 `E_loss_pos` 用 k=1 的正失热通道，`E_solar` 单独累加。`solar=0` 且全为失热时与旧公式逐位一致，便于回归。

### 1.6 被控对象事实

`FMU_HP_Tank_RLF.fmu` 的 `modelDescription.xml`：5 个输入（`Tamb_db_C / RH_pct / freq_Hz / UA_in / Twat_init_C`），3 个输出（`Twat_C / Power_HP_W / Q_HP_W`）；状态导数（index 12）只依赖 `Tamb_db_C / RH_pct / freq_Hz / UA_in / Twat`。**大风、降雨、辐照在 plant 侧完全不存在**。

因此：
- 只改算法 → 算法算 9 kW 太阳得热、FMU 不升 → `k_loss` 反向补偿 → 闭环不稳定或标定越界；
- 只改 FMU 不改算法 → 算法仍按旧散热规划 → 计划电费/到温时间偏保守；
- 两者必须同时改，或者用与算法同构的 Python plant 做闭环验证。

---

## 2. 目标与验收口径

### 2.1 需求映射

| 需求 | 验收点 | 判据 |
| :--- | :--- | :--- |
| R1-气温 | `T_air` 进入对流/蒸发/长波；室外用实测/预报，室内用室温 | 同工况 `T_air` 变化 1 K，`loss_q` 单调变化；与手算差 ≤0.1% |
| R1-湿度 | `RH` 进入蒸发（0~1 分数）；室内用室内 RH | RH 0.3/0.5/0.9 三档损失单调；RH 70 传成 70.0 时抛错（防 F-14） |
| R1-风速 | 室外 `v_eff = shelter·v`；室内 `v_eff = v_indoor` | 室外 0/1/8 m/s 损失单调；室内改风速不改变损失（固定 0.1） |
| R1-辐照 | 新增短波项 `α·GHI·A`，不乘 `k_loss` | GHI 0/300/800 净损失单调下降 5.4/14.4 kW 量级；`k` 变化不影响 solar 项 |
| R1-降水 | 雨温用湿球温度，室内为 0 | 20 mm/h、Ta15/RH70 时雨冷约 7.6 kW（旧模型 6.0 kW）；室内雨量不改变损失 |
| R2-辨识 | 显式配置 + 自动辨识 + 置信度 | 合成数据 120 h 内正确率 ≥90%（48 h 后）；61 个室外回归用例 0 次误切换；每 120 h 切换 ≤1 次 |
| R2-室内散热 | 室内用室温/RH、无风无雨无日照、壁面辐射、室内土壤 | 28/27/RH0.6 室内 1.45 kW（k=1）±5%；与室外同气温差 ≤25% |
| R3-k_loss | 窗口最小二乘 + 置信度 + 结构调整（§12） | 有效标定步 ≥30%（n1 现 3.1%）；k 24 h 变化 ≤20%；单个坏窗口不翻转可行性；24 h 无有效窗口必须告警；合成数据 C 误差 ≤10%；`q_bias` 有界 |
| 回归 | 旧配置不启用新项时逐位一致 | 旧 FMU + 新项关闭（solar=0、outdoor、固定土壤、无盖、`q_bias=0`）：除 `m3_rain20`（雨温公式修正）外，61 用例逐位一致；新 FMU 是不同 plant，另立基线，不做逐位比较 |

### 2.2 非目标（避免范围蔓延）

- 不改 DP 动作集（仍不含 0 Hz，F-5 单独处理）。
- 不改 `eco_level`（F-11）。
- 不改"不可行/预算用尽即停机"的退出语义（F-1）；但本次室内辨识必须避免**误判**导致的停机。
- 不重拟合 `pump.heat_q/heat_p`（F-6）；辨识只用表的**形状**，不依赖其绝对精度。
- 不验证 5000~5006 寄存器收发（F-15）。

---

## 3. 散热模型设计（`AIpump/pool.py`）

### 3.1 总方程

```
Q_solar = α_s · GHI · A · (1 - s_cover) · f_sunroom
Q_conv  = (a + b·v_eff) · A · (Tw - T_air)
Q_evap  = (c1 + c2·v_eff) · A · (psat(Tw) - RH_air·psat(T_air))
Q_rad   = ε·σ·A · (Tw_K^4 - T_surf_K^4)
Q_rain  = (r/3600) · A · cw · (Tw - T_rain)          [室外；室内 r=0]
Q_soil  = U_wall · A_wall · (Tw - T_soil)
Q_loss_pos = Σ max(Q_i, 0)                            # 只含正失热
Q_gain_neg = Σ min(Q_i, 0)                            # 含负项（得热）
Q_net      = k_loss·Q_loss_pos + Q_gain_neg - Q_solar
```

> 与旧实现的差别：旧式 `k·(ΣQ_i)` 在水温低于环温时会把"得热"也乘上 k，k>1 反而放大得热；K1 拆分后 k 只作用于正失热，得热保持原符号。这是 §12 D6/e7_init15 的直接修复。

其中：

| 量 | 室外 | 室内 |
| :--- | :--- | :--- |
| `v_eff` | `wind_shelter · wind_ms` | `wind_indoor_ms`（默认 0.10） |
| `T_air` | 实测/预报 `Tamb_db_C` | 室内空气温度 `T_room` |
| `RH_air` | 实测/预报 RH（0~1） | 室内 RH（默认 0.60） |
| `T_surf` | `T_air - 6·(1 - 0.8·cloud)` | `T_air + t_wall_offset`（默认 0 K） |
| `T_rain` | `wet_bulb(T_air, RH_air)` | 不适用 |
| `r` | `rain_mm_h` | 0 |
| `T_soil` | `t_soil_c`（默认 20 ℃，可选慢滤波） | `T_room`（或室内长期均值） |
| `f_sunroom` | 1.0 | `indoor_solar_fraction`（默认 0） |
| `s_cover` | `covered ? cover_solar_block : 0` | 同左 |

### 3.2 五个天气项的落点

1. **气温**：`T_air` 同时进对流、蒸发、长波；室内用室温而不是室外预报。这是本次改动里影响最大的一项（§1.4 的 5.96 kW vs 0.83 kW）。
2. **湿度**：只进蒸发（`psat` 差），不改对流/长波。入口断言 `0 ≤ RH ≤ 1`；`RH=70` 这种百分数直接抛错，避免 F-14 的蒸发项反号。
3. **风速**：只进对流与蒸发；室外乘 `wind_shelter`（默认 1.0，建议室外泳池取 0.5~0.8，补偿 10 m 风速到水面风速的高度差）；室内固定 `wind_indoor_ms`，不让室外大风影响室内。
4. **太阳辐照度**：新增短波项，`GHI` 单位 W/m²，`α_s=0.90`（水面吸收率，已含反射损失）。`Q_solar` 不乘 `k_loss`。保温盖按 `1-s_cover` 遮挡；室内默认 0（阳光房用 `indoor_solar_fraction`）。
5. **降水**：雨温从固定 `T_soil` 改为湿球温度 `T_wb`（Stull 公式），室外有效、室内为 0。雨量还隐含"云量高"，可把长波的有效云量取 `max(cloud, rain>0 ? 0.9 : cloud)`；该项做成开关，默认开启但可关。

Stull 湿球公式（`RH%` 为百分数）：

```
Twb = Ta·atan(0.151977·sqrt(RH%+8.313659)) + atan(Ta+RH%)
      - atan(RH%-1.676331) + 0.00391838·RH%^1.5·atan(0.023101·RH%) - 4.686035
```

适用 -20~50 ℃、5%~99% RH；超出范围回退 `T_wb = Ta`。

### 3.3 室内模型

室内不是"把室外模型的风改成 0"这么简单，四件事必须同时换：

1. **空气源换掉**：`T_air/RH_air` 用室内值，不能用室外预报。产品侧建议用 `1206`（若确认装在室内）或新增室内温湿度传感器；MIL 侧用"室内工况 CSV"（`Tamb_db_C=27、RH=60、wind=0、rain=0、solar=0`）。
2. **长波换壁面**：室内没有天空，`T_surf = T_air + t_wall_offset`（默认 0）；不再用 `Ta-6(1-0.8c)`。
3. **土壤换室内**：`T_soil = T_room`。这一项在 28/27 ℃ 工况下从 1902 W 降到 238 W，是室内总散热从 3.11 kW 降到 1.45 kW 的主因。
4. **风/雨/日照置零**：`v_eff=0.1`、`r=0`、`Q_solar=0`（阳光房例外）。

**建议**：室内模式不要复用 `pump.heat_q` 的环温轴做环境校验。热泵表的 20~40 ℃ 是**制热性能标定域**，不是**环境物理量程**；室内 15 ℃ 是合法工况，应该由 `heat_q` 内部钳位并告警，而不是在 `link.read_t_env` 直接 `FAULT_SENSOR`。

同样的"标定域 vs 物理量程"问题也存在于湿度：`read_forecasts` 把 RH 限制在 0.5~0.9（`link.py:558-559`），但蒸发项在 RH 0.05~1.0 都有定义。建议读层校验物理量程（Ta -20~50 ℃、RH 0.01~1.0），`pump.heat_q` 内部继续钳位到表轴并告警，`pool.loss_q` 用原始值。否则产品侧 RH<50% 的干燥天气永远进不了散热模型，"湿度影响"只在 CSV 用例里成立。

### 3.4 保温盖（`1052`，建议同期做）

`1052` 已经是协议参数，只差模型。建议：

| 通道 | 系数 | 默认 | 说明 |
| :--- | :--- | ---: | :--- |
| 太阳 | `1 - cover_solar_block` | 0.95 → 只剩 5% | 不透光盖 |
| 蒸发 | `cover_evap_factor` | 0.05 | 覆盖后蒸发基本停止 |
| 对流/长波 | `cover_ua_factor` | 0.30 | 盖体导热+空气层 |
| 降雨 | `cover_rain_block` | 1.0（完全挡住） | 盖面排水 |
| 土壤 | `cover_soil_factor` | 1.0 | 盖不影响池壁，保持 |

这些系数没有实测数据，先给工程默认值，`covered=1` 时在日志/指标里标"低置信"。不做这项也能满足两条需求，但它消除一个死参数，工作量很小（约 0.5 人日），建议同期。

### 3.5 参数与默认值

| 参数 | 默认 | 适用 | 说明 |
| :--- | ---: | :--- | :--- |
| `solar_absorptivity` | 0.90 | 室外 | 水面短波吸收率 |
| `wind_shelter` | 1.00 | 室外 | 10 m 风速→水面风速的遮挡系数；建议室外池 0.5~0.8 |
| `wind_indoor_ms` | 0.10 | 室内 | 室内空气流速 |
| `cloud_frac` | 0.30 | 室外 | 协议没有云量；保持报告口径 |
| `t_soil_c` | 20.0 | 室外 | 固定 20 ℃（Q7=A），不做慢滤波；室内用室温 |
| `indoor_room_temp_c` | 27.0 | 室内 | 无室温传感器时的默认值 |
| `indoor_rh` | 0.60 | 室内 | 无室内湿度传感器时的默认值 |
| `t_wall_offset_k` | 0.0 | 室内 | 壁面温度相对室温的偏移 |
| `indoor_solar_fraction` | 0.0 | 室内 | 阳光房透光比例，0=无日照 |
| `cover_solar_block` | 0.95 | 有盖 | 遮光比例 |
| `cover_evap_factor` | 0.05 | 有盖 | 蒸发残留比例 |
| `cover_ua_factor` | 0.30 | 有盖 | 对流/长波残留比例 |

### 3.6 API 与返回结构

**建议**：保留 `loss_q()` 的位置参数顺序，新增 keyword-only 参数，保证旧调用不改也能跑：

```python
def loss_q(t_water, t_env, rh, wind_ms, area_m2, depth_m, k_loss=1.0,
           *, solar_w_m2=0.0, installation=INSTALL_OUTDOOR, covered=0,
           cloud_frac=CLOUD_FRAC_DEFAULT, rain_mm_h=RAIN_MM_H_DEFAULT,
           t_soil_c=T_SOIL_C_DEFAULT, wind_shelter=1.0,
           indoor_rh=INDOOR_RH_DEFAULT, indoor_wind_ms=WIND_INDOOR_MS,
           indoor_solar_fraction=0.0, t_wall_offset_k=0.0) -> float
```

新增：

```python
def loss_q_terms(..., installation=..., covered=...) -> dict:
    # {"conv","evap","rad","rain","soil",
    #  "loss_nominal","loss_pos","gain_neg","solar","net"}
```

- `loss_nominal = loss_pos + gain_neg`（带符号，k=1）；`loss_pos` 只含正失热，`gain_neg` 只含负项；
- `solar` 以正数返回"得热"，在净损失里作减项：`net = k_loss*loss_pos + gain_neg - solar`（可选 `+ q_bias`）；
- 所有函数保持纯函数，无状态、无日志。

### 3.7 `k_loss` 标定解耦

`estimate_k_loss()` 改为用 `loss_q_terms()`：

```
E_heat     = Σ 0.5(Q_i + Q_{i+1})·Δt
E_solar    = Σ 0.5(S_i + S_{i+1})·Δt
E_loss_pos = Σ 0.5(L_i + L_{i+1})·Δt      # L = loss_pos, k=1
E_meas     = C·(Tw_end - Tw_start)
k_raw      = (E_heat + E_solar - E_meas) / E_loss_pos
```

- 失败门槛先用 `E_loss_pos`（正失热 ≥50 Wh）、`|ΔT|≥0.1 ℃`；不要用 `E_loss_pos - E_solar`，否则晴天会被误判为"散热不足"。**这套门限只是 Phase 1 的最小改动**；§12 K2/K7 会把它升级为 `max(0.5 kWh, 3σ_E)` 与 `max(3σ_T, 5q, 0.05 K)`。
- `solar=0` 时与旧公式逐位一致。
- 如果 `E_loss_pos` 接近 0（水温≈环温），或 `E_loss_pos < 0.2·|gain_neg|`（净得热），跳过，不引入新分支。

### 3.8 数值自检（写进单测）

| 检查 | 期望 |
| :--- | :--- |
| 室外 28/20/RH0.7/风1，solar=0，k=1 | 5.731 kW（分通道 1.520/0.920/1.388/0/1.902） |
| 室内 28/27/RH0.6/风0.1/土壤27，k=1 | 1.450 kW（0.122/0.454/0.637/0/0.238） |
| 室外同气温 28/27/RH0.6/风1/土壤27 | 1.769 kW |
| GHI 300/500/800，A=20，α=0.9 | 5.4/9.0/14.4 kW |
| 20 mm/h、Ta15/RH70（Twb≈11.6）、Tw28 | 约 7.6 kW |
| `k` 从 0.5 改到 1.5，solar 项 | 不变 |

---

## 4. 算法侧接线（`AIpump/control.py`）

### 4.1 调用点清单

| 函数 | 行号 | 现在 | 改为 |
| :--- | :--- | :--- | :--- |
| `simulate_full_power_heating` | `285-287` | `loss_q(..., rain=env)` | 传 `solar_w_m2=env["solar_w_m2"]`、`installation=settings["installation"]`、`covered=settings["covered"]`；用 `loss_q_terms` 取 `loss_pos/gain_neg/solar` |
| `estimate_k_loss` | `543-548` | 两次 `loss_q` | 用 `loss_q_terms`，分别累加 `E_loss/E_solar`；采样里要有 solar |
| `_build_model_tables` | `651-660` | `loss_q(..., rain=env)` | 每阶段预建 `loss_pos_row`、`gain_neg_row` 和标量 `solar_w`；**不要把 solar 乘进 loss_row** |
| `simulate_plan` | `688-695` | `loss_q(..., rain=weather)` | 同步用 nominal + solar |
| `make_sample` | `346-352` | 无 solar | 加 `solar_w_m2`；`installation` 从 `settings` 传入，不放进采样 |

### 4.2 DP 状态推进

`_simulate_stage`（`control.py:607-633`）当前：

```
t = t + (q - k_loss * ql) * sub_h * 3600 / cap
```

若采用 §12 K1 的 `loss_pos/gain_neg` 拆分，改为：

```
t = t + (q - k_loss * loss_pos + gain_neg + solar_w) * sub_h * 3600 / cap
```

`loss_pos`/`gain_neg` 都按阶段预建网格；`solar_w` 只与阶段/时刻有关，与水温无关，所以按阶段存一个标量即可，不用建 61 点网格。这样：
- 不会重复乘 `k_loss`；
- 晴天正午 `solar > k·loss` 时，DP 能看到"即使 0 Hz 水温也会升"，对 `27 Hz` 最小频率的依赖降低；
- 夜间 `solar=0` 时退化为旧公式。

### 4.3 满频外推与可行性

`simulate_full_power_heating()` 的停止条件是 `net_w <= 0`（`:292-296`）。加入 solar 并按 §12 K1 拆分后：

```
net_w = heat_w - k_loss*loss_pos_w + gain_neg_w + solar_w
```

- 晴朗白天，即使环境温度高于目标、`heat=0`，`net>0` 也会继续升温 —— 这是物理正确的；
- 夜间/无日照仍按旧逻辑判"平衡点"；
- `gain_neg_w` 在水温低于环温时是主要项，不能被 `k_loss` 缩放；
- `fastest_heating_hours()`/`plan_time_budget()` 自动继承，不需要改签名。

### 4.4 settings / trace

`read_and_check_settings()`（`:184-211`）增加：

- `installation`（0 户外 / 1 室内）；
- `covered`（已有，透传）；
- `solar_absorptivity`、`wind_shelter`、`t_soil_c` 等模型参数（可放常量或 settings）。

`TRACE_COLS`（`:1075-1079`）建议增加诊断列：`solar_w_m2`、`q_loss_pos_w`、`q_gain_neg_w`、`q_solar_w`、`installation`、`inst_confidence`。这些列只进 trace/CSV，不改协议。

---

## 5. 室内/室外辨识

### 5.1 来源与优先级（按 2026-11-30 确认）

| 方案 | 做法 | 用途 | 状态 |
| :--- | :--- | :--- | :--- |
| A | 协议新增 `1054 安装环境` | 产品人工配置 | **不采用**：协议不变 |
| B | YAML/适配器参数 `installation` | MIL 真值/调试、离线复核 | 保留 |
| C | 复用 `1052` 的 bit1（盖=bit0，室内=bit1） | — | **不采用**：改既有寄存器语义 |
| **D** | 自动辨识（§5.2） | **产品唯一来源** | **必须实现** |

**结论**：产品侧没有人工开关，自动辨识必须能独立工作；MIL 用 B 生成 ground truth，比较辨识结果与真值。没有 1054，意味着"识别错了"不能靠用户改设置兜底，所以 §5.2 的置信度、滞回和"识别前不做永久停机"是硬要求，不是可选项。

### 5.2 自动辨识（优先级 2，`installation="auto"`）

**目标**：不是"用天气猜室内外"，而是"用实测能量平衡判断哪套模型更解释数据"。

#### 输入

每个 1 h 采样：`Tw、T_hp_env、T_pool_env、RH、wind、rain、GHI、freq`。

- `T_hp_env = 1206`（HP 性能表用，室外机环境）；
- `T_pool_env`：室外 = 1206 / 预报；室内 = `1206 + 5 K`（长期代理，见 §5.3）；
- 模型制热 `Q = pump.heat_q(T_hp_env, RH, Tw, freq)`；两个候选模型的池边散热分别用各自的 `T_pool_env`；
- 水体热容 `C`。

#### 残差

对区间 `[i, i+1]`（用 `i+1` 的实际频率，和 `estimate_k_loss` 一致）：

```
r_i = C·(Tw_{i+1} - Tw_i) - 0.5·(Q_i + Q_{i+1})·Δt
```

在候选模型 `m` 下：

```
r_i ≈ -k_m·L_{m,i} + α·S_i + b
```

- `L_{m,i}`：候选模型的 nominal 失热（k=1）；
- `S_i`：太阳得热（室内候选为 `α·GHI·A·f_sunroom`，默认 0）；
- `b`：截距，用来吸收 `pump.heat_q` 的系统偏差（报告 §3.2 的 -15%~+13%）。

#### 候选模型

| 候选 | 风 | 雨 | 日照 | 长波 | 土壤 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `M_out` | `shelter·wind` | `rain` | `α·GHI·A` | 天空温度 | 20 ℃/滤波 |
| `M_in` | `0.1 m/s` | 0 | `0`（或阳光房比例） | 壁面=室温 | 室温 |

#### 判据

1. **样本门槛**：窗口 ≥24 h、有效区间 ≥8 个；`|ΔT| ≥ 0.05 ℃`；排除缺测；`freq=0` 的区间**可以纳入**（无制热输入，对辨识很有价值）。辨识用**独立缓冲**，不复用 `_calibrate()` 的 `freq>0` 过滤，否则夜间停机样本会被全部丢掉。
2. **拟合**：对每个候选做带截距的最小二乘，得到 `k_m、b_m、RMSE_m`；`k_m` 必须落在 [0.2, 5]。
3. **主判据**：`RMSE_best / RMSE_other ≤ 0.80`（即提升 ≥20%）。
4. **辅助判据**（防止两个模型都被截距吸收）：
   - 日照响应：白天 `GHI>50` 的区间，残差对 `GHI` 的偏相关系数；室外应显著 >0，室内应≈0；
   - 风响应：夜间有风速变化的区间，残差对 `wind` 的偏相关系数；室外 >0，室内≈0；
   - **不采用"气温偏差"信号**：`1206` 在室外机，室内 `T_pool_env=1206+5` 是派生量，不是独立证据。辨识只靠能量平衡残差对 GHI/风的响应，以及两套模型的拟合优度。
5. **防抖**：连续 2 次评估一致才切换；切换后锁存 72 h；每 120 h 切换 ≤1 次；证据不足时保持显式值，`confidence=0`。
6. **置信度**：`1 - RMSE_best/RMSE_other`，夹到 [0,1]；同时输出 `n_samples`、`k`、`b`，供报告引用。

#### 状态机

```
DEFAULT(显式值) --证据不足--> DEFAULT
DEFAULT --2 次一致且 RMSE 提升≥20%--> LATCHED(新模式, 72h)
LATCHED --72h 后重新评估--> DEFAULT
```

切换时写日志：`INST` 类别，记录 old/new、`k`、`b`、RMSE、样本数、置信度；并在 `state` 暴露，MIL 的 `summary.csv` 增加 `inst_switches`。

#### 为什么不只用"GHI>0 就是室外"

- 夜间没有 GHI，室外泳池也会被误判为室内；
- 阳光房/室内玻璃顶有日照，但风/雨/土壤仍是室内；
- 阴天/雨天 GHI 很低，室外也可能接近 0。
所以必须用"多信号 + 长时间 + 滞回"，而不是单点阈值。

#### 识别完成前的保护（关键）

- 前 24 h 或有效样本 <8 时，`installation` 保持先验 outdoor，但 **`decide_frequency` 不得因 outdoor 模型判不可行而进入永久 `mode=3`**；允许继续按满频/最低频加热，或把不可行判定推迟到辨识完成。
- 理由：室内池冬季启动，若按室外 5 ℃ 计算，散热 5.96 kW > 27 Hz 制热 4.24 kW，第一次判不可行就会触发 F-1 的永久停机；此时辨识还没拿到足够样本，永远恢复不了。
- 识别完成后再恢复正常可行性判据；暂缓/切换都要写 `INST` 日志和状态位，便于现场判断"是模型没识别出来，还是确实不可行"。

### 5.3 室内规划的数据源

| 项 | 室外 | 室内 |
| :--- | :--- | :--- |
| 规划用气温（池边） | 预报 `t_env` / 实测 1206 | `T_pool_env = 1206 + 5 K`，在视界内保持常数 |
| 规划用 RH | 预报 `rh` | `indoor_rh=0.60`（无室内湿度传感器） |
| 风/雨/日照 | 预报 | 固定 0.1 / 0 / 0 |
| 热泵性能环温 | 预报 / 实测 1206 | `T_hp_env = 1206`（分体机，室外机） |

**`1206` 在室外机已确认**。按 Q10=B，`+5 K` 作为**长期代理**，暂不加室温传感器。冬季室外 5 ℃ → 代理室温 10 ℃，仍可能低于真实室温 20~27 ℃，`k_loss` 会把这个偏差吸收掉。必须：
- 在 `state`/`summary.csv` 永久标记 `room_temp_source="proxy_1206_plus5"`，`installation_confidence` 相应降级；
- 报告中所有室内结论标注"基于 +5 K 代理"，不能当成实测室温结论；
- 若后续加室温传感器，只改 `T_pool_env` 来源，不动模型公式；这是唯一推荐的升级路径。

### 5.4 可观测性

- `state` 增加：`installation_mode`（0/1）、`installation_source`（default/config/auto）、`installation_confidence`、`solar_w_m2`、`q_loss_pos_w`、`q_gain_neg_w`、`q_solar_w`、`inst_switches`。
- MIL `columns` 增加同名映射；`summary.csv` 增加 `inst_mode_final`、`inst_switches`、`inst_confidence_final`。
- 曲线建议增加第 8 屏：分通道散热 + 太阳得热 + 安装模式（0/1）。

---

## 6. 被控对象与 MIL 数据

### 6.1 三条路径

| 方案 | 做法 | 能否闭环验证 5 路天气 | 代价 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| **A（已确认）** | Dymola 增加 `T_room_C`、`Q_solar_W`、`wind_ms`、`rain_mm_h`；池边散热改用 `T_room`，并实现与 `pool.loss_q_terms` 同构的通道；水箱方程加 `+Q_solar` | 能验证全部 5 路 + 室内/室外 | Modelica 源 + 重编译 + P0 辨识 + 61 用例重基线；3~5 Dymola 人日 | **产品/验收唯一路径** |
| B（仅预验证） | Python 集总热容 plant（与 `pool.loss_q_terms` 同构） | 能验证全部 5 路 + 室内/室外 | 2~3 人日 | 只用于 P1/P2 预验证，不作为验收 |
| C | 把 GHI 折算成等值环温写 CSV | 不能 | 低 | 不采用 |

**事实**：仓库里没有 `.mo` 源文件，FMU 无法在本仓库重编译。A 必须由 Dymola 侧交付新 FMU；新 FMU 未到位前，B 只能证明算法/接线正确，**不能替代 FMU 闭环验收**。

### 6.2 FMU 最小接口（建议）

| 端口 | 语义 | 室外 | 室内 |
| :--- | :--- | :--- | :--- |
| `Tamb_db_C` | HP 环境 | 1206 / 预报 | 1206（室外机） |
| `T_room_C`（新增） | 池边空气 | = `Tamb` | = `Tamb + 5 K` |
| `Q_solar_W`（新增） | 太阳得热 | `α·GHI·A` | 0（阳光房按比例） |
| `wind_ms`（确认） | 池面风速 | 实测/预报 | 0.1 |
| `rain_mm_h`（确认） | 降雨 | 实测/预报 | 0 |

详细散热通道还需要 `A_pool_m2` / `depth_m`（或 Modelica 常量），与算法配置一致；`UA_in` 作为总体系数或 `k_plant`。**新 FMU 的池边散热与算法同构，旧 FMU 的 `UA=400 W/K` 基线不再直接适用**；必须重跑 P0 参数辨识与 61 用例。为保留旧行为对照，可把 `k_plant` 校准到参考工况与旧 UA 一致，但这不是验收口径。

水箱方程：

```
C·dTw/dt = Q_HP + Q_solar - [k_plant·loss_pos + gain_neg]
```

其中 `loss_pos/gain_neg` 与 `pool.loss_q_terms` 的通道同构，输入 `T_room / RH / wind / rain / T_soil`；`k_plant` 是 plant 的真实失热系数（默认 1.0，失配测试可设 0.57 等）。

MIL 接线：

```yaml
inputs:
  Tamb_db_C: weather.Tamb_db_C
  T_room_C:  {src: weather.Tamb_db_C, offset: 5.0}   # 室内；室外 offset=0
  Q_solar_W: {src: weather.solar_w_m2, scale: 18.0}  # α=0.9 × A=20
  wind_ms:   weather.wind_ms
  rain_mm_h: weather.rain_mm_h
```

### 6.3 Python plant 的最小实现

- 状态：`Tw`；参数：`C=area·depth·ρ·cp`、`UA`、`alpha`、`wind_shelter`、`installation`。
- 每步：`C·dTw/dt = Q_HP(freq,Ta,RH,Tw) - Q_net_loss(Tw, weather)`；`Q_HP` 可复用 `pump.heat_q`（与算法同源）或一个简化 COP 表。
- **表误差隔离**：Python plant 用 `pump.heat_q` 与算法同源，目的是单独验证"散热模型 + 接线 + 辨识"；`pump` 表与 FMU 的 ±15% 偏差仍由 FMU 回归用例覆盖，不混进 T7 的辨识判据。
- 用途：
  1. 模型一致性测试：plant 与算法用同一 `pool` 模型、`k=1`、`alpha=0.9`，算法标定应收敛到 `k≈1`、辨识应恢复真实安装模式；
  2. 天气敏感性测试：GHI/风/雨阶跃，检查水温响应方向与量级；
  3. 室内/室外辨识测试：生成已知真值的数据，检查分类准确率与切换次数。
- 不作为产品模型交付；只作为 MIL 验证工具，放在 `algorithms/pool_plant.py` 或 `core/blocks/python_plant.py`。

### 6.4 `WeatherProvider` 透传

`core/weather_provider.py` 目前只认 `time / Tamb_db_C / RH / Tamb_wb_C / Tamb_pool_C`（`:22-36`），`get_weather()` 只返回 3 个键（`:62-66`）。需要：

- 识别并保留 `wind_ms`、`rain_mm_h`、`solar_w_m2`、可选 `cloud_frac`；
- `get_weather()` 返回这些键，缺列给默认值（风 1.0、雨 0、辐照 0、云 0.3）；
- `ConstantWeatherProvider` 同步支持；
- 列名大小写/前缀匹配沿用现有风格，并写进 README 数据契约。

否则即使 FMU 加了端口，`weather.solar_w_m2` 也取不到值。

### 6.5 数据文件

| 文件 | 改动 |
| :--- | :--- |
| `data/weather_aipump.csv` | 保持无 `solar_w_m2` 列 → 旧用例行为不变 |
| 新增 `data/weather_sunny.csv` | 室外晴天：GHI 0~800 日循环、风 1、雨 0、Ta 20~28 |
| 新增 `data/weather_rain.csv` | 室外雨天：雨 0/5/20 mm/h、GHI 低、RH 高 |
| 新增 `data/weather_indoor.csv` | 室内：Ta=27、RH=60、wind=0.1、rain=0、solar=0 |
| 新增 `data/weather_indoor_sunroom.csv` | 室内阳光房：solar 为室外的 30% |
| `data/weather_w*.csv` | 保持不变；新用例按需复制并加列 |

---

## 7. 文件级改动清单

| 文件 | 位置 | 改动 | 风险 |
| :--- | :--- | :--- | :--- |
| `AIpump/pool.py` | `:33-46` 常量、`:58-103` `loss_q`、`:106-129` `loss_q_terms` | 加 solar/installation/cover/wet_bulb；拆分 nominal 与 solar；RH 断言 | 低；纯函数，易单测 |
| `AIpump/control.py` | `:214-234`、`:267-299`、`:346-352`、`:514-575`、`:607-668`、`:669-707`、`:1075-1079` | 5 处调用传 solar/installation/cover；DP nominal+solar；标定解耦；trace 列 | 中；DP 表结构改动需回归 |
| `AIpump/link.py` | `:81-91`、`:436-475`、`:505-509`、`:550-579` | 不加 1054；1206 量程与制热表域分离；settings 透传 | 中；改校验范围影响 fail-fast 语义 |
| `algorithms/aipump_controller.py` | `:116-260` 参数、`:214-222` settings、`:389-486` step、`:488-515` domain、`:533-546` sample、`:579-617` plan、`:619-666` 天气、`:668-683` 电价 | 新参数；`_record_sample` 加 solar；室内 forecast；辨识调用；state 输出 | 中；参数多，需默认值保持回归 |
| 新增 `AIpump/pool_installation.py` | — | 纯函数辨识：`fit_candidate`、`classify`、`update_state`；无 I/O。`control.py` 用同目录 `import pool_installation`；适配器 `_load_aipump_control` 需把该模块加入 `_FLAT_MODULES` 清理列表，避免与工程内同名模块冲突 | 低；可单测 |
| `core/weather_provider.py` | `:22-36`、`:52-67`、`:72-81` | 透传 wind/rain/solar/cloud | 低 |
| `config/simulation_config_aipump.yaml` | `blocks.algo.params`、`blocks.plant.inputs`、`columns`、`state` | 新参数；可选 `Q_solar_W` 接线 `{src: weather.solar_w_m2, scale: 18.0}`；诊断列 | 低；默认不启用 |
| 新增 `config/simulation_config_aipump_indoor.yaml` | — | 室内演示配置 | 低 |
| `tests/run_aipump_sweep.py` | `:61-205` 用例、`:270-360` 指标、`:430-560` 探针 | T7 用例；solar/loss/inst 指标；辨识准确率探针 | 中；summary 结构变化需同步报告 |
| `tests/smoke_test.py` | — | 新增 6~10 项模型/辨识检查 | 低 |
| `AIpump_MIL_Test_Report.md` | §1 第 7 条、§6.2、§8 | 更新"无日照"限定；补新用例与差异表 | 文档 |
| `README.md` | 数据契约、参数表、FMU/plant 说明 | 新增列/参数/限制 | 文档 |

---

## 8. 测试计划

### 8.1 单元测试（不跑闭环，秒级）

| ID | 检查 | 期望 |
| :--- | :--- | :--- |
| U1 | 室外 28/20/RH0.7/风1、solar=0、k=1 分通道 | 1.520/0.920/1.388/0/1.902 kW，总 5.731 kW |
| U2 | 室内 28/27/RH0.6/风0.1/土壤27 | 1.450 kW（±1%） |
| U3 | GHI 0/300/800，k=0.5/1.5 | 净损失单调降；solar 项不随 k 变 |
| U4 | 20 mm/h、Ta15/RH70、Tw28 | 雨冷 7.6 kW（±5%）；旧模型 6.0 kW |
| U5 | RH 传 70.0 / -0.1 / 1.1 | 抛 `ValueError`，不静默反号 |
| U6 | 旧签名 `loss_q(..., k_loss)`、solar=0、installation=outdoor | 与当前实现逐位一致（含 `loss_q_terms`） |
| U7 | `wet_bulb(15,0.7)` | ≈11.6 ℃（±0.5） |
| U8 | 保温盖：太阳 5%、蒸发 5%、雨 0 | 各通道按系数缩放 |
| U9 | 辨识合成数据：室内/室外各 120 h | 48 h 后正确率 ≥90%；切换 ≤1 次 |
| U10 | 辨识无证据：夜间、恒温、无风无雨无日照 | 不切换，`confidence=0` |

k_loss 专项测试见 §12.4 的 K-T1~K-T10，不再在这里重复。

### 8.2 闭环用例（新增 T7，120 h）

| ID | 场景 | 期望 |
| :--- | :--- | :--- |
| s1_outdoor_sunny | 室外晴天 GHI 0~800，风 1，雨 0，20→28 ℃ | 到温时间比 `n1` 短；计划电费下降；无超温 |
| s2_outdoor_night | GHI=0，其余同 `n1` | 与 `n1` 逐位一致（或仅 `m3_rain20` 类差异） |
| s3_outdoor_rain | 雨 20 mm/h，Ta 20，RH 80 | 散热增加，到温时间变长；与旧 `m3_rain20` 差异可解释 |
| s4_outdoor_wind | 风 0/1/8 m/s，其余同 `n1` | 损失/到温时间单调 |
| s5_indoor_constant | 27 ℃/RH60/风0.1/雨0/GHI0，`installation=indoor` | 到温明显快于室外同温；`k` 稳定；无 `mode=3` |
| s6_indoor_misconfig | 同 s5，但 `installation=outdoor`、`auto=on` | ≤48 h 识别为 indoor；不误判不可行；记录切换 |
| s7_outdoor_misconfig | 室外晴天，`installation=indoor`、`auto=on` | 识别为 outdoor（日照/风信号） |
| s8_indoor_night_start | 室内夜间启动，GHI=0 | 不切换，`confidence=0`；显式值生效 |
| s9_hysteresis | s6 延长到 120 h | 切换 ≤1 次，无来回抖动 |
| s10_indoor_sunroom | 室内 + 30% 透光 | 仍判 indoor；solar 按 30% 计 |
| s11_indoor_low_room | 室内 15 ℃ | 不触发 `FAULT_SENSOR`（量程修正后）；正常规划 |
| s12_regression | 61 个旧用例（旧 FMU + 新项关闭） | 除 `m3_rain20` 外逐位一致；新 FMU 另立基线，不逐位比较 |

**载体约定**：Phase 3 新 FMU 到位前，s1/s3/s4/s7/s10 在 Python plant 上跑；s5/s6/s8/s9/s11 也建议在 Python plant 上跑，因为旧 FMU 的水箱散热只有 `UA_in·(Tw-Tamb)`，与算法室内模型的通道结构不同，会让 `k_loss` 再次充当"模型误差吸收器"。Phase 3 新 FMU 到位后，**T7 全部在 FMU 上重跑**；新 FMU 与算法同构，`k_loss` 应能收敛到 `k_plant`。旧 61 用例也必须在新 FMU 上重基线（plant 已变，旧数字不再可比）。

### 8.3 验收命令

```bash
# 单元 + 框架自检（扩展 smoke_test）
python tests/smoke_test.py

# 只跑模型/辨识探针
python tests/run_aipump_sweep.py --probes-only

# T7 新用例
python tests/run_aipump_sweep.py --only s1_outdoor_sunny,s5_indoor_constant,s6_indoor_misconfig --plot

# 全量回归（61 + T7）
python tests/run_aipump_sweep.py --plot
```

**注意**：`--only` 会重写 `summary.csv`（报告 §8 工具链提示）；跑完单点后要重跑全量或从 `metrics.json` 重建。

---

## 9. 分阶段与工作量

| 阶段 | 内容 | 交付 | 人日 | 依赖 | 状态 |
| :--- | :--- | :--- | ---: | :--- | :--- |
| P0 | 启动会：确认 D1~D8 与 KQ1~KQ6 无异议 | 本文 v4 + 开工单 | 0.5 | 产品/算法 | ✅ |
| P1 | `pool.py` 模型 + `control.py` 接线 + 单元测试 | U1~U8 通过；旧用例逐位一致 | 1.5~2 | 无 | ✅ |
| P1b | k_loss 重构：K1~K6（12 h 窗口、q_bias、C 辨识、置信度、可行性） + K-T1~K-T7 | 有效步 ≥30%；k 置信度/陈旧告警；§7.1 不复现 | 2~2.5 | P1 | ✅ |
| P2 | Python plant + 新 CSV + T7 用例 + 自动辨识 | U9/U10、s1~s12 通过 | 2~3 | P1、P1b | ✅ |
| P3 | FMU 增加 `T_room_C + Q_solar_W + wind_ms + rain_mm_h`，实现同构散热通道并重编译（外部） | 新 FMU + P0 重辨识 + 61 用例重基线 + T7 闭环 | 3~5（Dymola） | 模型源 | ⬜ 未开始 |
| P4 | 报告/README/回归差异表 | 报告 v3 | 1 | P1~P3 | 🟡 报告与 README 已更新，回归表待 P3 |

**关键路径**：P1 → P1b → P2；P3 与 P2 并行。若 P3 延后，P2 的 Python plant 只能证明算法/接线正确，**不能替代 FMU 闭环验收**；报告中必须写明"FMU 未含新端口，日照/风/雨/室内闭环仅在 Python plant 上验证"。总量约 **9~13 人日**（不含 Dymola 侧）。

---

## 10. 风险与对策

| 风险 | 影响 | 对策 |
| :--- | :--- | :--- |
| `α` 与 `k_loss` 共线 | 晴天/夜间标定互相抵消 | 昼夜分层；默认 `α=0.9`；有条件时做 `(k, α)` 双参数最小二乘 |
| `pump.heat_q` 表误差 ±15% | 辨识把表误差当安装差异 | 回归加截距 `b`；用残差与 GHI/风的**偏相关**，不只看绝对 RMSE |
| 室内 RH/温度无传感器 | 室内模型误差 3~5 K | `+5 K` 长期代理 + `confidence=low`；报告中标注假设；唯一升级路径是加室温传感器 |
| `1206` 装在室外机 | `+5 K` 代理在冬季可能把 5 ℃ 当 10 ℃，真实室温 20~27 ℃ | 明确标注 `room_temp_source`；k_loss 吸收偏差；报告中限定；不要当成实测室温结论 |
| FMU 与算法散热模型重复实现 | Modelica 与 Python 系数漂移，闭环对不上 | 用同一组系数/同一份参考实现；P0 做 `pool` vs FMU 的分通道对比；版本化参数 |
| 新 FMU 改变 plant | 旧 61 用例数字失效 | P0 重辨识 + 61 用例重基线；报告 v3 明确"plant 已变，旧数字不可直接比较" |
| FMU 重编译延期 | 闭环不能验证风/雨/日照 | P3 是验收路径；延期时 Python plant 只做预验证，报告中写明限制 |
| 无 1054，室内池冬季启动被误判 | 按室外 5 ℃ 算 5.96 kW > 27 Hz 4.24 kW → 永久停机 | 先验 outdoor + 识别前 24 h 暂缓不可行判定（§5.2）；k_loss 置信区间（§12 K6） |
| 旧用例行为变化 | 回归失败、报告数字失效 | 新项默认关闭（solar=0、outdoor、固定土壤、无盖）；`m3_rain20` 单独重基线 |
| 保温盖系数无实测 | 有盖工况误差大 | 默认值 + 低置信标记；后续用实测标定 |
| 自动辨识误切换 | 室内被当室外 → 误判不可行 | 滞回 + 锁存 + 置信度；显式优先；切换写日志/状态位 |

---

## 11. 决策记录（已确认，2026-11-30）

| # | 结论 |
| :--- | :--- |
| D1 | FMU 走 A：增加 `T_room_C`、`Q_solar_W`、`wind_ms`、`rain_mm_h`，重编译 |
| D2 | 不新增 `1054`；室内/室外由模型自动辨识；显式参数只用于 MIL |
| D3 | `1206` 在室外机；室内池边空气**长期**取 `1206+5 K`，RH 60%，标低置信 |
| D4 | `installation` 默认 `auto`；识别完成前不做永久停机 |
| D5 | 保温盖 `1052` 纳入 |
| D6 | k_loss（§12.7）：12 h 窗口、加 `q_bias`、预热辨识 C、不拟合 η、生产 strict+故障码、可行性 `k+2se`+0.3 K |
| D7 | Q6：接受 `m3_rain20` 重基线；雨温=湿球温度 |
| D8 | Q7 室外土壤固定 20 ℃；Q9 FMU 加 `wind_ms/rain_mm_h`；Q10 `+5 K` 作为长期代理 |

**无待确认项**。用户已于 2026-11-30 确认"开工"，实施进度见 §13。

---

## 12. k_loss 现状缺陷与修改方案

> 本节回答用户 2026-11-30 的追加要求："确认当前 k_loss 方法存在的缺陷以及修改方案"。结论：**k_loss 的问题不只是"窗口太短/门限太粗"，而是"用 1 个自由度去拟合 5 个通道 + 一个结构性偏置"**。只调参解决不了；必须同时改结构、估计器和决策用法。k_loss 是失热通道进入决策的唯一换算系数；solar 虽然不乘 k，但标定公式必须把它单列（§3.7），否则 k 会把日照吸进去。

### 12.1 当前实现（事实）

| 项 | 现状 | 位置 |
| :--- | :--- | :--- |
| 窗口 | 最近 **1 h**（1 h 控制步下正好 2 个采样） | `control.py:145`、`:502-512` |
| 积分 | 梯形，每个区间用 `b["freq"]` 作为整个区间的频率 | `control.py:539-548` |
| 能量平衡 | `C·ΔT = E_heat - k·E_loss`，`k_raw=(E_heat-E_meas)/E_loss` | `control.py:550-575` |
| 门限 | `|ΔT| ≥ 0.1 ℃`；名义散热 `≥ 50 Wh`；`k_raw > 0`；`k ∈ [0.2, 5]` | `control.py:145-152`、`:565-575` |
| 平滑 | `k_new = 0.7·k_raw + 0.3·k_old` | `control.py:152`、`:574` |
| 适配器 | 额外跳过 `freq ≤ 0` 的窗口；异常时沿用旧值（`strict=False`） | `aipump_controller.py:547-577` |
| 使用位置 | DP 的 `loss_table`、满频可行性、`fastest_hours`、计划电费 | `control.py:635-668`、`:709-780`、`:267-299` |

**事实**：k_loss 是"算法散热模型"与"真实被控对象"之间唯一的换算系数。它一旦偏，DP、可行性、到温时间、节能率全部一起偏；报告 §7.1 的 1.0 → 1.151 单窗口跳变就是实例。

### 12.2 缺陷清单（D1~D12）

| # | 缺陷 | 证据/数字 | 后果 |
| :--- | :--- | :--- | :--- |
| **D1** | **单自由度乘 5 个通道，模型有效 UA 随工况变化，k 不是常数** | 20 m²/1.5 m：Tw21/Ta20/RH0.7/w1 → 1385 W/K，匹配 FMU `UA=400 W/K` 需 `k=0.289`；Tw28/Ta20 → 716 W/K，需 `k=0.558`；Tw28/Ta27 → 3433 W/K，需 `k=0.117`；室内 28/27/RH0.6/w0.1/土壤27 → 1450 W/K，需 `k=0.276`。**同一 k=0.57 在 Tw21/Ta20 高估 2.0 倍，在 Tw28/Ta27 高估 4.9 倍。** | 低 ΔT、高环温时必然标不上；`k=0.117` 低于 `K_LOSS_MIN=0.2`，钳位后仍高估 70% |
| **D2** | **1 h/2 个采样，信号被量化和噪声淹没** | 0.1 ℃ 门限；水温量化 0.01 ℃、噪声 σ=0.05 ℃（m5_noise）；n1 有效步占比仅 **3.1%**；m5_noise 标到 **0.246**（无噪声 0.573） | 标定大多被跳过；偶发成功的窗口本身误差很大 |
| **D3** | **选择偏差：只有高 ΔT 窗口能通过** | 预热 60 min 满频 90 Hz；标定只在 `|ΔT|≥0.1` 的窗口成功；DP 长期跑 27 Hz（n1 到温 60.8 h，27 Hz 为主） | k 在"非工作点"标定，却在 27 Hz 工况使用；低负载时永远标不上 |
| **D4** | **热泵表 ±15% 误差被 k 吸收** | 报告 §3.2：27 Hz 功率均值偏差 **−25.2%**，100 Hz **+12.8%**；全频段 P 偏差 **−35.7%~+20.1%**，Q 偏差 **−15.1%~+7.0%** | k 随频率漂移；同一物理池子在不同频率下得到不同 k |
| **D5** | **几何/热容错误被 k 吸收** | m2_small（4 m²×0.6 m，填小 12.5 倍）k 恒为 **1.0**；m2_large（100 m²×2 m）1 h 放弃；报告 F-8 | C 与 k 不可分辨；把"参数填错"伪装成"散热系数" |
| **D6** | **缺失物理（solar/installation/风/雨/盖）被 k 吸收** | §7.1 单窗口把 k 从 1.0 顶到 **1.151**；e7_init15 标到 **2.53**（真值约 0.57）；e3_env30 `k_raw` 为 **−0.158 ~ −0.334** | k 变成"万能补丁"，晴天/夜间/室内外互相抵消 |
| **D7** | **负值/越界处理掩盖模型错误** | `k_raw <= 0` 直接 fail；`k>5` 钳到 5；§7.1 原始 `k_raw` 5.96/7.67/22.3；k=5 相对真值 0.57 高估 **8.8 倍** | 失败时要么停机，要么用 5 继续规划；两种都错 |
| **D8** | **0.7/0.3 平滑 + 无异常值剔除，单个坏窗口可翻转可行性** | §7.1：1.0 → 1.151，临界值 **1.086**，只超出 0.06；判据线与模型平衡点只差 0.1~0.2 ℃ | 一次坏窗口就把"可行"变成"永久停机"（F-1） |
| **D9** | **可行性直接用点估计 k，没有置信区间** | 判据 `full_power_end_temp < target - tolerance`；`tolerance = max(0.05·gap, 0.1)`；§7.1 临界 k=1.086 | k 的 ±10% 误差就能翻转结论；且停机不可逆 |
| **D10** | **静默回退口径不一致** | 原程序 `estimate_k_loss` 失败即 `link.fail`（`control.py:565-575`）；适配器 catch 后沿用旧值（`aipump_controller.py:571-577`）；m2_small k 永远 1.0 | MIL 的"有效步 3.1%"不代表产品行为；产品可能直接退出，MIL 却继续跑 |
| **D11** | **门限不自洽，且丢掉了最有信息量的 0 Hz 样本** | 30 m³ 热容 34.7 kWh/K：0.1 ℃ = **3.47 kWh**；50 Wh 只相当于 **0.0014 ℃**；适配器排除 `freq≤0`（`aipump_controller.py:556-560`），而停机段 `Q=0` 正是纯散热信息 | 名义散热门槛几乎不起作用；夜间/停机段被浪费，有效样本更少 |
| **D12** | **温度源/频率对不齐** | `t_water` 取 1200 **进水温度**（`link.py:100`、`read_frame`），不是池体平均；30 m³ 池、常见循环流量 5 m³/h 时周转约 6 h；1 h 窗口用进水温度代表池体；`b["freq"]` 假设整个区间频率不变；适配器用命令而不是 1238 实际频率 | 传感器/水力动态被当成散热；频率变化/压缩机爬坡时热量积分错 |

**补充（Tw < Ta）**：当水温低于环温（e7_init15、e3_env30 的大部分时间），`loss_q` 返回**负值（净得热）**，但代码仍按"失热"公式反解。`k_raw=(E_heat-E_meas)/E_loss` 的分子分母同时变号，k 失去物理意义；e3_env30 的负 `k_raw`、e7_init15 的 2.53 都是这个机制。**标定必须区分"失热窗口"和"得热窗口"**，或者只对正失热通道做缩放。

### 12.3 根因分层

| 层 | 根因 | 对应缺陷 |
| :--- | :--- | :--- |
| 模型结构（主因） | 单 k 乘 5 通道；solar/室内外/盖缺失；得失热同号处理 | D1、D6、D12 补充 |
| 估计器 | 1 h/2 样本；门限与噪声同量级；选择偏差；无置信度 | D2、D3、D8、D11 |
| 数据/参数 | C、热泵表、进水温度、指令频率 | D4、D5、D12 |
| 决策用法 | 点估计直接判可行；停不可逆；无滞回/置信区间 | D7、D9 |
| 测试口径 | 生产 fail-fast vs MIL keep-last | D10 |

### 12.4 修改方案（K1~K9）

#### K1 结构：k 只乘失热，得热不缩放；solar 单列

```python
terms = pool.loss_q_terms(...)
loss_pos = sum(max(q, 0.0) for q in (conv, evap, rad, rain, soil))
gain_neg = sum(min(q, 0.0) for q in (conv, evap, rad, rain, soil))
net = k_loss * loss_pos + gain_neg - solar
```

- `k_loss` 只作用于**正失热**；水温低于环温时，对流/辐射变成得热，不被 k 放大。
- 加 `q_bias`（W）吸收结构性偏置（已确认）：`net = k*loss_pos + gain_neg - solar + q_bias`；`|q_bias| ≤ 0.2·mean(loss_pos)`，越界告警。
- 不把 `solar` 放进 `k` 的括号（§1.5）。
- 若加了 `q_bias` 后残差仍随 ΔT 系统漂移，再考虑 `k_surface`（对流/蒸发/长波）与 `k_soil`（池壁）两个系数；但先用 `q_bias` + 残差白噪声检验，不要一上来加参数。

#### K2 估计器：窗口最小二乘，不是 1 h 差分

对窗口内所有有效区间：

```
C·ΔT_i = E_heat_i + E_solar_i - k·E_loss_i + b·Δt_i
```

- `E_loss_i` 用 `loss_pos`（k=1）；
- 未知量 `k`、`b`（W，热表偏置）；`b` 有界；
- 最小二乘解 `[k,b]`，输出 `k_se`、残差 RMSE、`n`、`span_h`、`ΣE_loss`。
- 窗口：滚动 **12 h（已确认）**，至少 6 个有效区间；样本足够后再评估 24 h；`ΣE_loss ≥ 1 kWh`；`std(E_loss)/mean(E_loss) ≥ 0.1`（有激励）；`|b| ≤ 0.2·mean(E_heat/Δt)`。
- 有效区间：`freq ≥ 0`（**包含 0 Hz**）；`|ΔT| ≥ max(3σ_T, 5q, 0.05 K)`；排除盖/雨/频率切换跨区间。
- **净得热窗口不参与 k**：若 `loss_pos < 0.2·|gain_neg|`，该窗口判为"环境在加热水池"，`k` 没有可辨识的失热对象；跳过，或改用单独的得热模型。这条直接拦住 e7_init15/e3_env30 的 `k=2.53` / 负 `k_raw`。
- 鲁棒：Huber 或 10% 截尾；`k_raw` 越界不进更新，不用 clamp 后的值参与平滑。

#### K3 分层：夜间标 k，白天标 α，室内 α=0

- 夜间/无日照窗口（`GHI < 20 W/m²`）只用于 `k`；
- 白天窗口（`GHI > 50`）用于 `α`（固定 `k` 或联合 `(k,α)`）；
- 室内：`α=0`、`rain=0`、`wind=0.1`，只用室温；
- 雨天/盖状态切换的窗口单独标记，默认不参与 `k`（除非模型已含对应项）。

#### K4 容量/几何：先辨识 C，再谈 k

- 预热满频段（60 min）用已知热量与 ΔT 反解 `C_warm`，与 `area·depth·ρ·cp` 比较（已确认走 A）；
- 比值在 [0.5, 2] 外用 `FAULT_CONFIG`/告警，并用 `C_warm` 参与标定与 DP（或拒绝启动）；
- 联合拟合 `(C, k)` 作为后续增强，不在本次范围；不要让几何错误继续伪装成 k；
- 这条直接覆盖 F-8/m2_small/m2_large。

#### K5 更新：置信度、异常值、速率限制、陈旧告警

- 只在 `k_se/k ≤ 0.3` 时采纳；
- 变化 >20% 需要连续 2 个窗口一致（差 ≤20%）才应用；
- 单步变化限制：`|k_new-k_old| ≤ 0.2·k_old`（或 Kalman 增益），替代裸 0.7/0.3；
- 24 h 无有效窗口：`k_stale=1`，沿用最后一次"有置信度"的 k，并告警；**不要静默用 1.0**；
- `state` 暴露 `k_conf`、`k_n`、`k_span_h`、`k_stale`、`k_raw`、`k_bias`。

#### K6 决策：用置信区间判可行，不用点估计

- 可行性用保守上界 `k_hi = k + 2·k_se`（失热更大），并留 `feasibility_margin_c = 0.3 K`（已确认）；
- 连续 **2 个控制周期** 判不可行才允许停机；单次不可行只记录/延后；
- 识别完成前（§5.2）不做永久停机；到温/预算用尽的恢复策略与 F-1 一起修；
- 这样 §7.1 的"单窗口 1.151 翻转"不会直接变成永久停机。

#### K7 数据质量

- 频率用 1238 实际运行频率，不用 5000 命令；记录 `freq_cmd`/`freq_run`；
- **不拟合 η（已确认）**：热表误差由 K2 的 `b` 截距吸收；若 `|b| > 0.2·mean(H)`，说明表误差过大，应回到 F-6 重拟合表，而不是继续用 k 补；报告中记录 `b` 的量级；
- `t_water` 用池体平均温度；只有 1200 进水温度时，加一阶混合/输运模型或明确标注偏差；
- 门限按传感器规格：`|ΔT| ≥ max(3σ_T, 5q, 0.05 K)`；`E_loss ≥ max(0.5 kWh, 3σ_E)`；
- 跨频率/盖/雨切换的区间要么拆开，要么用实际功率积分。

#### K8 生产/MIL 策略

- `calibration_policy: strict | keep_last | default`；
- 生产 `strict` + 故障码（已确认），MIL 默认 `keep_last`；
- 日志/报告必须写明用哪种策略；不得让适配器的 catch 掩盖生产的 fail-fast；
- `summary.csv` 增加 `k_conf_final`、`k_stale_hours`、`k_raw_last`、`k_bias_last`。

#### K9 测试与验收

| ID | 检查 | 判据 |
| :--- | :--- | :--- |
| K-T1 | 合成数据（已知 k、C、α，σ_T=0.05 K） | k 误差 ≤10%；C 误差 ≤10%；α 误差 ≤0.1 |
| K-T2 | 0 Hz 样本纳入 | n1 有效标定步占比从 3.1% 提到 ≥30% |
| K-T3 | 几何填错 12.5 倍 | C 被识别并告警；k 不被拉到 1.0/5.0 |
| K-T4 | 晴/夜切换 | 夜间 k 稳定（24 h 变化 ≤20%）；α 可辨识 |
| K-T5 | 室内误配室外 | 识别为 indoor 后 k 不钳位；无永久 mode=3 |
| K-T6 | 单个坏窗口 | k 单步变化 ≤20%；可行性不翻转 |
| K-T7 | 24 h 无有效窗口 | `k_stale=1` 告警；不使用 1.0 |
| K-T8 | §7.1 复现（5 ℃、ramp 120/720） | 不再出现 9 次重入；停机 ≤1 次或有恢复 |
| K-T9 | m5_noise | k 与无噪声差 ≤0.05 |
| K-T10 | 回归 | 旧用例一阶预测误差不劣于旧估计器；逐位回归仅限 `m3_rain20` |

### 12.5 与报告数据的对应

| 报告现象 | 当前原因 | 修改后目标 |
| :--- | :--- | :--- |
| n1 有效步 3.1% | 1 h 窗口 + 0.1 ℃ 门限 + 排除 0 Hz（D2/D3/D11） | ≥30% |
| m5_noise k=0.246 | 噪声/量化与门限同量级（D2） | 与无噪声差 ≤0.05 |
| e7_init15 k=2.53 | Tw<Ta 净得热仍按失热反解（D6 补充） | 跳过或按得热窗口处理；不误判不可行 |
| e3_env30 k_raw 负 | 同上 + 模型有效 UA 随 ΔT 变化（D1） | 不再出现负 k_raw；或明确"得热模型" |
| §7.1 1.0→1.151 | 单窗口 + 0.7/0.3 平滑 + 点估计判可行（D8/D9） | 单步 ≤20%；双周期判据；不永久停机 |
| m2_small k=1.0 | C 错误被 k 吸收，且失败静默（D5/D10） | 识别 C 并告警 |
| c1_r72 到温后停机 | k 与预算/F-1 耦合 | 不在本节范围，但 K6 的置信区间会降低误判概率 |

### 12.6 不推荐的修法

- **只调 `CALIBRATION_MIN_RISE_C` / `K_LOSS_MAX` / `CALIBRATION_SMOOTH_WEIGHT`**：门限放宽只会放进更多噪声；上限放宽会把 22.3 的 `k_raw` 当有效值；平滑加剧只会让 k 更慢地错。
- **失败就用 `k=1.0`**：对当前 FMU，k=1.0 高估散热约 1.8 倍（模型 5.73 kW vs 真实 3.2 kW），规划会过于保守；对 `m2_small` 则是隐性错误。
- **给风/雨/日照加"经验修正系数"代替标定**：没有实测支撑，等于把 k 的问题换成 5 个拍脑袋参数。
- **把 k 当"天气补偿"**：k 的物理含义是"模型失热系数"，不是"天气修正"；天气项必须显式进模型。

### 12.7 确认结果（k_loss 专项）

**已确认（2026-11-30）**

| # | 结论 |
| :--- | :--- |
| KQ1 | 窗口 **12 h**；样本足够后再评估 24 h |
| KQ2 | 加 `q_bias`（W），有界 |
| KQ3 | 预热辨识 C；比值 [0.5, 2] 外告警；C 与 k 解耦 |
| KQ4 | **不拟合 η**；热表误差由 `b` 截距吸收；`|b| > 20%` 回到 F-6 |
| KQ5 | 生产 `strict` + 故障码；MIL `keep_last` |
| KQ6 | 可行性 `k+2se` + 0.3 K margin；连续 2 个周期 |

以上为最终口径，不再作为待确认项；本次仍不动代码，等"开工"指令。

---

## 13. 实施记录（2026-11-30 开工）

### 13.1 落地清单

| 计划项 | 文件 | 状态 |
| :--- | :--- | :--- |
| §3 散热模型（五路天气 + 室内/室外 + 保温盖 + `loss_pos/gain_neg/solar`） | `AIpump/pool.py`（`wet_bulb_c`、`air_conditions`、`loss_q_terms`、`loss_q`） | ✅ |
| §4 算法接线（所有调用点带 solar/wind/rain，DP 能量式改新口径） | `AIpump/control.py`（`pool_air`、`pool_terms`、`net_loss_w`、`_simulate_stage`、`simulate_plan`） | ✅ |
| §5 室内/室外辨识 | `AIpump/pool_installation.py`（`collect_intervals`/`fit`/`classify`/`span_hours`）+ 适配器 `_identify` | ✅（协议无 1054，纯辨识） |
| §6.3 Python plant | `algorithms/pool_plant.py`（`PoolPlant`，与 `pool` 同构） | ✅ |
| §6.4 `WeatherProvider` 透传 | `core/weather_provider.py`（`wind_ms/rain_mm_h/solar_w_m2/cloud_frac`） | ✅ |
| §6.5 数据文件 | `data/weather_sunny.csv`、`weather_rain.csv`、`weather_indoor.csv`、`weather_indoor_sunroom.csv` | ✅ |
| §12.4 K1~K6 | `control._window_energies`/`_estimate_k_ls`/`estimate_k_loss`/`estimate_capacity`、`plan_frequencies(k_loss_se)`、适配器 `_calibrate`/`_check_capacity`/hold 逻辑 | ✅ |
| §7 F-14 RH 量纲 | `pool.loss_q_terms` 入口断言 0~1；`link.py` 物理量程与表格轴分离 | ✅ |
| §8 测试 | `tests/run_aipump_sweep.py`（T7 + `s12_regression`）、`tests/smoke_test.py`（19 项） | ✅ |
| P3 FMU 端口 | Dymola 侧 | ⬜ 未开始（外部依赖） |

### 13.2 与计划的偏差（需在验收时确认）

| # | 偏差 | 原因 | 影响 |
| :--- | :--- | :--- | :--- |
| E1 | 标定窗口回归**加了截距 `b`**，且 `b` 越界时直接判 `ok=false` | 没有截距时，通道结构与 FMU 的差异（FMU 只有 UA）会全部压进 `k`（实测把 `k` 标到 1.12~2.53）；有截距后能识别出"模型不适配"，但代价是**新 FMU 上 `k` 会长期停在初值** | 诚实但保守：`k` 不再乱跳，`feasibility` 改用 `k+2se+0.3 K` 兜底；`legacy` 口径保留给旧用例逐位对齐 |
| E2 | 辨识仅在"最近可用窗口"上做，**不做昼夜分层**（K3 的双参数 `(k, α)` 未做） | 计划已把双参数放到"可选增强"；本次单列 solar | 室内阳光房（`indoor_solar_fraction>0`）的 `k` 弱可辨识，但安装方式判定正确 |
| E3 | T7 用例数从计划 s1~s11 调整为 s1/s2/s3/s5/s6/s7/s8/s12（8 个） | s4/s9/s10/s11 与 s1/s5 的判据重复，被合并为 `s12_regression`（legacy 口径逐位回归） | 覆盖不变，机时下降 |
| E4 | 雨温用 Stull 湿球温度，`m3_rain20` 因此重基线 | D7 已确认 | 只影响含降雨用例 |
| E5 | `+5 K` 长期作为室内空气代理，辨识置信度固定不超过 0.5（单模型可辨识分支） | D3 已确认 | 报告中必须标注"室内空气温度为模型假设" |

### 13.3 已知残留问题

- **低散热工况下 `k` 弱可辨识**：`loss_pos` 只占制热量的 7%~10%（如室内 25 ℃ 池），1 h 窗口的离散/插值误差与 `L` 同量级，`k_se/k` 很大 → 标定频繁 `ok=false`。此时决策用的是初值与保守余量，不会误判不可行，但 `k` 不再收敛到真值。
- **FMU 未含新端口**：全部 FMU 用例（含 T1~T6 的 61 个）仍是"无日照/无风/无雨"工况；带天气的结论只来自 T7（Python plant）。P3 完成后需重做 P0 辨识与 61 用例重基线。
- **F-2（无制冷超温）在带日照工况下会更早出现**：`s1_outdoor_sunny` 实测超调 3.85 ℃（band 0.18），但按评审决定不在本次范围。

### 13.4 复测中发现并修复的两个缺陷

| # | 缺陷 | 现象 | 修复 |
| :--- | :--- | :--- | :--- |
| R1 | `pool_installation.collect_intervals` 没把 `solar_w_m2` 传进 `loss_q_terms` | 带日照的室外工况（`s1_outdoor_sunny`、`s7`）被辨识成 **indoor**（置信 0.5）：回归里丢掉日照得热项，室外假设必然失真 | 端点插值同时传 `solar_w_m2`；`s1` 由 indoor(0.5) 变为 **outdoor(0.9999)**，`k` 0.571（真值 0.57） |
| R2 | `window_ls` 的单窗口退化估计没有限速、且运行中期也允许 | `n2`/`w3` 在到温保持阶段用 1 个区间做点估计，把 `k` 从 1.0 拉到 **2.53**（与报告 F-4 的形态一致）；weather FMU 上 n1 被推到 3.57 | **已彻底删除**退化估计：区间 < 6 一律 `ok=false` 保留旧值；并把 `min|ΔT|` 降到 0.02 ℃ 让正常窗口有足够区间 |

两条都有回归用例：`tests/smoke_test.py::test_installation_keeps_solar`、
`test_k_loss_needs_enough_intervals`（自检 19 项）。

### 13.5 阶段 P3 半程：weather FMU 实测（2026-12-01）

`FMU_HP_Tank_RLF_weather.fmu`（7 端口，2026-11-20 生成）到位后，用它跑了 72 个用例
（`AIpump_MIL_Test_Report_v2.md`）。结论与待办：

| # | 事实 | 影响 | 待办 |
| :--- | :--- | :--- | :--- |
| V1 | FMU 与 `pool.py` 同结构、不同系数；单 `k` 最好留 39.3% RMS，5 通道 1.6% | §11.2 路线 A/B 的选择 | **需你确认** |
| V2 | 失配主因是唯一未标定的蒸发系数（`LOSS_EVAP_C1/C2 ×4.9` 把残差从 54.7% 降到 10.2%） | 改 `pool.py` 常量（路线 B） | **需你确认** |
| V3 | 把蒸发 ×4.9 后 n1 到温 119.1 h、`k=0.98`、标定有效率 70.6%（现状 1.7%） | 说明 F-4/F-16 的主因是系数而非估计器 | 与 V2 一并决策 |
| V4 | 新失败模式 **F-16**：单系数在 24 ℃ 标定、外推到 28 ℃ 高估 42%，配合 F-1 造成永久停机 | n1 水温跌到 17.62 ℃ | F-16 需新增整改项（可行性改用 `Q_loss(T_target)` 而非 `k·loss_pos(T_now)`） |
| V5 | 天气链路本身正常：日照使 `s1` 到温而 `s2` 不到温；风 0→8 m/s 失热 4.3 倍；雨 20 mm/h +3.75 kW | 需求①②的算法侧已验证 | 无 |
| V6 | 室内/室外辨识在稳态室内工况下尺度不可辨识（`s6` 未切换，`k` 自行补偿）；`m1_ua100` 出现 indoor 假阳性 | 需求②只在有昼夜/风变化时可靠 | 考虑加室温传感器，或要求辨识必须见到"形状"证据 |
| V7 | P3 的 Dymola 侧端口已到位（`wind_ms/rain_mm_h/solar_W_m2`），但**没有 `T_room_C`**（D7 原计划要加） | 室内仍靠 `1206+5 K` 代理 | 与 Dymola 侧确认是否补 `T_room_C` |

标定器同时修掉两个 v1 自身缺陷（`k` 随窗口滑动漂移、截距列与 `L` 共线导致 `se/k≈2`），
并加两条防护（`min|ΔT|` 0.05→0.02 ℃、净得热窗口拒绝标定）。旧 FMU 上轨迹逐位不变
（n1 60.775 h / 35.781921 kWh / 21.369225 元），`k` 有效步占比 5.2%→73.2%。

---

## 附录 A：证据索引

| 事实 | 位置 |
| :--- | :--- |
| `loss_q` 五项、无 solar、`k` 乘全部项 | `AIpump/pool.py:58-103` |
| 模型常量（对流/蒸发/辐射/土壤/云/雨） | `AIpump/pool.py:33-46` |
| `forecast_conditions` 返回 5 路 | `AIpump/control.py:214-234` |
| 满频外推调用 `loss_q` 未传 solar | `AIpump/control.py:281-299` |
| `make_sample` 缺 solar | `AIpump/control.py:346-352` |
| 标定两处 `loss_q` 未传 solar | `AIpump/control.py:543-548` |
| DP 表 `loss_q` 未传 solar | `AIpump/control.py:635-668` |
| 计划回放 `loss_q` 未传 solar | `AIpump/control.py:669-707` |
| `1052` 保温盖读入未用 | `AIpump/link.py:90`、`:457`、`:469` |
| 1206 环境温度校验 20~40 ℃ | `AIpump/link.py:505-509` |
| 协议辐照 1396~1419、校验 0~2000 W/m² | `AIpump/link.py:126`、`:348-349`、`:564-565` |
| 适配器已解 solar、`_forecast` 已带 solar | `algorithms/aipump_controller.py:619-666` |
| 适配器 `_settings` 无 installation | `algorithms/aipump_controller.py:214-222` |
| 适配器采样无 solar | `algorithms/aipump_controller.py:533-546` |
| `WeatherProvider` 只返回 3 键 | `core/weather_provider.py:52-67` |
| FMU 5 输入、无辐照/风/雨 | `FMU_HP_Tank_RLF.fmu` 的 `modelDescription.xml` |
| 报告"全部 61 用例无日照" | `AIpump_MIL_Test_Report.md` §2.2、§6.2、§8 |

## 附录 B：一句话判断

- **太阳得热不是"补充项"，是主项**：20 m² 水面、GHI 500 W/m² 就是 9 kW，已经超过 28→20 ℃ 工况的总散热（k=0.57 时 3.27 kW）。不补这一项，"节能率 54%~86%"只对夜间成立。
- **室内/室外的差别不是"有没有风"**：真正的差别是空气源（27 ℃ vs 室外 5 ℃）和土壤温度（27 ℃ vs 20 ℃）。用室外冬季 5 ℃ 给室内算散热，会把 0.83 kW 算成 5.96 kW，直接把可行工况判成不可行。
- **`k_loss` 不能同时当"散热修正"和"太阳修正"**：单自由度在晴天/夜间之间必然漂移；要么把 solar 单列，要么做 `(k, α)` 双参数。本次先单列 solar，双参数放到 Phase 2 的可选增强。
