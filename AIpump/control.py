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

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import link    # noqa: E402  链路/寄存器/日志/故障上报
import pool    # noqa: E402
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

# ---- k_loss 在线校正 ----
K_LOSS_INIT = 1.0          # 模型初值(预热结束后即被校正，每个标定窗口更新一次)
CALIBRATION_WINDOW_H = 1.0         # 用过去过久时间的窗口进行散热系数更新
K_LOSS_MIN = 0.2
K_LOSS_MAX = 5.0
CALIBRATION_SMOOTH_WEIGHT = 0.7            # 校正后采用 0.7 x 新值 + 0.3 x 上次
CALIBRATION_MIN_LOSS_WH = 50.0             # 散热量<50wh丢弃数据
CALIBRATION_MIN_RISE_C = 0.1              # 温升<0.1°C丢弃数据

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
    link.log("SET", "配置检查通过: AI使能=%d 目标=%.0fC 到温预算=%.0fh 面积=%.1fm2"
                    " 深度=%.2fm 热容=%.3eJ/K"
             % (ai_enable, target_c, requested_hours, pool_area_m2, pool_depth_m, cap))
    return settings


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
    dt_h = PLAN_SUBSTEP_MIN / 60.0
    t = start_temp_c
    elapsed = 0.0
    while elapsed < hours - EPS_END:
        h = min(dt_h, hours - elapsed)
        env = forecast_conditions(forecast, ts_now + int(round(elapsed * 3600.0)))
        heat_w = pump.heat_q(env["t_env"], env["rh"], t, freq_hz)
        loss_w = pool.loss_q(t, env["t_env"], env["rh"], env["wind_ms"],
                             area, depth, 1.0, rain_mm_h=env["rain_mm_h"])
        net_w = heat_w - k_loss * loss_w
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
    """把一帧实时量整理成 k_loss 校正用的采样。"""
    return {"ts": frame["ts"], "t_water": frame["t_water"],
            "t_env": frame["t_env"], "rh": env["rh"],
            "wind_ms": env["wind_ms"], "rain_mm_h": env["rain_mm_h"],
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

    # ---- 4) k_loss 校准: 只用最后一个小时(CALIBRATION_WINDOW_H)的采样 ----
    window = last_window_samples(samples, frame["ts"], CALIBRATION_WINDOW_H)
    info = estimate_k_loss(window, settings, K_LOSS_INIT)
    state["k_loss"] = info["k"]
    link.log("CALIB", "k_loss 校准(启动): %d 个采样/%.2fh, 模型制热 %.2fkWh,"
                      " 水体实存 %.2fkWh, 名义散热 %.2fkWh, k_raw=%.3f,"
                      " 采用 %.3f(初值 %.3f)"
             % (info["n"], info["span_h"], info["e_in_wh"] / 1000.0,
                info["e_meas_wh"] / 1000.0, info["e_loss_wh"] / 1000.0,
                info["k_raw"], info["k"], K_LOSS_INIT))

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


def estimate_k_loss(samples: list, settings: dict, previous_factor: float) -> dict:
    """用历史采样做能量平衡, 反解散热修正系数 k_loss。

        raw_factor = (Σ Q_model*dt - C*ΔT) / Σ Q_loss(k=1)*dt

    任何一项不成立都直接终止, 不沿用旧值:
    样本 < 2 / dt <= 0 / |ΔT| < 0.05C / 名义散热 < 50Wh / k 越界。
    """
    if len(samples) < 2:
        link.fail(FAULT_MODEL, "k_loss 校正样本不足: 只有 %d 个(至少需要 2 个)"
                  % len(samples))
    cap = settings["heat_capacity_j_per_k"]
    area = settings["area_m2"]
    depth = settings["depth_m"]
    e_in = 0.0
    e_loss = 0.0
    span_s = 0.0
    for i in range(len(samples) - 1):
        a = samples[i]
        b = samples[i + 1]
        dt = float(b["ts"] - a["ts"])
        if dt <= 0.0:
            link.fail(FAULT_MODEL, "k_loss 校正采样时间不递增: %d -> %d"
                      % (a["ts"], b["ts"]))
        # 采样是在每个控制步**开始**时取的, 所以区间 [a, b] 内真正在跑的是
        # b 时刻测到的运行频率(命令在整个控制步内保持不变)。梯形积分必须用
        # 这一个频率: 若两端各用各自频率, a 端还是上一步的旧命令(甚至是 0Hz),
        # 会让模型制热量严重偏小, 反解出的 raw_factor 甚至为负。
        freq = b["freq"]
        q0 = pump.heat_q(a["t_env"], a["rh"], a["t_water"], freq)
        q1 = pump.heat_q(b["t_env"], b["rh"], b["t_water"], freq)
        l0 = pool.loss_q(a["t_water"], a["t_env"], a["rh"], a["wind_ms"],
                         area, depth, 1.0, rain_mm_h=a["rain_mm_h"])
        l1 = pool.loss_q(b["t_water"], b["t_env"], b["rh"], b["wind_ms"],
                         area, depth, 1.0, rain_mm_h=b["rain_mm_h"])
        e_in += 0.5 * (q0 + q1) * dt
        e_loss += 0.5 * (l0 + l1) * dt
        span_s += dt

    d_water = samples[-1]["t_water"] - samples[0]["t_water"]
    e_meas = cap * d_water
    if abs(d_water) < CALIBRATION_MIN_RISE_C:
        link.fail(FAULT_MODEL, "k_loss 校正不可用: 整段水温只变了 %.3fC < %.2fC"
                  % (d_water, CALIBRATION_MIN_RISE_C))
    if abs(e_loss) < CALIBRATION_MIN_LOSS_WH * 3600.0:
        link.fail(FAULT_MODEL, "k_loss 校正不可用: 名义散热只有 %.1fWh < %.0fWh"
                  % (e_loss / 3600.0, CALIBRATION_MIN_LOSS_WH))
    raw_factor = (e_in - e_meas) / e_loss
    if raw_factor <= 0.0:
        link.fail(FAULT_MODEL, "k_loss 反解异常: k_raw=%.3f <= 0" % raw_factor)
    checked_factor = link.check_data(raw_factor, K_LOSS_MIN, K_LOSS_MAX,
                           FAULT_MODEL, "k_loss 反解值")
    return {
        "k": CALIBRATION_SMOOTH_WEIGHT * checked_factor + (1.0 - CALIBRATION_SMOOTH_WEIGHT) * previous_factor,
        "k_raw": raw_factor,
        "e_in_wh": e_in / 3600.0,
        "e_meas_wh": e_meas / 3600.0,
        "e_loss_wh": e_loss / 3600.0,
        "n": len(samples),
        "span_h": span_s / 3600.0,
    }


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


def _interp_on_row(row: list, x: float, grid_low: float, step: float,
                grid_count: int) -> float:
    """在一行网格上线性插值。"""
    i, frac = _grid_position(x, grid_low, step, grid_count)
    return row[i] * (1.0 - frac) + row[i + 1] * frac


def _end_penalty(final_temp: float, target: float, tol: float) -> float:
    """终端罚: 到温 0 罚 / 容差内软罚 / 容差外陡坡。"""
    if final_temp >= target:
        return 0.0
    if final_temp >= target - tol:
        return PLAN_SOFT_PENALTY * (target - final_temp)
    return PLAN_SOFT_PENALTY * tol + PLAN_HARD_PENALTY * (target - tol - final_temp)


def _simulate_stage(action_index: int, t_start: float, ts_stage: int, substeps: int,
             plan_ctx: dict, k: int):
    """单阶段前向 Euler 积分, 返回 (阶段末温度, 阶段电费)。"""
    heat_row = plan_ctx["heat_table"][k][action_index]
    power_row = plan_ctx["power_table"][k][action_index]
    loss_row = plan_ctx["loss_table"][k]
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
        q = heat_row[i] * (1.0 - frac) + heat_row[i + 1] * frac
        p = power_row[i] * (1.0 - frac) + power_row[i + 1] * frac
        ql = loss_row[i] * (1.0 - frac) + loss_row[i + 1] * frac
        t = t + (q - plan_ctx["k_loss"] * ql) * sub_h * 3600.0 / cap
        if t > plan_ctx["grid_high"]:
            t = plan_ctx["grid_high"]
        cost += price * p * sub_h / 1000.0
    return t, cost


def _build_model_tables(plan_ctx: dict) -> None:
    """按每个阶段的预报工况预建 q/p/名义散热表。"""
    grid_low = plan_ctx["grid_low"]
    step = plan_ctx["grid_step"]
    grid_count = plan_ctx["grid_count"]
    q_all = []
    p_all = []
    ql_all = []
    for env in plan_ctx["stage_weather"]:
        q_tab = []
        p_tab = []
        for f in plan_ctx["frequencies"]:
            row_q = []
            row_p = []
            for i in range(grid_count):
                ti = grid_low + i * step
                row_q.append(pump.heat_q(env["t_env"], env["rh"], ti, f))
                row_p.append(pump.heat_p(env["t_env"], env["rh"], ti, f))
            q_tab.append(row_q)
            p_tab.append(row_p)
        loss_row = []
        for i in range(grid_count):
            loss_row.append(pool.loss_q(
                grid_low + i * step, env["t_env"], env["rh"], env["wind_ms"],
                plan_ctx["area_m2"], plan_ctx["depth_m"], 1.0,
                rain_mm_h=env["rain_mm_h"]))
        q_all.append(q_tab)
        p_all.append(p_tab)
        ql_all.append(loss_row)
    plan_ctx["heat_table"] = q_all
    plan_ctx["power_table"] = p_all
    plan_ctx["loss_table"] = ql_all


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
            loss_w = pool.loss_q(water_temp_c, weather["t_env"], weather["rh"],
                                 weather["wind_ms"], plan_ctx["area_m2"],
                                 plan_ctx["depth_m"], 1.0,
                                 rain_mm_h=weather["rain_mm_h"])
            water_temp_c += (heat_w - plan_ctx["k_loss"] * loss_w) \
                * plan_ctx["substep_hours"] * 3600.0 / plan_ctx["cap"]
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
                     forecast: dict, k_loss: float) -> dict:
    """反向 DP: 在规划预算内求最优频率序列(只执行首段)。

    返回的 fastest_hours / countdown_hours 在每一条能正常返回的路径上都会被
    赋真实值; send_outputs() 里还会再检查一次范围, 不存在用 -1 顶替 0 的分支。
    """
    target_temp_c = settings["target_temp_c"]
    time_budget_h = settings["time_budget_h"]
    freq_min_hz = settings["freq_min_hz"]
    freq_max_hz = settings["freq_max_hz"]
    heat_capacity = settings["heat_capacity_j_per_k"]
    stage_hours = CONTROL_STEP_S / 3600.0
    substep_hours = PLAN_SUBSTEP_MIN / 60.0

    hours_left = time_budget_h - elapsed_hours
    if hours_left <= EPS_END:
        link.fail(FAULT_INFEASIBLE,
                  "剩余可规划时间 %.3fh <= 0(已用 %.3fh / 预算 %.2fh)"
                  % (hours_left, elapsed_hours, time_budget_h))

    # 满频可行性(退出判据) + 最快到温时间(5004)
    full_power = simulate_full_power_heating(
        start_temp_c, hours_left, settings, k_loss, forecast,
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
    }
    temperature_gap = target_temp_c - start_temp_c
    tolerance_c = max((1.0 - PLAN_TARGET_REACH_FRAC) * temperature_gap,
                      PLAN_TOLERANCE_C)
    result["required_end_temp"] = target_temp_c - tolerance_c
    if full_power["end_temp"] < target_temp_c - tolerance_c:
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
        "prices": prices, "anchor": anchor,
        "area_m2": settings["area_m2"], "depth_m": settings["depth_m"],
        "frequencies": frequencies, "stage_weather": stage_weather,
        "grid_low": grid_low, "grid_step": grid_step,
        "grid_count": grid_count, "grid_high": grid_high,
        "n_stages": stage_count, "substeps_full": substeps_full,
        "substeps_last": substeps_last,
    }
    _build_model_tables(plan_ctx)

    # cost_to_go[stage][grid] = 从该状态走到终点还要多少电费
    cost_to_go = [[0.0] * grid_count for _ in range(stage_count + 1)]
    chosen_actions = [[0] * grid_count for _ in range(stage_count)]
    for grid in range(grid_count):
        cost_to_go[stage_count][grid] = _end_penalty(
            grid_low + grid * grid_step, target_temp_c, grid_step)

    action_count = len(frequencies)
    for stage in range(stage_count - 1, -1, -1):
        stage_start_ts = ts_now + int(round(stage * stage_hours * 3600.0))
        substeps = substeps_last if stage == stage_count - 1 else substeps_full
        next_cost = cost_to_go[stage + 1]
        cur_cost = cost_to_go[stage]
        action_row = chosen_actions[stage]
        for grid in range(grid_count):
            best_cost = INF
            best_action = 0
            start_temp = grid_low + grid * grid_step
            for action in range(action_count):
                end_temp, stage_cost = _simulate_stage(
                    action, start_temp, stage_start_ts, substeps, plan_ctx,
                    stage)
                total = stage_cost + _interp_on_row(
                    next_cost, end_temp, grid_low, grid_step, grid_count)
                if total < best_cost - 1e-12:
                    best_cost = total
                    best_action = action
            cur_cost[grid] = best_cost
            action_row[grid] = best_action

    # 首段用真实 start_temp_c 重新评估
    best_cost = INF
    best_action = 0
    substeps_first = substeps_last if stage_count == 1 else substeps_full
    for action in range(action_count):
        end_temp, stage_cost = _simulate_stage(
            action, start_temp_c, ts_now, substeps_first, plan_ctx, 0)
        if stage_count == 1:
            total = stage_cost + _end_penalty(end_temp, target_temp_c,
                                              grid_step)
        else:
            total = stage_cost + _interp_on_row(
                cost_to_go[1], end_temp, grid_low, grid_step, grid_count)
        if total < best_cost - 1e-12:
            best_cost = total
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

    # ---- k_loss 校正: 只用"上一个小时"(CALIBRATION_WINDOW_H)的采样 ----
    if calib:
        previous_factor = state["k_loss"]
        window = last_window_samples(samples, ts, CALIBRATION_WINDOW_H)
        info = estimate_k_loss(window, settings, previous_factor)
        state["k_loss"] = info["k"]
        link.log("CALIB", "k_loss 校正: %d 个采样/%.2fh, 模型制热 %.2fkWh,"
                          " 水体实存 %.2fkWh, 名义散热 %.2fkWh, k_raw=%.3f,"
                          " 采用 %.3f(上次 %.3f)"
                 % (info["n"], info["span_h"], info["e_in_wh"] / 1000.0,
                    info["e_meas_wh"] / 1000.0, info["e_loss_wh"] / 1000.0,
                    info["k_raw"], info["k"], previous_factor))

    # ---- DP ----
    link.log("DP", "求解: %.2fC -> %.0fC, 剩余 %.2fh, 电价 %.3f~%.3f 元/kWh,"
                   " 动作 %.0f~%.0fHz/%.0fHz"
             % (water_temp_c, target, hours_left, min(prices), max(prices),
                settings["freq_min_hz"], settings["freq_max_hz"], ACTION_FREQ_STEP_HZ))
    plan = plan_frequencies(water_temp_c, ts, elapsed_hours, settings, prices, anchor, forecast,
                 state["k_loss"])
    if not plan["ok"]:
        if plan["reason"] != "infeasible":
            link.fail(FAULT_INFEASIBLE, "DP 失败(%s): 剩余 %.2fh, 已用 %.2fh"
                      % (plan["reason"], hours_left, elapsed_hours))
        link.log("DP", "不可行: 满频跑完剩余 %.2fh 只能到 %.2fC, 允许下限 %.2fC"
                 % (hours_left, plan["full_power_end_temp"], plan["required_end_temp"]))
        state["mode"] = MODE_EXIT_INFEASIBLE
        return make_decision(MODE_EXIT_INFEASIBLE, 0.0, FAULT_INFEASIBLE, False,
                    "EXIT_INFEASIBLE", state["k_loss"],
                    plan["full_power_end_temp"], plan["fastest_hours"],
                    countdown_hours(state, plan["countdown_hours"]), 0.0)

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
               start_ts: int, forecast: dict) -> list:
    """一行 trace(14 列, 与 TRACE_COLS 对齐)。"""
    rh = forecast_conditions(forecast, frame["ts"])["rh"] if forecast else ""   # 门禁直接收尾时没读预报
    if prices:
        price = electricity_price(prices, anchor, frame["ts"])
    else:
        price = ""          # 门禁直接收尾时没读电价
    return [frame["ts"] - start_ts, frame["ts"], state["mode"],
            frame["t_water"], frame["t_env"], rh, frame["freq_hz"],
            state["last_frequency_hz"], state["k_loss"], frame["power_w"], price,
            state["planned_cost_yuan"], state["full_power_end_temp"], state["countdown_hours"]]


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
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast))
        link.log("CTRL", "退出: %s" % out["exit_reason"])
        return _finish_run(out["exit_reason"], rows, settings, state)

    # ---- 满频在数据覆盖内也到不了: 停机 + 5003=2 + 5004=65535 ----
    if not plan_ctx["ok"]:
        state["mode"] = MODE_EXIT_INFEASIBLE
        link.write_outputs(None, 0, FAULT_INFEASIBLE, 65535,
                           countdown_hours(state, 0))
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast))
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

        # ---- 决策 + 下发 ----
        out = decide_frequency(frame, settings, prices, anchor, forecast, samples, state,
                           start_ts, calib=not just_started)
        send_outputs(out, settings)
        rows.append(make_trace_row(frame, prices, anchor, state, start_ts, forecast))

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
