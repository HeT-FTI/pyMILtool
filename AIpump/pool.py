# -*- coding: utf-8 -*-
"""水池散热模型

只暴露一个入口:

    loss_q(t_water, t_env, rh, wind_ms, area_m2, depth_m, k_loss=1.0)

返回总散热功率 W(正 = 水体失热), 内部五个通道求和:

    对流  Q_c = (a + b*v) * A * (Tw - Ta)
    蒸发  Q_e = (c1 + c2*v) * A * (Psat(Tw) - RH*Psat(Ta))
    辐射  Q_r = eps*sigma*A*((Tw+273.15)^4 - (Tsky+273.15)^4)
          Tsky = Ta - offset*(1 - 0.8*cloud)
    降雨  Q_p = rain/3600*A*cw*(Tw - Tsoil)
    土壤  Q_s = k_soil*A_wall*(Tw - Tsoil)/th

    A_wall = sqrt(4*pi*A) * depth     (用面积等效圆周长估算侧壁)

所有系数都是模块常量(现场不可改); 传感器/协议量与池体几何全部由参数传入,
因此本函数是纯函数, 没有任何隐藏状态。k_loss 只在最后乘一次(避免被平方)。

量级参考(20 m2 水面, 25C 水 / 20C 空气, 风速 1 m/s, 湿度 70%): 约 2 kW,
与制热量同量级, 所以散热模型不能省。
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


def loss_q(t_water: float, t_env: float, rh: float, wind_ms: float,
           area_m2: float, depth_m: float, k_loss: float = 1.0,
           cloud_frac: float = CLOUD_FRAC_DEFAULT,
           rain_mm_h: float = RAIN_MM_H_DEFAULT,
           t_soil_c: float = T_SOIL_C_DEFAULT) -> float:
    """总散热功率 W(正 = 失热, 负值可能出现)。

    参数:
      t_water   水温 C
      t_env     环温 C(用真实传感器值, 不做查表回退)
      rh        相对湿度 0~1
      wind_ms   风速 m/s
      area_m2   水面面积 m2
      depth_m   平均水深 m
      k_loss    总修正系数。DP 建表时传 1.0, 积分时乘一次; 估计 k 时用 1.0 作分母。
    """
    a = area_m2

    # ---- 1. 对流 ----
    h = LOSS_CONV_A_W_M2K + LOSS_CONV_B_W_M2K_PER_MS * wind_ms
    q_conv = h * a * (t_water - t_env)

    # ---- 2. 蒸发: 水面与空气的蒸汽压差 ----
    dp = psat_kpa(t_water) - rh * psat_kpa(t_env)
    ke = (LOSS_EVAP_C1_W_PER_M2_KPA
          + LOSS_EVAP_C2_W_S_PER_M2_KPA_M * wind_ms)
    q_evap = ke * a * dp

    # ---- 3. 辐射: 必须用绝对温度 K ----
    ts = t_sky(t_env, cloud_frac)
    q_rad = (LOSS_RAD_EPS * LOSS_RAD_SIGMA_W_M2K4 * a
             * ((t_water + 273.15) ** 4 - (ts + 273.15) ** 4))

    # ---- 4. 降雨: 雨滴与水温平衡带来的热量交换 ----
    # 1 mm/h 等价于 1 kg/(m2*h), 故 rain/3600 即 kg/(m2*s)
    q_rain = (rain_mm_h / 3600.0) * a * LOSS_RAIN_C_W_J_KGK \
        * (t_water - t_soil_c)

    # ---- 5. 土壤/池壁导热(一维稳态) ----
    peri = math.sqrt(4.0 * math.pi * a)
    a_wall = peri * depth_m
    q_soil = (LOSS_SOIL_K_W_MK * a_wall
              * (t_water - t_soil_c) / LOSS_SOIL_WALL_TH_M)

    # ---- 合成: k_loss 只在这里乘一次 ----
    return k_loss * (q_conv + q_evap + q_rad + q_rain + q_soil)


def loss_q_terms(t_water: float, t_env: float, rh: float, wind_ms: float,
                 area_m2: float, depth_m: float,
                 cloud_frac: float = CLOUD_FRAC_DEFAULT,
                 rain_mm_h: float = RAIN_MM_H_DEFAULT,
                 t_soil_c: float = T_SOIL_C_DEFAULT) -> dict:
    """分通道散热(仅调试/画图用), 返回 dict, 单位 W, 不含 k_loss。"""
    a = area_m2
    h = LOSS_CONV_A_W_M2K + LOSS_CONV_B_W_M2K_PER_MS * wind_ms
    dp = psat_kpa(t_water) - rh * psat_kpa(t_env)
    ke = (LOSS_EVAP_C1_W_PER_M2_KPA
          + LOSS_EVAP_C2_W_S_PER_M2_KPA_M * wind_ms)
    ts = t_sky(t_env, cloud_frac)
    peri = math.sqrt(4.0 * math.pi * a)
    return {
        "conv": h * a * (t_water - t_env),
        "evap": ke * a * dp,
        "rad": (LOSS_RAD_EPS * LOSS_RAD_SIGMA_W_M2K4 * a
                * ((t_water + 273.15) ** 4 - (ts + 273.15) ** 4)),
        "rain": (rain_mm_h / 3600.0) * a * LOSS_RAIN_C_W_J_KGK
                * (t_water - t_soil_c),
        "soil": (LOSS_SOIL_K_W_MK * peri * depth_m
                 * (t_water - t_soil_c) / LOSS_SOIL_WALL_TH_M),
    }
