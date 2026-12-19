# -*- coding: utf-8 -*-
"""AI 模组控制程序 v1.0

作者    陈博文（bowen.chen@szhittech.com）
日期    2026/10/27
版本    v0.1-py

1. 模块定位
-----------
本模块是 AI 模组的决策编排层，负责「预热 - 标定 - 规划 - 下发 - 推进」的完整
控制闭环。其核心控制逻辑为：

    开机命令压缩机满频运行 -> 配置初始化 -> 基于开机一小时加热温升标定散热系数k_loss -> 预估到温时间 -> 
    基于 1050 到温预算规划时间 -> 动态规划频率 -> 下发控制频率、到温时间 -> 模拟器仿真时钟推进

与其他模块的关系：
    * Socket 连接、子进程管理、报文收发       -> pump.link
    * 仿真时钟（时间基准、日志时间戳）         -> pump.link / pump.sim
    * 日志输出、故障码上报、致命错误抛出       -> pump.link
    * 制热/耗电特性表、水池散热模型            -> pump.pump / pump.pool
    * 模拟器模拟下发频率带来的水温变化【仅调试】-> simulator
本模块不持有连接句柄，不出现 fp / sock 一类形参，也不维护本地时钟。

2. 模拟器
-----------
* 控制步长 CONTROL_STEP_S 是算法的唯一时间尺度，单位仿真秒：
      CONTROL_STEP_S = 3600  =>  每 3600 仿真秒求解一次频率（与 1 h 电价对齐）
* 每个控制周期结束时调用 sim.set_time_step(CONTROL_STEP_S)，仿真器自当前时刻
  推进一个控制步；到达目标时刻后物理时间冻结，因此求解 DP 期间被控对象不会
  隐式演化，规划结果与执行结果严格一致。
* 推进是否完成由本模块轮询 link.sim_time() 判定：未到达目标时刻则等待
  SIM_POLL_WAIT_S（真实秒）后重试，超过 SIM_MAX_POLLS 上限按 FAULT_TIMING
  终止，不做无界等待。
* 日志时间戳直接取自协议应答中的仿真时刻，全链路共用同一时间基准，无需本地
  时钟同步。

3. 数据契约
-----------
（1）进入控制逻辑的量仅有两个来源：
     * 协议 1022 寄存器：设置区 1000~1053、状态区 1200~1299、
       电价 1300~1347（48 点 x 1 h）、预报 1348~1467（5 组 x 24 点 x 2 h）；
     * 协议未覆盖的模型常数与算法参数，在本模块内以常量固化，运行期不可变，
       亦不开放命令行开关。
（2）失败快速（fail-fast）：任一次读取失败、应答点数不符、数值越界或配置
     矛盾，立即写 5003 故障码并置 5001=0，打印 [ERROR] 后以非 0 退出。
     不提供默认值、回退、重试或 None 占位——控制层使用的每个数值均已在
     上游完成校验。
（3）外部数据异常（目标温度超出制热表标定域、电价越界、气象越界等）不做
     钳位或推断，直接上报对应故障码退出。
（4）唯一例外为「数据覆盖期短于规划视界」：电价 48 点（48 h）、预报 24 点
     （48 h）。规划视界由 1050 到温预算决定，可长于 48 h，超出部分沿用
     最后 24 h 的数据并循环延展（第 3 天起与第 2 天相同），每类数据仅提示一次 [WARN]。

4. 控制流程
-----------
main() 的执行顺序为：启动阶段 prepare_before_loop()，随后进入 control_loop()。

4.1 启动阶段（顺序固定）
  1) 门禁：读取首帧与配置；未使能[是否开启AI模式] / 已到温 / 主控报制热故障则直接收尾；
  2) 满频预热：以频率上限运行 WARMUP_FULL_POWER_MIN（默认 60）分钟，期间
     不做决策，仅做周期性采样；
  3) 配置初始化：预热结束后整体重读 1000~1053、频率上下限、电价与预报；
  4) 散热系数标定：以预热最后 CALIBRATION_WINDOW_H（1 h）的采样做能量平衡，
     反解 k_loss；
  5) 满频到温时间：以标定后的 k_loss 恒满频外推至目标温度，得到
     「自当前时刻起仍需时长」并写入 5004。该值在数据覆盖内必然可算，超出覆盖
     按最后 24h 循环延展（第 3 天起与第 2 天相同）；仅当满频净热量 <= 0（平衡温度低于目标）时上报 65535；
  6) 时间预算：规划预算 = 1050 到温预算，不再叠加算法侧的时间上限（1050 与
     「开机至今」同一时间轴，直接从开机时刻算起）；
  7) 回写倒计时：5002/5003/5004/5005（5005 = 预算剩余小时）。

4.2 控制循环（周期 CONTROL_STEP_S 仿真秒；规划视界不受 48 h 限制）
  1) 重读配置 1000~1053、频率上下限、48 点电价与 5 组预报，逐点校验；
  2) 以上一小时的采样持续校正 k_loss；
  3) 反向 DP 求解剩余预算内的最优频率序列（阶段 = CONTROL_STEP_S，子步 =
     10 min）；每阶段取 2 h 预报的环境工况、1 h 电价的电价计费；
  4) 仅执行首段：平滑 -> 取整 -> 钳位 -> 写 5000 与 5001~5005；
  5) 推进仿真 CONTROL_STEP_S 仿真秒，读取下一帧。

5. 退出语义
-----------
REACHED / EXIT_INFEASIBLE / AI_DISABLED / TIME_LIMIT 为正常退出（退出码 0，
5003 已按语义写入）；数据、通信、配置异常以非 0 退出，退出前均已写入故障码。

6. AI 使能
-----------
1039 为 AI 工作使能开关：0 = 无 AI，1 = AI 使能。本模组为 v1.0（5006 上报
100，即 v1.0.0），因此仅当 1039=1 时输出控制；1039=0 按 AI 关闭正常退出；
取值超出 0/1 属非法配置，在读配置阶段即报 FAULT_CONFIG 退出。
"""

from __future__ import annotations

import math
import pathlib
import sys
import time

import numpy as np

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import link    # noqa: E402  链路/寄存器/日志/故障上报
import pool    # noqa: E402
import pool_installation  # noqa: E402  室内/室外辨识(纯函数)
import pool_model  # noqa: E402  M2 双状态散热模型(LOSS_MODEL_DEFAULT)
import pump    # noqa: E402
import sim     # noqa: E402  仿真器进程接口(start / stop / set_time_step)

# ================================================================ 常量
# ---- 仅用于仿真器调试代码用，不需要在部署代码中考虑: 算法循环的时间步长(仿真秒) ----
CONTROL_STEP_S = 3600          # 3600 = 每小时算一次频率(与 1h 电价对齐)
SIM_POLL_WAIT_S = 5.0           # 仿真未完成时暂停多久再看(真实秒)
SIM_MAX_POLLS = 120        # 一个控制步最多等 120 x 5s = 600 真实秒

# ---- 运行模式(本地, 不写寄存器) ----
MODE_IDLE = 0
MODE_HEATING = 1
MODE_REACHED = 2
MODE_EXIT_INFEASIBLE = 3

# (数值定义在 link 里, 这里只做别名)
FAULT_NONE = link.FAULT_NONE
FAULT_INFEASIBLE = link.FAULT_INFEASIBLE
FAULT_CONFIG = link.FAULT_CONFIG
FAULT_MODEL = link.FAULT_MODEL
FAULT_PRICE = link.FAULT_PRICE
FAULT_FORECAST = link.FAULT_FORECAST

# ---- 动作集/平滑 ----
ACTION_FREQ_STEP_HZ = 5.0     # 频率档步进(动作集: freq_min_hz..fmax 每 5Hz 一档, 含两端)
COMMAND_SMOOTH_ALPHA = 0.6     # 新命令 = 0.6 x DP + 0.4 x 上次

# ---- DP ----
PLAN_SUBSTEP_MIN = 10         # DP 子步 min
PLAN_TEMP_GRID = 61              # 水温网格点数
PLAN_GRID_MARGIN_C = 1.0           # 状态网格在 [t0, target] 两侧各留 1C
PLAN_HARD_PENALTY = 1.0e4         # 终温低于目标容差外的陡坡罚
PLAN_SOFT_PENALTY = 5.0e2         # 终温在容差内的软罚
PLAN_TOLERANCE_C = 0.1           # 终温容差下限 C
PLAN_MAX_STAGES = 720             # DP 最大阶段数: 1050 产品上限 720h / 控制步长 1h
INF = 1e18

# ---- 目标/可行性 ----
PLAN_TARGET_REACH_FRAC = 0.95    # 满频终点至少补到目标的 90%

# ---- 开机预热/校准起点 ----
WARMUP_FULL_POWER_MIN = 60.0         # 开机满频运行多少分钟, 之后才开始校准与规划
WARMUP_MIN_ALLOWED_MIN = 60.0    # 下限(分钟): 小于 1 小时没有意义(1h 窗口需要完整温差)
WARMUP_FULL_POWER_H = WARMUP_FULL_POWER_MIN / 60.0   # 分钟换算成小时(内部用: 1050 下限/日志)

# ---- 散热模型选择 ----
# m2     : 水体 + 池壁双状态（pool_model.py，默认；含降雨/辐照/风/湿度的物理响应）
# legacy : 0 维单状态（pool.py），仅用于逐位复现 2026-11-30 之前的历史结果
LOSS_MODEL_DEFAULT = "m2"
CLOUD_FRAC_DEFAULT = pool.CLOUD_FRAC_DEFAULT

# ---- k_loss 在线校正 ----
K_LOSS_INIT = 1.0          # 模型初值(预热结束后即被校正，每个标定窗口更新一次)
CALIBRATION_WINDOW_H = 12.0         # 滚动窗口长度 h(2026-11-30 决策: 12h)
K_LOSS_MIN = 0.2
K_LOSS_MAX = 5.0
CALIBRATION_SMOOTH_WEIGHT = 0.7            # 仅 legacy 模式: 0.7 x 新值 + 0.3 x 上次
CALIBRATION_MIN_LOSS_WH = 50.0             # legacy 门限: 名义散热 < 50Wh 丢弃
CALIBRATION_MIN_RISE_C = 0.1               # legacy 门限: 温升 < 0.1°C 丢弃
CALIBRATION_MIN_INTERVALS = 6              # window_ls: 最少有效区间数
CALIBRATION_MIN_LOSS_KWH = 1.0             # window_ls: 名义散热总量下限
CALIBRATION_MIN_EXCITATION = 0.03          # window_ls: std(E_loss)/mean(E_loss) 下限
CALIBRATION_MIN_EXCITATION_BIAS = 0.30     # window_ls: 低于该激励不拟合截距 b
CALIBRATION_MAX_REL_SE = 0.30              # window_ls: k_se/k 超过即不采纳
CALIBRATION_MAX_STEP_FRAC = 0.20           # window_ls: 单步 |Δk|/k 上限
CALIBRATION_STALE_H = 24.0                 # window_ls: 无有效窗口告警阈值

# ---- 安装环境/可行性 ----
DEFAULT_ROOM_OFFSET_C = 5.0    # 室内池边空气 = 1206 + 5K(2026-11-30 决策 Q10=B)
DEFAULT_INDOOR_RH = 0.60       # 无室内湿度传感器
FEASIBILITY_MARGIN_C = 0.3     # 可行性判定在容差外再留 0.3C
INFEASIBLE_CONFIRM_STEPS = 2   # 连续 2 个周期判不可行才停机
INSTALL_SWITCH_CONFIRM = 2     # 辨识结论连续 2 次一致才切换
INSTALL_LATCH_H = 72.0         # 切换后锁存时长 h
CAPACITY_RATIO_MIN = 0.5       # 预热辨识 C 与配置 C 的容许比值
CAPACITY_RATIO_MAX = 2.0

# ---- 水物性/模型常数(固定物理常数) ----
WATER_CP_J_PER_KGK = 4186.0
WATER_DENSITY_KG_PER_L = 1.0
EPS_END = 1e-9

# 电价 48 点 x 1h、预报 24 点 x 2h 只覆盖 48h。规划视界不受这个覆盖限制:
# 超出覆盖的部分复制「最后 24h」的工况/电价并循环延展(第 3 天起的电价/预报
# 与第 2 天完全一致), 每类数据只打印一次 [WARN]。
DATA_CYCLE_H = 24.0      # 数据超出覆盖后的循环周期 h: 复制最后 24h 的数值
DATA_SPAN_H = min(link.N_PRICE * link.PRICE_SLOT_S,
                  link.N_FC * link.FC_SLOT_S) / 3600.0
MAX_RUN_H = 24.0 * 30              # 主循环安全上限 720h(30 天) = 1050 产品上限, 与
                                   # PLAN_MAX_STAGES x 控制步长 必须一致
# 满频外推上限必须覆盖整个规划视界(720h), 否则"满频确实能在预算内到温"的场景
# 会被外推上限截断而误报 65535。成本只有 720h/10min = 4320 次插值, 可忽略。
FULL_POWER_LOOKAHEAD_MAX_H = MAX_RUN_H

# 内部哨兵: 出现即代表"还没算过", 使用前必须被真实值覆盖(越界检查会报错)
ETA_UNSET = 10 ** 9
FULL_POWER_END_UNSET = -999.9

TRACE_DIR = HERE.parent / "outputs"


# ---------------------------------------------------------------- 配置
def read_and_check_settings() -> dict:
    """读取 1000~1053 的全部配置, 并补齐控制层派生量(使能位/水体热容)。

    越界与配置矛盾由读层 link.read_settings 直接报故障码终止。
    """
    # 1050 只校验下限(必须 > 预热时长); 上限交给协议 u16 的自然范围,
    # 不再用 48h 数据覆盖去限制主控设置的时间预算。
    settings = link.read_settings(WARMUP_FULL_POWER_H + 1.0)
    power_on = settings["power_on"]
    set_mode = settings["set_mode"]
    ai_mode = settings["ai_mode"]
    ai_ver = settings["ai_ver_sel"]
    pool_area_m2 = settings["area_m2"]
    pool_depth_m = settings["depth_m"]
    target_c = settings["target_temp_c"]
    requested_hours = settings["ramp_h"]
    ai_enable = 1 if (power_on == 1 and set_mode == 1
                      and ai_mode == 1 and ai_ver == 1) else 0
    cap = pool_area_m2 * pool_depth_m * WATER_DENSITY_KG_PER_L * WATER_CP_J_PER_KGK * 1000.0
    settings["ai_enabled"] = ai_enable
    settings["heat_capacity_j_per_k"] = cap
    apply_model_defaults(settings)
    link.log("SET", "配置检查通过: AI使能=%d 目标=%.0fC 到温预算=%.0fh 面积=%.1fm2"
                    " 深度=%.2fm 热容=%.3eJ/K 安装环境=%s 保温盖=%d"
             % (ai_enable, target_c, requested_hours, pool_area_m2, pool_depth_m, cap,
                settings["installation_mode"], settings["covered"]))
    return settings


def apply_model_defaults(settings: dict) -> dict:
    """补齐散热模型/标定/辨识的缺省项(原地修改并返回)。

    生产路径 read_and_check_settings() 只用协议量, 模型参数取这里的缺省值;
    MIL 适配器在构造时覆盖同名键, 因此两侧共用同一套取数逻辑。
    """
    defaults = {
        "installation_mode": "auto",
        "installation": pool.INSTALL_OUTDOOR,
        "room_offset_c": DEFAULT_ROOM_OFFSET_C,
        "indoor_rh": DEFAULT_INDOOR_RH,
        "wind_shelter": 1.0,
        "indoor_solar_fraction": 0.0,
        "t_wall_offset_k": 0.0,
        "solar_absorptivity": pool.LOSS_SOLAR_ABSORPTIVITY,
        "cloud_frac": pool.CLOUD_FRAC_DEFAULT,
        "t_soil_c": pool.T_SOIL_C_DEFAULT,
        "covered": 0,
        "calibration_mode": "window_ls",
        "feasibility_margin_c": FEASIBILITY_MARGIN_C,
        "infeasible_confirm_steps": INFEASIBLE_CONFIRM_STEPS,
        "capacity_check": "warn",
        "k_loss_se": 0.0,
        "q_bias_w": 0.0,
        "q_bias_max_frac": 0.20,
        "calibration_min_dt_c": 0.02,
    }
    for key, value in defaults.items():
        settings.setdefault(key, value)
    if settings.get("installation_mode") == "indoor":
        settings["installation"] = pool.INSTALL_INDOOR
    elif settings.get("installation_mode") == "outdoor":
        settings["installation"] = pool.INSTALL_OUTDOOR
    return settings


def pool_air(env: dict, settings: dict) -> dict:
    """把热泵环境(1206/预报)换算成池边空气; 室内/室外唯一分叉点。"""
    return pool.air_conditions(
        env["t_env"], env["rh"], env["wind_ms"], env["rain_mm_h"],
        env.get("solar_w_m2", 0.0),
        installation=int(settings.get("installation", pool.INSTALL_OUTDOOR)),
        room_offset_c=float(settings.get("room_offset_c", DEFAULT_ROOM_OFFSET_C)),
        indoor_rh=float(settings.get("indoor_rh", DEFAULT_INDOOR_RH)))


def pool_terms(t_water: float, env: dict, settings: dict,
               area_m2: float, depth_m: float) -> dict:
    """按当前安装环境算分通道散热(k=1, 不含 solar 缩放)。

    `settings["loss_model"]` 选实现：
      "m2"（默认）—— 水体 + 池壁双状态（pool_model.py），池壁温度取
                     `settings["t_wall_c"]`（缺省用参数里的 t_wall0_c）；
      "legacy"    —— 0 维单状态（pool.py），用于逐位复现历史结果。
    """
    air = pool_air(env, settings)
    common = dict(solar_w_m2=air["solar_w_m2"],
                  installation=int(settings.get("installation",
                                                pool.INSTALL_OUTDOOR)),
                  covered=int(settings.get("covered", 0)),
                  wind_shelter=float(settings.get("wind_shelter", 1.0)),
                  indoor_solar_fraction=float(
                      settings.get("indoor_solar_fraction", 0.0)))
    if settings.get("loss_model", LOSS_MODEL_DEFAULT) == "legacy":
        return pool.loss_q_terms(
            t_water, air["t_air"], air["rh"], air["wind_ms"], area_m2, depth_m,
            cloud_frac=float(settings.get("cloud_frac", pool.CLOUD_FRAC_DEFAULT)),
            rain_mm_h=air["rain_mm_h"],
            t_soil_c=float(settings.get("t_soil_c", pool.T_SOIL_C_DEFAULT)),
            t_wall_offset_k=float(settings.get("t_wall_offset_k", 0.0)),
            solar_absorptivity=float(settings.get("solar_absorptivity",
                                                  pool.LOSS_SOLAR_ABSORPTIVITY)),
            **common)
    return pool_model.loss_q_terms(
        t_water, air["t_air"], air["rh"], air["wind_ms"], area_m2, depth_m,
        float(settings.get("cloud_frac", CLOUD_FRAC_DEFAULT)),
        air["rain_mm_h"],
        settings.get("t_soil_c"),
        t_wall=settings.get("t_wall_c"),
        params=settings.get("m2_params"),
        **common)


def net_loss_w(terms: dict, k_loss: float, q_bias_w: float = 0.0) -> float:
    """k 只乘正失热; 得热按原符号; solar 作减项; q_bias 计入失热侧。"""
    return k_loss * terms["loss_pos"] + terms["gain_neg"] - terms["solar"] + q_bias_w


_CYCLE_WARNED = set()


def forecast_conditions(forecast: dict, ts_s: int) -> dict:
    """取某时刻的预报工况(2h 一点); 超出覆盖按「最后 24h」循环延展。"""
    idx = int((ts_s - forecast["anchor"]) // link.FC_SLOT_S)
    if idx < 0:
        idx = 0
    elif idx >= link.N_FC:
        # 复制最后 24h(= 12 个 2h 点)循环: 第 3 天起的工况与第 2 天一致
        period = max(1, int(round(DATA_CYCLE_H * 3600.0 / link.FC_SLOT_S)))
        start = max(0, link.N_FC - period)
        idx = start + (idx - start) % (link.N_FC - start)
        if "预报" not in _CYCLE_WARNED:
            _CYCLE_WARNED.add("预报")
            link.log("WARN", "预报只有 %d 个点(%dh), 规划视界更长时复制最后 %.0fh"
                             " 循环延展" % (link.N_FC,
                                            link.N_FC * link.FC_SLOT_S // 3600,
                                            DATA_CYCLE_H))
    return {"t_env": forecast["t_env"][idx],
            "rh": forecast["rh"][idx],
            "wind_ms": forecast["wind_ms"][idx],
            "rain_mm_h": forecast["rain_mm_h"][idx],
            "solar_w_m2": forecast["solar_w_m2"][idx]}


def electricity_price(prices: list, anchor: int, ts_s: int) -> float:
    """取某时刻的电价(1h 一点); 超出覆盖按「最后 24h」循环延展。"""
    idx = int((ts_s - anchor) // link.PRICE_SLOT_S)
    if idx < 0:
        idx = 0
    elif idx >= len(prices):
        # 复制最后 24h(= 24 个 1h 点)循环: 第 3 天起的电价与第 2 天一致
        period = max(1, int(round(DATA_CYCLE_H * 3600.0 / link.PRICE_SLOT_S)))
        start = max(0, len(prices) - period)
        idx = start + (idx - start) % (len(prices) - start)
        if "电价" not in _CYCLE_WARNED:
            _CYCLE_WARNED.add("电价")
            link.log("WARN", "电价只有 %d 个点(%dh), 规划视界更长时复制最后 %.0fh"
                             " 循环延展" % (len(prices),
                                            len(prices) * link.PRICE_SLOT_S // 3600,
                                            DATA_CYCLE_H))
    return prices[idx]


def frequency_actions(freq_min_hz: float, freq_max_hz: float) -> list:
    """动作集: [fmin, fmax] 内每 ACTION_FREQ_STEP_HZ 一档, 两端必须包含。"""
    actions = []
    freq = freq_min_hz
    while freq < freq_max_hz - EPS_END:
        actions.append(round(freq, 6))
        freq += ACTION_FREQ_STEP_HZ
    actions.append(round(freq_max_hz, 6))
    return actions

# TODO: 确认一下本方法是以指定频率运行指定时间能到的水温，还是所谓的full_power跑指定时间能到的水温。现在的方法名和内容不太一致
def simulate_full_power_heating(start_temp_c: float, hours: float, settings: dict,
                   k_loss: float, forecast: dict, ts_now: int,
                   freq_hz: float) -> dict:
    """恒以 freq_hz 外推, 返回 {end_temp, hours, reached}。

    hours 只是安全上限。一旦某一步算出净热量 <= 0, 说明水温已经到达该频率与
    工况下的平衡点, 再往下推只会更凉, 立即判定"物理到不了", 不会跑到上限。
    """
    target = settings["target_temp_c"]
    cap = settings["heat_capacity_j_per_k"]
    area = settings["area_m2"]
    depth = settings["depth_m"]
    q_bias = float(settings.get("q_bias_w", 0.0))
    dt_h = PLAN_SUBSTEP_MIN / 60.0
    t = start_temp_c
    elapsed = 0.0
    while elapsed < hours - EPS_END:
        h = min(dt_h, hours - elapsed)
        env = forecast_conditions(forecast, ts_now + int(round(elapsed * 3600.0)))
        heat_w = pump.heat_q(env["t_env"], env["rh"], t, freq_hz)
        terms = pool_terms(t, env, settings, area, depth)
        net_w = heat_w - net_loss_w(terms, k_loss, q_bias)
        t = t + net_w * h * 3600.0 / cap
        elapsed += h
        if t >= target:
            return {"end_temp": t, "hours": elapsed, "reached": True}
        if net_w <= 0.0:
            return {"end_temp": t, "hours": elapsed, "reached": False}
    return {"end_temp": t, "hours": elapsed, "reached": t >= target}

# TODO: 确认下为什么要回写65535。直接返回错误码、退出AI模式不可以吗？同步检查其他满频也无法到温的代码，只要满频也无法到温就直接报错退出
def fastest_heating_hours(start_temp_c: float, settings: dict, k_loss: float,
                          forecast: dict, ts_now: int, freq_hz: float) -> int:
    """满频最快到温时间 h(写 5004)。

    按模型一路外推到温, 不受 48h 数据覆盖限制(超出覆盖按最后 24h 循环延展)。
    只有"满频也压不住散热"(净热量 <= 0, 平衡温度低于目标)才返回 65535。
    """
    run = simulate_full_power_heating(start_temp_c, FULL_POWER_LOOKAHEAD_MAX_H, settings,
                                      k_loss, forecast, ts_now, freq_hz)
    if not run["reached"]:
        return 65535
    return int(min(65535, int(math.ceil(run["hours"] - EPS_END))))


# ================================================================ 时间预算
def plan_time_budget(start_temp_c: float, ts_now: int, elapsed_hours: float, settings: dict,
                     forecast: dict, k_loss: float) -> dict:
    """启动阶段: 算满频到温时间, 并取 1050 作为规划预算。

    1) 满频到温时间: 恒满频外推到温, 结果永远存在(只有净热量 <= 0 的物理
       不可达才是例外), 不受 48h 电价/预报覆盖限制;
    2) 满频到温总时长 = 开机至今已用 elapsed_hours + 从现在起还要的满频时间;
    3) 规划预算 = 1050 到温预算, 不再叠加任何算法侧的时间上限。1050 与
       elapsed_hours 在同一时间轴(都从开机时刻算起), 直接用即可。

    满频外推用的是启动阶段校准出来的 k_loss(见 prepare_before_loop 第 4 步)。
    """
    freq_max_hz = settings["freq_max_hz"]
    run = simulate_full_power_heating(start_temp_c, FULL_POWER_LOOKAHEAD_MAX_H, settings,
                                      k_loss, forecast, ts_now, freq_max_hz)
    if not run["reached"]:
        # 物理不可达: 满频时净热量已 <= 0, 平衡温度低于目标
        return {"reachable": False,
                "full_power_h": FULL_POWER_LOOKAHEAD_MAX_H,
                "full_power_total_h": elapsed_hours + FULL_POWER_LOOKAHEAD_MAX_H,
                "time_budget_h": 0.0, "fastest_hours": 65535,
                "end_temp": run["end_temp"]}

    full_power_h = run["hours"]                     # 从现在起满频还要多少小时
    full_power_total_h = elapsed_hours + full_power_h   # 从开机算起的满频总时长
    return {"reachable": True, "full_power_h": full_power_h,
            "full_power_total_h": full_power_total_h,
            "time_budget_h": settings["ramp_h"],
            "fastest_hours": int(min(65535,
                                     int(math.ceil(full_power_h - EPS_END)))),
            "end_temp": run["end_temp"]}


def make_sample(frame: dict, env: dict) -> dict:
    """把一帧实时量整理成 k_loss 校正/安装辨识用的采样。"""
    return {"ts": frame["ts"], "t_water": frame["t_water"],
            "t_env": frame["t_env"], "rh": env["rh"],
            "wind_ms": env["wind_ms"], "rain_mm_h": env["rain_mm_h"],
            "solar_w_m2": env.get("solar_w_m2", 0.0),
            "freq": frame["freq_hz"]}


def check_start_condition(frame: dict, settings: dict, elapsed_hours: float) -> str:
    """开工门禁: 返回跳过原因(AI_DISABLED/REACHED/EXIT_INFEASIBLE), 空串=可开工。"""
    if settings["ai_enabled"] == 0:
        link.log("SET", "AI 不输出: 1000开关机=%d 1001设定模式=%d 1051AI模式=%d"
                        " 1039AI使能=%d(0=无 / 1=有), 跳过满频到温评估"
                 % (settings["power_on"], settings["set_mode"], settings["ai_mode"],
                    settings["ai_ver_sel"]))
        return "AI_DISABLED"
    if frame["t_water"] >= settings["target_temp_c"] - EPS_END:
        link.log("CTRL", "到温: 水温 %.2fC >= 目标 %.0fC, 已运行 %.2fh"
                 % (frame["t_water"], settings["target_temp_c"], elapsed_hours))
        return "REACHED"
    if frame["sys_status"] & (1 << 9):
        link.log("CTRL", "主控报制热故障: 1224=0x%04X bit9=1, 停止 AI 输出"
                 % frame["sys_status"])
        return "EXIT_INFEASIBLE"
    return ""


def run_full_power_warmup(freq_max_hz: float, settings: dict, state: dict, start_ts: int) -> list:
    """开机满频运行 WARMUP_FULL_POWER_MIN 分钟, 期间不读配置、不做决策, 只攒采样。

    最后一块的时长 = 剩余分钟数, 所以 WARMUP_FULL_POWER_MIN 不必是控制步长的整数倍。
    返回按时间排列的采样(最后一个就是预热终点那一帧), 供 k_loss 校准用。
    """
    total_s = int(round(WARMUP_FULL_POWER_MIN * 60.0))
    frame = link.read_frame()
    forecast = link.read_forecasts(frame["ts"])   # 预热期只用来取采样工况
    samples = [make_sample(frame, forecast_conditions(forecast, frame["ts"]))]
    done_s = 0
    while done_s < total_s:
        chunk_s = min(CONTROL_STEP_S, total_s - done_s)
        elapsed_hours = (frame["ts"] - start_ts) / 3600.0
        left_h = max(settings["ramp_h"] - elapsed_hours, 0.0)
        out = make_decision(MODE_HEATING, freq_max_hz, FAULT_NONE, False, "",
                   K_LOSS_INIT, FULL_POWER_END_UNSET, 0,
                   countdown_hours(state, int(math.ceil(left_h - EPS_END))), 0.0)
        send_outputs(out, settings)
        advance_simulation(chunk_s, frame["ts"] + chunk_s)
        frame = link.read_frame()
        samples.append(make_sample(frame, forecast_conditions(forecast, frame["ts"])))
        done_s += chunk_s
        link.log("WARM", "满频预热 %d/%d 分钟(%.2f/%.2fh): 命令 %.0fHz, 实际"
                         " %.0fHz/%.0fW, 水温 %.2fC"
                 % (done_s // 60, int(round(WARMUP_FULL_POWER_MIN)), done_s / 3600.0,
                    WARMUP_FULL_POWER_H, freq_max_hz, frame["freq_hz"], frame["power_w"],
                    frame["t_water"]))
    return samples


def prepare_before_loop() -> dict:
    """启动阶段: 进入 while 之前一次做完, 返回 control_loop() 的上下文。

    顺序与实机一致:
      1) 门禁(未使能时绝不能擅自满频);
      2) 满频运行 WARMUP_FULL_POWER_MIN 分钟;
      3) 配置类初始化(预热结束后整体重读, 取主控最新设置);
      4) k_loss 校准(预热最后一小时);
      5) 满频加热时间(5004);
      6) 规划预算 = 1050 到温预算;
      7) 写回加热时间倒计时(5005)。
    """
    state = new_controller_state()
    frame = link.read_frame()
    start_ts = frame["ts"]
    settings = read_and_check_settings()
    plan_ctx = {"ok": True, "skip": "", "st": state, "hist": [], "rows": [],
           "frame": frame, "start_ts": start_ts, "cfg": settings,
           "prices": [], "anchor": 0, "fc": {},
           "time_budget_h": settings["ramp_h"]}

    # ---- 1) 门禁: 预热前先看一眼(未使能/已到温/主控报故障就不该满频) ----
    skip = check_start_condition(frame, settings, 0.0)
    if skip:
        plan_ctx["skip"] = skip
        return plan_ctx

    # ---- 2) 满频预热 ----
    settings["freq_min_hz"], settings["freq_max_hz"] = link.read_freq_limits()
    link.log("WARM", "开始满频预热 %.0f 分钟(%.2fh): 命令上限 %.0fHz, 期间不做"
                     "决策、不校正 k_loss"
             % (WARMUP_FULL_POWER_MIN, WARMUP_FULL_POWER_H, settings["freq_max_hz"]))
    samples = run_full_power_warmup(settings["freq_max_hz"], settings, state, start_ts)
    frame = link.read_frame()
    elapsed_hours = (frame["ts"] - start_ts) / 3600.0
    link.log("WARM", "预热结束: 已满频 %.2fh, 水温 %.2fC, 采集 %d 个采样"
             % (elapsed_hours, frame["t_water"], len(samples)))

    # ---- 3) 配置类初始化(预热期间主控可能改动, 这里整体重读并重新检查) ----
    settings = read_and_check_settings()
    settings["freq_min_hz"], settings["freq_max_hz"] = link.read_freq_limits()
    skip = check_start_condition(frame, settings, elapsed_hours)
    if skip:
        plan_ctx.update({"skip": skip, "hist": samples, "frame": frame, "cfg": settings})
        return plan_ctx
    prices, anchor = link.read_prices(frame["ts"])
    forecast = link.read_forecasts(frame["ts"])

    # ---- 4) k_loss 校准: 用滚动窗口(默认 12h)做最小二乘 ----
    window = last_window_samples(samples, frame["ts"], CALIBRATION_WINDOW_H)
    info = estimate_k_loss(window, settings, K_LOSS_INIT)
    if info["ok"]:
        state["k_loss"] = info["k"]
        state["k_loss_se"] = info["k_se"]
        state["q_bias_w"] = info["q_bias"]
        state["k_loss_stale_h"] = 0.0
    elif settings.get("calibration_policy", "strict") == "strict":
        link.fail(FAULT_MODEL, "k_loss 校准(启动)不可用: %s" % info["reason"])
    else:
        link.log("WARN", "k_loss 校准(启动)不可用, 沿用初值 %.3f: %s"
                 % (state["k_loss"], info["reason"]))
    settings["q_bias_w"] = state["q_bias_w"]
    settings["k_loss_se"] = state["k_loss_se"]
    link.log("CALIB", "k_loss 校准(启动): %s, %d 个采样/%.2fh, 模型制热 %.2fkWh,"
                      " 水体实存 %.2fkWh, 名义散热 %.2fkWh, 太阳 %.2fkWh,"
                      " k_raw=%.3f se=%.3f, 采用 %.3f(初值 %.3f), q_bias=%.0fW"
             % ("有效" if info["ok"] else "无效(" + info["reason"] + ")",
                info["n"], info["span_h"], info["e_heat_wh"] / 1000.0,
                info["e_meas_wh"] / 1000.0, info["e_loss_wh"] / 1000.0,
                info["e_solar_wh"] / 1000.0, info["k_raw"], info["k_se"],
                state["k_loss"], K_LOSS_INIT, state["q_bias_w"]))

    # ---- 4b) 容量一致性: 预热段反解 C, 与 area*depth*rho*cp 比对 ----
    capacity = estimate_capacity(samples, settings)
    state["capacity_ratio"] = capacity["ratio"]
    link.log("CALIB", "热容核对: 预热段反解 %.3fkWh/K, 配置 %.3fkWh/K, 比值 %.2f"
             % (capacity["c_j_per_k"] / 3.6e6,
                capacity["c_config_j_per_k"] / 3.6e6, capacity["ratio"]))
    if not capacity["ok"]:
        msg = ("热容/几何不一致: area=%.1fm2 depth=%.2fm 对应 %.3fkWh/K,"
               " 预热段实测 %.3fkWh/K, 比值 %.2f 超出 [%.1f, %.1f]"
               % (settings["area_m2"], settings["depth_m"],
                  capacity["c_config_j_per_k"] / 3.6e6,
                  capacity["c_j_per_k"] / 3.6e6, capacity["ratio"],
                  CAPACITY_RATIO_MIN, CAPACITY_RATIO_MAX))
        if settings.get("capacity_check", "warn") == "error":
            link.fail(FAULT_CONFIG, msg)
        link.log("WARN", msg)

    # ---- 5) 满频加热时间 + 6) 规划预算 ----
    info = plan_time_budget(frame["t_water"], frame["ts"], elapsed_hours,
                            settings, forecast, state["k_loss"])
    if not info["reachable"]:
        # 只有一种可能: 满频时净热量已 <= 0, 平衡温度低于目标(物理上永远到不了)
        plan_ctx["ok"] = False
        link.log("PRE", "物理不可达: %.2fC -> %.0fC, 满频 %.0fHz 的平衡温度只有"
                        " %.2fC(净热量 <= 0), 上报 5004=65535"
                 % (frame["t_water"], settings["target_temp_c"],
                    settings["freq_max_hz"], info["end_temp"]))
        return plan_ctx
    settings["time_budget_h"] = info["time_budget_h"]
    state["time_budget_h"] = info["time_budget_h"]
    link.log("PRE", "满频加热时间: %.2fC -> %.0fC, 满频 %.0fHz 还需 %.2fh(开机"
                    "至今 %.2fh, 满频合计 %.2fh); 1050 到温预算 %.0fh -> 规划预算 %.2fh"
                    "(5004=%dh, 5005=%dh)"
             % (frame["t_water"], settings["target_temp_c"], settings["freq_max_hz"],
                info["full_power_h"], elapsed_hours, info["full_power_total_h"],
                settings["ramp_h"], info["time_budget_h"], info["fastest_hours"],
                int(math.ceil(info["time_budget_h"] - elapsed_hours - EPS_END))))

    # ---- 7) 写回加热时间倒计时(不重复下发 5000, 频率由控制循环决定) ----
    eta_plan = countdown_hours(state, int(math.ceil(
        info["time_budget_h"] - elapsed_hours - EPS_END)))
    out = make_decision(MODE_HEATING, None, FAULT_NONE, False, "", state["k_loss"],
               info["end_temp"], info["fastest_hours"], eta_plan, 0.0)
    send_outputs(out, settings)
    state.update({"mode": MODE_HEATING,
               "last_frequency_hz": float(settings["freq_max_hz"]),
               "full_power_end_temp": info["end_temp"]})
    link.log("CTRL", "启动完成: k_loss=%.3f, 规划预算 %.2fh, 加热倒计时 %dh,"
                     " 进入控制循环" % (state["k_loss"], state["time_budget_h"], eta_plan))

    plan_ctx.update({"hist": samples, "frame": frame, "cfg": settings, "prices": prices,
                "anchor": anchor, "fc": forecast, "time_budget_h": info["time_budget_h"]})
    return plan_ctx


# ================================================================ k_loss 校正
def last_window_samples(samples: list, ts_now: int, window_h: float) -> list:
    """取"最近 window_h 小时"的采样(含窗口起点前的一个采样, 才有完整区间)。

    CONTROL_STEP_S=3600 时, 1h 窗口正好是最后两个采样, 即"上一个小时"。
    """
    span_s = int(round(window_h * 3600.0))
    start = len(samples) - 1
    while start > 0 and samples[start - 1]["ts"] >= ts_now - span_s:
        start -= 1
    return samples[start:]


def _window_energies(samples: list, settings: dict) -> dict:
    """把一个窗口内所有区间累加成能量项(k=1, 不含 solar 缩放)。

    索引约定与旧实现一致: 区间 [a, b] 用 b 时刻的运行频率。
    单区间 |ΔT| 低于测量分辨率时跳过: 稳态/回差循环里 dT 只有 0.02~0.03C,
    与 0.01C 量化同量级, 直接进最小二乘会让 k 被热表偏差主导。
    """
    cap = settings["heat_capacity_j_per_k"]
    area = settings["area_m2"]
    depth = settings["depth_m"]
    min_dt = float(settings.get("calibration_min_dt_c", 0.02))
    e_heat = 0.0
    e_loss = 0.0
    e_solar = 0.0
    e_gain = 0.0
    span_s = 0.0
    intervals = []
    for i in range(len(samples) - 1):
        a = samples[i]
        b = samples[i + 1]
        dt = float(b["ts"] - a["ts"])
        if dt <= 0.0:
            continue
        d_water = float(b["t_water"] - a["t_water"])
        if abs(d_water) < min_dt:
            continue
        freq = b["freq"]
        q0 = pump.heat_q(a["t_env"], a["rh"], a["t_water"], freq)
        q1 = pump.heat_q(b["t_env"], b["rh"], b["t_water"], freq)
        t0 = pool_terms(a["t_water"], a, settings, area, depth)
        t1 = pool_terms(b["t_water"], b, settings, area, depth)
        l_pos = 0.5 * (t0["loss_pos"] + t1["loss_pos"]) * dt
        l_gain = 0.5 * (t0["gain_neg"] + t1["gain_neg"]) * dt
        l_solar = 0.5 * (t0["solar"] + t1["solar"]) * dt
        if l_pos < 0.2 * abs(l_gain):
            continue                      # 净得热区间: 没有可辨识的失热对象
        h = 0.5 * (q0 + q1) * dt
        d_water = float(b["t_water"] - a["t_water"])
        e_heat += h
        e_loss += l_pos
        e_gain += l_gain
        e_solar += l_solar
        span_s += dt
        intervals.append({"L": l_pos, "dt": dt, "H": h, "S": l_solar,
                          "G": l_gain, "dT": d_water})
    return {"e_heat": e_heat, "e_loss": e_loss, "e_gain": e_gain,
            "e_solar": e_solar, "span_s": span_s, "intervals": intervals,
            "d_water": (samples[-1]["t_water"] - samples[0]["t_water"])
            if len(samples) >= 2 else 0.0,
            "capacity": cap}


def _estimate_k_legacy(window: dict, settings: dict,
                       previous_factor: float) -> dict:
    """旧口径: 单点能量平衡 + 0.7/0.3 平滑(保留用于回归对照)。"""
    # cap*ΔT = E_heat + E_solar - k*E_loss_pos + E_gain_neg
    #         (E_gain_neg < 0 表示环境在加热水体, 移到左边即减去它)
    e_in = window["e_heat"] + window["e_solar"] - window["e_gain"]
    e_loss = window["e_loss"]
    e_meas = window["capacity"] * window["d_water"]
    if abs(window["d_water"]) < CALIBRATION_MIN_RISE_C:
        return {"ok": False,
                "reason": "整段水温只变了 %.3fC < %.2fC"
                          % (window["d_water"], CALIBRATION_MIN_RISE_C)}
    if abs(e_loss) < CALIBRATION_MIN_LOSS_WH * 3600.0:
        return {"ok": False,
                "reason": "名义散热只有 %.1fWh < %.0fWh"
                          % (e_loss / 3600.0, CALIBRATION_MIN_LOSS_WH)}
    raw = (e_in - e_meas) / e_loss
    if raw <= 0.0:
        return {"ok": False, "reason": "k_raw=%.3f <= 0" % raw}
    if not (K_LOSS_MIN <= raw <= K_LOSS_MAX):
        return {"ok": False, "reason": "k_raw=%.3f 超出 [%.1f, %.1f]"
                                       % (raw, K_LOSS_MIN, K_LOSS_MAX)}
    k = (CALIBRATION_SMOOTH_WEIGHT * raw
         + (1.0 - CALIBRATION_SMOOTH_WEIGHT) * previous_factor)
    return {"ok": True, "reason": "", "k": k, "k_raw": raw, "k_se": 0.0,
            "q_bias": 0.0}


def _limit_k_step(k_raw: float, previous_factor: float) -> float:
    """把一次标定结果限制在上一次的 ±MAX_STEP_FRAC 以内。"""
    if previous_factor > 0.0 and math.isfinite(k_raw):
        step = CALIBRATION_MAX_STEP_FRAC * previous_factor
        if abs(k_raw - previous_factor) > step:
            k_raw = previous_factor + math.copysign(step, k_raw - previous_factor)
    return min(max(k_raw, K_LOSS_MIN), K_LOSS_MAX)


def _estimate_k_ls(window: dict, settings: dict,
                   previous_factor: float) -> dict:
    """滚动窗口最小二乘: C*ΔT = E_heat + E_solar - k*E_loss_pos + b*Δt。"""
    intervals = window["intervals"]
    n = len(intervals)
    if n < CALIBRATION_MIN_INTERVALS:
        return {"ok": False, "reason": "有效区间 %d < %d"
                                       % (n, CALIBRATION_MIN_INTERVALS)}
    total_loss = window["e_loss"]
    if total_loss < CALIBRATION_MIN_LOSS_KWH * 3.6e6:
        return {"ok": False, "reason": "名义散热 %.2fkWh < %.1fkWh"
                                       % (total_loss / 3.6e6,
                                          CALIBRATION_MIN_LOSS_KWH)}
    mean_loss = total_loss / n
    var = sum((it["L"] - mean_loss) ** 2 for it in intervals) / n
    excitation = math.sqrt(var) / mean_loss if mean_loss > 0.0 else 0.0
    if excitation < CALIBRATION_MIN_EXCITATION:
        return {"ok": False, "reason": "散热激励不足 std/mean=%.2f < %.2f"
                                       % (excitation, CALIBRATION_MIN_EXCITATION)}
    if window["e_loss"] < abs(window["e_gain"]):
        # k 只定义在"净失热"工况: 水温低于环境时模型通道大多变成得热,
        # k 乘出来的东西没有物理意义, 硬标会跑到上限 (实测 5.0)。
        return {"ok": False, "reason": "净得热窗口(失热 %.2fkWh < 得热 %.2fkWh)"
                                       % (window["e_loss"] / 3.6e6,
                                          abs(window["e_gain"]) / 3.6e6)}

    # 单位换算到 kWh / h, 避免 J 量级带来的数值病态
    cap = window["capacity"]
    xs = [it["L"] / 3.6e6 for it in intervals]
    ds = [it["dt"] / 3600.0 / 1000.0 for it in intervals]     # h/1000
    ys = [(it["H"] + it["S"] - it["G"] - cap * it["dT"]) / 3.6e6
          for it in intervals]

    s11 = sum(v * v for v in xs)
    s12 = -sum(a * d for a, d in zip(xs, ds))
    s22 = sum(d * d for d in ds)
    t1 = sum(a * y for a, y in zip(xs, ys))
    t2 = -sum(d * y for d, y in zip(ds, ys))
    det = s11 * s22 - s12 * s12

    use_bias = True
    bias_corr = 0.0
    if n > 1 and s11 > 0.0:
        mean_x = sum(xs) / n
        mean_d = sum(ds) / n
        cov = sum((a - mean_x) * (d - mean_d) for a, d in zip(xs, ds))
        vx = sum((a - mean_x) ** 2 for a in xs)
        vd = sum((d - mean_d) ** 2 for d in ds)
        if vx > 0.0 and vd > 0.0:
            bias_corr = abs(cov) / math.sqrt(vx * vd)
    if (abs(det) <= 1e-18 or s11 <= 0.0
            or excitation < CALIBRATION_MIN_EXCITATION_BIAS
            or bias_corr >= 0.98):
        # 1 h 定步长下截距列近似常数, 与 L 高度共线: 激励小的时候 (k, b) 根本
        # 分不开, se/k 会放大到 1~2. 此时退化为过原点单参数 (等价于"在窗口
        # 工作点上求局部比例"), 而不是硬塞一个不可辨识的截距再被它否掉.
        use_bias = False
        k = t1 / s11 if s11 > 0.0 else float("nan")
        b = 0.0
    else:
        k = (t1 * s22 - t2 * s12) / det
        b = (s11 * t2 - s12 * t1) / det

    mean_heat_w = abs(sum(it["H"] / it["dt"] for it in intervals) / n)
    bias_limit = float(settings.get("q_bias_max_frac", 0.20)) * mean_heat_w
    if use_bias and bias_limit > 0.0 and abs(b) > bias_limit:
        # 截距越界说明"模型结构解释不了这段数据"(例如 plant 只有 UA 导热,
        # 而模型还有蒸发/辐射/土壤)。此时强行把差额塞进 k 会让 k 逐年漂移,
        # 应当拒绝本次窗口, 保持上一次有置信度的值。
        return {"ok": False,
                "reason": "截距 b=%.0fW 超过制热功率的 %.0f%%(模型结构不匹配)"
                          % (b, float(settings.get("q_bias_max_frac", 0.20)) * 100.0)}

    resid = [(k * x - b * (-d) - y) for x, d, y in zip(xs, ds, ys)]
    rss = sum(r * r for r in resid)
    dof = n - (2 if use_bias else 1)
    sigma2 = rss / dof if dof > 0 else float("inf")
    if use_bias and abs(det) > 1e-18:
        se = math.sqrt(max(sigma2 * s22 / det, 0.0))
    else:
        se = math.sqrt(max(sigma2 / s11, 0.0)) if s11 > 0.0 else float("inf")

    if not math.isfinite(k) or not (K_LOSS_MIN <= k <= K_LOSS_MAX):
        return {"ok": False, "reason": "k=%.3f 超出 [%.1f, %.1f]"
                                       % (k, K_LOSS_MIN, K_LOSS_MAX)}
    if not math.isfinite(se) or (se / k if k else 1.0) > CALIBRATION_MAX_REL_SE:
        return {"ok": False, "reason": "k 的置信区间过大 se/k=%.2f > %.2f"
                                       % (se / k if k else float("inf"),
                                          CALIBRATION_MAX_REL_SE)}

    k_new = _limit_k_step(k, previous_factor)
    if not (K_LOSS_MIN <= k_new <= K_LOSS_MAX):
        k_new = min(max(k_new, K_LOSS_MIN), K_LOSS_MAX)
    return {"ok": True, "reason": "", "k": k_new, "k_raw": k, "k_se": se,
            "q_bias": b if use_bias else 0.0, "excitation": excitation}


def estimate_k_loss(samples: list, settings: dict, previous_factor: float) -> dict:
    """用历史采样反解散热修正系数 k_loss。

    返回 dict(永不抛异常, 由调用方按 calibration_policy 决定 strict/keep_last):
      ok / reason / k / k_raw / k_se / q_bias / n / span_h /
      e_heat_wh / e_meas_wh / e_loss_wh / e_solar_wh

    calibration_mode="window_ls"(默认) 走滚动窗口最小二乘(带截距 b 与置信区间);
    "legacy" 复现旧口径(单点能量平衡 + 0.7/0.3 平滑), 仅用于回归对照。

    window_ls 下"区间不足"一律判 ok=false 并保留旧值: 1~2 个区间的单点估计
    不是辨识, 在 near-steady 工况下会随窗口滑动持续偏移(实测可在 10 h 内把
    k 从 1.0 推到 3.3), 比不标定更危险。
    """
    window = _window_energies(samples, settings)
    e_meas = window["capacity"] * window["d_water"]
    base = {"n": len(window["intervals"]),
            "span_h": window["span_s"] / 3600.0,
            "e_heat_wh": window["e_heat"] / 3600.0,
            "e_meas_wh": e_meas / 3600.0,
            "e_loss_wh": window["e_loss"] / 3600.0,
            "e_solar_wh": window["e_solar"] / 3600.0}

    mode = str(settings.get("calibration_mode", "window_ls")).strip().lower()
    if mode == "legacy":
        result = _estimate_k_legacy(window, settings, previous_factor)
    else:
        result = _estimate_k_ls(window, settings, previous_factor)
    base.update(result)
    base.setdefault("k", previous_factor)
    base.setdefault("k_raw", float("nan"))
    base.setdefault("k_se", 0.0)
    base.setdefault("q_bias", 0.0)
    return base


def estimate_capacity(samples: list, settings: dict) -> dict:
    """预热段辨识热容 C: C = (E_heat + E_solar - E_loss_pos - E_gain) / ΔT。

    只做一致性检查, 不替换配置热容; 目的是让"几何填错"显式暴露,
    而不是被 k_loss 吸收(报告 F-8 / m2_small / m2_large)。
    """
    result = {"ok": True, "c_j_per_k": float("nan"), "ratio": float("nan"),
              "c_config_j_per_k": settings["heat_capacity_j_per_k"],
              "reason": "样本不足"}
    window = _window_energies(samples, settings)
    d_water = window["d_water"]
    if len(samples) < 2 or abs(d_water) < CALIBRATION_MIN_RISE_C:
        return result
    c_est = (window["e_heat"] + window["e_solar"] - window["e_loss"] - window["e_gain"]) \
        / d_water
    c_cfg = settings["heat_capacity_j_per_k"]
    if not math.isfinite(c_est) or c_est <= 0.0 or c_cfg <= 0.0:
        result["reason"] = "反解无效"
        return result
    ratio = c_est / c_cfg
    result.update({"c_j_per_k": c_est, "ratio": ratio, "reason": "",
                   "ok": CAPACITY_RATIO_MIN <= ratio <= CAPACITY_RATIO_MAX})
    return result


# ================================================================ DP
def _grid_position(x: float, grid_low: float, step: float, grid_count: int):
    """返回 (i, frac): x 落在网格区间 [i, i+1] 的位置。"""
    if grid_count < 2:
        return 0, 0.0
    pos = (x - grid_low) / step
    i = int(math.floor(pos))
    if i < 0:
        return 0, 0.0
    if i > grid_count - 2:
        return grid_count - 2, 1.0
    return i, pos - i


# ---- 批量版（DP 热路径用）：与上面逐点版逐位等价，见 tests/smoke_test.py ----
_PUMP_TENSOR: dict = {}


def _pump_tensor(name: str):
    """把 pump 的扁平表缓存成 (t_env, rh, t_water, freq) 张量，供批量插值。

    pump.py 是生成文件（不得手改），这里只读它的公开常量；张量形状与行主序
    下标 ((i_env*3+i_rh)*3+i_water)*5+i_freq 一一对应。
    """
    if not _PUMP_TENSOR:
        shape = (pump.AXIS_TENV_LEN, pump.AXIS_RH_LEN,
                 pump.AXIS_TWATER_LEN, pump.AXIS_FREQ_LEN)
        _PUMP_TENSOR["q"] = np.asarray(pump.TBL_Q, dtype=float).reshape(shape)
        _PUMP_TENSOR["p"] = np.asarray(pump.TBL_P, dtype=float).reshape(shape)
        _PUMP_TENSOR["axes"] = tuple(
            np.asarray(ax, dtype=float) for ax in
            (pump.AX_T_ENV, pump.AX_RH, pump.AX_T_WATER, pump.AX_FREQ))
    return _PUMP_TENSOR[name]


def _axis_weights(ax, values):
    """与 pump._locate 等价：返回 (下标, 局部比例)，输入先钳位到轴域。"""
    v = np.clip(np.asarray(values, dtype=float), ax[0], ax[-1])
    i = np.clip(np.searchsorted(ax, v, side="right") - 1, 0, len(ax) - 2)
    i = i.astype(np.int64)
    x0 = ax[i]
    x1 = ax[i + 1]
    span_ok = x1 > x0
    span = np.where(span_ok, x1 - x0, 1.0)
    t = np.where(span_ok, (v - x0) / span, 0.0)
    return i, np.clip(t, 0.0, 1.0)


def _pump_interp(tensor, t_env, rh, t_water, freq):
    """批量 4 维多线性插值，逐点等价于 pump.heat_q / pump.heat_p。

    参数可广播；freq <= 0 的位置返回 0（停机不产热不耗电），与标量版一致。
    """
    ax_e, ax_r, ax_w, ax_f = _pump_tensor("axes")
    tf_scalar = np.asarray(freq, dtype=float)
    ie, t_e = _axis_weights(ax_e, t_env)
    ir, t_r = _axis_weights(ax_r, rh)
    iw, t_w = _axis_weights(ax_w, t_water)
    iff, t_f = _axis_weights(ax_f, freq)
    ie, ir, iw, iff, t_e, t_r, t_w, t_f = np.broadcast_arrays(
        ie, ir, iw, iff, t_e, t_r, t_w, t_f)
    acc = np.zeros(ie.shape, dtype=float)
    for de in (0, 1):
        we = (1.0 - t_e) if de == 0 else t_e
        for dr in (0, 1):
            wr = (1.0 - t_r) if dr == 0 else t_r
            for dw in (0, 1):
                ww = (1.0 - t_w) if dw == 0 else t_w
                v0 = tensor[ie + de, ir + dr, iw + dw, iff]
                v1 = tensor[ie + de, ir + dr, iw + dw, iff + 1]
                acc = acc + we * wr * ww * ((1.0 - t_f) * v0 + t_f * v1)
    return np.where(tf_scalar <= 0.0, 0.0, acc)


def _grid_frac(temps, grid_low: float, step: float, grid_count: int):
    """_grid_position 的向量版：返回 ({下标数组}, {比例数组})。"""
    pos = (np.asarray(temps, dtype=float) - grid_low) / step
    i0 = np.floor(pos)
    under = i0 < 0.0
    over = i0 > grid_count - 2
    index = np.clip(i0, 0.0, grid_count - 2).astype(np.int64)
    frac = np.where(under, 0.0, pos - index)
    frac = np.where(over, 1.0, frac)
    return index, frac


def _interp_axis1(table, index, frac):
    """按行插值：table 为 (A, G)，index/frac 为 (A, G) 或 (G,)。"""
    v0 = np.take_along_axis(table, index, axis=1)
    v1 = np.take_along_axis(table, index + 1, axis=1)
    return v0 * (1.0 - frac) + v1 * frac


def _end_penalty_vec(final_temp, target: float, tol: float):
    """_end_penalty 的向量版。"""
    final_temp = np.asarray(final_temp, dtype=float)
    soft = PLAN_SOFT_PENALTY * (target - final_temp)
    hard = (PLAN_SOFT_PENALTY * tol
            + PLAN_HARD_PENALTY * (target - tol - final_temp))
    return np.where(final_temp >= target, 0.0,
                    np.where(final_temp >= target - tol, soft, hard))


def _interp_on_row(row: list, x: float, grid_low: float, step: float,
                grid_count: int) -> float:
    """在一行网格上线性插值（标量版，用于单点复核）。"""
    i, frac = _grid_position(x, grid_low, step, grid_count)
    return row[i] * (1.0 - frac) + row[i + 1] * frac


def _end_penalty(final_temp: float, target: float, tol: float) -> float:
    """终端罚: 到温 0 罚 / 容差内软罚 / 容差外陡坡（标量版）。"""
    if final_temp >= target:
        return 0.0
    if final_temp >= target - tol:
        return PLAN_SOFT_PENALTY * (target - final_temp)
    return PLAN_SOFT_PENALTY * tol + PLAN_HARD_PENALTY * (target - tol - final_temp)


def _simulate_stage(action_index: int, t_start: float, ts_stage: int, substeps: int,
             plan_ctx: dict, k: int):
    """单阶段前向 Euler 积分, 返回 (阶段末温度, 阶段电费)。

    标量参考实现：DP 热路径走 _simulate_stage_all()（批量版，逐位等价），
    本函数保留给单点复核与测试。
    """
    heat_row = plan_ctx["heat_table"][k][action_index]
    power_row = plan_ctx["power_table"][k][action_index]
    loss_row = plan_ctx["loss_table"][k]
    gain_row = plan_ctx["gain_table"][k]
    solar_w = plan_ctx["solar_stage"][k]
    grid_low = plan_ctx["grid_low"]
    step = plan_ctx["grid_step"]
    grid_count = plan_ctx["grid_count"]
    sub_h = plan_ctx["substep_hours"]
    cap = plan_ctx["cap"]

    t = t_start
    cost = 0.0
    for s in range(substeps):
        mid = ts_stage + int(round((s + 0.5) * sub_h * 3600.0))
        price = electricity_price(plan_ctx["prices"], plan_ctx["anchor"], mid)
        i, frac = _grid_position(t, grid_low, step, grid_count)
        # 注意: heat/power 行可能是 numpy 数组, 取标量再算, 保证与批量版同序
        q = float(heat_row[i]) * (1.0 - frac) + float(heat_row[i + 1]) * frac
        p = float(power_row[i]) * (1.0 - frac) + float(power_row[i + 1]) * frac
        ql = loss_row[i] * (1.0 - frac) + loss_row[i + 1] * frac
        qg = gain_row[i] * (1.0 - frac) + gain_row[i + 1] * frac
        net = (q - plan_ctx["k_loss"] * ql - qg
               + solar_w - plan_ctx.get("q_bias_w", 0.0))
        t = t + net * sub_h * 3600.0 / cap
        if t > plan_ctx["grid_high"]:
            t = plan_ctx["grid_high"]
        cost += price * p * sub_h / 1000.0
    return t, cost


def _simulate_stage_all(t_start_c, ts_stage: int, substeps: int,
                        plan_ctx: dict, k: int):
    """一个阶段内「所有动作 × 所有起点温度」的批量前向 Euler。

    返回 (end_temps, stage_costs)，形状 (动作数, len(t_start_c))。运算次序与
    _simulate_stage 完全相同（float64），因此结果逐位一致。
    """
    heat_tab = plan_ctx["heat_table"][k]
    power_tab = plan_ctx["power_table"][k]
    loss_row = plan_ctx["loss_table"][k]
    gain_row = plan_ctx["gain_table"][k]
    solar_w = plan_ctx["solar_stage"][k]
    grid_low = plan_ctx["grid_low"]
    step = plan_ctx["grid_step"]
    grid_count = plan_ctx["grid_count"]
    sub_h = plan_ctx["substep_hours"]
    cap = plan_ctx["cap"]
    k_loss = plan_ctx["k_loss"]
    bias = plan_ctx.get("q_bias_w", 0.0)
    grid_high = plan_ctx["grid_high"]
    price_row = plan_ctx["price_table"][k]

    t = np.repeat(np.asarray(t_start_c, dtype=float)[None, :],
                  heat_tab.shape[0], axis=0)
    cost = np.zeros_like(t)
    for s in range(substeps):
        price = price_row[s]
        i, frac = _grid_frac(t, grid_low, step, grid_count)
        q = _interp_axis1(heat_tab, i, frac)
        p = _interp_axis1(power_tab, i, frac)
        ql = loss_row[i] * (1.0 - frac) + loss_row[i + 1] * frac
        qg = gain_row[i] * (1.0 - frac) + gain_row[i + 1] * frac
        net = q - k_loss * ql - qg + solar_w - bias
        t = np.minimum(t + net * sub_h * 3600.0 / cap, grid_high)
        cost = cost + price * p * sub_h / 1000.0
    return t, cost


def _build_model_tables(plan_ctx: dict) -> None:
    """按每个阶段的预报工况预建 q/p/失热/得热表 + 每阶段太阳得热标量。

    loss_pos 与 gain_neg 分开: k_loss 只乘 loss_pos(见 pool 模块说明)。
    solar 与水温无关, 按阶段存一个标量即可。

    表都是 numpy 数组: heat/power 为 (动作数, 网格点数)，loss/gain 为 (网格点数,)。
    """
    grid_low = plan_ctx["grid_low"]
    step = plan_ctx["grid_step"]
    grid_count = plan_ctx["grid_count"]
    temps = grid_low + np.arange(grid_count, dtype=float) * step
    q_tensor = _pump_tensor("q")
    p_tensor = _pump_tensor("p")
    freqs = np.asarray(plan_ctx["frequencies"], dtype=float)[:, None]
    temps_row = temps[None, :]
    q_all = []
    p_all = []
    ql_all = []
    qg_all = []
    solar_all = []
    for env in plan_ctx["stage_weather"]:
        q_all.append(_pump_interp(q_tensor, env["t_env"], env["rh"],
                                  temps_row, freqs))
        p_all.append(_pump_interp(p_tensor, env["t_env"], env["rh"],
                                  temps_row, freqs))
        loss_row = np.empty(grid_count, dtype=float)
        gain_row = np.empty(grid_count, dtype=float)
        solar_w = 0.0
        for i in range(grid_count):
            terms = pool_terms(temps[i], env, plan_ctx["settings"],
                               plan_ctx["area_m2"], plan_ctx["depth_m"])
            loss_row[i] = terms["loss_pos"]
            gain_row[i] = terms["gain_neg"]
            solar_w = terms["solar"]
        ql_all.append(loss_row)
        qg_all.append(gain_row)
        solar_all.append(solar_w)
    plan_ctx["heat_table"] = q_all
    plan_ctx["power_table"] = p_all
    plan_ctx["loss_table"] = ql_all
    plan_ctx["gain_table"] = qg_all
    plan_ctx["solar_stage"] = solar_all


def _build_price_table(plan_ctx: dict) -> None:
    """按 (阶段, 子步中点) 预算电价: substep x stage 个点, 而不是 DP 里逐次取。

    电价是 1 h 一点, 阶段内多个子步常常同价; 预算后 DP 内层不再调用
    electricity_price(), 与逐点子步的取值结果完全相同。
    """
    n_stages = plan_ctx["n_stages"]
    substep_hours = plan_ctx["substep_hours"]
    stage_hours = plan_ctx["stage_hours"]
    table = []
    for stage in range(n_stages):
        substeps = (plan_ctx["substeps_last"] if stage == n_stages - 1
                    else plan_ctx["substeps_full"])
        stage_ts = plan_ctx["ts_now"] + int(round(stage * stage_hours * 3600.0))
        table.append([
            electricity_price(plan_ctx["prices"], plan_ctx["anchor"],
                              stage_ts + int(round((s + 0.5) * substep_hours * 3600.0)))
            for s in range(substeps)])
    plan_ctx["price_table"] = table


def simulate_plan(plan_ctx: dict, start_temp_c: float, freq_at) -> list:
    """前向回放计划轨迹(仅日志/诊断)。freq_at(stage, temp) 给出该阶段频率。"""
    stages = []
    water_temp_c = start_temp_c
    for stage in range(plan_ctx["n_stages"]):
        stage_start_ts = plan_ctx["ts_now"] + int(
            round(stage * plan_ctx["stage_hours"] * 3600.0))
        substeps = plan_ctx["substeps_last"] if stage == plan_ctx["n_stages"] - 1 \
            else plan_ctx["substeps_full"]
        freq_hz = freq_at(stage, water_temp_c)
        stage_start_temp_c = water_temp_c
        energy_wh = 0.0
        cost_yuan = 0.0
        weather = plan_ctx["stage_weather"][stage]
        for s in range(substeps):
            mid_ts = stage_start_ts + int(
                round((s + 0.5) * plan_ctx["substep_hours"] * 3600.0))
            price = electricity_price(plan_ctx["prices"], plan_ctx["anchor"],
                                      mid_ts)
            heat_w = pump.heat_q(weather["t_env"], weather["rh"],
                                 water_temp_c, freq_hz)
            power_w = pump.heat_p(weather["t_env"], weather["rh"],
                                  water_temp_c, freq_hz)
            terms = pool_terms(water_temp_c, weather, plan_ctx["settings"],
                               plan_ctx["area_m2"], plan_ctx["depth_m"])
            net_w = heat_w - net_loss_w(terms, plan_ctx["k_loss"],
                                        plan_ctx.get("q_bias_w", 0.0))
            water_temp_c += net_w * plan_ctx["substep_hours"] * 3600.0 / plan_ctx["cap"]
            if water_temp_c > plan_ctx["grid_high"]:
                water_temp_c = plan_ctx["grid_high"]
            energy_wh += power_w * plan_ctx["substep_hours"]
            cost_yuan += price * power_w * plan_ctx["substep_hours"] / 1000.0
        stages.append({"stage": stage, "freq_hz": freq_hz,
                       "t_start": stage_start_temp_c,
                       "t_end": water_temp_c, "energy_wh": energy_wh,
                       "planned_cost_yuan": cost_yuan})
    return stages


def plan_frequencies(start_temp_c: float, ts_now: int, elapsed_hours: float,
                     settings: dict, prices: list, anchor: int,
                     forecast: dict, k_loss: float,
                     k_loss_se: float = 0.0) -> dict:
    """反向 DP: 在规划预算内求最优频率序列(只执行首段)。

    返回的 fastest_hours / countdown_hours 在每一条能正常返回的路径上都会被
    赋真实值; send_outputs() 里还会再检查一次范围, 不存在用 -1 顶替 0 的分支。

    可行性判定用保守上界 k_hi = k_loss + 2*se, 再留 feasibility_margin_c;
    DP 本身仍用点估计 k_loss(否则规划会过度保守)。
    """
    target_temp_c = settings["target_temp_c"]
    time_budget_h = settings["time_budget_h"]
    freq_min_hz = settings["freq_min_hz"]
    freq_max_hz = settings["freq_max_hz"]
    heat_capacity = settings["heat_capacity_j_per_k"]
    stage_hours = CONTROL_STEP_S / 3600.0
    substep_hours = PLAN_SUBSTEP_MIN / 60.0
    margin_c = float(settings.get("feasibility_margin_c", 0.0))
    k_hi = float(k_loss) + 2.0 * max(float(k_loss_se), 0.0)

    hours_left = time_budget_h - elapsed_hours
    if hours_left <= EPS_END:
        link.fail(FAULT_INFEASIBLE,
                  "剩余可规划时间 %.3fh <= 0(已用 %.3fh / 预算 %.2fh)"
                  % (hours_left, elapsed_hours, time_budget_h))

    # 满频可行性(退出判据, 用 k_hi) + 最快到温时间(5004, 用点估计)
    full_power = simulate_full_power_heating(
        start_temp_c, hours_left, settings, k_hi, forecast,
        ts_now, freq_max_hz)
    result = {
        "ok": False, "reason": "", "first_frequency_hz": -1.0,
        "stage_count": 0, "planned_cost_yuan": -1.0,
        "final_temp_c": start_temp_c, "reached": False, "stages": [],
        "full_power_end_temp": full_power["end_temp"],
        "required_end_temp": target_temp_c,
        "fastest_hours": fastest_heating_hours(
            start_temp_c, settings, k_loss, forecast, ts_now,
            freq_max_hz),
        "countdown_hours": ETA_UNSET,
        "k_hi": k_hi,
    }
    temperature_gap = target_temp_c - start_temp_c
    tolerance_c = max((1.0 - PLAN_TARGET_REACH_FRAC) * temperature_gap,
                      PLAN_TOLERANCE_C)
    result["required_end_temp"] = target_temp_c - tolerance_c
    if full_power["end_temp"] < target_temp_c - tolerance_c - margin_c:
        result["reason"] = "infeasible"
        result["countdown_hours"] = int(math.ceil(hours_left - EPS_END))
        return result

    # 剩余不足一个控制步时只规划一个"末段"(长度 = 剩余时间), 不提前判死
    stage_count = max(1, int(math.ceil(hours_left / stage_hours - EPS_END)))
    if stage_count > PLAN_MAX_STAGES:
        link.fail(FAULT_CONFIG, "DP 阶段数异常: %d (剩余 %.2fh > 1050 产品上限 %.0fh)"
                  % (stage_count, hours_left, PLAN_MAX_STAGES * stage_hours))
    last_stage_hours = hours_left - (stage_count - 1) * stage_hours
    substeps_full = max(1, int(round(stage_hours / substep_hours)))
    substeps_last = max(1, int(round(last_stage_hours / substep_hours)))
    stage_weather = []
    for stage in range(stage_count):
        stage_ts = ts_now + int(round(stage * stage_hours * 3600.0))
        stage_weather.append(forecast_conditions(forecast, stage_ts))

    frequencies = frequency_actions(freq_min_hz, freq_max_hz)
    grid_count = PLAN_TEMP_GRID
    # 状态网格必须落在制热表标定域内: 超域不做钳位外推。
    grid_low = max(min(start_temp_c, target_temp_c) - PLAN_GRID_MARGIN_C,
                   link.TABLE_T_WATER_LO)
    grid_high = min(max(start_temp_c, target_temp_c) + PLAN_GRID_MARGIN_C,
                    link.TABLE_T_WATER_HI)
    grid_step = (grid_high - grid_low) / (grid_count - 1)

    plan_ctx = {
        "target": target_temp_c, "cap": heat_capacity,
        "substep_hours": substep_hours, "stage_hours": stage_hours,
        "ts_now": ts_now, "k_loss": k_loss,
        "q_bias_w": float(settings.get("q_bias_w", 0.0)),
        "settings": settings,
        "prices": prices, "anchor": anchor,
        "area_m2": settings["area_m2"], "depth_m": settings["depth_m"],
        "frequencies": frequencies, "stage_weather": stage_weather,
        "grid_low": grid_low, "grid_step": grid_step,
        "grid_count": grid_count, "grid_high": grid_high,
        "n_stages": stage_count, "substeps_full": substeps_full,
        "substeps_last": substeps_last,
    }
    _build_model_tables(plan_ctx)
    _build_price_table(plan_ctx)

    # cost_to_go[stage][grid] = 从该状态走到终点还要多少电费
    grid_temps = grid_low + np.arange(grid_count, dtype=float) * grid_step
    cost_to_go = [np.zeros(grid_count, dtype=float) for _ in range(stage_count + 1)]
    chosen_actions = [np.zeros(grid_count, dtype=np.int64) for _ in range(stage_count)]
    cost_to_go[stage_count] = _end_penalty_vec(grid_temps, target_temp_c, grid_step)

    action_count = len(frequencies)
    for stage in range(stage_count - 1, -1, -1):
        stage_start_ts = ts_now + int(round(stage * stage_hours * 3600.0))
        substeps = substeps_last if stage == stage_count - 1 else substeps_full
        next_cost = cost_to_go[stage + 1]
        # 所有动作一次算完：end_temps/stage_cost 形状 (动作数, 网格点数)
        end_temps, stage_cost = _simulate_stage_all(
            grid_temps, stage_start_ts, substeps, plan_ctx, stage)
        next_i, next_frac = _grid_frac(end_temps, grid_low, grid_step, grid_count)
        tail = (next_cost[next_i] * (1.0 - next_frac)
                + next_cost[next_i + 1] * next_frac)
        total = stage_cost + tail
        # 逐动作比较以保持「同价取低频」的原始语义（total < best - 1e-12）
        best_cost = np.full(grid_count, INF, dtype=float)
        best_action = np.zeros(grid_count, dtype=np.int64)
        for action in range(action_count):
            better = total[action] < best_cost - 1e-12
            best_cost = np.where(better, total[action], best_cost)
            best_action = np.where(better, action, best_action)
        cost_to_go[stage] = best_cost
        chosen_actions[stage] = best_action

    # 首段用真实 start_temp_c 重新评估
    substeps_first = substeps_last if stage_count == 1 else substeps_full
    first_end, first_cost = _simulate_stage_all(
        [start_temp_c], ts_now, substeps_first, plan_ctx, 0)
    if stage_count == 1:
        first_total = first_cost[:, 0] + _end_penalty_vec(
            first_end[:, 0], target_temp_c, grid_step)
    else:
        fi, ff = _grid_frac(first_end[:, 0], grid_low, grid_step, grid_count)
        nl = cost_to_go[1]
        first_total = first_cost[:, 0] + nl[fi] * (1.0 - ff) + nl[fi + 1] * ff
    best_cost = INF
    best_action = 0
    for action in range(action_count):
        if first_total[action] < best_cost - 1e-12:
            best_cost = float(first_total[action])
            best_action = action

    # 罚金压过电费时(压线兜底), 直接用满频
    first_weather = stage_weather[0]
    electricity_bound_yuan = 3.0 * pump.heat_p(
        first_weather["t_env"], first_weather["rh"], start_temp_c,
        freq_max_hz) * hours_left / 1000.0
    penalty_dominated = best_cost >= electricity_bound_yuan
    if penalty_dominated:
        best_action = action_count - 1

    result["ok"] = True
    result["reason"] = "ok"
    result["first_frequency_hz"] = frequencies[best_action]
    result["planned_cost_yuan"] = min(best_cost, electricity_bound_yuan)
    result["stage_count"] = stage_count

    if penalty_dominated:
        result["stages"] = simulate_plan(plan_ctx, start_temp_c,
                                        lambda stage, temp: freq_max_hz)
    else:
        def freq_at(stage, temp):
            grid, _frac = _grid_position(temp, grid_low, grid_step, grid_count)
            return frequencies[chosen_actions[stage][grid]]
        result["stages"] = simulate_plan(plan_ctx, start_temp_c, freq_at)

    result["final_temp_c"] = result["stages"][-1]["t_end"]
    result["reached"] = result["final_temp_c"] >= target_temp_c - EPS_END
    reached_hours = 0.0
    for stage_plan in result["stages"]:
        reached_hours += last_stage_hours \
            if stage_plan["stage"] == stage_count - 1 else stage_hours
        if stage_plan["t_end"] >= target_temp_c - EPS_END:
            break
    result["countdown_hours"] = int(
        min(65535, int(math.ceil(reached_hours - EPS_END))))
    return result


# ================================================================ 单周期决策
def new_controller_state() -> dict:
    """控制器跨周期状态。"""
    return {
        "mode": MODE_IDLE,
        "k_loss": K_LOSS_INIT,
        "k_loss_se": 0.0,
        "q_bias_w": 0.0,
        "k_loss_stale_h": 0.0,
        "capacity_ratio": 1.0,
        "infeasible_streak": 0,
        "installation": pool.INSTALL_OUTDOOR,
        "t_wall_c": None,           # M2 池壁温度（None = 用参数里的 t_wall0_c）
        "t_wall_t_s": None,         # 上次更新 t_wall_c 的时刻
        "installation_mode": "auto",
        "installation_confidence": 0.0,
        "installation_streak": 0,
        "installation_switches": 0,
        "installation_latched_until_h": 0.0,
        "last_frequency_hz": 0.0,
        "step_count": 0,
        "planned_cost_yuan": 0.0,
        "full_power_end_temp": FULL_POWER_END_UNSET,
        "countdown_hours": ETA_UNSET,
        "time_budget_h": 0.0,        # 规划预算 h, 由 prepare_before_loop() 写入
    }


def countdown_hours(state: dict, hours: int) -> int:
    """5005 预计完成加热时间: 协议要求只减不增, 取历史最小值。"""
    plan_h = min(int(hours), state["countdown_hours"])
    state["countdown_hours"] = plan_h
    return plan_h


def make_decision(mode: int, freq_hz: float, fault: int, reached: bool,
         exit_reason: str, k_loss: float, full_power_end_temp: float,
         fastest_hours: int, countdown_hours: int,
         planned_cost_yuan: float) -> dict:
    """组装一次控制周期的输出(所有字段都是已校验过的真实值)。"""
    return {"mode": mode, "freq_hz": freq_hz, "fault": fault,
            "reached": reached, "exit_reason": exit_reason,
            "k_loss": k_loss,
            "full_power_end_temp": full_power_end_temp,
            "fastest_hours": fastest_hours,
            "countdown_hours": countdown_hours,
            "planned_cost_yuan": planned_cost_yuan}


def decide_frequency(frame: dict, settings: dict, prices: list, anchor: int,
                 forecast: dict, samples: list, state: dict, start_ts: int,
                 calib: bool = True) -> dict:
    """一次控制周期: 门禁 -> 校正 -> DP -> 平滑 -> 输出。

    calib=False 用于启动后的第一个周期: k_loss 刚在 prepare_before_loop() 里用同一批采样
    校准过, 不再重复平滑一次。
    """
    ts = frame["ts"]
    water_temp_c = frame["t_water"]
    target = settings["target_temp_c"]
    elapsed_hours = (ts - start_ts) / 3600.0

    # ---- 门禁 ----
    if settings["ai_enabled"] == 0:
        state["mode"] = MODE_IDLE
        link.log("CTRL", "AI 不输出: 1000开关机=%d 1001设定模式=%d 1051AI模式=%d"
                         " 1039AI使能=%d(0=无 / 1=有)"
                 % (settings["power_on"], settings["set_mode"], settings["ai_mode"],
                    settings["ai_ver_sel"]))
        return make_decision(MODE_IDLE, 0.0, FAULT_NONE, False, "AI_DISABLED",
                    state["k_loss"], water_temp_c, 0, countdown_hours(state, 0), 0.0)

    if water_temp_c >= target - EPS_END:
        state["mode"] = MODE_REACHED
        link.log("CTRL", "到温: 水温 %.2fC >= 目标 %.0fC, 已运行 %.2fh"
                 % (water_temp_c, target, elapsed_hours))
        return make_decision(MODE_REACHED, 0.0, FAULT_NONE, True, "REACHED",
                    state["k_loss"], water_temp_c, 0, countdown_hours(state, 0), 0.0)

    if frame["sys_status"] & (1 << 9):
        state["mode"] = MODE_EXIT_INFEASIBLE
        link.log("CTRL", "主控报制热故障: 1224=0x%04X bit9=1, 停止 AI 输出"
                 % frame["sys_status"])
        return make_decision(MODE_EXIT_INFEASIBLE, 0.0, FAULT_INFEASIBLE, False,
                    "EXIT_INFEASIBLE", state["k_loss"], water_temp_c, 0,
                    countdown_hours(state, 0), 0.0)

    hours_left = settings["time_budget_h"] - elapsed_hours
    if hours_left <= 0.0:
        # 规划预算用尽仍未到温: 语义上就是"不可行"(停机 + 故障码 2),
        # 不是数据/配置错误, 所以按正常退出处理, 不抛致命异常。
        state["mode"] = MODE_EXIT_INFEASIBLE
        link.log("CTRL", "到温预算用尽: 已用 %.2fh >= 规划预算 %.2fh(1050=%.0fh),"
                         " 水温 %.2fC < 目标 %.0fC, 停止 AI 输出"
                 % (elapsed_hours, settings["time_budget_h"], settings["ramp_h"],
                    water_temp_c, target))
        return make_decision(MODE_EXIT_INFEASIBLE, 0.0, FAULT_INFEASIBLE, False,
                    "EXIT_INFEASIBLE", state["k_loss"],
                    water_temp_c, 0, countdown_hours(state, 0), 0.0)

    link.log("CTRL", "开始进入控制: 第 %d 周期, 已运行 %.2fh, 水温 %.2fC -> 目标"
                     " %.0fC(还差 %+.2fC), 环温 %.2fC, 实际运行 %.0fHz/%.0fW,"
                     " 上次命令 %.0fHz, k_loss=%.3f, 剩余预算 %.2fh"
             % (state["step_count"] + 1, elapsed_hours, water_temp_c, target,
                target - water_temp_c, frame["t_env"], frame["freq_hz"],
                frame["power_w"], state["last_frequency_hz"], state["k_loss"], hours_left))

    # ---- k_loss 校正: 滚动窗口(默认 12h), 窗口最小二乘 ----
    if calib:
        previous_factor = state["k_loss"]
        window = last_window_samples(samples, ts, CALIBRATION_WINDOW_H)
        info = estimate_k_loss(window, settings, previous_factor)
        if info["ok"]:
            state["k_loss"] = info["k"]
            state["k_loss_se"] = info["k_se"]
            state["q_bias_w"] = info["q_bias"]
            state["k_loss_stale_h"] = 0.0
        else:
            state["k_loss_stale_h"] = (state.get("k_loss_stale_h", 0.0)
                                       + CONTROL_STEP_S / 3600.0)
            if state["k_loss_stale_h"] >= CALIBRATION_STALE_H:
                link.log("WARN", "k_loss 已 %.0fh 没有有效窗口, 沿用 %.3f(se=%.3f): %s"
                         % (state["k_loss_stale_h"], state["k_loss"],
                            state["k_loss_se"], info["reason"]))
            if str(settings.get("calibration_policy", "strict")) == "strict":
                link.fail(FAULT_MODEL, "k_loss 校正不可用: %s" % info["reason"])
        settings["q_bias_w"] = state["q_bias_w"]
        settings["k_loss_se"] = state["k_loss_se"]
        link.log("CALIB", "k_loss 校正: %s, %d 区间/%.2fh, 模型制热 %.2fkWh,"
                          " 水体实存 %.2fkWh, 名义散热 %.2fkWh, 太阳 %.2fkWh,"
                          " k_raw=%.3f se=%.3f, 采用 %.3f(上次 %.3f), q_bias=%.0fW"
                 % ("有效" if info["ok"] else "无效(" + info["reason"] + ")",
                    info["n"], info["span_h"], info["e_heat_wh"] / 1000.0,
                    info["e_meas_wh"] / 1000.0, info["e_loss_wh"] / 1000.0,
                    info["e_solar_wh"] / 1000.0, info["k_raw"], info["k_se"],
                    state["k_loss"], previous_factor, state["q_bias_w"]))

    # ---- DP ----
    link.log("DP", "求解: %.2fC -> %.0fC, 剩余 %.2fh, 电价 %.3f~%.3f 元/kWh,"
                   " 动作 %.0f~%.0fHz/%.0fHz"
             % (water_temp_c, target, hours_left, min(prices), max(prices),
                settings["freq_min_hz"], settings["freq_max_hz"], ACTION_FREQ_STEP_HZ))
    plan = plan_frequencies(water_temp_c, ts, elapsed_hours, settings, prices, anchor,
                            forecast, state["k_loss"],
                            k_loss_se=state.get("k_loss_se", 0.0))
    if not plan["ok"]:
        if plan["reason"] != "infeasible":
            link.fail(FAULT_INFEASIBLE, "DP 失败(%s): 剩余 %.2fh, 已用 %.2fh"
                      % (plan["reason"], hours_left, elapsed_hours))
        streak = state.get("infeasible_streak", 0) + 1
        state["infeasible_streak"] = streak
        need = int(settings.get("infeasible_confirm_steps", 1))
        link.log("DP", "不可行(%d/%d): 满频(k_hi=%.3f)跑完剩余 %.2fh 只能到 %.2fC,"
                       " 允许下限 %.2fC"
                 % (streak, need, plan.get("k_hi", state["k_loss"]), hours_left,
                    plan["full_power_end_temp"], plan["required_end_temp"]))
        if streak < need:
            # 单周期不足以判死: 维持上一条命令(或满频), 下一周期再确认
            hold_hz = (state["last_frequency_hz"]
                       if state["last_frequency_hz"] > 0.0
                       else settings["freq_max_hz"])
            state["mode"] = MODE_HEATING
            return make_decision(MODE_HEATING, float(hold_hz), FAULT_NONE, False, "",
                                 state["k_loss"], plan["full_power_end_temp"],
                                 plan["fastest_hours"],
                                 countdown_hours(state, plan["countdown_hours"]), 0.0)
        state["mode"] = MODE_EXIT_INFEASIBLE
        return make_decision(MODE_EXIT_INFEASIBLE, 0.0, FAULT_INFEASIBLE, False,
                    "EXIT_INFEASIBLE", state["k_loss"],
                    plan["full_power_end_temp"], plan["fastest_hours"],
                    countdown_hours(state, plan["countdown_hours"]), 0.0)
    state["infeasible_streak"] = 0

    eta_plan = countdown_hours(state, plan["countdown_hours"])
    link.log("DP", "最优: 首段 %.0fHz, 计划电费 %.2f 元, 计划终点 %.2fC(%s),"
                   " 满频终点 %.2fC"
             % (plan["first_frequency_hz"], plan["planned_cost_yuan"], plan["final_temp_c"],
                "到温" if plan["reached"] else "未到温", plan["full_power_end_temp"]))

    # ---- 平滑/取整/钳位 ----
    optimal_hz = plan["first_frequency_hz"]
    previous_hz = state["last_frequency_hz"]
    mixed_hz = COMMAND_SMOOTH_ALPHA * optimal_hz + (1.0 - COMMAND_SMOOTH_ALPHA) * previous_hz
    requested_hz = float(round(mixed_hz))
    freq_min_hz = settings["freq_min_hz"]
    freq_max_hz = settings["freq_max_hz"]
    note = "在 [%.0f, %.0f]Hz 内" % (freq_min_hz, freq_max_hz)
    if requested_hz < freq_min_hz:
        requested_hz = freq_min_hz
        note = "低于下限 -> 抬到 %.0fHz" % freq_min_hz
    if requested_hz > freq_max_hz:
        requested_hz = freq_max_hz
        note = "高于上限 -> 压到 %.0fHz" % freq_max_hz
    cmd = int(link.check_data(requested_hz, freq_min_hz, freq_max_hz,
                              FAULT_MODEL, "5000 频率命令 Hz"))
    link.log("CTRL", "平滑: %.2f x DP %.1fHz + %.2f x 上次 %.1fHz = %.2fHz"
                     " -> 取整 %dHz(%s)"
             % (COMMAND_SMOOTH_ALPHA, optimal_hz, 1.0 - COMMAND_SMOOTH_ALPHA, previous_hz,
                mixed_hz, cmd, note))

    state.update({"mode": MODE_HEATING, "last_frequency_hz": float(cmd),
               "step_count": state["step_count"] + 1,
               "planned_cost_yuan": plan["planned_cost_yuan"],
               "full_power_end_temp": plan["full_power_end_temp"]})
    return make_decision(MODE_HEATING, float(cmd), FAULT_NONE, False, "",
                state["k_loss"], plan["full_power_end_temp"],
                plan["fastest_hours"],
                eta_plan, plan["planned_cost_yuan"])


# ================================================================ 下发
def send_outputs(out: dict, settings: dict) -> None:
    """按运行模式组装 5000~5005 的下发值(写寄存器与日志都在 link 里)。"""
    heating = out["mode"] == MODE_HEATING
    link.write_outputs(out["freq_hz"] if heating else None,
                       settings["eco_level"] if heating else 0,
                       out["fault"], out["fastest_hours"],
                       out["countdown_hours"])


# ================================================================ 时间推进
def advance_simulation(seconds: float, target_ts: int) -> None:
    """让仿真器推进 seconds 仿真秒, 轮询到 target_ts 为止。

    seconds 通常是控制步 CONTROL_STEP_S; 预热阶段可能只要推进一小截, 所以按
    传入值推进, 不写死控制步长。

    只是触发; 推进是否完成靠轮询 link.sim_time() 判断: 还没到目标时刻就暂停
    SIM_POLL_WAIT_S 真实秒再看。超过上限说明时间没有流动(speed=0 或仿真器卡住),
    按 FAULT_TIMING 终止, 不做无限等待。
    """
    try:
        sim.set_time_step(seconds)
    except (RuntimeError, OSError, ValueError) as e:
        link.fail(link.FAULT_TIMING, "触发仿真推进失败: %s" % e)
    for _ in range(SIM_MAX_POLLS):
        if link.sim_time() >= target_ts:
            return
        time.sleep(SIM_POLL_WAIT_S)
    link.fail(link.FAULT_TIMING,
              "仿真 %.0f 仿真秒未在 %.0f 真实秒内完成(目标 ts=%d, 当前 ts=%d)"
              % (seconds, SIM_MAX_POLLS * SIM_POLL_WAIT_S, target_ts,
                 link.sim_time()))


# ================================================================ 主循环
TRACE_COLS = [
    "t_s", "ts", "mode", "t_water", "t_env", "rh", "freq_run", "freq_cmd",
    "k_loss", "power_w", "price_yuan_kwh", "planned_cost_yuan",
    "full_power_end_temp", "countdown_hours",
    "solar_w_m2", "q_loss_pos_w", "q_solar_w", "k_loss_se", "q_bias_w",
    "installation",
]


def _format_csv_value(x) -> str:
    if isinstance(x, float):
        return "%.6g" % x
    return str(x)


def save_trace(rows: list) -> pathlib.Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = TRACE_DIR / "trace.csv"
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        f.write(",".join(TRACE_COLS) + "\n")
        for row in rows:
            f.write(",".join(_format_csv_value(x) for x in row) + "\n")
    return csv_path


def make_trace_row(frame: dict, prices: list, anchor: int, state: dict,
               start_ts: int, forecast: dict, settings: dict = None) -> list:
    """一行 trace, 与 TRACE_COLS 对齐。"""
    env = forecast_conditions(forecast, frame["ts"]) if forecast else None
    rh = env["rh"] if env else ""      # 门禁直接收尾时没读预报
    if prices:
        price = electricity_price(prices, anchor, frame["ts"])
    else:
        price = ""          # 门禁直接收尾时没读电价
    solar = env.get("solar_w_m2", 0.0) if env else 0.0
    q_loss_pos = 0.0
    q_solar = 0.0
    if env is not None and settings is not None:
        terms = pool_terms(frame["t_water"], env, settings,
                           settings["area_m2"], settings["depth_m"])
        q_loss_pos = terms["loss_pos"]
        q_solar = terms["solar"]
    return [frame["ts"] - start_ts, frame["ts"], state["mode"],
            frame["t_water"], frame["t_env"], rh, frame["freq_hz"],
            state["last_frequency_hz"], state["k_loss"], frame["power_w"], price,
            state["planned_cost_yuan"], state["full_power_end_temp"],
            state["countdown_hours"], solar, q_loss_pos, q_solar,
            state.get("k_loss_se", 0.0), state.get("q_bias_w", 0.0),
            int(state.get("installation", pool.INSTALL_OUTDOOR))]


def make_gate_decision(skip: str, frame: dict, state: dict) -> dict:
    """门禁挡下时的输出(都不写 5000)。"""
    water_temp_c = frame["t_water"]
    if skip == "REACHED":
        return make_decision(MODE_REACHED, None, FAULT_NONE, True, "REACHED",
                    state["k_loss"], water_temp_c, 0, countdown_hours(state, 0), 0.0)
    if skip == "AI_DISABLED":
        return make_decision(MODE_IDLE, None, FAULT_NONE, False, "AI_DISABLED",
                    state["k_loss"], water_temp_c, 0, countdown_hours(state, 0), 0.0)
    return make_decision(MODE_EXIT_INFEASIBLE, None, FAULT_INFEASIBLE, False,
                "EXIT_INFEASIBLE", state["k_loss"], water_temp_c, 0,
                countdown_hours(state, 0), 0.0)


def _finish_run(exit_reason: str, rows: list, settings: dict, state: dict) -> str:
    """收尾: 写 trace + 打印一行摘要。"""
    csv_path = save_trace(rows)
    link.log("OUT", "trace 已写入 %s (%d 行)" % (csv_path, len(rows)))
    if rows:
        last = rows[-1]
        print(">>> %s: mode=%d t_water=%.2fC (target %.0fC) k_loss=%.3f"
              " steps=%d rows=%d frames=%d"
              % (exit_reason, last[2], last[3], settings["target_temp_c"],
                 state["k_loss"], state["step_count"], len(rows), link.g_n_tx))
    else:
        print(">>> %s: no trace rows (frames=%d)" % (exit_reason,
                                                     link.g_n_tx))
    return exit_reason


def control_loop(plan_ctx: dict) -> str:
    """控制循环: 每 CONTROL_STEP_S 仿真秒跑一次决策, 直到退出条件。

    plan_ctx 来自 prepare_before_loop(): 已含预热后的第一帧、配置、电价、预报、k_loss 与规划
    预算, 所以第一次循环不再重复读数, 也不再重复校准 k_loss。
    """
    state = plan_ctx["st"]
    frame = plan_ctx["frame"]
    start_ts = plan_ctx["start_ts"]
    settings = plan_ctx["cfg"]
    prices = plan_ctx["prices"]
    anchor = plan_ctx["anchor"]
    forecast = plan_ctx["fc"]
    samples = plan_ctx["hist"]
    rows = plan_ctx["rows"]

    # ---- 门禁挡下的情形: 不下发频率, 按语义收尾 ----
    if plan_ctx["skip"]:
        out = make_gate_decision(plan_ctx["skip"], frame, state)
        send_outputs(out, settings)
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast, settings))
        link.log("CTRL", "退出: %s" % out["exit_reason"])
        return _finish_run(out["exit_reason"], rows, settings, state)

    # ---- 满频在数据覆盖内也到不了: 停机 + 5003=2 + 5004=65535 ----
    if not plan_ctx["ok"]:
        state["mode"] = MODE_EXIT_INFEASIBLE
        link.write_outputs(None, 0, FAULT_INFEASIBLE, 65535,
                           countdown_hours(state, 0))
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast, settings))
        link.log("CTRL", "退出: EXIT_INFEASIBLE")
        return _finish_run("EXIT_INFEASIBLE", rows, settings, state)

    exit_reason = "TIME_LIMIT"
    whole_step = True          # 第一个周期的数已经在 prepare_before_loop() 里读好了
    settings["time_budget_h"] = state["time_budget_h"]
    link.log("CTRL", "开始运行: 起始仿真时刻=%d, 控制步长=%d 仿真秒, 未完成时暂停"
                     " %.0f 真实秒, 规划预算=%.2fh, 安全上限=%.0fh"
             % (start_ts, CONTROL_STEP_S, SIM_POLL_WAIT_S,
                state["time_budget_h"], MAX_RUN_H))

    while True:
        ts = frame["ts"]
        if (ts - start_ts) / 3600.0 >= MAX_RUN_H - EPS_END:
            exit_reason = "TIME_LIMIT"
            link.log("CTRL", "到达主循环安全上限 %.0fh, 停止" % MAX_RUN_H)
            break

        just_started = whole_step
        if whole_step:
            whole_step = False
        else:
            # ---- 配置类: 每个控制周期通过协议重新读取并检查 ----
            settings = read_and_check_settings()
            # ---- 非配置实时量: 频率上下限 / 电价 / 预报 ----
            settings["freq_min_hz"], settings["freq_max_hz"] = link.read_freq_limits()
            prices, anchor = link.read_prices(ts)
            forecast = link.read_forecasts(ts)
            samples.append(make_sample(frame, forecast_conditions(forecast, ts)))
        # 规划预算在 prepare_before_loop() 里一次定死(= 1050 到温预算), 不逐周期变
        settings["time_budget_h"] = state["time_budget_h"]
        settings["q_bias_w"] = state.get("q_bias_w", 0.0)
        settings["k_loss_se"] = state.get("k_loss_se", 0.0)
        settings["installation"] = state.get("installation",
                                              settings.get("installation", 0))

        # ---- 决策 + 下发 ----
        out = decide_frequency(frame, settings, prices, anchor, forecast, samples, state,
                           start_ts, calib=not just_started)
        send_outputs(out, settings)
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast, settings))

        if out["mode"] != MODE_HEATING:
            exit_reason = out["exit_reason"]
            link.log("CTRL", "退出: %s" % exit_reason)
            break

        # ---- 推进一个控制步, 再读下一帧 ----
        advance_simulation(CONTROL_STEP_S, ts + CONTROL_STEP_S)
        frame = link.read_frame()

    return _finish_run(exit_reason, rows, settings, state)


# ================================================================ 入口
def main() -> int:
    """入口: 只做编排 —— 环境由 link/sim 管控, 启动阶段 + 控制循环。"""

    # 常数自检: 预热/校准起点不足 1 小时没有意义(1h 窗口需要完整温差)
    if WARMUP_FULL_POWER_MIN < WARMUP_MIN_ALLOWED_MIN - EPS_END:
        print("[ERROR] WARMUP_FULL_POWER_MIN=%.0f 分钟 < %.0f 分钟, 小于 1 小时没有意义"
              % (WARMUP_FULL_POWER_MIN, WARMUP_MIN_ALLOWED_MIN), flush=True)
        return 2

    # 常数自检: 采样间隔 = CONTROL_STEP_S, 窗口短于一个控制步时窗口内只有 1 个采样,
    # 能量平衡无从谈起(estimate_k_loss 要求至少 2 个)。
    if CALIBRATION_WINDOW_H < CONTROL_STEP_S / 3600.0 - EPS_END:
        print("[ERROR] CALIBRATION_WINDOW_H=%.2fh < 控制步长 %.2fh, 窗口内不足 2 个采样"
              % (CALIBRATION_WINDOW_H, CONTROL_STEP_S / 3600.0), flush=True)
        return 2

    try:
        link.init(sim_args=sys.argv[1:])   # 启动仿真器 + 建链 + 握手 + 写 5006
        plan_ctx = prepare_before_loop()                    # 满频预热 -> 初始化 -> 校准 -> 规划
        reason = control_loop(plan_ctx)         # 控制循环
        link.log("CTRL", "正常退出: %s" % reason)
        return 0
    except link.FatalError as e:
        link.log("ERROR", "致命错误(故障码已写): %s" % e)
        return 2
    except link.LinkError as e:
        link.log("ERROR", "通信失败: %s" % e)
        link.report_fault(link.FAULT_COMM)
        return 3
    finally:
        link.shutdown()         # bye -> 断链 -> 停仿真器


if __name__ == "__main__":
    raise SystemExit(main())
