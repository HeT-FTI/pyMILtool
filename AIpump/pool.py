# -*- coding: utf-8 -*-
"""水池散热模型

主入口:

    loss_q(t_water, t_env, rh, wind_ms, area_m2, depth_m, k_loss=1.0, ...)
    loss_q_terms(...)        分通道 + 太阳得热 + loss_pos/gain_neg
    air_conditions(...)      热泵环境 -> 池边空气(室内/室外唯一分叉点)

通道:

    对流  Q_c = (a + b*v_eff) * A * (Tw - Ta)
    蒸发  Q_e = (c1 + c2*v_eff) * A * (Psat(Tw) - RH*Psat(Ta))
    辐射  Q_r = eps*sigma*A*((Tw+273.15)^4 - (Tsurf+273.15)^4)
          室外 Tsurf = Ta - offset*(1 - 0.8*cloud); 室内 Tsurf = Ta + wall_offset
    降雨  Q_p = rain/3600*A*cw*(Tw - Twb)      (Twb = 湿球温度; 室内 rain=0)
    土壤  Q_s = k_soil*A_wall*(Tw - Tsoil)     (室内 Tsoil = 池边空气温度)
    太阳  Q_sol = alpha*GHI*A*(1-block)*f_sunroom

    A_wall = sqrt(4*pi*A) * depth     (用面积等效圆周长估算侧壁)

合成:  net = k_loss * loss_pos + gain_neg - Q_sol     (+ 可选 q_bias, 由调用方加)

k_loss 只乘**正失热**通道; 水温低于空气/壁面时的得热(gain_neg)按原符号相加,
不会因为 k_loss>1 被放大。太阳得热单独作为减项, 不参与 k_loss 缩放。

所有系数都是模块常量(现场不可改); 传感器/协议量与池体几何全部由参数传入,
因此本函数是纯函数, 没有任何隐藏状态。

量级参考(20 m2 水面, 28C 水 / 20C 空气, 风速 1 m/s, 湿度 70%, k=1): 约 5.7 kW;
k=0.57 时约 3.3 kW, 与 FMU UA_in=400 W/K 同量级。
"""

from __future__ import annotations

import math

# ---------------------------------------------------------------- 安装/物性系数
LOSS_CONV_A_W_M2K = 5.7            # 对流系数常数项(自然对流)
LOSS_CONV_B_W_M2K_PER_MS = 3.8     # 对流系数风速项
LOSS_EVAP_C1_W_PER_M2_KPA = 13.0   # 蒸发系数常数项(未标定, 取经验的 30%)
LOSS_EVAP_C2_W_S_PER_M2_KPA_M = 8.5  # 蒸发系数风速项
LOSS_RAD_EPS = 0.95                # 水面发射率
LOSS_RAD_SIGMA_W_M2K4 = 5.67e-8    # 斯特藩-玻尔兹曼常数
LOSS_T_SKY_OFFSET_C = 6.0          # 晴天的天空温度偏移
LOSS_RAIN_C_W_J_KGK = 4186.0       # 雨水比热 
LOSS_SOIL_K_W_MK = 1.5             # 池壁/土壤导热系数(湿土)
LOSS_SOIL_WALL_TH_M = 0.15         # 池壁等效厚度(含保温层)

# ---- 安装环境/日照/保温盖 ----
INSTALL_OUTDOOR = 0                # 户外池
INSTALL_INDOOR = 1                 # 室内池

LOSS_SOLAR_ABSORPTIVITY = 0.90     # 水面短波吸收率(已含反射损失)
LOSS_WIND_INDOOR_MS = 0.10         # 室内空气流速(风速项不再用室外值)
LOSS_INDOOR_RH = 0.60              # 无室内湿度传感器时的默认相对湿度
LOSS_COVER_SOLAR_BLOCK = 0.95      # 有盖时挡掉的太阳得热比例
LOSS_COVER_EVAP_FACTOR = 0.05      # 有盖时剩余蒸发比例
LOSS_COVER_UA_FACTOR = 0.30        # 有盖时剩余对流/长波比例
LOSS_COVER_RAIN_FACTOR = 0.0       # 有盖时进入池内的降雨比例

# 协议里没有寄存器、但散热模型需要的量, 固化在这里
CLOUD_FRAC_DEFAULT = 0.3           # 云量 0~1
RAIN_MM_H_DEFAULT = 0.0            # 降雨强度 mm/h
T_SOIL_C_DEFAULT = 20.0            # 土壤温度 C


def psat_kpa(t_c: float) -> float:
    """饱和蒸汽压 kPa(Magnus 公式), 0~50C 误差 <1%。"""
    return 0.61094 * math.exp(17.625 * t_c / (t_c + 243.04))


def t_sky(t_env: float, cloud_frac: float = CLOUD_FRAC_DEFAULT) -> float:
    """有效天空温度 C: 晴天比气温低 offset, 云量越多越接近气温。"""
    return t_env - LOSS_T_SKY_OFFSET_C * (1.0 - 0.8 * cloud_frac)


def wet_bulb_c(t_env: float, rh: float) -> float:
    """湿球温度 C(Stull 2011), rh 为 0~1 分数。

    适用 -20~50C、5%~99% RH; 超域回退 t_env, 不抛错(雨温只是修正项)。
    """
    if not (0.05 <= rh <= 0.99) or not (-20.0 <= t_env <= 50.0):
        return t_env
    pct = rh * 100.0
    return (t_env * math.atan(0.151977 * math.sqrt(pct + 8.313659))
            + math.atan(t_env + pct)
            - math.atan(pct - 1.676331)
            + 0.00391838 * pct ** 1.5 * math.atan(0.023101 * pct)
            - 4.686035)


def air_conditions(t_env: float, rh: float, wind_ms: float, rain_mm_h: float,
                   solar_w_m2: float = 0.0, *,
                   installation: int = INSTALL_OUTDOOR,
                   room_offset_c: float = 0.0,
                   indoor_rh: float = LOSS_INDOOR_RH) -> dict:
    """把「热泵环境」换算成「池边空气」工况, 室内/室外只在这里分叉。

    1206 在室外机, 室内池边空气没有传感器: 用 t_env + room_offset_c 代理,
    湿度用 indoor_rh。风/雨/日照在室内置零, 阳光房请用 indoor_solar_fraction
    (在 loss_q_terms 里生效), 不要在这里恢复 outdoor 的风雨。
    """
    if int(installation) == INSTALL_INDOOR:
        return {"t_air": t_env + room_offset_c,
                "rh": float(indoor_rh),
                "wind_ms": LOSS_WIND_INDOOR_MS,
                "rain_mm_h": 0.0,
                "solar_w_m2": float(solar_w_m2)}
    return {"t_air": t_env, "rh": rh, "wind_ms": wind_ms,
            "rain_mm_h": rain_mm_h, "solar_w_m2": float(solar_w_m2)}


def loss_q_terms(t_water: float, t_env: float, rh: float, wind_ms: float,
                 area_m2: float, depth_m: float,
                 cloud_frac: float = CLOUD_FRAC_DEFAULT,
                 rain_mm_h: float = RAIN_MM_H_DEFAULT,
                 t_soil_c: float = T_SOIL_C_DEFAULT,
                 *, solar_w_m2: float = 0.0,
                 installation: int = INSTALL_OUTDOOR,
                 covered: int = 0,
                 wind_shelter: float = 1.0,
                 indoor_solar_fraction: float = 0.0,
                 t_wall_offset_k: float = 0.0,
                 solar_absorptivity: float = LOSS_SOLAR_ABSORPTIVITY) -> dict:
    """分通道散热 + 太阳得热, 单位 W, 不含 k_loss。

    t_env / rh / wind_ms / rain_mm_h 是**池边空气**工况(室内请先用
    air_conditions() 换算); installation 只控制风、雨、长波、土壤与日照。

    返回键:
      conv/evap/rad/rain/soil  各通道净热流(正=失热, 负=得热)
      loss_nominal             带符号总和(k=1)
      loss_pos                 仅正失热之和(供 k_loss 缩放)
      gain_neg                 仅负项之和(得热, 供净热量相加)
      solar                    太阳得热(正数, 净损失里作减项)
      net                      loss_pos + gain_neg - solar
    """
    if not (0.0 <= rh <= 1.0):
        raise ValueError("相对湿度必须是 0~1 的分数, 收到 %r; "
                         "百分数请先除以 100(例如 70 -> 0.7)" % (rh,))

    a = area_m2
    indoor = int(installation) == INSTALL_INDOOR
    v = LOSS_WIND_INDOOR_MS if indoor else max(wind_ms * wind_shelter, 0.0)

    h = LOSS_CONV_A_W_M2K + LOSS_CONV_B_W_M2K_PER_MS * v
    ke = LOSS_EVAP_C1_W_PER_M2_KPA + LOSS_EVAP_C2_W_S_PER_M2_KPA_M * v
    q_conv = h * a * (t_water - t_env)
    q_evap = ke * a * (psat_kpa(t_water) - rh * psat_kpa(t_env))

    if indoor:
        t_surf = t_env + t_wall_offset_k
        t_soil = t_env
        rain = 0.0
    else:
        t_surf = t_sky(t_env, cloud_frac)
        t_soil = t_soil_c
        rain = rain_mm_h
    q_rad = (LOSS_RAD_EPS * LOSS_RAD_SIGMA_W_M2K4 * a
             * ((t_water + 273.15) ** 4 - (t_surf + 273.15) ** 4))

    # 雨滴温度用湿球温度: 雨水在下落过程中已接近湿球, 不是土壤温度
    t_rain = wet_bulb_c(t_env, rh)
    q_rain = (rain / 3600.0) * a * LOSS_RAIN_C_W_J_KGK * (t_water - t_rain)

    peri = math.sqrt(4.0 * math.pi * a)
    q_soil = (LOSS_SOIL_K_W_MK * peri * depth_m
              * (t_water - t_soil) / LOSS_SOIL_WALL_TH_M)

    if covered:
        q_conv *= LOSS_COVER_UA_FACTOR
        q_rad *= LOSS_COVER_UA_FACTOR
        q_evap *= LOSS_COVER_EVAP_FACTOR
        q_rain *= LOSS_COVER_RAIN_FACTOR

    f_solar = indoor_solar_fraction if indoor else 1.0
    if covered:
        f_solar *= (1.0 - LOSS_COVER_SOLAR_BLOCK)
    q_solar = solar_absorptivity * solar_w_m2 * a * f_solar

    channels = {"conv": q_conv, "evap": q_evap, "rad": q_rad,
                "rain": q_rain, "soil": q_soil}
    loss_pos = sum(q for q in channels.values() if q > 0.0)
    gain_neg = sum(q for q in channels.values() if q < 0.0)
    out = dict(channels)
    out.update({"loss_nominal": loss_pos + gain_neg,
                "loss_pos": loss_pos, "gain_neg": gain_neg,
                "solar": q_solar,
                "net": loss_pos + gain_neg - q_solar})
    return out


def loss_q(t_water: float, t_env: float, rh: float, wind_ms: float,
           area_m2: float, depth_m: float, k_loss: float = 1.0,
           cloud_frac: float = CLOUD_FRAC_DEFAULT,
           rain_mm_h: float = RAIN_MM_H_DEFAULT,
           t_soil_c: float = T_SOIL_C_DEFAULT,
           *, solar_w_m2: float = 0.0,
           installation: int = INSTALL_OUTDOOR,
           covered: int = 0,
           wind_shelter: float = 1.0,
           indoor_solar_fraction: float = 0.0,
           t_wall_offset_k: float = 0.0,
           solar_absorptivity: float = LOSS_SOLAR_ABSORPTIVITY) -> float:
    """总散热功率 W(正 = 失热, 负值 = 净得热)。

    k_loss 只乘正失热通道; 负项(水温低于空气/壁面时的得热)按原符号相加,
    太阳得热单独作为减项。k_loss=1、solar=0 时与旧实现的纯失热工况一致。
    """
    terms = loss_q_terms(t_water, t_env, rh, wind_ms, area_m2, depth_m,
                         cloud_frac, rain_mm_h, t_soil_c,
                         solar_w_m2=solar_w_m2, installation=installation,
                         covered=covered, wind_shelter=wind_shelter,
                         indoor_solar_fraction=indoor_solar_fraction,
                         t_wall_offset_k=t_wall_offset_k,
                         solar_absorptivity=solar_absorptivity)
    return k_loss * terms["loss_pos"] + terms["gain_neg"] - terms["solar"]
