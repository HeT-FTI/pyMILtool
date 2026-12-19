# -*- coding: utf-8 -*-
"""M3 泳池散热模型：可辨识通道增益 + 解析指数池壁。

为什么要 M3
-----------
P0 通道形状审计（`AIpump_p0_shape_audit.md`）在 28 点 FMU 稳态网格上量出：

* M2 标称误差 **22.0%**（M2 自报 10.5%，那是它自己 48 点训练网格的插值分数）；
* 放开 5 个通道增益 -> 4.4%，再加一个常数 -> 2.2%；
* `lat / solar / rain` 的增益全部落在 0.95~1.02 —— **这三个通道的形状是对的**；
* `conv` 与 `rad` 硬拆时增益可以在 0.10 / -1.21 / +1.29 之间乱跳而残差不变
  —— **不可辨识**，必须合成一路 `sens`；
* 池壁项 `144.9*(Tw-20)` 独占斜率 32%，拟合增益为负 —— **`T_b≡T_soil=20℃`
  这个钉死假设本身是错的**，`T_b` 必须是真状态。

结构
----
    Q = g_sens·Sens + g_lat·Lat + g_rain·Rain + g_wall·Wall + c0 − g_solar·Solar

    Sens  = A·h_c·(Tw − Ta) + A·ε·σ·(Tw⁴ − Tsky⁴)          h_c = a + b·v
    Lat   = f_lat0·(Lv·A/(cp·Le^⅔))·h_c·(χ_sat(Tw) − RH·χ_sat(Ta))
    Solar = α·GHI·A·f_install·f_cover
    Rain  = (rain/3600)·A·ρ_w·cp_w·(Tw − T_rain)
    Wall  = h_wall·(Tw − T_b)                               ← T_b 是状态

**关键设计：通道基对增益完全线性**。`basis()` 返回 6 个标量（正 = 失热），
`loss_q()` 只是它们的加权和。辨识器（P2/P3）因此可以把它当回归矩阵用，
不用管物理。

池壁用解析指数而不是显式欧拉
----------------------------
    T_b(t) = T_eq + (T_b0 − T_eq)·e^(−t/τ_b)
    T_eq   = (h·Tw + k·T_deep)/(h + k),   τ_b = C_b/(h + k),   k = h·ratio_bo
    C_b    = (h + k)·τ_wall

一步内的**平均**壁流严格等于壁内储能变化（已在单测里验到 1e-12）：

    Q_wall_avg = h·(Tw − T_eq) − h·(T_b0 − T_eq)·Φ,   Φ = (1 − e^(−x))/x

显式欧拉在 `Δt/τ_b > 2` 时直接发散（M2 里 `r_bo=1e-6` 使 τ_b=33 min、
`Δt=1 h` 正好落在发散边上）；解析指数对任意 `Δt/τ_b` 无条件稳定。

可上控制板
----------
* 只有 `+ − × ÷ max/min`，无 `exp/pow/log/sqrt`；
* `e^(−x)` 用 **[4/4] Padé**：`x≤5` 时最大误差 1.6%（x=4）、0.15%（x=2），
  `x>5` 直接取 0（此时真值 <0.007，对 1 h 步长无影响）；
* `psat` 与 M2 共用同一张 5 K 间隔表，C 侧逐位一致。

用法
----
    from pool_m3 import (M3_DEFAULT_PARAMS, M3_DEFAULT_GAINS,
                         basis, loss_terms, step)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pool_model import (M2_CP_AIR_J_KGK, M2_CP_W_J_KGK, M2_LEWIS,
                        M2_LV_J_PER_KG, M2_P_ATM_KPA, M2_RHO_W_KG_L,
                        M2_RHO_W_KG_M3, M2_SIGMA_W_M2K4, M2_T_KELVIN,
                        M2_WIND_INDOOR_MS, humidity_ratio as _humidity_ratio)

# ---------------------------------------------------------------- 通道名
M3_CHANNELS = ("sens", "lat", "solar", "rain", "wall", "const")

M3_INSTALL_OUTDOOR = 0
M3_INSTALL_INDOOR = 1

# ---------------------------------------------------------------- 参数
# 与 M2 的区别只在池壁：M2 用 `r_bo_k_w=1e-6` 把 T_b 钉死，这里换成
# 三个有工程意义的量（都能在现场问出来 / 测出来）：
#   h_wall_a_w_k  水-池壁换热 W/K
#   tau_wall_h    池壁时间常数 h（停机试验可测）
#   ratio_bo      深土耦合 / 水侧耦合（无量纲，0 = 绝热，1 = 各占一半）
M3_DEFAULT_PARAMS = {
    # --- 文献固定，不参与辨识 ---
    "a_conv_w_m2k": 5.7,           # 自然对流 (ASHRAE/McAdams)
    "eps_lw": 0.95,                # 水面长波发射率
    "dt_sky_c": 6.0,               # 晴天天空温度相对气温的偏移
    "p_atm_kpa": M2_P_ATM_KPA,
    # --- 形状标定（P0 实测增益 0.95~1.02，这里保留标称值）---
    "b_conv_w_m2k_ms": 2.50,       # 对流风速项
    "f_lat0": 1.194,               # Lewis 关系统一的口径修正（P0 实测 1.02）
    "alpha_solar": 0.816,          # 水面短波吸收率（P0 实测 0.97~1.00）
    # --- 池壁：必须现场配置，不能按某个 FMU 反推 ---
    "h_wall_a_w_k": 144.9,         # 水-池壁换热 W/K
    "tau_wall_h": 72.0,            # 池壁时间常数 h（M2 名义 3745 h，实测瞬态 33 min）
    "ratio_bo": 0.25,              # 深土耦合比
    "t_deep_c": 20.0,              # 深土温度 ℃（现场年平均地温，P4 门禁要问）
    "t_wall0_c": 20.0,             # 池壁初温 ℃
    # --- 现场/安装 ---
    "f_shelter": 1.0,              # 风速遮挡
    "f_indoor_solar": 0.0,         # 室内透射比（纯室内 0 / 阳光房 ≈0.3）
    "cover_ua": 0.30,              # 有盖时剩余对流+长波比例
    "cover_evap": 0.05,            # 有盖时剩余蒸发比例
    "cover_solar": 0.05,           # 有盖时透过的太阳比例
    "cover_rain": 0.0,             # 有盖时进入池内的降雨比例
}

# 增益：标称 1.0 = "通道基用上面的物理参数原样"。c0 单位 W。
# 上界 2.0 / 下界 0.0（wall 允许 0 = 该站点没有地耦合，P0 实测 FMU 的 wall
# 拟合到 -0.79，说明真值在 0 附近；负值是结构性错误的表现，不允许）。
M3_DEFAULT_GAINS = {
    "g_sens": 1.0,
    "g_lat": 1.0,
    "g_solar": 1.0,
    "g_rain": 1.0,
    "g_wall": 1.0,
    "c0_w": 0.0,
}

M3_GAIN_BOUNDS = {
    "g_sens": (0.0, 2.0),
    "g_lat": (0.0, 2.0),
    "g_solar": (0.0, 2.0),
    "g_rain": (0.0, 2.0),
    "g_wall": (0.0, 2.0),
    "c0_w": (-3000.0, 3000.0),
}


# ---------------------------------------------------------------- 可移植数学
def exp_neg(x: float) -> float:
    """e^(−x)，x ≥ 0。[4/4] Padé，x > 5 取 0（与 C 版同序）。

    误差：x=0.1 → 2e-7；x=1 → 1.6e-6；x=2 → 5e-6；x=4 → 1.6%；x=5 → 15%
    （绝对值 0.001）。池壁步长的 x = Δt/τ_b 通常在 1e-4~3。
    """
    if x <= 0.0:
        return 1.0
    if x > 5.0:
        return 0.0
    x2 = x * x
    x3 = x2 * x
    x4 = x2 * x2
    num = 1680.0 - 840.0 * x + 180.0 * x2 - 20.0 * x3 + x4
    den = 1680.0 + 840.0 * x + 180.0 * x2 + 20.0 * x3 + x4
    if den <= 0.0:
        return 0.0
    return max(num / den, 0.0)


def _phi(x: float) -> float:
    """Φ(x) = (1 − e^(−x))/x，x→0 时取极限 1。"""
    if x < 1e-4:
        return 1.0 - 0.5 * x + x * x / 6.0
    return (1.0 - exp_neg(x)) / x


# ---------------------------------------------------------------- 通道基
def basis(t_water: float, t_wall: float, env: dict,
          params: dict | None = None) -> list:
    """6 个通道的名义热流（正 = 流出水体），顺序同 `M3_CHANNELS`。

    `solar` 已取负号（日照是得热）。返回值与增益线性组合即总失热。
    """
    p = dict(M3_DEFAULT_PARAMS)
    if params:
        p.update(params)

    t_env = float(env["t_air"])
    rh = float(env["rh"])
    area = float(env["area_m2"])
    indoor = int(env.get("indoor", 0)) == M3_INSTALL_INDOOR
    covered = int(env.get("covered", 0))
    wind = 0.0 if indoor else max(float(env.get("wind_ms", 0.0)), 0.0)
    wind *= p["f_shelter"]
    if indoor:
        wind = M2_WIND_INDOOR_MS

    hc = p["a_conv_w_m2k"] + p["b_conv_w_m2k_ms"] * wind

    # --- sens = 对流 + 长波（P0 证明两者不可分，合成一路）---
    q_conv = hc * area * (t_water - t_env)
    t_sky_c = t_env if indoor else (
        t_env - p["dt_sky_c"] * (1.0 - 0.8 * float(env.get("cloud", 0.3))))
    q_rad = (p["eps_lw"] * M2_SIGMA_W_M2K4 * area
             * ((t_water + M2_T_KELVIN) ** 4 - (t_sky_c + M2_T_KELVIN) ** 4))

    # --- lat = 蒸发（Lewis 关系把风速耦合锁进 h_c）---
    le23 = M2_LEWIS ** (2.0 / 3.0)
    k_lat = M2_LV_J_PER_KG * area / (M2_CP_AIR_J_KGK * le23)
    d_chi = (_chi(t_water, p["p_atm_kpa"]) - rh * _chi(t_env, p["p_atm_kpa"]))
    q_evap = p["f_lat0"] * k_lat * hc * d_chi

    # --- solar ---
    f_solar = p["cover_solar"] if covered else 1.0
    if indoor:
        f_solar *= p["f_indoor_solar"]
    q_solar = p["alpha_solar"] * float(env.get("solar_w_m2", 0.0)) * area * f_solar

    # --- rain（室内不淋雨）---
    rain_mm_h = 0.0 if indoor else max(float(env.get("rain_mm_h", 0.0)), 0.0)
    if rain_mm_h <= 0.0:
        q_rain = 0.0
    else:
        t_rain = float(env.get("rain_c", t_env))
        q_rain = (rain_mm_h / 3600.0) * area * M2_RHO_W_KG_L * M2_CP_W_J_KGK \
            * (t_water - t_rain)

    if covered:
        q_conv *= p["cover_ua"]
        q_rad *= p["cover_ua"]
        q_evap *= p["cover_evap"]
        q_rain *= p["cover_rain"]

    # --- wall（池壁：T_b 是状态，不是常数）---
    q_wall_nominal = p["h_wall_a_w_k"] * (t_water - t_wall)

    return [q_conv + q_rad, q_evap, -q_solar, q_rain, q_wall_nominal, 1.0]


def _chi(t_c: float, p_atm_kpa: float) -> float:
    """饱和含湿量 kg/kg。与 `pool_model.humidity_ratio` 同式（C 侧共用 psat 表）。"""
    return _humidity_ratio(t_c, p_atm_kpa)


def gain_vector(gains: dict | None = None) -> list:
    """把 gains 字典摊成与 `basis` 对齐的 6 维向量（C 版用同一个布局）。"""
    g = dict(M3_DEFAULT_GAINS)
    if gains:
        g.update(gains)
    return [g["g_sens"], g["g_lat"], g["g_solar"], g["g_rain"],
            g["g_wall"], g["c0_w"]]


def loss_q(basis_vec: list, gains: dict | None = None) -> float:
    """总失热 W（正 = 水体在失热）。"""
    gv = gain_vector(gains)
    return sum(b * g for b, g in zip(basis_vec, gv))


# ---------------------------------------------------------------- 池壁步进
def wall_step(t_water: float, t_wall: float, dt_s: float,
              params: dict | None = None) -> tuple:
    """解析指数推进池壁，返回 (t_wall_next, q_wall_平均热流 W)。

    `q_wall_平均` 严格等于壁内储能变化 / Δt，所以用 1 h 采样也不会漏能量。
    """
    p = dict(M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    h = max(p["h_wall_a_w_k"], 0.0)
    k = h * max(p["ratio_bo"], 0.0)
    tau_s = max(p["tau_wall_h"], 1e-6) * 3600.0
    c_b = (h + k) * tau_s
    if h + k <= 0.0 or dt_s <= 0.0:
        return t_wall, 0.0

    t_eq = (h * t_water + k * p["t_deep_c"]) / (h + k)
    x = dt_s * (h + k) / c_b
    e = exp_neg(x)
    phi = _phi(x)
    t_next = t_eq + (t_wall - t_eq) * e
    q_avg = h * (t_water - t_eq) - h * (t_wall - t_eq) * phi
    return t_next, q_avg


def loss_terms(t_water: float, t_wall: float, env: dict,
               params: dict | None = None,
               gains: dict | None = None) -> dict:
    """分通道热流 + 状态变化率（键名与 `pool_model.loss_q_terms` 对齐）。"""
    p = dict(M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    b = basis(t_water, t_wall, env, p)
    gv = gain_vector(gains)
    sens, lat, solar_neg, rain, wall, const = (
        b[0] * gv[0], b[1] * gv[1], b[2] * gv[2],
        b[3] * gv[3], b[4] * gv[4], b[5] * gv[5])
    solar = -solar_neg              # 正数：日照得热

    area = float(env["area_m2"])
    c_water = M2_CP_W_J_KGK * M2_RHO_W_KG_M3 * area * float(env.get("depth_m", 1.5))
    loss = sens + lat + rain + wall + const
    q_bo = p["h_wall_a_w_k"] * max(p["ratio_bo"], 0.0) * (t_wall - p["t_deep_c"])
    c_b = p["h_wall_a_w_k"] * (1.0 + max(p["ratio_bo"], 0.0)) \
        * max(p["tau_wall_h"], 1e-6) * 3600.0

    return {
        "sens": sens, "lat": lat, "solar": solar, "rain": rain,
        "wall": wall, "const": const, "bo": q_bo,
        "loss_nominal": loss,
        "loss_pos": sum(q for q in (sens, lat, rain, wall, const) if q > 0.0),
        "gain_neg": sum(q for q in (sens, lat, rain, wall, const) if q < 0.0),
        "net": loss - solar,
        "c_water": c_water,
        "c_wall": c_b,
        "basis": b,
        "gain_vec": gv,
    }


def step(t_water: float, t_wall: float, env: dict, dt_s: float,
         q_hp_w: float = 0.0, params: dict | None = None,
         gains: dict | None = None) -> tuple:
    """推进一个时间步，返回 (t_water, t_wall)。

    水体仍用显式欧拉（`C_w` 大、`Δt/τ_w` 极小，无需隐式），池壁用解析指数。
    池壁热流取**步内平均**，所以 1 h 与 60×1 min 的结果差 <0.01 K。
    """
    p = dict(M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    b = basis(t_water, t_wall, env, p)
    gv = gain_vector(gains)

    area = float(env["area_m2"])
    c_water = M2_CP_W_J_KGK * M2_RHO_W_KG_M3 * area * float(env.get("depth_m", 1.5))
    # 池壁的驱动温度用步内中值水温（预估一次），否则 tau_b < Δt 时把整个
    # 一小时的 T_eq 冻在步初水温上，1 h 步进与 60×1 min 会差 0.26 K。
    net0 = _water_step(t_water, b, gv, b[4] * gv[4], q_hp_w, c_water, dt_s)[1]
    t_mid = t_water + 0.5 * (q_hp_w - net0) / c_water * dt_s
    t_next, q_wall_avg = wall_step(t_mid, t_wall, dt_s, p)
    # 用步内平均壁流重算水体，保证与池壁的能量账严格对上
    t_w, _ = _water_step(t_water, b, gv, q_wall_avg, q_hp_w, c_water, dt_s)
    return (t_w, t_next)


def _water_step(t_water, b, gv, q_wall_avg, q_hp_w, c_water, dt_s):
    """返回 (t_water_next, 净失热 W)。`b[2]` 已含负号（日照得热）。"""
    net = (b[0] * gv[0] + b[1] * gv[1] + b[2] * gv[2] + b[3] * gv[3]
           + b[5] * gv[5] + q_wall_avg * gv[4])
    return t_water - net / c_water * dt_s + q_hp_w / c_water * dt_s, net
