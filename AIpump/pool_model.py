# -*- coding: utf-8 -*-
"""M2 泳池散热模型：水体 + 池壁双状态，可直接搬成 C（见 firmware/pool_loss.c）

为什么要第二个状态
------------------
0 维模型（`pool.py`）假设"池壁/土壤永远等于 T_soil"，于是水温与空气同温时仍会
凭空多出一份与 ΔT 无关的失热（实测 weather FMU 在 Tw=Ta 时还有 2.7 kW），48 h
自由冷却的终点因此偏差 +0.8~+3.3 K。把池壁做成独立的第 2 个状态（有热容的
RC 节点），这笔失热就变成"池壁被抽冷、再慢慢从深土补回来"，时间常数 ≈ 40 h，
正好对上 FMU 的实测衰减。

方程（全部标量运算，无 exp/pow/log）
-----------------------------------
    C_w·dT_w/dt = Q_hp − Q_conv − Q_evap − Q_rad − Q_rain + Q_solar − Q_wall
    C_b·dT_b/dt = Q_wall − Q_bo

    Q_conv = A·h_conv·(T_w − T_a)                 h_conv = a + b·v_s
    Q_evap = A·f_evap·h_mass·Lv·(χ_sat(T_w) − RH·χ_sat(T_a))
             h_mass = h_conv/(cp_air·Le^(2/3))          ← Lewis 关系, 蒸发不再有独立风速系数
    Q_rad  = A·ε·σ·((T_w+273.15)⁴ − (T_sky+273.15)⁴)
    Q_rain = (rain/3600)·A·ρ_w·cp_w·(T_w − T_wb)
    Q_solar = α·GHI·A·f_indoor·f_cover
    Q_wall = h_wall_a·(T_w − T_b)
    Q_bo   = (T_b − T_soil)/R_bo

与 `pool.py` 的关系
-------------------
* 函数签名与 `pool.loss_q_terms()` 一致（多一个 `t_wall`），通道划分、室内/室外
  分叉（`air_conditions` 仍在 pool.py，两边共用）都不变；M2c 只是换实现。
* 三处实质差别：①池壁独立成状态；②蒸发系数由 Lewis 关系决定（可辨识参数从
  `c1/c2/土壤 k` 三个降成 `f_evap` 一个）；③`k_loss` 不再是"补模型偏差"的主力。

可辨识性
--------
能标定的只有 4~5 个组合量：`h_wall_a`(=1/R_wi)、`C_b`、`R_bo`、`T_wall0`、`f_evap`。
其余（a、b、ε、σ、Lv、cp、Le、α、ΔT_sky）按文献固定——不要拿 13 个参数去拟合
3 个工况，那只会得到一组互相抵消的数字。

板端约束（与 firmware/pool_loss.c 逐点对齐）
-------------------------------------------
* 只用 + − × ÷ 与 max/min；
* `psat` 用 5 K 间隔的查表 + 线性插值（-10~45 ℃，相对误差 < 1.5%）；
* `wet_bulb` 用固定 5 次割线迭代解湿球能量方程，只依赖 psat 表，不用 atan/sqrt；
* `T⁴` 保留精确写法（4 次乘），板端如需定点可换线性化形式。
"""
from __future__ import annotations

# ---------------------------------------------------------------- 固定物理常数
M2_SIGMA_W_M2K4 = 5.670374e-8      # 斯特藩-玻尔兹曼常数
M2_LV_J_PER_KG = 2.453e6           # 汽化潜热(30 ℃ 附近)
M2_CP_AIR_J_KGK = 1005.0           # 干空气定压比热
M2_LEWIS = 0.89                    # 刘易斯数(水汽在空气中 0.85~0.95)
M2_P_ATM_KPA = 101.325
M2_RHO_W_KG_M3 = 995.0             # 30 ℃ 水密度 (kg/m³, 热容用)
M2_RHO_W_KG_L = 0.995              # 水密度 kg/L (mm/h × m² = L/h, 降雨量折算用)
M2_CP_W_J_KGK = 4186.0             # 水比热
M2_T_KELVIN = 273.15
M2_WIND_INDOOR_MS = 0.10           # 室内空气流速(与 pool.LOSS_WIND_INDOOR_MS 一致)

M2_INSTALL_OUTDOOR = 0
M2_INSTALL_INDOOR = 1

# ---------------------------------------------------------------- 参数
# 下面 "标定" 段的数值由 `python tools/fit_pool_params.py --physical` 反辨识得到
# （weather FMU：4 条 96 h 自由冷却轨迹 + 32 点天气网格；2026-12-01）。
# 标定口径与指标见 tools/pool_params.json 的 _meta 段：
#   轨迹 RMSE 0.47 K（留出 0.02~0.28 K）、稳态网格 RMS 625 W（=10.5%，
#   0 维模型 57.7%）、单因子灵敏度最大偏差 13%。
M2_DEFAULT_PARAMS = {
    # --- 文献固定 ---
    "a_conv_w_m2k": 5.7,           # 对流常数项 (ASHRAE/McAdams)
    "eps_lw": 0.95,                # 水面长波发射率
    "dt_sky_c": 6.0,               # 晴天天空温度相对气温的偏移
    # --- 需要标定 ---
    "b_conv_w_m2k_ms": 2.50,       # 对流风速项 (文献 3.8; FMU 的等效值更小)
    "f_evap": 1.194,               # 蒸发修正: 吸收 Lewis 近似误差
    "alpha_solar": 0.816,          # 水面短波吸收率 (文献 0.90; FMU 等效 0.79)
    "h_wall_a_w_k": 144.9,         # 池壁-水体换热 h_wall·A_wall, W/K
    "c_wall_j_k": 1.95e9,          # 池壁/近场热容, J/K
    "r_bo_k_w": 1.0e-6,            # 池壁-深土热阻, K/W（小 = 池壁基本贴着深土）
    "t_soil_c": 20.0,              # 深土温度, ℃
    "t_wall0_c": 20.0,             # 池壁初温, ℃
    # --- 现场/安装 ---
    "f_shelter": 1.0,              # 风速遮挡
    "f_indoor_solar": 0.0,         # 室内透射比(纯室内 = 0 / 阳光房 ≈0.3)
    "cover_ua": 0.30,              # 有盖时剩余对流/长波比例
    "cover_evap": 0.05,            # 有盖时剩余蒸发比例
    "cover_solar": 0.05,           # 有盖时透过的太阳比例
    "cover_rain": 0.0,             # 有盖时进入池内的降雨比例
}

# 饱和蒸汽压表 kPa, -10~45 ℃ 每 5 K 一点（板端用同一份表）
M2_PSAT_T_C = (-10.0, -5.0, 0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0,
               40.0, 45.0)
M2_PSAT_KPA = (0.2599, 0.4217, 0.6112, 0.8725, 1.2281, 1.7056, 2.3390,
               3.1699, 4.2469, 5.6287, 7.3851, 9.5955)


# ---------------------------------------------------------------- 基础函数
def psat_kpa(t_c: float) -> float:
    """饱和蒸汽压 kPa：查表 + 线性插值（与 C 版同序）。

    表外按端点钳位（板端不外推）；-10~45 ℃ 内与 Magnus 公式相比最大相对
    误差 1.4%（5 K 间隔的弦截误差）。
    """
    n = len(M2_PSAT_T_C)
    if t_c <= M2_PSAT_T_C[0]:
        return M2_PSAT_KPA[0]
    if t_c >= M2_PSAT_T_C[n - 1]:
        return M2_PSAT_KPA[n - 1]
    i = 0
    while i < n - 2 and t_c > M2_PSAT_T_C[i + 1]:
        i += 1
    x0 = M2_PSAT_T_C[i]
    x1 = M2_PSAT_T_C[i + 1]
    t = (t_c - x0) / (x1 - x0)
    return M2_PSAT_KPA[i] * (1.0 - t) + M2_PSAT_KPA[i + 1] * t


def humidity_ratio(t_c: float, p_atm_kpa: float = M2_P_ATM_KPA) -> float:
    """饱和含湿量 kg 水 / kg 干空气。"""
    ps = psat_kpa(t_c)
    den = p_atm_kpa - ps
    if den < 1.0:                  # 数值保护: 接近 100 ℃ 才会发生
        den = 1.0
    return 0.622 * ps / den


def wet_bulb_c(t_env: float, rh: float) -> float:
    """湿球温度 ℃：固定 5 次割线迭代解湿球能量方程（板端同一算法）。

        f(T_wb) = χ_sat(T_wb) − RH·χ_sat(T_a) − (cp_air·Le^(2/3)/Lv)·(T_a − T_wb)

    Lewis≈1 的标准湿球关系；不用 atan/sqrt，C 侧照抄即可逐位一致。
    """
    le = M2_LEWIS ** (2.0 / 3.0)
    k = M2_CP_AIR_J_KGK * le / M2_LV_J_PER_KG
    chi_a = rh * humidity_ratio(t_env)

    x0 = t_env - 0.5
    x1 = t_env - 6.0 * (1.0 - rh) - 0.5
    f0 = humidity_ratio(x0) - chi_a - k * (t_env - x0)
    f1 = humidity_ratio(x1) - chi_a - k * (t_env - x1)
    for _ in range(5):
        if abs(f1 - f0) < 1e-12:
            break
        x2 = x1 - f1 * (x1 - x0) / (f1 - f0)
        x0, f0 = x1, f1
        x1 = x2
        f1 = humidity_ratio(x1) - chi_a - k * (t_env - x1)
    lo = t_env - 40.0
    hi = t_env + 1.0
    return min(max(x1, lo), hi)


def t_sky(t_env: float, cloud_frac: float) -> float:
    """有效天空温度 ℃（云量越多越接近气温）。"""
    return t_env - M2_DEFAULT_PARAMS["dt_sky_c"] * (1.0 - 0.8 * cloud_frac)


def h_conv_w_m2k(wind_ms: float, indoor: int = 0,
                 params: dict | None = None) -> float:
    """对流换热系数 W/m²K（室内用固定低风速，不采用室外风速）。"""
    p = params or M2_DEFAULT_PARAMS
    v = M2_WIND_INDOOR_MS if indoor else max(wind_ms * p["f_shelter"], 0.0)
    return p["a_conv_w_m2k"] + p["b_conv_w_m2k_ms"] * v


def water_capacity_j_k(area_m2: float, depth_m: float) -> float:
    """水体热容 J/K。"""
    return M2_CP_W_J_KGK * M2_RHO_W_KG_M3 * area_m2 * depth_m


# ---------------------------------------------------------------- 通道
def loss_q_terms(t_water: float, t_env: float, rh: float, wind_ms: float,
                 area_m2: float, depth_m: float = 1.5,
                 cloud_frac: float = 0.3, rain_mm_h: float = 0.0,
                 t_soil_c: float | None = None,
                 *, solar_w_m2: float = 0.0,
                 installation: int = M2_INSTALL_OUTDOOR,
                 covered: int = 0,
                 wind_shelter: float | None = None,
                 indoor_solar_fraction: float | None = None,
                 t_wall: float | None = None,
                 rain_c: float | None = None,
                 params: dict | None = None) -> dict:
    """分通道热流 W（正 = 流出水体）+ 两个状态的变化率。

    签名与 `pool.loss_q_terms()` 对齐，多一个 `t_wall`（池壁温度，缺省用参数里的
    `t_wall0_c`）。返回键：conv/evap/rad/rain/wall/bo/solar/loss_nominal/
    loss_pos/gain_neg/net/d_tw/d_tb/c_water。
    """
    p = dict(M2_DEFAULT_PARAMS)
    if params:
        p.update(params)
    indoor = int(installation) == M2_INSTALL_INDOOR
    if wind_shelter is not None:
        p["f_shelter"] = float(wind_shelter)
    if indoor and indoor_solar_fraction is not None:
        p["f_indoor_solar"] = float(indoor_solar_fraction)
    a = area_m2
    if t_wall is None:
        t_wall = p["t_wall0_c"]

    hc = h_conv_w_m2k(wind_ms, indoor, p)
    q_conv = hc * a * (t_water - t_env)

    h_mass = hc / (M2_CP_AIR_J_KGK * (M2_LEWIS ** (2.0 / 3.0)))
    q_evap = (p["f_evap"] * h_mass * M2_LV_J_PER_KG * a
              * (humidity_ratio(t_water) - rh * humidity_ratio(t_env)))

    t_sky_c = t_env if indoor else t_sky(t_env, cloud_frac)
    q_rad = (p["eps_lw"] * M2_SIGMA_W_M2K4 * a
             * ((t_water + M2_T_KELVIN) ** 4 - (t_sky_c + M2_T_KELVIN) ** 4))

    if indoor or rain_mm_h <= 0.0:
        q_rain = 0.0
    else:
        # 雨温：默认取气温（与 weather FMU 的实测等效雨温一致，误差 <5%）；
        # 物理上雨滴更接近湿球温度，现场有测量时用 rain_c 覆盖。
        t_rain = t_env if rain_c is None else float(rain_c)
        q_rain = ((rain_mm_h / 3600.0) * a * M2_RHO_W_KG_L
                  * M2_CP_W_J_KGK * (t_water - t_rain))

    if covered:
        q_conv *= p["cover_ua"]
        q_rad *= p["cover_ua"]
        q_evap *= p["cover_evap"]
        q_rain *= p["cover_rain"]
        f_solar = p["cover_solar"]
    else:
        f_solar = 1.0
    if indoor:
        f_solar *= p["f_indoor_solar"]
    q_solar = p["alpha_solar"] * solar_w_m2 * a * f_solar

    t_soil = p["t_soil_c"] if t_soil_c is None else t_soil_c
    q_wall = p["h_wall_a_w_k"] * (t_water - t_wall)
    q_bo = ((t_wall - t_soil) / p["r_bo_k_w"]) if p["r_bo_k_w"] > 0.0 else 0.0

    channels = (q_conv, q_evap, q_rad, q_rain, q_wall)
    loss_pos = sum(q for q in channels if q > 0.0)
    gain_neg = sum(q for q in channels if q < 0.0)
    loss_nominal = loss_pos + gain_neg
    c_water = water_capacity_j_k(a, depth_m)

    return {"conv": q_conv, "evap": q_evap, "rad": q_rad, "rain": q_rain,
            "wall": q_wall, "bo": q_bo, "solar": q_solar,
            "loss_nominal": loss_nominal,
            "loss_pos": loss_pos, "gain_neg": gain_neg,
            "net": loss_nominal - q_solar,
            "c_water": c_water,
            "d_tw": -(loss_nominal - q_solar) / c_water,
            "d_tb": (q_wall - q_bo) / p["c_wall_j_k"]}


def loss_q(t_water: float, t_env: float, rh: float, wind_ms: float,
           area_m2: float, depth_m: float = 1.5, k_loss: float = 1.0,
           cloud_frac: float = 0.3, rain_mm_h: float = 0.0,
           t_soil_c: float | None = None, **kwargs) -> float:
    """总散热 W（与 pool.loss_q 同义：k_loss 只乘正失热，太阳作减项）。"""
    terms = loss_q_terms(t_water, t_env, rh, wind_ms, area_m2, depth_m,
                         cloud_frac, rain_mm_h, t_soil_c, **kwargs)
    return k_loss * terms["loss_pos"] + terms["gain_neg"] - terms["solar"]


def step(t_water: float, t_wall: float, env: dict, dt_s: float,
         q_hp_w: float = 0.0, params: dict | None = None) -> tuple:
    """显式 Euler 推进一个时间步，返回 (t_water, t_wall)（与 C 版同序）。"""
    p = params or M2_DEFAULT_PARAMS
    terms = loss_q_terms(
        t_water, env["t_air"], env["rh"], env.get("wind_ms", 0.0),
        env["area_m2"], env.get("depth_m", 1.5), env.get("cloud", 0.3),
        env.get("rain_mm_h", 0.0), env.get("t_soil_c"),
        solar_w_m2=env.get("solar_w_m2", 0.0),
        installation=int(env.get("indoor", 0)),
        covered=int(env.get("covered", 0)), t_wall=t_wall, params=p)
    d_tw = terms["d_tw"] + q_hp_w / terms["c_water"]
    return (t_water + d_tw * dt_s, t_wall + terms["d_tb"] * dt_s)
